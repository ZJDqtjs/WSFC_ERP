"""其他收支：仓库/经营中的零散支出与收入（网线费、安装费、机器费、供应商补偿等）。

- 按「费用类型 + 日期」独立记账，供「经营分析 → 其他收支」页做按日 / 按月 / 按类型统计；
- 数据上**收入 = 负数的 OtherExpense**（如入库单「供应商补偿」镜像行、手工登记的其他收入），
  支出 = 正数；财务报表（/report/summary）与工作台（/dashboard）把净额并入「期间费用」，
  从毛利中扣减得到净利——所以不要再在「手动记账」里重复录一遍，避免重复扣减。
"""
import re
from datetime import date as _date
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..auth import get_current_user
from ..database import get_db
from ..models import Inbound, OtherExpense, User
from ..services import INBOUND_FEE_EXPENSE_REF, INBOUND_FEE_PENDING_REF, INBOUND_FEE_REF

router = APIRouter(prefix="/api", tags=["other-expense"])

# 预设费用类型（前端下拉建议；也允许直接输入新类型，保存后自动进入建议列表）
PRESET_CATEGORIES = [
    "金额调整",  # 入库/出库抹零·凑整自动生成（也可手动登记）
    "运费", "装卸费",  # 入库单「运费/装卸费」自动生成镜像行（已计入批次成本，报表期间费用不重复扣）；也可手动登记
    "供应商补偿",  # 入库单「供应商补偿」自动生成镜像行（负数=其他收入）；也可手动登记
    "网线费", "安装费", "机器费", "样品费", "设备维修", "水电费", "搬运费", "办公用品", "其他",
]

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 「其他收入」页签的预设类型（与支出的预设分开，登记收入时下拉建议更贴切）
INCOME_PRESET_CATEGORIES = ["供应商补偿", "返利", "赔偿", "利息收入", "其他"]


class OtherExpenseIn(BaseModel):
    category: str
    amount: float      # 入账金额（元）：支出侧即「转出金额 + 手续费」的合计，手续费不再叠加
    fee: float = 0     # 其中转账手续费（元）：只作备查拆分，供明细里看出「含手续费多少」
    date: str
    remark: str = ""
    pay_status: str = "paid"  # paid 已付款（默认）/ unpaid 待付款（先进「待付款账单」，支付后才计入报表）
    # expense = 支出（存正数）/ income = 收入（存负数，如供应商补偿、返利）
    kind: str = "expense"
    sync_to_ledger: bool = True  # 默认同步到中央管理账（移动端/老客户端不传也默认同步）


def _to_dict(e: OtherExpense) -> dict:
    return {
        "id": e.id,
        "category": e.category,
        "amount": round(e.amount or 0.0, 2),
        "fee": round(getattr(e, "fee", 0.0) or 0.0, 2),
        "date": e.date,
        "remark": e.remark or "",
        "operator": e.operator or "",
        "pay_status": getattr(e, "pay_status", "paid") or "paid",
        "paid_at": getattr(e, "paid_at", "") or "",
        # 来源单据（入库/出库金额调整自动生成）：非空表示由单据带出，删除/改日期随单据同步
        "ref_type": getattr(e, "ref_type", "") or "",
        "ref_id": getattr(e, "ref_id", None),
        "created_at": e.created_at.isoformat(timespec="seconds") if e.created_at else "",
    }


def _clean(data: OtherExpenseIn) -> tuple[str, float, float, str, str, str]:
    """校验并归一化：返回 (类型, 入库金额, 其中手续费, 日期, 备注, 付款状态)。

    支出存正数；收入存**负数**（与「供应商补偿」镜像行同一约定，报表期间费用自动冲减）。
    手续费是 amount 已含的一部分（前端登记时就把「转出金额 + 手续费」合计进 amount），
    这里只校验 0 ≤ 手续费 ≤ 金额、不再叠加；收入侧不记手续费（恒为 0）。
    收入默认立即到账，付款状态恒为已付款（避免出现负数的待付款账单）。
    """
    category = (data.category or "").strip()
    if not category:
        raise HTTPException(400, "请填写费用类型（如 网线费 / 安装费 / 机器费 / 样品费）")
    if len(category) > 32:
        raise HTTPException(400, "费用类型过长（≤32 字）")
    kind = "income" if (data.kind or "").strip() == "income" else "expense"
    try:
        amount = round(abs(float(data.amount)), 2)
        fee = round(abs(float(data.fee or 0)), 2)
    except (TypeError, ValueError):
        raise HTTPException(400, "金额格式不正确")
    if amount <= 0:
        raise HTTPException(400, "金额必须大于 0")
    if kind == "income":
        amount = -amount
        fee = 0.0
        pay = "paid"
    else:
        if fee > amount + 0.005:
            raise HTTPException(400, "手续费不能高于金额（金额请填「转出金额 + 手续费」的合计）")
        pay = "unpaid" if (data.pay_status or "").strip() == "unpaid" else "paid"
    day = (data.date or "").strip()
    if not DATE_RE.match(day):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    return category, amount, fee, day, (data.remark or "").strip(), pay


@router.get("/other-expenses")
def list_other_expenses(
    date_from: str = "",
    date_to: str = "",
    category: str = "",
    kind: str = "",   # expense=只看支出（正数）/ income=只看收入（负数）；空=全部（老客户端兼容）
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """收支明细：按日期倒序（可按日期区间 / 类型 / 支出-收入过滤）。"""
    q = select(OtherExpense).order_by(OtherExpense.date.desc(), OtherExpense.id.desc())
    if date_from:
        q = q.where(OtherExpense.date >= date_from)
    if date_to:
        q = q.where(OtherExpense.date <= date_to)
    if category:
        q = q.where(OtherExpense.category == category)
    if kind == "income":
        q = q.where(OtherExpense.amount < 0)
    elif kind == "expense":
        q = q.where(OtherExpense.amount >= 0)
    rows = list(db.execute(q).scalars())
    out = [_to_dict(e) for e in rows]
    # 运费/装卸费镜像行补商品与归属批次：前端「商品运卸费」页要直接显示「哪批货、并到哪里」
    fee_rows = [
        e for e in rows
        if e.ref_type in (INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF, INBOUND_FEE_EXPENSE_REF)
    ]
    if fee_rows:
        src_ids = {e.ref_id for e in fee_rows if e.ref_id}
        srcs = {
            i.id: i for i in db.execute(
                select(Inbound).options(selectinload(Inbound.product)).where(Inbound.id.in_(src_ids))
            ).scalars()
        }
        target_ids = {i.fee_for_id for i in srcs.values() if i.fee_for_id}
        targets = {
            i.id: i for i in db.execute(
                select(Inbound).where(Inbound.id.in_(target_ids))
            ).scalars()
        } if target_ids else {}
        for d, e in zip(out, rows):
            if e.ref_type not in (INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF, INBOUND_FEE_EXPENSE_REF):
                continue
            src = srcs.get(e.ref_id)
            d["ref_code"] = src.code if src else ""
            d["product_name"] = src.product.name if (src and src.product) else ""
            d["fee_for_id"] = getattr(src, "fee_for_id", None) if src else None
            d["fee_for_code"] = (
                targets[src.fee_for_id].code
                if (src and src.fee_for_id and src.fee_for_id in targets) else ""
            )
    return out


def _span_days(date_from: str, date_to: str, rows: list[OtherExpense]) -> int:
    """统计区间天数（算日均用）：优先按查询区间，其次按数据实际跨度。"""
    def _parse(s: str):
        try:
            return datetime.strptime(s, "%Y-%m-%d").date()
        except Exception:
            return None

    f, t = _parse(date_from), _parse(date_to)
    if f and t and t >= f:
        return (t - f).days + 1
    days = sorted(r.date for r in rows if DATE_RE.match(r.date or ""))
    if days:
        f2, t2 = _parse(days[0]), _parse(days[-1])
        if f2 and t2:
            return (t2 - f2).days + 1
    return 1 if rows else 0


@router.get("/other-expenses/stats")
def other_expense_stats(
    date_from: str = "",
    date_to: str = "",
    kind: str = "",   # expense=只统计支出 / income=只统计收入；空=净额（老客户端兼容）
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """收支统计：今日 / 本月 / 所选区间（合计、笔数、日均）+ 按日 / 按月 / 按类型。

    kind=expense 只统计支出（正数行）；kind=income 只统计收入（负数行，如供应商补偿），
    且**金额按正数返回**（收入 ¥500 就显示 500，不用前端再翻符号）——报表的净额口径不受影响。
    """
    today = _date.today().isoformat()
    month = today[:7]
    rows = list(db.execute(select(OtherExpense)).scalars())  # 表很小，一次取回做多口径统计
    if kind == "income":
        rows = [r for r in rows if (r.amount or 0.0) < 0]
        sign = -1.0   # 收入行存负数，统计口径翻成正数
    elif kind == "expense":
        rows = [r for r in rows if (r.amount or 0.0) >= 0]
        sign = 1.0
    else:
        sign = 1.0

    # 商品运卸费（ref_type=inbound_fee）：已并入批次成本、随销量在毛利里扣减，不再算「其他支出」；
    # 待摊（inbound_fee_pending）：还没并入批次，也不进其他支出，单列等下次入库；
    # 历史未挂批次的 inbound_fee_exp 仍按期间费用保留，避免老账凭空少钱。
    fee_rows = [r for r in rows if r.ref_type == INBOUND_FEE_REF]
    pending_rows = [r for r in rows if r.ref_type == INBOUND_FEE_PENDING_REF]
    legacy_fee_rows = [r for r in rows if r.ref_type == INBOUND_FEE_EXPENSE_REF]
    rows = [r for r in rows if r.ref_type not in (INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF)]

    def _sum(items: list[OtherExpense]) -> float:
        return round(sum(sign * (x.amount or 0.0) for x in items), 2)

    def _fee_sum(items: list[OtherExpense]) -> float:
        return round(sum(abs(x.amount or 0.0) for x in items), 2)

    today_rows = [r for r in rows if r.date == today]
    month_rows = [r for r in rows if (r.date or "").startswith(month)]
    range_rows = [
        r for r in rows
        if (not date_from or (r.date or "") >= date_from) and (not date_to or (r.date or "") <= date_to)
    ]

    by_category: dict[str, float] = {}
    by_day: dict[str, dict] = {}
    by_month: dict[str, dict] = {}
    for r in range_rows:
        amt = sign * (r.amount or 0.0)
        by_category[r.category] = by_category.get(r.category, 0.0) + amt
        for bucket, key in ((by_day, r.date), (by_month, (r.date or "")[:7])):
            b = bucket.setdefault(key, {"amount": 0.0, "count": 0})
            b["amount"] += amt
            b["count"] += 1

    span = _span_days(date_from, date_to, range_rows)
    range_total = _sum(range_rows)
    fee_range_rows = [
        r for r in fee_rows
        if (not date_from or (r.date or "") >= date_from) and (not date_to or (r.date or "") <= date_to)
    ]
    pending_range_rows = [
        r for r in pending_rows
        if (not date_from or (r.date or "") >= date_from) and (not date_to or (r.date or "") <= date_to)
    ]
    legacy_range_rows = [
        r for r in legacy_fee_rows
        if (not date_from or (r.date or "") >= date_from) and (not date_to or (r.date or "") <= date_to)
    ]
    fee_by_category: dict[str, float] = {}
    for r in fee_range_rows:
        fee_by_category[r.category] = round(fee_by_category.get(r.category, 0.0) + abs(r.amount or 0.0), 2)
    pending_by_category: dict[str, float] = {}
    for r in pending_range_rows:
        pending_by_category[r.category] = round(
            pending_by_category.get(r.category, 0.0) + abs(r.amount or 0.0), 2
        )
    used = {r.category for r in rows}
    base_presets = INCOME_PRESET_CATEGORIES if kind == "income" else PRESET_CATEGORIES
    return {
        "kind": "income" if kind == "income" else ("expense" if kind == "expense" else ""),
        "today": today,
        "month": month,
        "today_total": _sum(today_rows),
        "month_total": _sum(month_rows),
        "date_from": date_from,
        "date_to": date_to,
        "range_total": range_total,
        "range_count": len(range_rows),
        "range_days": span,
        "range_daily_avg": round(range_total / span, 2) if span else 0.0,
        # 商品运卸费（已计入商品成本，不计入上面的「其他支出」合计）
        "product_fee_total": _fee_sum(fee_range_rows),
        "product_fee_count": len(fee_range_rows),
        "product_fee_by_category": [
            {"category": k, "amount": round(v, 2)}
            for k, v in sorted(fee_by_category.items(), key=lambda kv: -kv[1])
        ],
        # 待摊：还没并入任何批次，等下次同商品入库自动并入（不计入其他支出）
        "pending_fee_total": _fee_sum(pending_range_rows),
        "pending_fee_count": len(pending_range_rows),
        "pending_fee_by_category": [
            {"category": k, "amount": round(v, 2)}
            for k, v in sorted(pending_by_category.items(), key=lambda kv: -kv[1])
        ],
        # 历史「数量 0 且没挂批次」的运费：仍按期间费用计（已含在 range_total 里），单独提示
        "legacy_fee_total": _fee_sum(legacy_range_rows),
        "legacy_fee_count": len(legacy_range_rows),
        "by_category": [
            {"category": k, "amount": round(v, 2), "count": sum(1 for r in range_rows if r.category == k)}
            for k, v in sorted(by_category.items(), key=lambda kv: -kv[1])
        ],
        "by_day": [
            {"date": k, "amount": round(v["amount"], 2), "count": v["count"]}
            for k, v in sorted(by_day.items(), reverse=True)
        ],
        "by_month": [
            {"month": k, "amount": round(v["amount"], 2), "count": v["count"]}
            for k, v in sorted(by_month.items(), reverse=True)
        ],
        # 前端下拉建议 = 预设类型 + 当前口径里已用过的自定义类型
        "presets": base_presets + sorted(used - set(base_presets)),
    }


@router.post("/other-expenses")
def create_other_expense(
    data: OtherExpenseIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    """登记一笔其他收支（操作员固定为当前登录账号）。

    待付款的开支先进「待付款账单」，点「已支付」后才计入财务报表的期间费用。
    """
    category, amount, fee, day, remark, pay = _clean(data)
    e = OtherExpense(
        category=category, amount=amount, fee=fee, date=day, remark=remark, operator=user.name,
        pay_status=pay, paid_at=day if pay == "paid" else "",
    )
    db.add(e)
    db.commit()
    db.refresh(e)
    item = _to_dict(e)
    ledger_synced = False
    if data.sync_to_ledger and pay == "paid":
        from ..database import get_current_key
        from ..ledger_sync import sync_other_expense_to_ledger

        ledger_synced = bool(sync_other_expense_to_ledger(get_current_key(), item, operator=user.name))
    return {"ok": True, "item": item, "ledger_synced": ledger_synced}


@router.put("/other-expenses/{eid}")
def update_other_expense(
    eid: int, data: OtherExpenseIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    e = db.get(OtherExpense, eid)
    if not e:
        raise HTTPException(404, "开支记录不存在")
    if e.ref_type:
        raise HTTPException(400, "该笔开支由单据自动带出（金额调整 / 入库运费·装卸费），请在来源单据中修改或删除")
    category, amount, fee, day, remark, pay = _clean(data)
    e.category, e.amount, e.fee, e.date, e.remark = category, amount, fee, day, remark
    if pay != (e.pay_status or "paid"):
        e.pay_status = pay
        e.paid_at = day if pay == "paid" else ""
    db.commit()
    db.refresh(e)
    item = _to_dict(e)
    if data.sync_to_ledger:
        from ..database import get_current_key
        from ..ledger_sync import sync_other_expense_to_ledger

        sync_other_expense_to_ledger(get_current_key(), item, operator=user.name)
    return {"ok": True, "item": item}


@router.delete("/other-expenses/{eid}")
def delete_other_expense(
    eid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    e = db.get(OtherExpense, eid)
    if not e:
        raise HTTPException(404, "开支记录不存在")
    if e.ref_type:
        # 金额调整 / 入库运费·装卸镜像行随单据自动维护，删改请操作源单据（删单自动级联删除）
        raise HTTPException(400, "该开支由单据自动带出，需在对应入库/出库单据中修改或删除")
    db.delete(e)
    db.commit()
    from ..database import get_current_key
    from ..ledger_sync import delete_synced_ledger_entries

    delete_synced_ledger_entries(prefix=f"otherexp:{get_current_key()}:{eid}:")
    return {"ok": True}
