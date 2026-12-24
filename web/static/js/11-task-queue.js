/* ==================== 全局任务队列中心（doc 单据写入 + sync 外部同步/重跑） ==================== */
(function () {
  "use strict";

  const _STATUS_META = {
    running: { label: "处理中", cls: "info" },
    queued: { label: "排队中", cls: "warn" },
    done: { label: "已完成", cls: "ok" },
    failed: { label: "失败", cls: "danger" },
    cancelled: { label: "已取消", cls: "muted" },
    ignored: { label: "已忽略", cls: "muted" },
  };
  const _CH_LABEL = { doc: "单据写入", sync: "同步重跑" };

  function _hashText(str) {
    let h = 2166136261;
    const s = String(str || "");
    for (let i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(36);
  }

  function _fmtDur(sec) {
    const s = Math.max(0, Number(sec) || 0);
    if (s < 60) return `${s.toFixed(s < 10 ? 1 : 0)} 秒`;
    const m = Math.floor(s / 60);
    const rs = Math.round(s % 60);
    return `${m} 分 ${rs} 秒`;
  }

  function _liveElapsed(task) {
    if (!task.started_at || task.status !== "running") return _fmtDur(task.elapsed_sec || 0);
    const t = Date.parse(String(task.started_at).replace(" ", "T"));
    if (!Number.isFinite(t)) return _fmtDur(task.elapsed_sec || 0);
    return _fmtDur((Date.now() - t) / 1000);
  }

  function _isOnQueueTab() {
    const pg = $("page-eva");
    return !!(pg && pg.classList.contains("active") && typeof EVA_TAB !== "undefined" && EVA_TAB === "queue");
  }

  function _safeRefresh(fnName) {
    try {
      const fn = window[fnName];
      if (typeof fn === "function") fn();
    } catch (e) {}
  }

  const TaskQueue = {
    running: [],
    queued: [],
    finished: [],
    counts: { running: 0, queued: 0, done: 0, failed: 0, cancelled: 0, ignored: 0, active: 0 },
    _knownStates: new Map(),
    _initialized: false,
    _polling: false,
    _pollTimer: null,
    _tickTimer: null,
    _filterWh: "current",
    _filterChannel: "all",
    _filterFinStatus: "all",
    _pendingCallbacks: new Map(), // queue_task_id -> { onDone, onFail }

    contentDedupeKey(prefix, obj, windowSec = 5) {
      const bucket = Math.floor(Date.now() / (Math.max(1, windowSec) * 1000));
      let raw = "";
      try { raw = JSON.stringify(obj || {}); } catch (e) { raw = String(Date.now()); }
      return `${prefix}:${_hashText(raw)}:${bucket}`;
    },

    init() {
      if (this._initialized) return this.poll(true);
      this._initialized = true;
      return this.poll(true);
    },

    setFilterWh(wh) {
      this._filterWh = wh === "all" ? "all" : "current";
      document.querySelectorAll("#tqWhSeg .seg-item").forEach((b) => {
        b.classList.toggle("active", b.dataset.wh === this._filterWh);
      });
      this.poll(true);
    },

    setFilterChannel(ch) {
      this._filterChannel = ["doc", "sync"].includes(ch) ? ch : "all";
      document.querySelectorAll("#tqChSeg .seg-item").forEach((b) => {
        b.classList.toggle("active", b.dataset.ch === this._filterChannel);
      });
      this.poll(true);
    },

    setFilterFinStatus(st) {
      this._filterFinStatus = ["done", "failed", "cancelled", "ignored"].includes(st) ? st : "all";
      document.querySelectorAll("#tqFinSeg .seg-item").forEach((b) => {
        b.classList.toggle("active", b.dataset.st === this._filterFinStatus);
      });
      this.renderQueueCenter();
    },

    async enqueue(opts) {
      const body = {
        channel: opts.channel === "sync" ? "sync" : "doc",
        task_type: opts.task_type || "api_call",
        title: opts.title || "后台任务",
        summary: opts.summary || "",
        dedupe_key: opts.dedupe_key || "",
        allow_recent_done_dedupe_sec: Number(opts.allow_recent_done_dedupe_sec || 0),
        payload: opts.payload || {},
      };
      const res = await api("/api/task-queue/enqueue", "POST", body, {
        idempotencyKey: ActionGuard.genKey(),
        allowDuplicate: false,
      });
      if (res && res.queue_task_id) {
        if (!this._knownStates.has(res.queue_task_id)) {
          this._knownStates.set(res.queue_task_id, res.task ? res.task.status : "queued");
        }
        if (opts.onDone || opts.onFail) {
          this._pendingCallbacks.set(res.queue_task_id, {
            onDone: opts.onDone,
            onFail: opts.onFail,
          });
        }
      }
      this.startPoll(2000);
      setTimeout(() => this.poll(true), 120);
      return res;
    },

    async enqueueApiCall({ title, summary = "", method = "POST", path, body, dedupe_key = "", channel = "doc", allow_recent_done_dedupe_sec = 0, onDone, onFail }) {
      return this.enqueue({
        channel,
        task_type: "api_call",
        title,
        summary,
        dedupe_key,
        allow_recent_done_dedupe_sec,
        payload: { method: String(method || "POST").toUpperCase(), path, body },
        onDone,
        onFail,
      });
    },

    startPoll(intervalMs = 2000) {
      this.stopPoll();
      this._pollTimer = setInterval(() => this.poll(false), intervalMs);
      if (!this._tickTimer) {
        this._tickTimer = setInterval(() => {
          if (_isOnQueueTab() && this.running.length) this.renderQueueCenter();
        }, 1000);
      }
    },

    stopPoll() {
      if (this._pollTimer) {
        clearInterval(this._pollTimer);
        this._pollTimer = null;
      }
      if (!this.running.length && this._tickTimer) {
        clearInterval(this._tickTimer);
        this._tickTimer = null;
      }
    },

    async poll(force) {
      if (this._polling && !force) return;
      this._polling = true;
      try {
        const d = await api(
          `/api/task-queue?warehouse=${encodeURIComponent(this._filterWh)}&channel=${encodeURIComponent(this._filterChannel)}&limit=80`
        );
        const prevMap = this._knownStates;
        const firstLoad = prevMap.size === 0;
        this.running = Array.isArray(d.running) ? d.running : [];
        this.queued = Array.isArray(d.queued) ? d.queued : [];
        this.finished = Array.isArray(d.finished) ? d.finished : [];
        this.counts = d.counts || { running: 0, queued: 0, done: 0, failed: 0, cancelled: 0, ignored: 0, active: 0 };

        // 检查状态跃迁（含页面刷新后仍处于 submitting 的 AI_QUEUE 项）
        const settledNow = [];
        for (const t of [...this.running, ...this.queued, ...this.finished]) {
          const oldSt = prevMap.get(t.id);
          if (!firstLoad && (oldSt === "queued" || oldSt === "running") && ["done", "failed", "cancelled"].includes(t.status)) {
            settledNow.push(t);
          }
          prevMap.set(t.id, t.status);
        }
        // 清理过大的状态缓存
        if (prevMap.size > 400) {
          const keep = new Set([...this.running, ...this.queued, ...this.finished].map((x) => x.id));
          for (const k of Array.from(prevMap.keys())) {
            if (!keep.has(k)) prevMap.delete(k);
          }
        }

        // 对账刷新前留下来的 submitting 状态 AI_QUEUE 项
        this._reconcileAiQueueItems();

        for (const t of settledNow) {
          this._onTaskSettled(t);
        }

        this.renderTopPill();
        this.renderQueueCenter();
        if (typeof evaSyncBadges === "function") evaSyncBadges();

        if (this.counts.active > 0 || _isOnQueueTab()) {
          if (!this._pollTimer) this.startPoll(2000);
        } else {
          this.stopPoll();
        }
      } catch (e) {
        // 未登录或瞬时网络失败时静默忽略
      } finally {
        this._polling = false;
      }
    },

    _reconcileAiQueueItems() {
      if (typeof AI_QUEUE === "undefined" || !Array.isArray(AI_QUEUE)) return;
      const byId = new Map();
      for (const t of [...this.running, ...this.queued, ...this.finished]) {
        byId.set(t.id, t);
      }
      let changed = false;
      for (const job of AI_QUEUE) {
        if (job.status !== "submitting") continue;
        const tid = Number(job.queue_task_id || 0);
        if (!tid) continue;
        const t = byId.get(tid);
        if (!t) continue;
        if (t.status === "done") {
          job.status = "submitted";
          job.submitted_at = new Date().toISOString();
          job.submit_error = "";
          changed = true;
        } else if (t.status === "failed" || t.status === "cancelled" || t.status === "ignored") {
          job.status = "done";
          job.submit_error = t.error || "队列任务未完成";
          changed = true;
        }
      }
      if (changed) {
        if (typeof aiQueueSave === "function") aiQueueSave();
        if (typeof renderEva === "function") renderEva();
        if (typeof refreshEvaBadge === "function") refreshEvaBadge();
      }
    },

    _onTaskSettled(t) {
      const cb = this._pendingCallbacks.get(t.id);
      if (cb) this._pendingCallbacks.delete(t.id);

      const type = t.task_type || "";
      const path = (t.payload && t.payload.path) || "";
      const aiJobId = (t.payload && t.payload.ai_job_id) || (t.result && t.result.ai_job_id) || "";

      if (t.status === "done") {
        toast(`✅ 队列完成：${t.result_message || t.title}`, 4000);
        if (cb && typeof cb.onDone === "function") {
          try { cb.onDone(t); } catch (e) {}
        }
        // AI 队列项状态同步
        if (type === "ai_doc_submit" && aiJobId && typeof AI_QUEUE !== "undefined") {
          const job = AI_QUEUE.find((x) => x.id === aiJobId);
          if (job && job.status === "submitting") {
            job.status = "submitted";
            job.submitted_at = new Date().toISOString();
            job.submit_error = "";
            if (typeof aiQueueSave === "function") aiQueueSave();
          }
          _safeRefresh("renderEva");
          _safeRefresh("refreshEvaBadge");
          _safeRefresh("loadDashboard");
          _safeRefresh("loadStock");
          _safeRefresh("refreshPayBadge");
          _safeRefresh("loadOtherExpenses");
        } else if (type.startsWith("jst_")) {
          _safeRefresh("renderJstPending");
          _safeRefresh("loadJstHistory");
          _safeRefresh("checkJstPending");
          _safeRefresh("loadOutbounds");
          _safeRefresh("loadStock");
        } else if (type === "pop_run") {
          _safeRefresh("refreshPopPending");
          _safeRefresh("loadPopHistory");
          _safeRefresh("loadOutbounds");
          _safeRefresh("loadStock");
        } else if (type === "fresh_sync_jst") {
          if (typeof loadFresh === "function") loadFresh();
        } else if (type === "adprofit_backfill") {
          _safeRefresh("loadAdProfit");
        } else if (type === "ads_sync_jdfenxi") {
          _safeRefresh("lgLoadAds");
          _safeRefresh("lgLoadSummary");
        } else {
          // 通用 api_call 自动按接口路径刷新对应视图
          if (path.includes("/inbounds")) { _safeRefresh("loadInbounds"); _safeRefresh("loadStock"); _safeRefresh("refreshPayBadge"); }
          if (path.includes("/outbounds")) { _safeRefresh("loadOutbounds"); _safeRefresh("loadStock"); _safeRefresh("refreshPayBadge"); }
          if (path.includes("/adjust")) { _safeRefresh("loadStock"); _safeRefresh("loadAdjustments"); }
          if (path.includes("/wechat/todos")) { if (typeof refreshWxTodos === "function") refreshWxTodos(true); _safeRefresh("loadInbounds"); _safeRefresh("loadStock"); }
          if (path.includes("/ai/reviews/")) { if (typeof loadAiReviews === "function") loadAiReviews(true); _safeRefresh("loadInbounds"); _safeRefresh("loadStock"); }
          if (path.includes("/other-expenses")) { _safeRefresh("loadOtherExpenses"); _safeRefresh("refreshPayBadge"); }
          if (path.includes("/payables")) { _safeRefresh("loadPayablesPage"); _safeRefresh("refreshPayBadge"); }
          if (path.includes("/finance")) { _safeRefresh("loadReport"); }
          if (path.includes("/ledger")) { _safeRefresh("lgLoadEntries"); _safeRefresh("lgLoadSummary"); }
          if (path.includes("/stock-loss")) { _safeRefresh("lgLoadStockLoss"); }
          if (path.includes("/warehouse-in")) { _safeRefresh("refreshWinView"); _safeRefresh("loadWarehouseIn"); }
          if (path.includes("/fresh/stocktake-apply")) { _safeRefresh("loadStock"); _safeRefresh("loadFresh"); }
          if (path.includes("/jushuitan/confirm") || path.includes("/import/") || path.includes("/brush-out/")) {
            _safeRefresh("loadInbounds"); _safeRefresh("loadOutbounds"); _safeRefresh("loadStock");
          }
          _safeRefresh("loadDashboard");
        }
      } else if (t.status === "failed") {
        toast(`❌ 任务失败：${t.title} — ${t.error || "未知错误"}`, 5500);
        if (cb && typeof cb.onFail === "function") {
          try { cb.onFail(t); } catch (e) {}
        }
        if (type === "ai_doc_submit" && aiJobId && typeof AI_QUEUE !== "undefined") {
          const job = AI_QUEUE.find((x) => x.id === aiJobId);
          if (job && job.status === "submitting") {
            job.status = "done";
            job.submit_error = t.error || "提交失败";
            if (typeof aiQueueSave === "function") aiQueueSave();
            _safeRefresh("renderEva");
            _safeRefresh("refreshEvaBadge");
          }
        }
      }
    },

    renderTopPill() {
      const pill = $("queueTopPill");
      if (!pill) return;
      const runN = Number(this.counts.running || 0);
      const qN = Number(this.counts.queued || 0);
      const active = runN + qN;
      const failN = Number(this.counts.failed || 0);
      pill.classList.toggle("active", active > 0);
      pill.classList.toggle("has-fail", active === 0 && failN > 0);
      if (active > 0) {
        pill.innerHTML = `<span class="tq-dot"></span><span>处理中 ${runN}${qN ? ` · 排队 ${qN}` : ""}</span>`;
        pill.title = "点击打开队列中心查看实时进度";
      } else if (failN > 0) {
        pill.innerHTML = `<svg class="ic"><use href="#i-list"/></svg><span>队列 (${failN} 失败)</span>`;
        pill.title = "有失败任务待处理，点击打开队列中心";
      } else {
        pill.innerHTML = `<svg class="ic"><use href="#i-list"/></svg><span>队列</span>`;
        pill.title = "打开队列中心";
      }
    },

    _rowHtml(t, kind) {
      const sm = _STATUS_META[t.status] || { label: t.status, cls: "muted" };
      const chLbl = _CH_LABEL[t.channel] || t.channel;
      const pct = t.progress_total > 0 ? Math.min(100, Math.round((t.progress_current / t.progress_total) * 100)) : 0;
      const metaBits = [
        t.warehouse_name || t.warehouse_key,
        t.operator,
        t.created_at ? t.created_at.slice(11, 19) : "",
        t.status === "running" ? `已耗时 ${_liveElapsed(t)}` : (t.elapsed_sec > 0 ? `耗时 ${_fmtDur(t.elapsed_sec)}` : ""),
      ].filter(Boolean);

      let actionHtml = "";
      if (kind === "queued") {
        actionHtml = `<button class="btn sm ghost danger-txt" onclick="TaskQueue.cancel(${t.id})">取消排队</button>`;
      } else if (kind === "finished") {
        const retryBtn = (t.status === "failed" || t.status === "cancelled")
          ? `<button class="btn sm secondary" onclick="TaskQueue.retry(${t.id})">↻ 重试</button>`
          : "";
        const ignoreBtn = t.status === "failed"
          ? `<button class="btn sm ghost" onclick="TaskQueue.ignore(${t.id})" title="忽略后不再提示失败，记录保留在列表里">忽略</button>`
          : "";
        actionHtml = `${retryBtn}${ignoreBtn}<button class="btn sm ghost" onclick="TaskQueue.remove(${t.id})" title="删除记录">删</button>`;
      }

      const detailLine = t.status === "failed"
        ? `<div class="tq-err">❌ ${esc(t.error || "执行失败")}</div>`
        : (t.status === "ignored"
          ? `<div class="tq-ignored-msg">已忽略，不再提醒${t.error ? ` · 原错误：${esc(t.error)}` : ""}</div>`
          : (t.result_message ? `<div class="tq-msg">${esc(t.result_message)}</div>` : ""));

      const stepLine = (kind === "running" && t.step)
        ? `<div class="tq-step">${esc(t.step)}${t.progress_total > 0 ? `（${t.progress_current}/${t.progress_total}）` : ""}</div>`
        : ((kind === "queued" && t.step && t.step !== "排队等待中")
          ? `<div class="tq-step">${esc(t.step)}</div>`
          : "");

      const barHtml = kind === "running"
        ? `<div class="tq-bar"><div class="tq-bar-fill ${t.progress_total > 0 ? "" : "indeterminate"}" style="width:${t.progress_total > 0 ? pct : 38}%"></div></div>`
        : "";

      return `<div class="tq-item tq-${esc(t.status)}">
        <div class="tq-pos">${kind === "queued" ? `#${t.position || ""}` : `<span class="tq-badge ${sm.cls}">${esc(sm.label)}</span>`}</div>
        <div class="tq-body">
          <div class="tq-head">
            <b class="tq-title">${esc(t.title)}</b>
            <span class="tq-ch tq-ch-${esc(t.channel)}">${esc(chLbl)}</span>
            ${t.summary ? `<span class="muted tq-sum">${esc(t.summary)}</span>` : ""}
          </div>
          <div class="tq-meta">${esc(metaBits.join(" · "))}</div>
          ${stepLine}
          ${barHtml}
          ${detailLine}
        </div>
        <div class="tq-ops">${actionHtml}</div>
      </div>`;
    },

    renderQueueCenter() {
      const statsEl = $("tqStats");
      if (!statsEl) return;
      const c = this.counts || {};
      statsEl.innerHTML = `
        <div class="stat accent"><div class="label">正在处理</div><div class="value">${c.running || 0}</div><div class="sub">单据 / 同步双通道</div></div>
        <div class="stat warn"><div class="label">等待排队</div><div class="value">${c.queued || 0}</div><div class="sub">按入队顺序依次执行</div></div>
        <div class="stat success"><div class="label">已完成</div><div class="value">${c.done || 0}</div><div class="sub">结果自动刷新到对应页面</div></div>
        <div class="stat ${(c.failed || 0) > 0 ? "danger" : ""}"><div class="label">失败 / 已取消</div><div class="value">${c.failed || 0} / ${c.cancelled || 0}</div><div class="sub">失败任务支持一键重试，不用管可点「忽略」</div></div>`;

      const runBox = $("tqRunningList");
      if (runBox) {
        runBox.innerHTML = this.running.length
          ? this.running.map((t) => this._rowHtml(t, "running")).join("")
          : `<div class="empty">当前没有正在处理的任务</div>`;
      }
      const qBox = $("tqQueuedList");
      if (qBox) {
        qBox.innerHTML = this.queued.length
          ? this.queued.map((t) => this._rowHtml(t, "queued")).join("")
          : `<div class="empty">队伍为空，没有等待处理的任务</div>`;
      }
      const finBox = $("tqFinishedList");
      if (finBox) {
        const list = this._filterFinStatus === "all"
          ? this.finished
          : this.finished.filter((t) => t.status === this._filterFinStatus);
        finBox.innerHTML = list.length
          ? list.map((t) => this._rowHtml(t, "finished")).join("")
          : `<div class="empty">暂无符合条件的历史任务记录</div>`;
      }
      const clrBtn = $("tqClearBtn");
      if (clrBtn) clrBtn.disabled = !this.finished.length;
    },

    async cancel(id) {
      return ActionGuard.run(`tq:cancel:${id}`, async () => {
        try {
          const r = await api(`/api/task-queue/${id}/cancel`, "POST");
          toast(r.message || "已取消排队");
          await this.poll(true);
        } catch (e) {
          toast("取消失败：" + e.message);
        }
      });
    },

    async ignore(id) {
      return ActionGuard.run(`tq:ignore:${id}`, async () => {
        try {
          const r = await api(`/api/task-queue/${id}/ignore`, "POST");
          toast(r.message || "已忽略该任务");
          await this.poll(true);
        } catch (e) {
          toast("忽略失败：" + e.message);
        }
      });
    },

    async retry(id) {
      return ActionGuard.run(`tq:retry:${id}`, async () => {
        try {
          const r = await api(`/api/task-queue/${id}/retry`, "POST");
          toast(r.message || "已重新加入队列");
          this.startPoll(2000);
          await this.poll(true);
        } catch (e) {
          toast("重试失败：" + e.message);
        }
      });
    },

    async remove(id) {
      return ActionGuard.run(`tq:del:${id}`, async () => {
        try {
          await api(`/api/task-queue/${id}`, "DELETE");
          await this.poll(true);
        } catch (e) {
          toast("删除失败：" + e.message);
        }
      });
    },

    async clearFinished(includeFailed = false) {
      const msg = includeFailed ? "清空所有已结束记录（含失败任务）？" : "清理已完成、已忽略与已取消的历史任务记录（保留失败任务）？";
      if (!(await uiConfirm(msg))) return;
      return ActionGuard.run("tq:clear", async () => {
        try {
          const r = await api("/api/task-queue/clear-finished", "POST", {
            warehouse: this._filterWh,
            include_failed: !!includeFailed,
          });
          toast(r.message || "已清理");
          await this.poll(true);
        } catch (e) {
          toast("清理失败：" + e.message);
        }
      });
    },
  };

  window.TaskQueue = TaskQueue;
})();
