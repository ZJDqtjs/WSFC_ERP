"""测试 AI 识别的付款状态（赊欠/部分付款/默认已付款）与入库附加费用（运费/装卸/手续费/抹零调整）。"""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Inbound, OtherExpense, Product
from app.routers.ai import (
    IMAGE_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    _ai_tool_batches,
    _ai_tool_unpaid,
    _build_result,
    _merge_duplicate_lines,
    _normalize_pay_status,
    _quick_parse_text,
    _resolve_clarification_impl,
)
from app.routers.inbound import InboundIn
from app.routers.others import OtherExpenseIn
from app.routers.outbound import PriceDiscountIn, QuickRecoveryIn


class AiInboundRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        Session = sessionmaker(bind=self.engine)
        self.db = Session()
        self.db.add_all([
            Product(
                name="鲜紫土豆",
                category="商品",
                product_type="stock",
                base_unit="公斤",
                default_unit="公斤",
                conversions={"公斤": 1, "斤": 0.5},
                unit_cost=4.8,
                is_active=True,
            ),
            Product(
                name="水果西芹",
                category="商品",
                product_type="stock",
                base_unit="公斤",
                default_unit="公斤",
                conversions={"公斤": 1, "斤": 0.5},
                unit_cost=24.08,
                is_active=True,
            ),
        ])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_normalize_pay_status(self):
        for w in ("unpaid", "赊欠", "赊账", "赊还", "挂账", "欠款", "未付", "未付款", "待付款", "应付", "月结"):
            self.assertEqual(_normalize_pay_status(w), "unpaid", w)
        for w in ("partial", "部分付款", "部分", "定金", "预付"):
            self.assertEqual(_normalize_pay_status(w), "partial", w)
        for w in ("paid", "已付款", "已付", "现结", "付清"):
            self.assertEqual(_normalize_pay_status(w), "paid", w)
        self.assertEqual(_normalize_pay_status("", "paid"), "paid")
        self.assertEqual(_normalize_pay_status(None, "unpaid"), "unpaid")

    def test_quick_parse_bypasses_payment_and_fee_text(self):
        self.assertIsNotNone(_quick_parse_text("今天入库100斤木耳，25一斤"))
        for s in (
            "今天入库100斤木耳，25一斤，赊欠",
            "入库100斤木耳25一斤，待付款",
            "入库100斤木耳25一斤，先付500",
            "入库100斤木耳25一斤，运费50",
            "入库100斤木耳25一斤，装卸费30",
            "入库100斤木耳25一斤，转账手续费5元",
            "入库100斤木耳25一斤，抹零10元",
        ):
            self.assertIsNone(_quick_parse_text(s), s)

    def test_build_result_credit_statement_unpaid(self):
        """类似采购对账单（赊欠订单）：顶层 unpaid 透传到所有行。"""
        parsed = {
            "type": "inbound",
            "date": "2026-12-06",
            "supplier": "云南金米饭供应链",
            "pay_status": "unpaid",
            "lines": [
                {"product": "鲜紫土豆", "quantity": 80, "unit": "公斤", "unit_price": 4.8, "date": "2026-12-06"},
                {"product": "水果西芹", "quantity": 13, "unit": "公斤", "unit_price": 24.08, "date": "2026-12-06"},
                {"product": "鲜紫土豆", "quantity": 75, "unit": "公斤", "unit_price": 4.8, "date": "2026-12-05"},
            ],
        }
        res = _build_result(self.db, parsed, "(图片票据识别)")
        self.assertEqual(res["pay_status"], "unpaid")
        self.assertEqual(len(res["lines"]), 3)
        for ln in res["lines"]:
            self.assertEqual(ln["pay_status"], "unpaid")
            self.assertFalse(ln["paid"])
            self.assertEqual(ln["paid_amount"], 0.0)

    def test_build_result_default_paid_when_unspecified(self):
        """未识别到赊欠/应付/部分付款时，默认已付款。"""
        parsed = {
            "type": "inbound",
            "date": "2026-12-06",
            "supplier": "测试供应商",
            "lines": [
                {"product": "鲜紫土豆", "quantity": 50, "unit": "公斤", "unit_price": 4.8},
            ],
        }
        res = _build_result(self.db, parsed, "入库50公斤鲜紫土豆")
        self.assertEqual(res["pay_status"], "paid")
        self.assertEqual(res["lines"][0]["pay_status"], "paid")
        self.assertTrue(res["lines"][0]["paid"])

    def test_build_result_inbound_fees_and_partial_distribution(self):
        """整单运费/装卸/手续费/抹零落到第 1 行，整单部分付款按行顺序精确分配。"""
        parsed = {
            "type": "inbound",
            "date": "2026-12-06",
            "supplier": "云南金米饭供应链",
            "pay_status": "partial",
            "paid_amount": 500,
            "freight": 50,
            "handling": 20,
            "fee": 5,
            "adjust_amount": -9,
            "lines": [
                # 第1行货款 80*4.8=384 + 50 + 20 + 5 - 9 = 450
                {"product": "鲜紫土豆", "quantity": 80, "unit": "公斤", "unit_price": 4.8},
                # 第2行货款 10*24=240
                {"product": "水果西芹", "quantity": 10, "unit": "公斤", "unit_price": 24.0},
            ],
        }
        res = _build_result(self.db, parsed, "先付500，运费50装卸20手续费5抹零9")
        ln0, ln1 = res["lines"]
        self.assertEqual(ln0["freight"], 50.0)
        self.assertEqual(ln0["handling"], 20.0)
        self.assertEqual(ln0["fee"], 5.0)
        self.assertEqual(ln0["adjust_amount"], -9.0)
        # 第1行应付 450 <= 500 → 全付；剩余 50 落到第2行（应付 240）→ partial 50
        self.assertEqual(ln0["pay_status"], "paid")
        self.assertTrue(ln0["paid"])
        self.assertEqual(ln1["pay_status"], "partial")
        self.assertFalse(ln1["paid"])
        self.assertEqual(ln1["paid_amount"], 50.0)

        for ln in res["lines"]:
            obj = InboundIn(
                product_id=ln["product_id"],
                unit=ln["unit"],
                quantity=ln["quantity"],
                unit_price=ln["unit_price"],
                supplier=res["supplier"],
                date=ln["date"],
                pay_status=ln["pay_status"],
                paid_amount=ln["paid_amount"],
                adjust_amount=ln["adjust_amount"],
                freight=ln["freight"],
                handling=ln["handling"],
                fee=ln["fee"],
            )
            self.assertEqual(obj.pay_status, ln["pay_status"])

    def test_merge_duplicate_lines_keeps_pay_status_and_sums_fees(self):
        lines = [
            {"product_id": 1, "unit": "公斤", "unit_price": 5.0, "date": "2026-12-06",
             "pay_status": "unpaid", "paid": False, "quantity": 10, "freight": 10, "adjust_amount": -1},
            {"product_id": 1, "unit": "公斤", "unit_price": 5.0, "date": "2026-12-06",
             "pay_status": "unpaid", "paid": False, "quantity": 20, "freight": 5, "adjust_amount": -2},
            {"product_id": 1, "unit": "公斤", "unit_price": 5.0, "date": "2026-12-06",
             "pay_status": "paid", "paid": True, "quantity": 5, "freight": 0, "adjust_amount": 0},
        ]
        out = _merge_duplicate_lines(lines, "inbound")
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["quantity"], 30.0)
        self.assertEqual(out[0]["freight"], 15.0)
        self.assertEqual(out[0]["adjust_amount"], -3.0)
        self.assertEqual(out[1]["pay_status"], "paid")
        self.assertEqual(out[1]["quantity"], 5)

    def test_prompts_contain_credit_and_inbound_fee_instructions(self):
        for prompt in (SYSTEM_PROMPT, IMAGE_SYSTEM_PROMPT):
            for kw in ("赊欠", "pay_status", "paid_amount", "adjust_amount", "freight", "handling", "fee", "expense", "expenses"):
                self.assertIn(kw, prompt)

    def test_build_result_zero_qty_fee_only_inbound(self):
        """类似「今天鲜紫土豆花了100运费」：生成零数量费用入库单，且不自动补历史单价。"""
        parsed = {
            "type": "inbound",
            "date": "2026-12-10",
            "lines": [
                {"product": "鲜紫土豆", "quantity": 0, "unit": "", "unit_price": 0, "freight": 100},
            ],
        }
        res = _build_result(self.db, parsed, "我今天鲜紫土豆花了100运费")
        self.assertEqual(res["type"], "inbound")
        self.assertEqual(len(res["lines"]), 1)
        ln = res["lines"][0]
        self.assertEqual(ln["product_name"], "鲜紫土豆")
        self.assertEqual(ln["quantity"], 0.0)
        self.assertEqual(ln["unit"], "公斤")
        self.assertEqual(ln["unit_price"], 0.0)
        self.assertFalse(ln["price_defaulted"])
        self.assertTrue(ln["fee_only"])
        self.assertEqual(ln["freight"], 100.0)
        self.assertNotIn("未能换算单位", ln["hint"])
        obj = InboundIn(
            product_id=ln["product_id"],
            unit=ln["unit"],
            quantity=ln["quantity"],
            unit_price=ln["unit_price"],
            date=ln["date"],
            freight=ln["freight"],
            pay_status=ln["pay_status"],
        )
        self.assertEqual(obj.quantity, 0.0)
        self.assertEqual(obj.freight, 100.0)

    def test_build_result_other_expenses(self):
        """类似「今天花了300买碗筷，花了场租500」：识别为其他收支多笔待办。"""
        parsed = {
            "type": "expense",
            "date": "2026-12-10",
            "expenses": [
                {"kind": "expense", "category": "生活用品", "amount": 300, "remark": "买碗筷"},
                {"kind": "expense", "category": "场租", "amount": 500, "pay_status": "unpaid", "remark": "场租"},
                {"kind": "income", "category": "返利", "amount": 120, "pay_status": "unpaid", "remark": "供应商返利"},
            ],
        }
        res = _build_result(self.db, parsed, "今天花了300买碗筷，花了场租500待付款，返利120")
        self.assertEqual(res["type"], "expense")
        self.assertEqual(len(res["lines"]), 3)
        e0, e1, e2 = res["lines"]
        self.assertEqual((e0["kind"], e0["category"], e0["amount"], e0["pay_status"]), ("expense", "生活用品", 300.0, "paid"))
        self.assertEqual((e1["kind"], e1["category"], e1["amount"], e1["pay_status"]), ("expense", "场租", 500.0, "unpaid"))
        # 收入强制为 paid、fee=0
        self.assertEqual((e2["kind"], e2["category"], e2["amount"], e2["pay_status"], e2["fee"]), ("income", "返利", 120.0, "paid", 0.0))
        for item in res["lines"]:
            obj = OtherExpenseIn(
                category=item["category"],
                amount=item["amount"],
                fee=item["fee"],
                date=item["date"],
                remark=item["remark"],
                pay_status=item["pay_status"],
                kind=item["kind"],
            )
            self.assertEqual(obj.amount, item["amount"])

    def test_recovery_clarification_and_batch_weighted_cost_resolution(self):
        """红彩椒+黄彩椒 40kg 共卖410元：触发拆分+成本方案追问，并按勾选入库批次精确加权核算。"""
        p_red = Product(
            name="红彩椒", category="商品", product_type="stock",
            base_unit="公斤", default_unit="公斤", conversions={"公斤": 1, "斤": 0.5},
            stock=60.0, avg_cost=12.0, unit_cost=12.0, is_active=True,
        )
        p_yel = Product(
            name="黄彩椒", category="商品", product_type="stock",
            base_unit="公斤", default_unit="公斤", conversions={"公斤": 1, "斤": 0.5},
            stock=40.0, avg_cost=11.0, unit_cost=11.0, is_active=True,
        )
        self.db.add_all([p_red, p_yel])
        self.db.flush()
        b1 = Inbound(
            code="RK20261208-001", product_id=p_red.id, unit="公斤", quantity=20, quantity_base=20,
            unit_price=10.0, total_amount=200.0, freight=20.0, handling=0.0, fee=0.0,
            supplier="云南基地", date="2026-12-08", pay_status="unpaid",
        )
        b2 = Inbound(
            code="RK20261209-001", product_id=p_red.id, unit="公斤", quantity=30, quantity_base=30,
            unit_price=12.0, total_amount=360.0, freight=0.0, handling=0.0, fee=0.0,
            supplier="云南基地", date="2026-12-09", pay_status="paid",
        )
        self.db.add_all([b1, b2])
        self.db.commit()

        # 只读工具能查出红彩椒入库批次与到岸价
        tool_res = _ai_tool_batches(self.db, {"name_or_id": "红彩椒"})
        self.assertEqual(len(tool_res["batches"]), 2)
        # b1 到岸价 = (200 + 20) / 20 = 11.0
        b1_info = next(x for x in tool_res["batches"] if x["id"] == b1.id)
        self.assertEqual(b1_info["landed_unit_price"], 11.0)

        parsed = {
            "type": "recovery",
            "date": "2026-12-10",
            "total_quantity": 40,
            "total_revenue": 410,
            "lines": [
                {"product": "红彩椒", "quantity": 0, "unit": "公斤", "out_price": 0},
                {"product": "黄彩椒", "quantity": 0, "unit": "公斤", "out_price": 0},
            ],
        }
        draft = _build_result(self.db, parsed, "我今天二次转手了40公斤红彩椒和黄彩椒的次货，总共卖出了410元")
        self.assertEqual(draft["type"], "recovery")
        self.assertEqual(draft["status"], "need_clarification")
        q_kinds = [q["kind"] for q in draft["questions"]]
        self.assertIn("split", q_kinds)
        self.assertIn("cost_plan", q_kinds)
        self.assertEqual(len(draft["lines"][0]["batches"]), 2)

        # 用户在追问卡片里选择：红彩椒 25kg/260元按两批加权成本；黄彩椒 15kg/150元手填进货价 9.5
        resolved = _resolve_clarification_impl(self.db, draft, {
            "splits": [
                {"index": 0, "quantity": 25, "revenue": 260},
                {"index": 1, "quantity": 15, "revenue": 150},
            ],
            "cost_mode": "batches",
            "line_costs": {
                "0": {"cost_mode": "batches", "batch_ids": [b1.id, b2.id]},
                "1": {"cost_mode": "custom", "cost_unit_price": 9.5},
            },
        })
        self.assertEqual(resolved["status"], "ready")
        ln0, ln1 = resolved["lines"]
        # 加权到岸价 = (220 + 360) / (20 + 30) = 11.6
        self.assertEqual(ln0["cost_mode"], "batches")
        self.assertEqual(ln0["cost_unit_price"], 11.6)
        self.assertEqual(ln0["est_cogs"], round(25 * 11.6, 2))
        self.assertEqual(ln1["cost_mode"], "custom")
        self.assertEqual(ln1["cost_unit_price"], 9.5)
        self.assertEqual(ln1["est_cogs"], round(15 * 9.5, 2))
        # 验证与 QuickRecoveryIn schema 完全兼容
        for ln in resolved["lines"]:
            obj = QuickRecoveryIn(
                date=ln["date"], product_id=ln["product_id"], unit=ln["unit"],
                in_quantity=0, in_price=0, out_quantity=ln["quantity"], out_price=ln["out_price"],
                cost_mode=ln["cost_mode"], cost_unit_price=ln["cost_unit_price"],
            )
            self.assertEqual(obj.cost_mode, ln["cost_mode"])

    def test_discount_and_pay_settle_and_multi(self):
        """验证价格折让、待付款账单核销追问、以及一句话复合多类业务。"""
        # 1) 价格折让
        disc = _build_result(self.db, {
            "type": "discount", "date": "2026-12-10", "customer": "张三",
            "lines": [{"product": "鲜紫土豆", "discount_amount": 50, "remark": "品相不好折让"}],
        }, "张三那批鲜紫土豆品相不好便宜50")
        self.assertEqual(disc["type"], "discount")
        self.assertEqual(disc["lines"][0]["discount_amount"], 50.0)
        PriceDiscountIn(
            product_id=disc["lines"][0]["product_id"], date=disc["date"],
            discount_amount=disc["lines"][0]["discount_amount"], customer="张三",
        )

        # 2) 待付款账单核销 + 只读查库
        p = self.db.query(Product).filter(Product.name == "鲜紫土豆").first()
        i1 = Inbound(code="RK20261205-001", product_id=p.id, unit="公斤", quantity=50, quantity_base=50,
                     unit_price=4.8, total_amount=240.0, supplier="金米饭", date="2026-12-05", pay_status="unpaid")
        o1 = OtherExpense(category="场租", amount=500.0, date="2026-12-06", remark="金米饭冷库场租", pay_status="unpaid")
        self.db.add_all([i1, o1])
        self.db.commit()
        unpaid_hits = _ai_tool_unpaid(self.db, {"keyword": "金米饭"})
        self.assertEqual(len(unpaid_hits), 2)
        ps = _build_result(self.db, {"type": "pay_settle", "date": "2026-12-10", "keyword": "金米饭", "pay_amount": 740}, "结清金米饭欠款")
        self.assertEqual(ps["status"], "need_clarification")
        ps_ready = _resolve_clarification_impl(self.db, ps, {"selected_keys": [f"inbound:{i1.id}", f"otherexp:{o1.id}"], "fee": 2.0})
        self.assertEqual(ps_ready["status"], "ready")
        self.assertEqual(ps_ready["fee"], 2.0)
        self.assertEqual(sum(1 for b in ps_ready["lines"] if b["selected"]), 2)

        # 3) 复合单据（一句话同时含入库 + 其他开支）
        multi = _build_result(self.db, {
            "type": "multi", "date": "2026-12-10",
            "actions": [
                {"type": "inbound", "lines": [{"product": "鲜紫土豆", "quantity": 50, "unit": "公斤", "unit_price": 4.8}]},
                {"type": "expense", "expenses": [{"category": "生活用品", "amount": 300, "remark": "买碗筷"}]},
            ],
        }, "今天入库50公斤鲜紫土豆4.8一公斤，顺便花了300买碗筷")
        self.assertEqual(multi["type"], "multi")
        self.assertEqual([a["type"] for a in multi["actions"]], ["inbound", "expense"])


if __name__ == "__main__":
    unittest.main()
