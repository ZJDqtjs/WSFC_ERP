# 企业台账系统（WSFC_ERP）

库存 + 财务一体化的台账系统（FastAPI + SQLite），含桌面 Web 端、移动端 PWA、Capacitor Android 套壳，
以及 Flutter 原生客户端（Windows 桌面 / Android / iOS）。Windows 与 Android 客户端通过 GitHub Releases 分发。

**开源协议：[MIT](LICENSE)** — 商用、修改、分发均可，唯需保留版权与许可声明。

| 端 | 技术栈 | 入口 |
| --- | --- | --- |
| 桌面 Web | 原生 JS + CSS（无构建步骤） | `web/static/index.html` |
| 移动端 PWA | Vue 3 + Vant 4 + Vite | `mobile/` |
| Android 套壳 | Capacitor 8（远程加载 PWA） | `capacitor/` |
| Flutter 客户端 | Flutter 3.41+ / Dart 3（Windows + Android + iOS） | `flutter/wsfc_erp_app/` |
| 后端 API | FastAPI + SQLAlchemy + SQLite | `backend/` |

---

## 功能总览

桌面端 16 个模块，移动端 PWA 与 Flutter 客户端已对齐核心功能。

| 模块 | 说明 |
| --- | --- |
| 工作台 | 经营概览、全部功能宫格、待办汇总、统计区间偏好（默认昨天） |
| 待办中心 | 聚合 AI 本地队列、聚水潭自动出库、京麦 POP 待办 |
| 库存管理 | 分仓库存查询、库存转移（商品随库存一起迁移到其它仓） |
| 入库 | 采购入库、AI 智能录入（流式）、采购退货（按约定单价退次货给供应商） |
| 出库 / 销售 | 销售出库、退货退款、刷单出库（拆单按仓拆分）、跨仓推送 |
| 入仓 | 第三方仓储入库、运费账单重算 |
| 鲜货现采 | 鲜货订单预演算、鲜货入库 |
| 商品资料 | 两级商品模型（库存大类 / 订单小类）、单位换算、箱规、SKU 成本 |
| 一单多货 | 出库关联结算（BOM）：纸箱 / 包材关联 + 人工打包费，多套扣减方案 |
| 扣点规则 | 按订单金额比例扣点，参与利润核算 |
| 快递费 | 快递费录入与统计 |
| 财务报表 | 先进先出(FIFO)成本、毛利/净利、财务流水、报表汇总 |
| 广告利润 | 报表口径 + 挂载 CPS / 京准通花费 |
| 其他收支 | 手工记账的其它收支项 |
| 待付款账单 | 入库 / 入仓 / 出库 / 其它收支 / 手动记账 汇总 |
| 设置 | 分仓管理、模块显示、备份、自动出库规则、数据维护 |

**自动化集成**：聚水潭（JST）销售出库单定时导出导入 + 自动建单；京麦（京东 POP 店）订单定时导入并跨仓出库；
AI（LLM）票据识别录入；京东 / 淘系账单导入核算。

---

## 目录结构

```
WSFC_ERP/                # 项目根（本地开发 = Linux 部署单元）
├── backend/             # 后端（FastAPI API + 私钥管理后台 + 维护脚本）
│   ├── app/             #   FastAPI 应用包：auth / config / database / keys / login_guard
│   │                    #   models / services / product_master / initdb + routers/（26 个路由模块）
│   │   ├── jst/         #   聚水潭集成：client / exporter / login / runner（定时调度）/ settings
│   │   └── pop/         #   京麦（京东 POP）集成：client / runner（定时调度）/ settings
│   ├── keyadmin/        #   私钥管理后台（独立进程，默认 8001 端口）
│   ├── data/            #   SQLite erp.db、上传 data/uploads、自动备份 data/backups（不入库）
│   ├── json/            #   商品资料 / 规则 JSON（不入库，由本机业务数据生成）
│   ├── docs/            #   批量导入模板（入库 / 出库 / 商品）
│   ├── tests/           #   Pytest（聚水潭出库单解析、自动出库设置）
│   ├── run.py           #   后端 API 启动脚本（默认 8000 端口）
│   ├── keyadmin.py      #   私钥后台启动脚本（默认 8001 端口）
│   └── *.py             #   维护脚本：rebuild_products / sync_product_data / sync_categories / seed_pack_rules 等
├── web/                 # 桌面 Web 端（纯静态前端 + 本地预览服务器）
│   ├── serve.py         #   本地预览：托管 web/static，并反代 /api、/uploads 到后端
│   └── static/          #   index.html / style.css / ui-shell.js / brand-icon.png / sku-costs-test.html
├── mobile/              # 移动端 PWA（Vue3 + Vant4 + Vite，构建产物 mobile/dist 已入库）
├── capacitor/           # Android 套壳（远程加载已部署的 /mobile/ PWA）
│   ├── capacitor.config.template.json #   入库模板（server.url 为占位地址）
│   └── capacitor.config.local.json    #   本机私有真实地址（已 gitignore，需自建）
├── flutter/wsfc_erp_app/ # Flutter 客户端（桌面 Fluent 壳 + 移动玻璃壳，共用一套 API 层）
├── deploy/              # 部署：deploy.sh / service.sh / nginx.conf / erp.service（+ Windows 侧 deploy.bat、win_stop.ps1）
├── scripts/             # 独立脚本：备份推送 backup_push.py / backup_receiver.py、月度商品发货统计、箱子及薪水支出统计
├── docs/                # API.md（后端接口文档）、聚水潭出库导入流程图（SVG）
├── config.json          # 根路由/端口集中配置（路由前后端共用，勿随意改）
├── product_rules.json   # 非敏感默认配置：单位 / 箱规 / 类别 / LLM 参数 / 关联规则
├── config.local.json    # 本机私有配置（LLM api_key、初始账号口令、对外接口令牌）：已 gitignore，每台机器各存一份
└── dev.py               # 本地一键开发：后端 + 桌面 Web 前端
```

> `backend/data/`、`backend/json/`、`go/`、`config.local.json` 等运行时数据与本机私有文件均已 gitignore，
> 详见 `.gitignore` 中的分组注释。

---

## 快速开始

```bash
git clone https://github.com/ZJDqtjs/WSFC_ERP.git
cd WSFC_ERP

# 1) 准备本机私有配置（必做，否则无初始账号、AI 录入不可用）
cp config.local.json.example config.local.json   # 或直接手写，见下一节

# 2) 安装后端依赖
cd backend && uv sync && cd ..

# 3) 一键启动（后端 :8000 + 桌面前端 :80）
uv run python dev.py
```

---

## 端口与路由

- **网页（前端）默认端口 80**：本地用 `web/serve.py`，Linux 用 nginx 监听 80。
- **后端 API 端口 8000**（仅本机/内网）：`cd backend && uv run python run.py`，Linux 由 systemd 托管于 127.0.0.1:8000。
- **私钥管理后台端口 8001**：`cd backend && uv run python keyadmin.py`。
- 根目录 `config.json` 集中管理绑定地址、端口以及 `/api`、`/uploads`、`/mobile` 前缀。
- 后端共 **26 个路由模块 / 143 条路径 / 169 个接口操作**（以 `app.openapi()` 实际生成结果为准）。

---

## 配置文件（product_rules.json + config.local.json）

配置分两层，后者按**深合并**覆盖前者（只写要覆盖的字段即可，dict 递归合并、列表整体替换）：

| 文件 | 是否入库 | 内容 |
| --- | --- | --- |
| `product_rules.json` | 是 | 单位换算、箱规、类别、LLM 的 `base_url` / `model`、编码关联等**非敏感**默认配置 |
| `config.local.json` | 否（已 gitignore） | **本机私有**：`llm.api_key`、`accounts`（初始账号与口令）、`open_api.token` 等敏感项 |

```json
{
  "llm": { "api_key": "在这里填你的密钥" },
  "accounts": [
    { "username": "admin1", "password": "改成强口令", "name": "管理员", "role": "admin" }
  ],
  "open_api": { "token": "给外部工具用的只读令牌" }
}
```

- 加载逻辑见 `backend/app/config.py`；也支持环境变量覆盖：`ERP_LLM_API_KEY` / `ERP_LLM_BASE_URL` / `ERP_LLM_MODEL`。
- `accounts` 的口令在每次启动时与数据库比对并**强制同步**，因此改完 `config.local.json` 重启即完成管理员改密。
- **新机器/新服务器克隆后必须自建 `config.local.json`**，否则 AI 录入不可用、也不会创建任何初始账号。

### 对外只读接口（open_api）

`GET /api/open/sku-costs` 给外部投放工具按 SKU 取单件成本、单件毛利与所选时间段毛利（支持 `sku` 指定单个/多个 SKU，`date_from`/`date_to` 指定区间），鉴权用请求头 `X-Api-Token`（兼容 `Authorization: Bearer`）。数据来自独立的日粒度快照库 `backend/data/openapi_snapshot.db`（后台每 60 秒按业务库变更增量同步；`refresh=1` 强制重建所选区间；快照未就绪时自动回退实时计算）。

- 令牌读 `config.local.json` 的 `open_api.token`；**未配置时接口返回 503**（不会无鉴权裸奔）。
- 令牌缺失或错误返回 401，连续错误会按 IP 逐步锁定（429）。
- 联调测试页：部署后访问 `/sku-costs-test.html`。

### 客户端后端地址（不入库）

客户端不允许把服务器地址写死在代码里，统一在构建期注入：

| 端 | 私有文件（已 gitignore） | 入库模板 |
| --- | --- | --- |
| Flutter | `flutter/wsfc_erp_app/dart_defines.local.json`（`{"API_BASE_URL": "http://<服务器地址>"}`） | `dart_defines.template.json` |
| Capacitor | `capacitor/capacitor.config.local.json`（`{"server":{"url":"http://<服务器地址>/mobile/"}}`） | `capacitor.config.template.json` |

Capacitor CLI 只读 `capacitor/capacitor.config.json`，该文件由脚本从模板 + 本机私有配置合成（同样已 gitignore）：

```bash
cd capacitor && npm install
npm run sync          # 先合成配置再 cap sync；copy / open:android 同理
```

---

## 本地开发（前后端分离）

**方式一：一键启动（推荐）**，在项目根目录执行：

```bash
uv run python dev.py      # 后端 :8000  +  桌面前端 :80（Windows 非管理员改 8001 并提示）
```

**方式二：分开启动**

```bash
cd backend && uv run python run.py        # 终端 1：后端 API -> 127.0.0.1:8000
cd web     && uv run python serve.py      # 终端 2：桌面前端 -> localhost:80
```

自定义端口：`API_PORT=9000`、`WEB_PORT=8001`、`API_TARGET=http://127.0.0.1:9000` 均为环境变量。
后端 Python 版本见 `backend/.python-version`（3.12），依赖见 `backend/requirements.txt` / `pyproject.toml`。

**移动端 PWA**（在 mobile 目录，需 Node.js ≥ 18）：

```bash
cd mobile
npm install                 # 首次；国内建议 npm install --registry=https://registry.npmmirror.com
npm run dev                 # 开发：http://localhost:5173（已代理 /api 到 8000）
npm run build               # 生产构建 → mobile/dist（构建前会自动生成图标）
```

**Flutter 客户端**：见「客户端构建」。

---

## Linux 部署（nginx 反代 80）

前置：代码与移动端构建产物已同步到服务器部署目录（下称 `$APP_DIR`），服务器装有 Python3/nginx。
`deploy/deploy.sh` 内部使用 `sudo`，请以 **root 或具备免密 sudo 的账号**执行：

```bash
bash "$APP_DIR/deploy/deploy.sh"
```

脚本会依次：停旧服务 → 装 nginx/python 依赖 → 在 `backend/` 下建 venv 并安装 `requirements.txt`
→ 修正目录属主 → 把 `web/static`、`mobile/dist` 同步到 `/var/www/erp`（并给 `app.js`/`style.css` 追加部署时间戳）
→ 写入 nginx 站点 → 安装并重启 systemd 服务 `erp`。

> `mobile/dist` 已随仓库入库；若改动了 `mobile/` 源码，请本地 `npm --prefix mobile run build` 后再提交。
> 部署脚本第 0 步会检查 `backend/data` 是否被 git 跟踪，防止 `checkout` / 回滚覆盖线上数据库。

部署后架构：

```
浏览器 --:80--> nginx (Ubuntu)
                ├── /        → /var/www/erp（来自 WSFC_ERP/web/static）
                ├── /mobile/ → /var/www/erp/mobile（PWA 构建产物）
                └── /api、/uploads → 127.0.0.1:8000（FastAPI systemd 服务 erp，WorkingDirectory=backend）
```

服务管理请见 `deploy/service.sh`（start|stop|restart|status）。Windows 侧另有 `deploy/deploy.bat` 与 `deploy/win_stop.ps1`。

---

## 客户端发布（GitHub Releases）

Flutter 客户端的正式包走 [GitHub Releases](https://github.com/ZJDqtjs/WSFC_ERP/releases) 分发，版本标签与 `pubspec.yaml` 的 `version` 对应（当前最新 `v1.1.0`）。

| 资产 | 说明 |
| --- | --- |
| `wsfc_erp-windows-v1.1.0.zip` | 免安装便携包，解压后运行 `wsfc_erp.exe`；需系统装有 VC++ 2015-2022 运行库 |
| `app-release.apk` | Android `arm64-v8a`，versionName / versionCode 同 `pubspec.yaml` |

应用身份：Dart 包名 `wsfc_erp`，Android `applicationId` / iOS Bundle ID 均为 `com.wsfc.erp`，显示名 `WSFC_ERP`。

> Android 包名已由历史的 `com.example.statistics_erp_app` 变更为 `com.wsfc.erp`，两者不能覆盖升级，安装前请先卸载旧版；
> 当前 release 使用 debug 签名（`android/app/build.gradle` 里 `signingConfig = signingConfigs.debug`），如需正式签名请自行配置 keystore。
> iOS 产物需在 macOS 上打包，暂不随 Release 提供。

---

## 客户端构建（Flutter）

要求 **Flutter 3.41+**（实测 3.47.7；更低版本会因为 `solar_icons 0.2.0` 的 SDK 约束导致 `pub get` 失败），Dart 3。

```powershell
cd flutter\wsfc_erp_app
flutter pub get
flutter analyze

# 打包（务必带 dart-define，否则会落到兜底的 127.0.0.1）
flutter build windows --release --dart-define-from-file=dart_defines.local.json
flutter build apk --release --target-platform android-arm64 --dart-define-from-file=dart_defines.local.json
```

产物位置：`build/windows/x64/runner/Release/wsfc_erp.exe`、`build/app/outputs/flutter-apk/app-release.apk`。
统一图标可用 `dart run tool/gen_icons.dart` 重新生成三端图标。

---

## 账号系统

登录方式是 **Ed25519 私钥文件**，不是密码：前端选私钥文件 → 后端由私钥推导公钥、比对库中保存的
`users.fingerprint`（SHA256）。因此**用户名必须与私钥一一对应**，用户名写错、或用别人的私钥，都会返回
`401 用户名或私钥不匹配`。

- 账号与私钥的对应关系可用分仓库 `backend/data/*.db` 的 `users` 表查看：
  `username / name / role / fingerprint / is_active`。
- ⚠️ **`admin1` 是历史遗留账号，`fingerprint` 为 NULL，无法用私钥登录**（旧密码登录已废弃）。
  日常使用请走私钥管理工具分发的账号；账号名单由管理员在后台维护，不在文档里列出。
- `accounts`（建议写在 `config.local.json`，见「配置文件」）每次启动都会同步口令与姓名/角色，但**不会给已有账号补发私钥**。
- 私钥管理后台：`cd backend && uv run python keyadmin.py`（端口 8001）——用它生成/重发私钥，
  生成的私钥文件只在当时一次性下载，请妥善保管。进后台需输入「管理员账号 + 密码」：账号口令取自
  `config.local.json` 的 `accounts`（`role` 必须为 `admin`），同时兼容库里已有口令的管理员账号。
  启动时建议显式绑本机：`KEYADMIN_HOST=127.0.0.1`。
- **登录失败分级锁定**（主系统 Web 端 / 移动端 PWA / 私钥管理工具共用同一套，规则见 `backend/app/login_guard.py`）：
  每个账号累计失败 **3 次等 1 分钟 → 再 3 次等 3 分钟 → 再 3 次等 5 分钟 → 再 3 次等 1 小时 → 再 3 次等 24 小时**，
  之后每再失败 3 次继续等 24 小时；**登录成功立即清零**，回到起始状态。锁定期内即使凭证正确也一律拒绝（返回 429）。
  状态落在 `backend/data/login_locks.json`（已 gitignore），重启服务不会清零；管理员可在私钥管理工具的
  「登录管理」面板里查看锁定状态并手动解锁（含主系统被锁的账号）。
- 换分仓 / 新建分仓后旧 token 立即失效，需要重新登录（登录页会提示"登录状态已失效"）。

---

## 核心设计摘要

- **两级商品模型**：库存商品（大类）与订单商品（小类）解耦，关联 + 倍数控制库存扣减与成本结转。
- **单位换算**：基础单位 + 换算系数，入库按采购单位、出库按销售单位自动折算。
- **出库关联结算（BOM）**：商品可配置关联结算清单（纸箱/包材）+ 人工打包费，出库自动结算；支持多套扣减方案，出库按「最近采购入库」自动选一套。
- **财务核算（自动）**：先进先出(FIFO)成本、出库结转成本、毛利/净利、报表与财务流水。
- **分仓隔离**：每个分仓是独立的 SQLite 库；当前分仓随**登录会话**走（请求级上下文），一人切仓不会把其他人踢下线。
- **安全基线**：上传文件需登录态才能读取；405 统一降级为 404 不回显 Allow；路径与方法不对时对外表现一致；接口不开放跨域。
- **自动出库**：聚水潭 / 京麦各自独立的定时调度（守护线程，20 秒轮询），互不影响；排队等待、写库占用自动重试，避免整轮丢单。

- **批量操作 / 批量导入 / 商品重建 / 聚水潭出库单自动结算** 等能力沿用沉淀逻辑，见 `docs/API.md`。

---

## Go 移植版后端（实验分支，未入库）

仓库另有一份 **Go 原生后端**，是 `backend/` 的逐接口移植（覆盖全部 169 个接口操作，与 Python 共用同一份数据目录和配置）。
它属于平替关系（同一分仓一次只启用一个，SQLite 单写），目前**仅存在于分支 `feature-go` 与本机工作目录，未合入 `main`，也不随本仓库分发**。
详见分支上的 `go/README.md`。

---

## 开源协议

本项目采用 [MIT](LICENSE) 协议。

```
MIT License

Copyright (c) 2026 ZJDqtjs

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

自建部署时请遵守：保留 `LICENSE` 与版权声明；**不要提交自己的 `config.local.json`**（含密钥与账号口令）。
