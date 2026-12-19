"""回归测试：
1. 盘点调整原因分级（real_loss / book_correction / fresh_daily / 历史未分类）与月度结转过滤；
2. 通用系统待办中心（SystemTodo）增删改查与 dedupe_key 幂等；
3. 鲜货现采需求演算、3-Sheet Excel 导出→采货表导入闭环、自动昨日盘点与排除白名单。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.fresh_demand import (
    build_demand_workbook,
    compute_demand_qty,
    excel_roundup_zero,
    parse_procurement_sheet,
    parse_sales_outbound_excel,
)
from app.models import Inbound, Product, StockMovement, SystemTodo, User
from app.routers.express_reconcile import _compute_stocktake_diff, close_stock_loss, StockLossCloseIn
from app.routers.fresh import (
    FreshSettingsIn,
    StocktakeApplyIn,
    StocktakeApplyItemIn,
    StocktakePreviewIn,
    fresh_stocktake_apply,
    fresh_stocktake_preview,
    get_fresh_settings,
    save_fresh_settings,
)
from app.routers.inventory import AdjustIn, adjust_stock, delete_adjustment, list_adjustments
from app.routers.todos import (
    SystemTodoCreateIn,
    SystemTodoUpdateIn,
    create_system_todo,
    delete_system_todo,
    list_system_todos,
    update_system_todo,
)
from app.services import recompute_product


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False)


class _DummyUser:
    name = "tester"
    role = "admin"


class TestStockLossReasonAndSystemTodos(unittest.TestCase):
    def setUp(self):
        self.maker = _make_memory_db()
        self.db = self.maker()
        self.user = _DummyUser()

        # 创建一个带初始入库的蔬菜商品（100 公斤，单价 10 元/公斤 = 0.01 元/克）
        self.prod = Product(
            name="黑紫土豆",
            category="蔬菜",
            product_type="stock",
            base_unit="克",
            default_unit="公斤",
            conversions={"克": 1.0, "公斤": 1000.0},
            unit_cost=0.01,
            is_active=True,
        )
        self.db.add(self.prod)
        self.db.flush()
        self.db.add(StockMovement(
            product_id=self.prod.id,
            move_type="in",
            quantity_base=100_000.0,  # 100 kg
            amount=1000.0,            # 10 元/kg
            ref_type="inbound",
            date="2026-12-01",
            operator="tester",
        ))
        self.db.flush()
        recompute_product(self.db, self.prod.id)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_adjust_reason_and_stock_loss_filtering(self):
        # 1) 真实损耗 -5kg（应进入盘点结转 = 50 元）
        r1 = adjust_stock(
            AdjustIn(product_id=self.prod.id, quantity="-5", date="2026-12-10", adjust_reason="real_loss", remark="腐烂丢弃"),
            db=self.db, user=self.user,
        )
        self.assertTrue(r1["adjusted"])

        # 2) 漏入库盘盈 +20kg（默认归 book_correction，绝不进利润）
        r2 = adjust_stock(
            AdjustIn(product_id=self.prod.id, quantity="+20", date="2026-12-11", remark="之前漏录一车"),
            db=self.db, user=self.user,
        )
        self.assertTrue(r2["adjusted"])

        # 3) 历史未分类旧记录（adjust_reason=""，+50kg 盘盈 + -2kg 盘亏）默认屏蔽
        self.db.add(StockMovement(
            product_id=self.prod.id, move_type="adjust", quantity_base=50_000.0,
            amount=500.0, ref_type="manual", adjust_reason="", date="2026-12-05", operator="legacy",
        ))
        self.db.add(StockMovement(
            product_id=self.prod.id, move_type="adjust", quantity_base=-2_000.0,
            amount=20.0, ref_type="manual", adjust_reason="", date="2026-12-06", operator="legacy",
        ))
        # 4) 鲜货日清盘亏 -3kg（计入真实损耗 = 30 元）与 鲜货日清盘盈 +4kg（屏蔽进 book_correction）
        self.db.add(StockMovement(
            product_id=self.prod.id, move_type="adjust", quantity_base=-3_000.0,
            amount=30.0, ref_type="manual", adjust_reason="fresh_daily", date="2026-12-15", operator="tester",
        ))
        self.db.add(StockMovement(
            product_id=self.prod.id, move_type="adjust", quantity_base=4_000.0,
            amount=40.0, ref_type="manual", adjust_reason="fresh_daily", date="2026-12-16", operator="tester",
        ))
        self.db.commit()

        # 校验 list_adjustments 返回 adjust_reason 与标签
        adjs = list_adjustments(db=self.db, user=self.user)
        reasons = {a["adjust_reason"] for a in adjs}
        self.assertIn("real_loss", reasons)
        self.assertIn("book_correction", reasons)
        self.assertIn("fresh_daily", reasons)

        # 校验 _compute_stocktake_diff 默认仅认真实损耗（50 + 30 = 80），屏蔽 book_correction 与 legacy
        with patch("app.routers.express_reconcile.key_exists", return_value=True), \
             patch("app.routers.express_reconcile.get_sessionmaker", return_value=self.maker), \
             patch("app.routers.express_reconcile.current_warehouse_name", return_value="测试仓"):
            diff = _compute_stocktake_diff("wh01", "2026-12")
            self.assertAlmostEqual(diff["loss_value"], 80.0, places=2)
            self.assertAlmostEqual(diff["gain_value"], 0.0, places=2)
            self.assertAlmostEqual(diff["net_loss"], 80.0, places=2)
            # book_correction 含 +20kg(200) + fresh_daily 盘盈 +4kg(40) = 240
            self.assertAlmostEqual(diff["excluded_book_gain"], 240.0, places=2)
            self.assertEqual(diff["legacy_lines"], 2)
            self.assertAlmostEqual(diff["legacy_gain"], 500.0, places=2)
            self.assertAlmostEqual(diff["legacy_loss"], 20.0, places=2)

            cl = close_stock_loss(
                StockLossCloseIn(month="2026-12", warehouse_key="wh01"),
                db=self.db, user=self.user,
            )
            self.assertAlmostEqual(cl["closure"]["net_loss"], 80.0, places=2)

    def test_system_todos_crud_and_dedupe(self):
        c1 = create_system_todo(
            SystemTodoCreateIn(
                title="核对临时工资",
                detail="11月/12月彩椒零时工待确认",
                category="finance",
                priority="high",
                warehouse_key="wh01",
                link_page="ledger",
                dedupe_key="temp_wage_check",
            ),
            db=self.db, user=self.user,
        )
        self.assertTrue(c1["created"])
        tid = c1["item"]["id"]

        # 相同 dedupe_key 幂等更新，不重复建行
        c2 = create_system_todo(
            SystemTodoCreateIn(
                title="核对临时工资（已更新）",
                detail="补充金额明细",
                category="finance",
                priority="high",
                dedupe_key="temp_wage_check",
            ),
            db=self.db, user=self.user,
        )
        self.assertFalse(c2["created"])
        self.assertEqual(c2["item"]["id"], tid)

        lst = list_system_todos(status="pending", db=self.db, user=self.user)
        self.assertEqual(lst["pending_count"], 1)
        self.assertEqual(lst["items"][0]["title"], "核对临时工资（已更新）")

        upd = update_system_todo(tid, SystemTodoUpdateIn(status="done"), db=self.db, user=self.user)
        self.assertEqual(upd["item"]["status"], "done")
        self.assertEqual(list_system_todos(status="pending", db=self.db, user=self.user)["pending_count"], 0)

        delete_system_todo(tid, db=self.db, user=self.user)
        self.assertEqual(len(list_system_todos(status="all", db=self.db, user=self.user)["items"]), 0)


class TestFreshDemandAndAutoStocktake(unittest.TestCase):
    def setUp(self):
        self.maker = _make_memory_db()
        self.db = self.maker()
        self.user = _DummyUser()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp.name) / "fresh_config_test.json"

        def add_prod(name, cat, kg_stock, unit_cost_kg=10.0):
            p = Product(
                name=name, category=cat, product_type="stock",
                base_unit="克", default_unit="公斤",
                conversions={"克": 1.0, "公斤": 1000.0},
                unit_cost=unit_cost_kg / 1000.0, is_active=True,
            )
            self.db.add(p)
            self.db.flush()
            if kg_stock:
                self.db.add(StockMovement(
                    product_id=p.id, move_type="in", quantity_base=kg_stock * 1000.0,
                    amount=kg_stock * unit_cost_kg, ref_type="inbound",
                    date="2026-12-18", operator="tester",
                ))
                self.db.flush()
                recompute_product(self.db, p.id)
            return p

        self.p_potato = add_prod("黑紫土豆", "蔬菜", 12.0, 8.0)     # 账面 12kg，采货表填 5kg → 调 -7kg
        self.p_celery = add_prod("水果西芹", "蔬菜", 1.0, 6.0)      # 账面 1kg，采货表填 2kg → 调 +1kg(盘盈)
        self.p_tomato = add_prod("老味道番茄", "蔬菜", 9.0, 12.0)   # 账面 9kg，采货表留空 → 清零 0kg(-9kg)
        self.p_orange = add_prod("冰糖橙", "水果", 50.0, 7.0)       # 账面 50kg，加白名单 → 绝不清零
        self.p_unlisted = add_prod("油麦菜", "蔬菜", 6.0, 5.0)      # 未上采货表 → clear_unlisted=True 时清零
        self.p_dry = add_prod("香菇干货", "干货", 30.0, 40.0)       # 干货 → 不参与自动日清
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_excel_roundup_and_workbook_roundtrip(self):
        self.assertEqual(excel_roundup_zero((35 - 5) / 0.9), 34)
        self.assertEqual(excel_roundup_zero((1.5 - 5) / 0.95), -4)
        self.assertEqual(compute_demand_qty(44.25, None, 0.9), 50)

        items = [
            {"date": "2026/12/19", "category": "黑紫土豆", "stock_qty": 5, "order_qty": 35, "yield_rate": 0.9, "remark": ""},
            {"date": "2026/12/19", "category": "西芹", "stock_qty": 2, "order_qty": 16, "yield_rate": 0.9, "remark": ""},
            {"date": "2026/12/19", "category": "老味道番茄", "stock_qty": None, "order_qty": 44.25, "yield_rate": 0.9, "remark": ""},
            {"date": "2026/12/19", "category": "冰糖橙", "stock_qty": None, "order_qty": 9, "yield_rate": 0.9, "remark": "够"},
        ]
        raw = build_demand_workbook(items, [], [], "2026-12-19")
        parsed = parse_procurement_sheet(raw)
        self.assertEqual(parsed["date_str"], "2026-12-19")
        self.assertEqual(parsed["stocktake_date"], "2026-12-18")
        self.assertEqual(parsed["filled_stock_count"], 2)
        self.assertEqual(parsed["blank_stock_count"], 2)
        by_cat = {x["category"]: x for x in parsed["order_items"]}
        self.assertEqual(by_cat["黑紫土豆"]["stock_qty"], 5)
        self.assertTrue(by_cat["黑紫土豆"]["stock_provided"])
        self.assertIsNone(by_cat["老味道番茄"]["stock_qty"])
        self.assertFalse(by_cat["老味道番茄"]["stock_provided"])

    def test_fresh_auto_stocktake_whitelist_idempotency_and_rollback(self):
        with patch("app.routers.fresh._config_file", return_value=self.cfg_path):
            # 把 冰糖橙 加入排除白名单
            save_fresh_settings(
                FreshSettingsIn(exclude_stocktake_ids=[self.p_orange.id]),
                db=self.db, user=self.user,
            )
            st = get_fresh_settings(db=self.db, user=self.user)
            self.assertEqual(st["exclude_stocktake_ids"], [self.p_orange.id])

            prev = fresh_stocktake_preview(
                StocktakePreviewIn(
                    sheet_date="2026-12-19",
                    clear_unlisted_fresh=True,
                    items=[
                        {"category": "黑紫土豆", "stock_qty": 5, "stock_provided": True},
                        {"category": "西芹", "stock_qty": 2, "stock_provided": True},
                        {"category": "老味道番茄", "stock_qty": None, "stock_provided": False},
                        {"category": "冰糖橙", "stock_qty": None, "stock_provided": False},
                    ],
                ),
                db=self.db, user=self.user,
            )
            self.assertEqual(prev["stocktake_date"], "2026-12-18")
            rows_by_pid = {r["product_id"]: r for r in prev["rows"]}
            # 黑紫土豆 12 -> 5 (-7), 水果西芹(西芹别名) 1 -> 2 (+1), 老味道番茄 9 -> 0 (-9), 油麦菜 6 -> 0 (-6)
            self.assertAlmostEqual(rows_by_pid[self.p_potato.id]["delta"], -7.0, places=2)
            self.assertAlmostEqual(rows_by_pid[self.p_celery.id]["delta"], 1.0, places=2)
            self.assertAlmostEqual(rows_by_pid[self.p_tomato.id]["delta"], -9.0, places=2)
            self.assertAlmostEqual(rows_by_pid[self.p_unlisted.id]["delta"], -6.0, places=2)
            # 冰糖橙（白名单）与 香菇干货（干货）均未被改动
            self.assertNotIn(self.p_orange.id, rows_by_pid)
            self.assertNotIn(self.p_dry.id, rows_by_pid)
            self.assertEqual([x["product_id"] for x in prev["skipped_whitelist"]], [self.p_orange.id])

            # 正式应用昨日盘点
            res1 = fresh_stocktake_apply(
                StocktakeApplyIn(
                    sheet_date="2026-12-19",
                    stocktake_date="2026-12-18",
                    replace_existing=True,
                    items=[
                        StocktakeApplyItemIn(product_id=r["product_id"], target_stock=r["target_stock"], source_tag=r["source_tag"])
                        for r in prev["rows"]
                    ],
                ),
                db=self.db, user=self.user,
            )
            self.assertEqual(res1["applied_count"], 4)
            self.db.refresh(self.p_potato)
            self.db.refresh(self.p_celery)
            self.db.refresh(self.p_tomato)
            self.db.refresh(self.p_orange)
            self.assertAlmostEqual(self.p_potato.stock / 1000.0, 5.0, places=2)
            self.assertAlmostEqual(self.p_celery.stock / 1000.0, 2.0, places=2)
            self.assertAlmostEqual(self.p_tomato.stock / 1000.0, 0.0, places=2)
            self.assertAlmostEqual(self.p_orange.stock / 1000.0, 50.0, places=2)

            # 同日幂等重跑（把黑紫土豆改盘为 6kg）：应自动替换旧记录而非叠加
            res2 = fresh_stocktake_apply(
                StocktakeApplyIn(
                    sheet_date="2026-12-19",
                    stocktake_date="2026-12-18",
                    replace_existing=True,
                    items=[
                        StocktakeApplyItemIn(product_id=self.p_potato.id, target_stock=6.0, source_tag="filled"),
                    ],
                ),
                db=self.db, user=self.user,
            )
            self.assertEqual(res2["replaced_count"], 4)
            self.assertEqual(res2["applied_count"], 1)
            self.db.refresh(self.p_potato)
            self.db.refresh(self.p_tomato)
            self.assertAlmostEqual(self.p_potato.stock / 1000.0, 6.0, places=2)
            self.assertAlmostEqual(self.p_tomato.stock / 1000.0, 9.0, places=2)

            # 单条回退（复用 delete_adjustment）
            adj_id = res2["items"][0]["adjustment_id"]
            delete_adjustment(adj_id, db=self.db, user=self.user)
            self.db.refresh(self.p_potato)
            self.assertAlmostEqual(self.p_potato.stock / 1000.0, 12.0, places=2)

    def test_sales_outbound_excel_parsing_and_void_filter(self):
        import io
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["出仓单号", "店铺名称", "出库日期", "状态", "卖家备注", "商品信息", "买家账号"])
        ws.append(["1001", "梓云茶蔬菜源头直发京东自营专区", "2026/12/19 09:13:02", "待出库", "", "1.彩椒净重1.5斤(120g+)*2", "u1"])
        ws.append(["1002", "梓云茶蔬菜源头直发京东自营专区", "2026/12/19 09:14:00", "待出库", "", "1.黑紫土豆3斤*1,水果西芹2斤*2", "u2"])
        ws.append(["1003", "梓云茶蔬菜源头直发京东自营专区", "2026/12/19 09:15:00", "待出库", "", "1.石屏包浆豆腐净重520g*2盒*1", "u3"])
        ws.append(["1004", "梓云茶蔬菜源头直发京东自营专区", "2026/12/19 09:16:00", "已作废", "", "1.老味道番茄3斤*10", "u4"])
        ws.append(["1005", "梓云茶蔬菜源头直发京东自营专区", "2026/12/19 09:17:00", "待出库", "订单已取消", "1.牛奶芋头4斤*5", "u5"])
        buf = io.BytesIO()
        wb.save(buf)

        res = parse_sales_outbound_excel(buf.getvalue())
        self.assertEqual(res["date_str"], "2026-12-19")
        self.assertEqual(res["stocktake_date"], "2026-12-18")
        self.assertEqual(res["order_count"], 3)
        self.assertEqual(res["void_count"], 2)
        by_cat = {x["category"]: x for x in res["order_items"]}
        self.assertAlmostEqual(by_cat["山东彩椒(单果120+)"]["order_qty"], 1.5, places=2)
        self.assertAlmostEqual(by_cat["黑紫土豆"]["order_qty"], 1.5, places=2)
        self.assertAlmostEqual(by_cat["西芹"]["order_qty"], 2.0, places=2)
        self.assertEqual(by_cat["石屏包浆豆腐"]["order_qty"], 2)
        self.assertIsNone(by_cat["老味道番茄"]["order_qty"])
        self.assertIsNone(by_cat["牛奶芋头"]["order_qty"])

        xlsx_bytes = build_demand_workbook(res["order_items"], res["spec_detail"], res["void_rows"], res["date_str"])
        self.assertGreater(len(xlsx_bytes), 4000)

        ext_path = os.getenv("FRESH_TEST_XLSX", "").strip()
        if ext_path and Path(ext_path).is_file():
            ext_res = parse_sales_outbound_excel(Path(ext_path).read_bytes())
            self.assertGreater(ext_res["order_count"], 0)

    def test_fresh_sync_jst_and_draft_persistence(self):
        import io
        import openpyxl
        from app.routers.fresh import (
            FreshDraftSaveIn,
            FreshSyncJstIn,
            _resolve_jst_fresh_target,
            fresh_sync_from_jst,
            get_fresh_draft,
            save_fresh_draft,
        )

        fake_jst_settings = {
            "globals": {"cookie": "sid=test", "owner_co_id": "100"},
            "warehouses": {
                "wh01": {
                    "targets": [
                        {"co_id": "14618639", "name": "芳谊昆明自持打单仓"},
                        {"co_id": "14643369", "name": "云南西红柿仓库"},
                    ]
                }
            },
        }
        with patch("app.routers.fresh.jst_st.load", return_value=fake_jst_settings):
            cid, cname, all_t = _resolve_jst_fresh_target("wh01", {})
            self.assertEqual(cid, "14618639")
            self.assertEqual(cname, "芳谊昆明自持打单仓")
            self.assertEqual(len(all_t), 2)

        # 生成模拟聚水潭导出 xlsx 文件
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["出仓单号", "店铺名称", "出库日期", "状态", "卖家备注", "商品信息", "买家账号"])
        ws.append(["2001", "梓云茶蔬菜源头直发京东自营专区", "2026/12/19 09:00:00", "待出库", "", "1.黑紫土豆3斤*2,水果西芹2斤*1", "u1"])
        fake_xlsx = Path(self.tmp.name) / "fake_jst.xlsx"
        wb.save(fake_xlsx)

        draft_path = Path(self.tmp.name) / "fresh_draft_test.json"

        class _FakeExporter:
            def __init__(self, cfg, on_cookie=None):
                self.cfg = cfg

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return None

            def export_with_retries(self, start, end):
                return fake_xlsx

        with patch("app.routers.fresh._config_file", return_value=self.cfg_path), \
             patch("app.routers.fresh._draft_file", return_value=draft_path), \
             patch("app.routers.fresh.get_current_key", return_value="wh01"), \
             patch("app.routers.fresh.jst_st.load", return_value=fake_jst_settings), \
             patch("app.routers.fresh.jst_runner._build_config") as mock_bcfg, \
             patch("app.routers.fresh.Exporter", _FakeExporter):
            from app.jst.config import JstConfig
            mock_bcfg.return_value = JstConfig(cookie="sid=test", authorize_co_id="14618639", output_dir=Path(self.tmp.name))

            # 首次同步聚水潭
            res1 = fresh_sync_from_jst(FreshSyncJstIn(date="2026-12-19"), db=self.db, user=self.user)
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["target_co_id"], "14618639")
            self.assertEqual(res1["order_count"], 1)
            self.assertEqual(res1["stocktake_date"], "2026-12-18")
            by_cat = {x["category"]: x for x in res1["order_items"]}
            self.assertAlmostEqual(by_cat["黑紫土豆"]["order_qty"], 3.0, places=2)
            self.assertEqual(by_cat["黑紫土豆"]["product_id"], self.p_potato.id)

            # 用户在页面里填了 黑紫土豆=5 并保存草稿
            by_cat["黑紫土豆"]["stock_qty"] = 5
            by_cat["黑紫土豆"]["stock_provided"] = True
            save_fresh_draft(FreshDraftSaveIn(date_str="2026-12-19", draft=res1), user=self.user)

            dr = get_fresh_draft(date_str="2026-12-19", db=self.db, user=self.user)
            self.assertTrue(dr["exists"])
            dr_cat = {x["category"]: x for x in dr["draft"]["order_items"]}
            self.assertEqual(dr_cat["黑紫土豆"]["stock_qty"], 5)

            # 再次同步聚水潭：之前填的 黑紫土豆=5 应保留不丢
            res2 = fresh_sync_from_jst(FreshSyncJstIn(date="2026-12-19"), db=self.db, user=self.user)
            by_cat2 = {x["category"]: x for x in res2["order_items"]}
            self.assertEqual(by_cat2["黑紫土豆"]["stock_qty"], 5)
            self.assertTrue(by_cat2["黑紫土豆"]["stock_provided"])


if __name__ == "__main__":
    unittest.main()
