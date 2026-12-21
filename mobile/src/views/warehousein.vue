<template>
  <div class="sub-page">
    <van-nav-bar
      title="入仓"
      left-arrow
      fixed
      placeholder
      @click-left="goBack"
    />

    <div class="win-wrap">
      <div class="seg">
        <button type="button" class="seg-item" :class="{ active: tab === 'records' }" @click="tab = 'records'">入仓记录</button>
        <button type="button" class="seg-item" :class="{ active: tab === 'import' }" @click="tab = 'import'">导入/运费</button>
        <button type="button" class="seg-item" :class="{ active: tab === 'products' }" @click="tab = 'products'">入仓品</button>
      </div>

      <!-- 1. 入仓记录 -->
      <template v-if="tab === 'records'">
        <div class="card">
          <div class="row" style="gap:6px;">
            <van-field v-model="dateFrom" type="date" class="m-date" @change="loadRecords" />
            <span class="muted">至</span>
            <van-field v-model="dateTo" type="date" class="m-date" @change="loadRecords" />
            <span class="grow" />
            <van-button size="small" type="primary" icon="plus" @click="openRecEdit(null)">新增</van-button>
          </div>
          <div class="row mt8" style="gap:6px;">
            <van-search v-model="kw" placeholder="搜索品名/采购单号/#分类" style="padding:0;flex:1;" @search="loadRecords" @clear="loadRecords" />
          </div>
          <div class="chip-row mt8">
            <button type="button" class="chip-btn" :class="{ active: recView === 'group' }" @click="recView = 'group'">按批次</button>
            <button type="button" class="chip-btn" :class="{ active: recView === 'product' }" @click="recView = 'product'">按入仓品</button>
            <button type="button" class="chip-btn" :class="{ active: recView === 'flat' }" @click="recView = 'flat'">逐条明细</button>
            <span class="grow" />
            <span class="muted" style="font-size:11px;">扣点 {{ dedPct }}%</span>
          </div>
        </div>

        <div class="stat-grid cols2" style="margin-bottom:10px;">
          <div class="stat accent">
            <div class="label">入仓收入</div>
            <div class="value">{{ fmtMoney(total.amount) }}</div>
            <div class="sub">{{ fmtNum(total.quantity) }} 袋 · {{ recCount }} 条</div>
          </div>
          <div class="stat" :class="num(total.profit) >= 0 ? 'success' : 'danger'">
            <div class="label">毛利 / 毛利率</div>
            <div class="value">{{ fmtMoney(total.profit) }}</div>
            <div class="sub">{{ num(total.profit_rate).toFixed(1) }}%</div>
          </div>
          <div class="stat">
            <div class="label">商品成本</div>
            <div class="value">{{ fmtMoney(total.cogs) }}</div>
          </div>
          <div class="stat warn">
            <div class="label">运费 / 包材 / 固定</div>
            <div class="value">{{ fmtMoney(num(total.freight) + num(total.pack_cost) + num(total.fixed)) }}</div>
            <div class="sub">运{{ fmtNum(total.freight) }} 包{{ fmtNum(total.pack_cost) }} 固{{ fmtNum(total.fixed) }}</div>
          </div>
        </div>

        <div class="card">
          <template v-if="recView === 'group'">
            <div v-if="!groups.length" class="empty">暂无入仓记录</div>
            <div v-for="g in groups" :key="g.key" class="list-item" @click="$router.push(`/wingroup/${encodeURIComponent(g.key)}`)">
              <div class="row">
                <span class="bold grow ellipsis">{{ g.label }}</span>
                <span class="mono bold" :class="g.profit >= 0 ? 'down' : 'up'">{{ fmtMoney(g.profit) }}</span>
              </div>
              <div class="item-meta">
                {{ g.date }} · {{ g.rows.length }} 条 · {{ fmtNum(g.qty) }} 袋 · 收入 {{ fmtMoney(g.amount) }}
              </div>
            </div>
          </template>
          <template v-else-if="recView === 'product'">
            <div v-if="!byProduct.length" class="empty">暂无汇总数据</div>
            <div v-for="bp in byProduct" :key="bp.product_name" class="list-item">
              <div class="row">
                <span class="bold grow ellipsis">{{ bp.product_name }}</span>
                <span class="mono bold" :class="num(bp.profit) >= 0 ? 'down' : 'up'">{{ fmtMoney(bp.profit) }}</span>
              </div>
              <div class="item-meta">
                {{ fmtNum(bp.quantity) }} 袋 · 收入 {{ fmtMoney(bp.amount) }} · 成本 {{ fmtMoney(bp.cogs) }} · 利率 {{ num(bp.profit_rate).toFixed(1) }}%
              </div>
            </div>
          </template>
          <template v-else>
            <div v-if="!records.length" class="empty">暂无入仓记录</div>
            <div v-for="r in records" :key="r.id" class="list-item" @click="openRecEdit(r)">
              <div class="row">
                <span class="bold grow ellipsis">{{ r.product_name }}</span>
                <span class="mono bold" :class="num(r.profit) >= 0 ? 'down' : 'up'">{{ fmtMoney(r.profit) }}</span>
              </div>
              <div class="item-meta">
                {{ r.date }} · {{ r.code }} · {{ fmtNum(r.quantity) }} 袋 · 收入 {{ fmtMoney(r.amount) }}
                <van-tag v-if="r.freight_source === 'actual'" size="mini" type="success" plain>实运</van-tag>
              </div>
              <div v-if="r.purchase_no || r.center" class="item-meta ellipsis">
                <template v-if="r.purchase_no">采单 {{ r.purchase_no }} </template>
                <template v-if="r.center">· {{ r.center }}</template>
              </div>
            </div>
          </template>
        </div>
      </template>

      <!-- 2. 导入与运费 -->
      <template v-else-if="tab === 'import'">
        <div class="card">
          <div class="card-title">导入贴单 Excel</div>
          <div class="row" style="gap:6px;">
            <van-field v-model="impDate" type="date" class="m-date" />
            <van-field v-model="impSheet" class="m-input grow" placeholder="工作表名（留空自动常温/冷冻）" />
          </div>
          <div class="row mt8" style="gap:8px;">
            <van-button size="small" type="primary" block :loading="impLoading" @click="pickImpFile">选择贴单 Excel 并预览</van-button>
            <input ref="impFileEl" type="file" accept=".xlsx,.xls" style="display:none" @change="onImpFile" />
          </div>

          <div v-if="impPreview" class="mt12">
            <div class="alert ok">
              工作表「{{ impPreview.sheet }}」· 识别 {{ (impPreview.items || []).length }} 行
              <template v-if="impPreview.unmatched_count"> · 未匹配 {{ impPreview.unmatched_count }} 行</template>
            </div>
            <div v-for="(it, idx) in (impPreview.items || []).slice(0, 30)" :key="idx" class="list-item">
              <div class="row">
                <span class="bold grow ellipsis">{{ it.product_name || it.raw_name }}</span>
                <span class="mono">{{ fmtNum(it.quantity) }} 袋</span>
              </div>
              <div class="item-meta">
                {{ it.purchase_no || '—' }} · {{ it.center || '—' }} · 采价 ¥{{ it.unit_price || 0 }}
                <van-tag v-if="!it.warehouse_product_id" size="mini" type="warning" plain>未匹配</van-tag>
              </div>
            </div>
            <div class="row mt12" style="gap:8px;">
              <van-button block plain @click="impPreview = null">取消</van-button>
              <van-button block type="primary" :loading="impConfirming" @click="confirmImp">确认导入入仓</van-button>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-title">按运输转运费账单重算实际运费</div>
          <div class="muted" style="margin-bottom:8px;">上传京东物流运输转运费账单，按采购单号与袋重比例回填实际运费并重算毛利。</div>
          <van-button size="small" type="primary" plain block :loading="frLoading" @click="pickFrFile">选择运费账单预览</van-button>
          <input ref="frFileEl" type="file" accept=".xlsx,.xls" style="display:none" @change="onFrFile" />

          <div v-if="frPreview" class="mt12">
            <div class="alert ok">
              匹配采购单 {{ (frPreview.items || []).length }} 笔，合计运费 {{ fmtMoney((frPreview.items || []).reduce((s, x) => s + num(x.total), 0)) }}
            </div>
            <div v-for="it in (frPreview.items || []).slice(0, 30)" :key="it.purchase_no" class="list-item row">
              <span class="grow ellipsis">{{ it.purchase_no }}</span>
              <span class="mono bold">{{ fmtMoney(it.total) }}</span>
            </div>
            <div class="row mt12" style="gap:8px;">
              <van-button block plain @click="frPreview = null">取消</van-button>
              <van-button block type="primary" :loading="frApplying" @click="applyFr">确认应用实运</van-button>
            </div>
          </div>
        </div>
      </template>

      <!-- 3. 入仓品资料 -->
      <template v-else>
        <div class="card">
          <div class="row" style="gap:6px;">
            <van-search v-model="prodKw" placeholder="搜索入仓品名 / 分类 / SKU" style="padding:0;flex:1;" />
            <van-button size="small" type="primary" icon="plus" @click="openProdEdit(null)">新增</van-button>
          </div>
        </div>
        <div class="card">
          <div v-if="!filteredProducts.length" class="empty">暂无入仓品资料</div>
          <div v-for="p in filteredProducts" :key="p.id" class="list-item" @click="openProdEdit(p)">
            <div class="row">
              <span class="bold grow ellipsis">{{ p.name }}</span>
              <van-tag v-if="!p.is_active" size="mini" plain>停用</van-tag>
              <span class="mono bold">¥{{ p.purchase_price || 0 }}</span>
            </div>
            <div class="item-meta">
              {{ p.category || '—' }} · {{ p.box_spec || '—' }} · 袋重 {{ p.bag_weight || 0 }} · 运费 ¥{{ p.freight || 0 }} · 固定 ¥{{ p.fixed_cost || 0 }}
            </div>
            <div v-if="p.sku || p.stock_product_name" class="item-meta ellipsis">
              <template v-if="p.sku">SKU {{ p.sku }} </template>
              <template v-if="p.stock_product_name">· 扣库存：{{ p.stock_product_name }}</template>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- 新增/编辑入仓记录弹层 -->
    <van-popup v-model:show="showRecEdit" position="bottom" round :style="{ maxHeight: '88vh' }">
      <div class="sheet-body">
        <div class="sheet-title">{{ recForm.id ? '编辑入仓记录' : '新增入仓记录' }}</div>
        <van-cell-group inset>
          <van-field v-model="recForm.date" type="date" label="日期" />
          <van-cell v-if="!recForm.id" title="入仓品" :value="recForm.product_name || '点击选择'" is-link @click="showWpPick = true" />
          <van-field v-model="recForm.quantity" type="number" label="数量(袋)" />
          <van-field v-model="recForm.unit_price" type="number" label="采购单价" />
          <van-field v-model="recForm.deduction" type="number" label="扣点(%)" />
          <van-field v-model="recForm.freight" type="number" label="运费(总额)" />
          <van-field v-model="recForm.fixed_cost" type="number" label="固定费/袋" />
          <van-field v-model="recForm.purchase_no" label="采购单号" placeholder="可选" />
          <van-field v-model="recForm.center" label="配送中心" placeholder="可选" />
          <van-field v-model="recForm.remark" label="备注" placeholder="可选" />
        </van-cell-group>
        <div class="sheet-foot">
          <van-button v-if="recForm.id" type="danger" plain @click="delRec">删除</van-button>
          <van-button plain @click="showRecEdit = false">取消</van-button>
          <van-button type="primary" :loading="savingRec" @click="saveRec">保存</van-button>
        </div>
      </div>
    </van-popup>

    <van-popup v-model:show="showWpPick" position="bottom" round :style="{ height: '70%' }">
      <div class="sheet-body">
        <div class="sheet-title">选择入仓品</div>
        <div v-for="p in products" :key="p.id" class="picker-item" @click="pickWp(p)">
          <div class="grow">
            <div class="bold">{{ p.name }}</div>
            <div class="muted">采价 ¥{{ p.purchase_price || 0 }} · 袋重 {{ p.bag_weight || 0 }} · 运费 ¥{{ p.freight || 0 }}</div>
          </div>
        </div>
      </div>
    </van-popup>

    <!-- 新增/编辑入仓品弹层 -->
    <van-popup v-model:show="showProdEdit" position="bottom" round :style="{ maxHeight: '90vh' }">
      <div class="sheet-body">
        <div class="sheet-title">{{ prodForm.id ? '编辑入仓品' : '新增入仓品' }}</div>
        <van-cell-group inset>
          <van-field v-model="prodForm.name" label="品名" placeholder="必填" />
          <van-field v-model="prodForm.category" label="分类" placeholder="可选" />
          <van-field v-model="prodForm.sku" label="SKU" placeholder="可选" />
          <van-field v-model="prodForm.barcode" label="条码" placeholder="可选" />
          <van-field v-model="prodForm.box_spec" label="箱规" placeholder="如 10袋/箱" />
          <van-field v-model="prodForm.purchase_price" type="number" label="采购价" />
          <van-field v-model="prodForm.freight" type="number" label="单袋运费" />
          <van-field v-model="prodForm.fixed_cost" type="number" label="固定费/袋" />
          <van-field v-model="prodForm.dropship_cost" type="number" label="代发价" />
          <van-field v-model="prodForm.bag_weight" type="number" label="毛重/袋" />
          <van-field v-model="prodForm.bag_net_weight" type="number" label="净重/袋" />
          <van-field v-model="prodForm.bag_net_unit" label="净重单位" placeholder="kg/g" />
          <van-field v-model="prodForm.shelf_life" label="保质期" placeholder="可选" />
          <van-cell title="关联库存品" :value="stockName(prodForm.stock_product_id) || '无'" is-link @click="showStockPick = true" />
          <van-cell title="启用">
            <template #right-icon><van-switch v-model="prodForm.is_active" size="20" /></template>
          </van-cell>
          <van-field v-model="prodForm.remark" label="备注" placeholder="可选" />
        </van-cell-group>
        <div class="sheet-foot">
          <van-button v-if="prodForm.id" type="danger" plain @click="delProd">删除</van-button>
          <van-button plain @click="showProdEdit = false">取消</van-button>
          <van-button type="primary" :loading="savingProd" @click="saveProd">保存</van-button>
        </div>
      </div>
    </van-popup>

    <ProductPicker
      v-model:show="showStockPick"
      title="选择关联库存品"
      :products="stockProducts"
      :type-tabs="false"
      @pick="(p) => { prodForm.stock_product_id = p.id }"
    />
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { showToast, showConfirmDialog } from 'vant'
import api, { upload } from '../api'
import { fmtMoney, fmtNum, num, todayStr, monthStartStr } from '../utils/format'
import ProductPicker from '../components/ProductPicker.vue'

const router = useRouter()
const tab = ref('records')
const dateFrom = ref(monthStartStr())
const dateTo = ref(todayStr())
const kw = ref('')
const recView = ref('group')
const dedPct = ref(0)

const records = ref([])
const byProduct = ref([])
const total = ref({})
const recCount = ref(0)
const products = ref([])
const stockProducts = ref([])
const prodKw = ref('')

const impDate = ref(todayStr())
const impSheet = ref('')
const impFileEl = ref(null)
const impLoading = ref(false)
const impPreview = ref(null)
const impConfirming = ref(false)

const frFileEl = ref(null)
const frLoading = ref(false)
const frPreview = ref(null)
const frApplying = ref(false)

const showRecEdit = ref(false)
const showWpPick = ref(false)
const savingRec = ref(false)
const recForm = ref({})

const showProdEdit = ref(false)
const showStockPick = ref(false)
const savingProd = ref(false)
const prodForm = ref({})

const groups = computed(() => {
  const map = new Map()
  for (const r of records.value) {
    const k = r.import_group || `single:${r.id}`
    if (!map.has(k)) {
      map.set(k, {
        key: r.import_group || String(r.id),
        label: r.import_group ? `批次 ${r.import_group}` : r.product_name,
        date: r.date,
        qty: 0,
        amount: 0,
        profit: 0,
        rows: [],
      })
    }
    const g = map.get(k)
    g.rows.push(r)
    g.qty += num(r.quantity)
    g.amount += num(r.amount)
    g.profit += num(r.profit)
  }
  return [...map.values()]
})

const filteredProducts = computed(() => {
  const s = (prodKw.value || '').trim().toLowerCase()
  return products.value.filter((p) => !s || `${p.name} ${p.category} ${p.sku}`.toLowerCase().includes(s))
})

function stockName(id) {
  const p = stockProducts.value.find((x) => x.id === id)
  return p ? p.name : ''
}
function goBack() {
  if (history.length > 1) router.back()
  else router.replace('/home')
}

async function loadRecords() {
  try {
    const q = new URLSearchParams()
    if (dateFrom.value) q.set('date_from', dateFrom.value)
    if (dateTo.value) q.set('date_to', dateTo.value)
    if (kw.value.trim()) q.set('q', kw.value.trim())
    const res = await api(`/api/warehouse-in?${q}`)
    records.value = res.items || []
    byProduct.value = res.by_product || []
    total.value = res.total || {}
    recCount.value = res.count || records.value.length
  } catch (err) { showToast('加载失败：' + err.message) }
}

async function loadMeta() {
  try {
    const [d, p, sp] = await Promise.all([
      api('/api/warehouse-in/deduction'),
      api('/api/warehouse-in/products'),
      api('/api/stocks').catch(() => []),
    ])
    dedPct.value = num(d && d.percent)
    if (d && d.sheet && !impSheet.value) impSheet.value = d.sheet
    products.value = Array.isArray(p) ? p : (p.items || [])
    stockProducts.value = Array.isArray(sp) ? sp : (sp.items || [])
  } catch (e) {}
}

function openRecEdit(r) {
  if (!r) {
    recForm.value = {
      id: null,
      date: todayStr(),
      warehouse_product_id: null,
      product_name: '',
      quantity: '',
      unit_price: '',
      deduction: String(dedPct.value),
      freight: '0',
      fixed_cost: '0',
      purchase_no: '',
      center: '',
      remark: '',
    }
  } else {
    recForm.value = {
      id: r.id,
      date: r.date || todayStr(),
      warehouse_product_id: r.warehouse_product_id,
      product_name: r.product_name,
      quantity: String(r.quantity != null ? r.quantity : ''),
      unit_price: String(r.unit_price != null ? r.unit_price : ''),
      deduction: String(r.deduction != null ? r.deduction : dedPct.value),
      freight: String(r.freight_total != null ? r.freight_total : (r.freight || 0)),
      fixed_cost: String(r.fixed_cost != null ? r.fixed_cost : 0),
      purchase_no: r.purchase_no || '',
      center: r.center || '',
      remark: r.remark || '',
    }
  }
  showRecEdit.value = true
}
function pickWp(p) {
  recForm.value.warehouse_product_id = p.id
  recForm.value.product_name = p.name
  recForm.value.unit_price = String(p.purchase_price || 0)
  recForm.value.fixed_cost = String(p.fixed_cost || 0)
  showWpPick.value = false
}
async function saveRec() {
  if (!recForm.value.id && !recForm.value.warehouse_product_id) { showToast('请选择入仓品'); return }
  if (num(recForm.value.quantity) <= 0) { showToast('请填写数量'); return }
  savingRec.value = true
  try {
    const body = {
      date: recForm.value.date || todayStr(),
      warehouse_product_id: recForm.value.warehouse_product_id,
      quantity: num(recForm.value.quantity),
      unit_price: num(recForm.value.unit_price),
      deduction: num(recForm.value.deduction),
      freight: num(recForm.value.freight),
      fixed_cost: num(recForm.value.fixed_cost),
      purchase_no: recForm.value.purchase_no || '',
      center: recForm.value.center || '',
      remark: recForm.value.remark || '',
    }
    if (recForm.value.id) await api(`/api/warehouse-in/${recForm.value.id}`, 'PUT', body)
    else await api('/api/warehouse-in', 'POST', body)
    showToast('已保存')
    showRecEdit.value = false
    loadRecords()
  } catch (err) { showToast('保存失败：' + err.message) }
  savingRec.value = false
}
async function delRec() {
  try { await showConfirmDialog({ title: '删除入仓记录', message: '确认删除该记录？' }) } catch (e) { return }
  try {
    await api(`/api/warehouse-in/${recForm.value.id}`, 'DELETE')
    showToast('已删除')
    showRecEdit.value = false
    loadRecords()
  } catch (err) { showToast(err.message) }
}

function pickImpFile() { impFileEl.value && impFileEl.value.click() }
async function onImpFile(e) {
  const f = e.target.files && e.target.files[0]
  e.target.value = ''
  if (!f) return
  impLoading.value = true
  try {
    impPreview.value = await upload('/api/warehouse-in/import/preview', f, {
      sheet: impSheet.value.trim(),
      date: impDate.value || todayStr(),
    })
  } catch (err) { showToast('预览失败：' + err.message) }
  impLoading.value = false
}
async function confirmImp() {
  impConfirming.value = true
  try {
    const items = (impPreview.value.items || []).filter((x) => x.warehouse_product_id)
    const res = await api('/api/warehouse-in/import/confirm', 'POST', {
      date: impDate.value || todayStr(),
      items,
    })
    showToast(`已导入 ${res.created || items.length} 条`)
    impPreview.value = null
    tab.value = 'records'
    loadRecords()
  } catch (err) { showToast('导入失败：' + err.message) }
  impConfirming.value = false
}

function pickFrFile() { frFileEl.value && frFileEl.value.click() }
async function onFrFile(e) {
  const f = e.target.files && e.target.files[0]
  e.target.value = ''
  if (!f) return
  frLoading.value = true
  try {
    frPreview.value = await upload('/api/warehouse-in/freight/preview', f)
  } catch (err) { showToast('预览失败：' + err.message) }
  frLoading.value = false
}
async function applyFr() {
  frApplying.value = true
  try {
    const items = (frPreview.value.items || []).map((x) => ({ purchase_no: x.purchase_no, total: num(x.total) }))
    await api('/api/warehouse-in/freight/apply', 'POST', { items })
    showToast('已更新实际运费')
    frPreview.value = null
    tab.value = 'records'
    loadRecords()
  } catch (err) { showToast('应用失败：' + err.message) }
  frApplying.value = false
}

function openProdEdit(p) {
  prodForm.value = p
    ? { ...p, is_active: p.is_active !== false }
    : {
        id: null, name: '', category: '', sku: '', barcode: '', box_spec: '',
        purchase_price: 0, freight: 0, fixed_cost: 0, dropship_cost: 0,
        bag_weight: 0, bag_net_weight: 0, bag_net_unit: 'kg', shelf_life: '',
        stock_product_id: null, remark: '', is_active: true, pack_items: [],
      }
  showProdEdit.value = true
}
async function saveProd() {
  if (!prodForm.value.name.trim()) { showToast('请填写品名'); return }
  savingProd.value = true
  try {
    const body = {
      name: prodForm.value.name.trim(),
      category: prodForm.value.category || '',
      sku: prodForm.value.sku || '',
      barcode: prodForm.value.barcode || '',
      box_spec: prodForm.value.box_spec || '',
      purchase_price: num(prodForm.value.purchase_price),
      freight: num(prodForm.value.freight),
      fixed_cost: num(prodForm.value.fixed_cost),
      dropship_cost: num(prodForm.value.dropship_cost),
      bag_weight: num(prodForm.value.bag_weight),
      bag_net_weight: num(prodForm.value.bag_net_weight),
      bag_net_unit: prodForm.value.bag_net_unit || 'kg',
      shelf_life: prodForm.value.shelf_life || '',
      stock_product_id: prodForm.value.stock_product_id || null,
      remark: prodForm.value.remark || '',
      is_active: prodForm.value.is_active !== false,
      pack_items: prodForm.value.pack_items || [],
    }
    if (prodForm.value.id) await api(`/api/warehouse-in/products/${prodForm.value.id}`, 'PUT', body)
    else await api('/api/warehouse-in/products', 'POST', body)
    showToast('已保存')
    showProdEdit.value = false
    loadMeta()
  } catch (err) { showToast('保存失败：' + err.message) }
  savingProd.value = false
}
async function delProd() {
  try { await showConfirmDialog({ title: '删除入仓品', message: `确认删除「${prodForm.value.name}」？` }) } catch (e) { return }
  try {
    await api(`/api/warehouse-in/products/${prodForm.value.id}`, 'DELETE')
    showToast('已删除')
    showProdEdit.value = false
    loadMeta()
  } catch (err) { showToast(err.message) }
}

onMounted(() => { loadMeta(); loadRecords() })
</script>

<style scoped>
.win-wrap { padding: 10px 12px 24px; }
</style>
