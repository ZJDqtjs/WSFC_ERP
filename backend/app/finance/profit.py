"""统一经营核算利润引擎 & 采购实付登记覆盖率评估。

核心原则：
1. 经营核算净利（operating_net_profit）以「经营毛利（已扣 FIFO/BOM 结转商品、包材、估单快递、估单人工、刷单）」
   为起点，绝不再次扣除 goods_purchase（彻底杜绝 80%~100% 假净利与双重扣减）。
2. 人工 / 物流估实差额仅在「存在有效实发/账单结算」时扣减，无结算时按 0 保留原估算口径。
3. 采购退货退款（sync_key='inbound_return:*' 或 category='采购退货退款'）不计入经营收益（避免与成本冲减重复）。
4. 独立输出「采购实付登记覆盖率」与「采货耗用比」，用明确的 quality 状态标识数据可信度，
   而不是把缺失的采货实付误当成 100% 净利润。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..database import get_sessionmaker
from ..models import DropshipBill, Inbound, LedgerEntry

PURCHASE_REFUND_CATEGORIES = frozenset({"采购退货退款", "采购退货"})
_NON_PACKING_LABOR_KEYWORDS = ("总部", "运营", "管理", "行政", "财务", "入仓工资", "入仓加工")


def is_purchase_refund_entry(e: Any) -> bool:
    """判断管理账条目是否为采购退货退款（避免重复计入经营收益）。"""
    sk = str(getattr(e, "sync_key", "") or "").strip()
    if sk.startswith("inbound_return:"):
        return True
    cat = str(getattr(e, "category", "") or "").strip()
    return cat in PURCHASE_REFUND_CATEGORIES


def is_packing_labor_entry(e: Any) -> bool:
    """判断人工条目是否属于「分仓直发打包人工」（仅此类可与出库预估打包人工做估实回冲）。

    总部/运营工资、入仓工资等非直发打包人工归入当期期间费用，严禁冲抵未结算分仓的预估打包人工。
    """
    wk = str(getattr(e, "warehouse_key", "") or "").strip() if not isinstance(e, dict) else str(e.get("warehouse_key") or "").strip()
    if not wk or wk == "hq":
        return False
    cat = str(getattr(e, "category", "") or "") if not isinstance(e, dict) else str(e.get("category") or "")
    rmk = str(getattr(e, "remark", "") or "") if not isinstance(e, dict) else str(e.get("remark") or "")
    txt = f"{cat} {rmk}"
    if any(k in txt for k in _NON_PACKING_LABOR_KEYWORDS):
        return False
    return True


def compute_express_reconciliation_delta(
    *,
    est_outbound_express: float = 0.0,
    est_warehouse_in_freight: float = 0.0,
    delivery_actual: float = 0.0,
    has_delivery_bill: bool = False,
    transfer_actual: float = 0.0,
    has_transfer_bill: bool = False,
    storage_actual: float = 0.0,
    has_storage_bill: bool = False,
    generic_bill_actual: float = 0.0,
    has_generic_bill: bool = False,
    jd_ledger_actual: float = 0.0,
    non_jd_ledger_actual: float = 0.0,
) -> dict[str, Any]:
    """按物流费用科目分别核算估实调差（彻底杜绝仅导入 TC 仓储账单却冲掉 20 万直发快递预估）。

    公式：调差 = 实际结算金额 - 该笔结算真正覆盖的预估成本。
    - delivery（收派服务费）仅核销出库预估快递；
    - transfer（入仓运输转运）仅核销入仓预估运费；
    - storage（TC 仓储服务费）系统无预估，实付全额作为新增费用扣减；
    - non_jd（顺丰/德邦等非京东承运商台账）独立累加，不与京东账单互相冲销。
    """
    est_ob = round(float(est_outbound_express or 0.0), 2)
    est_wi = round(float(est_warehouse_in_freight or 0.0), 2)
    del_act = round(float(delivery_actual or 0.0), 2)
    tr_act = round(float(transfer_actual or 0.0), 2)
    st_act = round(float(storage_actual or 0.0), 2)
    gen_act = round(float(generic_bill_actual or 0.0), 2)
    jd_led = round(float(jd_ledger_actual or 0.0), 2)
    non_jd = round(float(non_jd_ledger_actual or 0.0), 2)

    delivery_diff = round(del_act - est_ob, 2) if has_delivery_bill else 0.0
    transfer_diff = round(tr_act - est_wi, 2) if has_transfer_bill else 0.0
    storage_diff = st_act if has_storage_bill else 0.0

    # 通用物流账单或京东台账兜底：仅在对应收派/转运均未导入精细账单时核销未被覆盖的预估
    generic_diff = 0.0
    uncovered_est = (0.0 if has_delivery_bill else est_ob) + (0.0 if has_transfer_bill else est_wi)
    if has_generic_bill:
        generic_diff = round(gen_act - uncovered_est, 2)
    elif jd_led > 0 and not has_delivery_bill and not has_transfer_bill:
        generic_diff = round(jd_led - uncovered_est, 2)

    # 非京东承运商（如顺丰/中通）：若没有任何收派/通用核销，则与剩余预估比较？不，顺丰等通常是独立零星/专线实付，
    # 若无京东账单且无其他核销，全公司视角下与非覆盖预估比较会误杀京东预估，因此独立按实付增量计入（或无其他估算时直接调差）。
    non_jd_diff = non_jd if (has_delivery_bill or has_generic_bill or est_ob <= 0.01) else round(non_jd - uncovered_est, 2) if (non_jd > 0 and jd_led <= 0 and not has_storage_bill and not has_transfer_bill) else non_jd

    total_actual = round(
        (del_act if has_delivery_bill else 0.0)
        + (tr_act if has_transfer_bill else 0.0)
        + (st_act if has_storage_bill else 0.0)
        + (gen_act if has_generic_bill else 0.0)
        + (jd_led if (jd_led > 0 and not has_delivery_bill and not has_transfer_bill and not has_generic_bill) else 0.0)
        + non_jd,
        2,
    )
    total_diff = round(delivery_diff + transfer_diff + storage_diff + generic_diff + non_jd_diff, 2)
    has_any = bool(
        has_delivery_bill or has_transfer_bill or has_storage_bill or has_generic_bill or jd_led > 0 or non_jd > 0
    )
    fully_covered = bool(
        (has_delivery_bill or has_generic_bill or est_ob <= 0.01)
        and (has_transfer_bill or has_generic_bill or est_wi <= 0.01)
    )
    return {
        "express_diff": total_diff,
        "logistics_actual": total_actual,
        "has_express_settlement": has_any,
        "express_fully_covered": fully_covered,
        "breakdown": {
            "delivery_actual": del_act if has_delivery_bill else 0.0,
            "delivery_estimated": est_ob,
            "delivery_diff": delivery_diff,
            "transfer_actual": tr_act if has_transfer_bill else 0.0,
            "transfer_estimated": est_wi,
            "transfer_diff": transfer_diff,
            "storage_actual": st_act if has_storage_bill else 0.0,
            "generic_actual": gen_act if has_generic_bill else 0.0,
            "non_jd_actual": non_jd,
        },
    }


def _express_carrier_kind(category: str, remark: str) -> str:
    txt = f"{category or ''} {remark or ''}"
    if any(k in txt for k in ("顺丰", "顺风", "德邦", "中通", "圆通", "韵达", "申通", "极兔", "跨越", "邮政", "ems", "EMS")):
        if "京东" not in txt:
            return "non_jd"
    if "京东" in txt or "JD" in txt.upper():
        return "jd"
    return "generic"


def split_express_ledger_against_batches(
    entries: list[Any],
    has_jd_bill: bool,
) -> tuple[list[Any], list[Any]]:
    """按承运商粒度拆分物流台账：有京东账单时仅跳过京东/通用月结，保留顺丰等非京东承运商。"""
    if not has_jd_bill:
        return list(entries), []
    kept: list[Any] = []
    skipped: list[Any] = []
    for e in entries:
        cat = str(getattr(e, "category", "") or "") if not isinstance(e, dict) else str(e.get("category") or "")
        rmk = str(getattr(e, "remark", "") or "") if not isinstance(e, dict) else str(e.get("remark") or "")
        if _express_carrier_kind(cat, rmk) == "non_jd":
            kept.append(e)
        else:
            skipped.append(e)
    return kept, skipped


def compute_operating_net_profit(
    *,
    revenue: float,
    cogs: float,
    brush_cost: float = 0.0,
    ad_spend: float = 0.0,
    operating_expense: float = 0.0,
    valid_defect_recovery: float = 0.0,
    estimated_labor: float = 0.0,
    actual_labor: float | None = None,
    has_labor_settlement: bool = False,
    labor_diff_override: float | None = None,
    estimated_express: float = 0.0,
    actual_express: float | None = None,
    has_express_settlement: bool = False,
    express_diff_override: float | None = None,
    express_fully_covered: bool | None = None,
    stock_loss_closed: float = 0.0,
) -> dict[str, Any]:
    """计算唯一标准「经营核算净利」（防重复扣减、显式输出质量等级）。"""
    rev = round(float(revenue or 0.0), 2)
    cogs_v = round(float(cogs or 0.0), 2)
    brush_v = round(float(brush_cost or 0.0), 2)
    ad_v = round(float(ad_spend or 0.0), 2)
    opex_v = round(float(operating_expense or 0.0), 2)
    defect_v = round(float(valid_defect_recovery or 0.0), 2)
    loss_v = round(float(stock_loss_closed or 0.0), 2)

    gross_profit = round(rev - cogs_v - brush_v, 2)
    gross_margin = round(gross_profit / rev * 100, 2) if abs(rev) > 1e-9 else 0.0

    # 仅在存在有效结算时才扣减估实差额；支持传入分仓/分科目精确调差 override
    if labor_diff_override is not None:
        labor_diff = round(float(labor_diff_override), 2)
    else:
        labor_diff = (
            round(float(actual_labor or 0.0) - float(estimated_labor or 0.0), 2)
            if has_labor_settlement and actual_labor is not None
            else 0.0
        )
    if express_diff_override is not None:
        express_diff = round(float(express_diff_override), 2)
    else:
        express_diff = (
            round(float(actual_express or 0.0) - float(estimated_express or 0.0), 2)
            if has_express_settlement and actual_express is not None
            else 0.0
        )
    recon_diff = round(labor_diff + express_diff, 2)

    net_profit = round(
        gross_profit - ad_v - opex_v + defect_v - labor_diff - express_diff - loss_v,
        2,
    )
    net_margin = round(net_profit / rev * 100, 2) if abs(rev) > 1e-9 else 0.0

    # 质量状态：当存在有效营收且广告/结算任一缺失（或物流仅部分科目覆盖）时标记 estimated（暂估）
    exp_ok = has_express_settlement if express_fully_covered is None else (has_express_settlement and express_fully_covered)
    if abs(rev) <= 1e-9:
        quality = "na"
    elif has_labor_settlement and exp_ok and ad_v > 0:
        quality = "confirmed"
    else:
        quality = "estimated"

    return {
        "revenue": rev,
        "cogs": cogs_v,
        "brush_cost": brush_v,
        "operating_gross_profit": gross_profit,
        "gross_margin": gross_margin,
        "ad_spend": ad_v,
        "operating_expense": opex_v,
        "valid_defect_recovery": defect_v,
        "labor_diff": labor_diff,
        "express_diff": express_diff,
        "recon_diff": recon_diff,
        "stock_loss_closed": loss_v,
        "operating_net_profit": net_profit,
        "operating_margin": net_margin,
        "profit_quality": quality,
    }


def _expected_paid_purchase_for_wh(db: Session, date_from: str, date_to: str) -> tuple[float, float, float]:
    """查询单仓区间内应同步至管理账的实付采购与代发总额。

    返回 (inbound_paid, dropship_paid, total_expected)。
    按付款日期 COALESCE(NULLIF(paid_at, ''), date) 统计已付/部分付款金额，
    与 `ledger_sync.sync_inbound_to_ledger` / `sync_dropship_bills_to_ledger` 对齐。
    """
    in_day = func.coalesce(func.nullif(Inbound.paid_at, ""), Inbound.date)
    in_status = func.coalesce(Inbound.pay_status, "paid")
    in_amt = case(
        (in_status == "partial", func.coalesce(Inbound.paid_amount, 0.0)),
        (
            in_status == "paid",
            func.coalesce(Inbound.total_amount, 0.0)
            + func.coalesce(Inbound.adjust_amount, 0.0)
            + func.coalesce(Inbound.freight, 0.0)
            + func.coalesce(Inbound.handling, 0.0)
            + func.coalesce(Inbound.fee, 0.0),
        ),
        else_=0.0,
    )
    inbound_paid = float(
        db.execute(
            select(func.coalesce(func.sum(in_amt), 0.0)).where(
                in_status.in_(("paid", "partial")),
                func.coalesce(Inbound.is_return, 0) == 0,
                in_day >= date_from,
                in_day <= date_to,
            )
        ).scalar()
        or 0.0
    )

    ds_day = func.coalesce(func.nullif(DropshipBill.paid_at, ""), DropshipBill.date)
    dropship_paid = float(
        db.execute(
            select(func.coalesce(func.sum(DropshipBill.amount), 0.0)).where(
                func.coalesce(DropshipBill.pay_status, "unpaid") == "paid",
                ds_day >= date_from,
                ds_day <= date_to,
            )
        ).scalar()
        or 0.0
    )
    inbound_paid = round(max(inbound_paid, 0.0), 2)
    dropship_paid = round(max(dropship_paid, 0.0), 2)
    return inbound_paid, dropship_paid, round(inbound_paid + dropship_paid, 2)


def _payment_quality_of(
    expected_paid: float,
    ledger_paid: float,
    coverage_rate: float | None,
) -> str:
    if expected_paid <= 0.01 and ledger_paid <= 0.01:
        return "na"
    if expected_paid > 0.01 and ledger_paid <= 0.01:
        return "incomplete"
    if coverage_rate is None:
        return "estimated"
    if coverage_rate >= 95.0:
        return "confirmed"
    if coverage_rate >= 80.0:
        return "warning"
    return "incomplete"


def compute_purchase_coverage(
    wh_keys: list[str],
    date_from: str,
    date_to: str,
    central_db: Session,
    *,
    goods_cogs: float = 0.0,
    include_hq: bool | None = None,
    get_sessionmaker_fn: Any = None,
) -> dict[str, Any]:
    """计算指定分仓集合与期间的采购实付登记覆盖率（单仓不混入总部，失败分仓显式回报）。"""
    maker_fn = get_sessionmaker_fn or get_sessionmaker
    expected_inbound = 0.0
    expected_dropship = 0.0
    expected_total = 0.0
    by_wh_expected: dict[str, dict[str, float]] = {}
    failed_warehouses: list[dict[str, str]] = []

    for wk in wh_keys:
        if not wk or wk == "hq":
            continue
        sess = None
        try:
            sess = maker_fn(wk)()
            ib_p, ds_p, tot_p = _expected_paid_purchase_for_wh(sess, date_from, date_to)
            expected_inbound = round(expected_inbound + ib_p, 2)
            expected_dropship = round(expected_dropship + ds_p, 2)
            expected_total = round(expected_total + tot_p, 2)
            by_wh_expected[wk] = {"inbound_paid": ib_p, "dropship_paid": ds_p, "expected_paid": tot_p}
        except Exception as exc:
            failed_warehouses.append({"key": wk, "error": str(exc)[:200]})
            continue
        finally:
            if sess is not None:
                sess.close()

    lq = select(
        LedgerEntry.warehouse_key,
        LedgerEntry.sync_key,
        LedgerEntry.amount,
    ).where(
        LedgerEntry.nature == "goods_purchase",
        func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid",
        LedgerEntry.date >= date_from,
        LedgerEntry.date <= date_to,
    )
    wh_set = {wk for wk in wh_keys if wk}
    use_hq = (len(wh_set) > 1 or "hq" in wh_set) if include_hq is None else bool(include_hq)
    if wh_set:
        scope_set = (wh_set | {"hq"}) if use_hq else wh_set
        lq = lq.where(LedgerEntry.warehouse_key.in_(scope_set))

    synced_matched = 0.0
    manual_unlinked = 0.0
    by_wh_ledger: dict[str, dict[str, float]] = {}
    for wk, sk, amt_raw in central_db.execute(lq).all():
        amt = float(amt_raw or 0.0)
        key = str(wk or "hq")
        slot = by_wh_ledger.setdefault(key, {"synced": 0.0, "manual": 0.0, "total": 0.0})
        slot["total"] = round(slot["total"] + amt, 2)
        if str(sk or "").strip().startswith(("inbound:", "dropship:", "dropship_batch:", "dropship_item")):
            synced_matched = round(synced_matched + amt, 2)
            slot["synced"] = round(slot["synced"] + amt, 2)
        else:
            manual_unlinked = round(manual_unlinked + amt, 2)
            slot["manual"] = round(slot["manual"] + amt, 2)

    ledger_total = round(synced_matched + manual_unlinked, 2)
    # 登记覆盖率优先使用同步匹配金额；若企业采用纯管理账手工录采货（synced=0 且 manual>0），
    # 另给 total_coverage_rate 并保留 synced_coverage_rate 区分可信度。
    synced_rate = (
        round(min(synced_matched / expected_total * 100.0, 999.9), 2)
        if expected_total > 0.01
        else None
    )
    total_rate = (
        round(min(ledger_total / expected_total * 100.0, 999.9), 2)
        if expected_total > 0.01
        else None
    )
    purchase_to_cogs = (
        round(ledger_total / goods_cogs * 100.0, 2)
        if goods_cogs > 0.01
        else None
    )
    quality = _payment_quality_of(expected_total, ledger_total, total_rate)
    if quality == "na" and goods_cogs > 0.01 and ledger_total <= 0.01:
        quality = "incomplete"

    by_warehouse: dict[str, dict[str, Any]] = {}
    for wk in sorted(set(by_wh_expected) | set(by_wh_ledger)):
        exp_w = by_wh_expected.get(wk, {}).get("expected_paid", 0.0)
        led_w = by_wh_ledger.get(wk, {}).get("total", 0.0)
        syn_w = by_wh_ledger.get(wk, {}).get("synced", 0.0)
        rate_w = round(min(led_w / exp_w * 100.0, 999.9), 2) if exp_w > 0.01 else None
        by_warehouse[wk] = {
            "expected_paid": exp_w,
            "ledger_total": led_w,
            "synced_matched": syn_w,
            "manual_unlinked": round(led_w - syn_w, 2),
            "coverage_rate": rate_w,
            "payment_quality": _payment_quality_of(exp_w, led_w, rate_w),
        }

    return {
        "expected_inbound_paid": expected_inbound,
        "expected_dropship_paid": expected_dropship,
        "expected_paid_purchase": expected_total,
        "ledger_goods_purchase": ledger_total,
        "synced_matched": synced_matched,
        "manual_unlinked": manual_unlinked,
        "synced_coverage_rate": synced_rate,
        "purchase_coverage_rate": total_rate,
        "purchase_to_cogs_ratio": purchase_to_cogs,
        "payment_quality": "incomplete" if failed_warehouses else quality,
        "failed_warehouses": failed_warehouses,
        "by_warehouse": by_warehouse,
    }
