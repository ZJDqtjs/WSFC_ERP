"""鲜货现采需求演算与采货表解析引擎（纯 Python + openpyxl，零 pandas 依赖）。

完整对齐《每日上午库存及订单需求统计.py》全部业务规则：
1. 过滤作废单（状态含 作废/取消/关闭，或卖家备注含 订单已取消/转到待审核/发货失败/发货后取消）；
2. 展开「商品信息」字段（支持多商品、*N盒、*N件、规格剥离、包浆豆腐按盒、天麻/大香芋头按斤、粒优先于 g）；
3. 雪莲果按店铺加品牌前缀（京鲜生 / 京地达）、甜龙笋按 500g+ 拆大/小果、红黑土豆混合 50/50 拆分；
4. 按订货单板式（_ORDER_LAYOUT）输出订货单 + 板式外新增品类自动追加；
5. 导出与原脚本一致的 3-Sheet Excel（需求统计 / 订货单 / 作废单）；
6. 解析人工填写好的「采货表/订货单」Excel，提取各品类剩余「库存/公斤」（留空=默认清零）供昨日自动盘点。
"""
from __future__ import annotations

import io
import math
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

OUT_SHEET_STATS = "需求统计"
OUT_SHEET_ORDER = "订货单"
OUT_SHEET_VOID = "作废单"

_STORE_BRAND = {
    "梓云茶蔬菜源头直发京东自营专区": "京鲜生",
    "沛沛佳蔬菜源头直发京东自营专区": "京地达",
}

_VOID_STATUS_KEYS = ("作废", "取消", "关闭")
_VOID_NOTE_KEYS = ("订单已取消", "转到待审核", "发货失败", "发货后取消")

_CATEGORY_MAP: dict[tuple[str, float | None], tuple[str, float | None]] = {
    # 佛手柑（个单位，按个数统计）
    ("佛手柑果王", None): ("佛手柑2斤+", 1.0),
    ("佛手柑特大果", None): ("佛手柑800+", 0.8),
    ("佛手柑大果", None): ("佛手柑600+", 0.6),
    ("佛手柑中果", None): ("佛手柑400+", 0.4),
    # 根茎类
    ("黑紫土豆", None): ("黑紫土豆", None),
    ("黑紫土豆", 80.0): ("七彩土豆", None),
    # 甜龙笋
    ("甜龙笋大果", None): ("甜笋500+", None),
    ("甜龙笋小果", None): ("甜笋300+", None),
    # 洋蓟
    ("新鲜洋蓟", 100.0): ("洋蓟100+", None),
    ("新鲜洋蓟", 150.0): ("洋蓟150+", None),
    ("新鲜洋蓟", 200.0): ("洋蓟200+", None),
    # 西红柿 / 马蹄番茄
    ("西红柿", 120.0): ("西红柿120+", None),
    ("马蹄番茄", 180.0): ("马蹄番茄180+", None),
    # 其他蔬菜/水果
    ("人参果中果", None): ("人参果", None),
    ("人参果大果", None): ("人参果", None),
    ("人参果特大果", None): ("人参果", None),
    ("小米辣", None): ("小米辣", None),
    ("小花糯玉米", None): ("小花糯玉米", None),
    ("拇指小玉米", None): ("拇指小玉米", None),
    ("新鲜玉米笋", None): ("玉米笋", None),
    ("新鲜芦笋", None): ("芦笋", None),
    ("玉米段", None): ("玉米段", None),
    ("玉米粒", None): ("玉米粒", None),
    ("紫拇指玉米", None): ("紫拇指玉米", None),
    ("紫皮独头蒜中果", None): ("独头蒜", None),
    ("紫皮独头蒜大果", None): ("独头蒜", None),
    ("独头蒜中果", None): ("独头蒜", None),
    ("独头蒜大果", None): ("独头蒜", None),
    ("京鲜生五指毛桃", None): ("五指毛桃", None),
    ("京鲜生鸡骨草", None): ("鸡骨草", None),
    ("新鲜香蕈菌", None): ("香蕈", None),
    ("水果玉米", None): ("水果玉米", None),
    ("石斛鲜条", None): ("石斛", None),
    ("水果西芹", None): ("西芹", None),
    ("京喜红皮土豆", None): ("红皮土豆80+", None),
    ("京喜红皮土豆(带箱)", None): ("红皮土豆80+", None),
    ("京喜黑紫土豆", None): ("黑紫土豆", None),
    ("牛奶芋头＋", None): ("牛奶芋头", None),
    ("新鲜天麻", None): ("天麻大果", None),
    ("新鲜有机天麻", None): ("有机天麻", None),
    ("有机天麻", None): ("有机天麻", None),
    ("大香芋头", None): ("云南大香芋头", None),
    ("红皮土豆", 100.0): ("红皮土豆100+", None),
    ("红皮土豆", 200.0): ("红皮土豆200+", None),
    ("红皮土豆", 80.0): ("红皮土豆80+", None),
}

_ORDER_LAYOUT: list[tuple[str, float]] = [
    ("冰糖橙", 0.9),
    ("芦笋", 0.95),
    ("黑紫土豆", 0.9),
    ("西芹", 0.9),
    ("佛手柑600+", 1.0),
    ("佛手柑800+", 1.0),
    ("佛手柑2斤+", 1.0),
    ("葫芦大果", 1.0),
    ("四合一蔬菜套餐", 0.9),
    ("草莓番茄", 0.9),
    ("老味道番茄", 0.9),
    ("山东彩椒(单果200+)", 0.9),
    ("山东彩椒(单果160+)", 0.9),
    ("山东彩椒(单果120+)", 0.9),
    ("山东彩椒(单果100+)", 0.9),
    ("新鲜金耳菌", 1.0),
    ("新鲜黑牛肝菌", 1.0),
    ("牛奶芋头", 0.9),
    ("石屏包浆豆腐", 1.0),
    ("紫罗兰番茄", 1.0),
    ("葫芦中果", 1.0),
]

_UNIT_ORDER = {"个": 0, "粒": 1, "盒": 2, "件": 3, "斤": 4, "g": 5}


def _norm_spec(name: str) -> str:
    return re.sub(r"\*(\d+)盒$", r"\1盒", str(name or "").strip())


def parse_info(info: Any) -> list[tuple[str, int]]:
    if info is None:
        return []
    s = str(info).strip()
    if not s or s.lower() == "nan":
        return []
    items: list[tuple[str, int]] = []
    for part in re.split(r"[,，]", s):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(?:\d+\.)?(.+?)\*(\d+)盒$", part)
        if m:
            items.append((_norm_spec(m.group(1)) + m.group(2) + "盒", 1))
            continue
        m = re.match(r"^(?:\d+\.)?(.+?)\*(\d+)(?:件)?$", part)
        if m:
            items.append((_norm_spec(m.group(1)), int(m.group(2))))
        else:
            name = _norm_spec(re.sub(r"^\d+\.", "", part))
            if name:
                items.append((name, 1))
    return items


def _extract_fruit_weight(code: str) -> float | None:
    s = str(code or "")
    m = re.search(r"(\d+(?:\.\d+)?)g\+", s)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+(?:\.\d+)?)g", s)
    if m:
        return float(m.group(1))
    return None


def extract_spec(code: str) -> tuple[float, str]:
    s = str(code or "")
    if "包浆豆腐" in s:
        m = re.search(r"(\d+(?:\.\d+)?)盒", s)
        return (float(m.group(1)) if m else 1.0), "盒"
    if "天麻" in s:
        m = re.search(r"(\d+(?:\.\d+)?)斤", s)
        if m:
            return float(m.group(1)), "斤"
        m = re.search(r"(\d+(?:\.\d+)?)个", s)
        if m:
            return float(m.group(1)), "斤"
        m = re.search(r"(\d+(?:\.\d+)?)g", s)
        if m:
            return float(m.group(1)) / 500.0, "斤"
        return 1.0, "斤"
    if "大香芋头" in s:
        m = re.search(r"(\d+(?:\.\d+)?)斤", s)
        if m:
            return float(m.group(1)), "斤"
        m = re.search(r"(\d+(?:\.\d+)?)个", s)
        if m:
            return float(m.group(1)), "斤"
        m = re.search(r"(\d+(?:\.\d+)?)g", s)
        if m:
            return float(m.group(1)) / 500.0, "斤"
        return 1.0, "斤"
    m = re.search(r"(\d+(?:\.\d+)?)个$", s)
    if m:
        return float(m.group(1)), "个"
    m = re.search(r"(\d+(?:\.\d+)?)粒", s)
    if m:
        return float(m.group(1)), "粒"
    m = re.search(r"(\d+(?:\.\d+)?)盒", s)
    if m:
        return float(m.group(1)), "盒"
    m = re.search(r"(\d+(?:\.\d+)?)斤", s)
    if m:
        return float(m.group(1)), "斤"
    m = re.search(r"(\d+(?:\.\d+)?)g\+?$", s)
    if m:
        return float(m.group(1)), "g"
    return 1.0, "件"


def extract_category(code: str) -> str:
    orig = str(code or "")
    s = orig
    if "有机天麻" in s:
        return "新鲜有机天麻" if "新鲜" in s else "有机天麻"
    if "天麻" in s:
        return "新鲜天麻"
    if "大香芋头" in s:
        return "大香芋头"
    s = re.sub(r"(\d+(?:\.\d+)?)g\+?", "", s)
    s = re.sub(r"(\d+(?:\.\d+)?)斤装?", "", s)
    s = re.sub(r"(\d+(?:\.\d+)?)盒", "", s)
    s = re.sub(r"(\d+(?:\.\d+)?)个", "", s)
    s = re.sub(r"(\d+(?:\.\d+)?)粒装?", "", s)
    s = re.sub(r"净重", "", s)
    s = s.replace("*", "").strip()
    s = re.sub(r"[（(]\s*[)）]", "", s).rstrip("（( ")
    if s == "甜龙笋":
        w = _extract_fruit_weight(orig)
        if w is not None:
            s = "甜龙笋大果" if w >= 500 else "甜龙笋小果"
    return s


def apply_store_brand(cat: str, brand: str) -> str:
    if brand and "雪莲果" in str(cat):
        return brand + str(cat)
    return cat


def to_jin(amount: float, unit: str) -> tuple[float, str]:
    if unit in ("个", "粒", "盒", "件"):
        return amount, unit
    if unit == "斤":
        return amount, "斤"
    if unit == "g":
        return amount / 500.0, "斤"
    return amount, unit


def _map_to_order_item(cat: str, fw: float | None) -> tuple[str, float | None]:
    if (cat, fw) in _CATEGORY_MAP:
        return _CATEGORY_MAP[(cat, fw)]
    if (cat, None) in _CATEGORY_MAP:
        return _CATEGORY_MAP[(cat, None)]
    if "彩椒" in str(cat) and fw:
        return f"山东彩椒(单果{int(fw)}+)", None
    return cat, None


def _row_to_kg(unit: str, qty: float, order_cat: str, fruit_kg: float | None) -> float:
    if str(order_cat).startswith("佛手柑"):
        return qty
    if unit == "斤":
        return qty / 2.0
    if unit == "g":
        return qty / 1000.0
    if unit in ("个", "盒", "件"):
        if fruit_kg and fruit_kg > 0:
            return qty * fruit_kg
        return qty
    if unit == "粒":
        return qty
    return qty


def excel_roundup_zero(x: float) -> int:
    """与 Excel ROUNDUP(x, 0) 完全一致（远离 0 取整：1.1->2，-3.68->-4）。"""
    if abs(x) < 1e-9:
        return 0
    return math.ceil(x - 1e-9) if x > 0 else -math.ceil(-x - 1e-9)


def compute_demand_qty(order_qty: float | None, stock_qty: float | None, yield_rate: float | None) -> int | None:
    o = float(order_qty or 0.0)
    s = float(stock_qty or 0.0)
    if (order_qty is None or order_qty == "") and s == 0:
        return None
    if not yield_rate or float(yield_rate) <= 0:
        return None
    return excel_roundup_zero((o - s) / float(yield_rate))


def _fmt_qty(v: float) -> int | float:
    fv = round(float(v), 4)
    return int(round(fv)) if abs(fv - round(fv)) < 1e-6 else round(fv, 2)


def _parse_iso_date(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    m = re.search(r"(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def _prev_day_iso(iso_d: str) -> str:
    try:
        d = date.fromisoformat(iso_d)
        return (d - timedelta(days=1)).isoformat()
    except Exception:
        return (date.today() - timedelta(days=1)).isoformat()


def _is_void_row(status: str, seller_note: str) -> bool:
    st = str(status or "").strip()
    nt = str(seller_note or "").strip()
    if st and any(k in st for k in _VOID_STATUS_KEYS):
        return True
    if nt and any(k in nt for k in _VOID_NOTE_KEYS):
        return True
    return False


def _to_float_or_none(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        if math.isnan(val):
            return None
        return float(val)
    s = str(val).strip().replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_sales_outbound_excel(
    raw_bytes: bytes,
    yield_overrides: dict[str, float] | None = None,
) -> dict:
    """解析聚水潭《销售出库单_*.xlsx》，输出需求统计、订货单行与作废单。"""
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    ws.reset_dimensions()

    rows_iter = ws.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if not header_row:
        wb.close()
        raise ValueError("表格为空，无法解析订单")
    headers = [str(c or "").strip() for c in header_row]
    col_idx = {h: i for i, h in enumerate(headers) if h}
    if "商品信息" not in col_idx:
        wb.close()
        raise ValueError("未找到「商品信息」列，请上传聚水潭导出的销售出库单 .xlsx")

    def cell(row: tuple, name: str) -> Any:
        i = col_idx.get(name)
        return row[i] if (i is not None and i < len(row)) else None

    id_col = "出仓单号" if "出仓单号" in col_idx else ("出库单号" if "出库单号" in col_idx else "")
    valid_count = 0
    void_rows: list[dict] = []
    expanded: list[dict] = []
    first_date_iso = ""

    for row in rows_iter:
        if not any(v is not None and str(v).strip() != "" for v in row):
            continue
        status = str(cell(row, "状态") or "").strip()
        seller_note = str(cell(row, "卖家备注") or "").strip()
        if _is_void_row(status, seller_note):
            void_rows.append({
                "order_no": str(cell(row, id_col) or "") if id_col else "",
                "out_date": str(cell(row, "出库日期") or ""),
                "status": status,
                "store": str(cell(row, "店铺名称") or ""),
                "goods_info": str(cell(row, "商品信息") or ""),
                "buyer": str(cell(row, "买家账号") or ""),
                "seller_note": seller_note,
            })
            continue
        valid_count += 1
        out_date_raw = cell(row, "出库日期")
        if not first_date_iso:
            first_date_iso = _parse_iso_date(out_date_raw)
        store = str(cell(row, "店铺名称") or "").strip()
        brand = _STORE_BRAND.get(store, "")
        for name, qty in parse_info(cell(row, "商品信息")):
            spec_qty, unit = extract_spec(name)
            cat = apply_store_brand(extract_category(name), brand)
            fw = _extract_fruit_weight(name)
            order_cat, fruit_kg = _map_to_order_item(cat, fw)
            raw_demand = qty * spec_qty
            kg = _row_to_kg(unit, raw_demand, order_cat, fruit_kg)
            expanded.append({
                "code": name,
                "qty": qty,
                "spec_qty": spec_qty,
                "unit": unit,
                "cat": cat,
                "fw": fw,
                "order_cat": order_cat,
                "fruit_kg": fruit_kg,
                "raw_demand": raw_demand,
                "kg": kg,
            })
    wb.close()

    date_iso = first_date_iso or date.today().isoformat()
    date_slash = date_iso.replace("-", "/")
    stocktake_date = _prev_day_iso(date_iso)

    if not expanded:
        return {
            "date_str": date_iso,
            "date_slash": date_slash,
            "stocktake_date": stocktake_date,
            "order_count": valid_count,
            "expanded_count": 0,
            "unique_code_count": 0,
            "void_count": len(void_rows),
            "void_rows": void_rows,
            "defaulted_unit_codes": [],
            "extra_categories": [],
            "order_items": [],
            "spec_detail": [],
            "grouped": [],
        }

    # 1) 大类汇总与最终单位
    by_cat_rows: dict[str, list[dict]] = defaultdict(list)
    defaulted_codes: list[str] = []
    seen_def: set[str] = set()
    for r in expanded:
        by_cat_rows[r["cat"]].append(r)
        if r["unit"] == "件" and r["code"] not in seen_def:
            seen_def.add(r["code"])
            defaulted_codes.append(r["code"])

    grouped: list[dict] = []
    cat_unit_map: dict[str, str] = {}
    cat_total_str_map: dict[str, str] = {}
    for cat, sub in by_cat_rows.items():
        unit_counts = Counter(x["unit"] for x in sub)
        mode_unit = unit_counts.most_common(1)[0][0]
        units_in_cat = set(unit_counts.keys())
        if mode_unit in ("个", "粒", "盒", "件"):
            total_val = sum(x["raw_demand"] for x in sub)
            final_unit = mode_unit
        elif len(units_in_cat) > 1:
            total_val = round(sum(to_jin(x["raw_demand"], x["unit"])[0] for x in sub), 2)
            final_unit = "斤"
        else:
            total_val = sum(x["raw_demand"] for x in sub)
            final_unit = mode_unit
        fv = _fmt_qty(total_val)
        cat_unit_map[cat] = final_unit
        cat_total_str_map[cat] = f"{fv}{final_unit}"
        grouped.append({
            "cat": cat,
            "qty": fv,
            "unit": final_unit,
            "qty_with_unit": f"{fv}{final_unit}",
        })
    grouped.sort(key=lambda g: (_UNIT_ORDER.get(g["unit"], 99), g["cat"]))

    # 2) 规格小类明细
    spec_buckets: dict[tuple[str, str, str, float], int] = defaultdict(int)
    for r in expanded:
        spec_buckets[(r["cat"], r["code"], r["unit"], r["spec_qty"])] += int(r["qty"])
    spec_detail: list[dict] = []
    for (cat, code, s_unit, spec_qty), pkg_total in spec_buckets.items():
        raw_q = pkg_total * spec_qty
        final_u = cat_unit_map.get(cat, s_unit)
        if s_unit == "g" and final_u == "斤":
            conv_q, disp_u = raw_q / 500.0, "斤"
        else:
            conv_q, disp_u = raw_q, s_unit
        cq = _fmt_qty(conv_q)
        spec_detail.append({
            "cat": cat,
            "code": code,
            "unit": disp_u,
            "spec_qty": _fmt_qty(spec_qty),
            "pkg_total": pkg_total,
            "spec_demand": f"{cq}{disp_u}",
            "cat_total": cat_total_str_map.get(cat, ""),
        })
    spec_detail.sort(key=lambda s: (_UNIT_ORDER.get(cat_unit_map.get(s["cat"], ""), 99), s["cat"], s["code"]))

    # 3) 订货单品类聚合（含红黑土豆混合 50/50 拆分）
    order_agg: dict[str, float] = defaultdict(float)
    for r in expanded:
        if "红黑土豆混合" in str(r["cat"]):
            half = r["kg"] / 2.0
            order_agg["黑紫土豆"] += half
            order_agg["红皮土豆80+"] += half
        else:
            order_agg[r["order_cat"]] += r["kg"]

    overrides = yield_overrides or {}
    order_items: list[dict] = []
    layout_cats = set()
    for cat_name, default_yr in _ORDER_LAYOUT:
        layout_cats.add(cat_name)
        yr = float(overrides.get(cat_name, default_yr) or default_yr)
        ov = order_agg.get(cat_name, 0.0)
        is_piece = cat_name.startswith("佛手柑")
        if ov == 0:
            order_val: int | float | None = None
        elif is_piece:
            order_val = int(round(ov))
        else:
            order_val = _fmt_qty(ov)
        demand = compute_demand_qty(order_val, None, yr)
        order_items.append({
            "date": date_slash,
            "category": cat_name,
            "stock_qty": None,
            "stock_provided": False,
            "order_qty": order_val,
            "yield_rate": yr,
            "demand_qty": demand,
            "remark": "",
            "in_layout": True,
        })

    extra_categories: list[str] = []
    for cat in sorted(set(order_agg.keys()) - layout_cats):
        ov = order_agg.get(cat, 0.0)
        if ov == 0 or not str(cat).strip():
            continue
        is_piece = cat.startswith("佛手柑")
        order_val = int(round(ov)) if is_piece else _fmt_qty(ov)
        yr_raw = overrides.get(cat)
        yr_val = float(yr_raw) if (yr_raw is not None and float(yr_raw) > 0) else None
        demand = compute_demand_qty(order_val, None, yr_val)
        order_items.append({
            "date": date_slash,
            "category": cat,
            "stock_qty": None,
            "stock_provided": False,
            "order_qty": order_val,
            "yield_rate": yr_val,
            "demand_qty": demand,
            "remark": "",
            "in_layout": False,
        })
        extra_categories.append(cat)

    return {
        "date_str": date_iso,
        "date_slash": date_slash,
        "stocktake_date": stocktake_date,
        "order_count": valid_count,
        "expanded_count": len(expanded),
        "unique_code_count": len({r["code"] for r in expanded}),
        "void_count": len(void_rows),
        "void_rows": void_rows,
        "defaulted_unit_codes": defaulted_codes,
        "extra_categories": extra_categories,
        "order_items": order_items,
        "spec_detail": spec_detail,
        "grouped": grouped,
    }


def parse_procurement_sheet(raw_bytes: bytes) -> dict:
    """解析人工填写好的「采货表 / 订货单」Excel（支持 订货单 sheet 或任意含 品类+库存 列的首表）。

    规则：
    - 「库存/公斤」填了数值（含 0）→ stock_provided=True, stock_qty=float；
    - 「库存/公斤」为空白 → stock_provided=False, stock_qty=None（自动盘点时默认昨日清零）。
    """
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    target_ws = None
    header_row_idx = -1
    col_map: dict[str, int] = {}

    sheet_order = ([OUT_SHEET_ORDER] if OUT_SHEET_ORDER in wb.sheetnames else []) + [
        s for s in wb.sheetnames if s != OUT_SHEET_ORDER
    ]
    for sname in sheet_order:
        ws = wb[sname]
        ws.reset_dimensions()
        for r_i, row in enumerate(ws.iter_rows(max_row=8, values_only=True), start=1):
            cells = [str(c or "").strip() for c in row]
            cmap: dict[str, int] = {}
            for idx, txt in enumerate(cells):
                t = txt.replace(" ", "")
                if not t:
                    continue
                if t == "日期" and "date" not in cmap:
                    cmap["date"] = idx
                elif t in ("品类", "品名", "商品", "名称") and "category" not in cmap:
                    cmap["category"] = idx
                elif ("库存" in t) and "stock" not in cmap:
                    cmap["stock"] = idx
                elif ("订单" in t) and "order" not in cmap:
                    cmap["order"] = idx
                elif ("出品率" in t or "出成率" in t) and "yield" not in cmap:
                    cmap["yield"] = idx
                elif ("需求" in t) and "demand" not in cmap:
                    cmap["demand"] = idx
                elif ("备注" in t) and "remark" not in cmap:
                    cmap["remark"] = idx
            if "category" in cmap and "stock" in cmap:
                target_ws = ws
                header_row_idx = r_i
                col_map = cmap
                break
        if target_ws is not None:
            break

    if target_ws is None:
        wb.close()
        raise ValueError("未找到含「品类」与「库存/公斤」表头的采货表，请检查 Excel 格式")

    def get_c(row: tuple, key: str) -> Any:
        i = col_map.get(key)
        return row[i] if (i is not None and i < len(row)) else None

    items: list[dict] = []
    first_date_iso = ""
    target_ws.reset_dimensions()
    for r_i, row in enumerate(target_ws.iter_rows(min_row=header_row_idx + 1, values_only=True), start=header_row_idx + 1):
        cat = str(get_c(row, "category") or "").strip()
        if not cat or cat in ("合计", "总计"):
            continue
        d_iso = _parse_iso_date(get_c(row, "date"))
        if d_iso and not first_date_iso:
            first_date_iso = d_iso
        stock_val = _to_float_or_none(get_c(row, "stock"))
        order_val = _to_float_or_none(get_c(row, "order"))
        yield_val = _to_float_or_none(get_c(row, "yield"))
        demand_val = _to_float_or_none(get_c(row, "demand"))
        if demand_val is None and order_val is not None and yield_val:
            demand_val = compute_demand_qty(order_val, stock_val, yield_val)
        remark = str(get_c(row, "remark") or "").strip()
        items.append({
            "date": (d_iso or first_date_iso or date.today().isoformat()).replace("-", "/"),
            "category": cat,
            "stock_qty": _fmt_qty(stock_val) if stock_val is not None else None,
            "stock_provided": stock_val is not None,
            "order_qty": _fmt_qty(order_val) if order_val is not None else None,
            "yield_rate": round(yield_val, 4) if yield_val is not None else None,
            "demand_qty": int(round(demand_val)) if demand_val is not None else None,
            "remark": remark,
        })
    wb.close()

    date_iso = first_date_iso or date.today().isoformat()
    return {
        "date_str": date_iso,
        "date_slash": date_iso.replace("-", "/"),
        "stocktake_date": _prev_day_iso(date_iso),
        "sheet_name": target_ws.title,
        "row_count": len(items),
        "filled_stock_count": sum(1 for x in items if x["stock_provided"]),
        "blank_stock_count": sum(1 for x in items if not x["stock_provided"]),
        "order_items": items,
    }


def build_demand_workbook(
    order_items: list[dict],
    spec_detail: list[dict],
    void_rows: list[dict],
    date_str: str = "",
) -> bytes:
    """生成与《每日上午库存及订单需求统计.py》完全一致的 3-Sheet Excel 文件。"""
    wb = openpyxl.Workbook()
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor="4472C4")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    summary_fill = PatternFill("solid", fgColor="FCE4D6")
    summary_font = Font(bold=True)

    # Sheet 1: 需求统计
    ws = wb.active
    ws.title = OUT_SHEET_STATS
    wb_headers = ["大类名称", "规格编码", "单位", "每包规格", "包裹总数", "需求量(带单位)", "大类", "总需求量"]
    for c, h in enumerate(wb_headers, start=1):
        cell = ws.cell(row=1, column=c, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center
        cell.border = border
    row_i = 2
    for r in spec_detail or []:
        cat = r.get("cat", "")
        vals = [
            cat, r.get("code", ""), r.get("unit", ""), r.get("spec_qty", ""),
            r.get("pkg_total", ""), r.get("spec_demand", ""), cat, r.get("cat_total", ""),
        ]
        for c, v in enumerate(vals, start=1):
            cell = ws.cell(row=row_i, column=c, value=v)
            cell.border = border
            cell.alignment = center
            if wb_headers[c - 1] in ("大类", "总需求量"):
                cell.fill = summary_fill
                cell.font = summary_font
        row_i += 1

    # 合并同大类列（1, 7, 8）
    cats = [r.get("cat", "") for r in (spec_detail or [])]
    n = len(cats)
    i = 0
    while i < n:
        j = i
        while j < n and cats[j] == cats[i]:
            j += 1
        if j - i > 1:
            sr, er = 2 + i, 2 + j - 1
            for col in (1, 7, 8):
                ws.merge_cells(start_row=sr, start_column=col, end_row=er, end_column=col)
                ws.cell(row=sr, column=col).alignment = center
                for rr in range(sr, er + 1):
                    ws.cell(row=rr, column=col).border = border
        i = j

    for idx, w in enumerate([18, 22, 8, 12, 12, 16, 18, 16], start=1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.row_dimensions[1].height = 28
    for rr in range(2, row_i):
        ws.row_dimensions[rr].height = 22

    # Sheet 2: 订货单
    ws2 = wb.create_sheet(title=OUT_SHEET_ORDER)
    ws2.merge_cells(start_row=1, start_column=1, end_row=1, end_column=7)
    title_cell = ws2.cell(row=1, column=1, value="现采鲜货")
    title_cell.alignment = center
    title_cell.font = Font(bold=True, size=14)
    for c in range(1, 8):
        ws2.cell(row=1, column=c).border = border

    headers2 = ["日期", "品类", "库存/公斤", "订单/公斤", "出品率", "需求/公斤", "备注"]
    for c, h in enumerate(headers2, start=1):
        cell = ws2.cell(row=2, column=c, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center
        cell.border = border

    date_slash = (date_str or date.today().isoformat()).replace("-", "/")
    for idx, item in enumerate(order_items or []):
        r = 3 + idx
        c1 = ws2.cell(row=r, column=1, value=item.get("date") or date_slash)
        c1.border = border
        c1.alignment = center

        c2 = ws2.cell(row=r, column=2, value=item.get("category") or "")
        c2.border = border
        c2.alignment = center

        sq = item.get("stock_qty")
        c3 = ws2.cell(row=r, column=3, value="" if (sq is None or sq == "") else sq)
        c3.border = border
        c3.alignment = center

        oq = item.get("order_qty")
        c4 = ws2.cell(row=r, column=4, value="" if (oq is None or oq == "") else oq)
        c4.border = border
        c4.alignment = center

        yr = item.get("yield_rate")
        c5 = ws2.cell(row=r, column=5, value="" if (yr is None or yr == "") else float(yr))
        c5.border = border
        c5.alignment = center
        if yr is not None and yr != "" and float(yr) > 0:
            c5.number_format = "0.00"

        c6 = ws2.cell(row=r, column=6)
        if yr is not None and yr != "" and float(yr) > 0:
            c6.value = f'=IF(AND(D{r}="",N(C{r})=0),"",IF(E{r}=0,0,ROUNDUP((D{r}-N(C{r}))/E{r},0)))'
        else:
            c6.value = ""
        c6.border = border
        c6.alignment = center
        c6.number_format = "0"

        c7 = ws2.cell(row=r, column=7, value=item.get("remark") or "")
        c7.border = border
        c7.alignment = left
        ws2.row_dimensions[r].height = 22

    for idx, w in enumerate([12, 18, 10, 10, 10, 10, 20], start=1):
        ws2.column_dimensions[get_column_letter(idx)].width = w
    ws2.row_dimensions[1].height = 32
    ws2.row_dimensions[2].height = 28
    ws2.freeze_panes = "A3"

    # Sheet 3: 作废单
    if void_rows:
        ws3 = wb.create_sheet(title=OUT_SHEET_VOID)
        v_headers = ["出仓单号", "出库日期", "状态", "店铺名称", "商品信息", "买家账号", "卖家备注"]
        v_keys = ["order_no", "out_date", "status", "store", "goods_info", "buyer", "seller_note"]
        void_fill = PatternFill("solid", fgColor="C00000")
        void_font = Font(bold=True, color="FFFFFF", size=11)
        for c, h in enumerate(v_headers, start=1):
            cell = ws3.cell(row=1, column=c, value=h)
            cell.fill = void_fill
            cell.font = void_font
            cell.alignment = center
            cell.border = border
        for ri, vr in enumerate(void_rows, start=2):
            for ci, k in enumerate(v_keys, start=1):
                cell = ws3.cell(row=ri, column=ci, value=vr.get(k, ""))
                cell.border = border
                cell.alignment = left
            ws3.row_dimensions[ri].height = 22
        for idx, w in enumerate([18, 14, 10, 16, 40, 18, 24], start=1):
            ws3.column_dimensions[get_column_letter(idx)].width = w
        ws3.row_dimensions[1].height = 28
        ws3.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
