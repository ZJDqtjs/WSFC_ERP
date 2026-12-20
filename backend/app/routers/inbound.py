import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..auth import get_current_user
from ..database import get_current_key, get_db
from ..models import FinanceRecord, Inbound, OtherExpense, Product, StockMovement, User
from ..services import (
    create_cross_purchase_return,
    create_inbound,
    create_purchase_return,
    inbound_edit_impact,
    inbound_fee_total,
    inbound_pay_fields,
    inbound_unit_factor,
    pay_due,
    pending_fee_inbounds,
    purge_inbounds,
    recompute_product,
    returned_qty_of_inbound,
    sync_compensation_expense,
    sync_doc_edit,
    sync_inbound_batch_movement,
    sync_inbound_fee_expenses,
    validate_fee_target,
)

router = APIRouter(prefix="/api/inbounds", tags=["inbound"])

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class BatchIds(BaseModel):
    ids: list[int]


class InboundIn(BaseModel):
    product_id: int
    unit: str
    quantity: float
    unit_price: float
    supplier: str = ""
    operator: str = ""
    date: str
    remark: str = ""
    pay_status: str = "paid"  # paid 已付款（默认）/ partial 部分付款 / unpaid 待付款（先进「待付款账单」）
    # 部分付款时已付的金额（按 应付合计 = 货款 + 调整 + 运费 + 装卸 收口，0 < paid_amount < 应付）
    paid_amount: float = 0.0
    # 金额调整（抹零/凑整）：正=多付给供应商，负=少付。商品成本按原价不变，差额自动记「金额调整」其他收支
    adjust_amount: float = 0.0
    # 运费 / 装卸费 / 转账手续费（选填，≥0）：计入该批次到岸成本（体现在这个品的毛利上），
    # 并自动在「其他收支 → 商品运卸费」生成镜像行供查询（ref_type="inbound_fee"，报表期间费用不重复扣）。
    # 数量为 0 时 fee_for_id 可选：填了立即并入该批次；不填=待摊，等该商品下次有数量入库自动并入。
    freight: float = 0.0
    handling: float = 0.0
    fee: float = 0.0
    fee_for_id: int | None = None
    # 新批次吸收同商品待摊运费时：金额相同 → "skip"（默认，跳过重复那笔）/ "add"（两笔都算）；
    # 金额不同忽略此值，固定两笔相加。
    pending_fee_mode: str = ""
    # 供应商补偿（选填，≥0）：供应商退的钱/赔偿，自动记「其他收支 → 供应商补偿」负数行冲减期间费用
    compensation: float = 0.0
    sync_to_ledger: bool = True  # 默认将已付/部分付款入库单同步记入中央管理账（货款/包材实付）


class InboundUpdate(BaseModel):
    """手动修改入库单：可改 供应商 / 日期 / 付款状态 / 运费 / 装卸费 / 供应商补偿 / 数量 / 单价。

    数量、单价改动会先核算影响范围（见 /impact），保存后按 FIFO 重算库存与受影响的出库成本。
    """

    supplier: str = ""
    date: str
    pay_status: str = "paid"
    # 部分付款时的已付金额：None = 沿用单据上已有的已付金额（改其它字段时不至于把已付清空）
    paid_amount: float | None = None
    # 运费 / 装卸费 / 转账手续费（选填，≥0）：None = 不修改；填了会重算批次到岸成本与该品均价/毛利，
    # 并同步「其他收支 → 商品运卸费」镜像行（日期随入库单日期）。
    freight: float | None = None
    handling: float | None = None
    fee: float | None = None
    # 数量 0 的运费单：这笔费用并入哪张同商品入库单（可选；不填=待摊，等下次同商品入库自动并入）
    fee_for_id: int | None = None
    # 供应商补偿（选填，≥0）：None = 不修改；填了/清零会同步「其他收支 → 供应商补偿」镜像行
    compensation: float | None = None
    # 数量（按单据单位）/ 单价（元/单位）：None = 不修改；填了会改库存流水与采购支出，并按 FIFO 重算
    quantity: float | None = None
    unit_price: float | None = None


class InboundBatchIn(BaseModel):
    """一次录入多个商品：每行一张入库单（前端把共用的供应商/日期/付款状态/备注填进每一行）。"""

    items: list[InboundIn] = []


def _to_dict(r: Inbound, returned: float = 0.0, return_code: str = "", fee_for_code: str = "") -> dict:
    status = getattr(r, "pay_status", "paid") or "paid"
    adjust = round(getattr(r, "adjust_amount", 0.0) or 0.0, 2)
    freight = round(getattr(r, "freight", 0.0) or 0.0, 2)
    handling = round(getattr(r, "handling", 0.0) or 0.0, 2)
    fee = round(getattr(r, "fee", 0.0) or 0.0, 2)
    due = pay_due(r.total_amount, adjust, freight, handling, fee)   # 应付合计（= 表单上的「实付」）
    paid_amount = round(getattr(r, "paid_amount", 0.0) or 0.0, 2)
    if status == "paid":
        paid_amount = due
    elif status == "unpaid":
        paid_amount = 0.0
    else:
        paid_amount = round(max(0.0, min(paid_amount, due)), 2)
    is_return = bool(getattr(r, "is_return", False))
    qty = float(r.quantity or 0.0)
    can_return = (not is_return) and float(r.quantity_base or 0.0) > 0 and (qty - returned) > 1e-6
    return {
        "id": r.id,
        "code": r.code,
        "product_id": r.product_id,
        "product_name": r.product.name if r.product else "",
        "unit": r.unit,
        "quantity": r.quantity,
        "quantity_base": r.quantity_base,
        "unit_price": r.unit_price,
        "total_amount": r.total_amount,
        "adjust_amount": adjust,
        "final_amount": round((r.total_amount or 0.0) + adjust, 2),
        # 运费/装卸费/手续费：已计入批次到岸成本（landed_amount = 货款 + 这几项），并在「其他收支」留有镜像行
        "freight": freight,
        "handling": handling,
        "fee": fee,
        # 数量 0 的运费单：费用并入的目标入库单（code 供列表/明细直接展示）
        "fee_for_id": getattr(r, "fee_for_id", None),
        "fee_for_code": fee_for_code,
        # 是否计入成本 / 待摊 / 与本次运费重复被跳过
        "fee_in_cost": bool(getattr(r, "fee_in_cost", False)),
        "fee_pending": bool(
            float(r.quantity_base or 0.0) <= 0
            and not getattr(r, "fee_for_id", None)
            and getattr(r, "fee_in_cost", False)
        ),
        "fee_skipped": bool(
            float(r.quantity_base or 0.0) <= 0
            and getattr(r, "fee_for_id", None)
            and not getattr(r, "fee_in_cost", False)
        ),
        "landed_amount": round((r.total_amount or 0.0) + freight + handling + fee, 2),
        "supplier": r.supplier,
        "operator": r.operator,
        "date": r.date,
        "remark": r.remark,
        "pay_status": status,
        # 供应商补偿：供应商退的钱/赔偿（镜像记「其他收支 → 供应商补偿」负数行，冲减期间费用）
        "compensation": round(getattr(r, "compensation", 0.0) or 0.0, 2),
        # 应付合计 / 已付 / 未付（部分付款看未付余额，待付款账单与报表也用这一组数）
        "due_amount": due,
        "paid_amount": paid_amount,
        "unpaid_amount": round(max(due - paid_amount, 0.0), 2),
        "paid_at": getattr(r, "paid_at", "") or "",
        # 采购退货（退给供应商）：退货单数量/金额是负数；原单带「已退多少、还能退多少」
        "is_return": is_return,
        "return_of_id": getattr(r, "return_of_id", None),
        "return_of_code": return_code if is_return else "",
        "returned_qty": round(returned, 6),
        "can_return": can_return,
    }


def _returned_map(db: Session) -> dict[int, float]:
    """原入库单 id → 已退数量（退货单 quantity 记负数，取绝对值和）。"""
    rows = db.execute(
        select(Inbound.return_of_id, func.coalesce(func.sum(Inbound.quantity), 0.0))
        .where(Inbound.is_return.is_(True), Inbound.return_of_id.isnot(None))
        .group_by(Inbound.return_of_id)
    ).all()
    return {int(oid): abs(round(float(q or 0.0), 6)) for oid, q in rows if oid}


@router.get("")
def list_inbounds(date_from: str = "", date_to: str = "", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # _to_dict 访问 r.product，selectinload 预载避免每行一条懒加载查询
    q = select(Inbound).options(selectinload(Inbound.product)).order_by(Inbound.id.desc())
    if date_from:
        q = q.where(Inbound.date >= date_from)
    if date_to:
        q = q.where(Inbound.date <= date_to)
    ret = _returned_map(db)
    rows = list(db.execute(q).scalars())
    code_of = {r.id: r.code for r in rows}
    # 数量 0 运费单可能挂在日期区间之外的入库单上：单独按 id 补目标单号，列表才能显示「并入 RK…」
    fee_target_ids = {r.fee_for_id for r in rows if getattr(r, "fee_for_id", None)}
    fee_code_of = dict(code_of)
    if fee_target_ids:
        fee_code_of.update(dict(db.execute(
            select(Inbound.id, Inbound.code).where(Inbound.id.in_(fee_target_ids))
        ).all()))
    return [
        _to_dict(
            r, ret.get(r.id, 0.0),
            code_of.get(getattr(r, "return_of_id", 0) or 0, ""),
            fee_code_of.get(getattr(r, "fee_for_id", None) or 0, ""),
        )
        for r in rows
    ]


@router.get("/fee-targets")
def list_fee_targets(product_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """数量 0 运费单可并入的入库批次：同商品、有数量、非退货，按日期倒序取最近 50 张。"""
    rows = db.execute(
        select(Inbound)
        .where(
            Inbound.product_id == product_id,
            Inbound.quantity_base > 0,
            Inbound.is_return.is_(False),
        )
        .order_by(Inbound.date.desc(), Inbound.id.desc())
        .limit(50)
    ).scalars()
    return [
        {
            "id": r.id, "code": r.code, "date": r.date,
            "quantity": r.quantity, "unit": r.unit,
            "unit_price": r.unit_price,
            "freight": round(float(r.freight or 0.0), 2),
            "handling": round(float(r.handling or 0.0), 2),
            "fee": round(float(r.fee or 0.0), 2),
        }
        for r in rows
    ]


@router.get("/pending-fees")
def list_pending_fees(product_id: int, date: str = "", own_fee: float = 0,
                      db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """新建有数量入库单前查询：同商品有多少待摊运费、合计多少、是否与本次费用金额相同。

    金额相同 → 前端弹窗让用户选「跳过待摊那笔」或「两笔都算」；
    金额不同 → 后端创建时会自动两笔相加，这里只用于提示。
    """
    rows = pending_fee_inbounds(db, product_id, (date or "").strip())
    total = round(sum(inbound_fee_total(r) for r in rows), 2)
    own = round(abs(float(own_fee or 0.0)), 2)
    return {
        "count": len(rows),
        "total": total,
        "own_fee": own,
        "same": bool(total > 0 and own > 0 and abs(total - own) <= 0.005),
        "codes": [r.code for r in rows[:5]],
    }


def _inbound_sync_dict(r: Inbound) -> dict:
    d = _to_dict(r)
    d["product_category"] = (r.product.category if r.product else "") or ""
    return d


@router.post("/batch")
def create_inbounds_batch(data: InboundBatchIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """一次录入多个商品：每行生成一张入库单（共用供应商 / 日期 / 付款状态 / 备注）。

    单行失败不影响其它行（各自用 savepoint 包住），失败的连同行号一起返回，前端好提示。
    """
    created, failed, ids = 0, [], []
    pending_fees: list[dict] = []
    sync_payloads: list[dict] = []
    for i, it in enumerate(data.items or []):
        no = i + 1
        p = db.get(Product, it.product_id)
        if p and p.product_type == "order":
            failed.append({"row": no, "reason": f"「{p.name}」是订单商品（小类），请入库其关联的库存商品（大类）"})
            continue
        try:
            with db.begin_nested():   # 单行失败只回滚这一行
                rec = create_inbound(db, {**it.model_dump(exclude={"sync_to_ledger"}), "operator": user.name}, operator=user.name)
                db.flush()
                ids.append(rec.id)
                info = getattr(rec, "_pending_fee_info", None)
                if info:
                    pending_fees.append({"id": rec.id, "code": rec.code, **info})
                if it.sync_to_ledger:
                    sync_payloads.append(_inbound_sync_dict(rec))
            created += 1
        except ValueError as e:
            failed.append({"row": no, "reason": str(e)})
    db.commit()
    ledger_synced = 0
    if sync_payloads:
        from ..ledger_sync import sync_inbound_to_ledger

        wh_key = get_current_key()
        for sp in sync_payloads:
            if sync_inbound_to_ledger(wh_key, sp, operator=user.name):
                ledger_synced += 1
    return {"ok": True, "created": created, "failed": failed, "failed_count": len(failed),
            "ids": ids, "pending_fees": pending_fees, "ledger_synced": ledger_synced}


@router.post("")
def create_inbound_api(data: InboundIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(Product, data.product_id)
    if p and p.product_type == "order":
        raise HTTPException(400, f"「{p.name}」是订单商品（小类），请入库其关联的库存商品（大类）")
    try:
        rec = create_inbound(
            db,
            # 操作员固定为当前登录账号：忽略前端传入的 operator，避免被改成别人
            {**data.model_dump(exclude={"sync_to_ledger"}), "operator": user.name},
            operator=user.name,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    db.refresh(rec)
    ledger_synced = False
    if data.sync_to_ledger:
        from ..ledger_sync import sync_inbound_to_ledger

        ledger_synced = bool(sync_inbound_to_ledger(get_current_key(), _inbound_sync_dict(rec), operator=user.name))
    fee_code = ""
    if rec.fee_for_id:
        target = db.get(Inbound, rec.fee_for_id)
        fee_code = target.code if target else ""
    out = _to_dict(rec, fee_for_code=fee_code)
    out["ledger_synced"] = ledger_synced
    info = getattr(rec, "_pending_fee_info", None)
    if info:
        out["pending_fee"] = info
    return out


class CrossPurchaseReturnIn(BaseModel):
    """跨批次采购退货（退次货给供应商，不受单张入库单数量限制）。"""

    product_id: int
    unit: str
    quantity: float
    unit_price: float = 0.0
    date: str
    supplier: str = ""
    remark: str = ""
    cost_mode: str = "auto"           # auto=FIFO | custom=手填原购入价 | batches=勾选批次加权原进价
    cost_unit_price: float | None = None
    sync_to_ledger: bool = True       # 默认将供应商退款同步记入中央管理账（残次/退货退款）


@router.get("/batches")
def list_product_batches(
    product_id: int,
    limit: int = 40,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """查询某商品近期入库批次（供「货款回收/转卖」与「跨批采购退货」挑选批次、核算真实进价）。"""
    p = db.get(Product, product_id)
    if not p:
        raise HTTPException(404, "商品不存在")
    du = p.default_unit or p.base_unit or ""
    du_factor = float((p.conversions or {}).get(du) or 1.0) or 1.0
    ret_map = _returned_map(db)
    rows = db.execute(
        select(Inbound)
        .where(
            Inbound.product_id == product_id,
            Inbound.is_return.is_(False),
            Inbound.quantity_base > 0,
        )
        .order_by(Inbound.date.desc(), Inbound.id.desc())
        .limit(max(1, min(int(limit or 40), 100)))
    ).scalars().all()

    batches = []
    for r in rows:
        qty = float(r.quantity or 0.0)
        if qty <= 0:
            continue
        returned = float(ret_map.get(r.id, 0.0))
        remain = max(0.0, round(qty - returned, 4))
        landed_total = (
            float(r.total_amount or 0.0)
            + float(r.freight or 0.0)
            + float(r.handling or 0.0)
            + float(r.fee or 0.0)
            - float(r.compensation or 0.0)
        )
        # 换算到商品默认单位下的单价，方便跨单位批次统一加权
        f_row = inbound_unit_factor(p, r) or 1.0
        qty_du = round((float(r.quantity_base or 0.0)) / du_factor, 4)
        remain_du = round(remain * f_row / du_factor, 4)
        landed_per_row_unit = round(landed_total / qty, 4)
        landed_per_du = round(landed_total / qty_du, 4) if qty_du > 0 else landed_per_row_unit
        batches.append({
            "id": r.id,
            "code": r.code,
            "date": r.date,
            "supplier": r.supplier or "",
            "unit": r.unit,
            "quantity": round(qty, 4),
            "returned": round(returned, 4),
            "remain": remain,
            "remain_du": remain_du,
            "unit_price": round(float(r.unit_price or 0.0), 4),
            "landed_unit_price": landed_per_row_unit,
            "landed_per_du": landed_per_du,
            "total_amount": round(landed_total, 2),
        })

    stock_du = round(float(p.stock or 0.0) / du_factor, 4)
    avg_cost_du = round(float(p.avg_cost or 0.0) * du_factor, 4)
    return {
        "product_id": p.id,
        "product_name": p.name,
        "base_unit": p.base_unit,
        "default_unit": du,
        "conversions": p.conversions or {},
        "stock_du": stock_du,
        "avg_cost_du": avg_cost_du,
        "batches": batches,
    }


@router.post("/purchase-return")
def create_cross_purchase_return_api(
    data: CrossPurchaseReturnIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """跨批次采购退货（退次货给供应商，可跨多张入库单退 100kg 并指定真实购入成本）。"""
    date = (data.date or "").strip()
    if not DATE_RE.match(date):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    use_cost = (
        (data.cost_mode or "auto") in ("custom", "batches")
        and data.cost_unit_price is not None
        and float(data.cost_unit_price) >= 0
    )
    try:
        rec, cost_amt = create_cross_purchase_return(
            db,
            product_id=data.product_id,
            unit=data.unit,
            quantity=data.quantity,
            unit_price=data.unit_price,
            date=date,
            operator=user.name,
            supplier=data.supplier,
            remark=data.remark,
            cost_unit_price=float(data.cost_unit_price) if use_cost else None,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    db.refresh(rec)
    refund = round(abs(float(rec.total_amount or 0.0)), 2)
    ledger_synced = False
    if data.sync_to_ledger and refund > 0:
        from ..ledger_sync import sync_purchase_return_to_ledger

        prod = db.get(Product, rec.product_id) if rec.product_id else None
        ledger_synced = bool(
            sync_purchase_return_to_ledger(
                get_current_key(),
                inbound_id=rec.id,
                code=rec.code,
                refund_amount=refund,
                date=rec.date,
                product_name=prod.name if prod else "",
                supplier=rec.supplier or "",
                remark=rec.remark or "",
                operator=user.name,
            )
        )
    return {
        "ok": True,
        "order": _to_dict(rec),
        "refund_amount": refund,
        "cost_amount": cost_amt,
        "loss_amount": round(cost_amt - refund, 2),
        "ledger_synced": ledger_synced,
    }


@router.get("/{rid}/returnable")
def inbound_returnable(rid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """采购退货弹窗的数据源：原单信息 + 已退数量 + 还能退多少 + 已生成的退货单。"""
    rec = db.get(Inbound, rid)
    if not rec:
        raise HTTPException(404, "入库单不存在")
    if getattr(rec, "is_return", False):
        raise HTTPException(400, "退货单不能再退货")
    product = db.get(Product, rec.product_id)
    returns = [
        {"id": x.id, "code": x.code, "date": x.date, "quantity": abs(float(x.quantity or 0.0)),
         "total_amount": float(x.total_amount or 0.0), "remark": x.remark or ""}
        for x in db.execute(
            select(Inbound).where(Inbound.is_return.is_(True), Inbound.return_of_id == rid)
            .order_by(Inbound.id)
        ).scalars()
    ]
    returned = returned_qty_of_inbound(db, rid)
    return {
        "id": rec.id,
        "code": rec.code,
        "date": rec.date,
        "product_id": rec.product_id,
        "product_name": product.name if product else "",
        "unit": rec.unit,
        "quantity": float(rec.quantity or 0.0),
        "unit_price": float(rec.unit_price or 0.0),
        "supplier": rec.supplier or "",
        "pay_status": rec.pay_status or "paid",
        "stock": float(product.stock or 0.0) if product else 0.0,
        "base_unit": product.base_unit if product else "",
        "returned": returned,
        "remaining": round(float(rec.quantity or 0.0) - returned, 6),
        "returns": returns,
    }


class InboundReturnIn(BaseModel):
    quantity: float
    unit_price: float | None = None   # 不填 = 按原进价退
    date: str = ""
    remark: str = ""
    sync_to_ledger: bool | None = None  # None=原单已付/部分付款时自动同步，未付款时不重复记退款；显式 True/False 按用户勾选执行


@router.post("/{rid}/return")
def create_inbound_return(rid: int, data: InboundReturnIn, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    """把（部分）货退给供应商：生成一张负数入库单，库存按 FIFO 出库。"""
    rec = db.get(Inbound, rid)
    if not rec:
        raise HTTPException(404, "入库单不存在")
    date = (data.date or "").strip() or _today()
    if not DATE_RE.match(date):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    orig_pay_status = str(rec.pay_status or "paid").strip()
    price = data.unit_price if data.unit_price is not None else float(rec.unit_price or 0.0)
    try:
        ret = create_purchase_return(db, rid, data.quantity, price, date,
                                     operator=user.name, remark=(data.remark or "").strip())
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    db.refresh(ret)
    prod = db.get(Product, ret.product_id) if ret.product_id else None
    prod_name = prod.name if prod else ""
    refund = round(abs(float(ret.total_amount or 0.0)), 2)
    should_sync = (orig_pay_status != "unpaid") if data.sync_to_ledger is None else bool(data.sync_to_ledger)
    ledger_synced = False
    if should_sync and refund > 0:
        from ..ledger_sync import sync_purchase_return_to_ledger

        ledger_synced = bool(
            sync_purchase_return_to_ledger(
                get_current_key(),
                inbound_id=ret.id,
                code=ret.code,
                refund_amount=refund,
                date=ret.date,
                product_name=prod_name,
                supplier=ret.supplier or "",
                remark=ret.remark or "",
                operator=user.name,
            )
        )
    return {
        "id": ret.id, "code": ret.code, "date": ret.date,
        "product_name": prod_name,
        "quantity": ret.quantity, "unit": ret.unit,
        "unit_price": ret.unit_price, "total_amount": ret.total_amount,
        "return_of_id": ret.return_of_id,
        "ledger_synced": ledger_synced,
    }


def _today() -> str:
    from datetime import date as _d
    return _d.today().isoformat()


@router.get("/{rid}/impact")
def inbound_edit_impact_api(rid: int, quantity: float | None = None, unit_price: float | None = None,
                            date: str = "", freight: float | None = None,
                            handling: float | None = None, fee: float | None = None,
                            fee_for_id: int | None = None,
                            db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """修改前核算影响范围：这批货有没有被出库用掉、会连带重算哪些出库单（不落库）。"""
    rec = db.get(Inbound, rid)
    if not rec:
        raise HTTPException(404, "入库单不存在")
    if date and not DATE_RE.match(date):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    try:
        return inbound_edit_impact(db, rec, quantity, unit_price, date or None,
                                   freight, handling, fee, fee_for_id=fee_for_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.put("/{rid}")
def update_inbound(rid: int, data: InboundUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """手动修改入库单：可改 供应商 / 日期 / 付款状态 / 运费 / 装卸费 / 数量 / 单价；操作员记为本次修改人。

    数量/单价改动：先按 FIFO 模拟核算影响范围（随响应返回 impact 供前端提示），
    保存时同步库存流水（数量与到岸金额）、采购支出金额，并重算该品库存/均价与受影响的出库成本。
    运费/装卸费改动要连带三件事（口径见 services.create_inbound）：
    ① 批次到岸成本 = 货款 + 运费 + 装卸 → 同步库存流水金额，并重算该品均价/库存货值/毛利；
    ② 「其他收支」镜像行金额跟着改（日期、付款状态随入库单）；
    ③ 报表「本期进货 / 支出明细 / 逐日支出」按到岸成本取值，自然跟着变。
    """
    rec = db.get(Inbound, rid)
    if not rec:
        raise HTTPException(404, "入库单不存在")
    if getattr(rec, "is_return", False):
        raise HTTPException(400, "退货单不能修改；如需调整请删除后重新退货")
    date = (data.date or "").strip()
    if not DATE_RE.match(date):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    qty_changed = data.quantity is not None or data.unit_price is not None
    was_fee_only = float(rec.quantity_base or 0.0) <= 0
    old_fee_for_id = getattr(rec, "fee_for_id", None)
    old_fee = round(float(rec.freight or 0.0) + float(rec.handling or 0.0) + float(getattr(rec, "fee", 0.0) or 0.0), 2)

    # 先把新数量 / 单价 / 费用 / 归属批次算清楚并校验（校验失败不落库、不改内存对象）
    new_qty = round(float(rec.quantity if data.quantity is None else data.quantity), 6)
    new_price = round(float(rec.unit_price if data.unit_price is None else data.unit_price), 6)
    if new_qty < 0:
        raise HTTPException(400, "数量不能为负数")
    if new_price < 0:
        raise HTTPException(400, "单价不能为负数")
    if new_qty <= 0 and not was_fee_only:
        raise HTTPException(400, "已有库存的入库单数量必须大于 0；要撤销这笔入库请直接删除该单")
    freight = round(float(data.freight), 2) if data.freight is not None else round(float(rec.freight or 0.0), 2)
    handling = round(float(data.handling), 2) if data.handling is not None else round(float(rec.handling or 0.0), 2)
    fee = round(float(data.fee), 2) if data.fee is not None else round(float(getattr(rec, "fee", 0.0) or 0.0), 2)
    if freight < 0 or handling < 0 or fee < 0:
        raise HTTPException(400, "运费 / 装卸费 / 手续费不能为负数")
    new_fee = round(freight + handling + fee, 2)
    if new_qty <= 0 and new_fee <= 0:
        raise HTTPException(400, "数量为 0 时请至少填运费/装卸费/手续费")

    # 数量 0 的运费单：可不选批次（待摊，等下次同商品入库自动并入）；选了就并入该批次。
    # 改成有数量后不再挂靠。
    new_fee_for_id = old_fee_for_id if was_fee_only else None
    fee_link_provided = "fee_for_id" in data.model_fields_set
    if fee_link_provided:
        new_fee_for_id = None if data.fee_for_id in (None, 0, "", "0") else int(data.fee_for_id)
    if new_qty <= 0 and new_fee_for_id:
        try:
            new_fee_for_id = validate_fee_target(db, rec.product_id, new_fee_for_id).id
        except ValueError as e:
            raise HTTPException(400, str(e))
    if new_qty > 0:
        new_fee_for_id = None
    # 计入成本：选了/换了批次或改了费用=计入；没动过则保留原状态（已跳过的仍是跳过）
    old_fee_in_cost = bool(getattr(rec, "fee_in_cost", False))
    target_changed = (new_fee_for_id != old_fee_for_id)
    fee_changed = abs(new_fee - old_fee) > 0.005
    if new_qty > 0:
        new_fee_in_cost = False
    elif new_fee_for_id:
        new_fee_in_cost = True if (target_changed or fee_changed) else old_fee_in_cost
    elif fee_link_provided and old_fee_for_id:
        # 从「已挂批次/已跳过」改成不指定 → 回到待摊
        new_fee_in_cost = True
    else:
        # 不指定批次 → 待摊（历史仅开支的单子改一次也转为待摊，等下次入库并入）
        new_fee_in_cost = True

    impact = None
    if qty_changed:
        try:
            impact = inbound_edit_impact(
                db, rec, data.quantity, data.unit_price, date,
                data.freight, data.handling, data.fee,
                fee_for_id=(new_fee_for_id if new_fee_for_id else (0 if was_fee_only else None)),
            )
        except ValueError as e:
            raise HTTPException(400, str(e))
    rec.supplier = (data.supplier or "").strip()
    rec.date = date
    rec.operator = user.name   # 记录为后来的修改人（忽略前端传值）

    # 数量 / 单价（可选）：都按单据单位；单价 < 0 直接拒绝。
    fin_exists = False
    if qty_changed:
        if not getattr(rec, "is_return", False):
            already = returned_qty_of_inbound(db, rid)
            if already > 0 and new_qty < already - 1e-6:
                raise HTTPException(400, f"这张入库单已退货 {already:g}{rec.unit or ''}，数量不能改得比它小")
            if already > 0 and abs(new_price - float(rec.unit_price or 0.0)) > 1e-9:
                raise HTTPException(400, "已退货的入库单不能再改单价（退货金额按原单单价/退货单价单独记录）")
        factor = inbound_unit_factor(rec.product, rec)   # 必须在改 quantity 之前取（老单据靠原值折算）
        rec.quantity = new_qty
        rec.quantity_base = new_qty * factor
        rec.unit_price = new_price
        rec.total_amount = round(new_qty * new_price, 2)
        # 采购支出流水按新的货款金额（金额调整、运费等镜像行各自独立，不在这里动）；
        # 数量为 0 的运费单没有采购支出流水，等数量改成 >0 时再补建
        fin_rows = list(db.execute(
            select(FinanceRecord).where(FinanceRecord.ref_type == "inbound", FinanceRecord.ref_id == rid)
        ).scalars())
        fin_exists = bool(fin_rows)
        for f in fin_rows:
            f.amount = rec.total_amount

    rec.freight, rec.handling, rec.fee = freight, handling, fee
    rec.fee_for_id = new_fee_for_id
    rec.fee_in_cost = new_fee_in_cost

    # 供应商补偿：不传 = 保持原值；传了就按新值记（≥0）
    if data.compensation is not None:
        comp = round(float(data.compensation), 2)
        if comp < 0:
            raise HTTPException(400, "供应商补偿不能为负数")
        rec.compensation = comp

    # 付款状态（含部分付款）：已付金额按新的应付合计收口
    due = pay_due(rec.total_amount, getattr(rec, "adjust_amount", 0.0), freight, handling, fee)
    cur_status = getattr(rec, "pay_status", "paid") or "paid"
    new_status = (data.pay_status or "").strip() or "paid"
    paid_in = round(float(getattr(rec, "paid_amount", 0.0) or 0.0), 2)
    if data.paid_amount is not None:
        paid_in = data.paid_amount
    elif cur_status == "partial" and new_status == "paid":
        # 老客户端（手机 App / 桌面端只有 已付/待付 两档）没传已付金额、又给的是「已付款」：
        # 保持原来那笔部分付款，免得只改供应商/日期就把整单标成已付款
        # （真要结清请到「待付款账单」点「已支付」）
        new_status = "partial"
    else:
        paid_in = due if new_status == "paid" else 0.0
    pay = inbound_pay_fields({"pay_status": new_status, "paid_amount": paid_in}, due, date)
    rec.pay_status, rec.paid_at, rec.paid_amount = pay["pay_status"], pay["paid_at"], pay["paid_amount"]
    pay_link = {k: pay[k] for k in ("pay_status", "paid_at")}

    # 数量 0 的运费单后来补上了数量 → 补建对应的采购支出流水（与 create_inbound 口径一致）
    if qty_changed and rec.total_amount > 0 and not fin_exists:
        db.add(FinanceRecord(
            type="expense", category="采购支出", product_id=rec.product_id,
            amount=rec.total_amount, date=date, operator=user.name,
            remark=f"采购入库 {rec.code}", ref_type="inbound", ref_id=rid,
            **pay_link,
        ))

    sync_doc_edit(db, "inbound", rid, date, user.name, pay_link)   # 日期/操作员/收付款状态（含运费镜像行）
    # 库存流水金额重算：本单（有数量时）/ 原归属批次（费用挪走后扣回）/ 新归属批次（费用并入）
    link_changed = (new_fee_for_id != old_fee_for_id) or (new_fee_in_cost != old_fee_in_cost)
    if qty_changed or new_fee != old_fee or link_changed:
        db.flush()
        sync_ids = set()
        if float(rec.quantity_base or 0.0) > 0:
            sync_ids.add(rec.id)
        if old_fee_for_id and old_fee_for_id != rec.id:
            sync_ids.add(old_fee_for_id)
        if float(rec.quantity_base or 0.0) <= 0 and rec.fee_for_id:
            sync_ids.add(rec.fee_for_id)
        for tid in sync_ids:
            target = db.get(Inbound, tid)
            if target and float(target.quantity_base or 0.0) > 0:
                sync_inbound_batch_movement(db, target)
    # 每项 >0 生成一行镜像、清零则删除（日期=入库单日期），幂等
    sync_inbound_fee_expenses(db, rec, rec.product.name if rec.product else "", pay_link)
    sync_compensation_expense(db, rec)   # 供应商补偿：负数其他收支（冲减期间费用），清零则删
    db.commit()
    db.refresh(rec)
    from ..ledger_sync import sync_inbound_to_ledger

    sync_inbound_to_ledger(get_current_key(), _inbound_sync_dict(rec), operator=user.name, only_if_exists=True)
    fee_code = ""
    if rec.fee_for_id:
        target = db.get(Inbound, rec.fee_for_id)
        fee_code = target.code if target else ""
    result = _to_dict(rec, fee_for_code=fee_code)
    if impact is not None:
        result["impact"] = impact   # 保存前的影响评估结果，前端用来提示「重算了哪些单」
    return result


@router.delete("/{rid}")
def delete_inbound(rid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rec = db.get(Inbound, rid)
    if not rec:
        raise HTTPException(404, "入库单不存在")
    # 原单还有退货单时先拦住：否则库存会少扣一次、退货单也会变成孤儿
    has_ret = db.scalar(
        select(func.count()).select_from(Inbound).where(
            Inbound.is_return.is_(True), Inbound.return_of_id == rid
        )
    ) or 0
    if has_ret:
        raise HTTPException(400, "这张入库单已有退货单，请先删除退货单再删原单")
    # 这张单是某笔「数量 0 运费」的归属批次时先拦住：直接删会让那笔费用从成本里消失
    linked_count = db.scalar(
        select(func.count()).select_from(Inbound).where(Inbound.fee_for_id == rid)
    ) or 0
    if linked_count:
        raise HTTPException(400, f"这张入库单已被 {linked_count} 笔运费单并入成本，请先删除或改挂这些运费单")
    pid = rec.product_id
    had_movement = float(rec.quantity_base or 0.0) > 0
    old_fee_for_id = getattr(rec, "fee_for_id", None)
    for m in db.execute(select(StockMovement).where(StockMovement.ref_type == "inbound", StockMovement.ref_id == rid)).scalars():
        db.delete(m)
    for f in db.execute(select(FinanceRecord).where(FinanceRecord.ref_type == "inbound", FinanceRecord.ref_id == rid)).scalars():
        db.delete(f)
    # 金额调整 / 运费装卸镜像行（含零数量运费单）/ 供应商补偿带出的其他收支一并删除，
    # 避免删单后报表或「其他收支」还挂着这些记录
    for e in db.execute(
        select(OtherExpense).where(
            OtherExpense.ref_type.in_([
                "inbound", "inbound_fee", "inbound_fee_pending", "inbound_fee_exp", "inbound_comp",
            ]),
            OtherExpense.ref_id == rid,
        )
    ).scalars():
        db.delete(e)
    db.delete(rec)
    db.flush()
    # 删的是「数量 0 运费单」→ 把它从归属批次的到岸成本里扣回来并重算
    if old_fee_for_id and old_fee_for_id != rid:
        target = db.get(Inbound, old_fee_for_id)
        if target:
            sync_inbound_batch_movement(db, target)
    elif had_movement:
        recompute_product(db, pid)
    db.commit()
    from ..ledger_sync import delete_synced_ledger_entries

    wh_key = get_current_key()
    delete_synced_ledger_entries([f"inbound:{wh_key}:{rid}", f"inbound_return:{wh_key}:{rid}"])
    return {"ok": True}


@router.post("/batch-delete")
def batch_delete_inbounds(data: BatchIds, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    blocked = [
        code for (code,) in db.execute(
            select(Inbound.code).where(
                Inbound.return_of_id.in_([int(i) for i in data.ids]),
                Inbound.is_return.is_(True),
            )
        ).all()
    ]
    if blocked:
        raise HTTPException(400, "以下入库单已有退货单，请先删除退货单：" + "、".join(blocked[:5]))
    try:
        deleted, missing, _affected = purge_inbounds(db, data.ids)
    except ValueError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    db.commit()
    from ..ledger_sync import delete_synced_ledger_entries

    wh_key = get_current_key()
    delete_synced_ledger_entries(
        [f"inbound:{wh_key}:{int(i)}" for i in data.ids]
        + [f"inbound_return:{wh_key}:{int(i)}" for i in data.ids]
    )
    return {"ok": True, "deleted": deleted, "missing": missing}
