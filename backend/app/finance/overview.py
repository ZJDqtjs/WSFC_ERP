"""P1-02 / P1-03 / P1-04 经营总览、月度财务趋势与应收应付账龄分析引擎。"""
from __future__ import annotations

from datetime import date as _date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..brush import brush_adjust_sql
from ..database import (
    DEFAULT_WAREHOUSE_KEY,
    current_warehouse_name,
    get_sessionmaker,
    get_warehouses,
)
from ..models import (
    AdDailySpend,
    DropshipBill,
    ExpressBillBatch,
    ExpressBillItem,
    FinanceMonthAdjust,
    FinanceRecord,
    Inbound,
    LedgerEntry,
    OtherExpense,
    Outbound,
    Product,
    StockLossClosure,
    WarehouseIn,
)
from ..routers.ledger import HQ_KEY, amortized_amount_in_range
from .cache import get_finance_version
from .calendar import clamp_iso_date, month_bounds_exact, parse_month, recent_months, shift_month
from .contracts import build_report_meta
from .health import compute_finance_health
from .operating import compute_monthly_operating_totals
from .profit import (
    compute_express_reconciliation_delta,
    compute_operating_net_profit,
    compute_purchase_coverage,
    is_packing_labor_entry,
    is_purchase_refund_entry,
    split_express_ledger_against_batches,
)

_PENDING_STATUSES = ("unpaid", "partial")


def _wh_label(wk: str) -> str:
    if not wk or wk == "all":
        return "全公司合并（含总部）"
    if wk == HQ_KEY:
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


def _aging_bucket(days: int) -> str:
    if days <= 7:
        return "d0_7"
    if days <= 30:
        return "d8_30"
    if days <= 60:
        return "d31_60"
    return "d60_plus"


def _calc_days(doc_date: str, as_of_dt: _date) -> int:
    s = (doc_date or "").strip()[:10]
    if not s:
        return 0
    try:
        d = _date.fromisoformat(clamp_iso_date(s))
        return max(0, (as_of_dt - d).days)
    except ValueError:
        return 0


def compute_aging_analysis(
    as_of: str = "",
    wh: str = "all",
    direction: str = "payable",
    include_dropship: bool = True,
    *,
    central_db: Session | None = None,
) -> dict[str, Any]:
    """应收/应付账龄分析（按业务日期计算挂账天数：0~7天 / 8~30天 / 31~60天 / 60天以上）。

    - direction='payable'   : 供应商入库应付 + 代发应付（include_dropship=True）+ 未付其他收支/手工支出/管理账应付；
    - direction='receivable': 未收出库应收 + 未收入仓应收 + 未收手工收入。
    """
    dir_norm = (direction or "payable").strip().lower()
    if dir_norm not in ("payable", "receivable"):
        raise ValueError(f"direction 必须为 payable 或 receivable，收到：{direction!r}")

    as_of_iso = clamp_iso_date(as_of) if (as_of or "").strip() else _date.today().isoformat()
    as_of_dt = _date.fromisoformat(as_of_iso)
    is_all, wh_scope, target_whs = _target_warehouses(wh)

    docs: list[dict[str, Any]] = []
    failed_warehouses: list[dict[str, Any]] = []
    loaded_whs = 0

    def _add_doc(
        *,
        wk: str,
        wname: str,
        counterparty: str,
        code: str,
        doc_date: str,
        amount: float,
        kind: str,
        remark: str = "",
    ) -> None:
        amt = round(float(amount or 0.0), 2)
        if amt <= 0.005:
            return
        days = _calc_days(doc_date, as_of_dt)
        docs.append({
            "warehouse_key": wk,
            "warehouse_name": wname,
            "counterparty": counterparty,
            "code": code,
            "date": (doc_date or "")[:10],
            "days": days,
            "bucket": _aging_bucket(days),
            "amount": amt,
            "kind": kind,
            "remark": (remark or "")[:200],
        })

    for w in target_whs:
        wk = w["key"]
        wname = w["name"] or wk
        sess = None
        try:
            sess = get_sessionmaker(wk)()
            if dir_norm == "payable":
                # 1) 供应商入库应付（扣除对应采购退货）
                ret_of: dict[int, float] = {}
                for oid, ramt in sess.execute(
                    select(Inbound.return_of_id, func.coalesce(func.sum(Inbound.total_amount), 0.0))
                    .where(Inbound.is_return.is_(True), Inbound.return_of_id.isnot(None))
                    .group_by(Inbound.return_of_id)
                ).all():
                    if oid:
                        ret_of[int(oid)] = abs(round(float(ramt or 0.0), 2))

                inb_rows = sess.execute(
                    select(Inbound)
                    .options(selectinload(Inbound.product))
                    .where(
                        func.coalesce(Inbound.pay_status, "paid").in_(_PENDING_STATUSES),
                        func.coalesce(Inbound.is_return, False).is_(False),
                        Inbound.date <= as_of_iso,
                    )
                ).scalars().all()
                for r in inb_rows:
                    due = round(
                        float(r.total_amount or 0.0)
                        + float(getattr(r, "adjust_amount", 0.0) or 0.0)
                        + float(getattr(r, "freight", 0.0) or 0.0)
                        + float(getattr(r, "handling", 0.0) or 0.0)
                        + float(getattr(r, "fee", 0.0) or 0.0),
                        2,
                    )
                    refunded = ret_of.get(r.id, 0.0)
                    status = getattr(r, "pay_status", "paid") or "paid"
                    if status == "partial":
                        paid_amt = max(0.0, min(float(getattr(r, "paid_amount", 0.0) or 0.0), due))
                        unpaid_amt = round(due - paid_amt - refunded, 2)
                    else:
                        unpaid_amt = round(due - refunded, 2)
                    cp = (r.supplier or "").strip() or "未填供应商"
                    _add_doc(
                        wk=wk,
                        wname=wname,
                        counterparty=cp,
                        code=r.code or f"INB-{r.id}",
                        doc_date=r.date,
                        amount=unpaid_amt,
                        kind="inbound",
                        remark=r.remark or (r.product.name if r.product else ""),
                    )

                # 2) 代发应付（DropshipBill）
                if include_dropship:
                    ds_rows = sess.execute(
                        select(
                            DropshipBill.id,
                            DropshipBill.outbound_code,
                            DropshipBill.date,
                            DropshipBill.product_name,
                            DropshipBill.spec,
                            DropshipBill.amount,
                            Product.warehouse_party,
                        )
                        .outerjoin(Product, Product.id == DropshipBill.product_id)
                        .where(
                            func.coalesce(DropshipBill.pay_status, "unpaid").in_(_PENDING_STATUSES),
                            DropshipBill.date <= as_of_iso,
                        )
                    ).all()
                    for did, ob_code, ddate, pname, spec, amt, wparty in ds_rows:
                        wp_txt = (wparty or "").strip()
                        cp = wp_txt if wp_txt else f"代发·{(pname or '未命名商品').strip()}"
                        _add_doc(
                            wk=wk,
                            wname=wname,
                            counterparty=cp,
                            code=ob_code or f"DS-{did}",
                            doc_date=ddate,
                            amount=float(amt or 0.0),
                            kind="dropship",
                            remark=f"{pname or ''} {spec or ''}".strip(),
                        )

                # 3) 未付其他收支（手工登记）
                oe_rows = sess.execute(
                    select(OtherExpense.id, OtherExpense.date, OtherExpense.category, OtherExpense.amount, OtherExpense.remark)
                    .where(
                        func.coalesce(OtherExpense.ref_type, "") == "",
                        func.coalesce(OtherExpense.pay_status, "paid").in_(_PENDING_STATUSES),
                        OtherExpense.date <= as_of_iso,
                    )
                ).all()
                for oe_id, odate, cat, amt, rem in oe_rows:
                    _add_doc(
                        wk=wk,
                        wname=wname,
                        counterparty=f"未付费用·{(cat or '其他收支').strip()}",
                        code=f"OE-{oe_id}",
                        doc_date=odate,
                        amount=float(amt or 0.0),
                        kind="otherexp",
                        remark=rem or "",
                    )

                # 4) 未付手工财务支出
                fin_rows = sess.execute(
                    select(FinanceRecord.id, FinanceRecord.date, FinanceRecord.category, FinanceRecord.amount, FinanceRecord.remark)
                    .where(
                        FinanceRecord.ref_type == "manual",
                        FinanceRecord.type == "expense",
                        func.coalesce(FinanceRecord.pay_status, "paid").in_(_PENDING_STATUSES),
                        FinanceRecord.date <= as_of_iso,
                    )
                ).all()
                for fid, fdate, cat, amt, rem in fin_rows:
                    _add_doc(
                        wk=wk,
                        wname=wname,
                        counterparty=f"手工支出·{(cat or '未分类').strip()}",
                        code=f"FIN-{fid}",
                        doc_date=fdate,
                        amount=float(amt or 0.0),
                        kind="finance",
                        remark=rem or "",
                    )
            else:
                # 应收：未收出库单 + 未收入仓单 + 未收手工收入
                ob_rows = sess.execute(
                    select(
                        Outbound.id,
                        Outbound.code,
                        Outbound.date,
                        Outbound.customer,
                        Outbound.total_amount,
                        Outbound.adjust_amount,
                        Outbound.settle_income,
                        Outbound.remark,
                    )
                    .where(
                        func.coalesce(Outbound.pay_status, "paid").in_(_PENDING_STATUSES),
                        func.coalesce(Outbound.is_return, 0) == 0,
                        Outbound.date <= as_of_iso,
                    )
                ).all()
                for oid, code, odate, cust, tamt, adj, sinc, rem in ob_rows:
                    rec_amt = round(float(tamt or 0.0) + float(adj or 0.0) + float(sinc or 0.0), 2)
                    _add_doc(
                        wk=wk,
                        wname=wname,
                        counterparty=(cust or "").strip() or "未填客户",
                        code=code or f"CK-{oid}",
                        doc_date=odate,
                        amount=rec_amt,
                        kind="outbound",
                        remark=rem or "",
                    )

                wi_rows = sess.execute(
                    select(
                        WarehouseIn.id,
                        WarehouseIn.code,
                        WarehouseIn.date,
                        WarehouseIn.center,
                        WarehouseIn.product_name,
                        WarehouseIn.amount,
                        WarehouseIn.remark,
                    )
                    .where(
                        func.coalesce(WarehouseIn.pay_status, "paid").in_(_PENDING_STATUSES),
                        WarehouseIn.date <= as_of_iso,
                    )
                ).all()
                for wid, code, wdate, center, pname, amt, rem in wi_rows:
                    _add_doc(
                        wk=wk,
                        wname=wname,
                        counterparty=(center or "").strip() or "京东入仓",
                        code=code or f"RC-{wid}",
                        doc_date=wdate,
                        amount=float(amt or 0.0),
                        kind="warehouse_in",
                        remark=rem or pname or "",
                    )

                fin_in_rows = sess.execute(
                    select(FinanceRecord.id, FinanceRecord.date, FinanceRecord.category, FinanceRecord.amount, FinanceRecord.remark)
                    .where(
                        FinanceRecord.ref_type == "manual",
                        FinanceRecord.type == "income",
                        func.coalesce(FinanceRecord.pay_status, "paid").in_(_PENDING_STATUSES),
                        FinanceRecord.date <= as_of_iso,
                    )
                ).all()
                for fid, fdate, cat, amt, rem in fin_in_rows:
                    _add_doc(
                        wk=wk,
                        wname=wname,
                        counterparty=f"手工收入·{(cat or '未分类').strip()}",
                        code=f"FIN-{fid}",
                        doc_date=fdate,
                        amount=float(amt or 0.0),
                        kind="finance",
                        remark=rem or "",
                    )

            loaded_whs += 1
        except Exception as exc:
            failed_warehouses.append({"key": wk, "name": wname, "error": str(exc)})
        finally:
            if sess is not None:
                sess.close()

    # 5) 应付模式下补充中央管理账未付费用（排除 auto_sync 避免与分仓入库/代发重复）
    if dir_norm == "payable":
        own_cdb = central_db is None
        cdb = central_db or get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
        try:
            lq = select(LedgerEntry).where(
                LedgerEntry.direction == "expense",
                LedgerEntry.pay_status == "unpaid",
                func.coalesce(LedgerEntry.source, "") != "auto_sync",
                LedgerEntry.date <= as_of_iso,
            )
            if not is_all:
                lq = lq.where(LedgerEntry.warehouse_key == wh_scope)
            for e in cdb.execute(lq).scalars():
                cp = (e.counterparty or "").strip() or f"管理账·{(e.category or '未付费用').strip()}"
                _add_doc(
                    wk=e.warehouse_key or HQ_KEY,
                    wname=_wh_label(e.warehouse_key or HQ_KEY),
                    counterparty=cp,
                    code=f"LDG-{e.id}",
                    doc_date=e.date,
                    amount=float(e.amount or 0.0),
                    kind="ledger",
                    remark=e.remark or e.category or "",
                )
        finally:
            if own_cdb:
                cdb.close()

    # 按往来方聚合账龄桶
    summary = {
        "d0_7": 0.0,
        "d8_30": 0.0,
        "d31_60": 0.0,
        "d60_plus": 0.0,
        "total": 0.0,
        "count": len(docs),
        "by_kind": {},
    }
    cp_map: dict[str, dict[str, Any]] = {}
    for d in docs:
        b = d["bucket"]
        amt = d["amount"]
        summary[b] = round(summary[b] + amt, 2)
        summary["total"] = round(summary["total"] + amt, 2)
        summary["by_kind"][d["kind"]] = round(summary["by_kind"].get(d["kind"], 0.0) + amt, 2)

        cp = d["counterparty"]
        row = cp_map.get(cp)
        if row is None:
            row = {
                "counterparty": cp,
                "d0_7": 0.0,
                "d8_30": 0.0,
                "d31_60": 0.0,
                "d60_plus": 0.0,
                "total": 0.0,
                "count": 0,
                "max_days": 0,
                "_kinds": set(),
            }
            cp_map[cp] = row
        row[b] = round(row[b] + amt, 2)
        row["total"] = round(row["total"] + amt, 2)
        row["count"] += 1
        if d["days"] > row["max_days"]:
            row["max_days"] = d["days"]
        row["_kinds"].add(d["kind"])

    counterparties = []
    for r in cp_map.values():
        r["kinds"] = sorted(r.pop("_kinds"))
        counterparties.append(r)
    counterparties.sort(key=lambda x: (-x["total"], -x["max_days"], x["counterparty"]))
    docs.sort(key=lambda x: (-x["days"], -x["amount"], x["code"]))

    meta = build_report_meta(
        basis=f"aging_{dir_norm}",
        date_basis="business_date",
        warehouse_scope=wh_scope,
        includes_hq=is_all and dir_norm == "payable",
        data_version=get_finance_version(wh_scope),
        expected_warehouses=len(target_whs),
        loaded_warehouses=loaded_whs,
        failed_warehouses=failed_warehouses,
    )
    return {
        "ok": True,
        "as_of": as_of_iso,
        "wh": wh_scope,
        "direction": dir_norm,
        "include_dropship": bool(include_dropship) if dir_norm == "payable" else False,
        "days_basis": "business_date",
        "days_basis_note": "账龄天数按单据业务日期至统计基准日（as_of）的自然日差计算，口径为「挂账天数」（非发票到期逾期天数）。",
        "summary": summary,
        "counterparties": counterparties,
        "items": docs,
        "meta": meta,
    }


def compute_finance_trends(
    end_month: str = "",
    months: int = 6,
    wh: str = "all",
    *,
    central_db: Session | None = None,
) -> dict[str, Any]:
    """近 N 个月（默认 6，最多 12）月度财务经营趋势（默认以经营核算净利为主口径，保留实付结余核对）。"""
    end_ym = (end_month or "").strip() or _date.today().strftime("%Y-%m")
    if not parse_month(end_ym):
        raise ValueError(f"无效月份格式：{end_month!r}，应为 YYYY-MM")
    n = max(1, min(int(months or 6), 12))
    month_keys = recent_months(end_ym, n)
    span_from = month_bounds_exact(month_keys[0])[0]
    span_to = month_bounds_exact(month_keys[-1])[1]
    is_all, wh_scope, target_whs = _target_warehouses(wh)

    # 通过统一经营聚合（支持 op_day 快照加速）一次获取多月营收/结转成本/刷单/打包与快递估算
    op_monthly = compute_monthly_operating_totals(
        span_from,
        span_to,
        wh=wh_scope,
        exclude_other=True,
        get_warehouses_fn=get_warehouses,
        get_sessionmaker_fn=get_sessionmaker,
    )
    op_by_m = op_monthly.get("months") or {}
    loaded_whs = int(op_monthly.get("loaded_warehouses") or 0)
    failed_warehouses = list(op_monthly.get("failed_warehouses") or [])

    # 中央库聚合
    m_gp = {m: 0.0 for m in month_keys}
    m_labor_pack = {m: 0.0 for m in month_keys}        # 分仓直发打包实发工资（参与打包人工回冲）
    m_labor_pack_whs: dict[str, set[str]] = {m: set() for m in month_keys}
    m_labor_nonpack = {m: 0.0 for m in month_keys}     # 总部/运营/入仓工资（归入期间费用，绝不冲抵未结算分仓打包人工）
    m_period = {m: 0.0 for m in month_keys}
    m_amort = {m: 0.0 for m in month_keys}
    m_defect_all = {m: 0.0 for m in month_keys}
    m_defect_valid = {m: 0.0 for m in month_keys}
    m_exp_entries: dict[str, list[LedgerEntry]] = {m: [] for m in month_keys}
    # 按物流科目拆分账单实付（delivery/transfer/storage/generic），严禁 TC 仓储误冲出库快递预估
    m_bill_by_type: dict[str, dict[str, float]] = {
        m: {"delivery": 0.0, "transfer": 0.0, "storage": 0.0, "generic": 0.0} for m in month_keys
    }
    m_bill_has_type: dict[str, dict[str, bool]] = {
        m: {"delivery": False, "transfer": False, "storage": False, "generic": False} for m in month_keys
    }
    m_ad = {m: 0.0 for m in month_keys}
    m_adj = {m: 0.0 for m in month_keys}
    m_loss_closed = {m: 0.0 for m in month_keys}

    own_cdb = central_db is None
    cdb = central_db or get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    try:
        # 1) LedgerEntry（goods_purchase / labor_settle / period_expense / defect_recovery / express_settle / amortize）
        lq = select(LedgerEntry).where(func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid")
        if not is_all:
            lq = lq.where(LedgerEntry.warehouse_key == wh_scope)
        for e in cdb.execute(lq).scalars():
            amt = float(e.amount or 0.0)
            ym_date = (e.date or "")[:7]
            ym_settle = (e.settle_month or ym_date).strip()
            if e.nature == "goods_purchase" and ym_date in m_gp:
                m_gp[ym_date] += amt
            elif e.nature == "labor_settle" and ym_settle in m_labor_pack:
                if is_packing_labor_entry(e):
                    m_labor_pack[ym_settle] += amt
                    m_labor_pack_whs[ym_settle].add(str(e.warehouse_key or ""))
                else:
                    m_labor_nonpack[ym_settle] += amt
            elif e.nature == "period_expense" and ym_date in m_period:
                m_period[ym_date] += amt
            elif e.nature == "defect_recovery" and ym_date in m_defect_all:
                m_defect_all[ym_date] += amt
                if not is_purchase_refund_entry(e):
                    m_defect_valid[ym_date] += amt
            elif e.nature == "express_settle" and ym_settle in m_exp_entries:
                m_exp_entries[ym_settle].append(e)
            elif e.nature == "amortize":
                for ym in month_keys:
                    mf, mt = month_bounds_exact(ym)
                    share = amortized_amount_in_range(e, mf, mt)
                    if share > 0:
                        m_amort[ym] += share

        # 2) ExpressBillBatch（按费用科目 delivery/transfer/storage/generic 精准分桶）
        if is_all:
            for ym, btype, cnt, tot in cdb.execute(
                select(
                    ExpressBillBatch.settle_month,
                    func.coalesce(ExpressBillBatch.bill_type, "delivery"),
                    func.count(),
                    func.coalesce(func.sum(ExpressBillBatch.total_actual), 0.0),
                )
                .where(
                    ExpressBillBatch.status == "active",
                    ExpressBillBatch.settle_month.in_(month_keys),
                )
                .group_by(ExpressBillBatch.settle_month, ExpressBillBatch.bill_type)
            ).all():
                bt = str(btype or "delivery").strip().lower()
                if bt not in ("delivery", "transfer", "storage", "generic"):
                    bt = "generic"
                if ym in m_bill_by_type and int(cnt or 0) > 0:
                    m_bill_has_type[ym][bt] = True
                    m_bill_by_type[ym][bt] = round(m_bill_by_type[ym][bt] + float(tot or 0.0), 2)
        else:
            for ym, btype, tot in cdb.execute(
                select(
                    ExpressBillBatch.settle_month,
                    func.coalesce(ExpressBillBatch.bill_type, "delivery"),
                    func.coalesce(func.sum(ExpressBillItem.actual_fee), 0.0),
                )
                .select_from(ExpressBillItem)
                .join(ExpressBillBatch, ExpressBillBatch.id == ExpressBillItem.batch_id)
                .where(
                    ExpressBillBatch.status == "active",
                    ExpressBillBatch.settle_month.in_(month_keys),
                    ExpressBillItem.warehouse_key == wh_scope,
                )
                .group_by(ExpressBillBatch.settle_month, ExpressBillBatch.bill_type)
            ).all():
                bt = str(btype or "delivery").strip().lower()
                if bt not in ("delivery", "transfer", "storage", "generic"):
                    bt = "generic"
                if ym in m_bill_by_type and abs(float(tot or 0.0)) > 1e-9:
                    m_bill_has_type[ym][bt] = True
                    m_bill_by_type[ym][bt] = round(m_bill_by_type[ym][bt] + float(tot or 0.0), 2)

        # 3) AdDailySpend 按月分组
        ad_ym = func.substr(AdDailySpend.date, 1, 7)
        ad_q = (
            select(ad_ym, func.coalesce(func.sum(AdDailySpend.spend), 0.0))
            .where(AdDailySpend.date >= span_from, AdDailySpend.date <= span_to)
            .group_by(ad_ym)
        )
        if not is_all:
            ad_q = ad_q.where(AdDailySpend.warehouse_key == wh_scope)
        for ym, spend_v in cdb.execute(ad_q).all():
            if ym in m_ad:
                m_ad[ym] = float(spend_v or 0.0)

        # 4) StockLossClosure 已结转盘点净损（统一使用 net_loss，与 report.py 完全一致）
        cl_q = select(StockLossClosure.month, func.coalesce(func.sum(StockLossClosure.net_loss), 0.0)).where(
            StockLossClosure.month.in_(month_keys),
            StockLossClosure.status == "closed",
        )
        if not is_all:
            cl_q = cl_q.where(StockLossClosure.warehouse_key == wh_scope)
        for ym, lv in cdb.execute(cl_q.group_by(StockLossClosure.month)).all():
            if ym in m_loss_closed:
                m_loss_closed[ym] = float(lv or 0.0)

        # 5) FinanceMonthAdjust（仅用于辅助实付结余，不污染经营核算净利）
        adj_wh_rows: dict[str, dict[str, float]] = {}
        for ym, wk, adj_v in cdb.execute(
            select(FinanceMonthAdjust.month, FinanceMonthAdjust.warehouse_key, FinanceMonthAdjust.amount).where(
                FinanceMonthAdjust.month.in_(month_keys)
            )
        ).all():
            if ym in m_adj:
                adj_wh_rows.setdefault(ym, {})[str(wk or "")] = float(adj_v or 0.0)
        for ym in month_keys:
            row_d = adj_wh_rows.get(ym, {})
            if is_all:
                m_adj[ym] = row_d["all"] if "all" in row_d and abs(row_d["all"]) > 1e-6 else sum(
                    v for k, v in row_d.items() if k != "all"
                )
            else:
                m_adj[ym] = row_d.get(wh_scope, 0.0)
    finally:
        if own_cdb:
            cdb.close()

    series: list[dict[str, Any]] = []
    for ym in month_keys:
        op_m = op_by_m.get(ym) or {}
        revenue = round(float(op_m.get("revenue") or 0.0), 2)
        cogs = round(float(op_m.get("cogs") or 0.0), 2)
        brush = round(float(op_m.get("brush_cost") or 0.0), 2)
        packs = op_m.get("pack_costs") or {}
        est_labor = round(float(packs.get("人工打包费") or 0.0), 2)
        est_ob_express = round(float(packs.get("快递运费") or 0.0), 2)
        est_wi_freight = round(float(op_m.get("warehouse_in_freight") or 0.0), 2)
        est_express = round(est_ob_express + est_wi_freight, 2)
        goods_cogs = round(float(op_m.get("goods_cogs") or 0.0), 2)

        goods_purchase = round(m_gp[ym], 2)
        b_has = m_bill_has_type[ym]
        b_amt = m_bill_by_type[ym]
        has_any_jd_bill = any(b_has.values())
        kept_exp, skipped_exp = split_express_ledger_against_batches(m_exp_entries[ym], has_any_jd_bill)
        # 区分京东/通用台账与非京东承运商（顺丰/德邦等）台账
        non_jd_ledger = 0.0
        jd_ledger = 0.0
        if is_all:
            if has_any_jd_bill:
                non_jd_ledger = round(sum(float(e.amount or 0.0) for e in kept_exp), 2)
            else:
                for e in kept_exp:
                    cat_rmk = f"{e.category or ''} {e.remark or ''}"
                    if any(k in cat_rmk for k in ("顺丰", "顺风", "德邦", "中通", "圆通", "韵达", "申通", "极兔", "跨越", "邮政", "ems", "EMS")) and "京东" not in cat_rmk:
                        non_jd_ledger = round(non_jd_ledger + float(e.amount or 0.0), 2)
                    else:
                        jd_ledger = round(jd_ledger + float(e.amount or 0.0), 2)

        exp_rec = compute_express_reconciliation_delta(
            est_outbound_express=est_ob_express,
            est_warehouse_in_freight=est_wi_freight,
            delivery_actual=b_amt["delivery"],
            has_delivery_bill=b_has["delivery"],
            transfer_actual=b_amt["transfer"],
            has_transfer_bill=b_has["transfer"],
            storage_actual=b_amt["storage"],
            has_storage_bill=b_has["storage"],
            generic_bill_actual=b_amt["generic"],
            has_generic_bill=b_has["generic"],
            jd_ledger_actual=jd_ledger,
            non_jd_ledger_actual=non_jd_ledger,
        )
        logistics_actual = exp_rec["logistics_actual"]
        has_express_settle = exp_rec["has_express_settlement"]

        # 人工回冲：仅分仓直发打包工资参与打包估实回冲；总部/运营/入仓工资计入期间费用，不冲抵未结算分仓打包人工
        has_pack_labor = bool(m_labor_pack_whs[ym])
        pack_labor_actual = round(m_labor_pack[ym], 2)
        nonpack_labor_actual = round(m_labor_nonpack[ym], 2)
        labor_actual = round(pack_labor_actual + nonpack_labor_actual, 2)
        # 全公司视图下仅扣减「已录入打包工资的分仓」的预估打包人工（避免 A 仓录工资误冲 B 仓未结预估）
        covered_est_labor = est_labor
        if is_all and has_pack_labor:
            by_wh_m = op_m.get("by_warehouse") or {}
            if by_wh_m:
                covered_est_labor = round(
                    sum(float((by_wh_m.get(wk) or {}).get("est_labor") or 0.0) for wk in m_labor_pack_whs[ym]),
                    2,
                )
        labor_diff_val = round(pack_labor_actual - covered_est_labor, 2) if has_pack_labor else 0.0

        ad_spend = round(m_ad[ym], 2)
        operating_expense = round(m_period[ym] + m_amort[ym] + nonpack_labor_actual, 2)
        defect_all = round(m_defect_all[ym], 2)
        defect_valid = round(m_defect_valid[ym], 2)
        inventory_adjust = round(m_adj[ym], 2)

        op_profit = compute_operating_net_profit(
            revenue=revenue,
            cogs=cogs,
            brush_cost=brush,
            ad_spend=ad_spend,
            operating_expense=operating_expense,
            valid_defect_recovery=defect_valid,
            estimated_labor=covered_est_labor,
            actual_labor=pack_labor_actual if has_pack_labor else None,
            has_labor_settlement=has_pack_labor,
            labor_diff_override=labor_diff_val,
            estimated_express=est_express,
            actual_express=logistics_actual if has_express_settle else None,
            has_express_settlement=has_express_settle,
            express_diff_override=exp_rec["express_diff"],
            express_fully_covered=exp_rec["express_fully_covered"],
            stock_loss_closed=m_loss_closed[ym],
        )

        # 辅助保留：管理账实付结余（仅当台账采货齐全时有参考意义）
        management_profit = round(
            revenue
            + defect_all
            - goods_purchase
            - logistics_actual
            - pack_labor_actual
            - brush
            - ad_spend
            - operating_expense
            + inventory_adjust,
            2,
        )
        mgmt_margin = round(management_profit / revenue * 100, 2) if abs(revenue) > 1e-9 else 0.0
        pur_to_cogs = round(goods_purchase / goods_cogs * 100, 2) if goods_cogs > 0.01 else None
        pay_quality = "incomplete" if (goods_cogs > 0.01 and goods_purchase <= 0.01) else (
            "warning" if (pur_to_cogs is not None and pur_to_cogs < 50.0) else (
                "na" if (goods_cogs <= 0.01 and goods_purchase <= 0.01) else "estimated"
            )
        )

        series.append({
            "month": ym,
            "revenue": revenue,
            "cogs": cogs,
            "goods_cogs": goods_cogs,
            "operating_gross_profit": op_profit["operating_gross_profit"],
            "gross_margin": op_profit["gross_margin"],
            "operating_net_profit": op_profit["operating_net_profit"],
            "operating_margin": op_profit["operating_margin"],
            "recon_diff": op_profit["recon_diff"],
            "labor_diff": op_profit["labor_diff"],
            "express_diff": op_profit["express_diff"],
            "stock_loss_closed": op_profit["stock_loss_closed"],
            "profit_quality": op_profit["profit_quality"],
            "goods_purchase": goods_purchase,
            "logistics_actual": logistics_actual,
            "labor_actual": labor_actual,
            "ad_spend": ad_spend,
            "operating_expense": operating_expense,
            "defect_recovery": defect_valid,
            "defect_recovery_raw": defect_all,
            "brush_cost": brush,
            "inventory_adjust": inventory_adjust,
            "management_profit": management_profit,
            "management_margin": mgmt_margin,
            "purchase_to_cogs_ratio": pur_to_cogs,
            "payment_quality": pay_quality,
            "margin": op_profit["operating_margin"],
        })

    meta = build_report_meta(
        basis="operating_reconciled_trends",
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
        "end_month": end_ym,
        "months": len(series),
        "wh": wh_scope,
        "series": series,
        "items": series,
        "meta": meta,
    }


def _kpi_mom(cur: float, prev: float | None) -> dict[str, Any]:
    cur_r = round(float(cur or 0.0), 2)
    if prev is None:
        return {"current": cur_r, "previous": None, "delta": None, "growth_rate": None}
    prev_r = round(float(prev or 0.0), 2)
    delta = round(cur_r - prev_r, 2)
    growth_rate = None if abs(prev_r) < 1e-9 else round(delta / abs(prev_r) * 100, 2)
    return {
        "current": cur_r,
        "previous": prev_r,
        "delta": delta,
        "growth_rate": growth_rate,
    }


def _compute_warehouse_contributions(
    ym: str,
    wh_scope: str,
    is_all: bool,
    target_whs: list[dict[str, str]],
    cdb: Session,
    *,
    company_cur: dict[str, Any] | None = None,
    coverage_by_wh: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], float, int, list[dict[str, Any]]]:
    """计算当月各分仓（及总部/未归属调差行）的经营核算净利，严格保证合计等于全公司经营核算净利。"""
    from .operating import compute_operating_totals_one

    d_from, d_to = month_bounds_exact(ym)
    rows_map: dict[str, dict[str, Any]] = {}
    failed_whs: list[dict[str, Any]] = []
    loaded_whs = 0
    total_inv = 0.0
    cov_map = coverage_by_wh or {}

    def _blank(wk: str, wname: str) -> dict[str, Any]:
        return {
            "warehouse_key": wk,
            "warehouse_name": wname,
            "revenue": 0.0,
            "cogs": 0.0,
            "operating_gross_profit": 0.0,
            "gross_profit": 0.0,
            "gross_margin": 0.0,
            "est_labor": 0.0,
            "est_ob_express": 0.0,
            "est_wi_freight": 0.0,
            "est_express": 0.0,
            "goods_purchase": 0.0,
            "logistics_actual": 0.0,
            "labor_actual": 0.0,
            "has_labor": False,
            "has_express": False,
            "_bill_by_type": {"delivery": 0.0, "transfer": 0.0, "storage": 0.0, "generic": 0.0},
            "_bill_has_type": {"delivery": False, "transfer": False, "storage": False, "generic": False},
            "_jd_ledger": 0.0,
            "_non_jd_ledger": 0.0,
            "brush_cost": 0.0,
            "ad_spend": 0.0,
            "operating_expense": 0.0,
            "defect_recovery": 0.0,
            "defect_recovery_raw": 0.0,
            "stock_loss_closed": 0.0,
            "recon_diff": 0.0,
            "operating_net_profit": 0.0,
            "net_margin": 0.0,
            "management_profit": 0.0,
            "margin": 0.0,
            "purchase_coverage_rate": None,
            "quality_status": "na",
            "inventory_value": 0.0,
        }

    for w in target_whs:
        wk = w["key"]
        wname = w["name"] or wk
        row = _blank(wk, wname)
        sess = None
        try:
            sess = get_sessionmaker(wk)()
            op_w = compute_operating_totals_one(sess, d_from, d_to, wk, exclude_other=True)
            inv_val = float(
                sess.execute(select(func.coalesce(func.sum(Product.stock_value), 0.0))).scalar() or 0.0
            )
            packs = op_w.get("pack_costs") or {}
            row["revenue"] = round(float(op_w.get("revenue") or 0.0), 2)
            row["cogs"] = round(float(op_w.get("cogs") or 0.0), 2)
            row["brush_cost"] = round(float(op_w.get("brush_cost") or 0.0), 2)
            row["operating_gross_profit"] = round(float(op_w.get("gross_profit") or 0.0), 2)
            row["gross_profit"] = row["operating_gross_profit"]
            row["gross_margin"] = round(row["operating_gross_profit"] / row["revenue"] * 100, 2) if abs(row["revenue"]) > 1e-9 else 0.0
            row["est_labor"] = round(float(packs.get("人工打包费") or 0.0), 2)
            row["est_ob_express"] = round(float(packs.get("快递运费") or 0.0), 2)
            row["est_wi_freight"] = round(float(op_w.get("warehouse_in_freight") or 0.0), 2)
            row["est_express"] = round(row["est_ob_express"] + row["est_wi_freight"], 2)
            row["inventory_value"] = round(inv_val, 2)
            total_inv = round(total_inv + row["inventory_value"], 2)
            loaded_whs += 1
        except Exception as exc:
            failed_whs.append({"key": wk, "name": wname, "error": str(exc)})
            row["error"] = str(exc)
            row["quality_status"] = "failed"
        finally:
            if sess is not None:
                sess.close()
        rows_map[wk] = row

    if is_all:
        rows_map[HQ_KEY] = _blank(HQ_KEY, "公司总部")

    has_active_bills = (
        int(
            cdb.execute(
                select(func.count())
                .select_from(ExpressBillBatch)
                .where(ExpressBillBatch.settle_month == ym, ExpressBillBatch.status == "active")
            ).scalar()
            or 0
        )
        > 0
    )

    lq = select(LedgerEntry).where(func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid")
    if not is_all:
        lq = lq.where(LedgerEntry.warehouse_key == wh_scope)
    exp_entries_by_wh: dict[str, list[LedgerEntry]] = {}
    for e in cdb.execute(lq).scalars():
        wk = e.warehouse_key or HQ_KEY
        if wk not in rows_map:
            if is_all:
                wk = HQ_KEY
            else:
                continue
        amt = float(e.amount or 0.0)
        in_date = d_from <= (e.date or "") <= d_to
        eff_ym = (e.settle_month or (e.date or "")[:7]).strip()
        if e.nature == "goods_purchase" and in_date:
            rows_map[wk]["goods_purchase"] = round(rows_map[wk]["goods_purchase"] + amt, 2)
        elif e.nature == "labor_settle" and eff_ym == ym:
            if is_packing_labor_entry(e):
                rows_map[wk]["labor_actual"] = round(rows_map[wk]["labor_actual"] + amt, 2)
                rows_map[wk]["has_labor"] = True
            else:
                rows_map[wk]["operating_expense"] = round(rows_map[wk]["operating_expense"] + amt, 2)
        elif e.nature == "period_expense" and in_date:
            rows_map[wk]["operating_expense"] = round(rows_map[wk]["operating_expense"] + amt, 2)
        elif e.nature == "amortize":
            share = amortized_amount_in_range(e, d_from, d_to)
            if share > 0:
                rows_map[wk]["operating_expense"] = round(rows_map[wk]["operating_expense"] + share, 2)
        elif e.nature == "defect_recovery" and in_date:
            rows_map[wk]["defect_recovery_raw"] = round(rows_map[wk]["defect_recovery_raw"] + amt, 2)
            if not is_purchase_refund_entry(e):
                rows_map[wk]["defect_recovery"] = round(rows_map[wk]["defect_recovery"] + amt, 2)
        elif e.nature == "express_settle" and eff_ym == ym:
            exp_entries_by_wh.setdefault(wk, []).append(e)

    for wk, elist in exp_entries_by_wh.items():
        kept, _ = split_express_ledger_against_batches(elist, has_active_bills)
        if kept and is_all:
            for x in kept:
                cat_rmk = f"{x.category or ''} {x.remark or ''}"
                if has_active_bills or (any(k in cat_rmk for k in ("顺丰", "顺风", "德邦", "中通", "圆通", "韵达", "申通", "极兔", "跨越", "邮政", "ems", "EMS")) and "京东" not in cat_rmk):
                    rows_map[wk]["_non_jd_ledger"] = round(rows_map[wk]["_non_jd_ledger"] + float(x.amount or 0.0), 2)
                else:
                    rows_map[wk]["_jd_ledger"] = round(rows_map[wk]["_jd_ledger"] + float(x.amount or 0.0), 2)

    if has_active_bills:
        eq = (
            select(
                ExpressBillItem.warehouse_key,
                func.coalesce(ExpressBillBatch.bill_type, "delivery"),
                func.coalesce(func.sum(ExpressBillItem.actual_fee), 0.0),
            )
            .select_from(ExpressBillItem)
            .join(ExpressBillBatch, ExpressBillBatch.id == ExpressBillItem.batch_id)
            .where(ExpressBillBatch.settle_month == ym, ExpressBillBatch.status == "active")
            .group_by(ExpressBillItem.warehouse_key, ExpressBillBatch.bill_type)
        )
        if not is_all:
            eq = eq.where(ExpressBillItem.warehouse_key == wh_scope)
        for wk, btype, fee in cdb.execute(eq).all():
            target_k = wk if wk in rows_map else (HQ_KEY if is_all else "")
            if target_k and abs(float(fee or 0.0)) > 1e-9:
                bt = str(btype or "delivery").strip().lower()
                if bt not in ("delivery", "transfer", "storage", "generic"):
                    bt = "generic"
                rows_map[target_k]["_bill_by_type"][bt] = round(rows_map[target_k]["_bill_by_type"][bt] + float(fee or 0.0), 2)
                rows_map[target_k]["_bill_has_type"][bt] = True

    ad_q = (
        select(AdDailySpend.warehouse_key, func.coalesce(func.sum(AdDailySpend.spend), 0.0))
        .where(AdDailySpend.date >= d_from, AdDailySpend.date <= d_to)
        .group_by(AdDailySpend.warehouse_key)
    )
    if not is_all:
        ad_q = ad_q.where(AdDailySpend.warehouse_key == wh_scope)
    for wk, sp in cdb.execute(ad_q).all():
        target_k = wk if wk in rows_map else (HQ_KEY if is_all else "")
        if target_k:
            rows_map[target_k]["ad_spend"] = round(rows_map[target_k]["ad_spend"] + float(sp or 0.0), 2)

    cl_q = select(StockLossClosure.warehouse_key, func.coalesce(func.sum(StockLossClosure.net_loss), 0.0)).where(
        StockLossClosure.month == ym, StockLossClosure.status == "closed"
    )
    if not is_all:
        cl_q = cl_q.where(StockLossClosure.warehouse_key == wh_scope)
    for wk, lv in cdb.execute(cl_q.group_by(StockLossClosure.warehouse_key)).all():
        target_k = wk if wk in rows_map else (HQ_KEY if is_all else "")
        if target_k:
            rows_map[target_k]["stock_loss_closed"] = round(
                rows_map[target_k]["stock_loss_closed"] + float(lv or 0.0), 2
            )

    contributions: list[dict[str, Any]] = []
    for wk, row in rows_map.items():
        b_amt = row.pop("_bill_by_type", {})
        b_has = row.pop("_bill_has_type", {})
        jd_led = row.pop("_jd_ledger", 0.0)
        non_jd_led = row.pop("_non_jd_ledger", 0.0)
        # 分仓行使用统一经营核算净利（分科目回冲物流，绝不用 TC 仓储冲出库预估）
        if row.get("quality_status") != "failed":
            exp_rec = compute_express_reconciliation_delta(
                est_outbound_express=row["est_ob_express"],
                est_warehouse_in_freight=row["est_wi_freight"],
                delivery_actual=b_amt.get("delivery", 0.0),
                has_delivery_bill=b_has.get("delivery", False),
                transfer_actual=b_amt.get("transfer", 0.0),
                has_transfer_bill=b_has.get("transfer", False),
                storage_actual=b_amt.get("storage", 0.0),
                has_storage_bill=b_has.get("storage", False),
                generic_bill_actual=b_amt.get("generic", 0.0),
                has_generic_bill=b_has.get("generic", False),
                jd_ledger_actual=jd_led,
                non_jd_ledger_actual=non_jd_led,
            )
            row["logistics_actual"] = exp_rec["logistics_actual"]
            row["has_express"] = exp_rec["has_express_settlement"]
            op_p = compute_operating_net_profit(
                revenue=row["revenue"],
                cogs=row["cogs"],
                brush_cost=row["brush_cost"],
                ad_spend=row["ad_spend"],
                operating_expense=row["operating_expense"],
                valid_defect_recovery=row["defect_recovery"],
                estimated_labor=row["est_labor"],
                actual_labor=row["labor_actual"] if row["has_labor"] else None,
                has_labor_settlement=row["has_labor"],
                estimated_express=row["est_express"],
                actual_express=row["logistics_actual"] if row["has_express"] else None,
                has_express_settlement=row["has_express"],
                express_diff_override=exp_rec["express_diff"],
                express_fully_covered=exp_rec["express_fully_covered"],
                stock_loss_closed=row["stock_loss_closed"],
            )
            row["recon_diff"] = op_p["recon_diff"]
            row["operating_net_profit"] = op_p["operating_net_profit"]
            row["net_margin"] = op_p["operating_margin"]
            row["margin"] = op_p["operating_margin"]
            row["quality_status"] = op_p["profit_quality"]
            # 辅助保留管理实付结余
            row["management_profit"] = round(
                row["revenue"]
                + row["defect_recovery_raw"]
                - row["goods_purchase"]
                - row["logistics_actual"]
                - row["labor_actual"]
                - row["brush_cost"]
                - row["ad_spend"]
                - row["operating_expense"],
                2,
            )
            cw = cov_map.get(wk)
            if cw:
                row["purchase_coverage_rate"] = cw.get("coverage_rate")
        contributions.append(row)

    # 全公司勾稽：若账单头与明细之和或分仓估实调差汇总与公司级存在差额，显式增加「未归属调差」行
    if is_all and company_cur is not None:
        comp_net = float(company_cur.get("operating_net_profit") or 0.0)
        sum_net = round(sum(float(r.get("operating_net_profit") or 0.0) for r in contributions), 2)
        unalloc_diff = round(comp_net - sum_net, 2)
        if abs(unalloc_diff) >= 0.01:
            u_row = _blank("unallocated", "未归属物流 / 估实调差")
            u_row["recon_diff"] = -unalloc_diff
            u_row["operating_net_profit"] = unalloc_diff
            u_row["quality_status"] = "estimated"
            contributions.append(u_row)

    contributions.sort(
        key=lambda r: (
            2 if r["warehouse_key"] == "unallocated" else (1 if r["warehouse_key"] == HQ_KEY else 0),
            -r["revenue"],
            r["warehouse_key"],
        )
    )
    return contributions, total_inv, loaded_whs, failed_whs


def compute_executive_overview(
    month: str = "",
    wh: str = "all",
    *,
    central_db: Session | None = None,
) -> dict[str, Any]:
    """企业级经营总览：默认以经营核算净利为主口径，独立输出采货实付覆盖率与实付结余核对。"""
    ym = (month or "").strip() or _date.today().strftime("%Y-%m")
    if not parse_month(ym):
        raise ValueError(f"无效月份格式：{month!r}，应为 YYYY-MM")
    prev_ym = shift_month(ym, -1)
    d_from, d_to = month_bounds_exact(ym)
    today_iso = _date.today().isoformat()
    as_of_iso = today_iso if ym == today_iso[:7] else d_to
    is_all, wh_scope, target_whs = _target_warehouses(wh)

    own_cdb = central_db is None
    cdb = central_db or get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    try:
        trends_res = compute_finance_trends(end_month=ym, months=6, wh=wh_scope, central_db=cdb)
        series = trends_res["series"]
        cur_m = next((x for x in series if x["month"] == ym), {})
        prev_m = next((x for x in series if x["month"] == prev_ym), {})

        payables_aging = compute_aging_analysis(
            as_of=as_of_iso, wh=wh_scope, direction="payable", include_dropship=True, central_db=cdb
        )
        receivables_aging = compute_aging_analysis(
            as_of=as_of_iso, wh=wh_scope, direction="receivable", include_dropship=False, central_db=cdb
        )
        cov = compute_purchase_coverage(
            [w["key"] for w in target_whs], d_from, d_to, cdb,
            goods_cogs=float(cur_m.get("goods_cogs") or 0.0),
            get_sessionmaker_fn=get_sessionmaker,
        )
        contributions, inventory_value, loaded_whs, failed_whs = _compute_warehouse_contributions(
            ym, wh_scope, is_all, target_whs, cdb,
            company_cur=cur_m,
            coverage_by_wh=cov.get("by_warehouse"),
        )
        health_res = compute_finance_health(ym, wh=wh_scope, central_db=cdb)
    finally:
        if own_cdb:
            cdb.close()

    kpis = {
        "revenue": _kpi_mom(cur_m.get("revenue", 0.0), prev_m.get("revenue", 0.0)),
        "operating_gross_profit": {
            **_kpi_mom(cur_m.get("operating_gross_profit", 0.0), prev_m.get("operating_gross_profit", 0.0)),
            "margin": cur_m.get("gross_margin", 0.0),
        },
        "operating_net_profit": {
            **_kpi_mom(cur_m.get("operating_net_profit", 0.0), prev_m.get("operating_net_profit", 0.0)),
            "margin": cur_m.get("operating_margin", 0.0),
            "quality": cur_m.get("profit_quality", "estimated"),
        },
        "total_cogs": _kpi_mom(
            round(float(cur_m.get("cogs", 0.0)) + float(cur_m.get("brush_cost", 0.0)), 2),
            round(float(prev_m.get("cogs", 0.0)) + float(prev_m.get("brush_cost", 0.0)), 2),
        ),
        "ad_spend": _kpi_mom(cur_m.get("ad_spend", 0.0), prev_m.get("ad_spend", 0.0)),
        "operating_expense": _kpi_mom(cur_m.get("operating_expense", 0.0), prev_m.get("operating_expense", 0.0)),
        "receivables_total": _kpi_mom(receivables_aging["summary"]["total"], None),
        "payables_total": {
            **_kpi_mom(payables_aging["summary"]["total"], None),
            "dropship_amount": round(float(payables_aging["summary"]["by_kind"].get("dropship", 0.0)), 2),
        },
        "inventory_value": _kpi_mom(inventory_value, None),
        # 兼容字段（供资金与实付核对条及旧断言使用）
        "management_profit": _kpi_mom(cur_m.get("management_profit", 0.0), prev_m.get("management_profit", 0.0)),
        "goods_purchase": _kpi_mom(cur_m.get("goods_purchase", 0.0), prev_m.get("goods_purchase", 0.0)),
    }

    pay_warn = ""
    if cov["payment_quality"] == "incomplete":
        pay_warn = "管理账采货实付登记不全，实付结余严重偏高，请勿当作真实净利润"
    elif cov["payment_quality"] == "warning":
        pay_warn = "管理账采货实付登记覆盖率不足 95%，建议核对漏同步入库/代发单"

    cash_check = {
        "goods_purchase": cov["ledger_goods_purchase"],
        "expected_paid_purchase": cov["expected_paid_purchase"],
        "synced_matched": cov["synced_matched"],
        "manual_unlinked": cov["manual_unlinked"],
        "purchase_coverage_rate": cov["purchase_coverage_rate"],
        "purchase_to_cogs_ratio": cov["purchase_to_cogs_ratio"],
        "management_profit": round(float(cur_m.get("management_profit") or 0.0), 2),
        "management_margin": round(float(cur_m.get("management_margin") or 0.0), 2),
        "payment_quality": cov["payment_quality"],
        "warning": pay_warn,
    }

    health_block = {
        "score": health_res["score"],
        "status": health_res["status"],
        "profit_quality": health_res.get("profit_quality", "estimated"),
        "payment_quality": health_res.get("payment_quality", cov["payment_quality"]),
        "can_show_cash_surplus": health_res.get("can_show_cash_surplus", cov["payment_quality"] != "incomplete"),
        "blocking_codes": health_res.get("blocking_codes", []),
        "summary": health_res["summary"],
        "top_items": health_res["items"][:8],
        "total_items": len(health_res["items"]),
    }

    # 合并所有子查询的失败分仓，保证完整性诚实透传
    seen_fail = {str(x.get("key") or ""): x for x in failed_whs}
    for src in (trends_res.get("meta") or {}, payables_aging.get("meta") or {}, health_res.get("meta") or {}):
        for fw in ((src.get("completeness") or {}).get("failed_warehouses") or []):
            k = str(fw.get("key") or "")
            if k and k not in seen_fail:
                seen_fail[k] = fw
    all_failed = list(seen_fail.values())

    meta = build_report_meta(
        basis="executive_overview",
        date_basis="business_date",
        warehouse_scope=wh_scope,
        includes_hq=is_all,
        data_version=get_finance_version(wh_scope),
        expected_warehouses=len(target_whs),
        loaded_warehouses=loaded_whs,
        failed_warehouses=all_failed,
        extra={"month": ym, "previous_month": prev_ym, "as_of": as_of_iso},
    )

    return {
        "ok": True,
        "month": ym,
        "previous_month": prev_ym,
        "range": {"date_from": d_from, "date_to": d_to},
        "as_of": as_of_iso,
        "warehouse": {"key": wh_scope, "name": _wh_label(wh_scope)},
        "kpis": kpis,
        "cash_check": cash_check,
        "warehouse_contributions": contributions,
        "health": health_block,
        "trend": series,
        "meta": meta,
    }
