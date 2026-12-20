<template>
  <div>
    <div class="card">
      <div class="chip-row" style="margin-bottom:6px;">
        <button v-for="s in statusOpts" :key="s.key" type="button" class="chip-btn" :class="{ active: status === s.key }" @click="status = s.key; load()">{{ s.label }}</button>
      </div>
      <div v-if="dateOpts.length" class="chip-row">
        <button type="button" class="chip-btn" :class="{ active: dateFilter === '' }" @click="dateFilter = ''">全部日期</button>
        <button v-for="d in dateOpts" :key="d" type="button" class="chip-btn" :class="{ active: dateFilter === d }" @click="dateFilter = d">{{ d }}</button>
      </div>
    </div>

    <div v-if="!shownTodos.length" class="card"><div class="empty">当前筛选无微信群待办</div></div>

    <div v-for="t in shownTodos" :key="t.id" class="card">
      <div class="row" style="margin-bottom:6px;">
        <van-tag :type="t.status === 'auto_confirmed' ? 'success' : (t.status === 'confirmed' ? 'primary' : (t.todo_kind === 'ledger' ? 'warning' : 'danger'))" plain size="mini">
          {{ statusText(t.status) }}
        </van-tag>
        <van-tag v-if="t.todo_kind === 'ledger'" type="warning" plain size="mini" style="margin-left:4px;">管理账</van-tag>
        <span class="bold grow ellipsis" style="margin-left:6px;">{{ t.title || t.group_name }}</span>
      </div>
      <div class="muted" style="margin-bottom:6px;">
        群：{{ t.group_name }} · {{ t.warehouse_name || t.warehouse_key }} · {{ (t.created_at || '').slice(0, 16) }}
      </div>
      <div v-if="t.summary" class="muted" style="margin-bottom:6px;">{{ t.summary }}</div>

      <!-- 附件图片画廊 -->
      <div v-if="(t.attachments || []).length" class="att-row">
        <div v-for="(a, ai) in t.attachments" :key="a.url" class="att-thumb">
          <img :src="assetUrl(a.url)" @click="previewGallery(t.attachments, ai)" />
          <van-checkbox v-if="t.status === 'pending'" :model-value="isAttPicked(t, a.url)" @click="toggleAtt(t, a.url)" />
        </div>
      </div>

      <!-- AI 依据（默认折叠） -->
      <details v-if="t.ai_reason" class="m-fold" style="margin-bottom:8px;">
        <summary>AI 识别依据</summary>
        <div class="muted" style="margin-top:4px;white-space:pre-wrap;line-height:1.5;">{{ t.ai_reason }}</div>
      </details>

      <!-- 待处理：切换分仓 + 纠错重解析 -->
      <template v-if="t.status === 'pending'">
        <div class="row mt8" style="gap:6px;">
          <span class="muted">分仓</span>
          <select class="pick grow" :value="t.warehouse_key" @change="rematch(t, $event.target.value)">
            <option v-for="w in warehouses" :key="w.key" :value="w.key">{{ w.name }}</option>
          </select>
        </div>

        <!-- 明细行预览（入库单） -->
        <div v-if="t.todo_kind !== 'ledger' && (draftLines(t).length)" class="mt8">
          <div v-for="(ln, li) in draftLines(t)" :key="li" class="list-item">
            <div class="row">
              <span class="bold grow ellipsis">{{ ln.product_name || ln.recognized_name }}</span>
              <span class="mono">{{ ln.quantity }}{{ ln.unit }} × ¥{{ ln.unit_price }}</span>
            </div>
            <div class="item-meta">金额 ¥{{ ((+ln.quantity || 0) * (+ln.unit_price || 0)).toFixed(2) }}<template v-if="!ln.product_id"> · <span style="color:var(--m-amber);">未匹配(确认时新建或手选)</span></template></div>
          </div>
          <div class="row mt8" style="justify-content:space-between;">
            <span class="muted">同步记入管理账</span>
            <van-switch :model-value="syncMap[t.id] !== false" size="18" @update:model-value="syncMap[t.id] = $event" />
          </div>
        </div>

        <!-- 管理账待办明细 -->
        <div v-else-if="t.todo_kind === 'ledger'" class="mt8">
          <div v-for="(ln, li) in ledgerItems(t)" :key="li" class="list-item row">
            <div class="grow">
              <div class="bold">{{ ln.category || ln.nature }}</div>
              <div class="muted">{{ ln.date }} · {{ ln.remark || '' }}</div>
            </div>
            <span class="mono bold">{{ fmtMoney(ln.amount) }}</span>
          </div>
        </div>

        <!-- 补充纠错重解析 -->
        <div class="row mt8" style="gap:6px;">
          <van-field v-model="hintMap[t.id]" class="m-input grow" placeholder="识别有误？填说明重解析（自动记住）" />
          <van-button size="small" plain :loading="busyId === t.id" @click="correctTodo(t)">重解析</van-button>
        </div>

        <div class="row mt8" style="gap:8px;justify-content:flex-end;">
          <van-button size="small" plain @click="ignoreTodo(t)">忽略</van-button>
          <van-button size="small" type="success" :loading="busyId === t.id" @click="confirmTodo(t)">
            {{ t.todo_kind === 'ledger' ? '确认记管理账' : '确认入库' }}
          </van-button>
        </div>
      </template>

      <!-- AI 自动入库：允许一键驳回重判 -->
      <div v-else-if="t.status === 'auto_confirmed'" class="row mt8" style="gap:8px;justify-content:flex-end;">
        <span class="muted grow">已通过专家团会审自动入库</span>
        <van-button size="mini" plain type="danger" :loading="busyId === t.id" @click="rejectTodo(t)">驳回重判</van-button>
      </div>

      <!-- 已忽略：重开 -->
      <div v-else-if="t.status === 'ignored'" class="row mt8" style="justify-content:flex-end;">
        <van-button size="mini" plain @click="reopenTodo(t)">重新打开</van-button>
      </div>
    </div>

    <!-- 近期采集批次与重试 -->
    <details v-if="recentBatches.length" class="m-fold">
      <summary>近期采集批次（{{ recentBatches.length }}）</summary>
      <div v-for="b in recentBatches" :key="b.id" class="list-item row">
        <div class="grow">
          <div class="bold ellipsis">{{ b.group_name || ('批次#' + b.id) }}</div>
          <div class="muted">{{ b.status }} · {{ b.created_at }}</div>
        </div>
        <van-button v-if="b.status === 'failed'" size="mini" plain type="primary" @click="retryBatch(b)">重试</van-button>
      </div>
    </details>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { showToast, showConfirmDialog, showImagePreview } from 'vant'
import api, { assetUrl } from '../../api'
import { fmtMoney, num, todayStr } from '../../utils/format'

const emit = defineEmits(['changed'])
const statusOpts = [
  { key: 'pending', label: '待处理' },
  { key: 'auto_confirmed', label: 'AI自动入库' },
  { key: 'confirmed', label: '已入库' },
  { key: 'ignored', label: '已忽略' },
]

const status = ref('pending')
const dateFilter = ref('')
const todos = ref([])
const warehouses = ref([])
const recentBatches = ref([])
const busyId = ref(0)
const hintMap = reactive({})
const syncMap = reactive({})
const attMap = reactive({})

const dateOpts = computed(() => [...new Set(todos.value.map((t) => (t.created_at || '').slice(0, 10)).filter(Boolean))])
const shownTodos = computed(() =>
  dateFilter.value ? todos.value.filter((t) => (t.created_at || '').startsWith(dateFilter.value)) : todos.value
)

function statusText(s) {
  return { pending: '待处理', auto_confirmed: 'AI自动入库', confirmed: '已入库', ignored: '已忽略' }[s] || s
}
function draftLines(t) { return (t.draft && Array.isArray(t.draft.lines) ? t.draft.lines : []) }
function ledgerItems(t) { return (t.draft && Array.isArray(t.draft.items) ? t.draft.items : []) }

function isAttPicked(t, url) {
  if (!attMap[t.id]) return true
  return attMap[t.id].includes(url)
}
function toggleAtt(t, url) {
  if (!attMap[t.id]) attMap[t.id] = (t.attachments || []).filter((a) => a.valid !== false).map((a) => a.url)
  const arr = attMap[t.id]
  const i = arr.indexOf(url)
  if (i >= 0) arr.splice(i, 1)
  else arr.push(url)
}
function previewGallery(list, idx) {
  showImagePreview({ images: list.map((a) => assetUrl(a.url)), startPosition: idx })
}

async function load() {
  try {
    const r = await api(`/api/wechat/todos?status=${status.value}&limit=60`)
    todos.value = r.todos || []
    warehouses.value = r.warehouses || []
    recentBatches.value = r.recent_batches || []
    emit('changed', r.pending_count || 0)
  } catch (e) { showToast('加载微信待办失败：' + e.message) }
}

async function rematch(t, whKey) {
  busyId.value = t.id
  try {
    const updated = await api(`/api/wechat/todos/${t.id}/rematch`, 'POST', { warehouse_key: whKey })
    const idx = todos.value.findIndex((x) => x.id === t.id)
    if (idx >= 0) todos.value[idx] = updated
    showToast('已按新分仓重新匹配商品')
  } catch (e) { showToast(e.message) }
  busyId.value = 0
}

async function correctTodo(t) {
  const hint = (hintMap[t.id] || '').trim()
  if (!hint) { showToast('请先填写补充纠错说明'); return }
  busyId.value = t.id
  try {
    const r = await api(`/api/wechat/todos/${t.id}/correct`, 'POST', { hint })
    const idx = todos.value.findIndex((x) => x.id === t.id)
    if (idx >= 0 && r.todo) todos.value[idx] = r.todo
    hintMap[t.id] = ''
    showToast(r.memory && r.memory.added ? `已重解析并记住规则：${r.memory.text}` : '已重新解析')
  } catch (e) { showToast('纠错重解析失败：' + e.message) }
  busyId.value = 0
}

async function confirmTodo(t) {
  busyId.value = t.id
  try {
    if (t.todo_kind === 'ledger') {
      await api(`/api/wechat/todos/${t.id}/confirm-ledger`, 'POST', { items: ledgerItems(t), remember_rule: '' })
      showToast('已确认记入管理账')
    } else {
      const d = t.draft || {}
      const selAtt = attMap[t.id] || (t.attachments || []).filter((a) => a.valid !== false).map((a) => a.url)
      const r = await api(`/api/wechat/todos/${t.id}/confirm`, 'POST', {
        warehouse_key: t.warehouse_key,
        date: d.date || todayStr(),
        supplier: d.supplier || '',
        pay_status: d.pay_status || 'paid',
        paid_amount: num(d.paid_amount),
        adjust_amount: num(d.adjust_amount),
        freight: num(d.freight),
        handling: num(d.handling),
        fee: num(d.fee),
        remark: d.remark || '',
        selected_attachments: selAtt,
        lines: draftLines(t).map((l) => ({
          product_id: l.product_id || null,
          product_name: l.product_name || l.recognized_name || '',
          category: l.category || '',
          unit: l.unit || '',
          quantity: num(l.quantity),
          unit_price: num(l.unit_price),
          date: l.date || d.date || todayStr(),
        })),
        sync_to_ledger: syncMap[t.id] !== false,
      })
      showToast(`已入库 ${(r.created_inbound_ids || []).length} 条` + (r.ledger_synced ? `（同步管理账 ${r.ledger_synced} 条）` : ''))
    }
    load()
  } catch (e) { showToast('确认失败：' + e.message) }
  busyId.value = 0
}

async function ignoreTodo(t) {
  try {
    await api(`/api/wechat/todos/${t.id}/ignore`, 'POST', {})
    showToast('已忽略')
    load()
  } catch (e) { showToast(e.message) }
}
async function reopenTodo(t) {
  try {
    await api(`/api/wechat/todos/${t.id}/reopen`, 'POST', {})
    showToast('已重新打开')
    load()
  } catch (e) { showToast(e.message) }
}
async function rejectTodo(t) {
  try { await showConfirmDialog({ title: '驳回重判', message: '将安全撤回本次自动入库单并将待办退回「待处理」，确认？' }) } catch (e) { return }
  busyId.value = t.id
  try {
    await api(`/api/wechat/todos/${t.id}/reject`, 'POST', { reason: '移动端驳回重判' })
    showToast('已撤回并退回待处理')
    load()
  } catch (e) { showToast('驳回失败：' + e.message) }
  busyId.value = 0
}
async function retryBatch(b) {
  try {
    await api(`/api/wechat/batches/${b.id}/retry`, 'POST', {})
    showToast('已重新排队解析')
    load()
  } catch (e) { showToast(e.message) }
}

defineExpose({ load })
onMounted(load)
</script>

<style scoped>
.pick { font-size: 13px; padding: 5px 6px; border: 1px solid var(--m-border); border-radius: 6px; background: var(--m-card); color: var(--m-text); }
.att-row { display: flex; gap: 8px; overflow-x: auto; padding-bottom: 4px; margin-bottom: 6px; }
.att-thumb { display: flex; flex-direction: column; align-items: center; gap: 4px; flex-shrink: 0; }
.att-thumb img { width: 64px; height: 64px; object-fit: cover; border-radius: 8px; border: 1px solid var(--m-border); }
</style>
