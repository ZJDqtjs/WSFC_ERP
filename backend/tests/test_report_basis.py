import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.database import Base
from app.models import Outbound, OutboundLine, Product, StockMovement, WarehouseIn
from app.routers.report import _basis_differences_of, _financial_basis_of, _inventory_consumption_of, _goods_ledger_page


class ReportBasisTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.name_patch = patch("app.routers.report.current_warehouse_name", return_value="测试仓")
        self.name_patch.start()

    def tearDown(self):
        self.name_patch.stop()
        self.db.close()
        self.engine.dispose()

    def test_business_sources_and_dates_are_separate(self):
        for i, (remark, dropship, status, day, cost) in enumerate([
            ("", False, "paid", "2026-11-01", 100),
            ("", True, "paid", "2026-11-02", 20),
            ("货款回收", False, "paid", "2026-11-03", 30),
            ("", False, "unpaid", "2026-11-04", 40),
            ("", False, "paid", "2026-12-01", 50),
        ], 1):
            self.db.add(Outbound(id=i, code=str(i), date=day, remark=remark, pay_status=status))
            self.db.add(OutboundLine(outbound_id=i, product_id=1, line_type="sale", unit="件",
                                     quantity=1, quantity_base=1, is_dropship=dropship,
                                     amount=cost * 2, gross_sales=cost * 3, cogs=cost))
        self.db.add(WarehouseIn(code="W1", date="2026-11-01", product_name="入仓品", cogs=70, amount=90))
        self.db.add(Outbound(id=6, code="B1", date="2026-11-05", brush_cost=5))
        self.db.add(OutboundLine(outbound_id=6, product_id=1, line_type="sale", unit="件",
                                 quantity=1, quantity_base=1, amount=10, cogs=0))
        self.db.add(StockMovement(product_id=1, move_type="out", quantity_base=-1, amount=99,
                                  ref_type="outbound", ref_id=1, date="2026-11-01"))
        self.db.commit()
        result = _financial_basis_of(self.db, "2026-11-01", "2026-11-30", "test")
        sales = {(r["business"], r["payment"]): r for r in result["sales"]}
        self.assertEqual(sales[("stock", "included")]["goods_cost"], 100)
        self.assertEqual(sales[("stock", "included")]["sales_net"], 200)
        self.assertEqual(sales[("dropship", "included")]["goods_cost"], 20)
        self.assertEqual(sales[("recovery", "included")]["goods_cost"], 30)
        self.assertEqual(sales[("stock", "unpaid")]["goods_cost"], 40)
        self.assertEqual(sales[("brush", "included")]["sales_net"], 10)
        self.assertEqual(result["delivery"][0]["goods_cost"], 70)
        self.assertEqual(result["inventory"][0]["amount"], 99)
        differences = _basis_differences_of(self.db, "2026-11-01", "2026-11-30", "test", "stock")
        self.assertEqual(differences[0]["difference"], 1)
        scoped = _inventory_consumption_of(self.db, "2026-11-01", "2026-11-30", "test", "normal_outbound")
        self.assertEqual(scoped["sales_goods_cost"], 100)

    def test_delivery_link_and_movement_are_independent(self):
        self.db.add_all([
            WarehouseIn(id=1, code="W1", date="2026-11-01", product_name="关联", stock_product_id=1, cogs=80),
            WarehouseIn(id=2, code="W2", date="2026-11-02", product_name="未关联", cogs=60),
        ])
        self.db.add(StockMovement(product_id=1, move_type="out", quantity_base=-1, amount=85,
                                  ref_type="warehouse_in_goods", ref_id=1, date="2026-11-01"))
        self.db.commit()
        result = _financial_basis_of(self.db, "2026-11-01", "2026-11-30", "test")
        costs = {r["linked"]: r["goods_cost"] for r in result["delivery"]}
        self.assertEqual(costs, {True: 80, False: 60})
        self.assertEqual(result["inventory"][0]["amount"], 85)
        differences = _basis_differences_of(self.db, "2026-11-01", "2026-11-30", "test", "delivery")
        self.assertEqual(len(differences), 1)
        self.assertEqual(differences[0]["difference"], -5)

    def test_pure_goods_excludes_packaging_work_and_other_business(self):
        self.db.add_all([Product(id=i, name=name, category=cat, product_type="stock", base_unit="个")
                         for i, name, cat in [(1, "苹果", "水果"), (2, "箱子", "包材"), (3, "未知", ""), (4, "快递", "快递")]])
        self.db.add_all([Outbound(id=1, code="O1", date="2026-11-01"),
                         Outbound(id=2, code="O2", date="2026-11-01", remark="货款回收"),
                         Outbound(id=3, code="O3", date="2026-11-01", pay_status="unpaid")])
        self.db.add(OutboundLine(outbound_id=1, product_id=1, line_type="sale", unit="个", quantity=1, quantity_base=1))
        self.db.add_all([StockMovement(product_id=pid, move_type=kind, quantity_base=qty, amount=amt,
                                       ref_type="outbound", ref_id=oid, date="2026-11-01")
                         for pid, kind, qty, amt, oid in [(1,"out",-2,20,1), (2,"out",-1,3,1),
                             (2,"pack_out",-1,4,1), (3,"out",-1,5,1), (4,"work",1,6,1),
                             (1,"out",-1,7,2), (1,"out",-1,8,3)]])
        self.db.commit()
        result = _inventory_consumption_of(self.db, "2026-11-01", "2026-11-30", "test", business="stock", goods_only=True)
        self.assertEqual(result["totals"]["amount"], 20)
        self.assertEqual(result["excluded"]["随货包材"]["amount"], 4)
        self.assertEqual(result["excluded"]["作为商品出库的包材或服务"]["amount"], 3)
        self.assertEqual(result["excluded"]["未分类商品"]["amount"], 5)
        self.assertEqual(result["excluded"]["人工或快递工作量"]["amount"], 6)
        page = _goods_ledger_page(self.db, "test", "2026-11-01", "2026-11-30", "", "", 0, 100)
        self.assertEqual([(r["product"], r["amount"]) for r in page], [("苹果", 20)])
        self.assertEqual(_goods_ledger_page(self.db, "test", "2026-11-01", "2026-11-30",
                                            "2026-11-01", "test", page[0]["id"], 100), [])
        self.assertEqual(len(_goods_ledger_page(self.db, "test", "2026-11-01", "2026-11-30",
                                                "2026-11-01", "z", 1, 100)), 1)
        self.assertEqual(_goods_ledger_page(self.db, "test", "2026-11-01", "2026-11-30",
                                           "2026-11-01", "a", 1, 100), [])

    def test_pure_goods_total_rounds_after_summing(self):
        self.db.add_all([Product(id=i, name=f"商品{i}", category="商品", product_type="stock", base_unit="个")
                         for i in (1, 2)])
        self.db.add(Outbound(id=1, code="O1", date="2026-11-01"))
        self.db.add(OutboundLine(outbound_id=1, product_id=1, line_type="sale", unit="个", quantity=1, quantity_base=1))
        self.db.add_all([StockMovement(product_id=i, move_type="out", quantity_base=-1, amount=1.004,
                                       ref_type="outbound", ref_id=1, date="2026-11-01") for i in (1, 2)])
        self.db.commit()
        result = _inventory_consumption_of(self.db, "2026-11-01", "2026-11-30", "test", business="stock", goods_only=True)
        self.assertEqual(result["totals"]["amount"], 2.01)

    def test_shared_filters_apply_to_mixed_orders_and_delivery(self):
        self.db.add_all([Product(id=1, name="苹果", category="水果", product_type="stock", base_unit="个"),
                         Product(id=2, name="纸箱", category="包材", product_type="stock", base_unit="个")])
        self.db.add_all([Outbound(id=1, code="O1", date="2026-11-01"),
                         Outbound(id=2, code="O2", date="2026-11-01", remark="货款回收"),
                         Outbound(id=3, code="O3", date="2026-11-01", pay_status="unpaid")])
        self.db.add_all([OutboundLine(id=i, outbound_id=1, product_id=1, line_type="sale", unit="个",
                                      quantity=1, quantity_base=1, is_dropship=drop)
                         for i, drop in [(1, False), (2, True)]])
        self.db.add_all([OutboundLine(id=i, outbound_id=1, product_id=2, line_type="pack", sale_product_id=1,
                                      unit="个", quantity=1, quantity_base=1) for i in (3,)])
        self.db.add(WarehouseIn(id=1, code="W1", date="2026-11-01", product_name="苹果"))
        self.db.add_all([StockMovement(product_id=pid, move_type=kind, quantity_base=-1, amount=amt,
                                       ref_type=ref, ref_id=oid, line_id=lid, date="2026-11-01")
                         for pid, kind, amt, ref, oid, lid in [(1,"out",20,"outbound",1,1),
                             (2,"pack_out",3,"outbound",1,3), (1,"out",7,"outbound",2,None),
                             (1,"out",8,"outbound",3,None), (1,"out",9,"warehouse_in_goods",1,None)]])
        self.db.commit()
        def total(business, goods=False, exclude=False):
            return _inventory_consumption_of(self.db, "2026-11-01", "2026-11-30", "test",
                                             business=business, goods_only=goods, exclude_delivery=exclude)["totals"]["amount"]
        self.assertEqual(total("stock", True), 20)
        self.assertEqual(total("recovery", True), 7)
        self.assertEqual(total("all", True), 36)
        self.assertEqual(total("all", True, True), 27)
        self.assertEqual(total("delivery", True), 9)
        self.assertEqual(total("dropship", True), 0)


if __name__ == "__main__":
    unittest.main()
