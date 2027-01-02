"""统一财务报表 v2（利润树、包材二级穿透）与 5 大会计/快照高危 bug 回归测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base
from app.finance import cache as fin_cache
from app.finance import snapshot as snap
from app.finance.classification import (
    aggregate_material_groups,
    classify_material_subcategory,
    summarize_unit_quantities,
)
from app.finance.overview import compute_executive_overview, compute_finance_trends
from app.finance.profit import (
    compute_express_reconciliation_delta,
    compute_purchase_coverage,
    is_packing_labor_entry,
)
from app.finance.profit_tree import compute_profit_tree
from app.initdb import _EXTRA_COLUMNS, ensure_columns
from app.models import (
    AdDailySpend,
    ExpressBillBatch,
    Inbound,
    LedgerEntry,
    Outbound,
    OutboundLine,
    Product,
    StockLossClosure,
    StockMovement,
    WarehouseIn,
)
from app.routers import report as report_router


def _file_sessionmaker(db_path: Path):
    eng = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    return eng, sessionmaker(bind=eng, autoflush=False, autocommit=False)


class TestMaterialClassification(unittest.TestCase):
    def test_priority_rules_and_manual_override(self):
        # 复合关键词优先级：纸箱标签 -> label（不能误判为 carton）
        r1 = classify_material_subcategory("6号纸箱标签贴纸")
        self.assertEqual((r1["code"], r1["name"], r1["source"]), ("label", "标签面单", "rule"))

        # 保温铝箔袋 -> insulation（不能误判为 inner_bag）
        r2 = classify_material_subcategory("保温铝箔袋大号")
        self.assertEqual((r2["code"], r2["name"], r2["source"]), ("insulation", "保温材料", "rule"))

        # 普通纸箱 / 泡沫箱 / 冰袋
        self.assertEqual(classify_material_subcategory("6号纸箱")["code"], "carton")
        self.assertEqual(classify_material_subcategory("中号泡沫箱")["code"], "foam_box")
        self.assertEqual(classify_material_subcategory("400g冰袋")["code"], "coolant")

        # 显式手动 sub_category_code 覆盖自动关键词
        r3 = classify_material_subcategory("特种包装盒", manual_code="carton")
        self.assertEqual((r3["code"], r3["name"], r3["source"]), ("carton", "纸箱", "manual"))

    def test_strict_unit_summation_and_screenshot2_carton_math(self):
        # 混合单位绝不相加
        mixed = summarize_unit_quantities([
            {"qty": 100, "unit": "个", "amount": 90.0},
            {"qty": 50, "unit": "个", "amount": 45.0},
            {"qty": 20, "unit": "卷", "amount": 60.0},
        ])
        self.assertEqual(len(mixed), 2)
        by_u = {x["unit"]: x for x in mixed}
        self.assertEqual(by_u["个"]["quantity"], 150.0)
        self.assertAlmostEqual(by_u["个"]["amount"], 135.0, places=2)
        self.assertEqual(by_u["卷"]["quantity"], 20.0)
        self.assertAlmostEqual(by_u["卷"]["amount"], 60.0, places=2)

        # 截图2的 10 个纸箱 SKU 精确核算：29,951 个 / ¥22,845.48 / 加权均价 ¥0.7628/个
        carton_skus = [
            {"name": "6号纸箱", "kind": "包材", "qty": 9505, "unit": "个", "amount": 9144.75, "movement_count": 9000},
            {"name": "7号纸箱", "kind": "包材", "qty": 6889, "unit": "个", "amount": 4133.40, "movement_count": 6500},
            {"name": "5号纸箱", "kind": "包材", "qty": 4305, "unit": "个", "amount": 4074.50, "movement_count": 4200},
            {"name": "9号纸箱", "kind": "包材", "qty": 3992, "unit": "个", "amount": 1996.00, "movement_count": 3900},
            {"name": "8号纸箱", "kind": "包材", "qty": 3312, "unit": "个", "amount": 1821.60, "movement_count": 3300},
            {"name": "4号纸箱", "kind": "包材", "qty": 930, "unit": "个", "amount": 1081.40, "movement_count": 930},
            {"name": "11号纸箱", "kind": "包材", "qty": 665, "unit": "个", "amount": 199.50, "movement_count": 665},
            {"name": "3号纸箱", "kind": "包材", "qty": 176, "unit": "个", "amount": 333.40, "movement_count": 176},
            {"name": "10号纸箱", "kind": "包材", "qty": 141, "unit": "个", "amount": 46.53, "movement_count": 141},
            {"name": "9号纸箱空白", "kind": "包材", "qty": 36, "unit": "个", "amount": 14.40, "movement_count": 36},
        ]
        groups = aggregate_material_groups(carton_skus)
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g["code"], "carton")
        self.assertEqual(g["primary_quantity"], 29951.0)
        self.assertEqual(g["primary_unit"], "个")
        self.assertAlmostEqual(g["amount"], 22845.48, places=2)
        self.assertAlmostEqual(g["weighted_unit_cost"], round(22845.48 / 29951.0, 4), places=4)


class TestExpressAndLaborReconciliationRules(unittest.TestCase):
    def test_tc_storage_bill_never_wipes_out_outbound_express(self):
        # 仅导入 5,000 元 TC 仓储账单时，不能冲抵 200,000 元直发快递预估！
        res = compute_express_reconciliation_delta(
            est_outbound_express=200000.0,
            est_warehouse_in_freight=10000.0,
            delivery_actual=0.0,
            has_delivery_bill=False,
            transfer_actual=0.0,
            has_transfer_bill=False,
            storage_actual=5000.0,
            has_storage_bill=True,
            generic_bill_actual=0.0,
            has_generic_bill=False,
            jd_ledger_actual=0.0,
            non_jd_ledger_actual=0.0,
        )
        self.assertAlmostEqual(res["express_diff"], 5000.0, places=2)
        self.assertFalse(res["express_fully_covered"])
        self.assertAlmostEqual(res["breakdown"]["delivery_diff"], 0.0, places=2)
        self.assertAlmostEqual(res["breakdown"]["storage_actual"], 5000.0, places=2)

    def test_delivery_bill_offsets_only_outbound_express(self):
        res = compute_express_reconciliation_delta(
            est_outbound_express=200000.0,
            est_warehouse_in_freight=10000.0,
            delivery_actual=195000.0,
            has_delivery_bill=True,
            transfer_actual=0.0,
            has_transfer_bill=False,
            storage_actual=2000.0,
            has_storage_bill=True,
            generic_bill_actual=0.0,
            has_generic_bill=False,
            jd_ledger_actual=0.0,
            non_jd_ledger_actual=1200.0,
        )
        # delivery_diff = -5000, storage = +2000, non_jd = +1200 -> net = -1800
        self.assertAlmostEqual(res["express_diff"], -1800.0, places=2)
        # 因为 est_warehouse_in_freight=10000 尚未导入 transfer 账单，所以 express_fully_covered 应为 False
        self.assertFalse(res["express_fully_covered"])
        self.assertAlmostEqual(res["breakdown"]["transfer_diff"], 0.0, places=2)

        # 同时导入 transfer 账单后才算完全覆盖
        res_full = compute_express_reconciliation_delta(
            est_outbound_express=200000.0,
            est_warehouse_in_freight=10000.0,
            delivery_actual=195000.0,
            has_delivery_bill=True,
            transfer_actual=10500.0,
            has_transfer_bill=True,
        )
        self.assertTrue(res_full["express_fully_covered"])
        self.assertAlmostEqual(res_full["express_diff"], -4500.0, places=2)

    def test_hq_salary_is_not_packing_labor(self):
        hq_entry = LedgerEntry(
            date="2026-10-25",
            direction="expense",
            nature="labor_settle",
            category="总部运营工资",
            amount=30000.0,
            scope_type="hq",
            warehouse_key="hq",
            remark="10月运营与客服工资",
        )
        wh_pack_entry = LedgerEntry(
            date="2026-10-25",
            direction="expense",
            nature="labor_settle",
            category="打包工资",
            amount=8000.0,
            scope_type="warehouse",
            warehouse_key="wh01",
            remark="10月分仓打包人工",
        )
        wh_ops_entry = LedgerEntry(
            date="2026-10-25",
            direction="expense",
            nature="labor_settle",
            category="运营工资",
            amount=6000.0,
            scope_type="warehouse",
            warehouse_key="wh01",
            remark="分仓管理岗运营工资",
        )
        self.assertFalse(is_packing_labor_entry(hq_entry))
        self.assertTrue(is_packing_labor_entry(wh_pack_entry))
        self.assertFalse(is_packing_labor_entry(wh_ops_entry))


class TestFinanceV2ProfitTreeEndToEnd(unittest.TestCase):
    def setUp(self):
        fin_cache.clear_all_finance_caches()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.wh1_path = self.tmp_dir / "wh01.db"
        self.wh2_path = self.tmp_dir / "wh02.db"
        self.snap_path = self.tmp_dir / "finance_snapshot.db"

        self.eng1, self.maker1 = _file_sessionmaker(self.wh1_path)
        self.eng2, self.maker2 = _file_sessionmaker(self.wh2_path)
        self.warehouses = [
            {"key": "wh01", "name": "昆明测试仓"},
            {"key": "wh02", "name": "薯条测试仓"},
        ]

        self._orig_snap_path = snap.SNAPSHOT_PATH
        self._orig_snap_enabled = snap.FINANCE_SNAPSHOT_ENABLED
        snap.SNAPSHOT_PATH = self.snap_path
        snap.FINANCE_SNAPSHOT_ENABLED = True
        with snap._LOCK:
            for conn in snap._CHECK_CONNS.values():
                try:
                    conn.close()
                except Exception:
                    pass
            snap._CHECK_CONNS.clear()
            snap._LAST_DV.clear()
            snap._DIRTY_DOMAINS.clear()

        self._seed_data()

    def tearDown(self):
        with snap._LOCK:
            for conn in snap._CHECK_CONNS.values():
                try:
                    conn.close()
                except Exception:
                    pass
            snap._CHECK_CONNS.clear()
            snap._LAST_DV.clear()
            snap._DIRTY_DOMAINS.clear()
        snap.SNAPSHOT_PATH = self._orig_snap_path
        snap.FINANCE_SNAPSHOT_ENABLED = self._orig_snap_enabled
        self.eng1.dispose()
        self.eng2.dispose()
        self.tmp.cleanup()

    def _maker_for(self, key: str):
        if key in ("wh01", "aosidi"):
            return self.maker1
        if key == "wh02":
            return self.maker2
        raise RuntimeError(f"unknown warehouse {key}")

    def _wh_name(self, key: str) -> str:
        return {"wh01": "昆明测试仓", "wh02": "薯条测试仓", "hq": "公司总部"}.get(key, key)

    def _db_file_for(self, key: str):
        if key == "wh01":
            return self.wh1_path
        if key == "wh02":
            return self.wh2_path
        return None

    def _patch_stack(self):
        return [
            patch("app.finance.snapshot.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.snapshot.get_warehouses", return_value=self.warehouses),
            patch("app.finance.snapshot._wh_db_file", side_effect=self._db_file_for),
            patch("app.finance.operating.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.operating.get_warehouses", return_value=self.warehouses),
            patch("app.finance.operating.current_warehouse_name", side_effect=self._wh_name),
            patch("app.finance.overview.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.overview.get_warehouses", return_value=self.warehouses),
            patch("app.finance.overview.current_warehouse_name", side_effect=self._wh_name),
            patch("app.finance.profit.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.profit_tree.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.profit_tree.get_warehouses", return_value=self.warehouses),
            patch("app.finance.profit_tree.current_warehouse_name", side_effect=self._wh_name),
            patch("app.finance.profit_tree.key_exists", side_effect=lambda k: k in ("wh01", "wh02", "aosidi")),
            patch("app.finance.profit_tree._fetch_jdfenxi_channel_spend", return_value=None),
            patch("app.finance.profit_tree._fetch_warehouse_sku_ad_spend", return_value=None),
            patch("app.routers.ad_local.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.report.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.report.get_warehouses", return_value=self.warehouses),
            patch("app.routers.report.current_warehouse_name", side_effect=self._wh_name),
        ]

    def _seed_data(self):
        # wh01（同时作为中央账套 aosidi/DEFAULT_WAREHOUSE_KEY）：
        # - 1 笔正常直发出库单：销售收入 1000，商品本体成本 400，6号纸箱 100个(¥90)，冰袋 50个(¥25)，快递预估 80，打包人工 30
        # - 1 笔入仓送货单：送货额 5000，货品成本 2500，入仓运费 200，入仓随货纸箱 200个(¥180)
        # - 1 笔未付采购单：600（检验资金健康条应付挂账）
        # - 中央管理账：
        #   * HQ 采货 4000（用于检验单仓 coverage 不串进 HQ！）
        #   * wh01 采货 500
        #   * HQ 运营工资 3000（不冲抵分仓打包人工！）
        #   * wh01 打包工资 40（仅冲抵 wh01 预估打包人工 30 -> 差额 +10）
        #   * 广告充值 10000（asset_transfer -> 不扣减经营净利！）
        #   * 当期水电 200（period_expense）
        #   * 残次品变现 150 + 采购退货退款 300（后者必须排除！）
        #   * 京东 TC 仓储账单 120（不冲抵直发快递 80！）
        #   * 本地广告实际消耗 100
        #   * 盘点结转：total_loss=500, gain_offset=200, net_loss=300
        with self.maker1() as db:
            p_veg = Product(name="测试红椒", category="蔬菜", product_type="stock", base_unit="克", default_unit="公斤", conversions={"克": 1, "公斤": 1000})
            p_box = Product(name="6号纸箱", category="包材", product_type="stock", base_unit="个", default_unit="个", conversions={"个": 1})
            p_ice = Product(name="400g冰袋", category="包材", product_type="stock", base_unit="个", default_unit="个", conversions={"个": 1})
            p_exp = Product(name="京东快递费", category="快递", product_type="stock", base_unit="单", default_unit="单", conversions={"单": 1})
            p_lab = Product(name="仓库打包人工", category="人工", product_type="stock", base_unit="单", default_unit="单", conversions={"单": 1})
            db.add_all([p_veg, p_box, p_ice, p_exp, p_lab])
            db.flush()

            ob = Outbound(
                code="CK-2026-10-001",
                date="2026-10-15",
                customer="测试自营旗舰店",
                import_group="JST-001",
                remark="聚水潭导入",
                pay_status="paid",
                total_amount=1000.0,
                total_cogs=625.0,
                adjust_amount=0.0,
            )
            db.add(ob)
            db.flush()

            db.add_all([
                OutboundLine(outbound_id=ob.id, product_id=p_veg.id, line_type="sale", quantity=100, unit="公斤", quantity_base=100000, unit_price=10.0, amount=1000.0, gross_sales=1050.0, cogs=400.0),
                OutboundLine(outbound_id=ob.id, product_id=p_box.id, line_type="pack", quantity=100, unit="个", quantity_base=100, unit_price=0.0, amount=0.0, cogs=90.0),
                OutboundLine(outbound_id=ob.id, product_id=p_ice.id, line_type="pack", quantity=50, unit="个", quantity_base=50, unit_price=0.0, amount=0.0, cogs=25.0),
                OutboundLine(outbound_id=ob.id, product_id=p_exp.id, line_type="pack", quantity=10, unit="单", quantity_base=10, unit_price=0.0, amount=0.0, cogs=80.0),
                OutboundLine(outbound_id=ob.id, product_id=p_lab.id, line_type="pack", quantity=10, unit="单", quantity_base=10, unit_price=0.0, amount=0.0, cogs=30.0),
            ])

            # 手动出库（gross_sales=0.0 兜底验证：不应算出负扣点）
            ob_manual = Outbound(
                code="CK-2026-10-002",
                date="2026-10-16",
                customer="线下客户",
                import_group="",
                remark="手动建单",
                pay_status="paid",
                total_amount=200.0,
                total_cogs=80.0,
                adjust_amount=0.0,
            )
            db.add(ob_manual)
            db.flush()
            db.add(
                OutboundLine(outbound_id=ob_manual.id, product_id=p_veg.id, line_type="sale", quantity=20, unit="公斤", quantity_base=20000, unit_price=10.0, amount=200.0, gross_sales=0.0, cogs=80.0)
            )

            # 库存流水（pack_out）
            db.add_all([
                StockMovement(date="2026-10-15", product_id=p_box.id, move_type="pack_out", quantity_base=-100.0, amount=90.0, ref_type="outbound", ref_id=ob.id),
                StockMovement(date="2026-10-15", product_id=p_ice.id, move_type="pack_out", quantity_base=-50.0, amount=25.0, ref_type="outbound", ref_id=ob.id),
            ])

            # 入仓送货记录 + 入仓随货纸箱流水
            wi = WarehouseIn(
                code="RC-2026-10-001",
                date="2026-10-16",
                product_name="测试红椒入仓",
                quantity=100.0,
                unit_price=50.0,
                amount=5000.0,
                cogs=2500.0,
                freight_total=200.0,
                pack_cost=180.0,
                fixed_total=0.0,
                pay_status="paid",
            )
            db.add(wi)
            db.flush()
            db.add(
                StockMovement(date="2026-10-16", product_id=p_box.id, move_type="pack_out", quantity_base=-200.0, amount=180.0, ref_type="warehouse_in", ref_id=wi.id)
            )

            # 一笔已付采购 + 一笔未付采购
            db.add_all([
                Inbound(code="RK-PAID", date="2026-10-10", product_id=p_veg.id, supplier="菜农A", quantity=50, unit="公斤", quantity_base=50000, unit_price=10.0, total_amount=500.0, pay_status="paid"),
                Inbound(code="RK-UNPAID", date="2026-10-18", product_id=p_veg.id, supplier="菜农B", quantity=60, unit="公斤", quantity_base=60000, unit_price=10.0, total_amount=600.0, pay_status="unpaid"),
            ])

            # 中央管理账分录
            db.add_all([
                LedgerEntry(date="2026-10-10", direction="expense", nature="goods_purchase", category="采购货款", amount=500.0, scope_type="warehouse", warehouse_key="wh01", pay_status="paid"),
                LedgerEntry(date="2026-10-11", direction="expense", nature="goods_purchase", category="总部统一采货", amount=4000.0, scope_type="hq", warehouse_key="hq", pay_status="paid"),
                LedgerEntry(date="2026-10-20", direction="expense", nature="labor_settle", category="总部运营工资", amount=3000.0, scope_type="hq", warehouse_key="hq", pay_status="paid"),
                LedgerEntry(date="2026-10-21", direction="expense", nature="labor_settle", category="打包工资", amount=40.0, scope_type="warehouse", warehouse_key="wh01", pay_status="paid"),
                LedgerEntry(date="2026-10-12", direction="expense", nature="asset_transfer", category="广告费充值", amount=10000.0, scope_type="hq", warehouse_key="hq", pay_status="paid"),
                LedgerEntry(date="2026-10-14", direction="expense", nature="period_expense", category="水电费", amount=200.0, scope_type="warehouse", warehouse_key="wh01", pay_status="paid"),
                LedgerEntry(date="2026-10-19", direction="income", nature="defect_recovery", category="残次品变现", amount=150.0, scope_type="warehouse", warehouse_key="wh01", pay_status="paid"),
                LedgerEntry(date="2026-10-19", direction="income", nature="defect_recovery", category="采购退货退款", amount=300.0, scope_type="warehouse", warehouse_key="wh01", pay_status="paid", remark="入库退货退款"),
            ])

            # 京东 TC 仓储账单（bill_type='storage'，实付 120）
            db.add(ExpressBillBatch(settle_month="2026-10", bill_type="storage", filename="TC仓储账单.xlsx", total_actual=120.0, row_count=5))

            # 本地广告实际消耗 100
            db.add(AdDailySpend(date="2026-10-15", warehouse_key="wh01", account_key="shop1", account_label="旗舰店", channel="jzt", spend=100.0))

            # 盘点已结转（net_loss=300，而不是 loss_value=500）
            db.add(StockLossClosure(month="2026-10", warehouse_key="wh01", loss_value=500.0, gain_value=200.0, net_loss=300.0, operator="tester"))
            db.commit()

        # wh02：1 笔正常直发出库单，打包人工预估 50（wh02 未录打包工资，绝不能被 wh01 的打包工资冲抵！）
        with self.maker2() as db:
            p_fries = Product(name="测试薯条", category="干货", product_type="stock", base_unit="克", default_unit="公斤", conversions={"克": 1, "公斤": 1000})
            p_lab2 = Product(name="分仓打包人工", category="人工", product_type="stock", base_unit="单", default_unit="单", conversions={"单": 1})
            db.add_all([p_fries, p_lab2])
            db.flush()
            ob2 = Outbound(code="CK2-2026-10-001", date="2026-10-15", customer="测试自营旗舰店", import_group="JST-002", remark="聚水潭导入", pay_status="paid", total_amount=500.0, total_cogs=250.0)
            db.add(ob2)
            db.flush()
            db.add_all([
                OutboundLine(outbound_id=ob2.id, product_id=p_fries.id, line_type="sale", quantity=50, unit="公斤", quantity_base=50000, unit_price=10.0, amount=500.0, gross_sales=520.0, cogs=200.0),
                OutboundLine(outbound_id=ob2.id, product_id=p_lab2.id, line_type="pack", quantity=10, unit="单", quantity_base=10, unit_price=0.0, amount=0.0, cogs=50.0),
            ])
            db.commit()

    def test_single_wh_purchase_coverage_excludes_hq(self):
        with patch("app.finance.profit.get_sessionmaker", side_effect=self._maker_for):
            with self.maker1() as cdb:
                cov_wh1 = compute_purchase_coverage(["wh01"], "2026-10-01", "2026-10-31", cdb)
                self.assertAlmostEqual(cov_wh1["ledger_goods_purchase"], 500.0, places=2)
                self.assertAlmostEqual(cov_wh1["expected_paid_purchase"], 500.0, places=2)
                self.assertAlmostEqual(cov_wh1["purchase_coverage_rate"], 100.0, places=1)

                cov_all = compute_purchase_coverage(["wh01", "wh02"], "2026-10-01", "2026-10-31", cdb)
                # 全仓合并包含 HQ 的 4000 + wh01 的 500
                self.assertAlmostEqual(cov_all["ledger_goods_purchase"], 4500.0, places=2)

    def test_per_domain_snapshot_dirty_flags(self):
        with patch("app.finance.snapshot.get_sessionmaker", side_effect=self._maker_for), \
             patch("app.finance.snapshot.get_warehouses", return_value=self.warehouses), \
             patch("app.finance.snapshot._wh_db_file", side_effect=self._db_file_for):
            snap.mark_warehouse_dirty("wh01")
            self.assertEqual(snap._DIRTY_DOMAINS.get("wh01"), {"op", "basis", "cash"})
            # 仅刷新 op 域，basis 与 cash 必须仍保持脏标记！
            snap.sync_warehouse("wh01", domains=("op",))
            self.assertNotIn("op", snap._DIRTY_DOMAINS.get("wh01", set()))
            self.assertIn("basis", snap._DIRTY_DOMAINS.get("wh01", set()))
            self.assertIn("cash", snap._DIRTY_DOMAINS.get("wh01", set()))

    def test_inventory_consumption_and_material_ledger_exclude_delivery(self):
        patches = self._patch_stack()
        for p in patches:
            p.start()
        try:
            cons = report_router._inventory_consumption_all("2026-10-01", "2026-10-31", exclude_delivery=True)
            groups = {g["code"]: g for g in cons["material_groups"]}
            # exclude_delivery=True 时只含直发的 100 个 6号纸箱（¥90），不含入仓送货的 200 个（¥180）！
            self.assertIn("carton", groups)
            self.assertEqual(groups["carton"]["primary_quantity"], 100.0)
            self.assertAlmostEqual(groups["carton"]["amount"], 90.0, places=2)
            self.assertIn("coolant", groups)
            self.assertEqual(groups["coolant"]["primary_quantity"], 50.0)

            # 不排除送货时含 100 + 200 = 300 个 6号纸箱（¥270）
            cons_inc = report_router._inventory_consumption_all("2026-10-01", "2026-10-31", exclude_delivery=False)
            groups_inc = {g["code"]: g for g in cons_inc["material_groups"]}
            self.assertEqual(groups_inc["carton"]["primary_quantity"], 300.0)
            self.assertAlmostEqual(groups_inc["carton"]["amount"], 270.0, places=2)

            # 包材逐笔流水穿透 API
            ledger = report_router.inventory_material_ledger(
                date_from="2026-10-01",
                date_to="2026-10-31",
                wh="all",
                sub_category_code="carton",
                exclude_delivery=True,
                user=None,
            )
            self.assertEqual(len(ledger["items"]), 1)
            self.assertEqual(ledger["items"][0]["product_name"], "6号纸箱")
            self.assertEqual(ledger["items"][0]["quantity"], 100.0)
        finally:
            for p in patches:
                p.stop()

    def test_profit_tree_all_four_views_and_exact_arithmetic(self):
        patches = self._patch_stack()
        for p in patches:
            p.start()
        try:
            # 1) direct（直发经营，默认）：彻底不含入仓送货 5000！
            d_direct = compute_profit_tree("2026-10-01", "2026-10-31", wh="all", business_view="direct")
            k = d_direct["kpis"]
            # 净收入 = wh01(1000 + 手动200) + wh02(500) = 1700（绝不含入仓送货 5000）
            self.assertAlmostEqual(k["revenue"], 1700.0, places=2)
            # 未扣点收入拆分与守恒：聚水潭 1050+520=1570（扣点 70），手动 200（gross_sales=0 不产生负扣点）
            self.assertAlmostEqual(k["jst_gross_revenue"], 1570.0, places=2)
            self.assertAlmostEqual(k["jst_net_revenue"], 1500.0, places=2)
            self.assertAlmostEqual(k["jst_deduction"], 70.0, places=2)
            self.assertEqual(k["jst_order_count"], 2)
            self.assertAlmostEqual(k["other_direct_gross_revenue"], 200.0, places=2)
            self.assertAlmostEqual(k["platform_deduction"], 70.0, places=2)
            self.assertAlmostEqual(k["gross_revenue"], 1770.0, places=2)
            self.assertAlmostEqual(k["gross_revenue"] - k["platform_deduction"], k["revenue"], places=2)

            # 平台扣点树检查（店铺 -> 品类）
            ded_node = next(n for n in d_direct["nodes"] if n["id"] == "platform_deduction")
            self.assertAlmostEqual(ded_node["amount"], -70.0, places=2)
            self.assertEqual(len(ded_node["children"]), 1)
            shop_node = ded_node["children"][0]
            self.assertEqual(shop_node["label"], "测试自营旗舰店")
            self.assertAlmostEqual(shop_node["amount"], -70.0, places=2)
            cat_map = {c["label"]: c for c in shop_node["children"]}
            self.assertIn("蔬菜", cat_map)
            self.assertIn("干货", cat_map)
            self.assertAlmostEqual(cat_map["蔬菜"]["amount"], -50.0, places=2)
            self.assertAlmostEqual(cat_map["蔬菜"]["rate_pct"], round(50.0 / 1050.0 * 100.0, 2), places=2)
            self.assertAlmostEqual(cat_map["干货"]["amount"], -20.0, places=2)
            self.assertAlmostEqual(cat_map["干货"]["rate_pct"], round(20.0 / 520.0 * 100.0, 2), places=2)

            # 商品本体成本 = 400 + 80 + 200 = 680
            # 履约成本 = 包材(90+25=115) + 快递(80) + 人工(30+50=80) = 275
            # 履约后毛利 = 1700 - 680 - 275 = 745
            self.assertAlmostEqual(k["fulfillment_gross_profit"], 745.0, places=2)
            # 广告消耗 = 100（10,000 广告充值被隔离在 asset_transfer）-> 广告后贡献利润 = 645
            self.assertAlmostEqual(k["ad_spend"], 100.0, places=2)
            self.assertAlmostEqual(k["post_ad_profit"], 645.0, places=2)
            # 期间费用 = 水电 200 + 总部工资 3000 = 3200
            # 估实调差：
            #   - 快递：direct 视角不含 TC storage(120) 且无 delivery 账单 -> express_diff = 0
            #   - 打包人工：wh01 实发 40 vs wh01 预估 30 -> labor_diff = +10（wh02 预估 50 保持不被冲抵）
            # 其他经营净额：有效残次品变现 150（300采购退货退款已排除！） - 盘点 net_loss 300 = -150
            # 经营核算净利 = 645 - 3200 - 10 - 150 = -2715
            self.assertAlmostEqual(k["operating_net_profit"], -2715.0, places=2)

            # 包材穿透节点检查：纸箱 100 个 ¥90，冰袋 50 个 ¥25
            mat_node = next(n for n in d_direct["nodes"] if n["id"] == "material")
            mat_kids = {c["id"]: c for c in mat_node["children"]}
            self.assertIn("material.carton", mat_kids)
            self.assertEqual(mat_kids["material.carton"]["quantity"], 100.0)
            self.assertAlmostEqual(mat_kids["material.carton"]["amount"], -90.0, places=2)
            self.assertEqual(mat_kids["material.carton"]["children"][0]["label"], "6号纸箱")

            # 资金健康校验条：10,000 广告充值安全隔离，600 未付应付可见
            ch = d_direct["cash_health"]
            self.assertAlmostEqual(ch["asset_transfer_total"], 10000.0, places=2)
            self.assertAlmostEqual(ch["unpaid_payables"], 600.0, places=2)

            # 2) company（公司合并）：未同步京东成交时绝不拿 5000 送货额冒充成交，同时计入 TC 仓储 120
            d_comp = compute_profit_tree("2026-10-01", "2026-10-31", wh="all", business_view="company")
            self.assertAlmostEqual(d_comp["kpis"]["revenue"], 1700.0, places=2)
            self.assertTrue(any("送货额冒充成交" in g["text"] for g in d_comp["gaps"]))
            # company 视图含 TC storage 120，所以净利 = -2715 - 120 = -2835
            self.assertAlmostEqual(d_comp["kpis"]["operating_net_profit"], -2835.0, places=2)

            # 3) delivery_reference（送货备查）：包含 5000 入仓送货额
            d_del = compute_profit_tree("2026-10-01", "2026-10-31", wh="all", business_view="delivery_reference")
            self.assertAlmostEqual(d_del["kpis"]["revenue"], 6700.0, places=2)

            # 4) jd_deal（京东入仓独立视角）：不混入直发 1700
            d_jd = compute_profit_tree("2026-10-01", "2026-10-31", wh="all", business_view="jd_deal")
            self.assertAlmostEqual(d_jd["kpis"]["revenue"], 5000.0, places=2)
            self.assertAlmostEqual(d_jd["kpis"]["platform_deduction"], 0.0, places=2)
        finally:
            for p in patches:
                p.stop()

    def test_extra_columns_includes_sub_category_code_and_migrates_legacy_db(self):
        col_names = [c[0] for c in _EXTRA_COLUMNS.get("products", ())]
        self.assertIn("sub_category_code", col_names)
        legacy_path = self.tmp_dir / "legacy_wh.db"
        eng = create_engine(f"sqlite:///{legacy_path.as_posix()}", connect_args={"check_same_thread": False})
        try:
            with eng.begin() as conn:
                conn.execute(text("CREATE TABLE products (id INTEGER PRIMARY KEY, name VARCHAR(128))"))
            Base.metadata.create_all(bind=eng)
            ensure_columns(eng)
            with eng.connect() as conn:
                cols = [r[1] for r in conn.execute(text("PRAGMA table_info(products)")).fetchall()]
            self.assertIn("sub_category_code", cols)
        finally:
            eng.dispose()

    def test_ad_channel_breakdown_and_jdfenxi_fallback_supplement(self):
        # 在本地库追加 1 天 CPS (¥40) 与 1 天线下推广 (¥15)；原有 JZT 仅 1/31 天 (¥100)
        with self.maker1() as db:
            db.add_all([
                AdDailySpend(date="2026-10-15", warehouse_key="wh01", account_key="shop1", account_label="旗舰店", channel="cps", spend=40.0),
                AdDailySpend(date="2026-10-15", warehouse_key="wh01", account_key="offline", account_label="线下", channel="offline", spend=15.0),
            ])
            db.commit()

        def fake_fetch(kind, d_from, d_to):
            if kind == "jzt":
                return {
                    "ok": True,
                    "total": 500.0,
                    "accounts": [{"key": "shop1", "label": "旗舰店", "total": 500.0, "covered_days": 31}],
                }
            return None

        patches = [p for p in self._patch_stack()]
        for p in patches:
            p.start()
        try:
            with patch("app.finance.profit_tree._fetch_jdfenxi_channel_spend", side_effect=fake_fetch):
                res = compute_profit_tree("2026-10-01", "2026-10-31", wh="all", business_view="direct")
            k = res["kpis"]
            # JZT 被完整 31 天缓存 (500) 替换而非叠加 (100+500)，CPS (40) 与线下 (15) 完整保留
            self.assertAlmostEqual(k["ad_jzt"], 500.0, places=2)
            self.assertAlmostEqual(k["ad_cps"], 40.0, places=2)
            self.assertAlmostEqual(k["ad_offline"], 15.0, places=2)
            self.assertAlmostEqual(k["ad_spend"], 555.0, places=2)
            self.assertEqual(k["ad_jzt_days"], 31)
            self.assertEqual(k["ad_cps_days"], 1)
            # 缺口条精准指出 CPS 仅覆盖 1/31 天，不被 JZT 的 31/31 掩盖
            self.assertTrue(any("CPS仅覆盖 1/31 天" in g["text"] for g in res["gaps"]))
            # 利润树 ad_spend 节点写明京准通 + CPS + 线下
            ad_node = next(n for n in res["nodes"] if n["id"] == "ad_spend")
            self.assertIn("京准通 ¥500.00 + CPS ¥40.00 + 线下 ¥15.00", ad_node["note"])
            self.assertAlmostEqual(ad_node["amount"], -555.0, places=2)
        finally:
            for p in patches:
                p.stop()

    def test_ad_profit_summary_combines_profit_tree_and_warehouse_deal_actuals(self):
        from app.routers import adprofit as ap

        fin_cache.clear_all_finance_caches()
        patches = list(self._patch_stack())
        patches.extend([
            patch("app.routers.adprofit._heavy_cached", side_effect=lambda k, fn, **kw: fn()),
            patch("app.finance.cache.heavy_cached", side_effect=lambda k, fn, **kw: fn()),
            patch("app.routers.adprofit._warehouse_skus", return_value={"WH-SKU-1": "测试入仓红椒"}),
            patch("app.routers.adprofit._code_aliases", return_value={}),
            patch(
                "app.routers.adprofit._profit_for_range",
                return_value=(
                    {
                        "WH-SKU-1": {"sku": "WH-SKU-1", "name": "测试入仓红椒", "qty": 120.0, "arrival": 3000.0, "gross": 900.0},
                        "UNMAPPED-SKU": {"sku": "UNMAPPED-SKU", "name": "未建档品", "qty": 50.0, "arrival": 9999.0, "gross": 5000.0},
                    },
                    [],
                    ["2026-10-01~2026-10-31"],
                ),
            ),
            patch(
                "app.routers.adprofit._spend_part",
                side_effect=lambda kind, s, e, r: {
                    "ok": True,
                    "error": None,
                    "total": 40.0 if kind == "cps" else 200.0,
                    "accounts": [{"key": "shop1", "label": "旗舰店", "total": 40.0 if kind == "cps" else 200.0, "gaps": []}],
                    "source": "activity_orders" if kind == "cps" else "cache",
                    "source_label": "团长活动" if kind == "cps" else "花费一览缓存",
                },
            ),
            patch("app.routers.adprofit._load_accounts", return_value=[{"key": "shop1", "label": "旗舰店"}]),
            patch("app.routers.adprofit._summary_all", return_value={
                "warehouse": {"key": "all", "name": "全仓合计"},
                "is_all": True,
                "revenue": 6700.0,
                "warehouse_in_revenue": 5000.0,
                "warehouse_in_cogs": 2880.0,
                "warehouse_in_count": 1,
                "warehouse_in_qty": 100.0,
                "by_product": [{"is_warehouse_in": True, "name": "测试红椒入仓", "qty": 100.0, "unit": "袋", "amount": 5000.0, "total_cogs": 2880.0, "gross_profit": 2120.0}],
            }),
        ])
        for p in patches:
            p.start()
        try:
            with self.maker1() as db:
                res = ap.ad_profit_summary(
                    date_from="2026-10-01",
                    date_to="2026-10-31",
                    wh="all",
                    exclude_other=1,
                    refresh=0,
                    db=db,
                    user=None,
                )
            bd = res["breakdown"]
            d_dir = bd["direct"]
            d_deal = bd["warehouse_deal"]
            d_comb = bd["combined"]

            # 直发口径绝不含入仓送货 5000
            self.assertAlmostEqual(d_dir["revenue"], 1700.0, places=2)
            # 仅汇总已建档入仓 SKU（WH-SKU-1: 120件 / 3000元 / 900毛利），不混入 UNMAPPED-SKU
            self.assertEqual(d_deal["sku_count"], 1)
            self.assertAlmostEqual(d_deal["qty"], 120.0, places=2)
            self.assertAlmostEqual(d_deal["revenue"], 3000.0, places=2)
            self.assertAlmostEqual(d_deal["gross_profit"], 900.0, places=2)

            # 合并核心口径守恒
            self.assertAlmostEqual(d_comb["revenue"], 4700.0, places=2)
            self.assertAlmostEqual(d_comb["total_volume"], d_dir["order_count"] + 120.0, places=2)
            self.assertAlmostEqual(d_comb["gross_before_ads"], round(d_dir["gross_profit"] + 900.0, 2), places=2)
            self.assertAlmostEqual(d_comb["ads_total"], 240.0, places=2)
            self.assertAlmostEqual(d_comb["gross_after_ads"], round(d_dir["gross_profit"] + 900.0 - 240.0, 2), places=2)
            self.assertAlmostEqual(d_comb["net_after_ads"], d_comb["gross_after_ads"], places=2)
            self.assertAlmostEqual(res["erp"]["expense"], 0.0, places=2)
            # 备查入仓送货台账完整保留
            self.assertAlmostEqual(res["warehouse_in"]["revenue"], 5000.0, places=2)
        finally:
            for p in patches:
                p.stop()

    def test_direct_view_excludes_warehouse_sku_ads_and_reconciles_with_adprofit(self):
        from app.routers import adprofit as ap

        # 清空原广告行，写入全公司总广告 500（JZT 400 + CPS 100），其中入仓 SKU 占 180（JZT 150 + CPS 30）
        with self.maker1() as db:
            db.query(AdDailySpend).delete()
            db.add_all([
                AdDailySpend(date="2026-10-15", warehouse_key="wh01", account_key="shop1", account_label="旗舰店", channel="jzt", spend=400.0),
                AdDailySpend(date="2026-10-15", warehouse_key="wh01", account_key="shop1", account_label="旗舰店", channel="cps", spend=100.0),
            ])
            db.commit()

        fin_cache.clear_all_finance_caches()
        patches = list(self._patch_stack())
        patches.extend([
            patch("app.routers.adprofit._heavy_cached", side_effect=lambda k, fn, **kw: fn()),
            patch("app.finance.cache.heavy_cached", side_effect=lambda k, fn, **kw: fn()),
            patch("app.routers.adprofit._warehouse_skus", return_value={"WH-SKU-1": "测试入仓红椒"}),
            patch("app.routers.adprofit._code_aliases", return_value={}),
            patch(
                "app.routers.adprofit._profit_for_range",
                return_value=(
                    {"WH-SKU-1": {"sku": "WH-SKU-1", "name": "测试入仓红椒", "qty": 120.0, "arrival": 3000.0, "gross": 900.0}},
                    [],
                    ["2026-10-01~2026-10-31"],
                ),
            ),
            patch(
                "app.routers.adprofit._spend_part",
                side_effect=lambda kind, s, e, r: {
                    "ok": True,
                    "error": None,
                    "total": 100.0 if kind == "cps" else 400.0,
                    "accounts": [{"key": "shop1", "label": "旗舰店", "total": 100.0 if kind == "cps" else 400.0, "gaps": []}],
                    "source": "activity_orders" if kind == "cps" else "cache",
                    "source_label": "团长活动" if kind == "cps" else "花费一览缓存",
                },
            ),
            patch("app.routers.adprofit._load_accounts", return_value=[{"key": "shop1", "label": "旗舰店"}]),
            patch("app.routers.adprofit._summary_all", return_value={
                "warehouse": {"key": "all", "name": "全仓合计"},
                "is_all": True,
                "revenue": 6700.0,
                "warehouse_in_revenue": 5000.0,
                "warehouse_in_cogs": 2880.0,
                "warehouse_in_count": 1,
                "warehouse_in_qty": 100.0,
                "by_product": [],
            }),
        ])
        for p in patches:
            p.start()
        try:
            with patch(
                "app.finance.profit_tree._fetch_warehouse_sku_ad_spend",
                return_value={"ok": True, "jzt": 150.0, "cps": 30.0, "total": 180.0, "sku_count": 1},
            ):
                d_dir = compute_profit_tree("2026-10-01", "2026-10-31", wh="all", business_view="direct")
                d_jd = compute_profit_tree("2026-10-01", "2026-10-31", wh="all", business_view="jd_deal")
                d_comp = compute_profit_tree("2026-10-01", "2026-10-31", wh="all", business_view="company")
                with self.maker1() as db:
                    ap_res = ap.ad_profit_summary(
                        date_from="2026-10-01", date_to="2026-10-31", wh="all",
                        exclude_other=1, refresh=0, db=db, user=None,
                    )

            # direct 仅扣直发广告 320（剔除入仓广告 180）
            self.assertAlmostEqual(d_dir["kpis"]["ad_jzt"], 250.0, places=2)
            self.assertAlmostEqual(d_dir["kpis"]["ad_cps"], 70.0, places=2)
            self.assertAlmostEqual(d_dir["kpis"]["ad_spend"], 320.0, places=2)
            self.assertAlmostEqual(d_dir["kpis"]["excluded_wh_ad_spend"], 180.0, places=2)
            ad_node = next(n for n in d_dir["nodes"] if n["id"] == "ad_spend")
            self.assertAlmostEqual(sum(c["amount"] for c in ad_node["children"]), ad_node["amount"], places=2)

            # jd_deal 仅扣入仓广告 180；company 扣全量 500
            self.assertAlmostEqual(d_jd["kpis"]["ad_spend"], 180.0, places=2)
            self.assertAlmostEqual(d_comp["kpis"]["ad_spend"], 500.0, places=2)

            # 跨页守恒：财务直发广告后贡献 + (入仓毛利 900 - 入仓广告 180) == 广告利润合并广告后利润
            self.assertAlmostEqual(
                d_dir["kpis"]["post_ad_profit"] + (900.0 - 180.0),
                ap_res["breakdown"]["combined"]["gross_after_ads"],
                places=2,
            )
            self.assertAlmostEqual(
                ap_res["breakdown"]["combined"]["gross_after_ads"],
                ap_res["breakdown"]["combined"]["net_after_ads"],
                places=2,
            )
            # direct breakdown 仅保留纯粹广告后口径（不含管理账期间费/调差/残次变现）
            bd_dir = ap_res["breakdown"]["direct"]
            self.assertAlmostEqual(bd_dir["post_ad_profit"], d_dir["kpis"]["post_ad_profit"], places=2)
            self.assertNotIn("opex_total", bd_dir)
            self.assertNotIn("recon_diff", bd_dir)
            self.assertNotIn("other_net", bd_dir)
        finally:
            for p in patches:
                p.stop()


if __name__ == "__main__":
    unittest.main()
