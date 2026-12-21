"""鲜货现采：鲜货库存总览、聚水潭今日订单需求统计（对齐最新统计脚本）、采货表导出/导入、
以及使用鲜货现采后自动完成昨日库存盘点（未填库存默认昨日清零 + 排除白名单保护）。

分仓配置保存在 backend/json/fresh_config_{key}.json，向下兼容原有 {"ids": [...]} 结构，
扩展保存 exclude_stocktake_ids（自动盘点排除白名单）、category_map（品类↔库存商品映射）、yield_rates（出品率）。
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import DATA_DIR, get_current_key, get_db
from ..fresh_demand import (
    _ORDER_LAYOUT,
    build_demand_workbook,
    parse_procurement_sheet,
    parse_sales_outbound_excel,
)
from ..jst import runner as jst_runner
from ..jst import settings as jst_st
from ..jst.client import NotLoggedIn
from ..jst.exporter import ExportError, Exporter, NoDataError
from ..jst.login import CaptchaRequired, LoginError
from ..models import Product, StockMovement, User
from ..routers.imports import parse_jushuitan_draft
from ..services import recompute_product, unit_to_base

router = APIRouter(prefix="/api/fresh", tags=["fresh"])

ROOT = Path(__file__).resolve().parent.parent.parent

# 鲜货分类（含蔬菜 / 水果 / 干货）
FRESH_CATS = ["蔬菜", "水果", "干货"]
# 日清鲜货默认覆盖分类（干货不参与自动清零，除非出现在采货表并显式关联）
DAILY_CLEAR_CATS = ["蔬菜", "水果"]
# 这些分类不进鲜货候选清单
EXCLUDED_CATS = ["包材", "人工", "快递"]

# 订货单品类名 → ERP 库存商品默认别名（可在前端「排除白名单 & 映射」中按分仓覆盖）
_DEFAULT_CAT_ALIASES: dict[str, list[str]] = {
    "西芹": ["水果西芹", "西芹"],
    "芦笋": ["新鲜芦笋", "芦笋"],
    "云南大香芋头": ["大香芋头", "云南大香芋头"],
    "云南树番茄": ["树番茄", "云南树番茄"],
    "四合一蔬菜套餐": ["四合一青菜", "四合一蔬菜套餐"],
    "牛油果特大果": ["哈斯牛油果特大果", "牛油果特大果"],
    "牛油果大果": ["哈斯牛油果大果", "牛油果大果"],
    "甜笋500+": ["甜龙笋大笋", "甜龙笋大果"],
    "甜笋300+": ["甜龙笋小笋", "甜龙笋小果"],
    "石斛": ["石斛鲜条", "石斛"],
    "红皮土豆80+": ["红皮土豆"],
    "红皮土豆100+": ["红皮土豆中果", "红皮土豆"],
    "红皮土豆200+": ["红皮土豆大果", "红皮土豆"],
}


def _config_file() -> Path:
    """鲜货展示清单及盘点配置按分仓隔离：backend/json/fresh_config_{key}.json。"""
    from ..database import get_current_key

    return ROOT / "json" / f"fresh_config_{get_current_key()}.json"


def _unit(p: Product) -> str:
    return p.default_unit or p.base_unit


def _factor(p: Product, du: str) -> float:
    return float((p.conversions or {}).get(du, 1) or 1)


def _load_full_config() -> dict[str, Any]:
    """读取完整分仓鲜货配置，向下兼容旧版仅含 ids 的 JSON。"""
    base: dict[str, Any] = {
        "ids": [],
        "exclude_stocktake_ids": [],
        "category_map": {},
        "yield_rates": {},
        "jst_target_co_id": "",
        "jst_target_name": "",
    }
    try:
        raw = json.loads(_config_file().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            base["ids"] = [int(x) for x in (raw.get("ids") or []) if str(x).isdigit()]
            base["exclude_stocktake_ids"] = [
                int(x) for x in (raw.get("exclude_stocktake_ids") or []) if str(x).isdigit()
            ]
            cm = raw.get("category_map") or {}
            if isinstance(cm, dict):
                base["category_map"] = {
                    str(k).strip(): int(v)
                    for k, v in cm.items()
                    if str(k).strip() and v is not None and str(v).isdigit() and int(v) > 0
                }
            yr = raw.get("yield_rates") or {}
            if isinstance(yr, dict):
                out_yr: dict[str, float] = {}
                for k, v in yr.items():
                    try:
                        fv = float(v)
                        if fv > 0:
                            out_yr[str(k).strip()] = round(fv, 4)
                    except (TypeError, ValueError):
                        pass
                base["yield_rates"] = out_yr
            base["jst_target_co_id"] = str(raw.get("jst_target_co_id") or "").strip()
            base["jst_target_name"] = str(raw.get("jst_target_name") or "").strip()
    except Exception:
        pass
    return base


def _save_full_config(cfg: dict[str, Any]) -> None:
    fp = _config_file()
    fp.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ids": [int(x) for x in (cfg.get("ids") or [])],
        "exclude_stocktake_ids": sorted({int(x) for x in (cfg.get("exclude_stocktake_ids") or [])}),
        "category_map": {
            str(k).strip(): int(v)
            for k, v in (cfg.get("category_map") or {}).items()
            if str(k).strip() and int(v or 0) > 0
        },
        "yield_rates": {
            str(k).strip(): round(float(v), 4)
            for k, v in (cfg.get("yield_rates") or {}).items()
            if str(k).strip() and float(v or 0) > 0
        },
        "jst_target_co_id": str(cfg.get("jst_target_co_id") or "").strip(),
        "jst_target_name": str(cfg.get("jst_target_name") or "").strip(),
    }
    fp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _draft_file(date_str: str) -> Path:
    """当日鲜货采货表工作草稿：backend/json/fresh_draft_{wh}_{date}.json。"""
    ds = re.sub(r"[^0-9\-]", "", str(date_str or "").strip()) or date.today().isoformat()
    return ROOT / "json" / f"fresh_draft_{get_current_key()}_{ds}.json"


def _load_draft(date_str: str) -> dict[str, Any] | None:
    fp = _draft_file(date_str)
    if not fp.is_file():
        return None
    try:
        d = json.loads(fp.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _save_draft(date_str: str, payload: dict[str, Any]) -> None:
    fp = _draft_file(date_str)
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _collect_jst_targets(wh_key: str) -> list[dict[str, str]]:
    """收集「自动出库设置」中已配置的全部聚水潭分仓（当前分仓优先，按 co_id 去重）。"""
    d = jst_st.load()
    warehouses = d.get("warehouses") or {}
    seen: set[str] = set()
    out: list[dict[str, str]] = []

    def add_list(lst: list[dict]) -> None:
        for t in lst or []:
            cid = str(t.get("co_id") or "").strip()
            name = str(t.get("name") or cid).strip()
            if cid and cid not in seen:
                seen.add(cid)
                out.append({"co_id": cid, "name": name})

    add_list((warehouses.get(wh_key) or {}).get("targets") or [])
    for k, w in warehouses.items():
        if k != wh_key and isinstance(w, dict):
            add_list(w.get("targets") or [])
    return out


def _resolve_jst_fresh_target(
    wh_key: str,
    cfg: dict[str, Any],
    req_co_id: str = "",
) -> tuple[str, str, list[dict[str, str]]]:
    """解析鲜货现采要拉取的聚水潭分仓：(co_id, name, all_targets)。

    优先级：
    1) 请求显式传入的 co_id；
    2) 鲜货配置中保存的 jst_target_co_id；
    3) 自动命中名称含「芳谊昆明自持打单仓」（或同时含 芳谊+昆明+打单）的聚水潭分仓；
    4) 当前 ERP 分仓配置的第一个聚水潭分仓。
    """
    all_targets = _collect_jst_targets(wh_key)
    by_id = {t["co_id"]: t["name"] for t in all_targets}

    want = (req_co_id or "").strip()
    if want:
        return want, by_id.get(want, want), all_targets

    saved = str(cfg.get("jst_target_co_id") or "").strip()
    if saved:
        return saved, by_id.get(saved) or str(cfg.get("jst_target_name") or saved), all_targets

    for t in all_targets:
        nm = t["name"]
        if "芳谊昆明自持打单仓" in nm or ("芳谊" in nm and "昆明" in nm and "打单" in nm):
            return t["co_id"], nm, all_targets

    for t in all_targets:
        nm = t["name"]
        if "昆明" in nm and "打单" in nm:
            return t["co_id"], nm, all_targets

    if all_targets:
        return all_targets[0]["co_id"], all_targets[0]["name"], all_targets
    return "", "", all_targets


def _load_config() -> list[int]:
    return _load_full_config()["ids"]


def _save_config(ids: list[int]) -> None:
    cfg = _load_full_config()
    cfg["ids"] = [int(x) for x in ids]
    _save_full_config(cfg)


def _fresh_rows(db: Session) -> dict[int, Product]:
    q = db.query(Product).filter(
        Product.category.in_(FRESH_CATS), Product.product_type == "stock", Product.is_active.is_(True)
    )
    return {p.id: p for p in q.all()}


def _all_stock_products(db: Session) -> list[Product]:
    return (
        db.query(Product)
        .filter(
            Product.product_type == "stock",
            Product.is_active.is_(True),
            Product.category.not_in(EXCLUDED_CATS),
        )
        .order_by(Product.category, Product.name)
        .all()
    )


def _list_rows(db: Session, ids: list[int]) -> list[Product]:
    if not ids:
        return []
    rows = {
        p.id: p
        for p in db.query(Product)
        .filter(
            Product.id.in_(ids), Product.product_type == "stock", Product.is_active.is_(True)
        )
        .all()
    }
    return [rows[i] for i in ids if i in rows]


def _serialize(p: Product) -> dict:
    du, f = _unit(p), _factor(p, _unit(p))
    return {
        "id": p.id,
        "name": p.name,
        "category": p.category,
        "unit": du,
        "stock": round(p.stock / f, 2),
        "avg_cost": round(p.avg_cost * f, 4),
        "stock_value": p.stock_value,
    }


def _norm_cat(s: str) -> str:
    return re.sub(r"[\s()（）+＋\-_]+", "", str(s or "").strip().lower())


def _resolve_cat_product(
    cat: str,
    prods_by_id: dict[int, Product],
    prods_by_norm: dict[str, Product],
    custom_map: dict[str, int],
) -> Product | None:
    c = str(cat or "").strip()
    if not c:
        return None
    # 1) 用户显式映射
    if c in custom_map and custom_map[c] in prods_by_id:
        return prods_by_id[custom_map[c]]
    # 2) 精确/归一化名称匹配
    nc = _norm_cat(c)
    if nc in prods_by_norm:
        return prods_by_norm[nc]
    # 3) 内置默认别名匹配
    for alias in _DEFAULT_CAT_ALIASES.get(c, ()):
        na = _norm_cat(alias)
        if na in prods_by_norm:
            return prods_by_norm[na]
    return None


def _enrich_order_items(db: Session, items: list[dict], cfg: dict[str, Any]) -> list[dict]:
    prods = _all_stock_products(db)
    by_id = {p.id: p for p in prods}
    by_norm = {_norm_cat(p.name): p for p in prods}
    custom_map = cfg.get("category_map") or {}
    wl = set(cfg.get("exclude_stocktake_ids") or [])

    enriched = []
    for it in items:
        p = _resolve_cat_product(it.get("category", ""), by_id, by_norm, custom_map)
        if p is not None:
            du, f = _unit(p), _factor(p, _unit(p))
            enriched.append({
                **it,
                "product_id": p.id,
                "product_name": p.name,
                "product_category": p.category,
                "erp_stock": round(float(p.stock or 0.0) / f, 2),
                "erp_unit": du,
                "in_whitelist": p.id in wl,
            })
        else:
            enriched.append({
                **it,
                "product_id": None,
                "product_name": "",
                "product_category": "",
                "erp_stock": None,
                "erp_unit": "",
                "in_whitelist": False,
            })
    return enriched


@router.get("")
def fresh_stock(
    only_list: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """按展示清单顺序返回鲜货库存（向下兼容鲜货入库页）。"""
    rows = _fresh_rows(db)
    cfg = _load_full_config()
    ids = cfg["ids"]
    wl = set(cfg["exclude_stocktake_ids"])
    if only_list:
        ordered = _list_rows(db, ids)
    elif ids:
        ordered = [rows[i] for i in ids if i in rows]
        ordered += sorted((p for p in rows.values() if p.id not in ids), key=lambda p: p.name)
    else:
        ordered = sorted(rows.values(), key=lambda p: p.name)
    items = []
    for p in ordered:
        d = _serialize(p)
        d["in_whitelist"] = p.id in wl
        items.append(d)
    return {
        "items": items,
        "ids": ids,
        "exclude_stocktake_ids": cfg["exclude_stocktake_ids"],
    }


@router.get("/options")
def fresh_options(
    scope: str = "fresh",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    q = db.query(Product).filter(Product.product_type == "stock", Product.is_active.is_(True))
    if scope == "all":
        q = q.filter(Product.category.not_in(EXCLUDED_CATS))
    else:
        q = q.filter(Product.category.in_(FRESH_CATS))
    rows = q.order_by(Product.category, Product.name).all()
    return {
        "items": [
            {
                "id": p.id,
                "name": p.name,
                "category": p.category,
                "unit": p.default_unit or p.base_unit,
                "stock": round(float(p.stock or 0.0) / _factor(p, _unit(p)), 2),
            }
            for p in rows
        ],
        "scope": scope,
        "fresh_cats": FRESH_CATS,
    }


class FreshConfigIn(BaseModel):
    ids: list[int] = []


@router.post("/config")
def fresh_config(data: FreshConfigIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """保存展示清单（有序商品 id，保留白名单与品类映射不变）。"""
    _save_config(data.ids)
    return {"ok": True, "count": len(data.ids)}


class FreshSettingsIn(BaseModel):
    exclude_stocktake_ids: list[int] | None = None
    category_map: dict[str, int] | None = None
    yield_rates: dict[str, float] | None = None
    jst_target_co_id: str | None = None
    jst_target_name: str | None = None


@router.get("/settings")
def get_fresh_settings(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """读取当前分仓的鲜货盘点排除白名单、品类↔库存商品映射、默认出品率及聚水潭同步仓。"""
    cfg = _load_full_config()
    wh_key = get_current_key()
    def_cid, def_name, jst_targets = _resolve_jst_fresh_target(wh_key, cfg)
    prods = _all_stock_products(db)
    by_id = {p.id: p for p in prods}
    by_norm = {_norm_cat(p.name): p for p in prods}
    default_layout = [
        {
            "category": cat,
            "yield_rate": cfg["yield_rates"].get(cat, yr),
            "mapped_product_id": (
                p.id if (p := _resolve_cat_product(cat, by_id, by_norm, cfg["category_map"])) else None
            ),
            "mapped_product_name": (
                p.name if (p := _resolve_cat_product(cat, by_id, by_norm, cfg["category_map"])) else ""
            ),
        }
        for cat, yr in _ORDER_LAYOUT
    ]
    return {
        "exclude_stocktake_ids": cfg["exclude_stocktake_ids"],
        "category_map": cfg["category_map"],
        "yield_rates": cfg["yield_rates"],
        "jst_target_co_id": def_cid,
        "jst_target_name": def_name,
        "jst_targets": jst_targets,
        "layout": default_layout,
        "products": [
            {
                "id": p.id,
                "name": p.name,
                "category": p.category,
                "unit": _unit(p),
                "stock": round(float(p.stock or 0.0) / _factor(p, _unit(p)), 2),
            }
            for p in prods
        ],
    }


@router.post("/settings")
def save_fresh_settings(
    data: FreshSettingsIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """保存当前分仓的排除白名单 / 品类映射 / 自定义出品率 / 聚水潭拉单目标仓。"""
    cfg = _load_full_config()
    if data.exclude_stocktake_ids is not None:
        cfg["exclude_stocktake_ids"] = [int(x) for x in data.exclude_stocktake_ids if int(x) > 0]
    if data.category_map is not None:
        cfg["category_map"] = {
            str(k).strip(): int(v)
            for k, v in data.category_map.items()
            if str(k).strip() and int(v or 0) > 0
        }
    if data.yield_rates is not None:
        cfg["yield_rates"] = {
            str(k).strip(): round(float(v), 4)
            for k, v in data.yield_rates.items()
            if str(k).strip() and float(v or 0) > 0
        }
    if data.jst_target_co_id is not None:
        cfg["jst_target_co_id"] = data.jst_target_co_id.strip()
    if data.jst_target_name is not None:
        cfg["jst_target_name"] = data.jst_target_name.strip()
    _save_full_config(cfg)
    return {
        "ok": True,
        **{
            k: cfg[k]
            for k in ("exclude_stocktake_ids", "category_map", "yield_rates", "jst_target_co_id", "jst_target_name")
        },
    }


class FreshSyncJstIn(BaseModel):
    date: str = ""   # YYYY-MM-DD，留空默认今天
    co_id: str = ""  # 可选覆盖聚水潭分仓 co_id，留空默认「芳谊昆明自持打单仓」
    async_queue: bool = False  # True 时入 sync 队列异步执行，不再阻塞界面


def _sync_jst_core(
    wh_key: str,
    target_date_str: str,
    co_id: str,
    user_name: str,
    *,
    db: Session | None = None,
    lock_wait: float = 15.0,
) -> dict:
    """核心同步逻辑：导出聚水潭当日销售出库单 → 解析采货需求 → 保存草稿。"""
    from ..database import get_sessionmaker

    cfg = _load_full_config()
    target_co_id, target_name, _ = _resolve_jst_fresh_target(wh_key, cfg, co_id)
    if not target_co_id:
        raise HTTPException(400, "尚未在「自动出库设置」中配置聚水潭分仓（如 芳谊昆明自持打单仓），请先配置")

    target_date_str = (target_date_str or "").strip() or date.today().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", target_date_str):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    d0 = date.fromisoformat(target_date_str)
    start_dt = datetime(d0.year, d0.month, d0.day, 0, 0, 0)
    end_dt = start_dt + timedelta(days=1)

    out_dir = DATA_DIR / "fresh_exports" / wh_key
    jst_cfg = jst_runner._build_config(wh_key, target_co_id, out_dir)
    if not jst_cfg.cookie and not jst_cfg.can_relogin:
        raise HTTPException(400, "尚未配置聚水潭账号密码或 Cookie，请先到「设置 → 自动出库设置」配置")
    jst_cfg.filename_template = "鲜货拉取_{start:%Y%m%d}_{authorize_co_id}.xlsx"

    acquired = jst_runner._JOB_LOCK.acquire(timeout=max(1.0, float(lock_wait)))
    if not acquired:
        raise HTTPException(409, "当前有另一轮聚水潭自动出库正在执行，请十几秒后重试")
    try:
        with Exporter(jst_cfg, on_cookie=jst_st.set_cookie) as exp:
            xlsx_path = exp.export_with_retries(start_dt, end_dt)
    except NoDataError:
        raise HTTPException(400, f"聚水潭「{target_name}」在 {target_date_str} 暂无销售出库单")
    except CaptchaRequired as e:
        jst_runner._open_captcha_task(
            wh_key,
            f"鲜货现采拉单需要验证码：{e}",
            [],
            (start_dt, end_dt),
            [{"co_id": target_co_id, "name": target_name}],
            reason="captcha",
            sms_auth=getattr(e, "auth_params", None),
        )
        raise HTTPException(400, f"聚水潭要求短信验证，已推送至「待办中心 → 聚水潭」，填完验证码后即可重试：{e}")
    except NotLoggedIn as e:
        jst_runner._open_captcha_task(
            wh_key,
            f"鲜货现采拉单登录失效：{e}",
            [],
            (start_dt, end_dt),
            [{"co_id": target_co_id, "name": target_name}],
            reason="not_logged_in",
        )
        raise HTTPException(400, f"聚水潭登录态失效，请到「待办中心 → 聚水潭」或「自动出库设置」更新 Cookie：{e}")
    except (ExportError, LoginError) as e:
        raise HTTPException(400, f"拉取聚水潭出库单失败：{e}")
    finally:
        jst_runner._JOB_LOCK.release()

    try:
        res = parse_sales_outbound_excel(xlsx_path.read_bytes(), yield_overrides=cfg.get("yield_rates"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"解析聚水潭导出表失败：{e}")

    # 若同一天之前已经填过部分「库存/公斤」或备注，重拉订单时自动保留已填库存不丢失
    old_draft = _load_draft(res["date_str"])
    old_by_cat: dict[str, dict] = {}
    if old_draft and isinstance(old_draft.get("order_items"), list):
        for oit in old_draft["order_items"]:
            c = str(oit.get("category") or "").strip()
            if c:
                old_by_cat[c] = oit
    for it in res.get("order_items") or []:
        prev = old_by_cat.get(it["category"])
        if prev:
            if prev.get("stock_provided") and prev.get("stock_qty") is not None:
                it["stock_qty"] = prev["stock_qty"]
                it["stock_provided"] = True
            if prev.get("remark") and not it.get("remark"):
                it["remark"] = prev["remark"]

    own_db = db is None
    sess = get_sessionmaker(wh_key)() if own_db else db
    try:
        res["order_items"] = _enrich_order_items(sess, res.get("order_items") or [], cfg)
    finally:
        if own_db:
            sess.close()
    res["ok"] = True
    res["source"] = "jst_sync"
    res["target_co_id"] = target_co_id
    res["target_name"] = target_name
    res["filename"] = xlsx_path.name
    res["synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _save_draft(res["date_str"], res)
    return res


@router.post("/sync-jst")
def fresh_sync_from_jst(
    data: FreshSyncJstIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """一键从聚水潭拉取指定仓库（默认：芳谊昆明自持打单仓）的当日销售出库单，直接生成早上采货表。

    完全复用「自动出库设置」的聚水潭登录态、续登、Cookie 持久化与短信验证待办链路，
    但只生成采购需求表与昨日盘点工作台，绝不自动建出库单或污染自动出库去重记录。
    """
    wh_key = get_current_key()
    target_date_str = (data.date or "").strip() or date.today().isoformat()
    if data.async_queue:
        from ..task_queue import enqueue_task

        cfg = _load_full_config()
        target_co_id, target_name, _ = _resolve_jst_fresh_target(wh_key, cfg, data.co_id)
        if not target_co_id:
            raise HTTPException(400, "尚未在「自动出库设置」中配置聚水潭分仓（如 芳谊昆明自持打单仓），请先配置")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", target_date_str):
            raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
        out_dir = DATA_DIR / "fresh_exports" / wh_key
        jst_cfg = jst_runner._build_config(wh_key, target_co_id, out_dir)
        if not jst_cfg.cookie and not jst_cfg.can_relogin:
            raise HTTPException(400, "尚未配置聚水潭账号密码或 Cookie，请先到「设置 → 自动出库设置」配置")
        qtask, is_dup, pos = enqueue_task(
            "sync",
            "fresh_sync_jst",
            f"鲜货拉单：{target_date_str}",
            {"date": target_date_str, "co_id": data.co_id or ""},
            summary=target_name or target_co_id,
            warehouse_key=wh_key,
            operator=user.name or user.username or "",
            user_id=int(user.id or 0),
            dedupe_key=f"fresh_sync:{wh_key}:{target_date_str}",
        )
        msg = (
            f"该日期拉单任务已在队列中（第 {pos} 位），请勿重复点击"
            if is_dup
            else (f"已加入同步队列（第 {pos} 位），完成后自动刷新采货表" if pos > 1 else "已加入同步队列正在拉取聚水潭订单，可先处理其他工作")
        )
        return {
            "ok": True,
            "queued": True,
            "duplicate": is_dup,
            "queue_task_id": qtask["id"],
            "queue_position": pos,
            "date_str": target_date_str,
            "target_name": target_name,
            "message": msg,
        }
    return _sync_jst_core(wh_key, target_date_str, data.co_id, user.name or "", db=db, lock_wait=15.0)


@router.get("/draft")
def get_fresh_draft(
    date_str: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """读取指定日期（默认今天）已保存的鲜货采货表草稿，并刷新最新 ERP 账面库存与白名单状态。"""
    ds = (date_str or "").strip() or date.today().isoformat()
    draft = _load_draft(ds)
    if not draft:
        return {"ok": True, "exists": False, "date_str": ds}
    cfg = _load_full_config()
    draft["order_items"] = _enrich_order_items(db, draft.get("order_items") or [], cfg)
    return {"ok": True, "exists": True, "draft": draft}


class FreshDraftSaveIn(BaseModel):
    date_str: str = ""
    draft: dict[str, Any]


@router.post("/draft")
def save_fresh_draft(
    data: FreshDraftSaveIn,
    user: User = Depends(get_current_user),
):
    """保存前端编辑中的鲜货采货表草稿（输入库存/出品率/备注自动持久化，刷新不丢）。"""
    ds = (data.date_str or "").strip() or str((data.draft or {}).get("date_str") or "").strip() or date.today().isoformat()
    payload = dict(data.draft or {})
    payload["date_str"] = ds
    payload["saved_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _save_draft(ds, payload)
    return {"ok": True, "date_str": ds}


@router.post("/demand")
async def fresh_demand_from_orders(
    file: UploadFile,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """导入聚水潭《销售出库单_*.xlsx》，使用最新统计规则生成订货单、规格明细与作废单，并自动关联 ERP 库存。"""
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "上传文件为空")
    cfg = _load_full_config()
    try:
        res = parse_sales_outbound_excel(raw, yield_overrides=cfg.get("yield_rates"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"解析销售出库单失败：{e}")

    res["order_items"] = _enrich_order_items(db, res.get("order_items") or [], cfg)
    res["ok"] = True
    res["source"] = "upload_orders"
    res["filename"] = file.filename or ""
    _save_draft(res["date_str"], res)
    return res


@router.post("/import-sheet")
async def fresh_import_procurement_sheet(
    file: UploadFile,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """导入人工填好「库存/公斤」的采货表/订货单 Excel，自动匹配 ERP 商品并生成昨日自动盘点预览。"""
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "上传文件为空")
    cfg = _load_full_config()
    try:
        parsed = parse_procurement_sheet(raw)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"解析采货表失败：{e}")

    enriched = _enrich_order_items(db, parsed.get("order_items") or [], cfg)
    parsed["order_items"] = enriched
    parsed["ok"] = True
    parsed["source"] = "import_sheet"
    parsed["filename"] = file.filename or ""
    _save_draft(parsed["date_str"], {k: v for k, v in parsed.items() if k != "stocktake_preview"})
    parsed["stocktake_preview"] = _build_stocktake_preview(
        db=db,
        sheet_date=parsed["date_str"],
        items=[
            {
                "category": it["category"],
                "product_id": it.get("product_id"),
                "stock_qty": it.get("stock_qty"),
                "stock_provided": bool(it.get("stock_provided")),
            }
            for it in enriched
        ],
        clear_unlisted_fresh=True,
        cfg=cfg,
    )
    return parsed


class FreshExportIn(BaseModel):
    date_str: str = ""
    order_items: list[dict] = []
    spec_detail: list[dict] = []
    void_rows: list[dict] = []


@router.post("/export-excel")
def fresh_export_excel(
    data: FreshExportIn,
    user: User = Depends(get_current_user),
):
    """按当前页面编辑后的库存/出品率，导出与原脚本一致的 3-Sheet Excel（需求统计/订货单/作废单）。"""
    content = build_demand_workbook(
        order_items=data.order_items,
        spec_detail=data.spec_detail,
        void_rows=data.void_rows,
        date_str=data.date_str,
    )
    ds = (data.date_str or date.today().isoformat()).replace("-", "")
    fname = f"鲜货现采订货单_{ds}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


class StocktakePreviewItemIn(BaseModel):
    category: str = ""
    product_id: int | None = None
    stock_qty: float | None = None
    stock_provided: bool = False


class StocktakePreviewIn(BaseModel):
    sheet_date: str = ""               # 采货表日期（YYYY-MM-DD），盘点日期默认取其前一天
    stocktake_date: str = ""           # 可选覆盖盘点日期（YYYY-MM-DD）
    items: list[StocktakePreviewItemIn] = []
    clear_unlisted_fresh: bool = True  # 未出现在采货表上的其他日清鲜货（蔬菜/水果，不在白名单）是否也默认清零


def _prev_day(iso_d: str) -> str:
    try:
        return (date.fromisoformat(iso_d) - timedelta(days=1)).isoformat()
    except Exception:
        return (date.today() - timedelta(days=1)).isoformat()


def _estimate_unit_cost_base(db: Session, p: Product) -> float:
    """盘盈/盘亏估值单价（基础单位）：优先最近入库价，再兜底 avg_cost / unit_cost。"""
    if (p.avg_cost or 0) > 0:
        return float(p.avg_cost)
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
        return float(last[0]) / float(last[1])
    return float(p.unit_cost or 0.0)


def _build_stocktake_preview(
    db: Session,
    sheet_date: str,
    items: list[dict],
    clear_unlisted_fresh: bool,
    cfg: dict[str, Any],
    stocktake_date_override: str = "",
) -> dict:
    s_date = (sheet_date or "").strip() or date.today().isoformat()
    st_date = (stocktake_date_override or "").strip() or _prev_day(s_date)

    prods = _all_stock_products(db)
    by_id = {p.id: p for p in prods}
    by_norm = {_norm_cat(p.name): p for p in prods}
    custom_map = cfg.get("category_map") or {}
    wl = set(cfg.get("exclude_stocktake_ids") or [])
    fresh_list_ids = set(cfg.get("ids") or [])

    # 检查该盘点日期是否已有鲜货自动盘点记录
    existing_cnt = int(
        db.execute(
            select(StockMovement.id).where(
                StockMovement.move_type == "adjust",
                StockMovement.ref_type == "manual",
                StockMovement.adjust_reason == "fresh_daily",
                StockMovement.date == st_date,
            )
        ).scalars().all().__len__()
    )

    # 汇总采货表映射到各 ERP 商品的目标实盘数（同商品多品类指向时累加已填数）
    sheet_targets: dict[int, dict[str, Any]] = {}
    unmapped_categories: list[dict] = []
    skipped_whitelist: list[dict] = []
    skipped_wl_ids: set[int] = set()

    for raw_it in items:
        cat = str(raw_it.get("category") or "").strip()
        pid = raw_it.get("product_id")
        p = by_id.get(int(pid)) if pid else _resolve_cat_product(cat, by_id, by_norm, custom_map)
        provided = bool(raw_it.get("stock_provided"))
        sq = raw_it.get("stock_qty")
        if sq is not None and sq != "":
            provided = True
            sq_val = max(0.0, float(sq))
        else:
            sq_val = 0.0

        if p is None:
            if cat:
                unmapped_categories.append({
                    "category": cat,
                    "stock_qty": sq_val if provided else None,
                    "stock_provided": provided,
                })
            continue

        if p.id in wl:
            if p.id not in skipped_wl_ids:
                du, f = _unit(p), _factor(p, _unit(p))
                skipped_wl_ids.add(p.id)
                skipped_whitelist.append({
                    "product_id": p.id,
                    "product_name": p.name,
                    "category": p.category,
                    "book_stock": round(float(p.stock or 0.0) / f, 2),
                    "unit": du,
                    "reason": "在排除白名单中，跳过自动盘点",
                })
            continue

        rec = sheet_targets.get(p.id)
        if rec is None:
            sheet_targets[p.id] = {
                "product": p,
                "categories": [cat] if cat else [],
                "stock_provided": provided,
                "target_disp": sq_val if provided else 0.0,
            }
        else:
            if cat and cat not in rec["categories"]:
                rec["categories"].append(cat)
            if provided:
                rec["stock_provided"] = True
                rec["target_disp"] = round(rec["target_disp"] + sq_val, 4)

    # 补充未上采货表、但属于日清鲜货（蔬菜/水果）且不在白名单的活跃库存商品
    unlisted_candidates: list[Product] = []
    if clear_unlisted_fresh:
        for p in prods:
            if p.id in sheet_targets:
                continue
            is_daily_fresh = (p.category in DAILY_CLEAR_CATS) or (
                p.id in fresh_list_ids and p.category not in ("干货", *EXCLUDED_CATS)
            )
            if not is_daily_fresh:
                continue
            if p.id in wl:
                if p.id not in skipped_wl_ids:
                    du, f = _unit(p), _factor(p, _unit(p))
                    skipped_wl_ids.add(p.id)
                    skipped_whitelist.append({
                        "product_id": p.id,
                        "product_name": p.name,
                        "category": p.category,
                        "book_stock": round(float(p.stock or 0.0) / f, 2),
                        "unit": du,
                        "reason": "在排除白名单中，跳过自动清零",
                    })
                continue
            if abs(float(p.stock or 0.0)) > 1e-4:
                unlisted_candidates.append(p)

    # 组装差异行
    preview_rows: list[dict] = []

    def _add_row(p: Product, target_disp: float, source_tag: str, cats: list[str], default_checked: bool) -> None:
        du, f = _unit(p), _factor(p, _unit(p))
        book_disp = round(float(p.stock or 0.0) / f, 4)
        delta_disp = round(target_disp - book_disp, 4)
        if abs(delta_disp) < 1e-4:
            return
        uc_base = _estimate_unit_cost_base(db, p)
        est_amount = round(abs(delta_disp * f) * uc_base, 2)
        preview_rows.append({
            "product_id": p.id,
            "product_name": p.name,
            "product_category": p.category,
            "unit": du,
            "source_categories": cats,
            "source_tag": source_tag,  # filled / blank_zero / unlisted_zero
            "book_stock": round(book_disp, 2),
            "target_stock": round(target_disp, 2),
            "delta": round(delta_disp, 2),
            "direction": "gain" if delta_disp > 0 else "loss",
            "est_amount": est_amount,
            "profit_effect": "账务纠错(盘盈不进利润)" if delta_disp > 0 else "鲜货日清损耗(可进月度结转)",
            "checked": default_checked,
        })

    for rec in sheet_targets.values():
        src_tag = "filled" if rec["stock_provided"] else "blank_zero"
        _add_row(rec["product"], rec["target_disp"], src_tag, rec["categories"], True)

    for p in unlisted_candidates:
        _add_row(p, 0.0, "unlisted_zero", [], True)

    preview_rows.sort(key=lambda x: (0 if x["source_tag"] == "filled" else (1 if x["source_tag"] == "blank_zero" else 2), -x["est_amount"], x["product_name"]))

    loss_total = round(sum(r["est_amount"] for r in preview_rows if r["direction"] == "loss"), 2)
    gain_total = round(sum(r["est_amount"] for r in preview_rows if r["direction"] == "gain"), 2)
    return {
        "sheet_date": s_date,
        "stocktake_date": st_date,
        "already_synced_count": existing_cnt,
        "rows": preview_rows,
        "change_count": len(preview_rows),
        "loss_count": sum(1 for r in preview_rows if r["direction"] == "loss"),
        "gain_count": sum(1 for r in preview_rows if r["direction"] == "gain"),
        "est_loss_total": loss_total,
        "est_gain_total": gain_total,
        "skipped_whitelist": skipped_whitelist,
        "unmapped_categories": unmapped_categories,
    }


@router.post("/stocktake-preview")
def fresh_stocktake_preview(
    data: StocktakePreviewIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """根据鲜货现采表预览昨日自动盘点差异（不写库）。"""
    cfg = _load_full_config()
    return _build_stocktake_preview(
        db=db,
        sheet_date=data.sheet_date,
        items=[it.model_dump() for it in data.items],
        clear_unlisted_fresh=bool(data.clear_unlisted_fresh),
        cfg=cfg,
        stocktake_date_override=data.stocktake_date,
    )


class StocktakeApplyItemIn(BaseModel):
    product_id: int
    target_stock: float = 0.0
    source_tag: str = ""
    remark: str = ""


class StocktakeApplyIn(BaseModel):
    sheet_date: str = ""
    stocktake_date: str
    replace_existing: bool = True
    items: list[StocktakeApplyItemIn] = []


@router.post("/stocktake-apply")
def fresh_stocktake_apply(
    data: StocktakeApplyIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """执行昨日鲜货自动盘点：幂等覆盖同日旧鲜货日清记录，写入 adjust_reason='fresh_daily' 盘点流水并重算 FIFO。"""
    st_date = (data.stocktake_date or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", st_date):
        raise HTTPException(400, "盘点日期格式应为 YYYY-MM-DD")
    sheet_date = (data.sheet_date or "").strip()

    replaced_count = 0
    affected_pids: set[int] = set()

    # 1) 幂等：先回退同一盘点日期已有的 fresh_daily 自动盘点流水
    if data.replace_existing:
        old_moves = list(
            db.execute(
                select(StockMovement).where(
                    StockMovement.move_type == "adjust",
                    StockMovement.ref_type == "manual",
                    StockMovement.adjust_reason == "fresh_daily",
                    StockMovement.date == st_date,
                )
            ).scalars()
        )
        for m in old_moves:
            affected_pids.add(m.product_id)
            db.delete(m)
            replaced_count += 1
        if affected_pids:
            db.flush()
            for pid in affected_pids:
                recompute_product(db, pid)
            db.flush()

    # 2) 按最新账面库存与目标实盘数逐项写入差异流水
    created: list[dict] = []
    skipped_zero = 0
    for it in data.items:
        p = db.get(Product, int(it.product_id))
        if not p or not p.is_active or p.product_type != "stock":
            continue
        du, f = _unit(p), _factor(p, _unit(p))
        target_disp = max(0.0, float(it.target_stock or 0.0))
        target_base = round(target_disp * f, 6)
        delta_base = round(target_base - float(p.stock or 0.0), 6)
        if abs(delta_base) < 1e-4:
            skipped_zero += 1
            continue

        amount = 0.0
        if delta_base > 0:
            # 盘盈按最近入库价计价（与 inventory.adjust_stock 同口径）
            a_eff = _estimate_unit_cost_base(db, p)
            amount = round(max(a_eff, 0.0) * delta_base, 2)

        tag_label = {
            "filled": f"采货表实盘={target_disp:g}{du}",
            "blank_zero": "采货表未填默认清零",
            "unlisted_zero": "当日未上采货表默认清零",
        }.get(it.source_tag or "", f"实盘={target_disp:g}{du}")
        extra_rmk = f"（{it.remark.strip()}）" if (it.remark or "").strip() else ""
        src_desc = f"{sheet_date}采货表" if sheet_date else "鲜货现采"
        rmk = f"鲜货日清盘点[{src_desc}]：{tag_label}{extra_rmk}"[:255]

        mv = StockMovement(
            product_id=p.id,
            move_type="adjust",
            quantity_base=delta_base,
            amount=amount,
            ref_type="manual",
            adjust_reason="fresh_daily",
            date=st_date,
            operator=user.name,
            remark=rmk,
        )
        db.add(mv)
        db.flush()
        mv.ref_id = mv.id
        recompute_product(db, p.id)
        created.append({
            "adjustment_id": mv.id,
            "product_id": p.id,
            "product_name": p.name,
            "unit": du,
            "delta": round(delta_base / f, 2),
            "target_stock": round(target_disp, 2),
            "after_stock": round(float(p.stock or 0.0) / f, 2),
        })

    db.commit()
    if sheet_date:
        dr = _load_draft(sheet_date)
        if dr:
            dr["stocktake_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            dr["stocktake_applied_count"] = len(created)
            _save_draft(sheet_date, dr)
    return {
        "ok": True,
        "stocktake_date": st_date,
        "replaced_count": replaced_count,
        "applied_count": len(created),
        "skipped_zero_count": skipped_zero,
        "items": created,
    }


@router.post("/plan")
def fresh_plan(
    file: UploadFile,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """兼容旧版：导入今日聚水潭订单按 ERP 关联关系预演算消耗需求（不落库、不扣库存）。"""
    drafts, failed, skip, unmapped, *_rest = parse_jushuitan_draft(file, db, user, statuses=None)

    consume: dict[int, float] = {}
    for o in drafts:
        for ln in o.lines:
            p = db.get(Product, ln.product_id)
            if not p:
                continue
            try:
                base = unit_to_base(p, ln.unit, ln.quantity)
            except ValueError:
                continue
            if p.product_type == "order":
                sp = db.get(Product, p.stock_product_id) if p.stock_product_id else None
                if not sp or sp.category not in FRESH_CATS:
                    continue
                du = _unit(sp)
                f = _factor(sp, du)
                base = base * (p.multiplier or 1) * f
                target = sp
            else:
                if p.category not in FRESH_CATS:
                    continue
                target = p
            consume[target.id] = consume.get(target.id, 0) + base

    items = []
    for pid, need_base in consume.items():
        sp = db.get(Product, pid)
        if not sp:
            continue
        du, f = _unit(sp), _factor(sp, _unit(sp))
        stock = sp.stock / f
        need = need_base / f
        remain = stock - need
        items.append(
            {
                "id": sp.id,
                "name": sp.name,
                "unit": du,
                "stock": round(stock, 2),
                "need": round(need, 2),
                "remain": round(remain, 2),
                "suggest": round(max(0, -remain), 2),
            }
        )
    items.sort(key=lambda x: (x["remain"], x["name"]))

    return {
        "items": items,
        "order_count": len(drafts),
        "failed_count": len(failed),
        "skip": sum(skip.values()),
        "unmapped": sorted(unmapped),
    }
