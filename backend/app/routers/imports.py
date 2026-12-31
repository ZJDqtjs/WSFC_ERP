"""批量导入：模板下载、商品/入库/出库导入、聚水潭出库单解析与商品编码关联。"""
import difflib
import io
import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from openpyxl import Workbook, load_workbook
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..brush import BRUSH_WAREHOUSES, DEFAULT_BRUSH_FEE, is_brush_warehouse
from ..database import get_current_key, get_db, get_sessionmaker, get_warehouses
from ..jst import settings as jst_settings
from ..models import CodeMapping, Deduction, PackRule, Product, User
from .ai import _chat, _extract_json, _llm_config
from ..services import (
    create_inbound,
    create_outbound,
    default_conversions,
    find_product_by_code,
    fmt_qty,
    recompute_product,
    resolve_product,
    unit_to_base,
    warehouse_tokens,
)

router = APIRouter(prefix="/api", tags=["import"])

# 导入模版文件目录（backend/docs）
DOCS_DIR = Path(__file__).resolve().parent.parent.parent / "docs"

WEIGHT_UNITS = {"克": 1.0, "g": 1.0, "斤": 500.0, "公斤": 1000.0, "千克": 1000.0, "kg": 1000.0}

# ---------------- 表头别名 ----------------
PRODUCT_ALIASES = {
    "code": ["商品编码", "*商品编码", "编码"],
    "name": ["商品名称", "*商品名称", "名称", "商品名"],
    "category": ["商品类别", "商品分类", "分类", "类别", "类目"],
    "spec": ["规格型号", "规格", "型号"],
    "unit": ["单位", "*单位", "基本单位"],
    "base_unit": ["基础单位"],
    "conversions": ["单位换算"],
    "sale_price": ["默认售价", "销售价", "售价"],
    "pack_fee": ["打包费", "包装费"],
    "pack_items": ["关联商品清单", "关联商品"],
}
INBOUND_ALIASES = {
    "product": ["商品编码或名称", "商品编码", "商品名称", "商品", "名称"],
    "unit": ["进货单位", "单位", "*单位"],
    "quantity": ["数量", "*数量"],
    "unit_price": ["单价", "进货单价", "*单价"],
    # 运费/装卸费/手续费（选填列）：计入该批次到岸成本，并自动记入「其他收支」备查
    "freight": ["运费", "入库运费", "货运费"],
    "handling": ["装卸费", "装卸", "搬运费"],
    "fee": ["手续费", "转账手续费", "汇费"],
    "supplier": ["供应商"],
    "date": ["日期", "入库日期"],
    "operator": ["操作员"],
    "remark": ["备注"],
}
OUTBOUND_ALIASES = {
    "doc_no": ["单号", "订单号"],
    "date": ["日期", "出库日期"],
    "customer": ["客户"],
    "product": ["商品编码或名称", "商品编码", "商品名称", "商品"],
    "unit": ["销售单位", "单位", "出库单位"],
    "quantity": ["数量"],
    "unit_price": ["单价", "售价", "出库单价"],
    "pack_fee": ["打包费"],
    "operator": ["操作员"],
    "remark": ["备注"],
}
JUSHUITAN_COLS = {
    "doc_no": ["出库单号", "出仓单号"],
    "date": ["出库日期"],
    "status": ["状态"],
    "name": ["商品名称"],
    "amount": ["卖家实收", "实付金额", "买家实付"],
    "shop": ["店铺名称"],
    "express": ["快递公司"],
    "track": ["快递单号"],
    "seller": ["业务员", "操作员"],
    "customer": ["线下客户", "买家账号"],
    # 仓储方：值为「芳谊放单仓」时，导入确认框里要按单填刷单成本（口径见 app/brush.py）
    "warehouse": ["仓储方"],
}


def _norm(s) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def norm_date(v) -> str:
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    m = re.match(r"(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s


def read_rows(file: UploadFile):
    try:
        # read_only：普通模式逐格建对象，一份 400KB 出库单要占 30MB，导入几次 RSS 就降不下来了
        wb = load_workbook(file.file, data_only=True, read_only=True)
    except Exception:
        raise HTTPException(400, "无法读取文件，请上传 .xlsx 格式")
    try:
        ws = wb.worksheets[0]
        ws.reset_dimensions()  # 导出工具常不写 <dimension>，只读模式会按声明维度截断
        return [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def _norm_cell(c) -> str:
    """表头单元格归一化：去首尾空白、去星号（*必填 标记）。"""
    return str(c).strip().replace("*", "").strip() if c is not None else ""


def detect_header(rows, aliases) -> tuple[dict, int]:
    """扫描前 20 行找表头行，返回 {字段: 列索引} 与数据起始行号。"""
    flat = {name for names in aliases.values() for name in names}
    for idx, row in enumerate(rows[:20]):
        cells = {_norm_cell(c) for c in row if _norm_cell(c)}
        hits = cells & flat
        if len(hits) >= 2:
            mapping = {}
            for i, c in enumerate(row):
                c = _norm_cell(c)
                for field, names in aliases.items():
                    if c in names:
                        mapping[field] = i
            return mapping, idx + 1
    return {}, 0


def cell(row, idx, default=""):
    if idx is None or idx >= len(row):
        return default
    v = row[idx]
    if v is None:
        return default
    return str(v).strip()


def to_float(v, default=0.0):
    if v is None:
        return default
    s = str(v).strip()
    if not s:
        return default
    s = s.replace("￥", "").replace("¥", "").replace("元", "").replace("，", ",").replace("；", ";")
    s = s.replace(" ", "").replace("\u00A0", "")
    if s.endswith("元"):
        s = s[:-1]
    s = s.replace(",", "")
    try:
        return float(s)
    except (TypeError, ValueError):
        cleaned = re.sub(r"[^\d\-+\.]+", "", s)
        if cleaned in ("", "-", "+", ".", "-.", "+."):
            return default
        try:
            return float(cleaned)
        except ValueError:
            return default


def infer_base_unit(unit: str) -> str:
    return "克" if unit in WEIGHT_UNITS else "个"


def parse_conversions(text: str, base_unit: str, unit: str) -> dict:
    conv = default_conversions(base_unit)
    if text:
        for part in re.split(r"[;,；，\n]", str(text)):
            part = part.strip()
            if "=" in part:
                u, f = part.split("=", 1)
                u, f = u.strip(), to_float(f)
                if u and f > 0:
                    conv[u] = f
    if unit and unit not in conv:
        if unit in WEIGHT_UNITS:
            conv[unit] = WEIGHT_UNITS[unit]
        else:
            conv[unit] = 1.0  # 计数单位暂定 1:1，需人工核对
    return conv


def parse_pack_items(text: str, db: Session) -> list[dict]:
    """解析 '泡沫箱=1个;泡沫垫=2个'，返回 [{product_id, quantity, unit}]，缺失商品自动跳过。"""
    items = []
    if not text:
        return items
    for part in re.split(r"[;,；，\n]", text):
        part = part.strip()
        if not part:
            continue
        name, _, qty_unit = part.partition("=")
        name = name.strip()
        qty_unit = qty_unit.strip()
        m = re.match(r"^([\d.]+)\s*(.*)$", qty_unit)
        qty = float(m.group(1)) if m else 1.0
        unit = m.group(2).strip() if m and m.group(2).strip() else "个"
        p = resolve_product(db, name)
        if p:
            items.append({"product_id": p.id, "quantity": qty, "unit": unit})
    return items


# ---------------- 模板下载 ----------------
def _content_disposition(filename: str) -> str:
    """中文名不能直接进 Content-Disposition：Starlette 用 latin-1 编响应头，会 UnicodeEncodeError 500。
    与 FileResponse 一致走 RFC 5987 —— ASCII 回退名 + filename*=UTF-8''百分号编码。"""
    return "attachment; filename=\"template.xlsx\"; filename*=UTF-8''" + quote(filename, safe="")


def _xlsx_response(wb, filename: str):
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _content_disposition(filename)},
    )


def _serve_tpl(filename: str, factory):
    """优先返回 docs/ 目录下的静态模板文件（便于维护），不存在则动态生成。"""
    f = DOCS_DIR / filename
    if f.exists():
        return FileResponse(
            f,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=filename,
        )
    return _xlsx_response(factory(), filename)


@router.get("/templates/products")
def tpl_products(user: User = Depends(get_current_user)):
    def factory():
        wb = Workbook()
        ws = wb.active
        ws.title = "商品导入"
        ws.append(["商品编码", "商品名称*", "分类", "规格", "基础单位", "单位换算", "默认售价", "打包费", "关联商品清单"])
        ws.append(["", "番茄", "蔬菜", "每个约150克", "克", "克=1;斤=500;公斤=1000;个=150", 0.016, 1, "泡沫箱=1个;泡沫垫=2个"])
        ws.append(["ydj001", "土豆", "蔬菜", "", "斤", "克=1;斤=500;公斤=1000", 2, 0, ""])
        for col, w in zip("ABCDEFGHI", [14, 18, 10, 20, 10, 30, 10, 8, 30]):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"
        return wb
    return _serve_tpl("商品导入模板.xlsx", factory)


@router.get("/templates/inbounds")
def tpl_inbounds(user: User = Depends(get_current_user)):
    def factory():
        wb = Workbook()
        ws = wb.active
        ws.title = "入库导入"
        # 运费/装卸费为选填列：填了会计入该批次成本（体现在毛利），并自动记入「其他收支」备查
        ws.append(["商品编码或名称*", "进货单位*", "数量*", "单价*", "供应商", "日期*", "运费", "装卸费", "操作员", "备注"])
        ws.append(["番茄", "斤", 10, 3, "张三菜行", "2026-08-25", 20, 10, "管理员", "运费/装卸费选填，计入成本"])
        ws.append(["泡沫箱", "个", 50, 2, "包装厂", "2026-08-25", "", "", "", ""])
        for col, w in zip("ABCDEFGHIJ", [20, 12, 10, 10, 16, 14, 12, 12, 12, 16]):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"
        return wb
    return _serve_tpl("入库批量导入模板.xlsx", factory)


@router.get("/templates/outbounds")
def tpl_outbounds(user: User = Depends(get_current_user)):
    def factory():
        wb = Workbook()
        ws = wb.active
        ws.title = "出库导入"
        ws.append(["单号", "日期*", "客户", "商品编码或名称*", "销售单位*", "数量*", "单价*", "打包费", "操作员", "备注"])
        ws.append(["单A001", "2026-08-25", "李四", "番茄", "斤", 3, 8, 1, "", ""])
        ws.append(["单A001", "2026-08-25", "李四", "泡沫垫", "个", 2, 0, 0, "", "同单号自动合并为一单"])
        ws.append(["", "2026-08-25", "王五", "土豆", "公斤", 2, 4, 0, "", "单号留空则每行一单"])
        for col, w in zip("ABCDEFGHIJ", [12, 14, 12, 20, 12, 10, 10, 8, 12, 20]):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"
        return wb
    return _serve_tpl("出库批量导入模板.xlsx", factory)


# ---------------- 商品导入（支持柠檬云模板） ----------------
@router.post("/import/products")
def import_products(file: UploadFile, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = read_rows(file)
    mapping, start = detect_header(rows, PRODUCT_ALIASES)
    if not mapping or "name" not in mapping:
        raise HTTPException(400, "未识别到商品表头（需包含「商品名称」等列），请使用下载的模板或柠檬云商品导入模板")
    success, skipped, failed = 0, 0, []
    created_ids = []
    for i in range(start, len(rows)):
        row = rows[i]
        name = cell(row, mapping.get("name"))
        if not name:
            continue
        try:
            code = cell(row, mapping.get("code"))
            # 查重：同名商品，或该编码已被任何商品占用（含多端商品的额外编码）
            if db.scalar(select(Product).where(Product.name == name)) or (code and find_product_by_code(db, code)):
                skipped += 1
                continue
            unit = cell(row, mapping.get("unit"))
            base_unit = cell(row, mapping.get("base_unit")) or infer_base_unit(unit)
            conversions = parse_conversions(cell(row, mapping.get("conversions")), base_unit, unit)
            if base_unit not in conversions:
                conversions[base_unit] = 1.0
            default_unit = unit or base_unit  # 默认出库/展示单位，如 斤
            if default_unit not in conversions:
                conversions[default_unit] = 1.0
            pack_items = parse_pack_items(cell(row, mapping.get("pack_items")), db)
            p = Product(
                code=code,
                name=name,
                category=cell(row, mapping.get("category")),
                spec=cell(row, mapping.get("spec")),
                base_unit=base_unit,
                default_unit=default_unit,
                sale_price=to_float(cell(row, mapping.get("sale_price"))),
                conversions=conversions,
                pack_items=pack_items,
                pack_fee=to_float(cell(row, mapping.get("pack_fee"))),
                is_active=True,
            )
            db.add(p)
            db.flush()
            created_ids.append(p.id)
            success += 1
        except Exception as e:
            failed.append({"row": i + 1, "reason": f"{name}: {e}"})
    db.commit()
    return {
        "ok": True, "created": success, "skipped": skipped,
        "failed": failed, "product_ids": created_ids,
        "failed_count": len(failed),
    }


# ---------------- 入库导入 ----------------
def _load_deduction_map(db: Session) -> dict[str, float]:
    """一次性载入全部扣点规则 {商品类别: 扣点百分比}，避免逐行查询。"""
    return {d.category: d.percent for d in db.execute(select(Deduction)).scalars()}


def apply_deduction_price(price: float, product: Product, deduction_map: dict[str, float]) -> float:
    """按商品类别扣点折算单价：原价 × (1 - percent/100)。无规则或 percent<=0 时不折算。"""
    percent = deduction_map.get(product.category) if product and product.category else 0
    if percent and percent > 0:
        return round(float(price) * (1 - percent / 100.0), 4)
    return price


class DraftInbound(BaseModel):
    product_id: int
    product_name: str = ""
    unit: str
    quantity: float
    unit_price: float
    # 运费 / 装卸费 / 手续费（选填，Excel 有对应列时随行解析）：计入批次成本并同步「其他收支」
    freight: float = 0.0
    handling: float = 0.0
    fee: float = 0.0
    supplier: str = ""
    date: str
    operator: str = ""
    remark: str = ""


class ConfirmInboundIn(BaseModel):
    items: list[DraftInbound] = []


def parse_inbound_draft(file: UploadFile, db: Session, user: User) -> tuple[list[DraftInbound], list[dict]]:
    """解析入库模板 → 草稿入库行（不建单）。"""
    rows = read_rows(file)
    mapping, start = detect_header(rows, INBOUND_ALIASES)
    if not mapping or "product" not in mapping:
        raise HTTPException(400, "未识别到入库表头（需包含「商品」列），请使用下载的入库导入模板")
    deduction_map = _load_deduction_map(db)
    items, failed = [], []
    for i in range(start, len(rows)):
        row = rows[i]
        product_key = cell(row, mapping.get("product"))
        if not product_key:
            continue
        product = resolve_product(db, product_key)
        if not product:
            failed.append({"row": i + 1, "reason": f"商品「{product_key}」不存在"})
            continue
        if product.product_type == "order":
            failed.append({"row": i + 1, "reason": f"「{product.name}」是订单商品（小类），请入库其关联的库存商品（大类）"})
            continue
        unit = cell(row, mapping.get("unit"))
        if unit not in (product.conversions or {}):
            failed.append({"row": i + 1, "reason": f"商品「{product.name}」未配置单位「{unit}」"})
            continue
        qty = to_float(cell(row, mapping.get("quantity")), -1)
        price = to_float(cell(row, mapping.get("unit_price")), -1)
        if qty <= 0 or price < 0:
            failed.append({"row": i + 1, "reason": f"数量/单价无效（{product_key}）"})
            continue
        # 扣点折算：商品类别命中扣点规则时，实际入库单价 = 原价 × (1 - 扣点%)
        price = apply_deduction_price(price, product, deduction_map)
        # 运费/装卸费/手续费为选填列：无列/空白按 0，负数视为无效（钳到 0）
        freight = max(0.0, to_float(cell(row, mapping.get("freight")), 0.0))
        handling = max(0.0, to_float(cell(row, mapping.get("handling")), 0.0))
        fee = max(0.0, to_float(cell(row, mapping.get("fee")), 0.0))
        items.append(
            DraftInbound(
                product_id=product.id, product_name=product.name, unit=unit,
                quantity=qty, unit_price=price, freight=freight, handling=handling, fee=fee,
                supplier=cell(row, mapping.get("supplier")),
                operator=cell(row, mapping.get("operator")) or user.name,
                date=norm_date(cell(row, mapping.get("date"))) or datetime.now().strftime("%Y-%m-%d"),
                remark=cell(row, mapping.get("remark")),
            )
        )
    return items, failed


@router.post("/import/inbounds/preview")
def preview_import_inbounds(file: UploadFile, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    items, failed = parse_inbound_draft(file, db, user)
    return {"items": [it.model_dump() for it in items], "failed": failed, "failed_count": len(failed)}


@router.post("/import/inbounds/confirm")
def confirm_import_inbounds(data: ConfirmInboundIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    created, failed = 0, []
    for it in data.items:
        if it.quantity <= 0:
            failed.append({"row": it.product_name, "reason": "数量无效"})
            continue
        try:
            create_inbound(
                db,
                {
                    "product_id": it.product_id, "unit": it.unit, "quantity": it.quantity,
                    "unit_price": it.unit_price, "supplier": it.supplier,
                    "freight": max(0.0, it.freight or 0.0), "handling": max(0.0, it.handling or 0.0),
                    "fee": max(0.0, it.fee or 0.0),
                    "operator": it.operator or user.name,
                    "date": it.date, "remark": it.remark,
                },
                operator=user.name,
            )
            db.flush()
            created += 1
        except Exception as e:
            failed.append({"row": it.product_name, "reason": str(e)})
    db.commit()
    return {"ok": True, "created": created, "failed": failed, "failed_count": len(failed)}


@router.post("/import/inbounds")
def import_inbounds(file: UploadFile, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = read_rows(file)
    mapping, start = detect_header(rows, INBOUND_ALIASES)
    if not mapping or "product" not in mapping:
        raise HTTPException(400, "未识别到入库表头（需包含「商品」列），请使用下载的入库导入模板")
    deduction_map = _load_deduction_map(db)
    success, failed = 0, []
    for i in range(start, len(rows)):
        row = rows[i]
        product_key = cell(row, mapping.get("product"))
        if not product_key:
            continue
        product = resolve_product(db, product_key)
        if not product:
            failed.append({"row": i + 1, "reason": f"商品「{product_key}」不存在"})
            continue
        unit = cell(row, mapping.get("unit"))
        if unit not in (product.conversions or {}):
            failed.append({"row": i + 1, "reason": f"商品「{product.name}」未配置单位「{unit}」"})
            continue
        qty = to_float(cell(row, mapping.get("quantity")), -1)
        price = to_float(cell(row, mapping.get("unit_price")), -1)
        if qty <= 0 or price < 0:
            failed.append({"row": i + 1, "reason": f"数量/单价无效（{product_key}）"})
            continue
        # 扣点折算：商品类别命中扣点规则时，实际入库单价 = 原价 × (1 - 扣点%)
        price = apply_deduction_price(price, product, deduction_map)
        try:
            create_inbound(
                db,
                {
                    "product_id": product.id, "unit": unit, "quantity": qty,
                    "unit_price": price, "supplier": cell(row, mapping.get("supplier")),
                    "freight": max(0.0, to_float(cell(row, mapping.get("freight")), 0.0)),
                    "handling": max(0.0, to_float(cell(row, mapping.get("handling")), 0.0)),
                    "fee": max(0.0, to_float(cell(row, mapping.get("fee")), 0.0)),
                    "operator": cell(row, mapping.get("operator")) or user.name,
                    "date": norm_date(cell(row, mapping.get("date"))) or datetime.now().strftime("%Y-%m-%d"),
                    "remark": cell(row, mapping.get("remark")),
                },
                operator=user.name,
            )
            success += 1
        except Exception as e:
            failed.append({"row": i + 1, "reason": str(e)})
    db.commit()
    return {"ok": True, "created": success, "failed": failed, "failed_count": len(failed)}


# ---------------- 出库导入 ----------------
class DraftLine(BaseModel):
    product_id: int
    product_name: str = ""
    unit: str
    quantity: float
    price: float
    amount: float = 0.0
    gross_sales: float = 0.0  # 扣点前销售金额（原始金额，未扣店铺扣点）
    deduct: str = ""  # 扣减说明（订单商品→库存商品）
    spec: str = ""  # 规格来源，如 每件2斤 / 每件1单
    stock_product_id: int | None = None  # 一单多货：扣减目标库存商品（大类），None=按订单商品自身关联
    multiplier: float = 1.0  # 一单多货：每件扣减倍数（× 库存默认单位）


class DraftOrder(BaseModel):
    doc_no: str = ""
    date: str
    customer: str = ""
    operator: str = ""
    remark: str = ""
    pack_fee: float = 0.0
    pack_rule_id: int | None = None
    pack_rule_name: str = ""
    pack_lines: list = []  # 一单多货规则带出的包材/纸箱行 [{product_id, unit, quantity, name, sale_product_id, cogs}]
    # 聚水潭「仓储方」：值为 芳谊放单仓 时，确认框里要给这单填刷单成本（口径见 app/brush.py）
    warehouse: str = ""
    # 建到哪个分仓（key）：空 = 当前分仓。商品在本仓停用/未建档时，用别的仓的启用商品结算，
    # 单据就建在那个仓（收入/成本/利润都记那边），见 parse_jushuitan_draft 的 block_inactive。
    warehouse_key: str = ""
    warehouse_name: str = ""     # 预览用：warehouse_key 对应的分仓名（前端展示「建单到 XX 仓」）
    # 预览用：这张单是一张聚水潭单按仓拆出来的（同一单号会有多张，各自建在对应分仓）
    split: bool = False
    brush_fee_auto: float = 0.0  # 预览用：建议的「快递+包装固定费」= 上次填过的值（不放单仓为 0）
    brush_cost: float = 0.0      # 确认时回传：我刷这单的成本
    # 确认时回传：本单结算用的「快递+包装固定费」。None=没传（后端按默认 3.6 兜底）；
    # 传 0 表示这单明确不收费（同一张聚水潭单拆成多张时，只给第一张，避免固定费重复计）。
    brush_fee: float | None = None
    lines: list[DraftLine] = []


class ConfirmOutIn(BaseModel):
    orders: list[DraftOrder] = []
    # 「古法导入」来源说明（一般是上传的文件名），只用于执行记录里的「文件/说明」
    source: str = ""


def _log_manual_jst_import(source: str, res: dict, orders=None, note: str = "") -> None:
    """把「古法导入」（手动上传聚水潭导出文件出库）也记进「自动出库设置 → 执行记录」。

    记录触发写「古法导入」，只追加到记录列表，**不覆盖「上次执行」** —— 那个位置讲的是
    自动出库跑到哪了（见 jst.settings.record_run 的 update_last）。记录失败不影响导入结果。
    """
    try:
        key = get_current_key()
        name = next((w.get("name") or key for w in get_warehouses() if w.get("key") == key), key)
        dates = sorted(
            d for d in (
                (o.get("date") if isinstance(o, dict) else getattr(o, "date", "")) or ""
                for o in (orders or [])
            ) if d
        )
        created = int(res.get("created") or 0)
        failed = int(res.get("failed_count") or 0)
        msg = f"古法导入：{('「' + source + '」') if source else '手动上传聚水潭导出文件'}"
        msg += f"，新建出库单 {created} 张"
        if failed:
            msg += f"，失败 {failed} 张"
        if note:
            msg += f"，{note}"
        jst_settings.record_run(key, {
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": "古法导入",
            "ok": not failed,
            "warehouse": key,
            "warehouse_name": name,
            "targets": [],
            "files": [source] if source else [],
            "window": f"{dates[0]} ~ {dates[-1]}" if dates else "",
            "stats": {"created": created, "failed": failed},
            "message": msg,
        }, update_last=False)
    except Exception:  # noqa: BLE001 - 记执行记录失败不能影响导入本身
        pass


def _confirm_batch(db: Session, user: User, orders: list[DraftOrder], strict_active: bool = True) -> dict:
    """用同一个会话把这批草稿建成出库单（同仓批量，共用一个批次号）。"""
    group = f"imp{uuid.uuid4().hex[:10]}"
    created, warnings, failed = 0, [], []
    pending_recompute: list[int] = []
    for o in orders:
        if not o.lines:
            continue
        if strict_active:
            # 商品可能在这之后被停用：已停用的商品不再出库（预览那边已拦过一次，这里是兜底）
            dead = []
            for l in o.lines:
                p = db.get(Product, l.product_id, populate_existing=True)
                if p is None or p.is_active is False:
                    dead.append(l.product_name or str(l.product_id))
            if dead:
                failed.append({"doc": o.doc_no, "reason": f"商品已停用，不能出库：{'、'.join(dead)}"})
                continue
        try:
            rec, warns = create_outbound(
                db,
                {
                    "customer": o.customer, "operator": o.operator or user.name,
                    "date": o.date, "remark": o.remark,
                    "pack_rule_id": o.pack_rule_id,
                    "pack_rule_name": o.pack_rule_name,
                    "lines": [
                        {"product_id": l.product_id, "unit": l.unit, "quantity": l.quantity, "price": l.price, "spec": l.spec,
                         "stock_product_id": l.stock_product_id, "multiplier": l.multiplier, "gross_sales": l.gross_sales}
                        for l in o.lines
                    ],
                    "pack_lines": o.pack_lines or [],
                    "pack_fee_total": o.pack_fee or 0,
                    # 芳谊放单仓刷单结算：成本与固定费由确认框传入（非放单仓订单为空值，口径不变）
                    "warehouse": o.warehouse,
                    "brush_cost": o.brush_cost,
                    "brush_fee": o.brush_fee,
                },
                operator=user.name,
                import_group=group,
                defer_recompute=True,          # 整批写完再统一重算（同一商品只算一次）
                affected_out=pending_recompute,
            )
            db.flush()
            created += 1
            for w in warns:
                warnings.append(f"{rec.code}: {w}")
        except Exception as e:
            failed.append({"doc": o.doc_no, "reason": str(e)})
    # 统一重算受影响商品（去重）：避免每单都对同一商品全量重放流水（原为 O(单数 × 流水数)）
    for pid in dict.fromkeys(pending_recompute):
        recompute_product(db, pid)
    db.commit()
    return {"ok": True, "created": created, "failed": failed, "warnings": warnings, "failed_count": len(failed)}


def _confirm_orders(db: Session, user: User, orders: list[DraftOrder], current_key: str | None = None,
                    strict_active: bool = True) -> dict:
    """按用户确认后的草稿创建出库单（自动结转成本与关联商品）。

    草稿带 warehouse_key（商品在本仓停用/未建档时改用别的仓的启用商品，单据建在那个仓）：
    按仓分组，本仓用请求会话，别的仓各自开会话建单，最后合并结果。
    """
    cur = current_key or get_current_key()
    buckets: dict[str, list[DraftOrder]] = {}
    for o in orders:
        buckets.setdefault((getattr(o, "warehouse_key", "") or cur), []).append(o)

    out = {"ok": True, "created": 0, "failed": [], "warnings": [], "failed_count": 0, "by_warehouse": []}
    for key, group in buckets.items():
        own = key != cur
        s = get_sessionmaker(key)() if own else db
        try:
            res = _confirm_batch(s, user, group, strict_active=strict_active)
        except Exception as e:  # noqa: BLE001 - 某个仓建单失败不影响其它仓
            res = {"ok": False, "created": 0, "failed": [{"doc": "", "reason": f"{_wh_name_of(key)}：{e}"}],
                   "warnings": [], "failed_count": 1}
        finally:
            if own:
                s.close()
        out["created"] += int(res.get("created") or 0)
        out["failed"] += list(res.get("failed") or [])
        out["warnings"] += list(res.get("warnings") or [])
        out["by_warehouse"].append({
            "wh_key": key, "wh_name": _wh_name_of(key), "current": key == cur,
            "created": int(res.get("created") or 0), "failed": len(res.get("failed") or []),
        })
    out["failed_count"] = len(out["failed"])
    return out


def parse_outbound_draft(file: UploadFile, db: Session, user: User) -> tuple[list[DraftOrder], list[dict]]:
    """解析标准出库模板 → 草稿单（不建单）。"""
    rows = read_rows(file)
    mapping, start = detect_header(rows, OUTBOUND_ALIASES)
    if not mapping or "product" not in mapping:
        raise HTTPException(400, "未识别到出库表头（需包含「商品」列），请使用下载的出库导入模板")
    orders: dict[str, dict] = {}
    failed = []
    for i in range(start, len(rows)):
        row = rows[i]
        product_key = cell(row, mapping.get("product"))
        if not product_key:
            continue
        product = resolve_product(db, product_key)
        if not product:
            failed.append({"row": i + 1, "reason": f"商品「{product_key}」不存在"})
            continue
        unit = cell(row, mapping.get("unit"))
        if unit not in (product.conversions or {}):
            failed.append({"row": i + 1, "reason": f"商品「{product.name}」未配置单位「{unit}」"})
            continue
        qty = to_float(cell(row, mapping.get("quantity")), -1)
        price = to_float(cell(row, mapping.get("unit_price")), 0)
        if qty <= 0:
            failed.append({"row": i + 1, "reason": f"数量无效（{product_key}）"})
            continue
        doc_no = cell(row, mapping.get("doc_no")) or f"_r{i}"
        order = orders.setdefault(
            doc_no,
            {
                "doc_no": doc_no,
                "date": norm_date(cell(row, mapping.get("date"))) or datetime.now().strftime("%Y-%m-%d"),
                "customer": cell(row, mapping.get("customer")),
                "operator": cell(row, mapping.get("operator")) or user.name,
                "remark": cell(row, mapping.get("remark")),
                "pack_fee": 0.0,
                "lines": [],
            },
        )
        order["lines"].append(
            DraftLine(
                product_id=product.id, product_name=product.name, unit=unit,
                quantity=qty, price=price, amount=round(qty * price, 2),
            )
        )
        order["pack_fee"] += to_float(cell(row, mapping.get("pack_fee")))
    return [DraftOrder(**o) for o in orders.values()], failed


# ---------------- 店铺扣点（json 配置，聚水潭订单按店铺名称扣除） ----------------
DEDUCTION_CONFIG_FILE = Path(__file__).resolve().parent.parent.parent / "json" / "deduction_config.json"


def _load_shop_deductions() -> dict[str, dict]:
    """加载店铺扣点规则 json → {店铺名称: {"percent": 固定扣点} | {"categories": {分类: 扣点}}}。

    文件缺失/格式错误返回空表（不折算）。规则形如：
    {"rules": [{"shop": "xxx", "percent": 2.6},
               {"shop": "yyy", "categories": {"蔬菜": 7, "水果": 9}}]}
    """
    try:
        data = json.loads(DEDUCTION_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    rules: dict[str, dict] = {}
    for r in (data.get("rules") or []):
        shop = str(r.get("shop") or "").strip()
        if not shop:
            continue
        if "percent" in r and r.get("percent") is not None:
            rules[shop] = {"percent": float(r.get("percent"))}
        elif r.get("categories"):
            cats = {str(k).strip(): float(v) for k, v in r["categories"].items() if v is not None}
            if cats:
                rules[shop] = {"categories": cats}
    return rules


def _shop_line_percent(rule: dict, stock_cat: str) -> float:
    """按店铺规则解析某行的扣点百分比：固定扣点对所有行生效；分类扣点按扣减库存分类，未指定为 0。"""
    if "percent" in rule:
        return float(rule.get("percent") or 0)
    cats = rule.get("categories") or {}
    return float(cats.get(stock_cat, 0) or 0)


def _shop_deduction_note(rule: dict) -> str:
    """店铺扣点备注片段（如 （店铺扣点 2.6%）/ （店铺分类扣点 蔬菜7%、水果9%））。"""
    if "percent" in rule:
        return f"（店铺扣点 {float(rule['percent']):g}%）"
    cats = rule.get("categories") or {}
    if cats:
        return "（店铺分类扣点 " + "、".join(f"{k}{float(v):g}%" for k, v in cats.items()) + "）"
    return ""


def _line_deduct_stock_category(db: Session, p: Product | None, stock_product_id: int | None = None) -> str:
    """返回该行实际扣减的库存商品分类（用于按分类扣点）。

    优先取一单多货规则指定的库存大类；否则取订单商品（小类）关联的库存大类；再无则取商品自身分类。
    """
    sp = None
    if stock_product_id:
        sp = db.get(Product, stock_product_id)
    if (not sp or sp.product_type != "stock") and p and p.product_type == "order" and p.stock_product_id:
        sp = db.get(Product, p.stock_product_id)
    if sp and sp.product_type == "stock":
        return sp.category or ""
    return (p.category if p else "") or ""


def _same_name_order_products(db: Session, name: str) -> list[Product]:
    return list(db.execute(
        select(Product).where(Product.name == name, Product.product_type == "order").order_by(Product.id)
    ).scalars())


def _pick_by_warehouse(cands: list[Product], warehouse: str | None) -> Product | None:
    """在若干同名订单商品里按「仓储方」挑一条。

    先精确命中本行的仓储方；没有命中则回退到「未绑定仓储方」的通用商品（空 = 不限）。
    如果同名商品都绑定了别的仓储方，返回 None —— 宁可让这行显示「未关联」，
    也不要猜错成另一个渠道的代发/库存商品。
    """
    w = str(warehouse or "").strip()
    if w:
        for p in cands:
            if w in warehouse_tokens(getattr(p, "warehouse_party", "")):
                return p
    generic = [p for p in cands if not warehouse_tokens(getattr(p, "warehouse_party", ""))]
    if len(generic) == 1:
        return generic[0]
    return None


def _resolve_jst_product(
    db: Session, mapping_by_code: dict[str, CodeMapping], ext_name: str, warehouse: str | None = None,
    active_only: bool = False,
) -> Product | None:
    """聚水潭商品名 → 系统商品。

    优先级：
    1) **仓储方精确命中的同名订单商品**：最高优先。编码关联/名称映射都只按商品名字存，
       分不出「同名商品」是芳谊仓代发还是自营仓扣库存；若先认映射，就会把代发单错扣到库存商品上；
    2) 编码关联指向的**订单商品（小类）**：该商品未绑定仓储方（通用）或与本行仓储方一致时采用；
       绑定了别的仓储方则视为别的渠道的记录，继续按名称找；
    3) 同名的**通用**订单商品（未绑定仓储方）——小类才有规格、关联结算与「代发」语义；
    4) 同名商品都存在但都绑定了别的仓储方 → 不猜，返回 None 交给「未关联商品」；
    5) 再回退按名称/编码精确匹配。

    active_only=True：跳过已停用（is_active=False）的商品。手动导入（聚水潭/刷单）用它在
    「本仓停用 → 换别的仓的启用商品」时只认启用记录；自动出库不传，口径不变。
    """
    m = mapping_by_code.get(ext_name)
    pid = m.product_id if m else None
    mapped = db.get(Product, pid) if pid else None
    if active_only and mapped is not None and mapped.is_active is False:
        mapped = None
    w = str(warehouse or "").strip()
    same = _same_name_order_products(db, ext_name)
    if active_only:
        same = [p for p in same if p.is_active is not False]

    # 1) 仓储方精确命中优先（含映射指向的那条）
    if w:
        for p in same:
            if w in warehouse_tokens(getattr(p, "warehouse_party", "")):
                return p
        if mapped and mapped.product_type != "stock" and w in warehouse_tokens(getattr(mapped, "warehouse_party", "")):
            return mapped

    # 2) 编码关联（通用商品，或本行没有仓储方）
    if mapped and mapped.product_type != "stock":
        wt = warehouse_tokens(getattr(mapped, "warehouse_party", ""))
        if not wt or not w:
            return mapped

    # 3) 同名订单商品里的通用商品
    picked = _pick_by_warehouse(same, w)
    if picked:
        return picked
    if same:
        # 同名商品存在，但都绑定了别的仓储方：不猜，交给「未关联商品」让用户明确建一条
        return None
    if mapped:
        wt = warehouse_tokens(getattr(mapped, "warehouse_party", ""))
        if not wt or not w or w in wt:
            return mapped
        return None
    # 未配置编码关联时，回退按商品名称/编码精确匹配（如「佛手柑中果2个」）；
    # 多端商品的额外编码（多店铺 skuId）也要能命中
    p = resolve_product(db, ext_name)
    if active_only and p is not None and p.is_active is False:
        return None
    return p


# ---------------- 跨分仓：本仓停用/未建档 → 用别的仓的启用商品 ----------------
def _wh_name_of(key: str) -> str:
    """分仓 key → 显示名（找不到就用 key 本身）。"""
    for w in get_warehouses():
        if w.get("key") == key:
            return w.get("name") or key
    return key or ""


class WhPool:
    """按需打开其他分仓的会话，并缓存该仓的聚水潭关联 / 一单多货规则 / 同批次单价。

    「本仓没有或已停用的商品，用别的仓的启用商品结算」要读多个分仓的商品库；
    预览一次可能涉及几十单，这里按仓缓存，用完统一 close()。
    """

    def __init__(self, current_key: str, db: Session):
        self.current = current_key
        self.db = db
        self._sess: dict[str, Session] = {current_key: db}
        self._own: list[Session] = []
        self._mapping: dict[str, dict[str, CodeMapping]] = {}
        self._rules: dict[str, dict] = {}
        self._price: dict[str, dict[int, float]] = {}
        self._cand: dict[tuple, list[dict]] = {}

    def keys(self) -> list[str]:
        """全部分仓 key，当前仓排在最前（其余按注册表顺序）。"""
        out = [self.current]
        for w in get_warehouses():
            k = str(w.get("key") or "")
            if k and k not in out:
                out.append(k)
        return out

    def session(self, key: str) -> Session:
        if key not in self._sess:
            s = get_sessionmaker(key)()
            self._sess[key] = s
            self._own.append(s)
        return self._sess[key]

    def mapping(self, key: str) -> dict[str, CodeMapping]:
        if key not in self._mapping:
            rows = list(self.session(key).execute(select(CodeMapping)).scalars())
            self._mapping[key] = {m.external_code: m for m in rows}
        return self._mapping[key]

    def rules(self, key: str) -> dict:
        if key not in self._rules:
            self._rules[key] = _load_pack_rule_map(self.session(key))
        return self._rules[key]

    def prices(self, key: str, orders: list[dict]) -> dict[int, float]:
        if key not in self._price:
            self._price[key] = _collect_batch_unit_price(self.session(key), orders, self.mapping(key))
        return self._price[key]

    def close(self) -> None:
        for s in self._own:
            try:
                s.close()
            except Exception:  # noqa: BLE001 - 关连接失败不影响结果
                pass
        self._own.clear()

    def candidates(self, ext_name: str, warehouse: str | None) -> list[dict]:
        """该商品名在各仓的启用候选（同一次解析里按「商品名+仓储方」缓存，几十单不用重复查）。"""
        ck = (ext_name, str(warehouse or "").strip())
        got = self._cand.get(ck)
        if got is None:
            got = _wh_product_candidates(self, ext_name, warehouse)
            self._cand[ck] = got
        return got


def parse_wh_choices(raw: str | None) -> dict[str, str]:
    """解析前端传回的「商品名 → 分仓 key」选择（JSON 字符串）；坏数据当作没选。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001 - 前端传坏就当没选，不影响解析
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if str(k).strip() and str(v).strip()}


def _wh_product_candidates(pool: WhPool, ext_name: str, warehouse: str | None) -> list[dict]:
    """该平台商品名在各分仓「已启用」的同名商品（本仓排第一）。

    前端按这个列表让用户选「用哪个仓的关联结算」；只有启用的商品才会出现。
    """
    out: list[dict] = []
    for key in pool.keys():
        p = _resolve_jst_product(pool.session(key), pool.mapping(key), ext_name, warehouse, active_only=True)
        if not p:
            continue
        out.append({
            "wh_key": key,
            "wh_name": _wh_name_of(key),
            "product_id": p.id,
            "product_name": p.name,
            "unit": p.default_unit or p.base_unit,
            "type": p.product_type or "stock",
            "has_settle": bool(
                (p.pack_items or [])
                or float(getattr(p, "labor_cost", 0.0) or 0.0) > 0
                or (p.stock_links or [])
                or p.stock_product_id
            ),
            "current": key == pool.current,
        })
    return out


def _split_order_items(
    pool: WhPool, order: dict, order_items: list[tuple[str, float]],
    wh_choices: dict[str, str] | None, pick_out: list[dict],
) -> tuple[list[tuple[str, list[dict]]], str]:
    """把一单的商品按「能出库的仓」分流：[(仓key, [{name, qty, p}])]；分不了返回 ([], 理由)。

    每条商品单独定仓：本仓有启用的记录就用本仓；本仓没有 / 已停用 → 去别的分仓找启用的同名商品
    （用户选了仓就用它，只有一个仓有就自动用，多个仓都有让用户选）。
    同一单的商品落在多个仓时，确认出库会**拆成多张单**，各自建在对应分仓（收入按比例分过去）。
    """
    cur_db = pool.session(pool.current)
    cur_map = pool.mapping(pool.current)
    warehouse = order.get("warehouse")
    groups: dict[str, list[dict]] = {}
    order_keys: list[str] = []
    for name, qty in order_items:
        p = _resolve_jst_product(cur_db, cur_map, name, warehouse)
        if p and p.is_active is not False:
            key, prod = pool.current, p
        else:
            cands = pool.candidates(name, warehouse)
            keys = [c["wh_key"] for c in cands]
            pick_out.append({
                "external_code": name,
                "reason": ("本仓的商品已停用" if p else "本仓没有这个商品"),
                "candidates": cands,
                "chosen": str((wh_choices or {}).get(name) or ""),
            })
            ch = str((wh_choices or {}).get(name) or "").strip()
            if ch and ch in keys:
                key = ch
            elif ch:
                return [], (f"「{name}」在你选的「{_wh_name_of(ch)}」没有启用的同名商品，"
                            f"请换一个仓，或先到该仓建档 / 启用这个商品")
            elif len(keys) == 1:
                key = keys[0]
            elif not keys:
                return [], f"「{name}」在本仓和其它分仓都没有启用的同名商品，请先建档或启用后再导入"
            else:
                return [], (f"「{name}」在 {len(keys)} 个分仓都有启用的同名商品"
                            f"（{'、'.join(_wh_name_of(k) for k in keys)}），请在预览里选一个仓")
            prod = _resolve_jst_product(pool.session(key), pool.mapping(key), name, warehouse, active_only=True)
            if prod is None:   # 理论上不会（候选就是按这个查出来的），兜底
                return [], f"「{name}」在「{_wh_name_of(key)}」解析不到，请重新解析或先修商品资料"
        if key not in groups:
            groups[key] = []
            order_keys.append(key)
        groups[key].append({"name": name, "qty": qty, "p": prod})
    return [(k, groups[k]) for k in order_keys], ""


def _split_shares(groups: list[tuple[str, list[dict]]], total: float) -> list[float]:
    """拆单时把这张单的实收按「售价×数量」权重分到各仓（尾差给最后一组，保证合计不变）。"""
    weights: list[float] = []
    for _key, items in groups:
        w = 0.0
        for it in items:
            p = it["p"]
            unit, per_item = pick_jst_unit(p, it["name"])
            qb = 0.0
            if unit and per_item and unit in (p.conversions or {}):
                qb = unit_to_base(p, unit, round(it["qty"] * per_item, 4))
            price = float(p.sale_price or p.avg_cost or p.unit_cost or 0)
            w += (price * qb) if (qb > 0 and price > 0) else (qb or float(it["qty"] or 1))
        weights.append(w)
    sum_w = sum(weights) or 1.0
    out = [round(total * w / sum_w, 2) for w in weights]
    diff = round(total - sum(out), 2)
    if diff and out:
        out[-1] = round(out[-1] + diff, 2)
    return out



def _collect_batch_unit_price(db: Session, orders: list[dict], mapping_by_code: dict[str, CodeMapping]) -> dict[int, float]:
    """从单种商品的订单推导每个商品的实收单价（每基础单位），供一单多货按实际单价拆分。

    例：同批次单件单「香菇干货500g*1 实收37」→ 香菇单价37；组合单「虫草花1+香菇3 实收147」
    按 37×3 : 36×1 分摊，而不是按数量均分 147/4。组合单（含多种商品）不参与推导。
    """
    prices: dict[int, float] = {}
    for o in orders:
        items = parse_jushuitan_name(o["name"])
        if not items or not o["amount"]:
            continue
        pid = None
        total_qb = 0.0
        for ext_name, qty in items:
            p = _resolve_jst_product(db, mapping_by_code, ext_name, o.get("warehouse"))
            if not p:
                pid = None
                break
            unit, per_item = pick_jst_unit(p, ext_name)
            if unit is None or per_item is None or unit not in (p.conversions or {}):
                pid = None
                break
            qb = unit_to_base(p, unit, round(qty * per_item, 4))
            if pid is None:
                pid = p.id
            elif pid != p.id:
                pid = None  # 一单多货（含多种商品）金额无法拆分到商品级，不参与推导
                break
            total_qb += qb
        if pid is not None and total_qb > 0:
            prices.setdefault(pid, o["amount"] / total_qb)
    return prices


def _line_price_weight(p: Product, qb: float, batch_unit_price: dict[int, float]) -> float:
    """该行分摊权重：单价 × 数量。单价优先取本批次实收单价，回退商品默认售价/成本；
    完全无价格时退化为按数量（qb）占比分摊，避免金额被算成 0。"""
    price = batch_unit_price.get(p.id)
    if not price:
        price = p.sale_price or p.avg_cost or p.unit_cost or 0
    w = float(price or 0) * qb
    if w <= 0:
        w = float(qb or 0)
    return w


def _brush_fee_default() -> float:
    """放单仓「快递+包装固定费」的默认值：固定 3.6 元/单（见 brush.DEFAULT_BRUSH_FEE）。

    刷单单不出货、没有系统自动成本，逐单预填这个数；用户仍可在确认框里按单改。
    """
    return round(float(DEFAULT_BRUSH_FEE), 2)


def parse_jushuitan_draft(file: UploadFile, db: Session, user: User, statuses: tuple | None = ("已出库",),
                          only_docs: set[str] | None = None,
                          mapping_override: dict[str, int] | None = None,
                          block_inactive: bool = False,
                          wh_choices: dict[str, str] | None = None,
                          item_filter: dict[tuple[str, str], set[str]] | None = None,
                          amount_override: dict[tuple[str, str], float] | None = None,
                          ) -> tuple[list[DraftOrder], list[dict], dict, set, list, list, dict]:
    """解析聚水潭出库单 → 草稿单（不建单）。

    statuses 为 None 时接受全部状态（鲜货需求预演算用），默认只取「已出库」（正式导入用）。
    only_docs：只解析这些出库单号（推送其他仓时用：失败明细/未关联商品也只统计这些单）。
    mapping_override：临时的「聚水潭商品名 → 商品 id」覆盖（推送弹窗里补选关联时用，
        试算即按补选的关联算，不用先写库）。
    block_inactive：手动导入（聚水潭/刷单）为 True —— 商品在本仓已停用或没有建档时不再按本仓出库，
        而是去别的分仓找「已启用」的同名商品，并把这张单建到那个仓（见 _route_to_warehouse）。
        自动出库保持 False，口径不变。
    wh_choices：用户在上一次预览里选好的「商品名 → 分仓 key」，重新解析时按它定仓。
    item_filter / amount_override：推其他仓「拆单」用（键 = (出库单号, 商品名称) 即聚水潭原始行）：
        只保留 item_filter 里列出的商品行（属于目标仓的那几行），并把这一行的金额改成
        amount_override 给出的份额（= 整行实收 − 本仓已记的扣点前销售金额）。

    返回 (drafts, failed, skip, unmapped_codes, unmapped_list, unmatched_multi, meta)；
    meta 里带跨仓信息（候选仓 / 需要选仓的商品 / 被拦下的单 / 分仓清单），供预览弹窗渲染。
    """
    rows = read_rows(file)
    orders, skip = jushuitan_rows(rows, statuses)
    if only_docs is not None:
        orders = [o for o in orders if str(o.get("doc_no")) in only_docs]
    mapping_rows = list(db.execute(select(CodeMapping)).scalars())
    mapping_by_code = {m.external_code: m for m in mapping_rows}
    for _code, _pid in (mapping_override or {}).items():
        if _code and _pid:
            mapping_by_code[_code] = CodeMapping(source="jushuitan", external_code=_code,
                                                 product_id=int(_pid))

    drafts, failed, unmapped_codes = [], [], set()
    unmapped_detail: dict[str, dict] = {}
    unmatched_multi: dict[str, dict] = {}
    shop_deductions = _load_shop_deductions()

    # 跨仓分流：每条商品单独定仓（本仓启用的留在本仓，停用/没建档的去别的仓），
    # 同一单的商品分属多个仓时拆成多张单，各自建在对应分仓（收入按比例分过去）。
    cur_key = get_current_key()
    pool = WhPool(cur_key, db) if block_inactive else None
    wh_picks: list[dict] = []
    blocked: list[dict] = []
    tasks: list[dict] = []      # {order, key, items, split}
    if pool:
        for o in orders:
            groups, why = _split_order_items(pool, o, parse_jushuitan_name(o["name"]), wh_choices, wh_picks)
            if not groups:
                blocked.append({"doc": o["doc_no"], "reason": why})
                failed.append({"doc": o["doc_no"], "reason": why, "level": "fail", "kind": "warehouse"})
                continue
            split = len(groups) > 1
            total = float(o.get("amount") or 0)
            shares = _split_shares(groups, total) if split else [total]
            for (key, gitems), amount in zip(groups, shares):
                part = dict(o)
                part["amount"] = amount
                tasks.append({
                    "order": part, "key": key, "split": split,
                    "items": [(it["name"], it["qty"]) for it in gitems],
                })
    else:
        tasks = []
        for o in orders:
            rk = (str(o.get("doc_no") or ""), str(o.get("name") or ""))
            items = parse_jushuitan_name(o["name"])
            if item_filter is not None and rk in item_filter:
                allow = item_filter[rk]
                items = [(n, q) for n, q in items if n in allow]
            if not items:
                continue
            part = dict(o)
            if amount_override and rk in amount_override:
                part["amount"] = float(amount_override[rk] or 0)
            tasks.append({"order": part, "key": cur_key, "split": False, "items": items})

    rule_map = _load_pack_rule_map(db)
    batch_unit_price = _collect_batch_unit_price(db, orders, mapping_by_code)
    cur_ctx = (db, mapping_by_code, rule_map, batch_unit_price)

    def _ctx(key: str):
        """该分仓的 (会话, 编码关联, 一单多货规则, 同批次单价)：本仓用现成的，别仓按需加载并缓存。"""
        if not pool or key == cur_key:
            return cur_ctx
        group = [t["order"] for t in tasks if t["key"] == key]
        return pool.session(key), pool.mapping(key), pool.rules(key), pool.prices(key, group)

    try:
        for t in tasks:
            o = t["order"]
            target_key = t["key"]
            tdb, tmap, trule, tprice = _ctx(target_key)
            order_items = t["items"]
            # 停用的订单商品进入未关联待办，整单不建单，避免混合单只结算一部分。
            inactive = []
            for ext_name, _qty in order_items:
                product = _resolve_jst_product(tdb, tmap, ext_name, o.get("warehouse"))
                if product is not None and product.is_active is False:
                    inactive.append(ext_name)
                    unmapped_codes.add(ext_name)
                    detail = unmapped_detail.setdefault(ext_name, {"external_code": ext_name, "count": 0})
                    detail["count"] += 1
                    detail["reason"] = "商品已停用，请核对资料和关联结算后重试"
            if inactive:
                continue
            shop_rule = shop_deductions.get(o["shop"])
            rule = trule.get(_jst_combo_key(order_items))
            if t["split"]:
                # 拆单后每张只是原单的一部分，一单多货规则（按整单组合维护）不该套用
                rule = None
            # 一单多货（一个出库单含 ≥2 种商品）未命中规则时，不再跳过（否则不扣库存），
            # 而是回退到下方“逐商品关联结算”路径：按每个商品的编码关联扣库存大类 + 关联结算清单扣包材/人工。
            # 例如「香菇干货500g*1,鹿茸菇干货500g*1」无 *1 打包规则时，仍会正常扣减两种干货的库存。
            if not rule and not t["split"] and len({n for n, _ in order_items}) > 1:
                entry = unmatched_multi.setdefault(o["doc_no"], {"doc_no": o["doc_no"], "items": []})
                for n, q in order_items:
                    base = next((it for it in entry["items"] if it["external_code"] == n), None)
                    if base:
                        base["quantity"] += q
                    else:
                        entry["items"].append({"external_code": n, "quantity": q, "suggest": _suggest_candidates(tdb, n)})
                # 未命中规则：记录为该订单暂未配置一单多货规则（仅作为提示），但仍需照常结算库存，不再 continue
            if rule:
                # 一单多货：命中打包规则 → 自动用规则内维护的商品/纸箱/人工结算
                sale_lines, pack_lines, labor, pack_issues = _pack_rule_settle(tdb, rule, order_items)
                for iss in pack_issues:
                    failed.append({"doc": o["doc_no"], "reason": iss})
                if not sale_lines:
                    failed.append({"doc": o["doc_no"], "reason": "一单多货规则未关联到可用商品"})
                    continue
                _settle_revenue(sale_lines, o["amount"], tprice)
                for ln in sale_lines:
                    ln["gross_sales"] = round(ln["amount"], 2)  # 扣点前的原始金额
                deducted = False
                if shop_rule:
                    for ln in sale_lines:
                        pct = _shop_line_percent(shop_rule, _line_deduct_stock_category(tdb, ln["product"], ln.get("stock_product_id")))
                        if pct > 0:
                            ln["amount"] = round(ln["amount"] * (1 - pct / 100.0), 2)
                            ln["price"] = round(ln["amount"] / ln["qty"], 4) if ln["qty"] else 0
                            deducted = True
                draft_lines = [
                    DraftLine(
                        product_id=ln["product"].id, product_name=ln["product"].name, unit=ln["unit"],
                        quantity=ln["qty"], price=ln["price"], amount=ln["amount"],
                        gross_sales=ln.get("gross_sales") or ln["amount"],
                        deduct=f"一单多货：“{ln['ext_name']}”每件{fmt_qty(ln['per_item'])}{ln['unit']}",
                        spec=ln.get("spec", ""),
                        stock_product_id=ln.get("stock_product_id"),
                        multiplier=ln.get("multiplier", 1.0),
                    )
                    for ln in sale_lines
                ]
                drafts.append(
                    DraftOrder(
                        doc_no=o["doc_no"], date=o["date"],
                        customer=o["customer"] or o["shop"],
                        operator=o["seller"] or user.name,
                        remark=f"聚水潭导入 单{o['doc_no']} {o['express']}{o['track']}（一单多货·规则：{rule.name}）{_shop_deduction_note(shop_rule) if deducted else ''}",
                        pack_fee=round(labor, 2), pack_rule_id=rule.id, pack_rule_name=rule.name,
                        pack_lines=pack_lines, lines=draft_lines, warehouse=o["warehouse"],
                        warehouse_key=(target_key if pool else ""), warehouse_name=(_wh_name_of(target_key) if pool else ""),
                        split=t["split"],
                    )
                )
                continue
            lines = []
            for ext_name, qty in order_items:
                p = _resolve_jst_product(tdb, tmap, ext_name, o.get("warehouse"))
                if not p:
                    unmapped_codes.add(ext_name)
                    d = unmapped_detail.setdefault(ext_name, {"external_code": ext_name, "count": 0})
                    d["count"] += 1
                    if d["count"] == 1:
                        su, sq = parse_jst_spec(ext_name)
                        d["spec"] = f"{fmt_qty(sq)} {su}/件" if su and sq else ""
                        same = _same_name_order_products(tdb, ext_name)
                        w = str(o.get("warehouse") or "").strip()
                        if same and w:
                            d["reason"] = (
                                f"已有 {len(same)} 个同名商品，但都没有绑定仓储方「{w}」"
                                f"（请到商品里把仓储方填成这个值，导入时才能按仓储方区分代发/库存）"
                            )
                            d["warehouse"] = w
                    continue
                if (p.product_type or "stock") == "stock":
                    # 平台商品名只匹配到「库存大类」⇒ 这一行没有关联结算清单（大类在商品编辑页不允许配关联）。
                    # 旧逻辑会兜底扣掉大类自身库存（已去掉），这里也**不算解析失败**，而是与「未关联商品」
                    # 走同一套流程：汇总进待匹配列表 → 前端渲染「去新增商品」按钮并自动跑 AI 归并方案，
                    # 用户建好订单小类（关联该大类）后点「↻ 重新解析」即可正常结算。
                    unmapped_codes.add(ext_name)
                    d = unmapped_detail.setdefault(ext_name, {"external_code": ext_name, "count": 0})
                    d["count"] += 1
                    if d["count"] == 1:
                        su, sq = parse_jst_spec(ext_name)
                        d["spec"] = f"{fmt_qty(sq)} {su}/件" if su and sq else ""
                        d["reason"] = f"只匹配到库存大类「{p.name}」，缺少关联结算的订单小类"
                        d["stock_product_id"] = p.id
                        d["stock_product_name"] = p.name
                    continue
                unit, per_item = pick_jst_unit(p, ext_name)
                if unit is None or per_item is None:
                    failed.append({"doc": o["doc_no"], "reason": f"「{ext_name}」未配置每件重量换算（如 1个=1000克 或 每件2斤），请在商品管理中补充换算后重试"})
                    continue
                if unit not in (p.conversions or {}):
                    failed.append({"doc": o["doc_no"], "reason": f"「{ext_name}」换算单位「{unit}」未配置"})
                    continue
                # 消耗量 = 件数 × 每件数量（如 1件×2斤=2斤）
                lines.append({"p": p, "ext_name": ext_name, "unit": unit, "per_item": per_item, "qty": round(qty * per_item, 4)})
            if not lines:
                failed.append({"doc": o["doc_no"], "reason": "无已关联商品（未关联编码）"})
                continue

            # 金额按商品实收单价/默认售价比例分摊卖家实收（一单多货按各自单价拆分，避免均分）
            revenue = o["amount"]
            qty_bases = []
            for ln in lines:
                qb = unit_to_base(ln["p"], ln["unit"], ln["qty"])
                ln["qty_base"] = qb
                qty_bases.append(qb)
            # 收入分摊：有售价的商品按「估计单价×数量」取值（总价超出实收时按比例压缩）；
            # 无售价商品分得剩余实收（按数量占比），避免金额被算成 0。
            ests = [float(tprice.get(ln["p"].id) or (ln["p"].sale_price or 0) or 0) for ln in lines]
            priced_amt = 0.0
            priced_idx, res_idx, res_qb = [], [], 0.0
            for i, (est, qb) in enumerate(zip(ests, qty_bases)):
                if est > 0:
                    priced_idx.append(i)
                    priced_amt += qb * est
                else:
                    res_idx.append(i)
                    res_qb += qb
            ratio = 1.0 if priced_amt <= revenue else (revenue / priced_amt if priced_amt > 0 else 1.0)
            alloc = [0.0] * len(lines)
            for i in priced_idx:
                alloc[i] = qty_bases[i] * ests[i] * ratio
            residual = revenue - sum(alloc[i] for i in priced_idx)
            for i in res_idx:
                alloc[i] = residual * qty_bases[i] / res_qb if res_qb > 0 else (residual / len(res_idx) if res_idx else 0)
            draft_lines = []
            deducted = False
            for ln, amt in zip(lines, alloc):
                amt = round(amt, 2)
                gross_amount = amt  # 扣点前的原始金额
                # 店铺扣点：命中店铺规则时，按扣减库存分类扣减该行收入（如 卖家实收 × (1 - 扣点%)）
                if shop_rule:
                    pct = _shop_line_percent(shop_rule, _line_deduct_stock_category(tdb, ln["p"]))
                    if pct > 0:
                        amt = round(amt * (1 - pct / 100.0), 2)
                        deducted = True
                draft_lines.append(
                    DraftLine(
                        product_id=ln["p"].id, product_name=ln["p"].name, unit=ln["unit"],
                        quantity=ln["qty"], price=round(amt / ln["qty"], 4) if ln["qty"] else 0,
                        amount=amt, gross_sales=gross_amount,
                        deduct=f"{ln['ext_name']} 每件{fmt_qty(ln['per_item'])}{ln['unit']}" if ln["per_item"] else "",
                        spec=jst_spec_label(ln["ext_name"], ln["unit"], ln["per_item"]),
                    )
                )
            drafts.append(
                DraftOrder(
                    doc_no=o["doc_no"], date=o["date"],
                    customer=o["customer"] or o["shop"],
                    operator=o["seller"] or user.name,
                    remark=(f"聚水潭导入 单{o['doc_no']} {o['express']}{o['track']}"
                            f"{'（拆单·' + _wh_name_of(target_key) + '）' if t['split'] else ''}"
                            f"{_shop_deduction_note(shop_rule) if deducted else ''}"),
                    pack_fee=0.0, lines=draft_lines, warehouse=o["warehouse"],
                    warehouse_key=(target_key if pool else ""), warehouse_name=(_wh_name_of(target_key) if pool else ""),
                    split=t["split"],
                )
            )
    finally:
        if pool:
            pool.close()

    # 芳谊放单仓：确认框里要按「每一单」核算 刷单成本 vs 结算价；
    # 「快递+包装固定费」不做出库试算（刷单单不出货、没有自动成本），逐单预填默认值 3.6，
    # 用户可逐单改；确认时以用户传回的 brush_fee 为准。
    fee_default = _brush_fee_default()
    seen_fee_docs: set[str] = set()
    for d in drafts:
        if is_brush_warehouse(d.warehouse):
            # 一张聚水潭单拆成多张出库单时，固定费只给第一张（其余默认 0，用户可逐张改）
            d.brush_fee_auto = 0.0 if d.doc_no in seen_fee_docs else fee_default
            seen_fee_docs.add(d.doc_no)
    # 组装未关联商品明细：附带推荐候选，供导入页手动匹配
    unmapped_list = [
        {**unmapped_detail[code], "suggest": _suggest_candidates(db, code)}
        for code in sorted(unmapped_codes)
    ]
    unmapped_list.sort(key=lambda x: -x["count"])
    # 把「提示」和「失败」分开：关联/换算没配好只是少建了明细行（单子照建），
    # 真正建不出单的才算失败。以前混在一起报「失败 N 条」，用户会误以为单子没建出来（也可能是作废单）。
    for f in failed:
        f.setdefault("level", _issue_level(str(f.get("reason") or "")))
    # 跨仓信息：需要用户选仓的商品（含候选仓，只有启用的）/ 被拦下的单 / 分仓清单
    # 同一个商品名可能在很多单里出现，按名字合并成一条（count 记涉及多少单），前端只展示一次。
    merged_pick: dict[str, dict] = {}
    for it in wh_picks:
        cur_it = merged_pick.get(it["external_code"])
        if cur_it is None:
            merged_pick[it["external_code"]] = {**it, "count": 1}
        else:
            cur_it["count"] += 1
            if it.get("chosen") and not cur_it.get("chosen"):
                cur_it["chosen"] = it["chosen"]
    meta = {
        "wh_pick": list(merged_pick.values()),
        "blocked": blocked,
        "wh_choices": {str(k): str(v) for k, v in (wh_choices or {}).items() if k and v},
        "current_wh": cur_key,
        "warehouses": [{"key": k, "name": _wh_name_of(k)} for k in (pool.keys() if pool else [cur_key])],
    }
    return (drafts, failed, skip, unmapped_codes, unmapped_list,
            list(unmatched_multi.values()), meta)


@router.post("/import/outbounds/preview")
def preview_import_outbounds(file: UploadFile, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    drafts, failed = parse_outbound_draft(file, db, user)
    return {"orders": [o.model_dump() for o in drafts], "failed": failed, "failed_count": len(failed)}


@router.post("/jushuitan/import/preview")
def preview_import_jushuitan(
    file: UploadFile, wh_choices: str = Form(""),
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
):
    """解析聚水潭出库单 → 预览（不建单）。

    wh_choices：前端在预览里给「本仓停用/未建档的商品」选的仓（JSON：{商品名: 分仓 key}）。
    选中后这单就建到那个仓（用该仓启用的同名商品的关联结算），利润也记在那个仓。
    """
    drafts, failed, skip, unmapped, unmapped_list, unmatched_multi, meta = parse_jushuitan_draft(
        file, db, user, block_inactive=True, wh_choices=parse_wh_choices(wh_choices))
    return {
        "orders": [o.model_dump() for o in drafts],
        "skip": skip, "failed": failed, "failed_count": len(failed),
        # 提示（单子照建，只是某行没建出来）与失败分开报，见 _issue_level
        "notices": [f for f in failed if f.get("level") == "warn"],
        "unmapped_codes": sorted(unmapped),
        "unmapped": unmapped_list,
        "unmatched_multi": unmatched_multi,
        # 本次解析里命中的「放单仓」（芳谊放单仓…）：前端据此显示逐单刷单成本输入表
        "brush_warehouses": sorted({d.warehouse for d in drafts if is_brush_warehouse(d.warehouse)}),
        "brush_warehouse_names": list(BRUSH_WAREHOUSES),
        # 「快递+包装」默认值（元/单）：前端逐单预填这个数，用户可改
        "brush_default_fee": round(float(DEFAULT_BRUSH_FEE), 2),
        **meta,
    }


class JstRuleItem(BaseModel):
    external_code: str
    quantity: float = 1.0
    product_id: int | None = None


class JstRuleIn(BaseModel):
    doc_no: str = ""
    items: list[JstRuleItem] = []


@router.post("/pack-rules/from-jushuitan")
def create_rule_from_jushuitan(data: JstRuleIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """把导入时用户手动补选的一单多货组合写入「一单多货规则」，供后续自动命中。

    items.name 保留为聚水潭外部商品名（用于后续组合匹配），product_id 指向所选系统商品。
    已有同名规则则更新商品关联，保留已配置的纸箱/人工。
    """
    if not data.items:
        raise HTTPException(400, "没有组合商品")
    rule_items = []
    for it in data.items:
        name = (it.external_code or "").strip()
        if not name:
            raise HTTPException(400, "外部商品名不能为空")
        if not it.product_id:
            continue
        p = db.get(Product, it.product_id)
        if not p:
            raise HTTPException(400, f"商品不存在：{name}")
        rule_items.append({"name": name, "quantity": float(it.quantity or 1), "product_id": p.id})
    if not rule_items:
        raise HTTPException(400, "请为组合中的商品选择关联商品")
    combo_name = ",".join(
        f"{it['name']}*{fmt_qty(it['quantity'])}" if it["quantity"] != 1 else it["name"]
        for it in rule_items
    )
    existing = db.scalar(select(PackRule).where(PackRule.name == combo_name))
    if existing:
        existing.items = rule_items
        existing.is_active = True
        db.commit()
        return {"ok": True, "id": existing.id, "created": False}
    r = PackRule(
        name=combo_name, items=rule_items, box_type="", box_items=[],
        labor_price=None, box_ratio=1.0, remark="导入自动生成", is_active=True,
    )
    db.add(r)
    db.commit()
    db.refresh(r)
    return {"ok": True, "id": r.id, "created": True}


@router.post("/import/outbounds/confirm")
def confirm_import_outbounds(data: ConfirmOutIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return _confirm_orders(db, user, data.orders)


@router.post("/jushuitan/import/confirm")
def confirm_import_jushuitan(data: ConfirmOutIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    res = _confirm_orders(db, user, data.orders, strict_active=True)
    # 手动（古法）导入也要在「自动出库设置 → 执行记录」里留痕，触发=古法导入
    _log_manual_jst_import((data.source or "").strip(), res, orders=data.orders,
                           note="由「出库/销售 → 导入聚水潭出库单」逐单确认")
    return res


@router.post("/import/outbounds")
def import_outbounds(file: UploadFile, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = read_rows(file)
    mapping, start = detect_header(rows, OUTBOUND_ALIASES)
    if not mapping or "product" not in mapping:
        raise HTTPException(400, "未识别到出库表头（需包含「商品」列），请使用下载的出库导入模板")
    orders: dict[str, dict] = {}
    failed = []
    for i in range(start, len(rows)):
        row = rows[i]
        product_key = cell(row, mapping.get("product"))
        if not product_key:
            continue
        product = resolve_product(db, product_key)
        if not product:
            failed.append({"row": i + 1, "reason": f"商品「{product_key}」不存在"})
            continue
        unit = cell(row, mapping.get("unit"))
        if unit not in (product.conversions or {}):
            failed.append({"row": i + 1, "reason": f"商品「{product.name}」未配置单位「{unit}」"})
            continue
        qty = to_float(cell(row, mapping.get("quantity")), -1)
        price = to_float(cell(row, mapping.get("unit_price")), 0)
        if qty <= 0:
            failed.append({"row": i + 1, "reason": f"数量无效（{product_key}）"})
            continue
        doc_no = cell(row, mapping.get("doc_no")) or f"_r{i}"
        order = orders.setdefault(
            doc_no,
            {
                "date": norm_date(cell(row, mapping.get("date"))) or datetime.now().strftime("%Y-%m-%d"),
                "customer": cell(row, mapping.get("customer")),
                "operator": cell(row, mapping.get("operator")) or user.name,
                "remark": cell(row, mapping.get("remark")),
                "lines": [],
                "fee": 0.0,
            },
        )
        order["lines"].append(
            {"product_id": product.id, "unit": unit, "quantity": qty, "price": price}
        )
        order["fee"] += to_float(cell(row, mapping.get("pack_fee")))

    created, warnings = 0, []
    group = f"imp{uuid.uuid4().hex[:10]}"
    for doc_no, order in orders.items():
        if not order["lines"]:
            continue
        try:
            rec, warns = create_outbound(
                db,
                {
                    "customer": order["customer"], "operator": order["operator"],
                    "date": order["date"], "remark": order["remark"],
                    "lines": order["lines"], "pack_lines": [], "pack_fee_total": order["fee"],
                },
                operator=user.name,
                import_group=group,
            )
            db.flush()
            created += 1
            for w in warns:
                warnings.append(f"{rec.code}: {w}")
        except Exception as e:
            failed.append({"row": doc_no, "reason": str(e)})
    db.commit()
    return {"ok": True, "created": created, "failed": failed, "warnings": warnings, "failed_count": len(failed)}


# ---------------- 聚水潭：解析 / 关联 / 导入 ----------------
def _normalize_jushuitan_status(value) -> str:
    return re.sub(r"[\s\u3000]+", "", str(value or "")).strip()


def parse_jushuitan_name(name: str) -> list[tuple[str, float]]:
    """将聚水潭导出商品串拆成 (商品名, 数量) 列表，兼容中英文分隔符及序号前缀。"""
    out = []
    s = str(name or "").strip()
    if not s:
        return out
    s = s.replace("，", ",").replace("；", ";").replace("、", ",").replace("\n", ";").replace("\r", ";")
    s = re.sub(r"^\d+\.?\d*\s*\.\s*", "", s)
    for part in re.split(r"[;,]", s):
        part = part.strip()
        if not part:
            continue
        part = re.sub(r"^\d+\.?\d*\s*\.\s*", "", part)
        pm = re.match(r"^(.*?)\*(\d+(?:\.\d+)?)\s*$", part)
        if pm:
            product = pm.group(1).strip()
            qty = float(pm.group(2))
        else:
            product = part
            qty = 1.0
        product = product.strip("()[]{} ")
        if not product:
            continue
        out.append((product, qty))
    return out


# 聚水潭商品名开头的序号（如「1.牛奶芋头4.5斤50g＋」的「1.」）
JST_SERIAL_RE = re.compile(r"^\s*\d+\s*[.、,，)）]\s*")
# 聚水潭商品名中的单件规格：如 "京鲜生七彩花生2斤" → 每件 2斤
# 整件净重优先（斤/公斤/千克）——商品名里可能同时含“单颗克重”与“整件斤重”，
# 如「京喜红皮土豆80g+1斤(带箱」应为 1斤，而非单颗 80g。
SPEC_MAJOR_RE = re.compile(r"([\d.]+)\s*(公斤|千克|斤)")
# 单颗克重兜底（如 250g），仅当整名没有斤/公斤时才使用
SPEC_MINOR_RE = re.compile(r"([\d.]+)\s*(克|g|kg)")
UNIT_ALIAS = {"g": "克", "kg": "千克"}
# 计数单位优先顺序（含订单商品的「单」：1件订单商品 = 1 单）
COUNT_PREF = ["个", "单", "袋", "包", "盒", "箱", "件", "份"]


def parse_jst_spec(name: str) -> tuple[str | None, float | None]:
    """从外部商品名解析每件规格，如 '京鲜生七彩花生2斤' → ('斤', 2.0)。

    优先匹配整件净重（斤/公斤/千克）；整名无斤级重量时才回退到克/g（如 250g）。
    """
    s = str(name or "")
    m = SPEC_MAJOR_RE.search(s) or SPEC_MINOR_RE.search(s)
    if m:
        u = UNIT_ALIAS.get(m.group(2), m.group(2))
        return u, float(m.group(1))
    return None, None


def jst_spec_label(ext_name: str, unit: str = "", per_item: float = 0.0) -> str:
    """聚水潭一行的「规格」标签：外部商品名去掉开头序号。

    如「1.牛奶芋头4.5斤50g＋」→「牛奶芋头4.5斤50g＋」。外部名本身就是规格描述
    （4.5斤 / 3斤、50g+ / 30g+ 的差异都在名字里），把它写到出库行上，
    出库明细与报表才能「按每种规格」区分；解析不出时回退「每件X单位」。
    """
    name = JST_SERIAL_RE.sub("", str(ext_name or "").strip())
    if name:
        return name
    return f"每件{fmt_qty(per_item)}{unit}" if per_item else ""


def pick_jst_unit(product: Product, ext_name: str) -> tuple[str | None, float | None]:
    """决定聚水潭一行用哪个单位与每件数量（件数→实际数量的倍数关系）。

    优先级：
    1) 商品名内嵌规格（如 每件2斤 → 单位斤、每件数量2）；
    2) 商品已配置的计数单位（个/袋/包…，1件=1个/袋）；
    3) 基础单位本身是计数类；
    否则返回 (None, None)，交由调用方明确报错，避免错误入账。
    """
    conv = product.conversions or {}
    u, qty = parse_jst_spec(ext_name)
    if u and u in conv:
        return u, qty
    if u and product.base_unit == u:
        return u, qty
    for cu in COUNT_PREF:
        if cu in conv:
            return cu, 1.0
    if product.base_unit in COUNT_PREF:
        return product.base_unit, 1.0
    return None, None


# ---------------- 一单多货（打包规则）结算 ----------------
def _jst_combo_key(items) -> tuple:
    """一单多货组合去序规范化键：((名称, 数量), ...)，按名称排序，避免条目顺序影响匹配。"""
    return tuple(sorted((str(n).strip(), round(float(q), 6)) for n, q in items))


def _load_pack_rule_map(db: Session) -> dict:
    """载入启用的「一单多货打包规则」，键为规范化组合键。"""
    m = {}
    for r in db.execute(select(PackRule).where(PackRule.is_active.is_(True))).scalars():
        items = [(it.get("name"), it.get("quantity", 1)) for it in (r.items or [])]
        if items and all(str(it.get("name") or "").strip() for it in r.items):
            m[_jst_combo_key(items)] = r
    return m


def _resolve_labor_product(db: Session) -> Product | None:
    """查找人工打包费商品（人工明细行用于溯源）。"""
    return db.scalar(select(Product).where(Product.name == "人工打包费", Product.category == "人工"))


# 「提示」类问题：单子照建，只是某个明细行没建出来 / 人工改成按费用记。
# 报成「失败」会让人以为单子没建（也会和作废单混淆），所以在提示里说清楚。
_SOFT_ISSUE_KEYS = (
    "人工将按费用记入",
    "未关联订单商品",
    "未配置每件重量换算",
    "换算单位",
)


def _issue_level(reason: str) -> str:
    """问题分级：warn=提示（单子照建）/ fail=失败（这张单没建出来）。"""
    return "warn" if any(k in (reason or "") for k in _SOFT_ISSUE_KEYS) else "fail"


def _pack_rule_settle(db: Session, rule: PackRule, order_items: list[tuple[str, float]]):
    """按一单多货规则生成结算内容。

    order_items: 聚水潭解析出的 [(商品名, 数量)]。
    返回 (sale_lines, pack_lines, labor_fee, issues)
    - sale_lines: [{product, unit, per_item, qty, ext_name, spec}, ...]
    - pack_lines: 纸箱 + 人工明细行 [{product_id, unit, quantity, name, sale_product_id, cogs}, ...]
      · 单一销售商品：纸箱/人工归属该商品（sale_product_id 指向它）
      · 多货组合：归属整单规则（sale_product_id 为空，前端按规则组合展示）
    - labor_fee: 仅在无法生成人工明细行时回退为费用；否则为 0
    - issues: 未能关联/换算缺失的商品提示
    """
    qty_by_name: dict[str, float] = {}
    for n, q in order_items:
        qty_by_name[str(n).strip()] = qty_by_name.get(str(n).strip(), 0) + q
    sale_lines, issues, sale_pids = [], [], []
    for it in (rule.items or []):
        name = str(it.get("name") or "").strip()
        pid = it.get("product_id")
        p = db.get(Product, pid) if pid else None
        if not p:
            issues.append(f"「{name}」未关联订单商品，请在一单多货规则中维护")
            continue
        unit, per_item = pick_jst_unit(p, name)
        if unit is None or per_item is None:
            issues.append(f"「{name}」未配置每件重量换算（如 1个=1000克 或 每件2斤）")
            continue
        if unit not in (p.conversions or {}):
            issues.append(f"「{name}」换算单位「{unit}」未配置")
            continue
        q_orders = qty_by_name.get(name, float(it.get("quantity", 1) or 1))
        spec = jst_spec_label(name, unit, per_item)
        if q_orders > 1:
            spec += f"，合并{fmt_qty(q_orders)}件"
        sale_lines.append({
            "product": p, "unit": unit, "per_item": per_item,
            "qty": round(q_orders * per_item, 4), "ext_name": name,
            "spec": spec,
            # 规则内维护的扣减目标（库存大类）与倍数；未配置时留空，交由订单商品自身关联扣减
            "stock_product_id": it.get("stock_product_id"),
            "multiplier": float(it.get("multiplier", 1) or 1),
        })
        sale_pids.append(p.id)

    distinct_pids = {pid for pid in sale_pids if pid is not None}
    sp_id = next(iter(distinct_pids)) if len(distinct_pids) == 1 else None

    pack_lines = [
        {"product_id": b.get("product_id"), "unit": "个",
         "quantity": float(b.get("quantity", 1) or 1), "name": b.get("name", ""),
         "sale_product_id": sp_id, "cogs": None}
        for b in (rule.box_items or []) if b.get("product_id")
    ]

    labor_line = None
    labor_price = float(rule.labor_price or 0)
    if labor_price:
        lp = _resolve_labor_product(db)
        if lp:
            labor_line = {"product_id": lp.id, "unit": "单",
                          "quantity": 1.0, "name": lp.name,
                          "sale_product_id": sp_id, "cogs": labor_price}
        else:
            issues.append("未找到「人工打包费」商品，人工将按费用记入")
    if labor_line:
        pack_lines.append(labor_line)

    labor_fee = 0.0 if labor_line else labor_price
    return sale_lines, pack_lines, labor_fee, issues


def _settle_revenue(sale_lines: list[dict], revenue: float, price_map: dict[int, float] | None = None) -> None:
    """按商品实收单价/默认售价比例把实收金额分摊到各销售行（sale_lines 内写 qty_base / price / amount）。"""
    price_map = price_map or {}
    total = 0.0
    for ln in sale_lines:
        qb = unit_to_base(ln["product"], ln["unit"], ln["qty"])
        ln["qty_base"] = qb
        ln["_raw"] = _line_price_weight(ln["product"], qb, price_map)
        total += ln["_raw"]
    if total <= 0:
        total = sum(ln["qty_base"] for ln in sale_lines)
        for ln in sale_lines:
            ln["_raw"] = ln["qty_base"]
    for ln in sale_lines:
        amt = round(revenue * ln["_raw"] / total, 2) if total else 0.0
        ln["amount"] = amt
        ln["price"] = round(amt / ln["qty"], 4) if ln["qty"] else 0


def jushuitan_rows(rows, statuses: tuple | None = ("已出库",)) -> list[dict]:
    """解析聚水潭行。statuses 为 None 时接受全部状态（鲜货需求预演算），仅排除 作废/已删除/空。"""
    mapping, start = detect_header(rows, JUSHUITAN_COLS)
    if not mapping or "name" not in mapping:
        raise HTTPException(400, "未识别到聚水潭出库单表头（需包含「出库单号」「商品名称」等列）")
    result, skip = [], {"待出库": 0, "作废": 0, "其他": 0}
    for row in rows[start:]:
        status = _normalize_jushuitan_status(cell(row, mapping.get("status")))
        if statuses is None:
            if status in ("作废", "已删除", ""):
                skip[status if status in skip else "其他"] += 1
                continue
        elif status not in statuses:
            skip[status if status in skip else "其他"] += 1
            continue
        result.append(
            {
                "doc_no": cell(row, mapping.get("doc_no")),
                "date": norm_date(cell(row, mapping.get("date"))),
                "name": cell(row, mapping.get("name")),
                "amount": to_float(cell(row, mapping.get("amount"))),
                "shop": cell(row, mapping.get("shop")),
                "express": cell(row, mapping.get("express")),
                "track": cell(row, mapping.get("track")),
                "seller": cell(row, mapping.get("seller")),
                "customer": cell(row, mapping.get("customer")),
                "warehouse": cell(row, mapping.get("warehouse")),
            }
        )
    return result, skip


def auto_suggest(name: str, products: list[Product]) -> tuple[int | None, float]:
    n = _norm(name)
    best, best_score = None, 0.0
    for p in products:
        extra = [str((it or {}).get("code") or "") for it in (getattr(p, "codes", None) or [])
                 if isinstance(it, dict) and getattr(p, "multi_code", False)]
        for cand in (p.name, p.code, *extra):
            c = _norm(cand)
            if not c:
                continue
            if c == n:
                return p.id, 1.0
            score = difflib.SequenceMatcher(None, n, c).ratio()
            if score > best_score:
                best_score, best = score, p
    if best and best_score >= 0.35:
        return best.id, round(best_score, 3)
    return None, 0.0


# 自动新增时排除的库存分类（人工/包材/快递不作为关联大类）
_NO_AUTO_STOCK_CATS = ("人工", "包材", "快递")

# 尾部规格剥离：如「新鲜芦笋2斤」「新鲜天麻2斤8-10个」「牛奶芋头3斤30g＋」→ 基础名
_SPEC_TAIL_RE = re.compile(
    r"[\d.]+(?:\s*[－\-–]\s*[\d.]+)?\s*(?:斤|公斤|千克|克|g|kg|个|袋|包|盒|箱|件|份|瓶|支)[+\＋]?$"
)


def _strip_spec(name: str) -> str:
    """剥离商品名尾部的规格，得到基础名（如 新鲜芦笋2斤 → 新鲜芦笋）。"""
    s = str(name or "").strip()
    while True:
        n = _SPEC_TAIL_RE.sub("", s).strip()
        if n == s:
            return s
        s = n


def _match_stock(db: Session, ext_name: str) -> Product | None:
    """从外部商品名自动匹配对应的库存商品（大类，排除 人工/包材/快递）。

    策略：先剥离尾部规格后按基础名精确匹配库存商品名/编码（安全）；
          未命中时再按整名高阈值(0.7)模糊匹配，避免误配（如 西兰苔 ≠ 西兰花）。
    """
    base = _strip_spec(ext_name)
    stocks = [
        p for p in db.execute(select(Product).where(Product.product_type == "stock")).scalars()
        if p.category not in _NO_AUTO_STOCK_CATS
    ]
    for s in stocks:
        if s.name == base or s.code == base:
            return s
    if base == ext_name:
        return None
    pid, score = auto_suggest(base, stocks)
    if pid and score >= 0.7:
        return db.get(Product, pid)
    return None


def _suggest_candidates(db: Session, ext_name: str, top: int = 8) -> list[dict]:
    """为未关联的外部商品名返回候选系统商品（库存大类+订单小类，排除 人工/包材/快递），带匹配分数。

    策略与 _match_stock 保持一致：先按剥离规格后的基础名精确匹配，再按整名与基础名做模糊匹配；分数>=0.35 才进入候选。
    同时包含订单小类（order），因为一单多货规则按订单小类表达组合名。
    """
    base = _strip_spec(ext_name)
    cands = [
        p for p in db.execute(select(Product)).scalars()
        if p.category not in _NO_AUTO_STOCK_CATS and p.is_active is not False
    ]
    scored: list[tuple[float, int]] = []
    seen: set[int] = set()

    def _push(pid: int, score: float) -> None:
        if pid in seen:
            return
        seen.add(pid)
        scored.append((score, pid))

    n, b = _norm(ext_name), _norm(base)
    # 1) 基础名精确匹配优先（安全，绝不误配）
    for s in cands:
        if s.name == base or s.code == base:
            _push(s.id, 1.0)
    # 2) 整名/基础名模糊匹配
    for s in cands:
        sc = 0.0
        for cand in (s.name, s.code):
            c = _norm(cand)
            if not c:
                continue
            if c == n or c == b:
                sc = max(sc, 1.0)
            else:
                sc = max(sc, difflib.SequenceMatcher(None, n, c).ratio())
                if b != n:
                    sc = max(sc, difflib.SequenceMatcher(None, b, c).ratio())
        if sc >= 0.35:
            _push(s.id, sc)
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [
        {"id": pid, "name": db.get(Product, pid).name, "score": round(sc, 3)}
        for sc, pid in scored[:top]
        if db.get(Product, pid)
    ]


def _spec_multiplier(stock: Product, ext_name: str) -> float:
    """按外部商品名规格折算到库存默认单位的倍数（1 单订单商品消耗多少库存默认单位）。

    如「新鲜芦笋2斤」→ 2斤=1公斤（库存默认公斤）；「佛手柑大果2个」→ 2个；「新鲜芦笋250g」→ 0.25公斤。
    """
    du = stock.default_unit or stock.base_unit
    conv = stock.conversions or {}
    factor_du = conv.get(du, 1) or 1
    u, qty = parse_jst_spec(ext_name)  # 重量单位：斤/公斤/克
    if u and u in conv:
        return round(qty * conv[u] / factor_du, 6)
    m = re.search(r"([\d.]+)\s*(个|袋|包|盒|箱|件|份|瓶|支)", ext_name)  # 计数单位
    if m:
        cu = m.group(2)
        if du == cu:
            return round(float(m.group(1)), 6)
        f = conv.get(cu)
        if f:
            return round(float(m.group(1)) * f / factor_du, 6)
    return 1.0


def _auto_create_order(db: Session, ext_name: str, stock: Product | None = None) -> Product:
    """为外部商品自动新增订单商品（小类）。stock 为空则仅新增、不关联库存（待后续维护）。"""
    existing = db.scalar(select(Product).where(Product.name == ext_name))
    if existing:
        return existing
    if stock:
        mult = _spec_multiplier(stock, ext_name)
        spec = f"每单约 {fmt_qty(mult)}{stock.default_unit or stock.base_unit}"
        sid = stock.id
        cat = stock.category
    else:
        mult = 1.0
        spec = "未关联库存，待匹配"
        sid = None
        cat = "待分类"
    p = Product(
        code=ext_name,
        name=ext_name,
        category=cat,
        product_type="order",
        base_unit="单",
        default_unit="单",
        spec=spec,
        conversions={"单": 1},
        stock_product_id=sid,
        multiplier=mult,
        stock_links=[{"product_id": sid, "multiplier": mult}] if sid else [],
        is_active=True,
    )
    db.add(p)
    db.flush()
    return p


@router.post("/jushuitan/parse")
def parse_jushuitan(file: UploadFile, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # 关联页用于「发现商品并自动新增品类」，与出库状态无关：接受全部状态（仅排除作废）
    rows = read_rows(file)
    orders, skip = jushuitan_rows(rows, statuses=None)
    mapping_rows = list(db.execute(select(CodeMapping)).scalars())
    mapping_by_code = {m.external_code: m for m in mapping_rows}

    codes: dict[str, dict] = {}
    for o in orders:
        for ext_name, qty in parse_jushuitan_name(o["name"]):
            c = codes.setdefault(ext_name, {"external_code": ext_name, "count": 0})
            c["count"] += 1

    auto_created = 0
    for c in codes.values():
        su, sq = parse_jst_spec(c["external_code"])
        c["spec"] = f"{fmt_qty(sq)} {su}/件" if su and sq else ""
        m = mapping_by_code.get(c["external_code"])
        if m and m.product_id:
            # 已有映射：如指向订单商品（小类），修正为指向其关联的库存商品（大类）
            c["stock_product_name"] = ""
            tp = db.get(Product, m.product_id)
            if tp and tp.product_type == "order" and tp.stock_product_id:
                sp = db.get(Product, tp.stock_product_id)
                if sp and sp.product_type == "stock":
                    m.product_id = sp.id
                    c["stock_product_name"] = sp.name
            sp = db.get(Product, m.product_id)
            c["product_id"] = m.product_id
            c["product_name"] = tp.name if tp else ""
            c["stock_product_id"] = m.product_id if sp and sp.product_type == "stock" else None
            c["stock_product_name"] = c["stock_product_name"] or (sp.name if sp and sp.product_type == "stock" else "")
            c["score"] = m.auto_score
            c["status"] = "已关联"
            continue
        # 订单商品（小类）是否已存在：存在则不新增
        existed = db.scalar(select(Product).where(Product.name == c["external_code"]))
        if existed:
            order_p = existed
            c["status"] = "已存在"
        else:
            # 不存在：自动新增订单商品品类，并尝试与库存商品（大类）关键词关联
            stock = _match_stock(db, c["external_code"])
            order_p = _auto_create_order(db, c["external_code"], stock)
            auto_created += 1
            c["status"] = "自动新增"
        # 已存在但未关联库存的，补关键词关联
        if c["status"] == "已存在" and not order_p.stock_product_id:
            stock = _match_stock(db, c["external_code"])
            if stock:
                order_p.stock_product_id = stock.id
                order_p.multiplier = _spec_multiplier(stock, c["external_code"])
                order_p.stock_links = [{"product_id": stock.id, "multiplier": order_p.multiplier}]
                order_p.spec = f"每单约 {fmt_qty(order_p.multiplier)}{stock.default_unit or stock.base_unit}"
        # 编码关联统一指向库存商品（大类）；无匹配库存则不关联（留待人工）
        sp = db.get(Product, order_p.stock_product_id) if order_p.stock_product_id else None
        if sp and sp.product_type == "stock":
            _upsert_mapping(db, "jushuitan", c["external_code"], sp.id)
            c["product_id"] = sp.id
            c["stock_product_id"] = sp.id
            c["stock_product_name"] = sp.name
        else:
            c["product_id"] = order_p.id
            c["stock_product_id"] = None
            c["stock_product_name"] = ""
        c["product_name"] = order_p.name
        c["multiplier"] = order_p.multiplier
        c["score"] = 1.0
    db.commit()
    return {
        "total_orders": len(orders),
        "skip": skip,
        "auto_created": auto_created,
        "codes": sorted(codes.values(), key=lambda x: -x["count"]),
    }


@router.get("/mappings")
def list_mappings(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = list(db.execute(select(CodeMapping).order_by(CodeMapping.id.desc())).scalars())
    # 预取关联商品，避免逐条查询（史山遗留：原实现直接 m.product.name 触发 N+1）
    pids = {m.product_id for m in rows if m.product_id}
    prods = {
        p.id: p
        for p in db.execute(select(Product).where(Product.id.in_(pids))).scalars()
    } if pids else {}
    sp_ids = {p.stock_product_id for p in prods.values() if p.stock_product_id}
    sp_names = {
        p.id: p.name
        for p in db.execute(select(Product).where(Product.id.in_(sp_ids))).scalars()
    } if sp_ids else {}

    items, linked, linked_order, linked_stock = [], 0, 0, 0
    for m in rows:
        p = prods.get(m.product_id) if m.product_id else None
        items.append({
            "id": m.id,
            "source": m.source,
            "external_code": m.external_code,
            "external_name": m.external_name or m.external_code,
            "product_id": m.product_id,
            "product_name": p.name if p else "",
            "product_type": p.product_type if p else "",
            "product_category": p.category if p else "",
            "stock_product_id": p.stock_product_id if p else None,
            "stock_product_name": sp_names.get(p.stock_product_id, "") if p and p.stock_product_id else "",
            "auto_score": m.auto_score,
        })
        if p:
            linked += 1
            if p.product_type == "order":
                linked_order += 1
            else:
                linked_stock += 1

    return {
        "summary": {
            "total": len(items),
            "linked": linked,
            "unlinked": len(items) - linked,
            "linked_order": linked_order,
            "linked_stock": linked_stock,
        },
        "items": items,
    }


class MappingIn(BaseModel):
    source: str = "jushuitan"
    external_code: str
    product_id: int | None = None


class MappingBulkIn(BaseModel):
    source: str = "jushuitan"
    items: list[MappingIn]


def _upsert_mapping(db: Session, source: str, external_code: str, product_id: int | None):
    m = db.scalar(
        select(CodeMapping).where(CodeMapping.source == source, CodeMapping.external_code == external_code)
    )
    if m:
        m.product_id = product_id
        m.updated_at = datetime.now()
    else:
        db.add(CodeMapping(source=source, external_code=external_code, product_id=product_id))
    db.flush()


@router.post("/mappings")
def set_mapping(data: MappingIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _upsert_mapping(db, data.source, data.external_code, data.product_id)
    db.commit()
    return {"ok": True}


@router.post("/mappings/bulk")
def bulk_mappings(data: MappingBulkIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    for item in data.items:
        _upsert_mapping(db, data.source, item.external_code, item.product_id)
    db.commit()
    return {"ok": True, "saved": len(data.items)}


@router.post("/mappings/auto")
def auto_mappings(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # 只自动关联到库存商品（大类），且用基础名精确/高阈值匹配，避免旧版模糊误配（如 西兰苔≠西兰花）
    rows = list(db.execute(select(CodeMapping).where(CodeMapping.product_id.is_(None))).scalars())
    matched = 0
    for m in rows:
        stock = _match_stock(db, m.external_code)
        if stock:
            m.product_id = stock.id
            m.auto_score = 1.0
            m.updated_at = datetime.now()
            matched += 1
    db.commit()
    return {"ok": True, "matched": matched, "total": len(rows)}


class AiMappingsIn(BaseModel):
    source: str = "jushuitan"
    codes: list[str] = []
    # apply=False 时只做「试算」：调用大模型归并库存大类并给出关联方案，但不落库，
    # 由前端把方案展示给用户，用户确认后再以 apply=True 二次调用真正新增。
    apply: bool = True
    # 用户已确认的方案（试算时返回，原样回传）：带上它落库就不再问一次大模型，
    # 既快又保证「照你所见新增」，避免两次调用大模型结果不一致。
    plan: dict | None = None


# “AI 自动关联”：请大模型为一批未关联的聚水潭出库商品名归并出「库存大类」并分类，
# 系统据此自动新建库存商品 + 编码关联，随后前端重新解析出库单即可结算。
AI_SUGGEST_SYSTEM_PROMPT = """你正在帮助「企业台账系统」的用户处理出库单解析。当前有一批聚水潭出库商品名在系统中找不到，请自动把它们归并为若干个「库存大类商品」并给出分类，随后系统会为每个大类新增一条库存商品，并把每个原始商品名关联到对应大类，从而让出库单正常结算。

请按以下要求处理：
1. 把形态相同、只是规格/净重/包装/克重等级不同的外部商品名归为同一个「库存大类」。例如：
   「京喜红皮土豆80g+1斤(带箱」「京喜红皮土豆80g+净重1.8斤」「红皮土豆3斤100g+」「红皮土豆5斤200g+」→ 库存大类「红皮土豆」；
   「新鲜天麻大果1斤4-5个」「新鲜天麻特大果3斤10-13个」「新鲜有机天麻大果2斤8-10个」→ 库存大类「天麻」；
   「新鲜西兰苔2.5斤」「新鲜西兰苔4.5斤」→ 库存大类「西兰苔」。
2. 库存大类名称要尽可能短、只保留核心名，且必须是该组绝大多数外部商品名的【子串】（例如「红皮土豆」要被「京喜红皮土豆80g+1斤(带箱」包含），这样系统才能把商品名自动挂到正确的大类。不要把『斤/克/个/箱/带箱/净重/80g+/100g+』等规格字眼放进大类名；名称不要重复。
3. category 只能输出以下原始词之一：蔬菜、干货、商品。蔬菜鲜果类（土豆、天麻、西兰苔、雪莲果、芦笋等）选「蔬菜」；干制品选「干货」；无法确定选「商品」。
4. 只对用户给的商品名做归类，禁止新增用户没提到的商品名。
5. 只输出一个 JSON 对象，禁止输出 JSON 以外的文字、解释、markdown 代码块标记，紧凑单行。
JSON 结构：
{"products":[{"name":"红皮土豆","category":"蔬菜"}],"message":"用一句话说明将新增哪些库存大类并覆盖哪些商品名"}"""


def _ai_mapping_user_msg(names: list[str]) -> str:
    lines = []
    for n in names:
        u, q = parse_jst_spec(n)
        spec = f"{fmt_qty(q)} {u}" if u else ""
        lines.append(f"- {n}" + (f"　（解析为每件 {spec}，这只是规格不是大类名）" if spec else ""))
    return (
        "请为下面这些【未关联】的出库商品名归并库存大类并分类。\n"
        "注意：带『带箱/净重/80g+/100g+』等字样的都只是规格差别，应归到同一个库存大类。\n\n"
        + "\n".join(lines)
    )


_CAT_NORM = {"蔬菜": "蔬菜", "蔬菜类": "蔬菜", "干货": "干货", "干货类": "干货", "商品": "商品"}


def _create_ai_stock(db: Session, name: str, category: str) -> tuple[Product, bool]:
    """按名称取或新建库存大类商品（沿用标准重量换算体系）。返回 (商品, 是否新建)。"""
    p = db.scalar(select(Product).where(Product.name == name))
    if p:
        return p, False
    p = Product(
        name=name, code="", category=_CAT_NORM.get(category, "商品"),
        product_type="stock", base_unit="克", default_unit="公斤",
        conversions={"克": 1, "斤": 500, "公斤": 1000, "千克": 1000},
        spec="AI 自动新增（出库未关联）", sale_price=0.0, unit_cost=0.0,
        pack_items=[], pack_fee=0.0, is_active=True,
    )
    db.add(p)
    db.flush()
    return p, True


def _ai_stock_stub(name: str, category: str = "") -> Product:
    """未落库的库存大类占位对象：与 _create_ai_stock 同一套单位/换算，用于先算扣减倍数。"""
    return Product(
        name=name, category=category or "商品", product_type="stock",
        base_unit="克", default_unit="公斤",
        conversions={"克": 1, "斤": 500, "公斤": 1000, "千克": 1000},
    )


def _ai_plan(db: Session, names: list[str], products: list[dict]) -> tuple[list[dict], list[dict], list[str]]:
    """为每个外部商品名算出「订单商品（小类）→ 关联哪个库存大类、按几倍扣减」的方案。

    返回 (库存大类清单, 每个商品名的方案, 无法自动归属的商品名)。

    ⚠️ 必须落到**订单商品（小类）**并带倍数：平台名直接映射到库存大类会让出库行没有
    「关联结算」（大类不允许配关联），解析时会被判为未关联。倍数由 _spec_multiplier 按
    名字里的规格算，如「新鲜西兰苔4.5斤」+ 默认单位「公斤」→ 2.25（4.5斤 = 2.25 公斤）。

    库存大类的选取顺序：
      1) 已存在的库存大类，其名称是外部商品名的子串（取最长的，如「新鲜天麻大果2斤8-10个」→「天麻大果」）；
      2) AI 归并出的、名称是外部商品名子串的大类（没有同名商品则按该名称新建）；
      3) 都匹配不到 → 交给用户手动处理。
    """
    ai_items: list[dict] = []
    seen: set[str] = set()
    for pr in products:
        pname = str(pr.get("name") or "").strip()
        if not pname or pname in seen:
            continue
        seen.add(pname)
        ex = db.scalar(select(Product).where(Product.name == pname, Product.product_type == "stock"))
        ai_items.append({
            "name": pname,
            "category": _CAT_NORM.get(str(pr.get("category") or "").strip(), "商品"),
            "product_id": ex.id if ex else None,
        })

    plans: list[dict] = []
    leftover: list[str] = []
    need_new: dict[str, str] = {}   # 待新建的大类名 → 分类
    for name in names:
        stock = _match_stock(db, name)
        if stock is not None and stock.product_type != "stock":
            stock = None
        target_new = False
        if stock is None:
            picked = max((a["name"] for a in ai_items if a["name"] and a["name"] in name),
                         key=len, default=None)
            if picked:
                hit = next(a for a in ai_items if a["name"] == picked)
                if hit["product_id"]:
                    stock = db.get(Product, hit["product_id"])
                else:
                    stock = _ai_stock_stub(picked, hit["category"])
                    need_new[picked] = hit["category"]
                    target_new = True
        if stock is None:
            leftover.append(name)
            continue
        unit = stock.default_unit or stock.base_unit
        mult = _spec_multiplier(stock, name)
        plans.append({
            "code": name,
            "target": stock.name,                      # 目标库存大类
            "target_new": target_new,                  # 该大类是否需要新建
            "stock_product_id": stock.id,              # 未落库时为 None
            "multiplier": mult,                        # 1 单该商品扣多少「库存默认单位」
            "unit": unit,
            "spec": f"每单约 {fmt_qty(mult)}{unit}",
            "order_exists": bool(db.scalar(select(Product).where(
                Product.name == name, Product.product_type == "order"))),
        })

    for a in ai_items:
        a["is_new"] = a["name"] in need_new    # 只新建真正被引用到的大类
    return ai_items, plans, leftover


def _apply_ai_mappings(db: Session, names: list[str], products: list[dict],
                       overrides: dict[str, dict] | None = None) -> dict:
    """落库：建库存大类（仅被引用到的）+ 为每个平台商品名建**订单商品（小类）**并关联大类与倍数，
    最后把编码关联指到该小类（这样出库解析走「关联结算」，不会再被判为未关联）。

    overrides：用户在方案表里改过的行 {商品名: {"target": 大类名, "target_new": bool,
    "stock_product_id": id|None, "multiplier": 倍数}}，优先于自动计算的结果。
    """
    ai_items, plans, leftover = _ai_plan(db, names, products)
    overrides = overrides or {}

    # 用户改过的行：目标大类 / 倍数以用户的选择为准
    for pl in plans:
        ov = overrides.get(pl["code"])
        if not ov:
            continue
        tid = ov.get("stock_product_id")
        tname = str(ov.get("target") or "").strip()
        if tid:
            sp = db.get(Product, int(tid))
            if sp is None or sp.product_type != "stock":
                raise HTTPException(400, f"「{pl['code']}」的目标必须是库存大类")
            pl["target"] = sp.name
            pl["target_new"] = False
            pl["stock_product_id"] = sp.id
            pl["unit"] = sp.default_unit or sp.base_unit
        elif tname:
            pl["target"] = tname
            pl["target_new"] = True
            pl["stock_product_id"] = None
        mult_raw = ov.get("multiplier")
        if mult_raw not in (None, ""):
            try:
                mult = float(mult_raw)
            except (TypeError, ValueError):
                mult = 0.0
            if mult > 0:
                pl["multiplier"] = round(mult, 6)
        pl["spec"] = f"每单约 {fmt_qty(pl['multiplier'])}{pl['unit']}"

    # ⚠️ 只新建「最终方案里真正会用到、且还不存在」的库存大类。
    # 用户在方案表里把某行目标改成了已有大类时，AI 原本建议新建的那个大类**不能再建**，
    # 否则会出现用户没同意、也用不到的多余大类（如把「红皮土豆5斤200g+」改指「红皮土豆大果」后仍建出「红皮土豆」）。
    created_products: list[dict] = []
    stock_id_by_name: dict[str, int] = {}
    for pl in plans:
        tname = pl.get("target") or ""
        if not tname or pl.get("stock_product_id"):
            continue
        if tname in stock_id_by_name:
            continue
        existing = db.scalar(select(Product).where(
            Product.name == tname, Product.product_type == "stock"))
        if existing:
            pl["stock_product_id"] = existing.id
            pl["target_new"] = False
            continue
        cat = next((a["category"] for a in ai_items if a["name"] == tname), "商品")
        p, is_new = _create_ai_stock(db, tname, cat)
        stock_id_by_name[tname] = p.id
        if is_new:
            created_products.append({"name": p.name, "product_id": p.id})
    for a in ai_items:
        if a["name"] in stock_id_by_name:
            a["product_id"] = stock_id_by_name[a["name"]]

    created_orders: list[dict] = []
    mapped = 0
    for pl in plans:
        stock = None
        if pl["stock_product_id"]:
            stock = db.get(Product, pl["stock_product_id"])
        if stock is None:
            sid = stock_id_by_name.get(pl["target"])
            stock = db.get(Product, sid) if sid else None
        if stock is None:
            stock = db.scalar(select(Product).where(
                Product.name == pl["target"], Product.product_type == "stock"))
        if stock is None:
            leftover.append(pl["code"])
            continue
        order_p = db.scalar(select(Product).where(
            Product.name == pl["code"], Product.product_type == "order"))
        if order_p is None:
            order_p = _auto_create_order(db, pl["code"], stock)
            created_orders.append({"name": order_p.name, "product_id": order_p.id})
        # 关联结算（含倍数）：新老小类都按当前规格刷新
        order_p.stock_product_id = stock.id
        order_p.multiplier = pl["multiplier"]
        order_p.stock_links = [{"product_id": stock.id, "multiplier": pl["multiplier"]}]
        m = db.scalar(select(CodeMapping).where(
            CodeMapping.source == "jushuitan", CodeMapping.external_code == pl["code"]))
        if m:
            m.product_id = order_p.id
            m.updated_at = datetime.now()
        else:
            db.add(CodeMapping(source="jushuitan", external_code=pl["code"],
                               external_name=pl["code"], product_id=order_p.id))
        mapped += 1
    db.commit()
    msg = (f"新增 {len(created_products)} 个库存大类、{len(created_orders)} 个订单商品（小类），"
           f"已为 {mapped}/{len(names)} 个平台商品名建立关联结算（按规格倍数扣减对应大类库存）。")
    if leftover:
        msg += f"仍有 {len(leftover)} 个无法自动关联：{'、'.join(leftover)}，请手动到「关联明细」补充。"
    return {
        "ok": True, "created_products": created_products, "created_orders": created_orders,
        "products": ai_items, "mappings": plans, "mapped": mapped,
        "total": len(names), "leftover": leftover, "message": msg,
    }


def _preview_ai_mappings(db: Session, names: list[str], products: list[dict]) -> dict:
    """只试算不落库：返回将新建的库存大类、每个平台商品名的「关联结算」方案（含倍数）与无法自动归属的名。"""
    ai_items, plans, leftover = _ai_plan(db, names, products)
    new_cnt = sum(1 for a in ai_items if a["is_new"])
    order_new = sum(1 for p in plans if not p["order_exists"])
    msg = (f"计划新增 {new_cnt} 个库存大类、{order_new} 个订单商品（小类），"
           f"为 {len(plans)}/{len(names)} 个平台商品名建立关联结算（按规格倍数扣减对应大类库存）。")
    if leftover:
        msg += f"仍有 {len(leftover)} 个无法自动关联：{'、'.join(leftover)}，请手动补充。"
    return {
        "ok": True, "dry_run": True, "products": ai_items, "mappings": plans,
        "created_products": [], "created_orders": [],
        "mapped": len(plans), "total": len(names), "leftover": leftover, "message": msg,
    }


@router.post("/mappings/ai-suggest")
def ai_suggest_mappings(data: AiMappingsIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """AI 自动新增库存大类 + 编码关联，供出库解析未关联商品时一键补全。

    apply=False（默认由前端传入）：只试算并返回方案，供用户确认；apply=True 时真正落库。
    """
    names = list(dict.fromkeys(n.strip() for n in (data.codes or []) if n and n.strip()))
    if not names:
        raise HTTPException(400, "没有需要关联的商品名")
    overrides = None
    if data.apply and data.plan:
        # 用户已确认的方案：直接照它落库，不再问一次大模型
        products = data.plan.get("products") or []
        if data.plan.get("edited"):
            # 用户在方案表里改过目标大类 / 倍数 → 以他改的为准
            overrides = {
                str(m.get("code")): m
                for m in (data.plan.get("mappings") or [])
                if m.get("code")
            }
    else:
        cfg = _llm_config()
        if not cfg.get("api_key"):
            raise HTTPException(400, "未配置 LLM（product_rules.json 的 llm 段），无法使用 AI 自动关联")
        try:
            parsed = _extract_json(_chat(cfg, AI_SUGGEST_SYSTEM_PROMPT, _ai_mapping_user_msg(names)))
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(502, f"AI 归并库存大类失败：{type(e).__name__}: {e}")
        products = parsed.get("products") or []
    if not data.apply:
        return _preview_ai_mappings(db, names, products)
    res = _apply_ai_mappings(db, names, products, overrides)
    res["dry_run"] = False
    return res


@router.delete("/mappings")
def clear_mappings(source: str = "jushuitan", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    for m in db.execute(select(CodeMapping).where(CodeMapping.source == source)).scalars():
        db.delete(m)
    db.commit()
    return {"ok": True}


@router.delete("/mappings/{mid}")
def delete_mapping(mid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    m = db.get(CodeMapping, mid)
    if not m:
        raise HTTPException(404, "关联记录不存在")
    db.delete(m)
    db.commit()
    return {"ok": True}


@router.post("/jushuitan/import")
def import_jushuitan(file: UploadFile, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """一键导入（设置页的旧入口，保留兼容）。

    以前这里是另一套简化逻辑：不写「规格」、不走店铺扣点/一单多货规则、也不会按订单商品（小类）
    与「代发」结算，导致出库明细里各规格挤在一个库存大类上、代发商品标不出来。
    现在直接复用「出库页 → 导入聚水潭出库单」的同一套解析 + 落库，口径完全一致。
    """
    drafts, failed, skip, unmapped, unmapped_list, unmatched_multi, _meta = parse_jushuitan_draft(
        file, db, user, block_inactive=True)
    # 注意：_confirm_orders 按对象属性取字段（o.lines / o.customer…），必须传 DraftOrder 本身，
    # 传 model_dump() 出来的 dict 会在 o.lines 处 AttributeError（这条旧入口以前就是这么挂的）
    res = _confirm_orders(db, user, drafts)
    # 手动（古法）导入也进「自动出库设置 → 执行记录」，触发=古法导入（跳过按状态统计附在说明里）
    skip_note = "、".join(f"{k} {v}单" for k, v in (skip or {}).items() if v) if isinstance(skip, dict) else ""
    _log_manual_jst_import((file.filename or "").strip(), res, orders=drafts,
                           note=f"跳过（{skip_note}）" if skip_note else "由「导入与关联 → 一键导入」确认")
    return {
        **res,
        "skip": skip,
        "failed": failed,
        "unmapped_codes": sorted(unmapped),
        "unmapped": unmapped_list,
        "unmatched_multi": unmatched_multi,
        "failed_count": len(failed),
    }
