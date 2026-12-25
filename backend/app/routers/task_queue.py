"""后台任务队列中心 API（/api/task-queue）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import get_current_user
from ..database import get_current_key
from ..models import User
from ..task_queue import (
    CHANNELS,
    cancel_task,
    clear_finished,
    delete_task,
    enqueue_task,
    ignore_task,
    is_allowed_api_call,
    list_tasks,
    retry_task,
)

router = APIRouter(prefix="/api/task-queue", tags=["task-queue"])


class EnqueueIn(BaseModel):
    channel: str = "doc"            # doc / sync
    task_type: str = "api_call"     # api_call / ai_doc_submit / jst_* / pop_run / fresh_sync_jst / ...
    title: str
    summary: str = ""
    dedupe_key: str = ""
    allow_recent_done_dedupe_sec: int = 0
    payload: dict[str, Any] = {}


class ClearFinishedIn(BaseModel):
    warehouse: str = "current"      # current / all
    include_failed: bool = False


@router.get("")
def get_queue(
    warehouse: str = "current",
    channel: str = "all",
    limit: int = 80,
    user: User = Depends(get_current_user),
):
    wh_key = "all" if warehouse == "all" else get_current_key()
    ch = channel if channel in ("all", *CHANNELS) else "all"
    data = list_tasks(warehouse_key=wh_key, channel=ch, limit=limit)
    data["warehouse_scope"] = wh_key
    data["current_warehouse"] = get_current_key()
    return data


@router.post("/enqueue")
def enqueue(data: EnqueueIn, user: User = Depends(get_current_user)):
    ch = data.channel if data.channel in CHANNELS else "doc"
    task_type = (data.task_type or "api_call").strip()
    payload = dict(data.payload or {})
    if task_type == "api_call":
        method = str(payload.get("method") or "POST").upper()
        path = str(payload.get("path") or "").strip()
        if not is_allowed_api_call(method, path):
            raise HTTPException(400, f"不允许通过队列执行的接口：{method} {path}")
        payload["method"] = method
        payload["path"] = path

    wh_key = get_current_key()
    task, is_dup, pos = enqueue_task(
        ch,
        task_type,
        data.title,
        payload,
        summary=data.summary,
        warehouse_key=wh_key,
        operator=user.name or user.username or "",
        user_id=int(user.id or 0),
        dedupe_key=data.dedupe_key,
        allow_recent_done_dedupe_sec=max(0, min(int(data.allow_recent_done_dedupe_sec or 0), 300)),
    )
    if is_dup:
        msg = (
            f"该任务已在队列中（第 {pos} 位），未重复提交"
            if pos > 0
            else "该任务正在处理或刚刚完成，未重复提交"
        )
    elif pos > 1:
        msg = f"已加入队列（当前排第 {pos} 位），可先关闭窗口继续其他操作"
    else:
        msg = "已加入队列并开始后台处理，可先关闭窗口"
    return {
        "ok": True,
        "queued": pos > 1,
        "duplicate": is_dup,
        "queue_task_id": task["id"],
        "queue_position": pos,
        "task": task,
        "message": msg,
    }


@router.post("/{task_id}/cancel")
def cancel(task_id: int, user: User = Depends(get_current_user)):
    try:
        task = cancel_task(task_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True, "task": task, "message": "已取消排队"}


@router.post("/{task_id}/ignore")
def ignore(task_id: int, user: User = Depends(get_current_user)):
    """忽略失败/已取消的任务：记录保留，但不再计入失败提醒（顶部角标恢复普通状态）。"""
    try:
        task = ignore_task(task_id)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True, "task": task, "message": "已忽略该任务，不再计入失败提醒"}


@router.post("/{task_id}/retry")
def retry(task_id: int, user: User = Depends(get_current_user)):
    try:
        task, pos = retry_task(
            task_id,
            user_id=int(user.id or 0),
            operator=user.name or user.username or "",
        )
    except LookupError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {
        "ok": True,
        "task": task,
        "queue_task_id": task["id"],
        "queue_position": pos,
        "message": f"已重新加入队列（第 {pos} 位）" if pos > 1 else "已重新加入队列并开始执行",
    }


@router.delete("/{task_id}")
def remove(task_id: int, user: User = Depends(get_current_user)):
    try:
        ok = delete_task(task_id)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    if not ok:
        raise HTTPException(404, "任务不存在")
    return {"ok": True}


@router.post("/clear-finished")
def clear(data: ClearFinishedIn, user: User = Depends(get_current_user)):
    wh_key = "all" if data.warehouse == "all" else get_current_key()
    deleted = clear_finished(warehouse_key=wh_key, include_failed=bool(data.include_failed))
    return {"ok": True, "deleted": deleted, "message": f"已清理 {deleted} 条历史任务"}
