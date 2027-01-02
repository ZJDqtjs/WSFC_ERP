/* =============== 报表 =============== */
/* 报表两级视图：全仓总览（所有分仓合计）/ 单仓总览（默认当前分仓，可切换查看其他分仓） */
/* =============== 报表口径：排除其他收支（默认开启） ===============
   开启后财务报表不计入「其他收支」（经营分析 → 其他收支）的款项，只看商品售卖利润。
   偏好存在本机，web 端与 PWA 端共用同一个 localStorage key。 */
const EXCLUDE_OTHER_KEY = "erp_exclude_other_expense";
let EXCLUDE_OTHER = localStorage.getItem(EXCLUDE_OTHER_KEY) !== "0";   // 无记录时默认开启

/** 报表请求附加的口径参数（后端默认值同为「排除」，这里仍显式声明，避免依赖默认值） */
const excludeOtherQs = () => (EXCLUDE_OTHER ? "&exclude_other=1" : "&exclude_other=0");

/** 期间费用说明后缀：「广告费充值」是充进京准通的预付款，后端已从期间费用剔出，
 *  广告费只在「广告利润」页按 CPS + 京准通实际消耗扣一次；不写出来的话这里会凭空少一笔。 */
const adPrepayNote = (o) => {
  const v = Number(o && o.ad_prepay_expense) || 0;
  return Math.abs(v) < 0.005 ? "" : ` · 广告费充值 ${fmtMoney(v)} 未计入（广告费见「广告利润」）`;
};

/* =============== 报表统计区间偏好 ===============
   财务报表选过的区间存本次会话，其他收支页打开时直接跟随。
   默认统一为「昨天」：京东账单每天 19:00 才出，当天大部分时间看「今天」都是 0，
   所以打开就落在昨天这一整天；想看别的区间点「今天 / 本月 / 全部」照常。
   只有财务报表写、其他收支读：其他收支页有「全部」（清空区间），
   写回去会把财务报表也拉成无界区间，所以不反向同步。
   存储用 sessionStorage（不是 localStorage）：每个新会话（新标签页 / 关掉重开）都
   从默认「昨天」开始，不会把上次停在本月 / 全部的大区间带进新会话 —— 全仓整月汇总
   要 6 秒左右，新用户一进来不该先干等；同一个会话里切页、刷新仍保留上次选过的区间。
   key 加 v3：让浏览器里旧版存下的区间（可能停在今天 / 很早以前的月份）失效一次。 */
const REPORT_RANGE_KEY = "erp_report_range_v3";
const DATE_STR = /^\d{4}-\d{2}-\d{2}$/;
// 区间改为按会话保存后，清掉旧版留在 localStorage 里的跨会话区间，避免它继续被读到
try { localStorage.removeItem(REPORT_RANGE_KEY); } catch (e) { /* 隐私模式忽略 */ }

function saveReportRange(from, to) {
  if (!from || !to) return;   // 「全部」不写回，保留上一次的有界区间
  try { sessionStorage.setItem(REPORT_RANGE_KEY, JSON.stringify([from, to])); } catch (e) { /* 隐私模式忽略 */ }
}

/** 本次会话存过的报表区间；没存过或格式不对返回 null（调用方回落到各自默认值） */
function savedReportRange() {
  try {
    const v = JSON.parse(sessionStorage.getItem(REPORT_RANGE_KEY) || "null");
    if (Array.isArray(v) && DATE_STR.test(v[0] || "") && DATE_STR.test(v[1] || "") && v[0] <= v[1]) return v;
  } catch (e) { /* 脏数据按未存过处理 */ }
  return null;
}

/** 把本机偏好回显到两份报表页的口径开关（初始化时调用）
 *  财务报表页 excludeOtherChk + 广告利润页 adpExcludeOtherChk 必须同时回显，
 *  否则开关画的是 HTML 默认值、请求发的是 localStorage 里的真实值 —— 显示与生效不一致。 */
function syncExcludeOtherHint() {
  ["excludeOtherChk", "adpExcludeOtherChk"].forEach((id) => {
    const chk = $(id);
    if (chk) chk.checked = EXCLUDE_OTHER;
  });
}

/** 报表页口径开关：切换后持久化，并立即按新口径重算 */
function toggleExcludeOther(chk) {
  EXCLUDE_OTHER = !!chk.checked;
  localStorage.setItem(EXCLUDE_OTHER_KEY, EXCLUDE_OTHER ? "1" : "0");
  syncExcludeOtherHint();
  toast(EXCLUDE_OTHER ? "已排除其他收支：只看商品售卖利润" : "已计入其他收支：含全部期间费用");
  loadReport();
}

let REP_SCOPE = "all";   // all 全仓总览 / one 单仓总览
let REP_WH = "";         // 单仓总览查看的分仓 key；"" = 当前分仓
let repWhLoaded = false;

/** 填充「查看分仓」下拉（默认选中当前分仓） */
async function repEnsureWhOptions() {
  if (repWhLoaded) return;
  const sel = $("repWhSel");
  if (!sel) return;
  try {
    const d = await repFetch("/api/warehouses", 8000);
    const list = d.warehouses || [];
    REP_WH = REP_WH || d.current || "";
    sel.innerHTML = list.map((w) =>
      `<option value="${esc(w.key)}"${w.key === REP_WH ? " selected" : ""}>${esc(w.name)}${w.is_current ? "（当前分仓）" : ""}</option>`
    ).join("");
    repWhLoaded = true;
  } catch (e) { /* 拿不到分仓列表时按"当前分仓"看，不影响报表 */ }
}

/** 顶层切换：全仓总览 / 单仓总览
 *  六个分区 tab（利润表/现金流量表/余额表/支出/商品/流水）两种视角都用：数据源由请求的 wh 决定
 *  （全仓 = wh=all，后端把各分仓独立账套的结果合并）。 */
function repScope(btn) {
  btn.closest(".seg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  REP_SCOPE = btn.dataset.scope === "all" ? "all" : "one";
  applyRepScopeUi();
  loadReport();
}
function applyRepScopeUi() {
  const all = REP_SCOPE === "all";
  $("repWhBar").style.display = all ? "none" : "";       // 全仓总览不需要选分仓
  $("rep-panel-all").style.display = all ? "" : "none";  // 各分仓明细表只在全仓总览的「汇总」里出现
  $("repAllStats").style.display = "none";               // 全仓统计卡统一用「汇总」里的 repStats（带「全仓」前缀），避免两套重复
}

function repWhChange() {
  REP_WH = $("repWhSel").value || "";
  loadReport();
}

/** 从全仓总览点某分仓 → 回到单仓总览看它的明细 */
function repViewWarehouse(key) {
  REP_WH = key || "";
  const sel = $("repWhSel");
  if (sel) sel.value = REP_WH;
  const btn = document.querySelector('#repScopeSeg .seg-item[data-scope="one"]');
  if (btn) repScope(btn);
  else loadReport();
}

/** 统一渲染分仓完整性与接口级告警（meta.completeness + meta.warnings） */
function repRenderMetaAlert(elId, meta, extraErrors = []) {
  const el = $(elId);
  if (!el) return;
  const msgs = [];
  let isIncomplete = false;
  const comp = meta && meta.completeness;
  if (comp && comp.is_complete === false) {
    isIncomplete = true;
    const failedNames = (comp.failed_warehouses || []).map((w) => {
      if (typeof w === "string") return w;
      const nm = (w && (w.name || w.warehouse_name || w.key || w.warehouse_key)) || "未知分仓";
      return w && w.error ? `${nm}（${w.error}）` : nm;
    }).filter(Boolean);
    msgs.push(`分仓数据不完整：预期 ${comp.expected_warehouses ?? "?"} 个分仓，实际读取 ${comp.loaded_warehouses ?? "?"} 个`
      + (failedNames.length ? `；失败分仓：${failedNames.join("、")}` : ""));
  }
  if (extraErrors && extraErrors.length) {
    isIncomplete = true;
    msgs.push(...extraErrors);
  }
  const warns = (meta && Array.isArray(meta.warnings)) ? meta.warnings : [];
  warns.forEach((w) => {
    const m = typeof w === "string" ? w : (w && (w.message || w.title || w.detail));
    if (m) msgs.push(m);
  });
  if (!msgs.length) {
    el.style.display = "none";
    el.textContent = "";
    return;
  }
  el.className = isIncomplete ? "alert danger" : "alert warn";
  el.style.display = "block";
  el.textContent = (isIncomplete ? "⚠ " : "提示：") + msgs.join("；");
}

let REP_ALL_WH_SEQ = 0;

/** 全仓总览：各分仓收入 / 支出 / 利润 */
async function loadAllWarehouses(from, to, parentSeq) {
  const t = $("repAllTable");
  const seq = ++REP_ALL_WH_SEQ;
  try {
    const d = await api(`/api/report/all-warehouses?date_from=${from || ""}&date_to=${to || ""}${excludeOtherQs()}`);
    if (seq !== REP_ALL_WH_SEQ || (parentSeq != null && parentSeq !== REP_REQ_SEQ)) return;
    const items = d.items || [];
    const tot = d.total || {};
    const rate = (v, base) => (base ? ((v / base) * 100).toFixed(1) + "%" : "—");
    $("repAllStats").innerHTML = `
      <div class="stat blue"><div class="label">全仓销售收入</div><div class="value">${fmtMoney(tot.revenue)}</div><div class="sub">${tot.orders || 0} 单${tot.warehouse_ins ? ` · 入仓 ${tot.warehouse_ins} 条` : ""} · ${tot.warehouse_count || 0} 个分仓</div></div>
      <div class="stat amber"><div class="label">全仓结转成本</div><div class="value">${fmtMoney(tot.cogs)}</div><div class="sub">全仓毛利 ${fmtMoney(tot.gross)}（${rate(tot.gross, tot.revenue)}）</div></div>
      <div class="stat red"><div class="label">全仓支出</div><div class="value">${fmtMoney(tot.total_expense)}</div><div class="sub">采购 ${fmtMoney(tot.purchase)} ＋ 期间费用 ${fmtMoney(tot.expense)}</div></div>
      <div class="stat ${(tot.net_profit || 0) >= 0 ? "green" : "red"}"><div class="label">全仓净利润</div><div class="value">${fmtMoney(tot.net_profit)}</div><div class="sub">净利率 ${rate(tot.net_profit, tot.revenue)}</div></div>
      <div class="stat"><div class="label">全仓库存总值</div><div class="value">${fmtMoney(tot.stock_value)}</div><div class="sub">本期进货 ${fmtMoney(tot.purchase)}</div></div>`;
    const pend = tot.pending || {};
    $("repAllHint").textContent = `共 ${items.length} 个分仓 · 每个分仓独立账套，只统计「已付款」单据`
      + ((pend.payables_amount || pend.receivables_amount)
        ? `；另有 ${pend.payables_count || 0} 笔待付款 ${fmtMoney(pend.payables_amount)} / ${pend.receivables_count || 0} 笔待收款 ${fmtMoney(pend.receivables_amount)} 未计入`
        : "");
    const bad = items.filter((x) => x.error);
    repRenderMetaAlert("repAllWarn", d.meta, bad.map((x) => `${x.name}：${x.error}`));
    const rows = items.filter((x) => !x.error);
    const totalRow = `<tr>
      <td><b>全仓合计</b></td>
      <td class="num mono"><b>${fmtMoney(tot.revenue)}</b>${tot.warehouse_in_revenue ? `<div class="muted" style="font-size:11px;">含入仓 ${fmtMoney(tot.warehouse_in_revenue)}</div>` : ""}</td>
      <td class="num mono"><b>${fmtMoney(tot.cogs)}</b>${tot.warehouse_in_cogs ? `<div class="muted" style="font-size:11px;">含入仓 ${fmtMoney(tot.warehouse_in_cogs)}</div>` : ""}</td>
      <td class="num mono"><b>${fmtMoney(tot.gross)}</b></td>
      <td class="num mono">${rate(tot.gross, tot.revenue)}</td>
      <td class="num mono"><b>${fmtMoney(tot.expense)}</b></td>
      <td class="num mono"><b>${fmtMoney(tot.purchase)}</b></td>
      <td class="num mono" style="color:${(tot.net_profit || 0) >= 0 ? "var(--green)" : "var(--red)"}"><b>${fmtMoney(tot.net_profit)}</b></td>
      <td class="num mono">${tot.orders || 0}</td>
      <td class="num mono">${fmtMoney(tot.stock_value)}</td>
      <td></td></tr>`;
    t.innerHTML = `<thead><tr>
        <th>分仓</th>
        <th class="num">销售收入</th><th class="num">结转成本</th><th class="num">毛利</th><th class="num">毛利率</th>
        <th class="num">期间费用</th><th class="num">本期进货</th><th class="num">净利润</th>
        <th class="num">订单数</th><th class="num">库存总值</th><th></th>
      </tr></thead><tbody>` +
      (rows.length
        ? rows.map((w) => {
          const cur = w.key === d.current;
          const p = w.pending || {};
          const pendTip = (p.payables_amount || p.receivables_amount)
            ? `<div class="muted" style="font-size:11px;">待付款 ${fmtMoney(p.payables_amount)} · 待收款 ${fmtMoney(p.receivables_amount)}（未计入）</div>`
            : "";
          return `<tr${cur ? ' style="background:var(--primary-50,#eff6ff);"' : ""}>
            <td><b>${esc(w.name)}</b>${cur ? ' <span class="badge" style="background:var(--primary,#2563eb);color:#fff;">当前</span>' : ""}${pendTip}</td>
            <td class="num mono">${fmtMoney(w.revenue)}${w.warehouse_in_revenue ? `<div class="muted" style="font-size:11px;">含入仓 ${fmtMoney(w.warehouse_in_revenue)}</div>` : ""}</td>
            <td class="num mono">${fmtMoney(w.cogs)}${w.warehouse_in_cogs ? `<div class="muted" style="font-size:11px;">含入仓 ${fmtMoney(w.warehouse_in_cogs)}</div>` : ""}</td>
            <td class="num mono">${fmtMoney(w.gross)}</td>
            <td class="num mono">${rate(w.gross, w.revenue)}</td>
            <td class="num mono">${fmtMoney(w.expense)}</td>
            <td class="num mono">${fmtMoney(w.purchase)}</td>
            <td class="num mono" style="color:${(w.net_profit || 0) >= 0 ? "var(--green)" : "var(--red)"}"><b>${fmtMoney(w.net_profit)}</b></td>
            <td class="num mono">${w.orders || 0}</td>
            <td class="num mono">${fmtMoney(w.stock_value)}</td>
            <td><button class="btn sm secondary" onclick="repViewWarehouse('${esc(w.key)}')">看单仓明细</button></td></tr>`;
        }).join("")
        : `<tr><td colspan="11" class="empty">暂无分仓数据</td></tr>`) +
      `</tbody>` + (rows.length ? `<tfoot>${totalRow}</tfoot>` : "");
  } catch (e) {
    if (seq !== REP_ALL_WH_SEQ || (parentSeq != null && parentSeq !== REP_REQ_SEQ)) return;
    t.innerHTML = `<tbody><tr><td class="empty">加载失败：${esc(e.message)}</td></tr></tbody>`;
  }
}

function quickRange(kind) {
  if (kind === "yesterday") { $("repDateFrom").value = yesterday(); $("repDateTo").value = yesterday(); }
  else if (kind === "today") { $("repDateFrom").value = today(); $("repDateTo").value = today(); }
  else if (kind === "month") { $("repDateFrom").value = monthStart(); $("repDateTo").value = today(); }
  else if (kind === "lastmonth") {
    const d = new Date();
    const ymd = (x) => `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, "0")}-${String(x.getDate()).padStart(2, "0")}`;
    $("repDateFrom").value = ymd(new Date(d.getFullYear(), d.getMonth() - 1, 1));
    $("repDateTo").value = ymd(new Date(d.getFullYear(), d.getMonth(), 0));
  }
  else { $("repDateFrom").value = ""; $("repDateTo").value = ""; }
  loadReport();
}
let reportInited = false;
/* =============== 报表「财务流水」分区：窗口化渲染 ===============
   流水行数跟出库单一样多（每张出库单自动产一条「销售收入」流水），全仓本月实测 4.4 万行。
   以前是 finRows.map(...).join("") 一次性写进 innerHTML —— 4 万行 × 9 列 ≈ 36 万个 DOM 节点，
   主线程一冻就是几十秒，浏览器直接弹「页面无响应」；筛选框每敲一个字还要重来一遍。
   现在排序/筛选仍作用于完整数组，只是分批渲染，且筛选只重渲染、不再打接口。 */
const FIN_PAGE = 300;
// rows = 已从后端加载的流水；limit = 本地渲染窗口；total = 后端总条数（分页拉取）
const FIN = { rows: [], wh: false, limit: FIN_PAGE, total: 0, qs: "", view: "group", type: "all" };

function finSetView(v) {
  FIN.view = v || "group";
  const seg = $("finViewSeg");
  if (seg) seg.querySelectorAll(".seg-item").forEach((b) => b.classList.toggle("active", b.dataset.view === FIN.view));
  FIN.limit = FIN_PAGE;
  renderFinanceTable();
}

function finSetType(t) {
  FIN.type = t || "all";
  const seg = $("finTypeSeg");
  if (seg) seg.querySelectorAll(".seg-item").forEach((b) => b.classList.toggle("active", b.dataset.type === FIN.type));
  FIN.limit = FIN_PAGE;
  renderFinanceTable();
}

function finDrill(kw, type) {
  if ($("repSearch")) $("repSearch").value = kw || "";
  if (type) finSetType(type);
  finSetView("detail");
}

function renderFinanceTable() {
  const ft = $("financeTable");
  if (!ft) return;
  const kws = splitSearchKeywords($("repSearch")?.value);
  let rows = FIN.rows;
  if (FIN.type === "income") rows = rows.filter((f) => f.type === "income");
  else if (FIN.type === "expense") rows = rows.filter((f) => f.type !== "income");
  else if (FIN.type === "manual") rows = rows.filter((f) => f.ref_type === "manual");
  if (kws.length) rows = rows.filter((f) => searchHit(
    [f.category, f.product_name, f.remark, f.operator, f.type, f.warehouse, f.date].join(" "),
    kws,
    [f.category, ...prodCatsOf(f.product_id, f.product_name)]
  ));

  // 顶部收支摘要条
  let incSum = 0, incCnt = 0, expSum = 0, expCnt = 0;
  rows.forEach((f) => {
    const a = Number(f.amount) || 0;
    if (f.type === "income") { incSum += a; incCnt++; }
    else { expSum += a; expCnt++; }
  });
  const netSum = incSum - expSum;
  const moreRemote = Math.max(0, FIN.total - FIN.rows.length);
  const sumBar = $("finSumBar");
  if (sumBar) {
    if (FIN.rows.length || FIN.total) {
      sumBar.style.display = "";
      sumBar.innerHTML =
        `<span>收入 <b style="color:var(--green)">+${fmtMoney(incSum)}</b> <span class="muted">(${fmtNum(incCnt)} 笔)</span></span>`
        + `<span>支出 <b style="color:var(--red)">-${fmtMoney(expSum)}</b> <span class="muted">(${fmtNum(expCnt)} 笔)</span></span>`
        + `<span class="pay-sum-total">净流入 <b style="color:${netSum >= 0 ? "var(--green)" : "var(--red)"}">${netSum >= 0 ? "+" : "-"}${fmtMoney(Math.abs(netSum))}</b></span>`
        + `<span class="grow"></span>`
        + (moreRemote > 0
          ? `<span class="muted">当前基于已加载 ${fmtNum(FIN.rows.length)} / 共 ${fmtNum(FIN.total)} 条</span> <button class="btn sm secondary" onclick="finAll()">加载全部精准汇总</button>`
          : `<span class="muted">共 ${fmtNum(rows.length)} 条</span>`);
    } else {
      sumBar.style.display = "none";
    }
  }

  // ---- 视图 1：分类/商品汇总（默认，消除相同单价流水刷屏） ----
  if (FIN.view === "group") {
    const map = new Map();
    rows.forEach((f) => {
      const k = `${FIN.wh ? (f.warehouse || "") + "|" : ""}${f.type}|${f.category || ""}|${f.product_name || ""}`;
      if (!map.has(k)) {
        map.set(k, {
          warehouse: f.warehouse || "", type: f.type, category: f.category || "—",
          product_name: f.product_name || "—", count: 0, amount: 0,
        });
      }
      const g = map.get(k);
      g.count += 1;
      g.amount += Number(f.amount) || 0;
    });
    const groups = [...map.values()].sort((a, b) => Math.abs(b.amount) - Math.abs(a.amount));
    const cols = FIN.wh ? 8 : 7;
    ft.innerHTML = `<thead><tr>
      ${FIN.wh ? "<th>分仓</th>" : ""}
      <th style="width:72px;">类型</th>
      <th>分类</th>
      <th>商品 / 项目</th>
      <th class="num" style="width:84px;">笔数</th>
      <th class="num">单均金额</th>
      <th class="num">合计金额</th>
      <th style="width:120px;">占比</th>
    </tr></thead><tbody>` +
      groups.map((g) => {
        const isInc = g.type === "income";
        const base = isInc ? (incSum || 1) : (expSum || 1);
        const pct = Math.min(100, Math.abs(g.amount) / Math.abs(base) * 100);
        const avg = g.count ? g.amount / g.count : 0;
        const drillKw = g.product_name !== "—" ? g.product_name : g.category;
        return `<tr class="grp-row" onclick="finDrill('${esc(drillKw)}','${isInc ? "income" : "expense"}')" title="点击查看该项逐笔明细">
          ${FIN.wh ? `<td>${esc(g.warehouse) || "—"}</td>` : ""}
          <td>${isInc ? '<span class="badge income">收入</span>' : '<span class="badge expense">支出</span>'}</td>
          <td>${esc(g.category)}</td>
          <td><b>${esc(g.product_name)}</b></td>
          <td class="num mono">${fmtNum(g.count)} 笔</td>
          <td class="num mono muted">${fmtMoney(avg)}</td>
          <td class="num mono" style="font-weight:600;color:${isInc ? "var(--green)" : "var(--red)"}">${isInc ? "+" : "-"}${fmtMoney(Math.abs(g.amount))}</td>
          <td class="mono"><span class="grp-pct-bar"><i style="width:${Math.max(2, pct).toFixed(1)}%;background:${isInc ? "var(--green)" : "var(--red)"}"></i></span>${pct.toFixed(1)}%</td>
        </tr>`;
      }).join("") + `</tbody>`;
    if (!groups.length) ft.innerHTML = `<tr><td colspan="${cols}" class="empty">本期无财务流水</td></tr>`;
    ft._rows = groups;
    ft._render = renderFinanceTable;
    return;
  }

  // ---- 视图 2：按日汇总 ----
  if (FIN.view === "day") {
    const map = new Map();
    rows.forEach((f) => {
      const d = f.date || "—";
      if (!map.has(d)) map.set(d, { date: d, inc: 0, incN: 0, exp: 0, expN: 0 });
      const g = map.get(d);
      const a = Number(f.amount) || 0;
      if (f.type === "income") { g.inc += a; g.incN++; }
      else { g.exp += a; g.expN++; }
    });
    const days = [...map.values()].sort((a, b) => (a.date < b.date ? 1 : -1));
    ft.innerHTML = `<thead><tr>
      <th>日期</th>
      <th class="num">收入笔数</th>
      <th class="num">当日收入</th>
      <th class="num">支出笔数</th>
      <th class="num">当日支出</th>
      <th class="num">当日净流入</th>
      <th style="width:90px;"></th>
    </tr></thead><tbody>` +
      days.map((d) => {
        const net = d.inc - d.exp;
        return `<tr class="grp-row" onclick="finDrill('${esc(d.date)}','all')">
          <td class="mono"><b>${esc(d.date)}</b></td>
          <td class="num mono muted">${fmtNum(d.incN)}</td>
          <td class="num mono" style="color:var(--green)">+${fmtMoney(d.inc)}</td>
          <td class="num mono muted">${fmtNum(d.expN)}</td>
          <td class="num mono" style="color:var(--red)">-${fmtMoney(d.exp)}</td>
          <td class="num mono" style="font-weight:600;color:${net >= 0 ? "var(--green)" : "var(--red)"}">${net >= 0 ? "+" : "-"}${fmtMoney(Math.abs(net))}</td>
          <td class="right"><button type="button" class="detail-toggle">明细 →</button></td>
        </tr>`;
      }).join("") + `</tbody>`;
    if (!days.length) ft.innerHTML = `<tr><td colspan="7" class="empty">本期无财务流水</td></tr>`;
    ft._rows = days;
    ft._render = renderFinanceTable;
    return;
  }

  // ---- 视图 3：逐笔明细（保留原窗口化渲染） ----
  rows = applyTableSort(ft, rows);
  const cols = FIN.wh ? 9 : 8;
  const shown = rows.slice(0, FIN.limit);
  const moreLocal = Math.max(0, rows.length - shown.length);
  ft.innerHTML = `<thead><tr>
    ${FIN.wh ? "<th>分仓</th>" : ""}
    <th>类型</th>
    <th data-key="category">分类${sortArrow("financeTable", "category")}</th>
    <th data-key="product_name">商品${sortArrow("financeTable", "product_name")}</th>
    <th data-key="amount" class="num">金额${sortArrow("financeTable", "amount")}</th>
    <th data-key="operator">操作员${sortArrow("financeTable", "operator")}</th>
    <th data-key="date">日期${sortArrow("financeTable", "date")}</th>
    <th>备注</th><th></th></tr></thead><tbody>` +
    shown.map((f) => `<tr>
      ${FIN.wh ? `<td>${esc(f.warehouse) || "—"}</td>` : ""}
      <td>${f.type === "income" ? '<span class="badge income">收入</span>' : '<span class="badge expense">支出</span>'}</td>
      <td>${esc(f.category)}</td>
      <td>${esc(f.product_name) || "—"}</td>
      <td class="num mono" style="color:${f.type === "income" ? "var(--green)" : "var(--red)"}">${f.type === "income" ? "+" : "-"}${fmtMoney(f.amount)}</td>
      <td>${esc(f.operator) || "—"}</td><td>${f.date}</td>
      <td class="muted">${esc(f.remark)}</td>
      <td>${f.ref_type === "manual" ? `<button class="btn sm danger" onclick="deleteFinance(${f.id})">删</button>` : ""}</td></tr>`).join("") +
    ((moreLocal > 0 || moreRemote > 0)
      ? `<tr><td colspan="${cols}" class="empty">已显示 ${shown.length} 条（共 ${FIN.total} 条）
        ${moreLocal > 0 ? `<button class="btn sm" onclick="finMore()">再显示 ${Math.min(FIN_PAGE, moreLocal)} 条</button>` : ""}
        ${moreRemote > 0 ? `<button class="btn sm secondary" onclick="finMore(true)">加载更多（已加载 ${FIN.rows.length}/${FIN.total}）</button>` : ""}
        ${moreRemote > 0 ? `<button class="btn sm secondary" onclick="finAll()">加载全部</button>` : ""}</td></tr>`
      : "") + `</tbody>`;
  if (!rows.length) ft.innerHTML = `<tr><td colspan="${cols}" class="empty">本期无财务流水</td></tr>`;
  ft._rows = rows;
  ft._render = async () => {
    FIN.limit = FIN_PAGE;
    if (FIN.total > FIN.rows.length) {
      toast("正在加载全部流水用于排序…");
      try {
        const r = await api(`/api/finance?${FIN.qs}&limit=0`);
        FIN.rows = Array.isArray(r) ? r : (r.rows || FIN.rows);
        FIN.total = FIN.rows.length;
      } catch (e) { toast("加载全部流水失败：" + e.message); }
    }
    renderFinanceTable();
  };
}

/** 再显示一批：本地还有就直接渲染；本地没有了就向后端按 offset 续拉一批。 */
async function finMore(remote) {
  if (remote && FIN.rows.length < FIN.total) {
    try {
      const r = await api(`/api/finance?${FIN.qs}&limit=${FIN_PAGE}&offset=${FIN.rows.length}`);
      FIN.rows = FIN.rows.concat(r.rows || []);
      if (r.total != null) FIN.total = r.total;
      FIN.limit += FIN_PAGE;
      renderFinanceTable();
    } catch (e) { toast("加载更多失败：" + e.message); }
    return;
  }
  FIN.limit += FIN_PAGE;
  renderFinanceTable();
}

/** 一次性加载整月流水：明确提示耗时，避免用户误以为卡死。 */
async function finAll() {
  if (FIN.rows.length >= FIN.total) { FIN.limit = FIN.rows.length; renderFinanceTable(); return; }
  if (!(await uiConfirm(`确认加载全部 ${FIN.total} 条流水？\n数据量较大（约需数秒），期间请勿重复操作。`))) return;
  try {
    const r = await api(`/api/finance?${FIN.qs}&limit=0`);
    FIN.rows = Array.isArray(r) ? r : (r.rows || FIN.rows);
    FIN.total = FIN.rows.length;
    FIN.limit = FIN.rows.length;
    renderFinanceTable();
  } catch (e) { toast("加载失败：" + e.message); }
}

let _finSearchTimer = null;
/** 流水筛选只作用于内存里的 FIN.rows：防抖后重渲染，不再整页重新请求 */
function finSearchInput() {
  clearTimeout(_finSearchTimer);
  _finSearchTimer = setTimeout(() => { FIN.limit = FIN_PAGE; renderFinanceTable(); }, 250);
}

let REP_REQ_SEQ = 0;        // 报表主请求序号：允许随时发起最新查询，自动丢弃过期旧响应
let REP_CASH_REQ_SEQ = 0;   // 现金流量表请求序号保护
let REP_BAL_REQ_SEQ = 0;    // 余额表请求序号保护
let REP_CASH = null;        // 现金流量表缓存（按区间+分仓 key）
let REP_CASH_KEY = "";
let REP_TAB_LOADED = new Set();        // 当前查询上下文已加载过的分区（切换 tab 按需懒加载）
let REP_FULL_SUMMARY_LOADED = false;   // 当前查询上下文是否已加载 full summary（by_product / 费用明细）
let REP_FULL_SUMMARY_PROMISE = null;
let REP_COMPACT_DATA = null;
let REP_CTX_KEY = "";

function repCurrentCtx() {
  const from = $("repDateFrom") ? $("repDateFrom").value : "";
  const to = $("repDateTo") ? $("repDateTo").value : "";
  const all = REP_SCOPE === "all";
  const whQs = all ? "&wh=all" : (REP_WH ? `&wh=${encodeURIComponent(REP_WH)}` : "");
  const key = `${from}|${to}|${whQs}|${excludeOtherQs()}`;
  return { from, to, all, whQs, key };
}

function repActivePanelId() {
  const btn = document.querySelector("#repSeg .seg-item.active[data-panel]");
  return (btn && btn.dataset && btn.dataset.panel) || "rep-panel-profit";
}

function repRenderSummaryHeader(rep, ctx) {
  const { from, to, all } = ctx;
  repRenderMetaAlert("repSummaryMetaWarn", rep && rep.meta);
  const rh = $("repRangeHint");
  if (rh) {
    const caliber = rep.exclude_other_expense
      ? `已排除其他收支 ${fmtMoney(rep.excluded_other_expense)}`
      : `含其他收支 ${fmtMoney(rep.excluded_other_expense)}`;
    rh.textContent = `统计区间 ${from || "最早"} ~ ${to || "最新"}`
      + (all
        ? ` · 全仓合计${rep.warehouse_count ? `（${rep.warehouse_count} 个分仓）` : ""}`
        : (rep.warehouse ? ` · ${rep.warehouse.name}${rep.is_current ? "（当前分仓）" : ""}` : ""))
      + ` · ${caliber}`;
  }
  if (!all) {
    const whHint = $("repWhHint");
    if (whHint) {
      whHint.textContent = rep.warehouse && !rep.is_current
        ? `正在查看「${rep.warehouse.name}」的数据（仅查看，不会改变你的工作分仓）`
        : "默认是你当前所在分仓；换一个只是换看谁的数据，不会改变你的工作分仓";
    }
  }
  const packTotal = rep.pack_cost_total || 0;
  const pre = all ? "全仓" : "";
  const wiRev = rep.warehouse_in_revenue || 0;
  const wiCogs = rep.warehouse_in_cogs || 0;
  const wiCnt = rep.warehouse_in_count || 0;
  const wiParts = [
    wiCnt ? `入仓送货 ${wiCnt} 条` : "",
    wiRev ? fmtMoney(wiRev) : "",
  ].filter(Boolean).join(" ");
  if ($("repStats")) {
    $("repStats").innerHTML = `
    <div class="stat blue" title="销售收入 = 已付款出库单实收（出库销售：库存出库 / 代发 / 货款回收 / 刷单）+ 已付款入仓送货记录金额（入仓送货口径，备货台账）。不含京东实际成交（入仓销售口径，见广告利润）。"><div class="label">${pre}经营汇总收入 · 含送货</div><div class="value">${fmtMoney(rep.revenue)}</div><div class="sub">出库 ${rep.order_count} 单${wiParts ? ` · ${wiParts}` : ""}${all ? ` · ${rep.warehouse_count || 0} 个分仓` : ""}</div></div>
    <div class="stat amber" title="结转成本 = 出库商品成本 + 出库关联结算（包材/人工/快递）+ 入仓送货成本（入仓货品成本 + 入仓运费 + 随货包材 + 固定成本）。刷单成本单列，不进本行。"><div class="label">${pre}结转成本</div><div class="value">${fmtMoney(rep.cogs)}</div><div class="sub">含出库关联结算 ${fmtMoney(packTotal)}${wiCogs ? ` · 含入仓送货成本 ${fmtMoney(wiCogs)}` : ""}</div></div>
    ${rep.brush_cost ? `<div class="stat red"><div class="label">${pre}刷单成本</div><div class="value">${fmtMoney(rep.brush_cost)}</div><div class="sub">芳谊放单仓 · 已从毛利扣减</div></div>` : ""}
    <div class="stat green"><div class="label">${pre}毛利</div><div class="value">${fmtMoney(rep.gross_profit)}</div><div class="sub">${rep.revenue ? ((rep.gross_profit / rep.revenue) * 100).toFixed(1) + "%" : "—"}</div></div>
    <div class="stat red"><div class="label">${pre}期间费用</div><div class="value">${fmtMoney(rep.expense)}</div><div class="sub">其他收支 ${fmtMoney(rep.other_expense)} · 手工记账 ${fmtMoney(rep.manual_expense)}${adPrepayNote(rep)}</div></div>
    <div class="stat ${rep.net_profit >= 0 ? "green" : "red"}"><div class="label">${pre}净利润</div><div class="value">${fmtMoney(rep.net_profit)}</div></div>
    <div class="stat"><div class="label">${pre}本期进货</div><div class="value">${fmtMoney(rep.purchase)}</div></div>
    <div class="stat red"><div class="label">${pre}本期总支出</div><div class="value">${fmtMoney(rep.total_expense)}</div><div class="sub">含采购 ${fmtMoney(rep.purchase)} · 期间费用 ${fmtMoney(rep.expense)}</div></div>
    <div class="stat blue"><div class="label">${pre}当前库存总值</div><div class="value">${fmtMoney(rep.stock_value)}</div></div>`;
  }
  renderReportBridge(rep);
  renderCostBreakdown(rep);
}

async function repFetch(path, timeoutMs = 30000, controller = new AbortController()) {
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await api(path, "GET", undefined, { signal: controller.signal });
  } catch (e) {
    if (controller.signal.aborted) throw new Error("请求超时，请重新查询");
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

async function _repEnsureCompact(ctx, seq) {
  if (REP_COMPACT_DATA && REP_CTX_KEY === ctx.key) return REP_COMPACT_DATA;
  const rep = await repFetch(`/api/report/summary?date_from=${ctx.from || ""}&date_to=${ctx.to || ""}${ctx.whQs}${excludeOtherQs()}&view=compact`);
  if (seq !== REP_REQ_SEQ || ctx.key !== REP_CTX_KEY) return null;
  REP_COMPACT_DATA = rep;
  repRenderSummaryHeader(rep, ctx);
  return rep;
}

async function _repEnsureFullSummary(ctx, seq) {
  if (REP_FULL_SUMMARY_LOADED && REP_CTX_KEY === ctx.key) return true;
  if (REP_FULL_SUMMARY_PROMISE && REP_CTX_KEY === ctx.key) return REP_FULL_SUMMARY_PROMISE;
  const p = (async () => {
    const rep = await api(`/api/report/summary?date_from=${ctx.from || ""}&date_to=${ctx.to || ""}${ctx.whQs}${excludeOtherQs()}`);
    if (seq !== REP_REQ_SEQ || ctx.key !== REP_CTX_KEY) return false;
    REP_FULL_SUMMARY_LOADED = true;
    repRenderSummaryHeader(rep, ctx);
    renderRevenueBreakdown(rep);
    renderExpenseSummary(rep);
    renderFeeBreakdown(rep);
    renderExpenseTables(rep);
    renderExpenseItems(rep);
    REP_PROD_ROWS = rep.by_product || [];
    REP_BRUSH_EXCLUDED = rep.brush_excluded || null;
    renderReportGoods();
    return true;
  })();
  REP_FULL_SUMMARY_PROMISE = p;
  try {
    return await p;
  } finally {
    if (REP_FULL_SUMMARY_PROMISE === p) REP_FULL_SUMMARY_PROMISE = null;
  }
}

async function _repLoadSubPanel(subId, seq, force) {
  const ctx = repCurrentCtx();
  if (!force && REP_TAB_LOADED.has(subId) && REP_CTX_KEY === ctx.key) return;
  if (subId === "rep-panel-basis") {
    const ok = await loadFinancialBasis(ctx, seq);
    if (ok && seq === REP_REQ_SEQ && ctx.key === REP_CTX_KEY) REP_TAB_LOADED.add(subId);
    return;
  }
  if (subId === "rep-panel-health") {
    if (typeof loadReportHealth === "function") await loadReportHealth(ctx, seq);
    if (seq === REP_REQ_SEQ && ctx.key === REP_CTX_KEY) REP_TAB_LOADED.add(subId);
    return;
  }
  if (subId === "rep-panel-aging") {
    if (typeof loadReportAging === "function") await loadReportAging(ctx, seq);
    if (seq === REP_REQ_SEQ && ctx.key === REP_CTX_KEY) REP_TAB_LOADED.add(subId);
    return;
  }
  if (subId === "rep-panel-summary") {
    await _repEnsureCompact(ctx, seq);
    if (seq !== REP_REQ_SEQ || ctx.key !== REP_CTX_KEY) return;
    if (ctx.all) loadAllWarehouses(ctx.from, ctx.to, seq);
    if (!REP_FULL_SUMMARY_LOADED && $("repRevBreak")) {
      $("repRevBreak").innerHTML = `<div class="muted" style="padding:14px 0;">正在计算渠道与商品构成…</div>`;
    }
    _repEnsureFullSummary(ctx, seq)
      .then((ok) => { if (ok && ctx.key === REP_CTX_KEY) REP_TAB_LOADED.add(subId); })
      .catch((e) => {
        if (seq === REP_REQ_SEQ && $("repRevBreak")) {
          $("repRevBreak").innerHTML = `<div class="alert warn">收入构成加载失败：${esc(e.message)}</div>`;
        }
      });
    REP_TAB_LOADED.add(subId);
    return;
  }
  if (subId === "rep-panel-cash") {
    await loadCashflow(force);
    if (seq === REP_REQ_SEQ && ctx.key === REP_CTX_KEY) REP_TAB_LOADED.add(subId);
    return;
  }
  if (subId === "rep-panel-bal") {
    const balSeq = ++REP_BAL_REQ_SEQ;
    try {
      const bal = await api(`/api/report/balances?date_from=${ctx.from || ""}&date_to=${ctx.to || ""}${ctx.whQs}`);
      if (seq !== REP_REQ_SEQ || balSeq !== REP_BAL_REQ_SEQ) return;
      renderBalances(bal, ctx.all);
      REP_TAB_LOADED.add(subId);
    } catch (e) {
      if (seq === REP_REQ_SEQ) console.warn("余额表加载失败", e);
    }
    return;
  }
  if (subId === "rep-panel-expense") {
    await _repEnsureFullSummary(ctx, seq);
    if (seq === REP_REQ_SEQ && ctx.key === REP_CTX_KEY) REP_TAB_LOADED.add(subId);
    return;
  }
  if (subId === "rep-panel-flow") {
    const finance = await api(`/api/finance?date_from=${ctx.from || ""}&date_to=${ctx.to || ""}${ctx.whQs}&limit=${FIN_PAGE}&offset=0`);
    if (seq !== REP_REQ_SEQ || ctx.key !== REP_CTX_KEY) return;
    FIN.rows = finance.rows || finance;
    FIN.total = finance.total != null ? finance.total : FIN.rows.length;
    FIN.wh = !!ctx.all;
    FIN.qs = `date_from=${ctx.from || ""}&date_to=${ctx.to || ""}${ctx.whQs}`;
    FIN.limit = FIN_PAGE;
    renderFinanceTable();
    REP_TAB_LOADED.add(subId);
  }
}

async function _repLoadPanel(panelId, seq, force) {
  const ctx = repCurrentCtx();
  if (panelId === "rep-panel-profit") {
    if (!force && REP_TAB_LOADED.has(panelId) && REP_CTX_KEY === ctx.key) return;
    const ok = typeof loadProfitTreePanel === "function"
      ? await loadProfitTreePanel(ctx, seq, force)
      : false;
    if (ok && seq === REP_REQ_SEQ && ctx.key === REP_CTX_KEY) REP_TAB_LOADED.add(panelId);
    return;
  }
  if (panelId === "rep-panel-goods") {
    if (!force && REP_TAB_LOADED.has(panelId) && REP_CTX_KEY === ctx.key) return;
    await Promise.all([
      _repEnsureFullSummary(ctx, seq),
      renderSalesBySpec(ctx.from, ctx.to, ctx.whQs),
    ]);
    if (seq === REP_REQ_SEQ && ctx.key === REP_CTX_KEY) REP_TAB_LOADED.add(panelId);
    return;
  }
  if (panelId === "rep-panel-funds") {
    const sub = typeof REP_FUNDS_SUB !== "undefined" ? REP_FUNDS_SUB : "rep-panel-cash";
    await _repLoadSubPanel(sub, seq, force);
    return;
  }
  if (panelId === "rep-panel-audit") {
    const sub = typeof REP_AUDIT_SUB !== "undefined" ? REP_AUDIT_SUB : "rep-panel-basis";
    await _repLoadSubPanel(sub, seq, force);
    return;
  }
  await _repLoadSubPanel(panelId, seq, force);
}

/** 报表加载遮罩：不禁用筛选与切换按钮，利润总览与口径核对采用非阻塞内联加载 */
function repShowLoading(on) {
  const el = $("repLoading");
  const p = repActivePanelId();
  if (el) el.style.display = on && p !== "rep-panel-profit" && p !== "rep-panel-audit" ? "flex" : "none";
  document.querySelectorAll("#page-report .toolbar .btn").forEach((b) => {
    if ((b.getAttribute("onclick") || "").indexOf("loadReport()") >= 0) {
      b.textContent = on ? "查询中…" : "查询";
    }
  });
}

async function loadReport() {
  const seq = ++REP_REQ_SEQ;
  REP_BASIS_CONTROLLER?.abort();
  repShowLoading(true);
  try {
    await _loadReportInner(seq);
  } finally {
    if (seq === REP_REQ_SEQ) repShowLoading(false);
  }
}

async function _loadReportInner(seq) {
  REP_CASH = null;   // 区间/分仓变了，现金流缓存作废
  if (!reportInited) {
    reportInited = true;
    const saved = savedReportRange();
    if (!$("repDateFrom").value) $("repDateFrom").value = saved ? saved[0] : monthStart();
    if (!$("repDateTo").value) $("repDateTo").value = saved ? saved[1] : today();
    if (typeof repSyncBizViewUi === "function") repSyncBizViewUi();
    applyRepScopeUi();
  }
  if (!repWhLoaded) await repEnsureWhOptions();
  if (seq !== REP_REQ_SEQ) return;
  const ctx = repCurrentCtx();
  if ($("repRangeHint")) $("repRangeHint").textContent = "";
  saveReportRange(ctx.from, ctx.to);
  REP_CTX_KEY = ctx.key;
  REP_TAB_LOADED.clear();
  REP_FULL_SUMMARY_LOADED = false;
  REP_FULL_SUMMARY_PROMISE = null;
  REP_COMPACT_DATA = null;

  const activePanel = repActivePanelId();
  try {
    await _repLoadPanel(activePanel, seq, true);
  } catch (e) {
    if (seq !== REP_REQ_SEQ) return;
    toast("加载报表失败：" + e.message);
  }
}

/* ---------------- 现金流量表（实收实付） ---------------- */
async function loadCashflow(force) {
  const from = $("repDateFrom") ? $("repDateFrom").value : "";
  const to = $("repDateTo") ? $("repDateTo").value : "";
  const all = REP_SCOPE === "all";
  const whQs = all ? "&wh=all" : (REP_WH ? `&wh=${encodeURIComponent(REP_WH)}` : "");
  const key = `${from}|${to}|${whQs}`;
  const t = $("repCashTable");
  if (!force && REP_CASH && REP_CASH_KEY === key) { renderCashflow(REP_CASH, all); return; }
  const seq = ++REP_CASH_REQ_SEQ;
  if (t) t.innerHTML = `<tbody><tr><td class="muted">加载中…</td></tr></tbody>`;
  try {
    const d = await api(`/api/report/cashflow?date_from=${from || ""}&date_to=${to || ""}${whQs}`);
    if (seq !== REP_CASH_REQ_SEQ) return;
    REP_CASH = d; REP_CASH_KEY = key;
    renderCashflow(d, all);
  } catch (e) {
    if (seq !== REP_CASH_REQ_SEQ) return;
    REP_CASH = null;
    if (t) t.innerHTML = `<tbody><tr><td class="muted">现金流量表加载失败：${esc(e.message)}</td></tr></tbody>`;
  }
}

function renderCashflow(d, all) {
  const t = $("repCashTable"), wt = $("repCashWhTable"), stats = $("repCashStats"), hint = $("repCashHint");
  if (!d || !d.ok) {
    if (t) t.innerHTML = `<tbody><tr><td class="muted">现金流量表加载失败</td></tr></tbody>`;
    return;
  }
  const inf = d.inflow || {}, out = d.outflow || {};
  const rng = d.range || {};
  const net = Number(d.net) || 0;
  if (hint) {
    hint.textContent = `统计区间 ${rng.date_from || "最早"} ~ ${rng.date_to || "最新"}`
      + (d.is_all ? ` · 全仓合计（${d.warehouse_count || 0} 个分仓）` : (d.warehouse && d.warehouse.name ? ` · ${d.warehouse.name}` : ""))
      + " · 只认已收付的钱";
  }
  if (stats) {
    stats.innerHTML = `
      <div class="stat blue"><div class="label">期初账面现金</div><div class="value">${fmtMoney(d.opening_cash)}</div><div class="sub">已录入流水的累计净现金流</div></div>
      <div class="stat green"><div class="label">经营流入</div><div class="value">${fmtMoney(inf.total)}</div><div class="sub">销售回款 / 入仓结算 / 其他收入</div></div>
      <div class="stat red"><div class="label">经营流出</div><div class="value">${fmtMoney(out.total)}</div><div class="sub">采购 / 代发 / 广告 / 费用</div></div>
      <div class="stat ${net >= 0 ? "green" : "red"}"><div class="label">本期净现金流</div><div class="value">${fmtMoney(net)}</div><div class="sub">流入 − 流出</div></div>
      <div class="stat blue"><div class="label">期末账面现金</div><div class="value">${fmtMoney(d.closing_cash)}</div><div class="sub">期初 + 本期净现金流</div></div>`;
  }
  const row = (label, v, desc, kind) => `<tr>
      <td>${kind ? `<span class="badge">${esc(kind)}</span>` : ""}</td>
      <td>${esc(label)}</td>
      <td class="num mono" style="color:${Number(v) < 0 ? "var(--red)" : ""};">${fmtMoney(v)}</td>
      <td class="muted">${esc(desc || "")}</td></tr>`;
  const section = (label) => `<tr><td colspan="4" class="muted" style="background:var(--bg);font-weight:600;">${esc(label)}</td></tr>`;
  t.innerHTML = `<thead><tr><th>类别</th><th>项目</th><th class="num">金额</th><th>说明</th></tr></thead><tbody>
    ${row("期初账面现金", d.opening_cash, "上期累计净现金流（不是银行余额）", "时点")}
    ${section("经营活动现金流入")}
    ${row("销售回款（退货已净掉）", inf.sales, "已回款出库单的实收金额", "流入")}
    ${row("入仓结算回款", inf.warehouse_in, "京东支付入仓货款", "流入")}
    ${row("手工记账收入", inf.manual_income, "财务流水页登记的收入", "流入")}
    ${row("其他收入（补偿/退款）", inf.other_income, "供应商补偿、负数其他收支", "流入")}
    <tr><td></td><td><b>流入合计</b></td><td class="num mono"><b>${fmtMoney(inf.total)}</b></td><td></td></tr>
    ${section("经营活动现金流出")}
    ${row("采购付款", out.purchase, "已付入库单（含运费/装卸/手续费/金额调整）", "流出")}
    ${row("代发付款", out.dropship, "已付代发账单", "流出")}
    ${row("广告充值", out.ad_prepay, "充进京准通账户的预付款", "流出")}
    ${row("其他收支支出", out.other_expense, "手工登记的其他支出与赔付", "流出")}
    ${row("人工打包费", out.pack_fee, "出库带出的打包人工费", "流出")}
    ${row("手工记账支出", out.manual_expense, "财务流水页登记的支出", "流出")}
    <tr><td></td><td><b>流出合计</b></td><td class="num mono"><b>${fmtMoney(out.total)}</b></td><td></td></tr>
    <tr><td></td><td><b>本期净现金流</b></td><td class="num mono"><b style="color:${net >= 0 ? "var(--green)" : "var(--red)"};">${fmtMoney(net)}</b></td><td></td></tr>
    ${row("期末账面现金", d.closing_cash, "期初 + 本期净现金流（不是银行余额）", "时点")}
  </tbody>`;
  const whs = d.warehouses || [];
  if (wt) {
    wt.innerHTML = (all && whs.length) ? `<thead><tr><th>分仓</th><th class="num">期初账面现金</th>
        <th class="num">本期净现金流</th><th class="num">期末账面现金</th></tr></thead><tbody>${whs.map((w) => `<tr>
          <td>${esc(w.name || w.key)}</td>
          <td class="num mono">${fmtMoney(w.opening_cash)}</td>
          <td class="num mono" style="color:${Number(w.net) >= 0 ? "var(--green)" : "var(--red)"};">${fmtMoney(w.net)}</td>
          <td class="num mono">${fmtMoney(w.closing_cash)}</td></tr>`).join("")}</tbody>` : "";
  }
}

/* 余额表：把「资产 / 往来 / 预付 / 盘点差异」从损益里独立出来。
   损益回答「这段时间赚没赚」，余额回答「钱和货现在在哪」——两张表不互相解释，只并列展示。 */
function renderBalances(bal, all) {
  const card = $("repBalCard"), t = $("repBalTable"), hint = $("repBalHint");
  const wt = $("repBalWhTable");
  if (!card || !t) return;
  card.style.display = "";          // 全仓/单仓都要显示（后端现在支持 wh=all）
  if (wt) wt.innerHTML = "";
  if (!bal || !bal.ok) {
    repRenderMetaAlert("repBalMetaWarn", null);
    t.innerHTML = `<tbody><tr><td class="muted">余额表加载失败（不影响上面的损益数据；可稍后点「查询」重试）</td></tr></tbody>`;
    return;
  }
  const inv = bal.inventory || {};
  const pay = bal.payables || {};
  const rec = bal.receivables || {};
  const ad = bal.ad_prepay || {};
  const cd = bal.count_diff || {};
  const neg = Number(inv.negative_count || 0);
  const hasDropshipPay = pay.dropship_total != null || pay.consolidated_total != null;
  const dsPayTotal = Number(pay.dropship_total || 0);
  const consolidatedPay = pay.consolidated_total != null
    ? Number(pay.consolidated_total)
    : ((Number(pay.total) || 0) + dsPayTotal);
  const histUnavailable = pay.historical_available === false || rec.historical_available === false;
  const extraBalWarns = [];
  if (histUnavailable) {
    extraBalWarns.push("往来为当前实时未结清余额，历史时点暂不可完整还原");
  }
  if (pay.warning) extraBalWarns.push(pay.warning);
  repRenderMetaAlert("repBalMetaWarn", bal.meta, extraBalWarns);

  const srcText = (m) => Object.entries(m || {})
    .filter(([, v]) => Math.abs(Number(v) || 0) >= 0.005)
    .map(([k, v]) => `${esc(k)} ${fmtMoney(v)}`).join(" · ");
  if (hint) {
    hint.textContent = `截至 ${bal.as_of || "今天"}`
      + (bal.warehouse && bal.warehouse.name ? ` · ${bal.warehouse.name}` : "")
      + (bal.is_all ? `（${bal.warehouse_count || 0} 个分仓）` : "")
      + (inv.basis === "as_of" ? ` · 库存已按 FIFO 重放回算到 ${bal.as_of}` : " · 库存为当前结存")
      + (histUnavailable ? " · 往来为当前实时未结清余额" : "")
      + "；只回答「钱和货还在哪」，不改变上面的损益口径";
  }
  const stockDesc = inv.basis === "as_of"
    ? `按库存流水 FIFO 重放到 ${bal.as_of}（当前库存 ${fmtMoney(inv.stock_value_current)}）`
    : "按 FIFO 批次结存（当前库存）";
  const cf = ad.cashflow_range || {};
  const cfSpan = cf.start ? `${cf.start} ~ ${cf.end}` : "jdfenxi 广告费流水";
  const adDesc = ad.balance == null
    ? `jdfenxi 广告费流水读取失败：${(ad.warnings || [])[0] || "请到 jdfenxi「广告费流水」页刷新一次"}`
    : `来源 jdfenxi 广告费流水（${cfSpan}）；当前账户可用余额 ${fmtMoney(ad.balance_current)}`
      + (Math.abs(Number(ad.balance) - Number(ad.balance_current)) >= 0.005
        ? `，截至 ${bal.as_of} 为 ${fmtMoney(ad.balance)}` : "")
      + `；区间充值 ${fmtMoney(ad.recharged_period)} − 区间消费 ${fmtMoney(ad.spent_total)}`
      + (Number(ad.unmapped_accounts || []).length ? ` · 未映射店铺 ${esc(ad.unmapped_accounts.join("、"))}` : "");
  const histTag = histUnavailable ? "（当前实时未结清，历史时点暂不可完整还原）" : "";
  const rows = [
    { kind: "资产", name: "库存结存总值", value: inv.stock_value,
      desc: (neg ? `其中 ${neg} 个商品为负库存（数量 ${fmtNum(inv.negative_qty)}），说明有超卖/漏入库，需盘点冲正；` : "") + stockDesc },
    { kind: "资产", name: "广告账户可用余额（jdfenxi）", value: ad.balance == null ? null : ad.balance, desc: adDesc },
    { kind: "负债", name: hasDropshipPay ? "业务应付未付（入库/费用/单据）" : "应付未付（要付出去）", value: pay.total || 0,
      desc: (srcText(pay.by_source) || "没有未结清的业务应付款") + histTag },
    ...(hasDropshipPay ? [
      { kind: "负债", name: "代发应付未付", value: dsPayTotal,
        desc: `未结清代发成本账单（详见「待付款账单 → 代发」）${histTag}` },
      { kind: "负债", name: "合并应付总额（业务 + 代发）", value: consolidatedPay, strong: true,
        desc: `业务应付 ${fmtMoney(pay.total || 0)} ＋ 代发应付 ${fmtMoney(dsPayTotal)}${pay.warning ? ` · ${esc(pay.warning)}` : ""}` },
    ] : []),
    { kind: "应收", name: "应收未收（要收进来）", value: rec.total || 0,
      desc: (srcText(rec.by_source) || "没有未回款的应收款") + histTag },
    { kind: "盘点", name: "区间内盘点差异（未计入损益）", value: cd.net_value || 0,
      desc: `盘盈入账 ${fmtMoney(cd.gain_value)}（${cd.gain_lines || 0} 笔） / 盘亏成本 ${fmtMoney(cd.loss_value)}（${cd.loss_lines || 0} 笔）；`
        + (cd.booked_expense ? `已记「库存损耗」费用 ${fmtMoney(cd.booked_expense)}` : "盘亏只冲库存，未记「库存损耗」费用") },
  ];
  const warn = [...(bal.warnings || []), ...(ad.warnings || [])].filter(Boolean).join("；");
  t.innerHTML = `
    <thead><tr><th>类别</th><th>项目</th><th class="num">金额</th><th>说明</th></tr></thead>
    <tbody>${rows.map((r) => `<tr>
      <td><span class="badge">${esc(r.kind)}</span></td>
      <td>${r.strong ? `<strong>${esc(r.name)}</strong>` : esc(r.name)}</td>
      <td class="num mono">${r.value == null ? "—" : (r.strong ? `<strong>${fmtMoney(r.value)}</strong>` : fmtMoney(r.value))}</td>
      <td class="muted">${r.desc}</td>
    </tr>`).join("")}</tbody>
    ${warn ? `<tfoot><tr><td colspan="4" class="muted">提示：${esc(warn)}</td></tr></tfoot>` : ""}`;

  // 全仓：各分仓余额明细（避免只看一个合计数不知道来自哪个仓）
  const whs = bal.warehouses || [];
  const whHasDs = whs.some((w) => w.dropship_payables_total != null || w.consolidated_payables_total != null);
  if (wt && all && whs.length) {
    wt.innerHTML = `<thead><tr>
        <th>分仓</th><th class="num">库存结存</th><th class="num">${whHasDs ? "业务应付" : "应付未付"}</th>
        ${whHasDs ? '<th class="num">代发应付</th><th class="num">合并应付</th>' : ""}
        <th class="num">应收未收</th><th class="num">盘点差异</th><th class="num">广告预付余额</th>
      </tr></thead><tbody>${whs.map((w) => {
        const wa = w.ad_prepay || {};
        const wDs = Number(w.dropship_payables_total || 0);
        const wCons = w.consolidated_payables_total != null ? Number(w.consolidated_payables_total) : ((Number(w.payables_total) || 0) + wDs);
        return `<tr>
          <td>${esc(w.name || w.key)}</td>
          <td class="num mono">${fmtMoney((w.inventory || {}).stock_value)}</td>
          <td class="num mono">${fmtMoney(w.payables_total)}</td>
          ${whHasDs ? `<td class="num mono">${fmtMoney(wDs)}</td><td class="num mono"><b>${fmtMoney(wCons)}</b></td>` : ""}
          <td class="num mono">${fmtMoney(w.receivables_total)}</td>
          <td class="num mono">${fmtMoney((w.count_diff || {}).net_value)}</td>
          <td class="num mono">${wa.balance == null ? "—" : fmtMoney(wa.balance)}</td>
        </tr>`;
      }).join("")}</tbody>`;
  }
}

/* 销售成本构成：商品成本 vs 出库自动结算的包材/人工/快递 */
function renderCostBreakdown(rep) {
  const box = $("repCostBreak");
  if (!box) return;
  const cogs = rep.cogs || 0;
  const packs = rep.pack_costs || {};
  const packTotal = rep.pack_cost_total || 0;
  const goodsCogs = Number(rep.goods_cogs != null ? rep.goods_cogs : cogs - packTotal) || 0;
  // 入仓送货成本（备货台账）：backend 的 goods_cogs 已含「入仓货品成本」，以前把它和「入仓成本」
  // 并列会让货品成本被算两遍；这里按 出库商品 / 入仓货品 / 出库关联 / 入仓运杂包材固定 拆开，
  // 各项相加正好等于「结转成本」。
  const wiGoods = Number(rep.warehouse_in_goods_cogs) || 0;
  const wiFreight = Number(rep.warehouse_in_freight) || 0;
  const wiPack = Number(rep.warehouse_in_pack) || 0;
  const wiCogsTotal = Number(rep.warehouse_in_cogs) || 0;
  const wiFixed = Math.max(0, Number((wiCogsTotal - wiGoods - wiFreight - wiPack).toFixed(2)));
  const outGoods = Math.max(0, Number((goodsCogs - wiGoods).toFixed(2)));
  // 芳谊放单仓刷单结算：不在 cogs 里（cogs 仍是商品/包材/快递的结转成本），单独一项展示并计入合计口径
  const brush = rep.brush_cost || 0;
  const total = cogs + brush;
  const wiCost = wiCogsTotal;   // 入仓送货成本合计（已含在 cogs 里）
  const hint = $("repCostHint");
  if (hint) hint.textContent = total ? `合计 ${fmtMoney(total)}${wiCost ? ` · 含入仓送货 ${fmtMoney(wiCost)}` : ""}${brush ? `（含刷单 ${fmtMoney(brush)}）` : ""}` : "";

  if (!total) {
    box.innerHTML = `<div class="empty">本期无销售成本</div>`;
    return;
  }
  const pctOf = (v) => (total ? (v / total) * 100 : 0);
  const COLORS = { "出库商品成本": "#1989fa", "入仓货品成本": "#ffb900", "包材耗材": "#ff976a", "人工打包费": "#7232dd", "快递运费": "#07c160", "其他关联结算": "#969799", "刷单成本": "#ee0a24", "入仓运费": "#00b8d9", "入仓包材": "#ffc400", "入仓固定成本": "#e879f9" };
  const rows = [
    { name: "出库商品成本", value: outGoods, color: COLORS["出库商品成本"], tag: "" },
    ...(wiGoods ? [{ name: "入仓货品成本", value: wiGoods, color: COLORS["入仓货品成本"], tag: "入仓送货" }] : []),
    ...Object.entries(packs)
      .sort((a, b) => b[1] - a[1])
      .map(([k, v]) => ({ name: k, value: v, color: COLORS[k] || "#969799", tag: "自动结算" })),
    ...(wiFreight ? [{ name: "入仓运费", value: wiFreight, color: COLORS["入仓运费"], tag: "入仓送货" }] : []),
    ...(wiPack ? [{ name: "入仓包材", value: wiPack, color: COLORS["入仓包材"], tag: "入仓送货" }] : []),
    ...(wiFixed ? [{ name: "入仓固定成本", value: wiFixed, color: COLORS["入仓固定成本"], tag: "入仓送货" }] : []),
    ...(brush ? [{ name: "刷单成本", value: brush, color: COLORS["刷单成本"], tag: "放单仓" }] : []),
  ];
  box.innerHTML = `
    <div class="cost-stack">
      ${rows.filter((r) => r.value > 0).map((r) =>
        `<span title="${esc(r.name)} ${fmtMoney(r.value)}" style="width:${pctOf(r.value)}%;background:${r.color};"></span>`).join("")}
    </div>
    <div class="table-wrap"><table>
      <thead><tr><th>成本项</th><th class="num">金额</th><th class="num">占比</th><th>说明</th></tr></thead>
      <tbody>${rows.map((r) => `<tr>
        <td><span class="cost-dot" style="background:${r.color};"></span>${esc(r.name)}
          ${r.tag ? `<span class="badge pack" style="margin-left:6px;">${r.tag}</span>` : ""}</td>
        <td class="num mono">${fmtMoney(r.value)}</td>
        <td class="num mono">${pctOf(r.value).toFixed(1)}%</td>
        <td class="muted">${r.name === "刷单成本"
          ? "芳谊放单仓：导入确认时按单填写的刷单成本（+ 快递包装固定费覆盖差），已从毛利扣减"
          : r.tag === "入仓送货" ? (r.name === "入仓货品成本"
            ? "入仓送货口径（备货台账）：入仓品的货品成本，随送仓记录确认"
            : "入仓送货口径（备货台账）：每袋运费 / 随货包材 / 固定成本，已计入入仓送货成本")
          : r.tag ? "出库时按包装清单自动结算，已计入结转成本" : "出库销售商品的先进先出成本"}</td>
      </tr>`).join("")}</tbody>
      <tfoot><tr>
        <td><b>成本合计</b></td>
        <td class="num mono"><b>${fmtMoney(total)}</b></td>
        <td class="num mono">100%</td>
        <td class="muted">出库商品 ${fmtMoney(outGoods)} · 出库关联结算 ${fmtMoney(packTotal)}${wiCost ? ` · 入仓送货成本 ${fmtMoney(wiCost)}` : ""}${brush ? ` · 刷单成本 ${fmtMoney(brush)}` : ""}</td>
      </tr></tfoot>
    </table></div>
    ${packTotal || wiCost ? "" : `<div class="alert warn" style="margin-top:10px;">本期没有包材 / 人工 / 快递等关联结算成本。若商品已配置包装清单，请确认出库时是否生成了关联结算行。</div>`}`;
}
/* 利润桥：与「广告利润」页同一套口径，但本页不扣广告费。
   刷单成本单列成一行（不混进结转成本），所以每一行都能直接相加减，能一路对到净利润。 */
function renderReportBridge(rep) {
  const t = $("repBridge");
  if (!t) return;
  const rev = Number(rep.revenue) || 0;
  const pctOf = (v) => (rev ? ((Number(v) || 0) / rev * 100).toFixed(1) + "%" : "—");
  const rowOf = (name, value, desc, strong) => `<tr>
      <td>${strong ? `<strong>${esc(name)}</strong>` : esc(name)}</td>
      <td class="num mono"${strong ? ' style="font-weight:700;"' : ""}>${fmtMoney(value)}</td>
      <td class="num muted">${pctOf(value)}</td>
      <td class="muted">${desc}</td>
    </tr>`;
  const settle = Number(rep.settle_income) || 0;
  const wiRev = Number(rep.warehouse_in_revenue) || 0;
  const wiCogs = Number(rep.warehouse_in_cogs) || 0;
  const wiGoods = Number(rep.warehouse_in_goods_cogs) || 0;
  const packTotal = Number(rep.pack_cost_total) || 0;
  const goodsCogs = Number(rep.goods_cogs) || 0;
  const outGoods = Math.max(0, Number((goodsCogs - wiGoods).toFixed(2)));
  const wiOther = Math.max(0, Number((wiCogs - wiGoods).toFixed(2)));
  const brush = Number(rep.brush_cost) || 0;
  const revDesc = `出库销售 ${fmtMoney(rev - settle - wiRev)}`
    + (settle ? ` · 客户代收关联结算 ${fmtMoney(settle)}` : "")
    + (wiRev ? ` · 入仓送货 ${fmtMoney(wiRev)}（备货台账，按送仓日期确认，不是京东实际成交）` : "");
  // 入仓送货成本 = 入仓货品成本 + 入仓运费/随货包材/固定成本；
  // 其中入仓货品成本已包含在后端返回的 goods_cogs 里，这里从 goods_cogs 中拆出，
  // 避免「商品成本」与「入仓成本」并列时把入仓货品成本算两遍。
  const costDesc = `出库商品成本 ${fmtMoney(outGoods)}`
    + (packTotal ? ` · 出库关联结算 ${fmtMoney(packTotal)}` : "")
    + (wiCogs ? ` · 入仓送货成本 ${fmtMoney(wiCogs)}（货品 ${fmtMoney(wiGoods)} + 运费/包材/固定 ${fmtMoney(wiOther)}）` : "");
  const otherDesc = rep.exclude_other_expense
    ? `已排除其他收支 ${fmtMoney(rep.excluded_other_expense)}`
    : `其他收支 ${fmtMoney(rep.other_expense)}`;
  const pend = rep.pending || {};
  const pendNote = [];
  if (pend.payables_count) pendNote.push(`待付款 ${pend.payables_count} 笔 ${fmtMoney(pend.payables_amount)}`);
  if (pend.receivables_count) pendNote.push(`待收款 ${pend.receivables_count} 笔 ${fmtMoney(pend.receivables_amount)}`);
  t.innerHTML = `<thead><tr><th>项目</th><th class="num">金额</th><th class="num">占收入</th><th>说明</th></tr></thead><tbody>`
    + rowOf("经营汇总收入", rev, revDesc)
    + rowOf("结转成本", -(Number(rep.cogs) || 0), costDesc)
    + (Math.abs(brush) > 0.005 ? rowOf("刷单成本", -brush, "芳谊放单仓：刷单成本 + 快递包装固定费覆盖差") : "")
    + rowOf("毛利", Number(rep.gross_profit) || 0, "销售收入 − 结转成本" + (Math.abs(brush) > 0.005 ? " − 刷单成本" : ""), true)
    + rowOf("期间费用", -(Number(rep.expense) || 0), `手工记账 ${fmtMoney(rep.manual_expense)} · ${otherDesc}${adPrepayNote(rep)}`)
    + rowOf("净利润", Number(rep.net_profit) || 0, "毛利 − 期间费用", true)
    + `</tbody>`
    + (pendNote.length ? `<tfoot><tr><td colspan="4" class="muted">以上只含「已付款」单据；另有 ${pendNote.join(" · ")} 未计入，在「待付款账单」支付后按原日期转入。</td></tr></tfoot>` : "");
}

/* 收入构成：与「销售成本构成」对称，回答「赚的从哪来」——按渠道 + 按商品 TOP10 */
function renderRevenueBreakdown(rep) {
  const box = $("repRevBreak");
  if (!box) return;
  const hint = $("repRevHint");
  const revOf = (p) => (Number(p.amount) || 0) + (Number(p.settle_income) || 0);
  const rows = (rep.by_product || []).filter((p) => revOf(p) > 0.005);
  const total = rows.reduce((a, p) => a + revOf(p), 0);
  if (!total) {
    box.innerHTML = `<div class="empty">本期无销售收入</div>`;
    if (hint) hint.textContent = "";
    return;
  }
  const CH = [
    { name: "库存出库", color: "#0067c0" },
    { name: "代发", color: "#107c10" },
    { name: "入仓送货", color: "#ffb900", title: "入仓送货口径（备货台账，按送仓日期与袋数 × 采购价扣点确认），不是京东实际成交；入仓销售口径（京东实际成交）见「广告利润 → 成交口径」" },
    { name: "货款回收", color: "#7c3aed" },
    { name: "刷单", color: "#e11d48" },
  ];
  const chOf = (p) => (p.is_warehouse_in ? "入仓送货" : (p.is_brush ? "刷单" : (p.is_recovery ? "货款回收" : (p.is_dropship ? "代发" : "库存出库"))));
  const chSum = { "库存出库": 0, "代发": 0, "入仓送货": 0, "货款回收": 0, "刷单": 0 };
  for (const p of rows) chSum[chOf(p)] += revOf(p);
  const activeCH = CH.filter((c) => chSum[c.name] > 0 || ["库存出库", "代发", "入仓送货"].includes(c.name));
  // 商品 TOP10：同名多规格合并（报表按「商品+规格」分行，这里看商品整体）
  const byName = new Map();
  for (const p of rows) {
    const nm = p.name || "（未命名）";
    const cur = byName.get(nm) || { name: nm, rev: 0, cogs: 0 };
    cur.rev += revOf(p);
    cur.cogs += Number(p.total_cogs != null ? p.total_cogs : p.cogs) || 0;
    byName.set(nm, cur);
  }
  const top = [...byName.values()].sort((a, b) => b.rev - a.rev).slice(0, 10);
  const pct = (v) => ((v / total) * 100).toFixed(1) + "%";
  const bar = (v, color) => `<div style="height:6px;background:var(--border-light, #f0f0f0);border-radius:3px;overflow:hidden;"><div style="width:${Math.max(0, Math.min(100, (v / total) * 100))}%;height:100%;background:${color};"></div></div>`;
  if (hint) hint.textContent = `合计 ${fmtMoney(total)} · ` + activeCH.map((c) => `${c.name} ${pct(chSum[c.name] || 0)}`).join(" / ");
  const topRev = top.reduce((a, p) => a + p.rev, 0);
  const topGp = top.reduce((a, p) => a + (p.rev - p.cogs), 0);
  box.innerHTML = `
    <div class="cost-stack">
      ${activeCH.filter((c) => chSum[c.name] > 0).map((c) => `<span title="${c.name} ${fmtMoney(chSum[c.name])}" style="width:${(chSum[c.name] / total) * 100}%;background:${c.color};"></span>`).join("")}
    </div>
    <div class="table-wrap"><table>
      <thead><tr><th>渠道</th><th class="num">收入</th><th class="num">占收入</th><th style="width:22%;">占比</th></tr></thead>
      <tbody>${activeCH.map((c) => `<tr${c.title ? ` title="${esc(c.title)}"` : ""}>
        <td><span class="cost-dot" style="background:${c.color};"></span>${c.name}</td>
        <td class="num mono">${fmtMoney(chSum[c.name] || 0)}</td>
        <td class="num mono">${pct(chSum[c.name] || 0)}</td>
        <td>${bar(chSum[c.name] || 0, c.color)}</td>
      </tr>`).join("")}</tbody>
    </table></div>
    <div class="card-head" style="margin-top:16px;"><h3 style="font-size:14px;">商品 TOP 10（按收入）</h3><span class="muted">同名多规格已合并</span></div>
    <div class="table-wrap"><table>
      <thead><tr><th>商品</th><th class="num">收入</th><th class="num">占总收入</th><th class="num">毛利</th><th class="num">毛利率</th><th style="width:18%;">占比</th></tr></thead>
      <tbody>${top.map((p) => {
        const gp = p.rev - p.cogs;
        const color = gp >= 0 ? "var(--green)" : "var(--red)";
        return `<tr>
          <td>${esc(p.name)}</td>
          <td class="num mono">${fmtMoney(p.rev)}</td>
          <td class="num mono">${pct(p.rev)}</td>
          <td class="num mono" style="color:${color}">${fmtMoney(gp)}</td>
          <td class="num mono" style="color:${color}">${p.rev ? ((gp / p.rev) * 100).toFixed(1) + "%" : "—"}</td>
          <td>${bar(p.rev, "#0067c0")}</td>
        </tr>`;
      }).join("")}</tbody>
      <tfoot><tr><td><b>TOP10 合计</b></td>
        <td class="num mono"><b>${fmtMoney(topRev)}</b></td>
        <td class="num mono"><b>${pct(topRev)}</b></td>
        <td class="num mono"><b>${fmtMoney(topGp)}</b></td>
        <td class="num"></td><td class="num muted">共 ${byName.size} 个商品</td></tr></tfoot>
    </table></div>`;
}
/* 商品销售明细表：带「商品名称筛选」（与移动端财务报表同一套口径——名称 / 规格任一包含关键词即命中）。
   输入即过滤、点表头排序都只重渲染这张表，不再请求后端；筛选词在重新查询后保留。 */
let REP_PROD_ROWS = null;   // 最近一次报表的商品明细原始行（未筛选、未排序）
let REP_BRUSH_EXCLUDED = null;   // 商品明细里被排除的刷单单汇总 {orders,qty,amount,cogs,brush_cost}
let REP_GOODS_EXPORT = null;     // 商品销售明细当前视图（筛选+排序后）导出的 {headers, rows}

/* 出库方式：入仓送货（入仓送货口径 / 备货台账）/ 刷单（刷单出库与放单仓）/ 货款回收 / 代发 / 库存出库。
   来源（后端 by_product.source）：手动出库 / 聚水潭出库 / 导入出库 / 入仓
   —— 手动建单没有导入分组；聚水潭导入的备注里带「聚水潭导入」。
   搜索栏输入「入仓」「送货」「刷单」「货款回收」「代发」「库存」「手动」「聚水潭」都能筛出对应行。 */
const isWarehouseIn = (p) => !!p.is_warehouse_in;
const wayTextOf = (p) => (
  isWarehouseIn(p) ? "入仓送货"
    : p.is_brush ? "刷单"
      : p.is_recovery ? "货款回收"
        : (p.is_dropship ? "代发" : "库存出库")
);
const wayBadgeOf = (p) => (
  isWarehouseIn(p) ? '<span class="badge pack" title="入仓送货口径（备货台账，按送仓记录确认），不是京东实际成交；入仓销售口径见「广告利润 → 成交口径」">入仓送货</span>'
    : p.is_brush ? '<span class="badge brush">刷单</span>'
      : p.is_recovery ? '<span class="badge recovery">货款回收</span>'
        : (p.is_dropship ? '<span class="badge income">代发</span>' : '<span class="badge adjust">库存出库</span>')
);

function renderReportGoods() {
  const pt = $("repProductTable");
  if (!pt) return;
  const all = REP_PROD_ROWS || [];
  const kwEl = $("repGoodsKw");
  const kw = ((kwEl && kwEl.value) || "").trim();
  const kws = splitSearchKeywords(kw);
  // 关键词命中：商品名 / 规格 / 出库方式 / 来源（输入「入仓」「刷单」「货款回收」「代发」「手动」「聚水潭」都能筛，支持 #分类）
  const business = $("repGoodsBusiness")?.value || "all";
  const businessRows = all.filter(p => business === "all" || ({
    stock: !p.is_warehouse_in && !p.is_brush && !p.is_recovery && !p.is_dropship,
    dropship: !p.is_warehouse_in && !p.is_brush && !p.is_recovery && p.is_dropship,
    delivery: p.is_warehouse_in, brush: !p.is_warehouse_in && p.is_brush,
    recovery: !p.is_warehouse_in && !p.is_brush && p.is_recovery,
  })[business]);
  const filters = sharedGoodsFilters();
  const scopedRows = businessRows.filter(p => (!filters.goodsOnly || p.is_goods_category)
    && (!filters.excludeDelivery || !p.is_warehouse_in));
  const goodsTagListOf = (p) => {
    const way = wayTextOf(p);
    const tags = [way];
    if (way === "库存出库") tags.push("自发");
    if (p.source) tags.push(...String(p.source).split("＋").map((s) => s.trim()).filter(Boolean));
    return [...tags, ...prodCatsOf(p)];
  };
  const hit = (kws.length ? scopedRows.filter((p) => {
    const way = wayTextOf(p);
    return searchHit(
      `${p.name || ""} ${p.spec || ""} ${way}${way === "库存出库" ? " 自发" : ""} ${p.source || ""}`,
      kws,
      goodsTagListOf(p)
    );
  }) : scopedRows)
    .map((p) => (p._way === undefined ? { ...p, _way: wayTextOf(p) } : p));
  const prodRows = applyTableSort(pt, hit);
  const isFiltered = kws.length > 0 || filters.business !== "all" || filters.goodsOnly || filters.excludeDelivery;
  const hint = $("repGoodsHint");
  if (hint) {
    const base = all.length ? (isFiltered ? `匹配 ${prodRows.length} / ${all.length} 个商品` : `共 ${all.length} 个商品`) : "";
    // 刷单单不出货、商品成本恒为 0，混进来会把销量做大、成本占比拉低 → 已从商品维度排除，这里说明被排除的量
    const be = REP_BRUSH_EXCLUDED;
    const extra = (be && be.orders)
      ? `　· 已排除刷单 ${be.orders} 单 / ${fmtNum(be.qty)} 件、收入 ${fmtMoney(be.amount)}（刷单成本 ${fmtMoney(be.brush_cost)} 单独核算）`
      : "";
    hint.textContent = base + extra + (filters.goodsOnly ? " · 按商品分类排除包材、人工、快递及未分类" : "");
  }
  // 成本为「总成本」= 商品成本 + 打包人工/耗材 + 快递费（后端 by_product 已按销售商品归属；
  // 无归属的快递费等按该单销售金额占比分摊）。收入含客户代收的关联结算 settle_income，
  // 毛利率分母用 扣点前销售金额 + 代收（与后端 gp_rate 同口径）。
  const settleOf = (p) => Number(p.settle_income) || 0;
  const gpRateOf = (p) => {
    const settle = settleOf(p);
    const denom = (Number(p.gross_sales) || Number(p.amount) || 0) + settle;
    if (!denom) return "—";
    if (p.gp_rate != null) return Number(p.gp_rate).toFixed(1) + "%";
    const total = Number(p.total_cogs != null ? p.total_cogs : p.cogs) || 0;
    const rate = ((Number(p.amount) + settle - total) / denom) * 100;
    return rate.toFixed(1) + "%";
  };
  // 重量（kg）：后端给的是净重 kg（口径与出库结算快递费一致），保留 2 位；0 用「—」占位
  const fmtKg = (v) => { const n = Number(v) || 0; return n ? n.toFixed(2) : "—"; };
  // 每件均值：金额 ÷ 销量，在金额下面加一行灰色小字（无销量时不显示）
  const perPiece = (v, qty) => {
    const n = Number(qty) || 0;
    if (!n) return "";
    return `<div class="muted" style="font-size:11px;font-weight:400;" title="每件均值 = 金额 ÷ 销量">${fmtMoney((Number(v) || 0) / n)}/件</div>`;
  };
  if (!prodRows.length) {
    pt.innerHTML = `<tr><td class="empty" colspan="10">${all.length ? (kw ? `没有匹配「${esc(kw)}」的商品，换个关键词试试` : "当前筛选条件下没有匹配的商品") : "本期无销售"}</td></tr>`;
    pt._rows = [];
    pt._render = renderReportGoods;
    REP_GOODS_EXPORT = null;
    if (REP_SPEC_DATA || REP_CONS_DATA) renderSpecView();
    return;
  }
  const sum = prodRows.reduce((a, p) => {
    const amt = Number(p.amount) || 0;
    const gross = Number(p.gross_sales) || amt;
    a.qty += Number(p.qty) || 0;
    a.weight += Number(p.weight_kg) || 0;
    a.amount += amt;
    a.grossSales += gross;
    a.settle += settleOf(p);
    a.cogs += Number(p.total_cogs != null ? p.total_cogs : p.cogs) || 0;
    a.goods += Number(p.goods_cogs) || 0;
    a.fee += Number(p.freight_fee) || 0;
    a.labor += Number(p.labor_cogs) || 0;
    a.material += Number(p.material_cogs) || 0;
    a.other += Number(p.other_cogs) || 0;
    a.express += Number(p.express_cogs) || 0;
    a.brush += Number(p.brush_cogs) || 0;
    a.fixed += Number(p.fixed_cogs) || 0;
    const w = wayTextOf(p);
    a.ways[w] = (a.ways[w] || 0) + 1;
    return a;
  }, { qty: 0, weight: 0, amount: 0, grossSales: 0, settle: 0, cogs: 0, goods: 0, fee: 0, labor: 0, material: 0, other: 0, express: 0, brush: 0, fixed: 0, ways: {} });
  const sumRevenue = sum.amount + sum.settle;
  const sumGrossRevenue = sum.grossSales + sum.settle;
  const sumDeduction = sum.grossSales - sum.amount;
  const sumDeducRate = sum.grossSales ? (sumDeduction / sum.grossSales) * 100 : null;
  const sumGp = sumRevenue - sum.cogs;
  const sumColor = sumGp >= 0 ? "var(--green)" : "var(--red)";
  const sumGoodsRate = sumRevenue ? (sum.goods / sumRevenue) * 100 : null;
  const sumGrossGoodsRate = sum.grossSales ? (sum.goods / sum.grossSales) * 100 : null;
  const sumCostRate = sumRevenue ? (sum.cogs / sumRevenue) * 100 : null;
  const sumGpRate = sumRevenue ? (sumGp / sumRevenue) * 100 : null;
  const sumGrossGpRate = sumGrossRevenue ? (sumGp / sumGrossRevenue) * 100 : null;
  const waySummary = ["库存出库", "代发", "入仓送货", "刷单", "货款回收"]
    .filter((w) => sum.ways[w])
    .map((w) => `${w} ${sum.ways[w]}`)
    .join(" · ");
  const costParts = [
    `打包人工 <span class="mono">${fmtMoney(sum.labor)}</span>`,
    `耗材 <span class="mono">${fmtMoney(sum.material)}</span>`,
    ...(sum.other ? [`其他关联 <span class="mono">${fmtMoney(sum.other)}</span>`] : []),
    `快递费 <span class="mono">${fmtMoney(sum.express)}</span>`,
    ...(sum.brush ? [`刷单成本 <span class="mono">${fmtMoney(sum.brush)}</span>`] : []),
    ...(sum.fixed ? [`固定成本 <span class="mono">${fmtMoney(sum.fixed)}</span>`] : []),
  ];
  const exportRows = [];
  pt.innerHTML = `<thead><tr>
    <th data-key="name">商品${sortArrow("repProductTable", "name")}</th>
    <th data-key="_way">出库方式${sortArrow("repProductTable", "_way")}</th>
    <th data-key="qty" class="num">销量${sortArrow("repProductTable", "qty")}</th>
    <th data-key="weight_kg" class="num">重量(kg)${sortArrow("repProductTable", "weight_kg")}</th>
    <th data-key="amount" class="num">收入${sortArrow("repProductTable", "amount")}</th>
    <th data-key="cogs" class="num">总成本${sortArrow("repProductTable", "cogs")}</th>
    <th data-key="goods_cogs" class="num" title="商品本身的货款成本，不含快递、人工、包材">商品成本${sortArrow("repProductTable", "goods_cogs")}</th>
    <th class="num" title="货款占比 = 商品成本 ÷ 收入">货款占比</th>
    <th data-key="gross" class="num">毛利${sortArrow("repProductTable", "gross")}</th>
    <th class="num">毛利率</th></tr></thead><tbody>` +
    prodRows.map((p) => {
      const total = Number(p.total_cogs != null ? p.total_cogs : p.cogs) || 0;
      const settle = settleOf(p);   // 客户代收的关联结算（包材/人工/快递费）：成本里含它，收入也要含
      const rowAmt = Number(p.amount) || 0;
      const rowGross = Number(p.gross_sales) || rowAmt;
      const rowDeduc = rowGross - rowAmt;
      const gp = rowAmt + settle - total;
      const color = gp >= 0 ? "var(--green)" : "var(--red)";
      // 商品成本（纯货款）与货款占比：占比分母用本行展示的收入（含客户代收的关联结算）
      const goods = Number(p.goods_cogs) || 0;
      const rowRevenue = rowAmt + settle;
      const goodsRate = rowRevenue ? (goods / rowRevenue) * 100 : null;
      // 成本构成：代发行也要列出来（代发成本/商品成本 ＋ 打包人工 ＋ 耗材 ＋ 其他关联结算 ＋ 快递费）
      const splitText = costSplitText(p);
      const split = splitText ? `<div class="muted" style="font-size:11px;">${splitText}</div>` : "";
      // 出库方式：入仓 / 代发（别人发货，不扣本仓库存）/ 库存出库；
      // 下面再标一行「来源」：手动出库 / 聚水潭出库 / 导入出库（一眼看出这行是哪来的）
      const way = wayBadgeOf(p);
      const srcText = (p.source || "").trim();
      const wayCell = way + (srcText ? `<div class="muted" style="font-size:11px;">${esc(srcText)}</div>` : "");
      // 规格：同一商品可能按不同规格分行（如「大香芋头4.5斤3-5个」与「4.5斤2-3个」），
      // 不显示规格时两行看起来就是重复，必须显式标出来
      const specText = (p.spec || "").trim()
        ? `<div class="muted" style="font-size:12px;">规格 ${esc(p.spec)}</div>` : "";
      exportRows.push([
        p.name || "", p.spec || "", wayTextOf(p), p.source || "",
        Number(p.qty) || 0, p.unit || "", Number(p.weight_kg) || 0,
        Number(rowRevenue.toFixed(2)), Number(rowGross.toFixed(2)), Number(rowDeduc.toFixed(2)), Number(settle.toFixed(2)),
        Number(total.toFixed(2)), Number(goods.toFixed(2)), Number((Number(p.freight_fee) || 0).toFixed(2)),
        splitText, goodsRate == null ? "" : Number(goodsRate.toFixed(2)),
        Number(gp.toFixed(2)), gpRateOf(p) === "—" ? "" : gpRateOf(p).replace("%", ""),
      ]);
      return `<tr>
      <td>${esc(p.name)}${specText}${split}</td>
      <td>${wayCell}</td>
      <td class="num mono">${fmtNum(p.qty)}${p.unit ? esc(p.unit) : ""}</td>
      <td class="num mono">${fmtKg(p.weight_kg)}</td>
      <td class="num mono">${fmtMoney(rowRevenue)}${settle ? `<div class="muted" style="font-size:11px;" title="客户随货款一起付的包材/人工/快递费（成本里已含，收入侧也计一笔）">含代收 ${fmtMoney(settle)}</div>` : ""}${perPiece(rowRevenue, p.qty)}</td>
      <td class="num mono">${fmtMoney(total)}${perPiece(total, p.qty)}</td>
      <td class="num mono">${fmtMoney(goods)}${perPiece(goods, p.qty)}${(Number(p.freight_fee) || 0) ? `<div class="muted" style="font-size:11px;" title="本期该商品自己的入库单上的运费/装卸费/手续费：已计入批次成本、随销量结转，不重复扣毛利；原料被加工成其它商品时，费用随原料成本进成品毛利，不显示在成品行">本商品运卸费 ${fmtMoney(p.freight_fee)}</div>` : ""}</td>
      <td class="num muted">${goodsRate == null ? "—" : goodsRate.toFixed(1) + "%"}</td>
      <td class="num mono" style="color:${color}">${fmtMoney(gp)}${perPiece(gp, p.qty)}</td>
      <td class="num mono" style="color:${color}">${gpRateOf(p)}</td></tr>`;
    }).join("") + `</tbody>
    <tfoot><tr>
      <td>
        <b>${isFiltered ? "筛选合计" : "本期合计"}</b> <span class="muted">${prodRows.length} 个商品</span>
        ${waySummary ? `<div class="rep-foot-sub">${esc(waySummary)}</div>` : ""}
        <div class="rep-foot-sub">${costParts.join(" ＋ ")}</div>
      </td>
      <td></td>
      <td class="num mono"><b>${fmtNum(sum.qty)}</b></td>
      <td class="num mono">
        <b>${fmtKg(sum.weight)}</b>
        ${sum.qty && sum.weight ? `<div class="rep-foot-sub">${(sum.weight / sum.qty).toFixed(2)}kg/件</div>` : ""}
      </td>
      <td class="num mono">
        <b title="扣点后实收收入（含客户代收关联结算）">${fmtMoney(sumRevenue)}</b>
        <div class="rep-foot-sub" title="采购/销售收入（未扣点前原始金额）">采购收入(未扣点) ${fmtMoney(sum.grossSales)}</div>
        <div class="rep-foot-sub rep-foot-deduc" title="扣点产生金额 = 采购收入(未扣点) − 扣点后货款">扣点 ${fmtMoney(sumDeduction)}${sumDeducRate != null ? ` (${sumDeducRate.toFixed(2)}%)` : ""}</div>
        <div class="rep-foot-sub">${sum.qty ? `${fmtMoney(sumRevenue / sum.qty)}/件` : ""}${sum.settle ? `${sum.qty ? " · " : ""}含代收 ${fmtMoney(sum.settle)}` : ""}</div>
      </td>
      <td class="num mono">
        <b>${fmtMoney(sum.cogs)}</b>
        ${perPiece(sum.cogs, sum.qty)}
        ${sumCostRate != null ? `<div class="rep-foot-sub">占实收 ${sumCostRate.toFixed(1)}%</div>` : ""}
      </td>
      <td class="num mono">
        <b>${fmtMoney(sum.goods)}</b>
        ${perPiece(sum.goods, sum.qty)}
        ${sum.fee ? `<div class="rep-foot-sub">本商品运卸费 ${fmtMoney(sum.fee)}</div>` : ""}
      </td>
      <td class="num mono">
        <b>${sumGoodsRate == null ? "—" : sumGoodsRate.toFixed(1) + "%"}</b>
        ${sumGrossGoodsRate != null && Math.abs(sumDeduction) >= 0.005 ? `<div class="rep-foot-sub" title="商品成本 ÷ 采购收入(未扣点)">未扣点 ${sumGrossGoodsRate.toFixed(1)}%</div>` : ""}
      </td>
      <td class="num mono" style="color:${sumColor}">
        <b>${fmtMoney(sumGp)}</b>
        ${perPiece(sumGp, sum.qty)}
      </td>
      <td class="num mono" style="color:${sumColor}">
        <b>${sumGpRate == null ? "—" : sumGpRate.toFixed(1) + "%"}</b>
        ${sumGrossGpRate != null && Math.abs(sumDeduction) >= 0.005 ? `<div class="rep-foot-sub" title="毛利 ÷ (采购收入(未扣点) + 代收)，与单行毛利率同口径">未扣点 ${sumGrossGpRate.toFixed(1)}%</div>` : ""}
      </td>
    </tr></tfoot>`;
  pt._rows = prodRows;
  pt._render = renderReportGoods;   // 点表头排序 / 再输入关键词都只重渲染这张表
  REP_GOODS_EXPORT = {
    headers: ["商品名称", "规格", "出库方式", "来源", "销量", "单位", "重量(kg)", "收入",
      "采购收入(未扣点)", "扣点金额", "其中代收关联结算", "总成本", "商品成本", "本商品运卸费", "成本构成", "货款占比(%)", "毛利", "毛利率(%)"],
    rows: exportRows,
  };
  if (REP_SPEC_DATA || REP_CONS_DATA) renderSpecView();
}
/** 导出当前商品销售明细视图（当前关键词筛选 + 表头排序）为 CSV */
function repExportGoodsCsv() {
  const ex = REP_GOODS_EXPORT;
  if (!ex || !ex.rows || !ex.rows.length) return toast("当前没有可导出的商品明细（请先查询或调整筛选）");
  downloadCsvFile(`商品销售明细_${reportRangeTag()}.csv`, ex.headers, ex.rows);
  toast(`已导出 ${ex.rows.length} 行 CSV`);
}
function sharedGoodsFilters() {
  const business = $("repGoodsBusiness")?.value || "all";
  return { business, goodsOnly: !!$("repGoodsOnly")?.checked,
    excludeDelivery: business === "all" && !!$("repGoodsNoDelivery")?.checked };
}

function repApplyGoodsFilters() {
  const f = sharedGoodsFilters();
  const label = $("repGoodsNoDeliveryLabel");
  if (label) label.style.display = f.business === "all" ? "" : "none";
  renderReportGoods();
  if (REP_SPEC_VIEW === "consume") loadInventoryConsumption(false);
}

/** 清空商品及共享筛选 */
function clearRepGoodsKw() {
  const el = $("repGoodsKw");
  if (el) el.value = "";
  const business = $("repGoodsBusiness");
  if (business) business.value = "all";
  for (const id of ["repGoodsOnly", "repGoodsNoDelivery"]) if ($(id)) $(id).checked = false;
  repApplyGoodsFilters();
}

/** 下载 CSV（带 UTF-8 BOM，Excel 可直接双击打开不乱码）；headers/rows 均为二维数组或表头数组 */
function downloadCsvFile(filename, headers, rows, title) {
  const q = (v) => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
  const lines = [];
  if (title) lines.push(q(title));
  lines.push(headers.map(q).join(","));
  rows.forEach((r) => lines.push(r.map(q).join(",")));
  const blob = new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename.endsWith(".csv") ? filename : `${filename}.csv`;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
}

/** 报表导出的文件名时间后缀（取当前查询区间） */
function reportRangeTag() {
  const f = ($("repDateFrom") && $("repDateFrom").value) || "";
  const t = ($("repDateTo") && $("repDateTo").value) || "";
  return (f || t) ? [f || "最早", t || "最新"].join("_") : "全部";
}

let REP_SPEC_DATA = null;
let REP_SPEC_VIEW = "rank";       // "rank" 规格排行 | "day" 按日汇总 | "consume" 库存消耗排行
let REP_SPEC_TYPE = "all";        // "all" 全部 | "self" 自发 | "dropship" 代发
let REP_SPEC_EXPANDED = new Set();
let REP_SPEC_EXPORT = null;       // 当前视图导出的 { headers, rows }
let REP_CONS_DATA = null;         // 库存消耗排行数据（/report/inventory-consumption）
let REP_CONS_KEY = "";            // 消耗排行已加载的 区间+分仓 key
let REP_CONS_REQUEST = 0;
let REP_CONS_PENDING = "";
let REP_LEDGER_ITEMS = [];
let REP_CONSUME_KIND = "all";     // 库存消耗细分：all / 包材 / 快递费 / 商品库存 / 人工…
const CONS_KIND_ORDER = ["包材", "快递费", "商品库存", "人工"];

// 消耗类型在报表中与出库方式使用不同名称，搜索时兼容库存出库的叫法。
function consumeSearchText(it) {
  const aliases = it.kind === "商品库存" ? "库存出库 自发" : "";
  return `${it.name || ""} ${it.kind || ""} ${it.category || ""} ${it.unit || ""} ${aliases}`;
}

function consumeQueryKey() {
  const { from, to, whQs } = specQueryParts();
  return `${from}|${to}|${whQs}|${JSON.stringify(sharedGoodsFilters())}`;
}

function toggleConsumeLedger(index) {
  const id = `repConsumeDetail${index}`;
  const old = $(id);
  if (old) { old.remove(); return; }
  const row = $(`repConsumeRow${index}`);
  if (!row) return;
  row.insertAdjacentHTML("afterend", `<tr id="${id}"><td colspan="7"><div class="muted">正在读取流水…</div></td></tr>`);
  loadConsumeLedger(index);
}

async function loadConsumeLedger(index, cursor = null) {
  const row = $(`repConsumeDetail${index}`), item = REP_LEDGER_ITEMS[index];
  if (!row || !item) return;
  const key = consumeQueryKey();
  const { from, to, whQs } = specQueryParts();
  const params = new URLSearchParams({ product_name: item.name, category: item.category || "", product_unit: item.unit || "", ...(cursor || {}) });
  const more = row.querySelector("button");
  if (more) more.disabled = true;
  try {
    const d = await api(`/api/report/inventory-goods-ledger?date_from=${from}&date_to=${to}${whQs}&limit=100&${params}`);
    if (!row.isConnected || key !== consumeQueryKey()) return;
    const html = (d.items || []).map(r => `<tr><td>${esc(r.warehouse)}</td><td>${esc(r.date)}</td><td>${esc(r.code)}</td><td class="num">${Number(r.quantity).toLocaleString("zh-CN", { maximumFractionDigits: 4 })} ${esc(r.unit)}</td><td class="num">${Number(r.amount).toFixed(4)}</td><td class="num">${esc(r.id)}</td></tr>`).join("");
    const body = row.querySelector("tbody");
    if (body) body.insertAdjacentHTML("beforeend", html);
    else row.firstElementChild.innerHTML = `<p class="muted">逐笔扣减，金额保留四位小数。退货入库另计。</p><div class="table-wrap"><table class="basis-table"><thead><tr><th>分仓</th><th>日期</th><th>出库单</th><th class="num">数量</th><th class="num">金额</th><th class="num">流水 ID</th></tr></thead><tbody>${html || '<tr><td colspan="6" class="empty">无匹配流水</td></tr>'}</tbody></table></div><div class="ledger-more"></div>`;
    const footer = row.querySelector(".ledger-more");
    if (footer) {
      footer.innerHTML = (d.failed || []).length ? '<p>部分分仓读取失败。</p>' : "";
      if (d.next_cursor) {
        const button = document.createElement("button");
        button.className = "btn sm ghost";
        button.textContent = "加载下一页";
        button.onclick = () => loadConsumeLedger(index, d.next_cursor);
        footer.appendChild(button);
      }
    }
  } catch (e) {
    if (!row.isConnected) return;
    if (more) { more.disabled = false; more.textContent = "重试加载"; }
    else row.firstElementChild.innerHTML = `<p class="empty">流水读取失败：${esc(e.message)}</p>`;
  }
}

function repSpecSetView(v) {
  REP_SPEC_VIEW = v || "rank";
  REP_SPEC_EXPANDED.clear();
  document.querySelectorAll("#repSpecViewSeg .seg-item").forEach((b) =>
    b.classList.toggle("active", b.dataset.view === REP_SPEC_VIEW));
  const typeSeg = $("repSpecTypeSeg");
  if (typeSeg) typeSeg.style.display = REP_SPEC_VIEW === "consume" ? "none" : "";
  const kindSeg = $("repConsumeKindSeg");
  if (kindSeg) kindSeg.style.display = REP_SPEC_VIEW === "consume" ? "" : "none";
  const subSeg = $("repConsumeSubSeg");
  if (subSeg && REP_SPEC_VIEW !== "consume") subSeg.style.display = "none";
  const scopeEl = $("repConsumeFollow");
  if (scopeEl) scopeEl.style.display = REP_SPEC_VIEW === "consume" ? "" : "none";
  const titleEl = $("repSpecTitle");
  if (titleEl) titleEl.textContent = REP_SPEC_VIEW === "consume" ? "库存消耗排行" : "规格出库排行";
  renderSpecView();
  if (REP_SPEC_VIEW === "consume") loadInventoryConsumption(false);
}

function repConsumeSetKind(k) {
  REP_CONSUME_KIND = k || "all";
  renderSpecView();
}

function repSpecSetType(t) {
  REP_SPEC_TYPE = t || "all";
  REP_SPEC_EXPANDED.clear();
  document.querySelectorAll("#repSpecTypeSeg .seg-item").forEach((b) =>
    b.classList.toggle("active", b.dataset.type === REP_SPEC_TYPE));
  renderSpecView();
}

function repSpecToggle(key) {
  if (REP_SPEC_EXPANDED.has(key)) REP_SPEC_EXPANDED.delete(key);
  else REP_SPEC_EXPANDED.add(key);
  renderSpecView();
}

/** 规格出库排行 & 按日汇总：替代原横向 49 列大矩阵，自动联动上方 #repGoodsKw 筛选 */
async function renderSalesBySpec(from, to, whQs) {
  const t = $("repSpecTable");
  if (!t) return;
  try {
    const d = await api(`/api/report/sales-by-spec?date_from=${from || ""}&date_to=${to || ""}${whQs || ""}`);
    REP_SPEC_DATA = d || { specs: [], rows: [], totals: {} };
    REP_SPEC_EXPANDED.clear();
    renderSpecView();
  } catch (e) {
    REP_SPEC_DATA = null;
    const sb = $("repSpecSumBar");
    if (sb) sb.style.display = "none";
    if (REP_SPEC_VIEW !== "consume") t.innerHTML = `<tr><td class="empty">加载失败：${esc(e.message)}</td></tr>`;
  }
  if (REP_SPEC_VIEW === "consume") await loadInventoryConsumption(true);
}

/** 当前报表查询区间的 日期+分仓 串（与 loadReport 请求参数同口径） */
function specQueryParts() {
  const from = ($("repDateFrom") && $("repDateFrom").value) || "";
  const to = ($("repDateTo") && $("repDateTo").value) || "";
  const whQs = REP_SCOPE === "all" ? "&wh=all" : (REP_WH ? `&wh=${encodeURIComponent(REP_WH)}` : "");
  return { from, to, whQs };
}

/** 库存消耗排行：按需加载「关联结算」扣减的库存商品（出库关联结算 + 入仓随货包材） */
async function loadInventoryConsumption(force) {
  const { from, to, whQs } = specQueryParts();
  const filters = sharedGoodsFilters();
  const key = consumeQueryKey();
  if (!force && REP_CONS_DATA && REP_CONS_KEY === key) {
    if (REP_SPEC_VIEW === "consume") renderSpecView();
    return;
  }
  if (!force && REP_CONS_PENDING === key) return;
  const request = ++REP_CONS_REQUEST;
  REP_CONS_PENDING = key;
  const t = $("repSpecTable");
  if (t && REP_SPEC_VIEW === "consume" && !REP_CONS_DATA) {
    t.innerHTML = `<tr><td class="empty">正在汇总库存消耗排行…</td></tr>`;
  }
  try {
    const d = await api(`/api/report/inventory-consumption?date_from=${from || ""}&date_to=${to || ""}${whQs}&business=${filters.business}&goods_only=${filters.goodsOnly}&exclude_delivery=${filters.excludeDelivery}`);
    if (request !== REP_CONS_REQUEST) return;
    REP_CONS_DATA = d || { items: [], totals: {} };
    REP_CONS_KEY = key;
  } catch (e) {
    if (request !== REP_CONS_REQUEST) return;
    REP_CONS_DATA = null;
    REP_CONS_KEY = "";
    if (REP_SPEC_VIEW === "consume") {
      const sb = $("repSpecSumBar");
      if (sb) sb.style.display = "none";
      if (t) t.innerHTML = `<tr><td class="empty">库存消耗排行加载失败：${esc(e.message)}</td></tr>`;
    }
    return;
  } finally {
    if (request === REP_CONS_REQUEST) REP_CONS_PENDING = "";
  }
  if (REP_SPEC_VIEW === "consume") renderSpecView();
}

/** 库存消耗排行视图：列出关联结算所关联的库存商品，按被扣减数量排行（附平均成本、总金额） */
function repConsumeSetSub(code) {
  REP_CONSUME_SUB = code || "all";
  if (REP_CONSUME_SUB !== "all" && REP_CONSUME_KIND !== "包材") {
    REP_CONSUME_KIND = "包材";
  }
  renderSpecView();
}

function renderConsumeView() {
  const t = $("repSpecTable");
  const sb = $("repSpecSumBar");
  const kindSeg = $("repConsumeKindSeg");
  const subSeg = $("repConsumeSubSeg");
  if (!t) return;
  const d = REP_CONS_DATA;
  if (!d) {
    if (sb) sb.style.display = "none";
    if (kindSeg) { kindSeg.style.display = "none"; kindSeg.innerHTML = ""; }
    if (subSeg) { subSeg.style.display = "none"; subSeg.innerHTML = ""; }
    t.innerHTML = `<tr><td class="empty">正在汇总库存消耗排行…</td></tr>`;
    REP_SPEC_EXPORT = null;
    return;
  }
  const allItems = d.items || [];
  const kindCounts = {};
  for (const it of allItems) { const k = it.kind || "其他"; kindCounts[k] = (kindCounts[k] || 0) + 1; }
  const kinds = Object.keys(kindCounts).sort((a, b) => {
    const ia = CONS_KIND_ORDER.indexOf(a), ib = CONS_KIND_ORDER.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
  });
  if (REP_CONSUME_KIND !== "all" && !kinds.includes(REP_CONSUME_KIND)) REP_CONSUME_KIND = "all";
  if (REP_CONSUME_KIND !== "all" && REP_CONSUME_KIND !== "包材") REP_CONSUME_SUB = "all";
  if (kindSeg) {
    kindSeg.style.display = "";
    kindSeg.innerHTML =
      `<button class="seg-item${REP_CONSUME_KIND === "all" ? " active" : ""}" onclick="REP_CONSUME_SUB='all';repConsumeSetKind('all')">全部</button>` +
      kinds.map((k) => `<button class="seg-item${REP_CONSUME_KIND === k ? " active" : ""}" onclick="if('${esc(k)}'!=='包材')REP_CONSUME_SUB='all';repConsumeSetKind('${esc(k)}')">${esc(k)} <span class="muted" style="font-weight:400;">${kindCounts[k]}</span></button>`).join("");
  }

  // 包材二级分组快捷胶囊（纸箱 / 泡沫箱 / 冰袋冷媒 / 保温材料… 直接看数量与金额）
  const matGroups = Array.isArray(d.material_groups) ? d.material_groups : [];
  const showMatSubs = matGroups.length > 0 && (REP_CONSUME_KIND === "包材" || REP_CONSUME_KIND === "all");
  if (subSeg) {
    if (showMatSubs) {
      const matTotalAmt = matGroups.reduce((a, g) => a + (Number(g.amount) || 0), 0);
      subSeg.style.display = "";
      subSeg.innerHTML =
        `<span class="muted" style="font-size:12px;font-weight:600;">包材细分：</span>` +
        `<button type="button" class="rep-sub-pill${REP_CONSUME_SUB === "all" ? " active" : ""}" onclick="repConsumeSetSub('all')">全部包材 <span class="pill-sub">${fmtMoney(matTotalAmt)}</span></button>` +
        matGroups.map((g) => {
          const qTxt = g.primary_quantity != null ? `${fmtNum(g.primary_quantity)}${g.primary_unit || ""}` : "";
          return `<button type="button" class="rep-sub-pill${REP_CONSUME_SUB === g.code ? " active" : ""}" onclick="repConsumeSetSub('${esc(g.code)}')" title="${esc(g.name)} · ${g.item_count || 0}种">${esc(g.name)} <span class="pill-sub">${qTxt ? esc(qTxt) + " · " : ""}${fmtMoney(g.amount)}</span></button>`;
        }).join("");
    } else {
      subSeg.style.display = "none";
      subSeg.innerHTML = "";
    }
  }

  let kindFiltered = REP_CONSUME_KIND === "all"
    ? allItems
    : allItems.filter((it) => (it.kind || "其他") === REP_CONSUME_KIND);
  if (REP_CONSUME_SUB !== "all") {
    kindFiltered = kindFiltered.filter((it) => (it.sub_category_code || "") === REP_CONSUME_SUB);
  }

  const kwEl = $("repSpecKw");
  const kw = ((kwEl && kwEl.value) || "").trim();
  const kws = splitSearchKeywords(kw);
  const items = (kws.length
    ? kindFiltered.filter((it) => searchHit(
        `${consumeSearchText(it)} ${it.sub_category_name || ""}`, kws,
        [it.kind || "", it.sub_category_name || "", ...(it.kind === "商品库存" ? ["库存出库", "自发"] : []), ...prodCatsOf(it)]))
    : kindFiltered
  ).slice().sort((a, b) => {
    if (REP_CONSUME_KIND === "all") {
      const ia = CONS_KIND_ORDER.indexOf(a.kind), ib = CONS_KIND_ORDER.indexOf(b.kind);
      const dd = (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
      if (dd) return dd;
    }
    return (Number(b.qty) || 0) - (Number(a.qty) || 0) || (Number(b.amount) || 0) - (Number(a.amount) || 0);
  });

  const listAmt = items.reduce((a, it) => a + (Number(it.amount_raw ?? it.amount) || 0), 0);
  const listMoves = items.reduce((a, it) => a + (Number(it.movement_count) || 0), 0);
  const unitSum = typeof summarizeUnitQuantitiesClient === "function"
    ? summarizeUnitQuantitiesClient(items)
    : { single: null, text: "—", list: [] };
  const weightedAvgTxt = unitSum.single && unitSum.single.qty > 0
    ? `¥${(listAmt / unitSum.single.qty).toFixed(4)}/${unitSum.single.unit}`
    : "";

  const kindBreak = kinds.map((k) => {
    const arr = allItems.filter((it) => (it.kind || "其他") === k);
    const amt = arr.reduce((a, it) => a + (Number(it.amount_raw ?? it.amount) || 0), 0);
    return `${k} ${fmtMoney(amt)}`;
  }).join(" · ");
  const salesCost = d.sales_goods_cost;
  const stockMovementCost = allItems.filter((it) => it.kind === "商品库存")
    .reduce((sum, it) => sum + (Number(it.amount) || 0), 0);
  const costDifference = Number(salesCost) - stockMovementCost;

  if (sb) {
    sb.style.display = "";
    sb.innerHTML =
      `<span>消耗项 <b>${items.length}</b>${(kws.length || REP_CONSUME_KIND !== "all" || REP_CONSUME_SUB !== "all") ? ` / 共 ${allItems.length} 项` : " 项"}</span>` +
      `<span>数量合计 <b style="color:var(--primary)">${esc(unitSum.text)}</b>${weightedAvgTxt ? ` <span class="muted">(加权均价 ${esc(weightedAvgTxt)})</span>` : ""}</span>` +
      `<span>消耗总金额 <b style="color:var(--red)">${fmtMoney(listAmt)}</b></span>` +
      `<span>扣减流水 <b>${fmtNum(listMoves)}</b> 笔</span>` +
      (salesCost != null ? `<span>本范围销售商品成本 <b>${fmtMoney(salesCost)}</b> · 商品库存流水 ${fmtMoney(stockMovementCost)} · 差额 ${fmtMoney(costDifference)}</span>` : "") +
      (sharedGoodsFilters().goodsOnly ? `<span class="muted">已排除包材、人工、快递及未分类。 ${Object.entries(d.excluded || {}).map(([k,v]) => `${esc(k)} ${fmtMoney(v.amount)}`).join(" · ")}</span>` : "") +
      ((d.failed || []).length ? `<span style="color:var(--red);">部分仓库读取失败，合计不完整</span>` : "") +
      (kindBreak ? `<span class="muted" style="font-size:12px;">按类别：${kindBreak}</span>` : "") +
      '<span class="muted" style="margin-left:auto;font-size:12px;">按库存流水日期和金额统计</span>';
  }
  if (!items.length) {
    t.innerHTML = `<tr><td class="empty">${allItems.length ? "没有匹配的库存消耗记录，请调整上方关键词或消耗分类" : "本期没有库存消耗记录"}</td></tr>`;
    REP_SPEC_EXPORT = null;
    return;
  }
  const totalAmt = listAmt;
  const baseAmt = totalAmt || 1;
  REP_LEDGER_ITEMS = items;
  const exportRows = [];
  const bodyHtml = items.map((it, idx) => {
    const rank = idx + 1;
    const rankCls = rank <= 3 ? ` rank-${rank}` : "";
    const qty = Number(it.qty) || 0;
    const amt = Number(it.amount) || 0;
    const avg = Number(it.avg_cost) || 0;
    const unit = it.unit || "";
    const pct = (amt / baseAmt) * 100;
    const kind = it.kind || "其他";
    const subName = (it.sub_category_name || "").trim();
    const rawCat = (it.category || "").trim();
    const showRaw = rawCat && rawCat !== kind && !kind.includes(rawCat);
    const kindHtml = esc(kind)
      + (subName ? ` <span class="pt-tag tag-mat">${esc(subName)}</span>` : "")
      + (showRaw ? `<div class="muted" style="font-size:11px;">${esc(rawCat)}</div>` : "");
    exportRows.push([rank, it.name || "", kind, subName || (showRaw ? rawCat : ""), qty, unit, avg, amt]);
    let detail = "";
    if (sharedGoodsFilters().business === "stock" && sharedGoodsFilters().goodsOnly && it.kind === "商品库存") {
      detail = ` <button class="btn sm ghost" onclick="toggleConsumeLedger(${idx})">流水</button>`;
    } else if (kind === "包材" && typeof openMaterialLedgerModal === "function") {
      detail = ` <button class="btn sm ghost" onclick="openMaterialLedgerModal('${esc(it.sub_category_code || "")}','${esc(it.name || "")}','${esc(it.name || "")}')">流水</button>`;
    }
    return `<tr id="repConsumeRow${idx}">
      <td><span class="rank-num${rankCls}">${rank}</span></td>
      <td><b>${esc(it.name || "")}</b>${detail}</td>
      <td>${kindHtml}</td>
      <td class="num mono"><b>${fmtNum(qty)}</b> ${esc(unit)}</td>
      <td class="num mono">${avg ? `${fmtMoney(avg)}/${esc(unit)}` : "—"}</td>
      <td class="num mono"><b>${fmtMoney(amt)}</b></td>
      <td class="mono"><span class="grp-pct-bar"><i style="width:${Math.max(2, pct).toFixed(1)}%;background:var(--amber)"></i></span>${pct.toFixed(1)}%</td>
    </tr>`;
  }).join("");
  t.innerHTML = `<thead><tr>
    <th style="width:48px;">#</th>
    <th>库存商品 / 费用项</th>
    <th>分类 / 耗材分组</th>
    <th class="num">消耗量</th>
    <th class="num">平均成本</th>
    <th class="num">总金额</th>
    <th style="width:130px;">金额占比</th>
  </tr></thead><tbody>${bodyHtml}</tbody>
  <tfoot><tr>
    <td></td>
    <td><b>合计</b> <span class="muted">${items.length} 项 · ${fmtNum(listMoves)} 笔流水</span></td>
    <td></td>
    <td class="num mono"><b style="color:var(--primary)">${esc(unitSum.text)}</b></td>
    <td class="num mono muted" style="font-size:12px;">${weightedAvgTxt ? esc(weightedAvgTxt) : "同单位可算加权均价"}</td>
    <td class="num mono"><b>${fmtMoney(totalAmt)}</b></td>
    <td class="mono">100.0%</td>
  </tr></tfoot>`;
  REP_SPEC_EXPORT = {
    headers: ["排名", "库存商品/费用项", "分类", "耗材分组/原始分类", "扣减数量", "单位", "平均成本", "总金额"],
    rows: exportRows,
  };
}

/** 导出当前规格出库视图（规格排行 / 按日汇总 / 库存消耗排行，含当前筛选）为 CSV */
function repExportSpecCsv() {
  const ex = REP_SPEC_EXPORT;
  if (!ex || !ex.rows || !ex.rows.length) return toast("当前没有可导出的数据（请先查询或调整筛选）");
  const viewName = REP_SPEC_VIEW === "consume" ? "库存消耗排行" : (REP_SPEC_VIEW === "day" ? "规格出库按日汇总" : "规格出库排行");
  downloadCsvFile(`${viewName}_${reportRangeTag()}.csv`, ex.headers, ex.rows);
  toast(`已导出 ${ex.rows.length} 行 CSV`);
}

function renderSpecView() {
  const t = $("repSpecTable");
  const sb = $("repSpecSumBar");
  if (!t) return;
  if (REP_SPEC_VIEW === "consume") {
    if (REP_CONS_KEY !== consumeQueryKey()) {
      t.innerHTML = `<tr><td class="empty">正在汇总库存消耗排行…</td></tr>`;
      if (sb) sb.style.display = "none";
      REP_SPEC_EXPORT = null;
      loadInventoryConsumption(false);
    } else renderConsumeView();
    return;
  }
  const d = REP_SPEC_DATA;
  if (!d) {
    if (sb) sb.style.display = "none";
    t.innerHTML = `<tr><td class="empty">正在加载规格出库数据…</td></tr>`;
    REP_SPEC_EXPORT = null;
    return;
  }
  const allSpecs = d.specs || [];
  const rows = d.rows || [];
  const tot = d.totals || {};

  if (!rows.length || !allSpecs.length) {
    if (sb) sb.style.display = "none";
    t.innerHTML = `<tr><td class="empty">本期无出库</td></tr>`;
    REP_SPEC_EXPORT = null;
    return;
  }

  const kwEl = $("repSpecKw");
  const kw = ((kwEl && kwEl.value) || "").trim();
  const kws = splitSearchKeywords(kw);

  const specMatches = (s) => {
    const qty = Number(s.qty) || 0;
    const dropQty = Number(s.dropship_qty) || 0;
    const selfQty = Math.max(0, qty - dropQty);
    if (REP_SPEC_TYPE === "self" && selfQty <= 0) return false;
    if (REP_SPEC_TYPE === "dropship" && dropQty <= 0) return false;
    if (kws.length) {
      const wayText = dropQty > 0 ? (selfQty > 0 ? "自发 代发" : "纯代发 代发") : "自发 库存出库";
      if (!searchHit(`${s.name || ""} ${wayText}`, kws, [wayText, ...prodCatsOf(s.product_id, s.name, s.category)])) return false;
    }
    return true;
  };

  const specs = allSpecs.filter(specMatches).sort((a, b) => (Number(b.orders) || 0) - (Number(a.orders) || 0));
  const specSet = new Set(specs.map((s) => s.name));
  const daysCount = Number(tot.days) || rows.length || 1;

  // 汇总条
  const totQty = Number(tot.qty) || 0;
  const totDropQty = Number(tot.dropship_qty) || 0;
  const totSelfQty = Math.max(0, totQty - totDropQty);
  const dropRate = totQty ? ((totDropQty / totQty) * 100).toFixed(1) : "0.0";
  const filtOrders = specs.reduce((a, s) => a + (Number(s.orders) || 0), 0);
  if (sb) {
    sb.style.display = "";
    sb.innerHTML =
      `<span>统计 <b>${daysCount} 天</b></span>` +
      `<span>出库 <b>${fmtNum(tot.orders || 0)} 单</b> · ${allSpecs.length} 种规格</span>` +
      `<span>自发 <b>${fmtNum(totSelfQty)}</b> / 代发 <b style="color:var(--green)">${fmtNum(totDropQty)}</b> (${dropRate}%)</span>` +
      (Number(tot.dropship_cogs) ? `<span>代发成本 <b style="color:var(--red)">${fmtMoney(tot.dropship_cogs)}</b></span>` : "") +
      (Number(tot.amount) ? `<span>出库金额 <b>${fmtMoney(tot.amount)}</b></span>` : "") +
      (kws.length || REP_SPEC_TYPE !== "all"
        ? `<span>当前筛选 <b>${specs.length}</b> 种规格 / <b>${fmtNum(filtOrders)} 单</b></span>`
        : "") +
      `<span class="muted" style="margin-left:auto;font-size:12px;">含全部出库单（不区分是否已收款）</span>`;
  }

  // ---- 视图 1：规格排行（默认） ----
  if (REP_SPEC_VIEW === "rank") {
    const multiDay = daysCount > 1;
    const cols = multiDay ? 8 : 6;
    if (!specs.length) {
      t.innerHTML = `<tr><td colspan="${cols}" class="empty">没有匹配的规格，试试调整筛选条件</td></tr>`;
      REP_SPEC_EXPORT = null;
      return;
    }
    const baseOrders = filtOrders || 1;
    // 预先按日期正序排列，用于迷你趋势图
    const rowsAsc = [...rows].sort((a, b) => (a.date > b.date ? 1 : -1));
    const sumQty = specs.reduce((a, s) => a + (Number(s.qty) || 0), 0);
    const sumDropQty = specs.reduce((a, s) => a + (Number(s.dropship_qty) || 0), 0);

    let bodyHtml = "";
    const exportRows = [];
    specs.forEach((s, idx) => {
      const rank = idx + 1;
      const rankCls = rank <= 3 ? ` rank-${rank}` : "";
      const orders = Number(s.orders) || 0;
      const qty = Number(s.qty) || 0;
      const dropQty = Number(s.dropship_qty) || 0;
      const selfQty = Math.max(0, qty - dropQty);
      const pct = (orders / baseOrders) * 100;
      exportRows.push([
        rank, s.name || "", orders, qty, s.unit || "", Number(pct.toFixed(1)), selfQty, dropQty,
        ...(multiDay ? [Number((orders / daysCount).toFixed(1))] : []),
      ]);
      const wayHtml = dropQty > 0
        ? (selfQty > 0
          ? `<span class="badge adjust">自发 ${fmtNum(selfQty)}</span> <span class="badge income">代发 ${fmtNum(dropQty)}</span>`
          : `<span class="badge income">纯代发</span>`)
        : `<span class="badge adjust">自发</span>`;

      let sparkHtml = "";
      if (multiDay) {
        const series = rowsAsc.map((r) => {
          const c = r.cells && r.cells[s.name];
          return { date: r.date, orders: c ? (Number(c.orders) || 0) : 0 };
        });
        const maxV = Math.max(1, ...series.map((x) => x.orders));
        const bars = series.slice(-24).map((x) => {
          const h = x.orders ? Math.max(3, Math.round((x.orders / maxV) * 18)) : 2;
          const op = x.orders ? "" : "opacity:0.2;";
          return `<i style="height:${h}px;${op}" title="${esc(x.date)}：${x.orders} 单"></i>`;
        }).join("");
        sparkHtml = `<span class="spec-spark">${bars}</span>`;
      }

      const expKey = "s:" + s.name;
      const isExp = REP_SPEC_EXPANDED.has(expKey);
      const rowClick = multiDay ? `onclick="repSpecToggle('${esc(expKey)}')"` : "";
      const rowCls = multiDay ? `class="grp-row"` : "";
      const rowTitle = multiDay ? `title="点击展开该规格按日明细"` : "";

      bodyHtml += `<tr ${rowCls} ${rowClick} ${rowTitle}>
        <td><span class="rank-num${rankCls}">${rank}</span></td>
        <td><b>${esc(s.name)}</b></td>
        <td class="num mono"><b>${fmtNum(orders)}</b> 单</td>
        <td class="num mono">${fmtNum(qty)}${esc(s.unit || "")}</td>
        <td class="mono"><span class="grp-pct-bar"><i style="width:${Math.max(2, pct).toFixed(1)}%;background:var(--primary)"></i></span>${pct.toFixed(1)}%</td>
        <td>${wayHtml}</td>
        ${multiDay ? `<td class="num mono muted">${(orders / daysCount).toFixed(1)} 单/天</td>` : ""}
        ${multiDay ? `<td class="right">${sparkHtml} <span class="muted" style="font-size:11.5px;margin-left:6px;">${isExp ? "收起 ▴" : "明细 ▾"}</span></td>` : ""}
      </tr>`;

      if (multiDay && isExp) {
        const dayItems = rows
          .map((r) => ({ date: r.date, cell: r.cells && r.cells[s.name] }))
          .filter((x) => x.cell && (Number(x.cell.orders) || 0) > 0)
          .sort((a, b) => (a.date < b.date ? 1 : -1));
        bodyHtml += `<tr class="grp-sub-row"><td colspan="${cols}">
          <div class="subtable"><table>
            <thead><tr><th>日期</th><th class="num">单数</th><th class="num">数量</th><th class="num">其中代发</th></tr></thead>
            <tbody>${dayItems.map((x) => `<tr>
              <td class="mono">${esc(x.date)}</td>
              <td class="num mono"><b>${fmtNum(x.cell.orders)}</b> 单</td>
              <td class="num mono">${fmtNum(x.cell.qty)}${esc(x.cell.unit || s.unit || "")}</td>
              <td class="num mono">${x.cell.dropship_qty ? `<span style="color:var(--green)">${fmtNum(x.cell.dropship_qty)}</span>` : "—"}</td>
            </tr>`).join("")}</tbody>
          </table></div>
        </td></tr>`;
      }
    });

    t.innerHTML = `<thead><tr>
      <th style="width:48px;">#</th>
      <th>规格名称</th>
      <th class="num">单数</th>
      <th class="num">数量</th>
      <th style="width:130px;">单数占比</th>
      <th>发货方式</th>
      ${multiDay ? `<th class="num">日均</th><th class="right">趋势 / 按日</th>` : ""}
    </tr></thead><tbody>${bodyHtml}</tbody>
    <tfoot><tr>
      <td></td>
      <td><b>合计</b> <span class="muted">${specs.length} 种规格</span></td>
      <td class="num mono"><b>${fmtNum(filtOrders)} 单</b></td>
      <td class="num mono"><b>${fmtNum(sumQty)}</b></td>
      <td class="mono"><b>100%</b></td>
      <td class="muted" style="font-size:12px;">自发 ${fmtNum(Math.max(0, sumQty - sumDropQty))} · 代发 ${fmtNum(sumDropQty)}</td>
      ${multiDay ? `<td class="num mono"><b>${(filtOrders / daysCount).toFixed(1)} 单/天</b></td><td></td>` : ""}
    </tr></tfoot>`;
    REP_SPEC_EXPORT = {
      headers: ["排名", "规格名称", "单数", "数量", "单位", "单数占比(%)", "自发数量", "代发数量",
        ...(multiDay ? ["日均单数"] : [])],
      rows: exportRows,
    };
    return;
  }

  // ---- 视图 2：按日汇总 ----
  const rowsDesc = [...rows].sort((a, b) => (a.date < b.date ? 1 : -1));
  let bodyHtml = "";
  let sumOrd = 0, sumQty = 0, sumAmt = 0, sumDropQ = 0, sumDropC = 0;
  const exportRows = [];

  rowsDesc.forEach((r) => {
    const cells = r.cells || {};
    const daySpecs = Object.entries(cells)
      .filter(([name, c]) => specSet.has(name) && c && (Number(c.orders) || 0) > 0)
      .map(([name, c]) => ({ name, orders: Number(c.orders) || 0, qty: Number(c.qty) || 0, unit: c.unit || "", dropship_qty: Number(c.dropship_qty) || 0 }))
      .sort((a, b) => b.orders - a.orders);

    const isFiltered = kws.length > 0 || REP_SPEC_TYPE !== "all";
    if (isFiltered && !daySpecs.length) return;

    const dOrders = isFiltered ? daySpecs.reduce((a, x) => a + x.orders, 0) : (Number(r.orders) || 0);
    const dQty = isFiltered ? daySpecs.reduce((a, x) => a + x.qty, 0) : (Number(r.qty) || 0);
    const dDropQ = isFiltered ? daySpecs.reduce((a, x) => a + x.dropship_qty, 0) : (Number(r.dropship_qty) || 0);
    const dSelfQ = Math.max(0, dQty - dDropQ);
    const dAmt = Number(r.amount) || 0;
    const dDropC = Number(r.dropship_cogs) || 0;

    sumOrd += dOrders; sumQty += dQty; sumAmt += dAmt; sumDropQ += dDropQ; sumDropC += dDropC;

    const topChips = daySpecs.slice(0, 3).map((x) =>
      `<span class="spec-chip">${esc(x.name)} <b>${fmtNum(x.orders)}单</b></span>`
    ).join("") + (daySpecs.length > 3 ? `<span class="muted" style="font-size:11.5px;">+${daySpecs.length - 3}种</span>` : "");
    exportRows.push([
      r.date || "", dOrders, dQty, dSelfQ, dDropQ,
      isFiltered ? "" : Number(dAmt.toFixed(2)),
      (!isFiltered && dDropC) ? Number(dDropC.toFixed(2)) : "",
      daySpecs.slice(0, 3).map((x) => `${x.name} ${x.orders}单`).join("、"),
    ]);

    const expKey = "d:" + r.date;
    const isExp = REP_SPEC_EXPANDED.has(expKey);
    bodyHtml += `<tr class="grp-row" onclick="repSpecToggle('${esc(expKey)}')" title="点击展开当日全部规格明细">
      <td class="mono"><b>${esc(r.date)}</b></td>
      <td class="num mono"><b>${fmtNum(dOrders)}</b> 单</td>
      <td class="num mono">${fmtNum(dQty)}</td>
      <td class="mono" style="font-size:12px;">自发 ${fmtNum(dSelfQ)}${dDropQ ? ` · <span style="color:var(--green)">代发 ${fmtNum(dDropQ)}</span>` : ""}</td>
      <td class="num mono">${isFiltered ? "—" : fmtMoney(dAmt)}</td>
      <td class="num mono" style="color:var(--red)">${(!isFiltered && dDropC) ? fmtMoney(dDropC) : "—"}</td>
      <td><div class="spec-top-chips">${topChips || '<span class="muted">—</span>'}</div></td>
      <td class="right"><span class="muted" style="font-size:12px;">${isExp ? "收起 ▴" : `展开 (${daySpecs.length}) ▾`}</span></td>
    </tr>`;

    if (isExp) {
      const dayBase = dOrders || 1;
      bodyHtml += `<tr class="grp-sub-row"><td colspan="8">
        <div class="subtable"><table>
          <thead><tr><th style="width:44px;">#</th><th>规格名称</th><th class="num">单数</th><th class="num">数量</th><th style="width:120px;">当日占比</th><th class="num">其中代发</th></tr></thead>
          <tbody>${daySpecs.map((x, i) => {
            const p = (x.orders / dayBase) * 100;
            return `<tr>
              <td class="mono muted">${i + 1}</td>
              <td><b>${esc(x.name)}</b></td>
              <td class="num mono"><b>${fmtNum(x.orders)}</b> 单</td>
              <td class="num mono">${fmtNum(x.qty)}${esc(x.unit)}</td>
              <td class="mono"><span class="grp-pct-bar"><i style="width:${Math.max(2, p).toFixed(1)}%;background:var(--primary)"></i></span>${p.toFixed(1)}%</td>
              <td class="num mono">${x.dropship_qty ? `<span style="color:var(--green)">${fmtNum(x.dropship_qty)}</span>` : "—"}</td>
            </tr>`;
          }).join("")}</tbody>
        </table></div>
      </td></tr>`;
    }
  });

  if (!bodyHtml) {
    t.innerHTML = `<tr><td colspan="8" class="empty">没有匹配的按日出库记录</td></tr>`;
    REP_SPEC_EXPORT = null;
    return;
  }

  const isFiltered = kws.length > 0 || REP_SPEC_TYPE !== "all";
  t.innerHTML = `<thead><tr>
    <th>日期</th>
    <th class="num">当日单数</th>
    <th class="num">当日数量</th>
    <th>自发 / 代发</th>
    <th class="num">当日金额</th>
    <th class="num">代发成本</th>
    <th>当日热门规格 (Top 3)</th>
    <th class="right" style="width:96px;"></th>
  </tr></thead><tbody>${bodyHtml}</tbody>
  <tfoot><tr>
    <td><b>合计</b></td>
    <td class="num mono"><b>${fmtNum(sumOrd)} 单</b></td>
    <td class="num mono"><b>${fmtNum(sumQty)}</b></td>
    <td class="muted" style="font-size:12px;">自发 ${fmtNum(Math.max(0, sumQty - sumDropQ))} · 代发 ${fmtNum(sumDropQ)}</td>
    <td class="num mono"><b>${isFiltered ? "—" : fmtMoney(sumAmt)}</b></td>
    <td class="num mono" style="color:var(--red)"><b>${(!isFiltered && sumDropC) ? fmtMoney(sumDropC) : "—"}</b></td>
    <td colspan="2"></td>
  </tr></tfoot>`;
  REP_SPEC_EXPORT = {
    headers: ["日期", "当日单数", "当日数量", "自发数量", "代发数量", "当日金额", "代发成本", "当日热门规格(Top3)"],
    rows: exportRows,
  };
}

/* 报表分区 tab：利润表 / 现金流量表 / 余额表 / 支出 / 商品 / 流水（日期条件常驻，作用于所有分区） */
let REP_BASIS_REQUEST = 0;
let REP_BASIS_CONTROLLER = null;
async function loadFinancialBasis(ctx, seq) {
  const el = $("repBasisContent");
  if (!el) return;
  const request = ++REP_BASIS_REQUEST;
  REP_BASIS_CONTROLLER?.abort();
  const controller = REP_BASIS_CONTROLLER = new AbortController();
  const { from, to, whQs } = ctx;
  el.innerHTML = '<p class="muted">正在核对业务金额…</p>';
  try {
    const data = await repFetch(`/api/report/basis?date_from=${from}&date_to=${to}${whQs}`, 20000, controller);
    if (request !== REP_BASIS_REQUEST || seq !== REP_REQ_SEQ || ctx.key !== REP_CTX_KEY) return false;
    const rows = data.warehouses || [];
    const range = $("repRangeHint");
    if (range && !REP_COMPACT_DATA && !REP_FULL_SUMMARY_LOADED) {
      const scope = ctx.all ? `全仓合计（${rows.length} 个分仓）` : rows[0]?.warehouse?.name || "单仓";
      range.textContent = `统计区间 ${from || "最早"} ~ ${to || "最新"} · ${scope}`;
    }
    const labels = { stock: "正常库存出库", dropship: "正常代发", brush: "刷单", recovery: "货款回收" };
    const sales = rows.flatMap(w => (w.sales || []).map(r => ({ ...r, warehouse: w.warehouse.name })));
    const included = sales.filter(r => r.payment === "included");
    const sum = (list, field) => list.reduce((a, r) => a + (Number(r[field]) || 0), 0);
    const stock = included.filter(r => r.business === "stock");
    const drop = included.filter(r => r.business === "dropship");
    const delivery = rows.flatMap(w => (w.delivery || []).map(r => ({ ...r, warehouse: w.warehouse.name })));
    const delivered = delivery.filter(r => r.payment === "included");
    const money = (list, field) => fmtMoney(sum(list, field));
    const saleCells = r => `<td class="num">${fmtMoney(r.sales_net)}</td><td class="num">${fmtMoney(r.sales_gross)}</td><td class="num">${fmtMoney(r.goods_cost)}</td>`;
    const saleRows = Object.entries(labels).map(([business, label]) => {
      const group = sales.filter(r => r.business === business);
      const counted = group.filter(r => r.payment === "included");
      const detail = r => `<tr><td>${esc(r.warehouse)}</td><td>${label}</td><td>${r.payment === "included" ? "纳入现行报表" : "未付款状态"}</td>${saleCells(r)}</tr>`;
      const subtotal = { sales_net: sum(counted, "sales_net"), sales_gross: sum(counted, "sales_gross"), goods_cost: sum(counted, "goods_cost") };
      return counted.map(detail).join("") + (counted.length ? `<tr class="basis-subtotal"><td>合计</td><td>${label}</td><td>纳入现行报表</td>${saleCells(subtotal)}</tr>` : "")
        + group.filter(r => r.payment !== "included").map(detail).join("");
    }).join("");
    const deliveryRows = delivery.map(r => `<tr><td>${esc(r.warehouse)}</td><td>${r.payment === "included" ? "纳入现行报表" : "未付款状态"}</td><td>${r.linked ? "已关联库存" : "未关联库存"}</td><td class="num">${fmtMoney(r.delivery_net)}</td><td class="num">${fmtMoney(r.goods_cost)}</td><td class="num">${fmtMoney(r.freight)}</td><td class="num">${fmtMoney(r.pack)}</td><td class="num">${fmtMoney(r.fixed)}</td></tr>`).join("");
    const ledger = rows.flatMap(w => (w.inventory || []).map(r => ({ ...r, warehouse: w.warehouse.name })));
    const sources = { stock: "正常出库", delivery: "入仓商品扣减", recovery: "货款回收", brush: "刷单", other: "其他或未纳入报表的出库" };
    const ledgerRows = ledger.map(r => `<tr><td>${esc(r.warehouse)}</td><td>${sources[r.source] || esc(r.source)}</td><td>${fmtNum(r.count)}</td><td class="num">${fmtMoney(r.amount)}</td></tr>`).join("");
    const stockLedger = sum(ledger.filter(r => r.source === "stock"), "amount");
    el.innerHTML = `
      ${(data.failed || []).length ? '<p style="color:var(--red)">部分分仓读取失败，以下金额不完整。</p>' : ""}
      <div class="stat-grid">
        <div class="stat blue"><div class="label">正常库存出库 · 商品结转成本</div><div class="value">${money(stock, "goods_cost")}</div><div class="sub">当前范围合计见下表。可能含采购批次运卸费</div><button class="btn sm ghost" onclick="showPurchaseComponents()">查看采购货款拆分</button></div>
        <div class="stat blue"><div class="label">正常代发 · 商品成本</div><div class="value">${money(drop, "goods_cost")}</div><div class="sub">代发销售行成本</div></div>
        <div class="stat amber"><div class="label">正常出库 · 销售货款</div><div class="value">${money([...stock, ...drop], "sales_net")}</div><div class="sub">扣点后销售行金额</div></div>
        <div class="stat amber"><div class="label">入仓送货 · 商品成本</div><div class="value">${money(delivered, "goods_cost")}</div><div class="sub">按送货日期，含未关联库存的送货成本</div></div>
      </div>
      <h3>出库销售明细口径</h3><p class="muted">按出库日期。销售货款为扣点后商品行金额，扣点前金额另列。商品成本不含单独结算的包材、人工和快递。现行报表排除未付款状态，部分付款仍纳入。</p>
      <div class="table-wrap"><table class="basis-table"><thead><tr><th>分仓</th><th>业务</th><th>状态</th><th class="num">扣点后货款</th><th class="num">扣点前货款</th><th class="num">商品成本</th></tr></thead><tbody>${saleRows || '<tr><td colspan="6" class="empty">本期无出库销售行</td></tr>'}</tbody></table></div>
      <h3>入仓送货</h3><p class="muted">按送货日期。送货金额按入仓记录计算。京东实际成交见广告利润的成交口径。 <button class="btn sm ghost" onclick="goPage('adprofit')">查看广告利润</button></p>
      <div class="table-wrap"><table class="basis-table"><thead><tr><th>分仓</th><th>状态</th><th>库存关联</th><th class="num">送货金额</th><th class="num">商品成本</th><th class="num">运费</th><th class="num">包材</th><th class="num">固定费用</th></tr></thead><tbody>${deliveryRows || '<tr><td colspan="8" class="empty">本期无入仓送货</td></tr>'}</tbody></table></div>
      <h3>商品库存扣减流水</h3><p class="muted">按流水日期统计，仅包含负数量的商品出库流水。入仓单成本可能没有对应库存流水。</p>
      <p>正常出库销售行成本 <b>${money(stock, "goods_cost")}</b> · 正常出库流水 <b>${fmtMoney(stockLedger)}</b> · 差额 <b>${fmtMoney(sum(stock, "goods_cost") - stockLedger)}</b>
        <button class="btn sm ghost" onclick="loadBasisDifferences('stock')">查看出库差异单</button></p>
      <button class="btn sm ghost" onclick="loadBasisDifferences('delivery')">查看关联入仓差异单</button>
      <div id="repBasisDifferences"></div>
      <div class="table-wrap"><table class="basis-table"><thead><tr><th>分仓</th><th>流水来源</th><th class="num">流水数</th><th class="num">流水金额</th></tr></thead><tbody>${ledgerRows || '<tr><td colspan="4" class="empty">本期无商品扣减流水</td></tr>'}</tbody></table></div>
      <p class="muted">销售行成本按分取整，库存流水可保留更多小数。入仓单保存送货成本快照，库存流水按库存成本计算。日期、关联情况也可能造成差额。完整包材、人工和快递排行见“商品 → 库存消耗排行”。</p>`;
    el.insertAdjacentHTML("beforeend", '<section id="repPurchaseSection"><h3>采购货款拆分</h3><p class="muted">按可追溯的 FIFO 批次拆出采购货款与计入成本的运卸手续费。锁价、转仓来源不明、未回补负库存等无法核实的部分保留为未拆分。</p><button class="btn sm ghost" onclick="loadPurchaseComponents()">计算正常库存出库货款构成</button><div id="repPurchaseComponents"></div></section>');
    return true;
  } catch (e) {
    if (request === REP_BASIS_REQUEST && seq === REP_REQ_SEQ) el.innerHTML = `<p class="empty">口径加载失败：${esc(e.message)} <button class="btn sm ghost" onclick="loadReport()">重试</button></p>`;
    return false;
  } finally {
    if (REP_BASIS_CONTROLLER === controller) REP_BASIS_CONTROLLER = null;
  }
}

function showPurchaseComponents() {
  $("repPurchaseSection")?.scrollIntoView({ behavior: "smooth", block: "start" });
  loadPurchaseComponents();
}

async function loadPurchaseComponents() {
  const el = $("repPurchaseComponents");
  if (!el) return;
  const { from, to, whQs } = specQueryParts();
  el.innerHTML = '<p class="muted">正在追溯批次，请稍候…</p>';
  try {
    const d = await api(`/api/report/basis/purchase-components?date_from=${from}&date_to=${to}${whQs}`);
    if (!el.isConnected) return;
    const reasons = { locked: "锁价或指定批次", revaluation: "成本重估", other_inbound: "非采购入库来源", inbound_mismatch: "采购单与入库流水金额不符", missing_inbound: "缺少可用采购单", negative_stock: "负库存出库", movement_mismatch: "重放金额与流水不符", other: "其他差额" };
    const reasonLabel = k => k.startsWith("other_inbound:")
      ? ({ "manual:adjust": "盘点或手工调整入库", "transfer:adjust": "转仓入库", "outbound:in": "销售退货入库" })[k.slice(14)] || `其他入库 ${k.slice(14)}`
      : (reasons[k] || k);
    const parts = d.warehouses || [];
    const partCells = r => ["sales_cost", "purchase_goods", "capitalized_fees", "unallocated", "document_adjustment"].map(k => `<td class="num">${fmtMoney(r[k])}</td>`).join("");
    const total = Object.fromEntries(["sales_cost", "purchase_goods", "capitalized_fees", "unallocated", "document_adjustment"].map(k => [k, parts.reduce((s, r) => s + (Number(r[k]) || 0), 0)]));
    const rows = parts.map(r => `<tr><td>${esc(r.warehouse)}</td>${partCells(r)}</tr>
      <tr><td colspan="6"><details><summary>查看${esc(r.warehouse)}未拆分原因</summary>${Object.entries(r.unallocated_reasons || {}).map(([k,v]) => `<div>${esc(reasonLabel(k))} · ${fmtNum(v.count)} 笔 · ${fmtMoney(v.amount)}${(v.samples || []).length ? `<details><summary>查看流水示例</summary>${v.samples.map(s => `<div>${esc(s.product_name || s.product_id || "未知商品")} · ${esc(s.date || "")} · 流水 #${esc(s.movement_id)}</div>`).join("")}</details>` : ""}</div>`).join("") || "无未拆分记录"}</details></td></tr>`).join("");
    el.innerHTML = `${(d.failed || []).length ? '<p>部分分仓计算失败，金额不完整。</p>' : ''}<div class="table-wrap"><table class="basis-table"><thead><tr><th>分仓</th><th class="num">销售行成本</th><th class="num">可追溯采购货款</th><th class="num">批次运卸手续费</th><th class="num">未拆分流水</th><th class="num">单据与流水差额</th></tr></thead><tbody>${rows}${parts.length ? `<tr class="basis-subtotal"><td>合计</td>${partCells(total)}</tr>` : ""}</tbody></table></div><p class="muted">采购货款 + 批次费用 + 未拆分流水 + 单据差额 ≈ 销售行成本。未拆分金额包含无法验证的批次，差额也可能含退货及取分。</p>`;
  } catch (e) {
    el.innerHTML = `<p class="empty">批次拆分失败：${esc(e.message)}</p>`;
  }
}

async function loadBasisDifferences(source) {
  const el = $("repBasisDifferences");
  if (!el) return;
  const { from, to, whQs } = specQueryParts();
  el.innerHTML = '<p class="muted">正在核对单据…</p>';
  try {
    const data = await api(`/api/report/basis/differences?date_from=${from}&date_to=${to}${whQs}&source=${source}`);
    if (!el.isConnected) return;
    el.innerHTML = `<p class="muted">按单据日期匹配全部关联出库流水，显示绝对差额最大的前 50 单。${(data.failed || []).length ? "部分分仓读取失败。" : ""}</p>
      <div class="table-wrap"><table><thead><tr><th>分仓</th><th>单号</th><th>日期</th><th>单据成本</th><th>流水金额</th><th>差额</th></tr></thead><tbody>${
        (data.rows || []).map(r => `<tr><td>${esc(r.warehouse)}</td><td>${esc(r.code)}</td><td>${esc(r.date)}</td><td>${fmtMoney(r.document_cost)}</td><td>${r.movement_cost == null ? "无关联流水" : fmtMoney(r.movement_cost)}</td><td>${Number(r.difference).toFixed(4)}</td></tr>`).join("") || '<tr><td colspan="6" class="empty">没有达到 ¥0.005 的单据差额</td></tr>'
      }</tbody></table></div>`;
  } catch (e) {
    el.innerHTML = `<p class="empty">差异单加载失败：${esc(e.message)}</p>`;
  }
}

const REP_PANELS = ["rep-panel-profit", "rep-panel-goods", "rep-panel-funds", "rep-panel-audit"];
function repTab(btn) {
  btn.closest(".seg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  const p = btn.dataset.panel;
  REP_PANELS.forEach((id) => { const el = $(id); if (el) el.style.display = id === p ? "" : "none"; });
  const bizSeg = $("repBizViewSeg");
  if (bizSeg) bizSeg.style.display = (p === "rep-panel-profit" || p === "rep-panel-goods") ? "" : "none";
  const exWrap = $("repExcludeOtherWrap");
  if (exWrap) exWrap.style.display = p === "rep-panel-audit" ? "" : "none";
  if (reportInited) {
    _repLoadPanel(p, REP_REQ_SEQ, false).catch((e) => {
      toast("加载分区失败：" + e.message);
    });
  }
}
/* 支出下钻（二级页面）：点「按日/按月」表里的日期或金额，展开该时段该来源的逐笔构成。
   数据直接用当前区间已加载的 REP_EXP_ITEMS，不再请求接口；key 为空表示整个查询区间（合计行）。 */
const REP_DRILL_SRC = { purchase: "采购", other: "其他收支", manual: "手工记账", brush: "刷单成本" };
const REP_SRC_TABS = [["", "全部来源"], ["采购", "采购（进货）"], ["其他收支", "其他收支"],
                      ["手工记账", "手工记账"], ["刷单成本", "刷单成本"]];
let REP_DRILL = null;

function openExpDrill(key, kind) {
  key = key || "";
  const keyName = /^\d{4}-\d{2}$/.test(key) ? "month" : "date";
  const items = REP_EXP_ITEMS.filter((r) => {
    if (!key) return true;   // 合计行：整个查询区间
    const v = keyName === "month" ? (r.date || "").slice(0, 7) : r.date;
    return v === key;
  });
  REP_DRILL = { key, keyName, source: REP_DRILL_SRC[kind] || "", items };
  renderExpDrill();
}

function repDrillSource(src) {
  if (!REP_DRILL) return;
  REP_DRILL.source = src;
  renderExpDrill();
}

function renderExpDrill() {
  const d = REP_DRILL;
  if (!d) return;
  const title = d.key ? `${d.key}${d.keyName === "month" ? "（整月）" : ""} 支出明细` : "本期（查询区间）支出明细";
  const rows = d.source ? d.items.filter((r) => r.source === d.source) : d.items;
  const sum = rows.reduce((a, r) => a + (r.amount || 0), 0);
  const withWh = rows.some((r) => r.warehouse);   // 全仓总览：标出来源分仓
  const chips = REP_SRC_TABS
    .map(([v, label]) => `<button class="btn sm ${d.source === v ? "" : "secondary"}" onclick="repDrillSource('${v}')">${label}</button>`)
    .join("");
  const body = rows.length
    ? rows.map((r) => `<tr>
        ${withWh ? `<td>${esc(r.warehouse) || "—"}</td>` : ""}
        <td class="mono">${esc(r.date)}</td>
        <td><span class="cost-dot" style="background:${REP_EXP_SRC_COLORS[r.source] || "var(--muted)"};"></span>${esc(r.source)}${r.auto ? '<span class="muted"> 自动</span>' : ""}</td>
        <td>${esc(r.item || r.category)}${r.ref ? ` <span class="muted">${esc(r.ref)}</span>` : ""}</td>
        <td class="num mono"><b>${fmtMoney(r.amount)}</b></td>
        <td>${esc(r.operator) || "—"}</td>
        <td class="muted" style="max-width:260px;">${renderRemarkHtml(r.remark)}</td></tr>`).join("")
    : `<tr><td colspan="${withWh ? 7 : 6}" class="empty">${REP_EXP_API_OK
        ? "该时段没有此类支出"
        : "后端未返回逐笔明细字段（expense_items）：请更新并重启后端服务后刷新"}</td></tr>`;

  openModal(`
    <div class="card-head" style="margin-bottom:8px;">
      <h3>${esc(title)}</h3>
      <div class="grow"></div>
      <span class="muted">共 ${rows.length} 笔 · 合计 <b>${fmtMoney(sum)}</b></span>
    </div>
    <div class="toolbar" style="margin-bottom:8px;">${chips}</div>
    <div class="table-wrap"><table>
      <thead><tr>${withWh ? "<th>分仓</th>" : ""}<th>日期</th><th>来源</th><th>项目</th><th class="num">金额</th><th>操作员</th><th>备注</th></tr></thead>
      <tbody>${body}</tbody>
      ${rows.length ? `<tfoot><tr>${withWh ? "<td></td>" : ""}<td><b>合计</b></td>
        <td class="muted" colspan="2">${esc(d.source || "全部来源")} · ${rows.length} 笔</td>
        <td class="num mono"><b>${fmtMoney(sum)}</b></td><td colspan="2"></td></tr></tfoot>` : ""}
    </table></div>
    <div class="modal-foot">
      <button class="btn secondary" onclick="repDrillToItems()">在「支出明细（逐笔）」中查看</button>
      <button class="btn" onclick="closeModal()">关闭</button>
    </div>`);
  $("modalBox").classList.add("wide");   // 明细列较多，弹窗放宽
}

function repDrillToItems() {
  const d = REP_DRILL;
  if (d) {
    const sel = $("repExpItemSrc");
    if (sel) sel.value = d.source;
    const kw = $("repExpItemSearch");
    if (kw) kw.value = d.key;   // 日期/月份前缀即关键词，逐笔表会筛出同一批记录
    renderExpenseItemRows();
  }
  closeModal();
  const t = $("repExpItemTable");
  if (t) t.scrollIntoView({ behavior: "smooth", block: "center" });
}

/* 支出统计（按日 / 按月）：其他收支 + 手工记账支出，合计即「期间费用」；不含采购支出 */
function repExpSwitch(btn) {
  $("repExpSeg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  const p = btn.dataset.panel;
  ["rep-exp-day", "rep-exp-month"].forEach((id) => { $(id).style.display = id === p ? "" : "none"; });
}
function renderExpenseTables(rep) {
  const days = rep.expense_by_day || [];
  const months = rep.expense_by_month || [];
  const purchase = rep.purchase || 0;                                  // 采购 / 进货
  const other = rep.other_expense || 0;                                // 其他收支
  const manual = rep.manual_expense || 0;                              // 手工记账
  const period = rep.expense || 0;                                     // 期间费用（从毛利中扣减）
  const brush = rep.brush_cost || 0;                                   // 刷单成本（放单仓刷单单）
  const total = rep.total_expense != null ? rep.total_expense : purchase + period + brush;  // 全部支出（含采购与刷单）
  const MAX_DAYS = 90;
  const sumCount = (rows) => rows.reduce((a, r) => a + (r.count || 0), 0);

  const hint = $("repExpHint");
  if (hint) {
    hint.textContent = total
      ? `按日 / 按月列出各项支出，合计 ${fmtMoney(total)} ＝ 采购 ＋ 其他收支 ＋ 手工记账 ＋ 刷单成本`
        + " · 点日期或金额可展开该日/该月的构成明细"
      : "本期无支出";
    if (days.length > MAX_DAYS) hint.textContent += ` · 按日仅列最近 ${MAX_DAYS} 天`;
    // 待付款不在报表里：明确提示，避免"钱去哪了"
    const pend = rep.pending || {};
    const pAmt = pend.payables_amount || 0;
    const rAmt = pend.receivables_amount || 0;
    if (pAmt || rAmt) {
      hint.textContent += ` · 另有 ${pend.payables_count || 0} 笔待付款 ${fmtMoney(pAmt)}`
        + (rAmt ? ` / ${pend.receivables_count || 0} 笔待收款 ${fmtMoney(rAmt)}` : "")
        + " 未计入（到「待付款账单」点「已支付」后按原日期计入）";
    }
  }

  // 自诊断：接口没返回逐日/逐月明细，或行内缺少采购字段 → 后端还是旧版
  const staleApi = !Array.isArray(rep.expense_by_day) || !Array.isArray(rep.expense_by_month)
    || days.some((r) => r.purchase == null);
  const warn = $("repExpWarn");
  if (warn) {
    warn.style.display = staleApi ? "block" : "none";
    if (staleApi) {
      warn.innerHTML = "明细数据缺失：后端未返回「按日 / 按月支出明细」或缺少采购字段，说明<b>后端服务还是旧版本</b>。"
        + "请更新并重启后端后刷新本页（服务器：bash /home/azureuser/WSFC_ERP/deploy/service.sh restart；"
        + "本机：重启 backend/run.py）。";
    }
  }
  const emptyText = staleApi
    ? "明细为空：后端未返回明细数据（请更新并重启后端服务）"
    : "本期无支出";

  const pctOf = (v) => (total ? (v / total) * 100 : 0);
  const bar = (v) => `<span class="exp-bar"><i style="width:${Math.min(100, pctOf(v)).toFixed(1)}%"></i></span>`;
  // 金额/日期可点：下钻到该时段该来源的构成明细（二级页面）。0 元不给点，避免弹出空表。
  const jsKey = (s) => String(s || "").replace(/[^0-9A-Za-z-]/g, "");   // 只留日期/月份字符，避免注入 onclick
  const keyOf = (r) => jsKey(r.date || r.month);
  const drill = (key, kind, text, title) =>
    `<span class="exp-link" onclick="openExpDrill('${key}','${kind}')" title="${title}">${text}</span>`;
  const cell = (v, color, key, kind, title) => (v
    ? `<td class="num mono" style="color:${color}">${drill(key, kind, fmtMoney(v), title)}</td>`
    : `<td class="num mono" style="color:${color}">—</td>`);
  const amountCells = (r) =>
    cell(r.purchase, "#1989fa", keyOf(r), "purchase", "展开采购支出构成") +
    cell(r.other_expense, "#f97316", keyOf(r), "other", "展开其他收支构成") +
    cell(r.manual_expense, "#6366f1", keyOf(r), "manual", "展开手工记账构成") +
    cell(r.brush_expense, "#e11d48", keyOf(r), "brush", "展开刷单成本构成（放单仓刷单单）") +
    `<td class="num mono"><b>${r.total ? drill(keyOf(r), "", fmtMoney(r.total), "展开全部支出明细") : "—"}</b></td>`;
  // 合计行：key 为空 = 整个查询区间
  const totalCells = (label, rows) =>
    `<tr><td><b>${label}</b></td>` +
    `<td class="num mono" style="color:#1989fa"><b>${drill("", "purchase", fmtMoney(purchase), "展开本期采购构成")}</b></td>` +
    `<td class="num mono" style="color:#f97316"><b>${drill("", "other", fmtMoney(other), "展开本期其他收支构成")}</b></td>` +
    `<td class="num mono" style="color:#6366f1"><b>${drill("", "manual", fmtMoney(manual), "展开本期手工记账构成")}</b></td>` +
    `<td class="num mono" style="color:#e11d48"><b>${drill("", "brush", fmtMoney(brush), "展开本期刷单成本明细")}</b></td>` +
    `<td class="num mono"><b>${drill("", "", fmtMoney(total), "展开本期全部支出明细")}</b></td>` +
    `<td></td><td class="num mono"><b>${sumCount(rows)}</b></td></tr>`;

  // 按日
  const dt = $("repExpDayTable");
  const dayRows = days.slice(0, MAX_DAYS);
  dt.innerHTML = `<thead><tr>
    <th>日期</th><th class="num">采购支出</th><th class="num">其他收支</th><th class="num">手工记账</th>
    <th class="num">刷单成本</th>
    <th class="num">支出合计</th><th class="num">占比</th><th class="num">笔数</th></tr></thead><tbody>` +
    (dayRows.length
      ? dayRows.map((r) => `<tr>
          <td class="mono">${drill(jsKey(r.date), "", esc(r.date), "展开当天全部支出明细")}</td>${amountCells(r)}
          <td class="num">${bar(r.total)}<span class="muted">${pctOf(r.total).toFixed(1)}%</span></td>
          <td class="num mono">${r.count}</td></tr>`).join("")
      : `<tr><td colspan="8" class="empty">${emptyText}</td></tr>`) +
    `</tbody>` +
    (days.length ? `<tfoot>${totalCells(`合计（${days.length} 天 · ${sumCount(days)} 笔）`, days)}</tfoot>` : "");

  // 按月（多一列环比：与上个月比）
  const mt = $("repExpMonthTable");
  mt.innerHTML = `<thead><tr>
    <th>月份</th><th class="num">采购支出</th><th class="num">其他收支</th><th class="num">手工记账</th>
    <th class="num">刷单成本</th>
    <th class="num">支出合计</th><th class="num">环比</th><th class="num">笔数</th></tr></thead><tbody>` +
    (months.length
      ? months.map((m, i) => {
        const prev = months[i + 1];  // 倒序排列，下一项即上一个月
        const delta = prev && prev.total ? ((m.total - prev.total) / prev.total) * 100 : null;
        const txt = delta == null ? "—" : `${delta >= 0 ? "+" : ""}${delta.toFixed(1)}%`;
        const color = delta == null ? "var(--muted)" : delta >= 0 ? "var(--red)" : "var(--green)";
        return `<tr>
          <td class="mono">${drill(jsKey(m.month), "", esc(m.month), "展开当月全部支出明细")}</td>${amountCells(m)}
          <td class="num mono" style="color:${color}">${txt}</td>
          <td class="num mono">${m.count}</td></tr>`;
      }).join("")
      : `<tr><td colspan="8" class="empty">${emptyText}</td></tr>`) +
    `</tbody>` +
    (months.length ? `<tfoot>${totalCells(`合计（${months.length} 个月 · ${sumCount(months)} 笔）`, months)}</tfoot>` : "");
}

/* 支出逐笔明细：采购 / 其他收支 / 手工记账 / 刷单成本，逐条列出（与「支出合计」同口径） */
const REP_EXP_SRC_COLORS = { "采购": "#1989fa", "其他收支": "#f97316", "手工记账": "#6366f1", "刷单成本": "#e11d48" };
let REP_EXP_ITEMS = [];
let REP_EXP_API_OK = true;
let REP_EXP_WITH_WH = false;   // 全仓总览：逐笔明细来自多个分仓，需要显示来源分仓列

function renderExpenseItems(rep) {
  REP_EXP_ITEMS = rep.expense_items || [];
  REP_EXP_API_OK = Array.isArray(rep.expense_items);   // 后端未升级时给出明确提示，避免"看着是空的"
  REP_EXP_WITH_WH = !!rep.is_all;
  const sel = $("repExpItemSrc");
  if (sel) sel.value = "";   // 换区间后重置筛选，避免"看不到数据"的困惑
  // 已排除其他收支时，逐笔明细里不会有该来源，把筛选项置灰并说明原因
  const optOther = sel ? sel.querySelector('option[value="其他收支"]') : null;
  if (optOther) {
    optOther.disabled = !!rep.exclude_other_expense;
    optOther.textContent = rep.exclude_other_expense ? "其他收支（已排除）" : "其他收支";
  }
  const kw = $("repExpItemSearch");
  if (kw) kw.value = "";
  renderExpenseItemRows();
}

function renderExpenseItemRows() {
  const t = $("repExpItemTable");
  if (!t) return;
  const src = ($("repExpItemSrc") || {}).value || "";
  const kws = splitSearchKeywords(($("repExpItemSearch") || {}).value);
  const withWh = REP_EXP_WITH_WH;
  let rows = REP_EXP_ITEMS;
  if (src) rows = rows.filter((r) => r.source === src);
  if (kws.length) {
    rows = rows.filter((r) =>
      searchHit([r.date, r.source, r.category, r.item, r.remark, r.operator, r.ref, r.warehouse].join(" "), kws, [r.category, ...prodCatsOf(r.product_id, r.item)]));
  }
  const MAX = 200;
  const shown = rows.slice(0, MAX);
  const sum = rows.reduce((a, r) => a + (r.amount || 0), 0);
  const sumEl = $("repExpItemSum");
  const needRestart = "后端未返回逐笔明细字段（expense_items）：请更新并重启后端服务后刷新";
  if (sumEl) {
    sumEl.textContent = REP_EXP_API_OK
      ? `共 ${rows.length} 笔 · 合计 ${fmtMoney(sum)}`
        + (rows.length > MAX ? `（仅列最近 ${MAX} 笔，可用筛选缩小范围）` : "")
      : needRestart;
  }

  t.innerHTML = `<thead><tr>
    ${withWh ? "<th>分仓</th>" : ""}
    <th>日期</th><th>来源</th><th>项目</th><th class="num">金额</th><th>操作员</th><th>备注</th>
    </tr></thead><tbody>` +
    (shown.length
      ? shown.map((r) => `<tr>
          ${withWh ? `<td>${esc(r.warehouse) || "—"}</td>` : ""}
          <td class="mono">${esc(r.date)}</td>
          <td><span class="cost-dot" style="background:${REP_EXP_SRC_COLORS[r.source] || "var(--muted)"};"></span>${esc(r.source)}${r.auto ? '<span class="muted"> 自动</span>' : ""}</td>
          <td>${esc(r.item || r.category)}${r.ref ? ` <span class="muted">${esc(r.ref)}</span>` : ""}</td>
          <td class="num mono"><b>${fmtMoney(r.amount)}</b></td>
          <td>${esc(r.operator) || "—"}</td>
          <td class="muted" style="max-width:280px;">${renderRemarkHtml(r.remark)}</td></tr>`).join("")
      : `<tr><td colspan="${withWh ? 7 : 6}" class="empty">${!REP_EXP_API_OK ? needRestart : (REP_EXP_ITEMS.length ? "没有符合筛选条件的支出" : "本期无支出")}</td></tr>`) +
    `</tbody>` +
    (rows.length
      ? `<tfoot><tr>
          ${withWh ? "<td></td>" : ""}
          <td><b>合计</b></td>
          <td class="muted" colspan="2">${esc(src || "全部来源")} · ${rows.length} 笔</td>
          <td class="num mono"><b>${fmtMoney(sum)}</b></td>
          <td colspan="2"></td></tr></tfoot>`
      : "");
}

/* 支出汇总：采购（进货）+ 其他收支 + 手工记账 = 全部支出；期间费用才是从毛利中扣减的部分 */
function renderExpenseSummary(rep) {
  const box = $("repExpSummary");
  if (!box) return;
  const purchase = rep.purchase || 0;
  const other = rep.other_expense || 0;
  const manual = rep.manual_expense || 0;
  const period = rep.expense || 0;
  const total = rep.total_expense != null ? rep.total_expense : purchase + period;
  const pctOf = (v) => (total ? (v / total) * 100 : 0);
  const hint = $("repFeeHint");
  if (hint) hint.textContent = `统计区间 ${rep.date_from || "最早"} ~ ${rep.date_to || "最新"} · 支出合计 ${fmtMoney(total)}`;

  const brush = rep.brush_cost || 0;           // 刷单成本：快递+包装固定费 + 刷单成本（已在毛利里扣过）
  const brushFee = rep.brush_fee_cost || 0;    // 其中「快递+包装固定费」（逐单手填，默认 3.6）
  const brushInput = rep.brush_input_cost || 0; // 其中「我填的刷单成本」原值
  const rows = [
    { name: "采购支出（进货）", value: purchase, color: "#1989fa", desc: "入库 / 进货金额（与「本期进货」同源，含入库运费/装卸费/手续费），已计入结转成本" },
    { name: "其他收支", value: other, color: "#f97316", desc: "网线费 / 安装费 / 机器费 / 样品费等（构成见下表）" },
    { name: "手工记账", value: manual, color: "#6366f1", desc: "财务流水里登记的支出（构成见下表）" },
    { name: "刷单成本", value: brush, color: "#e11d48", desc: "芳谊放单仓刷单单：快递+包装固定费 ＋ 刷单成本（逐单见「支出明细 / 来源=刷单成本」），已从毛利扣减，不重复计入期间费用" },
  ];
  box.innerHTML = `<thead><tr>
      <th>支出项</th><th class="num">金额</th><th class="num">占全部支出</th><th>说明</th></tr></thead><tbody>` +
    rows.map((r) => `<tr>
      <td><span class="cost-dot" style="background:${r.color};"></span>${r.name}</td>
      <td class="num mono">${fmtMoney(r.value)}</td>
      <td class="num mono">${pctOf(r.value).toFixed(1)}%</td>
      <td class="muted">${r.desc}</td></tr>`).join("") +
    `</tbody><tfoot>
      <tr>
        <td><b>支出合计</b></td>
        <td class="num mono"><b>${fmtMoney(total)}</b></td>
        <td class="num mono"><b>100.0%</b></td>
        <td class="muted">＝ 采购 ＋ 其他收支 ＋ 手工记账 ＋ 刷单成本</td></tr>
      <tr>
        <td>其中：期间费用</td>
        <td class="num mono">${fmtMoney(period)}</td>
        <td class="num mono">${pctOf(period).toFixed(1)}%</td>
        <td class="muted">其他收支 ＋ 手工记账；<b>毛利 − 期间费用 = 净利</b>（采购已计入结转成本、刷单成本已在毛利里扣过，都不重复扣）</td></tr>
      ${brush ? `<tr>
        <td>其中：刷单成本</td>
        <td class="num mono">${fmtMoney(brush)}</td>
        <td class="num mono">${pctOf(brush).toFixed(1)}%</td>
        <td class="muted">快递+包装固定费 ${fmtMoney(brushFee)} ＋ 刷单成本 ${fmtMoney(brushInput)}（放单仓刷单单，逐单可在「支出明细」按来源筛出）</td></tr>` : ""}
    </tfoot>`;
}

/* 期间费用构成明细：其他收支（按类型）+ 手工记账（按类别） */
function renderFeeBreakdown(rep) {
  const box = $("repFeeBreak");
  if (!box) return;
  const others = rep.other_expenses || {};
  const manuals = rep.manual_fees || {};
  const otherTotal = rep.other_expense || 0;
  const manualTotal = rep.manual_expense != null
    ? rep.manual_expense
    : Object.values(manuals).reduce((a, b) => a + (Number(b) || 0), 0);
  const total = rep.expense != null ? rep.expense : otherTotal + manualTotal;

  const rows = [
    ...Object.entries(others).map(([name, v]) => ({ name, value: Number(v) || 0, src: "其他收支" })),
    ...Object.entries(manuals).map(([name, v]) => ({ name, value: Number(v) || 0, src: "手工记账" })),
  ].sort((a, b) => b.value - a.value);

  if (!rows.length) {
    box.innerHTML = `<div class="block-title">期间费用构成（从毛利中扣减）</div>
      <div class="empty">本期无期间费用。其他收支请到「经营分析 → 其他收支」登记；手工记账见「流水」tab 的「＋ 手动记账」</div>`;
    return;
  }
  const pctOf = (v) => (total ? (v / total) * 100 : 0);
  const COLORS = { "其他收支": "#f97316", "手工记账": "#6366f1" };
  box.innerHTML = `
    <div class="block-title">期间费用构成（其他收支 ＋ 手工记账，从毛利中扣减）</div>
    <div class="cost-stack">
      ${rows.filter((r) => r.value > 0).map((r) =>
        `<span title="${esc(r.name)} ${fmtMoney(r.value)}" style="width:${pctOf(r.value)}%;background:${COLORS[r.src]};"></span>`).join("")}
    </div>
    <div class="table-wrap"><table>
      <thead><tr><th>费用项</th><th>来源</th><th class="num">金额</th><th class="num">占比</th></tr></thead>
      <tbody>${rows.map((r) => `<tr>
        <td><span class="cost-dot" style="background:${COLORS[r.src]};"></span>${esc(r.name)}</td>
        <td class="muted">${r.src}</td>
        <td class="num mono">${fmtMoney(r.value)}</td>
        <td class="num mono">${pctOf(r.value).toFixed(1)}%</td>
      </tr>`).join("")}</tbody>
      <tfoot><tr>
        <td><b>期间费用合计</b></td>
        <td class="muted">其他收支 ${fmtMoney(otherTotal)} + 手工记账 ${fmtMoney(manualTotal)}</td>
        <td class="num mono"><b>${fmtMoney(total)}</b></td>
        <td class="num mono">100%</td>
      </tr></tfoot>
    </table></div>`;
}
function openFinanceModal() {
  openModal(`
    <h3>手动记账 <button class="close" onclick="closeModal()">✕</button></h3>
    <div class="form-grid">
      <div class="field"><label>类型</label><select id="fType"><option value="expense">支出</option><option value="income">收入</option></select></div>
      <div class="field"><label>分类</label><select id="fCategory">
        <option>人工费</option><option>房租</option><option>水电</option><option>运输费</option><option>包装耗材</option><option>其他支出</option>
      </select></div>
      <div class="field"><label>金额 *</label><input id="fAmount" type="number" step="any" /></div>
      <div class="field"><label>日期</label><input id="fDate" type="date" value="${today()}" /></div>
      <div class="field"><label>操作员</label><input id="fOperator" value="${esc(operatorName())}" readonly title="默认当前登录账号，不可修改" /></div>
      <div class="field">
        <label>付款状态</label>
        ${payRadios("finPay", "paid", "待付款：先进「待付款账单」，点「已支付」后才计入财务报表")}
      </div>
    </div>
    <div class="field" style="margin-top:10px;"><label>备注</label><input id="fRemark" /></div>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn" onclick="submitFinance()">保存</button>
    </div>`);
}
async function submitFinance() {
  return ActionGuard.run("submitFinance", async () => {
    try {
      const payStatus = payOf("finPay");
      const body = {
        type: $("fType").value, category: $("fCategory").value,
        amount: +$("fAmount").value, date: $("fDate").value,
        operator: $("fOperator").value, remark: $("fRemark").value,
        pay_status: payStatus,
      };
      const r = await TaskQueue.enqueueApiCall({
        title: `手动记账：${body.category || body.type}`,
        summary: `${fmtMoney(body.amount)} · ${body.date}`,
        method: "POST",
        path: "/api/finance",
        body,
        dedupe_key: TaskQueue.contentDedupeKey("finance", body),
        allow_recent_done_dedupe_sec: 5,
      });
      closeModal();
      toast(r.message || (payStatus === "unpaid" ? "已加入队列记入待付款账单" : "已加入队列记账"), 3600);
    } catch (e) { toast("失败：" + e.message); }
  }, { loadingText: "入队中…" });
}
async function deleteFinance(id) {
  if (!(await uiConfirm("确认删除该手动财务记录？"))) return;
  return ActionGuard.run(`delFin:${id}`, async () => {
    try { await api("/api/finance/" + id, "DELETE"); toast("已删除"); loadReport(); }
    catch (e) { toast("失败：" + e.message); }
  });
}

/* =============== 其他收支（仓库零散支出/收入：网线费 / 安装费 / 供应商补偿 …） ===============
   数据上收入 = 负数的 OtherExpense（如入库单「供应商补偿」镜像行、手工登记的其他收入），
   页面用「其他支出 / 其他收入」两个页签按正负分开看；报表期间费用按净额扣减。 */
let OE_ROWS = [];       // 当前区间的收支明细
let OE_STATS = null;    // 当前区间的统计（今日/本月/区间/按日/按月/按类型，净额）
let OE_EDIT_ID = null;  // 正在修改的记录 id；null = 新增
let OE_SCOPE = "expense";  // 当前页签：expense 其他支出 / income 其他收入 / product_fee 商品运卸费
let oeInited = false;

/** 切「其他支出 / 其他收入 / 商品运卸费」页签：登记表单、统计、明细整页跟随 */
function oeScope(btn) {
  $("oeScopeSeg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  const next = ["income", "product_fee"].includes(btn.dataset.scope) ? btn.dataset.scope : "expense";
  if (next === OE_SCOPE) return;
  OE_SCOPE = next;
  if (OE_EDIT_ID) oeResetForm();   // 换页签时若正在编辑，先收起（避免支出表单改成收入记录）
  oeApplyScope();
  loadOtherExpensePage();          // 后端按支出/收入分别返回，统计与明细整页跟随
}

/** 跳到「商品运卸费」页签（其他支出统计卡上的「看明细」） */
function oeShowProductFee() {
  const btn = $("oeScopeSeg")?.querySelector('[data-scope="product_fee"]');
  if (btn) oeScope(btn);
}

/** 登记表单跟随页签：标题 / 保存按钮文案 / 付款状态（收入立即到账，不进待付款账单） */
function oeApplyScope() {
  const income = OE_SCOPE === "income";
  const feeTab = OE_SCOPE === "product_fee";
  const title = $("oeFormTitle");
  if (title) title.textContent = income ? "登记其他收入" : "登记其他支出";
  const btn = $("oeSaveBtn");
  if (btn) btn.textContent = income ? "✓ 保存收入" : "✓ 保存开支";
  const payField = $("oePayField");
  if (payField) payField.style.display = income ? "none" : "";
  // 手续费只针对「转出去」的开支，收入侧不填（后端也会把它归 0）
  const feeField = $("oeFeeField");
  if (feeField) feeField.style.display = income ? "none" : "";
  const cat = $("oeCategory");
  if (cat) cat.placeholder = income ? "如：供应商补偿 / 返利 / 赔偿" : "如：网线费";
  // 商品运卸费是入库单自动带出的只读明细，不提供手工登记
  const addBtn = $("oeAddBtn");
  if (addBtn) addBtn.style.display = feeTab ? "none" : "";
  // 运卸费页签没有趋势统计，固定看明细
  const viewSeg = $("oeViewSeg");
  if (viewSeg) viewSeg.style.display = feeTab ? "none" : "";
  const pList = $("oe-panel-list");
  const pStats = $("oe-panel-stats");
  const activeView = viewSeg?.querySelector(".seg-item.active")?.dataset.panel || "oe-panel-list";
  if (pList) pList.style.display = activeView === "oe-panel-list" ? "" : "none";
  if (pStats) pStats.style.display = (!feeTab && activeView === "oe-panel-stats") ? "" : "none";
  const hint = $("oeScopeHint");
  if (hint) {
    hint.style.display = feeTab ? "" : "none";
    hint.textContent = feeTab
      ? "入库单上的运费/装卸费/手续费：已并入批次的进商品成本；不选批次的先「待摊」，等下次同商品入库自动并入；都不计入「其他支出」"
      : "";
  }
  const listTitle = $("oeListTitle");
  if (listTitle) listTitle.textContent = feeTab ? "商品运卸费明细" : "收支明细";
  const catFilter = $("oeFilterCat");
  if (catFilter) catFilter.style.display = feeTab ? "none" : "";
  const search = $("oeSearch");
  if (search) search.placeholder = feeTab ? "搜索商品 / 入库单号 / 备注…" : "搜索类型 / 备注 / 操作员…";
}


function lastMonthRange() {
  const n = new Date();
  const first = new Date(n.getFullYear(), n.getMonth() - 1, 1);
  const last = new Date(n.getFullYear(), n.getMonth(), 0);
  const f = (x) => `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, "0")}-${String(x.getDate()).padStart(2, "0")}`;
  return [f(first), f(last)];
}

async function loadOtherExpensePage() {
  if (typeof lgUpdateOtherExpWhBadge === "function") lgUpdateOtherExpWhBadge();
  if (!oeInited) {
    oeInited = true;
    if ($("oeDate") && !$("oeDate").value) $("oeDate").value = today();
    // 默认跟随财务报表查过的区间，两边对得上账；没存过默认「最近 7 天，截止昨天」
    const saved = savedReportRange();
    if ($("oeDateFrom") && !$("oeDateFrom").value) $("oeDateFrom").value = saved ? saved[0] : daysAgo(7);
    if ($("oeDateTo") && !$("oeDateTo").value) $("oeDateTo").value = saved ? saved[1] : yesterday();
  }
  if ($("oeOperator")) $("oeOperator").value = operatorName();
  const from = $("oeDateFrom").value, to = $("oeDateTo").value;
  // expense/income：后端按口径过滤并计算，整页只看一边；商品运卸费页签用支出口径的数据再筛 ref_type
  const kindQ = `&kind=${OE_SCOPE === "income" ? "income" : "expense"}`;
  try {
    const [rows, stats] = await Promise.all([
      api(`/api/other-expenses?date_from=${from || ""}&date_to=${to || ""}${kindQ}`),
      api(`/api/other-expenses/stats?date_from=${from || ""}&date_to=${to || ""}${kindQ}`),
    ]);
    OE_ROWS = rows;
    OE_STATS = stats;
    renderOeStats(stats);
    renderOeTables(stats);
    oeFillCategories(stats);
    if (OE_SCOPE === "product_fee") renderProductFeeList();
    else renderOtherExpenseList();
  } catch (e) { toast("加载其他收支失败：" + e.message); }
}

function oeQuick(kind) {
  const t = today();
  if (kind === "today") { $("oeDateFrom").value = t; $("oeDateTo").value = t; }
  else if (kind === "week") { $("oeDateFrom").value = daysAgo(6); $("oeDateTo").value = t; }
  else if (kind === "month") { $("oeDateFrom").value = monthStart(); $("oeDateTo").value = t; }
  else if (kind === "lastmonth") { const [a, b] = lastMonthRange(); $("oeDateFrom").value = a; $("oeDateTo").value = b; }
  else { $("oeDateFrom").value = ""; $("oeDateTo").value = ""; }
  loadOtherExpensePage();
}

function oeSwitchSeg(btn) {
  $("oeSeg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  const p = btn.dataset.panel;
  ["oe-day", "oe-month", "oe-cat"].forEach((id) => { $(id).style.display = id === p ? "" : "none"; });
}

function renderOeStats(s) {
  if (OE_SCOPE === "product_fee") {
    const feeTotal = Number(s.product_fee_total) || 0;
    const pending = Number(s.pending_fee_total) || 0;
    const legacy = Number(s.legacy_fee_total) || 0;
    const byCat = {};
    (s.product_fee_by_category || []).forEach((c) => { byCat[c.category] = Number(c.amount) || 0; });
    $("oeStats").innerHTML = `
      <div class="stat amber"><div class="label">区间商品运卸费</div><div class="value">${fmtMoney(feeTotal)}</div><div class="sub">${s.product_fee_count || 0} 条费用记录 · 已并入入库批次成本</div></div>
      <div class="stat"><div class="label">其中运费 / 装卸费</div><div class="value">${fmtMoney(byCat["运费"] || 0)}</div><div class="sub">装卸费 ${fmtMoney(byCat["装卸费"] || 0)} · 手续费 ${fmtMoney(byCat["转账手续费"] || 0)}</div></div>
      <div class="stat green"><div class="label">已计入商品成本</div><div class="value">${fmtMoney(feeTotal)}</div><div class="sub">卖货时随 FIFO 结转，体现在商品毛利</div></div>
      <div class="stat"><div class="label">待摊（等下次入库）</div><div class="value">${fmtMoney(pending)}</div><div class="sub">${s.pending_fee_count || 0} 条 · 下次同商品入库自动并入</div></div>
      <div class="stat"><div class="label">历史仅开支（未入成本）</div><div class="value">${fmtMoney(legacy)}</div><div class="sub">${s.legacy_fee_count || 0} 条 · 仍按其他支出计</div></div>`;
    const scope = `统计区间 ${s.date_from || "最早"} ~ ${s.date_to || "至今"}`;
    $("oeStatsHint").textContent = `${scope} · 只看入库单带出的运费/装卸费/手续费（已计入成本的进商品毛利；待摊等下次入库并入；都不计入其他支出）`;
    $("oeListHint").textContent = `${scope} · 已入成本 ${fmtMoney(feeTotal)}`
      + (pending ? ` · 待摊 ${fmtMoney(pending)}` : "") + (legacy ? ` · 历史仅开支 ${fmtMoney(legacy)}` : "");
    return;
  }
  const income = OE_SCOPE === "income";
  const label = income ? "收入" : "支出";
  const top = (s.by_category || [])[0];
  const feeTotal = Number(s.product_fee_total) || 0;
  const feePending = Number(s.pending_fee_total) || 0;
  const feeCard = (!income && (feeTotal > 0 || feePending > 0))
    ? `<div class="stat"><div class="label">商品运卸费</div><div class="value">${fmtMoney(feeTotal)}</div><div class="sub">${feeTotal ? "已计入商品成本" : ""}${feeTotal && feePending ? " · " : ""}${feePending ? `另有待摊 ${fmtMoney(feePending)}` : ""} · 不计入左侧合计 · <a href="javascript:oeShowProductFee()">看明细</a></div></div>`
    : "";
  $("oeStats").innerHTML = `
    <div class="stat ${income ? "green" : "red"}"><div class="label">今日${label}</div><div class="value">${fmtMoney(s.today_total)}</div><div class="sub">${esc(s.today)}</div></div>
    <div class="stat ${income ? "green" : "red"}"><div class="label">本月${label}</div><div class="value">${fmtMoney(s.month_total)}</div><div class="sub">${esc(s.month)} 月合计</div></div>
    <div class="stat amber"><div class="label">区间${label}合计</div><div class="value">${fmtMoney(s.range_total)}</div><div class="sub">${s.range_count} 笔 · 日均 ${fmtMoney(s.range_daily_avg)}</div></div>
    <div class="stat"><div class="label">区间天数</div><div class="value">${s.range_days || 0}</div><div class="sub">最大类型：${top ? esc(top.category) + " " + fmtMoney(top.amount) : "—"}</div></div>
    ${feeCard}`;
  const scope = `统计区间 ${s.date_from || "最早"} ~ ${s.date_to || "至今"}`;
  $("oeStatsHint").textContent = income
    ? `${scope} · 仅统计其他收入（含入库单带出的供应商补偿；支出请切到顶部「其他支出」）`
    : `${scope} · 仅统计其他支出（入库运卸费已计入商品成本，不计入此合计）`;
  $("oeListHint").textContent = `${scope} · ${label}合计 ${fmtMoney(s.range_total)}`;
}

function renderOeTables(s) {
  const income = OE_SCOPE === "income";
  const label = income ? "收入" : "支出";
  const color = income ? "var(--green)" : "var(--red)";
  const barCls = income ? "up" : "down";       // 收入柱绿色、支出柱红色
  const empty = `该区间暂无${label}`;
  // 按日：柱状图 + 明细表
  const days = s.by_day || [];
  const box = $("oeChart");
  if (!days.length) {
    box.innerHTML = `<div class="mv-chart-title">${empty}</div>`;
  } else {
    const max = Math.max(1, ...days.map((d) => Math.abs(d.amount)));
    const ordered = [...days].reverse();  // 图表按时间正序
    box.innerHTML = `<div class="mv-chart-title">每日${label}（元，共 ${days.length} 天有${label}）</div><div class="mv-chart">` +
      ordered.map((d) => `<div class="mv-col" title="${d.date}：${fmtMoney(d.amount)}（${d.count} 笔）">
        <span class="mv-val">${Math.round(d.amount)}</span>
        <div class="mv-track"><div class="mv-bar ${barCls}" style="height:${Math.max(2, Math.round((Math.abs(d.amount) / max) * 100))}%"></div></div>
        <div class="mv-x">${d.date.slice(5)}</div></div>`).join("") + `</div>`;
  }
  const dt = $("oeDayTable");
  dt.innerHTML = `<thead><tr><th>日期</th><th class="num">笔数</th><th class="num">金额</th></tr></thead><tbody>` +
    (days.length
      ? days.map((d) => `<tr><td class="mono">${d.date}</td><td class="num mono">${d.count}</td>
          <td class="num mono" style="color:${color}">${fmtMoney(d.amount)}</td></tr>`).join("") +
        `<tr><td><b>合计</b></td><td class="num mono"><b>${s.range_count}</b></td><td class="num mono"><b>${fmtMoney(s.range_total)}</b></td></tr>`
      : `<tr><td colspan="3" class="empty">${empty}</td></tr>`) + `</tbody>`;

  const months = s.by_month || [];
  const mt = $("oeMonthTable");
  // 环比颜色：支出涨=红（花得多），收入涨=绿（收得多）
  const upColor = income ? "var(--green)" : "var(--red)";
  const downColor = income ? "var(--red)" : "var(--green)";
  mt.innerHTML = `<thead><tr><th>月份</th><th class="num">笔数</th><th class="num">金额</th><th class="num">环比</th></tr></thead><tbody>` +
    (months.length
      ? months.map((m, i) => {
        const prev = months[i + 1];  // 倒序排列，下一项即上一个月
        const delta = prev && prev.amount ? ((m.amount - prev.amount) / Math.abs(prev.amount)) * 100 : null;
        const txt = delta == null ? "—" : `${delta >= 0 ? "+" : ""}${delta.toFixed(1)}%`;
        const dcolor = delta == null ? "var(--muted)" : delta >= 0 ? upColor : downColor;
        return `<tr><td class="mono">${m.month}</td><td class="num mono">${m.count}</td>
          <td class="num mono" style="color:${color}">${fmtMoney(m.amount)}</td>
          <td class="num mono" style="color:${dcolor}">${txt}</td></tr>`;
      }).join("") +
        `<tr><td><b>合计</b></td><td class="num mono"><b>${s.range_count}</b></td><td class="num mono"><b>${fmtMoney(s.range_total)}</b></td><td></td></tr>`
      : `<tr><td colspan="4" class="empty">${empty}</td></tr>`) + `</tbody>`;

  const cats = s.by_category || [];
  const pct = (v) => (s.range_total ? (v / s.range_total) * 100 : 0);
  const ct = $("oeCatTable");
  ct.innerHTML = `<thead><tr><th>${income ? "收入类型" : "费用类型"}</th><th class="num">笔数</th><th class="num">金额</th><th class="num">占比</th></tr></thead><tbody>` +
    (cats.length
      ? cats.map((c) => `<tr><td><span class="badge ${income ? "income" : "expense"}">${esc(c.category)}</span></td><td class="num mono">${c.count}</td>
          <td class="num mono" style="color:${color}">${fmtMoney(c.amount)}</td><td class="num mono">${pct(c.amount).toFixed(1)}%</td></tr>`).join("") +
        `<tr><td><b>合计</b></td><td class="num mono"><b>${s.range_count}</b></td><td class="num mono"><b>${fmtMoney(s.range_total)}</b></td><td class="num mono">100%</td></tr>`
      : `<tr><td colspan="4" class="empty">${empty}</td></tr>`) + `</tbody>`;
}

/** 类型下拉建议 = 后端预设 + 已用过的自定义类型 */
function oeFillCategories(s) {
  const presets = (s && s.presets) || [];
  if ($("oeCategoryList")) $("oeCategoryList").innerHTML = presets.map((c) => `<option value="${esc(c)}"></option>`).join("");
  const used = [...new Set(OE_ROWS.map((r) => r.category))].sort();
  if (!$("oeFilterCat")) return;
  const cur = $("oeFilterCat").value;
  $("oeFilterCat").innerHTML = `<option value="">全部类型</option>` +
    used.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  $("oeFilterCat").value = used.includes(cur) ? cur : "";
}

function renderOtherExpenseList() {
  const income = OE_SCOPE === "income";
  const cat = $("oeFilterCat").value;
  const kws = splitSearchKeywords($("oeSearch").value);
  // 支出页签看正数（开支），收入页签看负数（供应商补偿 / 手工登记的其他收入，显示为正数金额）
  // 商品运卸费（inbound_fee）已计入商品成本，不混在「其他支出」列表里，统一到「商品运卸费」页签看
  let rows = OE_ROWS.filter((r) => (income ? (Number(r.amount) || 0) < 0 : (Number(r.amount) || 0) >= 0)
    && r.ref_type !== "inbound_fee" && r.ref_type !== "inbound_fee_pending");
  if (cat) rows = rows.filter((r) => r.category === cat);
  if (kws.length) rows = rows.filter((r) => searchHit([r.category, r.remark, r.operator, r.date].join(" "), kws, [r.category, ...prodCatsOf(r.product_id, r.product_name)]));
  const t = $("oeTable");
  t.innerHTML = `<thead><tr>
    <th>日期</th><th>费用类型</th><th class="num">金额</th><th>操作员</th><th>备注</th><th style="width:120px;"></th></tr></thead><tbody>` +
    (rows.length
      ? rows.map((r) => {
        const neg = (Number(r.amount) || 0) < 0;    // 收入行（存负数）
        const amt = neg ? -Number(r.amount) : Number(r.amount);
        const fee = Math.abs(Number(r.fee) || 0);   // 其中转账手续费（已含在 amt 里）
        const badge = neg ? "income" : "expense";
        // 来源标签：管理账实时同步 / 入库运卸费 / 历史仅开支 / 供应商补偿 / 金额调整
        const src = r.ref_type === "ledger_sync"
          ? { cls: " lg-b-hq", text: "管理账同步", tip: "由「管理账中心」新增并实时同步到此视图，修改或删除请前往「公司台账明细」" }
          : r.ref_type === "inbound_fee"
          ? { cls: " pack", text: "入库单·已入成本", tip: "入库单带出的运费/装卸费/手续费：已计入该批次成本（随销量在毛利中扣减），这里留档备查，报表期间费用不再重复扣" }
          : r.ref_type === "inbound_fee_pending"
            ? { cls: "", text: "入库单·待摊", tip: "还没指定批次，等该商品下次有数量入库时自动并入；不计入其他支出" }
            : r.ref_type === "inbound_fee_exp"
            ? { cls: "", text: "入库单·仅开支（历史）", tip: "历史数量为 0 且未指定归属批次：未进商品成本，仍按其他支出计；以后请把它并入对应入库单" }
            : r.ref_type === "inbound_comp"
              ? { cls: "", text: "入库单·补偿", tip: "入库单带出的供应商补偿：冲减期间费用、计入财务报表净利" }
              : r.ref_type === "inbound"
                ? { cls: "", text: "入库单", tip: "入库单金额调整：只影响开支、不改商品成本" }
                : r.ref_type === "outbound"
                  ? { cls: "", text: "出库单", tip: "出库单金额调整：只影响开支、不改商品成本" }
                  : null;
        return `<tr>
        <td class="mono">${esc(r.date)}</td>
        <td><span class="badge ${badge}">${esc(r.category)}</span>${payTag(r.pay_status)}${src ? ` <span class="badge${src.cls}" title="${src.tip}">来自${src.text}</span>` : ""}</td>
        <td class="num mono" style="color:${neg ? "var(--green)" : "var(--red)"}">${neg ? "+" : ""}${fmtMoney(amt)}${fee ? `<div class="muted" style="font-size:11px;font-weight:400;">含手续费 ${fmtMoney(fee)}</div>` : ""}</td>
        <td>${esc(r.operator) || "—"}</td>
        <td class="muted" style="max-width:260px;">${renderRemarkHtml(r.remark)}</td>
        <td>${r.ref_type === "ledger_sync"
          ? `<button class="btn sm ghost" onclick="lgSwitchTab('entries')">去台账看 →</button>`
          : (r.ref_type
            ? `<span class="muted" style="font-size:12px;">随单据自动维护</span>`
            : `<span class="muted" style="font-size:12px;">只读留档</span>`)}</td></tr>`;
      }).join("")
      : `<tr><td colspan="6" class="empty">${income ? "该区间暂无其他收入（管理账新增收入与入库供应商补偿会自动显示在这里）" : "该区间暂无支出（管理账中心新增的记录会自动同步显示在这里）"}</td></tr>`) + `</tbody>`;
  const sum = rows.reduce((a, r) => a + Math.abs(Number(r.amount) || 0), 0);
  $("oeListSum").textContent = `共 ${rows.length} 笔 · ${income ? "收入" : "支出"}合计 ${fmtMoney(sum)}`;
}

/** 当前页签对应的明细渲染（搜索框 / 类型筛选统一走这里） */
function oeRenderList() {
  if (OE_SCOPE === "product_fee") renderProductFeeList();
  else renderOtherExpenseList();
}

/** 商品运卸费明细：按「入库单」聚合运费/装卸费/手续费，标出归属批次与是否已计入成本 */
function renderProductFeeList() {
  const kws = splitSearchKeywords($("oeSearch")?.value);
  let rows = OE_ROWS.filter((r) =>
    r.ref_type === "inbound_fee" || r.ref_type === "inbound_fee_pending" || r.ref_type === "inbound_fee_exp");
  if (kws.length) {
    rows = rows.filter((r) => searchHit(
      [r.product_name, r.ref_code, r.fee_for_code, r.remark, r.operator, r.date].join(" "), kws, prodCatsOf(r.product_id, r.product_name)));
  }
  const groups = new Map();
  rows.forEach((r) => {
    const key = r.ref_id || r.id;
    let g = groups.get(key);
    if (!g) {
      g = {
        date: r.date || "", product: r.product_name || "", refCode: r.ref_code || "",
        feeForCode: r.fee_for_code || "",
        pending: r.ref_type === "inbound_fee_pending",
        legacy: r.ref_type === "inbound_fee_exp",
        freight: 0, handling: 0, fee: 0, remark: r.remark || "", operator: r.operator || "",
      };
      groups.set(key, g);
    }
    const amt = Math.abs(Number(r.amount) || 0);
    if (r.category === "运费") g.freight = round2(g.freight + amt);
    else if (r.category === "装卸费") g.handling = round2(g.handling + amt);
    else g.fee = round2(g.fee + amt);   // 转账手续费（以及自定义类型兜底）
  });
  const list = [...groups.values()]
    .map((g) => ({ ...g, total: round2(g.freight + g.handling + g.fee) }))
    .sort((a, b) => (b.date || "").localeCompare(a.date || ""));
  const t = $("oeTable");
  t.innerHTML = `<thead><tr>
    <th>日期</th><th>商品</th><th class="num">运费</th><th class="num">装卸费</th><th class="num">手续费</th>
    <th class="num">合计</th><th>归属入库单</th><th>状态</th><th>备注</th></tr></thead><tbody>` +
    (list.length
      ? list.map((g) => `<tr>
        <td class="mono">${esc(g.date)}</td>
        <td><b>${esc(g.product) || "—"}</b>${g.refCode ? `<div class="muted" style="font-size:11px;">${esc(g.refCode)}</div>` : ""}</td>
        <td class="num mono">${g.freight ? fmtMoney(g.freight) : "—"}</td>
        <td class="num mono">${g.handling ? fmtMoney(g.handling) : "—"}</td>
        <td class="num mono">${g.fee ? fmtMoney(g.fee) : "—"}</td>
        <td class="num mono"><b>${fmtMoney(g.total)}</b></td>
        <td class="mono">${g.pending ? "待下次入库" : (g.feeForCode ? esc(g.feeForCode) : (g.legacy ? "—" : "本单批次"))}</td>
        <td>${g.pending
          ? `<span class="badge" title="待摊：还没指定批次，等该商品下一次有数量入库时自动并入；如果下次也填了相同金额，会提醒是否跳过">待摊·等下次入库</span>`
          : (g.legacy
            ? `<span class="badge" title="历史数量 0 且未指定归属批次：未进商品成本，仍按其他支出计；建议改到对应入库单">历史·仅开支</span>`
            : `<span class="badge pack" title="已并入该批次到岸成本，卖货时随 FIFO 在商品毛利中结转">已计入成本</span>`)}</td>
        <td class="muted" style="max-width:260px;">${renderRemarkHtml(g.remark)}</td>
      </tr>`).join("")
      : `<tr><td colspan="9" class="empty">该区间暂无商品运卸费（入库单上的运费/装卸费/手续费会自动出现在这里）</td></tr>`) +
    `</tbody>`;
  const sum = round2(list.reduce((a, g) => a + g.total, 0));
  const pendingSum = round2(list.filter((g) => g.pending).reduce((a, g) => a + g.total, 0));
  const legacy = round2(list.filter((g) => g.legacy).reduce((a, g) => a + g.total, 0));
  const inCost = round2(sum - pendingSum - legacy);
  $("oeListSum").textContent = `共 ${list.length} 张单 · 已入成本 ${fmtMoney(inCost)}`
    + (pendingSum ? ` · 待摊 ${fmtMoney(pendingSum)}` : "")
    + (legacy ? ` · 历史仅开支 ${fmtMoney(legacy)}` : "");
}

function oeAlertMsg(msg) {  const el = $("oeAlert");
  if (!el) return;
  el.textContent = msg || "";
  el.style.display = msg ? "block" : "none";
}

function oeResetForm() {
  OE_EDIT_ID = null;
  $("oeCategory").value = "";
  $("oeAmount").value = "";
  $("oeFee").value = "";
  $("oeDate").value = today();
  setPay("oePay", "paid");
  clearRemarkField("oeRemark");
  oeApplyScope();
  oeSyncTotal();
  oeAlertMsg("");
}

/* 金额 + 手续费 = 这笔开支实际入账的钱，边填边提示，避免以为手续费没算进去 */
function oeSyncTotal() {
  const hint = $("oeTotalHint");
  if (!hint) return;
  if (OE_SCOPE === "income") { hint.textContent = "转账手续费并入这笔开支，金额填「转出金额」即可"; return; }
  const amt = +$("oeAmount").value || 0, fee = +$("oeFee").value || 0;
  hint.textContent = fee
    ? `合计入账 ${fmtMoney(amt + fee)} = 金额 ${fmtMoney(amt)} + 手续费 ${fmtMoney(fee)}`
    : "转账手续费并入这笔开支，金额填「转出金额」即可";
}

function oeEdit(id) {
  const r = OE_ROWS.find((x) => x.id === id);
  if (!r) return;
  OE_EDIT_ID = id;
  // 收入行（负数）编辑时自动切到「其他收入」页签，金额按正数填
  OE_SCOPE = (Number(r.amount) || 0) < 0 ? "income" : "expense";
  $("oeScopeSeg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x.dataset.scope === OE_SCOPE));
  $("oeCategory").value = r.category;
  // 库里 amount 已含手续费，回填时拆回「转出金额 + 手续费」两个框
  const fee = Math.abs(Number(r.fee) || 0);
  $("oeAmount").value = Math.round((Math.abs(Number(r.amount) || 0) - fee) * 100) / 100;
  $("oeFee").value = fee || "";
  $("oeDate").value = r.date;
  setRemarkValue("oeRemark", r.remark);   // 已有附件拆到标签区，文本框只留纯文本
  setPay("oePay", r.pay_status);
  oeApplyScope();
  oeSyncTotal();
  $("oeSaveBtn").textContent = "✓ 保存修改";
  oeAlertMsg(`正在修改 ${r.date}「${r.category}」${fmtMoney(Math.abs(Number(r.amount) || 0))}${fee ? `（含手续费 ${fmtMoney(fee)}）` : ""}（保存后覆盖原记录）`);
  if (typeof openDrawer === "function") openDrawer("oeDrawer");
  $("oeCategory").focus();
}

async function oeSubmit() {
  const category = ($("oeCategory").value || "").trim();
  const amount = +$("oeAmount").value;
  const income = OE_SCOPE === "income";
  const fee = income ? 0 : (+($("oeFee").value) || 0);
  const date = $("oeDate").value;
  if (!category) { oeAlertMsg(income ? "请填写收入类型（如 供应商补偿 / 返利）" : "请填写费用类型（如 网线费 / 安装费 / 机器费 / 样品费）"); return; }
  if (!(amount > 0)) { oeAlertMsg("金额必须大于 0"); return; }
  if (fee < 0) { oeAlertMsg("手续费不能是负数"); return; }
  if (!date) { oeAlertMsg("请选择日期"); return; }
  const payStatus = income ? "paid" : payOf("oePay");
  // 手续费是这笔开支的一部分：入库金额 = 转出金额 + 手续费，fee 单独存一份供明细查看
  const total = Math.round((amount + fee) * 100) / 100;
  const body = { category, amount: total, fee, date, remark: remarkValue("oeRemark"), pay_status: payStatus, kind: OE_SCOPE };
  const editing = !!OE_EDIT_ID;
  return ActionGuard.run(`oeSubmit:${OE_EDIT_ID || 0}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `${editing ? "修改" : "登记"}${income ? "其他收入" : "其他支出"}：${category}`,
        summary: `${fmtMoney(total)} · ${date}`,
        method: editing ? "PUT" : "POST",
        path: editing ? `/api/other-expenses/${OE_EDIT_ID}` : "/api/other-expenses",
        body,
        dedupe_key: TaskQueue.contentDedupeKey(`oe:${editing ? OE_EDIT_ID : "new"}`, body),
        allow_recent_done_dedupe_sec: 5,
        onDone: () => {
          if ($("oeDateFrom").value && date < $("oeDateFrom").value) $("oeDateFrom").value = date;
          if ($("oeDateTo").value && date > $("oeDateTo").value) $("oeDateTo").value = date;
          loadOtherExpensePage();
        },
      });
      oeResetForm();
      if (typeof closeDrawer === "function") closeDrawer("oeDrawer");
      toast(r.message || "已加入队列处理，可先关闭窗口", 3600);
    } catch (e) { oeAlertMsg("保存失败：" + e.message); }
  }, { loadingText: "入队中…" });
}

async function oeDelete(id) {
  const r = OE_ROWS.find((x) => x.id === id);
  if (!(await uiConfirm(r ? `确认删除 ${r.date}「${r.category}」${fmtMoney(r.amount)}？` : "确认删除该开支记录？"))) return;
  return ActionGuard.run(`oeDel:${id}`, async () => {
    try {
      await api("/api/other-expenses/" + id, "DELETE");
      if (OE_EDIT_ID === id) oeResetForm();
      toast("已删除");
      await loadOtherExpensePage();
    } catch (e) { toast("删除失败：" + e.message); }
  });
}

/* =============== 待付款账单（各处勾了「待付款」的单据汇总） =============== */
let PAY_ROWS = [];       // 当前列表（待结清 ± 最近已结清）
let PAY_VIEW = "unpaid"; // unpaid 只看待结清 / all 含最近已结清
const PAY_SRC_BADGE = { "入库": "in", "入仓": "income", "出库": "out", "其他收支": "expense", "手动记账": "adjust", "代发": "pack" };

async function loadPayablesPage() {
  try {
    const d = await api(`/api/payables?include_paid=${PAY_VIEW === "all" ? 1 : 0}`);
    PAY_ROWS = d.items || [];
    renderPayStats(d.total || {});
    renderPayables();
    renderPayBadge(d.total || {});
    payAlertMsg("");
    // 停在「代发」页签时，刷新按钮/其它页面的操作都要让代发列表同步刷新
    if (DS_LOADED && $("pay-panel-dropship") && $("pay-panel-dropship").style.display !== "none") loadDropshipBills();
  } catch (e) {
    payAlertMsg("加载待付款账单失败：" + e.message);
    $("payTable").innerHTML = `<tbody><tr><td class="empty">加载失败：${esc(e.message)}</td></tr></tbody>`;
  }
}

function paySwitchView(btn) {
  $("paySeg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  PAY_VIEW = btn.dataset.view === "all" ? "all" : "unpaid";
  loadPayablesPage();   // 切视图重新拉取，关键词 / 日期筛选条件保留，列表与合计立即重算
}

/** 当前筛选条件：关键词 + 日期区间（起止都按单据日期 YYYY-MM-DD 比较） */
function payFilter() {
  return {
    kwRaw: ($("paySearch") ? $("paySearch").value : "").trim(),
    from: $("payFrom") ? $("payFrom").value : "",
    to: $("payTo") ? $("payTo").value : "",
  };
}

/** 日期框有空值 / 有值时切换 .has-value：空值显示自己的占位文案，避免露出浏览器自带的「年/月/日」掩码 */
function datePhSync(ids) {
  ids.forEach((id) => {
    const el = $(id);
    if (el && el.parentElement) el.parentElement.classList.toggle("has-value", !!el.value);
  });
}

function paySyncDatePh() {
  datePhSync(["payFrom", "payTo"]);
}

/** 清空关键词与日期区间，恢复到全部账单 */
function payClearFilter() {
  if ($("paySearch")) $("paySearch").value = "";
  if ($("payFrom")) $("payFrom").value = "";
  if ($("payTo")) $("payTo").value = "";
  renderPayables();
}

/** 先按关键词、再按日期区间过滤出要展示的账单（同时报告被排除的「无日期」笔数） */
function payFilterRows() {
  const f = payFilter();
  const kws = splitSearchKeywords(f.kwRaw);
  let rows = PAY_ROWS;
  if (kws.length) {
    rows = rows.filter((r) =>
      searchHit([r.date, r.source, r.title, r.sub, r.code, r.remark, r.operator].join(" "), kws, prodCatsOf(r.product_id, r.title)));
  }
  let undated = 0;
  if (f.from || f.to) {
    const keep = [];
    rows.forEach((r) => {
      if (!r.date) { undated += 1; return; }   // 没日期的单据无法证明落在区间内，不计入合计
      if ((!f.from || r.date >= f.from) && (!f.to || r.date <= f.to)) keep.push(r);
    });
    rows = keep;
  }
  return { rows, undated, active: !!(kws.length || f.from || f.to), f };
}

/** 筛选结果实时合计：笔数 + 总金额（应付 + 应收）+ 已结清拆分；关键词 / 日期一变就重算 */
function renderPaySum(rows, undated, active, f) {
  const el = $("paySum");
  if (!el) return;
  const outSum = rows.filter((r) => r.direction !== "in").reduce((a, r) => a + r.amount, 0);
  const inSum = rows.filter((r) => r.direction === "in").reduce((a, r) => a + r.amount, 0);
  // 已结清的行同样按结清金额参与汇总（后端对已结清单据返回结清值，不是剩余 0）
  const paidRows = rows.filter((r) => (r.pay_status || "paid") === "paid");
  const paidSum = paidRows.reduce((a, r) => a + (r.amount || 0), 0);
  const range = (f.from || f.to) ? `${f.from || "最早"} ~ ${f.to || "最新"}` : "";
  const cond = [range ? `日期 ${range}` : "", f.kwRaw ? `关键词「${f.kwRaw}」` : ""].filter(Boolean).join(" + ");
  el.innerHTML =
    `<span class="pay-sum-label">${active ? "筛选结果" : "当前列表"}</span>` +
    `<span><b>${rows.length}</b> 笔${rows.length === PAY_ROWS.length ? "" : ` <span class="muted">/ 共 ${PAY_ROWS.length} 笔</span>`}</span>` +
    `<span class="pay-sum-total">合计${paidRows.length ? "（含已结清）" : ""} <b class="mono">${fmtMoney(outSum + inSum)}</b></span>` +
    `<span class="muted">应付 <b class="mono" style="color:var(--danger, #dc2626);">${fmtMoney(outSum)}</b>`
    + ` ／ 应收 <b class="mono" style="color:var(--green, #16a34a);">${fmtMoney(inSum)}</b></span>` +
    (paidRows.length
      ? `<span class="muted">已结清 <b>${paidRows.length}</b> 笔 <b class="mono" style="color:var(--green, #16a34a);">${fmtMoney(paidSum)}</b></span>`
      : "") +
    (undated ? `<span class="muted">${undated} 笔无日期未计入</span>` : "") +
    `<span class="grow"></span>` +
    (cond ? `<span class="muted">已按 ${cond} 筛选</span>` : "");
}

function payAlertMsg(msg) {
  const el = $("payAlert");
  if (!el) return;
  el.textContent = msg || "";
  el.style.display = msg ? "block" : "none";
}

function renderPayStats(t) {
  const box = $("payStats");
  if (!box) return;
  const payable = t.payables_amount || 0;
  const recv = t.receivables_amount || 0;
  const paidOut = t.paid_payables_amount || 0;
  const paidIn = t.paid_receivables_amount || 0;
  box.innerHTML = `
    <div class="stat red"><div class="label">待付款（应付）</div><div class="value">${fmtMoney(payable)}</div><div class="sub">要付出去的钱</div></div>
    <div class="stat"><div class="label">待收款（应收）</div><div class="value">${fmtMoney(recv)}</div><div class="sub">要收进来的钱</div></div>
    <div class="stat amber"><div class="label">待结清笔数</div><div class="value">${t.unpaid_count || 0}</div><div class="sub">合计 ${fmtMoney(payable + recv)}</div></div>
    <div class="stat"><div class="label">最近已结清</div><div class="value">${t.paid_count || 0}</div><div class="sub">应付 ${fmtMoney(paidOut)} ／ 应收 ${fmtMoney(paidIn)}（最近 30 天，可撤销）</div></div>`;
}

function renderPayables() {
  const t = $("payTable");
  if (!t) return;
  const { rows, undated, active, f } = payFilterRows();
  paySyncDatePh();
  // 已结清的行按结清金额单独汇总（后端口径：已结清返回结清值，不是剩余 0）
  const settledRows = rows.filter((r) => (r.pay_status || "paid") === "paid");
  const settledSum = settledRows.reduce((a, r) => a + (r.amount || 0), 0);
  t.innerHTML = `<thead><tr>
      <th style="width:34px;"><input type="checkbox" onchange="payToggleAll(this)" /></th>
      <th style="width:102px;">日期</th><th style="width:96px;">来源</th><th>具体事物 / 款项</th>
      <th class="num" style="width:150px;">金额</th><th style="width:88px;">操作员</th><th style="width:180px;"></th>
    </tr></thead><tbody>` +
    (rows.length
      ? rows.map((r) => {
        const paid = (r.pay_status || "paid") === "paid";   // 部分付款还没结清，仍按待办展示
        const color = r.direction === "in" ? "var(--green, #16a34a)" : "var(--danger, #dc2626)";
        const money = `${r.direction === "in" ? "应收" : "应付"} ${fmtMoney(r.amount)}`;
        return `<tr${paid ? ' style="opacity:.55;"' : ""}>
          <td><input type="checkbox" class="pay-pick" value="${esc(r.kind)}|${r.id}" /></td>
          <td class="mono">${esc(r.date)}</td>
          <td><span class="badge ${PAY_SRC_BADGE[r.source] || "adjust"}">${esc(r.source)}</span></td>
          <td><b>${esc(r.title)}</b>${r.code ? ` <span class="muted">${esc(r.code)}</span>` : ""}${payTag(r.partial ? "partial" : r.pay_status)}
            <div class="muted" style="font-size:12px;">${esc(r.sub)}${r.remark ? " · " + renderRemarkHtml(r.remark, { compact: true }) : ""}</div></td>
          <td class="num mono"><b style="color:${color};">${money}</b></td>
          <td>${esc(r.operator) || "—"}</td>
          <td class="num">${paid
            ? `<span class="muted">已结清 ${esc(r.paid_at)}</span>
               <button class="btn sm secondary" onclick="payBill('${r.kind}',${r.id},false)">撤销</button>`
            : `<span class="pay-actions">
                 <button class="btn sm secondary" onclick="goPage('${r.page}')">查看</button>
                 <button class="btn sm green" onclick="payBill('${r.kind}',${r.id},true)">已支付</button>
               </span>`}</td>
        </tr>`;
      }).join("")
      : `<tr><td colspan="7" class="empty">${active && PAY_ROWS.length
        ? "没有符合筛选条件的账单（可点「清空筛选」看全部）"
        : (PAY_VIEW === "all" ? "没有账单" : "没有待结清的账单")}</td></tr>`) +
    `</tbody>` +
    (rows.length
      ? `<tfoot><tr>
          <td></td>
          <td><b>${active ? "筛选合计" : "列出合计"}</b></td>
          <td class="muted" colspan="2">${rows.length} 笔${PAY_VIEW === "all" ? "（含已结清）" : ""}</td>
          <td class="num mono"><b>应付 ${fmtMoney(rows.filter((r) => r.direction !== "in").reduce((a, r) => a + r.amount, 0))}
            ／ 应收 ${fmtMoney(rows.filter((r) => r.direction === "in").reduce((a, r) => a + r.amount, 0))}</b>
            ${settledRows.length ? `<div class="muted" style="font-size:12px;font-weight:400;">其中已结清 ${settledRows.length} 笔 ${fmtMoney(settledSum)}</div>` : ""}</td>
          <td colspan="2"></td></tr></tfoot>`
      : "");
  renderPaySum(rows, undated, active, f);
}

/* ---------- 已支付确认弹窗（可顺手记一笔转账手续费 → 其他收支） ---------- */
let PAY_MODAL_OK = null;   // 当前弹窗「确认」后要执行的动作（fee, date）=> Promise

function openPayModal({ title, label, note, onOk }) {
  PAY_MODAL_OK = onOk;
  openModal(`
    <h3>${title} <button class="close" onclick="closeModal()">✕</button></h3>
    <div style="margin-bottom:8px;">${label}</div>
    ${note ? `<div class="muted" style="font-size:12.5px;margin-bottom:12px;">${note}</div>` : ""}
    <div class="form-grid">
      <div class="field">
        <label>转账手续费（选填）</label>
        <input id="payFee" type="number" min="0" step="any" placeholder="0.00" oninput="payFeeCalc()" />
        <div class="field-hint">部分转款会产生手续费：填了会自动记入转账手续费（同步进管理账期间费用）</div>
      </div>
      <div class="field">
        <label>付款 / 手续费入账日期</label>
        <input id="payFeeDate" type="date" value="${today()}" onchange="payFeeCalc()" />
        <div class="field-hint">一般就是实际打款当天</div>
      </div>
    </div>
    <div style="margin:10px 0 6px;">
      <label class="lg-sync-chk">
        <input id="paySyncLedger" type="checkbox" checked onchange="payFeeCalc()" />
        <span>同步记入管理账（实付货款/代发款与手续费自动计入解耦财务净利，撤销支付时同步回退）</span>
      </label>
    </div>
    <p class="hint" id="payFeeTip"></p>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn green" onclick="payModalSubmit()">✓ 确认已支付</button>
    </div>`);
  payFeeCalc();
  const el = $("payFee");
  if (el) el.focus();
}

/** 手续费与同步管理账实时提示 */
function payFeeCalc() {
  const tip = $("payFeeTip");
  if (!tip) return;
  const fee = parseFloat(($("payFee") || {}).value) || 0;
  const day = ($("payFeeDate") || {}).value || today();
  const sync = !($("paySyncLedger") && !$("paySyncLedger").checked);
  const feeTxt = fee > 0 ? `手续费 <b>${fmtMoney(fee)}</b>（${esc(day)}）` : "";
  if (sync) {
    tip.innerHTML = fee > 0
      ? `将同步记入管理账：本次实付金额 + ${feeTxt}。`
      : `将同步记入管理账（入账日期 ${esc(day)}），无需再去 AI 随手记重复录入。`;
  } else {
    tip.innerHTML = fee > 0
      ? `未勾选同步管理账，仅记旧版其他收支：${feeTxt}。`
      : "未勾选同步管理账：仅修改本页付款状态，不影响管理账财务净利。";
  }
}

async function payModalSubmit() {
  const ok = PAY_MODAL_OK;
  if (!ok) return;
  const fee = parseFloat(($("payFee") || {}).value) || 0;
  if (fee < 0) { toast("手续费不能为负数"); return; }
  const day = ($("payFeeDate") || {}).value || today();
  const syncLedger = $("paySyncLedger") ? !!$("paySyncLedger").checked : true;
  PAY_MODAL_OK = null;
  closeModal();
  await ok(fee, day, syncLedger);
}

/** 标记已支付/撤销：支付时弹窗可填手续费；默认同步记入中央管理账，撤销时同步回退 */
async function payBill(kind, id, paid) {
  const r = PAY_ROWS.find((x) => x.kind === kind && x.id === id);
  const plain = r ? `${r.source}「${r.title}」${fmtMoney(r.amount)}` : "";
  const label = r ? `<b>${esc(r.source)}</b>「${esc(r.title)}」<b class="mono">${fmtMoney(r.amount)}</b>` : "";
  const isDs = kind === "dropship" || kind === "dropship_item";
  if (!paid) {
    if (!(await uiConfirm(`确认撤销？\n${plain}\n撤销后将同步从管理账撤回该笔已同步记录并回到待付款账单。`))) return;
    return submitPayDoc({ kind, id, paid: false, fee: 0, sync_to_ledger: true });
  }
  openPayModal({
    title: "确认已支付",
    label,
    note: isDs
      ? "默认同步记入管理账「货款/包材/代发实付（代发结款）」，让解耦财务净利直接生效。"
      : "确认后将更新本单付款状态，并默认同步记入管理账中心。",
    onOk: (fee, day, syncLedger) => submitPayDoc({ kind, id, paid: true, fee, date: day, sync_to_ledger: syncLedger }),
  });
}

async function submitPayDoc({ kind, id, paid, fee, date, sync_to_ledger = true }) {
  return ActionGuard.run(`payDoc:${kind}:${id}:${paid ? 1 : 0}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `${paid ? "确认支付" : "撤销付款"}：${kind} #${id}`,
        summary: fee ? `含手续费 ${fmtMoney(fee)}` : (date || today()),
        method: "POST",
        path: "/api/payables/pay",
        body: { kind, id, paid, fee, date, sync_to_ledger },
        dedupe_key: `pay_doc:${kind}:${id}:${paid ? 1 : 0}`,
        allow_recent_done_dedupe_sec: 5,
        onDone: () => {
          loadPayablesPage();
          if (DS_LOADED) loadDropshipBills();
        },
      });
      toast(r.message || "已加入付款队列处理", 3600);
    } catch (e) { toast("操作失败：" + e.message); }
  });
}

/* ---------- 列表的批量勾选（待付款账单 / 鲜货入库共用） ---------- */
/** 表头那个勾选框：勾/取消它所在表格里的所有行（.pay-pick 账单 / .fin-pick 鲜货入库） */
function payToggleAll(cb) {
  const checked = !!(cb && cb.checked);
  const table = cb && cb.closest ? cb.closest("table") : null;
  (table || document).querySelectorAll(".pay-pick, .fin-pick").forEach((x) => { x.checked = checked; });
  // 鲜货入库页：把勾选同步到 FIN_PICK，并刷新合计与按钮文案
  if (table && table.id === "finTable") {
    FIN_PICK.clear();
    if (checked) {
      document.querySelectorAll("#finTable .fin-pick").forEach((x) => {
        const id = +x.value;
        if (id) FIN_PICK.add(id);
      });
    }
    finSummary();
  }
}

/** 勾选的账单 → [{kind, id}]（复选框值形如 "inbound|12"） */
function payPicked() {
  return [...document.querySelectorAll("#payTable .pay-pick")].filter((x) => x.checked).map((x) => {
    const [kind, id] = String(x.value).split("|");
    return { kind, id: Number(id) };
  }).filter((x) => x.kind && Number.isFinite(x.id));
}

/** 批量标记已支付 / 撤销：支付时弹窗可填手续费（整批只记一笔），按 kind 分组提交 */
async function payBatch(paid) {
  const picked = payPicked();
  if (!picked.length) { toast("请先勾选要处理的账单"); return; }
  const amount = picked.reduce((a, p) => {
    const r = PAY_ROWS.find((x) => x.kind === p.kind && x.id === p.id);
    return a + (r ? r.amount : 0);
  }, 0);
  if (!paid) {
    if (!(await uiConfirm(`批量撤销：${picked.length} 笔，合计 ${fmtMoney(amount)}？\n撤销后将同步从管理账撤回已同步记录。`))) return;
    return submitPayBatch(picked, false, 0, "", true);
  }
  openPayModal({
    title: "批量标记已支付",
    label: `<b>${picked.length}</b> 笔账单，合计 <b class="mono">${fmtMoney(amount)}</b>`,
    note: "默认同步记入管理账中心；整批只记一笔手续费。",
    onOk: (fee, day, syncLedger) => submitPayBatch(picked, true, fee, day, syncLedger),
  });
}

async function submitPayBatch(picked, paid, fee, date, syncLedger = true) {
  const byKind = new Map();
  picked.forEach((p) => {
    if (!byKind.has(p.kind)) byKind.set(p.kind, []);
    byKind.get(p.kind).push(p.id);
  });
  return ActionGuard.run(`payBatch:${paid ? 1 : 0}`, async () => {
    let feeLeft = fee, enqN = 0;
    try {
      for (const [kind, ids] of byKind) {
        await TaskQueue.enqueueApiCall({
          title: `${paid ? "批量支付" : "批量撤销"} ${kind}（${ids.length} 笔）`,
          summary: feeLeft ? `含手续费 ${fmtMoney(feeLeft)}` : (date || today()),
          method: "POST",
          path: "/api/payables/pay-batch",
          body: { kind, ids, paid, fee: feeLeft, date, sync_to_ledger: syncLedger },
          dedupe_key: TaskQueue.contentDedupeKey(`pay_batch:${kind}:${paid ? 1 : 0}`, ids),
          allow_recent_done_dedupe_sec: 5,
          onDone: () => {
            loadPayablesPage();
            if (DS_LOADED) loadDropshipBills();
          },
        });
        feeLeft = 0;
        enqN++;
      }
      toast(`已加入队列处理 ${enqN} 组批量付款任务，完成后自动刷新`, 3800);
    } catch (e) { toast("批量操作失败：" + e.message); }
  });
}

/* ---------- 待付款账单：代发页签 ----------
   出库单里命中「代发商品」（关联结算没挂库存大类）的成本自动登记成应付给代发方的账单；
   这里按出库单分组，逐规格列「单价 × 单量 = 金额」，方便核对付款。付款状态不影响财务报表。 */
let DS_GROUPS = [];      // 当前代发列表（按「商品 + 规格 + 单位」跨单合并）
let DS_VIEW = "unpaid";  // unpaid 只看待结清 / all 含已结清
let DS_LOADED = false;   // 是否已拉取过（切回来时无需重复拉取，除非有操作）
let DS_TOTAL = {};
let DS_TRUNCATED = false;   // 后端只回最近 N 行（避免上万行把页面拖垮）
let DS_LIMIT = 0;

function payTab(btn) {
  const panel = btn.dataset.panel;
  document.querySelectorAll("#payTabSeg .seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  if ($("pay-panel-bill")) $("pay-panel-bill").style.display = panel === "pay-panel-bill" ? "" : "none";
  if ($("pay-panel-dropship")) $("pay-panel-dropship").style.display = panel === "pay-panel-dropship" ? "" : "none";
  const hint = $("payTabHint");
  if (hint) hint.textContent = panel === "pay-panel-dropship"
    ? "代发：按「商品 + 规格 + 出库日期」分行，按天核对「单价 × 单量 = 代发成本」"
    : "账单：入库 / 出库 / 其他收支 / 手动记账的待结清项；代发应付在「代发」页签里单独看";
  if (panel === "pay-panel-dropship") loadDropshipBills();
}

async function loadDropshipBills() {
  try {
    const from = $("dsFrom") ? $("dsFrom").value : "";
    const to = $("dsTo") ? $("dsTo").value : "";
    // 日期区间交给服务端过滤：这样被截断（只回最近 N 行）时也能查到更早的日期
    const qs = new URLSearchParams({ include_paid: DS_VIEW === "all" ? "1" : "0" });
    if (from) qs.set("date_from", from);
    if (to) qs.set("date_to", to);
    const d = await api(`/api/payables/dropship?${qs.toString()}`);
    DS_GROUPS = d.groups || [];
    DS_TOTAL = d.total || {};
    DS_TRUNCATED = !!d.truncated;
    DS_LIMIT = d.limit || 0;
    DS_LOADED = true;
    // 列表被截断时给一句提示（合计仍按全部算，兼容后端精准 unpaid_total），并说明缩小范围的办法
    const srvUnpaid = DS_TOTAL.unpaid_total != null ? Number(DS_TOTAL.unpaid_total) : Number(DS_TOTAL.pending_amount || 0);
    dsAlert(d.truncated
      ? `共 ${DS_TOTAL.groups || 0} 行（按商品+规格+日期分行），这里只列最近 ${DS_LIMIT} 行；全部待结清合计 ${fmtMoney(srvUnpaid)}。用上面的日期区间可以缩小范围。`
      : "");
    renderDropshipBills();
  } catch (e) {
    dsAlert("加载代发应付失败：" + e.message);
    const t = $("dsTable");
    if (t) t.innerHTML = `<tbody><tr><td colspan="8" class="empty">加载失败：${esc(e.message)}</td></tr></tbody>`;
  }
}

function dsSwitchView(btn) {
  $("dsSeg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  DS_VIEW = btn.dataset.view === "all" ? "all" : "unpaid";
  loadDropshipBills();
}

function dsClearFilter() {
  if ($("dsSearch")) $("dsSearch").value = "";
  if ($("dsFrom")) $("dsFrom").value = "";
  if ($("dsTo")) $("dsTo").value = "";
  loadDropshipBills();   // 日期是服务端过滤，清空后要重新拉取
}

function dsAlert(msg) {
  const el = $("dsAlert");
  if (!el) return;
  el.style.display = msg ? "block" : "none";
  el.textContent = msg || "";
}

/** 关键词 / 日期筛选（行 = 商品+规格+日期；日期已由服务端过滤，这里再兜一次防漏） */
function dsFilterGroups() {
  const kws = splitSearchKeywords($("dsSearch") ? $("dsSearch").value : "");
  const from = $("dsFrom") ? $("dsFrom").value : "";
  const to = $("dsTo") ? $("dsTo").value : "";
  let groups = DS_GROUPS;
  if (kws.length) {
    groups = groups.filter((g) =>
      searchHit([g.customer, g.product_name, g.spec, g.unit, g.operator].join(" "), kws, prodCatsOf(g.product_id, g.product_name, g.category)));
  }
  if (from || to) {
    groups = groups.filter((g) => {
      const a = g.date_from || g.date_to, b = g.date_to || g.date_from;
      if (!a || !b) return false;
      return (!to || a <= to) && (!from || b >= from);
    });
  }
  return { groups, active: !!(kws.length || from || to) };
}

const DS_NUM4 = (v) => { const s = Number(v || 0).toFixed(4).replace(/0+$/, "").replace(/\.$/, ""); return s || "0"; };

let DS_ROWS = [];   // 当前渲染（筛选后）的行，勾选项用它的下标索引

function dsGroupUnpaidAmt(g) {
  if (g.unpaid_amount != null) return Number(g.unpaid_amount) || 0;
  if (g.unpaid_total != null) return Number(g.unpaid_total) || 0;
  return g.pay_status === "unpaid" ? (Number(g.amount) || 0) : 0;
}

function dsGroupPaidAmt(g) {
  if (g.paid_amount != null) return Number(g.paid_amount) || 0;
  if (g.paid_total != null) return Number(g.paid_total) || 0;
  return Math.max(0, (Number(g.amount) || 0) - dsGroupUnpaidAmt(g));
}

function renderDropshipBills() {
  const t = $("dsTable");
  if (!t) return;
  datePhSync(["dsFrom", "dsTo"]);   // 选了日期要收起占位，否则日期文字被占位/掩码盖住看不见
  const { groups, active } = dsFilterGroups();
  DS_ROWS = groups;
  const sum = groups.reduce((a, g) => a + (Number(g.amount) || 0), 0);
  const pend = groups.filter((g) => g.pay_status === "unpaid" || g.pay_status === "partial" || dsGroupUnpaidAmt(g) > 0.004);
  const rowPendAmt = groups.reduce((a, g) => a + dsGroupUnpaidAmt(g), 0);
  const rowPaidAmt = groups.reduce((a, g) => a + dsGroupPaidAmt(g), 0);
  // 未筛选且未截断时若后端返回精准 unpaid_total，优先以服务端精准汇总口径校对
  const srvUnpaidTotal = DS_TOTAL.unpaid_total != null ? Number(DS_TOTAL.unpaid_total) : null;
  const pendAmt = (!active && !DS_TRUNCATED && srvUnpaidTotal != null) ? srvUnpaidTotal : rowPendAmt;
  const paidAmt = (!active && !DS_TRUNCATED && DS_TOTAL.paid_total != null) ? Number(DS_TOTAL.paid_total) : rowPaidAmt;
  const orders = groups.reduce((a, g) => a + (g.order_count || 0), 0);
  // 单量合计 = 各行「单量」相加（不是单据/出库单张数，两者在代发里经常不相等）
  const qtySum = groups.reduce((a, g) => a + (Number(g.quantity) || 0), 0);
  const units = new Set(groups.map((g) => (g.unit || "").trim()).filter(Boolean));
  const qtyUnit = units.size === 1 ? [...units][0] : "";
  const qtyText = `${fmtNum(qtySum)}${qtyUnit ? " " + qtyUnit : ""}`;
  const days = new Set(groups.map((g) => g.date).filter(Boolean)).size;   // 涉及多少个出库日期
  const sumEl = $("dsSum");
  if (sumEl) {
    sumEl.innerHTML =
      `<span class="pay-sum-label">${active ? "筛选结果" : "当前列表"}</span>` +
      `<span><b>${groups.length}</b> 行 <span class="muted">/ ${days} 天 / 单量合计 ${qtyText} · ${orders} 张出库单</span></span>` +
      `<span class="pay-sum-total">合计 <b class="mono">${fmtMoney(sum)}</b></span>` +
      `<span class="muted">待结清 <b class="mono" style="color:var(--danger, #dc2626);">${fmtMoney(pendAmt)}</b></span>` +
      ((DS_VIEW === "all" || paidAmt > 0.004) ? `<span class="muted">已结清 <b class="mono" style="color:var(--green, #16a34a);">${fmtMoney(paidAmt)}</b></span>` : "") +
      `<span class="grow"></span>` +
      (active ? `<span class="muted">已按 ${[$("dsFrom")?.value || $("dsTo")?.value ? "日期" : "", $("dsSearch")?.value.trim() ? "关键词" : ""].filter(Boolean).join(" + ")} 筛选</span>` : "");
  }

  const rows = groups.map((g, idx) => {
    const unpaidPart = dsGroupUnpaidAmt(g);
    const paidPart = dsGroupPaidAmt(g);
    const isPartial = g.pay_status === "partial" || (unpaidPart > 0.004 && paidPart > 0.004);
    const paid = !isPartial && g.pay_status === "paid";
    // 规格已经写在商品名里（如「雪莲果大果8斤」）就不重复显示
    const specTxt = g.spec && !(g.product_name || "").includes(g.spec) ? ` <span class="muted">· ${esc(g.spec)}</span>` : "";
    const statusBadge = isPartial
      ? ` <span class="badge" style="background:rgba(217,119,6,.14);color:#b45309;">部分已付</span>`
      : (paid
        ? ` <span class="badge income">已付</span>`
        : ` <span class="badge expense">未付</span>`);
    const splitSub = isPartial
      ? `<div class="muted" style="font-size:11px;">未付 <b style="color:var(--danger);">${fmtMoney(unpaidPart)}</b> · 已付 <b style="color:var(--green);">${fmtMoney(paidPart)}</b></div>`
      : `<div class="muted" style="font-size:11px;color:${paid ? "var(--green)" : "var(--danger)"};">${paid ? "代发成本已付" : "代发成本待付"} ${fmtMoney(g.amount)}</div>`;
    return `<tr${paid ? ' style="opacity:.58;"' : ""}>
      <td><input type="checkbox" class="ds-pick" value="${idx}" /></td>
      <td class="num mono">${esc(g.date || g.date_from || g.date_to || "")}</td>
      <td><span class="badge adjust">${esc(g.customer || "—")}</span></td>
      <td><b>${esc(g.product_name || "代发商品")}</b>${specTxt}${statusBadge}${splitSub}</td>
      <td class="num mono">${fmtMoney(g.unit_price)}</td>
      <td class="num mono">${DS_NUM4(g.quantity)}${esc(g.unit || "")}</td>
      <td class="num mono"><b style="color:${paid ? "var(--green, #16a34a)" : "var(--danger, #dc2626)"};">${fmtMoney(isPartial ? unpaidPart : g.amount)}</b>${isPartial ? `<div class="muted" style="font-size:11px;">总 ${fmtMoney(g.amount)}</div>` : ""}</td>
      <td class="num">${paid
        ? `<button class="btn sm secondary" title="已付 ${esc(g.paid_at || "")}，点此撤销" onclick="dsMarkPaid(${idx}, false)">已付·撤销</button>`
        : `<button class="btn sm green" onclick="dsMarkPaid(${idx}, true)">${isPartial ? "付清未付" : "已支付"}</button>`}</td>
    </tr>`;
  });

  t.innerHTML = `<thead><tr>
      <th style="width:34px;"><input type="checkbox" onchange="dsToggleAll(this)" /></th>
      <th class="num" style="width:110px;">日期</th>
      <th style="width:120px;">店铺</th>
      <th>商品 / 规格</th>
      <th class="num" style="width:100px;">单价</th>
      <th class="num" style="width:110px;">单量</th>
      <th class="num" style="width:140px;">应付金额</th>
      <th style="width:96px;"></th>
    </tr></thead><tbody>` +
    (rows.length ? rows.join("")
      : `<tr><td colspan="8" class="empty">${active
        ? "没有符合筛选条件的代发应付（可点「清空筛选」看全部）"
        : (DS_VIEW === "all" ? "还没有代发应付账单" : "没有待结清的代发应付")}</td></tr>`) +
    `</tbody>` +
    (groups.length
      ? `<tfoot><tr>
          <td></td>
          <td><b>${active ? "筛选合计" : "列出合计"}</b></td>
          <td class="muted" colspan="4">${groups.length} 行 · ${days} 天 · 待结清 ${pend.length} 行（${fmtMoney(pendAmt)}）${paidAmt > 0.004 ? ` · 已结清 ${fmtMoney(paidAmt)}` : ""} · 单量合计 ${qtyText}</td>
          <td class="num mono"><b>应付 ${fmtMoney(sum)}</b></td>
          <td></td>
        </tr></tfoot>`
      : "");
}

function dsToggleAll(cb) {
  document.querySelectorAll("#dsTable .ds-pick").forEach((x) => { x.checked = cb.checked; });
}

/** 导出当前筛选视图为 Excel：按日期升序排列，同日日期纵向合并，末列合并显示待结清总计 */
async function dsExportExcel() {
  if (!DS_ROWS || !DS_ROWS.length) {
    toast("当前视图没有可导出的数据");
    return;
  }
  const from = $("dsFrom") ? $("dsFrom").value : "";
  const to = $("dsTo") ? $("dsTo").value : "";
  const keyword = $("dsSearch") ? $("dsSearch").value.trim() : "";
  const rows = DS_ROWS.map((g) => ({
    date: g.date || g.date_from || g.date_to || "",
    product_name: g.product_name || "",
    spec: g.spec || "",
    unit_price: Number(g.unit_price || 0),
    quantity: Number(g.quantity || 0),
    amount: Number(g.amount || 0),
    pay_status: g.pay_status || "unpaid",
  }));
  try {
    const res = await fetch(routePath("/api/payables/dropship/export"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rows, date_from: from, date_to: to, keyword }),
    });
    if (res.status === 401) { showLogin(); return; }
    if (!res.ok) {
      let msg = "导出失败";
      try { const j = await res.json(); msg = j.detail || msg; } catch (e) {}
      throw new Error(msg);
    }
    const blob = await res.blob();
    const cd = res.headers.get("content-disposition") || "";
    let filename = "代发待付款账单.xlsx";
    const mStar = cd.match(/filename\*=UTF-8''([^;]+)/i);
    if (mStar) {
      try { filename = decodeURIComponent(mStar[1]); } catch (e) {}
    }
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
    toast(`已导出 ${filename}`);
  } catch (e) {
    toast("导出失败：" + e.message);
  }
}

/* ---------- 代发账单核对：上传供应商单据（图片/Excel）→ 与代发成本逐日逐商品比对 ---------- */
/* ---------- 代发单据核对（独立页面 + 后台任务）----------
   上传后立即返回任务；后端线程提取 + 比对，结果落库。用户可离开页面，完成时全局弹提示，回来在「核对记录」里查看。 */
let RC_JOBS = [];
let RC_SEL = 0;          // 当前查看的任务 id
let RC_DATA = null;      // 当前任务详情（含 result）
let RC_FILTER = "all";
let RC_SHOW_SYS = false; // 是否显示「仅系统」行（别家供应商的商品，默认隐藏）
let RC_Q = "";
let RC_TIMER = null;
let RC_ACTIVE = new Set();

function dsReconcileOpen() { goPage("dsrecon"); }

function loadDsReconPage() {
  if ($("rcDrop") && !$("rcDrop").dataset.bound) {
    const drop = $("rcDrop");
    drop.dataset.bound = "1";
    ["dragover", "dragenter"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("drag"); }));
    ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("drag"); }));
    drop.addEventListener("drop", (e) => {
      if (e.dataTransfer.files && e.dataTransfer.files[0]) { $("rcFile").files = e.dataTransfer.files; rcFilePicked(); }
    });
    datePhSync(["rcFrom", "rcTo"]);
  }
  rcRefreshList(true);
}

function rcFilePicked() {
  const f = $("rcFile").files[0];
  $("rcFileName").textContent = f ? f.name : "点击选择 / 拖入供应商单据";
  $("rcDrop").classList.toggle("has-file", !!f);
}

async function rcSubmit() {
  const f = $("rcFile").files[0];
  if (!f) { toast("请先选择单据文件"); return; }
  const btn = $("rcRun");
  btn.disabled = true;
  try {
    const fd = new FormData();
    fd.append("file", f);
    fd.append("text", $("rcText").value);
    fd.append("date_from", $("rcFrom").value);
    fd.append("date_to", $("rcTo").value);
    const res = await fetch(routePath("/api/reconcile/dropship/jobs"), { method: "POST", body: fd });
    if (res.status === 401) { showLogin(); throw new Error("请先登录"); }
    if (!res.ok) { let m = "提交失败"; try { m = (await res.json()).detail || m; } catch (e) {} throw new Error(m); }
    const j = await res.json();
    toast("已提交，后台核对中，可以先去忙别的");
    $("rcFile").value = ""; rcFilePicked();
    RC_SEL = j.id;
    await rcRefreshList();
  } catch (e) {
    toast("提交失败：" + e.message);
  } finally {
    btn.disabled = false;
  }
}

/** 拉任务列表；有进行中的任务就每 3 秒轮询（不限于本页，离开页面也会提示完成） */
async function rcRefreshList(autoPick) {
  try {
    const d = await api("/api/reconcile/dropship/jobs");
    RC_JOBS = d.jobs || [];
  } catch (e) { return; }
  const nowActive = new Set(RC_JOBS.filter((j) => j.status === "pending" || j.status === "processing").map((j) => j.id));
  RC_ACTIVE.forEach((id) => {
    if (nowActive.has(id)) return;
    const j = RC_JOBS.find((x) => x.id === id);
    if (!j) return;
    toast(j.status === "done" ? `代发核对完成：${j.filename}` : `代发核对失败：${j.filename}`);
  });
  const finishedSel = RC_SEL && RC_ACTIVE.has(RC_SEL) && !nowActive.has(RC_SEL);
  RC_ACTIVE = nowActive;
  if (!RC_SEL && autoPick && RC_JOBS.length) RC_SEL = RC_JOBS[0].id;
  rcRenderList();
  if (RC_SEL && (finishedSel || !RC_DATA || RC_DATA.id !== RC_SEL)) rcOpenJob(RC_SEL);
  else if (!RC_SEL) rcRenderDetail();
  clearTimeout(RC_TIMER);
  RC_TIMER = nowActive.size ? setTimeout(rcRefreshList, 3000) : null;
}

function rcRenderList() {
  const box = $("rcJobList");
  if (!box) return;
  const st = { pending: ["排队中", "pend"], processing: ["核对中…", "run"], done: ["已完成", "done"], failed: ["失败", "fail"] };
  box.innerHTML = RC_JOBS.length ? RC_JOBS.map((j) => {
    const s = j.summary || {};
    const [label, c] = st[j.status] || ["", ""];
    let tail = "";
    if (j.status === "done") {
      const bad = (s.diff_groups || 0) + (s.only_doc || 0);
      tail = bad ? `<span class="rc-badge rc-b-diff">${bad} 项待查</span>` : `<span class="rc-badge rc-b-ok">全部一致</span>`;
      tail += ` <span class="muted mono">${fmtMoney(s.doc_total)}</span>`;
    } else if (j.status === "failed") tail = `<span class="rc-err" title="${esc(j.error)}">${esc(j.error)}</span>`;
    return `<div class="rcp-job ${j.id === RC_SEL ? "active" : ""}" onclick="rcSelect(${j.id})">
      <div class="rcp-job-top"><span class="rcp-dot ${c}"></span><b class="rcp-job-name" title="${esc(j.filename)}">${esc(j.filename)}</b><span class="muted rcp-st">${label}</span></div>
      <div class="rcp-job-sub"><span class="muted">${esc(j.created_at.slice(5, 16))} · ${esc(j.created_by)}</span><span>${tail}</span></div>
    </div>`;
  }).join("") : '<div class="empty" style="padding:18px 0;">还没有核对记录</div>';
}

function rcSelect(id) { RC_SEL = id; RC_FILTER = "all"; RC_Q = ""; rcRenderList(); rcOpenJob(id); }

async function rcOpenJob(id) {
  try {
    RC_DATA = await api(`/api/reconcile/dropship/jobs/${id}`);
  } catch (e) { RC_DATA = null; }
  rcRenderDetail();
}

async function rcRerun(id) {
  return ActionGuard.run(`rcRerun:${id}`, async () => {
    try { await api(`/api/reconcile/dropship/jobs/${id}/rerun`, "POST"); toast("已重新提交，按最新系统数据核对"); RC_DATA = null; await rcRefreshList(); }
    catch (e) { toast(e.message); }
  });
}
async function rcDelete(id) {
  if (!(await uiConfirm("确认删除这条核对记录？"))) return;
  return ActionGuard.run(`rcDel:${id}`, async () => {
    try { await api(`/api/reconcile/dropship/jobs/${id}`, "DELETE"); } catch (e) { toast(e.message); return; }
    if (RC_SEL === id) { RC_SEL = 0; RC_DATA = null; }
    await rcRefreshList(true);
  });
}
function rcOpenFile(id) { window.open(routePath(`/api/reconcile/dropship/jobs/${id}/file`), "_blank"); }

function rcSetFilter(k) { RC_FILTER = k; rcRenderDetail(true); }
function rcToggleSys(on) { RC_SHOW_SYS = !!on; if (!RC_SHOW_SYS && RC_FILTER === "仅系统") RC_FILTER = "all"; rcRenderDetail(true); }
function rcSearch(v) { RC_Q = v.trim().toLowerCase(); rcRenderDetail(true); }

function rcExport() {
  const d = RC_DATA && RC_DATA.result;
  if (!d) return;
  const head = ["日期", "状态", "单据商品", "单据单位", "单据数量", "单据金额", "系统商品", "系统规格", "系统单位", "系统数量", "系统成本", "单量差异", "金额差异"];
  const q = (v) => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
  const lines = [head.map(q).join(",")].concat((d.rows || []).map((r) => [
    r.date, r.status, (r.doc_names || []).join("、"), r.doc_unit, r.doc_quantity, r.doc_amount,
    r.system_name, r.system_spec, r.system_unit, r.system_quantity, r.system_amount, r.qty_diff, r.amount_diff,
  ].map(q).join(",")));
  const blob = new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `代发核对_${RC_DATA.filename.replace(/\.[^.]+$/, "")}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
}

function rcRenderDetail(keepFocus) {
  const box = $("rcDetail");
  if (!box) return;
  const j = RC_DATA;
  if (!j) {
    box.innerHTML = `<div class="rcp-blank"><div style="font-size:42px;">🧾</div><b>上传供应商单据开始核对</b><div class="muted">左侧提交后在后台运行，你可以离开此页；完成后会弹出提示，结果保存在「核对记录」。</div></div>`;
    return;
  }
  const head = `<div class="rcp-head">
    <div><h3 style="margin:0;">${esc(j.filename)}</h3>
      <div class="muted" style="font-size:12px;margin-top:2px;">${esc(j.created_at)} · ${esc(j.created_by)}${j.date_from ? ` · 范围 ${esc(j.date_from)} ~ ${esc(j.date_to)}` : ""}</div></div>
    <div class="grow"></div>
    <button class="btn sm ghost" onclick="rcOpenFile(${j.id})">查看原单据</button>
    ${j.status === "done" ? `<button class="btn sm ghost" onclick="rcExport()">导出 CSV</button>` : ""}
    ${j.status !== "pending" && j.status !== "processing" ? `<button class="btn sm secondary" onclick="rcRerun(${j.id})">重新核对</button>` : ""}
    <button class="btn sm ghost danger" onclick="rcDelete(${j.id})">删除</button>
  </div>`;
  if (j.status === "pending" || j.status === "processing") {
    box.innerHTML = head + `<div class="rcp-blank"><div class="rcp-spin"></div><b>正在提取单据并与代发账单比对…</b><div class="muted">图片识别约需十几秒到一分钟。你可以离开此页，完成后会提示。</div></div>`;
    return;
  }
  if (j.status === "failed" || !j.result) {
    box.innerHTML = head + `<div class="alert warn" style="margin-top:12px;">核对失败：${esc(j.error || "未知错误")}</div>`;
    return;
  }
  const prevQ = keepFocus && document.activeElement && document.activeElement.id === "rcQ";
  box.innerHTML = head + rcResultHtml(j.result);
  if (prevQ) { const el = $("rcQ"); el.focus(); el.setSelectionRange(el.value.length, el.value.length); }
}

function rcResultHtml(d) {
  const s = d.summary || {};
  const okC = "var(--green,#059669)", badC = "var(--red,#dc2626)";
  const matchedDiff = s.matched_diff || 0;
  const diffOk = Math.abs(matchedDiff) <= 0.02;
  const matchedQtyDiff = s.matched_qty_diff || 0;
  const qtyOk = Math.abs(matchedQtyDiff) <= 1e-6;
  const cls = { "一致": "ok", "金额差异": "diff", "仅单据": "doc", "仅系统": "sys" };
  const base = (d.rows || []).filter((r) => RC_SHOW_SYS || r.status !== "仅系统");
  const cnt = (st) => base.filter((r) => r.status === st).length;
  const rows = base.filter((r) => (RC_FILTER === "all" || r.status === RC_FILTER) &&
    (!RC_Q || ((r.doc_names || []).join(" ") + " " + (r.system_name || "") + " " + (r.family || "") + " " + (r.date || "")).toLowerCase().includes(RC_Q)))
    .map((r) => {
      const rowOk = Math.abs(r.amount_diff) <= 0.02;
      const qtyRowOk = Math.abs(r.qty_diff || 0) <= 1e-6;
      const unitNote = (r.doc_unit && r.system_unit && !r.qty_unit_same)
        ? '<span class="muted" title="单据单位与系统单位不同（箱/件 vs 单），按 1箱≈1单 比较">*</span>' : "";
      const hasDoc = r.status !== "仅系统", hasSys = r.status !== "仅单据";
      return `<tr class="rc-row rc-${cls[r.status] || "ok"}">
        <td class="mono rc-date">${esc(r.date || "")}</td>
        <td><span class="rc-badge rc-b-${cls[r.status] || "ok"}">${esc(r.status)}</span></td>
        <td class="rc-name">${esc((r.doc_names || []).join("、")) || '<span class="muted">—</span>'}</td>
        <td class="num mono rc-qty">${hasDoc ? fmtNum(r.doc_quantity) + "<small>" + esc(r.doc_unit || "") + "</small>" : "—"}</td>
        <td class="num mono rc-amt rc-sep">${hasDoc ? fmtMoney(r.doc_amount) : "—"}</td>
        <td class="rc-name">${hasSys ? esc(r.system_name || "") + (r.system_spec ? `<div class="rc-spec" title="${esc(r.system_spec)}">${esc(r.system_spec)}</div>` : "") : '<span class="muted">—</span>'}</td>
        <td class="num mono rc-qty">${hasSys ? fmtNum(r.system_quantity) + "<small>" + esc(r.system_unit || "") + "</small>" : "—"}</td>
        <td class="num mono rc-amt rc-sep">${hasSys ? fmtMoney(r.system_amount) : "—"}</td>
        <td class="num mono rc-sep"><b style="color:${qtyRowOk ? okC : badC};">${qtyRowOk ? "0" : (r.qty_diff > 0 ? "+" : "") + fmtNum(r.qty_diff)}</b>${unitNote}</td>
        <td class="num mono"><b style="color:${rowOk ? okC : badC};">${rowOk ? "0.00" : (r.amount_diff > 0 ? "+" : "") + fmtMoney(r.amount_diff)}</b></td>
      </tr>`;
    }).join("");
  const aliasTxt = (d.aliases || []).map((a) => `${esc(a.from)} → ${esc(a.to)}`).join("；");
  const verdict = (diffOk && qtyOk && !s.only_doc && !s.diff_groups)
    ? `<div class="rc-verdict ok">✔ 已匹配部分的单量与金额完全一致</div>`
    : `<div class="rc-verdict bad">⚠ 发现差异：${s.diff_groups || 0} 组金额差异，${s.only_doc || 0} 组仅单据（系统缺记）${s.only_system ? `，${s.only_system} 组仅系统` : ""}</div>`;
  const kpi = (label, val, color, sub) => `<div class="rc-kpi"><div class="rc-kpi-l">${label}</div><div class="rc-kpi-v mono" ${color ? `style="color:${color}"` : ""}>${val}</div>${sub ? `<div class="rc-kpi-s">${sub}</div>` : ""}</div>`;
  const chip = (k, label, n) => `<button type="button" class="rc-chip ${RC_FILTER === k ? "active" : ""}" onclick="rcSetFilter('${k}')">${label} <b>${n}</b></button>`;
  return `
    ${verdict}
    <div class="rc-kpis">
      ${kpi("单据合计", fmtMoney(s.doc_total), "", `${s.doc_rows || 0} 行`)}
      ${kpi("系统代发成本", fmtMoney(s.system_total), "", "单据涉及商品")}
      ${kpi("金额差异", fmtMoney(matchedDiff), diffOk ? okC : badC, "已匹配部分")}
      ${kpi("单量差异", fmtNum(matchedQtyDiff), qtyOk ? okC : badC, "已匹配部分")}
      ${kpi("未归类金额", fmtMoney(s.unmatched_doc_total), Math.abs(s.unmatched_doc_total || 0) > 0.02 ? "var(--amber,#d97706)" : "", `商品 ${fmtNum(s.unmatched_doc_qty_goods)} 单 · 包材 ${fmtNum(s.unmatched_doc_qty_pack)}`)}
    </div>
    <div class="rc-meta">日期 ${esc(d.date_from || "-")} ~ ${esc(d.date_to || "-")}${aliasTxt ? "　别名：" + aliasTxt : ""}</div>
    <div class="rc-toolbar">
      <div class="rc-chips" style="margin:0;">
        ${chip("all", "全部", base.length)}${chip("金额差异", "金额差异", cnt("金额差异"))}${chip("仅单据", "仅单据", cnt("仅单据"))}${RC_SHOW_SYS ? chip("仅系统", "仅系统", cnt("仅系统")) : ""}${chip("一致", "一致", cnt("一致"))}
      </div>
      <div class="grow"></div>
      <label class="rc-check"><input type="checkbox" ${RC_SHOW_SYS ? "checked" : ""} onchange="rcToggleSys(this.checked)" /> 显示仅系统</label>
      <input id="rcQ" class="rc-search" placeholder="搜索商品 / 日期" value="${esc(RC_Q)}" oninput="rcSearch(this.value)" />
    </div>
    <div class="table-wrap rc-table"><table>
      <thead>
        <tr class="rc-grp"><th colspan="2"></th><th colspan="3" class="rc-g-doc">供应商单据</th><th colspan="3" class="rc-g-sys rc-sep">系统代发</th><th colspan="2" class="rc-g-diff rc-sep">差异（单据 − 系统）</th></tr>
        <tr>
          <th style="width:92px;">日期</th><th style="width:78px;">状态</th>
          <th>商品</th><th class="num" style="width:78px;">数量</th><th class="num rc-sep" style="width:92px;">金额</th>
          <th>商品 / 规格</th><th class="num" style="width:78px;">数量</th><th class="num rc-sep" style="width:92px;">成本</th>
          <th class="num rc-sep" style="width:70px;">单量</th><th class="num" style="width:92px;">金额</th>
        </tr>
      </thead>
      <tbody>${rows || '<tr><td colspan="10" class="empty">没有符合条件的数据</td></tr>'}</tbody>
    </table></div>`;
}

/** 勾选的行 → 它们名下所有出库单的代发账单行 id（跨单合并后一行对应多张单） */
function dsPickedBillIds() {
  return [...document.querySelectorAll("#dsTable .ds-pick")].filter((x) => x.checked)
    .map((x) => DS_ROWS[Number(x.value)]).filter(Boolean)
    .flatMap((g) => g.bill_ids || []);
}

/** 代发成本付款提交（账单行可能跨多张出库单）：默认同步记入中央管理账（代发结款 + 手续费） */
async function submitDropshipPay(ids, paid, fee, date, syncLedger = true, okText = "") {
  return ActionGuard.run(`dsPay:${paid ? 1 : 0}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `${paid ? "代发成本支付" : "撤销代发付款"}（${(ids || []).length} 笔）`,
        summary: fee ? `含手续费 ${fmtMoney(fee)}` : (date || today()),
        method: "POST",
        path: "/api/payables/pay-batch",
        body: { kind: "dropship_item", ids, paid, fee, date, sync_to_ledger: syncLedger },
        dedupe_key: TaskQueue.contentDedupeKey(`ds_pay:${paid ? 1 : 0}`, ids),
        allow_recent_done_dedupe_sec: 5,
        onDone: () => {
          loadDropshipBills();
          loadPayablesPage();
        },
      });
      toast(r.message || "已加入代发付款队列处理", 3800);
    } catch (e) { toast("操作失败：" + e.message); }
  });
}

/** 标记某款商品规格（可能跨多张出库单）的代发成本已付/撤销：已支付弹窗可填转账手续费 */
async function dsMarkPaid(idx, paid) {
  const g = DS_ROWS[idx];
  if (!g) return;
  const detail = `${g.order_count} 张出库单 · 单量 ${fmtNum(g.quantity)}${g.unit || ""}`;
  const plain = `${g.product_name}${g.spec ? " · " + g.spec : ""}（${detail}，代发成本 ${fmtMoney(g.amount)}）`;
  if (!paid) {
    if (!(await uiConfirm(`确认撤销已付标记？\n${plain}\n撤销后将同步从管理账撤回对应代发结款。`))) return;
    return submitDropshipPay(g.bill_ids || [], false, 0, "", true);
  }
  openPayModal({
    title: "代发成本已支付",
    label: `<b>${esc(g.product_name)}</b>${g.spec ? " · " + esc(g.spec) : ""}（${esc(detail)}，代发成本 <b class="mono">${fmtMoney(g.amount)}</b>）`,
    note: "默认同步记入管理账「货款/包材/代发实付（代发结款）」，让财务利润表直接生效。",
    onOk: (fee, day, syncLedger) => submitDropshipPay(g.bill_ids || [], true, fee, day, syncLedger),
  });
}

/** 批量标记勾选的商品规格：已支付弹窗可填转账手续费（整批只记一笔） */
async function dsBatchPay(paid) {
  const picked = [...document.querySelectorAll("#dsTable .ds-pick")].filter((x) => x.checked)
    .map((x) => DS_ROWS[Number(x.value)]).filter(Boolean);
  const ids = picked.flatMap((g) => g.bill_ids || []);
  if (!ids.length) { toast("请先勾选要处理的商品规格"); return; }
  const amount = picked.reduce((a, g) => a + (g.amount || 0), 0);
  const orders = picked.reduce((a, g) => a + (g.order_count || 0), 0);
  if (!paid) {
    if (!(await uiConfirm(`批量撤销：${picked.length} 款商品规格 / ${orders} 张出库单，代发成本合计 ${fmtMoney(amount)}？\n撤销后将同步从管理账撤回该批代发结款。`))) return;
    return submitDropshipPay(ids, false, 0, "", true);
  }
  openPayModal({
    title: "批量标记代发成本已支付",
    label: `<b>${picked.length}</b> 款商品规格 / <b>${orders}</b> 张出库单，代发成本合计 <b class="mono">${fmtMoney(amount)}</b>`,
    note: "整批将合并记为 1 笔「代发结款」同步入管理账中心；整批只记一笔手续费。",
    onOk: (fee, day, syncLedger) => submitDropshipPay(ids, true, fee, day, syncLedger),
  });
}

/** 侧边栏角标：待结清笔数 */
function renderPayBadge(t) {
  const el = $("payNavBadge");
  if (!el) return;
  const n = (t && t.unpaid_count) || 0;
  el.textContent = n ? String(n) : "";
  el.style.display = n ? "" : "none";
}
async function refreshPayBadge() {
  try { const d = await api("/api/payables"); renderPayBadge(d.total || {}); } catch (e) { /* 忽略：不影响主流程 */ }
}

