/* =============== 库存 =============== */
let STOCK_OVERVIEW = [];
async function loadStock() {
  const [products, overview] = await Promise.all([api("/api/products"), api("/api/stock-overview")]);
  PRODUCTS = products;
  STOCK_OVERVIEW = overview;
  renderStock(overview);
}
function renderStock(overview) {
  if (!overview) overview = STOCK_OVERVIEW;
  if (!overview) return;
  // 分类筛选下拉
  const catSel = $("stockCategory");
  if (catSel && catSel.options.length <= 1) {
    const cats = [...new Set(overview.map((p) => p.category).filter(Boolean))];
    cats.sort();
    catSel.insertAdjacentHTML("beforeend", cats.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join(""));
  }
  const kws = splitSearchKeywords($("stockSearch")?.value);
  const cat = catSel ? catSel.value : "";
  let rows = overview.filter((p) =>
    searchHit(`${p.name || ""} ${p.category || ""}`, kws, p.category) &&
    (!cat || p.category === cat)
  );
  const t = $("stockTable");
  rows = applyTableSort(t, rows);
  if (!rows.length) {
    t.innerHTML = `<tr><td colspan="7" class="empty">暂无数据，请先到「商品管理」添加商品</td></tr>`;
    t._rows = rows;
    t._render = () => renderStock(overview);
    return;
  }
  const curCostCell = (p) => {
    const du = defaultUnit(p);
    const f = unitFactor(p, du);
    const cur = p.current_cost != null ? Number(p.current_cost) : Number(p.avg_cost || 0);
    const text = `${fmtMoney(cur * f)}/${du}`;
    const src = p.current_cost_source || "";
    let tip = "目前系统正生效采用中的成本";
    if (src === "fifo") {
      const rem = fmtNum((Number(p.fifo_batch_qty) || 0) / f);
      tip = `当前正消耗的 FIFO 最早批次到岸价（本批剩余 ${rem} ${du}，共 ${p.fifo_batch_count || 1} 个未售完批次）`;
    } else if (src === "latest") {
      tip = "当前无正库存，出库暂按最近一次入库到岸价估算（后续补货将按实际进价回溯重算）";
    } else if (src === "ref") {
      tip = "尚无入库批次记录，当前按商品资料中的「参考成本」兜底";
    }
    return `<td class="num mono" title="${esc(tip)}">${text}</td>`;
  };
  t.innerHTML = `<thead><tr>
    <th data-key="name">商品${sortArrow("stockTable", "name")}</th>
    <th data-key="category">分类${sortArrow("stockTable", "category")}</th>
    <th data-key="stock" class="num">当前库存${sortArrow("stockTable", "stock")}</th>
    <th data-key="avg_cost" class="num">平均成本${sortArrow("stockTable", "avg_cost")}</th>
    <th data-key="current_cost" class="num" title="目前系统正生效采用中的 FIFO 成本（有库存取最早未售完批次到岸价，无/负库存取最近入库暂估价）">最近成本${sortArrow("stockTable", "current_cost")}</th>
    <th data-key="stock_value" class="num">库存价值${sortArrow("stockTable", "stock_value")}</th>
    <th>操作</th></tr></thead><tbody>` +
    rows.map((p) => {
      const low = p.stock <= 0 ? '<span class="badge out">缺货</span>' : "";
      return `<tr>
        <td><b>${esc(p.name)}</b> ${low}</td>
        <td>${esc(p.category) ? `<span class="badge adjust">${esc(p.category)}</span>` : "—"}</td>
        <td class="num mono">${fmtStock(p)}</td>
        <td class="num mono">${fmtCost(p)}</td>
        ${curCostCell(p)}
        <td class="num mono">${fmtMoney(p.stock_value)}</td>
        <td class="line-actions">
          <button class="btn sm secondary" onclick="viewProductMv(${p.id})">流水</button>
          <button class="btn sm" onclick="openAdjust(${p.id})">调整</button>
          <button class="btn sm secondary" onclick="openProductModal(${p.id})">编辑</button>
        </td></tr>`;
    }).join("") + `</tbody>`;
  t._rows = rows;
  t._render = () => renderStock(overview);
  $("statTypes").textContent = overview.length;
  const totalValue = overview.reduce((s, p) => s + p.stock_value, 0);
  $("statStockValue").textContent = fmtMoney(totalValue);
  $("statStockSub").textContent = `${fmtNum(totalValue)} 元库存成本`;
  $("statLow").textContent = overview.filter((p) => p.stock <= 0).length;
}

function openAdjust(pid = 0) {
  const opts = PRODUCTS.filter((p) => p.is_active && p.product_type === "stock" && !["人工", "快递"].includes(p.category))
    .map((p) => `<option value="${p.id}" ${p.id === pid ? "selected" : ""}>${esc(p.name)}</option>`).join("");
  openModal(`
    <h3>盘点调整（相对增减） <button class="close" onclick="closeModal()">✕</button></h3>
    <div class="form-grid">
      <div class="field" style="grid-column:1/-1;"><label>商品 *</label><select id="adjProduct" onchange="adjPreview()">${opts}</select></div>
      <div class="field" style="grid-column:1/-1;"><span class="muted">当前库存：<b id="adjNow">—</b></span>　→　<span class="muted">调整后：<b id="adjAfter" style="color:var(--primary)">—</b></span></div>
      <div class="field" style="grid-column:1/-1;"><label>调整数量 *（相对当前库存，必带 +/-）</label><input id="adjQty" oninput="adjPreview()" placeholder="如 +100 增加 / -100 减少；留空则不调整" style="width:100%;" /></div>
      <div class="field" style="grid-column:1/-1;">
        <label>调整性质（决定是否进入月度管理利润表）</label>
        <select id="adjReason" onchange="this.dataset.userTouched='1';adjPreview()">
          <option value="real_loss">真实损耗 / 腐烂报废 / 次品转出（盘亏计入月度损耗结转）</option>
          <option value="book_correction">账务纠错 / 漏入库 / 期初校正（仅改库存，永不进利润表）</option>
        </select>
        <div id="adjReasonHint" class="muted" style="font-size:12px;margin-top:4px;"></div>
      </div>
      <div class="field"><label>平均成本（相对现均价，必带 +/-）</label><input id="adjAvgCost" oninput="adjPreview()" placeholder="如 +2 / -1；留空则不调整" /></div>
      <div class="field"><label>成本单价（相对现参考成本，必带 +/-）</label><input id="adjUnitCost" oninput="adjPreview()" placeholder="如 +2 / -1；留空则不调整" /></div>
      <div class="field"><label>日期</label><input id="adjDate" type="date" value="${today()}" /></div>
      <div class="field"><label>操作员</label><input id="adjOperator" value="${esc(operatorName())}" readonly title="默认当前登录账号，不可修改" /></div>
    </div>
    <div class="field" style="grid-column:1/-1;"><span class="muted">当前均价：<b id="adjNowAvg" style="color:var(--danger)">—</b></span>　→　<span class="muted">均价调整后：<b id="adjAfterAvg" style="color:var(--primary)">—</b></span></div>
    <div class="field" style="grid-column:1/-1;"><span class="muted">当前成本单价：<b id="adjNowUc" style="color:var(--danger)">—</b></span>　→　<span class="muted">成本单价调整后：<b id="adjAfterUc" style="color:var(--primary)">—</b></span></div>
    <div class="field" style="margin-top:10px;"><label>原因 / 备注（可贴盘点照片）</label>
      <textarea id="adjRemark" rows="1" placeholder="如：盘点差异/损耗；可直接 Ctrl+V 粘贴图片" onpaste="pasteRemarkFiles('adjRemark', event)"></textarea>
      <div class="attach-bar">
        <button type="button" class="btn sm secondary" onclick="$('adjRemarkFile').click()"><svg class="ic"><use href="#i-paperclip"/></svg> 图片 / 附件</button>
        <span class="attach-tip">支持图片、PDF、Excel 等（≤20MB），可直接 Ctrl+V 粘贴</span>
        <input type="file" id="adjRemarkFile" multiple style="display:none;" onchange="uploadRemarkFiles('adjRemark', this)" />
      </div>
      <div class="attach-list" id="adjRemarkFiles"></div>
    </div>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn" onclick="submitAdjust()">确认调整</button>
    </div>`);
  clearRemarkField("adjRemark");   // 每次打开都清空上一次的附件
  adjPreview();
}
function adjPreview() {
  const p = PRODUCTS.find((x) => x.id === +$("adjProduct").value);
  const el = (id) => $(id);
  const nowEl = el("adjNow"), afterEl = el("adjAfter");
  const nowAvg = el("adjNowAvg"), afterAvg = el("adjAfterAvg");
  const nowUc = el("adjNowUc"), afterUc = el("adjAfterUc");
  if (!p) { [nowEl, afterEl, nowAvg, afterAvg, nowUc, afterUc].forEach((e) => e && (e.textContent = "—")); return; }
  const unit = p.default_unit || p.base_unit;
  const f = (p.conversions || {})[unit] || 1;
  const now = p.stock / f;
  nowEl.textContent = `${fmtNum(now)} ${unit}`;
  const raw = ($("adjQty")?.value || "").trim();
  const rSel = $("adjReason"), rHint = $("adjReasonHint");
  if (!raw) afterEl.textContent = `${fmtNum(now)} ${unit}（不调整）`;
  else if (!/^[+-]\d+(\.\d+)?$/.test(raw)) afterEl.textContent = "⚠ 需以 + 或 - 开头，如 +100 / -100";
  else {
    const dv = parseFloat(raw);
    afterEl.textContent = `${fmtNum(now + dv)} ${unit}`;
    if (rSel && !rSel.dataset.userTouched) {
      rSel.value = dv > 0 ? "book_correction" : "real_loss";
    }
    if (rHint) {
      if (dv > 0) rHint.innerHTML = `<span style="color:#b45309;">提示：盘盈多为漏录采购入库，建议优先补录采购入库单；默认归入「账务纠错」不计入利润。</span>`;
      else rHint.innerHTML = rSel && rSel.value === "book_correction"
        ? `仅修正账面库存，不计入月度管理利润表。`
        : `将作为真实库存损耗，可在月底与「残次品变现收入」自动对冲。`;
    }
  }

  const avg = (p.avg_cost || 0) * f;
  nowAvg.textContent = avg > 0 ? `${fmtMoney(avg)}/${unit}` : "—（无均价）";
  const araw = ($("adjAvgCost")?.value || "").trim();
  if (!araw) afterAvg.textContent = "不调整";
  else if (!/^[+-]\d+(\.\d+)?$/.test(araw)) afterAvg.textContent = "⚠ 需以 + 或 - 开头，如 +2 / -1";
  else afterAvg.textContent = `${fmtMoney(Math.max(avg + parseFloat(araw), 0))}/${unit}`;

  const uc = (p.unit_cost || 0) * f;
  nowUc.textContent = uc > 0 ? `${fmtMoney(uc)}/${unit}` : "—（无成本单价）";
  const uraw = ($("adjUnitCost")?.value || "").trim();
  if (!uraw) afterUc.textContent = "不调整";
  else if (!/^[+-]\d+(\.\d+)?$/.test(uraw)) afterUc.textContent = "⚠ 需以 + 或 - 开头，如 +2 / -1";
  else afterUc.textContent = `${fmtMoney(Math.max(uc + parseFloat(uraw), 0))}/${unit}`;
}
let ADJ_SUBMITTING = false;   // 防连点：配合 ActionGuard 双重保护
async function submitAdjust() {
  return ActionGuard.run("submitAdjust", async () => {
    const get = (id) => ($(id)?.value || "").trim();
    const raw = get("adjQty"), araw = get("adjAvgCost"), uraw = get("adjUnitCost");
    if (raw && !/^[+-]\d+(\.\d+)?$/.test(raw)) { toast("调整数量必须以 + 或 - 开头（如 +100 增加 / -100 减少），留空则不调整"); return; }
    if (araw && !/^[+-]\d+(\.\d+)?$/.test(araw)) { toast("平均成本必须以 + 或 - 开头（如 +2 调高 / -1 调低），留空则不调整"); return; }
    if (uraw && !/^[+-]\d+(\.\d+)?$/.test(uraw)) { toast("成本单价必须以 + 或 - 开头（如 +2 调高 / -1 调低），留空则不调整"); return; }
    const p = PRODUCTS.find((x) => x.id === +$("adjProduct").value);
    if (!p) { toast("请选择商品"); return; }
    const body = {
      product_id: p.id,
      quantity: raw,
      unit: p.default_unit || p.base_unit,
      avg_cost_adj: araw,
      unit_cost_adj: uraw,
      adjust_reason: ($("adjReason") && $("adjReason").value) || "",
      date: $("adjDate").value,
      operator: $("adjOperator").value,
      remark: remarkValue("adjRemark"),
    };
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `盘点调整：${p.name}`,
        summary: [raw ? `数量 ${raw}` : "", araw ? `均价 ${araw}` : "", uraw ? `成本 ${uraw}` : ""].filter(Boolean).join(" · ") || "盘点确认",
        method: "POST",
        path: "/api/adjust",
        body,
        dedupe_key: TaskQueue.contentDedupeKey("adjust", body),
        allow_recent_done_dedupe_sec: 5,
      });
      closeModal();
      toast(r.message || "已加入队列处理，可继续其他操作", 3600);
    } catch (e) { toast("操作失败：" + e.message); }
  }, { btn: document.querySelector('.modal-foot button[onclick="submitAdjust()"]'), loadingText: "入队中…" });
}

/* ---------- 盘点调整记录（查看谁盘点的，支持删除回退） ---------- */
/* 商品维度的「下拉选一个商品」已去掉（列表太长、选起来麻烦）：直接用关键词搜索过滤，
   商品名 / 备注 / 操作员 / 日期 都能匹配。 */
let ADJ_ROWS = [];   // 当前拉到的盘点记录（关键词筛选在本地做，不重新请求）
async function loadAdjustments() {
  const from = $("adjDateFrom")?.value || "", to = $("adjDateTo")?.value || "";
  ADJ_ROWS = await api(`/api/adjustments?date_from=${from}&date_to=${to}`);
  renderAdjustments();
}
/** 渲染盘点记录（带关键词筛选：商品名 / 备注 / 操作员 / 日期，纯前端过滤，不用再点查询） */
function renderAdjustments() {
  const t = $("adjRecordTable");
  if (!t) return;
  const kws = splitSearchKeywords($("adjSearch")?.value);
  let rows = ADJ_ROWS;
  if (kws.length) {
    rows = rows.filter((r) =>
      searchHit([r.product_name, r.remark, r.operator, r.date, r.created_at].join(" "), kws, prodCatsOf(r.product_id, r.product_name)));
  }
  rows = applyTableSort(t, rows);
  if (!rows.length) {
    t.innerHTML = `<tr><td colspan="8" class="empty">${ADJ_ROWS.length ? "没有符合筛选条件的盘点记录（清空关键词试试）" : "暂无盘点调整记录"}</td></tr>`;
    t._render = renderAdjustments;
    t._rows = rows;
    return;
  }
  t.innerHTML = `<thead><tr>
    <th data-key="date">日期${sortArrow("adjRecordTable", "date")}</th>
    <th data-key="product_name">商品${sortArrow("adjRecordTable", "product_name")}</th>
    <th data-key="adjust_reason">调整性质${sortArrow("adjRecordTable", "adjust_reason")}</th>
    <th data-key="quantity" class="num">库存变动${sortArrow("adjRecordTable", "quantity")}</th>
    <th data-key="avg_cost_delta" class="num">均价调整${sortArrow("adjRecordTable", "avg_cost_delta")}</th>
    <th data-key="unit_cost_delta" class="num">成本单价${sortArrow("adjRecordTable", "unit_cost_delta")}</th>
    <th data-key="operator">操作员${sortArrow("adjRecordTable", "operator")}</th>
    <th>备注</th>
    <th>操作</th></tr></thead><tbody>` +
    rows.map((r) => {
      const deltaHtml = (v, unit) => v ? (v > 0 ? "+" : "") + fmtNum(v) + "元/" + esc(unit) : "—";
      const rBadge = (() => {
        const k = r.adjust_reason || "";
        if (k === "real_loss") return `<span class="badge out">真实损耗</span>`;
        if (k === "book_correction") return `<span class="badge adjust">账务纠错</span>`;
        if (k === "fresh_daily") return `<span class="badge income">鲜货日清</span>`;
        return `<span class="muted" style="font-size:12px;">历史未分类</span>`;
      })();
      return `<tr>
        <td class="mono">${esc(r.date)}<div class="muted" style="font-size:11px">${esc(r.created_at)}</div></td>
        <td><b>${esc(r.product_name)}</b></td>
        <td>${rBadge}</td>
        <td class="num">${r.quantity ? (r.quantity > 0 ? "+" : "") + fmtNum(r.quantity) + " " + esc(r.unit) : "—"}</td>
        <td class="num mono" style="color:${r.avg_cost_delta ? (r.avg_cost_delta > 0 ? "var(--green)" : "var(--red)") : ""}">${deltaHtml(r.avg_cost_delta, r.unit)}</td>
        <td class="num mono" style="color:${r.unit_cost_delta ? (r.unit_cost_delta > 0 ? "var(--green)" : "var(--red)") : ""}">${deltaHtml(r.unit_cost_delta, r.unit)}</td>
        <td>${esc(r.operator) || "—"}</td>
        <td class="muted">${renderRemarkHtml(r.remark)}</td>
        <td class="line-actions"><button class="btn sm danger" onclick="deleteAdjustment(${r.id})">删除回退</button></td>
      </tr>`;
    }).join("") + `</tbody>`;
  t._rows = rows;
  t._render = renderAdjustments;
}
async function deleteAdjustment(gid) {
  if (!(await uiConfirm("确认删除该盘点调整记录？将回退其对库存、平均成本与成本单价的影响。"))) return;
  return ActionGuard.run(`delAdj:${gid}`, async () => {
    try {
      await api(`/api/adjustments/${gid}`, "DELETE");
      toast("已删除并回退调整");
      loadAdjustments();
      loadStock();
    } catch (e) { toast("删除失败：" + e.message); }
  });
}

function viewProductMv(pid) {
  goPage("stock");
  const sel = $("mvProduct");
  sel.value = String(pid);
  // 触发 change 同步「可搜索下拉」的显示文本（否则仍显示旧商品/全部商品）
  sel.dispatchEvent(new Event("change", { bubbles: true }));
  // 默认查看该商品最近一个月的流水
  $("mvDateFrom").value = daysAgo(29);
  $("mvDateTo").value = today();
  const segBtn = document.querySelector('#stockSeg .seg-item[data-panel="stock-movements"]');
  if (segBtn) switchSeg("stockSeg", segBtn);
}

/* =============== 工作台 =============== */
async function loadDashboard() {
  refreshPayBadge();   // 侧边栏「待付款账单」角标
  try {
    const d = await api("/api/dashboard");
    const now = new Date();
    const week = ["日", "一", "二", "三", "四", "五", "六"][now.getDay()];
    $("dashGreeting").textContent = `你好，${d.user_name} 👋`;
    $("dashDate").textContent = `${d.today} 星期${week} · 欢迎回来`;
    // 京东账单每天 19:00 才出，白天看「今日」几乎恒为 0：工作台默认展示昨天
    const t = d.yesterday_summary || d.today_summary, m = d.month_summary;
    $("dashStats").innerHTML = `
      <div class="stat accent" title="京东账单每天 19:00 后出，工作台默认看昨天"><div class="label">昨日收入</div><div class="value">${fmtMoney(t.revenue)}</div><div class="sub">${t.orders} 单</div></div>
      <div class="stat success"><div class="label">本月毛利</div><div class="value">${fmtMoney(m.gross)}</div><div class="sub">本月净利 ${fmtMoney(m.net)}</div></div>
      <div class="stat red"><div class="label">本月其他收支</div><div class="value">${fmtMoney(m.other_expense || 0)}</div><div class="sub">昨日 ${fmtMoney(t.other_expense || 0)} · 已计入净利</div></div>
      <div class="stat"><div class="label">本月收入</div><div class="value">${fmtMoney(m.revenue)}</div><div class="sub">${m.orders} 单</div></div>
      <div class="stat accent"><div class="label">当前库存总值</div><div class="value">${fmtMoney(d.stock_value)}</div><div class="sub">${d.product_count} 种商品</div></div>
      <div class="stat ${d.low_stock.length ? "danger" : "success"}"><div class="label">缺货商品</div><div class="value">${d.low_stock.length}</div><div class="sub">${d.low_stock.length ? "需要及时补货" : "库存充足"}</div></div>`;

    const low = d.low_stock || [];
    $("dashLow").innerHTML = low.length
      ? low.slice(0, 8).map((p) => `
        <div class="activity-item">
          <div class="activity-ico" style="background:var(--red-light);">缺</div>
          <div class="activity-body">
            <div class="activity-title">${esc(p.name)}</div>
            <div class="activity-sub">当前库存 ${fmtStock(p)}</div>
          </div>
          <button class="btn sm danger" onclick="goPage('inbound')">补货</button>
        </div>`).join("") +
        (low.length > 8 ? `<div class="empty-tip">… 还有 ${low.length - 8} 种缺货</div>` : "")
      : `<div class="empty-tip">🎉 暂无缺货商品，库存状态良好</div>`;

    const acts = [];
    (d.recent_outbounds || []).forEach((o) => acts.push({
      ico: '<svg class="ic"><use href="#i-out"/></svg>', cls: "out", title: `出库 ${o.code}`,
      sub: `${o.customer || "散客"} · ${o.date}${o.operator ? " · " + o.operator : ""}`,
      amt: fmtMoney(o.amount), color: "var(--primary)",
    }));
    (d.recent_inbounds || []).forEach((i) => acts.push({
      ico: '<svg class="ic"><use href="#i-in"/></svg>', cls: "in", title: `入库 ${i.code}`,
      sub: `${i.product_name} × ${fmtNum(i.quantity)}${i.unit} · ${i.date}`,
      amt: fmtMoney(i.amount), color: "var(--green)",
    }));
    $("dashActivity").innerHTML = acts.length
      ? acts.slice(0, 8).map((a) => `
        <div class="activity-item">
          <div class="activity-ico ${a.cls}">${a.ico}</div>
          <div class="activity-body"><div class="activity-title">${a.title}</div><div class="activity-sub">${a.sub}</div></div>
          <div class="activity-amt" style="color:${a.color}">${a.amt}</div>
        </div>`).join("")
      : `<div class="empty-tip">还没有出入库记录，点击右上角开始记账吧</div>`;
  } catch (e) { /* 忽略 */ }
}

/* =============== AI 智能录入 =============== */
let AI_CTRL = null;   // 当前识别任务的 AbortController（后台挂起，可取消）
let AI_TIMER = null;  // 用时刷新定时器
let AI_START = 0;
let AI_THINK_TEXT = "";    // 累计的「思考过程」原文（确认框里可展开回看）
let AI_ANSWER_TEXT = "";   // 累计的模型正式输出（中文「思路」+ JSON）
const AI_THINK_MAX = 20000; // 面板最多保留的字符数（票据识别的思考常有 1.5 万字），超出只留尾部
let AI_THINK_OPEN = false;  // 原始思考（该模型只能用英文）默认收起，点「展开英文思考」才看
function aiShowThinking() {
  AI_THINK_TEXT = "";
  AI_ANSWER_TEXT = "";
  AI_THINK_OPEN = false;
  $("aiThinking").classList.remove("done");
  $("aiThinking").style.display = "";
  $("aiThinkWrap").style.display = "";
  $("aiThinkBody").textContent = "";
  $("aiThinkBody").style.display = "none";   // 英文原始思考默认收起
  $("aiAnswerBody").textContent = "";
  $("aiAnswerBody").style.display = "none";
  $("aiAnswerHead").style.display = "none";
  $("aiThinkStage").textContent = "已开始识别…";
  $("aiThinkTitle").textContent = "AI 思考中";
  $("aiThinkToggle").style.display = "none";
  $("aiThinkToggle").textContent = "展开英文思考";
  $("aiCancelBtn").style.display = "";
  AI_START = Date.now();
  clearInterval(AI_TIMER);
  AI_TIMER = setInterval(() => {
    $("aiThinkTime").textContent = `${((Date.now() - AI_START) / 1000).toFixed(0)}s`;
  }, 500);
}
// 识别结束：不直接隐藏，保留「思考过程」供查看；标题转完成态、隐藏取消、给出收起按钮
function aiFinishThinking(title) {
  clearInterval(AI_TIMER);
  AI_TIMER = null;
  $("aiThinking").classList.add("done");
  $("aiThinkTitle").textContent = title || "AI 思考过程";
  $("aiThinkToggle").style.display = "";
  $("aiCancelBtn").style.display = "none";
}
function aiHideThinking() {   // 彻底隐藏（用户主动取消时）
  clearInterval(AI_TIMER);
  AI_TIMER = null;
  $("aiThinking").style.display = "none";
}
function aiToggleThink() {
  AI_THINK_OPEN = !AI_THINK_OPEN;
  $("aiThinkBody").style.display = AI_THINK_OPEN ? "" : "none";
  $("aiThinkToggle").textContent = AI_THINK_OPEN ? "收起英文思考" : "展开英文思考";
}
function aiSetStage(s) {
  if (s) $("aiThinkStage").textContent = s;
}
function _aiFill(el, text) {
  el.textContent = text.length > AI_THINK_MAX ? "…（前面内容略）\n" + text.slice(-AI_THINK_MAX) : text;
  el.scrollTop = el.scrollHeight;
}
function aiAppendThink(s) {           // 模型原始思考（该模型 reasoning 通道只能用英文）
  if (!s) return;
  AI_THINK_TEXT += s;
  _aiFill($("aiThinkBody"), AI_THINK_TEXT);
  $("aiThinkToggle").style.display = "";
  if (!AI_THINK_OPEN) {
    // 收起状态：用阶段行报告进度，避免看起来"一片空白"
    aiSetStage(`模型正在思考…（已 ${AI_THINK_TEXT.length} 字；原始思考为英文，中文思路稍后在下方输出）`);
  }
}
function aiAppendAnswer(s) {          // 模型正式输出：中文「思路」+ JSON
  if (!s) return;
  if (!AI_ANSWER_TEXT) aiSetStage("正在输出中文思路与识别结果…");
  AI_ANSWER_TEXT += s;
  $("aiAnswerHead").style.display = "";
  $("aiAnswerBody").style.display = "";
  _aiFill($("aiAnswerBody"), AI_ANSWER_TEXT);
}
function aiCancel() {
  if (AI_QUEUE_CTRL) AI_QUEUE_CTRL.abort();   // 队列里正在跑的那条（识别中的取消按钮）
  if (AI_CTRL) AI_CTRL.abort();
  aiHideThinking();
  aiResetBtn();          // 取消后按钮恢复可用
  toast("已取消识别");
}
function aiResetBtn() {
  AI_CTRL = null;
  $("aiBtn").disabled = false;
  $("aiBtn").innerHTML = '<svg class="ic"><use href="#i-ai"/></svg> 识别并录入';
}
/**
 * 读取识别接口的 SSE 流。
 * sink 可注入：默认把思考/结果写进工作台的「AI 思考」面板；队列识别时会传入自己的 sink，
 * 把内容同时写到任务对象（待办页展示）而不打开确认框。
 */
async function aiCollectStream(res, sink) {
  const out = sink || {
    think: (s) => aiAppendThink(s),
    answer: (s) => aiAppendAnswer(s),
    stage: (s) => aiSetStage(s),
  };
  if (res.status === 401) { showLogin(); throw new Error("请先登录"); }
  if (!res.ok) {
    let msg = "识别失败";
    try { const j = await res.json(); msg = j.detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buf = "", result = null;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    const parts = buf.split("\n\n");
    buf = parts.pop();
    for (const part of parts) {
      const line = part.trim();
      if (!line.startsWith("data:")) continue;
      const data = line.slice(5).trim();
      if (!data) continue;
      let obj;
      try { obj = JSON.parse(data); } catch (e) { continue; }
      if (obj.think) {
        out.think(obj.think);              // 模型的思考过程，实时逐字展示
      } else if (obj.stage) {
        out.stage(obj.stage);              // 当前阶段提示
      } else if (obj.delta) {
        out.answer(obj.delta);             // 模型正式输出（中文思路 + JSON）
      } else if (obj.memory) {
        // 后端把这次说的「X就是Y / 一件X=13公斤」这类规则自动记下了：提示一下并刷新记忆列表
        if (obj.memory.added || obj.memory.reactivated) {
          toast(`🧠 已记住：${obj.memory.text}`);
          if (typeof loadAiMemories === "function") loadAiMemories(true);
        }
      } else if (obj.image_url) {
        // 后端一开始就把「已存下的票据地址」回执过来：识别中途失败/重试时靠它取回原图
        if (out.image_url) out.image_url(obj.image_url);
      } else if (obj.result) {
        if (!result || obj.source === "quick") result = obj.result;
      } else if (obj.error) {
        throw new Error(obj.error);
      }
    }
  }
  if (!result) throw new Error("识别未返回结果");
  return result;
}
/* ---------- AI 记忆：补充说明里说过的别名 / 装箱换算，自动记住并在之后的识别里带上 ---------- */
let AI_MEM = [];
async function loadAiMemories(silent) {
  const box = $("aiMemList");
  if (!box) return;
  try {
    AI_MEM = await api("/api/ai/memories");
    renderAiMemories();
  } catch (e) {
    if (!silent) toast("读取 AI 记忆失败：" + e.message);
    box.innerHTML = `<span class="muted">读取失败：${esc(e.message)}</span>`;
  }
}
function renderAiMemories() {
  const box = $("aiMemList");
  if (!box) return;
  const cnt = $("aiMemCount");
  if (cnt) cnt.textContent = AI_MEM.length ? `　共 ${AI_MEM.length} 条` : "";
  if (!AI_MEM.length) {
    box.innerHTML = `<span class="muted">还没有记忆。识别时在补充说明里写「京东8号就是8号纸箱」「一件清芹就是13公斤」这类规则，会自动记下来（普通业务描述不会记）。</span>`;
    return;
  }
  box.innerHTML = AI_MEM.map((m) => `<div class="ai-mem-item">
      <span class="ai-mem-text">${esc(m.text)}</span>
      <span class="muted ai-mem-meta">${m.source === "manual" ? "手动添加" : (m.source === "hint" ? "追问时记下" : "识别时自动记")}${m.created_at ? " · " + esc(m.created_at) : ""}</span>
      <button class="btn secondary ai-mem-x" title="删除这条记忆（历史单据不受影响）" onclick="aiMemDel(${m.id})">✕</button>
    </div>`).join("");
}
async function aiMemAdd() {
  const el = $("aiMemText");
  const t = ((el && el.value) || "").trim();
  if (!t) { toast("先写一条要记住的规则，如「清芹就是水果西芹」"); return; }
  return ActionGuard.run("aiMemAdd", async () => {
    try {
      await api("/api/ai/memories", "POST", { text: t });
      if (el) el.value = "";
      toast("🧠 已记住，之后每次识别都会带上");
      await loadAiMemories(true);
    } catch (e) { toast("保存失败：" + e.message); }
  });
}
async function aiMemDel(id) {
  if (!(await uiConfirm("删除这条记忆？删除后 AI 不再按它识别（历史单据不受影响）"))) return;
  return ActionGuard.run(`aiMemDel:${id}`, async () => {
    try {
      await api(`/api/ai/memories/${id}`, "DELETE");
      await loadAiMemories(true);
      toast("已删除这条记忆");
    } catch (e) { toast("删除失败：" + e.message); }
  });
}
/* 注：原来「识别完立刻弹确认框」的 aiParse / aiRecognizeOne 已由队列识别取代
   （见下方「AI 识别队列 · 待办处理」：入队 → 后台识别 → /eva 审核提交）。 */
function aiPickImage() { $("aiImgFile").click(); }
function aiCaptureImage() { $("aiCamFile").click(); }

/* ---------- 待识别图片：粘贴/选图后先预览，回车或点「识别并录入」才开始识别 ---------- */
let AI_PENDING = [];         // [{ file, url }]
let AI_PENDING_LABEL = "";   // 来源标签：粘贴 / 相册 / 拍照
function aiAddPending(files, label) {
  const list = Array.from(files || []).filter((f) => f && /^image\//.test(f.type || ""));
  if (!list.length) return;
  AI_PENDING_LABEL = label || "";
  list.forEach((f) => AI_PENDING.push({ file: f, url: URL.createObjectURL(f) }));
  aiRenderPending();
  toast(`已添加 ${list.length} 张图片，按回车或点「识别并录入」开始识别`);
}
function aiRemovePending(i) {
  const it = AI_PENDING.splice(i, 1)[0];
  if (it && it.url) URL.revokeObjectURL(it.url);
  aiRenderPending();
}
function aiClearPending() {
  AI_PENDING.forEach((it) => { if (it && it.url) URL.revokeObjectURL(it.url); });
  AI_PENDING = [];
  aiRenderPending();
}
function aiRenderPending() {
  const box = $("aiPending");
  if (!box) return;
  if (!AI_PENDING.length) { box.style.display = "none"; box.innerHTML = ""; return; }
  const withText = !!$("aiText").value.trim();
  box.style.display = "";
  box.innerHTML =
    `<div class="ai-pending-head">🖼 待识别图片 ${AI_PENDING.length} 张` +
    `<span class="muted">按回车或点「识别并录入」开始识别${withText ? "（输入框文字会作为补充说明一起发给 AI）" : ""}</span></div>` +
    `<div class="ai-pending-list">` + AI_PENDING.map((it, i) =>
      `<div class="ai-pending-item">` +
        `<img src="${it.url}" alt="待识别图片" title="点击放大" onclick="openAttachmentPreview('${it.url}','待识别图片')" />` +
        `<button type="button" class="ai-pending-x" title="移除这张" onclick="aiRemovePending(${i})">✕</button>` +
      `</div>`).join("") +
    `</div>`;
}
function aiParseImage(src) {
  const inp = src === "cam" ? $("aiCamFile") : $("aiImgFile");
  const files = Array.from(inp.files || []);
  inp.value = "";
  if (!files.length) return;
  aiAddPending(files, src === "cam" ? "拍照" : "相册");
}
// 回车 /「识别并录入」：把当前输入加入队列，AI 后台识别；识别完到「待办处理」批量审核提交
function aiRun() {
  const text = $("aiText").value.trim();
  if (AI_PENDING.length) {
    const files = AI_PENDING.map((it) => it.file);
    const label = AI_PENDING_LABEL || "已选";
    files.forEach((f) => aiQueueAdd({ kind: "image", text, image_name: f.name, source: label, file: f }));
    aiClearPending();
    $("aiText").value = "";     // 补充说明已随任务带走，清空方便继续录入
    toast(`已加入队列 ${files.length} 张图片，AI 后台识别中（可继续录入）`);
    return;
  }
  if (!text) { toast("请输入入库/出库描述，或先粘贴/选择票据图片"); return; }
  aiQueueAdd({ kind: "text", text, source: "文字" });
  $("aiText").value = "";
  toast("已加入队列，AI 后台识别中（可继续录入）");
}
// Ctrl+V 粘贴图片：只加入「待识别」预览，按回车或点「识别并录入」加入队列（不再粘贴即识别）
document.addEventListener("paste", (e) => {
  // 粘贴目标若是「备注/附件」输入框：交给其自身 onpaste 走附件上传，不加入 AI 待识别
  const _pt = e.target;
  if (_pt && _pt.closest && _pt.closest("textarea[onpaste]")) return;
  const files = Array.from((e.clipboardData || {}).items || [])
    .filter((it) => it.type.startsWith("image/"))
    .map((it) => it.getAsFile())
    .filter(Boolean);
  if (!files.length) return;
  // 只在「工作台」页（AI 录入卡片可见）接管，避免在别的页面误触发、顶掉正在填的表单
  const box = $("aiText");
  if (!box || !box.offsetParent) { toast("图片已忽略：请到「工作台 → AI 智能录入」粘贴票据"); return; }
  e.preventDefault();
  aiAddPending(files, "粘贴");
});
const AI_CAT_ORDER = [["stock", "库存商品"], ["order", "订单商品"], ["pack", "包材"], ["labor", "人工"]];
function aiCatOptions(selectedCat) {
  return AI_CAT_ORDER.map(([c, label]) =>
    `<option value="${c}" ${c === selectedCat ? "selected" : ""}>${label}</option>`
  ).join("");
}
// 按 AI 分类过滤商品（stock=库存商品，order=订单商品，pack=包材，labor=人工）
function aiProductsByCat(cat) {
  return (PRODUCTS || []).filter((p) => p.is_active).filter((p) => {
    const c = (p.category || "").trim();
    if (cat === "order") return p.product_type === "order";
    if (cat === "pack") return c === "包材" || c === "耗材" || c === "包装";
    if (cat === "labor") return c === "人工" || /打包$/.test(p.name);
    return p.product_type === "stock" && c !== "人工" && c !== "包材" && c !== "耗材" && c !== "包装";
  });
}
function aiProductOptions(selectedId, cat, prependHtml = "") {
  const catLabel = { stock: "库存", order: "订单", pack: "包材", labor: "人工" }[cat || "stock"] || "库存";
  const list = aiProductsByCat(cat || "stock").slice().sort((a, b) => a.name.localeCompare(b.name, "zh"));
  return prependHtml + list.map((p) =>
    `<option value="${p.id}" ${p.id === selectedId ? "selected" : ""}>〔${catLabel}〕${esc(p.name)}</option>`
  ).join("");
}
/** 出库行「没识别到商品」时的下拉：订单商品 + 库存大类一起列。
 *  用户常直接卖库存大类（如「天麻大果」按公斤），不必先切分类才能选到。 */
function aiProductOptionsWide(selectedId, prependHtml = "") {
  const list = [...aiProductsByCat("order"), ...aiProductsByCat("stock")]
    .sort((a, b) => a.name.localeCompare(b.name, "zh"));
  return prependHtml + list.map((p) =>
    `<option value="${p.id}" ${p.id === selectedId ? "selected" : ""}>〔${p.product_type === "order" ? "订单" : "库存"}〕${esc(p.name)}</option>`
  ).join("");
}
function aiLineEl(i) { return document.querySelector(`#aiLines [data-idx="${i}"]`); }
function aiLineEls() { return [...document.querySelectorAll("#aiLines [data-idx]")]; }
function aiPayStatusOf(ln) {
  if (ln && ["paid", "partial", "unpaid"].includes(ln.pay_status)) return ln.pay_status;
  return (ln && ln.paid === false) ? "unpaid" : "paid";
}
function aiCatChanged(i) {
  const tr = aiLineEl(i);
  if (!tr) return;
  const cat = tr.querySelector(".ai-cat").value;
  const sel = tr.querySelector(".ai-pid");
  const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  if (line) {
    line.category = cat;
    if (line.new_product) line.new_product.category = cat;
  }
  const cur = +sel.value || 0;
  // 当前选着相似候选且分类没换：保留候选列表不动
  if (line && line.ambiguous && line.candidates && line.candidates.length
      && line.candidates.some((c) => c.product_id === cur)) return;
  const canNew = !!(line && (line.new_product || line.ambiguous));
  const keepCur = !canNew && aiProductsByCat(cat).some((p) => p.id === cur);
  const newName = (line && (line.recognized_name || line.product_name)) || "";
  const head = canNew
    ? `<option value="0" ${keepCur || cur ? "" : "selected"}>🆕 新建：${esc(newName)}</option>`
    : (keepCur ? "" : `<option value="0" selected>— 请选择商品 —</option>`);
  sel.innerHTML = aiProductOptions(keepCur ? cur : 0, cat, head);
  aiProdChanged(i);   // 重建后同步「新建名字框」显隐与单位
}
// 价格徽标：标记该行单价是否为「按最近价自动填入」
function aiPriceBadge(tr, line) {
  const cell = tr.querySelector(".ai-price-cell");
  if (!cell) return;
  let badge = cell.querySelector(".ai-price-badge");
  const on = !!(line && line.price_defaulted);
  if (on && !badge) {
    badge = document.createElement("span");
    badge.className = "ai-price-badge";
    badge.setAttribute("style", "background:var(--amber-light);color:#8a6d00;margin-left:4px;");
    badge.textContent = "已按最近价";
    cell.appendChild(badge);
  } else if (!on && badge) {
    badge.remove();
  }
}
/**
 * 兜底补价：把「已命中已有商品、但单价为空」的行按该商品最近一次录入价填上。
 * 正常后端在识别时就会填（_normalize_line），这里覆盖漏填的情形：
 * 从待办页打开的历史结果、单位没能换算的行、以前存下的旧结果等。
 * 只填空行，票据/用户已填的价一律不动；待新增商品（pid=0）没有历史价，跳过。
 */
async function aiFillMissingPrices() {
  const rows = aiLineEls();
  for (const tr of rows) {
    const sel = tr.querySelector(".ai-pid");
    const priceEl = tr.querySelector(".ai-price");
    if (!sel || !priceEl) continue;
    const pid = +sel.value || 0;
    if (!pid) continue;
    const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[+tr.dataset.idx] : null;
    // 零数量费用入库单（仅记运费/装卸/手续费）不自动补单价
    if (line && line.fee_only) continue;
    const qtyEl0 = tr.querySelector(".ai-qty");
    if (qtyEl0 && (+qtyEl0.value || 0) === 0 && ((+(tr.querySelector(".ai-freight") || {}).value || 0) + (+(tr.querySelector(".ai-handling") || {}).value || 0) + (+(tr.querySelector(".ai-fee") || {}).value || 0)) > 0) continue;
    // 手动填的、票据带来的价不动；之前是「自动按最近价」填的，换入库/出库口径后允许刷新
    if (!(line && line.price_defaulted) && priceEl.value !== "" && +priceEl.value !== 0) continue;
    let price = 0;
    const opt = sel.options[sel.selectedIndex];
    if (opt && opt.dataset && opt.dataset.price) price = +opt.dataset.price || 0;
    if (!price) {
      try {
        const d = await api(`/api/ai/last-price?product_id=${pid}&op_type=${$("aiType").value}`);
        price = (d && d.price) || 0;
      } catch (e) { price = 0; }
    }
    if (price > 0) {
      priceEl.value = price;
      const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[+tr.dataset.idx] : null;
      if (line) { line.price_defaulted = true; line.unit_price = price; }
      aiPriceBadge(tr, line);
      if (tr.classList.contains("ai-in-card") || tr.classList.contains("ai-in-row")) aiInCalc(+tr.dataset.idx);
    }
  }
}
/* ---------- 盘点行：换商品后重算「当前库存 → 盘点后」与增减量 ----------
 * 后端只在识别时按「当时匹配到的商品」算过一遍；用户在确认框里手动换成别的商品后必须重算，
 * 否则会拿新商品的实盘数去减旧商品的库存（甚至是新建商品的 0），增减量就完全不对了
 * （例：识别成"小香菇"、实盘 135，当前库存算成 0 → +135；换回"香菇干货"应变成 135 − 420 = −285）。 */
function aiStockRefresh(i, opts) {
  const tr = aiLineEl(i);
  const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  const typeSel = $("aiType");
  if (!tr || !line || !typeSel || typeSel.value !== "stocktake") return;
  const countEl = tr.querySelector(".ai-count");   // 实盘数（界面上可改）
  const hidEl = tr.querySelector(".ai-qty");       // 增减量（提交用，隐藏）
  const sel = tr.querySelector(".ai-pid");
  const cell = tr.querySelector(".ai-stock-cell");
  const pid = sel ? (+sel.value || 0) : 0;
  const p = PRODUCTS.find((x) => x.id === pid) || null;
  const unit = (tr.querySelector(".ai-unit") || {}).value || line.stock_unit || "";
  // 商品库存以基础单位存，按当前行单位换算（如商品按公斤记录、行单位是斤 → 1公斤=2斤）
  const before = p ? +((Number(p.stock) || 0) / (unitFactor(p, unit) || 1)).toFixed(4) : 0;
  line.product_id = pid;
  line.stock_before = before;
  line.stock_unit = unit;
  // 实盘数：优先「识别/手填的实盘数」；用户说的是增减（stock_rel）时按当前库存折算成实盘数
  // （更早的结果没有 stock_counted，就用 quantity —— 盘点行它就是识别到的实盘数）
  let counted = line.stock_counted != null ? +line.stock_counted : null;
  if (counted == null && !line.stock_count_cleared) {
    if (line.stock_rel) counted = +(before + (+line.quantity || 0)).toFixed(4);
    else if (line.quantity != null) counted = +line.quantity;
  }
  // 用户正在输入时不要覆盖他敲进去的内容
  if (countEl && !(opts && opts.keepCount)) countEl.value = counted == null ? "" : fmtNum(counted);
  // 实盘数被清空 → 该行不调整（避免拿上一次的增减量提交出去）
  const adj = line.stock_count_cleared ? 0
    : (counted == null ? (+((hidEl || {}).value) || 0) : +(counted - before).toFixed(4));
  line.stock_adjust = adj;
  line.stock_after = +(before + adj).toFixed(4);
  line.hint = [
    line.stock_count_cleared
      ? `未填实盘数：该行不调整（当前库存保持 ${fmtNum(before)}${unit}）`
      : `当前库存 ${fmtNum(before)}${unit}，实盘 ${counted == null ? "—" : fmtNum(counted)}${unit}，调整 ${adj > 0 ? "+" : ""}${fmtNum(adj)}${unit} → 盘点后 ${fmtNum(line.stock_after)}${unit}`,
    line.unit_note || ""].filter(Boolean).join("；");
  if (cell) {
    cell.innerHTML = `当前 <b>${fmtNum(before)}</b> → 调整 <b>${adj > 0 ? "+" : ""}${fmtNum(adj)}</b> → 盘点后 <b>${fmtNum(line.stock_after)}</b> ${esc(unit)}`;
  }
  const hintEl = tr.querySelector(".ai-hint");
  if (hintEl) hintEl.textContent = line.hint;
  if (hidEl) hidEl.value = fmtNum(adj);
}
/* 盘点行：手改「实盘数」→ 立刻重算增减量，并刷新「当前 → 调整 → 盘点后」与说明
   （以前只有增减量输入框、且改了不刷新库存对比，看起来像被 AI 的结果定死了） */
function aiCountChanged(i) {
  const tr = aiLineEl(i);
  const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  const el = tr ? tr.querySelector(".ai-count") : null;
  if (!line || !el) return;
  const raw = (el.value || "").trim();
  const v = parseFloat(raw);
  line.stock_count_cleared = (raw === "" || isNaN(v));   // 清空 = 该行不调整
  line.stock_counted = line.stock_count_cleared ? null : v;
  line.stock_rel = false;   // 用户给了绝对实盘数，不再是「多了/少了」的相对量
  line.unit_note = "";      // 已手改，去掉上一次的换算提示
  aiStockRefresh(i, { keepCount: true });
}
/* 单位候选（datalist）：商品换算表里的单位 + 基础/默认单位 + 当前值（可下拉选，也可手填别的） */
function aiUnitSuggest(pid, curUnit) {
  const p = PRODUCTS.find((x) => x.id === (+pid || 0)) || null;
  const set = [];
  const push = (u) => { u = String(u || "").trim(); if (u && !set.includes(u)) set.push(u); };
  if (p) {
    Object.keys(p.conversions || {}).forEach(push);
    push(p.base_unit);
    push(p.default_unit);
  }
  push(curUnit);
  return set.map((u) => `<option value="${esc(u)}"></option>`).join("");
}
/* 手动改单位：能换算就按换算表同步换算数量（与单价，保持总金额不变）；
   无法换算的不同单位（如 公斤→个 / 张→包）立刻强提示，避免把 37公斤 直接当 37个 录进库。 */
function aiUnitChanged(i) {
  const tr = aiLineEl(i);
  const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  if (!tr || !line) return;
  const inp = tr.querySelector(".ai-unit");
  const unit = (inp ? inp.value : "").trim();
  const oldUnit = (line.stock_unit || line.unit || "").trim();
  if (unit && unit !== oldUnit) {
    const p = PRODUCTS.find((x) => x.id === (+tr.querySelector(".ai-pid").value || 0)) || null;
    const conv = (p && p.conversions) || {};
    const fOld = +conv[oldUnit] || 0, fNew = +conv[unit] || 0;
    const opType = ($("aiType") && $("aiType").value) || (AI_CONFIRM && AI_CONFIRM.type) || "";
    if (opType === "stocktake") {
      if (fOld && fNew && line.stock_counted != null) {
        line.stock_counted = +((line.stock_counted * fOld) / fNew).toFixed(4);
        line.unit_note = `单位「${oldUnit}」→「${unit}」，数量已按换算表同步换算`;
      } else {
        line.unit_note = `单位「${oldUnit || "空"}」→「${unit}」，数量请核对（该商品换算表里没有这两个单位，无法自动换算）`;
      }
      line.unit = unit;
      line.stock_unit = unit;
      aiStockRefresh(i);
      return;
    }
    const qtyEl = tr.querySelector(".ai-qty");
    const priceEl = tr.querySelector(".ai-price");
    const qtyVal = qtyEl ? parseFloat(qtyEl.value) : NaN;
    const priceVal = priceEl ? parseFloat(priceEl.value) : NaN;
    if (fOld && fNew) {
      // 有明确换算关系（如 斤↔公斤）：数量与单价同步折算，总金额守恒
      if (isFinite(qtyVal) && qtyVal > 0 && qtyEl) qtyEl.value = +((qtyVal * fOld) / fNew).toFixed(4);
      if (isFinite(priceVal) && priceVal > 0 && priceEl) priceEl.value = +((priceVal * fNew) / fOld).toFixed(6);
      toast(`单位「${oldUnit}」→「${unit}」，数量与单价已自动折算`, 2600);
    } else if (oldUnit) {
      toast(`⚠ 单位从「${oldUnit}」改为「${unit}」无法自动换算，请同步核对数量与单价（保持总金额不变）`, 5000);
    }
    line.unit = unit;
    line.stock_unit = unit;
    if (typeof aiLineRecalc === "function") aiLineRecalc(i);
  } else if (line) {
    line.unit = unit;
  }
}
// 切换商品（分类下拉/相似候选/新商品占位）后：若单价为空，回填该商品最近一次录入价
async function aiProdChanged(i) {
  const tr = aiLineEl(i);
  if (!tr) return;
  const sel = tr.querySelector(".ai-pid");
  const pid = +sel.value || 0;
  const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  if (line) {
    line.product_id = pid;
    // 记住选中商品的名称：待办卡片/说明/单据里显示这个名字；切回「🆕 新建」时改回识别名
    if (pid) {
      const pp = PRODUCTS.find((x) => x.id === pid);
      if (pp) line.product_name = pp.name;
      line.manual_pick = true;          // 用户手选过已有商品（暂存时据此保留选择、不再当成待新增）
    } else if (line.new_product && line.new_product.name) {
      line.product_name = line.new_product.name;
      line.manual_pick = false;
    }
  }
  // 选中「🆕 新建」：露出名字输入框，并把单位还原成票据上的原始单位（如 瓶）
  const nameEl = tr.querySelector(".ai-newname");
  if (nameEl) {
    nameEl.style.display = pid ? "none" : "";
    if (!pid && !nameEl.value) nameEl.value = (line && (line.recognized_name || line.product_name)) || "";
  }
  if (!pid && line && line.recognized_unit) {
    tr.querySelector(".ai-unit").value = line.recognized_unit;
  }
  // 换成真实商品：识别到的单位若不在该商品的可选单位里（如占位的「袋」 vs 商品的「公斤」），
  // 自动改成商品的默认单位 —— 否则商品的「公斤」会被「袋」盖住，库存与增减量全按错单位算
  if (pid) {
    const p = PRODUCTS.find((x) => x.id === pid) || null;
    const unitInp = tr.querySelector(".ai-unit");
    const cur = (unitInp && unitInp.value || "").trim();
    const conv = (p && p.conversions) || {};
    const valid = !!cur && (cur in conv || cur === defaultUnit(p) || cur === (p && p.base_unit));
    if (p && unitInp && !valid) {
      const du = defaultUnit(p);
      const fOld = +conv[cur] || 0, fNew = +conv[du] || 0;
      if (du && du !== cur) {
        const opType = ($("aiType") && $("aiType").value) || (AI_CONFIRM && AI_CONFIRM.type) || "";
        if (fOld && fNew && line && line.stock_counted != null) {
          line.stock_counted = +((line.stock_counted * fOld) / fNew).toFixed(4);
          line.unit_note = `单位已按商品「${p.name}」改为「${du}」（识别单位「${cur || "空"}」不适用），数量已按换算表同步换算`;
        } else if (fOld && fNew && opType !== "stocktake") {
          const qtyEl = tr.querySelector(".ai-qty");
          const priceEl = tr.querySelector(".ai-price");
          const qv = qtyEl ? parseFloat(qtyEl.value) : NaN;
          const pv = priceEl ? parseFloat(priceEl.value) : NaN;
          if (isFinite(qv) && qv > 0 && qtyEl) qtyEl.value = +((qv * fOld) / fNew).toFixed(4);
          if (isFinite(pv) && pv > 0 && priceEl) priceEl.value = +((pv * fNew) / fOld).toFixed(6);
        } else {
          if (line) line.unit_note = `单位已按商品「${p.name}」改为「${du}」（识别单位「${cur || "空"}」不适用），数量请核对`;
          if (opType !== "stocktake" && cur) {
            toast(`⚠ 「${p.name}」记账单位为「${du}」（票据原单位「${cur}」无法自动换算），请同步核对数量与单价！`, 5200);
          }
        }
        unitInp.value = du;
        if (line) { line.unit = du; line.stock_unit = du; }
      }
    }
    // 单位候选（datalist）跟着商品更新：换商品后可选单位不同
    const dl = tr.querySelector("datalist");
    if (dl) dl.innerHTML = aiUnitSuggest(pid, (unitInp && unitInp.value) || "");
  }
  // 盘点行：换了商品/分类就必须重算「当前库存 → 盘点后」与增减量
  aiStockRefresh(i);
  // 已选中真实商品：去掉「🆕 提交后新增」徽标（它是按识别时的"待新增"渲染的，换商品后就不对了）；
  // 切回「🆕 新建」时再补回来（暂存后重开的行已选真实商品，当时没渲染这个徽标）
  const newBadge = tr.querySelector(".ai-newbadge");
  if (newBadge) newBadge.style.display = pid ? "none" : "";
  else if (!pid && line && line.new_product) {
    const badgeWrap = tr.querySelector(".ai-badges") || tr.querySelector("td:nth-child(2) div");
    if (badgeWrap) badgeWrap.insertAdjacentHTML("beforeend", '<span class="badge ai-newbadge" style="background:var(--amber-light);color:#8a6d00;margin-left:6px;">🆕 提交后新增</span>');
  }
  const priceEl = tr.querySelector(".ai-price");
  const isFeeOnlyRow = !!(line && line.fee_only) || (
    (+(tr.querySelector(".ai-qty") || {}).value || 0) === 0
    && ((+(tr.querySelector(".ai-freight") || {}).value || 0)
      + (+(tr.querySelector(".ai-handling") || {}).value || 0)
      + (+(tr.querySelector(".ai-fee") || {}).value || 0)) > 0
  );
  if (!pid || !priceEl || isFeeOnlyRow) { aiPriceBadge(tr, line); if (tr.classList.contains("ai-in-card") || tr.classList.contains("ai-in-row")) aiInCalc(i); return; }   // 待新增商品/零数量费用单：不补历史价
  // 用户手填的价格不动；自动填入的价格在换商品后要跟着换成新商品的价格
  const autoFilled = !!(line && line.price_defaulted);
  if (!autoFilled && priceEl.value !== "" && +priceEl.value !== 0) { aiPriceBadge(tr, line); if (tr.classList.contains("ai-in-card") || tr.classList.contains("ai-in-row")) aiInCalc(i); return; }
  let price = 0;
  const opt = sel.options[sel.selectedIndex];
  if (opt && opt.dataset && opt.dataset.price) price = +opt.dataset.price || 0;
  if (!price) {
    try {
      const d = await api(`/api/ai/last-price?product_id=${pid}&op_type=${$("aiType").value}`);
      price = (d && d.price) || 0;
    } catch (e) { price = 0; }
  }
  if (price > 0) {
    priceEl.value = price;
    if (line) { line.price_defaulted = true; line.unit_price = price; }
  } else if (autoFilled) {
    priceEl.value = "";              // 新商品没有参考价：清掉上一条的自动价，避免带错价格
    if (line) { line.price_defaulted = false; line.unit_price = 0; }
  }
  aiPriceBadge(tr, line);
  if (tr.classList.contains("ai-in-card") || tr.classList.contains("ai-in-row")) aiInCalc(i);
}
let AI_CONFIRM = null;   // 当前确认框对应的识别结果（供提交时标注）
/* 同种商品的多行合并成一行（数量累加）——与后端 _merge_duplicate_lines 同一口径。
   盘点是「一个商品一个实盘数」：分开提交会在同一个商品上反复调整（+3500 再 −16000），净额就错了。
   后端识别时已经合并；这里再兜一次，是为了队列里已经存下的老结果也能正确合并与提交。 */
function aiMergeDupLines(r) {
  if (!r || ["expense", "recovery", "discount", "pay_settle", "multi"].includes(r.type) || !Array.isArray(r.lines) || r.lines.length < 2) return r;
  const isStock = r.type === "stocktake";
  const seen = new Map();
  // 合并 = 把被并掉的行标记 _deleted，数组本身不缩短：
  // 行上的 data-idx 就是数组下标，数组一变短，下面各行改商品时就会取到「下一行」的商品与库存
  r.lines.forEach((ln) => {
    if (ln._deleted) return;
    const pid = +ln.product_id || 0;
    if (!pid) return;                          // 待新增/未匹配：可能对应不同档案，不合并
    const key = isStock
      ? `s|${pid}|${ln.stock_unit || ln.unit || ""}`
      : `d|${pid}|${ln.unit || ""}|${+(ln.unit_price || 0)}|${ln.date || ""}|${aiPayStatusOf(ln)}`;
    const first = seen.get(key);
    if (!first) { seen.set(key, ln); return; }
    first.quantity = +(((+first.quantity || 0) + (+ln.quantity || 0)).toFixed(4));
    ["paid_amount", "adjust_amount", "freight", "handling", "fee"].forEach((fk) => {
      if (first[fk] || ln[fk]) first[fk] = round2((+first[fk] || 0) + (+ln[fk] || 0));
    });
    if (first.stock_counted != null && ln.stock_counted != null) {
      first.stock_counted = +((+first.stock_counted + +ln.stock_counted).toFixed(4));
    }
    first.merged_count = (+first.merged_count || 1) + 1;
    ln._deleted = true;                        // 被合并掉的行不再显示，但下标原位保留
  });
  // 合并过的行：按累加后的数量重算（提交读的是 stock_adjust / quantity）
  r.lines.forEach((ln) => {
    if (ln._deleted) return;
    const n = +ln.merged_count || 1;
    if (n <= 1) return;
    if (isStock) {
      const before = +ln.stock_before || 0;
      const du = ln.stock_unit || ln.unit || "";
      if (ln.stock_counted != null) {
        ln.stock_adjust = +((ln.stock_counted - before).toFixed(4));
        ln.stock_after = +(before + ln.stock_adjust).toFixed(4);
        ln.hint = `已把 ${n} 行合并为一行（实盘数累加）：当前库存 ${fmtNum(before)}${du}，实盘 ${fmtNum(ln.stock_counted)}${du}，调整 ${ln.stock_adjust > 0 ? "+" : ""}${fmtNum(ln.stock_adjust)}${du} → 盘点后 ${fmtNum(ln.stock_after)}${du}`;
      } else {
        ln.stock_adjust = +(+(ln.quantity || 0)).toFixed(4);
        ln.stock_after = +(before + ln.stock_adjust).toFixed(4);
        ln.hint = `已把 ${n} 行合并为一行（增减量累加）：调整 ${ln.stock_adjust > 0 ? "+" : ""}${fmtNum(ln.stock_adjust)}${du} → 盘点后 ${fmtNum(ln.stock_after)}${du}`;
      }
    } else {
      ln.hint = (ln.hint || "") + `；已把 ${n} 行合并为一行（数量累加）`;
    }
  });
  return r;
}
/* ---------- AI 确认入库：列表视图（默认，纵轴商品/横轴数据）+ 卡片视图（可切换） ---------- */
const AI_IN_VIEW_KEY = "ai_in_view_mode";
function aiInViewMode() {
  try { return localStorage.getItem(AI_IN_VIEW_KEY) === "card" ? "card" : "table"; }
  catch (e) { return "table"; }
}
function aiInSwitchView(mode) {
  const m = mode === "card" ? "card" : "table";
  try { localStorage.setItem(AI_IN_VIEW_KEY, m); } catch (e) {}
  aiSyncModalToConfirm();
  if (AI_CONFIRM) openAiConfirm(AI_CONFIRM);
}
function aiInboundLineDue(el) {
  const num = (sel) => parseFloat((el.querySelector(sel) || {}).value) || 0;
  const qty = Math.max(0, num(".ai-qty"));
  const price = Math.max(0, num(".ai-price"));
  const goods = round2(qty * price);
  const adjust = round2(num(".ai-adjust"));
  const freight = round2(Math.max(0, num(".ai-freight")));
  const handling = round2(Math.max(0, num(".ai-handling")));
  const fee = round2(Math.max(0, num(".ai-fee")));
  const extra = round2(freight + handling + fee);
  const due = round2(goods + adjust + extra);
  return { qty, price, goods, adjust, freight, handling, fee, extra, due };
}
function aiInboundPayStatusFromEl(el) {
  const sel = el.querySelector(".ai-pay-sel");
  if (sel) return sel.value || "paid";
  const checked = el.querySelector(".ai-pay-radio:checked");
  return (checked && checked.value) || "paid";
}
function aiInboundPayInfo(el) {
  const d = aiInboundLineDue(el);
  const status = aiInboundPayStatusFromEl(el);
  let paid = d.due;
  if (status === "unpaid") paid = 0;
  else if (status === "partial") {
    const v = parseFloat((el.querySelector(".ai-pp-paid") || {}).value) || 0;
    paid = Math.min(Math.max(v, 0), Math.max(d.due, 0));
  }
  paid = round2(paid);
  return { ...d, pay_status: status, paid, unpaid: round2(Math.max(0, d.due - paid)) };
}
function aiInCalc(i, opts) {
  const el = aiLineEl(i);
  if (!el || (!el.classList.contains("ai-in-card") && !el.classList.contains("ai-in-row"))) return;
  const keep = (opts && opts.keepPartial) || "";
  const info = aiInboundPayInfo(el);
  const amtEl = el.querySelector(".ai-amount");
  if (amtEl) amtEl.value = info.goods.toFixed(2);
  const amtTxt = el.querySelector(".ai-amount-txt");
  if (amtTxt) amtTxt.textContent = fmtMoney(info.goods);
  const rowDueEl = el.querySelector(".ai-row-due");
  if (rowDueEl) rowDueEl.textContent = fmtMoney(info.due);
  // 左色条随付款状态切换
  el.classList.remove("pay-paid", "pay-partial", "pay-unpaid");
  el.classList.add("pay-" + info.pay_status);
  // 表格视图：给非零的调整/费用输入框高亮提示
  const tint = (sel, val, allowNeg) => {
    const inp = el.querySelector(sel);
    if (!inp) return;
    inp.classList.toggle("has-val", allowNeg ? val > 0 : val > 0);
    inp.classList.toggle("has-neg", !!allowNeg && val < 0);
  };
  tint(".ai-adjust", info.adjust, true);
  tint(".ai-freight", info.freight, false);
  tint(".ai-handling", info.handling, false);
  tint(".ai-fee", info.fee, false);
  // 表格视图：付款下拉颜色与部分付款未付提示
  const paySel = el.querySelector(".ai-pay-sel");
  if (paySel) {
    paySel.classList.remove("st-paid", "st-partial", "st-unpaid");
    paySel.classList.add("st-" + info.pay_status);
  }
  const tblUnpaid = el.querySelector(".ai-tbl-unpaid");
  if (tblUnpaid) tblUnpaid.textContent = `未付 ${fmtMoney(info.unpaid)}`;
  // 卡片视图：顶部应付金额 + 状态徽标
  const dueEl = el.querySelector(".ai-in-due");
  if (dueEl) {
    const lbl = { paid: "已付款", partial: "部分付款", unpaid: "待付款" }[info.pay_status] || "已付款";
    dueEl.innerHTML = `<span class="ai-pay-tag ${info.pay_status}">${lbl}</span> 应付 ${fmtMoney(info.due)}`;
  }
  // 部分付款联动（卡片三框：已付 / 比例 / 未付）
  if (info.pay_status === "partial") {
    const paidInp = el.querySelector(".ai-pp-paid");
    const ratioInp = el.querySelector(".ai-pp-ratio");
    const unpaidInp = el.querySelector(".ai-pp-unpaid");
    const pVal = parseFloat((paidInp || {}).value);
    if (keep !== "ratio" && ratioInp) {
      ratioInp.value = info.due > 0 && !isNaN(pVal) && pVal > 0 ? round2((info.paid / info.due) * 100) : "";
    }
    if (keep !== "unpaid" && unpaidInp) {
      unpaidInp.value = !isNaN(pVal) && pVal > 0 ? info.unpaid.toFixed(2) : (info.due > 0 ? info.due.toFixed(2) : "");
    }
  }
  // 卡片视图：附加费用折叠栏摘要徽标
  const feeBadge = el.querySelector(".ai-fee-summary-badge");
  if (feeBadge) {
    const parts = [];
    if (info.adjust) parts.push(`调整 ${info.adjust > 0 ? "+" : ""}${fmtNum(info.adjust)}`);
    if (info.freight) parts.push(`运费 ¥${fmtNum(info.freight)}`);
    if (info.handling) parts.push(`装卸 ¥${fmtNum(info.handling)}`);
    if (info.fee) parts.push(`手续费 ¥${fmtNum(info.fee)}`);
    feeBadge.textContent = parts.length ? `（${parts.join(" · ")}）` : "";
  }
  // 卡片视图：本行小计文案
  const subEl = el.querySelector(".ai-in-sub");
  if (subEl) {
    const unit = ((el.querySelector(".ai-unit") || {}).value || "").trim();
    let tail = ` ＝ 实付 ${fmtMoney(info.due)}`;
    if (info.pay_status === "partial") {
      tail = ` ＝ 应付 ${fmtMoney(info.due)}（已付 ${fmtMoney(info.paid)}，未付 ${fmtMoney(info.unpaid)} 进待付款账单）`;
    } else if (info.pay_status === "unpaid") {
      tail = ` ＝ 应付 ${fmtMoney(info.due)}（待付款，进待付款账单）`;
    }
    subEl.textContent = `本行：${fmtNum(info.qty)}${unit} × ${fmtMoney(info.price)} = 货款 ${fmtMoney(info.goods)}`
      + (info.extra ? ` ＋ 运卸手续费 ${fmtMoney(info.extra)}` : "")
      + (info.adjust ? ` ${info.adjust > 0 ? "＋" : "－"} 调整 ${fmtMoney(Math.abs(info.adjust))}` : "")
      + tail;
  }
  // 写回内存行对象
  const ln = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  if (ln) {
    ln.quantity = info.qty;
    ln.unit_price = info.price;
    ln.adjust_amount = info.adjust;
    ln.freight = info.freight;
    ln.handling = info.handling;
    ln.fee = info.fee;
    ln.pay_status = info.pay_status;
    ln.paid = info.pay_status === "paid";
    ln.paid_amount = info.pay_status === "partial" ? (parseFloat((el.querySelector(".ai-pp-paid") || {}).value) || 0) : 0;
  }
  aiInUpdateTotal();
}
function aiInPayChanged(i, status) {
  const el = aiLineEl(i);
  if (!el) return;
  const sel = el.querySelector(".ai-pay-sel");
  if (sel) sel.value = status;
  el.querySelectorAll(".pay-radio").forEach((lbl) => {
    const inp = lbl.querySelector("input");
    const on = inp && inp.value === status;
    if (inp) inp.checked = on;
    lbl.classList.toggle("on", on);
  });
  const partBox = el.querySelector(".ai-pay-part") || el.querySelector(".ai-tbl-part");
  if (partBox) partBox.style.display = status === "partial" ? "" : "none";
  aiInCalc(i);
}
function aiInPartialInput(i, which) {
  const el = aiLineEl(i);
  if (!el) return;
  const d = aiInboundLineDue(el);
  const due = Math.max(d.due, 0);
  const paidInp = el.querySelector(".ai-pp-paid");
  const ratioInp = el.querySelector(".ai-pp-ratio");
  const unpaidInp = el.querySelector(".ai-pp-unpaid");
  let paid = 0;
  if (which === "paid") {
    paid = Math.min(Math.max(parseFloat(paidInp.value) || 0, 0), due);
    if (ratioInp) ratioInp.value = due > 0 && paid > 0 ? round2((paid / due) * 100) : "";
    if (unpaidInp) unpaidInp.value = round2(Math.max(0, due - paid)).toFixed(2);
  } else if (which === "ratio") {
    const r = Math.min(Math.max(parseFloat(ratioInp.value) || 0, 0), 100);
    paid = round2((due * r) / 100);
    if (paidInp) paidInp.value = paid > 0 ? paid.toFixed(2) : "";
    if (unpaidInp) unpaidInp.value = round2(Math.max(0, due - paid)).toFixed(2);
  } else if (which === "unpaid") {
    const u = Math.min(Math.max(parseFloat(unpaidInp.value) || 0, 0), due);
    paid = round2(Math.max(0, due - u));
    if (paidInp) paidInp.value = paid > 0 ? paid.toFixed(2) : "";
    if (ratioInp) ratioInp.value = due > 0 && paid > 0 ? round2((paid / due) * 100) : "";
  }
  aiInCalc(i, { keepPartial: which });
}
function aiInBatchPay(status) {
  const items = aiLineEls().filter((el) => el.classList.contains("ai-in-card") || el.classList.contains("ai-in-row"));
  items.forEach((el) => aiInPayChanged(+el.dataset.idx, status));
  toast(`已将全部 ${items.length} 行设为「${status === "paid" ? "已付款" : "待付款"}」`);
}
function aiInUpdateTotal() {
  const items = aiLineEls().filter((el) => el.classList.contains("ai-in-card") || el.classList.contains("ai-in-row"));
  let goods = 0, adjust = 0, freight = 0, handling = 0, fee = 0, due = 0, paid = 0, unpaid = 0;
  items.forEach((el) => {
    const info = aiInboundPayInfo(el);
    goods += info.goods;
    adjust += info.adjust;
    freight += info.freight;
    handling += info.handling;
    fee += info.fee;
    due += info.due;
    paid += info.paid;
    unpaid += info.unpaid;
  });
  const extra = round2(freight + handling + fee);
  // 列表视图底部合计行（列对齐）
  const setTxt = (id, v) => { const e = $(id); if (e) e.textContent = v; };
  setTxt("aiInFootGoods", fmtMoney(goods));
  setTxt("aiInFootAdj", adjust ? `${adjust > 0 ? "+" : ""}${fmtNum(adjust)}` : "—");
  setTxt("aiInFootFreight", freight ? fmtMoney(freight) : "—");
  setTxt("aiInFootHandling", handling ? fmtMoney(handling) : "—");
  setTxt("aiInFootFee", fee ? fmtMoney(fee) : "—");
  setTxt("aiInFootDue", fmtMoney(due));
  const footPay = $("aiInFootPay");
  if (footPay) {
    footPay.innerHTML = unpaid > 0.005
      ? `<span style="color:var(--green);">已付 ${fmtMoney(paid)}</span> / <span style="color:var(--amber);">未付 ${fmtMoney(unpaid)}</span>`
      : `<span style="color:var(--green);">已全付</span>`;
  }
  // 汇总条（卡片视图与列表视图共用）
  const box = $("aiInTotal");
  if (!box) return;
  if (!items.length) { box.style.display = "none"; box.innerHTML = ""; return; }
  box.style.display = "";
  box.innerHTML = `共 <b>${items.length}</b> 张入库单：货款 <b>${fmtMoney(goods)}</b>`
    + (extra ? ` ＋ 运费/装卸/手续费 <b>${fmtMoney(extra)}</b>` : "")
    + (adjust ? ` ${adjust > 0 ? "＋" : "－"} 调整 <b>${fmtMoney(Math.abs(adjust))}</b>` : "")
    + (unpaid > 0.005
      ? ` ＝ 应付 <b>${fmtMoney(due)}</b>，其中已付 <b>${fmtMoney(paid)}</b>、未付 <b style="color:var(--amber);">${fmtMoney(unpaid)}</b>（进待付款账单）`
      : ` ＝ 实付 <b style="color:var(--green);">${fmtMoney(due)}</b>`);
}
/** 入库列表视图：纵轴为商品，横轴为各项数据（一行一商品，直观核对） */
function aiInboundRowHtml(ln, i, ctx) {
  const { cat, prodSel, ambiBadge, unitBadge, np, docDate, seqNo } = ctx;
  const st = aiPayStatusOf(ln);
  const qty = +ln.quantity || 0;
  const price = +ln.unit_price || 0;
  const goods = round2(qty * price);
  const adjust = round2(+ln.adjust_amount || 0);
  const freight = round2(+ln.freight || 0);
  const handling = round2(+ln.handling || 0);
  const fee = round2(+ln.fee || 0);
  const due = round2(goods + adjust + freight + handling + fee);
  const paidAmt = st === "partial" ? round2(+ln.paid_amount || 0) : 0;
  const feeOnlyBadge = (qty === 0 && (freight + handling + fee) > 0)
    ? '<span class="badge" style="background:var(--primary-light);color:var(--primary);margin-left:4px;" title="零数量费用单：仅记运费/装卸/手续费，不增加库存">仅记费用</span>' : "";
  const hintIcon = ln.hint ? `<span class="muted" style="cursor:help;font-size:11px;" title="${esc(ln.hint)}">ℹ</span>` : "";
  return `<tr class="ai-in-row pay-${st}" data-idx="${i}">
    <td class="col-no">${seqNo}</td>
    <td class="col-prod">
      ${prodSel}${aiNewNameHtml(ln)}
      <div class="col-prod-sub ai-badges">
        <select class="ai-cat ai-cat-mini" onchange="aiCatChanged(${i})" title="商品分类">${aiCatOptions(cat)}</select>
        ${feeOnlyBadge}${ambiBadge}${unitBadge}${np && !ln.product_id ? '<span class="badge ai-newbadge" style="background:var(--amber-light);color:#8a6d00;">🆕 新增</span>' : ""}${hintIcon}
        <span class="ai-hint" style="display:none;">${esc(ln.hint || "")}</span>
      </div>
    </td>
    <td style="min-width:130px;width:130px;"><input type="date" class="ai-date ai-cell-inp" value="${esc(ln.date || docDate)}" title="单据日期" /></td>
    <td style="min-width:82px;width:82px;"><input type="number" min="0" step="any" class="ai-qty ai-cell-inp num" value="${fmtNum(qty)}" oninput="aiInCalc(${i})" title="数量（仅记费用填0）" /></td>
    <td style="min-width:68px;width:68px;"><input class="ai-unit ai-cell-inp" list="aiUnitList-${i}" value="${esc(ln.unit || (ln.matched ? "" : "个"))}" onchange="aiUnitChanged(${i}); aiInCalc(${i})" /><datalist id="aiUnitList-${i}">${aiUnitSuggest(ln.product_id, ln.unit)}</datalist></td>
    <td class="ai-price-cell" style="min-width:86px;width:86px;"><input type="number" min="0" step="any" class="ai-price ai-cell-inp num" value="${price ? price : ""}" placeholder="可留空" oninput="aiInCalc(${i})" />${ln.price_defaulted ? '<div class="ai-price-badge" style="font-size:10px;color:#8a6d00;">已按最近价</div>' : ""}</td>
    <td class="num mono" style="min-width:92px;white-space:nowrap;"><span class="ai-amount-txt">${fmtMoney(goods)}</span></td>
    <td style="min-width:84px;width:84px;"><input type="number" step="any" class="ai-adjust ai-cell-inp num${adjust > 0 ? " has-val" : (adjust < 0 ? " has-neg" : "")}" value="${adjust ? adjust : ""}" placeholder="0" title="金额调整（正加负减/抹零）" oninput="aiInCalc(${i})" /></td>
    <td style="min-width:78px;width:78px;"><input type="number" min="0" step="any" class="ai-freight ai-cell-inp num${freight > 0 ? " has-val" : ""}" value="${freight ? freight : ""}" placeholder="0" title="运费" oninput="aiInCalc(${i})" /></td>
    <td style="min-width:78px;width:78px;"><input type="number" min="0" step="any" class="ai-handling ai-cell-inp num${handling > 0 ? " has-val" : ""}" value="${handling ? handling : ""}" placeholder="0" title="装卸费" oninput="aiInCalc(${i})" /></td>
    <td style="min-width:78px;width:78px;"><input type="number" min="0" step="any" class="ai-fee ai-cell-inp num${fee > 0 ? " has-val" : ""}" value="${fee ? fee : ""}" placeholder="0" title="转账手续费" oninput="aiInCalc(${i})" /></td>
    <td class="num mono" style="min-width:96px;white-space:nowrap;"><b class="ai-row-due">${fmtMoney(due)}</b></td>
    <td style="min-width:136px;">
      <select class="ai-pay-sel st-${st}" onchange="aiInPayChanged(${i}, this.value)">
        <option value="paid"${st === "paid" ? " selected" : ""}>已付款</option>
        <option value="partial"${st === "partial" ? " selected" : ""}>部分付款</option>
        <option value="unpaid"${st === "unpaid" ? " selected" : ""}>待付款</option>
      </select>
      <div class="ai-tbl-part" style="${st === "partial" ? "" : "display:none;"}">
        <span>已付</span><input type="number" min="0" step="any" class="ai-pp-paid" placeholder="金额" value="${paidAmt > 0 ? paidAmt : ""}" oninput="aiInCalc(${i})" />
        <span class="muted ai-tbl-unpaid"></span>
      </div>
    </td>
    <td style="width:42px;text-align:center;"><button type="button" class="btn secondary ai-del-ico" title="删除这一行" onclick="aiDelLine(${i})">🗑</button></td>
  </tr>`;
}
function aiInboundCardHtml(ln, i, ctx) {
  const { cat, prodSel, ambiBadge, unitBadge, np, docDate, seqNo } = ctx;
  const st = aiPayStatusOf(ln);
  const qty = +ln.quantity || 0;
  const price = +ln.unit_price || 0;
  const goods = round2(qty * price);
  const adjust = round2(+ln.adjust_amount || 0);
  const freight = round2(+ln.freight || 0);
  const handling = round2(+ln.handling || 0);
  const fee = round2(+ln.fee || 0);
  const hasExtra = !!(adjust || freight || handling || fee);
  const paidAmt = st === "partial" ? round2(+ln.paid_amount || 0) : 0;
  const feeOnlyBadge = (qty === 0 && (freight + handling + fee) > 0)
    ? '<span class="badge" style="background:var(--primary-light);color:var(--primary);margin-left:6px;" title="零数量费用单：仅记运费/装卸/手续费，不增加库存">仅记费用</span>' : "";
  const payRadios = [["paid", "已付款"], ["partial", "部分付款"], ["unpaid", "待付款"]].map(([v, label]) =>
    `<label class="pay-radio${st === v ? " on" : ""}"><input type="radio" class="ai-pay-radio" name="aiPay_${i}" value="${v}"${st === v ? " checked" : ""} onchange="aiInPayChanged(${i}, '${v}')" /> ${label}</label>`
  ).join("");
  return `<div class="ai-in-card pay-${st}" data-idx="${i}">
    <div class="ai-in-head">
      <span class="ai-in-no">第 ${seqNo} 行</span>
      <select class="ai-cat" onchange="aiCatChanged(${i})" style="width:94px;">${aiCatOptions(cat)}</select>
      <div class="ai-in-prod">
        ${prodSel}${aiNewNameHtml(ln)}
        <div class="ai-badges" style="margin-top:4px;">${feeOnlyBadge}${ambiBadge}${unitBadge}${np && !ln.product_id ? '<span class="badge ai-newbadge" style="background:var(--amber-light);color:#8a6d00;margin-left:6px;">🆕 提交后新增</span>' : ""}</div>
      </div>
      <span class="ai-in-due"></span>
      <button type="button" class="btn sm secondary" title="删除这一行" onclick="aiDelLine(${i})">🗑 删除</button>
    </div>
    <div class="ai-in-grid">
      <div class="field"><label>日期</label><input type="date" class="ai-date" value="${esc(ln.date || docDate)}" title="这一行的单据日期（对账单/送货单逐行日期）" /></div>
      <div class="field"><label>数量（仅记费用填0）</label><input type="number" min="0" step="any" class="ai-qty" value="${fmtNum(qty)}" oninput="aiInCalc(${i})" /></div>
      <div class="field"><label>进货单位</label><input class="ai-unit" list="aiUnitList-${i}" value="${esc(ln.unit || (ln.matched ? "" : "个"))}" onchange="aiUnitChanged(${i}); aiInCalc(${i})" /><datalist id="aiUnitList-${i}">${aiUnitSuggest(ln.product_id, ln.unit)}</datalist></div>
      <div class="field ai-price-cell"><label>单价</label><input type="number" min="0" step="any" class="ai-price" value="${price ? price : ""}" placeholder="可留空" oninput="aiInCalc(${i})" />${ln.price_defaulted ? '<span class="ai-price-badge" style="background:var(--amber-light);color:#8a6d00;margin-left:4px;">已按最近价</span>' : ""}</div>
      <div class="field"><label>货款金额</label><input class="ai-amount" readonly value="${goods.toFixed(2)}" style="background:var(--bg-soft);" /></div>
    </div>
    <div class="ai-in-pay-row">
      <span class="ai-pay-lbl">付款状态</span>
      <div class="pay-radios">${payRadios}</div>
      <div class="ai-pay-part" style="${st === "partial" ? "" : "display:none;"}">
        <span>已付</span><input type="number" min="0" step="any" class="ai-pp-paid" placeholder="0.00" value="${paidAmt > 0 ? paidAmt : ""}" oninput="aiInPartialInput(${i},'paid')" /><span>元</span>
        <span>比例</span><input type="number" min="0" max="100" step="any" class="ai-pp-ratio" placeholder="%" oninput="aiInPartialInput(${i},'ratio')" /><span>%</span>
        <span>未付</span><input type="number" min="0" step="any" class="ai-pp-unpaid" placeholder="0.00" oninput="aiInPartialInput(${i},'unpaid')" /><span>元</span>
      </div>
    </div>
    <details class="ai-in-fee-fold"${hasExtra ? " open" : ""}>
      <summary>附加费用与抹零调整（金额调整 / 运费 / 装卸费 / 手续费）<span class="muted ai-fee-summary-badge"></span></summary>
      <div class="ai-in-fee-grid">
        <div class="field"><label>金额调整（正加负减/抹零）</label><input type="number" step="any" class="ai-adjust" value="${adjust ? adjust : ""}" placeholder="0.00（负=抹零）" oninput="aiInCalc(${i})" /></div>
        <div class="field"><label>运费</label><input type="number" min="0" step="any" class="ai-freight" value="${freight ? freight : ""}" placeholder="0.00" oninput="aiInCalc(${i})" /></div>
        <div class="field"><label>装卸费</label><input type="number" min="0" step="any" class="ai-handling" value="${handling ? handling : ""}" placeholder="0.00" oninput="aiInCalc(${i})" /></div>
        <div class="field"><label>转账手续费</label><input type="number" min="0" step="any" class="ai-fee" value="${fee ? fee : ""}" placeholder="0.00" oninput="aiInCalc(${i})" /></div>
      </div>
    </details>
    <div class="ai-in-foot">
      <span class="ai-in-sub"></span>
      <span class="muted ai-hint">${esc(ln.hint || "")}</span>
    </div>
  </div>`;
}

/* ---------- AI 其他收支（日常开支 / 其他收入）确认表 ---------- */
const AI_EXPENSE_PRESETS = [
  "场租", "房租", "水电费", "网线费", "生活用品", "办公用品", "设备维修",
  "安装费", "机器费", "样品费", "搬运费", "餐饮费", "工资", "运费", "装卸费",
  "供应商补偿", "返利", "赔偿", "利息收入", "其他",
];
function aiExpRowHtml(ln, i, ctx) {
  const { docDate, seqNo } = ctx;
  const kind = ln.kind === "income" ? "income" : "expense";
  const st = kind === "income" ? "paid" : (aiPayStatusOf(ln) === "unpaid" ? "unpaid" : "paid");
  const amt = round2(Math.abs(+ln.amount || 0));
  const fee = kind === "income" ? 0 : round2(Math.max(0, +ln.fee || 0));
  return `<tr class="ai-exp-row pay-${st}" data-idx="${i}">
    <td class="col-no">${seqNo}</td>
    <td style="min-width:90px;width:90px;">
      <select class="ai-exp-kind ai-cell-inp" onchange="aiExpKindChanged(${i})">
        <option value="expense"${kind === "expense" ? " selected" : ""}>支出</option>
        <option value="income"${kind === "income" ? " selected" : ""}>收入</option>
      </select>
    </td>
    <td style="min-width:140px;width:150px;"><input class="ai-exp-cat ai-cell-inp" list="aiExpCatList" value="${esc(ln.category || "")}" placeholder="如 场租 / 生活用品" oninput="aiExpCalc(${i})" /></td>
    <td style="min-width:130px;width:130px;"><input type="date" class="ai-date ai-cell-inp" value="${esc(ln.date || docDate)}" /></td>
    <td style="min-width:100px;width:106px;"><input type="number" min="0" step="any" class="ai-exp-amt ai-cell-inp num" value="${amt ? amt : ""}" placeholder="0.00" oninput="aiExpCalc(${i})" /></td>
    <td style="min-width:90px;width:94px;"><input type="number" min="0" step="any" class="ai-exp-fee ai-cell-inp num" value="${fee ? fee : ""}" placeholder="0" ${kind === "income" ? "disabled" : ""} oninput="aiExpCalc(${i})" title="其中转账手续费（已含在金额内，仅作备查）" /></td>
    <td style="min-width:108px;width:112px;">
      <select class="ai-pay-sel st-${st}" onchange="aiExpCalc(${i})" ${kind === "income" ? "disabled" : ""}>
        <option value="paid"${st === "paid" ? " selected" : ""}>已付款</option>
        <option value="unpaid"${st === "unpaid" ? " selected" : ""}>待付款</option>
      </select>
    </td>
    <td style="min-width:180px;"><input class="ai-exp-remark ai-cell-inp" value="${esc(ln.remark || "")}" placeholder="事项说明（如 买碗筷 / 12月场租）" oninput="aiExpCalc(${i})" /></td>
    <td style="width:42px;text-align:center;"><button type="button" class="btn secondary ai-del-ico" title="删除这一笔" onclick="aiDelLine(${i})">🗑</button></td>
  </tr>`;
}
function aiExpKindChanged(i) {
  const el = aiLineEl(i);
  if (!el) return;
  const kind = (el.querySelector(".ai-exp-kind") || {}).value === "income" ? "income" : "expense";
  const feeInp = el.querySelector(".ai-exp-fee");
  const paySel = el.querySelector(".ai-pay-sel");
  if (feeInp) { feeInp.disabled = kind === "income"; if (kind === "income") feeInp.value = ""; }
  if (paySel) { paySel.disabled = kind === "income"; if (kind === "income") paySel.value = "paid"; }
  aiExpCalc(i);
}
function aiExpCalc(i) {
  const el = aiLineEl(i);
  if (!el || !el.classList.contains("ai-exp-row")) return;
  const kind = (el.querySelector(".ai-exp-kind") || {}).value === "income" ? "income" : "expense";
  const cat = ((el.querySelector(".ai-exp-cat") || {}).value || "").trim();
  const amt = round2(Math.max(0, parseFloat((el.querySelector(".ai-exp-amt") || {}).value) || 0));
  const fee = kind === "income" ? 0 : round2(Math.max(0, parseFloat((el.querySelector(".ai-exp-fee") || {}).value) || 0));
  const paySel = el.querySelector(".ai-pay-sel");
  const st = kind === "income" ? "paid" : ((paySel && paySel.value === "unpaid") ? "unpaid" : "paid");
  if (paySel) {
    paySel.classList.remove("st-paid", "st-unpaid", "st-partial");
    paySel.classList.add("st-" + st);
  }
  el.classList.remove("pay-paid", "pay-unpaid", "pay-partial");
  el.classList.add("pay-" + st);
  const ln = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  if (ln) {
    ln.kind = kind;
    ln.category = cat;
    ln.amount = amt;
    ln.fee = fee;
    ln.pay_status = st;
    ln.paid = st === "paid";
    ln.remark = ((el.querySelector(".ai-exp-remark") || {}).value || "").trim();
    const dEl = el.querySelector(".ai-date");
    if (dEl && dEl.value) ln.date = dEl.value;
  }
  aiExpUpdateTotal();
}
function aiExpBatchPay(status) {
  const rows = aiLineEls().filter((el) => el.classList.contains("ai-exp-row"));
  rows.forEach((el) => {
    const kind = (el.querySelector(".ai-exp-kind") || {}).value;
    if (kind === "income") return;
    const sel = el.querySelector(".ai-pay-sel");
    if (sel) sel.value = status;
    aiExpCalc(+el.dataset.idx);
  });
  toast(`已将全部支出设为「${status === "paid" ? "已付款" : "待付款"}」`);
}
function aiExpAddLine() {
  if (!AI_CONFIRM) return;
  AI_CONFIRM.lines = AI_CONFIRM.lines || [];
  const docDate = (($("aiDate") || {}).value) || AI_CONFIRM.date || today();
  AI_CONFIRM.lines.push({
    kind: "expense", category: "", amount: 0, fee: 0, date: docDate, pay_status: "paid", paid: true, remark: "",
  });
  aiSyncModalToConfirm();
  openAiConfirm(AI_CONFIRM);
}
function aiExpUpdateTotal() {
  const box = $("aiExpTotal");
  const rows = aiLineEls().filter((el) => el.classList.contains("ai-exp-row"));
  let expPaid = 0, expUnpaid = 0, inc = 0, feeSum = 0;
  rows.forEach((el) => {
    const kind = (el.querySelector(".ai-exp-kind") || {}).value === "income" ? "income" : "expense";
    const amt = round2(Math.max(0, parseFloat((el.querySelector(".ai-exp-amt") || {}).value) || 0));
    const fee = kind === "income" ? 0 : round2(Math.max(0, parseFloat((el.querySelector(".ai-exp-fee") || {}).value) || 0));
    const st = (el.querySelector(".ai-pay-sel") || {}).value || "paid";
    if (kind === "income") inc += amt;
    else {
      feeSum += fee;
      if (st === "unpaid") expUnpaid += amt;
      else expPaid += amt;
    }
  });
  const expSum = round2(expPaid + expUnpaid);
  if (!box) return;
  if (!rows.length) { box.style.display = "none"; box.innerHTML = ""; return; }
  box.style.display = "";
  const parts = [];
  if (expSum > 0 || inc === 0) {
    parts.push(`支出 <b>${fmtMoney(expSum)}</b>`
      + (expUnpaid > 0 ? `（已付 ${fmtMoney(expPaid)}，待付 <b style="color:var(--amber);">${fmtMoney(expUnpaid)}</b> 进待付款账单）` : `（已全付）`)
      + (feeSum > 0 ? ` · 含手续费 ${fmtMoney(feeSum)}` : ""));
  }
  if (inc > 0) parts.push(`收入 <b style="color:var(--green);">${fmtMoney(inc)}</b>`);
  box.innerHTML = `共 <b>${rows.length}</b> 笔其他收支：${parts.join(" · ")}`;
}

/* ---------- AI 结构化追问与方案选择（二次转手拆分/成本方案、待付款账单核销） ---------- */
function aiClarifyQuickSplit(mode) {
  const r = AI_CONFIRM || {};
  const lines = (r.lines || []).filter((x) => !x._deleted);
  const totQty = +r.total_quantity || 0;
  const totRev = +r.total_revenue || 0;
  if (!lines.length) return;
  let weights = lines.map(() => 1);
  if (mode === "stock") {
    const stocks = lines.map((x) => Math.max(0, +x.stock_display || 0));
    const sumS = stocks.reduce((a, b) => a + b, 0);
    if (sumS > 0) weights = stocks;
  }
  const wSum = weights.reduce((a, b) => a + b, 0) || lines.length;
  let remQ = totQty, remR = totRev;
  lines.forEach((ln, k) => {
    const last = k === lines.length - 1;
    const q = last ? round2(Math.max(0, remQ)) : round2((totQty * weights[k]) / wSum);
    const rev = last ? round2(Math.max(0, remR)) : round2((totRev * weights[k]) / wSum);
    remQ = round2(remQ - q);
    remR = round2(remR - rev);
    const tr = document.querySelector(`#aiClarifySplitBody tr[data-ci="${k}"]`);
    if (tr) {
      const qEl = tr.querySelector(".ai-cl-qty");
      const rEl = tr.querySelector(".ai-cl-rev");
      if (qEl) qEl.value = q;
      if (rEl) rEl.value = rev;
    }
  });
  aiClarifySplitCalc();
}
function aiClarifySplitCalc() {
  const r = AI_CONFIRM || {};
  const totQty = +r.total_quantity || 0;
  const totRev = +r.total_revenue || 0;
  let sq = 0, sr = 0;
  document.querySelectorAll("#aiClarifySplitBody tr[data-ci]").forEach((tr) => {
    const q = parseFloat((tr.querySelector(".ai-cl-qty") || {}).value) || 0;
    const rev = parseFloat((tr.querySelector(".ai-cl-rev") || {}).value) || 0;
    sq += q; sr += rev;
    const upEl = tr.querySelector(".ai-cl-up");
    if (upEl) upEl.textContent = q > 0 ? `${fmtMoney(rev / q)}` : "—";
  });
  const el = $("aiClarifySplitSum");
  if (!el) return;
  const qDiff = totQty > 0 ? round2(sq - totQty) : 0;
  const rDiff = totRev > 0 ? round2(sr - totRev) : 0;
  const qOk = Math.abs(qDiff) <= 0.01;
  const rOk = Math.abs(rDiff) <= 0.02;
  el.innerHTML = `已分配数量 <b>${fmtNum(round2(sq))}</b>${totQty ? `（目标 ${fmtNum(totQty)}${qOk ? " ✓" : `，差 ${qDiff > 0 ? "+" : ""}${fmtNum(qDiff)}`}）` : ""}`
    + ` · 已分配金额 <b>${fmtMoney(sr)}</b>${totRev ? `（目标 ${fmtMoney(totRev)}${rOk ? " ✓" : `，差 ${rDiff > 0 ? "+" : ""}${fmtMoney(rDiff)}`}）` : ""}`;
}
function aiClarifyCostModeChanged(mode) {
  document.querySelectorAll(".ai-opt-card[data-cm]").forEach((c) => {
    const on = c.dataset.cm === mode;
    c.classList.toggle("on", on);
    const inp = c.querySelector("input");
    if (inp) inp.checked = on;
  });
  const bBox = $("aiClarifyBatchesBox");
  const cBox = $("aiClarifyCustomBox");
  if (bBox) bBox.style.display = mode === "batches" ? "" : "none";
  if (cBox) cBox.style.display = mode === "custom" ? "" : "none";
}
function aiClarifyBatchCalc(idx) {
  const r = AI_CONFIRM || {};
  const ln = (r.lines || [])[idx];
  const out = $(`aiClBatchAvg_${idx}`);
  if (!ln || !out) return;
  const checked = [...document.querySelectorAll(`.ai-cl-batch[data-li="${idx}"]:checked`)].map((x) => +x.value);
  const batches = (ln.batches || []).filter((b) => checked.includes(b.id));
  if (!batches.length) { out.textContent = "请勾选至少 1 个批次"; return; }
  let totC = 0, totQ = 0;
  batches.forEach((b) => {
    const q = +b.quantity_du || +b.quantity || 0;
    totC += q * (+b.landed_unit_price || +b.unit_price || 0);
    totQ += q;
  });
  const avg = totQ > 0 ? round2(totC / totQ) : 0;
  out.innerHTML = `已选 <b>${batches.length}</b> 批，加权到岸单价 <b style="color:var(--primary);">${fmtMoney(avg)}/${esc(ln.unit || "公斤")}</b>`;
}
function aiClarifyBillCalc() {
  const cks = [...document.querySelectorAll(".ai-cl-bill:checked")];
  const sum = cks.reduce((a, x) => a + (+x.dataset.amt || 0), 0);
  const el = $("aiClarifyBillSum");
  if (el) el.innerHTML = `已选 <b>${cks.length}</b> 笔账单，合计待付 <b>${fmtMoney(sum)}</b>`;
}
async function aiApplyClarification() {
  const r = AI_CONFIRM || {};
  const answers = {};
  if (r.type === "recovery") {
    const splitRows = [...document.querySelectorAll("#aiClarifySplitBody tr[data-ci]")];
    if (splitRows.length) {
      answers.splits = splitRows.map((tr) => ({
        index: +tr.dataset.ci,
        product_id: +(tr.querySelector(".ai-cl-pid") || {}).value || 0,
        quantity: parseFloat((tr.querySelector(".ai-cl-qty") || {}).value) || 0,
        revenue: parseFloat((tr.querySelector(".ai-cl-rev") || {}).value) || 0,
      }));
      if (answers.splits.some((s) => !(s.quantity > 0))) {
        toast("请为每个商品填写大于 0 的卖出数量（不需要的商品请先删除）"); return;
      }
    }
    const cmRadio = document.querySelector('input[name="aiClCostMode"]:checked');
    const cm = (cmRadio && cmRadio.value) || "auto";
    answers.cost_mode = cm;
    answers.line_costs = {};
    (r.lines || []).forEach((ln, idx) => {
      if (ln._deleted) return;
      if (cm === "batches") {
        const bids = [...document.querySelectorAll(`.ai-cl-batch[data-li="${idx}"]:checked`)].map((x) => +x.value);
        answers.line_costs[idx] = { cost_mode: "batches", batch_ids: bids };
      } else if (cm === "custom") {
        const v = parseFloat((document.querySelector(`.ai-cl-custom[data-li="${idx}"]`) || {}).value);
        answers.line_costs[idx] = { cost_mode: "custom", cost_unit_price: isNaN(v) ? -1 : v };
      } else {
        answers.line_costs[idx] = { cost_mode: "auto" };
      }
    });
  } else if (r.type === "pay_settle") {
    answers.selected_keys = [...document.querySelectorAll(".ai-cl-bill:checked")].map((x) => x.value);
    answers.fee = Math.max(0, parseFloat(($("aiClPayFee") || {}).value) || 0);
  }
  return ActionGuard.run("aiApplyClarification", async () => {
    try {
      const resolved = await api("/api/ai/resolve-clarification", "POST", { draft: r, answers });
      const job = aiCurrentJob();
      if (job) {
        job.result = resolved;
        job.draft_at = new Date().toISOString();
        aiQueueSave();
        if ($("page-eva").classList.contains("active")) renderEva();
      }
      openAiConfirm(resolved);
      toast("✅ 已按所选方案生成结构化单据，核对后点击「确认提交」");
    } catch (e) {
      toast("方案应用失败：" + e.message);
    }
  });
}
function openAiClarify(r) {
  AI_CONFIRM = r;
  const qs = r.questions || [];
  const isRec = r.type === "recovery";
  const isPay = r.type === "pay_settle";
  let bodyHtml = "";

  if (isRec) {
    const lines = r.lines || [];
    const hasSplit = qs.some((q) => q.kind === "split");
    const hasCost = qs.some((q) => q.kind === "cost_plan");
    bodyHtml += `<div class="ai-clarify-banner">
      <span>🤖 <b>AI 已拆解：二次转手 / 次货处理</b></span>
      <span>· 商品：<b>${lines.map((x) => esc(x.product_name || x.recognized_name)).join("、")}</b></span>
      ${r.total_quantity ? `<span>· 总数量 <b>${fmtNum(r.total_quantity)}${esc((lines[0] || {}).unit || "公斤")}</b></span>` : ""}
      ${r.total_revenue ? `<span>· 总售价 <b>${fmtMoney(r.total_revenue)}</b></span>` : ""}
    </div>`;

    if (hasSplit) {
      const qSplit = qs.find((q) => q.kind === "split") || {};
      const splitRows = lines.map((ln, idx) => `
        <tr data-ci="${idx}">
          <td><b>${esc(ln.product_name || ln.recognized_name)}</b>
            <div class="muted" style="font-size:11px;">当前库存 ${fmtNum(ln.stock_display || 0)}${esc(ln.unit || "公斤")} · 均价 ${fmtMoney(ln.avg_cost || 0)}/${esc(ln.unit || "公斤")}</div>
            <input type="hidden" class="ai-cl-pid" value="${ln.product_id || 0}" />
          </td>
          <td style="width:120px;"><input type="number" min="0" step="any" class="ai-cl-qty ai-cell-inp num" value="${ln.quantity ? fmtNum(ln.quantity) : ""}" placeholder="数量" oninput="aiClarifySplitCalc()" /></td>
          <td style="width:54px;">${esc(ln.unit || "公斤")}</td>
          <td style="width:130px;"><input type="number" min="0" step="any" class="ai-cl-rev ai-cell-inp num" value="${ln.revenue ? fmtNum(ln.revenue) : ""}" placeholder="卖出金额" oninput="aiClarifySplitCalc()" /></td>
          <td class="num mono ai-cl-up" style="width:100px;">${ln.quantity > 0 ? fmtMoney((ln.revenue || 0) / ln.quantity) : "—"}</td>
        </tr>`).join("");
      bodyHtml += `<div class="ai-clarify-card">
        <div class="ai-clarify-head">
          <h4>1. ${esc(qSplit.title || "请确认各商品的数量与卖出金额拆分")}</h4>
          <div class="grow"></div>
          <button type="button" class="btn sm secondary" onclick="aiClarifyQuickSplit('equal')">⚖ 均分</button>
          <button type="button" class="btn sm secondary" onclick="aiClarifyQuickSplit('stock')">📦 按库存比例分</button>
        </div>
        <div class="ai-in-table-wrap"><table class="ai-in-table" style="min-width:560px;">
          <thead><tr><th>商品（当前库存 / 均价）</th><th class="num">卖出数量</th><th>单位</th><th class="num">卖出金额（元）</th><th class="num">折合单价</th></tr></thead>
          <tbody id="aiClarifySplitBody">${splitRows}</tbody>
        </table></div>
        <div class="muted" id="aiClarifySplitSum" style="margin-top:6px;font-size:12px;"></div>
      </div>`;
    }

    if (hasCost) {
      const qCost = qs.find((q) => q.kind === "cost_plan") || {};
      const opts = qCost.options || [];
      const curCm = "auto";
      const batchesHtml = lines.map((ln, idx) => {
        const bs = ln.batches || [];
        return `<div class="ai-batch-group">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <b>${esc(ln.product_name || ln.recognized_name)}（最近入库批次）</b>
            <span class="muted" style="font-size:12px;" id="aiClBatchAvg_${idx}">${bs.length ? "勾选对应批次自动算加权成本" : "暂无历史入库批次，建议改用手填进货价或库存均价"}</span>
          </div>
          ${bs.length
            ? `<div class="ai-batch-list">${bs.map((b, bi) => `
                <label class="ai-batch-item">
                  <input type="checkbox" class="ai-cl-batch" data-li="${idx}" value="${b.id}" ${bi === 0 ? "checked" : ""} onchange="aiClarifyBatchCalc(${idx})" />
                  <span class="mono"><b>${esc(b.code)}</b></span>
                  <span>${esc(b.date)}</span>
                  <span>${fmtNum(b.quantity)}${esc(b.unit)}</span>
                  <span style="color:var(--primary);font-weight:600;">到岸价 ${fmtMoney(b.landed_unit_price)}/${esc(b.display_unit || ln.unit)}</span>
                  ${b.supplier ? `<span class="muted">· ${esc(b.supplier)}</span>` : ""}
                </label>`).join("")}</div>`
            : ""}
        </div>`;
      }).join("");
      const customHtml = lines.map((ln, idx) => `
        <div class="field" style="display:flex;align-items:center;gap:10px;margin-top:8px;">
          <label style="min-width:140px;margin:0;">${esc(ln.product_name || ln.recognized_name)} 进货单价</label>
          <input type="number" min="0" step="any" class="ai-cl-custom" data-li="${idx}" value="${ln.cost_unit_price != null ? ln.cost_unit_price : (ln.avg_cost || "")}" placeholder="元/${esc(ln.unit || "公斤")}" style="width:140px;" />
          <span class="muted" style="font-size:12px;">元/${esc(ln.unit || "公斤")}（当前均价 ${fmtMoney(ln.avg_cost || 0)}）</span>
        </div>`).join("");
      bodyHtml += `<div class="ai-clarify-card">
        <div class="ai-clarify-head"><h4>${hasSplit ? "2. " : ""}${esc(qCost.title || "这批货的成本按哪种方案核算？")}</h4></div>
        <div class="ai-opt-grid">
          ${opts.map((o) => `
            <label class="ai-opt-card${curCm === o.value ? " on" : ""}" data-cm="${esc(o.value)}" onclick="aiClarifyCostModeChanged('${esc(o.value)}')">
              <span class="ai-opt-title"><input type="radio" name="aiClCostMode" value="${esc(o.value)}" ${curCm === o.value ? "checked" : ""} />${esc(o.label)}</span>
              <span class="ai-opt-desc">${esc(o.desc || "")}</span>
            </label>`).join("")}
        </div>
        <div id="aiClarifyBatchesBox" style="display:none;">${batchesHtml}</div>
        <div id="aiClarifyCustomBox" style="display:none;margin-top:8px;padding:10px 12px;border:1px dashed var(--border);border-radius:var(--radius);background:var(--bg-soft);">${customHtml}</div>
      </div>`;
    }
  } else if (isPay) {
    const bills = r.lines || [];
    bodyHtml += `<div class="ai-clarify-banner">
      <span>🤖 <b>AI 已匹配待付款账单</b>${r.keyword ? `（关键词：<b>${esc(r.keyword)}</b>）` : ""}</span>
      ${r.pay_amount ? `<span>· 本次付款参考 <b>${fmtMoney(r.pay_amount)}</b></span>` : ""}
    </div>
    <div class="ai-clarify-card">
      <div class="ai-clarify-head"><h4>请勾选本次要结清核销的账单</h4><div class="grow"></div><span id="aiClarifyBillSum" class="muted"></span></div>
      ${bills.length
        ? `<div class="ai-batch-list" style="max-height:280px;">${bills.map((b) => `
            <label class="ai-batch-item">
              <input type="checkbox" class="ai-cl-bill" value="${esc(b.kind)}:${b.id}" data-amt="${b.unpaid_amount}" ${b.selected ? "checked" : ""} onchange="aiClarifyBillCalc()" />
              <span class="badge">${esc(b.source)}</span>
              <span class="mono"><b>${esc(b.code)}</b></span>
              <span>${esc(b.date)}</span>
              <span style="flex:1;">${esc(b.title)}</span>
              <b style="color:var(--amber);">待付 ${fmtMoney(b.unpaid_amount)}</b>
            </label>`).join("")}</div>`
        : `<div class="empty">当前没有未结清的待付款账单</div>`}
      <div class="field" style="margin-top:10px;display:flex;align-items:center;gap:8px;">
        <label style="margin:0;">本次转账手续费（可选，整批记一笔）</label>
        <input type="number" min="0" step="any" id="aiClPayFee" value="${r.fee ? r.fee : ""}" placeholder="0.00" style="width:120px;" />
        <span class="muted">元</span>
      </div>
    </div>`;
  }

  openModal(`
    <h3>🤖 AI 方案确认与信息补充 <button class="close" onclick="closeModal()">✕</button></h3>
    <p class="hint" style="margin-bottom:10px;">AI 已拆解出你的非结构化描述，但有几项关键口径需要你拍板。选好后系统将精确计算并生成可提交的结构化单据。</p>
    ${bodyHtml}
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn green" onclick="aiApplyClarification()">✨ 应用方案并生成单据</button>
    </div>`);
  $("modalBox").classList.add("wide");
  $("modalBox").classList.remove("ai-table-wide");
  if (isRec) {
    if (qs.some((q) => q.kind === "split")) aiClarifySplitCalc();
    (r.lines || []).forEach((_, idx) => aiClarifyBatchCalc(idx));
  }
  if (isPay) aiClarifyBillCalc();
}

/* ---------- AI 二次转手 / 折让 / 核销 / 复合单据 确认表辅助 ---------- */
function aiRecCalc(i) {
  const tr = aiLineEl(i);
  const ln = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  if (!tr || !ln) return;
  const qty = Math.max(0, parseFloat((tr.querySelector(".ai-rec-qty") || {}).value) || 0);
  const rev = Math.max(0, parseFloat((tr.querySelector(".ai-rec-rev") || {}).value) || 0);
  const cm = (tr.querySelector(".ai-rec-cm") || {}).value || "auto";
  const cuInp = tr.querySelector(".ai-rec-cu");
  const cu = cuInp ? parseFloat(cuInp.value) : NaN;
  const outPrice = qty > 0 ? round2(rev / qty) : 0;
  const upEl = tr.querySelector(".ai-rec-up");
  if (upEl) upEl.textContent = qty > 0 ? fmtMoney(rev / qty) : "—";
  if (cuInp) cuInp.disabled = (cm === "auto");
  const estUp = (cm === "custom" || cm === "batches") && !isNaN(cu) && cu >= 0 ? cu : (+ln.avg_cost || 0);
  const cogs = round2(qty * estUp);
  const profit = round2(rev - cogs);
  const cogsEl = tr.querySelector(".ai-rec-cogs");
  const profEl = tr.querySelector(".ai-rec-prof");
  if (cogsEl) cogsEl.textContent = fmtMoney(cogs);
  if (profEl) {
    profEl.textContent = fmtMoney(profit);
    profEl.style.color = profit >= 0 ? "var(--green)" : "var(--red)";
  }
  ln.quantity = qty;
  ln.revenue = rev;
  ln.out_price = qty > 0 ? +(rev / qty).toFixed(4) : 0;
  ln.cost_mode = cm;
  ln.cost_unit_price = cm === "auto" ? null : (isNaN(cu) ? null : cu);
  ln.est_cogs = cogs;
  ln.est_profit = profit;
  ln.customer = ((tr.querySelector(".ai-rec-cust") || {}).value || "").trim();
  ln.remark = ((tr.querySelector(".ai-rec-rmk") || {}).value || "").trim();
  const dEl = tr.querySelector(".ai-date");
  if (dEl && dEl.value) ln.date = dEl.value;
  aiRecUpdateTotal();
}
function aiRecUpdateTotal() {
  const box = $("aiRecTotal");
  if (!box || !AI_CONFIRM) return;
  const lines = (AI_CONFIRM.lines || []).filter((x) => !x._deleted);
  const sumQ = lines.reduce((a, x) => a + (+x.quantity || 0), 0);
  const sumR = lines.reduce((a, x) => a + (+x.revenue || 0), 0);
  const sumC = lines.reduce((a, x) => a + (+x.est_cogs || 0), 0);
  const sumP = round2(sumR - sumC);
  box.style.display = lines.length ? "" : "none";
  box.innerHTML = `共 <b>${lines.length}</b> 笔二次转手：总数量 <b>${fmtNum(round2(sumQ))}</b> · 总卖出 <b>${fmtMoney(sumR)}</b> · 预计成本 <b>${fmtMoney(sumC)}</b> · <b style="color:${sumP >= 0 ? "var(--green)" : "var(--red)"};">预计毛利 ${fmtMoney(sumP)}</b>`;
}
function aiReopenClarify() {
  if (!AI_CONFIRM) return;
  const r = AI_CONFIRM;
  if (r.type === "recovery") {
    r.status = "need_clarification";
    r.questions = [
      ...((r.lines || []).filter((x) => !x._deleted).length > 1 ? [{ id: "split", kind: "split", title: "调整各商品的数量与卖出金额拆分", total_quantity: r.total_quantity, total_revenue: r.total_revenue }] : []),
      {
        id: "cost_plan", kind: "cost_plan", title: "重新选择成本核算方案",
        options: [
          { value: "auto", label: "① 按当前库存均价 / FIFO 自动结转", desc: "系统按现有库存先进先出自动结转成本" },
          { value: "batches", label: "② 按指定入库批次成本结转", desc: "勾选对应的入库批次，按加权到岸价核算" },
          { value: "custom", label: "③ 手动输入进货单价", desc: "直接填进货单价（元/单位）" },
        ],
      },
    ];
    openAiClarify(r);
  }
}
function aiPaySettleCalc() {
  const cks = [...document.querySelectorAll("#aiLines .ai-ps-ck:checked")];
  const sum = cks.reduce((a, x) => a + (+x.dataset.amt || 0), 0);
  const fee = Math.max(0, parseFloat(($("aiPsFee") || {}).value) || 0);
  const box = $("aiPsTotal");
  if (box) {
    box.style.display = "";
    box.innerHTML = `本次核销 <b>${cks.length}</b> 笔待付款账单，合计结清 <b>${fmtMoney(sum)}</b>${fee > 0 ? ` · 转账手续费 <b>${fmtMoney(fee)}</b>` : ""}`;
  }
}

function openAiConfirm(r) {
  AI_CONFIRM = aiMergeDupLines(r);
  if (r && r.status === "need_clarification" && (r.questions || []).length) {
    openAiClarify(r);
    return;
  }
  const isIn = r.type === "inbound";
  const isStock = r.type === "stocktake";   // 盘点：用识别到的数量覆盖当前库存（不是入/出库）
  const isExp = r.type === "expense";       // 其他收支：日常开支 / 其他收入
  const isRec = r.type === "recovery";      // 二次转手 / 货款回收
  const isDisc = r.type === "discount";     // 线下折让 / 价格优惠
  const isSettle = r.type === "pay_settle"; // 待付款账单核销
  const isMulti = r.type === "multi";       // 一句话复合多类动作
  const docDate = r.date || today();
  // 逐行日期：票据每行各有单据日期时，这里按行显示、可单独修改
  (r.lines || []).forEach((ln) => { ln.date = ln.date || docDate; });
  const dateSet = [...new Set((r.lines || []).map((ln) => ln.date || docDate))].sort();
  const dateHint = dateSet.length > 1
    ? `<span class="badge" style="background:var(--primary-light);color:var(--primary);margin-left:6px;">已按票据逐行取日期：${esc(dateSet[0])} ~ ${esc(dateSet[dateSet.length - 1])}（共 ${dateSet.length} 天）</span>`
    : "";
  const inView = isIn ? aiInViewMode() : "table";
  let seqNo = 0;
  const linesHtml = (r.lines || []).map((ln, i) => {
    // 删除的行只标记不摘除：行上的 data-idx 必须与数组下标一一对应，
    // 否则删过行之后，下面各行再改商品/单位就会取到「下一行」的商品与库存
    if (ln._deleted) return "";
    seqNo++;
    if (isExp) {
      return aiExpRowHtml(ln, i, { docDate, seqNo });
    }
    if (isRec) {
      const cm = ["auto", "batches", "custom"].includes(ln.cost_mode) ? ln.cost_mode : "auto";
      const qty = +ln.quantity || 0;
      const rev = +ln.revenue || 0;
      const up = qty > 0 ? round2(rev / qty) : (+ln.out_price || 0);
      const cu = ln.cost_unit_price != null ? +ln.cost_unit_price : "";
      const estUp = (cm === "custom" || cm === "batches") && cu !== "" ? +cu : (+ln.avg_cost || 0);
      const cogs = round2(qty * estUp);
      const prof = round2(rev - cogs);
      const recSel = `<select class="searchable ai-pid" style="min-width:170px;">${aiProductOptions(ln.product_id || 0, "stock", ln.product_id ? "" : `<option value="0" selected>— 请选商品（${esc(ln.recognized_name || "")}）—</option>`)}</select>`;
      return `<tr class="ai-rec-row" data-idx="${i}">
        <td class="col-no">${seqNo}</td>
        <td class="col-prod">${recSel}${ln.cost_note ? `<div class="muted" style="font-size:11px;margin-top:3px;">${esc(ln.cost_note)}</div>` : ""}</td>
        <td style="min-width:128px;"><input type="date" class="ai-date ai-cell-inp" value="${esc(ln.date || docDate)}" /></td>
        <td style="min-width:84px;"><input type="number" min="0" step="any" class="ai-rec-qty ai-cell-inp num" value="${qty ? fmtNum(qty) : ""}" oninput="aiRecCalc(${i})" /></td>
        <td style="min-width:56px;"><input class="ai-unit ai-cell-inp" value="${esc(ln.unit || "公斤")}" /></td>
        <td class="num mono ai-rec-up" style="min-width:82px;white-space:nowrap;">${qty > 0 ? fmtMoney(rev / qty) : "—"}</td>
        <td style="min-width:92px;"><input type="number" min="0" step="any" class="ai-rec-rev ai-cell-inp num" value="${rev ? fmtNum(rev) : ""}" oninput="aiRecCalc(${i})" /></td>
        <td style="min-width:118px;">
          <select class="ai-rec-cm ai-cell-inp" onchange="aiRecCalc(${i})">
            <option value="auto"${cm === "auto" ? " selected" : ""}>库存FIFO/均价</option>
            <option value="batches"${cm === "batches" ? " selected" : ""}>按批次加权</option>
            <option value="custom"${cm === "custom" ? " selected" : ""}>手填进货价</option>
          </select>
        </td>
        <td style="min-width:88px;"><input type="number" min="0" step="any" class="ai-rec-cu ai-cell-inp num" value="${cu !== "" ? cu : ""}" placeholder="自动" ${cm === "auto" ? "disabled" : ""} oninput="aiRecCalc(${i})" title="锁定进货单价（元/单位）" /></td>
        <td class="num mono ai-rec-cogs" style="min-width:84px;white-space:nowrap;">${fmtMoney(cogs)}</td>
        <td class="num mono ai-rec-prof" style="min-width:84px;white-space:nowrap;font-weight:700;color:${prof >= 0 ? "var(--green)" : "var(--red)"};">${fmtMoney(prof)}</td>
        <td style="min-width:96px;"><input class="ai-rec-cust ai-cell-inp" value="${esc(ln.customer || "")}" placeholder="客户" oninput="aiRecCalc(${i})" /></td>
        <td style="min-width:120px;"><input class="ai-rec-rmk ai-cell-inp" value="${esc(ln.remark || "")}" placeholder="备注" oninput="aiRecCalc(${i})" /></td>
        <td style="width:42px;text-align:center;"><button type="button" class="btn secondary ai-del-ico" onclick="aiDelLine(${i})">🗑</button></td>
      </tr>`;
    }
    if (isDisc) {
      const dSel = `<select class="searchable ai-pid" style="min-width:190px;">${aiProductOptionsWide(ln.product_id || 0, ln.product_id ? "" : `<option value="0" selected>— 请选商品（${esc(ln.recognized_name || "")}）—</option>`)}</select>`;
      return `<tr class="ai-disc-row" data-idx="${i}">
        <td class="col-no">${seqNo}</td>
        <td class="col-prod">${dSel}</td>
        <td style="min-width:130px;"><input type="date" class="ai-date ai-cell-inp" value="${esc(ln.date || docDate)}" /></td>
        <td style="min-width:110px;"><input type="number" min="0" step="any" class="ai-disc-amt ai-cell-inp num" value="${ln.discount_amount ? fmtNum(ln.discount_amount) : ""}" placeholder="折让金额" /></td>
        <td style="min-width:90px;"><input type="number" min="0" step="any" class="ai-disc-qty ai-cell-inp num" value="${ln.qty ? fmtNum(ln.qty) : ""}" placeholder="可选" /></td>
        <td style="min-width:110px;"><input class="ai-disc-cust ai-cell-inp" value="${esc(ln.customer || "")}" placeholder="客户" /></td>
        <td style="min-width:160px;"><input class="ai-disc-rmk ai-cell-inp" value="${esc(ln.remark || "")}" placeholder="折让原因" /></td>
        <td style="width:42px;text-align:center;"><button type="button" class="btn secondary ai-del-ico" onclick="aiDelLine(${i})">🗑</button></td>
      </tr>`;
    }
    if (isSettle) {
      return `<tr class="ai-ps-row" data-idx="${i}">
        <td style="width:36px;text-align:center;"><input type="checkbox" class="ai-ps-ck" value="${esc(ln.kind)}:${ln.id}" data-kind="${esc(ln.kind)}" data-id="${ln.id}" data-amt="${ln.unpaid_amount || 0}" ${ln.selected ? "checked" : ""} onchange="aiPaySettleCalc()" /></td>
        <td><span class="badge">${esc(ln.source || ln.kind)}</span></td>
        <td class="mono"><b>${esc(ln.code || "")}</b></td>
        <td>${esc(ln.date || "")}</td>
        <td>${esc(ln.title || "")}</td>
        <td class="num mono" style="font-weight:700;color:var(--amber);">${fmtMoney(ln.unpaid_amount || 0)}</td>
      </tr>`;
    }
    if (isMulti) {
      return "";
    }
    const cat = (["stock", "order", "pack", "labor"].includes(ln.category) ? ln.category : (isIn ? "stock" : "order"));
    const np = ln.new_product || null;
    let prodSel;
    // 用户在确认框里手动选过别的商品（不在候选里）→ 不能再被候选列表改回去（暂存后重新打开也要保留）
    const manualOutside = ln.product_id && !(ln.candidates || []).some((c) => c.product_id === ln.product_id);
    if (ln.ambiguous && ln.candidates && ln.candidates.length && !manualOutside) {
      // 相似商品：默认选中第一个候选，并在未识别到价格时回填该商品最近一次的录入价
      if (!ln.product_id) ln.product_id = ln.candidates[0].product_id;
      const cur = ln.candidates.find((c) => c.product_id === ln.product_id) || ln.candidates[0];
      if (!(+ln.unit_price) && cur.last_price) { ln.unit_price = cur.last_price; ln.price_defaulted = true; }
      // searchable：和普通下拉一样支持「点击选择 / 输入筛选」（漏了它就只能滚原生下拉，无法输入搜索）
      prodSel = `<select class="searchable ai-pid" style="border-color:var(--amber);" onchange="aiProdChanged(${i})">
          <option value="0">🆕 新建：${esc(ln.recognized_name || ln.product_name || "")}</option>
          ${ln.candidates.map((c) => `<option value="${c.product_id}" ${c.product_id === ln.product_id ? "selected" : ""} data-price="${c.last_price || 0}">〔${({ stock: "库存", order: "订单", pack: "包材", labor: "人工" }[c.category] || "库存")}〕${esc(c.name)}${c.last_price ? `（最近 ${c.last_price}）` : ""}</option>`).join("")}
        </select>`;
    } else if (np && !ln.product_id) {
      // 待新增商品：仅在「确认提交」后才建档，取消不会污染商品资料
      prodSel = `<select class="searchable ai-pid" onchange="aiProdChanged(${i})">${aiProductOptions(0, cat, `<option value="0" selected>🆕 新建：${esc(np.name)}</option>`)}</select>`;
    } else if (np) {
      // 待新增行里用户已经选了已有商品（暂存后重新打开也要保留这个选择）：
      // 正常列出已有商品并选中它，同时保留「🆕 新建」选项，随时可以切回去
      prodSel = `<select class="searchable ai-pid" onchange="aiProdChanged(${i})">${aiProductOptions(ln.product_id, cat, `<option value="0">🆕 新建：${esc(np.name)}</option>`)}</select>`;
    } else if (!isIn && !isStock && !ln.product_id && !ln.category) {
      // AI 没说是什么商品（也没能判断分类）：订单商品与库存大类一起列，选完下面的包材/快递会自动算
      prodSel = `<select class="searchable ai-pid" onchange="aiProdChanged(${i})">${aiProductOptionsWide(ln.product_id, '<option value="0" selected>— 请选择商品（订单 / 库存都在这里）—</option>')}</select>`;
    } else {
      // 已选真实商品、但这一行原本是「待新增 / 相似候选」时，保留一个「🆕 新建」选项，随时能切回去
      const newLabel = np ? np.name : (ln.ambiguous ? (ln.recognized_name || ln.product_name || "") : "");
      const keepNew = (ln.product_id && newLabel) ? `<option value="0">🆕 新建：${esc(newLabel)}</option>` : "";
      const head = ln.product_id ? keepNew : `<option value="0" selected>— 请选择商品 —</option>`;
      prodSel = `<select class="searchable ai-pid" onchange="aiProdChanged(${i})">${aiProductOptions(ln.product_id, cat, head)}</select>`;
    }
    const ambiBadge = ln.ambiguous
      ? '<span class="badge" style="background:#fff3cd;color:#8a6d00;margin-left:6px;">⚠ 相似商品待确认</span>' : "";
    const unitBadge = ln.unit_conflict
      ? '<span class="badge" style="background:#fde2e0;color:#b3261e;margin-left:6px;" title="' + esc(ln.unit_conflict_msg || "") + '">⚠ 单位不一致</span>' : "";
    if (isIn) {
      return inView === "card"
        ? aiInboundCardHtml(ln, i, { cat, prodSel, ambiBadge, unitBadge, np, docDate, seqNo })
        : aiInboundRowHtml(ln, i, { cat, prodSel, ambiBadge, unitBadge, np, docDate, seqNo });
    }
    // 盘点：数量列 = 「实盘数」（直接改成你盘到的数，系统自动算增减量去调整），
    // 单价列换成「当前 → 调整 → 盘点后」；提交时读隐藏的 .ai-qty（增减量，走既有 adjust 接口）
    const counted = ln.stock_counted != null
      ? ln.stock_counted
      : (ln.stock_rel ? +(((ln.stock_before || 0) + (+ln.quantity || 0))).toFixed(4) : ln.quantity);
    const qtyCell = isStock
      ? `<td><input type="number" step="any" class="ai-count" value="${fmtNum(counted)}" style="width:104px;" title="实盘数量（= 盘点后的库存数）：改成你实际盘到的数即可，提交时按「实盘数 − 当前库存」走增减调整" oninput="aiCountChanged(${i})" />
           <input type="hidden" class="ai-qty" value="${fmtNum(ln.stock_adjust || 0)}" /></td>`
      : `<td><input type="number" step="any" class="ai-qty" value="${fmtNum(ln.quantity)}" style="width:90px;" /></td>`;
    const stockCellHtml = `当前 <b>${fmtNum(ln.stock_before || 0)}</b> → 调整 <b>${(ln.stock_adjust || 0) > 0 ? "+" : ""}${fmtNum(ln.stock_adjust || 0)}</b> → 盘点后 <b>${fmtNum(ln.stock_after || 0)}</b> ${esc(ln.stock_unit || ln.unit || "")}`;
    const priceCell = isStock
      ? `<td class="muted ai-stock-cell" style="white-space:nowrap;" title="当前库存 → 调整 → 盘点后">${stockCellHtml}</td>`
      : `<td class="ai-price-cell"><input type="number" step="any" class="ai-price" value="${ln.unit_price ? ln.unit_price : ""}" placeholder="可留空" style="width:100px;" />${ln.price_defaulted ? '<span class="ai-price-badge" style="background:var(--amber-light);color:#8a6d00;margin-left:4px;">已按最近价</span>' : ""}</td>`;
    const payCell = isStock ? "" : `<td>${aiPayHtml(ln, i)}</td>`;
    return `<tr data-idx="${i}">
      <td><select class="ai-cat" onchange="aiCatChanged(${i})" style="width:92px;">${aiCatOptions(cat)}</select></td>
      <td style="min-width:250px;">${prodSel}${aiNewNameHtml(ln)}<div class="ai-badges" style="margin-top:4px;">${ambiBadge}${np && !ln.product_id ? '<span class="badge ai-newbadge" style="background:var(--amber-light);color:#8a6d00;margin-left:6px;">🆕 提交后新增</span>' : ""}</div></td>
      <td><input type="date" class="ai-date" value="${esc(ln.date || docDate)}" style="width:138px;" title="这一行的单据日期（对账单/送货单逐行日期）" /></td>
      ${qtyCell}
      <td><input class="ai-unit" list="aiUnitList-${i}" value="${esc(ln.unit || (ln.matched ? "" : "个"))}" style="width:84px;" title="单位：可下拉选该商品已有单位，也可手填；改动会立即重算库存；未匹配到商品的待新增行若票据没写单位，默认「个」" onchange="aiUnitChanged(${i})" /><datalist id="aiUnitList-${i}">${aiUnitSuggest(ln.product_id, ln.unit)}</datalist>${unitBadge}</td>
      ${priceCell}
      ${payCell}
      <td class="muted ai-hint" style="font-size:12px;min-width:200px;">${esc(ln.hint || "")}</td>
      <td style="white-space:nowrap;"><button class="btn secondary" style="padding:4px 8px;" title="删除这一行" onclick="aiDelLine(${i})">🗑 删除</button></td>
    </tr>`;
  }).join("");
  const invImg = r.image_url
    ? `<div class="ai-invoice"><span class="muted">📎 票据凭证（点击预览）</span><img src="${esc(r.image_url)}" alt="票据" onclick="openAttachmentPreview('${r.image_url}','票据凭证')" /></div>`
    : "";
  // 识别时的「思考过程」也放进确认框，方便回看 AI 是怎么判断的
  const thinkHtml = AI_THINK_TEXT.trim()
    ? `<details class="ai-think-details"><summary>🧠 查看模型原始思考（英文 reasoning，${AI_THINK_TEXT.length} 字，点击展开）</summary>
         <pre>${esc(AI_THINK_TEXT.length > 12000 ? "…（前面内容略）\n" + AI_THINK_TEXT.slice(-12000) : AI_THINK_TEXT)}</pre></details>`
    : "";
  const inBodyHtml = inView === "card"
    ? `<div id="aiLines" class="ai-in-list">${linesHtml || `<div class="empty">未识别到明细</div>`}</div>`
    : `<div class="ai-in-table-wrap"><table class="ai-in-table">
         <thead><tr>
           <th style="text-align:center;">#</th>
           <th>商品</th>
           <th>日期</th>
           <th class="num">数量</th>
           <th>单位</th>
           <th class="num">单价</th>
           <th class="num">货款</th>
           <th class="num" title="正=多付，负=抹零/优惠">金额调整</th>
           <th class="num">运费</th>
           <th class="num">装卸费</th>
           <th class="num">手续费</th>
           <th class="num">应付合计</th>
           <th>付款状态</th>
           <th style="text-align:center;">操作</th>
         </tr></thead>
         <tbody id="aiLines">${linesHtml || `<tr><td colspan="14" class="empty">未识别到明细</td></tr>`}</tbody>
         <tfoot><tr>
           <td colspan="6" style="text-align:right;color:var(--text-secondary);">合计（${seqNo} 行）</td>
           <td class="num mono" id="aiInFootGoods">—</td>
           <td class="num mono" id="aiInFootAdj">—</td>
           <td class="num mono" id="aiInFootFreight">—</td>
           <td class="num mono" id="aiInFootHandling">—</td>
           <td class="num mono" id="aiInFootFee">—</td>
           <td class="num mono" id="aiInFootDue">—</td>
           <td colspan="2" id="aiInFootPay"></td>
         </tr></tfoot>
       </table></div>`;
  const expPresets = [...new Set([...(r.preset_categories || []), ...AI_EXPENSE_PRESETS])];
  const expDatalistHtml = isExp
    ? `<datalist id="aiExpCatList">${expPresets.map((c) => `<option value="${esc(c)}"></option>`).join("")}</datalist>`
    : "";
  const multiHtml = isMulti ? (r.actions || []).map((act, ai) => {
    const tLabel = { inbound: "入库单", outbound: "出库单", expense: "其他收支", stocktake: "盘点调整", recovery: "二次转手", discount: "价格折让", pay_settle: "账单核销" }[act.type] || act.type;
    const rows = (act.lines || []).filter((x) => !x._deleted);
    const itemsPreview = rows.map((x) => {
      if (act.type === "expense") return `${esc(x.category)} ${fmtMoney(x.amount)}${x.remark ? "（" + esc(x.remark) + "）" : ""}`;
      if (act.type === "discount") return `${esc(x.product_name)} 折让 ${fmtMoney(x.discount_amount)}`;
      return `${esc(x.product_name || x.recognized_name)} × ${fmtNum(x.quantity || 0)}${esc(x.unit || "")}${x.unit_price ? " @" + fmtMoney(x.unit_price) : ""}${x.freight ? " +运费" + fmtMoney(x.freight) : ""}`;
    }).join("；");
    return `<div class="ai-multi-sec">
      <div class="ai-multi-head">
        <span class="badge">${ai + 1}. ${tLabel}</span>
        <b>${rows.length} 项</b>
        <span class="muted">日期 ${esc(act.date || docDate)}</span>
      </div>
      <div style="font-size:13px;line-height:1.6;">${itemsPreview || "（无明细）"}</div>
    </div>`;
  }).join("") : "";
  const linesSectionHtml = isMulti
    ? `<div class="ai-in-toolbar"><span><b>复合单据（共 ${(r.actions || []).length} 类操作）</b> · 点下方「确认提交」将按顺序一次写入对应台账</span></div>
       <div id="aiLines">${multiHtml || `<div class="empty">无子操作</div>`}</div>`
    : (isRec
      ? `<div class="ai-in-toolbar">
           <span><b>二次转手 / 次货处理（${seqNo} 笔）</b> · 写入货款回收台账</span>
           <div class="grow"></div>
           <button type="button" class="btn sm secondary" onclick="aiReopenClarify()">🔄 重新调整拆分 / 成本方案</button>
         </div>
         <div class="ai-in-table-wrap"><table class="ai-in-table" style="min-width:1180px;">
           <thead><tr>
             <th style="text-align:center;">#</th><th>商品</th><th>日期</th><th class="num">卖出数量</th><th>单位</th>
             <th class="num">折合单价</th><th class="num">卖出金额</th><th>成本方案</th><th class="num">锁定成本价</th>
             <th class="num">预计成本</th><th class="num">预计毛利</th><th>客户</th><th>备注</th><th style="text-align:center;">操作</th>
           </tr></thead>
           <tbody id="aiLines">${linesHtml || `<tr><td colspan="14" class="empty">无明细</td></tr>`}</tbody>
         </table></div>
         <div id="aiRecTotal" class="ai-in-total" style="display:none;"></div>`
      : (isDisc
        ? `<div class="ai-in-toolbar"><span><b>线下折让 / 价格优惠（${seqNo} 笔）</b> · 不动库存，直接冲减销售收入</span></div>
           <div class="ai-in-table-wrap"><table class="ai-in-table" style="min-width:820px;">
             <thead><tr><th style="text-align:center;">#</th><th>商品</th><th>日期</th><th class="num">折让金额（元）</th><th class="num">涉及数量</th><th>客户</th><th>折让说明</th><th style="text-align:center;">操作</th></tr></thead>
             <tbody id="aiLines">${linesHtml || `<tr><td colspan="8" class="empty">无明细</td></tr>`}</tbody>
           </table></div>`
        : (isSettle
          ? `<div class="ai-in-toolbar">
               <span><b>待付款账单核销</b> · 勾选的账单将标记为「已支付」</span>
               <div class="grow"></div>
               <label style="display:inline-flex;align-items:center;gap:6px;margin:0;">转账手续费 <input type="number" min="0" step="any" id="aiPsFee" value="${r.fee ? r.fee : ""}" placeholder="0.00" style="width:90px;height:28px;" oninput="aiPaySettleCalc()" /> 元</label>
             </div>
             <div class="ai-in-table-wrap"><table class="ai-in-table" style="min-width:700px;">
               <thead><tr><th style="text-align:center;">选</th><th>来源</th><th>单号</th><th>日期</th><th>账单摘要</th><th class="num">待付金额</th></tr></thead>
               <tbody id="aiLines">${linesHtml || `<tr><td colspan="6" class="empty">当前没有未结清账单</td></tr>`}</tbody>
             </table></div>
             <div id="aiPsTotal" class="ai-in-total" style="display:none;"></div>`
          : (isExp
            ? `<div class="ai-in-toolbar">
                 <span><b>其他收支明细（${seqNo} 笔）</b> · 核对后将写入「其他收支」台账</span>
                 <div class="grow"></div>
                 <button type="button" class="btn sm secondary" onclick="aiExpAddLine()">＋ 新增一笔</button>
                 <button type="button" class="btn sm secondary" onclick="aiExpBatchPay('paid')">全部设为已付款</button>
                 <button type="button" class="btn sm secondary" onclick="aiExpBatchPay('unpaid')">全部设为待付款</button>
               </div>
               ${expDatalistHtml}
               <div class="ai-in-table-wrap"><table class="ai-in-table" style="min-width:860px;">
                 <thead><tr>
                   <th style="text-align:center;">#</th>
                   <th>收支</th>
                   <th>费用类型</th>
                   <th>日期</th>
                   <th class="num">金额（元）</th>
                   <th class="num" title="支出金额内包含的转账手续费（备查）">其中手续费</th>
                   <th>付款状态</th>
                   <th>备注说明</th>
                   <th style="text-align:center;">操作</th>
                 </tr></thead>
                 <tbody id="aiLines">${linesHtml || `<tr><td colspan="9" class="empty">未识别到其他收支明细</td></tr>`}</tbody>
               </table></div>
               <div id="aiExpTotal" class="ai-in-total" style="display:none;"></div>`
            : (isIn
              ? `<div class="ai-in-toolbar">
                   <span><b>入库明细（${seqNo} 行）</b></span>
                   <div class="ai-view-seg" title="切换列表视图 / 卡片视图">
                     <button type="button" class="${inView === "table" ? "active" : ""}" onclick="aiInSwitchView('table')">📋 列表视图</button>
                     <button type="button" class="${inView === "card" ? "active" : ""}" onclick="aiInSwitchView('card')">🗂 卡片视图</button>
                   </div>
                   <div class="grow"></div>
                   <button type="button" class="btn sm secondary" onclick="aiInBatchPay('paid')">全部设为已付款</button>
                   <button type="button" class="btn sm secondary" onclick="aiInBatchPay('unpaid')">全部设为待付款</button>
                 </div>
                 ${inBodyHtml}
                 <div id="aiInTotal" class="ai-in-total" style="display:none;"></div>`
              : `<div class="table-wrap"><table>
                   <thead><tr><th>分类</th><th>商品</th><th>日期</th><th>${isStock ? "实盘数" : "数量"}</th><th>单位</th><th>${isStock ? "当前 → 调整 → 盘点后" : "售价"}</th>${isStock ? "" : "<th>付款</th>"}<th>说明</th><th>操作</th></tr></thead>
                   <tbody id="aiLines">${linesHtml || `<tr><td colspan="${isStock ? 8 : 9}" class="empty">未识别到明细</td></tr>`}</tbody>
                 </table></div>`)))));
  const modalTitle = {
    expense: "其他收支", stocktake: "盘点（调整库存）", inbound: "入库", outbound: "出库",
    recovery: "二次转手 / 货款回收", discount: "价格折让", pay_settle: "待付款账单核销", multi: "复合单据（多类操作）",
  }[r.type] || "入库";
  const hideParty = isStock || isExp || isSettle || isMulti;
  openModal(`
    <h3>确认${modalTitle} <button class="close" onclick="closeModal()">✕</button></h3>
    ${invImg}
    ${r.review ? renderExpertReviewHtml(r.review, { collapsible: false }) : ""}
    <p class="hint" style="margin-bottom:12px;">已自动识别以下内容，请核对（可修改/可删除行）后提交；🆕 标记的商品为新物品，点「确认提交」后才会新增商品档案（取消不会创建）。<b>付款状态会按票据上的「赊欠 / 应付 / 未付 / 部分付款」自动识别</b>（未识别到赊欠等字样时默认已付款），也可逐行调整。</p>
    ${thinkHtml}
    <div class="form-grid">
      <div class="field"><label>业务类型</label><select id="aiType" onchange="aiTypeChanged()" ${(isRec || isDisc || isSettle || isMulti) ? "disabled" : ""}>
        <option value="inbound" ${r.type === "inbound" ? "selected" : ""}>入库（进货 / 商品运费）</option>
        <option value="outbound" ${r.type === "outbound" ? "selected" : ""}>出库（销售）</option>
        <option value="stocktake" ${isStock ? "selected" : ""}>盘点（增减调整库存）</option>
        <option value="expense" ${isExp ? "selected" : ""}>其他收支（日常开支 / 其他收入）</option>
        ${isRec ? `<option value="recovery" selected>二次转手 / 货款回收</option>` : ""}
        ${isDisc ? `<option value="discount" selected>价格折让 / 优惠</option>` : ""}
        ${isSettle ? `<option value="pay_settle" selected>待付款账单核销</option>` : ""}
        ${isMulti ? `<option value="multi" selected>复合单据（多类操作）</option>` : ""}
      </select></div>
      <div class="field"><label>整单日期</label>
        <input type="date" id="aiDate" value="${esc(docDate)}" />${dateHint}
        ${isMulti || isSettle ? "" : `<button class="btn-link" style="font-size:12px;margin-left:6px;" onclick="aiApplyDateAll()">应用到所有行</button>`}
      </div>
      ${hideParty ? "" : `<div class="field"><label>${isIn ? "供应商" : "客户"}</label><input id="aiParty" value="${esc(isIn ? r.supplier : r.customer)}" /></div>`}
      <div class="field"><label>备注（可贴票据/照片）</label>
        <textarea id="aiRemark" rows="1" placeholder="可选；可直接 Ctrl+V 粘贴图片" onpaste="pasteRemarkFiles('aiRemark', event)"></textarea>
        <div class="attach-bar">
          <button type="button" class="btn sm secondary" onclick="$('aiRemarkFile').click()"><svg class="ic"><use href="#i-paperclip"/></svg> 图片 / 附件</button>
          <span class="attach-tip">识别到的票据也会显示在这里，可再加图</span>
          <input type="file" id="aiRemarkFile" multiple style="display:none;" onchange="uploadRemarkFiles('aiRemark', this)" />
        </div>
        <div class="attach-list" id="aiRemarkFiles"></div>
      </div>
    </div>
    ${linesSectionHtml}
    ${aiChargeWrapHtml(r)}
    <div class="ai-followup">
      <h4 class="block-title" style="margin:0 0 6px;">🤖 识别得不对？跟 AI 说一句，让它重新识别</h4>
      <div class="row" style="gap:8px;align-items:flex-start;">
        <textarea id="aiFollowText" rows="1" style="flex:1;min-width:220px;"
          placeholder="例如：这单是赊欠未付款 ｜ 运费50元，抹零7元 ｜ 草莓番茄运费改为120 ｜ 场租改成待付款"></textarea>
        <button class="btn" id="aiFollowBtn" onclick="aiFollowup()">让 AI 重认</button>
      </div>
      <div class="field-hint" id="aiFollowStage">会在原来的文字 / 票据基础上，按你的要求重新识别，结果直接更新到这条待办；可以连续追问多次。</div>
      ${aiFollowHistoryHtml()}
    </div>
    <div class="modal-foot">
      <span class="muted" style="margin-right:auto;">改完可先点「暂存修改」；直接关掉也会自动暂存，中途离开 / 刷新都不会丢</span>
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn" onclick="aiSaveDraft(false)">💾 暂存修改</button>
      <button class="btn green" onclick="aiSubmit()">✓ 确认提交</button>
    </div>`);
  $("modalBox").classList.add("wide");   // 明细列多，弹窗放宽，避免信息被挤没
  $("modalBox").classList.toggle("ai-table-wide", (isIn && inView === "table") || isExp || isRec || isDisc);
  setRemarkValue("aiRemark", r.remark);  // 备注里的 /uploads/xxx（如识别票据）拆成可点开的附件标签
  if (isIn) aiLineEls().forEach((el) => aiInCalc(+el.dataset.idx));
  if (isExp) aiExpUpdateTotal();
  if (isRec) aiRecUpdateTotal();
  if (isSettle) aiPaySettleCalc();
  if (r.type === "outbound") aiSettleRecalc();   // 出库：算好「实收金额」给用户核对（含包材/快递/固定成本）
  // 盘点行按「当前库存」重新刷一遍（暂存/重新打开时库存可能已变，避免显示过期对比）
  if (isStock) setTimeout(() => {
    aiLineEls().forEach((tr) => aiStockRefresh(+tr.dataset.idx));
  }, 40);
  // 打开后兜底补价：已命中商品但单价为空的行，自动带出最近录入价（票据自带的价不动；其他收支/二次转手/折让/核销/复合不补价）
  if (isIn || r.type === "outbound") setTimeout(() => aiFillMissingPrices(), 60);
}
/* ---------- AI 出库：关联结算（包材/快递）+ 固定成本 + 实收金额 ----------
   只说了商品名（甚至没说商品）也能出库：包材/快递按服务端口径自动算出来核对；
   「工时、胶带」这类不好量化的项目不要求建商品，直接汇总进「固定成本」，金额写进备注，
   这样对着结算表（货价 + 各项 = 合计金额）一眼就能核完再提交。 */
const AI_SETTLE_LABELS = { material: "包材", labor: "人工", express: "快递费", fee: "固定成本" };

function aiSettleCatsOf(r) {
  // AI 出库也是手动单（客户随货款付回包材/人工/快递费），没识别到口径时兜底全勾
  const cats = String((r || {}).settle_cats || "").split(",").filter(Boolean);
  return cats.length ? cats : ["material", "labor", "express"];
}
/** 当前「按金额记」的固定成本项：确认框开着时以表格里用户改过的为准，否则用识别结果 */
function aiFeeItems() {
  const rows = document.querySelectorAll("#aiChargeBody tr[data-ci]");
  if (rows.length) {
    const out = [];
    rows.forEach((tr) => {
      if (tr.querySelector(".ai-ch-kind").value !== "fee") return;
      const amt = parseFloat(tr.querySelector(".ai-ch-amt").value) || 0;
      if (amt > 0) out.push({ name: tr.querySelector(".ai-ch-name").value.trim() || "固定成本", amount: amt });
    });
    return out;
  }
  return ((AI_CONFIRM && AI_CONFIRM.charges) || []).filter((c) => c.kind === "fee" && (+c.amount || 0) > 0);
}
/** 固定成本明细（工时/胶带…）文本 + 合计 */
function aiChargeFeeNote() {
  const items = aiFeeItems();
  const sum = Math.round(items.reduce((a, c) => a + (+c.amount || 0), 0) * 100) / 100;
  return {
    text: items.map((c) => `${c.name} ${fmtMoney(+c.amount)}`).join("、"),
    sum,
  };
}
/** 固定成本写进备注（用户要求「备注清楚金额」） */
function aiChargeRemark() {
  const items = aiFeeItems();
  const sum = Math.round(items.reduce((a, c) => a + (+c.amount || 0), 0) * 100) / 100;
  if (sum <= 0) return "";
  return `【包材人工固定成本】${items.map((c) => `${c.name} ${fmtMoney(+c.amount)}`).join("、")}（合计 ${fmtMoney(sum)}）`;
}
function aiSettleChecked(box) {
  return [...(box || document).querySelectorAll(".ai-settle:checked")].map((x) => x.value);
}
/** 固定成本合计（确认框里以表格为准） */
function aiFeeSum() {
  return Math.round(aiFeeItems().reduce((a, c) => a + (+c.amount || 0), 0) * 100) / 100;
}
function aiSettleBoxes(cats) {
  return Object.keys(AI_SETTLE_LABELS).map((k) => `<label class="field-inline" style="display:inline-flex;align-items:center;gap:6px;">
      <input type="checkbox" class="ai-settle" value="${k}" ${cats.includes(k) ? "checked" : ""} onchange="aiSettleRecalc()" /> ${AI_SETTLE_LABELS[k]}
    </label>`).join("");
}
/** 关联结算区块（出库才有）；preview 由服务端算好，改了商品/数量点「重算」即可 */
function aiChargeWrapHtml(r) {
  if (!r || r.type !== "outbound") return "";
  return `<div id="aiChargeWrap">${aiChargeHtml(r)}</div>`;
}
/** 费用项「记到哪」的可选项（用户可改，改完点重算/直接提交按新口径算） */
const AI_CHARGE_KINDS = [
  ["pack", "包材 / 耗材"], ["labor", "人工"], ["express", "快递费"], ["fee", "固定成本（按金额）"],
];
/** 某个商品能挂到「包材/人工」里的候选：先给识别候选，再给同类商品 */
function aiChargeProdOptions(c, kind) {
  const want = kind === "labor" ? "labor" : "pack";
  const list = [];
  const seen = new Set();
  const push = (p) => { if (p && !seen.has(p.id)) { seen.add(p.id); list.push(p); } };
  (c.candidates || []).forEach((x) => push(PRODUCTS.find((p) => p.id === x.product_id)));
  PRODUCTS.filter((p) => p.is_active).forEach((p) => { if (aiProductsByCat(want).some((x) => x.id === p.id)) push(p); });
  return list.map((p) => {
    const du = p.default_unit || p.base_unit || "";
    const cost = (p.avg_cost || p.unit_cost || 0) * ((p.conversions || {})[du] || 1);
    return `<option value="${p.id}" ${p.id === (c.product_id || 0) ? "selected" : ""}>〔${({ stock: "库存", order: "订单", pack: "包材", labor: "人工" }[aiProductCat(p)] || "其他")}〕${esc(p.name)}${cost ? `（${fmtNum(cost)}/${esc(du)}）` : ""}</option>`;
  }).join("");
}
function aiProductCat(p) {
  const c = (p.category || "").trim();
  if (c === "人工" || /打包$/.test(p.name || "")) return "labor";
  if (["包材", "耗材", "包装"].includes(c)) return "pack";
  if (c === "快递") return "express";
  return p.product_type === "order" ? "order" : "stock";
}
/** 一行费用项：项目名 / 记到哪 / 商品（可改） / 单位 / 数量 / 金额 / 删除
 *  工时不强制选商品 —— 记到哪选「固定成本」就按金额记，并写进备注。 */
function aiChargeRowHtml(c, i) {
  const kind = c.kind || "fee";
  const needProd = kind === "pack" || kind === "labor";
  const kindSel = `<select class="ai-ch-kind" onchange="aiChargeKind(${i}, this)">` +
    AI_CHARGE_KINDS.map(([v, t]) => `<option value="${v}" ${v === kind ? "selected" : ""}>${t}</option>`).join("") + `</select>`;
  const prodSel = needProd
    ? `<select class="searchable ai-ch-pid" onchange="aiChargeProd(${i}, this)">
         <option value="0" ${c.product_id ? "" : "selected"}>— 选商品 —</option>${aiChargeProdOptions(c, kind)}
       </select>`
    : `<span class="muted" style="font-size:12px;">${kind === "express" ? "按下面的金额记快递费" : "按金额记进固定成本"}</span>`;
  const est = c.qty_est ? `<span class="badge" style="background:var(--amber-light);color:#8a6d00;margin-left:4px;" title="结算表只给了金额，按 ${fmtNum(c.unit_cost)} / ${esc(c.unit)} 反推数量；金额仍按结算表记">按金额反推</span>` : "";
  return `<tr data-ci="${i}">
    <td><input class="ai-ch-name" value="${esc(c.name || "")}" style="width:110px;" oninput="aiChargeTouch()" /></td>
    <td>${kindSel}</td>
    <td style="min-width:190px;">${prodSel}</td>
    <td><input class="ai-ch-unit" value="${esc(c.unit || "")}" style="width:64px;" ${needProd ? "" : "disabled"} /></td>
    <td><input class="ai-ch-qty" type="number" step="any" value="${c.quantity ? fmtNum(c.quantity) : ""}" placeholder="—" style="width:80px;" ${needProd ? "" : "disabled"} oninput="aiChargeTouch()" />${est}</td>
    <td><input class="ai-ch-amt" type="number" step="any" min="0" value="${c.amount ? fmtNum(c.amount) : ""}" style="width:88px;" oninput="aiChargeTouch()" /></td>
    <td><button type="button" class="btn sm danger" title="删除这一项" onclick="aiChargeDel(${i})">✕</button></td>
  </tr>`;
}
function aiChargeHtml(r) {
  const cats = aiSettleCatsOf(r);
  const charges = r.charges || [];
  const feeSum = Math.round(charges.filter((c) => c.kind === "fee").reduce((a, c) => a + (+c.amount || 0), 0) * 100) / 100;
  const feeNote = aiChargeFeeNote();
  const auto = (r.pack_lines || []).filter((p) => p.source !== "识别");
  const autoHtml = auto.map((p) => `<tr>
      <td>${esc(p.product_name)} <span class="badge pack">自动</span></td>
      <td>${esc(p.unit)}</td><td class="num mono">${fmtNum(p.quantity)}</td>
      <td class="num mono">${fmtMoney(p.amount)}</td>
      <td class="muted" style="font-size:12px;">${esc(AI_SETTLE_LABELS[p.settle_cat] || "其他")}</td>
    </tr>`).join("");
  const rowsHtml = charges.map((c, i) => aiChargeRowHtml(c, i)).join("");
  return `<h4 class="block-title" style="margin-top:14px;">包材 / 人工 / 快递（识别到的费用项，可改）<span class="muted" style="font-weight:normal;font-size:12px;">· 商品没挂对就在下拉里改，工时/胶带改成「固定成本」按金额记</span></h4>
    <div id="aiPreviewHint" class="alert ${r.preview ? "ok" : "warn"}" style="margin:6px 0;${r.preview_hint ? "" : "display:none;"}">${esc(r.preview_hint || "")}</div>
    ${rowsHtml
      ? `<div class="table-wrap"><table><thead><tr><th>项目</th><th>记到哪</th><th>商品（可改）</th><th>单位</th><th class="num">数量</th><th class="num">金额</th><th></th></tr></thead><tbody id="aiChargeBody">${rowsHtml}</tbody></table></div>`
      : `<div class="muted" style="margin:6px 0;">没识别到费用项（气泡膜、泡沫箱这类可点下面「＋ 添加」手动加）。</div>`}
    <div class="toolbar" style="margin:8px 0;">
      <button type="button" class="btn sm secondary" onclick="aiChargeAdd()">＋ 添加包材 / 人工</button>
      <button type="button" class="btn sm secondary" onclick="aiChargesRefresh()">🔄 重算（改完商品/数量点一下）</button>
      <span class="muted">固定成本合计 <b id="aiFeeSum">${fmtMoney(feeSum)}</b>${feeNote.text ? `（${esc(feeNote.text)}）` : ""}</span>
    </div>
    <h4 class="block-title">商品包装清单自动带出 / 按重量算的快递费</h4>
    <div class="table-wrap"><table><thead><tr><th>项目</th><th>单位</th><th class="num">数量</th><th class="num">金额</th><th>归属</th></tr></thead>
      <tbody id="aiAutoPackBody">${autoHtml || `<tr><td colspan="5" class="muted">无（该商品没有包装清单，也没有自动快递费）</td></tr>`}</tbody></table></div>
    <div class="form-grid" style="margin-top:10px;">
      <div class="field"><label>实收金额包含（客户随货款一起付的）</label>
        <div class="toolbar" style="margin:0;flex-wrap:wrap;gap:12px;">${aiSettleBoxes(cats)}</div>
        <div class="field-hint">勾了才计入「实收金额」与报表收入；包材/快递成本照旧结转，毛利不会被吃掉</div>
      </div>
      <div class="field"><label>金额核对</label><span id="aiChargeSum"></span></div>
    </div>`;
}
/** 收集费用项表里（用户改过）的内容：重算与提交都按这个走 */
function aiChargePick() {
  const rows = [];
  document.querySelectorAll("#aiChargeBody tr[data-ci]").forEach((tr) => {
    const i = +tr.dataset.ci;
    const base = ((AI_CONFIRM && AI_CONFIRM.charges) || [])[i] || {};
    const kind = tr.querySelector(".ai-ch-kind").value;
    const pid = +(tr.querySelector(".ai-ch-pid")?.value || 0);
    rows.push({
      name: tr.querySelector(".ai-ch-name").value.trim() || base.name || "",
      kind,
      product_id: pid,
      unit: (tr.querySelector(".ai-ch-unit").value || "").trim(),
      quantity: parseFloat(tr.querySelector(".ai-ch-qty").value) || 0,
      amount: parseFloat(tr.querySelector(".ai-ch-amt").value) || 0,
    });
  });
  return rows.filter((c) => c.name && (c.amount > 0 || c.quantity > 0));
}
/** 切换「记到哪」：换商品/单位/数量列显隐；改成固定成本就按金额记 */
function aiChargeKind(i, sel) {
  const c = ((AI_CONFIRM && AI_CONFIRM.charges) || [])[i];
  if (!c) return;
  c.kind = sel.value;
  if (c.kind !== "pack" && c.kind !== "labor") { c.product_id = 0; }
  aiChargeRender();
}
function aiChargeProd(i, sel) {
  const c = ((AI_CONFIRM && AI_CONFIRM.charges) || [])[i];
  if (!c) return;
  c.product_id = +sel.value || 0;
  const p = PRODUCTS.find((x) => x.id === c.product_id);
  if (p) { c.unit = p.default_unit || p.base_unit || c.unit || ""; c.product_name = p.name; }
  aiChargeRender();
}
function aiChargeDel(i) {
  const r = AI_CONFIRM || {};
  const list = (r.charges || []).slice();
  list.splice(i, 1);
  r.charges = list;
  aiChargeRender();
}
function aiChargeAdd() {
  const r = AI_CONFIRM || {};
  const list = (r.charges || []).slice();
  list.push({ name: "", kind: "pack", product_id: 0, unit: "", quantity: 0, amount: 0, candidates: [] });
  r.charges = list;
  aiChargeRender();
}
/** 重绘费用项表（保持已填内容），并刷新金额核对 */
function aiChargeRender() {
  const r = AI_CONFIRM || {};
  if ($("aiChargeBody")) {
    $("aiChargeBody").innerHTML = (r.charges || []).map((c, i) => aiChargeRowHtml(c, i)).join("");
    bindSearchable($("aiChargeBody"));
  }
  if ($("aiFeeSum")) $("aiFeeSum").textContent = fmtMoney(aiFeeSum());
  aiSettleRecalc();
}
/** 把当前勾选/固定成本代入，算「实收金额 / 毛利」给用户核对（口径与后端一致） */
function aiSettleRecalc() {
  const r = AI_CONFIRM || {};
  const pv = r.preview || {};
  const cats = aiSettleChecked();
  const fee = aiFeeSum();
  let settle = 0;
  (r.pack_lines || []).forEach((p) => { if (cats.includes(p.settle_cat)) settle += (+p.amount || 0); });
  if (cats.includes("fee")) settle += fee;
  settle = Math.round(settle * 100) / 100;
  const amount = +pv.amount || 0, cogs = +pv.cogs || 0;
  const el = $("aiChargeSum");
  if (!el) return;
  if (!r.preview) { el.textContent = ""; return; }
  el.innerHTML = `货价 ${fmtMoney(amount)} ＋ 代收 ${fmtMoney(settle)} = <b>实收 ${fmtMoney(amount + settle)}</b>`
    + ` · 结转成本 ${fmtMoney(cogs)} · <b style="color:${amount + settle - cogs >= 0 ? "var(--green)" : "var(--red)"}">毛利 ${fmtMoney(amount + settle - cogs)}</b>`;
}
/** 收集确认框里的出库行（供重算 / 提交） */
function aiOutboundLines() {
  return [...document.querySelectorAll("#aiLines tr[data-idx]")].map((tr) => {
    const idx = +tr.dataset.idx;
    const line = ((AI_CONFIRM && AI_CONFIRM.lines) || [])[idx] || {};
    const priceEl = tr.querySelector(".ai-price");
    return {
      product_id: +tr.querySelector(".ai-pid").value || 0,
      product_name: line.product_name || line.recognized_name || "",
      unit: tr.querySelector(".ai-unit").value.trim(),
      quantity: parseFloat(tr.querySelector(".ai-qty").value) || 0,
      unit_price: priceEl ? (parseFloat(priceEl.value) || 0) : (+line.unit_price || 0),
      _deleted: false,
    };
  }).filter((l) => l.product_id || l.product_name);
}
/** 商品/数量/费用项改过以后重算包材/快递/固定成本/实收金额（服务端口径）。
 *  keepRows=true 时保留用户正在编辑的费用项行（只刷新自动带出的行与金额），避免打字时被重绘打断。 */
async function aiChargesRefresh(keepRows) {
  const r = AI_CONFIRM || {};
  if (!r || r.type !== "outbound") return;
  try {
    const rows = document.querySelectorAll("#aiChargeBody tr[data-ci]").length ? aiChargePick() : (r.charges || []);
    const d = await api("/api/ai/outbound-preview", "POST", {
      lines: aiOutboundLines(),
      charges: rows,
    });
    Object.assign(r, {
      pack_lines: d.pack_lines || [], preview: d.preview || null, preview_hint: d.preview_hint || "",
      fee_total: d.fee_total || 0, settle_cats: d.settle_cats || "", extra_pack_lines: d.extra_pack_lines || [],
      auto_express: d.auto_express !== false,
      charges: (d.charges || []).length ? d.charges : (r.charges || []),
    });
    if (keepRows) {
      // 只刷新「自动带出」的表与金额，费用项行保持用户输入不动
      const auto = (r.pack_lines || []).filter((p) => p.source !== "识别");
      if ($("aiAutoPackBody")) {
        $("aiAutoPackBody").innerHTML = auto.length ? auto.map((p) => `<tr>
            <td>${esc(p.product_name)} <span class="badge pack">自动</span></td>
            <td>${esc(p.unit)}</td><td class="num mono">${fmtNum(p.quantity)}</td>
            <td class="num mono">${fmtMoney(p.amount)}</td>
            <td class="muted" style="font-size:12px;">${esc(AI_SETTLE_LABELS[p.settle_cat] || "其他")}</td>
          </tr>`).join("") : `<tr><td colspan="5" class="muted">无（该商品没有包装清单，也没有自动快递费）</td></tr>`;
      }
      if ($("aiFeeSum")) $("aiFeeSum").textContent = fmtMoney(aiFeeSum());
      if ($("aiPreviewHint")) {
        $("aiPreviewHint").innerHTML = esc(r.preview_hint || "");
        $("aiPreviewHint").style.display = r.preview_hint ? "" : "none";
      }
      aiSettleRecalc();
    } else if ($("aiChargeWrap")) {
      $("aiChargeWrap").innerHTML = aiChargeHtml(r);
      bindSearchable($("aiChargeWrap"));
      aiSettleRecalc();
    }
    if ((d.warnings || []).length) toast("⚠ " + d.warnings.join("；"), 3600);
  } catch (e) { toast("重算失败：" + e.message); }
}
/** 费用项输入变化：防抖重算（保留正在编辑的行） */
let AI_CHARGE_TIMER = null;
function aiChargeTouch() {
  clearTimeout(AI_CHARGE_TIMER);
  AI_CHARGE_TIMER = setTimeout(() => aiChargesRefresh(true), 600);
}
/** 从识别结果取提交用的附加项（待办页批量提交也用这套口径）。
 *  注意：提交要带上完整结算清单（商品包装清单自动带出的 + 识别到的），
 *  因为一旦传了 pack_lines，后端就不再自动补商品包装清单了；
 *  自动算出来的「快递费」行不传（后端按整单毛重自己结算），识别到的运费则按金额传。 */
function aiChargesFromResult(r) {
  if (!r || r.type !== "outbound") return null;
  // 商品包装清单自动带出的行（服务端会重新算，但要一起传，否则不再自动补）
  const auto = (r.pack_lines || [])
    .filter((p) => p.source !== "识别")
    .map((p) => ({ product_id: p.product_id, unit: p.unit, quantity: p.quantity, cogs: null }));
  // 识别/用户改过的项目（含按金额反推数量的：用服务端算好的显式成本，金额与结算表一致）
  const extra = (r.extra_pack_lines || []).map((p) => ({
    product_id: p.product_id, unit: p.unit, quantity: p.quantity,
    cogs: p.cogs != null ? p.cogs : null,
  }));
  const packs = [...auto, ...extra];
  return {
    pack_lines: packs,
    fee_total: +r.fee_total || 0,
    settle_cats: aiSettleCatsOf(r).join(","),
    auto_express: r.auto_express !== false,
    remark: aiChargeRemark(),
  };
}
/** 确认框里收集提交用的附加项（用户可能改过勾选） */
function aiChargesFromModal() {
  const r = AI_CONFIRM || {};
  if (!r || r.type !== "outbound") return null;
  const base = aiChargesFromResult(r);
  if (!base) return null;
  base.fee_total = aiFeeSum();   // 固定成本 = 费用项里「记到哪=固定成本」的那些之和（与备注一致）
  const cats = aiSettleChecked();
  base.settle_cats = Object.keys(AI_SETTLE_LABELS).filter((k) => cats.includes(k)).join(",");
  return base;
}

/** 当前确认框对应的那条队列待办（暂存 / 提交标记用） */
function aiCurrentJob() {
  if (AI_QUEUE_CURRENT) {
    const j = AI_QUEUE.find((x) => x.id === AI_QUEUE_CURRENT);
    if (j) return j;
  }
  return AI_QUEUE.find((x) => x.result && x.result === AI_CONFIRM) || null;
}
/** 把当前确认框里的所有编辑同步回 AI_CONFIRM（暂存 / 追问 / 切换业务类型共用） */
function aiSyncModalToConfirm() {
  const body = $("aiLines");
  const typeSel = $("aiType");
  if (!AI_CONFIRM || !body || !typeSel) return false;
  aiLineEls().forEach((tr) => {
    const ln = (AI_CONFIRM.lines || [])[+tr.dataset.idx];
    if (!ln) return;
    if (tr.classList.contains("ai-exp-row")) {
      const kind = (tr.querySelector(".ai-exp-kind") || {}).value === "income" ? "income" : "expense";
      ln.kind = kind;
      ln.category = ((tr.querySelector(".ai-exp-cat") || {}).value || "").trim();
      const dEl = tr.querySelector(".ai-date");
      if (dEl && dEl.value) ln.date = dEl.value;
      ln.amount = round2(Math.max(0, parseFloat((tr.querySelector(".ai-exp-amt") || {}).value) || 0));
      ln.fee = kind === "income" ? 0 : round2(Math.max(0, parseFloat((tr.querySelector(".ai-exp-fee") || {}).value) || 0));
      const pSel = tr.querySelector(".ai-pay-sel");
      ln.pay_status = kind === "income" ? "paid" : ((pSel && pSel.value === "unpaid") ? "unpaid" : "paid");
      ln.paid = ln.pay_status === "paid";
      ln.remark = ((tr.querySelector(".ai-exp-remark") || {}).value || "").trim();
      return;
    }
    if (tr.classList.contains("ai-rec-row")) {
      ln.product_id = +(tr.querySelector(".ai-pid") || {}).value || 0;
      const dEl = tr.querySelector(".ai-date");
      if (dEl && dEl.value) ln.date = dEl.value;
      ln.quantity = Math.max(0, parseFloat((tr.querySelector(".ai-rec-qty") || {}).value) || 0);
      ln.unit = ((tr.querySelector(".ai-unit") || {}).value || ln.unit || "公斤").trim();
      ln.revenue = round2(Math.max(0, parseFloat((tr.querySelector(".ai-rec-rev") || {}).value) || 0));
      ln.out_price = ln.quantity > 0 ? +(ln.revenue / ln.quantity).toFixed(4) : 0;
      ln.cost_mode = (tr.querySelector(".ai-rec-cm") || {}).value || "auto";
      const cu = parseFloat((tr.querySelector(".ai-rec-cu") || {}).value);
      ln.cost_unit_price = ln.cost_mode === "auto" ? null : (isNaN(cu) ? null : cu);
      ln.customer = ((tr.querySelector(".ai-rec-cust") || {}).value || "").trim();
      ln.remark = ((tr.querySelector(".ai-rec-rmk") || {}).value || "").trim();
      return;
    }
    if (tr.classList.contains("ai-disc-row")) {
      ln.product_id = +(tr.querySelector(".ai-pid") || {}).value || 0;
      const dEl = tr.querySelector(".ai-date");
      if (dEl && dEl.value) ln.date = dEl.value;
      ln.discount_amount = round2(Math.max(0, parseFloat((tr.querySelector(".ai-disc-amt") || {}).value) || 0));
      ln.qty = Math.max(0, parseFloat((tr.querySelector(".ai-disc-qty") || {}).value) || 0);
      ln.customer = ((tr.querySelector(".ai-disc-cust") || {}).value || "").trim();
      ln.remark = ((tr.querySelector(".ai-disc-rmk") || {}).value || "").trim();
      return;
    }
    if (tr.classList.contains("ai-ps-row")) {
      const ck = tr.querySelector(".ai-ps-ck");
      ln.selected = !!(ck && ck.checked);
      return;
    }
    ln.product_id = +tr.querySelector(".ai-pid").value || 0;
    const catEl = tr.querySelector(".ai-cat");
    if (catEl) ln.category = catEl.value;
    const dateEl = tr.querySelector(".ai-date");
    if (dateEl && dateEl.value) ln.date = dateEl.value;
    const unitEl = tr.querySelector(".ai-unit");
    if (unitEl && unitEl.value.trim()) ln.unit = unitEl.value.trim();
    const countEl = tr.querySelector(".ai-count");      // 盘点：实盘数（可改）
    if (countEl) {
      const v = parseFloat(countEl.value);
      ln.stock_count_cleared = (countEl.value.trim() === "" || isNaN(v));
      ln.stock_counted = ln.stock_count_cleared ? null : v;
      if (!ln.stock_count_cleared) ln.stock_rel = false;
      const hid = tr.querySelector(".ai-qty");
      const d = hid ? parseFloat(hid.value) : NaN;
      ln.stock_adjust = isNaN(d) ? 0 : d;
    } else {
      const q = tr.querySelector(".ai-qty");
      if (q) ln.quantity = parseFloat(q.value) || 0;
    }
    const priceEl = tr.querySelector(".ai-price");
    if (priceEl) ln.unit_price = priceEl.value.trim() === "" ? 0 : (parseFloat(priceEl.value) || 0);
    // 付款状态（入库列表下拉 / 入库卡片三态单选 / 出库开关）与入库附加费用
    const paySel = tr.querySelector(".ai-pay-sel");
    const payRadio = tr.querySelector(".ai-pay-radio:checked");
    if (paySel || payRadio) {
      ln.pay_status = (paySel ? paySel.value : payRadio.value) || "paid";
      ln.paid = ln.pay_status === "paid";
      const ppPaid = tr.querySelector(".ai-pp-paid");
      ln.paid_amount = ln.pay_status === "partial" && ppPaid ? (parseFloat(ppPaid.value) || 0) : 0;
    } else {
      const payEl = tr.querySelector(".ai-sw-in");
      if (payEl) {
        ln.paid = !!payEl.checked;
        ln.pay_status = ln.paid ? "paid" : "unpaid";
        ln.paid_amount = 0;
      }
    }
    const adjEl = tr.querySelector(".ai-adjust");
    if (adjEl) ln.adjust_amount = parseFloat(adjEl.value) || 0;
    const frEl = tr.querySelector(".ai-freight");
    if (frEl) ln.freight = Math.max(0, parseFloat(frEl.value) || 0);
    const hdEl = tr.querySelector(".ai-handling");
    if (hdEl) ln.handling = Math.max(0, parseFloat(hdEl.value) || 0);
    const feEl = tr.querySelector(".ai-fee");
    if (feEl) ln.fee = Math.max(0, parseFloat(feEl.value) || 0);

    const nameEl = tr.querySelector(".ai-newname");
    if (nameEl && !ln.product_id) ln.recognized_name = nameEl.value.trim() || ln.recognized_name;
    // 待新增行里已经选了已有商品：单位若不在该商品换算表里（如占位的「袋」），按商品默认单位保存
    if (ln.product_id) {
      const p = PRODUCTS.find((x) => x.id === ln.product_id) || null;
      if (p) {
        const conv = p.conversions || {};
        const cur = (ln.unit || "").trim();
        const valid = !!cur && (cur in conv || cur === defaultUnit(p) || cur === p.base_unit);
        if (!valid) {
          const du = defaultUnit(p);
          const fOld = +conv[cur] || 0, fNew = +conv[du] || 0;
          if (du && du !== cur) {
            if (ln.stock_counted != null && !ln.stock_count_cleared && fOld && fNew) {
              ln.stock_counted = +((ln.stock_counted * fOld) / fNew).toFixed(4);
              ln.unit_note = `单位已按商品「${p.name}」改为「${du}」（原单位「${cur || "空"}」不适用），数量已按换算表同步换算`;
            } else {
              ln.unit_note = `单位已按商品「${p.name}」改为「${du}」（原单位「${cur || "空"}」不适用），数量请核对`;
            }
            ln.unit = du;
            ln.stock_unit = du;
          }
        }
      }
    }
    const hintEl = tr.querySelector(".ai-hint");
    if (hintEl) ln.hint = hintEl.textContent;
  });
  AI_CONFIRM.type = typeSel.value;
  const topDate = $("aiDate");
  if (topDate && topDate.value) AI_CONFIRM.date = topDate.value;
  const partyEl = $("aiParty");
  if (partyEl) {
    if (typeSel.value === "outbound") AI_CONFIRM.customer = partyEl.value.trim();
    else if (typeSel.value === "inbound") AI_CONFIRM.supplier = partyEl.value.trim();
  }
  const rmEl = $("aiRemark");
  if (rmEl) AI_CONFIRM.remark = remarkValue("aiRemark");
  return true;
}
/** 暂存：把确认框里的当前修改写回待办队列（localStorage 持久化），中途离开 / 刷新都不丢 */
function aiSaveDraft(silent) {
  const job = aiCurrentJob();
  if (!AI_CONFIRM || !$("aiLines") || !$("aiType") || !job || job.status === "submitted") {
    if (!silent) toast("这条识别结果不在待办队列里，改完直接点「确认提交」即可");
    return false;
  }
  aiSyncModalToConfirm();
  job.result = AI_CONFIRM;
  job.draft_at = new Date().toISOString();
  aiQueueSave();
  if (!silent) toast("✅ 已暂存：中途离开或刷新后，打开这条待办还能接着改");
  return true;
}

/* =============== 连续对话：不满意就让 AI 按你的要求重新识别 =============== */
/** 这条待办问过几次（追问历史，显示在确认框里） */
function aiFollowHistoryHtml() {
  const job = aiCurrentJob();
  const chat = (job && job.chat) || [];
  if (!chat.length) return "";
  return `<div class="ai-follow-hist">` + chat.map((c, i) =>
    `<div>· 第 ${i + 1} 次追问：${esc(c.text)}<span class="muted">（${esc((c.at || "").slice(11, 16))} 已重认）</span></div>`
  ).join("") + `</div>`;
}
/** 当前确认框各行的紧凑 JSON（含你在界面上的手改）——追问时作为「上一次结果」发给模型 */
function aiConfirmPrevJson() {
  aiSyncModalToConfirm();
  const r = AI_CONFIRM || {};
  const type = (($("aiType") || {}).value) || r.type || "";
  if (type === "expense") {
    return JSON.stringify({
      type: "expense",
      date: (($("aiDate") || {}).value) || r.date || "",
      expenses: (r.lines || []).filter((ln) => !ln._deleted).map((ln) => ({
        kind: ln.kind === "income" ? "income" : "expense",
        category: ln.category || "",
        amount: +ln.amount || 0,
        fee: +ln.fee || 0,
        date: ln.date || "",
        pay_status: ln.kind === "income" ? "paid" : (aiPayStatusOf(ln) === "unpaid" ? "unpaid" : "paid"),
        remark: ln.remark || "",
      })),
    });
  }
  const o = {
    type,
    date: (($("aiDate") || {}).value) || r.date || "",
    lines: (r.lines || []).filter((ln) => !ln._deleted).map((ln) => {
      const it = {
        product: ln.product_name || ln.recognized_name || "",
        quantity: ln.stock_counted != null ? ln.stock_counted : ln.quantity,
        unit: ln.unit || "",
        unit_price: ln.unit_price || 0,
        date: ln.date || "",
        category: ln.category || "",
        pay_status: aiPayStatusOf(ln),
      };
      if (it.pay_status === "partial" && (+ln.paid_amount || 0) > 0) it.paid_amount = +ln.paid_amount;
      if (+ln.adjust_amount) it.adjust_amount = +ln.adjust_amount;
      if (+ln.freight) it.freight = +ln.freight;
      if (+ln.handling) it.handling = +ln.handling;
      if (+ln.fee) it.fee = +ln.fee;
      return it;
    }),
  };
  const partyEl = $("aiParty");
  if (partyEl) {
    if (type === "outbound") o.customer = partyEl.value.trim();
    else if (type === "inbound") o.supplier = partyEl.value.trim();
  }
  return JSON.stringify(o);
}
/** 重识别/追问用的原图：优先内存里的 File（当次粘贴的），没了就用识别时存下的票据地址取回来。
    识别成功后原图 File 会被释放（省内存），此时靠 result.image_url 再取一次，所以「重试」不会丢图。 */
async function aiJobImageFile(job) {
  const f = AI_QUEUE_FILES.get(job.id);
  if (f) return f;
  const url = job.image_url || (job.result && job.result.image_url) || "";
  if (!url) throw new Error("原图已丢失，请回到工作台重新粘贴这张图片");
  const res = await fetch(routePath(url));
  if (!res.ok) throw new Error("取回原图失败（HTTP " + res.status + "）");
  const blob = await res.blob();
  const file = new File([blob], job.image_name || "invoice.jpg", { type: blob.type || "image/jpeg" });
  AI_QUEUE_FILES.set(job.id, file);   // 缓存回来：再点一次重试不用重新下载
  return file;
}
/** 连续对话：按用户这次的要求重新识别，结果直接更新到这条待办（可连续追问） */
async function aiFollowup() {
  const job = aiCurrentJob();
  const askEl = $("aiFollowText");
  const btn = $("aiFollowBtn");
  const stage = $("aiFollowStage");
  if (!job || !askEl) { toast("这条识别结果不在待办队列里，无法追问"); return; }
  const ask = (askEl.value || "").trim();
  if (!ask) { toast("先写一句要让 AI 改什么，例如「灵芝是按公斤算的」"); return; }
  return ActionGuard.run(`aiFollowup:${job.id}`, async () => {
  const prev = aiConfirmPrevJson();
  const setStage = (s) => { if (stage) stage.textContent = s; };
  if (btn) { btn.disabled = true; btn.textContent = "重新识别中…"; }
  setStage("已把你的要求发给 AI，正在重新识别…（票据可能要 1~2 分钟）");
  const abort = new AbortController();
  AI_QUEUE_CTRL = abort;
  let thinkBuf = "";
  const sink = {
    think: (s) => {
      thinkBuf = (thinkBuf + (s || "")).slice(-160);
      setStage("AI 思考中… " + thinkBuf.replace(/\s+/g, " ").slice(-90));
    },
    stage: (s) => setStage(s),
    answer: () => {},
  };
  try {
    let result;
    if (job.kind === "image") {
      const f = await aiJobImageFile(job);
      const fd = new FormData();
      fd.append("file", f);
      fd.append("text", job.text || "");
      fd.append("hint", ask);
      fd.append("prev", prev);
      const res = await fetch(routePath("/api/ai/parse-image/stream"), { method: "POST", body: fd, signal: abort.signal });
      result = await aiCollectStream(res, sink);
    } else {
      const res = await fetch(routePath("/api/ai/parse/stream"), {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: job.text || "", hint: ask, prev }), signal: abort.signal,
      });
      result = await aiCollectStream(res, sink);
    }
    // 更新这条待办（结果替换成新的、记下这次追问），重新打开能看到历史
    job.result = result;
    job.status = "done";
    job.error = "";
    job.think = "";
    job.answer = "";
    job.chat = [...(job.chat || []), { text: ask, at: new Date().toISOString() }];
    job.draft_at = "";
    aiQueueSave();
    refreshEvaBadge();
    AI_CONFIRM = null;   // 先清掉：避免 closeModal 的自动暂存把旧明细写回去
    closeModal();
    openAiConfirm(result);
    toast("✅ 已按你的要求重新识别，核对后再提交");
  } catch (e) {
    if (e && e.name === "AbortError") toast("已取消这次追问");
    else toast("重新识别失败：" + (e && e.message ? e.message : e));
    if (btn) { btn.disabled = false; btn.textContent = "让 AI 重认"; }
    setStage("重新识别失败，可以改改说法再试一次");
  } finally {
    AI_QUEUE_CTRL = null;
  }
  }, { btn, cooldownMs: 500 });
}
// 每行「是否已付款」开关（出库用）：默认已付款；识别到赊欠/未付或点成「待付款」后计入「待付款账单」
function aiPayHtml(ln, i) {
  const paid = aiPayStatusOf(ln) === "paid";
  const st = paid ? "on" : "off";
  return `<label class="ai-sw" title="已付款：直接进报表 / 待付款：列入待付款账单（点开关切换）">
    <input type="checkbox" class="ai-sw-in" ${paid ? "checked" : ""} onchange="aiTogglePay(${i})" />
    <span class="ai-sw-track"></span>
    <span class="ai-sw-label ${st}">${paid ? "已付款" : "待付款"}</span>
  </label>`;
}
function aiTogglePay(i) {
  const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  const el = aiLineEl(i);
  const input = el ? el.querySelector(".ai-sw-in") : null;
  if (!input) return;
  const next = input.checked;
  const lbl = el.querySelector(".ai-sw-label");
  if (lbl) {
    lbl.textContent = next ? "已付款" : "待付款";
    lbl.classList.toggle("on", next);
    lbl.classList.toggle("off", !next);
  }
  if (line) {
    line.paid = next;
    line.pay_status = next ? "paid" : "unpaid";
  }
}
// 把顶部「整单日期」应用到所有明细行（识别日期不对时一键统一）
function aiApplyDateAll() {
  const d = $("aiDate").value;
  if (!d) { toast("请先选日期"); return; }
  aiLineEls().forEach((el) => { const inp = el.querySelector(".ai-date"); if (inp) inp.value = d; });
  toast("已把 " + d + " 应用到所有明细行");
}
// 待新增商品的名字输入框：选中「🆕 新建」时出现，可自己改名字
function aiNewNameHtml(ln) {
  const show = !ln.product_id;
  return `<input class="ai-newname" placeholder="新商品名称（可修改）" value="${esc(ln.recognized_name || ln.product_name || "")}" style="${show ? "" : "display:none;"}margin-top:4px;width:100%;" />`;
}
// 删除明细行
function aiDelLine(i) {
  const tr = aiLineEl(i);
  if (tr) tr.remove();
  // 只标记删除、不从数组里摘掉：数组下标要始终与行的 data-idx 对齐
  const line = AI_CONFIRM && AI_CONFIRM.lines ? AI_CONFIRM.lines[i] : null;
  if (line) line._deleted = true;
  aiInUpdateTotal();
  aiExpUpdateTotal();
}
function aiTypeChanged() {
  // 切换业务类型（入库/出库/盘点）时，保留已改数据并重新渲染确认框（入库用升级卡片，出库/盘点用表格）
  aiSyncModalToConfirm();
  if (!AI_CONFIRM) return;
  const isIn = AI_CONFIRM.type === "inbound";
  (AI_CONFIRM.lines || []).forEach((ln) => {
    if (!["stock", "order", "pack", "labor"].includes(ln.category)) ln.category = isIn ? "stock" : "order";
  });
  openAiConfirm(AI_CONFIRM);
}
async function aiSubmit() {
  return ActionGuard.run("aiSubmit", async () => {
    const type = $("aiType").value;
    const date = $("aiDate").value;
    const partyEl = $("aiParty");                       // 盘点/其他收支模式没有供应商/客户输入框
    const party = partyEl ? partyEl.value.trim() : "";
    const remark = remarkValue("aiRemark");   // 纯文本 + 附件（含识别票据），与其它单据备注同一格式
    const autoFlags = (AI_CONFIRM && AI_CONFIRM.lines) || [];
    let rows;
    if (type === "expense") {
      rows = aiLineEls().map((tr) => {
        const kind = (tr.querySelector(".ai-exp-kind") || {}).value === "income" ? "income" : "expense";
        const category = ((tr.querySelector(".ai-exp-cat") || {}).value || "").trim();
        const amount = round2(Math.max(0, parseFloat((tr.querySelector(".ai-exp-amt") || {}).value) || 0));
        const fee = kind === "income" ? 0 : round2(Math.max(0, parseFloat((tr.querySelector(".ai-exp-fee") || {}).value) || 0));
        const payStatus = kind === "income" ? "paid" : (((tr.querySelector(".ai-pay-sel") || {}).value === "unpaid") ? "unpaid" : "paid");
        return {
          kind, category, amount, fee, pay_status: payStatus,
          date: (tr.querySelector(".ai-date") || {}).value || date,
          remark: ((tr.querySelector(".ai-exp-remark") || {}).value || "").trim(),
        };
      });
      if (!rows.length) { toast("请至少填写一笔其他收支"); return; }
      if (rows.some((r) => !r.category)) { toast("每笔其他收支都要填写费用类型"); return; }
      if (rows.some((r) => !r.date)) { toast("每笔其他收支都要有日期"); return; }
      if (rows.some((r) => !(r.amount > 0))) { toast("每笔金额必须大于 0"); return; }
      if (rows.some((r) => r.kind !== "income" && r.fee > r.amount + 0.005)) { toast("其中手续费不能高于该笔金额"); return; }
    } else if (type === "recovery") {
      aiSyncModalToConfirm();
      rows = (AI_CONFIRM.lines || []).filter((ln) => !ln._deleted);
      if (!rows.length) { toast("请至少保留一笔二次转手明细"); return; }
      if (rows.some((r) => !r.product_id)) { toast("请为每笔二次转手选择对应的库存商品"); return; }
      if (rows.some((r) => !(r.quantity > 0))) { toast("每笔卖出数量必须大于 0"); return; }
      if (rows.some((r) => (r.cost_mode === "custom" || r.cost_mode === "batches") && (r.cost_unit_price == null || r.cost_unit_price < 0))) {
        toast("选择了按批次或手填成本价时，请填写有效的锁定进货单价（≥0）"); return;
      }
    } else if (type === "discount") {
      aiSyncModalToConfirm();
      rows = (AI_CONFIRM.lines || []).filter((ln) => !ln._deleted);
      if (!rows.length) { toast("请至少保留一笔价格折让"); return; }
      if (rows.some((r) => !r.product_id)) { toast("请为每笔折让选择对应的商品"); return; }
      if (rows.some((r) => !(r.discount_amount > 0))) { toast("每笔折让金额必须大于 0"); return; }
    } else if (type === "pay_settle") {
      aiSyncModalToConfirm();
      const feeVal = Math.max(0, parseFloat(($("aiPsFee") || {}).value) || 0);
      if (AI_CONFIRM) AI_CONFIRM.fee = feeVal;
      rows = (AI_CONFIRM.lines || []).filter((ln) => !ln._deleted && ln.selected);
      if (!rows.length) { toast("请至少勾选一笔要核销结清的账单"); return; }
    } else if (type === "multi") {
      rows = (AI_CONFIRM && AI_CONFIRM.actions) || [];
      if (!rows.length) { toast("没有可提交的子操作"); return; }
    } else {
      rows = aiLineEls().map((tr) => {
        const idx = +tr.dataset.idx;
        const line = autoFlags[idx] || {};
        const pid = +tr.querySelector(".ai-pid").value || 0;
        const nameEl = tr.querySelector(".ai-newname");
        const typedName = nameEl ? nameEl.value.trim() : "";
        const wantNew = !pid && (!!line.new_product || !!line.ambiguous || !!typedName);
        const spec = wantNew ? {
          name: typedName || line.recognized_name || line.product_name || "",
          category: line.category || "stock",
          unit: tr.querySelector(".ai-unit").value.trim() || line.recognized_unit || "个",
        } : null;
        const priceEl2 = tr.querySelector(".ai-price");
        const priceRaw = priceEl2 ? priceEl2.value.trim() : "";
        const qtyVal = parseFloat(tr.querySelector(".ai-qty").value);
        const unitPriceVal = priceRaw === "" ? 0 : parseFloat(priceRaw);
        let payStatus = aiPayStatusOf(line);
        let paidAmount = 0;
        const paySel = tr.querySelector(".ai-pay-sel");
        const payRadio = tr.querySelector(".ai-pay-radio:checked");
        if (paySel || payRadio) {
          payStatus = (paySel ? paySel.value : payRadio.value) || "paid";
          if (payStatus === "partial") {
            paidAmount = parseFloat((tr.querySelector(".ai-pp-paid") || {}).value) || 0;
          }
        } else {
          const sw = tr.querySelector(".ai-sw-in");
          if (sw) payStatus = sw.checked ? "paid" : "unpaid";
        }
        const adjustAmount = parseFloat((tr.querySelector(".ai-adjust") || {}).value) || 0;
        const freight = Math.max(0, parseFloat((tr.querySelector(".ai-freight") || {}).value) || 0);
        const handling = Math.max(0, parseFloat((tr.querySelector(".ai-handling") || {}).value) || 0);
        const fee = Math.max(0, parseFloat((tr.querySelector(".ai-fee") || {}).value) || 0);
        return {
          product_id: pid,
          new_product: (spec && spec.name) ? spec : null,
          quantity: qtyVal,
          unit: tr.querySelector(".ai-unit").value.trim(),
          unit_price: unitPriceVal,
          auto_created: !!line.auto_created,
          pay_status: payStatus,
          paid: payStatus === "paid",
          paid_amount: round2(paidAmount),
          adjust_amount: round2(adjustAmount),
          freight: round2(freight),
          handling: round2(handling),
          fee: round2(fee),
          date: (tr.querySelector(".ai-date") || {}).value || date,
        };
      }).filter((r) => r.product_id || r.new_product);
      if (!rows.length) { toast("请至少填写一条商品"); return; }
      if (rows.some((r) => !r.date)) { toast("每行都要有日期，请检查"); return; }
      if (type === "stocktake") {
        if (rows.some((r) => isNaN(r.quantity) || !r.unit)) { toast("请填写实盘数与单位"); return; }
      } else if (type === "inbound") {
        if (rows.some((r) => isNaN(r.quantity) || r.quantity < 0 || !r.unit || (r.quantity === 0 && (r.freight + r.handling + r.fee) <= 0))) {
          toast("请填写数量与单位（仅记运费/装卸/手续费时数量可填 0）"); return;
        }
        for (let k = 0; k < rows.length; k++) {
          const r = rows[k];
          if (r.pay_status === "partial") {
            const due = round2(r.quantity * r.unit_price + r.adjust_amount + r.freight + r.handling + r.fee);
            if (!(r.paid_amount > 0) || !(r.paid_amount < due)) {
              toast(`第 ${k + 1} 行选了「部分付款」，已付金额需大于 0 且小于应付金额（${fmtMoney(due)}）`);
              return;
            }
          }
        }
      } else if (rows.some((r) => !(r.quantity > 0) || !r.unit)) {
        toast("请填写数量与单位（单价可留空，提交后在单据里补）"); return;
      }
      if (type !== "stocktake" && rows.some((r) => isNaN(r.unit_price))) { toast("单价填的不是数字，请检查"); return; }
    }
    if (type === "inbound") {
      for (let k = 0; k < rows.length; k++) {
        const r = rows[k];
        if (!r.product_id || !(Number(r.quantity) > 0)) continue;
        const p = PRODUCTS.find((x) => x.id === +r.product_id);
        if (!p) continue;
        const conv = p.conversions || {};
        const u = (r.unit || "").trim();
        if (!u || !(u in conv) || !(Number(conv[u]) > 0)) {
          const du = defaultUnit(p);
          toast(`第 ${k + 1} 行「${p.name}」不支持按「${u || "空"}」入库（记账单位为「${du}」），请先折算后再提交`);
          return;
        }
      }
      const priceWarn = inboundPriceWarnings(rows.map((r) => ({ product_id: r.product_id, unit: r.unit, unit_price: r.unit_price })));
      if (priceWarn.length && !(await uiConfirm(priceConfirmText(priceWarn, `${rows.length} 行入库`)))) {
        toast("已取消：入库单价与最近价不同，请改回原价或确认后再提交");
        return;
      }
    }
    const op = (CURRENT_USER && (CURRENT_USER.name || CURRENT_USER.username)) || "";
    try {
      if (type === "outbound") await aiChargesRefresh();
      const typeLabel = {
        expense: "其他收支", stocktake: "盘点", inbound: "入库", outbound: "出库",
        recovery: "二次转手", discount: "价格折让", pay_settle: "账单核销", multi: "复合单据",
      }[type] || "单据";
      const aiJobId = AI_QUEUE_CURRENT || "";
      const payload = {
        type, party, remark,
        imageUrl: (AI_CONFIRM && AI_CONFIRM.image_url) || "",
        rows, op,
        charges: type === "outbound" ? aiChargesFromModal() : null,
        fee: type === "pay_settle" ? ((AI_CONFIRM && AI_CONFIRM.fee) || 0) : 0,
        date,
        ai_job_id: aiJobId,
      };
      const dedupeKey = aiJobId ? `ai_submit:${aiJobId}` : TaskQueue.contentDedupeKey("ai_submit", payload);
      const res = await TaskQueue.enqueue({
        channel: "doc",
        task_type: "ai_doc_submit",
        title: `AI ${typeLabel}提交${party ? " · " + party : ""}`,
        summary: `${rows.length} ${["expense", "recovery", "discount", "pay_settle"].includes(type) ? "笔" : "行"} · ${date || today()}`,
        dedupe_key: dedupeKey,
        allow_recent_done_dedupe_sec: 5,
        payload,
      });
      if (aiJobId) {
        const job = AI_QUEUE.find((x) => x.id === aiJobId);
        if (job) {
          job.status = "submitting";
          job.queue_task_id = res.queue_task_id;
          job.submit_error = "";
          aiQueueSave();
        }
        AI_QUEUE_CURRENT = null;
      }
      closeModal();
      AI_CONFIRM = null;
      if ($("aiText")) $("aiText").value = "";
      renderEva(); refreshEvaBadge();
      toast(res.message || "已加入队列，后台正在处理，可先关闭窗口", 3800);
    } catch (e) { toast("提交失败：" + e.message); }
  }, { btn: document.querySelector('.modal-foot button[onclick="aiSubmit()"]'), loadingText: "入队中…" });
}

/* =============== AI 识别队列 · 待办处理（#/eva） ===============
   粘贴/输入不再直接弹确认框，而是入队（localStorage 持久化，刷新不丢已识别结果）；
   后台一次只跑一条，跑完自动取下一条；识别成功的按业务类型落到「入库待办 / 出库待办」，
   在 /eva 逐条审核或批量提交（提交逻辑与确认框共用 submitDocRows）。 */
const AI_QUEUE_KEY = "ai_queue_v1";  // 旧版全局 key：只用于把老数据迁到分仓维度
/** AI 识别待办按分仓隔离：key = ai_queue_v1:<分仓key>。
 *  否则在 A 仓识别的盘点/入库待办会串到 B 仓（词条对不上，还容易被误删）。 */
function aiQueueKey() {
  const wh = (CURRENT_USER && CURRENT_USER.warehouse && CURRENT_USER.warehouse.key) || "";
  return wh ? `${AI_QUEUE_KEY}:${wh}` : AI_QUEUE_KEY;
}
const AI_QUEUE_MAX = 60;            // 队列最多保留条数（超出丢最早的）
const AI_QUEUE_THINK_KEEP = 4000;   // 每条任务最多保留的思考字数（持久化用）
let AI_QUEUE = [];                  // [{id,kind,text,image_name,source,status,result,error,think,answer,...}]
const AI_QUEUE_FILES = new Map();   // id -> File（图片任务原图，只在内存；刷新后需重选）
let AI_QUEUE_CTRL = null;           // 正在识别那条的 AbortController
let AI_QUEUE_TICKING = false;
let AI_QUEUE_CURRENT = null;        // 从待办页打开确认框时记录任务 id，提交成功后标记该待办已完成
let AI_QUEUE_LIVE_T = null;

function aiQueueUid() { return Date.now().toString(36) + Math.random().toString(36).slice(2, 7); }
function evaTitle(j) {
  if (j.kind === "image") return (j.image_name || "票据图片") + (j.text ? ` · ${j.text.slice(0, 16)}` : "");
  return (j.text || "").slice(0, 30) || "（空描述）";
}
function evaMoney(j) {
  const r = j.result || {};
  if (r.type === "recovery") return +r.total_revenue || (r.lines || []).filter((ln) => !ln._deleted).reduce((a, ln) => a + (+ln.revenue || 0), 0);
  if (r.type === "discount") return (r.lines || []).filter((ln) => !ln._deleted).reduce((a, ln) => a + (+ln.discount_amount || 0), 0);
  if (r.type === "pay_settle") return (r.lines || []).filter((ln) => !ln._deleted && ln.selected).reduce((a, ln) => a + (+ln.unpaid_amount || 0), 0) || (+r.pay_amount || 0);
  if (r.type === "multi") return (r.actions || []).reduce((a, act) => a + evaMoney({ result: act }), 0);
  return (r.lines || []).filter((ln) => !ln._deleted).reduce((a, ln) => {
    if (r.type === "expense") return a + Math.abs(+ln.amount || 0);
    const base = (+ln.quantity || 0) * (+ln.unit_price || 0);
    if (r.type === "inbound") {
      return a + base + (+ln.adjust_amount || 0) + (+ln.freight || 0) + (+ln.handling || 0) + (+ln.fee || 0);
    }
    return a + base;
  }, 0);
}
function evaPaySummaryText(j) {
  const r = j.result || {};
  if (r.status === "need_clarification") return "待选方案";
  if (r.type === "recovery") return "二次转手";
  if (r.type === "discount") return "价格折让";
  if (r.type === "pay_settle") return "账单核销";
  if (r.type === "multi") return `复合 ${(r.actions || []).length} 类`;
  if (r.type === "stocktake") return "";
  const lines = (r.lines || []).filter((ln) => !ln._deleted);
  if (!lines.length) return "";
  const statuses = new Set(lines.map((ln) => aiPayStatusOf(ln)));
  const tags = [];
  if (statuses.has("unpaid") && statuses.size === 1) tags.push("待付款");
  else if (statuses.has("partial") && statuses.size === 1) tags.push("部分付款");
  else if (statuses.has("unpaid") || statuses.has("partial")) tags.push("含待付/部分付");
  if (r.type === "inbound") {
    const hasFeeOnly = lines.some((ln) => (+ln.quantity || 0) === 0 && ((+ln.freight || 0) + (+ln.handling || 0) + (+ln.fee || 0)) > 0);
    const hasFee = lines.some((ln) => (+ln.adjust_amount || 0) || (+ln.freight || 0) || (+ln.handling || 0) || (+ln.fee || 0));
    if (hasFeeOnly) tags.push("商品运费单");
    else if (hasFee) tags.push("含运卸/调整");
  }
  return tags.join(" · ");
}
function evaDateSpan(j) {
  const r = j.result || {};
  const ds = [...new Set((r.lines || []).map((ln) => ln.date || r.date || ""))].filter(Boolean).sort();
  if (!ds.length) return "—";
  return ds.length > 1 ? `${ds[0]} ~ ${ds[ds.length - 1]}（${ds.length} 天）` : ds[0];
}
function aiQueueSave() {
  try {
    const items = AI_QUEUE.slice(-AI_QUEUE_MAX).map((j) => ({
      id: j.id, kind: j.kind, text: j.text || "", image_name: j.image_name || "", source: j.source || "",
      image_url: j.image_url || "",      // 原图地址：File 释放/刷新后仍能重试
      status: j.status, result: j.result || null, error: j.error || "",
      think: (j.think || "").slice(-AI_QUEUE_THINK_KEEP), answer: (j.answer || "").slice(-4000),
      created_at: j.created_at, finished_at: j.finished_at || "", submitted_at: j.submitted_at || "",
      elapsed: j.elapsed || 0, draft_at: j.draft_at || "",
      queue_task_id: j.queue_task_id || 0, submit_error: j.submit_error || "",
      chat: j.chat || [],                 // 连续对话的追问历史（重新打开还能看到问过什么）
    }));
    localStorage.setItem(aiQueueKey(), JSON.stringify(items));
  } catch (e) { /* 配额满等：不影响主流程 */ }
}
function aiQueueLoad() {
  const key = aiQueueKey();
  try {
    let raw = localStorage.getItem(key);
    // 旧版没分仓（key 无后缀）：只迁一次到当前分仓，避免继续串仓
    if (raw == null && key !== AI_QUEUE_KEY) {
      const legacy = localStorage.getItem(AI_QUEUE_KEY);
      if (legacy) {
        localStorage.setItem(key, legacy);
        localStorage.removeItem(AI_QUEUE_KEY);
        raw = legacy;
        const whName = (CURRENT_USER && CURRENT_USER.warehouse && CURRENT_USER.warehouse.name) || "";
        setTimeout(() => toast(`已把旧版未分仓的 AI 待办归到当前分仓${whName ? "（" + whName + "）" : ""}；之后各分仓的待办互不可见`), 900);
      }
    }
    const arr = JSON.parse(raw || "[]");
    AI_QUEUE = Array.isArray(arr) ? arr.filter((j) => j && j.id) : [];
  } catch (e) { AI_QUEUE = []; }
  AI_QUEUE.forEach((j) => {
    if (j.status === "running") j.status = "waiting";            // 上次没跑完 → 重新排队
    // 图片任务：原图 File 只在内存里，但后端存下的票据地址（image_url）能让它续跑/重试；
    // 连地址都没有（还没开始就刷新了）才算丢图
    if (j.kind === "image" && ["waiting", "running"].includes(j.status) && !j.image_url) {
      j.status = "error";
      j.error = "页面刷新后原图已丢失，请回到工作台重新粘贴这张图片";
    }
  });
  refreshEvaBadge();
}
/** 入队：文字或图片（图片需把 File 传进来，内部登记到 AI_QUEUE_FILES） */
function aiQueueAdd(job) {
  const j = {
    id: aiQueueUid(), kind: job.kind, text: job.text || "", image_name: job.image_name || "",
    image_url: "",                    // 后端存下的票据地址（识别一开始就回执，重试靠它取回原图）
    source: job.source || "", status: "waiting", result: null, error: "", think: "", answer: "",
    created_at: new Date().toISOString(), finished_at: "", submitted_at: "", elapsed: 0,
  };
  AI_QUEUE.push(j);
  if (job.file) AI_QUEUE_FILES.set(j.id, job.file);
  aiQueueSave();
  refreshEvaBadge();
  aiQueueTick();
  return j.id;
}
/** 后台逐条识别：一次一条，跑完自动取下一条（不占用工作台的「识别中」按钮，可继续录入） */
async function aiQueueTick() {
  if (AI_QUEUE_TICKING) return;
  const job = AI_QUEUE.find((j) => j.status === "waiting");
  if (!job) { renderAiQueueBar(); refreshEvaBadge(); return; }
  AI_QUEUE_TICKING = true;
  job.status = "running";
  job.think = "";
  job.answer = "";
  job.error = "";
  aiQueueSave();
  refreshEvaBadge();
  if ($("page-eva").classList.contains("active")) renderEva();

  AI_QUEUE_CTRL = new AbortController();
  const started = Date.now();
  aiShowThinking();                       // 工作台的面板同步显示当前这条
  aiSetStage(`队列识别中：${evaTitle(job)}`);
  const sink = {
    think: (s) => {
      job.think = (job.think + s).slice(-AI_QUEUE_THINK_KEEP);
      aiAppendThink(s);
      evaRenderLive();
    },
    stage: (s) => { job.stage = s; aiSetStage(s); evaRenderLive(); },
    // 后端存好图就回执地址：即使这次识别失败，重试也能凭它取回原图
    image_url: (u) => { job.image_url = u; aiQueueSave(); },
    answer: (s) => {
      job.answer = (job.answer + s).slice(-4000);
      aiAppendAnswer(s);
      evaRenderLive();
    },
  };
  try {
    let result;
    if (job.kind === "image") {
      // 内存里的 File 没了（识别成功后已释放 / 页面刷新过）→ 用识别时存下的票据地址取回原图
      const f = await aiJobImageFile(job);
      const fd = new FormData();
      fd.append("file", f);
      if (job.text) fd.append("text", job.text);
      if (job.no_auto_review) fd.append("auto_review", "0");
      const res = await fetch(routePath("/api/ai/parse-image/stream"), { method: "POST", body: fd, signal: AI_QUEUE_CTRL.signal });
      result = await aiCollectStream(res, sink);
    } else {
      const res = await fetch(routePath("/api/ai/parse/stream"), {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: job.text, auto_review: !job.no_auto_review }), signal: AI_QUEUE_CTRL.signal,
      });
      result = await aiCollectStream(res, sink);
    }
    job.result = result;
    if (result && result.image_url) job.image_url = result.image_url;   // 兜底：早期回执没收到也补上
    job.finished_at = new Date().toISOString();
    job.elapsed = Math.round((Date.now() - started) / 1000);
    if (result && result.auto_inbound) {
      // 多轮识别一致 + 专家团全票无异议，后端已自动入库并留痕
      job.status = "auto_submitted";
      job.auto_inbound = result.auto_inbound;
      const codes = (result.auto_inbound.inbound_codes || result.auto_inbound.inbound_ids || []).join("、");
      aiFinishThinking("专家团全票通过，已自动入库");
      toast(`✅ 专家团无异议，已自动入库【${result.auto_inbound.warehouse_name || ""}】（${codes}），可随时驳回重判`);
      if (typeof loadAiReviews === "function") loadAiReviews(true);
      if (typeof loadDashboard === "function") loadDashboard();
      if (typeof loadStock === "function") loadStock();
    } else {
      job.status = "done";
      aiFinishThinking("队列识别完成");
    }
    AI_QUEUE_FILES.delete(job.id);        // 原图用完即弃，避免内存堆积
  } catch (e) {
    job.status = "error";
    if (e && e.name === "AbortError") { job.error = "已取消"; aiHideThinking(); }
    else { job.error = (e && e.message) || String(e); aiFinishThinking("队列识别失败"); }
  } finally {
    AI_QUEUE_CTRL = null;
    AI_QUEUE_TICKING = false;
    aiQueueSave();
    refreshEvaBadge();
    if ($("page-eva").classList.contains("active")) renderEva();
    setTimeout(aiQueueTick, 300);         // 接着跑下一条
  }
}
/** 待办页「正在识别」卡片（节流 400ms，只更新这一块，避免整页重绘） */
function evaRenderLive() {
  if (AI_QUEUE_LIVE_T) return;
  AI_QUEUE_LIVE_T = setTimeout(() => {
    AI_QUEUE_LIVE_T = null;
    const card = $("evaLiveCard");
    if (!card) return;
    const job = AI_QUEUE.find((j) => j.status === "running");
    if (!job) { card.style.display = "none"; return; }
    card.style.display = "";
    $("evaLiveHead").textContent = `${evaTitle(job)}${job.source ? "（" + job.source + "）" : ""}`;
    $("evaLiveStage").textContent = job.stage || "识别中…";
    const t = $("evaLiveThink");
    if (t) { t.textContent = (job.think || "").slice(-600) || "（等待模型输出…）"; t.scrollTop = t.scrollHeight; }
  }, 400);
}
function renderAiQueueBar() {
  const el = $("aiQueueBar");
  if (!el) return;
  const waiting = AI_QUEUE.filter((j) => j.status === "waiting").length;
  const running = AI_QUEUE.filter((j) => j.status === "running").length;
  const done = AI_QUEUE.filter((j) => j.status === "done").length;
  const errs = AI_QUEUE.filter((j) => j.status === "error").length;
  if (!(waiting + running + done + errs)) { el.style.display = "none"; el.innerHTML = ""; return; }
  el.style.display = "";
  el.innerHTML =
    `<span class="grow">${running ? "⏳ 正在识别… · " : ""}排队 ${waiting} 项 · <b>待处理 ${done} 项</b>${errs ? ` · 失败 ${errs} 项` : ""}</span>` +
    `<button class="btn sm" onclick="goTodo('ai')">去待办中心 →</button>`;
}
/** AI 识别待办条数：排队 / 识别中 / 待审核（不含已提交与失败） */
function aiQueuePendingCount() {
  return AI_QUEUE.filter((j) => ["waiting", "running", "done"].includes(j.status)).length;
}
/** 待办数变了：刷新出库页那个「待办处理（N）」按钮与 AI 队列条 */
function refreshEvaBadge() {
  jstPendingBtnState();   // 出库页那个「待办处理（N）」按钮：N = 聚水潭 + AI
  renderAiQueueBar();
}

/* ---------- 待办中心渲染 ----------
   顶层：all 全部 / ai AI 识别 / jst 聚水潭 / pop 京东 POP；
   AI 识别下再分：ai 队列 / in 入库 / out 出库 / st 盘点（共用 EVA_TAB 一个状态）。 */
let EVA_TAB = "all";
let EVA_AI_LAST = "ai";                       // 回到「AI 识别」时停在上次的二级页
const EVA_AI_TABS = ["ai", "in", "auto", "out", "st", "exp"];
const EVA_TABS = ["all", "queue", "sys", "jst", "pop", "wx", ...EVA_AI_TABS];
/** 任意入口跳转到待办中心的某一页（工作台 / 出库页 / 设置页 / 登录弹窗都走这里） */
function goTodo(tab) { EVA_TAB = EVA_TABS.includes(tab) ? tab : "all"; goPage("eva"); }
function evaTab(tab) {
  EVA_TAB = EVA_TABS.includes(tab) ? tab : "all";
  if (EVA_AI_TABS.includes(EVA_TAB)) EVA_AI_LAST = EVA_TAB;
  const group = EVA_AI_TABS.includes(EVA_TAB) ? "ai" : EVA_TAB;
  document.querySelectorAll("#evaSeg .seg-item").forEach((b) => b.classList.toggle("active", b.dataset.group === group));
  document.querySelectorAll("#evaSubSeg .seg-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === EVA_TAB));
  const show = (id, on) => { const el = $(id); if (el) el.style.display = on ? "" : "none"; };
  show("evaPanelAll", group === "all");
  show("evaPanelQueue", group === "queue");
  show("evaPanelSys", group === "sys");
  show("evaAiWrap", group === "ai");
  show("evaPanelJst", group === "jst");
  show("evaPanelPop", group === "pop");
  show("evaPanelWx", group === "wx");
  [["ai", "evaPanelAi"], ["in", "evaPanelIn"], ["auto", "evaPanelAuto"], ["out", "evaPanelOut"], ["st", "evaPanelSt"], ["exp", "evaPanelExp"]]
    .forEach(([k, id]) => show(id, group === "ai" && k === EVA_TAB));
  if (EVA_TAB === "ai") evaRenderLive(); else { const c = $("evaLiveCard"); if (c) c.style.display = "none"; }
  if (EVA_TAB === "auto") loadAiReviews(true);
  if (group === "all") renderEvaOverview();
  if (group === "queue" && window.TaskQueue) TaskQueue.poll(true);
  if (group === "sys") refreshSysTodos(true);
  if (group === "wx" && typeof wxOnTabOpen === "function") wxOnTabOpen();
}
function loadEva() {
  renderEva();
  evaTab(EVA_TAB);
  loadAiMemories(true);     // 「AI 记忆」（别名 / 装箱换算）
  loadAiReviews(false);     // 「AI 自动入库留痕」角标与记录
  renderJstPending();       // 聚水潭待办（内联渲染到 #jstPendingList）
  refreshPopPending();      // 京东 POP SKU 未匹配
  refreshSysTodos();
  if (typeof refreshWxTodos === "function") refreshWxTodos();
  if (window.TaskQueue) TaskQueue.poll(true);
}
function evaRefresh() { renderEva(); refreshEvaBadge(); aiQueueTick(); loadAiMemories(true); loadAiReviews(true); renderJstPending(); refreshPopPending(); refreshSysTodos(true); if (typeof refreshWxTodos === "function") refreshWxTodos(true); if (window.TaskQueue) TaskQueue.poll(true); }
function evaRunQueue() {
  const waiting = AI_QUEUE.filter((j) => j.status === "waiting").length;
  toast(waiting ? `队列里还有 ${waiting} 项，继续识别…` : "队列已全部识别完");
  aiQueueTick();
}
function evaCancelCurrent() { if (AI_QUEUE_CTRL) { AI_QUEUE_CTRL.abort(); toast("已取消当前识别"); } }

/** 各来源的待办数（侧边栏角标、顶部页签、概览卡片共用同一口径） */
function evaCounts() {
  const ai = AI_QUEUE.filter((j) => ["waiting", "running", "done", "error"].includes(j.status)).length;
  const jst = (typeof JST_PENDING_N === "number" ? JST_PENDING_N : 0) || 0;
  const pop = (typeof POP_PENDING_N === "number" ? POP_PENDING_N : 0) || 0;
  const wx = (typeof WX_PENDING_N === "number" ? WX_PENDING_N : 0) || 0;
  const sys = (typeof SYS_TODO_PENDING_N === "number" ? SYS_TODO_PENDING_N : 0) || 0;
  return { ai, jst, pop, wx, sys, total: ai + jst + pop + wx + sys };
}
/** 同步所有角标：侧边栏 / 顶部页签 / 出库页入口按钮；待办中心打开着就顺带刷新概览 */
function evaSyncBadges() {
  const c = evaCounts();
  const qActive = (window.TaskQueue && window.TaskQueue.counts) ? Number(window.TaskQueue.counts.active || 0) : 0;
  const setBadge = (id, n) => { const el = $(id); if (!el) return; el.textContent = n ? String(n) : ""; el.style.display = n ? "" : "none"; };
  setBadge("evaNavBadge", c.total);
  setBadge("evaTabAll", c.total);
  setBadge("evaTabQueue", qActive);
  setBadge("evaTabSys", c.sys);
  setBadge("evaTabAi", c.ai);
  setBadge("evaTabJst", c.jst);
  setBadge("evaTabPop", c.pop);
  setBadge("evaTabWx", c.wx);
  const pg = $("page-eva");
  if (pg && pg.classList.contains("active") && EVA_TAB === "all") renderEvaOverview();
}
/** 全部待办：来源卡片 + 按紧急程度排序的处理清单（点一行直接进入处理） */
function renderEvaOverview() {
  const box = $("evaSources"), list = $("evaAllList");
  if (!box || !list) return;
  const c = evaCounts();
  const aiDone = AI_QUEUE.filter((j) => j.status === "done").length;
  const aiErr = AI_QUEUE.filter((j) => j.status === "error").length;
  const aiRun = AI_QUEUE.filter((j) => ["waiting", "running"].includes(j.status)).length;
  const card = (cls, ico, title, n, sub, tab) =>
    `<button class="todo-card ${n ? cls : ""}" onclick="evaTab('${tab}')">
       <div class="todo-card-top"><svg class="ic"><use href="#${ico}"/></svg><span>${title}</span></div>
       <div class="todo-card-n">${n}</div><div class="todo-card-sub">${sub}</div></button>`;
  const tqc = (window.TaskQueue && window.TaskQueue.counts) || {};
  const tqActive = Number(tqc.active || 0);
  box.innerHTML =
    card(tqActive ? "accent" : "", "i-list", "队列中心", tqActive, `处理中 ${tqc.running || 0} · 排队 ${tqc.queued || 0} · 完成 ${tqc.done || 0}`, "queue") +
    card("accent", "i-todo", "系统待办", c.sys, "财务核对 / 库存事项 / 手动待办", "sys") +
    card("warn", "i-ai", "AI 识别", c.ai, `待审核 ${aiDone} · 识别中/排队 ${aiRun} · 失败 ${aiErr}`, EVA_AI_LAST) +
    card("accent", "i-in", "微信群", c.wx, "包材送货 / 票据自动识别", "wx") +
    card("danger", "i-todo", "聚水潭", c.jst, "新商品没规则 / 要验证码", "jst") +
    card("warn", "i-todo", "京东 POP", c.pop, "SKU 未匹配", "pop");

  const rows = [];
  (typeof SYS_TODO_PENDING_LIST !== "undefined" ? SYS_TODO_PENDING_LIST : []).forEach((t) => rows.push({
    lv: t.priority === "high" ? 0.5 : 1.8,
    tag: `系统·${t.category_label || "待办"}`,
    cls: t.priority === "high" ? "danger" : "accent",
    title: t.title || "系统待办",
    meta: [t.warehouse_name, t.due_date ? `截止 ${t.due_date}` : "", t.created_at].filter(Boolean).join(" · "),
    btn: t.link_page ? "去处理" : "查看",
    act: t.link_page ? `evaTab('sys')` : `evaTab('sys')`,
  }));
  (typeof WX_PENDING_LIST !== "undefined" ? WX_PENDING_LIST : []).forEach((t) => rows.push({
    lv: 1.5, tag: `微信·${t.warehouse_name || t.warehouse_key}`, cls: "accent",
    title: t.title || `${t.group_name} 包材入库待办`,
    meta: `${(t.draft?.lines || []).length} 行 · ${t.created_at || ""}`,
    btn: "审核入库", act: `evaTab('wx');setTimeout(()=>wxOpenTodo(${t.id}),40)`,
  }));
  (EVA_TASKS || []).forEach((t) => rows.push({
    lv: 0, tag: "聚水潭", cls: "danger", title: evaTaskLabel(t).replace(/^⚠\s*/, ""),
    meta: t.created_at || "", btn: "去处理", act: "evaTab('jst')",
  }));
  (POP_PENDING_LIST || []).forEach((t) => rows.push({
    lv: 1, tag: "京东 POP", cls: "warn", title: t.title || "SKU 未匹配",
    meta: t.message || "", btn: "去处理", act: "evaTab('pop')",
  }));
  AI_QUEUE.filter((j) => j.status === "error").forEach((j) => rows.push({
    lv: 2, tag: "AI 失败", cls: "danger", title: evaTitle(j), meta: j.error || "识别失败",
    btn: "重试", act: `evaRetry('${j.id}')`,
  }));
  AI_QUEUE.filter((j) => j.status === "done").forEach((j) => {
    const r0 = j.result || {};
    const ty = r0.type;
    const payTxt = evaPaySummaryText(j);
    const activeLines = (r0.lines || []).filter((ln) => !ln._deleted);
    const tagMap = {
      outbound: "出库待审", stocktake: "盘点待审", expense: "其他收支待审",
      recovery: "二次转手", discount: "价格折让", pay_settle: "账单核销", multi: "复合单据",
    };
    const needInput = r0.status === "need_clarification";
    rows.push({
      lv: needInput ? 2.5 : 3,
      tag: (tagMap[ty] || "入库待审") + (needInput ? "·待选方案" : ""),
      cls: needInput ? "warn" : "accent",
      title: evaTitle(j), meta: `${activeLines.length} ${["expense", "recovery", "discount", "pay_settle"].includes(ty) ? "笔" : "行"} · ${fmtMoney(evaMoney(j))} · ${evaDateSpan(j)}${payTxt ? " · " + payTxt : ""}`,
      btn: needInput ? "去选方案" : "审核提交", act: `evaReview('${j.id}')`,
    });
  });
  AI_QUEUE.filter((j) => ["running", "waiting"].includes(j.status)).forEach((j) => rows.push({
    lv: 4, tag: j.status === "running" ? "识别中" : "排队中", cls: "", title: evaTitle(j), meta: "",
    btn: "查看", act: "evaTab('ai')",
  }));
  rows.sort((x, y) => x.lv - y.lv);
  $("evaAllHint").textContent = rows.length ? `共 ${rows.length} 项，按紧急程度排序` : "";
  list.innerHTML = rows.length
    ? rows.map((r) => `<div class="todo-row">
        <span class="todo-tag ${r.cls}">${esc(r.tag)}</span>
        <div class="todo-main"><b>${esc(r.title)}</b>${r.meta ? `<span class="muted">${esc(r.meta)}</span>` : ""}</div>
        <button class="btn sm secondary" onclick="${r.act}">${r.btn}</button></div>`).join("")
    : `<div class="empty">当前没有待办 🎉</div>`;
}
function renderEva() {
  const running = AI_QUEUE.filter((j) => j.status === "running");
  const waiting = AI_QUEUE.filter((j) => j.status === "waiting");
  const errors = AI_QUEUE.filter((j) => j.status === "error");
  const done = AI_QUEUE.filter((j) => j.status === "done");
  const ins = done.filter((j) => !["outbound", "recovery", "discount", "stocktake", "expense", "pay_settle"].includes((j.result || {}).type));
  const outs = done.filter((j) => ["outbound", "recovery", "discount"].includes((j.result || {}).type));
  const stocks = done.filter((j) => (j.result || {}).type === "stocktake");
  const exps = done.filter((j) => ["expense", "pay_settle"].includes((j.result || {}).type));
  const submitted = AI_QUEUE.filter((j) => j.status === "submitted").length;
  $("evaStats").innerHTML = `
    <div class="stat"><div class="label">识别中 / 排队</div><div class="value">${running.length} / ${waiting.length}</div></div>
    <div class="stat accent"><div class="label">入库待办</div><div class="value">${ins.length}</div></div>
    <div class="stat warn"><div class="label">出库待办</div><div class="value">${outs.length}</div></div>
    <div class="stat"><div class="label">盘点待办</div><div class="value">${stocks.length}</div></div>
    <div class="stat"><div class="label">其他收支待办</div><div class="value">${exps.length}</div></div>
    <div class="stat ${errors.length ? "danger" : "success"}"><div class="label">识别失败</div><div class="value">${errors.length}</div><div class="sub">已提交 ${submitted} 条</div></div>`;
  const setBadge = (id, n) => { const el = $(id); if (!el) return; el.textContent = String(n); el.style.display = n ? "" : "none"; };
  setBadge("evaTabAiQ", running.length + waiting.length + errors.length);
  setBadge("evaTabIn", ins.length);
  setBadge("evaTabOut", outs.length);
  setBadge("evaTabSt", stocks.length);
  setBadge("evaTabExp", exps.length);
  const aiItems = [...running, ...waiting, ...errors];
  // 任务一律「按钮左右排列」，点按钮才展开处理，避免纵向堆一大片
  const row = (items, zone, empty) => items.length
    ? `<div class="eva-btn-row">${items.map((j) => evaItemHtml(j, zone)).join("")}</div>`
    : `<div class="empty">${empty}</div>`;
  $("evaAiList").innerHTML = row(aiItems, "ai", "队列为空。回到「工作台 → AI 智能录入」粘贴票据或输入描述，会自动加入这里。");
  $("evaInList").innerHTML = row(ins, "inbound", "暂无待审核的入库识别结果");
  $("evaOutList").innerHTML = row(outs, "outbound", "暂无待审核的出库识别结果");
  $("evaStList").innerHTML = row(stocks, "stocktake", "暂无待审核的盘点结果（说「盘点…」或传盘点表就会出现在这里）");
  if ($("evaExpList")) $("evaExpList").innerHTML = row(exps, "expense", "暂无待审核的其他收支（说「花了300买碗筷，场租500」就会出现在这里）");
  evaRenderLive();
  evaSyncBadges();
}
/** 一条待办 = 一个按钮（左右排列）；点主按钮打开审核/详情，旁边的 ↻ 重试、✕ 删除 */
function evaItemHtml(j, zone) {
  const r0 = j.result || {};
  const isStockJob = r0.type === "stocktake";
  const activeLines = (r0.lines || []).filter((ln) => !ln._deleted);
  const stockSum = activeLines.reduce((a, ln) => a + (+ln.stock_adjust || 0), 0);
  const payTxt = j.status === "done" ? evaPaySummaryText(j) : "";
  const meta = j.status === "done"
    ? (isStockJob
        ? `${activeLines.length} 行 · 净调整 ${stockSum >= 0 ? "+" : ""}${fmtNum(stockSum)} · ${evaDateSpan(j)}`
        : `${activeLines.length} ${r0.type === "expense" ? "笔" : "行"} · ${fmtMoney(evaMoney(j))} · ${evaDateSpan(j)}`)
    : (j.status === "running" ? "识别中…" : (j.status === "waiting" ? "等待识别…" : ""));
  const draftTag = (j.status === "done" && j.draft_at) ? " · ✎已暂存" : "";   // 你改过并暂存过（打开会带着修改）
  const errTag = (j.status === "done" && j.submit_error) ? ` <span class="ai-pay-tag unpaid" title="${esc(j.submit_error)}">上次提交失败</span>` : "";
  const payBadge = payTxt ? ` <span class="ai-pay-tag ${payTxt.includes("待付") ? "unpaid" : "partial"}">${esc(payTxt)}</span>` : "";
  const ck = zone === "ai" ? "" : `<input type="checkbox" class="eva-ck" data-id="${j.id}" title="勾选后可批量提交" />`;
  const side = zone === "ai"
    ? `<button class="btn sm secondary eva-chip-mini" title="重新识别" onclick="evaRetry('${j.id}')">↻</button>
       <button class="btn sm secondary eva-chip-mini" title="删除这条待办" onclick="evaDelete('${j.id}')">✕</button>`
    : `<button class="btn sm secondary eva-chip-mini" title="删除这条待办" onclick="evaDelete('${j.id}')">✕</button>`;
  const label = `${esc(j.source || (j.kind === "image" ? "票据" : "文字"))} · ${esc(evaTitle(j).slice(0, 16))}`;
  return `<span class="eva-chip s-${j.status}">
      ${ck}
      <button class="eva-chip-main" title="${esc(j.submit_error || j.error || "点开核对 / 提交：" + evaTitle(j))}" onclick="evaOpen('${j.id}')">${label}<span class="muted">${esc(meta + draftTag)}</span>${errTag}${payBadge}</button>
      ${side}
    </span>`;
}
/** 点待办按钮：已识别好的直接打开审核框；失败的重试；其余只是提示 */
function evaOpen(id) {
  const j = AI_QUEUE.find((x) => x.id === id);
  if (!j) return;
  if (j.status === "done") evaReview(id);
  else if (j.status === "error") evaRetry(id);
  else toast(j.status === "running" ? "这条正在识别中…" : "这条还在排队，识别完会自动出现在待办里");
}
function evaReview(id) {
  const j = AI_QUEUE.find((x) => x.id === id);
  if (!j || !j.result) return;
  AI_QUEUE_CURRENT = id;
  AI_THINK_TEXT = j.think || "";        // 让确认框里的「思考过程」显示这条任务的
  openAiConfirm(j.result);
}
async function evaDelete(id) {
  const j = AI_QUEUE.find((x) => x.id === id);
  if (!j) return;
  if (!(await uiConfirm(`删除这条待办？\n${evaTitle(j)}`))) return;
  AI_QUEUE = AI_QUEUE.filter((x) => x.id !== id);
  AI_QUEUE_FILES.delete(id);
  aiQueueSave(); renderEva(); refreshEvaBadge();
}
function evaRetry(id) {
  const j = AI_QUEUE.find((x) => x.id === id);
  if (!j) return;
  if (j.status === "running") { toast("这条正在识别中，等这次跑完再重试"); return; }
  // 原图：内存里的 File 优先；识别成功后会释放，此时用当时存下的票据地址（result.image_url）再取回来
  const savedUrl = j.image_url || (j.result && j.result.image_url) || "";
  if (j.kind === "image" && !AI_QUEUE_FILES.has(j.id) && !savedUrl) {
    toast("原图已丢失（没存下票据地址），请回到工作台重新粘贴这张图片");
    return;
  }
  j.status = "waiting"; j.error = ""; j.think = ""; j.answer = "";
  aiQueueSave(); renderEva(); refreshEvaBadge(); aiQueueTick();
}
/** 待办结果 → 提交用的明细行（与确认框里的行结构一致） */
function evaRowsOf(job) {
  const r = job.result || {};
  if (r.type === "multi") return r.actions || [];
  if (r.type === "recovery") {
    return (r.lines || []).filter((ln) => !ln._deleted && ln.product_id && (+ln.quantity || 0) > 0);
  }
  if (r.type === "discount") {
    return (r.lines || []).filter((ln) => !ln._deleted && ln.product_id && (+ln.discount_amount || 0) > 0);
  }
  if (r.type === "pay_settle") {
    return (r.lines || []).filter((ln) => !ln._deleted && ln.selected && ln.kind && ln.id);
  }
  if (r.type === "expense") {
    return (r.lines || []).filter((ln) => !ln._deleted && (+ln.amount || 0) > 0).map((ln) => {
      const kind = ln.kind === "income" ? "income" : "expense";
      const payStatus = kind === "income" ? "paid" : (aiPayStatusOf(ln) === "unpaid" ? "unpaid" : "paid");
      return {
        kind,
        category: (ln.category || "其他").trim(),
        amount: round2(Math.abs(+ln.amount || 0)),
        fee: kind === "income" ? 0 : round2(Math.max(0, +ln.fee || 0)),
        pay_status: payStatus,
        date: ln.date || r.date || today(),
        remark: (ln.remark || "").trim(),
      };
    });
  }
  aiMergeDupLines(r);   // 老结果兜底：同种商品合并成一行（数量累加），批量提交才不会在同一商品上反复调整
  return (r.lines || []).filter((ln) => !ln._deleted && (ln.product_id || ln.new_product)).map((ln) => {
    const payStatus = aiPayStatusOf(ln);
    return {
      product_id: ln.product_id || 0,
      new_product: ln.product_id ? null : (ln.new_product || { name: ln.recognized_name || ln.product_name || "", category: ln.category || "stock", unit: ln.unit || "个" }),
      // 盘点：数量用「增减量」（后端已按 实盘数 − 当前库存 算好）
      quantity: r.type === "stocktake" ? (+ln.stock_adjust || 0) : (+ln.quantity || 0),
      unit: (r.type === "stocktake" ? (ln.stock_unit || ln.unit) : ln.unit) || "个",
      unit_price: +ln.unit_price || 0,
      pay_status: payStatus,
      paid: payStatus === "paid",
      paid_amount: payStatus === "partial" ? round2(+ln.paid_amount || 0) : 0,
      adjust_amount: round2(+ln.adjust_amount || 0),
      freight: round2(Math.max(0, +ln.freight || 0)),
      handling: round2(Math.max(0, +ln.handling || 0)),
      fee: round2(Math.max(0, +ln.fee || 0)),
      date: ln.date || r.date || today(),
      auto_created: !!ln.auto_created,
    };
  });
}
/** 勾选后批量提交（逐条加入后台队列串行处理，不再阻塞界面） */
async function evaSubmitChecked(type) {
  return ActionGuard.run(`evaBatch:${type}`, async () => {
    const boxId = { inbound: "evaInList", outbound: "evaOutList", stocktake: "evaStList", expense: "evaExpList" }[type] || "evaInList";
    const label = { inbound: "入库", outbound: "出库", stocktake: "盘点", expense: "其他收支" }[type] || "入库";
    const ids = [...document.querySelectorAll(`#${boxId} .eva-ck:checked`)].map((x) => x.dataset.id);
    if (!ids.length) { toast("请先勾选要提交的待办（也可以在每条上点「审核提交」逐个核对）"); return; }
    const jobs = ids.map((id) => AI_QUEUE.find((j) => j.id === id)).filter((j) => j && j.result && j.status === "done");
    if (!jobs.length) return;
    const bad = jobs.filter((j) => !evaRowsOf(j).length);
    if (bad.length) { toast(`有 ${bad.length} 条没有可提交的明细行，请先逐条审核`); return; }
    const tip = type === "stocktake"
      ? "：按增减量调整库存（可在「库存 → 盘点记录」回退）"
      : "，日期用每行自己的单据日期";
    const baseMsg = `批量加入队列提交 ${jobs.length} 条${label}待办？\n（后台依次安全处理，可先离开本页；进度见「队列中心」${tip}）`;
    const priceWarn = type === "inbound"
      ? inboundPriceWarnings(jobs.flatMap((j) => evaRowsOf(j)))
      : [];
    if (!(await uiConfirm(priceWarn.length ? priceConfirmText(priceWarn, baseMsg) : baseMsg))) return;
    const op = (CURRENT_USER && (CURRENT_USER.name || CURRENT_USER.username)) || "";
    let okN = 0;
    for (const j of jobs) {
      const r = j.result || {};
      try {
        const res = await TaskQueue.enqueue({
          channel: "doc",
          task_type: "ai_doc_submit",
          title: `AI 批量${label}：${evaTitle(j)}`,
          summary: `${evaRowsOf(j).length} 行`,
          dedupe_key: `ai_submit:${j.id}`,
          allow_recent_done_dedupe_sec: 5,
          payload: {
            type,
            party: type === "outbound" ? (r.customer || "") : (type === "inbound" ? (r.supplier || "") : ""),
            remark: r.remark || "",
            imageUrl: r.image_url || "",
            rows: evaRowsOf(j),
            op,
            charges: type === "outbound" ? aiChargesFromResult(r) : null,
            date: r.date || today(),
            ai_job_id: j.id,
          },
        });
        j.status = "submitting";
        j.queue_task_id = res.queue_task_id;
        j.submit_error = "";
        aiQueueSave();
        okN++;
      } catch (e) {
        toast(`「${evaTitle(j)}」入队失败：${e.message}`);
      }
    }
    toast(`已加入队列 ${okN}/${jobs.length} 条，后台正在依次处理`, 3800);
    renderEva(); refreshEvaBadge();
  }, { loadingText: "入队中…" });
}

/* ---------- 提交单据（确认框 & 待办批量提交共用） ----------
   rows: [{ product_id, new_product, quantity, unit, unit_price, paid, date, auto_created }] */
async function submitDocRows({ type, party, remark, imageUrl, rows, op, charges, fee = 0, date = "", skipPriceCheck = false }) {
  const inv = imageUrl ? `[票据] ${imageUrl}` : "";
  if (type === "multi") {
    let total = 0;
    for (const act of (rows || [])) {
      const subRows = evaRowsOf({ result: act });
      const n = await submitDocRows({
        type: act.type,
        party: act.type === "outbound" ? (act.customer || "") : (act.supplier || ""),
        remark: act.remark || remark || "",
        imageUrl: act.image_url || imageUrl || "",
        rows: subRows,
        op,
        charges: act.type === "outbound" ? aiChargesFromResult(act) : null,
        fee: act.fee || 0,
        date: act.date || date || today(),
        skipPriceCheck: true,
      });
      if (n) total += n;
    }
    return total;
  }
  if (type === "recovery") {
    let n = 0;
    for (const r of (rows || [])) {
      const qty = Math.max(0, +r.quantity || 0);
      if (!r.product_id || !(qty > 0)) continue;
      const rev = round2(Math.max(0, +r.revenue || 0));
      const outPrice = +r.out_price || (qty > 0 ? +(rev / qty).toFixed(4) : 0);
      const cm = ["auto", "batches", "custom"].includes(r.cost_mode) ? r.cost_mode : "auto";
      const rmk = [r.remark || "", r.cost_note || "", remark || "", inv].filter(Boolean).join(" ");
      await api("/api/outbounds/quick-recovery", "POST", {
        date: r.date || date || today(),
        product_id: r.product_id,
        unit: r.unit || "公斤",
        in_quantity: +r.in_quantity || 0,
        in_price: +r.in_price || 0,
        out_quantity: qty,
        out_price: outPrice,
        customer: r.customer || party || "",
        remark: rmk,
        cost_mode: cm,
        cost_unit_price: cm === "auto" ? null : (r.cost_unit_price != null ? +r.cost_unit_price : null),
      });
      n++;
    }
    return n;
  }
  if (type === "discount") {
    let n = 0;
    for (const r of (rows || [])) {
      const amt = round2(Math.abs(+r.discount_amount || 0));
      if (!r.product_id || !(amt > 0)) continue;
      const qty = Math.max(0, +r.qty || 0);
      await api("/api/outbounds/price-discount", "POST", {
        product_id: r.product_id,
        date: r.date || date || today(),
        discount_amount: amt,
        qty,
        per_unit_discount: qty > 0 ? +(amt / qty).toFixed(4) : 0,
        customer: r.customer || party || "",
        remark: [r.remark || "", remark || "", inv].filter(Boolean).join(" "),
      });
      n++;
    }
    return n;
  }
  if (type === "pay_settle") {
    let n = 0;
    const feeNum = round2(Math.max(0, +fee || 0));
    const payDay = date || today();
    for (let k = 0; k < (rows || []).length; k++) {
      const r = rows[k];
      if (!r.kind || !r.id) continue;
      await api("/api/payables/pay", "POST", {
        kind: r.kind,
        id: r.id,
        paid: true,
        fee: k === 0 ? feeNum : 0,
        date: payDay,
      });
      n++;
    }
    return n;
  }
  if (type === "expense") {
    let n = 0;
    for (const r of (rows || [])) {
      const amt = round2(Math.abs(+r.amount || 0));
      if (!(amt > 0)) continue;
      const kind = r.kind === "income" ? "income" : "expense";
      const rmk = [r.remark || "", remark || "", inv].filter(Boolean).join(" ");
      await api("/api/other-expenses", "POST", {
        category: (r.category || "其他").trim(),
        amount: amt,
        fee: kind === "income" ? 0 : round2(Math.max(0, +r.fee || 0)),
        date: r.date || today(),
        remark: rmk,
        pay_status: kind === "income" ? "paid" : (r.pay_status === "unpaid" ? "unpaid" : "paid"),
        kind,
      });
      n++;
    }
    return n;
  }
  // 入库单价变动确认放在「创建新商品」之前：用户取消时不会留下半成品商品档案
  if (type === "inbound") {
    // 先校验已有商品的入库单位是否在换算表内（防止把「张」强塞进按「包」记账的商品）
    for (let k = 0; k < rows.length; k++) {
      const r = rows[k];
      if (!r.product_id || !(Number(r.quantity) > 0)) continue;
      const p = PRODUCTS.find((x) => x.id === +r.product_id);
      if (!p) continue;
      const conv = p.conversions || {};
      const u = (r.unit || "").trim();
      if (!u || !(u in conv) || !(Number(conv[u]) > 0)) {
        const du = defaultUnit(p);
        throw new Error(`第 ${k + 1} 行「${p.name}」不支持按「${u || "空"}」入库（该商品记账单位为「${du}」），请先折算成「${du}」并核对数量与单价，或新建商品`);
      }
    }
  }
  if (type === "inbound" && !skipPriceCheck) {
    const priceWarn = inboundPriceWarnings(rows.map((r) => ({
      product_id: r.product_id, unit: r.unit, unit_price: r.unit_price,
    })));
    if (priceWarn.length && !(await uiConfirm(priceConfirmText(priceWarn, `${rows.length} 行入库`)))) return null;
  }
  // 1) 先创建确认为新物品的商品档案（同名已存在则复用）
  const pend = rows.filter((r) => !r.product_id && r.new_product);
  if (pend.length) {
    const d = await api("/api/ai/products", "POST", {
      items: pend.map((r) => ({
        name: (r.new_product.name || "").trim(),
        category: r.new_product.category || "stock",
        unit: r.unit || r.new_product.unit || "个",
      })),
    });
    (d.items || []).forEach((it, k) => { if (pend[k]) pend[k].product_id = it.product_id; });
    PRODUCTS = await api("/api/products");
  }
  const ok = rows.filter((r) => r.product_id);
  if (!ok.length) throw new Error("商品创建失败，请稍后重试");
  // 2) 写单据：盘点走既有「盘点调整」的 +/- 增减模式；入库逐行建单；出库按「日期 + 付款状态」分单
  if (type === "stocktake") {
    let n = 0;
    for (const r of ok) {
      const d = +r.quantity || 0;                       // 增减量（±，按展示单位）
      if (!d) continue;                                 // 增减为 0：等于没调整，跳过
      // 既有接口是「库存 → 盘点调整」用的 POST /api/adjust（相对增减），别再写错路径（曾误写 /api/inventory/adjust → 404）
      await api("/api/adjust", "POST", {
        product_id: r.product_id,
        date: r.date,
        quantity: `${d > 0 ? "+" : ""}${+d.toFixed(6)}`,  // 既有接口要求带符号的相对调整串
        unit: r.unit,
        remark: [remark, inv].filter(Boolean).join(" ") || "AI盘点",
      });
      n++;
    }
    return n;
  }
  if (type === "inbound") {
    for (const r of ok) {
      const rmk = [inv, r.auto_created ? "[AI自动新增]" : "", remark].filter(Boolean).join(" ");
      const payStatus = ["paid", "partial", "unpaid"].includes(r.pay_status)
        ? r.pay_status
        : (r.paid === false ? "unpaid" : "paid");
      await api("/api/inbounds", "POST", {
        product_id: r.product_id, unit: r.unit, quantity: r.quantity, unit_price: r.unit_price,
        supplier: party, operator: op, date: r.date, remark: rmk,
        pay_status: payStatus,
        paid_amount: payStatus === "partial" ? round2(+r.paid_amount || 0) : 0,
        adjust_amount: round2(+r.adjust_amount || 0),
        freight: round2(Math.max(0, +r.freight || 0)),
        handling: round2(Math.max(0, +r.handling || 0)),
        fee: round2(Math.max(0, +r.fee || 0)),
      });
    }
  } else {
    const groups = new Map();
    ok.forEach((r) => {
      const pay = r.pay_status === "unpaid" || r.paid === false ? "unpaid" : "paid";
      const key = `${r.date}|${pay}`;
      if (!groups.has(key)) groups.set(key, { date: r.date, pay, rows: [] });
      groups.get(key).rows.push(r);
    });
    // 附加项（包材/快递/固定成本）只挂在「只有一张单」的情况下；多张单（不同日期/付款状态）
    // 时按整单算的金额没法分摊，就不自动挂，避免把一笔包材记到每张单上重复计。
    const useCharges = charges && groups.size === 1 ? charges : null;
    for (const g of groups.values()) {
      const lines = g.rows.map((r) => ({ product_id: r.product_id, unit: r.unit, quantity: r.quantity, price: r.unit_price }));
      const payload = {
        customer: party, operator: op, date: g.date,
        remark: [inv, remark, useCharges && useCharges.remark].filter(Boolean).join(" "),
        lines, pack_lines: useCharges ? useCharges.pack_lines : [], pay_status: g.pay,
      };
      if (useCharges) {
        // 固定成本（工时/胶带等按金额记的）与实收口径一起提交，口径与确认框显示的一致
        payload.pack_fee_total = useCharges.fee_total || 0;
        payload.settle_cats = String(useCharges.settle_cats || "").split(",").filter(Boolean);
        payload.auto_express = useCharges.auto_express !== false;
      }
      await api("/api/outbounds", "POST", payload);
    }
  }
  return ok.length;
}

/* =============== 备注附件 =============== */
/* 备注里以 /uploads/xxx 形式保存附件（AI 票据与手动上传的图片/文件共用同一格式）。
   字符集与后端落盘文件名一致（见 backend/app/routers/uploads.py）。 */
const REMARK_UPLOAD_RE = () => new RegExp(escRe(ROUTES.uploads) + "\\/[A-Za-z0-9_.\\-\\u4e00-\\u9fff]+", "g");

function escRe(s) { return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }

/** 是否图片附件（决定渲染成缩略图还是下载链接） */
function isImageUrl(url) { return /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(url || ""); }

/** 附件展示名：去掉 attach_<时间戳>_ 前缀，还原可读文件名 */
function attachName(url) {
  const n = String(url || "").split("/").pop() || "附件";
  return n.replace(/^attach_\d{8}_\d{6}_\d+_/, "") || n;
}

/** 备注 → 有序段落：[{text}] 或 [{url, name, isImage}] */
function splitRemark(rmk) {
  const text = String(rmk || "");
  const re = REMARK_UPLOAD_RE();
  const segs = [];
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) segs.push({ text: text.slice(last, m.index) });
    segs.push({ url: m[0], name: attachName(m[0]), isImage: isImageUrl(m[0]) });
    last = m.index + m[0].length;
  }
  if (last < text.length) segs.push({ text: text.slice(last) });
  return segs.filter((s) => s.url || s.text.trim());
}

/* 备注渲染：文本原样（换行转 <br>），图片附件显示缩略图，其他文件显示下载链接。
   opts.compact=true：附件只出标签、不加载缩略图（列表页一屏几十条备注全是票据图时，
   浏览器会连发几十个图片请求、把接口请求都挤慢；点标签照样能预览）。
   缩略图用固定 64×64 方块裁切（样式见 style.css .remark-thumb）：票据多是竖长图，
   若按固定高度缩放，宽度只剩几像素，看上去像附件丢了。 */
/* 备注渲染：文本原样（换行转 <br>），单张图片显示缩略图，多张图片聚合成带「N张」角标的叠放图，
   点击打开多图画廊浮层（支持左右切换、缩略图条、滚轮与按钮放大）。 */
const __REMARK_GALLERIES = new Map();
let __REMARK_GAL_SEQ = 0;

function openRemarkGallery(gid, idx) {
  const list = __REMARK_GALLERIES.get(gid);
  if (!list || !list.length) return;
  const i = Math.max(0, Math.min(Number(idx) || 0, list.length - 1));
  openAttachmentPreview(list[i].url, list[i].name, list, i);
}

function renderRemarkHtml(rmk, opts) {
  if (!rmk) return "—";
  const compact = !!(opts && opts.compact);
  const segs = splitRemark(rmk);
  const imgs = segs.filter((s) => s.url && s.isImage);
  let galId = 0;
  if (imgs.length > 0) {
    galId = ++__REMARK_GAL_SEQ;
    if (__REMARK_GALLERIES.size > 600) __REMARK_GALLERIES.clear();
    __REMARK_GALLERIES.set(galId, imgs.map((x, idx) => ({ url: x.url, name: `票据 ${idx + 1}/${imgs.length} · ${x.name}` })));
  }
  let imgRendered = false;
  return segs.map((s) => {
    if (s.text !== undefined) return esc(s.text).replace(/\n/g, "<br />");
    const u = routePath(s.url);
    if (!s.isImage) {
      return `<a class="attach-link" href="${u}" target="_blank" title="${esc(s.name)} — 点击预览" onclick="openAttachmentPreview('${s.url}','${esc(s.name)}');return false;">📎 ${esc(s.name)}</a>`;
    }
    if (imgs.length > 1) {
      if (imgRendered) return "";
      imgRendered = true;
      const firstU = routePath(imgs[0].url);
      if (compact) {
        return `<a class="attach-link" href="${firstU}" title="点击查看全部 ${imgs.length} 张票据" onclick="openRemarkGallery(${galId},0);return false;">🖼 ${imgs.length} 张票据</a>`;
      }
      return `<span class="remark-gallery" onclick="openRemarkGallery(${galId},0)" title="共 ${imgs.length} 张票据 — 点击放大并切换查看">` +
        `<span class="remark-gallery-stack"><img src="${firstU}" alt="票据" loading="lazy" decoding="async" /><span class="remark-gallery-badge">${imgs.length}张</span></span>` +
        `</span>`;
    }
    if (compact) {
      return `<a class="attach-link" href="${u}" title="${esc(s.name)} — 点击预览" onclick="openRemarkGallery(${galId},0);return false;">🖼 ${esc(s.name)}</a>`;
    }
    return `<span class="remark-thumb" onclick="openRemarkGallery(${galId},0)" title="${esc(s.name)} — 点击查看大图"><img src="${u}" alt="${esc(s.name)}" loading="lazy" decoding="async" /></span>`;
  }).join("");
}

/* 附件点击预览：支持单图 & 多图画廊（左右切换、底部缩略图条、滚轮/按钮缩放、拖拽平移、Esc关闭） */
let __prevLayer = null;
let __prevState = null;

function __prevKeydown(e) {
  if (!__prevState) return;
  if (e.key === "Escape") closeAttachmentPreview();
  else if (e.key === "ArrowLeft") __prevStep(-1);
  else if (e.key === "ArrowRight") __prevStep(1);
  else if (e.key === "+" || e.key === "=") __prevZoom(0.25);
  else if (e.key === "-") __prevZoom(-0.25);
  else if (e.key === "0") __prevResetZoom();
}

function closeAttachmentPreview() {
  if (__prevLayer) { __prevLayer.remove(); __prevLayer = null; }
  __prevState = null;
  document.removeEventListener("keydown", __prevKeydown);
}

function __prevApplyTransform() {
  if (!__prevState) return;
  const { img, zoomLbl, scale, tx, ty, isLong, baseW } = __prevState;
  if (isLong && baseW) {
    // 长图模式通过调整实际宽度缩放，原生滚动条始终与图片尺寸一致，不裁切、不压扁
    img.style.width = `${Math.round(baseW * scale)}px`;
    img.style.height = "auto";
    img.style.transform = "";
  } else {
    img.style.transform = `translate(${tx}px, ${ty}px) scale(${scale})`;
  }
  if (zoomLbl) zoomLbl.textContent = `${Math.round(scale * 100)}%`;
}

function __prevResetZoom() {
  if (!__prevState) return;
  __prevState.scale = 1;
  __prevState.tx = 0;
  __prevState.ty = 0;
  __prevApplyTransform();
}

function __prevZoom(delta) {
  if (!__prevState) return;
  const next = Math.max(0.5, Math.min(5, Number((__prevState.scale + delta).toFixed(2))));
  __prevState.scale = next;
  if (next <= 1) { __prevState.tx = 0; __prevState.ty = 0; }
  __prevApplyTransform();
}

function __prevStep(dir) {
  if (!__prevState || __prevState.items.length <= 1) return;
  const n = __prevState.items.length;
  __prevShowIndex((__prevState.idx + dir + n) % n);
}

function __prevShowIndex(i) {
  if (!__prevState) return;
  const item = __prevState.items[i];
  if (!item) return;
  __prevState.idx = i;
  const u = routePath(item.url);
  __prevState.scale = 1;
  __prevState.tx = 0;
  __prevState.ty = 0;
  __prevState.isLong = false;
  __prevState.baseW = 0;
  if (__prevState.stage) {
    __prevState.stage.classList.remove("long");
    __prevState.stage.scrollTop = 0;
    __prevState.stage.scrollLeft = 0;
  }
  __prevState.img.style.width = "";
  __prevState.img.style.height = "";
  __prevState.img.style.transform = "";
  if (__prevState.capEl) __prevState.capEl.textContent = "滚轮可放大/缩小 · 点击空白处或按 Esc 关闭";
  __prevState.img.src = u;
  __prevState.img.alt = item.name || "附件";
  __prevState.titleEl.textContent = item.name || "票据凭证";
  if (__prevState.countEl) __prevState.countEl.textContent = `${i + 1} / ${__prevState.items.length}`;
  if (__prevState.openBtn) __prevState.openBtn.onclick = (ev) => { ev.stopPropagation(); window.open(u, "_blank"); };
  if (__prevState.thumbEls) {
    __prevState.thumbEls.forEach((el, k) => el.classList.toggle("active", k === i));
  }
  __prevApplyTransform();
}

function openAttachmentPreview(url, name, gallery, startIdx) {
  const u = routePath(url);
  const label = name || "附件";
  const hasGallery = Array.isArray(gallery) && gallery.length > 0;
  if (!hasGallery && !/^(blob|data):/i.test(u) && !/\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(u)) {
    window.open(u, "_blank");
    return;
  }
  closeAttachmentPreview();
  const items = hasGallery ? gallery : [{ url, name: label }];
  const initIdx = hasGallery ? Math.max(0, Math.min(Number(startIdx) || 0, items.length - 1)) : 0;

  const lay = document.createElement("div");
  lay.className = "attach-preview";

  // 顶栏：计数 + 标题 + 缩放与关闭按钮
  const bar = document.createElement("div");
  bar.className = "attach-preview-bar";
  bar.addEventListener("click", (ev) => ev.stopPropagation());

  let countEl = null;
  if (items.length > 1) {
    countEl = document.createElement("span");
    countEl.className = "attach-preview-count";
    bar.appendChild(countEl);
  }
  const titleEl = document.createElement("div");
  titleEl.className = "attach-preview-title";
  bar.appendChild(titleEl);

  const mkBtn = (txt, title, fn) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "attach-preview-btn";
    b.textContent = txt;
    b.title = title;
    b.addEventListener("click", (ev) => { ev.stopPropagation(); fn(ev); });
    return b;
  };
  const zoomLbl = document.createElement("span");
  zoomLbl.style.cssText = "min-width:44px;text-align:center;font-size:12px;opacity:.9;";
  zoomLbl.textContent = "100%";

  bar.appendChild(mkBtn("－", "缩小 (-)", () => __prevZoom(-0.25)));
  bar.appendChild(zoomLbl);
  bar.appendChild(mkBtn("＋", "放大 (+)", () => __prevZoom(0.25)));
  bar.appendChild(mkBtn("重置", "重置缩放 (0)", () => __prevResetZoom()));
  const openBtn = mkBtn("新窗口", "在新标签页打开原图", () => {});
  bar.appendChild(openBtn);
  bar.appendChild(mkBtn("✕ 关闭", "关闭 (Esc)", () => closeAttachmentPreview()));

  // 中间主图区
  const stage = document.createElement("div");
  stage.className = "attach-preview-stage";

  const img = document.createElement("img");
  img.className = "attach-preview-img";
  img.draggable = false;
  img.addEventListener("click", (ev) => ev.stopPropagation());
  img.addEventListener("load", () => {
    if (!__prevState || !img.naturalWidth || !img.naturalHeight) return;
    const nw = img.naturalWidth;
    const nh = img.naturalHeight;
    const ratio = nh / nw;
    // 竖长截图（如手机订单/聊天长图）：按合适宽度等比展示 + 上下滚动，避免被 max-height 压扁或缩成细条
    if (ratio >= 1.8) {
      __prevState.isLong = true;
      const targetW = Math.min(window.innerWidth * 0.84, Math.max(Math.min(nw, 760), 540));
      __prevState.baseW = Math.round(targetW);
      stage.classList.add("long");
      stage.scrollTop = 0;
      if (__prevState.capEl) __prevState.capEl.textContent = "长图模式：滚轮上下浏览 · Ctrl+滚轮或右上角缩放 · 点击空白处或按 Esc 关闭";
      __prevApplyTransform();
      return;
    }
    // 普通小图（如微信缩略图）：按宽高比安全放大，绝不超过视口高度造成拉伸变形
    if (nw < 460 && __prevState.scale === 1) {
      const maxWByH = (window.innerHeight * 0.74) * (nw / nh);
      const targetW = Math.min(window.innerWidth * 0.72, maxWByH, Math.max(nw * 2.4, 520));
      if (targetW > nw) {
        img.style.width = `${Math.round(targetW)}px`;
        img.style.height = "auto";
      }
    }
  });
  img.addEventListener("error", () => {
    if (__prevState) __prevState.titleEl.textContent = "图片加载失败：" + (items[__prevState.idx]?.name || "");
  });
  // 滚轮：普通图直接缩放；长图默认上下滚动浏览，按住 Ctrl+滚轮缩放
  stage.addEventListener("wheel", (ev) => {
    if (__prevState && __prevState.isLong && !ev.ctrlKey) return;
    ev.preventDefault();
    __prevZoom(ev.deltaY < 0 ? 0.2 : -0.2);
  }, { passive: false });
  // 拖拽平移（普通图放大后使用）
  let dragStart = null;
  img.addEventListener("mousedown", (ev) => {
    if (!__prevState || __prevState.isLong || __prevState.scale <= 1) return;
    ev.preventDefault();
    dragStart = { x: ev.clientX - __prevState.tx, y: ev.clientY - __prevState.ty };
    img.classList.add("dragging");
  });
  lay.addEventListener("mousemove", (ev) => {
    if (!dragStart || !__prevState) return;
    __prevState.tx = ev.clientX - dragStart.x;
    __prevState.ty = ev.clientY - dragStart.y;
    __prevApplyTransform();
  });
  const endDrag = () => { dragStart = null; img.classList.remove("dragging"); };
  lay.addEventListener("mouseup", endDrag);
  lay.addEventListener("mouseleave", endDrag);

  stage.appendChild(img);

  if (items.length > 1) {
    const prevBtn = document.createElement("button");
    prevBtn.type = "button";
    prevBtn.className = "attach-nav-btn attach-nav-prev";
    prevBtn.innerHTML = "&#8249;";
    prevBtn.title = "上一张 (←)";
    prevBtn.addEventListener("click", (ev) => { ev.stopPropagation(); __prevStep(-1); });

    const nextBtn = document.createElement("button");
    nextBtn.type = "button";
    nextBtn.className = "attach-nav-btn attach-nav-next";
    nextBtn.innerHTML = "&#8250;";
    nextBtn.title = "下一张 (→)";
    nextBtn.addEventListener("click", (ev) => { ev.stopPropagation(); __prevStep(1); });

    stage.appendChild(prevBtn);
    stage.appendChild(nextBtn);
  }

  // 底部缩略图条（多图时显示）
  const thumbEls = [];
  let thumbsBar = null;
  if (items.length > 1) {
    thumbsBar = document.createElement("div");
    thumbsBar.className = "attach-preview-thumbs";
    thumbsBar.addEventListener("click", (ev) => ev.stopPropagation());
    items.forEach((it, idx) => {
      const tb = document.createElement("div");
      tb.className = "attach-preview-thumb";
      tb.title = it.name || `第 ${idx + 1} 张`;
      const ti = document.createElement("img");
      ti.src = routePath(it.url);
      ti.alt = it.name || "";
      tb.appendChild(ti);
      tb.addEventListener("click", (ev) => { ev.stopPropagation(); __prevShowIndex(idx); });
      thumbsBar.appendChild(tb);
      thumbEls.push(tb);
    });
  }

  lay.appendChild(bar);
  lay.appendChild(stage);
  let capEl = null;
  if (thumbsBar) lay.appendChild(thumbsBar);
  else {
    capEl = document.createElement("div");
    capEl.className = "attach-preview-cap";
    capEl.textContent = "滚轮可放大/缩小 · 点击空白处或按 Esc 关闭";
    lay.appendChild(capEl);
  }

  // 点击空白遮罩即可关闭
  lay.addEventListener("click", (ev) => {
    if (ev.target === lay || ev.target === stage) closeAttachmentPreview();
  });

  document.body.appendChild(lay);
  document.addEventListener("keydown", __prevKeydown);
  __prevLayer = lay;
  __prevState = { items, idx: initIdx, stage, img, titleEl, countEl, zoomLbl, openBtn, thumbEls, capEl, scale: 1, tx: 0, ty: 0, isLong: false, baseW: 0 };
  __prevShowIndex(initIdx);
}

/* 备注附件与文本分离存放：文本框只保留用户输入的纯文本，附件统一以标签展示；
   提交时再拼接为「纯文本\n/uploads/xxx」，与后端存储格式保持一致（列表/移动端读取不受影响）。 */
const REMARK_ATTACH = {};   // textareaId -> [{ url, name, isImage }]

/** 备注最终值（提交用）：纯文本 + 附件路径，与历史数据格式一致 */
function remarkValue(textareaId) {
  const ta = $(textareaId);
  const text = ((ta && ta.value) || "").trim();
  const urls = (REMARK_ATTACH[textareaId] || []).map((f) => f.url);
  return [text, ...urls].filter(Boolean).join("\n");
}

/** 回填备注（编辑场景）：把已有 /uploads/xxx 拆到附件区，文本框只留纯文本 */
function setRemarkValue(textareaId, remark) {
  const ta = $(textareaId);
  if (!ta) return;
  const segs = splitRemark(remark || "");
  REMARK_ATTACH[textareaId] = segs.filter((s) => s.url).map((s) => ({ url: s.url, name: s.name, isImage: s.isImage }));
  ta.value = segs.filter((s) => s.text !== undefined).map((s) => s.text).join("").trim();
  renderRemarkAttachments(textareaId);
}

/** 清空备注及其附件 */
function clearRemarkField(textareaId) {
  const ta = $(textareaId);
  if (ta) ta.value = "";
  REMARK_ATTACH[textareaId] = [];
  renderRemarkAttachments(textareaId);
}

/** 上传备注附件：只登记到附件区并展示标签，不写入文本框。
     source 可以是文件选择 input 元素，或粘贴传入的 FileList / File[]。 */
async function uploadRemarkFiles(textareaId, source) {
  let files;
  if (source && typeof source.files !== "undefined") {
    // ⚠️ 必须先取文件、再清空 value：给 input.value 赋空串会同时清空 FileList，
    // 反过来的话取出的是空数组 → 直接 return，用户看到的就是「选了文件没反应」。
    files = Array.from(source.files || []);
    source.value = "";            // 允许重复选择同一个文件（必须在取值之后清空）
  } else if (source && typeof source[Symbol.iterator] === "function") {
    files = Array.from(source);   // 粘贴：FileList / File[]
  } else {
    files = [];
  }
  if (!files.length) return;
  const list = REMARK_ATTACH[textareaId] = REMARK_ATTACH[textareaId] || [];
  try {
    for (const f of files) {
      const r = await apiUpload("/api/uploads", f);
      list.push({ url: r.url, name: r.name || attachName(r.url), isImage: r.is_image });
    }
    renderRemarkAttachments(textareaId);
    toast(`已添加 ${files.length} 个附件`);
  } catch (e) { toast("附件上传失败：" + e.message); }
}

/** 备注栏支持 Ctrl+V 粘贴图片 / 文件；剪贴板无附件时维持默认文本粘贴 */
function pasteRemarkFiles(textareaId, event) {
  const items = (event.clipboardData && event.clipboardData.items) || [];
  const text = (event.clipboardData && typeof event.clipboardData.getData === "function")
    ? (event.clipboardData.getData("text/plain") || "")
    : "";
  const files = [];
  for (const it of items) {
    if (it.kind !== "file") continue;
    const f = typeof it.getAsFile === "function" ? it.getAsFile() : null;
    if (f) files.push(f);
  }
  // 剪贴板带真实文件（图片/PDF/Excel 等）：阻止把文本写入备注，作为附件上传
  if (files.length) {
    if (event.cancelable) event.preventDefault();
    uploadRemarkFiles(textareaId, files);
    return;
  }
  // 剪贴板只有「本地文件路径」文本（资源管理器复制文件 / 右键「复制为路径」）：阻止写入备注
  if (looksLikeLocalPath(text)) {
    if (event.cancelable) event.preventDefault();
    toast("检测到本地文件路径，已取消写入备注；如需挂附件，请用「图片/附件」按钮重新选择该文件。");
    return;
  }
  // 无附件：维持默认文本粘贴
}
/** 判断文本是否像本地文件路径：兼容带引号的「复制为路径」、UNC、file://、Unix 绝对路径 */
function looksLikeLocalPath(s) {
  let t = String(s || "").trim();
  t = t.replace(/^["'“”«»]+/, "").replace(/["'“”«»]+$/, "").trim();   // 去掉成对引号
  if (!t) return false;
  if (/^(?:[A-Za-z]:[\\/]|\\\\|\/\/|file:\/\/)/i.test(t)) return true;  // C:\ ; \\server ; // ; file://
  if (/^\/[^\/\s]/.test(t)) return true;                                // /usr/local/...
  return /[A-Za-z]:[\\/]/.test(t);                                      // 文本中夹带的 C:\ 或 C:/
}

/** 渲染已选附件的小标签（可点击预览、可单个删除），仅作用于新增/编辑表单 */
function renderRemarkAttachments(textareaId) {
  const box = $(textareaId + "Files");
  if (!box) return;
  const files = REMARK_ATTACH[textareaId] || [];
  box.innerHTML = files.map((s, i) =>
    `<span class="attach-chip"><span style="cursor:pointer;" onclick="openAttachmentPreview('${s.url}','${esc(s.name)}')">${s.isImage ? "🖼" : "📎"} ${esc(s.name)}</span><b onclick="removeRemarkAttachment('${textareaId}',${i})">✕</b></span>`
  ).join("");
}

/** 从附件区移除某个附件 */
function removeRemarkAttachment(textareaId, index) {
  const list = REMARK_ATTACH[textareaId] || [];
  if (index >= 0 && index < list.length) list.splice(index, 1);
  renderRemarkAttachments(textareaId);
}

/* ==================== 系统与财务待办（中央库 /api/todos） ==================== */
let SYS_TODO_PENDING_N = 0;
let SYS_TODO_PENDING_LIST = [];
let SYS_TODO_LIST = [];
let SYS_TODO_STATUS = "pending";

function sysTodoFilterStatus(st) {
  SYS_TODO_STATUS = st || "pending";
  document.querySelectorAll("#sysTodoStatusSeg .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.status === SYS_TODO_STATUS);
  });
  refreshSysTodos(true);
}

async function refreshSysTodos(forceRender) {
  try {
    const cat = ($("sysTodoCatFilter") && $("sysTodoCatFilter").value) || "";
    const qs = `?status=${encodeURIComponent(SYS_TODO_STATUS)}&category=${encodeURIComponent(cat)}&limit=100`;
    const d = await api(`/api/todos${qs}`);
    SYS_TODO_PENDING_N = Number(d.pending_count || 0);
    SYS_TODO_LIST = Array.isArray(d.items) ? d.items : [];
    if (SYS_TODO_STATUS === "pending" && !cat) {
      SYS_TODO_PENDING_LIST = SYS_TODO_LIST.slice();
    } else if (SYS_TODO_PENDING_N > 0) {
      try {
        const dp = await api("/api/todos?status=pending&limit=30");
        SYS_TODO_PENDING_LIST = Array.isArray(dp.items) ? dp.items : [];
      } catch (e) {}
    } else {
      SYS_TODO_PENDING_LIST = [];
    }
    evaSyncBadges();
    const panel = $("evaPanelSys");
    if (forceRender || (panel && panel.style.display !== "none")) {
      renderSysTodos();
    }
  } catch (e) {
    // 静默忽略未登录或网络抖动
  }
}

function renderSysTodos() {
  const box = $("evaSysList");
  if (!box) return;
  if (!SYS_TODO_LIST.length) {
    box.innerHTML = `<div class="empty" style="padding:28px;">${SYS_TODO_STATUS === "pending" ? "当前没有待处理的系统待办 🎉（可点右上角「＋ 新建待办」随手记录）" : "暂无该状态下的待办记录"}</div>`;
    return;
  }
  const prioCls = { high: "danger", normal: "accent", low: "" };
  const prioTxt = { high: "高优先", normal: "普通", low: "低" };
  box.innerHTML = SYS_TODO_LIST.map((t) => {
    const detailHtml = t.detail
      ? `<div class="muted" style="margin-top:6px;white-space:pre-wrap;line-height:1.55;font-size:13px;">${esc(t.detail)}</div>`
      : "";
    const metaParts = [
      t.warehouse_name,
      t.due_date ? `截止 ${t.due_date}` : "",
      t.operator ? `创建人 ${t.operator}` : "",
      t.created_at,
      t.resolved_at ? `处理于 ${t.resolved_at}（${t.resolved_by || ""}）` : "",
    ].filter(Boolean);
    const jumpBtn = t.link_page
      ? `<button class="btn sm secondary" onclick="goPage('${esc(t.link_page)}')">去处理 →</button>`
      : "";
    const actBtns = t.status === "pending"
      ? `${jumpBtn}
         <button class="btn sm green" onclick="sysTodoSetStatus(${t.id}, 'done')">✓ 完成</button>
         <button class="btn sm secondary" onclick="openSysTodoModal(${t.id})">编辑</button>
         <button class="btn sm ghost" onclick="sysTodoSetStatus(${t.id}, 'ignored')">忽略</button>`
      : `<button class="btn sm secondary" onclick="sysTodoSetStatus(${t.id}, 'pending')">重开</button>
         <button class="btn sm danger" onclick="sysTodoDelete(${t.id})">删除</button>`;
    return `<div style="padding:12px 14px;border:1px solid var(--border);border-radius:10px;margin-bottom:10px;background:#fff;">
      <div style="display:flex;align-items:flex-start;gap:10px;flex-wrap:wrap;">
        <span class="todo-tag ${prioCls[t.priority] || ""}">${esc(t.category_label)} · ${prioTxt[t.priority] || "普通"}</span>
        <div style="flex:1;min-width:220px;">
          <div style="font-weight:600;font-size:14px;">${esc(t.title)}</div>
          <div class="muted" style="font-size:12px;margin-top:2px;">${esc(metaParts.join(" · "))}</div>
          ${detailHtml}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">${actBtns}</div>
      </div>
    </div>`;
  }).join("");
}

function openSysTodoModal(editId) {
  const t = editId ? SYS_TODO_LIST.find((x) => x.id === Number(editId)) : null;
  const whOpts = [{ key: "hq", name: "公司总部" }, ...((typeof WX_WAREHOUSES !== "undefined" && WX_WAREHOUSES.length) ? WX_WAREHOUSES : [])];
  openModal(`
    <h3>${t ? "编辑系统待办" : "新建系统待办"} <button class="close" onclick="closeModal()">✕</button></h3>
    <div class="form-grid">
      <div class="field" style="grid-column:1/-1;"><label>标题 *</label><input id="stTitle" value="${esc(t ? t.title : "")}" placeholder="例：核对本月临时工资归类 / 补录某批入库单" /></div>
      <div class="field"><label>分类</label>
        <select id="stCategory">
          <option value="finance" ${t && t.category === "finance" ? "selected" : ""}>财务核对</option>
          <option value="stock" ${t && t.category === "stock" ? "selected" : ""}>库存盘点</option>
          <option value="fresh" ${t && t.category === "fresh" ? "selected" : ""}>鲜货现采</option>
          <option value="data" ${t && t.category === "data" ? "selected" : ""}>数据缺失</option>
          <option value="general" ${!t || t.category === "general" ? "selected" : ""}>日常待办</option>
        </select>
      </div>
      <div class="field"><label>优先级</label>
        <select id="stPriority">
          <option value="high" ${t && t.priority === "high" ? "selected" : ""}>高优先</option>
          <option value="normal" ${!t || t.priority === "normal" ? "selected" : ""}>普通</option>
          <option value="low" ${t && t.priority === "low" ? "selected" : ""}>低</option>
        </select>
      </div>
      <div class="field"><label>快捷跳转页</label>
        <select id="stLinkPage">
          <option value="" ${!t || !t.link_page ? "selected" : ""}>无跳转</option>
          <option value="ledger" ${t && t.link_page === "ledger" ? "selected" : ""}>管理账中心</option>
          <option value="fresh" ${t && t.link_page === "fresh" ? "selected" : ""}>鲜货现采</option>
          <option value="stock" ${t && t.link_page === "stock" ? "selected" : ""}>库存管理</option>
          <option value="inbound" ${t && t.link_page === "inbound" ? "selected" : ""}>入库管理</option>
          <option value="report" ${t && t.link_page === "report" ? "selected" : ""}>经营报表</option>
        </select>
      </div>
      <div class="field"><label>截止日期（选填）</label><input id="stDueDate" type="date" value="${esc(t ? t.due_date : "")}" /></div>
      <div class="field" style="grid-column:1/-1;"><label>详细说明 / 核对线索</label><textarea id="stDetail" rows="4" placeholder="可粘贴涉及单号、金额、待确认问题等">${esc(t ? t.detail : "")}</textarea></div>
    </div>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn primary" onclick="saveSysTodo(${t ? t.id : 0})">保存</button>
    </div>`);
}

async function saveSysTodo(editId) {
  const title = ($("stTitle") && $("stTitle").value || "").trim();
  if (!title) return toast("请填写待办标题");
  const payload = {
    title,
    detail: ($("stDetail") && $("stDetail").value || "").trim(),
    category: ($("stCategory") && $("stCategory").value) || "general",
    priority: ($("stPriority") && $("stPriority").value) || "normal",
    link_page: ($("stLinkPage") && $("stLinkPage").value) || "",
    due_date: ($("stDueDate") && $("stDueDate").value) || "",
  };
  return ActionGuard.run(`saveSysTodo:${editId || 0}`, async () => {
    try {
      if (editId) {
        await api(`/api/todos/${editId}`, "PATCH", payload);
        toast("待办已更新");
      } else {
        await api("/api/todos", "POST", payload);
        toast("已新建待办");
      }
      closeModal();
      refreshSysTodos(true);
    } catch (e) { toast("保存失败：" + e.message); }
  });
}

async function sysTodoSetStatus(id, status) {
  return ActionGuard.run(`sysTodoStatus:${id}:${status}`, async () => {
    try {
      await api(`/api/todos/${id}`, "PATCH", { status });
      toast(status === "done" ? "已标记完成" : status === "ignored" ? "已忽略" : "已重新打开");
      refreshSysTodos(true);
    } catch (e) { toast("操作失败：" + e.message); }
  });
}

async function sysTodoDelete(id) {
  if (!(await uiConfirm("确认永久删除这条系统待办？"))) return;
  return ActionGuard.run(`sysTodoDel:${id}`, async () => {
    try {
      await api(`/api/todos/${id}`, "DELETE");
      toast("已删除");
      refreshSysTodos(true);
    } catch (e) { toast("删除失败：" + e.message); }
  });
}

/* ==================== 多轮交叉识别 + 专家团会审留痕 + 驳回重判 ==================== */
let AI_REV_LIST = [];
let AI_REV_AUTO_N = 0;
let AI_REV_STATUS = "auto_confirmed";
let AI_REV_CFG = null;

/** 共用渲染：多轮识别对比 + 3 位评审专家意见 + 驳回留痕（供 AI 识别与微信待办共同复用） */
function renderExpertReviewHtml(review, opts) {
  if (!review || typeof review !== "object") return "";
  const verdict = review.verdict || "need_review";
  const boxCls = verdict === "auto_approved" ? "ok" : (verdict === "rejected" ? "rej" : "warn");
  const badgeTxt = verdict === "auto_approved"
    ? "✅ 专家团全票通过 · 已自动入库"
    : (verdict === "rejected"
      ? "↩️ 已人工驳回重判"
      : (verdict === "blacklisted" ? "🚫 评审黑名单 · 已跳过自动入库" : "⚠️ 需人工复核"));
  const passes = Array.isArray(review.passes) ? review.passes : [];
  const dis = Array.isArray(review.disagreements) ? review.disagreements : [];
  const experts = Array.isArray(review.experts) ? review.experts : [];
  const hist = Array.isArray(review.reject_history) ? review.reject_history : [];

  const passesHtml = passes.length ? `<div class="ai-rev-passes">${passes.map((p) => {
    const n = (p.lines || []).length;
    const sum = (p.lines || []).reduce((s, x) => s + Number(x.quantity || 0) * Number(x.unit_price || 0), 0)
      + Number(p.freight || 0) + Number(p.handling || 0) + Number(p.fee || 0) + Number(p.adjust_amount || 0);
    return `<span class="ai-rev-pass">第 ${p.pass} 轮：${n} 项 · ¥${sum.toFixed(2)} · ${esc(p.pay_status || "paid")}</span>`;
  }).join("")}<span class="ai-rev-pass" style="font-weight:600;color:${review.consensus ? "var(--green,#059669)" : "var(--amber,#d97706)"};">${review.consensus ? "✓ 多轮交叉一致" : "✕ 存在分歧或门禁拦截"}</span></div>` : "";

  const disHtml = dis.length
    ? `<ul class="ai-rev-dis">${dis.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : "";

  const expHtml = experts.length
    ? `<div class="ai-rev-experts">${experts.map((ex) => `
        <div class="ai-rev-exp ${ex.approved ? "ok" : "no"}">
          <div class="ai-rev-exp-top">
            <span>${esc(ex.role || "评审专家")}</span>
            <span style="color:${ex.approved ? "#166534" : "#991b1b"}">${ex.approved ? "✓ 无异议" : "✕ 有异议"}</span>
          </div>
          <div class="ai-rev-exp-cmt">${esc(ex.comment || (ex.approved ? "核验通过" : "建议人工复核"))}</div>
        </div>`).join("")}</div>` : "";

  const histHtml = hist.length
    ? `<div class="ai-rev-hist"><b>驳回留痕：</b>${hist.map((h) =>
        `<div>· ${esc((h.at || "").replace("T", " ").slice(0, 16))} ${esc(h.by || "")}：${esc(h.reason || "驳回重判")}${(h.rolled_back_inbound_ids || []).length ? `（已撤回入库单 #${h.rolled_back_inbound_ids.join(", #")}）` : ""}</div>`
      ).join("")}</div>` : "";

  const codes = (review.auto_inbound_codes || []).length
    ? `<span class="mono" style="font-size:11.5px;color:#166534;">单号：${esc(review.auto_inbound_codes.join("、"))}</span>` : "";

  const body = `
    <div class="ai-rev-head">
      <span class="ai-rev-badge ${boxCls}">${badgeTxt}</span>
      <span class="ai-rev-sum">${esc(review.verdict_summary || "")}</span>
      ${codes}
    </div>
    ${passesHtml}${disHtml}${expHtml}${histHtml}`;

  if (opts && opts.collapsible) {
    const open = (opts.openByDefault || verdict !== "auto_approved" || hist.length > 0) ? "open" : "";
    return `<details class="ai-rev-box ${boxCls}" ${open}><summary style="cursor:pointer;font-weight:600;">👨‍⚖️ 多轮识别与专家团评审留痕（点击展开/收起）</summary><div style="margin-top:8px;">${body}</div></details>`;
  }
  return `<div class="ai-rev-box ${boxCls}">${body}</div>`;
}

async function openAutoReviewConfigModal() {
  let cfg;
  try {
    cfg = await api("/api/ai/auto-review-config");
    AI_REV_CFG = cfg;
  } catch (e) {
    toast("读取专家团配置失败：" + e.message);
    return;
  }
  openModal(`
    <h3>⚙ 多轮识别与专家团自动入库设置 <button class="close" onclick="closeModal()">✕</button></h3>
    <p class="hint" style="margin-bottom:12px;">开启后，AI 识别与微信待办会自动安排多轮独立识别交叉比对，再由「票据核验 / 仓储商品 / 财务风控」3 位专家联合会审；全部一致且零异议时直接自动入库，并完整留痕供随时「驳回重判」。</p>
    <div class="form-grid" style="grid-template-columns:1fr 1fr;">
      <div class="field" style="grid-column:1/-1;">
        <label style="display:flex;align-items:center;gap:8px;font-weight:600;cursor:pointer;">
          <input type="checkbox" id="arCfgEnabled" ${cfg.enabled ? "checked" : ""} /> 启用多轮识别 + 专家团无异议自动入库（总开关）
        </label>
      </div>
      <div class="field">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
          <input type="checkbox" id="arCfgWx" ${cfg.wechat_enabled ? "checked" : ""} /> 微信群待办启用自动入库
        </label>
      </div>
      <div class="field">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
          <input type="checkbox" id="arCfgAi" ${cfg.ai_input_enabled ? "checked" : ""} /> 工作台 AI 录入启用自动入库
        </label>
      </div>
      <div class="field">
        <label>独立识别轮数</label>
        <select id="arCfgPasses">
          <option value="2" ${Number(cfg.passes) === 2 ? "selected" : ""}>2 轮交叉识别 + 专家团会审（推荐）</option>
          <option value="3" ${Number(cfg.passes) === 3 ? "selected" : ""}>3 轮交叉识别 + 专家团会审（更严格）</option>
        </select>
      </div>
      <div class="field">
        <label>单笔自动入库金额上限（元，0 为不限）</label>
        <input type="number" step="100" min="0" id="arCfgMaxAmt" value="${Number(cfg.max_auto_amount || 0)}" />
      </div>
      <div class="field">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
          <input type="checkbox" id="arCfgZeroPrice" ${cfg.allow_zero_price ? "checked" : ""} /> 允许单价为 0 时自动入库
        </label>
        <div class="field-hint">默认关闭：无历史价且票据未写单价时转人工补价。</div>
      </div>
      <div class="field">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
          <input type="checkbox" id="arCfgLedger" ${cfg.sync_to_ledger ? "checked" : ""} /> 自动入库后同步写入中央管理账
        </label>
      </div>
      <div class="field" style="grid-column:1/-1;">
        <label>评审黑名单群（一行一个群名或关键词，命中后不自动评审/自动入库，仍生成待处理待办由人工审核）</label>
        <textarea id="arCfgBlacklist" rows="3" placeholder="例如：云南好物清芹采购" style="width:100%;resize:vertical;">${esc((cfg.blacklist_groups || []).join("\n"))}</textarea>
        <div class="field-hint">按群名模糊包含匹配（忽略空格与大小写）；填多少就按多少生效，留空即不设黑名单。</div>
      </div>
    </div>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn green" onclick="saveAutoReviewConfigFromModal()">保存设置</button>
    </div>`);
}

async function saveAutoReviewConfigFromModal() {
  const payload = {
    enabled: !!$("arCfgEnabled")?.checked,
    wechat_enabled: !!$("arCfgWx")?.checked,
    ai_input_enabled: !!$("arCfgAi")?.checked,
    passes: Number($("arCfgPasses")?.value || 2),
    max_auto_amount: Math.max(0, Number($("arCfgMaxAmt")?.value || 0)),
    allow_zero_price: !!$("arCfgZeroPrice")?.checked,
    sync_to_ledger: !!$("arCfgLedger")?.checked,
    blacklist_groups: String($("arCfgBlacklist")?.value || "").split(/[\n,，、;；]+/).map((s) => s.trim()).filter(Boolean),
  };
  return ActionGuard.run("saveAutoReviewCfg", async () => {
    try {
      AI_REV_CFG = await api("/api/ai/auto-review-config", "POST", payload);
      toast(AI_REV_CFG.enabled ? "已开启多轮评审 + 专家团自动入库" : "已关闭自动入库（仍保留人工审核）");
      closeModal();
    } catch (e) {
      toast("保存失败：" + e.message);
    }
  });
}

function aiRevFilterStatus(st) {
  AI_REV_STATUS = st || "auto_confirmed";
  document.querySelectorAll("#aiRevStatusSeg .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.status === AI_REV_STATUS);
  });
  loadAiReviews(true);
}

async function loadAiReviews(forceRender) {
  try {
    const d = await api(`/api/ai/reviews?status=${encodeURIComponent(AI_REV_STATUS)}&limit=60`);
    AI_REV_AUTO_N = Number(d.auto_confirmed_count || 0);
    AI_REV_LIST = Array.isArray(d.records) ? d.records : [];
    AI_REV_CFG = d.config || AI_REV_CFG;
    const b = $("evaTabAuto");
    if (b) { b.textContent = AI_REV_AUTO_N ? String(AI_REV_AUTO_N) : ""; b.style.display = AI_REV_AUTO_N ? "" : "none"; }
    if (forceRender || EVA_TAB === "auto") renderAiReviews();
  } catch (e) {}
}

function renderAiReviews() {
  const box = $("evaAutoList");
  if (!box) return;
  if (!AI_REV_LIST.length) {
    box.innerHTML = `<div class="empty">${AI_REV_STATUS === "rejected" ? "暂无驳回记录" : "暂无 AI 自动入库留痕记录。工作台 AI 录入达成多轮共识且专家团全票通过的入库单会自动记录在这里。"}</div>`;
    return;
  }
  box.innerHTML = AI_REV_LIST.map((r) => {
    const d = r.draft || {};
    const lines = Array.isArray(d.lines) ? d.lines : [];
    const total = lines.reduce((s, ln) => s + Number(ln.quantity || 0) * Number(ln.unit_price || 0), 0)
      + Number(d.freight || 0) + Number(d.handling || 0) + Number(d.fee || 0) + Number(d.adjust_amount || 0);
    const thumb = r.image_url
      ? `<img class="ai-rev-thumb" src="${esc(routePath(r.image_url))}" alt="原图" onclick="openAttachmentPreview('${esc(r.image_url)}', '${esc(r.title || "票据原图")}')" title="点击放大查看原图" />` : "";
    const statusPill = r.status === "auto_confirmed"
      ? `<span class="wx-pill ok">✓ 自动入库 · 单号 #${(r.inbound_ids || []).join(", #")}</span>`
      : (r.status === "rejected"
        ? `<span class="wx-pill err">↩ 已驳回重判（${esc(r.rejected_by || "")}）</span>`
        : `<span class="wx-pill info">转人工复核</span>`);
    const linesTbl = lines.length ? `<div class="ai-rev-lines"><table>
      <thead><tr><th>商品</th><th>日期</th><th>数量</th><th>单价</th><th>小计</th></tr></thead>
      <tbody>${lines.map((ln) => {
        const q = Number(ln.quantity || 0), p = Number(ln.unit_price || 0);
        return `<tr><td>${esc(ln.product_name || ln.recognized_name || "")}</td><td class="mono">${esc(ln.date || d.date || "")}</td><td class="mono">${fmtNum(q)} ${esc(ln.unit || "")}</td><td class="mono">¥${p.toFixed(2)}</td><td class="mono">¥${(q * p).toFixed(2)}</td></tr>`;
      }).join("")}</tbody></table></div>` : "";
    const rejectBtn = r.status === "auto_confirmed"
      ? `<button class="btn sm danger" onclick="aiOpenRejectReviewModal(${r.id})">↩ 驳回重判</button>` : "";
    return `<div class="ai-rev-card">
      <div class="ai-rev-card-head">
        ${thumb}
        <div style="flex:1;min-width:180px;">
          <div style="font-weight:600;font-size:14px;">${esc(r.title || "AI 入库")} <span class="wx-wh">${esc(r.warehouse_name || r.warehouse_key)}</span></div>
          <div class="muted" style="font-size:12px;margin-top:2px;">${r.source === "ai_image" ? "票据图片" : "文字录入"} · 合计 ¥${total.toFixed(2)} · 操作人 ${esc(r.operator || "")} · ${esc((r.created_at || "").replace("T", " "))}</div>
        </div>
        ${statusPill}
        ${rejectBtn}
      </div>
      ${r.input_text ? `<div class="muted" style="font-size:12px;margin-bottom:6px;">原始说明：${esc(r.input_text.slice(0, 200))}</div>` : ""}
      ${renderExpertReviewHtml(r.review, { collapsible: true, openByDefault: r.status !== "auto_confirmed" })}
      ${linesTbl}
    </div>`;
  }).join("");
}

function aiOpenRejectReviewModal(recId) {
  const r = AI_REV_LIST.find((x) => x.id === Number(recId));
  if (!r) return;
  openModal(`
    <h3>↩ 驳回重判：${esc(r.title || "AI 自动入库")} <button class="close" onclick="closeModal()">✕</button></h3>
    <div class="alert warn" style="margin-bottom:10px;">
      驳回将自动<b>撤回已生成的入库单</b>（#${(r.inbound_ids || []).join(", #")}，同步回滚【${esc(r.warehouse_name || r.warehouse_key)}】库存、FIFO 成本与管理账），保留完整评审与驳回留痕，并退回「入库待办」供你人工重判。
    </div>
    <div class="field">
      <label>驳回原因 / 纠错意见（可选；填别名或换算规则会自动记入 AI 记忆）</label>
      <textarea id="aiRejReason" rows="2" placeholder="例如：数量看错了应为 20 件；或 1件清芹就是13公斤水果西芹"></textarea>
    </div>
    <label style="display:flex;align-items:center;gap:6px;font-size:13px;margin:8px 0;">
      <input type="checkbox" id="aiRejReRun" checked /> 撤回后按上述意见重新加入 AI 队列重认（不再自动入库，停在待办由我终审）
    </label>
    <div class="modal-foot">
      <button class="btn secondary" onclick="closeModal()">取消</button>
      <button class="btn danger" id="aiRejSubmitBtn" onclick="aiSubmitRejectReview(${r.id})">确认撤回并驳回重判</button>
    </div>`);
}

async function aiSubmitRejectReview(recId) {
  const reason = ($("aiRejReason")?.value || "").trim();
  const reRun = !!$("aiRejReRun")?.checked;
  return ActionGuard.run(`aiReject:${recId}`, async () => {
    try {
      const r = await TaskQueue.enqueueApiCall({
        title: `驳回重判 AI 自动入库 #${recId}`,
        summary: reason ? reason.slice(0, 60) : "撤回入库单并保留留痕",
        method: "POST",
        path: `/api/ai/reviews/${recId}/reject`,
        body: { reason },
        dedupe_key: `ai_reject:${recId}`,
        onDone: (t) => {
          const res = t.result || {};
          const rec = res.record || {};
          const delN = (res.rolled_back && res.rolled_back.deleted) || 0;
          const memSaved = res.memory && (res.memory.added || res.memory.reactivated);
          toast(`已撤回 ${delN} 条入库单并保留驳回留痕${memSaved ? "，已记住规则 💡" : ""}`);
          if (reRun && (rec.image_url || rec.input_text)) {
            const mergedText = [rec.input_text || "", reason ? `【人工驳回纠错】${reason}` : ""].filter(Boolean).join("\n");
            const jid = aiEnqueue({
              kind: rec.image_url ? "image" : "text",
              text: mergedText,
              image_url: rec.image_url || "",
              source: "驳回重判",
            });
            const job = AI_QUEUE.find((x) => x.id === jid);
            if (job) { job.no_auto_review = true; aiQueueSave(); }
            evaTab("ai");
          } else if (rec.draft && (rec.draft.lines || []).length) {
            const draftCopy = Object.assign({}, rec.draft, { review: rec.review, image_url: rec.image_url || rec.draft.image_url || "" });
            delete draftCopy.auto_inbound;
            const jid = "rej_" + Date.now();
            AI_QUEUE.push({
              id: jid, kind: rec.image_url ? "image" : "text", text: rec.input_text || "",
              image_url: rec.image_url || "", source: "驳回重判", status: "done",
              no_auto_review: true, result: draftCopy, created_at: new Date().toISOString(), finished_at: new Date().toISOString(),
            });
            aiQueueSave();
            renderEva();
            evaTab("in");
          }
          if (typeof loadAiReviews === "function") loadAiReviews(true);
          if (typeof loadDashboard === "function") loadDashboard();
          if (typeof loadStock === "function") loadStock();
          refreshEvaBadge();
        },
      });
      closeModal();
      toast(r.message || "已加入队列撤回并驳回重判，可先关闭窗口", 3800);
    } catch (e) {
      toast("驳回失败：" + e.message);
    }
  }, { btn: $("aiRejSubmitBtn"), loadingText: "入队中…" });
}


