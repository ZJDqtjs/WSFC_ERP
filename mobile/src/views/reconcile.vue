<template>
  <div class="sub-page">
    <van-nav-bar
      title="代发核对"
      left-arrow
      fixed
      placeholder
      @click-left="goBack"
    />

    <div style="padding:10px 12px 24px;">
      <!-- 新建后台核对任务 -->
      <div class="card">
        <div class="card-title">新建核对任务（后台异步）</div>
        <div class="row" style="gap:6px;">
          <van-field v-model="dateFrom" type="date" class="m-date" placeholder="起日" />
          <span class="muted">至</span>
          <van-field v-model="dateTo" type="date" class="m-date" placeholder="止日" />
        </div>
        <van-field
          v-model="noteText"
          type="textarea"
          rows="2"
          autosize
          class="m-input mt8"
          placeholder="可选：补充别名或装箱规则（自动记住），例：彩椒就是五彩甜椒"
        />
        <div class="row mt8" style="gap:8px;">
          <van-button size="small" plain icon="upgrade" class="grow" @click="pickFile">
            {{ billFile ? billFile.name : '选择账单（Excel/PDF/图片）' }}
          </van-button>
          <input ref="fileEl" type="file" accept=".xlsx,.xls,.csv,.pdf,image/*" style="display:none" @change="onFile" />
          <van-button size="small" type="primary" :loading="submitting" :disabled="!billFile" @click="submitJob">
            提交核对
          </van-button>
        </div>
      </div>

      <!-- 历史任务 -->
      <div class="card">
        <div class="card-title">
          <span>历史核对（{{ jobs.length }}）</span>
          <span class="grow" />
          <van-button size="mini" plain icon="replay" @click="loadJobs">刷新</van-button>
        </div>
        <div v-if="!jobs.length" class="empty">暂无核对任务</div>
        <div v-for="j in jobs.slice(0, 20)" :key="j.id" class="list-item" :style="activeId === j.id ? 'background:var(--m-primary-light);border-radius:8px;padding:10px 8px;' : ''" @click="selectJob(j.id)">
          <div class="row">
            <van-tag :type="statusType(j.status)" plain>{{ statusLabel(j.status) }}</van-tag>
            <span class="bold grow ellipsis">{{ j.filename }}</span>
            <van-button v-if="j.status === 'done' || j.status === 'failed'" size="mini" plain @click.stop="rerunJob(j)">重核</van-button>
          </div>
          <div class="item-meta">
            #{{ j.id }} · {{ j.created_at }}
            <template v-if="j.date_from || j.date_to"> · {{ j.date_from || '—' }}~{{ j.date_to || '—' }}</template>
            <template v-if="j.summary"> · 单据 {{ fmtMoney(j.summary.doc_total) }} / 差 {{ fmtMoney(j.summary.diff) }}</template>
          </div>
          <div v-if="j.error" class="alert err" style="margin-top:4px;">{{ j.error }}</div>
        </div>
      </div>

      <!-- 结果详情 -->
      <div v-if="detail" class="card">
        <div class="card-title">
          <span class="ellipsis grow">核对结果 · #{{ detail.id }}</span>
          <van-button size="mini" plain icon="down" @click="downloadOrig">原文件</van-button>
          <van-button v-if="res" size="mini" plain @click="exportCsv">CSV</van-button>
          <van-button size="mini" plain type="danger" @click="delJob">删除</van-button>
        </div>

        <div v-if="detail.status === 'pending' || detail.status === 'processing'" class="alert warn">
          正在后台识别核对中，每 3 秒自动刷新…
        </div>

        <template v-else-if="res">
          <div class="stat-grid cols2" style="margin-bottom:10px;">
            <div class="stat accent"><div class="label">单据总额</div><div class="value">{{ fmtMoney(rs.doc_total) }}</div><div class="sub">{{ rs.doc_rows || 0 }} 行</div></div>
            <div class="stat"><div class="label">系统总额</div><div class="value">{{ fmtMoney(rs.system_total) }}</div><div class="sub">全量 {{ fmtMoney(rs.system_all_total) }}</div></div>
            <div class="stat" :class="Math.abs(num(rs.matched_diff)) < 0.01 ? 'success' : 'danger'">
              <div class="label">已匹配差异</div>
              <div class="value">{{ fmtMoney(rs.matched_diff) }}</div>
              <div class="sub">一致 {{ rs.same || 0 }} · 差 {{ rs.diff_groups || 0 }}</div>
            </div>
            <div class="stat warn">
              <div class="label">未匹配单据</div>
              <div class="value">{{ fmtMoney(rs.unmatched_doc_total) }}</div>
              <div class="sub">货{{ fmtNum(rs.unmatched_doc_qty_goods) }} 包{{ fmtNum(rs.unmatched_doc_qty_pack) }}</div>
            </div>
          </div>
          <div class="muted" style="margin-bottom:8px;">仅系统总额：{{ fmtMoney(rs.only_system_total) }}（{{ rs.only_system || 0 }} 组）</div>

          <div v-if="(res.aliases || []).length" class="chip-row" style="margin-bottom:8px;">
            <van-tag v-for="(a, i) in res.aliases" :key="i" plain type="primary">{{ a.from }} → {{ a.to }}</van-tag>
          </div>

          <div class="chip-row" style="margin-bottom:8px;">
            <button v-for="st in filterOpts" :key="st.key" type="button" class="chip-btn" :class="{ active: statusFilter === st.key }" @click="statusFilter = st.key">
              {{ st.label }}
            </button>
          </div>
          <van-search v-model="rowKw" placeholder="筛选品名/日期" style="padding:0;margin-bottom:8px;" />

          <div v-if="!filteredRows.length" class="empty">无匹配明细</div>
          <div v-for="(r, i) in filteredRows.slice(0, 150)" :key="i" class="list-item">
            <div class="row">
              <van-tag :type="rowTagType(r.status)" plain>{{ r.status }}</van-tag>
              <span class="bold grow ellipsis">{{ r.system_name || r.family || r.doc_names }}</span>
              <span class="mono bold" :class="Math.abs(num(r.amount_diff)) > 0.01 ? 'up' : 'down'">
                {{ (num(r.amount_diff) > 0 ? '+' : '') + fmtMoney(r.amount_diff) }}
              </span>
            </div>
            <div class="item-meta">
              {{ r.date }} · 单据 {{ fmtNum(r.doc_quantity) }}{{ r.doc_unit }} {{ fmtMoney(r.doc_amount) }}
              / 系统 {{ fmtNum(r.system_quantity) }}{{ r.system_unit }} {{ fmtMoney(r.system_amount) }}
              <span v-if="r.qty_unit_same === false" style="color:var(--m-amber);">*单位不同</span>
            </div>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { showToast, showConfirmDialog } from 'vant'
import api, { upload, downloadFile } from '../api'
import { fmtMoney, fmtNum, num } from '../utils/format'

const router = useRouter()
const dateFrom = ref('')
const dateTo = ref('')
const noteText = ref('')
const fileEl = ref(null)
const billFile = ref(null)
const submitting = ref(false)

const jobs = ref([])
const activeId = ref(null)
const detail = ref(null)
const statusFilter = ref('')
const rowKw = ref('')
let pollTimer = null

const filterOpts = [
  { key: '', label: '全部' },
  { key: '金额差异', label: '金额差异' },
  { key: '仅单据', label: '仅单据' },
  { key: '仅系统', label: '仅系统' },
  { key: '一致', label: '一致' },
]

const res = computed(() => (detail.value && detail.value.result) || null)
const rs = computed(() => (res.value && res.value.summary) || {})
const filteredRows = computed(() => {
  const rows = (res.value && res.value.rows) || []
  const s = (rowKw.value || '').trim().toLowerCase()
  return rows.filter((r) => {
    if (statusFilter.value && r.status !== statusFilter.value) return false
    if (!s) return true
    return `${r.date} ${r.family} ${r.doc_names} ${r.system_name} ${r.system_spec}`.toLowerCase().includes(s)
  })
})

function statusLabel(s) { return { pending: '排队中', processing: '识别中', done: '已完成', failed: '失败' }[s] || s }
function statusType(s) { return { pending: 'default', processing: 'primary', done: 'success', failed: 'danger' }[s] || 'default' }
function rowTagType(s) { return { 一致: 'success', 金额差异: 'danger', 仅单据: 'warning', 仅系统: 'default' }[s] || 'default' }
function goBack() {
  if (history.length > 1) router.back()
  else router.replace('/payables')
}

function pickFile() { fileEl.value && fileEl.value.click() }
function onFile(e) {
  billFile.value = (e.target.files && e.target.files[0]) || null
  e.target.value = ''
}

async function submitJob() {
  if (!billFile.value) { showToast('请先选择账单文件'); return }
  submitting.value = true
  try {
    const r = await upload('/api/reconcile/dropship/jobs', billFile.value, {
      text: noteText.value.trim(),
      date_from: dateFrom.value,
      date_to: dateTo.value,
    })
    showToast(`已提交核对任务 #${r.id}`)
    billFile.value = null
    noteText.value = ''
    await loadJobs()
    selectJob(r.id)
  } catch (err) {
    showToast('提交失败：' + err.message)
  }
  submitting.value = false
}

async function loadJobs() {
  try {
    const r = await api('/api/reconcile/dropship/jobs')
    jobs.value = r.jobs || []
  } catch (err) { showToast(err.message) }
}

function stopPoll() {
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null }
}
async function selectJob(id) {
  stopPoll()
  activeId.value = id
  try {
    const d = await api(`/api/reconcile/dropship/jobs/${id}`)
    detail.value = d
    if (d.status === 'pending' || d.status === 'processing') {
      pollTimer = setTimeout(() => selectJob(id), 3000)
    } else {
      loadJobs()
    }
  } catch (err) { showToast(err.message) }
}

async function rerunJob(j) {
  try {
    await api(`/api/reconcile/dropship/jobs/${j.id}/rerun`, 'POST')
    showToast('已触发重新核对')
    selectJob(j.id)
  } catch (err) { showToast(err.message) }
}
function downloadOrig() {
  if (detail.value) downloadFile(`/api/reconcile/dropship/jobs/${detail.value.id}/file`, detail.value.filename)
}
async function delJob() {
  if (!detail.value) return
  try { await showConfirmDialog({ title: '删除任务', message: '确认删除这条核对记录？' }) } catch (e) { return }
  try {
    await api(`/api/reconcile/dropship/jobs/${detail.value.id}`, 'DELETE')
    showToast('已删除')
    detail.value = null
    activeId.value = null
    loadJobs()
  } catch (err) { showToast(err.message) }
}
function exportCsv() {
  const rows = filteredRows.value
  const head = ['日期', '状态', '品名', '单据数量', '单据金额', '系统数量', '系统金额', '金额差异']
  const lines = [head.join(',')].concat(rows.map((r) => [
    r.date, r.status, `"${String(r.system_name || r.family || r.doc_names || '').replace(/"/g, '""')}"`,
    r.doc_quantity, r.doc_amount, r.system_quantity, r.system_amount, r.amount_diff,
  ].join(',')))
  const blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `reconcile_${detail.value.id}.csv`
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

onMounted(loadJobs)
onUnmounted(stopPoll)
</script>
