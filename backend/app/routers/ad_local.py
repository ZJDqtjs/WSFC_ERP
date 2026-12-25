"""Phase 3：广告花费本地化落库 + 店铺分仓可视化配置 + jdfenxi 同步器 + 线下推广统一入口。

彻底解决原广告体系的 4 个痛点：
1. 报表与余额表不再运行时依赖 jdfenxi 导 Excel / 拼缓存切片，直接毫秒级读本地 SQL；
2. 用数据库表 `ad_account_configs` 取代缺失的 `ad_account_wh.json` 与写死的 `["main", "b"]`；
3. 京东（京准通 / 团长 CPS）与淘宝/抖音/线下推广（如 CPS线下推广、好评卡片）统一进 `ad_daily_spends`；
4. `jdfenxi` 退居为异步/手动同步数据源（ETL），挂载服务挂掉也不影响 ERP 报表出数。
"""
from __future__ import annotations

import re
from datetime import date as _date
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import (
    DEFAULT_WAREHOUSE_KEY,
    current_warehouse_name,
    get_db_central,
    get_sessionmaker,
    key_exists,
)
from ..models import AdAccountConfig, AdDailySpend, AdWalletSnapshot, User
from .ledger import DATE_RE, HQ_KEY, MONTH_RE

router = APIRouter(prefix="/api", tags=["ad-local"])

AD_CHANNELS = {
    "jzt": "京准通",
    "cps": "团长CPS",
    "offline": "线下推广",
    "other": "其他投放",
}


class AdAccountIn(BaseModel):
    account_key: str
    label: str = ""
    platform: str = "jd"
    warehouse_key: str = HQ_KEY
    is_active: bool = True
    remark: str = ""


class AdSpendIn(BaseModel):
    date: str
    account_key: str = "offline"
    account_label: str = ""
    platform: str = "offline"
    channel: str = "offline"  # jzt / cps / offline / other
    warehouse_key: str = HQ_KEY
    sku_code: str = ""
    sku_name: str = ""
    spend: float
    remark: str = ""


class AdSyncIn(BaseModel):
    date_from: str = ""
    date_to: str = ""
    async_queue: bool = False


def _wh_name(k: str) -> str:
    return "公司总部" if (not k or k == HQ_KEY) else current_warehouse_name(k)


def _acc_dict(a: AdAccountConfig) -> dict:
    return {
        "id": a.id,
        "account_key": a.account_key,
        "label": a.label or a.account_key,
        "platform": a.platform or "jd",
        "warehouse_key": a.warehouse_key or HQ_KEY,
        "warehouse_name": _wh_name(a.warehouse_key or HQ_KEY),
        "is_active": bool(a.is_active),
        "remark": a.remark or "",
    }


def _spend_dict(s: AdDailySpend) -> dict:
    return {
        "id": s.id,
        "date": s.date,
        "account_key": s.account_key or "",
        "account_label": s.account_label or s.account_key or "",
        "platform": s.platform or "jd",
        "channel": s.channel or "jzt",
        "channel_label": AD_CHANNELS.get(s.channel or "", s.channel or ""),
        "warehouse_key": s.warehouse_key or HQ_KEY,
        "warehouse_name": _wh_name(s.warehouse_key or HQ_KEY),
        "sku_code": s.sku_code or "",
        "sku_name": s.sku_name or "",
        "spend": round(float(s.spend or 0.0), 2),
        "source": s.source or "manual",
        "remark": s.remark or "",
        "operator": s.operator or "",
    }


def db_account_warehouses() -> dict[str, str]:
    """从中央库读取 {account_key: warehouse_key} 映射（供 adprofit.py / report.py 优先读取）。"""
    try:
        with get_sessionmaker(DEFAULT_WAREHOUSE_KEY)() as db:
            rows = db.execute(
                select(AdAccountConfig.account_key, AdAccountConfig.warehouse_key)
                .where(AdAccountConfig.is_active.is_(True))
            ).all()
            return {
                str(k): str(w)
                for k, w in rows
                if k and w and w != HQ_KEY
            }
    except Exception:
        return {}


def local_ad_spend_for_range(
    central_db: Session,
    date_from: str,
    date_to: str,
    warehouse_key: str = "",
) -> dict:
    """从本地 ad_daily_spends 直接聚合指定区间的广告实际消耗（不含充值）。"""
    q = select(AdDailySpend)
    if date_from:
        q = q.where(AdDailySpend.date >= date_from)
    if date_to:
        q = q.where(AdDailySpend.date <= date_to)
    if warehouse_key and warehouse_key != "all":
        q = q.where(AdDailySpend.warehouse_key == warehouse_key)

    rows = list(central_db.execute(q).scalars())
    by_channel: dict[str, float] = {}
    by_account: dict[str, dict] = {}
    by_warehouse: dict[str, float] = {}
    total = 0.0
    for r in rows:
        amt = float(r.spend or 0.0)
        total += amt
        ch = r.channel or "other"
        by_channel[ch] = round(by_channel.get(ch, 0.0) + amt, 2)
        wk = r.warehouse_key or HQ_KEY
        by_warehouse[wk] = round(by_warehouse.get(wk, 0.0) + amt, 2)
        ak = r.account_key or "unknown"
        b = by_account.setdefault(ak, {
            "account_key": ak,
            "label": r.account_label or ak,
            "warehouse_key": wk,
            "warehouse_name": _wh_name(wk),
            "jzt": 0.0, "cps": 0.0, "offline": 0.0, "other": 0.0, "total": 0.0,
        })
        if ch in ("jzt", "cps", "offline"):
            b[ch] = round(b[ch] + amt, 2)
        else:
            b["other"] = round(b["other"] + amt, 2)
        b["total"] = round(b["total"] + amt, 2)

    return {
        "has_data": len(rows) > 0,
        "row_count": len(rows),
        "total": round(total, 2),
        "by_channel": by_channel,
        "by_warehouse": by_warehouse,
        "by_account": sorted(by_account.values(), key=lambda x: -x["total"]),
    }


def local_wallet_balances_as_of(central_db: Session, as_of: str, warehouse_key: str = "") -> dict:
    """从本地 ad_wallet_snapshots 读取截至 as_of 的各账号广告预付余额。"""
    q = select(AdWalletSnapshot).where(AdWalletSnapshot.date <= as_of).order_by(
        AdWalletSnapshot.account_key, AdWalletSnapshot.date.desc()
    )
    if warehouse_key and warehouse_key != "all":
        q = q.where(AdWalletSnapshot.warehouse_key == warehouse_key)
    latest: dict[str, AdWalletSnapshot] = {}
    for snap in central_db.execute(q).scalars():
        if snap.account_key not in latest:
            latest[snap.account_key] = snap
    items = [
        {
            "account_key": s.account_key,
            "label": s.account_label or s.account_key,
            "warehouse_key": s.warehouse_key or HQ_KEY,
            "warehouse_name": _wh_name(s.warehouse_key or HQ_KEY),
            "date": s.date,
            "balance": round(float(s.balance or 0.0), 2),
        }
        for s in sorted(latest.values(), key=lambda x: -float(x.balance or 0.0))
    ]
    return {
        "has_data": len(items) > 0,
        "total_balance": round(sum(i["balance"] for i in items), 2),
        "accounts": items,
    }


# ---------------- 店铺账号映射接口 ----------------

@router.get("/ads/accounts")
def list_ad_accounts(
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    rows = list(db.execute(select(AdAccountConfig).order_by(AdAccountConfig.id)).scalars())
    return {"items": [_acc_dict(a) for a in rows]}


@router.post("/ads/accounts")
def upsert_ad_account(
    data: AdAccountIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    key = (data.account_key or "").strip()
    if not key:
        raise HTTPException(400, "账号标识 account_key 不能为空")
    wh_key = (data.warehouse_key or HQ_KEY).strip() or HQ_KEY
    if wh_key != HQ_KEY and not key_exists(wh_key):
        raise HTTPException(400, f"归属分仓不存在：{wh_key}")

    acc = db.scalar(select(AdAccountConfig).where(AdAccountConfig.account_key == key))
    if acc is None:
        acc = AdAccountConfig(account_key=key)
        db.add(acc)
    acc.label = (data.label or key).strip()[:128]
    acc.platform = (data.platform or "jd").strip()[:32]
    acc.warehouse_key = wh_key
    acc.is_active = bool(data.is_active)
    acc.remark = (data.remark or "").strip()[:255]
    acc.updated_at = datetime.now()

    # 同步刷新该账号已落库消耗与钱包快照的分仓归属
    for s in db.execute(select(AdDailySpend).where(AdDailySpend.account_key == key)).scalars():
        s.warehouse_key = wh_key
        if acc.label:
            s.account_label = acc.label
    for w in db.execute(select(AdWalletSnapshot).where(AdWalletSnapshot.account_key == key)).scalars():
        w.warehouse_key = wh_key
        if acc.label:
            w.account_label = acc.label

    db.commit()
    db.refresh(acc)
    return {"ok": True, "item": _acc_dict(acc)}


@router.delete("/ads/accounts/{account_id}")
def delete_ad_account(
    account_id: int,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    acc = db.get(AdAccountConfig, account_id)
    if not acc:
        raise HTTPException(404, "广告账号配置不存在")
    db.delete(acc)
    db.commit()
    return {"ok": True}


# ---------------- 本地广告消耗查询与手工录入 ----------------

@router.get("/ads/spends")
def list_ad_spends(
    date_from: str = "",
    date_to: str = "",
    month: str = "",
    warehouse_key: str = "",
    channel: str = "",
    account_key: str = "",
    limit: int = 500,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    if month and MONTH_RE.match(month):
        date_from = date_from or f"{month}-01"
        date_to = date_to or f"{month}-31"
    q = select(AdDailySpend).order_by(AdDailySpend.date.desc(), AdDailySpend.id.desc())
    if date_from:
        q = q.where(AdDailySpend.date >= date_from)
    if date_to:
        q = q.where(AdDailySpend.date <= date_to)
    if warehouse_key and warehouse_key != "all":
        q = q.where(AdDailySpend.warehouse_key == warehouse_key)
    if channel:
        q = q.where(AdDailySpend.channel == channel)
    if account_key:
        q = q.where(AdDailySpend.account_key == account_key)

    rows = list(db.execute(q).scalars())
    summary = local_ad_spend_for_range(db, date_from, date_to, warehouse_key)
    lim = max(1, min(int(limit or 500), 2000))
    return {
        "items": [_spend_dict(r) for r in rows[:lim]],
        "total_count": len(rows),
        "summary": summary,
    }


@router.post("/ads/spends")
def create_ad_spend(
    data: AdSpendIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """手工/AI 录入一笔广告花费（支持线下推广、淘宝/抖音投放或补录单日广告消耗）。"""
    day = (data.date or "").strip()
    if not DATE_RE.match(day):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    amt = round(float(data.spend or 0.0), 2)
    if amt <= 0:
        raise HTTPException(400, "广告消耗金额必须大于 0")
    ch = (data.channel or "offline").strip()
    if ch not in AD_CHANNELS:
        ch = "other"
    wh_key = (data.warehouse_key or HQ_KEY).strip() or HQ_KEY
    if wh_key != HQ_KEY and not key_exists(wh_key):
        raise HTTPException(400, f"归属分仓不存在：{wh_key}")
    acc_key = (data.account_key or ch).strip() or ch
    acc = db.scalar(select(AdAccountConfig).where(AdAccountConfig.account_key == acc_key))
    label = (data.account_label or (acc.label if acc else "") or AD_CHANNELS.get(ch, acc_key)).strip()

    row = AdDailySpend(
        date=day,
        account_key=acc_key,
        account_label=label[:128],
        platform=(data.platform or (acc.platform if acc else "offline")).strip()[:32],
        channel=ch,
        warehouse_key=wh_key,
        sku_code=(data.sku_code or "").strip()[:128],
        sku_name=(data.sku_name or "").strip()[:255],
        spend=amt,
        source="manual",
        remark=(data.remark or "").strip()[:255],
        operator=user.name,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "item": _spend_dict(row)}


@router.delete("/ads/spends/{spend_id}")
def delete_ad_spend(
    spend_id: int,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    row = db.get(AdDailySpend, spend_id)
    if not row:
        raise HTTPException(404, "广告花费记录不存在")
    db.delete(row)
    db.commit()
    return {"ok": True}


# ---------------- jdfenxi 同步器（把远程爬虫数据落成干净的本地 SQL 表） ----------------

def sync_from_jdfenxi_impl(
    db: Session,
    date_from: str = "",
    date_to: str = "",
    operator: str = "system",
) -> dict:
    """从挂载服务 jdfenxi 拉取账号清单、每日 CPS 佣金、每日京准通花费与钱包余额落入本地表。

    幂等：同一 (date, account_key, channel, sku_code, source='jdfenxi_sync') 自动覆盖更新，不重复叠加。
    """
    from .adprofit import _load_accounts, _load_cps_days, ad_cashflow_snapshot

    today = _date.today()
    d_to = _date.fromisoformat(date_to) if DATE_RE.match(date_to or "") else (today - timedelta(days=1))
    d_from = _date.fromisoformat(date_from) if DATE_RE.match(date_from or "") else d_to.replace(day=1)
    if d_from > d_to:
        d_from, d_to = d_to, d_from
    s_iso, e_iso = d_from.isoformat(), d_to.isoformat()

    warnings: list[str] = []
    synced_accounts = 0
    synced_cps = 0
    synced_jzt = 0
    synced_wallets = 0

    # 1) 同步店铺账号清单（不覆盖已配置的 warehouse_key）
    acc_map: dict[str, AdAccountConfig] = {
        a.account_key: a for a in db.execute(select(AdAccountConfig)).scalars()
    }
    label_to_key: dict[str, str] = {a.label: a.account_key for a in acc_map.values() if a.label}
    try:
        remote_accs = _load_accounts(refresh=True)
        for ra in remote_accs:
            k = str(ra.get("key") or "").strip()
            if not k:
                continue
            lbl = str(ra.get("label") or k).strip()
            if k not in acc_map:
                acc = AdAccountConfig(
                    account_key=k, label=lbl, platform="jd", warehouse_key=HQ_KEY, is_active=True
                )
                db.add(acc)
                acc_map[k] = acc
                synced_accounts += 1
            else:
                acc_map[k].label = lbl
            label_to_key[lbl] = k
        db.flush()
    except Exception as exc:
        warnings.append(f"读取 jdfenxi 店铺账号列表失败：{exc}")

    # 2) 同步按天 CPS 佣金（团长活动完成日口径）
    try:
        cps_rows = _load_cps_days(d_from, d_to, refresh=True)
        # 先清掉该区间旧的 jdfenxi_sync 店级 CPS 行，再写入最新
        db.execute(
            delete(AdDailySpend).where(
                AdDailySpend.source == "jdfenxi_sync",
                AdDailySpend.channel == "cps",
                AdDailySpend.sku_code == "",
                AdDailySpend.date >= s_iso,
                AdDailySpend.date <= e_iso,
            )
        )
        for r in cps_rows:
            day = str(r.get("start") or "")[:10]
            if not (s_iso <= day <= e_iso):
                continue
            ak = str(r.get("account") or "").strip()
            lbl = str(r.get("accountLabel") or ak).strip()
            amt = round(float(r.get("total") or 0.0), 2)
            wh_key = acc_map[ak].warehouse_key if ak in acc_map else HQ_KEY
            db.add(AdDailySpend(
                date=day, account_key=ak, account_label=lbl,
                platform="jd", channel="cps", warehouse_key=wh_key,
                sku_code="", sku_name="", spend=amt,
                source="jdfenxi_sync", operator=operator,
            ))
            synced_cps += 1
    except Exception as exc:
        warnings.append(f"同步按天 CPS 花费失败：{exc}")

    # 3) 同步京准通每日花费与账户余额快照（来自 jdfenxi 财务记录）
    try:
        snap = ad_cashflow_snapshot(refresh=True)
        if snap.get("ok"):
            db.execute(
                delete(AdDailySpend).where(
                    AdDailySpend.source == "jdfenxi_sync",
                    AdDailySpend.channel == "jzt",
                    AdDailySpend.sku_code == "",
                    AdDailySpend.date >= s_iso,
                    AdDailySpend.date <= e_iso,
                )
            )
            for label, days in (snap.get("daily") or {}).items():
                ak = label_to_key.get(label, label)
                wh_key = acc_map[ak].warehouse_key if ak in acc_map else HQ_KEY
                for d in days:
                    day = str(d.get("date") or "")[:10]
                    if not day:
                        continue
                    spend_v = round(float(d.get("spend") or 0.0), 2)
                    rech_v = round(float(d.get("recharge") or 0.0), 2)
                    bal_v = float(d["balance"]) if d.get("balance") is not None else None
                    if s_iso <= day <= e_iso:
                        db.add(AdDailySpend(
                            date=day, account_key=ak, account_label=label,
                            platform="jd", channel="jzt", warehouse_key=wh_key,
                            sku_code="", sku_name="", spend=spend_v,
                            source="jdfenxi_sync", operator=operator,
                        ))
                        synced_jzt += 1
                    if bal_v is not None and (s_iso <= day <= e_iso):
                        old_ws = db.scalar(
                            select(AdWalletSnapshot).where(
                                AdWalletSnapshot.account_key == ak, AdWalletSnapshot.date == day
                            )
                        )
                        if old_ws is None:
                            old_ws = AdWalletSnapshot(account_key=ak, date=day)
                            db.add(old_ws)
                        old_ws.account_label = label
                        old_ws.warehouse_key = wh_key
                        old_ws.recharge = rech_v
                        old_ws.spend = spend_v
                        old_ws.balance = round(bal_v, 2)
                        old_ws.updated_at = datetime.now()
                        synced_wallets += 1
        else:
            warnings.append(str(snap.get("error") or "jdfenxi 广告费流水读取失败"))
    except Exception as exc:
        warnings.append(f"同步京准通每日花费/余额失败：{exc}")

    db.commit()
    return {
        "ok": True,
        "range": {"date_from": s_iso, "date_to": e_iso},
        "synced_accounts": synced_accounts,
        "synced_cps_days": synced_cps,
        "synced_jzt_days": synced_jzt,
        "synced_wallets": synced_wallets,
        "warnings": warnings,
    }


@router.post("/ads/sync-jdfenxi")
def sync_from_jdfenxi(
    data: AdSyncIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """手动触发从 jdfenxi 同步广告消耗与钱包余额到本地表。"""
    if data.async_queue:
        from ..database import get_current_key
        from ..task_queue import enqueue_task

        wh_key = get_current_key()
        s_val = (data.date_from or "").strip()
        e_val = (data.date_to or "").strip()
        qtask, is_dup, pos = enqueue_task(
            "sync",
            "ads_sync_jdfenxi",
            f"同步广告花费 {s_val or '近期'} ~ {e_val or ''}",
            {"date_from": s_val, "date_to": e_val},
            summary="jdfenxi 广告消耗与余额同步",
            warehouse_key=wh_key,
            operator=user.name or user.username or "",
            user_id=int(user.id or 0),
            dedupe_key=f"ads_sync:{s_val}:{e_val}",
        )
        msg = (
            f"相同同步任务已在队列中（第 {pos} 位）"
            if is_dup
            else (f"已加入同步队列（第 {pos} 位）" if pos > 1 else "已加入同步队列开始同步广告花费")
        )
        return {
            "ok": True,
            "queued": True,
            "duplicate": is_dup,
            "queue_task_id": qtask["id"],
            "queue_position": pos,
            "message": msg,
        }
    return sync_from_jdfenxi_impl(db, data.date_from, data.date_to, operator=user.name)
