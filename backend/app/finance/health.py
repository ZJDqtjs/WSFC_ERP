"""P1-05 财务数据体检引擎：在报表与经营总览前自动巡检完整性、缺数、勾稽不平与重复记账风险。"""
from __future__ import annotations

from datetime import date as _date
from datetime import timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..brush import BRUSH_WAREHOUSES, brush_adjust_sql
from ..database import (
    DEFAULT_WAREHOUSE_KEY,
    current_warehouse_name,
    get_sessionmaker,
    get_warehouses,
)
from ..models import (
    ExpressBillBatch,
    FinanceMonthAdjust,
    LedgerEntry,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    StockLossClosure,
    WarehouseIn,
)
from ..routers.ad_local import local_ad_spend_for_range
from ..routers.express_reconcile import parse_batch_recon
from .cache import get_finance_version
from .calendar import month_bounds_exact, parse_month
from .contracts import build_report_meta
from .operating import compute_monthly_operating_totals
from .profit import compute_purchase_coverage, is_purchase_refund_entry

_SEV_ORDER = {"critical": 0, "warning": 1, "info": 2}
_SEV_PENALTY = {"critical": 25, "warning": 10, "info": 2}
_NO_STOCK_CATS = ("人工", "快递")


def _wh_label(wk: str) -> str:
    if not wk or wk == "all":
        return "全公司"
    if wk == "hq":
        return "公司总部"
    return current_warehouse_name(wk)


def _target_warehouses(wh: str) -> tuple[bool, str, list[dict[str, str]]]:
    wh_clean = (wh or "").strip()
    if not wh_clean or wh_clean == "all":
        whs = [
            {"key": str(w.get("key") or ""), "name": str(w.get("name") or w.get("key") or "")}
            for w in get_warehouses()
            if str(w.get("key") or "")
        ]
        return True, "all", whs
    return False, wh_clean, [{"key": wh_clean, "name": current_warehouse_name(wh_clean)}]


def _make_item(
    *,
    code: str,
    severity: str,
    title: str,
    detail: str,
    warehouse_key: str,
    affected_count: int = 0,
    affected_amount: float = 0.0,
    page: str = "report",
    tab: str = "overview",
    month: str = "",
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "title": title,
        "detail": detail,
        "warehouse_key": warehouse_key,
        "warehouse_name": _wh_label(warehouse_key),
        "affected_count": int(affected_count),
        "affected_amount": round(float(affected_amount or 0.0), 2),
        "action": {
            "page": page,
            "tab": tab,
            "month": month,
        },
    }


def compute_finance_health(
    month: str = "",
    wh: str = "all",
    *,
    central_db: Session | None = None,
) -> dict[str, Any]:
    """执行指定自然月与分仓范围的财务数据体检，返回评分、状态与可执行整改清单。"""
    ym = (month or "").strip() or _date.today().strftime("%Y-%m")
    if not parse_month(ym):
        raise ValueError(f"无效月份格式：{month!r}，应为 YYYY-MM")
    d_from, d_to = month_bounds_exact(ym)
    is_all, wh_scope, target_whs = _target_warehouses(wh)

    items: list[dict[str, Any]] = []
    failed_warehouses: list[dict[str, Any]] = []
    loaded_whs = 0

    total_revenue = 0.0
    rev_by_wh: dict[str, float] = {}
    neg_stock_rows: list[dict[str, Any]] = []
    zero_cost_count = 0
    zero_cost_amount = 0.0
    zero_cost_products: list[str] = []
    legacy_loss_by_wh: dict[str, tuple[int, float]] = {}

    # 1) 逐分仓轻量 SQL 巡检（FIN001 / FIN008 / FIN009 / FIN011 原材料）
    for w in target_whs:
        wk = w["key"]
        wname = w["name"] or wk
        sess = None
        try:
            sess = get_sessionmaker(wk)()
            # 1a) 本月营收（出库实收 + 入仓收入）
            ob_rev = float(
                sess.execute(
                    select(func.coalesce(func.sum(Outbound.total_amount + func.coalesce(Outbound.settle_income, 0.0)), 0.0))
                    .where(
                        Outbound.date >= d_from,
                        Outbound.date <= d_to,
                        func.coalesce(Outbound.pay_status, "paid") != "unpaid",
                    )
                ).scalar()
                or 0.0
            )
            wi_rev = float(
                sess.execute(
                    select(func.coalesce(func.sum(WarehouseIn.amount), 0.0))
                    .where(
                        WarehouseIn.date >= d_from,
                        WarehouseIn.date <= d_to,
                        func.coalesce(WarehouseIn.pay_status, "paid") != "unpaid",
                    )
                ).scalar()
                or 0.0
            )
            wh_rev = ob_rev + wi_rev
            rev_by_wh[wk] = round(wh_rev, 2)
            total_revenue += wh_rev

            # 1b) FIN008 负库存商品
            negs = sess.execute(
                select(Product.name, Product.stock, Product.base_unit, Product.stock_value)
                .where(
                    Product.product_type == "stock",
                    Product.is_active.is_(True),
                    Product.stock < -1e-6,
                    func.coalesce(Product.category, "").notin_(_NO_STOCK_CATS),
                )
                .order_by(Product.stock.asc())
            ).all()
            for pname, stk, unit, sval in negs:
                neg_stock_rows.append({
                    "warehouse_key": wk,
                    "warehouse_name": wname,
                    "name": pname or "未命名商品",
                    "stock": round(float(stk or 0.0), 4),
                    "unit": unit or "",
                    "stock_value": abs(round(float(sval or 0.0), 2)),
                })

            # 1c) FIN009 当月已付款非刷单销售行 0 成本商品
            brush_cond = or_(
                brush_adjust_sql(Outbound) != 0,
                *[func.coalesce(Outbound.remark, "").like(f"%{bw}%") for bw in BRUSH_WAREHOUSES],
            )
            zc_cnt, zc_amt = sess.execute(
                select(func.count(), func.coalesce(func.sum(OutboundLine.amount), 0.0))
                .select_from(OutboundLine)
                .join(Outbound, Outbound.id == OutboundLine.outbound_id)
                .where(
                    Outbound.date >= d_from,
                    Outbound.date <= d_to,
                    func.coalesce(Outbound.pay_status, "paid") != "unpaid",
                    func.coalesce(Outbound.is_return, 0) == 0,
                    ~brush_cond,
                    OutboundLine.line_type == "sale",
                    OutboundLine.amount > 1e-6,
                    func.coalesce(OutboundLine.cogs, 0.0) <= 1e-6,
                )
            ).one()
            zc_cnt_i = int(zc_cnt or 0)
            if zc_cnt_i > 0:
                zero_cost_count += zc_cnt_i
                zero_cost_amount += float(zc_amt or 0.0)
                sample_names = sess.execute(
                    select(Product.name)
                    .select_from(OutboundLine)
                    .join(Outbound, Outbound.id == OutboundLine.outbound_id)
                    .join(Product, Product.id == OutboundLine.product_id, isouter=True)
                    .where(
                        Outbound.date >= d_from,
                        Outbound.date <= d_to,
                        func.coalesce(Outbound.pay_status, "paid") != "unpaid",
                        func.coalesce(Outbound.is_return, 0) == 0,
                        ~brush_cond,
                        OutboundLine.line_type == "sale",
                        OutboundLine.amount > 1e-6,
                        func.coalesce(OutboundLine.cogs, 0.0) <= 1e-6,
                    )
                    .distinct()
                    .limit(5)
                ).scalars().all()
                for sn in sample_names:
                    label = f"{wname}·{sn}" if is_all else (sn or "未命名商品")
                    if label not in zero_cost_products and len(zero_cost_products) < 5:
                        zero_cost_products.append(label)

            # 1d) FIN011 旧「库存损耗」其他收支检查
            oe_cnt, oe_amt = sess.execute(
                select(func.count(), func.coalesce(func.sum(OtherExpense.amount), 0.0))
                .where(
                    OtherExpense.date >= d_from,
                    OtherExpense.date <= d_to,
                    OtherExpense.category == "库存损耗",
                    func.coalesce(OtherExpense.pay_status, "paid") != "unpaid",
                    func.coalesce(OtherExpense.ref_type, "") != "ledger_sync",
                )
            ).one()
            if int(oe_cnt or 0) > 0:
                legacy_loss_by_wh[wk] = (int(oe_cnt or 0), round(float(oe_amt or 0.0), 2))

            loaded_whs += 1
        except Exception as exc:
            failed_warehouses.append({"key": wk, "name": wname, "error": str(exc)})
            items.append(
                _make_item(
                    code="FIN001",
                    severity="critical",
                    title=f"分仓「{wname}」数据读取异常",
                    detail=f"读取分仓 {wname}({wk}) 数据库失败：{exc}。当前汇总数据不完整，请先排查该分仓库文件或锁占用。",
                    warehouse_key=wk,
                    affected_count=1,
                    affected_amount=0.0,
                    page="report",
                    tab="overview",
                    month=ym,
                )
            )
        finally:
            if sess is not None:
                sess.close()

    # 2) 中央管理账 / 广告 / 物流 / 结转 / 估调巡检
    own_cdb = central_db is None
    cdb = central_db or get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    try:
        # FIN002: 当月有营收但管理账采购实付为 0
        gp_q = select(func.coalesce(func.sum(LedgerEntry.amount), 0.0)).where(
            LedgerEntry.nature == "goods_purchase",
            func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid",
            LedgerEntry.date >= d_from,
            LedgerEntry.date <= d_to,
        )
        if not is_all:
            gp_q = gp_q.where(LedgerEntry.warehouse_key == wh_scope)
        goods_purchase = round(float(cdb.execute(gp_q).scalar() or 0.0), 2)
        if total_revenue > 0.01 and goods_purchase <= 0.0:
            items.append(
                _make_item(
                    code="FIN002",
                    severity="critical",
                    title="当月已有营收但管理账采购实付为 0",
                    detail=f"{ym} 已实现营收 ¥{total_revenue:,.2f}，但中央管理账未查到任何已付款「货款/包材/代发实付(goods_purchase)」，管理账实付结余将严重虚高（请勿当作真实净利润）。",
                    warehouse_key=wh_scope,
                    affected_count=1,
                    affected_amount=total_revenue,
                    page="ledger",
                    tab="entries",
                    month=ym,
                )
            )

        # 计算经营毛利与采购实付覆盖率，支撑 FIN015/FIN016/FIN017/FIN018
        op_m_res = compute_monthly_operating_totals(
            d_from,
            d_to,
            wh=wh_scope,
            exclude_other=True,
            get_warehouses_fn=get_warehouses,
            get_sessionmaker_fn=get_sessionmaker,
        )
        op_m = (op_m_res.get("months") or {}).get(ym) or {}
        op_gross_profit = round(float(op_m.get("gross_profit") or 0.0), 2)
        goods_cogs = round(float(op_m.get("goods_cogs") or 0.0), 2)
        brush_cost = round(float(op_m.get("brush_cost") or 0.0), 2)

        cov = compute_purchase_coverage(
            [w["key"] for w in target_whs],
            d_from,
            d_to,
            cdb,
            goods_cogs=goods_cogs,
            get_sessionmaker_fn=get_sessionmaker,
        )
        by_wh_cov = cov.get("by_warehouse") or {}
        for w in target_whs:
            wk = w["key"]
            wname = w["name"] or wk
            wh_rev = rev_by_wh.get(wk, 0.0)
            cw = by_wh_cov.get(wk) or {}
            exp_w = float(cw.get("expected_paid") or 0.0)
            led_w = float(cw.get("ledger_total") or 0.0)
            rate_w = cw.get("coverage_rate")
            if wh_rev > 0.01 and exp_w > 0.01 and led_w <= 0.01:
                items.append(
                    _make_item(
                        code="FIN015",
                        severity="critical",
                        title=f"分仓「{wname}」采货实付未同步至管理账",
                        detail=f"{ym} {wname} 已有营收 ¥{wh_rev:,.2f} 且业务侧应同步已付采购/代发 ¥{exp_w:,.2f}，但管理账 goods_purchase 为 ¥0.00，实付结余严重失真。",
                        warehouse_key=wk,
                        affected_count=1,
                        affected_amount=exp_w,
                        page="ledger",
                        tab="entries",
                        month=ym,
                    )
                )
            elif exp_w > 0.01 and rate_w is not None and rate_w < 80.0:
                items.append(
                    _make_item(
                        code="FIN016",
                        severity="critical",
                        title=f"分仓「{wname}」采货登记覆盖率偏低（{rate_w:.1f}%）",
                        detail=f"{ym} {wname} 业务已付采购/代发 ¥{exp_w:,.2f}，管理账仅登记 ¥{led_w:,.2f}（缺口 ¥{max(exp_w - led_w, 0.0):,.2f}），管理账实付结余不可直接参考。",
                        warehouse_key=wk,
                        affected_count=1,
                        affected_amount=round(max(exp_w - led_w, 0.0), 2),
                        page="ledger",
                        tab="entries",
                        month=ym,
                    )
                )
            elif exp_w > 0.01 and rate_w is not None and rate_w < 95.0:
                items.append(
                    _make_item(
                        code="FIN017",
                        severity="warning",
                        title=f"分仓「{wname}」采货登记覆盖率不足 95%（{rate_w:.1f}%）",
                        detail=f"{ym} {wname} 业务已付采购/代发 ¥{exp_w:,.2f}，管理账已登记 ¥{led_w:,.2f}（差额 ¥{max(exp_w - led_w, 0.0):,.2f}），建议核对漏同步单据。",
                        warehouse_key=wk,
                        affected_count=1,
                        affected_amount=round(max(exp_w - led_w, 0.0), 2),
                        page="ledger",
                        tab="entries",
                        month=ym,
                    )
                )

        # FIN018: 管理账实付结余明显高于经营毛利（且非有效残次变现所致），阻断把假结余当净利
        def_q = select(LedgerEntry).where(
            LedgerEntry.nature == "defect_recovery",
            func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid",
            LedgerEntry.date >= d_from,
            LedgerEntry.date <= d_to,
        )
        lab_q = select(func.coalesce(func.sum(LedgerEntry.amount), 0.0)).where(
            LedgerEntry.nature == "labor_settle",
            func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid",
            func.coalesce(func.nullif(LedgerEntry.settle_month, ""), func.substr(LedgerEntry.date, 1, 7)) == ym,
        )
        per_q = select(func.coalesce(func.sum(LedgerEntry.amount), 0.0)).where(
            LedgerEntry.nature == "period_expense",
            func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid",
            LedgerEntry.date >= d_from,
            LedgerEntry.date <= d_to,
        )
        if not is_all:
            def_q = def_q.where(LedgerEntry.warehouse_key == wh_scope)
            lab_q = lab_q.where(LedgerEntry.warehouse_key == wh_scope)
            per_q = per_q.where(LedgerEntry.warehouse_key == wh_scope)
        defect_all = 0.0
        defect_valid = 0.0
        for de in cdb.execute(def_q).scalars():
            da = float(de.amount or 0.0)
            defect_all += da
            if not is_purchase_refund_entry(de):
                defect_valid += da
        labor_sum = float(cdb.execute(lab_q).scalar() or 0.0)
        period_sum = float(cdb.execute(per_q).scalar() or 0.0)

        # FIN005: 本地广告消耗日期覆盖缺失 / 尚未同步
        today = _date.today()
        check_to = d_to
        if ym == today.strftime("%Y-%m"):
            yesterday_iso = (today - timedelta(days=1)).isoformat()
            if d_from <= yesterday_iso < d_to:
                check_to = yesterday_iso
        ad_info = local_ad_spend_for_range(cdb, d_from, check_to, "" if is_all else wh_scope)
        exp_days = int(ad_info.get("expected_days") or 0)
        cov_days = int(ad_info.get("covered_days") or 0)
        miss_days = int(ad_info.get("missing_days") or 0)
        cov_rate = float(ad_info.get("coverage_rate") or 0.0)
        if exp_days > 0:
            if cov_days == 0:
                items.append(
                    _make_item(
                        code="FIN005",
                        severity="critical",
                        title="当月本地广告消耗尚未同步",
                        detail=f"{ym}（考核区间 {d_from}~{check_to}，共 {exp_days} 天）本地广告消耗记录为 0 天，利润表广告费可能漏扣。",
                        warehouse_key=wh_scope,
                        affected_count=exp_days,
                        affected_amount=0.0,
                        page="ads",
                        tab="spends",
                        month=ym,
                    )
                )
            elif not ad_info.get("is_complete_coverage"):
                sev = "critical" if cov_rate < 0.5 else "warning"
                sample_miss = "、".join((ad_info.get("missing_dates") or [])[:5])
                miss_hint = f"（缺失日期示例：{sample_miss}）" if sample_miss else ""
                items.append(
                    _make_item(
                        code="FIN005",
                        severity=sev,
                        title="本地广告消耗日期覆盖不完整",
                        detail=(
                            f"{ym} 本地广告仅覆盖 {cov_days}/{exp_days} 天（覆盖率 {cov_rate * 100:.1f}%，"
                            f"缺失 {miss_days} 天）{miss_hint}，已录消耗 ¥{ad_info['total']:,.2f}。"
                        ),
                        warehouse_key=wh_scope,
                        affected_count=miss_days,
                        affected_amount=float(ad_info.get("total") or 0.0),
                        page="ads",
                        tab="spends",
                        month=ym,
                    )
                )

        # FIN006: 京东物流账单汇总页与解析明细金额不平
        active_batches = list(
            cdb.execute(
                select(ExpressBillBatch).where(
                    ExpressBillBatch.settle_month == ym,
                    ExpressBillBatch.status == "active",
                )
            ).scalars()
        )
        mismatched_batches: list[dict[str, Any]] = []
        for b in active_batches:
            rc = parse_batch_recon(b)
            if rc["recon_status"] == "mismatch":
                mismatched_batches.append({
                    "id": b.id,
                    "filename": b.filename or b.bill_no or f"批次#{b.id}",
                    "summary_total": rc["summary_total"],
                    "total_actual": round(float(b.total_actual or 0.0), 2),
                    "recon_diff": rc["recon_diff"],
                })
        if mismatched_batches:
            diff_sum = round(sum(abs(float(x["recon_diff"] or 0.0)) for x in mismatched_batches), 2)
            brief = "；".join(
                f"《{x['filename']}》明细 ¥{x['total_actual']:,.2f} vs 汇总页 ¥{x['summary_total']:,.2f}（差 {x['recon_diff']:+.2f}）"
                for x in mismatched_batches[:3]
            )
            items.append(
                _make_item(
                    code="FIN006",
                    severity="critical",
                    title="京东物流账单汇总页与明细合计金额不平",
                    detail=f"{ym} 有 {len(mismatched_batches)} 份京东物流账单校验不平：{brief}。请检查是否漏解析工作表或存在重复/异常行。",
                    warehouse_key="all",
                    affected_count=len(mismatched_batches),
                    affected_amount=diff_sum,
                    page="express-reconcile",
                    tab="batches",
                    month=ym,
                )
            )

        # FIN008: 负库存商品未回补
        if neg_stock_rows:
            neg_stock_rows.sort(key=lambda x: x["stock"])
            top_desc = "、".join(
                f"{(r['warehouse_name'] + '·') if is_all else ''}{r['name']}({r['stock']:g}{r['unit']})"
                for r in neg_stock_rows[:5]
            )
            neg_amt = round(sum(r["stock_value"] for r in neg_stock_rows), 2)
            unique_whs = {r["warehouse_key"] for r in neg_stock_rows}
            wk_out = next(iter(unique_whs)) if len(unique_whs) == 1 else wh_scope
            items.append(
                _make_item(
                    code="FIN008",
                    severity="warning",
                    title=f"存在 {len(neg_stock_rows)} 个负库存商品未回补",
                    detail=f"以下库存商品当前账面库存为负，可能导致 FIFO 成本回退或库存货值失真：{top_desc}{' 等' if len(neg_stock_rows) > 5 else ''}。",
                    warehouse_key=wk_out,
                    affected_count=len(neg_stock_rows),
                    affected_amount=neg_amt,
                    page="products",
                    tab="stock",
                    month=ym,
                )
            )

        # FIN009: 当月已付款非刷单销售行存在 0 成本商品
        if zero_cost_count > 0:
            prod_hint = f"（涉及：{'、'.join(zero_cost_products)}）" if zero_cost_products else ""
            items.append(
                _make_item(
                    code="FIN009",
                    severity="warning",
                    title=f"当月存在 {zero_cost_count} 条 0 成本销售行",
                    detail=f"{ym} 已付款非刷单销售明细中有 {zero_cost_count} 行商品成本为 0，对应销售额 ¥{zero_cost_amount:,.2f}{prod_hint}，运营单品毛利可能偏高。",
                    warehouse_key=wh_scope,
                    affected_count=zero_cost_count,
                    affected_amount=zero_cost_amount,
                    page="outbound",
                    tab="list",
                    month=ym,
                )
            )

        # FIN020: 0 成本非刷单销售额占比超过营收 1%（实质性毛利失真提醒）
        if total_revenue > 0.01 and zero_cost_amount > total_revenue * 0.01:
            zc_ratio = zero_cost_amount / total_revenue * 100.0
            items.append(
                _make_item(
                    code="FIN020",
                    severity="critical" if zc_ratio >= 5.0 else "warning",
                    title=f"0 成本销售占比达 {zc_ratio:.1f}%（影响毛利可信度）",
                    detail=f"{ym} 0 成本非刷单销售额 ¥{zero_cost_amount:,.2f}，占总营收 {zc_ratio:.1f}%（超过 1% 阈值），请优先补全商品成本或入库单价。",
                    warehouse_key=wh_scope,
                    affected_count=zero_cost_count,
                    affected_amount=zero_cost_amount,
                    page="outbound",
                    tab="list",
                    month=ym,
                )
            )

        # 完成 FIN018 计算（使用已查询的广告消耗与有效账单，避免管理实付结余被误当真实净利）
        exp_bill_total = sum(float(b.total_actual or 0.0) for b in active_batches) if is_all else 0.0
        mgmt_surplus_est = round(
            total_revenue
            + defect_all
            - goods_purchase
            - exp_bill_total
            - labor_sum
            - brush_cost
            - float(ad_info.get("total") or 0.0)
            - period_sum,
            2,
        )
        if total_revenue > 0.01 and (mgmt_surplus_est - defect_valid) > (op_gross_profit + 1000.0):
            gap_v = round(mgmt_surplus_est - op_gross_profit, 2)
            items.append(
                _make_item(
                    code="FIN018",
                    severity="critical",
                    title="管理账实付结余异常高于经营毛利",
                    detail=(
                        f"{ym} 估算实付结余 ¥{mgmt_surplus_est:,.2f} 高于经营毛利 ¥{op_gross_profit:,.2f}"
                        f"（高出 ¥{gap_v:,.2f}，且超出有效残次变现 ¥{defect_valid:,.2f}），"
                        "说明采货/物流/人工实付可能大量漏登，切勿将实付结余当作真实净利润。"
                    ),
                    warehouse_key=wh_scope,
                    affected_count=1,
                    affected_amount=gap_v,
                    page="ledger",
                    tab="entries",
                    month=ym,
                )
            )

        # FIN011: 当月盘点结转与旧「库存损耗」其他收支存在重复风险
        cl_q = select(StockLossClosure).where(
            StockLossClosure.month == ym,
            StockLossClosure.status == "closed",
        )
        if not is_all:
            cl_q = cl_q.where(StockLossClosure.warehouse_key == wh_scope)
        closures = list(cdb.execute(cl_q).scalars())
        overlap_whs = [c.warehouse_key for c in closures if c.warehouse_key in legacy_loss_by_wh]
        if overlap_whs:
            ov_cnt = sum(legacy_loss_by_wh[wk][0] for wk in overlap_whs)
            ov_amt = round(sum(legacy_loss_by_wh[wk][1] for wk in overlap_whs), 2)
            wh_names = "、".join(_wh_label(wk) for wk in sorted(set(overlap_whs)))
            items.append(
                _make_item(
                    code="FIN011",
                    severity="warning",
                    title="盘点损益结转与旧「库存损耗」其他收支并存",
                    detail=(
                        f"{ym} 在 {wh_names} 同时存在已结转的盘点损益记录与 {ov_cnt} 笔旧「库存损耗」其他收支（合计 ¥{ov_amt:,.2f}），"
                        "在历史/核对口径下存在重复扣减风险，建议核实并清理重复记录。"
                    ),
                    warehouse_key=overlap_whs[0] if len(overlap_whs) == 1 else wh_scope,
                    affected_count=ov_cnt,
                    affected_amount=ov_amt,
                    page="express-reconcile",
                    tab="stock-loss",
                    month=ym,
                )
            )

        # FIN014: 全公司未设估调但分仓有估调，或存在未填备注/待确认估调
        adj_rows = list(
            cdb.execute(select(FinanceMonthAdjust).where(FinanceMonthAdjust.month == ym)).scalars()
        )
        all_adj = next((a for a in adj_rows if a.warehouse_key == "all"), None)
        wh_adjs = [a for a in adj_rows if a.warehouse_key != "all" and abs(float(a.amount or 0.0)) > 1e-6]
        if is_all:
            has_all_adj = all_adj is not None and abs(float(all_adj.amount or 0.0)) > 1e-6
            if not has_all_adj and wh_adjs:
                sub_sum = round(sum(float(a.amount or 0.0) for a in wh_adjs), 2)
                sub_desc = "、".join(f"{_wh_label(a.warehouse_key)}(¥{float(a.amount):+,.2f})" for a in wh_adjs)
                items.append(
                    _make_item(
                        code="FIN014",
                        severity="warning",
                        title="全公司未设存货估调，但分仓存在估调记录",
                        detail=f"{ym} 全公司口径未设置月度存货人工估调，但分仓已设估调：{sub_desc}（合计 ¥{sub_sum:+,.2f}）。全公司合并利润表不会自动累加分仓估调，请确认是否需同步维护。",
                        warehouse_key="all",
                        affected_count=len(wh_adjs),
                        affected_amount=abs(sub_sum),
                        page="report",
                        tab="profit-statement",
                        month=ym,
                    )
                )
            elif has_all_adj:
                amt = round(float(all_adj.amount or 0.0), 2)
                has_remark = bool((all_adj.remark or "").strip())
                items.append(
                    _make_item(
                        code="FIN014",
                        severity="info" if has_remark else "warning",
                        title="当月全公司存货估调待补充说明" if not has_remark else "当月全公司存在存货人工估调",
                        detail=(
                            f"{ym} 全公司存货人工估调为 ¥{amt:+,.2f}"
                            + (f"（备注：{all_adj.remark.strip()}）" if has_remark else "，尚未填写估调依据备注，建议补充说明以便审计复核。")
                        ),
                        warehouse_key="all",
                        affected_count=1,
                        affected_amount=abs(amt),
                        page="report",
                        tab="profit-statement",
                        month=ym,
                    )
                )
        else:
            cur_adj = next((a for a in adj_rows if a.warehouse_key == wh_scope and abs(float(a.amount or 0.0)) > 1e-6), None)
            if cur_adj is not None:
                amt = round(float(cur_adj.amount or 0.0), 2)
                has_remark = bool((cur_adj.remark or "").strip())
                items.append(
                    _make_item(
                        code="FIN014",
                        severity="info" if has_remark else "warning",
                        title="当月分仓存货估调待补充说明" if not has_remark else "当月分仓存在存货人工估调",
                        detail=(
                            f"{ym} {_wh_label(wh_scope)} 存货人工估调为 ¥{amt:+,.2f}"
                            + (f"（备注：{cur_adj.remark.strip()}）" if has_remark else "，尚未填写估调依据备注，建议补充说明。")
                        ),
                        warehouse_key=wh_scope,
                        affected_count=1,
                        affected_amount=abs(amt),
                        page="report",
                        tab="profit-statement",
                        month=ym,
                    )
                )
    finally:
        if own_cdb:
            cdb.close()

    items.sort(key=lambda x: (_SEV_ORDER.get(x["severity"], 9), x["code"], x["warehouse_key"]))
    present_codes = {x["code"] for x in items}
    crit_n = sum(1 for x in items if x["severity"] == "critical")
    warn_n = sum(1 for x in items if x["severity"] == "warning")
    info_n = sum(1 for x in items if x["severity"] == "info")
    penalty = sum(_SEV_PENALTY.get(x["severity"], 0) for x in items)
    score = max(0, min(100, 100 - penalty))

    # 硬性评分封顶：存在读库失败或账单金额不平最高 49 分；采货缺登/假结余风险最高 59 分
    if failed_warehouses or "FIN001" in present_codes or "FIN006" in present_codes:
        score = min(score, 49)
    if present_codes & {"FIN015", "FIN016", "FIN018", "FIN002"}:
        score = min(score, 59)

    status = "critical" if crit_n > 0 else ("warning" if warn_n > 0 else "healthy")
    blocking_codes = sorted(
        present_codes & {"FIN001", "FIN002", "FIN006", "FIN015", "FIN016", "FIN018", "FIN020"}
    )
    payment_quality = str(cov.get("payment_quality") or "na")
    if failed_warehouses or any(x["code"] == "FIN020" and x["severity"] == "critical" for x in items):
        profit_quality = "incomplete"
    elif total_revenue <= 0.01:
        profit_quality = "na"
    elif not (present_codes & {"FIN005", "FIN006", "FIN009", "FIN020"}):
        profit_quality = "confirmed"
    else:
        profit_quality = "estimated"
    can_show_cash_surplus = (
        payment_quality != "incomplete"
        and not bool(present_codes & {"FIN015", "FIN016", "FIN018", "FIN002"})
    )

    meta = build_report_meta(
        basis="finance_health_audit",
        date_basis="business_date",
        warehouse_scope=wh_scope,
        includes_hq=is_all,
        data_version=get_finance_version(wh_scope),
        expected_warehouses=len(target_whs),
        loaded_warehouses=loaded_whs,
        failed_warehouses=failed_warehouses,
    )
    return {
        "ok": True,
        "month": ym,
        "wh": wh_scope,
        "score": score,
        "status": status,
        "profit_quality": profit_quality,
        "payment_quality": payment_quality,
        "can_show_cash_surplus": can_show_cash_surplus,
        "blocking_codes": blocking_codes,
        "purchase_coverage": {
            "purchase_coverage_rate": cov.get("purchase_coverage_rate"),
            "expected_paid_purchase": cov.get("expected_paid_purchase", 0.0),
            "ledger_goods_purchase": cov.get("ledger_goods_purchase", 0.0),
            "payment_quality": payment_quality,
        },
        "summary": {
            "critical": crit_n,
            "warning": warn_n,
            "info": info_n,
            "total": len(items),
        },
        "items": items,
        "meta": meta,
    }
