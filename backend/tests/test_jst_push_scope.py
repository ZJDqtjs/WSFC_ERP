"""推其他仓出库：按待办商品勾选推送范围（codes）的回归测试。

场景（2026-12-26 奥斯迪仓待办实况的缩小版）：
- 待办里有 4 种未关联商品：茨菇、桃胶、雪燕、红彩椒；其中红彩椒其实属于昆明蔬菜仓；
- 推送到昆明蔬菜仓时，目标仓没有 桃胶/雪燕 的档案 → 以前一票否决，整条待办都推不动；
- 现在可以只勾选红彩椒：只解析含红彩椒的单（目标仓已建档）→ 正常建单并只把红彩椒从待办划掉，
  桃胶/雪燕 仍留在待办里，不拦红彩椒。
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
from app.models import CodeMapping, Outbound, Product
from app.services import seed_units

SRC = "src"
TGT = "tgt"
PEPPER = "红彩椒净重3斤（单果200g+）"
PEACH_GUM = "桃胶皂角米雪燕组合净重150g"
GARLIC = "紫皮独头蒜中果1斤"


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


class JstPushScopeTests(unittest.TestCase):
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

        # 两仓都有的商品：紫皮独头蒜中果1斤；只在昆明蔬菜仓（tgt）有档案的：红彩椒
        self.src_garlic = _add_order_product(self.src_db, GARLIC)
        self.src_db.add(CodeMapping(source="jushuitan", external_code=GARLIC, product_id=self.src_garlic.id))
        self.tgt_garlic = _add_order_product(self.tgt_db, GARLIC)
        self.tgt_pepper = _add_order_product(self.tgt_db, PEPPER)
        self.tgt_db.add(CodeMapping(source="jushuitan", external_code=GARLIC, product_id=self.tgt_garlic.id))
        self.tgt_db.add(CodeMapping(source="jushuitan", external_code=PEPPER, product_id=self.tgt_pepper.id))
        self.src_db.commit()
        self.tgt_db.commit()

        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.xlsx = Path(self.tmp.name) / "销售出库单_20261226_test.xlsx"
        _write_xlsx(self.xlsx, [
            # 单 A：紫皮独头蒜 + 红彩椒 组合（红彩椒只在 tgt 有档案）
            ("1672404", "2026/12/26 09:58:16", "已出库", f"2.{GARLIC}*1,{PEPPER}*1",
             "测试店", "京东快递", "JDVA1", "业务员", "", "云南奥斯迪仓", 29.4),
            # 单 B：桃胶（两仓都没档案）
            ("1671823", "2026/12/26 10:00:00", "已出库", f"1.{PEACH_GUM}",
             "测试店", "京东快递", "JDVA2", "业务员", "", "云南奥斯迪仓", 18.5),
        ])

        self.patchers = [
            patch.object(runner, "get_sessionmaker", side_effect=lambda key: self.makers[key]),
            patch.object(runner, "get_warehouses", return_value=[
                {"key": SRC, "name": "奥斯迪仓"}, {"key": TGT, "name": "昆明蔬菜仓"},
            ]),
            patch.object(runner.st, "record_run"),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        for db in self.dbs:
            db.close()
        for eng in self.engines:
            eng.dispose()
        self.tmp.cleanup()

    def _push(self, **kw):
        return runner.push_to_warehouse(
            SRC, TGT, files=[str(self.xlsx)], skip_imported=True, **kw,
        )

    def test_all_codes_dry_run_still_reports_target_unmapped(self):
        res = self._push(codes=[PEPPER, PEACH_GUM], dry_run=True)
        self.assertEqual(res["affected"], 2)             # 涉及两张单
        self.assertEqual(res["unmapped"], [PEACH_GUM])   # 桃胶在目标仓没建档
        self.assertEqual(res["requested"], 1)            # 红彩椒这张能解析出来

    def test_scoped_dry_run_ignores_unselected_unmapped_item(self):
        res = self._push(codes=[PEPPER], dry_run=True)
        self.assertEqual(res["affected"], 1)             # 只涉及红彩椒那张单
        self.assertEqual(res["unmapped"], [])            # 桃胶没勾选，不参与
        self.assertEqual(res["requested"], 1)
        self.assertEqual(res["codes"], [PEPPER])

    def test_scoped_push_creates_order_and_resolves_only_selected_code(self):
        res = self._push(codes=[PEPPER], dry_run=False)
        self.assertEqual(res["created"], 1)
        self.assertEqual(res["resolved_codes"], [PEPPER])
        self.assertEqual(res["remaining_codes"], [])
        rows = self.tgt_db.execute(select(Outbound)).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertIn("单1672404", rows[0].remark or "")
        # 桃胶单没有在目标仓建出来
        self.assertNotIn("单1671823", rows[0].remark or "")

    def test_push_all_builds_only_settled_docs_and_keeps_unresolved_code(self):
        res = self._push(codes=[PEPPER, PEACH_GUM], dry_run=False)
        # 红彩椒单建成；桃胶单因目标仓缺档案建不出
        self.assertEqual(res["created"], 1)
        self.assertEqual(res["resolved_codes"], [PEPPER])
        self.assertEqual(res["remaining_codes"], [PEACH_GUM])
        self.assertIn(PEACH_GUM, res["unmapped"])


if __name__ == "__main__":
    unittest.main()