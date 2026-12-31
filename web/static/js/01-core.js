/* 企业台账系统 - 前端逻辑 */
let PRODUCTS = [];
let UNITS = [];
let CURRENT_USER = null;
let MP_CODES = [];  // 聚水潭解析出的编码列表
let MAPPINGS = null;  // 聚水潭关联明细 { summary, items }

/* 批量选择状态 */
const prodSel = new Set();
const inSel = new Set();
const outSel = new Set();
const prSel = new Set();  // 一单多货批量选择
const winSel = new Set(); // 入仓记录批量选择
let OUT_GROUP = null;  // 当前打开的出库批次（array of Outbound 记录）
let WGROUP = null;     // 当前打开的入仓批次（array of WarehouseIn 记录）
let WG_DETAIL = false; // 入仓批次明细视图：false=按商品名汇总（默认），true=按记录明细
let WIN_DEDUCT = 0;    // 入仓品扣点%（在「扣点」页统一维护）

/* ---------- 批量选择工具 ---------- */
function selSet(kind) {
  return kind === "prod" ? prodSel : kind === "in" ? inSel : kind === "out" ? outSel
    : kind === "win" ? winSel : prSel;
}
function selBarId(kind) {
  return kind === "prod" ? "prodBatch" : kind === "in" ? "inBatch" : kind === "out" ? "outBatch"
    : kind === "win" ? "wInBatch" : "prBatch";
}
function selCountId(kind) {
  return kind === "prod" ? "prodSelCount" : kind === "in" ? "inSelCount" : kind === "out" ? "outSelCount"
    : kind === "win" ? "wInSelCount" : "prSelCount";
}
function updateBatchBar(kind) {
  const bar = $(selBarId(kind));
  if (!bar) return;
  const set = selSet(kind);
  bar.style.display = set.size ? "flex" : "none";
  $(selCountId(kind)).textContent = set.size;
}
function toggleSel(kind, id, checked) {
  const set = selSet(kind);
  if (checked) set.add(id);
  else set.delete(id);
  updateBatchBar(kind);
}
function toggleAll(cb, kind) {
  const set = selSet(kind);
  set.clear();
  const tableId = kind === "prod" ? "prodTable" : kind === "in" ? "inTable" : kind === "out" ? "outTable"
    : kind === "win" ? "wInTable" : "prTable";
  document.querySelectorAll(`#${tableId} input[type="checkbox"][value]`).forEach((c) => {
    c.checked = cb.checked;
    if (cb.checked) set.add(+c.value);
  });
  // 批次行（整批一个选框）：data-ids 记录成员单号
  document.querySelectorAll(`#${tableId} input[type="checkbox"][data-ids]`).forEach((c) => {
    c.checked = cb.checked;
    if (cb.checked) (c.dataset.ids || "").split(",").forEach((id) => id && set.add(+id));
  });
  updateBatchBar(kind);
}
function toggleOutGroupCB(cb) {
  const set = selSet("out");
  const on = cb.checked;
  (cb.dataset.ids || "").split(",").forEach((id) => {
    if (!id) return;
    if (on) set.add(+id); else set.delete(+id);
  });
  updateBatchBar("out");
}
function clearBatch(kind) {
  selSet(kind).clear();
  if (kind === "prod") renderProducts();
  else if (kind === "in") loadInbounds();
  else if (kind === "out") loadOutbounds();
  else if (kind === "win") loadWarehouseIns();
  else renderPackRules();
}

/* ---------- 可搜索下拉（点击选择，输入可快速筛选） ---------- */
/* 中文输入法（IME）友好：拼音组合输入（还没选字）期间一律不重画列表——部分浏览器/输入法会在
   每次 DOM 重画时打断组合，表现就是「怎么打字都进不去字」。等 compositionend 再筛选。
   列表改用事件委托（原来每敲一个键都重画并把每个选项重新挂一遍事件，200+ 选项时又慢又抖）。 */
/** 收起所有可搜索下拉的浮层：浮层挂在 body 上（见 bindSearchable），关弹窗时要手动收 */
function hideScomboLists() {
  document.querySelectorAll("body > .scombo-list").forEach((l) => { l.style.display = "none"; });
}
function bindSearchable(root = document) {
  root.querySelectorAll("select.searchable").forEach((sel) => {
    if (sel.dataset.scombo) return;
    sel.dataset.scombo = "1";
    const wrap = document.createElement("div");
    wrap.className = "scombo";
    const input = document.createElement("input");
    input.className = "scombo-input";
    input.placeholder = "点击选择 / 输入筛选…";
    input.autocomplete = "off";
    const list = document.createElement("div");
    list.className = "scombo-list";
    list.style.position = "fixed";     // 浮层挂 body + fixed：不被表格/弹窗的 overflow 裁掉
    list.style.zIndex = "1250";        // 压过弹窗（120）/ 抽屉（500），但低于确认框（1300）与 toast（1500）
    wrap.append(input);
    sel.style.display = "none";
    sel.parentNode.insertBefore(wrap, sel.nextSibling);

    let composing = false;       // 输入法组合中：不动 DOM，避免打断中文输入
    let rendered = null;         // 上次渲染用的筛选词，内容没变就不重画

    function syncInput() {
      const o = sel.options[sel.selectedIndex];
      input.value = o ? o.text : "";
      rendered = null;           // 文本被外部改动，下次打开重新渲染
    }
    sel.addEventListener("change", syncInput);
    // 初始就把「当前选中项」显示出来。以前只在 change / blur / 点页面空白处才同步，
    // 所以弹窗刚打开时输入框是空的（只看到 placeholder），用户以为「关联库存商品是空的」，
    // 点一下页面才冒出文字 —— 全站所有 searchable 下拉都中招。
    syncInput();
    // options 被整体替换时（如单位下拉先建空 select 再填充、切换商品类型重填单位），
    // 同一个 select 不会重新绑定，这里跟着同步一次显示文本。
    const mo = new MutationObserver(() => {
      if (!sel.isConnected) {
        mo.disconnect();
        document.removeEventListener("scroll", onViewportChange, true);
        window.removeEventListener("resize", onViewportChange);
        list.remove();
        return;
      }
      syncInput();
    });
    mo.observe(sel, { childList: true });

    /* 下拉浮层挂在 body 上并用 fixed 定位，跟着输入框走。表格 .table-wrap 和弹窗 .modal-box
       都是 overflow:auto，列表留在原地会被裁掉 —— 待办中心「关联到系统商品」就只能看到
       一条缝、点不到选项。 */
    function ensureList() {
      if (!list.isConnected) document.body.appendChild(list);
    }
    function placeList() {
      const r = input.getBoundingClientRect();
      if (!r.width || r.bottom < 0 || r.top > window.innerHeight) { list.style.display = "none"; return; }
      const gap = 4, vw = window.innerWidth, vh = window.innerHeight;
      const below = vh - r.bottom - gap - 6, above = r.top - gap - 6;
      const useAbove = below < 160 && above > below;   // 下方空间不够就翻到输入框上方
      const w = Math.max(180, Math.round(r.width));
      list.style.width = w + "px";
      list.style.left = Math.round(Math.max(6, Math.min(r.left, vw - w - 6))) + "px";
      list.style.right = "auto";
      list.style.maxHeight = Math.max(90, Math.min(260, useAbove ? above : below)) + "px";
      if (useAbove) {
        list.style.top = "auto";
        list.style.bottom = Math.round(vh - r.top + gap) + "px";
      } else {
        list.style.bottom = "auto";
        list.style.top = Math.round(r.bottom + gap) + "px";
      }
    }
    // 页面 / 表格滚动、窗口缩放时浮层跟着输入框走；输入框滚出视口就收起
    function onViewportChange() {
      if (list.style.display === "block") placeList();
    }
    document.addEventListener("scroll", onViewportChange, true);
    window.addEventListener("resize", onViewportChange);

    /* 命中档位：0 名称开头 / 1 词边界（空格、括号、横线等之后）/ 2 中间命中。
       以前只按 option 原顺序列，输入「7」时「油性铜版纸胶带100g (5-7cm)」会排在「7号纸箱」前面。
       select 带 data-cat-first="包材"（关联结算清单）时，该分类的命中项整体排在其它分类前，
       同分类内仍按命中档位。 */
    function hitRank(text, f) {
      const t = text.toLowerCase();
      const at = t.indexOf(f);
      if (at <= 0) return at === 0 ? 0 : 2;
      return /[\s(（\[【{·・\-_/+、,，:：|"'“”‘’]/.test(t[at - 1]) ? 1 : 2;
    }
    function renderList(filter) {
      const f = (filter || "").toLowerCase().trim();
      if (f === rendered) return;
      rendered = f;
      const catFirst = (sel.dataset.catFirst || "").split(/[,，、]/).map((s) => s.trim()).filter(Boolean);
      const hits = [];
      let idx = 0;
      for (const o of sel.options) {
        const text = o.text, lower = text.toLowerCase();
        const i = idx++;
        if (f && !lower.includes(f)) continue;
        hits.push({
          v: o.value, text, idx: i,
          exact: f && lower === f ? 0 : 1,
          cat: catFirst.length && !catFirst.includes(o.dataset.cat || "") ? 1 : 0,
          rank: f ? hitRank(text, f) : 0,
        });
      }
      if (f) hits.sort((a, b) => a.exact - b.exact || a.cat - b.cat || a.rank - b.rank || a.idx - b.idx);
      list.innerHTML = hits.map((h) => `<div class="scombo-item" data-v="${h.v}">${esc(h.text)}</div>`).join("") || '<div class="scombo-empty">无匹配选项</div>';
      list.scrollTop = 0;
    }
    function openList(filter) {
      ensureList();
      list.style.display = "block";
      renderList(filter);
      placeList();
    }
    /** 选中某一项：写回 select、触发 change（让页面的渲染/查询跟上来） */
    function pick(it) {
      if (!it) return;
      sel.value = it.dataset.v;
      sel.dispatchEvent(new Event("change", { bubbles: true }));
      syncInput();
      list.style.display = "none";
    }
    // 事件委托：整个列表只挂一个监听，输入时不再逐项挂/摘事件
    list.addEventListener("mousedown", (e) => {
      const it = e.target.closest(".scombo-item");
      if (!it) return;
      e.preventDefault();   // 保住输入框焦点，否则 blur 会把文本重置回原选项
      pick(it);
    });
    input.addEventListener("focus", () => {
      // 不再清空文本（清空会让人以为「打不进去字」）：只全选，直接输入即可覆盖
      if (input.value) input.select();
      openList("");
    });
    input.addEventListener("blur", () => { syncInput(); });
    // 已经聚焦时再点输入框不会再触发 focus（选完一项 / 按 Esc 关掉后想换一项就会点不开），这里补一次
    input.addEventListener("click", () => { if (list.style.display !== "block") openList(input.value); });
    input.addEventListener("compositionstart", () => { composing = true; });
    input.addEventListener("compositionend", () => { composing = false; openList(input.value); });
    input.addEventListener("input", (e) => {
      if (composing || e.isComposing) return;   // 中文输入法组合中：先别动列表
      openList(input.value);
    });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        list.style.display = "none";
        syncInput();
        input.blur();
        return;
      }
      if (e.key !== "Enter" || list.style.display === "none") return;
      const first = list.querySelector(".scombo-item");
      if (!first) return;
      e.preventDefault();
      pick(first);
    });
    document.addEventListener("click", (e) => {
      if (!sel.isConnected) {   // 所属弹窗/表格已移除：顺手清掉浮层与监听，避免越积越多
        list.style.display = "none";
        list.remove();
        document.removeEventListener("scroll", onViewportChange, true);
        window.removeEventListener("resize", onViewportChange);
        return;
      }
      if (wrap.contains(e.target) || list.contains(e.target)) return;
      list.style.display = "none";
      if (!composing) syncInput();   // 输入法组合中不要改 value（程序化改 value 会取消组合）
    });
  });
}

/* ---------- 表格列排序（点击表头升/降序） ---------- */
function sortArrow(tblId, key) {
  const tbl = $(tblId);
  const s = tbl && tbl._sort;
  if (!s || s.key !== key) return "";
  return s.dir === 1 ? " ▲" : " ▼";
}
function compareVal(a, b) {
  if (a == null || a === "") a = -Infinity;
  if (b == null || b === "") b = -Infinity;
  if (typeof a === "number" && typeof b === "number") return a - b;
  // 日期字符串（YYYY-MM-DD）按字典序排序，避免 parseFloat 将其截断为同一个年份导致排序失效
  const reDate = /^\d{4}-\d{2}-\d{2}/;
  if (reDate.test(String(a)) && reDate.test(String(b))) return String(a) < String(b) ? -1 : String(a) > String(b) ? 1 : 0;
  const na = parseFloat(a), nb = parseFloat(b);
  if (!isNaN(na) && !isNaN(nb)) return na - nb;
  return String(a).localeCompare(String(b), "zh");
}
function applyTableSort(tbl, rows) {
  if (tbl && tbl._sort && Array.isArray(rows)) {
    const k = tbl._sort.key, d = tbl._sort.dir;
    // 派生列没有原始字段，排序前按需换算，否则会拿 undefined 比较（等于没排序）
    // 表格还可以自带 _sortVal（见 renderProducts）：把「显示出来那一格的值」换成排序值
    const derive = tbl._sortVal;
    const valOf = (r) => {
      const v = derive ? derive(r, k) : undefined;
      if (v !== undefined) return v;
      if (k === "gross") return (Number(r.amount) || 0) - (Number(r.total_cogs != null ? r.total_cogs : r.cogs) || 0);
      return r[k];
    };
    return rows.slice().sort((a, b) => compareVal(valOf(a), valOf(b)) * d);
  }
  return rows;
}
document.addEventListener("click", (e) => {
  const th = e.target.closest("th[data-key]");
  if (!th) return;
  const tbl = th.closest("table");
  if (!tbl || typeof tbl._render !== "function") return;
  const key = th.dataset.key;
  if (tbl._sort && tbl._sort.key === key) tbl._sort.dir *= -1;
  else tbl._sort = { key, dir: 1 };
  tbl._render();
});

/* ---------- 工具 ---------- */
const $ = (id) => document.getElementById(id);

/* 子路径挂载支持：整套前端可能被反向代理挂在 /jdfenxi/ 这类前缀下，
   以当前页面所在目录为根拼出 BASE（根路径部署时为空串，行为与原来一致）。 */
const BASE = (() => {
  const p = location.pathname;
  const i = p.lastIndexOf("/");
  return i > 0 ? p.slice(0, i) : "";
})();

const ROUTES = { api: BASE + "/api", uploads: BASE + "/uploads" };

function routePath(path) {
  if (path.startsWith("/api")) return ROUTES.api + path.slice(4);
  if (path.startsWith("/uploads")) return ROUTES.uploads + path.slice(8);
  return path;
}

/* ---------- 全局防重复点击与请求幂等防护（ActionGuard） ---------- */
const _MUTATION_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
const _INFLIGHT_MUTATIONS = new Map();
const _IDEM_SKIP_RE = /(\/preview|\/outbound-preview|\/stocktake-preview|\/check|\/jst-warehouses|\/ai-suggest|\/parse|\/draft|\/export)(\?|$)|dry_run=1/i;

function _genIdemKey() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10) + "-" + Math.random().toString(36).slice(2, 8);
}

const ActionGuard = (() => {
  const _locks = new Set();
  const _timers = new Map();
  let _activeIdemKey = "";
  let _lastDupToastAt = 0;

  function genKey() {
    return _genIdemKey();
  }

  function resolveBtn(btnOrId) {
    if (btnOrId) {
      if (typeof btnOrId === "string") return $(btnOrId);
      if (btnOrId.nodeType === 1) return btnOrId;
    }
    try {
      const ev = window.event;
      if (!ev) return null;
      const cur = ev.currentTarget;
      if (cur && cur.nodeType === 1 && cur.tagName === "BUTTON") return cur;
      const tgt = ev.target;
      if (tgt && typeof tgt.closest === "function") {
        return tgt.closest("button");
      }
    } catch (e) {}
    return null;
  }

  function _warnDup(msg) {
    const now = Date.now();
    if (now - _lastDupToastAt > 900) {
      _lastDupToastAt = now;
      toast(msg || "正在提交中，请勿重复点击");
    }
  }

  function isLocked(lockKey) {
    return _locks.has(lockKey);
  }

  function consumeKey() {
    const k = _activeIdemKey || "";
    _activeIdemKey = "";
    return k;
  }

  async function run(lockKey, fn, opts = {}) {
    const key = String(lockKey || "action:default");
    if (_locks.has(key)) {
      _warnDup(opts.dupMsg || "正在提交中，请勿重复点击");
      return undefined;
    }
    _locks.add(key);
    const btn = resolveBtn(opts.btn);
    let origDisabled = false;
    let origHtml = "";
    let touchedBtn = false;
    if (btn) {
      origDisabled = !!btn.disabled;
      origHtml = btn.innerHTML;
      touchedBtn = true;
      btn.disabled = true;
      btn.classList.add("is-busy");
      btn.setAttribute("aria-busy", "true");
      if (opts.loadingText) btn.textContent = opts.loadingText;
    }
    const idemKey = opts.idemKey || genKey();
    const prevKey = _activeIdemKey;
    _activeIdemKey = idemKey;
    try {
      return await fn({ idemKey, btn });
    } finally {
      _activeIdemKey = prevKey;
      if (touchedBtn && btn && btn.isConnected) {
        btn.classList.remove("is-busy");
        btn.removeAttribute("aria-busy");
        if (opts.loadingText) btn.innerHTML = origHtml;
        btn.disabled = origDisabled;
      }
      const cooldown = opts.cooldownMs != null ? Number(opts.cooldownMs) : 350;
      if (cooldown > 0) {
        const oldT = _timers.get(key);
        if (oldT) clearTimeout(oldT);
        _timers.set(key, setTimeout(() => {
          _locks.delete(key);
          _timers.delete(key);
        }, cooldown));
      } else {
        _locks.delete(key);
      }
    }
  }

  return { genKey, resolveBtn, isLocked, consumeKey, run, warnDup: _warnDup };
})();
window.ActionGuard = ActionGuard;

function _shouldGuardMutation(path, method, opts) {
  const m = String(method || "GET").toUpperCase();
  if (!_MUTATION_METHODS.has(m)) return false;
  if (opts && opts.skipIdempotency) return false;
  if (_IDEM_SKIP_RE.test(String(path || ""))) return false;
  return true;
}

async function api(path, method = "GET", body, opts = {}) {
  const m = String(method || "GET").toUpperCase();
  const headers = { "Content-Type": "application/json" };
  const bodyStr = body !== undefined ? JSON.stringify(body) : undefined;
  const opt = { method: m, headers };
  if (opts.signal) opt.signal = opts.signal;
  if (bodyStr !== undefined) opt.body = bodyStr;

  const guard = _shouldGuardMutation(path, m, opts);
  let flightKey = "";
  if (guard) {
    const idemKey = opts.idempotencyKey || ActionGuard.consumeKey() || _genIdemKey();
    headers["X-Idempotency-Key"] = idemKey;
    if (!opts.allowDuplicate) {
      flightKey = `${m}|${path}|${bodyStr || ""}`;
      if (_INFLIGHT_MUTATIONS.has(flightKey)) {
        ActionGuard.warnDup("相同请求正在处理中，请勿重复点击");
        const dupErr = new Error("相同请求正在处理中，请勿重复点击");
        dupErr.duplicateBlocked = true;
        throw dupErr;
      }
      _INFLIGHT_MUTATIONS.set(flightKey, idemKey);
    }
  }

  try {
    const res = await fetch(routePath(path), opt);
    if (res.status === 401) { showLogin(); throw new Error("请先登录"); }
    if (!res.ok) {
      let msg = "请求失败", detail = null;
      try {
        const j = await res.json();
        detail = j.detail;
        // detail 可能是字符串，也可能是结构化对象（如编码冲突 {message, code_conflict}）
        msg = typeof j.detail === "string" ? j.detail : (j.detail && j.detail.message) || msg;
      } catch (e) {}
      const err = new Error(msg);
      err.status = res.status;
      err.detail = detail;   // 调用方需要时自行判断（如 409 编码冲突弹「替换」）
      throw err;
    }
    return res.json();
  } finally {
    if (flightKey) _INFLIGHT_MUTATIONS.delete(flightKey);
  }
}

async function apiUpload(path, file, fields, opts = {}) {
  const fd = new FormData();
  fd.append("file", file);
  // 附加表单字段（如聚水潭/刷单预览的「商品名 → 分仓」选择 wh_choices）
  Object.entries(fields || {}).forEach(([k, v]) => { if (v !== undefined && v !== null) fd.append(k, v); });
  const headers = {};
  const guard = _shouldGuardMutation(path, "POST", opts);
  let flightKey = "";
  if (guard) {
    const idemKey = opts.idempotencyKey || ActionGuard.consumeKey() || _genIdemKey();
    headers["X-Idempotency-Key"] = idemKey;
    if (!opts.allowDuplicate && file) {
      flightKey = `UPLOAD|${path}|${file.name || ""}|${file.size || 0}|${JSON.stringify(fields || {})}`;
      if (_INFLIGHT_MUTATIONS.has(flightKey)) {
        ActionGuard.warnDup("相同文件正在上传处理中，请勿重复点击");
        const dupErr = new Error("相同文件正在上传处理中，请勿重复点击");
        dupErr.duplicateBlocked = true;
        throw dupErr;
      }
      _INFLIGHT_MUTATIONS.set(flightKey, idemKey);
    }
  }
  try {
    const res = await fetch(routePath(path), { method: "POST", body: fd, headers });
    if (res.status === 401) { showLogin(); throw new Error("请先登录"); }
    if (!res.ok) {
      let msg = "请求失败";
      try { const j = await res.json(); msg = j.detail || msg; } catch (e) {}
      throw new Error(msg);
    }
    return res.json();
  } finally {
    if (flightKey) _INFLIGHT_MUTATIONS.delete(flightKey);
  }
}

let toastTimer = null;
function toast(msg, ms = 2400) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), ms);
}

function fmtMoney(v) {
  v = Number(v) || 0;
  return "¥" + v.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtNum(v) {
  v = Number(v) || 0;
  return Math.abs(v - Math.round(v)) < 1e-6 ? String(Math.round(v)) : String(+v.toFixed(4));
}
/* 商品默认展示/出库单位，以及用默认单位展示库存与成本 */
function defaultUnit(p) { return (p && p.default_unit) || (p && p.base_unit) || ""; }
function unitFactor(p, unit) { return (p.conversions || {})[unit] || 1; }
function fmtStock(p) {
  const du = defaultUnit(p);
  const f = unitFactor(p, du);
  if (du) return `${fmtNum(p.stock / (f || 1))} ${du}`;
  return `${fmtNum(p.stock)} ${p.base_unit}`;
}
function fmtCost(p) {
  const du = defaultUnit(p);
  const f = unitFactor(p, du);
  return `${fmtMoney(p.avg_cost * f)}/${du}`;
}
/* 人工（服务类）商品没有真实库存，也就不存在 FIFO 均价：它每单的价格就是你在商品里手填的
   「参考成本」，出库结算也是按这个单价结转的。以前这一格优先显示库存均价，人工流水一录
   就把手填单价盖住了（改完参考成本列表还是老数字，看起来像改不动），所以人工这类一律以
   手填参考成本为准，只有没填时才回落历史流水均价。 */
function refCostPrimary(p) {
  const avg = Number(p.avg_cost) || 0;
  const unit = Number(p.unit_cost) || 0;
  if (p && p.category === "人工") return unit > 0 ? unit : avg;
  return avg > 0 ? avg : unit;
}
/* 参考成本（默认单位）：库存商品/订单商品优先库存均价（先进先出，自动随出入库重算），无则用参考成本 */
function refCostHtml(p) {
  const du = defaultUnit(p);
  const f = unitFactor(p, du);
  const c = refCostPrimary(p);
  if (c > 0) return `${fmtMoney(c * f)}/${du}`;
  return "—";
}
/* 「成本」格的悬停说明：这格优先显示库存均价（随出入库自动重算），没有均价才用它手填的参考成本；
   人工商品反过来——只认手填单价。
   （用户容易以为这格就是自己填的参考成本，所以鼠标停上去要说清楚） */
function refCostTitle(p) {
  const du = defaultUnit(p);
  const f = unitFactor(p, du);
  const ref = p.unit_cost > 0 ? `${fmtMoney(p.unit_cost * f)}/${du}` : "未设置";
  if (p && p.category === "人工") {
    return p.unit_cost > 0
      ? `人工单价 ${ref}（你手填的参考成本，出库人工按它结转；改它就能改人工费）`
      : `未设置人工单价：可到编辑页填「参考成本」，列表暂时按历史流水均价 ${fmtMoney((p.avg_cost || 0) * f)}/${du} 显示`;
  }
  if (p.avg_cost > 0) {
    return `显示的是库存均价 ${fmtMoney(p.avg_cost * f)}/${du}（随出入库自动重算）；你手填的参考成本：${ref}`;
  }
  return p.unit_cost > 0
    ? `该商品还没有入库均价，显示的是你手填的参考成本 ${ref}`
    : "未设置成本：可到商品编辑页按默认单位填「参考成本」，或入库后自动形成均价";
}
/* 参考成本那一格的「排序值」：与 refCostHtml 的显示规则完全一致（均价优先，无则参考成本，按默认单位换算）。
   两者都为 0 时这一格显示「—」，排序时按空值处理（详见 compareVal），免得点了表头却看不出变化。 */
function refCostValue(p) {
  const c = refCostPrimary(p);
  if (!(c > 0)) return null;
  return c * (unitFactor(p, defaultUnit(p)) || 1);
}
/* 库存那一格的「排序值」：与列表里这一格显示的内容对齐——
   订单商品这一格显示的是「经库存商品」（库存记在它关联的库存商品上），故取该库存商品的现有库存；
   人工显示的是工作量；其余按默认单位换算后的库存。 */
/* 订单商品的扣减库存商品清单（支持多个；兼容旧的单关联字段） */
function prodStockLinks(p) {
  const raw = Array.isArray(p.stock_links) && p.stock_links.length
    ? p.stock_links
    : (p.stock_product_id ? [{ product_id: p.stock_product_id, multiplier: p.multiplier || 1 }] : []);
  return raw.map((l) => ({
    product_id: l.product_id,
    multiplier: Number(l.multiplier) || 1,
    name: l.name || (PRODUCTS.find((x) => x.id === l.product_id) || {}).name || "?",
    default_unit: l.default_unit || ((PRODUCTS.find((x) => x.id === l.product_id) || {}).default_unit || ""),
  }));
}
/* 商品的扣减方案清单：[{name, links:[{product_id, multiplier, name, default_unit, last_in_date}]}]。
   没配多方案时，把现有 stock_links 当成「方案1」返回（老数据口径不变，界面照样能编辑）。
   出库时会按各方案库存商品的「最近一次采购入库」日期自动选一套（后端 deduction_scheme）。 */
function prodSchemes(p) {
  const raw = (p && Array.isArray(p.stock_schemes)) ? p.stock_schemes.filter((s) => s && (s.links || []).length) : [];
  if (raw.length) {
    return raw.map((s, i) => ({
      name: (s.name || "").trim() || `方案${i + 1}`,
      links: (s.links || []).map((l) => ({
        product_id: l.product_id,
        multiplier: Number(l.multiplier) || 1,
        name: l.name || (PRODUCTS.find((x) => x.id === l.product_id) || {}).name || "?",
        default_unit: l.default_unit || ((PRODUCTS.find((x) => x.id === l.product_id) || {}).default_unit || ""),
        last_in_date: l.last_in_date || "",
      })),
    }));
  }
  const links = prodStockLinks(p || {});
  return links.length ? [{ name: "方案1", links }] : [];
}
function stockSortValue(p) {
  if (p.product_type === "order") {
    const links = prodStockLinks(p);
    if (!links.length) return 0; // 代发（未关联库存商品）：本仓不持有该商品库存
    const sp = PRODUCTS.find((x) => x.id === links[0].product_id);
    if (!sp) return 0;
    return (Number(sp.stock) || 0) / (unitFactor(sp, defaultUnit(sp)) || 1);
  }
  if (p.category === "人工") return Number(p.workload) || 0;
  return (Number(p.stock) || 0) / (unitFactor(p, defaultUnit(p)) || 1);
}
/* 出库默认单价：优先默认售价，其次参考成本（库存均价/参考成本，按所选单位换算） */
function fillSalePrice(tr, p, unit) {
  const factor = (p.conversions || {})[unit] || 1;
  let price = 0;
  if (p.sale_price > 0) price = p.sale_price * factor;
  else if (p.avg_cost > 0) price = p.avg_cost * factor;
  else if (p.unit_cost > 0) price = p.unit_cost * factor;
  const inp = tr.querySelectorAll("input[type=number]")[1];
  if (price > 0) inp.value = +price.toFixed(2);
}
function today() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
function yesterday() {
  const d = new Date();
  d.setDate(d.getDate() - 1);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
function monthStart() {
  return today().slice(0, 8) + "01";
}
function daysAgo(n) {
  const d = new Date();
  d.setDate(d.getDate() - n);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/* ---------- 导航 ---------- */
const PAGE_TITLES = {
  home: "工作台", stock: "库存管理",   inbound: "入库", outbound: "出库 / 销售",
  "warehouse-in": "入仓", "wingroup": "入仓批次明细", eva: "待办中心",
  products: "商品", ledger: "管理账中心", report: "财务报表", adprofit: "广告利润", otherexp: "其他收支", payables: "待付款账单", dsrecon: "代发单据核对",
  import: "批量导入", jushuitan: "聚水潭关联",
  backup: "备份与恢复",
};
let prodForceCat = "";  // 包材 / 人工 / 快递 等独立入口强制筛选的商品分类
let prodForceType = ""; // 关联结算 等独立入口强制筛选的商品类型（order）
function setProductTabFilter(type, cat) {
  prodForceType = type || "";
  prodForceCat = cat || "";
  renderProducts();
}
function getProductTabFilter() {
  return { type: prodForceType || "", cat: prodForceCat || "" };
}
function goProducts() { prodForceCat = ""; prodForceType = ""; goPage("products"); }
function goPage(name) {
  if (name === "otherexp") {
    if (typeof LG_TAB !== "undefined") LG_TAB = "otherexp";
    return goPage("ledger");
  }
  if (typeof closeAllDrawers === "function") closeAllDrawers();
  if (typeof syncTopbarTitle === "function") syncTopbarTitle(name);
  // 高亮当前导航项
  document.querySelectorAll(".nav-item").forEach((x) => {
    const hit = x.dataset.page === name &&
      (name !== "products" || !x.dataset.cat && !x.dataset.type ||
        ((x.dataset.cat || "") === (prodForceCat || "") &&
         (x.dataset.type || "") === (prodForceType || "")));
    x.classList.toggle("active", hit);
  });
  if (name === "products" && typeof syncProdTabUI === "function") syncProdTabUI();
  document.querySelectorAll(".page").forEach((x) => x.classList.remove("active"));
  const page = $("page-" + name);
  if (!page) return;   // 老书签/失效深链（如 #/eva）不再报错
  page.classList.add("active");
  const loaders = {
    home: loadDashboard, stock: loadStock, inbound: initInbound, outbound: initOutbound,
    "warehouse-in": loadWarehouseIn, wingroup: renderWinGroupPage,
    products: renderProducts, report: loadReport, import: loadImportPage, jushuitan: loadMappingPage,
    backup: loadBackupPage, fresh: loadFresh, packrules: loadPackRules, pdata: loadPdataPage,
    "fresh-in": loadFreshInbound,   // 鲜货入库（二级页，从出库/销售页进入，也可用 #/fresh-in 深链）
    deduction: loadDeductionPage, express: loadExpressPage, settings: loadSettingsPage,
    otherexp: loadOtherExpensePage, payables: loadPayablesPage, dsrecon: loadDsReconPage,
    ledger: loadLedgerCenterPage,
    eva: loadEva,   // 待办中心：全部 / AI 识别 / 聚水潭 / 京东 POP 的唯一入口，也可用 #/eva 深链
    adprofit: loadAdProfit,   // 广告利润（财务报表口径 + 挂载服务 CPS/京准通花费）
  };
  (loaders[name] || (() => {}))();
}
/* 设置二级页面：商品资料备份 / 备份与恢复 / 批量导入 / 聚水潭关联 */
function switchSettingsTab(panel) {
  document.querySelectorAll("#settingsSeg .seg-item").forEach((x) => x.classList.toggle("active", x.dataset.panel === panel));
  document.querySelectorAll("#page-settings .settings-panel").forEach((x) => { x.style.display = x.dataset.panel === panel ? "" : "none"; });
  if (panel === "pdata") loadPdataPage();
  else if (panel === "backup") loadBackupPage();
  else if (panel === "jushuitan") loadMappingPage();
  else if (panel === "jstauto") {
    // 自动出库设置：聚水潭 / 京麦 两个模块，按上次停留的模块恢复显示
    switchAutoModule(AUTO_MODULE);
    if (AUTO_MODULE === "pop") { if (!POP_AUTO) loadPopAutoPage(); }
    else loadJstAutoPage();
  }
  else if (panel === "modules") renderNavModulesPanel();
}
async function loadSettingsPage() { switchSettingsTab("pdata"); }

/* ---------- 模块显示调整（侧边栏功能显隐，记忆化到本机浏览器） ---------- */
const NAV_HIDDEN_KEY = "erp_nav_hidden"; // 本机偏好前缀；实际按分仓隔离，见 navHiddenKey()
/** 侧边栏导航项的稳定标识：页面 + 分类/类型限定，保证「商品 / 关联结算 / 包材」各自独立 */
function navModKey(el) {
  const parts = [el.dataset.page || (el.dataset.action ? "action:" + el.dataset.action : "?")];
  if (el.dataset.cat) parts.push("cat=" + el.dataset.cat);
  if (el.dataset.type) parts.push("type=" + el.dataset.type);
  return parts.join("|");
}
/** 侧边栏显隐偏好按分仓隔离：key = erp_nav_hidden:<分仓key>，未取到分仓时退回全局 */
function navHiddenKey() {
  const wh = (CURRENT_USER && CURRENT_USER.warehouse && CURRENT_USER.warehouse.key) || "";
  return wh ? `${NAV_HIDDEN_KEY}:${wh}` : NAV_HIDDEN_KEY;
}
function getHiddenNavMods() {
  try { return new Set(JSON.parse(localStorage.getItem(navHiddenKey()) || "[]")); }
  catch (e) { return new Set(); }
}
function setHiddenNavMods(set) { localStorage.setItem(navHiddenKey(), JSON.stringify([...set])); }
/** 按本机偏好应用侧边栏显隐；「设置」入口锁定常显，避免把自己锁死 */
function applyNavVisibility() {
  const nav = document.querySelector(".side-nav");
  if (!nav) return;
  const hidden = getHiddenNavMods();
  nav.querySelectorAll(":scope > .nav-item").forEach((el) => {
    const locked = el.dataset.page === "settings";
    el.style.display = (!locked && hidden.has(navModKey(el))) ? "none" : "";
  });
  // 分组内功能全被隐藏时，连带隐藏该分组标题
  let group = null, hasVisible = false;
  const flush = () => { if (group) group.style.display = hasVisible ? "" : "none"; };
  nav.querySelectorAll(":scope > .nav-group, :scope > .nav-item").forEach((el) => {
    if (el.classList.contains("nav-group")) { flush(); group = el; hasVisible = false; }
    else if (el.style.display !== "none") hasVisible = true;
  });
  flush();
}
/** 设置页「模块显示」面板：按侧边栏分组列出各功能的显示开关 */
function renderNavModulesPanel() {
  const box = $("navModList");
  const nav = document.querySelector(".side-nav");
  if (!box || !nav) return;
  const hidden = getHiddenNavMods();
  const groups = [];
  let cur = { name: "", items: [] };
  nav.querySelectorAll(":scope > .nav-group, :scope > .nav-item").forEach((el) => {
    if (el.classList.contains("nav-group")) {
      if (cur.items.length) groups.push(cur);
      cur = { name: el.textContent.trim(), items: [] };
    } else {
      const locked = el.dataset.page === "settings";
      cur.items.push({ key: navModKey(el), label: el.textContent.trim(), locked });
    }
  });
  if (cur.items.length) groups.push(cur);
  box.innerHTML = groups.map((g) => `
    <div class="card" style="margin-bottom:10px;">
      <div class="card-head"><h3>${esc(g.name || "其他")}</h3><span class="hint">勾选后在侧边栏显示</span></div>
      <div class="form-grid">
        ${g.items.map((it) => `
          <label class="check-inline" ${it.locked ? 'title="设置入口固定显示，不可隐藏"' : ""}>
            <input type="checkbox" ${hidden.has(it.key) ? "" : "checked"} ${it.locked ? "disabled" : ""}
              onchange="toggleNavModule('${it.key}', this.checked)" /> ${esc(it.label)}
          </label>`).join("")}
      </div>
    </div>`).join("") + `
    <p class="hint">当前分仓：<b>${esc((CURRENT_USER && CURRENT_USER.warehouse && CURRENT_USER.warehouse.name) || "未指定分仓")}</b>。
    显隐设置<b>按分仓各自独立保存</b>，切换分仓后互不影响；隐藏只影响左侧菜单的显示，不影响数据与权限；「设置」入口始终保留，方便随时回来调整。</p>`;
}
function toggleNavModule(key, visible) {
  const hidden = getHiddenNavMods();
  if (visible) hidden.delete(key); else hidden.add(key);
  setHiddenNavMods(hidden);
  applyNavVisibility();
  toast(visible ? "已显示该模块" : "已隐藏该模块");
}
function resetNavModules() {
  setHiddenNavMods(new Set());
  applyNavVisibility();
  renderNavModulesPanel();
  toast("已恢复显示全部模块");
}
/* 支持通过地址栏 hash 深链到二级页（用于「未关联商品」跳转新标签手动新增商品）
   例：#/products/new?name=新鲜香蕈菌250g */
function applyHashRoute() {
  const raw = (location.hash || "").replace(/^#\/?/, "");
  if (!raw) return;
  const [path, qs] = raw.split("?");
  const params = new URLSearchParams(qs || "");
  const segs = path.split("/").filter(Boolean);
  const page = segs[0] || "";
  if (!page) return;
  if (page === "settings") {
    goPage("settings");
    switchSettingsTab(segs[1] || params.get("tab") || "pdata");
  } else if (page === "products" && segs[1] === "new") {
    goPage("products");
    const name = params.get("name") || "";
    setTimeout(() => openProductModal(0, name), 80);
  } else {
    goPage(page);
  }
}
window.addEventListener("hashchange", applyHashRoute);
/* =============== 快递费规则（多快递公司） =============== */
let EXPRESS_CFG = null;        // {default_carrier, carriers:[{id,name,mode,first_kg,first_kg_fee,extra_step_kg,per_extra_kg,tiers,rate_per_kg,round_up,zones,label_fee,vol_divisor,note}]}
let EXPRESS_EDIT_ID = null;    // 正在编辑的快递公司 id（null=新增中）

function expressNormProv(s) {
  let t = String(s || "").trim();
  for (const suf of ["维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "特别行政区", "省", "市"]) {
    if (t.length > suf.length && t.endsWith(suf)) { t = t.slice(0, -suf.length); break; }
  }
  return t;
}
function expressNormZones(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  raw.forEach((z) => {
    if (!z || typeof z !== "object") return;
    const name = String(z.name || "").trim();
    if (!name) return;
    const provRaw = Array.isArray(z.provinces) ? z.provinces : String(z.provinces || "").split(/[\s,，、;；/]+/);
    const provinces = [...new Set(provRaw.map(expressNormProv).filter(Boolean))];
    const overMode = z.over_mode === "step" ? "step" : "per_kg";
    const step = Number(z.over_step_kg) > 0 ? Number(z.over_step_kg) : 1;
    const price = Math.max(0, Number(z.over_price) || 0);
    out.push({ name, provinces, tiers: expressNormTiers(z.tiers), over_mode: overMode, over_step_kg: step, over_price: price });
  });
  return out;
}
function expressNormTiers(raw) {
  if (!Array.isArray(raw)) return [];
  const map = new Map();
  raw.forEach((t) => {
    const mk = Math.round((parseFloat(t?.max_kg) || 0) * 10000) / 10000;
    const fee = Math.round((parseFloat(t?.fee) || 0) * 10000) / 10000;
    if (mk > 0 && isFinite(fee) && fee >= 0) map.set(mk, fee);
  });
  return [...map.entries()].sort((a, b) => a[0] - b[0]).map(([max_kg, fee]) => ({ max_kg, fee }));
}
function expressModeLabel(mode) {
  if (mode === "flat") return "每 kg 单价";
  if (mode === "steps") return "分段阶梯";
  if (mode === "zone") return "区域阶梯";
  return "首重 + 续重";
}
function expressCarrierSummary(c) {
  const mode = c.mode || "tiered";
  const extras = [];
  if (Number(c.label_fee) > 0) extras.push(`面单费 ¥${fmtNum(c.label_fee)}/单`);
  if (Number(c.vol_divisor) > 0) extras.push(`计泡系数 ${fmtNum(c.vol_divisor)}`);
  const extraTail = extras.length ? `；${extras.join("；")}` : "";
  if (mode === "zone") {
    const zones = expressNormZones(c.zones);
    if (!zones.length) return "按目的区域阶梯（未配置区域）" + extraTail;
    const parts = zones.map((z) => {
      const first = z.tiers.length ? z.tiers[0].fee : 0;
      const last = z.tiers.length ? z.tiers[z.tiers.length - 1] : null;
      let tail = "";
      if (z.over_price > 0) {
        tail = z.over_mode === "step"
          ? `，续重每${fmtNum(z.over_step_kg)}kg ¥${fmtNum(z.over_price)}`
          : `${last ? `，超${fmtNum(last.max_kg)}kg` : ""} ¥${fmtNum(z.over_price)}/kg×重量`;
      }
      return `${z.name} ¥${fmtNum(first)}起${z.tiers.length > 1 ? `~${fmtNum(last.fee)}` : ""}${tail}`;
    });
    return `按目的区域阶梯（${zones.length} 区）：${parts.join("；")}${extraTail}`;
  }
  if (mode === "flat") return `每 kg ¥${fmtNum(c.rate_per_kg)}${extraTail}`;
  const step = Number(c.extra_step_kg) > 0 ? Number(c.extra_step_kg) : 1;
  const extra = Number(c.per_extra_kg) || 0;
  if (mode === "steps") {
    const tiers = expressNormTiers(c.tiers);
    if (tiers.length) {
      const segs = tiers.map((t) => `≤${fmtNum(t.max_kg)}kg ¥${fmtNum(t.fee)}`).join(" / ");
      const lastKg = tiers[tiers.length - 1].max_kg;
      const tail = extra > 0
        ? `；超 ${fmtNum(lastKg)}kg 每超 ${fmtNum(step)}kg ¥${fmtNum(extra)}${c.round_up ? "（向上取整）" : ""}`
        : "";
      return segs + tail + extraTail;
    }
  }
  const fk = Number(c.first_kg) > 0 ? Number(c.first_kg) : 1;
  return `${fmtNum(fk)}kg 内 ¥${fmtNum(c.first_kg_fee)} + 每超 ${fmtNum(step)}kg ¥${fmtNum(extra)}${c.round_up ? "（续重向上取整）" : ""}${extraTail}`;
}
function renderExpressCarrierTable() {
  const t = $("exprCarrierTable");
  if (!t) return;
  const doc = EXPRESS_CFG || { default_carrier: "", carriers: [] };
  const rows = (doc.carriers || []).map((c) => {
    const isActive = c.id === EXPRESS_EDIT_ID;
    const isDef = c.id === doc.default_carrier;
    return `<tr class="expr-row${isActive ? " active" : ""}" onclick="expressEditCarrier('${esc(c.id)}')" title="点击切换查看/编辑「${esc(c.name)}」">
      <td>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <b>${esc(c.name)}</b>
          ${isDef ? '<span class="badge" style="background:var(--primary,#2563eb);color:#fff;">默认</span>' : ""}
          ${isActive ? '<span class="badge in" style="font-size:11px;">编辑中</span>' : ""}
        </div>
        ${c.note ? `<div class="muted" style="font-size:12px;margin-top:2px;">${esc(c.note)}</div>` : ""}
      </td>
      <td>${esc(expressCarrierSummary(c))}</td>
      <td style="white-space:nowrap;">${expressModeLabel(c.mode)}</td>
      <td class="line-actions" onclick="event.stopPropagation()">
        ${isDef ? "" : `<button class="btn sm secondary" onclick="event.stopPropagation();expressSetDefault('${esc(c.id)}')">设为默认</button>`}
        <button class="btn sm danger" onclick="event.stopPropagation();expressDeleteCarrier('${esc(c.id)}')">删除</button>
      </td></tr>`;
  }).join("");
  t.innerHTML = `<thead><tr><th style="width:28%;">快递公司</th><th>计费规则</th><th style="width:92px;">计费方式</th><th style="width:132px;">操作</th></tr></thead>
    <tbody>${rows || `<tr><td colspan="4" class="empty">暂无快递规则，点「新增」添加（如 京东快递 / 中通 / 顺丰）</td></tr>`}</tbody>`;
}
function expressTierRowHtml(maxKg = "", fee = "") {
  return `<div class="expr-tier-row">
    <span class="muted">重量 ≤</span>
    <input class="exp-tier-kg" type="number" step="any" min="0.01" value="${maxKg === "" ? "" : maxKg}" placeholder="如 0.5" oninput="previewExpress()" />
    <span class="muted">kg</span>
    <span class="muted" style="margin:0 4px;">→</span>
    <input class="exp-tier-fee" type="number" step="0.01" min="0" value="${fee === "" ? "" : fee}" placeholder="运费(元)" oninput="previewExpress()" />
    <span class="muted">元</span>
    <button class="btn sm danger" type="button" onclick="this.closest('.expr-tier-row').remove();previewExpress();">删</button>
  </div>`;
}
function renderExpressTierRows(tiers) {
  const box = $("expTierRows");
  if (!box) return;
  const list = Array.isArray(tiers) && tiers.length ? tiers : [];
  box.innerHTML = list.map((t) => expressTierRowHtml(t.max_kg, t.fee)).join("");
}
function expressAddTierRow(maxKg, fee) {
  const box = $("expTierRows");
  if (!box) return;
  let nextKg = maxKg;
  if (nextKg === undefined) {
    const existing = collectExpressTiers(true).map((t) => t.max_kg).filter((v) => v > 0);
    const last = existing.length ? Math.max(...existing) : 0;
    nextKg = last === 0 ? 0.5 : (last < 1 ? 1 : last + 1);
  }
  box.insertAdjacentHTML("beforeend", expressTierRowHtml(nextKg, fee === undefined ? "" : fee));
  previewExpress();
}
function expressApplyTierPreset() {
  renderExpressTierRows([
    { max_kg: 0.5, fee: 2.5 },
    { max_kg: 1, fee: 3 },
    { max_kg: 2, fee: 4 },
    { max_kg: 3, fee: 5 },
  ]);
  if ($("expStepKg") && !(parseFloat($("expStepKg").value) > 0)) $("expStepKg").value = 1;
  previewExpress();
}
/* ---------- 区域阶梯（zone 模式）：按目的省份分组，每组一套重量分段价目表 ---------- */
function expressZoneTierRowHtml(maxKg = "", fee = "") {
  return `<div class="expr-tier-row expr-zone-tier-row">
    <span class="muted">≤</span>
    <input class="exp-zt-kg" type="number" step="any" min="0.01" value="${maxKg === "" ? "" : maxKg}" placeholder="kg" oninput="previewExpress()" />
    <span class="muted">kg →</span>
    <input class="exp-zt-fee" type="number" step="0.01" min="0" value="${fee === "" ? "" : fee}" placeholder="元" oninput="previewExpress()" />
    <span class="muted">元</span>
    <button class="btn sm danger" type="button" onclick="this.closest('.expr-zone-tier-row').remove();previewExpress();">删</button>
  </div>`;
}
function expressZoneCardHtml(z) {
  const tiers = Array.isArray(z?.tiers) ? z.tiers : [];
  const provinces = Array.isArray(z?.provinces) ? z.provinces.join("、") : String(z?.provinces || "");
  const overMode = z?.over_mode === "step" ? "step" : "per_kg";
  const tierRows = tiers.map((t) => expressZoneTierRowHtml(t.max_kg, t.fee)).join("");
  return `<div class="expr-zone-card">
    <div class="expr-zone-head">
      <input class="exp-z-name" placeholder="区域名如 普通地区 / 北上深 / 内蒙" value="${esc(z?.name || "")}" oninput="previewExpress()" />
      <button class="btn sm danger" type="button" onclick="this.closest('.expr-zone-card').remove();previewExpress();">删除区域</button>
    </div>
    <div class="expr-zone-prov">
      <span class="muted">包含省份（顿号/逗号/空格分隔；未匹配到的省份按第一个区域算）</span>
      <input class="exp-z-prov" placeholder="如 北京、上海、广东" value="${esc(provinces)}" oninput="previewExpress()" />
    </div>
    <div class="expr-zone-tiers">
      <div class="expr-subhead" style="margin-bottom:4px;">
        <span>重量分段固定价</span>
        <button class="btn sm secondary" type="button" onclick="expressAddZoneTier(this)">＋ 添加重量段</button>
      </div>
      <div class="exp-z-tiers">${tierRows || '<div class="muted exp-z-empty" style="font-size:12px;">暂无分段（按下方超重规则直接计费）</div>'}</div>
    </div>
    <div class="expr-zone-over">
      <span class="muted">超过最高分段后</span>
      <select class="exp-z-overmode" onchange="expressZoneOverChanged(this)">
        <option value="per_kg"${overMode === "per_kg" ? " selected" : ""}>按整体重量 × 单价（元/KG，如 5.01kg 以上 重量×2）</option>
        <option value="step"${overMode === "step" ? " selected" : ""}>每续 N kg 加收（如 6+6 / 14+14）</option>
      </select>
      <span class="muted">单价 ¥</span>
      <input class="exp-z-overprice" type="number" step="0.01" min="0" value="${z?.over_price ?? ""}" placeholder="如 2" oninput="previewExpress()" />
      <span class="exp-z-overstep-wrap" style="display:${overMode === "step" ? "inline-flex" : "none"};align-items:center;gap:4px;">
        <span class="muted">每续</span>
        <input class="exp-z-overstep" type="number" step="any" min="0.01" value="${z?.over_step_kg ?? 1}" placeholder="1" oninput="previewExpress()" />
        <span class="muted">kg</span>
      </span>
    </div>
  </div>`;
}
function renderExpressZones(zones) {
  const box = $("expZoneList");
  if (!box) return;
  const list = Array.isArray(zones) ? zones : [];
  box.innerHTML = list.length
    ? list.map(expressZoneCardHtml).join("")
    : '<div class="muted" style="font-size:12px;">还没有目的区域，点上方「＋ 添加区域」，或点「圆通价目表模板」一键填入。</div>';
}
function expressAddZone() {
  const box = $("expZoneList");
  if (!box) return;
  if (!box.querySelector(".expr-zone-card")) box.innerHTML = "";
  box.insertAdjacentHTML("beforeend", expressZoneCardHtml({ name: "", provinces: "", tiers: [], over_mode: "per_kg", over_step_kg: 1, over_price: 0 }));
  previewExpress();
}
function expressAddZoneTier(btn) {
  const card = btn.closest(".expr-zone-card");
  if (!card) return;
  const box = card.querySelector(".exp-z-tiers");
  if (!box) return;
  box.querySelector(".exp-z-empty")?.remove();
  const existing = [...box.querySelectorAll(".exp-zt-kg")]
    .map((inp) => parseFloat(inp.value)).filter((v) => v > 0);
  const last = existing.length ? Math.max(...existing) : 0;
  const nextKg = last === 0 ? 1 : (last < 3 ? last + 1 : last + 2);
  box.insertAdjacentHTML("beforeend", expressZoneTierRowHtml(nextKg, ""));
  previewExpress();
}
function expressZoneOverChanged(sel) {
  const card = sel.closest(".expr-zone-card");
  const wrap = card?.querySelector(".exp-z-overstep-wrap");
  if (wrap) wrap.style.display = sel.value === "step" ? "inline-flex" : "none";
  previewExpress();
}
function collectExpressZones(keepRaw = false) {
  const box = $("expZoneList");
  if (!box) return [];
  const zones = [];
  box.querySelectorAll(".expr-zone-card").forEach((card) => {
    const name = (card.querySelector(".exp-z-name")?.value || "").trim();
    if (!name) return;
    const provText = (card.querySelector(".exp-z-prov")?.value || "").trim();
    const provinces = provText ? provText.split(/[\s,，、;；/]+/).map(expressNormProv).filter(Boolean) : [];
    const rawTiers = [];
    card.querySelectorAll(".expr-zone-tier-row").forEach((row) => {
      const kgStr = (row.querySelector(".exp-zt-kg")?.value || "").trim();
      const feeStr = (row.querySelector(".exp-zt-fee")?.value || "").trim();
      if (!kgStr && !feeStr) return;
      rawTiers.push({ max_kg: parseFloat(kgStr), fee: parseFloat(feeStr) });
    });
    const over_mode = card.querySelector(".exp-z-overmode")?.value === "step" ? "step" : "per_kg";
    const over_price = Math.max(0, parseFloat(card.querySelector(".exp-z-overprice")?.value) || 0);
    const overStepRaw = parseFloat(card.querySelector(".exp-z-overstep")?.value);
    const over_step_kg = Number.isFinite(overStepRaw) && overStepRaw > 0 ? overStepRaw : 1;
    zones.push({
      name, provinces: [...new Set(provinces)],
      tiers: keepRaw ? rawTiers : expressNormTiers(rawTiers),
      over_mode, over_step_kg, over_price,
    });
  });
  return zones;
}
/** 李总家圆通价目表模板（真实计费）：按区域分段 + 5.01kg 以上 重量×单价 / 内蒙 6+6 / 偏远 14+14，面单费 4.15，计泡 8000 */
function expressApplyZonePreset() {
  const preset = [
    { name: "普通地区",
      provinces: "天津、重庆、河北、山西、江苏、浙江、安徽、福建、江西、山东、河南、湖北、湖南、广西、四川、贵州、云南、陕西、台湾、香港、澳门",
      tiers: [{ max_kg: 1, fee: 1.6 }, { max_kg: 2, fee: 2.25 }, { max_kg: 3, fee: 2.7 }, { max_kg: 5, fee: 3.9 }],
      over_mode: "per_kg", over_price: 2, over_step_kg: 1 },
    { name: "北上深", provinces: "北京、上海、广东",
      tiers: [{ max_kg: 1, fee: 2.6 }, { max_kg: 2, fee: 3.25 }, { max_kg: 3, fee: 3.7 }, { max_kg: 5, fee: 5.7 }],
      over_mode: "per_kg", over_price: 2.5, over_step_kg: 1 },
    { name: "东三省", provinces: "辽宁、吉林、黑龙江",
      tiers: [{ max_kg: 1, fee: 2.6 }, { max_kg: 2, fee: 3.25 }, { max_kg: 3, fee: 3.7 }, { max_kg: 5, fee: 5.7 }],
      over_mode: "per_kg", over_price: 2.5, over_step_kg: 1 },
    { name: "西北、海南", provinces: "海南、甘肃、青海、宁夏",
      tiers: [{ max_kg: 1, fee: 3 }, { max_kg: 2, fee: 4 }, { max_kg: 3, fee: 5 }, { max_kg: 5, fee: 8 }],
      over_mode: "per_kg", over_price: 3.5, over_step_kg: 1 },
    { name: "内蒙", provinces: "内蒙古",
      tiers: [{ max_kg: 1, fee: 6 }],
      over_mode: "step", over_price: 6, over_step_kg: 1 },
    { name: "偏远地区", provinces: "西藏、新疆",
      tiers: [{ max_kg: 1, fee: 14 }],
      over_mode: "step", over_price: 14, over_step_kg: 1 },
  ];
  renderExpressZones(preset);
  if ($("expLabelFee") && !(parseFloat($("expLabelFee").value) > 0)) $("expLabelFee").value = "4.15";
  if ($("expVolDivisor") && !(parseFloat($("expVolDivisor").value) > 0)) $("expVolDivisor").value = "8000";
  previewExpress();
}
function collectExpressTiers(keepRaw = false) {
  const box = $("expTierRows");
  if (!box) return [];
  const raw = [];
  box.querySelectorAll(".expr-tier-row").forEach((row) => {
    const kgStr = (row.querySelector(".exp-tier-kg")?.value || "").trim();
    const feeStr = (row.querySelector(".exp-tier-fee")?.value || "").trim();
    if (!kgStr && !feeStr) return;
    raw.push({ max_kg: parseFloat(kgStr), fee: parseFloat(feeStr) });
  });
  return keepRaw ? raw : expressNormTiers(raw);
}
function syncExpressModeUI() {
  const mode = $("expMode")?.value || "tiered";
  if ($("expTieredBox")) $("expTieredBox").style.display = mode === "tiered" ? "" : "none";
  if ($("expStepsBox")) $("expStepsBox").style.display = mode === "steps" ? "" : "none";
  if ($("expExtraBox")) $("expExtraBox").style.display = (mode === "tiered" || mode === "steps") ? "" : "none";
  if ($("expFlatBox")) $("expFlatBox").style.display = mode === "flat" ? "" : "none";
  if ($("expZoneBox")) $("expZoneBox").style.display = mode === "zone" ? "" : "none";
  if ($("expExtraBoxTitle")) {
    $("expExtraBoxTitle").textContent = mode === "steps" ? "超过最高段后续重规则" : "续重规则";
  }
}
function expressModeChanged() {
  const mode = $("expMode")?.value || "tiered";
  if (mode === "steps" && $("expTierRows") && !$("expTierRows").children.length) {
    const fk = parseFloat($("expFirstKg")?.value) || 1;
    const ff = parseFloat($("expFirst")?.value) || 3.6;
    const step = parseFloat($("expStepKg")?.value) || 1;
    const ex = parseFloat($("expExtra")?.value) || 1;
    const init = fk < 1
      ? [{ max_kg: fk, fee: ff }, { max_kg: 1, fee: +(ff + ex).toFixed(2) }, { max_kg: 3, fee: +(ff + ex * 3).toFixed(2) }]
      : [{ max_kg: fk, fee: ff }, { max_kg: +(fk + step).toFixed(2), fee: +(ff + ex).toFixed(2) }];
    renderExpressTierRows(init);
  }
  syncExpressModeUI();
  previewExpress();
}
function fillExpressForm(c) {
  EXPRESS_EDIT_ID = c ? c.id : null;
  const mode = c && ["tiered", "steps", "flat", "zone"].includes(c.mode) ? c.mode : "tiered";
  $("expName").value = c ? c.name : "";
  $("expMode").value = mode;
  if ($("expFirstKg")) $("expFirstKg").value = c && Number(c.first_kg) > 0 ? c.first_kg : 1;
  $("expFirst").value = c ? c.first_kg_fee : 3.6;
  if ($("expStepKg")) $("expStepKg").value = c && Number(c.extra_step_kg) > 0 ? c.extra_step_kg : 1;
  $("expExtra").value = c ? c.per_extra_kg : 1;
  $("expRate").value = c ? c.rate_per_kg : 3.6;
  $("expRoundUp").checked = c ? !!c.round_up : true;
  if ($("expLabelFee")) $("expLabelFee").value = c && Number(c.label_fee) > 0 ? c.label_fee : 0;
  if ($("expVolDivisor")) $("expVolDivisor").value = c && Number(c.vol_divisor) > 0 ? c.vol_divisor : 0;
  $("expNote").value = c ? (c.note || "") : "";
  renderExpressTierRows(c && Array.isArray(c.tiers) ? c.tiers : []);
  renderExpressZones(c && Array.isArray(c.zones) ? c.zones : []);
  if ($("expCarrierTitle")) {
    const isDef = !!(c && EXPRESS_CFG && c.id === EXPRESS_CFG.default_carrier);
    $("expCarrierTitle").innerHTML = c
      ? `编辑计费规则 · ${esc(c.name)}${isDef ? ' <span class="badge" style="background:var(--primary,#2563eb);color:#fff;margin-left:4px;">默认</span>' : ""}`
      : "新增快递公司 · 编辑计费规则";
  }
  const isDef = !!(c && EXPRESS_CFG && c.id === EXPRESS_CFG.default_carrier);
  if ($("expSetDefBtn")) $("expSetDefBtn").style.display = (!c || isDef) ? "none" : "";
  if ($("expDelBtn")) $("expDelBtn").style.display = c ? "" : "none";
  syncExpressModeUI();
  renderExpressCarrierTable();
  previewExpress();
}
function currentExprCfg() {
  const fk = parseFloat($("expFirstKg")?.value);
  const step = parseFloat($("expStepKg")?.value);
  const labelFee = parseFloat($("expLabelFee")?.value);
  const volDiv = parseFloat($("expVolDivisor")?.value);
  return {
    id: EXPRESS_EDIT_ID || "",
    name: ($("expName").value || "").trim(),
    note: ($("expNote").value || "").trim(),
    mode: $("expMode").value || "tiered",
    first_kg: isFinite(fk) && fk > 0 ? fk : 1,
    first_kg_fee: parseFloat($("expFirst").value) || 0,
    extra_step_kg: isFinite(step) && step > 0 ? step : 1,
    per_extra_kg: parseFloat($("expExtra").value) || 0,
    tiers: collectExpressTiers(false),
    rate_per_kg: parseFloat($("expRate").value) || 0,
    round_up: $("expRoundUp").checked,
    zones: collectExpressZones(false),
    label_fee: Number.isFinite(labelFee) && labelFee > 0 ? labelFee : 0,
    vol_divisor: Number.isFinite(volDiv) && volDiv > 0 ? volDiv : 0,
  };
}
function exprFee(cfg, w, zone, volumeCm3) {
  if (!cfg) return 0;
  let weight = Math.max(0, Number(w) || 0);
  const vd = Number(cfg.vol_divisor) || 0;
  const vol = Number(volumeCm3) || 0;
  if (vd > 0 && vol > 0) weight = Math.max(weight, Math.round((vol / vd) * 1000) / 1000);
  const labelFee = Math.max(0, Number(cfg.label_fee) || 0);
  const mode = cfg.mode || "tiered";
  if (mode === "zone") {
    const zones = expressNormZones(cfg.zones);
    if (!zones.length) return Math.round(labelFee * 100) / 100;
    let z = null;
    const key = String(zone || "").trim();
    if (key) {
      z = zones.find((x) => x.name === key);
      if (!z) {
        const nk = expressNormProv(key);
        z = zones.find((x) => (x.provinces || []).some((p) => {
          const np = expressNormProv(p);
          return np && (np === nk || key.includes(np) || np.includes(nk));
        }));
      }
    }
    if (!z) z = zones[0];
    let base = 0;
    const hit = z.tiers.find((t) => weight <= t.max_kg + 1e-9);
    if (hit) base = hit.fee;
    else if (z.over_mode === "step") {
      const last = z.tiers.length ? z.tiers[z.tiers.length - 1] : null;
      const step = Number(z.over_step_kg) > 0 ? Number(z.over_step_kg) : 1;
      if (last) {
        const over = Math.max(0, weight - last.max_kg);
        base = last.fee + Math.ceil(Math.round((over / step) * 1e9) / 1e9) * z.over_price;
      } else {
        base = Math.ceil(Math.round((weight / step) * 1e9) / 1e9) * z.over_price;
      }
    } else {
      base = weight * z.over_price;
    }
    return Math.round((base + labelFee) * 100) / 100;
  }
  if (mode === "flat") return Math.round((weight * (Number(cfg.rate_per_kg) || 0) + labelFee) * 100) / 100;
  const step = Number(cfg.extra_step_kg) > 0 ? Number(cfg.extra_step_kg) : 1;
  const extra = Number(cfg.per_extra_kg) || 0;
  const roundUp = cfg.round_up !== false;
  if (mode === "steps") {
    const tiers = expressNormTiers(cfg.tiers);
    if (tiers.length) {
      for (const t of tiers) {
        if (weight <= t.max_kg + 1e-9) return Math.round((t.fee + labelFee) * 100) / 100;
      }
      const last = tiers[tiers.length - 1];
      const over = Math.max(0, weight - last.max_kg);
      if (over <= 1e-9) return Math.round((last.fee + labelFee) * 100) / 100;
      const units = roundUp ? Math.ceil(Math.round((over / step) * 1e9) / 1e9) : (over / step);
      return Math.round((last.fee + units * extra + labelFee) * 100) / 100;
    }
  }
  const fk = Number(cfg.first_kg) > 0 ? Number(cfg.first_kg) : 1;
  const firstFee = Number(cfg.first_kg_fee) || 0;
  const over = Math.max(0, weight - fk);
  if (over <= 1e-9) return Math.round((firstFee + labelFee) * 100) / 100;
  const units = roundUp ? Math.ceil(Math.round((over / step) * 1e9) / 1e9) : (over / step);
  return Math.round((firstFee + units * extra + labelFee) * 100) / 100;
}
function previewExpress() {
  const cfg = currentExprCfg();
  // 动态刷新标签文案，直观显示当前设置的首重与续重公斤数
  const fkTxt = fmtNum(cfg.first_kg);
  const stepTxt = fmtNum(cfg.extra_step_kg);
  if ($("expFirstFeeLabel")) $("expFirstFeeLabel").textContent = `${fkTxt}kg 以内（元）`;
  if ($("expExtraFeeLabel")) $("expExtraFeeLabel").textContent = `每超 ${stepTxt}kg 加收（元）`;
  if ($("expRoundStepLbl")) $("expRoundStepLbl").textContent = stepTxt;

  // 区域阶梯模式：试算条里选择目的区域
  const zoneWrap = $("expCalcZoneWrap");
  const zoneSel = $("expCalcZone");
  let calcZone = "";
  if (zoneWrap && zoneSel) {
    if (cfg.mode === "zone" && (cfg.zones || []).length) {
      const prev = zoneSel.value;
      zoneWrap.style.display = "inline-flex";
      zoneSel.innerHTML = cfg.zones.map((z) => `<option value="${esc(z.name)}">${esc(z.name)}</option>`).join("");
      if (prev && cfg.zones.some((z) => z.name === prev)) zoneSel.value = prev;
      calcZone = zoneSel.value || cfg.zones[0].name;
    } else {
      zoneWrap.style.display = "none";
    }
  }

  // 自定义试算（输入商品净重 → 自动 +0.1kg 箱重 → 算出毛重/体积重/计费重与运费）
  const calcOut = $("expCalcOut");
  if (calcOut && $("expCalcKg")) {
    const raw = ($("expCalcKg").value || "").trim();
    const net = parseFloat(raw);
    if (raw !== "" && isFinite(net) && net >= 0) {
      const gross = Math.round((net + 0.1) * 1000) / 1000;
      const l = parseFloat($("expCalcL")?.value);
      const wi = parseFloat($("expCalcW")?.value);
      const h = parseFloat($("expCalcH")?.value);
      const vol = (l > 0 && wi > 0 && h > 0) ? l * wi * h : 0;
      let charge = gross;
      let volTxt = "";
      if (vol > 0 && cfg.vol_divisor > 0) {
        const vw = Math.round((vol / cfg.vol_divisor) * 1000) / 1000;
        charge = Math.max(gross, vw);
        volTxt = `，体积重 ${fmtNum(vw)}kg`;
      }
      const zoneTxt = cfg.mode === "zone" && calcZone ? ` · 区域「${esc(calcZone)}」` : "";
      calcOut.innerHTML = `→ 计费重 <b>${fmtNum(charge)}kg</b>（毛重 ${fmtNum(gross)}kg${volTxt}）${zoneTxt}：<b>${fmtMoney(exprFee(cfg, gross, calcZone, vol))}</b>`;
    } else {
      calcOut.textContent = "";
    }
  }

  const el = $("expPreview");
  if (!el) return;
  const head = cfg.name ? `<div class="muted" style="width:100%;font-size:12px;">按「${esc(cfg.name)}」的规则：${esc(expressCarrierSummary(cfg))}</div>` : "";
  if (cfg.mode === "zone") {
    const zones = cfg.zones || [];
    if (!zones.length) {
      el.innerHTML = head + '<div class="muted" style="font-size:12px;">请先添加目的区域（或点上方「圆通价目表模板」一键填充）</div>';
      return;
    }
    const wSet = new Set([1, 2, 3, 5, 6, 10]);
    zones.forEach((z) => (z.tiers || []).forEach((t) => { if (t.max_kg <= 20) wSet.add(t.max_kg); }));
    const weights = [...wSet].filter((v) => v > 0).sort((a, b) => a - b).slice(0, 9);
    const rows = zones.map((z) => `<tr>
      <td><b>${esc(z.name)}</b><div class="muted" style="font-size:11px;">${esc((z.provinces || []).join("、"))}</div></td>
      ${weights.map((w) => `<td class="mono">${fmtMoney(exprFee(cfg, w, z.name))}</td>`).join("")}
    </tr>`).join("");
    el.innerHTML = head + `<div style="width:100%;overflow-x:auto;"><table class="expr-zone-preview"><thead><tr><th style="text-align:left;">目的区域</th>${weights.map((w) => `<th>${fmtNum(w)}kg</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>`;
    return;
  }
  const wSet = new Set([0.5, 1, 1.5, 2, 3, 5, 10]);
  if (cfg.mode === "tiered" && cfg.first_kg > 0) {
    wSet.add(cfg.first_kg);
    wSet.add(Math.round((cfg.first_kg + cfg.extra_step_kg) * 1000) / 1000);
  } else if (cfg.mode === "steps" && cfg.tiers.length) {
    cfg.tiers.forEach((t) => wSet.add(t.max_kg));
    const last = cfg.tiers[cfg.tiers.length - 1].max_kg;
    wSet.add(Math.round((last + cfg.extra_step_kg) * 1000) / 1000);
  }
  const weights = [...wSet].filter((v) => v > 0).sort((a, b) => a - b).slice(0, 8);
  el.innerHTML = head + weights.map((w) =>
    `<div class="expr-item"><span class="expr-w">毛重 ${fmtNum(w)}kg</span><span class="expr-fee">${fmtMoney(exprFee(cfg, w))}</span></div>`
  ).join("");
}
/** 已保存的快递公司列表（已存在的那家带上编辑区未保存的改动） */
function expressSavedDoc() {
  const cfg = currentExprCfg();
  const doc = EXPRESS_CFG || { default_carrier: "", carriers: [] };
  const list = (doc.carriers || []).map((c) => ({ ...c }));
  const i = cfg.id ? list.findIndex((c) => c.id === cfg.id) : -1;
  if (i >= 0) list[i] = { ...list[i], ...cfg };
  return { default_carrier: doc.default_carrier || (list[0] || {}).id || "", carriers: list };
}
/** 把编辑区的当前值并进快递公司列表，得到待提交的整份配置（新增时会生成 id） */
function expressDraftDoc() {
  const cfg = currentExprCfg();
  const doc = expressSavedDoc();
  if (cfg.id) return { doc, id: cfg.id };
  cfg.id = "c" + Date.now().toString(36);
  doc.carriers.push(cfg);
  if (!doc.default_carrier) doc.default_carrier = cfg.id;
  return { doc, id: cfg.id };
}
async function loadExpressPage() {
  try {
    const r = await api("/api/express/rule");
    EXPRESS_CFG = { default_carrier: r.default_carrier, carriers: r.carriers || [] };
    EXPRESS_CARRIER_LIST = EXPRESS_CFG.carriers;          // 出库单的快递费行共用这份缓存
    EXPRESS_CARRIER_DEFAULT = EXPRESS_CFG.default_carrier;
    const cur = EXPRESS_CFG.carriers.find((c) => c.id === EXPRESS_EDIT_ID)
      || EXPRESS_CFG.carriers.find((c) => c.id === EXPRESS_CFG.default_carrier)
      || EXPRESS_CFG.carriers[0] || null;
    fillExpressForm(cur);
    const defName = (EXPRESS_CFG.carriers.find((c) => c.id === EXPRESS_CFG.default_carrier) || {}).name || "—";
    $("expRateInfo").textContent = `共 ${EXPRESS_CFG.carriers.length} 家，默认：${defName}`;
  } catch (e) { toast("加载规则失败：" + e.message); }
}
async function saveExpressRule() {
  const cfg = currentExprCfg();
  if (!cfg.name) { toast("请填写快递公司名称"); return; }
  if (cfg.mode === "tiered") {
    const rawFk = parseFloat($("expFirstKg")?.value);
    const rawStep = parseFloat($("expStepKg")?.value);
    if (!(rawFk > 0) || !(rawStep > 0)) { toast("首重重量和续重步长必须大于 0"); return; }
    if ([cfg.first_kg_fee, cfg.per_extra_kg].some((v) => isNaN(v) || v < 0)) { toast("请填写正确的费用（≥0）"); return; }
  } else if (cfg.mode === "steps") {
    const rawTiers = collectExpressTiers(true);
    if (!rawTiers.length) { toast("分段阶梯模式至少需要添加一个重量段"); return; }
    if (rawTiers.some((t) => !(t.max_kg > 0) || isNaN(t.fee) || t.fee < 0)) {
      toast("请检查每个重量段：重量需大于 0，运费需 ≥ 0"); return;
    }
    const rawStep = parseFloat($("expStepKg")?.value);
    if (!(rawStep > 0)) { toast("续重步长必须大于 0"); return; }
    if (isNaN(cfg.per_extra_kg) || cfg.per_extra_kg < 0) { toast("续重加收费用需 ≥ 0"); return; }
  } else if (cfg.mode === "zone") {
    const zones = collectExpressZones(true);
    if (!zones.length) { toast("区域阶梯模式至少需要配置一个目的区域"); return; }
    const names = new Set();
    for (const z of zones) {
      if (!z.name) { toast("区域名称不能为空"); return; }
      if (names.has(z.name)) { toast(`区域名称「${z.name}」重复`); return; }
      names.add(z.name);
      if (z.tiers.some((t) => !(t.max_kg > 0) || isNaN(t.fee) || t.fee < 0)) {
        toast(`区域「${z.name}」的重量段请填写完整（重量需 >0、费用需 ≥0）`); return;
      }
      if (!(z.over_price >= 0) || isNaN(z.over_price)) { toast(`区域「${z.name}」的超重单价需 ≥ 0`); return; }
      if (z.over_mode === "step" && !(z.over_step_kg > 0)) { toast(`区域「${z.name}」的续重步长需 > 0`); return; }
      if (!z.tiers.length && !(z.over_price > 0)) { toast(`区域「${z.name}」没有重量段时必须填写大于 0 的超重单价`); return; }
    }
  } else if (isNaN(cfg.rate_per_kg) || cfg.rate_per_kg < 0) {
    toast("请填写正确的每 kg 单价（≥0）"); return;
  }
  const { doc, id } = expressDraftDoc();
  return ActionGuard.run("saveExpressRule", async () => {
    try {
      const saved = await api("/api/express/rule", "PUT", doc);
      EXPRESS_CFG = { default_carrier: saved.default_carrier, carriers: saved.carriers || [] };
      EXPRESS_CARRIER_LIST = EXPRESS_CFG.carriers;
      EXPRESS_CARRIER_DEFAULT = EXPRESS_CFG.default_carrier;
      fillExpressForm(EXPRESS_CFG.carriers.find((c) => c.id === id) || EXPRESS_CFG.carriers[0] || null);
      $("expRateInfo").textContent = "已保存，实时生效";
      toast("快递费规则已保存");
    } catch (e) { toast("保存失败：" + e.message); }
  });
}
function expressAddCarrier() {
  const names = (EXPRESS_CFG?.carriers || []).map((c) => c.name);
  fillExpressForm(null);
  $("expName").value = "";
  $("expName").placeholder = `如 ${["京东快递", "中通", "顺丰", "圆通"].find((n) => !names.includes(n)) || "快递公司"}`;
  $("expName").focus();
  toast("填好名称与计费规则后点「保存规则」");
}
function expressEditCarrier(id) {
  if (id === EXPRESS_EDIT_ID) return;
  const c = (EXPRESS_CFG?.carriers || []).find((x) => x.id === id);
  if (c) fillExpressForm(c);
}
async function expressSetDefault(id) {
  const target = id || EXPRESS_EDIT_ID;
  if (!target) { toast("请先保存这家新快递公司，再设为默认"); return; }
  const doc = expressSavedDoc();
  doc.default_carrier = target;
  return ActionGuard.run(`expressDef:${target}`, async () => {
    try {
      const saved = await api("/api/express/rule", "PUT", doc);
      EXPRESS_CFG = { default_carrier: saved.default_carrier, carriers: saved.carriers || [] };
      const cur = EXPRESS_CFG.carriers.find((c) => c.id === EXPRESS_EDIT_ID)
        || EXPRESS_CFG.carriers.find((c) => c.id === saved.default_carrier)
        || EXPRESS_CFG.carriers[0] || null;
      fillExpressForm(cur);
      $("expRateInfo").textContent = `已设默认快递：${(EXPRESS_CFG.carriers.find((c) => c.id === saved.default_carrier) || {}).name || ""}`;
      toast("已设为默认快递（出库默认按它计费）");
      loadExpressCarrierList();
    } catch (e) { toast("设置失败：" + e.message); }
  });
}
async function expressDeleteCarrier(id) {
  const target = id || EXPRESS_EDIT_ID;
  const list = (EXPRESS_CFG?.carriers || []);
  const c = list.find((x) => x.id === target);
  if (!c) { toast("先选中一家快递公司"); return; }
  if (list.length <= 1) { toast("至少要保留一家快递公司"); return; }
  if (!(await uiConfirm(`确认删除「${c.name}」的计费规则？已出库单的成本不受影响。`))) return;
  const doc = { default_carrier: EXPRESS_CFG.default_carrier, carriers: list.filter((x) => x.id !== target) };
  return ActionGuard.run(`expressDel:${target}`, async () => {
    try {
      const saved = await api("/api/express/rule", "PUT", doc);
      EXPRESS_CFG = { default_carrier: saved.default_carrier, carriers: saved.carriers || [] };
      fillExpressForm(EXPRESS_CFG.carriers.find((x) => x.id === saved.default_carrier) || EXPRESS_CFG.carriers[0] || null);
      toast("已删除该快递公司");
      loadExpressCarrierList();
    } catch (e) { toast("删除失败：" + e.message); }
  });
}
/* 出库单：缓存快递公司规则（「关联结算」里的快递费行用它选公司/重算） */
async function loadExpressCarrierList() {
  try {
    const r = await api("/api/express/rule");
    EXPRESS_CARRIER_LIST = r.carriers || [];
    EXPRESS_CARRIER_DEFAULT = r.default_carrier || (EXPRESS_CARRIER_LIST[0] || {}).id || "";
  } catch (e) {
    EXPRESS_CARRIER_LIST = [];
    EXPRESS_CARRIER_DEFAULT = "";
  }
  return EXPRESS_CARRIER_LIST;
}
/* =============== 扣点设置 =============== */
async function loadDeductionPage() {
  try {
    if (!PRODUCTS.length) PRODUCTS = await api("/api/products");
    const [list, shops] = await Promise.all([
      api("/api/deductions"),
      api("/api/deductions/shops"),
    ]);
    window.__DEDUC_LIST__ = list;
    renderDeducTable(list);
    renderShopDeducTable(shops.rules || []);
    const wh = list.find((d) => d.category === "入仓品");
    const whInp = $("whDeducPercent");
    if (whInp) whInp.value = wh ? wh.percent : 0;
  } catch (e) { toast("加载扣点失败：" + e.message); }
}
async function whDeducSave() {
  const pct = parseFloat($("whDeducPercent").value);
  if (isNaN(pct) || pct < 0 || pct >= 100) { toast("入仓品扣点需在 0 ~ 100 之间"); return; }
  return ActionGuard.run("whDeducSave", async () => {
    try {
      await api("/api/deductions", "POST", { category: "入仓品", percent: pct, remark: "入仓品采购价（收入）扣点" });
      toast("入仓品扣点已保存（实时生效）");
      WIN_DEDUCT = pct;
      loadDeductionPage();
    } catch (e) { toast("保存失败：" + e.message); }
  });
}
function deducCategories() {
  return [...new Set((PRODUCTS || []).map((p) => p.category).filter(Boolean))].sort();
}
function renderDeducTable(list) {
  const t = $("deducTable");
  if (!t) return;
  const rows = (list || []).filter((d) => d.category !== "入仓品");
  t.innerHTML = `<thead><tr>
    <th>商品类别</th><th class="num">扣点 %</th><th>备注</th><th>操作</th>
  </tr></thead><tbody>` +
    (rows.length ? rows.map((d) => `<tr>
      <td>${esc(d.category)}</td>
      <td class="num"><span class="badge" style="background:var(--primary,#2563eb);color:#fff;">${Number(d.percent).toFixed(2)}%</span></td>
      <td class="muted">${esc(d.remark || "")}</td>
      <td class="line-actions">
        <button class="btn sm secondary" onclick="deducEdit(${d.id})">编辑</button>
        <button class="btn sm danger" onclick="deducDelete(${d.id}, '${esc(d.category)}')">删除</button>
      </td></tr>`).join("")
      : `<tr><td colspan="4" class="empty">暂无扣点规则，点击「新增扣点」配置（如 蔬菜 7%）</td></tr>`) +
    `</tbody>`;
}
function renderShopDeducTable(rules) {
  const t = $("shopDeducTable");
  if (!t) return;
  window.__SHOP_DEDUC__ = rules || [];
  t.innerHTML = `<thead><tr>
    <th>店铺名称</th><th>扣点规则</th><th>操作</th>
  </tr></thead><tbody>` +
    (rules.length ? rules.map((r) => {
      const badge = (v) => `<span class="badge" style="background:var(--ok,#16a34a);color:#fff;">${Number(v).toFixed(2)}%</span>`;
      const desc = r.percent != null
        ? `固定扣 ${badge(r.percent)}`
        : `按扣减库存分类 ${Object.entries(r.categories || {}).map(([k, v]) => `${esc(k)} ${badge(v)}`).join("、")}`;
      return `<tr>
        <td>${esc(r.shop)}</td>
        <td>${desc}<div class="muted" style="font-size:12px;margin-top:4px;">聚水潭订单导入时按「店铺名称」从「卖家实收」中扣除</div></td>
        <td class="line-actions">
          <button class="btn sm secondary" onclick="shopDeducEdit('${esc(r.shop)}')">编辑</button>
          <button class="btn sm danger" onclick="shopDeducDelete('${esc(r.shop)}')">删除</button>
        </td>
      </tr>`;
    }).join("") : `<tr><td colspan="3" class="empty">未配置店铺扣点规则</td></tr>`) +
    `</tbody>`;
}
function deducFormHtml(d) {
  d = d || {};
  return `<h3>${d.id ? "编辑扣点" : "新增扣点"} <button class="close" onclick="closeModal()">✕</button></h3>
    <div class="field"><label>商品类别</label>
      <input id="deducCat" list="deducCatList" value="${esc(d.category || "")}" placeholder="如 蔬菜 / 干货" />
      <datalist id="deducCatList">${deducCategories().map((c) => `<option value="${esc(c)}"></option>`).join("")}</datalist>
    </div>
    <div class="field"><label>扣点百分比（0 ~ 99.99）</label>
      <input id="deducPercent" type="number" min="0" max="99.99" step="0.01" value="${d.percent != null ? d.percent : ""}" />
      <div class="field-hint">入库单价 = 进货单价 × (1 − 扣点%)，如 7% → 3.5 元按 3.255 元入库</div>
    </div>
    <div class="field"><label>备注</label><input id="deducRemark" value="${esc(d.remark || "")}" placeholder="可选" /></div>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn green" onclick="deducSave(${d.id || 0})">保存</button>
    </div>`;
}
function deducAdd() { openModal(deducFormHtml()); }
function deducEdit(id) {
  const d = (window.__DEDUC_LIST__ || []).find((x) => x.id === id);
  openModal(deducFormHtml(d));
}
async function deducSave(id) {
  const category = ($("deducCat").value || "").trim();
  const percent = parseFloat($("deducPercent").value);
  if (!category) { toast("请填写商品类别"); return; }
  if (isNaN(percent) || percent < 0 || percent >= 100) { toast("扣点百分比需在 0 ~ 100 之间"); return; }
  return ActionGuard.run(`deducSave:${id || 0}`, async () => {
    try {
      await api("/api/deductions", "POST", { category, percent, remark: $("deducRemark").value || "" });
      toast("已保存扣点规则"); closeModal(); loadDeductionPage();
    } catch (e) { toast("保存失败：" + e.message); }
  });
}
async function deducDelete(id, category) {
  if (!(await uiConfirm(`确认删除「${category}」的扣点规则？删除后该类别入库将不再折算。`))) return;
  return ActionGuard.run(`deducDel:${id}`, async () => {
    try {
      await api("/api/deductions/" + id, "DELETE");
      toast("已删除"); loadDeductionPage();
    } catch (e) { toast("删除失败：" + e.message); }
  });
}
/* ---------- 店铺扣点：新增/编辑/删除（写入 deduction_config.json，实时生效） ---------- */
function shopDeducShopList() {
  return [...new Set((window.__SHOP_DEDUC__ || []).map((r) => r.shop))].sort();
}
function shopCatRowHtml(k, v) {
  return `<div class="shop-cat-row">
      <input class="sdc-cat" list="deducCatList" value="${esc(k || "")}" placeholder="分类，如 蔬菜" style="flex:1;" />
      <input class="sdc-pct" type="number" min="0" step="0.01" value="${v != null ? v : ""}" placeholder="%" style="width:90px;" />
      <button class="btn danger sm" onclick="this.closest('.shop-cat-row').remove()">删</button>
    </div>`;
}
function shopCatAddRow() {
  const box = $("shopDeducRows"); if (!box) return;
  box.insertAdjacentHTML("beforeend", shopCatRowHtml("", ""));
}
function shopDeducTypeChanged() {
  const fixed = $("shopDeducType").value === "fixed";
  $("shopDeducFixed").style.display = fixed ? "" : "none";
  $("shopDeducCatBox").style.display = fixed ? "none" : "";
}
function shopDeducFormHtml(r) {
  r = r || {};
  const fixed = r.percent != null;
  const shops = shopDeducShopList().map((s) => `<option value="${esc(s)}"></option>`).join("");
  return `<h3>${r.shop ? "编辑店铺扣点" : "新增店铺扣点"} <button class="close" onclick="closeModal()">✕</button></h3>
    <div class="field"><label>店铺名称</label>
      <input id="shopDeducShop" list="shopDeducList" value="${esc(r.shop || "")}" placeholder="如：梓云茶蔬菜源头直发京东自营专区" />
      <datalist id="shopDeducList">${shops}</datalist>
      <div class="field-hint">聚水潭出库单按「店铺名称」自动扣减订单收入</div>
    </div>
    <div class="field"><label>规则类型</label>
      <select id="shopDeducType" onchange="shopDeducTypeChanged()">
        <option value="fixed" ${fixed ? "selected" : ""}>固定扣点（该店所有商品统一扣 %）</option>
        <option value="category" ${!fixed ? "selected" : ""}>按扣减库存分类扣点</option>
      </select>
    </div>
    <div id="shopDeducFixed"><div class="field"><label>固定扣点 %（0 ~ 99.99）</label><input id="shopDeducPercent" type="number" min="0" step="0.01" value="${fixed ? r.percent : ""}" /></div></div>
    <div id="shopDeducCatBox" style="display:${fixed ? "none" : ""};">
      <label style="font-size:13px;color:var(--text-secondary);">按分类扣点</label>
      <div id="shopDeducRows" style="display:flex;flex-direction:column;gap:8px;">${Object.entries(r.categories || {}).map(([k, v]) => shopCatRowHtml(k, v)).join("")}</div>
      <button class="btn sm secondary" onclick="shopCatAddRow()" style="margin-top:8px;">＋ 加一行分类</button>
    </div>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn green" onclick="shopDeducSave()">保存</button>
    </div>`;
}
function shopDeducAdd() { openModal(shopDeducFormHtml()); }
function shopDeducEdit(shop) {
  const r = (window.__SHOP_DEDUC__ || []).find((x) => (x.shop || "").trim() === (shop || "").trim());
  openModal(shopDeducFormHtml(r || { shop }));
}
async function shopDeducSave() {
  const shop = ($("shopDeducShop").value || "").trim();
  if (!shop) { toast("请填写店铺名称"); return; }
  const payload = { shop };
  if ($("shopDeducType").value === "fixed") {
    const pct = parseFloat($("shopDeducPercent").value);
    if (isNaN(pct) || pct < 0 || pct >= 100) { toast("固定扣点需在 0 ~ 100 之间（不含 100）"); return; }
    payload.percent = pct;
  } else {
    const cats = {};
    document.querySelectorAll("#shopDeducRows .shop-cat-row").forEach((row) => {
      const k = row.querySelector(".sdc-cat").value.trim();
      const v = parseFloat(row.querySelector(".sdc-pct").value);
      if (k && !isNaN(v) && v > 0) cats[k] = v;
    });
    if (!Object.keys(cats).length) { toast("请至少填写一个分类扣点"); return; }
    payload.categories = cats;
  }
  return ActionGuard.run("shopDeducSave", async () => {
    try {
      await api("/api/deductions/shops", "POST", payload);
      toast("店铺扣点已保存（实时生效）"); closeModal(); loadDeductionPage();
    } catch (e) { toast("保存失败：" + e.message); }
  });
}
async function shopDeducDelete(shop) {
  if (!(await uiConfirm(`确认删除店铺「${shop}」的扣点规则？删除后该店订单不再折算。`))) return;
  return ActionGuard.run(`shopDeducDel:${shop}`, async () => {
    try {
      await api("/api/deductions/shops/" + encodeURIComponent(shop), "DELETE");
      toast("已删除"); loadDeductionPage();
    } catch (e) { toast("删除失败：" + e.message); }
  });
}
document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => {
  if (b.dataset.action === "warehouses") { openWarehouseModal(); return; }
  if (b.dataset.page === "products") {
    prodForceCat = b.dataset.cat || "";
    prodForceType = b.dataset.type || "";
  }
  if (b.dataset.page) goPage(b.dataset.page);
}));

/* =============== 分仓切换 =============== */
async function openWarehouseModal() {
  openModal(`
    <h3>切换分仓 <button class="close" onclick="closeModal()">✕</button></h3>
    <div id="whErr" class="alert err" style="display:none;"></div>
    <div id="whList"></div>
    <hr />
    <div class="field"><label>新建分仓名称</label>
      <input id="whName" placeholder="如：昆明仓" onkeydown="if(event.key==='Enter')createWarehouse()" /></div>
    <div class="toolbar"><div class="grow"></div>
      <button class="btn green" onclick="createWarehouse()">＋ 新建并切换</button></div>`);
  loadWarehouses();
}
async function loadWarehouses() {
  try {
    const r = await api("/api/warehouses");
    const list = r.warehouses || [];
    $("whList").innerHTML = (list.length ? list.map((w) => `
      <div style="display:flex;align-items:center;gap:8px;padding:8px 0;border-bottom:1px solid var(--line,#eee);">
        <b>${esc(w.name)}</b><span class="muted" style="font-size:12px;">${esc(w.key)}</span>
        <div class="grow"></div>
        ${w.is_current ? '<span class="badge" style="background:var(--primary,#2563eb);color:#fff;">当前</span>'
          : `<button class="btn sm" onclick="switchWarehouse('${esc(w.key)}','${esc(w.name)}')">切换</button>`}
      </div>`).join("") : '<div class="empty">暂无分仓</div>');
  } catch (e) { whErr(e.message); }
}
async function switchWarehouse(key, name) {
  const label = `「${name || key}」`;
  if (!(await uiConfirm(`切换到${label}？仅你的登录会切到该分仓，其他在线用户不受影响，也无需重新登录。`))) return;
  return ActionGuard.run(`switchWh:${key}`, async () => {
    try {
      const r = await api("/api/warehouses/switch", "POST", { key });
      toast(`已切换到 ${(r && r.warehouse && r.warehouse.name) || label}`);
      setTimeout(() => location.reload(), 400);
    } catch (e) { whErr(e.message); }
  });
}
async function createWarehouse() {
  const name = ($("whName").value || "").trim();
  if (!name) { whErr("请输入分仓名称"); return; }
  if (!(await uiConfirm(`新建「${name}」并把你的登录切过去？无需重新登录，也不影响其他在线用户。`))) return;
  return ActionGuard.run("createWh", async () => {
    try {
      await api("/api/warehouses", "POST", { name });
      toast(`已创建并切换到 ${name}`);
      setTimeout(() => location.reload(), 400);
    } catch (e) { whErr(e.message); }
  });
}
function whErr(msg) { const el = $("whErr"); if (!el) return; el.textContent = msg; el.style.display = "block"; }

/* 页面内分段切换 */
function switchSeg(segId, btn) {
  const seg = $(segId);
  seg.querySelectorAll(".seg-item").forEach((x) => x.classList.remove("active"));
  btn.classList.add("active");
  const panel = btn.dataset.panel;
  const pageId = seg.closest(".page").id;
  document.querySelectorAll(`#${pageId} > div`).forEach((el) => {
    if (el.classList.contains("seg")) return;
    el.style.display = el.id === panel ? "" : "none";
  });
  if (panel === "stock-adjustments") loadAdjustments();
  if (panel === "stock-movements") loadMovements();
  if (panel === "stock-workload") loadWorkload();
}

/* ---------- 认证（私钥登录） ---------- */
function showLogin() {
  $("loginMask").classList.remove("hidden");
  $("loginUser").focus();
}
function hideLogin() { $("loginMask").classList.add("hidden"); }
function setUser(u) {
  CURRENT_USER = u;
  const disp = u.name || u.username;
  $("userName").textContent = disp;
  $("userRole").textContent = u.role === "admin" ? "管理员" : "业务员";
  // 中文姓名取末字才是姓氏（「小王」→「王」）；字母账号沿用首字母惯例。
  const t = disp.trim();
  $("userAvatar").textContent = !t
    ? "管"
    : /^[A-Za-z]/.test(t)
      ? t.charAt(0).toUpperCase()
      : t.slice(-1);
  const wt = $("warehouseTag");
  if (wt) wt.textContent = u.warehouse ? u.warehouse.name : "选择分仓";
  // 操作员 = 当前登录账号：始终回填并锁定只读（服务端同样以登录账号为准，不信前端值）
  ["inOperator", "outOperator", "adjOperator", "fOperator", "finOperator"].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.value = disp;
    el.readOnly = true;
    el.title = "默认当前登录账号，不可修改";
  });
  // 入库页每一行（可多行）的操作员同样回填并锁定
  document.querySelectorAll(".in-operator").forEach((el) => {
    el.value = disp;
    el.readOnly = true;
    el.title = "默认当前登录账号，不可修改";
  });
}
/** 当前登录账号显示名（弹层里新建的操作员输入框用） */
function operatorName() {
  return (CURRENT_USER && (CURRENT_USER.name || CURRENT_USER.username)) || "";
}
function onKeyFileChange(inputId, nameId) {
  const f = $(inputId).files[0];
  $(nameId).value = f ? f.name : "";
}
function readFileText(file) {
  return new Promise((resolve, reject) => {
    const fr = new FileReader();
    fr.onload = () => resolve(fr.result);
    fr.onerror = () => reject(new Error("读取文件失败"));
    fr.readAsText(file);
  });
}
async function doLogin() {
  const username = $("loginUser").value.trim();
  const f = $("loginKeyFile").files[0];
  if (!username) { showLoginErr("请输入用户名"); return; }
  if (!f) { showLoginErr("请选择私钥文件"); return; }
  let private_key;
  try { private_key = await readFileText(f); }
  catch (e) { showLoginErr("读取私钥文件失败：" + e.message); return; }
  try {
    const r = await fetch(routePath("/api/auth/login"), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, private_key }),
    });
    if (!r.ok) {
      let msg = r.status === 400 ? "私钥文件无法解析，请确认为 Ed25519 私钥" : "用户名或私钥不匹配";
      try { const j = await r.json(); if (j.detail) msg = j.detail; } catch (e) {}
      showLoginErr(msg);
      return;
    }
    const j = await r.json();
    setUser(j.user);
    hideLogin();
    toast("欢迎，" + (j.user.name || j.user.username));
    location.reload(); // 重新初始化所有页面数据
  } catch (e) { showLoginErr("登录失败：" + e.message); }
}
function showLoginErr(msg) {
  const el = $("loginErr");
  el.textContent = msg;
  el.style.display = "block";
}
$("logoutBtn").addEventListener("click", async () => {
  try { await fetch(routePath("/api/auth/logout"), { method: "POST" }); } catch (e) {}
  CURRENT_USER = null;
  // 待办按分仓隔离：退出后不留上一个分仓的待办与角标（数据仍在各自分仓的存储里，下次登录照旧）
  AI_QUEUE = [];
  AI_QUEUE_FILES.clear();
  AI_QUEUE_CURRENT = null;
  AI_CONFIRM = null;
  JST_PENDING_N = 0;   // 聚水潭待办计数也归零，避免侧边栏角标残留上一个分仓的数字
  POP_PENDING_N = 0;
  POP_PENDING_LIST = [];
  EVA_TASKS = [];
  try { refreshEvaBadge(); renderEva(); } catch (e) {}
  showLogin();
});

/* ---------- 弹窗 ---------- */
function openModal(html) {
  $("modalBox").innerHTML = html;
  $("modalMask").classList.add("show");
  bindSearchable($("modalBox"));
}
function closeModal() {
  // 关掉 AI 确认框前先把改过的明细自动暂存回待办（localStorage 持久化），
  // 避免误点 ✕ / 点遮罩 / 中途离开就把辛苦改的行全丢了（已提交的任务不动）
  try {
    if (AI_CONFIRM && $("aiLines")) { aiSaveDraft(true); AI_CONFIRM = null; }
  } catch (e) { /* 暂存失败不影响关闭 */ }
  $("modalMask").classList.remove("show");
  $("modalBox").classList.remove("wide", "ai-table-wide");
  hideScomboLists();         // 浮层挂在 body 上，弹窗关了得手动收，否则会留在页面上
  AI_QUEUE_CURRENT = null;   // 关掉确认框就不再认为"正在提交某条待办"
}
// 双击弹窗外部遮罩才关闭（避免单击误触丢失正在填写的表单）
$("modalMask").addEventListener("dblclick", (e) => { if (e.target.id === "modalMask") closeModal(); });

/* ---------- 付款状态（已付款 / 待付款，默认已付款）---------- */
/** 一组单选：用于弹窗表单（入库/入仓/出库/其他收支/手动记账统一用它） */
function payRadios(name, current, hint) {
  const cur = current === "unpaid" ? "unpaid" : "paid";
  return `<div class="pay-radios">` + [["paid", "已付款"], ["unpaid", "待付款"]].map(([v, label]) =>
    `<label class="pay-radio${cur === v ? " on" : ""}"><input type="radio" name="${name}" value="${v}"${cur === v ? " checked" : ""} onchange="payRadioSync(this)" /> ${label}</label>`
  ).join("") + `</div>` + (hint ? `<div class="field-hint">${hint}</div>` : "");
}
function payRadioSync(el) {
  const box = el.closest(".pay-radios");
  if (box) box.querySelectorAll(".pay-radio").forEach((l) => l.classList.toggle("on", l.querySelector("input").checked));
}
/** 读当前选中的付款状态（默认已付款） */
function payOf(name) {
  const el = document.querySelector(`input[name="${name}"]:checked`);
  return el ? el.value : "paid";
}
/** 回填付款状态（编辑时） */
function setPay(name, value) {
  const v = ["paid", "unpaid", "partial"].includes(value) ? value : "paid";
  document.querySelectorAll(`input[name="${name}"]`).forEach((b) => {
    b.checked = b.value === v;
    if (b.checked) payRadioSync(b);
  });
}
/** 待付款标记（列表里提示该笔还没结清） */
function payTag(status) {
  const s = status || "paid";
  if (s === "partial") return '<span class="pay-tag part">部分付款</span>';
  return s === "unpaid" ? '<span class="pay-tag">待付款</span>' : "";
}

/* ---------- 部分付款（入库单专用）：已付 / 未付 / 比例 三个输入联动 ---------- */
function round2(v) { return Math.round((+v || 0) * 100) / 100; }

/** 只写数值有变化的输入框（避免打断用户正在输入的光标） */
function setNum(el, v) {
  if (!el) return;
  const nv = round2(v);
  const cur = parseFloat(el.value);
  if (!(Math.abs(cur - nv) < 0.005)) el.value = nv ? String(nv) : "";
}

/** 入库单「付款状态」单选：比其它单据多一个「部分付款」，选中后展开金额/比例输入 */
function inboundPayRadios(name, current, paidAmount = 0, hint = "", dueFixed = null) {
  const cur = ["paid", "unpaid", "partial"].includes(current) ? current : "paid";
  const radios = [["paid", "已付款"], ["partial", "部分付款"], ["unpaid", "待付款"]].map(([v, label]) =>
    `<label class="pay-radio${cur === v ? " on" : ""}"><input type="radio" name="${name}" value="${v}"${cur === v ? " checked" : ""} onchange="payRadioSync(this); inPayToggle(this)" /> ${label}</label>`
  ).join("");
  const shown = cur === "partial";
  return `<div class="pay-radios">${radios}</div>
    <div class="pay-part"${dueFixed !== null ? ` data-due="${round2(dueFixed)}"` : ""}${shown ? "" : ' style="display:none;"'}>
      <div class="pay-part-row">
        <label>已付</label>
        <input class="pp-paid" type="number" min="0" step="any" placeholder="0.00" value="${cur === "partial" && paidAmount > 0 ? round2(paidAmount) : ""}" oninput="partialPayInput(this,'paid')" />
        <span class="pp-unit">元</span>
        <label>比例</label>
        <input class="pp-ratio" type="number" min="0" max="100" step="any" placeholder="%" oninput="partialPayInput(this,'ratio')" />
        <span class="pp-unit">%</span>
        <label>未付</label>
        <input class="pp-unpaid" type="number" min="0" step="any" placeholder="0.00" oninput="partialPayInput(this,'unpaid')" />
        <span class="pp-unit">元</span>
      </div>
      <div class="field-hint pp-hint"></div>
    </div>` + (hint ? `<div class="field-hint">${hint}</div>` : "");
}

/** 选中 / 离开「部分付款」：展开那块输入，并按当前应付合计补上默认值 */
function inPayToggle(el) {
  const field = el.closest(".field");
  if (!field) return;
  const box = field.querySelector(".pay-part");
  if (!box) return;
  const on = el.value === "partial";
  box.style.display = on ? "" : "none";
  if (on) applyPartialPay(box);
  // 入库行换了付款状态 → 本单小计与底部合计的口径（实付/应付/未付）跟着重算
  if (box.closest(".in-block")) calcInboundBlock(el);
}

/** 部分付款的应付合计：弹窗里用固定 data-due；入库行按 货款 + 调整 + 运费 + 装卸 + 手续费 实时算 */
function partialDueOf(box) {
  const fixed = box.dataset.due;
  if (fixed !== undefined && fixed !== "") return round2(parseFloat(fixed) || 0);
  const b = box.closest(".in-block");
  return b ? payDueOf(b) : 0;
}

/** 按「已付金额」重算比例/未付并刷新提示（已付是唯一真相，另两个只是快捷输入） */
function applyPartialPay(box, paidInput) {
  if (!box) return;
  const due = partialDueOf(box);
  const paidEl = box.querySelector(".pp-paid");
  const ratioEl = box.querySelector(".pp-ratio");
  const unpaidEl = box.querySelector(".pp-unpaid");
  let paid = paidInput === undefined ? parseFloat((paidEl || {}).value) : paidInput;
  if (!(paid >= 0)) paid = 0;
  paid = Math.min(round2(paid), due);
  const unpaid = round2(due - paid);
  setNum(paidEl, paid);
  setNum(ratioEl, due > 0 ? round2(paid / due * 100) : 0);
  setNum(unpaidEl, unpaid);
  const hint = box.querySelector(".pp-hint");
  if (hint) hint.innerHTML = `应付合计 <b>${fmtMoney(due)}</b>（货款 + 调整 + 运费/装卸/手续费）：`
    + `已付 <b>${fmtMoney(paid)}</b>，未付 <b>${fmtMoney(unpaid)}</b>`
    + (paid > 0 && unpaid > 0 ? "" : "（已付填 0 按「待付款」记，填满应付按「已付款」记）");
}

/** 三个输入互相带动：改哪个都换算成「已付金额」再同步另外两个 */
function partialPayInput(el, kind) {
  const box = el.closest(".pay-part");
  if (!box) return;
  const due = partialDueOf(box);
  const val = parseFloat(el.value) || 0;
  let paid = val;
  if (kind === "ratio") paid = round2(due * Math.min(Math.max(val, 0), 100) / 100);
  else if (kind === "unpaid") paid = round2(due - val);
  applyPartialPay(box, paid);
  // 已付金额变了 → 本单小计与底部合计跟着改（不重算这块面板，避免打断输入）
  const blk = box.closest(".in-block");
  if (blk) { renderInboundSum(blk); updateInboundTotal(); }
}

/** 应付合计变了（改数量/单价/调整/运费装卸）：已付金额不动，比例与未付跟着重算 */
function syncPartialPay(block) {
  const box = block ? block.querySelector(".pay-part") : null;
  if (!box || box.style.display === "none") return;
  applyPartialPay(box);
}

/** 入库行应付合计 = 货款 + 金额调整 + 运费 + 装卸 + 手续费（与后端「实付」口径一致） */
function payDueOf(block) {
  const v = (sel) => parseFloat((block.querySelector(sel) || {}).value) || 0;
  return round2(v(".in-qty") * v(".in-price") + v(".in-adjust") + v(".in-freight") + v(".in-handling") + v(".in-fee"));
}

