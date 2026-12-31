"""持久化双通道后台任务队列引擎（中央库 task_queue）。

通道：
- ``doc``：单据与台账写入串行工作线程（入库/出库/退货/盘点/AI 识别提交/微信待办确认/管理账等），
  点击即入队返回并可立即关闭弹窗，按序安全写库（彻底规避 SQLite 并发写锁竞争）。
- ``sync``：外部同步与重跑串行工作线程（聚水潭完全匹配/重试/推其他仓/立即执行/POP 导入/鲜货拉单/广告补抓等），
  允许多条任务排队依次执行，不再被 409 "已有任务在执行中" 阻断。
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import urlsplit

from sqlalchemy import desc, func, select

from .auth import COOKIE_NAME, make_token
from .database import (
    DEFAULT_WAREHOUSE_KEY,
    current_warehouse_name,
    get_sessionmaker,
    set_request_key,
)
from .models import TaskQueueItem

# ---------------------------------------------------------------- 白名单校验
_ALLOWED_API_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 入库
    ("POST", re.compile(r"^/api/inbounds$")),
    ("POST", re.compile(r"^/api/inbounds/batch$")),
    ("POST", re.compile(r"^/api/inbounds/purchase-return$")),
    ("POST", re.compile(r"^/api/inbounds/\d+/return$")),
    ("PUT", re.compile(r"^/api/inbounds/\d+$")),
    ("DELETE", re.compile(r"^/api/inbounds/\d+$")),
    ("POST", re.compile(r"^/api/inbounds/batch-delete$")),
    # 出库
    ("POST", re.compile(r"^/api/outbounds$")),
    ("POST", re.compile(r"^/api/outbounds/quick-recovery$")),
    ("POST", re.compile(r"^/api/outbounds/price-discount$")),
    ("POST", re.compile(r"^/api/outbounds/\d+/return$")),
    ("PUT", re.compile(r"^/api/outbounds/\d+$")),
    ("DELETE", re.compile(r"^/api/outbounds/\d+$")),
    ("POST", re.compile(r"^/api/outbounds/batch-delete$")),
    # 盘点
    ("POST", re.compile(r"^/api/adjust$")),
    ("DELETE", re.compile(r"^/api/adjustments/\d+$")),
    # 其他收支 / 财务 / 待付款
    ("POST", re.compile(r"^/api/other-expenses$")),
    ("PUT", re.compile(r"^/api/other-expenses/\d+$")),
    ("DELETE", re.compile(r"^/api/other-expenses/\d+$")),
    ("POST", re.compile(r"^/api/finance$")),
    ("DELETE", re.compile(r"^/api/finance/\d+$")),
    ("POST", re.compile(r"^/api/payables/pay$")),
    ("POST", re.compile(r"^/api/payables/pay-batch$")),
    # 微信待办 & AI 自动入库驳回
    ("POST", re.compile(r"^/api/wechat/todos/\d+/confirm$")),
    ("POST", re.compile(r"^/api/wechat/todos/\d+/confirm-ledger$")),
    ("POST", re.compile(r"^/api/wechat/todos/\d+/reject$")),
    ("POST", re.compile(r"^/api/ai/reviews/\d+/reject$")),
    # 管理账中心
    ("POST", re.compile(r"^/api/ledger$")),
    ("PUT", re.compile(r"^/api/ledger/\d+$")),
    ("DELETE", re.compile(r"^/api/ledger/\d+$")),
    ("POST", re.compile(r"^/api/ledger/ai-confirm$")),
    ("POST", re.compile(r"^/api/ledger/migrate-legacy$")),
    ("POST", re.compile(r"^/api/stock-loss/close$")),
    # 鲜货 / 入仓
    ("POST", re.compile(r"^/api/fresh/stocktake-apply$")),
    ("POST", re.compile(r"^/api/warehouse-in$")),
    ("PUT", re.compile(r"^/api/warehouse-in/\d+$")),
    ("POST", re.compile(r"^/api/warehouse-in/import/confirm$")),
    ("POST", re.compile(r"^/api/warehouse-in/freight/apply$")),
    ("POST", re.compile(r"^/api/warehouse-in/batch-delete$")),
    # 批量导入 / 刷单 / POP 待办
    ("POST", re.compile(r"^/api/jushuitan/confirm$")),
    ("POST", re.compile(r"^/api/import/inbounds/confirm$")),
    ("POST", re.compile(r"^/api/import/outbounds/confirm$")),
    ("POST", re.compile(r"^/api/brush-out/manual/confirm$")),
    ("POST", re.compile(r"^/api/pop-auto/pending/resolve$")),
)

CHANNELS = ("doc", "sync")
_ACTIVE_STATUSES = ("queued", "running")
_FINISHED_STATUSES = ("done", "failed", "cancelled", "ignored")

# 会写「分仓库」SQLite 库的 sync 通道任务类型：这些任务跑的时候一直占着那个库的写锁
# （聚水潭补单一次几百张单要跑几分钟），同仓的 doc 通道任务这时去写就会 database is locked。
# 广告补抓等只写中央库，不在此列（不该挡住单据任务）。
_SYNC_WAREHOUSE_WRITERS = frozenset({
    "jst_rematch", "jst_resolve", "jst_run", "jst_push_warehouse",
    "pop_run", "fresh_sync_jst",
})

# ---------------------------------------------------------------- 运行时状态与测试注入
_DB_LOCK = threading.Lock()
_WAKE_EVENTS: dict[str, threading.Event] = {
    "doc": threading.Event(),
    "sync": threading.Event(),
}
_STOP_EVENT = threading.Event()
_WORKERS: dict[str, threading.Thread] = {}
_WORKERS_STARTED = False

_APP_PROVIDER: Callable[[], Any] | None = None
_CENTRAL_SM_OVERRIDE: Any = None


def set_app_provider(provider: Callable[[], Any] | None) -> None:
    """单元测试注入自定义 FastAPI app 提供者。"""
    global _APP_PROVIDER
    _APP_PROVIDER = provider


def set_central_sessionmaker(sm: Any) -> None:
    """单元测试注入自定义中央库 sessionmaker。"""
    global _CENTRAL_SM_OVERRIDE
    _CENTRAL_SM_OVERRIDE = sm


def _get_app():
    if _APP_PROVIDER is not None:
        return _APP_PROVIDER()
    from .main import app as main_app

    return main_app


def _central_session():
    if _CENTRAL_SM_OVERRIDE is not None:
        return _CENTRAL_SM_OVERRIDE()
    return get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()


def _safe_wh_name(wh_key: str) -> str:
    if not wh_key:
        return ""
    try:
        return current_warehouse_name(wh_key)
    except Exception:
        return wh_key


def is_allowed_api_call(method: str, path: str) -> bool:
    """校验 api_call 任务是否命中允许的业务写接口白名单。"""
    m = (method or "").strip().upper()
    raw_path = (path or "").strip()
    if not raw_path.startswith("/api/"):
        return False
    split = urlsplit(raw_path)
    clean_path = split.path.rstrip("/") or "/"
    if clean_path.startswith("/api/auth/"):
        return False
    for rule_method, pat in _ALLOWED_API_RULES:
        if m == rule_method and pat.match(clean_path):
            return True
    return False


# ---------------------------------------------------------------- JSON / 序列化
def _json_loads(raw: str, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def _json_dumps(data: Any) -> str:
    try:
        return json.dumps(data, ensure_ascii=False, default=str)
    except Exception:
        return "{}"


def _serialize(item: TaskQueueItem, *, position: int = 0) -> dict[str, Any]:
    elapsed_sec = 0.0
    if item.started_at:
        end_t = item.finished_at or datetime.now()
        elapsed_sec = max(0.0, round((end_t - item.started_at).total_seconds(), 1))
    return {
        "id": item.id,
        "channel": item.channel or "doc",
        "task_type": item.task_type or "",
        "title": item.title or "",
        "summary": item.summary or "",
        "warehouse_key": item.warehouse_key or "",
        "warehouse_name": item.warehouse_name or _safe_wh_name(item.warehouse_key or ""),
        "operator": item.operator or "",
        "user_id": int(item.user_id or 0),
        "status": item.status or "queued",
        "step": item.step or "",
        "progress_current": int(item.progress_current or 0),
        "progress_total": int(item.progress_total or 0),
        "dedupe_key": item.dedupe_key or "",
        "position": position,
        "payload": _json_loads(item.payload_json, {}),
        "result": _json_loads(item.result_json, {}),
        "result_message": item.result_message or "",
        "error": item.error or "",
        "elapsed_sec": elapsed_sec,
        "created_at": item.created_at.strftime("%Y-%m-%d %H:%M:%S") if item.created_at else "",
        "started_at": item.started_at.strftime("%Y-%m-%d %H:%M:%S") if item.started_at else "",
        "finished_at": item.finished_at.strftime("%Y-%m-%d %H:%M:%S") if item.finished_at else "",
    }


def _queue_position_locked(db, item: TaskQueueItem) -> int:
    if item.status == "running":
        return 0
    if item.status != "queued":
        return 0
    ahead_running = db.scalar(
        select(func.count(TaskQueueItem.id)).where(
            TaskQueueItem.channel == item.channel,
            TaskQueueItem.status == "running",
        )
    ) or 0
    ahead_queued = db.scalar(
        select(func.count(TaskQueueItem.id)).where(
            TaskQueueItem.channel == item.channel,
            TaskQueueItem.status == "queued",
            TaskQueueItem.id <= item.id,
        )
    ) or 1
    return int(ahead_running) + int(ahead_queued)


# ---------------------------------------------------------------- 队列核心 API
def enqueue_task(
    channel: str,
    task_type: str,
    title: str,
    payload: dict[str, Any] | None = None,
    *,
    summary: str = "",
    warehouse_key: str = "",
    operator: str = "",
    user_id: int = 0,
    dedupe_key: str = "",
    allow_recent_done_dedupe_sec: int = 0,
) -> tuple[dict[str, Any], bool, int]:
    """写入一条排队任务。返回 ``(task_dict, is_duplicate, position)``。"""
    ch = channel if channel in CHANNELS else "doc"
    dk = (dedupe_key or "").strip()[:128]
    wh = (warehouse_key or DEFAULT_WAREHOUSE_KEY).strip()
    wh_name = _safe_wh_name(wh)
    payload_dict = payload if isinstance(payload, dict) else {}

    with _DB_LOCK:
        db = _central_session()
        try:
            if dk:
                active = db.scalar(
                    select(TaskQueueItem)
                    .where(
                        TaskQueueItem.dedupe_key == dk,
                        TaskQueueItem.status.in_(_ACTIVE_STATUSES),
                    )
                    .order_by(desc(TaskQueueItem.id))
                    .limit(1)
                )
                if active is not None:
                    pos = _queue_position_locked(db, active)
                    return _serialize(active, position=pos), True, pos
                if allow_recent_done_dedupe_sec > 0:
                    cutoff = datetime.now() - timedelta(seconds=int(allow_recent_done_dedupe_sec))
                    recent = db.scalar(
                        select(TaskQueueItem)
                        .where(
                            TaskQueueItem.dedupe_key == dk,
                            TaskQueueItem.status == "done",
                            TaskQueueItem.finished_at >= cutoff,
                        )
                        .order_by(desc(TaskQueueItem.id))
                        .limit(1)
                    )
                    if recent is not None:
                        return _serialize(recent, position=0), True, 0

            item = TaskQueueItem(
                channel=ch,
                task_type=(task_type or "api_call").strip()[:48],
                title=(title or "后台任务").strip()[:255],
                summary=(summary or "").strip()[:500],
                warehouse_key=wh,
                warehouse_name=wh_name,
                operator=(operator or "").strip()[:64],
                user_id=int(user_id or 0),
                status="queued",
                step="排队等待中",
                progress_current=0,
                progress_total=0,
                dedupe_key=dk,
                payload_json=_json_dumps(payload_dict),
                result_json="{}",
                result_message="",
                error="",
                created_at=datetime.now(),
            )
            db.add(item)
            db.commit()
            db.refresh(item)
            pos = _queue_position_locked(db, item)
            out = _serialize(item, position=pos)
        finally:
            db.close()

    _WAKE_EVENTS[ch].set()
    return out, False, pos


def get_task(task_id: int) -> dict[str, Any] | None:
    db = _central_session()
    try:
        item = db.get(TaskQueueItem, int(task_id))
        if not item:
            return None
        pos = _queue_position_locked(db, item)
        return _serialize(item, position=pos)
    finally:
        db.close()


def list_tasks(
    warehouse_key: str = "",
    channel: str = "all",
    limit: int = 80,
) -> dict[str, Any]:
    """查询队列三栏数据（running / queued / finished）与计数。"""
    lim = max(1, min(int(limit or 80), 200))
    wh = (warehouse_key or "").strip()
    ch = (channel or "all").strip().lower()

    db = _central_session()
    try:
        base_q = select(TaskQueueItem)
        if wh and wh != "all":
            base_q = base_q.where(TaskQueueItem.warehouse_key == wh)
        if ch in CHANNELS:
            base_q = base_q.where(TaskQueueItem.channel == ch)

        running_rows = list(
            db.scalars(
                base_q.where(TaskQueueItem.status == "running").order_by(TaskQueueItem.id.asc())
            ).all()
        )
        queued_rows = list(
            db.scalars(
                base_q.where(TaskQueueItem.status == "queued").order_by(TaskQueueItem.id.asc())
            ).all()
        )
        finished_rows = list(
            db.scalars(
                base_q.where(TaskQueueItem.status.in_(_FINISHED_STATUSES))
                .order_by(desc(TaskQueueItem.finished_at), desc(TaskQueueItem.id))
                .limit(lim)
            ).all()
        )

        # 统计同筛选范围的完整数量（finished 不受 limit 截断影响）
        cnt_q = select(TaskQueueItem.status, func.count(TaskQueueItem.id)).group_by(TaskQueueItem.status)
        if wh and wh != "all":
            cnt_q = cnt_q.where(TaskQueueItem.warehouse_key == wh)
        if ch in CHANNELS:
            cnt_q = cnt_q.where(TaskQueueItem.channel == ch)
        cnt_map = {str(st): int(n) for st, n in db.execute(cnt_q).all()}

        # 排队序号：按各通道内位置编号（展示用）
        ch_pos: dict[str, int] = {}
        queued_out = []
        for row in queued_rows:
            c = row.channel or "doc"
            ch_pos[c] = ch_pos.get(c, 0) + 1
            queued_out.append(_serialize(row, position=ch_pos[c]))

        running_out = [_serialize(r, position=0) for r in running_rows]
        finished_out = [_serialize(r, position=0) for r in finished_rows]
        running_n = cnt_map.get("running", 0)
        queued_n = cnt_map.get("queued", 0)
        done_n = cnt_map.get("done", 0)
        failed_n = cnt_map.get("failed", 0)
        cancelled_n = cnt_map.get("cancelled", 0)
        ignored_n = cnt_map.get("ignored", 0)
        return {
            "running": running_out,
            "queued": queued_out,
            "finished": finished_out,
            "counts": {
                "running": running_n,
                "queued": queued_n,
                "done": done_n,
                "failed": failed_n,
                "cancelled": cancelled_n,
                "ignored": ignored_n,
                "active": running_n + queued_n,
            },
        }
    finally:
        db.close()


def cancel_task(task_id: int) -> dict[str, Any]:
    """取消排队中的任务；已开始或已结束抛 ValueError/LookupError。"""
    with _DB_LOCK:
        db = _central_session()
        try:
            item = db.get(TaskQueueItem, int(task_id))
            if not item:
                raise LookupError("任务不存在")
            if item.status != "queued":
                raise RuntimeError(f"任务当前状态为「{item.status}」，仅排队中的任务可以取消")
            item.status = "cancelled"
            item.step = "已取消"
            item.finished_at = datetime.now()
            item.result_message = "用户取消排队"
            db.commit()
            db.refresh(item)
            return _serialize(item)
        finally:
            db.close()


def ignore_task(task_id: int) -> dict[str, Any]:
    """把失败/已取消的任务标为「已忽略」：记录保留在历史里，但不再计入失败提醒（顶部角标等）。"""
    with _DB_LOCK:
        db = _central_session()
        try:
            item = db.get(TaskQueueItem, int(task_id))
            if not item:
                raise LookupError("任务不存在")
            if item.status not in ("failed", "cancelled"):
                raise RuntimeError(f"任务当前状态为「{item.status}」，仅失败或已取消的任务可以忽略")
            item.status = "ignored"
            item.step = "已忽略"
            if not item.finished_at:
                item.finished_at = datetime.now()
            db.commit()
            db.refresh(item)
            return _serialize(item)
        finally:
            db.close()


def retry_task(task_id: int, *, user_id: int = 0, operator: str = "") -> tuple[dict[str, Any], int]:
    """重试失败或已取消的任务（创建新任务入队）。"""
    db = _central_session()
    try:
        orig = db.get(TaskQueueItem, int(task_id))
        if not orig:
            raise LookupError("原任务不存在")
        if orig.status not in ("failed", "cancelled"):
            raise RuntimeError("仅失败或已取消的任务可重试")
        ch = orig.channel or "doc"
        task_type = orig.task_type or "api_call"
        title = orig.title or "重试任务"
        summary = orig.summary or ""
        wh = orig.warehouse_key or DEFAULT_WAREHOUSE_KEY
        op = operator or orig.operator or ""
        uid = int(user_id or orig.user_id or 0)
        payload = _json_loads(orig.payload_json, {})
    finally:
        db.close()

    new_task, _dup, pos = enqueue_task(
        ch,
        task_type,
        title,
        payload,
        summary=summary,
        warehouse_key=wh,
        operator=op,
        user_id=uid,
        dedupe_key="",
    )
    return new_task, pos


def delete_task(task_id: int) -> bool:
    """删除非活跃历史任务记录。"""
    with _DB_LOCK:
        db = _central_session()
        try:
            item = db.get(TaskQueueItem, int(task_id))
            if not item:
                return False
            if item.status in _ACTIVE_STATUSES:
                raise RuntimeError("排队中或执行中的任务不能删除，请先取消排队")
            db.delete(item)
            db.commit()
            return True
        finally:
            db.close()


def clear_finished(warehouse_key: str = "", include_failed: bool = False) -> int:
    """清理已完成 / 已忽略 / 已取消（可选含失败）的历史任务。"""
    statuses = ("done", "cancelled", "ignored") if not include_failed else _FINISHED_STATUSES
    wh = (warehouse_key or "").strip()
    with _DB_LOCK:
        db = _central_session()
        try:
            q = select(TaskQueueItem).where(TaskQueueItem.status.in_(statuses))
            if wh and wh != "all":
                q = q.where(TaskQueueItem.warehouse_key == wh)
            rows = list(db.scalars(q).all())
            for r in rows:
                db.delete(r)
            db.commit()
            return len(rows)
        finally:
            db.close()


def update_task_progress(
    task_id: int,
    step: str = "",
    current: int | None = None,
    total: int | None = None,
) -> None:
    """工作线程安全更新执行步骤与进度。"""
    with _DB_LOCK:
        db = _central_session()
        try:
            item = db.get(TaskQueueItem, int(task_id))
            if not item:
                return
            if step:
                item.step = str(step)[:255]
            if current is not None:
                item.progress_current = int(current)
            if total is not None:
                item.progress_total = int(total)
            db.commit()
        finally:
            db.close()


# ---------------------------------------------------------------- 纯 stdlib ASGI 内部调用
async def _asgi_call_async(
    app,
    method: str,
    full_path: str,
    body: Any,
    *,
    user_id: int,
    warehouse_key: str,
) -> tuple[int, Any]:
    split = urlsplit(full_path)
    path = split.path or "/"
    query_bytes = (split.query or "").encode("latin-1")
    body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""

    token = make_token(int(user_id or 1), warehouse_key or DEFAULT_WAREHOUSE_KEY)
    cookie_header = f"{COOKIE_NAME}={token}".encode("latin-1")

    headers = [
        (b"host", b"internal.queue"),
        (b"cookie", cookie_header),
        (b"accept", b"application/json"),
    ]
    if body is not None:
        headers.append((b"content-type", b"application/json; charset=utf-8"))
        headers.append((b"content-length", str(len(body_bytes)).encode("ascii")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query_bytes,
        "headers": headers,
        "client": ("127.0.0.1", 0),
        "server": ("127.0.0.1", 0),
    }

    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    resp_status = 500
    resp_chunks: list[bytes] = []

    async def send(message):
        nonlocal resp_status
        if message.get("type") == "http.response.start":
            resp_status = int(message.get("status") or 500)
        elif message.get("type") == "http.response.body":
            chunk = message.get("body") or b""
            if chunk:
                resp_chunks.append(chunk)

    await app(scope, receive, send)
    raw = b"".join(resp_chunks).decode("utf-8", errors="replace")
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
    return resp_status, parsed


def _invoke_asgi_json(
    method: str,
    full_path: str,
    body: Any = None,
    *,
    user_id: int = 1,
    warehouse_key: str = DEFAULT_WAREHOUSE_KEY,
) -> Any:
    """用标准库 asyncio 调用 FastAPI ASGI app，无需 httpx 依赖。非 2xx 抛出带详情的 RuntimeError。"""
    app = _get_app()
    status, data = asyncio.run(
        _asgi_call_async(
            app,
            method,
            full_path,
            body,
            user_id=user_id,
            warehouse_key=warehouse_key,
        )
    )
    if status >= 400:
        msg = f"HTTP {status}"
        if isinstance(data, dict):
            detail = data.get("detail")
            if isinstance(detail, str) and detail:
                msg = detail
            elif isinstance(detail, dict) and detail.get("message"):
                msg = str(detail["message"])
            elif data.get("message"):
                msg = str(data["message"])
            elif data.get("error"):
                msg = str(data["error"])
        elif isinstance(data, str) and data.strip():
            msg = data.strip()[:300]
        raise RuntimeError(msg)
    return data


# ---------------------------------------------------------------- 辅助函数
def _round2(v: Any) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _summarize_api_result(title: str, data: Any) -> str:
    if not isinstance(data, dict):
        return f"{title} 已完成"
    if data.get("message"):
        return str(data["message"])
    parts = []
    if data.get("created") is not None:
        parts.append(f"新建 {data['created']} 条")
    elif isinstance(data.get("created_inbound_ids"), list):
        parts.append(f"入库 {len(data['created_inbound_ids'])} 条")
    elif data.get("created_count") is not None:
        parts.append(f"入账 {data['created_count']} 笔")
    elif isinstance(data.get("created_ledger_ids"), list):
        parts.append(f"入账 {len(data['created_ledger_ids'])} 笔")
    if data.get("failed_count"):
        parts.append(f"失败 {data['failed_count']} 条")
    if data.get("ledger_synced"):
        parts.append(f"同步管理账 {data['ledger_synced']} 笔")
    if data.get("code"):
        parts.append(f"单号 {data['code']}")
    if data.get("outbound_code"):
        parts.append(f"出库 {data['outbound_code']}")
    if data.get("deleted") is not None:
        parts.append(f"删除 {data['deleted']} 条")
    if data.get("updated") is not None:
        parts.append(f"更新 {data['updated']} 条")
    return " · ".join(parts) if parts else f"{title} 已完成"


def _ai_rows_of(result: dict[str, Any]) -> list[dict[str, Any]]:
    """与前端 evaRowsOf 保持同一口径，供 multi 子操作使用。"""
    r = result if isinstance(result, dict) else {}
    ty = r.get("type")
    lines = [ln for ln in (r.get("lines") or []) if isinstance(ln, dict) and not ln.get("_deleted")]
    if ty == "recovery":
        return lines
    if ty == "discount":
        return lines
    if ty == "pay_settle":
        return [ln for ln in lines if ln.get("selected")]
    if ty == "expense":
        return [
            {
                "kind": "income" if ln.get("kind") == "income" else "expense",
                "category": str(ln.get("category") or "其他").strip(),
                "amount": _round2(abs(float(ln.get("amount") or 0))),
                "fee": 0.0 if ln.get("kind") == "income" else _round2(max(0.0, float(ln.get("fee") or 0))),
                "pay_status": "paid" if ln.get("kind") == "income" else ("unpaid" if ln.get("pay_status") == "unpaid" else "paid"),
                "date": ln.get("date") or r.get("date") or datetime.now().strftime("%Y-%m-%d"),
                "remark": str(ln.get("remark") or "").strip(),
            }
            for ln in lines
        ]
    out = []
    for ln in lines:
        pid = int(ln.get("product_id") or 0)
        new_name = str(ln.get("recognized_name") or ln.get("product_name") or "").strip()
        new_spec = None
        if not pid and (ln.get("new_product") or ln.get("ambiguous") or new_name):
            if isinstance(ln.get("new_product"), dict) and ln["new_product"].get("name"):
                new_spec = ln["new_product"]
            elif new_name:
                new_spec = {
                    "name": new_name,
                    "category": ln.get("category") or "stock",
                    "unit": ln.get("unit") or ln.get("recognized_unit") or "个",
                }
        qty = float(ln.get("stock_adjust") if ty == "stocktake" else (ln.get("quantity") or 0))
        pay_status = ln.get("pay_status") or ("unpaid" if ln.get("paid") is False else "paid")
        if pay_status not in ("paid", "partial", "unpaid"):
            pay_status = "paid"
        out.append(
            {
                "product_id": pid,
                "new_product": new_spec,
                "quantity": qty,
                "unit": str(ln.get("unit") or ln.get("recognized_unit") or "个").strip(),
                "unit_price": float(ln.get("unit_price") or 0),
                "pay_status": pay_status,
                "paid": pay_status == "paid",
                "paid_amount": _round2(ln.get("paid_amount")),
                "adjust_amount": _round2(ln.get("adjust_amount")),
                "freight": _round2(max(0.0, float(ln.get("freight") or 0))),
                "handling": _round2(max(0.0, float(ln.get("handling") or 0))),
                "fee": _round2(max(0.0, float(ln.get("fee") or 0))),
                "date": ln.get("date") or r.get("date") or datetime.now().strftime("%Y-%m-%d"),
                "auto_created": bool(ln.get("auto_created")),
            }
        )
    return out


def _ai_charges_from_action(act: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(act, dict) or act.get("type") != "outbound":
        return None
    auto = [
        {
            "product_id": p.get("product_id"),
            "unit": p.get("unit"),
            "quantity": p.get("quantity"),
            "cogs": None,
        }
        for p in (act.get("pack_lines") or [])
        if isinstance(p, dict) and p.get("source") != "识别"
    ]
    extra = [
        {
            "product_id": p.get("product_id"),
            "unit": p.get("unit"),
            "quantity": p.get("quantity"),
            "cogs": p.get("cogs"),
        }
        for p in (act.get("extra_pack_lines") or [])
        if isinstance(p, dict)
    ]
    cats = act.get("settle_cats")
    if isinstance(cats, list):
        cats_str = ",".join(str(x) for x in cats if x)
    else:
        cats_str = str(cats or "")
    if not cats_str:
        cats_str = "material,labor,express"
    return {
        "pack_lines": auto + extra,
        "fee_total": float(act.get("fee_total") or 0),
        "settle_cats": cats_str,
        "auto_express": act.get("auto_express") is not False,
        "remark": str(act.get("charge_remark") or ""),
    }


def _exec_ai_doc_submit(
    task_id: int,
    payload: dict[str, Any],
    *,
    user_id: int,
    warehouse_key: str,
    progress_cb: Callable[[str, int, int], None] | None = None,
) -> tuple[dict[str, Any], str]:
    """完整镜像前端 submitDocRows，按单据类型调既有 REST 接口写库。"""
    doc_type = str(payload.get("type") or "inbound").strip()
    party = str(payload.get("party") or "").strip()
    remark = str(payload.get("remark") or "").strip()
    image_url = str(payload.get("imageUrl") or payload.get("image_url") or "").strip()
    rows = payload.get("rows") or []
    op = str(payload.get("op") or "").strip()
    charges = payload.get("charges")
    fee = float(payload.get("fee") or 0)
    date_val = str(payload.get("date") or datetime.now().strftime("%Y-%m-%d")).strip()
    inv = f"[票据] {image_url}" if image_url else ""

    def step(msg: str, cur: int = 0, total: int = 0):
        if progress_cb:
            progress_cb(msg, cur, total)
        else:
            update_task_progress(task_id, msg, cur, total)

    if doc_type == "multi":
        total_n = 0
        acts = rows if isinstance(rows, list) else []
        for idx, act in enumerate(acts, 1):
            if not isinstance(act, dict):
                continue
            sub_type = str(act.get("type") or "inbound")
            sub_party = str(act.get("customer") if sub_type == "outbound" else (act.get("supplier") if sub_type == "inbound" else "") or "")
            sub_res, _ = _exec_ai_doc_submit(
                task_id,
                {
                    "type": sub_type,
                    "party": sub_party,
                    "remark": act.get("remark") or remark,
                    "imageUrl": act.get("image_url") or image_url,
                    "rows": _ai_rows_of(act),
                    "op": op,
                    "charges": _ai_charges_from_action(act) if sub_type == "outbound" else None,
                    "fee": float(act.get("fee") or 0),
                    "date": act.get("date") or date_val,
                },
                user_id=user_id,
                warehouse_key=warehouse_key,
                progress_cb=lambda m, c, t, _i=idx, _a=len(acts): step(f"复合单据 {_i}/{_a}：{m}", _i, _a),
            )
            total_n += int(sub_res.get("count") or 0)
        return {"type": "multi", "count": total_n, "ai_job_id": payload.get("ai_job_id")}, f"复合单据全部提交成功（共 {total_n} 条）"

    if doc_type == "recovery":
        n = 0
        total = len(rows)
        for idx, r in enumerate(rows, 1):
            qty = max(0.0, float(r.get("quantity") or 0))
            if not r.get("product_id") or qty <= 0:
                continue
            rev = _round2(max(0.0, float(r.get("revenue") or 0)))
            out_price = float(r.get("out_price") or (round(rev / qty, 4) if qty > 0 else 0))
            cm = r.get("cost_mode") if r.get("cost_mode") in ("auto", "batches", "custom") else "auto"
            rmk = " ".join(x for x in (str(r.get("remark") or ""), str(r.get("cost_note") or ""), remark, inv) if x)
            step(f"正在录入二次转手 {idx}/{total}", idx, total)
            _invoke_asgi_json(
                "POST",
                "/api/outbounds/quick-recovery",
                {
                    "date": r.get("date") or date_val,
                    "product_id": int(r["product_id"]),
                    "unit": r.get("unit") or "公斤",
                    "in_quantity": float(r.get("in_quantity") or 0),
                    "in_price": float(r.get("in_price") or 0),
                    "out_quantity": qty,
                    "out_price": out_price,
                    "customer": str(r.get("customer") or party or ""),
                    "remark": rmk,
                    "cost_mode": cm,
                    "cost_unit_price": None if cm == "auto" else (float(r["cost_unit_price"]) if r.get("cost_unit_price") is not None else None),
                },
                user_id=user_id,
                warehouse_key=warehouse_key,
            )
            n += 1
        return {"type": "recovery", "count": n, "ai_job_id": payload.get("ai_job_id")}, f"二次转手入账成功（{n} 笔）"

    if doc_type == "discount":
        n = 0
        total = len(rows)
        for idx, r in enumerate(rows, 1):
            amt = _round2(abs(float(r.get("discount_amount") or 0)))
            if not r.get("product_id") or amt <= 0:
                continue
            qty = max(0.0, float(r.get("qty") or 0))
            step(f"正在录入价格折让 {idx}/{total}", idx, total)
            _invoke_asgi_json(
                "POST",
                "/api/outbounds/price-discount",
                {
                    "product_id": int(r["product_id"]),
                    "date": r.get("date") or date_val,
                    "discount_amount": amt,
                    "qty": qty,
                    "per_unit_discount": round(amt / qty, 4) if qty > 0 else 0,
                    "customer": str(r.get("customer") or party or ""),
                    "remark": " ".join(x for x in (str(r.get("remark") or ""), remark, inv) if x),
                },
                user_id=user_id,
                warehouse_key=warehouse_key,
            )
            n += 1
        return {"type": "discount", "count": n, "ai_job_id": payload.get("ai_job_id")}, f"价格折让记录成功（{n} 笔）"

    if doc_type == "pay_settle":
        n = 0
        fee_num = _round2(max(0.0, fee))
        total = len(rows)
        for idx, r in enumerate(rows):
            if not r.get("kind") or not r.get("id"):
                continue
            step(f"正在核销账单 {idx + 1}/{total}", idx + 1, total)
            _invoke_asgi_json(
                "POST",
                "/api/payables/pay",
                {
                    "kind": r["kind"],
                    "id": int(r["id"]),
                    "paid": True,
                    "fee": fee_num if idx == 0 else 0.0,
                    "date": date_val,
                },
                user_id=user_id,
                warehouse_key=warehouse_key,
            )
            n += 1
        return {"type": "pay_settle", "count": n, "ai_job_id": payload.get("ai_job_id")}, f"已核销结清 {n} 笔待付款账单"

    if doc_type == "expense":
        n = 0
        total = len(rows)
        for idx, r in enumerate(rows, 1):
            amt = _round2(abs(float(r.get("amount") or 0)))
            if amt <= 0:
                continue
            kind = "income" if r.get("kind") == "income" else "expense"
            rmk = " ".join(x for x in (str(r.get("remark") or ""), remark, inv) if x)
            step(f"正在写入其他收支 {idx}/{total}", idx, total)
            _invoke_asgi_json(
                "POST",
                "/api/other-expenses",
                {
                    "category": str(r.get("category") or "其他").strip(),
                    "amount": amt,
                    "fee": 0.0 if kind == "income" else _round2(max(0.0, float(r.get("fee") or 0))),
                    "date": r.get("date") or date_val,
                    "remark": rmk,
                    "pay_status": "paid" if kind == "income" else ("unpaid" if r.get("pay_status") == "unpaid" else "paid"),
                    "kind": kind,
                },
                user_id=user_id,
                warehouse_key=warehouse_key,
            )
            n += 1
        return {"type": "expense", "count": n, "ai_job_id": payload.get("ai_job_id")}, f"已记录 {n} 笔其他收支"

    # 1) 先创建确认为新物品的商品档案（复用同名商品）
    pend = [r for r in rows if not r.get("product_id") and isinstance(r.get("new_product"), dict) and r["new_product"].get("name")]
    if pend:
        step(f"正在创建 {len(pend)} 个新商品档案…", 0, len(rows))
        d = _invoke_asgi_json(
            "POST",
            "/api/ai/products",
            {
                "items": [
                    {
                        "name": str(r["new_product"].get("name") or "").strip(),
                        "category": r["new_product"].get("category") or "stock",
                        "unit": r.get("unit") or r["new_product"].get("unit") or "个",
                    }
                    for r in pend
                ]
            },
            user_id=user_id,
            warehouse_key=warehouse_key,
        )
        items = (d or {}).get("items") if isinstance(d, dict) else []
        for k, it in enumerate(items or []):
            if k < len(pend) and isinstance(it, dict) and it.get("product_id"):
                pend[k]["product_id"] = int(it["product_id"])

    ok_rows = [r for r in rows if r.get("product_id")]
    if not ok_rows:
        raise RuntimeError("商品创建失败，没有可提交的有效商品行")

    if doc_type == "stocktake":
        n = 0
        total = len(ok_rows)
        for idx, r in enumerate(ok_rows, 1):
            d_val = float(r.get("quantity") or 0)
            if not d_val:
                continue
            step(f"正在提交盘点 {idx}/{total}", idx, total)
            sign = "+" if d_val > 0 else ""
            qty_str = f"{sign}{round(d_val, 6):g}"
            _invoke_asgi_json(
                "POST",
                "/api/adjust",
                {
                    "product_id": int(r["product_id"]),
                    "date": r.get("date") or date_val,
                    "quantity": qty_str,
                    "unit": r.get("unit") or "个",
                    "remark": " ".join(x for x in (remark, inv) if x) or "AI盘点",
                },
                user_id=user_id,
                warehouse_key=warehouse_key,
            )
            n += 1
        return {"type": "stocktake", "count": n, "ai_job_id": payload.get("ai_job_id")}, f"盘点完成（调整 {n} 行）"

    if doc_type == "inbound":
        total = len(ok_rows)
        for idx, r in enumerate(ok_rows, 1):
            rmk = " ".join(x for x in (inv, "[AI自动新增]" if r.get("auto_created") else "", remark) if x)
            pay_status = r.get("pay_status") if r.get("pay_status") in ("paid", "partial", "unpaid") else ("unpaid" if r.get("paid") is False else "paid")
            step(f"正在入库 {idx}/{total}", idx, total)
            _invoke_asgi_json(
                "POST",
                "/api/inbounds",
                {
                    "product_id": int(r["product_id"]),
                    "unit": r.get("unit") or "个",
                    "quantity": float(r.get("quantity") or 0),
                    "unit_price": float(r.get("unit_price") or 0),
                    "supplier": party,
                    "operator": op,
                    "date": r.get("date") or date_val,
                    "remark": rmk,
                    "pay_status": pay_status,
                    "paid_amount": _round2(r.get("paid_amount")) if pay_status == "partial" else 0.0,
                    "adjust_amount": _round2(r.get("adjust_amount")),
                    "freight": _round2(max(0.0, float(r.get("freight") or 0))),
                    "handling": _round2(max(0.0, float(r.get("handling") or 0))),
                    "fee": _round2(max(0.0, float(r.get("fee") or 0))),
                },
                user_id=user_id,
                warehouse_key=warehouse_key,
            )
        return {"type": "inbound", "count": total, "ai_job_id": payload.get("ai_job_id")}, f"入库成功（{total} 行）"

    # outbound：按「日期 + 付款状态」分组建单
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in ok_rows:
        pay = "unpaid" if (r.get("pay_status") == "unpaid" or r.get("paid") is False) else "paid"
        g_date = r.get("date") or date_val
        groups.setdefault((g_date, pay), []).append(r)

    use_charges = charges if (isinstance(charges, dict) and len(groups) == 1) else None
    g_total = len(groups)
    for g_idx, ((g_date, pay), g_rows) in enumerate(groups.items(), 1):
        step(f"正在出库 {g_idx}/{g_total}", g_idx, g_total)
        lines = [
            {
                "product_id": int(r["product_id"]),
                "unit": r.get("unit") or "个",
                "quantity": float(r.get("quantity") or 0),
                "price": float(r.get("unit_price") or 0),
            }
            for r in g_rows
        ]
        charge_rmk = str(use_charges.get("remark") or "") if use_charges else ""
        out_payload: dict[str, Any] = {
            "customer": party,
            "operator": op,
            "date": g_date,
            "remark": " ".join(x for x in (inv, remark, charge_rmk) if x),
            "lines": lines,
            "pack_lines": use_charges.get("pack_lines") or [] if use_charges else [],
            "pay_status": pay,
        }
        if use_charges:
            out_payload["pack_fee_total"] = float(use_charges.get("fee_total") or 0)
            out_payload["settle_cats"] = [x for x in str(use_charges.get("settle_cats") or "").split(",") if x]
            out_payload["auto_express"] = use_charges.get("auto_express") is not False
        _invoke_asgi_json(
            "POST",
            "/api/outbounds",
            out_payload,
            user_id=user_id,
            warehouse_key=warehouse_key,
        )
    return {"type": "outbound", "count": len(ok_rows), "ai_job_id": payload.get("ai_job_id")}, f"出库成功（{len(ok_rows)} 行）"


# ---------------------------------------------------------------- 任务分发器
def _execute_task(item_id: int, snapshot: dict[str, Any]) -> tuple[dict[str, Any], str]:
    task_type = snapshot["task_type"]
    payload = snapshot["payload"]
    wh_key = snapshot["warehouse_key"] or DEFAULT_WAREHOUSE_KEY
    user_id = int(snapshot["user_id"] or 1)
    operator = snapshot["operator"] or "系统"

    set_request_key(wh_key)
    try:
        if task_type == "ai_doc_submit":
            return _exec_ai_doc_submit(item_id, payload, user_id=user_id, warehouse_key=wh_key)

        if task_type == "api_call":
            method = str(payload.get("method") or "POST").upper()
            path = str(payload.get("path") or "").strip()
            body = payload.get("body")
            if not is_allowed_api_call(method, path):
                raise RuntimeError(f"不允许通过队列执行的接口：{method} {path}")
            update_task_progress(item_id, f"正在执行 {snapshot['title']}…", 0, 1)
            data = _invoke_asgi_json(
                method,
                path,
                body,
                user_id=user_id,
                warehouse_key=wh_key,
            )
            msg = _summarize_api_result(snapshot["title"], data)
            return (data if isinstance(data, dict) else {"value": data}), msg

        if task_type in ("jst_rematch", "jst_resolve"):
            from .jst import runner as jst_runner

            jst_task_id = str(payload.get("task_id") or "")
            update_task_progress(item_id, "等待聚水潭执行通道并开始重跑…", 0, 1)
            res = jst_runner.resolve_pending(
                wh_key,
                jst_task_id,
                mappings=payload.get("mappings") or [],
                verify_code=str(payload.get("verify_code") or ""),
                cookie=str(payload.get("cookie") or ""),
                user_name=operator,
                lock_wait=1800.0,
                on_step=lambda msg: update_task_progress(item_id, msg),
            )
            if not res.get("ok") and res.get("verify_failed"):
                raise RuntimeError(str(res.get("message") or "验证码校验未通过"))
            if not res.get("ok") and not res.get("stats"):
                raise RuntimeError(str(res.get("message") or "聚水潭待办重跑失败"))
            return res, str(res.get("message") or "聚水潭待办处理完成")

        if task_type == "jst_push_warehouse":
            from .jst import runner as jst_runner, settings as jst_st

            jst_task_id = str(payload.get("task_id") or "")
            target_key = str(payload.get("target_key") or "").strip()
            task = next((t for t in jst_st.pending_open(wh_key) if t.get("id") == jst_task_id), None)
            if not task:
                raise RuntimeError("待办不存在或已被处理")
            items0 = task.get("items") or []
            all_codes = [str(it.get("external_code")) for it in items0 if it.get("external_code")]
            picked = payload.get("codes")
            if picked is None:
                codes = all_codes
            else:
                pset = {str(x).strip() for x in picked if str(x).strip()}
                codes = [c for c in all_codes if c in pset]
                if not codes:
                    raise RuntimeError("推送范围为空：所选商品已不在待办里（请刷新待办后重试）")
            wh_cfg = jst_st.wh_of(jst_st.load(), target_key)
            update_task_progress(item_id, f"正在推送到分仓 {target_key}…", 0, 1)
            res = jst_runner.push_to_warehouse(
                wh_key,
                target_key,
                files=[str(p) for p in (task.get("file_paths") or []) if p],
                codes=codes,
                mappings=payload.get("mappings") or [],
                operator=wh_cfg.get("operator") or "",
                user_name=operator,
                dry_run=False,
                only_affected=bool(payload.get("only_affected", True)),
                skip_imported=bool(wh_cfg.get("skip_imported", True)),
                lock_wait=1800.0,
                on_step=lambda msg: update_task_progress(item_id, msg),
            )
            left = [str(x) for x in (res.get("unmapped") or [])]
            fails = res.get("failed") or []
            resolved = [str(x) for x in (res.get("resolved_codes") or [])]
            remaining = [str(x) for x in (res.get("remaining_codes") or [])]
            note = f"已推送「{res.get('target_name')}」出库，新建 {res.get('created')} 张"
            if res.get("mappings_saved"):
                note += f"；为目标仓补了 {res['mappings_saved']} 条商品关联"
            if resolved:
                note += f"；已从待办划掉 {len(resolved)} 种：{'、'.join(resolved[:5])}"
            if remaining:
                note += f"；本次没推成 {len(remaining)} 种：{'、'.join(remaining[:5])}"
            if left and not remaining:
                note += f"；目标仓仍缺关联 {len(left)} 种：{'、'.join(left[:5])}"
            if fails:
                note += f"；建单失败 {len(fails)} 条"
            built = int(res.get("created") or 0)
            dup = int(res.get("duplicate_skipped") or 0)
            resolved_set = set(resolved)
            left_items = [it for it in items0 if str(it.get("external_code") or "") not in resolved_set]
            if resolved and left_items:
                # 只推成了勾选的其中几种：划掉已推成的，剩下仍留在待办里继续处理
                jst_st.patch_pending_item(wh_key, jst_task_id, {
                    "items": left_items,
                    "message": (f"有 {len(left_items)} 种聚水潭商品还没关联系统商品；"
                                f"在待办里补完关联后点「完成并重新导入」即可把剩下的单建出来"),
                    "note": note,
                })
            elif resolved:
                jst_st.close_pending(wh_key, jst_task_id, status="pushed", note=note)
            elif left or fails or not (built or dup):
                jst_st.patch_pending_item(
                    wh_key,
                    jst_task_id,
                    {"note": note + "（待办已保留：可在弹窗里试算并补选关联后重推）"},
                )
            else:
                jst_st.close_pending(wh_key, jst_task_id, status="pushed", note=note)
            return res, note

        if task_type == "jst_run":
            from .jst import runner as jst_runner
            from .jst.config import parse_datetime

            start = parse_datetime(payload["start"]) if payload.get("start") else None
            end = parse_datetime(payload["end"]) if payload.get("end") else None
            update_task_progress(item_id, "等待聚水潭执行通道…", 0, 1)
            res = jst_runner.run_once(
                wh_key,
                target_co_ids=payload.get("targets") or None,
                window=payload.get("window") or None,
                start=start,
                end=end,
                trigger=f"队列·{operator}",
                do_import=bool(payload.get("do_import", True)),
                lock_wait=1800.0,
            )
            if not res.get("ok"):
                raise RuntimeError(str(res.get("message") or "聚水潭同步执行失败"))
            return res, str(res.get("message") or "聚水潭同步完成")

        if task_type == "pop_run":
            from .pop import runner as pop_runner

            def _parse_d(val: str):
                s = (val or "").strip()
                if not s:
                    return None
                return datetime.strptime(s[:10], "%Y-%m-%d").date()

            update_task_progress(item_id, "等待京东 POP 执行通道…", 0, 1)
            res = pop_runner.run_once(
                wh_key,
                start=_parse_d(str(payload.get("start") or "")),
                end=_parse_d(str(payload.get("end") or "")),
                dry_run=bool(payload.get("dry_run", False)),
                trigger=f"{'试算' if payload.get('dry_run') else '队列'}·{operator}",
                account=str(payload.get("account") or ""),
                lock_wait=1800.0,
            )
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or res.get("message") or "POP 导入失败"))
            return res, str(res.get("message") or "京东 POP 导入完成")

        if task_type == "fresh_sync_jst":
            from .routers.fresh import _sync_jst_core

            target_date = str(payload.get("date") or datetime.now().strftime("%Y-%m-%d")).strip()
            co_id = str(payload.get("co_id") or "").strip()
            update_task_progress(item_id, f"正在拉取 {target_date} 聚水潭出库单…", 0, 1)
            res = _sync_jst_core(wh_key, target_date, co_id, operator, lock_wait=1800.0)
            msg = f"同步成功：{res.get('target_name', '')} 共 {res.get('order_count', 0)} 单（{res.get('date_str', target_date)}）"
            return res, msg

        if task_type == "adprofit_backfill":
            from .routers.adprofit import _run_backfill_sync

            date_from = str(payload.get("date_from") or "")
            date_to = str(payload.get("date_to") or "")
            update_task_progress(item_id, "正在补抓广告花费缓存…", 0, 1)
            res = _run_backfill_sync(
                date_from,
                date_to,
                on_step=lambda msg, cur=0, tot=0: update_task_progress(item_id, msg, cur, tot),
            )
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "广告花费补抓失败"))
            return res, str(res.get("message") or f"补抓完成（{res.get('count', 0)} 个区间）")

        if task_type == "ads_sync_jdfenxi":
            from .routers.ad_local import sync_from_jdfenxi_impl

            date_from = str(payload.get("date_from") or "")
            date_to = str(payload.get("date_to") or "")
            update_task_progress(item_id, f"正在同步 {date_from}~{date_to} 广告花费…", 0, 1)
            db_central = _central_session()
            try:
                res = sync_from_jdfenxi_impl(db_central, date_from, date_to, operator=operator)
            finally:
                db_central.close()
            if isinstance(res, dict) and res.get("ok") is False:
                raise RuntimeError(str(res.get("error") or res.get("message") or "广告同步失败"))
            return res, str((res or {}).get("message") or "广告花费同步完成")

        raise RuntimeError(f"未知队列任务类型：{task_type}")
    finally:
        set_request_key(None)


# ---------------------------------------------------------------- 双通道工作线程
def _other_channel_writer(db, channel: str, wh_key: str) -> TaskQueueItem | None:
    """另一条通道是否正有「同一个分仓库」的写库任务在跑。

    SQLite 分仓库单写锁：sync 通道的聚水潭补单在一个事务里连建几百张单（几分钟），
    同一时刻 doc 通道的入库/出库去写同一个库会直接报 database is locked
    （而且事务里先读后写在 WAL 下连 busy_timeout 都不等，立刻失败）。
    所以两条通道在同一分仓上互斥：对方在写，这边就先排队，等它跑完自动接着执行。
    """
    rows = db.scalars(
        select(TaskQueueItem)
        .where(TaskQueueItem.channel != channel, TaskQueueItem.status == "running")
        .order_by(TaskQueueItem.id.asc())
    ).all()
    for r in rows:
        if (r.warehouse_key or DEFAULT_WAREHOUSE_KEY) != (wh_key or DEFAULT_WAREHOUSE_KEY):
            continue
        if channel == "doc" and (r.task_type or "") not in _SYNC_WAREHOUSE_WRITERS:
            continue   # sync 通道只写中央库的任务（广告补抓等）不挡单据
        return r
    return None


def _claim_next(channel: str) -> dict[str, Any] | None:
    with _DB_LOCK:
        db = _central_session()
        try:
            queued = list(
                db.scalars(
                    select(TaskQueueItem)
                    .where(TaskQueueItem.channel == channel, TaskQueueItem.status == "queued")
                    .order_by(TaskQueueItem.id.asc())
                ).all()
            )
            if not queued:
                return None
            picked: TaskQueueItem | None = None
            blocker: TaskQueueItem | None = None
            for cand in queued:
                hit = _other_channel_writer(db, channel, cand.warehouse_key or DEFAULT_WAREHOUSE_KEY)
                if hit is not None:
                    blocker = blocker or hit
                    continue
                picked = cand
                break
            if picked is None:
                # 都被另一条通道的写库任务挡着：把原因写到排队行上，前端能看到为什么还没开始
                other = "同步" if channel == "doc" else "单据"
                head = queued[0]
                why = f"等待同仓{other}任务 #{blocker.id} 写库完成，完成后自动执行…"
                if (head.step or "") != why:
                    head.step = why
                    db.commit()
                return None
            item = picked
            item.status = "running"
            item.started_at = datetime.now()
            item.step = "正在启动…"
            db.commit()
            db.refresh(item)
            return _serialize(item)
        finally:
            db.close()


def _finish_task(item_id: int, *, ok: bool, result: dict[str, Any] | None = None, message: str = "", error: str = "") -> None:
    finished_ch = ""
    with _DB_LOCK:
        db = _central_session()
        try:
            item = db.get(TaskQueueItem, int(item_id))
            if not item:
                return
            finished_ch = item.channel or "doc"
            item.status = "done" if ok else "failed"
            item.step = "已完成" if ok else "执行失败"
            item.finished_at = datetime.now()
            if ok:
                if item.progress_total > 0:
                    item.progress_current = item.progress_total
                item.result_json = _json_dumps(result or {})
                item.result_message = (message or "已完成")[:2000]
                item.error = ""
            else:
                item.error = (error or "执行失败")[:2000]
                item.result_message = ""
            db.commit()
        finally:
            db.close()
    # 任务结束（成功/失败）→ 叫醒另一条通道：被同仓写任务挡住的排队任务可以立刻接着跑
    for ch, ev in _WAKE_EVENTS.items():
        if ch != finished_ch:
            ev.set()


def _worker_loop(channel: str) -> None:
    wake = _WAKE_EVENTS[channel]
    while not _STOP_EVENT.is_set():
        snapshot = _claim_next(channel)
        if snapshot is None:
            wake.wait(timeout=2.0)
            wake.clear()
            continue
        tid = int(snapshot["id"])
        try:
            result, msg = _execute_task(tid, snapshot)
            _finish_task(tid, ok=True, result=result, message=msg)
        except Exception as exc:  # noqa: BLE001 - 单任务失败不能终止工作线程
            err_msg = str(exc) or type(exc).__name__
            print(f"[队列][{channel}] 任务 #{tid} ({snapshot['task_type']}) 失败: {err_msg}")
            _finish_task(tid, ok=False, error=err_msg)


def _recover_interrupted_tasks() -> None:
    """服务启动时将遗留的 running 任务标为 failed，避免永远卡在执行中。"""
    with _DB_LOCK:
        db = _central_session()
        try:
            stuck = list(
                db.scalars(select(TaskQueueItem).where(TaskQueueItem.status == "running")).all()
            )
            for item in stuck:
                item.status = "failed"
                item.step = "服务重启中断"
                item.error = "服务重启导致任务中断，请核对业务单据后再决定是否重试"
                item.finished_at = datetime.now()
            if stuck:
                db.commit()
        except Exception as e:  # noqa: BLE001
            print("[队列] 恢复中断任务失败:", e)
        finally:
            db.close()


def start_task_queue_workers() -> None:
    """启动 doc / sync 双通道守护工作线程（幂等）。"""
    global _WORKERS_STARTED
    if _WORKERS_STARTED and all(t.is_alive() for t in _WORKERS.values()):
        return
    _STOP_EVENT.clear()
    _recover_interrupted_tasks()
    for ch in CHANNELS:
        t = _WORKERS.get(ch)
        if t is None or not t.is_alive():
            nt = threading.Thread(
                target=_worker_loop,
                args=(ch,),
                name=f"task-queue-{ch}",
                daemon=True,
            )
            _WORKERS[ch] = nt
            nt.start()
        _WAKE_EVENTS[ch].set()
    _WORKERS_STARTED = True


def stop_task_queue_workers(timeout: float = 2.0) -> None:
    """通知双通道工作线程退出（供 lifespan 关闭或测试清理）。"""
    global _WORKERS_STARTED
    _STOP_EVENT.set()
    for ev in _WAKE_EVENTS.values():
        ev.set()
    for t in list(_WORKERS.values()):
        if t.is_alive():
            t.join(timeout=timeout)
    _WORKERS.clear()
    _WORKERS_STARTED = False
