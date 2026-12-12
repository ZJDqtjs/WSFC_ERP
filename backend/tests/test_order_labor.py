import os
import sys
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import Base
from app.initdb import ensure_columns, migrate_order_labor
from app.models import OutboundLine, Product, StockMovement, User
from app.routers.inventory import list_movements, workload_report
from app.routers.outbound import _to_dict as outbound_to_dict
from app.routers.report import _summary_of
from app.services import build_order, create_outbound, seed_units


def _make_db():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    ensure_columns(eng)
    SessionLocal = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    db = SessionLocal()
    seed_units(db)
    db.commit()
    return db


def _dummy_user():
    return User(id=1, username="admin", name="管理员", role="admin", is_active=True)


def test_inline_order_labor_outbound_workload_and_reports():
    db = _make_db()
    user = _dummy_user()

    # 库存大类 + 包材 + 关联结算（订单商品，带 labor_cost）
    stock_p = Product(
        name="黄彩椒", category="蔬菜", product_type="stock",
        base_unit="克", default_unit="公斤", conversions={"克": 1, "斤": 500, "公斤": 1000},
        unit_cost=0.01, is_active=True,
    )
    box_p = Product(
        name="5号纸箱", category="包材", product_type="stock",
        base_unit="个", default_unit="个", conversions={"个": 1},
        unit_cost=1.2, is_active=True,
    )
    # 历史独立人工商品（模拟迁移前已有历史流水，验证 /api/workload 同名无缝合并）
    old_labor = Product(
        name="山东彩椒3斤打包", category="人工", product_type="stock",
        base_unit="单", default_unit="单", conversions={"单": 1},
        unit_cost=0.6, is_active=False,
    )
    db.add_all([stock_p, box_p, old_labor])
    db.flush()

    order_p = Product(
        name="山东彩椒3斤", category="蔬菜", product_type="order",
        base_unit="单", default_unit="单", conversions={"单": 1},
        sale_price=25.0, unit_cost=0.0,
        stock_product_id=stock_p.id, multiplier=1.5,
        stock_links=[{"product_id": stock_p.id, "multiplier": 1.5}],
        pack_items=[{"product_id": box_p.id, "quantity": 1, "unit": "个"}],
        labor_cost=0.6,
        is_active=True,
    )
    db.add(order_p)
    db.flush()

    # 写一条历史人工工作量流水（10 单）
    db.add(StockMovement(
        product_id=old_labor.id, move_type="work", quantity_base=10.0,
        amount=6.0, ref_type="outbound", ref_id=0, date="2026-12-01", operator="测试",
    ))
    db.commit()

    # 1. 自动出库（批量导入/默认路径）
    rec, warns = create_outbound(
        db,
        {
            "customer": "测试店",
            "date": "2026-12-10",
            "lines": [{"product_id": order_p.id, "unit": "单", "quantity": 5, "price": 25.0}],
            "auto_express": False,
        },
        operator="测试",
    )
    db.commit()
    db.refresh(order_p)

    # 校验：订单商品工作量 = 5 单，且 stock=0，avg_cost 不被工作量污染
    assert order_p.workload == 5.0
    assert order_p.stock == 0.0
    assert order_p.avg_cost == 0.0

    # 校验：出库单序列化后包含「山东彩椒3斤打包」人工行
    od = outbound_to_dict(rec)
    labor_lines = [l for l in od["lines"] if l["line_type"] == "pack" and l["is_labor"]]
    assert len(labor_lines) == 1
    assert labor_lines[0]["product_name"] == "山东彩椒3斤打包"
    assert labor_lines[0]["category"] == "人工"
    assert labor_lines[0]["unit"] == "单"
    assert labor_lines[0]["quantity"] == 5.0
    assert labor_lines[0]["cogs"] == 3.0

    # 2. 手动出库预览 → 提交透传 is_labor + settle_cats=["labor"]
    preview = build_order(
        db,
        [{"product_id": order_p.id, "unit": "单", "quantity": 2, "price": 25.0}],
        auto_express=False,
        settle_cats=["labor"],
    )
    assert preview["settle_income"] == 1.2
    pl_submitted = [
        {
            "product_id": pl["product_id"],
            "unit": pl["unit"],
            "quantity": pl["quantity"],
            "is_labor": bool(pl.get("is_inline_labor")),
            "sale_product_id": pl.get("sale_product_id"),
        }
        for pl in preview["pack_lines"]
    ]
    rec2, _ = create_outbound(
        db,
        {
            "customer": "测试店",
            "date": "2026-12-11",
            "lines": [{"product_id": order_p.id, "unit": "单", "quantity": 2, "price": 25.0}],
            "pack_lines": pl_submitted,
            "auto_express": False,
            "settle_cats": ["labor"],
        },
        operator="测试",
    )
    db.commit()
    db.refresh(order_p)
    assert rec2.settle_income == 1.2
    assert order_p.workload == 7.0

    # 3. /api/workload：历史 10 单 + 新增 7 单 → 合并为「山东彩椒3斤打包」17 单
    wl = workload_report(date_from="2026-12-01", date_to="2026-12-31", db=db, user=user)
    assert wl["total_workload"] == 17.0
    assert len(wl["by_product"]) == 1
    assert wl["by_product"][0]["name"] == "山东彩椒3斤打包"
    assert wl["by_product"][0]["workload"] == 17.0
    assert wl["by_product"][0]["unit"] == "单"
    assert wl["by_product"][0]["rate"] == 0.6
    assert wl["by_product"][0]["cost"] == 10.2

    # 4. /api/movements：工作量流水名称为「山东彩椒3斤打包」
    mvs = list_movements(date_from="2026-12-10", date_to="2026-12-12", db=db, user=user)
    work_mvs = [r for r in mvs["rows"] if r["move_type"] == "work"]
    assert len(work_mvs) == 2
    assert all(r["product_name"] == "山东彩椒3斤打包" and r["unit"] == "单" for r in work_mvs)

    # 5. 财务报表：人工打包费单独统计、商品明细 labor_cogs 准确
    rep = _summary_of(db, "2026-12-10", "2026-12-12", key="test")
    assert rep["pack_costs"]["人工打包费"] == 4.2
    assert rep["pack_costs"]["包材耗材"] == 8.4
    p_row = next(x for x in rep["by_product"] if x["name"] == "山东彩椒3斤")
    assert p_row["labor_cogs"] == 4.2
    assert p_row["material_cogs"] == 8.4
    db.close()


def test_migrate_order_labor_idempotent():
    db = _make_db()
    box = Product(
        name="7号纸箱", category="包材", product_type="stock",
        base_unit="个", default_unit="个", conversions={"个": 1}, unit_cost=1.0, is_active=True,
    )
    lab1 = Product(
        name="七彩土豆3斤打包", category="人工", product_type="stock",
        base_unit="单", default_unit="单", conversions={"单": 1}, unit_cost=0.7, is_active=True,
    )
    lab_sys = Product(
        name="人工打包费", category="人工", product_type="stock",
        base_unit="单", default_unit="单", conversions={"单": 1}, unit_cost=0.0, is_active=True,
    )
    lab_hourly = Product(
        name="计时打包", category="人工", product_type="stock",
        base_unit="小时", default_unit="小时", conversions={"小时": 1}, unit_cost=25.0, is_active=True,
    )
    db.add_all([box, lab1, lab_sys, lab_hourly])
    db.flush()

    order1 = Product(
        name="七彩土豆3斤", category="蔬菜", product_type="order",
        base_unit="单", default_unit="单", conversions={"单": 1},
        pack_items=[
            {"product_id": box.id, "quantity": 1, "unit": "个"},
            {"product_id": lab1.id, "quantity": 1, "unit": "单"},
        ],
        is_active=True,
    )
    db.add(order1)
    db.commit()

    res1 = migrate_order_labor(db)
    db.commit()
    assert res1 == {"migrated_orders": 1, "deactivated_labors": 1}
    db.refresh(order1)
    db.refresh(lab1)
    db.refresh(lab_sys)
    db.refresh(lab_hourly)
    assert order1.labor_cost == 0.7
    assert order1.pack_items == [{"product_id": box.id, "quantity": 1, "unit": "个"}]
    assert lab1.is_active is False
    assert lab_sys.is_active is True
    assert lab_hourly.is_active is True

    # 幂等：再跑一次无变化
    res2 = migrate_order_labor(db)
    assert res2 == {"migrated_orders": 0, "deactivated_labors": 0}
    db.close()
