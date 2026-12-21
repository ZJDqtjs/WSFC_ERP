"""Phase 1~4 轻量管理账、快递 SKU 回冲、本地广告与 AI 防重护栏综合单元测试。"""
import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base
from app.ledger_ai import normalize_and_guard_ledger_items, quick_rule_parse_ledger_text
from app.models import (
    AdAccountConfig,
    AdDailySpend,
    AdWalletSnapshot,
    FinanceMonthAdjust,
    LedgerEntry,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    StockLossClosure,
    StockMovement,
    WarehouseIn,
    WarehouseProduct,
)
from app.routers.ad_local import local_ad_spend_for_range, local_wallet_balances_as_of
from app.routers.express_reconcile import (
    _parse_express_table,
    express_reconciliation_for_month,
    reconcile_express_rows,
)
from app.routers.ledger import (
    FinanceMonthAdjustIn,
    LedgerEntryIn,
    _classify_legacy_other_expense,
    amortization_schedule,
    amortized_amount_in_range,
    create_ledger_entry_row,
    get_finance_month_adjust,
    save_finance_month_adjust,
)
from app.routers.report import compute_management_profit_statement


def _make_memory_sessionmaker():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False)


class TestFinanceRedesign(unittest.TestCase):
    def setUp(self):
        self.central_maker = _make_memory_sessionmaker()
        self.wh1_maker = _make_memory_sessionmaker()
        self.wh2_maker = _make_memory_sessionmaker()
        self.warehouses = [
            {"key": "aosidi", "name": "一号干货仓"},
            {"key": "wh01", "name": "二号蔬菜仓"},
        ]

    def _maker_for(self, key: str):
        if key == "aosidi":
            return self.central_maker
        if key == "wh01":
            return self.wh1_maker
        return self.wh2_maker

    def _patch_whs(self):
        return (
            patch("app.routers.ledger.get_warehouses", return_value=self.warehouses),
            patch("app.routers.ledger.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.routers.ledger.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.ledger.current_warehouse_name", side_effect=lambda k: {"aosidi": "一号干货仓", "wh01": "二号蔬菜仓"}.get(k, k)),
            patch("app.routers.express_reconcile.get_warehouses", return_value=self.warehouses),
            patch("app.routers.express_reconcile.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.routers.express_reconcile.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.express_reconcile.current_warehouse_name", side_effect=lambda k: {"aosidi": "一号干货仓", "wh01": "二号蔬菜仓"}.get(k, k)),
            patch("app.routers.report.get_warehouses", return_value=self.warehouses),
            patch("app.routers.report.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.report.current_warehouse_name", side_effect=lambda k: {"aosidi": "一号干货仓", "wh01": "二号蔬菜仓"}.get(k, k)),
            patch("app.ledger_ai.get_warehouses", return_value=self.warehouses),
            patch("app.ledger_ai.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.ledger_ai.current_warehouse_name", side_effect=lambda k: {"aosidi": "一号干货仓", "wh01": "二号蔬菜仓"}.get(k, k)),
        )

    # ---------------- Phase 1: 跨期摊销 & 历史数据智能分类 ----------------
    def test_amortization_exact_sum_and_range(self):
        sched = amortization_schedule(1000.0, "2026-09", "2026-11")
        self.assertEqual(len(sched), 3)
        self.assertEqual([r["amount"] for r in sched], [333.33, 333.33, 333.34])
        self.assertAlmostEqual(sum(r["amount"] for r in sched), 1000.0, places=2)

        e = LedgerEntry(
            date="2026-09-15", direction="expense", nature="amortize",
            category="房租", amount=1000.0, amort_start_month="2026-09", amort_end_month="2026-11",
        )
        self.assertEqual(amortized_amount_in_range(e, "2026-09-01", "2026-09-30"), 333.33)
        self.assertEqual(amortized_amount_in_range(e, "2026-11-01", "2026-11-30"), 333.34)
        self.assertEqual(amortized_amount_in_range(e, "2026-12-01", "2026-12-31"), 0.0)

    def test_legacy_other_expense_classifier_real_cases(self):
        # 1) 仓库房租 14150（6个月房租+1个月押金+水电费150）→ 精确拆成 3 条且总和=14150
        oe_rent = OtherExpense(
            id=1, date="2026-09-15", category="仓库房租", amount=14150.0,
            remark="6个月房租+1个月押金+水电费150", pay_status="paid",
        )
        items = _classify_legacy_other_expense("aosidi", oe_rent)
        self.assertEqual(len(items), 3)
        self.assertAlmostEqual(sum(x["amount"] for x in items), 14150.0, places=2)
        by_nat = {x["nature"]: x for x in items}
        self.assertEqual(by_nat["amortize"]["amount"], 12000.0)
        self.assertEqual(by_nat["amortize"]["amort_start_month"], "2026-09")
        self.assertEqual(by_nat["amortize"]["amort_end_month"], "2027-02")
        self.assertEqual(by_nat["asset_transfer"]["amount"], 2000.0)
        self.assertEqual(by_nat["period_expense"]["amount"], 150.0)

        # 2) 广告费充值 → asset_transfer (hq)
        oe_ad = OtherExpense(id=2, date="2026-11-27", category="广告费充值", amount=20000.0, remark="")
        ad_items = _classify_legacy_other_expense("wh01", oe_ad)
        self.assertEqual(ad_items[0]["nature"], "asset_transfer")
        self.assertEqual(ad_items[0]["warehouse_key"], "hq")

        # 3) 9月快递费 88000 → express_settle (hq, 2026-09)
        oe_exp = OtherExpense(id=3, date="2026-09-30", category="9月快递费", amount=88000.0, remark="")
        exp_items = _classify_legacy_other_expense("wh01", oe_exp)
        self.assertEqual(exp_items[0]["nature"], "express_settle")
        self.assertEqual(exp_items[0]["settle_month"], "2026-09")
        self.assertEqual(exp_items[0]["warehouse_key"], "hq")

        # 4) 源头直发工资 → labor_settle (wh01)
        oe_lab = OtherExpense(id=4, date="2026-10-31", category="源头直发工资", amount=6500.0, remark="")
        lab_items = _classify_legacy_other_expense("wh01", oe_lab)
        self.assertEqual(lab_items[0]["nature"], "labor_settle")
        self.assertEqual(lab_items[0]["warehouse_key"], "wh01")

        # 5) 历史负数收入（次品土豆 -1000）→ defect_recovery（正数 income，免重量单价）
        oe_def = OtherExpense(id=5, date="2026-10-28", category="土豆", amount=-1000.0, remark="")
        def_items = _classify_legacy_other_expense("wh01", oe_def)
        self.assertEqual(def_items[0]["nature"], "defect_recovery")
        self.assertEqual(def_items[0]["direction"], "income")
        self.assertEqual(def_items[0]["amount"], 1000.0)
        self.assertEqual(def_items[0]["ref_product_name"], "土豆")

        # 6) 跨月仓库房租（10.21到12月20日）→ amortize
        oe_nf = OtherExpense(id=6, date="2026-10-31", category="仓库房租", amount=6000.0, remark="10.21到12月20日仓库房租")
        nf_items = _classify_legacy_other_expense("wh01", oe_nf)
        self.assertEqual(nf_items[0]["nature"], "amortize")
        self.assertEqual(nf_items[0]["amort_start_month"], "2026-11")
        self.assertEqual(nf_items[0]["amort_end_month"], "2026-12")

    # ---------------- Phase 2 + 3 + 1 联动：快递 SKU 回冲 + 人工调差 + 盘点结转 + 本地广告 + 利润表 ----------------
    def test_end_to_end_profit_statement_no_double_counting(self):
        # 在 wh01 造出库单（含商品成本、自动快递 ¥3.6、自动打包人工 ¥2.0）及盘点损耗 ¥2000
        with self.wh1_maker() as wh1:
            p_sale = Product(
                code="1008899", name="牛奶芋头5斤", category="蔬菜", product_type="order",
                base_unit="单", default_unit="单", conversions={"单": 1},
            )
            p_exp = Product(
                code="", name="快递费(自动)", category="快递", product_type="stock",
                base_unit="单", default_unit="单", conversions={"单": 1},
            )
            p_lab = Product(
                code="", name="牛奶芋头打包", category="人工", product_type="stock",
                base_unit="单", default_unit="单", conversions={"单": 1},
            )
            wh1.add_all([p_sale, p_exp, p_lab])
            wh1.flush()

            ob = Outbound(
                code="CK2026-10-10-001", date="2026-10-10", customer="示例自营店",
                remark="聚水潭导入 单1000001 京东快递JDVA00000000001",
                total_amount=100.0, total_cogs=55.6, total_fee=0.0, pay_status="paid",
            )
            wh1.add(ob)
            wh1.flush()
            wh1.add_all([
                OutboundLine(
                    outbound_id=ob.id, product_id=p_sale.id, line_type="sale",
                    unit="单", quantity=1, quantity_base=1, unit_price=100.0, amount=100.0, cogs=50.0,
                ),
                OutboundLine(
                    outbound_id=ob.id, product_id=p_exp.id, line_type="pack",
                    unit="单", quantity=1, quantity_base=1, cogs=3.6,
                ),
                OutboundLine(
                    outbound_id=ob.id, product_id=p_lab.id, line_type="pack",
                    unit="单", quantity=1, quantity_base=1, cogs=2.0, is_labor=True,
                ),
            ])
            # 盘点盘亏 2000 元
            wh1.add(StockMovement(
                product_id=p_sale.id, move_type="adjust", ref_type="manual",
                quantity_base=-200, amount=2000.0, date="2026-10-31", remark="月底盘亏",
            ))
            wh1.commit()

        # 构造京东快递月结账单 CSV（运单号命中 + 一条未匹配保价费）
        csv_bytes = (
            "运单号,SKU,商品名称,实付运费\n"
            "JDVA00000000001,1008899,示例蔬菜5斤,5.00\n"
            "JDVA99999999999,,退件拦截费,10.00\n"
        ).encode("utf-8")
        parsed_rows = _parse_express_table("jd_202610.csv", csv_bytes)
        self.assertEqual(len(parsed_rows), 2)

        patches = self._patch_whs()
        for p in patches:
            p.start()
        try:
            with self.central_maker() as cdb:
                # 1) 导入京东快递月结账单回冲：总实付 15.0，系统预估 3.6 → 净调差 +11.4
                batch = reconcile_express_rows(cdb, "2026-10", "京东快递", "jd_202610.csv", parsed_rows, "admin")
                self.assertEqual(batch["total_actual"], 15.0)
                self.assertEqual(batch["matched_actual"], 5.0)
                self.assertEqual(batch["unmatched_actual"], 10.0)
                self.assertEqual(batch["system_estimated"], 3.6)
                self.assertEqual(batch["diff_amount"], 11.4)

                # 2) 中央台账写入：
                #    - 打包工资实发 3.0（系统预估 2.0 → 调差 +1.0，不重复扣 3.0！）
                #    - 残次品变现收入 400.0（与盘亏 2000 对冲 → 净损耗 -1600）
                #    - 广告费充值 20000.0（资产划转，绝不扣利润！）
                #    - 总部期间费用 100.0 + 跨期房租 6000（6个月：2026-10~2027-03，本月摊 1000.0）
                for payload in (
                    LedgerEntryIn(date="2026-10-31", nature="labor_settle", category="打包工资", amount=3.0, scope_type="warehouse", warehouse_key="wh01", settle_month="2026-10"),
                    LedgerEntryIn(date="2026-10-28", nature="defect_recovery", category="残次品变现", amount=400.0, scope_type="warehouse", warehouse_key="wh01", ref_product_name="牛奶芋头"),
                    LedgerEntryIn(date="2026-10-15", nature="asset_transfer", category="广告费充值", amount=20000.0, scope_type="hq", warehouse_key="hq"),
                    LedgerEntryIn(date="2026-10-20", nature="period_expense", category="财务代理费", amount=100.0, scope_type="hq", warehouse_key="hq"),
                    LedgerEntryIn(date="2026-10-01", nature="amortize", category="仓库房租", amount=6000.0, scope_type="warehouse", warehouse_key="wh01", amort_start_month="2026-10", amort_end_month="2027-03"),
                ):
                    create_ledger_entry_row(cdb, payload, "boss")

                # 3) 盘点损益结转（净亏 2000）
                cdb.add(StockLossClosure(month="2026-10", warehouse_key="wh01", gain_value=0.0, loss_value=2000.0, net_loss=2000.0, status="closed"))

                # 4) 本地广告日表（京准通 12.0 + 线下推广 8.0 = 20.0）
                cdb.add_all([
                    AdAccountConfig(account_key="main", label="主店", platform="jd", warehouse_key="wh01"),
                    AdDailySpend(date="2026-10-10", account_key="main", account_label="主店", channel="jzt", warehouse_key="wh01", spend=12.0),
                    AdDailySpend(date="2026-10-12", account_key="offline", account_label="线下推广", channel="offline", warehouse_key="hq", spend=8.0),
                    AdWalletSnapshot(date="2026-10-31", account_key="main", account_label="主店", warehouse_key="wh01", balance=19988.0),
                ])
                cdb.commit()

                # 校验本地广告聚合 & 余额快照
                ad_sum = local_ad_spend_for_range(cdb, "2026-10-01", "2026-10-31")
                self.assertEqual(ad_sum["total"], 20.0)
                wbal = local_wallet_balances_as_of(cdb, "2026-10-31")
                self.assertEqual(wbal["total_balance"], 19988.0)

                # 校验全公司合并月度管理利润表：
                # 收入 100 - 成本 55.6 = 预估毛利 44.4
                # 估实调差：人工差 +1.0，快递差 +11.4 → 调整后毛利 = 44.4 - 1.0 - 11.4 = 32.0
                # 库存净损耗：残次品 +400 - 盘亏 2000 = -1600.0
                # 广告消耗：-20.0（20000 充值绝不扣减！）
                # 期间费用：-100.0（总部），本月摊销：-1000.0（6000/6）
                # 真实净利 = 32.0 - 1600.0 - 20.0 - 100.0 - 1000.0 = -2688.0
                stmt = compute_management_profit_statement(
                    cdb, None, "all", "2026-10-01", "2026-10-31", include_ads=True, mode="reconciled"
                )
                self.assertEqual(stmt["mode"], "reconciled")
                self.assertEqual(stmt["operating"]["gross_profit_estimated"], 44.4)
                self.assertEqual(stmt["reconciliations"]["labor_diff"], 1.0)
                self.assertEqual(stmt["reconciliations"]["express_diff"], 11.4)
                self.assertEqual(stmt["reconciliations"]["gross_profit_adjusted"], 32.0)
                self.assertEqual(stmt["inventory_loss"]["stock_net_impact"], -1600.0)
                self.assertEqual(stmt["ads"]["spend_total"], 20.0)
                self.assertEqual(stmt["expenses"]["period_total"], 100.0)
                self.assertEqual(stmt["expenses"]["amortized_total"], 1000.0)
                self.assertEqual(stmt["excluded_memo"]["asset_transfer_total"], 20000.0)
                self.assertEqual(stmt["net_profit"], -2688.0)
        finally:
            for p in patches:
                p.stop()

    # ---------------- Phase 4: AI 随手记防重护栏与金额守恒 ----------------
    def test_ai_ledger_guardrails_and_conservation(self):
        patches = self._patch_whs()
        for p in patches:
            p.start()
        try:
            with self.central_maker() as cdb:
                # 场景 A：LLM 错把广告费充值、9月快递费标成 period_expense → 确定性护栏强纠偏
                res = normalize_and_guard_ledger_items(
                    [
                        {"date": "2026-10-15", "nature": "period_expense", "category": "广告费充值", "amount": 20000.0},
                        {"date": "2026-09-30", "nature": "period_expense", "category": "9月快递费", "amount": 88000.0},
                        {"date": "2026-10-28", "direction": "income", "nature": "defect_recovery", "category": "残次品变现", "amount": 1000.0, "ref_product_name": "示例土豆"},
                    ],
                    default_wh_key="wh01",
                    central_db=cdb,
                )
                self.assertEqual(res["items"][0]["nature"], "asset_transfer")
                self.assertEqual(res["items"][0]["warehouse_key"], "hq")
                self.assertEqual(res["items"][1]["nature"], "express_settle")
                self.assertEqual(res["items"][1]["settle_month"], "2026-09")
                self.assertEqual(res["items"][2]["nature"], "defect_recovery")
                self.assertEqual(res["items"][2]["direction"], "income")

                # 场景 B：规则引擎直接解析复合房租+押金+水电，且金额守恒
                raw = quick_rule_parse_ledger_text("今天付了仓库房租14150元，含6个月房租+1个月押金+水电费150", "2026-09-15", "aosidi")
                guarded = normalize_and_guard_ledger_items(raw, source_text="今天付了仓库房租14150元，含6个月房租+1个月押金+水电费150", expected_total=14150.0, central_db=cdb)
                self.assertTrue(guarded["amount_balanced"])
                self.assertEqual(len(guarded["items"]), 3)
                self.assertAlmostEqual(guarded["total_amount"], 14150.0, places=2)

                # 场景 C：拆单总金额不等于原始总金额 → 触发红牌金额守恒预警
                bad = normalize_and_guard_ledger_items(
                    [{"date": "2026-10-01", "nature": "period_expense", "category": "水电费", "amount": 100.0}],
                    expected_total=500.0,
                    central_db=cdb,
                )
                self.assertFalse(bad["amount_balanced"])
                self.assertEqual(bad["items"][0]["confidence"], "red")
        finally:
            for p in patches:
                p.stop()

    def test_jd_multi_bill_coexistence_and_purchase_no_match(self):
        """验证同月多份京东物流账单（收派+入仓冷链TC+TC仓储）按结算单号并存、幂等重导及采购单号100%回冲。"""
        with self.wh1_maker() as wh1:
            wp = WarehouseProduct(name="脱皮玉米粒", sku="100112233", purchase_price=20.0, freight=1.0)
            wh1.add(wp)
            wh1.flush()
            wh1.add(WarehouseIn(
                code="RC2026-11-01-001", product_id=wp.id, product_name="脱皮玉米粒",
                purchase_no="160000000000001", quantity=100, amount=2000.0,
                freight=1.0, freight_total=100.0, freight_source="actual", date="2026-11-01", pay_status="paid",
            ))
            wh1.commit()

        patches = self._patch_whs()
        for p in patches:
            p.start()
        try:
            with self.central_maker() as cdb:
                # 1) 入仓冷链TC账单（同一采购单3行子费用：装卸+保价+转运费 = 100.0，与入仓 freight_total=100.0 刚好差额 0！）
                b1 = reconcile_express_rows(
                    cdb, "2026-11", "京东物流", "冷链TC.xlsx",
                    [
                        {"purchase_no": "160000000000001", "waybill_no": "JDV000000000001", "fee_type": "冷链TC装卸费", "actual_fee": 2.5},
                        {"purchase_no": "160000000000001", "waybill_no": "JDV000000000001", "fee_type": "冷链TC保价", "actual_fee": 15.0},
                        {"purchase_no": "160000000000001", "waybill_no": "JDV000000000001", "fee_type": "冷链TC转运费", "actual_fee": 82.5},
                    ],
                    "admin", bill_no="BR_TC_001", bill_type="transfer", subject_name="运输转运费-冷链TC",
                )
                self.assertEqual(b1["match_rate"], 100.0)
                self.assertEqual(b1["total_actual"], 100.0)
                self.assertEqual(b1["system_estimated"], 100.0)
                self.assertEqual(b1["diff_amount"], 0.0)
                cdb.commit()

                # 2) 同月再导入仓储服务费账单（不同 bill_no → 并存不覆盖！）
                b2 = reconcile_express_rows(
                    cdb, "2026-11", "京东物流", "仓储费.xlsx",
                    [{"sku_code": "100112233", "product_name": "脱皮玉米粒", "fee_type": "TC集货仓存储费", "actual_fee": 221.82}],
                    "admin", bill_no="BR_ST_002", bill_type="storage", subject_name="仓储服务费-通用",
                )
                self.assertEqual(b2["total_actual"], 221.82)
                self.assertEqual(b2["diff_amount"], 221.82)
                cdb.commit()

                # 3) 重导同 bill_no 的仓储账单 → 幂等覆盖，仍保持 2 份 active 账单
                reconcile_express_rows(
                    cdb, "2026-11", "京东物流", "仓储费.xlsx",
                    [{"sku_code": "100112233", "product_name": "脱皮玉米粒", "fee_type": "TC集货仓存储费", "actual_fee": 221.82}],
                    "admin", bill_no="BR_ST_002", bill_type="storage", subject_name="仓储服务费-通用",
                )
                cdb.commit()

                ms = express_reconciliation_for_month(cdb, "2026-11")
                self.assertEqual(ms["batch_count"], 2)
                self.assertEqual(ms["actual_express"], 321.82)
                self.assertEqual(ms["system_estimated"], 100.0)
                self.assertEqual(ms["diff_amount"], 221.82)
        finally:
            for p in patches:
                p.stop()

    # ---------------- Decoupled Finance (Option ①) Tests ----------------
    def test_decoupled_profit_statement_end_to_end(self):
        # 在 wh01 造出库单（收入 1000，故意设很高的假 FIFO/BOM 成本 800）+ 盘点亏损 5000，
        # 验证默认 mode="decoupled" 完全不受库存/FIFO/盘点结转干扰。
        with self.wh1_maker() as wh1:
            p_sale = Product(
                code="2001001", name="示例蔬菜礼盒", category="蔬菜", product_type="order",
                base_unit="单", default_unit="单", conversions={"单": 1},
            )
            p_exp = Product(
                code="", name="快递费(自动)", category="快递", product_type="stock",
                base_unit="单", default_unit="单", conversions={"单": 1},
            )
            p_lab = Product(
                code="", name="礼盒打包", category="人工", product_type="stock",
                base_unit="单", default_unit="单", conversions={"单": 1},
            )
            p_mat = Product(
                code="", name="邮政6号箱", category="包材", product_type="stock",
                base_unit="个", default_unit="个", conversions={"个": 1},
            )
            wh1.add_all([p_sale, p_exp, p_lab, p_mat])
            wh1.flush()

            ob = Outbound(
                code="CK2026-10-15-001", date="2026-10-15", customer="测试店",
                remark="JDVA20000000001",
                total_amount=1000.0, total_cogs=800.0, total_fee=0.0, pay_status="paid",
            )
            wh1.add(ob)
            wh1.flush()
            wh1.add_all([
                OutboundLine(outbound_id=ob.id, product_id=p_sale.id, line_type="sale", unit="单", quantity=10, quantity_base=10, unit_price=100.0, amount=1000.0, cogs=650.0),
                OutboundLine(outbound_id=ob.id, product_id=p_mat.id, line_type="pack", unit="个", quantity=10, quantity_base=10, cogs=50.0),
                OutboundLine(outbound_id=ob.id, product_id=p_exp.id, line_type="pack", unit="单", quantity=10, quantity_base=10, cogs=60.0),
                OutboundLine(outbound_id=ob.id, product_id=p_lab.id, line_type="pack", unit="单", quantity=10, quantity_base=10, cogs=40.0, is_labor=True),
            ])
            wh1.commit()

        patches = self._patch_whs()
        for p in patches:
            p.start()
        try:
            class _User:
                name = "boss"

            with self.central_maker() as cdb:
                # 1) 录入 2026-10 台账：货款 300 + 包材 40 = 340；分仓工资 50 + 总部工资 25 = 75；
                #    残次变现 +80；期间费用 30；待摊房租 600(6个月 -> 本月摊 100)；
                #    广告充值 10000（asset_transfer 不进利润）；同月 express_settle 999（有京东账单时必须自动跳过防重！）
                for payload in (
                    LedgerEntryIn(date="2026-10-05", nature="goods_purchase", category="采货货款", amount=300.0, scope_type="warehouse", warehouse_key="wh01"),
                    LedgerEntryIn(date="2026-10-08", nature="goods_purchase", category="包材采购", amount=40.0, scope_type="warehouse", warehouse_key="wh01"),
                    LedgerEntryIn(date="2026-10-28", nature="labor_settle", category="打包月结工资", amount=50.0, scope_type="warehouse", warehouse_key="wh01", settle_month="2026-10"),
                    LedgerEntryIn(date="2026-10-28", nature="labor_settle", category="总部/运营工资", amount=25.0, scope_type="hq", warehouse_key="hq", settle_month="2026-10"),
                    LedgerEntryIn(date="2026-10-25", nature="defect_recovery", category="残次品变现", amount=80.0, scope_type="warehouse", warehouse_key="wh01", ref_product_name="土豆"),
                    LedgerEntryIn(date="2026-10-20", nature="period_expense", category="财务代理费", amount=30.0, scope_type="hq", warehouse_key="hq"),
                    LedgerEntryIn(date="2026-10-01", nature="amortize", category="仓库房租", amount=600.0, scope_type="warehouse", warehouse_key="wh01", amort_start_month="2026-10", amort_end_month="2027-03"),
                    LedgerEntryIn(date="2026-10-12", nature="asset_transfer", category="广告费充值", amount=10000.0, scope_type="hq", warehouse_key="hq"),
                    LedgerEntryIn(date="2026-10-30", nature="express_settle", category="京东快递月结", amount=999.0, scope_type="hq", warehouse_key="hq", settle_month="2026-10"),
                    # 2026-11 没有京东账单，验证回退到 ledger express_settle
                    LedgerEntryIn(date="2026-11-30", nature="express_settle", category="京东快递月结", amount=120.0, scope_type="hq", warehouse_key="hq", settle_month="2026-11"),
                ):
                    create_ledger_entry_row(cdb, payload, "boss")

                # 故意写入一条 2026-10 盘点损益结转 5000，验证解耦模式下绝不扣减！
                cdb.add(StockLossClosure(month="2026-10", warehouse_key="wh01", gain_value=0.0, loss_value=5000.0, net_loss=5000.0, status="closed"))
                # 本地广告消耗 45
                cdb.add(AdDailySpend(date="2026-10-15", account_key="main", account_label="主店", channel="jzt", warehouse_key="wh01", spend=45.0))
                cdb.commit()
                # 导入 2026-10 京东账单（实付合计 70.0，覆盖同月 express_settle 999.0）
                reconcile_express_rows(
                    cdb, "2026-10", "京东快递", "jd_oct.csv",
                    [{"waybill_no": "JDVA20000000001", "sku_code": "2001001", "product_name": "示例蔬菜礼盒", "actual_fee": 70.0}],
                    "admin", bill_no="BR_OCT_001", bill_type="delivery", subject_name="收派服务费",
                )
                cdb.commit()

                # 可选月度存货人工估调：保存 +60.0，并校验 GET/upsert
                saved_adj = save_finance_month_adjust(
                    FinanceMonthAdjustIn(month="2026-10", warehouse_key="all", amount=60.0, remark="月底囤纸箱"),
                    db=cdb, user=_User(),
                )
                self.assertEqual(saved_adj["amount"], 60.0)
                got_adj = get_finance_month_adjust(month="2026-10", warehouse_key="all", db=cdb, user=_User())
                self.assertEqual(got_adj["remark"], "月底囤纸箱")

                # 校验默认 mode="decoupled"：
                # 1000(收入) + 80(残次) - 340(货款包材) - 70(京东账单，跳过999!) - 75(分仓50+总部25)
                # - 45(广告) - 30(期间) - 100(待摊) + 60(存货估调) = 480.0
                stmt = compute_management_profit_statement(cdb, None, "all", "2026-10-01", "2026-10-31", include_ads=True)
                self.assertEqual(stmt["mode"], "decoupled")
                fin = stmt["finance"]
                self.assertEqual(fin["goods_purchase_total"], 340.0)
                self.assertEqual(fin["logistics_source"], "express_bill")
                self.assertEqual(fin["logistics_actual"], 70.0)
                self.assertEqual(len(fin["logistics_overlap_memo"]), 1)
                self.assertEqual(fin["logistics_overlap_memo"][0]["skipped_ledger_amount"], 999.0)
                self.assertEqual(fin["labor_actual"], 75.0)
                self.assertEqual(fin["inventory_adjust"], 60.0)
                self.assertEqual(fin["net_profit"], 480.0)
                self.assertEqual(stmt["net_profit"], 480.0)
                self.assertEqual(stmt["excluded_memo"]["asset_transfer_total"], 10000.0)

                # 双轨镜像核对恒等式
                cmp = stmt["comparison"]
                self.assertAlmostEqual(
                    cmp["gap_vs_operating"],
                    round(cmp["goods_gap"] + cmp["logistics_gap"] + cmp["labor_gap"] + cmp["other_pack_cogs"], 2),
                    places=2,
                )

                # 校验 2026-11（无京东账单）自动回退到台账 express_settle=120.0
                stmt_nov = compute_management_profit_statement(cdb, None, "all", "2026-11-01", "2026-11-30", include_ads=True)
                self.assertEqual(stmt_nov["finance"]["logistics_source"], "ledger_settle")
                self.assertEqual(stmt_nov["finance"]["logistics_actual"], 120.0)
        finally:
            for p in patches:
                p.stop()

    def test_ai_and_migration_goods_purchase(self):
        patches = self._patch_whs()
        for p in patches:
            p.start()
        try:
            with self.central_maker() as cdb:
                # 1) 规则解析 + 护栏识别采货货款 & 包材采购
                raw = quick_rule_parse_ledger_text("给菜农转了3万采货货款，顺便付了纸箱包材款4800元", "2026-10-18", "wh01")
                guarded = normalize_and_guard_ledger_items(raw, source_text="给菜农转了3万采货货款，顺便付了纸箱包材款4800元", central_db=cdb)
                self.assertEqual(len(guarded["items"]), 2)
                self.assertEqual(guarded["items"][0]["nature"], "goods_purchase")
                self.assertEqual(guarded["items"][0]["amount"], 30000.0)
                self.assertEqual(guarded["items"][1]["nature"], "goods_purchase")
                self.assertEqual(guarded["items"][1]["amount"], 4800.0)

                # 2) 总部工资不再标红拦截
                hq_lab = normalize_and_guard_ledger_items(
                    [{"date": "2026-10-28", "nature": "labor_settle", "category": "总部运营工资", "amount": 6000.0, "warehouse_key": "hq"}],
                    default_wh_key="hq",
                    central_db=cdb,
                )
                self.assertEqual(hq_lab["items"][0]["nature"], "labor_settle")
                self.assertEqual(hq_lab["items"][0]["warehouse_key"], "hq")
                self.assertNotEqual(hq_lab["items"][0]["confidence"], "red")

                # 3) 当月已导京东账单时，AI 录入 express_settle 提示防重
                reconcile_express_rows(
                    cdb, "2026-10", "京东快递", "jd_warn.csv",
                    [{"sku_code": "100999", "product_name": "测试", "actual_fee": 500.0}],
                    "admin", bill_no="BR_WARN_001", bill_type="delivery", subject_name="收派服务费",
                )
                cdb.commit()
                ov_exp = normalize_and_guard_ledger_items(
                    [{"date": "2026-10-30", "nature": "period_expense", "category": "10月京东快递费", "amount": 5000.0}],
                    default_wh_key="hq",
                    central_db=cdb,
                )
                self.assertEqual(ov_exp["items"][0]["nature"], "express_settle")
                self.assertTrue(any("已导入京东物流账单" in w for w in ov_exp["items"][0]["warnings"]))

                # 4) 历史迁移分类：包材/货款 → goods_purchase，废纸箱收入仍保持 defect_recovery
                m1 = _classify_legacy_other_expense("wh01", OtherExpense(id=10, date="2026-10-10", category="新鲜百合包材", amount=1200.0, remark=""))
                self.assertEqual(m1[0]["nature"], "goods_purchase")
                m2 = _classify_legacy_other_expense("wh01", OtherExpense(id=11, date="2026-10-11", category="菜农货款", amount=8500.0, remark=""))
                self.assertEqual(m2[0]["nature"], "goods_purchase")
                m3 = _classify_legacy_other_expense("wh01", OtherExpense(id=12, date="2026-10-12", category="废纸箱", amount=-155.0, remark=""))
                self.assertEqual(m3[0]["nature"], "defect_recovery")
        finally:
            for p in patches:
                p.stop()

    def test_legacy_entries_auto_sync_to_ledger_and_rollback(self):
        """验证入库、代发结清（含手续费）及货款回收默认同步中央管理账，且更新/撤销/删单自动回退无重复。"""
        from sqlalchemy import select as sa_select
        from app.models import DropshipBill
        from app.routers.inbound import (
            InboundIn,
            InboundUpdate,
            create_inbound_api,
            delete_inbound,
            update_inbound,
        )
        from app.routers.outbound import QuickRecoveryIn, quick_recovery
        from app.routers.payables import PayBatchIn, PayIn, pay_bill, pay_bills_batch

        class _U:
            name = "boss"

        with self.wh1_maker() as wh1:
            p_veg = Product(
                name="黑紫土豆", category="蔬菜", product_type="stock",
                base_unit="克", default_unit="公斤", conversions={"克": 1.0, "公斤": 1000.0},
            )
            p_box = Product(
                name="邮政6号箱", category="包材", product_type="stock",
                base_unit="个", default_unit="个", conversions={"个": 1.0},
            )
            wh1.add_all([p_veg, p_box])
            wh1.flush()
            ob = Outbound(
                code="CK2026-12-01-001", date="2026-12-01", customer="测试",
                total_amount=200.0, total_cogs=120.0, pay_status="paid",
            )
            wh1.add(ob)
            wh1.flush()
            b1 = DropshipBill(outbound_id=ob.id, outbound_code=ob.code, date="2026-12-01", product_id=p_veg.id, product_name="黑紫土豆", spec="5斤", quantity=2, amount=60.0, pay_status="unpaid")
            b2 = DropshipBill(outbound_id=ob.id, outbound_code=ob.code, date="2026-12-01", product_id=p_veg.id, product_name="黑紫土豆", spec="3斤", quantity=1, amount=40.0, pay_status="unpaid")
            wh1.add_all([b1, b2])
            wh1.commit()
            veg_id, box_id, ds_ids = p_veg.id, p_box.id, [b1.id, b2.id]

        patches = (
            *self._patch_whs(),
            patch("app.ledger_sync.get_warehouses", return_value=self.warehouses),
            patch("app.ledger_sync.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.ledger_sync.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.inbound.get_current_key", return_value="wh01"),
            patch("app.routers.payables.get_current_key", return_value="wh01"),
            patch("app.database.get_current_key", return_value="wh01"),
        )
        for p in patches:
            p.start()
        try:
            with self.wh1_maker() as wh1:
                # 1) 已付款包材入库（默认 sync_to_ledger=True）→ 写入 goods_purchase("包材采购") 500 元
                r_box = create_inbound_api(
                    InboundIn(product_id=box_id, unit="个", quantity=100, unit_price=5.0, date="2026-12-02", pay_status="paid", supplier="纸箱厂"),
                    db=wh1, user=_U(),
                )
                self.assertTrue(r_box["ledger_synced"])

                # 2) 未勾选同步的已付款入库（sync_to_ledger=False）→ 不写管理账
                r_nosync = create_inbound_api(
                    InboundIn(product_id=veg_id, unit="公斤", quantity=10, unit_price=8.0, date="2026-12-02", pay_status="paid", sync_to_ledger=False),
                    db=wh1, user=_U(),
                )
                self.assertFalse(r_nosync["ledger_synced"])

                # 3) 待付款入库 → 暂不写；去待付款点结清（含手续费 3 元）→ 自动写入 goods_purchase 200 + 转账手续费 3
                r_unpaid = create_inbound_api(
                    InboundIn(product_id=veg_id, unit="公斤", quantity=20, unit_price=10.0, date="2026-12-03", pay_status="unpaid", supplier="菜农老张"),
                    db=wh1, user=_U(),
                )
                self.assertFalse(r_unpaid["ledger_synced"])
                r_pay = pay_bill(
                    PayIn(kind="inbound", id=r_unpaid["id"], paid=True, fee=3.0, date="2026-12-04", sync_to_ledger=True),
                    db=wh1, user=_U(),
                )
                self.assertTrue(r_pay["ledger_synced"])

                # 4) 代发批量结清（2 条共 100 元 + 手续费 5 元）→ 合并 1 条代发结款 100 + 1 条手续费 5
                r_ds = pay_bills_batch(
                    PayBatchIn(kind="dropship_item", ids=ds_ids, paid=True, fee=5.0, date="2026-12-05", sync_to_ledger=True),
                    db=wh1, user=_U(),
                )
                self.assertTrue(r_ds["ledger_synced"])

                # 5) 货款回收：现采现卖（采购 150 + 出库杂费 12）→ 写入货款回收采购 150 + 货款回收费用 12
                r_qr = quick_recovery(
                    QuickRecoveryIn(
                        date="2026-12-06", product_id=veg_id, unit="公斤",
                        in_quantity=10, in_price=15.0, out_quantity=10, out_price=20.0,
                        out_freight=12.0, sync_to_ledger=True,
                    ),
                    db=wh1, user=_U(),
                )
                self.assertTrue(r_qr["ledger_synced"])

                # 检查中央管理账精确落账情况
                with self.central_maker() as cdb:
                    entries = list(cdb.execute(sa_select(LedgerEntry)).scalars())
                    gp = [e for e in entries if e.nature == "goods_purchase"]
                    pe = [e for e in entries if e.nature == "period_expense"]
                    self.assertEqual(len(gp), 4)  # 包材500 + 入库结清200 + 代发100 + 货款回收现采150
                    self.assertAlmostEqual(sum(e.amount for e in gp), 950.0, places=2)
                    self.assertAlmostEqual(sum(e.amount for e in pe), 20.0, places=2)  # 3 + 5 + 12

                # 6) 删除包材入库单 + 撤销代发批量结清 → 对应同步行自动清理
                delete_inbound(r_box["id"], db=wh1, user=_U())
                pay_bills_batch(
                    PayBatchIn(kind="dropship_item", ids=ds_ids, paid=False, sync_to_ledger=True),
                    db=wh1, user=_U(),
                )
                # 修改入库单数量 20→15（200→150）→ 同步行跟着更新为 150
                update_inbound(
                    r_unpaid["id"],
                    InboundUpdate(supplier="菜农老张", date="2026-12-03", pay_status="paid", quantity=15.0, unit_price=10.0),
                    db=wh1, user=_U(),
                )
                with self.central_maker() as cdb:
                    gp_after = list(cdb.execute(sa_select(LedgerEntry).where(LedgerEntry.nature == "goods_purchase")).scalars())
                    # 只剩：修改后的入库(150) + 货款回收现采(150) = 300
                    self.assertEqual(len(gp_after), 2)
                    self.assertAlmostEqual(sum(e.amount for e in gp_after), 300.0, places=2)
        finally:
            for p in patches:
                p.stop()

    def test_ledger_mirror_to_other_expense_no_loop(self):
        """验证管理账新增/修改/删除实时镜像到分仓其他收支（ref_type='ledger_sync'），且历史迁移自动跳过防循环。"""
        from sqlalchemy import select as sa_select
        from app.routers.ledger import (
            create_ledger,
            delete_ledger,
            migrate_legacy_other_expenses,
            update_ledger,
        )

        class _U:
            name = "boss"

        patches = (
            *self._patch_whs(),
            patch("app.ledger_sync.get_warehouses", return_value=self.warehouses),
            patch("app.ledger_sync.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.ledger_sync.get_sessionmaker", side_effect=self._maker_for),
        )
        for p in patches:
            p.start()
        try:
            with self.central_maker() as cdb:
                # 1) 新增支出（归 wh01）→ 镜像到 wh01 other_expenses（正数 +320）
                res1 = create_ledger(
                    LedgerEntryIn(date="2026-12-10", nature="period_expense", category="仓库电费", amount=320.0, scope_type="warehouse", warehouse_key="wh01", remark="12月电费"),
                    db=cdb, user=_U(),
                )
                eid1 = res1["item"]["id"]

                # 2) 新增残次品收入（归 wh01）→ 镜像到 wh01 other_expenses（负数 -600）
                res2 = create_ledger(
                    LedgerEntryIn(date="2026-12-11", direction="income", nature="defect_recovery", category="残次品变现", amount=600.0, scope_type="warehouse", warehouse_key="wh01", ref_product_name="土豆"),
                    db=cdb, user=_U(),
                )
                eid2 = res2["item"]["id"]

                with self.wh1_maker() as wh1:
                    oes = list(wh1.execute(sa_select(OtherExpense).where(OtherExpense.ref_type == "ledger_sync")).scalars())
                    self.assertEqual(len(oes), 2)
                    by_ref = {o.ref_id: o for o in oes}
                    self.assertEqual(by_ref[eid1].amount, 320.0)
                    self.assertEqual(by_ref[eid2].amount, -600.0)

                # 3) 历史迁移 dry_run 必须跳过 ledger_sync 镜像行（零循环迁移！）
                mig = migrate_legacy_other_expenses(dry_run=1, db=cdb, user=_U())
                self.assertEqual(mig["proposed_count"], 0)
                self.assertGreaterEqual(mig["skipped_mirror_rows"], 2)

                # 4) 编辑 eid1：改金额 320→450 且改归属 wh01→aosidi → wh01 旧镜像清除，aosidi 新镜像建立
                update_ledger(
                    eid1,
                    LedgerEntryIn(date="2026-12-10", nature="period_expense", category="仓库电费", amount=450.0, scope_type="warehouse", warehouse_key="aosidi"),
                    db=cdb, user=_U(),
                )
                with self.wh1_maker() as wh1:
                    self.assertEqual(len(list(wh1.execute(sa_select(OtherExpense).where(OtherExpense.ref_type == "ledger_sync", OtherExpense.ref_id == eid1)).scalars())), 0)
                aos_mirror = cdb.execute(sa_select(OtherExpense).where(OtherExpense.ref_type == "ledger_sync", OtherExpense.ref_id == eid1)).scalar_one_or_none()
                self.assertIsNotNone(aos_mirror)
                self.assertEqual(aos_mirror.amount, 450.0)

                # 5) 删除 eid1 与 eid2 → 两处镜像行全部自动清理
                delete_ledger(eid1, db=cdb, user=_U())
                delete_ledger(eid2, db=cdb, user=_U())
                self.assertEqual(len(list(cdb.execute(sa_select(OtherExpense).where(OtherExpense.ref_type == "ledger_sync")).scalars())), 0)
                with self.wh1_maker() as wh1:
                    self.assertEqual(len(list(wh1.execute(sa_select(OtherExpense).where(OtherExpense.ref_type == "ledger_sync")).scalars())), 0)
        finally:
            for p in patches:
                p.stop()

    def test_purchase_return_auto_sync_and_delete(self):
        """验证单张采购退货（已付默认同步/未付默认不重复记退款）与跨批采购退货同步管理账及删除联动清理。"""
        from sqlalchemy import select as sa_select
        from app.models import Product
        from app.routers.inbound import (
            CrossPurchaseReturnIn,
            InboundIn,
            InboundReturnIn,
            create_cross_purchase_return_api,
            create_inbound_api,
            create_inbound_return,
            delete_inbound,
        )

        class _U:
            name = "tester"

        patches = (
            *self._patch_whs(),
            patch("app.ledger_sync.get_warehouses", return_value=self.warehouses),
            patch("app.ledger_sync.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.ledger_sync.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.inbound.get_current_key", return_value="wh01"),
        )
        for p in patches:
            p.start()
        try:
            with self.wh1_maker() as wh1:
                prod = Product(
                    name="红彩椒",
                    category="农副产品",
                    product_type="stock",
                    base_unit="kg",
                    default_unit="kg",
                    conversions={"kg": 1.0},
                )
                wh1.add(prod)
                wh1.commit()
                wh1.refresh(prod)

                # 1) 已付款入库单 -> 单张采购退货默认同步管理账（defect_recovery 收入）
                in_paid = create_inbound_api(
                    InboundIn(
                        product_id=prod.id, unit="kg", quantity=100, unit_price=3.0,
                        date="2026-12-01", supplier="菜农A", pay_status="paid", sync_to_ledger=True,
                    ),
                    db=wh1, user=_U(),
                )
                ret1 = create_inbound_return(
                    in_paid["id"],
                    InboundReturnIn(quantity=10, unit_price=2.5, date="2026-12-02", remark="次货退回"),
                    db=wh1, user=_U(),
                )
                self.assertTrue(ret1["ledger_synced"])

                # 2) 未付款入库单 -> 单张采购退货默认不重复记退款（直接冲减待付款）
                in_unpaid = create_inbound_api(
                    InboundIn(
                        product_id=prod.id, unit="kg", quantity=50, unit_price=3.0,
                        date="2026-12-03", supplier="菜农B", pay_status="unpaid", sync_to_ledger=True,
                    ),
                    db=wh1, user=_U(),
                )
                ret2 = create_inbound_return(
                    in_unpaid["id"],
                    InboundReturnIn(quantity=5, unit_price=3.0, date="2026-12-04", remark="破损退回"),
                    db=wh1, user=_U(),
                )
                self.assertFalse(ret2["ledger_synced"])

                # 3) 跨批次采购退货：勾选同步 -> 写入；取消勾选 -> 跳过
                cpr1 = create_cross_purchase_return_api(
                    CrossPurchaseReturnIn(
                        product_id=prod.id, unit="kg", quantity=20, unit_price=2.0,
                        date="2026-12-05", supplier="菜农A", remark="攒批退次货", sync_to_ledger=True,
                    ),
                    db=wh1, user=_U(),
                )
                self.assertTrue(cpr1["ledger_synced"])
                cpr2 = create_cross_purchase_return_api(
                    CrossPurchaseReturnIn(
                        product_id=prod.id, unit="kg", quantity=5, unit_price=2.0,
                        date="2026-12-06", supplier="菜农A", remark="不同步测试", sync_to_ledger=False,
                    ),
                    db=wh1, user=_U(),
                )
                self.assertFalse(cpr2["ledger_synced"])

                with self.central_maker() as cdb:
                    recs = list(cdb.execute(
                        sa_select(LedgerEntry).where(LedgerEntry.sync_key.like("inbound_return:wh01:%"))
                    ).scalars())
                    self.assertEqual(len(recs), 2)
                    by_key = {r.sync_key: r for r in recs}
                    self.assertEqual(by_key[f"inbound_return:wh01:{ret1['id']}"].direction, "income")
                    self.assertEqual(by_key[f"inbound_return:wh01:{ret1['id']}"].nature, "defect_recovery")
                    self.assertAlmostEqual(by_key[f"inbound_return:wh01:{ret1['id']}"].amount, 25.0, places=2)
                    self.assertAlmostEqual(by_key[f"inbound_return:wh01:{cpr1['order']['id']}"].amount, 40.0, places=2)

                # 4) 删除退货单 -> 中央管理账对应退款记录自动清除
                delete_inbound(ret1["id"], db=wh1, user=_U())
                delete_inbound(cpr1["order"]["id"], db=wh1, user=_U())
                with self.central_maker() as cdb:
                    rem = list(cdb.execute(
                        sa_select(LedgerEntry).where(LedgerEntry.sync_key.like("inbound_return:wh01:%"))
                    ).scalars())
                    self.assertEqual(len(rem), 0)
        finally:
            for p in patches:
                p.stop()

    def test_list_ledger_source_filter(self):
        """验证管理账列表按 source 筛选（manual_ai / auto_sync / migrated）返回准确。"""
        from app.routers.ledger import list_ledger

        class _U:
            name = "boss"

        with self.central_maker() as cdb:
            cdb.add_all([
                LedgerEntry(date="2026-12-10", direction="expense", nature="period_expense", category="电费", amount=100, scope_type="hq", warehouse_key="hq", source="ai_chat"),
                LedgerEntry(date="2026-12-11", direction="expense", nature="period_expense", category="水费", amount=50, scope_type="hq", warehouse_key="hq", source="manual"),
                LedgerEntry(date="2026-12-12", direction="expense", nature="goods_purchase", category="采货货款", amount=300, scope_type="warehouse", warehouse_key="wh01", source="auto_sync", sync_key="inbound:wh01:1"),
                LedgerEntry(date="2026-12-13", direction="expense", nature="period_expense", category="旧费用", amount=80, scope_type="warehouse", warehouse_key="wh01", source="migrated"),
            ])
            cdb.commit()
            r_all = list_ledger(month="2026-12", db=cdb, user=_U())
            r_ma = list_ledger(month="2026-12", source="manual_ai", db=cdb, user=_U())
            r_sync = list_ledger(month="2026-12", source="auto_sync", db=cdb, user=_U())
            r_mig = list_ledger(month="2026-12", source="migrated", db=cdb, user=_U())
            self.assertEqual(r_all["total_count"], 4)
            self.assertEqual(r_ma["total_count"], 2)
            self.assertEqual(r_sync["total_count"], 1)
            self.assertEqual(r_mig["total_count"], 1)

    def test_ledger_goods_purchase_cost_sync_and_ai_parse(self):
        """验证管理账采购带数量/单价：AI 识别与三向补全、库存品(含负库存/不改历史出库)与代发品成本自动同步、编辑更新及删除回退。"""
        from app.ledger_ai import normalize_and_guard_ledger_items, quick_rule_parse_ledger_text
        from app.models import Outbound, OutboundLine, Product, StockMovement
        from app.routers.ledger import create_ledger, delete_ledger, update_ledger
        from app.services import create_outbound, recompute_product

        class _U:
            name = "boss"

        patches = (
            *self._patch_whs(),
            patch("app.ledger_sync.get_warehouses", return_value=self.warehouses),
            patch("app.ledger_sync.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.ledger_sync.get_sessionmaker", side_effect=self._maker_for),
            patch("app.ledger_sync.current_warehouse_name", side_effect=lambda k: "昆明蔬菜仓" if k == "wh01" else "奥斯迪干货仓"),
        )
        for p in patches:
            p.start()
        try:
            with self.wh1_maker() as wh1:
                # 1) 建一个库存商品（土豆：基础单位克，默认公斤=1000克）和一个代发商品（冰糖橙4.5斤）
                potato = Product(
                    name="土豆", category="蔬菜", product_type="stock",
                    base_unit="克", default_unit="公斤", conversions={"克": 1.0, "斤": 500.0, "公斤": 1000.0},
                    unit_cost=0.002,  # ¥2.00/公斤
                )
                dropship = Product(
                    name="冰糖橙4.5斤", category="水果", product_type="order",
                    base_unit="件", default_unit="件", conversions={"件": 1.0},
                    unit_cost=16.0,   # ¥16.00/件
                )
                wh1.add_all([potato, dropship])
                wh1.commit()
                wh1.refresh(potato)
                wh1.refresh(dropship)
                potato_id, dropship_id = potato.id, dropship.id

                # 先在 12-05 出库 10 公斤（负库存场景，按旧成本 ¥2.00/公斤 结转 = ¥20.00）
                out_before, _ = create_outbound(
                    wh1,
                    {
                        "lines": [{"product_id": potato_id, "unit": "公斤", "quantity": 10, "price": 5.0}],
                        "date": "2026-12-05", "customer": "客户A", "auto_express": False,
                    },
                    operator="boss",
                    allow_self_stock=True,
                )
                wh1.commit()
                out_before_id = out_before.id
                self.assertAlmostEqual(float(out_before.total_cogs), 20.0, places=2)
                self.assertAlmostEqual(float(potato.stock), -10000.0, places=2)

            with self.central_maker() as cdb:
                # 2) AI 规则解析：说「蔬菜仓买了500公斤土豆花了1400元」→ 自动识别 goods_purchase、单价 2.8、匹配土豆并默认开启成本同步
                raw = quick_rule_parse_ledger_text("蔬菜仓买了500公斤土豆花了1400元", default_date="2026-12-10", default_wh_key="hq")
                guarded = normalize_and_guard_ledger_items(
                    raw, source_text="蔬菜仓买了500公斤土豆花了1400元", default_date="2026-12-10",
                    default_wh_key="hq", central_db=cdb,
                )
                self.assertEqual(len(guarded["items"]), 1)
                it = guarded["items"][0]
                self.assertEqual(it["nature"], "goods_purchase")
                self.assertEqual(it["warehouse_key"], "wh01")
                self.assertEqual(it["ref_product_id"], potato_id)
                self.assertAlmostEqual(it["quantity"], 500.0, places=2)
                self.assertAlmostEqual(it["unit_price"], 2.8, places=4)
                self.assertTrue(it["sync_product_cost"])

                # 3) 创建管理账（12-10 按 ¥1.4/斤 = ¥2.8/公斤 更新土豆成本，验证单位智能换算且不动库存数量！）
                res_p = create_ledger(
                    LedgerEntryIn(
                        date="2026-12-10", nature="goods_purchase", category="采货货款",
                        amount=1400.0, scope_type="warehouse", warehouse_key="wh01",
                        ref_product_id=potato_id, ref_product_name="土豆",
                        quantity=1000.0, unit="斤", unit_price=1.4, sync_product_cost=True,
                    ),
                    db=cdb, user=_U(),
                )
                self.assertIsNotNone(res_p["cost_update"])
                self.assertAlmostEqual(res_p["cost_update"]["new_cost_du"], 2.8, places=4)
                eid_p = res_p["item"]["id"]

                # 验证：土豆库存仍为 -10kg（不动库存），现均价已变 ¥2.8/kg，12-05 历史出库成本仍为 ¥20.00（不回溯改历史），
                # 12-12 新出库 10 公斤立即按新成本 ¥2.8/kg 结转 = ¥28.00！
                with self.wh1_maker() as wh1:
                    p_now = wh1.get(Product, potato_id)
                    self.assertAlmostEqual(float(p_now.stock), -10000.0, places=2)
                    self.assertAlmostEqual(float(p_now.avg_cost) * 1000.0, 2.8, places=4)
                    old_ob = wh1.get(Outbound, out_before_id)
                    self.assertAlmostEqual(float(old_ob.total_cogs), 20.0, places=2)

                    out_after, _ = create_outbound(
                        wh1,
                        {
                            "lines": [{"product_id": potato_id, "unit": "公斤", "quantity": 10, "price": 5.0}],
                            "date": "2026-12-12", "customer": "客户B", "auto_express": False,
                        },
                        operator="boss",
                        allow_self_stock=True,
                    )
                    wh1.commit()
                    out_after_id = out_after.id
                    self.assertAlmostEqual(float(out_after.total_cogs), 28.0, places=2)

                # 4) 编辑该管理账改单价为 ¥3.2/公斤 → 土豆均价与 12-12 出库同步更新为 ¥3.2/kg = ¥32.00
                update_ledger(
                    eid_p,
                    LedgerEntryIn(
                        date="2026-12-10", nature="goods_purchase", category="采货货款",
                        amount=1600.0, scope_type="warehouse", warehouse_key="wh01",
                        ref_product_id=potato_id, ref_product_name="土豆",
                        quantity=500.0, unit="公斤", unit_price=3.2, sync_product_cost=True,
                    ),
                    db=cdb, user=_U(),
                )
                with self.wh1_maker() as wh1:
                    p_now = wh1.get(Product, potato_id)
                    self.assertAlmostEqual(float(p_now.avg_cost) * 1000.0, 3.2, places=4)
                    new_ob = wh1.get(Outbound, out_after_id)
                    self.assertAlmostEqual(float(new_ob.total_cogs), 32.0, places=2)

                # 5) 删除管理账 → 土豆成本锚点干净回退到原 ¥2.0/kg
                delete_ledger(eid_p, db=cdb, user=_U())
                with self.wh1_maker() as wh1:
                    p_now = wh1.get(Product, potato_id)
                    self.assertAlmostEqual(float(p_now.avg_cost) * 1000.0, 2.0, places=4)

                # 6) 代发商品（不填数量，仅填总金额 + 单价）→ 直接更新 unit_cost 并在删除时回退
                res_ds = create_ledger(
                    LedgerEntryIn(
                        date="2026-12-15", nature="goods_purchase", category="代发结款",
                        amount=3600.0, scope_type="warehouse", warehouse_key="wh01",
                        ref_product_id=dropship_id, ref_product_name="冰糖橙4.5斤",
                        unit="件", unit_price=18.5, sync_product_cost=True,
                    ),
                    db=cdb, user=_U(),
                )
                self.assertAlmostEqual(res_ds["cost_update"]["old_cost_du"], 16.0, places=2)
                self.assertAlmostEqual(res_ds["cost_update"]["new_cost_du"], 18.5, places=2)
                with self.wh1_maker() as wh1:
                    self.assertAlmostEqual(float(wh1.get(Product, dropship_id).unit_cost), 18.5, places=2)
                delete_ledger(res_ds["item"]["id"], db=cdb, user=_U())
                with self.wh1_maker() as wh1:
                    self.assertAlmostEqual(float(wh1.get(Product, dropship_id).unit_cost), 16.0, places=2)
        finally:
            for p in patches:
                p.stop()


if __name__ == "__main__":
    unittest.main()
