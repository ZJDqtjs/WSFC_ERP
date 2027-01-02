"""包材与耗材二级自动分类模型（稳定编码 + 优先级关键词规则 + 防跨单位误加）。

设计原则：
1. 人工指定 `Product.sub_category_code` 始终优先；未指定时按优先级规则自动归类（如「纸箱标签」优先归标签而非纸箱）。
2. 金额可跨单位汇总；数量严禁跨物理单位直接相加（如 100个 + 20卷 ≠ 120），必须按统一物理单位分桶汇总并计算加权均价。
"""
from __future__ import annotations

from typing import Any

MATERIAL_SUBCATEGORIES: dict[str, dict[str, Any]] = {
    "carton":     {"code": "carton",     "name": "纸箱",     "canonical_unit": "个", "sort": 1},
    "foam_box":   {"code": "foam_box",   "name": "泡沫箱",   "canonical_unit": "个", "sort": 2},
    "coolant":    {"code": "coolant",    "name": "冰袋冷媒", "canonical_unit": "个", "sort": 3},
    "insulation": {"code": "insulation", "name": "保温材料", "canonical_unit": "个", "sort": 4},
    "inner_bag":  {"code": "inner_bag",  "name": "内袋内衬", "canonical_unit": "个", "sort": 5},
    "tape":       {"code": "tape",       "name": "胶带辅材", "canonical_unit": "卷", "sort": 6},
    "label":      {"code": "label",      "name": "标签面单", "canonical_unit": "张", "sort": 7},
    "filler":     {"code": "filler",     "name": "防撞填充", "canonical_unit": "个", "sort": 8},
    "other":      {"code": "other",      "name": "其他包材", "canonical_unit": "",   "sort": 9},
}

# 严格按优先级匹配：复合词优先（例如「纸箱标签」先命中标签，「保温铝箔袋」先命中保温材料）
_KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("label", ("标签", "标贴", "贴纸", "不干胶", "面单", "热敏纸", "合格证", "售后卡", "好评卡", "卡片", "宣传单", "彩页", "说明书")),
    ("tape", ("胶带", "封箱胶", "透明胶", "缠绕膜", "拉伸膜", "打包带", "捆扎带", "扎带", "封口胶")),
    ("coolant", ("冰袋", "干冰", "冰盒", "生物冰", "蓄冷")),
    ("foam_box", ("泡沫箱", "泡沫盒", "发泡箱")),
    ("insulation", ("保温袋", "保温箱", "保温棉", "铝箔袋", "铝箔", "珍珠棉", "隔热")),
    ("carton", ("纸箱", "彩箱", "飞机盒", "瓦楞箱", "快递箱", "天地盖", "外箱", "空箱", "纸盒")),
    ("filler", ("气泡膜", "气泡柱", "气柱袋", "充气袋", "防撞", "网套", "泡沫网", "海绵", "托盘", "隔板", "缓冲", "吸水纸", "垫片", "垫纸", "防震")),
    ("inner_bag", ("真空袋", "自封袋", "手提袋", "塑料袋", "保鲜袋", "编织袋", "内袋", "包装袋", "礼盒", "盒", "袋")),
)

_UNIT_ALIAS: dict[str, str] = {
    "kg": "公斤", "KG": "公斤", "Kg": "公斤", "千克": "公斤",
    "g": "克", "G": "克",
    "只": "个", "pcs": "个", "PCS": "个",
}


def list_material_subcategories() -> list[dict[str, Any]]:
    return sorted(MATERIAL_SUBCATEGORIES.values(), key=lambda x: x["sort"])


def normalize_display_unit(unit: str) -> str:
    u = (unit or "").strip()
    return _UNIT_ALIAS.get(u, u)


def classify_material_subcategory(
    name: str,
    category: str = "",
    manual_code: str = "",
) -> dict[str, str]:
    """返回 {code, name, source}；manual_code 合法时优先采用人工指定。"""
    mc = (manual_code or "").strip().lower()
    if mc and mc in MATERIAL_SUBCATEGORIES:
        meta = MATERIAL_SUBCATEGORIES[mc]
        return {"code": meta["code"], "name": meta["name"], "source": "manual"}

    txt = f"{(name or '').strip()} {(category or '').strip()}".strip()
    for code, kws in _KEYWORD_RULES:
        if any(k in txt for k in kws):
            meta = MATERIAL_SUBCATEGORIES[code]
            return {"code": meta["code"], "name": meta["name"], "source": "rule"}

    meta = MATERIAL_SUBCATEGORIES["other"]
    return {"code": meta["code"], "name": meta["name"], "source": "default"}


def summarize_unit_quantities(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按兼容物理单位汇总数量与金额，杜绝跨单位误加，并计算各单位加权均价。"""
    buckets: dict[str, dict[str, Any]] = {}
    for it in items:
        u = normalize_display_unit(str(it.get("unit") or "")) or "件"
        qty = float(it.get("qty") or 0.0)
        amt = float(it.get("amount_raw", it.get("amount")) or 0.0)
        slot = buckets.setdefault(u, {"unit": u, "quantity": 0.0, "amount": 0.0})
        slot["quantity"] += qty
        slot["amount"] += amt
    out: list[dict[str, Any]] = []
    for u, v in buckets.items():
        q = round(v["quantity"], 4)
        a = round(v["amount"], 2)
        out.append({
            "unit": u,
            "quantity": q,
            "amount": a,
            "weighted_unit_cost": round(a / q, 4) if q > 1e-9 else 0.0,
        })
    out.sort(key=lambda x: (-x["amount"], -x["quantity"], x["unit"]))
    return out


def aggregate_material_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把包材耗材明细按二级分类聚合成树状分组（含统一单位总数量、加权均价、占比与型号明细）。"""
    mat_items = [it for it in items if (it.get("kind") or "") == "包材"]
    total_mat_amt = sum(float(it.get("amount_raw", it.get("amount")) or 0.0) for it in mat_items)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for it in mat_items:
        code = str(it.get("sub_category_code") or "").strip().lower()
        if code not in MATERIAL_SUBCATEGORIES:
            cls = classify_material_subcategory(str(it.get("name") or ""), str(it.get("category") or ""))
            code = cls["code"]
            it["sub_category_code"] = cls["code"]
            it["sub_category_name"] = cls["name"]
            it["sub_category_source"] = cls["source"]
        grouped.setdefault(code, []).append(it)

    out: list[dict[str, Any]] = []
    for code, rows in grouped.items():
        meta = MATERIAL_SUBCATEGORIES.get(code, MATERIAL_SUBCATEGORIES["other"])
        amt_raw = sum(float(r.get("amount_raw", r.get("amount")) or 0.0) for r in rows)
        amt = round(amt_raw, 2)
        mv_cnt = sum(int(r.get("movement_count") or 0) for r in rows)
        unit_totals = summarize_unit_quantities(rows)
        single_unit = len(unit_totals) == 1
        primary_qty = unit_totals[0]["quantity"] if single_unit else None
        primary_unit = unit_totals[0]["unit"] if single_unit else ""
        weighted_cost = unit_totals[0]["weighted_unit_cost"] if single_unit else None
        rows_sorted = sorted(rows, key=lambda x: (-float(x.get("amount") or 0.0), -float(x.get("qty") or 0.0), str(x.get("name") or "")))
        out.append({
            "code": code,
            "name": meta["name"],
            "sort": meta["sort"],
            "item_count": len(rows_sorted),
            "movement_count": mv_cnt,
            "amount": amt,
            "share_pct": round(amt_raw / total_mat_amt * 100.0, 2) if total_mat_amt > 1e-9 else 0.0,
            "unit_totals": unit_totals,
            "primary_quantity": primary_qty,
            "primary_unit": primary_unit,
            "weighted_unit_cost": weighted_cost,
            "items": rows_sorted,
        })
    out.sort(key=lambda x: (-x["amount"], x["sort"]))
    return out
