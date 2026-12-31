"""财务日期与自然月校验工具（统一杜绝 2026-11-31 等非法月末日期与不严谨区间）。"""
from __future__ import annotations

import calendar
import re
from datetime import date as _date

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def parse_month(ym: str) -> tuple[int, int] | None:
    """严格校验 YYYY-MM（月份 01~12），非法返回 None。"""
    s = (ym or "").strip()
    if not MONTH_RE.match(s):
        return None
    y, m = int(s[:4]), int(s[5:7])
    if y < 2000 or y > 2100 or m < 1 or m > 12:
        return None
    return y, m


def month_bounds_exact(ym: str) -> tuple[str, str]:
    """返回自然月的精确首尾日 (YYYY-MM-01, YYYY-MM-{28|29|30|31})。"""
    parsed = parse_month(ym)
    if not parsed:
        raise ValueError(f"无效月份格式：{ym!r}，应为 YYYY-MM（月份 01~12）")
    y, m = parsed
    last_day = calendar.monthrange(y, m)[1]
    return f"{y:04d}-{m:02d}-01", f"{y:04d}-{m:02d}-{last_day:02d}"


def clamp_iso_date(day_str: str) -> str:
    """容错解析 YYYY-MM-DD；若日期超出当月最大天数（如 2026-11-31），自动收口到月末真实日期。"""
    s = (day_str or "").strip()[:10]
    if not DATE_RE.match(s):
        raise ValueError(f"无效日期格式：{day_str!r}，应为 YYYY-MM-DD")
    y, m, d = int(s[:4]), int(s[5:7]), int(s[8:10])
    if m < 1 or m > 12:
        raise ValueError(f"无效月份：{day_str!r}")
    max_d = calendar.monthrange(y, m)[1]
    d_clamped = max(1, min(d, max_d))
    return f"{y:04d}-{m:02d}-{d_clamped:02d}"


def shift_month(ym: str, delta: int) -> str:
    """自然月加减 delta 个月。"""
    parsed = parse_month(ym)
    if not parsed:
        today = _date.today()
        y, m = today.year, today.month
    else:
        y, m = parsed
    idx = (y * 12 + (m - 1)) + int(delta)
    ny, nm = divmod(idx, 12)
    return f"{ny:04d}-{nm + 1:02d}"


def recent_months(end_ym: str, count: int = 6) -> list[str]:
    """返回以 end_ym 结尾的连续 count 个自然月列表（升序）。"""
    n = max(1, min(int(count or 6), 24))
    return [shift_month(end_ym, -(n - 1 - i)) for i in range(n)]


def is_full_month_range(date_from: str, date_to: str) -> bool:
    """判断 [date_from, date_to] 是否恰好覆盖完整自然月（起于 01 日、止于末日或 31 日）。"""
    df = (date_from or "").strip()[:10]
    dt = (date_to or "").strip()[:10]
    if not (DATE_RE.match(df) and DATE_RE.match(dt)):
        return False
    if df[8:10] != "01":
        return False
    parsed = parse_month(dt[:7])
    if not parsed:
        return False
    y, m = parsed
    last_d = calendar.monthrange(y, m)[1]
    return int(dt[8:10]) >= last_d
