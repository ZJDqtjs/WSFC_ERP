"""出库行「规格」（OutboundLine.spec）回退口径测试。

背景：京东POP 导入 / 货款回收 / 刷单 / 手动出库都不带规格，以前只回退商品资料的「规格说明」
（多数订单商品没填，为空）→ 整批落进财务报表「规格出库排行」的「未标规格」，还把 单/公斤 混加。
现在回退顺序：line.spec → p.spec → p.name。
"""
import unittest

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.initdb import ensure_columns
from app.models import OutboundLine, Product
from app.services import create_outbound, seed_units


class OutboundSpecFallbackTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        ensure_columns(self.engine)
        self.SM = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)
        self.db = self.SM()
        seed_units(self.db)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _make_order_product(self, name: str, spec: str = "") -> Product:
        p = Product(
            name=name, category="蔬菜", product_type="order",
            base_unit="单", default_unit="单", conversions={"单": 1},
            spec=spec, is_active=True,
        )
        self.db.add(p)
        self.db.commit()
        return p

    def _sale_spec(self, outbound_id: int) -> str:
        return self.db.scalars(
            select(OutboundLine.spec).where(
                OutboundLine.outbound_id == outbound_id,
                OutboundLine.line_type == "sale",
            )
        ).first() or ""

    def test_spec_falls_back_to_product_name_when_product_spec_empty(self):
        # 京东POP 商品普遍没填「规格说明」→ 以前 spec 为空，落进「未标规格」
        p = self._make_order_product("紫甘蓝5斤")
        rec, _warns = create_outbound(
            self.db,
            {
                "customer": "测试店", "date": "2026-12-20", "auto_express": False,
                "lines": [{"product_id": p.id, "unit": "单", "quantity": 1, "price": 9.9, "spec": ""}],
            },
            operator="测试",
        )
        self.db.commit()
        self.assertEqual(self._sale_spec(rec.id), "紫甘蓝5斤")

    def test_spec_prefers_product_spec_over_name(self):
        p = self._make_order_product("紫甘蓝5斤", spec="紫甘蓝5斤｜净重5斤")
        rec, _warns = create_outbound(
            self.db,
            {
                "customer": "测试店", "date": "2026-12-20", "auto_express": False,
                "lines": [{"product_id": p.id, "unit": "单", "quantity": 1, "price": 9.9}],
            },
            operator="测试",
        )
        self.db.commit()
        self.assertEqual(self._sale_spec(rec.id), "紫甘蓝5斤｜净重5斤")

    def test_explicit_line_spec_kept(self):
        # 聚水潭导入传入的规格（外部商品名）不动
        p = self._make_order_product("紫甘蓝5斤")
        rec, _warns = create_outbound(
            self.db,
            {
                "customer": "测试店", "date": "2026-12-20", "auto_express": False,
                "lines": [{"product_id": p.id, "unit": "单", "quantity": 1, "price": 9.9, "spec": "紫甘蓝5斤(带箱)"}],
            },
            operator="测试",
        )
        self.db.commit()
        self.assertEqual(self._sale_spec(rec.id), "紫甘蓝5斤(带箱)")


if __name__ == "__main__":
    unittest.main()