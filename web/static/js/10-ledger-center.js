/* ==================== 管理账中心（轻量管理账 + AI 随手记 + 快递回冲 + 盘点结转 + 本地广告） ==================== */
let LG_META = null;
let LG_TAB = "ai"; // ai | profit | entries | reconcile | ads
let LG_AI_DRAFT = null;
let LG_AI_ATTACHMENT = "";

const LG_NATURE_BADGE = {
  period_expense: { text: "当期期间费用", bg: "#eef2ff", color: "#3730a3" },
  amortize: { text: "跨期待摊费用", bg: "#fef3c7", color: "#92400e" },
  asset_transfer: { text: "押金/预付/划转", bg: "#ecfeff", color: "#155e75" },
  labor_settle: { text: "打包人工核销", bg: "#fce7f3", color: "#9d174d" },
  express_settle: { text: "快递月结核销", bg: "#f3e8ff", color: "#6b21a8" },
  defect_recovery: { text: "残次品/其他收入", bg: "#dcfce7", color: "#166534" },
};

const LG_CONF_BADGE = {
  green: { text: "可直接确认", bg: "#dcfce7", color: "#166534" },
  yellow: { text: "建议核对", bg: "#fef3c7", color: "#92400e" },
  red: { text: "需修正", bg: "#fee2e2", color: "#991b1b" },
};

function lgDefaultMonth() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

async function lgEnsureMeta() {
  if (LG_META) return LG_META;
  LG_META = await api("/api/ledger/meta");
  return LG_META;
}

function lgNatureOptions(selected) {
  const list = (LG_META && LG_META.natures) || [];
  return list.map((n) => `<option value="${esc(n.key)}"${n.key === selected ? " selected" : ""}>${esc(n.label)}</option>`).join("");
}

function lgScopeOptions(selected) {
  const list = (LG_META && LG_META.scopes) || [{ key: "hq", name: "公司总部（公共）" }];
  return list.map((s) => `<option value="${esc(s.key)}"${s.key === selected ? " selected" : ""}>${esc(s.name)}</option>`).join("");
}

async function loadLedgerCenterPage() {
  await lgEnsureMeta();
  const ym = lgDefaultMonth();
  if ($("lgProfitMonth") && !$("lgProfitMonth").value) $("lgProfitMonth").value = ym;
  if ($("lgEntryMonth") && !$("lgEntryMonth").value) $("lgEntryMonth").value = ym;
  if ($("lgExpMonth") && !$("lgExpMonth").value) $("lgExpMonth").value = ym;
  if ($("lgLossMonth") && !$("lgLossMonth").value) $("lgLossMonth").value = ym;
  if ($("lgAdMonth") && !$("lgAdMonth").value) $("lgAdMonth").value = ym;
  if ($("lgProfitWh") && !$("lgProfitWh").options.length) {
    const whs = (LG_META.scopes || []).filter((s) => s.key !== "hq");
    $("lgProfitWh").innerHTML = `<option value="all">全公司合并（含总部）</option>` +
      whs.map((w) => `<option value="${esc(w.key)}">${esc(w.name)}</option>`).join("");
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

function lgSwitchTab(tab) {
  LG_TAB = tab || "ai";
  document.querySelectorAll("#lgTabSeg .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === LG_TAB);
  });
  document.querySelectorAll("#page-ledger .lg-panel").forEach((p) => {
    p.style.display = p.dataset.panel === LG_TAB ? "" : "none";
  });
  if (LG_TAB === "profit") lgLoadProfitStatement();
  if (LG_TAB === "entries") lgLoadEntries();
  if (LG_TAB === "reconcile") { lgLoadExpressReconcile(); lgLoadStockLossPreview(); }
  if (LG_TAB === "ads") lgLoadAdsPanel();
}

/* ==================== Tab 1: AI 随手记收件箱 ==================== */
async function lgAiParseText() {
  const txt = ($("lgAiInput") ? $("lgAiInput").value : "").trim();
  const fileEl = $("lgAiFile");
  const file = fileEl && fileEl.files && fileEl.files[0];
  if (!txt && !file) return toast("请输入款项事由，或选择一张转账/收据截图");
  const btn = $("lgAiParseBtn");
  if (btn) { btn.disabled = true; btn.textContent = "AI 归类中…"; }
  try {
    await lgEnsureMeta();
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
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "AI 实时归类"; }
  }
}

function lgFillExample(text) {
  if ($("lgAiInput")) $("lgAiInput").value = text;
}

function lgRenderAiDraft() {
  const box = $("lgAiDraftBox");
  if (!box) return;
  if (!LG_AI_DRAFT || !Array.isArray(LG_AI_DRAFT.items) || !LG_AI_DRAFT.items.length) {
    box.innerHTML = `<div class="muted" style="padding:16px;">未解析出有效的记账条目，请补充金额与事由。</div>`;
    return;
  }
  const warnHtml = (LG_AI_DRAFT.warnings || []).map((w) =>
    `<div style="background:#fef2f2;color:#991b1b;padding:8px 12px;border-radius:8px;margin-bottom:8px;font-size:13px;">⚠ ${esc(w)}</div>`
  ).join("");
  const rows = LG_AI_DRAFT.items.map((it, idx) => {
    const cf = LG_CONF_BADGE[it.confidence] || LG_CONF_BADGE.green;
    const isAmort = it.nature === "amortize";
    const isSettle = it.nature === "labor_settle" || it.nature === "express_settle";
    const itemWarns = (it.warnings || []).map((w) => `<div style="font-size:12px;color:#92400e;margin-top:4px;">💡 ${esc(w)}</div>`).join("");
    return `<div class="card" style="padding:12px;margin-bottom:10px;border-left:4px solid ${cf.color};" data-lg-idx="${idx}">
      <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:8px;">
        <span style="padding:2px 8px;border-radius:999px;font-size:12px;background:${cf.bg};color:${cf.color};font-weight:600;">${cf.text}</span>
        <select class="lg-d-nature" onchange="lgDraftField(${idx},'nature',this.value);lgRenderAiDraft();" style="min-width:140px;">${lgNatureOptions(it.nature)}</select>
        <select class="lg-d-scope" onchange="lgDraftField(${idx},'warehouse_key',this.value)" style="min-width:140px;">${lgScopeOptions(it.warehouse_key)}</select>
        <input type="date" value="${esc(it.date || "")}" onchange="lgDraftField(${idx},'date',this.value)" style="width:140px;" />
        <input type="text" value="${esc(it.category || "")}" placeholder="类目" onchange="lgDraftField(${idx},'category',this.value)" style="width:140px;" />
        <input type="number" step="0.01" value="${Number(it.amount || 0)}" placeholder="金额" onchange="lgDraftField(${idx},'amount',Number(this.value||0))" style="width:110px;font-weight:700;" />
        <button class="btn sm ghost" onclick="lgRemoveDraft(${idx})">移除</button>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
        ${isAmort ? `<label style="font-size:12px;">待摊起止月：<input type="month" value="${esc(it.amort_start_month || "")}" onchange="lgDraftField(${idx},'amort_start_month',this.value)" /> ~ <input type="month" value="${esc(it.amort_end_month || "")}" onchange="lgDraftField(${idx},'amort_end_month',this.value)" /></label>` : ""}
        ${isSettle ? `<label style="font-size:12px;">核销归属月：<input type="month" value="${esc(it.settle_month || "")}" onchange="lgDraftField(${idx},'settle_month',this.value)" /></label>` : ""}
        ${it.nature === "defect_recovery" ? `<input type="text" value="${esc(it.ref_product_name || "")}" placeholder="关联商品备查(免填重量)" onchange="lgDraftField(${idx},'ref_product_name',this.value)" style="width:180px;" />` : ""}
        <input type="text" value="${esc(it.remark || "")}" placeholder="备注说明" onchange="lgDraftField(${idx},'remark',this.value)" style="flex:1;min-width:180px;" />
        <label style="font-size:12px;display:inline-flex;align-items:center;gap:4px;">
          <input type="checkbox" ${it.is_ad_spend ? "checked" : ""} onchange="lgDraftField(${idx},'is_ad_spend',this.checked)" /> 同步计入广告花费
        </label>
      </div>
      ${itemWarns}
    </div>`;
  }).join("");

  const totalAmt = LG_AI_DRAFT.items.reduce((s, x) => s + Number(x.amount || 0), 0);
  box.innerHTML = `${warnHtml}
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <div style="font-weight:600;">识别草稿（共 ${LG_AI_DRAFT.items.length} 条 · 金额合计 ¥${totalAmt.toFixed(2)} · ${LG_AI_DRAFT.used_llm ? "大模型归类" : "规则引擎归类"}）</div>
      <div style="display:flex;gap:8px;align-items:center;">
        <input id="lgRememberRule" type="text" placeholder="可选：记住归类规则（如：某仓房租归蔬菜仓）" style="width:260px;" />
        <button class="btn primary" id="lgAiConfirmBtn" onclick="lgAiConfirmAll()">一键确认入账</button>
      </div>
    </div>
    ${rows}`;
}

function lgDraftField(idx, field, val) {
  if (!LG_AI_DRAFT || !LG_AI_DRAFT.items[idx]) return;
  LG_AI_DRAFT.items[idx][field] = val;
  if (field === "warehouse_key") {
    LG_AI_DRAFT.items[idx].scope_type = val === "hq" ? "hq" : "warehouse";
  }
}

function lgRemoveDraft(idx) {
  if (!LG_AI_DRAFT) return;
  LG_AI_DRAFT.items.splice(idx, 1);
  lgRenderAiDraft();
}

async function lgAiConfirmAll() {
  if (!LG_AI_DRAFT || !LG_AI_DRAFT.items.length) return;
  const btn = $("lgAiConfirmBtn");
  if (btn) { btn.disabled = true; btn.textContent = "入账中…"; }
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
      counterparty: it.counterparty || "",
      remark: it.remark || "",
      attachments: LG_AI_ATTACHMENT ? [LG_AI_ATTACHMENT] : [],
      source: "ai_chat",
      is_ad_spend: !!it.is_ad_spend,
    }));
    const remember_rule = ($("lgRememberRule") ? $("lgRememberRule").value : "").trim();
    const res = await api("/api/ledger/ai-confirm", "POST", { items, remember_rule });
    toast(`已成功入账 ${res.created_count} 笔管理账${res.created_ad_ids && res.created_ad_ids.length ? "（含广告花费同步）" : ""}`);
    LG_AI_DRAFT = null;
    LG_AI_ATTACHMENT = "";
    if ($("lgAiInput")) $("lgAiInput").value = "";
    if ($("lgAiFile")) $("lgAiFile").value = "";
    $("lgAiDraftBox").innerHTML = `<div class="muted" style="padding:16px;">✅ 入账完成，可继续输入下一笔或切到「月度管理利润表」查看实时结果。</div>`;
  } catch (e) {
    toast(e.message || "入账失败");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "一键确认入账"; }
  }
}

/* ==================== Tab 2: 新版月度管理利润表 ==================== */
async function lgLoadProfitStatement() {
  const ym = ($("lgProfitMonth") && $("lgProfitMonth").value) || lgDefaultMonth();
  const wh = ($("lgProfitWh") && $("lgProfitWh").value) || "all";
  const box = $("lgProfitBox");
  if (!box) return;
  box.innerHTML = `<div class="muted" style="padding:20px;">正在核算 ${esc(ym)} 管理利润表…</div>`;
  try {
    const d = await api(`/api/report/profit-statement?month=${encodeURIComponent(ym)}&wh=${encodeURIComponent(wh)}&include_ads=1`);
    const op = d.operating || {};
    const rec = d.reconciliations || {};
    const inv = d.inventory_loss || {};
    const ads = d.ads || {};
    const exp = d.expenses || {};
    const memo = d.excluded_memo || {};
    const money = (v) => `¥${Number(v || 0).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

    box.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:16px;">
        <div class="stat-card"><div class="stat-label">主营收入</div><div class="stat-val">${money(op.revenue)}</div><div class="muted" style="font-size:12px;">${op.order_count || 0} 单</div></div>
        <div class="stat-card"><div class="stat-label">业务预估毛利</div><div class="stat-val">${money(op.gross_profit_estimated)}</div><div class="muted" style="font-size:12px;">已扣商品/包材/估单快递与人工</div></div>
        <div class="stat-card"><div class="stat-label">估实调差(人工+快递)</div><div class="stat-val">${money(-(rec.labor_diff + rec.express_diff))}</div><div class="muted" style="font-size:12px;">人工差 ${money(rec.labor_diff)} · 快递差 ${money(rec.express_diff)}</div></div>
        <div class="stat-card"><div class="stat-label">广告实际消耗</div><div class="stat-val">${money(ads.spend_total)}</div><div class="muted" style="font-size:12px;">不含广告充值</div></div>
        <div class="stat-card"><div class="stat-label">期间费用+本月摊销</div><div class="stat-val">${money(exp.total_operating_expense)}</div><div class="muted" style="font-size:12px;">当期 ${money(exp.period_total)} + 摊销 ${money(exp.amortized_total)}</div></div>
        <div class="stat-card" style="border:2px solid ${d.net_profit >= 0 ? "#16a34a" : "#dc2626"};"><div class="stat-label">本月真实管理净利</div><div class="stat-val" style="color:${d.net_profit >= 0 ? "#16a34a" : "#dc2626"};">${money(d.net_profit)}</div><div class="muted" style="font-size:12px;">净利率 ${d.net_margin}%</div></div>
      </div>

      <div class="table-wrap"><table class="table">
        <thead><tr><th>利润表项目</th><th>金额</th><th>口径与明细说明</th></tr></thead>
        <tbody>
          <tr><td><strong>一、主营业务收入</strong></td><td><strong>${money(op.revenue)}</strong></td><td class="muted">出库实收 + 入仓销售收入</td></tr>
          <tr><td>　减：商品 FIFO 成本 / 包材 / 估单快递 / 估单人工 / 刷单</td><td>-${money(op.cogs + op.brush_cost)}</td><td class="muted">商品 ${money(op.goods_cogs)} · 包材 ${money(op.material_cogs)} · 估快递 ${money(op.estimated_express_cogs)} · 估人工 ${money(op.estimated_labor_cogs)} · 刷单 ${money(op.brush_cost)}</td></tr>
          <tr style="background:#f8fafc;"><td><strong>= 业务预估毛利</strong></td><td><strong>${money(op.gross_profit_estimated)}</strong></td><td class="muted">与运营单品毛利口径完全一致</td></tr>
          <tr><td>二、减：打包人工估实调差（实发 − 预估）</td><td>${money(-rec.labor_diff)}</td><td class="muted">${(rec.labor_details || []).map((x) => `${esc(x.warehouse_name)}: 实发${money(x.actual_labor)} vs 预估${money(x.estimated_labor)}`).join("；") || "本月尚未录入打包实发工资，沿用系统预估"}</td></tr>
          <tr><td>　　减：快递月结估实调差（实付 − 预估）</td><td>${money(-rec.express_diff)}</td><td class="muted">${(rec.express_details || []).map((x) => `${x.month}: 实付${money(x.actual_express)} vs 预估${money(x.system_estimated)}`).join("；") || "本月尚未导入京东快递月结账单，沿用系统预估"}</td></tr>
          <tr><td>三、加/减：库存净损耗（残次品变现 − 盘点结转净亏）</td><td>${money(inv.stock_net_impact)}</td><td class="muted">残次品/其他收入 +${money(inv.defect_recovery_income)} · 盘点已结转净亏 -${money(inv.stock_loss_closed)}（${inv.closures_count} 个仓已结转）</td></tr>
          <tr><td>四、减：广告实际消耗（京准通 + CPS + 线下）</td><td>-${money(ads.spend_total)}</td><td class="muted">${ads.has_local_data ? Object.entries(ads.by_channel || {}).map(([k, v]) => `${k}: ${money(v)}`).join(" · ") : "本地广告日表暂无本月数据，请到「本地广告」页一键同步"}</td></tr>
          <tr><td>五、减：当期期间费用</td><td>-${money(exp.period_total)}</td><td class="muted">分仓 ${money(exp.period_wh)} + 公司总部 ${money(exp.period_hq)}（${(exp.period_by_category || []).slice(0, 6).map((c) => `${esc(c.category)} ${money(c.amount)}`).join("、") || "无"}）</td></tr>
          <tr><td>　　减：跨期待摊费用（本月摊销额）</td><td>-${money(exp.amortized_total)}</td><td class="muted">${(exp.amortized_items || []).map((a) => `${esc(a.category)}(${a.amort_range}) 摊 ${money(a.month_share)}`).join("；") || "本月无待摊项"}</td></tr>
          <tr style="background:#f0fdf4;"><td><strong>六、本月真实管理净利润</strong></td><td><strong style="font-size:16px;color:${d.net_profit >= 0 ? "#16a34a" : "#dc2626"};">${money(d.net_profit)}</strong></td><td class="muted">净利率 ${d.net_margin}%</td></tr>
        </tbody>
      </table></div>
      <div class="muted" style="margin-top:10px;font-size:12px;">
        🛡 已自动排除不进利润的资产/预付项合计：<strong>${money(memo.asset_transfer_total)}</strong>
        ${(memo.by_category || []).map((x) => `（${esc(x.category)} ${money(x.amount)}）`).join("")}
      </div>`;
  } catch (e) {
    box.innerHTML = `<div class="muted" style="color:#dc2626;">加载失败：${esc(e.message)}</div>`;
  }
}

/* ==================== Tab 3: 台账明细与历史清洗迁移 ==================== */
async function lgLoadEntries() {
  const ym = ($("lgEntryMonth") && $("lgEntryMonth").value) || "";
  const wh = ($("lgEntryScope") && $("lgEntryScope").value) || "";
  const nat = ($("lgEntryNature") && $("lgEntryNature").value) || "";
  const kw = ($("lgEntryKw") && $("lgEntryKw").value) || "";
  const qs = new URLSearchParams({ month: ym, warehouse_key: wh, nature: nat, keyword: kw });
  const box = $("lgEntryTable");
  if (!box) return;
  try {
    const d = await api("/api/ledger?" + qs.toString());
    const items = d.items || [];
    if (!items.length) {
      box.innerHTML = `<div class="muted" style="padding:16px;">暂无记录。可点击右上角「预览/迁移历史其他收支」把旧数据无损清洗进来，或到「AI 随手记」录入。</div>`;
      return;
    }
    box.innerHTML = `<div class="table-wrap"><table class="table">
      <thead><tr><th>日期</th><th>性质</th><th>类目</th><th>归属</th><th>金额</th><th>期间/核销</th><th>备注</th><th>操作</th></tr></thead>
      <tbody>${items.map((r) => {
        const nb = LG_NATURE_BADGE[r.nature] || { text: r.nature_label, bg: "#f1f5f9", color: "#334155" };
        const span = r.nature === "amortize" ? `摊 ${r.amort_start_month}~${r.amort_end_month}` :
          (r.settle_month ? `核销 ${r.settle_month}` : (r.ref_product_name ? `关联:${esc(r.ref_product_name)}` : "—"));
        return `<tr>
          <td>${esc(r.date)}</td>
          <td><span style="padding:2px 8px;border-radius:999px;font-size:12px;background:${nb.bg};color:${nb.color};">${esc(nb.text)}</span></td>
          <td>${esc(r.category)}</td>
          <td>${esc(r.warehouse_name)}</td>
          <td style="font-weight:700;color:${r.direction === "income" ? "#16a34a" : "#0f172a"};">${r.direction === "income" ? "+" : "-"}¥${Number(r.amount || 0).toFixed(2)}</td>
          <td class="muted" style="font-size:12px;">${span}</td>
          <td style="max-width:260px;white-space:normal;">${esc(r.remark || "")}</td>
          <td><button class="btn sm ghost" onclick="lgDeleteEntry(${r.id})">删除</button></td>
        </tr>`;
      }).join("")}</tbody></table></div>`;
  } catch (e) {
    box.innerHTML = `<div class="muted" style="color:#dc2626;">加载失败：${esc(e.message)}</div>`;
  }
}

async function lgDeleteEntry(id) {
  if (!confirm("确认删除该条管理账记录？")) return;
  try {
    await api(`/api/ledger/${id}`, "DELETE");
    toast("已删除");
    lgLoadEntries();
  } catch (e) { toast(e.message); }
}

async function lgMigrateLegacy(dryRun) {
  try {
    const res = await api(`/api/ledger/migrate-legacy?dry_run=${dryRun ? 1 : 0}`, "POST", {});
    if (dryRun) {
      const summary = (res.by_nature || []).map((x) => `${x.label}: ${x.count}笔 (¥${Number(x.amount).toFixed(2)})`).join("\n");
      if (!res.proposed_count) {
        return toast(`所有历史其他收支均已迁移过（跳过已迁 ${res.skipped_already_migrated} 笔、镜像 ${res.skipped_mirror_rows} 笔）`);
      }
      if (confirm(`智能预览共发现 ${res.proposed_count} 笔可清洗迁移记录：\n${summary}\n\n（原「其他收支」表完整保留，老客户端不受影响）\n是否立即正式迁移到中央管理账？`)) {
        await lgMigrateLegacy(false);
      }
    } else {
      toast(`迁移完成：成功写入 ${res.created_count} 笔中央管理账！`);
      lgLoadEntries();
    }
  } catch (e) { toast(e.message || "迁移失败"); }
}

/* ==================== Tab 4: 快递按 SKU 回冲 & 盘点损益结转 ==================== */
async function lgImportExpressBill() {
  const ym = ($("lgExpMonth") && $("lgExpMonth").value) || "";
  const fileEl = $("lgExpFile");
  const files = fileEl && fileEl.files ? Array.from(fileEl.files) : [];
  if (!files.length) return toast("请先选择一份或多份京东物流月结账单（.xlsx 或 .csv）");
  const btn = $("lgExpImportBtn");
  if (btn) { btn.disabled = true; btn.textContent = `回冲中(${files.length}个文件)…`; }
  try {
    const fd = new FormData();
    fd.append("settle_month", ym);
    fd.append("carrier", "京东物流");
    files.forEach((f) => fd.append("files", f));
    const res = await fetch(routePath("/api/express-reconcile/import"), { method: "POST", body: fd });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || "导入失败");
    const tot = (d.batches || []).reduce((s, b) => s + Number(b.total_actual || 0), 0);
    toast(`已回冲 ${d.count} 份账单，实付合计 ¥${tot.toFixed(2)}`);
    if (d.batch && d.batch.settle_month && $("lgExpMonth")) $("lgExpMonth").value = d.batch.settle_month;
    if (fileEl) fileEl.value = "";
    lgLoadExpressReconcile();
  } catch (e) {
    toast(e.message || "导入失败");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "批量上传账单并回冲"; }
  }
}

async function lgDeleteExpressBatch(id) {
  if (!confirm("确认删除该份已导入的物流账单批次？")) return;
  try {
    await api(`/api/express-reconcile/batches/${id}`, "DELETE");
    toast("已删除");
    lgLoadExpressReconcile();
  } catch (e) { toast(e.message); }
}

async function lgLoadExpressReconcile() {
  const ym = ($("lgExpMonth") && $("lgExpMonth").value) || lgDefaultMonth();
  const box = $("lgExpBox");
  if (!box) return;
  try {
    const d = await api(`/api/express-reconcile/sku-summary?month=${encodeURIComponent(ym)}`);
    const batches = d.batches || [];
    if (!batches.length) {
      box.innerHTML = `<div class="muted" style="padding:12px;">${esc(ym)} 尚未导入京东物流月结账单。可一次性多选全部账单（收派服务费 / 运输转运费-中小件 / 冷链TC / 仓储服务费）上传，系统自动按运单号 / 采购单号 / SKU 回冲。</div>`;
      return;
    }
    const ms = d.month_summary || {};
    const bd = ms.breakdown || {};
    const unmSenders = (d.unmatched_by_sender || []).slice(0, 8)
      .map((x) => `${esc(x.sender)} ¥${x.amount.toFixed(2)}(${x.count}单)`).join(" · ");

    box.innerHTML = `
      <div style="display:flex;flex-wrap:wrap;gap:14px;padding:10px 12px;background:#f8fafc;border-radius:8px;margin-bottom:10px;font-size:13px;">
        <span>本月账单实付合计（${batches.length}份）：<strong>¥${Number(ms.actual_express || 0).toFixed(2)}</strong></span>
        <span>系统对应预估：<strong>¥${Number(ms.system_estimated || 0).toFixed(2)}</strong></span>
        <span>利润表净调差：<strong>${Number(ms.diff_amount || 0) >= 0 ? "+" : ""}¥${Number(ms.diff_amount || 0).toFixed(2)}</strong></span>
        <span class="muted">收派 ¥${Number((bd.delivery && bd.delivery.actual) || 0).toFixed(2)} · 入仓转运 ¥${Number((bd.transfer && bd.transfer.actual) || 0).toFixed(2)} · TC仓储 ¥${Number((bd.storage && bd.storage.actual) || 0).toFixed(2)}</span>
      </div>
      <div class="table-wrap" style="margin-bottom:12px;"><table class="table">
        <thead><tr><th>账单主体</th><th>费用科目</th><th>结算单号</th><th>明细数</th><th>匹配率</th><th>账单实付</th><th>已归属实付</th><th>未归属余量</th><th>操作</th></tr></thead>
        <tbody>${batches.map((b) => `<tr>
          <td>${esc(b.customer_name || b.filename)}</td>
          <td>${esc(b.subject_name || b.bill_type_label)}</td>
          <td><code style="font-size:11px;">${esc(b.bill_no || "—")}</code></td>
          <td>${b.row_count}</td>
          <td><strong>${b.match_rate}%</strong></td>
          <td><strong>¥${b.total_actual.toFixed(2)}</strong></td>
          <td style="color:#16a34a;">¥${b.matched_actual.toFixed(2)}</td>
          <td class="muted">¥${b.unmatched_actual.toFixed(2)}</td>
          <td><button class="btn sm ghost" onclick="lgDeleteExpressBatch(${b.id})">删</button></td>
        </tr>`).join("")}</tbody></table></div>
      ${unmSenders ? `<div style="padding:8px 12px;background:#fffbeb;color:#92400e;border-radius:8px;margin-bottom:10px;font-size:12px;">⚠ 未匹配余量合计 ¥${Number(d.unmatched_total || 0).toFixed(2)}（按寄件人归因）：${unmSenders}</div>` : ""}
      <div class="table-wrap"><table class="table">
        <thead><tr><th>SKU 编码</th><th>商品名称</th><th>归属分仓</th><th>匹配方式</th><th>单数</th><th>账单实付</th><th>系统预估</th><th>快递差额</th></tr></thead>
        <tbody>${(d.skus || []).slice(0, 150).map((s) => `<tr>
          <td>${esc(s.sku_code || "—")}</td>
          <td>${esc(s.product_name)}</td>
          <td>${esc(s.warehouse_name)}</td>
          <td class="muted" style="font-size:12px;">${esc(s.match_method || "")}</td>
          <td>${s.count}</td>
          <td>¥${s.actual_fee.toFixed(2)}</td>
          <td>¥${s.estimated_fee.toFixed(2)}</td>
          <td style="color:${s.diff_fee > 0 ? "#dc2626" : "#16a34a"};">${s.diff_fee >= 0 ? "+" : ""}¥${s.diff_fee.toFixed(2)}</td>
        </tr>`).join("")}</tbody></table></div>`;
  } catch (e) {
    box.innerHTML = `<div class="muted" style="color:#dc2626;">加载失败：${esc(e.message)}</div>`;
  }
}

async function lgLoadStockLossPreview() {
  const ym = ($("lgLossMonth") && $("lgLossMonth").value) || lgDefaultMonth();
  const box = $("lgLossBox");
  if (!box) return;
  try {
    const d = await api(`/api/stock-loss/preview?month=${encodeURIComponent(ym)}`);
    box.innerHTML = `
      <div class="muted" style="font-size:12px;margin-bottom:8px;padding:8px 10px;background:#f8fafc;border-radius:6px;">
        口径说明：默认仅结转标记为「<b>真实损耗/报废</b>」及「<b>鲜货日清盘亏</b>」的真实盘亏；所有「<b>账务纠错/漏入库</b>」、鲜货日清盘盈及历史未分类旧盘点均已自动屏蔽（仅备查，绝不污染利润表）。
      </div>
      <div class="table-wrap"><table class="table">
      <thead><tr><th>分仓</th><th>真实盘亏（进利润）</th><th>残次品变现收入</th><th>对冲后净损耗</th><th>账务纠错/漏入库（已屏蔽）</th><th>历史未分类（已屏蔽）</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>${(d.items || []).map((it) => {
        const bookMemo = it.excluded_book_lines
          ? `盈+¥${Number(it.excluded_book_gain || 0).toFixed(2)} / 亏-¥${Number(it.excluded_book_loss || 0).toFixed(2)} (${it.excluded_book_lines}行)`
          : "—";
        const legMemo = it.legacy_lines
          ? `盈+¥${Number(it.legacy_gain || 0).toFixed(2)} / 亏-¥${Number(it.legacy_loss || 0).toFixed(2)} (${it.legacy_lines}行)`
          : "—";
        return `<tr>
          <td><strong>${esc(it.warehouse_name)}</strong></td>
          <td style="color:#dc2626;">-¥${Number(it.loss_value || 0).toFixed(2)} (${it.loss_lines || 0}行)</td>
          <td style="color:#16a34a;">+¥${Number(it.defect_recovery || 0).toFixed(2)}</td>
          <td><strong>¥${Number(it.net_loss_after_recovery || 0).toFixed(2)}</strong></td>
          <td class="muted" style="font-size:12px;">${bookMemo}</td>
          <td class="muted" style="font-size:12px;">${legMemo}</td>
          <td>${it.closed ? `<span style="color:#16a34a;">已结转入利润表（¥${Number(it.closed_net_loss || 0).toFixed(2)}）</span>` : `<span class="muted">未结转</span>`}</td>
          <td>
            <button class="btn sm primary" onclick="lgCloseStockLoss('${esc(ym)}','${esc(it.warehouse_key)}')">${it.closed ? "更新结转" : "一键结转"}</button>
            ${it.closed && it.closure_id ? `<button class="btn sm ghost" onclick="lgVoidStockLoss(${it.closure_id})">撤销</button>` : ""}
          </td>
        </tr>`;
      }).join("")}</tbody></table></div>`;
  } catch (e) {
    box.innerHTML = `<div class="muted" style="color:#dc2626;">加载失败：${esc(e.message)}</div>`;
  }
}

async function lgCloseStockLoss(month, warehouse_key) {
  try {
    await api("/api/stock-loss/close", "POST", { month, warehouse_key });
    toast("盘点损益已结转入本月管理利润表");
    lgLoadStockLossPreview();
  } catch (e) { toast(e.message); }
}

async function lgVoidStockLoss(id) {
  try {
    await api(`/api/stock-loss/${id}`, "DELETE");
    toast("已撤销盘点结转");
    lgLoadStockLossPreview();
  } catch (e) { toast(e.message); }
}

/* ==================== Tab 5: 本地广告日表与店铺分仓配置 ==================== */
async function lgLoadAdsPanel() {
  const ym = ($("lgAdMonth") && $("lgAdMonth").value) || lgDefaultMonth();
  try {
    const [accs, sp] = await Promise.all([
      api("/api/ads/accounts"),
      api(`/api/ads/spends?month=${encodeURIComponent(ym)}`),
    ]);
    const accBox = $("lgAdAccList");
    if (accBox) {
      const list = accs.items || [];
      accBox.innerHTML = list.length ? `<div class="table-wrap"><table class="table">
        <thead><tr><th>账号 Key</th><th>店铺名</th><th>平台</th><th>归属分仓/总部</th><th>操作</th></tr></thead>
        <tbody>${list.map((a) => `<tr>
          <td><code>${esc(a.account_key)}</code></td>
          <td>${esc(a.label)}</td>
          <td>${esc(a.platform)}</td>
          <td>${esc(a.warehouse_name)}</td>
          <td><button class="btn sm ghost" onclick="lgDeleteAdAcc(${a.id})">删除</button></td>
        </tr>`).join("")}</tbody></table></div>` : `<div class="muted">暂无店铺账号配置，可点「从 jdfenxi 同步」自动发现账号或手动添加。</div>`;
    }
    const spBox = $("lgAdSpendList");
    if (spBox) {
      const sum = sp.summary || {};
      const items = sp.items || [];
      spBox.innerHTML = `<div style="margin-bottom:8px;font-size:13px;">
        本月本地广告总消耗：<strong>¥${Number(sum.total || 0).toFixed(2)}</strong>（${items.length} 条）
      </div>` + (items.length ? `<div class="table-wrap"><table class="table">
        <thead><tr><th>日期</th><th>渠道</th><th>店铺/账号</th><th>归属</th><th>SKU</th><th>消耗金额</th><th>备注</th><th>操作</th></tr></thead>
        <tbody>${items.slice(0, 120).map((r) => `<tr>
          <td>${esc(r.date)}</td><td>${esc(r.channel_label)}</td><td>${esc(r.account_label)}</td>
          <td>${esc(r.warehouse_name)}</td><td>${esc(r.sku_code || "店级/公共")}</td>
          <td><strong>¥${r.spend.toFixed(2)}</strong></td><td>${esc(r.remark || "")}</td>
          <td><button class="btn sm ghost" onclick="lgDeleteAdSpend(${r.id})">删</button></td>
        </tr>`).join("")}</tbody></table></div>` : `<div class="muted">暂无本地广告消耗记录</div>`);
    }
  } catch (e) { toast(e.message); }
}

async function lgSaveAdAccount() {
  const account_key = ($("lgAdAccKey").value || "").trim();
  const label = ($("lgAdAccLabel").value || "").trim();
  const warehouse_key = $("lgAdAccWh").value || "hq";
  if (!account_key) return toast("请输入账号 key（如 main / b / acct3）");
  try {
    await api("/api/ads/accounts", "POST", { account_key, label, warehouse_key, platform: "jd" });
    toast("店铺账号归属已保存");
    $("lgAdAccKey").value = ""; $("lgAdAccLabel").value = "";
    lgLoadAdsPanel();
  } catch (e) { toast(e.message); }
}

async function lgDeleteAdAcc(id) {
  await api(`/api/ads/accounts/${id}`, "DELETE");
  lgLoadAdsPanel();
}

async function lgSyncJdfenxi() {
  const ym = ($("lgAdMonth") && $("lgAdMonth").value) || lgDefaultMonth();
  try {
    const d = await api("/api/ads/sync-jdfenxi", "POST", { date_from: `${ym}-01`, date_to: `${ym}-31` });
    toast(`同步完成：账号+${d.synced_accounts}、CPS ${d.synced_cps_days}天、京准通 ${d.synced_jzt_days}天`);
    lgLoadAdsPanel();
  } catch (e) { toast(e.message || "同步失败"); }
}

async function lgAddManualAdSpend() {
  const date = $("lgAdManualDate").value;
  const channel = $("lgAdManualChannel").value || "offline";
  const warehouse_key = $("lgAdManualWh").value || "hq";
  const spend = Number($("lgAdManualAmt").value || 0);
  const remark = ($("lgAdManualRemark").value || "").trim();
  if (!date || spend <= 0) return toast("请填写日期与大于 0 的金额");
  try {
    await api("/api/ads/spends", "POST", { date, channel, warehouse_key, spend, remark });
    toast("广告消耗已录入");
    $("lgAdManualAmt").value = ""; $("lgAdManualRemark").value = "";
    lgLoadAdsPanel();
  } catch (e) { toast(e.message); }
}

async function lgDeleteAdSpend(id) {
  await api(`/api/ads/spends/${id}`, "DELETE");
  lgLoadAdsPanel();
}
