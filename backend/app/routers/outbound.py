import re
from datetime import date as _date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..auth import get_current_user
from ..brush import brush_adjust, brush_fee_of
from ..database import get_db
from ..models import DropshipBill, FinanceRecord, OtherExpense, Outbound, OutboundLine, Product, StockMovement, User
from ..services import (
    _deduction_plan,
    build_order,
    create_inbound,
    create_outbound,
    create_sales_return,
    normalize_settle_cats,
    pack_settle_cat,
    pay_fields,
    purge_outbounds,
    recompute_product,
    returned_qty_by_line,
    sync_doc_edit,
    sync_settle_income_record,
)

router = APIRouter(prefix="/api/outbounds", tags=["outbound"])

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 列表接口的硬上限：无论带不带日期/批次筛选，一次最多只回最近 OUTBOUND_LIST_CAP 单。
# 出库单已 12.8 万单 / 45 万明细（wh01），30 天就有 5 万+ 单：
#   - 不带筛选整表序列化 ~73MB、22 秒，会把 1.6G 小机器拖进 swap 并让整站 502；
#   - 只给「无筛选」兜底也没用——移动端默认查 30 天，照样 504（2026-12-20 事故）。
# 所以统一按 id 倒序截断，更早的记录请缩小日期区间再查。
OUTBOUND_LIST_CAP = 3000


class SaleLine(BaseModel):
    product_id: int
    unit: str
    quantity: float
    price: float = 0.0
    pack_fee: float | None = None


class PackLine(BaseModel):
    product_id: int
    unit: str
    quantity: float
    # 显式指定这一项的成本（不填=按该商品先进先出成本算）。
    # AI 识别出的「运费」与结算表里的金额可能不等于按重量自动算的值，这里按识别金额记账。
    cogs: float | None = None
    # 订单商品自带的按单人工打包行标记与归属销售商品 ID（手动出库预览→提交原样透传）
    is_labor: bool = False
    sale_product_id: int | None = None


class PreviewIn(BaseModel):
    lines: list[SaleLine]
    auto_express: bool = True   # False = 不自动结算快递费（手动出库时删掉「快递费」行）
    # 手动改过的快递费：自动算出来的金额不对时，按用户手填的金额预览（不填=按整单毛重自动算）
    express_fee: float | None = None
    # 用哪家快递公司的计费规则（快递费规则页配置的 id；不填=默认快递）
    express_carrier: str | None = None
    # 区域阶梯模式（zone）的目的区域（区域名或省份名；不填=该规则第一个区域/普通地区）
    express_zone: str | None = None
    # 手动挑选的关联出库物品（追加在自动带出的结算项后面）：让预览也按 FIFO 算它们的成本
    extra_pack_lines: list[PackLine] = Field(default=[])
    # 客户承担的关联结算类别（material 包材 / labor 人工 / express 快递费）：预览随之返回 settle_income
    settle_cats: list[str] | None = None


class OutboundIn(BaseModel):
    customer: str = ""
    operator: str = ""
    date: str
    remark: str = ""
    lines: list[SaleLine]
    pack_lines: list[PackLine] = Field(default=[])
    pack_fee_total: float | None = None
    # False = 不自动结算快递费（手动出库时用户在预览里删掉了「快递费」行）；
    # 批量导入/聚水潭等不传，保持按整单毛重自动计快递费的原行为
    auto_express: bool = True
    # 手动改过的快递费（自动算的不对时手填）：不填=按整单毛重自动算
    express_fee: float | None = None
    # 用哪家快递公司的计费规则（快递费规则页配置的 id；不填=默认快递）
    express_carrier: str | None = None
    # 区域阶梯模式（zone）的目的区域（区域名或省份名；不填=第一个区域/普通地区）
    express_zone: str | None = None
    pay_status: str = "paid"  # paid 已付款/已回款（默认）/ unpaid 待付款（先进「待付款账单」）
    # 金额调整（给客户抹零/凑整）：正=加收，负=抹零。商品成本不变，差额自动记「金额调整」其他收支
    adjust_amount: float = 0.0
    # 客户承担的关联结算类别（包材/人工/快递费）→ 计入实收金额；不传 = 默认客户不承担（到账只有货款）
    settle_cats: list[str] | None = None


class OutboundUpdate(BaseModel):
    """手动修改出库单：可改 客户 / 日期 / 付款状态 / 实收口径（其余字段须删除重建）。"""

    customer: str = ""
    date: str
    pay_status: str = "paid"
    # 改「实收含哪些关联结算」（包材/人工/快递费）：只影响实收金额与报表收入，不动成本
    settle_cats: list[str] | None = None


class BatchIds(BaseModel):
    ids: list[int]


class QuickRecoveryIn(BaseModel):
    """货款回收：同一商品先按采购价入库，再按销售价出库（一笔搞定收购+卖出）。"""

    date: str
    product_id: int
    unit: str
    in_quantity: float
    in_price: float
    in_freight: float = 0.0      # 入库运费（计入批次到岸成本）
    in_handling: float = 0.0     # 入库装卸费（计入批次到岸成本）
    in_adjust: float = 0.0       # 入库抹零/补整：正=多付，负=少付（不改批次成本，只记差额）
    out_quantity: float
    out_price: float
    out_freight: float = 0.0     # 出库运费（计入出库单固定费用）
    out_handling: float = 0.0    # 出库装卸费
    out_fee: float = 0.0         # 出库手续费
    out_adjust: float = 0.0      # 出库抹零/补整：正=加收，负=抹零
    customer: str = ""
    # 备注（纯文本 + 附件 /uploads/xxx，与其它单据备注同一格式）：同时带到入库单和出库单
    remark: str = ""
    # 现有库存回收/转卖时的成本口径：auto=FIFO | custom=手填购入单价 | batches=勾选批次加权购入单价
    cost_mode: str = "auto"
    cost_unit_price: float | None = None
    sync_to_ledger: bool = True  # 默认将现采货款与出库回收费用同步记入中央管理账


class ReturnLineIn(BaseModel):
    """一行退货：line_id = 原销售行，quantity = 退货数量（按原行的单位，如 公斤）。"""

    line_id: int
    quantity: float


class SalesReturnIn(BaseModel):
    items: list[ReturnLineIn] = Field(default=[])
    date: str = ""
    remark: str = ""
    operator: str = ""


def _to_dict(o: Outbound) -> dict:
    remark = o.remark or ""
    is_multi = "一单多货" in remark
    # 实收金额 = 销售收入 + 抹零/凑整 + 客户代收的关联结算（包材/人工/快递费）
    settle_income = round(float(getattr(o, "settle_income", 0.0) or 0.0), 2)
    # 工单刷单结算的额外扣减（非放单仓订单 adj=0）
    brush_final = round((o.total_amount or 0.0) + (getattr(o, "adjust_amount", 0.0) or 0.0) + settle_income, 2)
    adj = brush_adjust(o)
    multi_rule = o.pack_rule_name or ""
    if not multi_rule and "一单多货·规则：" in remark:
        multi_rule = remark.split("一单多货·规则：", 1)[1].split("）", 1)[0]
    # pack 行所属销售商品名：同单内 sale_product_id → sale 行 product_id
    sale_names = {l.product_id: (l.product.name if l.product else "") for l in o.lines if l.line_type == "sale"}
    return {
        "id": o.id,
        "code": o.code,
        "import_group": o.import_group,
        "pack_rule_id": o.pack_rule_id,
        "pack_rule_name": o.pack_rule_name,
        "customer": o.customer,
        "operator": o.operator,
        "date": o.date,
        "remark": o.remark,
        "is_multi": is_multi,
        "multi_rule": multi_rule,
        "total_amount": o.total_amount,
        "adjust_amount": round(getattr(o, "adjust_amount", 0.0) or 0.0, 2),
        # 客户代收的关联结算（包材/人工/快递费）与其类别：实收金额 = 销售收入 + 调整 + 这笔
        "settle_income": settle_income,
        "settle_cats": (getattr(o, "settle_cats", "") or ""),
        "final_amount": brush_final,
        "total_cogs": o.total_cogs,
        "total_fee": o.total_fee,
        "pay_status": getattr(o, "pay_status", "paid") or "paid",
        "paid_at": getattr(o, "paid_at", "") or "",
        # 毛利/净利按实收口径（total_amount + 抹零/凑整调整），与列表「收入」列自洽；
        # 芳谊放单仓的单子再扣掉「刷单结算」（刷单成本 + 固定费覆盖差，见 app/brush.py）
        "gross_profit": round(brush_final - o.total_cogs - adj, 2),
        "net_profit": round(brush_final - o.total_cogs - o.total_fee - adj, 2),
        # 刷单结算（非放单仓订单三列都是 0）：brush_cost=我刷这单的成本，
        # brush_fee=本单结算用的「快递+包装固定费」（手填；没填取系统值，刷单单系统值为 0），
        # 这两项就是刷单单的全部成本（刷单单不结转商品/包材/快递，见 services.build_order(brush=True)）；
        # settle_amount=这单结算给我多少（收入 − 固定费），brush_profit=结算 − 刷单成本
        "brush_cost": round(float(getattr(o, "brush_cost", 0.0) or 0.0), 2),
        "brush_fee": round(brush_fee_of(o), 2),
        "brush_auto_fee": round(float(getattr(o, "brush_auto_fee", 0.0) or 0.0), 2),
        # 刷单单标记：看它有没有填「刷单成本 / 快递+包装固定费」（不看 auto 值，刷单系统值为 0）
        "is_brush_order": bool(
            float(getattr(o, "brush_cost", 0.0) or 0.0) or float(getattr(o, "brush_fee", 0.0) or 0.0)
        ),
        "brush_adjust": adj,
        "settle_amount": round(brush_final - brush_fee_of(o), 2),
        "brush_profit": round(brush_final - brush_fee_of(o) - float(getattr(o, "brush_cost", 0.0) or 0.0), 2),
        # 是否含代发行（订单商品未关联库存大类：不扣库存，只记代发数量/成本）
        "has_dropship": any(bool(getattr(l, "is_dropship", False)) for l in o.lines),
        # 销售退货（红冲单）：金额/数量/成本都是负数，库存已按原单成本回补
        "is_return": bool(getattr(o, "is_return", False)),
        "is_price_discount": bool(str(getattr(o, "code", "") or "").startswith("YH")),
        "return_of_id": getattr(o, "return_of_id", None),
        "lines": [
            {
                "product_id": l.product_id,
                "product_name": (
                    (l.product.name if (l.product.name or "").endswith("打包") else f"{l.product.name}打包")
                    if (getattr(l, "is_labor", False) and l.product)
                    else (l.product.name if l.product else "")
                ),
                "line_type": l.line_type,
                "sale_product_id": l.sale_product_id,
                "sale_product_name": sale_names.get(l.sale_product_id, ""),
                "spec": l.spec or "",
                "is_dropship": bool(getattr(l, "is_dropship", False)),
                "unit": l.unit,
                "quantity": l.quantity,
                "quantity_base": l.quantity_base,
                "unit_price": l.unit_price,
                "amount": l.amount,
                "cogs": l.cogs,
                "gross_sales": l.gross_sales or 0,
                "pack_fee": l.pack_fee,
                "category": "人工" if getattr(l, "is_labor", False) else (l.product.category if l.product else ""),
                "is_labor": bool(
                    getattr(l, "is_labor", False)
                    or (l.product and (l.product.category == "人工" or (l.product.name or "").strip().endswith("打包")))
                ),
                # 退货行：指向被冲减的原销售行（列表里把「已退」算在原来那一行上）
                "src_line_id": getattr(l, "src_line_id", None),
            }
            for l in o.lines
        ],
    }


@router.post("/quick-recovery")
def quick_recovery(data: QuickRecoveryIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """货款回收：同一商品先入库（采购）再出库（销售），一次提交、同一个事务落账。

    净利 = 出库收入 − 本次入库到岸成本（货款+运费+装卸，按出库数量折算）− 出库费用。
    出库的运费/装卸费/手续费合计计入出库单「固定费用」，净利口径会扣掉。
    """
    if not DATE_RE.match(data.date or ""):
        raise HTTPException(400, "日期格式不对（要 YYYY-MM-DD）")
    if not (data.unit or "").strip():
        raise HTTPException(400, "单位不能为空")
    if data.in_quantity < 0:
        raise HTTPException(400, "入库数量不能为负数（填 0 = 只卖现有库存）")
    if data.out_quantity <= 0:
        raise HTTPException(400, "出库数量要大于 0")
    if data.in_quantity > 0 and data.out_quantity > data.in_quantity + 1e-9:
        raise HTTPException(400, "出库数量不能大于本次入库数量")
    for v in (data.in_price, data.in_freight, data.in_handling,
              data.out_price, data.out_freight, data.out_handling, data.out_fee):
        if v < 0:
            raise HTTPException(400, "金额不能为负数")
    out_fees = round(data.out_freight + data.out_handling + data.out_fee, 2)
    user_remark = (data.remark or "").strip()
    in_remark = "货款回收：采购入库" + (f"｜{user_remark}" if user_remark else "")
    out_remark = "货款回收：销售出库" + (f"｜{user_remark}" if user_remark else "")
    try:
        # 入库数量填 0：本次不采购，只从现有库存出库（成本按库存 FIFO，不生成入库单）
        in_rec = None
        if data.in_quantity > 0:
            in_rec = create_inbound(db, {
                "product_id": data.product_id, "unit": data.unit, "quantity": data.in_quantity,
                "unit_price": data.in_price, "freight": data.in_freight, "handling": data.in_handling,
                "fee": 0.0, "date": data.date, "remark": in_remark, "pay_status": "paid",
                "adjust_amount": data.in_adjust,
            }, operator=user.name)
        use_locked_cost = (
            data.in_quantity <= 0
            and (data.cost_mode or "auto") in ("custom", "batches")
            and data.cost_unit_price is not None
            and float(data.cost_unit_price) >= 0
        )
        locked_cogs = round(data.out_quantity * float(data.cost_unit_price), 2) if use_locked_cost else None
        out_rec, warnings = create_outbound(db, {
            "customer": data.customer, "operator": user.name, "date": data.date,
            "remark": out_remark,
            "lines": [{"product_id": data.product_id, "unit": data.unit,
                       "quantity": data.out_quantity, "price": data.out_price,
                       # 有本次入库才按本批结转；只卖旧库存时可按指定购入价锁价，否则走 FIFO
                       "latest_batch": data.in_quantity > 0,
                       "locked_cogs": locked_cogs}],
            "pack_lines": [], "pack_fee_total": out_fees, "auto_express": False,
            # 出库费用（运费/装卸/手续费）记成一笔「货款回收费用」，别混进人工打包费
            "fee_category": "货款回收费用",
            "pay_status": "paid", "adjust_amount": data.out_adjust, "settle_cats": [],
        }, operator=user.name, allow_self_stock=True)
        db.commit()
    except ValueError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    except Exception:
        db.rollback()
        raise

    ledger_synced = False
    if data.sync_to_ledger:
        from ..database import get_current_key
        from ..ledger_sync import sync_inbound_to_ledger, sync_recovery_fee_to_ledger
        from ..services import pay_due

        wh_key = get_current_key()
        prod = db.get(Product, data.product_id)
        prod_name = prod.name if prod else ""
        prod_cat = prod.category if prod else ""
        if in_rec is not None:
            due_in = pay_due(
                in_rec.total_amount, getattr(in_rec, "adjust_amount", 0.0),
                getattr(in_rec, "freight", 0.0), getattr(in_rec, "handling", 0.0), getattr(in_rec, "fee", 0.0),
            )
            if sync_inbound_to_ledger(
                wh_key,
                {
                    "id": in_rec.id, "code": in_rec.code,
                    "product_name": prod_name, "product_category": prod_cat,
                    "quantity_base": in_rec.quantity_base,
                    "due_amount": due_in, "paid_amount": due_in,
                    "pay_status": "paid", "supplier": in_rec.supplier or "",
                    "operator": user.name, "date": in_rec.date, "remark": in_rec.remark or "",
                    "is_return": False,
                },
                operator=user.name,
                category_override="货款回收采购",
            ):
                ledger_synced = True
        if out_fees > 0:
            if sync_recovery_fee_to_ledger(
                wh_key,
                outbound_id=out_rec.id,
                outbound_code=out_rec.code,
                out_fees=out_fees,
                date=data.date,
                product_name=prod_name,
                remark=user_remark,
                operator=user.name,
            ):
                ledger_synced = True

    revenue = data.out_quantity * data.out_price
    if data.in_quantity > 0:
        landed = (data.in_quantity * data.in_price + data.in_freight + data.in_handling) / data.in_quantity
        # 净利 = 出库收入（含抹零/补整） − 本次入库到岸成本（按出库数量折算） − 出库费用 − 入库调整
        net = round(revenue + data.out_adjust - data.out_quantity * landed - out_fees - data.in_adjust, 2)
    else:
        # 只卖旧库存：净利按出库单实际结转成本（FIFO）算，与记录完全一致
        net = round(revenue + data.out_adjust + (out_rec.settle_income or 0)
                    - (out_rec.total_cogs or 0) - (out_rec.total_fee or 0), 2)
    return {
        "ok": True,
        "inbound_code": in_rec.code if in_rec else "",
        "outbound_code": out_rec.code,
        "net_profit": net,
        "ledger_synced": ledger_synced,
        "warnings": warnings,
    }


class PriceDiscountIn(BaseModel):
    """线下优惠 / 价格折让：不找原单、不动库存与成本，直接按「日期 + 商品」冲减销售收入。"""

    product_id: int
    date: str
    discount_amount: float = Field(..., gt=0)
    qty: float = 0.0
    per_unit_discount: float = 0.0
    customer: str = ""
    remark: str = ""


def _gen_discount_code(db: Session, date: str) -> str:
    prefix = f"YH{date}-"
    existing = db.execute(
        select(Outbound.code).where(Outbound.code.like(f"{prefix}%"))
    ).scalars().all()
    seq = 1
    for c in existing:
        tail = str(c or "").replace(prefix, "", 1)
        if tail.isdigit():
            seq = max(seq, int(tail) + 1)
    return f"{prefix}{seq:03d}"


@router.post("/price-discount")
def create_price_discount(
    data: PriceDiscountIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """登记线下优惠 / 价格折让单（无需定位原出库单号/oid）。

    落库为 is_return=True、数量=0、成本=0、收入=-discount_amount 的价格折让单，
    绑定到对应商品与日期：不扣库存、不虚增出库单数、不影响成本，同时在利润表、
    商品销售明细、现金流量表和财务流水中自动精准扣减收入与毛利（含「排除其他收支」模式）。
    """
    date = (data.date or "").strip()
    if not DATE_RE.match(date):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    p = db.get(Product, data.product_id)
    if not p:
        raise HTTPException(404, "商品不存在")
    amt = round(float(data.discount_amount or 0), 2)
    if amt <= 0:
        raise HTTPException(400, "优惠金额必须大于 0")

    unit = p.default_unit or p.base_unit or "件"
    deds, _ = _deduction_plan(db, p, 1.0)
    is_dropship = (not deds) and ((p.product_type or "stock") != "stock")

    parts = ["线下优惠折让"]
    if data.qty > 0 and data.per_unit_discount > 0:
        parts.append(f"{data.qty:g}{unit} × 每{unit}减 ¥{data.per_unit_discount:g}")
    elif data.qty > 0:
        parts.append(f"{data.qty:g}{unit}")
    if (data.remark or "").strip():
        parts.append(data.remark.strip())
    rmk = " · ".join(parts)[:250]

    code = _gen_discount_code(db, date)
    rec = Outbound(
        code=code,
        import_group="",
        customer=(data.customer or "").strip(),
        operator=user.name,
        date=date,
        remark=rmk,
        total_amount=-amt,
        adjust_amount=0.0,
        total_cogs=0.0,
        total_fee=0.0,
        settle_income=0.0,
        settle_cats="",
        brush_cost=0.0,
        brush_fee=0.0,
        brush_auto_fee=0.0,
        is_return=True,
        return_of_id=None,
        pay_status="paid",
        paid_at=date,
    )
    db.add(rec)
    db.flush()

    db.add(
        OutboundLine(
            outbound_id=rec.id,
            product_id=p.id,
            line_type="sale",
            spec=(p.spec or p.name or "").strip(),
            unit=unit,
            quantity=0.0,
            quantity_base=0.0,
            unit_price=0.0,
            amount=-amt,
            gross_sales=0.0,
            cogs=0.0,
            pack_fee=0.0,
            is_dropship=is_dropship,
        )
    )
    db.add(
        FinanceRecord(
            type="income",
            category="销售折让",
            product_id=p.id,
            amount=-amt,
            date=date,
            operator=user.name,
            remark=f"{rmk} {code}"[:250],
            ref_type="outbound",
            ref_id=rec.id,
            pay_status="paid",
            paid_at=date,
        )
    )
    db.commit()
    db.refresh(rec)
    return {"ok": True, "order": _to_dict(rec)}


@router.post("/preview")
def preview(data: PreviewIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        # 手动出库：销售行直接选「库存商品（大类）」时扣它自己的库存（导入路径才需要报错，见 build_order）
        # extra_pack_lines = 手动挑选的关联出库物品（追加到自动带出的后面）
        # settle_cats = 客户承担的关联结算类别 → 返回 settle_income，前端实收金额直接用服务端的数
        return build_order(db, data.lines, [], None, data.auto_express,
                           allow_self_stock=True, extra_pack_lines=data.extra_pack_lines,
                           settle_cats=data.settle_cats, express_fee=data.express_fee,
                           express_carrier=data.express_carrier, express_zone=data.express_zone)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("")
def list_outbounds(date_from: str = "", date_to: str = "", g: str = "", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # _to_dict 遍历 o.lines 与 l.product，selectinload 一次性预载避免 N+1。
    # 任何筛选组合都硬截断在 OUTBOUND_LIST_CAP（见常量注释），前端据「返回条数 == 上限」提示已截断。
    q = (
        select(Outbound)
        .options(selectinload(Outbound.lines).selectinload(OutboundLine.product))
        .order_by(Outbound.id.desc())
        .limit(OUTBOUND_LIST_CAP)
    )
    if date_from:
        q = q.where(Outbound.date >= date_from)
    if date_to:
        q = q.where(Outbound.date <= date_to)
    if g:
        q = q.where(Outbound.import_group.in_([x for x in g.split(",") if x]))
    return [_to_dict(o) for o in db.execute(q).scalars()]


@router.post("")
def create_outbound_api(data: OutboundIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        # 操作员固定为当前登录账号：忽略前端传入的 operator，避免被改成别人
        # 手动出库允许直接选库存大类（扣它自己的库存）
        rec, warnings = create_outbound(db, {**data.model_dump(), "operator": user.name},
                                       operator=user.name, allow_self_stock=True)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    db.refresh(rec)
    return {"order": _to_dict(rec), "warnings": warnings}


@router.get("/{oid}/returnable")
def returnable(oid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """销售退货弹窗的数据源：原单各销售行 + 已退多少 + 还能退多少（已退按 src_line_id 汇总）。"""
    o = db.get(Outbound, oid)
    if not o:
        raise HTTPException(404, "出库单不存在")
    if getattr(o, "is_return", False):
        raise HTTPException(400, "退货单不能再退货")
    lines = [l for l in o.lines if l.line_type == "sale"]
    done = returned_qty_by_line(db, [l.id for l in lines])
    returns = list(db.execute(
        select(Outbound).where(Outbound.return_of_id == oid).order_by(Outbound.id)
    ).scalars())
    return {
        "id": o.id,
        "code": o.code,
        "customer": o.customer or "",
        "date": o.date,
        "lines": [
            {
                "line_id": l.id,
                "product_id": l.product_id,
                "product_name": l.product.name if l.product else "",
                "spec": l.spec or "",
                "unit": l.unit,
                "quantity": float(l.quantity or 0.0),
                "returned": round(done.get(l.id, 0.0), 6),
                "remaining": round(float(l.quantity or 0.0) - done.get(l.id, 0.0), 6),
                "unit_price": float(l.unit_price or 0.0),
                "amount": float(l.amount or 0.0),
                "cogs": float(l.cogs or 0.0),
                "is_dropship": bool(getattr(l, "is_dropship", False)),
            }
            for l in lines
        ],
        "returns": [
            {"id": r.id, "code": r.code, "date": r.date,
             "total_amount": round(float(r.total_amount or 0.0), 2)}
            for r in returns
        ],
    }


@router.post("/{oid}/return")
def create_return(oid: int, data: SalesReturnIn, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """销售退货（红冲）：收入/成本按原结转成本反向冲减，退回的货按原成本回补库存。"""
    day = (data.date or "").strip() or _date.today().isoformat()
    if not DATE_RE.match(day):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    try:
        rec = create_sales_return(
            db, oid, [it.model_dump() for it in data.items], day,
            operator=(data.operator or "").strip() or user.name,
            remark=data.remark,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    db.refresh(rec)
    return _to_dict(rec)


@router.put("/{oid}")
def update_outbound(oid: int, data: OutboundUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """手动修改出库单：只允许改 客户 / 日期 / 付款状态；操作员记为本次修改人。"""
    rec = db.get(Outbound, oid)
    if not rec:
        raise HTTPException(404, "出库单不存在")
    date = (data.date or "").strip()
    if not DATE_RE.match(date):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    pay = pay_fields({"pay_status": data.pay_status, "paid_at": ""}, date)
    rec.customer = (data.customer or "").strip()
    rec.date = date
    rec.operator = user.name   # 记录为后来的修改人（忽略前端传值）
    rec.pay_status, rec.paid_at = pay["pay_status"], pay["paid_at"]
    # 「实收含哪些关联结算」可改：只动实收/报表收入口径，成本与库存不变，按单据现有结算行重算
    if data.settle_cats is not None:
        cats = normalize_settle_cats(data.settle_cats)
        rec.settle_cats = ",".join(cats)
        amount = sum(
            float(l.cogs or 0.0) for l in rec.lines
            if l.line_type == "pack" and (
                "labor" if getattr(l, "is_labor", False)
                else pack_settle_cat(l.product.category if l.product else "", l.product.name if l.product else "")
            ) in cats
        )
        if "fee" in cats:   # 固定成本（工时/胶带这类按金额记的）也由客户承担
            amount += float(rec.total_fee or 0.0)
        rec.settle_income = round(amount, 2)
        sync_settle_income_record(db, rec, date, user.name, pay)   # 代收流水跟着改（0 则删掉）
    sync_doc_edit(db, "outbound", oid, date, user.name, pay)
    db.commit()
    db.refresh(rec)
    return _to_dict(rec)


def _return_codes_of(db: Session, ids: list[int]) -> list[str]:
    """这几张出库单下面挂着的退货单号（有退货单就不许直接删原单，否则库存会重复计）。"""
    if not ids:
        return []
    return [c for c in db.execute(
        select(Outbound.code).where(Outbound.return_of_id.in_(ids))
    ).scalars() if c]


@router.delete("/{oid}")
def delete_outbound(oid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rec = db.get(Outbound, oid)
    if not rec:
        raise HTTPException(404, "出库单不存在")
    rets = _return_codes_of(db, [oid])
    if rets:
        raise HTTPException(400, f"这张单有退货单（{('、'.join(rets))}），请先删除退货单再删原单")
    affected = set()
    for l in rec.lines:
        affected.add(l.product_id)
    for m in db.execute(select(StockMovement).where(StockMovement.ref_type == "outbound", StockMovement.ref_id == oid)).scalars():
        affected.add(m.product_id)  # 库存流水实际扣在哪个商品（含库存大类/包材/人工）就重算哪个
        db.delete(m)
    for f in db.execute(select(FinanceRecord).where(FinanceRecord.ref_type == "outbound", FinanceRecord.ref_id == oid)).scalars():
        db.delete(f)
    # 金额调整带出的其他收支一并删除，避免删单后报表还挂着这笔调整
    for e in db.execute(select(OtherExpense).where(OtherExpense.ref_type == "outbound", OtherExpense.ref_id == oid)).scalars():
        db.delete(e)
    # 代发商品带出的应付账单一并删除
    for b in db.execute(select(DropshipBill).where(DropshipBill.outbound_id == oid)).scalars():
        db.delete(b)
    db.delete(rec)
    for pid in affected:
        recompute_product(db, pid)
    db.commit()
    return {"ok": True}


@router.post("/batch-delete")
def batch_delete_outbounds(data: BatchIds, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # 勾选里既有原单和它的退货单时，退货单要一起删（否则库存会重复计）；只勾了原单则拦下来
    ids = list(data.ids or [])
    rets = []
    if ids:
        rets = list(db.execute(
            select(Outbound.id, Outbound.code, Outbound.return_of_id)
            .where(Outbound.return_of_id.in_(ids))
        ).all())
    missing_ret = {int(r.id) for r in rets} - set(ids)
    if missing_ret:
        codes = [r.code for r in rets if int(r.id) in missing_ret]
        raise HTTPException(400, f"有出库单还挂着退货单（{('、'.join(codes))}），请把退货单一起勾选删除")
    ids += [int(r.id) for r in rets]
    deleted, missing, _affected = purge_outbounds(db, ids)
    db.commit()
    return {"ok": True, "deleted": deleted, "missing": missing}
