<template>
  <div>
    <div class="card">
      <div class="row" style="gap:6px;">
        <van-button size="mini" plain icon="arrow-left" @click="month = shiftMonth(month, -1); load()" />
        <span class="bold grow" style="text-align:center;">{{ month }}</span>
        <van-button size="mini" plain icon="arrow" @click="month = shiftMonth(month, 1); load()" />
        <van-button size="mini" type="primary" plain :loading="syncing" @click="syncJdfenxi">同步 jdfenxi</van-button>
      </div>
    </div>

    <!-- 4 KPI -->
    <div class="stat-grid cols2" style="margin-bottom:10px;">
      <div class="stat danger">
        <div class="label">总广告消耗</div>
        <div class="value">{{ fmtMoney(summary.total) }}</div>
      </div>
      <div class="stat accent">
        <div class="label">京准通 JZT</div>
        <div class="value">{{ fmtMoney(byCh.jzt) }}</div>
      </div>
      <div class="stat warn">
        <div class="label">团长/CPS</div>
        <div class="value">{{ fmtMoney(byCh.cps) }}</div>
      </div>
      <div class="stat">
        <div class="label">线下 / 其他</div>
        <div class="value">{{ fmtMoney(num(byCh.offline) + num(byCh.other)) }}</div>
      </div>
    </div>

    <!-- 店铺花费排行 -->
    <div v-if="(summary.by_account || []).length" class="card">
      <div class="card-title">按店铺消耗</div>
      <div v-for="a in summary.by_account" :key="a.account_key" style="margin-bottom:8px;">
        <div class="row" style="font-size:12.5px;">
          <span class="bold grow ellipsis">{{ a.label || a.account_key }}</span>
          <van-tag plain size="mini">{{ a.warehouse_name || a.warehouse_key }}</van-tag>
          <span class="mono bold">{{ fmtMoney(a.total) }}</span>
        </div>
        <div class="item-meta">JZT {{ fmtMoney(a.jzt) }} · CPS {{ fmtMoney(a.cps) }} · 线下 {{ fmtMoney(a.offline) }}</div>
      </div>
    </div>

    <!-- 手工记一笔线下广告 -->
    <div class="card">
      <div class="card-title">手工补录线下广告</div>
      <div class="row" style="gap:6px;">
        <van-field v-model="addForm.date" type="date" class="m-date" />
        <van-field v-model="addForm.spend" type="number" class="m-input grow" placeholder="金额(元)" />
        <van-button size="small" type="primary" :loading="adding" @click="addSpend">记账</van-button>
      </div>
      <div class="row mt8" style="gap:6px;">
        <van-field v-model="addForm.account_label" class="m-input" style="width:42%;" placeholder="渠道/店铺名" />
        <van-field v-model="addForm.remark" class="m-input grow" placeholder="备注" />
      </div>
    </div>

    <!-- 账号→分仓映射 -->
    <details class="m-fold" style="margin-bottom:10px;">
      <summary>店铺账号 → 分仓归属映射（{{ accounts.length }}）</summary>
      <div v-for="acc in accounts" :key="acc.id" class="list-item row">
        <div class="grow">
          <div class="bold">{{ acc.label || acc.account_key }}</div>
          <div class="muted">{{ acc.account_key }} · {{ acc.platform }}</div>
        </div>
        <van-button size="mini" plain @click="openWhPick(acc)">{{ acc.warehouse_name || acc.warehouse_key }}</van-button>
      </div>
      <div v-if="!accounts.length" class="empty">暂无已配置账号（同步 jdfenxi 后自动生成）</div>
    </details>

    <!-- 明细列表 -->
    <div class="card">
      <div class="card-title">花费明细（{{ items.length }}）</div>
      <div v-if="!items.length" class="empty">本月暂无广告花费记录</div>
      <div v-for="it in items.slice(0, 120)" :key="it.id" class="list-item row">
        <div class="grow" style="min-width:0;">
          <div class="row" style="gap:4px;">
            <van-tag plain size="mini">{{ it.channel_label || it.channel }}</van-tag>
            <span class="bold ellipsis">{{ it.account_label || it.account_key }}</span>
          </div>
          <div class="item-meta">{{ it.date }} · {{ it.warehouse_name }}<template v-if="it.remark"> · {{ it.remark }}</template></div>
        </div>
        <span class="mono bold up">{{ fmtMoney(it.spend) }}</span>
        <van-icon v-if="it.source === 'manual' || it.source === 'ai'" name="delete-o" color="var(--m-red)" @click="delSpend(it)" />
      </div>
    </div>

    <van-popup v-model:show="showWhPick" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">选择归属分仓</div>
        <div v-for="s in scopes" :key="s.key" class="picker-item" @click="saveAccountWh(s)">
          <span class="grow">{{ s.name }}</span>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { showToast, showConfirmDialog } from 'vant'
import api from '../../api'
import { fmtMoney, num, curMonthStr, shiftMonth, todayStr } from '../../utils/format'

const props = defineProps({
  scopes: { type: Array, default: () => [] },
})

const month = ref(curMonthStr())
const syncing = ref(false)
const adding = ref(false)
const accounts = ref([])
const items = ref([])
const summary = ref({})
const showWhPick = ref(false)
const pickAcc = ref(null)

const addForm = ref({
  date: todayStr(),
  spend: '',
  account_label: '线下投放',
  remark: '',
})

const byCh = computed(() => (summary.value && summary.value.by_channel) || {})

async function load() {
  try {
    const [a, s] = await Promise.all([
      api('/api/ads/accounts'),
      api(`/api/ads/spends?month=${month.value}&limit=500`),
    ])
    accounts.value = a.items || []
    items.value = s.items || []
    summary.value = s.summary || {}
  } catch (err) {
    showToast('加载失败：' + err.message)
  }
}

async function syncJdfenxi() {
  syncing.value = true
  try {
    const start = `${month.value}-01`
    const [y, m] = month.value.split('-').map(Number)
    const lastDay = new Date(y, m, 0).getDate()
    const end = `${month.value}-${String(lastDay).padStart(2, '0')}`
    const res = await api('/api/ads/sync-jdfenxi', 'POST', { date_from: start, date_to: end })
    showToast(`已同步 JZT ${res.synced_jzt_days || 0}天 / CPS ${res.synced_cps_days || 0}天`)
    load()
  } catch (err) {
    showToast('同步失败：' + err.message)
  }
  syncing.value = false
}

async function addSpend() {
  if (num(addForm.value.spend) <= 0) { showToast('请填写金额'); return }
  adding.value = true
  try {
    await api('/api/ads/spends', 'POST', {
      date: addForm.value.date || todayStr(),
      account_key: 'offline',
      account_label: addForm.value.account_label.trim() || '线下投放',
      platform: 'offline',
      channel: 'offline',
      warehouse_key: 'hq',
      spend: num(addForm.value.spend),
      remark: addForm.value.remark.trim(),
    })
    showToast('已记账')
    addForm.value.spend = ''
    addForm.value.remark = ''
    load()
  } catch (err) { showToast(err.message) }
  adding.value = false
}

async function delSpend(it) {
  try { await showConfirmDialog({ title: '删除记录', message: '确认删除这条广告花费？' }) } catch (e) { return }
  try {
    await api(`/api/ads/spends/${it.id}`, 'DELETE')
    showToast('已删除')
    load()
  } catch (err) { showToast(err.message) }
}

function openWhPick(acc) { pickAcc.value = acc; showWhPick.value = true }
async function saveAccountWh(s) {
  if (!pickAcc.value) return
  try {
    await api('/api/ads/accounts', 'POST', {
      account_key: pickAcc.value.account_key,
      label: pickAcc.value.label || '',
      platform: pickAcc.value.platform || 'jd',
      warehouse_key: s.key,
      is_active: true,
    })
    showToast(`已映射至 ${s.name}`)
    showWhPick.value = false
    load()
  } catch (err) { showToast(err.message) }
}

defineExpose({ load })
onMounted(load)
</script>
