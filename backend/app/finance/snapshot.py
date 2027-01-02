"""财务日粒度独立快照库（backend/data/finance_snapshot.db）。

参考 backend/app/routers/open_api.py 已在线上验证成功的独立日粒度快照架构：
1. 三张业务日粒度快照表（均采用 WITHOUT ROWID 复合主键，直接覆盖按仓/按日/按月/任意区间聚合）：
   - op_day    : 经营日汇总（收入/成本/刷单/关联结算/入仓/采购/费用）
   - basis_day : 业务来源日汇总（销售行/入仓送货/库存流水，供默认「口径总览」秒开）
   - cash_day  : 资金日汇总（11 个原始现金分量，按实际收付款日，支持期初累计 + 本期）
2. 一张指纹状态表 sync_state(wh, domain, d, rule_ver, fp, row_n, built_at) + meta。
3. 零陈旧风险保证：
   - cache.invalidate_finance() 写后自动调用 mark_warehouse_dirty(wh) 并唤醒后台同步线程；
   - 按分仓监听 PRAGMA data_version + 按日依赖指纹对比 sync_state.fp，仅重建变更日期；
   - 请求读取时，若分仓有脏标记/data_version 变动或含当天，先轻量增量刷新变更日再读快照；
   - 任何异常或冷启动未就绪时透明返回 None，无缝回退实时 SQL 聚合（绝不阻塞或报错）。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from datetime import date as _date
from pathlib import Path
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from ..brush import BRUSH_WAREHOUSES, brush_adjust_sql
from ..database import DATA_DIR, get_sessionmaker, get_warehouses
from ..models import (
    DropshipBill,
    FinanceRecord,
    Inbound,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    StockMovement,
    WarehouseIn,
)
from ..services import AD_PREPAID_CATEGORY, INBOUND_FEE_PENDING_REF, INBOUND_FEE_REF
from .operating import pack_cost_category_of

SNAPSHOT_PATH = Path(DATA_DIR) / "finance_snapshot.db"
FINANCE_SNAPSHOT_ENABLED = os.getenv("FINANCE_SNAPSHOT_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off",
)
RULE_VERSION = 1

_SYNC_START_DELAY_S = 8.0
_SYNC_INTERVAL_S = 60.0

_LOCK = threading.Lock()
_SYNC_LOCK = threading.Lock()
_WAKE_EVENT = threading.Event()
_STOP_EVENT = threading.Event()
_THREAD_STARTED = False
_THREAD: threading.Thread | None = None

# 分仓内存级脏标记（按领域独立追踪 op/basis/cash，刷新单领域绝不误清其他领域脏标记）与 data_version 监视
_ALL_DOMAINS = ("op", "basis", "cash")
_DIRTY_DOMAINS: dict[str, set[str]] = {}
_DIRTY_WH = _DIRTY_DOMAINS  # 兼容旧引用（list() 得脏仓列表，clear() 同步清空）
_LAST_DV: dict[str, int] = {}
_CHECK_CONNS: dict[str, sqlite3.Connection] = {}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS op_day (
    wh          TEXT NOT NULL,
    d           TEXT NOT NULL,
    orders      INTEGER NOT NULL DEFAULT 0,
    returns_n   INTEGER NOT NULL DEFAULT 0,
    inbounds    INTEGER NOT NULL DEFAULT 0,
    ob_sales    REAL NOT NULL DEFAULT 0,
    settle      REAL NOT NULL DEFAULT 0,
    ob_cogs     REAL NOT NULL DEFAULT 0,
    brush_adj   REAL NOT NULL DEFAULT 0,
    brush_input REAL NOT NULL DEFAULT 0,
    brush_fee   REAL NOT NULL DEFAULT 0,
    labor       REAL NOT NULL DEFAULT 0,
    material    REAL NOT NULL DEFAULT 0,
    express     REAL NOT NULL DEFAULT 0,
    pack_other  REAL NOT NULL DEFAULT 0,
    wi_n        INTEGER NOT NULL DEFAULT 0,
    wi_qty      REAL NOT NULL DEFAULT 0,
    wi_rev      REAL NOT NULL DEFAULT 0,
    wi_goods    REAL NOT NULL DEFAULT 0,
    wi_freight  REAL NOT NULL DEFAULT 0,
    wi_pack     REAL NOT NULL DEFAULT 0,
    wi_fixed    REAL NOT NULL DEFAULT 0,
    purchase    REAL NOT NULL DEFAULT 0,
    fin_exp     REAL NOT NULL DEFAULT 0,
    other_raw   REAL NOT NULL DEFAULT 0,
    ad_prepay   REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (wh, d)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS basis_day (
    wh       TEXT NOT NULL,
    d        TEXT NOT NULL,
    kind     TEXT NOT NULL,
    source   TEXT NOT NULL,
    payment  TEXT NOT NULL,
    linked   INTEGER NOT NULL,
    n        INTEGER NOT NULL DEFAULT 0,
    net      REAL NOT NULL DEFAULT 0,
    gross    REAL NOT NULL DEFAULT 0,
    goods    REAL NOT NULL DEFAULT 0,
    freight  REAL NOT NULL DEFAULT 0,
    pack     REAL NOT NULL DEFAULT 0,
    fixed    REAL NOT NULL DEFAULT 0,
    move_amt REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (wh, d, kind, source, payment, linked)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS cash_day (
    wh             TEXT NOT NULL,
    d              TEXT NOT NULL,
    sales          REAL NOT NULL DEFAULT 0,
    refunds        REAL NOT NULL DEFAULT 0,
    warehouse_in   REAL NOT NULL DEFAULT 0,
    purchase       REAL NOT NULL DEFAULT 0,
    dropship       REAL NOT NULL DEFAULT 0,
    manual_oe      REAL NOT NULL DEFAULT 0,
    ad_prepay      REAL NOT NULL DEFAULT 0,
    comp           REAL NOT NULL DEFAULT 0,
    manual_income  REAL NOT NULL DEFAULT 0,
    manual_expense REAL NOT NULL DEFAULT 0,
    pack_fee       REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (wh, d)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS sync_state (
    wh       TEXT NOT NULL,
    domain   TEXT NOT NULL,
    d        TEXT NOT NULL,
    rule_ver INTEGER NOT NULL,
    fp       TEXT NOT NULL,
    row_n    INTEGER NOT NULL,
    built_at INTEGER NOT NULL,
    PRIMARY KEY (wh, domain, d)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS sync_by_day ON sync_state(domain, d, wh);
"""

_OP_COLS = (
    "wh, d, orders, returns_n, inbounds, ob_sales, settle, ob_cogs, brush_adj, "
    "brush_input, brush_fee, labor, material, express, pack_other, "
    "wi_n, wi_qty, wi_rev, wi_goods, wi_freight, wi_pack, wi_fixed, "
    "purchase, fin_exp, other_raw, ad_prepay"
)
_BASIS_COLS = "wh, d, kind, source, payment, linked, n, net, gross, goods, freight, pack, fixed, move_amt"
_CASH_COLS = (
    "wh, d, sales, refunds, warehouse_in, purchase, dropship, "
    "manual_oe, ad_prepay, comp, manual_income, manual_expense, pack_fee"
)


def _conn(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path or SNAPSHOT_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=30.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def init_snapshot_db(path: Path | None = None) -> None:
    con = _conn(path)
    try:
        con.executescript(_SCHEMA_SQL)
        con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('rule_ver', ?)", (str(RULE_VERSION),))
        con.commit()
    finally:
        con.close()


def snapshot_ready(wh_key: str = "") -> bool:
    if not FINANCE_SNAPSHOT_ENABLED:
        return False
    if not SNAPSHOT_PATH.exists():
        return False
    try:
        con = _conn()
        try:
            row = con.execute("SELECT value FROM meta WHERE key='ready_all'").fetchone()
            if row and row[0] == "1":
                return True
            if wh_key and wh_key != "all":
                wrow = con.execute("SELECT value FROM meta WHERE key=?", (f"ready:{wh_key}",)).fetchone()
                return bool(wrow and wrow[0] == "1")
            return False
        finally:
            con.close()
    except Exception:
        return False


def _wh_db_file(wh_key: str) -> Path | None:
    try:
        eng = get_sessionmaker(wh_key)().get_bind()
        url = str(getattr(eng, "url", "") or "")
        if url.startswith("sqlite:///"):
            p = Path(url[len("sqlite:///"):])
            return p if p.exists() else None
    except Exception:
        return None
    return None


def _source_data_version_changed(wh_key: str, domain: str = "") -> bool:
    """用每仓独立只读监视连接检查 PRAGMA data_version，并按领域独立核对脏标记。"""
    with _LOCK:
        dirty_set = _DIRTY_DOMAINS.get(wh_key)
        if dirty_set:
            if not domain or domain in dirty_set:
                return True
    p = _wh_db_file(wh_key)
    if p is None:
        return True
    try:
        with _LOCK:
            chk = _CHECK_CONNS.get(wh_key)
            if chk is None:
                chk = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False, timeout=5.0)
                _CHECK_CONNS[wh_key] = chk
            row = chk.execute("PRAGMA data_version").fetchone()
            dv = int(row[0]) if row else 0
            prev = _LAST_DV.get(wh_key)
            if prev is None:
                _LAST_DV[wh_key] = dv
                return False
            if dv != prev:
                _LAST_DV[wh_key] = dv
                _DIRTY_DOMAINS.setdefault(wh_key, set()).update(_ALL_DOMAINS)
                return True
            return False
    except Exception:
        return True


def mark_warehouse_dirty(warehouse_key: str = "all", domains: tuple[str, ...] | None = None) -> None:
    """财务写入提交后调用：按领域标记分仓脏数据并唤醒后台同步线程。"""
    wk = (warehouse_key or "all").strip() or "all"
    doms = tuple(d for d in (domains or _ALL_DOMAINS) if d in _ALL_DOMAINS) or _ALL_DOMAINS
    with _LOCK:
        if wk in ("all", "hq", ""):
            for w in get_warehouses():
                k = str(w.get("key") or "")
                if k:
                    _DIRTY_DOMAINS.setdefault(k, set()).update(doms)
        else:
            _DIRTY_DOMAINS.setdefault(wk, set()).update(doms)
    _WAKE_EVENT.set()


def wake_snapshot_sync() -> None:
    _WAKE_EVENT.set()


# ---------------- 按日指纹（每表 1 次轻量 GROUP BY date） ----------------

def _h(parts: list[str]) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _fp_merge(acc: dict[str, list[str]], d: str, tag: str, *vals: Any) -> None:
    ds = str(d or "")[:10]
    if len(ds) != 10:
        return
    acc.setdefault(ds, []).append(f"{tag}:{','.join(str(round(float(v), 4) if isinstance(v, float) else (v or 0)) for v in vals)}")


def _day_fingerprints(db: Session, domain: str) -> dict[str, str]:
    acc: dict[str, list[str]] = {}
    if domain in ("op", "basis"):
        for d, n, mx, s1, s2, s3, ps in db.execute(
            select(
                Outbound.date,
                func.count(),
                func.coalesce(func.max(Outbound.id), 0),
                func.coalesce(func.sum(Outbound.total_amount), 0.0),
                func.coalesce(func.sum(Outbound.total_cogs), 0.0),
                func.coalesce(func.sum(func.coalesce(Outbound.settle_income, 0.0)), 0.0),
                func.coalesce(func.sum(case((func.coalesce(Outbound.pay_status, "paid") == "unpaid", 1), else_=0)), 0),
            ).group_by(Outbound.date)
        ):
            _fp_merge(acc, d, "ob", n, mx, s1, s2, s3, ps)

        for d, n, mx, s1, s2, s3, s4, ps in db.execute(
            select(
                WarehouseIn.date,
                func.count(),
                func.coalesce(func.max(WarehouseIn.id), 0),
                func.coalesce(func.sum(WarehouseIn.amount), 0.0),
                func.coalesce(func.sum(WarehouseIn.cogs), 0.0),
                func.coalesce(func.sum(WarehouseIn.freight_total), 0.0),
                func.coalesce(func.sum(WarehouseIn.pack_cost + WarehouseIn.fixed_total), 0.0),
                func.coalesce(func.sum(case((func.coalesce(WarehouseIn.pay_status, "paid") == "unpaid", 1), else_=0)), 0),
            ).group_by(WarehouseIn.date)
        ):
            _fp_merge(acc, d, "wi", n, mx, s1, s2, s3, s4, ps)

        if domain == "op":
            for d, n, mx, s1, s2, s3, s4, s5, ps in db.execute(
                select(
                    Inbound.date,
                    func.count(),
                    func.coalesce(func.max(Inbound.id), 0),
                    func.coalesce(func.sum(Inbound.total_amount), 0.0),
                    func.coalesce(func.sum(Inbound.freight + Inbound.handling + Inbound.fee), 0.0),
                    func.coalesce(func.sum(Inbound.adjust_amount), 0.0),
                    func.coalesce(func.sum(Inbound.paid_amount), 0.0),
                    func.coalesce(func.sum(case((Inbound.fee_in_cost == True, 1), else_=0)), 0),  # noqa: E712
                    func.coalesce(func.sum(case((func.coalesce(Inbound.pay_status, "paid") == "unpaid", 1), else_=0)), 0),
                ).group_by(Inbound.date)
            ):
                _fp_merge(acc, d, "ib", n, mx, s1, s2, s3, s4, s5, ps)

            for d, n, mx, s1, ps in db.execute(
                select(
                    FinanceRecord.date,
                    func.count(),
                    func.coalesce(func.max(FinanceRecord.id), 0),
                    func.coalesce(func.sum(FinanceRecord.amount), 0.0),
                    func.coalesce(func.sum(case((func.coalesce(FinanceRecord.pay_status, "paid") == "unpaid", 1), else_=0)), 0),
                ).group_by(FinanceRecord.date)
            ):
                _fp_merge(acc, d, "fr", n, mx, s1, ps)

            for d, n, mx, s1, ps in db.execute(
                select(
                    OtherExpense.date,
                    func.count(),
                    func.coalesce(func.max(OtherExpense.id), 0),
                    func.coalesce(func.sum(OtherExpense.amount), 0.0),
                    func.coalesce(func.sum(case((func.coalesce(OtherExpense.pay_status, "paid") == "unpaid", 1), else_=0)), 0),
                ).group_by(OtherExpense.date)
            ):
                _fp_merge(acc, d, "oe", n, mx, s1, ps)
        else:
            for d, n, mx, s1 in db.execute(
                select(
                    StockMovement.date,
                    func.count(),
                    func.coalesce(func.max(StockMovement.id), 0),
                    func.coalesce(func.sum(StockMovement.amount), 0.0),
                )
                .where(
                    StockMovement.move_type == "out",
                    StockMovement.quantity_base < 0,
                    StockMovement.ref_type.in_(("outbound", "warehouse_in_goods")),
                )
                .group_by(StockMovement.date)
            ):
                _fp_merge(acc, d, "mv", n, mx, s1)
    elif domain == "cash":
        for tbl, tag, amt_col in (
            (Outbound, "ob", Outbound.total_amount + Outbound.adjust_amount + Outbound.settle_income),
            (WarehouseIn, "wi", WarehouseIn.amount),
            (DropshipBill, "ds", DropshipBill.amount),
            (OtherExpense, "oe", OtherExpense.amount),
            (FinanceRecord, "fr", FinanceRecord.amount),
        ):
            eff_d = func.coalesce(func.nullif(tbl.paid_at, ""), tbl.date)
            paid_c = func.coalesce(tbl.pay_status, "paid") != "unpaid"
            for d, n, mx, s1 in db.execute(
                select(eff_d, func.count(), func.coalesce(func.max(tbl.id), 0), func.coalesce(func.sum(amt_col), 0.0))
                .where(paid_c)
                .group_by(eff_d)
            ):
                _fp_merge(acc, d, tag, n, mx, s1)

        in_d = func.coalesce(func.nullif(Inbound.paid_at, ""), Inbound.date)
        in_st = func.coalesce(Inbound.pay_status, "paid")
        for d, n, mx, s1, s2 in db.execute(
            select(
                in_d,
                func.count(),
                func.coalesce(func.max(Inbound.id), 0),
                func.coalesce(func.sum(Inbound.paid_amount), 0.0),
                func.coalesce(func.sum(Inbound.total_amount + Inbound.adjust_amount + Inbound.freight + Inbound.handling + Inbound.fee), 0.0),
            )
            .where(in_st.in_(("paid", "partial")))
            .group_by(in_d)
        ):
            _fp_merge(acc, d, "ib", n, mx, s1, s2)

    return {d: _h(sorted(parts)) for d, parts in acc.items()}


# ---------------- 按日重算（与实时 SQL 同源同口径） ----------------

def _build_op_days(db: Session, wh_key: str, dates: list[str]) -> list[tuple]:
    if not dates:
        return []
    paid_ob = func.coalesce(Outbound.pay_status, "paid") != "unpaid"
    buckets: dict[str, dict[str, Any]] = {}

    def _b(d: str) -> dict[str, Any]:
        return buckets.setdefault(d, {
            "orders": 0, "returns_n": 0, "inbounds": 0,
            "ob_sales": 0.0, "settle": 0.0, "ob_cogs": 0.0,
            "brush_adj": 0.0, "brush_input": 0.0, "brush_fee": 0.0,
            "labor": 0.0, "material": 0.0, "express": 0.0, "pack_other": 0.0,
            "wi_n": 0, "wi_qty": 0.0, "wi_rev": 0.0, "wi_goods": 0.0,
            "wi_freight": 0.0, "wi_pack": 0.0, "wi_fixed": 0.0,
            "purchase": 0.0, "fin_exp": 0.0, "other_raw": 0.0, "ad_prepay": 0.0,
        })

    # 分批避免 SQLite IN 参数上限（999）
    for i in range(0, len(dates), 400):
        chunk = dates[i:i + 400]
        for d, oc, rc, sales, settle, cogs, badj, bcost, bfee in db.execute(
            select(
                Outbound.date,
                func.coalesce(func.sum(case((Outbound.is_return == True, 0), else_=1)), 0),  # noqa: E712
                func.coalesce(func.sum(case((Outbound.is_return == True, 1), else_=0)), 0),  # noqa: E712
                func.coalesce(func.sum(Outbound.total_amount), 0.0),
                func.coalesce(func.sum(func.coalesce(Outbound.settle_income, 0.0)), 0.0),
                func.coalesce(func.sum(Outbound.total_cogs), 0.0),
                func.coalesce(func.sum(brush_adjust_sql(Outbound)), 0.0),
                func.coalesce(func.sum(func.coalesce(Outbound.brush_cost, 0.0)), 0.0),
                func.coalesce(func.sum(func.coalesce(Outbound.brush_fee, 0.0)), 0.0),
            )
            .where(Outbound.date.in_(chunk), paid_ob)
            .group_by(Outbound.date)
        ):
            b = _b(str(d))
            b["orders"] += int(oc or 0)
            b["returns_n"] += int(rc or 0)
            b["ob_sales"] += float(sales or 0.0)
            b["settle"] += float(settle or 0.0)
            b["ob_cogs"] += float(cogs or 0.0)
            b["brush_adj"] += float(badj or 0.0)
            b["brush_input"] += float(bcost or 0.0)
            b["brush_fee"] += float(bfee or 0.0)

        is_lab_expr = func.coalesce(OutboundLine.is_labor, 0)
        for d, is_lab, pcat, pname, amt in db.execute(
            select(
                Outbound.date,
                is_lab_expr,
                Product.category,
                Product.name,
                func.coalesce(func.sum(OutboundLine.cogs), 0.0),
            )
            .select_from(OutboundLine)
            .join(Outbound, Outbound.id == OutboundLine.outbound_id)
            .join(Product, Product.id == OutboundLine.product_id, isouter=True)
            .where(OutboundLine.line_type == "pack", Outbound.date.in_(chunk), paid_ob)
            .group_by(Outbound.date, is_lab_expr, Product.category, Product.name)
        ):
            b = _b(str(d))
            ck = "人工打包费" if is_lab else pack_cost_category_of(pcat, pname)
            v = float(amt or 0.0)
            if ck == "人工打包费":
                b["labor"] += v
            elif ck == "包材耗材":
                b["material"] += v
            elif ck == "快递运费":
                b["express"] += v
            else:
                b["pack_other"] += v

        for d, cnt, qty, rev, goods, freight, pack, fixed in db.execute(
            select(
                WarehouseIn.date,
                func.count(),
                func.coalesce(func.sum(WarehouseIn.quantity), 0.0),
                func.coalesce(func.sum(WarehouseIn.amount), 0.0),
                func.coalesce(func.sum(WarehouseIn.cogs), 0.0),
                func.coalesce(func.sum(WarehouseIn.freight_total), 0.0),
                func.coalesce(func.sum(WarehouseIn.pack_cost), 0.0),
                func.coalesce(func.sum(WarehouseIn.fixed_total), 0.0),
            )
            .where(WarehouseIn.date.in_(chunk), func.coalesce(WarehouseIn.pay_status, "paid") != "unpaid")
            .group_by(WarehouseIn.date)
        ):
            b = _b(str(d))
            b["wi_n"] += int(cnt or 0)
            b["wi_qty"] += float(qty or 0.0)
            b["wi_rev"] += float(rev or 0.0)
            b["wi_goods"] += float(goods or 0.0)
            b["wi_freight"] += float(freight or 0.0)
            b["wi_pack"] += float(pack or 0.0)
            b["wi_fixed"] += float(fixed or 0.0)

        in_status = func.coalesce(Inbound.pay_status, "paid")
        landed = (
            func.coalesce(Inbound.total_amount, 0.0)
            + func.coalesce(Inbound.freight, 0.0)
            + func.coalesce(Inbound.handling, 0.0)
            + func.coalesce(Inbound.fee, 0.0)
        )
        pur_expr = case(
            (in_status == "partial", func.max(0.0, func.min(func.coalesce(Inbound.paid_amount, 0.0), landed))),
            else_=landed,
        )
        for d, cnt, pur in db.execute(
            select(
                Inbound.date,
                func.count(),
                func.coalesce(func.sum(pur_expr), 0.0),
            )
            .where(
                Inbound.date.in_(chunk),
                in_status != "unpaid",
                or_(func.abs(func.coalesce(Inbound.quantity_base, 0.0)) > 1e-9, Inbound.fee_in_cost == True),  # noqa: E712
            )
            .group_by(Inbound.date)
        ):
            b = _b(str(d))
            b["inbounds"] += int(cnt or 0)
            b["purchase"] += float(pur or 0.0)

        for d, amt in db.execute(
            select(FinanceRecord.date, func.coalesce(func.sum(FinanceRecord.amount), 0.0))
            .where(
                FinanceRecord.date.in_(chunk),
                func.coalesce(FinanceRecord.pay_status, "paid") != "unpaid",
                FinanceRecord.type == "expense",
                FinanceRecord.category != "采购支出",
            )
            .group_by(FinanceRecord.date)
        ):
            _b(str(d))["fin_exp"] += float(amt or 0.0)

        for d, amt in db.execute(
            select(OtherExpense.date, func.coalesce(func.sum(OtherExpense.amount), 0.0))
            .where(
                OtherExpense.date.in_(chunk),
                func.coalesce(OtherExpense.pay_status, "paid") != "unpaid",
                func.coalesce(OtherExpense.ref_type, "").notin_([INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF]),
                func.coalesce(OtherExpense.category, "").notlike(f"{AD_PREPAID_CATEGORY}%"),
            )
            .group_by(OtherExpense.date)
        ):
            _b(str(d))["other_raw"] += float(amt or 0.0)

        for d, amt in db.execute(
            select(OtherExpense.date, func.coalesce(func.sum(OtherExpense.amount), 0.0))
            .where(
                OtherExpense.date.in_(chunk),
                func.coalesce(OtherExpense.pay_status, "paid") != "unpaid",
                func.coalesce(OtherExpense.category, "").like(f"{AD_PREPAID_CATEGORY}%"),
            )
            .group_by(OtherExpense.date)
        ):
            _b(str(d))["ad_prepay"] += float(amt or 0.0)

    rows: list[tuple] = []
    for d in sorted(buckets):
        b = buckets[d]
        rows.append((
            wh_key, d, b["orders"], b["returns_n"], b["inbounds"],
            b["ob_sales"], b["settle"], b["ob_cogs"], b["brush_adj"],
            b["brush_input"], b["brush_fee"],
            b["labor"], b["material"], b["express"], b["pack_other"],
            b["wi_n"], b["wi_qty"], b["wi_rev"], b["wi_goods"],
            b["wi_freight"], b["wi_pack"], b["wi_fixed"],
            b["purchase"], b["fin_exp"], b["other_raw"], b["ad_prepay"],
        ))
    return rows


def _build_basis_days(db: Session, wh_key: str, dates: list[str]) -> list[tuple]:
    if not dates:
        return []
    brush = or_(
        brush_adjust_sql(Outbound) != 0,
        *[func.coalesce(Outbound.remark, "").like(f"%{w}%") for w in BRUSH_WAREHOUSES],
    )
    recovery = func.coalesce(Outbound.remark, "").like("货款回收%")
    business = case(
        (brush, "brush"),
        (recovery, "recovery"),
        (func.coalesce(OutboundLine.is_dropship, 0) == 1, "dropship"),
        else_="stock",
    )
    payment = case((func.coalesce(Outbound.pay_status, "paid") == "unpaid", "unpaid"), else_="included")

    rows: list[tuple] = []
    for i in range(0, len(dates), 400):
        chunk = dates[i:i + 400]
        for d, b, p, n, net, gross, goods in db.execute(
            select(
                Outbound.date,
                business,
                payment,
                func.count(OutboundLine.id),
                func.coalesce(func.sum(OutboundLine.amount), 0.0),
                func.coalesce(func.sum(func.coalesce(OutboundLine.gross_sales, OutboundLine.amount)), 0.0),
                func.coalesce(func.sum(OutboundLine.cogs), 0.0),
            )
            .select_from(OutboundLine)
            .join(Outbound, Outbound.id == OutboundLine.outbound_id)
            .where(OutboundLine.line_type == "sale", Outbound.date.in_(chunk))
            .group_by(Outbound.date, business, payment)
        ):
            rows.append((wh_key, str(d), "sale", str(b), str(p), -1, int(n or 0), float(net or 0.0), float(gross or 0.0), float(goods or 0.0), 0.0, 0.0, 0.0, 0.0))

        linked_expr = case((WarehouseIn.stock_product_id.is_not(None), 1), else_=0)
        wi_pay = case((func.coalesce(WarehouseIn.pay_status, "paid") == "unpaid", "unpaid"), else_="included")
        for d, p, lk, n, amt, cogs, freight, pack, fixed in db.execute(
            select(
                WarehouseIn.date,
                wi_pay,
                linked_expr,
                func.count(),
                func.coalesce(func.sum(WarehouseIn.amount), 0.0),
                func.coalesce(func.sum(WarehouseIn.cogs), 0.0),
                func.coalesce(func.sum(WarehouseIn.freight_total), 0.0),
                func.coalesce(func.sum(WarehouseIn.pack_cost), 0.0),
                func.coalesce(func.sum(WarehouseIn.fixed_total), 0.0),
            )
            .where(WarehouseIn.date.in_(chunk))
            .group_by(WarehouseIn.date, wi_pay, linked_expr)
        ):
            rows.append((wh_key, str(d), "delivery", "delivery", str(p), int(lk), int(n or 0), float(amt or 0.0), float(amt or 0.0), float(cogs or 0.0), float(freight or 0.0), float(pack or 0.0), float(fixed or 0.0), 0.0))

        normal = and_(Outbound.id.is_not(None), func.coalesce(Outbound.pay_status, "paid") != "unpaid", ~brush, ~recovery)
        source = case(
            (StockMovement.ref_type == "warehouse_in_goods", "delivery"),
            (
                StockMovement.ref_type == "outbound",
                case((normal, "stock"), (brush, "brush"), (recovery, "recovery"), else_="other"),
            ),
            else_="other",
        )
        for d, src, n, amt in db.execute(
            select(
                StockMovement.date,
                source,
                func.count(),
                func.coalesce(func.sum(StockMovement.amount), 0.0),
            )
            .select_from(StockMovement)
            .outerjoin(Outbound, and_(StockMovement.ref_type == "outbound", Outbound.id == StockMovement.ref_id))
            .where(
                StockMovement.date.in_(chunk),
                StockMovement.move_type == "out",
                StockMovement.quantity_base < 0,
                StockMovement.ref_type.in_(("outbound", "warehouse_in_goods")),
            )
            .group_by(StockMovement.date, source)
        ):
            rows.append((wh_key, str(d), "inventory", str(src), "na", -1, int(n or 0), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, float(amt or 0.0)))
    return rows


def _build_cash_days(db: Session, wh_key: str, dates: list[str]) -> list[tuple]:
    if not dates:
        return []
    buckets: dict[str, dict[str, float]] = {}

    def _b(d: str) -> dict[str, float]:
        return buckets.setdefault(d, {
            "sales": 0.0, "refunds": 0.0, "warehouse_in": 0.0,
            "purchase": 0.0, "dropship": 0.0, "manual_oe": 0.0,
            "ad_prepay": 0.0, "comp": 0.0, "manual_income": 0.0,
            "manual_expense": 0.0, "pack_fee": 0.0,
        })

    for i in range(0, len(dates), 400):
        chunk = dates[i:i + 400]
        ob_d = func.coalesce(func.nullif(Outbound.paid_at, ""), Outbound.date)
        for d, is_ret, amt in db.execute(
            select(
                ob_d,
                func.coalesce(Outbound.is_return, 0),
                func.coalesce(func.sum(Outbound.total_amount + Outbound.adjust_amount + Outbound.settle_income), 0.0),
            )
            .where(func.coalesce(Outbound.pay_status, "paid") != "unpaid", ob_d.in_(chunk))
            .group_by(ob_d, func.coalesce(Outbound.is_return, 0))
        ):
            if int(is_ret or 0) == 1:
                _b(str(d))["refunds"] += float(amt or 0.0)
            else:
                _b(str(d))["sales"] += float(amt or 0.0)

        wi_d = func.coalesce(func.nullif(WarehouseIn.paid_at, ""), WarehouseIn.date)
        for d, amt in db.execute(
            select(wi_d, func.coalesce(func.sum(WarehouseIn.amount), 0.0))
            .where(func.coalesce(WarehouseIn.pay_status, "paid") != "unpaid", wi_d.in_(chunk))
            .group_by(wi_d)
        ):
            _b(str(d))["warehouse_in"] += float(amt or 0.0)

        ib_d = func.coalesce(func.nullif(Inbound.paid_at, ""), Inbound.date)
        ib_st = func.coalesce(Inbound.pay_status, "paid")
        ib_amt = case(
            (ib_st == "partial", Inbound.paid_amount),
            (ib_st == "paid", Inbound.total_amount + Inbound.adjust_amount + Inbound.freight + Inbound.handling + Inbound.fee),
            else_=0.0,
        )
        for d, amt in db.execute(
            select(ib_d, func.coalesce(func.sum(ib_amt), 0.0))
            .where(ib_st.in_(("paid", "partial")), ib_d.in_(chunk))
            .group_by(ib_d)
        ):
            _b(str(d))["purchase"] += float(amt or 0.0)

        ds_d = func.coalesce(func.nullif(DropshipBill.paid_at, ""), DropshipBill.date)
        for d, amt in db.execute(
            select(ds_d, func.coalesce(func.sum(DropshipBill.amount), 0.0))
            .where(func.coalesce(DropshipBill.pay_status, "paid") != "unpaid", ds_d.in_(chunk))
            .group_by(ds_d)
        ):
            _b(str(d))["dropship"] += float(amt or 0.0)

        oe_d = func.coalesce(func.nullif(OtherExpense.paid_at, ""), OtherExpense.date)
        oe_ref = func.coalesce(OtherExpense.ref_type, "")
        for d, amt in db.execute(
            select(oe_d, func.coalesce(func.sum(OtherExpense.amount), 0.0))
            .where(oe_ref == "", func.coalesce(OtherExpense.pay_status, "paid") != "unpaid", oe_d.in_(chunk))
            .group_by(oe_d)
        ):
            _b(str(d))["manual_oe"] += float(amt or 0.0)

        for d, amt in db.execute(
            select(oe_d, func.coalesce(func.sum(OtherExpense.amount), 0.0))
            .where(
                oe_ref == "",
                OtherExpense.category.like(f"{AD_PREPAID_CATEGORY}%"),
                func.coalesce(OtherExpense.pay_status, "paid") != "unpaid",
                oe_d.in_(chunk),
            )
            .group_by(oe_d)
        ):
            _b(str(d))["ad_prepay"] += float(amt or 0.0)

        for d, amt in db.execute(
            select(oe_d, func.coalesce(func.sum(OtherExpense.amount), 0.0))
            .where(
                oe_ref == "inbound_comp",
                func.coalesce(OtherExpense.pay_status, "paid") != "unpaid",
                oe_d.in_(chunk),
            )
            .group_by(oe_d)
        ):
            _b(str(d))["comp"] += float(amt or 0.0)

        fr_d = func.coalesce(func.nullif(FinanceRecord.paid_at, ""), FinanceRecord.date)
        for d, ftype, rtype, cat, amt in db.execute(
            select(fr_d, FinanceRecord.type, FinanceRecord.ref_type, FinanceRecord.category, func.coalesce(func.sum(FinanceRecord.amount), 0.0))
            .where(func.coalesce(FinanceRecord.pay_status, "paid") != "unpaid", fr_d.in_(chunk))
            .group_by(fr_d, FinanceRecord.type, FinanceRecord.ref_type, FinanceRecord.category)
        ):
            b = _b(str(d))
            v = float(amt or 0.0)
            if ftype == "income" and rtype == "manual":
                b["manual_income"] += v
            elif ftype == "expense" and rtype == "manual":
                b["manual_expense"] += v
            elif ftype == "expense" and rtype == "outbound" and cat == "人工打包费":
                b["pack_fee"] += v

    return [
        (
            wh_key, d,
            b["sales"], b["refunds"], b["warehouse_in"],
            b["purchase"], b["dropship"], b["manual_oe"],
            b["ad_prepay"], b["comp"], b["manual_income"],
            b["manual_expense"], b["pack_fee"],
        )
        for d, b in sorted(buckets.items())
    ]


# ---------------- 增量同步（按仓、按 domain） ----------------

_DOMAIN_TABLES = {
    "op": ("op_day", _OP_COLS, _build_op_days),
    "basis": ("basis_day", _BASIS_COLS, _build_basis_days),
    "cash": ("cash_day", _CASH_COLS, _build_cash_days),
}


def sync_warehouse(wh_key: str, *, domains: tuple[str, ...] = ("op", "basis", "cash"), force: bool = False) -> dict[str, int]:
    """增量同步单个分仓的指定 domain；仅重建指纹变化或新删的日期。"""
    if not FINANCE_SNAPSHOT_ENABLED:
        return {}
    init_snapshot_db()
    stats: dict[str, int] = {}
    with _SYNC_LOCK:
        sess = get_sessionmaker(wh_key)()
        con = _conn()
        try:
            now_ts = int(time.time())
            for dom in domains:
                tbl, cols_str, builder = _DOMAIN_TABLES[dom]
                cur_fps = _day_fingerprints(sess, dom)
                prev_rows = con.execute(
                    "SELECT d, fp, rule_ver FROM sync_state WHERE wh=? AND domain=?",
                    (wh_key, dom),
                ).fetchall()
                prev_map = {r[0]: (r[1], int(r[2])) for r in prev_rows}

                if force:
                    changed = sorted(set(cur_fps) | set(prev_map))
                else:
                    changed = sorted(
                        {d for d, fp in cur_fps.items() if prev_map.get(d) != (fp, RULE_VERSION)}
                        | {d for d in prev_map if d not in cur_fps}
                    )
                if not changed:
                    stats[dom] = 0
                    continue

                rebuild_dates = [d for d in changed if d in cur_fps]
                removed_dates = [d for d in changed if d not in cur_fps]
                new_rows = builder(sess, wh_key, rebuild_dates)
                rows_by_day: dict[str, int] = {}
                for r in new_rows:
                    rows_by_day[r[1]] = rows_by_day.get(r[1], 0) + 1

                col_n = len(cols_str.split(","))
                placeholders = ",".join("?" for _ in range(col_n))

                for i in range(0, len(changed), 400):
                    ch = changed[i:i + 400]
                    ph = ",".join("?" for _ in ch)
                    con.execute(f"DELETE FROM {tbl} WHERE wh=? AND d IN ({ph})", (wh_key, *ch))
                if new_rows:
                    con.executemany(f"INSERT INTO {tbl} ({cols_str}) VALUES ({placeholders})", new_rows)
                if removed_dates:
                    for i in range(0, len(removed_dates), 400):
                        ch = removed_dates[i:i + 400]
                        ph = ",".join("?" for _ in ch)
                        con.execute(f"DELETE FROM sync_state WHERE wh=? AND domain=? AND d IN ({ph})", (wh_key, dom, *ch))
                if rebuild_dates:
                    state_rows = [
                        (wh_key, dom, d, RULE_VERSION, cur_fps[d], rows_by_day.get(d, 0), now_ts)
                        for d in rebuild_dates
                    ]
                    con.executemany(
                        "INSERT OR REPLACE INTO sync_state(wh, domain, d, rule_ver, fp, row_n, built_at) VALUES (?,?,?,?,?,?,?)",
                        state_rows,
                    )
                con.commit()
                stats[dom] = len(changed)

            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, '1')", (f"ready:{wh_key}",))
            con.commit()
            with _LOCK:
                dset = _DIRTY_DOMAINS.get(wh_key)
                if dset:
                    for dom in domains:
                        dset.discard(dom)
                    if not dset:
                        _DIRTY_DOMAINS.pop(wh_key, None)
                # 仅当全部 3 个领域均已干净时才推进 _LAST_DV，避免未刷新的其他领域错过 data_version 变动
                if wh_key not in _DIRTY_DOMAINS:
                    p = _wh_db_file(wh_key)
                    if p is not None and wh_key in _CHECK_CONNS:
                        try:
                            r = _CHECK_CONNS[wh_key].execute("PRAGMA data_version").fetchone()
                            if r:
                                _LAST_DV[wh_key] = int(r[0])
                        except Exception:
                            pass
        finally:
            con.close()
            sess.close()
    return stats


def sync_all_warehouses(*, force: bool = False) -> dict[str, Any]:
    if not FINANCE_SNAPSHOT_ENABLED:
        return {"enabled": False}
    init_snapshot_db()
    results: dict[str, Any] = {}
    ok_all = True
    for w in get_warehouses():
        wk = str(w.get("key") or "")
        if not wk:
            continue
        try:
            results[wk] = sync_warehouse(wk, force=force)
        except Exception as exc:
            ok_all = False
            results[wk] = {"error": str(exc)}
            print(f"[财务快照] 同步 {wk} 失败: {exc}")
    if ok_all:
        con = _conn()
        try:
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('ready_all', '1')")
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_sync_at', ?)", (str(int(time.time())),))
            con.commit()
        finally:
            con.close()
    return {"enabled": True, "ok": ok_all, "warehouses": results}


# ---------------- 读取路径（读前核对版本与脏标记，零陈旧风险） ----------------

def _ensure_fresh_for_read(wh_key: str, domain: str) -> bool:
    if not FINANCE_SNAPSHOT_ENABLED or not SNAPSHOT_PATH.exists():
        return False
    if not snapshot_ready(wh_key):
        return False
    if _source_data_version_changed(wh_key, domain):
        try:
            sync_warehouse(wh_key, domains=(domain,))
        except Exception:
            return False
    return True


def read_op_range(wh_key: str, date_from: str, date_to: str, exclude_other: bool = True) -> dict[str, Any] | None:
    """从 op_day 快照汇总指定分仓与日期区间的经营指标；未就绪或异常返回 None 回退实时 SQL。"""
    if not _ensure_fresh_for_read(wh_key, "op"):
        return None
    conds = ["wh = ?"]
    params: list[Any] = [wh_key]
    if date_from:
        conds.append("d >= ?")
        params.append(date_from)
    if date_to:
        conds.append("d <= ?")
        params.append(date_to)
    sql = f"""
        SELECT
            COALESCE(SUM(orders), 0), COALESCE(SUM(returns_n), 0),
            COALESCE(SUM(ob_sales), 0), COALESCE(SUM(settle), 0),
            COALESCE(SUM(ob_cogs), 0), COALESCE(SUM(brush_adj), 0),
            COALESCE(SUM(labor), 0), COALESCE(SUM(material), 0),
            COALESCE(SUM(express), 0), COALESCE(SUM(pack_other), 0),
            COALESCE(SUM(wi_n), 0), COALESCE(SUM(wi_rev), 0),
            COALESCE(SUM(wi_goods), 0), COALESCE(SUM(wi_freight), 0),
            COALESCE(SUM(wi_pack), 0), COALESCE(SUM(wi_fixed), 0),
            COALESCE(SUM(purchase), 0), COALESCE(SUM(fin_exp), 0),
            COALESCE(SUM(other_raw), 0), COALESCE(SUM(ad_prepay), 0)
        FROM op_day
        WHERE {' AND '.join(conds)}
    """
    try:
        con = _conn()
        try:
            row = con.execute(sql, params).fetchone()
        finally:
            con.close()
        if not row:
            return None
        (
            orders, returns_n, ob_sales, settle, ob_cogs, brush_adj,
            labor, material, express, pack_other,
            wi_n, wi_rev, wi_goods, wi_freight, wi_pack, wi_fixed,
            purchase, fin_exp, other_raw, ad_prepay,
        ) = row
        pack_costs: dict[str, float] = {}
        if abs(labor) > 1e-9:
            pack_costs["人工打包费"] = round(float(labor), 2)
        if abs(material) > 1e-9:
            pack_costs["包材耗材"] = round(float(material), 2)
        if abs(express) > 1e-9:
            pack_costs["快递运费"] = round(float(express), 2)
        if abs(pack_other) > 1e-9:
            pack_costs["其他关联结算"] = round(float(pack_other), 2)
        pack_total = round(sum(pack_costs.values()), 2)

        wi_rev_r = round(float(wi_rev), 2)
        wi_goods_r = round(float(wi_goods), 2)
        wi_freight_r = round(float(wi_freight), 2)
        wi_pack_r = round(float(wi_pack), 2)
        wi_fixed_r = round(float(wi_fixed), 2)
        wi_cogs = round(wi_goods_r + wi_freight_r + wi_pack_r + wi_fixed_r, 2)
        raw_rev = float(ob_sales) + float(settle) + wi_rev_r
        raw_cogs = float(ob_cogs) + wi_cogs
        brush_r = round(float(brush_adj), 2)
        manual_exp = round(float(fin_exp), 2)
        other_raw_r = round(float(other_raw), 2)
        other_exp = 0.0 if exclude_other else other_raw_r
        expense = round(manual_exp + other_exp, 2)
        goods_cogs = round(raw_cogs - pack_total - wi_freight_r - wi_pack_r - wi_fixed_r, 2)
        gross = round(raw_rev - raw_cogs - brush_r, 2)
        net = round(gross - expense, 2)
        return {
            "revenue": round(raw_rev, 2),
            "settle_income": round(float(settle), 2),
            "cogs": round(raw_cogs, 2),
            "goods_cogs": goods_cogs,
            "brush_cost": brush_r,
            "pack_costs": pack_costs,
            "pack_cost_total": pack_total,
            "warehouse_in_revenue": wi_rev_r,
            "warehouse_in_cogs": wi_cogs,
            "warehouse_in_goods_cogs": wi_goods_r,
            "warehouse_in_freight": wi_freight_r,
            "warehouse_in_pack": wi_pack_r,
            "warehouse_in_fixed": wi_fixed_r,
            "warehouse_in_count": int(wi_n or 0),
            "purchase": round(float(purchase), 2),
            "manual_expense": manual_exp,
            "other_expense": other_exp,
            "excluded_other_expense": other_raw_r,
            "exclude_other_expense": bool(exclude_other),
            "ad_prepay": round(float(ad_prepay), 2),
            "expense": expense,
            "gross_profit": gross,
            "net_profit": net,
            "order_count": int(orders or 0),
            "return_count": int(returns_n or 0),
        }
    except Exception:
        return None


def read_op_monthly(wh_key: str, date_from: str, date_to: str, exclude_other: bool = True) -> dict[str, dict[str, Any]] | None:
    """从 op_day 快照按自然月分组汇总；未就绪或异常返回 None 回退实时 SQL。"""
    if not _ensure_fresh_for_read(wh_key, "op"):
        return None
    conds = ["wh = ?"]
    params: list[Any] = [wh_key]
    if date_from:
        conds.append("d >= ?")
        params.append(date_from)
    if date_to:
        conds.append("d <= ?")
        params.append(date_to)
    sql = f"""
        SELECT
            substr(d, 1, 7) AS ym,
            COALESCE(SUM(orders), 0), COALESCE(SUM(returns_n), 0),
            COALESCE(SUM(ob_sales), 0), COALESCE(SUM(settle), 0),
            COALESCE(SUM(ob_cogs), 0), COALESCE(SUM(brush_adj), 0),
            COALESCE(SUM(labor), 0), COALESCE(SUM(material), 0),
            COALESCE(SUM(express), 0), COALESCE(SUM(pack_other), 0),
            COALESCE(SUM(wi_n), 0), COALESCE(SUM(wi_rev), 0),
            COALESCE(SUM(wi_goods), 0), COALESCE(SUM(wi_freight), 0),
            COALESCE(SUM(wi_pack), 0), COALESCE(SUM(wi_fixed), 0),
            COALESCE(SUM(purchase), 0), COALESCE(SUM(fin_exp), 0),
            COALESCE(SUM(other_raw), 0)
        FROM op_day
        WHERE {' AND '.join(conds)}
        GROUP BY ym
        ORDER BY ym
    """
    try:
        con = _conn()
        try:
            rows = con.execute(sql, params).fetchall()
        finally:
            con.close()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            (
                ym, orders, returns_n, ob_sales, settle, ob_cogs, brush_adj,
                labor, material, express, pack_other,
                wi_n, wi_rev, wi_goods, wi_freight, wi_pack, wi_fixed,
                purchase, fin_exp, other_raw,
            ) = r
            pack_costs: dict[str, float] = {}
            if abs(labor) > 1e-9:
                pack_costs["人工打包费"] = round(float(labor), 2)
            if abs(material) > 1e-9:
                pack_costs["包材耗材"] = round(float(material), 2)
            if abs(express) > 1e-9:
                pack_costs["快递运费"] = round(float(express), 2)
            if abs(pack_other) > 1e-9:
                pack_costs["其他关联结算"] = round(float(pack_other), 2)
            pack_total = round(sum(pack_costs.values()), 2)
            wi_rev_r = round(float(wi_rev), 2)
            wi_goods_r = round(float(wi_goods), 2)
            wi_freight_r = round(float(wi_freight), 2)
            wi_pack_r = round(float(wi_pack), 2)
            wi_fixed_r = round(float(wi_fixed), 2)
            wi_cogs = round(wi_goods_r + wi_freight_r + wi_pack_r + wi_fixed_r, 2)
            raw_rev = float(ob_sales) + float(settle) + wi_rev_r
            raw_cogs = float(ob_cogs) + wi_cogs
            brush_r = round(float(brush_adj), 2)
            manual_exp = round(float(fin_exp), 2)
            other_raw_r = round(float(other_raw), 2)
            other_exp = 0.0 if exclude_other else other_raw_r
            expense = round(manual_exp + other_exp, 2)
            goods_cogs = round(raw_cogs - pack_total - wi_freight_r - wi_pack_r - wi_fixed_r, 2)
            gross = round(raw_rev - raw_cogs - brush_r, 2)
            net = round(gross - expense, 2)
            out[str(ym)] = {
                "month": str(ym),
                "revenue": round(raw_rev, 2),
                "settle_income": round(float(settle), 2),
                "cogs": round(raw_cogs, 2),
                "goods_cogs": goods_cogs,
                "brush_cost": brush_r,
                "pack_costs": pack_costs,
                "pack_cost_total": pack_total,
                "warehouse_in_revenue": wi_rev_r,
                "warehouse_in_cogs": wi_cogs,
                "warehouse_in_goods_cogs": wi_goods_r,
                "warehouse_in_freight": wi_freight_r,
                "warehouse_in_pack": wi_pack_r,
                "warehouse_in_fixed": wi_fixed_r,
                "warehouse_in_count": int(wi_n or 0),
                "purchase": round(float(purchase), 2),
                "manual_expense": manual_exp,
                "other_expense": other_exp,
                "excluded_other_expense": other_raw_r,
                "expense": expense,
                "gross_profit": gross,
                "net_profit": net,
                "order_count": int(orders or 0),
                "return_count": int(returns_n or 0),
            }
        return out
    except Exception:
        return None


def read_cash_range(wh_key: str, start: str, end: str) -> dict[str, float] | None:
    """从 cash_day 快照聚合原始 11 个现金分量（返回与 report._cash_components 完全相同的字典）。"""
    if not _ensure_fresh_for_read(wh_key, "cash"):
        return None
    conds = ["wh = ?"]
    params: list[Any] = [wh_key]
    if start:
        conds.append("d >= ?")
        params.append(start)
    if end:
        conds.append("d <= ?")
        params.append(end)
    sql = f"""
        SELECT
            COALESCE(SUM(sales), 0), COALESCE(SUM(refunds), 0), COALESCE(SUM(warehouse_in), 0),
            COALESCE(SUM(purchase), 0), COALESCE(SUM(dropship), 0), COALESCE(SUM(manual_oe), 0),
            COALESCE(SUM(ad_prepay), 0), COALESCE(SUM(comp), 0), COALESCE(SUM(manual_income), 0),
            COALESCE(SUM(manual_expense), 0), COALESCE(SUM(pack_fee), 0)
        FROM cash_day
        WHERE {' AND '.join(conds)}
    """
    try:
        con = _conn()
        try:
            row = con.execute(sql, params).fetchone()
        finally:
            con.close()
        if not row:
            return None
        return {
            "sales": float(row[0] or 0.0),
            "refunds": float(row[1] or 0.0),
            "warehouse_in": float(row[2] or 0.0),
            "purchase": float(row[3] or 0.0),
            "dropship": float(row[4] or 0.0),
            "manual_oe": float(row[5] or 0.0),
            "ad_prepay": float(row[6] or 0.0),
            "comp": float(row[7] or 0.0),
            "manual_income": float(row[8] or 0.0),
            "manual_expense": float(row[9] or 0.0),
            "pack_fee": float(row[10] or 0.0),
        }
    except Exception:
        return None


def read_basis_range(wh_key: str, date_from: str, date_to: str) -> dict[str, list[dict[str, Any]]] | None:
    """从 basis_day 快照聚合三类来源汇总（sales / delivery / inventory）。"""
    if not _ensure_fresh_for_read(wh_key, "basis"):
        return None
    conds = ["wh = ?"]
    params: list[Any] = [wh_key]
    if date_from:
        conds.append("d >= ?")
        params.append(date_from)
    if date_to:
        conds.append("d <= ?")
        params.append(date_to)
    sql = f"""
        SELECT kind, source, payment, linked,
               COALESCE(SUM(n), 0), COALESCE(SUM(net), 0), COALESCE(SUM(gross), 0),
               COALESCE(SUM(goods), 0), COALESCE(SUM(freight), 0), COALESCE(SUM(pack), 0),
               COALESCE(SUM(fixed), 0), COALESCE(SUM(move_amt), 0)
        FROM basis_day
        WHERE {' AND '.join(conds)}
        GROUP BY kind, source, payment, linked
    """
    try:
        con = _conn()
        try:
            rows = con.execute(sql, params).fetchall()
        finally:
            con.close()
        sales: list[dict[str, Any]] = []
        delivery: list[dict[str, Any]] = []
        inventory: list[dict[str, Any]] = []
        for kind, src, pay, lk, n, net, gross, goods, freight, pack, fixed, move_amt in rows:
            if kind == "sale":
                sales.append({
                    "business": src, "payment": pay, "lines": int(n or 0),
                    "sales_net": round(float(net or 0.0), 2),
                    "sales_gross": round(float(gross or 0.0), 2),
                    "goods_cost": round(float(goods or 0.0), 2),
                })
            elif kind == "delivery":
                delivery.append({
                    "payment": pay, "linked": bool(lk), "lines": int(n or 0),
                    "delivery_net": round(float(net or 0.0), 2),
                    "goods_cost": round(float(goods or 0.0), 2),
                    "freight": round(float(freight or 0.0), 2),
                    "pack": round(float(pack or 0.0), 2),
                    "fixed": round(float(fixed or 0.0), 2),
                })
            elif kind == "inventory":
                inventory.append({
                    "source": src, "count": int(n or 0),
                    "amount": round(float(move_amt or 0.0), 2),
                })
        return {"sales": sales, "delivery": delivery, "inventory": inventory}
    except Exception:
        return None


# ---------------- 后台增量同步守护线程 ----------------

def _sync_loop() -> None:
    if _STOP_EVENT.wait(_SYNC_START_DELAY_S):
        return
    try:
        sync_all_warehouses(force=False)
        print("[财务快照] 首轮日粒度快照构建完成")
    except Exception as exc:
        print(f"[财务快照] 首轮构建异常: {exc}")

    while not _STOP_EVENT.is_set():
        triggered = _WAKE_EVENT.wait(timeout=_SYNC_INTERVAL_S)
        _WAKE_EVENT.clear()
        if _STOP_EVENT.is_set():
            break
        if triggered:
            # 合并 1.5s 内的高频写入，降低 I/O
            if _STOP_EVENT.wait(1.5):
                break
            _WAKE_EVENT.clear()
        try:
            with _LOCK:
                dirty = list(_DIRTY_WH)
            if dirty:
                for wk in dirty:
                    sync_warehouse(wk, force=False)
            else:
                sync_all_warehouses(force=False)
        except Exception as exc:
            print(f"[财务快照] 增量同步异常: {exc}")


def start_snapshot_sync() -> None:
    global _THREAD_STARTED, _THREAD
    if not FINANCE_SNAPSHOT_ENABLED:
        print("[财务快照] 已由 FINANCE_SNAPSHOT_ENABLED=0 禁用")
        return
    with _LOCK:
        if _THREAD_STARTED:
            return
        _STOP_EVENT.clear()
        _THREAD = threading.Thread(target=_sync_loop, name="finance-snapshot-sync", daemon=True)
        _THREAD.start()
        _THREAD_STARTED = True
        print(f"[财务快照] 后台增量同步线程已启动 -> {SNAPSHOT_PATH}")


def stop_snapshot_sync() -> None:
    global _THREAD_STARTED
    _STOP_EVENT.set()
    _WAKE_EVENT.set()
    with _LOCK:
        for chk in _CHECK_CONNS.values():
            try:
                chk.close()
            except Exception:
                pass
        _CHECK_CONNS.clear()
        _THREAD_STARTED = False
