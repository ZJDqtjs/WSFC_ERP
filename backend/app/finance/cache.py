"""财务报表版本化缓存与写后主动失效中心。

设计目标：
1. 任何财务写入（台账、付款、估调、广告、物流、盘点、入库、出库）调用 `invalidate_finance()` 递增版本号，
   使下一次报表查询立即拿到最新结果（彻底消灭 60s/300s 脏缓存）。
2. 保留同键请求合并（single-flight）与 Semaphore 并发闸门，修复“超大结果未缓存导致等待线程重复计算”与
   “不完整结果（含失败分仓）被长期缓存”的缺陷。
3. 进程级全局版本号极轻量（单整数自增），零锁争用、零跨库 I/O。
"""
from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable, Iterable

from .contracts import is_result_incomplete

HEAVY_CACHE_TTL = 60.0
PROFIT_CACHE_TTL = 300.0
HEAVY_CACHE_MAX = 48

_LOCK = threading.Lock()
_CACHE: dict[tuple, tuple[float, float, Any]] = {}   # key -> (ts, ttl, payload)
_INFLIGHT: dict[tuple, tuple[threading.Event, list]] = {}  # key -> (ev, [result, exc])

# 领域版本号：全局 + 分仓维度
_GLOBAL_VERSION: int = 1
_DOMAIN_VERSIONS: dict[str, int] = {}
_WH_VERSIONS: dict[str, int] = {}

HEAVY_GATE = threading.Semaphore(2)
PROFIT_GATE = threading.Semaphore(1)


def get_finance_version(warehouse_key: str = "all", domains: Iterable[str] | None = None) -> str:
    """返回当前财务数据版本指纹；包含全局版本、分仓版本与可选领域版本。"""
    wk = (warehouse_key or "all").strip() or "all"
    with _LOCK:
        g = _GLOBAL_VERSION
        if wk == "all":
            w_part = g
        else:
            w_part = _WH_VERSIONS.get(wk, 0) + _WH_VERSIONS.get("all", 0) + _WH_VERSIONS.get("hq", 0)
        if not domains:
            return f"v{g}.{w_part}"
        d_sum = sum(_DOMAIN_VERSIONS.get(d, 0) for d in domains)
        return f"v{g}.{w_part}.{d_sum}"


def invalidate_finance(
    domains: Iterable[str] | None = None,
    warehouse_key: str = "all",
    affected_months: Iterable[str] | None = None,
) -> int:
    """财务数据写入成功后调用：递增版本号并清理相关缓存，保证下一次读取立即可见。"""
    global _GLOBAL_VERSION
    wk = (warehouse_key or "all").strip() or "all"
    doms = set(domains or ("all",))
    with _LOCK:
        _GLOBAL_VERSION += 1
        _WH_VERSIONS[wk] = _WH_VERSIONS.get(wk, 0) + 1
        _WH_VERSIONS["all"] = _WH_VERSIONS.get("all", 0) + 1
        for d in doms:
            _DOMAIN_VERSIONS[d] = _DOMAIN_VERSIONS.get(d, 0) + 1
        # 直接按分仓清理受影响的缓存键，避免残留旧版本占内存
        if wk in ("all", "hq", ""):
            _CACHE.clear()
        else:
            drop = [k for k in _CACHE if (wk in k or "all" in k)]
            for k in drop:
                _CACHE.pop(k, None)
        ver = _GLOBAL_VERSION
    _mark_snapshot_dirty_safe(wk)
    return ver


def _mark_snapshot_dirty_safe(warehouse_key: str) -> None:
    try:
        from .snapshot import mark_warehouse_dirty

        mark_warehouse_dirty(warehouse_key)
    except Exception:
        pass


def clear_all_finance_caches() -> None:
    """测试或运维强制清空所有财务缓存。"""
    invalidate_finance(domains={"all"}, warehouse_key="all")


def _estimate_cacheable(result: Any) -> bool:
    """检查结果是否适合进入内存缓存（不缓存不完整结果或超大明细列表）。"""
    if is_result_incomplete(result):
        return False
    if isinstance(result, list) and len(result) > 2000:
        return False
    if isinstance(result, dict):
        # 避免巨型明细字典撑爆进程内存
        for k in ("rows", "expense_items", "items"):
            v = result.get(k)
            if isinstance(v, list) and len(v) > 5000:
                return False
    return True


def heavy_cached(
    key: tuple,
    compute: Callable[[], Any],
    *,
    gate: threading.Semaphore = HEAVY_GATE,
    ttl: float | None = None,
    warehouse_key: str = "all",
    copy_result: bool = False,
) -> Any:
    """带版本隔离、请求合并（single-flight）、并发闸门与不完整结果保护的缓存执行器。"""
    eff_ttl = HEAVY_CACHE_TTL if ttl is None else float(ttl)
    ver = get_finance_version(warehouse_key)
    vkey = (ver, *key)
    now = time.monotonic()

    with _LOCK:
        hit = _CACHE.get(vkey)
        if hit and now - hit[0] < hit[1]:
            return copy.deepcopy(hit[2]) if copy_result else hit[2]
        inflight = _INFLIGHT.get(vkey)
        if inflight is None:
            ev = threading.Event()
            holder: list = [None, None]  # [result, exc]
            _INFLIGHT[vkey] = (ev, holder)
            is_leader = True
        else:
            ev, holder = inflight
            is_leader = False

    if not is_leader:
        ev.wait(timeout=300.0)
        if holder[1] is not None:
            raise holder[1]
        if holder[0] is not None:
            return copy.deepcopy(holder[0]) if copy_result else holder[0]
        # 极端超时兜底
        with gate:
            return compute()

    try:
        with gate:
            result = compute()
        holder[0] = result
        if eff_ttl > 0 and _estimate_cacheable(result):
            with _LOCK:
                if len(_CACHE) >= HEAVY_CACHE_MAX:
                    oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
                    _CACHE.pop(oldest, None)
                _CACHE[vkey] = (time.monotonic(), eff_ttl, result)
        return copy.deepcopy(result) if copy_result else result
    except Exception as exc:
        holder[1] = exc
        raise
    finally:
        with _LOCK:
            _INFLIGHT.pop(vkey, None)
            ev.set()
