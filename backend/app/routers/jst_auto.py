"""自动出库设置（聚水潭销售出库单定时自动导出并导入）。

接口：
    GET  /api/jst-auto/settings        读设置（口令类只回"是否已设置"）
    POST /api/jst-auto/settings        保存设置（全局 + 当前分仓）
    POST /api/jst-auto/check           检查聚水潭登录态
    POST /api/jst-auto/jst-warehouses  拉取聚水潭分仓列表（供勾选）
    POST /api/jst-auto/run             立即执行一次（后台跑，前端轮询 status）
    GET  /api/jst-auto/status          当前执行状态 / 最近一次结果
    GET  /api/jst-auto/history         最近执行记录

设置按 ERP 分仓隔离：一个登录会话只看到/修改自己分仓的配置，全局账号是所有分仓共用。
"""

from __future__ import annotations

import threading
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import get_current_user
from ..database import get_current_key, get_warehouses
from ..jst import runner
from ..jst import settings as st
from ..jst.config import WINDOW_CHOICES, WINDOW_HELP, parse_datetime, parse_schedule, resolve_window
from ..models import User
from ..task_queue import enqueue_task

router = APIRouter(prefix="/api/jst-auto", tags=["jst-auto"])


class TargetIn(BaseModel):
    co_id: str
    name: str = ""


class WhSettingsIn(BaseModel):
    enabled: bool | None = None
    targets: list[TargetIn] | None = None
    window: str = ""
    fixed_from: str = ""
    fixed_to: str = ""
    schedule: list[str] | None = None
    jitter_minutes: int | None = None   # 定时浮动范围（分钟）：实际在定时点 ± N 分钟内随机触发
    auto_import: bool | None = None
    skip_imported: bool | None = None
    operator: str = ""


class GlobalSettingsIn(BaseModel):
    account: str = ""
    password: str = ""       # 留空 = 不修改
    cookie: str = ""         # 留空 = 不修改（清空请用 clear_cookie）
    owner_co_id: str = ""
    min_interval: float | None = None
    timeout: float | None = None
    max_retries: int | None = None
    io_date_field: str = ""
    filename_template: str = ""
    clear_cookie: bool = False
    notify_webhook: str = ""        # 待办 webhook（企业微信/钉钉机器人、Server酱、Bark 都能收）
    notify_users: list[str] | None = None   # 登录后弹窗提醒的账号名单，空 = 所有管理员


class MappingItemIn(BaseModel):
    external_code: str
    product_id: int | None = None


class ResolvePendingIn(BaseModel):
    mappings: list[MappingItemIn] = []   # 商品资料待补全：聚水潭商品名 → 系统商品
    verify_code: str = ""                # 需要验证码时：人工填的验证码
    cookie: str = ""                     # 或直接粘贴浏览器里的 Cookie（最稳）
    note: str = ""


class SaveIn(BaseModel):
    globals: GlobalSettingsIn | None = None
    warehouse: WhSettingsIn | None = None


class RunIn(BaseModel):
    targets: list[str] | None = None   # 只跑指定的聚水潭分仓（co_id），留空=按设置
    window: str = ""                   # 临时覆盖区间规则
    start: str = ""                    # 固定区间（与 end 成对）
    end: str = ""
    do_import: bool | None = None      # False = 只下载不建单（试跑）


class RematchIn(BaseModel):
    dry_run: bool = False        # True = 只看会命中哪些，不保存关联也不重跑
    only_codes: list[str] = []   # 只对这几条重新匹配（默认全部）


class PushWhIn(BaseModel):
    target_key: str              # 推到哪个 ERP 分仓出库（如 wh01）
    dry_run: bool = False        # True = 只试算给预览，不写库
    only_affected: bool = True   # 只推涉及待办未关联商品的单（默认）；False = 整个文件都推
    # 本次只推待办里的这几种商品（不传 = 待办全部；传了就只推包含这些勾选商品的单）
    codes: list[str] | None = None
    # 弹窗里给「目标仓也缺关联」的商品补选的关联（external_code=聚水潭商品名 → 目标仓商品 id）
    mappings: list[MappingItemIn] = []


def _validate_wh(data: WhSettingsIn) -> None:
    """保存前校验：定时时间与区间规则写错要立刻报错，而不是等定时到点才失败。"""
    if data.schedule:
        try:
            parse_schedule(data.schedule)
        except ValueError as e:
            raise HTTPException(400, str(e))
    if data.window:
        try:
            resolve_window(data.window, datetime.now())
        except ValueError as e:
            raise HTTPException(400, str(e))
    if data.fixed_from or data.fixed_to:
        if not (data.fixed_from and data.fixed_to):
            raise HTTPException(400, "固定区间必须同时填写开始与结束时间（留空则用区间规则）")
        try:
            start, end = parse_datetime(data.fixed_from), parse_datetime(data.fixed_to)
        except ValueError as e:
            raise HTTPException(400, str(e))
        if start >= end:
            raise HTTPException(400, "固定区间的开始时间必须早于结束时间")


@router.get("/settings")
def get_settings(user: User = Depends(get_current_user)):
    key = get_current_key()
    d = st.load()
    wh = st.wh_of(d, key)
    name = next((w.get("name") or key for w in get_warehouses() if w.get("key") == key), key)
    pending = st.pending_open(key)
    return {
        "globals": {**st.public_globals(d), "notify_webhook": st.globals_view(d).get("notify_webhook", ""),
                    "notify_users": st.globals_view(d).get("notify_users", [])},
        "warehouse": {**wh, "key": key, "name": name},
        "warehouse_key": key,
        "warehouse_name": name,
        "all_warehouses": [{"key": w.get("key"), "name": w.get("name") or w.get("key")} for w in get_warehouses()],
        "windows": [{"value": v, "label": lb} for v, lb in WINDOW_CHOICES],
        "window_help": WINDOW_HELP,
        "next_runs": runner.next_runs_with_jitter(key, wh),   # 已把定时浮动算进去，显示的是真实触发时刻
        "status": runner.status(),
        "last_run": wh.get("last_run") or {},
        "pending": [{"id": t.get("id"), "type": t.get("type"), "message": t.get("message"),
                     "created_at": t.get("created_at")} for t in pending],
        "pending_count": len(pending),
    }


@router.post("/settings")
def save_settings(data: SaveIn, user: User = Depends(get_current_user)):
    key = get_current_key()
    if data.globals is not None:
        g = data.globals.model_dump()
        # 普通字段照原样保存（清空就是清空）；口令类留空表示「不修改」，
        # 想清掉 Cookie 请显式勾选 clear_cookie（避免前端不回显导致每次保存都被清空）。
        patch = {
            "account": g["account"],
            "owner_co_id": g["owner_co_id"],
            "io_date_field": g["io_date_field"],
            "filename_template": g["filename_template"],
            "min_interval": g["min_interval"],
            "timeout": g["timeout"],
            "max_retries": g["max_retries"],
        }
        if g.get("password"):
            patch["password"] = g["password"]
        if g.get("cookie"):
            patch["cookie"] = g["cookie"]
        elif g.get("clear_cookie"):
            patch["cookie"] = ""
        patch["notify_webhook"] = g.get("notify_webhook", "")
        if g.get("notify_users") is not None:
            patch["notify_users"] = g["notify_users"]
        st.patch_globals(patch)
    if data.warehouse is not None:
        _validate_wh(data.warehouse)
        st.patch_wh(key, data.warehouse.model_dump())
    return get_settings(user)


@router.post("/check")
def check(_: User = Depends(get_current_user)):
    return runner.check_login()


@router.post("/jst-warehouses")
def jst_warehouses(_: User = Depends(get_current_user)):
    return runner.fetch_jst_warehouses()


@router.post("/run")
def run_once(data: RunIn, user: User = Depends(get_current_user)):
    """立即执行一次（加入 sync 任务队列依次执行，不再因已有任务而报 409）。"""
    key = get_current_key()
    if data.start and data.end:
        try:
            start, end = parse_datetime(data.start), parse_datetime(data.end)
        except ValueError as e:
            raise HTTPException(400, str(e))
        if start >= end:
            raise HTTPException(400, "开始时间必须早于结束时间")
    elif data.window:
        try:
            resolve_window(data.window, datetime.now())
        except ValueError as e:
            raise HTTPException(400, str(e))

    wh = st.wh_of(st.load(), key)
    if not (wh.get("targets") or data.targets):
        raise HTTPException(400, "请先在「自动出库设置」里勾选要导入的聚水潭分仓")

    title = "聚水潭出库试跑" if not data.do_import else ("聚水潭补导入" if (data.start and data.end) else "聚水潭自动出库")
    summary = f"{data.start} ~ {data.end}" if (data.start and data.end) else (data.window or "按默认区间")
    dk = f"jst_run:{key}:{int(bool(data.do_import))}:{data.window or ''}:{data.start or ''}:{data.end or ''}"
    task, is_dup, pos = enqueue_task(
        "sync",
        "jst_run",
        title,
        {
            "targets": data.targets or None,
            "window": data.window or None,
            "start": data.start or "",
            "end": data.end or "",
            "do_import": bool(data.do_import),
        },
        summary=summary,
        warehouse_key=key,
        operator=user.name or user.username or "",
        user_id=int(user.id or 0),
        dedupe_key=dk,
    )
    msg = (
        f"相同聚水潭任务已在队列中（第 {pos} 位），请勿重复提交"
        if is_dup
        else (f"已加入同步队列（当前排第 {pos} 位），可到「待办中心 → 队列中心」查看" if pos > 1 else "已加入队列并开始执行，可到「待办中心 → 队列中心」查看进度")
    )
    return {
        "ok": True,
        "started": True,
        "queued": pos > 1,
        "duplicate": is_dup,
        "queue_task_id": task["id"],
        "queue_position": pos,
        "warehouse": key,
        "message": msg,
    }


@router.get("/status")
def run_status(_: User = Depends(get_current_user)):
    return runner.status()


@router.get("/history")
def history(limit: int = 20, _: User = Depends(get_current_user)):
    key = get_current_key()
    runs = st.wh_of(st.load(), key).get("runs") or []
    return {"runs": runs[: max(1, min(limit, 50))]}


# ---------------------------------------------------------------- 待办（人工介入）
def _public_task(t: dict) -> dict:
    """给前端看的待办内容（不返回 Cookie，只返回是否已填过验证码）。"""
    return {
        "id": t.get("id"),
        "type": t.get("type"),
        "reason": t.get("reason", ""),
        "message": t.get("message", ""),
        "created_at": t.get("created_at", ""),
        # 有 action 说明这条待办可以「填验证码 → 调聚水潭校验 → 放行导出」（不是只能换 Cookie）
        "sms_verifiable": bool((t.get("sms_auth") or {}).get("action")),
        "files": t.get("files") or [],
        "window": t.get("window", ""),
        "targets": t.get("targets") or [],
        "items": t.get("items") or [],
        "has_verify_code": bool(t.get("verify_code")),
        "status": t.get("status", "open"),
        "note": t.get("note", ""),
    }


def _wh_label(key: str) -> str:
    return next((w.get("name") or key for w in get_warehouses() if w.get("key") == key), key)


@router.get("/pending")
def pending_list(user: User = Depends(get_current_user)):
    """当前分仓的待办（商品资料待补全 / 需要验证码 / 导出失败）。

    站内通知就靠它：前端登录后拉一次，有待办且当前账号在提醒名单里就弹窗。
    """
    key = get_current_key()
    g = st.globals_view()
    tasks = st.pending_open(key)
    users = [x for x in (g.get("notify_users") or []) if x]
    notify = (user.name in users) if users else (user.role == "admin")
    return {
        "warehouse": key,
        "warehouse_name": _wh_label(key),
        "count": len(tasks),
        "tasks": [_public_task(t) for t in tasks],
        "notify": notify,
        "notify_users": users,
        "notify_webhook": g.get("notify_webhook") or "",
        "running": bool(runner.status().get("running")),
    }


def _run_resolve(key: str, task_id: str, **kw) -> None:
    """后台线程里跑重跑流程（失败只记日志，避免线程里异常被吞掉）。"""
    try:
        res = runner.resolve_pending(key, task_id, **kw)
        print(f"[自动出库] 待办 {task_id} 处理完成：{res.get('message')}")
    except Exception as e:  # noqa: BLE001
        print(f"[自动出库] 待办 {task_id} 处理失败：{type(e).__name__}: {e}")


@router.post("/pending/{task_id}/resolve")
def pending_resolve(task_id: str, data: ResolvePendingIn, user: User = Depends(get_current_user)):
    """完成一条待办：加入 sync 队列依次重跑，不再被其他运行中的任务 409 阻塞。"""
    key = get_current_key()
    task_obj = next((t for t in st.pending_open(key) if t.get("id") == task_id), None)
    if not task_obj:
        raise HTTPException(404, "待办不存在或已被处理")
    if not (data.mappings or data.verify_code or data.cookie):
        raise HTTPException(400, "没有可提交的内容：请至少选择商品关联，或填写验证码 / Cookie")

    label = (task_obj.get("message") or "").replace("\n", " ").strip()[:30]
    qtask, is_dup, pos = enqueue_task(
        "sync",
        "jst_resolve",
        f"聚水潭待办重跑：{label or task_id}",
        {
            "task_id": task_id,
            "mappings": [m.model_dump() for m in data.mappings],
            "verify_code": data.verify_code,
            "cookie": data.cookie,
        },
        summary=f"关联 {len(data.mappings)} 项" if data.mappings else "验证码/Cookie 重试",
        warehouse_key=key,
        operator=user.name or user.username or "",
        user_id=int(user.id or 0),
        dedupe_key=f"jst_pending:{key}:{task_id}",
    )
    msg = (
        f"该待办已在队列中（第 {pos} 位），请勿重复提交"
        if is_dup
        else (f"已加入队列（当前排第 {pos} 位），可继续处理其他待办" if pos > 1 else "已提交并加入队列重跑，可到「队列中心」查看进度")
    )
    return {
        "ok": True,
        "started": True,
        "queued": pos > 1,
        "duplicate": is_dup,
        "queue_task_id": qtask["id"],
        "queue_position": pos,
        "message": msg,
    }


@router.post("/pending/{task_id}/rematch")
def pending_rematch(task_id: str, data: RematchIn, user: User = Depends(get_current_user)):
    """重新完全匹配：把与系统商品**名称/编码 100% 完全相同**的待补全商品自动关联，并加入队列依次重新出库。

    只认 100% 同名（忽略空格与大小写），不做任何前缀/相似度猜测 ——
    商品资料维护好后点一下即可，多条待办可连续点击排队重跑，不再报 409。
    """
    key = get_current_key()
    task = next((t for t in st.pending_open(key) if t.get("id") == task_id), None)
    if not task:
        raise HTTPException(404, "待办不存在或已被处理")
    if task.get("type") != "unmapped":
        raise HTTPException(400, "只有「商品资料待补全」的待办能重新匹配")

    matched, left = runner.exact_rematch(key, task.get("items") or [], data.only_codes or None)
    msg = (f"按 100% 同名匹配到 {len(matched)} 种，还有 {len(left)} 种没匹配到（需人工选择）"
           if matched else f"没有名称/编码完全一致的商品（{len(left)} 种待人工选择）")
    if not matched or data.dry_run:
        return {"ok": True, "started": False, "dry_run": bool(data.dry_run),
                "matched": matched, "left": left, "message": msg}

    label = (task.get("message") or "").replace("\n", " ").strip()[:30]
    qtask, is_dup, pos = enqueue_task(
        "sync",
        "jst_rematch",
        f"完全匹配重跑：{label or task_id}",
        {"task_id": task_id, "mappings": matched},
        summary=f"命中 {len(matched)} 种 · 剩余 {len(left)} 种",
        warehouse_key=key,
        operator=user.name or user.username or "",
        user_id=int(user.id or 0),
        dedupe_key=f"jst_pending:{key}:{task_id}",
    )
    tail = (
        f"；该待办已在队列中（第 {pos} 位），未重复提交"
        if is_dup
        else (f"；已加入队列排队（第 {pos} 位），可继续处理下一条" if pos > 1 else "；已加入队列开始重新导入出库")
    )
    return {
        "ok": True,
        "started": True,
        "queued": pos > 1,
        "duplicate": is_dup,
        "queue_task_id": qtask["id"],
        "queue_position": pos,
        "dry_run": False,
        "matched": matched,
        "left": left,
        "message": f"{msg}{tail}",
    }


@router.post("/pending/{task_id}/push-warehouse")
def pending_push_warehouse(task_id: str, data: PushWhIn, user: User = Depends(get_current_user)):
    """把「商品资料待补全」待办涉及的单推到另一个分仓出库（dry_run 同步返回试算，正式推送入 sync 队列）。"""
    key = get_current_key()
    task = next((t for t in st.pending_open(key) if t.get("id") == task_id), None)
    if not task:
        raise HTTPException(404, "待办不存在或已被处理")
    if task.get("type") != "unmapped":
        raise HTTPException(400, "只有「商品资料待补全」的待办能推送到其他分仓")
    target = (data.target_key or "").strip()
    if not target:
        raise HTTPException(400, "请选择要推送到的分仓")
    if target == key:
        raise HTTPException(400, "目标分仓就是当前分仓，请选择其它分仓")
    if target not in {w.get("key") for w in get_warehouses()}:
        raise HTTPException(404, f"分仓不存在：{target}")

    # 推送范围：没传 codes = 待办全部商品；传了就只推勾选的（必须是待办里有的）
    all_codes = [str(it.get("external_code")) for it in (task.get("items") or []) if it.get("external_code")]
    if data.codes is None:
        codes = all_codes
    else:
        picked = {str(c).strip() for c in data.codes if str(c).strip()}
        codes = [c for c in all_codes if c in picked]
        if not codes:
            raise HTTPException(400, "请至少勾选一种要推送的商品")

    if not data.dry_run:
        target_name = _wh_label(target)
        qtask, is_dup, pos = enqueue_task(
            "sync",
            "jst_push_warehouse",
            f"推其他仓出库 → {target_name}",
            {
                "task_id": task_id,
                "target_key": target,
                "codes": codes,
                "mappings": [m.model_dump() for m in (data.mappings or [])],
                "only_affected": bool(data.only_affected),
            },
            summary=f"推送 {len(codes)} 种 · 补选关联 {len(data.mappings or [])} 条 · 待办 {task_id}",
            warehouse_key=key,
            operator=user.name or user.username or "",
            user_id=int(user.id or 0),
            dedupe_key=f"jst_push:{key}:{task_id}:{target}",
        )
        msg = (
            f"该推送任务已在队列中（第 {pos} 位），未重复提交"
            if is_dup
            else (f"已加入同步队列（第 {pos} 位），可先关闭窗口" if pos > 1 else "已加入同步队列推送出库，可先关闭窗口")
        )
        return {
            "ok": True,
            "queued": True,
            "duplicate": is_dup,
            "queue_task_id": qtask["id"],
            "queue_position": pos,
            "target": target,
            "target_name": target_name,
            "message": msg,
        }

    wh = st.wh_of(st.load(), target)
    return runner.push_to_warehouse(
        key, target,
        files=[str(p) for p in (task.get("file_paths") or []) if p],
        codes=codes,
        mappings=[m.model_dump() for m in (data.mappings or [])],
        operator=wh.get("operator") or "",
        user_name=user.name,
        dry_run=True,
        only_affected=bool(data.only_affected),
        skip_imported=bool(wh.get("skip_imported", True)),
    )


@router.post("/pending/{task_id}/dismiss")
def pending_dismiss(task_id: str, user: User = Depends(get_current_user)):
    """忽略一条待办（不再提醒；不影响已导入的数据）。"""
    key = get_current_key()
    t = st.close_pending(key, task_id, status="dismissed", note=f"由 {user.name} 忽略")
    if not t:
        raise HTTPException(404, "待办不存在")
    return {"ok": True, "task": _public_task(t)}
