<template>
  <div>
    <!-- 月份 + 多文件导入 -->
    <div class="card">
      <div class="row" style="gap:6px;">
        <van-button size="mini" plain icon="arrow-left" @click="month = shiftMonth(month, -1); load()" />
        <span class="bold grow" style="text-align:center;">{{ month }}</span>
        <van-button size="mini" plain icon="arrow" @click="month = shiftMonth(month, 1); load()" />
      </div>
      <div class="row mt8" style="gap:6px;">
        <van-field v-model="carrier" class="m-input" style="width:110px;" placeholder="承运商" />
        <van-button size="small" type="primary" icon="upgrade" class="grow" :loading="uploading" @click="pickFiles">
          导入京东月结账单（可多选）
        </van-button>
        <input ref="fileEl" type="file" multiple accept=".xlsx,.xls,.csv" style="display:none" @change="onFiles" />
      </div>
      <div class="muted mt8" style="font-size:11.5px;">支持同时上传配送 / 调拨 / 仓储 3 类京东月结账单，按 bill_no 自动幂等去重。</div>
    </div>

    <!-- 4 KPI -->
    <div class="stat-grid cols2" style="margin-bottom:10px;">
      <div class="stat danger">
        <div class="label">实际总运费</div>
        <div class="value">{{ fmtMoney(ms.actual_express) }}</div>
      </div>
      <div class="stat">
        <div class="label">系统预估</div>
        <div class="value">{{ fmtMoney(ms.system_estimated) }}</div>
      </div>
      <div class="stat" :class="num(ms.diff_amount) > 0 ? 'danger' : 'success'">
        <div class="label">回冲差额</div>
        <div class="value">{{ (num(ms.diff_amount) > 0 ? '+' : '') + fmtMoney(ms.diff_amount) }}</div>
      </div>
      <div class="stat accent">
        <div class="label">已导批次 / 匹配</div>
        <div class="value">{{ batches.length }} 批</div>
        <div class="sub">未匹配 {{ skuRes.unmatched_count || 0 }} 笔 / {{ fmtMoney(skuRes.unmatched_total) }}</div>
      </div>
    </div>

    <!-- 3 类主体拆解 -->
    <div v-if="ms.breakdown" class="card">
      <div class="card-title">账单类型拆解</div>
      <div v-for="t in breakRows" :key="t.key" class="list-item row">
        <span class="bold grow">{{ t.label }}</span>
        <span class="muted" style="font-size:12px;">预估 {{ fmtMoney(t.estimated) }}</span>
        <span class="mono bold" style="min-width:86px;text-align:right;">{{ fmtMoney(t.actual) }}</span>
      </div>
    </div>

    <!-- 已导入批次 -->
    <div class="card">
      <div class="card-title">已导入账单批次（{{ batches.length }}）</div>
      <div v-if="!batches.length" class="empty">本月暂未导入快递账单</div>
      <div v-for="b in batches" :key="b.id" class="list-item">
        <div class="row">
          <van-tag plain type="primary">{{ b.bill_type_label || b.bill_type }}</van-tag>
          <span class="bold grow ellipsis">{{ b.subject_name || b.filename }}</span>
          <span class="mono bold">{{ fmtMoney(b.total_actual) }}</span>
        </div>
        <div class="item-meta row">
          <span class="grow ellipsis">
            {{ b.bill_no || '—' }} · {{ b.matched_count }}/{{ b.row_count }} 条（{{ Math.round(num(b.match_rate) * (num(b.match_rate) <= 1 ? 100 : 1)) }}%）
          </span>
          <van-button size="mini" plain type="danger" @click="delBatch(b)">删除</van-button>
        </div>
      </div>
    </div>

    <!-- 未匹配寄件人告警 -->
    <div v-if="(skuRes.unmatched_by_sender || []).length" class="card">
      <div class="card-title" style="color:var(--m-amber);">未匹配寄件人（{{ skuRes.unmatched_count }} 笔）</div>
      <div v-for="u in skuRes.unmatched_by_sender" :key="u.sender" class="list-item row">
        <span class="grow ellipsis">{{ u.sender || '未知寄件人' }}</span>
        <span class="muted">{{ u.count }} 笔</span>
        <span class="mono bold up">{{ fmtMoney(u.amount) }}</span>
      </div>
    </div>

    <!-- SKU 回冲差额 -->
    <div v-if="(skuRes.skus || []).length" class="card">
      <div class="card-title">SKU 回冲差额（{{ skuRes.skus.length }}）</div>
      <div v-for="s in skuRes.skus.slice(0, 80)" :key="`${s.warehouse_key}:${s.sku_code}`" class="list-item">
        <div class="row">
          <span class="bold grow ellipsis">{{ s.product_name || s.sku_code }}</span>
          <span class="mono" :class="num(s.diff_fee) > 0 ? 'up' : 'down'">
            {{ (num(s.diff_fee) > 0 ? '+' : '') + fmtMoney(s.diff_fee) }}
          </span>
        </div>
        <div class="item-meta">{{ s.warehouse_name }} · {{ s.sku_code }} · {{ s.count }} 单 · 实 {{ fmtMoney(s.actual_fee) }} / 估 {{ fmtMoney(s.estimated_fee) }}</div>
      </div>
    </div>

    <!-- 折叠：月度盘点损益结转 -->
    <details class="m-fold" style="margin-bottom:10px;" @toggle="onLossToggle">
      <summary>月度盘点损益结转（{{ month }}）</summary>
      <div class="row mt8" style="gap:12px;">
        <div class="row" style="gap:4px;"><span class="muted">含历史未分类</span><van-switch v-model="incLegacy" size="18" @change="loadLoss" /></div>
        <div class="row" style="gap:4px;"><span class="muted">含盘盈</span><van-switch v-model="incGain" size="18" @change="loadLoss" /></div>
      </div>
      <div v-if="!lossItems.length" class="empty">暂无待结转盘点损益</div>
      <div v-for="it in lossItems" :key="it.warehouse_key" class="list-item">
        <div class="row">
          <span class="bold grow">{{ it.warehouse_name }}</span>
          <van-tag :type="it.closed ? 'success' : 'warning'" plain>{{ it.closed ? '已结转' : '未结转' }}</van-tag>
        </div>
        <div class="item-meta">
          真实盘亏 {{ fmtMoney(it.real_loss_value) }} · 盘盈 {{ fmtMoney(it.real_gain_value) }}
          <template v-if="it.excluded_book_lines > 0"> · 已屏蔽账务纠错 {{ it.excluded_book_lines }} 行</template>
        </div>
        <div class="item-meta row">
          <span class="grow">扣回款后净损：<b>{{ fmtMoney(it.closed ? it.closed_net_loss : it.net_loss_after_recovery) }}</b></span>
          <van-button v-if="!it.closed" size="mini" type="primary" @click="closeLoss(it)">结转进利润表</van-button>
          <van-button v-else size="mini" plain type="danger" @click="reopenLoss(it)">撤销结转</van-button>
        </div>
      </div>
    </details>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { showToast, showConfirmDialog } from 'vant'
import api, { uploadMulti } from '../../api'
import { fmtMoney, num, curMonthStr, shiftMonth } from '../../utils/format'

const month = ref(curMonthStr())
const carrier = ref('京东物流')
const fileEl = ref(null)
const uploading = ref(false)
const batches = ref([])
const skuRes = ref({})

const incLegacy = ref(false)
const incGain = ref(false)
const lossItems = ref([])

const ms = computed(() => (skuRes.value && skuRes.value.month_summary) || {})
const breakRows = computed(() => {
  const b = ms.value.breakdown || {}
  return [
    { key: 'delivery', label: '快递配送费', ...(b.delivery || {}) },
    { key: 'transfer', label: '运输调拨费', ...(b.transfer || {}) },
    { key: 'storage', label: '仓储费用', ...(b.storage || {}) },
  ]
})

function pickFiles() { fileEl.value && fileEl.value.click() }
async function onFiles(e) {
  const files = Array.from(e.target.files || [])
  e.target.value = ''
  if (!files.length) return
  uploading.value = true
  try {
    const res = await uploadMulti('/api/express-reconcile/import', files, {
      settle_month: month.value,
      carrier: carrier.value.trim() || '京东物流',
    })
    showToast(`已导入 ${res.count || 1} 批账单`)
    load()
  } catch (err) {
    showToast('导入失败：' + err.message)
  }
  uploading.value = false
}

async function load() {
  try {
    const [b, s] = await Promise.all([
      api(`/api/express-reconcile/batches?settle_month=${month.value}`),
      api(`/api/express-reconcile/sku-summary?month=${month.value}`),
    ])
    batches.value = b.items || []
    skuRes.value = s || {}
  } catch (err) {
    showToast('加载失败：' + err.message)
  }
  if (lossItems.value.length) loadLoss()
}

async function delBatch(b) {
  try {
    await showConfirmDialog({ title: '删除账单批次', message: `确认删除「${b.subject_name || b.filename}」？` })
  } catch (e) { return }
  try {
    await api(`/api/express-reconcile/batches/${b.id}`, 'DELETE')
    showToast('已删除')
    load()
  } catch (err) { showToast(err.message) }
}

function onLossToggle(e) {
  if (e.target && e.target.open) loadLoss()
}
async function loadLoss() {
  try {
    const res = await api(`/api/stock-loss/preview?month=${month.value}&include_legacy=${incLegacy.value}&include_gain=${incGain.value}`)
    lossItems.value = res.items || []
  } catch (err) { showToast(err.message) }
}
async function closeLoss(it) {
  try {
    await api('/api/stock-loss/close', 'POST', {
      month: month.value,
      warehouse_key: it.warehouse_key,
      include_legacy: incLegacy.value,
      include_gain: incGain.value,
    })
    showToast(`已结转 ${it.warehouse_name}`)
    loadLoss()
  } catch (err) { showToast(err.message) }
}
async function reopenLoss(it) {
  try {
    await api(`/api/stock-loss/${it.closure_id}`, 'DELETE')
    showToast('已撤销结转')
    loadLoss()
  } catch (err) { showToast(err.message) }
}

defineExpose({ load })
onMounted(load)
</script>
