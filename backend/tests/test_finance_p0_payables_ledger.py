"""P0 付款日期、管理账完整性、代发分组与部分反冲、销售退货边界及写后缓存失效单元测试。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import Base
from app.finance.cache import get_finance_version
from app.ledger_sync import dropship_batch_sync_key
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
)
from app.routers.ledger import (
    AiLedgerConfirmIn,
    AiLedgerConfirmItem,
    FinanceMonthAdjustIn,
    LedgerEntryIn,
    LedgerEntryUpdate,
    ai_confirm_ledger,
    create_ledger,
    delete_ledger,
    save_finance_month_adjust,
    update_ledger,
)
from app.routers.payables import (
    PayBatchIn,
    PayIn,
    list_dropship_bills,
    pay_bill,
    pay_bills_batch,
)
from app.services import create_sales_return


def _make_memory_sessionmaker():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False)


class _DummyUser:
    name = "boss"


class TestFinanceP0PayablesLedger(unittest.TestCase):
    def setUp(self):
        self.central_maker = _make_memory_sessionmaker()
        self.wh1_maker = _make_memory_sessionmaker()
        self.warehouses = [
            {"key": "aosidi", "name": "一号干货仓"},
            {"key": "wh01", "name": "二号蔬菜仓"},
        ]

    def _maker_for(self, key: str):
        if key == "wh01":
            return self.wh1_maker
        return self.central_maker

    def _patches(self):
        return (
            patch("app.routers.ledger.get_warehouses", return_value=self.warehouses),
            patch("app.routers.ledger.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.routers.ledger.get_sessionmaker", side_effect=self._maker_for),
            patch("app.routers.ledger.current_warehouse_name", side_effect=lambda k: {"aosidi": "一号干货仓", "wh01": "二号蔬菜仓"}.get(k, k)),
            patch("app.ledger_sync.get_warehouses", return_value=self.warehouses),
            patch("app.ledger_sync.key_exists", side_effect=lambda k: k in ("aosidi", "wh01")),
            patch("app.ledger_sync.get_sessionmaker", side_effect=self._maker_for),
            patch("app.ledger_sync.current_warehouse_name", side_effect=lambda k: {"aosidi": "一号干货仓", "wh01": "二号蔬菜仓"}.get(k, k)),
            patch("app.routers.payables.get_current_key", return_value="wh01"),
            patch("app.database.get_current_key", return_value="wh01"),
        )

    # ---------------- T04: 代发销售退货保留 is_dropship=True ----------------
    def test_t04_sales_return_preserves_is_dropship(self):
        with self.wh1_maker() as db:
            p_ds = Product(
                name="冰糖橙5斤(代发)", category="水果", product_type="order",
                base_unit="单", default_unit="单", conversions={"单": 1.0}, unit_cost=20.0,
            )
            p_stk = Product(
                name="普通土豆", category="蔬菜", product_type="stock",
                base_unit="公斤", default_unit="公斤", conversions={"公斤": 1.0}, unit_cost=3.0,
            )
            db.add_all([p_ds, p_stk])
            db.flush()

            ob = Outbound(
                code="CK2026-12-01-001", date="2026-12-01", customer="测试店",
                total_amount=150.0, total_cogs=70.0, pay_status="paid",
            )
            db.add(ob)
            db.flush()
            l_ds = OutboundLine(
                outbound_id=ob.id, product_id=p_ds.id, line_type="sale",
                spec="5斤", unit="单", quantity=2.0, quantity_base=2.0,
                unit_price=50.0, amount=100.0, cogs=40.0, is_dropship=True,
            )
            l_stk = OutboundLine(
                outbound_id=ob.id, product_id=p_stk.id, line_type="sale",
                spec="", unit="公斤", quantity=10.0, quantity_base=10.0,
                unit_price=5.0, amount=50.0, cogs=30.0, is_dropship=False,
            )
            db.add_all([l_ds, l_stk])
            db.commit()

            ret = create_sales_return(
                db, ob.id,
                items=[
                    {"line_id": l_ds.id, "quantity": 1.0},
                    {"line_id": l_stk.id, "quantity": 4.0},
                ],
                date="2026-12-02",
                operator="boss",
            )
            db.commit()

            ret_lines = list(db.execute(
                select(OutboundLine).where(OutboundLine.outbound_id == ret.id)
            ).scalars())
            by_src = {rl.src_line_id: rl for rl in ret_lines}
            self.assertTrue(by_src[l_ds.id].is_dropship)
            self.assertFalse(by_src[l_stk.id].is_dropship)
            self.assertAlmostEqual(by_src[l_ds.id].amount, -50.0, places=2)
            self.assertAlmostEqual(by_src[l_ds.id].cogs, -20.0, places=2)

    # ---------------- T05: 同请求重复 line_id 拦截超退 ----------------
    def test_t05_sales_return_blocks_duplicate_line_id_over_return(self):
        with self.wh1_maker() as db:
            p = Product(
                name="测试菜品", category="蔬菜", product_type="order",
                base_unit="单", default_unit="单", conversions={"单": 1.0},
            )
            db.add(p)
            db.flush()
            ob = Outbound(
                code="CK2026-12-01-002", date="2026-12-01", customer="测试店",
                total_amount=100.0, total_cogs=60.0, pay_status="paid",
            )
            db.add(ob)
            db.flush()
            line = OutboundLine(
                outbound_id=ob.id, product_id=p.id, line_type="sale",
                unit="单", quantity=10.0, quantity_base=10.0,
                unit_price=10.0, amount=100.0, cogs=60.0, is_dropship=True,
            )
            db.add(line)
            db.commit()

            # 同请求重复传同一 line_id：6 + 6 = 12 > 10，必须被拦截！
            with self.assertRaises(ValueError) as ctx:
                create_sales_return(
                    db, ob.id,
                    items=[
                        {"line_id": line.id, "quantity": 6.0},
                        {"line_id": line.id, "quantity": 6.0},
                    ],
                    date="2026-12-03",
                    operator="boss",
                )
            self.assertIn("最多还能退", str(ctx.exception))

            # 同请求重复传同一 line_id 但合并未超限：3 + 4 = 7 <= 10 → 合并成 1 条 -7 的退货行
            ret = create_sales_return(
                db, ob.id,
                items=[
                    {"line_id": line.id, "quantity": 3.0},
                    {"line_id": line.id, "quantity": 4.0},
                ],
                date="2026-12-03",
                operator="boss",
            )
            db.commit()
            ret_lines = list(db.execute(
                select(OutboundLine).where(OutboundLine.outbound_id == ret.id)
            ).scalars())
            self.assertEqual(len(ret_lines), 1)
            self.assertAlmostEqual(ret_lines[0].quantity, -7.0, places=4)
            self.assertTrue(ret_lines[0].is_dropship)

    # ---------------- T06: 12 月补录 11 月付款，paid_at 与管理账日期一致 ----------------
    def test_t06_backdated_payment_date_consistency(self):
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            with self.wh1_maker() as wh1:
                prod = Product(
                    name="黑紫土豆", category="蔬菜", product_type="stock",
                    base_unit="公斤", default_unit="公斤", conversions={"公斤": 1.0},
                )
                wh1.add(prod)
                wh1.flush()

                inb = Inbound(
                    code="RK2026-11-20-001", product_id=prod.id, unit="公斤",
                    quantity=100.0, quantity_base=100.0, unit_price=5.0,
                    total_amount=500.0, supplier="菜农老李", date="2026-11-20",
                    pay_status="unpaid", paid_at="", paid_amount=0.0, operator="boss",
                )
                wh1.add(inb)
                wh1.flush()
                fin = FinanceRecord(
                    type="expense", category="采购支出", amount=500.0,
                    date="2026-11-20", ref_type="inbound", ref_id=inb.id,
                    pay_status="unpaid", paid_at="", operator="boss",
                )
                ob = Outbound(
                    code="CK2026-11-22-001", date="2026-11-22", customer="京东店",
                    total_amount=300.0, total_cogs=180.0, pay_status="paid",
                )
                wh1.add_all([fin, ob])
                wh1.flush()
                ds1 = DropshipBill(
                    outbound_id=ob.id, outbound_code=ob.code, date="2026-11-22",
                    product_id=prod.id, product_name="黑紫土豆", spec="5斤",
                    quantity=2, amount=80.0, pay_status="unpaid",
                )
                ds2 = DropshipBill(
                    outbound_id=ob.id, outbound_code=ob.code, date="2026-11-22",
                    product_id=prod.id, product_name="黑紫土豆", spec="10斤",
                    quantity=1, amount=100.0, pay_status="unpaid",
                )
                wh1.add_all([ds1, ds2])
                wh1.commit()

                # 1) 单笔补录 11-28 付款（含手续费 4 元）
                v_before = get_finance_version("wh01", domains={"payables", "cashflow", "balances", "report"})
                res_inb = pay_bill(
                    PayIn(kind="inbound", id=inb.id, paid=True, fee=4.0, date="2026-11-28", sync_to_ledger=True),
                    db=wh1, user=_DummyUser(),
                )
                v_after = get_finance_version("wh01", domains={"payables", "cashflow", "balances", "report"})
                self.assertNotEqual(v_before, v_after)
                self.assertEqual(res_inb["paid_at"], "2026-11-28")
                self.assertTrue(res_inb["ledger_synced"])

                wh1.refresh(inb)
                wh1.refresh(fin)
                self.assertEqual(inb.paid_at, "2026-11-28")
                self.assertEqual(fin.paid_at, "2026-11-28")
                fee_oe = wh1.execute(select(OtherExpense).where(OtherExpense.category == "手续费")).scalar_one()
                self.assertEqual(fee_oe.date, "2026-11-28")
                self.assertEqual(fee_oe.paid_at, "2026-11-28")

                # 2) 批量补录代发 11-29 付款
                v_before_b = get_finance_version("wh01", domains={"payables", "report"})
                res_ds = pay_bills_batch(
                    PayBatchIn(kind="dropship_item", ids=[ds1.id, ds2.id], paid=True, fee=2.0, date="2026-11-29", sync_to_ledger=True),
                    db=wh1, user=_DummyUser(),
                )
                v_after_b = get_finance_version("wh01", domains={"payables", "report"})
                self.assertNotEqual(v_before_b, v_after_b)
                self.assertTrue(res_ds["ledger_synced"])
                wh1.refresh(ds1)
                wh1.refresh(ds2)
                self.assertEqual(ds1.paid_at, "2026-11-29")
                self.assertEqual(ds2.paid_at, "2026-11-29")

                # 校验中央管理账日期全部与实付日期一致（均为 11 月，绝不错落到今天！）
                with self.central_maker() as cdb:
                    entries = list(cdb.execute(select(LedgerEntry)).scalars())
                    by_cat = {}
                    for e in entries:
                        by_cat.setdefault(e.category, []).append(e)
                    self.assertEqual(by_cat["采货货款"][0].date, "2026-11-28")
                    self.assertEqual(by_cat["采货货款"][0].paid_at, "2026-11-28")
                    self.assertEqual(by_cat["代发结款"][0].date, "2026-11-29")
                    self.assertEqual(by_cat["代发结款"][0].paid_at, "2026-11-29")
                    fee_dates = sorted(e.date for e in by_cat["转账手续费"])
                    self.assertEqual(fee_dates, ["2026-11-28", "2026-11-29"])
        finally:
            for p in patches:
                p.stop()

    # ---------------- T08: 代发 A/B/C 批量支付后单独撤销 B，管理账仅保留 A+C ----------------
    def test_t08_dropship_batch_pay_and_partial_rollback(self):
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            with self.wh1_maker() as wh1:
                prod = Product(
                    name="冰糖橙", category="水果", product_type="order",
                    base_unit="单", default_unit="单", conversions={"单": 1.0},
                )
                wh1.add(prod)
                wh1.flush()
                ob = Outbound(
                    code="CK2026-12-05-001", date="2026-12-05", customer="自营店",
                    total_amount=900.0, total_cogs=600.0, pay_status="paid",
                )
                wh1.add(ob)
                wh1.flush()
                ba = DropshipBill(outbound_id=ob.id, outbound_code=ob.code, date="2026-12-05", product_id=prod.id, product_name="冰糖橙", spec="A", quantity=1, amount=100.0, pay_status="unpaid")
                bb = DropshipBill(outbound_id=ob.id, outbound_code=ob.code, date="2026-12-05", product_id=prod.id, product_name="冰糖橙", spec="B", quantity=2, amount=200.0, pay_status="unpaid")
                bc = DropshipBill(outbound_id=ob.id, outbound_code=ob.code, date="2026-12-05", product_id=prod.id, product_name="冰糖橙", spec="C", quantity=3, amount=300.0, pay_status="unpaid")
                wh1.add_all([ba, bb, bc])
                wh1.commit()

                # 1) A/B/C 批量支付 → 管理账合计 600
                r1 = pay_bills_batch(
                    PayBatchIn(kind="dropship_item", ids=[ba.id, bb.id, bc.id], paid=True, date="2026-12-05", sync_to_ledger=True),
                    db=wh1, user=_DummyUser(),
                )
                self.assertTrue(r1["ledger_synced"])
                with self.central_maker() as cdb:
                    ds_rows = list(cdb.execute(select(LedgerEntry).where(LedgerEntry.category == "代发结款")).scalars())
                    self.assertEqual(len(ds_rows), 1)
                    self.assertAlmostEqual(sum(e.amount for e in ds_rows), 600.0, places=2)

                # 2) 单独撤销 B → 管理账精确保留 A+C = 400
                r2 = pay_bill(
                    PayIn(kind="dropship_item", id=bb.id, paid=False, sync_to_ledger=True),
                    db=wh1, user=_DummyUser(),
                )
                self.assertTrue(r2["ledger_synced"])
                with self.central_maker() as cdb:
                    ds_rows = list(cdb.execute(select(LedgerEntry).where(LedgerEntry.category == "代发结款")).scalars())
                    self.assertAlmostEqual(sum(e.amount for e in ds_rows), 400.0, places=2)

                # 3) 重复撤销 B（已不存在于管理账）→ ledger_synced 必须诚实返回 False（不再被 or (not paid) 掩盖）
                r2_dup = pay_bill(
                    PayIn(kind="dropship_item", id=bb.id, paid=False, sync_to_ledger=True),
                    db=wh1, user=_DummyUser(),
                )
                self.assertFalse(r2_dup["ledger_synced"])

                # 4) 再批量撤销 A → 仅剩 C = 300，sync_key 收敛为单条键 dropship:wh01:{bc.id}
                r3 = pay_bills_batch(
                    PayBatchIn(kind="dropship_item", ids=[ba.id], paid=False, sync_to_ledger=True),
                    db=wh1, user=_DummyUser(),
                )
                self.assertTrue(r3["ledger_synced"])
                with self.central_maker() as cdb:
                    ds_rows = list(cdb.execute(select(LedgerEntry).where(LedgerEntry.category == "代发结款")).scalars())
                    self.assertEqual(len(ds_rows), 1)
                    self.assertAlmostEqual(ds_rows[0].amount, 300.0, places=2)
                    self.assertEqual(ds_rows[0].sync_key, f"dropship:wh01:{bc.id}")

                # 5) 最后撤销 C → 管理账彻底清零
                r4 = pay_bill(
                    PayIn(kind="dropship_item", id=bc.id, paid=False, sync_to_ledger=True),
                    db=wh1, user=_DummyUser(),
                )
                self.assertTrue(r4["ledger_synced"])
                with self.central_maker() as cdb:
                    ds_rows = list(cdb.execute(select(LedgerEntry).where(LedgerEntry.category == "代发结款")).scalars())
                    self.assertEqual(len(ds_rows), 0)

                # 6) 兼容历史遗留无清单旧批量同步键（dropship_item_batch:wh01:...）的整批撤销
                legacy_sk = dropship_batch_sync_key("wh01", "dropship_item", [ba.id, bb.id])
                with self.central_maker() as cdb:
                    cdb.add(LedgerEntry(
                        date="2026-12-01", direction="expense", nature="goods_purchase",
                        category="代发结款", amount=300.0, scope_type="warehouse",
                        warehouse_key="wh01", source="auto_sync", sync_key=legacy_sk,
                        attachments_json="[]",
                    ))
                    cdb.commit()
                r_leg = pay_bills_batch(
                    PayBatchIn(kind="dropship_item", ids=[ba.id, bb.id], paid=False, sync_to_ledger=True),
                    db=wh1, user=_DummyUser(),
                )
                self.assertTrue(r_leg["ledger_synced"])
                with self.central_maker() as cdb:
                    rem = list(cdb.execute(select(LedgerEntry).where(LedgerEntry.sync_key == legacy_sk)).scalars())
                    self.assertEqual(len(rem), 0)
        finally:
            for p in patches:
                p.stop()

    # ---------------- T09: 同日同品代发已付 800 + 未付 200，应付精确为 200 ----------------
    def test_t09_dropship_list_splits_paid_and_unpaid_groups(self):
        with self.wh1_maker() as db:
            prod = Product(
                name="高原脆苹果", category="水果", product_type="order",
                base_unit="单", default_unit="单", conversions={"单": 1.0},
            )
            db.add(prod)
            db.flush()
            ob1 = Outbound(code="CK2026-12-10-001", date="2026-12-10", customer="京东POP", total_amount=1000.0, total_cogs=800.0, pay_status="paid")
            ob2 = Outbound(code="CK2026-12-10-002", date="2026-12-10", customer="京东POP", total_amount=300.0, total_cogs=200.0, pay_status="paid")
            db.add_all([ob1, ob2])
            db.flush()
            db.add_all([
                DropshipBill(
                    outbound_id=ob1.id, outbound_code=ob1.code, date="2026-12-10",
                    product_id=prod.id, product_name="高原脆苹果", spec="5斤礼盒", unit="单",
                    quantity=8, quantity_base=8, unit_cost=100.0, amount=800.0,
                    pay_status="paid", paid_at="2026-12-11",
                ),
                DropshipBill(
                    outbound_id=ob2.id, outbound_code=ob2.code, date="2026-12-10",
                    product_id=prod.id, product_name="高原脆苹果", spec="5斤礼盒", unit="单",
                    quantity=2, quantity_base=2, unit_cost=100.0, amount=200.0,
                    pay_status="unpaid", paid_at="",
                ),
            ])
            db.commit()

            res = list_dropship_bills(include_paid=1, db=db, user=_DummyUser())
            self.assertEqual(len(res["groups"]), 2)
            by_status = {g["pay_status"]: g for g in res["groups"]}
            self.assertIn("unpaid", by_status)
            self.assertIn("paid", by_status)
            self.assertAlmostEqual(by_status["unpaid"]["amount"], 200.0, places=2)
            self.assertAlmostEqual(by_status["paid"]["amount"], 800.0, places=2)
            self.assertAlmostEqual(res["total"]["pending_amount"], 200.0, places=2)
            self.assertAlmostEqual(res["total"]["paid_amount"], 800.0, places=2)
            self.assertAlmostEqual(res["total"]["amount"], 1000.0, places=2)
            self.assertEqual(res["total"]["pending_groups"], 1)

    # ---------------- T10: 管理账编辑保留未付状态/附件/双方向，及 ai_confirm 广告转资产同步 ----------------
    def test_t10_ledger_update_preserves_state_and_ai_confirm_ad_spend_and_cache_invalidation(self):
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            with self.central_maker() as cdb:
                # 1) 创建未付款管理账（带附件），并检查缓存版本号递增
                v0 = get_finance_version("wh01", domains={"ledger", "profit", "report"})
                c1 = create_ledger(
                    LedgerEntryIn(
                        date="2026-12-10", nature="period_expense", category="仓库水电",
                        amount=350.0, scope_type="warehouse", warehouse_key="wh01",
                        pay_status="unpaid", remark="原备注",
                        attachments=["/uploads/receipt_1.jpg", "/uploads/receipt_2.jpg"],
                    ),
                    db=cdb, user=_DummyUser(),
                )
                v1 = get_finance_version("wh01", domains={"ledger", "profit", "report"})
                self.assertNotEqual(v0, v1)
                eid1 = c1["item"]["id"]
                self.assertEqual(c1["item"]["pay_status"], "unpaid")
                self.assertEqual(c1["item"]["paid_at"], "")
                self.assertEqual(len(c1["item"]["attachments"]), 2)

                # 仅修改备注（不传 pay_status / attachments）→ 必须保留 unpaid、paid_at=""、以及全部附件！
                u1 = update_ledger(
                    eid1,
                    LedgerEntryUpdate(remark="补充水电表号"),
                    db=cdb, user=_DummyUser(),
                )
                v2 = get_finance_version("wh01", domains={"ledger", "profit", "report"})
                self.assertNotEqual(v1, v2)
                self.assertEqual(u1["item"]["remark"], "补充水电表号")
                self.assertEqual(u1["item"]["pay_status"], "unpaid")
                self.assertEqual(u1["item"]["paid_at"], "")
                self.assertEqual(u1["item"]["attachments"], ["/uploads/receipt_1.jpg", "/uploads/receipt_2.jpg"])

                # 2) 押金退回（asset_transfer + income），编辑备注（不传 direction）→ 方向必须保持 income！
                c2 = create_ledger(
                    LedgerEntryIn(
                        date="2026-12-11", direction="income", nature="asset_transfer",
                        category="押金退回", amount=2000.0, scope_type="hq", warehouse_key="hq",
                        remark="退回仓库押金", attachments=["/uploads/dep.jpg"],
                    ),
                    db=cdb, user=_DummyUser(),
                )
                eid2 = c2["item"]["id"]
                self.assertEqual(c2["item"]["direction"], "income")

                # 使用 LedgerEntryUpdate（省略 direction）
                u2 = update_ledger(eid2, LedgerEntryUpdate(remark="押金退回到公户"), db=cdb, user=_DummyUser())
                self.assertEqual(u2["item"]["direction"], "income")
                self.assertEqual(u2["item"]["attachments"], ["/uploads/dep.jpg"])

                # 兼容老客户端用 LedgerEntryIn 未显式传 direction 时的编辑
                u2b = update_ledger(
                    eid2,
                    LedgerEntryIn(
                        date="2026-12-11", nature="asset_transfer", category="押金退回",
                        amount=2000.0, scope_type="hq", warehouse_key="hq", remark="再次核对",
                    ),
                    db=cdb, user=_DummyUser(),
                )
                self.assertEqual(u2b["item"]["direction"], "income")
                self.assertEqual(u2b["item"]["attachments"], ["/uploads/dep.jpg"])

                # 3) ai_confirm_ledger 中 is_ad_spend=True → 返回与镜像均为最新的 asset_transfer 状态
                v3 = get_finance_version("wh01", domains={"ledger", "profit", "report"})
                ai_res = ai_confirm_ledger(
                    AiLedgerConfirmIn(items=[
                        AiLedgerConfirmItem(
                            date="2026-12-12", direction="expense", nature="period_expense",
                            category="线下推广费", amount=500.0, scope_type="warehouse",
                            warehouse_key="wh01", remark="地推传单", is_ad_spend=True,
                        ),
                    ]),
                    db=cdb, user=_DummyUser(),
                )
                v4 = get_finance_version("wh01", domains={"ledger", "profit", "report"})
                self.assertNotEqual(v3, v4)
                self.assertEqual(len(ai_res["created_ad_ids"]), 1)
                self.assertEqual(ai_res["items"][0]["nature"], "asset_transfer")
                self.assertIn("已转入广告花费日表", ai_res["items"][0]["remark"])
                with self.wh1_maker() as wh1:
                    mirror = wh1.execute(
                        select(OtherExpense).where(
                            OtherExpense.ref_type == "ledger_sync",
                            OtherExpense.ref_id == ai_res["items"][0]["id"],
                        )
                    ).scalar_one_or_none()
                    self.assertIsNotNone(mirror)
                    self.assertIn("押金/预付/划转", mirror.remark)
                    self.assertIn("已转入广告花费日表", mirror.remark)
                ad_row = cdb.get(AdDailySpend, ai_res["created_ad_ids"][0])
                self.assertIsNotNone(ad_row)
                self.assertAlmostEqual(ad_row.spend, 500.0, places=2)

                # 4) 保存月度存货估调 & 删除台账均递增财务缓存版本
                v5 = get_finance_version("all", domains={"ledger", "profit", "report"})
                save_finance_month_adjust(
                    FinanceMonthAdjustIn(month="2026-12", warehouse_key="all", amount=120.0, remark="测试估调"),
                    db=cdb, user=_DummyUser(),
                )
                v6 = get_finance_version("all", domains={"ledger", "profit", "report"})
                self.assertNotEqual(v5, v6)

                delete_ledger(eid1, db=cdb, user=_DummyUser())
                v7 = get_finance_version("wh01", domains={"ledger", "profit", "report"})
                self.assertNotEqual(v6, v7)
        finally:
            for p in patches:
                p.stop()


if __name__ == "__main__":
    unittest.main()
