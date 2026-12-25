"""回归测试：
1. IdempotencyMiddleware：并发在途 409 拦截、2xx 幂等重放不重复写库、4xx/5xx 失败清除缓存允许重试；
2. TaskQueue 双通道引擎：白名单拦截、dedupe_key 去重、cancel / retry / delete / clear_finished、
   doc 通道顺序执行 api_call 与 ai_doc_submit；
3. sync 通道排队无 409：连续提交两条聚水潭待办 rematch / resolve / run 均入队排队执行，不再报 409。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import unittest
from datetime import datetime
from unittest.mock import patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import COOKIE_NAME, get_current_user, make_token
from app.database import Base, set_request_key
from app.idempotency import IdempotencyMiddleware, clear_idempotency_cache
from app.models import TaskQueueItem, User
from app.routers import jst_auto as jst_router
from app.routers import task_queue as tq_router
from app import task_queue as tq


async def _call_asgi(app, method: str, path: str, body=None, *, headers: dict[str, str] | None = None, query: str = ""):
    body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    raw_headers = [(b"host", b"testserver")]
    if body is not None:
        raw_headers.append((b"content-type", b"application/json"))
        raw_headers.append((b"content-length", str(len(body_bytes)).encode("ascii")))
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            for hk, hv in msg.get("headers") or ():
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif msg["type"] == "http.response.body":
            if msg.get("body"):
                chunks.append(msg["body"])

    await app(scope, receive, send)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw) if raw else None
    except Exception:
        parsed = raw
    return status, resp_headers, parsed


class IdempotencyMiddlewareTests(unittest.TestCase):
    def setUp(self):
        clear_idempotency_cache()
        self.counter = 0
        self.fail_once = True
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()

        app = FastAPI()

        @app.post("/api/test-write")
        async def test_write(payload: dict):
            self.counter += 1
            return {"count": self.counter, "echo": payload}

        @app.post("/api/test-slow")
        async def test_slow():
            self.entered.set()
            await self.gate.wait()
            self.counter += 1
            return {"count": self.counter}

        @app.post("/api/test-flaky")
        async def test_flaky():
            if self.fail_once:
                self.fail_once = False
                raise HTTPException(400, "temporary error")
            self.counter += 1
            return {"count": self.counter}

        app.add_middleware(IdempotencyMiddleware)
        self.app = app

    def tearDown(self):
        clear_idempotency_cache()
        set_request_key(None)

    def test_replay_2xx_without_duplicate_execution(self):
        hdr = {"X-Idempotency-Key": "k-replay-1"}
        s1, h1, d1 = asyncio.run(_call_asgi(self.app, "POST", "/api/test-write", {"a": 1}, headers=hdr))
        s2, h2, d2 = asyncio.run(_call_asgi(self.app, "POST", "/api/test-write", {"a": 1}, headers=hdr))
        self.assertEqual(s1, 200)
        self.assertEqual(s2, 200)
        self.assertEqual(d1["count"], 1)
        self.assertEqual(d2["count"], 1)
        self.assertIsNone(h1.get("x-idempotency-replayed"))
        self.assertEqual(h2.get("x-idempotency-replayed"), "1")
        self.assertEqual(self.counter, 1)

    def test_in_flight_duplicate_returns_409(self):
        async def _run():
            hdr = {"X-Idempotency-Key": "k-inflight-1"}
            t1 = asyncio.create_task(_call_asgi(self.app, "POST", "/api/test-slow", headers=hdr))
            await asyncio.wait_for(self.entered.wait(), timeout=2.0)
            s2, _h2, d2 = await _call_asgi(self.app, "POST", "/api/test-slow", headers=hdr)
            self.gate.set()
            s1, _h1, d1 = await t1
            return (s1, d1), (s2, d2)

        (s1, d1), (s2, d2) = asyncio.run(_run())
        self.assertEqual(s1, 200)
        self.assertEqual(d1["count"], 1)
        self.assertEqual(s2, 409)
        self.assertTrue(d2.get("duplicate_in_flight"))
        self.assertEqual(self.counter, 1)

    def test_failed_request_clears_key_and_allows_retry(self):
        hdr = {"X-Idempotency-Key": "k-retry-1"}
        s1, _h1, _d1 = asyncio.run(_call_asgi(self.app, "POST", "/api/test-flaky", headers=hdr))
        s2, _h2, d2 = asyncio.run(_call_asgi(self.app, "POST", "/api/test-flaky", headers=hdr))
        self.assertEqual(s1, 400)
        self.assertEqual(s2, 200)
        self.assertEqual(d2["count"], 1)


class TaskQueueAndSyncQueueingTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.SM = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)
        tq.set_central_sessionmaker(self.SM)
        clear_idempotency_cache()

        # 构造测试 FastAPI app（模拟业务接口 + 队列路由 + 聚水潭路由）
        self.created_inbounds = []
        self.created_products = []
        self.created_adjusts = []
        self.jst_calls = []
        self.fake_user = User(id=7, username="tester", name="测试员", role="admin")

        app = FastAPI()
        app.include_router(tq_router.router)
        app.include_router(jst_router.router)
        app.dependency_overrides[get_current_user] = lambda: self.fake_user

        @app.post("/api/inbounds/batch")
        def fake_inbounds_batch(payload: dict):
            items = payload.get("items") or []
            self.created_inbounds.extend(items)
            return {"created": len(items), "failed_count": 0, "ledger_synced": len(items)}

        @app.post("/api/inbounds")
        def fake_inbounds_one(payload: dict):
            self.created_inbounds.append(payload)
            return {"id": len(self.created_inbounds)}

        @app.post("/api/ai/products")
        def fake_ai_products(payload: dict):
            out = []
            for it in payload.get("items") or []:
                pid = 100 + len(self.created_products) + 1
                self.created_products.append({"id": pid, **it})
                out.append({"product_id": pid})
            return {"items": out}

        @app.post("/api/adjust")
        def fake_adjust(payload: dict):
            self.created_adjusts.append(payload)
            return {"ok": True}

        self.app = app
        tq.set_app_provider(lambda: self.app)

    def tearDown(self):
        tq.stop_task_queue_workers(timeout=2.0)
        tq.set_app_provider(None)
        tq.set_central_sessionmaker(None)
        clear_idempotency_cache()
        set_request_key(None)
        self.engine.dispose()

    def _wait_done(self, task_id: int, timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            t = tq.get_task(task_id)
            if t and t["status"] in ("done", "failed", "cancelled"):
                return t
            time.sleep(0.05)
        self.fail(f"任务 #{task_id} 在 {timeout}s 内未完成")

    def test_whitelist_rejects_disallowed_api_call(self):
        self.assertFalse(tq.is_allowed_api_call("POST", "/api/auth/login"))
        self.assertFalse(tq.is_allowed_api_call("POST", "/api/backup/restore"))
        self.assertTrue(tq.is_allowed_api_call("POST", "/api/inbounds/batch"))
        self.assertTrue(tq.is_allowed_api_call("POST", "/api/wechat/todos/12/confirm"))
        self.assertTrue(tq.is_allowed_api_call("PUT", "/api/ledger/5"))

        s, _h, d = asyncio.run(
            _call_asgi(
                self.app,
                "POST",
                "/api/task-queue/enqueue",
                {
                    "channel": "doc",
                    "task_type": "api_call",
                    "title": "bad",
                    "payload": {"method": "POST", "path": "/api/auth/login", "body": {}},
                },
            )
        )
        self.assertEqual(s, 400)
        self.assertIn("不允许", d["detail"])

    def test_dedupe_cancel_retry_delete_clear(self):
        # 不启动 worker，纯测队列状态机
        t1, dup1, pos1 = tq.enqueue_task(
            "doc", "api_call", "任务1",
            {"method": "POST", "path": "/api/inbounds/batch", "body": {"items": []}},
            dedupe_key="dup-key-1",
            warehouse_key="aosidi",
        )
        t2, dup2, pos2 = tq.enqueue_task(
            "doc", "api_call", "任务1重复",
            {"method": "POST", "path": "/api/inbounds/batch", "body": {"items": []}},
            dedupe_key="dup-key-1",
            warehouse_key="aosidi",
        )
        self.assertFalse(dup1)
        self.assertTrue(dup2)
        self.assertEqual(t1["id"], t2["id"])
        self.assertEqual(pos1, 1)
        self.assertEqual(pos2, 1)

        cancelled = tq.cancel_task(t1["id"])
        self.assertEqual(cancelled["status"], "cancelled")

        retried, pos_r = tq.retry_task(t1["id"], user_id=7, operator="测试员")
        self.assertNotEqual(retried["id"], t1["id"])
        self.assertEqual(retried["status"], "queued")
        self.assertEqual(pos_r, 1)

        self.assertTrue(tq.delete_task(t1["id"]))
        tq.cancel_task(retried["id"])
        deleted_n = tq.clear_finished("aosidi", include_failed=True)
        self.assertEqual(deleted_n, 1)

    def test_ignore_failed_task_clears_failed_count(self):
        # 不启动 worker，纯测状态机：失败 → 忽略 → 不再计入 failed，记录仍在历史里
        t, _dup, _pos = tq.enqueue_task(
            "doc", "api_call", "失败任务",
            {"method": "POST", "path": "/api/inbounds/batch", "body": {"items": []}},
            warehouse_key="aosidi",
        )
        # 排队中的任务不能忽略
        with self.assertRaises(RuntimeError):
            tq.ignore_task(t["id"])
        # 模拟任务执行失败（如服务重启中断）
        db = self.SM()
        item = db.get(TaskQueueItem, t["id"])
        item.status = "failed"
        item.error = "服务重启导致任务中断"
        item.finished_at = datetime.now()
        db.commit()
        db.close()

        data = tq.list_tasks(warehouse_key="aosidi", limit=50)
        self.assertEqual(data["counts"]["failed"], 1)

        s, _h, d = asyncio.run(_call_asgi(self.app, "POST", f"/api/task-queue/{t['id']}/ignore"))
        self.assertEqual(s, 200)
        self.assertEqual(d["task"]["status"], "ignored")

        data = tq.list_tasks(warehouse_key="aosidi", limit=50)
        self.assertEqual(data["counts"]["failed"], 0)
        self.assertEqual(data["counts"]["ignored"], 1)
        self.assertTrue(any(x["id"] == t["id"] and x["status"] == "ignored" for x in data["finished"]))

        # 已忽略任务不能再重试/再忽略
        with self.assertRaises(RuntimeError):
            tq.retry_task(t["id"])
        with self.assertRaises(RuntimeError):
            tq.ignore_task(t["id"])
        # 默认「清理已完成」会把已忽略的一起清掉
        self.assertEqual(tq.clear_finished("aosidi"), 1)
        self.assertEqual(tq.list_tasks(warehouse_key="aosidi", limit=50)["finished"], [])

    def test_doc_channel_executes_api_call_and_ai_doc_submit(self):
        tq.start_task_queue_workers()
        token = make_token(7, "aosidi")
        hdr = {"Cookie": f"{COOKIE_NAME}={token}"}

        s1, _h1, r1 = asyncio.run(
            _call_asgi(
                self.app,
                "POST",
                "/api/task-queue/enqueue",
                {
                    "channel": "doc",
                    "task_type": "api_call",
                    "title": "批量入库测试",
                    "payload": {
                        "method": "POST",
                        "path": "/api/inbounds/batch",
                        "body": {"items": [{"product_id": 1, "quantity": 2}]},
                    },
                },
                headers=hdr,
            )
        )
        self.assertEqual(s1, 200)
        done1 = self._wait_done(r1["queue_task_id"])
        self.assertEqual(done1["status"], "done", done1.get("error"))
        self.assertEqual(len(self.created_inbounds), 1)
        self.assertIn("新建 1 条", done1["result_message"])

        # ai_doc_submit: 自动建新商品 + 入库
        s2, _h2, r2 = asyncio.run(
            _call_asgi(
                self.app,
                "POST",
                "/api/task-queue/enqueue",
                {
                    "channel": "doc",
                    "task_type": "ai_doc_submit",
                    "title": "AI 入库提交",
                    "payload": {
                        "type": "inbound",
                        "party": "测试供应商",
                        "remark": "备注",
                        "date": "2026-12-20",
                        "op": "测试员",
                        "ai_job_id": "job-abc",
                        "rows": [
                            {
                                "product_id": 0,
                                "new_product": {"name": "新蔬菜", "category": "stock", "unit": "公斤"},
                                "quantity": 5,
                                "unit": "公斤",
                                "unit_price": 3.5,
                                "date": "2026-12-20",
                            }
                        ],
                    },
                },
                headers=hdr,
            )
        )
        self.assertEqual(s2, 200)
        done2 = self._wait_done(r2["queue_task_id"])
        self.assertEqual(done2["status"], "done", done2.get("error"))
        self.assertEqual(len(self.created_products), 1)
        self.assertEqual(len(self.created_inbounds), 2)
        self.assertEqual(self.created_inbounds[1]["product_id"], 101)
        self.assertEqual(done2["result"]["ai_job_id"], "job-abc")

    def test_jst_rematch_queues_without_409(self):
        fake_tasks = [
            {"id": "t-a", "type": "unmapped", "message": "待办A", "items": [{"external_code": "苹果"}]},
            {"id": "t-b", "type": "unmapped", "message": "待办B", "items": [{"external_code": "香蕉"}]},
        ]
        order = []

        def fake_resolve(wh_key, tid, **kwargs):
            order.append(("start", tid))
            time.sleep(0.12)
            order.append(("end", tid))
            return {"ok": True, "message": f"{tid} 完成", "stats": {"created": 1, "unmapped": []}}

        def fake_rematch(wh_key, items, only_codes=None):
            return ([{"external_code": items[0]["external_code"], "product_id": 1, "product_name": items[0]["external_code"]}], [])

        with patch.object(jst_router.st, "pending_open", return_value=fake_tasks), \
             patch.object(jst_router.runner, "exact_rematch", side_effect=fake_rematch), \
             patch.object(jst_router.runner, "resolve_pending", side_effect=fake_resolve):
            # 先不启动 worker 确认两个不同待办均成功入队且无 409
            s1, _h1, d1 = asyncio.run(_call_asgi(self.app, "POST", "/api/jst-auto/pending/t-a/rematch", {"dry_run": False}))
            s2, _h2, d2 = asyncio.run(_call_asgi(self.app, "POST", "/api/jst-auto/pending/t-b/rematch", {"dry_run": False}))
            self.assertEqual(s1, 200)
            self.assertEqual(s2, 200)
            self.assertEqual(d1["queue_position"], 1)
            self.assertEqual(d2["queue_position"], 2)
            self.assertTrue(d2["queued"])
            # 同待办重复点不会重复入队
            s3, _h3, d3 = asyncio.run(_call_asgi(self.app, "POST", "/api/jst-auto/pending/t-a/rematch", {"dry_run": False}))
            self.assertEqual(s3, 200)
            self.assertTrue(d3["duplicate"])
            self.assertEqual(d3["queue_task_id"], d1["queue_task_id"])

            # 启动 worker 后应严格串行执行完毕
            tq.start_task_queue_workers()
            done1 = self._wait_done(d1["queue_task_id"])
            done2 = self._wait_done(d2["queue_task_id"])
            self.assertEqual(done1["status"], "done", done1.get("error"))
            self.assertEqual(done2["status"], "done", done2.get("error"))
            self.assertEqual(order, [("start", "t-a"), ("end", "t-a"), ("start", "t-b"), ("end", "t-b")])

    def test_doc_task_queues_behind_same_warehouse_sync_task(self):
        # 同一分仓库：sync 通道聚水潭重跑正在写库时，doc 通道的批量入库要排队等它跑完，
        # 不能再并发写同一个 SQLite 库（会直接 database is locked 失败）；不同分仓不受影响。
        release = threading.Event()
        ev = []

        def fake_resolve(wh_key, tid, **kwargs):
            ev.append(("sync_start", tid))
            release.wait(5)
            ev.append(("sync_end", tid))
            return {"ok": True, "message": f"{tid} 完成", "stats": {"created": 1, "unmapped": []}}

        try:
            with patch.object(jst_router.runner, "resolve_pending", side_effect=fake_resolve):
                tq.start_task_queue_workers()
                sync_task, _d, _p = tq.enqueue_task(
                    "sync", "jst_rematch", "同仓补单", {"task_id": "t-x"},
                    warehouse_key="wh01", operator="测试员", user_id=7,
                )
                # 等 sync 任务真正开始跑
                deadline = time.time() + 5
                while time.time() < deadline and tq.get_task(sync_task["id"])["status"] != "running":
                    time.sleep(0.05)
                self.assertEqual(tq.get_task(sync_task["id"])["status"], "running")

                doc_same, _d2, _p2 = tq.enqueue_task(
                    "doc", "api_call", "同仓批量入库",
                    {"method": "POST", "path": "/api/inbounds/batch", "body": {"items": [{"product_id": 1, "quantity": 2}]}},
                    warehouse_key="wh01", operator="测试员", user_id=7,
                )
                doc_other, _d3, _p3 = tq.enqueue_task(
                    "doc", "api_call", "别的仓批量入库",
                    {"method": "POST", "path": "/api/inbounds/batch", "body": {"items": [{"product_id": 3, "quantity": 1}]}},
                    warehouse_key="wh02", operator="测试员", user_id=7,
                )

                # 别的仓的 doc 任务照常执行完
                done_other = self._wait_done(doc_other["id"])
                self.assertEqual(done_other["status"], "done", done_other.get("error"))
                # 同仓的 doc 任务必须还在排队，且 step 写明在等同仓同步任务（doc 线程最多 2s 轮询一次）
                deadline = time.time() + 4
                same_now = tq.get_task(doc_same["id"])
                while time.time() < deadline and "等待同仓同步任务" not in (same_now.get("step") or ""):
                    time.sleep(0.1)
                    same_now = tq.get_task(doc_same["id"])
                self.assertEqual(same_now["status"], "queued", "同仓写库里还没跑完，单据任务不应开始")
                self.assertIn("等待同仓同步任务", same_now["step"])
                self.assertEqual(len(self.created_inbounds), 1)  # 只有别的仓那条执行了

                # 放行 sync 任务 → 同仓 doc 任务自动接着执行
                release.set()
                self.assertEqual(self._wait_done(sync_task["id"])["status"], "done")
                done_same = self._wait_done(doc_same["id"])
                self.assertEqual(done_same["status"], "done", done_same.get("error"))
                self.assertEqual(len(self.created_inbounds), 2)
                self.assertEqual(ev, [("sync_start", "t-x"), ("sync_end", "t-x")])
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
