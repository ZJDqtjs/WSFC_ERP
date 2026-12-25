<template>
  <div>
    <div class="card">
      <div class="row" style="gap:6px;">
        <van-button size="mini" plain icon="arrow-left" @click="month = shiftMonth(month, -1); load()" />
        <span class="bold grow" style="text-align:center;">{{ month }}</span>
        <van-button size="mini" plain icon="arrow" @click="month = shiftMonth(month, 1); load()" />
        <van-button size="mini" plain @click="showScopePick = true">{{ scopeName }}</van-button>
      </div>
      <div class="row mt8" style="justify-content:space-between;">
        <div class="chip-row">
          <button type="button" class="chip-btn" :class="{ active: mode === 'decoupled' }" @click="mode = 'decoupled'; load()">财务实付口径</button>
          <button type="button" class="chip-btn" :class="{ active: mode === 'reconciled' }" @click="mode = 'reconciled'; load()">库存核算口径</button>
        </div>
        <div class="row" style="gap:4px;">
          <span class="muted">含广告</span>
          <van-switch v-model="includeAds" size="18" @change="load" />
        </div>
      </div>
    </div>

    <van-loading v-if="loading" style="text-align:center;padding:30px 0;" />

    <template v-else-if="data">
      <!-- 6 KPI -->
      <div class="stat-grid cols2" style="margin-bottom:10px;">
        <div class="stat accent">
          <div class="label">主营业务收入</div>
          <div class="value">{{ fmtMoney(fin.revenue) }}</div>
          <div class="sub">订单 {{ (op.order_count || 0) }} 单</div>
        </div>
        <div class="stat" :class="num(fin.net_profit) >= 0 ? 'success' : 'danger'">
          <div class="label">{{ mode === 'decoupled' ? '本月财务实付净利' : '本月库存核算净利' }}</div>
          <div class="value">{{ fmtMoney(mode === 'decoupled' ? fin.net_profit : data.reconciled_net_profit) }}</div>
          <div class="sub">净利率 {{ fmtPct(mode === 'decoupled' ? fin.net_margin : data.net_margin) }}</div>
        </div>
        <div class="stat warn">
          <div class="label">货款/包材/代发实付</div>
          <div class="value">{{ fmtMoney(fin.goods_purchase_total) }}</div>
          <div class="sub">次品回款 +{{ fmtMoney(fin.defect_recovery) }}</div>
        </div>
        <div class="stat">
          <div class="label">物流 + 人工实付</div>
          <div class="value">{{ fmtMoney(num(fin.logistics_actual) + num(fin.labor_actual)) }}</div>
          <div class="sub">物流 {{ fmtMoney(fin.logistics_actual) }} · 人工 {{ fmtMoney(fin.labor_actual) }}</div>
        </div>
        <div class="stat">
          <div class="label">广告实际消耗</div>
          <div class="value">{{ fmtMoney(fin.ad_spend) }}</div>
          <div class="sub">{{ (data.ads && data.ads.has_local_data) ? '本地日表' : '暂无本地数据' }}</div>
        </div>
        <div class="stat">
          <div class="label">期间费用 + 摊销</div>
          <div class="value">{{ fmtMoney(num(fin.period_expense) + num(fin.amortized_expense)) }}</div>
          <div class="sub">费用 {{ fmtMoney(fin.period_expense) }} · 摊销 {{ fmtMoney(fin.amortized_expense) }}</div>
        </div>
      </div>

      <div v-for="(w, i) in fin.warnings || []" :key="i" class="alert warn" style="margin-bottom:8px;">{{ w }}</div>
      <div v-if="fin.logistics_overlap_memo" class="alert ok" style="margin-bottom:8px;">{{ fin.logistics_overlap_memo }}</div>

      <!-- 8 步利润桥 -->
      <div class="card">
        <div class="card-title">利润桥（财务实付解耦）</div>
        <div v-for="row in bridgeRows" :key="row.label" class="list-item row" :style="row.bold ? 'font-weight:700;' : ''">
          <span class="grow">{{ row.label }}</span>
          <span class="mono" :style="row.color ? { color: row.color } : {}">{{ row.text }}</span>
        </div>
        <div class="divider" />
        <div class="muted" style="margin-bottom:4px;">月底存货人工估调（计入净利）</div>
        <div class="row" style="gap:6px;">
          <van-field v-model="adjAmt" type="number" class="m-input" style="width:110px;" placeholder="0" />
          <van-field v-model="adjRemark" class="m-input grow" placeholder="说明（如月底备货增量）" />
          <van-button size="small" type="primary" :loading="savingAdj" @click="saveAdjust">保存</van-button>
        </div>
      </div>

      <!-- 双轨对照 -->
      <div v-if="cmp" class="card">
        <div class="card-title">双轨对照（经营毛利 vs 财务实付）</div>
        <div class="list-item row"><span class="muted grow">Track A 经营参考净利</span><span class="mono">{{ fmtMoney(cmp.operating_ref_net) }}</span></div>
        <div class="list-item row"><span class="muted grow">Track B 财务实付净利</span><span class="mono bold">{{ fmtMoney(cmp.finance_net_profit) }}</span></div>
        <div class="list-item row"><span class="muted grow">两口径差异</span><span class="mono" :class="num(cmp.gap_vs_operating) >= 0 ? 'down' : 'up'">{{ fmtMoney(cmp.gap_vs_operating) }}</span></div>
        <div class="row muted" style="gap:10px;flex-wrap:wrap;margin-top:6px;">
          <span>货品差 {{ fmtMoney(cmp.goods_gap) }}</span>
          <span>物流差 {{ fmtMoney(cmp.logistics_gap) }}</span>
          <span>人工差 {{ fmtMoney(cmp.labor_gap) }}</span>
        </div>
      </div>

      <!-- 货款分类占比 -->
      <div v-if="goodsCats.length" class="card">
        <div class="card-title">货款实付分类</div>
        <div v-for="c in goodsCats" :key="c.name" style="margin-bottom:8px;">
          <div class="row" style="font-size:12.5px;">
            <span class="grow ellipsis">{{ c.name }}</span>
            <span class="mono">{{ fmtMoney(c.amount) }}</span>
          </div>
          <div class="bar-bg"><div class="bar-fill" :style="{ width: c.pct + '%' }" /></div>
        </div>
      </div>

      <!-- 期间费用分类 -->
      <div v-if="expCats.length" class="card">
        <div class="card-title">期间费用分类</div>
        <div v-for="c in expCats" :key="c.name" style="margin-bottom:8px;">
          <div class="row" style="font-size:12.5px;">
            <span class="grow ellipsis">{{ c.name }}</span>
            <span class="mono">{{ fmtMoney(c.amount) }}</span>
          </div>
          <div class="bar-bg"><div class="bar-fill warn" :style="{ width: c.pct + '%' }" /></div>
        </div>
      </div>

      <!-- 排除备忘 -->
      <div v-if="data.excluded_memo && num(data.excluded_memo.asset_transfer_total) > 0" class="card">
        <div class="card-title">资金流转备忘（不计入利润）</div>
        <div class="row">
          <span class="grow muted">{{ data.excluded_memo.note || '充值 / 押金 / 内部转账' }}</span>
          <span class="mono bold">{{ fmtMoney(data.excluded_memo.asset_transfer_total) }}</span>
        </div>
      </div>
    </template>

    <van-popup v-model:show="showScopePick" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">选择统计范围</div>
        <div class="picker-item" :class="{ on: wh === 'all' }" @click="wh = 'all'; showScopePick = false; load()">
          <span class="grow">全部公司（含总部）</span>
        </div>
        <div
          v-for="s in scopes.filter((x) => x.key !== 'hq')"
          :key="s.key"
          class="picker-item"
          :class="{ on: wh === s.key }"
          @click="wh = s.key; showScopePick = false; load()"
        >
          <span class="grow">{{ s.name }}</span>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { showToast } from 'vant'
import api from '../../api'
import { fmtMoney, num, curMonthStr, shiftMonth } from '../../utils/format'

const props = defineProps({
  scopes: { type: Array, default: () => [] },
})

const month = ref(curMonthStr())
const wh = ref('all')
const mode = ref('decoupled')
const includeAds = ref(true)
const loading = ref(false)
const data = ref(null)
const showScopePick = ref(false)

const adjAmt = ref('0')
const adjRemark = ref('')
const savingAdj = ref(false)

const scopeName = computed(() => {
  if (wh.value === 'all') return '全部公司'
  const f = props.scopes.find((s) => s.key === wh.value)
  return f ? f.name : wh.value
})
const fin = computed(() => (data.value && data.value.finance) || {})
const op = computed(() => (data.value && data.value.operating) || {})
const cmp = computed(() => (data.value && data.value.comparison) || null)

function fmtPct(v) {
  const n = num(v)
  return `${(Math.abs(n) <= 1 ? n * 100 : n).toFixed(1)}%`
}

const bridgeRows = computed(() => {
  const f = fin.value
  return [
    { label: '1. 主营业务收入', text: fmtMoney(f.revenue) },
    { label: '2. 次品 / 退货回款', text: '+' + fmtMoney(f.defect_recovery), color: 'var(--m-green)' },
    { label: '3. 货款/包材/代发实付', text: '-' + fmtMoney(f.goods_purchase_total), color: 'var(--m-red)' },
    { label: '4. 物流实付（优先月结账单）', text: '-' + fmtMoney(f.logistics_actual), color: 'var(--m-red)' },
    { label: '5. 人工实付', text: '-' + fmtMoney(f.labor_actual), color: 'var(--m-red)' },
    { label: '6. 刷单成本', text: '-' + fmtMoney(f.brush_cost), color: 'var(--m-red)' },
    { label: '7. 广告实际消耗', text: '-' + fmtMoney(f.ad_spend), color: 'var(--m-red)' },
    { label: '8. 期间费用 + 本月摊销', text: '-' + fmtMoney(num(f.period_expense) + num(f.amortized_expense)), color: 'var(--m-red)' },
    { label: '9. 月底存货人工估调', text: (num(f.inventory_adjust) >= 0 ? '+' : '') + fmtMoney(f.inventory_adjust) },
    { label: '本月财务实付净利', text: fmtMoney(f.net_profit), bold: true, color: num(f.net_profit) >= 0 ? 'var(--m-green)' : 'var(--m-red)' },
  ]
})

function buildBars(obj) {
  const entries = Object.entries(obj || {}).map(([name, amount]) => ({ name, amount: num(amount) })).filter((x) => x.amount > 0)
  entries.sort((a, b) => b.amount - a.amount)
  const max = entries.length ? entries[0].amount : 1
  return entries.map((x) => ({ ...x, pct: Math.max(4, Math.round((x.amount / max) * 100)) }))
}
const goodsCats = computed(() => buildBars(fin.value.goods_purchase_by_category))
const expCats = computed(() => buildBars(data.value && data.value.expenses && data.value.expenses.period_by_category))

async function load() {
  loading.value = true
  try {
    const q = new URLSearchParams({
      month: month.value,
      wh: wh.value,
      include_ads: includeAds.value ? '1' : '0',
      mode: mode.value,
    })
    const res = await api(`/api/report/profit-statement?${q}`)
    data.value = res
    adjAmt.value = String(num(res.finance && res.finance.inventory_adjust))
    adjRemark.value = (res.finance && res.finance.inventory_adjust_remark) || ''
  } catch (err) {
    showToast('加载利润表失败：' + err.message)
  }
  loading.value = false
}

async function saveAdjust() {
  savingAdj.value = true
  try {
    await api('/api/ledger/month-adjust', 'POST', {
      month: month.value,
      warehouse_key: wh.value,
      amount: num(adjAmt.value),
      remark: adjRemark.value.trim(),
    })
    showToast('已保存月底估调')
    load()
  } catch (err) {
    showToast('保存失败：' + err.message)
  }
  savingAdj.value = false
}

defineExpose({ load })
onMounted(load)
</script>

<style scoped>
.bar-bg { height: 6px; border-radius: 999px; background: var(--m-bg-subtle); margin-top: 3px; overflow: hidden; }
.bar-fill { height: 100%; border-radius: 999px; background: var(--m-primary); }
.bar-fill.warn { background: var(--m-amber); }
</style>
