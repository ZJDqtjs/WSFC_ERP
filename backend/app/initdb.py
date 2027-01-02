"""分仓数据库初始化：建表、迁移、种子、回填（幂等）。

从 main.py 抽出的公共逻辑，供启动（奥斯迪仓 + 当前仓）与新建分仓复用。
"""
import re
from datetime import datetime

from sqlalchemy import or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .auth import ensure_seed_users
from .database import Base, DATA_DIR, get_engine, get_sessionmaker
from .models import (
    Deduction, FinanceRecord, Inbound, Outbound, OutboundLine,
    PackRule, Product, User, WarehouseIn, WarehouseProduct,
)
from .services import (
    recompute_product, seed_units,
    sync_inbound_batch_movement, sync_inbound_fee_expenses,
)


def migrate(engine: Engine, maker: sessionmaker, key: str = "") -> None:
    """轻量迁移：为已存在的库补充新增列（幂等，新库 create_all 已含全部列自动跳过）。

    key 用于给「历史出库回填」打按分仓的一次性标记：老数据补齐后不再每次启动全表重扫。
    """
    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(products)")).fetchall()]
        if "code" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN code VARCHAR(128) DEFAULT ''"))
        if "default_unit" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN default_unit VARCHAR(32) DEFAULT ''"))
        if "unit_cost" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN unit_cost FLOAT DEFAULT 0"))
        if "product_type" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN product_type VARCHAR(8) DEFAULT 'stock'"))
        if "stock_product_id" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN stock_product_id INTEGER"))
        if "multiplier" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN multiplier FLOAT DEFAULT 1"))
        if "workload" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN workload FLOAT DEFAULT 0"))
        if "weight_kg" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN weight_kg FLOAT DEFAULT 0"))
        if "stock_links" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN stock_links JSON"))
        if "stock_schemes" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN stock_schemes JSON"))
        if "sub_category_code" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN sub_category_code VARCHAR(32) DEFAULT ''"))
        conn.commit()

    # 库存流水：出库行 id（多扣减时一行出库明细对应多条流水，成本回写用）
    with engine.connect() as conn:
        smcols = [r[1] for r in conn.execute(text("PRAGMA table_info(stock_movements)")).fetchall()]
        if smcols and "line_id" not in smcols:
            conn.execute(text("ALTER TABLE stock_movements ADD COLUMN line_id INTEGER"))
        # 货款回收：出库按「本次入库批次」结转（指定批次），FIFO 重放时优先消耗最新批次
        if smcols and "cost_locked" not in smcols:
            conn.execute(text("ALTER TABLE stock_movements ADD COLUMN cost_locked BOOLEAN DEFAULT 0"))
        # 盘点原因分类：real_loss / book_correction / fresh_daily / ""（历史未分类）
        if smcols and "adjust_reason" not in smcols:
            conn.execute(text("ALTER TABLE stock_movements ADD COLUMN adjust_reason VARCHAR(24) DEFAULT ''"))
        conn.commit()

    # 用户表：SSH 指纹认证所需字段
    with engine.connect() as conn:
        ucols = [r[1] for r in conn.execute(text("PRAGMA table_info(users)")).fetchall()]
        if "public_key" not in ucols:
            conn.execute(text("ALTER TABLE users ADD COLUMN public_key VARCHAR(512)"))
        if "fingerprint" not in ucols:
            conn.execute(text("ALTER TABLE users ADD COLUMN fingerprint VARCHAR(64)"))
        if "key_created_at" not in ucols:
            conn.execute(text("ALTER TABLE users ADD COLUMN key_created_at DATETIME"))
        conn.commit()

    # 出库单表：批量导入批次号（空=手动单条）
    with engine.connect() as conn:
        ocols = [r[1] for r in conn.execute(text("PRAGMA table_info(outbounds)")).fetchall()]
        if "import_group" not in ocols:
            conn.execute(text("ALTER TABLE outbounds ADD COLUMN import_group VARCHAR(32) DEFAULT ''"))
        if "pack_rule_id" not in ocols:
            conn.execute(text("ALTER TABLE outbounds ADD COLUMN pack_rule_id INTEGER"))
        if "pack_rule_name" not in ocols:
            conn.execute(text("ALTER TABLE outbounds ADD COLUMN pack_rule_name VARCHAR(255) DEFAULT ''"))
        # 客户代收的关联结算（包材/人工/快递费）→ 计入「实收金额」与报表收入（成本不变）
        if "settle_income" not in ocols:
            conn.execute(text("ALTER TABLE outbounds ADD COLUMN settle_income FLOAT DEFAULT 0"))
        if "settle_cats" not in ocols:
            conn.execute(text("ALTER TABLE outbounds ADD COLUMN settle_cats VARCHAR(64) DEFAULT ''"))
        conn.commit()

    # 出库单行：pack 行所属销售商品（打包人工+耗材组合统计用）
    with engine.connect() as conn:
        lcols = [r[1] for r in conn.execute(text("PRAGMA table_info(outbound_lines)")).fetchall()]
        if "sale_product_id" not in lcols:
            conn.execute(text("ALTER TABLE outbound_lines ADD COLUMN sale_product_id INTEGER"))
        if "spec" not in lcols:
            conn.execute(text("ALTER TABLE outbound_lines ADD COLUMN spec VARCHAR(64) DEFAULT ''"))
        if "gross_sales" not in lcols:
            conn.execute(text("ALTER TABLE outbound_lines ADD COLUMN gross_sales FLOAT DEFAULT 0"))
        conn.commit()

    # 一单多货规则表：箱型号关联清单（新增列）
    with engine.connect() as conn:
        prcols = [r[1] for r in conn.execute(text("PRAGMA table_info(pack_rules)")).fetchall()]
        if "box_items" not in prcols:
            conn.execute(text("ALTER TABLE pack_rules ADD COLUMN box_items JSON"))
            conn.commit()

    # 入仓表：入仓品新增「关联库存商品 / 每袋净重」，入仓记录新增「收入/成本/运费/毛利」口径（新增列，幂等）
    with engine.connect() as conn:
        wpcols = [r[1] for r in conn.execute(text("PRAGMA table_info(warehouse_products)")).fetchall()]
        if wpcols:
            if "stock_product_id" not in wpcols:
                conn.execute(text("ALTER TABLE warehouse_products ADD COLUMN stock_product_id INTEGER"))
            if "bag_weight" not in wpcols:
                conn.execute(text("ALTER TABLE warehouse_products ADD COLUMN bag_weight FLOAT DEFAULT 0"))
            conn.commit()
    with engine.connect() as conn:
        wicols = [r[1] for r in conn.execute(text("PRAGMA table_info(warehouse_ins)")).fetchall()]
        if wicols:
            for col, ddl in (
                ("stock_product_id", "INTEGER"),
                ("bag_weight", "FLOAT DEFAULT 0"),
                ("unit_cost", "FLOAT DEFAULT 0"),
                ("cogs", "FLOAT DEFAULT 0"),
                ("freight_total", "FLOAT DEFAULT 0"),
                ("profit", "FLOAT DEFAULT 0"),
                ("deduction_percent", "FLOAT DEFAULT 0"),
            ):
                if col not in wicols:
                    conn.execute(text(f"ALTER TABLE warehouse_ins ADD COLUMN {col} {ddl}"))
            conn.commit()

    _backfill_outbounds_once(maker, key)


# 历史出库回填的「一次性」标记版本：这些回填只用于补齐老数据，新出库单在创建时
# 已直接写入对应字段（sale_product_id / gross_sales / pack_rule_name）。
# 不打标记的话每次启动都会全表重扫（wh01 6 万单实测约 2 分钟，且随历史增长越来越慢）。
_BACKFILL_OUTBOUNDS_VERSION = "v1"


def _backfill_outbounds_once(maker: sessionmaker, key: str) -> None:
    """按分仓只执行一次历史出库回填；四项全部成功才写标记，失败则下次启动重试。"""
    marker = DATA_DIR / f".backfill_outbounds_{_BACKFILL_OUTBOUNDS_VERSION}_{key or 'default'}"
    if marker.exists():
        return
    ok = all([
        _backfill_sale_product(maker),
        _backfill_pack_rule(maker),
        _backfill_pack_rule_box_items(maker),
        _backfill_gross_sales(maker),
    ])
    if ok:
        try:
            marker.write_text("done\n", encoding="utf-8")
        except OSError:
            pass


def _backfill_gross_sales(maker: sessionmaker) -> bool:
    """历史出库销售行回填「扣点前销售金额」：按备注里的店铺扣点把 gross_sales=0 的扣点单行还原（幂等）。"""
    db = maker()
    try:
        for o in db.execute(select(Outbound)).scalars():
            remark = o.remark or ""
            if "扣点" not in remark:
                continue
            fixed = re.search(r"店铺扣点\s*([\d.]+)%", remark)
            cat_map = {}
            if "店铺分类扣点" in remark:
                part = remark.split("店铺分类扣点", 1)[1]
                for name, pct in re.findall(r"([^、()（）]+?)\s*([\d.]+)%", part):
                    cat_map[name.strip()] = float(pct)
            changed = False
            for l in o.lines:
                if l.line_type != "sale" or (l.gross_sales or 0) or not (l.amount or 0):
                    continue
                pct = float(fixed.group(1)) if fixed else (cat_map.get(l.product.category if l.product else "", 0) or 0)
                if pct > 0:
                    l.gross_sales = round(l.amount / (1 - pct / 100.0), 2)
                    changed = True
            if changed:
                db.flush()
        db.commit()
        return True
    except Exception as e:  # 回填失败不影响主流程
        print("[迁移] 回填 gross_sales 失败:", e)
        db.rollback()
        return False
    finally:
        db.close()


def _backfill_pack_rule_box_items(maker: sessionmaker) -> bool:
    """回填 pack_rules.box_items：把旧 box_type 文本解析并关联到包材纸箱（幂等）。"""
    db = maker()
    try:
        for r in db.execute(select(PackRule)).scalars():
            if r.box_items:
                continue
            items = None
            for part in str(r.box_type or "").split("+"):
                part = part.strip()
                if not part:
                    continue
                m = re.search(r"\*(\d+)$", part)
                if m:
                    name, qty = part[: m.start()], int(m.group(1))
                else:
                    name, qty = part, 1
                pid = None
                for cand in (name, name + "纸箱", name + "箱"):
                    p = db.scalar(select(Product).where(Product.name == cand))
                    if p:
                        pid = p.id
                        name = _box_model_name(p.name)
                        break
                if items is None:
                    items = []
                items.append({"product_id": pid, "name": name, "quantity": qty})
            if items:
                r.box_items = items
        db.commit()
        return True
    except Exception as e:  # 回填失败不影响主流程
        print("[迁移] 回填 pack_rules.box_items 失败:", e)
        db.rollback()
        return False
    finally:
        db.close()


def _box_model_name(pname: str) -> str:
    n = (pname or "").strip()
    if n.endswith("纸箱"):
        return n[:-2]
    if n.endswith("号箱"):
        return n[:-1]
    return n


def _backfill_pack_rule(maker: sessionmaker) -> bool:
    """回填出库单的 pack_rule_name / pack_rule_id（幂等）：从 remark 解析「一单多货·规则：xxx）」。"""
    db = maker()
    try:
        rules = {r.name: r.id for r in db.execute(select(PackRule)).scalars()}
        for o in db.execute(select(Outbound).where(Outbound.pack_rule_name == "")).scalars():
            remark = o.remark or ""
            if "一单多货·规则：" not in remark:
                continue
            seg = remark.split("一单多货·规则：", 1)[1].split("）", 1)[0].strip()
            if not seg:
                continue
            o.pack_rule_name = seg
            o.pack_rule_id = rules.get(seg)
        db.commit()
        return True
    except Exception as e:  # 回填失败不影响主流程
        print("[迁移] 回填 pack_rule 失败:", e)
        db.rollback()
        return False
    finally:
        db.close()


def _backfill_sale_product(maker: sessionmaker) -> bool:
    """回填 pack 行的 sale_product_id（幂等）：按同单内销售商品的 pack_items 匹配，无匹配保持空。"""
    db = maker()
    try:
        pack_lines = (
            db.query(OutboundLine)
            .filter(OutboundLine.line_type == "pack", OutboundLine.sale_product_id.is_(None))
            .all()
        )
        by_out: dict[int, list[OutboundLine]] = {}
        for pl in pack_lines:
            by_out.setdefault(pl.outbound_id, []).append(pl)
        changed = False
        for out_id, pls in by_out.items():
            sale_lines = (
                db.query(OutboundLine)
                .filter(OutboundLine.outbound_id == out_id, OutboundLine.line_type == "sale")
                .all()
            )
            for pl in pls:
                for sl in sale_lines:
                    p = sl.product
                    if p and any((it.get("product_id") or 0) == pl.product_id for it in (p.pack_items or [])):
                        pl.sale_product_id = sl.product_id
                        changed = True
                        break
        if changed:
            db.commit()
        return True
    except Exception as e:  # 回填失败不影响主流程
        print("[迁移] 回填 sale_product_id 失败:", e)
        db.rollback()
        return False
    finally:
        db.close()


def _backfill_products(db: Session) -> None:
    """存量商品回填：默认单位、人工工作量、单件净重（幂等，空表自动跳过）。"""
    for p in db.execute(select(Product).where(Product.default_unit == "")).scalars():
        conv = p.conversions or {}
        p.default_unit = "斤" if "斤" in conv else p.base_unit
    for pid in db.execute(select(Product.id).where(Product.category == "人工")).scalars():
        recompute_product(db, pid)
    for p in db.execute(select(Product).where(or_(Product.weight_kg.is_(None), Product.weight_kg == 0))).scalars():
        if (p.base_unit or "") not in ("克", "g"):
            continue
        conv = p.conversions or {}
        gm = float(conv.get(p.default_unit or p.base_unit) or 0)
        if gm > 0:
            p.weight_kg = round(gm / 1000.0, 4)


# 入仓品种子（半加工叶梅）——表为空时写入，幂等。
# 字段：名称, 类目, SKU, 69码, 箱规(袋/箱), 采购价(元/袋,=收入单价), 保质期, 备注, 关联库存商品ID, 每袋净重(默认单位，通常公斤)
_WAREHOUSE_PRODUCT_SEED = [
    ("白拇指玉米", "半加工叶梅", "100024877397", "6978122780046", 25, 25, "半年", "", 131, 1),
    ("紫拇指玉米", "半加工叶梅", "100024227294", "6980027710011", 20, 16, "半年", "给李狮说的30", 236, 0.5),
    ("玉米段1.2kg", "半加工叶梅", "100051680966", "6980027713692", 25, 16, "一年", "", 197, 1.2),
    ("甜玉米粒1000g", "半加工叶梅", "100012495050", "6980027711681", 10, 16, "一年", "", 204, 1),
    ("花糯玉米3斤礼盒装", "半加工叶梅", "100244806952", "6980027712220", 18, 20, "半年", "", 125, 1.5),
    ("白拇指玉米2斤礼盒", "半加工叶梅", "100296324589", "6980027711117", 18, 39, "半年", "", 131, 1),
    ("七彩冻干花生228g", "半加工叶梅", "100172098848", "6980027711131", 15, 26, "", "", 3, 0.228),
    ("冻干黑花生228g", "半加工叶梅", "100306607178", "6980027711148", 15, 28, "", "", 5, 0.228),
]


def seed_warehouse_products(db: Session) -> None:
    """入仓品（半加工叶梅）种子 + 默认配置补齐。

    - 表为空：写入全部种子（运费留空，后续在系统维护）；
    - 表非空：仅对同名种子行补齐「关联库存商品 / 每袋净重」（未配置时），不新增、不覆盖用户改动。
    关联库存商品仅在目标仓确实存在该商品时才写入（避免外键失败）。
    """
    valid_pids = set(db.execute(select(Product.id)).scalars())
    existing = {p.name: p for p in db.execute(select(WarehouseProduct)).scalars()}
    if not existing:
        for name, category, sku, barcode, box_spec, price, shelf_life, remark, spid, bw in _WAREHOUSE_PRODUCT_SEED:
            db.add(
                WarehouseProduct(
                    name=name, category=category, sku=sku, barcode=barcode,
                    box_spec=float(box_spec), purchase_price=float(price), freight=0.0,
                    stock_product_id=spid if spid in valid_pids else None, bag_weight=float(bw),
                    shelf_life=shelf_life, remark=remark, is_active=True,
                )
            )
        db.flush()
        return
    for name, _cat, _sku, _bc, _bs, _price, _sl, _rm, spid, bw in _WAREHOUSE_PRODUCT_SEED:
        p = existing.get(name)
        if not p:
            continue
        if not p.stock_product_id and spid in valid_pids:
            p.stock_product_id = spid
        if not p.bag_weight and bw:
            p.bag_weight = float(bw)
    db.flush()


# 入仓品扣点：使用 Deduction 表，保留类别名「入仓品」表示（在「扣点」页统一维护）
WAREHOUSE_DEDUCTION_CATEGORY = "入仓品"


def ensure_warehouse_deduction(db: Session) -> None:
    """入仓品扣点种子：默认 6%（可在「扣点」页统一维护）。幂等，不覆盖用户后续修改。"""
    if db.scalar(select(Deduction).where(Deduction.category == WAREHOUSE_DEDUCTION_CATEGORY)):
        return
    db.add(Deduction(category=WAREHOUSE_DEDUCTION_CATEGORY, percent=6.0, remark="入仓品采购价（收入）扣点"))
    db.flush()


def _migrate_warehouse_bag_weight(maker: sessionmaker, key: str) -> None:
    """一次性迁移：入仓品「每袋净重」与入仓记录「每袋净重/单位成本」由基础单位(克)换算为默认单位(通常公斤)。

    仅对种子内的入仓品按名称重设；入仓记录按关联库存商品的换算系数换算（金额口径不变）。
    幂等（标记文件控制只跑一次）。
    """
    marker = DATA_DIR / f".wh_bag_weight_kg_{key}"
    if marker.exists():
        return
    db = maker()
    try:
        by_name = {spec[0]: float(spec[9]) for spec in _WAREHOUSE_PRODUCT_SEED}
        for p in db.execute(select(WarehouseProduct)).scalars():
            if p.name in by_name:
                p.bag_weight = by_name[p.name]
        for r in db.execute(select(WarehouseIn)).scalars():
            if not r.stock_product_id:
                continue
            sp = db.get(Product, r.stock_product_id)
            if not sp:
                continue
            du = sp.default_unit or sp.base_unit
            factor = float((sp.conversions or {}).get(du) or 1) or 1.0
            if factor and factor != 1:
                if r.bag_weight:
                    r.bag_weight = round(r.bag_weight / factor, 6)
                if r.unit_cost:
                    r.unit_cost = round(r.unit_cost * factor, 6)
        db.commit()
        marker.write_text("kg\n", encoding="utf-8")
    except Exception as e:
        print("[迁移] 入仓品每袋净重单位换算失败:", e)
        db.rollback()
    finally:
        db.close()


def copy_users(src_key: str, dst_key: str) -> None:
    """把源仓 users 全表复制到目标仓（保持 id 不变）。须在 ensure_seed_users 前调用（目标仓 users 为空）。"""
    src = get_sessionmaker(src_key)()
    dst = get_sessionmaker(dst_key)()
    try:
        for u in src.query(User).all():
            dst.add(
                User(
                    id=u.id, username=u.username, password_hash=u.password_hash,
                    name=u.name, role=u.role, is_active=u.is_active,
                    public_key=u.public_key, fingerprint=u.fingerprint,
                    key_created_at=u.key_created_at, created_at=u.created_at,
                )
            )
        dst.commit()
    finally:
        src.close()
        dst.close()


def _drop_cost_variance_records(db) -> None:
    """清理历史「成本差异」记录：该差额现已按标准 FIFO 直接计入出库成本，避免重复计账。"""
    for f in db.execute(select(FinanceRecord).where(FinanceRecord.category == "成本差异")).scalars():
        db.delete(f)


def _fifo_recompute_once(maker: sessionmaker, key: str) -> None:
    """先进先出(FIFO)成本一次性迁移：全量重算 + 清理历史「成本差异」记录。

    幂等：以 data/.cost_method_fifo_v5_{key} 标记是否已处理（标记丢失只会再算一次，无副作用）。
    重算商品缓存(stock/avg_cost/stock_value)与出库流水金额（超卖部分按后续实际进价回溯修正），
    并同步出库单行/总成本。
    """
    marker = DATA_DIR / f".cost_method_fifo_v5_{key}"
    if marker.exists():
        return
    db = maker()
    try:
        for pid in db.execute(select(Product.id)).scalars():
            recompute_product(db, pid)
        _drop_cost_variance_records(db)
        db.commit()
        marker.write_text("fifo\n", encoding="utf-8")
    except Exception as e:  # 重算失败不影响主流程（下次启动自动重试）
        print("[迁移] FIFO 全量重算失败:", e)
        db.rollback()
    finally:
        db.close()


def ensure_schema(key: str) -> None:
    """补齐缺失的表结构 + 新增列（不跑种子/回填）。

    新增表/列上线时用：每个分仓是独立 db 文件，启动时逐个补建，避免老分仓库缺表缺列报错。
    """
    eng = get_engine(key)
    Base.metadata.create_all(bind=eng)
    ensure_columns(eng)
    # 历史「数量 0 运费单」并入批次：每个分仓都跑一次（幂等，有标记文件）
    _link_fee_only_inbounds_once(get_sessionmaker(key), key)


# 付款状态相关新增列：所有分仓都要补（见 ensure_schema / migrate）
_PAY_COLUMNS = (
    ("pay_status", "VARCHAR(8) DEFAULT 'paid'"),
    ("paid_at", "VARCHAR(10) DEFAULT ''"),
)

# 各表需要补齐的新增列（幂等）：{表名: ((列, DDL), ...)}
_EXTRA_COLUMNS = {
    # 金额调整（抹零/凑整）：单据金额仍按商品原价，差额单独记「金额调整」的其他收支
    # freight/handling：入库运费/装卸费（选填），计入批次成本，并镜像记入「其他收支」供查询
    "inbounds": _PAY_COLUMNS + (
        ("adjust_amount", "FLOAT DEFAULT 0"),
        ("freight", "FLOAT DEFAULT 0"),
        ("handling", "FLOAT DEFAULT 0"),
        # 部分付款：pay_status="partial" 时已付的金额（老库默认 0，历史单据口径不变）
        ("paid_amount", "FLOAT DEFAULT 0"),
        # 供应商补偿：供应商退的钱/赔偿，镜像记「其他收支 → 供应商补偿」负数行冲减期间费用
        ("compensation", "FLOAT DEFAULT 0"),
        # 转账手续费：付款给供应商产生的手续费，同运费/装卸费（计入到岸成本 + 镜像记其他收支备查）
        ("fee", "FLOAT DEFAULT 0"),
        # 数量为 0 的运费单：费用并入哪张有数量的入库单（目标批次的到岸成本，随 FIFO 进商品毛利）
        ("fee_for_id", "INTEGER"),
        # 这笔运费是否计入批次成本：1=计入（已并入/待摊）；0=历史仅开支或重复被跳过
        ("fee_in_cost", "BOOLEAN DEFAULT 0"),
        # 采购退货（退给供应商）：数量/金额记负数、库存按 FIFO 出库，见 services.create_purchase_return
        ("is_return", "BOOLEAN DEFAULT 0"),
        ("return_of_id", "INTEGER"),
    ),
    "outbounds": _PAY_COLUMNS + (
        ("adjust_amount", "FLOAT DEFAULT 0"),
        # 销售退货（红冲单）：金额/数量/成本记负数，库存按原单结转成本回补
        ("is_return", "BOOLEAN DEFAULT 0"),
        ("return_of_id", "INTEGER"),
        # 芳谊放单仓刷单结算：刷单成本 / 结算固定费（快递+包装） / 系统自动固定费快照
        ("brush_cost", "FLOAT DEFAULT 0"),
        ("brush_fee", "FLOAT DEFAULT 0"),
        ("brush_auto_fee", "FLOAT DEFAULT 0"),
        # 平台订单号（京东 POP 店 orderId）：定时导入幂等 + 取消红冲反查
        ("external_no", "VARCHAR(64) DEFAULT ''"),
    ),
    # 其他收支：来源单据（入库/出库金额调整自动生成）——单据删除/改日期时按此同步
    # fee：转账手续费（元），登记时已并入 amount，这里留档以便明细里看出「含手续费多少」
    "other_expenses": _PAY_COLUMNS + (
        ("ref_type", "VARCHAR(16) DEFAULT ''"),
        ("ref_id", "INTEGER"),
        ("fee", "FLOAT DEFAULT 0"),
    ),
    "finance_records": _PAY_COLUMNS,
    "warehouse_ins": _PAY_COLUMNS + (
        # 随货包材结算：明细快照 + 成本合计
        ("pack_items", "JSON"),
        ("pack_cost", "FLOAT DEFAULT 0"),
        # 每袋商品成本（元/袋）：代发（未关联库存商品）时来自入仓品的「代发成本」
        ("bag_cost", "FLOAT DEFAULT 0"),
        # 运费来源：'' 按入仓品资料的每袋运费；'actual' 按运输账单实际结算（重算运费）
        ("freight_source", "VARCHAR(16) DEFAULT ''"),
        # 固定成本（元/袋）快照 + 合计（数量 × 每袋固定成本）；老记录默认 0，历史毛利不变
        ("fixed_cost", "FLOAT DEFAULT 0"),
        ("fixed_total", "FLOAT DEFAULT 0"),
    ),
    # 入仓品：关联结算（随货包材）清单，每袋用量；代发成本（不关联库存商品时手填的每袋商品成本）
    # bag_net_weight/bag_net_unit：每袋净重 + 单位（重量统计口径）—— 
    # bag_weight 是「按库存单位的每袋数量」（成本口径），瓶/个 这类库存单位下它不是重量，故单独维护。
    "warehouse_products": (
        ("pack_items", "JSON"),
        ("dropship_cost", "FLOAT DEFAULT 0"),
        ("bag_net_weight", "FLOAT DEFAULT 0"),
        ("bag_net_unit", "VARCHAR(8) DEFAULT '克'"),
        # 固定成本（元/袋）：每袋打包费 / 难量化的包材或额外费用，计入对外 sku-costs 的包材口径
        ("fixed_cost", "FLOAT DEFAULT 0"),
    ),
    # 出库行：代发标记（订单商品未关联库存大类 → 不扣库存，只记代发数量/成本）
    # src_line_id：退货行指向被冲减的原销售行（累计退货数量按它校验）
    # is_labor：True = 订单商品自带的按单人工打包结算行（统计名「商品名+打包」）
    "outbound_lines": (("is_dropship", "BOOLEAN DEFAULT 0"), ("src_line_id", "INTEGER"), ("is_labor", "BOOLEAN DEFAULT 0")),
    # 商品：关联的库存商品清单（订单商品关联多个库存商品扣减 / 成本回写用）
    # ⚠️ 新增列必须登记在这里：非默认分仓启动时只跑 ensure_schema（即本表），不跑 migrate()。
    #    这两列当初只加在 migrate() 里，导致 wh01 等分仓缺列，/api/products 等接口 500（表现为"数据全没了"）。
    "products": (("stock_links", "JSON"), ("free_shipping", "BOOLEAN DEFAULT 0"),
                 # 商品默认快递公司（快递费页配置的 id；空=默认快递）
                 ("express_carrier", "VARCHAR(64) DEFAULT ''"),
                 ("stock_schemes", "JSON"),
                 # 多端商品：多店铺多编码。multi_code 开关 + codes=[{code, shop}]（主编码仍在 code）
                 ("multi_code", "BOOLEAN DEFAULT 0"), ("codes", "JSON"),
                 # 仓储方：聚水潭出库单的「仓储方」列，用于区分同名但不同渠道的商品（空=不限）
                 ("warehouse_party", "VARCHAR(128) DEFAULT ''"),
                 # 订单商品自带的按单人工打包费（元/单，默认单位「单」）
                 ("labor_cost", "FLOAT DEFAULT 0"),
                 # 包材/耗材二级分类编码（carton/foam_box/coolant/...；空=自动关键词归类）
                 ("sub_category_code", "VARCHAR(32) DEFAULT ''")),
    # 库存流水：出库行 id（一单多货时一行出库明细对应多条流水）；
    # cost_locked：指定批次成本（货款回收按本次入库批次结转，FIFO 重放时优先消耗最新批次）；
    # adjust_reason：盘点原因分类（real_loss / book_correction / fresh_daily / "" 历史未分类）
    "stock_movements": (
        ("line_id", "INTEGER"),
        ("cost_locked", "BOOLEAN DEFAULT 0"),
        ("adjust_reason", "VARCHAR(24) DEFAULT ''"),
    ),
    # 微信群待办：支持入库 / 财务台账 / 混合待办 + 多轮评审自动入库留痕与驳回重判
    "wechat_todos": (
        ("todo_kind", "VARCHAR(16) DEFAULT 'inbound'"),
        ("confirmed_ledger_ids", "VARCHAR(255) DEFAULT ''"),
        ("auto_approved", "BOOLEAN DEFAULT 0"),
        ("review_json", "TEXT DEFAULT ''"),
        ("rejected_by", "VARCHAR(32) DEFAULT ''"),
        ("rejected_at", "DATETIME"),
        ("reject_reason", "VARCHAR(500) DEFAULT ''"),
    ),
    # 京东物流月结账单：支持同月多主体/多科目并存（结算单号幂等 + 采购单号/费用类型/寄件人）
    "express_bill_batches": (
        ("bill_no", "VARCHAR(64) DEFAULT ''"),
        ("bill_type", "VARCHAR(24) DEFAULT 'delivery'"),
        ("subject_name", "VARCHAR(128) DEFAULT ''"),
        ("customer_name", "VARCHAR(128) DEFAULT ''"),
    ),
    "express_bill_items": (
        ("purchase_no", "VARCHAR(64) DEFAULT ''"),
        ("fee_type", "VARCHAR(64) DEFAULT ''"),
        ("sender", "VARCHAR(64) DEFAULT ''"),
    ),
    # 中央轻量管理账：业务单据同步幂等键（入库/代发/货款回收/待付款结清）
    "ledger_entries": (
        ("sync_key", "VARCHAR(128) DEFAULT ''"),
        ("ref_product_id", "INTEGER"),
        ("quantity", "FLOAT DEFAULT 0"),
        ("unit", "VARCHAR(32) DEFAULT ''"),
        ("unit_price", "FLOAT DEFAULT 0"),
        ("sync_product_cost", "BOOLEAN DEFAULT 0"),
    ),
}


# 按来源查/删单据关联数据时的高频索引（幂等补建）：SQLite 不会为外键自动建索引，
# stock_movements / finance_records 的 (ref_type, ref_id) 与 outbound_lines.outbound_id
# 之前都是全表扫描——删除一张单要扫一遍流水表，批量删几百单就慢得离谱。
_EXTRA_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_stock_movements_ref ON stock_movements(ref_type, ref_id)",
    "CREATE INDEX IF NOT EXISTS idx_finance_records_ref ON finance_records(ref_type, ref_id)",
    "CREATE INDEX IF NOT EXISTS idx_outbound_lines_outbound ON outbound_lines(outbound_id)",
    # 退货行按原销售行汇总已退数量（services.returned_qty_by_line）
    "CREATE INDEX IF NOT EXISTS idx_outbound_lines_src ON outbound_lines(src_line_id)",
    # 退货单按原单反查（列表/详情显示「已退」用）
    "CREATE INDEX IF NOT EXISTS idx_outbounds_return_of ON outbounds(return_of_id)",
    # 京东 POP 定时导入：按平台订单号判断「已建过单 / 已红冲」（重跑幂等，不能全表扫）
    "CREATE INDEX IF NOT EXISTS idx_outbounds_external ON outbounds(external_no)",
    "CREATE INDEX IF NOT EXISTS idx_other_expenses_ref ON other_expenses(ref_type, ref_id)",
    # 报表「重量(kg)」按出库行的库存流水反推扣减量：line_id 是 ALTER 补加的列，模型里的
    # index=True 对老库不生效 → 缺这个索引时重量查询会退化成全表扫描（实测 13 天区间 104 秒）。
    "CREATE INDEX IF NOT EXISTS idx_stock_movements_line ON stock_movements(line_id)",
    # 旧流水（line_id 为空）按「单」归属时用：ref_id 局部索引
    "CREATE INDEX IF NOT EXISTS idx_stock_movements_ref_null ON stock_movements(ref_id) WHERE line_id IS NULL",
    # 报表汇总按「单 + 行类型」取销售/结算明细：复合索引让 line_type 过滤在索引内完成，
    # 少掉大量「按 outbound_id 回表后再丢行」的无效读取（wh01 一个月 20 万行明细）。
    "CREATE INDEX IF NOT EXISTS idx_outbound_lines_outbound_type ON outbound_lines(outbound_id, line_type)",
    # 报表「支出流水」按 type/ref_type + 日期过滤（原来是 OR 条件，只能整表扫 + 逐行判日期）
    "CREATE INDEX IF NOT EXISTS idx_finance_records_type_date ON finance_records(type, date)",
    "CREATE INDEX IF NOT EXISTS idx_finance_records_ref_date ON finance_records(ref_type, date)",
    # 报表 first_sale / has_owner 覆盖索引：按 (outbound_id, line_type, product_id) 定位销售行免回表
    "CREATE INDEX IF NOT EXISTS idx_outbound_lines_ob_type_prod ON outbound_lines(outbound_id, line_type, product_id, id)",
    # 余额表历史库存重放 & 按日期查流水
    "CREATE INDEX IF NOT EXISTS idx_stock_movements_date_prod ON stock_movements(date, product_id, id)",
    # 财务流水按日期筛选 + id 倒序分页
    "CREATE INDEX IF NOT EXISTS idx_finance_records_date_id ON finance_records(date, id)",
    # 中央轻量管理账：按性质/分仓/日期/核销月查询
    "CREATE INDEX IF NOT EXISTS idx_ledger_entries_nature_date ON ledger_entries(nature, date)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_entries_wh_month ON ledger_entries(warehouse_key, settle_month)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_entries_legacy ON ledger_entries(legacy_wh_key, legacy_oe_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_entries_sync_key ON ledger_entries(sync_key)",
    # 快递回冲明细：按月/批次/SKU/分仓聚合
    "CREATE INDEX IF NOT EXISTS idx_express_bill_items_month_sku ON express_bill_items(settle_month, sku_code)",
    "CREATE INDEX IF NOT EXISTS idx_express_bill_items_month_wh ON express_bill_items(settle_month, warehouse_key)",
    # 本地广告日表：按日期/账号/渠道/SKU 聚合与幂等更新
    "CREATE INDEX IF NOT EXISTS idx_ad_daily_spends_date_acc_ch ON ad_daily_spends(date, account_key, channel, sku_code)",
    "CREATE INDEX IF NOT EXISTS idx_ad_wallet_snap_acc_date ON ad_wallet_snapshots(account_key, date)",
    # 月度盘点损益结转
    "CREATE INDEX IF NOT EXISTS idx_stock_loss_closures_month_wh ON stock_loss_closures(month, warehouse_key)",
)


def ensure_columns(engine: Engine) -> None:
    """为已有表补充新增列与常用索引（幂等）。老库默认视为「已付款」「非代发」，历史数据口径不变。"""
    with engine.connect() as conn:
        for table, columns in _EXTRA_COLUMNS.items():
            cols = [r[1] for r in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()]
            if not cols:  # 表还不存在（create_all 会建，无需补列）
                continue
            for col, ddl in columns:
                if col not in cols:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
        for ddl in _EXTRA_INDEXES:
            conn.execute(text(ddl))
        conn.commit()


def init_warehouse(key: str, copy_users_from: str | None = None, seed_catalog: bool = False) -> None:
    """幂等初始化分仓：建表 + 迁移 + 单位/账号种子 + 回填。

    seed_catalog：是否播种「入仓品资料」（_WAREHOUSE_PRODUCT_SEED，那套玉米/花生的模板清单）。
    **默认不播**：入仓品资料是每个分仓自己的台账，新分仓一建出来就带着模板清单，
    看起来就像"别的仓的入仓品串过来了"（用户反馈过）。只有原始仓（首次初始化，见 main.lifespan）
    才传 True 保留历史行为；其余分仓一律从空开始，避免每次重启又把用户删掉的模板行种回去。
    """
    eng = get_engine(key)
    Base.metadata.create_all(bind=eng)
    ensure_columns(eng)
    maker = get_sessionmaker(key)
    migrate(eng, maker, key)
    db = maker()
    try:
        seed_units(db)
        if copy_users_from:
            copy_users(copy_users_from, key)  # 先拷用户（空表显式 id 插入），再 ensure 兜底
        ensure_seed_users(db)
        _backfill_products(db)
        if seed_catalog:
            seed_warehouse_products(db)
        ensure_warehouse_deduction(db)
        db.commit()
    finally:
        db.close()
    _fifo_recompute_once(maker, key)
    _migrate_warehouse_bag_weight(maker, key)
    _link_fee_only_inbounds_once(maker, key)
    _migrate_order_labor_once(maker, key)
    _clean_count_conversions_once(maker, key)


# 历史「数量 0 只记运费」入库单 → 并入同商品最近一张有数量入库单一事，只跑一次。
# 新版录入时可以不选批次（挂待摊，等下次同商品入库自动并入）；这个回填只处理历史遗留数据。
_FEE_LINK_VERSION = "v2"


def _link_fee_only_inbounds_once(maker: sessionmaker, key: str) -> None:
    """把历史数量 0 的运费单自动挂到同商品最近的有数量入库单上（幂等，按分仓一次）。

    v2：同时补 fee_in_cost 标记（历史已挂靠的记为 1，没找到批次的保持 0=仍按其他支出口径）。
    新版创建的「待摊」单（fee_in_cost=1、fee_for_id 为空）不会被这里提前挂走。
    """
    marker = DATA_DIR / f".link_fee_only_{_FEE_LINK_VERSION}_{key or 'default'}"
    if marker.exists():
        return
    db = maker()
    try:
        rows = list(db.execute(
            select(Inbound).where(
                Inbound.quantity_base <= 0,
                Inbound.is_return.is_(False),
            )
        ).scalars())
        targets: dict[int, list] = {}
        target_ids: set[int] = set()

        def _day(s: str):
            try:
                return datetime.strptime(s or "", "%Y-%m-%d").date()
            except Exception:
                return datetime.min.date()

        # 第一遍：历史已经挂靠过的，补 fee_in_cost=1（v1 升级上来的数据）
        for rec in rows:
            if rec.fee_for_id:
                rec.fee_in_cost = True
                target_ids.add(rec.fee_for_id)
                db.flush()
                sync_inbound_fee_expenses(
                    db, rec, rec.product.name if rec.product else "",
                    {"pay_status": rec.pay_status or "paid", "paid_at": rec.paid_at or ""},
                )
        db.flush()
        db.commit()   # 先把「历史已挂靠」标记落库：后面即使失败，下次启动也不会把已挂费用弄丢

        # 第二遍：历史「仅开支」单（fee_in_cost=0、没挂批次）自动找最近的有数量批次。
        # fee_in_cost=1 且没挂批次 = 新版待摊单，留给下一次入库处理，不在这里提前挂。
        for rec in rows:
            if rec.fee_for_id or bool(rec.fee_in_cost):
                continue
            fee = round(
                float(rec.freight or 0.0) + float(rec.handling or 0.0) + float(rec.fee or 0.0), 2
            )
            if fee <= 0:
                continue
            if rec.product_id not in targets:
                targets[rec.product_id] = list(db.execute(
                    select(Inbound).where(
                        Inbound.product_id == rec.product_id,
                        Inbound.quantity_base > 0,
                        Inbound.is_return.is_(False),
                    )
                ).scalars())
            cands = targets[rec.product_id]
            if not cands:
                # 找不到批次：保持历史「仅开支」口径，钱仍按其他支出计
                rec.fee_in_cost = False
                sync_inbound_fee_expenses(
                    db, rec, rec.product.name if rec.product else "",
                    {"pay_status": rec.pay_status or "paid", "paid_at": rec.paid_at or ""},
                )
                continue
            rec_day = _day(rec.date)
            best = min(
                cands,
                key=lambda t: (
                    abs((_day(t.date) - rec_day).days),
                    0 if (t.date or "") >= (rec.date or "") else 1,
                    t.id,
                ),
            )
            rec.fee_for_id = best.id
            rec.fee_in_cost = True
            db.flush()
            sync_inbound_fee_expenses(
                db, rec, rec.product.name if rec.product else "",
                {"pay_status": rec.pay_status or "paid", "paid_at": rec.paid_at or ""},
            )
            target_ids.add(best.id)

        # 统一重算受影响的批次（金额由 linked_fee_total 重算，重复调用不会叠加）
        db.flush()
        db.commit()   # 先把挂靠关系落库，再重算批次；重算失败下次启动还能补
        for tid in target_ids:
            target = db.get(Inbound, tid)
            if target and float(target.quantity_base or 0.0) > 0:
                sync_inbound_batch_movement(db, target)
        db.commit()
        try:
            marker.write_text("done\n", encoding="utf-8")
        except OSError:
            pass
    except Exception as e:  # 回填失败不影响启动；下次启动重试（已挂靠的行会跳过）
        print("[迁移] 历史仅开支运费并入批次失败:", e)
        db.rollback()
    finally:
        db.close()


_ORDER_LABOR_MIGRATE_VERSION = "v1"


def migrate_order_labor(db: Session) -> dict:
    """把存量「关联结算(订单商品)」pack_items 里引用的人工打包规则自动迁入 Product.labor_cost（元/单）。

    - 仅迁移 product_type='order' 的关联结算商品；
    - 把 pack_items 中 category='人工' 的项折算成每单人工费写入 labor_cost，并从 pack_items 移除（保留纸箱等包材）；
    - 已迁移的按单人工商品停用（is_active=False），保留历史单据与工作量溯源；
      「人工打包费」（一单多货规则专用）保持启用不动。
    """
    labor_prods = {
        p.id: p
        for p in db.execute(select(Product).where(Product.category == "人工")).scalars()
    }
    if not labor_prods:
        return {"migrated_orders": 0, "deactivated_labors": 0}

    migrated_orders = 0
    migrated_labor_ids: set[int] = set()
    for p in db.execute(select(Product).where(Product.product_type == "order")).scalars():
        items = list(p.pack_items or [])
        if not items:
            continue
        labor_items = [it for it in items if isinstance(it, dict) and it.get("product_id") in labor_prods]
        if not labor_items:
            continue
        other_items = [it for it in items if not (isinstance(it, dict) and it.get("product_id") in labor_prods)]
        total_cost = 0.0
        for it in labor_items:
            lid = it["product_id"]
            lp = labor_prods[lid]
            rate = float(lp.unit_cost or lp.avg_cost or 0.0)
            qty = float(it.get("quantity") or 1.0)
            total_cost += rate * qty
            migrated_labor_ids.add(lid)
        if not float(getattr(p, "labor_cost", 0.0) or 0.0) and total_cost > 0:
            p.labor_cost = round(total_cost, 4)
        p.pack_items = other_items
        migrated_orders += 1

    deactivated = 0
    for lid in migrated_labor_ids:
        lp = labor_prods.get(lid)
        if not lp or (lp.name or "").strip() == "人工打包费":
            continue
        if lp.is_active:
            lp.is_active = False
            deactivated += 1

    db.flush()
    return {"migrated_orders": migrated_orders, "deactivated_labors": deactivated}


def _migrate_order_labor_once(maker: sessionmaker, key: str) -> None:
    """按分仓执行一次：将人工页面的按单打包规则自动维护进关联结算（幂等）。"""
    marker = DATA_DIR / f".migrate_order_labor_{_ORDER_LABOR_MIGRATE_VERSION}_{key or 'default'}"
    if marker.exists():
        return
    db = maker()
    try:
        has_products = db.execute(select(Product.id).limit(1)).first() is not None
        if not has_products:
            # 空仓不落标记：避免空库提前落标后，后续恢复真实数据时跳过迁移
            return
        res = migrate_order_labor(db)
        db.commit()
        if res["migrated_orders"] or res["deactivated_labors"]:
            print(
                f"[迁移][{key or 'default'}] 人工规则已自动维护进关联结算："
                f"更新 {res['migrated_orders']} 个关联结算，停用 {res['deactivated_labors']} 个旧按单人工项"
            )
        try:
            marker.write_text("done\n", encoding="utf-8")
        except OSError:
            pass
    except Exception as e:  # 迁移失败不影响启动，下次启动重试
        print("[迁移] 关联结算人工规则迁移失败:", e)
        db.rollback()
    finally:
        db.close()


_COUNT_CONV_CLEAN_VERSION = "v1"


def clean_count_conversions(db: Session) -> int:
    """清理存量计数类商品 conversions 中多余的 1:1 脏单位（如 包/张/箱/卷 全被写成 1）。

    保留：base_unit、default_unit、所有系数 != 1 的真实换算项、以及该商品历史入库/出库单实际用过的单位。
    避免 AI 识别到不同计数单位（如 1000 张 vs 包）时误判为可 1:1 换算并直接混入库。
    """
    used_units: dict[int, set[str]] = {}
    for pid, u in db.execute(select(Inbound.product_id, Inbound.unit).distinct()).all():
        if pid and u:
            used_units.setdefault(pid, set()).add(u)
    for pid, u in db.execute(select(OutboundLine.product_id, OutboundLine.unit).distinct()).all():
        if pid and u:
            used_units.setdefault(pid, set()).add(u)

    cleaned = 0
    for p in db.execute(select(Product).where(Product.product_type == "stock")).scalars():
        if (p.base_unit or "") in ("克", "g") or (p.category or "") in ("人工", "快递"):
            continue
        conv = dict(p.conversions or {})
        if len(conv) <= 1:
            continue
        keep = {u for u in (p.base_unit, p.default_unit) if u}
        keep |= used_units.get(p.id, set())
        new_conv = {}
        for u, f in conv.items():
            try:
                nf = float(f)
            except (TypeError, ValueError):
                continue
            if nf <= 0:
                continue
            if u in keep or abs(nf - 1.0) > 1e-6:
                new_conv[u] = nf
        if not new_conv and p.base_unit:
            new_conv[p.base_unit] = 1.0
        if new_conv != conv:
            p.conversions = new_conv
            cleaned += 1
    db.flush()
    return cleaned


def _clean_count_conversions_once(maker: sessionmaker, key: str) -> None:
    """按分仓执行一次：清理计数商品多余的 1:1 单位换算项（幂等）。"""
    marker = DATA_DIR / f".clean_count_conv_{_COUNT_CONV_CLEAN_VERSION}_{key or 'default'}"
    if marker.exists():
        return
    db = maker()
    try:
        has_products = db.execute(select(Product.id).limit(1)).first() is not None
        if not has_products:
            return
        n = clean_count_conversions(db)
        db.commit()
        if n:
            print(f"[迁移][{key or 'default'}] 已清理 {n} 个计数商品多余的 1:1 单位换算项")
        try:
            marker.write_text("done\n", encoding="utf-8")
        except OSError:
            pass
    except Exception as e:
        print("[迁移] 清理计数商品换算表失败:", e)
        db.rollback()
    finally:
        db.close()
