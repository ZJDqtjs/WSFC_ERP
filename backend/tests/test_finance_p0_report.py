"""P0/P1 财务报表核心纠错、版本化缓存与轻量经营汇总引擎单元测试。

覆盖范围：
- P0-01: _summary_of / _summary_all 与 _overview_of / _all_warehouses_impl 口径统一（fixed_total、采购退货、资本化零数量运费、销售退货单数）
- P0-06: _stock_value_at 历史 FIFO 重放（按 (date, id) 排序、补录入库、cost_locked/[锁价]、cost_set、排除订单商品 work 及人工/快递、版本化指纹）
- P0-07: /api/report/balances 补齐代发应付 dropship_payables/consolidated_total 与历史时点往来显式告警
- P0-09: 京东物流账单仅跳过京东/通用 express_settle 而保留顺丰/德邦/中通 + FinanceMonthAdjust 分仓估调汇总/公司覆盖 + 非完整自然月提示
- P0-10 & P0-11: 版本化缓存写后立即可见（create_finance/delete_finance）、会话字段不污染缓存、失败分仓透传 meta 且不缓存不完整结果
- P1-01: backend/app/finance/operating.py 轻量纯 SQL 聚合与 _summary_of / _summary_all 零误差，按月分组准确，且利润表不再调用重型 _summary_*
"""
from __future__ import annotations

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
from app.finance.cache import clear_all_finance_caches, invalidate_finance
from app.finance.operating import (
    compute_monthly_operating_totals,
    compute_operating_totals_all,
    compute_operating_totals_one,
)
from app.models import (
    DropshipBill,
    FinanceMonthAdjust,
    FinanceRecord,
    Inbound,
    LedgerEntry,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    StockMovement,
    WarehouseIn,
    WarehouseProduct,
)
from app.routers.express_reconcile import reconcile_express_rows
from app.routers.ledger import LedgerEntryIn, create_ledger_entry_row
from app.routers.report import (
    FinanceIn,
    _all_warehouses_impl,
    _balances_all,
    _balances_one,
    _cashflow_all,
    _cashflow_one,
    _overview_of,
    _stock_value_at,
    _summary_all,
    _summary_of,
    all_warehouses,
    compute_management_profit_statement,
    create_finance,
    delete_finance,
    profit_statement,
    summary,
)
from app.services import INBOUND_FEE_REF, recompute_product


def _make_memory_sessionmaker():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False)


class _DummyUser:
    name = "tester"


class TestFinanceP0Report(unittest.TestCase):
    def setUp(self):
        clear_all_finance_caches()
        self.central_maker = _make_memory_sessionmaker()
        self.wh1_maker = _make_memory_sessionmaker()
        self.warehouses = [
            {"key": "aosidi", "name": "一号干货仓"},
            {"key": "wh01", "name": "二号蔬菜仓"},
        ]

    def tearDown(self):
        clear_all_finance_caches()

    def _maker_for(self, key: str):
        if key == "aosidi":
            return self.central_maker
        if key == "wh01":
            return self.wh1_maker
        raise RuntimeError(f"未知分仓: {key}")

    def _patch_whs(self, current_key: str = "wh01"):
        name_map = {"aosidi": "一号干货仓", "wh01": "二号蔬菜仓"}
        return (
            patch("app.routers.report.get_warehouses", return_value=self.warehouses),
            patch("app.routers.report.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.report.current_warehouse_name", side_effect=lambda k: name_map.get(k, k)),
            patch("app.routers.report.resolve_key", side_effect=lambda wh="": wh if wh in name_map else current_key),
            patch("app.routers.report.get_current_key", return_value=current_key),
            patch("app.finance.operating.get_warehouses", return_value=self.warehouses),
            patch("app.finance.operating.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.operating.current_warehouse_name", side_effect=lambda k: name_map.get(k, k)),
            patch("app.routers.ledger.get_warehouses", return_value=self.warehouses),
            patch("app.routers.ledger.key_exists", side_effect=lambda k: k in name_map),
            patch("app.routers.ledger.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.ledger.current_warehouse_name", side_effect=lambda k: name_map.get(k, k)),
            patch("app.routers.express_reconcile.get_warehouses", return_value=self.warehouses),
            patch("app.routers.express_reconcile.key_exists", side_effect=lambda k: k in name_map),
            patch("app.routers.express_reconcile.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.express_reconcile.current_warehouse_name", side_effect=lambda k: name_map.get(k, k)),
        )

    def _seed_rich_warehouse(self, maker, date_prefix: str = "2026-10"):
        """造齐正常销售、销售退货、刷单、代收关联结算、入仓固定成本、采购入库/退货/零数量运费/部分付款、费用等全场景数据。"""
        with maker() as db:
            p_goods = Product(
                code="SKU100", name="高山土豆", category="蔬菜", product_type="stock",
                base_unit="公斤", default_unit="公斤", conversions={"公斤": 1.0}, unit_cost=3.0,
            )
            p_lab = Product(
                code="", name="土豆打包", category="人工", product_type="stock",
                base_unit="单", default_unit="单", conversions={"单": 1.0},
            )
            p_mat = Product(
                code="", name="6号纸箱", category="包材", product_type="stock",
                base_unit="个", default_unit="个", conversions={"个": 1.0},
            )
            p_exp = Product(
                code="", name="快递费(自动)", category="快递", product_type="stock",
                base_unit="单", default_unit="单", conversions={"单": 1.0},
            )
            wp = WarehouseProduct(name="入仓玉米", sku="WP001", purchase_price=20.0, freight=1.0)
            db.add_all([p_goods, p_lab, p_mat, p_exp, wp])
            db.flush()

            # 1) 正常已付款出库单（含代收关联结算 settle_income=5）
            ob1 = Outbound(
                code=f"CK{date_prefix}-05-001", date=f"{date_prefix}-05", customer="自营店",
                total_amount=200.0, settle_income=5.0, total_cogs=115.6, total_fee=0.0,
                pay_status="paid", is_return=False,
            )
            # 2) 销售退货红冲单（不计 order_count，金额/成本负数净减）
            ob_ret = Outbound(
                code=f"TH{date_prefix}-08-001", date=f"{date_prefix}-08", customer="自营店",
                total_amount=-40.0, settle_income=0.0, total_cogs=-20.0, total_fee=0.0,
                pay_status="paid", is_return=True,
            )
            # 3) 刷单单（计入 brush_cost）
            ob_brush = Outbound(
                code=f"CK{date_prefix}-10-001", date=f"{date_prefix}-10", customer="自营店",
                remark="芳谊放单仓", total_amount=50.0, settle_income=0.0, total_cogs=0.0,
                brush_cost=8.0, brush_fee=3.6, brush_auto_fee=0.0,
                pay_status="paid", is_return=False,
            )
            # 4) 未付款出库单（不进报表）
            ob_unpaid = Outbound(
                code=f"CK{date_prefix}-12-001", date=f"{date_prefix}-12", customer="自营店",
                total_amount=999.0, total_cogs=500.0, pay_status="unpaid", is_return=False,
            )
            db.add_all([ob1, ob_ret, ob_brush, ob_unpaid])
            db.flush()

            db.add_all([
                OutboundLine(outbound_id=ob1.id, product_id=p_goods.id, line_type="sale",
                             unit="公斤", quantity=10, quantity_base=10, unit_price=20.0, amount=200.0, cogs=100.0),
                OutboundLine(outbound_id=ob1.id, product_id=p_lab.id, line_type="pack",
                             unit="单", quantity=1, quantity_base=1, cogs=4.0, is_labor=True),
                OutboundLine(outbound_id=ob1.id, product_id=p_mat.id, line_type="pack",
                             unit="个", quantity=1, quantity_base=1, cogs=8.0),
                OutboundLine(outbound_id=ob1.id, product_id=p_exp.id, line_type="pack",
                             unit="单", quantity=1, quantity_base=1, cogs=3.6),
                OutboundLine(outbound_id=ob_ret.id, product_id=p_goods.id, line_type="sale",
                             unit="公斤", quantity=-2, quantity_base=-2, unit_price=20.0, amount=-40.0, cogs=-20.0),
                OutboundLine(outbound_id=ob_brush.id, product_id=p_goods.id, line_type="sale",
                             unit="公斤", quantity=1, quantity_base=1, unit_price=50.0, amount=50.0, cogs=0.0),
            ])

            # 5) 入仓单（包含固定成本 fixed_total=12.5）
            db.add(WarehouseIn(
                code=f"RC{date_prefix}-15-001", product_id=wp.id, product_name="入仓玉米",
                stock_product_id=p_goods.id, quantity=10, unit_price=30.0, amount=300.0,
                cogs=150.0, freight_total=15.0, pack_cost=10.0, fixed_total=12.5,
                date=f"{date_prefix}-15", pay_status="paid",
            ))

            # 6) 采购入库：正常已付 + 部分付款 + 采购退货 + 资本化零数量运费单 + 非资本化零数量运费单
            in_normal = Inbound(
                code=f"RK{date_prefix}-01-001", product_id=p_goods.id, unit="公斤",
                quantity=100, quantity_base=100, unit_price=3.0, total_amount=300.0,
                freight=20.0, handling=5.0, fee=2.0, date=f"{date_prefix}-01", pay_status="paid",
            )
            in_partial = Inbound(
                code=f"RK{date_prefix}-02-001", product_id=p_goods.id, unit="公斤",
                quantity=50, quantity_base=50, unit_price=4.0, total_amount=200.0,
                freight=10.0, paid_amount=120.0, date=f"{date_prefix}-02", pay_status="partial",
            )
            in_return = Inbound(
                code=f"THR{date_prefix}-03-001", product_id=p_goods.id, unit="公斤",
                quantity=-10, quantity_base=-10, unit_price=3.0, total_amount=-30.0,
                date=f"{date_prefix}-03", pay_status="paid", is_return=True,
            )
            in_zero_cap = Inbound(
                code=f"RK{date_prefix}-04-001", product_id=p_goods.id, unit="公斤",
                quantity=0, quantity_base=0, unit_price=0.0, total_amount=0.0,
                freight=45.0, fee_in_cost=True, date=f"{date_prefix}-04", pay_status="paid",
            )
            in_zero_noncap = Inbound(
                code=f"RK{date_prefix}-04-002", product_id=p_goods.id, unit="公斤",
                quantity=0, quantity_base=0, unit_price=0.0, total_amount=0.0,
                freight=88.0, fee_in_cost=False, date=f"{date_prefix}-04", pay_status="paid",
            )
            db.add_all([in_normal, in_partial, in_return, in_zero_cap, in_zero_noncap])

            # 7) 手工支出 + 其他收支（正常费用 + 入库运费镜像行 + 广告费充值）
            db.add(FinanceRecord(
                type="expense", category="办公杂费", amount=18.5, date=f"{date_prefix}-16",
                ref_type="manual", pay_status="paid", paid_at=f"{date_prefix}-16",
            ))
            db.add_all([
                OtherExpense(category="仓库水电", amount=35.0, date=f"{date_prefix}-18", pay_status="paid"),
                OtherExpense(category="运费", amount=20.0, date=f"{date_prefix}-01", ref_type=INBOUND_FEE_REF, pay_status="paid"),
                OtherExpense(category="广告费充值", amount=5000.0, date=f"{date_prefix}-19", pay_status="paid"),
            ])
            db.commit()

    # ---------------- P0-01: _summary_of 与 _overview_of 口径完全一致 ----------------
    def test_p0_01_summary_and_overview_consistency(self):
        self._seed_rich_warehouse(self.central_maker, "2026-10")
        self._seed_rich_warehouse(self.wh1_maker, "2026-10")

        patches = self._patch_whs("wh01")
        for p in patches:
            p.start()
        try:
            for exclude_other in (True, False):
                s_all = _summary_all("2026-10-01", "2026-10-31", exclude_other=exclude_other)
                ov_all = _all_warehouses_impl("2026-10-01", "2026-10-31", exclude_other=exclude_other)
                tot = ov_all["total"]

                # 单仓与全仓口径核对（误差 <= 0.01）
                self.assertAlmostEqual(s_all["revenue"], tot["revenue"], places=2)
                self.assertAlmostEqual(s_all["cogs"], tot["cogs"], places=2)
                self.assertAlmostEqual(s_all["purchase"], tot["purchase"], places=2)
                self.assertAlmostEqual(s_all["net_profit"], tot["net_profit"], places=2)
                self.assertEqual(s_all["order_count"], tot["order_count"])
                self.assertEqual(s_all["order_count"], tot["orders"])
                self.assertEqual(s_all["return_count"], tot["return_count"])

                # 精确数字校验（2 仓对称数据）：
                # 单仓 revenue = 200+5 - 40 + 50 + 300 = 515 → 2仓 = 1030
                self.assertAlmostEqual(s_all["revenue"], 1030.0, places=2)
                # 单仓 cogs = 115.6 - 20 + 0 + (150+15+10+12.5) = 283.1 → 2仓 = 566.2
                self.assertAlmostEqual(s_all["cogs"], 566.2, places=2)
                # 单仓 purchase = (300+20+5+2) + 120(partial) - 30(return) + 45(zero_cap) = 462 → 2仓 = 924
                self.assertAlmostEqual(s_all["purchase"], 924.0, places=2)
                # 单仓 order_count = 2（ob1 + ob_brush，不含 ob_ret 和 unpaid），return_count = 1
                self.assertEqual(s_all["order_count"], 4)
                self.assertEqual(s_all["return_count"], 2)

                # 单仓直接对比
                with self.wh1_maker() as db:
                    s1 = _summary_of(db, "2026-10-01", "2026-10-31", "wh01", exclude_other=exclude_other)
                    o1 = _overview_of(db, "wh01", "二号蔬菜仓", "2026-10-01", "2026-10-31", exclude_other=exclude_other)
                    self.assertAlmostEqual(s1["revenue"], o1["revenue"], places=2)
                    self.assertAlmostEqual(s1["cogs"], o1["cogs"], places=2)
                    self.assertAlmostEqual(s1["purchase"], o1["purchase"], places=2)
                    self.assertAlmostEqual(s1["net_profit"], o1["net_profit"], places=2)
                    self.assertEqual(s1["order_count"], o1["order_count"])
        finally:
            for p in patches:
                p.stop()

    # ---------------- P0-06: 历史库存重放 _stock_value_at ----------------
    def test_p0_06_stock_value_at_backdate_locked_cost_set_and_work(self):
        with self.wh1_maker() as db:
            p_stock = Product(
                name="草莓番茄", category="蔬菜", product_type="stock",
                base_unit="公斤", default_unit="公斤", conversions={"公斤": 1.0}, unit_cost=5.0,
            )
            p_order = Product(
                name="草莓番茄5斤礼盒", category="蔬菜", product_type="order",
                base_unit="单", default_unit="单", conversions={"单": 1.0}, unit_cost=0.0,
            )
            p_labor = Product(
                name="打包人工", category="人工", product_type="stock",
                base_unit="单", default_unit="单", conversions={"单": 1.0}, unit_cost=2.0,
            )
            db.add_all([p_stock, p_order, p_labor])
            db.flush()

            # 场景 1：先录入 10-05 入库 10kg @ ¥10 (=100)，再录入 10-06 出库 5kg，
            # 随后「补录」10-01 入库 10kg @ ¥4 (=40)（id 更大但 date 更早！）。
            # 正确按 (date, id) FIFO：10-06 出库 5kg 应先消耗 10-01 的 ¥4 批次 →
            # 截至 10-06 结存：5kg @ ¥4 (=20) + 10kg @ ¥10 (=100) = 120.0！
            # （旧代码按 id 排序会先消耗 ¥10 批次，错算成 5*10 + 10*4 = 90.0）
            m1 = StockMovement(product_id=p_stock.id, move_type="in", quantity_base=10, amount=100.0, date="2026-10-05")
            m2 = StockMovement(product_id=p_stock.id, move_type="out", quantity_base=-5, amount=50.0, date="2026-10-06")
            m3_backdate = StockMovement(product_id=p_stock.id, move_type="in", quantity_base=10, amount=40.0, date="2026-10-01")

            # 场景 2：10-08 锁价货款回收出库 5kg（cost_locked=True，优先扣最新批次 ¥10，且带 [锁价]）
            # 消耗 10-05 批次 5kg → 剩余 5kg @ ¥4 (=20) + 5kg @ ¥10 (=50) = 70.0
            m4_locked = StockMovement(
                product_id=p_stock.id, move_type="out", quantity_base=-5, amount=42.0,
                date="2026-10-08", cost_locked=True, remark="货款回收 [锁价]",
            )

            # 场景 3：10-10 管理账同步绝对成本锚点 cost_set = ¥8/kg → 剩余 10kg 全部按 ¥8 计 = 80.0
            m5_cset = StockMovement(
                product_id=p_stock.id, move_type="cost_set", quantity_base=0, amount=8.0, date="2026-10-10",
            )

            # 场景 4：订单商品 work 流水 & 人工分类商品流水（绝不能计入存货价值！）
            m_ord_work = StockMovement(
                product_id=p_order.id, move_type="work", quantity_base=100, amount=200.0, date="2026-10-05",
            )
            m_lab_work = StockMovement(
                product_id=p_labor.id, move_type="work", quantity_base=100, amount=300.0, date="2026-10-05",
            )

            db.add_all([m1, m2, m3_backdate, m4_locked, m5_cset, m_ord_work, m_lab_work])
            db.commit()

            # 截至 10-06：验证补录按 date 排序生效且排除 work/人工
            r06 = _stock_value_at(db, "wh01", "2026-10-06")
            self.assertAlmostEqual(r06["stock_value"], 120.0, places=2)

            # 截至 10-08：验证 cost_locked 优先扣最新批次
            r08 = _stock_value_at(db, "wh01", "2026-10-08")
            self.assertAlmostEqual(r08["stock_value"], 70.0, places=2)

            # 截至 10-10：验证 cost_set 生效，且与 services.recompute_product 结果 100% 一致
            r10 = _stock_value_at(db, "wh01", "2026-10-10")
            self.assertAlmostEqual(r10["stock_value"], 80.0, places=2)
            recompute_product(db, p_stock.id)
            recompute_product(db, p_order.id)
            recompute_product(db, p_labor.id)
            db.commit()
            self.assertAlmostEqual(float(p_stock.stock_value), r10["stock_value"], places=2)
            self.assertAlmostEqual(float(p_order.stock_value), 0.0, places=2)
            self.assertAlmostEqual(float(p_labor.stock_value), 0.0, places=2)

            # 场景 5：仅修改流水日期（10-01 → 10-07，min/max/count/sum 全不变！）+ invalidate_finance，验证指纹立即失效重算
            m3_backdate.date = "2026-10-07"
            db.commit()
            invalidate_finance(domains={"inventory", "report"}, warehouse_key="wh01")
            r06_after = _stock_value_at(db, "wh01", "2026-10-06")
            # 10-06 前只有 m1(10kg@10) 和 m2(-5kg) → 结存 50.0
            self.assertAlmostEqual(r06_after["stock_value"], 50.0, places=2)

    # ---------------- P0-07: 余额表代发应付 & 历史往来显式告警 ----------------
    def test_p0_07_balances_dropship_and_historical_warning(self):
        with self.wh1_maker() as db:
            p = Product(name="代发冰糖橙", category="水果", product_type="order",
                        base_unit="件", default_unit="件", conversions={"件": 1.0})
            db.add(p)
            db.flush()
            # 未付款入库应付 300
            db.add(Inbound(
                code="RK2026-10-01-001", product_id=p.id, unit="件",
                quantity=10, quantity_base=10, unit_price=30.0, total_amount=300.0,
                date="2026-10-01", pay_status="unpaid",
            ))
            # 未收款出库应收 500
            ob = Outbound(
                code="CK2026-10-02-001", date="2026-10-02", customer="客户甲",
                total_amount=500.0, total_cogs=200.0, pay_status="unpaid",
            )
            db.add(ob)
            db.flush()
            # 代发应付：未付 120 + 80 = 200；已付 999（不计入）
            db.add_all([
                DropshipBill(outbound_id=ob.id, outbound_code=ob.code, date="2026-10-02",
                             product_id=p.id, product_name="代发冰糖橙", spec="5斤",
                             quantity=2, amount=120.0, pay_status="unpaid"),
                DropshipBill(outbound_id=ob.id, outbound_code=ob.code, date="2026-10-03",
                             product_id=p.id, product_name="代发冰糖橙", spec="3斤",
                             quantity=2, amount=80.0, pay_status="unpaid"),
                DropshipBill(outbound_id=ob.id, outbound_code=ob.code, date="2026-10-03",
                             product_id=p.id, product_name="代发冰糖橙", spec="5斤",
                             quantity=10, amount=999.0, pay_status="paid"),
            ])
            db.commit()

        patches = self._patch_whs("wh01")
        for p in patches:
            p.start()
        try:
            hist_as_of = "2026-01-31"
            with self.wh1_maker() as db:
                b1 = _balances_one(db, "wh01", "2026-01-01", hist_as_of, with_ads=False, account_wh={})
            self.assertEqual(b1["payables"]["business_total"], 300.0)
            self.assertEqual(b1["payables"]["total"], 300.0)
            self.assertEqual(b1["payables"]["dropship_total"], 200.0)
            self.assertEqual(b1["payables"]["consolidated_total"], 500.0)
            self.assertEqual(b1["dropship_payables"]["total"], 200.0)
            self.assertEqual(b1["dropship_payables"]["count"], 2)
            self.assertEqual(b1["receivables"]["total"], 500.0)

            for sec in (b1["payables"], b1["receivables"], b1["dropship_payables"]):
                self.assertEqual(sec["basis"], "current_open_items")
                self.assertFalse(sec["historical_available"])
                self.assertEqual(sec["requested_as_of"], hist_as_of)
                self.assertEqual(sec["warning"], "当前往来为实时未结清余额，暂不支持按历史时点精确还原")

            self.assertTrue(
                any(w.get("code") == "HISTORICAL_OPEN_ITEMS_UNAVAILABLE" for w in b1["meta"]["warnings"])
            )

            # 全仓余额表同样汇总代发应付并带出历史提醒与完整 meta
            with patch("app.routers.adprofit.load_account_warehouses", return_value={}):
                ball = _balances_all("2026-01-01", hist_as_of, with_ads=False)
            self.assertEqual(ball["payables"]["business_total"], 300.0)
            self.assertEqual(ball["payables"]["dropship_total"], 200.0)
            self.assertEqual(ball["payables"]["consolidated_total"], 500.0)
            self.assertEqual(ball["dropship_payables"]["total"], 200.0)
            self.assertTrue(ball["meta"]["completeness"]["is_complete"])
            self.assertTrue(
                any(w.get("code") == "HISTORICAL_OPEN_ITEMS_UNAVAILABLE" for w in ball["meta"]["warnings"])
            )
        finally:
            for p in patches:
                p.stop()

    # ---------------- P0-09: 物流承运商粒度 + 分仓估调汇总 + 非完整自然月提示 ----------------
    def test_p0_09_carrier_granularity_adjust_merge_and_partial_month_warning(self):
        with self.wh1_maker() as db:
            p = Product(code="S1", name="示例品", category="蔬菜", product_type="order",
                        base_unit="单", default_unit="单", conversions={"单": 1.0})
            db.add(p)
            db.flush()
            ob = Outbound(
                code="CK2026-10-10-001", date="2026-10-10", customer="自营店",
                remark="JDVA88888888881", total_amount=2000.0, total_cogs=600.0, pay_status="paid",
            )
            db.add(ob)
            db.flush()
            db.add(OutboundLine(outbound_id=ob.id, product_id=p.id, line_type="sale",
                                unit="单", quantity=10, quantity_base=10, unit_price=200.0, amount=2000.0, cogs=600.0))
            db.commit()

        patches = self._patch_whs("wh01")
        for p in patches:
            p.start()
        try:
            with self.central_maker() as cdb:
                # 1) 导入京东物流账单 ¥100
                reconcile_express_rows(
                    cdb, "2026-10", "京东快递", "jd_oct.csv",
                    [{"waybill_no": "JDVA88888888881", "sku_code": "S1", "product_name": "示例品", "actual_fee": 100.0}],
                    "admin", bill_no="BR_P009_001", bill_type="delivery", subject_name="收派服务费",
                )
                # 2) 台账同时存在：京东快递 ¥500（应跳过）、通用快递月结 ¥150（应跳过）、
                #    顺丰快递月结 ¥250（应保留！）、德邦物流 ¥180（应保留！）、中通月结 ¥70（应保留！）
                for payload in (
                    LedgerEntryIn(date="2026-10-30", nature="express_settle", category="京东快递月结", amount=500.0, scope_type="hq", warehouse_key="hq", settle_month="2026-10"),
                    LedgerEntryIn(date="2026-10-30", nature="express_settle", category="10月快递月结", amount=150.0, scope_type="hq", warehouse_key="hq", settle_month="2026-10"),
                    LedgerEntryIn(date="2026-10-30", nature="express_settle", category="顺丰快递月结", amount=250.0, scope_type="hq", warehouse_key="hq", settle_month="2026-10"),
                    LedgerEntryIn(date="2026-10-30", nature="express_settle", category="德邦物流", amount=180.0, scope_type="hq", warehouse_key="hq", settle_month="2026-10"),
                    LedgerEntryIn(date="2026-10-30", nature="express_settle", category="快递实付", remark="中通月结", amount=70.0, scope_type="hq", warehouse_key="hq", settle_month="2026-10"),
                ):
                    create_ledger_entry_row(cdb, payload, "boss")

                # 3) 仅写分仓级估调（无 warehouse_key='all' 公司级覆盖）
                cdb.add_all([
                    FinanceMonthAdjust(month="2026-10", warehouse_key="aosidi", amount=120.0, remark="干货备货"),
                    FinanceMonthAdjust(month="2026-10", warehouse_key="wh01", amount=-30.0, remark="蔬菜清仓"),
                ])
                cdb.commit()

                stmt = compute_management_profit_statement(
                    cdb, None, "all", "2026-10-01", "2026-10-31", include_ads=False
                )
                fin = stmt["finance"]
                # 物流 = 京东账单 100 + 顺丰 250 + 德邦 180 + 中通 70 = 600.0（跳过京东 500 + 通用 150 = 650）
                self.assertEqual(fin["logistics_source"], "mixed")
                self.assertEqual(fin["logistics_actual"], 600.0)
                self.assertEqual(len(fin["logistics_overlap_memo"]), 1)
                self.assertEqual(fin["logistics_overlap_memo"][0]["skipped_ledger_amount"], 650.0)
                self.assertEqual(fin["logistics_overlap_memo"][0]["kept_non_jd_amount"], 500.0)

                # 存货估调自动汇总各分仓：120 + (-30) = 90
                self.assertEqual(fin["inventory_adjust_policy"], "sum_warehouses")
                self.assertEqual(fin["inventory_adjust"], 90.0)
                self.assertEqual(fin["inventory_adjust_by_warehouse"], {"aosidi": 120.0, "wh01": -30.0})

                # 完整自然月不触发 PARTIAL_MONTH_RANGE 告警
                self.assertFalse(
                    any(w.get("code") == "PARTIAL_MONTH_RANGE" for w in stmt["meta"]["warnings"])
                )

                # 4) 增加公司级 override（warehouse_key='all'）→ 覆盖分仓汇总
                cdb.add(FinanceMonthAdjust(month="2026-10", warehouse_key="all", amount=200.0, remark="公司统一口径"))
                cdb.commit()
                stmt_ov = compute_management_profit_statement(
                    cdb, None, "all", "2026-10-01", "2026-10-31", include_ads=False
                )
                self.assertEqual(stmt_ov["finance"]["inventory_adjust_policy"], "override")
                self.assertEqual(stmt_ov["finance"]["inventory_adjust"], 200.0)

                # 5) 非完整自然月查询：不阻断，且在 meta.warnings 中提示
                stmt_part = compute_management_profit_statement(
                    cdb, None, "all", "2026-10-05", "2026-10-20", include_ads=False
                )
                self.assertTrue(stmt_part["ok"])
                self.assertTrue(
                    any(w.get("code") == "PARTIAL_MONTH_RANGE" for w in stmt_part["meta"]["warnings"])
                )
        finally:
            for p in patches:
                p.stop()

    # ---------------- P0-10 & P0-11: 写后缓存立即失效、会话隔离、不完整结果不缓存 ----------------
    def test_p0_10_and_11_cache_invalidation_session_isolation_and_meta(self):
        self._seed_rich_warehouse(self.wh1_maker, "2026-10")
        patches = self._patch_whs("wh01")
        for p in patches:
            p.start()
        try:
            with self.wh1_maker() as db:
                # 1) 先查一次 summary（进缓存）
                s1 = summary(date_from="2026-10-01", date_to="2026-10-31", wh="wh01",
                             exclude_other=1, exclude_brush=0, db=db, user=_DummyUser())
                self.assertTrue(s1["is_current"])
                self.assertIn("meta", s1)
                self.assertTrue(s1["meta"]["completeness"]["is_complete"])
                old_manual_exp = s1["manual_expense"]
                old_ver = s1["meta"]["data_version"]

                # 2) 通过 create_finance 写入一笔手工费用 ¥100 → 必须立即失效缓存！
                created = create_finance(
                    FinanceIn(type="expense", category="临时运费", amount=100.0, date="2026-10-20"),
                    db=db, user=_DummyUser(),
                )
                s2 = summary(date_from="2026-10-01", date_to="2026-10-31", wh="wh01",
                             exclude_other=1, exclude_brush=0, db=db, user=_DummyUser())
                self.assertAlmostEqual(s2["manual_expense"], old_manual_exp + 100.0, places=2)
                self.assertNotEqual(s2["meta"]["data_version"], old_ver)

                # 3) 通过 delete_finance 删除该费用 → 再次立即失效缓存！
                delete_finance(created["id"], db=db, user=_DummyUser())
                s3 = summary(date_from="2026-10-01", date_to="2026-10-31", wh="wh01",
                             exclude_other=1, exclude_brush=0, db=db, user=_DummyUser())
                self.assertAlmostEqual(s3["manual_expense"], old_manual_exp, places=2)

                # 4) 会话字段隔离：另一会话（current_key='aosidi'）查询同一缓存键 wh='wh01'，
                #    is_current 必须动态为 False，且 all_warehouses.current 动态为 'aosidi'
                with patch("app.routers.report.resolve_key", side_effect=lambda wh="": wh if wh in ("aosidi", "wh01") else "aosidi"):
                    s_other_user = summary(date_from="2026-10-01", date_to="2026-10-31", wh="wh01",
                                           exclude_other=1, exclude_brush=0, db=db, user=_DummyUser())
                    self.assertFalse(s_other_user["is_current"])
                    aw_other = all_warehouses(date_from="2026-10-01", date_to="2026-10-31",
                                              exclude_other=1, user=_DummyUser())
                    self.assertEqual(aw_other["current"], "aosidi")
                aw_wh1 = all_warehouses(date_from="2026-10-01", date_to="2026-10-31",
                                        exclude_other=1, user=_DummyUser())
                self.assertEqual(aw_wh1["current"], "wh01")

                # 5) cashflow meta 检查
                cf1 = _cashflow_one(db, "wh01", "2026-10-01", "2026-10-31")
                self.assertIn("meta", cf1)
                self.assertTrue(cf1["meta"]["completeness"]["is_complete"])
                cf_all = _cashflow_all("2026-10-01", "2026-10-31")
                self.assertEqual(cf_all["meta"]["completeness"]["expected_warehouses"], 2)
                self.assertEqual(cf_all["meta"]["completeness"]["loaded_warehouses"], 2)
        finally:
            for p in patches:
                p.stop()

    def test_p0_10_incomplete_result_not_cached_and_meta_propagated(self):
        """任一分仓失败时：meta.completeness.is_complete=False、透传 failed_warehouses，且不写入缓存。"""
        self._seed_rich_warehouse(self.wh1_maker, "2026-10")
        fail_aosidi = {"broken": True}

        def flaky_maker(key: str):
            if key == "aosidi" and fail_aosidi["broken"]:
                raise RuntimeError("模拟磁盘连接失败")
            return self._maker_for(key)

        patches = (
            *self._patch_whs("wh01"),
            patch("app.routers.report.get_sessionmaker", side_effect=flaky_maker),
            patch("app.finance.operating.get_sessionmaker", side_effect=flaky_maker),
        )
        for p in patches:
            p.start()
        try:
            # 第一次：aosidi 失败 → 返回不完整结果，meta 明确标记 partial + failed_warehouses
            r1 = all_warehouses(date_from="2026-10-01", date_to="2026-10-31", exclude_other=1, user=_DummyUser())
            self.assertFalse(r1["meta"]["completeness"]["is_complete"])
            self.assertEqual(r1["meta"]["completeness"]["expected_warehouses"], 2)
            self.assertEqual(r1["meta"]["completeness"]["loaded_warehouses"], 1)
            self.assertEqual(len(r1["meta"]["completeness"]["failed_warehouses"]), 1)
            self.assertEqual(r1["meta"]["completeness"]["failed_warehouses"][0]["key"], "aosidi")

            # 恢复 aosidi 后立即重查（未调 invalidate_finance）→ 必须拿到完整结果（证明不完整结果未被缓存！）
            fail_aosidi["broken"] = False
            r2 = all_warehouses(date_from="2026-10-01", date_to="2026-10-31", exclude_other=1, user=_DummyUser())
            self.assertTrue(r2["meta"]["completeness"]["is_complete"])
            self.assertEqual(r2["meta"]["completeness"]["loaded_warehouses"], 2)
            self.assertEqual(r2["meta"]["completeness"]["failed_warehouses"], [])
        finally:
            for p in patches:
                p.stop()

    # ---------------- P1-01: 轻量经营汇总引擎与 _summary_of 零误差 + 按月分组 + 利润表解耦重查询 ----------------
    def test_p1_01_lightweight_operating_matches_summary_exact_and_monthly(self):
        self._seed_rich_warehouse(self.central_maker, "2026-09")
        self._seed_rich_warehouse(self.wh1_maker, "2026-10")

        patches = self._patch_whs("wh01")
        for p in patches:
            p.start()
        try:
            # 1) 单仓对比：compute_operating_totals_one vs _summary_of 零误差
            for exclude_other in (True, False):
                with self.wh1_maker() as db:
                    heavy = _summary_of(db, "2026-10-01", "2026-10-31", "wh01", exclude_other=exclude_other)
                    light = compute_operating_totals_one(db, "2026-10-01", "2026-10-31", "wh01", exclude_other=exclude_other)
                    for field in (
                        "revenue", "cogs", "goods_cogs", "brush_cost",
                        "warehouse_in_freight", "warehouse_in_cogs",
                        "gross_profit", "net_profit", "expense",
                    ):
                        self.assertAlmostEqual(light[field], heavy[field], places=2, msg=f"单仓字段不一致: {field}")
                    self.assertEqual(light["order_count"], heavy["order_count"])
                    self.assertEqual(light["pack_costs"], heavy["pack_costs"])

            # 2) 全仓对比：compute_operating_totals_all vs _summary_all 零误差
            heavy_all = _summary_all("2026-09-01", "2026-10-31", exclude_other=True)
            light_all = compute_operating_totals_all("2026-09-01", "2026-10-31", exclude_other=True)
            for field in (
                "revenue", "cogs", "goods_cogs", "brush_cost",
                "warehouse_in_freight", "warehouse_in_cogs",
                "gross_profit", "net_profit",
            ):
                self.assertAlmostEqual(light_all[field], heavy_all[field], places=2, msg=f"全仓字段不一致: {field}")
            self.assertEqual(light_all["order_count"], heavy_all["order_count"])
            self.assertEqual(light_all["pack_costs"], heavy_all["pack_costs"])

            # 3) 按月分组函数 compute_monthly_operating_totals 与逐月汇总完全一致
            monthly = compute_monthly_operating_totals("2026-09-01", "2026-10-31", wh="all", exclude_other=True)
            self.assertEqual(sorted(monthly["months"].keys()), ["2026-09", "2026-10"])
            sep = compute_operating_totals_all("2026-09-01", "2026-09-30", exclude_other=True)
            oct_ = compute_operating_totals_all("2026-10-01", "2026-10-31", exclude_other=True)
            for ym, expected in (("2026-09", sep), ("2026-10", oct_)):
                got = monthly["months"][ym]
                for field in ("revenue", "cogs", "goods_cogs", "brush_cost", "gross_profit", "net_profit", "order_count"):
                    self.assertEqual(got[field], expected[field], msg=f"{ym} {field} 不一致")

            # 4) 验证 compute_management_profit_statement 不再调用重型 _summary_of / _summary_all
            with self.central_maker() as cdb:
                with patch("app.routers.report._summary_all", side_effect=AssertionError("不应调用 _summary_all")), \
                     patch("app.routers.report._summary_of", side_effect=AssertionError("不应调用 _summary_of")):
                    stmt = compute_management_profit_statement(
                        cdb, None, "all", "2026-10-01", "2026-10-31", include_ads=False
                    )
                    self.assertAlmostEqual(stmt["operating"]["revenue"], oct_["revenue"], places=2)
                    self.assertAlmostEqual(stmt["operating"]["cogs"], oct_["cogs"], places=2)
                    self.assertAlmostEqual(stmt["operating"]["goods_cogs"], oct_["goods_cogs"], places=2)
                    self.assertEqual(stmt["operating"]["order_count"], oct_["order_count"])

            # 5) 验证 profit_statement 路由使用精确自然月末日（2026-11 -> 2026-11-30 而非 2026-11-31）
            with self.wh1_maker() as db:
                res_nov = profit_statement(month="2026-11", wh="all", include_ads=0, db=db, user=_DummyUser())
                self.assertEqual(res_nov["range"]["date_from"], "2026-11-01")
                self.assertEqual(res_nov["range"]["date_to"], "2026-11-30")
                self.assertIn("meta", res_nov)
        finally:
            for p in patches:
                p.stop()


if __name__ == "__main__":
    unittest.main()
