"""推其他仓出库：按拆单规则分流 + 按商品勾选推送范围。

拆单规则（与手动导入的跨仓分流同一口径）：
- 同一张聚水潭单里，本仓有启用商品的商品行留在本仓；本仓没建档/已停用的商品行分给目标仓；
- 目标仓只补建属于它的商品行，金额 = 整行实收 − 本仓已记（扣点前 gross_sales）；
- 未勾选的待办商品不参与（也不拦本次推送）；两边都没建档的商品才列为目标仓缺关联。

典型场景（2026-12-16 单 1651008）：
`新鲜黑牛肝菌1000g*1, 卷丹百合1斤*2` 实收 95 元；卷丹百合是奥斯迪仓的（已记 19.5 元）；
黑牛肝菌属于昆明蔬菜仓（wh01）；推黑牛肝菌去 wh01 时不应再要求 wh01 有卷丹百合档案，
也不应把 95 元整笔记到 wh01。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.initdb import ensure_columns
from app.jst import runner
from app.models import CodeMapping, Outbound, OutboundLine, Product
from app.services import create_outbound, seed_units

SRC = "src"
TGT = "tgt"
PEPPER = "红彩椒净重3斤（单果200g+）"
PEACH_GUM = "桃胶皂角米雪燕组合净重150g"
GARLIC = "紫皮独头蒜中果1斤"
LILY = "卷丹百合1斤"
BOLETUS = "新鲜黑牛肝菌1000g"


def _make_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    ensure_columns(engine)
    sm = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = sm()
    seed_units(db)
    db.commit()
    return engine, sm, db


def _add_order_product(db, name: str) -> Product:
    p = Product(
        name=name, category="蔬菜", product_type="order",
        base_unit="单", default_unit="单", conversions={"单": 1},
        is_active=True,
    )
    db.add(p)
    db.flush()
    return p


def _write_xlsx(path: Path, rows: list[tuple]) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    head = ["出仓单号", "出库日期", "状态", "商品名称", "店铺名称", "快递公司", "快递单号", "业务员", "线下客户", "仓储方", "卖家实收"]
    ws.append(head)
    for r in rows:
        ws.append(list(r))
    wb.save(path)


class JstPushSplitTests(unittest.TestCase):
    def setUp(self):
        self.engines = []
        self.dbs = []
        self.makers = {}
        for key in (SRC, TGT):
            eng, sm, db = _make_db()
            self.engines.append(eng)
            self.dbs.append(db)
            self.makers[key] = sm

        self.src_db = self.dbs[0]
        self.tgt_db = self.dbs[1]

        # 本仓（src）：紫皮独头蒜中果1斤、卷丹百合1斤 有启用商品（留本仓）
        self.src_garlic = _add_order_product(self.src_db, GARLIC)
        self.src_lily = _add_order_product(self.src_db, LILY)
        self.src_db.add(CodeMapping(source="jushuitan", external_code=GARLIC, product_id=self.src_garlic.id))
        self.src_db.add(CodeMapping(source="jushuitan", external_code=LILY, product_id=self.src_lily.id))
        # 目标仓（tgt）：紫皮独头蒜、红彩椒、黑牛肝菌 有商品；没有卷丹百合
        self.tgt_garlic = _add_order_product(self.tgt_db, GARLIC)
        self.tgt_pepper = _add_order_product(self.tgt_db, PEPPER)
        self.tgt_boletus = _add_order_product(self.tgt_db, BOLETUS)
        self.tgt_db.add(CodeMapping(source="jushuitan", external_code=GARLIC, product_id=self.tgt_garlic.id))
        self.tgt_db.add(CodeMapping(source="jushuitan", external_code=PEPPER, product_id=self.tgt_pepper.id))
        self.tgt_db.add(CodeMapping(source="jushuitan", external_code=BOLETUS, product_id=self.tgt_boletus.id))
        self.src_db.commit()
        self.tgt_db.commit()

        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.xlsx = Path(self.tmp.name) / "销售出库单_20261216_test.xlsx"
        _write_xlsx(self.xlsx, [
            # 单 A（12-26）：紫皮独头蒜（本仓）+ 红彩椒（目标仓），实收 29.4，本仓已记 13.9（gross）
            ("1672404", "2026/12/26 09:58:16", "已出库", f"2.{GARLIC}*1,{PEPPER}*1",
             "测试店", "京东快递", "JDVA1", "业务员", "", "云南奥斯迪仓", 29.4),
            # 单 C（12-16）：黑牛肝菌（目标仓）+ 卷丹百合（本仓），实收 95，本仓已记 19.5（gross）
            ("1651008", "2026/12/16 10:12:54", "已出库", f"3.{BOLETUS}*1,{LILY}*2",
             "测试店", "京东快递", "JDVA3", "业务员", "", "云南奥斯迪仓", 95.0),
            # 单 B：桃胶（两边都没建档）
            ("1671823", "2026/12/26 10:00:00", "已出库", f"1.{PEACH_GUM}",
             "测试店", "京东快递", "JDVA2", "业务员", "", "云南奥斯迪仓", 18.5),
        ])

        # 本仓两张部分单（只含本仓商品行）
        self._make_src_partial("1672404", "2026-12-26", self.src_garlic, qty=1, net=13.82, gross=13.9)
        self._make_src_partial("1651008", "2026-12-16", self.src_lily, qty=2, net=19.38, gross=19.5)

        self.patchers = [
            patch.object(runner, "get_sessionmaker", side_effect=lambda key: self.makers[key]),
            patch.object(runner, "get_warehouses", return_value=[
                {"key": SRC, "name": "奥斯迪仓"}, {"key": TGT, "name": "昆明蔬菜仓"},
            ]),
            patch.object(runner.st, "record_run"),
        ]
        for p in self.patchers:
            p.start()

    def _make_src_partial(self, doc_no: str, date: str, product: Product, *, qty: float, net: float, gross: float):
        rec, _warns = create_outbound(
            self.src_db,
            {
                "customer": "测试店", "date": date, "auto_express": False,
                "remark": f"聚水潭导入 单{doc_no} 京东快递JDVA0（店铺扣点 0.6%）",
                "lines": [{"product_id": product.id, "unit": "单", "quantity": qty, "price": round(net / qty, 4)}],
            },
            operator="测试",
        )
        self.src_db.flush()
        line = self.src_db.scalars(
            select(OutboundLine).where(OutboundLine.outbound_id == rec.id, OutboundLine.line_type == "sale")
        ).first()
        line.gross_sales = gross
        line.amount = net
        rec.total_amount = net
        self.src_db.commit()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        for db in self.dbs:
            db.close()
        for eng in self.engines:
            eng.dispose()
        self.tmp.cleanup()

    def _push(self, codes, **kw):
        return runner.push_to_warehouse(SRC, TGT, files=[str(self.xlsx)], codes=codes, **kw)

    def _tgt_sale_lines(self):
        out = self.tgt_db.execute(select(Outbound)).scalars().all()
        lines = []
        for o in out:
            for ln in self.tgt_db.scalars(
                select(OutboundLine).where(OutboundLine.outbound_id == o.id, OutboundLine.line_type == "sale")
            ).all():
                lines.append((ln.product_id, ln.quantity, ln.amount, ln.gross_sales))
        return out, lines

    def test_split_keeps_lily_in_source_and_sends_only_boletus(self):
        # 只勾黑牛肝菌推昆明蔬菜仓：不再因为目标仓没有卷丹百合被卡住
        pre = self._push([BOLETUS], dry_run=True)
        self.assertEqual(pre["affected"], 1)
        self.assertEqual(pre["unmapped"], [])
        self.assertEqual(pre["requested"], 1)
        self.assertEqual(pre["already_in_source"], ["1651008"])

        res = self._push([BOLETUS], dry_run=False)
        self.assertEqual(res["created"], 1)
        self.assertEqual(res["resolved_codes"], [BOLETUS])
        out, lines = self._tgt_sale_lines()
        self.assertEqual(len(out), 1)
        self.assertIn("单1651008", out[0].remark or "")
        self.assertEqual([(pid, qty) for pid, qty, _a, _g in lines], [(self.tgt_boletus.id, 1.0)])
        # 目标仓金额 = 实收 95 − 本仓已记（gross 19.5） = 75.5
        self.assertAlmostEqual(lines[0][2], 75.5, places=2)
        self.assertAlmostEqual(float(out[0].total_amount), 75.5, places=2)

    def test_split_excludes_source_item_even_if_target_also_has_it(self):
        # 单 A：紫皮独头蒜两仓都有，但按拆单规则留在本仓；目标仓只建红彩椒，金额 29.4−13.9=15.5
        res = self._push([PEPPER], dry_run=False)
        self.assertEqual(res["created"], 1)
        self.assertEqual(res["resolved_codes"], [PEPPER])
        out, lines = self._tgt_sale_lines()
        self.assertEqual([(pid, qty) for pid, qty, _a, _g in lines], [(self.tgt_pepper.id, 1.0)])
        self.assertAlmostEqual(lines[0][2], 15.5, places=2)

    def test_dry_run_reports_only_items_missing_in_both(self):
        res = self._push([PEACH_GUM], dry_run=True)
        self.assertEqual(res["affected"], 1)
        self.assertEqual(res["requested"], 0)
        self.assertEqual(res["unmapped"], [PEACH_GUM])

    def test_all_codes_keeps_unresolved_pending_but_resolves_split_items(self):
        res = self._push([PEPPER, PEACH_GUM], dry_run=False)
        self.assertEqual(res["created"], 1)
        self.assertEqual(res["resolved_codes"], [PEPPER])
        self.assertEqual(res["remaining_codes"], [PEACH_GUM])
        self.assertIn(PEACH_GUM, res["unmapped"])

    def test_blocks_push_when_source_partial_not_built(self):
        # 本仓有属于本仓的商品行却没建过单：不猜金额，拦下并提示先处理本仓
        rec = self.src_db.execute(
            select(Outbound).where(Outbound.remark.like("%单1651008%"))
        ).scalars().first()
        self.src_db.delete(rec)
        self.src_db.commit()
        res = self._push([BOLETUS], dry_run=True)
        self.assertEqual(res["requested"], 0)
        self.assertTrue(any("本仓还有属于本仓的商品行" in (f.get("reason") or "") for f in res["failed"]))


if __name__ == "__main__":
    unittest.main()