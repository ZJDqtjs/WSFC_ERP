from collections import defaultdict
from datetime import date, datetime, timedelta
import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..auth import get_current_user
from ..database import get_db
from ..models import Product, StockMovement, User
from ..services import _fifo_replay, fmt_qty, product_category_map, recompute_product, search_hit, split_search_keywords

router = APIRouter(prefix="/api", tags=["inventory"])


ADJUST_REASON_LABELS = {
    "real_loss": "真实损耗/报废",
    "book_correction": "账务纠错/漏入库",
    "fresh_daily": "鲜货日清盘点",
    "": "历史未分类",
}


class AdjustIn(BaseModel):
    product_id: int
    quantity: str = ""  # 相对调整量：形如 +100 / -100（留空=不调整），按展示单位计
    unit: str = ""      # 调整单位（默认取商品展示/默认单位）
    avg_cost_adj: str = ""  # 平均成本相对调整：形如 +2 / -1（留空=不调整），按展示单位单价计（如 元/斤），在现有均价基础上升降
    unit_cost_adj: str = ""  # 成本单价(参考成本)相对调整：形如 +2 / -1（留空=不调整），按展示单位单价计，在现有成本单价基础上升降
    adjust_reason: str = ""  # 盘点原因分类：real_loss / book_correction / fresh_daily（空时按盘盈=book_correction、盘亏=real_loss 兜底）
    remark: str = ""
    operator: str = ""
    date: str


def _parse_rel(s: str, what: str) -> float:
    """解析相对调整串，要求形如 +100 / -1.5，返回数值；空串返回 None。"""
    s = (s or "").strip()
    if not s:
        return None
    if not re.match(r"^[+-]\d+(\.\d+)?$", s):
        raise HTTPException(400, f"{what}必须以 + 或 - 开头（如 +2 增加 / -1 减少），不允许直接填裸数字；留空则不调整")
    v = float(s)
    if v == 0:
        raise HTTPException(400, f"{what}不能为 0（需要不调整请留空）")
    return v


# 明细表分页参数。以前这里写死 limit(500)，而 wh01 近 30 天有 1.9 万条、aosidi 1.3 万条流水，
# 等于 96% 的流水静默看不到（越早的日期越缺，且没有任何提示），所以改成显式分页。
MV_DEFAULT_PAGE = 100
MV_MAX_PAGE = 1000
# 单次最多从库里取多少条来处理（极端区间兜底，防止把内存吃光）；触顶会在响应里标 truncated。
# 从 20 万降到 6 万：wh01 已有 42 万条流水，移动端「库存流水」页不传日期时整表扫 20 万条
# 会吃掉几百 MB 内存并把 1.6G 小机器拖进 swap（2026-12-20 整站 504/499 的直接元凶）。
MV_FETCH_CAP = 60_000
# 日期保护：
# 不传日期默认只看最近 MV_DEFAULT_DAYS 天；区间超过 MV_MAX_DAYS 天时自动收紧到最近这么多天。
# 默认 7 天而不是 30 天：wh01 近 30 天有 18 万条流水，7 天约 4 万条，正好落在 MV_FETCH_CAP 内。
MV_DEFAULT_DAYS = 7
MV_MAX_DAYS = 62
MV_SORT_KEYS = ("date", "product_name", "move_type", "quantity_base", "amount", "operator")


def _mv_merge_out(rows: list[dict]) -> list[dict]:
    """出库行按「同一天 + 同一商品 + 同一每单扣减量」合并成一行。

    出库是按单逐笔记账的（一个订单一行），同一商品同一规格一天可能几十行，
    不合并的话一页 100 条连一天都看不完；按天合并后，与入库/盘点等按日展示口径保持统一。
    合并后把涉及的单号（CK…）收在 remark 里。
    非出库行（入库 / 盘点 / 工作量 / 包装消耗…）原样保留。
    """
    groups: dict[tuple, dict] = {}
    rest: list[dict] = []
    for m in rows:
        if m["move_type"] != "out":
            rest.append(m)
            continue
        v = m["quantity_display"] if m["quantity_display"] is not None else m["quantity_base"]
        key = (m["date"], m["product_id"], m["product_name"], m["unit"] or "", v)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "date": m["date"],
                "product_id": m["product_id"], "product_name": m["product_name"],
                "unit": m["unit"] or "", "per": v, "count": 0, "total": 0.0,
                "amount": 0.0, "operators": set(), "codes": [],
            }
        g["count"] += 1
        g["total"] += v
        g["amount"] += m["amount"] or 0.0
        if m["operator"]:
            g["operators"].add(m["operator"])
        hit = re.search(r"(CK\S+)", m["remark"] or "")
        if hit and hit.group(1) not in g["codes"]:
            g["codes"].append(hit.group(1))

    merged = []
    for g in groups.values():
        merged.append(
            {
                "date": g["date"],
                "_date_sort": g["date"],
                "product_id": g["product_id"],
                "product_name": g["product_name"],
                "move_type": "out",
                "quantity_display": g["per"],
                "unit": g["unit"],
                "quantity_base": g["total"],
                "amount": round(g["amount"], 4),
                "operator": "、".join(sorted(g["operators"])),
                "remark": "、".join(g["codes"]),
                "_merged": {
                    "count": g["count"], "per": g["per"], "total": g["total"],
                    "unit": g["unit"], "days": 1,
                    "codes": g["codes"], "more": 0,
                },
            }
        )
    return rest + merged


def _mv_search_text(r: dict) -> str:
    """一行的可搜索文本（与前端原来的关键字筛选口径一致，另补上单位、类型与合并行单号）。"""
    parts = [r.get("date"), r.get("product_name"), r.get("remark"), r.get("operator"),
             r.get("unit"), r.get("move_type")]
    mg = r.get("_merged")
    if mg:
        parts.extend(mg.get("codes") or [])
    return " ".join(str(x or "") for x in parts).lower()


def _mv_sort_val(r: dict, key: str):
    """排序取值，与表格里显示的值一致。

    注意：合并行的 date 是「起 ~ 止」字符串，排序用最早的那天（_date_sort）。
    文本列按码位排序（不再是浏览器 localeCompare 的中文拼音序），只影响中文商品名的先后。
    """
    if key == "date":
        return r.get("_date_sort") or r.get("date") or ""
    if key in ("quantity_base", "amount"):
        return float(r.get(key) or 0.0)
    return str(r.get(key) or "")


@router.get("/movements")
def list_movements(
    product_id: int = 0,
    date_from: str = "",
    date_to: str = "",
    keyword: str = "",
    merge_out: bool = True,
    sort: str = "date",
    dir: str = "desc",
    limit: int = MV_DEFAULT_PAGE,
    offset: int = 0,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """库存流水明细（分页，全量可翻）。

    「合并出库 → 关键字筛选 → 排序 → 切片」全部在后端做，返回 total 供前端翻页。
    这三件事必须和分页绑在一起：只在当前页合并的话，「合计出库 N 单」会随翻页变化；
    只在当前页排序的话，翻到第 2 页就又不是全局有序了。
    """
    limit = max(1, min(int(limit or MV_DEFAULT_PAGE), MV_MAX_PAGE))
    offset = max(0, int(offset or 0))
    if sort not in MV_SORT_KEYS:
        sort = "date"

    # 日期兜底：空日期 = 最近 MV_DEFAULT_DAYS 天；区间过大收紧到最近 MV_MAX_DAYS 天
    try:
        end = date.fromisoformat(date_to) if date_to else date.today()
        start = date.fromisoformat(date_from) if date_from else end - timedelta(days=MV_DEFAULT_DAYS - 1)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    if start > end:
        start = end
    if (end - start).days + 1 > MV_MAX_DAYS:
        start = end - timedelta(days=MV_MAX_DAYS - 1)

    # 遍历使用 m.product，selectinload 预载避免每行一条懒加载查询。
    # 排序按「日期倒序、同一天 id 倒序」→ 正好顺着 ix_stock_movements_date 索引倒扫，
    # 触到 MV_FETCH_CAP 时留下的也是最新的流水（先按 id 倒序会退化成整表 SCAN，单日也要 3 秒）。
    q = (
        select(StockMovement)
        .options(selectinload(StockMovement.product))
        .where(StockMovement.date >= start.isoformat(), StockMovement.date <= end.isoformat())
        .order_by(StockMovement.date.desc(), StockMovement.id.desc())
        .limit(MV_FETCH_CAP)
    )
    if product_id:
        q = q.where(StockMovement.product_id == product_id)

    rows = []
    for m in db.execute(q).scalars():
        p = m.product
        # 订单商品自带的按单人工打包工作量：统计与流水名均按「关联结算名+打包」、单位「单」展示
        is_order_work = bool(p and p.product_type == "order" and m.move_type == "work")
        if is_order_work:
            disp_name = p.name if (p.name or "").endswith("打包") else f"{p.name}打包"
            du, f = "单", 1.0
        else:
            disp_name = p.name if p else ""
            # 默认展示/出库单位下的数量，供表格与柱状图直接展示（如 公斤/个）
            du = (p.default_unit or p.base_unit) if p else ""
            f = ((p.conversions or {}).get(du, 1) or 1) if p else 1
        rows.append(
            {
                "id": m.id,
                "product_id": m.product_id,
                "product_name": disp_name,
                "move_type": m.move_type,
                "ref_type": m.ref_type,   # transfer = 分仓转移，前端据此显示「转移」而不是「盘点」
                "quantity_base": m.quantity_base,
                "unit": du,
                "quantity_display": round(m.quantity_base / f, 4),
                "amount": m.amount,
                "date": m.date,
                "operator": m.operator,
                "remark": m.remark,
            }
        )

    truncated = len(rows) >= MV_FETCH_CAP
    if merge_out:
        rows = _mv_merge_out(rows)
    kws = split_search_keywords(keyword)
    if kws:
        cat_map = product_category_map(db)
        rows = [r for r in rows if search_hit(_mv_search_text(r), kws, cat_map.get(r.get("product_id"), ""))]
    rows.sort(key=lambda r: _mv_sort_val(r, sort), reverse=(dir != "asc"))
    total = len(rows)

    page = rows[offset:offset + limit]
    for r in page:
        r.pop("_date_sort", None)
        mg = r.get("_merged")
        if mg and len(mg["codes"]) > 12:  # 单号只回前 12 个，其余用 more 记数量
            mg["more"] = len(mg["codes"]) - 12
            mg["codes"] = mg["codes"][:12]

    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "merged": bool(merge_out),
        "keyword": keyword or "",
        "sort": sort,
        "dir": "asc" if dir == "asc" else "desc",
        "truncated": truncated,
        # 实际生效的日期区间（没传日期 / 区间过大时会自动收紧），前端用来提示用户
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        "rows": page,
    }


# 柱状图口径：只统计真实库存进出。
# work = 人工/快递工作量（quantity_base 是「单」数，不是库存），avg / cost_set / ucost = 成本流水（数量恒为 0）。
CHART_EXCLUDE_TYPES = ("work", "avg", "cost_set", "ucost")

# 基础单位 → 展示单位（含换算系数）：算到同一个展示单位的组合并成一组。
# 重量类统一按「公斤」显示（与商品列表、明细表的口径一致），
# 免得图表上出现 117万克 这种读不出量级的大数；个/瓶等计数单位原样保留。
UNIT_DISPLAY: dict[str, tuple[str, float]] = {
    "克": ("公斤", 1000.0),
    "g": ("公斤", 1000.0),
    "G": ("公斤", 1000.0),
    "公斤": ("公斤", 1.0),
    "千克": ("公斤", 1.0),
    "kg": ("公斤", 1.0),
    "斤": ("公斤", 2.0),  # 兜底：万一有商品的基础单位就是斤（1 斤 = 0.5 公斤）
}

# 单位是「单」的流水一律不算库存量：它记的是单数（人工/打包工作量、快递费、订单商品），
# 不是库存数量。人工工作量已由 move_type 排除，这里再挡掉其它残留：
# 例如 wh01 的「墨西哥葫芦8个」（订单商品）把自己写进了随货包材，每次出库都记一笔 -1 单。
CHART_EXCLUDE_UNITS = ("单",)
CHART_DEFAULT_DAYS = 7   # 与 /movements 的 MV_DEFAULT_DAYS 对齐：不传日期时列表与图表同一区间
CHART_MAX_DAYS = 62


@router.get("/movements/chart")
def movements_chart(
    product_id: int = 0,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """库存变动柱状图数据：按「日期 × 单位」聚合，每个单位一组、各自独立刻度。

    为什么不复用 /movements：
    1. /movements 是明细接口（原来 limit 500），大仓（aosidi 近 30 天 1.3 万条流水）拿它画图
       会静默漏数，越早的日期越不可信；
    2. 各商品基础单位不同（克 / 个 / 瓶 / 公斤…），把 quantity_base 直接相加没有意义
       （曾经的「基础单位」就是这么来的），所以按单位分组返回，由前端每组一张图；
    3. 顺带剔除不是库存量的流水（人工工作量、成本流水、以及单位为「单」的单数流水）。
    """
    end = date.fromisoformat(date_to) if date_to else date.today()
    if date_from:
        start = date.fromisoformat(date_from)
    else:
        start = end - timedelta(days=CHART_DEFAULT_DAYS - 1)
    if start > end:
        start = end
    if (end - start).days + 1 > CHART_MAX_DAYS:
        start = end - timedelta(days=CHART_MAX_DAYS - 1)
    days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]

    q = (
        select(
            StockMovement.date,
            StockMovement.quantity_base,
            StockMovement.amount,
            Product.base_unit,
            Product.default_unit,
            Product.conversions,
        )
        .join(Product, Product.id == StockMovement.product_id, isouter=True)
        .where(
            StockMovement.date >= days[0],
            StockMovement.date <= days[-1],
            StockMovement.move_type.notin_(CHART_EXCLUDE_TYPES),
            # 单数流水不算库存量；coalesce 是为了让「商品已删除」的流水不被误杀
            func.coalesce(Product.base_unit, "").notin_(CHART_EXCLUDE_UNITS),
        )
    )
    if product_id:
        q = q.where(StockMovement.product_id == product_id)

    # 单位 -> 日期 -> [入库量, 出库量]；另记 |金额| 用于排序
    buckets: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    amounts: dict[str, float] = defaultdict(float)
    for d, qty, amount, base_unit, disp_unit, conv in db.execute(q):
        v = qty or 0.0
        if product_id:
            # 单商品：按该商品默认单位展示（如 克 → 公斤），与明细表的口径一致
            unit = disp_unit or base_unit or ""
            v /= (conv or {}).get(unit, 1) or 1
        else:
            # 全部商品：按「展示单位」分组（个 / 瓶…各组之间不可相加；
            # 重量类已统一折算成公斤，所以「克」和「公斤」会并成同一组）
            unit, factor = UNIT_DISPLAY.get(base_unit or "", (base_unit or "未知单位", 1.0))
            v /= factor
        cell = buckets[unit][d]
        if v >= 0:
            cell[0] += v
        else:
            cell[1] -= v
        amounts[unit] += abs(amount or 0.0)

    series = []
    for unit, per_day in buckets.items():
        points, total_in, total_out = [], 0.0, 0.0
        for d in days:
            i_, o_ = per_day.get(d, (0.0, 0.0))
            points.append({"date": d, "in": round(i_, 4), "out": round(o_, 4)})
            total_in += i_
            total_out += o_
        series.append(
            {
                "unit": unit,
                "days": points,
                "total_in": round(total_in, 4),
                "total_out": round(total_out, 4),
                "total_amount": round(amounts[unit], 2),
            }
        )
    # 排序按「流水金额」从大到小：公斤 / 个 / 瓶 的量不能互相比较，金额可以。
    # 前端据此决定谁单独成图、谁排前面。
    series.sort(key=lambda s: (s["total_amount"], s["total_in"] + s["total_out"]), reverse=True)
    return {
        "product_id": product_id,
        "mode": "display" if product_id else "base_unit",
        "date_from": days[0],
        "date_to": days[-1],
        "excluded_types": list(CHART_EXCLUDE_TYPES),
        "excluded_units": list(CHART_EXCLUDE_UNITS),
        "series": series,
    }


@router.post("/adjust")
def adjust_stock(data: AdjustIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """相对盘点调整：
    库存 +100 / -100（按展示单位）、
    平均成本 +2 / -1（元/展示单位，在现有均价基础上升降，影响库存价值与未来出库成本结转）、
    成本单价 +2 / -1（元/展示单位，在现有 unit_cost 基础上升降，仅影响参考成本，不影响库存价值）。
    均使用 +/- 相对当前值调整；留空则不调整。"""
    p = db.get(Product, data.product_id)
    if not p:
        raise HTTPException(404, "商品不存在")
    conv = p.conversions or {}
    du = p.default_unit or p.base_unit
    f_disp = conv.get(du, 1) or 1
    op = user.name  # 操作员固定为当前登录账号（不接受前端指定）
    reason = (data.remark or "").strip()  # 盘点原因（在盘点记录备注栏展示，供追溯）
    adjust_summary = ""

    qty_str = (data.quantity or "").strip()
    avg_str = (data.avg_cost_adj or "").strip()
    uc_str = (data.unit_cost_adj or "").strip()
    if not qty_str and not avg_str and not uc_str:
        return {
            "ok": True, "adjusted": False,
            "stock": p.stock, "display": round(p.stock / f_disp, 4), "unit": du,
            "avg_cost": p.avg_cost, "unit_cost": p.unit_cost,
            "message": "数量与成本均留空，未进行调整",
        }

    movements = []
    delta_disp = 0.0
    delta_base = 0.0
    parts = []

    # 1) 平均成本相对调整：在现有均价基础上增减（按展示单位单价）。
    #    以「每基础单位均价增量」记录流水(move_type=avg)，库存为 0 或负时同样生效，
    #    使无库存/负库存商品也能设定成本，进而参与后续出库成本结转与利润/报表计算。
    avg_delta_disp = 0.0
    if avg_str:
        avg_delta_disp = _parse_rel(avg_str, "平均成本")
        avg_delta_base = round(avg_delta_disp / f_disp, 6)
        movements.append(
            StockMovement(
                product_id=p.id,
                move_type="avg",
                quantity_base=0.0,
                amount=avg_delta_base,  # 每基础单位均价增量
                ref_type="manual",
                date=data.date,
                operator=op,
            )
        )
        parts.append(f"均价{avg_delta_disp:+g}元/{du}")

    # 2) 成本单价（参考成本）相对调整：直接修改 product.unit_cost 字段，并记录一条 ucost 流水用于回退
    uc_delta_base = 0.0
    if uc_str:
        uc_delta_disp = _parse_rel(uc_str, "成本单价")
        uc_delta_base = round(uc_delta_disp / f_disp, 6)
        p.unit_cost = max(round((p.unit_cost or 0) + uc_delta_base, 6), 0.0)
        movements.append(
            StockMovement(
                product_id=p.id,
                move_type="ucost",
                quantity_base=0.0,
                amount=round(uc_delta_base, 6),  # 记录单位成本增量（基础单位），删除回退时反向抵扣
                ref_type="manual",
                date=data.date,
                operator=op,
            )
        )
        parts.append(f"成本单价{uc_delta_disp:+g}元/{du}")

    # 3) 库存相对调整
    if qty_str:
        delta_disp = _parse_rel(qty_str, "调整数量")
        unit = data.unit or du
        f = conv.get(unit, 1) or 1
        delta_base = round(delta_disp * f, 6)
        # 盘盈金额：按「采购单价 × 盘盈数量」入账，单价一律优先取「最近一次真实入库」单价。
        # 为什么不能只按现均价(p.avg_cost)：
        #   1) 负库存时 avg_cost 是 FIFO 的兜底值，可能已被更早的低价盘盈污染；
        #   2) 正库存时也一样 —— 一旦历史上有过一次低价盘盈，avg_cost 就被拉低，
        #      之后每次盘盈都按这个被污染的均价记账，越盘越低（自我强化）。
        # 2026-09-30 wh01 5号纸箱：单价被拉到 0.1363，之后的盘盈按 0.4647 入账，
        # FIFO 又拿低价回补历史超卖，导致当月的出库成本被整批改写成 0.46。
        # 旧写法（amount = 目标均价×调整后库存 − 现库存价值）问题更大：负库存时 stock_value
        # 被截成 0，盘盈几万个只按「盘完净剩的那点量」计价（2026-10-02 wh01 6号纸箱
        # 盘盈 3736 个只记了 120 元 = 0.0321/个，而采购价 0.75）。
        # 只有「从没入过库」的商品（如自建空白箱）才回退到现均价/参考成本。
        amount = 0.0
        if delta_base > 0:
            A_eff = p.avg_cost or 0.0
            last = db.execute(
                select(StockMovement.amount, StockMovement.quantity_base)
                .where(
                    StockMovement.product_id == p.id,
                    StockMovement.move_type == "in",
                    StockMovement.quantity_base > 0,
                )
                .order_by(StockMovement.id.desc())
                .limit(1)
            ).first()
            if last and last[0] and last[1] > 0:
                A_eff = float(last[0]) / float(last[1])
            elif p.unit_cost:             # 无入库记录：用商品参考成本兜底
                A_eff = p.unit_cost
            if avg_str:                   # 与均价重估流水同步：先重估再盘盈
                A_eff += avg_delta_base
            amount = round(max(A_eff, 0.0) * delta_base, 2)
        adj_reason = (data.adjust_reason or "").strip()
        if adj_reason not in ("real_loss", "book_correction", "fresh_daily"):
            adj_reason = "book_correction" if delta_base > 0 else "real_loss"
        movements.append(
            StockMovement(
                product_id=p.id,
                move_type="adjust",
                quantity_base=delta_base,
                amount=amount,
                ref_type="manual",
                adjust_reason=adj_reason,
                date=data.date,
                operator=op,
                remark=f"盘点调整：{reason}".strip() if reason else "",
            )
        )

    # 防连点 / 网络重试导致的重复记账：同一操作员、同一商品、同一天、同一组调整参数，
    # 3 秒内重复提交视为误触，直接忽略（不再写流水）。
    # 2026-10-02 wh01 6号纸箱被连点 7 次，写了 7 条 +3736 的盘盈，事后只能手工补负数回滚。
    if movements and qty_str:
        since = datetime.now() - timedelta(seconds=3)
        dup = db.execute(
            select(StockMovement.id).where(
                StockMovement.product_id == p.id,
                StockMovement.ref_type == "manual",
                StockMovement.move_type == "adjust",
                StockMovement.date == data.date,
                StockMovement.quantity_base == delta_base,
                StockMovement.operator == op,
                StockMovement.created_at >= since,
            ).limit(1)
        ).first()
        if dup:
            db.rollback()
            db.refresh(p)
            return {
                "ok": True, "adjusted": False, "duplicate": True,
                "adjustment_id": dup[0],
                "quantity": delta_disp, "unit": du,
                "avg_cost_delta": 0.0, "unit_cost_delta": 0.0,
                "stock": p.stock, "display": round((p.stock or 0.0) / f_disp, 4),
                "avg_cost": round((p.avg_cost or 0.0) * f_disp, 4),
                "unit_cost": round((p.unit_cost or 0.0) * f_disp, 4),
                "message": "检测到 3 秒内的重复提交，本次已忽略（未重复记账）",
            }

    for m in movements:
        db.add(m)
    db.flush()
    group_id = movements[0].id if movements else 0
    for m in movements:
        m.ref_id = group_id
        if not m.remark:
            m.remark = (f"盘点调整：{reason}".strip() if reason
                        else (f"盘点调整：{', '.join(parts)}".strip() if parts else "盘点调整"))

    recompute_product(db, p.id)
    db.commit()
    db.refresh(p)
    msg_parts = []
    if qty_str:
        msg_parts.append(f"库存{delta_disp:+.6g} {du}")
    if avg_str:
        msg_parts.append(f"均价{avg_delta_disp:+g}元/{du}")
    if uc_str:
        msg_parts.append(f"成本单价{uc_delta_disp:+g}元/{du}")
    return {
        "ok": True, "adjusted": True,
        "adjustment_id": group_id,
        "quantity": delta_disp, "unit": du,
        "avg_cost_delta": round(avg_delta_disp, 4) if avg_str else 0.0,
        "unit_cost_delta": round(uc_delta_disp, 4) if uc_str else 0.0,
        "stock": p.stock, "display": round(p.stock / f_disp, 4),
        "avg_cost": round(p.avg_cost * f_disp, 4),
        "unit_cost": round((p.unit_cost or 0) * f_disp, 4),
        "message": "调整成功：" + "；".join(msg_parts) + f"（当前 {round(p.stock / f_disp, 4):g} {du}，均价 {fmt_qty(p.avg_cost * f_disp)}元/{du}）",
    }


@router.get("/adjustments")
def list_adjustments(
    product_id: int = 0,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """盘点调整记录：按一次调整(分组)汇总，展示是谁盘点的、数量/成本变动，供回退。"""
    q = (
        select(StockMovement)
        .where(StockMovement.ref_type == "manual")
        .order_by(StockMovement.ref_id.desc(), StockMovement.id)
    )
    if date_from:
        q = q.where(StockMovement.date >= date_from)
    if date_to:
        q = q.where(StockMovement.date <= date_to)
    matched = db.execute(q).scalars()
    # 按分组聚合：一次调整可能含 成本行 + 库存行；历史 manual 流水(ref_id 为空)按自身 id 单独成组
    groups: dict[int, dict] = {}
    order: list[int] = []
    for m in matched:
        if product_id and m.product_id != product_id:
            continue
        key = m.ref_id if m.ref_id is not None else m.id
        if key not in groups:
            groups[key] = {"rows": [], "product_id": m.product_id}
            order.append(key)
        groups[key]["rows"].append(m)

    # 预载涉及商品的全部流水（id, quantity_base），用于还原每个成本重估流水发生时的库存基数
    involved_ids = {g["product_id"] for g in groups.values()}
    run: dict[int, float] = {pid: 0.0 for pid in involved_ids}
    basis: dict[int, float] = {}  # 成本流水 id -> 发生时库存基数
    for _m in db.execute(
        select(StockMovement)
        .where(StockMovement.product_id.in_(involved_ids))
        .order_by(StockMovement.id)
    ).scalars():
        if _m.move_type == "cost":
            basis[_m.id] = run[_m.product_id]  # 含该成本流水前的全部库存（其自身数量为 0）
        run[_m.product_id] += _m.quantity_base or 0.0

    result = []
    for gid in order:
        g = groups[gid]
        g["rows"].sort(key=lambda r: r.id)
        p = g["rows"][0].product
        if not p:
            continue
        du = p.default_unit or p.base_unit
        f = (p.conversions or {}).get(du, 1) or 1
        qty_move = next((r for r in g["rows"] if r.move_type == "adjust"), None)
        cost_move = next((r for r in g["rows"] if r.move_type in ("avg", "cost")), None)
        uc_move = next((r for r in g["rows"] if r.move_type == "ucost"), None)
        qty_disp = (qty_move.quantity_base / f) if qty_move else 0.0
        cost_delta = 0.0
        if cost_move:
            if cost_move.move_type == "avg":
                # 新式均价流水：amount 即每基础单位均价增量
                cost_delta = cost_move.amount * f
            else:
                # 旧式成本重估流水：amount 为库存价值增量，需除以当时库存基数还原单位均价增量
                b = basis.get(cost_move.id, 0.0)
                cost_delta = (cost_move.amount / b * f) if b > 0 else 0.0
        uc_delta = (uc_move.amount * f) if uc_move else 0.0
        first = g["rows"][0]
        remark = (qty_move.remark if qty_move else uc_move.remark if uc_move else cost_move.remark) or ""
        adj_reason = (getattr(qty_move, "adjust_reason", "") or "") if qty_move else ""
        result.append(
            {
                "id": gid,
                "product_id": p.id,
                "product_name": p.name,
                "unit": du,
                "quantity": round(qty_disp, 4),
                "avg_cost_delta": round(cost_delta, 4),
                "unit_cost_delta": round(uc_delta, 4),
                "adjust_reason": adj_reason,
                "adjust_reason_label": ADJUST_REASON_LABELS.get(adj_reason, adj_reason or "历史未分类"),
                "date": first.date,
                "operator": first.operator,
                "remark": remark,
                "created_at": first.created_at.strftime("%Y-%m-%d %H:%M:%S") if first.created_at else "",
            }
        )
    return result


@router.delete("/adjustments/{gid}")
def delete_adjustment(gid: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """删除盘点调整记录并回退：清理该次调整写入的库存/均价/成本单价流水后重算商品，并反向抵消 unit_cost。
    兼容历史 manual 流水(ref_id 为空)：按单一流水 id 匹配。"""
    moves = list(db.execute(
        select(StockMovement).where(
            StockMovement.ref_type == "manual",
            (StockMovement.ref_id == gid) | (StockMovement.ref_id.is_(None) & (StockMovement.id == gid)),
        )
    ).scalars())
    if not moves:
        raise HTTPException(404, "盘点调整记录不存在")
    affected = set()
    # 回退 成本单价(unit_cost)：按记录的增量反向抵扣
    for m in moves:
        affected.add(m.product_id)
        if m.move_type == "ucost" and m.amount:
            pu = db.get(Product, m.product_id)
            if pu:
                pu.unit_cost = max(round((pu.unit_cost or 0) - (m.amount or 0), 6), 0.0)
    for m in moves:
        db.delete(m)
    for pid in affected:
        recompute_product(db, pid)
    db.commit()
    return {"ok": True, "deleted": len(moves)}


@router.get("/stock-overview")
def stock_overview(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # 人工/快递 无真实库存，不进入库存总览
    NO_STOCK_CATS = ["人工", "快递"]
    rows = list(
        db.execute(
            select(Product).where(
                Product.is_active.is_(True),
                Product.product_type == "stock",
                Product.category.not_in(NO_STOCK_CATS),
            )
            .order_by(Product.category, Product.name)
        ).scalars()
    )
    # 一次查出所有在售库存商品的流水，按商品分组重放 FIFO，算出「目前系统正生效采用中的成本」：
    # - 有剩余批次(正库存)：取 FIFO 队列最前面那批（下一笔出库将最先消耗的批次）到岸单价；
    # - 无剩余批次(0/负库存)：取最近入库单价(base)，无入库记录则回退参考成本(unit_cost)。
    moves_by_pid: dict[int, list] = defaultdict(list)
    pids = [p.id for p in rows]
    if pids:
        for i in range(0, len(pids), 500):
            mv_rows = db.execute(
                select(
                    StockMovement.product_id,
                    StockMovement.id,
                    StockMovement.move_type,
                    StockMovement.quantity_base,
                    StockMovement.amount,
                    StockMovement.ref_type,
                    StockMovement.ref_id,
                    StockMovement.cost_locked,
                    StockMovement.date,
                )
                .where(StockMovement.product_id.in_(pids[i:i + 500]))
                .order_by(StockMovement.product_id, StockMovement.date, StockMovement.id)
            ).all()
            for m in mv_rows:
                moves_by_pid[m.product_id].append(m)
    result = []
    for p in rows:
        # 用默认展示/出库单位显示库存与成本（如 斤/公斤/个），而非基础单位（克）
        du = p.default_unit or p.base_unit
        f = (p.conversions or {}).get(du, 1) or 1
        fallback = float(p.unit_cost or 0.0)
        _, _, layers, base, _ = _fifo_replay(moves_by_pid.get(p.id, ()), fallback=fallback)
        if layers:
            current_cost = float(layers[0][1])
            cost_source = "fifo"
            fifo_batch_qty = round(float(layers[0][0]), 6)
            fifo_batch_count = len(layers)
        elif base > 0:
            current_cost = float(base)
            cost_source = "latest"
            fifo_batch_qty = 0.0
            fifo_batch_count = 0
        elif fallback > 0:
            current_cost = fallback
            cost_source = "ref"
            fifo_batch_qty = 0.0
            fifo_batch_count = 0
        else:
            current_cost = 0.0
            cost_source = "none"
            fifo_batch_qty = 0.0
            fifo_batch_count = 0
        result.append(
            {
                "id": p.id,
                "name": p.name,
                "category": p.category,
                "base_unit": p.base_unit,
                "default_unit": du,
                "conversions": p.conversions or {},
                "stock": p.stock,
                "stock_display": f"{fmt_qty(p.stock / f)} {du}",
                "avg_cost": p.avg_cost,
                "current_cost": round(current_cost, 6),
                "current_cost_source": cost_source,
                "fifo_batch_qty": fifo_batch_qty,
                "fifo_batch_count": fifo_batch_count,
                "stock_value": p.stock_value,
            }
        )
    return result


@router.get("/workload")
def workload_report(
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """人工工作量统计：按人工工种（含关联结算自带的「关联结算名+打包」）与日期聚合完成的工作量（单，正数）。"""
    rows = db.execute(
        select(StockMovement)
        .options(selectinload(StockMovement.product))
        .join(Product, StockMovement.product_id == Product.id)
        .where(
            or_(
                Product.category == "人工",
                and_(Product.product_type == "order", StockMovement.move_type == "work"),
            )
        )
        .order_by(StockMovement.date)
    ).scalars()
    # 按「统计名 + 单位」聚合：历史独立人工项（如「七彩土豆3斤打包」）与新迁移的关联结算人工打包
    # （同样叫「七彩土豆3斤打包」）在同一统计区间里自动无缝合并，不会拆成两行。
    per_key: dict[tuple[str, str], dict] = {}
    per_date: dict[str, float] = defaultdict(float)
    total = 0.0
    for m in rows:
        if date_from and m.date < date_from:
            continue
        if date_to and m.date > date_to:
            continue
        w = abs(m.quantity_base or 0)
        if not w:
            continue
        p = m.product
        if not p:
            continue
        if p.product_type == "order":
            disp_name = p.name if (p.name or "").endswith("打包") else f"{p.name}打包"
            unit = "单"
            rate = float(getattr(p, "labor_cost", 0.0) or 0.0)
            amt = float(m.amount or 0.0) if (m.amount or 0.0) > 0 else round(w * rate, 2)
        else:
            disp_name = p.name
            unit = p.base_unit or "单"
            # 人工单价以「参考成本」为准（人工没有真实库存，不存在 FIFO 均价；
            # 历史流水均价只作没填参考成本时的兜底，否则手改单价会被历史流水盖住）
            rate = float(p.unit_cost or p.avg_cost or 0.0)
            amt = float(m.amount or 0.0) if (m.amount or 0.0) > 0 else round(w * rate, 2)
        k = (disp_name, unit)
        g = per_key.get(k)
        if g is None:
            g = per_key[k] = {"id": p.id, "name": disp_name, "unit": unit, "workload": 0.0, "cost": 0.0, "rate": rate}
        elif rate > 0 and p.product_type == "order":
            # 同名合并时优先展示关联结算当前的按单单价
            g["id"] = p.id
            g["rate"] = rate
        g["workload"] += w
        g["cost"] += amt
        per_date[m.date] += w
        total += w

    by_product = []
    for g in per_key.values():
        w = g["workload"]
        rate = g["rate"] or (g["cost"] / w if w else 0.0)
        by_product.append(
            {
                "id": g["id"],
                "name": g["name"],
                "workload": round(w, 2),
                "unit": g["unit"],
                "rate": round(rate, 4),
                "cost": round(g["cost"], 2),
            }
        )
    by_product.sort(key=lambda x: -x["workload"])
    return {
        "total_workload": round(total, 2),
        "total_cost": round(sum(x["cost"] for x in by_product), 2),
        "by_product": by_product,
        "by_date": [{"date": d, "workload": round(w, 2)} for d, w in sorted(per_date.items())],
    }
