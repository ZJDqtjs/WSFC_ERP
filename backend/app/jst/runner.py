"""自动出库执行器：导出聚水潭销售出库单 → 落到本地 → 复用 ERP 现有导入链路建出库单。

设计要点：
- 复用现有导入链路（routers/imports.py 的 parse_jushuitan_draft + _confirm_orders），
  不另写一套解析/结算逻辑，避免两套口径不一致；
- 导入前按「出库单号」去重（现有导入没有幂等，重复上传会重复建单）：
  出库单号只写在 remark 里（"聚水潭导入 单XXX …"），所以按草稿涉及的日期取 remark 反查；
- 整个执行过程有全局锁，定时与手动不会并发跑；运行状态放 STATE 供前端轮询；
- 定时调度用守护线程（与 maintenance.ActivityStore 一致的做法），每 20 秒检查一次到点未执行的任务，
  已执行的定时点记在设置文件里，服务重启也不会在同一分钟内重复执行。
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from ..database import DATA_DIR, DEFAULT_WAREHOUSE_KEY, get_current_key, get_sessionmaker, get_warehouses
from ..models import CodeMapping, Outbound, OutboundLine, SystemTodo, User
from . import settings as st
from .client import BASE_URL, JstSession, NotLoggedIn
from .config import JstConfig, parse_datetime, parse_schedule, resolve_window
from .exporter import (
    EXPORT_PAGE_PATH,
    PAGE_QUERY,
    SALEOUT_PATH,
    ExportError,
    Exporter,
    NoDataError,
    check_sms_code,
)
from .login import CaptchaRequired, LoginError, login, parse_warehouses

log = logging.getLogger("jst")


def _ensure_logger() -> None:
    """给 jst 日志挂一个 handler。

    默认情况下 INFO 级日志没人接收（uvicorn 只配自己的 logger），
    自动出库是在后台跑的，日志看不到就没法排查，所以这里自己挂一个并输出到服务日志。
    """
    if not log.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("[自动出库] %(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False


_ensure_logger()

SALEOUT_URL = f"{BASE_URL}{SALEOUT_PATH}{PAGE_QUERY}"
EXPORT_DIR_NAME = "jst_exports"  # backend/data/jst_exports/<分仓 key>/

# 出库单号在备注里的形态：f"聚水潭导入 单{doc_no} {快递}{单号}"
_DOC_NO_RE = re.compile(r"聚水潭导入\s*单(\S+)")

_JOB_LOCK = threading.Lock()  # 同一时间只允许一轮自动出库
# 定时任务撞车（多个分仓同一个定时点）时最多排队等多久（秒）。
# 原来抢不到锁就直接返回：既不排队、也不写执行记录，槽位却已标记完成 ——
# 2026-11-28 昆明仓 19:30 那一轮就是这样被静默吞掉的（当天 2000+ 单没导进来）。
SCHED_LOCK_WAIT = 30 * 60
# 定时点错过后的补跑宽限（分钟）：服务重启、升级或正好在跑别的任务时，
# 只要还在宽限期内，调度线程发现后会补跑一次并留执行记录——不再整天静默漏单。
# 超过宽限仍没跑到的，次日 05:00 的「昨天全量回补」会兜底补齐。
SCHED_CATCHUP_MINUTES = 120
_STATE_LOCK = threading.Lock()
STATE: dict[str, Any] = {
    "running": False,
    "warehouse": "",
    "trigger": "",
    "step": "",
    "started_at": "",
    "last": {},  # 最近一轮结果（含明细）
}


class _NamedUser:
    """设置里填的操作员在库里找不到时的兜底身份（只用到 .name）。"""

    def __init__(self, name: str):
        self.name = name


class _UploadShim:
    """给 imports.read_rows 用的最小文件对象（它只访问 .file）。"""

    def __init__(self, path: Path):
        self.file = io.BytesIO(path.read_bytes())
        self.filename = path.name


# ---------------------------------------------------------------- 状态
def _set_state(**kw) -> None:
    with _STATE_LOCK:
        STATE.update(kw)


def status() -> dict[str, Any]:
    with _STATE_LOCK:
        out = dict(STATE)
    out["scheduler"] = scheduler_alive()
    return out


def _update_last(patch: dict[str, Any]) -> None:
    with _STATE_LOCK:
        STATE["last"] = patch


# ---------------------------------------------------------------- 配置组装
def _build_config(key: str, target_co_id: str, out_dir: Path) -> JstConfig:
    d = st.load()
    g = st.globals_of(d)
    wh = st.wh_of(d, key)
    return JstConfig(
        cookie=g.get("cookie") or "",
        account=g.get("account") or "",
        password=g.get("password") or "",
        owner_co_id=g.get("owner_co_id") or "",
        authorize_co_id=target_co_id,
        output_dir=out_dir,
        window=wh.get("window") or "yesterday",
        fixed_range=_fixed_range(wh),
        io_date_field=g.get("io_date_field") or "io_date",
        min_interval=float(g.get("min_interval") or 10),
        timeout=float(g.get("timeout") or 120),
        max_retries=int(g.get("max_retries") or 3),
        schedule=_safe_schedule(wh.get("schedule") or []),
        filename_template=g.get("filename_template") or "销售出库单_{start:%Y%m%d}_{authorize_co_id}.xlsx",
        # 待办里人工填过验证码就带上（Cookie 失效重新登录时用）
        verify_code=st.pending_verify_code(key),
    )


def _safe_schedule(slots: list[str]):
    try:
        return parse_schedule(slots)
    except ValueError as e:
        log.warning("定时时间配置有问题，本次忽略：%s", e)
        return []


def _fixed_range(wh: dict[str, Any]) -> tuple[datetime, datetime] | None:
    """固定区间（补数据用）：两个都填才生效。"""
    raw_from = (wh.get("fixed_from") or "").strip()
    raw_to = (wh.get("fixed_to") or "").strip()
    if not raw_from or not raw_to:
        return None
    start, end = parse_datetime(raw_from), parse_datetime(raw_to)
    if start >= end:
        raise ValueError(f"固定区间起止时间不对：{raw_from} 必须早于 {raw_to}")
    return start, end


def resolve_range(wh: dict[str, Any], window: str | None = None, now: datetime | None = None):
    """本次导出的时间区间：固定区间优先，其次定时点自带的规则，最后分仓默认规则。"""
    fixed = _fixed_range(wh)
    if fixed:
        return fixed
    return resolve_window(window or wh.get("window") or "yesterday", now or datetime.now())


def export_dir(key: str) -> Path:
    return DATA_DIR / EXPORT_DIR_NAME / key


# ---------------------------------------------------------------- 登录态 / 分仓
def check_login() -> dict[str, Any]:
    """检查聚水潭登录态（Cookie 有效则返回 ok）。"""
    d = st.load()
    g = st.globals_of(d)
    if not g.get("cookie") and not (g.get("account") and g.get("password")):
        return {"ok": False, "message": "还没配置聚水潭账号密码或 Cookie"}
    session = JstSession(
        g.get("cookie") or "",
        float(g.get("min_interval") or 10),
        float(g.get("timeout") or 120),
        relogin=_relogin(g),
    )
    try:
        resp = session.get(SALEOUT_URL)
        JstSession.ensure_logged_in(resp)
        return {
            "ok": True,
            "message": "登录态正常，可以正常导出销售出库单",
            "cookie_refreshed": session.cookie != (g.get("cookie") or ""),
        }
    except NotLoggedIn as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:  # noqa: BLE001 - 网络异常也按"检查失败"返回
        return {"ok": False, "message": f"检查失败：{e}"}
    finally:
        session.close()


def fetch_jst_warehouses() -> dict[str, Any]:
    """拉取聚水潭账号可见的分仓列表（供设置里勾选）。"""
    d = st.load()
    g = st.globals_of(d)
    session = JstSession(
        g.get("cookie") or "",
        float(g.get("min_interval") or 10),
        float(g.get("timeout") or 120),
        relogin=_relogin(g),
    )
    try:
        resp = session.get(SALEOUT_URL)
        JstSession.ensure_logged_in(resp)
        resp.raise_for_status()
        items = parse_warehouses(resp.text)
        return {"ok": True, "warehouses": [{"co_id": w.co_id, "name": w.name} for w in items]}
    except (NotLoggedIn, LoginError) as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": f"拉取失败：{e}"}
    finally:
        session.close()


def _relogin(g: dict[str, Any]):
    """构造续登回调：成功后把新 Cookie 写回设置。"""
    account, password = g.get("account") or "", g.get("password") or ""
    if not (account and password):
        return None
    from .login import build_relogin

    base = build_relogin(account, password, g.get("cookie") or "", timeout=float(g.get("timeout") or 120),
                         verify_code=st.pending_verify_code(get_current_key()))
    if base is None:
        return None

    def _do() -> str:
        cookie = base()
        st.set_cookie(cookie)
        return cookie

    return _do


# ---------------------------------------------------------------- 导入
def _operator_user(db, name: str):
    """落库用的操作员：设置里指定的 → 第一个管理员 → 兜底只有名字的对象。"""
    if name:
        u = db.scalar(select(User).where(User.name == name))
        if u:
            return u
    u = db.scalars(select(User).where(User.role == "admin").order_by(User.id)).first()
    return u or _NamedUser(name or "自动出库")


def imported_doc_nos(db, dates: set[str]) -> set[str]:
    """找出这些日期里已经导入过的聚水潭出库单号（从出库单备注里反查）。"""
    if not dates:
        return set()
    rows = db.execute(select(Outbound.remark).where(Outbound.date.in_(sorted(dates)))).scalars()
    found: set[str] = set()
    for remark in rows:
        m = _DOC_NO_RE.search(remark or "")
        if m:
            found.add(m.group(1))
    return found


def import_file(key: str, path: Path, operator: str = "", skip_imported: bool = True,
                only_docs: set[str] | None = None, dry_run: bool = False,
                mappings: dict[str, int] | None = None,
                item_filter: dict[tuple[str, str], set[str]] | None = None,
                amount_override: dict[tuple[str, str], float] | None = None) -> dict[str, Any]:
    """把一个聚水潭导出的 xlsx 导入指定分仓（复用现有导入链路）。

    only_docs：只建这些聚水潭出库单号（推送其他仓时用：同一个文件里只推待办涉及的那几张单）；
    dry_run：只解析不建单（试算，不写库）；
    mappings：临时的「聚水潭商品名 → 商品 id」关联覆盖（推送弹窗补选的关联，试算也按它算）。
    item_filter / amount_override：推其他仓拆单用 —— 只保留属于目标仓的商品行，行金额用分给目标仓的份额。
    """
    from ..routers.imports import _confirm_orders, parse_jushuitan_draft

    maker = get_sessionmaker(key)
    db = maker()
    try:
        user = _operator_user(db, operator)
        (drafts, failed, skip, unmapped_codes, unmapped_list,
         unmatched_multi, _meta) = parse_jushuitan_draft(
            _UploadShim(path), db, user, only_docs=only_docs, mapping_override=mappings,
            item_filter=item_filter, amount_override=amount_override,
        )
        in_file = len(drafts)
        if only_docs is not None:
            drafts = [o for o in drafts if o.doc_no in only_docs]
        requested = len(drafts)
        dup: list[str] = []
        if skip_imported and drafts:
            done = imported_doc_nos(db, {o.date for o in drafts if o.date})
            keep = []
            for o in drafts:
                (dup if (o.doc_no and o.doc_no in done) else keep).append(o)
            drafts = keep
        if dry_run:
            db.rollback()   # 试算：解析阶段可能改过会话状态，一律不落库
            res: dict[str, Any] = {"created": 0, "failed": [], "warnings": []}
        else:
            res = _confirm_orders(db, user, drafts) if drafts else {"created": 0, "failed": [], "warnings": []}
        return {
            "orders": len(drafts) + len(dup),
            "orders_in_file": in_file,
            "requested": requested,       # 待建（已按 only_docs 过滤，未去重）
            "drafted": len(drafts),
            "created": res.get("created", 0),
            "duplicate_skipped": len(dup),
            "duplicate_docs": [o.doc_no for o in dup if o.doc_no],
            "status_skipped": skip if isinstance(skip, dict) else {},
            "failed": (failed or []) + (res.get("failed") or []),
            "warnings": res.get("warnings") or [],
            "unmapped": sorted(unmapped_codes or []),
            # 未关联商品的明细（含出现次数、规格、原因与候选商品），供「待办」页直接补关联
            "unmapped_detail": unmapped_list or [],
            "unmatched_multi": len(unmatched_multi or []),
            "operator": getattr(user, "name", "") or "",
        }
    finally:
        db.close()


# ---------------------------------------------------------------- 主流程
def run_once(
    key: str,
    *,
    target_co_ids: list[str] | None = None,
    window: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    trigger: str = "手动",
    do_import: bool | None = None,
    lock_wait: float = 0.0,
) -> dict[str, Any]:
    """跑一轮：导出所有勾选的聚水潭分仓 → （可选）导入当前 ERP 分仓。

    do_import=None 表示按分仓设置里的 auto_import；False 时只下载不建单（用于试跑）。
    lock_wait：抢不到全局锁时最多排队等多少秒；定时任务传 SCHED_LOCK_WAIT（手动仍立即返回提示）。
    """
    started = datetime.now()
    wait_text = f"{round(lock_wait / 60)} 分钟" if lock_wait >= 60 else f"{round(lock_wait)} 秒"
    if lock_wait > 0 and _JOB_LOCK.locked():
        log.info("自动出库[%s] %s：另一轮还在跑，排队等待（最多 %s）", trigger, key, wait_text)
    got_lock = (
        _JOB_LOCK.acquire(timeout=lock_wait) if lock_wait > 0
        else _JOB_LOCK.acquire(blocking=False)
    )
    if not got_lock:
        msg = (
            f"已有一轮自动出库在跑，排队 {wait_text} 仍未轮到，本次未执行"
            if lock_wait > 0 else "已有一轮自动出库在跑，请稍后再试"
        )
        skipped: dict[str, Any] = {
            "at": started.strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "ok": False,
            "warehouse": key,
            "warehouse_name": _wh_name(key),
            "targets": [],
            "files": [],
            "message": msg,
        }
        # 必须留痕：无声跳过会让「这天没数据」变成一个查不到原因的谜
        st.record_run(key, skipped)
        log.warning("自动出库[%s] %s：%s", trigger, key, msg)
        return skipped
    if lock_wait > 0 and (datetime.now() - started).total_seconds() >= 1:
        log.info("自动出库[%s] %s：排队 %.0f 秒后轮到，开始执行",
                 trigger, key, (datetime.now() - started).total_seconds())

    _set_state(running=True, warehouse=key, trigger=trigger, step="准备中", started_at=started.strftime("%Y-%m-%d %H:%M:%S"))
    result: dict[str, Any] = {
        "at": started.strftime("%Y-%m-%d %H:%M:%S"),
        "trigger": trigger,
        "ok": False,
        "warehouse": key,
        "warehouse_name": _wh_name(key),
        "targets": [],
        "files": [],
        "message": "",
        "stats": {},
    }
    # 提前声明：异常分支要用它们生成「待办」
    rng: tuple[datetime, datetime] | None = None
    files: list[Path] = []
    targets: list[dict[str, Any]] = []
    wh: dict[str, Any] = {}
    try:
        d = st.load()
        wh = st.wh_of(d, key)
        targets = wh.get("targets") or []
        if target_co_ids:
            wanted = {str(c) for c in target_co_ids}
            targets = [t for t in targets if str(t.get("co_id")) in wanted] or [
                {"co_id": str(c), "name": ""} for c in target_co_ids
            ]
        if not targets:
            raise ValueError("这个分仓还没勾选要导入的聚水潭分仓，请先在「自动出库设置」里设置")

        if start and end:
            rng = (start, end)
        else:
            rng = resolve_range(wh, window)
        result["window"] = f"{rng[0]:%Y-%m-%d %H:%M} ~ {rng[1]:%Y-%m-%d %H:%M}"

        out_dir = export_dir(key)
        empty: list[dict[str, str]] = []   # 本区间没有出库单的分仓（跳过，不影响其它仓）
        for t in targets:
            co_id = str(t.get("co_id"))
            name = t.get("name") or co_id
            _set_state(step=f"正在导出聚水潭分仓「{name}」…")
            cfg = _build_config(key, co_id, out_dir)
            try:
                with Exporter(cfg, on_cookie=st.set_cookie) as exporter:
                    files.append(exporter.export_with_retries(*rng))
            except NoDataError:
                # 这个仓这段时间没有出库单：跳过继续导别的仓（以前会把整轮判失败，已导的也白导）
                empty.append({"co_id": co_id, "name": name})
                log.info("聚水潭分仓「%s」在 %s ~ %s 没有出库单，跳过", name,
                         rng[0].strftime("%Y-%m-%d"), rng[1].strftime("%Y-%m-%d"))
                continue
            except (CaptchaRequired, NotLoggedIn):
                raise
            except ExportError as e:
                raise ExportError(f"分仓「{name}」导出失败：{e}") from e
            result["targets"].append({"co_id": co_id, "name": name, "file": files[-1].name})
        if empty:
            result["empty_targets"] = empty
        empty_names = "、".join(f"「{e['name']}」" for e in empty)

        result["files"] = [f.name for f in files]
        if not files:
            result["ok"] = True
            result["message"] = f"各分仓在这段时间都没有出库单（{empty_names}），无需导入"
            return result
        should_import = wh.get("auto_import", True) if do_import is None else do_import
        if should_import:
            agg: dict[str, Any] = {"orders": 0, "created": 0, "duplicate_skipped": 0, "failed": [], "unmapped": set()}
            status_skipped: dict[str, int] = {}
            detail: dict[str, dict] = {}
            for f in files:
                _set_state(step=f"正在导入 {f.name} …")
                stt = import_file(key, f, operator=wh.get("operator") or "", skip_imported=wh.get("skip_imported", True))
                agg["orders"] += stt.get("orders", 0)
                agg["created"] += stt.get("created", 0)
                agg["duplicate_skipped"] += stt.get("duplicate_skipped", 0)
                agg["failed"] += stt.get("failed") or []
                agg["unmapped"] |= set(stt.get("unmapped") or [])
                for it in stt.get("unmapped_detail") or []:
                    code = it.get("external_code") or ""
                    if not code:
                        continue
                    cur = detail.setdefault(code, dict(it))
                    if cur is not it:
                        cur["count"] = int(cur.get("count") or 0) + int(it.get("count") or 0)
                for k, v in (stt.get("status_skipped") or {}).items():
                    status_skipped[k] = status_skipped.get(k, 0) + int(v or 0)
            agg["unmapped"] = sorted(agg["unmapped"])
            agg["unmapped_detail"] = sorted(detail.values(), key=lambda x: -int(x.get("count") or 0))
            agg["status_skipped"] = status_skipped
            result["stats"] = agg
            result["ok"] = True
            # 「提示」与「失败」分开：提示=单子照建（如没建「人工打包费」商品，人工按费用记入；
            # 某行没配关联/换算），失败=这张单没建出来。另外把状态跳过里的「作废」明确写出来，
            # 免得被当成失败（作废单本来就不该建单）。
            soft = [f for f in agg["failed"] if str(f.get("level") or "") == "warn"]
            hard = [f for f in agg["failed"] if str(f.get("level") or "") != "warn"]
            void_n = int(status_skipped.get("作废") or 0)
            soft_reasons: dict[str, int] = {}
            for f in soft:
                k = str(f.get("reason") or "").strip()
                soft_reasons[k] = soft_reasons.get(k, 0) + 1
            soft_top = max(soft_reasons.items(), key=lambda kv: kv[1])[0] if soft_reasons else ""
            result["notices"] = soft
            result["message"] = (
                f"导出 {len(files)} 个文件，新建出库单 {agg['created']} 张"
                + (f"，跳过重复 {agg['duplicate_skipped']} 张" if agg["duplicate_skipped"] else "")
                + (f"，跳过作废 {void_n} 张" if void_n else "")
                + (f"，未关联商品 {len(agg['unmapped'])} 种（已生成待办，补完关联后可一键重跑）" if agg["unmapped"] else "")
                + (f"，提示 {len(soft)} 条（{soft_top[:40]}）" if soft else "")
                + (f"，失败 {len(hard)} 条" if hard else "")
                + (f"，{empty_names}没有出库单已跳过" if empty else "")
            )
            if agg["unmapped"]:
                result["pending_id"] = _open_unmapped_task(key, files, rng, targets, agg)
        else:
            result["ok"] = True
            result["message"] = (f"已导出 {len(files)} 个文件（按设置未自动导入）"
                                 + (f"，{empty_names}没有出库单已跳过" if empty else ""))
    except CaptchaRequired as e:
        result["message"] = str(e)
        result["need"] = "captcha"
        # 导出被平台安全中心拦下时，异常里带着 action/toAdmin/sid ——发现待办里填码后要用它调校验接口
        result["pending_id"] = _open_captcha_task(key, str(e), files, rng, targets, reason="captcha",
                                                  sms_auth=getattr(e, "auth_params", None))
    except NotLoggedIn as e:
        # Cookie 失效且没有账号密码可续登：同样交给「待办」——填验证码重新登录，或直接粘贴浏览器 Cookie
        result["message"] = str(e)
        result["need"] = "captcha"
        result["pending_id"] = _open_captcha_task(key, str(e), files, rng, targets, reason="not_logged_in")
    except (ExportError, LoginError, ValueError) as e:
        result["message"] = str(e) + (
            f"（已下载 {len(files)} 个文件但未导入，修好后按原区间再跑一次即可）" if files else ""
        )
    except Exception as e:  # noqa: BLE001 - 任何异常都要落到执行记录里，不能只进日志
        log.exception("自动出库执行失败")
        result["message"] = f"{type(e).__name__}: {e}"
    finally:
        if not result["stats"]:
            result.pop("stats", None)
        st.record_run(key, result)
        _update_last(result)
        _set_state(running=False, step="", warehouse="", trigger="")
        _JOB_LOCK.release()
        log.info("自动出库[%s] %s：%s", trigger, key, result.get("message"))
        # 跑完顺手核对一遍近期缺数据（后台线程，不阻塞本轮返回）；有缺口会写高优「数据缺失」待办
        try:
            threading.Thread(target=_audit_after_run, args=(key,), name=f"jst-audit-{key}", daemon=True).start()
        except Exception:  # noqa: BLE001
            pass
    return result


def _wh_name(key: str) -> str:
    for w in get_warehouses():
        if w.get("key") == key:
            return w.get("name") or key
    return key


# ---------------------------------------------------------------- 待办（人工介入）
def _pending_id(kind: str) -> str:
    return f"pt-{kind}-{datetime.now():%Y%m%d%H%M%S}"


def _range_text(rng: tuple[datetime, datetime] | None) -> str:
    return f"{rng[0]:%Y-%m-%d %H:%M} ~ {rng[1]:%Y-%m-%d %H:%M}" if rng else ""


def _range_iso(rng: tuple[datetime, datetime] | None) -> list[str]:
    return [rng[0].strftime("%Y-%m-%d %H:%M:%S"), rng[1].strftime("%Y-%m-%d %H:%M:%S")] if rng else []


def _task_base(key: str, kind: str, message: str, files: list[Path], rng, targets) -> dict[str, Any]:
    return {
        "id": _pending_id(kind),
        "type": kind,
        "message": message,
        "files": [f.name for f in files],
        "file_paths": [str(f) for f in files],
        "window": _range_text(rng),
        "range": _range_iso(rng),
        "targets": [{"co_id": str(t.get("co_id")), "name": t.get("name") or ""} for t in (targets or [])],
        "items": [],
        "status": "open",
    }


def _open_unmapped_task(key: str, files: list[Path], rng, targets, agg: dict[str, Any]) -> str:
    """有未关联商品 → 生成待办：补完关联后可一键重跑（只重新导入已下载的文件）。"""
    items = agg.get("unmapped_detail") or []
    task = _task_base(
        key, "unmapped",
        f"有 {len(agg.get('unmapped') or [])} 种聚水潭商品还没关联系统商品；"
        f"在待办里补完关联后点「完成并重新导入」即可把剩下的单建出来",
        files, rng, targets,
    )
    task["items"] = items
    task = st.upsert_pending(key, task)
    _notify(key, task)
    return task["id"]


def _open_captcha_task(key: str, message: str, files: list[Path], rng, targets, *, reason: str,
                       sms_auth: dict[str, Any] | None = None) -> str:
    """导出/登录需要人工介入（验证码 / Cookie 失效）→ 生成待办。

    sms_auth 是聚水潭给的动作参数（action/toAdmin/sid）：有它就能拿人工填的验证码调
    CheckSmsAuthCode 真正通过这道校验；没有它（比如登录态失效）只能靠换 Cookie。
    """
    task = _task_base(key, "captcha", message, files, rng, targets)
    task["reason"] = reason
    if sms_auth:
        task["sms_auth"] = sms_auth
    task = st.upsert_pending(key, task)
    _notify(key, task)
    return task["id"]


def _notify(key: str, task: dict[str, Any]) -> None:
    """待办通知：站内（登录后弹窗，前端自己拉 /pending）一定有；另可选 webhook 推到手机。

    webhook 一次把几种常见字段都发出去，兼容：企业微信/钉钉机器人（msgtype+text.content）、
    Server酱/Bark（title+desp）。没配 webhook 就只记日志（站内照样能看到）。
    """
    text = f"【ERP 自动出库待办】{_wh_name(key)}：{task.get('message')}"
    log.warning("%s", text)
    url = (st.globals_view().get("notify_webhook") or "").strip()
    if not url:
        return

    def _post() -> None:
        try:
            from ._http import httpx

            payload = {
                "msgtype": "text", "text": {"content": text},
                "title": "ERP 自动出库待办", "desp": text, "message": text,
                "warehouse": key, "task_id": task.get("id"),
            }
            with httpx.Client(timeout=10) as c:
                c.post(url, json=payload)
            log.info("待办已推送到 webhook")
        except Exception as e:  # noqa: BLE001 - 推送失败不影响主流程
            log.warning("待办 webhook 推送失败：%s", e)

    threading.Thread(target=_post, daemon=True).start()


def _save_mappings(key: str, mappings: list[dict[str, Any]]) -> int:
    """保存「聚水潭商品名 → 系统商品」关联（与「聚水潭关联」页用的是同一张表）。"""
    from sqlalchemy import select as _select

    from ..models import CodeMapping

    db = get_sessionmaker(key)()
    saved = 0
    try:
        for m in mappings or []:
            code = str(m.get("external_code") or "").strip()
            pid = m.get("product_id")
            if not code or not pid:
                continue
            row = db.scalar(_select(CodeMapping).where(
                CodeMapping.source == "jushuitan", CodeMapping.external_code == code))
            if row:
                row.product_id = int(pid)
                row.updated_at = datetime.now()
            else:
                db.add(CodeMapping(source="jushuitan", external_code=code, external_name=code,
                                   product_id=int(pid)))
            saved += 1
        db.commit()
    finally:
        db.close()
    return saved


def _exact_norm(s: Any) -> str:
    """100% 同名的比较口径：去掉所有空白 + 忽略大小写（不改字、不做相似度）。"""
    return re.sub(r"\s+", "", str(s or "")).lower()


def pick_exact_match(ext_name: str, products: list[Any], attr: str = "name") -> Any | None:
    """在系统商品里找「名称/编码 100% 相同」的那一个；有歧义就不猜（返回 None）。

    取商品的优先级与导入链路（routers/imports.py 的 _resolve_jst_product）保持一致：
    同名的**订单小类**优先（小类才有规格、关联结算与「代发」语义），其次唯一同名商品；
    多个同名订单小类（或既无小类又有多条同名）视为歧义，交人工选。
    """
    key = _exact_norm(ext_name)
    if not key:
        return None
    hits = [p for p in products if _exact_norm(getattr(p, attr, "")) == key]
    orders = [p for p in hits if getattr(p, "product_type", "") == "order"]
    if len(orders) == 1:
        return orders[0]
    if len(hits) == 1:
        return hits[0]
    return None


def exact_rematch(key: str, items: list[dict[str, Any]],
                  only_codes: list[str] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按「100% 同名」重新匹配待补全的聚水潭商品名（只读，不写库）。

    只认完全一致的名称/编码（忽略空格与大小写），绝不做前缀/相似度匹配：
    用户把商品资料维护好之后点一下，命中的自动关联并重新出库，其余仍留在待办里人工选。

    返回 (匹配上的 [{external_code, product_id, product_name}], 仍未匹配的 items)。
    """
    from ..models import Product

    db = get_sessionmaker(key)()
    try:
        prods = list(db.execute(select(Product)).scalars())
        matched: list[dict[str, Any]] = []
        left: list[dict[str, Any]] = []
        for it in items or []:
            code = str(it.get("external_code") or "").strip()
            if not code:
                continue
            if only_codes and code not in only_codes:
                left.append(it)
                continue
            hit = pick_exact_match(code, prods, "name") or pick_exact_match(code, prods, "code")
            if hit is None:
                left.append(it)
                continue
            matched.append({"external_code": code, "product_id": int(hit.id), "product_name": hit.name})
        return matched, left
    finally:
        db.close()


def reimport_files(key: str, paths: list[str], operator: str = "", skip_imported: bool = True) -> dict[str, Any]:
    """只重新导入已下载的文件（不再去聚水潭导一遍）。"""
    agg: dict[str, Any] = {"orders": 0, "created": 0, "duplicate_skipped": 0, "failed": [], "unmapped": set()}
    detail: dict[str, dict] = {}
    for p in paths or []:
        f = Path(p)
        if not f.exists():
            continue
        _set_state(step=f"正在重新导入 {f.name} …")
        stt = import_file(key, f, operator=operator, skip_imported=skip_imported)
        agg["orders"] += stt.get("orders", 0)
        agg["created"] += stt.get("created", 0)
        agg["duplicate_skipped"] += stt.get("duplicate_skipped", 0)
        agg["failed"] += stt.get("failed") or []
        agg["unmapped"] |= set(stt.get("unmapped") or [])
        for it in stt.get("unmapped_detail") or []:
            code = it.get("external_code") or ""
            if code and code not in detail:
                detail[code] = it
    agg["unmapped"] = sorted(agg["unmapped"])
    agg["unmapped_detail"] = sorted(detail.values(), key=lambda x: -int(x.get("count") or 0))
    agg["files"] = [Path(p).name for p in paths or [] if Path(p).exists()]
    return agg


def resolve_pending(key: str, task_id: str, *, mappings: list[dict[str, Any]] | None = None,
                    verify_code: str = "", cookie: str = "", user_name: str = "",
                    lock_wait: float = 0, on_step: Any = None) -> dict[str, Any]:
    """处理一条待办：保存关联 / 记录验证码或 Cookie → 自动重跑 → 更新或关闭待办。

    重跑策略：
    - unmapped（商品资料待补全）：只重新导入待办里记着的文件，不去聚水潭再导一次；
    - captcha（验证码 / Cookie 失效）：带着新验证码或 Cookie 整轮重跑（需要重新导出）。
    """
    task = next((t for t in st.wh_of(st.load(), key).get("pending") or [] if t.get("id") == task_id), None)
    if not task:
        raise ValueError("待办不存在或已被处理")

    saved = _save_mappings(key, mappings or [])
    if verify_code:
        st.patch_pending_item(key, task_id, {"verify_code": verify_code.strip()})
    if cookie:
        st.set_cookie(cookie.strip())  # 全局 Cookie，所有分仓共用
        st.patch_pending_item(key, task_id, {"cookie_saved": True})

    wh = st.wh_of(st.load(), key)
    rng: tuple[datetime, datetime] | None = None
    if task.get("range"):
        try:
            rng = (parse_datetime(task["range"][0]), parse_datetime(task["range"][1]))
        except Exception:  # noqa: BLE001 - 存档时间坏掉就退回按规则算
            rng = None

    def _emit_step(msg: str) -> None:
        if callable(on_step):
            try:
                on_step(msg)
            except Exception:
                pass

    if task.get("type") == "unmapped" and task.get("file_paths"):
        # 只重新导入：自己拿锁（run_once 会自己拿，不能在这里拿，否则死锁）
        if lock_wait > 0:
            _emit_step("等待聚水潭执行通道…")
            got = _JOB_LOCK.acquire(timeout=float(lock_wait))
        else:
            got = _JOB_LOCK.acquire(blocking=False)
        if not got:
            return {"ok": False, "message": "已有一轮自动出库在跑，请稍后再点「完成」", "mappings_saved": saved}
        try:
            _emit_step("正在重新导入出库文件…")
            _set_state(running=True, warehouse=key, trigger=f"待办重试·{user_name or '手动'}",
                       step="重新导入", started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            agg = reimport_files(key, task["file_paths"], operator=wh.get("operator") or "",
                                 skip_imported=wh.get("skip_imported", True))
            res: dict[str, Any] = {
                "ok": bool(agg["created"]) or not agg["unmapped"],
                "message": f"重新导入完成：新建出库单 {agg['created']} 张"
                          + (f"，还有 {len(agg['unmapped'])} 种商品未关联" if agg["unmapped"]
                             else "，未关联商品已全部解决"),
                "window": task.get("window") or "",
                "files": agg.get("files") or [],
                "stats": {k: (sorted(v) if isinstance(v, set) else v) for k, v in agg.items()},
            }
        finally:
            _set_state(running=False, step="", warehouse="", trigger="")
            _JOB_LOCK.release()
    else:
        # 验证码待办：先把人工填的码交给聚水潭校验，通过了才重跑。
        # 直接重跑的话，导出请求会再触发一条新短信、把用户手里那条码顶掉（这就是以前"填了也不对"的原因）。
        sms_auth = task.get("sms_auth") or {}
        if verify_code and sms_auth.get("action"):
            _emit_step("正在向聚水潭校验短信验证码…")
            auth_kw = {k: sms_auth.get(k) for k in ("action", "to_admin", "sid")}
            ok, why = check_sms_code(st.load().get("cookie") or "", sms_code=verify_code, **auth_kw)
            if not ok:
                log.info("待办 %s 验证码校验未通过：%s", task_id, why)
                return {"ok": False, "verify_failed": True, "mappings_saved": saved, "pending_left": 0,
                        "task_id": task_id,
                        "message": f"聚水潭校验未通过：{why}。请填最新一条短信里的验证码（后发的新码会让旧码失效）"}
            log.info("待办 %s 验证码已通过聚水潭校验，开始重跑导出", task_id)
        # 整轮重跑（run_once 内部会拿锁、写执行记录）
        _emit_step("正在重新导出并导入出库单…")
        res = run_once(key, target_co_ids=[str(t.get("co_id")) for t in task.get("targets") or []],
                       start=rng[0] if rng else None, end=rng[1] if rng else None,
                       trigger=f"待办重试·{user_name or '手动'}",
                       lock_wait=float(lock_wait or 0))

    stats = res.get("stats") or {}
    left = sorted(stats.get("unmapped") or []) if task.get("type") == "unmapped" else []
    built = int(stats.get("created") or 0)
    dup = int(stats.get("duplicate_skipped") or 0)
    if res.get("ok") and not left and (built or dup):
        st.close_pending(key, task_id, status="done",
                         note=f"已保存 {saved} 条关联；{res.get('message') or ''}")
    elif left:
        upd = dict(task)
        upd["items"] = stats.get("unmapped_detail") or []
        upd["message"] = f"还有 {len(left)} 种聚水潭商品未关联，补完后可继续重跑"
        st.upsert_pending(key, upd)
    else:
        # 没建单也没跳过任何已建单：说明这轮什么也没落地，待办保持打开
        st.patch_pending_item(key, task_id, {
            "note": f"已保存 {saved} 条关联；{res.get('message') or ''}（没有新建出库单，待办保留）"})
    log.info("待办 %s 处理结果：%s", task_id, res.get("message"))
    return {**res, "mappings_saved": saved, "pending_left": len(left), "task_id": task_id}


# ---------------------------------------------------------------- 推其他仓出库
def _product_briefs(key: str) -> list[dict[str, Any]]:
    """目标分仓的商品清单（推送弹窗里补选关联用）。

    settle=True 表示这个商品配了扣减关联（能真扣库存）；订单小类没配扣减 = 代发（不扣库存，
    成本按参考成本计），库存大类没配关联则会在建单时报错 —— 前端按这个标记提示，避免选错。
    """
    from ..models import Product

    db = get_sessionmaker(key)()
    try:
        rows = db.execute(select(Product)).scalars()
        out = []
        for p in rows:
            if getattr(p, "is_active", True) is False:
                continue
            has_ded = bool(getattr(p, "stock_links", None)) or bool(getattr(p, "stock_product_id", None))
            out.append({
                "id": p.id,
                "name": p.name,
                "type": p.product_type or "stock",
                "category": p.category or "",
                "settle": has_ded,
                "pack": len(getattr(p, "pack_items", None) or []),
                "cost": round(float(p.unit_cost or 0), 4),
            })
        return sorted(out, key=lambda x: (x["type"] != "order", x["name"]))
    finally:
        db.close()


def _enrich_unmapped(target_key: str, detail: list[dict[str, Any]]) -> None:
    """给目标仓还缺关联的商品补上「候选系统商品」（用目标仓自己的商品库算相似度）。"""
    if not detail:
        return
    from ..routers.imports import _suggest_candidates

    db = get_sessionmaker(target_key)()
    try:
        for it in detail:
            code = str(it.get("external_code") or "")
            if not code:
                continue
            it["suggest"] = _suggest_candidates(db, code)
    finally:
        db.close()


def _src_settled_gross(db, doc_no: str, date: str) -> float | None:
    """本仓已为这张聚水潭单记的销售金额（扣点前 gross_sales 合计）；没建过返回 None。"""
    rows = db.execute(
        select(Outbound.id, Outbound.remark).where(
            Outbound.date == date, Outbound.remark.like(f"%单{doc_no}%")
        )
    ).all()
    ids = []
    for oid, rm in rows:
        mm = _DOC_NO_RE.search(rm or "")
        if mm and mm.group(1) == doc_no:
            ids.append(oid)
    if not ids:
        return None
    v = db.scalar(
        select(func.coalesce(func.sum(OutboundLine.gross_sales), 0.0)).where(
            OutboundLine.outbound_id.in_(ids), OutboundLine.line_type == "sale"
        )
    )
    return float(v or 0.0)


def push_to_warehouse(
    src_key: str,
    target_key: str,
    *,
    files: list[str] | None = None,
    codes: list[str] | None = None,
    mappings: list[dict[str, Any]] | None = None,
    operator: str = "",
    user_name: str = "",
    dry_run: bool = False,
    only_affected: bool = True,
    skip_imported: bool = True,
    lock_wait: float = 0,
    on_step: Any = None,
) -> dict[str, Any]:
    """把「商品资料待补全」待办里的单推到另一个分仓建出库单。

    场景：这些单的商品在本仓没有商品资料 / 关联结算，但同样的商品在别的分仓（如 wh01）
    早就维护好了 —— 货实际上是从那个仓发走的。这里直接拿聚水潭原始导出文件，用
    **目标分仓自己的**商品 / 编码关联 / 打包规则重新解析并建单，本仓数据一概不动。

    - mappings：在弹窗里给「目标仓也缺关联」的商品补选的关联（保存到**目标仓**的聚水潭关联，
      以后同一个商品名在该仓自动带上）；
    - codes：本次推送范围（待办里勾选的聚水潭商品名；不传/空=待办全部）。只推「含有这些商品」的单，
      没勾的商品不会推，也不会因为它在目标仓没建档而卡住整个待办；
    - only_affected=True（默认）：只推「含有待办里那些未关联商品」的单；同一文件里
      其它已经在本仓正常出库的单不会重复推到目标仓；
    - 目标仓已建过的单按出库单号跳过（幂等，重复点不会建两份）；
    - dry_run=True：只解析给预览（能建几张 / 目标仓还缺哪些关联 / 可选的系统商品），不写任何库。
    - 正式推送返回 resolved_codes（已落到目标仓、可从待办划掉的商品）与 remaining_codes。
    """
    from ..routers.imports import jushuitan_rows, parse_jushuitan_name, read_rows

    paths = [Path(p) for p in (files or []) if p]
    exists = [p for p in paths if p.exists()]
    res: dict[str, Any] = {
        "ok": False,
        "dry_run": bool(dry_run),
        "target": target_key,
        "target_name": _wh_name(target_key),
        "source_name": _wh_name(src_key),
        "files": [p.name for p in exists],
        "orders_in_file": 0,      # 文件里的单总数
        "affected": 0,            # 含未关联商品的单数（只推这些）
        "requested": 0,           # 目标仓解析出来、准备新建的单数（未去重）
        "created": 0,
        "duplicate_skipped": 0,
        "failed": [],
        "warnings": [],
        "unmapped": [],
        "unmapped_detail": [],
        "already_in_source": [],  # 这些单在本仓已经建过（可能只建了已关联的几行）
        "skipped_files": [],
        "mappings_saved": 0,      # 本次在弹窗里补选、保存到目标仓的关联条数
        "products": [],           # 目标仓商品清单（仅试算时返回，供弹窗补选关联）
        "codes": [],              # 本次推送范围（待办里勾选的聚水潭商品名）
        "resolved_codes": [],     # 已在目标仓建单、可从待办里划掉的商品（正式推送时返回）
        "remaining_codes": [],    # 本次范围内没推成的商品（仍留在待办）
        "message": "",
    }
    if not exists:
        res["message"] = "待办里的导出文件不在了（可能已被清理），请先在自动出库设置里重新导出一次"
        return res
    if target_key == src_key:
        res["message"] = "目标分仓不能是当前分仓"
        return res
    if target_key not in {w.get("key") for w in get_warehouses()}:
        res["message"] = f"分仓不存在：{target_key}"
        return res
    if lock_wait > 0:
        if callable(on_step):
            try:
                on_step("等待聚水潭执行通道…")
            except Exception:
                pass
        got = _JOB_LOCK.acquire(timeout=float(lock_wait))
    else:
        got = _JOB_LOCK.acquire(blocking=False)
    if not got:
        res["message"] = "已有一轮自动出库在跑，请稍后再推"
        return res

    try:
        if callable(on_step):
            try:
                on_step(f"正在推送到「{_wh_name(target_key)}」…")
            except Exception:
                pass
        _set_state(running=True, warehouse=target_key, trigger=f"推送其他仓·{user_name or '手动'}",
                   step=f"正在推送到「{_wh_name(target_key)}」…",
                   started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        # 弹窗里补选的关联：写进**目标仓**的聚水潭关联（预览/试算不写）
        if not dry_run and mappings:
            res["mappings_saved"] = _save_mappings(target_key, mappings)
        # 补选的关联在本次解析里直接生效（试算也能看到「补完还差什么」，不用先写库）
        override = {
            str(m.get("external_code") or "").strip(): int(m["product_id"])
            for m in (mappings or [])
            if m.get("external_code") and m.get("product_id")
        }
        want = {str(c).strip() for c in (codes or []) if str(c).strip()}
        res["codes"] = sorted(want)
        dup_docs: set[str] = set()
        failed: list[dict[str, Any]] = []
        warns: list[str] = []
        detail: dict[str, dict[str, Any]] = {}
        already_src: set[str] = set()
        # 每个勾选商品出现在哪些聚水潭单里 / 这些单的日期：推送后据此判断哪些商品已真正推到目标仓
        code_docs: dict[str, set[str]] = {}
        doc_dates: dict[str, str] = {}
        for f in exists:
            _set_state(step=f"正在解析 {f.name} …")
            try:
                jrows, _skipped = jushuitan_rows(read_rows(_UploadShim(f)))
            except Exception as e:  # noqa: BLE001 - 单个文件读不了不影响其它文件
                res["skipped_files"].append(f"{f.name}（{e}）")
                continue
            docs = {str(r.get("doc_no")) for r in jrows if r.get("doc_no")}
            res["orders_in_file"] += len(docs)
            if want:
                for r in jrows:
                    dn = str(r.get("doc_no") or "")
                    if not dn:
                        continue
                    if r.get("date") and dn not in doc_dates:
                        doc_dates[dn] = str(r.get("date"))
                    for nm, _q in parse_jushuitan_name(r.get("name")):
                        if nm in want:
                            code_docs.setdefault(nm, set()).add(dn)
            if only_affected:
                affected = {
                    str(r["doc_no"]) for r in jrows
                    if r.get("doc_no") and want and ({n for n, _q in parse_jushuitan_name(r.get("name"))} & want)
                }
            else:
                affected = set(docs)
            if not affected:
                res["skipped_files"].append(f"{f.name}（文件里没有涉及待办的未关联商品）")
                continue
            res["affected"] += len(affected)
            # —— 拆单规则（与手动导入的跨仓分流同一套口径）——
            # 每行商品先看本仓：本仓有启用商品 → 留本仓（货从本仓发）；其余（本仓没建档/已停用）
            # 交给目标仓解析（目标仓也没建档的仍显示为「目标仓缺关联」）。
            # 目标仓只补建属于它的商品行；金额 = 这一行实收 − 本仓已记的扣点前销售金额，
            # 本仓已记的那部分不动，两边合计不会把同一笔实收记两遍。
            item_filter: dict[tuple[str, str], set[str]] = {}
            amount_override: dict[tuple[str, str], float] = {}
            target_docs: set[str] = set()
            blocked_docs: set[str] = set()
            from ..routers.imports import _resolve_jst_product

            src_db = get_sessionmaker(src_key)()
            tgt_db = get_sessionmaker(target_key)()
            try:
                try:
                    dates = {str(r.get("date")) for r in jrows
                             if str(r.get("doc_no")) in affected and r.get("date")}
                    already_src |= (imported_doc_nos(src_db, dates) & affected)
                except Exception as e:  # noqa: BLE001 - 只是提示信息，取不到就算了
                    log.info("推送前查本仓已建单失败：%s", e)
                src_map = {str(m.external_code): m for m in src_db.execute(select(CodeMapping)).scalars()}
                tgt_map = {str(m.external_code): m for m in tgt_db.execute(select(CodeMapping)).scalars()}
                for _c, _pid in override.items():
                    tgt_map[_c] = CodeMapping(source="jushuitan", external_code=_c, product_id=int(_pid))
                row_counts: dict[str, int] = {}
                for r in jrows:
                    _dn = str(r.get("doc_no") or "")
                    if _dn in affected:
                        row_counts[_dn] = row_counts.get(_dn, 0) + 1
                for r in jrows:
                    dn = str(r.get("doc_no") or "")
                    if dn not in affected:
                        continue
                    wh_field = r.get("warehouse")
                    full_items = parse_jushuitan_name(r.get("name"))
                    if not full_items:
                        continue
                    src_names: set[str] = set()
                    all_names = {nm for nm, _q in full_items}
                    for nm in all_names:
                        p_src = _resolve_jst_product(src_db, src_map, nm, wh_field)
                        if p_src is not None and getattr(p_src, "is_active", True) is not False:
                            src_names.add(nm)
                    other_names = all_names - src_names
                    if not other_names:
                        # 这行商品按规则全留在本仓，没有要推去目标仓的行
                        continue
                    rk = (dn, str(r.get("name") or ""))
                    if src_names:
                        if row_counts.get(dn, 0) > 1:
                            blocked_docs.add(dn)
                            failed.append({"doc": dn, "reason": "这张聚水潭单有多行商品，暂不支持拆单推送"})
                            continue
                        gross = _src_settled_gross(src_db, dn, str(r.get("date") or ""))
                        if gross is None:
                            blocked_docs.add(dn)
                            failed.append({"doc": dn, "reason": (
                                f"本仓还有属于本仓的商品行（{'、'.join(sorted(src_names))}）没建过单，"
                                f"请先在待办里补本仓关联并重导，再推目标仓部分")})
                            continue
                        row_amount = float(r.get("amount") or 0)
                        target_amt = round(row_amount - gross, 2)
                        if target_amt < 0:
                            warns.append(
                                f"单{dn}：本仓已记 {gross:.2f} 大于整行实收 {row_amount:.2f}，目标仓金额按 0 记")
                            target_amt = 0.0
                        amount_override[rk] = target_amt
                    item_filter[rk] = other_names
                    target_docs.add(dn)
            finally:
                src_db.close()
                tgt_db.close()
            if blocked_docs:
                target_docs -= blocked_docs
                item_filter = {k: v for k, v in item_filter.items() if k[0] not in blocked_docs}
                amount_override = {k: v for k, v in amount_override.items() if k[0] not in blocked_docs}
            if not target_docs:
                res["skipped_files"].append(f"{f.name}（没有属于「{_wh_name(target_key)}」的商品行可建）")
                continue

            _set_state(step=f"正在用「{_wh_name(target_key)}」的商品资料导入 {f.name} …")
            try:
                stt = import_file(target_key, f, operator=operator, skip_imported=skip_imported,
                                  only_docs=target_docs, dry_run=dry_run, mappings=override or None,
                                  item_filter=item_filter, amount_override=amount_override)
            except Exception as e:  # noqa: BLE001 - 单个文件失败不影响其它文件
                failed.append({"doc": f.name, "reason": f"{type(e).__name__}: {e}"})
                continue
            res["requested"] += int(stt.get("requested") or 0)
            res["created"] += int(stt.get("created") or 0)
            dup_docs |= set(stt.get("duplicate_docs") or [])
            failed += stt.get("failed") or []
            warns += stt.get("warnings") or []
            for it in stt.get("unmapped_detail") or []:
                code = str(it.get("external_code") or "")
                if code and code not in detail:
                    detail[code] = it

        res["duplicate_skipped"] = len(dup_docs)
        res["failed"] = failed
        res["warnings"] = warns
        res["unmapped_detail"] = sorted(detail.values(), key=lambda x: -int(x.get("count") or 0))
        res["unmapped"] = [str(it.get("external_code")) for it in res["unmapped_detail"]]
        res["already_in_source"] = sorted(already_src)

        if not dry_run and want:
            # 推送后判断勾选的商品里哪些已经真正落到目标仓（目标仓出库单备注带「单{聚水潭单号}」）：
            # 它出现的每一张单都已建过（本次新建或之前已建被跳过），且它本身在目标仓不缺关联 → 已搞定。
            built_docs: set[str] = set()
            try:
                dates = {d for d in doc_dates.values() if d}
                if dates:
                    tdb = get_sessionmaker(target_key)()
                    try:
                        built_docs = imported_doc_nos(tdb, dates)
                    finally:
                        tdb.close()
            except Exception as e:  # noqa: BLE001 - 只是推算待办能否划掉，查不到就保守保留
                log.info("推送后查目标仓已建单失败：%s", e)
            missing = set(res["unmapped"])
            resolved = [
                c for c in sorted(want)
                if c not in missing and code_docs.get(c) and code_docs[c] <= built_docs
            ]
            res["resolved_codes"] = resolved
            res["remaining_codes"] = sorted(want - set(resolved))

        if dry_run:
            res["ok"] = True
            # 试算顺带把「目标仓还能选哪些商品」给前端：缺关联的每种给候选，外加目标仓商品清单
            _enrich_unmapped(target_key, res["unmapped_detail"])
            res["products"] = _product_briefs(target_key)
            if not res["affected"]:
                res["message"] = "文件里没找到涉及这些未关联商品的单，没有需要推送的"
            else:
                parts = [
                    f"「{res['target_name']}」预计可新建 {max(0, res['requested'] - len(dup_docs))} 张",
                    f"已建过跳过 {len(dup_docs)} 张" if dup_docs else "",
                    f"目标仓仍缺关联 {len(res['unmapped'])} 种" if res["unmapped"] else "",
                    f"解析失败 {len(failed)} 条" if failed else "",
                ]
                res["message"] = "；".join([p for p in parts if p]) or "没有需要推送的单"
        else:
            res["ok"] = bool(res["created"]) or not res["requested"]
            res["message"] = (
                "文件里没找到涉及这些未关联商品的单，没有需要推送的" if not res["affected"] else
                f"已推到「{res['target_name']}」新建出库单 {res['created']} 张"
                + (f"，跳过已建 {len(dup_docs)} 张" if dup_docs else "")
                + (f"，目标仓仍缺关联 {len(res['unmapped'])} 种（相关单没建成）" if res["unmapped"] else "")
                + (f"，失败 {len(failed)} 条" if failed else "")
            )
            if res["created"]:
                st.record_run(target_key, {
                    "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "trigger": f"从「{_wh_name(src_key)}」推送·{user_name or '手动'}",
                    "ok": True,
                    "warehouse": target_key,
                    "warehouse_name": _wh_name(target_key),
                    "message": res["message"],
                    "stats": {"created": res["created"], "duplicate_skipped": len(dup_docs),
                              "failed": failed[:20], "unmapped": res["unmapped"]},
                }, update_last=False)
        log.info("推送到「%s」：%s", target_key, res["message"])
        return res
    finally:
        _set_state(running=False, step="", warehouse="", trigger="")
        _JOB_LOCK.release()


# ---------------------------------------------------------------- 缺数据巡检（强提醒进待办）
# 每天核对「聚水潭当天导出文件里的已出库单」与「系统已建出库单」：
# - 有导出文件但系统少单 → 建高优待办「数据缺失」，明细列出缺单数/金额/商品；
# - 当天没导出文件且系统也没有任何出库单 → 建高优待办「没找到当天数据」；
# - 补齐后（缺单=0）下次巡检自动把待办标为已完成。
AUDIT_LOOKBACK_DAYS = 10
_AUDIT_LOCK = threading.Lock()


def _jst_day_docs(key: str, day: date) -> tuple[list[Path], dict[str, dict[str, Any]]]:
    """读某天该分仓的聚水潭导出文件，返回 (文件列表, {出仓单号: {amount, goods}})，只取「已出库」。"""
    import openpyxl

    files = sorted(export_dir(key).glob(f"销售出库单_{day:%Y%m%d}_*.xlsx"))
    docs: dict[str, dict[str, Any]] = {}
    for f in files:
        wb = None
        try:
            wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
            ws = wb[wb.sheetnames[0]]
            it = ws.iter_rows(values_only=True)
            try:
                hdr = list(next(it))
            except StopIteration:
                continue
            idx = {n: hdr.index(n) for n in ("出仓单号", "状态", "实付金额", "商品信息") if n in hdr}
            if "出仓单号" not in idx or "状态" not in idx:
                continue
            i_doc, i_st = idx["出仓单号"], idx["状态"]
            i_amt, i_goods = idx.get("实付金额"), idx.get("商品信息")
            for r in it:
                if r is None or i_doc >= len(r) or i_st >= len(r):
                    continue
                doc = str(r[i_doc] or "").strip()
                if not doc or doc == "None":
                    continue
                if doc.endswith(".0"):
                    doc = doc[:-2]
                if str(r[i_st] or "").strip() != "已出库" or doc in docs:
                    continue
                try:
                    amt = float(r[i_amt] or 0) if i_amt is not None and i_amt < len(r) else 0.0
                except Exception:  # noqa: BLE001
                    amt = 0.0
                goods = str(r[i_goods] or "") if i_goods is not None and i_goods < len(r) else ""
                docs[doc] = {"amount": amt, "goods": goods}
        except Exception as e:  # noqa: BLE001 - 单个文件坏了不影响其它日期
            log.warning("缺数据巡检读取 %s 失败：%s", f.name, e)
        finally:
            if wb is not None:
                try:
                    wb.close()
                except Exception:  # noqa: BLE001
                    pass
    return files, docs


def _goods_names(goods: str) -> list[str]:
    names: list[str] = []
    for i, seg in enumerate(str(goods or "").split(",")):
        seg = seg.strip()
        if not seg:
            continue
        if i == 0:
            seg = re.sub(r"^\d+\.", "", seg)
        m = re.match(r"^(.*?)\*(\d+)$", seg)
        names.append((m.group(1).strip() if m else seg))
    return names


def _save_missing_todo(key: str, day_str: str, alert: bool, title: str, detail: str, meta: dict) -> None:
    """写/关一条「数据缺失」系统待办。dedupe_key 按 分仓+日期 幂等。"""
    from ..routers.todos import SystemTodoCreateIn, upsert_system_todo

    dk = f"jst_missing:{key}:{day_str}"
    now = datetime.now()
    cdb = get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    try:
        existing = cdb.scalar(select(SystemTodo).where(SystemTodo.dedupe_key == dk).limit(1))
        if alert:
            row, _created = upsert_system_todo(
                cdb,
                SystemTodoCreateIn(
                    title=title, detail=detail, category="data", priority="high",
                    warehouse_key=key, due_date=day_str, link_page="report",
                    meta=meta, source="jst_audit", dedupe_key=dk,
                ),
                operator="系统巡检",
            )
            if (row.status or "pending") != "pending":
                row.status = "pending"
                row.resolved_at = None
                row.resolved_by = ""
            row.updated_at = now
        elif existing is not None and (existing.status or "pending") == "pending":
            existing.status = "done"
            existing.resolved_by = "系统巡检：数据已补齐"
            existing.resolved_at = now
            existing.updated_at = now
            existing.detail = ((existing.detail or "") + f"\n【{now:%Y-%m-%d %H:%M} 系统巡检】{detail}").strip()
        cdb.commit()
    except Exception:
        cdb.rollback()
        raise
    finally:
        cdb.close()


def audit_missing_days(key: str, days: int = AUDIT_LOOKBACK_DAYS,
                       start_date: date | None = None, end_date: date | None = None) -> dict[str, Any]:
    """巡检某分仓近期每天的聚水潭出库数据是否缺失；缺数据就写「数据缺失」高优待办。

    返回 {ok, dates: {date_str: {kind, missing, missing_amount, ...}}, todo_written}。
    """
    if not _AUDIT_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "另一个缺数据巡检正在运行"}
    try:
        from collections import Counter
        from ..models import Outbound as Ob

        ed = end_date or (datetime.now().date() - timedelta(days=1))
        sd = start_date or (ed - timedelta(days=max(1, int(days)) - 1))
        db = get_sessionmaker(key)()
        results: dict[str, Any] = {}
        try:
            cur = sd
            while cur <= ed:
                day_str = cur.isoformat()
                files, source_docs = _jst_day_docs(key, cur)
                rows = list(db.execute(select(Ob.remark, Ob.date).where(Ob.date == day_str)).scalars())
                has_erp = bool(rows)
                erp_docs: set[str] = set()
                for rm in rows:
                    m = _DOC_NO_RE.search(rm or "")
                    if m:
                        erp_docs.add(m.group(1))
                missing = [d for d in source_docs if d not in erp_docs]
                n = len(missing)
                missing_amt = round(sum(float(source_docs[d]["amount"] or 0) for d in missing), 2)
                wh_name = _wh_name(key)
                if files and n > 0:
                    top: Counter = Counter()
                    for d in missing:
                        for nm in _goods_names(source_docs[d]["goods"]):
                            top[nm] += 1
                    top_txt = "；".join(f"{nm} {c}单" for nm, c in top.most_common(4))
                    title = f"【缺数据】{day_str} {wh_name}：聚水潭出库少 {n} 单（实付 ¥{missing_amt:,.2f}）"
                    detail = (
                        f"聚水潭当天已出库 {len(source_docs)} 单，系统已导入 {len(source_docs) - n} 单，缺 {n} 单（实付金额 ¥{missing_amt:,.2f}）。\n"
                        + (f"缺单商品：{top_txt}。\n" if top_txt else "")
                        + "常见原因：商品未关联/已停用、一单多货规则未绑定到现用商品，或导入失败。\n"
                        + f"处理：到「自动出库设置」按 {day_str} 重新导出并导入（或重新导入当天文件）；补齐后本待办会自动关闭。\n"
                        + f"涉及文件：{'、'.join(f.name for f in files)}"
                    )
                    meta = {"kind": "shortfall", "date": day_str, "missing": n, "missing_amount": missing_amt,
                            "source_done": len(source_docs), "erp_matched": len(source_docs) - n}
                    _save_missing_todo(key, day_str, True, title, detail, meta)
                    results[day_str] = {"kind": "shortfall", **meta}
                elif not files and not has_erp:
                    title = f"【缺数据】{day_str} {wh_name}：没有找到当天聚水潭出库数据"
                    detail = (
                        f"系统里 {day_str} 没有任何出库单，也没有找到当天的聚水潭导出文件（自动导出可能失败或未执行）。\n"
                        f"处理：到「自动出库设置」按 {day_str} 补导出并导入；补齐后本待办会自动关闭。"
                    )
                    meta = {"kind": "no_source", "date": day_str}
                    _save_missing_todo(key, day_str, True, title, detail, meta)
                    results[day_str] = {"kind": "no_source", **meta}
                else:
                    ok_detail = (f"当天聚水潭已出库 {len(source_docs)} 单已全部在系统内。"
                                 if files and source_docs
                                 else (f"当天没有聚水潭已出库单（已导出文件）。" if files else f"系统当天已有 {len(rows)} 张出库单。"))
                    _save_missing_todo(key, day_str, False, "", ok_detail, {"kind": "ok", "date": day_str})
                    results[day_str] = {"kind": "ok", "missing": 0, "missing_amount": 0.0,
                                        "source_done": len(source_docs), "erp_matched": len(source_docs)}
                cur += timedelta(days=1)
        finally:
            db.close()
        return {"ok": True, "warehouse": key, "start": sd.isoformat(), "end": ed.isoformat(), "dates": results}
    finally:
        _AUDIT_LOCK.release()


def _audit_after_run(key: str) -> None:
    """执行完一轮自动出库后异步巡检一次（不影响主流程，失败只记日志）。"""
    try:
        res = audit_missing_days(key)
        bad = {k: v for k, v in (res.get("dates") or {}).items() if v.get("kind") in ("shortfall", "no_source")}
        if bad:
            log.warning("缺数据巡检[%s] 发现 %d 天缺数据：%s", key, len(bad), "、".join(sorted(bad)))
    except Exception as e:  # noqa: BLE001
        log.warning("缺数据巡检[%s] 失败：%s", key, e)


# ---------------------------------------------------------------- 定时调度
_scheduler_started = False
_sched_lock = threading.Lock()
_last_daily_audit = ""


def start_scheduler() -> None:
    """启动定时调度守护线程（幂等）。"""
    global _scheduler_started
    with _sched_lock:
        if _scheduler_started:
            return
        _scheduler_started = True
    threading.Thread(target=_loop, name="jst-auto-scheduler", daemon=True).start()
    log.info("定时调度已启动（每 20 秒检查一次）")


def scheduler_alive() -> bool:
    """调度线程是否活着（设置页与 /status 用它显示「定时调度：运行中/未启动」）。"""
    if not _scheduler_started:
        return False
    return any(t.name == "jst-auto-scheduler" and t.is_alive() for t in threading.enumerate())


def _maybe_daily_audit(now: datetime) -> None:
    """每天 06:00 后对已启用分仓跑一次「缺数据巡检」（后台线程，一天只跑一次）。"""
    global _last_daily_audit
    if now.hour < 6:
        return
    today = f"{now:%Y-%m-%d}"
    if _last_daily_audit == today:
        return
    _last_daily_audit = today
    d = st.load()
    keys = []
    for k in list((d.get("warehouses") or {}).keys()):
        w = st.wh_of(d, k)
        if w.get("enabled") and w.get("targets"):
            keys.append(k)
    if not keys:
        return

    def _run():
        for k in keys:
            _audit_after_run(k)

    try:
        threading.Thread(target=_run, name="jst-missing-audit", daemon=True).start()
    except Exception:  # noqa: BLE001
        log.warning("缺数据每日巡检线程启动失败")


def _loop() -> None:
    while True:
        now = datetime.now()
        try:
            _tick(now)
        except Exception as e:  # noqa: BLE001 - 调度线程不能因单次异常退出
            log.warning("自动出库调度检查出错：%s", e)
        try:
            _maybe_daily_audit(now)
        except Exception as e:  # noqa: BLE001
            log.warning("缺数据每日巡检检查出错：%s", e)
        time.sleep(20)


def _jitter_seconds(key: str, day: str, slot_text: str, span: int) -> int:
    """按 (分仓, 日期, 定时点) 生成稳定的随机偏移秒数，范围 [-span, +span]。

    用哈希而不是 random：同一分钟内 tick 多次结果一致，服务重启也不会变，
    但每天的偏移都不同——触发时间自然散开，不再是"每天同一分同一秒精确执行"。
    """
    if span <= 0:
        return 0
    h = int(hashlib.md5(f"{key}|{day}|{slot_text}".encode()).hexdigest()[:8], 16)
    return (h % (2 * span + 1)) - span


def next_runs_with_jitter(key: str, wh: dict[str, Any], limit: int = 3) -> list[str]:
    """界面展示用的「接下来几次实际执行时间」：把定时浮动算进去（只做展示，不参与调度判定）。"""
    span = int(wh.get("jitter_minutes") or 0) * 60
    try:
        parsed = parse_schedule(wh.get("schedule") or [])
    except ValueError:
        return []
    now = datetime.now()
    out: list[datetime] = []
    for day_offset in range(0, 8):
        day = now.date().fromordinal(now.date().toordinal() + day_offset)
        day_str = f"{day:%Y-%m-%d}"
        for s in parsed:
            base = datetime(day.year, day.month, day.day, s.hour, s.minute)
            off = _jitter_seconds(key, day_str, f"{day_str} {s.hour:02d}:{s.minute:02d}", span)
            target = base + timedelta(seconds=off)
            if target.date() != base.date():
                target = base
            if target > now:
                out.append(target)
        if len(out) >= limit:
            break
    return [f"{t:%Y-%m-%d %H:%M}" for t in sorted(out)[:limit]]


def _tick(now: datetime) -> None:
    day = f"{now:%Y-%m-%d}"
    d = st.load()
    for key in list((d.get("warehouses") or {}).keys()):
        wh = st.wh_of(d, key)
        if not wh.get("enabled") or not wh.get("targets"):
            continue
        try:
            slots = parse_schedule(wh.get("schedule") or [])
        except ValueError as e:
            log.warning("分仓 %s 的定时时间配置有问题：%s", key, e)
            continue
        span = int(wh.get("jitter_minutes") or 0) * 60  # 分钟 → 秒
        for slot in slots:
            stamp = f"{day} {slot.hour:02d}:{slot.minute:02d}"
            base = now.replace(hour=slot.hour, minute=slot.minute, second=0, microsecond=0)
            offset = _jitter_seconds(key, day, stamp, span)
            target = base + timedelta(seconds=offset)
            if target.date() != now.date():
                target, offset = base, 0  # 浮动不跨天，否则去重用的 stamp 日期会对不上
            if now < target:
                continue  # 还没到（浮动后的）触发时刻
            late = (now - target).total_seconds()
            if late >= SCHED_CATCHUP_MINUTES * 60:
                continue  # 迟到超过宽限期：不再补跑（次日 05:00 的昨天全量回补会兜底）
            if not st.mark_slot(key, stamp, day):
                continue  # 这个定时点已经跑过（或服务刚重启但已记录）
            if late >= 60:
                log.warning("定时点 %s %s 已迟到 %.0f 分钟，宽限期内补跑一次（浮动 %+ds；区间规则 %s）",
                            key, stamp, late / 60, offset, slot.window or wh.get("window"))
            else:
                log.info("到点触发自动出库：%s %s（浮动 %+ds → 实际 %s；区间规则 %s）",
                         key, stamp, offset, f"{target:%H:%M:%S}", slot.window or wh.get("window"))
            threading.Thread(
                target=run_once,
                args=(key,),
                kwargs={"window": slot.window or None, "trigger": "定时", "lock_wait": SCHED_LOCK_WAIT},
                name=f"jst-auto-run-{key}",
                daemon=True,
            ).start()
    st.prune_slots(day)
