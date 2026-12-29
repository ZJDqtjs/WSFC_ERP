"""核心业务逻辑：单位换算、先进先出(FIFO)成本、库存/成本重算、入库/出库创建。"""
import json
import math
import os
import re
from collections import deque
from types import SimpleNamespace

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .brush import is_brush_warehouse
from .models import (
    DropshipBill,
    FinanceRecord,
    Inbound,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    StockMovement,
    Unit,
)

# 标准重量单位（克 为基础）
STANDARD_WEIGHT_UNITS = [
    ("克", 1.0),
    ("斤", 500.0),
    ("公斤", 1000.0),
    ("千克", 1000.0),
]
STANDARD_COUNT_UNITS = ["个", "包", "袋", "盒", "箱", "件", "份"]

DEFAULT_CONVERSIONS_BASE_WEIGHT = {"克": 1, "斤": 500, "公斤": 1000, "千克": 1000}
DEFAULT_CONVERSIONS_BASE_COUNT = {"个": 1}

# 搜索框多关键词：「；」分开的是平行条件（任一命中即可，每个词都从整张表里找）；
# 同一段里用「：」「:」、空格、逗号、顿号、竖线分开的是递进条件（全部命中）。与前端 splitSearchKeywords 一致
_SEARCH_OR_SPLIT = re.compile(r"[；;]+")
_SEARCH_AND_SPLIT = re.compile(r"[：:，,、\s|｜]+")

# 商品「仓储方」（聚水潭出库单的列）：一个商品可绑定多个，用 、,; 分隔；空 = 不限。
_WAREHOUSE_SPLIT_RE = re.compile(r"[,，、;；]")


def warehouse_tokens(v: str | None) -> set[str]:
    """仓储方字段 → 去空白后的集合。"""
    return {t.strip() for t in _WAREHOUSE_SPLIT_RE.split(str(v or "")) if t.strip()}


def warehouse_party_key(v: str | None) -> str:
    """仓储方规范化（去重排序），用于判断两条商品的匹配范围是否相同。"""
    return ",".join(sorted(warehouse_tokens(v)))


def split_search_keywords(raw: str) -> list[list[str]]:
    """把搜索词拆成分组：外层列表是「或」，内层列表是「且」；空输入返回 []。"""
    groups: list[list[str]] = []
    for part in _SEARCH_OR_SPLIT.split(str(raw or "").strip().lower()):
        kws = [k for k in _SEARCH_AND_SPLIT.split(part) if k]
        if kws:
            groups.append(kws)
    return groups


def search_hit(text: str, groups: list[list[str]], categories=None) -> bool:
    """组内每个关键词都要命中（且），组间任一命中即可（或）；空条件视为全部命中。

    以 # 或 ＃ 开头的词按商品分类/类型（categories）匹配，如 #蔬菜、#干货；#商品。
    """
    if not groups:
        return True
    t = str(text or "").lower()
    cat_list: list[str] | None = None

    def _cats() -> list[str]:
        nonlocal cat_list
        if cat_list is not None:
            return cat_list
        raw = categories if isinstance(categories, (list, tuple, set)) else ([categories] if categories else [])
        out: list[str] = []
        for c in raw:
            for part in re.split(r"[；;，,、/\s]+", str(c or "").strip().lower()):
                if part:
                    out.append(part)
        cat_list = out
        return cat_list

    def _match_one(k: str) -> bool:
        if k.startswith("#") or k.startswith("＃"):
            target = k[1:].strip()
            if not target:
                return True
            return any(target in c for c in _cats())
        return k in t

    return any(all(_match_one(k) for k in g) for g in groups)


def product_category_map(db: Session) -> dict[int, str]:
    """返回 {product_id: category}；订单商品自身分类为空时回退到关联库存商品的分类。"""
    rows = db.execute(select(Product.id, Product.category, Product.stock_product_id)).all()
    raw = {pid: (cat or "").strip() for pid, cat, _ in rows}
    out: dict[int, str] = {}
    for pid, cat, sid in rows:
        c = (cat or "").strip()
        if not c and sid:
            c = raw.get(sid, "")
        out[pid] = c
    return out


def seed_units(db: Session) -> None:
    if db.scalar(select(Unit).limit(1)):
        return
    for name, gram in STANDARD_WEIGHT_UNITS:
        db.add(Unit(name=name, category="weight", gram_per_unit=gram, is_standard=True))
    for name in STANDARD_COUNT_UNITS:
        db.add(Unit(name=name, category="count", gram_per_unit=None, is_standard=True))
    db.commit()


def unit_to_base(product: Product, unit: str, quantity: float) -> float:
    """把某商品在指定单位的数量折算成基础单位数量。"""
    conv = product.conversions or {}
    factor = conv.get(unit)
    if factor is None or factor <= 0:
        raise ValueError(f"商品「{product.name}」未配置单位「{unit}」的换算系数")
    return quantity * float(factor)


def _latest_inbound_dates(db: Session, product_ids) -> dict[int, str]:
    """各库存商品「最近一次采购入库」的日期（YYYY-MM-DD，取 Inbound.date 的最大值）。

    用于多方案扣减时挑方案：哪套方案里的库存商品最近进了货，就优先扣那套。
    没有入库记录的商品不在返回里。口径只看「采购入库单日期」，不含入仓台账与盘点调整。
    """
    ids = {int(p) for p in (product_ids or []) if p}
    if not ids:
        return {}
    rows = db.execute(
        select(Inbound.product_id, func.max(Inbound.date))
        .where(Inbound.product_id.in_(ids), Inbound.quantity_base > 0)   # 零数量开支单不算进货
        .group_by(Inbound.product_id)
    ).all()
    return {int(pid): (dt or "") for pid, dt in rows if pid}


def _scheme_list(order_product: Product) -> list[dict]:
    """商品的扣减方案清单（只保留有扣减项的方案）。空 = 没配多方案（走 stock_links 老口径）。"""
    out = []
    for s in (getattr(order_product, "stock_schemes", None) or []):
        links = [it for it in ((s or {}).get("links") or []) if (it or {}).get("product_id")]
        if links:
            out.append({"name": ((s or {}).get("name") or "").strip(), "links": links})
    return out


def deduction_scheme(db: Session, order_product: Product) -> tuple[list[dict], str]:
    """选出本次出库要用的扣减方案 → (扣减项清单, 方案名)。

    规则（与用户确认一致）：
    - 没配多方案（stock_schemes 为空）→ 用商品自身的 stock_links（老数据口径不变），方案名为空；
    - 配了多方案 → 每套方案取「方案内库存商品最近一次采购入库日期」的最大值，谁最新用谁；
      都没有入库记录、或日期并列 → 用第一套（顺序最可预期）。
    """
    schemes = _scheme_list(order_product)
    if not schemes:
        return list(order_product.stock_links or []), ""
    pids = [(it or {}).get("product_id") for s in schemes for it in s["links"]]
    last_in = _latest_inbound_dates(db, pids)
    best_i, best_date = 0, ""
    for i, s in enumerate(schemes):
        d = max((last_in.get(int((it or {}).get("product_id") or 0)) or "" for it in s["links"]), default="")
        if d > best_date:            # 严格大于：日期并列时保留前面那套（第一套优先）
            best_i, best_date = i, d
    chosen = schemes[best_i]
    return list(chosen["links"]), (chosen["name"] or f"方案{best_i + 1}")


def _deduction_plan(db: Session, order_product: Product, qty_base_in_order: float,
                    stock_product_id: int | None = None,
                    multiplier: float = 1.0) -> tuple[list[tuple[Product, float]], str]:
    """计算一次出库需扣减的库存商品清单 → ([(库存商品, 扣减数量(基础单位)), ...], 采用的方案名)。

    - 一单多货规则显式指定了库存商品（大类）与倍数 → 按它扣单项（方案名为空，规则优先于商品方案）；
    - 否则按商品自身的扣减方案：多方案时自动选（见 deduction_scheme），没配多方案就是 stock_links；
      仅配置了旧的单关联字段（stock_product_id + multiplier）时按单关联扣减；
    - **订单商品无任何关联**：视为**代发**，返回空列表，不扣任何库存，只记代发数量与成本；
    - **库存商品（大类）直接出现在销售行上（无关联结算清单）：不再兜底扣自身库存**，
      返回空。大类的扣减必须由「关联结算」（订单商品/小类）显式建立；
      调用方（见 build_order）应在此情形报错，要求用户先补关联，而不是默默改账。
    """
    items: list[tuple[Product, float]] = []

    def _add(sp: Product, mult: float) -> None:
        du = sp.default_unit or sp.base_unit
        factor = (sp.conversions or {}).get(du, 1.0)
        qty = qty_base_in_order * float(mult or 1.0) * float(factor)
        if qty > 0:
            items.append((sp, qty))

    if stock_product_id:
        sp = db.get(Product, stock_product_id)
        if sp and sp.product_type == "stock":
            _add(sp, multiplier or 1.0)
            return items, ""

    links, scheme_name = deduction_scheme(db, order_product)
    for it in links:
        pid = (it or {}).get("product_id")
        sp = db.get(Product, pid) if pid else None
        if sp:
            _add(sp, float((it or {}).get("multiplier") or 1.0))
    if not items and order_product.stock_product_id:
        sp = db.get(Product, order_product.stock_product_id)
        if sp:
            _add(sp, order_product.multiplier or 1.0)
    # 库存商品（大类）无关联时**不再兜底扣自身库存**（详见 build_order 的报错处）
    return items, (scheme_name if items else "")


def stock_deductions(db: Session, order_product: Product, qty_base_in_order: float) -> list[tuple[Product, float]]:
    """计算出库时实际需扣减的库存商品清单 [(库存商品, 扣减数量(基础单位)), ...]（口径见 _deduction_plan）。"""
    return _deduction_plan(db, order_product, qty_base_in_order)[0]


def stock_deduction(db: Session, order_product: Product, qty_base_in_order: float) -> tuple[Product, float, bool]:
    """（兼容旧接口）取第一项扣减目标；订单商品无任何关联时视为代发（扣减数 0）。"""
    items = stock_deductions(db, order_product, qty_base_in_order)
    if not items:
        return order_product, 0.0, True   # 代发：不扣库存
    sp, qty = items[0]
    return sp, qty, False


def _deductions_with_override(db: Session, order_product: Product, qty_base_in_order: float,
                              stock_product_id: int | None, multiplier: float = 1.0) -> list[tuple[Product, float]]:
    """（兼容旧接口）只要扣减清单，不要方案名；规则与口径见 _deduction_plan。"""
    return _deduction_plan(db, order_product, qty_base_in_order, stock_product_id, multiplier)[0]


def base_to_unit(product: Product, unit: str, quantity_base: float) -> float:
    conv = product.conversions or {}
    factor = conv.get(unit)
    if factor is None or factor <= 0:
        raise ValueError(f"商品「{product.name}」未配置单位「{unit}」的换算系数")
    return quantity_base / float(factor)


def default_conversions(base_unit: str) -> dict:
    """按基础单位给出默认换算表（克→重量单位；个→计数单位）。"""
    if base_unit in ("克", "g"):
        return dict(DEFAULT_CONVERSIONS_BASE_WEIGHT)
    return dict(DEFAULT_CONVERSIONS_BASE_COUNT)


# ---------------- 快递费（多快递公司 + 多段计费，规则页可实时维护） ----------------
EXPRESS_CONFIG_FILE = os.path.join(os.path.dirname(__file__), "..", "..", "json", "express_config.json")
EXPRESS_BOX_WEIGHT_KG = 0.1      # 每个包裹在净重基础上统一加 0.1kg 箱重
EXPRESS_ZONE_OVER_MODES = ("per_kg", "step")


def _norm_province_name(s: str) -> str:
    """省份名去掉「省/市/自治区」等后缀，方便「北京」「北京市」互相匹配。"""
    s = str(s or "").strip()
    for suf in ("维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "特别行政区", "省", "市"):
        if s.endswith(suf) and len(s) > len(suf):
            return s[:-len(suf)]
    return s


def _normalize_express_zones(raw) -> list[dict]:
    """规范化「区域阶梯」配置：[{name, provinces:[...], tiers:[{max_kg,fee}], over_mode, over_step_kg, over_price}]。"""
    if not isinstance(raw, list):
        return []
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        prov_raw = item.get("provinces")
        if isinstance(prov_raw, str):
            prov_raw = re.split(r"[\s,，、;；/]+", prov_raw)
        provs, seen_p = [], set()
        for p in (prov_raw or []):
            pn = _norm_province_name(p)
            if pn and pn not in seen_p:
                seen_p.add(pn)
                provs.append(pn)
        over_mode = str(item.get("over_mode") or "").strip()
        if over_mode not in EXPRESS_ZONE_OVER_MODES:
            over_mode = "per_kg"
        try:
            over_price = max(0.0, float(item.get("over_price") or 0))
        except (TypeError, ValueError):
            over_price = 0.0
        try:
            over_step = float(item.get("over_step_kg") or 0)
        except (TypeError, ValueError):
            over_step = 0.0
        out.append({
            "name": name,
            "provinces": provs,
            "tiers": _normalize_express_tiers(item.get("tiers")),
            "over_mode": over_mode,
            "over_step_kg": over_step if over_step > 0 else 1.0,
            "over_price": over_price,
        })
    return out


# 一家快递公司的计费规则
DEFAULT_EXPRESS_CARRIER = {
    "id": "jd",
    "name": "京东快递",
    "mode": "tiered",      # tiered=首重+续重；steps=分段阶梯+续重；flat=每kg单价；zone=按目的区域阶梯
    "first_kg": 1.0,       # tiered 模式：首重重量（kg，支持 0.5 / 1 / 3 等任意正数）
    "first_kg_fee": 3.6,   # tiered 模式：首重以内费用（元）
    "extra_step_kg": 1.0,  # 续重步长（kg，支持 0.5 / 1 等，如每超 0.5kg 加收）
    "per_extra_kg": 1.0,   # 每超 extra_step_kg kg 加收费用（元）
    "tiers": [],           # steps 模式：[{max_kg: 0.5, fee: 2.5}, {max_kg: 1, fee: 3.0}, ...]
    "rate_per_kg": 3.6,    # flat 模式：每 1kg 单价
    "round_up": True,      # 续重是否按 extra_step_kg 步长向上取整
    "zones": [],           # zone 模式：按目的省份分区，每区一套重量分段价目表
    "label_fee": 0.0,      # 每单附加费（面单费，元/单），0 = 不加收
    "vol_divisor": 0.0,    # 计泡系数（如 8000：体积重 kg = 长×宽×高 cm ÷ 系数），0 = 不计泡
    "note": "",            # 备注（渠道/时效说明，仅展示）
}
# 配置文件结构：{"default_carrier": "jd", "carriers": [ {一家快递公司}, ... ]}
DEFAULT_EXPRESS_CONFIG = {
    "default_carrier": DEFAULT_EXPRESS_CARRIER["id"],
    "carriers": [dict(DEFAULT_EXPRESS_CARRIER)],
}
EXPRESS_CARRIER_FIELDS = (
    "mode", "first_kg", "first_kg_fee", "extra_step_kg", "per_extra_kg",
    "tiers", "rate_per_kg", "round_up",
)


def _normalize_express_tiers(raw_tiers) -> list[dict]:
    """规范化分段阶梯列表：按 max_kg 升序去重，过滤非法项。"""
    if not isinstance(raw_tiers, list):
        return []
    by_kg: dict[float, float] = {}
    for item in raw_tiers:
        if not isinstance(item, dict):
            continue
        try:
            mk = round(float(item.get("max_kg") or 0), 4)
            fee = round(float(item.get("fee") or 0), 4)
        except (TypeError, ValueError):
            continue
        if mk > 0 and fee >= 0:
            by_kg[mk] = fee
    return [{"max_kg": mk, "fee": by_kg[mk]} for mk in sorted(by_kg)]


def normalize_express_carrier(raw: dict | None, index: int = 0) -> dict:
    """把一条快递规则补齐成完整结构（缺字段回退默认值）。"""
    src = raw if isinstance(raw, dict) else {}
    cid = str(src.get("id") or f"c{index + 1}").strip() or f"c{index + 1}"
    cfg = dict(DEFAULT_EXPRESS_CARRIER)
    cfg["id"] = cid
    cfg["name"] = str(src.get("name") or "").strip() or f"快递公司{index + 1}"
    for k in EXPRESS_CARRIER_FIELDS:
        if k in src and src[k] is not None:
            cfg[k] = src[k]
    for k in ("label_fee", "vol_divisor"):
        if k in src and src[k] is not None:
            cfg[k] = src[k]
    mode = str(cfg.get("mode") or "tiered").strip()
    cfg["mode"] = mode if mode in ("tiered", "steps", "flat", "zone") else "tiered"
    for k in ("first_kg_fee", "per_extra_kg", "rate_per_kg", "label_fee"):
        try:
            cfg[k] = max(0.0, float(cfg.get(k) or 0))
        except (TypeError, ValueError):
            cfg[k] = 0.0
    try:
        vd = float(cfg.get("vol_divisor") or 0)
        cfg["vol_divisor"] = vd if vd > 0 else 0.0
    except (TypeError, ValueError):
        cfg["vol_divisor"] = 0.0
    for k in ("first_kg", "extra_step_kg"):
        try:
            v = float(cfg.get(k) or 0)
            cfg[k] = v if v > 0 else 1.0
        except (TypeError, ValueError):
            cfg[k] = 1.0
    cfg["tiers"] = _normalize_express_tiers(cfg.get("tiers"))
    cfg["zones"] = _normalize_express_zones(src.get("zones"))
    cfg["round_up"] = bool(cfg.get("round_up", True))
    cfg["note"] = str(src.get("note") or "")
    return cfg


def normalize_express_config(data: dict | None) -> dict:
    """规范化整份快递费配置；兼容旧版「单条扁平规则」文件（自动迁成一家「京东快递」）。"""
    src = data if isinstance(data, dict) else {}
    raw_list = src.get("carriers")
    if not isinstance(raw_list, list) or not raw_list:
        # 旧格式：顶层就是一条规则（mode/first_kg_fee/...），迁移成「京东快递」这一家
        raw_list = ([{**DEFAULT_EXPRESS_CARRIER, **{k: v for k, v in src.items() if k in EXPRESS_CARRIER_FIELDS}}]
                    if any(k in src for k in EXPRESS_CARRIER_FIELDS) else [DEFAULT_EXPRESS_CARRIER])
    carriers, seen = [], set()
    for i, item in enumerate(raw_list):
        c = normalize_express_carrier(item, i)
        if c["id"] in seen:      # id 重复时补后缀，保证能唯一定位
            c["id"] = f"{c['id']}-{i + 1}"
        seen.add(c["id"])
        carriers.append(c)
    default_id = str(src.get("default_carrier") or "").strip()
    if default_id not in seen:
        default_id = carriers[0]["id"]
    return {"default_carrier": default_id, "carriers": carriers}


def load_express_config() -> dict:
    """读取快递费计费配置（多快递公司）。文件缺失/异常时回退默认。"""
    try:
        with open(EXPRESS_CONFIG_FILE, encoding="utf-8") as f:
            return normalize_express_config(json.load(f))
    except Exception:
        return normalize_express_config(None)


def save_express_config(cfg: dict) -> dict:
    """保存快递费计费配置到文件（实时生效）。"""
    merged = normalize_express_config(cfg)
    os.makedirs(os.path.dirname(EXPRESS_CONFIG_FILE), exist_ok=True)
    with open(EXPRESS_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    return merged


def express_carrier_cfg(cfg: dict | None = None, carrier_id: str | None = None) -> dict:
    """取某家快递公司的计费规则；不指定 / 找不到时用默认快递公司。
    cfg 允许直接传单家规则（兼容旧调用）或整份配置（含 carriers）。"""
    if cfg is None:
        cfg = load_express_config()
    if isinstance(cfg, dict) and isinstance(cfg.get("carriers"), list):
        doc = normalize_express_config(cfg)
        want = (carrier_id or "").strip() or doc["default_carrier"]
        for c in doc["carriers"]:
            if c["id"] == want or c["name"] == want:
                return c
        return next(c for c in doc["carriers"] if c["id"] == doc["default_carrier"])
    return normalize_express_carrier(cfg)


def _resolve_express_zone(cfg: dict, zone: str | None) -> dict | None:
    """在 zone 模式里定位区域：先按区域名，再按省份名/省份包含关系；都没命中回落到第一个区域（通常是普通地区）。"""
    zones = cfg.get("zones") or []
    if not zones:
        return None
    key = str(zone or "").strip()
    if not key:
        return zones[0]
    for z in zones:
        if z.get("name") == key:
            return z
    nk = _norm_province_name(key)
    if nk:
        for z in zones:
            for p in z.get("provinces") or []:
                np = _norm_province_name(p)
                if np and (np == nk or np in key or nk in np):
                    return z
    return zones[0]


def _compute_zone_fee(weight: float, zone: dict) -> float:
    """单个区域的计费：命中重量分段按固定价；超过最高分段后按 over_mode（per_kg=整体重量×单价，step=续重步长加收）。"""
    every_tiers = zone.get("tiers") or []
    w = max(0.0, float(weight))
    for t in every_tiers:
        if w <= t["max_kg"] + 1e-9:
            return float(t["fee"])
    over_mode = zone.get("over_mode") or "per_kg"
    price = float(zone.get("over_price") or 0.0)
    if over_mode == "step":
        if every_tiers:
            last = every_tiers[-1]
            over = max(0.0, w - last["max_kg"])
            if over <= 1e-9:
                return float(last["fee"])
            step = float(zone.get("over_step_kg") or 1.0)
            if step <= 0:
                step = 1.0
            units = float(math.ceil(round(over / step, 9)))
            return float(last["fee"]) + units * price
        step = float(zone.get("over_step_kg") or 1.0)
        if step <= 0:
            step = 1.0
        return float(math.ceil(round(w / step, 9))) * price
    # per_kg：超过最高档后按「整体重量 × 单价」计（如 5.01kg 以上 重量×2 元/KG）
    return w * price


def compute_express_fee(weight_kg: float, cfg: dict | None = None,
                        carrier_id: str | None = None, zone: str | None = None,
                        volume_cm3: float | None = None) -> float:
    """快递费（按某家快递公司的规则）。
    - tiered：first_kg 以内收 first_kg_fee；每超 extra_step_kg 加收 per_extra_kg（round_up 时按步长向上取整）。
    - steps：按重量阶梯 tiers（[{max_kg, fee}]）命中对应档位；超过最高档后按 extra_step_kg/per_extra_kg 续重。
    - flat：weight × rate_per_kg。
    - zone：按目的地分区（zone=区域名或省份名，不传用第一个区域）各有一套重量分段价目表；
            超过最高分段后按该区域的 over_mode/over_price 计算（整体重量×单价 或 每步长加收）。
    所有模式统一：vol_divisor > 0 且传了 volume_cm3 时，计费重量取 max(实重, 体积重=体积cm³÷系数)；
    label_fee > 0 时每单固定加收（面单费）。
    cfg 不传 → 读配置文件、用默认快递公司；carrier_id 指定用哪家快递公司计费。
    """
    cfg = express_carrier_cfg(cfg, carrier_id)
    w = max(0.0, float(weight_kg))
    try:
        vd = float(cfg.get("vol_divisor") or 0)
        vol = float(volume_cm3 or 0)
        if vd > 0 and vol > 0:
            w = max(w, round(vol / vd, 3))
    except (TypeError, ValueError):
        pass
    label_fee = float(cfg.get("label_fee") or 0.0)
    mode = cfg.get("mode") or "tiered"
    if mode == "flat":
        return round(w * float(cfg.get("rate_per_kg") or 0.0) + label_fee, 2)
    if mode == "zone":
        z = _resolve_express_zone(cfg, zone)
        fee = _compute_zone_fee(w, z) if z else 0.0
        return round(fee + label_fee, 2)

    step = float(cfg.get("extra_step_kg") or 1.0)
    if step <= 0:
        step = 1.0
    per_extra = float(cfg.get("per_extra_kg") or 0.0)
    round_up = bool(cfg.get("round_up", True))

    if mode == "steps":
        tiers = _normalize_express_tiers(cfg.get("tiers"))
        if tiers:
            for t in tiers:
                if w <= t["max_kg"] + 1e-9:
                    return round(t["fee"] + label_fee, 2)
            last = tiers[-1]
            over = max(0.0, w - last["max_kg"])
            if over <= 1e-9:
                return round(last["fee"] + label_fee, 2)
            units = float(math.ceil(round(over / step, 9))) if round_up else (over / step)
            return round(last["fee"] + units * per_extra + label_fee, 2)

    first_kg = float(cfg.get("first_kg") or 1.0)
    if first_kg <= 0:
        first_kg = 1.0
    first_fee = float(cfg.get("first_kg_fee") or 0.0)
    over = max(0.0, w - first_kg)
    if over <= 1e-9:
        return round(first_fee + label_fee, 2)
    units = float(math.ceil(round(over / step, 9))) if round_up else (over / step)
    return round(first_fee + units * per_extra + label_fee, 2)


def deduction_net_weight_kg(target: Product | None, deduction_base: float) -> float:
    """由扣减库存量推导净重(kg)：重量类库存按其基础单位克数折算（如扣 1000 克 = 1kg）。"""
    if target and (target.base_unit or "") in ("克", "g") and deduction_base > 0:
        return round(float(deduction_base) / 1000.0, 4)
    return 0.0


def line_weight_kg(product: Product, quantity_base: float) -> float:
    """某销售行折成「默认单位」后的净重(kg)。weight_kg 为每 默认单位 的净重(kg)。
    仅用于基础单位非克（计数类）且未关联重量的兜底。"""
    w = float(product.weight_kg or 0)
    if w <= 0:
        return 0.0
    ref_unit = product.default_unit or product.base_unit
    factor = float((product.conversions or {}).get(ref_unit) or 1.0)
    if factor <= 0:
        factor = 1.0
    return round(quantity_base / factor * w, 4)


def get_or_create_express_product(db: Session) -> Product:
    """取已存在的「快递」分类商品作为快递费结算载体；没有则自动创建一个。"""
    p = db.scalar(select(Product).where(Product.category == "快递").order_by(Product.id).limit(1))
    if p:
        return p
    p = Product(
        name="快递费(自动)", category="快递", product_type="stock",
        base_unit="单", default_unit="单", is_active=True,
        conversions={"单": 1}, pack_items=[], pack_fee=0.0,
    )
    db.add(p)
    db.flush()
    return p


def _movement_rows(db: Session, product_id: int):
    """读取某商品的库存流水（只取 FIFO 重放需要的列，不实例化 ORM 对象）。

    大商品流水上千条，而 recompute_product / fifo_state 在一次批量导入里会被调用上千次，
    ORM 实例化开销会占到大头（实测 300 单导入里约 95 万次对象构造、占近 30% 时间）。

    **排序按「业务日期 + 流水 id」**（不是单纯 id）：补录/倒填日期的入库单虽然流水 id 最新，
    但必须按它自己的业务日期回到 FIFO 队列里，否则它会越过所有已发生的出库、先去补最古老的
    超卖欠账（2026-11 草莓番茄就是这种情形：11-01~11-09 补录 4.8 元/公斤的入库，全被 10-30
    的出库吃掉，11 月成本一直停在 7 元/公斤）。同一天内仍按 id（录入先后）排，保证当天
    「先入库后出库」的正常录入顺序不变。date 是 YYYY-MM-DD 定长字符串，字典序即时间序。
    """
    return db.execute(
        select(
            StockMovement.id, StockMovement.move_type, StockMovement.quantity_base,
            StockMovement.amount, StockMovement.ref_type, StockMovement.ref_id,
            StockMovement.cost_locked,   # 指定批次（货款回收）：出库优先消耗最新入库批次；带「[锁价]」则锁定原金额
            StockMovement.date,   # 评估入库改单影响（改日期会改变 FIFO 顺序）时需要
            StockMovement.remark,
        ).where(StockMovement.product_id == product_id)
        .order_by(StockMovement.date, StockMovement.id)
    ).all()


def _fifo_replay(moves, fallback: float = 0.0) -> tuple[float, float, list, float, dict]:
    """按「先进先出(FIFO)」重放库存流水，计算库存量、库存价值、剩余批次与每次出库成本。

    - 入库 / 盘点增加：先按本次入库成本「补回」历史上的超卖(负库存)，余量作为新批次(layer)；
    - 出库 / 包装消耗 / 盘点减少：从最早批次依次扣减，成本 = Σ(批次单位成本 × 扣减数量)；
      批次不足(超卖)时，缺口先按「当时已知」的最后进价暂估（超卖时无法预知下次进货价），
      并登记为「待补负库存」；后续入库优先补回，并按**实际进价**回溯修正当时那次出库的成本，
      使「进货 − 出库成本 = 剩余库存价值」始终成立（与标准 FIFO 一致）；
    - 均价重估(avg)：把「每基础单位均价增量」平摊到所有现存批次；旧式成本重估(cost)的
      amount 为库存价值增量，换算成单位增量后同样处理；
    - 参考成本(ucost)：仅作记录，不影响库存与成本。

    返回 (stock, value, layers, base, out_costs)：
      layers   剩余批次 [[qty, unit_cost], ...]（qty > 0）
      base     兜底单位成本（取最新一批的单位成本；库存为 0/负时用于均价展示与出库兜底）
      out_costs  {出库流水 id: 该次 FIFO 结转成本（含后续按实际进价的回补修正）}
    """
    layers: deque[list[float]] = deque()  # [剩余数量, 单位成本]
    backorders: deque[list] = deque()  # 超卖待补：[待补数量, 暂估单位成本, 对应出库流水id]
    stock = 0.0
    base = 0.0
    out_costs: dict[int, float] = {}
    # 现存批次价值：增量维护（入库/出库时加减），成本重估(avg/cost)改了单价才置脏、用时重算。
    # 原实现每次入库都 sum(全部批次) → 入出库各上千条时是 O(n²)（实测 300 单要 230 秒）。
    layers_value = 0.0
    layers_dirty = False

    def _layers_value() -> float:
        nonlocal layers_value, layers_dirty
        if layers_dirty:
            layers_value = sum(l[0] * l[1] for l in layers)
            layers_dirty = False
        return layers_value
    for m in moves:
        qty = m.quantity_base or 0.0
        if m.move_type == "ucost":  # 成本单价(参考成本)调整：仅作记录
            continue
        if m.move_type == "cost_set":
            # 绝对成本单价锚点（管理账采购单价同步）：从该日期起，将剩余批次单价与后续兜底成本设为目标单价；
            # 不改写该日期前的历史出库，也不改变库存数量，0/负库存同样立即生效。
            target_unit = max(float(m.amount or 0.0), 0.0)
            if target_unit > 0:
                for l in layers:
                    l[1] = target_unit
                base = target_unit
                layers_dirty = True
            continue
        if m.move_type in ("avg", "cost"):
            # 成本重估：单位均价增量 = avg 直接给出；cost 为价值增量 → 除以现有库存
            if m.move_type == "avg":
                delta = m.amount or 0.0
            else:
                delta = ((m.amount or 0.0) / stock) if stock > 1e-9 else 0.0
            if delta:
                for l in layers:
                    l[1] = max(l[1] + delta, 0.0)
                base = max(base + delta, 0.0)
                layers_dirty = True  # 单价被改过，批次价值需重算
            continue
        if qty >= 0:  # 入库 / 盘点增加
            if qty > 0:
                cur_value = _layers_value()
                unit = (m.amount / qty) if m.amount else ((cur_value / stock) if stock > 1e-9 else base)
                unit = max(unit, 0.0)
                base = unit
                rest = qty
                # 先补回历史超卖：按本次实际进价计价，并回溯修正当时那次出库的成本
                while rest > 1e-9 and backorders:
                    bo = backorders[0]
                    take = bo[0] if bo[0] < rest else rest
                    out_costs[bo[2]] = out_costs.get(bo[2], 0.0) + take * (unit - bo[1])
                    bo[0] -= take
                    rest -= take
                    if bo[0] <= 1e-9:
                        backorders.popleft()
                if rest > 1e-9:
                    layers.append([rest, unit])
                    layers_value += rest * unit
            stock += qty
            continue
        # 出库 / 包装消耗 / 盘点减少：默认先进先出扣减；
        # cost_locked=True（货款回收）时改为优先扣「最新入库批次」；
        # 若备注带「[锁价]」（用户指定实际购入价/跨批加权价），保留该笔锁定成本不被 FIFO 覆盖。
        out = -qty
        latest = bool(getattr(m, "cost_locked", False))
        fixed_price = latest and ("[锁价]" in str(getattr(m, "remark", "") or ""))
        cost = 0.0
        remain = out
        while remain > 1e-9 and layers:
            l = layers[-1] if latest else layers[0]
            take = l[0] if l[0] < remain else remain
            cost += take * l[1]
            layers_value -= take * l[1]
            l[0] -= take
            remain -= take
            if l[0] <= 1e-9:
                if latest:
                    layers.pop()
                else:
                    layers.popleft()
        if remain > 1e-9:  # 超卖：先按兜底成本暂估，登记待后续入库回补
            assumed = base if base > 0 else fallback
            if base <= 0:
                base = assumed  # 无任何入库批次时，用兜底成本参与均价展示与后续暂估
            cost += remain * assumed
            if not fixed_price:
                backorders.append([remain, assumed, m.id])
        stock -= out
        if fixed_price:
            out_costs[m.id] = round(float(m.amount or 0.0), 4)
        else:
            out_costs[m.id] = out_costs.get(m.id, 0.0) + cost
    return stock, _layers_value(), list(layers), base, out_costs


def _sync_outbound_cogs(db: Session, outbound_id: int) -> None:
    """把 FIFO 重算后的出库流水金额回写到出库单行成本与单据总成本。

    优先按流水的 line_id 归组求和回写（订单商品可关联多个库存商品，一行明细对应多条流水）；
    旧数据（流水无 line_id）退化为按 id 顺序一一对应；结构不一致(数量不等)时保守跳过，避免错配。

    退货单直接跳过：它的库存流水是**入库**（金额为正），而单据成本是负数（红冲），
    按流水回写会把符号翻过来。退货成本固定在开单时按原单结转成本算好（见 create_sales_return）。
    """
    out = db.get(Outbound, outbound_id)
    if not out:
        return
    if getattr(out, "is_return", False):
        return
    lines = sorted(out.lines, key=lambda x: x.id)
    moves = list(
        db.execute(
            select(StockMovement)
            .where(StockMovement.ref_type == "outbound", StockMovement.ref_id == outbound_id)
            .order_by(StockMovement.id)
        ).scalars()
    )
    by_line: dict[int, list] = {}
    for m in moves:
        if m.line_id:
            by_line.setdefault(m.line_id, []).append(m)
    if by_line:
        total = 0.0
        for line in lines:
            ms = by_line.get(line.id) or []
            if not ms:
                total += line.cogs or 0.0
                continue
            amount = round(sum(m.amount or 0.0 for m in ms), 2)
            if abs((line.cogs or 0.0) - amount) > 1e-6:
                line.cogs = amount
            total += line.cogs or 0.0
        out.total_cogs = round(total, 2)
        return
    if len(lines) != len(moves):
        return
    total = 0.0
    for line, mv in zip(lines, moves):
        amount = round(mv.amount or 0.0, 2)
        if abs((line.cogs or 0.0) - amount) > 1e-6:
            line.cogs = amount
        total += line.cogs or 0.0
    out.total_cogs = round(total, 2)


def recompute_product(db: Session, product_id: int) -> Product:
    """以库存流水为准，按「先进先出(FIFO)」重算商品的库存、库存均价与库存价值。

    入库行 amount 作为批次成本；出库/包装行按最早批次成本结转。
    """
    product = db.get(Product, product_id)
    db.flush()  # 确保本事务中新写入的流水在重算前可见
    moves = _movement_rows(db, product_id)
    # 订单商品自带的按单人工打包流水（move_type="work"）只统计工作量，不参与 FIFO 库存/均价计算
    if product.product_type == "order":
        work_moves = [m for m in moves if m.move_type == "work"]
        fifo_moves = [m for m in moves if m.move_type != "work"]
    else:
        work_moves = []
        fifo_moves = moves
    stock, value, _layers, base, out_costs = _fifo_replay(fifo_moves, fallback=product.unit_cost or 0.0)
    # 出库/包装消耗行回写 FIFO 结转成本（库存流水是成本的源数据），并同步出库单行成本与总成本。
    # 只同步「成本确实发生变化」的那几单（通常是超卖回补涉及的少数单），避免批量导入时 O(N²) 全量重写。
    changed: list[tuple[int, float]] = []
    affected_outbounds: set[int] = set()
    for m in fifo_moves:
        if m.id not in out_costs:
            continue
        new_amount = out_costs[m.id]
        if abs((m.amount or 0.0) - new_amount) > 1e-9:
            changed.append((m.id, new_amount))
            if m.ref_type == "outbound" and m.ref_id:
                affected_outbounds.add(m.ref_id)
    if changed:
        # 只有值变化的那几条按 ORM 写回（分批避免深负库存一次回补超千条时触发 SQLite 变量上限）
        amt_by_id = dict(changed)
        ids = list(amt_by_id)
        for i in range(0, len(ids), 500):
            for m in db.execute(
                select(StockMovement).where(StockMovement.id.in_(ids[i:i + 500]))
            ).scalars():
                m.amount = amt_by_id[m.id]
    for oid in affected_outbounds:
        _sync_outbound_cogs(db, oid)
    # 库存均价 = 剩余批次加权均价；无剩余批次时用兜底成本（保证无库存/负库存商品仍有成本参与利润与报表）
    avg = (value / stock) if stock > 1e-9 else base
    product.stock = round(stock, 6)
    product.stock_value = round(value, 6)
    product.avg_cost = round(avg, 6)
    # 人工 / 快递分类不记库存：工作量 = 全部流水绝对值之和（单），库存恒为 0
    if product.category in ("人工", "快递"):
        product.workload = round(sum(abs(m.quantity_base) for m in moves), 6)
        product.stock = 0.0
        product.stock_value = 0.0
    elif product.product_type == "order":
        product.workload = round(sum(abs(m.quantity_base) for m in work_moves), 6)
    db.flush()
    return product


def inbound_unit_factor(product: Product, rec: "Inbound") -> float:
    """入库单所在单位相对基础单位的换算系数。

    优先用商品当前的换算表；老单据的单位后来被改掉/删掉时，退回按单据自己的
    quantity_base / quantity 折算，避免历史入库单没法再改数量。
    """
    conv = (product.conversions or {}).get(rec.unit)
    if conv and float(conv) > 0:
        return float(conv)
    qty = float(rec.quantity or 0.0)
    if qty > 0:
        f = float(rec.quantity_base or 0.0) / qty
        if f > 0:
            return f
    raise ValueError(f"商品「{product.name}」未配置单位「{rec.unit}」的换算系数")


def inbound_edit_impact(db: Session, rec: "Inbound", quantity: float | None = None,
                        unit_price: float | None = None, date: str | None = None,
                        freight: float | None = None, handling: float | None = None,
                        fee: float | None = None, fee_for_id=None) -> dict:
    """评估「修改入库单数量 / 单价 / 运费等费用（/日期）」的影响范围，**不落库**。

    做法：把这张入库单对应的库存流水按新数量、新到岸金额替换掉，对同一商品再做一次
    完整 FIFO 重放，与当前结果逐条比对出库流水的结转成本：
      - 没有出库成本变化 → 可快速修改（该批次还没被出库/包装消耗用到，或价格没变）；
      - 有变化 → 返回受影响的出库单（单号 / 日期 / 客户 / 成本前后与差额），
        保存时 recompute_product 会按 FIFO 重算并把新成本回写到这些订单。

    数量 0 的运费单没有自己的库存流水，它的费用挂在 fee_for_id 指向的批次上；这里按
    「从旧批次扣旧费用、给新批次加新费用」模拟，再比较出库成本变化。

    返回结构供前端弹窗展示；异常（数量/单价/费用非法）抛 ValueError。
    """
    product = db.get(Product, rec.product_id)
    if not product:
        raise ValueError("商品不存在")
    new_qty = round(float(rec.quantity if quantity is None else quantity), 6)
    new_price = round(float(rec.unit_price if unit_price is None else unit_price), 6)
    new_freight = round(float(rec.freight or 0.0) if freight is None else float(freight), 2)
    new_handling = round(float(rec.handling or 0.0) if handling is None else float(handling), 2)
    new_fee = round(float(rec.fee or 0.0) if fee is None else float(fee), 2)
    if new_freight < 0 or new_handling < 0 or new_fee < 0:
        raise ValueError("运费 / 装卸费 / 手续费不能为负数")
    if new_qty < 0:
        raise ValueError("数量不能为负数")
    if new_price < 0:
        raise ValueError("单价不能为负数")
    old_fee_sum = round(float(rec.freight or 0.0) + float(rec.handling or 0.0) + float(rec.fee or 0.0), 2)
    fee_sum = round(new_freight + new_handling + new_fee, 2)
    is_fee_only = float(rec.quantity_base or 0.0) <= 0
    if new_qty <= 0 and not is_fee_only:
        raise ValueError("已有库存的入库单数量必须大于 0；要撤销这笔入库请直接删除该单")
    if new_qty <= 0 and fee_sum <= 0:
        raise ValueError("数量为 0 时请至少填运费/装卸费/手续费")
    new_base = new_qty * inbound_unit_factor(product, rec)
    new_total = round(new_qty * new_price, 2)
    old_total = round(float(rec.total_amount or 0.0), 2)
    # 目标批次上还挂着多少「数量 0 运费单」（只有有数量的入库单才有）
    linked_fee = 0.0 if is_fee_only else linked_fee_total(db, rec.id)
    old_landed = round(old_fee_sum if is_fee_only else old_total + old_fee_sum + linked_fee, 2)
    new_landed = round(fee_sum if (is_fee_only and new_base <= 0) else new_total + fee_sum + linked_fee, 2)

    mv = db.scalar(
        select(StockMovement).where(
            StockMovement.ref_type == "inbound", StockMovement.ref_id == rec.id,
            StockMovement.move_type == "in",
        ).order_by(StockMovement.id)
    )

    # 数量 0 运费单：旧/新归属批次（旧批次被挪走或改成有数量时要把旧费用扣回来）
    # fee_for_id=None（请求没传）保持原归属；0 / "" 表示明确改成「不指定（待摊）」
    old_target = db.get(Inbound, rec.fee_for_id) if (is_fee_only and rec.fee_for_id) else None
    new_target = old_target
    if is_fee_only and fee_for_id is not None:
        if fee_for_id in ("", 0, "0"):
            new_target = None
        else:
            new_target = validate_fee_target(db, product.id, fee_for_id)

    def _target_mv(target):
        if not target:
            return None
        return db.scalar(
            select(StockMovement).where(
                StockMovement.ref_type == "inbound", StockMovement.ref_id == target.id,
                StockMovement.move_type == "in",
            ).order_by(StockMovement.id)
        )

    moves = _movement_rows(db, rec.product_id)
    before = _fifo_replay(moves, fallback=product.unit_cost or 0.0)
    new_date = (date or "").strip() or rec.date
    if mv is None:
        # 纯运费单：没有自己的库存流水；模拟「旧批次扣旧费用 + 新批次加新费用」
        sim = [
            SimpleNamespace(
                id=m.id, move_type=m.move_type, quantity_base=m.quantity_base, amount=m.amount,
                ref_type=m.ref_type, ref_id=m.ref_id,
                cost_locked=getattr(m, "cost_locked", False), date=m.date,
            )
            for m in moves
        ]
        old_tmv = _target_mv(old_target)
        new_tmv = _target_mv(new_target)
        if old_tmv:
            for s in sim:
                if s.id == old_tmv.id:
                    s.amount = round(s.amount - old_fee_sum, 2)
        if new_base > 0:
            # 数量从 0 改成 >0：运费单自己成为一批货，旧批次不再挂靠
            next_id = max([m.id for m in moves] or [0]) + 1
            sim.append(SimpleNamespace(
                id=next_id, move_type="in", quantity_base=new_base, amount=new_landed,
                ref_type="inbound", ref_id=rec.id, cost_locked=False, date=new_date,
            ))
        elif new_tmv:
            for s in sim:
                if s.id == new_tmv.id:
                    s.amount = round(s.amount + fee_sum, 2)
        sim.sort(key=lambda m: (m.date or "", m.id))
        after = _fifo_replay(sim, fallback=product.unit_cost or 0.0)
        # 旧批次是否已经被出库/包装消耗用到
        used = False
        if old_tmv:
            without = _fifo_replay([m for m in moves if m.id != old_tmv.id], fallback=product.unit_cost or 0.0)
            used = any(
                abs(without[4].get(mid, 0.0) - before[4].get(mid, 0.0)) > 1e-9
                for mid in set(without[4]) | set(before[4])
            )
    else:
        sim = [
            SimpleNamespace(
                id=m.id, move_type=m.move_type,
                quantity_base=(new_base if m.id == mv.id else m.quantity_base),
                amount=(new_landed if m.id == mv.id else m.amount),
                ref_type=m.ref_type, ref_id=m.ref_id,
                cost_locked=getattr(m, "cost_locked", False),
                date=(new_date if m.id == mv.id else m.date),
            )
            for m in moves
        ]
        if new_date != (mv.date or ""):
            sim.sort(key=lambda m: (m.date or "", m.id))   # 改日期会改变 FIFO 顺序
        after = _fifo_replay(sim, fallback=product.unit_cost or 0.0)

        # 这批货是否已经被出库/包装消耗用到：把它从 FIFO 队列里拿掉，若出库成本有变化 → 用过
        without = _fifo_replay([m for m in moves if m.id != mv.id], fallback=product.unit_cost or 0.0)
        used = any(
            abs(without[4].get(mid, 0.0) - before[4].get(mid, 0.0)) > 1e-9
            for mid in set(without[4]) | set(before[4])
        )

    stock0, value0 = before[0], before[1]
    stock1, value1 = after[0], after[1]
    avg0 = (value0 / stock0) if stock0 > 1e-9 else before[3]
    avg1 = (value1 / stock1) if stock1 > 1e-9 else after[3]
    costs0, costs1 = before[4], after[4]

    info = {m.id: m for m in moves}
    by_outbound: dict[int, float] = {}
    other_changed = 0
    for mid in set(costs0) | set(costs1):
        amt0, amt1 = costs0.get(mid, 0.0), costs1.get(mid, 0.0)
        if abs(amt0 - amt1) <= 1e-9:
            continue
        m = info.get(mid)
        if m and m.ref_type == "outbound" and m.ref_id:
            by_outbound[m.ref_id] = by_outbound.get(m.ref_id, 0.0) + (amt1 - amt0)
        else:
            other_changed += 1

    affected = []
    if by_outbound:
        outs = db.execute(
            select(Outbound).where(Outbound.id.in_(list(by_outbound)))
        ).scalars()
        for o in outs:
            delta = round(by_outbound.get(o.id, 0.0), 2)
            cogs_before = round(float(o.total_cogs or 0.0), 2)
            affected.append({
                "id": o.id, "code": o.code, "date": o.date,
                "customer": o.customer or "",
                "cogs_before": cogs_before,
                "cogs_after": round(cogs_before + delta, 2),
                "delta": delta,
            })
        affected.sort(key=lambda x: (x["date"], x["code"]))

    warnings = []
    if stock1 < -1e-6:
        warnings.append(
            f"修改后库存将为 {fmt_qty(stock1)}（超卖），超出已入库数量；"
            "缺口服用的出库成本会按暂估成本重算"
        )
    if new_date != ((mv.date if mv is not None else rec.date) or ""):
        warnings.append("入库日期改动会改变 FIFO 先后顺序，可能影响更多出库单的结转成本")

    affected_count = len(affected)
    return {
        "id": rec.id, "code": rec.code,
        "product_id": product.id, "product_name": product.name,
        "unit": rec.unit, "base_unit": product.base_unit or "",
        # 单据单位相对基础单位的换算系数（前端按单据单位展示库存/均价，避免「克 / 公斤」来回折算）
        "unit_factor": inbound_unit_factor(product, rec),
        "old_quantity": round(float(rec.quantity or 0.0), 6),
        "new_quantity": new_qty,
        "old_unit_price": round(float(rec.unit_price or 0.0), 6),
        "new_unit_price": new_price,
        "old_total_amount": old_total, "new_total_amount": new_total,
        "amount_delta": round(new_total - old_total, 2),
        "old_landed": old_landed, "new_landed": new_landed,
        "stock_before": round(stock0, 6), "stock_after": round(stock1, 6),
        "avg_cost_before": round(avg0, 6), "avg_cost_after": round(avg1, 6),
        "consumed": bool(by_outbound) or other_changed > 0,
        "used": used,   # 这批货是否已被出库/包装消耗用到（与「本次改动是否改变成本」分开看）
        "affected_count": affected_count,
        "affected_outbounds": affected[:100],   # 明细最多回前 100 单，够弹窗展示；总数看 affected_count
        "changed_movements": other_changed + sum(1 for _ in by_outbound),
        "warnings": warnings,
    }


# ---------------- 单据批量删除 ----------------
# SQLite 单条 SQL 的变量数有上限，ids 分批处理，避免一次删几千单时 in_() 参数过多。
_DELETE_CHUNK = 400


def _chunks(seq: list, size: int = _DELETE_CHUNK):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _bulk_delete_ref(db: Session, model, ref_type: str, ref_ids: list[int]) -> None:
    """按来源(ref_type + ref_id)批量删除流水，stock_movements / finance_records 共用。"""
    if not ref_ids:
        return
    db.execute(
        delete(model)
        .where(model.ref_type == ref_type, model.ref_id.in_(ref_ids))
        .execution_options(synchronize_session=False)
    )


def purge_outbounds(db: Session, ids: list[int]) -> tuple[int, int, set[int]]:
    """批量删除出库单（主单 + 明细 + 库存流水 + 财务流水），返回 (deleted, missing, 受影响商品集合)。

    旧实现逐单 `get` + lazy load 明细 + 逐单对每个受影响商品全量重放 FIFO，删几百单时是
    O(单数 × 商品数 × 该商品流水数)——出库单几乎每单都含人工/包材/快递等热门商品，
    每个热门商品会被反复全量重算，实测一次批量删除要 114 秒。
    这里改为：查询与删除按批合并成常数次 SQL，受影响商品去重后只在最后各重算一次。
    调用方负责 db.commit()；本函数内部已 flush 并完成 FIFO 重算。
    """
    uniq = list(dict.fromkeys(int(i) for i in ids))
    existing: list[int] = []
    affected: set[int] = set()
    for part in _chunks(uniq):
        existing += db.execute(select(Outbound.id).where(Outbound.id.in_(part))).scalars().all()
        affected |= set(
            db.execute(select(OutboundLine.product_id).where(OutboundLine.outbound_id.in_(part))).scalars()
        )
        # 库存流水实际扣在哪个商品（含库存大类/包材/人工）就重算哪个
        affected |= set(
            db.execute(
                select(StockMovement.product_id).where(
                    StockMovement.ref_type == "outbound", StockMovement.ref_id.in_(part)
                )
            ).scalars()
        )
    for part in _chunks(existing):
        _bulk_delete_ref(db, StockMovement, "outbound", part)
        _bulk_delete_ref(db, FinanceRecord, "outbound", part)
        _bulk_delete_ref(db, OtherExpense, "outbound", part)  # 金额调整带出的其他收支一并删除
        # 代发应付账单（按 outbound_id 挂着）一并删除
        db.execute(
            delete(DropshipBill).where(DropshipBill.outbound_id.in_(part)).execution_options(synchronize_session=False)
        )
        db.execute(
            delete(OutboundLine).where(OutboundLine.outbound_id.in_(part)).execution_options(synchronize_session=False)
        )
        db.execute(delete(Outbound).where(Outbound.id.in_(part)).execution_options(synchronize_session=False))
    db.flush()  # 删除落库后 FIFO 重放才看得到最新流水
    for pid in affected:
        if pid is not None:
            recompute_product(db, pid)
    return len(existing), len(uniq) - len(existing), affected


def purge_inbounds(db: Session, ids: list[int]) -> tuple[int, int, set[int]]:
    """批量删除入库单（主单 + 库存流水 + 财务流水），返回 (deleted, missing, 受影响商品集合)。

    与 purge_outbounds 同一思路：批量查询/删除 + 受影响商品去重后只重算一次。
    """
    uniq = list(dict.fromkeys(int(i) for i in ids))
    existing: list[int] = []
    affected: set[int] = set()
    for part in _chunks(uniq):
        existing += db.execute(select(Inbound.id).where(Inbound.id.in_(part))).scalars().all()
        affected |= set(db.execute(select(Inbound.product_id).where(Inbound.id.in_(part))).scalars())
        affected |= set(
            db.execute(
                select(StockMovement.product_id).where(
                    StockMovement.ref_type == "inbound", StockMovement.ref_id.in_(part)
                )
            ).scalars()
        )
    sel = set(existing)
    # 运费单挂靠保护：目标批次被删时，挂靠它的运费单必须一起删，否则那笔费用会随批次消失
    blocked = [
        (sid, fid) for sid, fid in db.execute(
            select(Inbound.id, Inbound.fee_for_id).where(Inbound.fee_for_id.in_(existing))
        ).all()
        if fid not in sel
    ]
    if blocked:
        codes = db.execute(select(Inbound.code).where(Inbound.id.in_([fid for _, fid in blocked]))).scalars().all()
        raise ValueError("以下入库单已被运费单并入成本，请把对应的运费单一并删除：" + "、".join(codes[:5]))
    # 选中的运费单删除后，目标批次的到岸成本要扣回这笔费用 → 重算这些目标单
    resync_targets = {
        fid for fid in db.execute(
            select(Inbound.fee_for_id).where(Inbound.id.in_(existing), Inbound.fee_for_id.isnot(None))
        ).scalars()
        if fid and fid not in sel
    }
    for part in _chunks(existing):
        _bulk_delete_ref(db, StockMovement, "inbound", part)
        _bulk_delete_ref(db, FinanceRecord, "inbound", part)
        _bulk_delete_ref(db, OtherExpense, "inbound", part)  # 金额调整带出的其他收支一并删除
        _bulk_delete_ref(db, OtherExpense, INBOUND_FEE_REF, part)  # 运费/装卸费镜像行一并删除
        _bulk_delete_ref(db, OtherExpense, INBOUND_FEE_PENDING_REF, part)  # 待摊运费镜像行
        _bulk_delete_ref(db, OtherExpense, INBOUND_FEE_EXPENSE_REF, part)  # 历史零数量运费开支行
        _bulk_delete_ref(db, OtherExpense, INBOUND_COMP_REF, part)  # 供应商补偿镜像行一并删除
        db.execute(delete(Inbound).where(Inbound.id.in_(part)).execution_options(synchronize_session=False))
    db.flush()
    for tid in resync_targets:
        target = db.get(Inbound, tid)
        if target:
            sync_inbound_batch_movement(db, target)
    for pid in affected:
        if pid is not None:
            recompute_product(db, pid)
    return len(existing), len(uniq) - len(existing), affected


def fifo_state(db: Session, product_id: int) -> tuple[deque, float]:
    """取商品当前 FIFO 剩余批次与兜底成本（供出库前预估结转成本，不落库、不修改数据）。"""
    p = db.get(Product, product_id)
    moves = _movement_rows(db, product_id)
    _, _, layers, base, _ = _fifo_replay(moves, fallback=(p.unit_cost if p else 0.0) or 0.0)
    return deque([list(l) for l in layers]), base


def fifo_take(layers: deque, base: float, qty: float, fallback: float) -> float:
    """从 FIFO 批次消耗 qty，返回结转成本；批次不足的缺口按 base（无则 fallback）计价。"""
    cost = 0.0
    remain = qty
    while remain > 1e-9 and layers:
        l = layers[0]
        take = l[0] if l[0] < remain else remain
        cost += take * l[1]
        l[0] -= take
        remain -= take
        if l[0] <= 1e-9:
            layers.popleft()
    if remain > 1e-9:
        cost += remain * (base if base > 0 else fallback)
    return cost


def fifo_take_latest(layers: deque, base: float, qty: float, fallback: float) -> float:
    """从最新批次（队列尾部）倒着消耗 qty，返回成本（货款回收的「买这批卖这批」用）。

    最新批次不够时，剩余缺口仍按先进先出兜底（正常不会发生：出库数量不超过本次入库数量）。
    """
    cost = 0.0
    remain = qty
    while remain > 1e-9 and layers:
        l = layers[-1]
        take = l[0] if l[0] < remain else remain
        cost += take * l[1]
        l[0] -= take
        remain -= take
        if l[0] <= 1e-9:
            layers.pop()
    if remain > 1e-9:
        cost += fifo_take(layers, base, remain, fallback)
    return cost


def fmt_qty(qty: float) -> str:
    """去掉多余小数。"""
    if abs(qty - round(qty)) < 1e-6:
        return str(int(round(qty)))
    return f"{qty:.4f}".rstrip("0").rstrip(".")


def find_product_by_code(db: Session, code: str) -> Product | None:
    """按编码找商品：主编码优先，其次多端商品（多店铺多编码）的额外编码。

    多端商品启用后 codes=[{code, shop}] 里的编码同样是这个商品的平台 SKU，
    聚水潭/Excel 导入按编码找商品时必须能命中，否则会报「商品不存在」或重复建商品。
    """
    code = (code or "").strip()
    if not code:
        return None
    p = db.scalar(select(Product).where(Product.code == code))
    if p:
        return p
    for cand in db.execute(select(Product).where(Product.multi_code == True)).scalars():  # noqa: E712 - SQL 布尔
        for it in (getattr(cand, "codes", None) or []):
            if isinstance(it, dict) and str(it.get("code") or "").strip() == code:
                return cand
    return None


def resolve_product(db: Session, key: str) -> Product | None:
    """按商品编码或名称查找商品（导入用）。"""
    key = (key or "").strip()
    if not key:
        return None
    p = find_product_by_code(db, key)
    if p:
        return p
    return db.scalar(select(Product).where(Product.name == key))


def gen_inbound_code(db: Session, date: str) -> str:
    count = db.scalar(
        select(func.count()).select_from(Inbound).where(Inbound.code.like(f"RK{date}%"))
    )
    return f"RK{date}-{count + 1:03d}"


def gen_outbound_code(db: Session, date: str) -> str:
    count = db.scalar(
        select(func.count()).select_from(Outbound).where(Outbound.code.like(f"CK{date}%"))
    )
    return f"CK{date}-{count + 1:03d}"


def gen_return_code(db: Session, date: str) -> str:
    """退货单号 TH2026-10-28-001（与出库单 CK… 分开编号，避免和销售单混在一起）"""
    count = db.scalar(
        select(func.count()).select_from(Outbound).where(Outbound.code.like(f"TH{date}%"))
    )
    return f"TH{date}-{count + 1:03d}"


def gen_inbound_return_code(db: Session, date: str) -> str:
    """采购退货单号 THR2026-11-03-001（与入库 RK…、销售退货 TH… 都分开编号）。"""
    count = db.scalar(
        select(func.count()).select_from(Inbound).where(Inbound.code.like(f"THR{date}%"))
    )
    return f"THR{date}-{count + 1:03d}"


def pay_fields(payload: dict, date: str = "") -> dict:
    """付款状态：paid 已付款（默认）/ unpaid 待付款。

    待付款的单据先进「待付款账单」，点「已支付」后才纳入财务报表；已付款时记下支付日期（默认=单据日期）。
    """
    status = "unpaid" if (payload.get("pay_status") or "").strip() == "unpaid" else "paid"
    paid_at = (payload.get("paid_at") or "").strip()
    if status == "paid" and not paid_at:
        paid_at = (date or payload.get("date") or "").strip()
    return {"pay_status": status, "paid_at": paid_at if status == "paid" else ""}


PARTIAL = "partial"  # 部分付款（目前仅入库单支持）


def pay_due(amount: float, adjust: float = 0.0, freight: float = 0.0, handling: float = 0.0, fee: float = 0.0) -> float:
    """入库单「应付合计」= 货款 + 金额调整 + 运费 + 装卸 + 转账手续费（与「待付款账单」的应付口径一致）。"""
    return round(
        float(amount or 0) + float(adjust or 0) + float(freight or 0) + float(handling or 0) + float(fee or 0), 2
    )


def inbound_pay_fields(payload: dict, due: float, date: str = "") -> dict:
    """入库单付款状态：paid 已付款（默认）/ partial 部分付款 / unpaid 待付款。

    partial 时按应付合计 due 收口已付金额 paid_amount：已付 ≤ 0 按「待付款」记，
    已付 ≥ 应付按「已付款」记，避免出现 0 元/超额这种没有意义的部分付款。
    paid/unpaid 时 paid_amount 也统一成 应付 / 0，报表与「待付款账单」直接取用即可。
    """
    status = (payload.get("pay_status") or "").strip()
    due = round(float(due or 0), 2)
    paid_amount = round(float(payload.get("paid_amount") or 0), 2)
    if status == PARTIAL:
        paid_amount = max(0.0, min(paid_amount, due))
        if paid_amount <= 0.005:
            status, paid_amount = "unpaid", 0.0
        elif paid_amount >= due - 0.005:
            status, paid_amount = "paid", due
    elif status == "unpaid":
        status, paid_amount = "unpaid", 0.0
    else:
        status, paid_amount = "paid", due
    paid_at = (payload.get("paid_at") or "").strip()
    if status in ("paid", PARTIAL) and not paid_at:
        paid_at = (date or payload.get("date") or "").strip()
    return {
        "pay_status": status,
        "paid_amount": paid_amount,
        "paid_at": paid_at if status in ("paid", PARTIAL) else "",
    }


ADJUST_CATEGORY = "金额调整"  # 抹零/凑整等金额调整自动生成的其他收支类型


def sync_adjust_expense(db: Session, kind: str, ref_id: int, code: str, date: str,
                        operator: str, adjust: float, pay: dict) -> None:
    """维护单据「金额调整」对应的其他收支：调整额为 0 则删除，否则新建/更新为 |调整额|。

    单据金额与商品成本都按商品原价不变，抹零/凑整的差额在这里单独记一笔支出——
    这样报表口径 = 实收/实付，而商品成本（FIFO 批次）不受影响。
    """
    existing = list(db.execute(
        select(OtherExpense).where(OtherExpense.ref_type == kind, OtherExpense.ref_id == ref_id)
    ).scalars())
    amount = round(abs(float(adjust or 0)), 2)
    if amount <= 0:
        for e in existing:
            db.delete(e)
        return
    label = "入库" if kind == "inbound" else "出库"
    remark = f"{label} {code} 金额调整 {'+' if adjust > 0 else '-'}{amount}"
    if existing:
        e = existing[0]
        e.amount, e.date, e.remark, e.operator = amount, date, remark, operator
        e.pay_status, e.paid_at = pay["pay_status"], pay["paid_at"]
        for extra in existing[1:]:
            db.delete(extra)
        return
    db.add(OtherExpense(
        category=ADJUST_CATEGORY, amount=amount, date=date, remark=remark,
        operator=operator, ref_type=kind, ref_id=ref_id,
        pay_status=pay["pay_status"], paid_at=pay["paid_at"],
    ))


# 入库「运费 / 装卸费 / 转账手续费」带出的其他收支镜像行的 ref_type（与金额调整的 "inbound" 区分，互不误伤）
INBOUND_FEE_REF = "inbound_fee"
# 待摊：数量 0 的运费单还没指定批次（也不选），等该商品下一次有数量入库时自动并入
INBOUND_FEE_PENDING_REF = "inbound_fee_pending"
# 历史遗留：数量为 0 且没有指定归属批次、也未进入待摊的运费单（旧账，仍按其他支出期间费用）。
INBOUND_FEE_EXPENSE_REF = "inbound_fee_exp"
INBOUND_FEE_CATEGORIES = (("freight", "运费"), ("handling", "装卸费"), ("fee", "转账手续费"))


def inbound_fee_total(rec) -> float:
    """一张入库单上填的运费 + 装卸费 + 手续费（不含挂靠到它名下的其他运费单）。"""
    return round(
        float(getattr(rec, "freight", 0.0) or 0.0)
        + float(getattr(rec, "handling", 0.0) or 0.0)
        + float(getattr(rec, "fee", 0.0) or 0.0),
        2,
    )


def linked_fee_total(db: Session, inbound_id: int) -> float:
    """挂在某张入库单名下、且计入成本的「数量 0 运费」单合计（已并入该批次到岸成本）。"""
    total = db.execute(
        select(func.coalesce(func.sum(
            func.coalesce(Inbound.freight, 0.0)
            + func.coalesce(Inbound.handling, 0.0)
            + func.coalesce(Inbound.fee, 0.0)
        ), 0.0)).where(
            Inbound.fee_for_id == inbound_id,
            Inbound.fee_in_cost.is_(True),
            Inbound.is_return.is_(False),
        )
    ).scalar() or 0.0
    return round(float(total), 2)


def pending_fee_inbounds(db: Session, product_id: int, date: str = "") -> list:
    """同商品还没并入任何批次的待摊运费单（数量 0、fee_for_id 为空、fee_in_cost=1）。

    date 非空时只取「单据日期 <= date」的：这些才是这次入库之前就挂着、等着本次并入的。
    """
    q = select(Inbound).where(
        Inbound.product_id == product_id,
        Inbound.quantity_base <= 0,
        Inbound.is_return.is_(False),
        Inbound.fee_for_id.is_(None),
        Inbound.fee_in_cost.is_(True),
    )
    if date:
        q = q.where(Inbound.date <= date)
    return list(db.execute(q.order_by(Inbound.date, Inbound.id)).scalars())


def pending_fee_total(db: Session, product_id: int, date: str = "") -> float:
    return round(sum(inbound_fee_total(p) for p in pending_fee_inbounds(db, product_id, date)), 2)


def validate_fee_target(db: Session, product_id: int, fee_for_id) -> "Inbound":
    """校验「数量 0 运费单」归属的入库单：必须是同商品、有数量、非退货。"""
    try:
        fid = int(fee_for_id)
    except (TypeError, ValueError):
        raise ValueError("数量为 0 时请选择这笔运费/装卸费计入哪张入库单")
    target = db.get(Inbound, fid)
    if not target:
        raise ValueError("选择的入库单不存在，请刷新后重选")
    if getattr(target, "is_return", False):
        raise ValueError("退货单不能作为运费的归属批次")
    if target.product_id != product_id:
        raise ValueError("运费只能并入同一商品的入库单")
    if float(target.quantity_base or 0.0) <= 0:
        raise ValueError("只能并入有数量的入库单（这批货的成本）")
    return target


def sync_inbound_batch_movement(db: Session, rec: "Inbound") -> None:
    """重写某张有数量入库单的库存流水金额，并重算该商品 FIFO。

    金额 = 本单货款 + 本单运费/装卸费/手续费 + 挂靠在本单名下的「数量 0 运费单」合计。
    这样运卸费无论填在本单还是单独记一张运费单，都会进入同一批货的到岸成本，
    卖货结转时体现在该商品毛利里；重建/改单时也不会把挂靠的运费抹掉。
    """
    if float(rec.quantity_base or 0.0) <= 0:
        return
    own_fee = inbound_fee_total(rec)
    linked_fee = linked_fee_total(db, rec.id)
    total_fee = round(own_fee + linked_fee, 2)
    landed = round(float(rec.total_amount or 0.0) + total_fee, 2)
    remark = f"入库 {rec.code}" + (f"（含运费/装卸/手续费 ¥{total_fee}）" if total_fee else "")
    mv = db.scalar(
        select(StockMovement).where(
            StockMovement.ref_type == "inbound",
            StockMovement.ref_id == rec.id,
            StockMovement.move_type == "in",
        ).order_by(StockMovement.id)
    )
    if mv is None:
        db.add(StockMovement(
            product_id=rec.product_id, move_type="in", quantity_base=rec.quantity_base,
            amount=landed, ref_type="inbound", ref_id=rec.id, date=rec.date,
            operator=rec.operator or "", remark=remark,
        ))
    else:
        mv.quantity_base = rec.quantity_base
        mv.amount = landed
        mv.date = rec.date
        mv.remark = remark
    db.flush()
    recompute_product(db, rec.product_id)


# 「广告费充值」类其他收支的前缀：钱是充进京准通账户的预付款，不是本期费用。
# 广告费在「广告利润」页按 CPS + 京准通**实际消耗**扣一次，再进期间费用就是同一笔钱扣两遍
# （2026-10 两边合计 9.4 万）。前缀匹配是为了带上「广告费充值（京准通）」这类变体写法。
AD_PREPAID_CATEGORY = "广告费充值"


def is_ad_prepay(category: str | None) -> bool:
    """该「其他收支」类型是否属于广告费预付（不进期间费用）。"""
    return str(category or "").strip().startswith(AD_PREPAID_CATEGORY)


def sync_inbound_fee_expenses(db: Session, rec: "Inbound", product_name: str, pay: dict) -> None:
    """维护入库单「运费 / 装卸费 / 转账手续费」对应的其他收支镜像行：每项 >0 各生成一行，清零则删除。

    这几项费用已计入批次到岸成本（FIFO 结转随销量扣减，体现在该品毛利上）；这里的镜像行
    只供「其他收支 → 商品运卸费」页按类型/日期查询，报表的期间费用聚合一律排除
    ref_type="inbound_fee"（见 routers/report.py），避免「成本 + 期间费用」重复扣减。

    数量为 0 的运费单：
    - 选了归属批次且计入成本 → ref_type="inbound_fee"（并入该批次）；
    - 没选批次（待摊）→ ref_type="inbound_fee_pending"，等该商品下次有数量入库时自动并入；
    - 与下次入库运费重复、用户选择跳过 → 不生成镜像行（既不算成本，也不算其他支出）；
    - 历史未挂靠的单子继续用 ref_type="inbound_fee_exp" 当期间费用，钱不会凭空消失。
    """
    qty = float(rec.quantity_base or 0.0)
    linked = bool(getattr(rec, "fee_for_id", None))
    in_cost = bool(getattr(rec, "fee_in_cost", False))
    target = db.get(Inbound, rec.fee_for_id) if linked and qty <= 0 else None
    if qty > 0:
        ref_type = INBOUND_FEE_REF
        suffix = "（已计入批次成本）"
    elif linked and target:
        if not in_cost:
            # 重复录入被跳过：不留镜像行，避免又算成本又算开支
            for e in db.execute(
                select(OtherExpense).where(
                    OtherExpense.ref_type.in_([
                        INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF, INBOUND_FEE_EXPENSE_REF,
                    ]),
                    OtherExpense.ref_id == rec.id,
                )
            ).scalars():
                db.delete(e)
            return
        ref_type = INBOUND_FEE_REF
        suffix = f"（并入 {target.code} 批次成本）"
    elif linked and not target:
        # 归属批次被删/丢失：计入成本的按待摊处理，历史仅开支的保持不变
        ref_type = INBOUND_FEE_PENDING_REF if in_cost else INBOUND_FEE_EXPENSE_REF
        suffix = "（待摊：原归属批次已不存在，等下次入库）" if in_cost else "（仅记开支，不入库存成本）"
    elif in_cost:
        ref_type = INBOUND_FEE_PENDING_REF
        suffix = "（待摊：下次同商品入库自动并入）"
    else:
        ref_type = INBOUND_FEE_EXPENSE_REF
        suffix = "（仅记开支，不入库存成本）"
    for attr, label in INBOUND_FEE_CATEGORIES:
        amount = round(float(getattr(rec, attr, 0.0) or 0.0), 2)
        existing = list(db.execute(
            select(OtherExpense).where(
                OtherExpense.ref_type.in_([
                    INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF, INBOUND_FEE_EXPENSE_REF,
                ]),
                OtherExpense.ref_id == rec.id,
                OtherExpense.category == label,
            )
        ).scalars())
        for stale in existing[1:]:
            db.delete(stale)
        if amount <= 0:
            for e in existing[:1]:
                db.delete(e)
            continue
        remark = f"入库 {rec.code} {label} · {product_name}{suffix}"
        if existing:
            e = existing[0]
            e.amount, e.date, e.remark, e.operator = amount, rec.date, remark, rec.operator
            e.pay_status, e.paid_at = pay["pay_status"], pay["paid_at"]
            e.ref_type = ref_type   # 数量在 0 / >0 之间切换、或补挂批次时一并改口径
        else:
            db.add(OtherExpense(
                category=label, amount=amount, date=rec.date, remark=remark,
                operator=rec.operator, ref_type=ref_type, ref_id=rec.id,
                pay_status=pay["pay_status"], paid_at=pay["paid_at"],
            ))


def absorb_pending_fees(db: Session, rec: "Inbound", mode: str = "") -> dict:
    """新入库单吸收同商品「待摊运费」：金额相同可跳过（默认），不同则两笔相加。

    只在有数量的入库单创建时调用。返回本次处理摘要，供接口回给前端提示。
    mode: "skip" = 跳过待摊那笔（视为与本次运费重复）；"add" = 两笔都计入。
          未传时：金额相同默认 skip（避免重复扣两次），金额不同固定 add。
    """
    if float(rec.quantity_base or 0.0) <= 0:
        return {}
    pending = pending_fee_inbounds(db, rec.product_id, rec.date)
    if not pending:
        return {}
    pending_total = round(sum(inbound_fee_total(p) for p in pending), 2)
    own_fee = inbound_fee_total(rec)
    same = bool(pending_total > 0 and own_fee > 0 and abs(pending_total - own_fee) <= 0.005)
    if same:
        mode = mode if mode in ("skip", "add") else "skip"
    else:
        mode = "add"
    for p in pending:
        p.fee_for_id = rec.id
        p.fee_in_cost = (mode == "add")
        db.flush()
        sync_inbound_fee_expenses(
            db, p, p.product.name if p.product else "",
            {"pay_status": p.pay_status or "paid", "paid_at": p.paid_at or ""},
        )
    db.flush()
    return {
        "count": len(pending),
        "pending_total": pending_total,
        "own_fee": round(own_fee, 2),
        "same": same,
        "mode": mode,
    }


# 入库「供应商补偿」镜像行的 ref_type（与金额调整 "inbound"、运费装卸 "inbound_fee" 区分）
INBOUND_COMP_REF = "inbound_comp"
COMP_CATEGORY = "供应商补偿"


def sync_compensation_expense(db: Session, rec: "Inbound") -> None:
    """维护入库单「供应商补偿」的其他收支镜像行：补偿 >0 记一笔**负数**其他收支，清零则删除。

    供应商退的钱 / 赔偿不冲减货款与批次成本（FIFO），而是记成负数的期间费用：
    报表「其他收支 → 供应商补偿」为负 → 期间费用减少 → 净利增加，与实际收到的钱一致。
    付款状态恒为已付款（钱是收进来的），不走单据的收付款状态，避免出现负数的待付款账单；
    日期随入库单日期（改单时同步）。
    """
    amt = round(float(getattr(rec, "compensation", 0.0) or 0.0), 2)
    existing = list(db.execute(
        select(OtherExpense).where(OtherExpense.ref_type == INBOUND_COMP_REF, OtherExpense.ref_id == rec.id)
    ).scalars())
    for stale in existing[1:]:
        db.delete(stale)
    if amt <= 0:
        for e in existing[:1]:
            db.delete(e)
        return
    remark = f"入库 {rec.code} 供应商补偿{(' · ' + (rec.supplier or '')) if rec.supplier else ''}"
    if existing:
        e = existing[0]
        e.amount, e.date, e.remark, e.operator = -amt, rec.date, remark, rec.operator
    else:
        db.add(OtherExpense(
            category=COMP_CATEGORY, amount=-amt, date=rec.date, remark=remark,
            operator=rec.operator, ref_type=INBOUND_COMP_REF, ref_id=rec.id,
            pay_status="paid", paid_at=rec.date,
        ))


def sync_dropship_bills(db: Session, rec: "Outbound", sale_lines: list) -> None:
    """按出库单的代发销售行重建「代发」应付账单（待付款 → 代发页签）。

    代发商品（订单小类没关联库存大类）出库时不扣库存，成本按商品「参考成本」计：
    cogs = 基础数量 × unit_cost。这里把它登记成应付给代发方的钱，按「商品 × 规格」聚合成一条，
    金额口径 = 单价(每基础单位) × 基础数量 = cogs。成本本身仍照旧计入本单结转成本，报表口径不变。

    幂等：同一张单重复同步只更新数值，已结清的付款状态（pay_status/paid_at）保留；
    行被改掉/金额变 0 的记录直接删除。

    开头先 flush：同一会话里连续同步（批量导入逐单建单）时，未落库的新增/删除行也要能被下面的
    查询看到，否则会重复插入（session 是 autoflush=False）。
    """
    db.flush()
    want: dict[tuple[int, str], dict] = {}
    for r in sale_lines or []:
        if not r.get("is_dropship"):
            continue
        amount = round(float(r.get("cogs") or 0.0), 2)
        if amount <= 0:   # 没填参考成本 → 没有应付额（导入时已给过告警）
            continue
        pid = int(r["product_id"])
        key = (pid, (r.get("spec") or "").strip())
        qty = float(r.get("quantity") or 0.0)
        qty_base = float(r.get("quantity_base") or 0.0)
        sale_amount = float(r.get("amount") or 0.0)
        acc = want.get(key)
        if acc:
            acc["quantity"] += qty
            acc["quantity_base"] += qty_base
            acc["amount"] = round(acc["amount"] + amount, 2)
            acc["sale_amount"] = round(acc["sale_amount"] + sale_amount, 2)
        else:
            want[key] = {
                "product_id": pid,
                "spec": key[1],
                "unit": (r.get("unit") or "").strip(),
                "base_unit": (r.get("base_unit") or "").strip(),
                "quantity": qty,
                "quantity_base": qty_base,
                "amount": amount,
                "sale_amount": sale_amount,
            }
    existing = list(db.execute(
        select(DropshipBill).where(DropshipBill.outbound_id == rec.id)
    ).scalars())
    by_key = {(b.product_id, (b.spec or "").strip()): b for b in existing}
    for key, v in want.items():
        qty_base = v["quantity_base"]
        unit_cost = round(v["amount"] / qty_base, 6) if qty_base else 0.0
        sale_price = round(v["sale_amount"] / v["quantity"], 6) if v["quantity"] else 0.0
        b = by_key.pop(key, None)
        if b:   # 已结清状态保留，只刷新金额/数量等快照
            b.quantity, b.quantity_base = v["quantity"], qty_base
            b.unit_cost, b.amount = unit_cost, v["amount"]
            b.sale_price, b.sale_amount = sale_price, v["sale_amount"]
            b.date, b.operator, b.outbound_code = rec.date, rec.operator, rec.code
            b.unit = v["unit"] or b.unit
            b.base_unit = v["base_unit"] or b.base_unit
        else:
            db.add(DropshipBill(
                outbound_id=rec.id, outbound_code=rec.code, date=rec.date,
                product_id=v["product_id"], product_name=_product_name(db, v["product_id"]),
                spec=v["spec"], unit=v["unit"], base_unit=v["base_unit"],
                quantity=v["quantity"], quantity_base=qty_base,
                unit_cost=unit_cost, amount=v["amount"],
                sale_price=sale_price, sale_amount=v["sale_amount"],
                operator=rec.operator, pay_status="unpaid", paid_at="",
            ))
    for stale in by_key.values():   # 该单已经不再是代发行（或金额为 0）→ 清掉
        db.delete(stale)


def _product_name(db: Session, pid: int) -> str:
    p = db.get(Product, pid)
    return (p.name if p else "") or ""


def sync_doc_edit(db: Session, kind: str, ref_id: int, date: str, operator: str, pay: dict) -> None:
    """单据被手动修改（供应商/客户、日期、付款状态）后，同步它带出的库存流水/财务流水/其他收支。

    - 操作员统一记为本次修改人（后端强制取登录账号，忽略前端传值）；
    - 改日期时三类关联记录的日期一起改，保证报表按日期统计口径一致；
      FIFO 重放按「业务日期 + 流水 id」排序（见 _movement_rows），**改日期会改变结转成本**，
      所以日期真的变了要重算受影响商品的库存/成本并把结果回写出库单。
    """
    affected: set[int] = set()
    for m in db.execute(
        select(StockMovement).where(StockMovement.ref_type == kind, StockMovement.ref_id == ref_id)
    ).scalars():
        if (m.date or "") != date:
            affected.add(m.product_id)
        m.date, m.operator = date, operator
    for f in db.execute(
        select(FinanceRecord).where(FinanceRecord.ref_type == kind, FinanceRecord.ref_id == ref_id)
    ).scalars():
        f.date, f.operator = date, operator
        f.pay_status, f.paid_at = pay["pay_status"], pay["paid_at"]
    # 其他收支带出行：金额调整(ref_type=kind) + 入库的运费/装卸费镜像行(ref_type=inbound_fee / inbound_fee_exp)
    fee_types = [kind] + (
        [INBOUND_FEE_REF, INBOUND_FEE_PENDING_REF, INBOUND_FEE_EXPENSE_REF] if kind == "inbound" else []
    )
    for e in db.execute(
        select(OtherExpense).where(OtherExpense.ref_type.in_(fee_types), OtherExpense.ref_id == ref_id)
    ).scalars():
        e.date, e.operator = date, operator
        e.pay_status, e.paid_at = pay["pay_status"], pay["paid_at"]
    # 代发应付账单：只跟日期/操作员（付款状态是「付给代发方」，与单据的收付款状态无关）
    if kind == "outbound":
        for b in db.execute(
            select(DropshipBill).where(DropshipBill.outbound_id == ref_id)
        ).scalars():
            b.date, b.operator = date, operator
    # 日期变了 → 该单在 FIFO 队列里的位置变了 → 受影响商品重放一遍，出库单成本随之回写
    if affected:
        db.flush()
        for pid in affected:
            recompute_product(db, pid)


def create_inbound(db: Session, payload: dict, operator: str = "") -> Inbound:
    """创建入库单（含库存流水 + 财务记录 + 成本重算）。

    数量允许为 0：此时不产生库存/采购支出，只记运费/装卸费/手续费。
    - 选了 fee_for_id：并入那张同商品、有数量的入库单成本；
    - 不选：挂「待摊」，等该商品下一次有数量入库时自动并入（金额相同会提示是否跳过重复那笔）。
    数量为 0 时必须至少填一项费用。
    """
    product = db.get(Product, payload["product_id"])
    if not product:
        raise ValueError("商品不存在")
    quantity = float(payload["quantity"])
    unit = payload["unit"]
    unit_price = float(payload["unit_price"])
    date = payload["date"]
    amount = round(quantity * unit_price, 2)   # 商品金额（货款），不随金额调整变化
    adjust = round(float(payload.get("adjust_amount") or 0), 2)   # 抹零/凑整：正=多付，负=少付
    freight = round(float(payload.get("freight") or 0), 2)    # 运费（选填，计入批次成本）
    handling = round(float(payload.get("handling") or 0), 2)  # 装卸费（选填，计入批次成本）
    fee = round(float(payload.get("fee") or 0), 2)            # 转账手续费（选填，计入批次成本）
    if freight < 0 or handling < 0 or fee < 0:
        raise ValueError("运费 / 装卸费 / 手续费不能为负数")
    if quantity < 0:
        raise ValueError("数量不能为负数")
    fee_sum = round(freight + handling + fee, 2)
    if quantity <= 0 and fee_sum <= 0:
        raise ValueError("数量必须大于 0；若只想先记录运费/装卸费等费用，请填运费（可不选归属批次，等下次入库自动并入）")
    qty_base = unit_to_base(product, unit, quantity) if quantity > 0 else 0.0
    op = (payload.get("operator") or "").strip() or operator

    # 数量 0 的运费单：选批次则直接并入；不选则挂待摊（等下次同商品入库自动并入）
    target = None
    fee_for_id = payload.get("fee_for_id")
    if quantity <= 0:
        if fee_for_id not in (None, "", 0, "0"):
            target = validate_fee_target(db, product.id, fee_for_id)
    elif fee_for_id not in (None, "", 0, "0"):
        raise ValueError("只有数量为 0 的运费单才需要选择归属入库单")

    # 应付合计（表单上的「实付」）= 货款 + 金额调整 + 运费 + 装卸 + 手续费：部分付款的已付金额按它收口
    pay = inbound_pay_fields(payload, pay_due(amount, adjust, freight, handling, fee), date)
    # 关联的财务流水 / 其他收支没有「已付金额」，付款状态原样跟随单据（partial 时它们也只作标记，
    # 报表的入库口径由入库单自身按 paid_amount 计，待付款账单也只算入库单的未付余额）
    pay_link = {k: pay[k] for k in ("pay_status", "paid_at")}
    rec = Inbound(
        code=gen_inbound_code(db, date),
        product_id=product.id,
        unit=unit,
        quantity=quantity,
        quantity_base=qty_base,
        unit_price=unit_price,
        total_amount=amount,
        adjust_amount=adjust,
        freight=freight,
        handling=handling,
        fee=fee,
        fee_for_id=(target.id if target else None),
        fee_in_cost=(quantity <= 0),   # 数量 0 的运费单：待摊/并入都计入成本；历史仅开支由迁移单独处理
        supplier=(payload.get("supplier") or "").strip(),
        operator=op,
        date=date,
        remark=(payload.get("remark") or "").strip(),
        compensation=round(float(payload.get("compensation") or 0), 2),
        **pay,
    )
    db.add(rec)
    db.flush()
    if amount > 0:   # 数量为 0 的运费开支单没有采购支出，货款为 0 也不留空流水
        db.add(
            FinanceRecord(
                type="expense",
                category="采购支出",
                product_id=product.id,
                amount=amount,
                date=date,
                operator=op,
                remark=f"采购入库 {rec.code}",
                ref_type="inbound",
                ref_id=rec.id,
                **pay_link,   # 挂账状态随入库单：待付款时这笔采购支出也不进报表
            )
        )
    sync_adjust_expense(db, "inbound", rec.id, rec.code, date, op, adjust, pay_link)
    sync_inbound_fee_expenses(db, rec, product.name, pay_link)
    sync_compensation_expense(db, rec)
    pending_info: dict = {}
    if qty_base > 0:
        # 新批次吸收同商品「待摊运费」：金额相同默认跳过（可传 pending_fee_mode=add 两笔都算），
        # 金额不同则自动两笔相加。处理完再重算批次金额，挂在它名下的费用就都进去了。
        pending_info = absorb_pending_fees(
            db, rec, (payload.get("pending_fee_mode") or "").strip()
        )
        # 库存流水金额 = 货款 + 本单运卸费 + 挂靠在本单名下的运费单（重建/改单时也不会丢）
        sync_inbound_batch_movement(db, rec)
    elif target:
        # 数量 0：费用加到目标批次，重算该商品 FIFO（已卖出的会按新成本回溯）
        sync_inbound_batch_movement(db, target)
    rec._pending_fee_info = pending_info
    db.flush()
    return rec


# ---------------- 采购退货（退给供应商） ----------------
def returned_qty_of_inbound(db: Session, inbound_id: int) -> float:
    """这张入库单已经退了多少（按退货单数量汇总，正数，单位同原单）。"""
    total = db.scalar(
        select(func.coalesce(func.sum(Inbound.quantity), 0.0)).where(
            Inbound.is_return.is_(True), Inbound.return_of_id == inbound_id
        )
    ) or 0.0
    return abs(round(float(total), 6))


def create_purchase_return(db: Session, inbound_id: int, quantity: float, unit_price: float,
                           date: str, operator: str = "", remark: str = "") -> Inbound:
    """按原入库单生成一张采购退货单（退给供应商）。

    - 数量、金额记**负数**（数量按原单单位，金额 = 数量 × 退货单价）；
      退货单价可与原进价不同（次货折价），退款 = 数量 × 退货单价；
    - 库存按 **FIFO 出库**（与销售出库同一套成本口径），流水计入退货单自身；
    - 退货单 pay_status 固定 paid：钱要么供应商退给我们、要么直接冲抵应付，
      待付款账单里按「原单应付 − 该单累计退款」收口（见 payables / report）；
    - 不生成「采购支出」财务流水，也不镜像运费/补偿（原单那些已经记过）。
    """
    src = db.get(Inbound, inbound_id)
    if not src:
        raise ValueError("原入库单不存在")
    if getattr(src, "is_return", False):
        raise ValueError("退货单不能再退货")
    product = db.get(Product, src.product_id)
    if not product:
        raise ValueError("商品不存在")
    qty = round(float(quantity or 0.0), 6)
    if qty <= 0:
        raise ValueError("退货数量必须大于 0")
    price = round(float(unit_price or 0.0), 6)
    if price < 0:
        raise ValueError("退货单价不能为负数")
    remain = round(float(src.quantity or 0.0) - returned_qty_of_inbound(db, src.id), 6)
    if qty > remain + 1e-6:
        raise ValueError(f"这张入库单最多还能退 {fmt_qty(remain)}{src.unit or ''}，本次填了 {fmt_qty(qty)}{src.unit or ''}")
    if float(src.quantity_base or 0.0) <= 0:
        raise ValueError("零数量（仅记开支）的入库单没有货可退")
    qty_base = round(unit_to_base(product, src.unit, qty), 6)
    if qty_base <= 0:
        raise ValueError("退货数量换算成基础单位后为 0，请检查单位")
    refund = round(qty * price, 2)
    op = (operator or "").strip() or src.operator or ""

    rec = Inbound(
        code=gen_inbound_return_code(db, date),
        product_id=src.product_id,
        unit=src.unit,
        quantity=-qty,              # 负数：数量/金额全反向，报表按加法即净额
        quantity_base=-qty_base,
        unit_price=price,
        total_amount=-refund,
        adjust_amount=0.0,
        freight=0.0, handling=0.0, fee=0.0, compensation=0.0,
        supplier=src.supplier,
        operator=op,
        date=date,
        remark=(remark or "").strip() or f"退货 {src.code}",
        pay_status="paid",
        paid_at=date,
        is_return=True,
        return_of_id=src.id,
    )
    db.add(rec)
    db.flush()
    db.add(StockMovement(
        product_id=product.id,
        move_type="out",
        quantity_base=-qty_base,
        amount=0.0,   # 由 FIFO 重放回写成本
        ref_type="inbound",
        ref_id=rec.id,
        date=date,
        operator=op,
        remark=f"采购退货 {rec.code}（退 {src.code}，{fmt_qty(qty)}{src.unit or ''}）",
    ))
    db.flush()
    recompute_product(db, product.id)
    db.flush()
    return rec


def create_cross_purchase_return(
    db: Session,
    product_id: int,
    unit: str,
    quantity: float,
    unit_price: float,
    date: str,
    operator: str = "",
    supplier: str = "",
    remark: str = "",
    cost_unit_price: float | None = None,
) -> tuple[Inbound, float]:
    """跨批次采购退货（退次货给供应商，不绑单张入库单，支持退 100kg 等跨批累计量）。

    - 数量、金额记负数（冲减本期进货，不虚增销售收入）；
    - 若指定 cost_unit_price（手填或勾选入库批次加权算得的原购入单价），
      则锁定该笔出库流水的成本（[锁价]），不被历史 FIFO 覆盖；否则按 FIFO 结转；
    - 返回 (退货单, 实际结转的原购入成本)。
    """
    product = db.get(Product, product_id)
    if not product:
        raise ValueError("商品不存在")
    if (product.product_type or "stock") == "order":
        raise ValueError(f"「{product.name}」是订单商品（小类），请对其关联的库存商品（大类）做采购退货")
    qty = round(float(quantity or 0.0), 6)
    if qty <= 0:
        raise ValueError("退货数量必须大于 0")
    price = round(float(unit_price or 0.0), 6)
    if price < 0:
        raise ValueError("退货单价不能为负数")
    u = (unit or product.default_unit or product.base_unit or "").strip()
    if not u:
        raise ValueError("请选择单位")
    qty_base = round(unit_to_base(product, u, qty), 6)
    if qty_base <= 0:
        raise ValueError("退货数量换算成基础单位后为 0，请检查单位")
    refund = round(qty * price, 2)
    op = (operator or "").strip()

    is_locked = cost_unit_price is not None and float(cost_unit_price) >= 0
    locked_cost = round(qty * float(cost_unit_price), 2) if is_locked else 0.0
    code = gen_inbound_return_code(db, date)
    rmk = (remark or "").strip() or f"跨批采购退货 {fmt_qty(qty)}{u}"

    rec = Inbound(
        code=code,
        product_id=product.id,
        unit=u,
        quantity=-qty,
        quantity_base=-qty_base,
        unit_price=price,
        total_amount=-refund,
        adjust_amount=0.0,
        freight=0.0, handling=0.0, fee=0.0, compensation=0.0,
        supplier=(supplier or "").strip(),
        operator=op,
        date=date,
        remark=rmk[:250],
        pay_status="paid",
        paid_at=date,
        is_return=True,
        return_of_id=None,
    )
    db.add(rec)
    db.flush()
    mv = StockMovement(
        product_id=product.id,
        move_type="out",
        quantity_base=-qty_base,
        amount=locked_cost,
        cost_locked=is_locked,
        ref_type="inbound",
        ref_id=rec.id,
        date=date,
        operator=op,
        remark=(f"[锁价] 采购退货 {code}（{fmt_qty(qty)}{u}）" if is_locked else f"采购退货 {code}（{fmt_qty(qty)}{u}）")[:250],
    )
    db.add(mv)
    db.flush()
    recompute_product(db, product.id)
    db.flush()
    db.refresh(mv)
    return rec, round(float(mv.amount or 0.0), 2)


# ---------------- 出库「实收金额」口径：关联结算里哪几类由客户承担 ----------------
# 客户随货款一起付给我们的关联结算（包材 / 人工 / 快递费）：
#   实收金额 = 销售收入 + 抹零凑整 + settle_income（勾选类别的关联结算金额）
# 关联结算成本本来就已经在 total_cogs 里（毛利被它扣掉），这部分是客户代付回来的钱，
# 所以收入侧也计一笔，包材/快递才不会把毛利吃成负数。勾选哪几类由单据上的 settle_cats 记录。
# 注意：默认是「客户不承担」（DEFAULT_SETTLE_CATS 为空）——客户的到账金额就是货款，
# 包材/人工/快递费全额由我们承担、正常扣毛利；只有客户确实随货款付回时才勾选。
SETTLE_CAT_LABEL = {"material": "包材", "labor": "人工", "express": "快递费", "fee": "固定成本"}
SETTLE_CAT_ORDER = ("material", "labor", "express", "fee")
# 固定成本（人工打包费/工時/胶带这类不好量化的项目）也常由客户随货款付回（结算表里就是一行金额），
# 勾了 "fee" 就把 pack_fee_total 一起计入实收；不勾则只算关联结算行。
SETTLE_FEE_CAT = "fee"
# 默认「客户不承担」：导入路径（聚水潭/批量/一键）不带 settle_cats 时按此口径记 ——
# 客户到账的就是货款，包材/人工/快递费是我们自己的成本，不计入实收。
# 确实有「客户随货款把包材/人工/快递费付回来」的单子（如放单仓结算表里列了这些行）时，
# 在手动出库表单上勾选，或在出库单编辑弹窗里改口径。
DEFAULT_SETTLE_CATS: tuple[str, ...] = ()


def pack_settle_cat(category: str | None, name: str | None) -> str:
    """关联结算行归到「实收」的哪一类（与报表 PACK_COST_CATS 的分类口径一致）。

    人工 → labor；快递 → express；包材/耗材/包装/其他关联结算 → material。
    """
    c = (category or "").strip()
    if c == "人工":
        return "labor"
    if c == "快递":
        return "express"
    if (name or "").strip().endswith("打包"):   # 兜底：名称以「打包」结尾算人工
        return "labor"
    return "material"


def normalize_settle_cats(cats) -> list[str]:
    """把前端 / 导入传来的类别归一：去重、丢掉未知项、按固定顺序排列。

    None / 空 → 默认「客户不承担」（DEFAULT_SETTLE_CATS，空）：
    实收金额 = 货款 + 抹零凑整，包材/人工/快递费全额由我们承担、正常扣毛利。
    只有显式传了 material / labor / express / fee 才计入 settle_income（关联结算代收）。
    """
    if cats is None:
        return list(DEFAULT_SETTLE_CATS)
    if isinstance(cats, str):
        cats = cats.replace("，", ",").split(",")
    out: list[str] = []
    for x in cats:
        k = str(x or "").strip().lower()
        if k in SETTLE_CAT_LABEL and k not in out:
            out.append(k)
    return [k for k in SETTLE_CAT_ORDER if k in out]


def settle_cats_label(cats) -> str:
    """类别 key → 中文（用于提示文案 / 图表注）。"""
    return "、".join(SETTLE_CAT_LABEL[k] for k in normalize_settle_cats(cats))


def build_order(db: Session, lines, pack_lines=None, fee_total=None, auto_express: bool = True,
                allow_self_stock: bool = False, extra_pack_lines=None,
                settle_cats=None, brush: bool = False,
                express_fee: float | None = None,
                express_carrier: str | None = None,
                express_zone: str | None = None) -> dict:
    """构建出库单明细：销售行 + 关联结算行(包装材料) + 费用，并校验库存。不落库。

    成本结转按「先进先出(FIFO)」：从商品最早的入库批次依次扣减，成本 = Σ(批次单位成本 × 扣减数量)。

    auto_express=False 时不自动结算快递费（手动出库时用户在预览里删掉「快递费」行即为不结算），
    其余批量导入/聚水潭等流程不传该参数，保持「按整单毛重自动计快递费」的原行为。

    express_carrier：用哪家快递公司的计费规则（快递费规则页配置的 id 或名称）。
    不传 = 用规则页的「默认快递」。express_zone：区域阶梯模式的目的区域（区域名或省份名），
    不传 = 该规则第一个区域（通常是普通地区）。

    allow_self_stock（手动出库）：销售行直接选的就是「库存商品（大类）」时，扣它自己的库存。
    导入路径必须保持 False —— 平台商品名误指到大类时应当报错，而不是悄悄扣大类的库存改账。

    extra_pack_lines：手动挑选的关联出库物品，**追加**在自动带出的结算项后面（不替换），
    返回的 pack_lines 里带 manual=True 让前端标「手动」。预览与提交用同一套算法，
    这样手动行的成本也能在预览时按 FIFO 算准，而不是前端按均价估。

    settle_cats：客户承担的关联结算类别（material 包材 / labor 人工 / express 快递费）；
    勾选类别的金额合计 = settle_income，计入「实收金额」与报表收入（成本不变）。

    brush=True（放单仓刷单，见 app/brush.py）：本仓不出货、不结转任何成本，只留销售行 ——
    不算商品成本(FIFO)、不生成包材/人工/快递这些关联结算行、不产生库存流水、不算打包费。
    该单成本另算：快递+包装固定费(手填) + 刷单成本，落在出库单的 brush_fee / brush_cost 上。
    """
    if brush:
        pack_lines = []
        extra_pack_lines = []
        fee_total = 0.0
        auto_express = False
    pack_lines = pack_lines or []
    sale_rows, pack_rows, warnings = [], [], []
    total_amount = total_cogs = 0.0
    express_weight = 0.0  # 整单毛重(kg)，用于自动计算快递费
    # 商品资料上绑定的快递公司（订单商品优先，其次它扣减的库存大类）：
    # 出库单没显式指定 express_carrier 时按它计费；整单取第一个「不包邮且绑了公司」的行。
    carrier_hint = ""
    # FIFO 批次缓存：{库存商品id: (剩余批次deque, 兜底成本)}；同单内对同一商品的多行按顺序依次扣减
    fifo_cache: dict[int, tuple] = {}

    def _fifo_cogs(target: Product, qty: float, latest: bool = False) -> float:
        if target.id not in fifo_cache:
            fifo_cache[target.id] = fifo_state(db, target.id)
        layers, base = fifo_cache[target.id]
        take = fifo_take_latest if latest else fifo_take
        return take(layers, base, qty, target.unit_cost or 0.0)

    for ln in lines:
        if hasattr(ln, "product_id"):  # Pydantic 对象
            pid, unit, quantity = ln.product_id, ln.unit, ln.quantity
            price = float(ln.price or 0)
            fee = ln.pack_fee
            spec = getattr(ln, "spec", "") or ""
            ov_sp = getattr(ln, "stock_product_id", None)
            ov_mult = getattr(ln, "multiplier", 1.0)
            gross = getattr(ln, "gross_sales", None)
            latest = bool(getattr(ln, "latest_batch", False))
            locked_cogs = getattr(ln, "locked_cogs", None)
        else:  # dict（批量导入）
            pid, unit, quantity = ln["product_id"], ln["unit"], ln["quantity"]
            price = float(ln.get("price", 0) or 0)
            fee = ln.get("pack_fee")
            spec = ln.get("spec", "") or ""
            ov_sp = ln.get("stock_product_id")
            ov_mult = ln.get("multiplier", 1.0)
            gross = ln.get("gross_sales")
            latest = bool(ln.get("latest_batch", False))
            locked_cogs = ln.get("locked_cogs")
        p = db.get(Product, pid)
        if not p:
            raise ValueError("商品不存在")
        if quantity <= 0:
            raise ValueError(f"「{p.name}」数量必须大于 0")
        # 规格：聚水潭导入会带外部商品名（jst_spec_label），其余（手动单/京东POP/货款回收/刷单）没有 →
        # 回退用商品维护的「规格说明」，规格说明也没填就用商品名（商品名本身就是规格描述）。
        # 不回退到商品名的话，京东POP 等没填规格说明的商品会整批落进报表的「未标规格」。
        if not spec:
            spec = (p.spec or "").strip() or (p.name or "").strip()
        qty_base = unit_to_base(p, unit, quantity)
        amount = round(quantity * price, 2)
        # 扣点前销售金额（原始金额）：导入扣点单传入；否则等于实际销售金额
        gross_sales = round(float(gross), 2) if gross and float(gross) > 0 else amount
        if brush:
            # 刷单（放单仓）：本仓不出货、不计商品成本 —— 只留一条销售行，
            # 不解析扣减目标（不扣库存、不做库存大类关联校验），成本口径见 app/brush.py
            sale_rows.append({
                "product_id": p.id, "product_name": p.name, "base_unit": p.base_unit,
                "unit": unit, "quantity": quantity, "quantity_base": qty_base,
                "stock_product_id": p.id, "stock_product_name": p.name,
                "deduction_base": 0.0, "deductions": [], "is_dropship": False,
                "free_shipping": True, "no_stock": True,
                "unit_price": price, "amount": amount, "cogs": 0.0, "pack_fee": 0.0,
                "gross_sales": gross_sales, "line_type": "sale", "spec": spec,
            })
            total_amount += amount
            continue
        # 扣减目标：一单多货规则如指定库存大类则按其扣减；否则按商品自身的扣减方案
        # （配了多套方案时按「最近一次采购入库」自动选一套，见 deduction_scheme）；
        # 订单商品未关联库存大类 = 代发：不扣任何库存，只记代发数量与代发成本。
        deds, scheme_name = _deduction_plan(db, p, qty_base, ov_sp, ov_mult)
        if not deds and (p.product_type or "stock") == "stock":
            if allow_self_stock:
                # 手动出库直接选了库存商品（大类）：就扣它自己的库存（本来就是它的货）
                deds, scheme_name = [(p, qty_base)], ""
            else:
                # 导入路径：库存大类没有「关联结算清单」（关联属于订单小类）时报错，
                # 不做「兜底扣大类自身库存」—— 那属于默默改账，会让用户以为平台商品已正确关联。
                raise ValueError(
                    f"商品「{p.name}」是库存大类、没有关联结算清单，未扣减库存："
                    f"请先在「关联结算」新增对应的订单商品（小类）并关联该库存大类"
                    f"（或在「关联明细」把平台商品名指到该小类）后重新导入"
                )
        is_dropship = not deds
        # 包邮：商品自身勾了「包邮」，或其扣减的任一库存大类勾了「包邮」→ 该行不计入计费毛重。
        # 整单全是包邮商品时 express_weight 为 0，不会生成「快递费(自动)」行；混合单只为不包邮的部分计运费。
        line_free = bool(getattr(p, "free_shipping", False)) or any(
            bool(getattr(sp, "free_shipping", False)) for sp, _ in deds
        )
        ded_info: list[dict] = []
        if is_dropship:
            # 代发：商品由别人发出，本仓不扣库存；代发成本按商品「参考成本（每基础单位）」计（未填则 0，并给出提示）。
            # 快递费：代发商品若填了「单件净重」（weight_kg），仍按净重结算快递费（有的代发只包货不包邮）；
            # 没填净重就不计（视为代发方包邮）。
            if not line_free:
                express_weight += line_weight_kg(p, qty_base)
                if not carrier_hint:
                    carrier_hint = (getattr(p, "express_carrier", "") or "").strip()
            cogs = round(qty_base * (p.unit_cost or 0.0), 2)
            if not (p.unit_cost or 0.0):
                warnings.append(f"「{p.name}」是代发商品（未关联库存大类）但没填「参考成本」，代发成本按 0 计")
        else:
            # 订单商品可关联多个库存商品：成本与净重按各扣减项分别结转后累加。
            # 净重优先由「扣减库存量」推导（如 七彩花生2斤 → 扣 1kg 库存 → 净重 1kg）；
            # 推导不出（0）时回退扣减目标自身的净重；全部推导不出再用当前销售商品填的净重。
            line_net_kg = 0.0
            cogs = 0.0
            for sp, ded_qty in deds:
                kg = deduction_net_weight_kg(sp, ded_qty)
                if kg <= 0:
                    kg = line_weight_kg(sp, ded_qty)
                line_net_kg += kg
                c = _fifo_cogs(sp, ded_qty, latest)
                cogs += c
                ded_info.append({
                    "product_id": sp.id, "product_name": sp.name, "base_unit": sp.base_unit,
                    "deduction_base": ded_qty, "cogs": c,
                })
            if line_net_kg <= 0:
                line_net_kg = line_weight_kg(p, qty_base)
            if not line_free:
                express_weight += line_net_kg
                if not carrier_hint:
                    # 订单商品本身绑的公司优先，没绑就看它扣减的库存大类
                    carrier_hint = ((getattr(p, "express_carrier", "") or "").strip()
                                    or next(((getattr(sp, "express_carrier", "") or "").strip()
                                             for sp, _ in deds
                                             if (getattr(sp, "express_carrier", "") or "").strip()), ""))
            cogs = round(cogs, 2)
        if locked_cogs is not None and float(locked_cogs) >= 0:
            cogs = round(float(locked_cogs), 2)
            if len(ded_info) == 1:
                ded_info[0]["cogs"] = cogs
        if fee is None:
            fee = p.pack_fee
        sale_rows.append(
            {
                "product_id": p.id, "product_name": p.name, "base_unit": p.base_unit,
                "unit": unit, "quantity": quantity, "quantity_base": qty_base,
                # 首个扣减项（兼容旧字段与展示）；deductions 为全部扣减项（多关联）
                "stock_product_id": deds[0][0].id if deds else p.id,
                "stock_product_name": deds[0][0].name if deds else p.name,
                "deduction_base": deds[0][1] if deds else 0.0,
                "deductions": ded_info, "is_dropship": is_dropship, "free_shipping": line_free,
                # 本次采用的扣减方案名（配了多方案时才有值，如「四合一蔬菜」），供预览/核对用
                "scheme_name": scheme_name if not is_dropship else "",
                "unit_price": price, "amount": amount, "cogs": cogs, "pack_fee": fee, "gross_sales": gross_sales,
                "line_type": "sale", "spec": spec,
                # 指定批次/锁价：货款回收可按最新批次或用户指定的实际购入价锁定成本
                "cost_locked": bool(latest or (locked_cogs is not None and float(locked_cogs) >= 0)),
                "price_locked": bool(locked_cogs is not None and float(locked_cogs) >= 0),
            }
        )
        total_amount += amount
        total_cogs += cogs

    pack_specs = list(pack_lines)
    if not pack_specs and not brush:   # 刷单不生成任何关联结算行（包材/人工/快递）
        agg: dict[tuple[int, int], dict] = {}
        labor_agg: dict[int, float] = {}
        for ln in lines:
            if hasattr(ln, "product_id"):  # Pydantic 对象
                pid, quantity = ln.product_id, ln.quantity
            else:  # dict（批量导入）
                pid, quantity = ln["product_id"], ln["quantity"]
            p = db.get(Product, pid)
            if not p:
                continue
            for item in (p.pack_items or []):
                mid = item["product_id"]
                # 关联结算按「单」计：每销售 1 单消耗一次包材/人工。
                # 如 6单「佛手柑中果2个」→ 6个纸箱、6次人工；数量以销售行 quantity（单）为倍数。
                q = float(item.get("quantity", 1)) * float(quantity)
                d = agg.setdefault(
                    (pid, mid),
                    {"quantity": 0.0, "unit": item.get("unit", "个"), "sale_product_id": pid},
                )
                d["quantity"] += q
            # 关联结算(订单商品)自带的按单人工打包：默认以「单」为单位，统计名「关联结算名+打包」
            if p.product_type == "order" and float(getattr(p, "labor_cost", 0.0) or 0.0) > 0:
                labor_agg[pid] = labor_agg.get(pid, 0.0) + float(quantity)
        pack_specs = [
            {
                "product_id": mid,
                "unit": d["unit"],
                "quantity": d["quantity"],
                "sale_product_id": d["sale_product_id"],
            }
            for (pid, mid), d in agg.items()
        ]
        for pid, lqty in labor_agg.items():
            p = db.get(Product, pid)
            rate = float(getattr(p, "labor_cost", 0.0) or 0.0) if p else 0.0
            if rate > 0 and lqty > 0:
                pack_specs.append({
                    "product_id": pid,
                    "unit": "单",
                    "quantity": lqty,
                    "sale_product_id": pid,
                    "is_labor": True,
                    "cogs": round(rate * lqty, 2),
                })

    # 手动挑选的关联出库物品：追加在自动带出的后面（不替换），标 manual 供前端显示「手动」
    for extra in (extra_pack_lines or []):
        item = dict(extra) if isinstance(extra, dict) else extra.model_dump()
        item["manual"] = True
        pack_specs.append(item)

    for spec in pack_specs:
        m = db.get(Product, spec["product_id"])
        if not m:
            raise ValueError(f"关联商品ID {spec['product_id']} 不存在")
        is_inline_labor = bool(spec.get("is_labor") and m.product_type == "order")
        if is_inline_labor:
            qty_base = float(spec["quantity"])
            if spec.get("cogs") is not None:
                cogs = round(float(spec["cogs"]), 2)
            else:
                cogs = round(float(getattr(m, "labor_cost", 0.0) or 0.0) * qty_base, 2)
            unit_price = round(cogs / qty_base, 6) if qty_base else 0.0
            disp_name = m.name if (m.name or "").endswith("打包") else f"{m.name}打包"
            pack_rows.append(
                {
                    "product_id": m.id, "product_name": disp_name, "base_unit": "单",
                    "unit": spec.get("unit") or "单", "quantity": spec["quantity"], "quantity_base": qty_base,
                    "unit_price": unit_price, "amount": cogs, "cogs": cogs, "pack_fee": 0,
                    "line_type": "pack",
                    "sale_product_id": spec.get("sale_product_id") or m.id,
                    "is_labor": True,
                    "is_inline_labor": True,
                    "manual": bool(spec.get("manual")),
                    "settle_cat": "labor",
                }
            )
            total_cogs += cogs
            continue
        qty_base = unit_to_base(m, spec["unit"], spec["quantity"])
        # 关联材料成本：优先用显式指定成本（人工行），否则库存平均成本，未入库时用参考成本
        if spec.get("cogs") is not None:
            cogs = round(float(spec["cogs"]), 2)
            unit_price = round(cogs / spec["quantity"], 4) if spec["quantity"] else 0.0
        else:
            # 关联材料成本：按先进先出结转；无批次时回退参考成本。
            # unit_price 与显式成本行口径一致，均按「每展示单位」给出，供前端直接展示与重算。
            cogs = round(_fifo_cogs(m, qty_base), 2)
            unit_price = round(cogs / spec["quantity"], 6) if spec["quantity"] else 0.0
        pack_rows.append(
            {
                "product_id": m.id, "product_name": m.name, "base_unit": m.base_unit,
                "unit": spec["unit"], "quantity": spec["quantity"], "quantity_base": qty_base,
                "unit_price": unit_price, "amount": cogs, "cogs": cogs, "pack_fee": 0,
                "line_type": "pack",
                "sale_product_id": spec.get("sale_product_id"),
                "is_labor": bool(m.category == "人工" or (m.name or "").strip().endswith("打包")),
                "is_inline_labor": False,
                "manual": bool(spec.get("manual")),   # 手动挑选的关联物品（前端标「手动」、重新预览时继续带上）
                # 归属「实收」的类别（客户承担的那部分要计入实收金额）：包材 / 人工 / 快递费
                "settle_cat": pack_settle_cat(m.category, m.name),
            }
        )
        total_cogs += cogs

    # 快递费自动结算：整单净重(商品净重累加) + 每单箱体 0.1kg，按「每kg快递费单价」计算，作为一项「快递」分类成本
    # auto_express=False（手动出库并在预览里删掉了「快递费」行）时不再自动追加
    if auto_express and express_weight > 0:
        total_weight = round(express_weight + EXPRESS_BOX_WEIGHT_KG, 3)
        # 快递公司优先级：出库单显式指定（关联结算里选的）> 商品资料绑定的 > 默认快递
        carrier = express_carrier_cfg(None, (express_carrier or "").strip() or carrier_hint)
        zone_cfg = _resolve_express_zone(carrier, express_zone) if carrier.get("mode") == "zone" else None
        auto_fee = compute_express_fee(total_weight, carrier, zone=(express_zone or None))
        # 手动改过快递费（自动算的不对）：按用户手填的金额记，单位成本=该金额（数量固定 1 单）
        fee_used = round(float(express_fee), 2) if express_fee is not None else auto_fee
        if fee_used > 0:
            ep = get_or_create_express_product(db)
            pack_rows.append(
                {
                    "product_id": ep.id, "product_name": ep.name, "base_unit": ep.base_unit,
                    "unit": "单", "quantity": 1, "quantity_base": 1,
                    "unit_price": fee_used, "amount": fee_used, "cogs": fee_used,
                    "pack_fee": 0, "line_type": "pack", "sale_product_id": None,
                    "express_weight": total_weight, "manual": False,
                    # 这一单用的是哪家快递公司的规则（前端提示/核对用）
                    "express_carrier": carrier.get("name") or "",
                    "express_carrier_id": carrier.get("id") or "",
                    "express_zone": (zone_cfg or {}).get("name") or "",
                    "spec": f"{total_weight:.3f}kg",
                    # 自动算出来的建议值：前端「恢复自动」时展示/核对用
                    "auto_express_fee": auto_fee,
                    "settle_cat": pack_settle_cat(ep.category, ep.name),
                }
            )
            total_cogs += fee_used

    if fee_total is not None:
        total_fee = round(float(fee_total), 2)
    else:
        total_fee = round(sum(r["pack_fee"] for r in sale_rows), 2)

    # 库存预警（允许继续，仅提示；服务型商品如 人工/快递 不校验库存）；
    # 订单商品关联多个库存商品时，逐个扣减目标分别提示。
    for r in sale_rows + pack_rows:
        if r["line_type"] == "sale":
            if r.get("is_dropship"):
                continue   # 代发不扣库存，无需预警
            checks = [(d["product_id"], d["deduction_base"], d.get("product_name") or "") for d in (r.get("deductions") or [])]
        else:
            if r.get("is_inline_labor"):
                continue   # 订单商品自带的按单人工打包：服务型工作量，不校验库存
            checks = [(r["product_id"], r["quantity_base"], "")]
        for pid, need, sp_name in checks:
            p = db.get(Product, pid)
            if not p or p.category in ("人工", "快递"):
                continue
            if need > p.stock + 1e-6:
                label = r["product_name"] if not sp_name else f"{r['product_name']}（扣{fmt_qty(need)} {sp_name}）"
                warnings.append(f"「{label}」库存不足：需 {fmt_qty(need)} {p.base_unit}，现有 {fmt_qty(p.stock)} {p.base_unit}")

    # 客户承担的关联结算（包材/人工/快递费）：计入「实收金额」与报表收入，成本不受影响
    settle_kinds = normalize_settle_cats(settle_cats)
    settle_income = round(sum(r["cogs"] for r in pack_rows if r["settle_cat"] in settle_kinds), 2)
    # 固定成本（工时/胶带这类按金额记的）也由客户承担时，一并计入实收（它本身是期间费用，两边相抵）
    if SETTLE_FEE_CAT in settle_kinds:
        settle_income = round(settle_income + round(total_fee, 2), 2)

    return {
        "sale_lines": sale_rows,
        "pack_lines": pack_rows,
        "is_brush": brush,   # 刷单单：成本=快递+包装固定费+刷单成本（不走本函数）
        "total_amount": round(total_amount, 2),
        "total_cogs": round(total_cogs, 2),
        "total_fee": round(total_fee, 2),
        # 关联结算合计（包材 + 人工 + 自动快递费）：芳谊放单仓「快递+包装固定费」的自动值口径
        "pack_cogs": round(sum(r["cogs"] for r in pack_rows), 2),
        # 客户代收的关联结算（实收 = 销售收入 + 这笔）：口径见文件上方 SETTLE_CAT_*
        "settle_income": settle_income,
        "settle_cats": ",".join(settle_kinds),
        "gross_profit": round(total_amount + settle_income - total_cogs, 2),
        "net_profit": round(total_amount + settle_income - total_cogs - total_fee, 2),
        "warnings": warnings,
    }


SETTLE_INCOME_CAT = "关联结算代收"   # 客户随货款一起付的包材/人工/快递费（实收口径的流水类别）


def sync_settle_income_record(db: Session, rec: Outbound, date: str, op: str, pay: dict) -> None:
    """把「客户代收的关联结算」（rec.settle_income）登记/更新成一条收入流水。

    金额 = 包材/人工/快递费里客户承担的那部分，收付款状态随出库单（待付款时也不进报表）；
    客户不承担（金额 0）时把这条流水删掉。编辑出库单改了实收口径后调用它保持账实一致。
    """
    amount = round(float(getattr(rec, "settle_income", 0.0) or 0.0), 2)
    rows = list(db.execute(
        select(FinanceRecord).where(
            FinanceRecord.ref_type == "outbound", FinanceRecord.ref_id == rec.id,
            FinanceRecord.category == SETTLE_INCOME_CAT,
        )
    ).scalars())
    if amount <= 0:
        for f in rows:
            db.delete(f)
        return
    if rows:
        f = rows[0]
        f.amount, f.date, f.operator = amount, date, op
        f.pay_status, f.paid_at = pay["pay_status"], pay["paid_at"]
        f.remark = f"关联结算代收 {rec.code}"
        for extra in rows[1:]:
            db.delete(extra)
        return
    db.add(FinanceRecord(
        type="income", category=SETTLE_INCOME_CAT, product_id=None,
        amount=amount, date=date, operator=op,
        remark=f"关联结算代收 {rec.code}", ref_type="outbound", ref_id=rec.id,
        **pay,   # 挂账状态随出库单
    ))


def create_outbound(db: Session, payload: dict, operator: str = "", import_group: str = "",
                    defer_recompute: bool = False, affected_out: list | None = None,
                    allow_self_stock: bool = False) -> tuple[Outbound, list]:
    """创建出库/销售单（含明细、库存流水、财务记录、成本重算）。返回 (单, 预警)。

    import_group：批量导入批次号，空表示手动单条。
    defer_recompute=True 时不在本单内重算商品成本，而是把受影响的商品 id 追加到 affected_out，
    由调用方（批量导入）在整批写完后统一重算一次 —— 避免每单都全量重放流水。
    allow_self_stock：手动出库直接选了库存大类时扣它自己的库存（导入路径保持 False，见 build_order）。
    """
    lines = payload["lines"]
    # 芳谊放单仓刷单结算（口径见 app/brush.py）：刷单单不出货、不计任何库存/成本，
    # 成本 = 快递+包装固定费(手填) + 刷单成本 —— 见下方 brush_fee / brush_cost 两列。
    brush = is_brush_warehouse(payload.get("warehouse"))
    order = build_order(
        db, lines, payload.get("pack_lines"), payload.get("pack_fee_total"),
        payload.get("auto_express", True),   # 手动出库可关掉自动快递费；批量导入等默认开
        allow_self_stock,
        # 客户承担的关联结算类别（包材/人工/快递费）：手动单由表单开关传，
        # 导入路径不传 → 默认「客户不承担」（见 normalize_settle_cats）
        settle_cats=payload.get("settle_cats"),
        # 手动改过的快递费（不填=按整单毛重自动算）
        express_fee=payload.get("express_fee"),
        # 用哪家快递公司的规则计费（不填=默认快递）
        express_carrier=payload.get("express_carrier"),
        express_zone=payload.get("express_zone"),
        brush=brush,
    )
    op = (payload.get("operator") or "").strip() or operator
    date = payload["date"]
    adjust = round(float(payload.get("adjust_amount") or 0), 2)   # 抹零/凑整：正=加收，负=抹零
    pay = pay_fields(payload, date)
    # 刷单单没有系统自动的固定费（既不出货也没什么自动成本）→ brush_auto_fee 恒为 0，
    # 于是 brush_adjust = 快递+包装固定费(手填) + 刷单成本，正好是该单全部成本。
    brush_auto_fee = 0.0
    rec = Outbound(
        code=gen_outbound_code(db, date),
        import_group=import_group,
        # 平台订单号（京东 POP）：定时导入按它去重、取消时按它找原单红冲
        external_no=(payload.get("external_no") or "").strip(),
        pack_rule_id=payload.get("pack_rule_id"),
        pack_rule_name=(payload.get("pack_rule_name") or "").strip(),
        customer=(payload.get("customer") or "").strip(),
        operator=op,
        date=date,
        remark=(payload.get("remark") or "").strip(),
        total_amount=order["total_amount"],
        adjust_amount=adjust,
        total_cogs=order["total_cogs"],
        total_fee=order["total_fee"],
        # 客户代收的关联结算（包材/人工/快递费）：实收 = 销售收入 + 调整 + 这笔
        settle_income=order["settle_income"],
        settle_cats=order["settle_cats"],
        brush_cost=round(float(payload.get("brush_cost") or 0), 2) if brush else 0.0,
        brush_fee=round(float(payload.get("brush_fee") or 0), 2) if brush else 0.0,
        brush_auto_fee=brush_auto_fee,
        **pay,
    )
    db.add(rec)
    db.flush()

    affected = set()
    for r in order["sale_lines"] + order["pack_lines"]:
        is_sale = r["line_type"] == "sale"
        dropship = bool(is_sale and r.get("is_dropship"))
        # no_stock：刷单单（本仓不出货也不耗包材，只进台账）→ 不产生任何库存流水
        no_stock = bool(r.get("no_stock"))
        line = OutboundLine(
            outbound_id=rec.id,
            product_id=r["product_id"],
            line_type=r["line_type"],
            sale_product_id=r.get("sale_product_id"),  # pack 行所属销售商品（组合统计用）
            spec=r.get("spec", ""),  # 销售行规格来源
            unit=r["unit"],
            quantity=r["quantity"],
            quantity_base=r["quantity_base"],
            unit_price=r["unit_price"],
            amount=r["amount"],
            cogs=r["cogs"],
            gross_sales=r.get("gross_sales", 0) or 0,
            pack_fee=r["pack_fee"],
            is_labor=bool(not is_sale and r.get("is_inline_labor")),
            is_dropship=dropship,
        )
        db.add(line)
        db.flush()   # 取行 id：订单商品关联多个库存商品时，一行明细对应多条库存流水
        if not dropship and not no_stock:   # 代发/刷单：本仓不出货，不产生库存流水（否则会把库存扣成负数）
            if is_sale:
                # 库存流水扣在库存商品（大类）上：订单商品关联多个则逐个扣减，每条流水回指本行
                deds = r.get("deductions") or []
                if deds:
                    move_items = [(d["product_id"], -d["deduction_base"], d["cogs"]) for d in deds]
                else:
                    move_items = [(r["stock_product_id"], -r["deduction_base"], r["cogs"])]
                for move_pid, move_qty, move_amount in move_items:
                    db.add(
                        StockMovement(
                            product_id=move_pid,
                            move_type="out",
                            quantity_base=move_qty,
                            amount=move_amount,
                            ref_type="outbound",
                            ref_id=rec.id,
                            line_id=line.id,
                            # 指定批次/锁价（货款回收）：带「[锁价]」则锁定用户指定的实际购入成本
                            cost_locked=bool(r.get("cost_locked")),
                            date=date,
                            operator=op,
                            remark=(f"[锁价] 销售 {rec.code}" if r.get("price_locked") else f"销售 {rec.code}"),
                        )
                    )
                    affected.add(move_pid)
            else:
                # 人工 / 快递等服务类（含关联结算自带的按单人工打包）记为正向工作量（不扣库存）；包材等仍为负向包装消耗
                pack_p = db.get(Product, r["product_id"])
                is_inline_lab = bool(r.get("is_inline_labor"))
                is_service = bool(is_inline_lab or (pack_p and pack_p.category in ("人工", "快递")))
                move_qty = r["quantity_base"] if is_service else -r["quantity_base"]
                move_type = "work" if is_service else "pack_out"
                db.add(
                    StockMovement(
                        product_id=r["product_id"],
                        move_type=move_type,
                        quantity_base=move_qty,
                        amount=r["cogs"],
                        ref_type="outbound",
                        ref_id=rec.id,
                        line_id=line.id,
                        date=date,
                        operator=op,
                        remark=(f"人工打包 {rec.code}" if is_inline_lab else f"包装消耗 {rec.code}"),
                    )
                )
                affected.add(r["product_id"])
        affected.add(r["product_id"])
        if is_sale and r["amount"] > 0:
            db.add(
                FinanceRecord(
                    type="income", category="销售收入", product_id=r["product_id"],
                    amount=r["amount"], date=date, operator=op,
                    remark=f"销售 {rec.code}", ref_type="outbound", ref_id=rec.id,
                    **pay,   # 挂账状态随出库单
                )
            )
    if order["total_fee"] > 0:
        # 固定费用默认记「人工打包费」；货款回收等场景可传 fee_category 改成更贴切的类别
        fee_cat = (payload.get("fee_category") or "").strip()
        db.add(
            FinanceRecord(
                type="expense", category=fee_cat or "人工打包费", product_id=None,
                amount=order["total_fee"], date=date, operator=op,
                remark=f"{fee_cat or '打包费'} {rec.code}", ref_type="outbound", ref_id=rec.id,
                **pay,   # 挂账状态随出库单
            )
        )
    sync_adjust_expense(db, "outbound", rec.id, rec.code, date, op, adjust, pay)
    # 客户代收的关联结算（包材/人工/快递费）也记一条收入流水，与「实收金额」口径一致
    sync_settle_income_record(db, rec, date, op, pay)
    # 代发商品（未关联库存大类）：成本自动登记成「待付款 → 代发」的应付账单，按商品 × 规格列明细
    sync_dropship_bills(db, rec, order["sale_lines"])
    if defer_recompute:
        if affected_out is not None:
            affected_out.extend(affected)
    else:
        for pid in affected:
            recompute_product(db, pid)
    db.flush()
    return rec, order["warnings"]


# ---------------- 销售退货（红冲） ----------------
"""退回的货怎么记账（口径）：

 原来的做法是把退回的货当「入库」再记一次 —— 库存是对的，但账会错：
 进 100kg@6（成本 600）→ 卖 100kg@8（收入 800、成本 600、毛利 200）→ 退 20kg：
  · 当「入库」记 → 本期进货虚增 ¥120，收入还是 800、成本还是 600，毛利虚高；
  · 正确口径是「销售退货（红冲）」→ 收入 −160、成本 −120（按原单 FIFO 结转成本回补）、
    库存 +20kg（成本 ¥120）→ 净收入 640、净成本 480、毛利 160，与实际一致。

落库方式：复用 outbounds / outbound_lines（is_return=True），数量、金额、成本全记**负数**，
库存流水记**正数入库**（金额 = 原单结转成本），报表的收入/成本/商品明细因此天然按加法净额，
不用在报表里到处加减项。退货单不生成财务流水、包材/人工/快递结算、代发账单。
"""


def returned_qty_by_line(db: Session, line_ids: list[int]) -> dict[int, float]:
    """这几条原销售行已经退了多少（按退货行的 src_line_id 汇总，单位为原行的单位）。"""
    if not line_ids:
        return {}
    rows = db.execute(
        select(OutboundLine.src_line_id, func.coalesce(func.sum(OutboundLine.quantity), 0.0))
        .join(Outbound, Outbound.id == OutboundLine.outbound_id)
        .where(OutboundLine.src_line_id.in_(line_ids), Outbound.is_return.is_(True))
        .group_by(OutboundLine.src_line_id)
    ).all()
    # 退货行的 quantity 是负数，取绝对值就是已退数量
    return {int(lid): abs(float(q or 0.0)) for lid, q in rows if lid}


def create_sales_return(db: Session, outbound_id: int, items: list[dict], date: str,
                        operator: str = "", remark: str = "") -> Outbound:
    """按原出库单生成一张销售退货单（红冲）。

    items = [{"line_id": 原销售行 id, "quantity": 退货数量（按原行的单位）}, ...]
    - 累计退货数量不能超过原行数量（已退多少看 returned_qty_by_line）；
    - 收入/成本按原行等比例冲减；成本取原行**当时 FIFO 结转的成本**（不是当前进价），
      退回的货按该成本重新入库存（FIFO 新批次），之后出库仍按这个成本结转；
    - 原行关联多个库存商品（多扣减）时，按各扣减流水的比例分别回补；
    - 代发/刷单这类没有库存流水的行：只冲收入与成本，不回补库存。
    """
    src = db.get(Outbound, outbound_id)
    if not src:
        raise ValueError("原出库单不存在")
    if getattr(src, "is_return", False):
        raise ValueError("退货单不能再退货")
    sale_lines = {l.id: l for l in src.lines if l.line_type == "sale"}
    if not sale_lines:
        raise ValueError("该出库单没有可退货的销售行")

    done = returned_qty_by_line(db, list(sale_lines))
    moves_by_line: dict[int, list] = {}
    for m in db.execute(
        select(StockMovement)
        .where(StockMovement.ref_type == "outbound", StockMovement.ref_id == outbound_id)
        .order_by(StockMovement.id)
    ).scalars():
        if m.line_id:
            moves_by_line.setdefault(m.line_id, []).append(m)

    merged_qty: dict[int, float] = {}
    for it in items or []:
        lid = int((it or {}).get("line_id") or 0)
        qty = round(float((it or {}).get("quantity") or 0.0), 6)
        if qty <= 0:
            continue
        if lid not in sale_lines:
            raise ValueError("退货行不属于这张出库单")
        merged_qty[lid] = round(merged_qty.get(lid, 0.0) + qty, 6)

    plan: list[tuple] = []   # (原行, 退货数量, 基础数量, 退货金额, 退货成本, [(库存商品id, 回补基础数量, 回补成本)])
    for lid, qty in merged_qty.items():
        line = sale_lines[lid]
        name = line.product.name if line.product else str(line.product_id)
        remain = round(float(line.quantity or 0.0) - done.get(lid, 0.0), 6)
        if qty > remain + 1e-6:
            raise ValueError(
                f"「{name}」最多还能退 {fmt_qty(remain)}{line.unit or ''}，"
                f"本次填了 {fmt_qty(qty)}{line.unit or ''}"
            )
        ratio = (qty / float(line.quantity)) if float(line.quantity or 0) else 0.0
        qty_base = round(float(line.quantity_base or 0.0) * ratio, 6)
        amount = round(float(line.amount or 0.0) * ratio, 2)
        cogs = round(float(line.cogs or 0.0) * ratio, 2)
        back = [
            (m.product_id, round(abs(float(m.quantity_base or 0.0)) * ratio, 6),
             round(float(m.amount or 0.0) * ratio, 2))
            for m in moves_by_line.get(lid, [])
        ]
        plan.append((line, qty, qty_base, amount, cogs, back))
    if not plan:
        raise ValueError("请填写要退货的数量")

    total_amount = round(sum(p[3] for p in plan), 2)
    total_cogs = round(sum(p[4] for p in plan), 2)
    op = (operator or "").strip() or src.operator or ""
    rec = Outbound(
        code=gen_return_code(db, date),
        import_group="",
        customer=src.customer,
        operator=op,
        date=date,
        remark=(remark or "").strip() or f"退货 {src.code}",
        total_amount=-total_amount,     # 红冲：收入记负数
        adjust_amount=0.0,
        total_cogs=-total_cogs,         # 红冲：成本记负数
        total_fee=0.0,
        settle_income=0.0,
        settle_cats="",
        brush_cost=0.0, brush_fee=0.0, brush_auto_fee=0.0,
        is_return=True,
        return_of_id=src.id,
        # 退货不是应收：钱要么退给客户（现金/转账），要么冲抵下次货款，账已在红冲里体现
        pay_status="paid",
        paid_at=date,
    )
    db.add(rec)
    db.flush()

    affected: set[int] = set()
    for line, qty, qty_base, amount, cogs, back in plan:
        row = OutboundLine(
            outbound_id=rec.id,
            product_id=line.product_id,
            line_type="sale",
            spec=line.spec or "",
            unit=line.unit,
            quantity=-qty,                 # 负数：数量/金额/成本全反向
            quantity_base=-qty_base,
            unit_price=line.unit_price or 0.0,
            amount=-amount,
            cogs=-cogs,
            gross_sales=-amount,
            pack_fee=0.0,
            is_dropship=bool(getattr(line, "is_dropship", False)),
            src_line_id=line.id,
        )
        db.add(row)
        db.flush()
        # 退回的货按原单结转成本重新入库（正数流水，金额 = 回补成本 → FIFO 新批次单价即原成本）
        for pid, base_qty, base_amount in back:
            if base_qty <= 0:
                continue
            db.add(StockMovement(
                product_id=pid,
                move_type="in",
                quantity_base=base_qty,
                amount=base_amount,
                ref_type="outbound",
                ref_id=rec.id,
                line_id=row.id,
                date=date,
                operator=op,
                remark=f"销售退货 {rec.code}",
            ))
            affected.add(pid)
    for pid in affected:
        recompute_product(db, pid)
    db.flush()
    return rec
