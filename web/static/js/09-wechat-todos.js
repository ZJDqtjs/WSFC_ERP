/* ==================== 微信群自动入库待办（按天切换 + 类微信分栏审核工作台） ==================== */
let WX_PENDING_N = 0;
let WX_AUTO_N = 0;
let WX_PENDING_LIST = [];
let WX_TODOS = [];
let WX_WAREHOUSES = [];
let WX_BATCHES = [];
let WX_STATUS_FILTER = "pending";
let WX_DATE_FILTER = "all"; // "all" 或 "YYYY-MM-DD"
let WX_ACTIVE_ID = 0;
let WX_LOADED = false;
let WX_FETCHING = false;
const WX_WH_PRODUCTS_CACHE = {};

const WX_CAT_OPTS = ["包材", "库存商品", "订单商品", "人工"];
const wxCatLabel = (c) => ({ pack: "包材", packaging: "包材", stock: "库存商品", order: "订单商品", labor: "人工" }[c] || c || "包材");
let WX_RID = 0;

function wxTodoDate(t) {
  const d = String((t && t.draft && t.draft.date) || "").trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(d)) return d;
  return String((t && t.created_at) || "").slice(0, 10) || "未知日期";
}

function wxTodoEstAmount(t) {
  const lines = (t && t.draft && Array.isArray(t.draft.lines)) ? t.draft.lines : [];
  const sub = lines.reduce((s, ln) => s + Number(ln.quantity || 0) * Number(ln.unit_price || 0), 0);
  return sub + Number((t && t.draft && t.draft.freight) || 0);
}

function wxFormatDayLabel(ymd) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(ymd)) return ymd;
  const now = new Date();
  const toYmd = (dt) => `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")}`;
  const today = toYmd(now);
  const yest = toYmd(new Date(now.getTime() - 86400000));
  const mmdd = ymd.slice(5).replace("-", "/");
  if (ymd === today) return `今天 · ${mmdd}`;
  if (ymd === yest) return `昨天 · ${mmdd}`;
  const wk = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"][new Date(ymd + "T00:00:00").getDay()] || "";
  return `${mmdd} ${wk}`;
}

function wxOnTabOpen() {
  const box = $("evaWxList");
  if (WX_LOADED) {
    renderWxTodos();
    refreshWxTodos(true, true);
  } else {
    if (box) box.innerHTML = `<div class="wx-empty"><div class="wx-empty-ic">⏳</div><div class="wx-empty-t">正在加载微信群待办…</div></div>`;
    refreshWxTodos(true);
  }
}

function wxFilterStatus(status) {
  WX_STATUS_FILTER = status || "pending";
  WX_DATE_FILTER = "all";
  document.querySelectorAll("#wxStatusSeg .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.status === WX_STATUS_FILTER);
  });
  refreshWxTodos(true);
}

function wxSelectDate(day) {
  WX_DATE_FILTER = day || "all";
  renderWxTodos();
}

function wxPreviewAtt(todoId, idx) {
  const t = WX_TODOS.find((x) => x.id === Number(todoId));
  if (!t || !Array.isArray(t.attachments) || !t.attachments.length) return;
  const gallery = t.attachments.map((a, i) => ({
    url: a.url,
    name: `${i + 1}/${t.attachments.length} · ${a.reason || a.filename || "群图片"}`,
  }));
  const k = Math.max(0, Math.min(Number(idx) || 0, gallery.length - 1));
  if (typeof openAttachmentPreview === "function") {
    openAttachmentPreview(gallery[k].url, gallery[k].name, gallery, k);
  } else {
    window.open(routePath(gallery[k].url), "_blank");
  }
}

async function wxEnsureProducts(whKey) {
  if (!whKey) return [];
  if (WX_WH_PRODUCTS_CACHE[whKey]) return WX_WH_PRODUCTS_CACHE[whKey];
  try {
    const list = await api(`/api/wechat/products?warehouse_key=${encodeURIComponent(whKey)}`);
    WX_WH_PRODUCTS_CACHE[whKey] = Array.isArray(list) ? list : [];
    return WX_WH_PRODUCTS_CACHE[whKey];
  } catch (e) {
    return [];
  }
}

async function refreshWxTodos(forceRender, silent) {
  if (WX_FETCHING && silent) return;
  WX_FETCHING = true;
  try {
    const d = await api(`/api/wechat/todos?status=${encodeURIComponent(WX_STATUS_FILTER)}&limit=80`);
    WX_LOADED = true;
    WX_PENDING_N = Number(d.pending_count || 0);
    WX_AUTO_N = Number(d.auto_confirmed_count || 0);
    WX_TODOS = Array.isArray(d.todos) ? d.todos : [];
    WX_WAREHOUSES = Array.isArray(d.warehouses) ? d.warehouses : [];
    WX_BATCHES = Array.isArray(d.recent_batches) ? d.recent_batches : [];
    if (d.products_by_wh && typeof d.products_by_wh === "object") {
      Object.entries(d.products_by_wh).forEach(([k, v]) => {
        if (Array.isArray(v)) WX_WH_PRODUCTS_CACHE[k] = v;
      });
    }
    if (WX_STATUS_FILTER === "pending") {
      WX_PENDING_LIST = WX_TODOS.slice();
    } else if (!WX_PENDING_LIST.length && WX_PENDING_N > 0) {
      try {
        const dp = await api("/api/wechat/todos?status=pending&limit=20");
        WX_PENDING_LIST = Array.isArray(dp.todos) ? dp.todos : [];
      } catch (e) {}
    } else if (WX_PENDING_N === 0) {
      WX_PENDING_LIST = [];
    }
    if (typeof evaSyncBadges === "function") evaSyncBadges();
    const panel = $("evaPanelWx");
    if (forceRender || (panel && panel.style.display !== "none")) {
      await renderWxTodos();
    }
  } catch (e) {
    // 静默忽略未登录或网络抖动
  } finally {
    WX_FETCHING = false;
  }
}

function wxOpenGroup(gname) {
  const scoped = wxScopedTodos();
  const t = scoped.find((x) => (x.group_name || "未知群聊") === gname);
  if (t) WX_ACTIVE_ID = t.id;
  renderWxTodos();
}

function wxOpenTodo(id) {
  WX_ACTIVE_ID = Number(id) || 0;
  renderWxTodos();
}

function wxScopedTodos() {
  if (WX_DATE_FILTER === "all") return WX_TODOS;
  return WX_TODOS.filter((t) => wxTodoDate(t) === WX_DATE_FILTER);
}

/* ==================== 即时搜索商品下拉（支持跨分仓一键切换提醒） ==================== */
let __wxProdDD = null;
let __wxProdDDTimer = null;
let __wxAllWhPreloaded = false;

function wxPreloadOtherWarehouses() {
  if (__wxAllWhPreloaded) return;
  __wxAllWhPreloaded = true;
  (WX_WAREHOUSES || []).forEach((w) => {
    if (w && w.key && !WX_WH_PRODUCTS_CACHE[w.key]) wxEnsureProducts(w.key);
  });
}

function wxNormKey(s) {
  const cn = { 零: "0", 一: "1", 二: "2", 三: "3", 四: "4", 五: "5", 六: "6", 七: "7", 八: "8", 九: "9", 十: "10", 〇: "0" };
  return String(s || "").trim().toLowerCase().replace(/[零一二三四五六七八九十〇]/g, (c) => cn[c] || c).replace(/[#＃\s\-_]+/g, "");
}

function wxCloseProdDD() {
  if (__wxProdDD) { __wxProdDD.remove(); __wxProdDD = null; }
}
function wxCloseProdDDDelay() {
  clearTimeout(__wxProdDDTimer);
  __wxProdDDTimer = setTimeout(wxCloseProdDD, 160);
}

function wxPickProd(inputEl, prod) {
  clearTimeout(__wxProdDDTimer);
  inputEl.value = prod.name;
  const tr = inputEl.closest("tr");
  if (tr) {
    tr.querySelector(".wx-ln-pid").value = prod.id;
    const tag = tr.querySelector(".wx-tag");
    if (tag) { tag.className = "wx-tag m"; tag.textContent = "已匹配"; }
    if (prod.base_unit) tr.querySelector(".wx-ln-unit").value = prod.base_unit;
    if (prod.category) tr.querySelector(".wx-ln-cat").value = wxCatLabel(prod.category);
    wxRefreshRow(tr);
  } else if (inputEl.id === "wxMdName") {
    inputEl.dataset.pickedPid = String(prod.id);
    if ($("wxMdUnit") && prod.base_unit) $("wxMdUnit").value = prod.base_unit;
    if ($("wxMdCat") && prod.category) $("wxMdCat").value = wxCatLabel(prod.category);
  }
  wxCloseProdDD();
}

function wxOpenProdDD(inputEl) {
  if (!inputEl || inputEl.disabled) return;
  clearTimeout(__wxProdDDTimer);
  wxPreloadOtherWarehouses();
  const whKey = $("wxWhKey")?.value || "";
  const whName = (WX_WAREHOUSES.find((w) => w.key === whKey) || {}).name || whKey || "当前分仓";
  const prods = WX_WH_PRODUCTS_CACHE[whKey] || [];
  const rawQ = (inputEl.value || "").trim();
  const q = wxNormKey(rawQ);

  const scored = [];
  for (const p of prods) {
    const pn = wxNormKey(p.name);
    const isPack = p.category === "包材" || p.category === "pack";
    if (!q) {
      scored.push({ p, s: isPack ? 20 : 10 });
    } else if (pn === q) {
      scored.push({ p, s: 100 + (isPack ? 5 : 0) });
    } else if (pn.includes(q) || q.includes(pn)) {
      scored.push({ p, s: 70 + (isPack ? 5 : 0) });
    } else {
      let hit = 0;
      for (const ch of new Set(q)) if (pn.includes(ch)) hit++;
      if (hit >= Math.min(2, q.length)) scored.push({ p, s: (hit / Math.max(q.length, 1)) * 50 + (isPack ? 5 : 0) });
    }
  }
  scored.sort((a, b) => b.s - a.s || a.p.name.localeCompare(b.p.name, "zh-CN"));
  const top = scored.slice(0, 25).map((x) => x.p);

  const crossHits = [];
  if (q && top.length === 0) {
    for (const w of (WX_WAREHOUSES || [])) {
      if (w.key === whKey) continue;
      const otherProds = WX_WH_PRODUCTS_CACHE[w.key] || [];
      const found = otherProds.find((p) => {
        const pn = wxNormKey(p.name);
        return pn === q || pn.includes(q) || q.includes(pn);
      });
      if (found) crossHits.push({ whKey: w.key, whName: w.name, prod: found });
    }
  }

  wxCloseProdDD();
  const dd = document.createElement("div");
  dd.className = "wx-prod-dd";
  const rect = inputEl.getBoundingClientRect();
  const ddW = Math.max(rect.width, 280);
  dd.style.width = `${ddW}px`;
  dd.style.left = `${Math.min(rect.left, window.innerWidth - ddW - 12)}px`;
  const spaceBelow = window.innerHeight - rect.bottom - 12;
  if (spaceBelow >= 180) dd.style.top = `${rect.bottom + 4}px`;
  else dd.style.bottom = `${window.innerHeight - rect.top + 4}px`;

  if (top.length) {
    top.forEach((p) => {
      const row = document.createElement("div");
      row.className = "wx-prod-opt" + (p.name === rawQ ? " active" : "");
      row.innerHTML = `<span class="wx-prod-opt-name">${esc(p.name)}</span><span class="wx-prod-opt-meta">${esc(wxCatLabel(p.category))} · ${esc(p.base_unit || "个")}</span>`;
      row.addEventListener("mousedown", (ev) => { ev.preventDefault(); wxPickProd(inputEl, p); });
      dd.appendChild(row);
    });
  } else {
    const emp = document.createElement("div");
    emp.className = "wx-prod-empty";
    emp.innerHTML = `当前分仓「<b>${esc(whName)}</b>」中未找到「${esc(rawQ)}」（保留即按新建商品入库）`;
    dd.appendChild(emp);
    crossHits.forEach((ch) => {
      const btn = document.createElement("div");
      btn.className = "wx-prod-cross";
      btn.innerHTML = `<span>💡 「<b>${esc(ch.whName)}</b>」有已有商品「<b>${esc(ch.prod.name)}</b>」</span><span>切过去 →</span>`;
      btn.addEventListener("mousedown", (ev) => {
        ev.preventDefault();
        wxCloseProdDD();
        if (WX_ACTIVE_ID) wxChangeWarehouse(WX_ACTIVE_ID, ch.whKey);
      });
      dd.appendChild(btn);
    });
  }
  document.body.appendChild(dd);
  __wxProdDD = dd;
}

function wxNameInput(el) {
  const tr = el.closest("tr");
  const prods = WX_WH_PRODUCTS_CACHE[$("wxWhKey")?.value] || [];
  const m = prods.find((p) => p.name === el.value.trim());
  tr.querySelector(".wx-ln-pid").value = m ? m.id : 0;
  const tag = tr.querySelector(".wx-tag");
  tag.className = "wx-tag " + (m ? "m" : "n");
  tag.textContent = m ? "已匹配" : "新建";
  if (m && m.base_unit) tr.querySelector(".wx-ln-unit").value = m.base_unit;
  wxRefreshRow(tr);
}

/* ==================== 明细行与汇总计算 ==================== */
function wxLineRow(ln, prods, readonly, fallbackDate) {
  const dis = readonly ? "disabled" : "";
  const pid = Number(ln.product_id || 0);
  const matched = pid ? (prods || []).find((p) => Number(p.id) === pid) : null;
  const name = matched ? matched.name : (ln.product_name || ln.raw_name || "");
  const qty = ln.quantity ?? "";
  const price = ln.unit_price ?? 0;
  const rid = ++WX_RID;
  return `
    <tr class="wx-line-row" data-rid="${rid}" data-raw="${esc(ln.raw_name || "")}" data-hist="${ln.price_from_history ? 1 : 0}">
      <td class="wx-c-name">
        <div class="wx-name-wrap">
          <span class="wx-tag ${pid ? "m" : "n"}">${pid ? "已匹配" : "新建"}</span>
          <input class="wx-ln-name" value="${esc(name)}" placeholder="点击搜索本仓已有商品，或输入新商品名" autocomplete="off" onfocus="wxOpenProdDD(this)" oninput="wxNameInput(this);wxOpenProdDD(this)" onblur="wxCloseProdDDDelay()" ${dis} />
        </div>
        <input type="hidden" class="wx-ln-pid" value="${pid}" />
        <input type="hidden" class="wx-ln-cat" value="${esc(wxCatLabel(ln.category))}" />
        <input type="hidden" class="wx-ln-unit" value="${esc(ln.unit || "个")}" />
        <input type="hidden" class="wx-ln-date" value="${esc(ln.date || fallbackDate || "")}" />
        <div class="wx-ln-sum"></div>
      </td>
      <td class="wx-c-num"><input type="number" step="any" class="wx-ln-qty" value="${qty}" oninput="wxCalc(this)" ${dis} /></td>
      <td class="wx-c-num"><input type="number" step="any" class="wx-ln-price" value="${price}" oninput="wxCalc(this)" ${dis} /></td>
      <td class="wx-c-amt"><span class="wx-ln-amt">0.00</span></td>
      <td class="wx-c-op">
        <button class="wx-more" title="更多信息 / 编辑" onclick="wxLineDetail(${rid})">详情</button>
        ${readonly ? "" : `<button class="wx-x" title="删除此行" onclick="this.closest('tr').remove();wxUpdateFootSummary()">✕</button>`}
      </td>
    </tr>`;
}

function wxRefreshRow(tr) {
  const q = (c) => tr.querySelector(c);
  const qty = Number(q(".wx-ln-qty").value || 0), price = Number(q(".wx-ln-price").value || 0);
  q(".wx-ln-amt").textContent = (qty * price).toFixed(2);
  const d = q(".wx-ln-date").value;
  q(".wx-ln-sum").textContent = [q(".wx-ln-cat").value, q(".wx-ln-unit").value, d ? d.replace(/-/g, "/") : ""].filter(Boolean).join(" · ")
    + (tr.dataset.hist === "1" ? " · 历史价" : "");
  wxUpdateFootSummary();
}
function wxCalc(el) { wxRefreshRow(el.closest("tr")); }
function wxRefreshAllRows() {
  document.querySelectorAll("#wxLinesBody .wx-line-row").forEach(wxRefreshRow);
  wxUpdateFootSummary();
}

function wxUpdateFootSummary() {
  const el = $("wxFootSum");
  const rows = Array.from(document.querySelectorAll("#wxLinesBody .wx-line-row"));
  const sub = rows.reduce((s, tr) => s + Number(tr.querySelector(".wx-ln-qty")?.value || 0) * Number(tr.querySelector(".wx-ln-price")?.value || 0), 0);
  const freight = Number($("wxFreight")?.value || 0);
  const total = sub + freight;
  const allAtts = document.querySelectorAll(".wx-att-chk");
  const attN = document.querySelectorAll(".wx-att-chk:checked").length;
  const attLbl = $("wxAttSumLbl");
  if (attLbl) attLbl.textContent = `📎 票据附件勾选（已选 ${attN}/${allAtts.length} 张 · 点击展开）`;
  if (el) el.innerHTML = `<span>共 <b>${rows.length}</b> 项</span><span>合计 <b>¥${total.toFixed(2)}</b></span>${attN ? `<span>📎 附 <b>${attN}</b> 张票据</span>` : ""}`;
}

function wxLineDetail(rid) {
  const tr = document.querySelector(`#wxLinesBody tr[data-rid="${rid}"]`);
  if (!tr) return;
  const q = (c) => tr.querySelector(c);
  const readonly = q(".wx-ln-name").disabled;
  const dis = readonly ? "disabled" : "";
  const isNew = !Number(q(".wx-ln-pid").value);
  const qty = Number(q(".wx-ln-qty").value || 0), price = Number(q(".wx-ln-price").value || 0);
  openModal(`
    <h3><span>明细详情 <span class="wx-tag ${isNew ? "n" : "m"}" style="margin-left:8px">${isNew ? "新建商品" : "已匹配本仓商品"}</span></span><button class="close" onclick="closeModal()">✕</button></h3>
    ${tr.dataset.raw ? `<div class="wx-ai-note" style="margin-bottom:12px"><b>群内原始名称：</b>${esc(tr.dataset.raw)}</div>` : ""}
    <div class="wx-form" style="grid-template-columns:repeat(2,minmax(0,1fr))">
      <div class="field wide"><label>商品名称（可搜索本仓已有商品）</label><input id="wxMdName" value="${esc(q(".wx-ln-name").value)}" autocomplete="off" onfocus="wxOpenProdDD(this)" oninput="wxOpenProdDD(this)" onblur="wxCloseProdDDDelay()" ${dis} /></div>
      <div class="field"><label>分类</label><select id="wxMdCat" ${dis}>${WX_CAT_OPTS.map((c) => `<option ${q(".wx-ln-cat").value === c ? "selected" : ""}>${c}</option>`).join("")}</select></div>
      <div class="field"><label>入库日期</label><input type="date" id="wxMdDate" value="${esc(q(".wx-ln-date").value)}" ${dis} /></div>
      <div class="field"><label>数量</label><input type="number" step="any" id="wxMdQty" value="${qty}" ${dis} /></div>
      <div class="field"><label>单位</label><input id="wxMdUnit" value="${esc(q(".wx-ln-unit").value)}" ${dis} /></div>
      <div class="field"><label>单价（元）${tr.dataset.hist === "1" ? '<span class="wx-hint">· 取自历史价</span>' : ""}</label><input type="number" step="any" id="wxMdPrice" value="${price}" ${dis} /></div>
      <div class="field"><label>金额（元）</label><input id="wxMdAmt" value="${(qty * price).toFixed(2)}" disabled /></div>
    </div>
    <div class="modal-foot">
      ${readonly ? "" : `<button class="btn danger" onclick="document.querySelector('#wxLinesBody tr[data-rid=\\'${rid}\\']').remove();wxUpdateFootSummary();closeModal()">删除此行</button>`}
      <button class="btn secondary" onclick="closeModal()">${readonly ? "关闭" : "取消"}</button>
      ${readonly ? "" : `<button class="btn green" onclick="wxLineDetailSave(${rid})">保存</button>`}
    </div>`);
  ["wxMdQty", "wxMdPrice"].forEach((id) => $(id).addEventListener("input", () => {
    $("wxMdAmt").value = (Number($("wxMdQty").value || 0) * Number($("wxMdPrice").value || 0)).toFixed(2);
  }));
}

function wxLineDetailSave(rid) {
  const tr = document.querySelector(`#wxLinesBody tr[data-rid="${rid}"]`);
  if (!tr) return closeModal();
  const nameEl = tr.querySelector(".wx-ln-name");
  nameEl.value = $("wxMdName").value;
  wxNameInput(nameEl);
  tr.querySelector(".wx-ln-cat").value = $("wxMdCat").value;
  tr.querySelector(".wx-ln-date").value = $("wxMdDate").value;
  tr.querySelector(".wx-ln-qty").value = $("wxMdQty").value;
  tr.querySelector(".wx-ln-unit").value = $("wxMdUnit").value || "个";
  tr.querySelector(".wx-ln-price").value = $("wxMdPrice").value;
  tr.dataset.hist = "0";
  wxRefreshRow(tr);
  closeModal();
}

/* ==================== 群聊气泡渲染（内联真实图片缩略图！） ==================== */
function wxChatHtml(t) {
  const lines = String(t.summary || "").split(/\r?\n/).filter((s) => s.trim());
  if (!lines.length) return "";
  const atts = Array.isArray(t.attachments) ? t.attachments : [];
  let imgCursor = 0;

  const items = lines.map((raw) => {
    const m = raw.match(/^\s*\[([^\]]+)\]\s*(?:([^：:]{1,24})[：:])?\s*(.*)$/);
    if (!m) return `<div class="wx-msg"><div class="wx-msg-body">${esc(raw)}</div></div>`;
    const timeTxt = m[1] || "";
    const who = m[2] || "";
    const body = (m[3] || "").trim();

    let bodyHtml = `<div class="wx-msg-body">${esc(body)}</div>`;
    if (body === "[图片]" && imgCursor < atts.length) {
      const attIdx = imgCursor++;
      const a = atts[attIdx];
      bodyHtml = `
        <div class="wx-msg-img" onclick="wxPreviewAtt(${t.id}, ${attIdx})" title="点击放大查看票据原图">
          <img src="${esc(routePath(a.url))}" alt="群图片" loading="lazy" />
          <span class="wx-msg-img-badge">${a.valid ? "✓ 有效票据 · 点击放大" : "图片 · 点击放大"}</span>
        </div>`;
    }
    return `<div class="wx-msg">
      <div class="wx-avatar">${esc((who || "群").slice(0, 1))}</div>
      <div class="wx-msg-main">
        <div class="wx-msg-meta">${esc(who)}<span>${esc(timeTxt)}</span></div>
        ${bodyHtml}
      </div></div>`;
  }).join("");
  return `<div><div class="wx-sec-title">💬 群聊原文 <small>点击图片可直接放大切换</small></div><div class="wx-chat">${items}</div></div>`;
}

function wxTimeShort(s) {
  return String(s || "").replace(/^\d{4}-/, "").slice(0, 11);
}

/* ==================== 主渲染：按天工具条 + 左侧类微信群聊 + 右侧双栏审核 ==================== */
async function renderWxTodos() {
  const box = $("evaWxList");
  const batchBox = $("evaWxBatches");
  if (!box) return;

  const pendSeg = document.querySelector('#wxStatusSeg [data-status="pending"]');
  if (pendSeg) pendSeg.innerHTML = `待处理${WX_PENDING_N ? `<span class="wx-count">${WX_PENDING_N}</span>` : ""}`;
  const autoSeg = document.querySelector('#wxStatusSeg [data-status="auto_confirmed"]');
  if (autoSeg) autoSeg.innerHTML = `AI 自动入库${WX_AUTO_N ? `<span class="wx-count" style="background:#dcfce7;color:#166534;">${WX_AUTO_N}</span>` : ""}`;

  if (!WX_TODOS.length) {
    const emptyMap = {
      pending: ["🎉", "全部审核完啦", "群里出现送货 / 到货 / 票据信息后，会自动识别并出现在这里。"],
      auto_confirmed: ["🤖", "暂无 AI 自动入库记录", "多轮独立识别一致且专家团全票无异议的入库单会自动入库并留痕在这里，随时可驳回重判。"],
      confirmed: ["📦", "暂无已入库记录", "人工确认入库的待办会归档在这里。"],
      ignored: ["🗂️", "暂无已忽略记录", "被忽略的待办可在这里恢复。"],
    };
    const e = emptyMap[WX_STATUS_FILTER] || ["📭", "暂无记录", ""];
    box.innerHTML = `<div class="wx-empty"><div class="wx-empty-ic">${e[0]}</div><div class="wx-empty-t">${e[1]}</div><div class="wx-empty-s">${e[2]}</div></div>`;
  } else {
    // 1) 汇总所有日期（按业务单据日期倒序）
    const dayCounts = new Map();
    WX_TODOS.forEach((t) => {
      const d = wxTodoDate(t);
      dayCounts.set(d, (dayCounts.get(d) || 0) + 1);
    });
    const days = Array.from(dayCounts.keys()).sort((a, b) => b.localeCompare(a));
    if (WX_DATE_FILTER !== "all" && !dayCounts.has(WX_DATE_FILTER)) WX_DATE_FILTER = "all";

    const scoped = wxScopedTodos();
    const scopedEst = scoped.reduce((s, t) => s + wxTodoEstAmount(t), 0);
    const dayBarHtml = `
      <div class="wx-daybar">
        <span class="wx-daybar-lbl">📅 按天查看</span>
        <div class="wx-daypills">
          <button class="wx-daypill ${WX_DATE_FILTER === "all" ? "active" : ""}" onclick="wxSelectDate('all')">
            全部日期<span class="wx-daypill-n">${WX_TODOS.length}</span>
          </button>
          ${days.map((d) => `
            <button class="wx-daypill ${WX_DATE_FILTER === d ? "active" : ""}" onclick="wxSelectDate('${esc(d)}')">
              ${esc(wxFormatDayLabel(d))}<span class="wx-daypill-n">${dayCounts.get(d)}</span>
            </button>`).join("")}
        </div>
        <div class="wx-daybar-stat">当前 <b>${scoped.length}</b> 笔 · 预估 <b>¥${scopedEst.toFixed(2)}</b></div>
      </div>`;

    let active = scoped.find((t) => t.id === WX_ACTIVE_ID) || scoped[0];
    WX_ACTIVE_ID = active.id;
    const prods = await wxEnsureProducts(active.warehouse_key);

    // 2) 左侧类微信群聊列表（受当前日期筛选联动）
    const groups = new Map();
    scoped.forEach((t) => {
      const g = t.group_name || "未知群聊";
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(t);
    });
    const activeGroup = active.group_name || "未知群聊";
    const hue = (s) => { let h = 0; for (const c of s) h = (h * 31 + c.charCodeAt(0)) % 360; return h; };
    const avatar = (g, cls = "") => `<div class="wx-gav ${cls}" style="background:hsl(${hue(g)},55%,52%)">${esc(Array.from(g)[0] || "群")}</div>`;

    const chats = Array.from(groups.entries()).map(([g, items]) => {
      const sorted = items.slice().sort((x, y) => wxTodoDate(y).localeCompare(wxTodoDate(x)) || (y.id - x.id));
      const latest = sorted[0];
      const whs = Array.from(new Set(items.map((t) => t.warehouse_name || t.warehouse_key).filter(Boolean)));
      return `<button class="wx-chat-item ${g === activeGroup ? "active" : ""}" onclick="wxOpenGroup(decodeURIComponent('${encodeURIComponent(g)}'))">
        ${avatar(g)}
        <div class="wx-chat-main">
          <div class="wx-chat-row"><span class="wx-chat-name" title="${esc(g)}">${esc(g)}</span><span class="wx-card-time">${esc(wxTodoDate(latest).slice(5))}</span></div>
          <div class="wx-chat-row"><span class="wx-chat-prev">${esc(latest.title || "")}</span>${WX_STATUS_FILTER === "pending" ? `<span class="wx-unread">${items.length}</span>` : `<span class="wx-chat-cnt">${items.length}条</span>`}</div>
          ${whs.length ? `<div class="wx-chat-wh">${esc(whs.join(" · "))}</div>` : ""}
        </div>
      </button>`;
    }).join("");

    // 3) 同群多条待办切换条（带日期标签）
    const groupTodos = (groups.get(activeGroup) || [active]).slice()
      .sort((x, y) => wxTodoDate(y).localeCompare(wxTodoDate(x)) || (y.id - x.id));
    const tabs = groupTodos.length > 1 ? `<div class="wx-tabs">${groupTodos.map((t) => {
      const n = (t.draft?.lines || []).length;
      const dShort = wxTodoDate(t).slice(5);
      return `<button class="wx-tab ${t.id === active.id ? "active" : ""}" onclick="wxOpenTodo(${t.id})">
        <span class="wx-date-tag">${esc(dShort)}</span>
        <span class="wx-tab-t">${esc(t.title || "未命名")}</span>
        <span class="wx-tab-n">${n}项</span>
      </button>`;
    }).join("")}</div>` : "";

    box.innerHTML = dayBarHtml + `<div class="wx-layout">
      <aside class="wx-list">${chats}</aside>
      <section class="wx-detail">
        <div class="wx-conv-head">
          ${avatar(activeGroup, "sm")}
          <div class="wx-conv-title">
            <div class="wx-conv-name">${esc(active.title || activeGroup)} <span class="wx-wh">${esc(active.warehouse_name || active.warehouse_key || "")}</span></div>
            <div class="wx-conv-sub"><span>群：${esc(activeGroup)}</span><span>· 单据日期 ${esc(wxTodoDate(active))}</span><span>· 识别于 ${esc(wxTimeShort(active.created_at))}</span></div>
          </div>
        </div>
        ${tabs}
        ${wxRenderDetail(active, prods)}
      </section></div>`;
  }

  wxRefreshAllRows();
  if (batchBox) {
    if (!WX_BATCHES.length) {
      batchBox.innerHTML = `<div class="muted">暂无推送记录</div>`;
    } else {
      const stMap = {
        auto_confirmed: '<span class="wx-pill ok">AI自动入库</span>',
        todo_created: '<span class="wx-pill info">已建待办</span>',
        ignored: '<span class="wx-pill">已忽略</span>',
        processing: '<span class="wx-pill info">识别中</span>',
        queued: '<span class="wx-pill info">排队中</span>',
        error: '<span class="wx-pill err">失败</span>',
      };
      batchBox.innerHTML = `<div class="table-wrap"><table class="table">
        <thead><tr><th>时间</th><th>群名</th><th>消息/图片</th><th>状态</th><th>AI 说明</th><th>操作</th></tr></thead>
        <tbody>${WX_BATCHES.map((b) => `<tr>
          <td>${esc(b.created_at || "")}</td>
          <td>${esc(b.group_name || "")}</td>
          <td>${b.msg_count || 0} 条 / ${b.img_count || 0} 图</td>
          <td>${stMap[b.status] || esc(b.status)}</td>
          <td style="max-width:340px;white-space:normal;">${esc(b.error || b.ai_reason || "")}</td>
          <td><button class="btn sm ghost" onclick="wxRetryBatch(${b.id})">重新识别</button></td>
        </tr>`).join("")}</tbody></table></div>`;
    }
  }
}

function wxRenderDetail(t, prods) {
  if ((t.todo_kind || "inbound") === "ledger") {
    return wxRenderLedgerDetail(t);
  }
  const d = t.draft || {};
  const lines = Array.isArray(d.lines) ? d.lines : [];
  const atts = Array.isArray(t.attachments) ? t.attachments : [];
  const readonly = t.status === "confirmed" || t.status === "auto_confirmed";
  const dis = readonly ? "disabled" : "";
  const dateVal = d.date || new Date().toISOString().slice(0, 10);
  const whName = t.warehouse_name || t.warehouse_key || "所选分仓";

  const whOpts = (WX_WAREHOUSES || []).map((w) =>
    `<option value="${esc(w.key)}" ${w.key === t.warehouse_key ? "selected" : ""}>${esc(w.name)}</option>`
  ).join("");

  const validAttN = atts.filter((a) => a.valid).length;
  const attHtml = atts.length ? `
    <details class="wx-ai-note">
      <summary id="wxAttSumLbl">📎 票据附件勾选（已选 ${validAttN}/${atts.length} 张 · 点击展开）</summary>
      <div class="wx-atts" style="margin-top:8px;">
        ${atts.map((a, idx) => `
          <label class="wx-att ${a.valid ? "valid" : ""}">
            <img src="${esc(routePath(a.url))}" alt="群图片" onclick="event.preventDefault();wxPreviewAtt(${t.id}, ${idx})" />
            <div class="wx-att-foot">
              <input type="checkbox" class="wx-att-chk" data-url="${esc(a.url)}" ${a.valid ? "checked" : ""} onchange="this.closest('.wx-att').classList.toggle('valid', this.checked);wxUpdateFootSummary()" ${dis} />
              <span>${a.valid ? "有效票据" : "非票据"}</span>
            </div>
            ${a.reason ? `<div class="wx-att-reason" title="${esc(a.reason)}">${esc(a.reason)}</div>` : ""}
          </label>`).join("")}
      </div>
    </details>` : "";

  const aiNoteHtml = `
    <details class="wx-ai-note">
      <summary>🤖 AI 识别与分仓依据（点击展开 / 纠错补充）</summary>
      <div class="wx-ai-note-body">
        ${t.warehouse_reason ? `<div class="wx-ai-note-row"><b>自动分仓</b>${esc(t.warehouse_reason)}</div>` : ""}
        ${t.ai_reason ? `<div class="wx-ai-note-row"><b>识别判断</b>${esc(t.ai_reason)}</div>` : ""}
        ${readonly ? "" : `
          <div class="wx-correct-box">
            <div class="wx-correct-row">
              <input id="wxCorrectInput" placeholder="补充想法或纠错，如：1板邮政6号箱是100个 / 改成奥斯迪仓 / 已付款" onkeydown="if(event.key==='Enter')wxCorrectTodo(${t.id})" />
              <button type="button" class="btn sm" id="wxCorrectBtn" onclick="wxCorrectTodo(${t.id})">✨ 重新识别</button>
            </div>
            <div class="wx-correct-tip">输入别名或装箱换算规则（如「1板X是100个」）会自动记入 AI 记忆，以后自动套用。</div>
          </div>`}
      </div>
    </details>`;

  const reviewHtml = (t.review && typeof renderExpertReviewHtml === "function")
    ? renderExpertReviewHtml(t.review, { collapsible: true, openByDefault: true }) : "";

  const hasInboundIds = (t.confirmed_inbound_ids || []).length > 0;
  const footer = readonly
    ? `
      <span class="wx-pill ok">${t.status === "auto_confirmed" ? "✅ AI 专家团自动入库" : "✓ 人工确认入库"} · 单号 #${(t.confirmed_inbound_ids || []).join(", #")} · ${esc(t.confirmed_by || "")} · ${esc((t.confirmed_at || "").replace("T", " "))}</span>
      <div class="grow"></div>
      ${hasInboundIds ? `<button class="btn ${t.status === "auto_confirmed" ? "danger" : "secondary"}" onclick="wxOpenRejectModal(${t.id})">↩ 驳回重判</button>` : ""}`
    : `
      <div class="wx-foot-sum" id="wxFootSum"></div>
      <div class="grow"></div>
      <label class="lg-sync-chk" style="margin-right:6px;" title="已付款/部分付款时自动记入管理账（货款/包材实付）">
        <input id="wxSyncLedger" type="checkbox" checked />
        <span>同步记入管理账</span>
      </label>
      ${t.status === "ignored"
        ? `<button class="btn secondary" onclick="wxReopenTodo(${t.id})">恢复为待处理</button>`
        : `<button class="btn ghost" onclick="wxIgnoreTodo(${t.id})">忽略</button>`}
      ${t._queued
        ? `<button class="btn secondary" id="wxConfirmBtn" disabled>⏳ 已加入入库队列</button>`
        : `<button class="btn green" id="wxConfirmBtn" onclick="wxConfirmTodo(${t.id})"><svg class="ic"><use href="#i-check"/></svg> 确认入库到【${esc(whName)}】</button>`}`;

  return `
    <div class="wx-split">
      <div class="wx-pane-src">
        ${reviewHtml}
        ${wxChatHtml(t)}
        ${attHtml}
        ${aiNoteHtml}
      </div>
      <div class="wx-pane-form">
        <div>
          <div class="wx-sec-title">🧾 入库信息</div>
          <div class="wx-form">
            <div class="field"><label>入库分仓（可改）</label>
              <select id="wxWhKey" onchange="wxChangeWarehouse(${t.id}, this.value)" ${dis}>${whOpts}</select></div>
            <div class="field"><label>入库日期</label><input type="date" id="wxDate" value="${esc(dateVal)}" ${dis} /></div>
            <div class="field"><label>供应商</label><input id="wxSupplier" value="${esc(d.supplier || "")}" placeholder="如：颜岩" ${dis} /></div>
            <div class="field"><label>付款状态</label>
              <select id="wxPayStatus" ${dis}>
                <option value="paid" ${(d.pay_status || "paid") === "paid" ? "selected" : ""}>已付款</option>
                <option value="unpaid" ${d.pay_status === "unpaid" ? "selected" : ""}>待付款（赊欠/月结）</option>
                <option value="partial" ${d.pay_status === "partial" ? "selected" : ""}>部分付款</option>
              </select></div>
            <div class="field"><label>运费（元）</label><input type="number" step="any" id="wxFreight" value="${d.freight || 0}" oninput="wxUpdateFootSummary()" ${dis} /></div>
            <div class="field"><label>备注</label><input id="wxRemark" value="${esc(d.remark || "")}" placeholder="选填，自动附勾选票据" ${dis} /></div>
          </div>
        </div>

        <div>
          <div class="wx-sec-title">
            <span>📦 入库明细 <small>${lines.length} 项 · 点击商品名可搜索本仓档案</small></span>
            <div class="grow"></div>
            ${readonly ? "" : `<button class="btn sm secondary" onclick="wxAddEmptyLine(${t.id})">＋ 新增一行</button>`}
          </div>
          <div class="wx-lines">
            <table>
              <thead><tr><th>商品</th><th>数量</th><th>单价(元)</th><th>金额</th><th></th></tr></thead>
              <tbody id="wxLinesBody">${lines.map((ln) => wxLineRow(ln, prods, readonly, d.date)).join("")}</tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
    <footer class="wx-foot">${footer}</footer>`;
}

async function wxAddEmptyLine(todoId) {
  const t = WX_TODOS.find((x) => x.id === todoId);
  if (!t) return;
  const prods = await wxEnsureProducts(t.warehouse_key);
  const tbody = $("wxLinesBody");
  if (!tbody) return;
  const tmp = document.createElement("tbody");
  tmp.innerHTML = wxLineRow({ product_id: 0, product_name: "", category: "包材", quantity: 1, unit: "个", unit_price: 0, date: $("wxDate")?.value || "" }, prods, false, $("wxDate")?.value || "");
  const tr = tmp.firstElementChild;
  tbody.appendChild(tr);
  wxRefreshRow(tr);
  tr.querySelector(".wx-ln-name")?.focus();
}

async function wxChangeWarehouse(todoId, newWhKey) {
  return ActionGuard.run(`wxWh:${todoId}`, async () => {
    try {
      toast("正在按新分仓重新匹配商品…");
      const updated = await api(`/api/wechat/todos/${todoId}/rematch`, "POST", { warehouse_key: newWhKey });
      const idx = WX_TODOS.findIndex((x) => x.id === todoId);
      if (idx >= 0) WX_TODOS[idx] = updated;
      await wxEnsureProducts(newWhKey);
      await renderWxTodos();
      toast(`已切换至 ${updated.warehouse_name} 并重新匹配商品`);
    } catch (e) {
      toast("切换分仓失败：" + e.message);
    }
  });
}

async function wxConfirmTodo(todoId) {
  const rows = Array.from(document.querySelectorAll("#wxLinesBody .wx-line-row"));
  const lines = rows.map((tr) => ({
    product_id: Number(tr.querySelector(".wx-ln-pid")?.value || 0),
    product_name: (tr.querySelector(".wx-ln-name")?.value || "").trim(),
    category: tr.querySelector(".wx-ln-cat")?.value || "包材",
    quantity: Number(tr.querySelector(".wx-ln-qty")?.value || 0),
    unit: (tr.querySelector(".wx-ln-unit")?.value || "个").trim() || "个",
    unit_price: Number(tr.querySelector(".wx-ln-price")?.value || 0),
    date: (tr.querySelector(".wx-ln-date")?.value || "").trim(),
  })).filter((x) => x.quantity > 0);

  if (!lines.length) {
    toast("请至少填写一条数量大于 0 的明细");
    return;
  }
  const selectedAttachments = Array.from(document.querySelectorAll(".wx-att-chk:checked"))
    .map((el) => el.dataset.url)
    .filter(Boolean);

  const payload = {
    warehouse_key: $("wxWhKey")?.value || "aosidi",
    date: $("wxDate")?.value || new Date().toISOString().slice(0, 10),
    supplier: ($("wxSupplier")?.value || "").trim(),
    pay_status: $("wxPayStatus")?.value || "paid",
    freight: Number($("wxFreight")?.value || 0),
    remark: ($("wxRemark")?.value || "").trim(),
    selected_attachments: selectedAttachments,
    lines,
    sync_to_ledger: $("wxSyncLedger") ? !!$("wxSyncLedger").checked : true,
  };
  return ActionGuard.run(`wxConfirm:${todoId}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `微信待办确认入库 #${todoId}`,
        summary: `${lines.length} 行 · ${payload.date}`,
        method: "POST",
        path: `/api/wechat/todos/${todoId}/confirm`,
        body: payload,
        dedupe_key: `wx_confirm:${todoId}`,
        allow_recent_done_dedupe_sec: 10,
        onDone: (t) => {
          delete WX_WH_PRODUCTS_CACHE[payload.warehouse_key];
          refreshWxTodos(true);
          if (typeof loadDashboard === "function") loadDashboard();
          if (typeof loadStock === "function") loadStock();
          const res = t.result || {};
          const extra = (res.created_products && res.created_products.length)
            ? `（自动新建商品：${res.created_products.join("、")}）` : "";
          if (extra) toast(`微信入库完成 ${extra}`, 4200);
        },
      });
      const tObj = WX_TODOS.find((x) => x.id === Number(todoId));
      if (tObj) tObj._queued = true;
      toast(r.message || "已加入队列入库，可继续审核下一条", 3800);
      renderWxTodos();
    } catch (e) {
      toast("确认入库失败：" + e.message);
    }
  }, { loadingText: "入队中…" });
}

async function wxIgnoreTodo(todoId) {
  return ActionGuard.run(`wxIgnore:${todoId}`, async () => {
    try {
      await api(`/api/wechat/todos/${todoId}/ignore`, "POST", {});
      toast("已忽略该待办");
      await refreshWxTodos(true);
    } catch (e) {
      toast("操作失败：" + e.message);
    }
  });
}

async function wxReopenTodo(todoId) {
  return ActionGuard.run(`wxReopen:${todoId}`, async () => {
    try {
      await api(`/api/wechat/todos/${todoId}/reopen`, "POST", {});
      toast("已恢复为待处理");
      await refreshWxTodos(true);
    } catch (e) {
      toast("操作失败：" + e.message);
    }
  });
}

async function wxCorrectTodo(todoId) {
  const inp = $("wxCorrectInput");
  const btn = $("wxCorrectBtn");
  const hint = ((inp && inp.value) || "").trim();
  if (!hint) { toast("请先输入补充说明或纠错内容"); inp && inp.focus(); return; }
  return ActionGuard.run(`wxCorrect:${todoId}`, async () => {
    try {
      const r = await api(`/api/wechat/todos/${todoId}/correct`, "POST", { hint });
      if (r && r.todo) {
        const idx = WX_TODOS.findIndex((x) => x.id === todoId);
        if (idx >= 0) WX_TODOS[idx] = r.todo;
        await wxEnsureProducts(r.todo.warehouse_key);
        await renderWxTodos();
      }
      const memSaved = r && r.memory && (r.memory.added || r.memory.reactivated);
      toast(memSaved ? "已按你的要求重新识别，并自动记住该规则 💡" : "已按你的要求重新识别");
    } catch (e) {
      toast("重新识别失败：" + e.message);
    }
  }, { btn, loadingText: "识别中…" });
}

async function wxRetryBatch(batchId) {
  return ActionGuard.run(`wxRetryBatch:${batchId}`, async () => {
    try {
      await api(`/api/wechat/batches/${batchId}/retry`, "POST", {});
      toast("已重新提交 AI 识别，稍后刷新查看");
      setTimeout(() => refreshWxTodos(true), 4000);
    } catch (e) {
      toast("重试失败：" + e.message);
    }
  });
}

function wxOpenRejectModal(todoId) {
  const t = WX_TODOS.find((x) => x.id === Number(todoId));
  if (!t) return;
  const ids = (t.confirmed_inbound_ids || []).join(", #");
  openModal(`
    <h3>↩ 驳回重判：${esc(t.title || t.group_name || "微信待办")} <button class="close" onclick="closeModal()">✕</button></h3>
    <div class="alert warn" style="margin-bottom:10px;">
      驳回将自动<b>撤回本次生成的入库单</b>（#${esc(ids)}，同步回滚【${esc(t.warehouse_name || t.warehouse_key)}】库存、FIFO 成本与管理账），保留完整的多轮识别、专家评审与驳回留痕，并退回「待处理」由你终审。
    </div>
    <div class="field">
      <label>驳回原因 / 纠错意见（可选；填别名或装箱换算规则会自动写入 AI 记忆）</label>
      <textarea id="wxRejReason" rows="2" placeholder="例如：1板邮政6号箱是100个；或 应该归属奥斯迪仓；或 付款状态应为待付款"></textarea>
    </div>
    <label style="display:flex;align-items:center;gap:6px;font-size:13px;margin:8px 0;">
      <input type="checkbox" id="wxRejReRun" checked /> 撤回后立即按上述意见重新识别（重判后停在待处理，不再自动入库）
    </label>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn danger" id="wxRejSubmitBtn" onclick="wxSubmitReject(${t.id})">确认撤回并驳回重判</button>
    </div>`);
}

async function wxSubmitReject(todoId) {
  const reason = ($("wxRejReason")?.value || "").trim();
  const re_recognize = !!$("wxRejReRun")?.checked;
  return ActionGuard.run(`wxReject:${todoId}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `驳回重判微信待办 #${todoId}`,
        summary: reason ? reason.slice(0, 60) : (re_recognize ? "撤回并重新识别" : "撤回退回待处理"),
        method: "POST",
        path: `/api/wechat/todos/${todoId}/reject`,
        body: { reason, re_recognize },
        dedupe_key: `wx_reject:${todoId}`,
        onDone: () => {
          WX_ACTIVE_ID = todoId;
          WX_STATUS_FILTER = "pending";
          document.querySelectorAll("#wxStatusSeg .seg-item").forEach((b) => {
            b.classList.toggle("active", b.dataset.status === "pending");
          });
          refreshWxTodos(true);
          if (typeof loadDashboard === "function") loadDashboard();
          if (typeof loadStock === "function") loadStock();
        },
      });
      closeModal();
      toast(r.message || "已加入队列撤回并驳回重判，可先关闭窗口", 3800);
    } catch (e) {
      toast("驳回失败：" + e.message);
    }
  }, { btn: $("wxRejSubmitBtn"), loadingText: "入队中…" });
}

/* ==================== 微信群「财务随手记」待办渲染与一键入账 ==================== */
function wxRenderLedgerDetail(t) {
  const d = t.draft || {};
  const items = Array.isArray(d.items) ? d.items : [];
  const readonly = t.status === "confirmed";
  const dis = readonly ? "disabled" : "";
  const natureLabels = {
    goods_purchase: "货款/包材/代发实付",
    period_expense: "当期期间费用",
    amortize: "跨期待摊费用",
    asset_transfer: "押金/预付/划转",
    labor_settle: "实发工资/人工",
    express_settle: "物流/快递实付",
    defect_recovery: "残次品/其他收入",
  };
  const scopeOpts = (sel) => `<option value="hq"${sel === "hq" ? " selected" : ""}>公司总部</option>` +
    (WX_WAREHOUSES || []).map((w) => `<option value="${esc(w.key)}"${w.key === sel ? " selected" : ""}>${esc(w.name)}</option>`).join("");
  const natureOpts = (sel) => Object.entries(natureLabels).map(([k, lbl]) =>
    `<option value="${k}"${k === sel ? " selected" : ""}>${lbl}</option>`
  ).join("");

  const rowsHtml = items.map((it, idx) => `
    <div class="card" style="padding:10px;margin-bottom:8px;border-left:3px solid ${it.confidence === "red" ? "#dc2626" : (it.confidence === "yellow" ? "#d97706" : "#16a34a")};" data-wx-lg-idx="${idx}">
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
        <select class="wx-lg-nature" ${dis}>${natureOpts(it.nature || "period_expense")}</select>
        <select class="wx-lg-wh" ${dis}>${scopeOpts(it.warehouse_key || "hq")}</select>
        <input class="wx-lg-date" type="date" value="${esc(it.date || d.date || "")}" ${dis} style="width:130px;" />
        <input class="wx-lg-cat" type="text" value="${esc(it.category || "")}" placeholder="类目" ${dis} style="width:130px;" />
        <input class="wx-lg-amt" type="number" step="0.01" value="${Number(it.amount || 0)}" ${dis} style="width:100px;font-weight:700;" />
        <input class="wx-lg-remark" type="text" value="${esc(it.remark || "")}" placeholder="备注" ${dis} style="flex:1;min-width:140px;" />
      </div>
      ${(it.warnings || []).map((w) => `<div style="font-size:12px;color:#92400e;margin-top:4px;">💡 ${esc(w)}</div>`).join("")}
    </div>
  `).join("");

  return `<div style="padding:12px;">
    <div class="muted" style="font-size:12px;margin-bottom:8px;">💰 微信群财务随手记待办 · 聊天原文：</div>
    <pre style="white-space:pre-wrap;font-size:12px;background:#f8fafc;padding:8px 10px;border-radius:8px;margin-bottom:10px;">${esc(t.summary || "")}</pre>
    <div id="wxLedgerRows">${rowsHtml || '<div class="muted">暂无财务草稿明细</div>'}</div>
    ${readonly
      ? `<div style="color:#16a34a;font-weight:600;margin-top:10px;">✅ 已确认入账到中央管理账（${esc(t.confirmed_by || "")} · ${esc(t.confirmed_at || "")}）</div>`
      : `<div style="display:flex;gap:8px;align-items:center;margin-top:12px;">
          <input id="wxLgRemember" type="text" placeholder="可选：记住归类规则写入 AI 记忆" style="flex:1;" />
          <button class="btn primary" onclick="wxConfirmLedgerTodo(${t.id})">确认入账到管理账</button>
          <button class="btn ghost" onclick="wxIgnoreTodo(${t.id})">忽略</button>
        </div>`
    }
  </div>`;
}

async function wxConfirmLedgerTodo(todoId) {
  const t = WX_TODOS.find((x) => x.id === Number(todoId));
  const orig = (t && t.draft && Array.isArray(t.draft.items)) ? t.draft.items : [];
  const cards = Array.from(document.querySelectorAll("#wxLedgerRows [data-wx-lg-idx]"));
  const items = cards.map((card, i) => {
    const base = orig[i] || {};
    const nature = card.querySelector(".wx-lg-nature")?.value || base.nature || "period_expense";
    const wh = card.querySelector(".wx-lg-wh")?.value || base.warehouse_key || "hq";
    return {
      date: card.querySelector(".wx-lg-date")?.value || base.date || new Date().toISOString().slice(0, 10),
      direction: nature === "defect_recovery" ? "income" : (base.direction || "expense"),
      nature,
      category: (card.querySelector(".wx-lg-cat")?.value || base.category || "其他费用").trim(),
      amount: Number(card.querySelector(".wx-lg-amt")?.value || 0),
      fee: Number(base.fee || 0),
      scope_type: wh === "hq" ? "hq" : "warehouse",
      warehouse_key: wh,
      amort_start_month: base.amort_start_month || "",
      amort_end_month: base.amort_end_month || "",
      settle_month: base.settle_month || "",
      pay_status: base.pay_status || "paid",
      ref_product_name: base.ref_product_name || "",
      remark: (card.querySelector(".wx-lg-remark")?.value || "").trim(),
      is_ad_spend: !!base.is_ad_spend,
    };
  });
  const remember_rule = ($("wxLgRemember")?.value || "").trim();
  return ActionGuard.run(`wxConfirmLedger:${todoId}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `微信财务随手记入账 #${todoId}`,
        summary: `${items.length} 笔`,
        method: "POST",
        path: `/api/wechat/todos/${todoId}/confirm-ledger`,
        body: { items, remember_rule },
        dedupe_key: `wx_confirm_ledger:${todoId}`,
        allow_recent_done_dedupe_sec: 10,
      });
      toast(r.message || "已加入队列入账管理账", 3800);
    } catch (e) {
      toast("入账失败：" + e.message);
    }
  }, { loadingText: "入队中…" });
}
