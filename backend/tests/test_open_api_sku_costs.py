import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import Base
from app.initdb import ensure_columns
from app.models import Deduction, Outbound, OutboundLine, Product, WarehouseIn, WarehouseProduct
from app.routers import open_api
from app.services import seed_units


def _make_sessionmaker():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    ensure_columns(eng)
    sm = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    db = sm()
    seed_units(db)
    db.commit()
    db.close()
    return sm


def _add_sale(
    db,
    product: Product,
    *,
    code: str,
    dt: str,
    qty: float,
    amount: float,
    gross_sales: float | None = None,
    customer: str = "测试店",
    is_return: bool = False,
    pay_status: str = "paid",
    factor: float = 1.0,
):
    ob = Outbound(
        code=code,
        customer=customer,
        operator="测试",
        date=dt,
        total_amount=amount,
        pay_status=pay_status,
        is_return=is_return,
    )
    db.add(ob)
    db.flush()
    db.add(
        OutboundLine(
            outbound_id=ob.id,
            product_id=product.id,
            line_type="sale",
            unit=product.default_unit or product.base_unit,
            quantity=qty,
            quantity_base=qty * factor,
            unit_price=round(amount / qty, 6) if qty else 0.0,
            amount=amount,
            gross_sales=amount if gross_sales is None else gross_sales,
            cogs=0.0,
        )
    )
    db.commit()


def _add_sale_with_cogs(
    db,
    product: Product,
    *,
    code: str,
    dt: str,
    qty: float,
    amount: float,
    gross_sales: float | None = None,
    cogs: float = 0.0,
    customer: str = "测试店",
):
    """建一张只有一条销售行的出库单（带商品成本），用来验毛利口径。"""
    ob = Outbound(
        code=code, customer=customer, operator="测试", date=dt,
        total_amount=amount, pay_status="paid",
    )
    db.add(ob)
    db.flush()
    db.add(
        OutboundLine(
            outbound_id=ob.id,
            product_id=product.id,
            line_type="sale",
            unit=product.default_unit or product.base_unit,
            quantity=qty,
            quantity_base=qty,
            unit_price=round(amount / qty, 6) if qty else 0.0,
            amount=amount,
            gross_sales=amount if gross_sales is None else gross_sales,
            cogs=cogs,
        )
    )
    db.commit()


def _make_product(
    db,
    *,
    name: str,
    code: str,
    base_unit: str = "单",
    default_unit: str = "单",
    conversions: dict | None = None,
    multi_code: bool = False,
    codes: list | None = None,
) -> Product:
    p = Product(
        name=name,
        code=code,
        category="蔬菜",
        product_type="order" if base_unit == "单" else "stock",
        base_unit=base_unit,
        default_unit=default_unit,
        conversions=conversions or {base_unit: 1},
        multi_code=multi_code,
        codes=codes or [],
        is_active=True,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def _reset_caches():
    open_api._CACHE.clear()
    open_api._SUMMARY_CACHE.clear()


def _temp_snapshot_path():
    """给测试一个独立的临时快照库路径（避免读写真实的 backend/data/openapi_snapshot.db）。"""
    d = tempfile.mkdtemp(prefix="openapi_snap_")
    return Path(d) / "openapi_snapshot.db", d


def _close_snapshot_watchers():
    for w in list(open_api._SNAPSHOT_WATCHERS.values()):
        con = w.get("con")
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    open_api._SNAPSHOT_WATCHERS.clear()


def test_price_change_latest_day_4117360():
    """复现 SKU 4117360：12-07~12-15 共 142 件均价 22.7521，12-19 共 24 件 22.3（净 22.17）。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        p = _make_product(db, name="红彩椒净重4.5斤", code="4117360")
        old_gross = round(142 * 22.7521, 2)
        old_amt = round(142 * 22.62, 2)
        _add_sale(db, p, code="CK01", dt="2026-12-12", qty=142, amount=old_amt, gross_sales=old_gross)
        new_gross = round(24 * 22.3, 2)
        new_amt = round(24 * 22.17, 2)
        _add_sale(db, p, code="CK02", dt="2026-12-19", qty=24, amount=new_amt, gross_sales=new_gross)

        rows = open_api._sku_rows_sale(db, "2026-10-22", "2026-12-20", "wh01")
        d = rows["4117360"]
        item = open_api._sale_item(d, "range", d["_qty"], d["_amount"], d["_qty"], d["_amount"])

        assert item["supply"] == 22.17, item
        assert item["supplyGross"] == 22.3, item
        assert item["avgSupplyGross"] == 22.6867, item
        assert item["avgSupply"] == round((old_amt + new_amt) / 166, 4), item
        assert item["platformRate"] == round((22.3 - 22.17) / 22.3, 6), item
        assert item["_priceDate"] == "2026-12-19", item
        assert item["_lastDate"] == "2026-12-19", item
    finally:
        db.close()


def test_returns_and_zero_price_boundaries():
    """退货日跳过、同日退货不污染、0元赠品日跳过、无正向有效成交回落均价。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        # 1) 最新日只有退货红冲单 → 跳过退货日，取前一有效销售日
        p1 = _make_product(db, name="退货日测试", code="SKU_RET_DAY")
        _add_sale(db, p1, code="R1", dt="2026-12-15", qty=10, amount=200.0, gross_sales=210.0)
        _add_sale(db, p1, code="R2", dt="2026-12-19", qty=-2, amount=-45.6, gross_sales=-45.6, is_return=True)

        # 2) 最新日既有正常销售（22.3）又有旧价退货（-22.8）→ 不受旧价退货污染
        p2 = _make_product(db, name="同日退货测试", code="SKU_SAME_DAY_RET")
        _add_sale(db, p2, code="S1", dt="2026-12-10", qty=5, amount=114.0, gross_sales=114.0)
        _add_sale(db, p2, code="S2", dt="2026-12-19", qty=10, amount=223.0, gross_sales=223.0)
        _add_sale(db, p2, code="S3", dt="2026-12-19", qty=-2, amount=-45.6, gross_sales=-45.6, is_return=True)

        # 3) 最新日只有 0 元赠品单 → 跳过 0 元日，取前一有价日
        p3 = _make_product(db, name="赠品日测试", code="SKU_ZERO_DAY")
        _add_sale(db, p3, code="Z1", dt="2026-12-16", qty=5, amount=100.0, gross_sales=105.0)
        _add_sale(db, p3, code="Z2", dt="2026-12-19", qty=1, amount=0.0, gross_sales=0.0)

        # 4) 区间内无正向有效成交（仅旧退货）→ 回落区间均价且不报错
        p4 = _make_product(db, name="纯退货测试", code="SKU_ONLY_RET")
        _add_sale(db, p4, code="O1", dt="2026-12-18", qty=-2, amount=-40.0, gross_sales=-40.0, is_return=True)

        # 5) 仅 0 元单 → 回落均价 0 且 _priceDate 为空
        p5 = _make_product(db, name="纯零元测试", code="SKU_ONLY_ZERO")
        _add_sale(db, p5, code="O2", dt="2026-12-18", qty=3, amount=0.0, gross_sales=0.0)

        rows = open_api._sku_rows_sale(db, "2026-12-01", "2026-12-20", "wh01")

        d1 = rows["SKU_RET_DAY"]
        it1 = open_api._sale_item(d1, "range", d1["_qty"], d1["_amount"], d1["_qty"], d1["_amount"])
        assert it1["supply"] == 20.0 and it1["supplyGross"] == 21.0, it1
        assert it1["_priceDate"] == "2026-12-15", it1
        assert it1["_lastDate"] == "2026-12-19", it1

        d2 = rows["SKU_SAME_DAY_RET"]
        it2 = open_api._sale_item(d2, "range", d2["_qty"], d2["_amount"], d2["_qty"], d2["_amount"])
        assert it2["supply"] == 22.3 and it2["supplyGross"] == 22.3, it2
        assert it2["_priceDate"] == "2026-12-19", it2

        d3 = rows["SKU_ZERO_DAY"]
        it3 = open_api._sale_item(d3, "range", d3["_qty"], d3["_amount"], d3["_qty"], d3["_amount"])
        assert it3["supply"] == 20.0 and it3["supplyGross"] == 21.0, it3
        assert it3["_priceDate"] == "2026-12-16", it3

        d4 = rows["SKU_ONLY_RET"]
        it4 = open_api._sale_item(d4, "range", d4["_qty"], d4["_amount"], d4["_qty"], d4["_amount"])
        assert it4["supply"] == 20.0 and it4["supplyGross"] == 20.0, it4
        assert it4["avgSupply"] == 20.0 and it4["avgSupplyGross"] == 20.0, it4
        assert it4["_priceDate"] == "", it4

        d5 = rows["SKU_ONLY_ZERO"]
        it5 = open_api._sale_item(d5, "range", d5["_qty"], d5["_amount"], d5["_qty"], d5["_amount"])
        assert it5["supply"] == 0.0 and it5["supplyGross"] == 0.0, it5
        assert it5["_priceDate"] == "", it5

        # 6) 历史 gross_sales 为 0.0（而非 NULL）时回退到 amount
        p6 = _make_product(db, name="零gross回退", code="SKU_GROSS0")
        _add_sale(db, p6, code="G1", dt="2026-12-19", qty=2, amount=44.6, gross_sales=0.0)
        rows2 = open_api._sku_rows_sale(db, "2026-12-01", "2026-12-20", "wh01")
        d6 = rows2["SKU_GROSS0"]
        it6 = open_api._sale_item(d6, "range", d6["_qty"], d6["_amount"], d6["_qty"], d6["_amount"])
        assert it6["supply"] == 22.3 and it6["supplyGross"] == 22.3, it6
        assert it6["_priceDate"] == "2026-12-19", it6
    finally:
        db.close()


def test_multi_code_shops():
    """多端商品：同一商品在店铺 A 与店铺 B 分别取自己店铺最近结算日价格。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        p = _make_product(
            db,
            name="多端彩椒",
            code="SKU_A",
            multi_code=True,
            codes=[{"code": "SKU_A", "shop": "店铺甲"}, {"code": "SKU_B", "shop": "店铺乙"}],
        )
        _add_sale(db, p, code="M1", dt="2026-12-10", qty=10, amount=250.0, gross_sales=250.0, customer="店铺甲自营专区")
        _add_sale(db, p, code="M2", dt="2026-12-19", qty=5, amount=111.5, gross_sales=111.5, customer="店铺甲自营专区")
        _add_sale(db, p, code="M3", dt="2026-12-15", qty=8, amount=192.0, gross_sales=192.0, customer="店铺乙旗舰店")

        rows = open_api._sku_rows_sale(db, "2026-12-01", "2026-12-20", "wh01")
        ia = open_api._sale_item(rows["SKU_A"], "range", 15, 361.5, 15, 361.5)
        ib = open_api._sale_item(rows["SKU_B"], "range", 8, 192.0, 8, 192.0)

        assert ia["supplyGross"] == 22.3 and ia["_priceDate"] == "2026-12-19", ia
        assert ia["avgSupplyGross"] == round(361.5 / 15, 4), ia
        assert ib["supplyGross"] == 24.0 and ib["_priceDate"] == "2026-12-15", ib
    finally:
        db.close()


def test_unit_conversion_jin():
    """单位换算：base_unit=克、default_unit=斤（500克），单价按默认单位「斤」计算。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        p = _make_product(
            db,
            name="散装彩椒",
            code="SKU_JIN",
            base_unit="克",
            default_unit="斤",
            conversions={"克": 1, "斤": 500, "公斤": 1000},
        )
        _add_sale(db, p, code="J1", dt="2026-12-10", qty=10, amount=100.0, gross_sales=100.0, factor=500.0)
        _add_sale(db, p, code="J2", dt="2026-12-19", qty=4, amount=48.0, gross_sales=50.0, factor=500.0)

        rows = open_api._sku_rows_sale(db, "2026-12-01", "2026-12-20", "wh01")
        d = rows["SKU_JIN"]
        it = open_api._sale_item(d, "range", d["_qty"], d["_amount"], d["_qty"], d["_amount"])
        assert it["supply"] == 12.0, it
        assert it["supplyGross"] == 12.5, it
        assert it["avgSupplyGross"] == round(150.0 / 14.0, 4), it
        assert it["_priceDate"] == "2026-12-19", it
    finally:
        db.close()


def test_merge_into_across_warehouses():
    """跨分仓合并：不同日取较新日；同日按量额加权合并；字符串 _priceDate 不报错。"""
    # 不同日期
    dst = {
        "SKU_X": {
            "_qty": 10.0, "_amount": 228.0, "_gross": 228.0, "_labor": 0.0,
            "_material": 0.0, "_express": 0.0, "_cogs": 0.0, "_name": "测试品",
            "_source": "sale", "_firstDate": "2026-12-15", "_lastDate": "2026-12-15",
            "_priceDate": "2026-12-15", "_latestQty": 10.0, "_latestAmount": 228.0, "_latestGross": 228.0,
        }
    }
    src = {
        "SKU_X": {
            "_qty": 5.0, "_amount": 111.5, "_gross": 111.5, "_labor": 0.0,
            "_material": 0.0, "_express": 0.0, "_cogs": 0.0, "_name": "测试品",
            "_source": "sale", "_firstDate": "2026-12-19", "_lastDate": "2026-12-19",
            "_priceDate": "2026-12-19", "_latestQty": 5.0, "_latestAmount": 111.5, "_latestGross": 111.5,
        }
    }
    open_api._merge_into(dst, src)
    it = open_api._sale_item(dst["SKU_X"], "range", 15, 339.5, 15, 339.5)
    assert it["supplyGross"] == 22.3 and it["_priceDate"] == "2026-12-19", it
    assert it["avgSupplyGross"] == round(339.5 / 15, 4), it

    # 同日加权合并
    dst_same = {
        "SKU_Y": {
            "_qty": 10.0, "_amount": 200.0, "_gross": 200.0, "_labor": 0.0,
            "_material": 0.0, "_express": 0.0, "_cogs": 0.0, "_name": "同日品",
            "_source": "sale", "_firstDate": "2026-12-19", "_lastDate": "2026-12-19",
            "_priceDate": "2026-12-19", "_latestQty": 10.0, "_latestAmount": 200.0, "_latestGross": 200.0,
        }
    }
    src_same = {
        "SKU_Y": {
            "_qty": 10.0, "_amount": 240.0, "_gross": 240.0, "_labor": 0.0,
            "_material": 0.0, "_express": 0.0, "_cogs": 0.0, "_name": "同日品",
            "_source": "sale", "_firstDate": "2026-12-19", "_lastDate": "2026-12-19",
            "_priceDate": "2026-12-19", "_latestQty": 10.0, "_latestAmount": 240.0, "_latestGross": 240.0,
        }
    }
    open_api._merge_into(dst_same, src_same)
    it_same = open_api._sale_item(dst_same["SKU_Y"], "range", 20, 440.0, 20, 440.0)
    assert it_same["supplyGross"] == 22.0 and it_same["_priceDate"] == "2026-12-19", it_same

    # 入仓品跨仓合并：保留最新日价与扣点
    wh_dst = {
        "WH_M": {
            "_qty": 10.0, "_amount": 235.0, "_gross": 250.0, "_freight": 0.0, "_freightFallback": 2.0,
            "_pack": 0.0, "_fixed": 0.0, "_cogs": 100.0, "_profit": 135.0, "_deduction": 0.06,
            "_name": "入仓合并", "_source": "warehouse", "_lastDate": "2026-11-10",
            "_priceDate": "2026-11-10", "_latestQty": 10.0, "_latestAmount": 235.0,
            "_latestGross": 250.0, "_latestDeduction": 0.06,
        }
    }
    wh_src = {
        "WH_M": {
            "_qty": 5.0, "_amount": 105.925, "_gross": 111.5, "_freight": 0.0, "_freightFallback": 2.0,
            "_pack": 0.0, "_fixed": 0.0, "_cogs": 50.0, "_profit": 55.925, "_deduction": 0.05,
            "_name": "入仓合并", "_source": "warehouse", "_lastDate": "2026-12-19",
            "_priceDate": "2026-12-19", "_latestQty": 5.0, "_latestAmount": 105.925,
            "_latestGross": 111.5, "_latestDeduction": 0.05,
        }
    }
    open_api._merge_into(wh_dst, wh_src)
    it_wh = open_api._warehouse_item(wh_dst["WH_M"])
    assert it_wh["supplyGross"] == 22.3 and it_wh["platformRate"] == 0.05, it_wh
    assert it_wh["_priceDate"] == "2026-12-19" and it_wh["_lastDate"] == "2026-12-19", it_wh


def test_warehouse_items_latest_and_spec_only():
    """入仓品：多日调价取最近有效入仓日单日价与扣点；仅有资料价回落资料价且 _priceDate 为空。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        db.add(Deduction(category="入仓品", percent=5.0))
        wp1 = WarehouseProduct(name="入仓测试品", sku="WH_REC", purchase_price=25.0, freight=1.5, is_active=True)
        wp2 = WarehouseProduct(name="资料价测试品", sku="WH_SPEC", purchase_price=30.0, freight=2.0, is_active=True)
        db.add_all([wp1, wp2])
        db.flush()

        db.add_all([
            WarehouseIn(
                code="RC1", product_id=wp1.id, product_name=wp1.name,
                quantity=10, unit_price=25.0, deduction_percent=6.0,
                amount=round(10 * 25.0 * 0.94, 2), cogs=100.0, profit=135.0,
                date="2026-11-10", pay_status="paid",
            ),
            WarehouseIn(
                code="RC2", product_id=wp1.id, product_name=wp1.name,
                quantity=20, unit_price=22.3, deduction_percent=5.0,
                amount=round(20 * 22.3 * 0.95, 2), cogs=200.0, profit=223.7,
                date="2026-12-19", pay_status="paid",
            ),
        ])
        db.commit()

        rows = open_api._sku_rows_warehouse(db)
        it1 = open_api._warehouse_item(rows["WH_REC"])
        assert it1["supplyGross"] == 22.3, it1
        assert it1["supply"] == round(22.3 * 0.95, 4), it1
        assert it1["platformRate"] == 0.05, it1
        assert it1["avgSupplyGross"] == round((250.0 + 446.0) / 30.0, 4), it1
        assert it1["_priceDate"] == "2026-12-19", it1

        it2 = open_api._warehouse_item(rows["WH_SPEC"])
        assert it2["_period"] == "spec", it2
        assert it2["supplyGross"] == 30.0 and it2["avgSupplyGross"] == 30.0, it2
        assert it2["supply"] == 28.5 and it2["avgSupply"] == 28.5, it2
        assert it2["_priceDate"] == "", it2
    finally:
        db.close()


def test_sku_costs_endpoint_fallback_and_refresh():
    """完整 sku_costs 端到端：区间过滤、_period=all 兜底也取最新结算日、refresh=1 清缓存生效。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        # SKU 区间内调价
        p_rng = _make_product(db, name="区间品", code="RNG_1")
        _add_sale(db, p_rng, code="E1", dt="2026-12-01", qty=10, amount=228.0, gross_sales=228.0)
        _add_sale(db, p_rng, code="E2", dt="2026-12-19", qty=5, amount=111.5, gross_sales=111.5)

        # SKU 区间外有历史成交 → _period=all 兜底同样取历史最近结算日价
        p_all = _make_product(db, name="历史品", code="ALL_1")
        _add_sale(db, p_all, code="E3", dt="2026-09-01", qty=10, amount=300.0, gross_sales=300.0)
        _add_sale(db, p_all, code="E4", dt="2026-10-15", qty=2, amount=50.0, gross_sales=50.0)
    finally:
        db.close()

    orig_wh = open_api.get_warehouses
    orig_sm = open_api.get_sessionmaker
    orig_tok = open_api._configured_token
    orig_lock = open_api.guard.locked_left
    orig_fail = open_api.guard.record_fail
    orig_reset = open_api.guard.reset
    orig_snap = open_api.SNAPSHOT_PATH
    open_api.SNAPSHOT_PATH, snap_dir = _temp_snapshot_path()

    open_api.get_warehouses = lambda: [{"key": "mock_wh", "name": "测试仓"}]
    open_api.get_sessionmaker = lambda key: sm
    open_api._configured_token = lambda: "test-token"
    open_api.guard.locked_left = lambda *a: 0
    open_api.guard.record_fail = lambda *a: 0
    open_api.guard.reset = lambda *a: None
    _reset_caches()

    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
    try:
        res1 = open_api.sku_costs(
            req, date_from="2026-12-01", date_to="2026-12-20", refresh=0,
            x_api_token="test-token", authorization="",
        )
        s_rng = res1["skus"]["RNG_1"]
        assert s_rng["_period"] == "range"
        assert s_rng["supplyGross"] == 22.3 and s_rng["_priceDate"] == "2026-12-19", s_rng
        assert s_rng["avgSupplyGross"] == round((228.0 + 111.5) / 15.0, 4), s_rng

        s_all = res1["skus"]["ALL_1"]
        assert s_all["_period"] == "all"
        assert s_all["_qty"] == 0.0
        assert s_all["supplyGross"] == 25.0 and s_all["_priceDate"] == "2026-10-15", s_all
        assert s_all["avgSupplyGross"] == round(350.0 / 12.0, 4), s_all

        # 写入新成交后，refresh=0 命中缓存仍为 22.3，refresh=1 返回新价 21.0
        db2 = sm()
        try:
            p_rng = db2.query(Product).filter_by(code="RNG_1").one()
            _add_sale(db2, p_rng, code="E5", dt="2026-12-20", qty=3, amount=63.0, gross_sales=63.0)
        finally:
            db2.close()

        res_cached = open_api.sku_costs(
            req, date_from="2026-12-01", date_to="2026-12-20", refresh=0,
            x_api_token="test-token", authorization="",
        )
        assert res_cached["skus"]["RNG_1"]["supplyGross"] == 22.3

        res_fresh = open_api.sku_costs(
            req, date_from="2026-12-01", date_to="2026-12-20", refresh=1,
            x_api_token="test-token", authorization="",
        )
        assert res_fresh["skus"]["RNG_1"]["supplyGross"] == 21.0
        assert res_fresh["skus"]["RNG_1"]["_priceDate"] == "2026-12-20"
        assert "最近一个有效结算日" in res_fresh["meta"]["note"]
    finally:
        open_api.get_warehouses = orig_wh
        open_api.get_sessionmaker = orig_sm
        open_api._configured_token = orig_tok
        open_api.guard.locked_left = orig_lock
        open_api.guard.record_fail = orig_fail
        open_api.guard.reset = orig_reset
        open_api.SNAPSHOT_PATH = orig_snap
        _close_snapshot_watchers()
        shutil.rmtree(snap_dir, ignore_errors=True)
        _reset_caches()


def test_price_tiers_two_grades_same_shop_100147954206():
    """复现 100234953111(一般货 27.8) 与 100147954206(优质货 35.0) 同店铺同商品分流（含包材/人工/快递）。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        box = _make_product(db, name="纸箱", code="", base_unit="个", default_unit="个")
        box.category = "包材"
        express = _make_product(db, name="快递费", code="", base_unit="单", default_unit="单")
        express.category = "快递"
        p = _make_product(
            db,
            name="鹿茸菇干货500g",
            code="100234953111",
            multi_code=True,
            codes=[
                {"code": "100234953111", "shop": "沛沛佳", "label": "一般货", "price": 27.8},
                {"code": "100147954206", "shop": "沛沛佳", "label": "优质货", "price": 35.0},
            ],
        )
        db.commit()

        def _add_full_order(code: str, dt: str, qty: float, unit_price: float, ship_cost: float):
            amt = round(qty * unit_price, 2)
            ob = Outbound(
                code=code, customer="沛沛佳蔬菜源头直发京东自营专区", operator="测试",
                date=dt, total_amount=amt, pay_status="paid",
            )
            db.add(ob)
            db.flush()
            db.add_all([
                OutboundLine(
                    outbound_id=ob.id, product_id=p.id, line_type="sale",
                    unit="单", quantity=qty, quantity_base=qty,
                    unit_price=unit_price, amount=amt, gross_sales=amt, cogs=round(qty * 20.0, 2),
                ),
                # 关联包材（sale_product_id = p.id）
                OutboundLine(
                    outbound_id=ob.id, product_id=box.id, line_type="pack",
                    sale_product_id=p.id, unit="个", quantity=qty, quantity_base=qty,
                    cogs=round(qty * 0.7, 2),
                ),
                # 关联人工（is_labor = True）
                OutboundLine(
                    outbound_id=ob.id, product_id=p.id, line_type="pack",
                    sale_product_id=p.id, is_labor=True, unit="单", quantity=qty, quantity_base=qty,
                    cogs=round(qty * 0.75, 2),
                ),
                # 无归属快递费（按单分摊）
                OutboundLine(
                    outbound_id=ob.id, product_id=express.id, line_type="pack",
                    sale_product_id=None, unit="单", quantity=1, quantity_base=1,
                    cogs=ship_cost,
                ),
            ])
            db.commit()

        # 12-18: 10件×27.8 + 3件×35.0；12-19: 11件×27.8 + 2件×35.0
        _add_full_order("D18_L", "2026-12-18", 10, 27.8, 22.0)
        _add_full_order("D18_H", "2026-12-18", 3, 35.0, 9.0)
        _add_full_order("D19_L", "2026-12-19", 11, 27.8, 24.2)
        _add_full_order("D19_H", "2026-12-19", 2, 35.0, 6.0)

        rows = open_api._sku_rows_sale(db, "2026-12-16", "2026-12-19", "wh01")
        low = rows["100234953111"]
        high = rows["100147954206"]
        it_low = open_api._sale_item(low, "range", low["_qty"], low["_amount"], low["_qty"], low["_amount"],
                                     low["_express"], low["_qty"])
        it_high = open_api._sale_item(high, "range", high["_qty"], high["_amount"], high["_qty"], high["_amount"],
                                      high["_express"], high["_qty"])

        assert it_low["supplyGross"] == 27.8 and it_low["supply"] == 27.8, it_low
        assert it_low["_qty"] == 21.0 and it_low["_priceDate"] == "2026-12-19", it_low
        assert it_low["_tier"] == "一般货", it_low
        assert it_low["package"] == 0.7 and it_low["labor"] == 0.75 and it_low["shipping"] == 2.2, it_low

        assert it_high["supplyGross"] == 35.0 and it_high["supply"] == 35.0, it_high
        assert it_high["_qty"] == 5.0 and it_high["_priceDate"] == "2026-12-19", it_high
        assert it_high["_tier"] == "优质货", it_high
        assert it_high["package"] == 0.7 and it_high["labor"] == 0.75 and it_high["shipping"] == 3.0, it_high
    finally:
        db.close()


def test_price_tiers_three_grades_and_slight_price_drift():
    """三档分流（一般货 27.8 / 中等货 31.5 / 优质货 35.0）+ 轻微调价不跨中点时仍精准归档且返回真实价。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        p = _make_product(
            db,
            name="三档鹿茸菇500g",
            code="SKU_LOW",
            multi_code=True,
            codes=[
                {"code": "SKU_LOW", "shop": "", "label": "一般货", "price": 27.8},
                {"code": "SKU_MID", "shop": "", "label": "中等货", "price": 31.5},
                {"code": "SKU_HIGH", "shop": "", "label": "优质货", "price": 35.0},
            ],
        )
        # 12-15 按原参考价出库，12-19 三档均发生轻微调价（未跨中点 29.65 / 33.25）
        _add_sale(db, p, code="T1", dt="2026-12-15", qty=2, amount=55.6, gross_sales=55.6)
        _add_sale(db, p, code="T2", dt="2026-12-15", qty=2, amount=63.0, gross_sales=63.0)
        _add_sale(db, p, code="T3", dt="2026-12-15", qty=2, amount=70.0, gross_sales=70.0)
        _add_sale(db, p, code="T4", dt="2026-12-19", qty=3, amount=round(3 * 28.4, 2), gross_sales=round(3 * 28.4, 2))
        _add_sale(db, p, code="T5", dt="2026-12-19", qty=2, amount=round(2 * 31.8, 2), gross_sales=round(2 * 31.8, 2))
        _add_sale(db, p, code="T6", dt="2026-12-19", qty=2, amount=round(2 * 34.2, 2), gross_sales=round(2 * 34.2, 2))

        rows = open_api._sku_rows_sale(db, "2026-12-01", "2026-12-20", "wh01")
        for code, exp_price, exp_tier in [
            ("SKU_LOW", 28.4, "一般货"),
            ("SKU_MID", 31.8, "中等货"),
            ("SKU_HIGH", 34.2, "优质货"),
        ]:
            d = rows[code]
            it = open_api._sale_item(d, "range", d["_qty"], d["_amount"], d["_qty"], d["_amount"])
            assert it["supplyGross"] == exp_price, (code, it)
            assert it["_tier"] == exp_tier, (code, it)
            assert it["_priceDate"] == "2026-12-19", (code, it)
    finally:
        db.close()


def test_price_tiers_mixed_shops_returns_dual_lines_and_zero_gift():
    """同店两档 + 另一店铺单编码共存、退货归回对应档位、同单含两档行、0元赠品回落主编码。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        p = _make_product(
            db,
            name="混合测试品",
            code="SHOPA_LOW",
            multi_code=True,
            codes=[
                {"code": "SHOPA_LOW", "shop": "沛沛佳", "label": "一般货", "price": 27.8},
                {"code": "SHOPA_HIGH", "shop": "沛沛佳", "label": "优质货", "price": 35.0},
                {"code": "SHOPB_ONLY", "shop": "洽味仙"},
            ],
        )
        # 另一店铺（不受价格分档影响）
        _add_sale(db, p, code="B1", dt="2026-12-19", qty=4, amount=140.0, gross_sales=140.0, customer="洽味仙京东自营旗舰店")
        # 同一张出库单同时包含两档销售行
        ob_dual = Outbound(
            code="DUAL1", customer="沛沛佳蔬菜源头直发京东自营专区", operator="测试",
            date="2026-12-19", total_amount=62.8, pay_status="paid",
        )
        db.add(ob_dual)
        db.flush()
        db.add_all([
            OutboundLine(
                outbound_id=ob_dual.id, product_id=p.id, line_type="sale",
                unit="单", quantity=1, quantity_base=1, unit_price=27.8, amount=27.8, gross_sales=27.8,
            ),
            OutboundLine(
                outbound_id=ob_dual.id, product_id=p.id, line_type="sale",
                unit="单", quantity=1, quantity_base=1, unit_price=35.0, amount=35.0, gross_sales=35.0,
            ),
        ])
        db.commit()
        # 优质货另有一笔正常销售 + 一笔退货（退货应冲减 SHOPA_HIGH 而不是 SHOPA_LOW）
        _add_sale(db, p, code="H2", dt="2026-12-18", qty=3, amount=105.0, gross_sales=105.0, customer="沛沛佳蔬菜源头直发京东自营专区")
        _add_sale(db, p, code="H_RET", dt="2026-12-19", qty=-1, amount=-35.0, gross_sales=-35.0,
                  customer="沛沛佳蔬菜源头直发京东自营专区", is_return=True)
        # 0 元赠品单（不崩，回落主编码 SHOPA_LOW）
        _add_sale(db, p, code="GIFT", dt="2026-12-17", qty=1, amount=0.0, gross_sales=0.0, customer="沛沛佳蔬菜源头直发京东自营专区")

        rows = open_api._sku_rows_sale(db, "2026-12-01", "2026-12-20", "wh01")
        assert rows["SHOPB_ONLY"]["_qty"] == 4.0
        assert rows["SHOPA_HIGH"]["_qty"] == 3.0  # 1 + 3 - 1 = 3
        assert rows["SHOPA_LOW"]["_qty"] == 2.0   # 1 (27.8) + 1 (0元赠品)
        it_hi = open_api._sale_item(rows["SHOPA_HIGH"], "range", 3.0, 105.0, 3.0, 105.0)
        it_lo = open_api._sale_item(rows["SHOPA_LOW"], "range", 2.0, 27.8, 2.0, 27.8)
        assert it_hi["supplyGross"] == 35.0 and it_hi["_priceDate"] == "2026-12-19", it_hi
        assert it_lo["supplyGross"] == 27.8 and it_lo["_priceDate"] == "2026-12-19", it_lo

        # 跨分仓合并含 _tier 字符串不报错
        dst = {"SHOPA_HIGH": dict(rows["SHOPA_HIGH"])}
        open_api._merge_into(dst, {"SHOPA_HIGH": dict(rows["SHOPA_HIGH"])})
        assert dst["SHOPA_HIGH"]["_tier"] == "优质货"
    finally:
        db.close()


def test_products_norm_codes_and_cache_invalidation():
    """校验 products._norm_codes 保留 price/label、拒绝负价、以及 invalidate_cache 清空缓存。"""
    from fastapi import HTTPException
    from app.routers.products import CodeEntry, _norm_codes

    normed = _norm_codes([
        CodeEntry(code="100234953111", shop="沛沛佳", label="一般货", price=27.8),
        CodeEntry(code="100147954206", shop="沛沛佳", label="优质货", price=35.0),
        CodeEntry(code="ZERO_P", shop="", label="", price=0.0),
    ])
    assert normed == [
        {"code": "100234953111", "shop": "沛沛佳", "label": "一般货", "price": 27.8},
        {"code": "100147954206", "shop": "沛沛佳", "label": "优质货", "price": 35.0},
        {"code": "ZERO_P", "shop": ""},
    ], normed

    try:
        _norm_codes([CodeEntry(code="BAD", shop="", price=-1.0)])
        raise AssertionError("expected 400 for negative price")
    except HTTPException as e:
        assert e.status_code == 400

    open_api._CACHE[("a", "b")] = ("t", {})
    open_api._SUMMARY_CACHE[("a", "b")] = ("t", {})
    open_api.invalidate_cache()
    assert not open_api._CACHE and not open_api._SUMMARY_CACHE


def test_profit_fields_sale_and_warehouse_period():
    """单件毛利/时间段毛利：出库按报表毛利口径（含包材/人工/快递），入仓按日期过滤且单件口径为全量。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        box = _make_product(db, name="纸箱", code="", base_unit="个", default_unit="个")
        box.category = "包材"
        express = _make_product(db, name="快递费", code="", base_unit="单", default_unit="单")
        express.category = "快递"
        db.commit()

        p = _make_product(db, name="毛利测试品", code="SKU_PROFIT_A")
        # 12-10：10 件收 200，商品成本 120 + 包材 10 + 人工 5 + 快递 15 = 150 → 毛利 50
        ob = Outbound(code="P1", customer="测试店", operator="测试", date="2026-12-10",
                      total_amount=200.0, pay_status="paid")
        db.add(ob)
        db.flush()
        db.add_all([
            OutboundLine(outbound_id=ob.id, product_id=p.id, line_type="sale",
                         unit="单", quantity=10, quantity_base=10,
                         unit_price=20.0, amount=200.0, gross_sales=200.0, cogs=120.0),
            OutboundLine(outbound_id=ob.id, product_id=box.id, line_type="pack",
                         sale_product_id=p.id, unit="个", quantity=10, quantity_base=10, cogs=10.0),
            OutboundLine(outbound_id=ob.id, product_id=p.id, line_type="pack",
                         sale_product_id=p.id, is_labor=True, unit="单", quantity=1, quantity_base=1, cogs=5.0),
            OutboundLine(outbound_id=ob.id, product_id=express.id, line_type="pack",
                         sale_product_id=None, unit="单", quantity=1, quantity_base=1, cogs=15.0),
        ])
        db.commit()
        # 11-20：4 件收 80，商品成本 40，无关联成本 → 毛利 40
        _add_sale_with_cogs(db, p, code="P0", dt="2026-11-20", qty=4, amount=80.0,
                            gross_sales=80.0, cogs=40.0)

        rows = open_api._sku_rows_sale(db, "2026-12-01", "2026-12-31", "wh01")
        d = rows["SKU_PROFIT_A"]
        assert d["_profit"] == 50.0, d
        it = open_api._sale_item(d, "range", d["_qty"], d["_amount"], d["_qty"], d["_amount"],
                                 period_profit=d["_profit"])
        assert it["unitProfit"] == 5.0 and it["periodProfit"] == 50.0, it
        # 不传 period_profit 时按 cost 口径兜底（测试调用兼容）
        assert open_api._sale_item(d, "range", d["_qty"], d["_amount"], d["_qty"], d["_amount"])["periodProfit"] == 50.0

        # 区间内无出库：periodProfit=0，unitProfit 用全量历史毛利（50+40）/（10+4）
        full_rows = open_api._sku_rows_sale(db, "", "", "wh01")
        fd = full_rows["SKU_PROFIT_A"]
        assert fd["_profit"] == 90.0, fd
        it_all = open_api._sale_item(fd, "all", 0.0, 0.0, fd["_qty"], fd["_amount"], period_profit=0.0)
        assert it_all["periodProfit"] == 0.0, it_all
        assert it_all["unitProfit"] == round(90.0 / 14.0, 4), it_all

        # 入仓品：时间段毛利按入仓日期过滤，单件毛利仍为全部入仓记录口径
        db.add(Deduction(category="入仓品", percent=5.0))
        wp = WarehouseProduct(name="入仓毛利品", sku="WH_PROFIT", purchase_price=25.0, freight=1.5, is_active=True)
        wp2 = WarehouseProduct(name="仅资料", sku="WH_SPEC_ONLY", purchase_price=30.0, freight=2.0, is_active=True)
        db.add_all([wp, wp2])
        db.flush()
        db.add_all([
            WarehouseIn(code="W1", product_id=wp.id, product_name=wp.name, quantity=10, unit_price=25.0,
                        deduction_percent=6.0, amount=235.0, cogs=100.0, profit=135.0,
                        date="2026-11-10", pay_status="paid"),
            WarehouseIn(code="W2", product_id=wp.id, product_name=wp.name, quantity=20, unit_price=22.3,
                        deduction_percent=5.0, amount=446.0, cogs=200.0, profit=223.7,
                        date="2026-12-19", pay_status="paid"),
        ])
        db.commit()

        wp_period = open_api._sku_rows_warehouse_period(db, "2026-12-01", "2026-12-31")
        assert wp_period["WH_PROFIT"] == {"_qty": 20.0, "_profit": 223.7}, wp_period

        wh_rows = open_api._sku_rows_warehouse(db)
        iw = open_api._warehouse_item(wh_rows["WH_PROFIT"], wp_period["WH_PROFIT"]["_profit"],
                                      wp_period["WH_PROFIT"]["_qty"])
        assert iw["periodProfit"] == 223.7, iw
        assert iw["unitProfit"] == round(223.7 / 20.0, 4), iw
        # 不传区间 / 区间无记录：单元毛利回落到全部入仓记录口径（358.7 / 30）
        iw_all = open_api._warehouse_item(wh_rows["WH_PROFIT"])
        assert iw_all["periodProfit"] == 358.7, iw_all
        assert iw_all["unitProfit"] == round(358.7 / 30.0, 4), iw_all
        iw_empty = open_api._warehouse_item(wh_rows["WH_PROFIT"], 0.0, 0.0)
        assert iw_empty["periodProfit"] == 0.0, iw_empty
        assert iw_empty["unitProfit"] == round(358.7 / 30.0, 4), iw_empty

        iw_spec = open_api._warehouse_item(wh_rows["WH_SPEC_ONLY"], 0.0, 0.0)
        assert iw_spec["unitProfit"] is None and iw_spec["periodProfit"] == 0.0, iw_spec
    finally:
        db.close()


def test_sku_costs_endpoint_sku_filter_and_profit():
    """sku 参数过滤响应（不污染全量缓存）、meta.sku_missing、出库/入仓毛利字段。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        p_a = _make_product(db, name="A品", code="SKU_A")
        p_b = _make_product(db, name="B品", code="SKU_B")
        _add_sale_with_cogs(db, p_a, code="A1", dt="2026-12-10", qty=10, amount=200.0, cogs=120.0)
        _add_sale_with_cogs(db, p_b, code="B1", dt="2026-12-11", qty=5, amount=100.0, cogs=70.0)
        wp = WarehouseProduct(name="入仓品", sku="WH_1", purchase_price=25.0, freight=1.5, is_active=True)
        db.add(wp)
        db.flush()
        db.add_all([
            WarehouseIn(code="W1", product_id=wp.id, product_name=wp.name, quantity=10, unit_price=25.0,
                        deduction_percent=5.0, amount=237.5, cogs=100.0, profit=137.5,
                        date="2026-11-10", pay_status="paid"),
            WarehouseIn(code="W2", product_id=wp.id, product_name=wp.name, quantity=20, unit_price=25.0,
                        deduction_percent=5.0, amount=450.0, cogs=120.0, profit=330.0,
                        date="2026-12-10", pay_status="paid"),
        ])
        db.commit()
    finally:
        db.close()

    orig_wh = open_api.get_warehouses
    orig_sm = open_api.get_sessionmaker
    orig_tok = open_api._configured_token
    orig_lock = open_api.guard.locked_left
    orig_fail = open_api.guard.record_fail
    orig_reset = open_api.guard.reset
    orig_snap = open_api.SNAPSHOT_PATH
    open_api.SNAPSHOT_PATH, snap_dir = _temp_snapshot_path()

    open_api.get_warehouses = lambda: [{"key": "mock_wh", "name": "测试仓"}]
    open_api.get_sessionmaker = lambda key: sm
    open_api._configured_token = lambda: "test-token"
    open_api.guard.locked_left = lambda *a: 0
    open_api.guard.record_fail = lambda *a: 0
    open_api.guard.reset = lambda *a: None
    _reset_caches()

    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
    try:
        res = open_api.sku_costs(
            req, date_from="2026-12-01", date_to="2026-12-31", sku="SKU_A， WH_1, NOPE",
            refresh=0, x_api_token="test-token", authorization="",
        )
        assert set(res["skus"]) == {"SKU_A", "WH_1"}, res["skus"].keys()
        assert res["meta"]["sku_filter"] == ["SKU_A", "WH_1", "NOPE"], res["meta"]
        assert res["meta"]["sku_missing"] == ["NOPE"], res["meta"]
        assert res["meta"]["sku_count"] == 2, res["meta"]

        a = res["skus"]["SKU_A"]
        assert a["periodProfit"] == 80.0 and a["unitProfit"] == 8.0, a
        assert a["_qty"] == 10.0 and a["_turnover"] == 200.0, a

        # 入仓品：时间段毛利只算 12 月（330.0），单件毛利按区间毛利 ÷ 区间袋数（330 ÷ 20）
        w = res["skus"]["WH_1"]
        assert w["periodProfit"] == 330.0, w
        assert w["unitProfit"] == round(330.0 / 20.0, 4), w

        # 不传日期 = 全量历史：单位毛利取全部入仓记录口径（(137.5+330) ÷ 30）
        res_full = open_api.sku_costs(
            req, sku="WH_1", refresh=0, x_api_token="test-token", authorization="",
        )
        w_full = res_full["skus"]["WH_1"]
        assert w_full["periodProfit"] == 467.5, w_full
        assert w_full["unitProfit"] == round(467.5 / 30.0, 4), w_full

        # 缓存命中路径同样按 sku 过滤；再查全部仍是完整 3 个 SKU（缓存没被过滤污染）
        res_b = open_api.sku_costs(
            req, date_from="2026-12-01", date_to="2026-12-31", sku="SKU_B",
            refresh=0, x_api_token="test-token", authorization="",
        )
        assert set(res_b["skus"]) == {"SKU_B"}, res_b["skus"].keys()
        assert res_b["skus"]["SKU_B"]["periodProfit"] == 30.0, res_b["skus"]["SKU_B"]
        assert res_b["skus"]["SKU_B"]["unitProfit"] == 6.0, res_b["skus"]["SKU_B"]

        res_all = open_api.sku_costs(
            req, date_from="2026-12-01", date_to="2026-12-31", refresh=0,
            x_api_token="test-token", authorization="",
        )
        assert set(res_all["skus"]) == {"SKU_A", "SKU_B", "WH_1"}, res_all["skus"].keys()
        assert "sku_filter" not in res_all["meta"], res_all["meta"]
    finally:
        open_api.get_warehouses = orig_wh
        open_api.get_sessionmaker = orig_sm
        open_api._configured_token = orig_tok
        open_api.guard.locked_left = orig_lock
        open_api.guard.record_fail = orig_fail
        open_api.guard.reset = orig_reset
        open_api.SNAPSHOT_PATH = orig_snap
        _close_snapshot_watchers()
        shutil.rmtree(snap_dir, ignore_errors=True)
        _reset_caches()


def test_snapshot_sync_query_and_refresh():
    """独立快照库：首次全量构建、接口命中快照且与实时口径一致、增量同步、refresh=1 强制重建。"""
    sm = _make_sessionmaker()
    db = sm()
    try:
        box = _make_product(db, name="纸箱", code="", base_unit="个", default_unit="个")
        box.category = "包材"
        express = _make_product(db, name="快递费", code="", base_unit="单", default_unit="单")
        express.category = "快递"
        db.commit()

        p_a = _make_product(db, name="快照A品", code="SNAP_A")
        # 12-10：10 件收 200，商品成本 120 + 包材 10 + 人工 5 + 快递 15 = 150 → 毛利 50
        ob = Outbound(code="SA1", customer="测试店", operator="测试", date="2026-12-10",
                      total_amount=200.0, pay_status="paid")
        db.add(ob)
        db.flush()
        db.add_all([
            OutboundLine(outbound_id=ob.id, product_id=p_a.id, line_type="sale",
                         unit="单", quantity=10, quantity_base=10,
                         unit_price=20.0, amount=200.0, gross_sales=200.0, cogs=120.0),
            OutboundLine(outbound_id=ob.id, product_id=box.id, line_type="pack",
                         sale_product_id=p_a.id, unit="个", quantity=10, quantity_base=10, cogs=10.0),
            OutboundLine(outbound_id=ob.id, product_id=p_a.id, line_type="pack",
                         sale_product_id=p_a.id, is_labor=True, unit="单", quantity=1, quantity_base=1, cogs=5.0),
            OutboundLine(outbound_id=ob.id, product_id=express.id, line_type="pack",
                         sale_product_id=None, unit="单", quantity=1, quantity_base=1, cogs=15.0),
        ])
        db.commit()
        _add_sale_with_cogs(db, p_a, code="SA2", dt="2026-12-15", qty=5, amount=100.0, cogs=50.0)

        p_b = _make_product(db, name="快照B品", code="SNAP_B")
        _add_sale_with_cogs(db, p_b, code="SB1", dt="2026-11-20", qty=4, amount=80.0, cogs=40.0)

        db.add(Deduction(category="入仓品", percent=5.0))
        wp = WarehouseProduct(name="入仓快照品", sku="WH_SNAP", purchase_price=25.0, freight=1.5, is_active=True)
        wp_spec = WarehouseProduct(name="仅资料快照品", sku="WH_SPEC_SNAP", purchase_price=30.0,
                                   freight=2.0, is_active=True)
        db.add_all([wp, wp_spec])
        db.flush()
        db.add_all([
            WarehouseIn(code="SW1", product_id=wp.id, product_name=wp.name, quantity=10, unit_price=25.0,
                        deduction_percent=5.0, amount=237.5, cogs=100.0, profit=137.5,
                        date="2026-11-10", pay_status="paid"),
            WarehouseIn(code="SW2", product_id=wp.id, product_name=wp.name, quantity=20, unit_price=25.0,
                        deduction_percent=5.0, amount=450.0, cogs=120.0, profit=330.0,
                        date="2026-12-10", pay_status="paid"),
        ])
        db.commit()
    finally:
        db.close()

    orig = (
        open_api.get_warehouses, open_api.get_sessionmaker, open_api._configured_token,
        open_api.guard.locked_left, open_api.guard.record_fail, open_api.guard.reset,
        open_api.SNAPSHOT_PATH, open_api._watcher_changed, open_api._watcher_ack,
    )
    snap_path, snap_dir = _temp_snapshot_path()
    watch = {"changed": True}
    open_api.SNAPSHOT_PATH = snap_path
    open_api.get_warehouses = lambda: [{"key": "mock_wh", "name": "测试仓"}]
    open_api.get_sessionmaker = lambda key: sm
    open_api._configured_token = lambda: "test-token"
    open_api.guard.locked_left = lambda *a: 0
    open_api.guard.record_fail = lambda *a: 0
    open_api.guard.reset = lambda *a: None
    open_api._watcher_changed = lambda key: watch["changed"]
    open_api._watcher_ack = lambda key: None
    _reset_caches()
    _close_snapshot_watchers()

    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
    try:
        assert not open_api.snapshot_ready()
        wrote = open_api.sync_snapshot()
        assert wrote and open_api.snapshot_ready()

        # 首次构建后日表有数据
        import sqlite3
        con = sqlite3.connect(str(snap_path))
        try:
            sale_days = con.execute("SELECT date, sku, qty, profit FROM sale_daily ORDER BY date, sku").fetchall()
            wh_rows = con.execute("SELECT date, sku, qty, profit FROM warehouse_daily ORDER BY date").fetchall()
            spec_rows = con.execute("SELECT sku FROM warehouse_spec").fetchall()
        finally:
            con.close()
        assert ("2026-12-10", "SNAP_A", 10.0, 50.0) in sale_days, sale_days
        assert ("2026-12-15", "SNAP_A", 5.0, 50.0) in sale_days, sale_days
        assert ("2026-12-10", "WH_SNAP", 20.0, 330.0) in wh_rows, wh_rows
        assert ("WH_SPEC_SNAP",) in spec_rows, spec_rows

        # 快照响应 vs 实时汇总口径对比（2026-12-01~2026-12-31）
        df, dt = "2026-12-01", "2026-12-31"
        snap_res = open_api.sku_costs(
            req, date_from=df, date_to=dt, refresh=0, x_api_token="test-token", authorization="",
        )
        assert snap_res["meta"].get("snapshot_updated_at"), snap_res["meta"]
        live_rng = open_api._collect(df, dt, refresh=True)
        live_full = open_api._collect("", "", refresh=True)
        live_res = open_api._assemble_payload(live_rng, live_full, df, dt, df, dt)
        assert set(snap_res["skus"]) == set(live_res["skus"]), (snap_res["skus"].keys(), live_res["skus"].keys())
        for sku, s_item in snap_res["skus"].items():
            l_item = live_res["skus"][sku]
            for field in ("supply", "supplyGross", "avgSupply", "avgSupplyGross", "shipping",
                          "package", "fixed", "labor", "platformRate", "unitProfit", "periodProfit",
                          "_qty", "_turnover", "_totalQty", "_totalTurnover", "_period",
                          "_priceDate", "_lastDate", "_source", "_marginRate"):
                sv, lv = s_item.get(field), l_item.get(field)
                if isinstance(sv, (int, float)) and isinstance(lv, (int, float)):
                    assert abs(float(sv) - float(lv)) <= 0.02, (sku, field, sv, lv)
                else:
                    assert sv == lv, (sku, field, sv, lv)
        for k in ("date_from", "date_to", "cost_period_range_count", "cost_period_all_count",
                  "sale_sku_count", "sale_sku_total", "warehouse_sku_count",
                  "warehouse_record_count", "warehouse_spec_count", "sale_date_range"):
            assert snap_res["meta"][k] == live_res["meta"][k], (k, snap_res["meta"][k], live_res["meta"][k])

        a = snap_res["skus"]["SNAP_A"]
        assert a["_period"] == "range" and a["periodProfit"] == 100.0 and a["unitProfit"] == round(100 / 15, 4), a
        b = snap_res["skus"]["SNAP_B"]
        assert b["_period"] == "all" and b["periodProfit"] == 0.0 and b["unitProfit"] == 10.0, b
        w = snap_res["skus"]["WH_SNAP"]
        assert w["periodProfit"] == 330.0 and w["unitProfit"] == round(330 / 20, 4), w
        w_spec = snap_res["skus"]["WH_SPEC_SNAP"]
        assert w_spec["_period"] == "spec" and w_spec["unitProfit"] is None, w_spec

        # sku 过滤命中快照路径：meta 其余计数仍是全量口径
        filt = open_api.sku_costs(
            req, date_from=df, date_to=dt, sku="SNAP_A，NOPE", refresh=0,
            x_api_token="test-token", authorization="",
        )
        assert set(filt["skus"]) == {"SNAP_A"}, filt["skus"].keys()
        assert filt["meta"]["sku_missing"] == ["NOPE"] and filt["meta"]["sku_count"] == 1, filt["meta"]
        assert filt["meta"]["sale_sku_total"] == 2, filt["meta"]

        # 增量同步：新增一天成交，检测到变化后只补该日并更新快照响应
        db2 = sm()
        try:
            pa = db2.query(Product).filter_by(code="SNAP_A").one()
            _add_sale_with_cogs(db2, pa, code="SA3", dt="2026-12-20", qty=3, amount=63.0, cogs=30.0)
        finally:
            db2.close()
        watch["changed"] = True
        assert open_api.sync_snapshot()
        inc = open_api.sku_costs(
            req, date_from=df, date_to=dt, refresh=0, x_api_token="test-token", authorization="",
        )
        assert inc["skus"]["SNAP_A"]["periodProfit"] == 133.0, inc["skus"]["SNAP_A"]
        assert inc["skus"]["SNAP_A"]["unitProfit"] == round(133.0 / 18.0, 4), inc["skus"]["SNAP_A"]

        # refresh=1：即使监听未报变化，也强制重建所选区间
        watch["changed"] = False
        db3 = sm()
        try:
            pa = db3.query(Product).filter_by(code="SNAP_A").one()
            _add_sale_with_cogs(db3, pa, code="SA4", dt="2026-12-21", qty=2, amount=50.0, cogs=20.0)
        finally:
            db3.close()
        forced = open_api.sku_costs(
            req, date_from=df, date_to=dt, refresh=1, x_api_token="test-token", authorization="",
        )
        assert forced["skus"]["SNAP_A"]["periodProfit"] == 163.0, forced["skus"]["SNAP_A"]
        assert forced["skus"]["SNAP_A"]["unitProfit"] == round(163.0 / 20.0, 4), forced["skus"]["SNAP_A"]

        # 删除某天出库单 → 该日快照行被清掉，区间毛利减少
        db_del = sm()
        try:
            ob_del = db_del.query(Outbound).filter_by(code="SA4").one()
            db_del.delete(ob_del)
            db_del.commit()
        finally:
            db_del.close()
        watch["changed"] = True
        assert open_api.sync_snapshot()
        after_del = open_api.sku_costs(
            req, date_from=df, date_to=dt, refresh=0, x_api_token="test-token", authorization="",
        )
        assert after_del["skus"]["SNAP_A"]["periodProfit"] == 133.0, after_del["skus"]["SNAP_A"]
        con2 = sqlite3.connect(str(snap_path))
        try:
            n_del = con2.execute(
                "SELECT COUNT(*) FROM sale_daily WHERE date='2026-12-21' AND sku='SNAP_A'"
            ).fetchone()[0]
        finally:
            con2.close()
        assert n_del == 0

        # 商品编码变化 → 商品指纹变化触发该仓销售日表全量重建（所有历史 SKU 映射更新）
        db4 = sm()
        try:
            pa = db4.query(Product).filter_by(code="SNAP_A").one()
            pa.code = "SNAP_A_NEW"
            db4.commit()
        finally:
            db4.close()
        watch["changed"] = True
        assert open_api.sync_snapshot()
        renamed = open_api.sku_costs(
            req, date_from=df, date_to=dt, refresh=0, x_api_token="test-token", authorization="",
        )
        assert "SNAP_A" not in renamed["skus"] and "SNAP_A_NEW" in renamed["skus"], renamed["skus"].keys()
        assert renamed["skus"]["SNAP_A_NEW"]["periodProfit"] == 133.0, renamed["skus"]["SNAP_A_NEW"]
    finally:
        (
            open_api.get_warehouses, open_api.get_sessionmaker, open_api._configured_token,
            open_api.guard.locked_left, open_api.guard.record_fail, open_api.guard.reset,
            open_api.SNAPSHOT_PATH, open_api._watcher_changed, open_api._watcher_ack,
        ) = orig
        _close_snapshot_watchers()
        shutil.rmtree(snap_dir, ignore_errors=True)
        _reset_caches()


def test_snapshot_watcher_detects_file_change():
    """真实文件库：PRAGMA data_version 监听能识别其它连接的提交，ack 后不重复触发。"""
    import sqlite3

    d = tempfile.mkdtemp(prefix="snap_watch_")
    db_path = Path(d) / "w.db"
    c = sqlite3.connect(str(db_path))
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t (x INTEGER)")
    c.commit()
    c.close()

    orig_path = open_api.warehouse_db_path
    open_api.warehouse_db_path = lambda key: db_path
    _close_snapshot_watchers()
    try:
        assert open_api._watcher_changed("w") is True   # 首次建立监听视为待校验
        open_api._watcher_ack("w")
        assert open_api._watcher_changed("w") is False
        c2 = sqlite3.connect(str(db_path))
        c2.execute("INSERT INTO t VALUES (1)")
        c2.commit()
        c2.close()
        assert open_api._watcher_changed("w") is True
        open_api._watcher_ack("w")
        assert open_api._watcher_changed("w") is False
    finally:
        open_api.warehouse_db_path = orig_path
        _close_snapshot_watchers()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    test_price_change_latest_day_4117360()
    test_returns_and_zero_price_boundaries()
    test_multi_code_shops()
    test_unit_conversion_jin()
    test_merge_into_across_warehouses()
    test_warehouse_items_latest_and_spec_only()
    test_sku_costs_endpoint_fallback_and_refresh()
    test_price_tiers_two_grades_same_shop_100147954206()
    test_price_tiers_three_grades_and_slight_price_drift()
    test_price_tiers_mixed_shops_returns_dual_lines_and_zero_gift()
    test_products_norm_codes_and_cache_invalidation()
    test_profit_fields_sale_and_warehouse_period()
    test_sku_costs_endpoint_sku_filter_and_profit()
    test_snapshot_sync_query_and_refresh()
    test_snapshot_watcher_detects_file_change()
    print("OK: all 15 sku-costs tests passed")
