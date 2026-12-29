"""旧业务入口 <-> 中央管理账 <-> 只读其他收支 双向幂等同步底座。

设计原则：
1. 死锁零风险：所有跨库同步函数必须在主单据 db.commit() 之后调用，避免 aosidi（即中央库）写事务锁冲突。
2. 零循环镜像：
   - 方向 A（旧入口 -> 中央管理账）：写入 source="auto_sync" 且带确定性 sync_key（如 inbound:wh01:123 /
     dropship_batch:wh01:xxxx / pay_fee:wh01:45 / recovery_fee:wh01:88 / otherexp:wh01:66:0 / finance:wh01:12），
     支持幂等更新与撤销/删除自动回退；不会反向镜像回 other_expenses。
   - 方向 B（中央管理账 -> 分仓其他收支只读视图）：仅当 LedgerEntry 为 manual / ai_chat / wechat 且无 sync_key 时，
     镜像写入目标分仓 other_expenses（ref_type="ledger_sync", ref_id=entry.id），编辑/删除同步联动，
     且 migrate_legacy_other_expenses 自动跳过 ref_type="ledger_sync"，彻底杜绝循环迁移。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date as _date
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .database import (
    DEFAULT_WAREHOUSE_KEY,
    current_warehouse_name,
    get_sessionmaker,
    get_warehouses,
    key_exists,
)
from .models import LedgerEntry, OtherExpense, Product, StockMovement

LEDGER_SYNC_REF = "ledger_sync"
LEDGER_COST_REF = "ledger_cost"
HQ_KEY = "hq"


def _safe_wh(wh_key: str) -> tuple[str, str]:
    k = (wh_key or "").strip()
    if not k or k == HQ_KEY or not key_exists(k):
        return HQ_KEY, HQ_KEY
    return "warehouse", k


# ---------------- 方向 A：旧业务单据 -> 中央管理账（幂等 upsert / 删除） ----------------

def upsert_synced_ledger_entry(
    sync_key: str,
    *,
    date: str,
    direction: str,
    nature: str,
    category: str,
    amount: float,
    warehouse_key: str,
    fee: float = 0.0,
    settle_month: str = "",
    amort_start_month: str = "",
    amort_end_month: str = "",
    ref_product_name: str = "",
    counterparty: str = "",
    remark: str = "",
    operator: str = "",
    legacy_wh_key: str = "",
    legacy_oe_id: int | None = None,
    only_if_exists: bool = False,
    attachments_json: str = "[]",
) -> int | None:
    """按 sync_key 幂等写入或更新中央管理账；amount <= 0 时自动清理旧同步行。"""
    sk = (sync_key or "").strip()[:128]
    if not sk:
        return None
    amt = round(float(amount or 0.0), 2)
    if amt <= 0:
        delete_synced_ledger_entries([sk])
        return None

    scope_type, wh_key = _safe_wh(warehouse_key)
    day = (date or "").strip()[:10] or _date.today().isoformat()
    cat = (category or "其他费用").strip()[:64] or "其他费用"
    dir_clean = "income" if direction == "income" else "expense"
    fee_clean = 0.0 if dir_clean == "income" else round(max(0.0, float(fee or 0.0)), 2)

    try:
        with get_sessionmaker(DEFAULT_WAREHOUSE_KEY)() as cdb:
            row = cdb.execute(
                select(LedgerEntry).where(LedgerEntry.sync_key == sk).limit(1)
            ).scalar_one_or_none()
            if not row:
                if only_if_exists:
                    return None
                row = LedgerEntry(
                    date=day,
                    direction=dir_clean,
                    nature=nature,
                    category=cat,
                    amount=amt,
                    fee=fee_clean,
                    scope_type=scope_type,
                    warehouse_key=wh_key,
                    amort_start_month=amort_start_month or "",
                    amort_end_month=amort_end_month or "",
                    settle_month=settle_month or "",
                    pay_status="paid",
                    paid_at=day,
                    ref_product_name=(ref_product_name or "")[:128],
                    counterparty=(counterparty or "")[:128],
                    remark=(remark or "")[:500],
                    attachments_json=attachments_json or "[]",
                    source="auto_sync",
                    sync_key=sk,
                    legacy_wh_key=legacy_wh_key or "",
                    legacy_oe_id=legacy_oe_id,
                    operator=(operator or "")[:32],
                )
                cdb.add(row)
                cdb.flush()
            else:
                row.date = day
                row.direction = dir_clean
                row.nature = nature
                row.category = cat
                row.amount = amt
                row.fee = fee_clean
                row.scope_type = scope_type
                row.warehouse_key = wh_key
                row.amort_start_month = amort_start_month or ""
                row.amort_end_month = amort_end_month or ""
                row.settle_month = settle_month or ""
                row.pay_status = "paid"
                row.paid_at = day
                row.ref_product_name = (ref_product_name or "")[:128]
                row.counterparty = (counterparty or "")[:128]
                row.remark = (remark or "")[:500]
                if attachments_json and attachments_json != "[]":
                    row.attachments_json = attachments_json
                if legacy_wh_key:
                    row.legacy_wh_key = legacy_wh_key
                if legacy_oe_id is not None:
                    row.legacy_oe_id = legacy_oe_id
                if operator:
                    row.operator = operator[:32]
                row.updated_at = datetime.now()
            cdb.commit()
            return row.id
    except Exception as exc:
        print(f"[ledger_sync] upsert {sk} 失败（已忽略，不影响主单据）: {exc}")
        return None


def delete_synced_ledger_entries(sync_keys: list[str] | None = None, *, prefix: str = "") -> int:
    """按精确 sync_key 列表或前缀删除中央管理账中自动同步的记录。"""
    keys = [str(k).strip() for k in (sync_keys or []) if str(k or "").strip()]
    pref = (prefix or "").strip()
    if not keys and not pref:
        return 0
    try:
        with get_sessionmaker(DEFAULT_WAREHOUSE_KEY)() as cdb:
            q = select(LedgerEntry)
            if keys and pref:
                q = q.where((LedgerEntry.sync_key.in_(keys)) | (LedgerEntry.sync_key.like(f"{pref}%")))
            elif keys:
                q = q.where(LedgerEntry.sync_key.in_(keys))
            else:
                q = q.where(LedgerEntry.sync_key.like(f"{pref}%"))
            rows = list(cdb.execute(q).scalars())
            if not rows:
                return 0
            for r in rows:
                cdb.delete(r)
            cdb.commit()
            return len(rows)
    except Exception as exc:
        print(f"[ledger_sync] delete 失败（已忽略）: {exc}")
        return 0


def sync_inbound_to_ledger(
    wh_key: str,
    info: dict,
    operator: str = "",
    *,
    only_if_exists: bool = False,
    category_override: str = "",
    pay_date_override: str = "",
) -> int | None:
    """同步单张入库单（已付/部分付款）到中央管理账 goods_purchase；未付款时自动移除旧同步行。"""
    rid = info.get("id")
    if not rid:
        return None
    sk = f"inbound:{wh_key}:{rid}"
    if info.get("is_return"):
        return None

    status = str(info.get("pay_status") or "paid").strip()
    due = round(float(info.get("due_amount") or 0.0), 2)
    paid_amt = round(float(info.get("paid_amount") or 0.0), 2)
    if status == "paid":
        eff_amt = due
    elif status == "partial":
        eff_amt = min(paid_amt, due) if due > 0 else paid_amt
    else:
        eff_amt = 0.0

    if eff_amt <= 0:
        delete_synced_ledger_entries([sk])
        return None

    prod_cat = str(info.get("product_category") or "").strip()
    prod_name = str(info.get("product_name") or "").strip()
    qty_base = float(info.get("quantity_base") or 0.0)
    if category_override:
        cat = category_override
    elif prod_cat in ("包材", "pack"):
        cat = "包材采购"
    elif qty_base <= 0:
        cat = "进货大车运费"
    else:
        cat = "采货货款"

    code = str(info.get("code") or f"#{rid}").strip()
    rmk_raw = str(info.get("remark") or "").strip().splitlines()[0] if str(info.get("remark") or "").strip() else ""
    tag = "（部分付款）" if status == "partial" else ""
    remark = f"[{code}] {prod_name}{tag} {rmk_raw}".strip()
    day = (pay_date_override or info.get("date") or _date.today().isoformat()).strip()[:10]

    return upsert_synced_ledger_entry(
        sk,
        date=day,
        direction="expense",
        nature="goods_purchase",
        category=cat,
        amount=eff_amt,
        warehouse_key=wh_key,
        fee=0.0,
        ref_product_name=prod_name,
        counterparty=str(info.get("supplier") or "").strip(),
        remark=remark,
        operator=operator or str(info.get("operator") or ""),
        only_if_exists=only_if_exists,
    )


def dropship_batch_sync_key(wh_key: str, kind: str, ids: list[int]) -> str:
    norm = ",".join(str(x) for x in sorted(set(int(i) for i in ids)))
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]
    return f"{kind}_batch:{wh_key}:{digest}"


def sync_dropship_to_ledger(
    wh_key: str,
    sync_key: str,
    *,
    amount: float,
    date: str,
    remark: str,
    operator: str,
    paid: bool,
    attachments_json: str = "[]",
) -> int | None:
    """同步代发结清到中央管理账 goods_purchase（代发结款）；撤销支付时删除对应同步行。"""
    if not paid or round(float(amount or 0.0), 2) <= 0:
        delete_synced_ledger_entries([sync_key])
        return None
    return upsert_synced_ledger_entry(
        sync_key,
        date=date or _date.today().isoformat(),
        direction="expense",
        nature="goods_purchase",
        category="代发结款",
        amount=amount,
        warehouse_key=wh_key,
        remark=remark,
        operator=operator,
        attachments_json=attachments_json,
    )


def _format_dropship_bills_remark(bills_map: dict[str, dict]) -> str:
    """根据代发账单明细映射生成可读备注（单笔 vs 批量）。"""
    if len(bills_map) == 1:
        b = next(iter(bills_map.values()))
        pname = (b.get("product_name") or "").strip() or "代发账单"
        spec = (b.get("spec") or "").strip()
        day = (b.get("date") or "").strip()
        return f"代发结清：{pname}{(' · ' + spec) if spec else ''}{f' ({day})' if day else ''}"[:500]
    uniq = list(dict.fromkeys(
        (v.get("product_name") or "").strip()
        for v in bills_map.values()
        if (v.get("product_name") or "").strip()
    ))
    head = f"{uniq[0]} 等 {len(uniq)} 款" if len(uniq) > 1 else (uniq[0] if uniq else "代发账单")
    return f"批量代发结清：{head}（共 {len(bills_map)} 笔）"[:500]


def rollback_dropship_bills_from_ledger(
    wh_key: str,
    bill_ids: list[int],
    *,
    kind: str = "",
    outbound_ids: list[int] | None = None,
    raw_ids: list[int] | None = None,
) -> int:
    """精确反冲代发结清管理账记录：

    - 对带 `_sync_meta="dropship_bills"` 清单的批量/单笔记录：按 bill_id / outbound_id 精确剔除，
      剩余账单重算金额、备注与 sync_key；若全部清空则删除整条管理账；
    - 对历史遗留的旧同步键（`dropship_item_batch:` / `dropship_batch:` / `dropship_item:` / `dropship_ob:` / `dropship:`）：
      精确匹配清理，保证老数据撤销兼容且不误删无关批次。
    返回实际删除或更新的管理账条数（失败或无匹配返回 0）。
    """
    revoke_set = {int(bid) for bid in (bill_ids or []) if bid}
    ob_set = {int(oid) for oid in (outbound_ids or []) if oid}
    raw_set = {int(rid) for rid in (raw_ids or []) if rid}
    if not revoke_set and not ob_set and not raw_set:
        return 0

    legacy_keys: set[str] = set()
    for bid in revoke_set:
        legacy_keys.add(f"dropship:{wh_key}:{bid}")
        legacy_keys.add(f"dropship_item:{wh_key}:{bid}")
    for oid in ob_set:
        legacy_keys.add(f"dropship_ob:{wh_key}:{oid}")
    if revoke_set:
        legacy_keys.add(dropship_batch_sync_key(wh_key, "dropship_item", list(revoke_set)))
        legacy_keys.add(dropship_batch_sync_key(wh_key, "dropship", list(revoke_set)))
    if ob_set:
        legacy_keys.add(dropship_batch_sync_key(wh_key, "dropship", list(ob_set)))
    if kind and raw_set:
        legacy_keys.add(dropship_batch_sync_key(wh_key, kind, list(raw_set)))

    try:
        with get_sessionmaker(DEFAULT_WAREHOUSE_KEY)() as cdb:
            rows = list(cdb.execute(
                select(LedgerEntry).where(
                    LedgerEntry.source == "auto_sync",
                    LedgerEntry.sync_key.like("dropship%"),
                    or_(
                        LedgerEntry.warehouse_key == wh_key,
                        LedgerEntry.sync_key.like(f"%:{wh_key}:%"),
                    ),
                )
            ).scalars())
            if not rows:
                return 0

            used_keys = {r.sync_key for r in rows}
            affected = 0
            for r in rows:
                meta = None
                try:
                    parsed = json.loads(r.attachments_json or "[]")
                    if (
                        isinstance(parsed, dict)
                        and parsed.get("_sync_meta") == "dropship_bills"
                        and isinstance(parsed.get("bills"), dict)
                    ):
                        meta = parsed
                except Exception:
                    meta = None

                if meta is not None:
                    bills_map = dict(meta["bills"])
                    to_remove = []
                    for k_str, v in bills_map.items():
                        try:
                            bid_int = int(k_str)
                        except (TypeError, ValueError):
                            bid_int = 0
                        ob_int = int((v or {}).get("outbound_id") or 0)
                        if (bid_int and bid_int in revoke_set) or (ob_int and ob_int in ob_set):
                            to_remove.append(k_str)
                    if not to_remove:
                        continue
                    for k_str in to_remove:
                        bills_map.pop(k_str, None)
                    affected += 1
                    used_keys.discard(r.sync_key)
                    if not bills_map:
                        cdb.delete(r)
                        continue
                    new_total = round(sum(float((v or {}).get("amount") or 0.0) for v in bills_map.values()), 2)
                    if new_total <= 0:
                        cdb.delete(r)
                        continue
                    r.amount = new_total
                    meta["bills"] = bills_map
                    r.attachments_json = json.dumps(meta, ensure_ascii=False)
                    r.remark = _format_dropship_bills_remark(bills_map)
                    rem_ids = sorted(int(k) for k in bills_map.keys())
                    if len(rem_ids) == 1:
                        new_sk = f"dropship:{wh_key}:{rem_ids[0]}"
                    else:
                        new_sk = dropship_batch_sync_key(wh_key, "dropship_item", rem_ids)
                    if new_sk not in used_keys:
                        r.sync_key = new_sk
                    used_keys.add(r.sync_key)
                    r.updated_at = datetime.now()
                elif r.sync_key in legacy_keys:
                    used_keys.discard(r.sync_key)
                    cdb.delete(r)
                    affected += 1

            if affected > 0:
                cdb.commit()
            return affected
    except Exception as exc:
        print(f"[ledger_sync] rollback dropship ({wh_key}) 失败（已忽略）: {exc}")
        return 0


def sync_dropship_bills_to_ledger(
    wh_key: str,
    kind: str,
    bills: list[dict],
    *,
    date: str,
    operator: str,
) -> int | None:
    """将一条或多条代发账单幂等同步到中央管理账（内置账单清单，支持后续任意单条/部分精确反冲）。"""
    bills_map: dict[str, dict] = {}
    ob_ids: set[int] = set()
    for b in bills or []:
        bid = int(b.get("bill_id") or 0)
        amt = round(float(b.get("amount") or 0.0), 2)
        if bid <= 0 or amt <= 0:
            continue
        oid = int(b.get("outbound_id") or 0)
        if oid > 0:
            ob_ids.add(oid)
        bills_map[str(bid)] = {
            "amount": amt,
            "product_name": (b.get("product_name") or "").strip(),
            "spec": (b.get("spec") or "").strip(),
            "outbound_id": oid,
            "date": (b.get("date") or "").strip(),
        }
    if not bills_map:
        return None

    sorted_ids = sorted(int(k) for k in bills_map.keys())
    # 先从已有的单条/批量代发管理账中剔除本次涉及的账单，彻底防止重复入账
    rollback_dropship_bills_from_ledger(
        wh_key,
        sorted_ids,
        kind=kind,
        outbound_ids=list(ob_ids) if kind == "dropship" else None,
        raw_ids=list(ob_ids) if kind == "dropship" else sorted_ids,
    )

    total_amt = round(sum(v["amount"] for v in bills_map.values()), 2)
    if len(sorted_ids) == 1:
        sk = f"dropship:{wh_key}:{sorted_ids[0]}"
    else:
        sk = dropship_batch_sync_key(wh_key, kind or "dropship_item", sorted_ids)
    rmk = _format_dropship_bills_remark(bills_map)
    meta_json = json.dumps({"_sync_meta": "dropship_bills", "bills": bills_map}, ensure_ascii=False)
    return sync_dropship_to_ledger(
        wh_key,
        sk,
        amount=total_amt,
        date=date,
        remark=rmk,
        operator=operator,
        paid=True,
        attachments_json=meta_json,
    )


def sync_pay_fee_to_ledger(
    wh_key: str,
    *,
    oe_id: int | None,
    fee: float,
    date: str,
    remark: str,
    operator: str,
) -> int | None:
    """同步待付款/代发结清产生的转账手续费到中央管理账 period_expense。"""
    amt = round(float(fee or 0.0), 2)
    if amt <= 0:
        return None
    sk = f"pay_fee:{wh_key}:{oe_id}" if oe_id else f"pay_fee:{wh_key}:{date}:{amt}"
    return upsert_synced_ledger_entry(
        sk,
        date=date or _date.today().isoformat(),
        direction="expense",
        nature="period_expense",
        category="转账手续费",
        amount=amt,
        warehouse_key=wh_key,
        remark=remark,
        operator=operator,
        legacy_wh_key=wh_key,
        legacy_oe_id=oe_id,
    )


def sync_recovery_fee_to_ledger(
    wh_key: str,
    *,
    outbound_id: int,
    outbound_code: str,
    out_fees: float,
    date: str,
    product_name: str,
    remark: str,
    operator: str,
) -> int | None:
    """同步货款回收产生的出库运费/装卸/杂费到中央管理账 period_expense。"""
    amt = round(float(out_fees or 0.0), 2)
    sk = f"recovery_fee:{wh_key}:{outbound_id}"
    if amt <= 0:
        delete_synced_ledger_entries([sk])
        return None
    return upsert_synced_ledger_entry(
        sk,
        date=date or _date.today().isoformat(),
        direction="expense",
        nature="period_expense",
        category="货款回收费用",
        amount=amt,
        warehouse_key=wh_key,
        ref_product_name=product_name,
        remark=f"[{outbound_code}] 货款回收费用 {remark}".strip(),
        operator=operator,
    )


def sync_purchase_return_to_ledger(
    wh_key: str,
    *,
    inbound_id: int,
    code: str,
    refund_amount: float,
    date: str,
    product_name: str = "",
    supplier: str = "",
    remark: str = "",
    operator: str = "",
) -> int | None:
    """同步采购退货（供应商退款）到中央管理账 defect_recovery（收入项，冲减净采货支出）。"""
    amt = round(abs(float(refund_amount or 0.0)), 2)
    sk = f"inbound_return:{wh_key}:{inbound_id}"
    if amt <= 0:
        delete_synced_ledger_entries([sk])
        return None
    rmk_first = str(remark or "").strip().splitlines()[0] if str(remark or "").strip() else ""
    return upsert_synced_ledger_entry(
        sk,
        date=date or _date.today().isoformat(),
        direction="income",
        nature="defect_recovery",
        category="采购退货退款",
        amount=amt,
        warehouse_key=wh_key,
        ref_product_name=product_name,
        counterparty=supplier,
        remark=f"[{code}] 采购退货退款 {product_name} {rmk_first}".strip(),
        operator=operator,
    )


def sync_finance_record_to_ledger(
    wh_key: str,
    rec_info: dict,
    *,
    paid: bool,
    operator: str = "",
    pay_date_override: str = "",
) -> int | None:
    """同步旧手工记账 FinanceRecord 结清到中央管理账。"""
    rid = rec_info.get("id")
    if not rid:
        return None
    sk = f"finance:{wh_key}:{rid}"
    amt = round(float(rec_info.get("amount") or 0.0), 2)
    if not paid or amt <= 0:
        delete_synced_ledger_entries([sk])
        return None
    rtype = str(rec_info.get("type") or "expense")
    is_inc = rtype == "income"
    return upsert_synced_ledger_entry(
        sk,
        date=pay_date_override or str(rec_info.get("date") or _date.today().isoformat()),
        direction="income" if is_inc else "expense",
        nature="defect_recovery" if is_inc else "period_expense",
        category=str(rec_info.get("category") or ("其他收入" if is_inc else "其他费用")),
        amount=amt,
        warehouse_key=wh_key,
        remark=str(rec_info.get("remark") or ""),
        operator=operator or str(rec_info.get("operator") or ""),
    )


def sync_other_expense_to_ledger(
    wh_key: str,
    oe_info: dict,
    *,
    operator: str = "",
    pay_date_override: str = "",
) -> list[int]:
    """把老入口（移动端/Flutter/待付款结清）写入的 OtherExpense 同步到中央管理账（不回写 other_expenses）。"""
    oe_id = oe_info.get("id")
    if not oe_id:
        return []
    # 自动生成的镜像行（含来自管理账自身的 ledger_sync）绝不再回流
    ref_type = str(oe_info.get("ref_type") or "").strip()
    if ref_type in (
        LEDGER_SYNC_REF, "inbound", "outbound",
        "inbound_fee", "inbound_fee_pending", "inbound_fee_exp", "inbound_comp",
    ):
        return []

    prefix = f"otherexp:{wh_key}:{oe_id}:"
    if str(oe_info.get("pay_status") or "paid") != "paid":
        delete_synced_ledger_entries(prefix=prefix)
        return []

    from .routers.ledger import _classify_legacy_other_expense

    dummy = OtherExpense(
        id=int(oe_id),
        category=str(oe_info.get("category") or ""),
        amount=float(oe_info.get("amount") or 0.0),
        fee=float(oe_info.get("fee") or 0.0),
        date=str(oe_info.get("date") or _date.today().isoformat()),
        remark=str(oe_info.get("remark") or ""),
        operator=operator or str(oe_info.get("operator") or ""),
        pay_status="paid",
    )
    proposals = _classify_legacy_other_expense(wh_key, dummy)
    # 先清掉超出新拆单数量的旧分片
    delete_synced_ledger_entries(prefix=prefix)
    created: list[int] = []
    override_day = (pay_date_override or "").strip()[:10]
    for idx, p in enumerate(proposals):
        eid = upsert_synced_ledger_entry(
            f"{prefix}{idx}",
            date=override_day or p["date"],
            direction=p["direction"],
            nature=p["nature"],
            category=p["category"],
            amount=p["amount"],
            warehouse_key=p["warehouse_key"],
            fee=p.get("fee", 0.0),
            settle_month=p.get("settle_month", ""),
            amort_start_month=p.get("amort_start_month", ""),
            amort_end_month=p.get("amort_end_month", ""),
            ref_product_name=p.get("ref_product_name", ""),
            remark=p.get("remark", ""),
            operator=operator or p.get("operator") or "",
            legacy_wh_key=wh_key,
            legacy_oe_id=int(oe_id),
        )
        if eid:
            created.append(eid)
    return created


# ---------------- 方向 B：中央管理账 -> 分仓「其他收支(只读)」实时镜像 ----------------

def should_mirror_ledger_to_other_expense(entry_dict: dict) -> bool:
    """仅把管理账中心手工/AI/微信新增的记录镜像到分仓 other_expenses，杜绝与旧入口循环回写。"""
    src = str(entry_dict.get("source") or "manual").strip()
    sk = str(entry_dict.get("sync_key") or "").strip()
    if src in ("migrated", "auto_sync") or sk:
        return False
    return True


def _target_mirror_wh(wh_key: str) -> str:
    k = (wh_key or "").strip()
    if k and k != HQ_KEY and key_exists(k):
        return k
    return DEFAULT_WAREHOUSE_KEY


def _all_wh_keys_for_mirror() -> list[str]:
    keys = [str(w.get("key") or "") for w in get_warehouses() if w.get("key")]
    if DEFAULT_WAREHOUSE_KEY not in keys:
        keys.insert(0, DEFAULT_WAREHOUSE_KEY)
    return keys


def mirror_ledger_to_other_expense(entry_dict: dict) -> bool:
    """把管理账记录实时镜像到目标分仓 other_expenses（ref_type='ledger_sync', ref_id=entry.id）。"""
    if not should_mirror_ledger_to_other_expense(entry_dict):
        return False
    entry_id = int(entry_dict.get("id") or 0)
    if entry_id <= 0:
        return False

    target_wh = _target_mirror_wh(str(entry_dict.get("warehouse_key") or ""))
    direction = str(entry_dict.get("direction") or "expense")
    amt_abs = round(abs(float(entry_dict.get("amount") or 0.0)), 2)
    signed_amt = -amt_abs if direction == "income" else amt_abs
    fee = 0.0 if direction == "income" else round(max(0.0, float(entry_dict.get("fee") or 0.0)), 2)
    cat = (str(entry_dict.get("category") or "").strip() or "其他费用")[:32]
    nat_lbl = str(entry_dict.get("nature_label") or "").strip()
    is_hq = str(entry_dict.get("warehouse_key") or "") == HQ_KEY
    parts = []
    if is_hq:
        parts.append("[公司总部]")
    if nat_lbl:
        parts.append(f"[{nat_lbl}]")
    if entry_dict.get("ref_product_name"):
        parts.append(f"品名:{entry_dict['ref_product_name']}")
    if entry_dict.get("remark"):
        parts.append(str(entry_dict["remark"]).strip())
    remark = " ".join(parts)[:255]
    day = str(entry_dict.get("date") or _date.today().isoformat())[:10]
    pay_status = "unpaid" if str(entry_dict.get("pay_status") or "paid") == "unpaid" else "paid"
    paid_at = day if pay_status == "paid" else ""
    operator = str(entry_dict.get("operator") or "")[:32]

    try:
        # 若此前归属别的分仓，先清理旧分仓上的镜像行
        for wk in _all_wh_keys_for_mirror():
            if wk == target_wh:
                continue
            try:
                with get_sessionmaker(wk)() as wdb:
                    stale = list(
                        wdb.execute(
                            select(OtherExpense).where(
                                OtherExpense.ref_type == LEDGER_SYNC_REF,
                                OtherExpense.ref_id == entry_id,
                            )
                        ).scalars()
                    )
                    if stale:
                        for s in stale:
                            wdb.delete(s)
                        wdb.commit()
            except Exception:
                continue

        with get_sessionmaker(target_wh)() as tdb:
            row = tdb.execute(
                select(OtherExpense).where(
                    OtherExpense.ref_type == LEDGER_SYNC_REF,
                    OtherExpense.ref_id == entry_id,
                ).limit(1)
            ).scalar_one_or_none()
            if not row:
                row = OtherExpense(
                    category=cat,
                    amount=signed_amt,
                    fee=fee,
                    date=day,
                    remark=remark,
                    operator=operator,
                    pay_status=pay_status,
                    paid_at=paid_at,
                    ref_type=LEDGER_SYNC_REF,
                    ref_id=entry_id,
                )
                tdb.add(row)
            else:
                row.category = cat
                row.amount = signed_amt
                row.fee = fee
                row.date = day
                row.remark = remark
                row.operator = operator
                row.pay_status = pay_status
                row.paid_at = paid_at
            tdb.commit()
        return True
    except Exception as exc:
        print(f"[ledger_sync] mirror ledger #{entry_id} -> {target_wh} 失败（已忽略）: {exc}")
        return False


def delete_ledger_mirror_other_expense(entry_id: int) -> int:
    """删除管理账记录时，级联清理各分仓 other_expenses 里的镜像行。"""
    if not entry_id:
        return 0
    removed = 0
    for wk in _all_wh_keys_for_mirror():
        try:
            with get_sessionmaker(wk)() as wdb:
                rows = list(
                    wdb.execute(
                        select(OtherExpense).where(
                            OtherExpense.ref_type == LEDGER_SYNC_REF,
                            OtherExpense.ref_id == int(entry_id),
                        )
                    ).scalars()
                )
                if rows:
                    for r in rows:
                        wdb.delete(r)
                    wdb.commit()
                    removed += len(rows)
        except Exception:
            continue
    return removed


# ---------------- 方向 C：管理账采购单价 -> 分仓商品成本联动（不动库存数量，可编辑/删除回退） ----------------

def _is_purchasable_product(p: Product) -> tuple[bool, bool]:
    """返回 (是否支持采购成本同步, 是否代发订单商品)。排除停用与人工/快递服务项。"""
    if not p or p.is_active is False:
        return False, False
    cat = (p.category or "").strip()
    if cat in ("人工", "快递"):
        return False, False
    ptype = (p.product_type or "stock").strip()
    if ptype == "stock":
        return True, False
    # 订单商品：仅代发商品（无 stock_links 且无 stock_product_id）才直接维护 unit_cost
    links = p.stock_links or []
    is_dropship = (not links) and (not p.stock_product_id)
    return is_dropship, is_dropship


def _unit_factor_for_product(p: Product, unit: str) -> tuple[float, str]:
    """把输入单位（兼容 kg/公斤/斤/g/克）折算为商品基础单位换算系数，返回 (factor, resolved_unit)。"""
    conv = dict(p.conversions or {})
    bu = (p.base_unit or "").strip()
    du = (p.default_unit or bu or "件").strip()
    if bu and bu not in conv:
        conv[bu] = 1.0
    if du and du not in conv:
        conv[du] = float(conv.get(du) or 1.0) or 1.0

    u = (unit or "").strip() or du
    if u in conv and float(conv[u] or 0) > 0:
        return float(conv[u]), u

    alias_map = {"kg": "公斤", "KG": "公斤", "Kg": "公斤", "千克": "公斤", "g": "克", "G": "克"}
    u_norm = alias_map.get(u, u)
    if u_norm in conv and float(conv[u_norm] or 0) > 0:
        return float(conv[u_norm]), u_norm

    # 重量单位智能推导：支持 斤 <-> 公斤 <-> 克
    weight_to_g = {"克": 1.0, "g": 1.0, "斤": 500.0, "公斤": 1000.0, "千克": 1000.0, "kg": 1000.0}
    if u_norm in weight_to_g:
        for k, v in conv.items():
            kn = alias_map.get(k, k)
            if kn in weight_to_g and float(v or 0) > 0:
                return round(float(v) * (weight_to_g[u_norm] / weight_to_g[kn]), 6), u_norm

    return float(conv.get(du) or 1.0) or 1.0, du


def _product_to_ledger_item(p: Product, wh_key: str, wh_name: str, is_dropship: bool) -> dict:
    du = (p.default_unit or p.base_unit or "件").strip()
    conv = dict(p.conversions or {})
    if p.base_unit and p.base_unit not in conv:
        conv[p.base_unit] = 1.0
    f_du, _ = _unit_factor_for_product(p, du)
    cur_base = (
        float(p.unit_cost or 0.0)
        if is_dropship
        else (float(p.avg_cost or 0.0) if float(p.avg_cost or 0.0) > 0 else float(p.unit_cost or 0.0))
    )
    return {
        "id": p.id,
        "warehouse_key": wh_key,
        "warehouse_name": wh_name,
        "name": p.name,
        "category": p.category or "",
        "product_type": p.product_type or "stock",
        "is_dropship": is_dropship,
        "base_unit": p.base_unit or "",
        "default_unit": du,
        "conversions": conv,
        "current_cost_base": round(cur_base, 6),
        "current_cost_du": round(cur_base * f_du, 4),
    }


def list_products_for_ledger(warehouse_key: str = "") -> list[dict]:
    """查询指定分仓（或全部分仓）可供管理账关联并同步成本的商品列表。"""
    wk = (warehouse_key or "").strip()
    whs = get_warehouses()
    if wk and wk != HQ_KEY and key_exists(wk):
        targets = [{"key": wk, "name": current_warehouse_name(wk)}]
    else:
        targets = [{"key": w["key"], "name": w.get("name") or w["key"]} for w in whs if w.get("key")]
        if not targets:
            targets = [{"key": DEFAULT_WAREHOUSE_KEY, "name": current_warehouse_name(DEFAULT_WAREHOUSE_KEY)}]

    out: list[dict] = []
    for t in targets:
        k, nm = t["key"], t["name"]
        try:
            with get_sessionmaker(k)() as wdb:
                rows = list(wdb.execute(select(Product).order_by(Product.name)).scalars())
                for p in rows:
                    ok, is_ds = _is_purchasable_product(p)
                    if ok:
                        out.append(_product_to_ledger_item(p, k, nm, is_ds))
        except Exception:
            continue
    out.sort(key=lambda x: (x["warehouse_key"], 0 if x["product_type"] == "stock" else 1, x["name"]))
    return out


def match_product_for_ledger(query: str, warehouse_key: str = "") -> dict | None:
    """按品名或口语文本智能匹配分仓商品（优先目标仓，其次全仓；精确优先于最长包含）。"""
    q = (query or "").strip()
    if not q:
        return None
    q_low = q.lower()

    def _pick(cands: list[dict]) -> dict | None:
        if not cands:
            return None
        for p in cands:
            if (p["name"] or "").strip().lower() == q_low:
                return p
        # 文本包含商品名（取最长商品名，避免「纸箱」抢了「10号纸箱」）
        contained = [p for p in cands if len((p["name"] or "").strip()) >= 2 and p["name"].strip().lower() in q_low]
        if contained:
            contained.sort(key=lambda x: (-len(x["name"].strip()), 0 if x["product_type"] == "stock" else 1))
            return contained[0]
        # 商品名包含查询词（仅当查询词本身足够短且具体，如用户输入「彩椒」匹配「红彩椒」）
        if 2 <= len(q_low) <= 12:
            super_matches = [p for p in cands if q_low in (p["name"] or "").strip().lower()]
            if super_matches:
                super_matches.sort(key=lambda x: (len(x["name"].strip()), 0 if x["product_type"] == "stock" else 1))
                return super_matches[0]
        return None

    wk = (warehouse_key or "").strip()
    if wk and wk != HQ_KEY and key_exists(wk):
        hit = _pick(list_products_for_ledger(wk))
        if hit:
            return hit
    return _pick(list_products_for_ledger(""))


def _invalidate_open_cost_cache() -> None:
    try:
        from .routers import open_api
        open_api.invalidate_cache()
    except Exception:
        pass


def rollback_ledger_product_cost(entry_id: int) -> int:
    """回退某条管理账写入的商品成本锚点（编辑/删除管理账前先调用，保证完全幂等可逆）。"""
    if not entry_id:
        return 0
    from .services import recompute_product

    removed = 0
    for wk in _all_wh_keys_for_mirror():
        try:
            with get_sessionmaker(wk)() as wdb:
                rows = list(
                    wdb.execute(
                        select(StockMovement).where(
                            StockMovement.ref_type == LEDGER_COST_REF,
                            StockMovement.ref_id == int(entry_id),
                        )
                    ).scalars()
                )
                if not rows:
                    continue
                affected_pids: set[int] = set()
                for m in rows:
                    affected_pids.add(m.product_id)
                    if m.move_type == "ucost" and m.amount:
                        p = wdb.get(Product, m.product_id)
                        if p:
                            p.unit_cost = max(round(float(p.unit_cost or 0.0) - float(m.amount or 0.0), 6), 0.0)
                    wdb.delete(m)
                wdb.flush()
                for pid in affected_pids:
                    p = wdb.get(Product, pid)
                    if p:
                        recompute_product(wdb, pid)
                wdb.commit()
                removed += len(rows)
        except Exception as exc:
            print(f"[ledger_sync] rollback cost #{entry_id} ({wk}) 失败（已忽略）: {exc}")
            continue
    if removed:
        _invalidate_open_cost_cache()
    return removed


def sync_ledger_product_cost(entry_dict: dict) -> dict | None:
    """将管理账（goods_purchase）中的采购单价同步更新到目标商品成本（不动库存数量，不影响历史出库）。"""
    entry_id = int(entry_dict.get("id") or 0)
    if entry_id <= 0:
        return None
    # 先清理该条管理账此前生成的成本锚点，确保编辑/改品/取消勾选完全幂等
    rollback_ledger_product_cost(entry_id)

    if not entry_dict.get("sync_product_cost"):
        return None
    if str(entry_dict.get("nature") or "") != "goods_purchase":
        return None
    unit_price = float(entry_dict.get("unit_price") or 0.0)
    if unit_price <= 0:
        return None

    wh_key = str(entry_dict.get("warehouse_key") or "").strip()
    pid = int(entry_dict.get("ref_product_id") or 0)
    pname = str(entry_dict.get("ref_product_name") or "").strip()
    if (not wh_key or wh_key == HQ_KEY or not key_exists(wh_key) or pid <= 0) and pname:
        matched = match_product_for_ledger(pname, wh_key)
        if matched:
            wh_key = matched["warehouse_key"]
            pid = int(matched["id"])
    if not wh_key or wh_key == HQ_KEY or not key_exists(wh_key) or pid <= 0:
        return None

    from .services import recompute_product

    day = str(entry_dict.get("date") or _date.today().isoformat())[:10]
    operator = str(entry_dict.get("operator") or "")[:32]
    in_unit = str(entry_dict.get("unit") or "").strip()

    try:
        with get_sessionmaker(wh_key)() as wdb:
            p = wdb.get(Product, pid)
            ok, is_dropship = _is_purchasable_product(p)
            if not ok or not p:
                return None

            du = (p.default_unit or p.base_unit or "件").strip()
            f_u, resolved_u = _unit_factor_for_product(p, in_unit or du)
            f_du, _ = _unit_factor_for_product(p, du)
            new_cost_base = round(unit_price / f_u, 6)
            if new_cost_base <= 0:
                return None

            old_cost_base = (
                float(p.unit_cost or 0.0)
                if is_dropship
                else (float(p.avg_cost or 0.0) if float(p.avg_cost or 0.0) > 0 else float(p.unit_cost or 0.0))
            )
            old_cost_du = round(old_cost_base * f_du, 4)
            new_cost_du = round(new_cost_base * f_du, 4)

            if is_dropship:
                delta = round(new_cost_base - float(p.unit_cost or 0.0), 6)
                p.unit_cost = new_cost_base
                wdb.add(StockMovement(
                    product_id=p.id,
                    move_type="ucost",
                    quantity_base=0.0,
                    amount=delta,
                    ref_type=LEDGER_COST_REF,
                    ref_id=entry_id,
                    date=day,
                    operator=operator,
                    remark=f"管理账 #{entry_id} 更新代发成本 ¥{unit_price:g}/{resolved_u}"[:250],
                ))
            else:
                wdb.add(StockMovement(
                    product_id=p.id,
                    move_type="cost_set",
                    quantity_base=0.0,
                    amount=new_cost_base,
                    ref_type=LEDGER_COST_REF,
                    ref_id=entry_id,
                    date=day,
                    operator=operator,
                    remark=f"管理账 #{entry_id} 更新商品成本 ¥{unit_price:g}/{resolved_u}"[:250],
                ))
                # 仅当不会回溯改写历史无入库出库成本时，同步刷新参考成本 unit_cost
                has_prior_in = wdb.execute(
                    select(StockMovement.id).where(
                        StockMovement.product_id == p.id,
                        StockMovement.move_type == "in",
                        StockMovement.quantity_base > 0,
                    ).limit(1)
                ).first() is not None
                has_prior_out = wdb.execute(
                    select(StockMovement.id).where(
                        StockMovement.product_id == p.id,
                        StockMovement.move_type.in_(["out", "pack_out"]),
                        StockMovement.date < day,
                    ).limit(1)
                ).first() is not None
                if has_prior_in or not has_prior_out:
                    uc_delta = round(new_cost_base - float(p.unit_cost or 0.0), 6)
                    if abs(uc_delta) > 1e-9:
                        p.unit_cost = new_cost_base
                        wdb.add(StockMovement(
                            product_id=p.id,
                            move_type="ucost",
                            quantity_base=0.0,
                            amount=uc_delta,
                            ref_type=LEDGER_COST_REF,
                            ref_id=entry_id,
                            date=day,
                            operator=operator,
                            remark=f"管理账 #{entry_id} 同步参考成本 ¥{unit_price:g}/{resolved_u}"[:250],
                        ))
                wdb.flush()
                recompute_product(wdb, p.id)

            wdb.commit()
            _invalidate_open_cost_cache()
            return {
                "updated": True,
                "product_id": p.id,
                "product_name": p.name,
                "warehouse_key": wh_key,
                "warehouse_name": current_warehouse_name(wh_key),
                "old_cost_du": old_cost_du,
                "new_cost_du": new_cost_du,
                "unit": du,
            }
    except Exception as exc:
        print(f"[ledger_sync] sync cost #{entry_id} -> {wh_key}:{pid} 失败（已忽略）: {exc}")
        return None
