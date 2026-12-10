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

function wxOpenTodo(id) {
  WX_ACTIVE_ID = Number(id) || 0;
  renderWxTodos();
}

async function renderWxTodos() {
  const box = $("evaWxList");
  const batchBox = $("evaWxBatches");
  if (!box) return;

  if (!WX_TODOS.length) {
    const emptyMap = {
      pending: "暂无待处理的微信群入库待办 🎉　群里出现送货/到货/票据信息后会自动出现在这里。",
      confirmed: "暂无已入库的微信群待办记录。",
      ignored: "暂无已忽略的微信群待办记录。",
    };
    box.innerHTML = `<div class="empty">${emptyMap[WX_STATUS_FILTER] || "暂无记录"}</div>`;
  } else {
    let active = WX_TODOS.find((t) => t.id === WX_ACTIVE_ID) || WX_TODOS[0];
    WX_ACTIVE_ID = active.id;
    const prods = await wxEnsureProducts(active.warehouse_key);

    const btns = WX_TODOS.map((t) => {
      const isAct = t.id === active.id;
      const linesN = (t.draft?.lines || []).length;
      const attN = (t.attachments || []).filter((a) => a.valid).length;
      const label = `[${t.warehouse_name || t.warehouse_key}] ${t.title || t.group_name} (${linesN}项${attN ? `·${attN}图` : ""})`;
      return `<button class="btn sm ${isAct ? "" : "secondary"}" onclick="wxOpenTodo(${t.id})">${esc(label)}</button>`;
    }).join("");

    box.innerHTML =
      `<div class="eva-btn-row" style="margin-bottom:12px;">${btns}</div>` +
      wxRenderDetail(active, prods);
  }

  if (batchBox) {
    if (!WX_BATCHES.length) {
      batchBox.innerHTML = `<div class="muted">暂无推送记录</div>`;
    } else {
      const stMap = {
        todo_created: '<span class="badge" style="background:var(--primary-light);color:var(--primary);">已建待办</span>',
        ignored: '<span class="badge">已忽略</span>',
        processing: '<span class="badge">识别中</span>',
        queued: '<span class="badge">排队中</span>',
        error: '<span class="badge" style="background:#fee2e2;color:#b91c1c;">失败</span>',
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

  const whOpts = (WX_WAREHOUSES || []).map((w) =>
    `<option value="${esc(w.key)}" ${w.key === t.warehouse_key ? "selected" : ""}>${esc(w.name)}</option>`
  ).join("");

  const prodOptsHtml = (selectedPid) => {
    const opts = [`<option value="0" ${!selectedPid ? "selected" : ""}>🆕 新建商品（按右侧名称）</option>`];
    (prods || []).forEach((p) => {
      opts.push(`<option value="${p.id}" ${Number(p.id) === Number(selectedPid) ? "selected" : ""}>${esc(p.name)}（${esc(p.base_unit || "个")}）</option>`);
    });
    return opts.join("");
  };

  const attHtml = atts.length ? `
    <div style="margin:12px 0;padding:10px;border:1px solid var(--border);border-radius:8px;background:var(--bg-soft,rgba(0,0,0,0.02));">
      <div style="font-weight:600;margin-bottom:8px;">📎 群内图片（已由 AI 自动勾选有效票据作为入库附件，点击图片可放大）</div>
      <div style="display:flex;flex-wrap:wrap;gap:12px;">
        ${atts.map((a, idx) => `
          <div style="width:150px;border:1px solid ${a.valid ? "var(--primary,#2563eb)" : "var(--border)"};border-radius:8px;padding:6px;background:var(--card,#fff);">
            <img src="${esc(routePath(a.url))}" alt="群图片" style="width:100%;height:96px;object-fit:cover;border-radius:4px;cursor:zoom-in;"
              onclick="wxPreviewAtt(${t.id}, ${idx})" />
            <label style="display:flex;align-items:center;gap:4px;margin-top:6px;font-size:12px;cursor:pointer;">
              <input type="checkbox" class="wx-att-chk" data-url="${esc(a.url)}" ${a.valid ? "checked" : ""} ${readonly ? "disabled" : ""} />
              <span>${a.valid ? "✅ 有效票据" : "⚪ 非票据"}</span>
            </label>
            <div class="muted" style="font-size:11px;line-height:1.3;margin-top:2px;">${esc(a.reason || "")}</div>
          </div>
        `).join("")}
      </div>
    </div>` : "";

  const catLabel = (c) => ({ pack: "包材", packaging: "包材", stock: "库存商品", order: "订单商品", labor: "人工" }[c] || c || "包材");
  const linesHtml = lines.map((ln, idx) => `
    <tr class="wx-line-row">
      <td>
        <select class="wx-ln-pid" style="min-width:160px;" ${readonly ? "disabled" : ""}>${prodOptsHtml(ln.product_id || 0)}</select>
      </td>
      <td>
        <input class="wx-ln-name" value="${esc(ln.product_name || ln.raw_name || "")}" placeholder="商品名称" style="width:140px;" ${readonly ? "disabled" : ""} />
      </td>
      <td>
        <select class="wx-ln-cat" style="width:90px;" ${readonly ? "disabled" : ""}>
          ${["包材", "库存商品", "订单商品", "人工"].map((c) => `<option value="${c}" ${catLabel(ln.category) === c ? "selected" : ""}>${c}</option>`).join("")}
        </select>
      </td>
      <td><input type="number" step="any" class="wx-ln-qty" value="${ln.quantity ?? ""}" style="width:86px;" ${readonly ? "disabled" : ""} /></td>
      <td><input class="wx-ln-unit" value="${esc(ln.unit || "个")}" style="width:62px;" ${readonly ? "disabled" : ""} /></td>
      <td>
        <input type="number" step="any" class="wx-ln-price" value="${ln.unit_price ?? 0}" style="width:86px;" ${readonly ? "disabled" : ""} />
        ${ln.price_from_history ? '<div class="muted" style="font-size:11px;">历史价</div>' : ""}
      </td>
      <td><input type="date" class="wx-ln-date" value="${esc(ln.date || d.date || "")}" style="width:130px;" ${readonly ? "disabled" : ""} /></td>
      <td>${readonly ? "" : `<button class="btn sm ghost" onclick="this.closest('tr').remove()">✕</button>`}</td>
    </tr>
  `).join("");

  return `
    <div style="border:1px solid var(--border);border-radius:10px;padding:14px;">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-bottom:10px;">
        <span class="badge" style="background:var(--primary-light);color:var(--primary);">群：${esc(t.group_name)}</span>
        <span class="muted">识别时间：${esc(t.created_at || "")}</span>
        ${t.warehouse_reason ? `<span class="muted">· 自动分仓依据：${esc(t.warehouse_reason)}</span>` : ""}
        ${t.ai_reason ? `<span class="muted">· AI 判断：${esc(t.ai_reason)}</span>` : ""}
      </div>

      ${t.summary ? `<pre style="margin:0 0 12px;padding:8px 10px;border-radius:6px;background:var(--bg-soft,rgba(0,0,0,0.03));font-size:12px;white-space:pre-wrap;max-height:140px;overflow:auto;">${esc(t.summary)}</pre>` : ""}

      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-bottom:10px;">
        <div class="field"><label>入库分仓（自动分仓，可改）</label>
          <select id="wxWhKey" onchange="wxChangeWarehouse(${t.id}, this.value)" ${readonly ? "disabled" : ""}>${whOpts}</select>
        </div>
        <div class="field"><label>入库日期</label>
          <input type="date" id="wxDate" value="${esc(d.date || new Date().toISOString().slice(0, 10))}" ${readonly ? "disabled" : ""} />
        </div>
        <div class="field"><label>供应商</label>
          <input id="wxSupplier" value="${esc(d.supplier || "")}" placeholder="如：颜岩" ${readonly ? "disabled" : ""} />
        </div>
        <div class="field"><label>付款状态</label>
          <select id="wxPayStatus" ${readonly ? "disabled" : ""}>
            <option value="paid" ${(d.pay_status || "paid") === "paid" ? "selected" : ""}>已付款</option>
            <option value="unpaid" ${d.pay_status === "unpaid" ? "selected" : ""}>待付款（赊欠/月结）</option>
            <option value="partial" ${d.pay_status === "partial" ? "selected" : ""}>部分付款</option>
          </select>
        </div>
        <div class="field"><label>运费</label>
          <input type="number" step="any" id="wxFreight" value="${d.freight || 0}" ${readonly ? "disabled" : ""} />
        </div>
        <div class="field"><label>备注</label>
          <input id="wxRemark" value="${esc(d.remark || "")}" placeholder="选填，确认时会自动附上勾选的票据图片" ${readonly ? "disabled" : ""} />
        </div>
      </div>

      ${attHtml}

      <div class="table-wrap" style="margin-top:8px;">
        <table class="table">
          <thead><tr><th>匹配本仓商品</th><th>商品名（新建时用）</th><th>分类</th><th>数量</th><th>单位</th><th>单价(元)</th><th>日期</th><th></th></tr></thead>
          <tbody id="wxLinesBody">${linesHtml}</tbody>
        </table>
      </div>

      <div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;align-items:center;">
        ${readonly ? `
          <span class="badge" style="background:#dcfce7;color:#166534;">已确认入库（单号 ID: ${(t.confirmed_inbound_ids || []).join(", ")} · ${esc(t.confirmed_by || "")} · ${esc(t.confirmed_at || "")}）</span>
        ` : `
          <button class="btn sm secondary" onclick="wxAddEmptyLine(${t.id})">＋ 新增一行</button>
          <div class="grow"></div>
          ${t.status === "ignored"
            ? `<button class="btn sm secondary" onclick="wxReopenTodo(${t.id})">恢复为待处理</button>`
            : `<button class="btn sm ghost" onclick="wxIgnoreTodo(${t.id})">忽略这条</button>`}
          <button class="btn green" onclick="wxConfirmTodo(${t.id})"><svg class="ic"><use href="#i-check"/></svg> 确认入库到所选分仓</button>
        `}
      </div>
    </div>
  `;
}

async function wxAddEmptyLine(todoId) {
  const t = WX_TODOS.find((x) => x.id === todoId);
  if (!t) return;
  const prods = await wxEnsureProducts(t.warehouse_key);
  const tbody = $("wxLinesBody");
  if (!tbody) return;
  const opts = [`<option value="0" selected>🆕 新建商品（按右侧名称）</option>`]
    .concat(prods.map((p) => `<option value="${p.id}">${esc(p.name)}（${esc(p.base_unit || "个")}）</option>`))
    .join("");
  const tr = document.createElement("tr");
  tr.className = "wx-line-row";
  tr.innerHTML = `
    <td><select class="wx-ln-pid" style="min-width:160px;">${opts}</select></td>
    <td><input class="wx-ln-name" value="" placeholder="商品名称" style="width:140px;" /></td>
    <td><select class="wx-ln-cat" style="width:90px;"><option value="包材" selected>包材</option><option value="库存商品">库存商品</option><option value="订单商品">订单商品</option><option value="人工">人工</option></select></td>
    <td><input type="number" step="any" class="wx-ln-qty" value="1" style="width:86px;" /></td>
    <td><input class="wx-ln-unit" value="个" style="width:62px;" /></td>
    <td><input type="number" step="any" class="wx-ln-price" value="0" style="width:86px;" /></td>
    <td><input type="date" class="wx-ln-date" value="${esc($("wxDate")?.value || "")}" style="width:130px;" /></td>
    <td><button class="btn sm ghost" onclick="this.closest('tr').remove()">✕</button></td>`;
  tbody.appendChild(tr);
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
