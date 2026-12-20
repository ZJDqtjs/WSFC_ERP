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
from datetime import date as _date
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .database import (
    DEFAULT_WAREHOUSE_KEY,
    get_sessionmaker,
    get_warehouses,
    key_exists,
)
from .models import LedgerEntry, OtherExpense

LEDGER_SYNC_REF = "ledger_sync"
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
                    attachments_json="[]",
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
    for idx, p in enumerate(proposals):
        eid = upsert_synced_ledger_entry(
            f"{prefix}{idx}",
            date=p["date"],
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
