from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import (
    current_warehouse_name,
    get_current_key,
    get_db,
    get_sessionmaker,
    key_exists,
)
from ..models import (
    CodeMapping,
    DropshipBill,
    FinanceRecord,
    Inbound,
    Outbound,
    OutboundLine,
    Product,
    StockMovement,
    Unit,
    User,
    WarehouseProduct,
)
from ..services import (
    _latest_inbound_dates,
    default_conversions,
    recompute_product,
    seed_units,
    warehouse_party_key,
    warehouse_tokens,
)

router = APIRouter(prefix="/api", tags=["products"])


class PackItem(BaseModel):
    product_id: int
    quantity: float
    unit: str = "个"


class PackOrderLink(BaseModel):
    """包材 → 关联结算（订单商品）的反向关联项：某订单商品每售出 1 单消耗本包材多少。"""
    product_id: int
    quantity: float
    unit: str = "个"


class StockLinkIn(BaseModel):
    """订单商品 → 库存商品（大类）的扣减关联项。"""
    product_id: int
    multiplier: float = 1.0  # 1单订单商品 = multiplier × 该库存商品默认单位


class StockSchemeIn(BaseModel):
    """一套扣减方案：方案名 + 扣减清单（库存商品 × 倍数）。"""
    name: str = ""
    links: list[StockLinkIn] = []


class CodeEntry(BaseModel):
    """多端商品的一条额外编码：
    - code：平台 SKU（如京东 skuId）；
    - shop：该编码所属店铺名（留空 = 通用）；
    - label：可选档位名（如 优质货 / 中等货 / 一般货）；
    - price：可选参考采购价（元/默认单位）；同店铺或通用下有 ≥2 条填了正数价格时，
      对外成本接口按每笔出库单件成交价就近归类到对应 SKU。
    """

    code: str = ""
    shop: str = ""
    label: str = ""
    price: float | None = None


class ProductIn(BaseModel):
    code: str = ""
    name: str
    category: str = ""
    sub_category_code: str | None = None  # 二级材料/耗材分组编码（空=自动归类）
    product_type: str = "stock"  # stock 库存商品 / order 订单商品
    base_unit: str = "克"
    default_unit: str = ""
    spec: str = ""
    sale_price: float = 0.0
    unit_cost: float = 0.0
    weight_kg: float = 0.0  # 单件毛重(kg/默认单位)
    free_shipping: bool = False  # 包邮：出库不计快递费（订单商品勾它，或其关联的库存大类勾它，都算包邮）
    # 这个商品默认发哪家快递（「快递费」页配置的快递公司 id；空=用默认快递）
    express_carrier: str | None = None
    conversions: dict[str, float] = {}
    pack_items: list[PackItem] = []
    # 包材 → 关联结算（订单商品）反向关联：None = 不改（兼容未升级客户端）；
    # 传列表 = 以本次为准，同步这些订单商品 pack_items 里对本包材的引用（增/改/删）。
    pack_order_links: list[PackOrderLink] | None = None
    pack_fee: float = 0.0
    # 订单商品自带的按单人工打包费（元/单，默认单位「单」；None = 未传，更新时保留原值）
    labor_cost: float | None = None
    stock_product_id: int | None = None  # 订单商品关联的库存商品（单关联，兼容旧客户端；多关联请看 stock_links）
    multiplier: float = 1.0  # 1单订单商品 = multiplier × 库存商品默认单位
    # 订单商品可关联多个扣减库存商品：[{product_id, multiplier}]；None = 未提供（回退单关联字段）
    stock_links: list[StockLinkIn] | None = None
    # 多套扣减方案：[{name, links:[{product_id, multiplier}]}]。
    # None = 未提供（保留原有方案，兼容未升级客户端）；[] = 清空（只剩 stock_links 那一套）
    stock_schemes: list[StockSchemeIn] | None = None
    # 多端商品：同一规格在多个店铺各有一个编码（如京东多店铺 skuId）。
    # None = 未提供（保留原值，兼容未升级客户端）；True/False = 显式开关
    multi_code: bool | None = None
    # 额外编码：[{code, shop}]；None = 未提供（保留原值）；[] = 清空
    codes: list[CodeEntry] | None = None
    # 仓储方（聚水潭出库单的「仓储方」列）：出库单没有 SKU 时用它区分同名商品。
    # 空 = 不限；多个用 、,; 分隔。None = 未提供（保留原值，兼容未升级客户端）
    warehouse_party: str | None = None
    # 改基础单位（计数「个」↔ 重量「克」）时的换算关系：1（旧）基础单位 = unit_change_ratio（新）基础单位。
    # 商品已有库存流水/入库记录/库存时必须给（见 _rescale_base_unit_change）；没有历史数据时可省。
    unit_change_ratio: float | None = None
    is_active: bool = True
    # 编码冲突时是否「替换」：True = 把占用该编码的原商品（主编码 / 多端商品编码）上的那条编码清掉、改给当前商品。
    # 用户点前端弹出的「替换编码」按钮时传；不传就返回 409，让前端弹按钮。
    code_takeover: bool = False
    # 代发价（参考成本）调整的生效日期 YYYY-MM-DD：改了 unit_cost 且传了它时，
    # 保存后自动把该日期起（含）的历史代发销售行成本、单据总成本、代发应付账单一起按新价重算。
    # 不传（None/空）= 只影响之后的新单（原有行为）。
    unit_cost_effective_date: str | None = None


def _last_in_map(db: Session) -> dict[int, dict]:
    """每个商品「最近一次录入」的入库价，一次查询算完（避免逐商品查库）。

    最近 = 按录入顺序取该商品最后一条入库（id 最大，即用户最后录的那笔，跟补录旧日期无关）。
    返回 {product_id: {"base_price": 折算到基础单位的单价, "unit": 录入时的单位,
                      "unit_price": 录入时的单价, "date": 日期}}
    用途：入库时自动带出上次的单价（用户改价 → 下次自动跟着变）；没有入库记录的商品不在结果里。
    """
    latest = (
        select(Inbound.product_id, func.max(Inbound.id).label("mid"))
        .where(Inbound.quantity_base > 0)   # 零数量 = 只记运费的开支单，没有入库价
        .group_by(Inbound.product_id)
        .subquery()
    )
    rows = db.execute(
        select(Inbound, Product.conversions)
        .join(latest, Inbound.id == latest.c.mid)
        .join(Product, Product.id == Inbound.product_id)
    ).all()
    out: dict[int, dict] = {}
    for rec, conversions in rows:
        factor = ((conversions or {}).get(rec.unit, 1) or 1)
        out[rec.product_id] = {
            "base_price": round((rec.unit_price or 0) / factor, 8),
            "unit": rec.unit or "",
            "unit_price": rec.unit_price or 0.0,
            "date": rec.date or "",
        }
    return out


def _to_dict(p: Product, db: Session | None = None, last_in: dict[int, dict] | None = None) -> dict:
    sp_name = ""
    if p.stock_product_id and db:
        sp = db.get(Product, p.stock_product_id)
        sp_name = sp.name if sp else ""
    li = (last_in or {}).get(p.id) or {}
    # 多扣减关联清单（含商品名与单位，供前端直接展示）；旧数据无 stock_links 时用单关联字段兜底
    raw_links = list(p.stock_links or [])
    if not raw_links and p.stock_product_id:
        raw_links = [{"product_id": p.stock_product_id, "multiplier": p.multiplier or 1.0}]
    links = []
    for it in raw_links:
        pid = (it or {}).get("product_id")
        sp = db.get(Product, pid) if (db and pid) else None
        if not sp:
            continue
        links.append({
            "product_id": sp.id,
            "name": sp.name,
            "category": sp.category,
            "multiplier": float((it or {}).get("multiplier") or 1.0),
            "default_unit": sp.default_unit or sp.base_unit,
        })
    # 多套扣减方案（含每项库存商品「最近一次采购入库」的日期，前端据此提示会自动选哪一套）
    raw_schemes = [s for s in (getattr(p, "stock_schemes", None) or []) if isinstance(s, dict)]
    schemes_out: list[dict] = []
    if raw_schemes:
        _pids = [(it or {}).get("product_id") for s in raw_schemes for it in (s.get("links") or [])]
        last_dates = _latest_inbound_dates(db, _pids) if db else {}
        for i, s in enumerate(raw_schemes):
            s_links = []
            for it in (s.get("links") or []):
                pid = (it or {}).get("product_id")
                sp = db.get(Product, pid) if (db and pid) else None
                if not sp:
                    continue
                s_links.append({
                    "product_id": sp.id,
                    "name": sp.name,
                    "category": sp.category,
                    "multiplier": float((it or {}).get("multiplier") or 1.0),
                    "default_unit": sp.default_unit or sp.base_unit,
                    "last_in_date": last_dates.get(sp.id, ""),
                })
            if s_links:
                schemes_out.append({"name": (s.get("name") or "").strip() or f"方案{i + 1}", "links": s_links})
    return {
        "id": p.id,
        "code": p.code,
        # 多端商品：多店铺多编码。codes=[{code, shop}]，shop 为空 = 通用编码（没匹配到店铺的订单归它）
        "multi_code": bool(getattr(p, "multi_code", False)),
        "codes": [dict(it) for it in (getattr(p, "codes", None) or []) if isinstance(it, dict)],
        # 仓储方（聚水潭导入按它区分同名商品；空 = 不限）
        "warehouse_party": getattr(p, "warehouse_party", "") or "",
        "name": p.name,
        "category": p.category,
        "sub_category_code": getattr(p, "sub_category_code", "") or "",
        "product_type": p.product_type,
        "base_unit": p.base_unit,
        "default_unit": p.default_unit,
        "spec": p.spec,
        "sale_price": p.sale_price,
        "unit_cost": p.unit_cost,
        # 最近一次录入的入库价（入库时自动带出、用户可改；下次入库就会用新的那次价格）
        "last_in_price": li.get("base_price") or 0.0,        # 按基础单位
        "last_in_unit": li.get("unit") or "",
        "last_in_unit_price": li.get("unit_price") or 0.0,   # 最近一次录入时的原始单位单价
        "last_in_date": li.get("date") or "",
        "weight_kg": p.weight_kg or 0,
        "free_shipping": bool(p.free_shipping),
        "express_carrier": p.express_carrier or "",
        "conversions": p.conversions or {},
        "pack_items": p.pack_items or [],
        "pack_fee": p.pack_fee,
        "labor_cost": float(getattr(p, "labor_cost", 0.0) or 0.0),
        "stock_product_id": p.stock_product_id,
        "stock_product_name": sp_name,
        "multiplier": p.multiplier,
        "stock_links": links,
        # 多套扣减方案：[{name, links:[{product_id, name, multiplier, last_in_date}]}]，空 = 只有上面那一套
        "stock_schemes": schemes_out,
        "is_active": p.is_active,
        "stock": p.stock,
        "avg_cost": p.avg_cost,
        "stock_value": p.stock_value,
        "workload": getattr(p, "workload", 0) or 0,
    }


def _validate_stock_links(db: Session, data: ProductIn) -> list[dict]:
    """订单商品 → 库存商品 的扣减关联校验（支持多个），返回规范化清单。

    - 显式传 stock_links（含空数组 = 代发）时按其校验；
    - 未传（None）时回退旧的单关联字段 stock_product_id + multiplier；
    - 重复关联同一库存商品只保留第一项。
    """
    raw: list = list(data.stock_links) if data.stock_links is not None else []
    if data.stock_links is None:
        if not data.stock_product_id:
            return []
        raw = [StockLinkIn(product_id=data.stock_product_id, multiplier=data.multiplier)]
    links, seen = [], set()
    for it in raw:
        sp = db.get(Product, it.product_id)
        if not sp:
            raise HTTPException(400, "关联的库存商品不存在")
        if sp.product_type != "stock":
            raise HTTPException(400, "只能关联「库存商品」（大类）作为扣减对象")
        if sp.id in seen:
            continue
        mult = float(it.multiplier or 0)
        if mult <= 0:
            raise HTTPException(400, f"「{sp.name}」的扣减倍数必须大于 0")
        seen.add(sp.id)
        links.append({"product_id": sp.id, "multiplier": mult})
    return links


def _validate_stock_schemes(db: Session, data: ProductIn) -> list[dict]:
    """校验并规范化「多套扣减方案」→ [{name, links:[{product_id, multiplier}]}]。

    - 每套方案至少要有一个扣减项（空方案没有意义，且会让自动选方案选到空扣减）；
    - 库存商品必须是 product_type=stock、倍数 > 0；同一套里重复的库存商品只保留第一项；
    - 方案名留空则按顺序补「方案1／方案2…」。
    """
    if data.stock_schemes is None:
        return []
    out: list[dict] = []
    for i, s in enumerate(data.stock_schemes):
        links, seen = [], set()
        for it in (s.links or []):
            sp = db.get(Product, it.product_id)
            if not sp:
                raise HTTPException(400, "关联的库存商品不存在")
            if sp.product_type != "stock":
                raise HTTPException(400, "只能关联「库存商品」（大类）作为扣减对象")
            if sp.id in seen:
                continue
            mult = float(it.multiplier or 0)
            if mult <= 0:
                raise HTTPException(400, f"「{sp.name}」的扣减倍数必须大于 0")
            seen.add(sp.id)
            links.append({"product_id": sp.id, "multiplier": mult})
        name = (s.name or "").strip() or f"方案{i + 1}"
        if not links:
            raise HTTPException(400, f"扣减方案「{name}」至少要有一个扣减库存商品")
        out.append({"name": name, "links": links})
    return out


def _validate_pack_order_links(
    db: Session, links: list[PackOrderLink], exclude_id: int | None = None
) -> dict[int, dict]:
    """校验「包材 → 关联结算（订单商品）」反向关联清单，返回 {订单商品id: {quantity, unit}}。"""
    desired: dict[int, dict] = {}
    for it in links:
        oid = int(it.product_id or 0)
        if exclude_id and oid == exclude_id:
            raise HTTPException(400, "包材不能关联自身")
        op = db.get(Product, oid)
        if not op:
            raise HTTPException(400, "关联的「关联结算」商品不存在")
        if op.product_type != "order":
            raise HTTPException(400, f"「{op.name}」不是关联结算（订单商品），包材只能关联订单商品")
        if oid in desired:
            continue
        qty = float(it.quantity or 0)
        if qty <= 0:
            raise HTTPException(400, f"关联结算「{op.name}」的使用数量必须大于 0")
        desired[oid] = {"quantity": qty, "unit": (it.unit or "").strip() or "个"}
    return desired


def _sync_pack_order_links(db: Session, pack_pid: int, desired: dict[int, dict] | None) -> None:
    """把「包材 → 关联结算」反向关联同步进订单商品的 pack_items（双向打通）。

    desired=None 表示本次不改；{} 表示解除本包材的全部关联。
    只增删改「本包材」在订单商品 pack_items 里的那一项，其它包材/人工项原样保留。
    """
    if desired is None:
        return
    order_prods = db.execute(select(Product).where(Product.product_type == "order")).scalars().all()
    for op in order_prods:
        items = [dict(it) for it in (op.pack_items or []) if isinstance(it, dict)]
        want = desired.get(op.id)
        new_items: list[dict] = []
        inserted = False
        changed = False
        for it in items:
            if int(it.get("product_id") or 0) == pack_pid:
                if want is None:
                    changed = True
                    continue
                if not inserted:
                    entry = {"product_id": pack_pid, "quantity": want["quantity"], "unit": want["unit"]}
                    if it != entry:
                        changed = True
                    new_items.append(entry)
                    inserted = True
                else:
                    changed = True   # 去掉重复项
                continue
            new_items.append(it)
        if want is not None and not inserted:
            new_items.append({"product_id": pack_pid, "quantity": want["quantity"], "unit": want["unit"]})
            changed = True
        if changed:
            op.pack_items = new_items


@router.get("/product-shops")
def list_product_shops(limit: int = 60, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """出库单里出现过的店铺 / 客户名（按单量倒序）。

    多端商品要按「店铺」把销量算到对应编码上，而出库单存的是完整店铺名
    （如「梓云茶蔬菜源头直发京东自营专区」），这里给前端做下拉候选，避免手打简称对不上。
    """
    rows = db.execute(
        select(func.trim(Outbound.customer), func.count())
        .where(func.trim(func.coalesce(Outbound.customer, "")) != "")
        .group_by(func.trim(Outbound.customer))
        .order_by(func.count().desc())
        .limit(max(1, min(limit, 200)))
    ).all()
    return [{"name": name, "count": int(n)} for name, n in rows]


@router.get("/product-warehouses")
def list_product_warehouses(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """商品里已经用过的「仓储方」候选（供商品弹窗下拉，避免手打不一致）。

    仓储方可能一个商品填多个（、,; 分隔），这里拆开去重后按使用次数倒序返回。
    """
    counts: dict[str, int] = {}
    rows = db.execute(
        select(Product.warehouse_party).where(func.trim(func.coalesce(Product.warehouse_party, "")) != "")
    ).scalars().all()
    for v in rows:
        for t in warehouse_tokens(v):
            counts[t] = counts.get(t, 0) + 1
    return [{"name": k, "count": n} for k, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]


@router.get("/stocks")
def list_stock_products(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """库存商品（大类）列表，供订单商品关联选择。"""
    rows = db.execute(
        select(Product).where(Product.product_type == "stock", Product.is_active == True).order_by(Product.category, Product.name)
    ).scalars()
    return [
        {
            "id": p.id, "name": p.name, "category": p.category,
            "base_unit": p.base_unit, "default_unit": p.default_unit or p.base_unit,
            "conversions": p.conversions or {}, "stock": p.stock,
        }
        for p in rows
    ]


@router.get("/units")
def list_units(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    seed_units(db)
    return [
        {"id": u.id, "name": u.name, "category": u.category, "gram_per_unit": u.gram_per_unit}
        for u in db.execute(select(Unit).order_by(Unit.id)).scalars()
    ]


class UnitIn(BaseModel):
    name: str
    category: str  # weight / count
    gram_per_unit: float | None = None


@router.post("/units")
def create_unit(data: UnitIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "单位名称不能为空")
    if data.category not in ("weight", "count"):
        raise HTTPException(400, "类型必须为 weight 或 count")
    if db.scalar(select(Unit).where(Unit.name == name)):
        raise HTTPException(400, f"单位「{name}」已存在")
    if data.category == "weight" and (not data.gram_per_unit or data.gram_per_unit <= 0):
        raise HTTPException(400, "重量类单位必须填写每单位克数")
    u = Unit(
        name=name,
        category=data.category,
        gram_per_unit=data.gram_per_unit if data.category == "weight" else None,
        is_standard=False,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return {"id": u.id, "name": u.name, "category": u.category, "gram_per_unit": u.gram_per_unit}


@router.delete("/units/{uid}")
def delete_unit(uid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    u = db.get(Unit, uid)
    if not u:
        raise HTTPException(404, "单位不存在")
    if u.is_standard:
        raise HTTPException(400, "标准单位不可删除")
    db.delete(u)
    db.commit()
    return {"ok": True}


@router.get("/products")
def list_products(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = db.execute(select(Product).order_by(Product.is_active.desc(), Product.category, Product.name)).scalars()
    last_in = _last_in_map(db)   # 一次查询拿到所有商品的最近入库价，供入库自动带出
    return [_to_dict(p, db, last_in) for p in rows]


def _code_pair(it) -> tuple[str, str]:
    """取一条编码项的 (code, shop)：兼容 dict（库里存的 JSON）与 CodeEntry 模型（请求体）。"""
    if isinstance(it, dict):
        return str(it.get("code") or "").strip(), str(it.get("shop") or "").strip()
    return str(getattr(it, "code", "") or "").strip(), str(getattr(it, "shop", "") or "").strip()


def _norm_code_entry(it, strict: bool = True) -> dict | None:
    """规范化单条多端编码项 → {code, shop[, label][, price]}。"""
    code, shop = _code_pair(it)
    if not code:
        return None
    raw_label = it.get("label") if isinstance(it, dict) else getattr(it, "label", "")
    raw_price = it.get("price") if isinstance(it, dict) else getattr(it, "price", None)
    label = str(raw_label or "").strip()
    if strict:
        if len(code) > 128:
            raise HTTPException(400, f"编码「{code[:20]}…」过长（≤128 字）")
        if len(shop) > 64:
            raise HTTPException(400, f"店铺名「{shop[:20]}…」过长（≤64 字）")
        if len(label) > 32:
            raise HTTPException(400, f"档位名「{label[:20]}…」过长（≤32 字）")
    price: float | None = None
    if raw_price is not None and str(raw_price).strip() != "":
        try:
            pv = float(raw_price)
        except (TypeError, ValueError):
            if strict:
                raise HTTPException(400, f"编码「{code}」参考采购价格式无效：{raw_price}")
            pv = 0.0
        if pv < 0:
            if strict:
                raise HTTPException(400, f"编码「{code}」参考采购价不能为负数")
            pv = 0.0
        if pv > 0:
            price = round(pv, 4)
    entry: dict = {"code": code, "shop": shop}
    if label:
        entry["label"] = label
    if price is not None:
        entry["price"] = price
    return entry


def _norm_codes(raw: list | None) -> list[dict]:
    """规范化「多端商品」的额外编码 → [{code, shop[, label][, price]}]：去空白、丢空编码、同编码只留第一条。"""
    out: list[dict] = []
    seen: set[str] = set()
    for it in (raw or []):
        entry = _norm_code_entry(it, strict=True)
        if not entry or entry["code"] in seen:
            continue
        seen.add(entry["code"])
        out.append(entry)
    return out


def _invalidate_open_api_cache() -> None:
    """商品编码/多端分档变更后立即失效对外成本表进程缓存（无需等 10 分钟 TTL）。"""
    try:
        from .open_api import invalidate_cache
        invalidate_cache()
    except Exception:  # noqa: BLE001
        pass


def _all_codes_of(p: Product) -> list[str]:
    """一个商品**生效中**的全部编码：主编码 + （多端商品才生效的）额外编码。"""
    out: list[str] = []
    main = (getattr(p, "code", "") or "").strip()
    if main:
        out.append(main)
    if getattr(p, "multi_code", False):
        for it in (getattr(p, "codes", None) or []):
            c, _shop = _code_pair(it)
            if c:
                out.append(c)
    return out


def _take_codes(db: Session, codes: list[str], exclude_id: int | None = None, takeover: bool = False) -> None:
    """校验这批编码没被别的商品占着（编码全局唯一：主编码 + 多端商品额外编码）。

    被占用且没点「替换」→ 409（detail 带占用方，前端据此弹「替换编码」按钮）；
    点了替换（takeover=True）→ 把原商品上占用该编码的那一条清掉（主编码清空 / 额外编码移除）。
    """
    wanted = [c.strip() for c in (codes or []) if (c or "").strip()]
    if not wanted:
        return
    owners: dict[str, Product] = {}
    for p in db.execute(select(Product)).scalars():
        if exclude_id and p.id == exclude_id:
            continue
        for c in _all_codes_of(p):
            owners.setdefault(c, p)
    conflicts = [(c, owners[c]) for c in wanted if c in owners]
    if not conflicts:
        return
    code, owner = conflicts[0]
    if not takeover:
        raise HTTPException(409, detail={
            "message": f"编码「{code}」已被商品「{owner.name}」使用（编码全局唯一）",
            "code_conflict": {
                "id": owner.id, "name": owner.name, "code": code,
                "more": [{"code": c, "name": o.name} for c, o in conflicts[1:]],
            },
        })
    for c, o in conflicts:
        if (o.code or "").strip() == c:
            o.code = ""   # 替换：原商品的主编码清空
        else:
            o.codes = [dict(it) for it in (o.codes or [])
                       if str((it or {}).get("code") or "").strip() != c]


def _assert_product_name_available(
    db: Session, name: str, warehouse_party: str | None, exclude_id: int | None = None
) -> None:
    """同名商品只允许按「不同仓储方」并存。

    聚水潭出库单没有 SKU 列，同名商品只能靠「仓储方」区分（如 芳谊干货仓=代发 / 自营仓=扣库存）。
    仓储方留空表示不限（通用），所以「通用 + 通用」仍算重名，而「通用 + 芳谊仓」可以并存。
    """
    want = warehouse_party_key(warehouse_party)
    rows = db.execute(
        select(Product).where(Product.name == name.strip())
    ).scalars().all()
    for p in rows:
        if exclude_id and p.id == exclude_id:
            continue
        if warehouse_party_key(getattr(p, "warehouse_party", "")) == want:
            scope = f"（仓储方：{warehouse_party.strip()}）" if want else ""
            raise HTTPException(
                400,
                f"商品「{name.strip()}」已存在{scope}。\n"
                f"如果要按渠道区分同名商品，请在「多端商品」里给两条商品填写不同的「仓储方」"
                f"（如一条填 云南芳谊昆明（干货）仓、另一条留空）。",
            )


@router.post("/products")
def create_product(data: ProductIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _assert_product_name_available(db, data.name, data.warehouse_party)
    if data.product_type not in ("stock", "order"):
        raise HTTPException(400, "商品类型必须为 stock 或 order")
    multi = bool(data.multi_code) if data.multi_code is not None else False
    codes = _norm_codes(data.codes)
    # 编码全局唯一（主编码 + 多端商品额外编码；冲突时 409 让前端弹「替换」）
    _take_codes(db, [data.code.strip()] + ([it["code"] for it in codes] if multi else []),
                None, data.code_takeover)
    stock_links = _validate_stock_links(db, data)
    schemes = _validate_stock_schemes(db, data)
    if schemes and not stock_links:
        # 兼容：报表/移动端/需求预演算仍读 stock_links → 同步成第一套方案
        stock_links = [dict(x) for x in schemes[0]["links"]]
    if data.pack_order_links is not None:
        if data.product_type != "stock" or data.category.strip() != "包材":
            raise HTTPException(400, "只有「包材」商品支持维护关联结算")
        pack_order_links = _validate_pack_order_links(db, data.pack_order_links)
    else:
        pack_order_links = None
    first = stock_links[0] if stock_links else None
    conversions = data.conversions or default_conversions(data.base_unit)
    p = Product(
        code=data.code.strip(),
        multi_code=multi,
        codes=codes,
        warehouse_party=(data.warehouse_party or "").strip(),
        name=data.name.strip(),
        category=data.category.strip(),
        sub_category_code=(data.sub_category_code or "").strip(),
        product_type=data.product_type,
        base_unit=data.base_unit,
        default_unit=(data.default_unit or data.base_unit),
        spec=data.spec.strip(),
        sale_price=data.sale_price,
        unit_cost=data.unit_cost,
        weight_kg=data.weight_kg,
        free_shipping=data.free_shipping,
        express_carrier=(data.express_carrier or "").strip(),
        conversions=conversions,
        pack_items=[item.model_dump() for item in data.pack_items],
        pack_fee=data.pack_fee,
        labor_cost=max(float(data.labor_cost or 0.0), 0.0) if data.product_type == "order" else 0.0,
        stock_product_id=first["product_id"] if first else None,
        multiplier=first["multiplier"] if first else 1.0,
        stock_links=stock_links,
        stock_schemes=schemes,
        is_active=data.is_active,
    )
    db.add(p)
    db.flush()
    _sync_pack_order_links(db, p.id, pack_order_links)
    db.commit()
    db.refresh(p)
    _invalidate_open_api_cache()
    return _to_dict(p, db)


def _base_unit_category(base_unit: str) -> str:
    """基础单位归属的类别：重量类记「克」、计数类记「个」（见前端 deriveUnitPayload）。"""
    return "weight" if (base_unit or "").strip().lower() in ("克", "g") else "count"


def _rescale_base_unit_change(db: Session, p: Product, new_base: str, ratio: float | None) -> float:
    """改「基础单位」时把已有历史数据按换算关系换过来，返回实际用到的系数（没改/无需换算=0）。

    **为什么必须换**：商品的基础单位就是库存与成本的记账单位——库存流水 `quantity_base`、
    入库行 `quantity_base`、库存、库存均价（元/基础单位）都按它记。
    前端把「默认单位」映射成基础单位：重量类→克、计数类→个。于是把默认单位从「个」改成「公斤」
    其实是把基础单位从「个」换成「克」：如果只改字段不改数据，同一个数字的含义就悄悄变了——
    4 个 变成 4 克、均价 5 元/个 变成 5 元/克，列表按默认单位换算后显示成 **5000 元/公斤**
    （用户反馈的症状：编辑页 16.5 元/公斤、列表 5000 元/公斤）。

    跨类别（计数↔重量）之间没有能自动推导的换算关系，所以要么由用户给出
    「1 旧基础单位 = N 新基础单位」，要么在**没有任何历史数据**时才允许直接改。

    只换数量、不动金额：批次的绝对成本（元）不变，单位成本（元/单位）自然跟着数量一起换，
    换完由 FIFO 重算库存与均价（成本总额守恒，不会凭空多个 0）。
    """
    old_base = (p.base_unit or "").strip()
    new_base = (new_base or "").strip()
    if not new_base or new_base == old_base:
        return 0.0
    if _base_unit_category(old_base) == _base_unit_category(new_base):
        return 0.0   # 同类单位（基础单位都按同一规则记），不涉及跨类换算
    moves = db.scalar(
        select(func.count()).select_from(StockMovement).where(StockMovement.product_id == p.id)
    ) or 0
    inbs = db.scalar(
        select(func.count()).select_from(Inbound).where(Inbound.product_id == p.id)
    ) or 0
    stock = float(p.stock or 0.0)
    if not moves and not inbs and abs(stock) < 1e-9:
        return 0.0   # 没有任何历史数据：改单位不会误解任何数字，直接改
    if not ratio or float(ratio) <= 0:
        raise HTTPException(400, (
            f"商品「{p.name}」已有 {moves} 条库存流水、{inbs} 条入库记录"
            f"（当前库存 {stock:g} {old_base}），从「{old_base}」改成「{new_base}」不是一个类别，"
            f"历史数量与成本会被按新单位重新解读（均价会被放大 {old_base}→{new_base} 的倍数）。\n"
            f"请填写换算关系：1 {old_base} = ? {new_base}；或先清理该商品的入库/出库单据后再改单位。"
        ))
    k = float(ratio)
    db.execute(
        update(StockMovement).where(StockMovement.product_id == p.id)
        .values(quantity_base=StockMovement.quantity_base * k)
        .execution_options(synchronize_session=False)
    )
    if inbs:
        db.execute(
            update(Inbound).where(Inbound.product_id == p.id)
            .values(quantity_base=Inbound.quantity_base * k)
            .execution_options(synchronize_session=False)
        )
    return k


def _recalc_dropship_cogs_from(db: Session, pid: int, effective_date: str, unit_cost: float) -> dict:
    """代发价（参考成本）改动后，按生效日期自动重算该商品的历史代发单。

    口径与出库建单完全一致：代发销售行 cogs = round(quantity_base × 参考成本, 2)；
    随后同步单据总成本（明细合计）与代发应付账单（amount / unit_cost）。
    只动 is_dropship=1 的销售行——关联库存大类的订单商品成本来自 FIFO，不受参考成本影响。
    """
    eff = (effective_date or "").strip()[:10]
    try:
        datetime.strptime(eff, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "代发价生效日期格式应为 YYYY-MM-DD")

    rows = list(db.execute(
        select(OutboundLine, Outbound.date)
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(
            OutboundLine.product_id == pid,
            OutboundLine.line_type == "sale",
            OutboundLine.is_dropship == True,  # noqa: E712 - SQL 条件=1
            Outbound.date >= eff,
        )
        .order_by(Outbound.date, OutboundLine.id)
    ).all())
    summary = {"effective_date": eff, "orders": 0, "lines": 0, "old_cogs": 0.0, "new_cogs": 0.0}
    if not rows:
        return summary

    affected: dict[int, list[OutboundLine]] = {}
    old_sum = new_sum = 0.0
    for line, _day in rows:
        new_c = round(float(line.quantity_base or 0.0) * float(unit_cost or 0.0), 2)
        old_sum += float(line.cogs or 0.0)
        new_sum += new_c
        line.cogs = new_c
        affected.setdefault(line.outbound_id, []).append(line)
    db.flush()

    # 单据总成本 = 明细合计；代发应付账单按 (出库单, 商品, 规格) 汇总刷新金额与单价
    for oid, lines in affected.items():
        ob = db.get(Outbound, oid)
        if ob is not None:
            total = db.execute(
                select(func.coalesce(func.sum(OutboundLine.cogs), 0.0)).where(OutboundLine.outbound_id == oid)
            ).scalar()
            ob.total_cogs = round(float(total or 0.0), 2)
        bills = list(db.execute(
            select(DropshipBill).where(DropshipBill.outbound_id == oid, DropshipBill.product_id == pid)
        ).scalars())
        by_spec: dict[str, list[OutboundLine]] = {}
        for ln in lines:
            by_spec.setdefault((ln.spec or "").strip(), []).append(ln)
        for b in bills:
            grp = by_spec.get((b.spec or "").strip())
            if not grp:
                continue
            amt = round(sum(float(x.cogs or 0.0) for x in grp), 2)
            qb = sum(float(x.quantity_base or 0.0) for x in grp)
            b.amount = amt
            b.unit_cost = round(amt / qb, 6) if qb else 0.0
    db.flush()

    summary.update({
        "orders": len(affected),
        "lines": len(rows),
        "old_cogs": round(old_sum, 2),
        "new_cogs": round(new_sum, 2),
    })
    return summary


@router.put("/products/{pid}")
def update_product(pid: int, data: ProductIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(Product, pid)
    if not p:
        raise HTTPException(404, "商品不存在")
    old_unit_cost = float(p.unit_cost or 0.0)
    # 生效日期先校验：格式不对直接 400，避免改了一半再报错
    eff_date = (data.unit_cost_effective_date or "").strip()[:10]
    if eff_date:
        try:
            datetime.strptime(eff_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "代发价生效日期格式应为 YYYY-MM-DD")
    # 未传（None）= 保留原值，兼容未升级客户端（手机 App 不带这个字段）
    wp = (data.warehouse_party if data.warehouse_party is not None
          else (getattr(p, "warehouse_party", "") or "")).strip()
    _assert_product_name_available(db, data.name, wp, exclude_id=pid)
    if data.product_type not in ("stock", "order"):
        raise HTTPException(400, "商品类型必须为 stock 或 order")
    if data.pack_order_links is not None:
        if data.product_type != "stock" or data.category.strip() != "包材":
            raise HTTPException(400, "只有「包材」商品支持维护关联结算")
        pack_order_links = _validate_pack_order_links(db, data.pack_order_links, exclude_id=pid)
    else:
        pack_order_links = None
    # 多端商品：未传（None）= 保留原值 / 原编码清单，兼容未升级客户端（手机 App）
    multi = bool(data.multi_code) if data.multi_code is not None else bool(getattr(p, "multi_code", False))
    codes = (_norm_codes(data.codes) if data.codes is not None
             else [dict(it) for it in (getattr(p, "codes", None) or []) if isinstance(it, dict)])
    # 编码全局唯一：只在「生效的编码集合有变化」时校验（历史重复不拦改名/改价，用户可点替换逐个理顺）
    new_eff = [data.code.strip()] + ([it["code"] for it in codes] if multi else [])
    if {c for c in new_eff if c} != set(_all_codes_of(p)):
        _take_codes(db, new_eff, pid, data.code_takeover)
    if data.stock_links is not None:
        stock_links = _validate_stock_links(db, data)
    elif (data.stock_product_id or None) == (p.stock_product_id or None) \
            and abs(float(data.multiplier or 1.0) - float(p.multiplier or 1.0)) < 1e-9:
        # 旧客户端（如未升级的移动端）不传 stock_links 且未改动单关联字段：
        # 保留已有的多关联清单，避免顺手改个名字就把多扣减关联冲掉。
        stock_links = [dict(x) for x in (p.stock_links or [])]
    else:
        stock_links = _validate_stock_links(db, data)
    # 多套扣减方案：未传（None）→ 保留原方案（兼容未升级客户端）；传 [] → 清空
    if data.stock_schemes is not None:
        schemes = _validate_stock_schemes(db, data)
    else:
        schemes = [dict(s) for s in (p.stock_schemes or []) if isinstance(s, dict)]
    if schemes and not stock_links:
        # 兼容：报表/移动端/需求预演算仍读 stock_links → 同步成第一套方案
        stock_links = [dict(x) for x in schemes[0]["links"]]
    first = stock_links[0] if stock_links else None
    # 换基础单位（计数↔重量）先校验并取换算关系：不合格就整体报错，什么都不写
    unit_k = _rescale_base_unit_change(db, p, data.base_unit, data.unit_change_ratio)
    p.code = data.code.strip()
    p.multi_code = multi
    p.codes = codes
    p.warehouse_party = wp
    p.name = data.name.strip()
    p.category = data.category.strip()
    if data.sub_category_code is not None:
        p.sub_category_code = data.sub_category_code.strip()
    p.product_type = data.product_type
    p.base_unit = data.base_unit
    p.default_unit = data.default_unit or data.base_unit
    p.spec = data.spec.strip()
    p.sale_price = data.sale_price
    p.unit_cost = data.unit_cost
    p.weight_kg = data.weight_kg
    p.free_shipping = data.free_shipping
    # None = 旧客户端没传这个字段 → 保留原值；"" = 清空（用默认快递）
    if data.express_carrier is not None:
        p.express_carrier = data.express_carrier.strip()
    p.conversions = data.conversions or default_conversions(data.base_unit)
    p.pack_items = [item.model_dump() for item in data.pack_items]
    p.pack_fee = data.pack_fee
    if data.labor_cost is not None:
        p.labor_cost = max(float(data.labor_cost or 0.0), 0.0) if data.product_type == "order" else 0.0
    p.stock_product_id = first["product_id"] if first else None
    p.multiplier = first["multiplier"] if first else 1.0
    p.stock_links = stock_links
    p.stock_schemes = schemes
    p.is_active = data.is_active
    db.flush()
    _sync_pack_order_links(db, p.id, pack_order_links)
    if unit_k:
        # 历史数量已按换算关系折算成新基础单位 → 库存/均价按新单位重算（FIFO，成本总额守恒）
        recompute_product(db, p.id)
    # 代发价（参考成本）变了且给了生效日期 → 自动重算该日期起的历史代发单（成本 + 代发应付）
    recalc = None
    if eff_date and p.product_type == "order":
        if abs(float(p.unit_cost or 0.0) - old_unit_cost) <= 1e-9:
            recalc = {"effective_date": eff_date, "orders": 0, "lines": 0,
                      "old_cogs": 0.0, "new_cogs": 0.0, "unchanged": True}
        else:
            recalc = _recalc_dropship_cogs_from(db, p.id, eff_date, float(p.unit_cost or 0.0))
    db.commit()
    db.refresh(p)
    _invalidate_open_api_cache()
    out = _to_dict(p, db, _last_in_map(db))
    if recalc is not None:
        out["cost_recalc"] = recalc
    return out


@router.delete("/products/{pid}")
def delete_product(pid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(Product, pid)
    if not p:
        raise HTTPException(404, "商品不存在")
    sources = _product_reference_sources(db, pid)
    if sources:
        # 逐条列出引用来源（前端弹窗展示）：只说「已被引用」用户根本不知道卡在哪
        raise HTTPException(400, "\n".join(
            [f"商品「{p.name}」仍被以下数据引用，无法删除："]
            + [f"- {s}" for s in sources]
            + ["（可先删除对应单据 / 盘点调整记录，或把该商品改为「停用」）"]
        ))
    db.delete(p)
    db.commit()
    return {"ok": True}


# ---------- 批量操作 ----------
class BatchIds(BaseModel):
    ids: list[int]


class BatchProductUpdate(BaseModel):
    ids: list[int]
    category: str | None = None
    default_unit: str | None = None
    is_active: bool | None = None
    sale_price: float | None = None
    unit_cost: float | None = None
    pack_fee: float | None = None
    labor_cost: float | None = None
    free_shipping: bool | None = None


class CopyToWarehouseIn(BaseModel):
    """把当前仓的商品资料复制到另一个分仓（不复制库存数量/均价/历史单据）。

    - include_dependencies=True：连同「关联结算清单 / 扣减库存 / 多套方案」里引用的商品一起复制；
      目标仓已有同名商品的直接复用，避免重复建。
    - disable_source=True：复制成功后把当前仓选中的商品停用（迁移场景，源仓不再显示）。
    """

    target_wh: str
    ids: list[int] = []
    include_dependencies: bool = True
    disable_source: bool = False


class TransferToWarehouseIn(BaseModel):
    """把当前仓的商品连同库存一起搬到另一个分仓（迁移场景）。

    - include_dependencies：同「复制到其他仓」，保证订单商品的关联结算 / 扣减库存不断链；
    - transfer_stock=True：把原仓现有库存按 FIFO 结存价值转到目标仓，原仓清零；
      负库存**不搬**（不把欠账转给别人），只在原仓盘盈归零；
    - disable_source=True：转移后把原仓这些商品停用（库存已搬走，避免继续出库）；
    - date：库存流水的业务日期，空 = 今天。
    """

    target_wh: str
    ids: list[int] = []
    include_dependencies: bool = True
    transfer_stock: bool = True
    disable_source: bool = True
    date: str = ""


def _names_brief(names: list[str], limit: int = 4) -> str:
    """名称列表缩略展示：最多 limit 个，超出用「…」。（引用来源里动辄几十个商品，列全了没法看）"""
    names = [str(n or "—") for n in names]
    return "、".join(names[:limit]) + ("…" if len(names) > limit else "")


def _product_reference_sources(db: Session, pid: int) -> list[str]:
    """列出「阻止删除该商品」的引用来源（人话版，供前端弹窗逐条展示）；无引用返回空列表。

    判定口径与旧版 _product_referenced 完全一致（哪些引用会拦住删除没变），只是把
    「被什么引用」说清楚——用户删完关联结算清单后，也能看懂到底是哪条数据还挂着。
    """
    out: list[str] = []

    n = db.scalar(select(func.count()).select_from(StockMovement).where(StockMovement.product_id == pid)) or 0
    if n:
        last = db.execute(
            select(StockMovement).where(StockMovement.product_id == pid)
            .order_by(StockMovement.date.desc(), StockMovement.id.desc()).limit(1)
        ).scalars().first()
        n_manual = db.scalar(
            select(func.count()).select_from(StockMovement)
            .where(StockMovement.product_id == pid, StockMovement.ref_type == "manual")
        ) or 0
        detail = f"（最近一条：{last.date} {last.move_type}"
        if (last.remark or "").strip():
            detail += f"·{last.remark.strip()[:30]}"
        detail += "）"
        if n_manual:
            detail += f"；其中盘点调整 {n_manual} 条，可到「库存 → 盘点调整」删除对应记录"
        out.append(f"库存流水 {n} 条{detail}")

    n = db.scalar(select(func.count()).select_from(OutboundLine).where(OutboundLine.product_id == pid)) or 0
    if n:
        codes = [c for (c,) in db.execute(
            select(Outbound.code).join(OutboundLine, OutboundLine.outbound_id == Outbound.id)
            .where(OutboundLine.product_id == pid).order_by(Outbound.date.desc(), Outbound.id.desc()).limit(3)
        )]
        out.append(f"出库 / 销售明细 {n} 行（最近单据：{_names_brief(codes)}）")

    n = db.scalar(select(func.count()).select_from(Inbound).where(Inbound.product_id == pid)) or 0
    if n:
        codes = [c for (c,) in db.execute(
            select(Inbound.code).where(Inbound.product_id == pid)
            .order_by(Inbound.date.desc(), Inbound.id.desc()).limit(3)
        )]
        out.append(f"入库单 {n} 张（最近：{_names_brief(codes)}）")

    n = db.scalar(select(func.count()).select_from(FinanceRecord).where(FinanceRecord.product_id == pid)) or 0
    if n:
        out.append(f"财务流水 {n} 条")

    n = db.scalar(select(func.count()).select_from(CodeMapping).where(CodeMapping.product_id == pid)) or 0
    if n:
        out.append(f"商品编码关联（平台编码映射）{n} 条")

    # 入仓品：关联库存商品 / 关联结算（随货包材）清单
    wp_linked, wp_packs = [], []
    for wp in db.execute(select(WarehouseProduct)).scalars():
        if wp.stock_product_id == pid:
            wp_linked.append(wp.name)
        if any((it or {}).get("product_id") == pid for it in (wp.pack_items or [])):
            wp_packs.append(wp.name)
    if wp_linked:
        out.append(f"被入仓品当作「关联库存商品」：{_names_brief(wp_linked)}")
    if wp_packs:
        out.append(f"挂在入仓品的「关联结算（随货包材）」清单里：{_names_brief(wp_packs)}")

    # 其他商品：扣减库存商品 / 关联结算清单
    p_sub, p_links, p_packs = [], [], []
    for o in db.execute(select(Product).where(Product.id != pid)).scalars():
        if o.stock_product_id == pid:
            p_sub.append(o.name)
        if any((it or {}).get("product_id") == pid for it in (o.stock_links or [])):
            p_links.append(o.name)
        if any((it or {}).get("product_id") == pid for it in (o.pack_items or [])):
            p_packs.append(o.name)
    if p_sub:
        out.append(f"被订单商品当作「扣减库存商品」：{_names_brief(p_sub)}")
    if p_links:
        out.append(f"在订单商品的「扣减库存商品」清单里：{_names_brief(p_links)}")
    if p_packs:
        out.append(f"在商品的「出库关联结算清单」里：{_names_brief(p_packs)}")
    return out


@router.post("/products/batch-delete")
def batch_delete_products(data: BatchIds, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    deleted, blocked = 0, []
    for pid in data.ids:
        p = db.get(Product, pid)
        if not p:
            continue
        sources = _product_reference_sources(db, pid)
        if sources:
            blocked.append({"id": p.id, "name": p.name, "sources": sources})
            continue
        db.delete(p)
        deleted += 1
    db.commit()
    return {
        "ok": True,
        "deleted": deleted,
        "blocked": [b["name"] for b in blocked],   # 兼容旧前端：只回名称
        "blocked_items": blocked,                  # 带引用来源，前端弹窗逐条展示
    }


@router.post("/products/batch-update")
def batch_update_products(data: BatchProductUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    updated = 0
    for pid in data.ids:
        p = db.get(Product, pid)
        if not p:
            continue
        if data.category is not None:
            p.category = data.category.strip()
        if data.default_unit is not None and data.default_unit in (p.conversions or {}):
            p.default_unit = data.default_unit
        if data.is_active is not None:
            p.is_active = data.is_active
        if data.sale_price is not None:
            p.sale_price = data.sale_price
        if data.unit_cost is not None:
            p.unit_cost = data.unit_cost
        if data.pack_fee is not None:
            p.pack_fee = data.pack_fee
        if data.labor_cost is not None and p.product_type == "order":
            p.labor_cost = max(float(data.labor_cost or 0.0), 0.0)
        if data.free_shipping is not None:
            p.free_shipping = data.free_shipping
        updated += 1
    db.commit()
    return {"ok": True, "updated": updated}


def _product_ref_ids(p: Product) -> set[int]:
    """商品引用的其他商品 id（关联结算清单 / 扣减库存 / 多套方案）。"""
    refs: set[int] = set()
    for it in (p.pack_items or []):
        pid = (it or {}).get("product_id")
        if pid:
            refs.add(int(pid))
    links = list(p.stock_links or [])
    if not links and p.stock_product_id:
        links = [{"product_id": p.stock_product_id}]
    for it in links:
        pid = (it or {}).get("product_id")
        if pid:
            refs.add(int(pid))
    for s in (getattr(p, "stock_schemes", None) or []):
        if isinstance(s, dict):
            for it in (s.get("links") or []):
                pid = (it or {}).get("product_id")
                if pid:
                    refs.add(int(pid))
    return refs


def _deduct_stock_ids(p: Product) -> set[int]:
    """订单商品真正扣减的库存商品 id（扣减清单 + 多套方案）。

    与 `_product_ref_ids` 的区别：这里**不含**关联结算清单（pack_items）里的包材 / 人工——
    那些是各仓共用的耗材，转移库存时不该被一起搬空。
    """
    refs: set[int] = set()
    links = list(p.stock_links or [])
    if not links and p.stock_product_id:
        links = [{"product_id": p.stock_product_id}]
    for it in links:
        pid = (it or {}).get("product_id")
        if pid:
            refs.add(int(pid))
    for s in (getattr(p, "stock_schemes", None) or []):
        if isinstance(s, dict):
            for it in (s.get("links") or []):
                pid = (it or {}).get("product_id")
                if pid:
                    refs.add(int(pid))
    return refs


def _stock_transfer_products(db: Session, ids: list[int]) -> list[Product]:
    """跟着商品一起搬库存的清单。

    - 选中的库存商品（product_type=stock）→ 它自己；
    - 选中的订单商品 → 它扣减的库存大类（订单商品自己不存库存，账记在大类上）；
    - 关联结算清单里的包材 / 人工只复制资料、库存留在原仓（共用耗材不该被搬空）。
    """
    out: list[Product] = []
    seen: set[int] = set()
    for pid in ids:
        p = db.get(Product, int(pid))
        if not p:
            continue
        cand = [p.id] if p.product_type == "stock" else sorted(_deduct_stock_ids(p))
        for cid in cand:
            if cid in seen:
                continue
            sp = db.get(Product, cid)
            if not sp or sp.product_type != "stock":
                continue
            seen.add(cid)
            out.append(sp)
    return out


def _display_qty(p: Product, qty_base: float) -> tuple[float, str]:
    """基础单位数量 → 商品默认单位数量（与商品页 / 库存页的展示口径一致）。"""
    du = p.default_unit or p.base_unit or ""
    f = float((p.conversions or {}).get(du) or 0) or 1.0
    return (qty_base / f, du or p.base_unit or "")


def _collect_copy_order(db: Session, ids: list[int]) -> list[Product]:
    """按依赖先后排序（被引用的商品排在前），保证复制时关联 id 已映射到目标仓。"""
    seen: set[int] = set()
    out: list[Product] = []

    def visit(pid: int) -> None:
        if pid in seen:
            return
        p = db.get(Product, pid)
        if not p:
            return
        seen.add(pid)
        for ref in _product_ref_ids(p):
            visit(ref)
        out.append(p)

    for pid in ids:
        visit(int(pid))
    return out


def _remap_ref_items(items: list | None, mapping: dict[int, int]) -> list[dict]:
    """把 [{product_id, ...}] 里的商品 id 换成目标仓的 id；目标仓没有的项直接丢弃。"""
    out: list[dict] = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        pid = it.get("product_id")
        tpid = mapping.get(int(pid)) if pid else None
        if not tpid:
            continue
        d = dict(it)
        d["product_id"] = tpid
        out.append(d)
    return out


def _remap_schemes(schemes: list | None, mapping: dict[int, int]) -> list[dict]:
    out: list[dict] = []
    for s in (schemes or []):
        if not isinstance(s, dict):
            continue
        links = _remap_ref_items(s.get("links") or [], mapping)
        if links:
            out.append({"name": s.get("name") or "", "links": links})
    return out


def _target_code_owners(target: Session) -> dict[str, Product]:
    """目标仓各编码的占用者（编码全局唯一，复制前先算一遍）。"""
    owners: dict[str, Product] = {}
    for p in target.execute(select(Product)).scalars():
        for c in _all_codes_of(p):
            owners.setdefault(c, p)
    return owners


@router.post("/products/copy-to-warehouse")
def copy_products_to_warehouse(
    data: CopyToWarehouseIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """把当前仓选中的商品复制到目标分仓。

    目标仓已有同名商品 → 直接复用（不覆盖）；没有 → 新建。
    勾选「同时复制关联商品」时，把关联结算清单/扣减库存里引用的商品也按名称复用或新建，
    这样复制过去的订单商品关联不会断。库存数量、均价、出入库历史不复制（各仓自己的账）。
    """
    src_key = get_current_key()
    target_key = (data.target_wh or "").strip()
    if not target_key:
        raise HTTPException(400, "请选择目标分仓")
    if not key_exists(target_key):
        raise HTTPException(404, "目标分仓不存在")
    if target_key == src_key:
        raise HTTPException(400, "目标分仓不能与当前分仓相同")
    if not data.ids:
        raise HTTPException(400, "请选择要复制的商品")

    src_products = _collect_copy_order(db, data.ids)
    if not src_products:
        raise HTTPException(400, "选中的商品不存在")

    target = get_sessionmaker(target_key)()
    created: list[dict] = []
    mapped: list[dict] = []
    skipped: list[dict] = []
    warnings: list[str] = []
    mapping: dict[int, int] = {}
    selected = {int(x) for x in data.ids}
    owners = _target_code_owners(target)
    try:
        for src in src_products:
            is_main = src.id in selected
            if not is_main and not data.include_dependencies:
                # 未勾选「同时复制关联商品」：目标仓有同名就复用，没有就跳过（引用会被丢弃）
                existing = target.scalar(select(Product).where(Product.name == src.name))
                if existing:
                    mapping[src.id] = existing.id
                else:
                    skipped.append({
                        "source_id": src.id, "name": src.name,
                        "reason": "目标仓缺少该关联商品（未勾选「同时复制关联商品」）",
                    })
                continue
            existing = target.scalar(select(Product).where(Product.name == src.name))
            if existing:
                mapping[src.id] = existing.id
                # 复用目标仓已有商品时不会覆盖它自己的资料（各仓各自的账）；但如果它一直没有
                # 成本基准，而源仓有，就必须提醒——否则出库照样按 0 成本记，问题被悄悄藏起来。
                if (
                    existing.product_type == "stock"
                    and float(existing.unit_cost or 0) <= 0
                    and float(existing.avg_cost or 0) <= 0
                    and (float(src.unit_cost or 0) > 0 or float(src.avg_cost or 0) > 0)
                ):
                    warnings.append(
                        f"目标仓已有同名商品「{existing.name}」且参考成本为 0（未覆盖），"
                        f"源仓成本为 {float(src.unit_cost or 0) or float(src.avg_cost or 0):g}，"
                        f"如目标仓也在用它出库，请到商品编辑页补填参考成本"
                    )
                mapped.append({
                    "source_id": src.id, "target_id": existing.id,
                    "name": src.name, "product_type": src.product_type, "is_main": is_main,
                })
                continue

            # 编码全局唯一：目标仓已被别的商品占用时清空/跳过，避免复制失败
            code = (src.code or "").strip()
            if code and code in owners:
                warnings.append(
                    f"「{src.name}」编码「{code}」已被目标仓商品「{owners[code].name}」占用，已清空该编码"
                )
                code = ""
            multi = bool(getattr(src, "multi_code", False))
            codes: list[dict] = []
            if multi:
                for it in (src.codes or []):
                    entry = _norm_code_entry(it, strict=False)
                    if not entry:
                        continue
                    c = entry["code"]
                    if c in owners:
                        warnings.append(
                            f"「{src.name}」多端编码「{c}」已被目标仓商品「{owners[c].name}」占用，已跳过"
                        )
                        continue
                    codes.append(entry)

            src_packs = [it for it in (src.pack_items or []) if isinstance(it, dict)]
            pack_items = _remap_ref_items(src_packs, mapping)
            if len(pack_items) < len(src_packs):
                warnings.append(
                    f"「{src.name}」有 {len(src_packs) - len(pack_items)} 项关联结算商品在目标仓没有对应商品，已丢弃"
                )
            src_links = list(src.stock_links or [])
            if not src_links and src.stock_product_id:
                src_links = [{"product_id": src.stock_product_id, "multiplier": src.multiplier}]
            stock_links = _remap_ref_items(src_links, mapping)
            if len(stock_links) < len(src_links):
                warnings.append(
                    f"「{src.name}」有 {len(src_links) - len(stock_links)} 项扣减库存商品在目标仓没有对应商品，已丢弃"
                )
            first = stock_links[0] if stock_links else None
            # 参考成本：手填的优先；没手填（0）就用源仓「库存均价」兜底。
            # 均价是历史入库批次算出来的真实成本，而复制不带库存数量/均价/流水（各仓自己的账），
            # 缺了这一手，目标仓该商品就没有任何成本基准 → 出库/关联结算的成本全按 0 记、
            # 毛利虚高（2026-11 天麻、百合整批复制过来就是这样翻的车）。
            unit_cost = float(src.unit_cost or 0) or float(src.avg_cost or 0)
            if unit_cost <= 0 and src.product_type == "stock":
                warnings.append(
                    f"「{src.name}」源仓既没有参考成本也没有库存均价，复制后成本为 0，"
                    f"请到商品编辑页补填参考成本"
                )
            np = Product(
                code=code,
                multi_code=multi,
                codes=codes,
                name=src.name,
                category=src.category or "",
                product_type=src.product_type,
                base_unit=src.base_unit,
                default_unit=src.default_unit or src.base_unit,
                spec=src.spec or "",
                sale_price=src.sale_price or 0.0,
                unit_cost=unit_cost,
                weight_kg=src.weight_kg or 0.0,
                free_shipping=bool(src.free_shipping),
                express_carrier=src.express_carrier or "",
                conversions=dict(src.conversions or default_conversions(src.base_unit)),
                pack_items=pack_items,
                pack_fee=src.pack_fee or 0.0,
                labor_cost=float(getattr(src, "labor_cost", 0.0) or 0.0),
                stock_product_id=first["product_id"] if first else None,
                multiplier=float(first["multiplier"]) if first else 1.0,
                stock_links=stock_links,
                stock_schemes=_remap_schemes(getattr(src, "stock_schemes", None), mapping),
                is_active=bool(src.is_active),
                stock=0.0, avg_cost=0.0, stock_value=0.0, workload=0.0,
            )
            target.add(np)
            target.flush()
            mapping[src.id] = np.id
            for c in _all_codes_of(np):
                owners.setdefault(c, np)
            created.append({
                "source_id": src.id, "target_id": np.id,
                "name": np.name, "product_type": np.product_type, "is_main": is_main,
            })
        target.commit()
    except HTTPException:
        target.rollback()
        raise
    except Exception as e:  # noqa: BLE001 - 复制失败要把目标仓回滚干净，再报给前端
        target.rollback()
        raise HTTPException(500, f"复制失败：{e}")
    finally:
        target.close()

    disabled: list[str] = []
    if data.disable_source:
        for pid in data.ids:
            p = db.get(Product, int(pid))
            if p and p.is_active:
                p.is_active = False
                disabled.append(p.name)
        if disabled:
            db.commit()

    return {
        "ok": True,
        "source": {"key": src_key, "name": current_warehouse_name(src_key)},
        "target": {"key": target_key, "name": current_warehouse_name(target_key)},
        "created": created,
        "mapped": mapped,
        "skipped": skipped,
        "warnings": warnings,
        "disabled": disabled,
    }


def _undo_target_stock(target_key: str, move_ids: list[int], product_ids: list[int]) -> None:
    """原仓清零失败时，把目标仓刚写进去的转入流水删掉并重算，避免「两仓都有库存」。"""
    if not move_ids:
        return
    tdb = get_sessionmaker(target_key)()
    try:
        for i in range(0, len(move_ids), 400):   # SQLite 单条 SQL 变量数有上限，分批删
            tdb.execute(delete(StockMovement).where(
                StockMovement.id.in_(move_ids[i:i + 400])))
        for pid in product_ids:
            recompute_product(tdb, pid)
        tdb.commit()
    except Exception:  # noqa: BLE001 - 兜底回滚，失败也不该盖住原始异常
        tdb.rollback()
    finally:
        tdb.close()


@router.post("/products/transfer-to-warehouse")
def transfer_products_to_warehouse(
    data: TransferToWarehouseIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """把当前仓选中的商品连同库存一起转移到目标分仓。

    与「复制到其他仓」的区别只有库存那一段：
      1. 原仓按 FIFO 结存价值写一条负向流水（库存清零），目标仓按同价值写一条正向流水，
         成本基准（均价）保持不变——两仓合计的数量与价值都不变，不是白送也不是凭空多出来；
      2. 负库存不转移（不把欠账搬给别人），只在原仓盘盈归零，与「盘点调整」同一口径；
      3. 转移完把原仓这些商品停用（库存已搬空，继续挂着容易被再出库一次）。
    """
    src_key = get_current_key()
    target_key = (data.target_wh or "").strip()
    if not target_key:
        raise HTTPException(400, "请选择目标分仓")
    if not key_exists(target_key):
        raise HTTPException(404, "目标分仓不存在")
    if target_key == src_key:
        raise HTTPException(400, "目标分仓不能与当前分仓相同")
    if not data.ids:
        raise HTTPException(400, "请选择要转移的商品")
    day = (data.date or "").strip() or datetime.now().strftime("%Y-%m-%d")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "日期格式不正确，应为 YYYY-MM-DD")

    src_name = current_warehouse_name(src_key)
    target_name = current_warehouse_name(target_key)

    # 1) 先用既有的「复制到其他仓」把商品资料建到目标仓（不停用，停用放到最后统一做）
    copy_res = copy_products_to_warehouse(
        CopyToWarehouseIn(
            target_wh=target_key,
            ids=data.ids,
            include_dependencies=data.include_dependencies,
            disable_source=False,
        ),
        db=db,
        user=user,
    )
    mapping: dict[int, int] = {}
    for it in list(copy_res["created"]) + list(copy_res["mapped"]):
        mapping[int(it["source_id"])] = int(it["target_id"])
    warnings: list[str] = list(copy_res["warnings"])

    # 2) 目标仓入账（先写目标仓：它失败时原仓一行没动，最坏情况只是目标仓多了几个空商品）
    scope = _stock_transfer_products(db, data.ids) if data.transfer_stock else []
    moved: list[dict] = []
    zeroed: list[dict] = []
    stock_changed: set[int] = set()
    target = get_sessionmaker(target_key)()
    target_moves: list[StockMovement] = []
    target_move_ids: list[int] = []
    target_pids: set[int] = set()
    created_ids = [int(it["target_id"]) for it in copy_res["created"]]
    try:
        # 复制沿用源仓的启用状态；但「转移」意味着这门生意挪到目标仓继续做，
        # 源仓早就停用的商品在目标仓不能也跟着停用（建出来看不见，等于白转）。
        for tpid in created_ids:
            tp = target.get(Product, tpid)
            if tp and not tp.is_active:
                tp.is_active = True
        for p in scope:
            qty = round(float(p.stock or 0.0), 6)
            disp, du = _display_qty(p, qty)
            if qty > 1e-6:
                tpid = mapping.get(p.id)
                if not tpid:
                    warnings.append(
                        f"「{p.name}」在目标仓没有对应商品（未勾选「同时复制关联商品」），库存没有转过去"
                    )
                    continue
                value = round(float(p.stock_value or 0.0), 4)
                mv = StockMovement(
                    product_id=tpid, move_type="adjust", quantity_base=qty, amount=value,
                    ref_type="transfer", date=day, operator=user.name,
                    remark=f"从「{src_name}」转入：{p.name} {disp:g}{du}",
                )
                target.add(mv)
                target_moves.append(mv)
                target_pids.add(tpid)
                stock_changed.add(p.id)
                moved.append({
                    "source_id": p.id, "target_id": tpid, "name": p.name,
                    "quantity": round(disp, 4), "unit": du,
                    "quantity_base": qty, "base_unit": p.base_unit or "",
                    "value": value,
                    "avg_cost": round(value / disp, 4) if disp else 0.0,
                })
                if value <= 0:
                    warnings.append(
                        f"「{p.name}」原仓库存价值为 0（没有成本基准），转入后目标仓成本也是 0，请补填参考成本"
                    )
            elif qty < -1e-6:
                # 负库存不搬：只登记，稍后在原仓盘盈归零
                zeroed.append({
                    "source_id": p.id, "name": p.name,
                    "quantity": round(disp, 4), "unit": du,
                    "quantity_base": qty, "base_unit": p.base_unit or "",
                })
                stock_changed.add(p.id)
        target.flush()
        target_move_ids = [int(m.id) for m in target_moves]
        for pid in target_pids:
            recompute_product(target, pid)
        target.commit()
    except Exception as e:  # noqa: BLE001 - 目标仓失败：原仓未动，直接报错
        target.rollback()
        raise HTTPException(500, f"目标仓入账失败（原仓未动）：{e}")
    finally:
        target.close()

    # 3) 原仓清零：正库存出库转移，负库存盘盈归零
    src_moves: list[tuple[int, StockMovement]] = []
    try:
        for pid in sorted(stock_changed):
            p = db.get(Product, pid)
            if not p:
                continue
            qty = round(float(p.stock or 0.0), 6)
            disp, du = _display_qty(p, qty)
            if qty > 1e-6:
                mv = StockMovement(
                    product_id=p.id, move_type="adjust", quantity_base=-qty,
                    amount=-round(float(p.stock_value or 0.0), 4),
                    ref_type="transfer", date=day, operator=user.name,
                    remark=f"转移库存到「{target_name}」：{disp:g}{du}",
                )
            elif qty < -1e-6:
                # 盘盈金额按现有成本入账（均价 → 参考成本兜底），FIFO 用它回补历史超卖
                cost = float(p.avg_cost or 0.0) or float(p.unit_cost or 0.0) or 0.0
                mv = StockMovement(
                    product_id=p.id, move_type="adjust", quantity_base=-qty,
                    amount=round(-qty * cost, 4),
                    ref_type="transfer", date=day, operator=user.name,
                    remark=f"负库存不转移，盘盈归零（原 {disp:g}{du}）",
                )
            else:
                continue
            db.add(mv)
            src_moves.append((p.id, mv))
        db.flush()
        group_id = int(src_moves[0][1].id) if src_moves else 0
        for _, mv in src_moves:
            mv.ref_id = group_id   # 同一次转移归一组，便于流水里回看
        for pid, _ in src_moves:
            recompute_product(db, pid)
        db.commit()
    except Exception as e:  # noqa: BLE001 - 原仓失败：撤回目标仓转入，保持两仓一致
        db.rollback()
        _undo_target_stock(target_key, target_move_ids, sorted(target_pids))
        raise HTTPException(500, f"原仓清零失败，目标仓转入已撤回：{e}")

    # 4) 停用（默认勾选）：选中的商品 + 库存已搬走的库存大类
    disabled: list[str] = []
    stock_disabled: list[str] = []
    if data.disable_source:
        done: set[int] = set()
        for pid in data.ids:
            p = db.get(Product, int(pid))
            if p and p.is_active:
                p.is_active = False
                disabled.append(p.name)
                done.add(p.id)
        for pid in sorted(stock_changed):
            if pid in done:
                continue
            p = db.get(Product, pid)
            if p and p.is_active:
                p.is_active = False
                stock_disabled.append(p.name)
        if disabled or stock_disabled:
            db.commit()

    return {
        "ok": True,
        "date": day,
        "source": {"key": src_key, "name": src_name},
        "target": {"key": target_key, "name": target_name},
        "created": copy_res["created"],
        "mapped": copy_res["mapped"],
        "skipped": copy_res["skipped"],
        "warnings": warnings,
        "stock_moved": moved,
        "stock_zeroed": zeroed,
        "disabled": disabled,
        "stock_disabled": stock_disabled,
    }

