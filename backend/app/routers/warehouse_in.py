"""入仓：按「袋」采购的备货商品（半加工等）入仓台账。

口径：
- 入仓品资料：名称 / 类目 / SKU / 69码 / 箱规 / 采购价(元/袋，即给「我」的收入单价) / 运费(元/袋) /
  固定成本(元/袋：每袋打包费、难量化的包材或额外费用)，
  并关联一个「库存商品(大类)」+ 每袋净重（库存管理的基础单位，通常克），用于成本核算。
- 入仓记录：收入 = 数量 × 采购价；商品成本 = 数量 × 每袋净重 × 库存单位成本（库存均价优先，回退参考成本）；
  运费 = 数量 × 运费单价；固定成本 = 数量 × 每袋固定成本；
  毛利 = （收入单价 − 商品成本/袋 − 运费/袋 − 包材/袋 − 固定成本/袋）× 袋数
      = 收入 − 商品成本 − 运费 − 包材成本 − 固定成本。
  老记录没有固定成本快照（默认 0），历史毛利口径不变。
- 导入《入仓配送明细》贴单：表头「采购单号 / 商品名称 / 箱数 / 配送中心 / 数量 / 箱规」，
  工作表按分仓自动选（奥斯迪/昆明蔬菜仓=常温贴单，wh02=冷冻贴单），也可手动指定；
  采购单号为合并单元格时自动向下回填；每袋净重优先从商品名解析（净重2斤 / 228g / 1.2kg），
  否则取入仓品的每袋净重；箱数、数量、价格、运费、净重均可在预览页修正。

入仓记录独立于库存商品(Product)，不改变现有库存；商品成本按库存管理的成本口径取值。
"""
import difflib
import re
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from openpyxl import load_workbook
from pydantic import BaseModel, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import get_current_key, get_db
from ..models import Deduction, Product, StockMovement, User, WarehouseIn, WarehouseProduct
from ..services import fifo_state, fifo_take, pay_fields, product_category_map, recompute_product, search_hit, split_search_keywords, unit_to_base

router = APIRouter(prefix="/api/warehouse-in", tags=["warehouse-in"])

# 未显式指定工作表时，按「当前分仓」决定读哪张贴单表 —— 一个仓对应一个温层。
# 奥斯迪仓 / 昆明蔬菜仓是常温品（常温贴单），wh02「薯条脱皮玉米粒」是冷冻品（冷冻贴单）。
# 没配置的分仓一律用 DEFAULT_SHEET；配置的表在文件里不存在时，退而用含「贴单」的第一张
# （防表名被微调）；连贴单表都没有则直接报错，让用户手动选 —— 绝不回落到第一张表，
# 因为这类文件的第一张往往是「什锦菜」这类商品明细表，列头一样、会被静默当贴单导进去。
DEFAULT_SHEET = "常温贴单"
WAREHOUSE_SHEET = {
    "wh02": "冷冻贴单",
}
SHEET_KEYWORD = "贴单"

# ---------------- Excel 表头别名 ----------------
WH_ALIASES = {
    "purchase_no": ["采购单号", "采购订单号", "采购编号", "单号"],
    "product": ["商品名称", "商品", "名称", "商品编码或名称"],
    "box_count": ["箱数", "件数"],
    "center": ["配送中心", "收货仓", "仓库", "仓"],
    "quantity": ["数量"],
    "box_spec": ["箱规", "每箱", "规格"],
}


def _pick_sheet(all_sheets: list[str], wanted: str, wh_key: str = "") -> str:
    """决定本次要读哪张工作表（单张）。

    - ``wanted`` 显式指定（前端下拉/接口参数）：只用它；不存在时报错并列出全部可选；
    - 未指定：按当前分仓取 ``WAREHOUSE_SHEET``（wh02 → 冷冻贴单，其余 → 常温贴单）；
      该仓配的表在文件里没有时，退而用名字含「贴单」的第一张；
      连贴单表都没有则报错让用户手动选（不回落到第一张表，避免把商品明细表当贴单导入）。
    """
    names = list(all_sheets or [])
    wanted = (wanted or "").strip()
    if wanted:
        if wanted not in names:
            raise HTTPException(400, f"工作表「{wanted}」不存在，可选：{'、'.join(names)}")
        return wanted
    if not names:
        return ""
    preferred = WAREHOUSE_SHEET.get((wh_key or "").strip(), DEFAULT_SHEET)
    if preferred in names:
        return preferred
    hit = next((s for s in names if SHEET_KEYWORD in s), None)
    if hit:
        return hit
    raise HTTPException(
        400,
        f"未找到「{preferred}」工作表，也没有其他名字含「{SHEET_KEYWORD}」的工作表；"
        f"请在工作表下拉里手动选择要导入的那张。可选：{'、'.join(names)}",
    )


def _norm(s) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


# 核心名归一化：去掉数量与单位/包装词，便于「拇指小玉米净重2斤」≈「白拇指玉米」
_CORE_STRIP = (
    "净重", "礼盒装", "礼盒", "公斤", "千克", "kg", "斤", "克", "g",
    "袋", "包", "盒", "箱", "个", "件", "份", "装",
)


def _core(name: str) -> str:
    s = re.sub(r"[\d.]+", "", _norm(name))
    for w in _CORE_STRIP:
        s = s.replace(w, "")
    return s


def _norm_cell(c) -> str:
    return str(c).strip().replace("*", "").strip() if c is not None else ""


def _cell(row, idx, default=""):
    if idx is None or idx >= len(row):
        return default
    v = row[idx]
    if v is None:
        return default
    return str(v).strip()


def _to_float(v, default=0.0) -> float:
    if v is None:
        return default
    s = str(v).strip().replace(",", "").replace("￥", "").replace("¥", "")
    if not s:
        return default
    try:
        return float(s)
    except (TypeError, ValueError):
        cleaned = re.sub(r"[^\d\-+\.]+", "", s)
        try:
            return float(cleaned)
        except ValueError:
            return default


# 从商品名解析每袋净重（克）：净重2斤 → 1000；1.2kg → 1200；228g → 228
def _parse_weight_grams(name: str) -> float:
    s = str(name or "").lower()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:公斤|千克|kg)", s)
    if m:
        return round(float(m.group(1)) * 1000, 4)
    m = re.search(r"(\d+(?:\.\d+)?)\s*斤", s)
    if m:
        return round(float(m.group(1)) * 500, 4)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:克|g)", s)
    if m:
        return round(float(m.group(1)), 4)
    return 0.0


# 基础单位 → 克：只有按重量计的基础单位，才能把商品名里的规格换算成默认单位
_BASE_UNIT_GRAMS = {
    "克": 1.0, "g": 1.0, "两": 50.0, "斤": 500.0,
    "公斤": 1000.0, "千克": 1000.0, "kg": 1000.0,
}

# 入仓品「每袋净重」可选单位 → 克（重量统计口径）。与 _BASE_UNIT_GRAMS 同源，前端下拉框也用这组值。
# 成本口径的「每袋数量」按关联库存商品的默认单位，不在这个列表里（瓶/个 也能填）。
NET_WEIGHT_UNITS = dict(_BASE_UNIT_GRAMS)
NET_WEIGHT_UNIT_CHOICES = ("克", "两", "斤", "公斤")   # 给前端下拉框用（去掉 g/kg/千克 等别名）


def net_weight_kg(value: float, unit: str) -> float:
    """把「每袋净重」换算成 kg；单位不是重量单位（或没填）时返回 0。"""
    grams = _BASE_UNIT_GRAMS.get((unit or "").strip(), 0.0)
    if not grams:
        return 0.0
    return round(float(value or 0.0) * grams / 1000.0, 6)


def _bag_weight_from_name(name: str, sp: Product | None, factor: float, fallback: float) -> float:
    """每袋净重（默认单位）：能安全换算就用商品名里的规格，否则用入仓品维护值。

    换算链是「克 ÷ 基础单位克数 ÷ 换算系数」，因此**只在基础单位按重量计时才成立**。

    反例（用户反馈的冻干花生）：入仓品「冻干花生228g」关联的库存商品是「冻干花生（瓶，
    12.5 元/瓶）」，名称里的 228g 是瓶子规格、不是每袋净重；照旧按 228 ÷ 1 算成「228 瓶」，
    每袋成本虚高 228 倍（12.5 → 2850 元）。这种基础单位不是重量的情况一律用入仓品维护值。
    """
    grams = _parse_weight_grams(name)
    base_grams = _BASE_UNIT_GRAMS.get((getattr(sp, "base_unit", "") or "").strip().lower(), 0.0) if sp else 0.0
    if grams and base_grams:
        return round(grams / base_grams / (factor or 1), 6)
    return round(float(fallback or 0), 6)


def _detect_header(rows, aliases) -> tuple[dict, int]:
    """扫描前 20 行找表头行，返回 {字段: 列索引} 与数据起始行号。"""
    flat = {name for names in aliases.values() for name in names}
    for idx, row in enumerate(rows[:20]):
        cells = {_norm_cell(c) for c in row if _norm_cell(c)}
        if len(cells & flat) >= 2:
            mapping = {}
            for i, c in enumerate(row):
                c = _norm_cell(c)
                for field, names in aliases.items():
                    if c in names:
                        mapping[field] = i
            return mapping, idx + 1
    return {}, 0


def _load_workbook(file: UploadFile):
    try:
        # read_only：普通模式逐格建对象，账单/贴单动辄几万格，1.6G 小机上会把内存顶死
        return load_workbook(file.file, data_only=True, read_only=True)
    except Exception:
        raise HTTPException(400, "无法读取文件，请上传 .xlsx 格式")


def _sheet_rows(ws) -> list[list]:
    """取一张表的全部行。只读模式必须先 reset_dimensions，否则按声明维度截断。"""
    ws.reset_dimensions()
    return [list(r) for r in ws.iter_rows(values_only=True)]


# 库存成本：库存均价(先进先出)优先，无库存时回退参考成本 unit_cost。
# 返回 (库存商品, 基础单位成本, 默认单位换算系数, 默认单位成本)。
# 成本口径统一按「默认单位」（如 公斤），与库存管理展示口径一致。
def _stock_info(db: Session, stock_product_id: int | None) -> tuple[Product | None, float, float, float]:
    if not stock_product_id:
        return None, 0.0, 1.0, 0.0
    sp = db.get(Product, stock_product_id)
    if not sp:
        return None, 0.0, 1.0, 0.0
    base_cost = float((sp.avg_cost if (sp.avg_cost or 0) > 0 else (sp.unit_cost or 0)) or 0)
    du = sp.default_unit or sp.base_unit
    factor = float((sp.conversions or {}).get(du) or 1) or 1.0
    return sp, base_cost, factor, base_cost * factor


def _stock_default_unit(sp: Product | None) -> str:
    return (sp.default_unit or sp.base_unit) if sp else ""


def _goods_bag_cost(product: WarehouseProduct | None, bag_weight: float, unit_cost: float) -> float:
    """每袋商品成本（元/袋）——成本口径的唯一入口。

    - 关联了库存商品：净重 × 库存单位成本（均价优先，无则参考成本）
    - **未关联库存商品（代发）**：直接取入仓品手填的「代发成本」，本仓没有该商品库存，
      成本推不出来；没填就是 0（与改造前的行为一致）。
    """
    if product is not None and not product.stock_product_id:
        return round(float(getattr(product, "dropship_cost", 0.0) or 0.0), 4)
    return round((bag_weight or 0.0) * (unit_cost or 0.0), 4)


# 入仓品扣点：统一在「扣点」页维护，保留类别名「入仓品」
WAREHOUSE_DEDUCTION_CATEGORY = "入仓品"


def _warehouse_deduction(db: Session) -> float:
    """入仓品采购价（收入）扣点百分比；未配置返回 0（不折算）。"""
    d = db.scalar(select(Deduction).where(Deduction.category == WAREHOUSE_DEDUCTION_CATEGORY))
    return float(d.percent if d else 0)


@router.get("/deduction")
def get_warehouse_deduction(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """返回入仓品扣点百分比 + 本分仓默认导入的贴单工作表（供入仓页文案与导入预览使用）。

    sheet 由后端按分仓给（wh02=冷冻贴单，其余=常温贴单），前端不再写死文案，
    以后新增分仓只改 WAREHOUSE_SHEET 一处即可。
    """
    wh_key = get_current_key()
    return {
        "percent": _warehouse_deduction(db),
        "warehouse_key": wh_key,
        "sheet": WAREHOUSE_SHEET.get((wh_key or "").strip(), DEFAULT_SHEET),
    }


# ---------------- 序列化 ----------------
def _product_dict(db: Session, p: WarehouseProduct) -> dict:
    sp, _base_cost, _factor, unit_cost = _stock_info(db, p.stock_product_id)
    pack_items = []
    for it in (p.pack_items or []):
        mp = db.get(Product, it.get("product_id")) if it.get("product_id") else None
        pack_items.append({
            "product_id": it.get("product_id"),
            "quantity": it.get("quantity"),
            "unit": it.get("unit") or "",
            "name": mp.name if mp else "",
            "category": mp.category if mp else "",
        })
    return {
        "id": p.id, "name": p.name, "category": p.category, "sku": p.sku,
        "barcode": p.barcode, "box_spec": p.box_spec,
        "purchase_price": p.purchase_price,
        "freight": p.freight,
        # 固定成本（元/袋）：打包费 / 难量化的包材或额外费用（对外 sku-costs 的包材口径会带上）
        "fixed_cost": round(float(getattr(p, "fixed_cost", 0.0) or 0.0), 4),
        "stock_product_id": p.stock_product_id,
        "stock_product_name": sp.name if sp else "",
        "stock_base_unit": (sp.base_unit if sp else ""),
        "stock_default_unit": _stock_default_unit(sp),
        "stock_unit_cost": round(unit_cost, 6),  # 元/默认单位（如 元/公斤）
        "bag_weight": p.bag_weight,  # 每袋数量（按库存默认单位，成本口径）
        # 每袋净重（重量统计口径，选填）+ 单位：报表「商品销售明细 → 重量(kg)」用它，留空则回退按上面折算
        "bag_net_weight": round(float(getattr(p, "bag_net_weight", 0.0) or 0.0), 4),
        "bag_net_unit": (getattr(p, "bag_net_unit", "") or "克"),
        "net_weight_units": list(NET_WEIGHT_UNIT_CHOICES),   # 前端下拉框选项
        # 代发成本（元/袋）：不关联库存商品时手填的每袋商品成本
        "dropship_cost": round(float(getattr(p, "dropship_cost", 0.0) or 0.0), 4),
        # 每袋商品成本：关联库存 = 净重×单位成本；未关联 = 代发成本
        "bag_cost": _goods_bag_cost(p, p.bag_weight or 0.0, unit_cost),
        "shelf_life": p.shelf_life, "remark": p.remark, "is_active": p.is_active,
        "pack_items": pack_items,  # 关联结算（随货包材）清单（每袋用量）
    }


def _profit_rate(profit: float | None, amount: float | None) -> float:
    """毛利率（%）= 毛利 ÷ 收入。收入为 0 时返回 0，避免除零。"""
    amt = float(amount or 0)
    if not amt:
        return 0.0
    return round(float(profit or 0) / amt * 100, 2)


def _in_dict(db: Session, r: WarehouseIn) -> dict:
    sp = db.get(Product, r.stock_product_id) if r.stock_product_id else None
    qty = float(r.quantity or 0)
    return {
        "id": r.id, "code": r.code, "product_id": r.product_id,
        "product_name": r.product_name, "category": r.category, "unit": r.unit,
        "purchase_no": r.purchase_no, "center": r.center,
        "quantity": r.quantity, "box_count": r.box_count, "box_spec": r.box_spec,
        "unit_price": r.unit_price, "deduction_percent": r.deduction_percent, "freight": r.freight,
        "stock_product_id": r.stock_product_id,
        "stock_product_name": sp.name if sp else "",
        "stock_default_unit": _stock_default_unit(sp),
        "bag_weight": r.bag_weight, "unit_cost": r.unit_cost,
        # 每袋商品成本（元/袋）：代发（未关联库存商品）的记录存的就是手填的代发成本；
        # 老记录没有这列值（0），回退按 净重 × 单位成本 算，口径与改造前一致
        "bag_cost": float(getattr(r, "bag_cost", 0.0) or 0.0)
        or round(float(r.bag_weight or 0) * float(r.unit_cost or 0), 4),
        "cogs": r.cogs, "amount": r.amount, "freight_total": r.freight_total, "profit": r.profit,
        # 运费来源：'' 按入仓品资料每袋运费；'actual' 按运输账单实际结算（重算运费后）
        "freight_source": (getattr(r, "freight_source", "") or ""),
        # 毛利率与每袋口径：成本类字段都是整单金额，除以袋数才是「每袋赚多少」
        "profit_rate": _profit_rate(r.profit, r.amount),
        "unit_revenue": round(float(r.amount or 0) / qty, 4) if qty else 0.0,   # 每袋结算收入（已扣点）
        "unit_goods_cost": round(float(r.cogs or 0) / qty, 4) if qty else 0.0,    # 每袋商品成本
        "unit_freight": round(float(r.freight_total or 0) / qty, 4) if qty else 0.0,  # 每袋运费
        "unit_pack_cost": round(float(r.pack_cost or 0) / qty, 4) if qty else 0.0,  # 每袋随货包材
        "unit_profit": round(float(r.profit or 0) / qty, 4) if qty else 0.0,      # 每袋毛利
        "pack_items": r.pack_items or [],  # 随货包材结算快照
        "pack_cost": r.pack_cost or 0.0,
        # 固定成本（元/袋 + 合计）：入仓时从入仓品资料快照；老记录为 0（历史毛利不变）
        "fixed_cost": round(float(getattr(r, "fixed_cost", 0.0) or 0.0), 4),
        "fixed_total": round(float(getattr(r, "fixed_total", 0.0) or 0.0), 2),
        "unit_fixed": round(float(getattr(r, "fixed_total", 0.0) or 0.0) / qty, 4) if qty else 0.0,
        "date": r.date, "operator": r.operator, "remark": r.remark,
        "import_group": r.import_group,
        "pay_status": getattr(r, "pay_status", "paid") or "paid",
        "paid_at": getattr(r, "paid_at", "") or "",
    }


def _by_product(rows: list[WarehouseIn]) -> list[dict]:
    """按入仓品汇总（含毛利率）：单看明细难以判断哪个入仓品更赚钱。"""
    acc: dict[tuple, dict] = {}
    for r in rows:
        wp = r.product
        key = (r.product_id or 0, r.product_name or "")
        b = acc.setdefault(key, {
            "product_id": r.product_id,
            "sku": (wp.sku if wp else "") or "",
            "product_name": r.product_name or "",
            "category": r.category or "",
            "unit": r.unit or "袋",
            "records": 0,
            "quantity": 0.0,
            "amount": 0.0,
            "cogs": 0.0,
            "freight_total": 0.0,
            "pack_cost": 0.0,
            "fixed_total": 0.0,
            "profit": 0.0,
            "last_date": "",
        })
        b["records"] += 1
        b["quantity"] += float(r.quantity or 0)
        b["amount"] += float(r.amount or 0)
        b["cogs"] += float(r.cogs or 0)
        b["freight_total"] += float(r.freight_total or 0)
        b["pack_cost"] += float(r.pack_cost or 0)
        b["fixed_total"] += float(getattr(r, "fixed_total", 0.0) or 0)
        b["profit"] += float(r.profit or 0)
        b["last_date"] = max(b["last_date"], r.date or "")
    out = []
    for b in sorted(acc.values(), key=lambda x: -x["amount"]):
        qty = b["quantity"]
        b["amount"] = round(b["amount"], 2)
        b["cogs"] = round(b["cogs"], 2)
        b["freight_total"] = round(b["freight_total"], 2)
        b["pack_cost"] = round(b["pack_cost"], 2)
        b["fixed_total"] = round(b["fixed_total"], 2)
        b["profit"] = round(b["profit"], 2)
        b["quantity"] = round(qty, 4)
        b["profit_rate"] = _profit_rate(b["profit"], b["amount"])
        b["unit_revenue"] = round(b["amount"] / qty, 4) if qty else 0.0
        b["unit_profit"] = round(b["profit"] / qty, 4) if qty else 0.0
        out.append(b)
    return out


# ---------------- 入仓品资料 ----------------
class PackItemDef(BaseModel):
    product_id: int
    quantity: float
    unit: str = "个"


class ProductIn(BaseModel):
    name: str
    category: str = ""
    sku: str = ""
    barcode: str = ""
    box_spec: float = 0.0
    purchase_price: float = 0.0
    freight: float = 0.0
    # 固定成本（元/袋）：每袋（每单）的打包费、不好量化的包材或额外费用。
    # 只进成本口径（对外 /api/open/sku-costs 的包材部分），不参与入仓记录的毛利计算。
    fixed_cost: float = 0.0
    stock_product_id: int | None = None
    bag_weight: float = 0.0
    # 每袋净重 + 单位（重量统计口径，选填）：报表「商品销售明细 → 重量(kg)」按 袋数 × 本值 算。
    # 瓶/个 这类库存单位本身不是重量时（如花生按瓶入、每瓶 228g）必须填这里，否则算不出重量。
    bag_net_weight: float = 0.0
    bag_net_unit: str = "克"
    # 代发成本（元/袋）：不关联库存商品时的每袋商品成本（成本来源改为手填）
    dropship_cost: float = 0.0
    shelf_life: str = ""
    remark: str = ""
    is_active: bool = True
    pack_items: list[PackItemDef] = []  # 关联结算（随货包材）清单，每袋用量

    @field_validator("bag_net_unit")
    @classmethod
    def _net_unit(cls, v: str) -> str:
        """单位只认重量单位，其它（含空）一律按「克」，避免存进算不出重量的值。"""
        u = (v or "").strip()
        return u if u in NET_WEIGHT_UNITS else "克"


def _clean_pack_items(db: Session, items: list[PackItemDef]) -> list[dict]:
    """校验并规范化入仓品关联结算清单：商品必须存在、数量>0、单位有效，否则报错。"""
    cleaned = []
    for it in items:
        if not it.product_id or not (it.quantity and it.quantity > 0):
            raise HTTPException(400, "关联结算清单存在无效行（商品/数量需完整且大于 0）")
        p = db.get(Product, it.product_id)
        if not p:
            raise HTTPException(400, f"关联结算商品ID {it.product_id} 不存在")
        unit = (it.unit or "").strip() or p.default_unit or p.base_unit or "个"
        if unit not in (p.conversions or {}):
            raise HTTPException(400, f"关联结算商品「{p.name}」不支持单位「{unit}」")
        cleaned.append({"product_id": it.product_id, "quantity": it.quantity, "unit": unit})
    return cleaned


@router.get("/products")
def list_products(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = db.execute(select(WarehouseProduct).order_by(WarehouseProduct.id)).scalars()
    return [_product_dict(db, p) for p in rows]


@router.post("/products")
def create_product(data: ProductIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    name = (data.name or "").strip()
    if not name:
        raise HTTPException(400, "入仓品名称不能为空")
    pack_items = _clean_pack_items(db, data.pack_items)
    p = WarehouseProduct(**{**data.model_dump(), "name": name, "pack_items": pack_items})
    db.add(p)
    db.commit()
    db.refresh(p)
    return _product_dict(db, p)


@router.put("/products/{pid}")
def update_product(pid: int, data: ProductIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(WarehouseProduct, pid)
    if not p:
        raise HTTPException(404, "入仓品不存在")
    name = (data.name or "").strip()
    if not name:
        raise HTTPException(400, "入仓品名称不能为空")
    pack_items = _clean_pack_items(db, data.pack_items)
    for k, v in data.model_dump().items():
        setattr(p, k, v)
    p.name = name
    p.pack_items = pack_items
    db.commit()
    db.refresh(p)
    return _product_dict(db, p)


@router.delete("/products/{pid}")
def delete_product(pid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    p = db.get(WarehouseProduct, pid)
    if not p:
        raise HTTPException(404, "入仓品不存在")
    db.delete(p)
    db.commit()
    return {"ok": True}


# ---------------- 入仓记录 ----------------
class InboundIn(BaseModel):
    product_id: int | None = None
    product_name: str = ""
    category: str = ""
    unit: str = "袋"
    purchase_no: str = ""
    center: str = ""
    quantity: float
    box_count: float = 0.0
    box_spec: float = 0.0
    unit_price: float = 0.0  # 采购价（元/袋，收入单价）
    freight: float = 0.0  # 运费（元/袋）
    bag_weight: float = 0.0  # 每袋净重（基础单位），0=用入仓品默认
    date: str
    operator: str = ""
    remark: str = ""
    pay_status: str = "paid"  # paid 已付款（默认）/ unpaid 待付款（先进「待付款账单」）


class InboundUpdate(BaseModel):
    product_id: int | None = None
    product_name: str = ""
    category: str = ""
    unit: str = "袋"
    purchase_no: str = ""
    center: str = ""
    quantity: float
    box_count: float = 0.0
    box_spec: float = 0.0
    unit_price: float = 0.0
    freight: float = 0.0
    bag_weight: float = 0.0
    date: str
    remark: str = ""
    pay_status: str = "paid"


def _gen_code(db: Session, date: str) -> str:
    count = db.scalar(
        select(func.count()).select_from(WarehouseIn).where(WarehouseIn.code.like(f"RC{date}%"))
    )
    return f"RC{date}-{count + 1:03d}"


def _settle_pack_items(db: Session, product: WarehouseProduct | None, quantity: float, cache: dict | None = None) -> tuple[list[dict], float]:
    """按「每袋用量 × 入仓袋数」结算随货包材。返回 (明细快照, 包材成本合计)。

    不落库；成本按 FIFO 结转（批次不足时回退参考成本）。同一结算过程共享 cache，
    避免多次读取同一商品批次导致重复扣减。
    """
    items, total = [], 0.0
    if not product:
        return items, total
    cache = cache if cache is not None else {}
    for it in (product.pack_items or []):
        pid = it.get("product_id")
        m = db.get(Product, pid)
        if not m:
            continue
        per = float(it.get("quantity") or 0)
        qty = round(per * quantity, 6)
        if qty <= 0:
            continue
        unit = (it.get("unit") or m.default_unit or m.base_unit or "个").strip() or "个"
        if unit not in (m.conversions or {}):
            continue
        qty_base = unit_to_base(m, unit, qty)
        if m.id not in cache:
            cache[m.id] = fifo_state(db, m.id)
        layers, base = cache[m.id]
        cost = round(fifo_take(layers, base, qty_base, m.unit_cost or 0.0), 2)
        items.append({
            "product_id": m.id, "name": m.name, "unit": unit,
            "quantity": qty, "quantity_base": round(qty_base, 6),
            "unit_price": round(cost / qty, 6) if qty else 0.0,
            "cost": cost,
        })
        total += cost
    return items, round(total, 2)


def _apply_pack_settlement(db: Session, rec: WarehouseIn) -> None:
    """把随货包材结算落成库存流水（包材=包装消耗；人工/快递=正向工作量）并重算受影响商品。"""
    affected: set[int] = set()
    op = rec.operator or ""
    for it in (rec.pack_items or []):
        pid = it.get("product_id")
        m = db.get(Product, pid)
        if not m:
            continue
        is_service = m.category in ("人工", "快递")
        db.add(
            StockMovement(
                product_id=pid,
                move_type="work" if is_service else "pack_out",
                quantity_base=(it.get("quantity_base") or 0) if is_service else -(it.get("quantity_base") or 0),
                amount=it.get("cost") or 0.0,
                ref_type="warehouse_in",
                ref_id=rec.id,
                date=rec.date,
                operator=op,
                remark=f"入仓随货包材 {rec.code}",
            )
        )
        affected.add(pid)
    for pid in affected:
        recompute_product(db, pid)


# 入仓发货（货离开本仓）的库存流水来源标记：与「随货包材」的 warehouse_in 区分开
GOODS_REF = "warehouse_in_goods"


def _apply_goods_out(db: Session, rec: WarehouseIn) -> set[int]:
    """入仓 = 备货发到京东仓，货确实离开本仓 → 按「袋数 × 每袋数量」扣减关联库存商品。

    - 只对「关联了库存商品 + 每袋数量 > 0」的入仓记录生效；未关联（代发/直发）不扣，与改造前一致；
    - 每袋数量是按「库存商品的默认单位」记的，这里换算成基础单位再扣；
    - 成本由 FIFO 重放给出（金额先写 0，recompute_product 会按批次回写），与出库同一套口径；
    - 幂等：流水挂 ref_type=warehouse_in_goods + ref_id，改单/删单由 _clear_goods_out 先清后建。
    """
    sp = db.get(Product, rec.stock_product_id) if rec.stock_product_id else None
    qty = float(rec.quantity or 0)
    bw = float(rec.bag_weight or 0)
    if not sp or qty <= 0 or bw <= 0:
        return set()
    du = sp.default_unit or sp.base_unit
    f = float((sp.conversions or {}).get(du) or 1) or 1.0
    qty_base = round(qty * bw * f, 6)
    if qty_base <= 0:
        return set()
    db.add(StockMovement(
        product_id=sp.id,
        move_type="out",
        quantity_base=-qty_base,
        amount=0.0,
        ref_type=GOODS_REF,
        ref_id=rec.id,
        date=rec.date,
        operator=rec.operator or "",
        remark=f"入仓发货 {rec.code}（{qty:g}袋 × {bw:g}{du}）",
    ))
    db.flush()
    recompute_product(db, sp.id)
    return {sp.id}


def _clear_goods_out(db: Session, rec_id: int) -> set[int]:
    """删除某入仓记录的「入仓发货」流水（改单 / 删单时先清），返回受影响商品 id。"""
    affected: set[int] = set()
    for m in db.execute(
        select(StockMovement).where(StockMovement.ref_type == GOODS_REF, StockMovement.ref_id == rec_id)
    ).scalars():
        affected.add(m.product_id)
        db.delete(m)
    return affected


def _clear_pack_settlement(db: Session, rec_id: int) -> set[int]:
    """删除某入仓记录的随货包材流水，返回受影响商品 id 集合（供调用方重算）。"""
    affected: set[int] = set()
    for m in db.execute(
        select(StockMovement).where(StockMovement.ref_type == "warehouse_in", StockMovement.ref_id == rec_id)
    ).scalars():
        affected.add(m.product_id)
        db.delete(m)
    return affected


def _create_record(db: Session, payload: dict, operator: str, import_group: str = "") -> WarehouseIn:
    quantity = float(payload.get("quantity") or 0)
    if quantity <= 0:
        raise ValueError("数量必须大于 0")
    date = (payload.get("date") or "").strip() or datetime.now().strftime("%Y-%m-%d")
    unit_price = float(payload.get("unit_price") or 0)
    freight = float(payload.get("freight") or 0)
    pid = payload.get("product_id")
    product = db.get(WarehouseProduct, pid) if pid else None
    name = (payload.get("product_name") or "").strip() or (product.name if product else "")
    if not name:
        raise ValueError("缺少商品名称")

    # 成本口径：每袋商品成本 × 数量。关联库存 = 净重 × 单位成本；未关联 = 入仓品手填的「代发成本」
    stock_product_id = product.stock_product_id if product else None
    sp, _base_cost, _factor, unit_cost = _stock_info(db, stock_product_id)
    bag_weight = float(payload.get("bag_weight") or 0) or float((product.bag_weight if product else 0) or 0)
    bag_cost = _goods_bag_cost(product, bag_weight, unit_cost)
    deduction = _warehouse_deduction(db)
    revenue = round(quantity * unit_price * (1 - deduction / 100), 2)
    cogs = round(quantity * bag_cost, 2)
    freight_total = round(quantity * freight, 2)
    # 固定成本（元/袋，资料上维护的每袋打包费/难量化包材）：按袋快照到记录上。
    # 口径 = （收入单价 − 商品成本/袋 − 运费/袋 − 包材/袋 − 固定成本/袋）× 袋数，
    # 展开后就是 收入 − 商品成本 − 运费 − 包材 − 固定成本×袋数。
    fixed_cost = float(getattr(product, "fixed_cost", 0.0) or 0.0) if product else 0.0
    fixed_total = round(quantity * fixed_cost, 2)
    # 随货包材：每袋用量 × 袋数，成本按 FIFO 结转
    pack_items, pack_cost = _settle_pack_items(db, product, quantity)
    profit = round(revenue - cogs - freight_total - pack_cost - fixed_total, 2)

    rec = WarehouseIn(
        code=_gen_code(db, date),
        product_id=product.id if product else None,
        product_name=name,
        category=(payload.get("category") or (product.category if product else "") or "").strip(),
        unit=(payload.get("unit") or "袋").strip() or "袋",
        purchase_no=(payload.get("purchase_no") or "").strip(),
        center=(payload.get("center") or "").strip(),
        quantity=quantity,
        box_count=float(payload.get("box_count") or 0),
        box_spec=float(payload.get("box_spec") or 0),
        unit_price=unit_price,
        deduction_percent=deduction,
        freight=freight,
        freight_source="",   # 新建 = 按入仓品资料的每袋运费（重算运费才会改成 actual）
        stock_product_id=sp.id if sp else None,
        bag_weight=bag_weight,
        unit_cost=unit_cost,
        bag_cost=bag_cost,
        cogs=cogs,
        amount=revenue,
        freight_total=freight_total,
        pack_items=pack_items,
        pack_cost=pack_cost,
        fixed_cost=fixed_cost,
        fixed_total=fixed_total,
        profit=profit,
        date=date,
        operator=(payload.get("operator") or "").strip() or operator,
        remark=(payload.get("remark") or "").strip(),
        import_group=import_group,
        **pay_fields(payload, date),
    )
    db.add(rec)
    db.flush()
    _apply_pack_settlement(db, rec)
    _apply_goods_out(db, rec)   # 入仓=发货到京东仓：扣减关联库存商品的库存
    return rec


@router.get("")
def list_inbounds(
    date_from: str = "", date_to: str = "", q: str = "",
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
):
    query = select(WarehouseIn).order_by(WarehouseIn.id.desc())
    if date_from:
        query = query.where(WarehouseIn.date >= date_from)
    if date_to:
        query = query.where(WarehouseIn.date <= date_to)
    rows = list(db.execute(query).scalars())
    kws = split_search_keywords(q)
    if kws:
        cat_map = product_category_map(db)
        wp_stock = dict(db.execute(select(WarehouseProduct.id, WarehouseProduct.stock_product_id)).all())
        rows = [r for r in rows if search_hit(
            " ".join([r.code, r.product_name, r.purchase_no, r.center, r.operator]),
            kws,
            cat_map.get(wp_stock.get(r.warehouse_product_id), ""),
        )]
    items = [_in_dict(db, r) for r in rows]
    total = {
        "amount": round(sum(r.amount or 0 for r in rows), 2),  # 收入
        "cogs": round(sum(r.cogs or 0 for r in rows), 2),      # 商品成本
        "freight": round(sum(r.freight_total or 0 for r in rows), 2),
        "pack_cost": round(sum(r.pack_cost or 0 for r in rows), 2),  # 随货包材成本
        "fixed": round(sum(getattr(r, "fixed_total", 0.0) or 0 for r in rows), 2),  # 固定成本
        "profit": round(sum(r.profit or 0 for r in rows), 2),
        "quantity": round(sum(r.quantity or 0 for r in rows), 2),
    }
    # 毛利率 = 合计毛利 ÷ 合计收入（不是各条毛利率的平均，避免小额记录被放大）
    total["profit_rate"] = _profit_rate(total["profit"], total["amount"])
    return {
        "items": items,
        "by_product": _by_product(rows),  # 按入仓品汇总（含毛利率）
        "total": total,
        "count": len(rows),
    }


@router.post("")
def create_inbound(data: InboundIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        rec = _create_record(db, data.model_dump(), operator=user.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.commit()
    db.refresh(rec)
    return _in_dict(db, rec)


@router.put("/{rid}")
def update_inbound(rid: int, data: InboundUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rec = db.get(WarehouseIn, rid)
    if not rec:
        raise HTTPException(404, "入仓记录不存在")
    d = data.model_dump()
    quantity = float(d.get("quantity") or 0)
    if quantity <= 0:
        raise HTTPException(400, "数量必须大于 0")
    product = db.get(WarehouseProduct, d["product_id"]) if d.get("product_id") else None
    rec.product_id = product.id if product else None
    if product:
        rec.product_name = product.name
        rec.category = product.category or ""
    elif (d.get("product_name") or "").strip():
        rec.product_name = d["product_name"].strip()
        rec.category = (d.get("category") or "").strip()
    rec.unit = (d.get("unit") or "袋").strip() or "袋"
    rec.purchase_no = (d.get("purchase_no") or "").strip()
    rec.center = (d.get("center") or "").strip()
    rec.quantity = quantity
    rec.box_count = float(d.get("box_count") or 0)
    rec.box_spec = float(d.get("box_spec") or 0)
    rec.unit_price = float(d.get("unit_price") or 0)
    rec.freight = float(d.get("freight") or 0)
    rec.freight_source = ""   # 手改运费 = 回到「按每袋运费」口径（实际运费请用「重算运费」重新结算）
    rec.date = (d.get("date") or rec.date).strip() or rec.date
    rec.remark = (d.get("remark") or "").strip()
    rec.pay_status = "unpaid" if (d.get("pay_status") or "").strip() == "unpaid" else "paid"
    rec.paid_at = "" if rec.pay_status == "unpaid" else (rec.paid_at or rec.date)
    # 成本重算：关联库存商品/每袋净重/代发成本变化时同步成本口径
    stock_product_id = product.stock_product_id if product else rec.stock_product_id
    sp, _base_cost, _factor, unit_cost = _stock_info(db, stock_product_id)
    rec.stock_product_id = sp.id if sp else None
    rec.bag_weight = float(d.get("bag_weight") or 0) or float((product.bag_weight if product else 0) or 0) or rec.bag_weight
    rec.unit_cost = unit_cost
    rec.bag_cost = _goods_bag_cost(product, rec.bag_weight, unit_cost)
    rec.deduction_percent = _warehouse_deduction(db)
    rec.amount = round(rec.quantity * rec.unit_price * (1 - (rec.deduction_percent or 0) / 100), 2)
    rec.cogs = round(rec.quantity * rec.bag_cost, 2)
    rec.freight_total = round(rec.quantity * rec.freight, 2)
    # 固定成本：跟着入仓品资料的当前值走（没关联入仓品时保留原值）
    rec.fixed_cost = float(getattr(product, "fixed_cost", 0.0) or 0.0) if product else (rec.fixed_cost or 0.0)
    rec.fixed_total = round(rec.quantity * rec.fixed_cost, 2)
    # 随货包材 + 入仓发货：先清除旧流水，再按新入仓品/数量/每袋数量重算
    old_affected = _clear_pack_settlement(db, rec.id)
    old_affected |= _clear_goods_out(db, rec.id)
    rec.pack_items, rec.pack_cost = _settle_pack_items(db, product, quantity)
    rec.profit = round(rec.amount - rec.cogs - rec.freight_total - rec.pack_cost - rec.fixed_total, 2)
    _apply_pack_settlement(db, rec)
    _apply_goods_out(db, rec)   # 改数量/换入仓品后，入仓发货的扣减量跟着变
    for pid in old_affected:  # 从清单里移除的旧包材 / 换掉的库存商品也要重算回库存
        recompute_product(db, pid)
    db.commit()
    db.refresh(rec)
    return _in_dict(db, rec)


@router.delete("/{rid}")
def delete_inbound(rid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rec = db.get(WarehouseIn, rid)
    if not rec:
        raise HTTPException(404, "入仓记录不存在")
    affected = _clear_pack_settlement(db, rid)
    affected |= _clear_goods_out(db, rid)   # 入仓发货扣掉的库存要退回来
    db.delete(rec)
    for pid in affected:
        recompute_product(db, pid)
    db.commit()
    return {"ok": True}


class BatchIds(BaseModel):
    ids: list[int]


@router.post("/batch-delete")
def batch_delete(data: BatchIds, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    deleted = 0
    affected: set[int] = set()
    for rid in data.ids:
        rec = db.get(WarehouseIn, rid)
        if rec:
            affected |= _clear_pack_settlement(db, rid)
            affected |= _clear_goods_out(db, rid)
            db.delete(rec)
            deleted += 1
    for pid in affected:
        recompute_product(db, pid)
    db.commit()
    return {"ok": True, "deleted": deleted}


# ---------------- 导入贴单（奥斯迪/昆明蔬菜仓=常温贴单，wh02=冷冻贴单） ----------------
def _match_product(products: list[WarehouseProduct], name: str) -> tuple[WarehouseProduct | None, float]:
    """按名称匹配入仓品：先精确名，再核心名精确/模糊。返回 (入仓品, 匹配分)。"""
    key = (name or "").strip()
    if not key:
        return None, 0.0
    for p in products:
        if p.name == key:
            return p, 1.0
    core = _core(key)
    for p in products:
        if _core(p.name) == core and core:
            return p, 0.99
    best, best_score = None, 0.0
    for p in products:
        score = difflib.SequenceMatcher(None, core, _core(p.name)).ratio()
        if score > best_score:
            best, best_score = p, score
    if best and best_score >= 0.6:
        return best, round(best_score, 3)
    score = 0.0
    for p in products:
        s = difflib.SequenceMatcher(None, _norm(key), _norm(p.name)).ratio()
        if s > score:
            best, score = p, s
    if best and score >= 0.5:
        return best, round(score, 3)
    return None, round(score, 3)


@router.post("/import/preview")
def import_preview(
    file: UploadFile = File(...),
    sheet: str = Form(""),
    date: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    wb = _load_workbook(file)
    try:
        sheets = wb.sheetnames
        # 工作表按当前分仓自动选：wh02=冷冻贴单，其余（奥斯迪/昆明蔬菜仓）=常温贴单；
        # 前端下拉显式选过则用所选那张
        wh_key = get_current_key()
        sheet_name = _pick_sheet(sheets, sheet, wh_key)
        if not sheet_name:
            raise HTTPException(400, "Excel 中没有可读取的工作表")
        rows = _sheet_rows(wb[sheet_name])
    finally:
        wb.close()
    mapping, start = _detect_header(rows, WH_ALIASES)
    if not mapping or "product" not in mapping:
        raise HTTPException(400, "未识别到表头（需包含「商品名称」等列），请确认工作表内容")

    products = list(db.execute(select(WarehouseProduct)).scalars())
    deduction = _warehouse_deduction(db)
    default_date = (date or "").strip() or datetime.now().strftime("%Y-%m-%d")
    items, failed = [], []
    last_purchase_no = ""
    for i in range(start, len(rows)):
        row = rows[i]
        raw_pn = _cell(row, mapping.get("purchase_no"))
        if raw_pn:  # 合并单元格：采购单号仅首行有值，向下回填
            last_purchase_no = raw_pn
        purchase_no = raw_pn or last_purchase_no
        name = _cell(row, mapping.get("product"))
        if not name:
            continue
        qty = _to_float(_cell(row, mapping.get("quantity")), 0.0)
        if qty <= 0:
            failed.append({"row": i + 1, "reason": f"「{name}」数量无效"})
            continue
        box_count = _to_float(_cell(row, mapping.get("box_count")), 0.0)
        box_spec = _to_float(_cell(row, mapping.get("box_spec")), 0.0)
        product, score = _match_product(products, name)
        sp, _base_cost, factor, unit_cost = _stock_info(db, product.stock_product_id if product else None)
        # 每袋净重（默认单位）：商品名内嵌规格只在「关联库存商品按重量计」时可用，
        # 否则（瓶/单/袋…）用入仓品维护值——否则「冻干花生228g」会被算成 228 瓶，成本虚高百倍
        bag_weight = _bag_weight_from_name(
            name, sp, factor, float((product.bag_weight if product else 0) or 0)
        )
        unit_price = product.purchase_price if product else 0.0
        freight = product.freight if product else 0.0
        revenue = round(qty * unit_price * (1 - deduction / 100), 2)
        # 未关联库存商品的入仓品：成本取它手填的「代发成本」（每袋）
        bag_cost = _goods_bag_cost(product, bag_weight, unit_cost)
        cogs = round(qty * bag_cost, 2)
        freight_total = round(qty * freight, 2)
        # 固定成本（元/袋）：资料上维护的每袋打包费/难量化包材，按袋计入本次入仓成本
        fixed_cost = float(getattr(product, "fixed_cost", 0.0) or 0.0) if product else 0.0
        fixed_total = round(qty * fixed_cost, 2)
        items.append({
            "row": i + 1,
            "purchase_no": purchase_no,
            "product_name": name,
            "center": _cell(row, mapping.get("center")),
            "quantity": qty,
            "box_count": box_count,
            "box_spec": box_spec or (product.box_spec if product else 0.0),
            "product_id": product.id if product else None,
            "matched_name": product.name if product else "",
            "matched_sku": (product.sku if product else "") or "",  # 匹配到的入仓品的京东 SKU（预览核对用）
            "category": product.category if product else "",
            "unit_price": unit_price,
            "deduction_percent": deduction,
            "net_price": round(unit_price * (1 - deduction / 100), 4),
            "freight": freight,
            "fixed_cost": fixed_cost,     # 固定成本（元/袋）
            "fixed_total": fixed_total,   # 固定成本合计 = 数量 × 每袋
            "bag_weight": bag_weight,
            "unit_cost": unit_cost,
            "bag_cost": bag_cost,  # 每袋商品成本（未关联库存商品时为代发成本）
            "stock_product_name": sp.name if sp else "",
            "stock_default_unit": _stock_default_unit(sp),
            "revenue": revenue,
            "cogs": cogs,
            "freight_total": freight_total,
            "profit": round(revenue - cogs - freight_total - fixed_total, 2),
            "match_score": score,
        })
    totals = {
        "revenue": round(sum(it["revenue"] for it in items), 2),
        "cogs": round(sum(it["cogs"] for it in items), 2),
        "freight": round(sum(it["freight_total"] for it in items), 2),
        "fixed": round(sum(it["fixed_total"] for it in items), 2),
        "profit": round(sum(it["profit"] for it in items), 2),
        "quantity": round(sum(it["quantity"] for it in items), 2),
    }
    return {
        # sheet：本次实际读取的工作表；sheet_auto=True 表示是按分仓自动选的（未显式指定）
        "sheet": sheet_name,
        "sheet_auto": not (sheet or "").strip(),
        "warehouse_key": wh_key,
        "sheets": sheets,
        "matched": sum(1 for it in items if it["product_id"]),
        "unmatched": sum(1 for it in items if not it["product_id"]),
        "date": default_date,
        "items": items,
        "totals": totals,
        "failed": failed,
        "failed_count": len(failed),
    }


class ConfirmItem(BaseModel):
    product_id: int | None = None
    product_name: str = ""
    category: str = ""
    unit: str = "袋"
    purchase_no: str = ""
    center: str = ""
    quantity: float
    box_count: float = 0.0
    box_spec: float = 0.0
    unit_price: float = 0.0
    freight: float = 0.0
    bag_weight: float = 0.0
    date: str = ""
    remark: str = ""


class ConfirmIn(BaseModel):
    date: str = ""
    items: list[ConfirmItem] = []


@router.post("/import/confirm")
def import_confirm(data: ConfirmIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if not data.items:
        raise HTTPException(400, "没有可入仓的数据")
    group = f"wh{uuid.uuid4().hex[:10]}"
    created, failed = 0, []
    for it in data.items:
        payload = it.model_dump()
        if not payload.get("date"):
            payload["date"] = data.date
        try:
            _create_record(db, payload, operator=user.name, import_group=group)
            db.flush()
            created += 1
        except Exception as e:
            failed.append({"row": it.product_name or it.purchase_no, "reason": str(e)})
    db.commit()
    return {"ok": True, "created": created, "failed": failed, "failed_count": len(failed), "group": group}


# ---------------- 重算运费：按「运输转运费」账单里的实际结算金额 ----------------
# 入仓记录的运费默认取「入仓品资料的每袋运费」（导入贴单时带出）。京东每月会出《运输转运费》账单，
# 里面按「采购单号」逐行列出转运费 / 入仓服务费 / 保价 等费用及结算金额。这里的口径是：
#   命中的采购单 → 该采购单的结算金额合计（可勾选费用类型）当作**实际运费**，
#   同一采购单有多条入仓记录时按「袋数」分摊（尾差给袋数最多的一条，保证合计不差一分）。
FREIGHT_ALIASES = {
    "purchase_no": ["采购单号", "采购订单号", "采购编号"],
    "amount": ["结算金额", "应付金额", "金额"],
    "fee_type": ["费用类型", "费用名称", "费用项"],
    "date": ["业务日期", "日期"],
    "waybill": ["运单号", "业务单号"],
}


def _norm_pn(v) -> str:
    """采购单号归一化：去空格；Excel 数字转字符串的 160014397501255.0 还原成整数串。"""
    s = str(v or "").strip().replace(" ", "")
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s


def _parse_freight_bill(wb) -> dict:
    """读运输账单：按采购单号汇总「结算金额」，并统计费用类型。

    - 只认含「采购单号 + 结算金额」表头的工作表（账单首页「汇总页」没有表头会自动跳过）；
    - 一个采购单常有多行（转运费 / 入仓服务费 / 保价 / 退货…），逐行累加；
    - 返回 {by_po: {单号: {total, by_type, waybills, dates}}, by_type, sheets, rows}。
    """
    by_po: dict[str, dict] = {}
    by_type: dict[str, float] = {}
    used: list[str] = []
    row_count = 0
    for name in wb.sheetnames:
        rows = _sheet_rows(wb[name])
        mapping, start = _detect_header(rows, FREIGHT_ALIASES)
        if not mapping.get("purchase_no") or "amount" not in mapping:
            continue
        used.append(name)
        for row in rows[start:]:
            pn = _norm_pn(_cell(row, mapping.get("purchase_no")))
            if not pn:
                continue
            amt = _to_float(_cell(row, mapping.get("amount")), 0.0)
            fee = _cell(row, mapping.get("fee_type")).strip() or "运费"
            item = by_po.setdefault(pn, {"total": 0.0, "by_type": {}, "waybills": [], "dates": []})
            item["total"] = round(item["total"] + amt, 2)
            item["by_type"][fee] = round(item["by_type"].get(fee, 0.0) + amt, 2)
            wb_no = _cell(row, mapping.get("waybill")).strip()
            if wb_no and wb_no not in item["waybills"]:
                item["waybills"].append(wb_no)
            d = _cell(row, mapping.get("date"))[:10]
            if d:
                item["dates"].append(d)
            by_type[fee] = round(by_type.get(fee, 0.0) + amt, 2)
            row_count += 1
    return {"by_po": by_po, "by_type": by_type, "sheets": used, "rows": row_count}


def _bill_records_map(db: Session) -> dict[str, list[WarehouseIn]]:
    """入仓记录按采购单号分组（只取有采购单号的）。"""
    out: dict[str, list[WarehouseIn]] = {}
    for r in db.execute(select(WarehouseIn)).scalars():
        pn = _norm_pn(r.purchase_no)
        if pn:
            out.setdefault(pn, []).append(r)
    return out


@router.post("/freight/preview")
def freight_preview(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """解析运输账单，按采购单号对上入仓记录，返回预览（含未命中清单与费用类型明细）。"""
    wb = _load_workbook(file)
    try:
        bill = _parse_freight_bill(wb)
    finally:
        wb.close()
    if not bill["by_po"]:
        raise HTTPException(400, "没在文件里找到「采购单号 + 结算金额」两列，请确认上传的是运输转运费账单")
    by_pn = _bill_records_map(db)
    matched, unmatched = [], []
    for pn, info in sorted(bill["by_po"].items(), key=lambda kv: -kv[1]["total"]):
        rs = by_pn.get(pn) or []
        if not rs:
            unmatched.append({
                "purchase_no": pn, "total": round(info["total"], 2),
                "by_type": info["by_type"], "waybills": info["waybills"][:3],
            })
            continue
        bags = round(sum(float(r.quantity or 0) for r in rs), 4)
        matched.append({
            "purchase_no": pn,
            "total": round(info["total"], 2),
            "by_type": info["by_type"],
            "waybills": info["waybills"][:3],
            "record_count": len(rs),
            "bags": bags,
            "per_bag": round(info["total"] / bags, 4) if bags else 0.0,
            "old_freight_total": round(sum(float(r.freight_total or 0) for r in rs), 2),
            "records": [
                {
                    "id": r.id, "code": r.code, "date": r.date, "product_name": r.product_name,
                    "quantity": r.quantity, "freight": r.freight,
                    "old_freight_total": round(float(r.freight_total or 0), 2),
                    "freight_source": (getattr(r, "freight_source", "") or ""),
                }
                for r in sorted(rs, key=lambda x: -float(x.quantity or 0))
            ],
        })
    fee_types = [{"name": k, "amount": round(v, 2)} for k, v in sorted(bill["by_type"].items(), key=lambda kv: -kv[1])]
    return {
        "sheet": bill["sheets"][0] if bill["sheets"] else "",
        "sheets": bill["sheets"],
        "rows": bill["rows"],
        "fee_types": fee_types,
        "purchase_orders": matched,
        "unmatched_excel": unmatched,
        "unmatched_record_count": sum(1 for pn in by_pn if pn not in bill["by_po"]),
        "totals": {
            "purchase_orders": len(matched),
            "records": sum(x["record_count"] for x in matched),
            "bags": round(sum(x["bags"] for x in matched), 4),
            "amount": round(sum(x["total"] for x in matched), 2),
            "old_freight": round(sum(x["old_freight_total"] for x in matched), 2),
            "unmatched_excel": len(unmatched),
        },
    }


class FreightApplyItem(BaseModel):
    purchase_no: str
    total: float


class FreightApplyIn(BaseModel):
    items: list[FreightApplyItem] = []


@router.post("/freight/apply")
def freight_apply(data: FreightApplyIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """按账单金额重算命中采购单的运费：同一采购单多条记录按袋数分摊，尾差给袋数最多的一条。

    只改命中的记录，未命中的保持「按入仓品资料每袋运费」不动；重算过的记录打上 freight_source='actual'。
    """
    if not data.items:
        raise HTTPException(400, "没有可重算的采购单")
    by_pn = _bill_records_map(db)
    updated, orders = 0, 0
    old_sum = new_sum = 0.0
    detail = []
    for it in data.items:
        pn = _norm_pn(it.purchase_no)
        rs = by_pn.get(pn) or []
        if not rs:
            continue
        bags = sum(float(r.quantity or 0) for r in rs)
        if bags <= 0:
            continue
        total = round(float(it.total or 0), 2)
        alloc = [round(total * float(r.quantity or 0) / bags, 2) for r in rs]
        diff = round(total - sum(alloc), 2)
        if diff:   # 四舍五入的尾差补到袋数最多的一条，保证分摊合计 = 账单金额
            k = max(range(len(rs)), key=lambda i: float(rs[i].quantity or 0))
            alloc[k] = round(alloc[k] + diff, 2)
        for r, amt in zip(rs, alloc):
            old_sum += float(r.freight_total or 0)
            r.freight_total = amt
            r.freight = round(amt / float(r.quantity or 1), 6)
            r.freight_source = "actual"
            r.profit = round(float(r.amount or 0) - float(r.cogs or 0) - amt - float(r.pack_cost or 0)
                             - float(getattr(r, "fixed_total", 0.0) or 0.0), 2)
            new_sum += amt
            updated += 1
        orders += 1
        detail.append({"purchase_no": pn, "records": len(rs), "bags": round(bags, 4), "total": total})
    if not updated:
        raise HTTPException(400, "没有找到可重算的入仓记录（采购单号对不上）")
    db.commit()
    return {
        "ok": True, "purchase_orders": orders, "records": updated,
        "old_freight": round(old_sum, 2), "new_freight": round(new_sum, 2),
        "freight_delta": round(new_sum - old_sum, 2),
        "profit_delta": round(old_sum - new_sum, 2),
        "detail": detail,
    }
