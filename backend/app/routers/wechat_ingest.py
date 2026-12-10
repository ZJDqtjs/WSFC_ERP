"""微信群消息自动接收、多模态 AI 筛选识别、自动分仓与入库待办管理。

架构说明：
- 本地电脑的 wxreader 监听微信群并解密图片，按聚合窗口通过 HTTP POST
  推送到 `/api/wechat/ingest`（Header `X-Wechat-Token` 或 `X-Api-Token` 鉴权，
  复用 login_guard 防爆破）。
- 批次与待办存在中央默认库（`DEFAULT_WAREHOUSE_KEY`），不随用户当前分仓切换而丢失；
  用户无论在哪个分仓登录，都能在「待办中心 → 微信群」看到所有待处理待办。
- AI 自动识别：
  1) 只要出现明确的送货 / 到货 / 采购票据 / 对账单，即创建入库待办；
     纯改图稿、确认文字、闲聊、纯查库存等自动忽略（日志仍可查、可手动重试）。
  2) 逐张识别群内图片，区分「有效票据/送货单/到货照片」与「图稿/截图/无关图」，
     确认入库时自动把有效票据作为 `/uploads/xxx.jpg` 附件写入入库单备注。
  3) 自动分仓：结合聊天/票据里的仓库/地点/品类线索匹配已有分仓，确认前也支持手动改仓并重匹配商品。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from .. import login_guard as guard
from ..auth import get_current_user
from ..config import load_rules
from ..database import (
    DEFAULT_WAREHOUSE_KEY,
    get_default_key,
    get_sessionmaker,
    get_warehouses,
)
from ..maintenance import client_ip
from ..models import Inbound, Product, User, WechatIngestBatch, WechatTodo
from ..services import create_inbound
from . import ai as ai_mod

router = APIRouter(prefix="/api/wechat", tags=["wechat"])
log = logging.getLogger("wechat_ingest")

MAX_LLM_IMAGES = 6


# ---------------- Token 鉴权（复用 config.local.json + login_guard） ----------------
def _configured_token() -> str:
    rules = load_rules()
    tok = str((rules.get("wechat_ingest") or {}).get("token") or "").strip()
    if tok:
        return tok
    return str((rules.get("open_api") or {}).get("token") or "").strip()


def _require_ingest_token(
    request: Request,
    x_wechat_token: str = "",
    x_api_token: str = "",
    authorization: str = "",
) -> None:
    expected = _configured_token()
    if not expected:
        raise HTTPException(503, "未配置 wechat_ingest.token（或 open_api.token），微信推送接口未开放")
    ip = client_ip(request) or "-"
    left = guard.locked_left(guard.SCOPE_OPEN_API, ip)
    if left:
        raise HTTPException(429, f"Token 连续错误次数过多，该 IP 已锁定 {guard.humanize(left)}，请稍后再试")
    got = (x_wechat_token or x_api_token or "").strip()
    if not got and authorization.lower().startswith("bearer "):
        got = authorization[7:].strip()
    if not got or got != expected:
        wait = guard.record_fail(guard.SCOPE_OPEN_API, ip)
        if wait:
            raise HTTPException(429, f"Token 连续错误次数过多，该 IP 已锁定 {guard.humanize(wait)}，请稍后再试")
        raise HTTPException(401, "Token 无效")
    guard.reset(guard.SCOPE_OPEN_API, ip)


def _central_session() -> Session:
    return get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()


def _warehouse_map() -> dict[str, dict]:
    return {w["key"]: w for w in get_warehouses()}


def _valid_warehouse_key(key: str) -> str:
    whs = _warehouse_map()
    if key and key in whs:
        return key
    if DEFAULT_WAREHOUSE_KEY in whs:
        return DEFAULT_WAREHOUSE_KEY
    dk = get_default_key()
    return dk if dk in whs else (next(iter(whs.keys()), DEFAULT_WAREHOUSE_KEY))


def _fallback_warehouse_by_text(text: str) -> tuple[str, str]:
    """当模型未给出有效分仓时，按关键词兜底分仓。"""
    whs = get_warehouses()
    s = text or ""
    for w in whs:
        name = w.get("name") or ""
        short = name.replace("仓", "").strip()
        if name and name in s:
            return w["key"], f"文本提及「{name}」"
        if short and len(short) >= 2 and short in s:
            return w["key"], f"文本提及「{short}」"
    if any(k in s for k in ("蔬菜", "昆明", "西芹", "土豆", "玉米", "辣椒", "番茄")):
        for w in whs:
            if "蔬菜" in (w.get("name") or "") or w["key"] == "wh01":
                return w["key"], "文本涉及蔬菜/昆明品类"
    if any(k in s for k in ("薯条", "脱皮玉米")):
        for w in whs:
            if "薯条" in (w.get("name") or "") or w["key"] == "wh02":
                return w["key"], "文本涉及薯条/脱皮玉米粒"
    if any(k in s for k in ("膏药", "芳谊")):
        for w in whs:
            if "膏药" in (w.get("name") or "") or w["key"] == "wh03":
                return w["key"], "文本涉及膏药/芳谊生物"
    return _valid_warehouse_key(DEFAULT_WAREHOUSE_KEY), "默认归属主仓（奥斯迪仓）"


# ---------------- AI 微信群包材入库筛选与抽取提示词 ----------------
WECHAT_SYSTEM_PROMPT = """你是「企业台账系统」的微信群包材/采购入库智能助手。
你会收到某个微信群一段连续的聊天记录（以及随消息附带的图片，已按 图0、图1… 编号）。

你的任务有 4 项：
1. **判断是否需要创建入库待办（should_create_todo）**：
   - 只要聊天文字或图片中出现以下任一明确信号，就设 `should_create_todo: true`：
     * 明确的送货/发货/安排送货/到货/收货指令或确认（例：「6号送500，7号送1500送到奥斯迪」「老板送5号纸箱500个」「今天已送到奥斯迪」）；
     * 送货单、销货单、出货单、收货单、对账单、采购发票、装箱/到货明细表等票据图片或文字明细；
     * 明确记录包材/货品采购入库、附加运费/装卸费。
   - 若整段对话**仅仅**是以下内容，则设 `should_create_todo: false`：
     * 纸箱/包装设计图稿核对、改字、改净重、改电话、问能不能生产（无具体送货数量/票据）；
     * 纯询价/问有没有货但未确认送货；
     * 纯查供应商处剩余库存（如「发一下纸箱库存」及单纯库存播报，且无本次送货/入库单据）；
     * 寒暄、催单、撤回消息、纯表情/语音占位。

2. **自动分仓（warehouse_key）**：
   - 根据用户消息里提供的「系统分仓列表」，结合聊天文字和图片中的收货地点、仓库名、商品/用途线索，选择最匹配的分仓 key：
     * 提到「奥斯迪」或常规京东纸箱未指明其他仓 → 通常选 `aosidi`（奥斯迪仓）；
     * 提到「蔬菜/昆明仓」→ 对应蔬菜仓；
     * 提到「薯条/脱皮玉米粒」→ 对应薯条脱皮玉米粒仓；
     * 提到「膏药/芳谊」→ 对应芳谊生物膏药仓；
   - 在 `warehouse_reason` 里用一句话说明分仓依据。

3. **逐张识别图片有效性（valid_images / image_notes）**：
   - 只把**真正的送货单、发票、对账单、收货凭证、到货清点/过磅照片**的编号放进 `valid_images`（如 `[0, 2]`），这些图片将在入库时自动作为票据附件。
   - **排除**纸箱设计图稿、效果图、错别字圈图、聊天截图、表情包等无关图片（不要放进 `valid_images`）。
   - 在 `image_notes` 里给每张图写一句简短说明（如 `{"0": "纸箱送货单照片", "1": "纸箱设计图稿(非票据)"}`）。

4. **提取结构化入库草稿（inbound）**：
   - 当 `should_create_todo` 为 true 时，把送货/到货/票据里的商品逐条放进 `inbound.lines`：
     * `category`: 纸箱/胶带/泡沫箱/袋子/冰袋/吸水纸等包材填 `"包材"`，普通货品填 `"库存商品"`；
     * `product`: 简洁准确的名称（如 `6号纸箱`、`7号纸箱`、`3号空白纸箱`、`60*40*47大纸箱`；若对话说「6号送500」「京东6号500个」且群是纸箱群，可规范为 `6号纸箱` 或保留原规格）；
     * `quantity`: 数量数字（不要把规格编号如「6号」当数量）；
     * `unit`: 单位（纸箱默认 `"个"`，卷/张/公斤/斤等按实际写）；
     * `unit_price`: 单价（聊天或票据没写单价时填 `0`，绝不编造）；
     * `date`: 该行日期（YYYY-MM-DD），若与顶层一致可省略；
   - `inbound.date`: 票据日期或消息日期（YYYY-MM-DD）；
   - `inbound.supplier`: 供应商名称（可从票据抬头或送货方微信昵称提取，如「颜岩」，去掉括号里多余地址）；
   - `inbound.pay_status`: 明确提到赊欠/月结/未付/挂账填 `"unpaid"`，部分付款填 `"partial"`，否则 `"paid"`；
   - `inbound.freight` / `handling` / `fee` / `adjust_amount`: 有则填数字，没有填 0；
   - `inbound.remark`: 简短摘要（如送货说明、微信群来源）。

输出要求：只输出一个紧凑 JSON 对象，不要 markdown 代码块，不要前后多余文字：
{
  "should_create_todo": true,
  "reason": "简要说明为何建待办或为何忽略",
  "title": "简洁标题，如：送货单 · 6号纸箱1500个等2项",
  "warehouse_key": "aosidi",
  "warehouse_reason": "文本明确提到送到奥斯迪",
  "valid_images": [0],
  "image_notes": {"0": "送货单照片"},
  "inbound": {
    "type": "inbound",
    "date": "2026-12-10",
    "supplier": "颜岩",
    "pay_status": "paid",
    "paid_amount": 0,
    "adjust_amount": 0,
    "freight": 0,
    "handling": 0,
    "fee": 0,
    "remark": "",
    "lines": [
      {"category": "包材", "product": "6号纸箱", "quantity": 1500, "unit": "个", "unit_price": 0}
    ]
  }
}"""


def _fill_last_unit_prices(db: Session, result: dict) -> None:
    """对于已匹配商品但单价为 0 的行，自动带出该商品最近一次入库单价，减少人工手填。"""
    for ln in result.get("lines") or []:
        if not ln.get("matched") or not ln.get("product_id"):
            continue
        if float(ln.get("unit_price") or 0) > 0:
            continue
        last_in = db.execute(
            select(Inbound)
            .where(Inbound.product_id == int(ln["product_id"]), Inbound.unit_price > 0)
            .order_by(desc(Inbound.date), desc(Inbound.id))
            .limit(1)
        ).scalar_one_or_none()
        if last_in:
            # 单位一致直接复用单价；不一致则跳过以免口径错位
            if (last_in.unit or "").strip() == (ln.get("unit") or "").strip():
                ln["unit_price"] = round(float(last_in.unit_price), 4)
                ln["price_from_history"] = True


def _build_draft_for_warehouse(warehouse_key: str, parsed_inbound: dict, context_text: str) -> dict:
    """用目标分仓的商品档案规范化入库草稿（商品匹配 + 单位换算 + 历史价兜底）。"""
    wh_key = _valid_warehouse_key(warehouse_key)
    maker = get_sessionmaker(wh_key)
    db = maker()
    try:
        payload = dict(parsed_inbound or {})
        payload["type"] = "inbound"
        result = ai_mod._build_result(db, payload, context_text)
        _fill_last_unit_prices(db, result)
        return result
    finally:
        db.close()


def _call_wechat_ai(
    group_name: str,
    messages: list[dict],
    saved_images: list[dict],
    warehouses: list[dict],
) -> dict:
    cfg = ai_mod._llm_config()
    if not cfg.get("api_key"):
        raise RuntimeError("未配置 LLM（config.local.json / product_rules.json 的 llm 段）")

    wh_lines = "\n".join(f"- {w['key']}: {w['name']}" for w in warehouses)
    chat_lines: list[str] = []
    img_idx_by_url = {im["url"]: i for i, im in enumerate(saved_images)}
    for m in messages:
        t = str(m.get("time") or "")
        sender = str(m.get("sender") or "未知")
        mtype = str(m.get("type") or "文本")
        content = str(m.get("content") or "").strip()
        url = str(m.get("image_url") or "").strip()
        if url and url in img_idx_by_url:
            chat_lines.append(f"[{t}] {sender}（图片 -> 图{img_idx_by_url[url]}）")
        elif mtype == "图片":
            chat_lines.append(f"[{t}] {sender}（图片，本地未缓存原图）")
        else:
            # 截断过长 XML/卡片
            if len(content) > 400:
                content = content[:400] + "…"
            chat_lines.append(f"[{t}] {sender}（{mtype}）：{content}")

    today_str = date.today().isoformat()
    user_text = (
        f"今天日期：{today_str}\n"
        f"微信群名称：{group_name}\n"
        f"系统分仓列表：\n{wh_lines}\n\n"
        f"本批次聊天记录（共 {len(messages)} 条，附带图片 {len(saved_images)} 张）：\n"
        + "\n".join(chat_lines)
    )

    user_content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
    for i, im in enumerate(saved_images[:MAX_LLM_IMAGES]):
        disk_path = ai_mod.UPLOAD_DIR / Path(im["url"]).name
        if disk_path.is_file():
            raw = disk_path.read_bytes()
            uri = ai_mod._image_data_uri(raw, disk_path.name)
            user_content.append({"type": "text", "text": f"下面是 图{i}（发送者：{im.get('sender', '')}，时间：{im.get('time', '')}）："})
            user_content.append({"type": "image_url", "image_url": {"url": uri}})

    client = ai_mod._make_client(cfg)
    resp = client.chat.completions.create(
        model=cfg["model"],
        messages=[
            {"role": "system", "content": WECHAT_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        temperature=0.1,
        max_tokens=2600,
    )
    raw_txt = (resp.choices[0].message.content or "").strip()
    return ai_mod._extract_json(raw_txt)


def _process_batch(batch_id: int) -> None:
    """后台处理单个微信推送批次：调用 AI 筛选 → 有效则创建 WechatTodo。"""
    db = _central_session()
    try:
        batch = db.get(WechatIngestBatch, batch_id)
        if not batch:
            return
        batch.status = "processing"
        batch.error = ""
        db.commit()

        messages: list[dict] = json.loads(batch.messages_json or "[]")
        saved_images: list[dict] = []
        for m in messages:
            if m.get("image_url"):
                saved_images.append({
                    "url": m["image_url"],
                    "filename": m.get("image_filename") or Path(m["image_url"]).name,
                    "sender": m.get("sender") or "",
                    "time": m.get("time") or "",
                })

        warehouses = get_warehouses()
        ai_out = _call_wechat_ai(batch.group_name, messages, saved_images, warehouses)

        should_create = bool(ai_out.get("should_create_todo"))
        reason = str(ai_out.get("reason") or "").strip()

        if not should_create:
            batch.status = "ignored"
            batch.ai_reason = reason or "AI 判定非送货/到货/票据信息"
            db.commit()
            return

        # 分仓判定
        all_text = "\n".join(str(m.get("content") or "") for m in messages if m.get("type") != "图片")
        wh_map = _warehouse_map()
        wh_key = str(ai_out.get("warehouse_key") or "").strip()
        wh_reason = str(ai_out.get("warehouse_reason") or "").strip()
        if wh_key not in wh_map:
            wh_key, fb_reason = _fallback_warehouse_by_text(all_text + " " + batch.group_name)
            wh_reason = wh_reason or fb_reason

        # 有效票据图片标注
        valid_indices = set()
        for idx in (ai_out.get("valid_images") or []):
            try:
                valid_indices.add(int(idx))
            except (TypeError, ValueError):
                pass
        img_notes = ai_out.get("image_notes") if isinstance(ai_out.get("image_notes"), dict) else {}
        attachments: list[dict] = []
        for i, im in enumerate(saved_images):
            attachments.append({
                "url": im["url"],
                "filename": im["filename"],
                "sender": im["sender"],
                "time": im["time"],
                "valid": i in valid_indices,
                "reason": str(img_notes.get(str(i)) or ("有效票据/凭证" if i in valid_indices else "非票据图片")),
            })

        # 用目标分仓商品档案规范化草稿
        inbound_raw = ai_out.get("inbound") if isinstance(ai_out.get("inbound"), dict) else {}
        if not inbound_raw.get("date"):
            # 取本批次最后一条消息日期或今天
            last_t = next((str(m.get("time") or "")[:10] for m in reversed(messages) if len(str(m.get("time") or "")) >= 10), "")
            inbound_raw["date"] = last_t if re.fullmatch(r"\d{4}-\d{2}-\d{2}", last_t) else date.today().isoformat()
        draft = _build_draft_for_warehouse(wh_key, inbound_raw, all_text)

        # 生成摘要与标题
        summary_lines = []
        for m in messages:
            if m.get("image_url"):
                summary_lines.append(f"[{m.get('time', '')[11:16]}] {m.get('sender', '')}: [图片]")
            else:
                txt = str(m.get("content") or "").replace("\n", " ").strip()
                if txt:
                    summary_lines.append(f"[{m.get('time', '')[11:16]}] {m.get('sender', '')}: {txt[:120]}")
        summary = "\n".join(summary_lines[:15])

        wh_name = (wh_map.get(wh_key) or {}).get("name") or wh_key
        title = str(ai_out.get("title") or "").strip()
        if not title:
            lines = draft.get("lines") or []
            if lines:
                first = lines[0]
                title = f"{first.get('product_name') or '包材'} {first.get('quantity') or ''}{first.get('unit') or ''}"
                if len(lines) > 1:
                    title += f" 等{len(lines)}项"
            else:
                title = f"{batch.group_name} 包材入库待办"

        # 同一批次若之前重试过，先查是否已有未确认待办
        todo = WechatTodo(
            batch_id=batch.id,
            group_id=batch.group_id,
            group_name=batch.group_name,
            status="pending",
            warehouse_key=wh_key,
            warehouse_reason=wh_reason or f"自动归属 {wh_name}",
            title=title[:250],
            summary=summary,
            ai_reason=reason[:500],
            draft_json=json.dumps(draft, ensure_ascii=False),
            attachments_json=json.dumps(attachments, ensure_ascii=False),
            created_at=datetime.now(),
            updated_at=datetime.now(),
        )
        db.add(todo)
        batch.status = "todo_created"
        batch.ai_reason = reason[:500]
        db.commit()
        log.info("[wechat_ingest] batch=%d -> created todo=%d wh=%s lines=%d", batch.id, todo.id, wh_key, len(draft.get("lines") or []))
    except Exception as exc:  # noqa: BLE001
        log.exception("[wechat_ingest] batch=%d failed: %s", batch_id, exc)
        try:
            batch = db.get(WechatIngestBatch, batch_id)
            if batch:
                batch.status = "error"
                batch.error = f"{type(exc).__name__}: {exc}"[:490]
                db.commit()
        except Exception:
            pass
    finally:
        db.close()


# ---------------- 对外接收接口（本地 wxreader 推送） ----------------
@router.post("/ingest")
async def ingest_messages(
    request: Request,
    payload: str = Form(...),
    files: list[UploadFile] = File(default=[]),
    x_wechat_token: str = Header(default="", alias="X-Wechat-Token"),
    x_api_token: str = Header(default="", alias="X-Api-Token"),
    authorization: str = Header(default="", alias="Authorization"),
):
    """接收本地 wxreader 推送的聚合消息批次（含解密后的图片），幂等落库并异步触发 AI 识别。"""
    _require_ingest_token(request, x_wechat_token, x_api_token, authorization)

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"payload 不是合法 JSON: {e}")

    group_id = str(data.get("group_id") or "").strip()
    group_name = str(data.get("group_name") or "").strip() or group_id or "微信群"
    messages = data.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(400, "messages 不能为空")

    seqs = [str(m.get("seq") or "") for m in messages if m.get("seq") is not None]
    min_seq = seqs[0] if seqs else ""
    max_seq = seqs[-1] if seqs else ""
    batch_key = str(data.get("batch_key") or "").strip() or f"{group_id}:{min_seq}:{max_seq}:{len(messages)}"

    # 先检查幂等去重
    db = _central_session()
    try:
        existing = db.execute(
            select(WechatIngestBatch).where(WechatIngestBatch.batch_key == batch_key)
        ).scalar_one_or_none()
        if existing:
            return {"ok": True, "duplicate": True, "batch_id": existing.id, "status": existing.status}

        # 保存上传的图片，按上传文件名映射（前端/推送端把 image_file 设为上传文件的 filename）
        saved_by_name: dict[str, str] = {}
        for uf in files or []:
            raw = await uf.read()
            if not raw:
                continue
            orig_name = Path(uf.filename or "wx.jpg").name
            url = ai_mod._save_invoice(raw, "wx_" + orig_name)
            saved_by_name[orig_name] = url

        img_count = 0
        norm_msgs: list[dict] = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            item = {
                "seq": m.get("seq"),
                "local_id": m.get("local_id"),
                "time": str(m.get("time") or ""),
                "sender": str(m.get("sender") or ""),
                "type": str(m.get("type") or "文本"),
                "content": str(m.get("content") or ""),
            }
            img_ref = str(m.get("image_file") or "").strip()
            if img_ref and img_ref in saved_by_name:
                item["image_url"] = saved_by_name[img_ref]
                item["image_filename"] = img_ref
                img_count += 1
            norm_msgs.append(item)

        batch = WechatIngestBatch(
            batch_key=batch_key,
            group_id=group_id,
            group_name=group_name,
            min_seq=min_seq,
            max_seq=max_seq,
            msg_count=len(norm_msgs),
            img_count=img_count,
            messages_json=json.dumps(norm_msgs, ensure_ascii=False),
            status="queued",
            created_at=datetime.now(),
        )
        db.add(batch)
        db.commit()
        db.refresh(batch)
        batch_id = batch.id
    finally:
        db.close()

    # 后台异步执行 AI 解析，避免阻塞本地推送器
    asyncio.create_task(asyncio.to_thread(_process_batch, batch_id))
    return {
        "ok": True,
        "duplicate": False,
        "batch_id": batch_id,
        "msg_count": len(norm_msgs),
        "img_count": img_count,
        "status": "queued",
    }


# ---------------- 登录用户端：待办中心接口 ----------------
def _todo_to_dict(t: WechatTodo, wh_map: dict[str, dict]) -> dict:
    try:
        draft = json.loads(t.draft_json or "{}")
    except Exception:
        draft = {}
    try:
        attachments = json.loads(t.attachments_json or "[]")
    except Exception:
        attachments = []
    wh = wh_map.get(t.warehouse_key) or {}
    return {
        "id": t.id,
        "batch_id": t.batch_id,
        "group_id": t.group_id,
        "group_name": t.group_name,
        "status": t.status,
        "warehouse_key": t.warehouse_key,
        "warehouse_name": wh.get("name") or t.warehouse_key,
        "warehouse_reason": t.warehouse_reason,
        "title": t.title,
        "summary": t.summary,
        "ai_reason": t.ai_reason,
        "draft": draft,
        "attachments": attachments,
        "confirmed_inbound_ids": [int(x) for x in (t.confirmed_inbound_ids or "").split(",") if x.strip().isdigit()],
        "confirmed_by": t.confirmed_by,
        "confirmed_at": t.confirmed_at.isoformat(timespec="seconds") if t.confirmed_at else "",
        "created_at": t.created_at.isoformat(timespec="seconds") if t.created_at else "",
    }


@router.get("/todos")
def list_todos(
    status: str = "pending",
    limit: int = 50,
    user: User = Depends(get_current_user),
):
    """列出微信群待办（status=pending|confirmed|ignored|all），同时返回待处理数量与分仓列表。"""
    db = _central_session()
    try:
        whs = get_warehouses()
        wh_map = {w["key"]: w for w in whs}

        q = select(WechatTodo)
        if status and status != "all":
            q = q.where(WechatTodo.status == status)
        rows = db.execute(q.order_by(desc(WechatTodo.id)).limit(max(1, min(limit, 200)))).scalars().all()

        pending_count = int(
            db.execute(select(func.count(WechatTodo.id)).where(WechatTodo.status == "pending")).scalar() or 0
        )
        # 只查轻量列，不拉 messages_json，大幅提升接口响应速度
        batches = db.execute(
            select(
                WechatIngestBatch.id,
                WechatIngestBatch.group_name,
                WechatIngestBatch.msg_count,
                WechatIngestBatch.img_count,
                WechatIngestBatch.status,
                WechatIngestBatch.ai_reason,
                WechatIngestBatch.error,
                WechatIngestBatch.created_at,
            )
            .order_by(desc(WechatIngestBatch.id))
            .limit(15)
        ).all()

        # 顺带打包返回待办涉及分仓的商品清单，避免前端再发一次串行请求
        products_by_wh: dict[str, list[dict]] = {}
        needed_whs = {t.warehouse_key for t in rows if t.warehouse_key in wh_map}
        for wk in needed_whs:
            wdb = get_sessionmaker(wk)()
            try:
                prods = wdb.execute(
                    select(Product.id, Product.name, Product.category, Product.base_unit, Product.default_unit)
                    .where(Product.is_active.is_(True))
                    .order_by(Product.category, Product.name)
                ).all()
                products_by_wh[wk] = [
                    {
                        "id": p[0],
                        "name": p[1],
                        "category": p[2],
                        "base_unit": p[3],
                        "default_unit": p[4] or p[3],
                    }
                    for p in prods
                ]
            finally:
                wdb.close()

        return {
            "pending_count": pending_count,
            "todos": [_todo_to_dict(t, wh_map) for t in rows],
            "warehouses": [{"key": w["key"], "name": w["name"]} for w in whs],
            "products_by_wh": products_by_wh,
            "recent_batches": [
                {
                    "id": b[0],
                    "group_name": b[1],
                    "msg_count": b[2],
                    "img_count": b[3],
                    "status": b[4],
                    "ai_reason": b[5],
                    "error": b[6],
                    "created_at": b[7].isoformat(timespec="seconds") if b[7] else "",
                }
                for b in batches
            ],
        }
    finally:
        db.close()


@router.get("/products")
def list_warehouse_products(
    warehouse_key: str,
    user: User = Depends(get_current_user),
):
    """获取指定分仓的商品清单（供待办中心切换分仓时下拉选择商品）。"""
    wh_key = _valid_warehouse_key(warehouse_key)
    db = get_sessionmaker(wh_key)()
    try:
        prods = db.execute(
            select(Product).where(Product.is_active.is_(True)).order_by(Product.category, Product.name)
        ).scalars().all()
        return [
            {
                "id": p.id,
                "name": p.name,
                "category": p.category,
                "base_unit": p.base_unit,
                "default_unit": p.default_unit or p.base_unit,
            }
            for p in prods
        ]
    finally:
        db.close()


class RematchIn(BaseModel):
    warehouse_key: str


@router.post("/todos/{todo_id}/rematch")
def rematch_todo(
    todo_id: int,
    body: RematchIn,
    user: User = Depends(get_current_user),
):
    """切换待办的目标分仓，并按新分仓的商品档案重新匹配所有明细行。"""
    db = _central_session()
    try:
        todo = db.get(WechatTodo, todo_id)
        if not todo:
            raise HTTPException(404, "待办不存在")
        wh_map = _warehouse_map()
        if body.warehouse_key not in wh_map:
            raise HTTPException(400, f"分仓不存在: {body.warehouse_key}")

        old_draft = json.loads(todo.draft_json or "{}")
        raw_lines = []
        for ln in old_draft.get("lines") or []:
            raw_lines.append({
                "category": ln.get("category") or "包材",
                "product": ln.get("product_name") or ln.get("raw_name") or "",
                "quantity": ln.get("quantity") or 0,
                "unit": ln.get("unit") or "个",
                "unit_price": 0 if ln.get("price_from_history") else (ln.get("unit_price") or 0),
                "date": ln.get("date") or "",
            })
        parsed_in = {
            "type": "inbound",
            "date": old_draft.get("date") or date.today().isoformat(),
            "supplier": old_draft.get("supplier") or "",
            "remark": old_draft.get("remark") or "",
            "pay_status": old_draft.get("pay_status") or "paid",
            "paid_amount": old_draft.get("paid_amount") or 0,
            "adjust_amount": old_draft.get("adjust_amount") or 0,
            "freight": old_draft.get("freight") or 0,
            "handling": old_draft.get("handling") or 0,
            "fee": old_draft.get("fee") or 0,
            "lines": raw_lines,
        }
        new_draft = _build_draft_for_warehouse(body.warehouse_key, parsed_in, todo.summary or "")
        todo.warehouse_key = body.warehouse_key
        todo.warehouse_reason = f"手动切换至 {wh_map[body.warehouse_key]['name']}"
        todo.draft_json = json.dumps(new_draft, ensure_ascii=False)
        todo.updated_at = datetime.now()
        db.commit()
        return _todo_to_dict(todo, wh_map)
    finally:
        db.close()


class ConfirmLineIn(BaseModel):
    product_id: int = 0
    product_name: str = ""
    category: str = "包材"
    unit: str = "个"
    quantity: float = 0.0
    unit_price: float = 0.0
    date: str = ""


class ConfirmTodoIn(BaseModel):
    warehouse_key: str
    date: str
    supplier: str = ""
    pay_status: str = "paid"
    paid_amount: float = 0.0
    adjust_amount: float = 0.0
    freight: float = 0.0
    handling: float = 0.0
    fee: float = 0.0
    remark: str = ""
    selected_attachments: list[str] = []
    lines: list[ConfirmLineIn] = []


@router.post("/todos/{todo_id}/confirm")
def confirm_todo(
    todo_id: int,
    body: ConfirmTodoIn,
    user: User = Depends(get_current_user),
):
    """确认微信待办：在目标分仓创建入库单（含自动新建缺失包材商品 + 挂载有效票据附件）。"""
    if not body.lines:
        raise HTTPException(400, "至少保留一条入库明细")
    wh_map = _warehouse_map()
    if body.warehouse_key not in wh_map:
        raise HTTPException(400, f"分仓不存在: {body.warehouse_key}")

    cdb = _central_session()
    try:
        todo = cdb.get(WechatTodo, todo_id)
        if not todo:
            raise HTTPException(404, "待办不存在")
        if todo.status == "confirmed":
            raise HTTPException(400, "该待办已确认入库，无需重复提交")

        # 拼接备注 + 有效票据附件 URL（遵循 ERP 统一格式：纯文本\n/uploads/xxx.jpg）
        remark_parts = []
        base_remark = (body.remark or "").strip()
        if base_remark:
            remark_parts.append(base_remark)
        else:
            remark_parts.append(f"微信群「{todo.group_name}」自动识别入库")
        for url in body.selected_attachments or []:
            u = str(url or "").strip()
            if u.startswith("/uploads/") and u not in remark_parts:
                remark_parts.append(u)
        full_remark = "\n".join(remark_parts)

        # 在目标分仓落库
        tdb = get_sessionmaker(body.warehouse_key)()
        created_ids: list[int] = []
        created_products: list[str] = []
        try:
            op_name = user.name or user.username or "管理员"
            for idx, ln in enumerate(body.lines):
                if ln.quantity <= 0:
                    raise HTTPException(400, f"第 {idx + 1} 行数量必须大于 0")
                pid = int(ln.product_id or 0)
                if pid <= 0:
                    pname = (ln.product_name or "").strip()
                    if not pname:
                        raise HTTPException(400, f"第 {idx + 1} 行缺少商品名称")
                    exist_p = tdb.execute(select(Product).where(Product.name == pname)).scalar_one_or_none()
                    if exist_p:
                        pid = exist_p.id
                    else:
                        cat_raw = (ln.category or "包材").strip()
                        cat_code = {"库存商品": "stock", "订单商品": "order", "包材": "pack", "packaging": "pack", "人工": "labor"}.get(cat_raw, cat_raw)
                        if cat_code not in ("stock", "order", "pack", "labor"):
                            cat_code = "pack"
                        unit_clean = (ln.unit or "个").strip() or "个"
                        new_p = Product(
                            name=pname,
                            category=cat_code,
                            base_unit=unit_clean,
                            default_unit=unit_clean,
                            is_active=True,
                        )
                        tdb.add(new_p)
                        tdb.flush()
                        pid = new_p.id
                        created_products.append(pname)

                # 整单附加费用挂在第一行，避免多行重复计费
                is_first = idx == 0
                payload = {
                    "product_id": pid,
                    "unit": (ln.unit or "个").strip() or "个",
                    "quantity": float(ln.quantity),
                    "unit_price": float(ln.unit_price or 0.0),
                    "supplier": (body.supplier or "").strip(),
                    "operator": op_name,
                    "date": (ln.date or body.date or date.today().isoformat()).strip(),
                    "remark": full_remark,
                    "pay_status": body.pay_status or "paid",
                    "paid_amount": float(body.paid_amount or 0.0) if is_first else 0.0,
                    "adjust_amount": float(body.adjust_amount or 0.0) if is_first else 0.0,
                    "freight": float(body.freight or 0.0) if is_first else 0.0,
                    "handling": float(body.handling or 0.0) if is_first else 0.0,
                    "fee": float(body.fee or 0.0) if is_first else 0.0,
                }
                rec = create_inbound(tdb, payload, operator=op_name)
                created_ids.append(rec.id)
            tdb.commit()
        except HTTPException:
            tdb.rollback()
            raise
        except Exception as e:
            tdb.rollback()
            raise HTTPException(400, f"写入分仓入库单失败: {e}")
        finally:
            tdb.close()

        todo.status = "confirmed"
        todo.warehouse_key = body.warehouse_key
        todo.confirmed_inbound_ids = ",".join(str(x) for x in created_ids)
        todo.confirmed_by = user.name or user.username or ""
        todo.confirmed_at = datetime.now()
        todo.updated_at = datetime.now()
        cdb.commit()

        return {
            "ok": True,
            "warehouse_key": body.warehouse_key,
            "warehouse_name": wh_map[body.warehouse_key]["name"],
            "created_inbound_ids": created_ids,
            "created_products": created_products,
        }
    finally:
        cdb.close()


@router.post("/todos/{todo_id}/ignore")
def ignore_todo(todo_id: int, user: User = Depends(get_current_user)):
    db = _central_session()
    try:
        todo = db.get(WechatTodo, todo_id)
        if not todo:
            raise HTTPException(404, "待办不存在")
        todo.status = "ignored"
        todo.updated_at = datetime.now()
        db.commit()
        return {"ok": True}
    finally:
        db.close()


@router.post("/todos/{todo_id}/reopen")
def reopen_todo(todo_id: int, user: User = Depends(get_current_user)):
    db = _central_session()
    try:
        todo = db.get(WechatTodo, todo_id)
        if not todo:
            raise HTTPException(404, "待办不存在")
        if todo.status == "confirmed":
            raise HTTPException(400, "已入库的待办不能重新打开")
        todo.status = "pending"
        todo.updated_at = datetime.now()
        db.commit()
        return {"ok": True}
    finally:
        db.close()


@router.post("/batches/{batch_id}/retry")
async def retry_batch(batch_id: int, user: User = Depends(get_current_user)):
    """手动重新触发某个批次的 AI 识别（适合失败重试或想复核被忽略的批次）。"""
    db = _central_session()
    try:
        batch = db.get(WechatIngestBatch, batch_id)
        if not batch:
            raise HTTPException(404, "批次不存在")
        batch.status = "queued"
        batch.error = ""
        db.commit()
    finally:
        db.close()
    asyncio.create_task(asyncio.to_thread(_process_batch, batch_id))
    return {"ok": True, "batch_id": batch_id, "status": "queued"}
