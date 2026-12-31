"""多轮交叉识别 + 专家团会审 + 无异议自动入库 + 安全撤回（留痕/驳回重判）。

微信群待办（wechat_ingest.py）与工作台 AI 智能录入（ai.py）共用本模块：
1. 程序化交叉比对（compare_inbound_passes）：
   - 至少 2 轮独立识别结果在分仓、日期、付款状态、附加费用及每行（商品ID/日期/单位/数量/单价）上完全一致；
   - 严禁自动新建商品、严禁歧义商品、严禁单价缺失（默认）、严禁超额、防同日同商品同数量同金额重复入库。
2. 专家团会审（run_expert_panel）：
   - 携带原始文本/图片 + 共识草稿 + 历史入库价，由 3 位虚拟评审专家（票据核验 / 仓储商品 / 财务风控）独立出具意见；
   - 任一专家有异议或模型调用异常均安全降级为「人工待办」，绝不静默误入库。
3. 自动入库与一键撤回（execute_auto_inbound / rollback_inbounds）：
   - 复用 services.create_inbound / purge_inbounds 与 ledger_sync，确保 FIFO 库存、财务流水与中央管理账完整回滚。
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from .config import load_rules
from .database import DATA_DIR, get_sessionmaker, get_warehouses
from .models import Inbound, Product
from .services import create_inbound, pay_due, purge_inbounds

log = logging.getLogger("ai_consensus")

_CFG_FILE = DATA_DIR / "ai_auto_review.json"

DEFAULT_AUTO_REVIEW_CFG: dict[str, Any] = {
    "enabled": True,             # 总开关：启用多轮交叉识别 + 专家团无异议自动入库
    "wechat_enabled": True,      # 微信群待办启用自动入库
    "ai_input_enabled": True,    # 工作台 AI 识别启用自动入库
    "passes": 2,                 # 独立识别轮数（2~3）
    "max_auto_amount": 50000.0,  # 单次自动入库金额上限（元，0 表示不限）
    "allow_zero_price": False,   # 是否允许单价为 0 自动入库（默认否，防漏价进库存）
    "sync_to_ledger": True,      # 自动入库后同步写入中央管理账
    # 评审黑名单：命中的微信群只生成「待处理」待办，跳过多轮复核 + 专家团会审 + 自动入库，
    # 由人工审核确认入库。填群名或群名关键词（包含匹配，忽略空格与大小写）。
    "blacklist_groups": [],
}


def normalize_blacklist_groups(value: Any) -> list[str]:
    """把黑名单统一成去重后的字符串列表（兼容数组 / 换行 / 逗号分隔字符串）。"""
    if isinstance(value, str):
        raw = re.split(r"[\n\r,，、;；]+", value)
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = str(item or "").strip()
        if not s:
            continue
        s = s[:100]
        key = re.sub(r"\s+", "", s).casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= 100:
            break
    return out


def get_auto_review_config() -> dict[str, Any]:
    """读取自动评审配置：默认值 <- product_rules/config.local <- data/ai_auto_review.json。"""
    out = dict(DEFAULT_AUTO_REVIEW_CFG)
    file_cfg = load_rules().get("ai_auto_review")
    if isinstance(file_cfg, dict):
        out.update(file_cfg)
    if _CFG_FILE.is_file():
        try:
            saved = json.loads(_CFG_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                out.update(saved)
        except Exception:
            pass
    out["enabled"] = bool(out.get("enabled", True))
    out["wechat_enabled"] = bool(out.get("wechat_enabled", True))
    out["ai_input_enabled"] = bool(out.get("ai_input_enabled", True))
    try:
        out["passes"] = max(2, min(3, int(out.get("passes", 2))))
    except (TypeError, ValueError):
        out["passes"] = 2
    try:
        out["max_auto_amount"] = max(0.0, float(out.get("max_auto_amount", 50000.0)))
    except (TypeError, ValueError):
        out["max_auto_amount"] = 50000.0
    out["allow_zero_price"] = bool(out.get("allow_zero_price", False))
    out["sync_to_ledger"] = bool(out.get("sync_to_ledger", True))
    out["blacklist_groups"] = normalize_blacklist_groups(out.get("blacklist_groups"))
    return out


def matched_blacklist_group(group_name: str = "", group_id: str = "", cfg: dict[str, Any] | None = None) -> str:
    """判断微信群是否命中评审黑名单：命中返回命中的黑名单词条，否则返回空串。

    匹配规则：忽略空白与大小写后，词条与群名/群ID 完全相等，或词条是群名的子串
    （例如黑名单写「云南好物清芹采购」可命中群名「云南好物清芹采购群」）。
    """
    cfg = cfg or get_auto_review_config()
    entries = normalize_blacklist_groups(cfg.get("blacklist_groups"))

    def _norm(s: Any) -> str:
        return re.sub(r"\s+", "", str(s or "")).casefold()

    names = [x for x in (_norm(group_name), _norm(group_id)) if x]
    if not names:
        return ""
    for entry in entries:
        kw = _norm(entry)
        if not kw:
            continue
        if any(kw == nm or kw in nm for nm in names):
            return entry
    return ""


def save_auto_review_config(patch: dict[str, Any]) -> dict[str, Any]:
    """持久化用户在界面修改的自动评审配置。"""
    cur = get_auto_review_config()
    for k in DEFAULT_AUTO_REVIEW_CFG:
        if k in patch:
            cur[k] = patch[k]
    cur["blacklist_groups"] = normalize_blacklist_groups(cur.get("blacklist_groups"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _CFG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _CFG_FILE)
    return get_auto_review_config()


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v if v is not None and v != "" else default)
    except (TypeError, ValueError):
        return default


def _pass_snapshot(pass_no: int, warehouse_key: str, draft: dict, model: str = "") -> dict:
    """提炼单轮识别的精简快照（用于留痕展示，不存冗余大字段）。"""
    lines = []
    for ln in (draft or {}).get("lines") or []:
        lines.append({
            "product_id": int(ln.get("product_id") or 0),
            "product_name": str(ln.get("product_name") or ln.get("recognized_name") or ln.get("raw_name") or "").strip(),
            "matched": bool(ln.get("matched")) and int(ln.get("product_id") or 0) > 0,
            "quantity": round(_f(ln.get("quantity")), 4),
            "unit": str(ln.get("unit") or "").strip(),
            "unit_price": round(_f(ln.get("unit_price")), 4),
            "date": str(ln.get("date") or (draft or {}).get("date") or "").strip(),
            "price_from_history": bool(ln.get("price_from_history")),
        })
    return {
        "pass": pass_no,
        "model": model,
        "type": str((draft or {}).get("type") or "").strip(),
        "warehouse_key": warehouse_key,
        "date": str((draft or {}).get("date") or "").strip(),
        "supplier": str((draft or {}).get("supplier") or "").strip(),
        "pay_status": str((draft or {}).get("pay_status") or "paid").strip(),
        "freight": round(_f((draft or {}).get("freight")), 2),
        "handling": round(_f((draft or {}).get("handling")), 2),
        "fee": round(_f((draft or {}).get("fee")), 2),
        "adjust_amount": round(_f((draft or {}).get("adjust_amount")), 2),
        "lines": lines,
    }


def _canonical_lines(draft: dict) -> list[tuple]:
    doc_date = str((draft or {}).get("date") or "").strip()
    out = []
    for ln in (draft or {}).get("lines") or []:
        out.append((
            int(ln.get("product_id") or 0),
            str(ln.get("date") or doc_date).strip(),
            str(ln.get("unit") or "").strip(),
            round(_f(ln.get("quantity")), 4),
            round(_f(ln.get("unit_price")), 4),
        ))
    out.sort()
    return out


def compare_inbound_passes(
    passes: list[dict[str, Any]],
    warehouse_db: Session | None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对多轮独立识别结果执行程序化交叉比对 + 硬性安全门禁检查。

    passes 每项格式: {"pass": 1, "warehouse_key": "wh01", "draft": {...}, "model": "..."}
    """
    cfg = cfg or get_auto_review_config()
    disagreements: list[str] = []
    snapshots = [
        _pass_snapshot(int(p.get("pass") or (i + 1)), str(p.get("warehouse_key") or ""), p.get("draft") or {}, str(p.get("model") or ""))
        for i, p in enumerate(passes)
    ]

    if len(passes) < 2:
        disagreements.append("有效独立识别轮数不足 2 轮，无法达成交叉共识")
        return {"consensus": False, "disagreements": disagreements, "total_amount": 0.0, "pass_snapshots": snapshots, "price_context": []}

    # 1) 所有轮次必须均为有效入库单且无澄清待选项
    for i, p in enumerate(passes, 1):
        d = p.get("draft") or {}
        if d.get("type") != "inbound":
            disagreements.append(f"第 {i} 轮识别类型不是入库单（{d.get('type') or '空'}）")
        if d.get("status") == "need_clarification":
            disagreements.append(f"第 {i} 轮存在待确认澄清项")
        if not (d.get("lines") or []):
            disagreements.append(f"第 {i} 轮未识别出商品明细")

    wh_keys = {str(p.get("warehouse_key") or "").strip() for p in passes}
    if len(wh_keys) != 1 or not next(iter(wh_keys)):
        disagreements.append(f"各轮分仓归属不一致：{', '.join(sorted(wh_keys)) or '空'}")

    base = passes[0].get("draft") or {}
    base_wh = str(passes[0].get("warehouse_key") or "").strip()
    base_pay = str(base.get("pay_status") or "paid").strip()
    base_lines = base.get("lines") or []

    # 2) 单头字段一致性（付款状态 / 附加费用）
    for i, p in enumerate(passes[1:], 2):
        d = p.get("draft") or {}
        if str(d.get("pay_status") or "paid").strip() != base_pay:
            disagreements.append(f"付款状态不一致：第1轮 {base_pay} vs 第{i}轮 {d.get('pay_status')}")
        for fk, label in (("freight", "运费"), ("handling", "装卸费"), ("fee", "手续费"), ("adjust_amount", "调整金额"), ("paid_amount", "已付金额")):
            v1, v2 = _f(base.get(fk)), _f(d.get(fk))
            if abs(v1 - v2) > 0.02:
                disagreements.append(f"{label}不一致：第1轮 ¥{v1:.2f} vs 第{i}轮 ¥{v2:.2f}")

    # 3) 逐行严格匹配与跨轮一致性检查
    base_canon = _canonical_lines(base)
    for i, p in enumerate(passes[1:], 2):
        other_canon = _canonical_lines(p.get("draft") or {})
        if len(other_canon) != len(base_canon):
            disagreements.append(f"明细行数不一致：第1轮 {len(base_canon)} 行 vs 第{i}轮 {len(other_canon)} 行")
            continue
        for idx, (a, b) in enumerate(zip(base_canon, other_canon), 1):
            if a[0] != b[0]:
                disagreements.append(f"第 {idx} 行匹配商品不一致（ID {a[0]} vs {b[0]}）")
            if a[1] != b[1]:
                disagreements.append(f"第 {idx} 行日期不一致（{a[1]} vs {b[1]}）")
            if a[2] != b[2]:
                disagreements.append(f"第 {idx} 行单位不一致（{a[2]} vs {b[2]}）")
            if abs(a[3] - b[3]) > 1e-4:
                disagreements.append(f"第 {idx} 行数量不一致（{a[3]} vs {b[3]}）")
            if abs(a[4] - b[4]) > 0.01:
                disagreements.append(f"第 {idx} 行单价不一致（¥{a[4]} vs ¥{b[4]}）")

    # 4) 单行安全门禁 + 历史价参照 + 防重检查
    today_d = date.today()
    max_future = today_d + timedelta(days=7)
    total_amount = _f(base.get("freight")) + _f(base.get("handling")) + _f(base.get("fee")) + _f(base.get("adjust_amount"))
    price_context: list[dict[str, Any]] = []

    for idx, ln in enumerate(base_lines, 1):
        pid = int(ln.get("product_id") or 0)
        pname = str(ln.get("product_name") or ln.get("recognized_name") or f"第{idx}行").strip()
        qty = _f(ln.get("quantity"))
        price = _f(ln.get("unit_price"))
        unit = str(ln.get("unit") or "").strip()
        row_date = str(ln.get("date") or base.get("date") or "").strip()

        if pid <= 0 or not ln.get("matched") or ln.get("new_product") or ln.get("auto_created"):
            disagreements.append(f"「{pname}」未匹配到本仓已有商品（需人工确认或建档）")
        if ln.get("ambiguous"):
            disagreements.append(f"「{pname}」存在多个候选商品歧义，需人工指定")
        if qty <= 0:
            disagreements.append(f"「{pname}」数量为 {qty}（必须大于 0）")
        if price < 0:
            disagreements.append(f"「{pname}」单价异常（{price}）")
        elif price == 0 and not cfg.get("allow_zero_price", False):
            disagreements.append(f"「{pname}」单价为 0 且无可用历史单价，需人工补充")
        if not unit:
            disagreements.append(f"「{pname}」缺少计量单位")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", row_date):
            disagreements.append(f"「{pname}」单据日期无效（{row_date or '空'}）")
        else:
            try:
                parsed_d = date.fromisoformat(row_date)
                if parsed_d > max_future:
                    disagreements.append(f"「{pname}」日期 {row_date} 超出合理未来范围")
            except ValueError:
                disagreements.append(f"「{pname}」日期格式非法（{row_date}）")

        line_total = round(qty * price, 2)
        total_amount += line_total

        # 查目标分仓真实档案：校验单位合法性、取历史入库价、防同日重复入库
        if warehouse_db is not None and pid > 0:
            prod = warehouse_db.get(Product, pid)
            if not prod or not prod.is_active:
                disagreements.append(f"「{pname}」(ID={pid}) 在目标分仓不存在或已停用")
            else:
                valid_units = {prod.base_unit, prod.default_unit} | set((prod.conversions or {}).keys())
                valid_units.discard("")
                if unit and valid_units and unit not in valid_units:
                    disagreements.append(f"「{prod.name}」单位「{unit}」未在档案换算中配置（已有：{'/'.join(sorted(valid_units))}）")
                last_in = warehouse_db.execute(
                    select(Inbound)
                    .where(Inbound.product_id == pid, Inbound.is_return.is_(False), Inbound.unit_price > 0)
                    .order_by(desc(Inbound.date), desc(Inbound.id))
                    .limit(1)
                ).scalar_one_or_none()
                price_context.append({
                    "product_id": pid,
                    "product_name": prod.name,
                    "category": prod.category,
                    "base_unit": prod.base_unit,
                    "conversions": prod.conversions or {},
                    "draft_unit": unit,
                    "draft_qty": qty,
                    "draft_price": price,
                    "price_from_history": bool(ln.get("price_from_history")),
                    "price_defaulted": bool(ln.get("price_defaulted")),
                    "price_source": _price_source_label(ln),
                    "last_inbound": (
                        {
                            "date": last_in.date,
                            "unit": last_in.unit,
                            "unit_price": round(float(last_in.unit_price), 4),
                            "quantity": round(float(last_in.quantity), 4),
                            "supplier": last_in.supplier,
                        }
                        if last_in
                        else None
                    ),
                })
                # 防重：同日、同商品、同数量、同金额的非退货入库单已存在时拦截
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", row_date):
                    same_day = warehouse_db.execute(
                        select(Inbound).where(
                            Inbound.product_id == pid,
                            Inbound.date == row_date,
                            Inbound.is_return.is_(False),
                        )
                    ).scalars().all()
                    for ex in same_day:
                        if (
                            (ex.unit or "").strip() == unit
                            and abs(float(ex.quantity or 0.0) - qty) <= 1e-4
                            and abs(float(ex.total_amount or 0.0) - line_total) <= 0.02
                        ):
                            disagreements.append(
                                f"目标分仓 {row_date} 已存在同商品同数量同金额入库单（{ex.code}），为防重复请人工核对"
                            )
                            break

    total_amount = round(total_amount, 2)
    max_amt = float(cfg.get("max_auto_amount") or 0.0)
    if max_amt > 0 and total_amount > max_amt:
        disagreements.append(f"本次预估入库总额 ¥{total_amount:.2f} 超过自动入库上限 ¥{max_amt:.2f}")

    # 去重保持顺序
    uniq_dis = list(dict.fromkeys(disagreements))
    return {
        "consensus": len(uniq_dis) == 0,
        "disagreements": uniq_dis,
        "total_amount": total_amount,
        "warehouse_key": base_wh,
        "pass_snapshots": snapshots,
        "price_context": price_context,
    }


EXPERT_PANEL_PROMPT = """你是「企业台账系统」的入库自动审批专家团（3 位独立评审专家）。
当前有 2 轮独立 AI 识别已对同一份原始材料（微信群送货消息/聊天文字/票据图片）达成了一致的入库草稿。
你的职责是**只拦会造成错账的风险**；对系统规则允许的正常兜底情形应认可通过，不要吹毛求疵。

【必须遵守的系统口径】
1. **来源合法性**：微信群里的明确送货/发货/到货指令（如「今天给我送150个冰袋」）以及送货单/销货单/对账单/到货照片，都是系统认可的有效入库来源。**不得**仅因「原文是送货指令而非到货确认」「没有正式单据」「原文没写单价/供应商/付款方式」就投反对票。
2. **包材没有 SKU**：分类为「包材」（包材 = 纸箱、泡沫箱、冰袋、保温袋、自封袋、胶带、网套等）的商品在系统里**按名称建档、不维护 SKU/编码、通常也不按规格拆档**（例如档案里只有一个「冰袋」）。草稿按名称匹配到唯一包材商品即视为正确。**禁止**以「缺少 SKU」「未写/未匹配规格」「群名或口语里的规格（如 400 克扁）没体现」为由提出异议；只有当同一分仓存在多个同名或高度相似的包材候选、草稿选错/有歧义，或草稿商品与材料明显不是同一种东西时，仓储商品专家才提出异议。
3. **单价来源**：草稿每行带 `price_source`：
   - 「原文」= 材料里明确写出的单价；
   - 「系统最近价兜底（非原文）」= 原文没写单价，系统按该商品最近入库价/参考价自动回填，属于规则允许的默认值，**不是 AI 臆测**；只要与参照的历史价基本吻合（偏差在 30% 以内）就应认可；
   - 「缺失」= 原文无单价且无历史价（单价为 0），此时才构成财务异议。
   只有：单价与历史价明显偏离（>30%）、无依据却出现正数单价、或「数量×单价 + 运费/装卸/手续费/调整」算错时，财务风控专家才反对。
4. **付款状态与供应商**：原文未提赊欠/未付时，`pay_status=paid` 是系统默认值，不代表材料声称已付款，**不得**以「paid 但金额为 0 / 没有付款凭证」或「没有供应商」为由反对；供应商可来自发件人昵称/群名。只有原文明确说欠款/未付而草稿为 paid，或已付金额与应付总额矛盾时，才提出财务异议。
5. **评审基调**：以「无错账风险即通过」为标准。异议必须写明具体、可核对的风险点（哪一行/哪个字段错了、会造成什么错账），不能只写「需确认」「需人工」「资料不足」。

三位专家分工：
1. **票据核验专家**：对照原图/原文核对品名、数量、单位、单价、小计、日期、运费、供应商与草稿是否一致；确认材料确实对应本次送货/到货/采购入库（而非设计图稿、纯询价、库存播报、未确认的计划、闲聊），无漏行或数字看错（如把规格编号 6号/400g 错当数量）。
2. **仓储商品专家**：核对目标分仓归属、匹配到的正式商品名称与单位换算是否准确，确认不存在串仓、选错商品、或箱/板/个/斤/公斤单位口径混淆（包材无 SKU、无规格拆档属正常，见口径 2）。
3. **财务风控专家**：核对付款状态、单价与历史入库价是否合理（单价兜底与 paid 默认值属正常，见口径 3、4）、金额是否自洽、是否存在拆分或重复入账风险。

规则：
- 仅当存在**具体、可核对的错账风险**时才设 `approved: false`，并在 comment 写明具体理由；
- 属于上述正常兜底/允许情形的，应设 `approved: true`；
- 3 位专家全部 `approved: true` 时才可设 `unanimous: true`；
- 只输出一个紧凑 JSON 对象，不要 markdown 代码块，不要多余解释：
{
  "experts": [
    {"role": "票据核验专家", "approved": true, "comment": "简明核验依据（30字内）"},
    {"role": "仓储商品专家", "approved": true, "comment": "简明核验依据（30字内）"},
    {"role": "财务风控专家", "approved": true, "comment": "简明核验依据（30字内）"}
  ],
  "unanimous": true,
  "summary": "一句总结会审结论"
}"""


def _is_pack_category(cat: Any) -> bool:
    """草稿行的分类是否属于包材（兼容 AI 分类 pack 与档案分类 包材/耗材/包装）。"""
    c = str(cat or "").strip()
    return c in ("pack", "包材", "耗材", "包装", "包装材料")


def _expert_category_label(cat: Any) -> str:
    """把草稿行的 AI 分类标识翻成专家能看懂的中文分类。"""
    c = str(cat or "").strip()
    if _is_pack_category(c):
        return "包材"
    return {"stock": "库存商品", "order": "订单商品", "labor": "人工"}.get(c, c)


def _price_source_label(ln: dict) -> str:
    """告诉专家草稿单价的来源：原文 / 系统最近价兜底 / 缺失。"""
    price = _f(ln.get("unit_price"))
    if price <= 0:
        return "缺失（原文无单价且无历史价）"
    if ln.get("price_from_history") or ln.get("price_defaulted"):
        return "系统最近价兜底（非原文）"
    return "原文"


def run_expert_panel(
    *,
    source_label: str,
    source_text: str,
    image_paths: list[Path],
    warehouse_key: str,
    warehouse_name: str,
    draft: dict,
    price_context: list[dict],
) -> dict[str, Any]:
    """召集 3 位专家对达成共识的入库草稿进行多模态会审。任一异议或异常均返回 unanimous=False。"""
    from .routers import ai as ai_mod

    cfg = ai_mod._llm_config()
    if not cfg.get("api_key"):
        return {
            "experts": [],
            "unanimous": False,
            "summary": "未配置大模型，无法执行专家团会审",
        }

    compact_draft = {
        "warehouse": f"{warehouse_key} ({warehouse_name})",
        "date": draft.get("date") or "",
        "supplier": draft.get("supplier") or "",
        "pay_status": draft.get("pay_status") or "paid",
        "paid_amount": _f(draft.get("paid_amount")),
        "freight": _f(draft.get("freight")),
        "handling": _f(draft.get("handling")),
        "fee": _f(draft.get("fee")),
        "adjust_amount": _f(draft.get("adjust_amount")),
        "remark": draft.get("remark") or "",
        "lines": [
            {
                "product_id": ln.get("product_id"),
                "product_name": ln.get("product_name"),
                "raw_name": ln.get("recognized_name") or ln.get("raw_name") or "",
                "category": _expert_category_label(ln.get("category")),
                "is_packaging_material": _is_pack_category(ln.get("category")),
                "matched": bool(ln.get("matched")) and int(ln.get("product_id") or 0) > 0,
                "quantity": ln.get("quantity"),
                "unit": ln.get("unit"),
                "unit_price": ln.get("unit_price"),
                "price_source": _price_source_label(ln),
                "price_from_history": bool(ln.get("price_from_history")),
                "price_defaulted": bool(ln.get("price_defaulted")),
                "date": ln.get("date") or draft.get("date") or "",
            }
            for ln in (draft.get("lines") or [])
        ],
    }

    wh_lines = "\n".join(f"- {w['key']}: {w['name']}" for w in get_warehouses())
    user_txt = (
        f"来源：{source_label}\n"
        f"系统分仓列表：\n{wh_lines}\n\n"
        f"【原始输入 / 聊天记录】\n{(source_text or '(纯图片输入)')[:3000]}\n\n"
        f"【2 轮识别达成共识的入库草稿】\n{json.dumps(compact_draft, ensure_ascii=False, indent=2)}\n\n"
        f"【系统商品档案与历史最近入库价参照】\n{json.dumps(price_context, ensure_ascii=False, indent=2)}\n\n"
        "注意：草稿中 is_packaging_material=true 的就是「包材」，该类商品在系统里按名称匹配、不维护 SKU 与规格档；"
        "price_source 为「系统最近价兜底（非原文）」的单价属于规则允许的兜底；pay_status=paid 在原文未提付款时为默认值。"
        "请按系统口径逐一独立评审并严格按要求输出 JSON。"
    )
    content: list[dict[str, Any]] = [{"type": "text", "text": user_txt}]
    for i, p in enumerate(image_paths[:4]):
        try:
            if p.is_file():
                uri = ai_mod._image_data_uri(p.read_bytes(), p.name)
                content.append({"type": "text", "text": f"附原始图片 {i}（{p.name}）："})
                content.append({"type": "image_url", "image_url": {"url": uri}})
        except Exception:
            pass

    try:
        client = ai_mod._make_client(cfg)
        resp = client.chat.completions.create(
            model=cfg["model"],
            messages=[
                {"role": "system", "content": EXPERT_PANEL_PROMPT},
                {"role": "user", "content": content},
            ],
            temperature=0.05,
            max_tokens=1000,
        )
        raw = (resp.choices[0].message.content or "").strip()
        parsed = ai_mod._extract_json(raw)
    except Exception as exc:  # noqa: BLE001
        log.warning("[ai_consensus] expert panel call failed: %s", exc)
        return {
            "experts": [],
            "unanimous": False,
            "summary": f"专家团会审调用失败，安全转为人工审核（{type(exc).__name__}）",
        }

    raw_experts = parsed.get("experts") if isinstance(parsed, dict) else None
    experts: list[dict[str, Any]] = []
    if isinstance(raw_experts, list):
        for ex in raw_experts[:5]:
            if not isinstance(ex, dict):
                continue
            experts.append({
                "role": str(ex.get("role") or "评审专家").strip(),
                "approved": bool(ex.get("approved") is True),
                "comment": str(ex.get("comment") or "").strip()[:200],
            })

    all_ok = len(experts) >= 3 and all(e["approved"] for e in experts) and (parsed.get("unanimous") is True)
    summary = str((parsed or {}).get("summary") or "").strip()[:240]
    if not summary:
        if all_ok:
            summary = "3 位专家全票无异议通过"
        else:
            objections = [f"{e['role']}：{e['comment']}" for e in experts if not e["approved"] and e["comment"]]
            summary = ("专家提出异议：" + "；".join(objections))[:240] if objections else "专家团未全票通过，转人工复核"
    return {
        "experts": experts,
        "unanimous": all_ok,
        "summary": summary,
    }


def execute_auto_inbound(
    warehouse_key: str,
    draft: dict,
    *,
    remark_prefix: str,
    attachment_urls: list[str] | None = None,
    operator: str = "AI专家团",
    sync_to_ledger: bool = True,
) -> dict[str, Any]:
    """把已通过多轮共识 + 专家团会审的入库草稿正式写入目标分仓（并同步管理账）。"""
    remark_parts: list[str] = []
    base_remark = str(draft.get("remark") or "").strip()
    if base_remark:
        remark_parts.append(base_remark)
    if remark_prefix and remark_prefix not in base_remark:
        remark_parts.append(remark_prefix)
    for url in attachment_urls or []:
        u = str(url or "").strip()
        if u.startswith("/uploads/") and u not in remark_parts:
            remark_parts.append(u)
    full_remark = "\n".join(remark_parts)

    tdb = get_sessionmaker(warehouse_key)()
    created_ids: list[int] = []
    created_codes: list[str] = []
    sync_payloads: list[dict] = []
    try:
        doc_date = str(draft.get("date") or date.today().isoformat()).strip()
        supplier = str(draft.get("supplier") or "").strip()
        pay_status = str(draft.get("pay_status") or "paid").strip() or "paid"
        lines = draft.get("lines") or []
        if not lines:
            raise ValueError("入库明细为空")

        for idx, ln in enumerate(lines):
            pid = int(ln.get("product_id") or 0)
            if pid <= 0:
                raise ValueError(f"第 {idx + 1} 行缺少有效 product_id")
            is_first = idx == 0
            # 单行若有独立费用则优先取行字段，否则挂在第一行避免重复计费
            row_freight = _f(ln.get("freight")) if ln.get("freight") is not None else (_f(draft.get("freight")) if is_first else 0.0)
            row_handling = _f(ln.get("handling")) if ln.get("handling") is not None else (_f(draft.get("handling")) if is_first else 0.0)
            row_fee = _f(ln.get("fee")) if ln.get("fee") is not None else (_f(draft.get("fee")) if is_first else 0.0)
            row_adjust = _f(ln.get("adjust_amount")) if ln.get("adjust_amount") is not None else (_f(draft.get("adjust_amount")) if is_first else 0.0)
            row_paid = _f(ln.get("paid_amount")) if ln.get("paid_amount") is not None else (_f(draft.get("paid_amount")) if is_first else 0.0)
            row_pay_status = str(ln.get("pay_status") or pay_status).strip() or pay_status

            payload = {
                "product_id": pid,
                "unit": str(ln.get("unit") or "个").strip() or "个",
                "quantity": _f(ln.get("quantity")),
                "unit_price": _f(ln.get("unit_price")),
                "supplier": supplier,
                "operator": operator,
                "date": str(ln.get("date") or doc_date).strip() or doc_date,
                "remark": full_remark,
                "pay_status": row_pay_status,
                "paid_amount": row_paid,
                "adjust_amount": row_adjust,
                "freight": row_freight,
                "handling": row_handling,
                "fee": row_fee,
            }
            rec = create_inbound(tdb, payload, operator=operator)
            created_ids.append(rec.id)
            created_codes.append(rec.code)
            if sync_to_ledger:
                prod_obj = tdb.get(Product, rec.product_id)
                due = pay_due(
                    rec.total_amount,
                    getattr(rec, "adjust_amount", 0.0),
                    getattr(rec, "freight", 0.0),
                    getattr(rec, "handling", 0.0),
                    getattr(rec, "fee", 0.0),
                )
                sync_payloads.append({
                    "id": rec.id,
                    "code": rec.code,
                    "product_name": prod_obj.name if prod_obj else str(ln.get("product_name") or ""),
                    "product_category": prod_obj.category if prod_obj else str(ln.get("category") or ""),
                    "quantity_base": rec.quantity_base,
                    "due_amount": due,
                    "paid_amount": float(getattr(rec, "paid_amount", 0.0) or 0.0),
                    "pay_status": getattr(rec, "pay_status", "paid") or "paid",
                    "supplier": rec.supplier or "",
                    "operator": operator,
                    "date": rec.date,
                    "remark": rec.remark or "",
                    "is_return": False,
                })
        tdb.commit()
    except Exception:
        tdb.rollback()
        raise
    finally:
        tdb.close()

    ledger_synced = 0
    if sync_payloads:
        from .ledger_sync import sync_inbound_to_ledger
        for sp in sync_payloads:
            if sync_inbound_to_ledger(warehouse_key, sp, operator=operator):
                ledger_synced += 1

    return {
        "inbound_ids": created_ids,
        "inbound_codes": created_codes,
        "ledger_synced": ledger_synced,
    }


def rollback_inbounds(warehouse_key: str, inbound_ids: list[int]) -> dict[str, Any]:
    """安全撤回自动生成的入库单：校验退货/运费挂靠 -> 删除主单与库存/财务流水 -> 重算商品 FIFO -> 清理管理账同步行。"""
    ids = [int(i) for i in inbound_ids if int(i) > 0]
    if not ids:
        return {"deleted": 0, "missing": 0, "inbound_ids": []}

    tdb = get_sessionmaker(warehouse_key)()
    try:
        blocked_ret = [
            code
            for (code,) in tdb.execute(
                select(Inbound.code).where(
                    Inbound.return_of_id.in_(ids),
                    Inbound.is_return.is_(True),
                )
            ).all()
        ]
        if blocked_ret:
            raise ValueError("以下入库单已有退货单，请先删除退货单后再驳回：" + "、".join(blocked_ret[:5]))
        deleted, missing, _affected = purge_inbounds(tdb, ids)
        tdb.commit()
    except Exception:
        tdb.rollback()
        raise
    finally:
        tdb.close()

    from .ledger_sync import delete_synced_ledger_entries
    delete_synced_ledger_entries(
        [f"inbound:{warehouse_key}:{i}" for i in ids]
        + [f"inbound_return:{warehouse_key}:{i}" for i in ids]
    )
    return {"deleted": deleted, "missing": missing, "inbound_ids": ids}


def build_review_record_payload(
    *,
    cmp_res: dict[str, Any],
    panel_res: dict[str, Any] | None,
    verdict: str,
    verdict_summary: str,
    auto_inbound_ids: list[int] | None = None,
    auto_inbound_codes: list[str] | None = None,
    prev_reject_history: list[dict] | None = None,
) -> dict[str, Any]:
    """构造统一的评审留痕 JSON 结构（供前端渲染多轮对比、专家意见与驳回历史）。"""
    return {
        "version": 1,
        "reviewed_at": datetime.now().isoformat(timespec="seconds"),
        "passes": cmp_res.get("pass_snapshots") or [],
        "consensus": bool(cmp_res.get("consensus")),
        "disagreements": list(cmp_res.get("disagreements") or []),
        "total_amount": float(cmp_res.get("total_amount") or 0.0),
        "experts": list((panel_res or {}).get("experts") or []),
        "expert_unanimous": bool((panel_res or {}).get("unanimous")),
        "expert_summary": str((panel_res or {}).get("summary") or ""),
        "verdict": verdict,  # auto_approved / need_review / rejected / disabled / blacklisted
        "verdict_summary": verdict_summary,
        "auto_inbound_ids": list(auto_inbound_ids or []),
        "auto_inbound_codes": list(auto_inbound_codes or []),
        "reject_history": list(prev_reject_history or []),
    }
