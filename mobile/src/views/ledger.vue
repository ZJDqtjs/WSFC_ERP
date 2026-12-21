<template>
  <div class="sub-page">
    <van-nav-bar
      title="管理账中心"
      left-arrow
      fixed
      placeholder
      @click-left="goBack"
    />

    <div class="ledger-wrap">
      <div class="seg">
        <button v-for="t in tabs" :key="t.key" type="button" class="seg-item" :class="{ active: tab === t.key }" @click="tab = t.key">
          {{ t.label }}
        </button>
      </div>

      <LedgerAiTab v-if="tab === 'ai'" :natures="natures" :scopes="scopes" :products="products" @saved="onAiSaved" />
      <LedgerProfitTab v-else-if="tab === 'profit'" ref="profitRef" :scopes="scopes" />
      <LedgerEntriesTab v-else-if="tab === 'entries'" ref="entriesRef" :natures="natures" :scopes="scopes" :products="products" />
      <LedgerReconcileTab v-else-if="tab === 'reconcile'" ref="reconcileRef" />
      <LedgerAdsTab v-else-if="tab === 'ads'" ref="adsRef" :scopes="scopes" />
      <LedgerOtherExpTab v-else-if="tab === 'otherexp'" @goto-entries="tab = 'entries'" />
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import api from '../api'
import LedgerAiTab from '../components/ledger/LedgerAiTab.vue'
import LedgerProfitTab from '../components/ledger/LedgerProfitTab.vue'
import LedgerEntriesTab from '../components/ledger/LedgerEntriesTab.vue'
import LedgerReconcileTab from '../components/ledger/LedgerReconcileTab.vue'
import LedgerAdsTab from '../components/ledger/LedgerAdsTab.vue'
import LedgerOtherExpTab from '../components/ledger/LedgerOtherExpTab.vue'

const route = useRoute()
const router = useRouter()

const tabs = [
  { key: 'ai', label: 'AI随手记' },
  { key: 'profit', label: '利润表' },
  { key: 'entries', label: '台账流水' },
  { key: 'reconcile', label: '快递回冲' },
  { key: 'ads', label: '广告日表' },
  { key: 'otherexp', label: '其他收支' },
]

const validTab = (k) => (tabs.some((t) => t.key === k) ? k : 'profit')
const tab = ref(validTab(route.query.tab))
const natures = ref([])
const scopes = ref([])
const products = ref([])

const profitRef = ref(null)
const entriesRef = ref(null)
const reconcileRef = ref(null)
const adsRef = ref(null)

watch(() => route.query.tab, (v) => {
  if (v) tab.value = validTab(v)
})

function goBack() {
  if (history.length > 1) router.back()
  else router.replace('/home')
}

function onAiSaved() {
  tab.value = 'entries'
}

async function loadMeta() {
  try {
    const [meta, prodRes] = await Promise.all([
      api('/api/ledger/meta'),
      api('/api/ledger/products'),
    ])
    natures.value = meta.natures || []
    scopes.value = meta.scopes || [{ key: 'hq', name: '公司总部', scope_type: 'hq' }]
    products.value = prodRes.items || []
  } catch (e) {}
}

onMounted(loadMeta)
</script>

<style scoped>
.ledger-wrap { padding: 10px 12px 24px; }
</style>
