"""财务日粒度快照表（finance_snapshot.db）、经营总览 v2 与紧凑汇总一致性测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base
from app.finance import cache as fin_cache
from app.finance import snapshot as snap
from app.finance.health import compute_finance_health
from app.finance.operating import compute_monthly_operating_totals, compute_operating_totals_one
from app.finance.overview import compute_executive_overview
from app.models import (
    AdDailySpend,
    DropshipBill,
    FinanceRecord,
    Inbound,
    LedgerEntry,
    OtherExpense,
    Outbound,
    OutboundLine,
    Product,
    WarehouseIn,
)
from app.routers import report as report_router


def _file_sessionmaker(db_path: Path):
    eng = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    return eng, sessionmaker(bind=eng, autoflush=False, autocommit=False)


class TestFinanceSnapshotAndOverviewV2(unittest.TestCase):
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

        # 保存快照模块原始状态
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
            snap._DIRTY_WH.clear()

    def tearDown(self):
        with snap._LOCK:
            for conn in snap._CHECK_CONNS.values():
                try:
                    conn.close()
                except Exception:
                    pass
            snap._CHECK_CONNS.clear()
            snap._LAST_DV.clear()
            snap._DIRTY_WH.clear()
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
        patches = [
            patch("app.finance.snapshot.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.snapshot.get_warehouses", return_value=self.warehouses),
            patch("app.finance.snapshot._wh_db_file", side_effect=self._db_file_for),
            patch("app.finance.operating.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.operating.get_warehouses", return_value=self.warehouses),
            patch("app.finance.operating.current_warehouse_name", side_effect=self._wh_name),
            patch("app.finance.overview.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.overview.get_warehouses", return_value=self.warehouses),
            patch("app.finance.overview.current_warehouse_name", side_effect=self._wh_name),
            patch("app.finance.health.get_sessionmaker", side_effect=self._maker_for),
            patch("app.finance.health.get_warehouses", return_value=self.warehouses),
            patch("app.finance.health.current_warehouse_name", side_effect=self._wh_name),
            patch("app.routers.report.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.report.get_warehouses", return_value=self.warehouses),
            patch("app.routers.report.current_warehouse_name", side_effect=self._wh_name),
        ]
        for p in patches:
            p.start()
        return patches

    def _seed_wh1_rich(self):
        with self.maker1() as db:
            p = Product(
                code="P1", name="鲜蔬组合", category="蔬菜", product_type="stock",
                base_unit="斤", default_unit="斤", conversions={"斤": 1},
                stock=100.0, stock_value=1200.0, is_active=True,
            )
            box = Product(
                code="BX1", name="泡沫箱", category="包材", product_type="stock",
                base_unit="个", default_unit="个", conversions={"个": 1},
                stock=50.0, stock_value=150.0, is_active=True,
            )
            db.add_all([p, box])
            db.flush()

            # 正常已付款出库单
            ob1 = Outbound(
                code="CK-1", date="2026-11-05", paid_at="2026-11-06", customer="客户A",
                total_amount=1000.0, settle_income=20.0, total_cogs=650.0, pay_status="paid",
            )
            db.add(ob1)
            db.flush()
            db.add_all([
                OutboundLine(outbound_id=ob1.id, product_id=p.id, line_type="sale", unit="斤", quantity=10, quantity_base=10, unit_price=100.0, amount=1000.0, cogs=600.0),
                OutboundLine(outbound_id=ob1.id, product_id=box.id, line_type="pack", unit="个", quantity=5, quantity_base=5, unit_price=4.0, amount=20.0, cogs=50.0),
            ])

            # 退货单（已付款）
            ob_ret = Outbound(
                code="CK-RET-1", date="2026-11-08", customer="客户A",
                total_amount=-100.0, total_cogs=-60.0, is_return=True, pay_status="paid",
            )
            db.add(ob_ret)

            # 未付款出库（不应进入经营/现金快照）
            db.add(Outbound(
                code="CK-UNPAID", date="2026-11-09", customer="客户B",
                total_amount=500.0, total_cogs=300.0, pay_status="unpaid",
            ))

            # 入仓送货
            db.add(WarehouseIn(
                code="RC-1", product_name="鲜蔬袋装", center="北京TC",
                quantity=10, amount=400.0, cogs=200.0, freight_total=30.0, pack_cost=10.0, fixed_total=5.0,
                date="2026-11-10", paid_at="2026-11-12", pay_status="paid",
            ))

            # 入库：部分付款（含运费）
            db.add(Inbound(
                code="RK-1", product_id=p.id, unit="斤", quantity=50, quantity_base=50,
                unit_price=10.0, total_amount=500.0, freight=40.0, paid_amount=300.0,
                supplier="基地A", date="2026-11-04", paid_at="2026-11-05", pay_status="partial",
            ))

            # 其他收支 & 广告充值 & 手工费用
            db.add_all([
                OtherExpense(date="2026-11-07", category="水电费", amount=80.0, pay_status="paid"),
                OtherExpense(date="2026-11-07", category="广告费充值", amount=500.0, pay_status="paid"),
                FinanceRecord(date="2026-11-07", type="expense", category="办公费", amount=25.0, ref_type="manual", pay_status="paid"),
            ])
            db.commit()

    def test_snapshot_parity_and_incremental_refresh(self):
        self._seed_wh1_rich()
        patches = self._patch_stack()
        try:
            snap.sync_warehouse("wh01", force=True)
            self.assertTrue(self.snap_path.exists())
            self.assertTrue(snap.snapshot_ready("wh01"))

            for excl in (True, False):
                with self.maker1() as db:
                    live = compute_operating_totals_one(db, "2026-11-01", "2026-11-30", "wh01", exclude_other=excl, use_snapshot=False)
                    fast = compute_operating_totals_one(db, "2026-11-01", "2026-11-30", "wh01", exclude_other=excl, use_snapshot=True)
                for k in ("revenue", "settle_income", "cogs", "goods_cogs", "brush_cost",
                          "pack_cost_total", "warehouse_in_revenue", "warehouse_in_cogs",
                          "warehouse_in_goods_cogs", "warehouse_in_freight", "warehouse_in_pack",
                          "warehouse_in_fixed", "manual_expense", "other_expense",
                          "excluded_other_expense", "expense", "gross_profit", "net_profit",
                          "order_count", "return_count"):
                    self.assertAlmostEqual(float(fast[k]), float(live[k]), places=2, msg=f"excl={excl} field={k}")

            # cash_day 校验（按实际付款日 2026-11-01~2026-11-30，与 report._cash_components 11 项完全一致）
            c = snap.read_cash_range("wh01", "2026-11-01", "2026-11-30")
            self.assertIsNotNone(c)
            self.assertAlmostEqual(c["sales"], 1020.0, places=2)
            self.assertAlmostEqual(c["refunds"], -100.0, places=2)
            self.assertAlmostEqual(c["warehouse_in"], 400.0, places=2)
            self.assertAlmostEqual(c["purchase"], 300.0, places=2)      # partial paid
            self.assertAlmostEqual(c["manual_oe"], 580.0, places=2)     # 含广告充值，_cash_summary 会减去 ad_prepay
            self.assertAlmostEqual(c["ad_prepay"], 500.0, places=2)     # 广告费充值
            self.assertAlmostEqual(c["manual_expense"], 25.0, places=2)
            with self.maker1() as db:
                live_cash = report_router._cash_components(db, "2026-11-01", "2026-11-30")
            for k in (
                "sales", "refunds", "warehouse_in", "purchase", "dropship",
                "manual_oe", "ad_prepay", "comp", "manual_income", "manual_expense", "pack_fee",
            ):
                self.assertAlmostEqual(c[k], live_cash[k], places=2, msg=f"cash field={k}")

            # basis_day 校验（与业务表实时合计一致）
            basis = snap.read_basis_range("wh01", "2026-11-01", "2026-11-30")
            self.assertIsNotNone(basis)
            self.assertTrue(len(basis["sales"]) > 0)
            self.assertTrue(len(basis["delivery"]) > 0)
            with self.maker1() as db:
                paid_sales_amt = sum(
                    float(l.amount or 0.0)
                    for l in db.query(OutboundLine).join(Outbound, Outbound.id == OutboundLine.outbound_id).filter(
                        OutboundLine.line_type == "sale",
                        Outbound.pay_status != "unpaid",
                        Outbound.date >= "2026-11-01",
                        Outbound.date <= "2026-11-30",
                    ).all()
                )
                paid_deliv_amt = sum(
                    float(w.amount or 0.0)
                    for w in db.query(WarehouseIn).filter(
                        WarehouseIn.pay_status != "unpaid",
                        WarehouseIn.date >= "2026-11-01",
                        WarehouseIn.date <= "2026-11-30",
                    ).all()
                )
            basis_sales_net = round(sum(r["sales_net"] for r in basis["sales"] if r["payment"] == "included"), 2)
            basis_deliv_net = round(sum(r["delivery_net"] for r in basis["delivery"] if r["payment"] == "included"), 2)
            self.assertAlmostEqual(basis_sales_net, paid_sales_amt, places=2)
            self.assertAlmostEqual(basis_deliv_net, paid_deliv_amt, places=2)

            # 改日期 + 标脏：必须零陈旧读
            with self.maker1() as db:
                ob = db.query(Outbound).filter(Outbound.code == "CK-1").one()
                ob.date = "2026-11-20"
                db.commit()
            snap.mark_warehouse_dirty("wh01")

            r_old = snap.read_op_range("wh01", "2026-11-05", "2026-11-05", exclude_other=True)
            r_new = snap.read_op_range("wh01", "2026-11-20", "2026-11-20", exclude_other=True)
            self.assertEqual(r_old["revenue"], 0.0)
            self.assertAlmostEqual(r_new["revenue"], 1020.0, places=2)

            # 删除当天最后一条单据后重新读：不能残留旧快照值
            with self.maker1() as db:
                ob = db.query(Outbound).filter(Outbound.code == "CK-1").one()
                db.query(OutboundLine).filter(OutboundLine.outbound_id == ob.id).delete()
                db.delete(ob)
                db.commit()
            snap.mark_warehouse_dirty("wh01")

            r_del = snap.read_op_range("wh01", "2026-11-20", "2026-11-20", exclude_other=True)
            self.assertEqual(r_del["revenue"], 0.0)
            self.assertEqual(r_del["order_count"], 0)
        finally:
            for p in patches:
                p.stop()

    def test_compact_summary_matches_full_summary(self):
        import warnings

        self._seed_wh1_rich()
        patches = self._patch_stack()
        try:
            snap.sync_warehouse("wh01", force=True)
            for excl in (True, False):
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    with self.maker1() as db:
                        full = report_router._summary_of(db, "2026-11-01", "2026-11-30", "wh01", excl)
                        comp = report_router._compact_summary_one(db, "wh01", "2026-11-01", "2026-11-30", excl)
                cart_warns = [str(w.message) for w in caught if "cartesian product" in str(w.message).lower()]
                self.assertEqual(cart_warns, [], f"unexpected cartesian product warning: {cart_warns}")
                for k in (
                    "revenue", "settle_income", "cogs", "goods_cogs", "brush_cost",
                    "gross_profit", "expense", "other_expense", "excluded_other_expense",
                    "manual_expense", "ad_prepay_expense", "net_profit", "purchase",
                    "total_expense", "stock_value", "order_count", "return_count",
                    "warehouse_in_revenue", "warehouse_in_cogs", "warehouse_in_goods_cogs",
                ):
                    self.assertAlmostEqual(float(comp[k]), float(full[k]), places=2, msg=f"excl={excl} key={k}")
                self.assertEqual(comp["pending"], full["pending"], f"excl={excl} pending mismatch")
        finally:
            for p in patches:
                p.stop()

    def test_overview_v2_prevents_fake_margin_and_health_caps_score(self):
        # wh01: 营收 2000，结转商品成本 1750（毛利 250），业务已付入库 700，但中央管理账 goods_purchase=0
        with self.maker1() as db:
            p = Product(
                code="S1", name="脱皮玉米粒", category="冻品", product_type="stock",
                base_unit="斤", default_unit="斤", conversions={"斤": 1},
                stock=100.0, stock_value=1000.0, is_active=True,
            )
            db.add(p)
            db.flush()
            ob = Outbound(
                code="CK-REAL", date="2026-12-10", customer="客户",
                total_amount=2000.0, total_cogs=1750.0, pay_status="paid",
            )
            db.add(ob)
            db.flush()
            db.add(OutboundLine(
                outbound_id=ob.id, product_id=p.id, line_type="sale",
                unit="斤", quantity=20, quantity_base=20, unit_price=100.0, amount=2000.0, cogs=1750.0,
            ))
            db.add(Inbound(
                code="RK-REAL", product_id=p.id, unit="斤", quantity=70, quantity_base=70,
                unit_price=10.0, total_amount=700.0, supplier="厂家",
                date="2026-12-08", paid_at="2026-12-08", pay_status="paid",
            ))
            # 广告 50，期间费用 20；另插入一条采购退货退款（不得虚增经营核算净利）
            db.add(AdDailySpend(date="2026-12-10", account_key="m", account_label="主店", channel="jzt", warehouse_key="wh01", spend=50.0))
            db.add(LedgerEntry(date="2026-12-12", direction="expense", nature="period_expense", category="办公", amount=20.0, scope_type="warehouse", warehouse_key="wh01", pay_status="paid"))
            db.add(LedgerEntry(date="2026-12-15", direction="income", nature="defect_recovery", category="采购退货退款", sync_key="inbound_return:1", amount=200.0, scope_type="warehouse", warehouse_key="wh01", pay_status="paid"))
            db.commit()

        # wh02: 营收 2000，0 成本销售行（触发 FIN020）+ 部分采货登记（expected=1000, ledger=500 -> 50% -> FIN016）
        with self.maker2() as db:
            p2 = Product(
                code="S2", name="薯条", category="冻品", product_type="stock",
                base_unit="箱", default_unit="箱", conversions={"箱": 1},
                stock=10.0, stock_value=0.0, is_active=True,
            )
            db.add(p2)
            db.flush()
            ob2 = Outbound(
                code="CK-ZC", date="2026-12-11", customer="客户",
                total_amount=2000.0, total_cogs=0.0, pay_status="paid",
            )
            db.add(ob2)
            db.flush()
            db.add(OutboundLine(
                outbound_id=ob2.id, product_id=p2.id, line_type="sale",
                unit="箱", quantity=20, quantity_base=20, unit_price=100.0, amount=2000.0, cogs=0.0,
            ))
            db.add(Inbound(
                code="RK-W2", product_id=p2.id, unit="箱", quantity=10, quantity_base=10,
                unit_price=100.0, total_amount=1000.0, supplier="厂家B",
                date="2026-12-09", paid_at="2026-12-09", pay_status="paid",
            ))
            db.commit()

        with self.maker1() as cdb:
            cdb.add(LedgerEntry(
                date="2026-12-10", direction="expense", nature="goods_purchase", category="货款",
                amount=500.0, scope_type="warehouse", warehouse_key="wh02", pay_status="paid",
            ))
            cdb.commit()

        patches = self._patch_stack()
        try:
            # 单仓 wh01：绝对不能出现 93%/100% 假净利，且采购退货退款不得重复加进经营净利
            ov1 = compute_executive_overview(month="2026-12", wh="wh01")
            self.assertAlmostEqual(ov1["kpis"]["operating_net_profit"]["current"], 180.0, places=2)  # 250 - 50 - 20
            self.assertAlmostEqual(ov1["kpis"]["operating_net_profit"]["margin"], 9.0, places=2)
            self.assertEqual(ov1["cash_check"]["purchase_coverage_rate"], 0.0)
            self.assertEqual(ov1["cash_check"]["payment_quality"], "incomplete")
            self.assertLessEqual(ov1["health"]["score"], 59)

            # 全仓：分仓贡献之和必须严格等于公司经营核算净利，体检检出 FIN015/FIN016/FIN018/FIN020
            ov_all = compute_executive_overview(month="2026-12", wh="all")
            comp_net = ov_all["kpis"]["operating_net_profit"]["current"]
            sum_net = round(sum(float(r["operating_net_profit"]) for r in ov_all["warehouse_contributions"]), 2)
            self.assertAlmostEqual(sum_net, comp_net, places=2)

            hl = compute_finance_health(month="2026-12", wh="all")
            codes = {it["code"] for it in hl["items"]}
            for req in ("FIN015", "FIN016", "FIN018", "FIN020"):
                self.assertIn(req, codes, f"missing {req}, got {codes}")
            self.assertLessEqual(hl["score"], 59)
            self.assertFalse(hl["can_show_cash_surplus"])
        finally:
            for p in patches:
                p.stop()


if __name__ == "__main__":
    unittest.main()
