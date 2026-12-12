/* ==================== 微信群自动入库待办（待办中心 → 微信群） ==================== */
let WX_PENDING_N = 0;
let WX_PENDING_LIST = [];
let WX_TODOS = [];
let WX_WAREHOUSES = [];
let WX_BATCHES = [];
let WX_STATUS_FILTER = "pending";
let WX_ACTIVE_ID = 0;
let WX_LOADED = false;
let WX_FETCHING = false;
const WX_WH_PRODUCTS_CACHE = {};

function wxOnTabOpen() {
  const box = $("evaWxList");
  if (WX_LOADED) {
    renderWxTodos();
    // 后台静默刷新最新状态，不阻塞当前界面
    refreshWxTodos(true, true);
  } else {
    if (box) box.innerHTML = `<div class="empty">正在加载微信群待办…</div>`;
    refreshWxTodos(true);
  }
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

function wxFilterStatus(status) {
  WX_STATUS_FILTER = status || "pending";
  document.querySelectorAll("#wxStatusSeg .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.status === WX_STATUS_FILTER);
  });
  refreshWxTodos(true);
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
    const d = await api(`/api/wechat/todos?status=${encodeURIComponent(WX_STATUS_FILTER)}&limit=60`);
    WX_LOADED = true;
    WX_PENDING_N = Number(d.pending_count || 0);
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
    // 未登录或网络波动时不弹窗打扰
  } finally {
    WX_FETCHING = false;
  }
}

const WX_COLLAPSED = new Set();
function wxToggleGroup(g) {
  if (WX_COLLAPSED.has(g)) WX_COLLAPSED.delete(g); else WX_COLLAPSED.add(g);
  renderWxTodos();
}

function wxOpenGroup(g) {
  const t = WX_TODOS.find((x) => (x.group_name || "未知群聊") === g);
  if (t) WX_ACTIVE_ID = t.id;
  renderWxTodos();
}

function wxOpenTodo(id) {
  WX_ACTIVE_ID = Number(id) || 0;
  renderWxTodos();
}

const WX_CAT_OPTS = ["包材", "库存商品", "订单商品", "人工"];
const wxCatLabel = (c) => ({ pack: "包材", packaging: "包材", stock: "库存商品", order: "订单商品", labor: "人工" }[c] || c || "包材");

let WX_RID = 0;
function wxProdList(prods) {
  return (prods || []).map((p) => `<option value="${esc(p.name)}">${esc(p.base_unit || "个")}</option>`).join("");
}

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
          <input class="wx-ln-name" list="wxProdList" value="${esc(name)}" placeholder="输入商品名；选已有商品则自动匹配" oninput="wxNameInput(this)" ${dis} />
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
        ${readonly ? "" : `<button class="wx-x" title="删除此行" onclick="this.closest('tr').remove()">✕</button>`}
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
}
function wxCalc(el) { wxRefreshRow(el.closest("tr")); }
function wxRefreshAllRows() { document.querySelectorAll("#wxLinesBody .wx-line-row").forEach(wxRefreshRow); }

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
    ${tr.dataset.raw ? `<div class="wx-insight" style="margin-bottom:12px"><b>群内原始名称</b>${esc(tr.dataset.raw)}</div>` : ""}
    <div class="wx-form" style="grid-template-columns:repeat(2,minmax(0,1fr))">
      <div class="field wide"><label>商品名称</label><input id="wxMdName" value="${esc(q(".wx-ln-name").value)}" ${dis} /></div>
      <div class="field"><label>分类</label><select id="wxMdCat" ${dis}>${WX_CAT_OPTS.map((c) => `<option ${q(".wx-ln-cat").value === c ? "selected" : ""}>${c}</option>`).join("")}</select></div>
      <div class="field"><label>入库日期</label><input type="date" id="wxMdDate" value="${esc(q(".wx-ln-date").value)}" ${dis} /></div>
      <div class="field"><label>数量</label><input type="number" step="any" id="wxMdQty" value="${qty}" ${dis} /></div>
      <div class="field"><label>单位</label><input id="wxMdUnit" value="${esc(q(".wx-ln-unit").value)}" ${dis} /></div>
      <div class="field"><label>单价（元）${tr.dataset.hist === "1" ? '<span class="wx-hint">· 取自历史价</span>' : ""}</label><input type="number" step="any" id="wxMdPrice" value="${price}" ${dis} /></div>
      <div class="field"><label>金额（元）</label><input id="wxMdAmt" value="${(qty * price).toFixed(2)}" disabled /></div>
    </div>
    <div class="modal-foot">
      ${readonly ? "" : `<button class="btn danger" onclick="document.querySelector('#wxLinesBody tr[data-rid=\\'${rid}\\']').remove();closeModal()">删除此行</button>`}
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
// 将 "[09:21] 作者：内容" 的聊天摘要解析成气泡
function wxChatHtml(summary) {
  const lines = String(summary || "").split(/\r?\n/).filter((s) => s.trim());
  if (!lines.length) return "";
  const items = lines.map((raw) => {
    const m = raw.match(/^\s*\[([^\]]+)\]\s*(?:([^：:]{1,20})[：:])?\s*(.*)$/);
    if (!m) return `<div class="wx-msg"><div class="wx-msg-body">${esc(raw)}</div></div>`;
    const who = m[2] || "";
    return `<div class="wx-msg">
      <div class="wx-avatar">${esc((who || "群").slice(0, 1))}</div>
      <div class="wx-msg-main">
        <div class="wx-msg-meta">${esc(who)}<span>${esc(m[1])}</span></div>
        <div class="wx-msg-body">${esc(m[3])}</div>
      </div></div>`;
  }).join("");
  return `<div class="wx-sec"><div class="wx-sec-title">💬 群聊原文</div><div class="wx-chat">${items}</div></div>`;
}

function wxTimeShort(s) {
  return String(s || "").replace(/^\d{4}-/, "").slice(0, 11);
}

async function renderWxTodos() {
  const box = $("evaWxList");
  const batchBox = $("evaWxBatches");
  if (!box) return;

  // 状态分段上的数量角标
  const pendSeg = document.querySelector('#wxStatusSeg [data-status="pending"]');
  if (pendSeg) pendSeg.innerHTML = `待处理${WX_PENDING_N ? `<span class="wx-count">${WX_PENDING_N}</span>` : ""}`;

  if (!WX_TODOS.length) {
    const emptyMap = {
      pending: ["🎉", "全部处理完啦", "群里出现送货 / 到货 / 票据信息后，会自动识别并出现在这里。"],
      confirmed: ["📦", "暂无已入库记录", "确认入库的待办会归档在这里。"],
      ignored: ["🗂️", "暂无已忽略记录", "被忽略的待办可在这里恢复。"],
    };
    const e = emptyMap[WX_STATUS_FILTER] || ["📭", "暂无记录", ""];
    box.innerHTML = `<div class="wx-empty"><div class="wx-empty-ic">${e[0]}</div><div class="wx-empty-t">${e[1]}</div><div class="wx-empty-s">${e[2]}</div></div>`;
  } else {
    let active = WX_TODOS.find((t) => t.id === WX_ACTIVE_ID) || WX_TODOS[0];
    WX_ACTIVE_ID = active.id;
    const prods = await wxEnsureProducts(active.warehouse_key);

    // 按群聊分组（会话列表）
    const groups = new Map();
    WX_TODOS.forEach((t) => {
      const g = t.group_name || "未知群聊";
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(t);
    });
    const activeGroup = active.group_name || "未知群聊";
    const hue = (s) => { let h = 0; for (const c of s) h = (h * 31 + c.charCodeAt(0)) % 360; return h; };
    const avatar = (g, cls = "") => `<div class="wx-gav ${cls}" style="background:hsl(${hue(g)},55%,52%)">${esc(Array.from(g)[0] || "群")}</div>`;

    const chats = Array.from(groups.entries()).map(([g, items]) => {
      const latest = items.slice().sort((x, y) => String(y.created_at).localeCompare(String(x.created_at)))[0];
      const whs = Array.from(new Set(items.map((t) => t.warehouse_name || t.warehouse_key).filter(Boolean)));
      return `<button class="wx-chat-item ${g === activeGroup ? "active" : ""}" onclick="wxOpenGroup(decodeURIComponent('${encodeURIComponent(g)}'))">
        ${avatar(g)}
        <div class="wx-chat-main">
          <div class="wx-chat-row"><span class="wx-chat-name" title="${esc(g)}">${esc(g)}</span><span class="wx-card-time">${esc(wxTimeShort(latest.created_at))}</span></div>
          <div class="wx-chat-row"><span class="wx-chat-prev">${esc(latest.title || "")}</span>${WX_STATUS_FILTER === "pending" ? `<span class="wx-unread">${items.length}</span>` : `<span class="wx-chat-cnt">${items.length}条</span>`}</div>
          ${whs.length ? `<div class="wx-chat-wh">${esc(whs.join(" · "))}</div>` : ""}
        </div>
      </button>`;
    }).join("");

    const groupTodos = groups.get(activeGroup) || [active];
    const tabs = groupTodos.length > 1 ? `<div class="wx-tabs">${groupTodos.map((t) => {
      const n = (t.draft?.lines || []).length;
      return `<button class="wx-tab ${t.id === active.id ? "active" : ""}" onclick="wxOpenTodo(${t.id})"><span class="wx-wh">${esc(t.warehouse_name || t.warehouse_key || "未分仓")}</span><span class="wx-tab-t">${esc(t.title || "未命名")}</span><span class="wx-tab-n">${n}项</span></button>`;
    }).join("")}</div>` : "";

    box.innerHTML = `<div class="wx-layout"><aside class="wx-list">${chats}</aside>
      <section class="wx-detail">
        <div class="wx-conv-head">${avatar(activeGroup, "lg")}<div><div class="wx-conv-name">${esc(activeGroup)}</div><div class="wx-conv-sub">${groupTodos.length} 条${WX_STATUS_FILTER === "pending" ? "待处理" : ""}待办</div></div></div>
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
        todo_created: '<span class="wx-pill ok">已建待办</span>',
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
  const d = t.draft || {};
  const lines = Array.isArray(d.lines) ? d.lines : [];
  const atts = Array.isArray(t.attachments) ? t.attachments : [];
  const readonly = t.status === "confirmed";
  const dis = readonly ? "disabled" : "";
  const dateVal = d.date || new Date().toISOString().slice(0, 10);

  const whOpts = (WX_WAREHOUSES || []).map((w) =>
    `<option value="${esc(w.key)}" ${w.key === t.warehouse_key ? "selected" : ""}>${esc(w.name)}</option>`
  ).join("");

  const attHtml = atts.length ? `
    <div class="wx-sec">
      <div class="wx-sec-title">📎 群内图片 <small>AI 已自动勾选有效票据作为入库附件，点击图片放大</small></div>
      <div class="wx-atts">
        ${atts.map((a, idx) => `
          <label class="wx-att ${a.valid ? "valid" : ""}">
            <img src="${esc(routePath(a.url))}" alt="群图片" onclick="event.preventDefault();wxPreviewAtt(${t.id}, ${idx})" />
            <div class="wx-att-foot">
              <input type="checkbox" class="wx-att-chk" data-url="${esc(a.url)}" ${a.valid ? "checked" : ""} ${dis} />
              <span>${a.valid ? "有效票据" : "非票据"}</span>
            </div>
            ${a.reason ? `<div class="wx-att-reason">${esc(a.reason)}</div>` : ""}
          </label>`).join("")}
      </div>
    </div>` : "";

  const insights = [
    t.warehouse_reason ? `<div class="wx-insight"><b>自动分仓</b>${esc(t.warehouse_reason)}</div>` : "",
    t.ai_reason ? `<div class="wx-insight"><b>AI 判断</b>${esc(t.ai_reason)}</div>` : "",
  ].join("");

  const footer = readonly
    ? `<span class="wx-pill ok">✓ 已确认入库 · 单号 ${(t.confirmed_inbound_ids || []).join(", ")} · ${esc(t.confirmed_by || "")} · ${esc(t.confirmed_at || "")}</span>`
    : `
      <button class="btn sm secondary" onclick="wxAddEmptyLine(${t.id})">＋ 新增一行</button>
      <div class="grow"></div>
      ${t.status === "ignored"
        ? `<button class="btn secondary" onclick="wxReopenTodo(${t.id})">恢复为待处理</button>`
        : `<button class="btn ghost" onclick="wxIgnoreTodo(${t.id})">忽略</button>`}
      <button class="btn green" onclick="wxConfirmTodo(${t.id})"><svg class="ic"><use href="#i-check"/></svg> 确认入库到所选分仓</button>`;

  return `
    <header class="wx-head">
      <div class="wx-head-main">
        <h4>${esc(t.title || t.group_name || "微信群待办")}</h4>
        <div class="wx-head-sub"><span class="wx-wh">${esc(t.warehouse_name || t.warehouse_key || "")}</span>
          <span>识别于 ${esc(t.created_at || "")}</span></div>
      </div>
    </header>
    ${insights ? `<div class="wx-insights">${insights}</div>` : ""}
    ${wxChatHtml(t.summary)}

    <div class="wx-sec">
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
        <div class="field"><label>运费（元）</label><input type="number" step="any" id="wxFreight" value="${d.freight || 0}" ${dis} /></div>
        <div class="field wide"><label>备注</label><input id="wxRemark" value="${esc(d.remark || "")}" placeholder="选填，确认时会自动附上勾选的票据图片" ${dis} /></div>
      </div>
    </div>

    ${attHtml}

    <div class="wx-sec">
      <div class="wx-sec-title">📦 入库明细 <small>${lines.length} 项</small></div>
      <div class="wx-lines">
        <table>
          <thead><tr><th>商品</th><th>数量</th><th>单价(元)</th><th>金额</th><th></th></tr></thead>
          <tbody id="wxLinesBody">${lines.map((ln) => wxLineRow(ln, prods, readonly, d.date)).join("")}</tbody>
        </table>
        <datalist id="wxProdList">${wxProdList(prods)}</datalist>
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
  tbody.insertAdjacentHTML("beforeend", wxLineRow({ quantity: 1, unit: "个", unit_price: 0 }, prods, false, $("wxDate")?.value || ""));
  wxRefreshRow(tbody.lastElementChild);
}


async function wxChangeWarehouse(todoId, newWhKey) {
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
  };
  try {
    const r = await api(`/api/wechat/todos/${todoId}/confirm`, "POST", payload);
    const extra = (r.created_products && r.created_products.length)
      ? `（自动新建商品：${r.created_products.join("、")}）` : "";
    toast(`已入库到【${r.warehouse_name}】，共 ${r.created_inbound_ids.length} 条${extra}`);
    delete WX_WH_PRODUCTS_CACHE[payload.warehouse_key];
    await refreshWxTodos(true);
    if (typeof loadDashboard === "function") loadDashboard();
    if (typeof loadStock === "function") loadStock();
  } catch (e) {
    toast("确认入库失败：" + e.message);
  }
}

async function wxIgnoreTodo(todoId) {
  try {
    await api(`/api/wechat/todos/${todoId}/ignore`, "POST", {});
    toast("已忽略该待办");
    await refreshWxTodos(true);
  } catch (e) {
    toast("操作失败：" + e.message);
  }
}

async function wxReopenTodo(todoId) {
  try {
    await api(`/api/wechat/todos/${todoId}/reopen`, "POST", {});
    toast("已恢复为待处理");
    await refreshWxTodos(true);
  } catch (e) {
    toast("操作失败：" + e.message);
  }
}

async function wxRetryBatch(batchId) {
  try {
    await api(`/api/wechat/batches/${batchId}/retry`, "POST", {});
    toast("已重新提交 AI 识别，稍后刷新查看");
    setTimeout(() => refreshWxTodos(true), 4000);
  } catch (e) {
    toast("重试失败：" + e.message);
  }
}
