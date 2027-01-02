/* ==================== 管理账中心（轻量管理账 + AI 随手记 + 利润表 + 快递回冲 + 盘点结转 + 本地广告） ==================== */
let LG_META = null;
let LG_PRODUCTS = null; // 跨分仓可同步成本的商品列表缓存
let LG_TAB = "ai"; // ai | overview | profit | entries | reconcile | ads | otherexp
let LG_PROFIT_MODE = "decoupled"; // decoupled | reconciled
let LG_PROFIT_SEQ = 0;
let LG_OV_SEQ = 0;
let LG_AGING_SEQ = 0;
let LG_ENTRY_SEQ = 0;
let LG_EXP_SEQ = 0;
let LG_AD_SEQ = 0;
let LG_OV_DATA = null;
let LG_HEALTH_OPEN = false;
let LG_AGING_DIR = "payable"; // payable | receivable
let LG_AGING_DATA = null;
let LG_AGING_EXPANDED = new Set();
let LG_AI_DRAFT = null;
let LG_AI_ATTACHMENT = "";
let LG_AI_PASTED_FILE = null;
let LG_ENTRY_ALL_MONTH = false;
let LG_ENTRY_CACHE = {};
let LG_ENTRY_DEBOUNCE = null;
let LG_EXP_FILES = [];
let LG_EXP_DATA = null;
let LG_EXP_WH_FILTER = "";
let LG_EXP_KW = "";
let LG_EXP_SORT = "abs_diff";
let LG_AD_DATA = null;
let LG_AD_CH_FILTER = "";
let LG_EVENTS_BOUND = false;
let LG_MODAL_EDIT_META = { attachments: [], source: "manual" };

const LG_NATURE_UI = {
  goods_purchase: { text: "货款/包材/代发实付", cls: "lg-b-goods",   impact: "直接扣减财务净利 · 解耦库存" },
  period_expense: { text: "当期期间费用",       cls: "lg-b-period",  impact: "直接计入当月费用" },
  amortize:       { text: "跨期待摊费用",       cls: "lg-b-amort",   impact: "按起止月自动均摊" },
  asset_transfer: { text: "押金/预付/划转",     cls: "lg-b-asset",   impact: "资产项 · 不扣减利润" },
  labor_settle:   { text: "实发工资/人工",      cls: "lg-b-labor",   impact: "实发全额进财务净利" },
  express_settle: { text: "物流/快递实付",      cls: "lg-b-express", impact: "无京东账单时进财务净利" },
  defect_recovery:{ text: "残次品/其他收入",    cls: "lg-b-defect",  impact: "免填重量 · 直接增加财务净利" },
};

const LG_LOGISTICS_SRC_UI = {
  express_bill:    { text: "京东月结账单",     cls: "lg-b-ok" },
  express_bill_wh: { text: "京东账单(本仓)",   cls: "lg-b-ok" },
  ledger_settle:   { text: "台账快递实付",     cls: "lg-b-express" },
  mixed:           { text: "账单+台账混合",    cls: "lg-b-hq" },
  unsettled:       { text: "待导入/录入",      cls: "lg-b-warn" },
};

const LG_CONF_UI = {
  green:  { text: "可直接确认", cls: "lg-b-ok",   cardCls: "" },
  yellow: { text: "建议核对",   cls: "lg-b-warn", cardCls: "conf-yellow" },
  red:    { text: "需修正",     cls: "lg-b-err",  cardCls: "conf-red" },
};

const LG_SOURCE_LABEL = {
  ai_chat: "AI 随手记",
  wechat: "微信待办",
  migrated: "历史迁移",
  auto_sync: "业务单据同步",
  manual: "手工录入",
};

const LG_CHANNEL_UI = {
  jzt:     { text: "京准通",   cls: "lg-b-hq",     color: "#2563eb" },
  cps:     { text: "团长CPS",  cls: "lg-b-amort",  color: "#d97706" },
  offline: { text: "线下推广", cls: "lg-b-defect", color: "#059669" },
  other:   { text: "其他投放", cls: "lg-b-muted",  color: "#64748b" },
};

const LG_MATCH_LABEL = {
  waybill: "运单匹配",
  return_waybill: "退回单匹配",
  purchase_no: "采购单匹配",
  sku: "SKU 匹配",
  unmatched: "未匹配(总部)",
};

function lgMoney(v) {
  const n = Number(v || 0);
  const abs = Math.abs(n).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return (n < -0.004 ? "-¥" : "¥") + abs;
}

function lgSignedMoney(v) {
  const n = Number(v || 0);
  if (Math.abs(n) < 0.005) return "¥0.00";
  const abs = Math.abs(n).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return (n > 0 ? "+¥" : "-¥") + abs;
}

function lgDefaultMonth(offsetMonths = 0) {
  const d = new Date();
  d.setDate(1);
  d.setMonth(d.getMonth() + offsetMonths);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function lgShiftYm(ym, delta) {
  const m = String(ym || "").match(/^(\d{4})-(\d{2})$/);
  const d = m ? new Date(Number(m[1]), Number(m[2]) - 1 + delta, 1) : new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function lgMonthLastDay(ym) {
  const m = String(ym || "").match(/^(\d{4})-(\d{2})$/);
  if (!m) {
    const now = new Date();
    const last = new Date(now.getFullYear(), now.getMonth() + 1, 0).getDate();
    return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(last).padStart(2, "0")}`;
  }
  const lastDay = new Date(Number(m[1]), Number(m[2]), 0).getDate();
  return `${m[1]}-${m[2]}-${String(lastDay).padStart(2, "0")}`;
}

function lgCompactMoney(v) {
  const n = Number(v || 0);
  const abs = Math.abs(n);
  const sign = n < -0.004 ? "-" : "";
  if (abs >= 10000) return `${sign}¥${(abs / 10000).toFixed(1)}w`;
  if (abs >= 1000) return `${sign}¥${(abs / 1000).toFixed(1)}k`;
  return `${sign}¥${Math.round(abs)}`;
}

function lgRenderMetaBanner(meta) {
  if (!meta) return "";
  const parts = [];
  const comp = meta.completeness;
  if (comp && comp.is_complete === false) {
    const failedList = (comp.failed_warehouses || []).map((w) => {
      if (typeof w === "string") return w;
      return (w && (w.name || w.warehouse_name || w.key || w.warehouse_key)) + (w && w.error ? `(${w.error})` : "");
    }).filter(Boolean);
    const expCnt = comp.expected_warehouses != null ? comp.expected_warehouses : "?";
    const loadCnt = comp.loaded_warehouses != null ? comp.loaded_warehouses : "?";
    parts.push(`<div class="lg-banner err">🚨 <div><strong>分仓数据不完整（当前报表仅供参考）：</strong>应读取 ${esc(String(expCnt))} 个分仓，实际成功 ${esc(String(loadCnt))} 个${failedList.length ? `；失败分仓：<strong>${esc(failedList.join("、"))}</strong>` : ""}。请稍后刷新重试或检查对应分仓数据库。</div></div>`);
  }
  const warns = Array.isArray(meta.warnings) ? meta.warnings : [];
  warns.forEach((w) => {
    const msg = typeof w === "string" ? w : (w && (w.message || w.title || w.detail));
    if (!msg) return;
    const sev = (w && w.severity) || "warning";
    const cls = (sev === "critical" || sev === "error") ? "err" : (sev === "info" ? "info" : "warn");
    const ico = cls === "err" ? "🚨" : (cls === "info" ? "ℹ" : "⚠");
    parts.push(`<div class="lg-banner ${cls}">${ico} <span>${esc(msg)}</span></div>`);
  });
  return parts.join("");
}

async function lgExportFinanceExcel(month, wh) {
  const ym = month
    || (LG_TAB === "overview" && $("lgOvMonth") && $("lgOvMonth").value)
    || (LG_TAB === "profit" && $("lgProfitMonth") && $("lgProfitMonth").value)
    || ($("lgOvMonth") && $("lgOvMonth").value)
    || ($("lgProfitMonth") && $("lgProfitMonth").value)
    || lgDefaultMonth();
  const whKey = wh
    || (LG_TAB === "overview" && $("lgOvWh") && $("lgOvWh").value)
    || (LG_TAB === "profit" && $("lgProfitWh") && $("lgProfitWh").value)
    || ($("lgOvWh") && $("lgOvWh").value)
    || ($("lgProfitWh") && $("lgProfitWh").value)
    || "all";
  const btn = LG_TAB === "overview" ? ($("lgOvExportBtn") || $("lgHeroExportBtn")) : $("lgHeroExportBtn");
  return ActionGuard.run("lgExportFinanceExcel", async () => {
    try {
      const url = routePath(`/api/report/export.xlsx?month=${encodeURIComponent(ym)}&wh=${encodeURIComponent(whKey)}`);
      const res = await fetch(url);
      if (res.status === 401) { if (typeof showLogin === "function") showLogin(); return; }
      if (!res.ok) {
        let msg = `导出失败 (${res.status})`;
        try { const j = await res.json(); msg = j.detail || msg; } catch (_) {}
        throw new Error(msg);
      }
      const blob = await res.blob();
      const cd = res.headers.get("content-disposition") || "";
      let filename = `财务经营报表_${ym}_${whKey}.xlsx`;
      const mStar = cd.match(/filename\*=UTF-8''([^;]+)/i);
      const mPlain = cd.match(/filename="?([^";]+)"?/i);
      if (mStar) {
        try { filename = decodeURIComponent(mStar[1]); } catch (_) {}
      } else if (mPlain && mPlain[1]) {
        filename = mPlain[1];
      }
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 250);
      toast(`已导出 ${filename}`);
    } catch (e) {
      toast(e.message || "导出 Excel 失败");
    }
  }, { btn, loadingText: "导出中…" });
}

function lgStepMonth(inputId, delta, reloadFn) {
  const el = $(inputId);
  if (!el) return;
  if (inputId === "lgEntryMonth" && LG_ENTRY_ALL_MONTH) {
    LG_ENTRY_ALL_MONTH = false;
    lgSyncAllMonthBtn();
  }
  el.value = lgShiftYm(el.value || lgDefaultMonth(), delta);
  if (typeof reloadFn === "function") reloadFn();
}

function lgQuickMonth(inputId, offset, reloadFn) {
  const el = $(inputId);
  if (!el) return;
  el.value = lgDefaultMonth(offset);
  if (typeof reloadFn === "function") reloadFn();
}

async function lgEnsureMeta() {
  if (LG_META) return LG_META;
  LG_META = await api("/api/ledger/meta");
  return LG_META;
}

async function lgEnsureProducts(force = false) {
  if (LG_PRODUCTS && !force) return LG_PRODUCTS;
  try {
    const res = await api("/api/ledger/products");
    LG_PRODUCTS = (res && res.items) || [];
  } catch (e) {
    LG_PRODUCTS = LG_PRODUCTS || [];
  }
  return LG_PRODUCTS;
}

function lgProductsForWh(whKey) {
  const list = LG_PRODUCTS || [];
  if (!whKey || whKey === "hq") return list;
  return list.filter((p) => p.warehouse_key === whKey);
}

function lgFindProduct(whKey, pid, name) {
  const list = LG_PRODUCTS || [];
  const idNum = Number(pid || 0);
  if (idNum > 0) {
    const hit = list.find((p) => Number(p.id) === idNum && (!whKey || whKey === "hq" || p.warehouse_key === whKey));
    if (hit) return hit;
  }
  const nm = String(name || "").trim().toLowerCase();
  if (nm) {
    const scoped = whKey && whKey !== "hq" ? list.filter((p) => p.warehouse_key === whKey) : list;
    return scoped.find((p) => String(p.name || "").trim().toLowerCase() === nm) || null;
  }
  return null;
}

function lgProdOptions(whKey, selectedPid, selectedWh) {
  const list = lgProductsForWh(whKey);
  const showWh = !whKey || whKey === "hq";
  const curVal = selectedPid ? `${selectedWh || whKey || ""}|${selectedPid}` : "";
  const opts = list.map((p) => {
    const val = `${p.warehouse_key}|${p.id}`;
    const selected = (selectedPid && Number(p.id) === Number(selectedPid) && (!selectedWh || selectedWh === "hq" || p.warehouse_key === selectedWh)) || val === curVal;
    const costTxt = p.current_cost_du > 0 ? ` · 现成本 ¥${p.current_cost_du}/${p.default_unit}` : "";
    const tag = p.is_dropship ? "[代发]" : (p.category === "包材" ? "[包材]" : "");
    const whTxt = showWh ? ` (${p.warehouse_name})` : "";
    return `<option value="${esc(val)}"${selected ? " selected" : ""}>${esc(tag)}${esc(p.name)}${esc(whTxt)}${esc(costTxt)}</option>`;
  }).join("");
  return `<option value="">不关联商品（纯财务记账）</option>${opts}`;
}

function lgUnitOptionsForProd(prod, selectedUnit) {
  const set = new Set();
  if (prod) {
    if (prod.default_unit) set.add(prod.default_unit);
    Object.keys(prod.conversions || {}).forEach((u) => { if (u) set.add(u); });
    if (prod.base_unit) set.add(prod.base_unit);
  }
  ["公斤", "斤", "个", "箱", "袋", "件", "包", "瓶"].forEach((u) => set.add(u));
  if (selectedUnit) set.add(selectedUnit);
  const cur = selectedUnit || (prod && prod.default_unit) || "公斤";
  return Array.from(set).map((u) => `<option value="${esc(u)}"${u === cur ? " selected" : ""}>${esc(u)}</option>`).join("");
}

function lgUnitFactor(prod, unit) {
  if (!prod) return 1;
  const conv = Object.assign({}, prod.conversions || {});
  if (prod.base_unit && !conv[prod.base_unit]) conv[prod.base_unit] = 1;
  const du = prod.default_unit || prod.base_unit || "件";
  const u = (unit || du).trim();
  if (conv[u] > 0) return Number(conv[u]);
  const alias = { kg: "公斤", KG: "公斤", Kg: "公斤", 千克: "公斤", g: "克", G: "克" };
  const un = alias[u] || u;
  if (conv[un] > 0) return Number(conv[un]);
  const w2g = { 克: 1, 斤: 500, 公斤: 1000 };
  if (w2g[un]) {
    for (const [k, v] of Object.entries(conv)) {
      const kn = alias[k] || k;
      if (w2g[kn] && Number(v) > 0) return Number(v) * (w2g[un] / w2g[kn]);
    }
  }
  return Number(conv[du] || 1) || 1;
}

function lgCostSyncPreview(prod, unitPrice, unit) {
  if (!prod || !(Number(unitPrice) > 0)) return "";
  const du = prod.default_unit || prod.base_unit || unit || "单位";
  const fU = lgUnitFactor(prod, unit || du);
  const fDu = lgUnitFactor(prod, du);
  const newDu = +(Number(unitPrice) * (fDu / fU)).toFixed(4);
  const oldDu = Number(prod.current_cost_du || 0);
  const oldTxt = oldDu > 0 ? `¥${oldDu}/${du}` : "暂无成本";
  return `「${prod.name}」${oldTxt} → ¥${newDu}/${du}（不动库存数量）`;
}

function lgNatureOptions(selected) {
  const list = (LG_META && LG_META.natures) || [];
  return list.map((n) => `<option value="${esc(n.key)}"${n.key === selected ? " selected" : ""}>${esc(n.label)}</option>`).join("");
}

function lgScopeOptions(selected) {
  const list = (LG_META && LG_META.scopes) || [{ key: "hq", name: "公司总部（公共）" }];
  return list.map((s) => `<option value="${esc(s.key)}"${s.key === selected ? " selected" : ""}>${esc(s.name)}</option>`).join("");
}

function lgNatureBadge(nature, fallbackLabel) {
  const ui = LG_NATURE_UI[nature] || { text: fallbackLabel || nature, cls: "lg-b-muted" };
  return `<span class="lg-badge ${ui.cls}">${esc(ui.text)}</span>`;
}

function lgScopeBadge(scopeType, warehouseName) {
  const isHq = scopeType === "hq";
  return `<span class="lg-badge ${isHq ? "lg-b-hq" : "lg-b-wh"}">${esc(warehouseName || (isHq ? "公司总部" : ""))}</span>`;
}

function lgBindEventsOnce() {
  if (LG_EVENTS_BOUND) return;
  LG_EVENTS_BOUND = true;

  // AI 输入框支持 Ctrl+Enter 提交 & Ctrl+V 粘贴截图
  const ta = $("lgAiInput");
  if (ta) {
    ta.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        lgAiParseText();
      }
    });
    ta.addEventListener("paste", (e) => {
      const items = (e.clipboardData && e.clipboardData.items) || [];
      for (const it of items) {
        if (it.type && it.type.startsWith("image/")) {
          const f = it.getAsFile();
          if (f) {
            e.preventDefault();
            LG_AI_PASTED_FILE = new File([f], `paste_${Date.now()}.png`, { type: f.type });
            if ($("lgAiFile")) $("lgAiFile").value = "";
            lgRenderAiImagePreview(LG_AI_PASTED_FILE);
            toast("已粘贴截图，点击「AI 实时归类」即可识别");
            break;
          }
        }
      }
    });
  }

  // 快递账单拖拽上传区
  const drop = $("lgExpDrop");
  if (drop) {
    ["dragenter", "dragover"].forEach((ev) => {
      drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("drag"); });
    });
    ["dragleave", "drop"].forEach((ev) => {
      drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("drag"); });
    });
    drop.addEventListener("drop", (e) => {
      const fs = Array.from((e.dataTransfer && e.dataTransfer.files) || [])
        .filter((f) => /\.(xlsx|csv)$/i.test(f.name));
      if (!fs.length) return toast("请拖入 .xlsx 或 .csv 格式的物流月结账单");
      lgAddExpFiles(fs);
    });
  }
}

async function loadLedgerCenterPage() {
  await lgEnsureMeta();
  lgEnsureProducts();
  lgBindEventsOnce();

  const ym = lgDefaultMonth();
  if ($("lgOvMonth") && !$("lgOvMonth").value) $("lgOvMonth").value = ym;
  if ($("lgProfitMonth") && !$("lgProfitMonth").value) $("lgProfitMonth").value = ym;
  if ($("lgEntryMonth") && !$("lgEntryMonth").value) $("lgEntryMonth").value = ym;
  if ($("lgExpMonth") && !$("lgExpMonth").value) $("lgExpMonth").value = ym;
  if ($("lgLossMonth") && !$("lgLossMonth").value) $("lgLossMonth").value = ym;
  if ($("lgAdMonth") && !$("lgAdMonth").value) $("lgAdMonth").value = ym;

  if ($("lgOvWh") && !$("lgOvWh").options.length) {
    const whs = (LG_META.scopes || []).filter((s) => s.key !== "hq");
    $("lgOvWh").innerHTML = `<option value="all">全公司合并（含总部）</option>` +
      whs.map((w) => `<option value="${esc(w.key)}">${esc(w.name)}</option>`).join("");
    lgRenderOvWhPills("all");
  }
  if ($("lgProfitWh") && !$("lgProfitWh").options.length) {
    const whs = (LG_META.scopes || []).filter((s) => s.key !== "hq");
    $("lgProfitWh").innerHTML = `<option value="all">全公司合并（含总部）</option>` +
      whs.map((w) => `<option value="${esc(w.key)}">${esc(w.name)}</option>`).join("");
    lgRenderProfitWhPills("all");
  }
  if ($("lgEntryScope") && !$("lgEntryScope").options.length) {
    $("lgEntryScope").innerHTML = `<option value="">全部归属</option>` + lgScopeOptions("");
  }
  if ($("lgEntryNature") && !$("lgEntryNature").options.length) {
    $("lgEntryNature").innerHTML = `<option value="">全部性质</option>` + lgNatureOptions("");
  }
  if ($("lgAdAccWh") && !$("lgAdAccWh").options.length) {
    $("lgAdAccWh").innerHTML = lgScopeOptions("hq");
  }
  if ($("lgAdManualWh") && !$("lgAdManualWh").options.length) {
    $("lgAdManualWh").innerHTML = lgScopeOptions("hq");
  }
  if ($("lgAdManualDate") && !$("lgAdManualDate").value) {
    $("lgAdManualDate").value = new Date().toISOString().slice(0, 10);
  }
  lgSwitchTab(LG_TAB);
}

function lgUpdateOtherExpWhBadge() {
  const el = $("oeWhReadonlyBadge");
  if (!el) return;
  const whName = (typeof CURRENT_USER !== "undefined" && CURRENT_USER && CURRENT_USER.warehouse && CURRENT_USER.warehouse.name)
    || ($("warehouseTag") && $("warehouseTag").textContent.trim())
    || "当前分仓";
  el.textContent = `只读 · 当前分仓：${whName}（切右上角仓库看其他仓）`;
}

function lgOpenEntriesForMonth(ym, nature = "", wh = "") {
  LG_ENTRY_ALL_MONTH = false;
  lgSyncAllMonthBtn();
  if (ym && $("lgEntryMonth")) $("lgEntryMonth").value = ym;
  if ($("lgEntryNature")) $("lgEntryNature").value = nature || "";
  if ($("lgEntryScope")) {
    if (wh && wh !== "all") {
      const hasOpt = Array.from($("lgEntryScope").options || []).some((o) => o.value === wh);
      if (hasOpt) $("lgEntryScope").value = wh;
    } else if (wh === "all") {
      $("lgEntryScope").value = "";
    }
  }
  lgSwitchTab("entries");
}

function lgGoToProfitReport(month, wh) {
  const ym = month
    || ($("lgEntryMonth") && $("lgEntryMonth").value)
    || ($("lgExpMonth") && $("lgExpMonth").value)
    || ($("lgAdMonth") && $("lgAdMonth").value)
    || lgDefaultMonth();
  const whKey = wh || "all";
  if (typeof openProfitReportForMonth === "function") {
    openProfitReportForMonth(ym, whKey);
  } else {
    goPage("report");
  }
}

function lgSwitchTab(tab) {
  const target = tab || "ai";
  if (target === "overview" || target === "profit") {
    lgGoToProfitReport();
    return;
  }
  LG_TAB = target;
  document.querySelectorAll("#lgTabSeg .lg-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === LG_TAB);
  });
  if ($("lgHeroOtherExpBtn")) $("lgHeroOtherExpBtn").classList.toggle("is-active", LG_TAB === "otherexp");
  if ($("lgHeroProfitBtn")) $("lgHeroProfitBtn").classList.remove("is-active");
  document.querySelectorAll("#page-ledger .lg-panel").forEach((p) => {
    p.style.display = p.dataset.panel === LG_TAB ? "" : "none";
  });
  if (LG_TAB === "ai") lgLoadRecentEntries();
  if (LG_TAB === "entries") lgLoadEntries();
  if (LG_TAB === "otherexp") {
    lgUpdateOtherExpWhBadge();
    if (typeof loadOtherExpensePage === "function") loadOtherExpensePage();
  }
  if (LG_TAB === "reconcile") {
    lgLoadExpressReconcile();
    if ($("lgLossDetails") && $("lgLossDetails").open) lgLoadStockLossPreview();
  }
  if (LG_TAB === "ads") lgLoadAdsPanel();
}

/* ==================== Tab 1: AI 随手记收件箱 ==================== */
function lgOnAiFileChange() {
  const fileEl = $("lgAiFile");
  const f = fileEl && fileEl.files && fileEl.files[0];
  LG_AI_PASTED_FILE = null;
  lgRenderAiImagePreview(f || null);
}

function lgRenderAiImagePreview(file) {
  const box = $("lgAiImgPreview");
  if (!box) return;
  if (!file) { box.innerHTML = ""; return; }
  const url = URL.createObjectURL(file);
  box.innerHTML = `<span class="lg-img-chip">
    <img src="${url}" alt="截图预览" />
    <span>${esc(file.name.slice(0, 22))}</span>
    <button type="button" style="border:none;background:none;color:inherit;cursor:pointer;font-weight:700;" onclick="lgClearAiFile()" title="移除截图">✕</button>
  </span>`;
}

function lgClearAiFile() {
  LG_AI_PASTED_FILE = null;
  if ($("lgAiFile")) $("lgAiFile").value = "";
  lgRenderAiImagePreview(null);
}

async function lgAiParseText() {
  const txt = ($("lgAiInput") ? $("lgAiInput").value : "").trim();
  const fileEl = $("lgAiFile");
  const file = LG_AI_PASTED_FILE || (fileEl && fileEl.files && fileEl.files[0]) || null;
  if (!txt && !file) return toast("请输入款项事由，或上传/粘贴一张转账/收据截图");
  const btn = $("lgAiParseBtn");
  return ActionGuard.run("lgAiParseText", async () => {
    try {
      await Promise.all([lgEnsureMeta(), lgEnsureProducts()]);
      let res;
      if (file) {
        res = await apiUpload("/api/ledger/ai-parse-image", file, { text: txt });
        LG_AI_ATTACHMENT = res.attachment_url || "";
      } else {
        res = await api("/api/ledger/ai-parse", "POST", { text: txt });
        LG_AI_ATTACHMENT = "";
      }
      LG_AI_DRAFT = res;
      lgRenderAiDraft();
    } catch (e) {
      toast(e.message || "AI 解析失败");
    }
  }, { btn, loadingText: "AI 归类中…" });
}

function lgFillExample(text) {
  const ta = $("lgAiInput");
  if (ta) { ta.value = text; ta.focus(); }
}

function lgRenderAiDraft() {
  const box = $("lgAiDraftBox");
  if (!box) return;
  if (!LG_AI_DRAFT || !Array.isArray(LG_AI_DRAFT.items) || !LG_AI_DRAFT.items.length) {
    box.innerHTML = `<div class="lg-empty" style="margin-top:14px;padding:24px;">
      <div class="lg-empty-title">未解析出有效的记账条目</div>
      <div class="lg-empty-sub">请补充具体金额与款项事由后重试，或点右上角「手工记一笔」</div>
    </div>`;
    return;
  }
  const warnHtml = (LG_AI_DRAFT.warnings || []).map((w) =>
    `<div class="lg-banner warn" style="margin-top:12px;margin-bottom:0;">⚠ <span>${esc(w)}</span></div>`
  ).join("");

  const rows = LG_AI_DRAFT.items.map((it, idx) => {
    const cf = LG_CONF_UI[it.confidence] || LG_CONF_UI.green;
    const nui = LG_NATURE_UI[it.nature] || { text: it.nature, cls: "lg-b-muted", impact: "" };
    const isGoods = it.nature === "goods_purchase";
    const isAmort = it.nature === "amortize";
    const isSettle = it.nature === "labor_settle" || it.nature === "express_settle";
    const isDefect = it.nature === "defect_recovery";
    const matchedProd = isGoods ? lgFindProduct(it.warehouse_key, it.ref_product_id, it.ref_product_name) : null;
    const canSyncCost = !!(isGoods && matchedProd && Number(it.unit_price || 0) > 0);
    const previewTxt = canSyncCost ? lgCostSyncPreview(matchedProd, it.unit_price, it.unit) : "";
    const itemWarns = (it.warnings || []).map((w) => `<div class="lg-draft-warn">💡 ${esc(w)}</div>`).join("");
    return `<div class="lg-draft-card ${cf.cardCls}" data-lg-idx="${idx}">
      <div class="lg-draft-card-top">
        <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
          <span class="lg-badge ${cf.cls}">${cf.text}</span>
          <span class="lg-badge ${nui.cls}">${esc(nui.impact || nui.text)}</span>
        </div>
        <button class="btn sm ghost" onclick="lgRemoveDraft(${idx})">移除</button>
      </div>
      <div class="lg-draft-grid">
        <div class="lg-f">
          <label>记账性质</label>
          <select onchange="lgDraftField(${idx},'nature',this.value);lgRenderAiDraft();">${lgNatureOptions(it.nature)}</select>
        </div>
        <div class="lg-f">
          <label>归属总部 / 分仓</label>
          <select onchange="lgDraftField(${idx},'warehouse_key',this.value);lgRenderAiDraft();">${lgScopeOptions(it.warehouse_key)}</select>
        </div>
        <div class="lg-f">
          <label>业务日期</label>
          <input type="date" value="${esc(it.date || "")}" onchange="lgDraftField(${idx},'date',this.value)" />
        </div>
        <div class="lg-f">
          <label>类目名称</label>
          <input type="text" value="${esc(it.category || "")}" placeholder="如 房租 / 水电费" onchange="lgDraftField(${idx},'category',this.value)" />
        </div>
        <div class="lg-f">
          <label>总金额（元）</label>
          <input type="number" step="0.01" value="${Number(it.amount || 0)}" onchange="lgDraftLink(${idx},'amount',this.value)" style="font-weight:700;" />
        </div>
        ${isAmort ? `<div class="lg-f">
          <label>待摊起始月</label>
          <input type="month" value="${esc(it.amort_start_month || "")}" onchange="lgDraftField(${idx},'amort_start_month',this.value)" />
        </div>
        <div class="lg-f">
          <label>待摊结束月</label>
          <input type="month" value="${esc(it.amort_end_month || "")}" onchange="lgDraftField(${idx},'amort_end_month',this.value)" />
        </div>` : ""}
        ${isSettle ? `<div class="lg-f">
          <label>核销归属月</label>
          <input type="month" value="${esc(it.settle_month || "")}" onchange="lgDraftField(${idx},'settle_month',this.value)" />
        </div>` : ""}
        ${isDefect ? `<div class="lg-f">
          <label>关联商品（备查·免填重量）</label>
          <input type="text" value="${esc(it.ref_product_name || "")}" placeholder="如 土豆 / 玉米" onchange="lgDraftField(${idx},'ref_product_name',this.value)" />
        </div>` : ""}
        <div class="lg-f span-2">
          <label>备注说明</label>
          <input type="text" value="${esc(it.remark || "")}" placeholder="补充备注" onchange="lgDraftField(${idx},'remark',this.value)" />
        </div>
      </div>
      ${isGoods ? `<div class="lg-cost-box">
        <div class="lg-cost-box-head">
          <span>商品数量 / 单价与成本联动（选填，留空则仅记财务金额）</span>
          <span class="hint">数量 × 单价 = 总额 自动互算</span>
        </div>
        <div class="lg-cost-grid">
          <div class="lg-f">
            <label>关联商品</label>
            <select onchange="lgDraftPickProd(${idx}, this.value)">${lgProdOptions(it.warehouse_key, matchedProd ? matchedProd.id : it.ref_product_id, matchedProd ? matchedProd.warehouse_key : it.warehouse_key)}</select>
          </div>
          <div class="lg-f">
            <label>采购数量（选填）</label>
            <input type="number" step="any" min="0" value="${Number(it.quantity || 0) > 0 ? Number(it.quantity) : ""}" placeholder="如 500" onchange="lgDraftLink(${idx},'quantity',this.value)" />
          </div>
          <div class="lg-f">
            <label>单位</label>
            <select onchange="lgDraftField(${idx},'unit',this.value);lgRenderAiDraft();">${lgUnitOptionsForProd(matchedProd, it.unit)}</select>
          </div>
          <div class="lg-f">
            <label>采购单价（元/单位）</label>
            <input type="number" step="any" min="0" value="${Number(it.unit_price || 0) > 0 ? Number(it.unit_price) : ""}" placeholder="填数量自动算" onchange="lgDraftLink(${idx},'unit_price',this.value)" />
          </div>
        </div>
        ${canSyncCost ? `<div class="lg-cost-sync-bar">
          <label class="lg-sync-chk">
            <input type="checkbox" ${it.sync_product_cost ? "checked" : ""} onchange="lgDraftField(${idx},'sync_product_cost',this.checked);lgRenderAiDraft();" />
            <span>同步更新商品成本：<strong>${esc(previewTxt)}</strong></span>
          </label>
        </div>` : `<div class="hint" style="margin-top:6px;">选择商品并填写单价（或数量+总金额）后，入账时可一键同步更新该商品成本。</div>`}
      </div>` : ""}
      <div style="display:flex;align-items:center;justify-content:space-between;margin-top:8px;">
        <label style="font-size:12px;color:var(--text-secondary);display:inline-flex;align-items:center;gap:5px;cursor:pointer;">
          <input type="checkbox" ${it.is_ad_spend ? "checked" : ""} onchange="lgDraftField(${idx},'is_ad_spend',this.checked)" />
          同时写入本地广告消耗日表（仅线下推广/补录广告时勾选）
        </label>
      </div>
      ${itemWarns}
    </div>`;
  }).join("");

  const totalAmt = LG_AI_DRAFT.items.reduce((s, x) => s + Number(x.amount || 0), 0);
  box.innerHTML = `${warnHtml}
    <div class="lg-draft-head">
      <div>
        <strong style="font-size:13.5px;">识别草稿（共 ${LG_AI_DRAFT.items.length} 条 · 合计 <span class="lg-num">${lgMoney(totalAmt)}</span>）</strong>
        <span class="lg-badge lg-b-hq" style="margin-left:6px;">${LG_AI_DRAFT.used_llm ? "大模型归类" : "规则引擎"}</span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <input id="lgRememberRule" type="text" placeholder="可选：记住归类习惯（如：某仓房租归蔬菜仓）" style="width:240px;" />
        <button class="btn green" id="lgAiConfirmBtn" onclick="lgAiConfirmAll()"><svg class="ic"><use href="#i-check"/></svg> 一键确认入账</button>
      </div>
    </div>
    ${rows}`;
}

function lgDraftField(idx, field, val) {
  if (!LG_AI_DRAFT || !LG_AI_DRAFT.items[idx]) return;
  const it = LG_AI_DRAFT.items[idx];
  it[field] = val;
  if (field === "warehouse_key") {
    it.scope_type = val === "hq" ? "hq" : "warehouse";
    // 切换分仓时若已选商品不属于新分仓，清空商品绑定避免跨仓错配
    if (it.ref_product_id && val !== "hq") {
      const p = lgFindProduct(val, it.ref_product_id, "");
      if (!p) { it.ref_product_id = null; it.sync_product_cost = false; }
    }
  }
  if (field === "nature" && val === "express_settle") {
    it.warehouse_key = "hq";
    it.scope_type = "hq";
  }
}

function lgDraftPickProd(idx, val) {
  if (!LG_AI_DRAFT || !LG_AI_DRAFT.items[idx]) return;
  const it = LG_AI_DRAFT.items[idx];
  if (!val) {
    it.ref_product_id = null;
    it.ref_product_name = "";
    it.sync_product_cost = false;
    lgRenderAiDraft();
    return;
  }
  const [wh, pidStr] = String(val).split("|");
  const p = lgFindProduct(wh, Number(pidStr || 0), "");
  if (p) {
    it.ref_product_id = p.id;
    it.ref_product_name = p.name;
    it.warehouse_key = p.warehouse_key;
    it.scope_type = "warehouse";
    if (!it.unit) it.unit = p.default_unit || p.base_unit || "";
    if (Number(it.unit_price || 0) > 0) it.sync_product_cost = true;
  }
  lgRenderAiDraft();
}

function lgDraftLink(idx, field, rawVal) {
  if (!LG_AI_DRAFT || !LG_AI_DRAFT.items[idx]) return;
  const it = LG_AI_DRAFT.items[idx];
  const v = Math.max(0, Number(rawVal) || 0);
  it[field] = v;
  const amt = Number(it.amount || 0);
  const qty = Number(it.quantity || 0);
  const up = Number(it.unit_price || 0);
  if (field === "amount") {
    if (qty > 0 && amt > 0) it.unit_price = +(amt / qty).toFixed(4);
  } else if (field === "quantity") {
    if (qty > 0 && amt > 0 && (up <= 0 || it._lastLink === "amount")) {
      it.unit_price = +(amt / qty).toFixed(4);
    } else if (qty > 0 && up > 0) {
      it.amount = +(qty * up).toFixed(2);
    }
  } else if (field === "unit_price") {
    if (qty > 0 && up > 0) it.amount = +(qty * up).toFixed(2);
  }
  it._lastLink = field;
  if (it.nature === "goods_purchase" && Number(it.unit_price || 0) > 0 && it.ref_product_id && it.sync_product_cost == null) {
    it.sync_product_cost = true;
  }
  if (it.nature === "goods_purchase" && Number(it.unit_price || 0) > 0 && it.ref_product_id && field !== "sync_product_cost") {
    it.sync_product_cost = true;
  }
  lgRenderAiDraft();
}

function lgRemoveDraft(idx) {
  if (!LG_AI_DRAFT) return;
  LG_AI_DRAFT.items.splice(idx, 1);
  lgRenderAiDraft();
}

async function lgAiConfirmAll() {
  if (!LG_AI_DRAFT || !LG_AI_DRAFT.items.length) return;
  const btn = $("lgAiConfirmBtn");
  return ActionGuard.run("lgAiConfirmAll", async () => {
    try {
      const items = LG_AI_DRAFT.items.map((it) => ({
        date: it.date,
        direction: it.nature === "defect_recovery" ? "income" : (it.direction || "expense"),
        nature: it.nature,
        category: it.category,
        amount: Number(it.amount || 0),
        fee: Number(it.fee || 0),
        scope_type: it.warehouse_key === "hq" ? "hq" : "warehouse",
        warehouse_key: it.warehouse_key || "hq",
        amort_start_month: it.amort_start_month || "",
        amort_end_month: it.amort_end_month || "",
        settle_month: it.settle_month || "",
        pay_status: it.pay_status || "paid",
        ref_product_name: it.ref_product_name || "",
        ref_product_id: it.nature === "goods_purchase" && it.ref_product_id ? Number(it.ref_product_id) : null,
        quantity: it.nature === "goods_purchase" ? Number(it.quantity || 0) : 0,
        unit: it.nature === "goods_purchase" ? (it.unit || "") : "",
        unit_price: it.nature === "goods_purchase" ? Number(it.unit_price || 0) : 0,
        sync_product_cost: !!(it.nature === "goods_purchase" && it.sync_product_cost && Number(it.unit_price || 0) > 0),
        counterparty: it.counterparty || "",
        remark: it.remark || "",
        attachments: LG_AI_ATTACHMENT ? [LG_AI_ATTACHMENT] : [],
        source: "ai_chat",
        is_ad_spend: !!it.is_ad_spend,
      }));
      const remember_rule = ($("lgRememberRule") ? $("lgRememberRule").value : "").trim();
      const body = { items, remember_rule };
      const r = await TaskQueue.enqueueApiCall({
        title: `管理账 AI 随手记入账（${items.length} 笔）`,
        summary: items.map((x) => x.category).slice(0, 3).join("、"),
        method: "POST",
        path: "/api/ledger/ai-confirm",
        body,
        dedupe_key: TaskQueue.contentDedupeKey("lg_ai_confirm", body),
        allow_recent_done_dedupe_sec: 5,
        onDone: (t) => {
          const res = t.result || {};
          if (res.cost_updates && res.cost_updates.length) lgEnsureProducts(true);
          lgLoadRecentEntries();
        },
      });
      LG_AI_DRAFT = null;
      LG_AI_ATTACHMENT = "";
      lgClearAiFile();
      if ($("lgAiInput")) $("lgAiInput").value = "";
      $("lgAiDraftBox").innerHTML = `<div class="lg-banner ok" style="margin-top:14px;">
        ⏳ <span><strong>已加入队列（${items.length} 笔）！</strong>后台正在安全入账，可继续输入下一笔或到「队列中心」查看进度。</span>
      </div>`;
      toast(r.message || "已加入管理账入账队列", 3800);
    } catch (e) {
      toast(e.message || "入账失败");
    }
  }, { btn, loadingText: "入队中…" });
}

async function lgLoadRecentEntries() {
  const box = $("lgRecentBox");
  if (!box) return;
  try {
    const d = await api("/api/ledger?limit=6");
    const items = d.items || [];
    items.forEach((r) => { LG_ENTRY_CACHE[r.id] = r; });
    if (!items.length) {
      box.innerHTML = `<div class="hint" style="padding:10px 0;">暂无管理账记录，从左侧随手记第一笔吧</div>`;
      return;
    }
    box.innerHTML = items.map((r) => `
      <div class="lg-recent-item" onclick="lgOpenEntryModal(LG_ENTRY_CACHE[${r.id}])" title="点击编辑此记录">
        <div style="min-width:0;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <strong style="font-size:13px;">${esc(r.category)}</strong>
            ${lgNatureBadge(r.nature, r.nature_label)}
          </div>
          <div class="lg-recent-meta">${esc(r.date)} · ${esc(r.warehouse_name)}${r.remark ? " · " + esc(r.remark.slice(0, 20)) : ""}</div>
        </div>
        <div class="lg-num" style="font-weight:700;white-space:nowrap;color:${r.direction === "income" ? "var(--green)" : "var(--text)"};">
          ${r.direction === "income" ? "+" : "-"}${lgMoney(r.amount)}
        </div>
      </div>`).join("");
  } catch (e) {
    box.innerHTML = `<div class="hint">加载最近记录失败</div>`;
  }
}

/* ==================== Tab 1.5: 经营总览（企业驾驶舱 + 财务体检 + 趋势 + 往来账龄） ==================== */
function lgRenderOvWhPills(activeKey) {
  const box = $("lgOvWhPills");
  if (!box || !LG_META) return;
  const whs = (LG_META.scopes || []).filter((s) => s.key !== "hq");
  const list = [{ key: "all", name: "全公司合并（含总部）" }, ...whs];
  box.innerHTML = list.map((w) =>
    `<button type="button" class="lg-pill${w.key === activeKey ? " active" : ""}" onclick="lgSelectOvWh('${esc(w.key)}')">${esc(w.name)}</button>`
  ).join("");
}

function lgSelectOvWh(key) {
  if ($("lgOvWh")) $("lgOvWh").value = key || "all";
  lgRenderOvWhPills(key || "all");
  lgLoadOverview();
}

function lgSelectOvMonth(ym) {
  if (!ym) return;
  if ($("lgOvMonth")) $("lgOvMonth").value = ym;
  lgLoadOverview();
}

function lgToggleHealthList() {
  LG_HEALTH_OPEN = !LG_HEALTH_OPEN;
  if (LG_OV_DATA) {
    lgRenderOvHealth(LG_OV_DATA.health, LG_OV_DATA.month, ($("lgOvWh") && $("lgOvWh").value) || "all");
  }
}

function lgHandleHealthAction(idx) {
  const ym = ($("lgOvMonth") && $("lgOvMonth").value) || lgDefaultMonth();
  const wh = ($("lgOvWh") && $("lgOvWh").value) || "all";
  const h = (LG_OV_DATA && LG_OV_DATA.health) || {};
  const list = Array.isArray(h.items) ? h.items : (Array.isArray(h.top_items) ? h.top_items : []);
  const it = list[idx] || {};
  const act = it.action;
  const targetMonth = (act && typeof act === "object" && act.month) ? act.month : ym;

  if (act && typeof act === "object") {
    const page = String(act.page || "").toLowerCase();
    const tab = String(act.tab || "").toLowerCase();
    if (tab === "ads" || tab === "ad") {
      if ($("lgAdMonth")) $("lgAdMonth").value = targetMonth;
      lgSwitchTab("ads");
      return;
    }
    if (tab === "reconcile" || tab === "express") {
      if ($("lgExpMonth")) $("lgExpMonth").value = targetMonth;
      lgSwitchTab("reconcile");
      return;
    }
    if (tab === "entries" || tab === "ledger") {
      lgOpenEntriesForMonth(targetMonth, "", wh);
      return;
    }
    if (tab === "profit" || tab === "profit-statement") {
      if ($("lgProfitMonth")) $("lgProfitMonth").value = targetMonth;
      if ($("lgProfitWh")) $("lgProfitWh").value = wh;
      lgSwitchTab("profit");
      return;
    }
    if (tab === "aging") {
      const el = $("lgOvAgingCard");
      if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    if (page === "payables" || page === "stock" || page === "report" || page === "products") {
      if (typeof goPage === "function") goPage(page);
      return;
    }
  }

  const key = `${typeof act === "string" ? act : ""} ${String(it.code || "")}`.toLowerCase();
  if (key.includes("ad") || key.includes("jdfenxi")) {
    if ($("lgAdMonth")) $("lgAdMonth").value = targetMonth;
    lgSwitchTab("ads");
    return;
  }
  if (key.includes("express") || key.includes("reconcile") || key.includes("logistics")) {
    if ($("lgExpMonth")) $("lgExpMonth").value = targetMonth;
    lgSwitchTab("reconcile");
    return;
  }
  if (key.includes("aging") || key.includes("overdue")) {
    const el = $("lgOvAgingCard");
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    return;
  }
  if (key.includes("payable") || key.includes("dropship")) {
    if (typeof goPage === "function") goPage("payables");
    return;
  }
  if (key.includes("stock") || key.includes("inventory") || key.includes("negative")) {
    if (typeof goPage === "function") goPage("stock");
    return;
  }
  if (key.includes("entry") || key.includes("entries") || key.includes("ledger") || key.includes("unpaid")) {
    lgOpenEntriesForMonth(targetMonth, "", wh);
    return;
  }
  if (key.includes("report") || key.includes("balance")) {
    if (typeof goPage === "function") goPage("report");
    return;
  }
  if ($("lgProfitMonth")) $("lgProfitMonth").value = targetMonth;
  if ($("lgProfitWh")) $("lgProfitWh").value = wh;
  lgSwitchTab("profit");
}

function lgRenderOvHealth(health, ym, wh) {
  const box = $("lgOvHealthBox");
  if (!box) return;
  if (!health) { box.innerHTML = ""; return; }
  const score = Number(health.score != null ? health.score : 100);
  const sum = health.summary || {};
  const crit = Number(sum.critical || 0);
  const warn = Number(sum.warning || 0);
  const info = Number(sum.info || 0);
  const items = Array.isArray(health.items)
    ? health.items
    : (Array.isArray(health.top_items) ? health.top_items : []);
  const totalItems = Number(health.total_items != null ? health.total_items : items.length);
  const rawSt = String(health.status || "").toLowerCase();
  const stCls = (rawSt === "critical" || crit > 0 || score < 60)
    ? "st-critical"
    : ((rawSt === "warning" || warn > 0 || score < 85) ? "st-warning" : "st-good");
  const stLabel = stCls === "st-critical" ? "需立即处理" : (stCls === "st-warning" ? "建议核查" : "状态健康");
  const pq = String(health.profit_quality || "");
  const payQ = String(health.payment_quality || "");
  const qMap = {
    confirmed: ["已核实", "q-confirmed"],
    estimated: ["暂估口径", "q-estimated"],
    incomplete: ["关键缺数", "q-incomplete"],
  };
  const pqBadge = qMap[pq] && pq !== "confirmed"
    ? `<span class="lg-q-badge ${qMap[pq][1]}">经营净利 · ${qMap[pq][0]}</span>` : "";
  const payBadge = payQ === "incomplete"
    ? `<span class="lg-q-badge q-incomplete">采货实付登记不全</span>`
    : (payQ === "warning" ? `<span class="lg-q-badge q-estimated">采货覆盖不足 95%</span>` : "");

  const itemsHtml = items.length ? `<div class="lg-health-list" style="display:${LG_HEALTH_OPEN ? "flex" : "none"};">${items.map((it, idx) => {
    const sev = String(it.severity || "info").toLowerCase();
    const sevCls = (sev === "critical" || sev === "error") ? "sev-critical" : (sev === "warning" || sev === "warn" ? "sev-warning" : "");
    const bCls = sevCls === "sev-critical" ? "lg-b-err" : (sevCls === "sev-warning" ? "lg-b-warn" : "lg-b-hq");
    const bTxt = sevCls === "sev-critical" ? "严重" : (sevCls === "sev-warning" ? "提醒" : "提示");
    const metaParts = [];
    if (Number(it.affected_count || 0) > 0) metaParts.push(`${it.affected_count} 项`);
    if (Math.abs(Number(it.affected_amount || 0)) >= 0.01) metaParts.push(lgMoney(it.affected_amount));
    return `<div class="lg-health-item ${sevCls}">
      <div class="lg-health-item-main">
        <div class="lg-health-item-top">
          <span class="lg-badge ${bCls}">${bTxt}</span>
          <span>${esc(it.title || it.code || "财务体检项")}</span>
          ${metaParts.length ? `<span class="hint lg-num">(${esc(metaParts.join(" · "))})</span>` : ""}
        </div>
        ${it.detail ? `<div class="lg-health-item-detail">${esc(it.detail)}</div>` : ""}
      </div>
      <div class="lg-health-item-meta">
        <button type="button" class="btn sm secondary" onclick="lgHandleHealthAction(${idx})">去处理 →</button>
      </div>
    </div>`;
  }).join("")}</div>` : "";

  box.innerHTML = `<div class="lg-health-card ${stCls}">
    <div class="lg-health-head">
      <div class="lg-health-left">
        <span class="lg-health-score ${stCls}">${Math.round(score)} <small>分 · ${stLabel}</small></span>
        <div class="lg-health-counts">
          <span style="font-size:12.5px;font-weight:600;color:var(--text);">财务体检</span>
          ${crit > 0 ? `<span class="lg-badge lg-b-err">严重 ${crit}</span>` : ""}
          ${warn > 0 ? `<span class="lg-badge lg-b-warn">提醒 ${warn}</span>` : ""}
          ${info > 0 ? `<span class="lg-badge lg-b-hq">提示 ${info}</span>` : ""}
          ${pqBadge}
          ${payBadge}
          ${items.length === 0 ? `<span class="hint">本月核心账目、广告同步与往来均未发现异常</span>` : ""}
        </div>
      </div>
      ${items.length ? `<button type="button" class="btn sm ghost" onclick="lgToggleHealthList()">${LG_HEALTH_OPEN ? "收起异常明细 ▴" : `展开体检项 (${totalItems}) ▾`}</button>` : ""}
    </div>
    ${itemsHtml}
  </div>`;
}

function lgRenderOvKpis(kpis, prevMonth) {
  const box = $("lgOvKpis");
  if (!box) return;
  const k = kpis || {};
  const unpack = (raw) => {
    if (raw && typeof raw === "object") {
      const valRaw = raw.current != null ? raw.current : raw.value;
      const prevRaw = raw.previous != null ? raw.previous : raw.previous_value;
      const diffRaw = raw.delta != null ? raw.delta : raw.change_amount;
      const rateRaw = raw.growth_rate != null ? raw.growth_rate : raw.change_rate;
      return {
        missing: valRaw == null || !Number.isFinite(Number(valRaw)),
        value: valRaw != null ? Number(valRaw) : 0,
        prev: prevRaw != null && Number.isFinite(Number(prevRaw)) ? Number(prevRaw) : null,
        diff: diffRaw != null && Number.isFinite(Number(diffRaw)) ? Number(diffRaw) : null,
        rate: rateRaw != null && Number.isFinite(Number(rateRaw)) ? Number(rateRaw) : null,
        margin: raw.margin != null && Number.isFinite(Number(raw.margin)) ? Number(raw.margin) : null,
        quality: raw.quality || "",
        dropship: raw.dropship_amount != null ? Number(raw.dropship_amount) : null,
      };
    }
    const isMiss = raw == null || !Number.isFinite(Number(raw));
    return { missing: isMiss, value: isMiss ? 0 : Number(raw), prev: null, diff: null, rate: null, margin: null, quality: "", dropship: null };
  };
  const qText = { confirmed: "已核实", estimated: "暂估", incomplete: "缺数", na: "" };
  const defs = [
    { key: "revenue",                label: "主营业务收入",       accent: "accent-blue",   higherGood: true,  isBalance: false },
    { key: "operating_gross_profit", label: "经营毛利",           accent: "accent-indigo", higherGood: true,  isBalance: false, marginLbl: "毛利率" },
    { key: "operating_net_profit",   label: "经营核算净利",       accent: "hero",          higherGood: true,  isBalance: false, marginLbl: "净利率" },
    { key: "total_cogs",             label: "结转成本",           accent: "accent-amber",  higherGood: false, isBalance: false },
    { key: "ad_spend",               label: "广告实际消耗",       accent: "accent-amber",  higherGood: false, isBalance: false },
    { key: "operating_expense",      label: "期间费用与摊销",     accent: "accent-slate",  higherGood: false, isBalance: false },
    { key: "receivables_total",      label: "应收未收余额",       accent: "accent-blue",   higherGood: null,  isBalance: true },
    { key: "payables_total",         label: "应付未付（含代发）", accent: "accent-red",    higherGood: false, isBalance: true },
    { key: "inventory_value",        label: "当前库存货值",       accent: "accent-green",  higherGood: null,  isBalance: true },
  ];
  const prevLbl = prevMonth ? `较 ${prevMonth}` : "较上月";
  box.innerHTML = `<div class="lg-kpis lg-ov-kpis">${defs.map((d) => {
    const m = unpack(k[d.key]);
    const isHero = d.accent === "hero";
    const cardCls = isHero ? (m.value >= 0 ? "hero-pos" : "hero-neg") : d.accent;
    const valCls = isHero ? (m.missing ? "" : (m.value >= 0 ? "pos" : "neg")) : "";
    const valTxt = m.missing ? "—" : lgMoney(m.value);
    let deltaPill = "";
    let subParts = [];
    if (d.isBalance) {
      deltaPill = `<span class="lg-delta-pill flat">时点余额</span>`;
      subParts.push(m.dropship != null
        ? `含代发应付 ${lgMoney(m.dropship)} · 实时未结清`
        : "当前实时结存口径");
    } else if (m.missing) {
      deltaPill = `<span class="lg-delta-pill flat">暂无数据</span>`;
      subParts.push("接口未返回该指标");
    } else if (m.diff != null) {
      const up = m.diff > 0.005;
      const down = m.diff < -0.005;
      const arrow = up ? "↑" : (down ? "↓" : "→");
      let tone = "flat";
      if (d.higherGood === true) tone = up ? "good" : (down ? "bad" : "flat");
      else if (d.higherGood === false) tone = down ? "good" : (up ? "bad" : "flat");
      const rateTxt = m.rate != null && Number.isFinite(m.rate)
        ? `${m.rate > 0 ? "+" : ""}${m.rate.toFixed(1)}%`
        : (up || down ? lgCompactMoney(m.diff) : "0.0%");
      deltaPill = `<span class="lg-delta-pill ${tone}">${arrow} ${esc(rateTxt)}</span>`;
      if (d.marginLbl && m.margin != null) subParts.push(`${d.marginLbl} ${m.margin.toFixed(1)}%`);
      if (m.quality && qText[m.quality]) subParts.push(qText[m.quality]);
      subParts.push(`${prevLbl} ${lgSignedMoney(m.diff)}`);
    } else {
      deltaPill = `<span class="lg-delta-pill flat">暂无环比</span>`;
      if (d.marginLbl && m.margin != null) subParts.push(`${d.marginLbl} ${m.margin.toFixed(1)}%`);
      subParts.push(m.prev != null ? `上月 ${lgMoney(m.prev)}` : "无上月基数");
    }
    return `<div class="lg-kpi ${cardCls}">
      <div class="lg-kpi-top">
        <span class="lg-kpi-label">${esc(d.label)}</span>
        ${deltaPill}
      </div>
      <div class="lg-kpi-val ${valCls}">${valTxt}</div>
      <div class="lg-kpi-sub"><span>${esc(subParts.join(" · "))}</span></div>
    </div>`;
  }).join("")}</div>`;
}

function lgRenderOvCashCheck(cc) {
  const box = $("lgOvCashCheck");
  if (!box) return;
  if (!cc) { box.innerHTML = ""; return; }
  const payQ = String(cc.payment_quality || "na");
  const qCls = payQ === "incomplete" ? "q-incomplete" : (payQ === "warning" ? "q-warning" : (payQ === "confirmed" ? "q-confirmed" : ""));
  const covRate = cc.purchase_coverage_rate != null ? Number(cc.purchase_coverage_rate) : null;
  const covTxt = covRate != null ? `${covRate.toFixed(1)}%` : "—";
  const covBadgeCls = covRate == null ? "q-na" : (covRate < 80 ? "q-incomplete" : (covRate < 95 ? "q-estimated" : "q-confirmed"));
  const p2c = cc.purchase_to_cogs_ratio != null ? `${Number(cc.purchase_to_cogs_ratio).toFixed(1)}%` : "—";
  const mp = cc.management_profit != null ? Number(cc.management_profit) : null;
  const mpIncomplete = payQ === "incomplete";
  box.innerHTML = `<div class="lg-cash-check ${qCls}">
    <div class="lg-cc-items">
      <span style="font-weight:700;color:var(--text);">资金与采货实付核对</span>
      <span class="lg-cc-item">采货/包材实付 <strong>${lgMoney(cc.goods_purchase || 0)}</strong></span>
      <span class="lg-cc-item">采货登记覆盖率 <span class="lg-q-badge ${covBadgeCls}">${esc(covTxt)}</span></span>
      <span class="lg-cc-item">采货/商品成本比 <strong>${esc(p2c)}</strong></span>
      <span class="lg-cc-item">管理账实付结余 <strong class="${mpIncomplete ? "is-muted" : ""}">${mp != null ? lgMoney(mp) : "—"}</strong>${mpIncomplete ? ` <span class="hint">（仅核对，非净利润）</span>` : ""}</span>
    </div>
    ${cc.warning ? `<span class="lg-cc-warn">⚠ ${esc(cc.warning)}</span>` : ""}
  </div>`;
}

function lgRenderOvTrend(trend, curMonth) {
  const box = $("lgOvTrendBox");
  if (!box) return;
  const list = Array.isArray(trend) ? trend.slice(-6) : [];
  if (!list.length) {
    box.innerHTML = `<div class="lg-empty" style="padding:26px 14px;"><div class="lg-empty-sub">暂无近 6 个月趋势数据</div></div>`;
    return;
  }
  const getNet = (t) => Number(t.operating_net_profit != null ? t.operating_net_profit : (t.management_profit || 0));
  const posVals = list.flatMap((t) => [
    Math.max(0, Number(t.revenue || 0)),
    Math.max(0, Number(t.operating_gross_profit || 0)),
    Math.max(0, getNet(t)),
  ]);
  const negVals = list.flatMap((t) => [
    Math.max(0, -Number(t.operating_gross_profit || 0)),
    Math.max(0, -getNet(t)),
  ]);
  const maxPos = Math.max(1, ...posVals);
  const maxNeg = Math.max(0, ...negVals);
  const hasNeg = maxNeg > 0.005;
  const totalPx = 120;
  const posPx = hasNeg ? Math.max(76, Math.round(totalPx * (maxPos / (maxPos + maxNeg)))) : totalPx;
  const negPx = hasNeg ? Math.max(24, totalPx - posPx) : 0;
  const scalePos = (v) => (v <= 0.005 ? 0 : Math.max(2, Math.round((v / maxPos) * (posPx - 14))));
  const scaleNeg = (v) => (v <= 0.005 || !hasNeg ? 0 : Math.max(2, Math.round((v / maxNeg) * (negPx - 14))));

  const barSlot = (v, cls, isNegSlot, titleVal) => {
    const absV = Math.abs(v);
    const h = isNegSlot ? scaleNeg(absV) : scalePos(absV);
    const showTxt = absV > 0.005 ? lgCompactMoney(isNegSlot ? -absV : absV) : "";
    return `<div class="lg-trend-bar-wrap${isNegSlot ? " neg" : ""}">
      ${!isNegSlot ? `<span class="lg-trend-val"${cls === "prf-pos" ? ' style="color:var(--green);"' : ""}>${showTxt}</span>` : ""}
      <div class="lg-trend-bar ${cls}" style="height:${h}px;" title="${esc(titleVal)}"></div>
      ${isNegSlot ? `<span class="lg-trend-val" style="color:var(--red);">${showTxt}</span>` : ""}
    </div>`;
  };

  box.innerHTML = `<div class="lg-trend-wrap">
    <div class="lg-trend-chart" style="grid-template-columns:repeat(${list.length}, minmax(0, 1fr));">
      ${list.map((t) => {
        const rev = Number(t.revenue || 0);
        const gp = Number(t.operating_gross_profit || 0);
        const net = getNet(t);
        const mg = Math.abs(rev) > 0.005
          ? `${(t.operating_margin != null ? Number(t.operating_margin) : (net / rev) * 100).toFixed(1)}%`
          : "—";
        const isCur = t.month === curMonth;
        const tip = `${t.month}\n主营收入：${lgMoney(rev)}\n经营毛利：${lgMoney(gp)}\n经营核算净利：${lgMoney(net)} (${mg})\n点击切换到该月`;
        return `<div class="lg-trend-col${isCur ? " is-cur" : ""}" onclick="lgSelectOvMonth('${esc(t.month)}')" title="${esc(tip)}">
          <div class="lg-trend-plot">
            <div class="lg-trend-pos-zone" style="height:${posPx}px;">
              ${barSlot(Math.max(0, rev), "rev", false, `主营收入 ${lgMoney(rev)}`)}
              ${barSlot(Math.max(0, gp), "gp", false, `经营毛利 ${lgMoney(gp)}`)}
              ${barSlot(Math.max(0, net), "prf-pos", false, `经营核算净利 ${lgMoney(net)}`)}
            </div>
            <div class="lg-trend-axis"></div>
            ${hasNeg ? `<div class="lg-trend-neg-zone" style="height:${negPx}px;">
              ${barSlot(0, "rev", true, "")}
              ${barSlot(Math.max(0, -gp), "prf-neg", true, `经营毛利 ${lgMoney(gp)}`)}
              ${barSlot(Math.max(0, -net), "prf-neg", true, `经营核算净利 ${lgMoney(net)}`)}
            </div>` : ""}
          </div>
          <div class="lg-trend-x">${esc((t.month || "").slice(2))}</div>
          <div class="lg-trend-margin" style="color:${Math.abs(rev) <= 0.005 ? "var(--muted)" : (net >= 0 ? "var(--green)" : "var(--red)")};">${mg}</div>
        </div>`;
      }).join("")}
    </div>
    <div class="hint" style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;">
      <span>点击任意月份柱状区即可切换到该月总览（真实零轴比例，0 值不画柱）</span>
      <span>下方百分比为经营核算净利率（无营收显示 —）</span>
    </div>
  </div>`;
}

function lgRenderOvWhContrib(rows, activeWh) {
  const box = $("lgOvWhContribBox");
  const hint = $("lgOvWhContribHint");
  if (!box) return;
  const list = Array.isArray(rows) ? rows : [];
  if (hint) {
    hint.innerHTML = activeWh && activeWh !== "all"
      ? `<button type="button" class="btn-link" onclick="lgSelectOvWh('all')">返回全公司合并 →</button>`
      : "点击分仓行下钻查看单仓";
  }
  if (!list.length) {
    box.innerHTML = `<div class="lg-empty" style="padding:26px 14px;"><div class="lg-empty-sub">本月暂无分仓贡献明细</div></div>`;
    return;
  }
  const qLbl = { confirmed: ["已核实", "q-confirmed"], estimated: ["暂估", "q-estimated"], incomplete: ["缺数", "q-incomplete"], failed: ["异常", "q-failed"], na: ["—", "q-na"] };
  const sum = list.reduce((a, r) => {
    a.rev += Number(r.revenue || 0);
    a.gp += Number(r.operating_gross_profit != null ? r.operating_gross_profit : (r.gross_profit || 0));
    a.ad += Number(r.ad_spend || 0);
    a.exp += Number(r.operating_expense || 0);
    a.rd += Number(r.recon_diff || 0);
    a.net += Number(r.operating_net_profit != null ? r.operating_net_profit : (r.management_profit || 0));
    return a;
  }, { rev: 0, gp: 0, ad: 0, exp: 0, rd: 0, net: 0 });
  const pct = (v, b) => Math.abs(b) > 0.005 ? `${((v / b) * 100).toFixed(1)}%` : "—";
  box.innerHTML = `<div class="table-wrap"><table class="table">
    <thead><tr>
      <th>分仓</th>
      <th class="num">收入</th>
      <th class="num">毛利率</th>
      <th class="num">经营毛利</th>
      <th class="num">广告</th>
      <th class="num">期间费用</th>
      <th class="num">估实调差</th>
      <th class="num">经营核算净利</th>
      <th class="num">净利率</th>
      <th>状态</th>
    </tr></thead>
    <tbody>${list.map((w) => {
      const rev = Number(w.revenue || 0);
      const gp = Number(w.operating_gross_profit != null ? w.operating_gross_profit : (w.gross_profit || 0));
      const rd = Number(w.recon_diff || 0);
      const net = Number(w.operating_net_profit != null ? w.operating_net_profit : (w.management_profit || 0));
      const gmTxt = w.gross_margin != null && Math.abs(rev) > 0.005 ? `${Number(w.gross_margin).toFixed(1)}%` : pct(gp, rev);
      const nmTxt = w.net_margin != null && Math.abs(rev) > 0.005 ? `${Number(w.net_margin).toFixed(1)}%` : pct(net, rev);
      const qs = qLbl[String(w.quality_status || "na")] || qLbl.na;
      const isAct = w.warehouse_key === activeWh;
      const canDrill = w.warehouse_key && w.warehouse_key !== "hq" && w.warehouse_key !== "unallocated";
      return `<tr class="${canDrill ? "lg-wh-row" : ""}${isAct ? " is-active" : ""}" ${canDrill ? `onclick="lgSelectOvWh('${esc(w.warehouse_key)}')" title="点击查看 ${esc(w.warehouse_name)} 单仓总览"` : ""}>
        <td><strong>${esc(w.warehouse_name || w.warehouse_key)}</strong></td>
        <td class="num lg-num">${lgMoney(rev)}</td>
        <td class="num lg-num muted">${gmTxt}</td>
        <td class="num lg-num">${lgMoney(gp)}</td>
        <td class="num lg-num">${lgMoney(w.ad_spend || 0)}</td>
        <td class="num lg-num">${lgMoney(w.operating_expense || 0)}</td>
        <td class="num lg-num" style="color:${Math.abs(rd) < 0.005 ? "var(--muted)" : (rd > 0 ? "var(--red)" : "var(--green)")};">${Math.abs(rd) < 0.005 ? "—" : lgSignedMoney(rd)}</td>
        <td class="num lg-num" style="font-weight:700;color:${net >= 0 ? "var(--green)" : "var(--red)"};">${lgMoney(net)}</td>
        <td class="num lg-num" style="color:${Math.abs(rev) <= 0.005 ? "var(--muted)" : (net >= 0 ? "var(--green)" : "var(--red)")};">${nmTxt}</td>
        <td><span class="lg-q-badge ${qs[1]}">${qs[0]}</span></td>
      </tr>`;
    }).join("")}</tbody>
    <tfoot><tr>
      <td><strong>合计</strong></td>
      <td class="num lg-num"><strong>${lgMoney(sum.rev)}</strong></td>
      <td class="num lg-num muted"><strong>${pct(sum.gp, sum.rev)}</strong></td>
      <td class="num lg-num"><strong>${lgMoney(sum.gp)}</strong></td>
      <td class="num lg-num"><strong>${lgMoney(sum.ad)}</strong></td>
      <td class="num lg-num"><strong>${lgMoney(sum.exp)}</strong></td>
      <td class="num lg-num"><strong>${Math.abs(sum.rd) < 0.005 ? "—" : lgSignedMoney(sum.rd)}</strong></td>
      <td class="num lg-num" style="color:${sum.net >= 0 ? "var(--green)" : "var(--red)"};"><strong>${lgMoney(sum.net)}</strong></td>
      <td class="num lg-num" style="color:${Math.abs(sum.rev) <= 0.005 ? "var(--muted)" : (sum.net >= 0 ? "var(--green)" : "var(--red)")};"><strong>${pct(sum.net, sum.rev)}</strong></td>
      <td></td>
    </tr></tfoot>
  </table></div>`;
}

async function lgLoadOverview() {
  const ym = ($("lgOvMonth") && $("lgOvMonth").value) || lgDefaultMonth();
  const wh = ($("lgOvWh") && $("lgOvWh").value) || "all";
  lgRenderOvWhPills(wh);
  const seq = ++LG_OV_SEQ;

  if ($("lgOvKpis")) {
    $("lgOvKpis").innerHTML = `<div class="card" style="text-align:center;padding:30px 16px;color:var(--muted);">正在汇总 <strong>${esc(ym)}</strong> 经营总览…</div>`;
  }
  lgLoadAging();

  try {
    const d = await api(`/api/report/overview?month=${encodeURIComponent(ym)}&wh=${encodeURIComponent(wh)}`);
    if (seq !== LG_OV_SEQ) return;
    LG_OV_DATA = d;
    const hSum = (d.health && d.health.summary) || {};
    LG_HEALTH_OPEN = Number(hSum.critical || 0) > 0;
    if ($("lgOvMetaBox")) $("lgOvMetaBox").innerHTML = lgRenderMetaBanner(d.meta);
    lgRenderOvHealth(d.health, d.month || ym, wh);
    lgRenderOvKpis(d.kpis, d.previous_month || d.prev_month);
    lgRenderOvCashCheck(d.cash_check);
    lgRenderOvTrend(d.trend, d.month || ym);
    lgRenderOvWhContrib(d.warehouse_contributions, wh);
  } catch (e) {
    if (seq !== LG_OV_SEQ) return;
    if ($("lgOvMetaBox")) $("lgOvMetaBox").innerHTML = "";
    if ($("lgOvHealthBox")) $("lgOvHealthBox").innerHTML = "";
    if ($("lgOvKpis")) $("lgOvKpis").innerHTML = `<div class="lg-banner warn">经营总览加载失败：${esc(e.message)}</div>`;
    if ($("lgOvCashCheck")) $("lgOvCashCheck").innerHTML = "";
    if ($("lgOvTrendBox")) $("lgOvTrendBox").innerHTML = `<div class="hint">暂无数据</div>`;
    if ($("lgOvWhContribBox")) $("lgOvWhContribBox").innerHTML = `<div class="hint">暂无数据</div>`;
  }
}

function lgSetAgingDir(dir) {
  LG_AGING_DIR = dir === "receivable" ? "receivable" : "payable";
  LG_AGING_EXPANDED.clear();
  document.querySelectorAll("#lgAgingDirSeg .lg-mode-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.dir === LG_AGING_DIR);
  });
  lgLoadAging();
}

function lgToggleAgingRow(idx) {
  if (LG_AGING_EXPANDED.has(idx)) LG_AGING_EXPANDED.delete(idx);
  else LG_AGING_EXPANDED.add(idx);
  lgRenderAgingTable();
}

async function lgLoadAging() {
  const ym = ($("lgOvMonth") && $("lgOvMonth").value) || lgDefaultMonth();
  const wh = ($("lgOvWh") && $("lgOvWh").value) || "all";
  const curYm = lgDefaultMonth();
  const asOf = ym >= curYm ? new Date().toISOString().slice(0, 10) : lgMonthLastDay(ym);
  const seq = ++LG_AGING_SEQ;
  const tblBox = $("lgAgingTableBox");
  if (tblBox) tblBox.innerHTML = `<div class="hint" style="padding:14px 0;">正在计算账龄分布…</div>`;
  try {
    const d = await api(`/api/report/aging?as_of=${encodeURIComponent(asOf)}&wh=${encodeURIComponent(wh)}&direction=${encodeURIComponent(LG_AGING_DIR)}&include_dropship=1`);
    if (seq !== LG_AGING_SEQ) return;
    // 兼容两种返回结构：{ buckets, rows:[{items}] } 或 { summary, counterparties, items }
    const sumObj = d.summary || {};
    const buckets = d.buckets || sumObj;
    const total = d.total != null ? Number(d.total) : Number(sumObj.total || 0);
    const count = d.count != null ? Number(d.count) : Number(sumObj.count || 0);
    let rows = [];
    if (Array.isArray(d.rows)) {
      rows = d.rows;
    } else if (Array.isArray(d.counterparties)) {
      const itemsByCp = new Map();
      (d.items || []).forEach((it) => {
        const cp = it.counterparty || "未填往来方";
        if (!itemsByCp.has(cp)) itemsByCp.set(cp, []);
        itemsByCp.get(cp).push(it);
      });
      rows = d.counterparties.map((c) => ({
        ...c,
        items: Array.isArray(c.items) ? c.items : (itemsByCp.get(c.counterparty || "未填往来方") || []),
      }));
    }
    LG_AGING_DATA = { ...d, buckets, total, count, rows };
    LG_AGING_EXPANDED.clear();
    const hint = $("lgAgingAsOfHint");
    if (hint) {
      hint.textContent = `截至 ${d.as_of || asOf} · 共 ${count} 笔 · 合计 ${lgMoney(total)}`;
      if (d.days_basis_note) hint.title = d.days_basis_note;
    }
    lgRenderAgingBuckets();
    lgRenderAgingTable();
  } catch (e) {
    if (seq !== LG_AGING_SEQ) return;
    LG_AGING_DATA = null;
    if ($("lgAgingBuckets")) $("lgAgingBuckets").innerHTML = "";
    if (tblBox) tblBox.innerHTML = `<div class="lg-banner warn">账龄数据加载失败：${esc(e.message)}</div>`;
  }
}

function lgRenderAgingBuckets() {
  const box = $("lgAgingBuckets");
  if (!box || !LG_AGING_DATA) return;
  const b = LG_AGING_DATA.buckets || {};
  const tot = Math.max(Number(LG_AGING_DATA.total || 0), 0);
  const pct = (v) => tot > 0 ? `${((Number(v || 0) / tot) * 100).toFixed(1)}%` : "0.0%";
  const d07 = Number(b.d0_7 || 0);
  const d830 = Number(b.d8_30 || 0);
  const d3160 = Number(b.d31_60 || 0);
  const d60p = Number(b.d60_plus || 0);
  box.innerHTML = `<div class="lg-aging-buckets">
    <div class="lg-aging-bucket">
      <div class="lg-aging-b-lbl">0–7 天（近期）</div>
      <div class="lg-aging-b-val">${lgMoney(d07)}</div>
      <div class="lg-aging-b-sub">占比 ${pct(d07)}</div>
    </div>
    <div class="lg-aging-bucket">
      <div class="lg-aging-b-lbl">8–30 天（月内）</div>
      <div class="lg-aging-b-val">${lgMoney(d830)}</div>
      <div class="lg-aging-b-sub">占比 ${pct(d830)}</div>
    </div>
    <div class="lg-aging-bucket${d3160 > 0.01 ? " is-warn" : ""}">
      <div class="lg-aging-b-lbl">31–60 天（关注）</div>
      <div class="lg-aging-b-val" style="color:${d3160 > 0.01 ? "var(--amber)" : ""};">${lgMoney(d3160)}</div>
      <div class="lg-aging-b-sub">占比 ${pct(d3160)}</div>
    </div>
    <div class="lg-aging-bucket${d60p > 0.01 ? " is-danger" : ""}">
      <div class="lg-aging-b-lbl">60 天以上（超期重点）</div>
      <div class="lg-aging-b-val" style="color:${d60p > 0.01 ? "var(--red)" : ""};">${lgMoney(d60p)}</div>
      <div class="lg-aging-b-sub">占比 ${pct(d60p)}</div>
    </div>
  </div>`;
}

function lgRenderAgingTable() {
  const box = $("lgAgingTableBox");
  if (!box || !LG_AGING_DATA) return;
  const kw = (($("lgAgingSearch") && $("lgAgingSearch").value) || "").trim().toLowerCase();
  const allRows = LG_AGING_DATA.rows || [];
  const rows = kw
    ? allRows.filter((r) => String(r.counterparty || "").toLowerCase().includes(kw))
    : allRows;
  if (!rows.length) {
    box.innerHTML = `<div class="lg-empty" style="padding:24px;">
      <div class="lg-empty-sub">${allRows.length ? "没有匹配的往来方" : `当前无未结清的${LG_AGING_DIR === "payable" ? "应付（含代发）" : "应收"}款项`}</div>
    </div>`;
    return;
  }
  const kindLabel = {
    inbound: "采购入库", outbound: "销售出库", warehouse_in: "入仓送货",
    dropship: "代发账单", dropship_item: "代发账单", other_expense: "其他收支",
    otherexp: "其他收支", finance: "手工记账", ledger: "管理账",
  };
  let tbody = "";
  rows.forEach((r, idx) => {
    const isExp = LG_AGING_EXPANDED.has(idx);
    const items = r.items || [];
    tbody += `<tr class="lg-aging-row" onclick="lgToggleAgingRow(${idx})" title="点击${isExp ? "收起" : "展开"}原始单据明细">
      <td><strong>${esc(r.counterparty || "未填往来方")}</strong> <span class="hint" style="margin-left:4px;">${isExp ? "▾" : "▸"}</span></td>
      <td class="num lg-num">${r.count || items.length}</td>
      <td class="num lg-num">${Number(r.d0_7 || 0) ? lgMoney(r.d0_7) : "—"}</td>
      <td class="num lg-num">${Number(r.d8_30 || 0) ? lgMoney(r.d8_30) : "—"}</td>
      <td class="num lg-num" style="color:${Number(r.d31_60 || 0) > 0.01 ? "var(--amber)" : ""};">${Number(r.d31_60 || 0) ? lgMoney(r.d31_60) : "—"}</td>
      <td class="num lg-num" style="color:${Number(r.d60_plus || 0) > 0.01 ? "var(--red)" : ""};font-weight:${Number(r.d60_plus || 0) > 0.01 ? "700" : "400"};">${Number(r.d60_plus || 0) ? lgMoney(r.d60_plus) : "—"}</td>
      <td class="num lg-num" style="font-weight:700;">${lgMoney(r.total)}</td>
    </tr>`;
    if (isExp) {
      tbody += `<tr class="lg-aging-sub-row"><td colspan="7">
        <div class="lg-aging-subtable"><table class="table">
          <thead><tr><th>分仓</th><th>类型</th><th>单号</th><th>单据日期</th><th class="num">挂账天数</th><th class="num">未结金额</th></tr></thead>
          <tbody>${items.length ? items.map((it) => {
            const days = Number(it.days || 0);
            const dCls = days > 60 ? "lg-b-err" : (days > 30 ? "lg-b-warn" : "lg-b-muted");
            return `<tr>
              <td>${esc(it.warehouse_name || "—")}</td>
              <td><span class="lg-badge lg-b-muted">${esc(kindLabel[it.kind] || it.kind || "单据")}</span></td>
              <td class="lg-num">${esc(it.code || "—")}</td>
              <td class="lg-num">${esc(it.date || "—")}</td>
              <td class="num"><span class="lg-badge ${dCls}">${days} 天</span></td>
              <td class="num lg-num" style="font-weight:600;">${lgMoney(it.amount)}</td>
            </tr>`;
          }).join("") : `<tr><td colspan="6" class="empty">无原始单据明细</td></tr>`}</tbody>
        </table></div>
      </td></tr>`;
    }
  });
  box.innerHTML = `<div class="table-wrap"><table class="table">
    <thead><tr>
      <th>往来方（点击展开明细）</th>
      <th class="num">笔数</th>
      <th class="num">0–7 天</th>
      <th class="num">8–30 天</th>
      <th class="num">31–60 天</th>
      <th class="num">60 天+</th>
      <th class="num">合计未结</th>
    </tr></thead>
    <tbody>${tbody}</tbody>
  </table></div>`;
}

/* ==================== Tab 2: 新版月度管理利润表 ==================== */
function lgRenderProfitWhPills(activeKey) {
  const box = $("lgProfitWhPills");
  if (!box || !LG_META) return;
  const whs = (LG_META.scopes || []).filter((s) => s.key !== "hq");
  const list = [{ key: "all", name: "全公司合并（含总部）" }, ...whs];
  box.innerHTML = list.map((w) =>
    `<button type="button" class="lg-pill${w.key === activeKey ? " active" : ""}" onclick="lgSelectProfitWh('${esc(w.key)}')">${esc(w.name)}</button>`
  ).join("");
}

function lgSelectProfitWh(key) {
  if ($("lgProfitWh")) $("lgProfitWh").value = key;
  lgRenderProfitWhPills(key);
  lgLoadProfitStatement();
}

function lgSetProfitMode(mode) {
  LG_PROFIT_MODE = mode === "reconciled" ? "reconciled" : "decoupled";
  if ($("lgProfitModeSel")) $("lgProfitModeSel").value = LG_PROFIT_MODE;
  lgLoadProfitStatement();
}

async function lgSaveMonthAdjust(ym, wh) {
  const amtEl = $("lgAdjAmt");
  const rmkEl = $("lgAdjRemark");
  const amount = Number((amtEl && amtEl.value) || 0);
  if (Number.isNaN(amount)) return toast("请输入合法的存货估调金额");
  const remark = ((rmkEl && rmkEl.value) || "").trim();
  const btn = $("lgAdjSaveBtn");
  return ActionGuard.run(`lgMonthAdj:${ym}:${wh || "all"}`, async () => {
    try {
      await api("/api/ledger/month-adjust", "POST", { month: ym, warehouse_key: wh || "all", amount, remark });
      toast("已保存月底存货人工估调");
      lgLoadProfitStatement();
    } catch (e) {
      toast(e.message || "保存失败");
    }
  }, { btn });
}

async function lgLoadProfitStatement() {
  const ym = ($("lgProfitMonth") && $("lgProfitMonth").value) || lgDefaultMonth();
  const wh = ($("lgProfitWh") && $("lgProfitWh").value) || "all";
  if (!LG_ENTRY_ALL_MONTH && $("lgEntryMonth")) $("lgEntryMonth").value = ym;
  lgRenderProfitWhPills(wh);
  if ($("lgProfitModeSel")) $("lgProfitModeSel").value = LG_PROFIT_MODE;
  const box = $("lgProfitBox");
  if (!box) return;
  const seq = ++LG_PROFIT_SEQ;
  box.innerHTML = `<div class="card" style="text-align:center;padding:36px 20px;color:var(--muted);">正在核算 <strong>${esc(ym)}</strong> 管理利润表…</div>`;
  try {
    const d = await api(`/api/report/profit-statement?month=${encodeURIComponent(ym)}&wh=${encodeURIComponent(wh)}&include_ads=1&mode=${encodeURIComponent(LG_PROFIT_MODE)}`);
    if (seq !== LG_PROFIT_SEQ) return;
    const metaBannerHtml = lgRenderMetaBanner(d.meta);
    const op = d.operating || {};
    const fin = d.finance || {};
    const cmp = d.comparison || {};
    const rec = d.reconciliations || {};
    const inv = d.inventory_loss || {};
    const ads = d.ads || {};
    const exp = d.expenses || {};
    const memo = d.excluded_memo || {};

    const rev = Number(op.revenue || 0);
    const adDetailHtml = ads.has_local_data
      ? `<details class="lg-pl-details"><summary>查看渠道与店铺拆解（${Object.entries(ads.by_channel || {}).map(([k, v]) => `${(LG_CHANNEL_UI[k] && LG_CHANNEL_UI[k].text) || k} ${lgMoney(v)}`).join(" · ")}）</summary><div class="lg-pl-details-body">${(ads.by_account || []).map((a) =>
          `<div class="lg-pl-mini-row"><span>${esc(a.label)} <span class="hint">(${esc(a.warehouse_name)})</span></span><span class="lg-num">京准通 ${lgMoney(a.jzt)} · CPS ${lgMoney(a.cps)} · 合计 <strong>${lgMoney(a.total)}</strong></span></div>`
        ).join("")}</div></details>`
      : `<span class="hint">本地广告日表暂无本月数据 · <button class="btn-link" onclick="$('lgAdMonth').value='${esc(ym)}';lgSwitchTab('ads')">去同步 →</button></span>`;

    const periodDetailHtml = (exp.period_items || []).length
      ? `<details class="lg-pl-details"><summary>分仓 ${lgMoney(exp.period_wh)} + 总部 ${lgMoney(exp.period_hq)}（共 ${exp.period_items.length} 笔，点击展开）</summary><div class="lg-pl-details-body">${exp.period_items.slice(0, 40).map((it) =>
          `<div class="lg-pl-mini-row"><span>${esc(it.date)} · <strong>${esc(it.category)}</strong> <span class="hint">(${esc(it.warehouse_name)})</span>${it.remark ? " · " + esc(it.remark.slice(0, 24)) : ""}</span><span class="lg-num">${lgMoney(it.amount)}</span></div>`
        ).join("")}${exp.period_items.length > 40 ? `<div class="hint" style="text-align:center;">其余 ${exp.period_items.length - 40} 笔可 <button type="button" class="btn-link" onclick="lgOpenEntriesForMonth('${esc(ym)}','period_expense','${esc(wh)}')">在公司台账明细查看 →</button></div>` : ""}</div></details>`
      : `<span class="hint">本月无当期期间费用</span>`;

    const amortDetailHtml = (exp.amortized_items || []).length
      ? `<details class="lg-pl-details"><summary>查看 ${exp.amortized_items.length} 项在摊明细</summary><div class="lg-pl-details-body">${exp.amortized_items.map((a) =>
          `<div class="lg-pl-mini-row"><span><strong>${esc(a.category)}</strong> (${esc(a.amort_range)} · ${esc(a.warehouse_name)})</span><span class="lg-num">原额 ${lgMoney(a.original_amount)} → 本月摊 <strong>${lgMoney(a.month_share)}</strong></span></div>`
        ).join("")}</div></details>`
      : `<span class="hint">本月无跨期待摊费用</span>`;

    const cats = exp.period_by_category || [];
    const maxCat = cats.length ? Math.max(...cats.map((c) => Number(c.amount || 0)), 1) : 1;
    const catBarsHtml = cats.length
      ? `<div class="lg-bars">${cats.slice(0, 8).map((c) => {
          const w = Math.max(3, (Number(c.amount || 0) / maxCat) * 100).toFixed(1);
          const share = exp.period_total > 0 ? ((Number(c.amount || 0) / exp.period_total) * 100).toFixed(1) : "0.0";
          return `<div class="lg-bar-row">
            <div class="lg-bar-top">
              <span><strong>${esc(c.category)}</strong></span>
              <span class="lg-num"><strong>${lgMoney(c.amount)}</strong> <span class="hint">(${share}%)</span></span>
            </div>
            <div class="lg-bar-track"><div class="lg-bar-fill" style="width:${w}%;background:var(--indigo);"></div></div>
          </div>`;
        }).join("")}</div>`
      : `<div class="hint" style="padding:14px 0;">本月暂无期间费用支出</div>`;

    const exclCats = memo.by_category || [];
    const exclHtml = exclCats.length
      ? exclCats.map((x) => `<div class="lg-pl-mini-row" style="padding:6px 0;border-bottom:1px solid var(--border-light);">
          <span><span class="lg-badge lg-b-asset">不进利润</span> ${esc(x.category)}</span>
          <strong class="lg-num">${lgMoney(x.amount)}</strong>
        </div>`).join("")
      : `<div class="hint" style="padding:10px 0;">本月无押金/广告充值等资产划转项</div>`;

    /* ---------- 默认：解耦财务实付口径 ---------- */
    if ((d.mode || "decoupled") !== "reconciled") {
      const fNet = Number(fin.net_profit || 0);
      const fMargin = Number(fin.net_margin || 0);
      const gpTotal = Number(fin.goods_purchase_total || 0);
      const logAct = Number(fin.logistics_actual || 0);
      const labAct = Number(fin.labor_actual || 0);
      const brushCost = Number(fin.brush_cost || 0);
      const defInc = Number(fin.defect_recovery || 0);
      const adjAmt = Number(fin.inventory_adjust || 0);
      const adVal = Math.max(0, Number(fin.ad_spend || 0));
      const opexVal = Math.max(0, Number(exp.total_operating_expense || 0));
      const logSrcUi = LG_LOGISTICS_SRC_UI[fin.logistics_source] || LG_LOGISTICS_SRC_UI.unsettled;

      const warnHtml = (fin.warnings || []).map((w) =>
        `<div class="lg-banner warn" style="margin-bottom:10px;">⚠ <span>${esc(w)}</span></div>`
      ).join("");

      const baseRev = Math.max(rev, 1);
      const fulfillVal = Math.max(0, logAct + labAct);
      const wfGoods = Math.max(0, gpTotal);
      const wfBrush = Math.max(0, brushCost);
      const netPos = Math.max(0, fNet);
      const wfSum = Math.max(wfGoods + fulfillVal + wfBrush + adVal + opexVal + netPos, 1);
      const pct = (x) => ((x / baseRev) * 100).toFixed(1);
      const wPct = (x) => ((x / wfSum) * 100).toFixed(2);

      const gpDetailHtml = (fin.goods_purchase_items || []).length
        ? `<details class="lg-pl-details"><summary>共 ${fin.goods_purchase_items.length} 笔实付 · 点击展开（与入库单完全解耦）</summary><div class="lg-pl-details-body">${fin.goods_purchase_items.slice(0, 40).map((it) =>
            `<div class="lg-pl-mini-row"><span>${esc(it.date)} · <strong>${esc(it.category)}</strong> <span class="hint">(${esc(it.warehouse_name)})</span>${it.counterparty ? " · " + esc(it.counterparty) : ""}${it.remark ? " · " + esc(it.remark.slice(0, 20)) : ""}</span><span class="lg-num">${lgMoney(it.amount)}</span></div>`
          ).join("")}${fin.goods_purchase_items.length > 40 ? `<div class="hint" style="text-align:center;">其余 ${fin.goods_purchase_items.length - 40} 笔可 <button type="button" class="btn-link" onclick="lgOpenEntriesForMonth('${esc(ym)}','goods_purchase','${esc(wh)}')">在公司台账明细查看 →</button></div>` : ""}</div></details>`
        : `<span class="hint">尚未录入货款/包材/代发实付 · <button class="btn-link" onclick="lgSwitchTab('ai')">去随手记 →</button></span>`;

      const labDetailHtml = (fin.labor_items || []).length
        ? `<details class="lg-pl-details"><summary>共 ${fin.labor_items.length} 笔实发工资/人工（含分仓与总部）</summary><div class="lg-pl-details-body">${fin.labor_items.map((it) =>
            `<div class="lg-pl-mini-row"><span>${esc(it.date)} · <strong>${esc(it.category)}</strong> <span class="hint">(${esc(it.warehouse_name)} · ${esc(it.settle_month)})</span>${it.remark ? " · " + esc(it.remark.slice(0, 20)) : ""}</span><span class="lg-num">${lgMoney(it.amount)}</span></div>`
          ).join("")}</div></details>`
        : `<span class="hint">尚未录入本月实发工资/人工（运营估单参考 ${lgMoney(op.estimated_labor_cogs)}）</span>`;

      const logDetailHtml = `<span class="lg-badge ${logSrcUi.cls}">${esc(logSrcUi.text)}</span> ` +
        ((fin.logistics_source === "unsettled")
          ? `<span class="hint">运营估单参考 ${lgMoney(op.estimated_express_cogs)} · <button class="btn-link" onclick="$('lgExpMonth').value='${esc(ym)}';lgSwitchTab('reconcile')">去导京东账单 →</button></span>`
          : `<span class="hint">${fin.logistics_source === "express_bill" || fin.logistics_source === "express_bill_wh" ? "已按京东账单实付计入（不依赖出库估算）" : "未导京东账单，暂按台账实付计入"}</span>`) +
        ((fin.logistics_overlap_memo || []).map((ov) =>
          `<div class="hint" style="color:var(--amber);margin-top:4px;">🛡 ${esc(ov.note)}</div>`
        ).join(""));

      const defDetailHtml = (fin.defect_items || []).length
        ? `<details class="lg-pl-details"><summary>共 ${fin.defect_items.length} 笔残次品/其他收入（免填重量，直接增利）</summary><div class="lg-pl-details-body">${fin.defect_items.map((it) =>
            `<div class="lg-pl-mini-row"><span>${esc(it.date)} · ${esc(it.ref_product_name || it.category)} <span class="hint">(${esc(it.warehouse_name)})</span></span><span class="lg-num" style="color:var(--green);">+${lgMoney(it.amount)}</span></div>`
          ).join("")}</div></details>`
        : `<span class="hint">本月无残次品/其他变现收入</span>`;

      const gpCats = fin.goods_purchase_by_category || [];
      const maxGpCat = gpCats.length ? Math.max(...gpCats.map((c) => Number(c.amount || 0)), 1) : 1;
      const gpBarsHtml = gpCats.length
        ? `<div class="lg-bars" style="margin-bottom:14px;">${gpCats.slice(0, 6).map((c) => {
            const w = Math.max(3, (Number(c.amount || 0) / maxGpCat) * 100).toFixed(1);
            const share = gpTotal > 0 ? ((Number(c.amount || 0) / gpTotal) * 100).toFixed(1) : "0.0";
            return `<div class="lg-bar-row">
              <div class="lg-bar-top">
                <span><strong>${esc(c.category)}</strong></span>
                <span class="lg-num"><strong>${lgMoney(c.amount)}</strong> <span class="hint">(${share}%)</span></span>
              </div>
              <div class="lg-bar-track"><div class="lg-bar-fill" style="width:${w}%;background:#ea580c;"></div></div>
            </div>`;
          }).join("")}</div>`
        : "";

      const gapTotal = Number(cmp.gap_vs_operating || 0);
      const goodsGap = Number(cmp.goods_gap || 0);
      const logGap = Number(cmp.logistics_gap || 0);
      const labGap = Number(cmp.labor_gap || 0);
      const otherPack = Number(cmp.other_pack_cogs || 0);

      box.innerHTML = `
        ${metaBannerHtml}
        ${warnHtml}

        <div class="lg-kpis">
          <div class="lg-kpi accent-blue">
            <div class="lg-kpi-top"><span class="lg-kpi-label">主营业务收入</span><span class="lg-badge lg-b-hq">${op.order_count || 0} 单</span></div>
            <div class="lg-kpi-val">${lgMoney(rev)}</div>
            <div class="lg-kpi-sub"><span>残次/其他 +${lgMoney(defInc)}</span></div>
          </div>
          <div class="lg-kpi accent-amber">
            <div class="lg-kpi-top"><span class="lg-kpi-label">货款/包材/代发实付</span><span class="lg-badge lg-b-goods">解耦直记</span></div>
            <div class="lg-kpi-val">${lgMoney(gpTotal)}</div>
            <div class="lg-kpi-sub"><span>${(fin.goods_purchase_items || []).length} 笔 · 占营收 ${rev > 0 ? pct(gpTotal) : "0.0"}%</span></div>
          </div>
          <div class="lg-kpi accent-indigo">
            <div class="lg-kpi-top"><span class="lg-kpi-label">物流 + 人工实付</span><span class="lg-badge ${logSrcUi.cls}">${esc(logSrcUi.text)}</span></div>
            <div class="lg-kpi-val">${lgMoney(logAct + labAct)}</div>
            <div class="lg-kpi-sub"><span>物流 ${lgMoney(logAct)}</span><span>人工 ${lgMoney(labAct)}</span></div>
          </div>
          <div class="lg-kpi accent-amber">
            <div class="lg-kpi-top"><span class="lg-kpi-label">广告实际消耗</span><span class="lg-badge ${ads.has_local_data ? "lg-b-amort" : "lg-b-muted"}">${ads.has_local_data ? "本地日表" : "暂未同步"}</span></div>
            <div class="lg-kpi-val">${lgMoney(adVal)}</div>
            <div class="lg-kpi-sub"><span>仅算实际花费，不含预付充值</span></div>
          </div>
          <div class="lg-kpi accent-slate">
            <div class="lg-kpi-top"><span class="lg-kpi-label">期间费用 + 本月摊销</span></div>
            <div class="lg-kpi-val">${lgMoney(opexVal)}</div>
            <div class="lg-kpi-sub"><span>当期 ${lgMoney(exp.period_total)}</span><span>摊销 ${lgMoney(exp.amortized_total)}</span></div>
          </div>
          <div class="lg-kpi ${fNet >= 0 ? "hero-pos" : "hero-neg"}">
            <div class="lg-kpi-top"><span class="lg-kpi-label">本月财务实付净利</span><span class="lg-badge ${fNet >= 0 ? "lg-b-ok" : "lg-b-err"}">净利率 ${fMargin}%</span></div>
            <div class="lg-kpi-val ${fNet >= 0 ? "pos" : "neg"}">${lgMoney(fNet)}</div>
            <div class="lg-kpi-sub"><span>零库存表依赖 · 零重复扣减</span></div>
          </div>
        </div>

        ${rev > 0 ? `<div class="lg-waterfall">
          <div class="lg-wf-head">
            <span>每一元营收的真实去向结构（解耦财务口径 · ${esc(ym)}）</span>
            <span class="hint">按主营收入 ${lgMoney(rev)} 为基准</span>
          </div>
          <div class="lg-wf-bar">
            <div class="lg-wf-seg" style="width:${wPct(wfGoods)}%;background:#ea580c;" title="货款/包材/代发实付"></div>
            <div class="lg-wf-seg" style="width:${wPct(fulfillVal)}%;background:#64748b;" title="物流与人工实付"></div>
            ${wfBrush > 0 ? `<div class="lg-wf-seg" style="width:${wPct(wfBrush)}%;background:#94a3b8;" title="刷单结算成本"></div>` : ""}
            <div class="lg-wf-seg" style="width:${wPct(adVal)}%;background:#f59e0b;" title="广告实际消耗"></div>
            <div class="lg-wf-seg" style="width:${wPct(opexVal)}%;background:#6366f1;" title="期间费用与待摊"></div>
            ${netPos > 0 ? `<div class="lg-wf-seg" style="width:${wPct(netPos)}%;background:#10b981;" title="财务实付净利润"></div>` : ""}
          </div>
          <div class="lg-wf-legend">
            <span><i class="lg-wf-dot" style="background:#ea580c;"></i>货款/包材/代发 ${pct(wfGoods)}%（${lgMoney(wfGoods)}）</span>
            <span><i class="lg-wf-dot" style="background:#64748b;"></i>物流+人工 ${pct(fulfillVal)}%（${lgMoney(fulfillVal)}）</span>
            <span><i class="lg-wf-dot" style="background:#f59e0b;"></i>广告消耗 ${pct(adVal)}%（${lgMoney(adVal)}）</span>
            <span><i class="lg-wf-dot" style="background:#6366f1;"></i>期间+待摊 ${pct(opexVal)}%（${lgMoney(opexVal)}）</span>
            <span><i class="lg-wf-dot" style="background:${fNet >= 0 ? "#10b981" : "#ef4444"};"></i><strong>财务净利 ${fMargin}%（${lgMoney(fNet)}）</strong></span>
          </div>
        </div>` : ""}

        <div class="card">
          <div class="card-head compact">
            <h3>财务实付净利润桥（解耦库存 · 点击展开明细）</h3>
            <span class="hint">${esc((d.warehouse && d.warehouse.name) || "")} · ${esc(ym)}</span>
          </div>
          <div class="table-wrap"><table class="table lg-pl-table">
            <thead><tr><th>利润表项目</th><th class="amt">金额</th><th>口径与可展开明细</th></tr></thead>
            <tbody>
              <tr>
                <td><strong>一、主营业务收入</strong></td>
                <td class="amt"><strong>${lgMoney(rev)}</strong></td>
                <td class="hint">出库实收 + 入仓销售收入（共 ${op.order_count || 0} 单）</td>
              </tr>
              <tr>
                <td class="lg-pl-indent">加：残次品 / 其他变现收入</td>
                <td class="amt" style="color:${defInc > 0 ? "var(--green)" : ""};">${defInc > 0 ? "+" : ""}${lgMoney(defInc)}</td>
                <td>${defDetailHtml}</td>
              </tr>
              <tr>
                <td><strong>二、减：货款 / 包材 / 代发实付</strong></td>
                <td class="amt" style="color:${gpTotal > 0 ? "var(--red)" : ""};">-${lgMoney(gpTotal)}</td>
                <td>${gpDetailHtml}</td>
              </tr>
              <tr>
                <td><strong>三、减：物流 / 快递实付</strong></td>
                <td class="amt" style="color:${logAct > 0 ? "var(--red)" : ""};">-${lgMoney(logAct)}</td>
                <td>${logDetailHtml}</td>
              </tr>
              <tr>
                <td><strong>四、减：实发工资 / 人工支出</strong></td>
                <td class="amt" style="color:${labAct > 0 ? "var(--red)" : ""};">-${lgMoney(labAct)}</td>
                <td>${labDetailHtml}</td>
              </tr>
              ${brushCost !== 0 ? `<tr>
                <td class="lg-pl-indent">减：刷单结算成本</td>
                <td class="amt" style="color:var(--red);">-${lgMoney(brushCost)}</td>
                <td class="hint">来自出库单据刷单成本口径</td>
              </tr>` : ""}
              <tr>
                <td><strong>五、减：广告实际消耗</strong>（京准通 + CPS + 线下）</td>
                <td class="amt" style="color:${adVal > 0 ? "var(--red)" : ""};">-${lgMoney(adVal)}</td>
                <td>${adDetailHtml}</td>
              </tr>
              <tr>
                <td><strong>六、减：当期期间费用</strong></td>
                <td class="amt" style="color:${exp.period_total > 0 ? "var(--red)" : ""};">-${lgMoney(exp.period_total)}</td>
                <td>${periodDetailHtml}</td>
              </tr>
              <tr>
                <td class="lg-pl-indent">减：跨期待摊费用（本月分摊额）</td>
                <td class="amt" style="color:${exp.amortized_total > 0 ? "var(--red)" : ""};">-${lgMoney(exp.amortized_total)}</td>
                <td>${amortDetailHtml}</td>
              </tr>
              <tr>
                <td><strong>七、月底存货人工估调</strong>（可选，默认 ¥0.00）</td>
                <td class="amt" style="color:${adjAmt > 0 ? "var(--green)" : (adjAmt < 0 ? "var(--red)" : "")};">${lgSignedMoney(adjAmt)}</td>
                <td>
                  <div class="lg-adj-inline">
                    <input id="lgAdjAmt" type="number" step="0.01" value="${adjAmt}" placeholder="0.00" title="正数=月底囤货增加(增利)，负数=消耗旧库存(减利)" />
                    <input id="lgAdjRemark" type="text" value="${esc(fin.inventory_adjust_remark || "")}" placeholder="可选备注（如：月底多囤纸箱与干货）" />
                    <button type="button" class="btn sm secondary" id="lgAdjSaveBtn" onclick="lgSaveMonthAdjust('${esc(ym)}','${esc(wh)}')">保存估调</button>
                  </div>
                </td>
              </tr>
              <tr class="is-total${fNet < 0 ? " is-neg" : ""}">
                <td>八、本月财务实付净利润</td>
                <td class="amt" style="font-size:16px;color:${fNet >= 0 ? "var(--green)" : "var(--red)"};">${lgMoney(fNet)}</td>
                <td>净利率 <strong>${fMargin}%</strong> · 与库存入库/盘点彻底解耦，资产充值项已隔离</td>
              </tr>
            </tbody>
          </table></div>
        </div>

        <div class="card">
          <div class="card-head compact">
            <h3>🔍 双轨交叉核对（运营单品预估 vs 财务实付真实）</h3>
            <span class="hint">不用天天盘点，一眼看清隐性损耗 / 囤货波动 / 估单偏差</span>
          </div>
          <div class="lg-mirror-grid">
            <div class="lg-mirror-box">
              <div class="lg-mirror-lbl">运营单品预估参考净利（Track A）</div>
              <div class="lg-mirror-val">${lgMoney(cmp.operating_ref_net)}</div>
              <div class="lg-mirror-sub">毛利 ${lgMoney(op.gross_profit_estimated)} − 广告 ${lgMoney(adVal)} − 费用 ${lgMoney(opexVal)}</div>
            </div>
            <div class="lg-mirror-box">
              <div class="lg-mirror-lbl">财务实付净利润（Track B）</div>
              <div class="lg-mirror-val" style="color:${fNet >= 0 ? "var(--green)" : "var(--red)"};">${lgMoney(fNet)}</div>
              <div class="lg-mirror-sub">实付口径 · 含残次变现与存货估调</div>
            </div>
            <div class="lg-mirror-box highlight">
              <div class="lg-mirror-lbl">真实差额（财务 − 运营）</div>
              <div class="lg-mirror-val" style="color:${gapTotal >= 0 ? "var(--green)" : "var(--red)"};">${lgSignedMoney(gapTotal)}</div>
              <div class="lg-mirror-sub">${gapTotal < 0 ? "财务比运营少赚（多为损耗/涨价/囤货未调）" : (gapTotal > 0 ? "财务比运营多赚（多为消耗旧库存/待录成本）" : "双轨完全吻合")}</div>
            </div>
          </div>
          <div class="lg-mirror-gaps">
            <div class="lg-mirror-gap-item">
              <span class="hint">货品/包材差（损耗/采价/囤货）</span>
              <strong class="lg-num" style="color:${goodsGap >= 0 ? "var(--green)" : "var(--red)"};">${lgSignedMoney(goodsGap)}</strong>
            </div>
            <div class="lg-mirror-gap-item">
              <span class="hint">物流估实差（估单 − 实付）</span>
              <strong class="lg-num" style="color:${logGap >= 0 ? "var(--green)" : "var(--red)"};">${lgSignedMoney(logGap)}</strong>
            </div>
            <div class="lg-mirror-gap-item">
              <span class="hint">人工估实差（估单 − 实发）</span>
              <strong class="lg-num" style="color:${labGap >= 0 ? "var(--green)" : "var(--red)"};">${lgSignedMoney(labGap)}</strong>
            </div>
          </div>
          ${Math.abs(otherPack) > 0.01 ? `<div class="hint" style="margin-top:8px;">注：另有其他未归类打包成本项 ${lgSignedMoney(otherPack)}（满足 财务−运营 = 货品差 + 物流差 + 人工差 + 其他项）。</div>` : ""}
        </div>

        <div class="grid-2">
          <div class="card" style="margin-bottom:0;">
            <div class="card-head compact">
              <h3>货款/包材与期间费用构成</h3>
              <span class="hint">采购 ${lgMoney(gpTotal)} · 期间 ${lgMoney(exp.period_total)}</span>
            </div>
            ${gpBarsHtml}
            ${gpCats.length && cats.length ? `<div class="hint" style="margin-bottom:6px;font-weight:600;">当期期间费用（分仓 ${lgMoney(exp.period_wh)} · 总部 ${lgMoney(exp.period_hq)}）</div>` : ""}
            ${catBarsHtml}
          </div>
          <div class="card" style="margin-bottom:0;">
            <div class="card-head compact">
              <h3>已自动排除的资产 / 预付项备忘</h3>
              <strong class="lg-num" style="color:var(--primary);">${lgMoney(memo.asset_transfer_total)}</strong>
            </div>
            <div class="lg-banner info" style="margin-bottom:10px;">🛡 <span>押金、广告费充值、内部资金划转属于资产变动，已记录备查但<strong>绝不扣减本月利润</strong>。</span></div>
            ${exclHtml}
          </div>
        </div>`;
      return;
    }

    /* ---------- 兼容模式：旧版库存对冲口径 ---------- */
    const gpEst = Number(op.gross_profit_estimated || 0);
    const gpMargin = rev > 0 ? ((gpEst / rev) * 100).toFixed(1) : "0.0";
    const diffImpact = -(Number(rec.labor_diff || 0) + Number(rec.express_diff || 0));
    const netProfit = Number(d.net_profit || 0);
    const baseRev = Math.max(rev, 1);
    const effCogs = Math.max(0, Number(op.cogs || 0) + Number(op.brush_cost || 0) + Number(rec.labor_diff || 0) + Number(rec.express_diff || 0));
    const adVal = Math.max(0, Number(ads.spend_total || 0));
    const opexVal = Math.max(0, Number(exp.total_operating_expense || 0));
    const netPos = Math.max(0, netProfit);
    const wfSum = Math.max(effCogs + adVal + opexVal + netPos, 1);
    const pct = (x) => ((x / baseRev) * 100).toFixed(1);
    const wPct = (x) => ((x / wfSum) * 100).toFixed(2);

    const laborDetailHtml = (rec.labor_details || []).length
      ? `<details class="lg-pl-details"><summary>查看 ${rec.labor_details.length} 个仓人工核销明细</summary><div class="lg-pl-details-body">${rec.labor_details.map((x) =>
          `<div class="lg-pl-mini-row"><span>${esc(x.warehouse_name)}</span><span class="lg-num">实发 ${lgMoney(x.actual_labor)} vs 预估 ${lgMoney(x.estimated_labor)}（差 ${lgSignedMoney(x.diff_amount)}）</span></div>`
        ).join("")}</div></details>`
      : `<span class="hint">本月尚未录入打包实发工资，沿用系统预估</span>`;

    const expressDetailHtml = (rec.express_details || []).length
      ? `<details class="lg-pl-details"><summary>查看快递回冲明细（${rec.express_details[0].source === "express_bill" || rec.express_details[0].source === "express_bill_wh" ? "京东账单回冲" : "月结实付核销"}）</summary><div class="lg-pl-details-body">${rec.express_details.map((x) =>
          `<div class="lg-pl-mini-row"><span>${esc(x.month || ym)}</span><span class="lg-num">实付 ${lgMoney(x.actual_express)} vs 预估 ${lgMoney(x.system_estimated)}（差 ${lgSignedMoney(x.diff_amount)}）</span></div>`
        ).join("")}</div></details>`
      : `<span class="hint">尚未导入本月快递账单，沿用出库预估 · <button class="btn-link" onclick="$('lgExpMonth').value='${esc(ym)}';lgSwitchTab('reconcile')">去导入 →</button></span>`;

    const invDetailHtml = `残次品/其他收入 <strong style="color:var(--green);">+${lgMoney(inv.defect_recovery_income)}</strong> · 盘点已结转净亏 <strong style="color:var(--red);">-${lgMoney(inv.stock_loss_closed)}</strong>（${inv.closures_count || 0} 仓已结转）` +
      ((inv.defect_items || []).length ? `<details class="lg-pl-details"><summary>查看残次变现明细</summary><div class="lg-pl-details-body">${inv.defect_items.map((it) =>
        `<div class="lg-pl-mini-row"><span>${esc(it.date)} · ${esc(it.ref_product_name || it.category)} (${esc(it.warehouse_name)})</span><span class="lg-num" style="color:var(--green);">+${lgMoney(it.amount)}</span></div>`
      ).join("")}</div></details>` : "");

    box.innerHTML = `
      ${metaBannerHtml}
      <div class="lg-banner warn" style="margin-bottom:12px;">
        ⚠ <span>当前处于「<strong>旧版库存对冲口径</strong>」（依赖完整入库单、FIFO 结转及月末盘点结转），仅供历史对比参考。日常财务核算请切回「解耦财务口径（推荐）」。</span>
      </div>
      <div class="lg-kpis">
        <div class="lg-kpi accent-blue">
          <div class="lg-kpi-top"><span class="lg-kpi-label">主营业务收入</span><span class="lg-badge lg-b-hq">${op.order_count || 0} 单</span></div>
          <div class="lg-kpi-val">${lgMoney(op.revenue)}</div>
          <div class="lg-kpi-sub"><span>${esc((d.warehouse && d.warehouse.name) || "")}</span></div>
        </div>
        <div class="lg-kpi accent-indigo">
          <div class="lg-kpi-top"><span class="lg-kpi-label">业务预估毛利</span><span class="lg-badge lg-b-period">毛利率 ${gpMargin}%</span></div>
          <div class="lg-kpi-val">${lgMoney(op.gross_profit_estimated)}</div>
          <div class="lg-kpi-sub"><span>已扣商品/包材/估快递与人工</span></div>
        </div>
        <div class="lg-kpi ${diffImpact >= 0 ? "accent-green" : "accent-red"}">
          <div class="lg-kpi-top"><span class="lg-kpi-label">估实调差（人工+快递）</span><span class="lg-badge ${diffImpact >= 0 ? "lg-b-ok" : "lg-b-err"}">${diffImpact >= 0 ? "实付少于预估" : "实付高于预估"}</span></div>
          <div class="lg-kpi-val ${diffImpact > 0 ? "pos" : (diffImpact < 0 ? "neg" : "")}">${lgSignedMoney(diffImpact)}</div>
          <div class="lg-kpi-sub"><span>人工 ${lgSignedMoney(-rec.labor_diff)}</span><span>快递 ${lgSignedMoney(-rec.express_diff)}</span></div>
        </div>
        <div class="lg-kpi accent-amber">
          <div class="lg-kpi-top"><span class="lg-kpi-label">广告实际消耗</span><span class="lg-badge ${ads.has_local_data ? "lg-b-amort" : "lg-b-muted"}">${ads.has_local_data ? "本地日表" : "暂未同步"}</span></div>
          <div class="lg-kpi-val">${lgMoney(ads.spend_total)}</div>
          <div class="lg-kpi-sub"><span>仅算实际花费，不含预付充值</span></div>
        </div>
        <div class="lg-kpi accent-slate">
          <div class="lg-kpi-top"><span class="lg-kpi-label">期间费用 + 本月摊销</span></div>
          <div class="lg-kpi-val">${lgMoney(exp.total_operating_expense)}</div>
          <div class="lg-kpi-sub"><span>当期 ${lgMoney(exp.period_total)}</span><span>摊销 ${lgMoney(exp.amortized_total)}</span></div>
        </div>
        <div class="lg-kpi ${netProfit >= 0 ? "hero-pos" : "hero-neg"}">
          <div class="lg-kpi-top"><span class="lg-kpi-label">旧口径管理净利</span><span class="lg-badge ${netProfit >= 0 ? "lg-b-ok" : "lg-b-err"}">净利率 ${d.net_margin}%</span></div>
          <div class="lg-kpi-val ${netProfit >= 0 ? "pos" : "neg"}">${lgMoney(netProfit)}</div>
          <div class="lg-kpi-sub"><span>旧版库存对冲口径</span></div>
        </div>
      </div>

      ${rev > 0 ? `<div class="lg-waterfall">
        <div class="lg-wf-head">
          <span>每一元营收的去向结构（${esc(ym)}）</span>
          <span class="hint">按主营收入 ${lgMoney(rev)} 为基准</span>
        </div>
        <div class="lg-wf-bar">
          <div class="lg-wf-seg" style="width:${wPct(effCogs)}%;background:#64748b;" title="商品/包材/实际快递与人工成本"></div>
          <div class="lg-wf-seg" style="width:${wPct(adVal)}%;background:#f59e0b;" title="广告实际消耗"></div>
          <div class="lg-wf-seg" style="width:${wPct(opexVal)}%;background:#6366f1;" title="期间费用与待摊"></div>
          ${netPos > 0 ? `<div class="lg-wf-seg" style="width:${wPct(netPos)}%;background:#10b981;" title="管理净利润"></div>` : ""}
        </div>
        <div class="lg-wf-legend">
          <span><i class="lg-wf-dot" style="background:#64748b;"></i>履约与货品成本 ${pct(effCogs)}%（${lgMoney(effCogs)}）</span>
          <span><i class="lg-wf-dot" style="background:#f59e0b;"></i>广告消耗 ${pct(adVal)}%（${lgMoney(adVal)}）</span>
          <span><i class="lg-wf-dot" style="background:#6366f1;"></i>期间+待摊 ${pct(opexVal)}%（${lgMoney(opexVal)}）</span>
          <span><i class="lg-wf-dot" style="background:${netProfit >= 0 ? "#10b981" : "#ef4444"};"></i><strong>管理净利 ${d.net_margin}%（${lgMoney(netProfit)}）</strong></span>
        </div>
      </div>` : ""}

      <div class="card">
        <div class="card-head compact">
          <h3>月度管理利润桥明细（旧版库存对冲口径）</h3>
          <span class="hint">${esc((d.warehouse && d.warehouse.name) || "")} · ${esc(ym)}</span>
        </div>
        <div class="table-wrap"><table class="table lg-pl-table">
          <thead><tr><th>利润表项目</th><th class="amt">金额</th><th>口径与可展开明细</th></tr></thead>
          <tbody>
            <tr>
              <td><strong>一、主营业务收入</strong></td>
              <td class="amt"><strong>${lgMoney(op.revenue)}</strong></td>
              <td class="hint">出库实收 + 入仓销售收入（共 ${op.order_count || 0} 单）</td>
            </tr>
            <tr>
              <td class="lg-pl-indent">减：商品 FIFO / 包材 / 估单快递 / 估单人工 / 刷单</td>
              <td class="amt">-${lgMoney((op.cogs || 0) + (op.brush_cost || 0))}</td>
              <td class="hint">商品 ${lgMoney(op.goods_cogs)} · 包材 ${lgMoney(op.material_cogs)} · 估快递 ${lgMoney(op.estimated_express_cogs)} · 估人工 ${lgMoney(op.estimated_labor_cogs)} · 刷单 ${lgMoney(op.brush_cost)}</td>
            </tr>
            <tr class="is-sub">
              <td>= 业务预估毛利</td>
              <td class="amt">${lgMoney(op.gross_profit_estimated)}</td>
              <td class="hint">与运营单品毛利口径一致（毛利率 ${gpMargin}%）</td>
            </tr>
            <tr>
              <td><strong>二、估实调差</strong>：打包人工（实发 − 预估）</td>
              <td class="amt" style="color:${-rec.labor_diff > 0 ? "var(--green)" : (-rec.labor_diff < 0 ? "var(--red)" : "")};">${lgSignedMoney(-rec.labor_diff)}</td>
              <td>${laborDetailHtml}</td>
            </tr>
            <tr>
              <td class="lg-pl-indent">快递月结调差（实付 − 预估）</td>
              <td class="amt" style="color:${-rec.express_diff > 0 ? "var(--green)" : (-rec.express_diff < 0 ? "var(--red)" : "")};">${lgSignedMoney(-rec.express_diff)}</td>
              <td>${expressDetailHtml}</td>
            </tr>
            <tr class="is-sub">
              <td>= 调差后实际毛利</td>
              <td class="amt">${lgMoney(rec.gross_profit_adjusted)}</td>
              <td class="hint">消除快递与人工估实偏差后的经营毛利</td>
            </tr>
            <tr>
              <td><strong>三、库存净损耗</strong>（残次品变现 − 盘点已结转净亏）</td>
              <td class="amt" style="color:${inv.stock_net_impact > 0 ? "var(--green)" : (inv.stock_net_impact < 0 ? "var(--red)" : "")};">${lgSignedMoney(inv.stock_net_impact)}</td>
              <td>${invDetailHtml}</td>
            </tr>
            <tr>
              <td><strong>四、广告实际消耗</strong>（京准通 + CPS + 线下）</td>
              <td class="amt" style="color:${ads.spend_total > 0 ? "var(--red)" : ""};">-${lgMoney(ads.spend_total)}</td>
              <td>${adDetailHtml}</td>
            </tr>
            <tr>
              <td><strong>五、当期期间费用</strong></td>
              <td class="amt" style="color:${exp.period_total > 0 ? "var(--red)" : ""};">-${lgMoney(exp.period_total)}</td>
              <td>${periodDetailHtml}</td>
            </tr>
            <tr>
              <td class="lg-pl-indent">跨期待摊费用（本月分摊额）</td>
              <td class="amt" style="color:${exp.amortized_total > 0 ? "var(--red)" : ""};">-${lgMoney(exp.amortized_total)}</td>
              <td>${amortDetailHtml}</td>
            </tr>
            <tr class="is-total${netProfit < 0 ? " is-neg" : ""}">
              <td>六、旧口径管理净利润</td>
              <td class="amt" style="font-size:16px;color:${netProfit >= 0 ? "var(--green)" : "var(--red)"};">${lgMoney(netProfit)}</td>
              <td>净利率 <strong>${d.net_margin}%</strong> · 自动隔离历史旧表重复项与押金/充值资产项</td>
            </tr>
          </tbody>
        </table></div>
      </div>

      <div class="grid-2">
        <div class="card" style="margin-bottom:0;">
          <div class="card-head compact">
            <h3>当期期间费用构成（Top 类目）</h3>
            <span class="hint">分仓 ${lgMoney(exp.period_wh)} · 总部 ${lgMoney(exp.period_hq)}</span>
          </div>
          ${catBarsHtml}
        </div>
        <div class="card" style="margin-bottom:0;">
          <div class="card-head compact">
            <h3>已自动排除的资产 / 预付项备忘</h3>
            <strong class="lg-num" style="color:var(--primary);">${lgMoney(memo.asset_transfer_total)}</strong>
          </div>
          <div class="lg-banner info" style="margin-bottom:10px;">🛡 <span>押金、广告费充值、内部资金划转属于资产变动，已记录备查但<strong>绝不扣减本月利润</strong>。</span></div>
          ${exclHtml}
        </div>
      </div>`;
  } catch (e) {
    if (seq !== LG_PROFIT_SEQ) return;
    box.innerHTML = `<div class="lg-banner warn">加载失败：${esc(e.message)}</div>`;
  }
}

/* ==================== Tab 3: 台账明细 + 新增/编辑弹窗 + 历史迁移 ==================== */
function lgSyncAllMonthBtn() {
  const btn = $("lgEntryAllMonthBtn");
  const inp = $("lgEntryMonth");
  if (btn) btn.className = LG_ENTRY_ALL_MONTH ? "btn sm" : "btn sm secondary";
  if (inp) inp.style.opacity = LG_ENTRY_ALL_MONTH ? "0.45" : "1";
}

function lgToggleAllMonths() {
  LG_ENTRY_ALL_MONTH = !LG_ENTRY_ALL_MONTH;
  lgSyncAllMonthBtn();
  lgLoadEntries();
}

function lgSelectEntryNature(nature) {
  if ($("lgEntryNature")) $("lgEntryNature").value = nature || "";
  lgLoadEntries();
}

function lgDebouncedEntries() {
  clearTimeout(LG_ENTRY_DEBOUNCE);
  LG_ENTRY_DEBOUNCE = setTimeout(() => lgLoadEntries(), 220);
}

async function lgLoadEntries() {
  const ym = LG_ENTRY_ALL_MONTH ? "" : (($("lgEntryMonth") && $("lgEntryMonth").value) || "");
  const wh = ($("lgEntryScope") && $("lgEntryScope").value) || "";
  const src = ($("lgEntrySource") && $("lgEntrySource").value) || "";
  const nat = ($("lgEntryNature") && $("lgEntryNature").value) || "";
  const kw = ($("lgEntryKw") && $("lgEntryKw").value) || "";
  const qs = new URLSearchParams({ month: ym, warehouse_key: wh, source: src, nature: nat, keyword: kw });
  const box = $("lgEntryTable");
  if (!box) return;
  const seq = ++LG_ENTRY_SEQ;
  try {
    const d = await api("/api/ledger?" + qs.toString());
    if (seq !== LG_ENTRY_SEQ) return;
    const items = d.items || [];
    const sum = d.summary || {};
    items.forEach((r) => { LG_ENTRY_CACHE[r.id] = r; });

    // 渲染性质筛选胶囊
    const pillsBox = $("lgEntryNaturePills");
    if (pillsBox) {
      const byNat = sum.by_nature || [];
      const totalCnt = d.total_count || items.length;
      pillsBox.innerHTML = `<button type="button" class="lg-pill${!nat ? " active" : ""}" onclick="lgSelectEntryNature('')">全部性质 <span class="lg-pill-meta">${totalCnt}</span></button>` +
        byNat.map((n) => `<button type="button" class="lg-pill${nat === n.key ? " active" : ""}" onclick="lgSelectEntryNature('${esc(n.key)}')">${esc(n.label)} <span class="lg-pill-meta">${n.count} · ${lgMoney(n.amount)}</span></button>`).join("");
    }

    // 渲染顶部汇总 KPI（严格区分 asset_transfer 支出与收入，避免收入方向押金退回被错误从经营支出减去）
    const kpiBox = $("lgEntryKpis");
    if (kpiBox) {
      const assetObj = (sum.by_nature || []).find((x) => x.key === "asset_transfer");
      let assetExpense = 0;
      let assetIncome = 0;
      if (sum.asset_expense_total != null || sum.asset_income_total != null) {
        assetExpense = Number(sum.asset_expense_total || 0);
        assetIncome = Number(sum.asset_income_total || 0);
      } else if (assetObj && (assetObj.expense_amount != null || assetObj.income_amount != null)) {
        assetExpense = Number(assetObj.expense_amount || 0);
        assetIncome = Number(assetObj.income_amount || 0);
      } else {
        items.forEach((r) => {
          if (r.nature === "asset_transfer") {
            const a = Number(r.amount || 0);
            if (r.direction === "income") assetIncome += a;
            else assetExpense += a;
          }
        });
      }
      const effExpense = Math.max(0, Number(sum.expense_total || 0) - assetExpense);
      const effIncome = Math.max(0, Number(sum.income_total || 0) - assetIncome);
      const assetSub = assetIncome > 0
        ? `<span>支出 ${lgMoney(assetExpense)} · 收回 ${lgMoney(assetIncome)}</span>`
        : `<span>手续费合计 ${lgMoney(sum.fee_total || 0)}</span>`;
      kpiBox.innerHTML = `<div class="lg-kpis" style="margin-bottom:12px;">
        <div class="lg-kpi accent-blue"><div class="lg-kpi-label">筛选记录数</div><div class="lg-kpi-val">${d.total_count || 0} <span style="font-size:13px;font-weight:500;color:var(--muted);">笔</span></div><div class="lg-kpi-sub"><span>${ym ? esc(ym) : "全部月份"}</span></div></div>
        <div class="lg-kpi accent-indigo"><div class="lg-kpi-label">采购 / 人工 / 物流 / 费用支出</div><div class="lg-kpi-val">${lgMoney(effExpense)}</div><div class="lg-kpi-sub"><span>含货款/工资/物流/期间，不含押金与充值</span></div></div>
        <div class="lg-kpi accent-green"><div class="lg-kpi-label">残次品 / 其他收入</div><div class="lg-kpi-val pos">${lgSignedMoney(effIncome)}</div><div class="lg-kpi-sub"><span>免填重量 · 直接增利${assetIncome > 0 ? `（已剔除划转收回 ${lgMoney(assetIncome)}）` : ""}</span></div></div>
        <div class="lg-kpi accent-slate"><div class="lg-kpi-label">已排除资产 / 预付划转</div><div class="lg-kpi-val">${lgMoney(assetExpense + assetIncome)}</div><div class="lg-kpi-sub">${assetSub}</div></div>
      </div>`;
    }

    if (!items.length) {
      box.innerHTML = `<div class="lg-empty">
        <div class="lg-empty-title">当前筛选条件下暂无管理账记录</div>
        <div class="lg-empty-sub">可点「全部月份」查看历史记录，或点右上角「手工记一笔」/ 切到「AI 随手记」录入</div>
      </div>`;
      return;
    }

    box.innerHTML = `<div class="table-wrap"><table class="table">
      <thead><tr><th>日期</th><th>性质</th><th>类目</th><th>归属</th><th style="text-align:right;">金额</th><th>期间 / 核销 / 关联</th><th>备注与来源</th><th style="text-align:right;">操作</th></tr></thead>
      <tbody>${items.map((r) => {
        const goodsMeta = r.nature === "goods_purchase" && (r.ref_product_name || r.quantity > 0 || r.unit_price > 0)
          ? `<div><strong>${esc(r.ref_product_name || "商品采购")}</strong>${r.quantity > 0 ? ` · ${r.quantity}${esc(r.unit || "")}` : ""}${r.unit_price > 0 ? ` · ¥${r.unit_price}/${esc(r.unit || "单位")}` : ""}</div>${r.sync_product_cost ? `<span class="lg-badge lg-b-ok" style="font-size:10.5px;padding:1px 6px;margin-top:2px;">已同步成本</span>` : ""}`
          : "";
        const span = r.nature === "amortize"
          ? `<span class="lg-badge lg-b-amort">摊 ${esc(r.amort_start_month)}~${esc(r.amort_end_month)}</span>`
          : (r.settle_month
            ? `<span class="lg-badge lg-b-labor">核销 ${esc(r.settle_month)}</span>`
            : (goodsMeta || (r.ref_product_name ? `<span class="lg-badge lg-b-defect">品名: ${esc(r.ref_product_name)}</span>` : `<span class="hint">—</span>`)));
        const srcTxt = LG_SOURCE_LABEL[r.source] || r.source || "";
        const srcHtml = r.source === "auto_sync"
          ? `<span class="lg-badge lg-b-sync" style="font-size:10.5px;padding:1px 6px;">业务单同步</span>`
          : esc(srcTxt);
        const unpaidBadge = r.pay_status === "unpaid"
          ? ` <span class="lg-badge lg-b-warn" style="font-size:10.5px;padding:1px 6px;">待付款</span>`
          : "";
        return `<tr>
          <td class="lg-num" style="white-space:nowrap;">${esc(r.date)}</td>
          <td>${lgNatureBadge(r.nature, r.nature_label)}</td>
          <td><strong>${esc(r.category)}</strong>${unpaidBadge}${r.counterparty ? `<div class="hint">${esc(r.counterparty)}</div>` : ""}</td>
          <td>${lgScopeBadge(r.scope_type, r.warehouse_name)}</td>
          <td class="lg-num" style="text-align:right;font-weight:700;white-space:nowrap;color:${r.direction === "income" ? "var(--green)" : "var(--text)"};">
            ${r.direction === "income" ? "+" : "-"}${lgMoney(r.amount)}
            ${r.fee > 0 ? `<div class="hint">手续费 ${lgMoney(r.fee)}</div>` : ""}
          </td>
          <td>${span}</td>
          <td style="max-width:260px;white-space:normal;">
            <div>${esc(r.remark || "")}</div>
            <div class="hint" style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-top:2px;">${srcHtml}${r.operator ? `<span>· ${esc(r.operator)}</span>` : ""}</div>
          </td>
          <td style="text-align:right;white-space:nowrap;">
            <button class="btn sm secondary" onclick="lgOpenEntryModal(LG_ENTRY_CACHE[${r.id}])">编辑</button>
            <button class="btn sm ghost" style="color:var(--red);" onclick="lgDeleteEntry(${r.id})">删除</button>
          </td>
        </tr>`;
      }).join("")}</tbody></table></div>`;
  } catch (e) {
    if (seq !== LG_ENTRY_SEQ) return;
    box.innerHTML = `<div class="lg-banner warn">加载失败：${esc(e.message)}</div>`;
  }
}

let LG_MODAL_LINK = { last: null, syncTouched: false };

async function lgOpenEntryModal(entry) {
  await Promise.all([lgEnsureMeta(), lgEnsureProducts()]);
  const isEdit = !!(entry && entry.id);
  const e = entry || {
    date: new Date().toISOString().slice(0, 10),
    nature: "period_expense",
    direction: "expense",
    pay_status: "paid",
    category: "",
    amount: "",
    fee: 0,
    scope_type: "hq",
    warehouse_key: "hq",
    amort_start_month: lgDefaultMonth(),
    amort_end_month: lgDefaultMonth(5),
    settle_month: lgDefaultMonth(),
    ref_product_name: "",
    ref_product_id: null,
    quantity: 0,
    unit: "",
    unit_price: 0,
    sync_product_cost: false,
    counterparty: "",
    remark: "",
    attachments: [],
    source: "manual",
  };
  let origAttachments = [];
  if (Array.isArray(e.attachments)) {
    origAttachments = e.attachments.slice();
  } else if (typeof e.attachments === "string" && e.attachments.trim()) {
    try {
      const parsed = JSON.parse(e.attachments);
      origAttachments = Array.isArray(parsed) ? parsed : [e.attachments];
    } catch (_) {
      origAttachments = [e.attachments];
    }
  }
  LG_MODAL_EDIT_META = {
    attachments: origAttachments,
    source: isEdit && e.source ? e.source : "manual",
  };
  LG_MODAL_LINK = { last: null, syncTouched: isEdit };
  const payStatusVal = e.pay_status || "paid";
  const dirVal = e.direction || (e.nature === "defect_recovery" ? "income" : "expense");

  const initProd = lgFindProduct(e.warehouse_key, e.ref_product_id, e.ref_product_name);
  const isAutoSync = isEdit && e.source === "auto_sync";
  openModal(`
    <h3>
      <span>${isEdit ? `编辑管理账 #${e.id}` : "手工新增一笔管理账"}</span>
      <button class="close" onclick="closeModal()">✕</button>
    </h3>
    ${isAutoSync ? `<div class="lg-banner warn" style="margin-bottom:12px;">⚠ <span>此记录由业务单据自动同步生成。建议优先回原入库单 / 代发账单 / 退货单修改；若在此直接修改，后续改动原单据可能会重新覆盖。</span></div>` : ""}
    <div class="lg-modal-grid">
      <div class="lg-f">
        <label>记账性质（决定如何进入利润表）</label>
        <select id="lgmNature" onchange="lgSyncEntryModalFields()">${lgNatureOptions(e.nature)}</select>
      </div>
      <div class="lg-f">
        <label>归属总部 / 分仓</label>
        <select id="lgmScope" onchange="lgModalScopeChanged()">${lgScopeOptions(e.warehouse_key || "hq")}</select>
      </div>
      <div class="lg-f">
        <label>业务日期</label>
        <input id="lgmDate" type="date" value="${esc(e.date || "")}" />
      </div>
      <div class="lg-f">
        <label>金额（元，填正数）</label>
        <input id="lgmAmount" type="number" step="0.01" value="${e.amount !== "" && e.amount != null ? Number(e.amount) : ""}" placeholder="0.00" style="font-weight:700;" oninput="lgModalLinkInput('amount')" />
      </div>
      <div class="lg-f">
        <label>付款状态</label>
        <select id="lgmPayStatus">
          <option value="paid"${payStatusVal === "paid" ? " selected" : ""}>已付款</option>
          <option value="unpaid"${payStatusVal === "unpaid" ? " selected" : ""}>待付款</option>
        </select>
      </div>
      <div class="lg-f" id="lgmDirectionWrap" style="display:none;">
        <label>资金方向（押金支付 / 押金退回）</label>
        <select id="lgmDirection">
          <option value="expense"${dirVal !== "income" ? " selected" : ""}>支出（付押金 / 充值 / 转出）</option>
          <option value="income"${dirVal === "income" ? " selected" : ""}>收入（押金退回 / 划转收回）</option>
        </select>
      </div>
      <div class="lg-f full">
        <label>类目名称</label>
        <input id="lgmCategory" type="text" value="${esc(e.category || "")}" placeholder="如 采货货款 / 包材采购 / 房租 / 打包工资 / 残次品变现" />
        <div id="lgmPresets" class="lg-presets"></div>
      </div>
      <div class="lg-f full" id="lgmGoodsCostWrap" style="display:none;">
        <div class="lg-cost-box" style="margin-top:0;">
          <div class="lg-cost-box-head">
            <span>商品数量 / 单价与成本联动（选填，留空则仅记财务金额）</span>
            <span class="hint">数量 × 单价 = 金额 自动互算</span>
          </div>
          <div class="lg-cost-grid">
            <div class="lg-f">
              <label>关联商品</label>
              <select id="lgmProdSel" onchange="lgModalProdChanged()">${lgProdOptions(e.warehouse_key || "hq", initProd ? initProd.id : e.ref_product_id, initProd ? initProd.warehouse_key : e.warehouse_key)}</select>
            </div>
            <div class="lg-f">
              <label>采购数量（选填）</label>
              <input id="lgmQty" type="number" step="any" min="0" value="${Number(e.quantity || 0) > 0 ? Number(e.quantity) : ""}" placeholder="如 500" oninput="lgModalLinkInput('qty')" />
            </div>
            <div class="lg-f">
              <label>单位</label>
              <select id="lgmUnit" onchange="lgRefreshModalCostPreview()">${lgUnitOptionsForProd(initProd, e.unit)}</select>
            </div>
            <div class="lg-f">
              <label>采购单价（元/单位）</label>
              <input id="lgmUnitPrice" type="number" step="any" min="0" value="${Number(e.unit_price || 0) > 0 ? Number(e.unit_price) : ""}" placeholder="填数量自动算" oninput="lgModalLinkInput('price')" />
            </div>
          </div>
          <div class="lg-cost-sync-bar" id="lgmCostSyncBar" style="display:none;">
            <label class="lg-sync-chk">
              <input id="lgmSyncCost" type="checkbox" ${e.sync_product_cost ? "checked" : ""} onchange="LG_MODAL_LINK.syncTouched=true;lgRefreshModalCostPreview()" />
              <span id="lgmCostPreview">同步更新该商品成本（不动库存数量）</span>
            </label>
          </div>
        </div>
      </div>
      <div class="lg-f" id="lgmAmortStartWrap" style="display:none;">
        <label>待摊起始月份</label>
        <input id="lgmAmortStart" type="month" value="${esc(e.amort_start_month || lgDefaultMonth())}" />
      </div>
      <div class="lg-f" id="lgmAmortEndWrap" style="display:none;">
        <label>待摊结束月份</label>
        <input id="lgmAmortEnd" type="month" value="${esc(e.amort_end_month || lgDefaultMonth(5))}" />
      </div>
      <div class="lg-f full" id="lgmSettleWrap" style="display:none;">
        <label>归属月份（实发工资 / 月结快递，默认取业务日期月份）</label>
        <input id="lgmSettleMonth" type="month" value="${esc(e.settle_month || (e.date || "").slice(0, 7) || lgDefaultMonth())}" />
      </div>
      <div class="lg-f full" id="lgmProdWrap" style="display:none;">
        <label>关联商品名称（备查，无需填写重量与单价）</label>
        <input id="lgmRefProd" type="text" value="${esc(e.ref_product_name || "")}" placeholder="如 牛奶芋头 / 彩椒" />
      </div>
      <div class="lg-f">
        <label>转账手续费（元，可选）</label>
        <input id="lgmFee" type="number" step="0.01" value="${Number(e.fee || 0)}" />
      </div>
      <div class="lg-f">
        <label>收付款对象 / 往来方（可选）</label>
        <input id="lgmParty" type="text" value="${esc(e.counterparty || "")}" placeholder="如 房东 / 京东物流" />
      </div>
      <div class="lg-f full">
        <label>备注说明</label>
        <input id="lgmRemark" type="text" value="${esc(e.remark || "")}" placeholder="补充事由说明" />
      </div>
      ${origAttachments.length ? `<div class="lg-f full">
        <div class="hint">📎 已保留原附件（${origAttachments.length} 个），保存修改不会丢失凭证</div>
      </div>` : ""}
    </div>
    <div id="lgmNatureHint" class="lg-banner info" style="margin-top:12px;margin-bottom:0;"></div>
    <div class="modal-foot">
      ${isEdit ? `<button class="btn danger" onclick="lgDeleteEntryFromModal(${e.id})">删除</button>` : ""}
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn green" id="lgmSaveBtn" onclick="lgSaveEntryModal(${isEdit ? e.id : "null"})"><svg class="ic"><use href="#i-check"/></svg> ${isEdit ? "保存修改" : "确认记账"}</button>
    </div>`);
  lgSyncEntryModalFields();
}

function lgModalSelectedProd() {
  const val = ($("lgmProdSel") && $("lgmProdSel").value) || "";
  if (!val) return null;
  const [wh, pidStr] = val.split("|");
  return lgFindProduct(wh, Number(pidStr || 0), "");
}

function lgModalScopeChanged() {
  const wh = ($("lgmScope") && $("lgmScope").value) || "hq";
  const curProd = lgModalSelectedProd();
  const sel = $("lgmProdSel");
  if (sel) {
    const keep = curProd && (wh === "hq" || curProd.warehouse_key === wh);
    sel.innerHTML = lgProdOptions(wh, keep ? curProd.id : null, keep ? curProd.warehouse_key : wh);
  }
  lgRefreshModalCostPreview();
}

function lgModalProdChanged() {
  const p = lgModalSelectedProd();
  if (p) {
    const scopeEl = $("lgmScope");
    if (scopeEl && scopeEl.value !== p.warehouse_key) {
      scopeEl.value = p.warehouse_key;
      const sel = $("lgmProdSel");
      if (sel) sel.innerHTML = lgProdOptions(p.warehouse_key, p.id, p.warehouse_key);
    }
    const unitEl = $("lgmUnit");
    if (unitEl) unitEl.innerHTML = lgUnitOptionsForProd(p, p.default_unit || p.base_unit);
    if (!LG_MODAL_LINK.syncTouched && Number($("lgmUnitPrice")?.value || 0) > 0 && $("lgmSyncCost")) {
      $("lgmSyncCost").checked = true;
    }
  }
  lgRefreshModalCostPreview();
}

function lgModalLinkInput(field) {
  const nat = ($("lgmNature") && $("lgmNature").value) || "";
  if (nat !== "goods_purchase") return;
  const aEl = $("lgmAmount"), qEl = $("lgmQty"), pEl = $("lgmUnitPrice");
  if (!aEl || !qEl || !pEl) return;
  const amt = Math.max(0, parseFloat(aEl.value) || 0);
  const qty = Math.max(0, parseFloat(qEl.value) || 0);
  const up = Math.max(0, parseFloat(pEl.value) || 0);

  if (field === "amount") {
    if (qty > 0 && amt > 0) pEl.value = +(amt / qty).toFixed(4);
  } else if (field === "qty") {
    if (qty > 0 && amt > 0 && (up <= 0 || LG_MODAL_LINK.last === "amount")) {
      pEl.value = +(amt / qty).toFixed(4);
    } else if (qty > 0 && up > 0) {
      aEl.value = +(qty * up).toFixed(2);
    }
  } else if (field === "price") {
    if (qty > 0 && up > 0) aEl.value = +(qty * up).toFixed(2);
  }
  LG_MODAL_LINK.last = field;
  if (!LG_MODAL_LINK.syncTouched && Number(pEl.value || 0) > 0 && lgModalSelectedProd() && $("lgmSyncCost")) {
    $("lgmSyncCost").checked = true;
  }
  lgRefreshModalCostPreview();
}

function lgRefreshModalCostPreview() {
  const bar = $("lgmCostSyncBar");
  const prev = $("lgmCostPreview");
  const chk = $("lgmSyncCost");
  if (!bar || !prev) return;
  const p = lgModalSelectedProd();
  const up = Math.max(0, parseFloat($("lgmUnitPrice")?.value) || 0);
  const unit = ($("lgmUnit") && $("lgmUnit").value) || (p && p.default_unit) || "";
  if (p && up > 0) {
    bar.style.display = "flex";
    if (!LG_MODAL_LINK.syncTouched && chk) chk.checked = true;
    prev.innerHTML = `同步更新商品成本：<strong>${esc(lgCostSyncPreview(p, up, unit))}</strong>`;
  } else {
    bar.style.display = "none";
  }
}

function lgSyncEntryModalFields() {
  const nat = ($("lgmNature") && $("lgmNature").value) || "period_expense";
  const isGoods = nat === "goods_purchase";
  const isAmort = nat === "amortize";
  const isSettle = nat === "labor_settle" || nat === "express_settle";
  const isDefect = nat === "defect_recovery";
  const isAsset = nat === "asset_transfer";
  if ($("lgmGoodsCostWrap")) $("lgmGoodsCostWrap").style.display = isGoods ? "" : "none";
  if ($("lgmAmortStartWrap")) $("lgmAmortStartWrap").style.display = isAmort ? "" : "none";
  if ($("lgmAmortEndWrap")) $("lgmAmortEndWrap").style.display = isAmort ? "" : "none";
  if ($("lgmSettleWrap")) $("lgmSettleWrap").style.display = isSettle ? "" : "none";
  if ($("lgmProdWrap")) $("lgmProdWrap").style.display = isDefect ? "" : "none";
  if ($("lgmDirectionWrap")) $("lgmDirectionWrap").style.display = isAsset ? "" : "none";
  if (nat === "express_settle" && $("lgmScope")) $("lgmScope").value = "hq";

  const metaItem = ((LG_META && LG_META.natures) || []).find((n) => n.key === nat);
  const presetsBox = $("lgmPresets");
  if (presetsBox && metaItem) {
    presetsBox.innerHTML = (metaItem.presets || []).map((p) =>
      `<button type="button" class="lg-preset-chip" onclick="$('lgmCategory').value='${esc(p)}'">${esc(p)}</button>`
    ).join("");
  }
  const hintBox = $("lgmNatureHint");
  if (hintBox && metaItem) {
    const ui = LG_NATURE_UI[nat] || {};
    hintBox.innerHTML = `ℹ <span><strong>${esc(metaItem.label)}</strong>（${esc(ui.impact || "")}）：${esc(metaItem.desc || "")}</span>`;
  }
  if (isGoods) lgRefreshModalCostPreview();
}

async function lgSaveEntryModal(entryId) {
  const nature = $("lgmNature").value;
  let wh = $("lgmScope").value || "hq";
  const date = $("lgmDate").value;
  const amount = Number($("lgmAmount").value || 0);
  const category = ($("lgmCategory").value || "").trim();
  const selProd = nature === "goods_purchase" ? lgModalSelectedProd() : null;
  if (selProd && wh === "hq") wh = selProd.warehouse_key;
  const qty = nature === "goods_purchase" ? Math.max(0, Number($("lgmQty")?.value || 0)) : 0;
  const unit = nature === "goods_purchase" ? (($("lgmUnit") && $("lgmUnit").value) || "").trim() : "";
  const unitPrice = nature === "goods_purchase" ? Math.max(0, Number($("lgmUnitPrice")?.value || 0)) : 0;
  const syncCost = !!(nature === "goods_purchase" && selProd && unitPrice > 0 && $("lgmSyncCost") && $("lgmSyncCost").checked);
  const effAmt = amount > 0 ? amount : (qty > 0 && unitPrice > 0 ? +(qty * unitPrice).toFixed(2) : 0);

  if (!date) return toast("请选择业务日期");
  if (!category) return toast("请填写类目名称");
  if (!(effAmt > 0)) return toast("请填写大于 0 的金额（或数量与单价）");

  const payStatus = ($("lgmPayStatus") && $("lgmPayStatus").value) || "paid";
  const direction = nature === "defect_recovery"
    ? "income"
    : (nature === "asset_transfer"
      ? (($("lgmDirection") && $("lgmDirection").value) || "expense")
      : "expense");
  const payload = {
    date,
    direction,
    pay_status: payStatus,
    nature,
    category,
    amount: effAmt,
    fee: Number($("lgmFee").value || 0),
    scope_type: wh === "hq" ? "hq" : "warehouse",
    warehouse_key: wh,
    amort_start_month: nature === "amortize" ? ($("lgmAmortStart").value || "") : "",
    amort_end_month: nature === "amortize" ? ($("lgmAmortEnd").value || "") : "",
    settle_month: (nature === "labor_settle" || nature === "express_settle") ? ($("lgmSettleMonth").value || "") : "",
    ref_product_name: nature === "defect_recovery"
      ? ($("lgmRefProd").value || "").trim()
      : (selProd ? selProd.name : ""),
    ref_product_id: selProd ? selProd.id : null,
    quantity: qty,
    unit,
    unit_price: unitPrice,
    sync_product_cost: syncCost,
    counterparty: ($("lgmParty").value || "").trim(),
    remark: ($("lgmRemark").value || "").trim(),
    attachments: entryId ? (LG_MODAL_EDIT_META.attachments || []).slice() : [],
    source: entryId && LG_MODAL_EDIT_META.source ? LG_MODAL_EDIT_META.source : "manual",
  };
  const btn = $("lgmSaveBtn");
  return ActionGuard.run(`lgSaveEntry:${entryId || 0}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: entryId ? `修改管理账 #${entryId}` : `新增管理账：${payload.category}`,
        summary: `${lgMoney(payload.amount)} · ${payload.date}`,
        method: entryId ? "PUT" : "POST",
        path: entryId ? `/api/ledger/${entryId}` : "/api/ledger",
        body: payload,
        dedupe_key: TaskQueue.contentDedupeKey(`lg_entry:${entryId || "new"}`, payload),
        allow_recent_done_dedupe_sec: 5,
        onDone: (t) => {
          const res = t.result || {};
          if (res.cost_update && res.cost_update.updated) lgEnsureProducts(true);
          if (LG_TAB === "entries") lgLoadEntries();
          if (LG_TAB === "ai") lgLoadRecentEntries();
          if (LG_TAB === "overview") lgLoadOverview();
          if (LG_TAB === "profit") lgLoadProfitStatement();
        },
      });
      closeModal();
      toast(r.message || "已加入管理账处理队列，可先关闭窗口", 3600);
    } catch (e) {
      toast(e.message || "保存失败");
    }
  }, { btn, loadingText: "入队中…" });
}

async function lgDeleteEntryFromModal(id) {
  const rec = LG_ENTRY_CACHE[id];
  const msg = rec && rec.source === "auto_sync"
    ? "此条管理账由业务单据自动同步生成。\n仅从管理账删除不会撤销原入库/代发单，可能造成两头不一致。\n\n确认仍要删除此条管理账记录？"
    : "确认永久删除该条管理账记录？";
  if (!confirm(msg)) return;
  return ActionGuard.run(`lgDelEntry:${id}`, async () => {
    try {
      await api(`/api/ledger/${id}`, "DELETE");
      if (rec && rec.sync_product_cost) lgEnsureProducts(true);
      toast(rec && rec.sync_product_cost ? "已删除，并已回退对应商品成本联动" : "已删除");
      closeModal();
      if (LG_TAB === "entries") lgLoadEntries();
      if (LG_TAB === "ai") lgLoadRecentEntries();
      if (LG_TAB === "profit") lgLoadProfitStatement();
    } catch (e) { toast(e.message); }
  });
}

async function lgDeleteEntry(id) {
  const rec = LG_ENTRY_CACHE[id];
  const msg = rec && rec.source === "auto_sync"
    ? "此条管理账由业务单据自动同步生成。\n仅从管理账删除不会撤销原入库/代发单，可能造成两头不一致。\n\n确认仍要删除此条管理账记录？"
    : "确认删除该条管理账记录？";
  if (!confirm(msg)) return;
  return ActionGuard.run(`lgDelEntry:${id}`, async () => {
    try {
      await api(`/api/ledger/${id}`, "DELETE");
      if (rec && rec.sync_product_cost) lgEnsureProducts(true);
      toast(rec && rec.sync_product_cost ? "已删除，并已回退对应商品成本联动" : "已删除");
      lgLoadEntries();
    } catch (e) { toast(e.message); }
  });
}

async function lgMigrateLegacy(dryRun) {
  return ActionGuard.run(`lgMigrate:${dryRun ? "dry" : "go"}`, async () => {
    try {
      if (dryRun) {
        const res = await api(`/api/ledger/migrate-legacy?dry_run=1`, "POST", {});
        const summary = (res.by_nature || []).map((x) => `${x.label}: ${x.count}笔 (${lgMoney(x.amount)})`).join("\n");
        if (!res.proposed_count) {
          return toast(`所有历史其他收支均已迁移过（跳过已迁 ${res.skipped_already_migrated} 笔、镜像 ${res.skipped_mirror_rows} 笔）`);
        }
        if (confirm(`智能预览共发现 ${res.proposed_count} 笔可清洗迁移记录：\n${summary}\n\n（原「其他收支」表完整保留，老客户端不受影响）\n是否立即正式迁移到中央管理账？`)) {
          const r2 = await TaskQueue.enqueueApiCall({
            title: `历史其他收支迁移至管理账（${res.proposed_count} 笔）`,
            method: "POST",
            path: "/api/ledger/migrate-legacy?dry_run=0",
            body: {},
            dedupe_key: "lg_migrate_legacy",
            onDone: () => lgLoadEntries(),
          });
          toast(r2.message || "已加入迁移队列，完成后自动刷新", 4000);
        }
      } else {
        const r2 = await TaskQueue.enqueueApiCall({
          title: "历史其他收支迁移至管理账",
          method: "POST",
          path: "/api/ledger/migrate-legacy?dry_run=0",
          body: {},
          dedupe_key: "lg_migrate_legacy",
          onDone: () => lgLoadEntries(),
        });
        toast(r2.message || "已加入迁移队列", 4000);
      }
    } catch (e) { toast(e.message || "迁移失败"); }
  });
}

/* ==================== Tab 4: 快递按 SKU 回冲 & 盘点损益结转 ==================== */
function lgOnExpFilesChange() {
  const fileEl = $("lgExpFile");
  const fs = fileEl && fileEl.files ? Array.from(fileEl.files) : [];
  if (fs.length) lgAddExpFiles(fs);
  if (fileEl) fileEl.value = "";
}

function lgAddExpFiles(files) {
  const seen = new Set(LG_EXP_FILES.map((f) => `${f.name}:${f.size}`));
  files.forEach((f) => {
    const k = `${f.name}:${f.size}`;
    if (!seen.has(k)) { seen.add(k); LG_EXP_FILES.push(f); }
  });
  lgRenderExpFileList();
}

function lgRemoveExpFile(idx) {
  LG_EXP_FILES.splice(idx, 1);
  lgRenderExpFileList();
}

function lgRenderExpFileList() {
  const box = $("lgExpFileList");
  if (!box) return;
  if (!LG_EXP_FILES.length) { box.style.display = "none"; box.innerHTML = ""; return; }
  box.style.display = "flex";
  box.innerHTML = LG_EXP_FILES.map((f, i) => {
    const kb = f.size >= 1048576 ? `${(f.size / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(f.size / 1024))} KB`;
    return `<span class="lg-file-pill">📄 <span>${esc(f.name)}</span> <span class="hint">(${kb})</span><button type="button" onclick="lgRemoveExpFile(${i})" title="移除">✕</button></span>`;
  }).join("");
}

async function lgImportExpressBill() {
  const ym = ($("lgExpMonth") && $("lgExpMonth").value) || "";
  if (!LG_EXP_FILES.length) return toast("请先点击选择或拖入一份或多份京东物流月结账单（.xlsx / .csv）");
  const btn = $("lgExpImportBtn");
  if (btn) { btn.disabled = true; btn.textContent = `回冲中（${LG_EXP_FILES.length} 份）…`; }
  try {
    const fd = new FormData();
    fd.append("settle_month", ym);
    fd.append("carrier", "京东物流");
    LG_EXP_FILES.forEach((f) => fd.append("files", f));
    const res = await fetch(routePath("/api/express-reconcile/import"), { method: "POST", body: fd });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || "导入失败");
    const tot = (d.batches || []).reduce((s, b) => s + Number(b.total_actual || 0), 0);
    toast(`已回冲 ${d.count} 份账单，实付合计 ${lgMoney(tot)}`);
    if (d.batch && d.batch.settle_month && $("lgExpMonth")) $("lgExpMonth").value = d.batch.settle_month;
    LG_EXP_FILES = [];
    lgRenderExpFileList();
    lgLoadExpressReconcile();
  } catch (e) {
    toast(e.message || "导入失败");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "批量上传账单并回冲"; }
  }
}

async function lgDeleteExpressBatch(id) {
  if (!confirm("确认删除该份已导入的物流账单批次？")) return;
  return ActionGuard.run(`lgDelExpBatch:${id}`, async () => {
    try {
      await api(`/api/express-reconcile/batches/${id}`, "DELETE");
      toast("已删除");
      lgLoadExpressReconcile();
    } catch (e) { toast(e.message); }
  });
}

function lgRenderExpressSkuTable() {
  const box = $("lgExpSkuWrap");
  if (!box || !LG_EXP_DATA) return;
  const kw = (LG_EXP_KW || "").trim().toLowerCase();
  let rows = (LG_EXP_DATA.skus || []).filter((s) => {
    if (LG_EXP_WH_FILTER && s.warehouse_key !== LG_EXP_WH_FILTER) return false;
    if (kw && !`${s.sku_code || ""} ${s.product_name || ""} ${s.warehouse_name || ""}`.toLowerCase().includes(kw)) return false;
    return true;
  });
  rows = rows.slice().sort((a, b) => {
    if (LG_EXP_SORT === "actual") return Number(b.actual_fee || 0) - Number(a.actual_fee || 0);
    if (LG_EXP_SORT === "count") return Number(b.count || 0) - Number(a.count || 0);
    return Math.abs(Number(b.diff_fee || 0)) - Math.abs(Number(a.diff_fee || 0));
  });
  if (!rows.length) {
    box.innerHTML = `<div class="lg-empty" style="padding:24px;"><div class="lg-empty-sub">没有匹配的 SKU 明细</div></div>`;
    return;
  }
  box.innerHTML = `<div class="table-wrap"><table class="table">
    <thead><tr><th>SKU 编码</th><th>商品名称</th><th>归属分仓</th><th>匹配方式</th><th style="text-align:right;">单数</th><th style="text-align:right;">账单实付</th><th style="text-align:right;">系统预估</th><th style="text-align:right;">快递差额（实付−预估）</th></tr></thead>
    <tbody>${rows.slice(0, 200).map((s) => {
      const df = Number(s.diff_fee || 0);
      return `<tr>
        <td><code style="font-size:11.5px;">${esc(s.sku_code || "—")}</code></td>
        <td><strong>${esc(s.product_name)}</strong></td>
        <td>${lgScopeBadge(s.warehouse_key === "hq" ? "hq" : "warehouse", s.warehouse_name)}</td>
        <td><span class="lg-badge ${s.match_method === "unmatched" ? "lg-b-warn" : "lg-b-muted"}">${esc(LG_MATCH_LABEL[s.match_method] || s.match_method || "")}</span></td>
        <td class="lg-num" style="text-align:right;">${s.count}</td>
        <td class="lg-num" style="text-align:right;font-weight:600;">${lgMoney(s.actual_fee)}</td>
        <td class="lg-num" style="text-align:right;color:var(--muted);">${lgMoney(s.estimated_fee)}</td>
        <td class="lg-num" style="text-align:right;font-weight:700;color:${df > 0 ? "var(--red)" : (df < 0 ? "var(--green)" : "var(--muted)")};">${lgSignedMoney(df)}</td>
      </tr>`;
    }).join("")}</tbody></table></div>
    ${rows.length > 200 ? `<div class="hint" style="margin-top:6px;">当前展示前 200 个 SKU（共 ${rows.length} 个），可输入关键词缩小范围</div>` : ""}`;
}

async function lgLoadExpressReconcile() {
  const ym = ($("lgExpMonth") && $("lgExpMonth").value) || lgDefaultMonth();
  const box = $("lgExpBox");
  if (!box) return;
  const seq = ++LG_EXP_SEQ;
  try {
    const d = await api(`/api/express-reconcile/sku-summary?month=${encodeURIComponent(ym)}`);
    if (seq !== LG_EXP_SEQ) return;
    LG_EXP_DATA = d;
    LG_EXP_WH_FILTER = "";
    LG_EXP_KW = "";
    const batches = d.batches || [];
    if (!batches.length) {
      box.innerHTML = `<div class="lg-empty">
        <div class="lg-empty-title">${esc(ym)} 尚未导入京东物流月结账单</div>
        <div class="lg-empty-sub">支持一次性拖入或选择该月全部 Excel（收派服务费 / 运输转运费 / 仓储服务费），系统自动按结算单号并存回冲</div>
      </div>`;
      return;
    }

    const ms = d.month_summary || {};
    const bd = ms.breakdown || {};
    const actualTot = Number(ms.actual_express || 0);
    const estTot = Number(ms.system_estimated || 0);
    const diffAmt = Number(ms.diff_amount || 0);
    const matchedAmt = Number(ms.matched_actual || 0);
    const matchPct = actualTot > 0 ? ((matchedAmt / actualTot) * 100).toFixed(1) : "0.0";
    const unmSenders = (d.unmatched_by_sender || []).slice(0, 8)
      .map((x) => `<strong>${esc(x.sender)}</strong> ${lgMoney(x.amount)} (${x.count}单)`).join(" · ");
    const mismatchBatches = batches.filter((b) => b.recon_status === "mismatch");
    const reconBannerHtml = mismatchBatches.length
      ? `<div class="lg-banner err">⚠ <div><strong>发现 ${mismatchBatches.length} 份物流账单明细合计与京东汇总页不一致：</strong>${mismatchBatches.map((b) => `${esc(b.customer_name || b.filename)}（差 ${lgSignedMoney(b.recon_diff)}）`).join("、")}。请核对原账单是否含增减项或漏导页签。</div></div>`
      : "";

    const whMap = {};
    (d.skus || []).forEach((s) => { whMap[s.warehouse_key] = s.warehouse_name; });
    const whEntries = Object.entries(whMap);

    box.innerHTML = `
      ${reconBannerHtml}
      <div class="lg-kpis">
        <div class="lg-kpi accent-blue">
          <div class="lg-kpi-top"><span class="lg-kpi-label">账单实付合计</span><span class="lg-badge lg-b-hq">${batches.length} 份并存</span></div>
          <div class="lg-kpi-val">${lgMoney(actualTot)}</div>
          <div class="lg-kpi-sub"><span>与京东汇总页应付合计精确核对</span></div>
        </div>
        <div class="lg-kpi accent-slate">
          <div class="lg-kpi-top"><span class="lg-kpi-label">系统对应预估</span></div>
          <div class="lg-kpi-val">${lgMoney(estTot)}</div>
          <div class="lg-kpi-sub"><span>出库估单 + 匹配入仓单运费</span></div>
        </div>
        <div class="lg-kpi ${diffAmt <= 0 ? "accent-green" : "accent-red"}">
          <div class="lg-kpi-top"><span class="lg-kpi-label">估实差额（实付 − 预估）</span><span class="lg-badge ${diffAmt <= 0 ? "lg-b-ok" : "lg-b-err"}">${diffAmt <= 0 ? "少付 · 增利" : "多付 · 减利"}</span></div>
          <div class="lg-kpi-val ${diffAmt <= 0 ? "pos" : "neg"}">${lgSignedMoney(diffAmt)}</div>
          <div class="lg-kpi-sub"><span>直接回冲本月管理利润表</span></div>
        </div>
        <div class="lg-kpi accent-indigo">
          <div class="lg-kpi-top"><span class="lg-kpi-label">按金额匹配率</span><span class="lg-badge lg-b-ok">${matchPct}%</span></div>
          <div class="lg-kpi-val">${lgMoney(matchedAmt)}</div>
          <div class="lg-kpi-sub"><span>未归属余量 ${lgMoney(ms.unmatched_actual || 0)} 归总部</span></div>
        </div>
      </div>

      <div class="lg-subject-strip">
        <div class="lg-subject-card">
          <div class="lg-subject-title">收派服务费（C端出库快递）</div>
          <div class="lg-subject-val">${lgMoney(bd.delivery && bd.delivery.actual)}</div>
          <div class="lg-subject-sub">预估 ${lgMoney(bd.delivery && bd.delivery.estimated)} · 差额 ${lgSignedMoney(bd.delivery && bd.delivery.diff)}</div>
        </div>
        <div class="lg-subject-card">
          <div class="lg-subject-title">入仓运输转运费（中小件 + 冷链TC）</div>
          <div class="lg-subject-val">${lgMoney(bd.transfer && bd.transfer.actual)}</div>
          <div class="lg-subject-sub">预估 ${lgMoney(bd.transfer && bd.transfer.estimated)} · 差额 ${lgSignedMoney(bd.transfer && bd.transfer.diff)}</div>
        </div>
        <div class="lg-subject-card">
          <div class="lg-subject-title">京东 TC 仓储服务费</div>
          <div class="lg-subject-val">${lgMoney(bd.storage && bd.storage.actual)}</div>
          <div class="lg-subject-sub">系统无预估 · 实付全额计入差额</div>
        </div>
      </div>

      <div class="block-title" style="margin-top:4px;">已导入月结账单批次（${batches.length}）</div>
      <div class="table-wrap" style="margin-bottom:14px;"><table class="table">
        <thead><tr><th>账单主体</th><th>费用科目</th><th>结算单号</th><th style="text-align:right;">明细数</th><th>匹配率</th><th style="text-align:right;">账单实付</th><th style="text-align:right;">已归属实付</th><th style="text-align:right;">未归属余量</th><th style="text-align:right;">操作</th></tr></thead>
        <tbody>${batches.map((b) => {
          const rCls = b.match_rate >= 85 ? "" : (b.match_rate >= 40 ? "mid" : "low");
          const reconBadge = b.recon_status === "mismatch"
            ? `<div style="margin-top:3px;"><span class="lg-badge lg-b-err" title="京东汇总页合计 ${lgMoney(b.summary_total)}">与汇总页差 ${lgSignedMoney(b.recon_diff)}</span></div>`
            : (b.recon_status === "matched"
              ? `<div style="margin-top:3px;"><span class="lg-badge lg-b-ok" style="font-size:10.5px;padding:1px 6px;">汇总核对一致</span></div>`
              : (b.recon_status === "no_summary"
                ? `<div style="margin-top:3px;"><span class="lg-badge lg-b-muted" style="font-size:10.5px;padding:1px 6px;">无汇总页</span></div>`
                : ""));
          return `<tr>
            <td><strong>${esc(b.customer_name || b.filename)}</strong></td>
            <td><span class="lg-badge lg-b-express">${esc(b.subject_name || b.bill_type_label)}</span></td>
            <td><code style="font-size:11px;">${esc(b.bill_no || "—")}</code></td>
            <td class="lg-num" style="text-align:right;">${b.row_count}</td>
            <td>
              <div class="lg-meter">
                <div class="lg-meter-track"><div class="lg-meter-fill ${rCls}" style="width:${Math.min(100, Math.max(0, b.match_rate))}%;"></div></div>
                <strong class="lg-num" style="font-size:12px;">${b.match_rate}%</strong>
              </div>
            </td>
            <td class="lg-num" style="text-align:right;font-weight:700;">${lgMoney(b.total_actual)}${reconBadge}</td>
            <td class="lg-num" style="text-align:right;color:var(--green);">${lgMoney(b.matched_actual)}</td>
            <td class="lg-num" style="text-align:right;color:var(--muted);">${lgMoney(b.unmatched_actual)}</td>
            <td style="text-align:right;"><button class="btn sm ghost" style="color:var(--red);" onclick="lgDeleteExpressBatch(${b.id})">删除</button></td>
          </tr>`;
        }).join("")}</tbody></table></div>

      ${unmSenders ? `<div class="lg-banner warn">⚠ <div><strong>未匹配余量合计 ${lgMoney(d.unmatched_total || 0)}（已归总部兜底，按寄件人归因）：</strong>${unmSenders}</div></div>` : ""}

      <div class="lg-bar" style="margin-top:14px;margin-bottom:10px;">
        <strong style="font-size:13.5px;">SKU 级快递估实对比明细（${(d.skus || []).length}）</strong>
        <div class="lg-pills" id="lgExpWhPills">
          <button type="button" class="lg-pill active" onclick="lgSetExpWh('')">全部分仓</button>
          ${whEntries.map(([k, name]) => `<button type="button" class="lg-pill" data-wh="${esc(k)}" onclick="lgSetExpWh('${esc(k)}')">${esc(name)}</button>`).join("")}
        </div>
        <div class="lg-bar-grow"></div>
        <input type="text" placeholder="搜索 SKU / 商品名…" oninput="LG_EXP_KW=this.value;lgRenderExpressSkuTable();" style="width:190px;" />
        <select onchange="LG_EXP_SORT=this.value;lgRenderExpressSkuTable();" style="width:130px;">
          <option value="abs_diff">按差额大小排序</option>
          <option value="actual">按账单实付排序</option>
          <option value="count">按订单数排序</option>
        </select>
      </div>
      <div id="lgExpSkuWrap"></div>`;
    lgRenderExpressSkuTable();
  } catch (e) {
    if (seq !== LG_EXP_SEQ) return;
    box.innerHTML = `<div class="lg-banner warn">加载失败：${esc(e.message)}</div>`;
  }
}

function lgSetExpWh(wh) {
  LG_EXP_WH_FILTER = wh || "";
  document.querySelectorAll("#lgExpWhPills .lg-pill").forEach((b) => {
    b.classList.toggle("active", (b.dataset.wh || "") === LG_EXP_WH_FILTER);
  });
  lgRenderExpressSkuTable();
}

async function lgLoadStockLossPreview() {
  const ym = ($("lgLossMonth") && $("lgLossMonth").value) || lgDefaultMonth();
  const box = $("lgLossBox");
  if (!box) return;
  try {
    const d = await api(`/api/stock-loss/preview?month=${encodeURIComponent(ym)}`);
    box.innerHTML = `
      <div class="lg-banner info">
        🛡 <span>默认仅结转标记为「<strong>真实损耗/报废</strong>」及「<strong>鲜货日清盘亏</strong>」的真实盘亏；所有「<strong>账务纠错/漏入库</strong>」、鲜货日清盘盈及历史未分类旧盘点均已自动屏蔽（仅备查，绝不污染利润表）。</span>
      </div>
      <div class="table-wrap"><table class="table">
      <thead><tr><th>分仓</th><th style="text-align:right;">真实盘亏（进利润）</th><th style="text-align:right;">残次品变现收入</th><th style="text-align:right;">对冲后净损耗</th><th>已屏蔽：账务纠错</th><th>已屏蔽：历史未分类</th><th>结转状态</th><th style="text-align:right;">操作</th></tr></thead>
      <tbody>${(d.items || []).map((it) => {
        const bookMemo = it.excluded_book_lines
          ? `<span class="lg-badge lg-b-muted">盈+${lgMoney(it.excluded_book_gain)} / 亏-${lgMoney(it.excluded_book_loss)} (${it.excluded_book_lines}行)</span>`
          : `<span class="hint">—</span>`;
        const legMemo = it.legacy_lines
          ? `<span class="lg-badge lg-b-muted">盈+${lgMoney(it.legacy_gain)} / 亏-${lgMoney(it.legacy_loss)} (${it.legacy_lines}行)</span>`
          : `<span class="hint">—</span>`;
        const netL = Number(it.net_loss_after_recovery || 0);
        return `<tr>
          <td><strong>${esc(it.warehouse_name)}</strong></td>
          <td class="lg-num" style="text-align:right;color:${it.loss_value > 0 ? "var(--red)" : "var(--muted)"};">-${lgMoney(it.loss_value)} <span class="hint">(${it.loss_lines || 0}行)</span></td>
          <td class="lg-num" style="text-align:right;color:${it.defect_recovery > 0 ? "var(--green)" : "var(--muted)"};">+${lgMoney(it.defect_recovery)}</td>
          <td class="lg-num" style="text-align:right;font-weight:700;color:${netL > 0 ? "var(--red)" : (netL < 0 ? "var(--green)" : "var(--text)")};">${lgMoney(netL)}</td>
          <td>${bookMemo}</td>
          <td>${legMemo}</td>
          <td>${it.closed ? `<span class="lg-badge lg-b-ok">已结转 ${lgMoney(it.closed_net_loss)}</span>` : `<span class="lg-badge lg-b-muted">未结转</span>`}</td>
          <td style="text-align:right;white-space:nowrap;">
            <button class="btn sm${it.closed ? " secondary" : ""}" onclick="lgCloseStockLoss('${esc(ym)}','${esc(it.warehouse_key)}')">${it.closed ? "更新结转" : "一键结转"}</button>
            ${it.closed && it.closure_id ? `<button class="btn sm ghost" style="color:var(--red);" onclick="lgVoidStockLoss(${it.closure_id})">撤销</button>` : ""}
          </td>
        </tr>`;
      }).join("")}</tbody></table></div>`;
  } catch (e) {
    box.innerHTML = `<div class="lg-banner warn">加载失败：${esc(e.message)}</div>`;
  }
}

async function lgCloseStockLoss(month, warehouse_key) {
  return ActionGuard.run(`lgCloseLoss:${month}:${warehouse_key}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `盘点损益月结：${month}`,
        summary: warehouse_key,
        method: "POST",
        path: "/api/stock-loss/close",
        body: { month, warehouse_key },
        dedupe_key: `stock_loss_close:${month}:${warehouse_key}`,
        onDone: () => lgLoadStockLossPreview(),
      });
      toast(r.message || "已加入结转队列", 3600);
    } catch (e) { toast(e.message); }
  });
}

async function lgVoidStockLoss(id) {
  return ActionGuard.run(`lgVoidLoss:${id}`, async () => {
    try {
      await api(`/api/stock-loss/${id}`, "DELETE");
      toast("已撤销盘点结转");
      lgLoadStockLossPreview();
    } catch (e) { toast(e.message); }
  });
}

/* ==================== Tab 5: 本地广告日表与店铺分仓配置 ==================== */
function lgRenderAdSpendsTable() {
  const box = $("lgAdSpendList");
  if (!box || !LG_AD_DATA) return;
  const allItems = LG_AD_DATA.items || [];
  const items = LG_AD_CH_FILTER ? allItems.filter((r) => r.channel === LG_AD_CH_FILTER) : allItems;
  if (!items.length) {
    box.innerHTML = `<div class="lg-empty" style="padding:26px;">
      <div class="lg-empty-title">暂无本地广告消耗明细</div>
      <div class="lg-empty-sub">点击上方「一键从 jdfenxi 同步本月」或使用快速补录记入线下推广费用</div>
    </div>`;
    return;
  }
  box.innerHTML = `<div class="table-wrap"><table class="table">
    <thead><tr><th>日期</th><th>投放渠道</th><th>店铺 / 账号</th><th>归属</th><th>SKU</th><th style="text-align:right;">消耗金额</th><th>备注</th><th style="text-align:right;">操作</th></tr></thead>
    <tbody>${items.slice(0, 150).map((r) => {
      const cu = LG_CHANNEL_UI[r.channel] || LG_CHANNEL_UI.other;
      return `<tr>
        <td class="lg-num" style="white-space:nowrap;">${esc(r.date)}</td>
        <td><span class="lg-badge ${cu.cls}">${esc(r.channel_label || cu.text)}</span></td>
        <td><strong>${esc(r.account_label)}</strong></td>
        <td>${lgScopeBadge(r.warehouse_key === "hq" ? "hq" : "warehouse", r.warehouse_name)}</td>
        <td class="hint">${esc(r.sku_code || "店级/公共")}</td>
        <td class="lg-num" style="text-align:right;font-weight:700;">${lgMoney(r.spend)}</td>
        <td class="hint" style="max-width:220px;">${esc(r.remark || "")}</td>
        <td style="text-align:right;"><button class="btn sm ghost" style="color:var(--red);" onclick="lgDeleteAdSpend(${r.id})">删</button></td>
      </tr>`;
    }).join("")}</tbody></table></div>
    ${items.length > 150 ? `<div class="hint" style="margin-top:6px;">仅展示最近 150 条（共 ${items.length} 条）</div>` : ""}`;
}

function lgSetAdChannel(ch) {
  LG_AD_CH_FILTER = ch || "";
  document.querySelectorAll("#lgAdChannelPills .lg-pill").forEach((b) => {
    b.classList.toggle("active", (b.dataset.ch || "") === LG_AD_CH_FILTER);
  });
  lgRenderAdSpendsTable();
}

async function lgLoadAdsPanel() {
  const ym = ($("lgAdMonth") && $("lgAdMonth").value) || lgDefaultMonth();
  const seq = ++LG_AD_SEQ;
  try {
    const [accs, sp] = await Promise.all([
      api("/api/ads/accounts"),
      api(`/api/ads/spends?month=${encodeURIComponent(ym)}`),
    ]);
    if (seq !== LG_AD_SEQ) return;
    LG_AD_DATA = sp;
    const sum = sp.summary || {};
    const byCh = sum.by_channel || {};
    const tot = Number(sum.total || 0);
    const jzt = Number(byCh.jzt || 0);
    const cps = Number(byCh.cps || 0);
    const off = Number(byCh.offline || 0) + Number(byCh.other || 0);
    const pct = (v) => tot > 0 ? `${((v / tot) * 100).toFixed(1)}%` : "0%";
    const covRate = sp.coverage_rate != null
      ? Number(sp.coverage_rate)
      : (sum.coverage_rate != null ? Number(sum.coverage_rate) : (sp.coverage && sp.coverage.coverage_rate != null ? Number(sp.coverage.coverage_rate) : null));
    const missingDays = Array.isArray(sp.missing_days)
      ? sp.missing_days
      : (Array.isArray(sum.missing_days) ? sum.missing_days : (sp.coverage && Array.isArray(sp.coverage.missing_days) ? sp.coverage.missing_days : []));

    // 4 KPI 卡
    const kpiBox = $("lgAdKpis");
    if (kpiBox) {
      const covPctTxt = covRate != null ? `${(covRate <= 1 ? covRate * 100 : covRate).toFixed(1)}%` : "";
      kpiBox.innerHTML = `<div class="lg-kpis">
        <div class="lg-kpi accent-blue"><div class="lg-kpi-top"><span class="lg-kpi-label">${esc(ym)} 本地广告总消耗</span><span class="lg-badge lg-b-hq">${sum.row_count || 0} 条</span></div><div class="lg-kpi-val">${lgMoney(tot)}</div><div class="lg-kpi-sub"><span>直接计入月度管理利润表</span>${covPctTxt ? `<span class="lg-badge ${missingDays.length ? "lg-b-warn" : "lg-b-ok"}">日表覆盖 ${covPctTxt}</span>` : ""}</div></div>
        <div class="lg-kpi accent-indigo"><div class="lg-kpi-top"><span class="lg-kpi-label">京准通消耗</span><span class="lg-badge lg-b-period">${pct(jzt)}</span></div><div class="lg-kpi-val">${lgMoney(jzt)}</div><div class="lg-kpi-sub"><span>来自 jdfenxi 财务每日消耗</span></div></div>
        <div class="lg-kpi accent-amber"><div class="lg-kpi-top"><span class="lg-kpi-label">团长 CPS 佣金</span><span class="lg-badge lg-b-amort">${pct(cps)}</span></div><div class="lg-kpi-val">${lgMoney(cps)}</div><div class="lg-kpi-sub"><span>按活动完成日口径同步</span></div></div>
        <div class="lg-kpi accent-green"><div class="lg-kpi-top"><span class="lg-kpi-label">线下 / 其他推广</span><span class="lg-badge lg-b-ok">${pct(off)}</span></div><div class="lg-kpi-val">${lgMoney(off)}</div><div class="lg-kpi-sub"><span>手工补录统一归口</span></div></div>
      </div>`;
    }

    // 日表覆盖率 / 缺失日期提示
    const covBox = $("lgAdCoverageBox");
    if (covBox) {
      if (missingDays.length) {
        const covPctTxt = covRate != null ? `（覆盖率 ${(covRate <= 1 ? covRate * 100 : covRate).toFixed(1)}%）` : "";
        const shownDays = missingDays.slice(0, 10).map((d) => esc(String(d))).join("、");
        const moreTxt = missingDays.length > 10 ? ` 等共 ${missingDays.length} 天` : `（共 ${missingDays.length} 天）`;
        covBox.innerHTML = `<div class="lg-banner warn">⚠ <div style="flex:1;"><strong>${esc(ym)} 本地广告日表存在缺口${covPctTxt}：</strong>缺失日期 ${shownDays}${moreTxt}。建议点上方「一键从 jdfenxi 同步本月」补全。</div></div>`;
      } else if (covRate != null) {
        const rateNum = covRate <= 1 ? covRate * 100 : covRate;
        covBox.innerHTML = rateNum >= 99.9
          ? `<div class="lg-banner ok">✓ <span>${esc(ym)} 本地广告日表日期覆盖率 <strong>${rateNum.toFixed(1)}%</strong>，无缺失日期。</span></div>`
          : `<div class="lg-banner info">ℹ <span>${esc(ym)} 本地广告日表日期覆盖率 <strong>${rateNum.toFixed(1)}%</strong>。</span></div>`;
      } else {
        covBox.innerHTML = "";
      }
    }

    // 店铺消耗横向堆叠条
    const chartBox = $("lgAdStoreChart");
    if (chartBox) {
      const byAcc = sum.by_account || [];
      const maxAcc = byAcc.length ? Math.max(...byAcc.map((a) => Number(a.total || 0)), 1) : 1;
      chartBox.innerHTML = byAcc.length
        ? `<div class="lg-bars">${byAcc.map((a) => {
            const jztW = ((Number(a.jzt || 0) / maxAcc) * 100).toFixed(1);
            const cpsW = ((Number(a.cps || 0) / maxAcc) * 100).toFixed(1);
            const offW = (((Number(a.offline || 0) + Number(a.other || 0)) / maxAcc) * 100).toFixed(1);
            return `<div class="lg-bar-row">
              <div class="lg-bar-top">
                <span><strong>${esc(a.label)}</strong> ${lgScopeBadge(a.warehouse_key === "hq" ? "hq" : "warehouse", a.warehouse_name)}</span>
                <span class="lg-num"><strong>${lgMoney(a.total)}</strong></span>
              </div>
              <div class="lg-bar-track">
                ${Number(a.jzt || 0) > 0 ? `<div class="lg-bar-fill" style="width:${jztW}%;background:#2563eb;border-radius:0;" title="京准通 ${lgMoney(a.jzt)}"></div>` : ""}
                ${Number(a.cps || 0) > 0 ? `<div class="lg-bar-fill" style="width:${cpsW}%;background:#f59e0b;border-radius:0;" title="CPS ${lgMoney(a.cps)}"></div>` : ""}
                ${(Number(a.offline || 0) + Number(a.other || 0)) > 0 ? `<div class="lg-bar-fill" style="width:${offW}%;background:#10b981;border-radius:0;" title="线下/其他"></div>` : ""}
              </div>
              <div class="hint">京准通 ${lgMoney(a.jzt)} · CPS ${lgMoney(a.cps)}${(a.offline || a.other) ? ` · 线下 ${lgMoney((a.offline || 0) + (a.other || 0))}` : ""}</div>
            </div>`;
          }).join("")}</div>`
        : `<div class="lg-empty" style="padding:22px;"><div class="lg-empty-sub">本月暂无店铺消耗数据，点击右上角「一键同步」</div></div>`;
    }

    // 店铺账号映射表（行内下拉直接切分仓）
    const accBox = $("lgAdAccList");
    if (accBox) {
      const list = accs.items || [];
      accBox.innerHTML = list.length ? `<div class="table-wrap"><table class="table">
        <thead><tr><th>账号 Key</th><th>店铺名</th><th>归属分仓 / 总部（实时保存）</th><th style="text-align:right;">操作</th></tr></thead>
        <tbody>${list.map((a) => `<tr>
          <td><code style="font-size:11.5px;">${esc(a.account_key)}</code></td>
          <td><strong>${esc(a.label)}</strong></td>
          <td>
            <select style="min-width:140px;padding:4px 8px;" onchange="lgUpdateAdAccWh('${esc(a.account_key)}','${esc(a.label)}','${esc(a.platform || "jd")}',this.value)">
              ${lgScopeOptions(a.warehouse_key)}
            </select>
          </td>
          <td style="text-align:right;"><button class="btn sm ghost" style="color:var(--red);" onclick="lgDeleteAdAcc(${a.id})">删</button></td>
        </tr>`).join("")}</tbody></table></div>` : `<div class="hint" style="padding:10px 0;">暂无账号配置，点右上角同步即可自动发现</div>`;
    }

    // 渠道筛选胶囊
    const chBox = $("lgAdChannelPills");
    if (chBox) {
      const chs = [
        ["", "全部渠道"],
        ["jzt", "京准通"],
        ["cps", "团长CPS"],
        ["offline", "线下推广"],
        ["other", "其他投放"],
      ];
      chBox.innerHTML = chs.map(([k, lbl]) =>
        `<button type="button" class="lg-pill${LG_AD_CH_FILTER === k ? " active" : ""}" data-ch="${k}" onclick="lgSetAdChannel('${k}')">${lbl}</button>`
      ).join("");
    }
    lgRenderAdSpendsTable();
  } catch (e) { toast(e.message); }
}

async function lgUpdateAdAccWh(account_key, label, platform, warehouse_key) {
  return ActionGuard.run(`lgAdAccWh:${account_key}`, async () => {
    try {
      await api("/api/ads/accounts", "POST", { account_key, label, platform, warehouse_key });
      toast(`已更新「${label}」归属，历史消耗已同步刷新`);
      lgLoadAdsPanel();
    } catch (e) { toast(e.message || "更新失败"); }
  });
}

async function lgSaveAdAccount() {
  const account_key = ($("lgAdAccKey").value || "").trim();
  const label = ($("lgAdAccLabel").value || "").trim();
  const warehouse_key = $("lgAdAccWh").value || "hq";
  if (!account_key) return toast("请输入账号 key（如 main / b / acct3）");
  return ActionGuard.run("lgSaveAdAcc", async () => {
    try {
      await api("/api/ads/accounts", "POST", { account_key, label: label || account_key, warehouse_key, platform: "jd" });
      toast("店铺账号归属已保存");
      $("lgAdAccKey").value = ""; $("lgAdAccLabel").value = "";
      lgLoadAdsPanel();
    } catch (e) { toast(e.message); }
  });
}

async function lgDeleteAdAcc(id) {
  if (!confirm("确认删除该广告账号配置？")) return;
  return ActionGuard.run(`lgDelAdAcc:${id}`, async () => {
    try {
      await api(`/api/ads/accounts/${id}`, "DELETE");
      lgLoadAdsPanel();
    } catch (e) { toast(e.message); }
  });
}

async function lgSyncJdfenxi() {
  const ym = ($("lgAdMonth") && $("lgAdMonth").value) || lgDefaultMonth();
  const dateTo = lgMonthLastDay(ym);
  const btn = $("lgAdSyncBtn");
  return ActionGuard.run("lgSyncJdfenxi", async () => {
    try {
      const d = await api("/api/ads/sync-jdfenxi", "POST", { date_from: `${ym}-01`, date_to: dateTo, async_queue: true });
      toast(d.message || "已加入广告花费同步队列", 4000);
      if (window.TaskQueue) TaskQueue.poll(true);
    } catch (e) {
      toast(e.message || "同步失败");
    }
  }, { btn, loadingText: "入队中…" });
}

async function lgAddManualAdSpend() {
  const date = $("lgAdManualDate").value;
  const channel = $("lgAdManualChannel").value || "offline";
  const warehouse_key = $("lgAdManualWh").value || "hq";
  const spend = Number($("lgAdManualAmt").value || 0);
  const remark = ($("lgAdManualRemark").value || "").trim();
  if (!date || spend <= 0) return toast("请填写日期与大于 0 的金额");
  return ActionGuard.run("lgAddAdSpend", async () => {
    try {
      await api("/api/ads/spends", "POST", { date, channel, warehouse_key, spend, remark });
      toast("广告消耗已录入");
      $("lgAdManualAmt").value = ""; $("lgAdManualRemark").value = "";
      lgLoadAdsPanel();
    } catch (e) { toast(e.message); }
  });
}

async function lgDeleteAdSpend(id) {
  if (!confirm("确认删除该条广告消耗记录？")) return;
  return ActionGuard.run(`lgDelAdSpend:${id}`, async () => {
    try {
      await api(`/api/ads/spends/${id}`, "DELETE");
      lgLoadAdsPanel();
    } catch (e) { toast(e.message); }
  });
}
