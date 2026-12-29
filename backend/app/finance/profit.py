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


def is_purchase_refund_entry(e: Any) -> bool:
    """判断管理账条目是否为采购退货退款（避免重复计入经营收益）。"""
    sk = str(getattr(e, "sync_key", "") or "").strip()
    if sk.startswith("inbound_return:"):
        return True
    cat = str(getattr(e, "category", "") or "").strip()
    return cat in PURCHASE_REFUND_CATEGORIES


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
    estimated_express: float = 0.0,
    actual_express: float | None = None,
    has_express_settlement: bool = False,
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

    # 仅在存在有效结算时才扣减估实差额；否则保留毛利里的原估算成本（diff=0）
    labor_diff = (
        round(float(actual_labor or 0.0) - float(estimated_labor or 0.0), 2)
        if has_labor_settlement and actual_labor is not None
        else 0.0
    )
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

    # 质量状态：当存在有效营收且广告/结算任一缺失时标记 estimated（暂估）
    if abs(rev) <= 1e-9:
        quality = "na"
    elif has_labor_settlement and has_express_settlement and ad_v > 0:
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
    get_sessionmaker_fn: Any = None,
) -> dict[str, Any]:
    """计算指定分仓集合与期间的采购实付登记覆盖率（区分自动同步匹配 vs 手工未关联）。"""
    maker_fn = get_sessionmaker_fn or get_sessionmaker
    expected_inbound = 0.0
    expected_dropship = 0.0
    expected_total = 0.0
    by_wh_expected: dict[str, dict[str, float]] = {}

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
        except Exception:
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
    if wh_set:
        # 保留公司总部/指定仓范围内记录；调用方传全仓时含 hq
        lq = lq.where(LedgerEntry.warehouse_key.in_(wh_set | {"hq"}))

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
        "payment_quality": quality,
        "by_warehouse": by_warehouse,
    }
