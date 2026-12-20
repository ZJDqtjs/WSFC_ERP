<template>
  <div>
    <!-- 筛选区 -->
    <div class="card">
      <div class="row" style="gap:6px;">
        <van-button size="mini" plain icon="arrow-left" :disabled="allMonths" @click="month = shiftMonth(month, -1); load()" />
        <span class="bold grow" style="text-align:center;">{{ allMonths ? '全部月份' : month }}</span>
        <van-button size="mini" plain icon="arrow" :disabled="allMonths" @click="month = shiftMonth(month, 1); load()" />
        <button type="button" class="chip-btn" :class="{ active: allMonths }" @click="allMonths = !allMonths; load()">全部</button>
      </div>
      <div class="row mt8" style="gap:6px;">
        <van-search v-model="kw" placeholder="搜索科目/备注/商品/往来方" style="padding:0;flex:1;" @search="load" @clear="load" />
        <van-button size="small" type="primary" icon="plus" @click="openEdit(null)">记一笔</van-button>
      </div>
      <div class="chip-row mt8">
        <button v-for="sf in sourceOpts" :key="sf.key" type="button" class="chip-btn" :class="{ active: source === sf.key }" @click="source = sf.key; load()">
          {{ sf.label }}
        </button>
      </div>
      <div class="chip-row mt8">
        <button type="button" class="chip-btn" :class="{ active: scopeWh === '' }" @click="scopeWh = ''; load()">全部归属</button>
        <button v-for="s in scopes" :key="s.key" type="button" class="chip-btn" :class="{ active: scopeWh === s.key }" @click="scopeWh = s.key; load()">
          {{ s.name }}
        </button>
      </div>
      <div class="chip-row mt8">
        <button type="button" class="chip-btn" :class="{ active: nature === '' }" @click="nature = ''; load()">全部性质</button>
        <button v-for="n in natures" :key="n.key" type="button" class="chip-btn" :class="{ active: nature === n.key }" @click="nature = n.key; load()">
          {{ n.label }}
        </button>
      </div>
      <div class="row mt8" style="gap:6px;">
        <van-button size="mini" plain @click="previewAmort">摊销预览</van-button>
        <van-button size="mini" plain @click="checkLabor">人工核对</van-button>
        <van-button size="mini" plain type="warning" @click="migratePreview">历史迁移</van-button>
      </div>
    </div>

    <!-- 4 KPI -->
    <div class="stat-grid cols2" style="margin-bottom:10px;">
      <div class="stat danger">
        <div class="label">支出合计</div>
        <div class="value">{{ fmtMoney(summary.expense_total) }}</div>
      </div>
      <div class="stat success">
        <div class="label">收入 / 回款</div>
        <div class="value">{{ fmtMoney(summary.income_total) }}</div>
      </div>
      <div class="stat">
        <div class="label">手续费</div>
        <div class="value">{{ fmtMoney(summary.fee_total) }}</div>
      </div>
      <div class="stat accent">
        <div class="label">流水笔数</div>
        <div class="value">{{ totalCount }}</div>
      </div>
    </div>

    <!-- 列表 -->
    <div class="card">
      <div v-if="!items.length" class="empty">暂无台账流水</div>
      <div v-for="it in items" :key="it.id" class="list-item" @click="openEdit(it)">
        <div class="row">
          <van-tag plain :type="it.direction === 'income' ? 'success' : 'primary'">{{ it.nature_label || it.nature }}</van-tag>
          <span class="bold grow ellipsis">{{ it.category }}</span>
          <span class="mono bold" :class="it.direction === 'income' ? 'down' : 'up'">
            {{ it.direction === 'income' ? '+' : '-' }}{{ fmtMoney(it.amount) }}
          </span>
        </div>
        <div class="item-meta">
          {{ it.date }} · {{ it.warehouse_name || '公司总部' }}
          <van-tag v-if="it.source === 'auto_sync'" size="mini" plain type="warning" style="margin-left:4px;">单据同步</van-tag>
          <van-tag v-else-if="it.source === 'migrated'" size="mini" plain style="margin-left:4px;">历史迁移</van-tag>
          <van-tag v-else-if="it.source === 'ai_chat'" size="mini" plain type="success" style="margin-left:4px;">AI</van-tag>
          <van-tag v-if="it.sync_product_cost" size="mini" plain type="primary" style="margin-left:4px;">同步成本</van-tag>
          <template v-if="num(it.fee) > 0"> · 手续费 {{ fmtMoney(it.fee) }}</template>
        </div>
        <div v-if="it.ref_product_name || it.counterparty || it.remark" class="item-meta ellipsis">
          <template v-if="it.ref_product_name">{{ it.ref_product_name }}<template v-if="num(it.quantity) > 0"> {{ it.quantity }}{{ it.unit }}</template><template v-if="num(it.unit_price) > 0"> @¥{{ it.unit_price }}</template> · </template>
          <template v-if="it.counterparty">{{ it.counterparty }} · </template>
          {{ it.remark }}
        </div>
      </div>
    </div>

    <!-- 新增/编辑弹层 -->
    <van-popup v-model:show="showEdit" position="bottom" round :style="{ maxHeight: '90vh' }">
      <div class="sheet-body">
        <div class="sheet-title">{{ form.id ? '编辑台账' : '新增台账' }}</div>
        <div v-if="form.source === 'auto_sync'" class="alert warn" style="margin-bottom:8px;">
          此条由业务单据自动同步，建议回到原单据（入库/待付款/采购退货）修改以保持账单一致。
        </div>

        <div class="seg">
          <button type="button" class="seg-item" :class="{ active: form.direction === 'expense' }" @click="form.direction = 'expense'">支出</button>
          <button type="button" class="seg-item" :class="{ active: form.direction === 'income' }" @click="form.direction = 'income'">收入/回款</button>
        </div>

        <div class="chip-row" style="margin-bottom:8px;">
          <button v-for="n in natures" :key="n.key" type="button" class="chip-btn" :class="{ active: form.nature === n.key }" @click="onNature(n)">
            {{ n.label }}
          </button>
        </div>
        <div v-if="curPresets.length" class="chip-row" style="margin-bottom:8px;">
          <button v-for="p in curPresets" :key="p" type="button" class="chip-btn" :class="{ active: form.category === p }" @click="form.category = p">
            {{ p }}
          </button>
        </div>

        <van-cell-group inset>
          <van-field v-model="form.date" type="date" label="日期" />
          <van-field v-model="form.category" label="分类/科目" placeholder="必填" />
          <van-field v-model="form.amount" type="number" label="金额(元)" placeholder="0.00" @update:model-value="onAmt" />
          <van-field v-model="form.fee" type="number" label="手续费" placeholder="0.00" />
          <van-cell title="归属范围" :value="form.nature === 'express_settle' ? '公司总部(锁定)' : whName(form.warehouse_key)" is-link @click="form.nature !== 'express_settle' && (showScopePick = true)" />
          <template v-if="form.nature === 'amortize'">
            <van-field v-model="form.amort_start_month" label="摊销起月" placeholder="YYYY-MM" />
            <van-field v-model="form.amort_end_month" label="摊销止月" placeholder="YYYY-MM" />
          </template>
          <van-field v-if="form.nature === 'labor_settle' || form.nature === 'express_settle'" v-model="form.settle_month" label="归属账月" placeholder="YYYY-MM" />
          <template v-if="form.nature === 'goods_purchase'">
            <van-cell title="关联商品" :value="form.ref_product_name || '点击选择（可选）'" is-link @click="showProdPick = true" />
            <van-field v-model="form.quantity" type="number" label="数量" placeholder="可选" @update:model-value="onQty" />
            <van-field v-model="form.unit" label="单位" placeholder="公斤/个" />
            <van-field v-model="form.unit_price" type="number" label="单价" placeholder="可选" @update:model-value="onPrice" />
            <van-cell title="同步商品成本">
              <template #right-icon><van-switch v-model="form.sync_product_cost" size="20" /></template>
            </van-cell>
          </template>
          <van-field v-model="form.counterparty" label="往来方" placeholder="供应商/房东/对象" />
          <van-field v-model="form.remark" type="textarea" rows="2" autosize label="备注" placeholder="可选" />
        </van-cell-group>

        <div class="sheet-foot">
          <van-button v-if="form.id" type="danger" plain :loading="deleting" @click="delEntry">删除</van-button>
          <van-button plain @click="showEdit = false">取消</van-button>
          <van-button type="primary" :loading="saving" @click="saveEntry">保存</van-button>
        </div>
      </div>
    </van-popup>

    <van-popup v-model:show="showScopePick" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">选择归属范围</div>
        <div v-for="s in scopes" :key="s.key" class="picker-item" :class="{ on: form.warehouse_key === s.key }" @click="form.warehouse_key = s.key; form.scope_type = s.scope_type || (s.key === 'hq' ? 'hq' : 'warehouse'); showScopePick = false">
          <span class="grow">{{ s.name }}</span>
          <van-tag plain>{{ s.key === 'hq' ? '总部' : '分仓' }}</van-tag>
        </div>
      </div>
    </van-popup>

    <van-popup v-model:show="showProdPick" position="bottom" round :style="{ height: '72%' }">
      <div class="sheet-body">
        <div class="sheet-title">选择采购商品</div>
        <van-search v-model="prodKw" placeholder="搜索商品名 / 分仓" />
        <div class="picker-item" @click="form.ref_product_id = null; form.ref_product_name = ''; form.sync_product_cost = false; showProdPick = false">
          <span class="muted">（不关联商品）</span>
        </div>
        <div v-for="p in filteredProds" :key="`${p.warehouse_key}:${p.id}`" class="picker-item" @click="pickProd(p)">
          <div class="grow">
            <div class="bold">{{ p.name }}</div>
            <div class="muted">{{ p.warehouse_name }} · {{ p.default_unit || p.base_unit }}<template v-if="num(p.current_cost_du) > 0"> · 现价 {{ fmtMoney(p.current_cost_du) }}</template></div>
          </div>
        </div>
      </div>
    </van-popup>

    <!-- 工具弹层：摊销/人工核对/历史迁移 -->
    <van-popup v-model:show="showTool" position="bottom" round :style="{ maxHeight: '80vh' }">
      <div class="sheet-body">
        <div class="sheet-title">{{ toolTitle }}</div>
        <div v-if="toolMode === 'amort'">
          <div class="muted" style="margin-bottom:8px;">{{ month }} 摊销合计：<b>{{ fmtMoney(toolData.total) }}</b></div>
          <div v-for="it in toolData.items || []" :key="it.id" class="list-item row">
            <div class="grow">
              <div class="bold">{{ it.category }}</div>
              <div class="muted">{{ it.amort_start_month }} ~ {{ it.amort_end_month }}（{{ it.amort_months }}月）</div>
            </div>
            <span class="mono bold">{{ fmtMoney(it.month_share) }}</span>
          </div>
          <div v-if="!(toolData.items || []).length" class="empty">本月无摊销项</div>
        </div>
        <div v-else-if="toolMode === 'labor'">
          <div v-for="r in toolData.rows || []" :key="r.warehouse_key" class="list-item">
            <div class="row"><span class="bold grow">{{ r.warehouse_name }}</span><van-tag :type="r.has_settlement ? 'success' : 'warning'">{{ r.has_settlement ? '已结算' : '待结算' }}</van-tag></div>
            <div class="item-meta">预估 {{ fmtMoney(r.estimated_labor) }} · 实付 {{ fmtMoney(r.actual_labor) }} · 差额 {{ fmtMoney(r.diff_amount) }}</div>
          </div>
        </div>
        <div v-else-if="toolMode === 'migrate'">
          <div class="alert warn">
            将扫描各分仓尚未迁移的历史手工「其他收支」，拟新增 <b>{{ toolData.proposed_count }}</b> 条（已迁移跳过 {{ toolData.skipped_already_migrated }}，单据镜像跳过 {{ toolData.skipped_mirror_rows }}）。
          </div>
          <div class="sheet-foot">
            <van-button plain @click="showTool = false">取消</van-button>
            <van-button type="primary" :loading="migrating" :disabled="!toolData.proposed_count" @click="runMigrate">确认执行迁移</van-button>
          </div>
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
  natures: { type: Array, default: () => [] },
  scopes: { type: Array, default: () => [] },
  products: { type: Array, default: () => [] },
})

const sourceOpts = [
  { key: '', label: '全部来源' },
  { key: 'manual_ai', label: '手工+AI' },
  { key: 'auto_sync', label: '单据同步' },
  { key: 'migrated', label: '历史迁移' },
]

const month = ref(curMonthStr())
const allMonths = ref(false)
const scopeWh = ref('')
const nature = ref('')
const source = ref('')
const kw = ref('')
const items = ref([])
const totalCount = ref(0)
const summary = ref({})

const showEdit = ref(false)
const showScopePick = ref(false)
const showProdPick = ref(false)
const prodKw = ref('')
const saving = ref(false)
const deleting = ref(false)
const form = ref(emptyForm())

const showTool = ref(false)
const toolMode = ref('')
const toolTitle = ref('')
const toolData = ref({})
const migrating = ref(false)

function emptyForm() {
  return {
    id: null,
    date: todayStr(),
    direction: 'expense',
    nature: 'period_expense',
    category: '',
    amount: '',
    fee: '0',
    scope_type: 'hq',
    warehouse_key: 'hq',
    amort_start_month: curMonthStr(),
    amort_end_month: curMonthStr(),
    settle_month: curMonthStr(),
    pay_status: 'paid',
    ref_product_id: null,
    ref_product_name: '',
    quantity: '',
    unit: '',
    unit_price: '',
    sync_product_cost: false,
    counterparty: '',
    remark: '',
    source: 'manual',
  }
}

const curPresets = computed(() => {
  const f = props.natures.find((n) => n.key === form.value.nature)
  return (f && f.presets) || []
})
const filteredProds = computed(() => {
  const s = (prodKw.value || '').trim().toLowerCase()
  const wh = form.value.warehouse_key && form.value.warehouse_key !== 'hq' ? form.value.warehouse_key : ''
  return props.products.filter((p) => {
    if (wh && p.warehouse_key !== wh) return false
    if (!s) return true
    return `${p.name} ${p.warehouse_name} ${p.category}`.toLowerCase().includes(s)
  }).slice(0, 80)
})

function whName(k) {
  const f = props.scopes.find((s) => s.key === k)
  return f ? f.name : '公司总部'
}

async function load() {
  try {
    const q = new URLSearchParams({ limit: '300' })
    if (!allMonths.value) q.set('month', month.value)
    if (scopeWh.value) q.set('warehouse_key', scopeWh.value)
    if (nature.value) q.set('nature', nature.value)
    if (source.value) q.set('source', source.value)
    if (kw.value.trim()) q.set('keyword', kw.value.trim())
    const res = await api(`/api/ledger?${q}`)
    items.value = res.items || []
    totalCount.value = res.total_count || items.value.length
    summary.value = res.summary || {}
  } catch (err) {
    showToast('加载失败：' + err.message)
  }
}

function openEdit(it) {
  if (!it) {
    form.value = emptyForm()
  } else {
    form.value = {
      ...emptyForm(),
      ...it,
      amount: String(it.amount != null ? it.amount : ''),
      fee: String(it.fee != null ? it.fee : '0'),
      quantity: num(it.quantity) > 0 ? String(it.quantity) : '',
      unit_price: num(it.unit_price) > 0 ? String(it.unit_price) : '',
      sync_product_cost: !!it.sync_product_cost,
    }
  }
  showEdit.value = true
}
function onNature(n) {
  form.value.nature = n.key
  if (n.direction && n.direction !== 'both') form.value.direction = n.direction
  if (n.key === 'express_settle') { form.value.warehouse_key = 'hq'; form.value.scope_type = 'hq' }
}
function onQty() {
  const q = num(form.value.quantity), p = num(form.value.unit_price), a = num(form.value.amount)
  if (q > 0 && p > 0) form.value.amount = (q * p).toFixed(2)
  else if (q > 0 && a > 0 && !p) form.value.unit_price = (a / q).toFixed(4).replace(/\.?0+$/, '')
}
function onPrice() {
  const q = num(form.value.quantity), p = num(form.value.unit_price)
  if (q > 0 && p > 0) form.value.amount = (q * p).toFixed(2)
}
function onAmt() {
  const q = num(form.value.quantity), a = num(form.value.amount)
  if (q > 0 && a > 0) form.value.unit_price = (a / q).toFixed(4).replace(/\.?0+$/, '')
}
function pickProd(p) {
  form.value.ref_product_id = p.id
  form.value.ref_product_name = p.name
  if (!form.value.unit) form.value.unit = p.default_unit || p.base_unit
  if (p.warehouse_key && form.value.warehouse_key === 'hq') {
    form.value.warehouse_key = p.warehouse_key
    form.value.scope_type = 'warehouse'
  }
  showProdPick.value = false
}

async function saveEntry() {
  if (!form.value.category.trim()) { showToast('请填写分类/科目'); return }
  if (num(form.value.amount) <= 0 && !(num(form.value.quantity) > 0 && num(form.value.unit_price) > 0)) {
    showToast('请填写金额（或数量×单价）'); return
  }
  saving.value = true
  try {
    const body = {
      date: form.value.date || todayStr(),
      direction: form.value.direction,
      nature: form.value.nature,
      category: form.value.category.trim(),
      amount: num(form.value.amount),
      fee: num(form.value.fee),
      scope_type: form.value.nature === 'express_settle' ? 'hq' : (form.value.scope_type || 'hq'),
      warehouse_key: form.value.nature === 'express_settle' ? 'hq' : (form.value.warehouse_key || 'hq'),
      amort_start_month: form.value.amort_start_month || '',
      amort_end_month: form.value.amort_end_month || '',
      settle_month: form.value.settle_month || '',
      pay_status: form.value.pay_status || 'paid',
      ref_product_id: form.value.ref_product_id || null,
      ref_product_name: form.value.ref_product_name || '',
      quantity: num(form.value.quantity),
      unit: form.value.unit || '',
      unit_price: num(form.value.unit_price),
      sync_product_cost: !!form.value.sync_product_cost,
      counterparty: form.value.counterparty || '',
      remark: form.value.remark || '',
      source: form.value.source || 'manual',
    }
    const res = form.value.id
      ? await api(`/api/ledger/${form.value.id}`, 'PUT', body)
      : await api('/api/ledger', 'POST', body)
    let msg = form.value.id ? '已更新' : '已新增'
    if (res.cost_update && res.cost_update.updated) {
      msg += ` · 商品成本已更新为 ${fmtMoney(res.cost_update.new_cost_du)}/${res.cost_update.unit}`
    }
    showToast(msg)
    showEdit.value = false
    load()
  } catch (err) {
    showToast('保存失败：' + err.message)
  }
  saving.value = false
}

async function delEntry() {
  try {
    await showConfirmDialog({ title: '删除台账', message: '确认删除这条台账？（关联镜像与成本锚点会一并回滚）' })
  } catch (e) { return }
  deleting.value = true
  try {
    await api(`/api/ledger/${form.value.id}`, 'DELETE')
    showToast('已删除')
    showEdit.value = false
    load()
  } catch (err) {
    showToast('删除失败：' + err.message)
  }
  deleting.value = false
}

async function previewAmort() {
  try {
    toolData.value = await api(`/api/ledger/amortization-preview?month=${month.value}`)
    toolMode.value = 'amort'; toolTitle.value = `${month.value} 摊销预览`; showTool.value = true
  } catch (err) { showToast(err.message) }
}
async function checkLabor() {
  try {
    const whs = props.scopes.filter((s) => s.key !== 'hq')
    const rows = await Promise.all(whs.map((w) => api(`/api/ledger/labor-check?warehouse_key=${encodeURIComponent(w.key)}&month=${month.value}`).catch(() => null)))
    toolData.value = { rows: rows.filter(Boolean) }
    toolMode.value = 'labor'; toolTitle.value = `${month.value} 人工核对`; showTool.value = true
  } catch (err) { showToast(err.message) }
}
async function migratePreview() {
  try {
    toolData.value = await api('/api/ledger/migrate-legacy?dry_run=1', 'POST')
    toolMode.value = 'migrate'; toolTitle.value = '历史其他收支迁移'; showTool.value = true
  } catch (err) { showToast(err.message) }
}
async function runMigrate() {
  migrating.value = true
  try {
    const res = await api('/api/ledger/migrate-legacy?dry_run=0', 'POST')
    showToast(`已迁移 ${res.created_count} 条`)
    showTool.value = false
    load()
  } catch (err) { showToast(err.message) }
  migrating.value = false
}

defineExpose({ load })
onMounted(load)
</script>
