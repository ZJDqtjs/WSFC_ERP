<template>
  <div class="sub-page">
    <van-nav-bar title="待办中心" left-arrow fixed placeholder @click-left="goBack" />

    <div style="padding:12px;">
      <div class="stat-grid cols3" style="margin-bottom:10px;">
        <div class="stat accent">
          <div class="label">AI 识别</div>
          <div class="value">{{ aiPending.length }}</div>
          <div class="sub">本机待处理</div>
        </div>
        <div class="stat warn">
          <div class="label">聚水潭</div>
          <div class="value">{{ jstTasks.length }}</div>
          <div class="sub">需补关联 / 验证码</div>
        </div>
        <div class="stat danger">
          <div class="label">京麦 POP</div>
          <div class="value">{{ popTasks.length }}</div>
          <div class="sub">未关联 / 多仓命中</div>
        </div>
      </div>

      <div class="seg" style="margin-bottom:10px;">
        <div class="seg-item" :class="{ active: tab === 'ai' }" @click="tab = 'ai'">AI 识别</div>
        <div class="seg-item" :class="{ active: tab === 'jst' }" @click="tab = 'jst'">聚水潭</div>
        <div class="seg-item" :class="{ active: tab === 'pop' }" @click="tab = 'pop'">京东 POP</div>
      </div>

      <!-- AI 识别队列（本机） -->
      <template v-if="tab === 'ai'">
        <div class="card">
          <div class="card-title">
            <span class="grow">AI 识别结果队列</span>
            <van-button size="mini" plain icon="replay" @click="loadAi">刷新</van-button>
          </div>
          <div class="muted" style="margin-bottom:8px;">
            工作台「AI 智能录入」识别出的结果会留在这里；已提交的会标为绿色。队列只存在这台设备上。
          </div>
          <div v-if="!aiRows.length" class="empty">暂无识别记录</div>
          <div v-for="r in aiRows" :key="r.id" class="list-item">
            <div class="row">
              <van-tag :type="r.type === 'outbound' ? 'warning' : (r.type === 'stocktake' ? 'danger' : 'primary')" plain>
                {{ typeLabel(r.type) }}
              </van-tag>
              <span class="grow item-title ellipsis" style="margin-left:6px;">{{ r.summary || '（无明细）' }}</span>
              <van-tag v-if="r.status === 'submitted'" type="success" plain>已提交</van-tag>
              <van-tag v-else type="warning" plain>待处理</van-tag>
            </div>
            <div class="item-meta">{{ fmtTime(r.at) }} · {{ r.count || 0 }} 行 · {{ r.date || '—' }}</div>
            <div v-if="r.status !== 'submitted'" class="row" style="margin-top:6px;justify-content:flex-end;gap:8px;">
              <van-button size="mini" plain @click="goAi">去工作台处理</van-button>
              <van-button size="mini" plain type="success" @click="markDone(r)">标记已处理</van-button>
            </div>
          </div>
        </div>
      </template>

      <!-- 聚水潭待办 -->
      <template v-else-if="tab === 'jst'">
        <div class="card">
          <div class="card-title">
            <span class="grow">聚水潭自动出库待办</span>
            <van-button size="mini" plain icon="replay" @click="loadJst">刷新</van-button>
          </div>
          <div class="muted" style="margin-bottom:8px;">分仓：{{ jstWh || '—' }} · 商品资料待补全 / 需要验证码 / 导出失败</div>
          <div v-if="!jstTasks.length" class="empty">聚水潭暂无待办</div>
          <div v-for="(t, i) in jstTasks" :key="t.id || i" class="list-item">
            <div class="row">
              <van-tag type="warning" plain>{{ t.type || '待办' }}</van-tag>
              <span class="grow item-title ellipsis" style="margin-left:6px;">{{ t.reason || t.message || '需要处理' }}</span>
            </div>
            <div v-if="t.message && t.message !== t.reason" class="item-meta">{{ t.message }}</div>
            <div class="item-meta">{{ fmtTime(t.created_at) }}</div>
            <div class="row" style="margin-top:6px;justify-content:flex-end;">
              <van-button size="mini" plain type="primary" @click="$router.push('/settings')">去设置处理</van-button>
            </div>
          </div>
        </div>
      </template>

      <!-- 京东 POP 待办 -->
      <template v-else>
        <div class="card">
          <div class="card-title">
            <span class="grow">京麦 POP 待办</span>
            <van-button size="mini" plain icon="replay" @click="loadPop">刷新</van-button>
          </div>
          <div class="muted" style="margin-bottom:8px;">分仓：{{ popWh || '—' }} · 未关联商品 / 多仓命中 / 需人工确认</div>
          <div v-if="!popTasks.length" class="empty">京麦 POP 暂无待办</div>
          <div v-for="(t, i) in popTasks" :key="t.id || i" class="list-item">
            <div class="row">
              <van-tag type="danger" plain>{{ t.type || '待办' }}</van-tag>
              <span class="grow item-title ellipsis" style="margin-left:6px;">{{ t.reason || t.message || '需要处理' }}</span>
            </div>
            <div v-if="t.message && t.message !== t.reason" class="item-meta">{{ t.message }}</div>
            <div class="item-meta">{{ fmtTime(t.created_at) }}</div>
            <div class="row" style="margin-top:6px;justify-content:flex-end;">
              <van-button size="mini" plain type="primary" @click="$router.push('/settings')">去设置处理</van-button>
            </div>
          </div>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { showToast } from 'vant'
import api from '../api'

const router = useRouter()
function goBack() {
  if (window.history.length > 1) router.back()
  else router.replace('/home')
}

const tab = ref('ai')
const AI_Q_KEY = 'wsfc_ai_queue'
const aiRows = ref([])
const jstTasks = ref([])
const popTasks = ref([])
const jstWh = ref('')
const popWh = ref('')

const aiPending = computed(() => aiRows.value.filter((r) => r.status !== 'submitted'))

function loadAi() {
  try {
    const v = JSON.parse(localStorage.getItem(AI_Q_KEY) || '[]')
    aiRows.value = (Array.isArray(v) ? v : []).slice().reverse()
  } catch (e) { aiRows.value = [] }
}
function markDone(r) {
  const all = aiRows.value.slice().reverse()
  const it = all.find((x) => x.id === r.id)
  if (it) {
    it.status = 'submitted'
    it.submitted_at = new Date().toISOString()
    try { localStorage.setItem(AI_Q_KEY, JSON.stringify(all.slice(-100))) } catch (e) {}
  }
  showToast('已标记处理完成')
  loadAi()
}
function goAi() { router.push('/home') }

async function loadJst() {
  try {
    const d = await api('/api/jst-auto/pending')
    jstTasks.value = d.tasks || []
    jstWh.value = d.warehouse_name || ''
  } catch (e) { showToast('加载聚水潭待办失败：' + e.message) }
}
async function loadPop() {
  try {
    const d = await api('/api/pop-auto/settings')
    popTasks.value = d.pending || []
    popWh.value = d.warehouse_name || ''
  } catch (e) { showToast('加载京麦待办失败：' + e.message) }
}

function typeLabel(t) {
  return { inbound: '入库', outbound: '出库', stocktake: '盘点' }[t] || t || '识别'
}
function fmtTime(v) {
  if (!v) return '—'
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return String(v)
  return `${d.getMonth() + 1}-${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

onMounted(() => {
  loadAi()
  loadJst()
  loadPop()
})
</script>

<style scoped>
.sub-page { min-height: 100vh; background: var(--m-bg); }
</style>
