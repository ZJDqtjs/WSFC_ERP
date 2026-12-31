"""京东 POP 店订单定时导入 → 出库单。

流程（每轮、每个启用分仓）：
    1. 按窗口（默认最近 7 天，jdfenxi 每晚重抓覆盖）拉 /api/pop/orders（只读缓存）
    2. 默认导「已出库(16) / 已完成(19) / 待出库(8)」，已取消(29) 只用于红冲；状态可配
    3. SKU（京东 skuId）→ ERP 商品：code → 多端 codes[] → code_mappings(jdpop)，
       在所有分仓里找「仓储方含店铺标识」的商品：商品在哪个仓就从哪个仓出库；
       一单跨多个仓 → 按仓拆成多张出库单；一个 SKU 都没建档/没填仓储方 → 整单进待办
    4. 金额：price_mode=supply 用京东供货价（supplyPrice），=pay 用买家实付（amount）；
       再按 deduction_config.json 的店铺扣点（如 沛沛佳pop 0.6%）折算净收入，
       gross_sales 保留扣点前金额 —— 与聚水潭导入完全同一口径
    5. create_outbound 落库（import_group=pop…，代发/扣库存、包材、快递费、成本全沿用现有逻辑）
       outbounds.external_no 写平台订单号 → 重跑幂等（跨仓拆单时按「仓 + 单号」各判一次）
    6. 已建单的订单后来变「已取消」→ 自动红冲（create_sales_return，代发只冲收入成本、不回补库存）
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select

from ..database import get_sessionmaker
from ..models import CodeMapping, Outbound, Product
from ..services import create_outbound, create_sales_return, recompute_product
from . import client
from . import settings as st

# ---------------------------------------------------------------- 运行状态
_JOB_LOCK = threading.Lock()
STATE: dict[str, Any] = {
    "running": False, "warehouse": None, "trigger": "", "step": "",
    "message": "", "ok": None, "error": None,
    "started_at": None, "finished_at": None, "stats": {},
}


def _set_state(**kw) -> None:
    STATE.update(kw)


def status() -> dict[str, Any]:
    with _JOB_LOCK:
        return dict(STATE)


# ---------------------------------------------------------------- 工具
def _today() -> date:
    return date.today()


def _iso(d: Any) -> str:
    if isinstance(d, datetime):
        return f"{d:%Y-%m-%d}"
    if isinstance(d, date):
        return f"{d:%Y-%m-%d}"
    return str(d or "")


def _chunks(seq: list, n: int = 400):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ---------------------------------------------------------------- 业务日（日切）
# 统计口径（用户定义）：16:00 切日 —— 「昨天 16:00 ~ 今天 16:00 下的单」算今天这一单日。
# 实现：把下单时刻 +（24 - 日切点）小时后取自然日，就是它所属的业务日。
#   11-24 16:30 → +8h → 11-25 00:30 → 业务日 11-25（属于「今天」）
#   11-25 15:59 → +8h → 11-25 23:59 → 业务日 11-25
#   11-25 16:01 → +8h → 11-26 00:01 → 业务日 11-26（归到明天）
def _order_dt(order: dict) -> datetime | None:
    raw = str(order.get("orderTime") or "").strip()
    if not raw:
        return None
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(raw[:n], fmt)
        except ValueError:
            continue
    return None


def _biz_date(order: dict, cutoff: int) -> str:
    """订单所属业务日（YYYY-MM-DD）；日切点 0 = 自然日。"""
    dt = _order_dt(order)
    if dt is None:
        return _iso(order.get("day") or _today())
    if cutoff <= 0:
        return f"{dt:%Y-%m-%d}"
    return f"{dt + timedelta(hours=24 - cutoff):%Y-%m-%d}"


def _last_complete_biz(now: datetime, cutoff: int) -> date:
    """最后一个「已经结束」的业务日。

    cutoff=16 时，今天 16:00 之后下的单已经算明天，所以此刻（16:00 后）最后一个完整业务日
    就是今天；而在 16:00 之前跑，今天这一天还没结束 → 只能导到昨天。
    """
    if cutoff <= 0:
        return now.date()
    return (now + timedelta(hours=24 - cutoff)).date() - timedelta(days=1)


def _pick_unit(p: Product) -> str:
    """选一个商品实际配置过的销售单位（默认单位 → 基础单位 → 第一个）。"""
    conv = p.conversions or {}
    for u in (p.default_unit, p.base_unit):
        if u and u in conv:
            return u
    return next(iter(conv), p.base_unit or "单")


def _resolve_product(db, sku: str, name: str = "") -> Product | None:
    """京东 skuId → ERP 商品：精确编码 → 多端 codes[] → 映射表（source=jdpop）。

    有 SKU 但没匹配上时**不做名称猜测**：京东商品名是长标题（含规格/卖点），
    和 ERP 商品名几乎不会完全一致，猜错了会把订单记到别的商品上（默默改账）。
    只有订单里完全没有 SKU 时，才退回到「同名且唯一」的商品。
    """
    sku = (sku or "").strip()
    if sku:
        p = db.scalar(select(Product).where(Product.code == sku))
        if p:
            return p
        for p in db.execute(select(Product).where(Product.multi_code.is_(True))).scalars():
            for it in (p.codes or []):
                if isinstance(it, dict) and str(it.get("code") or "").strip() == sku:
                    return p
        m = db.scalar(select(CodeMapping).where(
            CodeMapping.source == "jdpop", CodeMapping.external_code == sku))
        if m and m.product_id:
            return db.get(Product, m.product_id)
        return None
    name = (name or "").strip()
    if name:
        rows = list(db.execute(select(Product).where(Product.name == name)).scalars())
        if len(rows) == 1:
            return rows[0]
    return None


def _shop_rule(customer: str) -> dict | None:
    """店铺扣点规则（与聚水潭导入共用 json/deduction_config.json）。"""
    from ..routers.imports import _load_shop_deductions

    return _load_shop_deductions().get((customer or "").strip())


def _deduction_pct(db, product: Product, customer: str) -> tuple[float, str]:
    """返回 (该行扣点百分比, 备注片段)。"""
    from ..routers.imports import _line_deduct_stock_category, _shop_deduction_note, _shop_line_percent

    rule = _shop_rule(customer)
    if not rule:
        return 0.0, ""
    pct = _shop_line_percent(rule, _line_deduct_stock_category(db, product))
    note = _shop_deduction_note(rule) if pct > 0 else ""
    return float(pct or 0.0), note


def _order_lines(order: dict, price_mode: str) -> list[dict]:
    """把一张订单的明细行算成 [{skuId, name, qty, gross}]（扣点前金额）。"""
    items = [it for it in (order.get("items") or []) if isinstance(it, dict)]
    rows = []
    for it in items:
        qty = float(it.get("num") or 0)
        if qty <= 0:
            continue
        sup = it.get("supplyPrice")
        try:
            sup_f = float(sup) if sup not in (None, "") else 0.0
        except (TypeError, ValueError):
            sup_f = 0.0
        rows.append({
            "skuId": str(it.get("skuId") or "").strip(),
            "name": str(it.get("name") or "").strip(),
            "qty": qty,
            "supply": sup_f,
            "weight": sup_f * qty if sup_f > 0 else qty,
        })
    if not rows:
        return []
    supply_total = round(sum(r["supply"] * r["qty"] for r in rows), 2)
    try:
        pay_total = float(order.get("amount") or 0)
    except (TypeError, ValueError):
        pay_total = 0.0
    # 供货价口径：优先整单供货价合计；缺供货价的商品退回买家实付，避免出现 0 元行
    gross_total = pay_total if (price_mode == "pay" or supply_total <= 0) else supply_total
    total_w = sum(r["weight"] for r in rows) or float(len(rows))
    alloc = [gross_total * (r["weight"] / total_w) for r in rows]
    # 尾差补到第一行，保证各行合计 == gross_total
    if alloc:
        alloc[0] = round(gross_total - sum(round(a, 2) for a in alloc[1:]), 2)
    for r, amt in zip(rows, alloc):
        r["gross"] = round(amt, 2)
    return rows


def _build_payload(db, order: dict, cfg: dict, customer: str, operator: str,
                   day: str = "", resolved: dict | None = None) -> tuple[dict | None, list[dict]]:
    """一张订单 → create_outbound 的 payload；返回 (payload, 未匹配明细)。

    day：业务日（16:00 切日后的日期）；不传则回退订单的自然日。
    resolved：跨仓路由已解析好的 {skuId: 商品}（商品属于目标仓的 db），为空时按本仓解析。
    """
    rows = _order_lines(order, cfg.get("price_mode") or "supply")
    if not rows:
        return None, []
    lines, unmapped = [], []
    notes: list[str] = []
    for r in rows:
        p = (resolved or {}).get(r["skuId"]) or (None if resolved is not None
                                                 else _resolve_product(db, r["skuId"], r["name"]))
        if not p:
            unmapped.append({"sku": r["skuId"], "name": r["name"], "qty": r["qty"]})
            continue
        # 匹配后再次读取状态，防止导入期间商品被停用。
        p = db.get(Product, p.id, populate_existing=True)
        if p is None or p.is_active is False:
            unmapped.append({"sku": r["skuId"], "name": r["name"], "qty": r["qty"],
                             "reason": "商品已停用或不存在，未建单"})
            continue
        pct, note = _deduction_pct(db, p, customer)
        net = round(r["gross"] * (1 - pct / 100.0), 2) if pct > 0 else r["gross"]
        if note and note not in notes:
            notes.append(note)
        unit = _pick_unit(p)
        lines.append({
            "product_id": p.id, "unit": unit, "quantity": r["qty"],
            "price": round(net / r["qty"], 4) if r["qty"] else 0,
            "gross_sales": r["gross"],
            # 规格：商品维护了「规格说明」就用它，没填用商品名兜底（否则出库行 spec 为空，报表全落「未标规格」）
            "spec": (p.spec or p.name or "").strip(),
        })
    if unmapped:
        return None, unmapped
    if not lines:
        return None, []
    day = day or _iso(order.get("day") or order.get("orderTime") or "")
    remark = f"京东POP 单{order.get('orderId') or ''}" + ("".join(notes))
    payload = {
        "customer": customer,
        "operator": operator,
        "date": day,
        "remark": remark[:250],
        "external_no": str(order.get("orderId") or "").strip(),
        "lines": lines,
        "auto_express": bool(cfg.get("auto_express", True)),
    }
    return payload, []


def _reverse_canceled(db, order: dict, operator: str, day: str = "") -> tuple[bool, str]:
    """已建单的订单变「已取消」→ 按原单全量红冲。返回 (是否红冲, 说明)。

    红冲单日期用「本次运行的业务日」（不跟原单日期走），跨月取消才落在正确的月份里。
    """
    ext = str(order.get("orderId") or "").strip()
    if not ext:
        return False, "缺订单号"
    orig = db.scalar(select(Outbound).where(
        Outbound.external_no == ext, Outbound.is_return.is_(False)))
    if not orig:
        return False, ""   # 从没建过单的取消单：正常跳过，不产生告警噪音
    done = db.scalar(select(Outbound.id).where(Outbound.return_of_id == orig.id))
    if done:
        return False, f"{orig.code} 已红冲过"
    items = [
        {"line_id": ln.id, "quantity": float(ln.quantity or 0)}
        for ln in orig.lines if ln.line_type == "sale"
    ]
    if not items:
        return False, f"{orig.code} 没有销售行"
    create_sales_return(
        db, orig.id, items, day or _today().isoformat(),
        operator=operator, remark=f"京东POP 订单取消 单{ext}",
    )
    return True, f"已红冲 {orig.code}"


# ---------------------------------------------------------------- 主流程
def run_once(
    key: str | None = None,
    *,
    start: date | None = None,
    end: date | None = None,
    dry_run: bool = False,
    trigger: str = "手动",
    account: str = "",
    lock_wait: float = 0,
) -> dict[str, Any]:
    """跑一轮（指定分仓；key=None 时遍历所有启用分仓）。dry_run=True 只算不建单。"""
    if key:
        keys = [key]
    else:
        from ..database import get_warehouses

        keys = [w.get("key") for w in get_warehouses() if w.get("key")]
    results = []
    for k in keys:
        results.append(_run_with_retry(k, start=start, end=end, dry_run=dry_run,
                                       trigger=trigger, account=account, lock_wait=lock_wait))
    return results[0] if key and results else {"ok": True, "results": results}


# 聚水潭批量导入 / 自动备份 与 POP 导入可能撞在同一分钟写库；
# SQLite 会报 database is locked，别让整晚的单白丢 —— 等一会儿整轮重跑（幂等）。
_LOCK_HINTS = ("database is locked", "database table is locked", "database schema is locked")


def _wait_jst_idle(max_wait: int = 1800) -> None:
    """聚水潭自动出库正在写库时先等它跑完（它一次写几千行，会长时间占着写锁）。"""
    try:
        from ..jst import runner as jst_runner
    except Exception:  # noqa: BLE001
        return
    deadline = time.time() + max_wait
    warned = False
    while time.time() < deadline:
        try:
            if not jst_runner.status().get("running"):
                return
        except Exception:  # noqa: BLE001
            return
        if not warned:
            print("[京麦POP] 聚水潭自动出库正在写库，先等它结束再导（避免 database is locked）", flush=True)
            warned = True
        time.sleep(20)


def _run_with_retry(key: str, *, attempts: int = 4, **kwargs) -> dict[str, Any]:
    if not kwargs.get("dry_run"):
        _wait_jst_idle()
    last: dict[str, Any] = {}
    for i in range(attempts):
        last = _run_warehouse(key, **kwargs)
        if last.get("ok") is not False:
            return last
        err = str(last.get("error") or "").lower()
        if not any(h in err for h in _LOCK_HINTS):
            return last
        if i < attempts - 1:
            wait = 20 * (2 ** i)
            print(f"[京麦POP] {key} 写库被占用，{wait} 秒后重试（{i + 1}/{attempts - 1}）", flush=True)
            time.sleep(wait)
    return last


# ---------------------------------------------------------------- 跨仓路由
# 一个 POP 店的订单，商品可能建在不同分仓（商品「仓储方」填了店铺标识）。
# 规则：按京东 skuId 在所有分仓里找「仓储方含本店标识」的商品，落在哪个仓就从哪个仓出库；
#       找不到（没建档 / 没填仓储方 / 多个仓都有）→ 整单进待办，不建半张单。
def _marker_of(acc: dict) -> str:
    return (acc.get("marker") or acc.get("customer") or acc.get("label")
            or acc.get("account") or "").strip()


def _collect_skus(rows: list[dict]) -> list[str]:
    out: dict[str, None] = {}
    for o in rows:
        for it in o.get("items") or []:
            sku = str(it.get("skuId") or "").strip()
            if sku:
                out[sku] = None
    return list(out)


def _index_products(dbs: dict[str, Any], skus: list[str], marker: str) -> dict[str, dict[str, Product]]:
    """sku → {分仓 key: 商品}，只收「仓储方含店铺标识」的商品。"""
    idx: dict[str, dict[str, Product]] = {}
    want = {s for s in skus if s}
    if not want:
        return idx
    ordered = sorted(want)
    for key, db in dbs.items():
        found: dict[str, Product] = {}
        for p in db.execute(select(Product).where(Product.code.in_(ordered))).scalars():
            if p.code:
                found[str(p.code)] = p
        # 多端商品：codes=[{code, shop}] 里挂的编码
        for p in db.execute(select(Product).where(Product.multi_code.is_(True))).scalars():
            for it in (p.codes or []):
                if not isinstance(it, dict):
                    continue
                c = str(it.get("code") or "").strip()
                if c in want and c not in found:
                    found[c] = p
        # 人工在「待办」里指过的映射（source=jdpop）
        for m in db.execute(select(CodeMapping).where(
                CodeMapping.source == "jdpop", CodeMapping.external_code.in_(ordered))).scalars():
            if m.external_code in found or not m.product_id:
                continue
            p = db.get(Product, m.product_id)
            if p:
                found[m.external_code] = p
        for sku, p in found.items():
            if marker and marker not in (p.warehouse_party or ""):
                continue
            idx.setdefault(sku, {})[key] = p
    return idx


def _route_order(order: dict, index: dict[str, dict[str, Product]],
                 marker: str) -> tuple[dict[str, dict[str, Product]], list[dict]]:
    """订单 → ({目标分仓: {sku: 商品}}, 未匹配明细)。

    一个京东订单里的商品可能分别建在不同仓（如 玉米 在奥斯迪仓、蔬菜 在昆明仓），
    这种跨仓单按仓拆成多张出库单（金额按各自商品分摊），不再整单拦下。
    """
    groups: dict[str, dict[str, Product]] = {}
    bad: list[dict] = []
    for it in order.get("items") or []:
        if not isinstance(it, dict):
            continue
        sku = str(it.get("skuId") or "").strip()
        name = str(it.get("name") or "").strip()
        if not sku:
            continue
        cands = index.get(sku) or {}
        if not cands:
            bad.append({"sku": sku, "name": name,
                        "reason": f"没有「仓储方含 {marker or '店铺标识'}」的商品（缺建档或没填仓储方）"})
            continue
        # 保留停用记录用于说明原因，但只允许启用商品参与出库路由。
        active = {key: p for key, p in cands.items() if p.is_active is not False}
        if not active:
            bad.append({"sku": sku, "name": name, "reason": "匹配的商品已停用，未建单"})
            continue
        cands = active
        if len(cands) > 1:
            bad.append({"sku": sku, "name": name,
                        "reason": "多个仓都有这个商品（" + "、".join(sorted(cands)) + "），请只保留一个仓的标识"})
            continue
        key = next(iter(cands))
        groups.setdefault(key, {})[sku] = cands[key]
    if bad:
        return {}, bad
    return groups, []


def _reverse_canceled_any(dbs: dict[str, Any], order: dict, operator: str,
                          day: str) -> tuple[int, str]:
    """在所有分仓找原单并红冲（跨仓拆单时会有多张），返回 (红冲张数, 说明)。"""
    done = 0
    msgs: list[str] = []
    for _key, db in dbs.items():
        ok, msg = _reverse_canceled(db, order, operator, day=day)
        if ok:
            done += 1
        elif msg:
            msgs.append(msg)
    if done:
        return done, f"已红冲 {done} 张"
    return 0, (msgs[0] if msgs else "")


def _run_warehouse(key: str, *, start=None, end=None, dry_run=False,
                   trigger="手动", account="", lock_wait: float = 0) -> dict[str, Any]:
    cfg = st.wh_of(st.load(), key)
    accounts = cfg.get("accounts") or []
    if account:
        accounts = [a for a in accounts if a.get("account") == account]
    if not accounts:
        return {"ok": False, "error": "本分仓还没有配置 POP 店铺账号（京麦模块）"}

    deadline = time.time() + max(0.0, float(lock_wait or 0))
    while True:
        with _JOB_LOCK:
            if not STATE["running"]:
                STATE.update({
                    "running": True, "warehouse": key, "trigger": trigger, "step": "开始",
                    "message": "", "ok": None, "error": None, "stats": {},
                    "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "finished_at": None,
                })
                break
        if lock_wait <= 0 or time.time() >= deadline:
            return {"ok": False, "error": "已有一轮 POP 导入在执行中"}
        time.sleep(1.0)

    # 业务日窗口：默认「最后一个完整业务日」往前推 days 天（16:00 切日时 19:40 跑 = 今天为止）
    cutoff = int(cfg.get("day_cutoff_hour") or 0)
    end_d = end or _last_complete_biz(datetime.now(), cutoff)
    start_d = start or (end_d - timedelta(days=max(1, int(cfg.get("days") or 7)) - 1))
    # 抓取用的时间边界：业务日首日的前一天 cutoff 点 → 末日 cutoff 点（如昨天16:00 ~ 今天16:00）
    if cutoff > 0:
        fetch_from = start_d - timedelta(days=1)
        st_time, et_time = f"{cutoff:02d}:00:00", f"{cutoff:02d}:00:00"
    else:
        fetch_from = start_d
        st_time, et_time = "00:00:00", "23:59:59"
    window_text = (f"业务日 {_iso(start_d)} ~ {_iso(end_d)}"
                   + (f"（{cutoff}:00 切日）" if cutoff else ""))
    stats = {"orders": 0, "created": 0, "duplicate_skipped": 0, "status_skipped": 0,
             "unmapped": 0, "reversed": 0, "failed": 0, "dry_run": 0, "by_warehouse": {}}
    warnings: list[str] = []
    failed: list[dict] = []
    unmapped: dict[str, dict] = {}
    flapped: list[str] = []   # 已红冲过、状态又变回可导入的订单：不自动重建，进待办
    missing_days: list[str] = []
    dbs: dict[str, Any] = {}
    try:
        from ..database import get_warehouses
        from ..jst.runner import _operator_user

        for w in get_warehouses():
            k = w.get("key")
            if k:
                dbs[k] = get_sessionmaker(k)()
        if key not in dbs:
            dbs[key] = get_sessionmaker(key)()
        owner_db = dbs[key]

        op_cache: dict[str, str] = {}

        def _op_of(k: str) -> str:
            if k not in op_cache:
                name = getattr(_operator_user(dbs[k], cfg.get("operator") or ""), "name", "")
                op_cache[k] = name or "自动出库"
            return op_cache[k]

        group = f"pop{datetime.now():%Y%m%d}{uuid.uuid4().hex[:6]}"
        affected: dict[str, list[int]] = {k: [] for k in dbs}
        # 已取消(29) 永远不导入（它只用于红冲判断），这里再兜一道，防止配置里误勾
        statuses = {int(x) for x in (cfg.get("statuses") or [16, 19])} - {29}
        auto_reverse = bool(cfg.get("auto_reverse", True))

        for acc in accounts:
            acct = acc.get("account") or ""
            customer = (acc.get("customer") or acc.get("label") or acct).strip()
            marker = _marker_of(acc)
            _set_state(step=f"拉取 {acct} 订单", message=f"{start_d} ~ {end_d}")
            data = client.fetch_orders(_iso(fetch_from), _iso(end_d), start_time=st_time,
                                       end_time=et_time, account=acct,
                                       url=st.service_url())
            if not data.get("ok"):
                failed.append({"account": acct, "reason": data.get("error") or "拉取失败"})
                continue
            missing_days += [str(d) for d in (data.get("missingDays") or [])]
            rows = [r for r in (data.get("rows") or []) if isinstance(r, dict)]
            stats["orders"] += len(rows)
            if not rows:
                continue

            # 跨仓商品索引 + 各仓已建单平台单号（跨仓拆单时同一单号会分别在 2 个仓出现）
            index = _index_products(dbs, _collect_skus(rows), marker)
            ids = [str(r.get("orderId") or "").strip() for r in rows if r.get("orderId")]
            existing_by_wh: dict[str, set[str]] = {k: set() for k in dbs}
            for k, s in dbs.items():
                for part in _chunks(sorted(set(ids))):
                    existing_by_wh[k] |= set(s.execute(
                        select(Outbound.external_no).where(Outbound.external_no.in_(part))
                    ).scalars())

            def _mark_flapped(oid: str) -> None:
                """之前红冲过、现在又变成可导入状态（取消→又出库）：不自动重建单。"""
                for s in dbs.values():
                    orig = s.scalar(select(Outbound).where(
                        Outbound.external_no == oid, Outbound.is_return.is_(False)))
                    if orig and s.scalar(select(Outbound.id).where(
                            Outbound.return_of_id == orig.id)):
                        flapped.append(oid)
                        return

            for order in rows:
                ext = str(order.get("orderId") or "").strip()
                try:
                    code = int(order.get("statusCode") or 0)
                except (TypeError, ValueError):
                    code = 0
                # 按业务日归集：窗口边界外（如今天 16:00 之后下的单，属于明天）不导
                biz = _biz_date(order, cutoff)
                if cutoff > 0 and not (_iso(start_d) <= biz <= _iso(end_d)):
                    stats["status_skipped"] += 1
                    continue
                if code in statuses:
                    if not ext:
                        continue
                    groups, bad = _route_order(order, index, marker)
                    if bad:
                        for b in bad:
                            d = unmapped.setdefault(b["sku"] or f"_o{ext}", {
                                "sku": b["sku"], "name": b["name"], "count": 0,
                                "orders": [], "reason": b.get("reason", "")})
                            d["count"] += 1
                            if not d.get("reason") and b.get("reason"):
                                d["reason"] = b["reason"]
                            if ext and ext not in d["orders"]:
                                d["orders"].append(ext)
                        stats["unmapped"] += 1
                        continue
                    if not groups:
                        stats["status_skipped"] += 1
                        continue
                    # 跨仓单按仓拆：只补还没建过的那部分
                    todo = [k for k in groups if ext not in existing_by_wh.get(k, set())]
                    if not todo:
                        stats["duplicate_skipped"] += 1
                        _mark_flapped(ext)
                        continue
                    for wh in todo:
                        resolved = groups[wh]
                        sub_items = [
                            it for it in (order.get("items") or [])
                            if isinstance(it, dict)
                            and str(it.get("skuId") or "").strip() in resolved
                        ]
                        sub = {**order, "items": sub_items}
                        tdb = dbs[wh]
                        t_op = _op_of(wh)
                        payload, bad2 = _build_payload(tdb, sub, cfg, customer, t_op,
                                                       day=biz, resolved=resolved)
                        if bad2:
                            for b in bad2:
                                d = unmapped.setdefault(b["sku"] or b["name"], {
                                    "sku": b["sku"], "name": b["name"], "count": 0, "orders": [],
                                    "reason": b.get("reason", "")})
                                d["count"] += 1
                                if ext and ext not in d["orders"]:
                                    d["orders"].append(ext)
                            stats["unmapped"] += 1
                            continue
                        if not payload:
                            continue
                        if dry_run:
                            stats["dry_run"] += 1
                            continue
                        rec, warns = create_outbound(
                            tdb, payload, operator=t_op, import_group=group,
                            defer_recompute=True, affected_out=affected[wh],
                        )
                        tdb.flush()
                        stats["created"] += 1
                        stats["by_warehouse"][wh] = stats["by_warehouse"].get(wh, 0) + 1
                        existing_by_wh[wh].add(ext)
                        for w in warns:
                            warnings.append(f"{rec.code}: {w}")
                elif code == 29 and auto_reverse:
                    stats["status_skipped"] += 1
                    if dry_run:
                        continue
                    cnt, msg = _reverse_canceled_any(dbs, order, _op_of(key), _iso(end_d))
                    if cnt:
                        stats["reversed"] += cnt
                    elif msg and "已红冲过" not in msg:
                        warnings.append(f"单{ext} 取消：{msg}")
                else:
                    stats["status_skipped"] += 1

        for k, pids in affected.items():
            for pid in dict.fromkeys(pids):
                recompute_product(dbs[k], pid)
        for s in dbs.values():
            if dry_run:
                s.rollback()
            else:
                s.commit()

        if unmapped:
            st.upsert_pending(key, {
                "type": "pop_unmapped",
                "title": "POP 订单有商品没对上系统商品",
                "message": (f"{len(unmapped)} 种京东 SKU 建单失败，对应订单已跳过（未建单）；"
                            f"建档时把商品「仓储方」填成店铺名，系统就会从那个仓出库"),
                "items": sorted(unmapped.values(), key=lambda x: -x["count"]),
            })
        else:
            # 本轮已经全部匹配上：把之前那条「未匹配」待办自动收掉，别一直挂着吓人
            for t in st.pending_open(key):
                if t.get("type") == "pop_unmapped":
                    st.close_pending(key, t.get("id"), status="done", note="本轮已全部匹配")
        if flapped:
            st.upsert_pending(key, {
                "type": "pop_flap",
                "title": "POP 订单取消红冲后又变回已出库",
                "message": "这些订单已经红冲过，系统不会自动重新建单，请人工确认要不要补一张",
                "items": [{"sku": "", "name": f"单{x}", "count": 1, "orders": [x]}
                          for x in sorted(set(flapped))[:50]],
            })
            stats["flapped"] = len(set(flapped))
        if missing_days:
            warnings.append("jdfenxi 有未抓取日期：" + "、".join(sorted(set(missing_days))[:7]))
        if cutoff > 0 and _iso(fetch_from) in set(missing_days):
            # 业务日 = 前一天 cutoff 点起，最早那天要用到「前一天」的缓存；jdfenxi 只留 9 天左右，
            # 首轮补历史时这一段可能缺失 → 明确告警，别让人以为那天的单少了是没下单
            warnings.append(
                f"缺 {_iso(fetch_from)} 缓存：最早业务日 {_iso(start_d)} 只统计了 "
                f"{cutoff}:00 之后的订单（可把「每次拉几天」调小后再补）")

        wh_bits = "，".join(f"{k} {n} 张" for k, n in sorted(stats["by_warehouse"].items()))
        entry = {
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger, "ok": not failed, "warehouse": key,
            "window": window_text,
            "stats": stats,
            "message": (f"新建 {stats['created']} 张" + (f"（{wh_bits}）" if wh_bits else "")
                        + f"，跳过重复 {stats['duplicate_skipped']}，"
                        f"红冲 {stats['reversed']}，未匹配 {stats['unmapped']}"
                        + (f"，状态反复 {stats.get('flapped')}" if stats.get("flapped") else "")),
            "warnings": warnings[:20],
            "failed": failed[:20],
        }
        st.record_run(key, entry, update_last=not dry_run)
        out = {"ok": not failed, **entry}
        _set_state(running=False, ok=out["ok"], step="完成", stats=stats,
                   message=out["message"], error=None,
                   finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        return out
    except Exception as exc:  # noqa: BLE001 - 定时线程不能因单仓异常退出
        err = f"{type(exc).__name__}: {exc}"
        st.record_run(key, {
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger, "ok": False, "warehouse": key, "stats": stats,
            "window": window_text, "message": "执行失败", "error": err,
        })
        _set_state(running=False, ok=False, step="失败", error=err,
                   finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        return {"ok": False, "error": err}
    finally:
        for s in dbs.values():
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- 连通检测
def check(url: str = "") -> dict[str, Any]:
    """探测 jdfenxi 是否可达，并回带最近 3 天的缓存情况（只读，不触发抓取）。"""
    stt = client.fetch_status(url)
    end = _today()
    start = end - timedelta(days=2)
    data = client.fetch_orders(_iso(start), _iso(end), url=url)
    if not data.get("ok"):
        return {"ok": False, "message": data.get("error") or "连接失败",
                "running": bool(stt.get("running")), "status": stt}
    return {
        "ok": True,
        "message": (f"连接正常：{data.get('label') or data.get('account') or ''} · "
                    f"已缓存 {data.get('cachedDays') or 0} 天"
                    + (f"，未抓取 {len(data.get('missingDays') or [])} 天"
                       if data.get("missingDays") else "")),
        "accounts": data.get("accounts") or [],
        "cached_days": data.get("cachedDays") or 0,
        "missing_days": data.get("missingDays") or [],
        "running": bool(stt.get("running")),
        "status": stt,
    }


# ---------------------------------------------------------------- 定时调度
_scheduler_started = False
_sched_lock = threading.Lock()


def start_scheduler() -> None:
    """启动 POP 导入定时线程（幂等）。"""
    global _scheduler_started
    with _sched_lock:
        if _scheduler_started:
            return
        _scheduler_started = True
    threading.Thread(target=_loop, name="pop-scheduler", daemon=True).start()


def scheduler_alive() -> bool:
    if not _scheduler_started:
        return False
    return any(t.name == "pop-scheduler" and t.is_alive() for t in threading.enumerate())


def _loop() -> None:
    while True:
        try:
            _tick(datetime.now())
        except Exception:  # noqa: BLE001 - 调度线程不能因单次异常退出
            pass
        time.sleep(20)


def _jitter_seconds(key: str, day: str, slot_text: str, span: int) -> int:
    """按 (分仓, 日期, 定时点) 生成稳定偏移秒数，范围 [-span, +span]（与聚水潭自动出库同一套做法）。"""
    if span <= 0:
        return 0
    h = int(hashlib.md5(f"pop|{key}|{day}|{slot_text}".encode()).hexdigest()[:8], 16)
    return (h % (2 * span + 1)) - span


def next_runs_with_jitter(key: str, wh: dict[str, Any], limit: int = 3) -> list[str]:
    """界面展示用的「接下来几次实际执行时间」（已含抖动）。"""
    from ..jst.config import parse_schedule

    span = int(wh.get("jitter_minutes") or 0) * 60
    try:
        parsed = parse_schedule(wh.get("schedule") or [])
    except ValueError:
        return []
    now = datetime.now()
    out: list[datetime] = []
    for day_offset in range(0, 8):
        day = now.date().fromordinal(now.date().toordinal() + day_offset)
        day_str = f"{day:%Y-%m-%d}"
        for s in parsed:
            base = datetime(day.year, day.month, day.day, s.hour, s.minute)
            off = _jitter_seconds(key, day_str, f"{day_str} {s.hour:02d}:{s.minute:02d}", span)
            target = base + timedelta(seconds=off)
            if target.date() != base.date():
                target = base
            if target > now:
                out.append(target)
        if len(out) >= limit:
            break
    return [f"{t:%Y-%m-%d %H:%M}" for t in sorted(out)[:limit]]


def _tick(now: datetime) -> None:
    from ..jst.config import parse_schedule

    day = f"{now:%Y-%m-%d}"
    d = st.load()
    # 全店只有一份「生效配置」：第一个配了 POP 账号的分仓。其余分仓即使残留账号/定时也不跑，
    # 避免同一个店被两个分仓各导一遍（页面在任意分仓编辑，存的也是这份配置）。
    owner = next((k for k, v in (d.get("warehouses") or {}).items()
                  if isinstance(v, dict) and (v.get("accounts") or [])), "")
    for key in list((d.get("warehouses") or {}).keys()):
        if owner and key != owner:
            continue
        wh = st.wh_of(d, key)
        if not wh.get("enabled") or not wh.get("accounts"):
            continue
        try:
            slots = parse_schedule(wh.get("schedule") or [])
        except ValueError:
            continue
        span = int(wh.get("jitter_minutes") or 0) * 60
        for slot in slots:
            stamp = f"{day} {slot.hour:02d}:{slot.minute:02d}"
            base = now.replace(hour=slot.hour, minute=slot.minute, second=0, microsecond=0)
            target = base + timedelta(seconds=_jitter_seconds(key, day, stamp, span))
            if target.date() != now.date():
                target = base
            if now < target or (now - target).total_seconds() >= 60:
                continue  # 还没到点 / 已错过这一分钟（不补跑，次日窗口会自动覆盖）
            if STATE["running"]:
                continue
            if not st.mark_slot(key, stamp, day):
                continue
            threading.Thread(
                target=_run_with_retry, args=(key,),
                kwargs={"trigger": "定时"}, name=f"pop-run-{key}", daemon=True,
            ).start()
    st.prune_slots(day)
