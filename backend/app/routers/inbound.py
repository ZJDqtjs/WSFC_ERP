import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..auth import get_current_user
from ..database import get_db
from ..models import FinanceRecord, Inbound, OtherExpense, Product, StockMovement, User
from ..services import (
    create_inbound,
    create_purchase_return,
    inbound_edit_impact,
    inbound_pay_fields,
    inbound_unit_factor,
    pay_due,
    purge_inbounds,
    recompute_product,
    returned_qty_of_inbound,
    sync_compensation_expense,
    sync_doc_edit,
    sync_inbound_fee_expenses,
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
    # 并自动在「其他收支」生成镜像行供查询（ref_type="inbound_fee"，报表期间费用不重复扣）。
    # 数量为 0 时不进库存/批次成本，这几项按期间费用计（镜像行 ref_type="inbound_fee_exp"）。
    freight: float = 0.0
    handling: float = 0.0
    fee: float = 0.0
    # 供应商补偿（选填，≥0）：供应商退的钱/赔偿，自动记「其他收支 → 供应商补偿」负数行冲减期间费用
    compensation: float = 0.0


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
    # 并同步「其他收支」镜像行（日期随入库单日期）。
    freight: float | None = None
    handling: float | None = None
    fee: float | None = None
    # 供应商补偿（选填，≥0）：None = 不修改；填了/清零会同步「其他收支 → 供应商补偿」镜像行
    compensation: float | None = None
    # 数量（按单据单位）/ 单价（元/单位）：None = 不修改；填了会改库存流水与采购支出，并按 FIFO 重算
    quantity: float | None = None
    unit_price: float | None = None


class InboundBatchIn(BaseModel):
    """一次录入多个商品：每行一张入库单（前端把共用的供应商/日期/付款状态/备注填进每一行）。"""

    items: list[InboundIn] = []


def _to_dict(r: Inbound, returned: float = 0.0, return_code: str = "") -> dict:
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
    return [_to_dict(r, ret.get(r.id, 0.0), code_of.get(getattr(r, "return_of_id", 0) or 0, "")) for r in rows]


@router.post("/batch")
def create_inbounds_batch(data: InboundBatchIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """一次录入多个商品：每行生成一张入库单（共用供应商 / 日期 / 付款状态 / 备注）。

    单行失败不影响其它行（各自用 savepoint 包住），失败的连同行号一起返回，前端好提示。
    """
    created, failed, ids = 0, [], []
    for i, it in enumerate(data.items or []):
        no = i + 1
        p = db.get(Product, it.product_id)
        if p and p.product_type == "order":
            failed.append({"row": no, "reason": f"「{p.name}」是订单商品（小类），请入库其关联的库存商品（大类）"})
            continue
        try:
            with db.begin_nested():   # 单行失败只回滚这一行
                rec = create_inbound(db, {**it.model_dump(), "operator": user.name}, operator=user.name)
                db.flush()
                ids.append(rec.id)
            created += 1
        except ValueError as e:
            failed.append({"row": no, "reason": str(e)})
    db.commit()
    return {"ok": True, "created": created, "failed": failed, "failed_count": len(failed), "ids": ids}


@router.post("")
def create_inbound_api(data: InboundIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(Product, data.product_id)
    if p and p.product_type == "order":
        raise HTTPException(400, f"「{p.name}」是订单商品（小类），请入库其关联的库存商品（大类）")
    try:
        rec = create_inbound(
            db,
            # 操作员固定为当前登录账号：忽略前端传入的 operator，避免被改成别人
            {**data.model_dump(), "operator": user.name},
            operator=user.name,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    db.refresh(rec)
    return _to_dict(rec)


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
    price = data.unit_price if data.unit_price is not None else float(rec.unit_price or 0.0)
    try:
        ret = create_purchase_return(db, rid, data.quantity, price, date,
                                     operator=user.name, remark=(data.remark or "").strip())
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    db.refresh(ret)
    return {
        "id": ret.id, "code": ret.code, "date": ret.date,
        "product_name": (db.get(Product, ret.product_id).name if ret.product_id else ""),
        "quantity": ret.quantity, "unit": ret.unit,
        "unit_price": ret.unit_price, "total_amount": ret.total_amount,
        "return_of_id": ret.return_of_id,
    }


def _today() -> str:
    from datetime import date as _d
    return _d.today().isoformat()


@router.get("/{rid}/impact")
def inbound_edit_impact_api(rid: int, quantity: float | None = None, unit_price: float | None = None,
                            date: str = "", freight: float | None = None,
                            handling: float | None = None, fee: float | None = None,
                            db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """修改前核算影响范围：这批货有没有被出库用掉、会连带重算哪些出库单（不落库）。"""
    rec = db.get(Inbound, rid)
    if not rec:
        raise HTTPException(404, "入库单不存在")
    if date and not DATE_RE.match(date):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    try:
        return inbound_edit_impact(db, rec, quantity, unit_price, date or None, freight, handling, fee)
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
    impact = None
    if qty_changed:
        try:
            impact = inbound_edit_impact(db, rec, data.quantity, data.unit_price, date,
                                         data.freight, data.handling, data.fee)
        except ValueError as e:
            raise HTTPException(400, str(e))
    rec.supplier = (data.supplier or "").strip()
    rec.date = date
    rec.operator = user.name   # 记录为后来的修改人（忽略前端传值）

    # 数量 / 单价（可选）：都按单据单位；单价 < 0 直接拒绝。
    # 数量可以为 0（货没到、先记运费的开支单）；但已有库存的单据不允许改成 0。
    fin_exists = False
    if qty_changed:
        qty = round(float(rec.quantity if data.quantity is None else data.quantity), 6)
        price = round(float(rec.unit_price if data.unit_price is None else data.unit_price), 6)
        if qty < 0:
            raise HTTPException(400, "数量不能为负数")
        if price < 0:
            raise HTTPException(400, "单价不能为负数")
        if qty <= 0 and float(rec.quantity_base or 0.0) > 0:
            raise HTTPException(400, "已有库存的入库单数量必须大于 0；要撤销这笔入库请直接删除该单")
        if not getattr(rec, "is_return", False):
            already = returned_qty_of_inbound(db, rid)
            if already > 0 and qty < already - 1e-6:
                raise HTTPException(400, f"这张入库单已退货 {already:g}{rec.unit or ''}，数量不能改得比它小")
            if already > 0 and abs(price - float(rec.unit_price or 0.0)) > 1e-9:
                raise HTTPException(400, "已退货的入库单不能再改单价（退货金额按原单单价/退货单价单独记录）")
        factor = inbound_unit_factor(rec.product, rec)   # 必须在改 quantity 之前取（老单据靠原值折算）
        rec.quantity = qty
        rec.quantity_base = qty * factor
        rec.unit_price = price
        rec.total_amount = round(qty * price, 2)
        # 采购支出流水按新的货款金额（金额调整、运费等镜像行各自独立，不在这里动）；
        # 数量为 0 的开支单没有采购支出流水，等数量改成 >0 时再补建
        fin_rows = list(db.execute(
            select(FinanceRecord).where(FinanceRecord.ref_type == "inbound", FinanceRecord.ref_id == rid)
        ).scalars())
        fin_exists = bool(fin_rows)
        for f in fin_rows:
            f.amount = rec.total_amount

    # 运费/装卸费/手续费：不传 = 保持原值；传了就按新值算（选填，≥0）
    old_fee = round(float(rec.freight or 0.0) + float(rec.handling or 0.0) + float(getattr(rec, "fee", 0.0) or 0.0), 2)
    freight = round(float(data.freight), 2) if data.freight is not None else round(float(rec.freight or 0.0), 2)
    handling = round(float(data.handling), 2) if data.handling is not None else round(float(rec.handling or 0.0), 2)
    fee = round(float(data.fee), 2) if data.fee is not None else round(float(getattr(rec, "fee", 0.0) or 0.0), 2)
    if freight < 0 or handling < 0 or fee < 0:
        raise HTTPException(400, "运费 / 装卸费 / 手续费不能为负数")
    rec.freight, rec.handling, rec.fee = freight, handling, fee
    new_fee = round(freight + handling + fee, 2)
    # 零数量入库单必须有费用可记，否则就是一张空单
    if rec.quantity <= 0 and new_fee <= 0:
        raise HTTPException(400, "数量为 0 时请至少填运费/装卸费/手续费")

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

    # 零数量开支单后来补上了数量 → 补建对应的采购支出流水（与 create_inbound 口径一致）
    if qty_changed and rec.total_amount > 0 and not fin_exists:
        db.add(FinanceRecord(
            type="expense", category="采购支出", product_id=rec.product_id,
            amount=rec.total_amount, date=date, operator=user.name,
            remark=f"采购入库 {rec.code}", ref_type="inbound", ref_id=rid,
            **pay_link,
        ))

    sync_doc_edit(db, "inbound", rid, date, user.name, pay_link)   # 日期/操作员/收付款状态（含运费镜像行）
    if new_fee != old_fee or qty_changed:
        landed = round((rec.total_amount or 0.0) + new_fee, 2)
        has_mv = False
        for m in db.execute(
            select(StockMovement).where(StockMovement.ref_type == "inbound", StockMovement.ref_id == rid)
        ).scalars():
            has_mv = True
            m.amount = landed
            if qty_changed:
                m.quantity_base = rec.quantity_base
            m.remark = f"入库 {rec.code}" + (f"（含运费/装卸/手续费 ¥{new_fee}）" if new_fee else "")
        # 零数量开支单后来补上了数量 → 补建库存流水（之前没有）
        if qty_changed and rec.quantity_base > 0 and not has_mv:
            db.add(StockMovement(
                product_id=rec.product_id, move_type="in", quantity_base=rec.quantity_base,
                amount=landed, ref_type="inbound", ref_id=rid, date=date,
                operator=user.name,
                remark=f"入库 {rec.code}" + (f"（含运费/装卸/手续费 ¥{new_fee}）" if new_fee else ""),
            ))
        # 金额/数量变了 → 重算该品 FIFO 批次/均价（后续出库的结转成本按新成本重放）
        recompute_product(db, rec.product_id)
    # 每项 >0 生成一行镜像、清零则删除（日期=入库单日期），幂等
    sync_inbound_fee_expenses(db, rec, rec.product.name if rec.product else "", pay_link)
    sync_compensation_expense(db, rec)   # 供应商补偿：负数其他收支（冲减期间费用），清零则删
    db.commit()
    db.refresh(rec)
    result = _to_dict(rec)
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
    pid = rec.product_id
    for m in db.execute(select(StockMovement).where(StockMovement.ref_type == "inbound", StockMovement.ref_id == rid)).scalars():
        db.delete(m)
    for f in db.execute(select(FinanceRecord).where(FinanceRecord.ref_type == "inbound", FinanceRecord.ref_id == rid)).scalars():
        db.delete(f)
    # 金额调整 / 运费装卸镜像行（含零数量开支单）/ 供应商补偿带出的其他收支一并删除，
    # 避免删单后报表或「其他收支」还挂着这些记录
    for e in db.execute(
        select(OtherExpense).where(
            OtherExpense.ref_type.in_(["inbound", "inbound_fee", "inbound_fee_exp", "inbound_comp"]),
            OtherExpense.ref_id == rid,
        )
    ).scalars():
        db.delete(e)
    db.delete(rec)
    recompute_product(db, pid)
    db.commit()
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
    deleted, missing, _affected = purge_inbounds(db, data.ids)
    db.commit()
    return {"ok": True, "deleted": deleted, "missing": missing}
