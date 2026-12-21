"""写请求幂等防重中间件（纯 ASGI）。

- 仅拦截带非空 ``X-Idempotency-Key`` 请求头的 ``POST/PUT/PATCH/DELETE`` 请求（跳过 SSE ``/stream``）。
- 无该请求头时零开销直通，100% 兼容既有脚本、外部调用和单元测试。
- 在途请求重复抵达立即返回 HTTP 409；2xx 成功结果缓存 120s 内重放原响应（附加 ``X-Idempotency-Replayed: 1``）。
- 异常或 4xx/5xx 失败响应立即删除缓存键，允许用户修正后重新提交。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any

from .database import get_current_key

TTL_SECONDS = 120.0
IN_FLIGHT_TIMEOUT = 180.0
MAX_ENTRIES = 2000
MAX_CACHE_BODY_BYTES = 512 * 1024  # 512KB
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}


def clear_idempotency_cache() -> None:
    """清空幂等缓存（供单元测试清理状态）。"""
    with _LOCK:
        _CACHE.clear()


def _prune_locked(now: float) -> None:
    """清理过期条目并限制最大缓存条数（需持锁调用）。"""
    expired = []
    for k, v in _CACHE.items():
        if v.get("state") == "in_flight":
            if now - float(v.get("ts") or 0) > IN_FLIGHT_TIMEOUT:
                expired.append(k)
        else:
            if now - float(v.get("ts") or 0) > TTL_SECONDS:
                expired.append(k)
    for k in expired:
        _CACHE.pop(k, None)

    if len(_CACHE) >= MAX_ENTRIES:
        done_keys = [
            (float(v.get("ts") or 0), k)
            for k, v in _CACHE.items()
            if v.get("state") != "in_flight"
        ]
        done_keys.sort(key=lambda x: x[0])
        drop_n = max(1, len(_CACHE) - MAX_ENTRIES + 1)
        for _, k in done_keys[:drop_n]:
            _CACHE.pop(k, None)


def _header_value(scope: dict, name: bytes) -> str:
    for k, v in scope.get("headers") or ():
        if k.lower() == name:
            return v.decode("latin-1").strip()
    return ""


def _caller_identity(scope: dict) -> str:
    cookie_raw = _header_value(scope, b"cookie")
    if cookie_raw:
        # 哈希整段 Cookie 或提取会话令牌，避免在内存中保留明文敏感值
        return "ck:" + hashlib.sha256(cookie_raw.encode("utf-8", "ignore")).hexdigest()[:24]
    client = scope.get("client")
    host = client[0] if isinstance(client, (list, tuple)) and client else "unknown"
    return f"ip:{host}"


async def _send_json(send, status: int, payload: dict[str, Any], extra_headers: list[tuple[bytes, bytes]] | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class IdempotencyMiddleware:
    """ASGI 幂等防重中间件（必须注册在 ``WarehouseScopeMiddleware`` 内侧）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "").upper()
        path = str(scope.get("path") or "")
        if method not in _WRITE_METHODS or path.endswith("/stream"):
            await self.app(scope, receive, send)
            return

        idem_key = _header_value(scope, b"x-idempotency-key")
        if not idem_key:
            await self.app(scope, receive, send)
            return
        idem_key = idem_key[:160]

        scope_key = (_caller_identity(scope), get_current_key(), method, path, idem_key)
        now = time.monotonic()

        with _LOCK:
            _prune_locked(now)
            entry = _CACHE.get(scope_key)
            if entry is not None:
                if entry.get("state") == "in_flight":
                    await_reply = ("in_flight", None)
                else:
                    await_reply = ("done", entry)
            else:
                _CACHE[scope_key] = {"state": "in_flight", "ts": now}
                await_reply = ("proceed", None)

        mode, cached = await_reply
        if mode == "in_flight":
            await _send_json(
                send,
                409,
                {
                    "detail": "该操作正在处理中，请勿重复提交",
                    "duplicate_in_flight": True,
                },
            )
            return

        if mode == "done" and cached is not None:
            replay_headers = [
                (k, v)
                for k, v in (cached.get("headers") or [])
                if k.lower() not in (b"content-length", b"content-encoding", b"x-idempotency-replayed")
            ]
            body = cached.get("body") or b""
            replay_headers.append((b"content-length", str(len(body)).encode("ascii")))
            replay_headers.append((b"x-idempotency-replayed", b"1"))
            await send({
                "type": "http.response.start",
                "status": int(cached.get("status") or 200),
                "headers": replay_headers,
            })
            await send({"type": "http.response.body", "body": body})
            return

        status_holder = {"status": 500, "headers": [], "too_large": False, "chunks": []}

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                status_holder["status"] = int(message.get("status") or 500)
                status_holder["headers"] = list(message.get("headers") or [])
            elif message.get("type") == "http.response.body":
                chunk = message.get("body") or b""
                if not status_holder["too_large"]:
                    cur_len = sum(len(c) for c in status_holder["chunks"])
                    if cur_len + len(chunk) <= MAX_CACHE_BODY_BYTES:
                        status_holder["chunks"].append(chunk)
                    else:
                        status_holder["too_large"] = True
                        status_holder["chunks"].clear()
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            with _LOCK:
                _CACHE.pop(scope_key, None)
            raise

        status = status_holder["status"]
        if 200 <= status < 300 and not status_holder["too_large"]:
            body_bytes = b"".join(status_holder["chunks"])
            with _LOCK:
                _CACHE[scope_key] = {
                    "state": "done",
                    "ts": time.monotonic(),
                    "status": status,
                    "headers": status_holder["headers"],
                    "body": body_bytes,
                }
        else:
            with _LOCK:
                _CACHE.pop(scope_key, None)
