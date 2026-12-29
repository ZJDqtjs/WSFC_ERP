"""P0-08 / P0-09 修复与 P1 经营总览、财务体检、账龄、趋势、多 Sheet Excel 导出单元测试。"""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base
from app.finance.cache import clear_all_finance_caches, get_finance_version
from app.finance.exports import build_finance_workbook_bytes
from app.finance.health import compute_finance_health
from app.finance.overview import (
    compute_aging_analysis,
    compute_executive_overview,
    compute_finance_trends,
)
from app.models import (
    AdAccountConfig,
    AdDailySpend,
    DropshipBill,
    FinanceMonthAdjust,
    Inbound,
    LedgerEntry,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    StockLossClosure,
    WarehouseIn,
)
from app.routers.ad_local import (
    AdSpendIn,
    create_ad_spend,
    local_ad_spend_for_range,
    sync_from_jdfenxi_impl,
)
from app.routers.express_reconcile import (
    StockLossCloseIn,
    close_stock_loss,
    express_sku_summary,
    parse_express_file,
    reconcile_express_rows,
)
from app.routers.finance_insights import (
    report_aging,
    report_export_xlsx,
    report_health,
    report_overview,
    report_trends,
)
from app.routers.ledger import LedgerEntryIn, create_ledger_entry_row


def _make_memory_sessionmaker():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False)


class _DummyUser:
    id = 1
    name = "tester"
    username = "tester"


class TestFinanceP1Insights(unittest.TestCase):
    def setUp(self):
        clear_all_finance_caches()
        self.central_maker = _make_memory_sessionmaker()
        self.wh1_maker = _make_memory_sessionmaker()
        self.warehouses = [
            {"key": "aosidi", "name": "一号干货仓"},
            {"key": "wh01", "name": "二号蔬菜仓"},
        ]

    def _maker_for(self, key: str):
        if key == "aosidi":
            return self.central_maker
        if key == "wh01":
            return self.wh1_maker
        raise RuntimeError(f"unknown warehouse {key}")

    def _wh_name(self, key: str) -> str:
        return {"aosidi": "一号干货仓", "wh01": "二号蔬菜仓", "hq": "公司总部"}.get(key, key)

    def _patch_all(self):
        targets = (
            "app.routers.ledger",
            "app.routers.express_reconcile",
            "app.routers.report",
            "app.routers.ad_local",
            "app.finance.health",
            "app.finance.overview",
            "app.finance.exports",
            "app.routers.finance_insights",
        )
        patches = []
        for mod in targets:
            for attr, kw in (
                ("get_warehouses", {"return_value": self.warehouses}),
                ("get_sessionmaker", {"side_effect": self._maker_for}),
                ("current_warehouse_name", {"side_effect": self._wh_name}),
                ("key_exists", {"side_effect": lambda k: k in ("aosidi", "wh01")}),
            ):
                try:
                    p = patch(f"{mod}.{attr}", **kw)
                    p.start()
                    patches.append(p)
                except AttributeError:
                    pass
        return patches

    # ---------------- T12: 广告日期安全收口 & 缺数不删已有完整日期 & 覆盖度 ----------------
    def test_t12_ad_sync_clamp_dates_and_preserve_existing_on_partial(self):
        patches = self._patch_all()
        try:
            with self.central_maker() as cdb:
                cdb.add(AdAccountConfig(account_key="main", label="主店", platform="jd", warehouse_key="wh01"))
                # 预先存在 2026-11-01 ~ 2026-11-03 三天完整历史数据（CPS & JZT）
                for day, amt in (("2026-11-01", 100.0), ("2026-11-02", 120.0), ("2026-11-03", 130.0)):
                    cdb.add(AdDailySpend(
                        date=day, account_key="main", account_label="主店",
                        platform="jd", channel="cps", warehouse_key="wh01",
                        sku_code="", spend=amt, source="jdfenxi_sync",
                    ))
                    cdb.add(AdDailySpend(
                        date=day, account_key="main", account_label="主店",
                        platform="jd", channel="jzt", warehouse_key="wh01",
                        sku_code="", spend=amt * 2, source="jdfenxi_sync",
                    ))
                cdb.commit()

                # 1) 传入非法月末 2026-11-31：上游只返回 11-02（且 11-03 good=False），11-01 与 11-03 绝不能被删！
                with patch("app.routers.adprofit._load_accounts", return_value=[{"key": "main", "label": "主店"}]), \
                     patch("app.routers.adprofit._load_cps_days", return_value=[
                         {"account": "main", "accountLabel": "主店", "start": "2026-11-02", "total": 155.0, "good": True},
                         {"account": "main", "accountLabel": "主店", "start": "2026-11-03", "total": 0.0, "good": False},
                     ]), \
                     patch("app.routers.adprofit.ad_cashflow_snapshot", return_value={
                         "ok": True,
                         "daily": {"主店": [{"date": "2026-11-02", "spend": 250.0, "recharge": 0.0, "balance": 1000.0}]},
                     }):
                    v_before = get_finance_version("all")
                    res_nov = sync_from_jdfenxi_impl(cdb, "2026-11-01", "2026-11-31", operator="admin")
                    v_after = get_finance_version("all")
                    self.assertNotEqual(v_before, v_after)
                    self.assertEqual(res_nov["range"], {"date_from": "2026-11-01", "date_to": "2026-11-30"})

                cps_map = {
                    r.date: r.spend
                    for r in cdb.execute(select(AdDailySpend).where(AdDailySpend.channel == "cps")).scalars()
                }
                jzt_map = {
                    r.date: r.spend
                    for r in cdb.execute(select(AdDailySpend).where(AdDailySpend.channel == "jzt")).scalars()
                }
                # 11-01、11-03 完整保留，11-02 精准更新
                self.assertEqual(cps_map, {"2026-11-01": 100.0, "2026-11-02": 155.0, "2026-11-03": 130.0})
                self.assertEqual(jzt_map, {"2026-11-01": 200.0, "2026-11-02": 250.0, "2026-11-03": 260.0})

                # 2) 上游返回全空时，仍不删已有历史数据；同时测试 2026-02-31 安全收口到 2026-02-28
                with patch("app.routers.adprofit._load_accounts", return_value=[]), \
                     patch("app.routers.adprofit._load_cps_days", return_value=[]), \
                     patch("app.routers.adprofit.ad_cashflow_snapshot", return_value={"ok": True, "daily": {}}):
                    res_feb = sync_from_jdfenxi_impl(cdb, "2026-02-01", "2026-02-31", operator="admin")
                    self.assertEqual(res_feb["range"], {"date_from": "2026-02-01", "date_to": "2026-02-28"})
                    sync_from_jdfenxi_impl(cdb, "2026-11-01", "2026-11-31", operator="admin")
                self.assertEqual(len(list(cdb.execute(select(AdDailySpend).where(AdDailySpend.channel == "cps")).scalars())), 3)

                # 3) 覆盖度指标校验（传 2026-11-31 自动按 30 天算，仅 3 天覆盖不可误判完整）
                cov = local_ad_spend_for_range(cdb, "2026-11-01", "2026-11-31")
                self.assertEqual(cov["expected_days"], 30)
                self.assertEqual(cov["covered_days"], 3)
                self.assertEqual(cov["missing_days"], 27)
                self.assertAlmostEqual(cov["coverage_rate"], 0.1, places=4)
                self.assertFalse(cov["is_complete_coverage"])

                # 4) 手工补录 2026-11-31 安全收口到 2026-11-30 且触发缓存版本失效
                v1 = get_finance_version("all")
                created = create_ad_spend(
                    AdSpendIn(date="2026-11-31", channel="offline", warehouse_key="hq", spend=50.0),
                    db=cdb,
                    user=_DummyUser(),
                )
                self.assertEqual(created["item"]["date"], "2026-11-30")
                self.assertNotEqual(v1, get_finance_version("all"))
        finally:
            for p in patches:
                p.stop()

    # ---------------- T14: 京东物流账单汇总页金额校验 ----------------
    def test_t14_express_bill_summary_reconciliation_mismatch(self):
        patches = self._patch_all()
        try:
            # 构造带「汇总页」+「明细_1」的真实 xlsx：汇总页应付合计 500，明细合计 600 → 差 +100
            wb = Workbook()
            ws_sum = wb.active
            ws_sum.title = "汇总页"
            ws_sum.append(["客户名称", "测试公司"])
            ws_sum.append(["结算日期", "2026-10-01 至 2026-10-31"])
            ws_sum.append(["结算单号", "BR202610000000001"])
            ws_sum.append(["费用科目", "收派服务费"])
            ws_sum.append(["应付合计", 500.00])

            ws_det = wb.create_sheet("明细_1")
            ws_det.append(["运单号", "商品代码", "商品名称", "结算金额"])
            ws_det.append(["JDVA00000000001", "SKU001", "示例土豆", 350.00])
            ws_det.append(["JDVA00000000002", "SKU002", "示例花生", 250.00])
            buf = io.BytesIO()
            wb.save(buf)

            parsed = parse_express_file("jd_bill_202610.xlsx", buf.getvalue())
            self.assertEqual(parsed["meta"]["summary_total"], 500.0)

            with self.central_maker() as cdb:
                b_mis = reconcile_express_rows(
                    cdb, "2026-10", "京东物流", "jd_bill_202610.xlsx",
                    parsed["rows"], "admin",
                    bill_no=parsed["meta"]["bill_no"],
                    bill_type=parsed["meta"]["bill_type"],
                    subject_name=parsed["meta"]["subject_name"],
                    summary_total=parsed["meta"]["summary_total"],
                )
                self.assertEqual(b_mis["total_actual"], 600.0)
                self.assertEqual(b_mis["summary_total"], 500.0)
                self.assertEqual(b_mis["recon_diff"], 100.0)
                self.assertEqual(b_mis["recon_status"], "mismatch")
                cdb.commit()

                # 容差内（差 0.30 <= 0.50）→ matched；无汇总页 → no_summary
                b_ok = reconcile_express_rows(
                    cdb, "2026-10", "京东物流", "jd_ok.xlsx",
                    [{"sku_code": "SKU003", "product_name": "测试", "actual_fee": 200.30}],
                    "admin", bill_no="BR202610000000002", bill_type="storage", summary_total=200.00,
                )
                self.assertEqual(b_ok["recon_status"], "matched")
                self.assertEqual(b_ok["recon_diff"], 0.3)
                cdb.commit()

                b_nosum = reconcile_express_rows(
                    cdb, "2026-10", "京东物流", "jd_nosum.csv",
                    [{"sku_code": "SKU004", "product_name": "测试2", "actual_fee": 80.0}],
                    "admin", bill_no="BR202610000000003", bill_type="storage", summary_total=None,
                )
                self.assertEqual(b_nosum["recon_status"], "no_summary")
                self.assertIsNone(b_nosum["recon_diff"])
                cdb.commit()

                # sku-summary 透出 summary_total / recon_diff / recon_status
                ss = express_sku_summary(month="2026-10", batch_id=0, db=cdb, user=_DummyUser())
                by_no = {b["bill_no"]: b for b in ss["batches"]}
                self.assertEqual(by_no["BR202610000000001"]["recon_status"], "mismatch")
                self.assertEqual(by_no["BR202610000000001"]["recon_diff"], 100.0)
                self.assertEqual(by_no["BR202610000000001"]["summary_total"], 500.0)
                self.assertEqual(by_no["BR202610000000002"]["recon_status"], "matched")
                self.assertEqual(by_no["BR202610000000003"]["recon_status"], "no_summary")

                # 盘点结转触发缓存失效
                v_before = get_finance_version("all")
                close_stock_loss(
                    StockLossCloseIn(month="2026-10", warehouse_key="wh01"),
                    db=cdb,
                    user=_DummyUser(),
                )
                self.assertNotEqual(v_before, get_finance_version("all"))
        finally:
            for p in patches:
                p.stop()

    # ---------------- P1-05: 财务数据体检引擎 ----------------
    def test_finance_health_detects_all_key_anomalies(self):
        with self.wh1_maker() as wh1:
            # 负库存商品（触发 FIN008）
            p_neg = Product(
                code="NEG01", name="黑紫土豆", category="蔬菜", product_type="stock",
                base_unit="斤", default_unit="斤", conversions={"斤": 1},
                stock=-15.0, stock_value=-75.0, is_active=True,
            )
            p_zero = Product(
                code="Z01", name="零成本测试品", category="干货", product_type="order",
                base_unit="单", default_unit="单", conversions={"单": 1},
            )
            wh1.add_all([p_neg, p_zero])
            wh1.flush()

            # 当月已付款非刷单销售行且成本为 0（触发 FIN002 + FIN009）
            ob = Outbound(
                code="CK2026-10-12-001", date="2026-10-12", customer="京东自营",
                total_amount=800.0, total_cogs=0.0, pay_status="paid",
            )
            wh1.add(ob)
            wh1.flush()
            wh1.add(OutboundLine(
                outbound_id=ob.id, product_id=p_zero.id, line_type="sale",
                unit="单", quantity=10, quantity_base=10, unit_price=80.0, amount=800.0, cogs=0.0,
            ))
            # 旧「库存损耗」其他收支（配合 StockLossClosure 触发 FIN011）
            wh1.add(OtherExpense(
                date="2026-10-25", category="库存损耗", amount=320.0, pay_status="paid", ref_type="",
            ))
            wh1.commit()

        patches = self._patch_all()
        try:
            with self.central_maker() as cdb:
                # 仅录入 1 天广告消耗（触发 FIN005）
                cdb.add(AdDailySpend(
                    date="2026-10-01", account_key="main", account_label="主店",
                    channel="jzt", warehouse_key="wh01", spend=50.0,
                ))
                cdb.commit()
                # 物流汇总不平（触发 FIN006）
                reconcile_express_rows(
                    cdb, "2026-10", "京东物流", "bad.xlsx",
                    [{"sku_code": "Z01", "product_name": "零成本测试品", "actual_fee": 300.0}],
                    "admin", bill_no="BR_BAD_01", bill_type="delivery", summary_total=200.0,
                )
                # 盘点损益结转（与 wh1 旧库存损耗重叠 → 触发 FIN011）
                cdb.add(StockLossClosure(
                    month="2026-10", warehouse_key="wh01", gain_value=0.0,
                    loss_value=320.0, net_loss=320.0, status="closed",
                ))
                # 全公司未设估调但分仓有估调（触发 FIN014）
                cdb.add(FinanceMonthAdjust(month="2026-10", warehouse_key="wh01", amount=150.0, remark=""))
                cdb.commit()

            health = compute_finance_health("2026-10", wh="all")
            codes = {it["code"] for it in health["items"]}
            self.assertEqual(health["status"], "critical")
            self.assertLess(health["score"], 50)
            for expected_code in ("FIN002", "FIN005", "FIN006", "FIN008", "FIN009", "FIN011", "FIN014"):
                self.assertIn(expected_code, codes, f"应检出 {expected_code}")
            # 校验每条异常均带前端跳转 action
            for it in health["items"]:
                self.assertIn("page", it["action"])
                self.assertIn("tab", it["action"])
                self.assertEqual(it["action"]["month"], "2026-10")

            # 模拟某个分仓打开异常 → 检出 FIN001 且 meta.completeness.is_complete=False
            def _broken_maker(key: str):
                if key == "wh01":
                    raise RuntimeError("disk I/O error")
                return self.central_maker

            with patch("app.finance.health.get_sessionmaker", side_effect=_broken_maker):
                h_err = compute_finance_health("2026-10", wh="all")
                self.assertIn("FIN001", {it["code"] for it in h_err["items"]})
                self.assertFalse(h_err["meta"]["completeness"]["is_complete"])
        finally:
            for p in patches:
                p.stop()

    # ---------------- P1-04: 应收/应付账龄（含代发应付） ----------------
    def test_aging_analysis_payable_with_dropship_and_receivable(self):
        with self.wh1_maker() as wh1:
            p1 = Product(
                code="P1", name="脱皮玉米", category="干货", product_type="stock",
                base_unit="斤", default_unit="斤", conversions={"斤": 1},
            )
            p_ds = Product(
                code="DS1", name="代发鲜花饼", category="零食", product_type="order",
                base_unit="单", default_unit="单", conversions={"单": 1},
                warehouse_party="云南代发仓",
            )
            wh1.add_all([p1, p_ds])
            wh1.flush()

            # 基准日 2026-10-31：
            # 1) 供应商A 挂账 5 天 (d0_7): 1000 - 部分付款 200 = 800
            wh1.add(Inbound(
                code="RK-01", product_id=p1.id, unit="斤", quantity=100, quantity_base=100,
                unit_price=10.0, total_amount=1000.0, supplier="供应商A",
                date="2026-10-26", pay_status="partial", paid_amount=200.0,
            ))
            # 2) 供应商A 挂账 20 天 (d8_30): 500
            wh1.add(Inbound(
                code="RK-02", product_id=p1.id, unit="斤", quantity=50, quantity_base=50,
                unit_price=10.0, total_amount=500.0, supplier="供应商A",
                date="2026-10-11", pay_status="unpaid",
            ))
            # 3) 代发应付 挂账 45 天 (d31_60): 300
            ob_paid = Outbound(
                code="CK-DS-01", date="2026-09-16", customer="京东店",
                total_amount=500.0, total_cogs=300.0, pay_status="paid",
            )
            # 4) 未收出库应收 挂账 70 天 (d60_plus): 1200 + settle_income 50 = 1250
            ob_unpaid = Outbound(
                code="CK-AR-01", date="2026-08-22", customer="大客户B",
                total_amount=1200.0, settle_income=50.0, total_cogs=700.0, pay_status="unpaid",
            )
            wh1.add_all([ob_paid, ob_unpaid])
            wh1.flush()
            wh1.add(DropshipBill(
                outbound_id=ob_paid.id, outbound_code=ob_paid.code, date="2026-09-16",
                product_id=p_ds.id, product_name="代发鲜花饼", spec="2盒装",
                quantity=10, amount=300.0, pay_status="unpaid",
            ))
            # 5) 未付费用 挂账 65 天 (d60_plus): 150
            wh1.add(OtherExpense(
                date="2026-08-27", category="设备维修", amount=150.0, pay_status="unpaid", ref_type="",
            ))
            wh1.commit()

        patches = self._patch_all()
        try:
            pay = compute_aging_analysis(as_of="2026-10-31", wh="all", direction="payable", include_dropship=True)
            self.assertEqual(pay["days_basis"], "business_date")
            self.assertIn("挂账天数", pay["days_basis_note"])
            self.assertEqual(pay["summary"]["d0_7"], 800.0)
            self.assertEqual(pay["summary"]["d8_30"], 500.0)
            self.assertEqual(pay["summary"]["d31_60"], 300.0)
            self.assertEqual(pay["summary"]["d60_plus"], 150.0)
            self.assertEqual(pay["summary"]["total"], 1750.0)
            self.assertEqual(pay["summary"]["by_kind"]["dropship"], 300.0)

            cp_by_name = {c["counterparty"]: c for c in pay["counterparties"]}
            self.assertEqual(cp_by_name["供应商A"]["total"], 1300.0)
            self.assertEqual(cp_by_name["供应商A"]["d0_7"], 800.0)
            self.assertEqual(cp_by_name["供应商A"]["d8_30"], 500.0)
            self.assertEqual(cp_by_name["云南代发仓"]["d31_60"], 300.0)

            # 不含代发时总应付减少 300
            pay_no_ds = compute_aging_analysis(as_of="2026-10-31", wh="all", direction="payable", include_dropship=False)
            self.assertEqual(pay_no_ds["summary"]["total"], 1450.0)

            # 应收账龄
            rec = compute_aging_analysis(as_of="2026-10-31", wh="all", direction="receivable")
            self.assertEqual(rec["summary"]["d60_plus"], 1250.0)
            self.assertEqual(rec["summary"]["total"], 1250.0)
            self.assertEqual(rec["counterparties"][0]["counterparty"], "大客户B")
        finally:
            for p in patches:
                p.stop()

    # ---------------- P1-02 / P1-03 / P1-08: 趋势、经营总览、多 Sheet Excel 导出与路由 ----------------
    def test_trends_overview_excel_export_and_routes(self):
        # 构造 2026-09 与 2026-10 两月完整数据
        with self.wh1_maker() as wh1:
            p = Product(
                code="SKU100", name="七彩花生", category="干货", product_type="stock",
                base_unit="斤", default_unit="斤", conversions={"斤": 1},
                stock=100.0, stock_value=2500.0, is_active=True,
            )
            wh1.add(p)
            wh1.flush()
            # 2026-09 营收 1000，成本 600
            wh1.add(Outbound(
                code="CK-09-01", date="2026-09-15", customer="自营店",
                total_amount=1000.0, total_cogs=600.0, pay_status="paid",
            ))
            # 2026-10 营收 2000，成本 1100
            wh1.add(Outbound(
                code="CK-10-01", date="2026-10-15", customer="自营店",
                total_amount=2000.0, total_cogs=1100.0, pay_status="paid",
            ))
            # 未付入库 400（用于应付账龄 Sheet）
            wh1.add(Inbound(
                code="RK-10-01", product_id=p.id, unit="斤", quantity=20, quantity_base=20,
                unit_price=20.0, total_amount=400.0, supplier="花生基地",
                date="2026-10-20", pay_status="unpaid",
            ))
            # 未收入仓 300（用于应收账龄 Sheet）
            wh1.add(WarehouseIn(
                code="RC-10-01", product_name="七彩花生袋装", center="北京TC",
                quantity=10, amount=300.0, cogs=150.0, date="2026-10-25", pay_status="unpaid",
            ))
            wh1.commit()

        patches = self._patch_all()
        try:
            with self.central_maker() as cdb:
                for payload in (
                    # 2026-09: 货款 500, 物流(ledger) 80, 人工 50, 房租待摊 600(09~10, 每月300)
                    LedgerEntryIn(date="2026-09-10", nature="goods_purchase", category="采货货款", amount=500.0, scope_type="warehouse", warehouse_key="wh01"),
                    LedgerEntryIn(date="2026-09-30", nature="express_settle", category="京东快递", amount=80.0, scope_type="hq", warehouse_key="hq", settle_month="2026-09"),
                    LedgerEntryIn(date="2026-09-28", nature="labor_settle", category="打包工资", amount=50.0, scope_type="warehouse", warehouse_key="wh01", settle_month="2026-09"),
                    LedgerEntryIn(date="2026-09-01", nature="amortize", category="仓库房租", amount=600.0, scope_type="warehouse", warehouse_key="wh01", amort_start_month="2026-09", amort_end_month="2026-10"),
                    # 2026-10: 货款 800, 人工 100, 期间费用 50, 残次变现 40
                    LedgerEntryIn(date="2026-10-10", nature="goods_purchase", category="采货货款", amount=800.0, scope_type="warehouse", warehouse_key="wh01"),
                    LedgerEntryIn(date="2026-10-28", nature="labor_settle", category="打包工资", amount=100.0, scope_type="warehouse", warehouse_key="wh01", settle_month="2026-10"),
                    LedgerEntryIn(date="2026-10-20", nature="period_expense", category="水电费", amount=50.0, scope_type="hq", warehouse_key="hq"),
                    LedgerEntryIn(date="2026-10-22", direction="income", nature="defect_recovery", category="残次品变现", amount=40.0, scope_type="warehouse", warehouse_key="wh01"),
                ):
                    create_ledger_entry_row(cdb, payload, "boss")

                # 2026-10 广告消耗 90（2026-09 为 0 → 验证上期为 0 时 growth_rate=None）
                cdb.add(AdDailySpend(
                    date="2026-10-15", account_key="main", account_label="主店",
                    channel="jzt", warehouse_key="wh01", spend=90.0,
                ))
                cdb.commit()
                # 2026-10 京东物流账单 120
                reconcile_express_rows(
                    cdb, "2026-10", "京东物流", "jd_oct.xlsx",
                    [{"sku_code": "SKU100", "product_name": "七彩花生", "actual_fee": 120.0}],
                    "admin", bill_no="BR_OCT_OK", bill_type="delivery", summary_total=120.0,
                )
                cdb.commit()

            # 1) 趋势校验
            tr = compute_finance_trends(end_month="2026-10", months=6, wh="all")
            self.assertEqual(len(tr["series"]), 6)
            by_m = {x["month"]: x for x in tr["series"]}
            # 2026-09: 1000 - 500 - 80 - 50 - 300(amort) = 70.0
            self.assertEqual(by_m["2026-09"]["revenue"], 1000.0)
            self.assertEqual(by_m["2026-09"]["management_profit"], 70.0)
            # 2026-10: 2000 + 40 - 800 - 120 - 100 - 90 - (50+300) = 580.0
            self.assertEqual(by_m["2026-10"]["revenue"], 2000.0)
            self.assertEqual(by_m["2026-10"]["operating_gross_profit"], 900.0)
            self.assertEqual(by_m["2026-10"]["operating_expense"], 350.0)
            self.assertEqual(by_m["2026-10"]["management_profit"], 580.0)
            self.assertEqual(by_m["2026-10"]["management_margin"], 29.0)
            # 经营核算净利：毛利 900 - 广告 90 - 期间与摊销 350 + 有效残次 40 - 人工差(100-0) - 物流差(120-0) = 280.0
            self.assertEqual(by_m["2026-10"]["operating_net_profit"], 280.0)
            self.assertEqual(by_m["2026-10"]["operating_margin"], 14.0)
            self.assertEqual(by_m["2026-10"]["margin"], 14.0)

            # 2) 经营总览校验
            ov = compute_executive_overview(month="2026-10", wh="all")
            self.assertEqual(ov["kpis"]["revenue"]["current"], 2000.0)
            self.assertEqual(ov["kpis"]["revenue"]["previous"], 1000.0)
            self.assertEqual(ov["kpis"]["revenue"]["delta"], 1000.0)
            self.assertEqual(ov["kpis"]["revenue"]["growth_rate"], 100.0)
            # 上期广告消耗为 0 → 环比增长率必须为 None
            self.assertIsNone(ov["kpis"]["ad_spend"]["growth_rate"])
            self.assertEqual(ov["kpis"]["payables_total"]["current"], 400.0)
            self.assertEqual(ov["kpis"]["receivables_total"]["current"], 300.0)
            self.assertEqual(ov["kpis"]["inventory_value"]["current"], 2500.0)
            self.assertTrue(len(ov["warehouse_contributions"]) >= 2)
            self.assertEqual(len(ov["trend"]), 6)
            self.assertIn("completeness", ov["meta"])

            # 3) Excel 多 Sheet 导出校验
            xlsx_bytes, filename = build_finance_workbook_bytes("2026-10", wh="all")
            self.assertTrue(filename.endswith(".xlsx"))
            self.assertGreater(len(xlsx_bytes), 2000)

            wb = load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
            expected_sheets = [
                "01_经营总览",
                "02_月度管理利润表",
                "03_分仓经营贡献",
                "04_应付账龄明细",
                "05_应收账龄明细",
                "06_财务体检清单",
            ]
            self.assertEqual(wb.sheetnames, expected_sheets)
            # 验证 Sheet 1 KPI 单元格为合法数值（非字符串）
            ws1 = wb["01_经营总览"]
            self.assertEqual(ws1["A2"].value, "主营业务收入")
            self.assertIsInstance(ws1["B2"].value, (int, float))
            self.assertEqual(ws1["B2"].value, 2000.0)
            # 验证 Sheet 2 利润表数值与合计一致
            ws2 = wb["02_月度管理利润表"]
            pl_map = {ws2.cell(r, 1).value: ws2.cell(r, 2).value for r in range(2, ws2.max_row + 1)}
            self.assertEqual(pl_map["一、营业收入"], 2000.0)
            self.assertEqual(pl_map["二、经营核算净利（总览主口径）"], 280.0)
            self.assertEqual(pl_map["附：管理账实付结余（解耦核对口径）"], 580.0)
            # 验证 Sheet 3 包含合计公式
            ws3 = wb["03_分仓经营贡献"]
            self.assertEqual(ws3.cell(ws3.max_row, 1).value, "合计")
            self.assertTrue(str(ws3.cell(ws3.max_row, 2).value).startswith("=SUM("))
            # 验证 Sheet 4 / 5 账龄有数据且数值合法
            ws4 = wb["04_应付账龄明细"]
            self.assertEqual(ws4["A2"].value, "花生基地")
            self.assertEqual(ws4["G2"].value, 400.0)
            ws5 = wb["05_应收账龄明细"]
            self.assertEqual(ws5["A2"].value, "北京TC")
            self.assertEqual(ws5["G2"].value, 300.0)
            wb.close()

            # 4) 路由层校验
            r_ov = report_overview(month="2026-10", wh="all", user=_DummyUser())
            self.assertEqual(r_ov["kpis"]["management_profit"]["current"], 580.0)
            r_hl = report_health(month="2026-10", wh="all", user=_DummyUser())
            self.assertIn("score", r_hl)
            r_ag = report_aging(as_of="2026-10-31", wh="all", direction="payable", include_dropship=1, user=_DummyUser())
            self.assertEqual(r_ag["summary"]["total"], 400.0)
            r_tr = report_trends(month="2026-10", months=3, wh="all", user=_DummyUser())
            self.assertEqual(len(r_tr["series"]), 3)
            resp = report_export_xlsx(month="2026-10", wh="all", user=_DummyUser())
            self.assertIn("UTF-8''", resp.headers.get("content-disposition", ""))

            with self.assertRaises(HTTPException):
                report_overview(month="2026-13", wh="all", user=_DummyUser())
            with self.assertRaises(HTTPException):
                report_aging(as_of="2026-10-31", wh="all", direction="invalid", user=_DummyUser())
        finally:
            for p in patches:
                p.stop()


if __name__ == "__main__":
    unittest.main()
