import re
import threading
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import and_, case, exists, func, literal, or_, select
from sqlalchemy.orm import Session, aliased, selectinload

from ..auth import get_current_user
from ..brush import BRUSH_WAREHOUSES, brush_adjust, brush_adjust_sql, brush_fee_of
from ..report_cost_components import replay_cost_components
from ..database import (
    current_warehouse_name,
    get_current_key,
    get_db,
    get_db_wh,
    get_sessionmaker,
    get_warehouses,
    resolve_key,
)
from ..finance.cache import (
    HEAVY_GATE as _HEAVY_GATE,
    PROFIT_CACHE_TTL as _PROFIT_STMT_TTL,
    PROFIT_GATE as _PROFIT_GATE,
    get_finance_version,
    heavy_cached,
    invalidate_finance,
)
from ..finance.calendar import is_full_month_range, month_bounds_exact, parse_month
from ..finance.contracts import build_report_meta
from ..finance.operating import compute_operating_totals_all, compute_operating_totals_one
from ..models import (
    DropshipBill,
    FinanceRecord,
    Inbound,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    StockMovement,
    User,
    WarehouseIn,
    WarehouseProduct,
)
from .warehouse_in import net_weight_kg
from ..services import (
    AD_PREPAID_CATEGORY, INBOUND_FEE_PENDING_REF, INBOUND_FEE_REF,
    _fifo_replay, inbound_fee_total, is_ad_prepay, product_category_map,
)

router = APIRouter(prefix="/api", tags=["report"])


# ---------------- 重汇总的版本化缓存与并发闸 ----------------
# 委托给 app.finance.cache.heavy_cached：
#   ① 任何财务写入调用 invalidate_finance() 立即递增版本号，下一次查询立即可见；
#   ② 不完整结果（含失败分仓）绝不写入正常缓存；
#   ③ 保留同键单飞（single-flight）与 Semaphore 并发闸门保护小内存机器。
_FIN_GATE = threading.Semaphore(4)
_KEY_WITH_WH_PREFIX = (
    "summary",
    "summary_by_code",
    "balances",
    "cashflow",
    "finance",
    "finance_page",
    "profit-statement",
)


def _heavy_cached(key, compute, gate=_HEAVY_GATE, ttl=None, warehouse_key: str | None = None,
                  copy_result: bool = False):
    """带版本隔离、单飞、并发闸与不完整结果保护的汇总缓存执行器。"""
    wk = warehouse_key
    if wk is None and isinstance(key, tuple) and len(key) >= 2:
        if key[0] in _KEY_WITH_WH_PREFIX and isinstance(key[1], str):
            wk = key[1] or "all"
    return heavy_cached(
        key,
        compute,
        gate=gate,
        ttl=ttl,
        warehouse_key=wk or "all",
        copy_result=copy_result,
    )


class FinanceIn(BaseModel):
    type: str  # income / expense
    category: str
    amount: float
    date: str
    operator: str = ""
    remark: str = ""
    pay_status: str = "paid"  # paid 已付款（默认）/ unpaid 待付款（先进「待付款账单」）


def _date_filter(q, date_from, date_to):
    if date_from:
        q = q.where(FinanceRecord.date >= date_from)
    if date_to:
        q = q.where(FinanceRecord.date <= date_to)
    return q


# ---------------- 付款状态口径 ----------------
# 规则：单据/流水为「待付款」时**不进财务报表**，先出现在「待付款账单」，点「已支付」后才计入。
# 默认（含历史数据）一律视为「已付款」，因此口径与改造前完全一致，不会凭空改动历史报表。
PAID = "paid"


def _is_paid(row) -> bool:
    return (getattr(row, "pay_status", PAID) or PAID) != "unpaid"


def _split_paid(rows: list) -> tuple[list, list]:
    """按付款状态拆成 (已付款, 待付款)。"""
    paid = [r for r in rows if _is_paid(r)]
    unpaid = [r for r in rows if not _is_paid(r)]
    return paid, unpaid


def _reportable_other_expenses(others: list) -> tuple[list, float]:
    """从「其他收支」行里拆出 (计入期间费用的行, 被剔出的广告费充值合计)。

    剔掉两类，都不是「本期费用」：
    - 入库运费/装卸镜像行（ref_type=inbound_fee / inbound_fee_pending）：已计入或在等批次成本，再扣就是重复；
    - 广告费充值：是充进京准通账户的预付款，广告费在「广告利润」页按实际消耗扣。
    """
    fee_rows = [e for e in others if e.ref_type not in (INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF)]
    ad_rows = [e for e in fee_rows if is_ad_prepay(e.category)]
    return [e for e in fee_rows if not is_ad_prepay(e.category)], round(sum(e.amount or 0.0 for e in ad_rows), 2)


def _not_ad_prepay():
    """SQL 侧条件：排除「广告费充值」类预付，与 _reportable_other_expenses 的对象侧口径同源。"""
    return func.coalesce(OtherExpense.category, "").notlike(f"{AD_PREPAID_CATEGORY}%")


# ---------------- 出库「收入」口径 ----------------
# 收入 = 销售收入（商品） + 客户代收的关联结算（settle_income：包材/人工/快递费）。
# 成本侧 total_cogs 本来就含关联结算（出库就结转掉了），收入侧一起计，毛利才不会被包材/快递吃成负数。
# 老单据没有 settle_income 列值时按 0 处理，口径与改造前完全一致。
def _income_expr():
    """SQL 侧收入表达式：total_amount + settle_income（用于 func.sum 聚合）。"""
    return Outbound.total_amount + func.coalesce(Outbound.settle_income, 0)


def _income_of(o) -> float:
    """单据对象侧收入：销售收入 + 客户代收的关联结算。"""
    return (o.total_amount or 0.0) + (getattr(o, "settle_income", 0.0) or 0.0)


# ---------------- 规格口径：去掉「，合并N件」 ----------------
# 聚水潭导入时会把「这一单买了几件」拼到出库行规格末尾（见 imports._pack_rule_settle：
# spec = 外部商品名 + f"，合并{qty}件"）。它描述的是订单件数，不是商品规格差异，
# 但报表/规格统计都按 spec 分桶，不做处理会把同一个商品拆成
# 「黑花生1.5斤」「黑花生1.5斤，合并2件」「…合并3件」… 好几行（看起来就是同规格重复）。
# 这里只在**统计口径**上归并，历史数据不动。
_MERGE_QTY_TAG = "，合并"


def _norm_spec(spec: str) -> str:
    """Python 侧：去掉规格末尾的「，合并N件」。"""
    s = (spec or "").strip()
    i = s.find(_MERGE_QTY_TAG)
    if i >= 0 and s.endswith("件"):
        return s[:i].strip()
    return s


def _spec_norm_expr(col):
    """SQL 侧：与 _norm_spec 同口径（分组前就去掉后缀，分组结果天然合并）。"""
    s = func.trim(func.coalesce(col, ""))
    pos = func.instr(s, _MERGE_QTY_TAG)
    return case(
        (and_(pos > 0, s.like("%件")), func.trim(func.substr(s, 1, pos - 1))),
        else_=s,
    )


# 报表读出库单只用到这几列：整行 ORM 实例化在 wh01 一个月就要造 3.3 万个对象
# （实测占 _summary_of 一半耗时，光InstanceState.__init__ 就 1.5 秒）。
# 列查询返回的 Row 同样支持 o.total_amount / getattr(o, "brush_cost", 0) 这种属性访问，
# 所以下游口径代码一行都不用改。
OUTBOUND_COLS = (
    Outbound.id, Outbound.code, Outbound.date, Outbound.operator, Outbound.remark,
    Outbound.total_amount, Outbound.total_cogs, Outbound.settle_income, Outbound.pay_status,
    Outbound.brush_cost, Outbound.brush_fee, Outbound.brush_auto_fee,
    Outbound.is_return,
)


def _not_return(model):
    """单数口径：退货单（红冲）不计一单。金额/成本侧不用它 —— 退货单本身记负数，加法即净额。"""
    return case((model.is_return == True, 0), else_=1)  # noqa: E712 - 生成 SQL 的 = 1，NULL 归为普通单


def _pending_stats(inbounds: list, outbounds: list, others: list, finances: list,
                   warehouse_ins: list | None = None) -> dict:
    """未计入本报表的待付款/待收款汇总（按来源单据算，避免自动流水重复计数）。"""
    # 采购退货（负数入库单）冲减对应原单的未付余额；退货单本身不算一笔待付款
    ret_of: dict[int, float] = {}
    for i in inbounds:
        if getattr(i, "is_return", False) and getattr(i, "return_of_id", None):
            ret_of[i.return_of_id] = ret_of.get(i.return_of_id, 0.0) + abs(float(i.total_amount or 0.0))
    payables = [
        max(_inbound_unpaid(i) - ret_of.get(i.id, 0.0), 0.0)
        for i in inbounds if not getattr(i, "is_return", False)
    ]                                                                       # 入库（采购，部分付款只算未付余额）
    payables += [e.amount or 0.0 for e in others]                           # 其他收支
    payables += [f.amount or 0.0 for f in finances if f.type == "expense" and f.ref_type == "manual"]
    receivables = [_income_of(o) for o in outbounds]                         # 出库（销售，含客户代收的包材等）
    # 入仓（入仓品卖到京东）也是销售渠道：未回款的同样算「待收」
    receivables += [w.amount or 0.0 for w in (warehouse_ins or [])]
    receivables += [f.amount or 0.0 for f in finances if f.type == "income" and f.ref_type == "manual"]
    return {
        "payables_count": len(payables),
        "payables_amount": round(sum(payables), 2),
        "receivables_count": len(receivables),
        "receivables_amount": round(sum(receivables), 2),
    }


# 关联结算行（line_type='pack'）的费用归类：出库时自动结算的包材/人工/快递
PACK_COST_CATS = {
    "人工": "人工打包费",
    "包材": "包材耗材",
    "耗材": "包材耗材",
    "包装": "包材耗材",
    "快递": "快递运费",
}


def _pack_cost_category_of(cat: str | None, name: str | None) -> str:
    """按「商品分类 + 名称」判断关联结算行属于哪类费用（人工打包费 / 包材耗材 / 快递运费）。

    与 SQL 聚合后的归类共用同一套口径：聚合查询只要分类名，不必把商品对象取出来。
    """
    c = (cat or "").strip()
    if c in PACK_COST_CATS:
        return PACK_COST_CATS[c]
    # 兜底：名称以「打包」结尾的按人工计（与 outbound._to_dict 的 is_labor 判定一致）
    if (name or "").strip().endswith("打包"):
        return "人工打包费"
    return "其他关联结算"


def _pack_cost_category(p: Product | None, line: OutboundLine) -> str:
    """判断一条关联结算行属于哪类费用（人工打包费 / 包材耗材 / 快递运费）。"""
    if getattr(line, "is_labor", False):
        return "人工打包费"
    if not p:
        return "其他关联结算"
    return _pack_cost_category_of(p.category, p.name)


# 关联结算类别 → 「商品销售明细」逐行的成本字段。
# 人工与耗材分开记，明细里才能写成「打包人工 ¥x ＋ 耗材 ¥y ＋ 快递费 ¥z」。
PACK_FIELD_OF_CAT = {
    "人工打包费": "labor_cogs",
    "包材耗材": "material_cogs",
    "快递运费": "express_cogs",
    "其他关联结算": "other_cogs",
}

# 商品分类 → 成本字段（把上面两步合成一步，供 SQL 的 CASE 归类使用，口径与 _pack_cost_category_of 一致）
PACK_FIELD_OF_CATNAME = {cat: PACK_FIELD_OF_CAT[fee] for cat, fee in PACK_COST_CATS.items()}


def _is_goods_category(category: str | None) -> bool:
    """有明确商品分类且不属于包材、人工或快递分类。"""
    category = (category or "").strip()
    return bool(category) and category not in PACK_COST_CATS


def _pure_goods_exclusion(move_type: str, category: str | None, product_type: str | None) -> str:
    """返回纯库存商品流水的排除原因，空串表示纳入。"""
    if move_type == "pack_out":
        return "随货包材"
    if move_type == "work":
        return "人工或快递工作量"
    if product_type != "stock":
        return "非库存商品资料"
    if not (category or "").strip():
        return "未分类商品"
    if not _is_goods_category(category):
        return "作为商品出库的包材或服务"
    return ""


def _pack_cost_breakdown(outbounds: list[Outbound]) -> dict[str, float]:
    """按费用类别汇总出库单的关联结算成本。

    这些成本已包含在 total_cogs 中（不是账外费用），此处仅做结构化拆分，
    让报表能看清「包材 / 人工 / 快递」各花了多少，不重复计入净利。

    注：报表接口现已改为 SQL 聚合（按「商品分类 + 名称」分组，见 _pack_cost_category_of），
    本函数保留给需要直接对单据对象汇总的场合。
    """
    out: dict[str, float] = {}
    for o in outbounds:
        for l in o.lines:
            if l.line_type != "pack":
                continue
            key = _pack_cost_category(l.product, l)
            out[key] = round(out.get(key, 0.0) + (l.cogs or 0.0), 2)
    return out


@router.get("/dashboard")
def dashboard(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from datetime import date, timedelta

    today = date.today().isoformat()
    # 京东账单每天 19:00 才出，白天看「今日」几乎恒为 0：工作台默认展示昨天
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    month = today[:8] + "01"

    def range_summary(f, t):
        """区间汇总——全部走 SQL 聚合，不把单据与明细实例化成 ORM 对象。

        原来这里 selectinload 出区间内每张单、每条明细（单仓近 5000 单 / 2 万行，实测 0.9 秒，
        线上放大到 4 秒+）。其中只有「关联结算(pack)成本按类拆分」需要明细，
        改成按「商品分类 + 名称」分组聚合，几十行就能算完；付款状态过滤也一并下推。
        """
        paid_o = func.coalesce(Outbound.pay_status, PAID) != "unpaid"
        orders, revenue, cogs, brush = db.execute(
            # 单数不含退货单（退货是红冲，金额已按负数净额，不该再算一单）
            select(func.coalesce(func.sum(_not_return(Outbound)), 0),
                   # 收入口径 = 销售收入 + 客户代收的关联结算（包材/人工/快递费），见 _income_expr
                   func.coalesce(func.sum(_income_expr()), 0),
                   func.coalesce(func.sum(Outbound.total_cogs), 0),
                   # 芳谊放单仓刷单结算：刷单成本 + 固定费覆盖差（非放单仓订单为 0）
                   func.coalesce(func.sum(brush_adjust_sql(Outbound)), 0))
            .where(Outbound.date >= f, Outbound.date <= t, paid_o)
        ).one()
        revenue, cogs, brush = float(revenue), float(cogs), round(float(brush), 2)

        # 期间费用 = 财务流水里手工登记的支出（不含采购支出，采购已计入库存成本）+ 其他收支
        manual_expense = float(db.execute(
            select(func.coalesce(func.sum(FinanceRecord.amount), 0))
            .where(FinanceRecord.date >= f, FinanceRecord.date <= t,
                   FinanceRecord.type == "expense", FinanceRecord.category != "采购支出",
                   func.coalesce(FinanceRecord.pay_status, PAID) != "unpaid")
        ).scalar() or 0.0)
        other_fee = round(float(db.execute(
            select(func.coalesce(func.sum(OtherExpense.amount), 0))
            .where(OtherExpense.date >= f, OtherExpense.date <= t,
                   func.coalesce(OtherExpense.pay_status, PAID) != "unpaid",
                   # 运费/装卸镜像行（含待摊）已计入或等待计入批次成本，期间费用不重复扣
                   func.coalesce(OtherExpense.ref_type, "").notin_([INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF]),
                   _not_ad_prepay())   # 广告费充值是预付，广告利润页按实际消耗扣
        ).scalar() or 0.0), 2)

        packs: dict[str, float] = {}
        is_lab_expr = func.coalesce(OutboundLine.is_labor, 0)
        for is_lab, cat, name, amt in db.execute(
            select(is_lab_expr, Product.category, Product.name, func.coalesce(func.sum(OutboundLine.cogs), 0))
            .select_from(OutboundLine)
            .join(Outbound, Outbound.id == OutboundLine.outbound_id)
            .join(Product, Product.id == OutboundLine.product_id, isouter=True)
            .where(OutboundLine.line_type == "pack", Outbound.date >= f, Outbound.date <= t, paid_o)
            .group_by(is_lab_expr, Product.category, Product.name)
        ):
            key = "人工打包费" if is_lab else _pack_cost_category_of(cat, name)
            packs[key] = round(packs.get(key, 0.0) + float(amt or 0.0), 2)

        fee = round(manual_expense + other_fee, 2)  # 期间费用含「其他收支」（与报表口径一致）
        return {
            "revenue": round(revenue, 2),
            # 毛利 = 收入 − 商品/关联成本 − 刷单结算（芳谊放单仓的刷单成本与固定费）
            "gross": round(revenue - cogs - brush, 2),
            "net": round(revenue - cogs - brush - fee, 2),
            "orders": int(orders),
            "cogs": round(cogs, 2),
            "brush_cost": brush,
            "expense": fee,
            "other_expense": other_fee,
            "pack_costs": packs,
            "pack_cost_total": round(sum(packs.values()), 2),
        }

    products = list(db.execute(select(Product)).scalars())
    # 人工/快递 无真实库存，不计入库存统计；已停用的商品不参与工作台统计（如缺货预警）
    NO_STOCK_CATS = ["人工", "快递"]
    stock_products = [
        p for p in products
        if p.product_type == "stock" and p.is_active and p.category not in NO_STOCK_CATS
    ]
    stock_value = round(sum(p.stock_value for p in stock_products), 2)
    low_stock = [
        {"id": p.id, "name": p.name, "stock": p.stock, "base_unit": p.base_unit,
         "default_unit": p.default_unit, "conversions": p.conversions or {}}
        for p in stock_products
        if p.stock <= 1e-6
    ]
    low_stock.sort(key=lambda x: x["stock"])

    def inbound_snapshot():
        rows = list(db.execute(select(Inbound).order_by(Inbound.id.desc()).limit(6)).scalars())
        return [
            {"code": r.code, "product_name": r.product.name if r.product else "", "quantity": r.quantity,
             "unit": r.unit, "date": r.date, "operator": r.operator, "amount": r.total_amount}
            for r in rows
        ]

    def outbound_snapshot(limit: int = 20):
        # 最近出库动态：批次按 import_group 合并为一条「批量 · N单」。
        # 不能先取最近 N 条原始出库再分组——大批次会占满窗口把更早的批次挤掉
        # （如 wh01 有一批 677 单，固定 200 行窗口只能看到当天 3 个批次，漏掉第 4 个）。
        group_rows = db.execute(
            select(Outbound.import_group, func.max(Outbound.id))
            .where(func.coalesce(Outbound.import_group, "") != "")
            .group_by(Outbound.import_group)
            .order_by(func.max(Outbound.id).desc())
            .limit(limit)
        ).all()
        keys = [gk for gk, _ in group_rows]
        max_ids = [int(mid) for _, mid in group_rows]
        entries = []
        if keys:
            # 各批次的真实规模与合计：一条 group by 查完（原来每个批次两条 SQL，批次一多就是 N+1）
            stats: dict[str, tuple] = {}
            for gk, cnt, amt, net, max_date in db.execute(
                select(
                    Outbound.import_group,
                    func.count(),
                    func.coalesce(func.sum(_income_expr()), 0),
                    # 净利同样扣掉刷单结算（芳谊放单仓的刷单成本 + 固定费覆盖差）
                    func.coalesce(func.sum(
                        _income_expr() - Outbound.total_cogs - Outbound.total_fee
                        - brush_adjust_sql(Outbound)
                    ), 0),
                    func.max(Outbound.date),
                ).where(Outbound.import_group.in_(keys)).group_by(Outbound.import_group)
            ):
                stats[gk] = (int(cnt), float(amt), float(net), max_date or "")
            latest_ops = {
                r.id: r.operator
                for r in db.execute(select(Outbound).where(Outbound.id.in_(max_ids))).scalars()
            }
            customers: dict[str, list] = {}
            for gk, cust in db.execute(
                select(Outbound.import_group, Outbound.customer)
                .where(Outbound.import_group.in_(keys), func.coalesce(Outbound.customer, "") != "")
                .distinct()
                .order_by(Outbound.import_group, Outbound.customer)
            ):
                customers.setdefault(gk, []).append(cust)
            for gk, mid in group_rows:
                cnt, amt, net, max_date = stats.get(gk, (0, 0.0, 0.0, ""))
                entries.append({
                    "code": f"批量 · {cnt}单",
                    "customer": "/".join(customers.get(gk, [])),
                    "date": max_date,
                    "operator": latest_ops.get(int(mid), ""),
                    "amount": round(float(amt), 2),
                    "net": round(float(net), 2),
                    "_sort": int(mid),
                })
        singles = list(db.execute(
            select(Outbound)
            .where(func.coalesce(Outbound.import_group, "") == "")
            .order_by(Outbound.id.desc())
            .limit(limit)
        ).scalars())
        for s in singles:
            entries.append({
                "code": s.code, "customer": s.customer, "date": s.date, "operator": s.operator,
                "amount": _income_of(s),
                "net": round(_income_of(s) - s.total_cogs - s.total_fee - brush_adjust(s), 2),
                "_sort": s.id,
            })
        entries.sort(key=lambda e: -e["_sort"])
        return [{k: v for k, v in e.items() if k != "_sort"} for e in entries[:limit]]

    return {
        "user_name": user.name,
        "today": today,
        "yesterday": yesterday,
        "today_summary": range_summary(today, today),
        "yesterday_summary": range_summary(yesterday, yesterday),
        "month_summary": range_summary(month, today),
        "stock_value": stock_value,
        "low_stock": low_stock,
        "recent_inbounds": inbound_snapshot(),
        "recent_outbounds": outbound_snapshot(),
        "product_count": len(stock_products),
    }


def _compact_summary_one(db: Session, wh_key: str, date_from: str, date_to: str,
                         exclude_other: bool = True) -> dict:
    """轻量经营汇总（view=compact）：优先走 op_day 快照 + 实时库存/待付款，跳过商品与费用全量明细。"""
    from ..finance.operating import compute_operating_totals_one

    op = compute_operating_totals_one(db, date_from, date_to, wh_key, exclude_other=exclude_other)
    stock_value = round(float(db.execute(select(func.coalesce(func.sum(Product.stock_value), 0.0))).scalar() or 0.0), 2)
    def _df(q, model):
        if date_from:
            q = q.where(model.date >= date_from)
        if date_to:
            q = q.where(model.date <= date_to)
        return q

    purchase = op.get("purchase")
    if purchase is None:
        in_status = func.coalesce(Inbound.pay_status, PAID)
        landed = (func.coalesce(Inbound.total_amount, 0.0) + func.coalesce(Inbound.freight, 0.0)
                  + func.coalesce(Inbound.handling, 0.0) + func.coalesce(Inbound.fee, 0.0))
        pur_expr = case(
            (in_status == "partial", func.max(0.0, func.min(func.coalesce(Inbound.paid_amount, 0.0), landed))),
            else_=landed,
        )
        in_conds = _df(select(func.coalesce(func.sum(pur_expr), 0.0)).where(
            in_status != "unpaid",
            or_(func.abs(func.coalesce(Inbound.quantity_base, 0.0)) > 1e-9, Inbound.fee_in_cost == True),  # noqa: E712
        ), Inbound)
        purchase = round(float(db.execute(in_conds).scalar() or 0.0), 2)
    else:
        purchase = round(float(purchase), 2)

    ad_prepay = op.get("ad_prepay")
    if ad_prepay is None:
        ad_q = _df(select(func.coalesce(func.sum(OtherExpense.amount), 0.0)).where(
            func.coalesce(OtherExpense.pay_status, PAID) != "unpaid",
            OtherExpense.category.like(f"{AD_PREPAID_CATEGORY}%"),
        ), OtherExpense)
        ad_prepay = round(float(db.execute(ad_q).scalar() or 0.0), 2)
    else:
        ad_prepay = round(float(ad_prepay), 2)

    # 轻量待付款/待收款汇总（每张表必须使用自身 date 列，严禁复用绑定 FinanceRecord 的 _date_filter）
    in_pending = list(db.execute(_df(
        select(Inbound).where(Inbound.pay_status.in_(("unpaid", "partial"))), Inbound
    )).scalars())
    ob_pending = list(db.execute(_df(
        select(*OUTBOUND_COLS).where(Outbound.pay_status == "unpaid"), Outbound
    )).all())
    oe_pending = list(db.execute(_df(
        select(OtherExpense).where(OtherExpense.pay_status == "unpaid"), OtherExpense
    )).scalars())
    fin_pending = list(db.execute(_df(
        select(FinanceRecord).where(FinanceRecord.pay_status == "unpaid"), FinanceRecord
    )).scalars())
    wi_pending = list(db.execute(_df(
        select(WarehouseIn).where(WarehouseIn.pay_status == "unpaid"), WarehouseIn
    )).scalars())
    pending = _pending_stats(in_pending, ob_pending, oe_pending, fin_pending, wi_pending)

    packs = op.get("pack_costs") or {}
    wi_freight = float(op.get("warehouse_in_freight") or 0.0)
    wi_pack = float(op.get("warehouse_in_pack") or 0.0)
    wi_fixed = float(op.get("warehouse_in_fixed") or 0.0)
    wi_goods = round(max(0.0, float(op.get("warehouse_in_cogs") or 0.0) - wi_freight - wi_pack - wi_fixed), 2)
    cost_breakdown = dict(packs)
    if wi_freight:
        cost_breakdown["入仓运费"] = round(wi_freight, 2)
    if wi_pack:
        cost_breakdown["入仓随货包材"] = round(wi_pack, 2)
    if wi_fixed:
        cost_breakdown["入仓固定成本"] = round(wi_fixed, 2)

    return {
        "view": "compact",
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": op["warehouse"],
        "is_all": False,
        "revenue": op["revenue"],
        "settle_income": op["settle_income"],
        "cogs": op["cogs"],
        "goods_cogs": op["goods_cogs"],
        "brush_cost": op["brush_cost"],
        "gross_profit": op["gross_profit"],
        "expense": op["expense"],
        "other_expense": op["other_expense"],
        "excluded_other_expense": op["excluded_other_expense"],
        "exclude_other_expense": op["exclude_other_expense"],
        "manual_expense": op["manual_expense"],
        "ad_prepay": ad_prepay,
        "ad_prepay_expense": ad_prepay,
        "net_profit": op["net_profit"],
        "purchase": purchase,
        "total_expense": round(purchase + op["expense"], 2),
        "stock_value": stock_value,
        "order_count": op["order_count"],
        "return_count": op["return_count"],
        "pack_costs": packs,
        "pack_cost_total": op["pack_cost_total"],
        "warehouse_in_revenue": op["warehouse_in_revenue"],
        "warehouse_in_cogs": op["warehouse_in_cogs"],
        "warehouse_in_goods_cogs": wi_goods,
        "warehouse_in_freight": wi_freight,
        "warehouse_in_pack": wi_pack,
        "warehouse_in_fixed": wi_fixed,
        "warehouse_in_count": op["warehouse_in_count"],
        "cost_breakdown": cost_breakdown,
        "pending": pending,
        "meta": build_report_meta(
            basis="operating_summary_compact",
            date_basis="business_date",
            warehouse_scope=wh_key,
            includes_hq=False,
            data_version=get_finance_version(wh_key),
            expected_warehouses=1,
            loaded_warehouses=1,
            failed_warehouses=[],
            warnings=[],
        ),
    }


def _compact_summary_all(date_from: str, date_to: str, exclude_other: bool = True) -> dict:
    parts, failed = _each_warehouse(
        lambda db, key, name: _compact_summary_one(db, key, date_from, date_to, exclude_other)
    )

    def _s(field: str) -> float:
        return round(sum(float(p.get(field) or 0.0) for p in parts), 2)

    def _i(field: str) -> int:
        return int(sum(int(p.get(field) or 0) for p in parts))

    pack_costs: dict[str, float] = {}
    cost_breakdown: dict[str, float] = {}
    for p in parts:
        for k, v in (p.get("pack_costs") or {}).items():
            pack_costs[k] = round(pack_costs.get(k, 0.0) + float(v or 0.0), 2)
        for k, v in (p.get("cost_breakdown") or {}).items():
            cost_breakdown[k] = round(cost_breakdown.get(k, 0.0) + float(v or 0.0), 2)

    pending = {
        "payables_count": sum(int((p.get("pending") or {}).get("payables_count") or 0) for p in parts),
        "payables_amount": round(sum(float((p.get("pending") or {}).get("payables_amount") or 0.0) for p in parts), 2),
        "receivables_count": sum(int((p.get("pending") or {}).get("receivables_count") or 0) for p in parts),
        "receivables_amount": round(sum(float((p.get("pending") or {}).get("receivables_amount") or 0.0) for p in parts), 2),
    }
    return {
        "view": "compact",
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": {"key": ALL_WH, "name": "全仓合计"},
        "is_all": True,
        "warehouse_count": len(parts),
        "failed": failed,
        "failed_warehouses": failed,
        "revenue": _s("revenue"),
        "settle_income": _s("settle_income"),
        "cogs": _s("cogs"),
        "goods_cogs": _s("goods_cogs"),
        "brush_cost": _s("brush_cost"),
        "gross_profit": _s("gross_profit"),
        "expense": _s("expense"),
        "other_expense": _s("other_expense"),
        "excluded_other_expense": _s("excluded_other_expense"),
        "exclude_other_expense": bool(exclude_other),
        "manual_expense": _s("manual_expense"),
        "ad_prepay": _s("ad_prepay"),
        "ad_prepay_expense": _s("ad_prepay_expense"),
        "net_profit": _s("net_profit"),
        "purchase": _s("purchase"),
        "total_expense": _s("total_expense"),
        "stock_value": _s("stock_value"),
        "order_count": _i("order_count"),
        "return_count": _i("return_count"),
        "pack_costs": pack_costs,
        "pack_cost_total": round(sum(pack_costs.values()), 2),
        "warehouse_in_revenue": _s("warehouse_in_revenue"),
        "warehouse_in_cogs": _s("warehouse_in_cogs"),
        "warehouse_in_goods_cogs": _s("warehouse_in_goods_cogs"),
        "warehouse_in_freight": _s("warehouse_in_freight"),
        "warehouse_in_pack": _s("warehouse_in_pack"),
        "warehouse_in_fixed": _s("warehouse_in_fixed"),
        "warehouse_in_count": _i("warehouse_in_count"),
        "cost_breakdown": cost_breakdown,
        "pending": pending,
        "meta": build_report_meta(
            basis="operating_summary_compact",
            date_basis="business_date",
            warehouse_scope=ALL_WH,
            includes_hq=False,
            data_version=get_finance_version(ALL_WH),
            expected_warehouses=len(parts) + len(failed),
            loaded_warehouses=len(parts),
            failed_warehouses=failed,
            warnings=[],
        ),
    }


@router.get("/report/summary")
def summary(
    date_from: str = "",
    date_to: str = "",
    wh: str = "",   # 可选：指定查看哪个分仓（单仓总览手动切换用），缺省=本登录会话的分仓；wh=all = 全仓合计
    exclude_other: int = 1,   # 1 = 排除「其他收支」（与前端默认开关、/adprofit 一致）
    exclude_brush: int = 0,   # 0 = 商品销售明细单独以「刷单」标签列示（不混入正常库存/代发行）；1 = 排除刷单单
    view: str = "full",       # full=完整明细（兼容旧端） | compact=轻量首屏汇总（快照加速，毫秒级）
    db: Session = Depends(get_db_wh),
    user: User = Depends(get_current_user),
):
    """经营汇总：默认本登录会话的分仓；wh=all 时合并所有分仓（各自是独立账套）。"""
    wh_key = ALL_WH if wh == ALL_WH else resolve_key(wh)
    view_mode = "compact" if (view or "").strip().lower() == "compact" else "full"
    key = (
        "summary",
        view_mode,
        wh_key,
        date_from,
        date_to,
        int(exclude_other),
        int(exclude_brush),
    )

    def _compute():
        if view_mode == "compact":
            if wh_key == ALL_WH:
                return _compact_summary_all(date_from, date_to, bool(exclude_other))
            return _compact_summary_one(db, wh_key, date_from, date_to, bool(exclude_other))
        if wh_key == ALL_WH:
            return _summary_all(date_from, date_to, bool(exclude_other), bool(exclude_brush))
        return _summary_of(db, date_from, date_to, wh_key, bool(exclude_other),
                           exclude_brush=bool(exclude_brush))

    res = _heavy_cached(key, _compute, warehouse_key=wh_key)
    # 会话相关的 is_current 不进共享缓存，返回前按当前请求会话动态注入，防止跨用户串台
    return {**res, "is_current": (wh_key != ALL_WH and wh_key == resolve_key(""))}


# ---------------- 余额表 ----------------
# 时点库存按 FIFO 重放回算（选 10 月不能拿今天的库存冒充 10-31）。
# 历史日期的流水几乎不会变动：按「截至 as_of 的流水指纹 + 参考成本指纹」做自动失效缓存，
# 数据未变时直接秒回（不再 60 秒就过期重算全历史），一旦补录/修改历史单据立刻失效重算。
_STOCK_ASOF_LOCK = threading.Lock()
_STOCK_ASOF_CACHE: dict[tuple, tuple[tuple, float, dict]] = {}
_STOCK_ASOF_MAX = 128


def _stock_value_at(db: Session, wh_key: str, as_of: str) -> dict:
    """按库存流水 FIFO 重放到 as_of（含）的结存价值与负库存统计。

    与 services._movement_rows + services.recompute_product 保持完全一致：
    - 按 (StockMovement.date, StockMovement.id) 排序（确保补录/改日期入库顺序正确）；
    - 读取 cost_locked 与 remark（完整支持 [锁价] 与 cost_set 锚点）；
    - 排除人工/快递非库存商品及订单商品的 work 流水，避免把工作量误计为存货。
    """
    from collections import defaultdict

    mv_count, mv_max_id, mv_sum_qty, mv_sum_amt, mv_locked_cnt, mv_min_date, mv_max_date = db.execute(
        select(
            func.count(),
            func.coalesce(func.max(StockMovement.id), 0),
            func.coalesce(func.sum(StockMovement.quantity_base), 0.0),
            func.coalesce(func.sum(StockMovement.amount), 0.0),
            func.coalesce(func.sum(case((StockMovement.cost_locked == True, 1), else_=0)), 0),  # noqa: E712
            func.coalesce(func.min(StockMovement.date), ""),
            func.coalesce(func.max(StockMovement.date), ""),
        ).where(StockMovement.date <= as_of)
    ).one()
    p_cnt, p_cost_sum = db.execute(
        select(func.count(), func.coalesce(func.sum(Product.unit_cost), 0.0))
    ).one()
    fin_ver = get_finance_version(wh_key)
    bind_id = id(db.get_bind()) if db.get_bind() is not None else 0
    fingerprint = (
        fin_ver,
        bind_id,
        int(mv_count or 0),
        int(mv_max_id or 0),
        round(float(mv_sum_qty or 0.0), 4),
        round(float(mv_sum_amt or 0.0), 2),
        int(mv_locked_cnt or 0),
        str(mv_min_date or ""),
        str(mv_max_date or ""),
        int(p_cnt or 0),
        round(float(p_cost_sum or 0.0), 4),
    )
    cache_key = (wh_key, as_of, bind_id)
    now = time.time()
    with _STOCK_ASOF_LOCK:
        hit = _STOCK_ASOF_CACHE.get(cache_key)
        if hit and hit[0] == fingerprint:
            return hit[2]

    rows = db.execute(
        select(
            StockMovement.product_id, StockMovement.id, StockMovement.move_type,
            StockMovement.quantity_base, StockMovement.amount,
            StockMovement.ref_type, StockMovement.ref_id,
            StockMovement.cost_locked, StockMovement.date, StockMovement.remark,
        )
        .where(StockMovement.date <= as_of)
        .order_by(StockMovement.date, StockMovement.id)
    ).all()
    prod_info: dict[int, tuple[float, str, str]] = {
        int(pid): (float(uc or 0.0), str(pt or "stock"), str(cat or "").strip())
        for pid, uc, pt, cat in db.execute(
            select(Product.id, Product.unit_cost, Product.product_type, Product.category)
        ).all()
    }
    byp: dict[int, list] = defaultdict(list)
    for r in rows:
        byp[r.product_id].append(r)
    value = 0.0
    count = 0
    neg_count = 0
    neg_qty = 0.0
    for pid, moves in byp.items():
        fallback, ptype, pcat = prod_info.get(pid, (0.0, "stock", ""))
        # 人工 / 快递分类不记库存（与 services.recompute_product 一致）
        if pcat in ("人工", "快递"):
            continue
        # 订单商品的按单打包 work 流水只计工作量，不参与 FIFO 库存/价值重放
        if ptype == "order":
            moves = [m for m in moves if m.move_type != "work"]
            if not moves:
                continue
        stock, val, _layers, _base, _out = _fifo_replay(moves, fallback=fallback)
        value += val
        if abs(stock) > 1e-9:
            count += 1
        if stock < 0:
            neg_count += 1
            neg_qty += stock
    result = {
        "stock_value": round(value, 2),
        "product_count": count,
        "negative_count": neg_count,
        "negative_qty": round(neg_qty, 4),
        "negative_value": 0.0,
        "basis": "as_of",
        "as_of": as_of,
    }
    with _STOCK_ASOF_LOCK:
        _STOCK_ASOF_CACHE[cache_key] = (fingerprint, now, result)
        while len(_STOCK_ASOF_CACHE) > _STOCK_ASOF_MAX:
            oldest = min(_STOCK_ASOF_CACHE, key=lambda k: _STOCK_ASOF_CACHE[k][1])
            _STOCK_ASOF_CACHE.pop(oldest, None)
    return result


def _cf_balance_as_of(info: dict, days: list[dict], as_of: str, cf_end: str) -> float:
    """某账号在 as_of（含）的可用余额：优先取当日「结算后结余」。"""
    if not as_of or (cf_end and as_of >= cf_end):
        return round(float(info.get("balance_current") or 0.0), 2)
    rows = [d for d in days if str(d.get("date") or "") <= as_of]
    for d in sorted(rows, key=lambda x: str(x.get("date") or ""), reverse=True):
        if d.get("balance") is not None:
            return round(float(d["balance"]), 2)
    return round(float(info.get("balance_start") or 0.0), 2)


def _ad_prepay_of(dbs: list[Session], date_from: str, as_of: str, wh_key: str,
                  with_ads: bool, account_wh: dict[str, str]) -> dict:
    """广告充值预付余额：直接读 jdfenxi「广告费流水」的账户实际余额。

    数据来源是 jdfenxi 抓的京准通「账户中心 → 财务记录」，不再依赖 ERP 手工登记的
    「广告费充值」。单仓按「店铺账号 → 分仓」对照表分摊；全仓直接合计。
    """
    ad = {
        "recharged_total": None,
        "recharged_period": None,
        "spent_total": None,
        "balance": None,
        "balance_current": None,
        "ok": False,
        "warnings": [],
        "by_account": [],
        "unmapped_accounts": [],
        "missing_accounts": [],
        "scope": "all" if wh_key == ALL_WH else "warehouse",
        "source": "jdfenxi_cashflow",
        "cashflow_range": None,
        "as_of": as_of,
    }
    if not with_ads:
        return ad
    if wh_key != ALL_WH and not account_wh:
        ad["warnings"].append(
            "未配置「店铺账号 → 分仓」对照表（backend/data/ad_account_wh.json），"
            "本仓广告预付余额不计算"
        )
        return ad

    try:
        from .adprofit import _load_accounts, ad_cashflow_snapshot
        snap = ad_cashflow_snapshot()
    except Exception as exc:  # noqa: BLE001
        ad["warnings"].append(f"读取 jdfenxi 广告费流水失败：{exc}")
        return ad
    if not snap.get("ok"):
        ad["warnings"].append(str(snap.get("error") or "jdfenxi 广告费流水读取失败"))
        return ad

    cf_start, cf_end = str(snap.get("range_start") or ""), str(snap.get("range_end") or "")
    ad["cashflow_range"] = {"start": cf_start, "end": cf_end}
    if date_from and cf_start and date_from < cf_start:
        ad["warnings"].append(
            f"jdfenxi 广告费流水只覆盖 {cf_start} 起；{date_from}~{cf_start} 的充值/消费未计入区间合计"
        )
    if as_of and cf_end and as_of > cf_end:
        ad["warnings"].append(
            f"jdfenxi 广告费流水截至 {cf_end}；余额取最新可用余额，区间合计只统计到 {cf_end}"
        )
    if as_of and cf_start and as_of < cf_start:
        ad["warnings"].append(
            f"所选截止日 {as_of} 早于广告费流水起始日 {cf_start}，余额按流水起始日余额估算"
        )

    try:
        accounts = _load_accounts(False)
    except Exception:  # noqa: BLE001
        accounts = []
    if not accounts:
        ad["warnings"].append("读不到 jdfenxi 店铺账号列表，广告预付余额未计算")
        return ad

    selected: list[tuple[str, str, str]] = []
    for a in accounts:
        key = str(a.get("key") or "")
        if not key:
            continue
        label = str(a.get("label") or key)
        target = account_wh.get(key) or ""
        if wh_key != ALL_WH and target != wh_key:
            if not target:
                ad["unmapped_accounts"].append(label)
            continue
        selected.append((key, label, target))

    recharge_total = spend_total = balance_asof = balance_current = 0.0
    by_account: list[dict] = []
    for key, label, target in selected:
        info = (snap.get("accounts") or {}).get(label)
        if not info:
            ad["missing_accounts"].append(label)
            continue
        days = (snap.get("daily") or {}).get(label) or []
        period_recharge = round(sum(
            float(d.get("recharge") or 0) for d in days
            if (not date_from or str(d.get("date")) >= date_from) and str(d.get("date")) <= as_of
        ), 2)
        period_spend = round(sum(
            float(d.get("spend") or 0) for d in days
            if (not date_from or str(d.get("date")) >= date_from) and str(d.get("date")) <= as_of
        ), 2)
        bal_asof = _cf_balance_as_of(info, days, as_of, cf_end)
        bal_current = round(float(info.get("balance_current") or 0.0), 2)
        recharge_total += period_recharge
        spend_total += period_spend
        balance_asof += bal_asof
        balance_current += bal_current
        by_account.append({
            "key": key,
            "label": label,
            "warehouse": target,
            "recharge": period_recharge,
            "spend": period_spend,
            "balance": bal_asof,
            "balance_current": bal_current,
        })

    if ad["missing_accounts"]:
        ad["warnings"].append(
            "以下账号在 jdfenxi 广告费流水里没有数据（按 0 计）："
            + "、".join(ad["missing_accounts"])
        )
    if ad["unmapped_accounts"]:
        ad["warnings"].append(
            "以下账号没有「店铺 → 分仓」映射，未计入本仓："
            + "、".join(sorted(set(ad["unmapped_accounts"])))
        )

    ad.update({
        "recharged_total": round(recharge_total, 2),
        "recharged_period": round(recharge_total, 2),
        "spent_total": round(spend_total, 2),
        "balance": round(balance_asof, 2),
        "balance_current": round(balance_current, 2),
        "by_account": sorted(by_account, key=lambda x: -float(x["balance"])),
        "ok": True,
    })
    return ad


def _balances_one(db: Session, wh_key: str, date_from: str, as_of: str,
                  with_ads: bool, account_wh: dict[str, str]) -> dict:
    """单个分仓的余额表：库存 / 往来 / 广告预付 / 盘点差异。"""
    from datetime import date as _date

    # ---- 库存（资产）：as_of 不是今天时按 FIFO 重放到该日 ----
    cur_value = round(float(db.execute(
        select(func.coalesce(func.sum(Product.stock_value), 0.0))
    ).scalar() or 0.0), 2)
    stock = {
        "stock_value": cur_value,
        "stock_value_current": cur_value,
        "product_count": int(db.execute(
            select(func.count()).select_from(Product).where(Product.stock != 0)
        ).scalar() or 0),
        "negative_count": 0,
        "negative_qty": 0.0,
        "negative_value": 0.0,
        "basis": "current",
        "as_of": as_of,
    }
    neg_count, neg_qty, neg_value = db.execute(
        select(func.count(), func.coalesce(func.sum(Product.stock), 0.0),
               func.coalesce(func.sum(Product.stock_value), 0.0))
        .where(Product.stock < 0)
    ).one()
    stock.update({
        "negative_count": int(neg_count or 0),
        "negative_qty": round(float(neg_qty or 0.0), 4),
        "negative_value": round(float(neg_value or 0.0), 2),
    })
    today_iso = _date.today().isoformat()
    is_historical_asof = bool(as_of and as_of < today_iso)
    if is_historical_asof:
        hist = _stock_value_at(db, wh_key, as_of)
        stock.update({
            "stock_value": hist["stock_value"],
            "product_count": hist["product_count"],
            "negative_count": hist["negative_count"],
            "negative_qty": hist["negative_qty"],
            "negative_value": hist["negative_value"],
            "basis": "as_of",
        })

    # ---- 往来（负债 / 应收）----
    # 口径与「待付款账单」完全同源：未结清（待付款 + 部分付款的未付余额）
    from .payables import _collect
    pending = _collect(db)
    payables: dict[str, float] = {}
    receivables: dict[str, float] = {}
    for r in pending:
        bucket = payables if r["direction"] == "out" else receivables
        bucket[r["source"]] = round(bucket.get(r["source"], 0.0) + float(r["amount"] or 0), 2)

    # 代发应付（与 payables.py 的 /payables/dropship 同口径：未结清 DropshipBill 汇总）
    ds_cnt, ds_total = db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(DropshipBill.amount), 0.0),
        ).where(func.coalesce(DropshipBill.pay_status, "unpaid").in_(("unpaid", "partial")))
    ).one()
    ds_cnt = int(ds_cnt or 0)
    ds_total = round(float(ds_total or 0.0), 2)
    business_payables_total = round(sum(payables.values()), 2)
    consolidated_payables_total = round(business_payables_total + ds_total, 2)

    hist_open_warning = "当前往来为实时未结清余额，暂不支持按历史时点精确还原"
    open_item_flags = {
        "basis": "current_open_items",
        "historical_available": False,
        "requested_as_of": as_of,
        "warning": hist_open_warning if is_historical_asof else "",
    }

    # ---- 广告充值预付 ----
    ad = _ad_prepay_of([db], date_from, as_of, wh_key, with_ads, account_wh)

    # ---- 盘点差异（未计入损益）----
    q = select(StockMovement).where(
        StockMovement.move_type == "adjust",
        StockMovement.ref_type == "manual",
    )
    if date_from:
        q = q.where(StockMovement.date >= date_from)
    if as_of:
        q = q.where(StockMovement.date <= as_of)
    gain = loss = 0.0
    gain_n = loss_n = 0
    for m in db.execute(q).scalars():
        amt = float(m.amount or 0.0)
        if float(m.quantity_base or 0.0) >= 0:
            gain += amt
            gain_n += 1
        else:
            loss += amt
            loss_n += 1
    booked = round(float(db.execute(
        select(func.coalesce(func.sum(OtherExpense.amount), 0.0))
        .where(OtherExpense.category == "库存损耗")
    ).scalar() or 0.0), 2)

    meta_warnings: list[dict] = []
    if is_historical_asof:
        meta_warnings.append({
            "code": "HISTORICAL_OPEN_ITEMS_UNAVAILABLE",
            "severity": "warning",
            "message": hist_open_warning,
        })
    for w_msg in (ad.get("warnings") or []):
        meta_warnings.append({
            "code": "AD_PREPAY_WARNING",
            "severity": "warning",
            "message": str(w_msg),
        })

    return {
        "ok": True,
        "as_of": as_of,
        "range": {"date_from": date_from, "date_to": as_of},
        "warehouse": {"key": wh_key, "name": current_warehouse_name(wh_key)},
        "is_all": False,
        "inventory": stock,
        "payables": {
            "total": business_payables_total,
            "business_total": business_payables_total,
            "dropship_total": ds_total,
            "dropship_count": ds_cnt,
            "consolidated_total": consolidated_payables_total,
            "by_source": dict(sorted(payables.items(), key=lambda kv: -kv[1])),
            **open_item_flags,
        },
        "dropship_payables": {
            "total": ds_total,
            "count": ds_cnt,
            **open_item_flags,
        },
        "receivables": {
            "total": round(sum(receivables.values()), 2),
            "by_source": dict(sorted(receivables.items(), key=lambda kv: -kv[1])),
            **open_item_flags,
        },
        "ad_prepay": ad,
        "count_diff": {
            "gain_value": round(gain, 2),
            "gain_lines": gain_n,
            "loss_value": round(loss, 2),
            "loss_lines": loss_n,
            "net_value": round(gain - loss, 2),
            "booked_expense": booked,
        },
        "meta": build_report_meta(
            basis="balances_as_of" if is_historical_asof else "balances_current",
            date_basis="as_of_date",
            warehouse_scope=wh_key,
            includes_hq=False,
            data_version=get_finance_version(wh_key),
            expected_warehouses=1,
            loaded_warehouses=1,
            failed_warehouses=[],
            warnings=meta_warnings,
        ),
    }


def _balances_all(date_from: str, as_of: str, with_ads: bool) -> dict:
    """全仓余额表：逐仓算完再合计；广告预付在全仓口径下按全部门店汇总。"""
    from datetime import date as _date
    from .adprofit import load_account_warehouses

    account_wh = load_account_warehouses()
    parts: list[dict] = []
    sessions: list[tuple[str, Session]] = []
    errors: list[str] = []
    failed_warehouses: list[dict] = []
    try:
        for w in get_warehouses():
            key = str(w.get("key") or "")
            wname = str(w.get("name") or key)
            if not key:
                continue
            try:
                sessions.append((key, get_sessionmaker(key)()))
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{wname} 打开失败：{exc}"
                errors.append(err_msg)
                failed_warehouses.append({"key": key, "name": wname, "error": err_msg})
        for key, session in sessions:
            try:
                parts.append(_balances_one(session, key, date_from, as_of, with_ads, account_wh))
            except Exception as exc:  # noqa: BLE001 - 单个仓坏了不拖垮全仓
                wname = current_warehouse_name(key)
                err_msg = f"{wname} 余额计算失败：{exc}"
                errors.append(err_msg)
                failed_warehouses.append({"key": key, "name": wname, "error": err_msg})
        ad = _ad_prepay_of([s for _, s in sessions], date_from, as_of,
                           ALL_WH, with_ads, account_wh)
    finally:
        for _key, session in sessions:
            session.close()

    def _sum(field: str, sub: str) -> float:
        return round(sum(float(p.get(field, {}).get(sub, 0.0) or 0.0) for p in parts), 2)

    payables: dict[str, float] = {}
    receivables: dict[str, float] = {}
    for p in parts:
        for src, amt in (p["payables"].get("by_source") or {}).items():
            payables[src] = round(payables.get(src, 0.0) + float(amt or 0), 2)
        for src, amt in (p["receivables"].get("by_source") or {}).items():
            receivables[src] = round(receivables.get(src, 0.0) + float(amt or 0), 2)

    business_payables_total = round(sum(payables.values()), 2)
    ds_total = round(sum(float((p.get("dropship_payables") or {}).get("total") or 0.0) for p in parts), 2)
    ds_cnt = int(sum(int((p.get("dropship_payables") or {}).get("count") or 0) for p in parts))
    consolidated_payables_total = round(business_payables_total + ds_total, 2)

    is_historical_asof = bool(as_of and as_of < _date.today().isoformat())
    hist_open_warning = "当前往来为实时未结清余额，暂不支持按历史时点精确还原"
    open_item_flags = {
        "basis": "current_open_items",
        "historical_available": False,
        "requested_as_of": as_of,
        "warning": hist_open_warning if is_historical_asof else "",
    }

    want_asof = any(p["inventory"].get("basis") == "as_of" for p in parts) or is_historical_asof
    inventory = {
        "stock_value": _sum("inventory", "stock_value"),
        "stock_value_current": _sum("inventory", "stock_value_current"),
        "product_count": int(sum(int(p["inventory"].get("product_count") or 0) for p in parts)),
        "negative_count": int(sum(int(p["inventory"].get("negative_count") or 0) for p in parts)),
        "negative_qty": round(sum(float(p["inventory"].get("negative_qty") or 0) for p in parts), 4),
        "negative_value": round(sum(float(p["inventory"].get("negative_value") or 0) for p in parts), 2),
        "basis": "as_of" if want_asof else "current",
        "as_of": as_of,
    }
    count_diff = {
        "gain_value": _sum("count_diff", "gain_value"),
        "gain_lines": int(sum(int(p["count_diff"].get("gain_lines") or 0) for p in parts)),
        "loss_value": _sum("count_diff", "loss_value"),
        "loss_lines": int(sum(int(p["count_diff"].get("loss_lines") or 0) for p in parts)),
        "net_value": _sum("count_diff", "net_value"),
        "booked_expense": _sum("count_diff", "booked_expense"),
    }
    warnings = list(ad.get("warnings") or []) + errors
    meta_warnings: list[dict] = []
    if is_historical_asof:
        meta_warnings.append({
            "code": "HISTORICAL_OPEN_ITEMS_UNAVAILABLE",
            "severity": "warning",
            "message": hist_open_warning,
        })
    for w_msg in (ad.get("warnings") or []):
        meta_warnings.append({
            "code": "AD_PREPAY_WARNING",
            "severity": "warning",
            "message": str(w_msg),
        })

    return {
        "ok": True,
        "as_of": as_of,
        "range": {"date_from": date_from, "date_to": as_of},
        "warehouse": {"key": ALL_WH, "name": "全仓合计"},
        "is_all": True,
        "warehouse_count": len(parts),
        "failed": failed_warehouses,
        "inventory": inventory,
        "payables": {
            "total": business_payables_total,
            "business_total": business_payables_total,
            "dropship_total": ds_total,
            "dropship_count": ds_cnt,
            "consolidated_total": consolidated_payables_total,
            "by_source": dict(sorted(payables.items(), key=lambda kv: -kv[1])),
            **open_item_flags,
        },
        "dropship_payables": {
            "total": ds_total,
            "count": ds_cnt,
            **open_item_flags,
        },
        "receivables": {
            "total": round(sum(receivables.values()), 2),
            "by_source": dict(sorted(receivables.items(), key=lambda kv: -kv[1])),
            **open_item_flags,
        },
        "ad_prepay": ad,
        "count_diff": count_diff,
        "warehouses": [
            {
                "key": p["warehouse"]["key"],
                "name": p["warehouse"]["name"],
                "inventory": p["inventory"],
                "payables_total": p["payables"]["total"],
                "dropship_payables_total": (p.get("dropship_payables") or {}).get("total", 0.0),
                "payables_consolidated_total": p["payables"]["consolidated_total"],
                "receivables_total": p["receivables"]["total"],
                "count_diff": p["count_diff"],
                "ad_prepay": p["ad_prepay"],
            }
            for p in parts
        ],
        "warnings": warnings,
        "meta": build_report_meta(
            basis="balances_as_of" if is_historical_asof else "balances_current",
            date_basis="as_of_date",
            warehouse_scope=ALL_WH,
            includes_hq=False,
            data_version=get_finance_version(ALL_WH),
            expected_warehouses=len(parts) + len(failed_warehouses),
            loaded_warehouses=len(parts),
            failed_warehouses=failed_warehouses,
            warnings=meta_warnings,
        ),
    }


@router.get("/report/balances")
def balances(
    date_from: str = "",
    date_to: str = "",
    wh: str = "",              # 空=本登录会话分仓；all=全仓合计
    with_ads: int = 1,         # 1 = 读挂载服务的广告花费缓存，算「广告充值预付余额」
    db: Session = Depends(get_db_wh),
    user: User = Depends(get_current_user),
):
    """余额表：截至 date_to（含）还剩什么资产 / 欠多少往来 / 预付还剩多少。

    与「损益」彻底分开：损益只回答「这段时间赚没赚」，余额回答「钱和货现在在哪」。
    - 库存：截至日期末的结存价值（按 FIFO 流水重放，历史区间不会拿今天的库存冒充）
    - 往来：复用「待付款账单」的未结清口径（采购 / 入仓 / 代发 / 其他收支 / 出库回款）
    - 广告：充值记为预付资产，实际消耗读挂载服务花费缓存；单仓按店铺→分仓对照表分摊
    - 盘点：区间内的盘盈入账价值与盘亏成本，并明确「未计入损益」
    - 全仓（wh=all）：逐仓汇总，并返回各分仓明细
    """
    from datetime import date as _date

    as_of = date_to or _date.today().isoformat()
    wh_key = ALL_WH if wh == ALL_WH else resolve_key(wh)
    key = ("balances", wh_key, date_from, as_of, int(with_ads))

    def _compute() -> dict:
        if wh_key == ALL_WH:
            return _balances_all(date_from, as_of, bool(with_ads))
        from .adprofit import load_account_warehouses
        return _balances_one(db, wh_key, date_from, as_of, bool(with_ads),
                             load_account_warehouses())

    return _heavy_cached(key, _compute, warehouse_key=wh_key)


# ---------------- 现金流量表（实收实付） ----------------
# 口径：只认真金白银已经收/付的记录（付款状态 paid；有 paid_at 按 paid_at 落到现金流日期，
# 没有则用单据日期）。采购/代发/广告充值/费用都算经营流出，销售回款与入仓结算回款算经营流入。
# 文档联动自动生成的镜像流水（入库金额调整/运费、出库金额调整）已包含在单据实付/实收里，不再重复计。
def _cash_date(model):
    return func.coalesce(func.nullif(model.paid_at, ""), model.date)


def _cash_paid(model):
    return func.coalesce(model.pay_status, "paid").in_(("paid",))


def _cash_range(model, start: str, end: str):
    conds = [_cash_date(model) <= end]
    if start:
        conds.append(_cash_date(model) >= start)
    return conds


def _cash_components(db: Session, start: str, end: str) -> dict:
    """区间内各项实收/实付明细（不含非现金的镜像/损耗记录）。"""
    sales = db.execute(
        select(func.coalesce(func.sum(
            Outbound.total_amount + Outbound.adjust_amount + Outbound.settle_income), 0.0))
        .where(_cash_paid(Outbound), *_cash_range(Outbound, start, end),
               func.coalesce(Outbound.is_return, 0) == 0)
    ).scalar()
    refunds = db.execute(
        select(func.coalesce(func.sum(
            Outbound.total_amount + Outbound.adjust_amount + Outbound.settle_income), 0.0))
        .where(_cash_paid(Outbound), *_cash_range(Outbound, start, end),
               func.coalesce(Outbound.is_return, 0) == 1)
    ).scalar()
    warehouse_in = db.execute(
        select(func.coalesce(func.sum(WarehouseIn.amount), 0.0))
        .where(_cash_paid(WarehouseIn), *_cash_range(WarehouseIn, start, end))
    ).scalar()

    status = func.coalesce(Inbound.pay_status, "paid")
    inb_amt = case(
        (status == "partial", Inbound.paid_amount),
        (status == "paid", Inbound.total_amount + Inbound.adjust_amount
         + Inbound.freight + Inbound.handling + Inbound.fee),
        else_=0.0,
    )
    purchase = db.execute(
        select(func.coalesce(func.sum(inb_amt), 0.0))
        .where(status.in_(("paid", "partial")), *_cash_range(Inbound, start, end))
    ).scalar()
    dropship = db.execute(
        select(func.coalesce(func.sum(DropshipBill.amount), 0.0))
        .where(_cash_paid(DropshipBill), *_cash_range(DropshipBill, start, end))
    ).scalar()

    manual_ref = func.coalesce(OtherExpense.ref_type, "")
    manual = db.execute(
        select(func.coalesce(func.sum(OtherExpense.amount), 0.0))
        .where(manual_ref == "", _cash_paid(OtherExpense), *_cash_range(OtherExpense, start, end))
    ).scalar()
    ad_prepay = db.execute(
        select(func.coalesce(func.sum(OtherExpense.amount), 0.0))
        .where(manual_ref == "",
               OtherExpense.category.like(f"{AD_PREPAID_CATEGORY}%"),
               _cash_paid(OtherExpense), *_cash_range(OtherExpense, start, end))
    ).scalar()
    comp = db.execute(
        select(func.coalesce(func.sum(OtherExpense.amount), 0.0))
        .where(func.coalesce(OtherExpense.ref_type, "") == "inbound_comp",
               _cash_paid(OtherExpense), *_cash_range(OtherExpense, start, end))
    ).scalar()

    fr = db.execute(
        select(FinanceRecord.type, FinanceRecord.ref_type, FinanceRecord.category,
               func.coalesce(func.sum(FinanceRecord.amount), 0.0))
        .where(_cash_paid(FinanceRecord), *_cash_range(FinanceRecord, start, end))
        .group_by(FinanceRecord.type, FinanceRecord.ref_type, FinanceRecord.category)
    ).all()
    manual_income = sum(float(a or 0) for t, rt, _c, a in fr if t == "income" and rt == "manual")
    manual_expense = sum(float(a or 0) for t, rt, _c, a in fr if t == "expense" and rt == "manual")
    # 出库带出来的打包人工费：这是实付给打包方的钱；销售/关联结算流水已含在单据实收里，不能重复
    pack_fee = sum(float(a or 0) for t, rt, c, a in fr
                   if t == "expense" and rt == "outbound" and c == "人工打包费")

    return {
        "sales": float(sales or 0),
        "refunds": float(refunds or 0),
        "warehouse_in": float(warehouse_in or 0),
        "purchase": float(purchase or 0),
        "dropship": float(dropship or 0),
        "manual_oe": float(manual or 0),
        "ad_prepay": float(ad_prepay or 0),
        "comp": float(comp or 0),
        "manual_income": float(manual_income or 0),
        "manual_expense": float(manual_expense or 0),
        "pack_fee": float(pack_fee or 0),
    }


def _cash_summary(c: dict) -> dict:
    """把明细归成「流入 / 流出 / 净额」，并保持正负号（负数即反向现金流）。"""
    ad = c["ad_prepay"]
    other_manual = c["manual_oe"] - ad
    other_in = max(-other_manual, 0.0) + max(-c["comp"], 0.0) + max(-ad, 0.0)
    other_out = max(other_manual, 0.0) + max(c["comp"], 0.0)

    inflow = {
        "sales": round(c["sales"] + c["refunds"], 2),   # 销售回款（退货退款已净掉）
        "warehouse_in": round(c["warehouse_in"], 2),    # 入仓结算回款（京东付给我们）
        "manual_income": round(c["manual_income"], 2),
        "other_income": round(other_in, 2),
    }
    inflow["total"] = round(sum(inflow.values()), 2)
    outflow = {
        "purchase": round(c["purchase"], 2),
        "dropship": round(c["dropship"], 2),
        "ad_prepay": round(max(ad, 0.0), 2),
        "other_expense": round(other_out, 2),
        "pack_fee": round(c["pack_fee"], 2),
        "manual_expense": round(c["manual_expense"], 2),
    }
    outflow["total"] = round(sum(outflow.values()), 2)
    return {
        "inflow": inflow,
        "outflow": outflow,
        "net": round(inflow["total"] - outflow["total"], 2),
    }


def _cashflow_one(db: Session, wh_key: str, date_from: str, date_to: str) -> dict:
    from datetime import date as _date, timedelta

    end = date_to or _date.today().isoformat()
    bind_url = str(getattr(db.get_bind(), "url", "") or "")
    can_snap = bind_url.startswith("sqlite:///") and ":memory:" not in bind_url
    period_comp = None
    opening_comp = None
    if can_snap:
        try:
            from ..finance.snapshot import read_cash_range

            period_comp = read_cash_range(wh_key, date_from, end)
            if date_from and period_comp is not None:
                before = (_date.fromisoformat(date_from) - timedelta(days=1)).isoformat()
                opening_comp = read_cash_range(wh_key, "", before)
        except Exception:
            period_comp = None
            opening_comp = None
    if period_comp is None:
        period_comp = _cash_components(db, date_from, end)
    period = _cash_summary(period_comp)
    opening = 0.0
    if date_from:
        before = (_date.fromisoformat(date_from) - timedelta(days=1)).isoformat()
        opening = _cash_summary(opening_comp if opening_comp is not None else _cash_components(db, "", before))["net"]
    return {
        "ok": True,
        "warehouse": {"key": wh_key, "name": current_warehouse_name(wh_key)},
        **period,
        "opening_cash": round(opening, 2),
        "closing_cash": round(opening + period["net"], 2),
        "range": {"date_from": date_from, "date_to": end},
        "meta": build_report_meta(
            basis="cashflow_direct",
            date_basis="payment_date",
            warehouse_scope=wh_key,
            includes_hq=False,
            data_version=get_finance_version(wh_key),
            expected_warehouses=1,
            loaded_warehouses=1,
            failed_warehouses=[],
            warnings=[],
        ),
    }


def _cashflow_all(date_from: str, date_to: str) -> dict:
    from datetime import date as _date

    end = date_to or _date.today().isoformat()
    parts: list[dict] = []
    sessions: list[tuple[str, Session]] = []
    errors: list[str] = []
    failed_warehouses: list[dict] = []
    try:
        for w in get_warehouses():
            key = str(w.get("key") or "")
            wname = str(w.get("name") or key)
            if not key:
                continue
            try:
                sessions.append((key, get_sessionmaker(key)()))
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{wname} 打开失败：{exc}"
                errors.append(err_msg)
                failed_warehouses.append({"key": key, "name": wname, "error": err_msg})
        for key, session in sessions:
            try:
                parts.append(_cashflow_one(session, key, date_from, end))
            except Exception as exc:  # noqa: BLE001
                wname = current_warehouse_name(key)
                err_msg = f"{wname} 现金流计算失败：{exc}"
                errors.append(err_msg)
                failed_warehouses.append({"key": key, "name": wname, "error": err_msg})
    finally:
        for _k, session in sessions:
            session.close()

    def _sum(field: str, sub: str) -> float:
        return round(sum(float(p.get(field, {}).get(sub, 0.0) or 0.0) for p in parts), 2)

    inflow = {
        "sales": _sum("inflow", "sales"),
        "warehouse_in": _sum("inflow", "warehouse_in"),
        "manual_income": _sum("inflow", "manual_income"),
        "other_income": _sum("inflow", "other_income"),
    }
    inflow["total"] = round(sum(inflow.values()), 2)
    outflow = {
        "purchase": _sum("outflow", "purchase"),
        "dropship": _sum("outflow", "dropship"),
        "ad_prepay": _sum("outflow", "ad_prepay"),
        "other_expense": _sum("outflow", "other_expense"),
        "pack_fee": _sum("outflow", "pack_fee"),
        "manual_expense": _sum("outflow", "manual_expense"),
    }
    outflow["total"] = round(sum(outflow.values()), 2)
    return {
        "ok": True,
        "is_all": True,
        "warehouse": {"key": ALL_WH, "name": "全仓合计"},
        "warehouse_count": len(parts),
        "failed": failed_warehouses,
        "range": {"date_from": date_from, "date_to": end},
        "inflow": inflow,
        "outflow": outflow,
        "net": round(inflow["total"] - outflow["total"], 2),
        "opening_cash": round(sum(float(p["opening_cash"]) for p in parts), 2),
        "closing_cash": round(sum(float(p["closing_cash"]) for p in parts), 2),
        "warehouses": [
            {
                "key": p["warehouse"]["key"],
                "name": p["warehouse"]["name"],
                "net": p["net"],
                "opening_cash": p["opening_cash"],
                "closing_cash": p["closing_cash"],
            }
            for p in parts
        ],
        "warnings": errors,
        "meta": build_report_meta(
            basis="cashflow_direct",
            date_basis="payment_date",
            warehouse_scope=ALL_WH,
            includes_hq=False,
            data_version=get_finance_version(ALL_WH),
            expected_warehouses=len(parts) + len(failed_warehouses),
            loaded_warehouses=len(parts),
            failed_warehouses=failed_warehouses,
            warnings=[],
        ),
    }


@router.get("/report/cashflow")
def cashflow(
    date_from: str = "",
    date_to: str = "",
    wh: str = "",
    db: Session = Depends(get_db_wh),
    user: User = Depends(get_current_user),
):
    """现金流量表（直接法·实收实付）：经营流入 / 经营流出 / 净现金流 / 期初期末账面现金。"""
    from datetime import date as _date

    end = date_to or _date.today().isoformat()
    wh_key = ALL_WH if wh == ALL_WH else resolve_key(wh)
    key = ("cashflow", wh_key, date_from, end)

    def _compute() -> dict:
        if wh_key == ALL_WH:
            return _cashflow_all(date_from, end)
        return _cashflow_one(db, wh_key, date_from, end)

    return _heavy_cached(key, _compute, gate=_FIN_GATE, warehouse_key=wh_key)


def _inbound_landed(i) -> float:
    """入库实际支出 = 货款 + 运费 + 装卸费 + 手续费（这几项已计入批次成本，故期间费用不重复扣）。

    部分付款时只算已经付掉的那部分：已付金额按应付合计（含调整/运费/装卸/手续费）记，
    这里按「货款 + 运费 + 装卸 + 手续费」封顶（金额调整另走「其他收支」，不计入采购桶）。
    """
    landed = round((i.total_amount or 0.0) + (getattr(i, "freight", 0.0) or 0.0) + (getattr(i, "handling", 0.0) or 0.0)
                   + (getattr(i, "fee", 0.0) or 0.0), 2)
    if (getattr(i, "pay_status", PAID) or PAID) == "partial":
        return round(max(0.0, min(getattr(i, "paid_amount", 0.0) or 0.0, landed)), 2)
    return landed


def _inbound_due(i) -> float:
    """入库单应付合计 = 货款 + 金额调整 + 运费 + 装卸 + 手续费（与「待付款账单」页的应付口径一致）。"""
    return round((i.total_amount or 0.0) + (getattr(i, "adjust_amount", 0.0) or 0.0)
                 + (getattr(i, "freight", 0.0) or 0.0) + (getattr(i, "handling", 0.0) or 0.0)
                 + (getattr(i, "fee", 0.0) or 0.0), 2)


def _inbound_unpaid(i) -> float:
    """还没付的余额（报表「待付款」口径）：部分付款 = 应付合计 - 已付；待付款沿用原口径（货款）。"""
    if (getattr(i, "pay_status", PAID) or PAID) == "partial":
        return round(max(_inbound_due(i) - (getattr(i, "paid_amount", 0.0) or 0.0), 0.0), 2)
    return round(i.total_amount or 0.0, 2)


def _summary_of(db: Session, date_from: str, date_to: str, key: str, exclude_other: bool = False,
                split_shop: set[int] | None = None, exclude_brush: bool = False,
                price_split_ids: set[int] | None = None, price_code_fn=None) -> dict:
    """单个分仓的经营汇总（「单仓总览」各分区的数据源）。

    exclude_other=True 时不计入「其他收支」（other_expenses 表）：期间费用只剩手工记账支出，
    净利润即「只看商品售卖」的利润；被排除的金额仍以 excluded_other_expense 返回，供前端提示。

    split_shop：需要按**店铺**拆行的商品 id 集合（多端商品 / 多店铺多编码）。
    传入后这些商品的 by_product 行会多一个 ``shop`` 维度（店铺名 = 出库单的 customer），
    让对外成本表能把销量算到各店铺各自的 SKU 上；报表自己不传它，行数与口径完全不变。
    """
    def scope(model):
        q = select(model)
        if date_from:
            q = q.where(model.date >= date_from)
        if date_to:
            q = q.where(model.date <= date_to)
        return q

    # 出库单只取用到的那几列（见 OUTBOUND_COLS），不再整行实例化 ORM 对象。
    # 「待付款」的单据不进报表：先拆出来，单独汇总给报表页提示（在「待付款账单」点「已支付」后转入报表）
    ob_q = select(*OUTBOUND_COLS)
    if date_from:
        ob_q = ob_q.where(Outbound.date >= date_from)
    if date_to:
        ob_q = ob_q.where(Outbound.date <= date_to)
    outbounds, unpaid_outbounds = _split_paid(list(db.execute(ob_q)))
    # 采购明细要显示商品名，预载 product 避免逐条懒加载
    inbounds, unpaid_inbounds = _split_paid(
        list(db.execute(scope(Inbound).options(selectinload(Inbound.product))).scalars())
    )
    # 部分付款：已付的那部分算进报表（_inbound_landed 按 paid_amount 计），
    # 没付的余额仍算「待付款」（跟着 unpaid_inbounds 一起进 pending）
    partial_inbounds = [i for i in inbounds if (getattr(i, "pay_status", PAID) or PAID) == "partial"]
    # 流水只取两类行：支出桶要 type=expense，待收/待付桶要 ref_type=manual。
    # 每张出库单都会自动产一条「销售收入」流水（wh01 本月 3.3 万行），本函数一处都不读它，
    # 在 SQL 侧就滤掉：3.3 万个 ORM 对象 → 493 个。
    # 只取汇总用到的列：全月 1.6 万条整行 ORM 实例化是这里的一笔明显开销
    # （列查询返回 Row，下游 f.type / f.amount / f.date 等属性访问用法不变）。
    fin_q = select(
        FinanceRecord.type, FinanceRecord.category, FinanceRecord.amount,
        FinanceRecord.ref_type, FinanceRecord.pay_status,
        FinanceRecord.date, FinanceRecord.operator, FinanceRecord.remark,
    ).where(
        or_(FinanceRecord.type == "expense", FinanceRecord.ref_type == "manual")
    )
    finances, unpaid_finances = _split_paid(
        list(db.execute(_date_filter(fin_q, date_from, date_to)))
    )
    others, unpaid_others = _split_paid(list(db.execute(scope(OtherExpense)).scalars()))
    # 期间费用口径（others → other_raw/other_fees/支出分区/excluded_other_expense）剔掉两类：
    # 入库「运费/装卸费」镜像行已计入批次到岸成本（FIFO 结转随销量扣减，体现在该品毛利上）；
    # 「广告费充值」是充进京准通的预付款，广告费在「广告利润」页按 CPS + 京准通实际消耗扣。
    # 待付款口径（unpaid_others → _pending_stats）保留，与「待付款账单」页的应付金额一致。
    others, ad_prepay_total = _reportable_other_expenses(others)

    # 入仓（入仓品卖到京东那条线）：与出库同属销售渠道，收入/成本一并计入本报表口径，
    # 这样「商品销售明细」里入仓品能作为单独的行列出，且明细合计 = 汇总。
    # 口径：收入 = 入仓收入（已扣入仓品扣点）；成本 = 商品成本 + 运费 + 随货包材。
    warehouse_ins, unpaid_warehouse_ins = _split_paid(list(db.execute(scope(WarehouseIn)).scalars()))
    wi_revenue = round(sum(w.amount or 0.0 for w in warehouse_ins), 2)
    wi_goods = round(sum(w.cogs or 0.0 for w in warehouse_ins), 2)
    wi_freight = round(sum(w.freight_total or 0.0 for w in warehouse_ins), 2)
    wi_pack = round(sum(w.pack_cost or 0.0 for w in warehouse_ins), 2)
    # 固定成本（每袋打包费/难量化包材）：新记录才有快照，老记录 0 → 历史数据口径不变
    wi_fixed = round(sum(getattr(w, "fixed_total", 0.0) or 0.0 for w in warehouse_ins), 2)
    wi_cogs = round(wi_goods + wi_freight + wi_pack + wi_fixed, 2)

    # 收入 = 销售收入 + 客户代收的关联结算（包材/人工/快递费）：与出库单「实收金额」同口径
    # 注意：以下 5 个指标原来各写了一个生成器 sum（出库单动辄 3~5 万行，等于把整月单据走 5 遍），
    # 这里合并成一次遍历；累加顺序与 sum() 完全一致，浮点结果不变。
    ob_revenue = ob_cogs = ob_brush_cost = ob_brush_total = ob_brush_fee = 0.0
    for o in outbounds:
        ob_revenue += (o.total_amount or 0.0) + (o.settle_income or 0.0)
        ob_cogs += o.total_cogs or 0.0
        ob_brush_cost += float(o.brush_cost or 0.0)
        adj = brush_adjust(o)
        if adj:
            ob_brush_total += adj
        ob_brush_fee += brush_fee_of(o)
    revenue = ob_revenue + wi_revenue
    cogs = ob_cogs + wi_cogs
    # 芳谊放单仓刷单结算：刷单成本（我填的）+ 固定费覆盖差；非放单仓订单都是 0。
    # 注意 cogs 里**不**含这笔钱（cogs 仍是商品/包材/快递的结转成本），毛利单独扣它，
    # 这样「商品成本 goods_cogs」不会被刷单成本污染。
    brush_cost = round(ob_brush_cost, 2)
    brush_total = round(ob_brush_total, 2)
    # 其中「快递+包装固定费」：逐单手填（默认 3.6），与刷单成本一起构成刷单单的全部成本
    brush_fee_total = round(ob_brush_fee, 2)
    gross = round(revenue - cogs - brush_total, 2)
    # 期间费用 = 财务流水里手工登记的支出（不含采购支出，采购已计入库存成本）+ 其他收支
    manual_expense = sum(f.amount for f in finances if f.type == "expense" and f.category != "采购支出")
    # 其他收支原始金额始终统计，便于前端提示「已排除多少」；口径关闭时不计入任何支出/净利计算
    other_raw = round(sum(e.amount or 0.0 for e in others), 2)
    others_in = [] if exclude_other else others
    other_total = 0.0 if exclude_other else other_raw
    expense = round(manual_expense + other_total, 2)
    purchase = sum(f.amount for f in finances if f.type == "expense" and f.category == "采购支出")
    # 本期进货 = 货款 + 入库运费/装卸费（与「支出」分区的采购桶、支出合计口径一致）。
    # 数量为 0 的运费单：已并入指定批次成本的（fee_for_id），也按「采购运卸费」计一笔现金流出；
    # 历史未挂批次的（inbound_fee_exp）仍走其他收支期间费用，不在这里重复。
    purchase_db = sum(
        _inbound_landed(i) for i in inbounds
        if abs(float(getattr(i, "quantity_base", 0.0) or 0.0)) > 1e-9
        # 采购退货（负数入库单）也计入 → 本期进货按净额；零数量运费单单独加在下面
    ) + sum(
        _inbound_landed(i) for i in inbounds
        if abs(float(getattr(i, "quantity_base", 0.0) or 0.0)) <= 1e-9
        and getattr(i, "fee_in_cost", False)
    )
    purchase_db = round(purchase_db, 2)
    net = round(gross - expense, 2)
    # 库存总值直接让 SQL 求和：不必把全部商品实例化成 ORM 对象再在 Python 里加
    stock_value = round(float(db.execute(
        select(func.coalesce(func.sum(Product.stock_value), 0.0))
    ).scalar() or 0.0), 2)

    # 商品维度：销售数量/收入/商品成本，并把出库时自动结算的关联成本（人工打包/包材/快递）
    # 归属到具体商品，得到该商品的「总成本 = 商品成本 + 打包人工+耗材 + 快递费」。
    #
    # 归属规则（按现有数据实测口径）：
    #   sale 行的 sale_product_id 恒为 NULL，pack 行的 sale_product_id 才指向它所服务的销售商品。
    #   1) pack 行带 sale_product_id → 直接归到该销售商品；
    #   2) 其余 pack 行（快递费按整单重量计费，无归属）→ 按该单各 sale 行的销售金额占比分摊；
    #      单内只有一条 sale 行时全部归它，与该单口径一致，不会丢账。
    by_product: dict = {}

    def _bucket(pid, spec, dropship, name="", shop="", recovery=False, brush=False, sku_code=""):
        """按「商品 + 规格 + 出库方式（代发/货款回收/刷单）+ 多端商品的店铺/价格档位 SKU」分桶：
        出库明细里代发、货款回收、刷单与正常库存出库各自成行、互不混算，也按规格区分。

        注意：这里**不能**把空规格就地归一成商品名——结算行（owned_rows/_spread）调用时
        拿不到商品名（name 传空），就地归一会让结算行找不到销售行那个桶、关联成本丢失。
        规格归一统一放在输出阶段做（见下方 _merge_by_name）。

        店铺维度只在 split_shop 指定了该商品时生效（多端商品多店铺多编码，对外成本表按店铺拆）；
        sku_code 只在 price_split_ids 指定了价格分档商品时非空；
        其它商品一律 shop=""、sku_code="" 入桶，报表口径与行数完全不变。
        """
        key_shop = shop if (split_shop and pid in split_shop) else ""
        key_sku = sku_code or ""
        spec = _norm_spec(spec)   # 「，合并N件」是订单件数，不算规格差异
        key = (pid, spec, dropship, key_shop, bool(recovery), bool(brush), key_sku)
        d = by_product.get(key)
        if d is not None:
            return d
        # 只有首次入桶才构造 dict：原来用 dict.setdefault(key, {...})，{...} 每次调用都会先
        # 构造一遍（一个月 7 万次调用 × 18 个键），临时对象和 GC 是这里最贵的部分。
        d = {
            "product_id": pid,
            "spec": spec,
            "is_dropship": dropship,
            "is_recovery": bool(recovery),
            "is_brush": bool(brush),
            # 店铺（多端商品才非空）：对外成本表据此把销量算到该店铺的 SKU 上
            "shop": key_shop,
            # 价格分档解析出的目标 SKU（仅 price_split_ids 命中的多端价格分档商品非空）
            "sku_code": key_sku,
            "name": name,
            "code": "",  # 商品编码：订单商品上一般填的是平台 SKU（京东 skuId），对外成本表按它对账
            "unit": "",  # 销量单位（商品的默认单位，如 单 / 袋 / 公斤）
            "srcs": set(),  # 该行的来源集合：手动出库 / 聚水潭出库 / 导入出库 / 入仓
            "qty": 0.0,
            "amount": 0.0,
            "gross_sales": 0.0,
            "cogs": 0.0,  # 兼容旧字段：仅商品本身的结算成本
            "goods_cogs": 0.0,  # 商品本身的先进先出结转成本
            # 本期该商品入库单上的运费/装卸费/手续费（含并入的零数量运费单）：
            # 已计入批次成本、随销量在 goods_cogs 里结转，这里只作展示 memo，不重复扣毛利
            "freight_fee": 0.0,
            "pack_cogs": 0.0,  # 打包人工费 + 包材耗材（= 人工 + 耗材 + 其他，兼容旧字段）
            "labor_cogs": 0.0,  # 打包人工费
            "material_cogs": 0.0,  # 包材 / 耗材
            "other_cogs": 0.0,  # 其他关联结算
            "express_cogs": 0.0,  # 快递运费
            "brush_cogs": 0.0,  # 芳谊放单仓刷单结算（刷单成本 + 固定费覆盖差，按销售金额占比分摊到单内商品）
            # brush_cogs 的两项拆分（同一套占比分摊）：前端成本构成小字要按项展示，
            # 只有合计的话刷单行会「什么都不显示」（见 costSplitText）
            "brush_fee_cogs": 0.0,   # 其中「快递+包装固定费」（逐单手填，默认 3.6/单）
            "brush_cost_cogs": 0.0,  # 其中「刷单成本」（导入确认时手填）
            "settle_income": 0.0,  # 客户代收的关联结算（包材/人工/快递费，按销售金额占比分摊到单内商品）
        }
        by_product[key] = d
        return d

    # ---- 商品维度：交给 SQL 按「单 × 桶」聚合，Python 只做最后合并与分摊 ----
    # 明细动辄两万行，逐行在 Python 里跑是这里最大的开销（实测 0.7 秒，线上放大到几秒）。
    # 归属规则与原来完全一致：关联结算行优先归到本单对应销售商品的桶，
    # 无归属的（没填销售商品 / 指向的商品不在本单）按单内销售金额占比分摊到各桶。
    line_conds = []
    if date_from:
        line_conds.append(Outbound.date >= date_from)
    if date_to:
        line_conds.append(Outbound.date <= date_to)
    paid_out = func.coalesce(Outbound.pay_status, PAID) != "unpaid"
    spec_expr = _spec_norm_expr(OutboundLine.spec)
    dr_expr = func.coalesce(OutboundLine.is_dropship, 0)
    # 货款回收：出库界面「货款回收」建出的出库单，备注统一以「货款回收」开头
    rec_expr = case((func.coalesce(Outbound.remark, "").like("货款回收%"), 1), else_=0)
    # 刷单：出库界面「刷单出库」或被识别为放单仓（如芳谊放单仓）的出库单
    brush_cond_expr = or_(
        brush_adjust_sql(Outbound) != 0,
        *[func.coalesce(Outbound.remark, "").like(f"%{w}%") for w in BRUSH_WAREHOUSES],
    )
    br_expr = case((brush_cond_expr, 1), else_=0)
    pk = aliased(Product)
    # 关联结算行的费用类别（人工/包材/快递/其他）→ 成本字段；口径同 _pack_cost_category_of
    field_expr = case(
        (func.coalesce(OutboundLine.is_labor, 0) == 1, "labor_cogs"),
        *[(func.trim(func.coalesce(pk.category, "")) == c, f) for c, f in PACK_FIELD_OF_CATNAME.items()],
        (func.trim(func.coalesce(pk.name, "")).like("%打包"), "labor_cogs"),
        else_="other_cogs",
    )

    # ① 销售行：按「单 × 商品 × 规格 × 是否代发」聚合
    # exclude_brush=True 时把「刷单单」整体排除在商品维度之外：刷单不出货、商品成本恒为 0，
    # 混进来会把该商品的销量做大、商品成本/成本占比拉低（如「七彩花生1.5斤装」100/125 件是刷单，
    # 商品成本占比看起来只有 2%）。被排除的部分单独汇总在 brush_excluded 里给前端提示。
    brush_conds = [] if not exclude_brush else [~brush_cond_expr]
    use_price_split = bool(price_split_ids and price_code_fn)
    line_key_expr = (
        case((OutboundLine.product_id.in_(price_split_ids), OutboundLine.id), else_=0)
        if use_price_split else literal(0)
    )
    sale_rows = db.execute(
        select(
            OutboundLine.outbound_id.label("oid"),
            OutboundLine.product_id.label("pid"),
            spec_expr.label("spec"),
            dr_expr.label("dr"),
            rec_expr.label("rec"),
            br_expr.label("br"),
            func.count().label("n"),
            func.coalesce(func.sum(OutboundLine.quantity_base), 0).label("qb"),
            func.coalesce(func.sum(OutboundLine.amount), 0).label("amt"),
            func.coalesce(func.sum(func.coalesce(OutboundLine.gross_sales, OutboundLine.amount)), 0).label("gross"),
            func.coalesce(func.sum(OutboundLine.cogs), 0).label("goods"),
            func.max(Product.name).label("pname"),
            func.max(Product.code).label("pcode"),
            func.max(func.coalesce(Product.warehouse_party, "")).label("pwp"),
            # 来源：手动建单（无导入分组）/ 聚水潭导入（备注带「聚水潭」）/ 其他批量导入
            func.max(func.coalesce(Outbound.import_group, "")).label("ig"),
            func.max(case((Outbound.remark.like("%聚水潭%"), 1), else_=0)).label("jst"),
            # 店铺名（= 出库单的客户/店铺）：多端商品按店铺拆行时才用，见 _bucket
            func.trim(func.coalesce(Outbound.customer, "")).label("shop"),
            line_key_expr.label("line_key"),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(OutboundLine.line_type == "sale", *line_conds, paid_out, *brush_conds)
        .group_by(OutboundLine.outbound_id, OutboundLine.product_id, spec_expr, dr_expr,
                  rec_expr, br_expr, func.trim(func.coalesce(Outbound.customer, "")), line_key_expr)
    ).all()

    # ①补 被排除的刷单单据：按单去重汇总（件数/收入/商品成本/刷单成本），供前端单独提示
    brush_excluded = {"orders": 0, "qty": 0.0, "amount": 0.0, "cogs": 0.0, "brush_cost": 0.0}
    if exclude_brush:
        _sub = (
            select(
                Outbound.id.label("oid"),
                func.max(brush_adjust_sql(Outbound)).label("adj"),
                func.coalesce(func.sum(OutboundLine.quantity_base), 0).label("qb"),
                func.coalesce(func.sum(OutboundLine.amount), 0).label("amt"),
                func.coalesce(func.sum(OutboundLine.cogs), 0).label("cogs"),
            )
            .select_from(OutboundLine)
            .join(Outbound, Outbound.id == OutboundLine.outbound_id)
            .where(OutboundLine.line_type == "sale", *line_conds, paid_out,
                   brush_adjust_sql(Outbound) != 0)
            .group_by(Outbound.id)
            .subquery()
        )
        _be = db.execute(
            select(
                func.count(),
                func.coalesce(func.sum(_sub.c.qb), 0),
                func.coalesce(func.sum(_sub.c.amt), 0),
                func.coalesce(func.sum(_sub.c.cogs), 0),
                func.coalesce(func.sum(_sub.c.adj), 0),
            )
        ).one()
        brush_excluded = {
            "orders": int(_be[0] or 0),
            "qty": round(float(_be[1] or 0), 2),
            "amount": round(float(_be[2] or 0), 2),
            "cogs": round(float(_be[3] or 0), 2),
            "brush_cost": round(float(_be[4] or 0), 2),
        }

    # ② 有关联对象的结算行：归到「本单该销售商品所在的桶」
    #    同单同商品只会有一个规格（实测），所以用 MIN(id) 定位那一行即可，不会重复计数。
    #    必须把日期与付款状态条件下推到子查询，否则 SQLite 会全表扫描建库以来的所有历史 sale 行。
    fs_ob = aliased(Outbound)
    fs_conds = []
    if date_from:
        fs_conds.append(fs_ob.date >= date_from)
    if date_to:
        fs_conds.append(fs_ob.date <= date_to)
    fs_paid = func.coalesce(fs_ob.pay_status, PAID) != "unpaid"
    first_sale = (
        select(OutboundLine.outbound_id.label("oid"), OutboundLine.product_id.label("pid"),
               func.min(OutboundLine.id).label("sid"))
        .select_from(OutboundLine)
        .join(fs_ob, fs_ob.id == OutboundLine.outbound_id)
        .where(OutboundLine.line_type == "sale", *fs_conds, fs_paid)
        .group_by(OutboundLine.outbound_id, OutboundLine.product_id)
        .subquery()
    )
    owner = aliased(OutboundLine)
    oid_key_expr = (
        case((owner.product_id.in_(price_split_ids), OutboundLine.outbound_id), else_=0)
        if use_price_split else literal(0)
    )
    owned_rows = db.execute(
        select(
            owner.product_id.label("pid"),
            _spec_norm_expr(owner.spec).label("spec"),
            func.coalesce(owner.is_dropship, 0).label("dr"),
            rec_expr.label("rec"),
            br_expr.label("br"),
            field_expr.label("field"),
            func.coalesce(func.sum(OutboundLine.cogs), 0).label("amt"),
            # 结算成本也要落到「该单店铺」的桶里（多端商品按店铺拆行时才生效）
            func.trim(func.coalesce(Outbound.customer, "")).label("shop"),
            oid_key_expr.label("oid_key"),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(first_sale, and_(first_sale.c.oid == OutboundLine.outbound_id,
                               first_sale.c.pid == OutboundLine.sale_product_id))
        .join(owner, owner.id == first_sale.c.sid)
        .join(pk, pk.id == OutboundLine.product_id, isouter=True)
        .where(OutboundLine.line_type == "pack", *line_conds, paid_out, *brush_conds)
        .group_by(owner.product_id, _spec_norm_expr(owner.spec),
                  func.coalesce(owner.is_dropship, 0), rec_expr, br_expr, field_expr,
                  func.trim(func.coalesce(Outbound.customer, "")), oid_key_expr)
    ).all()

    # ③ 无归属的结算成本：按「单 × 类别」聚合，稍后按销售金额占比分摊
    sl = aliased(OutboundLine)
    has_owner = (
        select(sl.id).where(
            sl.outbound_id == OutboundLine.outbound_id,
            sl.line_type == "sale",
            sl.product_id == OutboundLine.sale_product_id,
        ).exists()
    )
    unowned_rows = db.execute(
        select(
            OutboundLine.outbound_id.label("oid"),
            field_expr.label("field"),
            func.coalesce(func.sum(OutboundLine.cogs), 0).label("amt"),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(pk, pk.id == OutboundLine.product_id, isouter=True)
        .where(OutboundLine.line_type == "pack", *line_conds, paid_out,
               or_(OutboundLine.sale_product_id.is_(None), ~has_owner))
        .group_by(OutboundLine.outbound_id, field_expr)
    ).all()

    # 销量口径：quantity_base 是「基础单位」数量（如 克），而各商品的基础单位不一样
    # （订单小类是「单/袋」，按公斤卖的库存大类是「克」）。直接拿基础数量当销量，
    # 「20 公斤拇指小玉米」就会显示成 20000，看着像 20000 单 —— 这里统一折成「默认单位」并带上单位。
    du_of: dict[int, tuple[str, float]] = {}
    _pids = {r.pid for r in sale_rows if r.pid}
    if _pids:
        for _p in db.execute(select(Product).where(Product.id.in_(_pids))).scalars():
            _du = (_p.default_unit or _p.base_unit or "").strip()
            _f = float((_p.conversions or {}).get(_du) or 1) or 1.0
            du_of[_p.id] = (_du, _f)

    row_skus: list[str] = []
    order_sku_min: dict[tuple[int, int], tuple[int, str]] = {}
    for r in sale_rows:
        du, factor = du_of.get(r.pid or 0, ("", 1.0))
        q_row = float(r.qb or 0.0) / (factor or 1.0)
        sku_c = ""
        if use_price_split and r.pid in price_split_ids:
            gross_row = float(r.gross or 0.0) or float(r.amt or 0.0)
            unit_g = (abs(gross_row) / abs(q_row)) if q_row else None
            sku_c = price_code_fn(r.pid, r.shop or "", unit_g) or ""
            if sku_c:
                ok_key = (r.oid, r.pid)
                lk = int(r.line_key or 0)
                prev = order_sku_min.get(ok_key)
                if prev is None or lk < prev[0]:
                    order_sku_min[ok_key] = (lk, sku_c)
        row_skus.append(sku_c)
        d = _bucket(r.pid, r.spec, bool(r.dr), r.pname or "", r.shop or "", bool(r.rec), bool(r.br), sku_c)
        if r.pname:  # 名称以销售行自身的商品为准（结算行只累加金额，不参与命名）
            d["name"] = r.pname
        if r.pcode:  # 同理带上商品编码（对外成本表按平台 SKU 对账用）
            d["code"] = r.pcode
        d["qty"] += q_row
        if du and not d.get("unit"):
            d["unit"] = du
        # 来源：关联结算（商品资料）里设置了仓储方为「沛沛佳pop」时标「沛沛佳pop」；
        # 否则手动建单没有导入分组 → 手动出库；聚水潭导入的备注里带「聚水潭导入 …」
        if "沛沛佳pop" in (r.pwp or "").lower():
            d["srcs"].add("沛沛佳pop")
        else:
            d["srcs"].add("手动出库" if not (r.ig or "") else ("聚水潭出库" if r.jst else "导入出库"))
        d["amount"] += float(r.amt or 0.0)
        d["gross_sales"] += float(r.gross or 0.0)
        d["goods_cogs"] += float(r.goods or 0.0)
        d["cogs"] += float(r.goods or 0.0)

    for r in owned_rows:
        sku_c = ""
        if use_price_split and r.oid_key:
            got = order_sku_min.get((r.oid_key, r.pid))
            if got is not None:
                sku_c = got[1]
        d = _bucket(r.pid, r.spec, bool(r.dr), "", r.shop or "", bool(r.rec), bool(r.br), sku_c)
        d[r.field] += float(r.amt or 0.0)

    # 分摊无归属的关联成本（按单内销售金额占比；金额为 0 时按销售行数平均）——
    # 与原来逐行分摊等价：同一桶内多行累加后即为「桶金额占比 × 无归属金额」
    per_order: dict[int, list] = {}
    # 每单的分摊基数（销售金额合计 / 销售行数合计）在分桶时顺手累加：
    # 原来每次 _spread 都要对同一单重新 sum 两遍，一单会被分摊 2~4 次（刷单 + 代收 + 无归属），
    # 相当于把整月销售行多扫了 3 遍。
    per_order_base: dict[int, list] = {}
    for r, sku_c in zip(sale_rows, row_skus):
        lst = per_order.get(r.oid)
        amt_x = float(r.amt or 0.0)
        n_x = int(r.n or 0)
        if lst is None:
            per_order[r.oid] = [(r, sku_c)]
            per_order_base[r.oid] = [amt_x, n_x]
        else:
            lst.append((r, sku_c))
            base = per_order_base[r.oid]
            base[0] += amt_x
            base[1] += n_x

    def _spread(oid, field: str, amt: float) -> None:
        """把一单上的整单金额按单内各销售行的销售金额占比分摊（金额为 0 时按行数平均）。"""
        rows_o = per_order.get(oid)
        if not rows_o or not amt:
            return
        base = per_order_base.get(oid) or (0.0, 0)
        tot_amt, tot_n = base[0], base[1]
        for x, sku_c in rows_o:
            share = (float(x.amt or 0.0) / tot_amt) if tot_amt else ((int(x.n or 0) / tot_n) if tot_n else 0.0)
            _bucket(x.pid, x.spec, bool(x.dr), "", x.shop or "", bool(x.rec), bool(x.br), sku_c)[field] += float(amt or 0.0) * share

    for r in unowned_rows:
        _spread(r.oid, r.field, float(r.amt or 0.0))
    # 刷单结算与客户代收的关联结算都按同一套算法归到该单商品上（毛利口径需要）：
    # 合并成一次遍历，且只对非 0 金额调用 _spread（绝大多数单据这两项都是 0）。
    for o in outbounds:
        adj = brush_adjust(o)
        if adj:
            _spread(o.id, "brush_cogs", adj)
            # 同一单按同一套占比再拆一次：两项之和恰好等于 brush_cogs
            # （adj = brush_cost + brush_fee_of(o) − brush_auto_fee）
            _fee_part = brush_fee_of(o) - float(getattr(o, "brush_auto_fee", 0) or 0)
            if _fee_part:
                _spread(o.id, "brush_fee_cogs", _fee_part)
            _cost_part = float(getattr(o, "brush_cost", 0) or 0)
            if _cost_part:
                _spread(o.id, "brush_cost_cogs", _cost_part)
        settle_in = float(o.settle_income or 0.0)
        if settle_in:
            _spread(o.id, "settle_income", settle_in)

    # ---- 重量（净重 kg）：与出库结算快递费同一口径 ----
    # 由该销售行实际扣减的库存流水反推：重量类库存商品（基础单位 克）按 扣减量 ÷ 1000；
    # 计数类按 扣减量 ÷ 默认单位换算系数 × 该商品单件净重；没有扣减流水（代发 / 没扣库存）时
    # 回退用订单商品自身的单件净重折算 —— 就是 services.deduction_net_weight_kg / line_weight_kg。
    # 已用「快递费(自动)行的 spec = 整单净重 + 0.1kg 箱重」抽样 200 单做过校验，100% 一致。
    sm = aliased(Product)   # 被扣减的库存商品
    op = aliased(Product)   # 订单商品（销售行自己指向的商品）

    def _kg_per_base(pr):
        """某商品「1 个基础单位」折成 kg：重量类按克数，计数类按 单件净重 ÷ 默认单位换算系数。"""
        return case(
            (pr.base_unit.in_(("克", "g")), 1.0 / 1000.0),
            else_=(1.0 / func.coalesce(func.json_extract(
                pr.conversions, literal("$.").op("||")(pr.default_unit)), 1.0)
                * func.coalesce(pr.weight_kg, 0.0)),
        )

    # 老流水没写 line_id（2026-09 及以前的一部分）：只在「该单只有一条销售行」时按单归属，
    # 多行单据不猜（那种单会退化成用订单商品自身净重），避免把别的商品的重量摊到它头上。
    # 「单行单」用子查询表达 —— 旧实现把几万个单据 id 拼进 IN(...)，全量历史在昆明蔬菜仓
    # 这种大仓直接超 SQLite 999 参数上限（too many SQL variables，接口 500）。
    single_line_ids = (
        select(OutboundLine.outbound_id)
        .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(OutboundLine.line_type == "sale", *line_conds, paid_out)
        .group_by(OutboundLine.outbound_id)
        .having(func.count() == 1)
    )
    has_single_line = Outbound.id.in_(single_line_ids.scalar_subquery())
    no_single_line = ~has_single_line
    # ⚠️ 性能红线：不要把「按 line_id 归属」与「按 ref_id 归属」合并成一条带 OR 的 JOIN——
    # SQLite 会退化成从 stock_movements 全表驱动、逐行回查（实测 13 天区间 104 秒，接口超时 499）。
    # 拆成「各自单条件」的分段查询，每段都能走索引（line_id / (ref_type,ref_id)），秒级完成。
    kg_by_line: dict[tuple, float] = {}

    def _add_kg(rows) -> None:
        for pid, spec, dr, rec, br, kg in rows:
            k = (pid, spec, bool(dr), bool(rec), bool(br))
            kg_by_line[k] = round(kg_by_line.get(k, 0.0) + float(kg or 0.0), 4)

    # ①-A 新流水：严格按 line_id 关联出库行（走 idx_stock_movements_line）
    _add_kg(db.execute(
        select(OutboundLine.product_id, spec_expr, dr_expr, rec_expr, br_expr,
               func.coalesce(func.sum(-StockMovement.quantity_base * _kg_per_base(sm)), 0.0))
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(StockMovement, and_(StockMovement.ref_type == "outbound",
                                  StockMovement.line_id == OutboundLine.id))
        .join(sm, sm.id == StockMovement.product_id, isouter=True)
        .where(OutboundLine.line_type == "sale", *line_conds, paid_out, *brush_conds)
        .group_by(OutboundLine.product_id, spec_expr, dr_expr, rec_expr, br_expr)
    ).all())

    # ①-B 旧流水（line_id 为空）：仅「该单只有一条销售行」时按整单归属（走 ref 索引）
    _add_kg(db.execute(
        select(OutboundLine.product_id, spec_expr, dr_expr, rec_expr, br_expr,
               func.coalesce(func.sum(-StockMovement.quantity_base * _kg_per_base(sm)), 0.0))
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(StockMovement, and_(StockMovement.ref_type == "outbound",
                                  StockMovement.line_id.is_(None),
                                  StockMovement.ref_id == Outbound.id))
        .join(sm, sm.id == StockMovement.product_id, isouter=True)
        .where(OutboundLine.line_type == "sale", *line_conds, paid_out, *brush_conds, has_single_line)
        .group_by(OutboundLine.product_id, spec_expr, dr_expr, rec_expr, br_expr)
    ).all())

    # ② 完全没有扣减流水的销售行（代发/刷单等）：回退用订单商品自身单件净重
    #    等价于原「LEFT JOIN 流水 WHERE 流水为空」：不存在按 line_id 的流水，且（非单行单 或 不存在按单的旧流水）
    _no_line_mv = ~exists().where(
        StockMovement.ref_type == "outbound",
        StockMovement.line_id == OutboundLine.id,
    )
    _no_ref_mv = ~exists().where(
        StockMovement.ref_type == "outbound",
        StockMovement.line_id.is_(None),
        StockMovement.ref_id == Outbound.id,
    )
    _no_mv = and_(_no_line_mv, or_(no_single_line, _no_ref_mv))
    _add_kg(db.execute(
        select(OutboundLine.product_id, spec_expr, dr_expr, rec_expr, br_expr,
               func.coalesce(func.sum(OutboundLine.quantity_base * _kg_per_base(op)), 0.0))
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(op, op.id == OutboundLine.product_id, isouter=True)
        .where(OutboundLine.line_type == "sale", *line_conds, paid_out, *brush_conds, _no_mv)
        .group_by(OutboundLine.product_id, spec_expr, dr_expr, rec_expr, br_expr)
    ).all())

    cat_map = product_category_map(db)
    product_rows = []
    for _key, d in sorted(by_product.items(), key=lambda kv: -kv[1]["amount"]):
        goods = round(d["goods_cogs"], 2)
        labor = round(d["labor_cogs"], 2)       # 打包人工费
        material = round(d["material_cogs"], 2)  # 包材 / 耗材
        other = round(d["other_cogs"], 2)        # 其他关联结算
        pack = round(labor + material + other, 2)  # 兼容旧字段「打包人工+耗材」
        express = round(d["express_cogs"], 2)
        brush = round(d["brush_cogs"], 2)  # 芳谊放单仓刷单结算（非放单仓商品为 0）
        total_cogs = round(goods + pack + express + brush, 2)
        amount = round(d["amount"], 2)
        gross_sales = round(d["gross_sales"], 2)
        settle = round(d.get("settle_income", 0.0), 2)  # 客户代收的关联结算（包材/人工/快递费）
        # 商品毛利 = 销售收入 + 客户代收的关联结算 − 总成本（包材/快递本来就在成本里）
        gp = round(amount + settle - total_cogs, 2)
        # 毛利率分母用扣点前销售金额 + 代收的关联结算（与毛利同口径）
        denom = round((gross_sales or amount) + settle, 2)
        product_rows.append(
            {
                "product_id": d["product_id"],
                # 规格 + 是否代发：前端据此把「代发」单独标出、并按规格区分
                "spec": d["spec"],
                "is_dropship": d["is_dropship"],
                "is_recovery": bool(d.get("is_recovery")),
                "is_brush": bool(d.get("is_brush")),
                # 店铺：只有对外成本表（多端商品按店铺拆行）会用，报表页不显示（默认全为空串）
                "shop": d.get("shop") or "",
                "sku_code": d.get("sku_code") or "",
                "name": d["name"],
                "category": cat_map.get(d["product_id"], ""),
                "is_goods_category": _is_goods_category(cat_map.get(d["product_id"], "")),
                # 商品编码：订单商品上一般填的是平台 SKU（京东为数字 skuId）
                "code": d.get("code") or "",
                # 销量（已折算成商品默认单位）与单位：前端「销量」列直接拼成「20公斤」
                "qty": round(d["qty"], 4),
                "unit": d.get("unit") or "",
                # 来源：手动出库 / 聚水潭出库 / 导入出库（同一商品混了多种来源时用「＋」连接）
                "source": " ＋ ".join(sorted(d.get("srcs") or [])),

                # 净重（kg）：口径见上面「重量」那一段（与出库结算快递费一致）
                "weight_kg": round(kg_by_line.get(
                    (d["product_id"], d["spec"], bool(d["is_dropship"]),
                     bool(d.get("is_recovery")), bool(d.get("is_brush"))), 0.0), 4),
                "amount": amount,
                "gross_sales": gross_sales,
                # cogs 语义升级为「总成本」，含商品成本 + 打包人工/耗材 + 快递费 + 刷单结算
                "cogs": total_cogs,
                "goods_cogs": goods,
                "pack_cogs": pack,
                "labor_cogs": labor,        # 打包人工费（从 pack_cogs 拆出）
                "material_cogs": material,  # 包材 / 耗材（从 pack_cogs 拆出）
                "other_cogs": other,        # 其他关联结算
                "express_cogs": express,
                "brush_cogs": brush,        # 芳谊放单仓刷单结算（刷单成本 + 固定费覆盖差）
                # 刷单结算的两项拆分：前端成本构成小字按项展示（和 = brush_cogs）
                "brush_fee_cogs": round(d.get("brush_fee_cogs", 0.0), 2),
                "brush_cost_cogs": round(d.get("brush_cost_cogs", 0.0), 2),
                "settle_income": settle,    # 客户代收的关联结算（包材/人工/快递费）
                "total_cogs": total_cogs,
                "gross_profit": gp,
                "gp_rate": round(gp / denom * 100, 2) if denom else 0.0,
            }
        )

    # ---- 规格归一：空规格并入「同名规格」，消掉看起来重复的行 ----------------
    # 聚水潭同一个订单商品在不同批次导入时，规格可能写成不同值（多为空）。
    # 例：wh01「云南大香芋头4.5斤3-5个」(id=366) 的出库行里，15 单规格为空、
    # 14 单规格="云南大香芋头4.5斤3-5个"，报表按「商品+规格」分桶后就是两行，
    # 而两行的销量/收入都只反映各自那一半 → 用户看到「同一个商品出现两次」。
    #
    # 这里在**输出阶段**做归一（不能改 _bucket：结算行走 owned_rows/_spread 时拿不到商品名，
    # 就地归一会让关联结算找不到销售行那个桶，成本会丢）：
    #   某商品只有一个非空规格 + 若干空规格 → 把空规格并进去，规格取那个非空值；
    #   多个非空规格（真有规格差异）→ 空规格单独成行，规格标为「未标注规格」，不丢数据。
    _by_pid: dict[tuple, list[dict]] = {}
    for r in product_rows:
        # 多端商品按店铺/价格档位拆行时，规格归一只能在同一个店铺、档位与同一种出库方式内做
        _by_pid.setdefault((r["product_id"], bool(r["is_dropship"]), r.get("shop") or "",
                            bool(r.get("is_recovery")), bool(r.get("is_brush")),
                            r.get("sku_code") or ""), []).append(r)
    _merged: list[dict] = []
    for _rows in _by_pid.values():
        _named = [r for r in _rows if (r["spec"] or "").strip()]
        _blank = [r for r in _rows if not (r["spec"] or "").strip()]
        if _blank and len(_named) == 1:
            _t = _named[0]
            for r in _blank:
                _t["qty"] += r["qty"]
                _t["weight_kg"] = round(_t["weight_kg"] + r["weight_kg"], 4)
                _t["amount"] += r["amount"]
                _t["gross_sales"] += r["gross_sales"]
                for _f in ("cogs", "goods_cogs", "pack_cogs", "labor_cogs",
                           "material_cogs", "other_cogs", "express_cogs",
                           "brush_cogs", "brush_fee_cogs", "brush_cost_cogs",
                           "settle_income", "total_cogs"):
                    _t[_f] = round(_t[_f] + r[_f], 2)
                _t["gross_profit"] = round(_t["amount"] + _t["settle_income"] - _t["total_cogs"], 2)
                _den = (_t["gross_sales"] or _t["amount"]) + _t["settle_income"]
                _t["gp_rate"] = round(_t["gross_profit"] / _den * 100, 2) if _den else 0.0
            _merged.extend(_named)
        elif _blank:
            # 有多个非空规格（规格真有差异）→ 空规格单独成行标「未标注规格」。
            # ⚠️ 这里必须把 _named 和 _blank 都带上：以前只 extend(_named)，
            # 空规格那几行被改了名字却没进结果，整行（销量/收入/成本）直接丢掉 —— 用户反馈
            # 「财务报表商品明细比出库明细少了 1000 多」就是这么来的（如 wh01「紫皮独头蒜中果3斤」）。
            for r in _blank:
                r["spec"] = "未标注规格"
            _merged.extend(_named + _blank)
        else:
            _merged.extend(_named)
    product_rows = _merged
    product_rows.sort(key=lambda r: -r["amount"])

    # ---- 入仓品：按「入仓品名 + 分类」单独成行（出库方式=入仓），不与出库商品合并 ----
    # 重量口径两条路，优先第一条：
    #   ① 入仓品资料里维护的「每袋净重 + 单位」（bag_net_weight / bag_net_unit）——
    #      关联库存商品的单位是「瓶/个」这类计数单位时（如花生按瓶入、每瓶 228g），
    #      成本口径的 bag_weight 是「每袋 1 瓶」而不是重量，只有这里能给出真实净重；
    #   ② 没维护时回退：把「每袋数量」bag_weight 当作库存默认单位下的净重折算（公斤/斤/克 才有意义）。
    # 两条都算不出（库存单位不是重量且没维护净重）就记 0，前端显示「—」，不凭空造数。
    wi_net_of: dict[int, tuple[float, str]] = {}   # 入仓品 id → (每袋净重, 单位)
    wi_unit_of: dict[int, str] = {}                # 关联库存商品 id → 默认单位
    wi_pids = {w.product_id for w in warehouse_ins if w.product_id}
    if wi_pids:
        for _wp in db.execute(
            select(WarehouseProduct).where(WarehouseProduct.id.in_(wi_pids))
        ).scalars():
            wi_net_of[_wp.id] = (float(_wp.bag_net_weight or 0.0), (_wp.bag_net_unit or "").strip())
    wi_sp_ids = {w.stock_product_id for w in warehouse_ins if w.stock_product_id}
    if wi_sp_ids:
        for _sp in db.execute(select(Product).where(Product.id.in_(wi_sp_ids))).scalars():
            wi_unit_of[_sp.id] = (_sp.default_unit or _sp.base_unit or "").strip()

    def _wi_weight(w) -> float:
        """入仓一行的净重 kg。"""
        qty = w.quantity or 0.0
        net, unit = wi_net_of.get(w.product_id or 0, (0.0, ""))
        if net > 0:
            return qty * net_weight_kg(net, unit)
        return qty * net_weight_kg(w.bag_weight or 0.0, wi_unit_of.get(w.stock_product_id, ""))

    wi_buckets: dict[tuple, dict] = {}
    for w in warehouse_ins:
        nm = (w.product_name or "").strip()
        cat = (w.category or "").strip()
        b = wi_buckets.setdefault((nm, cat), {
            "product_id": w.product_id, "name": nm, "spec": cat, "unit": w.unit or "袋",
            "category": cat or cat_map.get(w.stock_product_id, ""),
            "qty": 0.0, "amount": 0.0, "gross_sales": 0.0,
            "goods": 0.0, "freight": 0.0, "pack": 0.0, "fixed": 0.0, "weight": 0.0,
        })
        b["qty"] += w.quantity or 0.0
        b["weight"] += _wi_weight(w)
        b["amount"] += w.amount or 0.0
        # 扣点前金额 = 数量 × 采购价（入仓品采购价是扣点前的收入单价），与出库的 gross_sales 同口径
        b["gross_sales"] += (w.quantity or 0.0) * (w.unit_price or 0.0)
        b["goods"] += w.cogs or 0.0
        b["freight"] += w.freight_total or 0.0
        b["pack"] += w.pack_cost or 0.0
        b["fixed"] += getattr(w, "fixed_total", 0.0) or 0.0
    for b in wi_buckets.values():
        goods = round(b["goods"], 2)
        freight = round(b["freight"], 2)
        pack = round(b["pack"], 2)
        fixed = round(b["fixed"], 2)
        total_cogs = round(goods + freight + pack + fixed, 2)
        amount = round(b["amount"], 2)
        gross_sales = round(b["gross_sales"], 2)
        gp = round(amount - total_cogs, 2)
        product_rows.append({
            "product_id": b["product_id"],
            "spec": b["spec"],
            "is_dropship": False,
            "is_warehouse_in": True,   # 前端据此把「出库方式」标成「入仓」
            "source": "入仓",          # 来源列：入仓台账（对面是 手动出库 / 聚水潭出库 / 导入出库）
            "name": b["name"] or "（未命名入仓品）",
            "category": b.get("category") or "",
            "is_goods_category": _is_goods_category(b.get("category")),
            "code": "",
            "unit": b["unit"],         # 入仓按「袋」计；出库行没有这个字段
            "qty": round(b["qty"], 4),
            "weight_kg": round(b["weight"], 4),
            "amount": amount,
            "gross_sales": gross_sales,
            "cogs": total_cogs,
            "goods_cogs": goods,
            # 入仓运费单独在 express_cogs / warehouse_in_freight 里，不属于自采入库运卸费 memo
            "freight_fee": 0.0,
            # 入仓的包材/运费复用 material/express 字段（成本构成小字按 is_warehouse_in 换标签）
            "pack_cogs": pack,
            "labor_cogs": 0.0,
            "material_cogs": pack,
            "other_cogs": 0.0,
            "express_cogs": freight,
            # 固定成本（每袋打包费/难量化包材，老记录为 0）——成本构成小字里单独列出
            "fixed_cogs": fixed,
            "brush_cogs": 0.0,
            # 入仓行没有刷单结算（字段仍返回，前端成本构成小字按项取值不会缺）
            "brush_fee_cogs": 0.0,
            "brush_cost_cogs": 0.0,
            "settle_income": 0.0,
            "total_cogs": total_cogs,
            "gross_profit": gp,
            "gp_rate": round(gp / gross_sales * 100, 2) if gross_sales else 0.0,
        })
    # 出库行原本已按收入倒序，这里把入仓行并进来后统一重排，保证整表按收入从大到小
    product_rows.sort(key=lambda r: -r["amount"])

    # ---- 商品运卸费 memo：本期该商品入库单上的运费/装卸费/手续费 ----
    # 口径：本单费用 + 挂靠到本单的「数量 0 运费单」费用（不含历史未挂靠的期间费用）。
    # 这些钱已经进了批次到岸成本，卖货时在 goods_cogs 里结转；这里只是让页面能直接看到，
    # 不能再从毛利里扣一次。
    fee_by_pid: dict[int, float] = {}
    for i in inbounds:
        if getattr(i, "is_return", False):
            continue
        if float(getattr(i, "quantity_base", 0.0) or 0.0) > 0 or (
            getattr(i, "fee_for_id", None) and getattr(i, "fee_in_cost", False)
        ):
            fee_by_pid[i.product_id] = round(
                fee_by_pid.get(i.product_id, 0.0) + inbound_fee_total(i), 2
            )
    rows_by_pid: dict[int, list[dict]] = {}
    for r in product_rows:
        if r.get("is_warehouse_in"):
            continue
        r["freight_fee"] = 0.0
        rows_by_pid.setdefault(r["product_id"], []).append(r)
    for pid, total in fee_by_pid.items():
        rs = rows_by_pid.get(pid)
        if not rs or total <= 0:
            continue
        base = sum(max(float(x.get("amount") or 0.0), 0.0) for x in rs)
        if base <= 0:
            rs[0]["freight_fee"] = round(total, 2)
            continue
        alloc = [round(total * max(float(x.get("amount") or 0.0), 0.0) / base, 2) for x in rs]
        alloc[0] = round(alloc[0] + total - sum(alloc), 2)   # 尾差给第一行，合计对得上
        for x, v in zip(rs, alloc):
            x["freight_fee"] = v

    # 关联结算成本拆分（包材/人工/快递）——已含在 cogs 内，单独列出供分析。
    # 按「是否内置人工 + 商品分类 + 名称」分组聚合即可（与 _pack_cost_category_of 同口径），不必逐行累加。
    pack_costs: dict[str, float] = {}
    is_lab_expr2 = func.coalesce(OutboundLine.is_labor, 0)
    for is_lab, pcat, pname, amt in db.execute(
        select(is_lab_expr2, Product.category, Product.name, func.coalesce(func.sum(OutboundLine.cogs), 0))
        .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(OutboundLine.line_type == "pack", *line_conds,
               func.coalesce(Outbound.pay_status, PAID) != "unpaid")
        .group_by(is_lab_expr2, Product.category, Product.name)
    ):
        cat_key = "人工打包费" if is_lab else _pack_cost_category_of(pcat, pname)   # 注意别用 key：那是分仓标识参数
        pack_costs[cat_key] = round(pack_costs.get(cat_key, 0.0) + float(amt or 0.0), 2)
    pack_total = round(sum(pack_costs.values()), 2)
    # 商品本身成本 = 总成本 − 出库关联结算成本 − 入仓运费/随货包材/固定成本
    # （入仓的运费/包材/固定成本单独列在 warehouse_in_* 字段里，不混进「关联结算」和「商品成本」口径）
    goods_cogs = round(cogs - pack_total - wi_freight - wi_pack - wi_fixed, 2)

    # 账外费用（finance_records 中登记的手工支出），按类别归集
    manual_fees: dict[str, float] = {}
    for f in finances:
        if f.type != "expense" or f.category == "采购支出":
            continue
        manual_fees[f.category] = round(manual_fees.get(f.category, 0.0) + f.amount, 2)

    # 其他收支（网线费/安装费/机器费/样品费…），按费用类型归集（口径关闭时为空）
    other_fees: dict[str, float] = {}
    for e in others_in:
        other_fees[e.category] = round(other_fees.get(e.category, 0.0) + (e.amount or 0.0), 2)

    # 逐日 / 逐月支出：四类合计——采购进货 + 其他收支 + 手工记账 + 刷单成本。
    # 注意口径：total 是"全部支出"（含采购与刷单成本），period_expense 才是从毛利中扣减的「期间费用」；
    # 采购已计入结转成本（COGS）、刷单成本已在毛利里扣过，两者都不进期间费用，净利仍按期间费用计算。
    exp_day: dict[str, dict] = {}
    exp_month: dict[str, dict] = {}

    def _add_expense(bucket: dict, key: str, kind: str, amount: float) -> None:
        if not key:
            return
        b = bucket.setdefault(key, {"purchase": 0.0, "other": 0.0, "manual": 0.0, "brush": 0.0, "count": 0})
        b[kind] += amount or 0.0
        b["count"] += 1

    for i in inbounds:  # 采购/进货（与顶部「本期进货」同源；含运费/装卸与采购退货净额）
        if abs(float(getattr(i, "quantity_base", 0.0) or 0.0)) <= 1e-9:
            # 零数量运费单：待摊/已并入批次的按「采购运卸费」计现金流出；历史仅开支/被跳过的走其他收支或不计
            if getattr(i, "fee_in_cost", False):
                amt = _inbound_landed(i)
                _add_expense(exp_day, i.date, "purchase", amt)
                _add_expense(exp_month, (i.date or "")[:7], "purchase", amt)
            continue
        _add_expense(exp_day, i.date, "purchase", _inbound_landed(i))
        _add_expense(exp_month, (i.date or "")[:7], "purchase", _inbound_landed(i))
    for e in others_in:
        _add_expense(exp_day, e.date, "other", e.amount)
        _add_expense(exp_month, (e.date or "")[:7], "other", e.amount)
    for f in finances:
        if f.type != "expense" or f.category == "采购支出":
            continue
        _add_expense(exp_day, f.date, "manual", f.amount)
        _add_expense(exp_month, (f.date or "")[:7], "manual", f.amount)
    # 刷单成本（放单仓刷单单 = 快递+包装固定费 + 刷单成本）：一笔=一张刷单单
    for o in outbounds:
        adj = brush_adjust(o)
        if not adj and not float(getattr(o, "brush_fee", 0) or 0):
            continue
        _add_expense(exp_day, o.date, "brush", adj)
        _add_expense(exp_month, (o.date or "")[:7], "brush", adj)

    def _expense_rows(bucket: dict, label: str) -> list[dict]:
        """按日期/月份倒序的支出明细：采购 / 其他收支 / 手工记账 / 刷单成本 / 合计 / 笔数。"""
        return [
            {
                label: k,
                "purchase": round(v["purchase"], 2),
                "other_expense": round(v["other"], 2),
                "manual_expense": round(v["manual"], 2),
                # 刷单成本＝快递+包装固定费＋刷单成本（已从毛利扣减，不重复计入期间费用）
                "brush_expense": round(v["brush"], 2),
                # 期间费用＝其他收支＋手工记账（真正从毛利中扣减的部分）
                "period_expense": round(v["other"] + v["manual"], 2),
                # 全部支出＝采购＋其他收支＋手工记账＋刷单成本
                "total": round(v["purchase"] + v["other"] + v["manual"] + v["brush"], 2),
                "count": v["count"],
            }
            for k, v in sorted(bucket.items(), reverse=True)
        ]

    # 逐笔支出明细：与「支出合计」完全同口径（采购进货 + 其他收支 + 手工记账），
    # 供报表「支出」分区逐条核对。「流水」分区只列财务流水，不含其他收支与采购，故这里单独拆出。
    def _fmt_qty(v: float) -> str:
        s = f"{float(v or 0):.4f}".rstrip("0").rstrip(".")
        return s or "0"

    def _inbound_label(i) -> str:
        name = i.product.name if i.product else ""
        if not name:
            return i.code or "入库"
        prefix = "退货 " if getattr(i, "is_return", False) else ""
        return f"{prefix}{name} × {_fmt_qty(i.quantity)}{i.unit or ''}"

    expense_items: list[dict] = []
    code_of_in = {i.id: (i.code or "") for i in inbounds}
    _fee_target_ids = {i.fee_for_id for i in inbounds if getattr(i, "fee_for_id", None)}
    if _fee_target_ids:
        code_of_in.update(dict(db.execute(
            select(Inbound.id, Inbound.code).where(Inbound.id.in_(_fee_target_ids))
        ).all()))
    for i in inbounds:
        if abs(float(getattr(i, "quantity_base", 0.0) or 0.0)) <= 1e-9:
            # 零数量运费单：待摊 / 已并入批次的按「采购运卸费」列一笔（费用会进那批货成本）；
            # 历史仅开支、重复被跳过的由其他收支行列出或不计，避免重复。
            if getattr(i, "fee_in_cost", False):
                nm = i.product.name if i.product else "商品"
                tgt = code_of_in.get(i.fee_for_id, "") if getattr(i, "fee_for_id", None) else ""
                expense_items.append({
                    "date": i.date, "source": "采购", "category": "运卸费",
                    "item": f"{nm} · 运费/装卸费",
                    "amount": _inbound_landed(i),
                    "operator": i.operator or "",
                    "remark": (f"并入 {tgt} 批次成本（随销量进商品毛利）" if tgt
                               else "待摊：等下次同商品入库自动并入")
                              + (f" · {i.supplier}" if i.supplier else ""),
                    "ref": i.code or "", "auto": False,
                })
            continue
        fee = round((getattr(i, "freight", 0.0) or 0.0) + (getattr(i, "handling", 0.0) or 0.0)
                    + (getattr(i, "fee", 0.0) or 0.0), 2)
        note = i.supplier or i.remark or ""
        if fee:
            # 运费/装卸费/手续费已计入批次成本，这里并入采购支出金额并注明，和「逐日支出」的采购桶口径一致
            parts = []
            if getattr(i, "freight", 0.0):
                parts.append(f"运费 ¥{round(i.freight, 2)}")
            if getattr(i, "handling", 0.0):
                parts.append(f"装卸费 ¥{round(i.handling, 2)}")
            if getattr(i, "fee", 0.0):
                parts.append(f"手续费 ¥{round(i.fee, 2)}")
            note = (note + " · " if note else "") + "、".join(parts) + "（已计入成本）"
        if (getattr(i, "pay_status", PAID) or PAID) == "partial":
            # 部分付款：这里只列已付部分，未付余额在「待付款账单」里
            note = (note + " · " if note else "") + (
                f"部分付款：已付 ¥{_inbound_landed(i):.2f} / 应付 ¥{_inbound_due(i):.2f}"
                f"（未付 ¥{_inbound_unpaid(i):.2f} 见待付款账单）"
            )
        expense_items.append({
            "date": i.date, "source": "采购", "category": "采购支出",
            "item": _inbound_label(i), "amount": _inbound_landed(i),
            "operator": i.operator or "", "remark": note,
            "ref": i.code or "", "auto": False,
        })
    for e in others_in:
        expense_items.append({
            "date": e.date, "source": "其他收支", "category": e.category,
            "item": e.category, "amount": round(e.amount or 0.0, 2),
            "operator": e.operator or "", "remark": e.remark or "",
            "ref": "", "auto": False,
        })
    for f in finances:
        if f.type != "expense" or f.category == "采购支出":
            continue
        expense_items.append({
            "date": f.date, "source": "手工记账", "category": f.category,
            "item": f.category, "amount": round(f.amount or 0.0, 2),
            "operator": f.operator or "", "remark": f.remark or "",
            "ref": "", "auto": f.ref_type not in ("", "manual"),
        })
    # 刷单成本（放单仓刷单单）：逐单列出来，金额 = 快递+包装固定费 + 刷单成本，
    # 与「支出合计」同口径（已从毛利扣减，不重复计入期间费用）
    for o in outbounds:
        adj = brush_adjust(o)
        if not adj and not float(getattr(o, "brush_fee", 0) or 0):
            continue
        fee = round(brush_fee_of(o), 2)
        cost = round(float(getattr(o, "brush_cost", 0) or 0), 2)
        detail = " ＋ ".join(x for x in (
            f"快递+包装 ¥{fee}" if fee else "",
            f"刷单成本 ¥{cost}" if cost else "",
        ) if x) or "刷单结算"
        expense_items.append({
            "date": o.date, "source": "刷单成本", "category": "刷单成本",
            "item": detail, "amount": adj,
            "operator": o.operator or "", "remark": o.remark or "",
            "ref": o.code or "", "auto": False,
        })
    # 日期倒序；同一天保持「采购 → 其他收支 → 手工记账」顺序（稳定排序）
    expense_items.sort(key=lambda r: r["date"], reverse=True)

    order_count = sum(1 for o in outbounds if not getattr(o, "is_return", False))
    return_count = sum(1 for o in outbounds if getattr(o, "is_return", False))

    return {
        "date_from": date_from,
        "date_to": date_to,
        # 本报表是哪个分仓的（单仓总览可切换分仓查看）；会话相关的 is_current 不进缓存，在路由层动态注入
        "warehouse": {"key": key, "name": current_warehouse_name(key)},
        # 以下金额一律只含「已付款」单据（待付款 / 部分付款的未付余额在 pending 里，点「已支付」后自动转入）
        "pending": _pending_stats(unpaid_inbounds + partial_inbounds, unpaid_outbounds, unpaid_others,
                                  unpaid_finances, unpaid_warehouse_ins),
        "revenue": round(revenue, 2),
        # 其中：客户随货款一起付的关联结算（包材/人工/快递费）——只在勾了「实收含关联结算」的单据上
        "settle_income": round(sum(float(getattr(o, "settle_income", 0.0) or 0.0) for o in outbounds), 2),
        "cogs": round(cogs, 2),
        "goods_cogs": goods_cogs,
        # 入仓（入仓品卖到京东）拆分：上面的 revenue / cogs / goods_cogs 已包含它，这里单列便于核对
        "warehouse_in_revenue": wi_revenue,
        "warehouse_in_cogs": wi_cogs,
        "warehouse_in_goods_cogs": wi_goods,
        "warehouse_in_freight": wi_freight,
        "warehouse_in_pack": wi_pack,
        "warehouse_in_fixed": wi_fixed,
        "warehouse_in_qty": round(sum(w.quantity or 0.0 for w in warehouse_ins), 4),
        "warehouse_in_count": len(warehouse_ins),
        # 刷单结算（芳谊放单仓）：刷单成本 + 固定费覆盖差，已从下面的毛利/净利里扣掉
        "brush_cost": brush_total,
        "brush_input_cost": brush_cost,   # 其中「我填的刷单成本」原值合计（展示用）
        "brush_fee_cost": brush_fee_total,  # 其中「快递+包装固定费」合计（逐单手填，默认 3.6）
        "gross_profit": gross,
        # 期间费用 = 手工记账支出 + 其他收支，从毛利中扣减得到净利
        "expense": expense,
        "manual_expense": round(manual_expense, 2),
        "other_expense": other_total,
        # 「广告费充值」合计：已从期间费用里剔出（广告费在「广告利润」页按实际消耗扣），
        # 单列出来让页面能说清「这笔钱去哪了」，而不是凭空少一笔。
        "ad_prepay_expense": ad_prepay_total,
        # 报表口径开关：exclude_other_expense=True = 已排除其他收支（只看商品售卖利润）
        "exclude_other_expense": bool(exclude_other),
        "excluded_other_expense": other_raw,   # 被排除掉的其他收支金额（仅供提示）
        "net_profit": net,
        "purchase": round(purchase_db, 2),
        # 全部支出 = 采购（进货）+ 其他收支 + 手工记账 + 刷单成本；仅用于"支出"展示口径
        # （采购已进结转成本、刷单成本已在毛利里扣过，都不进期间费用，净利不受影响）
        "total_expense": round(purchase_db + expense + brush_total, 2),
        "stock_value": stock_value,
        # 销售单数口径与 _overview_of / dashboard 统一：排除退货红冲单，退货单数另记 return_count
        "order_count": order_count,
        "return_count": return_count,
        "inbound_count": sum(
            1 for i in inbounds if float(getattr(i, "quantity_base", 0.0) or 0.0) > 0
        ),   # 零数量开支单不算进货笔数
        "by_product": product_rows,
        # 商品维度是否已排除「刷单单」；被排除的部分单独汇总（件数/收入/商品成本/刷单成本）
        "exclude_brush": bool(exclude_brush),
        "brush_excluded": brush_excluded,
        # 出库自动结算的关联成本明细（包材/人工/快递），已包含在 cogs 中
        "pack_costs": pack_costs,
        "pack_cost_total": pack_total,
        # 账外手工登记费用（不含采购支出），会额外从毛利中扣减得到净利
        "manual_fees": manual_fees,
        # 其他收支明细（按费用类型），同样计入期间费用
        "other_expenses": other_fees,
        # 逐日 / 逐月支出明细（采购 + 其他收支 + 手工记账）
        "expense_by_day": _expense_rows(exp_day, "date"),
        "expense_by_month": _expense_rows(exp_month, "month"),
        # 逐笔支出明细（同上口径，逐条列出：日期/来源/项目/金额/操作员/备注）
        "expense_items": expense_items,
        "fee_breakdown": {
            **pack_costs,
            **{k: v for k, v in manual_fees.items() if k not in pack_costs},
        },
        "meta": build_report_meta(
            basis="operating_summary",
            date_basis="business_date",
            warehouse_scope=key,
            includes_hq=False,
            data_version=get_finance_version(key),
            expected_warehouses=1,
            loaded_warehouses=1,
            failed_warehouses=[],
            warnings=[],
        ),
    }


# 「全仓合计」：每个分仓是独立账套（独立 db 文件），所以逐个分仓算完再合并。
# 报表页「全仓总览」下的 汇总/支出/商品/流水 四个分区都用这里的合并结果，口径与单仓一致。
ALL_WH = "all"


def _each_warehouse(fn):
    """逐个分仓执行 fn(db, key, name)，返回 (结果列表, 失败列表)。

    某个仓读不出来只记一条失败信息，不影响其它仓（例如刚建仓、文件缺失）。
    """
    parts: list = []
    failed: list = []
    for w in get_warehouses():
        key, name = w["key"], w.get("name", w["key"])
        db = None
        try:
            db = get_sessionmaker(key)()
            parts.append(fn(db, key, name))
        except Exception as e:  # 单个仓失败不拖累整体
            failed.append({"key": key, "name": name, "error": f"读取失败：{e}"})
            print(f"[全仓合计] {key} 读取失败:", e)
        finally:
            if db is not None:
                db.close()
    return parts, failed


def _summary_all(date_from: str, date_to: str, exclude_other: bool = False,
                 exclude_brush: bool = False) -> dict:
    parts, failed = _each_warehouse(
        lambda db, key, name: _summary_of(db, date_from, date_to, key, exclude_other,
                                          exclude_brush=exclude_brush)
    )
    return _merge_summaries(parts, date_from, date_to, failed)


def _merge_summaries(parts: list[dict], date_from: str, date_to: str, failed: list[dict]) -> dict:
    """把各分仓的 _summary_of 结果合并成「全仓合计」。

    金额/笔数直接相加；商品、按日按月支出、逐笔明细按业务主键归并后重算比率/合计。
    各分仓已经按 exclude_other_expense 口径算好，这里只做相加与标记透传。
    """
    def s(field: str) -> float:
        return round(sum(float(p.get(field) or 0) for p in parts), 2)

    def i(field: str) -> int:
        return int(sum(int(p.get(field) or 0) for p in parts))

    def merge_maps(field: str) -> dict:
        out: dict[str, float] = {}
        for p in parts:
            for k, v in (p.get(field) or {}).items():
                out[k] = round(out.get(k, 0.0) + float(v or 0), 2)
        return out

    def pend(field: str) -> float:
        return round(sum(float((p.get("pending") or {}).get(field) or 0) for p in parts), 2)

    # ---- 商品：按「商品 + 规格 + 是否代发 + 是否入仓」归并，再用合并后的成本重算毛利/毛利率 ----
    # 入仓品要单独成行，不能和同名同规格的出库商品合并（否则「出库方式」就没法区分了）
    num_fields = ("qty", "weight_kg", "amount", "gross_sales", "goods_cogs", "pack_cogs",
                  "labor_cogs", "material_cogs", "other_cogs", "express_cogs", "brush_cogs",
                  "brush_fee_cogs", "brush_cost_cogs", "fixed_cogs", "settle_income", "freight_fee")
    buckets: dict[tuple, dict] = {}
    for p in parts:
        for r in p.get("by_product") or []:
            k = (r.get("name") or "", r.get("spec") or "", bool(r.get("is_dropship")),
                 bool(r.get("is_warehouse_in")), bool(r.get("is_recovery")), bool(r.get("is_brush")),
                 "沛沛佳pop" in str(r.get("source") or "").lower())
            d = buckets.get(k)
            if d is None:
                d = {**r}
                for f in num_fields:
                    d[f] = 0.0
                d["_srcs"] = set()
                d["_cats"] = set()
                buckets[k] = d
            else:
                d["is_goods_category"] = bool(d.get("is_goods_category")) and bool(r.get("is_goods_category"))
            for f in num_fields:
                d[f] = float(d.get(f) or 0) + float(r.get(f) or 0)
            # 来源跨分仓取并集（同一商品在不同分仓可能是手动建单或聚水潭导入）
            d["_srcs"].update(x.strip() for x in str(r.get("source") or "").split("＋") if x.strip())
            d["_cats"].update(x.strip() for x in str(r.get("category") or "").split("/") if x.strip())
    product_rows: list[dict] = []
    for d in buckets.values():
        goods = round(d["goods_cogs"], 2)
        pack = round(d["pack_cogs"], 2)
        express = round(d["express_cogs"], 2)
        brush = round(d["brush_cogs"], 2)   # 芳谊放单仓刷单结算（与单仓口径一致）
        fixed = round(d.get("fixed_cogs", 0.0), 2)   # 入仓品固定成本（老记录为 0）
        total_cogs = round(goods + pack + express + brush + fixed, 2)
        amount = round(d["amount"], 2)
        gross_sales = round(d["gross_sales"], 2)
        settle = round(d.get("settle_income", 0.0), 2)   # 客户代收的关联结算（与单仓口径一致）
        gp = round(amount + settle - total_cogs, 2)
        denom = round((gross_sales or amount) + settle, 2)
        product_rows.append({
            # 去掉内部字段（_srcs 是集合，不能进 JSON）
            **{k: v for k, v in d.items() if not k.startswith("_")},
            "qty": round(d["qty"], 4),
            # 来源：合并各分仓后取并集
            "source": " ＋ ".join(sorted(d.get("_srcs") or [])) or (d.get("source") or ""),
            "category": "/".join(sorted(d.get("_cats") or [])) or (d.get("category") or ""),
            "amount": amount,
            "gross_sales": gross_sales,
            "settle_income": settle,
            # cogs 语义与单仓一致：总成本 = 商品成本 + 打包人工/耗材 + 快递费
            "cogs": total_cogs,
            "total_cogs": total_cogs,
            "gross_profit": gp,
            "gp_rate": round(gp / denom * 100, 2) if denom else 0.0,
        })
    product_rows.sort(key=lambda x: -x["amount"])

    # ---- 支出：按日 / 按月归并（采购 + 其他收支 + 手工记账）----
    def merge_expense_rows(field: str, label: str) -> list[dict]:
        acc: dict[str, dict] = {}
        for p in parts:
            for r in p.get(field) or []:
                k = r.get(label) or ""
                if not k:
                    continue
                b = acc.setdefault(k, {"purchase": 0.0, "other": 0.0, "manual": 0.0, "brush": 0.0, "count": 0})
                b["purchase"] += float(r.get("purchase") or 0)
                b["other"] += float(r.get("other_expense") or 0)
                b["manual"] += float(r.get("manual_expense") or 0)
                b["brush"] += float(r.get("brush_expense") or 0)
                b["count"] += int(r.get("count") or 0)
        return [
            {
                label: k,
                "purchase": round(v["purchase"], 2),
                "other_expense": round(v["other"], 2),
                "manual_expense": round(v["manual"], 2),
                "brush_expense": round(v["brush"], 2),
                "period_expense": round(v["other"] + v["manual"], 2),
                "total": round(v["purchase"] + v["other"] + v["manual"] + v["brush"], 2),
                "count": v["count"],
            }
            for k, v in sorted(acc.items(), reverse=True)
        ]

    # ---- 逐笔支出明细：拼接并补上来源分仓，按日期倒序 ----
    expense_items: list[dict] = []
    for p in parts:
        wname = (p.get("warehouse") or {}).get("name", "")
        for r in p.get("expense_items") or []:
            expense_items.append({**r, "warehouse": wname})
    expense_items.sort(key=lambda r: r.get("date") or "", reverse=True)

    pack_costs = merge_maps("pack_costs")
    manual_fees = merge_maps("manual_fees")
    return {
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": {"key": ALL_WH, "name": "全仓合计"},
        # 前端据此给流水/支出明细加「分仓」列、给统计卡加「全仓」前缀
        "is_all": True,
        "warehouse_count": len(parts),
        "failed": failed,
        "pending": {
            "payables_count": int(pend("payables_count")),
            "payables_amount": pend("payables_amount"),
            "receivables_count": int(pend("receivables_count")),
            "receivables_amount": pend("receivables_amount"),
        },
        "revenue": s("revenue"),
        "cogs": s("cogs"),
        "goods_cogs": s("goods_cogs"),
        # 入仓（入仓品卖到京东）：各分仓已把收入/成本并入上面的 revenue/cogs/goods_cogs，这里只相加
        "warehouse_in_revenue": s("warehouse_in_revenue"),
        "warehouse_in_cogs": s("warehouse_in_cogs"),
        "warehouse_in_goods_cogs": s("warehouse_in_goods_cogs"),
        "warehouse_in_freight": s("warehouse_in_freight"),
        "warehouse_in_pack": s("warehouse_in_pack"),
        "warehouse_in_fixed": s("warehouse_in_fixed"),
        "warehouse_in_qty": s("warehouse_in_qty"),
        "warehouse_in_count": i("warehouse_in_count"),
        # 刷单结算（芳谊放单仓）合计：各分仓已按同口径扣减，这里只相加
        "brush_cost": s("brush_cost"),
        "brush_input_cost": s("brush_input_cost"),
        "brush_fee_cost": s("brush_fee_cost"),
        "gross_profit": s("gross_profit"),
        "expense": s("expense"),
        "manual_expense": s("manual_expense"),
        "other_expense": s("other_expense"),
        # 广告费充值（各分仓已从期间费用剔出，广告利润页按实际消耗扣）：这里只做相加
        "ad_prepay_expense": s("ad_prepay_expense"),
        # 全仓口径开关：任一分仓标记为「排除其他收支」即视为同一口径
        "exclude_other_expense": any(bool(p.get("exclude_other_expense")) for p in parts),
        "excluded_other_expense": s("excluded_other_expense"),
        "net_profit": s("net_profit"),
        "purchase": s("purchase"),
        "total_expense": s("total_expense"),
        "stock_value": s("stock_value"),
        "order_count": i("order_count"),
        "return_count": i("return_count"),
        "inbound_count": i("inbound_count"),
        "by_product": product_rows,
        # 商品维度是否排除刷单单 + 被排除部分的合计（各分仓相加）
        "exclude_brush": any(bool(p.get("exclude_brush")) for p in parts),
        "brush_excluded": {
            "orders": int(sum(int((p.get("brush_excluded") or {}).get("orders") or 0) for p in parts)),
            "qty": round(sum(float((p.get("brush_excluded") or {}).get("qty") or 0) for p in parts), 2),
            "amount": round(sum(float((p.get("brush_excluded") or {}).get("amount") or 0) for p in parts), 2),
            "cogs": round(sum(float((p.get("brush_excluded") or {}).get("cogs") or 0) for p in parts), 2),
            "brush_cost": round(sum(float((p.get("brush_excluded") or {}).get("brush_cost") or 0) for p in parts), 2),
        },
        "pack_costs": pack_costs,
        "pack_cost_total": round(sum(pack_costs.values()), 2),
        "manual_fees": manual_fees,
        "other_expenses": merge_maps("other_expenses"),
        "expense_by_day": merge_expense_rows("expense_by_day", "date"),
        "expense_by_month": merge_expense_rows("expense_by_month", "month"),
        "expense_items": expense_items,
        "fee_breakdown": {**pack_costs, **{k: v for k, v in manual_fees.items() if k not in pack_costs}},
        "meta": build_report_meta(
            basis="operating_summary",
            date_basis="business_date",
            warehouse_scope=ALL_WH,
            includes_hq=False,
            data_version=get_finance_version(ALL_WH),
            expected_warehouses=len(parts) + len(failed),
            loaded_warehouses=len(parts),
            failed_warehouses=failed,
            warnings=[],
        ),
    }


@router.get("/report/sales-by-spec")
def sales_by_spec(
    date_from: str = "",
    date_to: str = "",
    wh: str = "",
    db: Session = Depends(get_db_wh),
    user: User = Depends(get_current_user),
):
    """出库明细（按天 × 规格）：每天每种规格卖了多少单 / 多少数量 / 多少金额，并单独给出代发数量与代发成本。

    口径与财务不同：这里**不区分是否已收款**（只看实际发出的货），
    「代发」行（订单商品未关联库存大类，本仓不出货）也一并列出，方便统计代发量。

    wh=all 时把所有分仓的明细按「日期 × 规格」合并成全仓合计。
    """
    if wh == ALL_WH:
        return _sales_by_spec_all(date_from, date_to)
    return _sales_by_spec_of(db, date_from, date_to, resolve_key(wh))


def _sales_by_spec_of(db: Session, date_from: str, date_to: str, key: str) -> dict:
    """按「日期 × 规格」汇总出库明细（全部在 SQL 里分组求和）。

    以前把区间内每张出库单连同明细 selectinload 出来、在 Python 里逐行累加
    （单仓近 5000 单 / 2 万行，实测 5 秒+），但这些其实都是「分组求和」：
    订单数 = COUNT(DISTINCT 单号)，代发量/成本 = 条件求和，单位取组内出现最多的那个。
    """
    conds = []
    if date_from:
        conds.append(Outbound.date >= date_from)
    if date_to:
        conds.append(Outbound.date <= date_to)
    sale_conds = [*conds, OutboundLine.line_type == "sale"]
    spec_col = func.coalesce(func.nullif(_spec_norm_expr(OutboundLine.spec), ""), "未标规格")
    dropship = OutboundLine.is_dropship == True  # noqa: E712 - 生成 SQL 的 = 1，NULL 不匹配

    def _sums():
        """销售行的分组聚合（日期×规格、规格两个粒度共用）。"""
        return (
            # 单数：退货单（红冲）不算一单，但它的数量/金额仍按负数参与合计
            func.count(func.distinct(case((Outbound.is_return == True, None), else_=Outbound.id))),  # noqa: E712
            func.coalesce(func.sum(OutboundLine.quantity), 0.0),
            func.coalesce(func.sum(OutboundLine.amount), 0.0),
            func.coalesce(func.sum(case((dropship, OutboundLine.quantity), else_=0.0)), 0.0),
            func.coalesce(func.sum(case((dropship, OutboundLine.cogs), else_=0.0)), 0.0),
        )

    # 每天的总单数：含没有销售行的单（与原实现一致，days 也会包含这些日期）；退货单不计单数
    day_orders = dict(db.execute(
        select(Outbound.date, func.coalesce(func.sum(_not_return(Outbound)), 0))
        .where(*conds).group_by(Outbound.date)
    ).all())
    days: dict[str, dict] = {d: {"date": d, "cells": {}} for d in day_orders}

    for date, spec, cnt, qty, amount, dq, dc in db.execute(
        select(Outbound.date, spec_col, *_sums())
        .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(*sale_conds).group_by(Outbound.date, spec_col)
    ):
        days[date]["cells"][spec] = {"orders": int(cnt), "qty": float(qty), "amount": float(amount),
                                     "dropship_qty": float(dq), "dropship_cogs": float(dc), "units": {}}

    specs: dict[str, dict] = {}
    for spec, cnt, qty, amount, dq, dc, ndays in db.execute(
        select(spec_col, *_sums(), func.count(func.distinct(Outbound.date)))
        .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(*sale_conds).group_by(spec_col)
    ):
        specs[spec] = {"name": spec, "orders": int(cnt), "days": int(ndays), "qty": float(qty),
                       "amount": float(amount), "dropship_qty": float(dq), "dropship_cogs": float(dc),
                       "units": {}}

    # 单位取组内出现次数最多的（按计数倒序、单位名升序，结果稳定可复现）
    for date, spec, unit, cnt in db.execute(
        select(Outbound.date, spec_col, OutboundLine.unit, func.count())
        .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(*sale_conds).group_by(Outbound.date, spec_col, OutboundLine.unit)
        .order_by(func.count().desc(), OutboundLine.unit)
    ):
        cell = (days.get(date) or {}).get("cells", {}).get(spec)
        if cell is not None and not cell["units"]:
            cell["units"][unit or ""] = int(cnt)
        s = specs.get(spec)
        if s is not None and not s["units"]:
            s["units"][unit or ""] = int(cnt)

    def _unit(units: dict) -> str:
        return max(units, key=units.get) if units else ""

    out_rows = []
    for date in sorted(days, reverse=True):
        cells = days[date]["cells"]
        out_rows.append({
            "date": date,
            "orders": int(day_orders.get(date, 0)),
            "qty": round(sum(c["qty"] for c in cells.values()), 2),
            "amount": round(sum(c["amount"] for c in cells.values()), 2),
            "dropship_qty": round(sum(c["dropship_qty"] for c in cells.values()), 2),
            "dropship_cogs": round(sum(c["dropship_cogs"] for c in cells.values()), 2),
            "cells": {
                name: {
                    "orders": c["orders"], "qty": round(c["qty"], 2), "unit": _unit(c["units"]),
                    "amount": round(c["amount"], 2),
                    "dropship_qty": round(c["dropship_qty"], 2),
                    "dropship_cogs": round(c["dropship_cogs"], 2),
                }
                for name, c in cells.items()
            },
        })

    cat_map = product_category_map(db)
    spec_cats: dict[str, set[str]] = {}
    for spec, pid in db.execute(
        select(spec_col, OutboundLine.product_id)
        .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(*sale_conds).distinct()
    ):
        c = cat_map.get(pid, "")
        if c:
            spec_cats.setdefault(spec, set()).add(c)

    spec_cols = sorted(specs.values(), key=lambda x: (-x["orders"], -x["qty"]))
    return {
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": {"key": key, "name": current_warehouse_name(key)},
        "specs": [
            {
                "name": s["name"], "orders": s["orders"], "days": s["days"],
                "category": "/".join(sorted(spec_cats.get(s["name"]) or [])),
                "qty": round(s["qty"], 2), "unit": _unit(s["units"]), "amount": round(s["amount"], 2),
                "dropship_qty": round(s["dropship_qty"], 2), "dropship_cogs": round(s["dropship_cogs"], 2),
            }
            for s in spec_cols
        ],
        "rows": out_rows,
        "totals": {
            "orders": sum(int(v) for v in day_orders.values()),
            "days": len(days),
            "spec_count": len(specs),
            "qty": round(sum(x["qty"] for x in out_rows), 2),
            "amount": round(sum(x["amount"] for x in out_rows), 2),
            "dropship_qty": round(sum(x["dropship_qty"] for x in out_rows), 2),
            "dropship_cogs": round(sum(x["dropship_cogs"] for x in out_rows), 2),
        },
    }


def _sales_by_spec_all(date_from: str, date_to: str) -> dict:
    """全仓合计的出库明细：把各分仓的「日期 × 规格」结果按同一天/同一规格累加。"""
    parts, failed = _each_warehouse(lambda db, key, name: _sales_by_spec_of(db, date_from, date_to, key))

    def _fresh():
        return {"orders": 0, "qty": 0.0, "amount": 0.0, "unit": "", "dropship_qty": 0.0, "dropship_cogs": 0.0}

    days: dict[str, dict] = {}
    spec_cats: dict[str, set[str]] = {}
    totals = {"orders": 0, "qty": 0.0, "amount": 0.0, "dropship_qty": 0.0, "dropship_cogs": 0.0}
    for p in parts:
        for sp in p.get("specs") or []:
            nm = sp.get("name") or ""
            for c in str(sp.get("category") or "").split("/"):
                if c.strip():
                    spec_cats.setdefault(nm, set()).add(c.strip())
        t = p.get("totals") or {}
        totals["orders"] += int(t.get("orders") or 0)
        for f in ("qty", "amount", "dropship_qty", "dropship_cogs"):
            totals[f] += float(t.get(f) or 0)
        for r in p.get("rows") or []:
            d = days.setdefault(r.get("date") or "", {"date": r.get("date") or "", "orders": 0, "cells": {}})
            d["orders"] += int(r.get("orders") or 0)
            for name, c in (r.get("cells") or {}).items():
                cell = d["cells"].setdefault(name, _fresh())
                cell["orders"] += int(c.get("orders") or 0)
                for f in ("qty", "amount", "dropship_qty", "dropship_cogs"):
                    cell[f] += float(c.get(f) or 0)
                if not cell["unit"] and c.get("unit"):
                    cell["unit"] = c["unit"]

    spec_acc: dict[str, dict] = {}
    rows: list[dict] = []
    for date in sorted(days, reverse=True):
        d = days[date]
        for name, c in d["cells"].items():
            acc = spec_acc.setdefault(name, {**_fresh(), "name": name, "days": set()})
            acc["orders"] += c["orders"]
            for f in ("qty", "amount", "dropship_qty", "dropship_cogs"):
                acc[f] += c[f]
            if not acc["unit"] and c["unit"]:
                acc["unit"] = c["unit"]
            acc["days"].add(date)
        rows.append({
            "date": date,
            "orders": d["orders"],
            "qty": round(sum(c["qty"] for c in d["cells"].values()), 2),
            "amount": round(sum(c["amount"] for c in d["cells"].values()), 2),
            "dropship_qty": round(sum(c["dropship_qty"] for c in d["cells"].values()), 2),
            "dropship_cogs": round(sum(c["dropship_cogs"] for c in d["cells"].values()), 2),
            "cells": {
                n: {
                    "orders": c["orders"], "qty": round(c["qty"], 2), "unit": c["unit"],
                    "amount": round(c["amount"], 2),
                    "dropship_qty": round(c["dropship_qty"], 2),
                    "dropship_cogs": round(c["dropship_cogs"], 2),
                }
                for n, c in d["cells"].items()
            },
        })

    spec_cols = sorted(spec_acc.values(), key=lambda x: (-len(x["days"]), -x["qty"]))
    return {
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": {"key": ALL_WH, "name": "全仓合计"},
        "is_all": True,
        "warehouse_count": len(parts),
        "failed": failed,
        "specs": [
            {
                "name": x["name"], "orders": x["orders"], "days": len(x["days"]),
                "category": "/".join(sorted(spec_cats.get(x["name"]) or [])),
                "qty": round(x["qty"], 2), "unit": x["unit"], "amount": round(x["amount"], 2),
                "dropship_qty": round(x["dropship_qty"], 2), "dropship_cogs": round(x["dropship_cogs"], 2),
            }
            for x in spec_cols
        ],
        "rows": rows,
        "totals": {
            "orders": totals["orders"],
            "days": len(days),
            "spec_count": len(spec_cols),
            "qty": round(totals["qty"], 2),
            "amount": round(totals["amount"], 2),
            "dropship_qty": round(totals["dropship_qty"], 2),
            "dropship_cogs": round(totals["dropship_cogs"], 2),
        },
    }


@router.get("/report/inventory-consumption")
def inventory_consumption(
    date_from: str = "",
    date_to: str = "",
    wh: str = "",
    scope: str = "all",
    business: str = "",
    goods_only: bool = False,
    exclude_delivery: bool = False,
    db: Session = Depends(get_db_wh),
    user: User = Depends(get_current_user),
):
    """库存消耗排行（按类别细分）：包材 / 快递费 / 商品库存 / 人工。

    口径：
    - 包材：move_type='pack_out' 的负向实物消耗（出库关联结算 + 入仓随货包材）；
    - 快递费 / 人工：move_type='work' 的正向工作量（出库自动结算的快递费、打包人工）；
    - 商品库存：move_type='out' 的负向消耗（出库销售扣减的库存商品 + 入仓发货）；
    与 sales-by-spec 一致，统计区间内全部单据，不区分是否已收款。
    """
    if scope not in ("all", "normal_outbound", "delivery", "recovery"):
        raise HTTPException(status_code=400, detail="未知统计范围")
    if business and business not in ("all", "stock", "dropship", "delivery", "brush", "recovery"):
        raise HTTPException(status_code=400, detail="未知业务来源")
    if wh == ALL_WH:
        return _inventory_consumption_all(date_from, date_to, scope, business, goods_only, exclude_delivery)
    return _inventory_consumption_of(db, date_from, date_to, resolve_key(wh), scope, business, goods_only, exclude_delivery)


def _goods_ledger_page(db: Session, key: str, date_from: str, date_to: str,
                       cursor_date: str, cursor_wh: str, cursor_id: int, limit: int,
                       product_name: str = "", product_category: str = "", product_unit: str = "") -> list[dict]:
    category = func.trim(func.coalesce(Product.category, ""))
    q = select(StockMovement.id, StockMovement.date, StockMovement.quantity_base, StockMovement.amount,
               Product.name, Product.category, Product.base_unit, Outbound.code)\
        .select_from(StockMovement).join(Product, Product.id == StockMovement.product_id)\
        .join(Outbound, Outbound.id == StockMovement.ref_id)\
        .where(StockMovement.ref_type == "outbound", StockMovement.move_type == "out",
               StockMovement.quantity_base < 0, Product.product_type == "stock", category != "",
               ~category.in_(tuple(PACK_COST_CATS)), _shared_consumption_condition("stock", False))
    if date_from:
        q = q.where(StockMovement.date >= date_from)
    if date_to:
        q = q.where(StockMovement.date <= date_to)
    if product_name:
        q = q.where(func.trim(Product.name) == product_name, category == product_category,
                    func.coalesce(func.nullif(func.trim(Product.default_unit), ""), func.trim(Product.base_unit)) == product_unit)
    if cursor_date:
        same_day = (literal(key) < cursor_wh) if key != cursor_wh else StockMovement.id < cursor_id
        q = q.where(or_(StockMovement.date < cursor_date, and_(StockMovement.date == cursor_date, same_day)))
    q = q.order_by(StockMovement.date.desc(), StockMovement.id.desc()).limit(limit)
    return [{"warehouse": current_warehouse_name(key), "warehouse_key": key, "id": mid, "date": day,
             "code": code, "product": name, "category": cat, "unit": unit,
             "quantity": abs(float(qty or 0)), "amount": float(amount or 0)}
            for mid, day, qty, amount, name, cat, unit, code in db.execute(q)]


@router.get("/report/inventory-goods-ledger")
def inventory_goods_ledger(date_from: str = "", date_to: str = "", wh: str = "", cursor_date: str = "",
                           cursor_wh: str = "", cursor_id: int = 0, limit: int = 100,
                           product_name: str = "", category: str = "", product_unit: str = "",
                           db: Session = Depends(get_db_wh), user: User = Depends(get_current_user)):
    """正常出库的纯商品库存流水，按流水日期及分仓、流水 ID 倒序分页。"""
    if limit < 1 or limit > 500 or (cursor_date and (not cursor_wh or cursor_id < 1)):
        raise HTTPException(status_code=400, detail="分页参数无效")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    def page(session, key):
        return _goods_ledger_page(session, key, date_from, date_to, cursor_date, cursor_wh, cursor_id, limit + 1,
                                  product_name, category, product_unit)
    if wh == ALL_WH:
        parts, failed = _each_warehouse(lambda session, key, name: page(session, key))
        rows = sorted((r for part in parts for r in part), key=lambda r: (r["date"], r["warehouse_key"], r["id"]), reverse=True)
    else:
        rows, failed = page(db, resolve_key(wh)), []
    more = len(rows) > limit
    rows = rows[:limit]
    last = rows[-1] if more else None
    cursor = {"cursor_date": last["date"], "cursor_wh": last["warehouse_key"], "cursor_id": last["id"]} if last else None
    return {"items": rows, "next_cursor": cursor, "failed": failed}


def _material_ledger_page(
    db: Session,
    key: str,
    date_from: str,
    date_to: str,
    cursor_date: str,
    cursor_wh: str,
    cursor_id: int,
    limit: int,
    *,
    business: str = "all",
    exclude_delivery: bool = True,
    product_name: str = "",
    sub_category_code: str = "",
) -> list[dict]:
    from ..finance.classification import classify_material_subcategory

    conds = [
        StockMovement.move_type == "pack_out",
        StockMovement.quantity_base < 0,
        StockMovement.ref_type.in_(("outbound", "warehouse_in", "warehouse_in_goods")),
        _shared_consumption_condition(business or "all", exclude_delivery),
    ]
    if date_from:
        conds.append(StockMovement.date >= date_from)
    if date_to:
        conds.append(StockMovement.date <= date_to)
    if product_name:
        conds.append(func.trim(Product.name) == product_name.strip())
    if cursor_date:
        same_day = (literal(key) < cursor_wh) if key != cursor_wh else StockMovement.id < cursor_id
        conds.append(or_(StockMovement.date < cursor_date, and_(StockMovement.date == cursor_date, same_day)))

    q = (
        select(
            StockMovement.id,
            StockMovement.date,
            StockMovement.ref_type,
            StockMovement.ref_id,
            StockMovement.quantity_base,
            StockMovement.amount,
            StockMovement.remark,
            Product.name,
            Product.category,
            Product.sub_category_code,
            Product.default_unit,
            Product.base_unit,
            Product.conversions,
        )
        .select_from(StockMovement)
        .join(Product, Product.id == StockMovement.product_id)
        .where(*conds)
        .order_by(StockMovement.date.desc(), StockMovement.id.desc())
        .limit(limit * 3 if sub_category_code else limit)
    )
    rows_raw = db.execute(q).all()
    ob_ids = {int(r[3]) for r in rows_raw if r[2] == "outbound" and r[3]}
    wi_ids = {int(r[3]) for r in rows_raw if r[2] in ("warehouse_in", "warehouse_in_goods") and r[3]}
    ob_codes = dict(db.execute(select(Outbound.id, Outbound.code).where(Outbound.id.in_(ob_ids))).all()) if ob_ids else {}
    wi_codes = dict(db.execute(select(WarehouseIn.id, WarehouseIn.code).where(WarehouseIn.id.in_(wi_ids))).all()) if wi_ids else {}

    out: list[dict] = []
    for mid, day, rtype, rid, qbase, amt, rmk, pname, pcat, psub, dunit, bunit, conv in rows_raw:
        cls = classify_material_subcategory(pname or "", pcat or "", psub or "")
        if sub_category_code and cls["code"] != sub_category_code:
            continue
        du = (dunit or "").strip() or (bunit or "").strip()
        factor = 1.0
        if du and du != (bunit or "").strip():
            try:
                factor = float((conv or {}).get(du) or 1.0) or 1.0
            except Exception:
                factor = 1.0
        qty_disp = round(abs(float(qbase or 0.0)) / factor, 4)
        code = ob_codes.get(int(rid or 0), "") if rtype == "outbound" else wi_codes.get(int(rid or 0), "")
        out.append({
            "warehouse": current_warehouse_name(key),
            "warehouse_key": key,
            "id": int(mid),
            "date": day,
            "ref_type": rtype,
            "code": code or f"#{rid or mid}",
            "product": (pname or "").strip(),
            "product_name": (pname or "").strip(),
            "sub_category_code": cls["code"],
            "sub_category_name": cls["name"],
            "unit": du,
            "quantity": qty_disp,
            "amount": round(float(amt or 0.0), 2),
            "remark": (rmk or "").strip(),
        })
        if len(out) >= limit:
            break
    return out


@router.get("/report/inventory-material-ledger")
def inventory_material_ledger(
    date_from: str = "",
    date_to: str = "",
    wh: str = "",
    business: str = "all",
    exclude_delivery: bool = True,
    product_name: str = "",
    sub_category_code: str = "",
    cursor_date: str = "",
    cursor_wh: str = "",
    cursor_id: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db_wh),
    user: User = Depends(get_current_user),
):
    """包材/耗材实物扣减逐笔流水（支持按二级分组如 carton 纸箱或具体型号穿透，严格遵循排除入仓送货）。"""
    if limit < 1 or limit > 500 or (cursor_date and (not cursor_wh or cursor_id < 1)):
        raise HTTPException(status_code=400, detail="分页参数无效")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    if business not in ("all", "stock", "dropship", "delivery", "brush", "recovery"):
        raise HTTPException(status_code=400, detail="未知业务来源")

    def page(session, key):
        return _material_ledger_page(
            session, key, date_from, date_to, cursor_date, cursor_wh, cursor_id, limit + 1,
            business=business, exclude_delivery=exclude_delivery,
            product_name=product_name, sub_category_code=sub_category_code,
        )

    if wh == ALL_WH:
        parts, failed = _each_warehouse(lambda session, key, name: page(session, key))
        rows = sorted((r for part in parts for r in part), key=lambda r: (r["date"], r["warehouse_key"], r["id"]), reverse=True)
    else:
        rows, failed = page(db, resolve_key(wh)), []
    more = len(rows) > limit
    rows = rows[:limit]
    last = rows[-1] if more else None
    cursor = {"cursor_date": last["date"], "cursor_wh": last["warehouse_key"], "cursor_id": last["id"]} if last else None
    return {"items": rows, "next_cursor": cursor, "failed": failed}


_CONSUME_KIND_ORDER = {"包材": 0, "快递费": 1, "商品库存": 2, "人工": 3}


def _financial_basis_of(db: Session, date_from: str, date_to: str, key: str) -> dict:
    """按单据来源分别汇总。优先读取 basis_day 日粒度快照，未就绪或内存库无缝回退实时 SQL。"""
    bind_url = str(getattr(db.get_bind(), "url", "") or "")
    if bind_url.startswith("sqlite:///") and ":memory:" not in bind_url:
        try:
            from ..finance.snapshot import read_basis_range

            snap = read_basis_range(key, date_from, date_to)
            if snap is not None:
                return {"warehouse": {"key": key, "name": current_warehouse_name(key)}, **snap}
        except Exception:
            pass
    brush = or_(brush_adjust_sql(Outbound) != 0,
                *[func.coalesce(Outbound.remark, "").like(f"%{w}%") for w in BRUSH_WAREHOUSES])
    recovery = func.coalesce(Outbound.remark, "").like("货款回收%")
    business = case((brush, "brush"), (recovery, "recovery"),
                    (func.coalesce(OutboundLine.is_dropship, 0) == 1, "dropship"), else_="stock")
    payment = case((func.coalesce(Outbound.pay_status, PAID) == "unpaid", "unpaid"), else_="included")
    q = select(business, payment, func.count(OutboundLine.id),
               func.coalesce(func.sum(OutboundLine.amount), 0),
               func.coalesce(func.sum(func.coalesce(OutboundLine.gross_sales, OutboundLine.amount)), 0),
               func.coalesce(func.sum(OutboundLine.cogs), 0))\
        .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)\
        .where(OutboundLine.line_type == "sale")
    for dt, model in ((Outbound.date, Outbound),):
        if date_from:
            q = q.where(dt >= date_from)
        if date_to:
            q = q.where(dt <= date_to)
    sales = [{"business": b, "payment": p, "lines": int(n), "sales_net": round(float(a), 2),
              "sales_gross": round(float(g), 2), "goods_cost": round(float(c), 2)}
             for b, p, n, a, g, c in db.execute(q.group_by(business, payment))]
    linked = WarehouseIn.stock_product_id.is_not(None)
    wi = select(func.count(), func.coalesce(func.sum(WarehouseIn.amount), 0),
                func.coalesce(func.sum(WarehouseIn.cogs), 0),
                func.coalesce(func.sum(WarehouseIn.freight_total), 0),
                func.coalesce(func.sum(WarehouseIn.pack_cost), 0),
                func.coalesce(func.sum(WarehouseIn.fixed_total), 0))\
        .group_by(func.coalesce(WarehouseIn.pay_status, PAID) == "unpaid", linked)
    wi = wi.add_columns(func.coalesce(WarehouseIn.pay_status, PAID) == "unpaid", linked)
    if date_from:
        wi = wi.where(WarehouseIn.date >= date_from)
    if date_to:
        wi = wi.where(WarehouseIn.date <= date_to)
    inbound = [{"payment": "unpaid" if unpaid else "included", "linked": bool(is_linked), "lines": int(n),
                "delivery_net": round(float(a), 2), "goods_cost": round(float(c), 2),
                "freight": round(float(f), 2), "pack": round(float(p), 2), "fixed": round(float(t), 2)}
               for n, a, c, f, p, t, unpaid, is_linked in db.execute(wi)]
    # 库存流水按流水日期统计，保留未匹配单据与不同来源，供核对成本快照。
    normal = and_(Outbound.id.is_not(None), func.coalesce(Outbound.pay_status, PAID) != "unpaid", ~brush, ~recovery)
    source = case((StockMovement.ref_type == "warehouse_in_goods", "delivery"),
                  (StockMovement.ref_type == "outbound", case((normal, "stock"),
                   (brush, "brush"), (recovery, "recovery"), else_="other")), else_="other")
    moves = select(source, func.count(), func.coalesce(func.sum(StockMovement.amount), 0))\
        .select_from(StockMovement).outerjoin(Outbound, and_(StockMovement.ref_type == "outbound",
                                                        Outbound.id == StockMovement.ref_id))\
        .where(StockMovement.move_type == "out", StockMovement.quantity_base < 0,
               StockMovement.ref_type.in_(("outbound", "warehouse_in_goods")))
    if date_from:
        moves = moves.where(StockMovement.date >= date_from)
    if date_to:
        moves = moves.where(StockMovement.date <= date_to)
    inventory = [{"source": s, "count": int(n), "amount": round(float(a), 2)}
                 for s, n, a in db.execute(moves.group_by(source))]
    return {"warehouse": {"key": key, "name": current_warehouse_name(key)}, "sales": sales,
            "delivery": inbound, "inventory": inventory}


@router.get("/report/basis")
def financial_basis(date_from: str = "", date_to: str = "", wh: str = "",
                    db: Session = Depends(get_db_wh), user: User = Depends(get_current_user)):
    """经营口径核对。入仓送货与京东成交分别统计，成交见广告利润。"""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    if wh == ALL_WH:
        rows, failed = _each_warehouse(lambda session, key, name: _financial_basis_of(session, date_from, date_to, key))
    else:
        rows, failed = [_financial_basis_of(db, date_from, date_to, resolve_key(wh))], []
    return {"date_from": date_from, "date_to": date_to, "warehouses": rows, "failed": failed}


def _basis_differences_of(db: Session, date_from: str, date_to: str, key: str, source: str) -> list:
    """按单据关联流水，使用原始金额比较。按单据日期筛选，保留未关联流水的单据。"""
    ref = "outbound" if source == "stock" else "warehouse_in_goods"
    movement = select(StockMovement.ref_id.label("id"), func.sum(StockMovement.amount).label("amount"))\
        .where(StockMovement.ref_type == ref, StockMovement.move_type == "out", StockMovement.quantity_base < 0)\
        .group_by(StockMovement.ref_id).subquery()
    if source == "stock":
        brush = or_(brush_adjust_sql(Outbound) != 0,
                    *[func.coalesce(Outbound.remark, "").like(f"%{w}%") for w in BRUSH_WAREHOUSES])
        cost = select(OutboundLine.outbound_id.label("id"), func.sum(OutboundLine.cogs).label("amount"))\
            .where(OutboundLine.line_type == "sale", func.coalesce(OutboundLine.is_dropship, 0) == 0)\
            .group_by(OutboundLine.outbound_id).subquery()
        q = select(Outbound.code, Outbound.date, cost.c.amount, movement.c.amount)\
            .select_from(Outbound).join(cost, cost.c.id == Outbound.id)\
            .outerjoin(movement, movement.c.id == Outbound.id)\
            .where(func.coalesce(Outbound.pay_status, PAID) != "unpaid", ~brush,
                   ~func.coalesce(Outbound.remark, "").like("货款回收%"))
        dt, cost_col = Outbound.date, cost.c.amount
    else:
        q = select(WarehouseIn.code, WarehouseIn.date, WarehouseIn.cogs, movement.c.amount)\
            .select_from(WarehouseIn).outerjoin(movement, movement.c.id == WarehouseIn.id)\
            .where(func.coalesce(WarehouseIn.pay_status, PAID) != "unpaid", WarehouseIn.stock_product_id.is_not(None))
        dt, cost_col = WarehouseIn.date, WarehouseIn.cogs
    diff = func.coalesce(cost_col, 0) - func.coalesce(movement.c.amount, 0)
    q = q.where(func.abs(diff) >= 0.005)
    if date_from:
        q = q.where(dt >= date_from)
    if date_to:
        q = q.where(dt <= date_to)
    return [{"warehouse": current_warehouse_name(key), "code": code, "date": date,
             "document_cost": round(float(c or 0), 2), "movement_cost": None if m is None else round(float(m), 2),
             "difference": round(float(c or 0) - float(m or 0), 4)}
            for code, date, c, m in db.execute(q.order_by(func.abs(diff).desc()).limit(50))]


@router.get("/report/basis/differences")
def financial_basis_differences(date_from: str = "", date_to: str = "", wh: str = "", source: str = "stock",
                                db: Session = Depends(get_db_wh), user: User = Depends(get_current_user)):
    if source not in ("stock", "delivery"):
        raise HTTPException(status_code=400, detail="未知业务来源")
    if wh == ALL_WH:
        parts, failed = _each_warehouse(lambda session, key, name: _basis_differences_of(session, date_from, date_to, key, source))
        rows = sorted((r for part in parts for r in part), key=lambda r: abs(r["difference"]), reverse=True)[:50]
    else:
        rows, failed = _basis_differences_of(db, date_from, date_to, resolve_key(wh), source), []
    return {"rows": rows, "failed": failed, "limit": 50}


def _purchase_components_of(db: Session, date_from: str, date_to: str, key: str) -> dict:
    """只读追溯正常库存出库。无法与实际流水金额吻合的部分保留为未拆分。"""
    brush = or_(brush_adjust_sql(Outbound) != 0,
                *[func.coalesce(Outbound.remark, "").like(f"%{w}%") for w in BRUSH_WAREHOUSES])
    conditions = [func.coalesce(Outbound.pay_status, PAID) != "unpaid", ~brush,
                  ~func.coalesce(Outbound.remark, "").like("货款回收%")]
    if date_from:
        conditions.append(Outbound.date >= date_from)
    if date_to:
        conditions.append(Outbound.date <= date_to)
    cost = float(db.scalar(select(func.coalesce(func.sum(OutboundLine.cogs), 0))
        .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(*conditions, OutboundLine.line_type == "sale", func.coalesce(OutboundLine.is_dropship, 0) == 0)) or 0)
    targets = db.execute(select(StockMovement.id, StockMovement.product_id, StockMovement.amount)
        .select_from(StockMovement).join(Outbound, Outbound.id == StockMovement.ref_id)
        .where(*conditions, StockMovement.ref_type == "outbound", StockMovement.move_type == "out",
               StockMovement.quantity_base < 0)).all()
    target_ids = {r.id for r in targets}
    product_ids = sorted({r.product_id for r in targets})
    movement_cost = sum(float(r.amount or 0) for r in targets)
    goods = fees = 0.0
    diagnostics = {}
    product_names = {}
    for start in range(0, len(product_ids), 100):
        ids = product_ids[start:start + 100]
        fee_rows = db.execute(select(Inbound.fee_for_id, func.sum(
            func.coalesce(Inbound.freight, 0) + func.coalesce(Inbound.handling, 0) + func.coalesce(Inbound.fee, 0)))
            .where(Inbound.fee_for_id.in_(select(Inbound.id).where(Inbound.product_id.in_(ids))),
                   Inbound.fee_in_cost.is_(True), Inbound.is_return.is_(False)).group_by(Inbound.fee_for_id))
        linked = {rid: float(v or 0) for rid, v in fee_rows}
        components = {}
        for rid, base, freight, handling, fee in db.execute(select(
                Inbound.id, Inbound.total_amount, Inbound.freight, Inbound.handling, Inbound.fee)
                .where(Inbound.product_id.in_(ids), Inbound.quantity_base > 0, Inbound.is_return.is_(False))):
            components[rid] = (float(base or 0), float(freight or 0) + float(handling or 0) + float(fee or 0) + linked.get(rid, 0))
        # 与库存重放一致，按商品、业务日期、流水 ID 排序。订单商品的 work 不参与 FIFO。
        products = db.execute(select(Product.id, Product.product_type, Product.name).where(Product.id.in_(ids))).all()
        types = {p.id: p.product_type for p in products}
        product_names.update({p.id: p.name for p in products})
        moves = db.execute(select(StockMovement.id, StockMovement.product_id, StockMovement.move_type,
                                  StockMovement.quantity_base, StockMovement.amount, StockMovement.ref_type,
                                  StockMovement.ref_id, StockMovement.cost_locked, StockMovement.remark, StockMovement.date)
            .where(StockMovement.product_id.in_(ids))
            .order_by(StockMovement.product_id, StockMovement.date, StockMovement.id))
        from itertools import groupby
        for pid, group in groupby(moves, key=lambda r: r.product_id):
            history = (m for m in group if not (types.get(pid) == "order" and m.move_type == "work"))
            result = replay_cost_components(history, components, target_ids, diagnostics)
            for g, f, _ in result.values():
                goods += g
                fees += f
    unknown = movement_cost - goods - fees
    for entry in diagnostics.values():
        for sample in entry["samples"]:
            sample["product_name"] = product_names.get(sample["product_id"])
    diag = {k: {"count": v["count"], "amount": round(v["amount"], 2), "samples": v["samples"]}
            for k, v in diagnostics.items()}
    remainder = round(unknown - sum(v["amount"] for v in diagnostics.values()), 2)
    if abs(remainder) >= 0.005:
        diag["other"] = {"count": 0, "amount": remainder}
    return {"warehouse": current_warehouse_name(key), "sales_cost": round(cost, 2),
            "movement_cost": round(movement_cost, 2), "purchase_goods": round(goods, 2),
            "capitalized_fees": round(fees, 2), "unallocated": round(unknown, 2),
            "document_adjustment": round(cost - movement_cost, 2), "unallocated_reasons": diag}


@router.get("/report/basis/purchase-components")
def financial_purchase_components(date_from: str = "", date_to: str = "", wh: str = "",
                                  db: Session = Depends(get_db_wh), user: User = Depends(get_current_user)):
    if not date_from or not date_to or date_from > date_to:
        raise HTTPException(status_code=400, detail="请先选择有效的起止日期")
    if wh == ALL_WH:
        rows, failed = _each_warehouse(lambda session, key, name: _purchase_components_of(session, date_from, date_to, key))
    else:
        rows, failed = [_purchase_components_of(db, date_from, date_to, resolve_key(wh))], []
    return {"warehouses": rows, "failed": failed}


def _consume_kind_of(move_type: str, category: str) -> str:
    """把库存流水归类为消耗排行里的细分类型。"""
    if move_type == "pack_out":
        return "包材"
    if move_type == "out":
        return "商品库存"
    if move_type == "work":
        c = (category or "").strip()
        if c == "快递":
            return "快递费"
        if c == "人工":
            return "人工"
        return c or "其他"
    return "其他"


def _consume_kind_order(kind: str) -> int:
    return _CONSUME_KIND_ORDER.get(kind, 99)


def _shared_consumption_condition(business: str, exclude_delivery: bool):
    """商品页共享业务筛选。库存扣减按关联销售行归属，无法拆分的混合单费用不强行归类。"""
    brush = or_(brush_adjust_sql(Outbound) != 0,
                *[func.coalesce(Outbound.remark, "").like(f"%{w}%") for w in BRUSH_WAREHOUSES])
    recovery = func.coalesce(Outbound.remark, "").like("货款回收%")
    order = [Outbound.id == StockMovement.ref_id, func.coalesce(Outbound.pay_status, PAID) != "unpaid"]
    if business == "brush":
        order.append(brush)
    elif business == "recovery":
        order.extend([~brush, recovery])
    elif business in ("stock", "dropship"):
        order.extend([~brush, ~recovery])
        line, sale = aliased(OutboundLine), aliased(OutboundLine)
        drop = business == "dropship"
        def has_sale(is_drop, product=None):
            q = select(sale.id).where(sale.outbound_id == StockMovement.ref_id, sale.line_type == "sale",
                                     func.coalesce(sale.is_dropship, 0) == int(is_drop))
            if product is not None:
                q = q.where(sale.product_id == product)
            return q.correlate(StockMovement, line).exists()
        direct = select(line.id).where(
            line.id == StockMovement.line_id, line.outbound_id == StockMovement.ref_id,
            or_(and_(line.line_type == "sale", func.coalesce(line.is_dropship, 0) == int(drop)),
                and_(line.line_type == "pack", line.sale_product_id.is_not(None),
                     has_sale(drop, line.sale_product_id), ~has_sale(not drop, line.sale_product_id)))
        ).correlate(StockMovement).exists()
        order.append(or_(direct, and_(has_sale(drop), ~has_sale(not drop))))
    outbound = and_(StockMovement.ref_type == "outbound", select(Outbound.id).where(*order).correlate(StockMovement).exists())
    delivery = and_(StockMovement.ref_type.in_(("warehouse_in", "warehouse_in_goods")),
                    select(WarehouseIn.id).where(WarehouseIn.id == StockMovement.ref_id,
                        func.coalesce(WarehouseIn.pay_status, PAID) != "unpaid").correlate(StockMovement).exists())
    if business == "delivery":
        return delivery
    if business == "all" and not exclude_delivery:
        return or_(outbound, delivery)
    return outbound


def _inventory_consumption_of(db: Session, date_from: str, date_to: str, key: str, scope: str = "all",
                              business: str = "", goods_only: bool = False, exclude_delivery: bool = False) -> dict:
    conds = [
        or_(
            and_(StockMovement.move_type == "pack_out", StockMovement.quantity_base < 0),
            and_(StockMovement.move_type == "work", StockMovement.quantity_base > 0),
            and_(StockMovement.move_type == "out", StockMovement.quantity_base < 0),
        ),
        StockMovement.ref_type.in_(("outbound", "warehouse_in", "warehouse_in_goods")),
    ]
    sales_cost = None
    if business:
        conds.append(_shared_consumption_condition(business, exclude_delivery))
    elif scope == "normal_outbound":
        brush = or_(brush_adjust_sql(Outbound) != 0,
                    *[func.coalesce(Outbound.remark, "").like(f"%{w}%") for w in BRUSH_WAREHOUSES])
        normal_order = select(Outbound.id).where(
            Outbound.id == StockMovement.ref_id,
            func.coalesce(Outbound.pay_status, PAID) != "unpaid",
            ~brush,
            ~func.coalesce(Outbound.remark, "").like("货款回收%"),
        ).correlate(StockMovement).exists()
        conds.extend([StockMovement.ref_type == "outbound", normal_order])
        if goods_only:
            # 销售行与库存商品可能多对多，不能直接作为纯库存金额比较。
            sale_conds = None
        else:
            sale_conds = [OutboundLine.line_type == "sale", func.coalesce(OutboundLine.is_dropship, 0) == 0,
                          func.coalesce(Outbound.pay_status, PAID) != "unpaid", ~brush,
                          ~func.coalesce(Outbound.remark, "").like("货款回收%")]
        if sale_conds is not None:
            if date_from:
                sale_conds.append(Outbound.date >= date_from)
            if date_to:
                sale_conds.append(Outbound.date <= date_to)
            sales_cost = round(float(db.scalar(select(func.coalesce(func.sum(OutboundLine.cogs), 0))
                .select_from(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id)
                .where(*sale_conds)) or 0), 2)
    elif scope == "delivery":
        conds.append(StockMovement.ref_type.in_(("warehouse_in", "warehouse_in_goods")))
    elif scope == "recovery":
        recovery_order = select(Outbound.id).where(
            Outbound.id == StockMovement.ref_id,
            func.coalesce(Outbound.remark, "").like("货款回收%"),
        ).correlate(StockMovement).exists()
        conds.extend([StockMovement.ref_type == "outbound", recovery_order])
    elif exclude_delivery:
        conds.append(StockMovement.ref_type == "outbound")
    if date_from:
        conds.append(StockMovement.date >= date_from)
    if date_to:
        conds.append(StockMovement.date <= date_to)
    agg = db.execute(
        select(
            StockMovement.product_id,
            StockMovement.move_type,
            Product.name,
            Product.category,
            Product.sub_category_code,
            Product.default_unit,
            Product.base_unit,
            Product.conversions,
            Product.product_type,
            func.count(StockMovement.id),
            func.coalesce(func.sum(StockMovement.quantity_base), 0.0),
            func.coalesce(func.sum(StockMovement.amount), 0.0),
        )
        .select_from(StockMovement)
        .join(Product, Product.id == StockMovement.product_id)
        .where(*conds)
        .group_by(
            StockMovement.product_id, StockMovement.move_type,
            Product.name, Product.category, Product.sub_category_code,
            Product.default_unit, Product.base_unit, Product.conversions, Product.product_type,
        )
    ).all()

    from ..finance.classification import (
        aggregate_material_groups,
        classify_material_subcategory,
        list_material_subcategories,
        summarize_unit_quantities,
    )

    items: list[dict] = []
    excluded = {}
    for pid, move_type, name, cat, sub_code, default_unit, base_unit, conversions, product_type, cnt, qty_base, amount in agg:
        if goods_only:
            reason = _pure_goods_exclusion(move_type, cat, product_type)
            if reason:
                item = excluded.setdefault(reason, {"count": 0, "amount": 0.0})
                item["count"] += int(cnt or 0)
                item["amount"] += float(amount or 0)
                continue
        base = (base_unit or "").strip()
        du = (default_unit or "").strip() or base
        factor = 1.0
        if du and du != base:
            try:
                factor = float((conversions or {}).get(du) or 1) or 1.0
            except Exception:
                factor = 1.0
        qty = abs(float(qty_base or 0.0)) / factor
        amt = float(amount or 0.0)
        if qty <= 0 and abs(amt) < 0.005:
            continue
        kind = _consume_kind_of(move_type, cat)
        sub_info = classify_material_subcategory(name or "", cat or "", sub_code or "") if kind == "包材" else None
        items.append({
            "product_id": int(pid),
            "kind": kind,
            "move_type": move_type,
            "name": (name or "").strip() or f"商品#{pid}",
            "category": (cat or "").strip(),
            "sub_category_code": sub_info["code"] if sub_info else "",
            "sub_category_name": sub_info["name"] if sub_info else "",
            "sub_category_source": sub_info["source"] if sub_info else "",
            "unit": du,
            "qty": round(qty, 4),
            "amount": round(amt, 2),
            **({"amount_raw": amt} if goods_only else {}),
            "avg_cost": round(amt / qty, 6) if qty > 0 else 0.0,
            "movement_count": int(cnt or 0),
        })
    items.sort(key=lambda x: (_consume_kind_order(x["kind"]), -x["qty"], -x["amount"], x["name"]))
    mat_groups = aggregate_material_groups(items)
    return {
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": {"key": key, "name": current_warehouse_name(key)},
        "sales_goods_cost": sales_cost,
        "excluded": {k: {"count": v["count"], "amount": round(v["amount"], 2)} for k, v in excluded.items()},
        "items": items,
        "material_groups": mat_groups,
        "material_catalog": list_material_subcategories(),
        "unit_totals": summarize_unit_quantities(items),
        "totals": {
            "item_count": len(items),
            "amount": round(sum(x.get("amount_raw", x["amount"]) for x in items), 2),
            "movement_count": sum(x["movement_count"] for x in items),
        },
    }


def _inventory_consumption_all(date_from: str, date_to: str, scope: str = "all", business: str = "",
                               goods_only: bool = False, exclude_delivery: bool = False) -> dict:
    """全仓合计的库存消耗排行：各分仓独立账套按「商品名 + 分类 + 单位 + 消耗类型」合并后重算平均成本。"""
    parts, failed = _each_warehouse(
        lambda db, key, name: _inventory_consumption_of(db, date_from, date_to, key, scope, business, goods_only, exclude_delivery)
    )
    from ..finance.classification import (
        aggregate_material_groups,
        list_material_subcategories,
        summarize_unit_quantities,
    )

    acc: dict[tuple, dict] = {}
    excluded = {}
    for p in parts:
        for reason, v in (p.get("excluded") or {}).items():
            a = excluded.setdefault(reason, {"count": 0, "amount": 0.0})
            a["count"] += v["count"]
            a["amount"] += v["amount"]
        for it in p.get("items") or []:
            k = (it.get("name") or "", it.get("category") or "", it.get("unit") or "", it.get("kind") or "其他")
            a = acc.get(k)
            if not a:
                a = acc[k] = {
                    "name": k[0], "category": k[1], "unit": k[2], "kind": k[3],
                    "sub_category_code": it.get("sub_category_code") or "",
                    "sub_category_name": it.get("sub_category_name") or "",
                    "sub_category_source": it.get("sub_category_source") or "",
                    "qty": 0.0, "amount": 0.0, "movement_count": 0,
                }
            elif it.get("sub_category_source") == "manual" and a.get("sub_category_source") != "manual":
                a["sub_category_code"] = it.get("sub_category_code") or ""
                a["sub_category_name"] = it.get("sub_category_name") or ""
                a["sub_category_source"] = "manual"
            a["qty"] += float(it.get("qty") or 0.0)
            a["amount"] += float(it.get("amount_raw", it.get("amount")) or 0.0)
            a["movement_count"] += int(it.get("movement_count") or 0)
    items: list[dict] = []
    for a in acc.values():
        qty = round(a["qty"], 4)
        amt = round(a["amount"], 2)
        items.append({
            "product_id": 0,
            "kind": a["kind"],
            "name": a["name"],
            "category": a["category"],
            "sub_category_code": a["sub_category_code"],
            "sub_category_name": a["sub_category_name"],
            "sub_category_source": a["sub_category_source"],
            "unit": a["unit"],
            "qty": qty,
            "amount": amt,
            **({"amount_raw": a["amount"]} if goods_only else {}),
            "avg_cost": round(amt / qty, 6) if qty > 0 else 0.0,
            "movement_count": a["movement_count"],
        })
    items.sort(key=lambda x: (_consume_kind_order(x["kind"]), -x["qty"], -x["amount"], x["name"]))
    mat_groups = aggregate_material_groups(items)
    return {
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": {"key": ALL_WH, "name": "全仓合计"},
        "is_all": True,
        "warehouse_count": len(parts),
        "failed": failed,
        "sales_goods_cost": round(sum(p.get("sales_goods_cost") or 0 for p in parts), 2) if scope == "normal_outbound" else None,
        "excluded": {k: {"count": v["count"], "amount": round(v["amount"], 2)} for k, v in excluded.items()},
        "items": items,
        "material_groups": mat_groups,
        "material_catalog": list_material_subcategories(),
        "unit_totals": summarize_unit_quantities(items),
        "totals": {
            "item_count": len(items),
            "amount": round(sum(x.get("amount_raw", x["amount"]) for x in items), 2),
            "movement_count": sum(x["movement_count"] for x in items),
        },
    }


def _overview_of(db: Session, key: str, name: str, date_from: str, date_to: str, exclude_other: bool = False) -> dict:
    """单个分仓的「收入 / 支出 / 利润」总览（口径与 /report/summary 完全一致：只含已付款单据）。

    exclude_other=True 时不计入其他收支（只看商品售卖利润）。

    全部走 SQL 聚合：全仓总览要为每个分仓各算一遍，以前每仓都把区间内所有单据
    （出库/入库/流水/开支）实例化成 ORM 对象再在 Python 里求和，几秒钟就是这么攒出来的。
    """
    def _date_conds(model):
        c = []
        if date_from:
            c.append(model.date >= date_from)
        if date_to:
            c.append(model.date <= date_to)
        return c

    def paid(model):
        return func.coalesce(model.pay_status, PAID) != "unpaid"

    def unpaid(model):
        return func.coalesce(model.pay_status, PAID) == "unpaid"

    def unpaid_count_sum(model, col, extra=()):
        """未付款单据的 (条数, 金额合计)。"""
        cnt, amt = db.execute(
            select(func.count(), func.coalesce(func.sum(col), 0))
            .where(*_date_conds(model), unpaid(model), *extra)
        ).one()
        return int(cnt), float(amt or 0)

    orders, return_orders, revenue, cogs, brush, settle_total = db.execute(
        # 单数不含退货单（红冲单）；退货单数单列 return_count，与 _summary_of 口径完全一致
        select(func.coalesce(func.sum(_not_return(Outbound)), 0),
               func.coalesce(func.sum(case((Outbound.is_return == True, 1), else_=0)), 0),  # noqa: E712
               func.coalesce(func.sum(_income_expr()), 0),
               func.coalesce(func.sum(Outbound.total_cogs), 0),
               # 芳谊放单仓刷单结算（刷单成本 + 固定费覆盖差），与 /report/summary 同口径
               func.coalesce(func.sum(brush_adjust_sql(Outbound)), 0),
               # 其中客户代收的关联结算（包材/人工/快递费）
               func.coalesce(func.sum(func.coalesce(Outbound.settle_income, 0)), 0))
        .where(*_date_conds(Outbound), paid(Outbound))
    ).one()
    revenue, cogs, brush = float(revenue), float(cogs), round(float(brush), 2)
    settle_total = round(float(settle_total or 0), 2)

    # 入仓（入仓品卖到京东）：与出库同为销售渠道，收入/成本（含固定成本 fixed_total）一并计入，与 /report/summary 一致
    wi_cnt, wi_revenue, wi_cogs = db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(WarehouseIn.amount), 0),
            func.coalesce(func.sum(
                func.coalesce(WarehouseIn.cogs, 0)
                + func.coalesce(WarehouseIn.freight_total, 0)
                + func.coalesce(WarehouseIn.pack_cost, 0)
                + func.coalesce(WarehouseIn.fixed_total, 0)
            ), 0),
        ).where(*_date_conds(WarehouseIn), paid(WarehouseIn))
    ).one()
    wi_cnt, wi_revenue, wi_cogs = int(wi_cnt), float(wi_revenue), float(wi_cogs)
    revenue += wi_revenue
    cogs += wi_cogs

    manual_expense = float(db.execute(
        select(func.coalesce(func.sum(FinanceRecord.amount), 0))
        .where(*_date_conds(FinanceRecord), paid(FinanceRecord),
               FinanceRecord.type == "expense", FinanceRecord.category != "采购支出")
    ).scalar() or 0.0)
    other_raw = round(float(db.execute(
        select(func.coalesce(func.sum(OtherExpense.amount), 0))
        .where(*_date_conds(OtherExpense), paid(OtherExpense),
               # 运费/装卸镜像行（含待摊）已计入或等待计入批次成本，期间费用不重复扣
               func.coalesce(OtherExpense.ref_type, "").notin_([INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF]),
               _not_ad_prepay())   # 广告费充值是预付，广告利润页按实际消耗扣
    ).scalar() or 0.0), 2)
    # 本期进货与 _summary_of 完全同口径：
    #   - 货款 + 运费 + 装卸费 + 手续费；
    #   - 部分付款按 max(0, min(paid_amount, landed)) 计；
    #   - 纳入采购退货（负数 quantity_base 冲减采购额）；
    #   - 纳入已资本化的零数量运费单（abs(quantity_base) <= 1e-9 且 fee_in_cost=True）。
    inbound_landed = (Inbound.total_amount + func.coalesce(Inbound.freight, 0)
                      + func.coalesce(Inbound.handling, 0) + func.coalesce(Inbound.fee, 0))
    inbound_due = inbound_landed + func.coalesce(Inbound.adjust_amount, 0)
    inbound_paid = func.coalesce(Inbound.paid_amount, 0)
    inb_partial = func.coalesce(Inbound.pay_status, PAID) == "partial"
    partial_landed = case(
        (inbound_paid < 0, 0.0),
        (inbound_landed < 0, 0.0),
        (inbound_paid < inbound_landed, inbound_paid),
        else_=inbound_landed,
    )
    inb_amt_expr = case((inb_partial, partial_landed), else_=inbound_landed)
    qty_abs = func.abs(func.coalesce(Inbound.quantity_base, 0))
    is_purchase_row = or_(
        qty_abs > 1e-9,
        and_(qty_abs <= 1e-9, Inbound.fee_in_cost.is_(True)),
    )
    inb_cnt, purchase = db.execute(
        select(
            func.coalesce(func.sum(case((func.coalesce(Inbound.quantity_base, 0) > 0, 1), else_=0)), 0),
            func.coalesce(func.sum(inb_amt_expr), 0),
        )
        .where(*_date_conds(Inbound), paid(Inbound), is_purchase_row)
    ).one()
    purchase = float(purchase)
    stock_value = round(float(db.execute(
        select(func.coalesce(func.sum(Product.stock_value), 0))
    ).scalar() or 0.0), 2)

    other_expense = 0.0 if exclude_other else other_raw
    expense = round(manual_expense + other_expense, 2)
    gross = round(revenue - cogs - brush, 2)
    net_profit = round(gross - expense, 2)

    # 待付款/待收款：与 _pending_stats 同口径（按来源单据算，避免自动流水重复计）
    ib_c, ib_a = unpaid_count_sum(Inbound, Inbound.total_amount)
    # 部分付款：未付余额（应付合计 - 已付）也计进待付款
    pb_c, pb_a = db.execute(
        select(func.count(), func.coalesce(func.sum(
            case((inbound_due > inbound_paid, inbound_due - inbound_paid), else_=0)
        ), 0)).where(*_date_conds(Inbound), inb_partial)
    ).one()
    ib_c, ib_a = ib_c + int(pb_c), ib_a + float(pb_a or 0)
    oe_c, oe_a = unpaid_count_sum(OtherExpense, OtherExpense.amount)
    fi_out_c, fi_out_a = unpaid_count_sum(FinanceRecord, FinanceRecord.amount,
                                          (FinanceRecord.type == "expense", FinanceRecord.ref_type == "manual"))
    # 待收（未回款）：应收口径与出库单「实收金额」一致（含客户代收的包材/人工/快递费）
    ob_c, ob_a = unpaid_count_sum(Outbound, _income_expr())
    fi_in_c, fi_in_a = unpaid_count_sum(FinanceRecord, FinanceRecord.amount,
                                        (FinanceRecord.type == "income", FinanceRecord.ref_type == "manual"))
    # 待收：未回款的入仓单（入仓也是销售渠道，应收口径与出库一致）
    wi_un_c, wi_un_a = unpaid_count_sum(WarehouseIn, WarehouseIn.amount)

    return {
        "key": key,
        "name": name,
        "revenue": round(revenue, 2),
        # 其中：客户随货款一起付的关联结算（包材/人工/快递费）
        "settle_income": settle_total,
        "cogs": round(cogs, 2),
        # 入仓（入仓品卖到京东）：上面的 revenue/cogs 已包含它，这里单列便于核对
        "warehouse_in_revenue": round(wi_revenue, 2),
        "warehouse_in_cogs": round(wi_cogs, 2),
        "brush_cost": brush,
        "gross": gross,
        "expense": expense,
        "other_expense": other_expense,
        "manual_expense": round(manual_expense, 2),
        "exclude_other_expense": bool(exclude_other),
        "excluded_other_expense": other_raw,
        "purchase": round(purchase, 2),
        # 全部支出 = 采购 + 其他收支 + 手工记账 + 刷单成本（与单仓 /report/summary 同口径）
        "total_expense": round(purchase + expense + brush, 2),
        "net_profit": net_profit,
        "orders": int(orders),
        "order_count": int(orders),
        "return_count": int(return_orders),
        "inbounds": int(inb_cnt),
        "warehouse_ins": wi_cnt,
        "stock_value": stock_value,
        "pending": {
            "payables_count": ib_c + oe_c + fi_out_c,
            "payables_amount": round(ib_a + oe_a + fi_out_a, 2),
            "receivables_count": ob_c + fi_in_c + wi_un_c,
            "receivables_amount": round(ob_a + fi_in_a + wi_un_a, 2),
        },
    }


@router.get("/report/all-warehouses")
def all_warehouses(
    date_from: str = "",
    date_to: str = "",
    exclude_other: int = 1,   # 1 = 排除「其他收支」（与 /report/summary 同口径）
    user: User = Depends(get_current_user),
):
    """全仓总览：把所有分仓的收入 / 支出 / 利润汇总成一张表 + 合计。"""
    res = _heavy_cached(
        ("all-warehouses", date_from, date_to, int(exclude_other)),
        lambda: _all_warehouses_impl(date_from, date_to, bool(exclude_other)),
        warehouse_key=ALL_WH,
    )
    # 会话相关的 current 分仓不写入共享缓存，返回前动态注入，防止跨用户工作仓串台
    return {**res, "current": resolve_key("")}


def _all_warehouses_impl(date_from: str, date_to: str, exclude_other: bool) -> dict:
    """全仓总览的实际计算（逐仓查询后累加）。

    每个分仓是**独立账套**（独立 db 文件），因此逐个分仓查询后累加；某个仓读不出来只标记该行，
    不影响其他仓（例如刚建仓、文件缺失）。
    """
    items: list[dict] = []
    for w in get_warehouses():
        key, name = w["key"], w.get("name", w["key"])
        db = None
        try:
            db = get_sessionmaker(key)()
            items.append(_overview_of(db, key, name, date_from, date_to, bool(exclude_other)))
        except Exception as e:  # 单个仓失败不拖累整体
            print(f"[全仓总览] {key} 读取失败:", e)
            items.append({"key": key, "name": name, "error": f"读取失败：{e}"})
        finally:
            if db is not None:
                db.close()

    ok = [x for x in items if "error" not in x]
    failed = [
        {"key": x["key"], "name": x["name"], "error": x["error"]}
        for x in items if "error" in x
    ]

    def s(field: str) -> float:
        return round(sum(float(x.get(field) or 0) for x in ok), 2)

    def p(field: str) -> float:
        return round(sum(float((x.get("pending") or {}).get(field) or 0) for x in ok), 2)

    total_orders = int(sum(int(x.get("orders") or 0) for x in ok))
    total_returns = int(sum(int(x.get("return_count") or 0) for x in ok))
    total = {
        "revenue": s("revenue"),
        "cogs": s("cogs"),
        # 入仓（入仓品卖到京东）：各分仓已按同口径并入 revenue/cogs，这里只相加
        "warehouse_in_revenue": s("warehouse_in_revenue"),
        "warehouse_in_cogs": s("warehouse_in_cogs"),
        # 刷单结算（芳谊放单仓）：各分仓已扣减，这里只相加
        "brush_cost": s("brush_cost"),
        "gross": s("gross"),
        "expense": s("expense"),
        "other_expense": s("other_expense"),
        "manual_expense": s("manual_expense"),
        "excluded_other_expense": s("excluded_other_expense"),
        "purchase": s("purchase"),
        "total_expense": s("total_expense"),
        "net_profit": s("net_profit"),
        "orders": total_orders,
        "order_count": total_orders,
        "return_count": total_returns,
        "inbounds": int(sum(int(x.get("inbounds") or 0) for x in ok)),
        "warehouse_ins": int(sum(int(x.get("warehouse_ins") or 0) for x in ok)),
        "stock_value": s("stock_value"),
        "warehouse_count": len(ok),
        "pending": {
            "payables_count": int(p("payables_count")),
            "payables_amount": p("payables_amount"),
            "receivables_count": int(p("receivables_count")),
            "receivables_amount": p("receivables_amount"),
        },
    }
    return {
        "date_from": date_from,
        "date_to": date_to,
        "exclude_other_expense": bool(exclude_other),
        "failed": failed,
        "items": items,
        "total": total,
        "meta": build_report_meta(
            basis="warehouse_overview",
            date_basis="business_date",
            warehouse_scope=ALL_WH,
            includes_hq=False,
            data_version=get_finance_version(ALL_WH),
            expected_warehouses=len(items),
            loaded_warehouses=len(ok),
            failed_warehouses=failed,
            warnings=[],
        ),
    }


@router.get("/finance")
def list_finance(
    date_from: str = "",
    date_to: str = "",
    wh: str = "",   # 可选：查看指定分仓（与 /report/summary 的 wh 保持一致）；wh=all = 全仓流水
    limit: int = 0,   # >0 时只回传该窗口（返回 {rows,total}）；0 = 全量数组（兼容移动端旧调用）
    offset: int = 0,
    db: Session = Depends(get_db_wh),
    user: User = Depends(get_current_user),
):
    lim = int(limit or 0)
    off = max(0, int(offset or 0))
    # 单仓分页：直接在 SQL 层执行 COUNT(*) + LIMIT/OFFSET，
    # 避免先把整月 5~6 万条流水全拉进 Python 构造成 dict 再切片丢弃（且因超 2000 条不进缓存反复重算）。
    if wh != ALL_WH and lim > 0:
        wh_key = resolve_key(wh)
        def _page():
            total = int(db.execute(
                _date_filter(select(func.count()).select_from(FinanceRecord), date_from, date_to)
            ).scalar() or 0)
            rows = _finance_of(db, date_from, date_to, limit=lim, offset=off)
            return {"rows": rows, "total": total}
        return _heavy_cached(
            ("finance_page", wh_key, date_from, date_to, lim, off),
            _page,
            gate=_FIN_GATE,
            warehouse_key=wh_key,
        )

    if wh == ALL_WH:
        rows = _heavy_cached(
            ("finance", "all", date_from, date_to),
            lambda: _finance_all(date_from, date_to),
            gate=_FIN_GATE,
            warehouse_key=ALL_WH,
        )
    else:
        wh_key = resolve_key(wh)
        rows = _heavy_cached(
            ("finance", wh_key, date_from, date_to),
            lambda: _finance_of(db, date_from, date_to),
            gate=_FIN_GATE,
            warehouse_key=wh_key,
        )
    if lim > 0:
        return {"rows": rows[off:off + lim], "total": len(rows)}
    return rows


def _finance_of(
    db: Session,
    date_from: str,
    date_to: str,
    wh_name: str = "",
    limit: int = 0,
    offset: int = 0,
) -> list[dict]:
    """财务流水列表。

    商品名用 join 直接取列，不再 selectinload 出整棵对象树——流水动辄几千条，
    每条只用一个商品名，没必要把 FinanceRecord/Product 都实例化成 ORM 对象。
    """
    q = select(
        FinanceRecord.id, FinanceRecord.type, FinanceRecord.category, FinanceRecord.product_id,
        Product.name, FinanceRecord.amount, FinanceRecord.date, FinanceRecord.operator,
        FinanceRecord.remark, FinanceRecord.ref_type, FinanceRecord.ref_id,
        FinanceRecord.pay_status, FinanceRecord.paid_at,
    ).outerjoin(Product, Product.id == FinanceRecord.product_id)
    q = _date_filter(q, date_from, date_to).order_by(FinanceRecord.id.desc())
    if limit and limit > 0:
        q = q.limit(int(limit)).offset(max(0, int(offset or 0)))
    return [
        {
            "id": fid,
            "type": ftype,
            "category": fcat,
            "product_id": fpid,
            "product_name": pname or "",
            "amount": famount,
            "date": fdate,
            "operator": fop or "",
            "remark": frm or "",
            "ref_type": fref or "",
            "ref_id": frefid,
            "pay_status": fpay or PAID,
            "paid_at": fpaid or "",
            # 全仓流水需要区分来源分仓（单仓模式下为空，前端不显示该列）
            **({"warehouse": wh_name} if wh_name else {}),
        }
        for fid, ftype, fcat, fpid, pname, famount, fdate, fop, frm, fref, frefid, fpay, fpaid
        in db.execute(q)
    ]


def _finance_all(date_from: str, date_to: str) -> list[dict]:
    """全仓财务流水：拼接各分仓记录（带来源分仓名），按日期倒序。"""
    parts, _failed = _each_warehouse(lambda db, key, name: _finance_of(db, date_from, date_to, name))
    rows = [r for part in parts for r in part]
    rows.sort(key=lambda r: (r.get("date") or "", int(r.get("id") or 0)), reverse=True)
    return rows


@router.post("/finance")
def create_finance(data: FinanceIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if data.type not in ("income", "expense"):
        raise HTTPException(400, "类型必须为 income 或 expense")
    if data.amount <= 0:
        raise HTTPException(400, "金额必须大于 0")
    pay = "unpaid" if (data.pay_status or "").strip() == "unpaid" else "paid"
    f = FinanceRecord(
        type=data.type,
        category=data.category.strip() or ("销售收入" if data.type == "income" else "其他支出"),
        amount=data.amount,
        date=data.date,
        operator=user.name,  # 操作员固定为当前登录账号（不接受前端指定）
        remark=data.remark.strip(),
        ref_type="manual",
        pay_status=pay,
        paid_at=data.date if pay == "paid" else "",
    )
    db.add(f)
    db.commit()
    db.refresh(f)
    invalidate_finance(domains={"finance", "report"}, warehouse_key=get_current_key())
    return {"ok": True, "id": f.id}


@router.delete("/finance/{fid}")
def delete_finance(fid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    f = db.get(FinanceRecord, fid)
    if not f:
        raise HTTPException(404, "财务记录不存在")
    if f.ref_type != "manual":
        raise HTTPException(400, "该记录由入库/出库自动生成，请在对应单据中删除")
    db.delete(f)
    db.commit()
    invalidate_finance(domains={"finance", "report"}, warehouse_key=get_current_key())
    return {"ok": True}


# ---------------- 新版：公司级 & 分仓级月度管理利润表（轻量管理账口径） ----------------

def _months_in_range(date_from: str, date_to: str) -> list[str]:
    from .ledger import month_list

    if not date_from or not date_to:
        return []
    return month_list(date_from[:7], date_to[:7])


_JD_CARRIER_RE = re.compile(r"(京东|(?<![a-z])jd(?![a-z])|京物流)", re.I)
_NON_JD_CARRIERS: tuple[tuple[str, re.Pattern], ...] = (
    ("顺丰", re.compile(r"(顺丰|(?<![a-z])sf(?![a-z]))", re.I)),
    ("德邦", re.compile(r"德邦", re.I)),
    ("中通", re.compile(r"中通", re.I)),
    ("圆通", re.compile(r"圆通", re.I)),
    ("申通", re.compile(r"申通", re.I)),
    ("韵达", re.compile(r"韵达", re.I)),
    ("极兔", re.compile(r"极兔", re.I)),
    ("邮政", re.compile(r"(邮政|(?<![a-z])ems(?![a-z]))", re.I)),
    ("跨越", re.compile(r"跨越", re.I)),
    ("安能", re.compile(r"安能", re.I)),
    ("菜鸟", re.compile(r"菜鸟", re.I)),
    ("百世", re.compile(r"百世", re.I)),
    ("宅急送", re.compile(r"宅急送", re.I)),
    ("丹鸟", re.compile(r"丹鸟", re.I)),
    ("优速", re.compile(r"优速", re.I)),
    ("丰网", re.compile(r"丰网", re.I)),
    ("天天", re.compile(r"天天快递", re.I)),
)


def _express_entry_carrier_kind(e) -> tuple[str, str]:
    """识别 express_settle 台账所属承运商：('jd','京东') / ('non_jd',承运商) / ('generic','')。"""
    text = f"{getattr(e, 'category', '') or ''} {getattr(e, 'counterparty', '') or ''} {getattr(e, 'remark', '') or ''}"
    if _JD_CARRIER_RE.search(text):
        return "jd", "京东"
    for cname, pat in _NON_JD_CARRIERS:
        if pat.search(text):
            return "non_jd", cname
    return "generic", ""


def _split_express_ledger_against_batches(exp_rows: list, batches: list) -> tuple[list, list]:
    """导入物流月结账单后，按承运商粒度拆出 (应跳过的台账行, 应保留的非账单承运商台账行)。

    - 若当月存在京东类账单（含默认京东快递/京东物流），仅跳过京东类与未指明承运商的通用快递月结；
    - 顺丰/德邦/中通等明确非京东承运商的 express_settle 实付予以保留，防止误扣漏算。
    """
    has_jd_bill = False
    batch_non_jd: set[str] = set()
    for b in batches:
        c = str(getattr(b, "carrier", "") or "")
        if _JD_CARRIER_RE.search(c):
            has_jd_bill = True
            continue
        matched_non_jd = False
        for cname, pat in _NON_JD_CARRIERS:
            if pat.search(c):
                batch_non_jd.add(cname)
                matched_non_jd = True
        if not matched_non_jd:
            # 未标明承运商的账单默认视作京东物流账单
            has_jd_bill = True

    skipped: list = []
    kept: list = []
    for e in exp_rows:
        kind, cname = _express_entry_carrier_kind(e)
        if kind == "non_jd":
            if cname in batch_non_jd:
                skipped.append(e)
            else:
                kept.append(e)
        else:
            # jd 或 generic（未指定承运商的通用快递月结）
            if has_jd_bill:
                skipped.append(e)
            else:
                kept.append(e)
    return skipped, kept


def compute_management_profit_statement(
    central_db: Session,
    wh_db: Session | None,
    wh_key: str,
    date_from: str,
    date_to: str,
    include_ads: bool = True,
    mode: str = "decoupled",
) -> dict:
    """双轨月度/区间管理利润表：
    - mode='decoupled'（默认）：财务净利与库存表彻底解耦（仅认实付货款/包材/代发、实付物流、实发人工、广告实际消耗、期间+摊销、残次变现、可选存货人工估调），零双算、不依赖入库与盘点；
    - mode='reconciled'（兼容旧版）：基于库存 FIFO/BOM 成本叠加人工/快递估实调差与盘点损益结转。
    无论选择哪种口径，均同时返回 operating（运营单品轨）、finance（财务解耦轨）与 comparison（双轨交叉核对）。
    """
    from ..models import ExpressBillBatch, ExpressBillItem, FinanceMonthAdjust, LedgerEntry, StockLossClosure
    from .ad_local import local_ad_spend_for_range
    from .express_reconcile import express_reconciliation_for_month
    from .ledger import (
        HQ_KEY,
        amortized_amount_in_range,
        labor_reconciliation_for_month,
    )

    eff_mode = "reconciled" if mode == "reconciled" else "decoupled"
    is_all = wh_key == ALL_WH
    months = _months_in_range(date_from, date_to)

    # 1) 业务毛利层（Track A 运营单品轨）：走轻量纯 SQL 聚合引擎（零商品明细构造），口径与 _summary_of 100% 一致
    if is_all:
        base = compute_operating_totals_all(
            date_from,
            date_to,
            exclude_other=True,
            get_warehouses_fn=get_warehouses,
            get_sessionmaker_fn=get_sessionmaker,
            warehouse_name_fn=current_warehouse_name,
        )
        expected_whs = int(base.get("expected_warehouses") or 0)
        loaded_whs = int(base.get("loaded_warehouses") or 0)
        failed_whs = list(base.get("failed_warehouses") or [])
    else:
        sess = wh_db or get_sessionmaker(wh_key)()
        try:
            base = compute_operating_totals_one(
                sess,
                date_from,
                date_to,
                wh_key,
                exclude_other=True,
                warehouse_name_fn=current_warehouse_name,
            )
        finally:
            if wh_db is None:
                sess.close()
        expected_whs = 1
        loaded_whs = 1
        failed_whs = []

    revenue = round(float(base.get("revenue") or 0.0), 2)
    cogs = round(float(base.get("cogs") or 0.0), 2)
    goods_cogs = round(float(base.get("goods_cogs") or 0.0), 2)
    brush_cost = round(float(base.get("brush_cost") or 0.0), 2)
    packs = base.get("pack_costs") or {}
    est_labor_cogs = round(float(packs.get("人工打包费") or 0.0), 2)
    est_material_cogs = round(float(packs.get("包材耗材") or 0.0), 2)
    est_express_cogs = round(
        float(packs.get("快递运费") or 0.0) + float(base.get("warehouse_in_freight") or 0.0), 2
    )
    gross_estimated = round(revenue - cogs - brush_cost, 2)

    # 2) 中央轻量管理账读取（只含已付款 paid）
    all_ledger = list(
        central_db.execute(
            select(LedgerEntry).where(func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid")
        ).scalars()
    )

    def _scope_match(e: LedgerEntry) -> bool:
        if is_all:
            return True
        return e.warehouse_key == wh_key

    goods_purchase_total = 0.0
    goods_purchase_by_cat: dict[str, float] = {}
    goods_purchase_items: list[dict] = []
    labor_actual_decoupled = 0.0
    labor_items: list[dict] = []
    period_by_cat: dict[str, float] = {}
    period_hq = 0.0
    period_wh = 0.0
    period_items: list[dict] = []
    amort_total = 0.0
    amort_items: list[dict] = []
    defect_income = 0.0
    defect_income_valid = 0.0
    defect_items: list[dict] = []
    asset_memo_total = 0.0
    asset_memo_by_cat: dict[str, float] = {}

    for e in all_ledger:
        if not _scope_match(e):
            continue
        amt = round(float(e.amount or 0.0), 2)
        in_date = (not date_from or e.date >= date_from) and (not date_to or e.date <= date_to)
        eff_month = (e.settle_month or (e.date or "")[:7]).strip()
        in_months = (eff_month in months) if months else in_date

        if e.nature == "goods_purchase" and in_date:
            goods_purchase_total = round(goods_purchase_total + amt, 2)
            goods_purchase_by_cat[e.category] = round(goods_purchase_by_cat.get(e.category, 0.0) + amt, 2)
            goods_purchase_items.append({
                "id": e.id, "date": e.date, "category": e.category, "amount": amt,
                "warehouse_key": e.warehouse_key,
                "warehouse_name": "公司总部" if e.warehouse_key == HQ_KEY else current_warehouse_name(e.warehouse_key),
                "counterparty": e.counterparty or "",
                "remark": e.remark or "",
            })
        elif e.nature == "labor_settle" and in_months:
            labor_actual_decoupled = round(labor_actual_decoupled + amt, 2)
            labor_items.append({
                "id": e.id, "date": e.date, "settle_month": eff_month, "category": e.category, "amount": amt,
                "warehouse_key": e.warehouse_key,
                "warehouse_name": "公司总部" if e.warehouse_key == HQ_KEY else current_warehouse_name(e.warehouse_key),
                "remark": e.remark or "",
            })
        elif e.nature == "period_expense" and in_date:
            period_by_cat[e.category] = round(period_by_cat.get(e.category, 0.0) + amt, 2)
            if e.warehouse_key == HQ_KEY:
                period_hq = round(period_hq + amt, 2)
            else:
                period_wh = round(period_wh + amt, 2)
            period_items.append({
                "id": e.id, "date": e.date, "category": e.category, "amount": amt,
                "warehouse_key": e.warehouse_key,
                "warehouse_name": "公司总部" if e.warehouse_key == HQ_KEY else current_warehouse_name(e.warehouse_key),
                "remark": e.remark or "",
            })
        elif e.nature == "amortize":
            share = amortized_amount_in_range(e, date_from, date_to)
            if share > 0:
                amort_total = round(amort_total + share, 2)
                amort_items.append({
                    "id": e.id, "date": e.date, "category": e.category,
                    "original_amount": amt, "month_share": share,
                    "amort_range": f"{e.amort_start_month}~{e.amort_end_month}",
                    "warehouse_key": e.warehouse_key,
                    "warehouse_name": "公司总部" if e.warehouse_key == HQ_KEY else current_warehouse_name(e.warehouse_key),
                    "remark": e.remark or "",
                })
        elif e.nature == "defect_recovery" and in_date:
            from ..finance.profit import is_purchase_refund_entry

            is_pur_ref = is_purchase_refund_entry(e)
            defect_income = round(defect_income + amt, 2)
            if not is_pur_ref:
                defect_income_valid = round(defect_income_valid + amt, 2)
            defect_items.append({
                "id": e.id, "date": e.date, "category": e.category, "amount": amt,
                "ref_product_name": e.ref_product_name or "",
                "is_purchase_refund": is_pur_ref,
                "warehouse_key": e.warehouse_key,
                "warehouse_name": "公司总部" if e.warehouse_key == HQ_KEY else current_warehouse_name(e.warehouse_key),
                "remark": e.remark or "",
            })
        elif e.nature == "asset_transfer" and in_date:
            asset_memo_total = round(asset_memo_total + amt, 2)
            asset_memo_by_cat[e.category] = round(asset_memo_by_cat.get(e.category, 0.0) + amt, 2)

    period_total = round(period_hq + period_wh, 2)

    # 3) 打包人工估实调差（兼容旧版 reconciled 口径，按分仓 × 月份）
    target_whs = [w["key"] for w in get_warehouses()] if is_all else [wh_key]
    labor_details: list[dict] = []
    labor_diff_total = 0.0
    labor_actual_total = 0.0
    for ym in months:
        for wk in target_whs:
            rec = labor_reconciliation_for_month(central_db, wk, ym)
            if rec["has_settlement"]:
                labor_details.append(rec)
                labor_diff_total = round(labor_diff_total + rec["diff_amount"], 2)
                labor_actual_total = round(labor_actual_total + rec["actual_labor"], 2)

    # 4) 快递月结估实调差（旧口径） + 解耦实付物流（新口径：京东账单仅跳过京东/通用快递月结，保留顺丰/德邦/中通等非京东承运商实付）
    express_details: list[dict] = []
    express_diff_total = 0.0
    express_actual_total = 0.0
    logistics_actual_decoupled = 0.0
    logistics_details: list[dict] = []
    logistics_overlap_memo: list[dict] = []
    logistics_sources: set[str] = set()

    if is_all:
        for ym in months:
            erec = express_reconciliation_for_month(central_db, ym)
            if erec["has_settlement"]:
                express_details.append(erec)
                express_diff_total = round(express_diff_total + erec["diff_amount"], 2)
                express_actual_total = round(express_actual_total + erec["actual_express"], 2)

            batches_m = list(
                central_db.execute(
                    select(ExpressBillBatch).where(
                        ExpressBillBatch.settle_month == ym,
                        ExpressBillBatch.status == "active",
                    )
                ).scalars()
            )
            exp_rows_m = [
                e for e in all_ledger
                if e.nature == "express_settle"
                and (e.settle_month or (e.date or "")[:7]).strip() == ym
            ]
            if batches_m:
                bill_actual_m = round(sum(float(b.total_actual or 0.0) for b in batches_m), 2)
                skipped_rows, kept_rows = _split_express_ledger_against_batches(exp_rows_m, batches_m)
                kept_actual_m = round(sum(float(e.amount or 0.0) for e in kept_rows), 2)
                actual_m = round(bill_actual_m + kept_actual_m, 2)
                logistics_actual_decoupled = round(logistics_actual_decoupled + actual_m, 2)
                logistics_sources.add("express_bill")
                if kept_rows:
                    logistics_sources.add("ledger_settle")
                    logistics_details.append({
                        "month": ym,
                        "source": "mixed",
                        "actual": actual_m,
                        "bill_actual": bill_actual_m,
                        "non_jd_ledger_actual": kept_actual_m,
                        "batch_count": len(batches_m),
                        "non_jd_entries_count": len(kept_rows),
                    })
                else:
                    logistics_details.append({
                        "month": ym,
                        "source": "express_bill",
                        "actual": bill_actual_m,
                        "batch_count": len(batches_m),
                    })
                if skipped_rows:
                    skipped_amt = round(sum(float(e.amount or 0.0) for e in skipped_rows), 2)
                    note = f"{ym} 已导入京东物流账单 ¥{bill_actual_m:.2f}，台账同月京东/通用快递实付 ¥{skipped_amt:.2f} 已自动跳过防重复扣减"
                    if kept_actual_m > 0:
                        note += f"（另保留非京东承运商实付 ¥{kept_actual_m:.2f}）"
                    logistics_overlap_memo.append({
                        "month": ym,
                        "skipped_ledger_amount": skipped_amt,
                        "kept_non_jd_amount": kept_actual_m,
                        "bill_amount": bill_actual_m,
                        "note": note,
                    })
            elif exp_rows_m:
                actual_m = round(sum(float(e.amount or 0.0) for e in exp_rows_m), 2)
                logistics_actual_decoupled = round(logistics_actual_decoupled + actual_m, 2)
                logistics_details.append({
                    "month": ym,
                    "source": "ledger_settle",
                    "actual": actual_m,
                    "entries_count": len(exp_rows_m),
                })
                logistics_sources.add("ledger_settle")
            else:
                logistics_details.append({
                    "month": ym,
                    "source": "unsettled",
                    "actual": 0.0,
                })
    else:
        # 单仓视角：汇总该月全部 active 账单中已精准归属到本仓的快递/转运实付，并保留本仓非京东台账快递实付
        for ym in months:
            batches_m = list(
                central_db.execute(
                    select(ExpressBillBatch)
                    .where(ExpressBillBatch.settle_month == ym, ExpressBillBatch.status == "active")
                ).scalars()
            )
            b_ids = [b.id for b in batches_m]
            exp_rows_m = [
                e for e in all_ledger
                if e.warehouse_key == wh_key
                and e.nature == "express_settle"
                and (e.settle_month or (e.date or "")[:7]).strip() == ym
            ]
            act_v = est_v = diff_v = 0.0
            if b_ids:
                act_v, est_v, diff_v = central_db.execute(
                    select(
                        func.coalesce(func.sum(ExpressBillItem.actual_fee), 0.0),
                        func.coalesce(func.sum(ExpressBillItem.estimated_fee), 0.0),
                        func.coalesce(func.sum(ExpressBillItem.diff_fee), 0.0),
                    ).where(
                        ExpressBillItem.batch_id.in_(b_ids),
                        ExpressBillItem.warehouse_key == wh_key,
                    )
                ).one()
            if float(act_v or 0.0) > 0:
                bill_act_m = round(float(act_v or 0.0), 2)
                skipped_rows, kept_rows = _split_express_ledger_against_batches(exp_rows_m, batches_m)
                kept_act_m = round(sum(float(e.amount or 0.0) for e in kept_rows), 2)
                total_act_m = round(bill_act_m + kept_act_m, 2)
                express_diff_total = round(express_diff_total + float(diff_v or 0.0), 2)
                express_actual_total = round(express_actual_total + bill_act_m, 2)
                express_details.append({
                    "month": ym, "source": "express_bill_wh", "batch_ids": b_ids,
                    "has_settlement": True,
                    "system_estimated": round(float(est_v or 0.0), 2),
                    "actual_express": bill_act_m,
                    "diff_amount": round(float(diff_v or 0.0), 2),
                })
                logistics_actual_decoupled = round(logistics_actual_decoupled + total_act_m, 2)
                logistics_sources.add("express_bill_wh")
                if kept_rows:
                    logistics_sources.add("ledger_settle")
                    logistics_details.append({
                        "month": ym,
                        "source": "mixed",
                        "actual": total_act_m,
                        "bill_actual": bill_act_m,
                        "non_jd_ledger_actual": kept_act_m,
                    })
                else:
                    logistics_details.append({"month": ym, "source": "express_bill_wh", "actual": bill_act_m})
                if skipped_rows:
                    skipped_amt = round(sum(float(e.amount or 0.0) for e in skipped_rows), 2)
                    logistics_overlap_memo.append({
                        "month": ym,
                        "skipped_ledger_amount": skipped_amt,
                        "kept_non_jd_amount": kept_act_m,
                        "bill_amount": bill_act_m,
                        "note": f"{ym} 已导入京东物流账单 ¥{bill_act_m:.2f}，本仓台账同月京东/通用快递实付 ¥{skipped_amt:.2f} 已自动跳过防重复扣减",
                    })
            elif exp_rows_m:
                actual_m = round(sum(float(e.amount or 0.0) for e in exp_rows_m), 2)
                logistics_actual_decoupled = round(logistics_actual_decoupled + actual_m, 2)
                logistics_details.append({
                    "month": ym, "source": "ledger_settle", "actual": actual_m,
                    "entries_count": len(exp_rows_m),
                })
                logistics_sources.add("ledger_settle")
            else:
                logistics_details.append({"month": ym, "source": "unsettled", "actual": 0.0})

    if ("express_bill" in logistics_sources or "express_bill_wh" in logistics_sources) and "ledger_settle" in logistics_sources:
        logistics_source = "mixed"
    elif "express_bill" in logistics_sources:
        logistics_source = "express_bill"
    elif "express_bill_wh" in logistics_sources:
        logistics_source = "express_bill_wh"
    elif "ledger_settle" in logistics_sources:
        logistics_source = "ledger_settle"
    else:
        logistics_source = "unsettled"

    gross_adjusted = round(gross_estimated - labor_diff_total - express_diff_total, 2)

    # 5) 盘点损益月度结转（仅旧版 reconciled 口径使用，解耦模式完全不强绑）
    closure_q = select(StockLossClosure).where(StockLossClosure.status == "closed")
    if months:
        closure_q = closure_q.where(StockLossClosure.month.in_(months))
    if not is_all:
        closure_q = closure_q.where(StockLossClosure.warehouse_key == wh_key)
    closures = list(central_db.execute(closure_q).scalars())
    stock_loss_closed = round(sum(float(c.net_loss or 0.0) for c in closures), 2)
    stock_net_impact = round(defect_income_valid - stock_loss_closed, 2)

    # 6) 广告实际消耗（本地 ad_daily_spends，不含充值）
    ad_info = local_ad_spend_for_range(
        central_db, date_from, date_to, "" if is_all else wh_key
    ) if include_ads else {"has_data": False, "total": 0.0, "by_channel": {}, "by_account": []}
    ad_spend_total = round(float(ad_info.get("total") or 0.0), 2)

    # 7) 可选：月度存货人工估调（wh=all 时优先公司级 override，无覆盖则自动汇总各分仓估调）
    inventory_adjust_total = 0.0
    inventory_adjust_remarks: list[str] = []
    inventory_adjust_by_warehouse: dict[str, float] = {}
    inventory_adjust_policy = "none"
    if months:
        if is_all:
            all_adj_rows = list(
                central_db.execute(
                    select(FinanceMonthAdjust).where(FinanceMonthAdjust.month.in_(months))
                ).scalars()
            )
            by_month: dict[str, list[FinanceMonthAdjust]] = {}
            for a in all_adj_rows:
                by_month.setdefault(a.month, []).append(a)
            policies_used: set[str] = set()
            for ym in months:
                m_rows = by_month.get(ym) or []
                override_row = next((a for a in m_rows if a.warehouse_key == ALL_WH), None)
                wh_rows = [a for a in m_rows if a.warehouse_key != ALL_WH]
                if override_row is not None:
                    policies_used.add("override")
                    inventory_adjust_total = round(
                        inventory_adjust_total + float(override_row.amount or 0.0), 2
                    )
                    if (override_row.remark or "").strip():
                        inventory_adjust_remarks.append(override_row.remark.strip())
                elif wh_rows:
                    policies_used.add("sum_warehouses")
                    for a in wh_rows:
                        amt_a = round(float(a.amount or 0.0), 2)
                        inventory_adjust_total = round(inventory_adjust_total + amt_a, 2)
                        wk_a = a.warehouse_key
                        inventory_adjust_by_warehouse[wk_a] = round(
                            inventory_adjust_by_warehouse.get(wk_a, 0.0) + amt_a, 2
                        )
                        if (a.remark or "").strip():
                            inventory_adjust_remarks.append(
                                f"{current_warehouse_name(wk_a)}：{a.remark.strip()}"
                            )
            if not policies_used:
                inventory_adjust_policy = "none"
            elif len(policies_used) == 1:
                inventory_adjust_policy = next(iter(policies_used))
            else:
                inventory_adjust_policy = "mixed"
        else:
            adj_rows = list(
                central_db.execute(
                    select(FinanceMonthAdjust).where(
                        FinanceMonthAdjust.month.in_(months),
                        FinanceMonthAdjust.warehouse_key == wh_key,
                    )
                ).scalars()
            )
            if adj_rows:
                inventory_adjust_policy = "override"
                inventory_adjust_total = round(sum(float(a.amount or 0.0) for a in adj_rows), 2)
                inventory_adjust_by_warehouse[wh_key] = inventory_adjust_total
                inventory_adjust_remarks = [a.remark.strip() for a in adj_rows if (a.remark or "").strip()]
    inventory_adjust_remark = "；".join(inventory_adjust_remarks)

    # 8) Track B（解耦财务实付净利）
    finance_net_profit = round(
        revenue
        + defect_income
        - goods_purchase_total
        - logistics_actual_decoupled
        - labor_actual_decoupled
        - brush_cost
        - ad_spend_total
        - period_total
        - amort_total
        + inventory_adjust_total,
        2,
    )
    finance_net_margin = round(finance_net_profit / revenue * 100, 2) if revenue else 0.0

    finance_warnings: list[str] = []
    if revenue > 0 and goods_purchase_total == 0:
        finance_warnings.append("本期尚未录入货款/包材/代发实付，财务净利可能偏高（请通过 AI 随手记补录本月采购实付）")
    if revenue > 0 and logistics_source == "unsettled":
        finance_warnings.append(f"本期尚未导入京东物流账单或录入快递实付（运营估单快递参考 ¥{est_express_cogs:.2f}）")
    if revenue > 0 and labor_actual_decoupled == 0 and est_labor_cogs > 0:
        finance_warnings.append(f"本期尚未录入实发工资/人工（运营估单打包人工参考 ¥{est_labor_cogs:.2f}）")
    for ov in logistics_overlap_memo:
        finance_warnings.append(ov["note"])

    meta_warnings: list[dict] = []
    if date_from and date_to and not is_full_month_range(date_from, date_to):
        meta_warnings.append({
            "code": "PARTIAL_MONTH_RANGE",
            "severity": "warning",
            "message": f"当前查询区间 {date_from} ~ {date_to} 非完整自然月，月结物流/工资/摊销与存货估调按整月口径汇总，仅供参考",
        })

    # 9) 双轨交叉核对（运营单品预估参考净利 vs 财务实付净利润）
    operating_ref_net = round(gross_estimated - ad_spend_total - period_total - amort_total, 2)
    other_pack_cogs = round(cogs - goods_cogs - est_material_cogs - est_express_cogs - est_labor_cogs, 2)
    goods_gap = round((goods_cogs + est_material_cogs) - (goods_purchase_total - defect_income - inventory_adjust_total), 2)
    logistics_gap = round(est_express_cogs - logistics_actual_decoupled, 2)
    labor_gap = round(est_labor_cogs - labor_actual_decoupled, 2)
    gap_vs_operating = round(finance_net_profit - operating_ref_net, 2)

    # 10) 旧口径兼容净利 & 当前生效净利
    reconciled_net_profit = round(
        gross_adjusted + stock_net_impact - ad_spend_total - period_total - amort_total, 2
    )
    final_net = reconciled_net_profit if eff_mode == "reconciled" else finance_net_profit

    return {
        "ok": True,
        "mode": eff_mode,
        "range": {"date_from": date_from, "date_to": date_to, "months": months},
        "warehouse": {"key": wh_key, "name": "全公司合并（含总部）" if is_all else current_warehouse_name(wh_key)},
        "is_all": is_all,
        "failed": failed_whs,
        "finance": {
            "revenue": revenue,
            "defect_recovery": defect_income,
            "defect_items": defect_items,
            "goods_purchase_total": goods_purchase_total,
            "goods_purchase_by_category": [
                {"category": k, "amount": v}
                for k, v in sorted(goods_purchase_by_cat.items(), key=lambda kv: -kv[1])
            ],
            "goods_purchase_items": goods_purchase_items,
            "logistics_actual": logistics_actual_decoupled,
            "logistics_source": logistics_source,
            "logistics_details": logistics_details,
            "logistics_overlap_memo": logistics_overlap_memo,
            "labor_actual": labor_actual_decoupled,
            "labor_items": labor_items,
            "brush_cost": brush_cost,
            "ad_spend": ad_spend_total,
            "period_expense": period_total,
            "amortized_expense": amort_total,
            "inventory_adjust": inventory_adjust_total,
            "inventory_adjust_remark": inventory_adjust_remark,
            "inventory_adjust_policy": inventory_adjust_policy,
            "inventory_adjust_by_warehouse": inventory_adjust_by_warehouse,
            "net_profit": finance_net_profit,
            "net_margin": finance_net_margin,
            "warnings": finance_warnings,
        },
        "comparison": {
            "operating_ref_net": operating_ref_net,
            "finance_net_profit": finance_net_profit,
            "gap_vs_operating": gap_vs_operating,
            "goods_gap": goods_gap,
            "logistics_gap": logistics_gap,
            "labor_gap": labor_gap,
            "other_pack_cogs": other_pack_cogs,
        },
        "operating": {
            "revenue": revenue,
            "cogs": cogs,
            "goods_cogs": goods_cogs,
            "material_cogs": est_material_cogs,
            "estimated_express_cogs": est_express_cogs,
            "estimated_labor_cogs": est_labor_cogs,
            "brush_cost": brush_cost,
            "gross_profit_estimated": gross_estimated,
            "order_count": int(base.get("order_count") or 0),
        },
        "reconciliations": {
            "labor_diff": labor_diff_total,
            "labor_actual_settled": labor_actual_total,
            "labor_details": labor_details,
            "express_diff": express_diff_total,
            "express_actual_settled": express_actual_total,
            "express_details": express_details,
            "gross_profit_adjusted": gross_adjusted,
        },
        "inventory_loss": {
            "defect_recovery_income": defect_income,
            "defect_items": defect_items,
            "stock_loss_closed": stock_loss_closed,
            "closures_count": len(closures),
            "stock_net_impact": stock_net_impact,
        },
        "ads": {
            "included": bool(include_ads),
            "has_local_data": bool(ad_info.get("has_data")),
            "spend_total": ad_spend_total,
            "by_channel": ad_info.get("by_channel") or {},
            "by_account": ad_info.get("by_account") or [],
        },
        "expenses": {
            "period_total": period_total,
            "period_hq": period_hq,
            "period_wh": period_wh,
            "period_by_category": [
                {"category": k, "amount": v}
                for k, v in sorted(period_by_cat.items(), key=lambda kv: -kv[1])
            ],
            "period_items": period_items,
            "amortized_total": amort_total,
            "amortized_items": amort_items,
            "total_operating_expense": round(period_total + amort_total, 2),
        },
        "excluded_memo": {
            "asset_transfer_total": asset_memo_total,
            "by_category": [
                {"category": k, "amount": v}
                for k, v in sorted(asset_memo_by_cat.items(), key=lambda kv: -kv[1])
            ],
            "note": "押金、广告费充值、内部划转等资产项已自动排除，不扣减本期利润",
        },
        "reconciled_net_profit": reconciled_net_profit,
        "net_profit": final_net,
        "net_margin": round(final_net / revenue * 100, 2) if revenue else 0.0,
        "meta": build_report_meta(
            basis=f"management_profit_{eff_mode}",
            date_basis="business_date_and_settle_month",
            warehouse_scope=wh_key,
            includes_hq=is_all,
            data_version=get_finance_version(wh_key),
            expected_warehouses=expected_whs,
            loaded_warehouses=loaded_whs,
            failed_warehouses=failed_whs,
            warnings=meta_warnings,
        ),
    }


@router.get("/report/profit-statement")
def profit_statement(
    month: str = "",
    date_from: str = "",
    date_to: str = "",
    wh: str = "",
    include_ads: int = 1,
    mode: str = "decoupled",
    db: Session = Depends(get_db_wh),
    user: User = Depends(get_current_user),
):
    """新版双轨管理账「月度/区间管理利润表」（默认 mode=decoupled 解耦财务净利，可选 reconciled 兼容旧口径）。"""
    from datetime import date as _date
    from ..database import DEFAULT_WAREHOUSE_KEY

    if month:
        if not parse_month(month):
            raise HTTPException(400, f"无效月份格式：{month}，应为 YYYY-MM（月份 01~12）")
        d_from, d_to = month_bounds_exact(month)
    else:
        today = _date.today()
        d_from = (date_from or "").strip() or today.replace(day=1).isoformat()
        d_to = (date_to or "").strip() or today.isoformat()
    wh_key = ALL_WH if wh == ALL_WH else resolve_key(wh)
    key = ("profit-statement", wh_key, d_from, d_to, int(bool(include_ads)), str(mode or ""))

    def _compute():
        with get_sessionmaker(DEFAULT_WAREHOUSE_KEY)() as central_db:
            return compute_management_profit_statement(
                central_db, None if wh_key == ALL_WH else db, wh_key, d_from, d_to, bool(include_ads), mode=mode
            )

    # 同 summary：版本隔离 + 单飞 + 独立利润表闸门 + 5 分钟缓存（含不完整结果不缓存保护）
    return _heavy_cached(key, _compute, gate=_PROFIT_GATE, ttl=_PROFIT_STMT_TTL, warehouse_key=wh_key)
