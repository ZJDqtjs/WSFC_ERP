import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.routers import imports


class ImportInactiveGuardTests(unittest.TestCase):
    def test_confirm_rechecks_and_blocks_inactive_or_missing_product(self):
        db = Mock()
        db.get.side_effect = [SimpleNamespace(is_active=False), None]
        order = SimpleNamespace(
            doc_no="test-doc",
            lines=[SimpleNamespace(product_id=1, product_name="马蹄"),
                   SimpleNamespace(product_id=2, product_name="商品")],
        )
        with patch.object(imports, "create_outbound") as create:
            result = imports._confirm_batch(db, SimpleNamespace(name="测试"), [order])
        self.assertEqual(result["created"], 0)
        self.assertIn("停用", result["failed"][0]["reason"])
        create.assert_not_called()
        self.assertEqual(db.get.call_count, 2)
        db.get.assert_any_call(imports.Product, 1, populate_existing=True)
        db.get.assert_any_call(imports.Product, 2, populate_existing=True)


if __name__ == "__main__":
    unittest.main()
