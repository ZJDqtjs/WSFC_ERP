import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.pop import runner


class PopInactiveProductTests(unittest.TestCase):
    def test_inactive_product_blocks_entire_order(self):
        active = SimpleNamespace(id=1, is_active=True)
        inactive = SimpleNamespace(id=2, is_active=False)
        order = {"items": [{"skuId": "A", "name": "商品A"}, {"skuId": "B", "name": "马蹄"}]}
        groups, bad = runner._route_order(order, {"A": {"wh": active}, "B": {"wh": inactive}}, "店")
        self.assertEqual(groups, {})
        self.assertEqual(bad[0]["sku"], "B")
        self.assertIn("停用", bad[0]["reason"])

    def test_inactive_candidate_does_not_create_false_ambiguity(self):
        active = SimpleNamespace(id=1, is_active=True)
        inactive = SimpleNamespace(id=2, is_active=False)
        order = {"items": [{"skuId": "A", "name": "商品"}]}
        groups, bad = runner._route_order(order, {"A": {"wh1": inactive, "wh2": active}}, "店")
        self.assertEqual(bad, [])
        self.assertEqual(groups, {"wh2": {"A": active}})

    def test_recheck_before_building_payload(self):
        old = SimpleNamespace(id=1, is_active=True)
        db = Mock()
        db.get.return_value = SimpleNamespace(id=1, is_active=False)
        rows = [{"skuId": "A", "name": "马蹄", "qty": 1, "gross": 10}]
        with patch.object(runner, "_order_lines", return_value=rows):
            payload, bad = runner._build_payload(db, {}, {}, "店", "操作员", resolved={"A": old})
        self.assertIsNone(payload)
        self.assertIn("停用", bad[0]["reason"])
        db.get.assert_called_once_with(runner.Product, 1, populate_existing=True)

    def test_active_product_can_build_payload(self):
        p = SimpleNamespace(id=1, is_active=True, spec="", name="商品")
        db = Mock()
        db.get.return_value = p
        rows = [{"skuId": "A", "name": "商品", "qty": 1, "gross": 10}]
        with patch.object(runner, "_order_lines", return_value=rows), \
             patch.object(runner, "_deduction_pct", return_value=(0, "")), \
             patch.object(runner, "_pick_unit", return_value="单"):
            payload, bad = runner._build_payload(db, {"orderId": "1"}, {}, "店", "操作员",
                                                 day="2026-01-01", resolved={"A": p})
        self.assertEqual(bad, [])
        self.assertEqual(payload["lines"][0]["product_id"], 1)


if __name__ == "__main__":
    unittest.main()
