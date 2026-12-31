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
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from .. import ai_consensus as consensus_mod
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

你有 3 个只读工具可以查询系统内各分仓的真实商品资料：
- `search_products(query, warehouse_key?, category?)`：跨全部分仓（或指定分仓）按关键词模糊搜索已有商品档案（支持中文数字/错别字容错，返回所在分仓、正式商品名、单位与最近入库价）；
- `list_pack_products(warehouse_key?)`：列出分仓内全部在用「包材」商品档案（纸箱、泡沫箱、自封袋、冰袋等）；
- `get_product(warehouse_key, product_id)`：查询某个商品的详细单位换算与最近入库记录。

你的任务有 4 项：
1. **判断是否需要创建入库待办（should_create_todo）**：
   - 只要聊天文字或图片中出现以下任一明确信号，就设 `should_create_todo: true`：
     * 明确的送货/发货/安排送货/到货/收货指令或确认（例：「6号送500，7号送1500送到奥斯迪」「邮政六号8板，高镇果箱5板，水果五号3板」「今天帮我们送100个冰过来」）；
     * 送货单、销货单、出货单、收货单、对账单、采购发票、装箱/到货明细表等票据图片或文字明细；
     * 明确记录包材/货品采购入库、附加运费/装卸费 → 输出 `todo_kind: "inbound"`；
     * **财务随手记 / 日常收支 / 转账凭证 / 货款・代发・包材实付 / 房租押金 / 工资 / 月结快递 / 广告充值 / 残次品卖出收款**（例：「给菜农付了2万货款」「结清上周代发款1.8万」「付纸箱厂包材款5000」「付了2个月仓库房租6000」「卖了次品土豆收1000」「给京准通充2万广告费」「发了蔬菜仓11月打包工资8000」「转了水电费500」及转账/收据截图）→ 属于款项实付/收款而非仓库送货单时，输出 `todo_kind: "ledger"` 并在 `ledger_items` 中逐笔列出（货款/代发/包材实付填 `nature: "goods_purchase"`）！
   - 若整段对话**仅仅**是以下内容，则设 `should_create_todo: false`：
     * 纸箱/包装设计图稿核对、改字、改净重、改电话、问能不能生产（无具体送货数量/票据）；
     * 纯询价/问有没有货/问今天要多少但未确认具体送货数量；
     * 纯催单/问几点送到/回复「已经在路上了」「15分钟就到了」（没有具体商品数量，也没有送货单图片）；
     * 纯查供应商处剩余库存（如「发一下纸箱库存」及单纯库存播报，且无本次送货/入库单据）；
     * 寒暄、撤回消息、纯表情/语音占位。

2. **必须先查仓库商品资料，严禁凭空编造商品名（防止误标「新建」）**：
   - 只要判定 `should_create_todo: true`，**必须先调用 `search_products` 或 `list_pack_products` 查仓库里已有的商品档案**！
   - 微信群里常有中文数字、简称、错别字或供应商别称，务必核对查到的真实档案并输出**档案里的原名**：
     * 例：「邮政六号」→ 查到 `邮政6号箱` 就输出 `邮政6号箱`（不要自己编 `邮政六号纸箱`）；
     * 例：「水果五号」→ 查到 `水果5号箱` 就输出 `水果5号箱`；
     * 例：「高镇果箱」→ 同音错别字，查到 `高珍果箱` 就输出 `高珍果箱`；
     * 例：「400克扁冰袋」「无纺布400克」→ 查到 `冰袋` 就输出 `冰袋`；
     * 例：「京东6号」「6号」→ 查到 `6号纸箱` 就输出 `6号纸箱`。
   - 只有查过全部仓库资料、确实没有任何对应商品时，才照原文输出（走新建流程）。

3. **自动分仓（warehouse_key）**：
   - 分仓优先级：① 聊天或票据明确指定了仓库/地点（如提到「奥斯迪」→ `aosidi`、「昆明/蔬菜」→ `wh01`）→ ② **查到的商品档案实际归属哪个分仓**（例如 `邮政6号箱`/`水果5号箱`/`冰袋`/`自封袋` 在 `wh01` 昆明蔬菜仓有档案而其他仓没有，就自动分到 `wh01`！）→ ③ 默认主仓 `aosidi`。
   - 在 `warehouse_reason` 里说明分仓依据（如「文本指定奥斯迪」或「邮政6号箱/水果5号箱均在昆明蔬菜仓建档」）。

4. **逐张识别图片有效性（valid_images / image_notes）并提取入库草稿（inbound）**：
   - 只把**真正的送货单、销货单、发票、对账单、收货凭证、到货清点照片**的编号放进 `valid_images`（如 `[0, 2]`），排除设计图稿、效果图、错别字圈图、闲聊截图。
   - 在 `image_notes` 里给每张图写一句简短说明（含单号/品名）。
   - `inbound.lines` 每行字段：
     * `category`: 纸箱/胶带/泡沫箱/自封袋/保温袋/冰袋/吸水纸等包材填 `"包材"`，普通货品填 `"库存商品"`；
     * `product`: **必须使用工具查到的目标分仓商品正式原名**；
     * `quantity`: 数量数字（不要把规格编号如「6号」「400克」当数量）；
     * `unit`: 单位（按聊天/票据原样保留，如 `个`/`板`/`袋`/`卷`/`箱`；若档案只有基础单位且无换算，仍照实保留原文单位供核对）；
     * `unit_price`: 单价（票据有写则照填，没写填 `0`，系统会自动兜底历史价，绝不编造）；
     * `date`: 该行日期（YYYY-MM-DD），若与顶层一致可省略；
   - `inbound.date`: 票据日期或消息日期（YYYY-MM-DD）；
   - `inbound.supplier`: 供应商名称（从票据抬头或送货方昵称提取，简洁）；
   - `inbound.pay_status`: 明确提到赊欠/月结/未付/挂账填 `"unpaid"`，部分付款填 `"partial"`，否则 `"paid"`；
   - `inbound.freight` / `handling` / `fee` / `adjust_amount`: 有则填数字，没有填 0；
   - `inbound.remark`: 简短摘要。

输出要求：完成工具查询后，只输出一个紧凑 JSON 对象，不要 markdown 代码块，不要前后多余文字：
{
  "should_create_todo": true,
  "todo_kind": "inbound" | "ledger",
  "reason": "简要说明为何建待办或为何忽略",
  "title": "简洁标题，如：送货单 · 邮政6号箱8板等3项 或 财务随手记 · 仓库房租6000",
  "warehouse_key": "wh01 或 hq",
  "warehouse_reason": "分仓或归属总部依据",
  "valid_images": [0],
  "image_notes": {"0": "送货单/转账凭证照片"},
  "inbound": {
    "type": "inbound",
    "date": "2026-12-12",
    "supplier": "新塑包装",
    "pay_status": "paid",
    "paid_amount": 0,
    "adjust_amount": 0,
    "freight": 0,
    "handling": 0,
    "fee": 0,
    "remark": "",
    "lines": [
      {"category": "包材", "product": "邮政6号箱", "quantity": 8, "unit": "板", "unit_price": 0}
    ]
  },
  "ledger_items": [
    {
      "date": "2026-12-12",
      "direction": "expense" | "income",
      "nature": "goods_purchase" | "period_expense" | "amortize" | "asset_transfer" | "labor_settle" | "express_settle" | "defect_recovery",
      "category": "房租",
      "amount": 6000.0,
      "fee": 0,
      "warehouse_key": "wh01",
      "amort_start_month": "2026-11",
      "amort_end_month": "2026-12",
      "settle_month": "",
      "pay_status": "paid",
      "ref_product_name": "",
      "remark": ""
    }
  ]
}"""


# ---------------- 跨分仓只读工具（复用 ai.py 的商品档案与 AI 记忆） ----------------
_CN_NUM_MAP = str.maketrans("零一二三四五六七八九〇", "01234567890")


def _norm_search_text(s: str) -> str:
    t = str(s or "").strip().lower().translate(_CN_NUM_MAP)
    t = t.replace("十", "10").replace("#", "号").replace("＃", "号")
    return re.sub(r"[\s\-_()（）\[\]【】*×·,，。./\\]+", "", t)


def _fuzzy_score(q_norm: str, name_norm: str) -> float:
    """结合精确/包含/字符重合度打分，支持中文数字与同音错别字（如 高镇果箱 ↔ 高珍果箱）。"""
    if not q_norm or not name_norm:
        return 0.0
    if q_norm == name_norm:
        return 100.0
    if q_norm in name_norm or name_norm in q_norm:
        return 80.0 + min(len(q_norm), len(name_norm)) / max(len(q_norm), len(name_norm)) * 15.0
    # 字符集合重合度（处理单字错别字，如 高镇果箱 vs 高珍果箱）
    q_set = set(q_norm)
    n_set = set(name_norm)
    inter = len(q_set & n_set)
    if inter < 2:
        return 0.0
    ratio = inter / max(len(q_set), 1)
    jaccard = inter / max(len(q_set | n_set), 1)
    # 数字完全一致额外加分（如 6号箱 vs 6号）
    q_nums = re.findall(r"\d+", q_norm)
    n_nums = re.findall(r"\d+", name_norm)
    num_bonus = 12.0 if (q_nums and q_nums == n_nums) else (-15.0 if (q_nums and n_nums and q_nums != n_nums) else 0.0)
    score = ratio * 55.0 + jaccard * 25.0 + num_bonus
    return score if score >= 38.0 else 0.0


def _last_price_of(db: Session, product_id: int) -> dict | None:
    last_in = db.execute(
        select(Inbound)
        .where(Inbound.product_id == product_id, Inbound.unit_price > 0)
        .order_by(desc(Inbound.date), desc(Inbound.id))
        .limit(1)
    ).scalar_one_or_none()
    if not last_in:
        return None
    return {"unit_price": round(float(last_in.unit_price), 4), "unit": last_in.unit or ""}


WECHAT_AI_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_products",
            "description": "跨全部分仓（或指定分仓）模糊搜索已有商品档案，支持中文数字与错别字容错。识别到任何包材/货品前必须调用本工具核对正式商品名与归属分仓。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "商品关键词，如 邮政六号、高镇果箱、水果五号、冰袋、自封袋、6号纸箱"},
                    "warehouse_key": {"type": "string", "description": "可选，限定查询某个分仓 key；留空则跨全部分仓查询"},
                    "category": {"type": "string", "description": "可选，包材 / 库存商品 / 人工"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_pack_products",
            "description": "列出全部分仓（或指定分仓）的全部在用「包材」商品档案，用于快速浏览纸箱、泡沫箱、自封袋、冰袋等正式名称。",
            "parameters": {
                "type": "object",
                "properties": {
                    "warehouse_key": {"type": "string", "description": "可选，指定分仓 key；留空则返回全部分仓的包材列表"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_product",
            "description": "查看指定分仓中某个商品的详细单位换算与最近入库价。",
            "parameters": {
                "type": "object",
                "properties": {
                    "warehouse_key": {"type": "string", "description": "分仓 key"},
                    "product_id": {"type": "integer", "description": "商品 ID"},
                },
                "required": ["warehouse_key", "product_id"],
            },
        },
    },
]


def _run_wechat_ai_tool(name: str, args_json: str, warehouses: list[dict], budget: list[int]) -> str:
    if budget[0] <= 0:
        return json.dumps({"error": "工具调用次数已达上限，请直接给出最终 JSON"}, ensure_ascii=False)
    budget[0] -= 1
    try:
        args = json.loads(args_json or "{}")
        if not isinstance(args, dict):
            args = {}
    except Exception:
        args = {}

    wh_map = {w["key"]: w["name"] for w in warehouses}

    if name == "search_products":
        query = str(args.get("query") or "").strip()
        wh_filter = str(args.get("warehouse_key") or "").strip()
        cat_filter = str(args.get("category") or "").strip()
        q_norm = _norm_search_text(query)
        target_whs = [wh_filter] if (wh_filter and wh_filter in wh_map) else list(wh_map.keys())
        hits: list[tuple[float, dict]] = []
        for wk in target_whs:
            wdb = get_sessionmaker(wk)()
            try:
                prods = wdb.execute(select(Product).where(Product.is_active.is_(True))).scalars().all()
                for p in prods:
                    if cat_filter and cat_filter in ("包材", "pack") and p.category not in ("包材", "pack"):
                        continue
                    score = _fuzzy_score(q_norm, _norm_search_text(p.name))
                    if score <= 0:
                        continue
                    # 包材优先
                    if p.category in ("包材", "pack"):
                        score += 5.0
                    brief = ai_mod._tool_product_brief(p)
                    brief["warehouse_key"] = wk
                    brief["warehouse_name"] = wh_map[wk]
                    lp = _last_price_of(wdb, p.id)
                    if lp:
                        brief["last_inbound_price"] = lp
                    hits.append((score, brief))
            finally:
                wdb.close()
        hits.sort(key=lambda x: -x[0])
        return json.dumps({"query": query, "matches": [h[1] for h in hits[:12]]}, ensure_ascii=False)

    if name == "list_pack_products":
        wh_filter = str(args.get("warehouse_key") or "").strip()
        target_whs = [wh_filter] if (wh_filter and wh_filter in wh_map) else list(wh_map.keys())
        out: dict[str, list[dict]] = {}
        for wk in target_whs:
            wdb = get_sessionmaker(wk)()
            try:
                prods = wdb.execute(
                    select(Product)
                    .where(Product.is_active.is_(True), Product.category.in_(("包材", "pack")))
                    .order_by(Product.name)
                ).scalars().all()
                if prods:
                    out[f"{wk}({wh_map[wk]})"] = [
                        {
                            "id": p.id,
                            "name": p.name,
                            "unit": p.default_unit or p.base_unit,
                            **({"conversions": p.conversions} if len(p.conversions or {}) > 1 else {}),
                        }
                        for p in prods[:80]
                    ]
            finally:
                wdb.close()
        return json.dumps({"pack_products": out}, ensure_ascii=False)

    if name == "get_product":
        wk = str(args.get("warehouse_key") or "").strip()
        pid = int(args.get("product_id") or 0)
        if wk not in wh_map or pid <= 0:
            return json.dumps({"error": "无效的 warehouse_key 或 product_id"}, ensure_ascii=False)
        wdb = get_sessionmaker(wk)()
        try:
            sub_budget = [2]
            return ai_mod._run_ai_tool(wdb, "get_product", json.dumps({"product_id": pid}), sub_budget)
        finally:
            wdb.close()

    return json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)


def _all_warehouses_memory_block(warehouses: list[dict], context_text: str) -> str:
    """汇总各分仓的 AI 记忆（复用 ai.py 的 _memory_block，让微信识别同样遵守用户教过的别名与换算规则）。"""
    parts: list[str] = []
    seen_lines: set[str] = set()
    for w in warehouses:
        wdb = get_sessionmaker(w["key"])()
        try:
            blk = ai_mod._memory_block(wdb, context_text)
            if blk:
                for line in blk.splitlines():
                    s = line.strip()
                    if s and s not in seen_lines:
                        seen_lines.add(s)
                        parts.append(line)
        finally:
            wdb.close()
    return ("\n" + "\n".join(parts)) if parts else ""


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
    """用目标分仓的商品档案规范化入库草稿（复用 ai._build_result + 历史价兜底）。"""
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
    prev_result: dict | None = None,
    user_hint: str = "",
    temperature: float = 0.1,
    extra_instruction: str = "",
) -> dict:
    """带工具调用（Agent）+ AI 记忆的多模态微信群识别：先查仓库商品档案，再输出精准分仓与入库草稿。

    支持用户连续追问/纠错（prev_result + user_hint），用户补充说明优先级最高。
    """
    cfg = ai_mod._llm_config()
    if not cfg.get("api_key"):
        raise RuntimeError("未配置 LLM（config.local.json / product_rules.json 的 llm 段）")

    wh_lines = "\n".join(f"- {w['key']}: {w['name']}" for w in warehouses)
    chat_lines: list[str] = []
    plain_texts: list[str] = [group_name]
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
            if len(content) > 400:
                content = content[:400] + "…"
            chat_lines.append(f"[{t}] {sender}（{mtype}）：{content}")
            plain_texts.append(content)
    if user_hint:
        plain_texts.append(user_hint)

    today_str = date.today().isoformat()
    mem_block = _all_warehouses_memory_block(warehouses, "\n".join(plain_texts))
    followup_block = ""
    if (user_hint or "").strip():
        prev_compact = json.dumps(prev_result or {}, ensure_ascii=False)
        followup_block = (
            "\n\n【用户对上一轮识别的补充与纠错（最高优先级，必须严格按此修改，并保持 should_create_todo=true）】\n"
            f"上一轮识别结果：{prev_compact}\n"
            f"用户补充/纠错要求：{user_hint.strip()}\n"
            "请结合原始聊天、图片、仓库商品工具查询结果与用户的纠错要求，重新输出修正后的完整 JSON。"
        )
    user_text = (
        f"今天日期：{today_str}\n"
        f"微信群名称：{group_name}\n"
        f"系统分仓列表：\n{wh_lines}\n\n"
        f"本批次聊天记录（共 {len(messages)} 条，附带图片 {len(saved_images)} 张）：\n"
        + "\n".join(chat_lines)
        + mem_block
        + followup_block
        + (f"\n\n【附加核验要求】\n{extra_instruction}" if (extra_instruction or "").strip() else "")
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
    conv_msgs: list[dict[str, Any]] = [
        {"role": "system", "content": WECHAT_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]
    budget = [10]
    raw_txt = ""
    for _rnd in range(4):
        resp = client.chat.completions.create(
            model=cfg["model"],
            messages=conv_msgs,
            temperature=temperature,
            max_tokens=2600,
            tools=WECHAT_AI_TOOLS,
            tool_choice="auto",
        )
        msg = resp.choices[0].message
        tcs = list(getattr(msg, "tool_calls", None) or [])
        if not tcs:
            raw_txt = (msg.content or "").strip()
            break
        conv_msgs.append({
            "role": "assistant",
            "content": msg.content or None,
            "tool_calls": [
                {
                    "id": t.id or "",
                    "type": "function",
                    "function": {
                        "name": t.function.name or "",
                        "arguments": t.function.arguments or "{}",
                    },
                }
                for t in tcs
            ],
        })
        for t in tcs:
            tool_res = _run_wechat_ai_tool(t.function.name or "", t.function.arguments or "{}", warehouses, budget)
            conv_msgs.append({"role": "tool", "tool_call_id": t.id or "", "content": tool_res})

    if not raw_txt:
        # 轮次用尽兜底：不带工具强制输出最终 JSON
        resp = client.chat.completions.create(
            model=cfg["model"],
            messages=conv_msgs,
            temperature=temperature,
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

        # 判断待办类型：财务随手记（ledger） vs 采购/包材入库（inbound）
        raw_ledger_items = ai_out.get("ledger_items") if isinstance(ai_out.get("ledger_items"), list) else []
        todo_kind = str(ai_out.get("todo_kind") or "").strip().lower()
        if todo_kind == "ledger" or (raw_ledger_items and not (ai_out.get("inbound") or {}).get("lines")):
            todo_kind = "ledger"
        else:
            todo_kind = "inbound"

        last_t = next((str(m.get("time") or "")[:10] for m in reversed(messages) if len(str(m.get("time") or "")) >= 10), "")
        fallback_day = last_t if re.fullmatch(r"\d{4}-\d{2}-\d{2}", last_t) else date.today().isoformat()

        if todo_kind == "ledger":
            from ..ledger_ai import normalize_and_guard_ledger_items

            guarded = normalize_and_guard_ledger_items(
                raw_ledger_items,
                source_text=all_text,
                default_date=fallback_day,
                default_wh_key=wh_key if wh_key in wh_map else "hq",
                central_db=db,
            )
            draft = {
                "type": "ledger",
                "date": fallback_day,
                "items": guarded["items"],
                "total_amount": guarded["total_amount"],
                "warnings": guarded["warnings"],
            }
            if guarded["items"] and guarded["items"][0].get("warehouse_key") == "hq":
                wh_key = "hq"
        else:
            # 用目标分仓商品档案规范化入库草稿
            inbound_raw = ai_out.get("inbound") if isinstance(ai_out.get("inbound"), dict) else {}
            if not inbound_raw.get("date"):
                inbound_raw["date"] = fallback_day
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

        # 智能归并：同一微信群、同一单据日期若已有「待处理」待办，把后续补充的送货单图片/明细自动合并进同一条待办
        # （例如中午群里下单「今天200个冰」，下午供应商发手写送货单照片 -> 合并为 1 条完整待办，而不是拆成多条）
        new_date = str(draft.get("date") or "").strip()
        existing_todo = db.execute(
            select(WechatTodo)
            .where(WechatTodo.batch_id == batch.id, WechatTodo.status == "pending")
            .order_by(desc(WechatTodo.id))
            .limit(1)
        ).scalar_one_or_none()

        merge_target = None
        if todo_kind == "inbound" and not existing_todo and new_date:
            cands = db.execute(
                select(WechatTodo)
                .where(WechatTodo.group_id == batch.group_id, WechatTodo.status == "pending")
                .order_by(desc(WechatTodo.id))
                .limit(5)
            ).scalars().all()
            for cand in cands:
                try:
                    cd = json.loads(cand.draft_json or "{}")
                except Exception:
                    cd = {}
                c_date = str(cd.get("date") or "").strip()
                if c_date != new_date:
                    continue
                # 同群同日：若新批次带有效票据图片，或双方商品有重叠，则归并到同一条待办
                c_prods = {
                    (ln.get("product_id") or ln.get("product_name") or "").__str__()
                    for ln in (cd.get("lines") or [])
                }
                n_prods = {
                    (ln.get("product_id") or ln.get("product_name") or "").__str__()
                    for ln in (draft.get("lines") or [])
                }
                has_new_valid_img = any(a.get("valid") for a in attachments)
                if has_new_valid_img or (c_prods and n_prods and (c_prods & n_prods)):
                    merge_target = (cand, cd)
                    break

        if merge_target:
            cand, old_draft = merge_target
            # 1) 合并聊天原文（按行去重追加，保留完整时间线）
            old_sum = (cand.summary or "").strip()
            merged_summary = (old_sum + "\n" + summary).strip() if (old_sum and summary and summary not in old_sum) else (old_sum or summary)

            # 2) 合并附件（按 URL 去重，新来的送货单图片自动挂上）
            try:
                old_atts = json.loads(cand.attachments_json or "[]")
            except Exception:
                old_atts = []
            att_by_url = {a.get("url"): a for a in old_atts if isinstance(a, dict) and a.get("url")}
            for a in attachments:
                if a.get("url"):
                    att_by_url[a["url"]] = a
            merged_atts = list(att_by_url.values())

            # 3) 合并入库明细：带票据的新批次优先覆盖同商品行（补齐单价与准确数量），不同商品则追加
            old_lines = list(old_draft.get("lines") or [])
            new_lines = list(draft.get("lines") or [])
            has_new_valid_img = any(a.get("valid") for a in attachments)

            def _line_key(ln: dict) -> str:
                pid = int(ln.get("product_id") or 0)
                return f"id:{pid}" if pid > 0 else f"nm:{(ln.get('product_name') or '').strip()}"

            merged_lines_map: dict[str, dict] = {_line_key(ln): ln for ln in old_lines}
            for nl in new_lines:
                k = _line_key(nl)
                if k in merged_lines_map:
                    ol = merged_lines_map[k]
                    # 票据图片权威性高于口头文字，或者新行有明确单价/数量时覆盖
                    if has_new_valid_img or (float(nl.get("unit_price") or 0) > 0 and float(ol.get("unit_price") or 0) <= 0):
                        merged_lines_map[k] = nl
                    elif float(nl.get("quantity") or 0) > 0 and float(ol.get("quantity") or 0) <= 0:
                        merged_lines_map[k] = nl
                else:
                    merged_lines_map[k] = nl
            merged_draft = dict(old_draft)
            merged_draft["lines"] = list(merged_lines_map.values())
            if draft.get("supplier") and (has_new_valid_img or not merged_draft.get("supplier")):
                merged_draft["supplier"] = draft["supplier"]
            if float(draft.get("freight") or 0) > 0:
                merged_draft["freight"] = draft["freight"]
            if has_new_valid_img:
                cand.warehouse_key = wh_key
                cand.warehouse_reason = wh_reason or cand.warehouse_reason
                cand.title = title[:250]

            cand.summary = merged_summary
            cand.attachments_json = json.dumps(merged_atts, ensure_ascii=False)
            cand.draft_json = json.dumps(merged_draft, ensure_ascii=False)
            cand.ai_reason = f"{cand.ai_reason}；后续补充：{reason}"[:500] if cand.ai_reason else reason[:500]
            cand.updated_at = datetime.now()
            todo = cand
        elif existing_todo:
            existing_todo.todo_kind = todo_kind
            existing_todo.warehouse_key = wh_key
            existing_todo.warehouse_reason = wh_reason or f"自动归属 {wh_name}"
            existing_todo.title = title[:250]
            existing_todo.summary = summary
            existing_todo.ai_reason = reason[:500]
            existing_todo.draft_json = json.dumps(draft, ensure_ascii=False)
            existing_todo.attachments_json = json.dumps(attachments, ensure_ascii=False)
            existing_todo.updated_at = datetime.now()
            todo = existing_todo
        else:
            todo = WechatTodo(
                batch_id=batch.id,
                group_id=batch.group_id,
                group_name=batch.group_name,
                status="pending",
                todo_kind=todo_kind,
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

        # ---- 多轮交叉识别 + 专家团会审 → 无异议直接自动入库（仅限入库待办，且排除已合并/曾驳回单） ----
        auto_cfg = consensus_mod.get_auto_review_config()
        was_rejected = bool(getattr(todo, "rejected_at", None))
        blacklist_hit = consensus_mod.matched_blacklist_group(batch.group_name, batch.group_id, auto_cfg)
        if todo_kind == "inbound" and blacklist_hit:
            # 评审黑名单群：不调用多轮复核与专家团会审，只生成待处理待办由人工确认入库
            prev_hist = []
            if todo.review_json:
                try:
                    prev_hist = list((json.loads(todo.review_json) or {}).get("reject_history") or [])
                except Exception:
                    prev_hist = []
            todo.review_json = json.dumps(
                consensus_mod.build_review_record_payload(
                    cmp_res={},
                    panel_res=None,
                    verdict="blacklisted",
                    verdict_summary=(
                        f"群「{batch.group_name}」命中专家团评审黑名单（{blacklist_hit}）："
                        "已跳过自动评审与自动入库，请人工审核确认"
                    ),
                    prev_reject_history=prev_hist,
                ),
                ensure_ascii=False,
            )
            todo.updated_at = datetime.now()
        elif (
            todo_kind == "inbound"
            and auto_cfg.get("enabled")
            and auto_cfg.get("wechat_enabled")
            and not merge_target
            and not was_rejected
        ):
            extra_n = max(1, int(auto_cfg.get("passes") or 2) - 1)
            llm_model = str((ai_mod._llm_config() or {}).get("model") or "")
            pass_items: list[dict[str, Any]] = [
                {"pass": 1, "warehouse_key": wh_key, "draft": draft, "model": llm_model},
            ]

            def _run_extra_pass(pass_no: int) -> dict[str, Any]:
                out_i = _call_wechat_ai(
                    batch.group_name,
                    messages,
                    saved_images,
                    warehouses,
                    temperature=0.25 if pass_no == 2 else 0.35,
                    extra_instruction="这是独立复核轮次：请从头对照原图与聊天记录核实每一项商品、数量、单位、单价、日期、付款状态与归属分仓，切勿漏项或照搬臆测。",
                )
                if not out_i.get("should_create_todo"):
                    return {"pass": pass_no, "warehouse_key": "", "draft": {"type": "ignored", "lines": []}, "model": llm_model}
                wk_i = str(out_i.get("warehouse_key") or "").strip()
                if wk_i not in wh_map:
                    wk_i, _ = _fallback_warehouse_by_text(all_text + " " + batch.group_name)
                in_i = out_i.get("inbound") if isinstance(out_i.get("inbound"), dict) else {}
                if not in_i.get("date"):
                    in_i["date"] = fallback_day
                dr_i = _build_draft_for_warehouse(wk_i, in_i, all_text)
                return {"pass": pass_no, "warehouse_key": wk_i, "draft": dr_i, "model": llm_model}

            try:
                if extra_n == 1:
                    pass_items.append(_run_extra_pass(2))
                else:
                    with ThreadPoolExecutor(max_workers=extra_n) as pool:
                        futs = [pool.submit(_run_extra_pass, k) for k in range(2, 2 + extra_n)]
                        for f in futs:
                            pass_items.append(f.result())
            except Exception as pexc:  # noqa: BLE001
                log.warning("[wechat_ingest] batch=%d extra pass failed: %s", batch.id, pexc)

            wdb = get_sessionmaker(wh_key)()
            try:
                cmp_res = consensus_mod.compare_inbound_passes(pass_items, wdb, auto_cfg)
            finally:
                wdb.close()

            panel_res = None
            auto_ids: list[int] = []
            auto_codes: list[str] = []
            verdict = "need_review"
            verdict_summary = "；".join(cmp_res.get("disagreements") or [])[:240] or "多轮识别未达成一致，转人工审核"

            if cmp_res.get("consensus"):
                img_paths: list[Path] = []
                for a in attachments:
                    if a.get("url"):
                        p = ai_mod.UPLOAD_DIR / Path(a["url"]).name
                        if p.is_file():
                            img_paths.append(p)
                panel_res = consensus_mod.run_expert_panel(
                    source_label=f"微信群「{batch.group_name}」",
                    source_text=summary or all_text,
                    image_paths=img_paths,
                    warehouse_key=wh_key,
                    warehouse_name=wh_name,
                    draft=draft,
                    price_context=cmp_res.get("price_context") or [],
                )
                if panel_res.get("unanimous"):
                    valid_urls = [a["url"] for a in attachments if a.get("valid") and a.get("url")]
                    try:
                        exec_res = consensus_mod.execute_auto_inbound(
                            wh_key,
                            draft,
                            remark_prefix=f"微信群「{batch.group_name}」AI专家团自动入库",
                            attachment_urls=valid_urls,
                            operator="AI专家团",
                            sync_to_ledger=bool(auto_cfg.get("sync_to_ledger", True)),
                        )
                        auto_ids = exec_res["inbound_ids"]
                        auto_codes = exec_res["inbound_codes"]
                        verdict = "auto_approved"
                        verdict_summary = f"{len(pass_items)} 轮独立识别一致，3 位专家全票无异议，已自动入库（{'、'.join(auto_codes)}）"
                        todo.status = "auto_confirmed"
                        todo.auto_approved = True
                        todo.confirmed_inbound_ids = ",".join(str(x) for x in auto_ids)
                        todo.confirmed_by = "AI专家团"
                        todo.confirmed_at = datetime.now()
                    except Exception as aexc:  # noqa: BLE001
                        log.exception("[wechat_ingest] batch=%d auto inbound failed: %s", batch.id, aexc)
                        verdict = "need_review"
                        verdict_summary = f"自动入库写入异常，已安全转人工审核：{aexc}"[:240]
                else:
                    verdict_summary = str(panel_res.get("summary") or "专家团提出异议，转人工审核")

            prev_hist: list[dict] = []
            if todo.review_json:
                try:
                    prev_hist = list((json.loads(todo.review_json) or {}).get("reject_history") or [])
                except Exception:
                    prev_hist = []
            review_payload = consensus_mod.build_review_record_payload(
                cmp_res=cmp_res,
                panel_res=panel_res,
                verdict=verdict,
                verdict_summary=verdict_summary,
                auto_inbound_ids=auto_ids,
                auto_inbound_codes=auto_codes,
                prev_reject_history=prev_hist,
            )
            todo.review_json = json.dumps(review_payload, ensure_ascii=False)
            todo.updated_at = datetime.now()

        batch.status = "auto_confirmed" if todo.status == "auto_confirmed" else "todo_created"
        if todo.status == "auto_confirmed":
            batch.ai_reason = f"【AI专家团自动入库】{reason}"[:500]
        elif todo_kind == "inbound" and blacklist_hit:
            batch.ai_reason = f"【评审黑名单·转人工】{reason}"[:500]
        else:
            batch.ai_reason = reason[:500]
        db.commit()
        log.info(
            "[wechat_ingest] batch=%d -> todo=%d status=%s wh=%s lines=%d",
            batch.id, todo.id, todo.status, wh_key, len(draft.get("lines") or []),
        )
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
    try:
        review = json.loads(getattr(t, "review_json", "") or "{}") if getattr(t, "review_json", "") else None
    except Exception:
        review = None
    wh = wh_map.get(t.warehouse_key) or {}
    return {
        "id": t.id,
        "batch_id": t.batch_id,
        "group_id": t.group_id,
        "group_name": t.group_name,
        "status": t.status,
        "todo_kind": getattr(t, "todo_kind", "inbound") or "inbound",
        "warehouse_key": t.warehouse_key,
        "warehouse_name": "公司总部" if t.warehouse_key == "hq" else (wh.get("name") or t.warehouse_key),
        "warehouse_reason": t.warehouse_reason,
        "title": t.title,
        "summary": t.summary,
        "ai_reason": t.ai_reason,
        "draft": draft,
        "attachments": attachments,
        "confirmed_inbound_ids": [int(x) for x in (t.confirmed_inbound_ids or "").split(",") if x.strip().isdigit()],
        "confirmed_ledger_ids": [int(x) for x in (getattr(t, "confirmed_ledger_ids", "") or "").split(",") if x.strip().isdigit()],
        "confirmed_by": t.confirmed_by,
        "confirmed_at": t.confirmed_at.isoformat(timespec="seconds") if t.confirmed_at else "",
        "auto_approved": bool(getattr(t, "auto_approved", False)),
        "review": review,
        "rejected_by": getattr(t, "rejected_by", "") or "",
        "rejected_at": t.rejected_at.isoformat(timespec="seconds") if getattr(t, "rejected_at", None) else "",
        "reject_reason": getattr(t, "reject_reason", "") or "",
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
        auto_confirmed_count = int(
            db.execute(select(func.count(WechatTodo.id)).where(WechatTodo.status == "auto_confirmed")).scalar() or 0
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
            "auto_confirmed_count": auto_confirmed_count,
            "auto_review_config": consensus_mod.get_auto_review_config(),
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
    sync_to_ledger: bool = True  # 默认将已付/部分付款入库单同步记入中央管理账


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
        if todo.status in ("confirmed", "auto_confirmed"):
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
        sync_payloads: list[dict] = []
        try:
            op_name = user.name or user.username or "管理员"
            from ..services import pay_due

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
                if body.sync_to_ledger:
                    prod_obj = tdb.get(Product, rec.product_id)
                    due = pay_due(
                        rec.total_amount, getattr(rec, "adjust_amount", 0.0),
                        getattr(rec, "freight", 0.0), getattr(rec, "handling", 0.0), getattr(rec, "fee", 0.0),
                    )
                    sync_payloads.append({
                        "id": rec.id, "code": rec.code,
                        "product_name": prod_obj.name if prod_obj else (ln.product_name or ""),
                        "product_category": prod_obj.category if prod_obj else (ln.category or ""),
                        "quantity_base": rec.quantity_base,
                        "due_amount": due,
                        "paid_amount": float(getattr(rec, "paid_amount", 0.0) or 0.0),
                        "pay_status": getattr(rec, "pay_status", "paid") or "paid",
                        "supplier": rec.supplier or "", "operator": op_name,
                        "date": rec.date, "remark": rec.remark or "", "is_return": False,
                    })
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

        ledger_synced = 0
        if sync_payloads:
            from ..ledger_sync import sync_inbound_to_ledger
            for sp in sync_payloads:
                if sync_inbound_to_ledger(body.warehouse_key, sp, operator=user.name or user.username or ""):
                    ledger_synced += 1

        return {
            "ok": True,
            "warehouse_key": body.warehouse_key,
            "warehouse_name": wh_map[body.warehouse_key]["name"],
            "created_inbound_ids": created_ids,
            "created_products": created_products,
            "ledger_synced": ledger_synced,
        }
    finally:
        cdb.close()


@router.post("/todos/{todo_id}/confirm-ledger")
def confirm_ledger_todo(
    todo_id: int,
    body: dict,
    user: User = Depends(get_current_user),
):
    """确认微信群「财务随手记」待办：把草稿明细批量写入中央轻量管理账（ledger_entries）。"""
    from .ledger import AiLedgerConfirmIn, AiLedgerConfirmItem, create_ledger_entry_row
    from ..models import AdDailySpend

    cdb = _central_session()
    try:
        todo = cdb.get(WechatTodo, todo_id)
        if not todo:
            raise HTTPException(404, "待办不存在")
        if todo.status == "confirmed":
            raise HTTPException(400, "该待办已经确认入账，请勿重复操作")

        raw_items = body.get("items") if isinstance(body, dict) else None
        if not raw_items:
            draft = json.loads(todo.draft_json or "{}")
            raw_items = draft.get("items") or []
        if not raw_items:
            raise HTTPException(400, "待办中没有可入账的财务明细")

        atts = json.loads(todo.attachments_json or "[]")
        valid_urls = [a["url"] for a in atts if isinstance(a, dict) and a.get("valid") and a.get("url")]

        created_ids: list[int] = []
        created_dicts: list[dict] = []
        from .ledger import _to_dict as _ledger_to_dict
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            item = AiLedgerConfirmItem(
                **{
                    **raw,
                    "attachments": raw.get("attachments") or valid_urls,
                    "source": "wechat",
                }
            )
            from .ledger import LedgerEntryIn
            payload = LedgerEntryIn(**item.model_dump(exclude={"is_ad_spend"}))
            row = create_ledger_entry_row(cdb, payload, user.name)
            if item.is_ad_spend and row.direction == "expense" and row.nature == "period_expense":
                row.nature = "asset_transfer"
                row.remark = ((row.remark or "") + " [已转入广告花费日表，不重复计期间费用]").strip()
                cdb.add(AdDailySpend(
                    date=row.date, account_key="offline", account_label="线下/其他推广",
                    platform="offline", channel="offline", warehouse_key=row.warehouse_key,
                    sku_code="", sku_name=row.ref_product_name or "", spend=row.amount,
                    source="ai", remark=f"{row.category} {row.remark}".strip()[:255], operator=user.name,
                ))
            created_ids.append(row.id)
            created_dicts.append(_ledger_to_dict(row))

        rule = str((body or {}).get("remember_rule") or "").strip()
        if rule:
            try:
                ai_mod._remember_note(cdb, rule, "manual")
            except Exception:
                pass

        todo.status = "confirmed"
        todo.confirmed_ledger_ids = ",".join(str(i) for i in created_ids)
        todo.confirmed_by = user.name
        todo.confirmed_at = datetime.now()
        todo.updated_at = datetime.now()
        cdb.commit()
        from ..ledger_sync import mirror_ledger_to_other_expense
        for cd in created_dicts:
            mirror_ledger_to_other_expense(cd)
        return {"ok": True, "created_ledger_ids": created_ids}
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
        if todo.status in ("confirmed", "auto_confirmed"):
            raise HTTPException(400, "已入库的待办不能重新打开，请使用「驳回重判」撤回入库单")
        todo.status = "pending"
        todo.updated_at = datetime.now()
        db.commit()
        return {"ok": True}
    finally:
        db.close()


class CorrectTodoIn(BaseModel):
    hint: str


def _correct_todo_sync(todo_id: int, hint: str) -> dict:
    db = _central_session()
    try:
        todo = db.get(WechatTodo, todo_id)
        if not todo:
            raise HTTPException(404, "待办不存在")
        if todo.status in ("confirmed", "auto_confirmed"):
            raise HTTPException(400, "已入库的待办不能直接纠错，请先点击「驳回重判」撤回入库单")

        warehouses = get_warehouses()
        wh_map = {w["key"]: w for w in warehouses}
        old_draft = json.loads(todo.draft_json or "{}")
        old_atts = json.loads(todo.attachments_json or "[]")

        # 构造上下文消息：优先用原批次消息 + 合并后的 summary；附件保留当前待办全部图片
        batch = db.get(WechatIngestBatch, todo.batch_id) if todo.batch_id else None
        messages = json.loads(batch.messages_json or "[]") if batch else []
        if todo.summary:
            # 若待办经过同日归并，把完整 summary 也作为补充文本确保不丢后续消息
            messages = list(messages) + [{
                "time": "",
                "sender": "合并摘要",
                "type": "文本",
                "content": todo.summary,
            }]
        saved_images = [
            {
                "url": a.get("url") or "",
                "filename": a.get("filename") or Path(a.get("url") or "img.jpg").name,
                "sender": a.get("sender") or "",
                "time": a.get("time") or "",
            }
            for a in old_atts
            if isinstance(a, dict) and a.get("url")
        ]

        prev_result = {
            "warehouse_key": todo.warehouse_key,
            "warehouse_reason": todo.warehouse_reason,
            "title": todo.title,
            "inbound": old_draft,
        }
        ai_out = _call_wechat_ai(
            todo.group_name,
            messages,
            saved_images,
            warehouses,
            prev_result=prev_result,
            user_hint=hint,
        )

        wh_key = str(ai_out.get("warehouse_key") or "").strip()
        if wh_key not in wh_map:
            wh_key = todo.warehouse_key if todo.warehouse_key in wh_map else _valid_warehouse_key("")
        wh_reason = str(ai_out.get("warehouse_reason") or "").strip() or todo.warehouse_reason

        # 若用户纠错里包含别名/换算规则（如「1板邮政6号箱是100个」），自动写入目标分仓 AI 记忆
        mem_info = None
        wdb = get_sessionmaker(wh_key)()
        try:
            mem_info = ai_mod._remember_note(wdb, hint, "hint")
        except Exception:
            mem_info = None
        finally:
            wdb.close()

        inbound_raw = ai_out.get("inbound") if isinstance(ai_out.get("inbound"), dict) else old_draft
        if not inbound_raw.get("date"):
            inbound_raw["date"] = old_draft.get("date") or date.today().isoformat()
        context_text = (todo.summary or "") + "\n" + hint
        new_draft = _build_draft_for_warehouse(wh_key, inbound_raw, context_text)

        # 若 AI 返回了新的图片有效性判断则同步更新，否则保留原勾选
        if isinstance(ai_out.get("valid_images"), list) and old_atts:
            valid_set = set()
            for idx in ai_out.get("valid_images") or []:
                try:
                    valid_set.add(int(idx))
                except (TypeError, ValueError):
                    pass
            notes = ai_out.get("image_notes") if isinstance(ai_out.get("image_notes"), dict) else {}
            for i, a in enumerate(old_atts):
                a["valid"] = i in valid_set
                if str(i) in notes:
                    a["reason"] = str(notes[str(i)])

        todo.warehouse_key = wh_key
        todo.warehouse_reason = wh_reason
        if str(ai_out.get("title") or "").strip():
            todo.title = str(ai_out["title"]).strip()[:250]
        new_reason = str(ai_out.get("reason") or "").strip()
        todo.ai_reason = (f"已按补充「{hint[:40]}」修正：{new_reason}" if new_reason else f"已按补充「{hint[:60]}」重新识别")[:500]
        todo.draft_json = json.dumps(new_draft, ensure_ascii=False)
        todo.attachments_json = json.dumps(old_atts, ensure_ascii=False)
        todo.updated_at = datetime.now()
        db.commit()

        return {
            "ok": True,
            "todo": _todo_to_dict(todo, wh_map),
            "memory": mem_info,
        }
    finally:
        db.close()


@router.post("/todos/{todo_id}/correct")
async def correct_todo(
    todo_id: int,
    body: CorrectTodoIn,
    user: User = Depends(get_current_user),
):
    """用户对微信待办补充说明或对上一轮 AI 识别进行纠错，重新调用带工具的 AI 修正草稿。"""
    hint = (body.hint or "").strip()
    if not hint:
        raise HTTPException(400, "请先输入补充说明或纠错内容")
    return await asyncio.to_thread(_correct_todo_sync, todo_id, hint)


class RejectTodoIn(BaseModel):
    reason: str = ""
    re_recognize: bool = True


def _reject_todo_sync(todo_id: int, reason: str, re_recognize: bool, op_name: str) -> dict:
    db = _central_session()
    try:
        todo = db.get(WechatTodo, todo_id)
        if not todo:
            raise HTTPException(404, "待办不存在")
        if todo.status not in ("auto_confirmed", "confirmed"):
            raise HTTPException(400, "只有已自动入库或已确认入库的记录可以驳回重判")
        if (getattr(todo, "todo_kind", "inbound") or "inbound") != "inbound":
            raise HTTPException(400, "当前仅支持入库类待办驳回撤回")

        wh_map = _warehouse_map()
        wh_key = todo.warehouse_key
        inbound_ids = [int(x) for x in (todo.confirmed_inbound_ids or "").split(",") if x.strip().isdigit()]

        # 1) 安全撤回目标分仓已生成的入库单、库存流水、财务流水与管理账同步行
        rb = {"deleted": 0, "missing": 0, "inbound_ids": inbound_ids}
        if inbound_ids:
            try:
                rb = consensus_mod.rollback_inbounds(wh_key, inbound_ids)
            except ValueError as e:
                raise HTTPException(400, str(e))

        # 2) 更新评审留痕：保留全部多轮识别与专家团记录，并追加驳回记录
        try:
            rev = json.loads(todo.review_json or "{}") if todo.review_json else {}
        except Exception:
            rev = {}
        if not isinstance(rev, dict):
            rev = {}
        hist = list(rev.get("reject_history") or [])
        now = datetime.now()
        hist.append({
            "at": now.isoformat(timespec="seconds"),
            "by": op_name,
            "reason": reason or "人工驳回重判",
            "rolled_back_inbound_ids": inbound_ids,
            "deleted_count": rb["deleted"],
            "warehouse_key": wh_key,
        })
        rev["reject_history"] = hist
        rev["verdict"] = "rejected"
        rev["verdict_summary"] = f"已由 {op_name} 驳回重判（撤回 {rb['deleted']} 条入库单）" + (f"：{reason}" if reason else "")

        todo.status = "pending"
        todo.auto_approved = False
        todo.confirmed_inbound_ids = ""
        todo.confirmed_by = ""
        todo.confirmed_at = None
        todo.rejected_by = op_name
        todo.rejected_at = now
        todo.reject_reason = (reason or "人工驳回重判")[:500]
        todo.review_json = json.dumps(rev, ensure_ascii=False)
        todo.ai_reason = (f"【已驳回重判】{reason or '已撤回自动入库单，请重新审核'}" + (f"；原说明：{todo.ai_reason}" if todo.ai_reason else ""))[:500]
        todo.updated_at = now
        db.commit()

        # 若驳回原因本身是一条别名/换算规则，顺手写入目标分仓 AI 记忆
        mem_info = None
        if reason and wh_key in wh_map:
            wdb = get_sessionmaker(wh_key)()
            try:
                mem_info = ai_mod._remember_note(wdb, reason, "hint")
            except Exception:
                mem_info = None
            finally:
                wdb.close()

        todo_dict = _todo_to_dict(todo, wh_map)
    finally:
        db.close()

    # 3) 可选：按用户驳回意见立即重新识别（不会再次自动入库，停在待处理供人工终审）
    re_error = ""
    if re_recognize:
        try:
            prompt_hint = reason or "人工驳回了上一次自动入库结果，请仔细重新对照原图和聊天记录，核查分仓、商品、数量、单位、单价与付款状态。"
            corr = _correct_todo_sync(todo_id, prompt_hint)
            todo_dict = corr.get("todo") or todo_dict
            if corr.get("memory"):
                mem_info = corr["memory"]
        except Exception as exc:  # noqa: BLE001
            log.warning("[wechat_ingest] reject re_recognize failed for todo=%d: %s", todo_id, exc)
            re_error = str(getattr(exc, "detail", None) or exc)

    return {
        "ok": True,
        "rolled_back": rb,
        "todo": todo_dict,
        "memory": mem_info,
        "re_recognize_error": re_error,
    }


@router.post("/todos/{todo_id}/reject")
async def reject_todo(
    todo_id: int,
    body: RejectTodoIn,
    user: User = Depends(get_current_user),
):
    """驳回重判：撤回 AI 自动入库单，保留评审与驳回留痕，退回待处理并可选立即重新识别。"""
    op_name = user.name or user.username or "管理员"
    return await asyncio.to_thread(
        _reject_todo_sync, todo_id, (body.reason or "").strip(), bool(body.re_recognize), op_name
    )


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
