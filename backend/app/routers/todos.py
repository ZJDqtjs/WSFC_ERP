"""系统待办中心（中央库）：统一承接手工新建待办与系统/财务核对挂起项（如临时工资归类核对、月度关账提醒）。"""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..database import current_warehouse_name, get_db_central
from ..models import SystemTodo, User

router = APIRouter(prefix="/api", tags=["todos"])

TODO_CATEGORIES = {
    "finance": "财务核对",
    "stock": "库存盘点",
    "fresh": "鲜货现采",
    "data": "数据缺失",
    "general": "日常待办",
}

TODO_PRIORITIES = {
    "high": "高",
    "normal": "普通",
    "low": "低",
}


class SystemTodoCreateIn(BaseModel):
    title: str
    detail: str = ""
    category: str = "general"       # finance / stock / fresh / general
    priority: str = "normal"        # high / normal / low
    warehouse_key: str = "hq"
    due_date: str = ""
    link_page: str = ""             # ledger / fresh / stock / report / ...
    meta: dict | None = None
    source: str = "manual"
    dedupe_key: str = ""


class SystemTodoUpdateIn(BaseModel):
    title: str | None = None
    detail: str | None = None
    category: str | None = None
    priority: str | None = None
    status: str | None = None       # pending / done / ignored
    warehouse_key: str | None = None
    due_date: str | None = None
    link_page: str | None = None


def _wh_label(wk: str) -> str:
    if not wk or wk == "hq":
        return "公司总部"
    try:
        return current_warehouse_name(wk)
    except Exception:
        return wk


def _todo_dict(t: SystemTodo) -> dict:
    try:
        meta = json.loads(t.meta_json or "{}")
        if not isinstance(meta, dict):
            meta = {}
    except Exception:
        meta = {}
    return {
        "id": t.id,
        "title": t.title or "",
        "detail": t.detail or "",
        "category": t.category or "general",
        "category_label": TODO_CATEGORIES.get(t.category or "", t.category or "日常待办"),
        "priority": t.priority or "normal",
        "priority_label": TODO_PRIORITIES.get(t.priority or "", "普通"),
        "status": t.status or "pending",
        "warehouse_key": t.warehouse_key or "hq",
        "warehouse_name": _wh_label(t.warehouse_key or "hq"),
        "due_date": t.due_date or "",
        "link_page": t.link_page or "",
        "meta": meta,
        "source": t.source or "manual",
        "dedupe_key": t.dedupe_key or "",
        "operator": t.operator or "",
        "resolved_by": t.resolved_by or "",
        "resolved_at": t.resolved_at.strftime("%Y-%m-%d %H:%M") if t.resolved_at else "",
        "created_at": t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "",
        "updated_at": t.updated_at.strftime("%Y-%m-%d %H:%M") if t.updated_at else "",
    }


def upsert_system_todo(
    db: Session,
    data: SystemTodoCreateIn,
    operator: str = "system",
) -> tuple[SystemTodo, bool]:
    """创建或按 dedupe_key 幂等更新一条系统待办，返回 (row, created)。"""
    title = (data.title or "").strip()
    if not title:
        raise HTTPException(400, "待办标题不能为空")
    cat = (data.category or "general").strip()
    if cat not in TODO_CATEGORIES:
        cat = "general"
    prio = (data.priority or "normal").strip()
    if prio not in TODO_PRIORITIES:
        prio = "normal"
    dk = (data.dedupe_key or "").strip()[:128]

    existing = None
    if dk:
        existing = db.scalar(select(SystemTodo).where(SystemTodo.dedupe_key == dk).limit(1))
    if existing is not None:
        existing.title = title[:255]
        existing.detail = (data.detail or "").strip()
        existing.category = cat
        existing.priority = prio
        existing.warehouse_key = (data.warehouse_key or "hq").strip() or "hq"
        existing.due_date = (data.due_date or "").strip()[:10]
        existing.link_page = (data.link_page or "").strip()[:64]
        if data.meta is not None:
            existing.meta_json = json.dumps(data.meta, ensure_ascii=False)
        existing.updated_at = datetime.now()
        db.flush()
        return existing, False

    row = SystemTodo(
        title=title[:255],
        detail=(data.detail or "").strip(),
        category=cat,
        priority=prio,
        status="pending",
        warehouse_key=(data.warehouse_key or "hq").strip() or "hq",
        due_date=(data.due_date or "").strip()[:10],
        link_page=(data.link_page or "").strip()[:64],
        meta_json=json.dumps(data.meta or {}, ensure_ascii=False),
        source=(data.source or "manual").strip()[:24] or "manual",
        dedupe_key=dk,
        operator=(operator or "")[:32],
    )
    db.add(row)
    db.flush()
    return row, True


@router.get("/todos")
def list_system_todos(
    status: str = "pending",
    category: str = "",
    limit: int = 100,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """查询系统待办列表及待处理计数（跨分仓共享）。"""
    q = select(SystemTodo)
    st = (status or "").strip()
    if st and st != "all":
        q = q.where(SystemTodo.status == st)
    cat = (category or "").strip()
    if cat:
        q = q.where(SystemTodo.category == cat)
    lim = max(1, min(int(limit or 100), 300))
    rows = list(
        db.execute(
            q.order_by(desc(SystemTodo.created_at), desc(SystemTodo.id)).limit(lim)
        ).scalars()
    )
    prio_rank = {"high": 0, "normal": 1, "low": 2}
    rows.sort(key=lambda r: (prio_rank.get(r.priority or "normal", 1), -(r.id or 0)))

    pending_count = int(
        db.execute(
            select(func.count(SystemTodo.id)).where(SystemTodo.status == "pending")
        ).scalar() or 0
    )
    return {
        "items": [_todo_dict(r) for r in rows],
        "pending_count": pending_count,
        "categories": TODO_CATEGORIES,
    }


@router.post("/todos")
def create_system_todo(
    data: SystemTodoCreateIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """新增一条系统待办（若传 dedupe_key 则幂等更新）。"""
    row, created = upsert_system_todo(db, data, operator=user.name)
    db.commit()
    db.refresh(row)
    return {"ok": True, "created": created, "item": _todo_dict(row)}


@router.patch("/todos/{todo_id}")
def update_system_todo(
    todo_id: int,
    data: SystemTodoUpdateIn,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """修改待办内容或流转状态（pending / done / ignored）。"""
    row = db.get(SystemTodo, todo_id)
    if not row:
        raise HTTPException(404, "待办不存在")
    if data.title is not None:
        t = data.title.strip()
        if not t:
            raise HTTPException(400, "待办标题不能为空")
        row.title = t[:255]
    if data.detail is not None:
        row.detail = data.detail.strip()
    if data.category is not None and data.category in TODO_CATEGORIES:
        row.category = data.category
    if data.priority is not None and data.priority in TODO_PRIORITIES:
        row.priority = data.priority
    if data.warehouse_key is not None:
        row.warehouse_key = (data.warehouse_key or "hq").strip() or "hq"
    if data.due_date is not None:
        row.due_date = data.due_date.strip()[:10]
    if data.link_page is not None:
        row.link_page = data.link_page.strip()[:64]
    if data.status is not None:
        st = data.status.strip()
        if st not in ("pending", "done", "ignored"):
            raise HTTPException(400, "无效状态，可选 pending / done / ignored")
        row.status = st
        if st in ("done", "ignored"):
            row.resolved_by = user.name
            row.resolved_at = datetime.now()
        else:
            row.resolved_by = ""
            row.resolved_at = None
    row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    return {"ok": True, "item": _todo_dict(row)}


@router.delete("/todos/{todo_id}")
def delete_system_todo(
    todo_id: int,
    db: Session = Depends(get_db_central),
    user: User = Depends(get_current_user),
):
    """删除系统待办。"""
    row = db.get(SystemTodo, todo_id)
    if not row:
        raise HTTPException(404, "待办不存在")
    db.delete(row)
    db.commit()
    return {"ok": True}
