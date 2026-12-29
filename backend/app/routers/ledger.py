"""中央轻量管理账（ledger_entries）：公司总部 + 各分仓统一记账底座。

设计原则：
1. 7 种清晰会计性质（nature），财务利润表与库存彻底解耦，取代靠字符串猜与用负数存收入：
   - goods_purchase  : 货款/包材/代发实付（采货货款、代发结款、包材采购及进货大车运费实付，直接计入成本，不依赖入库单）
   - period_expense  : 当期期间费用（直接进发生月利润表）
   - amortize        : 跨期待摊费用（按起止月份均摊进各月利润表）
   - asset_transfer  : 押金 / 预付 / 广告费充值 / 内部划转（绝不进利润表，只反映在资产/预付区）
   - labor_settle    : 实发工资/人工（解耦财务口径实发全额进利润表，支持总部与分仓；旧口径下用于估实调差）
   - express_settle  : 物流/快递实付（未导京东月结账单时进财务利润表；导入后自动跳过防重复扣减）
   - defect_recovery : 残次品 / 尾货变现及其他非销售收入（免填重量/单价，直接增利）
2. 归属维度：具体分仓（warehouse_key）或公司总部（scope_type="hq", warehouse_key="hq"）。
3. 存储在默认中央库（DEFAULT_WAREHOUSE_KEY），天然继承在线备份与 WAL 机制。
"""
from __future__ import annotations

import json
import re
from datetime import date as _date
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import (
    DEFAULT_WAREHOUSE_KEY,
    current_warehouse_name,
    get_current_key,
    get_db_central,
    get_sessionmaker,
    get_warehouses,
    key_exists,
)
from ..finance.cache import invalidate_finance
from ..models import (
    AdDailySpend,
    FinanceMonthAdjust,
    LedgerEntry,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    User,
)
from ..services import (
    INBOUND_FEE_EXPENSE_REF,
    INBOUND_FEE_PENDING_REF,
    INBOUND_FEE_REF,
)

router = APIRouter(prefix="/api", tags=["ledger"])

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
HQ_KEY = "hq"

LEDGER_NATURES: dict[str, dict] = {
    "goods_purchase": {
        "label": "货款/包材/代发实付",
        "direction": "expense",
        "desc": "采货货款、代发结款、纸箱/泡沫箱/冰袋等包材采购及进货大车运费实付，解耦财务口径直接计入货品采购成本，不依赖仓库入库单",
    },
    "period_expense": {
        "label": "当期期间费用",
        "direction": "expense",
        "desc": "水电、垃圾、网线、单月房租、售后赔付、增值税、代理费、办公杂费等，直接进当月利润表",
    },
    "amortize": {
        "label": "跨期待摊费用",
        "direction": "expense",
        "desc": "半年房租、季度房租、办公设备等，按起止月份自动均摊进各月利润表",
    },
    "asset_transfer": {
        "label": "押金/预付/划转",
        "direction": None,  # 支出或退回均可，绝不进利润表
        "desc": "广告费充值、房租押金、保证金、股东注资/分红等，只记资产/预付余额，绝不进利润表",
    },
    "labor_settle": {
        "label": "实发工资/人工",
        "direction": "expense",
        "desc": "实发工资与人工支出（分仓打包或总部运营均可），解耦财务口径实发全额进利润表；同时可供运营预估人工对比核对",
    },
    "express_settle": {
        "label": "物流/快递实付",
        "direction": "expense",
        "desc": "月结快递账单实付；若当月未导入京东物流账单则直接计入财务利润表，导入京东账单后自动优先采用账单总额防重复扣减",
    },
    "defect_recovery": {
        "label": "残次品/其他收入",
        "direction": "income",
        "desc": "残次货品打包卖出、废纸箱变现、供应商破损赔偿等，无需强制填重量单价，解耦财务口径直接增利（无需依赖盘点结转）",
    },
}

PRESET_LEDGER_CATEGORIES: dict[str, list[str]] = {
    "goods_purchase": ["采货货款", "代发结款", "包材采购", "产地直采", "进货大车运费", "装卸费", "货品样品费"],
    "period_expense": [
        "仓库水电", "仓库垃圾", "网线费", "办公室房租", "办公室杂费",
        "售后赔付", "增值税", "财务代理费", "转账手续费",
        "设备维修", "系统接口费", "其他费用",
    ],
    "amortize": ["仓库房租(跨期)", "办公室房租(跨期)", "办公设备/桌椅", "软件年费", "装修待摊"],
    "asset_transfer": ["广告费充值", "房租押金", "平台保证金", "押金退回", "内部划转"],
    "labor_settle": ["打包月结工资", "源头直发工资", "入仓工资", "临时工资", "总部/运营工资"],
    "express_settle": ["京东快递月结", "顺丰/其他快递月结"],
    "defect_recovery": ["残次品变现", "尾货处理", "供应商补偿", "废品/纸箱收入", "其他收入"],
}


class LedgerEntryIn(BaseModel):
    date: str
    direction: str = "expense"  # expense / income
    nature: str = "period_expense"
    category: str
    amount: float
    fee: float = 0.0
    scope_type: str = "warehouse"  # warehouse / hq
    warehouse_key: str = "hq"
    amort_start_month: str = ""
    amort_end_month: str = ""
    settle_month: str = ""
    pay_status: str = "paid"  # paid / unpaid
    ref_product_name: str = ""
    ref_product_id: int | None = None
    quantity: float = 0.0
    unit: str = ""
    unit_price: float = 0.0
    sync_product_cost: bool = False
    counterparty: str = ""
    remark: str = ""
    attachments: list[str] = []
    source: str = "manual"


class LedgerEntryUpdate(BaseModel):
    """管理账局部/全量编辑入参：未显式传入的 pay_status / attachments / direction 保留原值。"""
    date: str | None = None
    direction: str | None = None
    nature: str | None = None
    category: str | None = None
    amount: float | None = None
    fee: float | None = None
    scope_type: str | None = None
    warehouse_key: str | None = None
    amort_start_month: str | None = None
    amort_end_month: str | None = None
    settle_month: str | None = None
    pay_status: str | None = None
    ref_product_name: str | None = None
    ref_product_id: int | None = None
    quantity: float | None = None
    unit: str | None = None
    unit_price: float | None = None
    sync_product_cost: bool | None = None
    counterparty: str | None = None
    remark: str | None = None
    attachments: list[str] | None = None
    source: str | None = None


# ---------------- 月份与跨期摊销工具 ----------------

def month_list(start_ym: str, end_ym: str) -> list[str]:
    """返回 [start_ym, end_ym] 闭区间内的所有 YYYY-MM 字符串。"""
    if not (MONTH_RE.match(start_ym or "") and MONTH_RE.match(end_ym or "")):
        return []
    sy, sm = int(start_ym[:4]), int(start_ym[5:7])
    ey, em = int(end_ym[:4]), int(end_ym[5:7])
    if (sy, sm) > (ey, em):
        return []
    out: list[str] = []
    y, m = sy, sm
    while (y, m) <= (ey, em) and len(out) < 120:
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def add_months(ym: str, delta: int) -> str:
    """YYYY-MM 加减 delta 个月。"""
    y, m = int(ym[:4]), int(ym[5:7])
    idx = (y * 12 + (m - 1)) + delta
    ny, nm = divmod(idx, 12)
    return f"{ny:04d}-{nm + 1:02d}"


def amortization_schedule(amount: float, start_ym: str, end_ym: str) -> list[dict]:
    """把待摊金额按月均摊，尾差落末月，确保各月之和 100% 等于原金额。"""
    months = month_list(start_ym, end_ym)
    if not months:
        return []
    amt = round(float(amount or 0.0), 2)
    n = len(months)
    base = round(amt / n, 2)
    rows = []
    acc = 0.0
    for idx, ym in enumerate(months):
        if idx == n - 1:
            share = round(amt - acc, 2)
        else:
            share = base
            acc = round(acc + share, 2)
        rows.append({"month": ym, "amount": share})
    return rows


def amortized_amount_in_range(entry: LedgerEntry, date_from: str, date_to: str) -> float:
    """计算某条待摊记录落入 [date_from, date_to] 覆盖月份的摊销额。"""
    if entry.nature != "amortize":
        return 0.0
    sched = amortization_schedule(entry.amount, entry.amort_start_month, entry.amort_end_month)
    if not sched:
        # 兜底：若未填起止月，按发生日期当月计
        m = (entry.date or "")[:7]
        sched = [{"month": m, "amount": round(float(entry.amount or 0.0), 2)}] if m else []
    m_from = (date_from or "")[:7]
    m_to = (date_to or "")[:7]
    total = 0.0
    for row in sched:
        ym = row["month"]
        if m_from and ym < m_from:
            continue
        if m_to and ym > m_to:
            continue
        total += row["amount"]
    return round(total, 2)


# ---------------- 打包人工估算查询（分仓按月） ----------------

def estimated_packing_labor_for_range(db: Session, date_from: str, date_to: str) -> float:
    """查单个分仓在 [date_from, date_to] 内，出库单自动结算的打包人工总额。"""
    conds = [
        OutboundLine.line_type == "pack",
        func.coalesce(Outbound.pay_status, "paid") != "unpaid",
        or_(
            func.coalesce(OutboundLine.is_labor, 0) == 1,
            func.trim(func.coalesce(Product.category, "")) == "人工",
            func.trim(func.coalesce(Product.name, "")).like("%打包"),
        ),
    ]
    if date_from:
        conds.append(Outbound.date >= date_from)
    if date_to:
        conds.append(Outbound.date <= date_to)
    val = db.execute(
        select(func.coalesce(func.sum(OutboundLine.cogs), 0.0))
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(*conds)
    ).scalar()
    return round(float(val or 0.0), 2)


def estimated_express_for_range(db: Session, date_from: str, date_to: str) -> float:
    """查单个分仓在 [date_from, date_to] 内，出库单自动结算的快递费总额。"""
    conds = [
        OutboundLine.line_type == "pack",
        func.coalesce(Outbound.pay_status, "paid") != "unpaid",
        func.trim(func.coalesce(Product.category, "")) == "快递",
    ]
    if date_from:
        conds.append(Outbound.date >= date_from)
    if date_to:
        conds.append(Outbound.date <= date_to)
    val = db.execute(
        select(func.coalesce(func.sum(OutboundLine.cogs), 0.0))
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(*conds)
    ).scalar()
    return round(float(val or 0.0), 2)


def month_bounds(ym: str) -> tuple[str, str]:
    """YYYY-MM → (YYYY-MM-01, YYYY-MM-31)。"""
    return f"{ym}-01", f"{ym}-31"


def labor_reconciliation_for_month(central_db: Session, wh_key: str, month: str) -> dict:
    """单个分仓某月的「打包人工估实调差」明细。"""
    d_from, d_to = month_bounds(month)
    estimated = 0.0
    if wh_key and wh_key != HQ_KEY and key_exists(wh_key):
        with get_sessionmaker(wh_key)() as wh_db:
            estimated = estimated_packing_labor_for_range(wh_db, d_from, d_to)
    rows = list(
        central_db.execute(
            select(LedgerEntry).where(
                LedgerEntry.nature == "labor_settle",
                LedgerEntry.warehouse_key == wh_key,
                LedgerEntry.settle_month == month,
                func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid",
            )
        ).scalars()
    )
    actual = round(sum(float(r.amount or 0.0) for r in rows), 2)
    has_settlement = len(rows) > 0
    diff = round(actual - estimated, 2) if has_settlement else 0.0
    return {
        "warehouse_key": wh_key,
        "warehouse_name": "公司总部" if wh_key == HQ_KEY else current_warehouse_name(wh_key),
        "month": month,
        "estimated_labor": estimated,
        "actual_labor": actual,
        "has_settlement": has_settlement,
        "diff_amount": diff,
        "entries_count": len(rows),
    }


# ---------------- 校验与序列化 ----------------

def _wh_label(scope_type: str, warehouse_key: str) -> str:
    if scope_type == HQ_KEY or warehouse_key == HQ_KEY or not warehouse_key:
        return "公司总部"
    return current_warehouse_name(warehouse_key)


def _to_dict(e: LedgerEntry) -> dict:
    try:
        raw_atts = json.loads(e.attachments_json or "[]")
        if isinstance(raw_atts, list):
            atts = raw_atts
        elif isinstance(raw_atts, dict) and isinstance(raw_atts.get("files"), list):
            atts = raw_atts["files"]
        else:
            atts = []
    except Exception:
        atts = []
    meta = LEDGER_NATURES.get(e.nature) or {}
    return {
        "id": e.id,
        "date": e.date,
        "direction": e.direction,
        "nature": e.nature,
        "nature_label": meta.get("label") or e.nature,
        "category": e.category,
        "amount": round(float(e.amount or 0.0), 2),
        "fee": round(float(e.fee or 0.0), 2),
        "scope_type": e.scope_type,
        "warehouse_key": e.warehouse_key,
        "warehouse_name": _wh_label(e.scope_type, e.warehouse_key),
        "amort_start_month": e.amort_start_month or "",
        "amort_end_month": e.amort_end_month or "",
        "amort_months": len(month_list(e.amort_start_month or "", e.amort_end_month or ""))
        if e.nature == "amortize" else 0,
        "settle_month": e.settle_month or "",
        "pay_status": e.pay_status or "paid",
        "paid_at": e.paid_at or "",
        "ref_product_name": e.ref_product_name or "",
        "ref_product_id": getattr(e, "ref_product_id", None),
        "quantity": round(float(getattr(e, "quantity", 0.0) or 0.0), 4),
        "unit": getattr(e, "unit", "") or "",
        "unit_price": round(float(getattr(e, "unit_price", 0.0) or 0.0), 4),
        "sync_product_cost": bool(getattr(e, "sync_product_cost", False)),
        "counterparty": e.counterparty or "",
        "remark": e.remark or "",
        "attachments": atts,
        "source": e.source or "manual",
        "sync_key": getattr(e, "sync_key", "") or "",
        "legacy_wh_key": e.legacy_wh_key or "",
        "legacy_oe_id": e.legacy_oe_id,
        "operator": e.operator or "",
        "created_at": e.created_at.isoformat(timespec="seconds") if e.created_at else "",
    }


def _clean_entry(data: LedgerEntryIn) -> dict:
    day = (data.date or "").strip()
    if not DATE_RE.match(day):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")

    nature = (data.nature or "").strip()
    if nature not in LEDGER_NATURES:
        raise HTTPException(400, f"无效的记账性质：{nature}，可选：{', '.join(LEDGER_NATURES)}")

    forced_dir = LEDGER_NATURES[nature]["direction"]
    direction = forced_dir or ("income" if (data.direction or "").strip() == "income" else "expense")

    category = (data.category or "").strip()
    if not category:
        raise HTTPException(400, "请填写类目名称（如 房租 / 水电费 / 残次品变现）")
    if len(category) > 64:
        raise HTTPException(400, "类目名称过长（≤64 字）")

    try:
        amount = round(float(data.amount or 0.0), 2)
        fee = round(float(data.fee or 0.0), 2)
        qty = round(max(0.0, float(data.quantity or 0.0)), 4)
        up = round(max(0.0, float(data.unit_price or 0.0)), 4)
    except (TypeError, ValueError):
        raise HTTPException(400, "金额 / 数量 / 单价格式不正确")
    # 支持三向自动补全：填了数量和单价未填总额 → 自动算总额；填了总额和数量未填单价 → 自动算单价
    if amount <= 0 and qty > 0 and up > 0:
        amount = round(qty * up, 2)
    elif amount > 0 and qty > 0 and up <= 0:
        up = round(amount / qty, 4)
    if amount <= 0:
        raise HTTPException(400, "金额必须大于 0（收入/支出用方向区分，不再填负数）")
    if fee < 0:
        raise HTTPException(400, "手续费不能为负数")
    if direction == "income":
        fee = 0.0

    scope_type = "hq" if (data.scope_type or "").strip() == HQ_KEY else "warehouse"
    wh_key = (data.warehouse_key or "").strip()
    if scope_type == HQ_KEY or wh_key in ("", HQ_KEY):
        scope_type = HQ_KEY
        wh_key = HQ_KEY
    elif not key_exists(wh_key):
        raise HTTPException(400, f"归属分仓不存在：{wh_key}")

    amort_s = (data.amort_start_month or "").strip()
    amort_e = (data.amort_end_month or "").strip()
    if nature == "amortize":
        if not (MONTH_RE.match(amort_s) and MONTH_RE.match(amort_e)):
            raise HTTPException(400, "跨期待摊费用必须填写起止月份（格式 YYYY-MM，如 2026-09 ~ 2027-02）")
        if not month_list(amort_s, amort_e):
            raise HTTPException(400, "待摊结束月份不能早于开始月份")
    else:
        amort_s, amort_e = "", ""

    settle_m = (data.settle_month or "").strip()
    if nature in ("labor_settle", "express_settle"):
        if not settle_m:
            settle_m = day[:7]
        if not MONTH_RE.match(settle_m):
            raise HTTPException(400, "归属月份格式应为 YYYY-MM")
        if nature == "express_settle":
            # 快递月结跨仓汇总，统一挂公司总部
            scope_type = HQ_KEY
            wh_key = HQ_KEY
    else:
        settle_m = ""

    pay_status = "unpaid" if (data.pay_status or "").strip() == "unpaid" and direction == "expense" else "paid"
    paid_at = day if pay_status == "paid" else ""

    atts = [str(x).strip() for x in (data.attachments or []) if str(x or "").strip()]
    ref_pid = int(data.ref_product_id) if data.ref_product_id and int(data.ref_product_id) > 0 else None
    ref_pname = (data.ref_product_name or "").strip()[:128]
    unit_clean = (data.unit or "").strip()[:32]
    sync_pc = bool(data.sync_product_cost) and nature == "goods_purchase" and up > 0 and bool(ref_pid or ref_pname)
    return {
        "date": day,
        "direction": direction,
        "nature": nature,
        "category": category,
        "amount": amount,
        "fee": fee,
        "scope_type": scope_type,
        "warehouse_key": wh_key,
        "amort_start_month": amort_s,
        "amort_end_month": amort_e,
        "settle_month": settle_m,
        "pay_status": pay_status,
        "paid_at": paid_at,
        "ref_product_name": ref_pname,
        "ref_product_id": ref_pid,
        "quantity": qty,
        "unit": unit_clean,
        "unit_price": up,
        "sync_product_cost": sync_pc,
        "counterparty": (data.counterparty or "").strip()[:128],
        "remark": (data.remark or "").strip()[:500],
        "attachments_json": json.dumps(atts, ensure_ascii=False),
        "source": (data.source or "manual").strip()[:24] or "manual",
    }


def create_ledger_entry_row(db: Session, data: LedgerEntryIn, operator: str) -> LedgerEntry:
    """内部复用的台账创建函数（供 HTTP 接口、AI 确认、微信待办确认共用）。"""
    clean = _clean_entry(data)
    row = LedgerEntry(**clean, operator=operator or "")
    db.add(row)
    db.flush()
    return row


# ---------------- API 接口 ----------------

@router.get("/ledger/meta")
def ledger_meta(user: User = Depends(get_current_user)):
    """返回 7 种会计性质说明、预设类目及可用归属列表（公司总部 + 全部分仓）。"""
    whs = [{"key": HQ_KEY, "name": "公司总部（公共）", "scope_type": HQ_KEY}] + [
        {"key": w["key"], "name": w.get("name") or w["key"], "scope_type": "warehouse"}
        for w in get_warehouses()
    ]
    return {
        "natures": [
            {"key": k, **v, "presets": PRESET_LEDGER_CATEGORIES.get(k, [])}
            for k, v in LEDGER_NATURES.items()
        ],
        "scopes": whs,
    }


@router.get("/ledger/products")
def ledger_products(warehouse_key: str = "", user: User = Depends(get_current_user)):
    """返回指定分仓（或全仓）可用于管理账采购成本联动的商品列表（库存商品/包材/代发品）。"""
    from ..ledger_sync import list_products_for_ledger

    return {"items": list_products_for_ledger(warehouse_key)}


@router.get("/ledger")
def list_ledger(
    date_from: str = "",
    date_to: str = "",
    month: str = "",          # 快捷按月筛选（YYYY-MM）
    warehouse_key: str = "",  # 空=全部；hq=仅总部；某仓key=仅该仓
    nature: str = "",
    direction: str = "",
    source: str = "",         # 空=全部；manual_ai=AI/手工/微信；auto_sync=业务单据同步；migrated=历史迁移
    keyword: str = "",
    limit: int = 300,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """查询中央轻量管理账列表与分性质统计。"""
    if month and MONTH_RE.match(month):
        date_from = date_from or f"{month}-01"
        date_to = date_to or f"{month}-31"
    q = select(LedgerEntry).order_by(LedgerEntry.date.desc(), LedgerEntry.id.desc())
    if date_from:
        q = q.where(LedgerEntry.date >= date_from)
    if date_to:
        q = q.where(LedgerEntry.date <= date_to)
    if warehouse_key:
        q = q.where(LedgerEntry.warehouse_key == warehouse_key)
    if nature:
        q = q.where(LedgerEntry.nature == nature)
    if direction in ("income", "expense"):
        q = q.where(LedgerEntry.direction == direction)
    src = (source or "").strip()
    if src == "manual_ai":
        q = q.where(LedgerEntry.source.in_(["ai_chat", "manual", "wechat"]))
    elif src:
        q = q.where(LedgerEntry.source == src)
    rows = list(db.execute(q).scalars())
    kw = (keyword or "").strip().lower()
    if kw:
        rows = [
            r for r in rows
            if kw in (r.category or "").lower()
            or kw in (r.remark or "").lower()
            or kw in (r.ref_product_name or "").lower()
            or kw in (r.counterparty or "").lower()
        ]
    by_nature: dict[str, dict] = {
        k: {"key": k, "label": v["label"], "count": 0, "amount": 0.0}
        for k, v in LEDGER_NATURES.items()
    }
    expense_total = 0.0
    income_total = 0.0
    fee_total = 0.0
    for r in rows:
        amt = float(r.amount or 0.0)
        if r.direction == "income":
            income_total += amt
        else:
            expense_total += amt
        fee_total += float(r.fee or 0.0)
        b = by_nature.get(r.nature)
        if b:
            b["count"] += 1
            b["amount"] = round(b["amount"] + amt, 2)

    lim = max(1, min(int(limit or 300), 2000))
    return {
        "items": [_to_dict(r) for r in rows[:lim]],
        "total_count": len(rows),
        "truncated": len(rows) > lim,
        "summary": {
            "expense_total": round(expense_total, 2),
            "income_total": round(income_total, 2),
            "fee_total": round(fee_total, 2),
            "by_nature": list(by_nature.values()),
        },
    }


@router.post("/ledger")
def create_ledger(
    data: LedgerEntryIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    from ..ledger_sync import mirror_ledger_to_other_expense, sync_ledger_product_cost

    row = create_ledger_entry_row(db, data, user.name)
    db.commit()
    db.refresh(row)
    item = _to_dict(row)
    mirror_ledger_to_other_expense(item)
    cost_update = sync_ledger_product_cost(item)
    invalidate_finance(domains={"ledger", "profit", "report"}, warehouse_key=row.warehouse_key or "all")
    return {"ok": True, "item": item, "cost_update": cost_update}


@router.put("/ledger/{entry_id}")
def update_ledger(
    entry_id: int,
    data: LedgerEntryUpdate,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    from ..ledger_sync import mirror_ledger_to_other_expense, sync_ledger_product_cost

    row = db.get(LedgerEntry, entry_id)
    if not row:
        raise HTTPException(404, "台账记录不存在")

    old_wh = row.warehouse_key or "all"
    old_pay_status = row.pay_status or "paid"
    old_paid_at = row.paid_at or ""
    old_attachments_json = row.attachments_json or "[]"

    fields_set = set(getattr(data, "model_fields_set", set()) or set())

    def _has(name: str) -> bool:
        return name in fields_set and getattr(data, name, None) is not None

    pay_status_explicit = _has("pay_status")
    attachments_explicit = _has("attachments")
    direction_explicit = _has("direction")

    try:
        raw_atts = json.loads(old_attachments_json)
        existing_atts = raw_atts if isinstance(raw_atts, list) else (
            raw_atts.get("files", []) if isinstance(raw_atts, dict) and isinstance(raw_atts.get("files"), list) else []
        )
    except Exception:
        raw_atts = []
        existing_atts = []

    if _has("warehouse_key") and not _has("scope_type"):
        wk_val = (data.warehouse_key or "").strip()
        eff_scope = HQ_KEY if wk_val in ("", HQ_KEY) else "warehouse"
        eff_wh = wk_val
    else:
        eff_scope = data.scope_type if _has("scope_type") else (row.scope_type or "warehouse")
        eff_wh = data.warehouse_key if _has("warehouse_key") else (row.warehouse_key or HQ_KEY)

    merged = LedgerEntryIn(
        date=data.date if _has("date") else (row.date or ""),
        direction=data.direction if direction_explicit else (row.direction or "expense"),
        nature=data.nature if _has("nature") else (row.nature or "period_expense"),
        category=data.category if _has("category") else (row.category or ""),
        amount=data.amount if _has("amount") else float(row.amount or 0.0),
        fee=data.fee if _has("fee") else float(row.fee or 0.0),
        scope_type=eff_scope,
        warehouse_key=eff_wh,
        amort_start_month=data.amort_start_month if _has("amort_start_month") else (row.amort_start_month or ""),
        amort_end_month=data.amort_end_month if _has("amort_end_month") else (row.amort_end_month or ""),
        settle_month=data.settle_month if _has("settle_month") else (row.settle_month or ""),
        pay_status=data.pay_status if pay_status_explicit else old_pay_status,
        ref_product_name=data.ref_product_name if _has("ref_product_name") else (row.ref_product_name or ""),
        ref_product_id=data.ref_product_id if ("ref_product_id" in fields_set) else getattr(row, "ref_product_id", None),
        quantity=data.quantity if _has("quantity") else float(getattr(row, "quantity", 0.0) or 0.0),
        unit=data.unit if _has("unit") else (getattr(row, "unit", "") or ""),
        unit_price=data.unit_price if _has("unit_price") else float(getattr(row, "unit_price", 0.0) or 0.0),
        sync_product_cost=data.sync_product_cost if _has("sync_product_cost") else bool(getattr(row, "sync_product_cost", False)),
        counterparty=data.counterparty if _has("counterparty") else (row.counterparty or ""),
        remark=data.remark if _has("remark") else (row.remark or ""),
        attachments=data.attachments if attachments_explicit else existing_atts,
        source=row.source or "manual",
    )

    clean = _clean_entry(merged)
    if not pay_status_explicit and clean["pay_status"] == old_pay_status:
        clean["paid_at"] = old_paid_at
    elif clean["pay_status"] == "paid" and old_paid_at and clean["pay_status"] == old_pay_status:
        clean["paid_at"] = old_paid_at

    if not attachments_explicit:
        clean["attachments_json"] = old_attachments_json
    elif isinstance(raw_atts, dict) and raw_atts.get("_sync_meta"):
        preserved = dict(raw_atts)
        new_files = json.loads(clean["attachments_json"])
        if new_files:
            preserved["files"] = new_files
        else:
            preserved.pop("files", None)
        clean["attachments_json"] = json.dumps(preserved, ensure_ascii=False)

    for k, v in clean.items():
        if k == "source":
            continue
        setattr(row, k, v)
    row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    item = _to_dict(row)
    mirror_ledger_to_other_expense(item)
    cost_update = sync_ledger_product_cost(item)
    new_wh = row.warehouse_key or "all"
    invalidate_finance(domains={"ledger", "profit", "report"}, warehouse_key=new_wh if new_wh == old_wh else "all")
    return {"ok": True, "item": item, "cost_update": cost_update}


@router.delete("/ledger/{entry_id}")
def delete_ledger(
    entry_id: int,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    from ..ledger_sync import delete_ledger_mirror_other_expense, rollback_ledger_product_cost

    row = db.get(LedgerEntry, entry_id)
    if not row:
        raise HTTPException(404, "台账记录不存在")
    wh_key = row.warehouse_key or "all"
    db.delete(row)
    db.commit()
    delete_ledger_mirror_other_expense(entry_id)
    rollback_ledger_product_cost(entry_id)
    invalidate_finance(domains={"ledger", "profit", "report"}, warehouse_key=wh_key)
    return {"ok": True}


@router.get("/ledger/amortization-preview")
def amortization_preview(
    month: str = "",
    warehouse_key: str = "",
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """查看某月应摊销的全部跨期费用明细。"""
    ym = (month or "").strip() or _date.today().strftime("%Y-%m")
    if not MONTH_RE.match(ym):
        raise HTTPException(400, "月份格式应为 YYYY-MM")
    q = select(LedgerEntry).where(
        LedgerEntry.nature == "amortize",
        func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid",
    )
    if warehouse_key:
        q = q.where(LedgerEntry.warehouse_key == warehouse_key)
    items = []
    total = 0.0
    for e in db.execute(q).scalars():
        share = amortized_amount_in_range(e, f"{ym}-01", f"{ym}-31")
        if share <= 0:
            continue
        total += share
        items.append({
            **_to_dict(e),
            "month_share": share,
        })
    return {"month": ym, "total": round(total, 2), "items": items}


@router.get("/ledger/labor-check")
def labor_check(
    warehouse_key: str,
    month: str = "",
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """查询指定分仓某月的打包人工「系统预估 vs 已录实发 vs 调差额」。"""
    ym = (month or "").strip() or _date.today().strftime("%Y-%m")
    if not MONTH_RE.match(ym):
        raise HTTPException(400, "月份格式应为 YYYY-MM")
    return labor_reconciliation_for_month(db, warehouse_key, ym)


# ---------------- 历史 OtherExpense 无损智能迁移 ----------------

_HQ_KEYWORDS = ("办公室", "总部", "财务公司", "代理费", "增值税", "接口费", "税费", "企业所得税")
_LABOR_SETTLE_KEYWORDS = ("入仓工资", "源头直发工资", "打包工资", "打包月结")
_AD_PREPAY_KEYWORDS = ("广告费充值", "广告充值", "京准通充值")
_GOODS_PURCHASE_KEYWORDS = (
    "包材", "货款", "采货", "代发", "菜款", "进货",
    "样品货款", "礼盒", "纸箱", "泡沫箱", "冰袋", "标签", "标贴", "贴纸",
)


def _parse_month_from_text(text: str, fallback_date: str) -> str:
    """从类目/备注中识别归属月份（如「9月快递费」→ 2026-09），识别不到回退发生日所在月。"""
    yr = (fallback_date or _date.today().isoformat())[:4]
    m = re.search(r"(?:(\d{4})年)?\s*(\d{1,2})月", text or "")
    if m:
        y = int(m.group(1)) if m.group(1) else int(yr)
        mo = int(m.group(2))
        if 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}"
    return (fallback_date or _date.today().isoformat())[:7]


def _classify_legacy_other_expense(wh_key: str, e: OtherExpense) -> list[dict]:
    """把一条旧 OtherExpense 智能拆解为 1~N 条标准化 LedgerEntry 建议。"""
    cat = (e.category or "").strip()
    remark = (e.remark or "").strip()
    full = f"{cat} {remark}".strip()
    day = (e.date or _date.today().isoformat())[:10]
    amt = round(float(e.amount or 0.0), 2)
    fee = round(float(getattr(e, "fee", 0.0) or 0.0), 2)
    pay_status = "unpaid" if (getattr(e, "pay_status", "paid") or "paid") == "unpaid" else "paid"

    base = {
        "date": day,
        "fee": fee,
        "pay_status": pay_status,
        "remark": remark,
        "source": "migrated",
        "legacy_wh_key": wh_key,
        "legacy_oe_id": e.id,
        "operator": e.operator or "",
    }

    # 1) 旧负数行 = 其他收入 / 残次品变现（如 牛奶芋头 -1000、天麻 -38.5、包材 -155）
    if amt < 0:
        return [{
            **base,
            "direction": "income",
            "nature": "defect_recovery",
            "category": "残次品/其他收入" if cat not in ("供应商补偿", "返利", "赔偿") else cat,
            "amount": abs(amt),
            "fee": 0.0,
            "scope_type": "warehouse",
            "warehouse_key": wh_key,
            "ref_product_name": cat,
            "reason": "历史负数收入 → 归类为残次品/其他收入（免填重量单价，正数入账）",
        }]

    # 2) 广告费充值 → 资产/预付划转（不进利润）
    if any(k in cat for k in _AD_PREPAY_KEYWORDS):
        return [{
            **base,
            "direction": "expense",
            "nature": "asset_transfer",
            "category": "广告费充值",
            "amount": amt,
            "scope_type": HQ_KEY,
            "warehouse_key": HQ_KEY,
            "reason": "广告费预付充值 → 划转资产，不进期间费用",
        }]

    # 3) 大额月结快递费（排除办公室零星顺丰快递）
    if ("快递费" in cat or "运费" in cat) and "办公室" not in cat and "顺风" not in cat and "顺丰" not in cat and amt >= 5000:
        sm = _parse_month_from_text(full, day)
        return [{
            **base,
            "direction": "expense",
            "nature": "express_settle",
            "category": cat,
            "amount": amt,
            "scope_type": HQ_KEY,
            "warehouse_key": HQ_KEY,
            "settle_month": sm,
            "reason": f"大额月结快递实付 → 快递核销（{sm}，仅估实差额进利润，消除重复扣减）",
        }]

    # 4) 分仓打包月结工资（入仓工资 / 源头直发工资）
    if any(k in cat for k in _LABOR_SETTLE_KEYWORDS):
        sm = _parse_month_from_text(full, day)
        return [{
            **base,
            "direction": "expense",
            "nature": "labor_settle",
            "category": cat,
            "amount": amt,
            "scope_type": "warehouse",
            "warehouse_key": wh_key,
            "settle_month": sm,
            "reason": f"分仓打包人工实发 → 人工核销（{wh_key} · {sm}，仅实发−预估差额进利润）",
        }]

    # 5) 复合房租+押金+水电拆单（如：6个月房租+1个月押金+水电费150，共 14150）
    m_compound = re.search(r"(\d+)\s*个月房租.*?(\d+)\s*个月押金", full)
    if m_compound:
        rent_m = int(m_compound.group(1))
        dep_m = int(m_compound.group(2))
        m_util = re.search(r"水电(?:费)?\s*(\d+(?:\.\d+)?)", full)
        util_amt = round(float(m_util.group(1)), 2) if m_util else 0.0
        rem = round(amt - util_amt, 2)
        if rent_m > 0 and dep_m >= 0 and rem > 0:
            per_month = rem / (rent_m + dep_m)
            dep_amt = round(per_month * dep_m, 2)
            rent_amt = round(rem - dep_amt, 2)
            start_ym = day[:7]
            end_ym = add_months(start_ym, rent_m - 1)
            scope = HQ_KEY if any(k in full for k in _HQ_KEYWORDS) else "warehouse"
            wkey = HQ_KEY if scope == HQ_KEY else wh_key
            out = [{
                **base,
                "direction": "expense",
                "nature": "amortize",
                "category": f"{cat}(待摊)",
                "amount": rent_amt,
                "scope_type": scope,
                "warehouse_key": wkey,
                "amort_start_month": start_ym,
                "amort_end_month": end_ym,
                "remark": f"{remark} [自动拆分：{rent_m}个月房租]",
                "reason": f"自动拆出 {rent_m} 个月房租，按 {start_ym}~{end_ym} 均摊",
            }]
            if dep_amt > 0:
                out.append({
                    **base,
                    "fee": 0.0,
                    "direction": "expense",
                    "nature": "asset_transfer",
                    "category": f"{cat}押金",
                    "amount": dep_amt,
                    "scope_type": scope,
                    "warehouse_key": wkey,
                    "remark": f"{remark} [自动拆分：{dep_m}个月押金，不进利润]",
                    "reason": f"自动拆出 {dep_m} 个月押金（资产项，不进利润表）",
                })
            if util_amt > 0:
                out.append({
                    **base,
                    "fee": 0.0,
                    "direction": "expense",
                    "nature": "period_expense",
                    "category": "水电费",
                    "amount": util_amt,
                    "scope_type": scope,
                    "warehouse_key": wkey,
                    "remark": f"{remark} [自动拆分：水电费]",
                    "reason": "自动拆出当期水电费",
                })
            return out

    # 6) 跨月房租（如「10.21到12月20日仓库房租」）
    m_span = re.search(r"(\d{1,2})[.\-/月](\d{1,2})日?\s*[到至\-~]\s*(\d{1,2})[.\-/月](\d{1,2})日?", full)
    if m_span and ("房租" in full or "场租" in full):
        sm_i, sd_i, em_i, ed_i = (int(m_span.group(i)) for i in range(1, 5))
        yr = int(day[:4])
        # 粗估起止月：若起始日 > 20 号，从下月起摊或按跨度月数摊
        start_ym = f"{yr:04d}-{sm_i:02d}"
        if sd_i >= 20:
            start_ym = add_months(start_ym, 1)
        end_yr = yr + (1 if em_i < sm_i else 0)
        end_ym = f"{end_yr:04d}-{em_i:02d}"
        if len(month_list(start_ym, end_ym)) >= 2:
            scope = HQ_KEY if any(k in full for k in _HQ_KEYWORDS) else "warehouse"
            wkey = HQ_KEY if scope == HQ_KEY else wh_key
            return [{
                **base,
                "direction": "expense",
                "nature": "amortize",
                "category": cat,
                "amount": amt,
                "scope_type": scope,
                "warehouse_key": wkey,
                "amort_start_month": start_ym,
                "amort_end_month": end_ym,
                "reason": f"识别到跨月房租，自动按 {start_ym}~{end_ym} 均摊",
            }]

    # 6.5) 货款 / 包材 / 代发实付（排除废纸箱变现等废品字样）
    if any(k in full for k in _GOODS_PURCHASE_KEYWORDS) and not any(
        x in full for x in ("废纸箱", "纸箱收入", "废品")
    ):
        return [{
            **base,
            "direction": "expense",
            "nature": "goods_purchase",
            "category": cat,
            "amount": amt,
            "scope_type": "warehouse",
            "warehouse_key": wh_key,
            "reason": "识别为货款/包材/代发实付 → 解耦财务口径直接计入采购成本",
        }]

    # 7) 其余常规费用：区分总部 vs 单仓
    is_hq = any(k in full for k in _HQ_KEYWORDS)
    return [{
        **base,
        "direction": "expense",
        "nature": "period_expense",
        "category": cat,
        "amount": amt,
        "scope_type": HQ_KEY if is_hq else "warehouse",
        "warehouse_key": HQ_KEY if is_hq else wh_key,
        "reason": "归属公司总部公共期间费用" if is_hq else "归属本分仓当期期间费用",
    }]


@router.post("/ledger/migrate-legacy")
def migrate_legacy_other_expenses(
    dry_run: int = 1,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """把各分仓旧的「其他收支（手工行）」无损智能迁移到中央轻量管理账（幂等，已迁过的跳过）。

    - dry_run=1（默认）：只预览智能分类与拆单方案，不写库；
    - dry_run=0：正式写入中央 ledger_entries（原 other_expenses 表完整保留，老客户端不受影响）。
    """
    existing_keys = set(
        db.execute(
            select(LedgerEntry.legacy_wh_key, LedgerEntry.legacy_oe_id)
            .where(LedgerEntry.legacy_oe_id.isnot(None))
        ).all()
    )

    proposals: list[dict] = []
    skipped_already = 0
    skipped_mirror = 0

    for w in get_warehouses():
        wh_key = str(w.get("key") or "")
        wh_name = str(w.get("name") or wh_key)
        if not wh_key:
            continue
        try:
            with get_sessionmaker(wh_key)() as wh_db:
                rows = list(
                    wh_db.execute(
                        select(OtherExpense).order_by(OtherExpense.date, OtherExpense.id)
                    ).scalars()
                )
        except Exception:
            continue

        for e in rows:
            # 跳过自动生成的单据镜像行（入库运费/装卸/抹零/出库抹零/管理账镜像行），避免重复或循环迁移
            if (e.ref_type or "") in (
                INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF, INBOUND_FEE_EXPENSE_REF,
                "inbound", "outbound", "ledger_sync",
            ):
                skipped_mirror += 1
                continue
            if (wh_key, e.id) in existing_keys:
                skipped_already += 1
                continue
            items = _classify_legacy_other_expense(wh_key, e)
            for it in items:
                it["src_warehouse_name"] = wh_name
                proposals.append(it)

    created = 0
    if not dry_run and proposals:
        for p in proposals:
            row = LedgerEntry(
                date=p["date"],
                direction=p["direction"],
                nature=p["nature"],
                category=p["category"],
                amount=p["amount"],
                fee=p.get("fee", 0.0),
                scope_type=p["scope_type"],
                warehouse_key=p["warehouse_key"],
                amort_start_month=p.get("amort_start_month", ""),
                amort_end_month=p.get("amort_end_month", ""),
                settle_month=p.get("settle_month", ""),
                pay_status=p.get("pay_status", "paid"),
                paid_at=p["date"] if p.get("pay_status", "paid") == "paid" else "",
                ref_product_name=p.get("ref_product_name", ""),
                counterparty="",
                remark=p.get("remark", ""),
                attachments_json="[]",
                source="migrated",
                legacy_wh_key=p["legacy_wh_key"],
                legacy_oe_id=p["legacy_oe_id"],
                operator=p.get("operator") or user.name,
            )
            db.add(row)
            created += 1
        db.commit()
        invalidate_finance(domains={"ledger", "profit", "report"}, warehouse_key="all")

    by_nature: dict[str, dict] = {}
    for p in proposals:
        nk = p["nature"]
        b = by_nature.setdefault(
            nk, {"key": nk, "label": LEDGER_NATURES[nk]["label"], "count": 0, "amount": 0.0}
        )
        b["count"] += 1
        b["amount"] = round(b["amount"] + float(p["amount"]), 2)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "proposed_count": len(proposals),
        "created_count": created,
        "skipped_already_migrated": skipped_already,
        "skipped_mirror_rows": skipped_mirror,
        "by_nature": list(by_nature.values()),
        "items": proposals[:500],
    }


# ---------------- 可选：月度财务存货人工估调（零库存表依赖） ----------------

class FinanceMonthAdjustIn(BaseModel):
    month: str
    warehouse_key: str = "all"
    amount: float = 0.0
    remark: str = ""


def _adjust_to_dict(row: FinanceMonthAdjust | None, month: str, wh_key: str) -> dict:
    if not row:
        return {
            "ok": True,
            "month": month,
            "warehouse_key": wh_key,
            "amount": 0.0,
            "remark": "",
            "operator": "",
            "updated_at": "",
        }
    return {
        "ok": True,
        "month": row.month,
        "warehouse_key": row.warehouse_key,
        "amount": round(float(row.amount or 0.0), 2),
        "remark": row.remark or "",
        "operator": row.operator or "",
        "updated_at": row.updated_at.isoformat(timespec="seconds") if row.updated_at else "",
    }


@router.get("/ledger/month-adjust")
def get_finance_month_adjust(
    month: str = "",
    warehouse_key: str = "all",
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """查询指定月份的财务存货人工估调额（正=囤货增利，负=去库存减利，默认 0）。"""
    ym = (month or "").strip() or _date.today().strftime("%Y-%m")
    if not MONTH_RE.match(ym):
        raise HTTPException(400, "月份格式应为 YYYY-MM")
    wk = (warehouse_key or "all").strip() or "all"
    if wk != "all" and not key_exists(wk):
        raise HTTPException(400, f"分仓不存在：{wk}")
    row = db.execute(
        select(FinanceMonthAdjust).where(
            FinanceMonthAdjust.month == ym,
            FinanceMonthAdjust.warehouse_key == wk,
        )
    ).scalar_one_or_none()
    return _adjust_to_dict(row, ym, wk)


@router.post("/ledger/month-adjust")
def save_finance_month_adjust(
    data: FinanceMonthAdjustIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """保存或更新指定月份的财务存货人工估调额（幂等 upsert，零库存表依赖）。"""
    ym = (data.month or "").strip()
    if not MONTH_RE.match(ym):
        raise HTTPException(400, "月份格式应为 YYYY-MM")
    wk = (data.warehouse_key or "all").strip() or "all"
    if wk != "all" and not key_exists(wk):
        raise HTTPException(400, f"分仓不存在：{wk}")
    try:
        amt = round(float(data.amount or 0.0), 2)
    except (TypeError, ValueError):
        raise HTTPException(400, "估调金额格式不正确")
    rmk = (data.remark or "").strip()[:255]
    row = db.execute(
        select(FinanceMonthAdjust).where(
            FinanceMonthAdjust.month == ym,
            FinanceMonthAdjust.warehouse_key == wk,
        )
    ).scalar_one_or_none()
    if not row:
        row = FinanceMonthAdjust(
            month=ym,
            warehouse_key=wk,
            amount=amt,
            remark=rmk,
            operator=user.name or "",
        )
        db.add(row)
    else:
        row.amount = amt
        row.remark = rmk
        row.operator = user.name or ""
        row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    invalidate_finance(domains={"ledger", "profit", "report"}, warehouse_key=wk)
    return _adjust_to_dict(row, ym, wk)


# ---------------- 老板随手记：AI 实时归类 + 防重复预警 + 一键批量入账 ----------------

class AiLedgerParseIn(BaseModel):
    text: str
    default_warehouse_key: str = ""


class AiLedgerConfirmItem(LedgerEntryIn):
    is_ad_spend: bool = False


class AiLedgerConfirmIn(BaseModel):
    items: list[AiLedgerConfirmItem]
    remember_rule: str = ""   # 可选：勾选记住规则，写入中央库 AiMemory（如「A区房租属于蔬菜仓」）


@router.post("/ledger/ai-parse")
def ai_parse_ledger(
    data: AiLedgerParseIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """老板在系统内发一句话（如「今天卖了次品土豆收1000，付了2个月仓库房租6000」），AI 实时归类并做防重护栏检查。"""
    from ..ledger_ai import parse_ledger_with_ai

    txt = (data.text or "").strip()
    if not txt:
        raise HTTPException(400, "请输入要记录的款项与事由")
    def_wh = (data.default_warehouse_key or "").strip() or get_current_key() or HQ_KEY
    return parse_ledger_with_ai(txt, default_wh_key=def_wh, central_db=db)


@router.post("/ledger/ai-parse-image")
async def ai_parse_ledger_image(
    text: str = Form(""),
    default_warehouse_key: str = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """老板在系统内直接发转账截图 / 房租收据照片 + 可选文字说明，AI 多模态识别并归类进 6 性质台账。"""
    from ..ledger_ai import parse_ledger_with_ai
    from . import ai as ai_mod

    raw = await file.read()
    if not raw:
        raise HTTPException(400, "上传图片为空")
    fname = file.filename or "receipt.jpg"
    url = ai_mod._save_invoice(raw, fname)
    uri = ai_mod._image_data_uri(raw, fname)
    def_wh = (default_warehouse_key or "").strip() or get_current_key() or HQ_KEY
    res = parse_ledger_with_ai(text.strip(), default_wh_key=def_wh, image_data_uri=uri, central_db=db)
    res["attachment_url"] = url
    return res


@router.post("/ledger/ai-confirm")
def ai_confirm_ledger(
    data: AiLedgerConfirmIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """一键批量确认入账 AI 拆解出的台账草稿；可选同步线下推广进广告日表 & 写入 AI 记忆。"""
    if not data.items:
        raise HTTPException(400, "没有可入账的明细")

    created_entries: list[dict] = []
    created_ad_ids: list[int] = []
    for it in data.items:
        payload = LedgerEntryIn(**it.model_dump(exclude={"is_ad_spend"}))
        if not payload.source or payload.source == "manual":
            payload.source = "ai_chat"
        row = create_ledger_entry_row(db, payload, user.name)
        created_entries.append(_to_dict(row))
        # 若该条同时标记为线下广告/推广花费，自动同步写一份进本地广告日表（并在备注注明防双算）
        if it.is_ad_spend and row.direction == "expense" and row.nature == "period_expense":
            # 为防止同时在「期间费用」和「广告消耗」扣两遍，广告推广费自动落进 ad_daily_spends，
            # 并将台账该行改为 asset_transfer 备查或标记仅广告表扣减
            row.nature = "asset_transfer"
            row.remark = ((row.remark or "") + " [已转入广告花费日表，不重复计期间费用]").strip()
            ad_row = AdDailySpend(
                date=row.date,
                account_key="offline",
                account_label="线下/其他推广",
                platform="offline",
                channel="offline",
                warehouse_key=row.warehouse_key,
                sku_code="",
                sku_name=row.ref_product_name or "",
                spend=row.amount,
                source="ai",
                remark=f"{row.category} {row.remark}".strip()[:255],
                operator=user.name,
            )
            db.add(ad_row)
            db.flush()
            created_ad_ids.append(ad_row.id)
            created_entries[-1] = _to_dict(row)

    mem_info = None
    rule = (data.remember_rule or "").strip()
    if rule:
        try:
            from . import ai as ai_mod
            mem_info = ai_mod._remember_note(db, rule, "manual")
        except Exception:
            mem_info = None

    db.commit()
    from ..ledger_sync import mirror_ledger_to_other_expense, sync_ledger_product_cost

    cost_updates: list[dict] = []
    for entry_dict in created_entries:
        mirror_ledger_to_other_expense(entry_dict)
        cu = sync_ledger_product_cost(entry_dict)
        if cu:
            cost_updates.append(cu)
    wh_keys = {e.get("warehouse_key") or "all" for e in created_entries}
    inv_wh = next(iter(wh_keys)) if len(wh_keys) == 1 else "all"
    domains = {"ledger", "profit", "report"}
    if created_ad_ids:
        domains.add("ads")
    invalidate_finance(domains=domains, warehouse_key=inv_wh)
    return {
        "ok": True,
        "created_count": len(created_entries),
        "items": created_entries,
        "created_ad_ids": created_ad_ids,
        "cost_updates": cost_updates,
        "memory": mem_info,
    }
