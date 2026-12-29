"""财务报表统一响应元信息（meta）与数据完整性契约（兼容旧前端/移动端字段）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any


def build_report_meta(
    *,
    basis: str,
    date_basis: str = "business_date",
    warehouse_scope: str = "all",
    includes_hq: bool = False,
    data_version: str = "",
    expected_warehouses: int = 1,
    loaded_warehouses: int = 1,
    failed_warehouses: list[dict[str, Any]] | None = None,
    warnings: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造统一的报表 meta 块，保证任何分仓失败/缺数都能被前端显式感知。"""
    failed = list(failed_warehouses or [])
    warns = list(warnings or [])
    if failed:
        names = [str(x.get("name") or x.get("key") or "") for x in failed]
        warns.insert(0, {
            "code": "WAREHOUSE_FAILED",
            "severity": "critical",
            "message": f"以下分仓数据读取失败，当前结果为不完整汇总：{'、'.join(names)}",
        })
    status = "complete"
    if failed:
        status = "partial" if loaded_warehouses > 0 else "failed"
    elif any(w.get("severity") == "critical" for w in warns):
        status = "estimated"

    meta: dict[str, Any] = {
        "schema_version": "2.0",
        "basis": basis,
        "date_basis": date_basis,
        "warehouse_scope": warehouse_scope,
        "includes_hq": bool(includes_hq),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_version": data_version or "v0",
        "completeness": {
            "status": status,
            "is_complete": len(failed) == 0,
            "expected_warehouses": int(expected_warehouses),
            "loaded_warehouses": int(loaded_warehouses),
            "failed_warehouses": failed,
        },
        "warnings": warns,
    }
    if extra:
        meta.update(extra)
    return meta


def is_result_incomplete(result: Any) -> bool:
    """判断计算结果是否包含失败分仓（不完整结果不应长期写入正常缓存）。"""
    if not isinstance(result, dict):
        return False
    meta = result.get("meta")
    if isinstance(meta, dict):
        comp = meta.get("completeness")
        if isinstance(comp, dict) and comp.get("is_complete") is False:
            return True
    failed = result.get("failed_warehouses") or result.get("failed")
    if isinstance(failed, list) and len(failed) > 0:
        return True
    return False
