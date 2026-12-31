import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .database import (
    DEFAULT_WAREHOUSE_KEY,
    get_default_key,
    get_warehouses,
    set_request_key,
)
from .idempotency import IdempotencyMiddleware
from .initdb import ensure_schema, init_warehouse
from .maintenance import on_service_start, record_request, should_record, start_activity_store
from .routers import ad_local, adprofit, ai, auth, backup, brush_out, deductions, express, express_reconcile, finance_insights, fresh, imports, inbound, inventory, jst_auto, ledger, maintenance, open_api, others, outbound, pack_rules, payables, pop_auto, product_data, products, reconcile, report, task_queue, todos, uploads, warehouse_in, warehouses, wechat_ingest
from .task_queue import start_task_queue_workers, stop_task_queue_workers
from .routers.backup import create_backup_file, create_json_backup_file, load_config

# 桌面 Web 前端目录（WSFC_ERP/web/static，前后端分离；SERVE_STATIC=1 时后端顺带托管）
STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "web" / "static"
# 根配置位于 WSFC_ERP 根目录
CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "config.json"
with CONFIG_PATH.open(encoding="utf-8") as config_file:
    ROUTES = json.load(config_file).get("routes", {})
API_ROUTE = ROUTES.get("api", "/api").rstrip("/") or "/api"
UPLOAD_ROUTE = ROUTES.get("uploads", "/uploads").rstrip("/") or "/uploads"

# 前后端分离：默认后端只提供 API（SERVE_STATIC=0，由 nginx / web/serve.py 托管前端）。
# 需要单进程一体化预览时，设 SERVE_STATIC=1 让后端顺带托管 static/。
SERVE_STATIC = os.getenv("SERVE_STATIC", "0") in ("1", "true", "yes", "on")


class UploadAuthMiddleware:
    """上传文件鉴权：``/uploads/*`` 只允许已登录会话读取。

    文件名只是微秒时间戳，链接一旦泄露（转发、日志、截图），任何人都能直接打开票据/附件；
    因此在应用层拦一道——即使 nginx 配置没更新、或后端端口被临时暴露，也不会裸奔。
    只校验令牌签名与有效期，不查库（每张图片都查一次数据库太重）。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and str(scope.get("path", "")).startswith(UPLOAD_ROUTE + "/"):
            from starlette.requests import Request as _Request
            from starlette.responses import PlainTextResponse

            from .auth import COOKIE_NAME, decode_token

            if not decode_token(_Request(scope).cookies.get(COOKIE_NAME)):
                await PlainTextResponse("未登录", status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class WarehouseScopeMiddleware:
    """把「当前分仓」从进程全局改为**请求级**：按登录 cookie 里的会话令牌解析本次请求属于哪个仓。

    这是"一人切仓，全员被登出"的根因修复：分仓随会话走，服务端不再有全局当前仓，
    谁的会话在哪个仓互不影响。请求结束即清空，绝不外泄到其他请求。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from starlette.requests import Request as _Request

        from .auth import COOKIE_NAME, token_warehouse

        token = _Request(scope).cookies.get(COOKIE_NAME)
        set_request_key(token_warehouse(token))
        try:
            await self.app(scope, receive, send)
        finally:
            set_request_key(None)


def _backup_all_warehouses() -> None:
    """逐个分仓备份，随后备份 backend/json 目录。

    分仓改为"随登录会话"之后，服务端已不存在唯一的"当前仓"，因此自动备份必须覆盖全部
    已注册分仓，否则只有默认仓有备份。
    """
    for w in get_warehouses():
        try:
            create_backup_file(w["key"])
        except Exception as e:  # 单个仓失败不影响其他仓
            print(f"[自动备份] {w.get('key')} 失败:", e)
    # json 目录（含不在 .db 里的业务配置）整目录备份，无变化则内部自动跳过
    if load_config().get("json_backup_enabled", True):
        try:
            name = create_json_backup_file()
            if name:
                print(f"[自动备份] json 目录已打包：{name}")
        except Exception as e:  # noqa: BLE001
            print("[自动备份] json 目录备份失败:", e)


# 启动后首轮自动备份的延迟秒数：不在 lifespan 里同步跑（原来会把「应用启动完成」拖慢 ~10 秒，
# 并和启动初始化、首屏请求挤在同一时段），而是等启动完成、服务就绪后再由后台线程执行。
AUTO_BACKUP_START_DELAY = 60.0


async def auto_backup_loop():
    """每 60 秒检查一次；开启自动备份且距上次备份超过间隔则执行备份。

    首轮在启动后约 AUTO_BACKUP_START_DELAY 秒执行（等价于「上次备份」提前了 间隔-延迟）。
    """
    import time as _time

    interval0 = max(0.5, float(load_config().get("interval_hours", 2) or 2)) * 3600
    last = _time.monotonic() - max(0.0, interval0 - AUTO_BACKUP_START_DELAY)
    while True:
        await asyncio.sleep(60)
        cfg = load_config()
        if not cfg.get("enabled", True):
            last = _time.monotonic()
            continue
        interval = max(0.5, float(cfg.get("interval_hours", 2))) * 3600
        if _time.monotonic() - last >= interval:
            # 备份涉及百兆级 SQLite 复制与磁盘写入，必须放到工作线程执行，
            # 否则会直接冻死主 asyncio 事件循环（连 4ms 的 /auth/me 都会卡成 7~8 秒）。
            await asyncio.to_thread(_backup_all_warehouses)
            last = _time.monotonic()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 0) 网站活动日志后台写盘线程；同时「再次启动主服务 = 维护完成」，按约定自动结束维护模式
    start_activity_store()
    resumed = on_service_start()
    if resumed:
        print(f"[维护模式] 主服务已启动，自动结束「{resumed}」状态，恢复正常访问")
    # 1) 默认仓（奥斯迪）初始化（幂等）；只有它会播种「入仓品资料」模板清单（历史行为），
    #    其它分仓一律不播——入仓品资料是各分仓自己的台账，不能互相串（见 init_warehouse.seed_catalog）
    init_warehouse(DEFAULT_WAREHOUSE_KEY, seed_catalog=True)
    # 2) 初始化默认分仓（新登录会话的起点）：与奥斯迪不同时也初始化（防 db 文件在但表缺失）
    default_key = get_default_key()
    if default_key != DEFAULT_WAREHOUSE_KEY:
        init_warehouse(default_key)
    # 3) 其余分仓补齐表结构：各分仓是独立 db，新增表后需逐个补建，否则老分仓库会缺表
    for w in get_warehouses():
        ensure_schema(w["key"])
    # 4) 自动备份交给后台循环：启动完成后约 AUTO_BACKUP_START_DELAY 秒跑首轮，此后按间隔执行。
    #    不再在 lifespan 里同步跑首轮——原来会把「Application startup complete」拖慢 ~10 秒，
    #    还会和启动初始化、首屏请求挤在同一时段。
    task = asyncio.create_task(auto_backup_loop())
    # 5) 自动出库（聚水潭）定时调度：守护线程，每 20 秒检查一次到点未执行的分仓
    try:
        from .jst.runner import start_scheduler

        start_scheduler()
        print("[自动出库] 定时调度已启动（每 20 秒检查一次到点的分仓）")
    except Exception as e:  # noqa: BLE001 - 调度起不来不该阻止服务启动
        print("[自动出库] 定时调度启动失败:", e)
    # 6) 京东 POP 店订单定时导入（京麦模块）：与聚水潭调度并列，互不影响
    try:
        from .pop.runner import start_scheduler as start_pop_scheduler

        start_pop_scheduler()
        print("[京麦POP] 定时导入调度已启动（每 20 秒检查一次到点的分仓）")
    except Exception as e:  # noqa: BLE001
        print("[京麦POP] 定时导入调度启动失败:", e)
    # 7) 后台双通道任务队列（doc 单据写入串行 + sync 外部同步/重跑串行）
    try:
        start_task_queue_workers()
        print("[队列中心] 双通道后台任务队列已启动（doc / sync）")
    except Exception as e:  # noqa: BLE001
        print("[队列中心] 启动失败:", e)
    # 8) 对外成本表日粒度独立快照库：后台线程启动首轮全量/增量同步，接口直接按日表聚合，
    #    不再在请求链路里跑全量出库报表（2026-12-21 重算拖垮全站事故的根治方案）。
    try:
        open_api.start_snapshot_sync()
    except Exception as e:  # noqa: BLE001
        print("[对外快照] 同步线程启动失败:", e)
    # 9) 财务日粒度独立快照库（op_day / basis_day / cash_day）：
    #    消除打开「财务报表」与「经营总览」时的多仓重复全表扫描，写后按分仓脏标记秒级同步。
    try:
        from .finance import snapshot as finance_snapshot

        finance_snapshot.start_snapshot_sync()
    except Exception as e:  # noqa: BLE001
        print("[财务快照] 同步线程启动失败:", e)
    try:
        yield
    finally:
        try:
            from .finance import snapshot as finance_snapshot

            finance_snapshot.stop_snapshot_sync()
        except Exception:
            pass
        stop_task_queue_workers()
        task.cancel()


app = FastAPI(title="企业台账系统", lifespan=lifespan)


@app.exception_handler(StarletteHTTPException)
async def swallow_method_not_allowed(request, exc):
    """路径存在但方法不对时，Starlette 默认返回 405 并在 Allow 头里写出可用方法——
    等于替扫描器确认「这条路径是真的」。统一降为 404、不回显 Allow，
    让猜中的路径和不存在的路径从外面看起来一模一样。业务代码自己抛的状态码原样保留。"""
    if exc.status_code == 405:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.middleware("http")
async def normalize_api_route(request, call_next):
    if API_ROUTE != "/api" and request.scope["path"].startswith(API_ROUTE + "/"):
        request.scope["path"] = "/api" + request.scope["path"][len(API_ROUTE):]
    return await call_next(request)


class AccessLogMiddleware:
    """网站活动日志（keyadmin「网站日志」页）。

    纯 ASGI 中间件：只包装 send 拿状态码，不缓冲/不读取响应体，因此对 SSE 流式输出
    （AI 智能录入）与文件下载零干扰。记录动作仅为一次入队，落盘由后台线程批量完成。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        # 只记业务 API：静态文件由 nginx 托管；维护状态轮询太频繁，不计入
        if not should_record(path, API_ROUTE):
            await self.app(scope, receive, send)
            return
        from starlette.requests import Request as _Request

        started = time.perf_counter()
        status = 500

        async def send_wrapper(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            try:
                record_request(
                    _Request(scope), path, status, int((time.perf_counter() - started) * 1000)
                )
            except Exception:  # 记日志绝不拖垮业务请求
                pass


# 不配置 CORS：桌面端 / 移动端 PWA / Capacitor 都是同源访问（nginx 同域反代），
# 对外只读接口是服务端到服务端调用，均不需要跨域。此前 allow_origins=["*"] 会让任意站点
# 在浏览器里直接调用本服务，属于不必要的暴露面。
# gzip 压缩：移动端/公网体积大的 JSON 响应显著减小传输量（桌面内网提升有限，弱网收益大）
app.add_middleware(GZipMiddleware, minimum_size=500)
# 上传文件（票据/附件）必须先登录：文件名可枚举性弱，但链接泄露即可读取
app.add_middleware(UploadAuthMiddleware)
# 写请求幂等防重（需在 WarehouseScopeMiddleware 内侧，才能读取当前会话分仓）
app.add_middleware(IdempotencyMiddleware)
# 分仓随登录会话（请求级），必须早于业务路由生效
app.add_middleware(WarehouseScopeMiddleware)
# 访问日志放在最外层：统计端到端耗时，且不改动响应体
app.add_middleware(AccessLogMiddleware)

app.include_router(auth.router)
app.include_router(products.router)
app.include_router(product_data.router)
app.include_router(inbound.router)
app.include_router(outbound.router)
app.include_router(inventory.router)
app.include_router(jst_auto.router)  # 自动出库设置（聚水潭销售出库单定时导出并导入）
app.include_router(pop_auto.router)  # 自动出库设置 → 京麦模块（京东 POP 店订单定时导入并出库）
app.include_router(others.router)
app.include_router(payables.router)   # 待付款账单（入库/入仓/出库/其他收支/手动记账 汇总）
app.include_router(pack_rules.router)
app.include_router(deductions.router)
app.include_router(express.router)
app.include_router(report.router)
app.include_router(finance_insights.router)  # 企业经营总览、财务体检、应收应付账龄、月度趋势、标准多 Sheet Excel 导出
app.include_router(adprofit.router)      # 广告利润（报表口径 + 挂载服务 CPS/京准通花费）
app.include_router(imports.router)
app.include_router(brush_out.router)   # 刷单出库（放单仓刷单；推错仓时先回冲原出库单）
app.include_router(backup.router)
app.include_router(ai.router)
app.include_router(reconcile.router)   # 代发账单核对：上传供应商单据（图片/Excel）与代发成本比对
app.include_router(uploads.router)
app.include_router(fresh.router)
app.include_router(warehouse_in.router)
app.include_router(warehouses.router)
app.include_router(maintenance.router)   # 维护状态（免登录）：前端滚动公告 / 整屏维护页
app.include_router(open_api.router)      # 对外只读成本表（Header Token 鉴权，非登录会话）：京东投放工具按 SKU 取单件成本
app.include_router(wechat_ingest.router)     # 微信群消息自动接收 + AI 入库/财务记账待办
app.include_router(ledger.router)            # 中央轻量管理账（6 性质台账 + 跨期摊销 + 历史迁移）
app.include_router(express_reconcile.router) # 京东快递月结按 SKU 回冲 + 盘点损益月度结转
app.include_router(ad_local.router)          # 本地化广告花费日表 + 店铺分仓映射 + jdfenxi 同步
app.include_router(todos.router)             # 通用系统/财务/库存待办中心
app.include_router(task_queue.router)        # 双通道后台任务队列中心

# AI 票据图片上传目录：记录备注可引用 /uploads/xxx.jpg 预览
UPLOAD_DIR = Path(__file__).resolve().parent.parent / "data" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount(UPLOAD_ROUTE, StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")

# 前后端分离：默认不托管前端静态文件（由 nginx / web/serve.py 提供）
if SERVE_STATIC:
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
