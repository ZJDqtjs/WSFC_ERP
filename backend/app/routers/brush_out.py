"""刷单出库：把「放单仓刷单」的聚水潭销售出库单按刷单口径入账，并在推错仓时先回冲。

背景（用户口径）：
    刷单的订单在聚水潭里本应挂在放单仓（brush.BRUSH_WAREHOUSES，如「芳谊放单仓」），
    但偶尔会被推到「自持干货打单仓」这类正常仓 —— 自动出库就把它们当正常订单出了库
    （扣库存、结转商品成本、记销售收入）。发现后要用「刷单出库」按刷单口径重新入账。

判定与处理（每个出库单号单独判定）：
    1) 仓储方本身就是放单仓 → 与「导入聚水潭出库单」完全一致，直接按刷单口径建单
       （见 services.build_order(brush=True)：不扣库存、不耗包材、商品成本 0，
        成本只算 brush_cost + brush_fee）；
    2) 仓储方是别的仓 → 若系统里能查到同单号、还没按刷单口径入账的出库单（自动出库误建的正常单），
       先「回冲」：删除原出库单（主单/明细/库存流水/财务流水一并删除，库存因此自动恢复），
       同时在「盘点记录」里为每个商品留一条回冲明细（数量 0 的留痕流水，备注写明
       单号 / 商品 / 回冲数量 / 原出库单号），最后再按刷单口径建单。
       收入只保留刷单单这一份，原单的收入/成本随删单一起消失。

为什么盘点留痕是 0 数量：
    删除原出库单时，它的库存流出流水被删除，库存数量与 FIFO 成本已经精确回滚；
    若再写一条真实盘盈，库存会被加两次。所以这里只写「留痕」流水（数量/金额都是 0），
    让盘点记录里有据可查，同时不动任何账。
"""
from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from ..auth import get_current_user
from ..brush import BRUSH_WAREHOUSES, DEFAULT_BRUSH_FEE, is_brush_warehouse
from ..database import get_current_key, get_db, get_sessionmaker, get_warehouses
from ..models import Outbound, OutboundLine, Product, StockMovement, User
from ..services import (
    _deduction_plan,
    compute_express_fee,
    create_outbound,
    deduction_net_weight_kg,
    express_carrier_cfg,
    line_weight_kg,
    load_express_config,
    purge_outbounds,
    unit_to_base,
    warehouse_tokens,
)
from .imports import (
    ConfirmOutIn,
    _confirm_orders,
    _log_manual_jst_import,
    parse_jushuitan_draft,
    parse_wh_choices,
)

router = APIRouter(prefix="/api/brush-out", tags=["brush-out"])


def _brush_warehouse() -> str:
    """刷单出库统一入账用的放单仓名（brush.BRUSH_WAREHOUSES 的第一个）。"""
    if not BRUSH_WAREHOUSES:
        raise HTTPException(500, "没有配置放单仓（backend/app/brush.py 的 BRUSH_WAREHOUSES）")
    return BRUSH_WAREHOUSES[0]


def _find_existing(db: Session, doc_no: str) -> list[Outbound]:
    """找出该聚水潭出库单号在系统里已经建过的出库单（自动出库误建的正常单）。

    出库单没有单独存聚水潭单号，只能按备注匹配：导入时备注固定写成
    「聚水潭导入 单{出库单号} 快递…」，故按 "单{no} " / "单{no}（" 精确到编号边界。
    已是刷单口径（brush_cost / brush_fee 非 0）的单不再算需要回冲。
    """
    no = str(doc_no or "").strip()
    if not no:
        return []
    rows = db.execute(
        select(Outbound)
        .options(selectinload(Outbound.lines))
        .where(
            Outbound.is_return.is_(False),
            or_(
                Outbound.remark.like(f"%单{no} %"),
                Outbound.remark.like(f"%单{no}（"),
            ),
        )
        .order_by(Outbound.id)
    ).scalars()
    return [
        o for o in rows
        if not (float(o.brush_cost or 0) or float(o.brush_fee or 0))
    ]


def _return_codes(db: Session, ids: list[int]) -> list[str]:
    """这些出库单下面挂着的退货单号（有退货单就不能直接删原单，否则库存会重复计）。"""
    if not ids:
        return []
    return [c for c in db.execute(
        select(Outbound.code).where(Outbound.return_of_id.in_(ids))
    ).scalars() if c]


def _revert_summary(o: Outbound) -> dict:
    """回冲预览用：原出库单的可读摘要（单号/金额/商品明细）。"""
    lines = []
    for l in o.lines:
        if l.line_type != "sale":
            continue
        p = l.product
        unit = (p.default_unit or p.base_unit) if p else l.unit
        conv = (p.conversions or {}) if p else {}
        f = conv.get(unit, 1) or 1
        lines.append({
            "product_id": l.product_id,
            "product_name": p.name if p else "",
            "unit": unit,
            "quantity": round((l.quantity_base or 0) / f, 4),
            "cogs": round(l.cogs or 0, 2),
        })
    return {
        "id": o.id,
        "code": o.code,
        "date": o.date,
        "total_amount": round(o.total_amount or 0, 2),
        "total_cogs": round(o.total_cogs or 0, 2),
        "lines": lines,
    }


def _revert_marks_snapshot(orig: Outbound) -> list[dict]:
    """删单前把「要留痕的商品明细」快照下来（删单后明细行就没了）。"""
    out = []
    for l in orig.lines:
        if l.line_type != "sale":
            continue
        p = l.product
        if not p:
            continue
        du = p.default_unit or p.base_unit
        f = (p.conversions or {}).get(du, 1) or 1
        out.append({
            "product_id": p.id,
            "product_name": p.name,
            "unit": du,
            "quantity": round((l.quantity_base or 0) / f, 4),
            "code": orig.code,
        })
    return out


def _write_revert_marks(db: Session, marks: list[dict], doc_no: str, operator: str, today: str) -> int:
    """在「盘点记录」里为原出库单的每个销售商品留一条回冲明细（数量/金额都为 0 的留痕）。

    每个商品单独成组（盘点记录按 ref_id 分组、每组只展示一个商品），返回写入条数。
    """
    for mk in marks:
        m = StockMovement(
            product_id=mk["product_id"],
            move_type="adjust",
            quantity_base=0.0,   # 留痕，不改库存（删单已回滚）
            amount=0.0,
            ref_type="manual",
            date=today,
            operator=operator,
            remark=(
                f"盘点调整：刷单出库回冲 · 单{doc_no} · {mk['product_name']} "
                f"{mk['quantity']:g}{mk['unit']}（原出库单 {mk['code']} 已删除，库存随删单回滚）"
            )[:255],
        )
        db.add(m)
        db.flush()      # 取 id 做分组
        m.ref_id = m.id
    return len(marks)


@router.post("/preview")
def preview_brush_out(
    file: UploadFile,
    wh_choices: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """解析聚水潭销售出库单 → 刷单草稿。

    - 商品按文件里**原始仓储方**匹配（这样误推成「自持干货打单仓」的单也能找到对应商品）；
    - 草稿的 warehouse 统一改写成放单仓，确认时 create_outbound 才会走刷单口径
      （不扣库存、成本 = 刷单成本 + 快递+包装固定费）；
    - 仓储方不是放单仓、且系统里已有同单号出库单的，列入 revert（确认时先回冲）；
    - 商品在本仓**已停用或没建档**时不再按本仓出库：去别的分仓找「已启用」的同名商品，
      这单就建到那个仓（利润记那个仓）。wh_choices 是用户上次预览里选好的「商品名 → 仓」。
    """
    (drafts, failed, skip, unmapped, unmapped_list,
     unmatched_multi, meta) = parse_jushuitan_draft(
        file, db, user, block_inactive=True, wh_choices=parse_wh_choices(wh_choices))
    target = _brush_warehouse()

    revert: list[dict] = []
    origin: dict[str, str] = {}
    seen_docs: set[str] = set()
    fee_docs: set[str] = set()
    fee_default = round(float(DEFAULT_BRUSH_FEE), 2)
    for d in drafts:
        origin[d.doc_no] = d.warehouse or ""
        # 仓储方本身就是放单仓 → 正常刷单流程，不需要回冲；拆单后同号多张，只查一次
        if not is_brush_warehouse(d.warehouse) and d.doc_no not in seen_docs:
            seen_docs.add(d.doc_no)
            for r in _find_existing_any(db, d.doc_no):
                revert.append({**r, "doc_no": d.doc_no})
        d.warehouse = target          # 统一按放单仓入账（刷单口径）
        # 拆单后同一张聚水潭单会出多张刷单单：固定费只预填在第一张上，避免重复计
        d.brush_fee_auto = 0.0 if d.doc_no in fee_docs else fee_default
        fee_docs.add(d.doc_no)

    return {
        "orders": [d.model_dump() for d in drafts],
        "skip": skip, "failed": failed, "failed_count": len(failed),
        "notices": [f for f in failed if f.get("level") == "warn"],
        "unmapped_codes": sorted(unmapped),
        "unmapped": unmapped_list,
        "unmatched_multi": unmatched_multi,
        # 放单仓名单与默认固定费（前端复用聚水潭的逐单刷单结算表）
        "brush_warehouses": sorted({target}),
        "brush_warehouse_names": list(BRUSH_WAREHOUSES),
        "brush_default_fee": fee_default,
        # 需要先回冲的已入账出库单（仓储方推错仓时才会有）
        "revert": revert,
        "origin_warehouse": origin,
        # 跨仓：需要选仓的商品（候选仓只含启用的）/ 被拦下的单 / 分仓清单
        **meta,
    }


def _warehouse_keys(cur: str) -> list[str]:
    """全部分仓 key（当前仓排第一）：回冲要在所有仓里找原单（自动出库可能在任意仓建过）。"""
    out = [cur]
    for w in get_warehouses():
        k = str(w.get("key") or "")
        if k and k not in out:
            out.append(k)
    return out


def _wh_label(key: str) -> str:
    for w in get_warehouses():
        if w.get("key") == key:
            return w.get("name") or key
    return key


def _find_existing_any(db: Session, doc_no: str) -> list[dict]:
    """所有分仓里「同单号、还没按刷单口径入账」的出库单（预览用，带仓名与退货单提示）。"""
    cur = get_current_key()
    out: list[dict] = []
    for key in _warehouse_keys(cur):
        s = db if key == cur else get_sessionmaker(key)()
        try:
            rows = _find_existing(s, doc_no)
            if not rows:
                continue
            rets = _return_codes(s, [o.id for o in rows])
            for o in rows:
                out.append({**_revert_summary(o), "wh_key": key, "wh_name": _wh_label(key),
                            "has_return": bool(rets)})
        finally:
            if s is not db:
                s.close()
    return out


@router.post("/confirm")
def confirm_brush_out(
    data: ConfirmOutIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """确认刷单出库：先把误建的原出库单回冲（删单 + 盘点留痕），再按刷单口径建单。

    原单可能建在任何分仓（自动出库误识别时按本仓商品出的库），所以回冲在**所有分仓**里找；
    单据本身按草稿的 warehouse_key 落库 —— 商品在本仓停用/未建档、用的是别的仓启用商品的，
    这单就建在那个仓（收入与利润记那边）。
    """
    target = _brush_warehouse()
    if not data.orders:
        raise HTTPException(400, "没有可出库的单据")

    cur = get_current_key()
    today = datetime.now().strftime("%Y-%m-%d")
    keys = _warehouse_keys(cur)
    aux: dict[str, Session] = {}
    owned: list[Session] = []

    def _sess(key: str) -> Session:
        if key == cur:
            return db
        if key not in aux:
            aux[key] = get_sessionmaker(key)()
            owned.append(aux[key])
        return aux[key]

    purge_by_wh: dict[str, list[int]] = {}
    plans: list[tuple[str, str, list[dict]]] = []   # (仓key, 出库单号, 留痕快照)
    revert_done: list[dict] = []
    notes: list[str] = []
    try:
        seen: set[tuple[str, int]] = set()
        for o in data.orders:
            for key in keys:
                for old in _find_existing(_sess(key), o.doc_no):
                    if (key, old.id) in seen:
                        continue
                    seen.add((key, old.id))
                    purge_by_wh.setdefault(key, []).append(old.id)
                    plans.append((key, o.doc_no, _revert_marks_snapshot(old)))
                    revert_done.append({**_revert_summary(old), "doc_no": o.doc_no,
                                        "wh_key": key, "wh_name": _wh_label(key)})
        # 1) 回冲：删除原出库单（库存流水/财务/其他收支/代发账单随之删除，库存精确回滚）
        for key, ids in purge_by_wh.items():
            s = _sess(key)
            rets = _return_codes(s, ids)
            if rets:
                raise HTTPException(
                    400,
                    f"原出库单还挂着退货单（{('、'.join(rets))}，{_wh_label(key)}），"
                    f"请先在出库记录里删掉这些退货单，再做刷单出库",
                )
            deleted, missing, _affected = purge_outbounds(s, ids)
            s.flush()
            # 2) 盘点记录里留回冲明细（数量 0，不改账，只做可追溯的痕迹）
            for wk, doc_no, marks in plans:
                if wk == key:
                    _write_revert_marks(s, marks, doc_no, user.name, today)
            # 回冲先单独提交：一是删单后 session 里的旧对象不影响随后重建（避免 id 复用撞 identity map），
            # 二是万一随后建单失败，回冲也已生效，重跑本流程即可（此时不再有 revert）。
            s.commit()
            label = "" if key == cur else f"{_wh_label(key)}："
            notes.append(label + (f"回冲 {deleted} 单" if deleted == len(ids)
                                  else f"回冲 {deleted} 单（{len(ids) - deleted} 单已不存在）"))
    finally:
        for s in owned:
            try:
                s.close()
            except Exception:  # noqa: BLE001 - 关连接失败不影响结果
                pass
    revert_note = "；".join(notes)

    # 3) 按刷单口径建单：仓储方强制为放单仓，固定费没传就按默认值
    fee_docs: set[str] = set()
    for o in data.orders:
        o.warehouse = target
        if o.brush_fee is None:
            # 一张聚水潭单拆成多张时，固定费只给第一张（其余 0），避免同一单重复计
            o.brush_fee = 0.0 if o.doc_no in fee_docs else round(float(DEFAULT_BRUSH_FEE), 2)
        fee_docs.add(o.doc_no)

    res = _confirm_orders(db, user, data.orders, current_key=cur, strict_active=True)
    note = "由「出库/销售 → 刷单出库」确认"
    other = [w for w in (res.get("by_warehouse") or []) if not w.get("current") and w.get("created")]
    if other:
        note += "，建到别的仓：" + "、".join(f"{w['wh_name']} {w['created']} 单" for w in other)
    if revert_note:
        note += f"，{revert_note}（原单库存已回滚，盘点记录已留回冲明细）"
    _log_manual_jst_import((data.source or "").strip(), res, orders=data.orders, note=note)

    res["revert"] = revert_done
    if revert_note:
        res["revert_note"] = revert_note
    return res


# ==================== 手动刷单出库（按商品 / 日期 / 单数 / 每单件数 / 仓储方） ====================

class ManualBrushPreviewIn(BaseModel):
    product_id: int
    date: str
    order_count: int = 1
    qty_per_order: float = 1.0
    warehouse_party: str = ""


class ManualRevertTarget(BaseModel):
    wh_key: str
    outbound_id: int


class ManualBrushConfirmIn(BaseModel):
    product_id: int
    date: str
    order_count: int = 1
    qty_per_order: float = 1.0
    unit_price: float = 0.0
    unit_brush_cost: float = 0.0
    per_order_express_fee: float | None = None
    warehouse_party: str = ""
    revert_targets: list[ManualRevertTarget] = []
    remark: str = ""


def _is_pop_party(name: str | None) -> bool:
    s = str(name or "").strip().lower()
    return "沛沛佳pop" in s or s == "pop"


def _calc_per_order_express(db: Session, p: Product, unit: str, qty_per_order: float) -> dict:
    """按 1 单的件数推导净重(kg)并调用系统快递费规则计算每单快递费。"""
    qty_base = unit_to_base(p, unit, qty_per_order)
    deds, _ = _deduction_plan(db, p, qty_base)
    net_kg = 0.0
    carrier_hint = (getattr(p, "express_carrier", "") or "").strip()
    if deds:
        for sp, ded_qty in deds:
            kg = deduction_net_weight_kg(sp, ded_qty)
            if kg <= 0:
                kg = line_weight_kg(sp, ded_qty)
            net_kg += kg
            if not carrier_hint:
                carrier_hint = (getattr(sp, "express_carrier", "") or "").strip()
    if net_kg <= 0:
        net_kg = line_weight_kg(p, qty_base)
    net_kg = round(net_kg, 4)
    cfg = load_express_config()
    carrier_cfg = express_carrier_cfg(cfg, carrier_hint or None)
    fee = compute_express_fee(net_kg, cfg, carrier_hint or None) if net_kg > 0 else 0.0
    return {
        "per_order_weight_kg": net_kg,
        "carrier_name": carrier_cfg.get("name") or "默认快递",
        "per_order_express_fee": round(fee, 2),
    }


def _line_matches_product(line: OutboundLine, target_name: str, target_spec: str) -> bool:
    """规格匹配：同名商品或同规格即视为命中（跨分仓时 product_id 不同，按名称/规格对齐）。"""
    lp = line.product
    if not lp:
        return False
    lname = (lp.name or "").strip()
    lspec = (line.spec or lp.spec or "").strip()
    if target_name and lname == target_name:
        return True
    if target_spec and lspec and lspec == target_spec and (not target_name or target_name in lname or lname in target_name):
        return True
    return False


def _find_manual_candidates(
    db: Session,
    p: Product,
    date: str,
    warehouse_party: str,
    qty_per_order: float,
) -> list[dict]:
    """按刷单日期 + 商品规格 + 仓储方查出可回冲的原出库单（跨所有分仓）。"""
    party = str(warehouse_party or "").strip()
    if not party or is_brush_warehouse(party):
        return []
    is_pop = _is_pop_party(party)
    target_name = (p.name or "").strip()
    target_spec = (p.spec or "").strip()
    cur = get_current_key()
    all_wh = get_warehouses()
    # 如果所选仓储方正好匹配某个 ERP 分仓名，优先只查该分仓；否则在所有分仓里按条件检索
    matched_wh_keys = [
        str(w.get("key") or "") for w in all_wh
        if w.get("key") and (str(w.get("name") or "").strip() == party or str(w.get("key") or "").strip() == party)
    ]
    search_keys = matched_wh_keys if (not is_pop and matched_wh_keys) else _warehouse_keys(cur)

    out: list[dict] = []
    for key in search_keys:
        s = db if key == cur else get_sessionmaker(key)()
        try:
            rows = s.execute(
                select(Outbound)
                .options(selectinload(Outbound.lines).selectinload(OutboundLine.product))
                .where(
                    Outbound.date == date,
                    Outbound.is_return.is_(False),
                )
                .order_by(Outbound.id)
            ).scalars().all()
            if not rows:
                continue
            cand_objs: list[tuple[Outbound, float, str]] = []
            for o in rows:
                if float(o.brush_cost or 0) or float(o.brush_fee or 0):
                    continue
                cust = (o.customer or "").strip()
                rem = (o.remark or "").strip()
                is_order_pop = ("沛沛佳pop" in cust.lower()) or ("京东pop" in rem.lower()) or ("沛沛佳pop" in rem.lower())
                if is_pop and not is_order_pop:
                    continue
                if not is_pop and is_order_pop:
                    continue
                hit_qty = 0.0
                hit_unit = ""
                matched_party = bool(matched_wh_keys)
                for ln in o.lines:
                    if ln.line_type != "sale":
                        continue
                    if _line_matches_product(ln, target_name, target_spec):
                        hit_qty += float(ln.quantity or 0)
                        if not hit_unit:
                            hit_unit = ln.unit or (ln.product.default_unit if ln.product else "") or ""
                        if not is_pop and not matched_party:
                            lp_party = getattr(ln.product, "warehouse_party", "") or ""
                            if not lp_party or party in warehouse_tokens(lp_party) or party in cust or party in rem:
                                matched_party = True
                if hit_qty <= 0:
                    continue
                if not is_pop and not matched_party and party not in cust and party not in rem:
                    # 仍允许兜底命中同日期同规格订单，但排在后面（用标记区分）
                    pass
                cand_objs.append((o, hit_qty, hit_unit))

            if not cand_objs:
                continue
            rets = set(_return_codes_map(s, [o.id for o, _, _ in cand_objs]))
            for o, hit_qty, hit_unit in cand_objs:
                exact_qty = abs(hit_qty - float(qty_per_order or 0)) < 1e-6
                out.append({
                    "outbound_id": o.id,
                    "code": o.code,
                    "wh_key": key,
                    "wh_name": _wh_label(key),
                    "date": o.date,
                    "customer": o.customer or "",
                    "qty": round(hit_qty, 4),
                    "unit": hit_unit,
                    "total_amount": round(o.total_amount or 0, 2),
                    "total_cogs": round(o.total_cogs or 0, 2),
                    "remark": o.remark or "",
                    "has_return": o.id in rets,
                    "exact_qty": exact_qty,
                })
        finally:
            if s is not db:
                s.close()

    # 优先排：无退货 > 每单件数精确匹配 > 单号顺序
    out.sort(key=lambda x: (1 if x["has_return"] else 0, 0 if x["exact_qty"] else 1, x["outbound_id"]))
    return out


def _return_codes_map(db: Session, ids: list[int]) -> set[int]:
    """返回挂有退货单的原出库单 id 集合。"""
    if not ids:
        return set()
    return {
        int(rid) for rid in db.execute(
            select(Outbound.return_of_id).where(Outbound.return_of_id.in_(ids))
        ).scalars() if rid
    }


@router.get("/manual/options")
def manual_brush_options(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """手动刷单表单的仓储方下拉选项（芳谊放单仓 / 沛沛佳pop / 各分仓与商品仓储方）。"""
    seen: list[str] = []
    def _add(v: str):
        s = str(v or "").strip()
        if s and s not in seen:
            seen.append(s)

    for bw in BRUSH_WAREHOUSES:
        _add(bw)
    _add("沛沛佳pop")
    for w in get_warehouses():
        _add(w.get("name") or "")
    for wp in db.execute(select(Product.warehouse_party).where(Product.warehouse_party != "")).scalars():
        for tok in warehouse_tokens(wp):
            _add(tok)
    return {
        "warehouses": seen,
        "brush_warehouses": list(BRUSH_WAREHOUSES),
        "default_brush_fee": round(float(DEFAULT_BRUSH_FEE), 2),
    }


@router.post("/manual/preview")
def preview_manual_brush(
    data: ManualBrushPreviewIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """手动刷单实时试算：按每单件数算单重与快递费，并查出刷单日期当天可回冲的原出库单。"""
    p = db.get(Product, data.product_id)
    if not p:
        raise HTTPException(404, "商品不存在")
    order_count = max(1, int(data.order_count or 1))
    qty_per_order = float(data.qty_per_order or 0)
    if qty_per_order <= 0:
        raise HTTPException(400, "每单件数必须大于 0")
    unit = p.default_unit or p.base_unit or "件"
    exp = _calc_per_order_express(db, p, unit, qty_per_order)
    party = (data.warehouse_party or "").strip() or _brush_warehouse()
    mode = "direct" if is_brush_warehouse(party) else ("pop" if _is_pop_party(party) else "other")
    candidates = _find_manual_candidates(db, p, (data.date or "").strip(), party, qty_per_order) if data.date else []
    recommended = [
        {"wh_key": c["wh_key"], "outbound_id": c["outbound_id"]}
        for c in candidates if not c["has_return"]
    ][:order_count]
    ref_factor = float((p.conversions or {}).get(unit) or 1.0) or 1.0
    default_price = round(float(p.sale_price or 0) * ref_factor, 4)
    return {
        "product_id": p.id,
        "product_name": p.name,
        "unit": unit,
        "spec": (p.spec or "").strip(),
        "default_price": default_price,
        "mode": mode,
        "warehouse_party": party,
        **exp,
        "total_express_fee": round(exp["per_order_express_fee"] * order_count, 2),
        "candidates": candidates,
        "recommended": recommended,
    }


@router.post("/manual/confirm")
def confirm_manual_brush(
    data: ManualBrushConfirmIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """确认手动刷单出库：
    - 芳谊放单仓：直接按刷单口径建单结算；
    - 沛沛佳pop / 其他仓库：先回冲选中的原出库单（删单恢复库存并扣减原货款 + 盘点留痕），再按刷单口径建单。
    """
    p = db.get(Product, data.product_id)
    if not p:
        raise HTTPException(404, "商品不存在")
    date = (data.date or "").strip()
    if not date:
        raise HTTPException(400, "请选择刷单日期")
    order_count = int(data.order_count or 0)
    if order_count < 1 or order_count > 500:
        raise HTTPException(400, "单数需在 1 ~ 500 之间")
    qty_per_order = float(data.qty_per_order or 0)
    if qty_per_order <= 0:
        raise HTTPException(400, "每单件数必须大于 0")
    unit_price = float(data.unit_price or 0)
    unit_brush_cost = float(data.unit_brush_cost or 0)
    if unit_price < 0 or unit_brush_cost < 0:
        raise HTTPException(400, "结算价与刷单成本不能为负数")

    unit = p.default_unit or p.base_unit or "件"
    exp = _calc_per_order_express(db, p, unit, qty_per_order)
    per_exp = (
        round(float(data.per_order_express_fee), 2)
        if data.per_order_express_fee is not None
        else exp["per_order_express_fee"]
    )
    if per_exp < 0:
        raise HTTPException(400, "每单快递费不能为负数")

    party = (data.warehouse_party or "").strip() or _brush_warehouse()
    target = _brush_warehouse()
    cur = get_current_key()
    today = datetime.now().strftime("%Y-%m-%d")

    # 1) 非放单仓：回冲选中的原出库单（删单恢复库存并冲减原货款 + 盘点留痕）
    revert_done: list[dict] = []
    notes: list[str] = []
    if not is_brush_warehouse(party) and data.revert_targets:
        purge_by_wh: dict[str, list[int]] = {}
        seen_pair: set[tuple[str, int]] = set()
        for rt in data.revert_targets:
            k = (rt.wh_key or cur).strip()
            oid = int(rt.outbound_id)
            if (k, oid) in seen_pair:
                continue
            seen_pair.add((k, oid))
            purge_by_wh.setdefault(k, []).append(oid)

        aux: dict[str, Session] = {}
        owned: list[Session] = []
        def _sess(key: str) -> Session:
            if key == cur:
                return db
            if key not in aux:
                aux[key] = get_sessionmaker(key)()
                owned.append(aux[key])
            return aux[key]

        try:
            for key, ids in purge_by_wh.items():
                s = _sess(key)
                rets = _return_codes(s, ids)
                if rets:
                    raise HTTPException(
                        400,
                        f"原出库单还挂着退货单（{'、'.join(rets)}，{_wh_label(key)}），请先删掉退货单再回冲",
                    )
                origs = s.execute(
                    select(Outbound)
                    .options(selectinload(Outbound.lines).selectinload(OutboundLine.product))
                    .where(Outbound.id.in_(ids))
                ).scalars().all()
                plans = [(o.code, _revert_marks_snapshot(o)) for o in origs]
                for o in origs:
                    revert_done.append({**_revert_summary(o), "wh_key": key, "wh_name": _wh_label(key)})
                deleted, _missing, _affected = purge_outbounds(s, ids)
                s.flush()
                for code, marks in plans:
                    _write_revert_marks(s, marks, f"手动刷单-{party}-{code}", user.name, today)
                s.commit()
                label = "" if key == cur else f"{_wh_label(key)}："
                notes.append(f"{label}回冲 {deleted} 单")
        finally:
            for s in owned:
                try:
                    s.close()
                except Exception:  # noqa: BLE001
                    pass
    revert_note = "；".join(notes)

    # 2) 按刷单口径建单（每单一条 Outbound，同批次共享 import_group 方便汇总与管理）
    batch_group = f"brush_manual_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    per_brush_cost = round(unit_brush_cost * qty_per_order, 2)
    extra_rmk = (data.remark or "").strip()
    base_rmk = f"手动刷单（{party}）" + (f" · {revert_note}" if revert_note else "") + (f" · {extra_rmk}" if extra_rmk else "")
    created_codes: list[str] = []
    for idx in range(order_count):
        rmk = base_rmk if order_count == 1 else f"{base_rmk} [{idx + 1}/{order_count}]"
        rec, _warns = create_outbound(
            db,
            {
                "customer": party,
                "warehouse": target,
                "date": date,
                "operator": user.name,
                "remark": rmk[:250],
                "brush_cost": per_brush_cost,
                "brush_fee": per_exp,
                "lines": [{
                    "product_id": p.id,
                    "unit": unit,
                    "quantity": qty_per_order,
                    "price": unit_price,
                    "spec": (p.spec or "").strip(),
                }],
            },
            operator=user.name,
            import_group=batch_group,
        )
        created_codes.append(rec.code)
    db.commit()

    total_qty = round(order_count * qty_per_order, 4)
    total_revenue = round(unit_price * total_qty, 2)
    total_express = round(per_exp * order_count, 2)
    total_brush_cost = round(per_brush_cost * order_count, 2)
    net_profit = round(total_revenue - total_express - total_brush_cost, 2)
    return {
        "ok": True,
        "created": len(created_codes),
        "codes": created_codes,
        "import_group": batch_group,
        "revert": revert_done,
        "revert_note": revert_note,
        "total_qty": total_qty,
        "total_revenue": total_revenue,
        "total_express": total_express,
        "total_brush_cost": total_brush_cost,
        "net_profit": net_profit,
    }
