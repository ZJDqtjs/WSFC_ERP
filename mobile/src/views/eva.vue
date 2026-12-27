<template>
  <div class="sub-page">
    <van-nav-bar title="待办中心" left-arrow fixed placeholder @click-left="goBack">
      <template #right>
        <van-button size="mini" plain @click="$router.push('/reconcile')">核对</van-button>
        <van-button size="mini" plain type="primary" style="margin-left:4px;" @click="openReviewCfg">专家团</van-button>
      </template>
    </van-nav-bar>

    <div style="padding:10px 12px 24px;">
      <div class="seg" style="margin-bottom:10px;">
        <button v-for="t in tabs" :key="t.key" type="button" class="seg-item" :class="{ active: tab === t.key }" @click="tab = t.key">
          {{ t.label }}<span v-if="badgeOf(t.key) > 0" class="tab-cnt">{{ badgeOf(t.key) }}</span>
        </button>
      </div>

      <!-- 全部汇总 -->
      <template v-if="tab === 'all'">
        <div class="stat-grid cols2" style="margin-bottom:10px;">
          <div class="stat accent" @click="tab = 'sys'"><div class="label">系统待办</div><div class="value">{{ sysCount }}</div><div class="sub">财务/盘点/日常</div></div>
          <div class="stat success" @click="tab = 'wx'"><div class="label">微信群</div><div class="value">{{ wxCount }}</div><div class="sub">自动识图入库</div></div>
          <div class="stat" @click="tab = 'ai'"><div class="label">AI 识别</div><div class="value">{{ aiPending.length }}</div><div class="sub">自动入库留痕 {{ autoRevCount }}</div></div>
          <div class="stat warn" @click="tab = 'jst'"><div class="label">聚水潭 / POP</div><div class="value">{{ jstTasks.length + popTasks.length }}</div><div class="sub">聚{{ jstTasks.length }} · POP{{ popTasks.length }}</div></div>
        </div>
        <div class="card">
          <div class="card-title">快捷处理</div>
          <div class="row wrap" style="gap:8px;">
            <van-button size="small" plain type="primary" @click="tab = 'sys'">系统待办 ({{ sysCount }})</van-button>
            <van-button size="small" plain type="success" @click="tab = 'wx'">微信群 ({{ wxCount }})</van-button>
            <van-button size="small" plain @click="tab = 'ai'; aiSub = 'auto'">AI自动入库 ({{ autoRevCount }})</van-button>
            <van-button size="small" plain type="warning" @click="tab = 'jst'">聚水潭 ({{ jstTasks.length }})</van-button>
            <van-button size="small" plain type="danger" @click="tab = 'pop'">京麦POP ({{ popTasks.length }})</van-button>
          </div>
        </div>
      </template>

      <!-- 系统待办 -->
      <EvaSysTab v-else-if="tab === 'sys'" @changed="(n) => sysCount = n" />

      <!-- 微信群待办 -->
      <EvaWxTab v-else-if="tab === 'wx'" @changed="(n) => wxCount = n" />

      <!-- AI 识别（队列 + 自动入库留痕 + AI 记忆） -->
      <template v-else-if="tab === 'ai'">
        <div class="chip-row" style="margin-bottom:8px;">
          <button type="button" class="chip-btn" :class="{ active: aiSub === 'queue' }" @click="aiSub = 'queue'">本地队列 ({{ aiPending.length }})</button>
          <button type="button" class="chip-btn" :class="{ active: aiSub === 'auto' }" @click="aiSub = 'auto'; loadReviews()">自动入库留痕 ({{ autoRevCount }})</button>
          <button type="button" class="chip-btn" :class="{ active: aiSub === 'mem' }" @click="aiSub = 'mem'; loadMemories()">AI 记忆 ({{ memories.length }})</button>
        </div>

        <template v-if="aiSub === 'queue'">
          <div class="card">
            <div class="card-title">
              <span class="grow">本机 AI 识别队列</span>
              <van-button v-if="aiRows.length" size="mini" plain type="danger" @click="clearAiQueue">清空</van-button>
              <van-button size="mini" plain icon="replay" @click="loadAi">刷新</van-button>
            </div>
            <div v-if="!aiRows.length" class="empty">暂无识别记录</div>
            <div v-for="r in aiRows" :key="r.id" class="list-item">
              <div class="row">
                <van-tag plain type="primary">{{ typeLabel(r.type) }}</van-tag>
                <span class="grow item-title ellipsis" style="margin-left:6px;">{{ r.summary || '（无明细）' }}</span>
                <van-tag :type="r.status === 'submitted' ? 'success' : (r.status === 'auto_confirmed' ? 'primary' : 'warning')" plain>
                  {{ r.status === 'submitted' ? '已提交' : (r.status === 'auto_confirmed' ? '自动入库' : '待处理') }}
                </van-tag>
              </div>
              <div class="item-meta">{{ fmtTime(r.at) }} · {{ r.count || 0 }} 行 · {{ r.date || '—' }}</div>
              <div class="row" style="margin-top:6px;justify-content:flex-end;gap:8px;">
                <van-button v-if="r.status !== 'submitted' && r.status !== 'auto_confirmed'" size="mini" plain @click="$router.push('/home')">去工作台</van-button>
                <van-button v-if="r.status !== 'submitted' && r.status !== 'auto_confirmed'" size="mini" plain type="success" @click="markDone(r)">标已处理</van-button>
                <van-button size="mini" plain type="danger" @click="delAiItem(r)">删</van-button>
              </div>
            </div>
          </div>
        </template>

        <template v-else-if="aiSub === 'auto'">
          <div class="card">
            <div class="chip-row" style="margin-bottom:8px;">
              <button type="button" class="chip-btn" :class="{ active: revStatus === 'auto_confirmed' }" @click="revStatus = 'auto_confirmed'; loadReviews()">自动入库</button>
              <button type="button" class="chip-btn" :class="{ active: revStatus === 'rejected' }" @click="revStatus = 'rejected'; loadReviews()">已驳回</button>
              <button type="button" class="chip-btn" :class="{ active: revStatus === 'all' }" @click="revStatus = 'all'; loadReviews()">全部留痕</button>
            </div>
            <div v-if="!reviews.length" class="empty">暂无专家团自动入库记录</div>
            <div v-for="rec in reviews" :key="rec.id" class="list-item">
              <div class="row">
                <van-tag :type="rec.status === 'auto_confirmed' ? 'success' : 'danger'" plain size="mini">
                  {{ rec.status === 'auto_confirmed' ? '自动入库' : '已驳回' }}
                </van-tag>
                <span class="bold grow ellipsis" style="margin-left:6px;">{{ rec.title }}</span>
              </div>
              <div class="item-meta">{{ rec.warehouse_name }} · {{ rec.operator }} · {{ rec.created_at }}</div>
              <div v-if="rec.input_text" class="item-meta ellipsis">原文：{{ rec.input_text }}</div>
              <div v-if="rec.reject_reason" class="item-meta" style="color:var(--m-red);">驳回原因：{{ rec.reject_reason }}</div>
              <div class="row mt8" style="justify-content:flex-end;gap:6px;">
                <van-button v-if="rec.image_url" size="mini" plain @click="previewImg(assetUrl(rec.image_url))">看原图</van-button>
                <van-button v-if="rec.status === 'auto_confirmed'" size="mini" plain type="danger" @click="rejectReview(rec)">驳回重判</van-button>
              </div>
            </div>
          </div>
        </template>

        <template v-else>
          <div class="card">
            <div class="card-title">AI 记忆（别名与装箱换算规则）</div>
            <div class="row" style="gap:6px;margin-bottom:8px;">
              <van-field v-model="newMem" class="m-input grow" placeholder="例：一件清芹就是13公斤水果西芹" />
              <van-button size="small" type="primary" @click="addMemory">记住</van-button>
            </div>
            <div v-if="!memories.length" class="empty">暂无记忆规则</div>
            <div v-for="m in memories" :key="m.id" class="list-item row">
              <div class="grow">
                <div>{{ m.text }}</div>
                <div class="muted">{{ m.kind || 'alias' }} · {{ m.source || '' }}</div>
              </div>
              <van-icon name="delete-o" color="var(--m-red)" @click="delMemory(m)" />
            </div>
          </div>
        </template>
      </template>

      <!-- 聚水潭待办（可操作） -->
      <template v-else-if="tab === 'jst'">
        <div class="card">
          <div class="card-title">
            <span class="grow">聚水潭待办（{{ jstWh || '当前仓' }}）</span>
            <van-button size="mini" plain icon="replay" @click="loadJst">刷新</van-button>
          </div>
          <div v-if="!jstTasks.length" class="empty">聚水潭暂无待办</div>
          <div v-for="t in jstTasks" :key="t.id" class="list-item">
            <div class="row">
              <van-tag type="warning" plain>{{ t.type || '待办' }}</van-tag>
              <span class="grow item-title ellipsis" style="margin-left:6px;">{{ t.reason || t.message || '需要处理' }}</span>
            </div>
            <div v-if="t.message && t.message !== t.reason" class="item-meta">{{ t.message }}</div>
            <div class="item-meta">{{ fmtTime(t.created_at) }}</div>

            <!-- 未匹配商品逐项关联 -->
            <div v-if="(t.items || []).length" class="mt8">
              <div v-for="(it, ii) in t.items" :key="ii" class="row" style="gap:6px;padding:4px 0;">
                <span class="grow ellipsis" style="font-size:12.5px;">{{ it.external_code || it.name }}</span>
                <van-button size="mini" plain type="primary" @click="pickJstProd(t, it)">
                  {{ jstMapLabel(t.id, it.external_code || it.name) || '选商品' }}
                </van-button>
              </div>
            </div>

            <!-- 验证码 / Cookie -->
            <div v-if="t.type === 'captcha'" class="row mt8" style="gap:6px;">
              <van-field v-model="jstCodeMap[t.id]" class="m-input grow" placeholder="输入验证码或新 Cookie" />
            </div>

            <div class="row mt8" style="gap:6px;justify-content:flex-end;flex-wrap:wrap;">
              <van-button size="mini" plain @click="rematchJst(t)">重匹</van-button>
              <van-button size="mini" plain @click="dismissJst(t)">忽略</van-button>
              <van-button size="mini" type="primary" @click="resolveJst(t)">提交处理</van-button>
            </div>
          </div>
        </div>
      </template>

      <!-- 京东 POP 待办（可操作） -->
      <template v-else>
        <div class="card">
          <div class="card-title">
            <span class="grow">京麦 POP 待办（{{ popWh || '当前仓' }}）</span>
            <van-button size="mini" plain icon="replay" @click="loadPop">刷新</van-button>
          </div>
          <div v-if="!popTasks.length" class="empty">京麦 POP 暂无待办</div>
          <div v-for="t in popTasks" :key="t.id" class="list-item">
            <div class="row">
              <van-tag type="danger" plain>{{ t.type || '待办' }}</van-tag>
              <span class="grow item-title ellipsis" style="margin-left:6px;">{{ t.reason || t.external_code || t.message || '需要处理' }}</span>
            </div>
            <div v-if="t.message && t.message !== t.reason" class="item-meta">{{ t.message }}</div>
            <div class="item-meta">{{ fmtTime(t.created_at) }}</div>
            <div class="row mt8" style="gap:6px;justify-content:flex-end;">
              <van-button v-if="t.external_code" size="mini" plain type="primary" @click="pickPopProd(t)">
                {{ popMapLabel(t.id) || '关联商品' }}
              </van-button>
              <van-button v-if="t.external_code && popMaps[t.id]" size="mini" type="success" @click="resolvePop(t)">保存并关闭</van-button>
              <van-button size="mini" plain @click="closePop(t)">忽略关闭</van-button>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- 专家团自动入库设置弹层 -->
    <van-popup v-model:show="revCfgShow" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">AI 专家团自动入库设置</div>
        <div class="muted" style="margin-bottom:8px;">多轮独立识别一致且 3 位评审专家全票无异议时自动入库；随时可一键「驳回重判」。</div>
        <van-cell-group inset>
          <van-cell title="启用自动评审入库"><template #right-icon><van-switch v-model="revCfg.enabled" size="20" /></template></van-cell>
          <van-cell title="微信群待办启用"><template #right-icon><van-switch v-model="revCfg.wechat_enabled" size="20" /></template></van-cell>
          <van-cell title="工作台AI录入启用"><template #right-icon><van-switch v-model="revCfg.ai_input_enabled" size="20" /></template></van-cell>
          <van-field v-model="revCfg.passes" type="number" label="交叉识别轮数" placeholder="默认 2 或 3" />
          <van-field v-model="revCfg.max_auto_amount" type="number" label="单笔自动上限(元)" placeholder="0=不限" />
          <van-cell title="允许 0 元单价自动"><template #right-icon><van-switch v-model="revCfg.allow_zero_price" size="20" /></template></van-cell>
          <van-cell title="同步记入管理账"><template #right-icon><van-switch v-model="revCfg.sync_to_ledger" size="20" /></template></van-cell>
        </van-cell-group>
        <div class="sheet-title" style="margin-top:12px;">评审黑名单群</div>
        <div class="muted" style="margin-bottom:6px;">一行一个群名或关键词；命中的群不自动评审、不自动入库，仍生成待处理待办由人工审核。</div>
        <van-field v-model="revCfg.blacklist_text" type="textarea" rows="3" autosize placeholder="例如：云南好物清芹采购" />
        <div class="sheet-foot">
          <van-button block plain @click="revCfgShow = false">取消</van-button>
          <van-button block type="primary" :loading="revCfgSaving" @click="saveReviewCfg">保存设置</van-button>
        </div>
      </div>
    </van-popup>

    <ProductPicker v-model:show="pickerShow" title="选择关联系统商品" :products="products" @pick="onProdPicked" />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { showToast, showConfirmDialog, showImagePreview } from 'vant'
import api, { assetUrl } from '../api'
import ProductPicker from '../components/ProductPicker.vue'
import EvaSysTab from '../components/eva/EvaSysTab.vue'
import EvaWxTab from '../components/eva/EvaWxTab.vue'
import { num } from '../utils/format'

const router = useRouter()
function goBack() {
  if (window.history.length > 1) router.back()
  else router.replace('/home')
}

const tabs = [
  { key: 'all', label: '全部' },
  { key: 'sys', label: '系统' },
  { key: 'wx', label: '微信群' },
  { key: 'ai', label: 'AI识别' },
  { key: 'jst', label: '聚水潭' },
  { key: 'pop', label: 'POP' },
]
const tab = ref('all')
const aiSub = ref('queue')
const whKey = ref('')
const products = ref([])

const sysCount = ref(0)
const wxCount = ref(0)
const autoRevCount = ref(0)
const aiRows = ref([])
const reviews = ref([])
const revStatus = ref('auto_confirmed')
const memories = ref([])
const newMem = ref('')

const jstTasks = ref([])
const jstWh = ref('')
const jstMaps = reactive({})
const jstCodeMap = reactive({})
const popTasks = ref([])
const popWh = ref('')
const popMaps = reactive({})

const pickerShow = ref(false)
let pickCtx = null

const revCfgShow = ref(false)
const revCfgSaving = ref(false)
const revCfg = reactive({
  enabled: false, wechat_enabled: true, ai_input_enabled: true,
  passes: 2, max_auto_amount: 0, allow_zero_price: false, sync_to_ledger: true,
  blacklist_text: '',
})

const aiQKey = () => (whKey.value ? `wsfc_ai_queue:${whKey.value}` : 'wsfc_ai_queue')
const aiPending = computed(() => aiRows.value.filter((r) => r.status !== 'submitted' && r.status !== 'auto_confirmed'))

function badgeOf(k) {
  if (k === 'sys') return sysCount.value
  if (k === 'wx') return wxCount.value
  if (k === 'ai') return aiPending.value.length + autoRevCount.value
  if (k === 'jst') return jstTasks.value.length
  if (k === 'pop') return popTasks.value.length
  return sysCount.value + wxCount.value + aiPending.value.length + jstTasks.value.length + popTasks.value.length
}

function loadAi() {
  try {
    const raw = localStorage.getItem(aiQKey()) || localStorage.getItem('wsfc_ai_queue') || '[]'
    const v = JSON.parse(raw)
    aiRows.value = (Array.isArray(v) ? v : []).slice().reverse()
  } catch (e) { aiRows.value = [] }
}
function saveAiAll(all) {
  try { localStorage.setItem(aiQKey(), JSON.stringify(all.slice(-100))) } catch (e) {}
}
function markDone(r) {
  const all = aiRows.value.slice().reverse()
  const it = all.find((x) => x.id === r.id)
  if (it) { it.status = 'submitted'; it.submitted_at = new Date().toISOString(); saveAiAll(all) }
  showToast('已标记完成')
  loadAi()
}
function delAiItem(r) {
  const all = aiRows.value.slice().reverse().filter((x) => x.id !== r.id)
  saveAiAll(all)
  loadAi()
}
function clearAiQueue() { saveAiAll([]); loadAi() }

async function loadReviews() {
  try {
    const r = await api(`/api/ai/reviews?status=${revStatus.value}&limit=60`)
    reviews.value = r.records || []
    autoRevCount.value = r.auto_confirmed_count || 0
  } catch (e) {}
}
async function rejectReview(rec) {
  try { await showConfirmDialog({ title: '驳回重判', message: `确认撤回「${rec.title}」的自动入库单？` }) } catch (e) { return }
  try {
    await api(`/api/ai/reviews/${rec.id}/reject`, 'POST', { reason: '移动端驳回重判' })
    showToast('已撤回入库单并留痕')
    loadReviews()
  } catch (e) { showToast('驳回失败：' + e.message) }
}
function previewImg(src) { showImagePreview({ images: [src] }) }

async function loadMemories() {
  try { memories.value = await api('/api/ai/memories') } catch (e) {}
}
async function addMemory() {
  const t = newMem.value.trim()
  if (t.length < 2) { showToast('请输入规则内容'); return }
  try {
    await api('/api/ai/memories', 'POST', { text: t })
    newMem.value = ''
    showToast('已记住')
    loadMemories()
  } catch (e) { showToast(e.message) }
}
async function delMemory(m) {
  try {
    await api(`/api/ai/memories/${m.id}`, 'DELETE')
    loadMemories()
  } catch (e) { showToast(e.message) }
}

async function openReviewCfg() {
  revCfgShow.value = true
  try {
    const c = await api('/api/ai/auto-review-config')
    Object.assign(revCfg, {
      enabled: !!c.enabled,
      wechat_enabled: c.wechat_enabled !== false,
      ai_input_enabled: c.ai_input_enabled !== false,
      passes: c.passes || 2,
      max_auto_amount: num(c.max_auto_amount),
      allow_zero_price: !!c.allow_zero_price,
      sync_to_ledger: c.sync_to_ledger !== false,
      blacklist_text: (c.blacklist_groups || []).join('\n'),
    })
  } catch (e) { showToast(e.message) }
}
async function saveReviewCfg() {
  revCfgSaving.value = true
  try {
    await api('/api/ai/auto-review-config', 'POST', {
      enabled: !!revCfg.enabled,
      wechat_enabled: !!revCfg.wechat_enabled,
      ai_input_enabled: !!revCfg.ai_input_enabled,
      passes: num(revCfg.passes) || 2,
      max_auto_amount: num(revCfg.max_auto_amount),
      allow_zero_price: !!revCfg.allow_zero_price,
      sync_to_ledger: !!revCfg.sync_to_ledger,
      blacklist_groups: String(revCfg.blacklist_text || '').split(/[\n,，、;；]+/).map((s) => s.trim()).filter(Boolean),
    })
    showToast('专家团设置已保存')
    revCfgShow.value = false
  } catch (e) { showToast(e.message) }
  revCfgSaving.value = false
}

async function ensureProducts() {
  if (products.value.length) return
  try { products.value = await api('/api/products') } catch (e) {}
}
async function loadJst() {
  try {
    const d = await api('/api/jst-auto/pending')
    jstTasks.value = d.tasks || []
    jstWh.value = d.warehouse_name || ''
  } catch (e) {}
}
function pickJstProd(t, it) {
  pickCtx = { kind: 'jst', taskId: t.id, code: it.external_code || it.name }
  ensureProducts().then(() => { pickerShow.value = true })
}
function jstMapLabel(tid, code) {
  const m = (jstMaps[tid] || {})[code]
  return m ? m.name : ''
}
async function resolveJst(t) {
  const mObj = jstMaps[t.id] || {}
  const mappings = Object.entries(mObj).map(([external_code, p]) => ({ external_code, product_id: p.id }))
  const body = { mappings }
  const code = (jstCodeMap[t.id] || '').trim()
  if (code) {
    if (code.length > 20) body.cookie = code
    else body.verify_code = code
  }
  try {
    await api(`/api/jst-auto/pending/${t.id}/resolve`, 'POST', body)
    showToast('已提交处理')
    loadJst()
  } catch (e) { showToast(e.message) }
}
async function rematchJst(t) {
  try {
    await api(`/api/jst-auto/pending/${t.id}/rematch`, 'POST', { dry_run: false })
    showToast('已执行重匹')
    loadJst()
  } catch (e) { showToast(e.message) }
}
async function dismissJst(t) {
  try {
    await api(`/api/jst-auto/pending/${t.id}/dismiss`, 'POST', {})
    showToast('已忽略')
    loadJst()
  } catch (e) { showToast(e.message) }
}

async function loadPop() {
  try {
    const d = await api('/api/pop-auto/settings')
    popTasks.value = d.pending || []
    popWh.value = d.warehouse_name || ''
  } catch (e) {}
}
function pickPopProd(t) {
  pickCtx = { kind: 'pop', taskId: t.id, code: t.external_code }
  ensureProducts().then(() => { pickerShow.value = true })
}
function popMapLabel(tid) {
  return popMaps[tid] ? popMaps[tid].name : ''
}
async function resolvePop(t) {
  const p = popMaps[t.id]
  if (!p) return
  try {
    await api('/api/pop-auto/pending/resolve', 'POST', {
      mappings: [{ external_code: t.external_code, product_id: p.id }],
      close_id: t.id,
    })
    showToast('已关联并关闭')
    loadPop()
  } catch (e) { showToast(e.message) }
}
async function closePop(t) {
  try {
    await api('/api/pop-auto/pending/close', 'POST', { id: t.id, status: 'ignored' })
    showToast('已关闭')
    loadPop()
  } catch (e) { showToast(e.message) }
}

function onProdPicked(p) {
  if (!pickCtx) return
  if (pickCtx.kind === 'jst') {
    if (!jstMaps[pickCtx.taskId]) jstMaps[pickCtx.taskId] = {}
    jstMaps[pickCtx.taskId][pickCtx.code] = p
  } else if (pickCtx.kind === 'pop') {
    popMaps[pickCtx.taskId] = p
  }
  pickCtx = null
}

function typeLabel(t) {
  return {
    inbound: '入库', outbound: '出库', stocktake: '盘点',
    expense: '其他收支', recovery: '货款回收', discount: '优惠折让',
    pay_settle: '账单核销', multi: '混合业务',
  }[t] || t || '识别'
}
function fmtTime(v) {
  if (!v) return '—'
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return String(v)
  return `${d.getMonth() + 1}-${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

onMounted(async () => {
  try {
    const me = await api('/api/auth/me')
    whKey.value = (me && me.warehouse && me.warehouse.key) || ''
  } catch (e) {}
  loadAi()
  loadReviews()
  loadJst()
  loadPop()
  api('/api/todos?status=pending').then((r) => { sysCount.value = r.pending_count || 0 }).catch(() => {})
  api('/api/wechat/todos?status=pending').then((r) => { wxCount.value = r.pending_count || 0 }).catch(() => {})
})
</script>

<style scoped>
.sub-page { min-height: 100vh; background: var(--m-bg); }
.tab-cnt {
  display: inline-block; margin-left: 3px;
  padding: 0 4px; border-radius: 999px;
  background: var(--m-red); color: #fff; font-size: 10px; line-height: 14px;
}
</style>
