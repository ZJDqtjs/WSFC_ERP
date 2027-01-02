/* ==================== 统一财务报表 v2：可展开利润树 · 耗材速览 · 资金与审计子页签 ==================== */
let REP_BIZ_VIEW = "direct"; // direct | company | jd_deal | delivery_reference
let REP_FUNDS_SUB = "rep-panel-cash";
let REP_AUDIT_SUB = "rep-panel-basis";
let REP_PT_DATA = null;
let REP_PT_SEQ = 0;
let REP_PT_EXPANDED = new Set(["material"]);
let REP_PT_HIGHLIGHT = "";
let REP_PT_SIDE_KEY = "";
let REP_PT_SIDE_SEQ = 0;
let REP_AGING_DIR = "payable";
let REP_AGING_SEQ = 0;
let REP_HEALTH_SEQ = 0;
let REP_CONSUME_SUB = "all"; // 包材二级分类过滤（all | carton | foam_box | coolant ...）

const REP_BIZ_LABELS = {
  direct: { title: "直发经营", desc: "纯电商直发（自发 + 代发），彻底排除入仓送货，刷单与货款回收单列" },
  company: { title: "公司合并", desc: "直发经营 + 京东入仓（已同步时计入，绝不拿送货额冒充成交）+ 总部公共费用" },
  jd_deal: { title: "京东入仓", desc: "京东入仓独立视角（成交/备货成本与入仓运输/TC仓储费用）" },
  delivery_reference: { title: "送货备查", desc: "兼容原「含入仓送货」备货台账口径，仅作历史核对参考" },
};

const REP_QUALITY_UI = {
  confirmed: { text: "已核实", cls: "q-confirmed" },
  estimated: { text: "暂估口径", cls: "q-estimated" },
  incomplete: { text: "数据不完整", cls: "q-incomplete" },
  na: { text: "无营收", cls: "q-estimated" },
};

/** 严格按同单位汇总数量：永不跨单位相加（如「个」与「卷」分列展示） */
function summarizeUnitQuantitiesClient(items) {
  const byUnit = new Map();
  for (const it of (items || [])) {
    const qty = Number(it.qty != null ? it.qty : it.quantity) || 0;
    if (qty <= 0) continue;
    const u = String(it.unit || "").trim() || "单位";
    byUnit.set(u, (byUnit.get(u) || 0) + qty);
  }
  const list = Array.from(byUnit.entries())
    .map(([unit, qty]) => ({ unit, qty: Math.round(qty * 10000) / 10000 }))
    .sort((a, b) => b.qty - a.qty);
  const single = list.length === 1 ? list[0] : null;
  const text = list.length
    ? list.map((x) => `${fmtNum(x.qty)} ${x.unit}`).join(" + ")
    : "—";
  return { list, single, text };
}

function repActiveMonth() {
  const to = ($("repDateTo") && $("repDateTo").value) || "";
  const from = ($("repDateFrom") && $("repDateFrom").value) || "";
  const src = to || from;
  if (/^\d{4}-\d{2}/.test(src)) return src.slice(0, 7);
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
}

function repWhScopeParam() {
  return REP_SCOPE === "all" ? "all" : (REP_WH || "all");
}

function repSyncBizViewUi() {
  const seg = $("repBizViewSeg");
  if (seg) {
    seg.querySelectorAll(".seg-item").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === REP_BIZ_VIEW);
    });
  }
  // 将「直发经营」视角自动同步到「商品与耗材」的排除入仓送货勾选项，避免口径割裂
  const noDel = $("repGoodsNoDelivery");
  const bizSel = $("repGoodsBusiness");
  if (noDel && bizSel) {
    if (REP_BIZ_VIEW === "direct") {
      if (bizSel.value === "delivery") bizSel.value = "all";
      noDel.checked = true;
    } else if (REP_BIZ_VIEW === "delivery_reference") {
      noDel.checked = false;
    } else if (REP_BIZ_VIEW === "jd_deal") {
      bizSel.value = "delivery";
      noDel.checked = false;
    }
  }
}

function repSetBizView(view) {
  if (!REP_BIZ_LABELS[view]) return;
  REP_BIZ_VIEW = view;
  repSyncBizViewUi();
  REP_TAB_LOADED.delete("rep-panel-profit");
  REP_TAB_LOADED.delete("rep-panel-goods");
  REP_CONS_KEY = "";
  const active = repActivePanelId();
  if (active === "rep-panel-profit") {
    loadProfitTreePanel(repCurrentCtx(), REP_REQ_SEQ, true);
  } else if (active === "rep-panel-goods") {
    _repLoadPanel("rep-panel-goods", REP_REQ_SEQ, true);
  }
}

/* ==================== 导出标准 6 Sheet 财务 Excel ==================== */
async function repExportFinanceExcel() {
  const ym = repActiveMonth();
  const wh = repWhScopeParam();
  const btn = $("repExportXlsxBtn");
  const run = async () => {
    const url = routePath(`/api/report/export.xlsx?month=${encodeURIComponent(ym)}&wh=${encodeURIComponent(wh)}`);
    const res = await fetch(url);
    if (res.status === 401) { if (typeof showLogin === "function") showLogin(); return; }
    if (!res.ok) {
      let msg = `导出失败 (${res.status})`;
      try { const j = await res.json(); msg = j.detail || msg; } catch (_) {}
      throw new Error(msg);
    }
    const blob = await res.blob();
    const cd = res.headers.get("content-disposition") || "";
    let filename = `财务经营报表_${ym}_${wh}.xlsx`;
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
  };
  if (typeof ActionGuard !== "undefined" && ActionGuard && typeof ActionGuard.run === "function") {
    return ActionGuard.run("repExportFinanceExcel", async () => {
      try { await run(); } catch (e) { toast(e.message || "导出 Excel 失败"); }
    }, { btn, loadingText: "导出中…" });
  }
  try { await run(); } catch (e) { toast(e.message || "导出 Excel 失败"); }
}

/* ==================== 利润总览主引擎 ==================== */
async function loadProfitTreePanel(ctx, parentSeq, force) {
  const seq = ++REP_PT_SEQ;
  const kpiBox = $("repPtKpis");
  const treeBox = $("repPtTreeBox");
  const matBox = $("repPtMatBox");
  if (kpiBox && (!REP_PT_DATA || force)) {
    kpiBox.innerHTML = `<div class="card" style="grid-column:1/-1;text-align:center;padding:24px;color:var(--muted);">正在按「${esc(REP_BIZ_LABELS[REP_BIZ_VIEW].title)}」口径汇总经营利润树…</div>`;
  }
  try {
    const wh = ctx.all ? "all" : (REP_WH || "");
    const qs = new URLSearchParams({
      date_from: ctx.from || "",
      date_to: ctx.to || "",
      wh: wh || "all",
      business_view: REP_BIZ_VIEW,
    });
    const d = await repFetch(`/api/report/v2/profit-tree?${qs.toString()}`, 30000);
    if (seq !== REP_PT_SEQ || (parentSeq != null && parentSeq !== REP_REQ_SEQ)) return false;
    REP_PT_DATA = d;
    const rh = $("repRangeHint");
    if (rh && d.query) {
      const bvInfo = REP_BIZ_LABELS[d.query.business_view] || REP_BIZ_LABELS.direct;
      rh.textContent = `统计区间 ${d.query.date_from || "最早"} ~ ${d.query.date_to || "最新"} · ${d.query.warehouse_name || ""} · ${bvInfo.title}`;
    }
    repRenderMetaAlert("repPtMetaWarn", d.meta);
    renderProfitTreeKpis(d);
    renderProfitTreeGaps(d);
    renderProfitTreeTable(d);
    renderProfitTreeMaterials(d);
    renderProfitTreeCashHealth(d);
    // 侧边近 6 月趋势 & 分仓贡献采用非阻塞懒加载，绝不拖慢主利润树首屏
    loadProfitTreeSideInsights(d);
    return true;
  } catch (e) {
    if (seq !== REP_PT_SEQ) return false;
    if (kpiBox) kpiBox.innerHTML = `<div class="alert danger" style="grid-column:1/-1;">利润总览加载失败：${esc(e.message)}</div>`;
    if (treeBox) treeBox.innerHTML = "";
    if (matBox) matBox.innerHTML = "";
    return false;
  }
}

function renderProfitTreeKpis(d) {
  const box = $("repPtKpis");
  if (!box) return;
  const k = d.kpis || {};
  const q = d.query || {};
  const qUi = REP_QUALITY_UI[k.quality] || REP_QUALITY_UI.estimated;
  const bv = REP_BIZ_LABELS[q.business_view] || REP_BIZ_LABELS.direct;
  const net = Number(k.operating_net_profit || 0);
  const gm = Number(k.fulfillment_gross_profit || 0);
  const postAd = Number(k.post_ad_profit || 0);
  const rev = Number(k.revenue || 0);
  const ad = Number(k.ad_spend || 0);
  const jstGross = Number(k.jst_gross_revenue || 0);
  const showJstGross = q.business_view !== "jd_deal" && jstGross > 0.004;
  const revCardTitle = showJstGross ? "聚水潭出库收入（未扣点）" : (q.business_view === "jd_deal" ? "主营业务收入" : "主营业务收入（未扣点）");
  const revCardVal = showJstGross ? jstGross : Number(k.gross_revenue != null ? k.gross_revenue : rev);
  const revCardSub = showJstGross
    ? `聚水潭 ${fmtNum(k.jst_order_count || 0)} 单 · 扣点 ${fmtMoney(k.jst_deduction || 0)}（${Number(k.jst_deduction_rate || 0).toFixed(2)}%）<br>全渠道未扣点 ${fmtMoney(k.gross_revenue || rev)} → 净实收 ${fmtMoney(rev)}`
    : `出库 ${fmtNum(k.order_count || 0)} 单${k.return_count ? ` · 退货 ${fmtNum(k.return_count)} 单` : ""}${q.business_view === "direct" ? " · 不含入仓送货" : ""}`;

  box.innerHTML = `
    <div class="rep-pt-kpi kpi-blue">
      <div class="rep-pt-kpi-head">
        <span>${revCardTitle}</span>
        <span class="pt-tag">${esc(bv.title)}</span>
      </div>
      <div class="rep-pt-kpi-val">${fmtMoney(revCardVal)}</div>
      <div class="rep-pt-kpi-sub">${revCardSub}</div>
    </div>
    <div class="rep-pt-kpi kpi-indigo">
      <div class="rep-pt-kpi-head">
        <span>履约后毛利（不含广告）</span>
        <span class="pt-tag">毛利率 ${Number(k.fulfillment_gross_margin || 0).toFixed(1)}%</span>
      </div>
      <div class="rep-pt-kpi-val" style="color:${gm >= 0 ? "var(--text)" : "var(--red)"}">${fmtMoney(gm)}</div>
      <div class="rep-pt-kpi-sub">已扣商品本体 + 包材 + 快递 + 人工</div>
    </div>
    <div class="rep-pt-kpi kpi-amber">
      <div class="rep-pt-kpi-head">
        <span>广告后贡献利润</span>
        <span class="pt-tag">费率 ${Number(k.ad_rate || 0).toFixed(1)}%</span>
      </div>
      <div class="rep-pt-kpi-val" style="color:${postAd >= 0 ? "var(--text)" : "var(--red)"}">${fmtMoney(postAd)}</div>
      <div class="rep-pt-kpi-sub">${Number(k.excluded_wh_ad_spend || 0) > 0.004 ? `直发广告 ${fmtMoney(ad)}（已剔除入仓广告 ${fmtMoney(k.excluded_wh_ad_spend)}）` : `广告消耗 ${fmtMoney(ad)}（不含充值预付）`}<br>京准通 ${fmtMoney(k.ad_jzt || 0)} + CPS ${fmtMoney(k.ad_cps || 0)}${Number(k.ad_offline || 0) > 0.004 ? ` + 线下 ${fmtMoney(k.ad_offline)}` : ""}</div>
    </div>
    <div class="rep-pt-kpi ${net >= 0 ? "kpi-green" : "kpi-red"}">
      <div class="rep-pt-kpi-head">
        <span>经营核算净利</span>
        <span class="rep-q-pill ${qUi.cls}">${qUi.text}</span>
      </div>
      <div class="rep-pt-kpi-val" style="color:${net >= 0 ? "var(--green)" : "var(--red)"}">${fmtMoney(net)}</div>
      <div class="rep-pt-kpi-sub">净利率 ${Number(k.operating_net_margin || 0).toFixed(1)}% · 扣期间费/待摊/估实调差</div>
    </div>`;
}

function ptGapActionHtml(text) {
  const s = String(text || "");
  if (s.includes("快递月结账单")) {
    return `<button class="btn sm secondary" onclick="goPage('ledger');setTimeout(()=>lgSwitchTab('reconcile'),60)">去导入快递账单 →</button>`;
  }
  if (s.includes("广告")) {
    return `<button class="btn sm secondary" onclick="goPage('ledger');setTimeout(()=>lgSwitchTab('ads'),60)">去同步本地广告 →</button>`;
  }
  if (s.includes("实发工资")) {
    return `<button class="btn sm secondary" onclick="goPage('ledger');setTimeout(()=>lgSwitchTab('ai'),60)">去 AI 随手记录入 →</button>`;
  }
  if (s.includes("零成本")) {
    return `<button class="btn sm secondary" onclick="ptOpenGoodsTab()">去商品明细核对 →</button>`;
  }
  if (s.includes("京东入仓")) {
    return `<button class="btn sm secondary" onclick="goPage('adprofit')">去广告利润查看 →</button>`;
  }
  return "";
}

function renderProfitTreeGaps(d) {
  const box = $("repPtGaps");
  if (!box) return;
  const gaps = Array.isArray(d.gaps) ? d.gaps : [];
  if (!gaps.length) {
    box.innerHTML = "";
    box.style.display = "none";
    return;
  }
  box.style.display = "";
  box.innerHTML = gaps.map((g) => {
    const cls = g.level === "err" ? "sev-danger" : (g.level === "warn" ? "sev-warn" : "sev-info");
    const ico = g.level === "err" ? "🚨" : (g.level === "warn" ? "⚠" : "ℹ");
    const act = ptGapActionHtml(g.text);
    return `<div class="rep-pt-gap ${cls}">
      <span>${ico} ${esc(g.text || "")}</span>
      ${act}
    </div>`;
  }).join("");
}

function ptToggleNode(id) {
  if (REP_PT_EXPANDED.has(id)) REP_PT_EXPANDED.delete(id);
  else REP_PT_EXPANDED.add(id);
  if (REP_PT_DATA) renderProfitTreeTable(REP_PT_DATA);
}

function ptExpandAllDeductions(open) {
  if (!REP_PT_DATA) return;
  const dedNode = (REP_PT_DATA.nodes || []).find((n) => n.id === "platform_deduction");
  if (!dedNode) return;
  if (open) {
    REP_PT_EXPANDED.add("platform_deduction");
    (dedNode.children || []).forEach((c) => {
      if (c.children && c.children.length) REP_PT_EXPANDED.add(c.id);
    });
  } else {
    REP_PT_EXPANDED.delete("platform_deduction");
    (dedNode.children || []).forEach((c) => REP_PT_EXPANDED.delete(c.id));
  }
  renderProfitTreeTable(REP_PT_DATA);
  if (open) {
    const row = document.querySelector('tr[data-pt-id="platform_deduction"]');
    if (row) row.scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

function ptExpandAllMaterials(open) {
  if (!REP_PT_DATA) return;
  const matNode = (REP_PT_DATA.nodes || []).find((n) => n.id === "material");
  if (open) {
    REP_PT_EXPANDED.add("material");
    if (matNode && Array.isArray(matNode.children)) {
      matNode.children.forEach((c) => {
        if (c.children && c.children.length) REP_PT_EXPANDED.add(c.id);
      });
    }
  } else {
    REP_PT_EXPANDED.clear();
  }
  renderProfitTreeTable(REP_PT_DATA);
}

function ptExpandMaterial(code) {
  if (!code) return;
  REP_PT_EXPANDED.add("material");
  REP_PT_EXPANDED.add(`material.${code}`);
  REP_PT_HIGHLIGHT = `material.${code}`;
  if (REP_PT_DATA) renderProfitTreeTable(REP_PT_DATA);
  const row = document.querySelector(`tr[data-pt-id="material.${code}"]`);
  if (row) row.scrollIntoView({ behavior: "smooth", block: "center" });
}

function ptOpenGoodsTab(business, consumeKind, subCode, kw) {
  const btn = document.querySelector('#repSeg .seg-item[data-panel="rep-panel-goods"]');
  if (business && $("repGoodsBusiness")) $("repGoodsBusiness").value = business;
  if ($("repGoodsKw") && kw !== undefined) $("repGoodsKw").value = kw;
  if (consumeKind) {
    REP_SPEC_VIEW = "consume";
    REP_CONSUME_KIND = consumeKind;
    REP_CONSUME_SUB = subCode || "all";
  }
  if (btn) repTab(btn);
  if (kw !== undefined && !consumeKind) {
    setTimeout(() => {
      if (typeof renderReportGoods === "function") renderReportGoods();
    }, 100);
  }
  if (consumeKind) {
    setTimeout(() => {
      repSpecSetView("consume");
      REP_CONSUME_KIND = consumeKind;
      REP_CONSUME_SUB = subCode || "all";
      renderSpecView();
      const tbl = $("repSpecTable");
      if (tbl) tbl.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 120);
  }
}

function ptJumpToConsume(code) {
  ptOpenGoodsTab("", "包材", code || "all");
}

function renderProfitTreeTable(d) {
  const box = $("repPtTreeBox");
  if (!box) return;
  const nodes = Array.isArray(d.nodes) ? d.nodes : [];
  const bv = REP_BIZ_LABELS[(d.query && d.query.business_view) || REP_BIZ_VIEW] || REP_BIZ_LABELS.direct;
  const descEl = $("repPtViewDesc");
  if (descEl) descEl.textContent = bv.desc;

  if (!nodes.length) {
    box.innerHTML = `<div class="empty">当前区间暂无经营数据</div>`;
    return;
  }

  const rowsHtml = [];
  const renderNode = (node, depth) => {
    const kids = Array.isArray(node.children) ? node.children : [];
    const hasKids = kids.length > 0;
    const isOpen = hasKids && REP_PT_EXPANDED.has(node.id);
    const isSubtotal = node.kind === "subtotal";
    const isTotal = node.kind === "total";
    const isHi = REP_PT_HIGHLIGHT && REP_PT_HIGHLIGHT === node.id;
    const amt = Number(node.amount || 0);
    const share = node.share_pct != null ? `${Number(node.share_pct).toFixed(1)}%` : "—";
    const pad = depth * 20;

    let qtyHtml = "—";
    if (node.qty_text) {
      qtyHtml = `<span class="pt-qty-badge">${esc(node.qty_text)}</span>`;
    } else if (node.quantity != null && Number(node.quantity) > 0) {
      qtyHtml = `<span class="pt-qty-badge">${fmtNum(node.quantity)} ${esc(node.unit || "")}</span>`;
    }
    const avgHtml = node.avg_cost != null && Number(node.avg_cost) > 0
      ? `<div class="pt-note">均价 ¥${Number(node.avg_cost).toFixed(4)}${node.unit ? "/" + esc(node.unit) : ""}</div>`
      : "";

    let amtColor = "";
    if (isTotal || isSubtotal) {
      amtColor = amt >= 0 ? "var(--green)" : "var(--red)";
    } else if (depth === 0 && node.kind === "section") {
      amtColor = "var(--primary)";
    } else if (amt > 0.004 && (node.kind === "adjust" || node.kind === "special")) {
      amtColor = "var(--green)";
    }

    let actionBtn = "";
    const dr = node.drilldown;
    if (dr && dr.type === "material_ledger") {
      actionBtn = `<button type="button" class="btn sm ghost" onclick="event.stopPropagation();openMaterialLedgerModal('${esc(dr.sub_category_code || "")}','${esc(dr.product_name || "")}','${esc(node.label || "")}')">流水</button>`;
    } else if (dr && dr.type === "goods") {
      actionBtn = `<button type="button" class="btn sm ghost" onclick="event.stopPropagation();ptOpenGoodsTab('${esc(dr.business || "all")}', '', '', ${dr.kw ? `'${esc(dr.kw)}'` : "undefined"})">明细</button>`;
    }

    const rowClasses = [
      hasKids ? "pt-row-expandable" : "",
      isSubtotal ? "pt-row-subtotal" : "",
      isTotal ? "pt-row-total" : "",
      isHi ? "pt-row-highlight" : "",
    ].filter(Boolean).join(" ");

    rowsHtml.push(`<tr class="${rowClasses}" data-pt-id="${esc(node.id)}"${hasKids ? ` onclick="ptToggleNode('${esc(node.id)}')"` : ""}>
      <td>
        <div class="pt-node-cell" style="padding-left:${pad}px;">
          ${hasKids
            ? `<span class="pt-chev${isOpen ? " is-open" : ""}">▸</span>`
            : `<span class="pt-chev-spacer"></span>`}
          <div>
            <div>${depth === 0 && !isSubtotal && !isTotal ? `<b>${esc(node.label)}</b>` : esc(node.label)}
              ${node.id && node.id.startsWith("material.") && depth === 1 ? `<span class="pt-tag tag-mat">${node.item_count || 0}种</span>` : ""}
              ${node.id && node.id.startsWith("deduction.shop.") && node.rate_pct != null ? `<span class="pt-tag tag-est">扣点率 ${Number(node.rate_pct).toFixed(2)}%</span>` : ""}
            </div>
            ${node.note ? `<div class="pt-note">${esc(node.note)}</div>` : ""}
          </div>
        </div>
      </td>
      <td class="num mono">${qtyHtml}${avgHtml}</td>
      <td class="num mono" style="${amtColor ? `color:${amtColor};` : ""}"><b>${fmtMoney(amt)}</b></td>
      <td class="num mono muted">${share}</td>
      <td class="right" style="width:66px;">${actionBtn}</td>
    </tr>`);

    if (isOpen) {
      kids.forEach((child) => renderNode(child, depth + 1));
    }
  };

  nodes.forEach((n) => renderNode(n, 0));

  box.innerHTML = `<div class="table-wrap"><table class="pt-table">
    <thead><tr>
      <th>经营损益项目（点击带 ▸ 行逐层穿透）</th>
      <th class="num" style="width:150px;">数量 / 均价</th>
      <th class="num" style="width:130px;">金额</th>
      <th class="num" style="width:74px;">占收入</th>
      <th style="width:66px;"></th>
    </tr></thead>
    <tbody>${rowsHtml.join("")}</tbody>
  </table></div>`;
}

function renderProfitTreeMaterials(d) {
  const box = $("repPtMatBox");
  const hint = $("repPtMatHint");
  if (!box) return;
  const list = Array.isArray(d.material_highlights) ? d.material_highlights : [];
  const totalMat = Number(d.material_consumption_total || 0);
  if (hint) hint.textContent = totalMat > 0 ? `合计 ${fmtMoney(totalMat)}` : "";
  if (!list.length) {
    box.innerHTML = `<div class="empty" style="padding:20px 10px;">本期无包材耗材消耗记录</div>`;
    return;
  }
  box.innerHTML = `<div class="pt-mat-list">${list.map((g) => {
    const qtyTxt = g.primary_quantity != null
      ? `${fmtNum(g.primary_quantity)} ${esc(g.primary_unit || "")}`
      : (g.unit_totals || []).map((u) => `${fmtNum(u.quantity)} ${esc(u.unit)}`).join(" + ") || "—";
    const avgTxt = g.weighted_unit_cost != null && g.primary_unit
      ? `均价 ¥${Number(g.weighted_unit_cost).toFixed(4)}/${esc(g.primary_unit)}`
      : `${g.item_count || 0} 种规格`;
    const pct = Math.max(2, Math.min(100, Number(g.share_pct || 0)));
    return `<div class="pt-mat-item">
      <div class="pt-mat-top">
        <div class="pt-mat-name">${esc(g.name)} <span class="pt-tag">${g.item_count || 0} 种</span></div>
        <div class="pt-mat-amt">${fmtMoney(g.amount)}</div>
      </div>
      <div class="pt-mat-mid">
        <span class="pt-mat-qty">消耗 ${qtyTxt}</span>
        <span>${avgTxt} · 占包材 ${Number(g.share_pct || 0).toFixed(1)}%</span>
      </div>
      <div class="pt-mat-bar"><i style="width:${pct.toFixed(1)}%"></i></div>
      <div class="pt-mat-actions">
        <button type="button" class="btn sm ghost" onclick="ptExpandMaterial('${esc(g.code)}')">在利润树展开</button>
        <button type="button" class="btn sm ghost" onclick="ptJumpToConsume('${esc(g.code)}')">耗材排行 →</button>
        <button type="button" class="btn sm ghost" onclick="openMaterialLedgerModal('${esc(g.code)}','','${esc(g.name)}')">看流水</button>
      </div>
    </div>`;
  }).join("")}</div>`;
}

function renderProfitTreeCashHealth(d) {
  const box = $("repPtCashHealth");
  if (!box) return;
  const ch = d.cash_health || {};
  const cov = ch.purchase_coverage_rate;
  const covTxt = cov != null ? `${Number(cov).toFixed(1)}%` : "—";
  const covColor = cov == null ? "var(--muted)" : (cov >= 80 && cov <= 125 ? "var(--green)" : "var(--amber)");
  box.innerHTML = `
    <div class="pt-cash-cell">
      <div class="pt-cash-label">实付采货 vs 结转货品（覆盖率）</div>
      <div class="pt-cash-val">${fmtMoney(ch.ledger_goods_purchase || 0)} <span style="font-size:12px;font-weight:600;color:${covColor};">(${covTxt})</span></div>
      <div class="pt-cash-sub">已付采购期望 ${fmtMoney(ch.expected_paid_purchase || 0)} · 结转货品 ${fmtMoney(ch.goods_cogs || 0)}</div>
    </div>
    <div class="pt-cash-cell">
      <div class="pt-cash-label">未付应付账款（挂账）</div>
      <div class="pt-cash-val" style="color:${Number(ch.unpaid_payables || 0) > 0 ? "var(--amber)" : "var(--text)"}">${fmtMoney(ch.unpaid_payables || 0)}</div>
      <div class="pt-cash-sub"><button type="button" class="btn-link" onclick="ptOpenFundsSub('rep-panel-aging','payable')">查看应付账龄 →</button></div>
    </div>
    <div class="pt-cash-cell">
      <div class="pt-cash-label">未收应收款项（待回款）</div>
      <div class="pt-cash-val" style="color:${Number(ch.unpaid_receivables || 0) > 0 ? "var(--primary)" : "var(--text)"}">${fmtMoney(ch.unpaid_receivables || 0)}</div>
      <div class="pt-cash-sub"><button type="button" class="btn-link" onclick="ptOpenFundsSub('rep-panel-aging','receivable')">查看应收账龄 →</button></div>
    </div>
    <div class="pt-cash-cell">
      <div class="pt-cash-label">隔离资产 / 广告充值 / 押金</div>
      <div class="pt-cash-val">${fmtMoney(ch.asset_transfer_total || 0)}</div>
      <div class="pt-cash-sub">仅作资金校验展示，不进入经营核算净利</div>
    </div>`;
}

async function loadProfitTreeSideInsights(d) {
  const q = d.query || {};
  const ym = (q.date_to || q.date_from || "").slice(0, 7) || repActiveMonth();
  const wh = q.wh || "all";
  const key = `${ym}|${wh}`;
  if (REP_PT_SIDE_KEY === key && $("repPtTrendBox") && $("repPtTrendBox").dataset.loaded === key) return;
  const seq = ++REP_PT_SIDE_SEQ;
  REP_PT_SIDE_KEY = key;
  const trendBox = $("repPtTrendBox");
  const whBox = $("repPtWhBox");
  if (trendBox) trendBox.innerHTML = `<div class="muted" style="padding:14px 0;">加载近 6 月趋势…</div>`;
  try {
    const ov = await repFetch(`/api/report/overview?month=${encodeURIComponent(ym)}&wh=${encodeURIComponent(wh)}`, 25000);
    if (seq !== REP_PT_SIDE_SEQ) return;
    renderPtMiniTrend(ov.trend || [], ym);
    renderPtMiniWhContrib(ov.warehouse_contributions || [], wh);
    if (trendBox) trendBox.dataset.loaded = key;
  } catch (e) {
    if (seq !== REP_PT_SIDE_SEQ) return;
    if (trendBox) trendBox.innerHTML = `<div class="muted" style="padding:10px 0;">趋势暂不可用：${esc(e.message)}</div>`;
    if (whBox) whBox.innerHTML = "";
  }
}

function renderPtMiniTrend(list, curMonth) {
  const box = $("repPtTrendBox");
  if (!box) return;
  if (!list.length) {
    box.innerHTML = `<div class="empty" style="padding:14px;">暂无月度趋势</div>`;
    return;
  }
  const maxAbs = Math.max(1, ...list.map((t) => Math.max(Math.abs(Number(t.revenue || 0)), Math.abs(Number(t.operating_net_profit || 0)))));
  box.innerHTML = `<div class="table-wrap"><table class="table">
    <thead><tr><th>月份</th><th class="num">主营收入</th><th class="num">经营毛利</th><th class="num">核算净利</th></tr></thead>
    <tbody>${list.map((t) => {
      const rev = Number(t.revenue || 0);
      const gp = Number(t.operating_gross_profit || 0);
      const net = Number(t.operating_net_profit != null ? t.operating_net_profit : (t.management_profit || 0));
      const cur = t.month === curMonth;
      const pct = Math.max(2, Math.round((Math.abs(rev) / maxAbs) * 100));
      return `<tr class="lg-wh-row${cur ? " is-active" : ""}" onclick="ptJumpToMonth('${esc(t.month)}')" title="点击切换到 ${esc(t.month)} 整月">
        <td class="mono"><b>${esc(t.month)}</b><div class="pt-mat-bar" style="margin-top:3px;"><i style="width:${pct}%;background:var(--primary);"></i></div></td>
        <td class="num mono">${fmtMoney(rev)}</td>
        <td class="num mono">${fmtMoney(gp)}</td>
        <td class="num mono" style="font-weight:700;color:${net >= 0 ? "var(--green)" : "var(--red)"}">${fmtMoney(net)}</td>
      </tr>`;
    }).join("")}</tbody>
  </table></div>`;
}

function renderPtMiniWhContrib(rows, activeWh) {
  const box = $("repPtWhBox");
  if (!box) return;
  if (!rows.length) {
    box.innerHTML = `<div class="empty" style="padding:14px;">暂无分仓贡献</div>`;
    return;
  }
  box.innerHTML = `<div class="table-wrap"><table class="table">
    <thead><tr><th>分仓</th><th class="num">收入</th><th class="num">核算净利</th></tr></thead>
    <tbody>${rows.map((w) => {
      const rev = Number(w.revenue || 0);
      const net = Number(w.operating_net_profit != null ? w.operating_net_profit : (w.management_profit || 0));
      const canDrill = w.warehouse_key && w.warehouse_key !== "hq" && w.warehouse_key !== "unallocated";
      const isAct = w.warehouse_key === activeWh;
      return `<tr class="${canDrill ? "lg-wh-row" : ""}${isAct ? " is-active" : ""}"${canDrill ? ` onclick="repViewWarehouse('${esc(w.warehouse_key)}')" title="点击下钻单仓"` : ""}>
        <td><b>${esc(w.warehouse_name || w.warehouse_key)}</b></td>
        <td class="num mono">${fmtMoney(rev)}</td>
        <td class="num mono" style="font-weight:700;color:${net >= 0 ? "var(--green)" : "var(--red)"}">${fmtMoney(net)}</td>
      </tr>`;
    }).join("")}</tbody>
  </table></div>`;
}

function ptJumpToMonth(ym) {
  const m = String(ym || "").match(/^(\d{4})-(\d{2})$/);
  if (!m) return;
  const lastDay = new Date(Number(m[1]), Number(m[2]), 0).getDate();
  if ($("repDateFrom")) $("repDateFrom").value = `${m[1]}-${m[2]}-01`;
  if ($("repDateTo")) $("repDateTo").value = `${m[1]}-${m[2]}-${String(lastDay).padStart(2, "0")}`;
  loadReport();
}

/* ==================== 包材耗材逐笔流水穿透弹窗 ==================== */
let MAT_LEDGER_STATE = null;

async function openMaterialLedgerModal(subCode, productName, titleLabel) {
  const ctx = repCurrentCtx();
  const excludeDelivery = REP_BIZ_VIEW === "direct" ? 1 : (sharedGoodsFilters().excludeDelivery ? 1 : 0);
  MAT_LEDGER_STATE = {
    subCode: subCode || "",
    productName: productName || "",
    title: titleLabel || productName || "包材耗材逐笔流水",
    from: ctx.from || "",
    to: ctx.to || "",
    wh: ctx.all ? "all" : (REP_WH || ""),
    excludeDelivery,
    items: [],
    nextCursor: null,
  };
  openModal(`
    <div class="card-head" style="margin-bottom:8px;">
      <h3>${esc(MAT_LEDGER_STATE.title)} · 扣减流水</h3>
      <div class="grow"></div>
      <span class="muted" id="matLedgerSummary">加载中…</span>
    </div>
    <div id="matLedgerBody" class="table-wrap"><div class="muted" style="padding:18px;">正在读取包材库存流水…</div></div>
    <div class="modal-foot">
      <button class="btn secondary" id="matLedgerMoreBtn" style="display:none;" onclick="loadMoreMaterialLedger()">加载下一页</button>
      <button class="btn" onclick="closeModal()">关闭</button>
    </div>`);
  if ($("modalBox")) $("modalBox").classList.add("wide");
  await loadMoreMaterialLedger();
}

async function loadMoreMaterialLedger() {
  const st = MAT_LEDGER_STATE;
  if (!st) return;
  const btn = $("matLedgerMoreBtn");
  if (btn) { btn.disabled = true; btn.textContent = "加载中…"; }
  try {
    const qs = new URLSearchParams({
      date_from: st.from,
      date_to: st.to,
      exclude_delivery: String(st.excludeDelivery),
      limit: "100",
    });
    if (st.wh) qs.set("wh", st.wh);
    if (st.subCode) qs.set("sub_category_code", st.subCode);
    if (st.productName) qs.set("product_name", st.productName);
    if (st.nextCursor) {
      if (st.nextCursor.cursor_date) qs.set("cursor_date", st.nextCursor.cursor_date);
      if (st.nextCursor.cursor_wh) qs.set("cursor_wh", st.nextCursor.cursor_wh);
      if (st.nextCursor.cursor_id != null) qs.set("cursor_id", String(st.nextCursor.cursor_id));
    }
    const d = await api(`/api/report/inventory-material-ledger?${qs.toString()}`);
    st.items = st.items.concat(d.items || []);
    st.nextCursor = d.next_cursor || null;

    const unitSum = summarizeUnitQuantitiesClient(st.items);
    const totalAmt = st.items.reduce((a, r) => a + (Number(r.amount) || 0), 0);
    const sumEl = $("matLedgerSummary");
    if (sumEl) {
      sumEl.innerHTML = `已加载 <b>${st.items.length}</b> 笔 · 数量 <b>${esc(unitSum.text)}</b> · 金额 <b>${fmtMoney(totalAmt)}</b>`;
    }
    const body = $("matLedgerBody");
    if (body) {
      body.innerHTML = `<table>
        <thead><tr><th>分仓</th><th>日期</th><th>关联单号</th><th>耗材名称</th><th>分组</th><th class="num">数量</th><th class="num">金额</th></tr></thead>
        <tbody>${st.items.length ? st.items.map((r) => `<tr>
          <td>${esc(r.warehouse || "")}</td>
          <td class="mono">${esc(r.date || "")}</td>
          <td class="mono">${esc(r.code || r.ref_type || "")}</td>
          <td><b>${esc(r.product_name || r.product || "")}</b></td>
          <td><span class="pt-tag tag-mat">${esc(r.sub_category_name || "包材")}</span></td>
          <td class="num mono">${fmtNum(r.quantity)} ${esc(r.unit || "")}</td>
          <td class="num mono"><b>${fmtMoney(r.amount)}</b></td>
        </tr>`).join("") : `<tr><td colspan="7" class="empty">无匹配包材扣减流水</td></tr>`}</tbody>
      </table>`;
    }
    if (btn) {
      btn.style.display = st.nextCursor ? "" : "none";
      btn.disabled = false;
      btn.textContent = "加载下一页";
    }
  } catch (e) {
    const body = $("matLedgerBody");
    if (body && !st.items.length) body.innerHTML = `<div class="alert danger">读取流水失败：${esc(e.message)}</div>`;
    else toast("加载流水失败：" + e.message);
    if (btn) { btn.disabled = false; btn.textContent = "重试加载"; }
  }
}

/* ==================== 资金与往来 / 核对与明细 子页签切换 ==================== */
function ptOpenFundsSub(subPanel, agingDir) {
  if (agingDir) REP_AGING_DIR = agingDir;
  REP_FUNDS_SUB = subPanel || "rep-panel-cash";
  const topBtn = document.querySelector('#repSeg .seg-item[data-panel="rep-panel-funds"]');
  if (topBtn) repTab(topBtn);
  const subBtn = document.querySelector(`#repFundsSeg .seg-item[data-sub="${REP_FUNDS_SUB}"]`);
  if (subBtn) repFundsTab(subBtn);
}

function repFundsTab(btn) {
  const sub = btn.dataset.sub;
  REP_FUNDS_SUB = sub;
  btn.closest(".seg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  ["rep-panel-cash", "rep-panel-bal", "rep-panel-expense", "rep-panel-aging"].forEach((id) => {
    const el = $(id);
    if (el) el.style.display = id === sub ? "" : "none";
  });
  if (reportInited) {
    _repLoadSubPanel(sub, REP_REQ_SEQ, false).catch((e) => toast("加载失败：" + e.message));
  }
}

function repAuditTab(btn) {
  const sub = btn.dataset.sub;
  REP_AUDIT_SUB = sub;
  btn.closest(".seg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === btn));
  ["rep-panel-basis", "rep-panel-health", "rep-panel-flow", "rep-panel-summary"].forEach((id) => {
    const el = $(id);
    if (el) el.style.display = id === sub ? "" : "none";
  });
  if (reportInited) {
    _repLoadSubPanel(sub, REP_REQ_SEQ, false).catch((e) => toast("加载失败：" + e.message));
  }
}

/* ==================== 应收应付账龄（资金与往来子页签） ==================== */
function repSwitchAgingDir(dir) {
  REP_AGING_DIR = dir === "receivable" ? "receivable" : "payable";
  document.querySelectorAll("#repAgingDirSeg .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.dir === REP_AGING_DIR);
  });
  loadReportAging(repCurrentCtx(), REP_REQ_SEQ);
}

async function loadReportAging(ctx, parentSeq) {
  const seq = ++REP_AGING_SEQ;
  const box = $("repAgingBox");
  if (!box) return;
  box.innerHTML = `<div class="muted" style="padding:18px 0;">正在汇总${REP_AGING_DIR === "payable" ? "应付" : "应收"}账龄…</div>`;
  try {
    const asOf = ctx.to || today();
    const wh = ctx.all ? "all" : (REP_WH || "all");
    const d = await api(`/api/report/aging?as_of=${encodeURIComponent(asOf)}&wh=${encodeURIComponent(wh)}&direction=${REP_AGING_DIR}`);
    if (seq !== REP_AGING_SEQ || (parentSeq != null && parentSeq !== REP_REQ_SEQ)) return;
    const b = d.buckets || {};
    const rows = d.by_counterparty || d.counterparties || [];
    const total = Number(d.total_amount || 0);
    const label = REP_AGING_DIR === "payable" ? "待付应付" : "待收应收";
    box.innerHTML = `
      <div class="stat-grid" style="margin-bottom:12px;">
        <div class="stat blue"><div class="label">${label}总额</div><div class="value">${fmtMoney(total)}</div><div class="sub">截至 ${esc(d.as_of || asOf)} · ${d.total_count || 0} 笔</div></div>
        <div class="stat green"><div class="label">0~7 天</div><div class="value">${fmtMoney((b.d0_7 && b.d0_7.amount) || 0)}</div><div class="sub">${(b.d0_7 && b.d0_7.count) || 0} 笔</div></div>
        <div class="stat amber"><div class="label">8~30 天</div><div class="value">${fmtMoney((b.d8_30 && b.d8_30.amount) || 0)}</div><div class="sub">${(b.d8_30 && b.d8_30.count) || 0} 笔</div></div>
        <div class="stat red"><div class="label">31 天以上</div><div class="value">${fmtMoney(((b.d31_60 && b.d31_60.amount) || 0) + ((b.d60_plus && b.d60_plus.amount) || 0))}</div><div class="sub">${((b.d31_60 && b.d31_60.count) || 0) + ((b.d60_plus && b.d60_plus.count) || 0)} 笔</div></div>
      </div>
      <div class="table-wrap"><table>
        <thead><tr><th>往来方</th><th class="num">笔数</th><th class="num">0~7天</th><th class="num">8~30天</th><th class="num">31~60天</th><th class="num">60天以上</th><th class="num">合计挂账</th></tr></thead>
        <tbody>${rows.length ? rows.map((r) => `<tr>
          <td><b>${esc(r.counterparty || "未填往来方")}</b></td>
          <td class="num mono">${r.count || 0}</td>
          <td class="num mono">${fmtMoney(r.d0_7 || 0)}</td>
          <td class="num mono">${fmtMoney(r.d8_30 || 0)}</td>
          <td class="num mono">${fmtMoney(r.d31_60 || 0)}</td>
          <td class="num mono" style="color:${Number(r.d60_plus || 0) > 0 ? "var(--red)" : ""}">${fmtMoney(r.d60_plus || 0)}</td>
          <td class="num mono"><b>${fmtMoney(r.total || 0)}</b></td>
        </tr>`).join("") : `<tr><td colspan="7" class="empty">当前无未结${label}</td></tr>`}</tbody>
      </table></div>`;
  } catch (e) {
    if (seq !== REP_AGING_SEQ) return;
    box.innerHTML = `<div class="alert danger">账龄分析加载失败：${esc(e.message)}</div>`;
  }
}

/* ==================== 财务体检报告（核对与明细子页签） ==================== */
async function loadReportHealth(ctx, parentSeq) {
  const seq = ++REP_HEALTH_SEQ;
  const box = $("repHealthBox");
  if (!box) return;
  box.innerHTML = `<div class="muted" style="padding:18px 0;">正在执行财务数据体检…</div>`;
  try {
    const ym = repActiveMonth();
    const wh = ctx.all ? "all" : (REP_WH || "all");
    const d = await api(`/api/report/health?month=${encodeURIComponent(ym)}&wh=${encodeURIComponent(wh)}`);
    if (seq !== REP_HEALTH_SEQ || (parentSeq != null && parentSeq !== REP_REQ_SEQ)) return;
    const score = Number(d.score != null ? d.score : 100);
    const issues = Array.isArray(d.issues) ? d.issues : [];
    const scColor = score >= 85 ? "var(--green)" : (score >= 60 ? "var(--amber)" : "var(--red)");
    box.innerHTML = `
      <div class="stat-grid" style="margin-bottom:12px;">
        <div class="stat"><div class="label">财务数据健康分（${esc(d.month || ym)}）</div><div class="value" style="color:${scColor}">${score} 分</div><div class="sub">${esc(d.status_label || d.status || "")}</div></div>
        <div class="stat red"><div class="label">严重异常</div><div class="value">${(d.summary && d.summary.critical) || 0}</div><div class="sub">建议优先处理</div></div>
        <div class="stat amber"><div class="label">一般警告</div><div class="value">${(d.summary && d.summary.warning) || 0}</div><div class="sub">影响局部准确度</div></div>
        <div class="stat blue"><div class="label">提示项</div><div class="value">${(d.summary && d.summary.info) || 0}</div><div class="sub">参考口径说明</div></div>
      </div>
      ${issues.length ? `<div class="rep-pt-gaps">${issues.map((it) => {
        const cls = it.severity === "critical" ? "sev-danger" : (it.severity === "warning" ? "sev-warn" : "sev-info");
        return `<div class="rep-pt-gap ${cls}">
          <div><b>${esc(it.title || it.code || "")}</b><div class="pt-note">${esc(it.detail || it.message || "")}</div></div>
          ${it.suggestion ? `<span class="muted" style="font-size:12px;">建议：${esc(it.suggestion)}</span>` : ""}
        </div>`;
      }).join("")}</div>` : `<div class="alert info">✅ 本月财务数据体检未发现异常。</div>`}`;
  } catch (e) {
    if (seq !== REP_HEALTH_SEQ) return;
    box.innerHTML = `<div class="alert danger">财务体检加载失败：${esc(e.message)}</div>`;
  }
}

/* ==================== 跨页跳转辅助（从管理账中心跳到财务报表利润总览） ==================== */
function openProfitReportForMonth(ym, whKey) {
  if (ym && /^\d{4}-\d{2}$/.test(ym)) {
    const [y, m] = ym.split("-").map(Number);
    const lastDay = new Date(y, m, 0).getDate();
    if ($("repDateFrom")) $("repDateFrom").value = `${ym}-01`;
    if ($("repDateTo")) $("repDateTo").value = `${ym}-${String(lastDay).padStart(2, "0")}`;
    reportInited = true;
  }
  if (whKey && whKey !== "all" && whKey !== "hq") {
    REP_SCOPE = "one";
    REP_WH = whKey;
    if ($("repWhSel")) $("repWhSel").value = whKey;
  } else {
    REP_SCOPE = "all";
  }
  document.querySelectorAll("#repScopeSeg .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.scope === REP_SCOPE);
  });
  if (typeof applyRepScopeUi === "function") applyRepScopeUi();
  const topBtn = document.querySelector('#repSeg .seg-item[data-panel="rep-panel-profit"]');
  if (topBtn) {
    topBtn.closest(".seg").querySelectorAll(".seg-item").forEach((x) => x.classList.toggle("active", x === topBtn));
    ["rep-panel-profit", "rep-panel-goods", "rep-panel-funds", "rep-panel-audit"].forEach((id) => {
      const el = $(id);
      if (el) el.style.display = id === "rep-panel-profit" ? "" : "none";
    });
  }
  goPage("report");
}
