<template>
  <div>
    <div class="alert warn" style="margin:0 0 10px;">
      <b>只读归档视图</b>：日常收支已统一归口到「管理账中心」。此处仅展示当前分仓的历史与镜像记录，如需新增或修改请切换到「AI 随手记」或「台账流水」。
    </div>

    <div class="seg">
      <button type="button" class="seg-item" :class="{ active: kind === 'expense' }" @click="kind = 'expense'; load()">日常开支</button>
      <button type="button" class="seg-item" :class="{ active: kind === 'income' }" @click="kind = 'income'; load()">其他收入</button>
      <button type="button" class="seg-item" :class="{ active: kind === 'product_fee' }" @click="kind = 'product_fee'; load()">商品运卸费</button>
    </div>

    <div class="stat-grid cols2" style="margin-bottom:10px;">
      <template v-if="kind === 'product_fee'">
        <div class="stat accent">
          <div class="label">运卸费（已入成本）</div>
          <div class="value">{{ fmtMoney(stats.product_fee_total) }}</div>
          <div class="sub">{{ stats.product_fee_count || 0 }} 笔</div>
        </div>
        <div class="stat warn">
          <div class="label">待摊运费</div>
          <div class="value">{{ fmtMoney(stats.pending_fee_total) }}</div>
          <div class="sub">历史计费 {{ fmtMoney(stats.legacy_fee_total) }}</div>
        </div>
      </template>
      <template v-else>
        <div class="stat" :class="kind === 'income' ? 'success' : 'danger'">
          <div class="label">{{ kind === 'income' ? '本月收入' : '本月开支' }}</div>
          <div class="value">{{ fmtMoney(stats.month_total) }}</div>
        </div>
        <div class="stat">
          <div class="label">{{ kind === 'income' ? '累计收入' : '累计开支' }}</div>
          <div class="value">{{ fmtMoney(stats.range_total) }}</div>
          <div class="sub">{{ stats.range_count || 0 }} 笔</div>
        </div>
      </template>
    </div>

    <div class="card">
      <div v-if="!shownItems.length" class="empty">暂无记录</div>
      <div v-for="it in shownItems" :key="it.id" class="list-item">
        <div class="row">
          <span class="bold grow ellipsis">{{ it.category || it.product_name || '—' }}</span>
          <span class="mono bold" :class="kind === 'income' ? 'down' : 'up'">{{ fmtMoney(Math.abs(num(it.amount))) }}</span>
        </div>
        <div class="item-meta row" style="flex-wrap:wrap;gap:4px;">
          <span>{{ it.date }}</span>
          <van-tag v-if="it.ref_type === 'ledger_sync'" size="mini" type="primary" plain @click.stop="emit('goto-entries')">
            来自管理账同步 · 去台账看 →
          </van-tag>
          <van-tag v-else-if="it.ref_type === 'inbound_fee'" size="mini" type="success" plain>已并入批次成本</van-tag>
          <van-tag v-else-if="it.ref_type === 'inbound_fee_pending'" size="mini" type="warning" plain>待摊运费</van-tag>
          <van-tag v-else-if="it.ref_type === 'inbound_fee_exp'" size="mini" plain>历史期间运费</van-tag>
          <van-tag v-else-if="it.ref_type" size="mini" plain>随单据自动维护</van-tag>
          <van-tag v-else size="mini" plain>只读留档</van-tag>
          <span v-if="num(it.fee) > 0">含手续费 {{ fmtMoney(it.fee) }}</span>
          <span v-if="it.pay_status === 'unpaid'" style="color:var(--m-amber);">待付</span>
        </div>
        <div v-if="it.remark || it.product_name || it.ref_code || it.fee_for_code" class="item-meta ellipsis">
          <template v-if="it.product_name">{{ it.product_name }} · </template>
          <template v-if="it.ref_code">{{ it.ref_code }} · </template>
          <template v-if="it.fee_for_code">并入 {{ it.fee_for_code }} · </template>
          {{ it.remark }}
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { showToast } from 'vant'
import api from '../../api'
import { fmtMoney, num } from '../../utils/format'

const FEE_TYPES = new Set(['inbound_fee', 'inbound_fee_pending', 'inbound_fee_exp'])
const emit = defineEmits(['goto-entries'])
const kind = ref('expense')
const items = ref([])
const stats = ref({})

const shownItems = computed(() => {
  if (kind.value === 'product_fee') return items.value.filter((x) => FEE_TYPES.has(x.ref_type))
  if (kind.value === 'expense') return items.value.filter((x) => !FEE_TYPES.has(x.ref_type))
  return items.value
})

async function load() {
  const apiKind = kind.value === 'income' ? 'income' : 'expense'
  try {
    const [listRes, stRes] = await Promise.all([
      api(`/api/other-expenses?kind=${apiKind}`),
      api(`/api/other-expenses/stats?kind=${apiKind}`),
    ])
    items.value = Array.isArray(listRes) ? listRes : (listRes.items || [])
    stats.value = stRes || {}
  } catch (err) {
    showToast('加载失败：' + err.message)
  }
}

defineExpose({ load })
onMounted(load)
</script>
