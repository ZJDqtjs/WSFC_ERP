<template>
  <div class="sub-page">
    <van-nav-bar
      title="入仓批次明细"
      left-arrow
      fixed
      placeholder
      @click-left="goBack"
    />
    <div style="padding:10px 12px 24px;">
      <div class="card">
        <div class="row">
          <div class="grow">
            <div class="bold" style="font-size:15px;">批次 {{ groupKey }}</div>
            <div class="muted">{{ rows.length }} 条 · {{ fmtNum(sum.qty) }} 袋</div>
          </div>
          <van-button v-if="rows.length" size="mini" plain type="danger" @click="delGroup">整批删除</van-button>
        </div>
      </div>

      <div class="stat-grid cols2" style="margin-bottom:10px;">
        <div class="stat accent"><div class="label">入仓收入</div><div class="value">{{ fmtMoney(sum.amount) }}</div></div>
        <div class="stat" :class="sum.profit >= 0 ? 'success' : 'danger'"><div class="label">毛利</div><div class="value">{{ fmtMoney(sum.profit) }}</div></div>
        <div class="stat"><div class="label">商品成本</div><div class="value">{{ fmtMoney(sum.cogs) }}</div></div>
        <div class="stat warn"><div class="label">运费 + 包材 + 固定</div><div class="value">{{ fmtMoney(sum.extra) }}</div></div>
      </div>

      <div class="card">
        <div v-if="!rows.length" class="empty">未找到批次记录</div>
        <div v-for="r in rows" :key="r.id" class="list-item">
          <div class="row">
            <span class="bold grow ellipsis">{{ r.product_name }}</span>
            <span class="mono bold" :class="num(r.profit) >= 0 ? 'down' : 'up'">{{ fmtMoney(r.profit) }}</span>
          </div>
          <div class="item-meta">
            {{ r.date }} · {{ r.code }} · {{ fmtNum(r.quantity) }} 袋 · 收入 {{ fmtMoney(r.amount) }} · 成本 {{ fmtMoney(r.cogs) }}
          </div>
          <div v-if="r.purchase_no || r.center" class="item-meta">{{ r.purchase_no }} {{ r.center }}</div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { showToast, showConfirmDialog } from 'vant'
import api from '../api'
import { fmtMoney, fmtNum, num } from '../utils/format'

const route = useRoute()
const router = useRouter()
const groupKey = computed(() => decodeURIComponent(String(route.params.key || '')))
const rows = ref([])

const sum = computed(() => rows.value.reduce((a, r) => ({
  qty: a.qty + num(r.quantity),
  amount: a.amount + num(r.amount),
  cogs: a.cogs + num(r.cogs),
  profit: a.profit + num(r.profit),
  extra: a.extra + num(r.freight_total) + num(r.pack_cost) + num(r.fixed_total),
}), { qty: 0, amount: 0, cogs: 0, profit: 0, extra: 0 }))

function goBack() {
  if (history.length > 1) router.back()
  else router.replace('/warehouse-in')
}

async function load() {
  try {
    const res = await api('/api/warehouse-in')
    const all = res.items || []
    rows.value = all.filter((r) => r.import_group === groupKey.value || String(r.id) === groupKey.value)
  } catch (err) { showToast(err.message) }
}

async function delGroup() {
  try {
    await showConfirmDialog({ title: '整批删除', message: `确认删除该批次全部 ${rows.value.length} 条入仓记录？` })
  } catch (e) { return }
  try {
    await api('/api/warehouse-in/batch-delete', 'POST', { ids: rows.value.map((r) => r.id) })
    showToast('已整批删除')
    goBack()
  } catch (err) { showToast(err.message) }
}

onMounted(load)
</script>
