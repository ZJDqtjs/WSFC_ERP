"""企业级财务洞察路由：经营总览、财务体检、应收应付账龄、月度趋势与标准多 Sheet Excel 导出。"""
from __future__ import annotations

import io
from datetime import date as _date
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from ..auth import get_current_user
from ..database import key_exists
from ..finance.cache import heavy_cached
from ..finance.calendar import clamp_iso_date, parse_month
from ..finance.exports import build_finance_workbook_bytes
from ..finance.health import compute_finance_health
from ..finance.overview import (
    compute_aging_analysis,
    compute_executive_overview,
    compute_finance_trends,
)
from ..finance.profit_tree import VALID_VIEWS, compute_profit_tree
from ..models import User

router = APIRouter(prefix="/api/report", tags=["finance-insights"])


def _resolve_scope(wh: str) -> str:
    w = (wh or "").strip()
    if not w or w == "all":
        return "all"
    if not key_exists(w):
        raise HTTPException(400, f"分仓不存在：{w}")
    return w


def _resolve_month(month: str) -> str:
    ym = (month or "").strip() or _date.today().strftime("%Y-%m")
    if not parse_month(ym):
        raise HTTPException(400, f"无效月份格式：{month}，应为 YYYY-MM")
    return ym


@router.get("/overview")
def report_overview(
    month: str = "",
    wh: str = "all",
    user: User = Depends(get_current_user),
):
    """企业级经营总览：核心 KPI（含环比）、分仓贡献、财务体检摘要与近 6 月趋势。"""
    ym = _resolve_month(month)
    wh_scope = _resolve_scope(wh)
    return heavy_cached(
        ("finance_overview", ym, wh_scope),
        lambda: compute_executive_overview(ym, wh=wh_scope),
        warehouse_key=wh_scope,
    )


@router.get("/health")
def report_health(
    month: str = "",
    wh: str = "all",
    user: User = Depends(get_current_user),
):
    """财务数据体检报告：评分、状态与可执行整改异常清单。"""
    ym = _resolve_month(month)
    wh_scope = _resolve_scope(wh)
    return heavy_cached(
        ("finance_health", ym, wh_scope),
        lambda: compute_finance_health(ym, wh=wh_scope),
        warehouse_key=wh_scope,
    )


@router.get("/aging")
def report_aging(
    as_of: str = "",
    wh: str = "all",
    direction: str = "payable",
    include_dropship: int = 1,
    user: User = Depends(get_current_user),
):
    """应收/应付账龄分析（按业务日期计算的挂账天数分布与单据明细）。"""
    wh_scope = _resolve_scope(wh)
    dir_norm = (direction or "payable").strip().lower()
    if dir_norm not in ("payable", "receivable"):
        raise HTTPException(400, "direction 必须为 payable 或 receivable")
    try:
        as_of_iso = clamp_iso_date(as_of) if (as_of or "").strip() else _date.today().isoformat()
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    inc_ds = bool(include_dropship)
    return heavy_cached(
        ("finance_aging", as_of_iso, wh_scope, dir_norm, int(inc_ds)),
        lambda: compute_aging_analysis(
            as_of=as_of_iso,
            wh=wh_scope,
            direction=dir_norm,
            include_dropship=inc_ds,
        ),
        warehouse_key=wh_scope,
    )


@router.get("/trends")
def report_trends(
    month: str = "",
    months: int = 6,
    wh: str = "all",
    user: User = Depends(get_current_user),
):
    """近 N 个月（默认 6，最多 12）月度财务经营趋势。"""
    ym = _resolve_month(month)
    wh_scope = _resolve_scope(wh)
    n = max(1, min(int(months or 6), 12))
    return heavy_cached(
        ("finance_trends", ym, n, wh_scope),
        lambda: compute_finance_trends(end_month=ym, months=n, wh=wh_scope),
        warehouse_key=wh_scope,
    )


@router.get("/v2/profit-tree")
def report_v2_profit_tree(
    date_from: str = "",
    date_to: str = "",
    wh: str = "all",
    business_view: str = "direct",
    user: User = Depends(get_current_user),
):
    """统一财务报表 v2：固定阶梯可展开利润树（4 视角 + 包材二级穿透 + 缺口告警 + 资金健康校验）。"""
    wh_scope = _resolve_scope(wh)
    bv = (business_view or "direct").strip().lower()
    if bv not in VALID_VIEWS:
        raise HTTPException(
            400,
            f"无效 business_view：{business_view}，可选值：{', '.join(VALID_VIEWS)}",
        )
    df = (date_from or "").strip()
    dt = (date_to or "").strip()
    try:
        df_iso = clamp_iso_date(df) if df else ""
        dt_iso = clamp_iso_date(dt) if dt else ""
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if df_iso and dt_iso and df_iso > dt_iso:
        raise HTTPException(400, "开始日期不能晚于结束日期")
    return heavy_cached(
        ("profit_tree_v2", df_iso, dt_iso, wh_scope, bv),
        lambda: compute_profit_tree(
            date_from=df_iso,
            date_to=dt_iso,
            wh=wh_scope,
            business_view=bv,
        ),
        warehouse_key=wh_scope,
    )


@router.get("/export.xlsx")
def report_export_xlsx(
    month: str = "",
    wh: str = "all",
    user: User = Depends(get_current_user),
):
    """导出标准 6 Sheet 企业管理财务 Excel 报表（经营总览/利润表/分仓贡献/应付账龄/应收账龄/财务体检）。"""
    ym = _resolve_month(month)
    wh_scope = _resolve_scope(wh)
    content, filename = build_finance_workbook_bytes(ym, wh=wh_scope)
    encoded_name = quote(filename)
    headers = {
        "Content-Disposition": f"attachment; filename=\"finance_report_{ym}.xlsx\"; filename*=UTF-8''{encoded_name}"
    }
    return StreamingResponse(
        io.BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )
