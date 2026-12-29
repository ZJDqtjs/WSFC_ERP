"""P1-08 标准多 Sheet 企业管理财务 Excel 报表导出（openpyxl 内存流）。"""
from __future__ import annotations

import io
from datetime import date as _date
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

from ..database import DEFAULT_WAREHOUSE_KEY, current_warehouse_name, get_sessionmaker
from .calendar import month_bounds_exact, parse_month
from .health import compute_finance_health
from .overview import compute_aging_analysis, compute_executive_overview

_HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
_HEADER_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
_TOTAL_FILL = PatternFill(start_color="EDF2F7", end_color="EDF2F7", fill_type="solid")
_TOTAL_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="1A202C")
_BODY_FONT = Font(name="Microsoft YaHei", size=10, color="1A202C")
_NOTE_FONT = Font(name="Microsoft YaHei", size=9, italic=True, color="4A5568")
_THIN_SIDE = Side(border_style="thin", color="CBD5E0")
_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)

_FMT_MONEY = "#,##0.00"
_FMT_INT = "#,##0"
_FMT_PCT = "0.00%"


def _display_width(val: Any) -> int:
    s = str(val or "")
    if s.startswith("="):
        return 14
    w = 0
    for ch in s:
        w += 2 if ord(ch) > 127 else 1
    return w


def _style_header(ws, row_idx: int, col_count: int) -> None:
    ws.row_dimensions[row_idx].height = 24
    for col in range(1, col_count + 1):
        c = ws.cell(row=row_idx, column=col)
        c.fill = _HEADER_FILL
        c.font = _HEADER_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = _BORDER


def _style_body_row(ws, row_idx: int, col_count: int, *, is_total: bool = False) -> None:
    ws.row_dimensions[row_idx].height = 21 if is_total else 20
    for col in range(1, col_count + 1):
        c = ws.cell(row=row_idx, column=col)
        c.font = _TOTAL_FONT if is_total else _BODY_FONT
        if is_total:
            c.fill = _TOTAL_FILL
        c.border = _BORDER
        if isinstance(c.value, (int, float)) or (isinstance(c.value, str) and c.value.startswith("=")):
            c.alignment = Alignment(horizontal="right", vertical="center")
        else:
            c.alignment = Alignment(horizontal="left", vertical="center")


def _autofit_columns(ws, min_width: int = 12, max_width: int = 48) -> None:
    for col_idx in range(1, ws.max_column + 1):
        max_len = min_width
        for row_idx in range(1, ws.max_row + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is None:
                continue
            w = _display_width(val) + 4
            if w > max_len:
                max_len = w
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max_len, max_width)


def _kind_cn(kind: str) -> str:
    return {
        "inbound": "采购入库应付",
        "dropship": "代发应付",
        "otherexp": "其他收支应付",
        "finance": "手工记账",
        "ledger": "管理账应付",
        "outbound": "销售出库应收",
        "warehouse_in": "京东入仓应收",
    }.get(kind, kind)


def _write_aging_sheet(ws, aging: dict[str, Any], party_header: str, total_header: str) -> None:
    headers = [party_header, "业务类型", "0~7天(元)", "8~30天(元)", "31~60天(元)", "60天以上(元)", f"{total_header}(元)", "单据笔数", "最长挂账天数"]
    ws.append(headers)
    _style_header(ws, 1, len(headers))
    ws.freeze_panes = "A2"

    cps = aging.get("counterparties") or []
    start_row = 2
    for cp in cps:
        kinds_text = " / ".join(_kind_cn(k) for k in (cp.get("kinds") or []))
        ws.append([
            cp["counterparty"],
            kinds_text,
            float(cp["d0_7"]),
            float(cp["d8_30"]),
            float(cp["d31_60"]),
            float(cp["d60_plus"]),
            float(cp["total"]),
            int(cp["count"]),
            int(cp["max_days"]),
        ])
        r = ws.max_row
        _style_body_row(ws, r, len(headers))
        for col in (3, 4, 5, 6, 7):
            ws.cell(row=r, column=col).number_format = _FMT_MONEY
        for col in (8, 9):
            ws.cell(row=r, column=col).number_format = _FMT_INT

    end_row = ws.max_row
    if cps:
        tot_r = end_row + 1
        ws.append([
            "合计",
            "",
            f"=SUM(C{start_row}:C{end_row})",
            f"=SUM(D{start_row}:D{end_row})",
            f"=SUM(E{start_row}:E{end_row})",
            f"=SUM(F{start_row}:F{end_row})",
            f"=SUM(G{start_row}:G{end_row})",
            f"=SUM(H{start_row}:H{end_row})",
            f"=MAX(I{start_row}:I{end_row})",
        ])
        _style_body_row(ws, tot_r, len(headers), is_total=True)
        for col in (3, 4, 5, 6, 7):
            ws.cell(row=tot_r, column=col).number_format = _FMT_MONEY
        for col in (8, 9):
            ws.cell(row=tot_r, column=col).number_format = _FMT_INT
    else:
        ws.append(["暂无未结清往来记录", "", 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0])
        _style_body_row(ws, 2, len(headers))
        for col in (3, 4, 5, 6, 7):
            ws.cell(row=2, column=col).number_format = _FMT_MONEY

    note_r = ws.max_row + 2
    ws.cell(row=note_r, column=1, value=f"基准日：{aging.get('as_of', '')}；{aging.get('days_basis_note', '')}").font = _NOTE_FONT
    _autofit_columns(ws)


def build_finance_workbook_bytes(
    month: str = "",
    wh: str = "all",
    *,
    central_db: Session | None = None,
) -> tuple[bytes, str]:
    """生成 6 Sheet 标准企业管理财务 Excel 工作簿字节流及建议文件名。"""
    from ..routers.report import compute_management_profit_statement

    ym = (month or "").strip() or _date.today().strftime("%Y-%m")
    if not parse_month(ym):
        raise ValueError(f"无效月份格式：{month!r}，应为 YYYY-MM")
    d_from, d_to = month_bounds_exact(ym)
    wh_clean = (wh or "").strip()
    wh_scope = "all" if (not wh_clean or wh_clean == "all") else wh_clean
    wh_label = "全公司" if wh_scope == "all" else current_warehouse_name(wh_scope)

    today_iso = _date.today().isoformat()
    as_of_iso = today_iso if ym == today_iso[:7] else d_to

    own_cdb = central_db is None
    cdb = central_db or get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    try:
        overview = compute_executive_overview(ym, wh=wh_scope, central_db=cdb)
        stmt = compute_management_profit_statement(
            cdb, None, wh_scope, d_from, d_to, include_ads=True, mode="decoupled"
        )
        payables = compute_aging_analysis(
            as_of=as_of_iso, wh=wh_scope, direction="payable", include_dropship=True, central_db=cdb
        )
        receivables = compute_aging_analysis(
            as_of=as_of_iso, wh=wh_scope, direction="receivable", include_dropship=False, central_db=cdb
        )
        health = compute_finance_health(ym, wh=wh_scope, central_db=cdb)
    finally:
        if own_cdb:
            cdb.close()

    wb = Workbook()

    # ---------------- Sheet 1: 01_经营总览 ----------------
    ws1 = wb.active
    ws1.title = "01_经营总览"
    h1 = ["核心指标", f"本期({ym})", f"上期({overview['previous_month']})", "环比增减(元)", "环比增长率", "口径说明"]
    ws1.append(h1)
    _style_header(ws1, 1, len(h1))
    ws1.freeze_panes = "A2"

    kpis = overview["kpis"]
    cash_check = overview.get("cash_check") or {}
    kpi_rows = [
        ("主营业务收入", kpis["revenue"], "出库销售实收 + 京东入仓收入（已付款）"),
        ("经营毛利", kpis["operating_gross_profit"], "主营收入 - FIFO/BOM成本 - 刷单结算"),
        ("经营核算净利（主口径）", kpis["operating_net_profit"], "经营毛利 - 广告 - 期间费用 + 有效残次变现 - 估实调差 - 盘点净损（不重复扣采货）"),
        ("结转成本（含刷单）", kpis["total_cogs"], "商品成本 + 包材/人工/快递估单 + 入仓送货成本 + 刷单成本"),
        ("广告实际消耗", kpis["ad_spend"], "本地 ad_daily_spends（不含充值）"),
        ("期间及待摊费用", kpis["operating_expense"], "当期期间费用 + 跨期本月摊销"),
        ("应收往来余额", kpis["receivables_total"], f"截至 {as_of_iso} 未回款出库/入仓/手工收入（时点余额）"),
        ("应付往来余额（含代发）", kpis["payables_total"], f"截至 {as_of_iso} 入库/代发/未付费用（时点余额，其中代发 ¥{kpis['payables_total'].get('dropship_amount', 0.0):,.2f}）"),
        ("当前库存结存货值", kpis["inventory_value"], "各分仓账面库存货值汇总（时点余额）"),
        ("货款/包材/代发实付（核对）", kpis["goods_purchase"], f"管理账登记口径；覆盖率 {cash_check.get('purchase_coverage_rate') if cash_check.get('purchase_coverage_rate') is not None else '—'}%"),
        ("管理账实付结余（核对参考）", kpis["management_profit"], cash_check.get("warning") or "解耦管理账实付口径结余（非主口径净利润）"),
    ]
    for label, k, note in kpi_rows:
        cur_v = float(k["current"])
        prev_v = float(k["previous"]) if k["previous"] is not None else None
        delta_v = float(k["delta"]) if k["delta"] is not None else None
        gr_v = (float(k["growth_rate"]) / 100.0) if k["growth_rate"] is not None else None
        ws1.append([label, cur_v, prev_v, delta_v, gr_v, note])
        r = ws1.max_row
        _style_body_row(ws1, r, len(h1))
        for col in (2, 3, 4):
            if ws1.cell(row=r, column=col).value is not None:
                ws1.cell(row=r, column=col).number_format = _FMT_MONEY
        if ws1.cell(row=r, column=5).value is not None:
            ws1.cell(row=r, column=5).number_format = _FMT_PCT

    comp = (overview.get("meta") or {}).get("completeness") or {}
    cov_rate = cash_check.get("purchase_coverage_rate")
    cov_txt = f"{cov_rate:.1f}%" if cov_rate is not None else "—"
    ws1.append([])
    info_rows = [
        ("报表范围", wh_label),
        ("统计期间", f"{d_from} ~ {d_to}"),
        ("主口径净利质量", health.get("profit_quality", "estimated")),
        ("采货实付登记状态", f"{cash_check.get('payment_quality', 'na')}（覆盖率 {cov_txt}，应同步 ¥{float(cash_check.get('expected_paid_purchase') or 0.0):,.2f}）"),
        ("数据完整性状态", f"{comp.get('status', 'complete')}（已加载 {comp.get('loaded_warehouses', 0)}/{comp.get('expected_warehouses', 0)} 个分仓）"),
        ("财务体检评分", f"{health['score']} 分（{health['status']}；严重 {health['summary']['critical']} / 警告 {health['summary']['warning']} / 提示 {health['summary']['info']}）"),
        ("数据版本指纹", (overview.get("meta") or {}).get("data_version", "")),
        ("生成时间", (overview.get("meta") or {}).get("generated_at", "")),
    ]
    for k_txt, v_txt in info_rows:
        ws1.append([k_txt, v_txt])
        ws1.cell(row=ws1.max_row, column=1).font = _NOTE_FONT
        ws1.cell(row=ws1.max_row, column=2).font = _NOTE_FONT
    _autofit_columns(ws1)

    # ---------------- Sheet 2: 02_月度管理利润表 ----------------
    ws2 = wb.create_sheet("02_月度管理利润表")
    h2 = ["利润表项目", "金额(元)", "占营收比", "数据来源/口径说明"]
    ws2.append(h2)
    _style_header(ws2, 1, len(h2))
    ws2.freeze_panes = "A2"

    fin = stmt.get("finance") or {}
    op = stmt.get("operating") or {}
    cmp = stmt.get("comparison") or {}
    excl = stmt.get("excluded_memo") or {}
    rev_base = float(fin.get("revenue") or 0.0)

    def _ratio(v: float) -> float | None:
        return round(v / rev_base, 6) if abs(rev_base) > 1e-9 else None

    pl_rows = [
        ("一、营业收入", float(fin.get("revenue") or 0.0), "出库销售实收 + 京东入仓收入（已付款）", True),
        ("加：残次品/其他非销售收入", float(fin.get("defect_recovery") or 0.0), "管理账 defect_recovery", False),
        ("减：货款/包材/代发实付", -float(fin.get("goods_purchase_total") or 0.0), "管理账 goods_purchase（与库存表解耦）", False),
        ("减：物流/快递实付", -float(fin.get("logistics_actual") or 0.0), f"来源：{fin.get('logistics_source', 'unsettled')}", False),
        ("减：实发工资/人工", -float(fin.get("labor_actual") or 0.0), "管理账 labor_settle（分仓+总部）", False),
        ("减：刷单结算成本", -float(fin.get("brush_cost") or 0.0), "放单仓刷单成本与固定费覆盖差", False),
        ("减：广告实际消耗", -float(fin.get("ad_spend") or 0.0), "本地 ad_daily_spends（京准通+CPS+线下）", False),
        ("减：当期期间费用", -float(fin.get("period_expense") or 0.0), "管理账 period_expense", False),
        ("减：跨期待摊本月摊销", -float(fin.get("amortized_expense") or 0.0), "管理账 amortize 按月均摊", False),
        ("加/减：月度存货人工估调", float(fin.get("inventory_adjust") or 0.0), fin.get("inventory_adjust_remark") or "可选人工估调", False),
        ("二、经营核算净利（总览主口径）", float(kpis["operating_net_profit"]["current"]), f"经营毛利 - 广告 - 期间费用 + 有效残次变现 - 估实调差 - 盘点净损（质量：{kpis['operating_net_profit'].get('quality', 'estimated')}）", True),
        ("附：管理账实付结余（解耦核对口径）", float(fin.get("net_profit") or 0.0), cash_check.get("warning") or "上述各项实付净额汇总（仅当采货覆盖率≥95%具参考性）", False),
        ("附：运营单品参考毛利", float(op.get("gross_profit_estimated") or 0.0), "营业收入 - FIFO/BOM商品与包材快递估单成本 - 刷单", False),
        ("附：运营单品参考净利", float(cmp.get("operating_ref_net") or 0.0), "运营参考毛利 - 广告消耗 - 期间与摊销费用", False),
        ("附：财务净利 vs 运营净利差异", float(cmp.get("gap_vs_operating") or 0.0), "货差+物流差+人工差+其他包材差", False),
        ("备查：已排除资产划转（不扣利润）", float(excl.get("asset_transfer_total") or 0.0), "广告充值/押金/内部划转等 asset_transfer", False),
    ]
    for name, amt, desc, is_tot in pl_rows:
        ws2.append([name, round(amt, 2), _ratio(amt), desc])
        r = ws2.max_row
        _style_body_row(ws2, r, len(h2), is_total=is_tot)
        ws2.cell(row=r, column=2).number_format = _FMT_MONEY
        if ws2.cell(row=r, column=3).value is not None:
            ws2.cell(row=r, column=3).number_format = _FMT_PCT
    _autofit_columns(ws2)

    # ---------------- Sheet 3: 03_分仓经营贡献 ----------------
    ws3 = wb.create_sheet("03_分仓经营贡献")
    h3 = [
        "分仓/主体", "营业收入(元)", "毛利率", "经营毛利(元)",
        "广告消耗(元)", "期间及摊销费用(元)", "估实调差(元)", "经营核算净利(元)",
        "净利率", "采货实付(核对)(元)", "采货覆盖率", "管理实付结余(参考)(元)",
        "数据状态", "当前库存货值(元)",
    ]
    ws3.append(h3)
    _style_header(ws3, 1, len(h3))
    ws3.freeze_panes = "A2"

    q_cn = {"confirmed": "已核实", "estimated": "暂估", "incomplete": "缺数", "failed": "异常", "na": "—"}
    contribs = overview.get("warehouse_contributions") or []
    s_row = 2
    for c in contribs:
        rev = float(c["revenue"])
        gp = float(c["operating_gross_profit"])
        onp = float(c.get("operating_net_profit", c.get("management_profit", 0.0)))
        gm_ratio = round(gp / rev, 6) if abs(rev) > 1e-9 else 0.0
        nm_ratio = round(onp / rev, 6) if abs(rev) > 1e-9 else 0.0
        cov_w = c.get("purchase_coverage_rate")
        cov_cell = round(float(cov_w) / 100.0, 4) if cov_w is not None else None
        ws3.append([
            c["warehouse_name"],
            rev,
            gm_ratio,
            gp,
            float(c["ad_spend"]),
            float(c["operating_expense"]),
            float(c.get("recon_diff") or 0.0),
            onp,
            nm_ratio,
            float(c["goods_purchase"]),
            cov_cell,
            float(c["management_profit"]),
            q_cn.get(str(c.get("quality_status") or "na"), str(c.get("quality_status") or "—")),
            float(c["inventory_value"]),
        ])
        r = ws3.max_row
        _style_body_row(ws3, r, len(h3))
        for col in (2, 4, 5, 6, 7, 8, 10, 12, 14):
            ws3.cell(row=r, column=col).number_format = _FMT_MONEY
        for col in (3, 9, 11):
            if ws3.cell(row=r, column=col).value is not None:
                ws3.cell(row=r, column=col).number_format = _FMT_PCT

    e_row = ws3.max_row
    if contribs:
        tot_r = e_row + 1
        ws3.append([
            "合计",
            f"=SUM(B{s_row}:B{e_row})",
            f"=IF(B{tot_r}=0,0,D{tot_r}/B{tot_r})",
            f"=SUM(D{s_row}:D{e_row})",
            f"=SUM(E{s_row}:E{e_row})",
            f"=SUM(F{s_row}:F{e_row})",
            f"=SUM(G{s_row}:G{e_row})",
            f"=SUM(H{s_row}:H{e_row})",
            f"=IF(B{tot_r}=0,0,H{tot_r}/B{tot_r})",
            f"=SUM(J{s_row}:J{e_row})",
            round(float(cov_rate) / 100.0, 4) if cov_rate is not None else None,
            f"=SUM(L{s_row}:L{e_row})",
            "",
            f"=SUM(N{s_row}:N{e_row})",
        ])
        _style_body_row(ws3, tot_r, len(h3), is_total=True)
        for col in (2, 4, 5, 6, 7, 8, 10, 12, 14):
            ws3.cell(row=tot_r, column=col).number_format = _FMT_MONEY
        for col in (3, 9, 11):
            if ws3.cell(row=tot_r, column=col).value is not None:
                ws3.cell(row=tot_r, column=col).number_format = _FMT_PCT
    _autofit_columns(ws3)

    # ---------------- Sheet 4: 04_应付账龄明细 ----------------
    ws4 = wb.create_sheet("04_应付账龄明细")
    _write_aging_sheet(ws4, payables, "往来方/供应商", "应付合计")

    # ---------------- Sheet 5: 05_应收账龄明细 ----------------
    ws5 = wb.create_sheet("05_应收账龄明细")
    _write_aging_sheet(ws5, receivables, "客户/渠道方", "应收合计")

    # ---------------- Sheet 6: 06_财务体检清单 ----------------
    ws6 = wb.create_sheet("06_财务体检清单")
    h6 = ["体检编号", "严重级别", "异常标题", "归属分仓", "影响笔数", "影响金额(元)", "详细说明", "建议处理入口"]
    ws6.append(h6)
    _style_header(ws6, 1, len(h6))
    ws6.freeze_panes = "A2"

    sev_cn = {"critical": "严重", "warning": "警告", "info": "提示"}
    h_items = health.get("items") or []
    if h_items:
        for it in h_items:
            act = it.get("action") or {}
            act_txt = f"{act.get('page', '')}/{act.get('tab', '')} ({act.get('month', ym)})"
            ws6.append([
                it["code"],
                sev_cn.get(it["severity"], it["severity"]),
                it["title"],
                it.get("warehouse_name") or it.get("warehouse_key") or "",
                int(it.get("affected_count") or 0),
                float(it.get("affected_amount") or 0.0),
                it["detail"],
                act_txt,
            ])
            r = ws6.max_row
            _style_body_row(ws6, r, len(h6))
            ws6.cell(row=r, column=5).number_format = _FMT_INT
            ws6.cell(row=r, column=6).number_format = _FMT_MONEY
    else:
        ws6.append(["OK", "健康", "本月财务数据体检全部通过", wh_label, 0, 0.0, "未发现关键缺数、金额不平或重复扣减风险。", "-"])
        _style_body_row(ws6, 2, len(h6))
        ws6.cell(row=2, column=5).number_format = _FMT_INT
        ws6.cell(row=2, column=6).number_format = _FMT_MONEY
    _autofit_columns(ws6)

    buf = io.BytesIO()
    wb.save(buf)
    filename = f"管理财务报表_{ym}_{wh_label}.xlsx"
    return buf.getvalue(), filename
