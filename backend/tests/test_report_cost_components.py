import sys
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, call

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.database import Base
from app.models import Inbound, Outbound, OutboundLine, StockMovement
from app.report_cost_components import replay_cost_components
from app.routers.report import _purchase_components_of
from app.routers.adprofit import _deal_basis_bridge, _profit_for_range, _profit_catalog_audit, _profit_month


def move(id, kind, qty, amount, ref=None, rid=None, locked=False, remark=""):
    return SimpleNamespace(id=id, move_type=kind, quantity_base=qty, amount=amount,
                           ref_type=ref, ref_id=rid, cost_locked=locked, remark=remark)


class CostComponentsTest(unittest.TestCase):
    def test_account_conflicts_and_missing_cache_are_reported(self):
        responses = [(b"a", {"content-disposition": "x_2026-11-01_2026-11-30.xlsx"}),
                     (b"b", {"content-disposition": "x_2026-11-01_2026-11-30.xlsx"}),
                     (b"c", {})]
        parts = [[{"sku": "S", "qty": 1, "gross": 2, "arrival": 4}],
                 [{"sku": "S", "qty": 2, "gross": 3, "arrival": 6}]]
        with patch("app.routers.adprofit._load_accounts", return_value=[{"key": k} for k in "abc"]), \
             patch("app.routers.adprofit._ad_get_with_headers", side_effect=responses), \
             patch("app.routers.adprofit._parse_profit_xlsx", side_effect=parts), \
             patch("app.routers.adprofit._cache_put"):
            rows, warnings, _ = _profit_month(date(2026, 11, 1), date(2026, 11, 30), True)
        self.assertEqual(rows["S"]["qty"], 2)
        self.assertTrue(any("多个账号" in w for w in warnings))
        self.assertTrue(any("c 缺少" in w for w in warnings))

    def test_catalog_audit_keeps_unassigned_and_overlaps_visible(self):
        rows = {s: {"arrival": 10, "gross": 2, "name": s} for s in ("w", "both", "erp", "unknown")}
        audit = _profit_catalog_audit(rows, {"w", "both"}, {"both", "erp"}, {"both", "erp"})
        self.assertEqual(audit["totals"]["warehouse_included"]["count"], 1)
        self.assertEqual(audit["totals"]["warehouse_overlap"]["count"], 1)
        self.assertEqual(audit["totals"]["erp_catalog_only"]["count"], 1)
        self.assertEqual(audit["totals"]["no_catalog"]["gross"], 2)
        self.assertEqual({r["reason"] for r in audit["review_rows"]}, {"overlap", "no_catalog"})

    def test_deal_range_uses_exact_requested_dates(self):
        with patch("app.routers.adprofit._profit_month", return_value=({}, [], {})) as month:
            _profit_for_range(date(2026, 11, 15), date(2026, 12, 3), False)
        self.assertEqual(month.call_args_list, [call(date(2026, 11, 15), date(2026, 11, 30), False),
                                                call(date(2026, 12, 1), date(2026, 12, 3), False)])

    def test_deal_bridge_exposes_unexplained_difference(self):
        bridge = _deal_basis_bridge({"revenue": 150, "gross_profit": 50, "warehouse_in_revenue": 50,
                                     "warehouse_in_cogs": 30}, [
            {"revenue": 100, "gross_before": 30, "source": "erp"},
            {"revenue": 70, "gross_before": 25, "source": "profit", "is_warehouse_in": True},
        ])
        self.assertEqual(bridge["revenue_residual"], 0)
        self.assertEqual(bridge["gross_residual"], 0)
        bridge = _deal_basis_bridge({"revenue": 100, "gross_profit": 20}, [{"revenue": 90, "gross_before": 15}])
        self.assertEqual(bridge["revenue_residual"], -10)
        self.assertEqual(bridge["gross_residual"], -5)

    def test_fifo_components_and_unknown(self):
        moves = [move(1, "in", 2, 22, "inbound", 1), move(2, "in", 2, 44, "inbound", 2),
                 move(3, "out", -3, 44), move(4, "avg", 0, 1), move(5, "out", -1, 23)]
        result = replay_cost_components(moves, {1: (20, 2), 2: (40, 4)}, {3, 5})
        self.assertEqual(result[3], (40, 4, 0))
        self.assertEqual(result[5], (0, 0, 23))

    def test_oversell_and_unmatched_amount_stay_unknown(self):
        moves = [move(1, "out", -1, 8), move(2, "in", 2, 22, "inbound", 1),
                 move(3, "out", -1, 11), move(4, "out", -1, 5)]
        result = replay_cost_components(moves, {1: (20, 2)}, {1, 3, 4})
        self.assertEqual(result[1], (0, 0, 8))
        self.assertEqual(result[3], (10, 1, 0))
        self.assertEqual(result[4], (0, 0, 5))

    def test_later_purchase_backfills_oldest_oversell(self):
        moves = [move(1, "out", -2, 22), move(2, "out", -1, 22),
                 move(3, "in", 2, 22, "inbound", 1), move(4, "in", 2, 44, "inbound", 2)]
        result = replay_cost_components(moves, {1: (20, 2), 2: (40, 4)}, {1, 2})
        self.assertEqual(result[1], (20, 2, 0))
        self.assertEqual(result[2], (20, 2, 0))

    def test_unknown_transfer_is_identified_with_movement_sample(self):
        outbound = move(2, "out", -1, 12)
        outbound.product_id = 7
        outbound.date = "2026-11-05"
        diagnostics = {}
        result = replay_cost_components([move(1, "adjust", 1, 12, "transfer"), outbound], {}, {2}, diagnostics)
        self.assertEqual(result[2], (0, 0, 12))
        self.assertEqual(diagnostics["other_inbound:transfer:adjust"], {
            "count": 1, "amount": 12, "samples": [{"movement_id": 2, "product_id": 7, "date": "2026-11-05"}]})

    def test_database_linked_fees_and_document_adjustment(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        with Session(engine) as db, patch("app.routers.report.current_warehouse_name", return_value="测试仓"):
            db.add(Inbound(id=1, code="I1", product_id=1, unit="件", quantity=2, quantity_base=2,
                           unit_price=10, total_amount=20, freight=2, date="2026-10-01"))
            db.add(Inbound(id=2, code="F1", product_id=1, unit="件", quantity=0, quantity_base=0,
                           unit_price=0, total_amount=0, fee=2, fee_for_id=1, fee_in_cost=True, date="2026-10-01"))
            db.add(Outbound(id=1, code="O1", date="2026-11-01"))
            db.add(OutboundLine(outbound_id=1, product_id=1, line_type="sale", unit="件", quantity=1,
                                quantity_base=1, cogs=12))
            db.add_all([StockMovement(id=1, product_id=1, move_type="in", quantity_base=2, amount=24,
                                      ref_type="inbound", ref_id=1, date="2026-10-01"),
                        StockMovement(id=2, product_id=1, move_type="out", quantity_base=-1, amount=12,
                                      ref_type="outbound", ref_id=1, date="2026-11-01")])
            db.commit()
            result = _purchase_components_of(db, "2026-11-01", "2026-11-30", "test")
            self.assertEqual(result["purchase_goods"], 10)
            self.assertEqual(result["capitalized_fees"], 2)
            self.assertEqual(result["unallocated"], 0)
            self.assertEqual(result["document_adjustment"], 0)
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
