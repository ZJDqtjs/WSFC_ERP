import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.database import Base
from app.models import Outbound, OutboundLine, StockMovement, WarehouseIn
from app.routers.report import _basis_differences_of, _financial_basis_of, _inventory_consumption_of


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


if __name__ == "__main__":
    unittest.main()
