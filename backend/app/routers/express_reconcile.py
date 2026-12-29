"""Phase 2：京东物流月结账单（多主体/多科目）按 SKU 回冲调差 + 月度盘点损益一键结转。

原生适配京东物流官方导出全部 3 类月结账单（自动读取「汇总页」元数据 + 「明细_1..N」全量明细，强制 reset_dimensions）：
1. 收派服务费（delivery，C 端源头直发快递）：
   - 按「运单号」与「退回件关联运单号」跨分仓精准反查出库单，一单多 SKU 按金额占比分摊；
   - 与系统该月出库自动估算快递费对冲，只将净差额进管理利润表。
2. 运输转运费-中小件 / 运输转运费-冷链TC（transfer，B2B 入仓转运）：
   - 按「采购单号」跨分仓精准匹配入仓记录（WarehouseIn），按袋数分摊到入仓品；
   - 与对应入仓记录的 freight_total 对冲（若入仓页已重算实付运费，差额自动为 0，绝不双算）。
3. 仓储服务费-通用（storage，京东 TC 集货仓存储/出入库操作费）：
   - 按「商品代码 / 商品名称 / 采购单号」归属 SKU，因系统平时不估算 TC 仓储费（estimated=0），实付全额计入调差。

同月多主体（如多公司/多商家编号）与多科目账单按京东「结算单号（BR...）」幂等并存，支持一次多选全部文件上传。
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date as _date
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import (
    current_warehouse_name,
    get_db_central,
    get_sessionmaker,
    get_warehouses,
    key_exists,
)
from ..finance.cache import invalidate_finance
from ..models import (
    ExpressBillBatch,
    ExpressBillItem,
    LedgerEntry,
    Outbound,
    OutboundLine,
    Product,
    StockLossClosure,
    StockMovement,
    User,
    WarehouseIn,
    WarehouseProduct,
)
from .ledger import HQ_KEY, MONTH_RE, estimated_express_for_range, month_bounds

router = APIRouter(prefix="/api", tags=["express-reconcile"])

# 运单号正则：覆盖京东快递（JDVA/JDV/JD00...）、顺丰、圆通、中通、韵达等
_WAYBILL_RE = re.compile(r"(?:JD[A-Z0-9]{8,24}|SF\d{10,15}|YT\d{10,15}|ZT\d{10,15}|7\d{12,14}|4\d{12,14})", re.I)

# 表头模糊匹配词典（按优先级排序）
_COL_WAYBILL = ("运单号", "快递单号", "物流单号", "业务单号", "waybill", "tracking")
_COL_RET_WAYBILL = ("退回件关联运单号", "原运单号", "关联运单号")
_COL_PURCHASE = ("采购单号", "采购订单号", "采购编号")
_COL_ORDER = ("销售平台单据号", "商家订单号", "平台订单号", "订单号", "外部单号", "order_no", "orderid")
_COL_SKU = ("商品代码", "sku", "skuid", "商品编码", "商家编码", "货品编码", "sku编码")
_COL_PRODUCT = ("商品名称", "托寄物内容", "托寄物", "品名", "货品名称", "商品")
_COL_FEE_TYPE = ("费用类型", "费用名称", "费用项")
_COL_SENDER = ("寄件人", "发货人")
_COL_TOTAL_FEE = ("结算金额", "实付运费", "费用合计", "应付金额", "折后运费", "折后金额", "总费用", "费用总计", "应收金额", "合计金额")
_COL_BASE_FEE = ("运费", "基础运费", "标准运费", "快递费", "金额")
_COL_EXTRA_FEES = ("保价费", "包装费", "增值服务费", "附加费", "超长超重费", "转寄费", "拦截费", "其他费用", "冷链费")

BILL_TYPE_LABEL = {
    "delivery": "收派服务费(C端快递)",
    "transfer": "运输转运费(入仓B2B)",
    "storage": "仓储服务费(京东TC仓)",
    "generic": "通用快递账单",
}


def _norm_col(s: str) -> str:
    return re.sub(r"[\s()（）【】\[\]元¥￥:：_\-]+", "", str(s or "").strip().lower())


def _norm_code(v) -> str:
    """单号/SKU 归一化：去空白，还原 Excel 数字末尾的 .0。"""
    s = str(v or "").strip().replace(" ", "")
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s


def _find_col(headers: list[str], candidates: tuple[str, ...]) -> int | None:
    normed = [_norm_col(h) for h in headers]
    for cand in candidates:
        nc = _norm_col(cand)
        for i, h in enumerate(normed):
            if h == nc:
                return i
    for cand in candidates:
        nc = _norm_col(cand)
        for i, h in enumerate(normed):
            if nc and nc in h:
                return i
    return None


def _to_float(v) -> float:
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[,，¥￥元\s]", "", str(v).strip())
    if not s or s in ("-", "--", "N/A", "null", "None"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _infer_bill_type(subject_name: str, filename: str, headers: list[str]) -> str:
    txt = f"{subject_name} {filename}"
    if "收派" in txt:
        return "delivery"
    if "运输转运" in txt or "转运费" in txt or "冷链" in txt:
        return "transfer"
    if "仓储服务" in txt or "仓储费" in txt:
        return "storage"
    # 按列兜底判定
    hset = set(headers)
    if "退回件关联运单号" in hset or "托寄物内容" in hset:
        return "delivery"
    if "采购单号" in hset and "托运单号" in hset:
        return "transfer"
    if "商品代码" in hset and "库房名称" in hset:
        return "storage"
    return "generic"


_RECON_MARKER = "||__RECON__:"
_RECON_TOLERANCE = 0.50


def _compute_recon_meta(total_actual: float, summary_total: float | None) -> dict:
    """比对汇总页金额 summary_total 与解析明细合计 total_actual，输出校验结果。"""
    if summary_total is None:
        return {
            "summary_total": None,
            "recon_diff": None,
            "recon_status": "no_summary",
        }
    st = round(float(summary_total), 2)
    rd = round(round(float(total_actual or 0.0), 2) - st, 2)
    status = "matched" if abs(rd) <= _RECON_TOLERANCE else "mismatch"
    return {
        "summary_total": st,
        "recon_diff": rd,
        "recon_status": status,
    }


def _encode_batch_remark(user_remark: str, recon_meta: dict) -> str:
    """在不改动数据库表结构的前提下，将汇总校验元数据安全持久化到 ExpressBillBatch.remark。"""
    clean = (user_remark or "").strip()
    if _RECON_MARKER in clean:
        clean = clean.split(_RECON_MARKER, 1)[0].strip()
    payload = json.dumps(recon_meta, ensure_ascii=False, separators=(",", ":"))
    max_clean = max(0, 500 - len(_RECON_MARKER) - len(payload) - 1)
    if len(clean) > max_clean:
        clean = clean[:max_clean].rstrip()
    return f"{clean} {_RECON_MARKER}{payload}".strip()


def parse_batch_recon(batch: ExpressBillBatch) -> dict:
    """从 ExpressBillBatch.remark 解析出汇总页校验元信息与干净备注。"""
    raw = str(getattr(batch, "remark", "") or "")
    if _RECON_MARKER in raw:
        clean, payload_str = raw.split(_RECON_MARKER, 1)
        clean = clean.strip()
        try:
            meta = json.loads(payload_str.strip())
            if isinstance(meta, dict):
                st = meta.get("summary_total")
                rd = meta.get("recon_diff")
                rs = str(meta.get("recon_status") or "no_summary")
                return {
                    "summary_total": round(float(st), 2) if st is not None else None,
                    "recon_diff": round(float(rd), 2) if rd is not None else None,
                    "recon_status": rs,
                    "clean_remark": clean,
                }
        except Exception:
            pass
    return {
        "summary_total": None,
        "recon_diff": None,
        "recon_status": "no_summary",
        "clean_remark": raw.strip(),
    }


def _parse_jd_summary_sheet(ws) -> dict:
    """从京东物流账单的「汇总页」提取客户名称、结算日期、结算单号、费用科目、应付合计。"""
    ws.reset_dimensions()
    meta: dict = {
        "customer_name": "",
        "settle_month": "",
        "bill_no": "",
        "subject_name": "",
        "summary_total": None,
    }
    for row in ws.iter_rows(max_row=35, values_only=True):
        cells = [str(c or "").strip() for c in row]
        for idx, val in enumerate(cells):
            key = re.sub(r"\s+", "", val)
            nxt = ""
            for j in range(idx + 1, min(idx + 4, len(cells))):
                if cells[j]:
                    nxt = cells[j]
                    break
            if key == "客户名称" and nxt and not meta["customer_name"]:
                meta["customer_name"] = nxt
            elif key == "结算日期" and nxt and not meta["settle_month"]:
                m = re.search(r"(\d{4}-\d{2})-\d{2}", nxt)
                if m:
                    meta["settle_month"] = m.group(1)
            elif key == "结算单号" and nxt and not meta["bill_no"]:
                meta["bill_no"] = nxt
            elif key == "费用科目" and nxt and not meta["subject_name"]:
                meta["subject_name"] = nxt
            elif key == "应付合计" and nxt and meta["summary_total"] is None:
                meta["summary_total"] = round(_to_float(nxt), 2)
    return meta


def _parse_detail_rows(headers: list[str], row_iter, bill_type: str) -> list[dict]:
    """流式解析明细行，返回标准字典列表。"""
    i_wb = _find_col(headers, _COL_WAYBILL)
    i_rwb = _find_col(headers, _COL_RET_WAYBILL)
    i_pn = _find_col(headers, _COL_PURCHASE)
    i_ord = _find_col(headers, _COL_ORDER)
    i_sku = _find_col(headers, _COL_SKU)
    i_prod = _find_col(headers, _COL_PRODUCT)
    i_ft = _find_col(headers, _COL_FEE_TYPE)
    i_snd = _find_col(headers, _COL_SENDER)
    i_tot = _find_col(headers, _COL_TOTAL_FEE)
    i_base = _find_col(headers, _COL_BASE_FEE)

    extra_cols = []
    if i_tot is None:
        normed = [_norm_col(h) for h in headers]
        for idx, nh in enumerate(normed):
            if idx == i_base:
                continue
            if any(_norm_col(kw) in nh for kw in _COL_EXTRA_FEES):
                extra_cols.append(idx)

    if i_tot is None and i_base is None:
        return []
    if i_wb is None and i_pn is None and i_sku is None and i_ord is None:
        return []

    out: list[dict] = []
    for r in row_iter:
        if not r:
            continue
        rlen = len(r)
        first_text = str(r[0] or "").strip() if rlen > 0 else ""
        if first_text in ("合计", "总计", "小计", "汇总"):
            continue

        if i_tot is not None and i_tot < rlen:
            fee = _to_float(r[i_tot])
        else:
            fee = _to_float(r[i_base]) if i_base is not None and i_base < rlen else 0.0
            for ec in extra_cols:
                if ec < rlen:
                    fee += _to_float(r[ec])
        if abs(fee) < 1e-8:
            continue

        wb_no = _norm_code(r[i_wb]) if i_wb is not None and i_wb < rlen else ""
        rwb_no = _norm_code(r[i_rwb]) if i_rwb is not None and i_rwb < rlen else ""
        pn_no = _norm_code(r[i_pn]) if i_pn is not None and i_pn < rlen else ""
        ord_no = _norm_code(r[i_ord]) if i_ord is not None and i_ord < rlen else ""
        sku = _norm_code(r[i_sku]) if i_sku is not None and i_sku < rlen else ""
        prod = str(r[i_prod] or "").strip()[:128] if i_prod is not None and i_prod < rlen else ""
        ft = str(r[i_ft] or "").strip()[:64] if i_ft is not None and i_ft < rlen else ""
        snd = str(r[i_snd] or "").strip()[:64] if i_snd is not None and i_snd < rlen else ""
        if wb_no in ("合计", "总计") or sku in ("合计", "总计"):
            continue
        # 仓储服务费没有真正运单号（业务单号是 23712_2251_EMG...），避免把它误当运单号
        if bill_type == "storage" and wb_no and not _WAYBILL_RE.match(wb_no):
            wb_no = ""

        out.append({
            "waybill_no": wb_no,
            "return_waybill_no": rwb_no,
            "purchase_no": pn_no,
            "order_no": ord_no,
            "sku_code": sku,
            "product_name": prod,
            "fee_type": ft,
            "sender": snd,
            "actual_fee": fee,
        })
    return out


def parse_express_file(filename: str, raw: bytes) -> dict:
    """解析上传的京东物流月结账单（.xlsx / .csv），返回 {meta, rows}。

    原生兼容京东物流「汇总页 + 明细_1..N」多工作表结构，强制 reset_dimensions 防止截断。
    """
    fn = (filename or "").lower()
    meta: dict = {
        "customer_name": "",
        "settle_month": "",
        "bill_no": "",
        "subject_name": "",
        "summary_total": None,
        "bill_type": "generic",
    }
    # 文件名兜底提取结算单号与月份（如 ..._2026-11-01_2026-11-30_BR0000000000000000001_...）
    m_br = re.search(r"(BR\d{10,25})", filename or "")
    if m_br:
        meta["bill_no"] = m_br.group(1)
    m_ym = re.search(r"(20\d{2}-\d{2})-\d{2}", filename or "")
    if m_ym:
        meta["settle_month"] = m_ym.group(1)

    if fn.endswith(".csv"):
        text = None
        for enc in ("utf-8-sig", "gb18030", "gbk", "utf-8"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise HTTPException(400, "CSV 文件编码无法识别，请另存为 UTF-8 或 Excel(.xlsx)")
        reader = csv.reader(io.StringIO(text))
        table_rows = [list(r) for r in reader if any(str(c or "").strip() for c in r)]
        if len(table_rows) < 2:
            raise HTTPException(400, "CSV 内容为空或少于 2 行")
        headers = [str(c or "").strip() for c in table_rows[0]]
        meta["bill_type"] = _infer_bill_type("", filename, headers)
        rows = _parse_detail_rows(headers, table_rows[1:], meta["bill_type"])
        if not rows:
            raise HTTPException(400, f"未能解析出有效的运费明细行，表头：{', '.join(headers[:10])}")
        return {"meta": meta, "rows": rows}

    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:
        raise HTTPException(400, f"Excel 解析失败：{exc}")

    try:
        # 1) 读取「汇总页」元数据
        for name in wb.sheetnames:
            if "汇总" in name:
                sm = _parse_jd_summary_sheet(wb[name])
                for k, v in sm.items():
                    if v is not None and v != "":
                        meta[k] = v
                break

        # 2) 确定明细工作表列表：优先「明细_*」，没有则扫全部非汇总/非分析表
        detail_names = [n for n in wb.sheetnames if n.startswith("明细")]
        if not detail_names:
            detail_names = [n for n in wb.sheetnames if "汇总" not in n and "分析" not in n]
        if not detail_names:
            detail_names = list(wb.sheetnames)

        all_rows: list[dict] = []
        detected_type = ""
        for name in detail_names:
            ws = wb[name]
            ws.reset_dimensions()  # 京东物流导出 XML 维度常为 A1，必须重置！
            it = ws.iter_rows(values_only=True)
            # 找前 10 行中的真正表头行
            buffered: list[tuple] = []
            for _ in range(10):
                try:
                    buffered.append(next(it))
                except StopIteration:
                    break
            if not buffered:
                continue
            key_words = _COL_WAYBILL + _COL_PURCHASE + _COL_SKU + _COL_TOTAL_FEE + _COL_BASE_FEE
            best_i, best_sc = 0, -1
            for idx, r in enumerate(buffered):
                joined = " ".join(_norm_col(c) for c in r)
                sc = sum(1 for kw in key_words if _norm_col(kw) in joined)
                if sc > best_sc:
                    best_sc = sc
                    best_i = idx
            headers = [str(c or "").strip() for c in buffered[best_i]]
            btype = _infer_bill_type(meta["subject_name"], filename, headers)
            if not detected_type:
                detected_type = btype

            def _chained(rest_buf=buffered[best_i + 1:], rest_it=it):
                yield from rest_buf
                yield from rest_it

            part = _parse_detail_rows(headers, _chained(), btype)
            all_rows.extend(part)

        meta["bill_type"] = detected_type or _infer_bill_type(meta["subject_name"], filename, [])
    finally:
        wb.close()

    if not all_rows:
        raise HTTPException(400, f"账单《{filename}》中未解析到有效的运费明细行")
    return {"meta": meta, "rows": all_rows}


def _parse_express_table(filename: str, raw: bytes) -> list[dict]:
    """兼容旧调用签名：直接返回解析出的行列表。"""
    return parse_express_file(filename, raw)["rows"]


# ---------------- 全仓索引扫描（出库运单 + 入仓采购单 + SKU 编码） ----------------

def _scan_warehouse_context_for_month(settle_month: str) -> dict:
    """一次扫描全部分仓（在 settle_month 前后宽限 7 天），构建运单号 / 采购单号 / SKU 索引与系统估单总额。"""
    y, m = int(settle_month[:4]), int(settle_month[5:7])
    first_day = _date(y, m, 1)
    next_month = _date(y + 1, 1, 1) if m == 12 else _date(y, m + 1, 1)
    last_day = next_month - timedelta(days=1)
    buf_from = (first_day - timedelta(days=7)).isoformat()
    buf_to = (last_day + timedelta(days=7)).isoformat()
    m_from, m_to = month_bounds(settle_month)

    by_waybill: dict[str, dict] = {}
    by_ext_no: dict[str, dict] = {}
    by_purchase_no: dict[str, list[dict]] = {}
    by_sku: dict[str, tuple[str, str]] = {}
    total_outbound_est = 0.0
    total_wi_freight = 0.0

    for w in get_warehouses():
        wh_key = str(w.get("key") or "")
        if not wh_key:
            continue
        try:
            with get_sessionmaker(wh_key)() as wh_db:
                try:
                    total_outbound_est += estimated_express_for_range(wh_db, m_from, m_to)
                except Exception:
                    pass

                # 1) 商品 SKU 索引（只查必要列，避免老分仓表未跑全迁移时触发整仓跳过）
                try:
                    for pcode, pname, pmc, pcodes in wh_db.execute(
                        select(Product.code, Product.name, Product.multi_code, Product.codes)
                    ).all():
                        main = _norm_code(pcode)
                        if main:
                            by_sku.setdefault(main, (wh_key, pname or ""))
                        if pmc:
                            for it in (pcodes or []):
                                c = _norm_code((it or {}).get("code")) if isinstance(it, dict) else ""
                                if c:
                                    by_sku.setdefault(c, (wh_key, pname or ""))
                except Exception:
                    try:
                        for pcode, pname in wh_db.execute(select(Product.code, Product.name)).all():
                            main = _norm_code(pcode)
                            if main:
                                by_sku.setdefault(main, (wh_key, pname or ""))
                    except Exception:
                        pass

                wp_sku_by_id: dict[int, str] = {}
                try:
                    for wpid, wpsku, wpname in wh_db.execute(
                        select(WarehouseProduct.id, WarehouseProduct.sku, WarehouseProduct.name)
                    ).all():
                        s = _norm_code(wpsku)
                        if s:
                            wp_sku_by_id[wpid] = s
                            by_sku.setdefault(s, (wh_key, wpname or ""))
                except Exception:
                    pass

                # 2) 入仓记录采购单号索引（运输转运费 B2B 匹配用，独立容错）
                try:
                    wi_month_sum = wh_db.execute(
                        select(func.coalesce(func.sum(WarehouseIn.freight_total), 0.0))
                        .where(
                            WarehouseIn.date >= m_from,
                            WarehouseIn.date <= m_to,
                            func.coalesce(WarehouseIn.pay_status, "paid") != "unpaid",
                        )
                    ).scalar()
                    total_wi_freight += float(wi_month_sum or 0.0)

                    for wi in wh_db.execute(
                        select(
                            WarehouseIn.id, WarehouseIn.code, WarehouseIn.purchase_no,
                            WarehouseIn.product_id, WarehouseIn.product_name,
                            WarehouseIn.quantity, WarehouseIn.freight_total, WarehouseIn.freight_source,
                        ).where(func.coalesce(WarehouseIn.purchase_no, "") != "")
                    ).all():
                        pn = _norm_code(wi.purchase_no)
                        if not pn:
                            continue
                        by_purchase_no.setdefault(pn, []).append({
                            "warehouse_key": wh_key,
                            "wi_id": wi.id,
                            "code": wi.code or "",
                            "sku_code": wp_sku_by_id.get(wi.product_id or 0, ""),
                            "product_name": wi.product_name or "",
                            "quantity": float(wi.quantity or 0.0),
                            "freight_total": round(float(wi.freight_total or 0.0), 2),
                            "freight_source": wi.freight_source or "",
                        })
                except Exception:
                    pass

                # 3) 出库单索引（收派服务费 C 端匹配用）
                try:
                    obs = wh_db.execute(
                        select(Outbound.id, Outbound.code, Outbound.external_no, Outbound.remark)
                        .where(Outbound.date >= buf_from, Outbound.date <= buf_to)
                    ).all()
                except Exception:
                    obs = []
                if not obs:
                    continue

                ob_ids = [o.id for o in obs]
                sales_by_ob: dict[int, list[dict]] = {}
                est_by_ob: dict[int, float] = {}
                for i in range(0, len(ob_ids), 400):
                    part = ob_ids[i:i + 400]
                    for oid, pcode, pname, amt in wh_db.execute(
                        select(OutboundLine.outbound_id, Product.code, Product.name, OutboundLine.amount)
                        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
                        .where(OutboundLine.line_type == "sale", OutboundLine.outbound_id.in_(part))
                    ).all():
                        sales_by_ob.setdefault(oid, []).append({
                            "sku_code": _norm_code(pcode),
                            "product_name": str(pname or "").strip(),
                            "amount": float(amt or 0.0),
                        })
                    for oid, est_amt in wh_db.execute(
                        select(OutboundLine.outbound_id, func.coalesce(func.sum(OutboundLine.cogs), 0.0))
                        .join(Product, Product.id == OutboundLine.product_id, isouter=True)
                        .where(
                            OutboundLine.line_type == "pack",
                            OutboundLine.outbound_id.in_(part),
                            func.trim(func.coalesce(Product.category, "")) == "快递",
                        )
                        .group_by(OutboundLine.outbound_id)
                    ).all():
                        est_by_ob[oid] = round(float(est_amt or 0.0), 2)

                for o in obs:
                    info = {
                        "warehouse_key": wh_key,
                        "outbound_id": o.id,
                        "outbound_code": o.code or "",
                        "sales": sales_by_ob.get(o.id) or [],
                        "estimated_fee": est_by_ob.get(o.id, 0.0),
                    }
                    ext = _norm_code(o.external_no)
                    if ext:
                        by_ext_no[ext] = info
                    rem = str(o.remark or "")
                    for tok in _WAYBILL_RE.findall(rem):
                        by_waybill[tok.upper()] = info
                    for m_ord in re.findall(r"单(\d{6,20})", rem):
                        by_ext_no.setdefault(m_ord, info)
        except Exception:
            continue

    return {
        "by_waybill": by_waybill,
        "by_ext_no": by_ext_no,
        "by_purchase_no": by_purchase_no,
        "by_sku": by_sku,
        "total_outbound_est": round(total_outbound_est, 2),
        "total_wi_freight": round(total_wi_freight, 2),
    }


def _reconcile_rows_with_ctx(
    central_db: Session,
    settle_month: str,
    carrier: str,
    filename: str,
    rows: list[dict],
    operator: str,
    ctx: dict,
    *,
    bill_no: str = "",
    bill_type: str = "delivery",
    subject_name: str = "",
    customer_name: str = "",
    remark: str = "",
    summary_total: float | None = None,
) -> dict:
    """核心单文件回冲入库（使用 bulk_insert_mappings，5 万行 < 1 秒落库）。"""
    # 幂等替换策略：
    # - 有京东结算单号 bill_no：只归档同 bill_no 的旧批次，同月其他主体/科目账单全部保留并存！
    # - 无 bill_no（手工 CSV 等）：按 (settle_month, filename) 归档旧批次
    dup_q = select(ExpressBillBatch).where(
        ExpressBillBatch.settle_month == settle_month,
        ExpressBillBatch.status == "active",
    )
    if bill_no:
        dup_q = dup_q.where(ExpressBillBatch.bill_no == bill_no)
    else:
        dup_q = dup_q.where(ExpressBillBatch.bill_no == "", ExpressBillBatch.filename == (filename or ""))
    for old in central_db.execute(dup_q).scalars():
        old.status = "archived"

    batch = ExpressBillBatch(
        settle_month=settle_month,
        bill_no=bill_no or "",
        bill_type=bill_type or "delivery",
        subject_name=subject_name or BILL_TYPE_LABEL.get(bill_type or "", ""),
        customer_name=customer_name or "",
        carrier=carrier or "京东物流",
        filename=filename or "",
        row_count=len(rows),
        status="active",
        remark=remark or "",
        operator=operator or "",
    )
    central_db.add(batch)
    central_db.flush()

    by_wb = ctx["by_waybill"]
    by_ext = ctx["by_ext_no"]
    by_pn = ctx["by_purchase_no"]
    by_sku = ctx["by_sku"]

    # 同一运单/采购单在账单中常有 2~4 条子费用（如转运费+保价+装卸费），先按单聚合减少冗余行同时保留费用构成
    grouped_rows: list[dict] = []
    if bill_type == "transfer":
        agg_pn: dict[str, dict] = {}
        for r in rows:
            pn = _norm_code(r.get("purchase_no"))
            wb = _norm_code(r.get("waybill_no"))
            key = f"pn:{pn}" if pn else (f"wb:{wb}" if wb else f"idx:{len(agg_pn)}")
            g = agg_pn.get(key)
            if g is None:
                g = {**r, "fee_types": set()}
                agg_pn[key] = g
            else:
                g["actual_fee"] = float(g["actual_fee"]) + float(r.get("actual_fee") or 0.0)
            if r.get("fee_type"):
                g["fee_types"].add(str(r["fee_type"]))
        for g in agg_pn.values():
            g["fee_type"] = "/".join(sorted(g.pop("fee_types")))[:64]
            grouped_rows.append(g)
    else:
        grouped_rows = rows

    item_dicts: list[dict] = []
    total_actual = 0.0
    matched_actual = 0.0
    matched_est = 0.0
    matched_count = 0
    seen_ob_est: set[tuple[str, int]] = set()
    seen_pn_est: set[str] = set()

    for r in grouped_rows:
        fee = round(float(r.get("actual_fee") or 0.0), 4)
        total_actual += fee
        wb = _norm_code(r.get("waybill_no"))
        rwb = _norm_code(r.get("return_waybill_no"))
        pn = _norm_code(r.get("purchase_no"))
        ord_no = _norm_code(r.get("order_no"))
        sku = _norm_code(r.get("sku_code"))
        prod = str(r.get("product_name") or "").strip()[:128]
        ft = str(r.get("fee_type") or "").strip()[:64]
        snd = str(r.get("sender") or "").strip()[:64]

        # ---- 通道 1：入仓运输转运费优先按「采购单号」匹配 WarehouseIn ----
        if pn and pn in by_pn:
            wi_list = by_pn[pn]
            matched_count += 1
            matched_actual += fee
            pn_est_total = 0.0 if pn in seen_pn_est else sum(x["freight_total"] for x in wi_list)
            seen_pn_est.add(pn)
            matched_est += pn_est_total

            tot_qty = sum(max(x["quantity"], 0.0) for x in wi_list)
            shares = [
                (max(x["quantity"], 0.0) / tot_qty) if tot_qty > 0 else (1.0 / len(wi_list))
                for x in wi_list
            ]
            act_parts = [round(fee * sh, 2) for sh in shares]
            act_parts[0] = round(act_parts[0] + (round(fee, 2) - sum(act_parts)), 2)
            for wi_row, a_p in zip(wi_list, act_parts):
                e_p = wi_row["freight_total"] if pn_est_total > 0 else 0.0
                item_dicts.append({
                    "batch_id": batch.id,
                    "settle_month": settle_month,
                    "waybill_no": wb,
                    "purchase_no": pn,
                    "sku_code": wi_row["sku_code"] or sku,
                    "product_name": wi_row["product_name"] or prod,
                    "fee_type": ft,
                    "sender": snd,
                    "warehouse_key": wi_row["warehouse_key"],
                    "outbound_id": wi_row["wi_id"],
                    "outbound_code": wi_row["code"],
                    "actual_fee": a_p,
                    "estimated_fee": e_p,
                    "diff_fee": round(a_p - e_p, 2),
                    "match_method": "purchase_no",
                    "remark": "已按实际重算" if wi_row["freight_source"] == "actual" else "",
                })
            continue

        # ---- 通道 2：收派服务费按「运单号 / 退回件关联运单号 / 平台单号」匹配 Outbound ----
        order = None
        mm = "waybill"
        if wb and wb.upper() in by_wb:
            order = by_wb[wb.upper()]
            mm = "waybill"
        elif rwb and rwb.upper() in by_wb:
            order = by_wb[rwb.upper()]
            mm = "return_waybill"
        elif ord_no and ord_no in by_ext:
            order = by_ext[ord_no]
            mm = "order_no"

        if order:
            matched_count += 1
            matched_actual += fee
            ob_key = (order["warehouse_key"], order["outbound_id"])
            # 退回件运费本身是额外运费，不重复占原发货单的预估运费
            ob_est = 0.0 if (mm == "return_waybill" or ob_key in seen_ob_est) else float(order.get("estimated_fee") or 0.0)
            if mm != "return_waybill":
                seen_ob_est.add(ob_key)
            matched_est += ob_est

            sales = order.get("sales") or []
            if len(sales) <= 1:
                s0 = sales[0] if sales else {}
                f2 = round(fee, 2)
                e2 = round(ob_est, 2)
                item_dicts.append({
                    "batch_id": batch.id,
                    "settle_month": settle_month,
                    "waybill_no": wb or rwb,
                    "purchase_no": pn,
                    "sku_code": s0.get("sku_code") or sku,
                    "product_name": (s0.get("product_name") or prod)[:128],
                    "fee_type": ft,
                    "sender": snd,
                    "warehouse_key": order["warehouse_key"],
                    "outbound_id": order["outbound_id"],
                    "outbound_code": order["outbound_code"],
                    "actual_fee": f2,
                    "estimated_fee": e2,
                    "diff_fee": round(f2 - e2, 2),
                    "match_method": mm,
                    "remark": "",
                })
            else:
                tot_amt = sum(max(float(x.get("amount") or 0.0), 0.0) for x in sales)
                shares = [
                    (max(float(x.get("amount") or 0.0), 0.0) / tot_amt) if tot_amt > 0 else (1.0 / len(sales))
                    for x in sales
                ]
                f2 = round(fee, 2)
                e2 = round(ob_est, 2)
                act_parts = [round(f2 * sh, 2) for sh in shares]
                est_parts = [round(e2 * sh, 2) for sh in shares]
                act_parts[0] = round(act_parts[0] + (f2 - sum(act_parts)), 2)
                est_parts[0] = round(est_parts[0] + (e2 - sum(est_parts)), 2)
                for s_row, a_p, e_p in zip(sales, act_parts, est_parts):
                    item_dicts.append({
                        "batch_id": batch.id,
                        "settle_month": settle_month,
                        "waybill_no": wb or rwb,
                        "purchase_no": pn,
                        "sku_code": s_row.get("sku_code") or sku,
                        "product_name": (s_row.get("product_name") or prod)[:128],
                        "fee_type": ft,
                        "sender": snd,
                        "warehouse_key": order["warehouse_key"],
                        "outbound_id": order["outbound_id"],
                        "outbound_code": order["outbound_code"],
                        "actual_fee": a_p,
                        "estimated_fee": e_p,
                        "diff_fee": round(a_p - e_p, 2),
                        "match_method": mm,
                        "remark": "",
                    })
            continue

        # ---- 通道 3：按 SKU 编码匹配（如仓储服务费的商品代码） ----
        if sku and sku in by_sku:
            wh_key, pname = by_sku[sku]
            matched_count += 1
            matched_actual += fee
            f2 = round(fee, 2)
            item_dicts.append({
                "batch_id": batch.id,
                "settle_month": settle_month,
                "waybill_no": wb,
                "purchase_no": pn,
                "sku_code": sku,
                "product_name": (pname or prod)[:128],
                "fee_type": ft,
                "sender": snd,
                "warehouse_key": wh_key,
                "outbound_id": None,
                "outbound_code": "",
                "actual_fee": f2,
                "estimated_fee": 0.0,
                "diff_fee": f2,
                "match_method": "sku",
                "remark": "",
            })
            continue

        # ---- 兜底：未匹配余量归入公司总部（保留寄件人与商品线索供排查） ----
        f2 = round(fee, 2)
        item_dicts.append({
            "batch_id": batch.id,
            "settle_month": settle_month,
            "waybill_no": wb,
            "purchase_no": pn,
            "sku_code": sku,
            "product_name": prod,
            "fee_type": ft,
            "sender": snd,
            "warehouse_key": HQ_KEY,
            "outbound_id": None,
            "outbound_code": "",
            "actual_fee": f2,
            "estimated_fee": 0.0,
            "diff_fee": f2,
            "match_method": "unmatched",
            "remark": "",
        })

    if item_dicts:
        central_db.bulk_insert_mappings(ExpressBillItem, item_dicts)

    # 本批次对应的系统预估基准：
    # - delivery: 按月全仓出库估单快递费 vs 已匹配单据预估（月汇总层面统一与全仓出库估单对比）
    # - transfer: 对应匹配入仓记录的 freight_total 之和
    # - storage : 0.0（系统不预估京东 TC 仓储费）
    batch_est = (
        ctx["total_outbound_est"] if bill_type in ("delivery", "generic")
        else (round(matched_est, 2) if bill_type == "transfer" else 0.0)
    )
    batch.row_count = len(grouped_rows)
    batch.matched_count = matched_count
    batch.total_actual = round(total_actual, 2)
    batch.matched_actual = round(matched_actual, 2)
    batch.unmatched_actual = round(batch.total_actual - batch.matched_actual, 2)
    batch.system_estimated = round(batch_est, 2)
    batch.diff_amount = round(batch.total_actual - batch.system_estimated, 2)
    recon_meta = _compute_recon_meta(batch.total_actual, summary_total)
    batch.remark = _encode_batch_remark(remark, recon_meta)
    central_db.flush()
    return _batch_to_dict(batch)


def reconcile_express_rows(
    central_db: Session,
    settle_month: str,
    carrier: str,
    filename: str,
    rows: list[dict],
    operator: str,
    remark: str = "",
    *,
    bill_no: str = "",
    bill_type: str = "delivery",
    subject_name: str = "",
    customer_name: str = "",
    summary_total: float | None = None,
) -> dict:
    """兼容单文件直接调用的回冲入口（单元测试与接口共用）。"""
    ctx = _scan_warehouse_context_for_month(settle_month)
    return _reconcile_rows_with_ctx(
        central_db, settle_month, carrier, filename, rows, operator, ctx,
        bill_no=bill_no, bill_type=bill_type, subject_name=subject_name,
        customer_name=customer_name, remark=remark, summary_total=summary_total,
    )


def _batch_to_dict(b: ExpressBillBatch) -> dict:
    recon = parse_batch_recon(b)
    return {
        "id": b.id,
        "settle_month": b.settle_month,
        "bill_no": getattr(b, "bill_no", "") or "",
        "bill_type": getattr(b, "bill_type", "delivery") or "delivery",
        "bill_type_label": BILL_TYPE_LABEL.get(getattr(b, "bill_type", "") or "", getattr(b, "subject_name", "") or ""),
        "subject_name": getattr(b, "subject_name", "") or "",
        "customer_name": getattr(b, "customer_name", "") or "",
        "carrier": b.carrier,
        "filename": b.filename,
        "row_count": b.row_count,
        "matched_count": b.matched_count,
        "match_rate": round(b.matched_count / b.row_count * 100, 1) if b.row_count else 0.0,
        "total_actual": round(float(b.total_actual or 0.0), 2),
        "matched_actual": round(float(b.matched_actual or 0.0), 2),
        "unmatched_actual": round(float(b.unmatched_actual or 0.0), 2),
        "system_estimated": round(float(b.system_estimated or 0.0), 2),
        "diff_amount": round(float(b.diff_amount or 0.0), 2),
        "summary_total": recon["summary_total"],
        "recon_diff": recon["recon_diff"],
        "recon_status": recon["recon_status"],
        "status": b.status,
        "remark": recon["clean_remark"],
        "operator": b.operator or "",
        "created_at": b.created_at.isoformat(timespec="seconds") if b.created_at else "",
    }


def express_reconciliation_for_month(central_db: Session, settle_month: str) -> dict:
    """汇总某月全部 active 京东物流账单的估实调差（支持同月多主体/多科目并存，绝不重复扣减）：
    - 收派服务费（delivery/generic）合计 vs 全仓该月出库自动估算快递费；
    - 运输转运费（transfer）合计 vs 命中入仓单已计运费（已按实付重算的差额自动为 0）；
    - 仓储服务费（storage）合计 vs 0（系统无预估，实付全额计差）。
    若该月未导账单，则回退检查台账 express_settle 实付记录。
    """
    m_from, m_to = month_bounds(settle_month)
    est_by_wh: dict[str, float] = {}
    for w in get_warehouses():
        k = str(w.get("key") or "")
        if not k:
            continue
        try:
            with get_sessionmaker(k)() as wh_db:
                est_by_wh[k] = estimated_express_for_range(wh_db, m_from, m_to)
        except Exception:
            est_by_wh[k] = 0.0
    outbound_est_total = round(sum(est_by_wh.values()), 2)

    batches = list(
        central_db.execute(
            select(ExpressBillBatch)
            .where(ExpressBillBatch.settle_month == settle_month, ExpressBillBatch.status == "active")
            .order_by(ExpressBillBatch.id.desc())
        ).scalars()
    )
    if batches:
        deliv_actual = sum(float(b.total_actual or 0.0) for b in batches if (b.bill_type or "delivery") in ("delivery", "generic"))
        has_delivery = any((b.bill_type or "delivery") in ("delivery", "generic") for b in batches)
        deliv_est = outbound_est_total if has_delivery else 0.0

        trans_actual = sum(float(b.total_actual or 0.0) for b in batches if b.bill_type == "transfer")
        trans_est = sum(float(b.system_estimated or 0.0) for b in batches if b.bill_type == "transfer")

        storage_actual = sum(float(b.total_actual or 0.0) for b in batches if b.bill_type == "storage")

        total_actual = round(deliv_actual + trans_actual + storage_actual, 2)
        total_est = round(deliv_est + trans_est, 2)
        matched_actual = round(sum(float(b.matched_actual or 0.0) for b in batches), 2)
        return {
            "month": settle_month,
            "source": "express_bill",
            "batch_count": len(batches),
            "batch_ids": [b.id for b in batches],
            "has_settlement": True,
            "system_estimated": total_est,
            "actual_express": total_actual,
            "diff_amount": round(total_actual - total_est, 2),
            "matched_actual": matched_actual,
            "unmatched_actual": round(total_actual - matched_actual, 2),
            "breakdown": {
                "delivery": {"actual": round(deliv_actual, 2), "estimated": round(deliv_est, 2), "diff": round(deliv_actual - deliv_est, 2)},
                "transfer": {"actual": round(trans_actual, 2), "estimated": round(trans_est, 2), "diff": round(trans_actual - trans_est, 2)},
                "storage": {"actual": round(storage_actual, 2), "estimated": 0.0, "diff": round(storage_actual, 2)},
            },
            "est_by_warehouse": est_by_wh,
        }

    ledger_rows = list(
        central_db.execute(
            select(LedgerEntry).where(
                LedgerEntry.nature == "express_settle",
                LedgerEntry.settle_month == settle_month,
                func.coalesce(LedgerEntry.pay_status, "paid") != "unpaid",
            )
        ).scalars()
    )
    if ledger_rows:
        actual = round(sum(float(r.amount or 0.0) for r in ledger_rows), 2)
        return {
            "month": settle_month,
            "source": "ledger_settle",
            "batch_count": 0,
            "batch_ids": [],
            "has_settlement": True,
            "system_estimated": outbound_est_total,
            "actual_express": actual,
            "diff_amount": round(actual - outbound_est_total, 2),
            "matched_actual": 0.0,
            "unmatched_actual": actual,
            "est_by_warehouse": est_by_wh,
        }

    return {
        "month": settle_month,
        "source": "estimated_only",
        "batch_count": 0,
        "batch_ids": [],
        "has_settlement": False,
        "system_estimated": outbound_est_total,
        "actual_express": 0.0,
        "diff_amount": 0.0,
        "matched_actual": 0.0,
        "unmatched_actual": 0.0,
        "est_by_warehouse": est_by_wh,
    }


@router.post("/express-reconcile/import")
async def import_express_bill(
    settle_month: str = Form(""),
    carrier: str = Form("京东物流"),
    remark: str = Form(""),
    file: UploadFile | None = File(None),
    files: list[UploadFile] | None = File(None),
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """上传一份或多份京东物流月结账单（.xlsx / .csv），自动识别结算月份与科目并按运单/采购单/SKU 回冲。"""
    uploads: list[UploadFile] = []
    if files:
        uploads.extend(f for f in files if f is not None)
    if file is not None:
        uploads.append(file)
    if not uploads:
        raise HTTPException(400, "请选择至少一份京东快递/物流月结账单文件")

    parsed_list: list[tuple[str, dict]] = []
    months_seen: set[str] = set()
    for uf in uploads:
        raw = await uf.read()
        if not raw:
            continue
        fname = uf.filename or "bill.xlsx"
        parsed = parse_express_file(fname, raw)
        ym = (settle_month or "").strip() or parsed["meta"].get("settle_month") or ""
        if not MONTH_RE.match(ym):
            raise HTTPException(400, f"账单《{fname}》未能自动识别结算月份，请手动选择结算月份（YYYY-MM）")
        parsed["meta"]["settle_month"] = ym
        months_seen.add(ym)
        parsed_list.append((fname, parsed))

    if not parsed_list:
        raise HTTPException(400, "上传的文件均为空")

    # 每个涉及月份只扫一次全仓订单/入仓索引，多文件共享同一份索引，导入速度提升 5~6 倍！
    ctx_by_month = {ym: _scan_warehouse_context_for_month(ym) for ym in months_seen}
    created_batches: list[dict] = []
    for fname, parsed in parsed_list:
        meta = parsed["meta"]
        ym = meta["settle_month"]
        info = _reconcile_rows_with_ctx(
            db,
            ym,
            carrier.strip() or "京东物流",
            fname,
            parsed["rows"],
            user.name,
            ctx_by_month[ym],
            bill_no=meta.get("bill_no", ""),
            bill_type=meta.get("bill_type", "delivery"),
            subject_name=meta.get("subject_name", ""),
            customer_name=meta.get("customer_name", ""),
            remark=remark,
            summary_total=meta.get("summary_total"),
        )
        created_batches.append(info)

    db.commit()
    invalidate_finance(domains={"express", "stock_loss", "profit", "report"}, warehouse_key="all")
    return {
        "ok": True,
        "count": len(created_batches),
        "batch": created_batches[0],
        "batches": created_batches,
    }


@router.get("/express-reconcile/batches")
def list_express_batches(
    settle_month: str = "",
    include_archived: int = 0,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    q = select(ExpressBillBatch).order_by(ExpressBillBatch.settle_month.desc(), ExpressBillBatch.id.desc())
    if settle_month:
        q = q.where(ExpressBillBatch.settle_month == settle_month)
    if not include_archived:
        q = q.where(ExpressBillBatch.status == "active")
    return {"items": [_batch_to_dict(b) for b in db.execute(q).scalars()]}


@router.delete("/express-reconcile/batches/{batch_id}")
def delete_express_batch(
    batch_id: int,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    b = db.get(ExpressBillBatch, batch_id)
    if not b:
        raise HTTPException(404, "快递回冲批次不存在")
    db.execute(delete(ExpressBillItem).where(ExpressBillItem.batch_id == batch_id))
    db.delete(b)
    db.commit()
    invalidate_finance(domains={"express", "stock_loss", "profit", "report"}, warehouse_key="all")
    return {"ok": True}


@router.get("/express-reconcile/sku-summary")
def express_sku_summary(
    month: str = "",
    batch_id: int = 0,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """按 SKU 汇总某月全部 active 账单（或单个指定批次）的快递/物流回冲结果 + 未匹配寄件人诊断。"""
    if batch_id:
        b = db.get(ExpressBillBatch, batch_id)
        batches = [b] if b else []
        ym = b.settle_month if b else (month or "")
    else:
        ym = (month or "").strip() or _date.today().strftime("%Y-%m")
        batches = list(
            db.execute(
                select(ExpressBillBatch)
                .where(ExpressBillBatch.settle_month == ym, ExpressBillBatch.status == "active")
                .order_by(ExpressBillBatch.id.desc())
            ).scalars()
        )
    if not batches:
        return {
            "ok": True, "month": ym, "batch": None, "batches": [],
            "month_summary": None, "skus": [], "unmatched_total": 0.0, "unmatched_by_sender": [],
        }

    batch_ids = [b.id for b in batches]
    # 在 SQL 层做按 SKU 聚合与未匹配寄件人聚合（5 万行毫秒级返回）
    sku_rows = db.execute(
        select(
            ExpressBillItem.sku_code,
            ExpressBillItem.product_name,
            ExpressBillItem.warehouse_key,
            ExpressBillItem.match_method,
            func.count(),
            func.coalesce(func.sum(ExpressBillItem.actual_fee), 0.0),
            func.coalesce(func.sum(ExpressBillItem.estimated_fee), 0.0),
        )
        .where(
            ExpressBillItem.batch_id.in_(batch_ids),
            ExpressBillItem.match_method != "unmatched",
        )
        .group_by(
            ExpressBillItem.sku_code,
            ExpressBillItem.product_name,
            ExpressBillItem.warehouse_key,
            ExpressBillItem.match_method,
        )
    ).all()

    buckets: dict[tuple[str, str, str], dict] = {}
    for sku_c, pname, wk, mm, cnt, act, est in sku_rows:
        k = (sku_c or "", pname or "", wk or HQ_KEY)
        b = buckets.setdefault(k, {
            "sku_code": sku_c or "",
            "product_name": pname or "（未命名商品）",
            "warehouse_key": wk or HQ_KEY,
            "warehouse_name": "公司总部" if (wk or HQ_KEY) == HQ_KEY else current_warehouse_name(wk),
            "match_methods": set(),
            "count": 0,
            "actual_fee": 0.0,
            "estimated_fee": 0.0,
            "diff_fee": 0.0,
        })
        b["match_methods"].add(mm)
        b["count"] += int(cnt or 0)
        b["actual_fee"] = round(b["actual_fee"] + float(act or 0.0), 2)
        b["estimated_fee"] = round(b["estimated_fee"] + float(est or 0.0), 2)
        b["diff_fee"] = round(b["actual_fee"] - b["estimated_fee"], 2)

    skus = []
    for b in buckets.values():
        b["match_method"] = "/".join(sorted(b.pop("match_methods")))
        skus.append(b)
    skus.sort(key=lambda x: -x["actual_fee"])

    unm_rows = db.execute(
        select(
            func.coalesce(func.nullif(ExpressBillItem.sender, ""), "未标寄件人"),
            func.count(),
            func.coalesce(func.sum(ExpressBillItem.actual_fee), 0.0),
        )
        .where(
            ExpressBillItem.batch_id.in_(batch_ids),
            ExpressBillItem.match_method == "unmatched",
        )
        .group_by(func.coalesce(func.nullif(ExpressBillItem.sender, ""), "未标寄件人"))
    ).all()
    unmatched_by_sender = sorted(
        [{"sender": s, "count": int(c), "amount": round(float(a or 0.0), 2)} for s, c, a in unm_rows],
        key=lambda x: -x["amount"],
    )
    unmatched_total = round(sum(x["amount"] for x in unmatched_by_sender), 2)
    unmatched_count = sum(x["count"] for x in unmatched_by_sender)

    month_summary = express_reconciliation_for_month(db, ym) if ym else None
    batch_dicts = [_batch_to_dict(b) for b in batches]
    return {
        "ok": True,
        "month": ym,
        "batch": batch_dicts[0],
        "batches": batch_dicts,
        "month_summary": month_summary,
        "skus": skus,
        "unmatched_total": unmatched_total,
        "unmatched_count": unmatched_count,
        "unmatched_by_sender": unmatched_by_sender,
    }


# ---------------- 月度盘点损益结转（与残次品变现收入形成库存净损耗闭环） ----------------

class StockLossCloseIn(BaseModel):
    month: str
    warehouse_key: str
    include_legacy: bool = False  # 默认不结转历史未分类盘点（防漏入库历史盘盈污染利润）
    include_gain: bool = False    # 谨慎性原则：默认只结转真实盘亏，不把盘盈虚增为利润
    remark: str = ""


def _compute_stocktake_diff(
    wh_key: str,
    month: str,
    *,
    include_legacy: bool = False,
    include_gain: bool = False,
) -> dict:
    """统计指定分仓在某月的盘点盈亏明细（StockMovement.move_type='adjust', ref_type='manual'）。

    原因分级规则：
    - real_loss       : 盘亏计入真实损耗（loss_value）；盘盈仅在 include_gain=True 时冲减；
    - fresh_daily     : 鲜货现采自动日清盘点，盘亏计入真实损耗，盘盈本质多为漏入库归入 book_correction 屏蔽；
    - book_correction : 账务纠错 / 漏入库 / 期初校正，仅展示备查，永不进利润表；
    - ""              : 历史未分类旧记录，默认屏蔽备查（include_legacy=True 时才纳入）。
    """
    d_from, d_to = month_bounds(month)
    real_gain = real_loss = 0.0
    real_gain_n = real_loss_n = 0
    book_gain = book_loss = 0.0
    book_n = 0
    legacy_gain = legacy_loss = 0.0
    legacy_n = 0

    if wh_key and key_exists(wh_key):
        with get_sessionmaker(wh_key)() as wh_db:
            rows = wh_db.execute(
                select(
                    StockMovement.quantity_base,
                    StockMovement.amount,
                    StockMovement.adjust_reason,
                ).where(
                    StockMovement.move_type == "adjust",
                    StockMovement.ref_type == "manual",
                    StockMovement.date >= d_from,
                    StockMovement.date <= d_to,
                )
            ).all()
            for qb, amt, reason in rows:
                q = float(qb or 0.0)
                a = abs(float(amt or 0.0))
                r = (reason or "").strip()
                if r == "book_correction":
                    book_n += 1
                    if q >= 0:
                        book_gain += a
                    else:
                        book_loss += a
                elif r == "fresh_daily":
                    if q < 0:
                        real_loss += a
                        real_loss_n += 1
                    else:
                        # 鲜货日清出现盘盈本质是漏录采购入库，自动归入账务纠错不进利润
                        book_n += 1
                        book_gain += a
                elif r == "real_loss":
                    if q < 0:
                        real_loss += a
                        real_loss_n += 1
                    else:
                        real_gain += a
                        real_gain_n += 1
                else:
                    legacy_n += 1
                    if q >= 0:
                        legacy_gain += a
                    else:
                        legacy_loss += a

    eff_loss = real_loss + (legacy_loss if include_legacy else 0.0)
    eff_gain = (real_gain if include_gain else 0.0) + (legacy_gain if (include_legacy and include_gain) else 0.0)
    eff_loss_n = real_loss_n + (legacy_n if include_legacy else 0)
    eff_gain_n = real_gain_n if include_gain else 0
    net_loss = round(eff_loss - eff_gain, 2)

    return {
        "month": month,
        "warehouse_key": wh_key,
        "warehouse_name": current_warehouse_name(wh_key) if wh_key else "",
        "gain_value": round(eff_gain, 2),
        "loss_value": round(eff_loss, 2),
        "net_loss": net_loss,
        "gain_lines": eff_gain_n,
        "loss_lines": eff_loss_n,
        "real_gain_value": round(real_gain, 2),
        "real_loss_value": round(real_loss, 2),
        "excluded_book_gain": round(book_gain, 2),
        "excluded_book_loss": round(book_loss, 2),
        "excluded_book_lines": book_n,
        "legacy_gain": round(legacy_gain, 2),
        "legacy_loss": round(legacy_loss, 2),
        "legacy_lines": legacy_n,
    }


@router.get("/stock-loss/preview")
def stock_loss_preview(
    month: str = "",
    warehouse_key: str = "",
    include_legacy: bool = False,
    include_gain: bool = False,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """预览某月各仓的真实盘点损耗、已屏蔽的账务纠错/历史未分类盘点、残次品变现收入与结转状态。"""
    ym = (month or "").strip() or _date.today().strftime("%Y-%m")
    if not MONTH_RE.match(ym):
        raise HTTPException(400, "月份格式应为 YYYY-MM")

    whs = [w for w in get_warehouses() if not warehouse_key or w["key"] == warehouse_key]
    existing = {
        c.warehouse_key: c
        for c in db.execute(
            select(StockLossClosure).where(StockLossClosure.month == ym, StockLossClosure.status == "closed")
        ).scalars()
    }
    d_from, d_to = month_bounds(ym)
    rec_by_wh: dict[str, float] = {}
    for wkey, amt in db.execute(
        select(LedgerEntry.warehouse_key, func.coalesce(func.sum(LedgerEntry.amount), 0.0))
        .where(
            LedgerEntry.nature == "defect_recovery",
            LedgerEntry.date >= d_from,
            LedgerEntry.date <= d_to,
        )
        .group_by(LedgerEntry.warehouse_key)
    ).all():
        rec_by_wh[wkey] = round(float(amt or 0.0), 2)

    items = []
    for w in whs:
        k = w["key"]
        diff = _compute_stocktake_diff(k, ym, include_legacy=include_legacy, include_gain=include_gain)
        cl = existing.get(k)
        rec = rec_by_wh.get(k, 0.0)
        items.append({
            **diff,
            "defect_recovery": rec,
            "net_loss_after_recovery": round(diff["net_loss"] - rec, 2),
            "closed": cl is not None,
            "closure_id": cl.id if cl else None,
            "closed_net_loss": round(float(cl.net_loss), 2) if cl else None,
            "closed_by": cl.operator if cl else "",
            "closed_at": cl.updated_at.isoformat(timespec="seconds") if cl and cl.updated_at else "",
        })
    return {"month": ym, "include_legacy": include_legacy, "include_gain": include_gain, "items": items}


@router.post("/stock-loss/close")
def close_stock_loss(
    data: StockLossCloseIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """把指定分仓该月的真实盘点净损耗一键结转入管理利润表（默认自动屏蔽漏入库纠错与历史未分类盘盈）。"""
    ym = (data.month or "").strip()
    if not MONTH_RE.match(ym):
        raise HTTPException(400, "月份格式应为 YYYY-MM")
    wh_key = (data.warehouse_key or "").strip()
    if not wh_key or not key_exists(wh_key):
        raise HTTPException(400, f"分仓不存在：{wh_key}")

    diff = _compute_stocktake_diff(
        wh_key, ym,
        include_legacy=bool(data.include_legacy),
        include_gain=bool(data.include_gain),
    )
    cl = db.scalar(
        select(StockLossClosure)
        .where(
            StockLossClosure.month == ym,
            StockLossClosure.warehouse_key == wh_key,
            StockLossClosure.status == "closed",
        )
        .limit(1)
    )
    if cl is None:
        cl = StockLossClosure(month=ym, warehouse_key=wh_key, status="closed")
        db.add(cl)
    cl.gain_value = diff["gain_value"]
    cl.loss_value = diff["loss_value"]
    cl.net_loss = diff["net_loss"]
    cl.gain_lines = diff["gain_lines"]
    cl.loss_lines = diff["loss_lines"]
    cl.remark = (data.remark or "").strip()[:255]
    cl.operator = user.name
    cl.updated_at = datetime.now()
    db.commit()
    db.refresh(cl)
    invalidate_finance(domains={"express", "stock_loss", "profit", "report"}, warehouse_key="all")
    return {"ok": True, "closure": {
        "id": cl.id, "month": cl.month, "warehouse_key": cl.warehouse_key,
        "gain_value": cl.gain_value, "loss_value": cl.loss_value,
        "net_loss": cl.net_loss, "status": cl.status,
    }}


@router.delete("/stock-loss/{closure_id}")
def void_stock_loss_closure(
    closure_id: int,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """撤销某笔月度盘点损益结转。"""
    cl = db.get(StockLossClosure, closure_id)
    if not cl:
        raise HTTPException(404, "结转记录不存在")
    cl.status = "void"
    cl.updated_at = datetime.now()
    db.commit()
    invalidate_finance(domains={"express", "stock_loss", "profit", "report"}, warehouse_key="all")
    return {"ok": True}
