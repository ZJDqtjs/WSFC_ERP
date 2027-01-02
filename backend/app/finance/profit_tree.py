"""统一经营核算树状利润引擎（/api/report/v2/profit-tree）。

核心设计（Antigravity × gpt-6.3-astra high 联合定稿）：
1. 四种清晰业务视角（消灭入仓送货被硬焊死的问题）：
   - direct             : 直发经营（默认，彻底排除入仓送货；刷单与货款回收单列「特殊经营」不污染正常直发毛利）
   - company            : 公司合并（直发经营 + 京东入仓[过渡期接入外部成交估算或标明缺口] + 总部公共费用）
   - jd_deal            : 京东入仓独立视角（看入仓实际成交/备货成本与入仓运输/TC仓储费用）
   - delivery_reference : 送货备查（兼容原「含入仓送货」备货台账口径）
2. 固定阶梯树状利润桥（消灭 32 种自由开关组合）：
   经营收入 → 商品本体成本 → 履约成本（包材[可展开纸箱/泡沫箱/冰袋…] + 快递 + 人工）→ 特殊经营
   ＝ 履约后毛利（不含广告）
   → 广告实际消耗 ＝ 广告后贡献利润
   → 公司期间与待摊费用 → 快递/人工按科目精准调差 → 有效库存损益与残次变现
   ＝ 经营核算净利（附明确可信度标签 confirmed / estimated / incomplete 与缺口清单）
3. 底部独立输出「资金健康校验条」（实付采货 vs 结转货品、应付/应收挂账、隔离资产），绝不并列第二套净利润。
"""
from __future__ import annotations

from datetime import date as _date
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from ..brush import BRUSH_WAREHOUSES, brush_adjust_sql
from ..database import (
    DEFAULT_WAREHOUSE_KEY,
    current_warehouse_name,
    get_sessionmaker,
    get_warehouses,
    key_exists,
)
from ..models import (
    AdDailySpend,
    DropshipBill,
    ExpressBillBatch,
    ExpressBillItem,
    Inbound,
    LedgerEntry,
    Outbound,
    OutboundLine,
    Product,
    StockLossClosure,
    WarehouseIn,
)
from ..routers.ad_local import local_ad_spend_for_range
from ..routers.ledger import HQ_KEY, amortized_amount_in_range, month_list
from .calendar import clamp_iso_date, month_bounds_exact
from .contracts import build_report_meta
from .operating import pack_cost_category_of
from .profit import (
    compute_express_reconciliation_delta,
    compute_operating_net_profit,
    compute_purchase_coverage,
    is_packing_labor_entry,
    is_purchase_refund_entry,
    split_express_ledger_against_batches,
)

VALID_VIEWS = ("direct", "company", "jd_deal", "delivery_reference")


def _parse_dates(date_from: str, date_to: str) -> tuple[str, str, list[str], bool]:
    today = _date.today()
    if not (date_from or "").strip() and not (date_to or "").strip():
        ym = today.strftime("%Y-%m")
        df, dt = month_bounds_exact(ym)
    else:
        df = clamp_iso_date((date_from or "").strip()) if (date_from or "").strip() else f"{today.strftime('%Y-%m')}-01"
        dt = clamp_iso_date((date_to or "").strip()) if (date_to or "").strip() else today.isoformat()
        if df > dt:
            df, dt = dt, df
    months = month_list(df[:7], dt[:7]) or [df[:7]]
    # 判断是否完整自然月区间（月初到月末）
    is_full_months = False
    if months:
        first_start = month_bounds_exact(months[0])[0]
        last_end = month_bounds_exact(months[-1])[1]
        is_full_months = (df == first_start and dt == last_end)
    return df, dt, months, is_full_months


def _query_wh_channels(db: Session, date_from: str, date_to: str) -> dict[str, Any]:
    """单仓按业务通道精准聚合（纯 SQL，零 ORM 实例化）。"""
    paid_ob = func.coalesce(Outbound.pay_status, "paid") != "unpaid"
    paid_wi = func.coalesce(WarehouseIn.pay_status, "paid") != "unpaid"
    ob_conds = [paid_ob]
    wi_conds = [paid_wi]
    if date_from:
        ob_conds.append(Outbound.date >= date_from)
        wi_conds.append(WarehouseIn.date >= date_from)
    if date_to:
        ob_conds.append(Outbound.date <= date_to)
        wi_conds.append(WarehouseIn.date <= date_to)

    brush_cond = or_(
        brush_adjust_sql(Outbound) != 0,
        *[func.coalesce(Outbound.remark, "").like(f"%{w}%") for w in BRUSH_WAREHOUSES],
    )
    recovery_cond = func.coalesce(Outbound.remark, "").like("货款回收%")
    channel_expr = case(
        (brush_cond, "brush"),
        (recovery_cond, "recovery"),
        (func.coalesce(OutboundLine.is_dropship, 0) == 1, "dropship"),
        else_="stock",
    )

    # 1) 出库销售行按通道聚合（收入、未扣点金额、商品本体成本、零成本行计数）
    gross_eff = case(
        (func.abs(func.coalesce(OutboundLine.gross_sales, 0.0)) > 1e-9, OutboundLine.gross_sales),
        else_=OutboundLine.amount,
    )
    channels: dict[str, dict[str, Any]] = {
        k: {"revenue": 0.0, "gross_sales": 0.0, "goods_cogs": 0.0, "line_count": 0, "zero_cost_lines": 0}
        for k in ("stock", "dropship", "brush", "recovery")
    }
    for ch, cnt, rev, gross, cogs, zcnt in db.execute(
        select(
            channel_expr,
            func.count(OutboundLine.id),
            func.coalesce(func.sum(OutboundLine.amount), 0.0),
            func.coalesce(func.sum(gross_eff), 0.0),
            func.coalesce(func.sum(OutboundLine.cogs), 0.0),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (OutboundLine.amount > 0.01)
                            & (func.coalesce(OutboundLine.cogs, 0.0) <= 0.0)
                            & (func.coalesce(Outbound.is_return, False) == False),  # noqa: E712
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(*ob_conds, OutboundLine.line_type == "sale")
        .group_by(channel_expr)
    ).all():
        slot = channels.get(str(ch))
        if slot is not None:
            slot["line_count"] = int(cnt or 0)
            slot["revenue"] = round(float(rev or 0.0), 2)
            slot["gross_sales"] = round(float(gross or 0.0), 2)
            slot["goods_cogs"] = round(float(cogs or 0.0), 2)
            slot["zero_cost_lines"] = int(zcnt or 0)

    # 1b) 正常直发销售按来源拆分未扣点收入/扣点额/净收入（严格复用 report.py 同款来源判定）
    normal_sale_conds = (*ob_conds, OutboundLine.line_type == "sale", ~brush_cond, ~recovery_cond)
    source_expr = case(
        (func.lower(func.coalesce(Product.warehouse_party, "")).like("%沛沛佳pop%"), "沛沛佳pop"),
        (func.coalesce(Outbound.import_group, "") == "", "手动出库"),
        (func.coalesce(Outbound.remark, "").like("%聚水潭%"), "聚水潭出库"),
        else_="导入出库",
    )
    sources: dict[str, dict[str, Any]] = {}
    for src, lcnt, ocnt, gross_s, net_s in db.execute(
        select(
            source_expr,
            func.count(OutboundLine.id),
            func.count(func.distinct(case((Outbound.is_return == True, None), else_=Outbound.id))),  # noqa: E712
            func.coalesce(func.sum(gross_eff), 0.0),
            func.coalesce(func.sum(OutboundLine.amount), 0.0),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(*normal_sale_conds)
        .group_by(source_expr)
    ).all():
        g_val = float(gross_s or 0.0)
        n_val = float(net_s or 0.0)
        sources[str(src)] = {
            "line_count": int(lcnt or 0),
            "order_count": int(ocnt or 0),
            "gross_sales": g_val,
            "net_sales": n_val,
            "deduction": g_val - n_val,
        }

    # 1c) 平台扣点按「店铺 → 品类」聚合（仅正常直发销售行）
    shop_expr = func.coalesce(func.nullif(func.trim(func.coalesce(Outbound.customer, "")), ""), "未填店铺")
    cat_expr = func.coalesce(func.nullif(func.trim(func.coalesce(Product.category, "")), ""), "未分类")
    deduction_rows: list[dict[str, Any]] = []
    for sh, ct, lcnt, gross_s, net_s in db.execute(
        select(
            shop_expr,
            cat_expr,
            func.count(OutboundLine.id),
            func.coalesce(func.sum(gross_eff), 0.0),
            func.coalesce(func.sum(OutboundLine.amount), 0.0),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(*normal_sale_conds)
        .group_by(shop_expr, cat_expr)
    ).all():
        g_val = float(gross_s or 0.0)
        n_val = float(net_s or 0.0)
        ded_val = g_val - n_val
        if abs(ded_val) > 0.004:
            deduction_rows.append({
                "shop": str(sh),
                "category": str(ct),
                "line_count": int(lcnt or 0),
                "gross_sales": g_val,
                "net_sales": n_val,
                "deduction": ded_val,
            })

    # 2) 出库单头级汇总：单数、退货单数、客户代收关联结算、抹零调整、刷单调整、固定费
    order_cnt, ret_cnt, settle_inc, adj_sum, brush_adj, ob_fee_sum, rec_order_cnt = db.execute(
        select(
            func.coalesce(func.sum(case((Outbound.is_return == True, 0), else_=1)), 0),  # noqa: E712
            func.coalesce(func.sum(case((Outbound.is_return == True, 1), else_=0)), 0),  # noqa: E712
            func.coalesce(func.sum(func.coalesce(Outbound.settle_income, 0.0)), 0.0),
            func.coalesce(func.sum(func.coalesce(Outbound.adjust_amount, 0.0)), 0.0),
            func.coalesce(func.sum(brush_adjust_sql(Outbound)), 0.0),
            func.coalesce(func.sum(func.coalesce(Outbound.total_fee, 0.0)), 0.0),
            func.coalesce(func.sum(case((recovery_cond, 1), else_=0)), 0),
        ).where(*ob_conds)
    ).one()

    # 3) 出库关联结算行（pack_costs）：拆分「正常直发」与「刷单/货款回收」
    ob_kind_expr = case((brush_cond, "brush"), (recovery_cond, "recovery"), else_="normal")
    pack_normal: dict[str, float] = {"包材耗材": 0.0, "快递运费": 0.0, "人工打包费": 0.0, "其他关联结算": 0.0}
    pack_special: dict[str, float] = {"brush": 0.0, "recovery": 0.0}
    for okind, pcat, pname, cogs_sum in db.execute(
        select(
            ob_kind_expr,
            Product.category,
            Product.name,
            func.coalesce(func.sum(OutboundLine.cogs), 0.0),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
        .where(*ob_conds, OutboundLine.line_type == "pack")
        .group_by(ob_kind_expr, Product.category, Product.name)
    ).all():
        v = float(cogs_sum or 0.0)
        if str(okind) in ("brush", "recovery"):
            pack_special[str(okind)] = round(pack_special[str(okind)] + v, 2)
        else:
            bucket = pack_cost_category_of(pcat, pname)
            pack_normal[bucket] = round(pack_normal.get(bucket, 0.0) + v, 2)

    # 4) 入仓送货汇总
    wi_n, wi_rev, wi_goods, wi_freight, wi_pack, wi_fixed = db.execute(
        select(
            func.count(WarehouseIn.id),
            func.coalesce(func.sum(WarehouseIn.amount), 0.0),
            func.coalesce(func.sum(WarehouseIn.cogs), 0.0),
            func.coalesce(func.sum(func.coalesce(WarehouseIn.freight_total, 0.0)), 0.0),
            func.coalesce(func.sum(func.coalesce(WarehouseIn.pack_cost, 0.0)), 0.0),
            func.coalesce(func.sum(func.coalesce(WarehouseIn.fixed_total, 0.0)), 0.0),
        ).where(*wi_conds)
    ).one()

    # 5) 当前未付应付 / 未收应收（供底部资金健康校验条，纯 SQL 轻量汇总）
    unpaid_inb = float(
        db.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (
                                func.coalesce(Inbound.pay_status, "paid") == "partial",
                                func.coalesce(Inbound.total_amount, 0.0)
                                + func.coalesce(Inbound.adjust_amount, 0.0)
                                + func.coalesce(Inbound.freight, 0.0)
                                + func.coalesce(Inbound.handling, 0.0)
                                + func.coalesce(Inbound.fee, 0.0)
                                - func.coalesce(Inbound.paid_amount, 0.0),
                            ),
                            else_=func.coalesce(Inbound.total_amount, 0.0)
                            + func.coalesce(Inbound.adjust_amount, 0.0)
                            + func.coalesce(Inbound.freight, 0.0)
                            + func.coalesce(Inbound.handling, 0.0)
                            + func.coalesce(Inbound.fee, 0.0),
                        )
                    ),
                    0.0,
                )
            ).where(
                func.coalesce(Inbound.pay_status, "paid").in_(("unpaid", "partial")),
                func.coalesce(Inbound.is_return, False).is_(False),
            )
        )
        or 0.0
    )
    unpaid_ds = float(
        db.scalar(
            select(func.coalesce(func.sum(DropshipBill.amount), 0.0)).where(
                func.coalesce(DropshipBill.pay_status, "unpaid").in_(("unpaid", "partial"))
            )
        )
        or 0.0
    )
    unpaid_ob = float(
        db.scalar(
            select(func.coalesce(func.sum(Outbound.total_amount + func.coalesce(Outbound.settle_income, 0.0)), 0.0)).where(
                func.coalesce(Outbound.pay_status, "paid") == "unpaid"
            )
        )
        or 0.0
    )

    return {
        "channels": channels,
        "sources": sources,
        "deduction_rows": deduction_rows,
        "order_count": int(order_cnt or 0),
        "return_count": int(ret_cnt or 0),
        "recovery_count": int(rec_order_cnt or 0),
        "settle_income": round(float(settle_inc or 0.0), 2),
        "adjust_amount": round(float(adj_sum or 0.0), 2),
        "brush_adjust": round(float(brush_adj or 0.0), 2),
        "ob_fixed_fee": round(float(ob_fee_sum or 0.0), 2),
        "pack_normal": pack_normal,
        "pack_special": pack_special,
        "warehouse_in": {
            "count": int(wi_n or 0),
            "revenue": round(float(wi_rev or 0.0), 2),
            "goods_cogs": round(float(wi_goods or 0.0), 2),
            "freight": round(float(wi_freight or 0.0), 2),
            "pack": round(float(wi_pack or 0.0), 2),
            "fixed": round(float(wi_fixed or 0.0), 2),
            "total_cogs": round(
                float(wi_goods or 0.0) + float(wi_freight or 0.0) + float(wi_pack or 0.0) + float(wi_fixed or 0.0), 2
            ),
        },
        "unpaid_payables": round(max(unpaid_inb, 0.0) + max(unpaid_ds, 0.0), 2),
        "unpaid_receivables": round(max(unpaid_ob, 0.0), 2),
    }


def _fetch_jdfenxi_channel_spend(kind: str, d_from: _date, d_to: _date) -> dict[str, Any] | None:
    """只读读取 jdfenxi 本地缓存中指定渠道（jzt / cps）区间消耗；异常静默降级绝不触发爬虫。"""
    try:
        from ..routers import adprofit as ap

        res = ap._spend_part(kind, d_from, d_to, refresh=False)
        if isinstance(res, dict) and res.get("ok"):
            return res
    except Exception:
        pass
    return None


def _merge_ad_info_with_jdfenxi_cache(
    ad_info: dict[str, Any],
    df: str,
    dt: str,
    wh_clean: str,
    total_days: int,
) -> tuple[dict[str, Any], int, int]:
    """当本地 ad_daily_spends 某渠道（jzt / cps）覆盖不足整段区间时，自动用 jdfenxi 只读缓存补齐。

    只替换覆盖天数严格更长的渠道，绝不重复累加，并完整保留本地 offline / other 手工推广费。
    """
    by_ch: dict[str, float] = {k: round(float(v or 0.0), 2) for k, v in (ad_info.get("by_channel") or {}).items()}
    ch_days_raw = ad_info.get("covered_days_by_channel") or {}
    ch_days: dict[str, int] = {
        "jzt": int(ch_days_raw.get("jzt") or 0),
        "cps": int(ch_days_raw.get("cps") or 0),
    }
    acct_map: dict[str, dict[str, Any]] = {}
    for a in (ad_info.get("by_account") or []):
        ak = str(a.get("account_key") or "unknown")
        acct_map[ak] = {
            "account_key": ak,
            "label": a.get("label") or ak,
            "warehouse_key": a.get("warehouse_key") or HQ_KEY,
            "warehouse_name": a.get("warehouse_name") or ("公司总部" if (a.get("warehouse_key") or HQ_KEY) == HQ_KEY else current_warehouse_name(str(a.get("warehouse_key")))),
            "jzt": float(a.get("jzt") or 0.0),
            "cps": float(a.get("cps") or 0.0),
            "offline": float(a.get("offline") or 0.0),
            "other": float(a.get("other") or 0.0),
            "total": float(a.get("total") or 0.0),
        }

    is_all = not wh_clean or wh_clean == "all"
    acct_wh: dict[str, str] | None = None
    d_from_obj = _date.fromisoformat(df)
    d_to_obj = _date.fromisoformat(dt)
    changed = False

    for ch in ("jzt", "cps"):
        local_days = ch_days[ch]
        if local_days >= total_days:
            continue
        part = _fetch_jdfenxi_channel_spend(ch, d_from_obj, d_to_obj)
        if not part:
            continue
        remote_accs = part.get("accounts") or []
        if not remote_accs:
            continue
        if not is_all and acct_wh is None:
            try:
                from ..routers import adprofit as ap

                acct_wh = ap.load_account_warehouses()
            except Exception:
                acct_wh = {}
        filtered = []
        for ra in remote_accs:
            ak = str(ra.get("key") or "").strip()
            if not ak:
                continue
            wk = acct_map[ak]["warehouse_key"] if ak in acct_map else ((acct_wh or {}).get(ak) or HQ_KEY)
            if is_all or wk == wh_clean:
                filtered.append((ak, wk, ra))
        if not filtered:
            continue
        up_days = max(int(ra.get("covered_days") or 0) for _, _, ra in filtered)
        if up_days <= local_days:
            continue
        # 先清零现有账号该渠道旧金额，避免补齐时重复累加
        for slot in acct_map.values():
            slot[ch] = 0.0
        up_total = 0.0
        for ak, wk, ra in filtered:
            amt = round(float(ra.get("total") or 0.0), 2)
            up_total += amt
            slot = acct_map.setdefault(ak, {
                "account_key": ak,
                "label": str(ra.get("label") or ak),
                "warehouse_key": wk,
                "warehouse_name": "公司总部" if wk == HQ_KEY else current_warehouse_name(wk),
                "jzt": 0.0,
                "cps": 0.0,
                "offline": 0.0,
                "other": 0.0,
                "total": 0.0,
            })
            if not slot.get("label") or slot["label"] == ak:
                slot["label"] = str(ra.get("label") or ak)
            slot[ch] = amt
        by_ch[ch] = round(up_total, 2)
        ch_days[ch] = up_days
        changed = True

    if changed:
        new_accounts: list[dict[str, Any]] = []
        for slot in acct_map.values():
            slot["jzt"] = round(float(slot["jzt"] or 0.0), 2)
            slot["cps"] = round(float(slot["cps"] or 0.0), 2)
            slot["offline"] = round(float(slot["offline"] or 0.0), 2)
            slot["other"] = round(float(slot["other"] or 0.0), 2)
            slot["total"] = round(slot["jzt"] + slot["cps"] + slot["offline"] + slot["other"], 2)
            if abs(slot["total"]) > 0.004:
                new_accounts.append(slot)
        new_accounts.sort(key=lambda x: -x["total"])
        new_total = round(sum(float(v or 0.0) for v in by_ch.values()), 2)
        ad_info = {
            **ad_info,
            "has_data": new_total > 0 or bool(new_accounts),
            "total": new_total,
            "by_channel": by_ch,
            "by_account": new_accounts,
            "covered_days_by_channel": ch_days,
        }

    return ad_info, ch_days["jzt"], ch_days["cps"]


def _fetch_warehouse_sku_ad_spend(df: str, dt: str, wh_clean: str) -> dict[str, Any] | None:
    """只读读取按 SKU 广告明细（jdfenxi 10 分钟缓存），汇总归属入仓品 SKU 的京准通/CPS 花费。"""
    try:
        from ..routers import adprofit as ap

        d_from = _date.fromisoformat(df)
        d_to = _date.fromisoformat(dt)
        ads, _warns = ap._sku_ads_map(d_from, d_to, refresh=False)
        if not ads:
            return None
        is_all = not wh_clean or wh_clean == "all"
        wh_keys = (
            [str(w.get("key") or "") for w in get_warehouses() if w.get("key")]
            if is_all
            else [wh_clean]
        )
        wh_skus: set[str] = set()
        direct_codes: set[str] = set()
        from ..models import WarehouseProduct

        for wk in wh_keys:
            try:
                with get_sessionmaker(wk)() as wdb:
                    for sku_val in wdb.execute(select(WarehouseProduct.sku)).scalars():
                        sv = str(sku_val or "").strip()
                        if sv:
                            wh_skus.add(sv)
                    for p_code, p_multi, p_codes in wdb.execute(
                        select(Product.code, Product.multi_code, Product.codes)
                    ).all():
                        mc = str(p_code or "").strip()
                        if mc:
                            direct_codes.add(mc)
                        if p_multi and isinstance(p_codes, list):
                            for it in p_codes:
                                ec = str((it or {}).get("code") or "").strip() if isinstance(it, dict) else ""
                                if ec:
                                    direct_codes.add(ec)
            except Exception:
                continue

        target_skus = wh_skus - direct_codes
        if not target_skus:
            return {"ok": True, "jzt": 0.0, "cps": 0.0, "total": 0.0, "sku_count": 0}
        wh_jzt = 0.0
        wh_cps = 0.0
        hit_cnt = 0
        for sku in target_skus:
            slot = ads.get(sku)
            if not slot:
                continue
            j_v = float(slot.get("jzt") or 0.0)
            c_v = float(slot.get("cps") or 0.0)
            if abs(j_v) > 1e-9 or abs(c_v) > 1e-9:
                wh_jzt += j_v
                wh_cps += c_v
                hit_cnt += 1
        j_r = round(wh_jzt, 2)
        c_r = round(wh_cps, 2)
        return {
            "ok": True,
            "jzt": j_r,
            "cps": c_r,
            "total": round(j_r + c_r, 2),
            "sku_count": hit_cnt,
        }
    except Exception:
        return None


def _safe_jd_deal_snapshot(date_from: str, date_to: str, wh: str) -> dict[str, Any]:
    """只读读取本地已缓存的京东实际成交摘要（绝不触发外部抓取阻塞首页）。"""
    try:
        from ..routers import adprofit as ap

        # 直接复用现有只读缓存读取逻辑（超时短且无缓存时优雅降级）
        raw = ap._load_deal_bridge_readonly(date_from, date_to, wh) if hasattr(ap, "_load_deal_bridge_readonly") else None
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {
        "available": False,
        "revenue": 0.0,
        "implied_cost": 0.0,
        "gross_profit": 0.0,
        "note": "京东实际成交需前往「广告利润」核对或同步月度成交表后接入（当前不拿送货金额冒充成交）",
    }


def compute_profit_tree(
    date_from: str = "",
    date_to: str = "",
    wh: str = "all",
    business_view: str = "direct",
    *,
    central_db: Session | None = None,
) -> dict[str, Any]:
    """构建统一树状经营利润表、首屏主要耗材速览卡与底部资金健康校验条。"""
    bv = (business_view or "direct").strip().lower()
    if bv not in VALID_VIEWS:
        bv = "direct"
    df, dt, months, is_full_months = _parse_dates(date_from, date_to)
    wh_clean = (wh or "all").strip() or "all"
    is_all = wh_clean == "all"
    if not is_all and not key_exists(wh_clean):
        raise ValueError(f"分仓不存在：{wh_clean}")

    target_whs = (
        [{"key": str(w.get("key") or ""), "name": str(w.get("name") or w.get("key") or "")} for w in get_warehouses() if w.get("key")]
        if is_all
        else [{"key": wh_clean, "name": current_warehouse_name(wh_clean)}]
    )

    # 1) 汇总各分仓业务通道
    agg_channels = {
        k: {"revenue": 0.0, "gross_sales": 0.0, "goods_cogs": 0.0, "line_count": 0, "zero_cost_lines": 0}
        for k in ("stock", "dropship", "brush", "recovery")
    }
    agg_sources: dict[str, dict[str, Any]] = {}
    agg_ded_map: dict[tuple[str, str], dict[str, Any]] = {}
    pack_normal = {"包材耗材": 0.0, "快递运费": 0.0, "人工打包费": 0.0, "其他关联结算": 0.0}
    pack_special = {"brush": 0.0, "recovery": 0.0}
    wi_agg = {"count": 0, "revenue": 0.0, "goods_cogs": 0.0, "freight": 0.0, "pack": 0.0, "fixed": 0.0, "total_cogs": 0.0}
    order_count = return_count = recovery_count = 0
    settle_income = adjust_amount = brush_adjust = ob_fixed_fee = 0.0
    unpaid_payables = unpaid_receivables = 0.0
    est_labor_by_wh: dict[str, float] = {}
    loaded_whs = 0
    failed_whs: list[dict[str, str]] = []

    for w in target_whs:
        wk, wname = w["key"], w["name"]
        sess = None
        try:
            sess = get_sessionmaker(wk)()
            part = _query_wh_channels(sess, df, dt)
            for k, slot in part["channels"].items():
                for f in ("revenue", "gross_sales", "goods_cogs"):
                    agg_channels[k][f] = round(agg_channels[k][f] + slot[f], 2)
                agg_channels[k]["line_count"] += slot["line_count"]
                agg_channels[k]["zero_cost_lines"] += slot["zero_cost_lines"]
            for sname, sslot in (part.get("sources") or {}).items():
                cur = agg_sources.setdefault(
                    sname, {"line_count": 0, "order_count": 0, "gross_sales": 0.0, "net_sales": 0.0, "deduction": 0.0}
                )
                cur["line_count"] += sslot["line_count"]
                cur["order_count"] += sslot["order_count"]
                cur["gross_sales"] += sslot["gross_sales"]
                cur["net_sales"] += sslot["net_sales"]
                cur["deduction"] += sslot["deduction"]
            for drow in (part.get("deduction_rows") or []):
                dk = (drow["shop"], drow["category"])
                cur_d = agg_ded_map.setdefault(
                    dk, {"shop": drow["shop"], "category": drow["category"], "line_count": 0, "gross_sales": 0.0, "net_sales": 0.0, "deduction": 0.0}
                )
                cur_d["line_count"] += drow["line_count"]
                cur_d["gross_sales"] += drow["gross_sales"]
                cur_d["net_sales"] += drow["net_sales"]
                cur_d["deduction"] += drow["deduction"]
            order_count += part["order_count"]
            return_count += part["return_count"]
            recovery_count += part["recovery_count"]
            settle_income = round(settle_income + part["settle_income"], 2)
            adjust_amount = round(adjust_amount + part["adjust_amount"], 2)
            brush_adjust = round(brush_adjust + part["brush_adjust"], 2)
            ob_fixed_fee = round(ob_fixed_fee + part["ob_fixed_fee"], 2)
            for pk, pv in part["pack_normal"].items():
                pack_normal[pk] = round(pack_normal.get(pk, 0.0) + pv, 2)
            for sk, sv in part["pack_special"].items():
                pack_special[sk] = round(pack_special.get(sk, 0.0) + sv, 2)
            for wf, wv in part["warehouse_in"].items():
                wi_agg[wf] = (wi_agg[wf] + wv) if wf == "count" else round(wi_agg[wf] + wv, 2)
            unpaid_payables = round(unpaid_payables + part["unpaid_payables"], 2)
            unpaid_receivables = round(unpaid_receivables + part["unpaid_receivables"], 2)
            est_labor_by_wh[wk] = part["pack_normal"]["人工打包费"]
            loaded_whs += 1
        except Exception as exc:
            failed_whs.append({"key": wk, "name": wname, "error": str(exc)[:200]})
        finally:
            if sess is not None:
                sess.close()

    # 2) 包材二级分组穿透（复用 _inventory_consumption_all / _of，自动排除/包含入仓送货）
    from ..routers.report import _inventory_consumption_all, _inventory_consumption_of

    cons_business = "delivery" if bv == "jd_deal" else "all"
    cons_exclude_deliv = bv == "direct"
    if is_all:
        cons_data = _inventory_consumption_all(df, dt, scope="all", business=cons_business, goods_only=False, exclude_delivery=cons_exclude_deliv)
    else:
        with get_sessionmaker(wh_clean)() as wdb:
            cons_data = _inventory_consumption_of(wdb, df, dt, wh_clean, scope="all", business=cons_business, goods_only=False, exclude_delivery=cons_exclude_deliv)
    material_groups = cons_data.get("material_groups") or []
    material_consumption_total = round(sum(float(g.get("amount") or 0.0) for g in material_groups), 2)

    # 3) 中央管理账 + 物流分科目回冲 + 广告消耗 + 盘点损益
    own_cdb = central_db is None
    cdb = central_db or get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    period_by_cat: dict[str, float] = {}
    period_total = 0.0
    amort_by_cat: dict[str, float] = {}
    amort_total = 0.0
    hq_labor_total = 0.0
    pack_labor_actual = 0.0
    pack_labor_whs: set[str] = set()
    defect_valid = 0.0
    defect_purchase_refunds = 0.0
    asset_transfer_total = 0.0
    asset_by_cat: dict[str, float] = {}
    exp_entries: list[LedgerEntry] = []
    bill_by_type = {"delivery": 0.0, "transfer": 0.0, "storage": 0.0, "generic": 0.0}
    bill_has_type = {"delivery": False, "transfer": False, "storage": False, "generic": False}
    stock_loss_closed = 0.0
    ad_info: dict[str, Any] = {"has_data": False, "total": 0.0, "by_channel": {}, "by_account": []}
    ad_days_covered = 0
    total_days = max(1, (_date.fromisoformat(dt) - _date.fromisoformat(df)).days + 1)
    cov_data: dict[str, Any] = {}

    try:
        lq = select(LedgerEntry).where(func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid")
        if not is_all:
            lq = lq.where(LedgerEntry.warehouse_key == wh_clean)
        for e in cdb.execute(lq).scalars():
            amt = float(e.amount or 0.0)
            in_date = df <= (e.date or "") <= dt
            eff_ym = (e.settle_month or (e.date or "")[:7]).strip()
            if e.nature == "period_expense" and in_date:
                period_total = round(period_total + amt, 2)
                period_by_cat[e.category] = round(period_by_cat.get(e.category, 0.0) + amt, 2)
            elif e.nature == "amortize":
                share = amortized_amount_in_range(e, df, dt)
                if share > 0:
                    amort_total = round(amort_total + share, 2)
                    amort_by_cat[e.category] = round(amort_by_cat.get(e.category, 0.0) + share, 2)
            elif e.nature == "labor_settle" and eff_ym in months:
                if is_packing_labor_entry(e):
                    pack_labor_actual = round(pack_labor_actual + amt, 2)
                    pack_labor_whs.add(str(e.warehouse_key or ""))
                else:
                    hq_labor_total = round(hq_labor_total + amt, 2)
            elif e.nature == "defect_recovery" and in_date:
                if is_purchase_refund_entry(e):
                    defect_purchase_refunds = round(defect_purchase_refunds + amt, 2)
                else:
                    defect_valid = round(defect_valid + amt, 2)
            elif e.nature == "asset_transfer" and in_date:
                asset_transfer_total = round(asset_transfer_total + amt, 2)
                asset_by_cat[e.category] = round(asset_by_cat.get(e.category, 0.0) + amt, 2)
            elif e.nature == "express_settle" and eff_ym in months:
                exp_entries.append(e)

        # 物流账单按科目读取
        if is_all:
            for btype, cnt, tot in cdb.execute(
                select(
                    func.coalesce(ExpressBillBatch.bill_type, "delivery"),
                    func.count(),
                    func.coalesce(func.sum(ExpressBillBatch.total_actual), 0.0),
                )
                .where(ExpressBillBatch.status == "active", ExpressBillBatch.settle_month.in_(months))
                .group_by(ExpressBillBatch.bill_type)
            ).all():
                bt = str(btype or "delivery").strip().lower()
                if bt not in bill_by_type:
                    bt = "generic"
                if int(cnt or 0) > 0:
                    bill_has_type[bt] = True
                    bill_by_type[bt] = round(bill_by_type[bt] + float(tot or 0.0), 2)
        else:
            for btype, tot in cdb.execute(
                select(
                    func.coalesce(ExpressBillBatch.bill_type, "delivery"),
                    func.coalesce(func.sum(ExpressBillItem.actual_fee), 0.0),
                )
                .select_from(ExpressBillItem)
                .join(ExpressBillBatch, ExpressBillBatch.id == ExpressBillItem.batch_id)
                .where(
                    ExpressBillBatch.status == "active",
                    ExpressBillBatch.settle_month.in_(months),
                    ExpressBillItem.warehouse_key == wh_clean,
                )
                .group_by(ExpressBillBatch.bill_type)
            ).all():
                bt = str(btype or "delivery").strip().lower()
                if bt not in bill_by_type:
                    bt = "generic"
                if abs(float(tot or 0.0)) > 1e-9:
                    bill_has_type[bt] = True
                    bill_by_type[bt] = round(bill_by_type[bt] + float(tot or 0.0), 2)

        # 盘点净损（统一用 net_loss）
        cl_q = select(func.coalesce(func.sum(StockLossClosure.net_loss), 0.0)).where(
            StockLossClosure.month.in_(months), StockLossClosure.status == "closed"
        )
        if not is_all:
            cl_q = cl_q.where(StockLossClosure.warehouse_key == wh_clean)
        stock_loss_closed = round(float(cdb.scalar(cl_q) or 0.0), 2)

        # 本地广告实际消耗 + 按渠道独立覆盖度（未覆盖满整段区间时自动用 jdfenxi 只读缓存补齐）
        ad_info = local_ad_spend_for_range(cdb, df, dt, "" if is_all else wh_clean)
        ad_info, ad_jzt_days, ad_cps_days = _merge_ad_info_with_jdfenxi_cache(ad_info, df, dt, wh_clean, total_days)
        ad_days_covered = int(max(ad_jzt_days, ad_cps_days, int(ad_info.get("covered_days") or 0)))

        # 采购实付覆盖率（底部资金健康校验条用，不扣减经营净利）
        goods_cogs_for_cov = round(
            agg_channels["stock"]["goods_cogs"]
            + agg_channels["dropship"]["goods_cogs"]
            + (wi_agg["goods_cogs"] if bv == "delivery_reference" else 0.0),
            2,
        )
        cov_data = compute_purchase_coverage(
            [w["key"] for w in target_whs], df, dt, cdb,
            goods_cogs=goods_cogs_for_cov,
            include_hq=is_all,
            get_sessionmaker_fn=get_sessionmaker,
        )
    finally:
        if own_cdb:
            cdb.close()

    # 4) 根据业务视角组合收入、成本与调差
    direct_normal_rev = round(
        agg_channels["stock"]["revenue"]
        + agg_channels["dropship"]["revenue"]
        + settle_income
        + adjust_amount,
        2,
    )
    direct_goods_cogs = round(agg_channels["stock"]["goods_cogs"] + agg_channels["dropship"]["goods_cogs"], 2)
    direct_material_cogs = pack_normal["包材耗材"]
    direct_express_est = pack_normal["快递运费"]
    direct_labor_est = pack_normal["人工打包费"]
    direct_pack_other = pack_normal["其他关联结算"]

    # 特殊经营（刷单 & 货款回收）：独立净影响，不污染正常直发毛利
    brush_rev = agg_channels["brush"]["revenue"]
    brush_cogs_line = round(agg_channels["brush"]["goods_cogs"] + pack_special["brush"], 2)
    brush_net_cost = round(brush_adjust + brush_cogs_line - brush_rev, 2)
    rec_rev = agg_channels["recovery"]["revenue"]
    rec_cogs = round(agg_channels["recovery"]["goods_cogs"] + pack_special["recovery"], 2)
    rec_net = round(rec_rev - rec_cogs, 2)

    jd_deal_info = _safe_jd_deal_snapshot(df, dt, wh_clean) if bv in ("company", "jd_deal") else None

    if bv == "direct":
        rev_total = direct_normal_rev
        goods_cogs = direct_goods_cogs
        mat_cogs = direct_material_cogs
        exp_est_ob = direct_express_est
        exp_est_wi = 0.0
        lab_est = direct_labor_est
        pack_other_cogs = direct_pack_other
        include_special = True
        use_transfer_bill = False
        use_storage_bill = False
        use_delivery_bill = True
    elif bv == "delivery_reference":
        rev_total = round(direct_normal_rev + wi_agg["revenue"], 2)
        goods_cogs = round(direct_goods_cogs + wi_agg["goods_cogs"], 2)
        mat_cogs = round(direct_material_cogs + wi_agg["pack"], 2)
        exp_est_ob = direct_express_est
        exp_est_wi = wi_agg["freight"]
        lab_est = direct_labor_est
        pack_other_cogs = round(direct_pack_other + wi_agg["fixed"], 2)
        include_special = True
        use_transfer_bill = True
        use_storage_bill = True
        use_delivery_bill = True
    elif bv == "jd_deal":
        # 京东入仓独立视角：备货送货金额仅作参考，若外部实际成交未同步则展示入仓备货/运输/TC 仓储成本结构
        rev_total = round(float(jd_deal_info.get("revenue") or 0.0), 2) if (jd_deal_info and jd_deal_info.get("available")) else wi_agg["revenue"]
        goods_cogs = round(float(jd_deal_info.get("implied_cost") or 0.0), 2) if (jd_deal_info and jd_deal_info.get("available")) else wi_agg["goods_cogs"]
        mat_cogs = 0.0 if (jd_deal_info and jd_deal_info.get("available")) else wi_agg["pack"]
        exp_est_ob = 0.0
        exp_est_wi = 0.0 if (jd_deal_info and jd_deal_info.get("available")) else wi_agg["freight"]
        lab_est = 0.0
        pack_other_cogs = 0.0 if (jd_deal_info and jd_deal_info.get("available")) else wi_agg["fixed"]
        include_special = False
        use_transfer_bill = not (jd_deal_info and jd_deal_info.get("available"))
        use_storage_bill = True
        use_delivery_bill = False
    else:  # company
        jd_add_rev = round(float(jd_deal_info.get("revenue") or 0.0), 2) if (jd_deal_info and jd_deal_info.get("available")) else 0.0
        jd_add_cost = round(float(jd_deal_info.get("implied_cost") or 0.0), 2) if (jd_deal_info and jd_deal_info.get("available")) else 0.0
        rev_total = round(direct_normal_rev + jd_add_rev, 2)
        goods_cogs = round(direct_goods_cogs + jd_add_cost, 2)
        mat_cogs = direct_material_cogs
        exp_est_ob = direct_express_est
        exp_est_wi = 0.0
        lab_est = direct_labor_est
        pack_other_cogs = direct_pack_other
        include_special = True
        use_transfer_bill = False
        use_storage_bill = True
        use_delivery_bill = True

    # 物流按科目精准回冲（绝不用 TC 仓储冲掉直发预估快递）
    has_any_active_bill = any(bill_has_type.values())
    kept_exp, _ = split_express_ledger_against_batches(exp_entries, has_any_active_bill)
    non_jd_ledger = 0.0
    jd_ledger = 0.0
    if is_all and bv != "jd_deal":
        if has_any_active_bill:
            non_jd_ledger = round(sum(float(e.amount or 0.0) for e in kept_exp), 2)
        else:
            for e in kept_exp:
                cat_rmk = f"{e.category or ''} {e.remark or ''}"
                if any(k in cat_rmk for k in ("顺丰", "顺风", "德邦", "中通", "圆通", "韵达", "申通", "极兔", "跨越", "邮政", "ems", "EMS")) and "京东" not in cat_rmk:
                    non_jd_ledger = round(non_jd_ledger + float(e.amount or 0.0), 2)
                else:
                    jd_ledger = round(jd_ledger + float(e.amount or 0.0), 2)

    exp_rec = compute_express_reconciliation_delta(
        est_outbound_express=exp_est_ob,
        est_warehouse_in_freight=exp_est_wi,
        delivery_actual=bill_by_type["delivery"] if use_delivery_bill else 0.0,
        has_delivery_bill=bill_has_type["delivery"] if use_delivery_bill else False,
        transfer_actual=bill_by_type["transfer"] if use_transfer_bill else 0.0,
        has_transfer_bill=bill_has_type["transfer"] if use_transfer_bill else False,
        storage_actual=bill_by_type["storage"] if use_storage_bill else 0.0,
        has_storage_bill=bill_has_type["storage"] if use_storage_bill else False,
        generic_bill_actual=bill_by_type["generic"] if use_delivery_bill else 0.0,
        has_generic_bill=bill_has_type["generic"] if use_delivery_bill else False,
        jd_ledger_actual=jd_ledger if use_delivery_bill else 0.0,
        non_jd_ledger_actual=non_jd_ledger if use_delivery_bill else 0.0,
    )

    # 人工精准回冲（仅已录打包工资的分仓核销其预估打包人工；总部工资归入期间费用）
    has_pack_labor = bool(pack_labor_whs) and bv != "jd_deal"
    covered_est_labor = round(sum(est_labor_by_wh.get(wk, 0.0) for wk in pack_labor_whs), 2) if has_pack_labor else 0.0
    labor_diff = round(pack_labor_actual - covered_est_labor, 2) if has_pack_labor else 0.0

    # 阶梯利润计算
    special_net = round(rec_net - brush_net_cost, 2) if include_special else 0.0
    fulfillment_total = round(mat_cogs + exp_est_ob + exp_est_wi + lab_est + pack_other_cogs, 2)
    goods_gross_profit = round(rev_total - goods_cogs, 2)
    fulfillment_gross_profit = round(goods_gross_profit - fulfillment_total + special_net, 2)

    ad_by_ch = ad_info.get("by_channel") or {}
    ad_jzt = round(float(ad_by_ch.get("jzt") or 0.0), 2)
    ad_cps = round(float(ad_by_ch.get("cps") or 0.0), 2)
    ad_offline = round(float(ad_by_ch.get("offline") or 0.0) + float(ad_by_ch.get("other") or 0.0), 2)

    # 按业务视角精准拆分直发 vs 入仓品广告费（direct 剔除入仓品广告；jd_deal 仅取入仓品广告；company 保留全部）
    excluded_wh_ad_jzt = 0.0
    excluded_wh_ad_cps = 0.0
    excluded_wh_ad_total = 0.0
    wh_ad_split_missing = False
    if bv in ("direct", "jd_deal") and (ad_jzt > 0.004 or ad_cps > 0.004):
        wh_ad_split = _fetch_warehouse_sku_ad_spend(df, dt, wh_clean)
        if isinstance(wh_ad_split, dict) and wh_ad_split.get("ok"):
            if bv == "direct":
                excluded_wh_ad_jzt = min(ad_jzt, round(float(wh_ad_split.get("jzt") or 0.0), 2))
                excluded_wh_ad_cps = min(ad_cps, round(float(wh_ad_split.get("cps") or 0.0), 2))
                excluded_wh_ad_total = round(excluded_wh_ad_jzt + excluded_wh_ad_cps, 2)
                ad_jzt = round(ad_jzt - excluded_wh_ad_jzt, 2)
                ad_cps = round(ad_cps - excluded_wh_ad_cps, 2)
            else:  # jd_deal
                ad_jzt = round(float(wh_ad_split.get("jzt") or 0.0), 2)
                ad_cps = round(float(wh_ad_split.get("cps") or 0.0), 2)
                ad_offline = 0.0
        elif bv == "direct":
            wh_ad_split_missing = True

    ad_spend = round(ad_jzt + ad_cps + ad_offline, 2)
    post_ad_profit = round(fulfillment_gross_profit - ad_spend, 2)

    opex_total = round(period_total + amort_total + hq_labor_total, 2) if bv != "jd_deal" else 0.0
    other_net = round((defect_valid - stock_loss_closed) if bv != "jd_deal" else 0.0, 2)
    recon_diff = round(exp_rec["express_diff"] + labor_diff, 2)
    operating_net_profit = round(post_ad_profit - opex_total - recon_diff + other_net, 2)

    pct = lambda v: round(v / rev_total * 100.0, 2) if abs(rev_total) > 1e-9 else 0.0

    # 汇总按来源的未扣点收入与按「店铺 → 品类」的平台扣点树
    sources_list: list[dict[str, Any]] = []
    sources_by_name: dict[str, dict[str, Any]] = {}
    for sname, sv in agg_sources.items():
        gs_r = round(sv["gross_sales"], 2)
        ns_r = round(sv["net_sales"], 2)
        ded_r = round(gs_r - ns_r, 2)
        rate_r = round(ded_r / gs_r * 100.0, 2) if abs(gs_r) > 1e-9 else 0.0
        item = {
            "source": sname,
            "line_count": sv["line_count"],
            "order_count": sv["order_count"],
            "gross_sales": gs_r,
            "net_sales": ns_r,
            "deduction": ded_r,
            "deduction_rate": rate_r,
        }
        sources_list.append(item)
        sources_by_name[sname] = item
    sources_list.sort(key=lambda x: -x["gross_sales"])

    ded_by_shop_raw: dict[str, dict[str, Any]] = {}
    for (_sh, _ct), dv in agg_ded_map.items():
        g_r = round(dv["gross_sales"], 2)
        n_r = round(dv["net_sales"], 2)
        d_r = round(g_r - n_r, 2)
        if abs(d_r) < 0.005:
            continue
        sh_slot = ded_by_shop_raw.setdefault(
            _sh, {"shop": _sh, "line_count": 0, "gross_sales": 0.0, "net_sales": 0.0, "deduction": 0.0, "categories": []}
        )
        sh_slot["line_count"] += dv["line_count"]
        sh_slot["gross_sales"] = round(sh_slot["gross_sales"] + g_r, 2)
        sh_slot["net_sales"] = round(sh_slot["net_sales"] + n_r, 2)
        sh_slot["deduction"] = round(sh_slot["deduction"] + d_r, 2)
        sh_slot["categories"].append({
            "category": _ct,
            "line_count": dv["line_count"],
            "gross_sales": g_r,
            "net_sales": n_r,
            "deduction": d_r,
            "rate_pct": round(d_r / g_r * 100.0, 2) if abs(g_r) > 1e-9 else 0.0,
        })

    deduction_shops: list[dict[str, Any]] = []
    for sh_slot in ded_by_shop_raw.values():
        sh_slot["rate_pct"] = round(sh_slot["deduction"] / sh_slot["gross_sales"] * 100.0, 2) if abs(sh_slot["gross_sales"]) > 1e-9 else 0.0
        sh_slot["categories"].sort(key=lambda c: -abs(c["deduction"]))
        deduction_shops.append(sh_slot)
    deduction_shops.sort(key=lambda s: -abs(s["deduction"]))

    platform_deduction = round(sum(s["deduction"] for s in sources_list), 2) if bv != "jd_deal" else 0.0
    gross_rev_total = round(rev_total + platform_deduction, 2)
    deduction_rate = round(platform_deduction / gross_rev_total * 100.0, 2) if (bv != "jd_deal" and abs(gross_rev_total) > 1e-9) else 0.0
    pct_gross = lambda v: round(v / gross_rev_total * 100.0, 2) if abs(gross_rev_total) > 1e-9 else 0.0

    jst_slot = sources_by_name.get("聚水潭出库") or {"gross_sales": 0.0, "net_sales": 0.0, "deduction": 0.0, "deduction_rate": 0.0, "order_count": 0}
    other_direct_gross = round(
        sum(s["gross_sales"] for s in sources_list if s["source"] != "聚水潭出库"), 2
    ) if bv != "jd_deal" else 0.0

    # 数据可信度与缺口提醒
    zero_cost_total = agg_channels["stock"]["zero_cost_lines"] + agg_channels["dropship"]["zero_cost_lines"]
    gaps: list[dict[str, str]] = []
    if failed_whs:
        gaps.append({"level": "err", "text": f"{len(failed_whs)} 个分仓读取失败，当前汇总不完整"})
    if zero_cost_total > 0:
        gaps.append({"level": "warn", "text": f"存在 {zero_cost_total} 条有收入但零成本的销售行，建议到「商品与耗材」核对"})
    if bv in ("direct", "company", "delivery_reference") and exp_est_ob > 0 and not exp_rec["express_fully_covered"]:
        gaps.append({"level": "info", "text": "当期京东快递月结账单未全部导入，快递暂按出库规则预估"})
    if bv in ("direct", "company", "delivery_reference") and lab_est > 0 and not has_pack_labor:
        gaps.append({"level": "info", "text": "当期分仓打包实发工资未录入，打包人工暂按出库规则预估"})
    if ad_spend <= 0.01:
        gaps.append({"level": "warn", "text": "本地广告日表在所选区间暂无消耗记录，请前往「记账与结算 → 本地广告」一键同步"})
    else:
        ad_gap_parts: list[str] = []
        if 0 < ad_jzt_days < total_days:
            ad_gap_parts.append(f"京准通仅覆盖 {ad_jzt_days}/{total_days} 天")
        if 0 < ad_cps_days < total_days:
            ad_gap_parts.append(f"CPS仅覆盖 {ad_cps_days}/{total_days} 天")
        if ad_gap_parts:
            gaps.append({"level": "warn", "text": f"广告消耗数据不完整：{'、'.join(ad_gap_parts)}，请前往「管理账中心 → 本地广告」同步或补抓缓存"})
        elif ad_days_covered < total_days:
            gaps.append({"level": "info", "text": f"广告消耗已覆盖 {ad_days_covered}/{total_days} 天"})
    if wh_ad_split_missing:
        gaps.append({"level": "info", "text": "暂未获取到按 SKU 广告明细，当前广告费暂未剔除入仓品广告"})
    if not is_full_months and (amort_total > 0 or exp_rec["has_express_settlement"] or has_pack_labor):
        gaps.append({"level": "info", "text": "当前为非完整自然月区间，月结账单与分摊费用按覆盖月份提示，看整月更精准"})
    if bv == "company" and not (jd_deal_info and jd_deal_info.get("available")):
        gaps.append({"level": "warn", "text": "京东入仓实际成交未同步至本地，当前公司合并口径未计入入仓成交（绝不拿 ¥" + f"{wi_agg['revenue']:,.2f} 送货额冒充成交）"})
    if bv == "jd_deal" and not (jd_deal_info and jd_deal_info.get("available")):
        gaps.append({"level": "info", "text": "京东入仓实际成交未同步，当前展示入仓送货备货台账结构供参考"})

    if failed_whs:
        quality = "incomplete"
    elif abs(rev_total) <= 1e-9:
        quality = "na"
    elif not any(g["level"] in ("err", "warn") for g in gaps) and exp_rec["express_fully_covered"] and has_pack_labor and ad_days_covered >= total_days:
        quality = "confirmed"
    else:
        quality = "estimated"

    # 构建包材二级分组子节点（直接挂在利润树「包材耗材」下！）
    mat_diff = round(mat_cogs - material_consumption_total, 2)
    mat_children = []
    for g in material_groups:
        qty_txt = (
            f"{g['primary_quantity']:g} {g['primary_unit']}"
            if g.get("primary_quantity") is not None
            else " / ".join(f"{u['quantity']:g}{u['unit']}" for u in (g.get("unit_totals") or [])[:2])
        )
        sku_children = [
            {
                "id": f"mat_sku.{g['code']}.{idx}",
                "label": it["name"],
                "amount": -round(float(it.get("amount") or 0.0), 2),
                "share_pct": round(float(it.get("amount") or 0.0) / max(material_consumption_total, 0.01) * 100.0, 2),
                "quantity": it.get("qty"),
                "unit": it.get("unit") or "",
                "avg_cost": round(float(it.get("avg_cost") or 0.0), 4),
                "movement_count": it.get("movement_count", 0),
                "drilldown": {"type": "material_ledger", "product_name": it["name"], "sub_category_code": g["code"]},
            }
            for idx, it in enumerate((g.get("items") or [])[:30])
        ]
        mat_children.append({
            "id": f"material.{g['code']}",
            "label": g["name"],
            "amount": -g["amount"],
            "share_pct": pct(-g["amount"]),
            "material_share_pct": g["share_pct"],
            "quantity": g.get("primary_quantity"),
            "unit": g.get("primary_unit") or "",
            "qty_text": qty_txt,
            "avg_cost": g.get("weighted_unit_cost"),
            "item_count": g["item_count"],
            "movement_count": g["movement_count"],
            "note": f"{g['item_count']}种 · {qty_txt}" + (f" · 均价 ¥{g['weighted_unit_cost']:.4f}/{g['primary_unit']}" if g.get("weighted_unit_cost") else ""),
            "drilldown": {"type": "material_ledger", "sub_category_code": g["code"]},
            "children": sku_children,
        })
    if abs(mat_diff) >= 0.01:
        mat_children.append({
            "id": "material.reconcile_diff",
            "label": "结转与库存消耗取分/口径差",
            "amount": -mat_diff,
            "share_pct": pct(-mat_diff),
            "note": f"利润结转 ¥{mat_cogs:,.2f} vs 实物消耗流水 ¥{material_consumption_total:,.2f}",
            "children": [],
        })

    # 构建收入子节点（未扣点按来源拆分）
    rev_children: list[dict[str, Any]] = []
    if bv != "jd_deal":
        source_meta = [
            ("聚水潭出库", "rev.source.jst", "聚水潭出库（未扣点）"),
            ("手动出库", "rev.source.manual", "手动出库"),
            ("沛沛佳pop", "rev.source.pop", "沛沛佳pop（未扣点）"),
            ("导入出库", "rev.source.import", "导入出库"),
        ]
        for sname, nid, label in source_meta:
            ss = sources_by_name.get(sname)
            if not ss or (abs(ss["gross_sales"]) < 0.005 and abs(ss["net_sales"]) < 0.005):
                continue
            note_parts = [f"{ss['order_count']} 单 · {ss['line_count']} 行"]
            if abs(ss["deduction"]) >= 0.005:
                note_parts.append(f"扣点 ¥{ss['deduction']:,.2f}（{ss['deduction_rate']:.2f}%）→ 净实收 ¥{ss['net_sales']:,.2f}")
            rev_children.append({
                "id": nid,
                "label": label,
                "amount": ss["gross_sales"],
                "share_pct": pct_gross(ss["gross_sales"]),
                "note": " · ".join(note_parts),
                "drilldown": {"type": "goods", "kw": sname},
                "children": [],
            })
        if abs(settle_income) >= 0.01 or abs(adjust_amount) >= 0.01:
            rev_children.append({
                "id": "rev.settle_adj", "label": "客户代收关联费及抹零调整",
                "amount": round(settle_income + adjust_amount, 2),
                "share_pct": pct_gross(settle_income + adjust_amount),
                "note": f"代收关联费 ¥{settle_income:,.2f} · 抹零调整 ¥{adjust_amount:,.2f}",
                "children": [],
            })
    if bv == "delivery_reference" or (bv == "jd_deal" and not (jd_deal_info and jd_deal_info.get("available"))):
        rev_children.append({
            "id": "rev.delivery", "label": "入仓送货台账（备货口径）", "amount": wi_agg["revenue"],
            "share_pct": pct_gross(wi_agg["revenue"]),
            "note": f"{wi_agg['count']} 条送仓记录（非京东实际成交）",
            "drilldown": {"type": "goods", "business": "delivery"}, "children": [],
        })
    elif bv in ("company", "jd_deal") and jd_deal_info and jd_deal_info.get("available"):
        rev_children.append({
            "id": "rev.jd_deal", "label": "京东入仓实际成交（外部估算）", "amount": round(float(jd_deal_info.get("revenue") or 0.0), 2),
            "share_pct": pct_gross(float(jd_deal_info.get("revenue") or 0.0)),
            "note": "来自外部成交口径", "children": [],
        })

    # 构建平台扣点二级穿透节点（店铺 → 品类）
    deduction_children: list[dict[str, Any]] = []
    if bv != "jd_deal":
        for si, sh in enumerate(deduction_shops):
            cat_nodes = [
                {
                    "id": f"deduction.shop.{si}.cat.{ci}",
                    "label": c["category"],
                    "amount": -c["deduction"],
                    "share_pct": pct_gross(-c["deduction"]),
                    "rate_pct": c["rate_pct"],
                    "note": f"{c['line_count']} 行 · 未扣点 ¥{c['gross_sales']:,.2f} · 扣点率 {c['rate_pct']:.2f}%",
                    "children": [],
                }
                for ci, c in enumerate(sh["categories"])
            ]
            deduction_children.append({
                "id": f"deduction.shop.{si}",
                "label": sh["shop"],
                "amount": -sh["deduction"],
                "share_pct": pct_gross(-sh["deduction"]),
                "rate_pct": sh["rate_pct"],
                "category_count": len(cat_nodes),
                "note": f"{len(cat_nodes)} 个品类 · {sh['line_count']} 行 · 未扣点 ¥{sh['gross_sales']:,.2f}",
                "children": cat_nodes,
            })

    # 商品本体成本子节点
    goods_children: list[dict[str, Any]] = []
    if bv != "jd_deal":
        goods_children.append({
            "id": "goods.stock", "label": "自发库存商品 FIFO 成本", "amount": -agg_channels["stock"]["goods_cogs"],
            "share_pct": pct(-agg_channels["stock"]["goods_cogs"]),
            "note": f"零成本行 {agg_channels['stock']['zero_cost_lines']} 条" if agg_channels["stock"]["zero_cost_lines"] else "按 FIFO 结转",
            "drilldown": {"type": "goods", "business": "stock"}, "children": [],
        })
        goods_children.append({
            "id": "goods.dropship", "label": "产地代发商品成本", "amount": -agg_channels["dropship"]["goods_cogs"],
            "share_pct": pct(-agg_channels["dropship"]["goods_cogs"]),
            "note": "按代发参考成本结转", "drilldown": {"type": "goods", "business": "dropship"}, "children": [],
        })
    if bv == "delivery_reference" or (bv == "jd_deal" and not (jd_deal_info and jd_deal_info.get("available"))):
        goods_children.append({
            "id": "goods.delivery", "label": "入仓备货商品本体成本", "amount": -wi_agg["goods_cogs"],
            "share_pct": pct(-wi_agg["goods_cogs"]), "note": "入仓备货台账货品成本", "children": [],
        })

    # 快递物流子节点
    ebd = exp_rec["breakdown"]
    express_children: list[dict[str, Any]] = []
    if exp_est_ob > 0 or ebd["delivery_actual"] > 0:
        express_children.append({
            "id": "express.delivery", "label": "C端收派快递（出库估算）", "amount": -exp_est_ob,
            "share_pct": pct(-exp_est_ob),
            "note": f"京东收派账单实付 ¥{ebd['delivery_actual']:,.2f}（差额 {ebd['delivery_diff']:+,.2f}）" if bill_has_type["delivery"] else "未导京东收派账单，暂按出库估算",
            "children": [],
        })
    if exp_est_wi > 0 or ebd["transfer_actual"] > 0:
        express_children.append({
            "id": "express.transfer", "label": "入仓运输转运费（含冷链TC）", "amount": -exp_est_wi,
            "share_pct": pct(-exp_est_wi),
            "note": f"账单实付 ¥{ebd['transfer_actual']:,.2f}（差额 {ebd['transfer_diff']:+,.2f}）" if bill_has_type["transfer"] else "暂按入仓估算运费",
            "children": [],
        })
    if ebd["storage_actual"] > 0:
        express_children.append({
            "id": "express.storage", "label": "京东 TC 仓储服务费（实付新增）", "amount": -ebd["storage_actual"],
            "share_pct": pct(-ebd["storage_actual"]),
            "note": "系统无预估，全额独立扣减，不冲抵直发快递", "children": [],
        })
    if ebd["non_jd_actual"] > 0:
        express_children.append({
            "id": "express.non_jd", "label": "顺丰 / 非京东承运商实付", "amount": -ebd["non_jd_actual"],
            "share_pct": pct(-ebd["non_jd_actual"]), "note": "来自管理账独立录入", "children": [],
        })

    # 广告子节点
    ad_children = [
        {
            "id": f"ad.{a.get('account_key', i)}",
            "label": f"{a.get('label', '未知店铺')}（{a.get('warehouse_name', '')}）",
            "amount": -round(float(a.get("total") or 0.0), 2),
            "share_pct": pct(-float(a.get("total") or 0.0)),
            "note": (
                f"京准通 ¥{float(a.get('jzt') or 0):,.2f} · CPS ¥{float(a.get('cps') or 0):,.2f}"
                + (
                    f" · 线下 ¥{float(a.get('offline') or 0) + float(a.get('other') or 0):,.2f}"
                    if (float(a.get("offline") or 0) + float(a.get("other") or 0)) > 0.004
                    else ""
                )
            ),
            "children": [],
        }
        for i, a in enumerate(ad_info.get("by_account") or [])
    ]
    if bv == "direct" and excluded_wh_ad_total > 0.004:
        ad_children.append({
            "id": "ad.excluded_wh",
            "label": "减：其中入仓品 SKU 广告（已从直发口径剔除）",
            "amount": excluded_wh_ad_total,
            "share_pct": pct(excluded_wh_ad_total),
            "note": f"京准通 ¥{excluded_wh_ad_jzt:,.2f} + CPS ¥{excluded_wh_ad_cps:,.2f}，归入「广告利润」合并口径",
            "children": [],
        })

    # 期间费用与待摊子节点
    opex_children: list[dict[str, Any]] = []
    if hq_labor_total > 0:
        opex_children.append({
            "id": "opex.hq_labor", "label": "总部 / 运营及非打包人工工资", "amount": -hq_labor_total,
            "share_pct": pct(-hq_labor_total), "note": "独立计入期间费用，不冲抵分仓打包人工", "children": [],
        })
    for cat, val in sorted(amort_by_cat.items(), key=lambda x: -x[1]):
        opex_children.append({
            "id": f"opex.amort.{cat}", "label": f"[待摊] {cat}", "amount": -val,
            "share_pct": pct(-val), "note": "跨期费用按区间均摊", "children": [],
        })
    for cat, val in sorted(period_by_cat.items(), key=lambda x: -x[1]):
        opex_children.append({
            "id": f"opex.period.{cat}", "label": cat, "amount": -val,
            "share_pct": pct(-val), "note": "当期管理账期间费用", "children": [],
        })

    # 特殊经营子节点
    special_children: list[dict[str, Any]] = []
    if include_special:
        if abs(brush_net_cost) >= 0.01 or abs(brush_adjust) >= 0.01:
            special_children.append({
                "id": "special.brush", "label": "放单仓刷单结算净成本", "amount": -brush_net_cost,
                "share_pct": pct(-brush_net_cost),
                "note": f"刷单结算 ¥{brush_adjust:,.2f}（单列不污染正常直发毛利）", "children": [],
            })
        if abs(rec_rev) >= 0.01 or abs(rec_cogs) >= 0.01:
            special_children.append({
                "id": "special.recovery", "label": "货款回收 / 库存转卖净损益", "amount": rec_net,
                "share_pct": pct(rec_net),
                "note": f"{recovery_count} 单 · 回收收入 ¥{rec_rev:,.2f} − 结转成本 ¥{rec_cogs:,.2f}",
                "drilldown": {"type": "goods", "business": "recovery"}, "children": [],
            })

    # 估实调差与其他经营子节点
    recon_other_children: list[dict[str, Any]] = []
    if abs(exp_rec["express_diff"]) >= 0.01:
        recon_other_children.append({
            "id": "recon.express", "label": "物流估实调差（实付 − 覆盖预估）", "amount": -exp_rec["express_diff"],
            "share_pct": pct(-exp_rec["express_diff"]),
            "note": f"收派差 {ebd['delivery_diff']:+,.2f} · 转运差 {ebd['transfer_diff']:+,.2f} · TC仓储 {ebd['storage_actual']:,.2f}",
            "children": [],
        })
    if abs(labor_diff) >= 0.01:
        recon_other_children.append({
            "id": "recon.labor", "label": "打包人工估实调差（实发 − 覆盖预估）", "amount": -labor_diff,
            "share_pct": pct(-labor_diff),
            "note": f"已结 {len(pack_labor_whs)} 仓实发 ¥{pack_labor_actual:,.2f} vs 覆盖预估 ¥{covered_est_labor:,.2f}",
            "children": [],
        })
    if abs(defect_valid) >= 0.01:
        recon_other_children.append({
            "id": "other.defect", "label": "残次品 / 尾货变现及其他收益", "amount": defect_valid,
            "share_pct": pct(defect_valid),
            "note": (f"已自动排除采购退货退款 ¥{defect_purchase_refunds:,.2f} 防重" if defect_purchase_refunds > 0 else "免填重量，直接增利"),
            "children": [],
        })
    if abs(stock_loss_closed) >= 0.01:
        recon_other_children.append({
            "id": "other.stock_loss", "label": "盘点已结转净损益", "amount": -stock_loss_closed,
            "share_pct": pct(-stock_loss_closed), "note": "采用已确认 net_loss（已扣批准盘盈冲抵）", "children": [],
        })

    nodes = [
        {
            "id": "revenue",
            "label": "一、主营业务收入（未扣点）" if bv != "jd_deal" else "一、主营业务收入",
            "amount": gross_rev_total if bv != "jd_deal" else rev_total,
            "share_pct": 100.0 if abs(gross_rev_total if bv != "jd_deal" else rev_total) > 1e-9 else 0.0,
            "kind": "section",
            "note": f"{order_count} 单（退货 {return_count} 单）" + (f" · 其中聚水潭未扣点 ¥{jst_slot['gross_sales']:,.2f}" if (bv != "jd_deal" and abs(jst_slot["gross_sales"]) > 0.004) else ""),
            "children": rev_children,
        },
    ]
    if bv != "jd_deal":
        nodes.append({
            "id": "platform_deduction",
            "label": "减：平台扣点（点击展开店铺 / 品类）",
            "amount": -platform_deduction,
            "share_pct": pct_gross(-platform_deduction),
            "kind": "expense",
            "note": f"{len(deduction_shops)} 个店铺 · 综合扣点率 {deduction_rate:.2f}%" if deduction_shops else "本期无平台扣点记录",
            "children": deduction_children,
        })
        nodes.append({
            "id": "net_revenue",
            "label": "＝ 扣点后净收入",
            "amount": rev_total,
            "share_pct": 100.0 if abs(rev_total) > 1e-9 else 0.0,
            "kind": "subtotal",
            "note": "未扣点收入 − 平台扣点（以下毛利率/净利率仍按净收入口径计算）",
            "children": [],
        })
    nodes.extend([
        {
            "id": "goods_cost", "label": "二、减：商品本体成本", "amount": -goods_cogs, "share_pct": pct(-goods_cogs),
            "kind": "expense", "note": "纯商品结转成本（不含包材/快递/人工）", "children": goods_children,
        },
        {
            "id": "material", "label": "三、减：包材耗材（点击展开纸箱/泡沫箱/冰袋…）", "amount": -mat_cogs, "share_pct": pct(-mat_cogs),
            "kind": "expense",
            "note": f"{len(material_groups)} 个二级品类 · 实物消耗合计 ¥{material_consumption_total:,.2f}",
            "children": mat_children,
        },
        {
            "id": "express", "label": "四、减：快递物流成本", "amount": -round(exp_est_ob + exp_est_wi, 2),
            "share_pct": pct(-(exp_est_ob + exp_est_wi)),
            "kind": "expense",
            "note": "含出库规则估算（月结账单差额见下方调差行）", "children": express_children,
        },
        {
            "id": "labor", "label": "五、减：打包人工成本", "amount": -round(lab_est + pack_other_cogs, 2),
            "share_pct": pct(-(lab_est + pack_other_cogs)),
            "kind": "expense",
            "note": f"出库估算打包人工 ¥{lab_est:,.2f}" + (f" · 其他关联结算 ¥{pack_other_cogs:,.2f}" if pack_other_cogs > 0 else ""),
            "children": [],
        },
    ])
    if include_special and special_children:
        nodes.append({
            "id": "special_ops", "label": "六、特殊经营（刷单 & 货款回收净影响）", "amount": special_net,
            "share_pct": pct(special_net), "kind": "special",
            "note": "单列展示，不混入正常直发营收与毛利", "children": special_children,
        })

    nodes.extend([
        {
            "id": "fulfillment_gross_profit", "label": "＝ 履约后毛利（不含广告与期间费用）",
            "amount": fulfillment_gross_profit, "share_pct": pct(fulfillment_gross_profit),
            "kind": "subtotal", "note": "看商品+包材+快递+人工后的真实经营毛利", "children": [],
        },
        {
            "id": "ad_spend",
            "label": "减：直发广告实际消耗（已排除入仓品广告）" if (bv == "direct" and excluded_wh_ad_total > 0.004) else "减：广告实际消耗（京准通 + CPS + 线下）",
            "amount": -ad_spend,
            "share_pct": pct(-ad_spend), "kind": "expense",
            "note": (
                f"京准通 ¥{ad_jzt:,.2f} + CPS ¥{ad_cps:,.2f}"
                + (f" + 线下 ¥{ad_offline:,.2f}" if ad_offline > 0.004 else "")
                + (f"（已剔除入仓品广告 ¥{excluded_wh_ad_total:,.2f} · 隔离充值 ¥{asset_transfer_total:,.2f}）" if (bv == "direct" and excluded_wh_ad_total > 0.004) else f"（已隔离充值/押金 ¥{asset_transfer_total:,.2f}）")
            ),
            "children": ad_children,
        },
        {
            "id": "post_ad_profit", "label": "＝ 广告后贡献利润", "amount": post_ad_profit,
            "share_pct": pct(post_ad_profit), "kind": "subtotal",
            "note": "扣除商品、履约与全部推广花费后的贡献利润", "children": [],
        },
        {
            "id": "opex", "label": "减：公司期间费用与跨期摊销", "amount": -opex_total,
            "share_pct": pct(-opex_total), "kind": "expense",
            "note": f"当期 ¥{period_total:,.2f} · 摊销 ¥{amort_total:,.2f} · 总部/非打包工资 ¥{hq_labor_total:,.2f}",
            "children": opex_children,
        },
        {
            "id": "recon_and_other", "label": "加/减：物流人工估实调差与营业外净损益",
            "amount": round(other_net - recon_diff, 2), "share_pct": pct(other_net - recon_diff),
            "kind": "adjust",
            "note": f"估实调差 {-recon_diff:+,.2f} · 残次变现 +{defect_valid:,.2f}" + (f" · 盘点净损 -{stock_loss_closed:,.2f}" if stock_loss_closed else ""),
            "children": recon_other_children,
        },
        {
            "id": "operating_net_profit", "label": "＝ 经营核算净利", "amount": operating_net_profit,
            "share_pct": pct(operating_net_profit), "kind": "total",
            "note": f"净利率 {pct(operating_net_profit)}% · 数据状态：{quality}", "children": [],
        },
    ])

    meta = build_report_meta(
        basis=f"profit_tree_{bv}",
        date_basis="business_date",
        warehouse_scope=wh_clean,
        includes_hq=is_all and bv != "jd_deal",
        expected_warehouses=len(target_whs),
        loaded_warehouses=loaded_whs,
        failed_warehouses=failed_whs,
    )

    return {
        "ok": True,
        "query": {
            "date_from": df,
            "date_to": dt,
            "months": months,
            "is_full_months": is_full_months,
            "wh": wh_clean,
            "warehouse_name": "全公司合并（含总部）" if is_all else current_warehouse_name(wh_clean),
            "business_view": bv,
        },
        "kpis": {
            "revenue": rev_total,
            "gross_revenue": gross_rev_total,
            "platform_deduction": platform_deduction,
            "deduction_rate": deduction_rate,
            "jst_gross_revenue": jst_slot["gross_sales"],
            "jst_net_revenue": jst_slot["net_sales"],
            "jst_deduction": jst_slot["deduction"],
            "jst_deduction_rate": jst_slot["deduction_rate"],
            "jst_order_count": jst_slot["order_count"],
            "other_direct_gross_revenue": other_direct_gross,
            "order_count": order_count,
            "return_count": return_count,
            "fulfillment_gross_profit": fulfillment_gross_profit,
            "fulfillment_gross_margin": pct(fulfillment_gross_profit),
            "ad_spend": ad_spend,
            "ad_jzt": ad_jzt,
            "ad_cps": ad_cps,
            "ad_offline": ad_offline,
            "excluded_wh_ad_spend": excluded_wh_ad_total,
            "excluded_wh_ad_jzt": excluded_wh_ad_jzt,
            "excluded_wh_ad_cps": excluded_wh_ad_cps,
            "ad_jzt_days": ad_jzt_days,
            "ad_cps_days": ad_cps_days,
            "ad_rate": pct(ad_spend),
            "post_ad_profit": post_ad_profit,
            "post_ad_margin": pct(post_ad_profit),
            "opex_total": opex_total,
            "recon_diff": recon_diff,
            "express_recon_diff": exp_rec["express_diff"],
            "labor_recon_diff": labor_diff,
            "other_net": other_net,
            "operating_net_profit": operating_net_profit,
            "operating_net_margin": pct(operating_net_profit),
            "quality": quality,
        },
        "gaps": gaps,
        "nodes": nodes,
        "revenue_by_source": sources_list,
        "deduction_by_shop": deduction_shops,
        "material_highlights": material_groups[:8],
        "material_consumption_total": material_consumption_total,
        "warehouse_in_memo": wi_agg,
        "cash_health": {
            "ledger_goods_purchase": cov_data.get("ledger_goods_purchase", 0.0),
            "expected_paid_purchase": cov_data.get("expected_paid_purchase", 0.0),
            "goods_cogs": goods_cogs,
            "purchase_coverage_rate": cov_data.get("purchase_coverage_rate"),
            "payment_quality": cov_data.get("payment_quality", "na"),
            "unpaid_payables": unpaid_payables,
            "unpaid_receivables": unpaid_receivables,
            "asset_transfer_total": asset_transfer_total,
            "asset_by_category": [{"category": k, "amount": v} for k, v in sorted(asset_by_cat.items(), key=lambda x: -x[1])],
        },
        "meta": meta,
    }
