"""对外只读接口：给京东投放工具（JD_AdOperation）提供「按 SKU 的单件成本」口径。

对方的成本表（config/costs.json）要每个京东 SKU 的单件供货价/运费/扣点/包材/人工/退货率，
用来算保本 ROI。这里把 ERP 已经算好的数据按京东 skuId 汇总成同一份结构对外输出。

SKU 口径（两边靠这个对上）：
- **订单商品**：``products.code`` 存的就是京东 skuId。单件结算收入 = 出库明细 ``amount``
  （卖家实收，即京东结算给我们的钱）÷ 件数。
- **多端商品（多店铺）**：同一规格在多个店铺各有一个 skuId 时，在商品上开启「多端商品」并维护
  ``codes=[{code, shop}]``。出库单的店铺（= 客户名）命中哪个 shop，销量/结算额就归到那个 code：
  每个 SKU 拿到的是**自己店铺**的结算价与成本，不是几家店的混合均价；
  没匹配到店铺的订单归主编码 ``products.code``（主编码为空时归第一条编码）。
- **入仓品**：``warehouse_products.sku`` 也是京东 skuId，入仓单的收入就是京东向我们下的
  采购单，毛利 = 收入 − 商品成本 − 运费 − 随货包材成本；对外输出时 ``package`` = 随货包材
  + 资料上的**固定成本**（每袋打包费 / 难量化的包材或额外费用），并另给 ``fixed`` 字段便于核对。

分仓：对方不需要感知分仓，这里跨全部分仓合并后按 skuId 汇总（分仓是各自独立的账套，
但同一 SKU 的结算口径一致，合并后覆盖面更全）。

鉴权：请求头 ``X-Api-Token: <token>``（也兼容 ``Authorization: Bearer <token>``）。
令牌读 ``config.local.json`` 的 ``open_api.token``（本机私有、已 gitignore）；
未配置时本接口返回 503，不会无鉴权裸奔。

令牌连续错误按客户端 IP 分级锁定（复用 app/login_guard.py 的规则：每累计 3 次失败依次等待
1 分钟 → 3 分钟 → 5 分钟 → 1 小时 → 24 小时），锁定期内即使令牌正确也一律拒绝。
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Request
from sqlalchemy import and_, case, func, literal, select
from sqlalchemy.orm import Session

from .. import login_guard as guard
from ..config import load_rules
from ..database import DATA_DIR, get_sessionmaker, get_warehouses, warehouse_db_path
from ..maintenance import client_ip
from ..models import Outbound, OutboundLine, Product, WarehouseIn, WarehouseProduct
from .report import _HEAVY_GATE, _summary_of
# 入仓品的随货包材结算与「入仓品扣点」都只有一处实现（warehouse_in），这里复用它算每袋包材成本
from .warehouse_in import _settle_pack_items, _warehouse_deduction

router = APIRouter(prefix="/api/open", tags=["open"])

JSON_DIR = Path(__file__).resolve().parent.parent.parent / "json"
DEFAULTS_FILE = JSON_DIR / "sku_cost_defaults.json"

# 兜底默认值：JSON 配置缺失时的出厂口径（运费 5 元、扣点 0、退货率 5%）
FALLBACK_DEFAULTS = {
    "shipping": 5.0,
    "platformRate": 0.0,
    "package": 0.0,
    "labor": 0.0,
    "returnRate": 0.05,
}

PAID = "paid"

# 进程内短缓存：仅供「快照未就绪」时的实时回退链路使用（快照就绪后走独立快照库）
_CACHE: dict = {}
# 单仓汇总结果缓存（key = (date_from, date_to)）：方案 B 每次请求要用「区间」+「全量」两份
_SUMMARY_CACHE: dict = {}
_CACHE_TTL = timedelta(minutes=10)
# 全量历史汇总（date_from/date_to 都为空）要扫全部分仓全部历史，实测 ~30 秒、瞬时 +100MB，
# 是最重的 key：单独给 1 小时缓存。
_FULL_SUMMARY_TTL = timedelta(hours=1)
_COLLECT_LOCK = threading.Lock()
_COLLECT_INFLIGHT: dict = {}
# 旧版后台预热（仅保留给回退链路，不再随服务启动；服务改为启动日粒度快照同步线程）
_WARM_START_DELAY_S = 20.0
_WARM_INTERVAL_S = 900.0

# ---------------- 日粒度独立快照库 ----------------
# 对外成本/毛利接口的只读数据源：按「分仓 × 日期 × SKU」存销售日汇总与入仓日汇总，
# 与业务 SQLite 库物理隔离（data/openapi_snapshot.db），由后台线程按业务库变更增量重建。
# 快照是派生缓存：不参与业务备份；删除后会自动全量重建；schema 升级也会自动重建。
SNAPSHOT_PATH = DATA_DIR / "openapi_snapshot.db"
_SNAPSHOT_SCHEMA_VERSION = "1"
_SNAPSHOT_SYNC_INTERVAL_S = 60.0       # 后台检查业务库变更的间隔（秒）
_SNAPSHOT_SYNC_START_DELAY_S = 3.0     # 启动后首轮同步延迟
# 同步串行锁（允许同一线程内重入，init 也复用这把锁）
_SNAPSHOT_SYNC_LOCK = threading.RLock()
_SNAPSHOT_WAKE = threading.Event()
_SNAPSHOT_THREAD_STARTED = False
# 每个分仓一个常驻监听连接：PRAGMA data_version 变化才触发指纹扫描/重建
_SNAPSHOT_WATCHERS: dict[str, dict] = {}


def invalidate_cache() -> None:
    """清空进程内汇总/响应缓存，并尽快触发一次快照同步（商品编码/多端分档变更后调用）。"""
    _CACHE.clear()
    _SUMMARY_CACHE.clear()
    _SNAPSHOT_WAKE.set()


def _configured_token() -> str:
    return str((load_rules().get("open_api") or {}).get("token") or "").strip()


def _require_token(request: Request, x_api_token: str, authorization: str) -> None:
    """校验令牌；错误按客户端 IP 复用登录那套分级锁定（见 app/login_guard.py）。

    - 未配置令牌 → 503（服务端配置问题，不计入失败）；
    - 该 IP 处于锁定期 → 429，并给出剩余时长；
    - 令牌缺失/错误 → 记一次失败，到档位返回 429，否则 401；
    - 校验通过 → 清零该 IP 的失败计数。
    """
    expected = _configured_token()
    if not expected:
        raise HTTPException(503, "未配置 open_api.token，接口未开放")
    ip = client_ip(request) or "-"
    left = guard.locked_left(guard.SCOPE_OPEN_API, ip)
    if left:
        raise HTTPException(
            429, f"Token 连续错误次数过多，该 IP 已锁定 {guard.humanize(left)}，请稍后再试"
        )
    got = (x_api_token or "").strip()
    if not got and authorization.lower().startswith("bearer "):
        got = authorization[7:].strip()
    if not got or got != expected:
        wait = guard.record_fail(guard.SCOPE_OPEN_API, ip)
        if wait:
            raise HTTPException(
                429, f"Token 连续错误次数过多，该 IP 已锁定 {guard.humanize(wait)}，请稍后再试"
            )
        raise HTTPException(401, "Token 无效")
    guard.reset(guard.SCOPE_OPEN_API, ip)


def _norm_date(raw: str, field: str) -> str:
    """把各种写法统一成 ``YYYY-MM-DD``；空串原样返回。

    **这个函数是必需的，不是严谨癖**：出库日期在库里就是 ``YYYY-MM-DD`` 字符串，
    区间过滤走的是字符串比较。调用方若传 ``2026-10-1``（缺前导零），
    ``'2026-10-06' >= '2026-10-1'`` 会因为第 9 位 '0' < '1' 判为假，
    于是 10-01~10-09 的数据被整段过滤掉，区间看起来「没有出库」。
    支持 ``2026-10-1`` / ``2026/10/1`` / ``2026.10.1`` / ``20261001``。
    """
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s) or re.fullmatch(r"(\d{4})(\d{2})(\d{2})", s)
    if not m:
        raise HTTPException(422, f"{field} 日期格式应为 YYYY-MM-DD（可省略前导零），收到：{raw}")
    y, mo, d = (int(x) for x in m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError as e:
        raise HTTPException(422, f"{field} 日期无效：{raw}（{e}）")


def _defaults() -> dict:
    """全店默认成本：可在 backend/json/sku_cost_defaults.json 里维护（缺项回落到出厂默认）。"""
    out = dict(FALLBACK_DEFAULTS)
    try:
        data = json.loads(DEFAULTS_FILE.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            for k in out:
                v = data.get(k)
                if isinstance(v, (int, float)):
                    out[k] = v
    except Exception:  # noqa: BLE001 - 配置缺失/损坏都用出厂默认，不影响接口
        pass
    return out


# ---------------- 订单商品（聚水潭出库单） ----------------
def _code_entries(db: Session) -> dict[int, dict]:
    """商品 id → 编码清单：[{code, shop, price, label}]（主编码 shop 为空 = 通用兜底编码）。

    多端商品（``multi_code``）的额外编码支持：
    - 店铺名 ``shop``：按出库单的店铺（= 客户名）归集；
    - 参考采购价 ``price`` + 档位名 ``label``（如一般货/中等货/优质货）：
      同店铺（或通用）命中多条带价格的编码时，按单件扣点前成交价就近归入最接近的参考价档位。
    """
    out: dict[int, dict] = {}
    for p in db.execute(select(Product)).scalars():
        main = (p.code or "").strip()
        multi = bool(getattr(p, "multi_code", False))
        items: list[dict] = []
        if multi:
            for it in (getattr(p, "codes", None) or []):
                if not isinstance(it, dict):
                    continue
                c = str(it.get("code") or "").strip()
                s = str(it.get("shop") or "").strip()
                lbl = str(it.get("label") or "").strip()
                try:
                    pv = float(it.get("price") or 0)
                except (TypeError, ValueError):
                    pv = 0.0
                pr = pv if pv > 0 else None
                if c and all(c != x["code"] for x in items):
                    items.append({"code": c, "shop": s, "price": pr, "label": lbl})
        # 主编码的店铺/价格档位绑定可能写在 codes 里（用户把主编码也登记了一条）——要完整保留，不能丢掉
        main_it = next((x for x in items if x["code"] == main), None)
        entries: list[dict] = []
        if main:
            entries.append({
                "code": main,
                "shop": main_it["shop"] if main_it else "",
                "price": main_it["price"] if main_it else None,
                "label": main_it["label"] if main_it else "",
            })
        for it in items:
            if it["code"] != main:
                entries.append(it)
        du = (p.default_unit or p.base_unit or "").strip()
        factor = float((p.conversions or {}).get(du) or 1) or 1.0
        has_price_tiers = multi and sum(1 for e in entries if (e.get("price") or 0) > 0) >= 2
        tier_of = {e["code"]: e["label"] for e in entries if e.get("label")}
        out[p.id] = {
            "entries": entries,
            "multi": multi,
            "factor": factor,
            "has_price_tiers": has_price_tiers,
            "tier_of": tier_of,
        }
    return out


def _norm_shop(s: str) -> str:
    """店铺名归一：去所有空白 + 小写（出库单里常写成「梓云茶蔬菜源头直发京东自营专区」这种全名）。"""
    return re.sub(r"\s+", "", str(s or "")).lower()


def _pick_by_price(cands: list[dict], unit_price: float | None) -> str:
    """同店铺/通用候选组内有多条编码时，若 ≥2 条配置了参考采购价且有正向单价，则就近匹配档位。"""
    if len(cands) == 1:
        return cands[0]["code"]
    if unit_price is not None and unit_price > 0:
        priced = [e for e in cands if (e.get("price") or 0) > 0]
        if len(priced) >= 2:
            best = min(priced, key=lambda e: (abs(float(e["price"]) - unit_price), float(e["price"])))
            return best["code"]
    return cands[0]["code"]


def _pick_code(info: dict | None, shop: str, unit_price: float | None = None) -> str:
    """按店铺与参考采购价档位挑编码：店铺名一致 → 包含（最长具体名）→ 通用编码 → 全体兜底；
    命中同组多条带参考采购价的编码时，按单件扣点前成交价就近匹配对应档位。
    """
    entries = (info or {}).get("entries") or []
    if not entries:
        return ""
    sn = _norm_shop(shop)
    if sn:
        exact = [e for e in entries if e["shop"] and _norm_shop(e["shop"]) == sn]
        if exact:
            return _pick_by_price(exact, unit_price)
        cands = [
            (len(_norm_shop(e["shop"])), e)
            for e in entries
            if e["shop"] and (_norm_shop(e["shop"]) in sn or sn in _norm_shop(e["shop"]))
        ]
        if cands:
            max_len = max(l for l, _ in cands)
            top = [e for l, e in cands if l == max_len]
            return _pick_by_price(top, unit_price)
    generic = [e for e in entries if not e["shop"]]
    if generic:
        return _pick_by_price(generic, unit_price)
    return _pick_by_price(entries, unit_price)


def _sku_rows_sale(db: Session, date_from: str, date_to: str, key: str) -> dict:
    """按商品编码汇总出库明细 → 单件结算收入 / 运费 / 包材 / 人工 / 扣点。

    直接复用报表的 ``_summary_of``：出库时结算的快递费、包材、人工的归属与分摊规则都在那儿
    （有关联销售商品的直接归它，无归属的按单内销售金额占比分摊），这里不另写一套口径。

    多端商品（同一规格多店铺/多价格档位）传 ``split_shop`` 与 ``price_split_ids`` 让报表把销量
    按店铺与价格档位拆行，再按「店铺 + 单价档位 → 编码」各自归集。
    """
    codes_of = _code_entries(db)
    multi_ids = {pid for pid, info in codes_of.items() if info.get("multi")}
    price_tiered_ids = {pid for pid, info in codes_of.items() if info.get("has_price_tiers")}
    price_code_fn = (
        (lambda pid, shop, ug: _pick_code(codes_of.get(pid), shop, ug))
        if price_tiered_ids else None
    )
    data = _summary_of(
        db, date_from, date_to, key, False,
        split_shop=multi_ids or None,
        price_split_ids=price_tiered_ids or None,
        price_code_fn=price_code_fn,
    )
    out: dict = {}
    for r in data.get("by_product") or []:
        # 入仓台账（备货入库）不是出库销售，由 _sku_rows_warehouse 单独按入仓品 sku 汇总；
        # 它的 product_id 是 warehouse_products.id，与 products.id 可能撞号，不能并进出库 SKU
        if r.get("is_warehouse_in"):
            continue
        pid = r.get("product_id")
        # 价格分档商品优先用 _summary_of 逐行分档解析出的 sku_code；否则按店铺选编码
        code = str(r.get("sku_code") or "").strip()
        if not code:
            code = _pick_code(codes_of.get(pid), r.get("shop") or "")
        if not code:
            code = str(r.get("code") or "").strip()
        if not code:
            continue  # 没填编码的订单商品对不上京东 SKU，跳过
        qty = float(r.get("qty") or 0)
        if not qty:
            continue
        amount = float(r.get("amount") or 0)                # 京东结算给我们的实收（已扣店铺扣点）
        gross = float(r.get("gross_sales") or 0) or amount  # 扣点前销售金额
        d = out.setdefault(code, {
            "_qty": 0.0, "_amount": 0.0, "_gross": 0.0, "_labor": 0.0,
            "_material": 0.0, "_material_only": 0.0, "_other": 0.0,
            "_express": 0.0, "_cogs": 0.0, "_brush": 0.0, "_settle": 0.0,
            "_profit": 0.0, "_name": "", "_tier": "",
        })
        d["_qty"] += qty
        d["_amount"] += amount
        d["_gross"] += gross
        d["_labor"] += float(r.get("labor_cogs") or 0)
        mat = float(r.get("material_cogs") or 0)
        oth = float(r.get("other_cogs") or 0)
        d["_material_only"] += mat
        d["_other"] += oth
        d["_material"] += mat + oth
        d["_express"] += float(r.get("express_cogs") or 0)
        d["_cogs"] += float(r.get("goods_cogs") or 0)
        d["_brush"] += float(r.get("brush_cogs") or 0)
        d["_settle"] += float(r.get("settle_income") or 0)
        # 毛利直接取报表商品行的 gross_profit（= 收入 + 客户代收关联结算 − 总成本，含刷单结算），
        # 口径与财务报表/广告利润「按 SKU」完全一致，不在对外接口另算一套
        d["_profit"] += float(r.get("gross_profit") or 0)
        if not d["_name"]:
            d["_name"] = r.get("name") or ""
        if not d["_tier"]:
            d["_tier"] = ((codes_of.get(pid) or {}).get("tier_of") or {}).get(code, "")

    # 该商品在区间内**实际有出库**的日期范围 + 按日正向有效成交聚合（用来取最近结算日单日价）。
    # 排除退货红冲单（is_return=1）与非正数量行，防止旧价退货污染当日单价或退货日导致除零/负价。
    # 对配置了价格分档的商品，按出库行（OutboundLine.id）拆开，再按单件扣点前成交价归入对应 SKU。
    conds = [
        OutboundLine.line_type == "sale",
        func.coalesce(Outbound.pay_status, PAID) != "unpaid",
    ]
    if date_from:
        conds.append(Outbound.date >= date_from)
    if date_to:
        conds.append(Outbound.date <= date_to)
    shop_expr = func.trim(func.coalesce(Outbound.customer, ""))
    is_normal_sale = and_(
        func.coalesce(Outbound.is_return, 0) == 0,
        OutboundLine.quantity_base > 0,
    )
    gross_expr = case(
        (func.coalesce(OutboundLine.gross_sales, 0) != 0, OutboundLine.gross_sales),
        else_=OutboundLine.amount,
    )
    line_key_expr = (
        case((Product.id.in_(price_tiered_ids), OutboundLine.id), else_=0)
        if price_tiered_ids else literal(0)
    )
    daily: dict[str, dict[str, list[float]]] = {}
    for pid, shop, d_date, _lk, pos_qb, pos_amt, pos_gross, all_qb, all_gross in db.execute(
        select(
            Product.id,
            shop_expr,
            Outbound.date,
            line_key_expr,
            func.coalesce(func.sum(case((is_normal_sale, OutboundLine.quantity_base), else_=0.0)), 0.0),
            func.coalesce(func.sum(case((is_normal_sale, OutboundLine.amount), else_=0.0)), 0.0),
            func.coalesce(func.sum(case((is_normal_sale, gross_expr), else_=0.0)), 0.0),
            func.coalesce(func.sum(OutboundLine.quantity_base), 0.0),
            func.coalesce(func.sum(gross_expr), 0.0),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .join(Product, Product.id == OutboundLine.product_id)
        .where(*conds)
        .group_by(Product.id, shop_expr, Outbound.date, line_key_expr)
    ):
        info = codes_of.get(pid)
        factor = float((info or {}).get("factor") or 1.0) or 1.0
        q_day = float(pos_qb or 0.0) / factor
        unit_g: float | None = None
        if pid in price_tiered_ids:
            if q_day > 0:
                g_val = float(pos_gross or 0.0) or float(pos_amt or 0.0)
                if g_val > 0:
                    unit_g = abs(g_val) / q_day
            elif float(all_qb or 0.0) != 0:
                q_all = abs(float(all_qb or 0.0)) / factor
                g_all = abs(float(all_gross or 0.0))
                if q_all > 0 and g_all > 0:
                    unit_g = g_all / q_all
        code = _pick_code(info, shop, unit_g)
        d = out.get(code)
        if d is None:
            continue
        dt_s = d_date or ""
        if dt_s:
            cur0, cur1 = d.get("_firstDate") or "", d.get("_lastDate") or ""
            d["_firstDate"] = min(x for x in (cur0, dt_s) if x) if (cur0 or dt_s) else ""
            d["_lastDate"] = max(cur1, dt_s)
        if q_day > 0:
            slot = daily.setdefault(code, {}).setdefault(dt_s, [0.0, 0.0, 0.0])
            slot[0] += q_day
            slot[1] += float(pos_amt or 0.0)
            slot[2] += float(pos_gross or 0.0)
    for code, by_day in daily.items():
        d = out.get(code)
        if d is None:
            continue
        # 按日期倒序取最近一个「有正向成交且金额非 0」的结算日（跳过 0 元赠品日/纯退货日）
        for dt_s in sorted(by_day.keys(), reverse=True):
            q_day, a_day, g_day = by_day[dt_s]
            if q_day > 0 and (g_day > 0 or a_day > 0):
                d["_priceDate"] = dt_s
                d["_latestQty"] = q_day
                d["_latestAmount"] = a_day
                d["_latestGross"] = g_day
                break
    return out


# ---------------- 入仓品 ----------------
def _sku_rows_warehouse(db: Session) -> dict:
    """按入仓品 sku 汇总 → 每袋结算收入（京东采购价）/ 资料运费 / 包材 / 固定成本 / 毛利率。

    注：``_freight``（实际结算运费）只留作内部参考；对外 shipping 取 ``_freightFallback``
    （入仓品资料上的「运费(元/袋)」），见 ``_warehouse_item``。
    

    两条来源（缺一不可，否则「只建了入仓品资料、还没录入仓记录」的仓会查不到任何东西）：
    1. **入仓记录**（``warehouse_ins``）：真实结算，带扣点/运费/包材快照，优先；
    2. **入仓品资料**（``warehouse_products``）：有记录的商品跳过；没记录的用资料上的
       采购价/运费 + 「入仓品」扣点 + 随货包材清单兜底，单价按「1 袋」虚拟基准算，
       输出时标 ``_period=spec``（资料价，不是实际结算价），销量记 0。
    """
    rows = db.execute(
        select(
            WarehouseProduct.sku,
            func.coalesce(func.sum(WarehouseIn.quantity), 0.0),
            func.coalesce(func.sum(WarehouseIn.amount), 0.0),   # 收入（已扣点）
            func.coalesce(func.sum(WarehouseIn.unit_price * WarehouseIn.quantity), 0.0),  # 扣点前采购价
            func.coalesce(func.sum(WarehouseIn.freight_total), 0.0),
            func.coalesce(func.sum(WarehouseIn.pack_cost), 0.0),
            # 固定成本（元/袋）：取入仓品资料上的**当前值** × 该条入仓记录的袋数（没关联资料按 0）。
            # 它是一项按袋设置的成本（不是逐单结算），所以老记录也按现在的资料口径带上；
            # 入仓记录自己的毛利用的是入库当时的快照（fixed_total），历史不变。
            func.coalesce(func.sum(WarehouseProduct.fixed_cost * WarehouseIn.quantity), 0.0),
            func.coalesce(func.sum(WarehouseIn.cogs), 0.0),
            func.coalesce(func.sum(WarehouseIn.profit), 0.0),
            func.max(WarehouseIn.deduction_percent),
            func.max(WarehouseProduct.name),
            func.max(WarehouseIn.date),
            # 资料上的每袋运费（元/袋）：对外 shipping 只认这个口径
            # （《运输转运费》账单重算出来的实际运费波动太大，不对外用）
            func.max(WarehouseProduct.freight),
        )
        .select_from(WarehouseIn)
        .join(WarehouseProduct, WarehouseProduct.id == WarehouseIn.product_id, isouter=True)
        .where(func.coalesce(WarehouseIn.pay_status, PAID) != "unpaid")
        .group_by(WarehouseProduct.sku)
    ).all()
    out: dict = {}
    for sku, qty, amount, gross, freight, pack, fixed, cogs, profit, ded, name, last, fb_freight in rows:
        code = str(sku or "").strip()
        if not code or not float(qty or 0):
            continue  # 没维护 sku 的入仓品无法与京东 SKU 对应
        out[code] = {
            "_qty": float(qty or 0),
            "_amount": float(amount or 0),
            "_gross": float(gross or 0),
            "_freight": float(freight or 0),             # 实际结算运费合计（仅内部参考，不对外）
            "_freightFallback": float(fb_freight or 0),  # 资料上的每袋运费（对外 shipping 就用它）
            "_pack": float(pack or 0),
            "_fixed": float(fixed or 0),
            "_cogs": float(cogs or 0),
            "_profit": float(profit or 0),
            "_deduction": round(float(ded or 0) / 100, 6),
            "_name": name or "",
            "_source": "warehouse",
            # 入仓品不按区间过滤（采购价是快照，用最近已知价），但要让人看清这个价是什么时候的
            "_lastDate": last or "",
        }

    # 按日聚合取入仓品「最近一个有效入仓日」的单日采购价与扣点（排除非正数量）
    wh_daily: dict[str, dict[str, list[float]]] = {}
    for sku, d_date, d_qty, d_amount, d_gross, d_ded in db.execute(
        select(
            WarehouseProduct.sku,
            WarehouseIn.date,
            func.coalesce(func.sum(WarehouseIn.quantity), 0.0),
            func.coalesce(func.sum(WarehouseIn.amount), 0.0),
            func.coalesce(func.sum(WarehouseIn.unit_price * WarehouseIn.quantity), 0.0),
            func.max(WarehouseIn.deduction_percent),
        )
        .select_from(WarehouseIn)
        .join(WarehouseProduct, WarehouseProduct.id == WarehouseIn.product_id, isouter=True)
        .where(
            func.coalesce(WarehouseIn.pay_status, PAID) != "unpaid",
            WarehouseIn.quantity > 0,
        )
        .group_by(WarehouseProduct.sku, WarehouseIn.date)
    ):
        code = str(sku or "").strip()
        if not code or code not in out:
            continue
        q_day = float(d_qty or 0.0)
        if q_day <= 0:
            continue
        dt_s = d_date or ""
        slot = wh_daily.setdefault(code, {}).setdefault(dt_s, [0.0, 0.0, 0.0, 0.0])
        slot[0] += q_day
        slot[1] += float(d_amount or 0.0)
        slot[2] += float(d_gross or 0.0)
        slot[3] = max(slot[3], float(d_ded or 0.0))
    for code, by_day in wh_daily.items():
        d = out[code]
        for dt_s in sorted(by_day.keys(), reverse=True):
            q_day, a_day, g_day, ded_day = by_day[dt_s]
            if q_day > 0 and (g_day > 0 or a_day > 0):
                d["_priceDate"] = dt_s
                d["_latestQty"] = q_day
                d["_latestAmount"] = a_day
                d["_latestGross"] = g_day
                d["_latestDeduction"] = round(ded_day / 100, 6)
                break

    # ② 只有入仓品资料、还没有入仓记录的：用资料价兜底（否则新建仓「建了资料但没录记录」就查不到）
    ded = float(_warehouse_deduction(db) or 0) / 100
    for wp in db.execute(
        select(WarehouseProduct).where(func.coalesce(WarehouseProduct.is_active, 1) != 0)
    ).scalars():
        code = str(wp.sku or "").strip()
        if not code or code in out:
            continue
        if not (wp.purchase_price or 0):
            continue  # 连采购价都没维护，给不出成本
        _items, pack_cost = _settle_pack_items(db, wp, 1.0)   # 按「1 袋」算随货包材成本（只读，不落库）
        gross = float(wp.purchase_price or 0)
        out[code] = {
            "_qty": 1.0,                                   # 虚拟基准：单件价 = 总额 ÷ 1
            "_amount": round(gross * (1 - ded), 6),
            "_gross": gross,
            "_freight": float(wp.freight or 0),
            # 资料价分支没有结算记录：对外 shipping 取的就是资料上的每袋运费，这里必须一起给
            "_freightFallback": float(wp.freight or 0),
            "_pack": float(pack_cost or 0),
            "_fixed": float(getattr(wp, "fixed_cost", 0.0) or 0.0),   # 固定成本（元/袋）
            "_cogs": 0.0,                                  # 没有实际入仓，商品成本无从得知
            "_profit": 0.0,
            "_deduction": round(ded, 6),
            "_name": wp.name or "",
            "_source": "warehouse",
            "_specOnly": True,                             # 标记：资料价，不是实际结算价
            "_lastDate": "",
        }
    return out


def _sku_rows_warehouse_period(db: Session, date_from: str, date_to: str) -> dict:
    """按入仓品 sku 汇总所选时间段的入仓毛利 → ``{sku: {"_qty": 袋数, "_profit": 毛利合计}}``。

    只给对外接口的 ``periodProfit``（所选时间段毛利）用：成本字段仍按 ``_sku_rows_warehouse``
    的全量口径（采购价是快照），不按区间过滤。口径与入仓台账/报表一致：
    只算已付款（非 unpaid）记录，毛利取 ``WarehouseIn.profit``
    （= 收入 − 商品成本 − 运费 − 随货包材 − 固定成本）。
    """
    q = (
        select(
            WarehouseProduct.sku,
            func.coalesce(func.sum(WarehouseIn.quantity), 0.0),
            func.coalesce(func.sum(WarehouseIn.profit), 0.0),
        )
        .select_from(WarehouseIn)
        .join(WarehouseProduct, WarehouseProduct.id == WarehouseIn.product_id, isouter=True)
        .where(func.coalesce(WarehouseIn.pay_status, PAID) != "unpaid")
        .group_by(WarehouseProduct.sku)
    )
    if date_from:
        q = q.where(WarehouseIn.date >= date_from)
    if date_to:
        q = q.where(WarehouseIn.date <= date_to)
    out: dict = {}
    for sku, qty, profit in db.execute(q).all():
        code = str(sku or "").strip()
        if not code:
            continue
        out[code] = {"_qty": float(qty or 0), "_profit": float(profit or 0)}
    return out


def _merge_latest_price(cur: dict, d: dict, include_deduction: bool = False) -> None:
    """合并两个分仓的「最近有效结算日」价：日期较新者覆盖，同日按量额加权合并。"""
    pd = d.get("_priceDate") or ""
    if not pd:
        return
    cp = cur.get("_priceDate") or ""
    if not cp or pd > cp:
        cur["_priceDate"] = pd
        cur["_latestQty"] = float(d.get("_latestQty") or 0)
        cur["_latestAmount"] = float(d.get("_latestAmount") or 0)
        cur["_latestGross"] = float(d.get("_latestGross") or 0)
        if include_deduction and "_latestDeduction" in d:
            cur["_latestDeduction"] = float(d["_latestDeduction"])
    elif pd == cp:
        cur["_latestQty"] = float(cur.get("_latestQty") or 0) + float(d.get("_latestQty") or 0)
        cur["_latestAmount"] = float(cur.get("_latestAmount") or 0) + float(d.get("_latestAmount") or 0)
        cur["_latestGross"] = float(cur.get("_latestGross") or 0) + float(d.get("_latestGross") or 0)
        if include_deduction and "_latestDeduction" in d:
            cur["_latestDeduction"] = max(float(cur.get("_latestDeduction") or 0), float(d["_latestDeduction"]))


def _merge_into(dst: dict, src: dict) -> dict:
    """把一个仓的汇总累加进总表；同一 skuId 两边都有时以出库口径为准。"""
    for code, d in src.items():
        cur = dst.get(code)
        if cur is None:
            dst[code] = dict(d)
            continue
        if cur.get("_source") == "warehouse":        # 已有入仓口径，被出库口径覆盖
            # 两个仓都有这个入仓品时，优先保留**有实际入仓记录**的那份：资料价不该盖掉真实结算价
            if cur.get("_specOnly") and not d.get("_specOnly"):
                dst[code] = dict(d)
            elif not cur.get("_specOnly") and not d.get("_specOnly"):
                _merge_latest_price(cur, d, include_deduction=True)
                cur["_lastDate"] = max(cur.get("_lastDate") or "", d.get("_lastDate") or "")
            continue
        _merge_latest_price(cur, d, include_deduction=False)
        if not cur.get("_tier") and d.get("_tier"):
            cur["_tier"] = d["_tier"]
        for k, v in d.items():                       # 已有出库口径 → 金额累加，日期取并集
            if k in (
                "_name", "_deduction", "_source", "_priceDate", "_tier",
                "_latestQty", "_latestAmount", "_latestGross", "_latestDeduction", "_specOnly",
            ):
                continue
            if k == "_firstDate":
                cur[k] = min(x for x in (cur.get(k) or "", v or "") if x) if (cur.get(k) or v) else ""
                continue
            if k == "_lastDate":
                cur[k] = max(cur.get(k) or "", v or "")
                continue
            # 每袋运费是「单价」不是金额：多仓同 SKU 时不能相加，取较大值
            if k == "_freightFallback":
                cur[k] = max(float(cur.get(k) or 0), float(v or 0))
                continue
            cur[k] = float(cur.get(k) or 0) + float(v or 0)
    return dst


def _summary_ttl(ck: tuple) -> timedelta:
    """全量历史汇总（区间为空）很重 → 1 小时；区间汇总 → 10 分钟。"""
    return _FULL_SUMMARY_TTL if not any(ck) else _CACHE_TTL


def _collect_compute(date_from: str, date_to: str) -> dict:
    """真正做跨仓汇总的部分（不碰缓存，由 _collect 在并发闸内调用）。"""
    sale: dict = {}
    wh: dict = {}
    whp: dict = {}
    failed: list = []
    for w in get_warehouses():
        key = w["key"]
        db = None
        try:
            db = get_sessionmaker(key)()
            for code, d in _sku_rows_sale(db, date_from, date_to, key).items():
                d["_source"] = "sale"
                _merge_into(sale, {code: d})
            _merge_into(wh, _sku_rows_warehouse(db))
            for code, d in _sku_rows_warehouse_period(db, date_from, date_to).items():
                cur = whp.get(code)
                if cur is None:
                    whp[code] = {"_qty": d["_qty"], "_profit": d["_profit"]}
                else:
                    cur["_qty"] += d["_qty"]
                    cur["_profit"] += d["_profit"]
        except Exception as e:  # noqa: BLE001 - 单仓失败不拖累整体
            failed.append({"key": key, "error": f"读取失败：{e}"})
            print(f"[对外成本表] {key} 读取失败:", e)
        finally:
            if db is not None:
                db.close()
    return {"sale": sale, "warehouse": wh, "warehouse_period": whp, "failed": failed}


def _collect(date_from: str, date_to: str, refresh: bool = False) -> dict:
    """跨全部分仓汇总（单仓读取失败只记一条，不影响其它仓）。

    带进程内缓存 + 单飞 + 全局并发闸（与 /report/summary 等重汇总共用 report._HEAVY_GATE）：
    - 方案 B 每次请求要「区间」+「全量」两份汇总；全量那份很重（实测 ~30 秒、+100MB），
      缓存 1 小时并靠后台预热保持常热，区间那份缓存 10 分钟。
    - 同一 key 并发请求只算一次（其余等结果复用），且全局同一时刻只跑一份重汇总——
      否则对方超时重试会叠加出多个 30 秒重算，把 1.6G 小机器的内存顶到 MemoryHigh 卡死全站。
    - refresh=True（请求带 refresh=1）时先丢掉该分键，强制重算（改完商品资料不用等缓存过期）。
    """
    ck = (date_from, date_to)
    if refresh:
        with _COLLECT_LOCK:
            _SUMMARY_CACHE.pop(ck, None)
    now = datetime.now()
    hit = _SUMMARY_CACHE.get(ck)
    if hit is not None and now - hit[0] < _summary_ttl(ck):
        return hit[1]
    with _COLLECT_LOCK:
        # 惰性淘汰过期项即可，不要 clear 整张表：否则「区间」那份会把「全量历史」那份挤掉
        for k in [k for k, (t, _) in _SUMMARY_CACHE.items() if now - t >= _summary_ttl(k)]:
            _SUMMARY_CACHE.pop(k, None)
        hit = _SUMMARY_CACHE.get(ck)
        if hit is not None:
            return hit[1]
        ev = _COLLECT_INFLIGHT.get(ck)
        if ev is None:
            ev = threading.Event()
            _COLLECT_INFLIGHT[ck] = ev
            leader = True
        else:
            leader = False
    if not leader:
        # 同一个 key 已有请求在算：等它算完复用，绝不重复算（对方重试同一区间时就是这条路径）
        ev.wait(timeout=600)
        hit = _SUMMARY_CACHE.get(ck)
        if hit is not None:
            return hit[1]
        # 领导者异常退出且无缓存：退回自己算一次兜底（避免死等）
        with _HEAVY_GATE:
            return _collect_compute(date_from, date_to)
    try:
        with _HEAVY_GATE:
            out = _collect_compute(date_from, date_to)
        with _COLLECT_LOCK:
            _SUMMARY_CACHE[ck] = (datetime.now(), out)
        return out
    finally:
        with _COLLECT_LOCK:
            _COLLECT_INFLIGHT.pop(ck, None)
        ev.set()


# ==================== 日粒度独立快照库：存储 / 同步 ====================
_SNAPSHOT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sale_daily (
    wh_key TEXT NOT NULL,
    date TEXT NOT NULL,
    sku TEXT NOT NULL,
    qty REAL NOT NULL DEFAULT 0,
    amount REAL NOT NULL DEFAULT 0,
    gross_sales REAL NOT NULL DEFAULT 0,
    goods_cogs REAL NOT NULL DEFAULT 0,
    labor_cogs REAL NOT NULL DEFAULT 0,
    material_cogs REAL NOT NULL DEFAULT 0,
    other_cogs REAL NOT NULL DEFAULT 0,
    express_cogs REAL NOT NULL DEFAULT 0,
    brush_cogs REAL NOT NULL DEFAULT 0,
    settle_income REAL NOT NULL DEFAULT 0,
    profit REAL NOT NULL DEFAULT 0,
    pos_qty REAL NOT NULL DEFAULT 0,
    pos_amount REAL NOT NULL DEFAULT 0,
    pos_gross REAL NOT NULL DEFAULT 0,
    price_date TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (wh_key, date, sku)
);
CREATE INDEX IF NOT EXISTS idx_sale_daily_date ON sale_daily(date);
CREATE INDEX IF NOT EXISTS idx_sale_daily_sku_date ON sale_daily(sku, date);
CREATE TABLE IF NOT EXISTS warehouse_daily (
    wh_key TEXT NOT NULL,
    date TEXT NOT NULL,
    sku TEXT NOT NULL,
    qty REAL NOT NULL DEFAULT 0,
    amount REAL NOT NULL DEFAULT 0,
    gross_sales REAL NOT NULL DEFAULT 0,
    freight REAL NOT NULL DEFAULT 0,
    pack REAL NOT NULL DEFAULT 0,
    fixed REAL NOT NULL DEFAULT 0,
    cogs REAL NOT NULL DEFAULT 0,
    profit REAL NOT NULL DEFAULT 0,
    deduction REAL NOT NULL DEFAULT 0,
    pos_qty REAL NOT NULL DEFAULT 0,
    pos_amount REAL NOT NULL DEFAULT 0,
    pos_gross REAL NOT NULL DEFAULT 0,
    pos_deduction REAL NOT NULL DEFAULT 0,
    name TEXT NOT NULL DEFAULT '',
    freight_fallback REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (wh_key, date, sku)
);
CREATE INDEX IF NOT EXISTS idx_warehouse_daily_date ON warehouse_daily(date);
CREATE INDEX IF NOT EXISTS idx_warehouse_daily_sku_date ON warehouse_daily(sku, date);
CREATE TABLE IF NOT EXISTS warehouse_spec (
    wh_key TEXT NOT NULL,
    sku TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    purchase_price REAL NOT NULL DEFAULT 0,
    freight REAL NOT NULL DEFAULT 0,
    fixed_cost REAL NOT NULL DEFAULT 0,
    pack_cost REAL NOT NULL DEFAULT 0,
    deduction REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (wh_key, sku)
);
CREATE TABLE IF NOT EXISTS sync_state (
    wh_key TEXT NOT NULL,
    date TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    PRIMARY KEY (wh_key, date)
);
"""

_SALE_DAILY_COLS = (
    "wh_key, date, sku, qty, amount, gross_sales, goods_cogs, labor_cogs, material_cogs, "
    "other_cogs, express_cogs, brush_cogs, settle_income, profit, pos_qty, pos_amount, "
    "pos_gross, price_date, name, tier"
)
_WAREHOUSE_DAILY_COLS = (
    "wh_key, date, sku, qty, amount, gross_sales, freight, pack, fixed, cogs, profit, "
    "deduction, pos_qty, pos_amount, pos_gross, pos_deduction, name, freight_fallback"
)
_WAREHOUSE_SPEC_COLS = "wh_key, sku, name, purchase_price, freight, fixed_cost, pack_cost, deduction"


def _snapshot_conn() -> sqlite3.Connection:
    p = Path(SNAPSHOT_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=30.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def _init_snapshot_db_locked() -> None:
    con = _snapshot_conn()
    try:
        con.executescript(_SNAPSHOT_SCHEMA_SQL)
        con.commit()
        cur = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        ver = cur[0] if cur else ""
        if ver and ver != _SNAPSHOT_SCHEMA_VERSION:
            # 快照是派生数据，口径升级直接清空重建
            for t in ("meta", "sale_daily", "warehouse_daily", "warehouse_spec", "sync_state"):
                con.execute(f"DROP TABLE IF EXISTS {t}")
            con.commit()
            con.executescript(_SNAPSHOT_SCHEMA_SQL)
            con.commit()
        con.execute(
            "INSERT INTO meta(key,value) VALUES('schema_version',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_SNAPSHOT_SCHEMA_VERSION,),
        )
        con.commit()
    finally:
        con.close()


def init_snapshot_db() -> None:
    """确保快照库表结构存在（启动/同步前调用；重复调用安全）。"""
    with _SNAPSHOT_SYNC_LOCK:
        _init_snapshot_db_locked()


def _meta_get(con, key: str, default: str = "") -> str:
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else default


def _meta_set(con, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def snapshot_ready() -> bool:
    """快照是否已完成过至少一次全量构建（完成前接口走实时回退链路）。"""
    try:
        con = _snapshot_conn()
        try:
            return _meta_get(con, "initialized") == "1"
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - 快照文件缺失/损坏都回退实时链路
        return False


def _rows_fingerprint(rows) -> str:
    h = hashlib.sha1()
    for row in rows:
        h.update(repr(tuple(row)).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _products_fingerprint(db: Session) -> str:
    """商品表里参与 SKU 映射/单位换算/成本分类的字段指纹（排除库存等易变字段）。"""
    rows = db.execute(
        select(
            Product.id, Product.code, Product.multi_code, Product.codes, Product.name,
            Product.category, Product.base_unit, Product.default_unit, Product.conversions,
            Product.warehouse_party,
        ).order_by(Product.id)
    ).all()
    return _rows_fingerprint(rows)


def _warehouse_products_fingerprint(db: Session) -> str:
    rows = db.execute(
        select(
            WarehouseProduct.id, WarehouseProduct.sku, WarehouseProduct.name,
            WarehouseProduct.purchase_price, WarehouseProduct.freight,
            WarehouseProduct.fixed_cost, WarehouseProduct.pack_items,
            WarehouseProduct.is_active,
        ).order_by(WarehouseProduct.id)
    ).all()
    return _rows_fingerprint(rows)


def _warehouse_ins_fingerprint(db: Session) -> str:
    rows = db.execute(
        select(
            WarehouseIn.date, WarehouseIn.product_id, WarehouseIn.quantity,
            WarehouseIn.amount, WarehouseIn.unit_price, WarehouseIn.freight_total,
            WarehouseIn.pack_cost, WarehouseIn.cogs, WarehouseIn.profit,
            WarehouseIn.deduction_percent, WarehouseIn.pay_status,
        ).order_by(WarehouseIn.id)
    ).all()
    return _rows_fingerprint(rows)


def _outbound_date_fingerprints(db: Session) -> dict[str, str]:
    """单仓出库单按日期指纹：出库单头 + 明细行的数量/金额/成本/归属/店铺/备注等变化都能感知。"""
    ob_rows = db.execute(
        select(
            Outbound.date,
            func.count(),
            func.coalesce(func.sum(Outbound.id), 0),
            func.coalesce(func.sum(func.length(func.coalesce(Outbound.customer, ""))), 0),
            func.coalesce(func.sum(func.length(func.coalesce(Outbound.remark, ""))), 0),
            func.coalesce(func.sum(Outbound.total_amount), 0),
            func.coalesce(func.sum(Outbound.total_cogs), 0),
            func.coalesce(func.sum(Outbound.adjust_amount), 0),
            func.coalesce(func.sum(Outbound.total_fee), 0),
            func.coalesce(func.sum(func.coalesce(Outbound.settle_income, 0)), 0),
            func.coalesce(func.sum(func.coalesce(Outbound.brush_cost, 0)), 0),
            func.coalesce(func.sum(func.coalesce(Outbound.brush_fee, 0)), 0),
            func.coalesce(func.sum(func.coalesce(Outbound.brush_auto_fee, 0)), 0),
            func.coalesce(func.sum(case((func.coalesce(Outbound.pay_status, PAID) == "unpaid", 1), else_=0)), 0),
            func.coalesce(func.sum(case((func.coalesce(Outbound.is_return, 0) == 1, 1), else_=0)), 0),
            func.count(func.distinct(Outbound.customer)),
            func.max(Outbound.id),
        ).group_by(Outbound.date)
    ).all()
    ln_rows = db.execute(
        select(
            Outbound.date,
            func.count(OutboundLine.id),
            func.coalesce(func.sum(OutboundLine.id), 0),
            func.coalesce(func.sum(OutboundLine.product_id), 0),
            func.coalesce(func.sum(OutboundLine.quantity), 0),
            func.coalesce(func.sum(OutboundLine.quantity_base), 0),
            func.coalesce(func.sum(OutboundLine.unit_price), 0),
            func.coalesce(func.sum(OutboundLine.amount), 0),
            func.coalesce(func.sum(OutboundLine.cogs), 0),
            func.coalesce(func.sum(OutboundLine.gross_sales), 0),
            func.coalesce(func.sum(OutboundLine.pack_fee), 0),
            func.coalesce(func.sum(case((OutboundLine.line_type == "pack", 1), else_=0)), 0),
            func.coalesce(func.sum(case((func.coalesce(OutboundLine.is_labor, 0) == 1, 1), else_=0)), 0),
            func.coalesce(func.sum(case((func.coalesce(OutboundLine.is_dropship, 0) == 1, 1), else_=0)), 0),
            func.coalesce(func.sum(func.coalesce(OutboundLine.sale_product_id, 0)), 0),
            func.coalesce(func.sum(func.length(func.coalesce(OutboundLine.spec, ""))), 0),
            func.coalesce(func.sum(func.length(func.coalesce(OutboundLine.unit, ""))), 0),
        )
        .select_from(OutboundLine)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .group_by(Outbound.date)
    ).all()
    ob_map = {str(r[0] or ""): list(r)[1:] for r in ob_rows}
    ln_map = {str(r[0] or ""): list(r)[1:] for r in ln_rows}
    out: dict[str, str] = {}
    for d in set(ob_map) | set(ln_map):
        if not d:
            continue
        h = hashlib.sha1()
        h.update(repr(ob_map.get(d)).encode("utf-8"))
        h.update(b"|")
        h.update(repr(ln_map.get(d)).encode("utf-8"))
        out[d] = h.hexdigest()
    return out


def _build_sale_day_rows(db: Session, key: str, day: str) -> list[tuple]:
    """用现有报表口径算某仓某天的 SKU 日汇总（复用 _sku_rows_sale，不另写分摊规则）。"""
    rows = _sku_rows_sale(db, day, day, key)
    out = []
    for sku, d in rows.items():
        qty = float(d.get("_qty") or 0.0)
        if not qty:
            continue
        price_date = str(d.get("_priceDate") or "")
        out.append((
            key, day, sku, qty,
            float(d.get("_amount") or 0.0),
            float(d.get("_gross") or 0.0),
            float(d.get("_cogs") or 0.0),
            float(d.get("_labor") or 0.0),
            float(d.get("_material_only") or 0.0),
            float(d.get("_other") or 0.0),
            float(d.get("_express") or 0.0),
            float(d.get("_brush") or 0.0),
            float(d.get("_settle") or 0.0),
            float(d.get("_profit") or 0.0),
            float(d.get("_latestQty") or 0.0) if price_date else 0.0,
            float(d.get("_latestAmount") or 0.0) if price_date else 0.0,
            float(d.get("_latestGross") or 0.0) if price_date else 0.0,
            price_date,
            str(d.get("_name") or ""),
            str(d.get("_tier") or ""),
        ))
    return out


def _build_warehouse_daily_rows(db: Session, key: str) -> list[tuple]:
    """按入仓品 sku × 日期汇总入仓记录（口径同 _sku_rows_warehouse / _sku_rows_warehouse_period）。"""
    pos = WarehouseIn.quantity > 0
    rows = db.execute(
        select(
            WarehouseIn.date,
            WarehouseProduct.sku,
            func.coalesce(func.sum(WarehouseIn.quantity), 0.0),
            func.coalesce(func.sum(WarehouseIn.amount), 0.0),
            func.coalesce(func.sum(WarehouseIn.unit_price * WarehouseIn.quantity), 0.0),
            func.coalesce(func.sum(WarehouseIn.freight_total), 0.0),
            func.coalesce(func.sum(WarehouseIn.pack_cost), 0.0),
            func.coalesce(func.sum(func.coalesce(WarehouseProduct.fixed_cost, 0.0) * WarehouseIn.quantity), 0.0),
            func.coalesce(func.sum(WarehouseIn.cogs), 0.0),
            func.coalesce(func.sum(WarehouseIn.profit), 0.0),
            func.coalesce(func.max(WarehouseIn.deduction_percent), 0.0),
            func.coalesce(func.max(WarehouseProduct.name), ""),
            func.coalesce(func.max(WarehouseProduct.freight), 0.0),
            func.coalesce(func.sum(case((pos, WarehouseIn.quantity), else_=0.0)), 0.0),
            func.coalesce(func.sum(case((pos, WarehouseIn.amount), else_=0.0)), 0.0),
            func.coalesce(func.sum(case((pos, WarehouseIn.unit_price * WarehouseIn.quantity), else_=0.0)), 0.0),
            func.coalesce(func.max(case((pos, WarehouseIn.deduction_percent))), 0.0),
        )
        .select_from(WarehouseIn)
        .join(WarehouseProduct, WarehouseProduct.id == WarehouseIn.product_id, isouter=True)
        .where(func.coalesce(WarehouseIn.pay_status, PAID) != "unpaid")
        .group_by(WarehouseIn.date, WarehouseProduct.sku)
    ).all()
    out = []
    for (d_date, sku, qty, amount, gross, freight, pack, fixed, cogs, profit,
         ded_pct, name, fb_freight, pos_qty, pos_amount, pos_gross, pos_ded_pct) in rows:
        code = str(sku or "").strip()
        date_s = str(d_date or "").strip()
        if not code or not date_s:
            continue
        out.append((
            key, date_s, code, float(qty or 0.0), float(amount or 0.0), float(gross or 0.0),
            float(freight or 0.0), float(pack or 0.0), float(fixed or 0.0), float(cogs or 0.0),
            float(profit or 0.0), round(float(ded_pct or 0.0) / 100.0, 6),
            float(pos_qty or 0.0), float(pos_amount or 0.0), float(pos_gross or 0.0),
            round(float(pos_ded_pct or 0.0) / 100.0, 6),
            str(name or ""), float(fb_freight or 0.0),
        ))
    return out


def _build_warehouse_spec_rows(db: Session, key: str) -> list[tuple]:
    """入仓品「只有资料、没有入仓记录」的兜底快照（口径同 _sku_rows_warehouse 的 spec 分支）。"""
    rec_skus = {
        str(s or "").strip()
        for (s, qty) in db.execute(
            select(
                WarehouseProduct.sku,
                func.coalesce(func.sum(WarehouseIn.quantity), 0.0),
            )
            .select_from(WarehouseIn)
            .join(WarehouseProduct, WarehouseProduct.id == WarehouseIn.product_id, isouter=True)
            .where(func.coalesce(WarehouseIn.pay_status, PAID) != "unpaid")
            .group_by(WarehouseProduct.sku)
        ).all()
        if str(s or "").strip() and float(qty or 0.0)
    }
    ded = float(_warehouse_deduction(db) or 0.0) / 100.0
    out = []
    for wp in db.execute(
        select(WarehouseProduct)
        .where(func.coalesce(WarehouseProduct.is_active, 1) != 0)
        .order_by(WarehouseProduct.id)
    ).scalars():
        code = str(wp.sku or "").strip()
        if not code or code in rec_skus:
            continue
        if not (wp.purchase_price or 0):
            continue
        _items, pack_cost = _settle_pack_items(db, wp, 1.0)
        out.append((
            key, code, str(wp.name or ""), float(wp.purchase_price or 0.0),
            float(wp.freight or 0.0), float(getattr(wp, "fixed_cost", 0.0) or 0.0),
            float(pack_cost or 0.0), round(ded, 6),
        ))
    return out


def _watcher_changed(key: str) -> bool:
    """检测分仓业务库是否有新提交（SQLite data_version / 文件被替换）。首次检查视为变化以校验。"""
    path = warehouse_db_path(key)
    try:
        st = os.stat(path)
        mtime, size = st.st_mtime_ns, st.st_size
    except OSError:
        mtime, size = 0, 0
    w = _SNAPSHOT_WATCHERS.get(key)
    if w is None or w.get("mtime") != mtime or w.get("size") != size:
        if not path.exists():
            return True   # 库文件不存在/尚未创建：由调用方读取时报错重试，不在这里建空文件
        try:
            con = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
            con.execute("PRAGMA busy_timeout=30000")
            dv = con.execute("PRAGMA data_version").fetchone()[0]
        except Exception:  # noqa: BLE001 - 库文件损坏/打不开由调用方报错
            return True
        old = _SNAPSHOT_WATCHERS.get(key)
        if old and old.get("con") is not None:
            try:
                old["con"].close()
            except Exception:  # noqa: BLE001
                pass
        _SNAPSHOT_WATCHERS[key] = {
            "con": con, "dv": dv, "mtime": mtime, "size": size, "pending": True,
        }
        return True
    try:
        dv = w["con"].execute("PRAGMA data_version").fetchone()[0]
    except Exception:  # noqa: BLE001 - 连接失效重开
        try:
            w["con"].close()
        except Exception:  # noqa: BLE001
            pass
        _SNAPSHOT_WATCHERS.pop(key, None)
        return True
    if w.get("pending") or dv != w.get("dv"):
        w["pending"] = True
        w["dv"] = dv
        return True
    return False


def _watcher_ack(key: str) -> None:
    w = _SNAPSHOT_WATCHERS.get(key)
    if not w:
        return
    w["pending"] = False
    try:
        st = os.stat(warehouse_db_path(key))
        w["mtime"], w["size"] = st.st_mtime_ns, st.st_size
    except OSError:
        pass


def _load_sync_state(con, wh_key: str) -> dict[str, str]:
    return {
        str(r[0]): str(r[1])
        for r in con.execute(
            "SELECT date, fingerprint FROM sync_state WHERE wh_key=?", (wh_key,)
        ).fetchall()
    }


def _apply_warehouse_snapshot(
    key: str,
    *,
    sale_dates_rebuilt: list[str],
    sale_rows: list[tuple],
    sale_state_updates: dict[str, str],
    sale_dates_deleted: list[str],
    warehouse_rows: list[tuple] | None,
    spec_rows: list[tuple] | None,
    meta_updates: dict[str, str],
) -> bool:
    """把单个分仓的日表变更原子写入快照库（先算完再单事务替换，读侧一致）。"""
    wrote = False
    con = _snapshot_conn()
    try:
        con.execute("BEGIN IMMEDIATE")
        if sale_dates_rebuilt or sale_dates_deleted:
            for d in sale_dates_rebuilt:
                con.execute("DELETE FROM sale_daily WHERE wh_key=? AND date=?", (key, d))
                wrote = True
            for d in sale_dates_deleted:
                con.execute("DELETE FROM sale_daily WHERE wh_key=? AND date=?", (key, d))
                wrote = True
            if sale_rows:
                con.executemany(
                    f"INSERT OR REPLACE INTO sale_daily ({_SALE_DAILY_COLS}) "
                    f"VALUES ({','.join('?' * 20)})",
                    sale_rows,
                )
                wrote = True
            for d in sale_dates_deleted:
                con.execute("DELETE FROM sync_state WHERE wh_key=? AND date=?", (key, d))
            for d, fp in sale_state_updates.items():
                con.execute(
                    "INSERT INTO sync_state(wh_key,date,fingerprint) VALUES(?,?,?) "
                    "ON CONFLICT(wh_key,date) DO UPDATE SET fingerprint=excluded.fingerprint",
                    (key, d, fp),
                )
        if warehouse_rows is not None:
            con.execute("DELETE FROM warehouse_daily WHERE wh_key=?", (key,))
            if warehouse_rows:
                con.executemany(
                    f"INSERT OR REPLACE INTO warehouse_daily ({_WAREHOUSE_DAILY_COLS}) "
                    f"VALUES ({','.join('?' * 18)})",
                    warehouse_rows,
                )
            wrote = True
        if spec_rows is not None:
            con.execute("DELETE FROM warehouse_spec WHERE wh_key=?", (key,))
            if spec_rows:
                con.executemany(
                    f"INSERT OR REPLACE INTO warehouse_spec ({_WAREHOUSE_SPEC_COLS}) "
                    f"VALUES ({','.join('?' * 8)})",
                    spec_rows,
                )
            wrote = True
        for mk, mv in meta_updates.items():
            _meta_set(con, mk, mv)
        con.commit()
        return wrote
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _within_range(day: str, df: str, dt: str) -> bool:
    if df and day < df:
        return False
    if dt and day > dt:
        return False
    return True


def sync_snapshot(force_range: tuple[str, str] | None = None, force: bool = False) -> bool:
    """增量同步日粒度快照库。

    - 后台线程按分仓业务库 data_version 检测变更，配合「日期指纹 + 商品/入仓品指纹」只重建变更日期；
    - 商品编码/多端配置变化会影响全部历史映射 → 该仓销售日表全量重建；
    - 入仓品资料/入仓记录变化 → 重建该仓入仓日表；任何变更都会顺带刷新 spec 兜底表；
    - ``force_range=(df, dt)``：强制重建该日期区间（供 refresh=1），空串表示全量；
    - ``force=True``：所有分仓全量重建。
    首次完整构建成功（无错误）后写 ``initialized=1``，接口据此从实时回退链路切到快照。
    """
    df, dt = force_range if force_range is not None else ("", "")
    with _SNAPSHOT_SYNC_LOCK:
        _init_snapshot_db_locked()
        con0 = _snapshot_conn()
        try:
            initialized = _meta_get(con0, "initialized") == "1"
            wh_keys = [str(w.get("key") or "") for w in get_warehouses()]
            stale: set[str] = set()
            for tbl in ("sale_daily", "warehouse_daily", "warehouse_spec", "sync_state"):
                for (k,) in con0.execute(f"SELECT DISTINCT wh_key FROM {tbl}").fetchall():
                    if k not in wh_keys:
                        stale.add(str(k))
        finally:
            con0.close()

        any_change = False
        if stale:
            con = _snapshot_conn()
            try:
                con.execute("BEGIN IMMEDIATE")
                for k in stale:
                    for tbl in ("sale_daily", "warehouse_daily", "warehouse_spec", "sync_state"):
                        con.execute(f"DELETE FROM {tbl} WHERE wh_key=?", (k,))
                con.commit()
                any_change = True
            finally:
                con.close()

        errors: list[dict] = []
        initial_full = not initialized
        for w in get_warehouses():
            key = str(w.get("key") or "")
            try:
                changed = (
                    force or initial_full or force_range is not None or _watcher_changed(key)
                )
                if not changed:
                    continue
                db = get_sessionmaker(key)()
                try:
                    date_fps = _outbound_date_fingerprints(db)
                    prod_fp = _products_fingerprint(db)
                    whprod_fp = _warehouse_products_fingerprint(db)
                    whin_fp = _warehouse_ins_fingerprint(db)
                    con = _snapshot_conn()
                    try:
                        prev_state = _load_sync_state(con, key)
                        prev_prod = _meta_get(con, f"prod_fp:{key}")
                        prev_whprod = _meta_get(con, f"whprod_fp:{key}")
                        prev_whin = _meta_get(con, f"whin_fp:{key}")
                    finally:
                        con.close()

                    full_sale = force or initial_full or (prev_prod != prod_fp)
                    if full_sale:
                        rebuild_dates = {d for d in date_fps if d}
                    else:
                        rebuild_dates = {
                            d for d, fp in date_fps.items() if d and prev_state.get(d) != fp
                        }
                    delete_dates = {d for d in prev_state if d not in date_fps}
                    if force_range is not None:
                        rebuild_dates |= {
                            d for d in date_fps if d and _within_range(d, df, dt)
                        }

                    sale_rows: list[tuple] = []
                    for day in sorted(rebuild_dates):
                        with _HEAVY_GATE:
                            sale_rows.extend(_build_sale_day_rows(db, key, day))

                    rebuild_wh = (
                        force or initial_full or prev_whin != whin_fp or prev_whprod != whprod_fp
                    )
                    warehouse_rows = _build_warehouse_daily_rows(db, key) if rebuild_wh else None
                    # spec 表很小，但包材成本取 FIFO 批次，任何业务变更都可能影响 → 每次同步都刷新
                    spec_rows = _build_warehouse_spec_rows(db, key)

                    wrote = _apply_warehouse_snapshot(
                        key,
                        sale_dates_rebuilt=sorted(rebuild_dates),
                        sale_rows=sale_rows,
                        sale_state_updates={d: date_fps[d] for d in rebuild_dates if d in date_fps},
                        sale_dates_deleted=sorted(delete_dates),
                        warehouse_rows=warehouse_rows,
                        spec_rows=spec_rows,
                        meta_updates={
                            f"prod_fp:{key}": prod_fp,
                            f"whprod_fp:{key}": whprod_fp,
                            f"whin_fp:{key}": whin_fp,
                        },
                    )
                    _watcher_ack(key)
                    if wrote:
                        any_change = True
                finally:
                    db.close()
            except Exception as e:  # noqa: BLE001 - 单仓失败不阻塞其它仓，下轮重试
                errors.append({"key": key, "error": f"读取失败：{e}"})
                print(f"[对外快照] {key} 同步失败:", e)

        con = _snapshot_conn()
        try:
            con.execute("BEGIN IMMEDIATE")
            if not errors:
                _meta_set(con, "initialized", "1")
            _meta_set(con, "last_check_at", datetime.now().isoformat(timespec="seconds"))
            if any_change:
                _meta_set(con, "data_updated_at", datetime.now().isoformat(timespec="seconds"))
            _meta_set(con, "last_errors", json.dumps(errors, ensure_ascii=False))
            con.commit()
        finally:
            con.close()
        return any_change


def _snapshot_sync_loop() -> None:
    """后台同步线程：按变更增量重建快照；invalidate_cache 可提前唤醒。"""
    time.sleep(_SNAPSHOT_SYNC_START_DELAY_S)
    while True:
        try:
            sync_snapshot()
        except Exception as e:  # noqa: BLE001 - 同步失败不影响服务，下轮重试
            print("[对外快照] 同步失败:", e)
        _SNAPSHOT_WAKE.wait(timeout=_SNAPSHOT_SYNC_INTERVAL_S)
        _SNAPSHOT_WAKE.clear()


def start_snapshot_sync() -> None:
    """启动快照后台同步线程（main.py lifespan 调用；重复调用安全）。"""
    global _SNAPSHOT_THREAD_STARTED
    with _SNAPSHOT_SYNC_LOCK:
        init_snapshot_db()
        if _SNAPSHOT_THREAD_STARTED:
            return
        _SNAPSHOT_THREAD_STARTED = True
    threading.Thread(target=_snapshot_sync_loop, name="openapi-snapshot-sync", daemon=True).start()


def _sku_cost_warmer_loop() -> None:
    """后台预热「全量历史汇总」，让 jd-roi 的请求来了直接命中缓存。

    背景：jd-roi 大约每 2 小时才来一批请求，10 分钟缓存必然已经过期——冷缓存时一次请求要
    「区间 12 秒 + 全量 30 秒」≈ 40 秒，对方 20 秒超时就断开（nginx 499），随即再重试几条，
    多个 30 秒重算叠在一起把内存顶到 850M 的 MemoryHigh，全站跟着卡。
    这里每 15 分钟调一次 _collect("", "")：缓存没过期直接返回（零开销），过期了才在后台重算一次。
    """
    time.sleep(_WARM_START_DELAY_S)
    while True:
        try:
            _collect("", "")
        except Exception as e:  # noqa: BLE001 - 预热失败不影响服务，等下一轮
            print("[对外成本表] 全量汇总预热失败:", e)
        time.sleep(_WARM_INTERVAL_S)


def start_sku_cost_warmer() -> None:
    """启动「全量汇总」预热线程（main.py lifespan 调用；重复调用安全）。"""
    threading.Thread(target=_sku_cost_warmer_loop, name="sku-cost-warmer", daemon=True).start()


# ---------------- 输出 ----------------
def _r(v, n: int = 4):
    return round(float(v), n)


def _sale_item(cost: dict, period: str, rq: float, ra: float, tq: float, ta: float,
               hist_express: float = 0.0, hist_qty: float = 0.0,
               period_profit: float | None = None) -> dict:
    """订单商品 → 对方成本表的一行。

    参数说明（方案 B：区间内没卖的商品也要有成本，否则对方回落全店口径算歪保本线）：
    - ``cost``：算单件单价用的那份汇总——区间内有出库就是区间那份，否则是全量历史兜底那份；
    - ``rq`` / ``ra``：**区间内**销量与结算额（区间内没卖就是 0，不能拿全量数顶替，否则会误读成「卖得好」）；
    - ``tq`` / ``ta``：全量历史销量与成交额，给对方判断这个成本样本有多大；
    - ``hist_express`` / ``hist_qty``：全量历史的快递结算额与销量 —— **shipping 按它的均值算**
      （快递费与重量/目的地相关，单期波动大，用历史均值才是「这个 SKU 算好了的」口径；
      历史也是 0 才退用当前口径的值，仍为 0 则给 null 让对方回落 default.shipping）；
    - ``period_profit``：所选时间段内的毛利合计（元）。区间内没有出库时为 0（与 ``rq``/``ra`` 同口径），
      不传则按 ``cost`` 口径取（period=range 时取 cost 的毛利，否则 0）。
    """
    qty = cost["_qty"]
    amount = cost["_amount"]
    gross = cost["_gross"] or amount
    avg_supply = amount / qty
    avg_gross = gross / qty
    lqty = float(cost.get("_latestQty") or 0)
    lamt = float(cost.get("_latestAmount") or 0)
    lgross = float(cost.get("_latestGross") or 0) or lamt
    if lqty > 0 and (lamt > 0 or lgross > 0):
        cur_supply = lamt / lqty
        cur_gross = lgross / lqty
        price_date = cost.get("_priceDate") or cost.get("_lastDate") or ""
    else:
        cur_supply = avg_supply
        cur_gross = avg_gross
        price_date = ""
    # shipping：历史记录算好了的（全量均值）优先；历史没有退当前口径；都没有 → None
    ship = None
    if hist_qty and hist_express > 0:
        ship = hist_express / hist_qty
    elif qty and cost["_express"] > 0:
        ship = cost["_express"] / qty
    # 毛利：与 _period 同口径（区间有出库取区间实际毛利，否则全量历史兜底）；单件毛利 = 毛利 ÷ 销量
    profit_total = float(cost.get("_profit") or 0.0)
    if period_profit is None:
        period_profit = profit_total if period == "range" else 0.0
    unit_profit = _r(profit_total / qty, 4) if qty else None
    return {
        # 最近一个有效结算日的单件结算价（无正向成交时回落到区间/全量均价）
        "supply": _r(cur_supply),
        "supplyGross": _r(cur_gross),
        # 保留区间（或全量兜底）加权均价，便于对账
        "avgSupply": _r(avg_supply),
        "avgSupplyGross": _r(avg_gross),
        # 单件扣点前售价：对方留空则继续用它报表里的真实客单价
        "price": None,
        "shipping": None if ship is None else _r(ship),
        "package": _r(cost["_material"] / qty),
        # 出库商品没有「固定成本」这个口径（只有入仓品资料上维护），给 0 保持字段结构一致
        "fixed": 0.0,
        "labor": _r(cost["_labor"] / qty),
        # 按取价口径（最近结算日，回落区间均价）反推真实扣点比例
        "platformRate": _r((cur_gross - cur_supply) / cur_gross, 6) if cur_gross else None,
        "returnRate": None,   # ERP 不记退货率，交给对方 default
        # 真实毛利（报表口径：收入 + 客户代收关联结算 − 商品/包材/人工/快递/刷单成本）
        "unitProfit": unit_profit,                 # 单件毛利（元/件），口径同 _period
        "periodProfit": _r(period_profit, 2),      # 所选时间段毛利合计（元），区间无出库为 0
        # 以下为附带信息，便于人工核对（对方可忽略）
        "_name": cost["_name"],
        "_source": "sale",
        # 成本取自哪个口径：range=所选区间的均值，all=区间内没卖，用了全量历史兜底
        "_period": period,
        "_qty": _r(rq, 2),
        "_turnover": _r(ra, 2),
        "_totalQty": _r(tq, 2),
        "_totalTurnover": _r(ta, 2),
        "_goodsCost": _r(cost["_cogs"] / qty),   # 我方买货成本，仅供参考，不等于 supply
        # 成本所依据的日期范围：period=range 时是区间内实际出库的日子，=all 时是全量历史上的日子
        "_firstDate": cost.get("_firstDate") or "",
        "_lastDate": cost.get("_lastDate") or "",
        # supply / supplyGross 实际取自哪个结算日（回落均价时为空串）
        "_priceDate": price_date,
        # 多端价格分档备注（如 优质货 / 中等货 / 一般货；未配置档位名时为空串）
        "_tier": cost.get("_tier") or "",
    }


def _warehouse_item(d: dict, period_profit: float | None = None,
                    period_qty: float | None = None) -> dict:
    """入仓品 → 对方成本表的一行。

    固定成本（入仓品资料上的「每袋打包费 / 难量化的包材或额外费用」）并入 ``package``，
    这样对方用 package 算保本 ROI 时自动带上；同时单独给一个 ``fixed`` 便于核对。

    运费口径：**一律取入仓品资料上维护的「运费(元/袋)」**（换算成每 1 件的运费）。
    不再用《运输转运费》账单重算出来的实际运费 —— 账单是按「采购单」结算再摊到每袋的，
    摊下来波动很大，对方做保本核算时不可用。资料没维护（0）→ ``null``，对方回落
    ``default.shipping``，**绝不给 0**：0 会被当成「包邮」压低保本线。

    ``period_profit`` / ``period_qty``：所选时间段内该入仓品 sku 的毛利合计（元）与袋数，
    由调用方按入仓日期过滤后传入；区间内有入仓记录时 ``unitProfit`` 按区间毛利 ÷ 区间袋数算，
    否则（未传区间或区间内无记录）回落到全部入仓记录口径。
    """
    qty = d["_qty"]
    spec_only = bool(d.get("_specOnly"))
    fixed = float(d.get("_fixed") or 0)
    avg_supply = d["_amount"] / qty
    avg_gross = (d["_gross"] or d["_amount"]) / qty
    lqty = float(d.get("_latestQty") or 0)
    lamt = float(d.get("_latestAmount") or 0)
    lgross = float(d.get("_latestGross") or 0) or lamt
    if not spec_only and lqty > 0 and (lamt > 0 or lgross > 0):
        cur_supply = lamt / lqty
        cur_gross = lgross / lqty
        ded_rate = float(d["_latestDeduction"]) if "_latestDeduction" in d else float(d["_deduction"])
        price_date = d.get("_priceDate") or d.get("_lastDate") or ""
    else:
        cur_supply = avg_supply
        cur_gross = avg_gross
        ded_rate = float(d["_deduction"])
        price_date = ""
    # 运费：只用资料上维护的每袋运费；没维护 → None（回落 default.shipping）
    fb = float(d.get("_freightFallback") or 0)
    ship = fb if fb > 0 else None
    # 单件毛利：区间内有入仓记录取区间实际毛利 ÷ 区间袋数；否则取全部入仓记录口径
    # （_period=spec 只有资料价、没有实际入仓，返回 null）
    if spec_only:
        unit_profit = None
    elif (period_qty is not None and period_qty > 0
          and period_profit is not None):
        unit_profit = _r(float(period_profit) / float(period_qty), 4)
    else:
        unit_profit = _r(float(d.get("_profit") or 0.0) / qty, 4) if qty else None
    if period_profit is None:
        period_profit = 0.0 if spec_only else float(d.get("_profit") or 0.0)
    return {
        # 最近一个有效入仓日的单件采购价（仅有资料价或无有效正向入仓记录时回落原口径）
        "supply": _r(cur_supply),
        "supplyGross": _r(cur_gross),
        "avgSupply": _r(avg_supply),
        "avgSupplyGross": _r(avg_gross),
        "price": None,
        "shipping": None if ship is None else _r(ship),
        # package = 随货包材 + 固定成本（每件），两者都是「随货的耗材/打包类」成本
        "package": _r((d["_pack"] + fixed) / qty),
        # 单独给出固定成本（每件），已包含在上面的 package 里，别重复相加
        "fixed": _r(fixed / qty),
        "labor": 0.0,          # 入仓品没有出库时的打包人工
        "platformRate": _r(ded_rate, 6),
        "returnRate": None,
        # 真实毛利（入仓台账口径：收入 − 商品成本 − 运费 − 随货包材 − 固定成本）
        "unitProfit": unit_profit,                 # 单件（每袋）毛利（元/袋），区间有记录按区间、否则全部记录口径
        "periodProfit": _r(period_profit, 2),      # 所选时间段毛利合计（元），区间无入仓为 0
        "_name": d["_name"],
        "_source": "warehouse",
        # all=按入仓记录汇总；spec=只有入仓品资料、还没录入仓记录，用的是资料上的采购价
        "_period": "spec" if spec_only else "all",
        # 资料价没有实际入仓量，销量如实记 0（虚拟基准不对外暴露）
        "_qty": 0.0 if spec_only else _r(qty, 2),
        "_turnover": 0.0 if spec_only else _r(d["_amount"], 2),
        "_totalQty": 0.0 if spec_only else _r(qty, 2),
        "_totalTurnover": 0.0 if spec_only else _r(d["_amount"], 2),
        "_goodsCost": None if spec_only else _r(d["_cogs"] / qty),
        "_marginRate": None if spec_only else (_r(d["_profit"] / d["_amount"] * 100, 2) if d["_amount"] else None),
        # 按入仓记录汇总时给出「这批采购价最后一次入仓的日期」，便于判断价格是否还新鲜
        "_lastDate": d.get("_lastDate") or "",
        # supply / supplyGross 实际取自哪个入仓日（资料价或回落均价时为空串）
        "_priceDate": price_date,
    }


def _assemble_payload(
    rng: dict,
    full: dict,
    df: str,
    dt: str,
    date_from_raw: str,
    date_to_raw: str,
    snapshot_updated_at: str | None = None,
    sale_stats: dict | None = None,
) -> dict:
    """把「区间 + 全量」两份汇总组装成对外响应（实时链路与快照链路共用同一套输出逻辑）。"""
    has_range = bool(df or dt)
    skus: dict = {}
    wh_period = rng.get("warehouse_period") or {}
    for code, d in full["warehouse"].items():
        if has_range:
            p = wh_period.get(code)
            pp = float(p["_profit"]) if p else 0.0
            pq = float(p["_qty"]) if p else 0.0
        else:
            # 未传区间：时间段毛利 = 全量历史毛利（与 _warehouse_item 默认口径一致）
            pp = pq = None
        skus[code] = _warehouse_item(d, pp, pq)
    sale_codes = set(full["sale"]) | set(rng["sale"])
    period_count = {"range": 0, "all": 0}
    for code in sorted(sale_codes):
        # rng（区间）与 full（全量）是两次独立汇总，中间数据被删改时可能出现
        # 「区间里有、全量里没有」的 sku —— 全部用 .get 防御，任何组合都不能 500（曾因此 KeyError）。
        rd = rng["sale"].get(code)
        fd = full["sale"].get(code)
        if rd is not None:
            # 区间内有出库 → 成本取区间口径；全量里已没有（数据刚被改）就用区间值补样本数
            cost, period = rd, "range"
            rq, ra = rd["_qty"], rd["_amount"]
            tq = fd["_qty"] if fd is not None else rd["_qty"]
            ta = fd["_amount"] if fd is not None else rd["_amount"]
        else:
            # 区间内一件没卖，销量如实记 0，成本用全量历史兜底
            cost, period = fd, "all"
            rq = ra = 0.0
            tq, ta = fd["_qty"], fd["_amount"]
        period_count[period] += 1
        # shipping 按该 SKU 的历史记录（全量）均值：区间里快递费波动大，历史均值才是「算好了的」
        hist = fd if fd is not None else rd
        skus[code] = _sale_item(cost, period, rq, ra, tq, ta,
                                hist["_express"], hist["_qty"],
                                period_profit=float(rd["_profit"]) if rd is not None else 0.0)

    wh_spec = sum(1 for d in full["warehouse"].values() if d.get("_specOnly"))
    range_dates = sorted({v.get("_lastDate") or "" for v in rng["sale"].values() if v.get("_lastDate")})
    meta = {
        # 回显规范化后的区间：调用方据此就能发现「自己传的 2026-10-1 被当成别的区间」
        "date_from": df,
        "date_to": dt,
        "date_from_raw": date_from_raw,
        "date_to_raw": date_to_raw,
        # 区间内出库数据实际落在哪几天（可能比所选区间窄，也可能为空）
        "sale_date_range": [range_dates[0], range_dates[-1]] if range_dates else [],
        "warehouse_count": len(get_warehouses()),
        "sku_count": len(skus),
        # cost_period_range_count：成本取自所选区间；cost_period_all_count：区间内没卖、用全量历史兜底
        "cost_period_range_count": period_count["range"],
        "cost_period_all_count": period_count["all"],
        "sale_sku_count": len(rng["sale"]),
        "sale_sku_total": len(full["sale"]),
        "warehouse_sku_count": len(full["warehouse"]),
        # 入仓品里：有实际入仓记录的 / 只有资料价（还没录入仓记录）
        "warehouse_record_count": len(full["warehouse"]) - wh_spec,
        "warehouse_spec_count": wh_spec,
        "failed": full["failed"],
        "note": "supply/supplyGross/platformRate 取该 SKU 最近一个有效结算日（_priceDate）的单日价"
                "（无正向有效成交时回落区间/全量均价）；avgSupply/avgSupplyGross 为区间（或全量兜底）加权均价；"
                "多端多编码支持按店铺名与参考采购价分档（如一般货/中等货/优质货），同店铺多档时按每笔成交单价就近归入对应 SKU；"
                "price 留空请用报表真实客单价；null 回落到 default；"
                "_period=range 成本取自所选区间，=all 区间内没卖用全量历史兜底，"
                "=spec 入仓品只有资料、还没录入仓记录（用的是资料上的采购价）；"
                "_qty/_turnover 是区间内销量，_totalQty/_totalTurnover 是全量历史（判断样本大小用）；"
                "入仓品不按区间过滤，看 _lastDate / _priceDate 判断采购价日期；"
                "入仓品的 package 已并入「固定成本」（资料上的每袋打包费/难量化包材），"
                "同时单独给出 fixed 字段，两者不要重复相加；"
                "shipping 统一为每件运费：出库商品**按该 SKU 的历史记录均值**（不随所选区间变，"
                "历史无快递结算才退用区间值，仍无则 null 回落 default.shipping），"
                "入仓品**一律取「入仓品资料」里维护的运费(元/袋)**（不再用运输账单重算的实际运费，那个按单摊到每袋波动太大），"
                "资料没维护时给 null 回落 default.shipping；"
                "unitProfit 为单件毛利（元/件；毛利=收入+客户代收关联结算−商品/包材/人工/快递/刷单成本，与财务报表口径一致）："
                "出库商品口径同 _period（区间有出库取区间实际毛利÷区间销量，区间无出库用全量历史兜底并标 _period=all），"
                "入仓品区间有入仓记录取区间毛利÷区间袋数，否则取全部入仓记录毛利÷袋数（_period=spec 时为 null）；"
                "periodProfit 为所选时间段毛利合计（元）：出库按所选区间实际毛利、入仓品按所选区间入仓记录毛利，"
                "区间内无记录为 0，未传日期时为全量历史合计；"
                "sku 参数只过滤返回的 skus（多个用逗号/空格分隔），未命中的列在 meta.sku_missing；"
                "meta.sku_count 为本次返回的 SKU 数，其余计数（sale_sku_count 等）仍为全量汇总口径",
    }
    if sale_stats:
        meta["cost_period_range_count"] = int(sale_stats.get("range", meta["cost_period_range_count"]))
        meta["cost_period_all_count"] = int(sale_stats.get("all", meta["cost_period_all_count"]))
        meta["sale_sku_count"] = int(sale_stats.get("sale_sku_count", meta["sale_sku_count"]))
        meta["sale_sku_total"] = int(sale_stats.get("sale_sku_total", meta["sale_sku_total"]))
        if "sale_date_range" in sale_stats:
            meta["sale_date_range"] = sale_stats["sale_date_range"]
    if snapshot_updated_at is not None:
        meta["snapshot_updated_at"] = snapshot_updated_at
    return {
        "updatedAt": date.today().isoformat(),
        "default": _defaults(),
        "skus": skus,
        "meta": meta,
    }


def _snapshot_sale_collected(con, wanted: list[str] | None,
                             df: str = "", dt: str = "") -> dict:
    """从销售日表聚合出与 _sku_rows_sale 合并后相同形状的 dict（跨仓按 _merge_into 口径合并）。"""
    conds: list[str] = []
    params: list = []
    if wanted:
        conds.append("sku IN (" + ",".join("?" * len(wanted)) + ")")
        params.extend(wanted)
    if df:
        conds.append("date >= ?")
        params.append(df)
    if dt:
        conds.append("date <= ?")
        params.append(dt)
    sql = f"SELECT {_SALE_DAILY_COLS} FROM sale_daily"
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    by_wh: dict[str, dict[str, dict]] = {}
    for r in con.execute(sql, params):
        (wh, d_date, sku, qty, amount, gross, goods, labor, mat, oth, exp, brush, settle,
         profit, pos_qty, pos_amount, pos_gross, price_date, name, tier) = r
        per = by_wh.setdefault(str(wh), {})
        d = per.get(str(sku))
        if d is None:
            d = per[str(sku)] = {
                "_qty": 0.0, "_amount": 0.0, "_gross": 0.0, "_labor": 0.0,
                "_material": 0.0, "_material_only": 0.0, "_other": 0.0,
                "_express": 0.0, "_cogs": 0.0, "_brush": 0.0, "_settle": 0.0,
                "_profit": 0.0, "_name": "", "_tier": "", "_firstDate": "", "_lastDate": "",
                "_source": "sale",
            }
        d["_qty"] += float(qty or 0.0)
        d["_amount"] += float(amount or 0.0)
        d["_gross"] += float(gross or 0.0)
        d["_cogs"] += float(goods or 0.0)
        d["_labor"] += float(labor or 0.0)
        mat_f = float(mat or 0.0)
        oth_f = float(oth or 0.0)
        d["_material_only"] += mat_f
        d["_other"] += oth_f
        d["_material"] += mat_f + oth_f
        d["_express"] += float(exp or 0.0)
        d["_brush"] += float(brush or 0.0)
        d["_settle"] += float(settle or 0.0)
        d["_profit"] += float(profit or 0.0)
        date_s = str(d_date or "")
        if date_s:
            if not d["_firstDate"] or date_s < d["_firstDate"]:
                d["_firstDate"] = date_s
            if date_s > d["_lastDate"]:
                d["_lastDate"] = date_s
        pq = float(pos_qty or 0.0)
        pg = float(pos_gross or 0.0)
        pa = float(pos_amount or 0.0)
        if pq > 0 and (pg > 0 or pa > 0):
            pd_s = str(price_date or date_s)
            if not d.get("_priceDate") or pd_s > d["_priceDate"]:
                d["_priceDate"] = pd_s
                d["_latestQty"] = pq
                d["_latestAmount"] = pa
                d["_latestGross"] = pg
        if not d["_name"] and name:
            d["_name"] = str(name)
        if not d["_tier"] and tier:
            d["_tier"] = str(tier)
    out: dict = {}
    wh_order = [str(w.get("key") or "") for w in get_warehouses()]
    seen: set[str] = set()
    for wh in wh_order + [k for k in by_wh if k not in wh_order]:
        if wh in seen:
            continue
        seen.add(wh)
        per = by_wh.get(wh)
        if not per:
            continue
        for sku, d in per.items():
            if not d["_qty"]:
                continue   # 与 _sku_rows_sale 一致：区间净销量为 0 的桶不输出
            _merge_into(out, {sku: d})
    return out


def _snapshot_warehouse_full(daily_rows: list, spec_rows: list) -> dict:
    """从入仓日表 + spec 表还原「全量历史」入仓品汇总（形状同 _sku_rows_warehouse 合并结果）。"""
    acc: dict[tuple[str, str], dict] = {}
    for r in daily_rows:
        (wh, d_date, sku, qty, amount, gross, freight, pack, fixed, cogs, profit,
         deduction, pos_qty, pos_amount, pos_gross, pos_deduction, name, fb_freight) = r
        k = (str(wh), str(sku))
        a = acc.get(k)
        if a is None:
            a = acc[k] = {
                "qty": 0.0, "amount": 0.0, "gross": 0.0, "freight": 0.0, "pack": 0.0,
                "fixed": 0.0, "cogs": 0.0, "profit": 0.0, "deduction": 0.0,
                "first": "", "last": "", "name": "", "fb": 0.0,
                "price_date": "", "latest_qty": 0.0, "latest_amount": 0.0,
                "latest_gross": 0.0, "latest_deduction": 0.0,
            }
        a["qty"] += float(qty or 0.0)
        a["amount"] += float(amount or 0.0)
        a["gross"] += float(gross or 0.0)
        a["freight"] += float(freight or 0.0)
        a["pack"] += float(pack or 0.0)
        a["fixed"] += float(fixed or 0.0)
        a["cogs"] += float(cogs or 0.0)
        a["profit"] += float(profit or 0.0)
        a["deduction"] = max(a["deduction"], float(deduction or 0.0))
        a["fb"] = max(a["fb"], float(fb_freight or 0.0))
        date_s = str(d_date or "")
        if date_s:
            if not a["first"] or date_s < a["first"]:
                a["first"] = date_s
            if date_s > a["last"]:
                a["last"] = date_s
        pq = float(pos_qty or 0.0)
        pg = float(pos_gross or 0.0)
        pa = float(pos_amount or 0.0)
        if pq > 0 and (pg > 0 or pa > 0) and date_s > (a["price_date"] or ""):
            a["price_date"] = date_s
            a["latest_qty"] = pq
            a["latest_amount"] = pa
            a["latest_gross"] = pg
            a["latest_deduction"] = float(pos_deduction or 0.0)
        if str(name or "") > a["name"]:
            a["name"] = str(name or "")

    by_wh: dict[str, dict[str, dict]] = {}
    for (wh, sku), a in acc.items():
        if not a["qty"]:
            continue   # 与 _sku_rows_warehouse 一致：全量入仓袋数为 0 的 sku 不输出
        d = {
            "_qty": a["qty"], "_amount": a["amount"], "_gross": a["gross"],
            "_freight": a["freight"], "_freightFallback": a["fb"], "_pack": a["pack"],
            "_fixed": a["fixed"], "_cogs": a["cogs"], "_profit": a["profit"],
            "_deduction": round(a["deduction"], 6), "_name": a["name"],
            "_source": "warehouse", "_lastDate": a["last"],
        }
        if a["price_date"]:
            d["_priceDate"] = a["price_date"]
            d["_latestQty"] = a["latest_qty"]
            d["_latestAmount"] = a["latest_amount"]
            d["_latestGross"] = a["latest_gross"]
            d["_latestDeduction"] = round(a["latest_deduction"], 6)
        by_wh.setdefault(wh, {})[sku] = d

    spec_by_wh: dict[str, list] = {}
    for r in spec_rows:
        wh, sku, name, purchase_price, freight, fixed_cost, pack_cost, deduction = r
        spec_by_wh.setdefault(str(wh), []).append(r)

    out: dict = {}
    wh_order = [str(w.get("key") or "") for w in get_warehouses()]
    seen: set[str] = set()
    for wh in wh_order + [k for k in set(by_wh) | set(spec_by_wh) if k not in wh_order]:
        if wh in seen:
            continue
        seen.add(wh)
        part: dict = {}
        for sku, d in (by_wh.get(wh) or {}).items():
            part[sku] = d
        for (wkey, sku, name, purchase_price, freight, fixed_cost, pack_cost, deduction) in (spec_by_wh.get(wh) or []):
            code = str(sku or "").strip()
            if not code or code in part:
                continue
            pp = float(purchase_price or 0.0)
            dd = float(deduction or 0.0)
            part[code] = {
                "_qty": 1.0,
                "_amount": round(pp * (1 - dd), 6),
                "_gross": pp,
                "_freight": float(freight or 0.0),
                "_freightFallback": float(freight or 0.0),
                "_pack": float(pack_cost or 0.0),
                "_fixed": float(fixed_cost or 0.0),
                "_cogs": 0.0,
                "_profit": 0.0,
                "_deduction": round(dd, 6),
                "_name": str(name or ""),
                "_source": "warehouse",
                "_specOnly": True,
                "_lastDate": "",
            }
        if part:
            _merge_into(out, part)
    return out


def _snapshot_warehouse_period(daily_rows: list, df: str, dt: str) -> dict:
    """所选时间段内按入仓日表汇总各 sku 的入仓毛利/袋数（形状同 _sku_rows_warehouse_period 合并结果）。"""
    out: dict[str, dict] = {}
    for r in daily_rows:
        wh, d_date, sku = r[0], r[1], r[2]
        if df and str(d_date) < df:
            continue
        if dt and str(d_date) > dt:
            continue
        p = out.get(str(sku))
        if p is None:
            p = out[str(sku)] = {"_qty": 0.0, "_profit": 0.0}
        p["_qty"] += float(r[3] or 0.0)
        p["_profit"] += float(r[10] or 0.0)
    return out


def _payload_from_snapshot(df: str, dt: str, wanted: list[str],
                           date_from_raw: str, date_to_raw: str) -> dict:
    """完全从独立快照库组装响应（不触碰业务数据库）。"""
    has_range = bool(df or dt)
    con = _snapshot_conn()
    try:
        snapshot_updated_at = _meta_get(con, "data_updated_at") or _meta_get(con, "last_check_at")
        try:
            failed = json.loads(_meta_get(con, "last_errors") or "[]")
            if not isinstance(failed, list):
                failed = []
        except Exception:  # noqa: BLE001
            failed = []
        sale_stats = None
        if wanted:
            # 指定 sku 时销售日表可在 SQL 侧过滤，但 meta 里的总数仍按全量口径给出
            full_skus = {
                str(r[0]) for r in con.execute("SELECT DISTINCT sku FROM sale_daily").fetchall()
            }
            if has_range:
                lo, hi = df or "0000-00-00", dt or "9999-99-99"
                range_skus = {
                    str(r[0]) for r in con.execute(
                        "SELECT DISTINCT sku FROM sale_daily WHERE date>=? AND date<=?",
                        (lo, hi),
                    ).fetchall()
                }
                dr = con.execute(
                    "SELECT MIN(date), MAX(date) FROM sale_daily WHERE date>=? AND date<=?",
                    (lo, hi),
                ).fetchone()
            else:
                range_skus = set(full_skus)
                dr = con.execute("SELECT MIN(date), MAX(date) FROM sale_daily").fetchone()
            sale_stats = {
                "range": len(range_skus),
                "all": len(full_skus - range_skus),
                "sale_sku_count": len(range_skus),
                "sale_sku_total": len(full_skus),
                "sale_date_range": [dr[0], dr[1]] if dr and dr[0] and dr[1] else [],
            }
        sale_full = _snapshot_sale_collected(con, wanted or None, "", "")
        sale_rng = (
            _snapshot_sale_collected(con, wanted or None, df, dt) if has_range else sale_full
        )
        wh_rows = con.execute(
            f"SELECT {_WAREHOUSE_DAILY_COLS} FROM warehouse_daily"
        ).fetchall()
        spec_rows = con.execute(
            f"SELECT {_WAREHOUSE_SPEC_COLS} FROM warehouse_spec"
        ).fetchall()
    finally:
        con.close()
    full = {
        "sale": sale_full,
        "warehouse": _snapshot_warehouse_full(wh_rows, spec_rows),
        "failed": failed,
    }
    if has_range:
        rng = {
            "sale": sale_rng,
            "warehouse": {},
            "warehouse_period": _snapshot_warehouse_period(wh_rows, df, dt),
        }
    else:
        rng = full
    return _assemble_payload(
        rng, full, df, dt, date_from_raw, date_to_raw,
        snapshot_updated_at=snapshot_updated_at or None,
        sale_stats=sale_stats,
    )


def _filter_payload(payload: dict, wanted: list[str]) -> dict:
    """按请求指定的 sku 过滤响应（进程缓存里始终存全量，避免按 sku 分键把缓存打爆）。"""
    if not wanted:
        return payload
    all_skus = payload.get("skus") or {}
    wanted_set = set(wanted)
    filtered = {code: item for code, item in all_skus.items() if code in wanted_set}
    meta = dict(payload.get("meta") or {})
    meta["sku_filter"] = wanted
    meta["sku_missing"] = [c for c in wanted if c not in all_skus]
    meta["sku_count"] = len(filtered)
    return {**payload, "skus": filtered, "meta": meta}


@router.get("/sku-costs")
def sku_costs(
    request: Request,
    date_from: str = "",
    date_to: str = "",
    sku: str = "",     # 只查指定 skuId（可多个：英文/中文逗号或空格分隔）；留空返回全部
    refresh: int = 0,   # 1 = 跳过 10 分钟进程缓存，强制重算（改完商品编码/店铺后立即生效）
    x_api_token: str = Header(""),
    authorization: str = Header(""),
):
    """按京东 skuId 返回单件成本口径（对方成本表的直接替代），并给出单件毛利 / 时间段毛利。

    查询参数：
    - ``date_from`` / ``date_to``：统计区间，``YYYY-MM-DD``（前导零可省，也支持 ``2026/10/1``）。
      只影响**出库商品**的单件均值与时间段毛利，留空表示全量历史。
      入仓品不按区间过滤（采购价是快照，用最近已知价），但会给出 ``_lastDate`` 标明价格日期。
    - ``sku``：只返回指定京东 skuId（支持多个，英文/中文逗号或空格分隔）；不传返回全部。
      过滤只作用于响应，不改变任何口径；未命中的 skuId 列在 ``meta.sku_missing``。
    - 每个 SKU 额外返回 ``unitProfit``（单件毛利，元/件）与 ``periodProfit``（所选时间段毛利合计，元）：
      毛利口径与财务报表一致（收入 + 客户代收关联结算 − 商品/包材/人工/快递/刷单成本）。
    - 区间内**没有出库记录**的商品仍会返回（``_period=all``，成本用全量历史兜底）；每个出库商品
      都带 ``_firstDate`` / ``_lastDate``，可用来确认数据到底落在哪几天。
    - ``refresh=1``：强制同步重建所选区间（不传日期=全量）的快照数据后再返回（改完商品编码/店铺后立即生效）。

    数据源：优先读独立的日粒度快照库 ``data/openapi_snapshot.db``（按分仓×日期×SKU 预汇总，
    后台线程每 60 秒按业务库变更增量同步）；快照首次构建尚未完成或读取异常时自动回退实时计算。

    鉴权：请求头 ``X-Api-Token: <token>``（或 ``Authorization: Bearer <token>``）。
    令牌连续错误按客户端 IP 分级锁定（见 app/login_guard.py）。
    """
    _require_token(request, x_api_token, authorization)

    # 规范化日期：库里是 YYYY-MM-DD 字符串、区间走字符串比较，
    # 传 2026-10-1 会让 10-01~10-09 被整段过滤掉（详见 _norm_date 注释）
    df = _norm_date(date_from, "date_from")
    dt = _norm_date(date_to, "date_to")
    if df and dt and df > dt:
        df, dt = dt, df
    wanted = list(dict.fromkeys(
        x for x in re.split(r"[,，\s]+", (sku or "").strip()) if x
    ))

    # 快照库就绪：直接按日粒度日表聚合（毫秒级），refresh=1 强制同步重建所选区间
    if snapshot_ready():
        if refresh:
            try:
                sync_snapshot(force_range=(df, dt))
            except Exception as e:  # noqa: BLE001 - 同步异常仍尝试读现有快照
                print("[对外快照] refresh 同步失败:", e)
        try:
            payload = _payload_from_snapshot(df, dt, wanted, date_from, date_to)
            return _filter_payload(payload, wanted)
        except Exception as e:  # noqa: BLE001 - 快照读取异常回退实时链路，保证接口可用
            print("[对外快照] 读取失败，回退实时计算:", e)

    # ---- 以下为实时回退链路（快照未就绪/异常时使用，口径与快照完全一致） ----
    ck = (df, dt)
    now = datetime.now()
    # 同 _collect：按区间分键缓存，过期项惰性淘汰，不要 clear 整张表
    for k in [k for k, (t, _) in _CACHE.items() if now - t >= _CACHE_TTL]:
        _CACHE.pop(k, None)
    if refresh:
        _CACHE.pop(ck, None)
    hit = _CACHE.get(ck)
    if hit is not None:
        return _filter_payload(hit[1], wanted)

    # 方案 B：区间汇总 + 全量历史汇总。
    # 区间内没卖的商品也用全量历史给出成本（不让对方回落全店口径），并标 _period=all 让人看得见。
    has_range = bool(df or dt)
    rng = _collect(df, dt, refresh=bool(refresh)) if has_range else None
    full = _collect("", "", refresh=bool(refresh))
    if rng is None:
        rng = full
    payload = _assemble_payload(rng, full, df, dt, date_from, date_to)
    _CACHE[ck] = (datetime.now(), payload)
    return _filter_payload(payload, wanted)