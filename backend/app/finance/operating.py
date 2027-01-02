"""轻量经营汇总引擎（纯 SQL 聚合，零明细/零 ORM 实例化）。

职责：
- 为月度管理利润表（profit-statement）与趋势分析（trend）提供与 `_summary_of` 100% 同口径的
  汇总指标，避免为了拿到 8 个汇总数字去构造数万条商品明细与逐笔费用明细。
- 严格遵循报表统一口径：
  1. 只计已付款单据（pay_status != 'unpaid'，NULL 视作 'paid'）；
  2. 收入 = 出库(total_amount + settle_income) + 入仓(WarehouseIn.amount)；
  3. 成本 = 出库(total_cogs) + 入仓(cogs + freight_total + pack_cost + fixed_total)；
  4. 销售单数 = 非退货出库单数（_not_return(Outbound)），退货单数另记 return_count；
  5. 刷单结算 = brush_adjust_sql(Outbound)，独立于 cogs，在毛利侧扣减；
  6. 期间费用 = 手工财务支出(category != '采购支出') + (可选)其他收支(排除入库运费镜像与广告预付充值)。
"""
from __future__ import annotations

from typing import Any, Callable

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..brush import brush_adjust_sql
from ..database import current_warehouse_name, get_sessionmaker, get_warehouses
from ..models import (
    FinanceRecord,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    WarehouseIn,
)
from ..services import AD_PREPAID_CATEGORY, INBOUND_FEE_PENDING_REF, INBOUND_FEE_REF

ALL_WH = "all"
PAID = "paid"

# 与 routers/report.py 的 PACK_COST_CATS 保持完全一致
PACK_COST_CATS: dict[str, str] = {
    "人工": "人工打包费",
    "包材": "包材耗材",
    "耗材": "包材耗材",
    "包装": "包材耗材",
    "快递": "快递运费",
}


def pack_cost_category_of(cat: str | None, name: str | None) -> str:
    """按「商品分类 + 名称」判断关联结算行属于哪类费用（与 report._pack_cost_category_of 同源）。"""
    c = (cat or "").strip()
    if c in PACK_COST_CATS:
        return PACK_COST_CATS[c]
    if (name or "").strip().endswith("打包"):
        return "人工打包费"
    return "其他关联结算"


def _date_conds(model, date_from: str, date_to: str) -> list:
    conds = []
    if date_from:
        conds.append(model.date >= date_from)
    if date_to:
        conds.append(model.date <= date_to)
    return conds


def _paid_cond(model):
    return func.coalesce(model.pay_status, PAID) != "unpaid"


def _not_return_expr(model):
    return case((model.is_return == True, 0), else_=1)  # noqa: E712


def _is_return_expr(model):
    return case((model.is_return == True, 1), else_=0)  # noqa: E712


def _income_expr():
    return Outbound.total_amount + func.coalesce(Outbound.settle_income, 0.0)


def _not_ad_prepay_cond():
    return func.coalesce(OtherExpense.category, "").notlike(f"{AD_PREPAID_CATEGORY}%")


def compute_operating_totals_one(
    db: Session,
    date_from: str,
    date_to: str,
    key: str,
    exclude_other: bool = True,
    *,
    warehouse_name_fn: Callable[[str], str] | None = None,
    use_snapshot: bool = True,
) -> dict[str, Any]:
    """单仓轻量经营汇总：优先读取 op_day 日粒度快照，未就绪或传入内存库时无缝走聚合 SQL。"""
    name_fn = warehouse_name_fn or current_warehouse_name
    if use_snapshot:
        try:
            bind = db.get_bind() if db is not None else None
            url_s = str(getattr(bind, "url", "") or "")
            if url_s.startswith("sqlite:///") and ":memory:" not in url_s:
                from .snapshot import read_op_range

                snap = read_op_range(key, date_from, date_to, exclude_other=exclude_other)
                if snap is not None:
                    return {
                        "date_from": date_from,
                        "date_to": date_to,
                        "warehouse": {"key": key, "name": name_fn(key)},
                        **snap,
                    }
        except Exception:
            pass
    ob_conds = _date_conds(Outbound, date_from, date_to)
    paid_ob = _paid_cond(Outbound)

    # 1) 出库单聚合（含客户代收关联结算、刷单结算与非退货单数）
    order_cnt, ret_cnt, ob_rev, ob_cogs, ob_brush, settle_inc = db.execute(
        select(
            func.coalesce(func.sum(_not_return_expr(Outbound)), 0),
            func.coalesce(func.sum(_is_return_expr(Outbound)), 0),
            func.coalesce(func.sum(_income_expr()), 0.0),
            func.coalesce(func.sum(Outbound.total_cogs), 0.0),
            func.coalesce(func.sum(brush_adjust_sql(Outbound)), 0.0),
            func.coalesce(func.sum(func.coalesce(Outbound.settle_income, 0.0)), 0.0),
        ).where(*ob_conds, paid_ob)
    ).one()
    order_count = int(order_cnt or 0)
    return_count = int(ret_cnt or 0)
    ob_revenue = float(ob_rev or 0.0)
    ob_cogs_val = float(ob_cogs or 0.0)
    brush_cost = round(float(ob_brush or 0.0), 2)
    settle_income = round(float(settle_inc or 0.0), 2)

    # 2) 入仓聚合（含固定成本 fixed_total，与 _summary_of 一致）
    wi_conds = _date_conds(WarehouseIn, date_from, date_to)
    wi_cnt, wi_rev, wi_goods, wi_freight, wi_pack, wi_fixed = db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(WarehouseIn.amount), 0.0),
            func.coalesce(func.sum(WarehouseIn.cogs), 0.0),
            func.coalesce(func.sum(WarehouseIn.freight_total), 0.0),
            func.coalesce(func.sum(WarehouseIn.pack_cost), 0.0),
            func.coalesce(func.sum(WarehouseIn.fixed_total), 0.0),
        ).where(*wi_conds, _paid_cond(WarehouseIn))
    ).one()
    wi_count = int(wi_cnt or 0)
    wi_revenue = round(float(wi_rev or 0.0), 2)
    wi_goods_val = round(float(wi_goods or 0.0), 2)
    wi_freight_val = round(float(wi_freight or 0.0), 2)
    wi_pack_val = round(float(wi_pack or 0.0), 2)
    wi_fixed_val = round(float(wi_fixed or 0.0), 2)
    wi_cogs = round(wi_goods_val + wi_freight_val + wi_pack_val + wi_fixed_val, 2)

    # 3) 出库关联结算成本拆分（人工打包费 / 包材耗材 / 快递运费 / 其他关联结算）
    pack_costs: dict[str, float] = {}
    is_lab_expr = func.coalesce(OutboundLine.is_labor, 0)
    for is_lab, pcat, pname, amt in db.execute(
        select(
            is_lab_expr,
            Product.category,
            Product.name,
            func.coalesce(func.sum(OutboundLine.cogs), 0.0),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(OutboundLine.line_type == "pack", *ob_conds, paid_ob)
        .group_by(is_lab_expr, Product.category, Product.name)
    ):
        cat_key = "人工打包费" if is_lab else pack_cost_category_of(pcat, pname)
        pack_costs[cat_key] = round(pack_costs.get(cat_key, 0.0) + float(amt or 0.0), 2)
    pack_total = round(sum(pack_costs.values()), 2)

    # 4) 期间费用：手工财务支出（不含采购支出） + 其他收支（排除入库运卸镜像与广告充值）
    fin_conds = _date_conds(FinanceRecord, date_from, date_to)
    manual_expense = round(float(db.execute(
        select(func.coalesce(func.sum(FinanceRecord.amount), 0.0))
        .where(
            *fin_conds,
            _paid_cond(FinanceRecord),
            FinanceRecord.type == "expense",
            FinanceRecord.category != "采购支出",
        )
    ).scalar() or 0.0), 2)

    oe_conds = _date_conds(OtherExpense, date_from, date_to)
    other_raw = round(float(db.execute(
        select(func.coalesce(func.sum(OtherExpense.amount), 0.0))
        .where(
            *oe_conds,
            _paid_cond(OtherExpense),
            func.coalesce(OtherExpense.ref_type, "").notin_([INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF]),
            _not_ad_prepay_cond(),
        )
    ).scalar() or 0.0), 2)
    other_expense = 0.0 if exclude_other else other_raw
    expense = round(manual_expense + other_expense, 2)

    # 5) 衍生口径（保持与 _summary_of 完全一致的未舍入累加顺序）
    raw_revenue = ob_revenue + wi_revenue
    raw_cogs = ob_cogs_val + wi_cogs
    goods_cogs = round(raw_cogs - pack_total - wi_freight_val - wi_pack_val - wi_fixed_val, 2)
    gross_profit = round(raw_revenue - raw_cogs - brush_cost, 2)
    net_profit = round(gross_profit - expense, 2)

    return {
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": {"key": key, "name": name_fn(key)},
        "revenue": round(raw_revenue, 2),
        "settle_income": settle_income,
        "cogs": round(raw_cogs, 2),
        "goods_cogs": goods_cogs,
        "brush_cost": brush_cost,
        "pack_costs": pack_costs,
        "pack_cost_total": pack_total,
        "warehouse_in_revenue": wi_revenue,
        "warehouse_in_cogs": wi_cogs,
        "warehouse_in_goods_cogs": wi_goods_val,
        "warehouse_in_freight": wi_freight_val,
        "warehouse_in_pack": wi_pack_val,
        "warehouse_in_fixed": wi_fixed_val,
        "warehouse_in_count": wi_count,
        "manual_expense": manual_expense,
        "other_expense": other_expense,
        "excluded_other_expense": other_raw,
        "exclude_other_expense": bool(exclude_other),
        "expense": expense,
        "gross_profit": gross_profit,
        "net_profit": net_profit,
        "order_count": order_count,
        "return_count": return_count,
    }


def compute_operating_totals_all(
    date_from: str,
    date_to: str,
    exclude_other: bool = True,
    *,
    get_warehouses_fn: Callable[[], list[dict]] | None = None,
    get_sessionmaker_fn: Callable[[str], Any] | None = None,
    warehouse_name_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """全仓轻量经营汇总：逐仓跑纯聚合 SQL 后合并，透传失败分仓列表。"""
    whs = (get_warehouses_fn or get_warehouses)()
    maker_fn = get_sessionmaker_fn or get_sessionmaker
    name_fn = warehouse_name_fn or current_warehouse_name

    parts: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for w in whs:
        key = str(w.get("key") or "")
        name = str(w.get("name") or key)
        if not key:
            continue
        db = None
        try:
            db = maker_fn(key)()
            parts.append(
                compute_operating_totals_one(
                    db, date_from, date_to, key, exclude_other=exclude_other,
                    warehouse_name_fn=name_fn,
                )
            )
        except Exception as exc:  # noqa: BLE001
            failed.append({"key": key, "name": name, "error": f"读取失败：{exc}"})
        finally:
            if db is not None:
                db.close()

    def _s(field: str) -> float:
        return round(sum(float(p.get(field) or 0.0) for p in parts), 2)

    def _i(field: str) -> int:
        return int(sum(int(p.get(field) or 0) for p in parts))

    pack_costs: dict[str, float] = {}
    for p in parts:
        for k, v in (p.get("pack_costs") or {}).items():
            pack_costs[k] = round(pack_costs.get(k, 0.0) + float(v or 0.0), 2)

    return {
        "date_from": date_from,
        "date_to": date_to,
        "warehouse": {"key": ALL_WH, "name": "全仓合计"},
        "is_all": True,
        "warehouse_count": len(parts),
        "expected_warehouses": len(parts) + len(failed),
        "loaded_warehouses": len(parts),
        "failed": failed,
        "failed_warehouses": failed,
        "revenue": _s("revenue"),
        "settle_income": _s("settle_income"),
        "cogs": _s("cogs"),
        "goods_cogs": _s("goods_cogs"),
        "brush_cost": _s("brush_cost"),
        "pack_costs": pack_costs,
        "pack_cost_total": round(sum(pack_costs.values()), 2),
        "warehouse_in_revenue": _s("warehouse_in_revenue"),
        "warehouse_in_cogs": _s("warehouse_in_cogs"),
        "warehouse_in_goods_cogs": _s("warehouse_in_goods_cogs"),
        "warehouse_in_freight": _s("warehouse_in_freight"),
        "warehouse_in_pack": _s("warehouse_in_pack"),
        "warehouse_in_fixed": _s("warehouse_in_fixed"),
        "warehouse_in_count": _i("warehouse_in_count"),
        "manual_expense": _s("manual_expense"),
        "other_expense": _s("other_expense"),
        "excluded_other_expense": _s("excluded_other_expense"),
        "exclude_other_expense": bool(exclude_other),
        "expense": _s("expense"),
        "gross_profit": _s("gross_profit"),
        "net_profit": _s("net_profit"),
        "order_count": _i("order_count"),
        "return_count": _i("return_count"),
        "by_warehouse": parts,
    }


def _monthly_totals_one(
    db: Session,
    date_from: str,
    date_to: str,
    exclude_other: bool = True,
) -> dict[str, dict[str, Any]]:
    """单仓按自然月（YYYY-MM）分组聚合：每张表仅扫 1 次 GROUP BY substr(date, 1, 7)。"""
    ob_conds = _date_conds(Outbound, date_from, date_to)
    paid_ob = _paid_cond(Outbound)
    ob_ym = func.substr(Outbound.date, 1, 7)

    buckets: dict[str, dict[str, Any]] = {}

    def _b(ym: str) -> dict[str, Any]:
        b = buckets.get(ym)
        if b is None:
            b = buckets[ym] = {
                "month": ym,
                "order_count": 0,
                "return_count": 0,
                "ob_revenue": 0.0,
                "ob_cogs": 0.0,
                "brush_cost": 0.0,
                "settle_income": 0.0,
                "wi_count": 0,
                "wi_revenue": 0.0,
                "wi_goods": 0.0,
                "wi_freight": 0.0,
                "wi_pack": 0.0,
                "wi_fixed": 0.0,
                "pack_costs": {},
                "manual_expense": 0.0,
                "other_raw": 0.0,
            }
        return b

    for ym, oc, rc, rev, cogs, brush, settle in db.execute(
        select(
            ob_ym,
            func.coalesce(func.sum(_not_return_expr(Outbound)), 0),
            func.coalesce(func.sum(_is_return_expr(Outbound)), 0),
            func.coalesce(func.sum(_income_expr()), 0.0),
            func.coalesce(func.sum(Outbound.total_cogs), 0.0),
            func.coalesce(func.sum(brush_adjust_sql(Outbound)), 0.0),
            func.coalesce(func.sum(func.coalesce(Outbound.settle_income, 0.0)), 0.0),
        )
        .where(*ob_conds, paid_ob)
        .group_by(ob_ym)
    ):
        if not ym:
            continue
        b = _b(str(ym))
        b["order_count"] += int(oc or 0)
        b["return_count"] += int(rc or 0)
        b["ob_revenue"] += float(rev or 0.0)
        b["ob_cogs"] += float(cogs or 0.0)
        b["brush_cost"] += float(brush or 0.0)
        b["settle_income"] += float(settle or 0.0)

    wi_conds = _date_conds(WarehouseIn, date_from, date_to)
    wi_ym = func.substr(WarehouseIn.date, 1, 7)
    for ym, cnt, rev, goods, freight, pack, fixed in db.execute(
        select(
            wi_ym,
            func.count(),
            func.coalesce(func.sum(WarehouseIn.amount), 0.0),
            func.coalesce(func.sum(WarehouseIn.cogs), 0.0),
            func.coalesce(func.sum(WarehouseIn.freight_total), 0.0),
            func.coalesce(func.sum(WarehouseIn.pack_cost), 0.0),
            func.coalesce(func.sum(WarehouseIn.fixed_total), 0.0),
        )
        .where(*wi_conds, _paid_cond(WarehouseIn))
        .group_by(wi_ym)
    ):
        if not ym:
            continue
        b = _b(str(ym))
        b["wi_count"] += int(cnt or 0)
        b["wi_revenue"] += float(rev or 0.0)
        b["wi_goods"] += float(goods or 0.0)
        b["wi_freight"] += float(freight or 0.0)
        b["wi_pack"] += float(pack or 0.0)
        b["wi_fixed"] += float(fixed or 0.0)

    is_lab_expr = func.coalesce(OutboundLine.is_labor, 0)
    for ym, is_lab, pcat, pname, amt in db.execute(
        select(
            ob_ym,
            is_lab_expr,
            Product.category,
            Product.name,
            func.coalesce(func.sum(OutboundLine.cogs), 0.0),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(OutboundLine.line_type == "pack", *ob_conds, paid_ob)
        .group_by(ob_ym, is_lab_expr, Product.category, Product.name)
    ):
        if not ym:
            continue
        b = _b(str(ym))
        cat_key = "人工打包费" if is_lab else pack_cost_category_of(pcat, pname)
        b["pack_costs"][cat_key] = round(b["pack_costs"].get(cat_key, 0.0) + float(amt or 0.0), 2)

    fin_conds = _date_conds(FinanceRecord, date_from, date_to)
    fin_ym = func.substr(FinanceRecord.date, 1, 7)
    for ym, amt in db.execute(
        select(fin_ym, func.coalesce(func.sum(FinanceRecord.amount), 0.0))
        .where(
            *fin_conds,
            _paid_cond(FinanceRecord),
            FinanceRecord.type == "expense",
            FinanceRecord.category != "采购支出",
        )
        .group_by(fin_ym)
    ):
        if not ym:
            continue
        _b(str(ym))["manual_expense"] += float(amt or 0.0)

    oe_conds = _date_conds(OtherExpense, date_from, date_to)
    oe_ym = func.substr(OtherExpense.date, 1, 7)
    for ym, amt in db.execute(
        select(oe_ym, func.coalesce(func.sum(OtherExpense.amount), 0.0))
        .where(
            *oe_conds,
            _paid_cond(OtherExpense),
            func.coalesce(OtherExpense.ref_type, "").notin_([INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF]),
            _not_ad_prepay_cond(),
        )
        .group_by(oe_ym)
    ):
        if not ym:
            continue
        _b(str(ym))["other_raw"] += float(amt or 0.0)

    out: dict[str, dict[str, Any]] = {}
    for ym in sorted(buckets):
        b = buckets[ym]
        wi_rev = round(b["wi_revenue"], 2)
        wi_goods = round(b["wi_goods"], 2)
        wi_freight = round(b["wi_freight"], 2)
        wi_pack = round(b["wi_pack"], 2)
        wi_fixed = round(b["wi_fixed"], 2)
        wi_cogs = round(wi_goods + wi_freight + wi_pack + wi_fixed, 2)
        pack_total = round(sum(b["pack_costs"].values()), 2)
        raw_rev = b["ob_revenue"] + wi_rev
        raw_cogs = b["ob_cogs"] + wi_cogs
        brush = round(b["brush_cost"], 2)
        manual_exp = round(b["manual_expense"], 2)
        other_raw = round(b["other_raw"], 2)
        other_exp = 0.0 if exclude_other else other_raw
        expense = round(manual_exp + other_exp, 2)
        goods_cogs = round(raw_cogs - pack_total - wi_freight - wi_pack - wi_fixed, 2)
        gross = round(raw_rev - raw_cogs - brush, 2)
        net = round(gross - expense, 2)
        out[ym] = {
            "month": ym,
            "revenue": round(raw_rev, 2),
            "settle_income": round(b["settle_income"], 2),
            "cogs": round(raw_cogs, 2),
            "goods_cogs": goods_cogs,
            "brush_cost": brush,
            "pack_costs": dict(b["pack_costs"]),
            "pack_cost_total": pack_total,
            "warehouse_in_revenue": wi_rev,
            "warehouse_in_cogs": wi_cogs,
            "warehouse_in_goods_cogs": wi_goods,
            "warehouse_in_freight": wi_freight,
            "warehouse_in_pack": wi_pack,
            "warehouse_in_fixed": wi_fixed,
            "warehouse_in_count": int(b["wi_count"]),
            "manual_expense": manual_exp,
            "other_expense": other_exp,
            "excluded_other_expense": other_raw,
            "expense": expense,
            "gross_profit": gross,
            "net_profit": net,
            "order_count": int(b["order_count"]),
            "return_count": int(b["return_count"]),
        }
    return out


def compute_monthly_operating_totals(
    date_from: str,
    date_to: str,
    wh: str = ALL_WH,
    exclude_other: bool = True,
    *,
    db: Session | None = None,
    get_warehouses_fn: Callable[[], list[dict]] | None = None,
    get_sessionmaker_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """按自然月（YYYY-MM）分组的轻量经营汇总（供趋势接口复用，单次按月 GROUP BY）。"""
    wh_key = (wh or ALL_WH).strip() or ALL_WH
    maker_fn = get_sessionmaker_fn or get_sessionmaker

    if wh_key != ALL_WH:
        months_map = None
        if db is None and get_sessionmaker_fn is None:
            try:
                from .snapshot import read_op_monthly

                months_map = read_op_monthly(wh_key, date_from, date_to, exclude_other=exclude_other)
            except Exception:
                months_map = None
        if months_map is None:
            sess = db or maker_fn(wh_key)()
            try:
                months_map = _monthly_totals_one(sess, date_from, date_to, exclude_other=exclude_other)
            finally:
                if db is None:
                    sess.close()
        return {
            "date_from": date_from,
            "date_to": date_to,
            "warehouse_key": wh_key,
            "exclude_other_expense": bool(exclude_other),
            "months": months_map,
            "expected_warehouses": 1,
            "loaded_warehouses": 1,
            "failed_warehouses": [],
        }

    whs = (get_warehouses_fn or get_warehouses)()
    merged: dict[str, dict[str, Any]] = {}
    loaded = 0
    failed: list[dict[str, str]] = []
    num_fields = (
        "revenue", "settle_income", "cogs", "goods_cogs", "brush_cost", "pack_cost_total",
        "warehouse_in_revenue", "warehouse_in_cogs", "warehouse_in_goods_cogs",
        "warehouse_in_freight", "warehouse_in_pack", "warehouse_in_fixed",
        "manual_expense", "other_expense", "excluded_other_expense", "expense",
        "gross_profit", "net_profit",
    )
    int_fields = ("warehouse_in_count", "order_count", "return_count")

    for w in whs:
        key = str(w.get("key") or "")
        name = str(w.get("name") or key)
        if not key:
            continue
        sess = None
        try:
            part = None
            if get_sessionmaker_fn is None:
                try:
                    from .snapshot import read_op_monthly

                    part = read_op_monthly(key, date_from, date_to, exclude_other=exclude_other)
                except Exception:
                    part = None
            if part is None:
                sess = maker_fn(key)()
                part = _monthly_totals_one(sess, date_from, date_to, exclude_other=exclude_other)
            loaded += 1
        except Exception as exc:  # noqa: BLE001
            failed.append({"key": key, "name": name, "error": f"读取失败：{exc}"})
            continue
        finally:
            if sess is not None:
                sess.close()

        for ym, row in part.items():
            acc = merged.get(ym)
            if acc is None:
                acc = merged[ym] = {
                    "month": ym,
                    **{f: 0.0 for f in num_fields},
                    **{f: 0 for f in int_fields},
                    "pack_costs": {},
                    "by_warehouse": {},
                }
            for f in num_fields:
                acc[f] = round(float(acc[f]) + float(row.get(f) or 0.0), 2)
            for f in int_fields:
                acc[f] = int(acc[f]) + int(row.get(f) or 0)
            for pk, pv in (row.get("pack_costs") or {}).items():
                acc["pack_costs"][pk] = round(acc["pack_costs"].get(pk, 0.0) + float(pv or 0.0), 2)
            acc["by_warehouse"][key] = {
                "est_labor": round(float((row.get("pack_costs") or {}).get("人工打包费") or 0.0), 2),
                "est_ob_express": round(float((row.get("pack_costs") or {}).get("快递运费") or 0.0), 2),
                "est_wi_freight": round(float(row.get("warehouse_in_freight") or 0.0), 2),
            }

    return {
        "date_from": date_from,
        "date_to": date_to,
        "warehouse_key": ALL_WH,
        "exclude_other_expense": bool(exclude_other),
        "months": {ym: merged[ym] for ym in sorted(merged)},
        "expected_warehouses": loaded + len(failed),
        "loaded_warehouses": loaded,
        "failed_warehouses": failed,
    }
