"""Phase 2：京东快递月结账单按 SKU 回冲调差 + 月度盘点损益一键结转。

业务口径（已确认）：
1. 快递费平时按单自动估算进单品毛利；月底导入京东快递月结账单（Excel/CSV），
   优先按运单号反查出库单定位到 SKU 与分仓，其次按 SKU 编码匹配，
   无法匹配到具体 SKU/单据的余量（保价/拦截/补重/散件）自动落入公司总部未归属快递调差。
   利润表按「系统预估 + (实付 − 预估)」核算，确保总快递费 = 实付，绝不重复扣减。
2. 月底盘点后可一键将当月盘盈/盘亏净额结转入管理利润表，与残次品变现收入形成「库存净损耗」闭环。
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date as _date
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import (
    current_warehouse_name,
    get_db_central,
    get_sessionmaker,
    get_warehouses,
    key_exists,
)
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
)
from .ledger import HQ_KEY, MONTH_RE, estimated_express_for_range, month_bounds

router = APIRouter(prefix="/api", tags=["express-reconcile"])

# 运单号正则：覆盖京东快递（JDVA/JDV/JD00...）、顺丰、圆通、中通、韵达等常见单号
_WAYBILL_RE = re.compile(r"(?:JD[A-Z0-9]{8,24}|SF\d{10,15}|YT\d{10,15}|ZT\d{10,15}|7\d{12,14}|4\d{12,14})", re.I)

# 表头模糊匹配词典（按优先级排序）
_COL_WAYBILL = ("运单号", "快递单号", "物流单号", "快递单", "运单编号", "waybill", "tracking")
_COL_ORDER = ("商家订单号", "平台订单号", "订单号", "外部单号", "order_no", "orderid")
_COL_SKU = ("sku", "skuid", "商品编码", "商家编码", "货品编码", "sku编码")
_COL_PRODUCT = ("商品名称", "品名", "货品名称", "托寄物", "商品")
_COL_TOTAL_FEE = ("实付运费", "费用合计", "结算金额", "应付金额", "折后运费", "折后金额", "总费用", "费用总计", "应收金额", "合计金额")
_COL_BASE_FEE = ("运费", "基础运费", "标准运费", "快递费", "金额")
_COL_EXTRA_FEES = ("保价费", "包装费", "增值服务费", "附加费", "超长超重费", "转寄费", "拦截费", "其他费用", "冷链费")


def _norm_col(s: str) -> str:
    return re.sub(r"[\s()（）【】\[\]元¥￥:：_\-]+", "", str(s or "").strip().lower())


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


def _parse_express_table(filename: str, raw: bytes) -> list[dict]:
    """解析上传的京东快递月结账单（支持 .xlsx / .csv），返回标准化行列表。"""
    fn = (filename or "").lower()
    table_rows: list[list] = []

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
    else:
        from openpyxl import load_workbook

        try:
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        except Exception as exc:
            raise HTTPException(400, f"Excel 解析失败：{exc}")
        try:
            ws = wb.worksheets[0]
            for r in ws.iter_rows(values_only=True):
                if r and any(c is not None and str(c).strip() != "" for c in r):
                    table_rows.append(list(r))
        finally:
            wb.close()

    if len(table_rows) < 2:
        raise HTTPException(400, "账单文件内容为空或少于 2 行")

    # 自动定位表头行（前 10 行里找包含运单号/SKU/运费关键词最多的那一行）
    header_idx = 0
    best_score = -1
    key_words = _COL_WAYBILL + _COL_SKU + _COL_TOTAL_FEE + _COL_BASE_FEE
    for i, r in enumerate(table_rows[:10]):
        joined = " ".join(_norm_col(c) for c in r)
        score = sum(1 for kw in key_words if _norm_col(kw) in joined)
        if score > best_score:
            best_score = score
            header_idx = i

    headers = [str(c or "").strip() for c in table_rows[header_idx]]
    i_wb = _find_col(headers, _COL_WAYBILL)
    i_ord = _find_col(headers, _COL_ORDER)
    i_sku = _find_col(headers, _COL_SKU)
    i_prod = _find_col(headers, _COL_PRODUCT)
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
        raise HTTPException(400, f"未能识别运费金额列，当前表头：{', '.join(headers[:12])}")
    if i_wb is None and i_sku is None and i_ord is None:
        raise HTTPException(400, f"未能识别运单号/订单号/SKU列，当前表头：{', '.join(headers[:12])}")

    out: list[dict] = []
    for r in table_rows[header_idx + 1:]:
        def _cell(idx):
            return str(r[idx] if idx is not None and idx < len(r) and r[idx] is not None else "").strip()

        first_text = _cell(0)
        if first_text in ("合计", "总计", "小计", "汇总"):
            continue
        wb_no = _cell(i_wb)
        ord_no = _cell(i_ord)
        sku = _cell(i_sku)
        prod = _cell(i_prod)
        if wb_no in ("合计", "总计") or sku in ("合计", "总计"):
            continue

        if i_tot is not None and i_tot < len(r):
            fee = round(_to_float(r[i_tot]), 2)
        else:
            fee = round(_to_float(r[i_base]) if i_base is not None and i_base < len(r) else 0.0, 2)
            for ec in extra_cols:
                if ec < len(r):
                    fee = round(fee + _to_float(r[ec]), 2)

        if abs(fee) < 1e-6:
            continue
        out.append({
            "waybill_no": wb_no,
            "order_no": ord_no,
            "sku_code": sku,
            "product_name": prod,
            "actual_fee": fee,
        })

    if not out:
        raise HTTPException(400, "账单中没有解析到有效的运费明细行")
    return out


def _scan_warehouse_orders_for_month(settle_month: str) -> tuple[dict, dict, dict, float]:
    """扫描全部分仓在 settle_month（前后宽限 5 天）的出库单、运单号、SKU 映射与系统估单快递总额。

    返回：
      - by_waybill: {upper_waybill: order_info}
      - by_ext_no : {external_no: order_info}
      - by_sku    : {sku_code: (wh_key, product_name)}
      - total_est : 该月全仓系统自动估算快递费合计（严格落在 settle_month 内）
    """
    y, m = int(settle_month[:4]), int(settle_month[5:7])
    first_day = _date(y, m, 1)
    next_month = _date(y + 1, 1, 1) if m == 12 else _date(y, m + 1, 1)
    last_day = next_month - timedelta(days=1)
    buf_from = (first_day - timedelta(days=5)).isoformat()
    buf_to = (last_day + timedelta(days=5)).isoformat()
    m_from, m_to = month_bounds(settle_month)

    by_waybill: dict[str, dict] = {}
    by_ext_no: dict[str, dict] = {}
    by_sku: dict[str, tuple[str, str]] = {}
    total_est = 0.0

    for w in get_warehouses():
        wh_key = str(w.get("key") or "")
        if not wh_key:
            continue
        try:
            with get_sessionmaker(wh_key)() as wh_db:
                total_est += estimated_express_for_range(wh_db, m_from, m_to)

                # SKU 映射（主编码 + 多端编码）
                for p in wh_db.execute(select(Product)).scalars():
                    main = str(p.code or "").strip()
                    if main:
                        by_sku.setdefault(main, (wh_key, p.name or ""))
                    if getattr(p, "multi_code", False):
                        for it in (getattr(p, "codes", None) or []):
                            c = str((it or {}).get("code") or "").strip() if isinstance(it, dict) else ""
                            if c:
                                by_sku.setdefault(c, (wh_key, p.name or ""))

                # 出库单（含宽限窗口）
                obs = wh_db.execute(
                    select(Outbound.id, Outbound.code, Outbound.external_no, Outbound.remark)
                    .where(Outbound.date >= buf_from, Outbound.date <= buf_to)
                ).all()
                if not obs:
                    continue

                ob_ids = [o.id for o in obs]
                # 查每单的销售行 & 自动快递费（分批防 SQLite 参数上限）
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
                            "sku_code": str(pcode or "").strip(),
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
                    ext = str(o.external_no or "").strip()
                    if ext:
                        by_ext_no[ext] = info
                    rem = str(o.remark or "")
                    for tok in _WAYBILL_RE.findall(rem):
                        by_waybill[tok.upper()] = info
                    # 备注里常见的「单1524392」平台单号也建索引
                    for m_ord in re.findall(r"单(\d{6,20})", rem):
                        by_ext_no.setdefault(m_ord, info)
        except Exception:
            continue

    return by_waybill, by_ext_no, by_sku, round(total_est, 2)


def reconcile_express_rows(
    central_db: Session,
    settle_month: str,
    carrier: str,
    filename: str,
    rows: list[dict],
    operator: str,
    remark: str = "",
) -> dict:
    """核心回冲引擎（独立函数，便于 HTTP 接口与单元测试共同调用）。"""
    by_wb, by_ext, by_sku, system_est = _scan_warehouse_orders_for_month(settle_month)

    # 同一月份新导入默认归档旧的 active 批次（防重复统计）
    for old in central_db.execute(
        select(ExpressBillBatch).where(
            ExpressBillBatch.settle_month == settle_month,
            ExpressBillBatch.status == "active",
        )
    ).scalars():
        old.status = "archived"

    batch = ExpressBillBatch(
        settle_month=settle_month,
        carrier=carrier or "京东快递",
        filename=filename or "",
        row_count=len(rows),
        system_estimated=system_est,
        status="active",
        remark=remark or "",
        operator=operator or "",
    )
    central_db.add(batch)
    central_db.flush()

    total_actual = 0.0
    matched_actual = 0.0
    matched_count = 0
    seen_ob_est: set[tuple[str, int]] = set()  # 同一张出库单若在账单里有多行（如运费+补重），预估运费只算一次

    for r in rows:
        fee = round(float(r.get("actual_fee") or 0.0), 2)
        total_actual = round(total_actual + fee, 2)
        wb = str(r.get("waybill_no") or "").strip()
        ord_no = str(r.get("order_no") or "").strip()
        sku = str(r.get("sku_code") or "").strip()
        prod = str(r.get("product_name") or "").strip()

        order = (by_wb.get(wb.upper()) if wb else None) or (by_ext.get(ord_no) if ord_no else None)
        if order:
            matched_count += 1
            matched_actual = round(matched_actual + fee, 2)
            ob_key = (order["warehouse_key"], order["outbound_id"])
            ob_est = 0.0 if ob_key in seen_ob_est else float(order.get("estimated_fee") or 0.0)
            seen_ob_est.add(ob_key)

            sales = order.get("sales") or []
            if len(sales) <= 1:
                s0 = sales[0] if sales else {}
                central_db.add(ExpressBillItem(
                    batch_id=batch.id,
                    settle_month=settle_month,
                    waybill_no=wb,
                    sku_code=s0.get("sku_code") or sku,
                    product_name=s0.get("product_name") or prod,
                    warehouse_key=order["warehouse_key"],
                    outbound_id=order["outbound_id"],
                    outbound_code=order["outbound_code"],
                    actual_fee=fee,
                    estimated_fee=round(ob_est, 2),
                    diff_fee=round(fee - ob_est, 2),
                    match_method="waybill",
                ))
            else:
                # 一单多 SKU：按单内各销售行金额占比分摊实付/预估快递费，尾差落第一行
                tot_amt = sum(max(float(x.get("amount") or 0.0), 0.0) for x in sales)
                shares = [
                    (max(float(x.get("amount") or 0.0), 0.0) / tot_amt) if tot_amt > 0 else (1.0 / len(sales))
                    for x in sales
                ]
                act_parts = [round(fee * sh, 2) for sh in shares]
                est_parts = [round(ob_est * sh, 2) for sh in shares]
                act_parts[0] = round(act_parts[0] + (fee - sum(act_parts)), 2)
                est_parts[0] = round(est_parts[0] + (ob_est - sum(est_parts)), 2)
                for s_row, a_p, e_p in zip(sales, act_parts, est_parts):
                    central_db.add(ExpressBillItem(
                        batch_id=batch.id,
                        settle_month=settle_month,
                        waybill_no=wb,
                        sku_code=s_row.get("sku_code") or sku,
                        product_name=s_row.get("product_name") or prod,
                        warehouse_key=order["warehouse_key"],
                        outbound_id=order["outbound_id"],
                        outbound_code=order["outbound_code"],
                        actual_fee=a_p,
                        estimated_fee=e_p,
                        diff_fee=round(a_p - e_p, 2),
                        match_method="waybill",
                    ))
            continue

        # 运单未命中 → 尝试按 SKU 直接归属
        if sku and sku in by_sku:
            wh_key, pname = by_sku[sku]
            matched_count += 1
            matched_actual = round(matched_actual + fee, 2)
            central_db.add(ExpressBillItem(
                batch_id=batch.id,
                settle_month=settle_month,
                waybill_no=wb,
                sku_code=sku,
                product_name=pname or prod,
                warehouse_key=wh_key,
                outbound_id=None,
                outbound_code="",
                actual_fee=fee,
                estimated_fee=0.0,
                diff_fee=fee,
                match_method="sku",
            ))
            continue

        # 未匹配余量 → 公司总部兜底
        central_db.add(ExpressBillItem(
            batch_id=batch.id,
            settle_month=settle_month,
            waybill_no=wb,
            sku_code=sku,
            product_name=prod,
            warehouse_key=HQ_KEY,
            outbound_id=None,
            outbound_code="",
            actual_fee=fee,
            estimated_fee=0.0,
            diff_fee=fee,
            match_method="unmatched",
        ))

    batch.matched_count = matched_count
    batch.total_actual = round(total_actual, 2)
    batch.matched_actual = round(matched_actual, 2)
    batch.unmatched_actual = round(total_actual - matched_actual, 2)
    batch.diff_amount = round(total_actual - system_est, 2)
    central_db.flush()
    return _batch_to_dict(batch)


def _batch_to_dict(b: ExpressBillBatch) -> dict:
    return {
        "id": b.id,
        "settle_month": b.settle_month,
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
        "status": b.status,
        "remark": b.remark or "",
        "operator": b.operator or "",
        "created_at": b.created_at.isoformat(timespec="seconds") if b.created_at else "",
    }


def express_reconciliation_for_month(central_db: Session, settle_month: str) -> dict:
    """获取某月公司级快递估实调差结果：
    优先使用已导入的 active 快递月结账单批次；若尚未导账单，则使用台账里的 express_settle 实付合计。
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
    total_est = round(sum(est_by_wh.values()), 2)

    batch = central_db.scalar(
        select(ExpressBillBatch)
        .where(ExpressBillBatch.settle_month == settle_month, ExpressBillBatch.status == "active")
        .order_by(ExpressBillBatch.id.desc())
        .limit(1)
    )
    if batch:
        actual = round(float(batch.total_actual or 0.0), 2)
        return {
            "month": settle_month,
            "source": "express_bill",
            "batch_id": batch.id,
            "has_settlement": True,
            "system_estimated": total_est,
            "actual_express": actual,
            "diff_amount": round(actual - total_est, 2),
            "matched_actual": round(float(batch.matched_actual or 0.0), 2),
            "unmatched_actual": round(float(batch.unmatched_actual or 0.0), 2),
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
            "batch_id": None,
            "has_settlement": True,
            "system_estimated": total_est,
            "actual_express": actual,
            "diff_amount": round(actual - total_est, 2),
            "matched_actual": 0.0,
            "unmatched_actual": actual,
            "est_by_warehouse": est_by_wh,
        }

    return {
        "month": settle_month,
        "source": "estimated_only",
        "batch_id": None,
        "has_settlement": False,
        "system_estimated": total_est,
        "actual_express": 0.0,
        "diff_amount": 0.0,
        "matched_actual": 0.0,
        "unmatched_actual": 0.0,
        "est_by_warehouse": est_by_wh,
    }


@router.post("/express-reconcile/import")
async def import_express_bill(
    settle_month: str = Form(...),
    carrier: str = Form("京东快递"),
    remark: str = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """上传京东快递月结账单（.xlsx / .csv），自动按运单号 / SKU 回冲并生成当月调差批次。"""
    ym = (settle_month or "").strip()
    if not MONTH_RE.match(ym):
        raise HTTPException(400, "结算月份格式应为 YYYY-MM（如 2026-10）")
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "上传文件为空")
    rows = _parse_express_table(file.filename or "bill.xlsx", raw)
    info = reconcile_express_rows(db, ym, carrier.strip() or "京东快递", file.filename or "", rows, user.name, remark)
    db.commit()
    return {"ok": True, "batch": info}


@router.get("/express-reconcile/batches")
def list_express_batches(
    settle_month: str = "",
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    q = select(ExpressBillBatch).order_by(ExpressBillBatch.settle_month.desc(), ExpressBillBatch.id.desc())
    if settle_month:
        q = q.where(ExpressBillBatch.settle_month == settle_month)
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
    for it in db.execute(select(ExpressBillItem).where(ExpressBillItem.batch_id == batch_id)).scalars():
        db.delete(it)
    db.delete(b)
    db.commit()
    return {"ok": True}


@router.get("/express-reconcile/sku-summary")
def express_sku_summary(
    month: str = "",
    batch_id: int = 0,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """按 SKU 汇总快递回冲结果：每个 SKU 的实付快递、对应估单快递、快递差额及归属分仓。"""
    if batch_id:
        batch = db.get(ExpressBillBatch, batch_id)
    else:
        ym = (month or "").strip() or _date.today().strftime("%Y-%m")
        batch = db.scalar(
            select(ExpressBillBatch)
            .where(ExpressBillBatch.settle_month == ym, ExpressBillBatch.status == "active")
            .order_by(ExpressBillBatch.id.desc())
            .limit(1)
        )
    if not batch:
        return {"ok": True, "batch": None, "skus": [], "unmatched_total": 0.0}

    rows = list(db.execute(select(ExpressBillItem).where(ExpressBillItem.batch_id == batch.id)).scalars())
    buckets: dict[tuple[str, str, str], dict] = {}
    unmatched_total = 0.0
    unmatched_count = 0
    for it in rows:
        if it.match_method == "unmatched":
            unmatched_total = round(unmatched_total + float(it.actual_fee or 0.0), 2)
            unmatched_count += 1
            continue
        k = (it.sku_code or "", it.product_name or "", it.warehouse_key or HQ_KEY)
        b = buckets.setdefault(k, {
            "sku_code": it.sku_code or "",
            "product_name": it.product_name or "（未命名商品）",
            "warehouse_key": it.warehouse_key or HQ_KEY,
            "warehouse_name": "公司总部" if (it.warehouse_key or HQ_KEY) == HQ_KEY else current_warehouse_name(it.warehouse_key),
            "count": 0,
            "actual_fee": 0.0,
            "estimated_fee": 0.0,
            "diff_fee": 0.0,
        })
        b["count"] += 1
        b["actual_fee"] = round(b["actual_fee"] + float(it.actual_fee or 0.0), 2)
        b["estimated_fee"] = round(b["estimated_fee"] + float(it.estimated_fee or 0.0), 2)
        b["diff_fee"] = round(b["actual_fee"] - b["estimated_fee"], 2)

    skus = sorted(buckets.values(), key=lambda x: -x["actual_fee"])
    return {
        "ok": True,
        "batch": _batch_to_dict(batch),
        "skus": skus,
        "unmatched_total": unmatched_total,
        "unmatched_count": unmatched_count,
    }


# ---------------- 月度盘点损益结转（与残次品变现收入形成库存净损耗闭环） ----------------

class StockLossCloseIn(BaseModel):
    month: str
    warehouse_key: str
    remark: str = ""


def _compute_stocktake_diff(wh_key: str, month: str) -> dict:
    """统计指定分仓在某月的盘点盈亏明细（StockMovement.move_type='adjust', ref_type='manual'）。"""
    d_from, d_to = month_bounds(month)
    gain = loss = 0.0
    gain_n = loss_n = 0
    if wh_key and key_exists(wh_key):
        with get_sessionmaker(wh_key)() as wh_db:
            rows = wh_db.execute(
                select(StockMovement.quantity_base, StockMovement.amount).where(
                    StockMovement.move_type == "adjust",
                    StockMovement.ref_type == "manual",
                    StockMovement.date >= d_from,
                    StockMovement.date <= d_to,
                )
            ).all()
            for qb, amt in rows:
                a = abs(float(amt or 0.0))
                if float(qb or 0.0) >= 0:
                    gain += a
                    gain_n += 1
                else:
                    loss += a
                    loss_n += 1
    return {
        "month": month,
        "warehouse_key": wh_key,
        "warehouse_name": current_warehouse_name(wh_key) if wh_key else "",
        "gain_value": round(gain, 2),
        "loss_value": round(loss, 2),
        "net_loss": round(loss - gain, 2),
        "gain_lines": gain_n,
        "loss_lines": loss_n,
    }


@router.get("/stock-loss/preview")
def stock_loss_preview(
    month: str = "",
    warehouse_key: str = "",
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """预览某月各仓的盘点盈亏、残次品变现收入与结转状态。"""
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
        diff = _compute_stocktake_diff(k, ym)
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
    return {"month": ym, "items": items}


@router.post("/stock-loss/close")
def close_stock_loss(
    data: StockLossCloseIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """把指定分仓该月的盘点盈亏净额一键结转入管理利润表（同月同仓重复点击自动更新快照）。"""
    ym = (data.month or "").strip()
    if not MONTH_RE.match(ym):
        raise HTTPException(400, "月份格式应为 YYYY-MM")
    wh_key = (data.warehouse_key or "").strip()
    if not wh_key or not key_exists(wh_key):
        raise HTTPException(400, f"分仓不存在：{wh_key}")

    diff = _compute_stocktake_diff(wh_key, ym)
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
    return {"ok": True}
