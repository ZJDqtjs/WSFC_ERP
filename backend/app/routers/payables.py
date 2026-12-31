"""待付款账单：把各处的「待付款」单据聚合成一张待办账单。

- 来源：入库（采购）/ 入仓 / 出库（销售回款）/ 其他收支 / 手动记账；
- 各处录入表单默认「已付款」→ 直接进财务报表；勾「待付款」→ 先落到这张账单；
- 点「已支付」→ 标记该单据已结清（入库/出库会同步它自动生成的财务流水），
  随后按原日期纳入财务报表（收入/支出同时计入，避免只算一头导致毛利失真）。
"""
import io
import re
from datetime import date as _date
from datetime import timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..auth import get_current_user
from ..database import get_current_key, get_db
from ..finance.cache import invalidate_finance
from ..finance.calendar import clamp_iso_date
from ..models import (
    DropshipBill,
    FinanceRecord,
    Inbound,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    User,
    WarehouseIn,
)
from ..services import pay_due, product_category_map

router = APIRouter(prefix="/api", tags=["payables"])

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# kind → 模型（前端按 kind 提交「已支付」）。dropship 例外：按出库单聚合，见 pay_bill。
MODEL_OF = {
    "inbound": Inbound,
    "warehouse_in": WarehouseIn,
    "outbound": Outbound,
    "otherexp": OtherExpense,
    "finance": FinanceRecord,
}
SOURCE_NAME = {
    "inbound": "入库",
    "warehouse_in": "入仓",
    "outbound": "出库",
    "otherexp": "其他收支",
    "finance": "手动记账",
    "dropship": "代发",
    "dropship_item": "代发",
}
# 跳转到对应页面的锚点（前端用于「去处理」）
SOURCE_PAGE = {
    "inbound": "inbound",
    "warehouse_in": "warehouse-in",
    "outbound": "outbound",
    "otherexp": "otherexp",
    "finance": "report",
    "dropship": "outbound",
}
DROPSHIP_KIND = "dropship"                  # 按出库单整单结算（账单列表里的代发行）
DROPSHIP_ITEM_KIND = "dropship_item"        # 按「商品+规格+日期」的账单行结算（代发页签按天分行后的行）

# 未结清的付款状态：unpaid 一分没付 / partial 部分付款（只有未付的余额还挂在账单上）
PENDING_STATUSES = ("unpaid", "partial")


class PayIn(BaseModel):
    kind: str
    id: int
    paid: bool = True  # True=已支付（转入报表），False=撤销为待付款
    # 转账手续费（元）：>0 时自动记一笔「其他收支 → 手续费」，计入财务报表期间费用
    fee: float = 0.0
    date: str = ""     # 付款/手续费入账日期（空=今天）
    sync_to_ledger: bool = True  # 默认同步记入中央管理账（撤销时自动同步回退）


class PayBatchIn(BaseModel):
    kind: str
    ids: list[int]
    paid: bool = True
    # 整批只记一笔手续费（不是每单都收），前端只在第一组提交时带上
    fee: float = 0.0
    date: str = ""
    sync_to_ledger: bool = True  # 默认同步记入中央管理账（撤销时自动同步回退）


class DropshipExportRow(BaseModel):
    date: str = ""
    product_name: str = ""
    spec: str = ""
    unit_price: float = 0.0
    quantity: float = 0.0
    amount: float = 0.0
    pay_status: str = "unpaid"


class DropshipExportIn(BaseModel):
    rows: list[DropshipExportRow]
    date_from: str = ""
    date_to: str = ""
    keyword: str = ""


PAY_FEE_CATEGORY = "手续费"     # 其他收支里的费用类型


def _resolve_pay_date(pay_date: str = "") -> str:
    """解析付款日期：优先使用合法 YYYY-MM-DD（非法月末自动收口），为空回退今天。"""
    raw = (pay_date or "").strip()
    if not raw:
        return _date.today().isoformat()
    if not DATE_RE.match(raw):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    try:
        return clamp_iso_date(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _record_pay_fee(db: Session, amount: float, day: str, operator: str, remark: str) -> tuple[float, int | None]:
    """把转账手续费记一笔「其他收支」（已付款），返回 (实际入账金额, other_expenses.id)。"""
    try:
        amt = round(float(amount or 0.0), 2)
    except (TypeError, ValueError):
        raise HTTPException(400, "手续费应为数字")
    if amt < 0:
        raise HTTPException(400, "手续费不能为负数")
    if amt < 0.01:
        return 0.0, None
    day = _resolve_pay_date(day)
    oe = OtherExpense(
        category=PAY_FEE_CATEGORY, amount=amt, date=day, remark=remark,
        operator=operator, pay_status="paid", paid_at=day,
        ref_type="", ref_id=None,
    )
    db.add(oe)
    db.flush()
    return amt, oe.id


def _pay_label(db: Session, kind: str, rid: int) -> str:
    """账单的可读标识（单号优先，没有就用来源+id），用于手续费备注。"""
    code = ""
    model = MODEL_OF.get(kind)
    if model:
        rec = db.get(model, rid)
        code = (getattr(rec, "code", "") or "") if rec else ""
    return code or f"#{rid}"


def _qty(v) -> str:
    s = f"{float(v or 0):.4f}".rstrip("0").rstrip(".")
    return s or "0"


def _num(v, nd: int = 4) -> str:
    """数字转短字符串（去掉多余的 0）：15.0 → 15、6.6667 → 6.6667。"""
    s = f"{float(v or 0):.{nd}f}".rstrip("0").rstrip(".")
    return s or "0"


def _unit_price_of(amount: float, quantity: float) -> float:
    """按下单单位折算的单价 = 金额 ÷ 单量（保证「单价 × 单量 = 金额」可直接核对）。"""
    return round(float(amount or 0) / float(quantity), 4) if quantity else 0.0


# 「含最近已结清」时最多列多少张出库单（按日期倒序）：防止上万张单把接口与浏览器拖垮
SETTLED_LIST_LIMIT = 1200


def _dropship_formula(b: "DropshipBill") -> str:
    """代发一行的核对算式：规格 单价×单量=金额。"""
    label = (b.spec or "").strip() or (b.product_name or "代发")
    price = _unit_price_of(b.amount, b.quantity)
    return f"{label} ¥{_num(price)}×{_qty(b.quantity)}=¥{round(float(b.amount or 0), 2):.2f}"


def _row(kind: str, rid: int, date: str, title: str, sub: str, amount: float,
         direction: str, pay_status: str, paid_at: str, operator: str, remark: str,
         code: str = "", due_amount: float = 0.0, paid_amount: float = 0.0) -> dict:
    return {
        "kind": kind,
        "source": SOURCE_NAME[kind],
        "page": SOURCE_PAGE[kind],
        "id": rid,
        "code": code,
        "date": date or "",
        "title": title,
        "sub": sub,
        "amount": round(float(amount or 0), 2),
        "direction": direction,  # out=应付（要付出去）/ in=应收（要收进来）
        "pay_status": pay_status or "paid",
        "paid_at": paid_at or "",
        "operator": operator or "",
        "remark": remark or "",
        # 部分付款才有意义：应付合计 / 已付（amount 是还没付的余额）
        "due_amount": round(float(due_amount or 0), 2),
        "paid_amount": round(float(paid_amount or 0), 2),
        # 部分付款标记（pay_status 对外仍报 unpaid，兼容只认两档的老客户端）
        "partial": False,
    }


def _pay_filter(model, include_paid: bool, cutoff: str):
    """付款状态过滤（下推到 SQL）。

    pay_status 为空的历史数据按「已付款」看待（与 report._is_paid 同一口径）；
    默认只取「待付款 / 部分付款」，勾选「含已结清」时再带上最近 cutoff 之后结清的。

    以前是整表加载后按 pay_status 在内存里筛——几千张出库单连同明细全部 ORM 实例化，
    实测单仓近 1 秒（线上 4 秒+），而真正要展示的常常只有几条。
    """
    pending = func.coalesce(model.pay_status, "paid").in_(PENDING_STATUSES)
    if not include_paid:
        return pending
    settled_recent = and_(
        func.coalesce(model.pay_status, "paid").notin_(PENDING_STATUSES),
        func.coalesce(func.nullif(model.paid_at, ""), model.date) >= cutoff,
    )
    return or_(pending, settled_recent)


def _outbound_titles(db: Session, ids: list[int]) -> dict[int, tuple[str, float, str, int]]:
    """批量取每张出库单「首个销售行」的商品名/数量/单位 + 销售行数，用于拼待办标题。

    出库明细动辄上万行，只为拼一个标题没必要把整棵对象树 selectinload 出来；
    改用聚合查询（按 400 一批，避开 SQLite 变量数上限）。勾选「含已结清」一次列几千张单时，
    这一项就是主要的耗时来源。
    """
    out: dict[int, tuple[str, float, str, int]] = {}
    for i in range(0, len(ids), 400):
        part = ids[i:i + 400]
        counts = dict(db.execute(
            select(OutboundLine.outbound_id, func.count()).where(
                OutboundLine.line_type == "sale", OutboundLine.outbound_id.in_(part)
            ).group_by(OutboundLine.outbound_id)
        ).all())
        for oid, name, qty, unit in db.execute(
            select(OutboundLine.outbound_id, Product.name, OutboundLine.quantity, OutboundLine.unit)
            .join(Product, Product.id == OutboundLine.product_id, isouter=True)
            .where(OutboundLine.line_type == "sale", OutboundLine.outbound_id.in_(part))
            .order_by(OutboundLine.outbound_id, OutboundLine.id)
        ).all():
            if oid in out:
                continue
            out[oid] = (name or "销售", float(qty or 0), unit or "", int(counts.get(oid, 1)))
    return out


def _collect(db: Session, *, include_paid: bool = False, cutoff: str = "") -> list[dict]:
    """汇总待办来源（付款状态过滤已在 SQL 层完成）。"""
    rows: list[dict] = []

    # 采购退货（退货单 = 负数入库单）：原单的未付余额里直接扣掉已退金额，退货单本身不进待付款账单
    ret_of: dict[int, float] = {}
    for oid, amt in db.execute(
        select(Inbound.return_of_id, func.coalesce(func.sum(Inbound.total_amount), 0.0))
        .where(Inbound.is_return.is_(True), Inbound.return_of_id.isnot(None))
        .group_by(Inbound.return_of_id)
    ).all():
        if oid:
            ret_of[int(oid)] = abs(round(float(amt or 0.0), 2))

    for r in db.execute(
        select(Inbound).options(selectinload(Inbound.product))
        .where(_pay_filter(Inbound, include_paid, cutoff))
    ).scalars():
        if getattr(r, "is_return", False):
            continue   # 退货单不是应付
        name = r.product.name if r.product else ""
        # 应付 = 实付（含抹零/凑整调整 + 运费/装卸费/手续费；这些「其他收支」镜像行不单独列为待办）
        due = round((r.total_amount or 0.0) + (getattr(r, "adjust_amount", 0.0) or 0.0)
                    + (getattr(r, "freight", 0.0) or 0.0) + (getattr(r, "handling", 0.0) or 0.0)
                    + (getattr(r, "fee", 0.0) or 0.0), 2)
        refunded = ret_of.get(r.id, 0.0)
        status = (getattr(r, "pay_status", "paid") or "paid")
        paid_amount = round(getattr(r, "paid_amount", 0.0) or 0.0, 2)
        sub = "供应商 " + r.supplier if r.supplier else "采购入库"
        if refunded > 0.005:
            sub += f" · 已退货 ¥{refunded:.2f}"
        if status == "partial":
            # 部分付款：账单上只留没付的余额，已付多少写在副标题上，方便核对
            paid_amount = max(0.0, min(paid_amount, due))
            sub += f" · 部分付款：应付 ¥{due:.2f}，已付 ¥{paid_amount:.2f}"
            amount = round(due - paid_amount - refunded, 2)
        elif status == "unpaid":
            paid_amount = 0.0
            amount = round(due - refunded, 2)
        else:
            # 已结清：金额取结清值（不能是 0），否则「含最近已结清」视图里筛选合计全是 0
            paid_amount = due
            amount = due
        if status != "paid" and amount <= 0.005:
            continue   # 退货已经把这笔应付冲平，不再挂待办
        row = _row(
            "inbound", r.id, r.date,
            f"{name} × {_qty(r.quantity)}{r.unit or ''}".strip(),
            sub,
            amount,
            # 部分付款对外仍报「待付款」：老客户端（手机 App）只认 已付/待付 两档，
            # 报 partial 会被它当成都结清了；前端用 partial 标记显示「部分付款」徽标
            "out", "unpaid" if status == "partial" else status,
            r.paid_at, r.operator, r.remark, r.code,
            due_amount=due, paid_amount=paid_amount,
        )
        row["partial"] = status == "partial"
        rows.append(row)

    for r in db.execute(
        select(WarehouseIn).where(_pay_filter(WarehouseIn, include_paid, cutoff))
    ).scalars():
        sub = " / ".join(x for x in (f"采购单 {r.purchase_no}" if r.purchase_no else "",
                                     r.center or "") if x) or "入仓"
        if r.freight_total:
            sub += f"（含运费 ¥{round(r.freight_total, 2)}）"
        rows.append(_row(
            "warehouse_in", r.id, r.date,
            f"{r.product_name} × {_qty(r.quantity)}{r.unit or '袋'}",
            sub, r.amount, "in", r.pay_status, r.paid_at, r.operator, r.remark, r.code,
        ))

    # 「含最近已结清」时最近 30 天可能上万张单（wh01 实测 1.9 万）：按日期倒序只取最近一批，
    # 免得接口要 1.5 秒、浏览器拉 2MB 备注渲染几千行（未结清的单不受影响，一笔都不会少）。
    # 销售退货（红冲）不进账单：它的金额已在原单收入里净掉，也不存在「待客户支付」这回事
    ob_q = (
        select(Outbound)
        .where(_pay_filter(Outbound, include_paid, cutoff), func.coalesce(Outbound.is_return, 0) == 0)
        .order_by(Outbound.date.desc(), Outbound.id.desc())
    )
    if include_paid:
        ob_q = ob_q.limit(SETTLED_LIST_LIMIT)
    ob_rows = list(db.execute(ob_q).scalars())
    titles = _outbound_titles(db, [r.id for r in ob_rows])
    for r in ob_rows:
        name, qty, unit, n = titles.get(r.id) or ("", 0.0, "", 0)
        if n:
            title = f"{name or '销售'} × {_qty(qty)}{unit}".strip()
            if n > 1:
                title += f" 等 {n} 项"
        else:
            title = f"出库单 {r.code}"
        rows.append(_row(
            "outbound", r.id, r.date, title,
            ("客户 " + r.customer) if r.customer else "销售出库",
            # 应收 = 实收（销售收入 + 抹零/凑整调整 + 客户代收的包材/人工/快递费）
            r.total_amount + (getattr(r, "adjust_amount", 0.0) or 0.0)
            + (getattr(r, "settle_income", 0.0) or 0.0),
            "in", r.pay_status, r.paid_at, r.operator, r.remark, r.code,
        ))

    # 只列手工登记的其他收支：入库/出库金额调整自动生成的记录随主单结算，不单独作为待办
    for r in db.execute(
        select(OtherExpense).where(
            func.coalesce(OtherExpense.ref_type, "") == "",
            _pay_filter(OtherExpense, include_paid, cutoff),
        )
    ).scalars():
        rows.append(_row(
            "otherexp", r.id, r.date, r.category, "其他收支",
            r.amount, "out", r.pay_status, r.paid_at, r.operator, r.remark,
        ))

    # 手动记账里自动生成的流水（入库/出库带出来的）不重复列，由来源单据代表
    for r in db.execute(
        select(FinanceRecord).where(
            FinanceRecord.ref_type == "manual", _pay_filter(FinanceRecord, include_paid, cutoff)
        )
    ).scalars():
        rows.append(_row(
            "finance", r.id, r.date, r.category,
            "手动记账 · " + ("收入" if r.type == "income" else "支出"),
            r.amount, "in" if r.type == "income" else "out",
            r.pay_status, r.paid_at, r.operator, r.remark,
        ))

    # 代发应付**不进这张通用账单列表**：wh01 实测有 7000+ 张单，塞进来会把列表灌满、接口要 1.5 秒，
    # 浏览器还要拉几千行备注与图片。代发有专门的「代发」页签（/api/payables/dropship，
    # 按出库单列出每款规格「单价 × 单量 = 金额」），这里不再重复列。
    return rows


def _dropship_rows(db: Session, outbound_ids: list[int]) -> dict[int, list[DropshipBill]]:
    """按出库单分组取代发账单明细（SQLite 变量数有限，分批查询）。"""
    out: dict[int, list[DropshipBill]] = {}
    for i in range(0, len(outbound_ids), 400):
        part = outbound_ids[i:i + 400]
        for b in db.execute(select(DropshipBill).where(DropshipBill.outbound_id.in_(part))).scalars():
            out.setdefault(b.outbound_id, []).append(b)
    for bs in out.values():
        bs.sort(key=lambda x: (x.product_name or "", x.spec or "", x.id))
    return out


@router.get("/payables")
def list_payables(
    include_paid: int = 0,
    days: int = 30,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """待付款/待收款账单。

    - include_paid=0（默认）：只列未结清的（待办）；
    - include_paid=1：额外带上最近 days 天内已结清的（可撤销，改回待付款）。
    """
    cutoff = (_date.today() - timedelta(days=max(1, days))).isoformat()
    # 过滤已下推到 SQL：默认只查「待付款」的少量单据，不再把整库单据+明细拉进内存
    all_rows = _collect(db, include_paid=bool(include_paid), cutoff=cutoff)
    unpaid = [r for r in all_rows if r["pay_status"] in PENDING_STATUSES]
    paid: list[dict] = [r for r in all_rows if r["pay_status"] not in PENDING_STATUSES]
    unpaid.sort(key=lambda r: r["date"], reverse=True)
    paid.sort(key=lambda r: (r["paid_at"] or r["date"]), reverse=True)

    def _sum(rows: list[dict], direction: str) -> float:
        return round(sum(r["amount"] for r in rows if r["direction"] == direction), 2)

    return {
        "items": unpaid + paid,
        "total": {
            "unpaid_count": len(unpaid),
            "payables_amount": _sum(unpaid, "out"),      # 待付款（要付出去）
            "receivables_amount": _sum(unpaid, "in"),    # 待收款（要收进来）
            "paid_count": len(paid),
            # 最近已结清的金额（按结清值，不是剩余 0）：供页面顶部统计卡展示
            "paid_payables_amount": _sum(paid, "out"),
            "paid_receivables_amount": _sum(paid, "in"),
        },
    }


def _snapshot_bill_for_sync(db: Session, kind: str, rid: int) -> dict | None:
    """在 db.commit() 之前抽取单据同步管理账所需的轻量字段快照。"""
    if kind == "inbound":
        rec = db.get(Inbound, rid)
        if not rec:
            return None
        prod = db.get(Product, rec.product_id) if rec.product_id else None
        due = pay_due(
            rec.total_amount, getattr(rec, "adjust_amount", 0.0),
            getattr(rec, "freight", 0.0), getattr(rec, "handling", 0.0), getattr(rec, "fee", 0.0),
        )
        return {
            "kind": "inbound", "id": rec.id, "code": rec.code,
            "product_name": prod.name if prod else "",
            "product_category": prod.category if prod else "",
            "quantity_base": float(rec.quantity_base or 0.0),
            "due_amount": due,
            "paid_amount": float(getattr(rec, "paid_amount", 0.0) or 0.0),
            "pay_status": getattr(rec, "pay_status", "paid") or "paid",
            "supplier": rec.supplier or "", "operator": rec.operator or "",
            "date": rec.date, "remark": rec.remark or "",
            "is_return": bool(getattr(rec, "is_return", False)),
        }
    if kind == DROPSHIP_ITEM_KIND:
        b = db.get(DropshipBill, rid)
        if not b:
            return None
        amt = round(float(b.amount or 0.0), 2)
        return {
            "kind": DROPSHIP_ITEM_KIND, "id": b.id, "outbound_id": b.outbound_id,
            "amount": amt,
            "product_name": b.product_name or "", "spec": b.spec or "",
            "date": b.date or "",
            "bills": [{
                "bill_id": b.id,
                "outbound_id": b.outbound_id,
                "amount": amt,
                "product_name": b.product_name or "",
                "spec": b.spec or "",
                "date": b.date or "",
            }],
        }
    if kind == DROPSHIP_KIND:
        bills = list(db.execute(select(DropshipBill).where(DropshipBill.outbound_id == rid)).scalars())
        if not bills:
            return None
        amt = round(sum(float(b.amount or 0.0) for b in bills), 2)
        names = list(dict.fromkeys((b.product_name or "").strip() for b in bills if (b.product_name or "").strip()))
        return {
            "kind": DROPSHIP_KIND, "id": rid, "outbound_id": rid, "amount": amt,
            "count": len(bills), "product_names": names,
            "date": bills[0].date or "",
            "bills": [
                {
                    "bill_id": b.id,
                    "outbound_id": b.outbound_id,
                    "amount": round(float(b.amount or 0.0), 2),
                    "product_name": b.product_name or "",
                    "spec": b.spec or "",
                    "date": b.date or "",
                }
                for b in bills
            ],
        }
    if kind == "otherexp":
        e = db.get(OtherExpense, rid)
        if not e:
            return None
        return {
            "kind": "otherexp", "id": e.id, "category": e.category,
            "amount": float(e.amount or 0.0), "fee": float(getattr(e, "fee", 0.0) or 0.0),
            "date": e.date, "remark": e.remark or "", "operator": e.operator or "",
            "pay_status": getattr(e, "pay_status", "paid") or "paid",
            "ref_type": getattr(e, "ref_type", "") or "",
        }
    if kind == "finance":
        f = db.get(FinanceRecord, rid)
        if not f:
            return None
        return {
            "kind": "finance", "id": f.id, "type": f.type,
            "category": f.category, "amount": float(f.amount or 0.0),
            "date": f.date, "remark": f.remark or "", "operator": f.operator or "",
            "pay_status": getattr(f, "pay_status", "paid") or "paid",
        }
    return None


def _sync_single_bill_to_ledger(wh_key: str, snap: dict | None, paid: bool, pay_day: str, operator: str) -> bool:
    if not snap:
        return False
    from ..ledger_sync import (
        delete_synced_ledger_entries,
        rollback_dropship_bills_from_ledger,
        sync_dropship_bills_to_ledger,
        sync_finance_record_to_ledger,
        sync_inbound_to_ledger,
        sync_other_expense_to_ledger,
    )

    k = snap["kind"]
    if k == "inbound":
        if paid:
            return bool(sync_inbound_to_ledger(wh_key, snap, operator=operator, pay_date_override=pay_day))
        return delete_synced_ledger_entries([f"inbound:{wh_key}:{snap['id']}"]) > 0
    if k in (DROPSHIP_ITEM_KIND, DROPSHIP_KIND):
        bills = snap.get("bills") or []
        if paid:
            return bool(sync_dropship_bills_to_ledger(wh_key, k, bills, date=pay_day, operator=operator))
        bill_ids = [int(b["bill_id"]) for b in bills if b.get("bill_id")]
        ob_ids = [int(snap["id"])] if k == DROPSHIP_KIND else []
        return rollback_dropship_bills_from_ledger(
            wh_key, bill_ids, kind=k, outbound_ids=ob_ids, raw_ids=[int(snap["id"])],
        ) > 0
    if k == "otherexp":
        if paid:
            return bool(sync_other_expense_to_ledger(wh_key, snap, operator=operator, pay_date_override=pay_day))
        return delete_synced_ledger_entries(prefix=f"otherexp:{wh_key}:{snap['id']}:") > 0
    if k == "finance":
        if paid:
            return bool(sync_finance_record_to_ledger(wh_key, snap, paid=True, operator=operator, pay_date_override=pay_day))
        return delete_synced_ledger_entries([f"finance:{wh_key}:{snap['id']}"]) > 0
    return False


@router.post("/payables/pay")
def pay_bill(data: PayIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """标记已支付（转入财务报表）或撤销（改回待付款，从报表移出），默认同步中央管理账。"""
    kind = (data.kind or "").strip()
    if float(data.fee or 0) < 0:
        raise HTTPException(400, "手续费不能为负数")
    req_date = (data.date or "").strip()
    status, paid_at = _mark_paid(db, kind, data.id, bool(data.paid), pay_date=req_date)
    snap = _snapshot_bill_for_sync(db, kind, data.id) if data.sync_to_ledger else None
    fee, fee_oe_id = 0.0, None
    fee_remark = ""
    if data.paid and float(data.fee or 0) > 0:
        label = SOURCE_NAME.get(kind, kind)
        fee_remark = f"支付{label} {_pay_label(db, kind, data.id)} 转账手续费"
        fee, fee_oe_id = _record_pay_fee(db, data.fee, paid_at or req_date, user.name, fee_remark)
    db.commit()

    wh_key = get_current_key()
    ledger_synced = False
    if data.sync_to_ledger:
        pay_day = paid_at or req_date or _date.today().isoformat()
        if _sync_single_bill_to_ledger(wh_key, snap, bool(data.paid), pay_day, user.name):
            ledger_synced = True
        if data.paid and fee > 0:
            from ..ledger_sync import sync_pay_fee_to_ledger

            if sync_pay_fee_to_ledger(wh_key, oe_id=fee_oe_id, fee=fee, date=pay_day, remark=fee_remark, operator=user.name):
                ledger_synced = True

    domains = {"payables", "cashflow", "balances", "report"}
    if ledger_synced:
        domains.update({"ledger", "profit"})
    invalidate_finance(domains=domains, warehouse_key=wh_key)

    return {
        "ok": True,
        "kind": kind,
        "id": data.id,
        "source": SOURCE_NAME.get(kind, kind),
        "pay_status": status,
        "paid_at": paid_at,
        "fee": fee,
        "ledger_synced": ledger_synced,
    }


@router.post("/payables/pay-batch")
def pay_bills_batch(data: PayBatchIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """批量标记已支付/撤销（「代发」页签里勾选多张单一次结清），默认同步中央管理账。"""
    kind = (data.kind or "").strip()
    if float(data.fee or 0) < 0:
        raise HTTPException(400, "手续费不能为负数")
    ids = list(dict.fromkeys(int(i) for i in (data.ids or [])))
    if not ids:
        raise HTTPException(400, "请先勾选要处理的账单")
    req_date = (data.date or "").strip()
    batch_pay_day = _resolve_pay_date(req_date) if data.paid else ""
    updated, missing = 0, 0
    updated_ids: list[int] = []
    snaps: list[dict] = []
    for rid in ids:
        try:
            _mark_paid(db, kind, rid, bool(data.paid), pay_date=batch_pay_day)
            updated += 1
            updated_ids.append(rid)
            if data.sync_to_ledger:
                sn = _snapshot_bill_for_sync(db, kind, rid)
                if sn:
                    snaps.append(sn)
        except HTTPException as e:
            if e.status_code != 404:
                raise
            missing += 1
    # 转账手续费：整批只记一笔（不是每单都收）；一笔都没处理成功就不记
    fee, fee_oe_id = 0.0, None
    fee_remark = ""
    if data.paid and updated > 0 and float(data.fee or 0) > 0:
        fee_remark = f"批量支付 {updated} 笔{SOURCE_NAME.get(kind, kind)}账单 转账手续费"
        fee, fee_oe_id = _record_pay_fee(db, data.fee, batch_pay_day, user.name, fee_remark)
    db.commit()

    wh_key = get_current_key()
    ledger_synced = False
    if data.sync_to_ledger and updated > 0:
        from ..ledger_sync import (
            rollback_dropship_bills_from_ledger,
            sync_dropship_bills_to_ledger,
            sync_pay_fee_to_ledger,
        )

        pay_day = batch_pay_day or _date.today().isoformat()
        if kind in (DROPSHIP_KIND, DROPSHIP_ITEM_KIND):
            all_bills = [b for s in snaps for b in (s.get("bills") or [])]
            if data.paid:
                if sync_dropship_bills_to_ledger(wh_key, kind, all_bills, date=pay_day, operator=user.name):
                    ledger_synced = True
            else:
                bill_ids = [int(b["bill_id"]) for b in all_bills if b.get("bill_id")]
                ob_ids = updated_ids if kind == DROPSHIP_KIND else []
                if rollback_dropship_bills_from_ledger(
                    wh_key, bill_ids, kind=kind, outbound_ids=ob_ids, raw_ids=updated_ids,
                ) > 0:
                    ledger_synced = True
        else:
            for sn in snaps:
                if _sync_single_bill_to_ledger(wh_key, sn, bool(data.paid), pay_day, user.name):
                    ledger_synced = True

        if data.paid and fee > 0:
            if sync_pay_fee_to_ledger(wh_key, oe_id=fee_oe_id, fee=fee, date=pay_day, remark=fee_remark, operator=user.name):
                ledger_synced = True

    if updated > 0:
        domains = {"payables", "cashflow", "balances", "report"}
        if ledger_synced:
            domains.update({"ledger", "profit"})
        invalidate_finance(domains=domains, warehouse_key=wh_key)

    return {"ok": True, "kind": kind, "updated": updated, "missing": missing, "fee": fee, "ledger_synced": ledger_synced}


@router.get("/payables/dropship")
def list_dropship_bills(
    date_from: str = "",
    date_to: str = "",
    include_paid: int = 0,
    limit: int = 300,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """代发应付明细（「待付款账单 → 代发」页签）：按「商品 + 规格 + 单位 + 出库日期 + 店铺」分行。

    金额 = 代发成本（出库行 cogs = 成本单价 × 基础数量）。它本来就已计入该单结转成本，
    这里只做「付给代发方」的付款核对，所以不影响报表口径；付款状态独立于出库单
    （出库单的收付款状态是客户回款）。

    说明：聚水潭出库单常一次导入多个日期，若只按「商品 + 规格」跨日期合并，日期列会显示成
    「2026-09-22 ~ 2026-10-04」这样的区间，看不出每天应付多少。这里把出库日期也并进分组键，
    同款规格按天分别成行，付款核对更清晰（每行仍可单独标记已付/撤销）。
    店铺（出库单客户）也并入分组键：同一商品在聚水潭店和京东 POP 店各有一份代发货时，
    分行显示、可直接按店铺筛选，不会只看到金额大的那一行。
    """
    q = (
        select(DropshipBill, func.coalesce(Outbound.customer, ""))
        .join(Outbound, Outbound.id == DropshipBill.outbound_id)
    )
    if date_from:
        q = q.where(DropshipBill.date >= date_from)
    if date_to:
        q = q.where(DropshipBill.date <= date_to)
    if not include_paid:
        q = q.where(func.coalesce(DropshipBill.pay_status, "unpaid") == "unpaid")
    rows = db.execute(
        q.order_by(DropshipBill.date.desc(), DropshipBill.id.desc())
    ).all()

    groups: dict[tuple, dict] = {}
    bill_pending_amount = 0.0
    bill_paid_amount = 0.0
    for b, customer in rows:
        spec = (b.spec or "").strip()
        unit = (b.unit or "").strip()
        day = (b.date or "").strip()   # 出库日期：并入分组键，按天分行（避免多日单据被合并成日期区间）
        customer = (customer or "").strip()
        b_status = "unpaid" if (b.pay_status or "unpaid") == "unpaid" else "paid"
        b_amt = float(b.amount or 0.0)
        if b_status == "unpaid":
            bill_pending_amount += b_amt
        else:
            bill_paid_amount += b_amt
        # 将付款状态纳入分组键，严格分离已付/未付，避免同日同品混合导致待付合计虚高
        g = groups.setdefault((b.product_id, spec, unit, day, customer, b_status), {
            "product_id": b.product_id,
            "product_name": b.product_name or "",
            "spec": spec,
            "unit": unit,
            "date": day,
            "customer": customer,
            "pay_status": b_status,
            "base_unit": b.base_unit or "",
            "quantity": 0.0,
            "quantity_base": 0.0,
            "amount": 0.0,
            "order_ids": set(),
            "bill_ids": [],
            "sale_amount": 0.0,
            "sale_price": 0.0,
            "unit_cost": 0.0,
            "unpaid": 0,
            "paid_at": "",
            "operator": "",
        })
        g["quantity"] += b.quantity or 0.0
        g["quantity_base"] += b.quantity_base or 0.0
        g["amount"] = round(g["amount"] + b_amt, 2)
        g["sale_amount"] = round(g["sale_amount"] + (b.sale_amount or 0.0), 2)
        g["order_ids"].add(b.outbound_id)
        g["bill_ids"].append(b.id)
        if b_status == "unpaid":
            g["unpaid"] += 1
        else:
            g["paid_at"] = max(g["paid_at"], b.paid_at or b.date or "")
        if not g["operator"]:
            g["operator"] = b.operator or ""
        if not g["unit_cost"]:
            g["unit_cost"] = round(b.unit_cost or 0.0, 6)
        if not g["sale_price"]:
            g["sale_price"] = round(b.sale_price or 0.0, 4)

    cat_map = product_category_map(db)
    out: list[dict] = []
    for (pid, spec, unit, day, customer, b_status), g in groups.items():
        qty = round(g["quantity"], 4)
        out.append({
            "product_id": pid,
            "product_name": g["product_name"],
            "category": cat_map.get(pid, ""),
            "spec": spec,
            "unit": unit,
            "date": day,
            "customer": customer,
            "base_unit": g["base_unit"],
            "quantity": qty,
            "quantity_base": round(g["quantity_base"], 4),
            "unit_price": _unit_price_of(g["amount"], qty),   # 成本单价（按下单单位）= 代发成本 ÷ 单量
            "unit_cost": g["unit_cost"],
            "sale_price": g["sale_price"],
            "sale_amount": g["sale_amount"],
            "amount": g["amount"],        # 应付 = 代发成本
            "order_count": len(g["order_ids"]),
            "order_ids": sorted(g["order_ids"]),
            "bill_ids": g["bill_ids"],
            # 每行只含同一天的单据：起止日期相同，前端直接显示单日，不再出现「09-22 ~ 10-04」区间
            "date_from": day,
            "date_to": day,
            "pay_status": b_status,
            "unpaid_count": g["unpaid"],
            "paid_at": g["paid_at"],
            "operator": g["operator"],
        })
    # 先按「待结清优先 + 金额倒序」，再按出库日期倒序（稳定排序：同一天内保持上面的顺序），
    # 这样列表从上到下就是「最近的日期 → 更早的日期」，一眼能看出每天应付多少
    out.sort(key=lambda x: (x["pay_status"] != "unpaid", -x["amount"]))
    out.sort(key=lambda x: x["date"] or "", reverse=True)
    pend = [x for x in out if x["pay_status"] == "unpaid"]
    # 合计按全部算（不受下面截断影响），但列表只回最近 limit 行：
    # 按「商品+规格+日期」分行后行数会比原来多，前端渲染上万行会很卡；截断后上面会提示
    # 「仅列最近 N 行」，此时可用日期区间（服务端过滤）缩小范围。
    shown = out[: max(1, min(int(limit or 0) or 300, 2000))]
    return {
        "groups": shown,
        "truncated": len(out) > len(shown),
        "limit": len(shown),
        "total": {
            "groups": len(out),
            "orders": sum(x["order_count"] for x in out),
            "quantity": round(sum(x["quantity"] for x in out), 4),
            "amount": round(bill_pending_amount + bill_paid_amount, 2),
            "pending_groups": len(pend),
            "pending_amount": round(bill_pending_amount, 2),
            "paid_amount": round(bill_paid_amount, 2),
        },
    }


def _dropship_item_label(product_name: str, spec: str) -> str:
    """商品/规格显示文本：规格已包含在商品名中时不重复拼接。"""
    name = (product_name or "").strip()
    sp = (spec or "").strip()
    if sp and sp not in name:
        return f"{name}{sp}" if name else sp
    return name or sp or "代发商品"


def _clean_num(v: float, nd: int = 4):
    val = round(float(v or 0.0), nd)
    if abs(val - round(val)) < 1e-9:
        return int(round(val))
    return val


def _display_width(s: str) -> int:
    return sum(2 if ord(ch) > 127 else 1 for ch in str(s or ""))


def _build_dropship_workbook(rows: list[DropshipExportRow]) -> Workbook:
    """按「日期 | 商品/规格 | 单价 | 单量 | 应付金额 | 待结清总计」生成带合并单元格的 Excel。

    - 按日期升序、同日按商品/规格排序；
    - 相同日期在 A 列纵向合并居中；
    - F 列纵向合并跨所有数据行，显示待结清总计金额。
    """
    sorted_rows = sorted(
        rows,
        key=lambda r: (
            (r.date or "").strip(),
            _dropship_item_label(r.product_name, r.spec),
            float(r.unit_price or 0.0),
        ),
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "代发待付款账单"

    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    align_center = Alignment(horizontal="center", vertical="center")
    font_header = Font(name="宋体", size=11, bold=True)
    font_data = Font(name="宋体", size=11)
    font_paid = Font(name="宋体", size=11, color="888888")
    font_total = Font(name="宋体", size=12, bold=True)
    fill_header = PatternFill(fill_type="solid", start_color="F3F4F6", end_color="F3F4F6")

    headers = ["日期", "商品/规格", "单价", "单量", "应付金额", "待结清总计"]
    ws.append(headers)
    ws.row_dimensions[1].height = 24
    for col in range(1, 7):
        c = ws.cell(row=1, column=col)
        c.font = font_header
        c.alignment = align_center
        c.border = border
        c.fill = fill_header

    pending_total = round(
        sum(float(r.amount or 0.0) for r in sorted_rows if (r.pay_status or "unpaid") == "unpaid"),
        2,
    )

    max_label_w = _display_width("商品/规格")
    for idx, r in enumerate(sorted_rows, start=2):
        day_str = (r.date or "").strip()
        label = _dropship_item_label(r.product_name, r.spec)
        max_label_w = max(max_label_w, _display_width(label))
        is_paid = (r.pay_status or "unpaid") != "unpaid"
        row_font = font_paid if is_paid else font_data

        c_date = ws.cell(row=idx, column=1)
        if DATE_RE.match(day_str):
            y, m, d = (int(p) for p in day_str.split("-"))
            c_date.value = _date(y, m, d)
            c_date.number_format = "yyyy/m/d"
        else:
            c_date.value = day_str

        c_item = ws.cell(row=idx, column=2, value=label)
        c_price = ws.cell(row=idx, column=3, value=_clean_num(r.unit_price, 4))
        qty_val = float(r.quantity or 0.0)
        c_qty = ws.cell(row=idx, column=4, value=None if abs(qty_val) < 1e-9 else _clean_num(qty_val, 4))
        c_amt = ws.cell(row=idx, column=5, value=_clean_num(r.amount, 2))
        c_tot = ws.cell(row=idx, column=6)

        ws.row_dimensions[idx].height = 22
        for cell in (c_date, c_item, c_price, c_qty, c_amt, c_tot):
            cell.alignment = align_center
            cell.border = border
            cell.font = row_font
        # 日期列和待结清总计列始终保持黑色字（整组跨多行）
        c_date.font = font_data

    last_row = len(sorted_rows) + 1
    if sorted_rows:
        # 相同日期纵向合并 A 列
        grp_start = 2
        prev_day = (sorted_rows[0].date or "").strip()
        for idx in range(3, last_row + 2):
            cur_day = (sorted_rows[idx - 2].date or "").strip() if idx <= last_row else None
            if cur_day != prev_day:
                if idx - 1 > grp_start:
                    ws.merge_cells(start_row=grp_start, start_column=1, end_row=idx - 1, end_column=1)
                grp_start = idx
                prev_day = cur_day

        # F 列纵向合并跨所有数据行，写待结清总计金额
        tot_cell = ws.cell(row=2, column=6, value=_clean_num(pending_total, 2))
        tot_cell.font = font_total
        tot_cell.alignment = align_center
        if last_row > 2:
            ws.merge_cells(start_row=2, start_column=6, end_row=last_row, end_column=6)

    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = max(16, min(42, max_label_w + 4))
    ws.column_dimensions["C"].width = 11
    ws.column_dimensions["D"].width = 10
    ws.column_dimensions["E"].width = 13
    ws.column_dimensions["F"].width = max(14, _display_width(str(_clean_num(pending_total, 2))) + 6)
    return wb


@router.post("/payables/dropship/export")
def export_dropship_excel(
    data: DropshipExportIn,
    user: User = Depends(get_current_user),
):
    """导出「待付款账单 → 代发」当前视图为 Excel（日期纵向合并、末列合并待结清总计）。"""
    if not data.rows:
        raise HTTPException(400, "当前视图没有可导出的数据")

    wb = _build_dropship_workbook(data.rows)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    dates = sorted({(r.date or "").strip() for r in data.rows if (r.date or "").strip()})
    d_from = (data.date_from or "").strip() or (dates[0] if dates else "")
    d_to = (data.date_to or "").strip() or (dates[-1] if dates else "")
    parts = ["代发待付款账单"]
    if d_from and d_to:
        parts.append(d_from if d_from == d_to else f"{d_from}_{d_to}")
    elif d_from or d_to:
        parts.append(d_from or d_to)
    kw = re.sub(r'[\\/:*?"<>|\s]+', "_", (data.keyword or "").strip()).strip("_")
    if kw:
        parts.append(kw[:24])
    filename = "_".join(parts) + ".xlsx"
    cd = 'attachment; filename="dropship_payables.xlsx"; filename*=UTF-8\'\'' + quote(filename, safe="")
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": cd},
    )


def _mark_paid(db: Session, kind: str, rid: int, paid: bool, pay_date: str = "") -> tuple[str, str]:
    """把一张账单标记为已支付/撤销，返回 (pay_status, paid_at)。

    代发（dropship）按出库单批量更新它名下的规格明细；其余 kind 更新单据自身，
    入库/出库还要把自动生成的财务流水与其他收支（金额调整 / 运费装卸）一起跟着走。
    """
    status = "paid" if paid else "unpaid"
    paid_at = _resolve_pay_date(pay_date) if paid else ""
    if kind == DROPSHIP_ITEM_KIND:
        # 代发页签：按「商品+规格」合并后的行结算，ids 是账单行 id（可能跨多张出库单）
        bill = db.get(DropshipBill, rid)
        if not bill:
            raise HTTPException(404, "账单不存在")
        bill.pay_status, bill.paid_at = status, paid_at
        return status, paid_at
    if kind == DROPSHIP_KIND:
        bills = list(db.execute(select(DropshipBill).where(DropshipBill.outbound_id == rid)).scalars())
        if not bills:
            raise HTTPException(404, "账单不存在")
        for b in bills:
            b.pay_status, b.paid_at = status, paid_at
        return status, paid_at
    model = MODEL_OF.get(kind)
    if not model:
        raise HTTPException(400, "未知的账单类型")
    rec = db.get(model, rid)
    if not rec:
        raise HTTPException(404, "账单不存在")
    rec.pay_status, rec.paid_at = status, paid_at
    # 入库单还有「已付金额」：点已支付即整单结清（已付 = 应付合计），撤销则清零；
    # 部分付款的单据结清后不再留在待付款账单里
    if kind == "inbound" and hasattr(rec, "paid_amount"):
        rec.paid_amount = pay_due(
            rec.total_amount, getattr(rec, "adjust_amount", 0.0),
            getattr(rec, "freight", 0.0), getattr(rec, "handling", 0.0), getattr(rec, "fee", 0.0),
        ) if paid else 0.0
    # 入库/出库会自动生成财务流水（采购支出 / 销售收入 / 人工打包费），状态要跟着走
    if kind in ("inbound", "outbound"):
        for f in db.execute(
            select(FinanceRecord).where(FinanceRecord.ref_type == kind, FinanceRecord.ref_id == rec.id)
        ).scalars():
            f.pay_status, f.paid_at = rec.pay_status, rec.paid_at
        # 单据带出的其他收支同样随主单结算：金额调整(ref_type=kind) + 入库运费/装卸镜像行
        # （inbound_fee=已摊批次成本；inbound_fee_exp=零数量开支单，两者的付款状态都跟主单走）
        exp_types = [kind] + (["inbound_fee", "inbound_fee_pending", "inbound_fee_exp"] if kind == "inbound" else [])
        for e in db.execute(
            select(OtherExpense).where(OtherExpense.ref_type.in_(exp_types), OtherExpense.ref_id == rec.id)
        ).scalars():
            e.pay_status, e.paid_at = rec.pay_status, rec.paid_at
    return status, paid_at
