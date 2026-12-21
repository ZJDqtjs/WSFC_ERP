<template>
  <div class="sub-page">
    <van-nav-bar title="鲜货现采" left-arrow fixed placeholder @click-left="goBack" />

    <div style="padding:12px;">
      <div class="seg" style="margin-bottom:12px;">
        <div class="seg-item" :class="{ active: tab === 'view' }" @click="tab = 'view'">鲜货现采</div>
        <div class="seg-item" :class="{ active: tab === 'in' }" @click="openInbound">鲜货入库</div>
      </div>

      <template v-if="tab === 'view'">
      <div class="card">
        <div class="card-title">
          <span class="grow">鲜货现采工作台 <HelpTip title="鲜货现采说明" text="一键同步聚水潭订单（默认芳谊昆明自持打单仓）或上传订单表，行内编辑现存库存/出品率/备注并自动存草稿，支持导出 Excel 与生成昨日盘点。" /></span>
          <van-button size="mini" plain @click="openSettings">设置</van-button>
          <van-button size="mini" plain type="primary" icon="setting-o" @click="openConfig">管理清单</van-button>
        </div>
        <div class="row" style="gap:6px;margin-bottom:8px;">
          <van-field v-model="sheetDate" type="date" class="m-date" @change="loadDraft" />
          <van-button size="small" type="primary" class="grow" :loading="syncingJst" @click="syncJst">一键同步聚水潭</van-button>
        </div>
        <div class="row" style="gap:6px;flex-wrap:wrap;">
          <van-button size="mini" plain icon="upgrade" @click="planFile && planFile.click()">上传订单Excel</van-button>
          <input ref="planFile" type="file" accept=".xlsx,.xls" style="display:none" @change="doPlan" />
          <van-button size="mini" plain icon="description" @click="sheetFile && sheetFile.click()">导入采货表</van-button>
          <input ref="sheetFile" type="file" accept=".xlsx,.xls" style="display:none" @change="doImportSheet" />
          <van-button v-if="orderItems.length" size="mini" plain type="success" @click="exportExcel">导出Excel</van-button>
          <van-button v-if="orderItems.length" size="mini" plain type="warning" @click="openStocktake">昨日盘点</van-button>
          <van-button size="mini" plain icon="replay" @click="load">刷新</van-button>
        </div>
        <div v-if="draftHint" class="muted mt8" style="font-size:11.5px;">{{ draftHint }}</div>
      </div>

      <!-- 现采工作台 3 页签 -->
      <div v-if="orderItems.length || specDetail.length || voidRows.length" class="card">
        <div class="seg" style="margin-bottom:8px;">
          <button type="button" class="seg-item" :class="{ active: wbTab === 'order' }" @click="wbTab = 'order'">订货单 ({{ orderItems.length }})</button>
          <button type="button" class="seg-item" :class="{ active: wbTab === 'spec' }" @click="wbTab = 'spec'">规格明细 ({{ specDetail.length }})</button>
          <button type="button" class="seg-item" :class="{ active: wbTab === 'void' }" @click="wbTab = 'void'">作废单 ({{ voidRows.length }})</button>
        </div>

        <template v-if="wbTab === 'order'">
          <div v-for="(it, idx) in orderItems" :key="idx" class="list-item">
            <div class="row">
              <span class="grow item-title">{{ it.category || it.name }}</span>
              <span class="suggest" v-if="calcDemand(it) > 0">需采 {{ calcDemand(it) }} {{ it.unit || '公斤' }}</span>
              <span class="ok" v-else>库存充足</span>
            </div>
            <div class="item-meta">订单需求 {{ fmtNum(it.order_qty) }} · 现存 / 出品率 / 备注可改（自动存草稿）</div>
            <div class="row mt8" style="gap:6px;">
              <van-field v-model="it.stock_qty" type="number" class="m-input" style="width:94px;" placeholder="现存" @update:model-value="scheduleDraftSave" />
              <van-field v-model="it.yield_rate" type="number" class="m-input" style="width:78px;" placeholder="出品率" @update:model-value="scheduleDraftSave" />
              <van-field v-model="it.remark" class="m-input grow" placeholder="备注" @update:model-value="scheduleDraftSave" />
            </div>
          </div>
        </template>
        <template v-else-if="wbTab === 'spec'">
          <div v-for="(s, idx) in specDetail" :key="idx" class="list-item">
            <div class="row"><span class="bold grow">{{ s.category || s.spec }}</span><span class="mono">{{ fmtNum(s.qty || s.order_qty) }}</span></div>
            <div class="item-meta">{{ s.spec || '' }} {{ s.product_name || '' }}</div>
          </div>
        </template>
        <template v-else>
          <div v-for="(v, idx) in voidRows" :key="idx" class="list-item">
            <div class="row"><span class="bold grow ellipsis">{{ v.order_no || v.code || ('行' + (idx + 1)) }}</span><van-tag type="danger" plain>作废</van-tag></div>
            <div class="item-meta">{{ v.reason || v.product_name || JSON.stringify(v).slice(0, 80) }}</div>
          </div>
        </template>
      </div>

      <!-- 鲜货库存 -->
      <div class="card">
        <div class="card-title">
          <span class="grow">鲜货库存（按展示清单顺序）</span>
          <span class="muted">{{ items.length }} 项</span>
        </div>
        <div v-if="!items.length" class="empty">暂无鲜货商品</div>
        <div v-for="(item, index) in items" :key="item.id" class="list-item">
          <div class="row">
            <span class="order-idx">{{ index + 1 }}</span>
            <span class="grow item-title">{{ item.name }}</span>
            <van-tag v-if="item.in_whitelist" type="success" plain size="mini" style="margin-right:4px;">白名单免清</van-tag>
            <van-tag plain>{{ item.category }}</van-tag>
          </div>
          <div class="item-meta">
            库存 {{ fmtNum(item.stock) }} {{ item.unit }} · 均价 {{ fmtMoney(item.avg_cost) }}/{{ item.unit }}
            · 价值 {{ fmtMoney(item.stock_value) }}
          </div>
        </div>
      </div>
      </template>

      <!-- ============ 鲜货入库 ============ -->
      <template v-else>
        <div class="card">
          <div class="card-title">
            <span class="grow">鲜货入库 <HelpTip title="鲜货入库说明" text="仅展示在「管理商品」中勾选的鲜货；填数量即可入库，单价自动带出，未填数量的行不会入库。" /></span>
            <van-button size="mini" plain type="primary" icon="setting-o" @click="openConfig">管理商品</van-button>
            <van-button size="mini" plain icon="replay" @click="loadInbound">刷新</van-button>
          </div>
          <van-cell-group inset>
            <van-field v-model="inForm.date" label="日期" type="date" />
            <van-field v-model="inForm.supplier" label="供应商" placeholder="可留空" />
            <OperatorField v-model="inForm.operator" />
            <PayStatusField v-model="inForm.pay_status" hint="待付款：先进「待付款账单」，点「已支付」后才计入财务报表" />
            <van-cell title="同步记入管理账">
              <template #right-icon><van-switch v-model="inForm.sync_to_ledger" size="20" /></template>
            </van-cell>
            <van-field v-model="inForm.remark" label="备注" placeholder="共用备注（可选）" />
          </van-cell-group>
        </div>

        <div class="card">
          <div class="row" style="gap:8px;">
            <van-field v-model="inKw" placeholder="筛选商品…" class="m-input grow" />
            <van-button size="small" plain @click="inClearQty">清空</van-button>
          </div>
          <div v-if="doneCount" class="muted" style="margin-top:6px;">
            今日已入库 {{ doneCount }} 个商品已隐藏（明天 0 点自动回来）
            <van-button size="mini" plain @click="showDone = !showDone">{{ showDone ? '隐藏它们' : '显示今日已入库' }}</van-button>
          </div>

          <div v-if="!inRows.length" class="empty">
            {{ inList.length ? '今天的鲜货都入完啦 ✅（也可以点上面「显示今日已入库」核对）' : '还没挑商品：点「管理展示商品」把要入库的商品挑进来' }}
          </div>
          <div
            v-for="r in inRows"
            :key="r.id"
            class="in-row"
            :class="{ on: num(r.qty) > 0, done: doneIds.includes(r.id) }"
          >
            <div class="row">
              <van-checkbox :model-value="pickIds.includes(r.id)" style="margin-right:8px;" @click="togglePick(r.id)" />
              <span class="grow item-title ellipsis">{{ r.name }}</span>
              <van-tag v-if="doneIds.includes(r.id)" plain type="primary">今日已入库</van-tag>
              <span class="bold" style="margin-left:6px;">{{ fmtMoney(num(r.qty) * num(r.price)) }}</span>
            </div>
            <div class="muted" style="margin-top:2px;">
              {{ r.category || '—' }}
              <template v-if="convText(r)"> · {{ convText(r) }}</template>
              <template v-if="num(r.freight) || num(r.handling)">
                · 批次成本 {{ fmtMoney(num(r.qty) * num(r.price) + num(r.freight) + num(r.handling)) }}
              </template>
            </div>
            <div class="row mt8">
              <span class="muted" @click="openInUnit(r)">单位 {{ r.unit }}（点击切换）</span>
              <div class="grow"></div>
              <van-field v-model="r.qty" type="number" label="数量" placeholder="0" />
              <van-field v-model="r.price" type="number" label="单价" placeholder="0.00" />
            </div>
            <div class="row mt8">
              <van-field v-model="r.freight" type="number" label="运费" placeholder="留空" />
              <van-field v-model="r.handling" type="number" label="装卸费" placeholder="留空" />
              <van-field v-model="r.fee" type="number" label="手续费" placeholder="留空" />
            </div>
            <AttachmentField v-if="num(r.qty) > 0" v-model="r.remark" />
            <div class="row" style="gap:8px;margin-top:6px;justify-content:flex-end;">
              <van-button v-if="doneIds.includes(r.id)" size="mini" plain @click="doneUndo(r.id)">恢复</van-button>
              <van-button size="mini" plain type="primary" :loading="rowSaving === r.id" @click="submitRow(r)">入库</van-button>
            </div>
          </div>
        </div>

        <div v-if="inSummary.rows" class="card">
          <div class="bold">
            {{ pickIds.length ? `勾选 ${pickIds.length} 个` : `已填 ${inSummary.rows} 个商品` }}：货款 {{ fmtMoney(inSummary.goods) }}<template v-if="inSummary.fee"> ＋ 运费/装卸 {{ fmtMoney(inSummary.fee) }}</template> ＝ 实付 {{ fmtMoney(inSummary.goods + inSummary.fee) }}
          </div>
          <div class="muted" style="margin-top:4px;">
            每个填了数量的商品各生成一张入库单；只勾了几个就只入那几个，也可以点行尾「入库」单独入一行。
          </div>
          <van-button block type="success" style="margin-top:10px;" :loading="inSaving" @click="submitAll">
            {{ pickIds.length ? `入库选中的 ${pickIds.length} 个商品` : `全部入库（${inSummary.rows} 个商品）` }}
          </van-button>
        </div>
      </template>
    </div>

    <!-- ============ 展示清单配置 ============ -->
    <van-popup v-model:show="cfgShow" position="bottom" round :style="{ height: '88%' }">
      <div class="sheet-body">
        <div class="sheet-title">管理展示清单</div>
        <div class="muted" style="margin-bottom:8px;">清单内商品按顺序展示在最前，清单外鲜货自动追加在末尾。未配置时按名称排序展示全部。</div>

        <div class="divider"></div>
        <div class="row" style="justify-content:space-between;">
          <span class="bold">已选（{{ sel.length }}）</span>
          <van-button size="mini" plain @click="sel = []">清空</van-button>
        </div>
        <div v-if="!sel.length" class="empty" style="padding:10px 0;">未配置，将展示全部鲜货</div>
        <div v-for="(s, i) in sel" :key="s.id" class="picker-item">
          <span class="order-idx">{{ i + 1 }}</span>
          <span class="grow">{{ s.name }}</span>
          <van-icon name="arrow-up" :color="i === 0 ? '#dcdee0' : '#1989fa'" @click="move(i, -1)" />
          <van-icon name="arrow-down" :color="i === sel.length - 1 ? '#dcdee0' : '#1989fa'" @click="move(i, 1)" />
          <van-icon name="cross" color="#ee0a24" @click="sel.splice(i, 1)" />
        </div>

        <div class="divider"></div>
        <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;">
          <span class="bold">可选商品（{{ allFiltered.length }}）</span>
          <div class="row" style="gap:4px;">
            <span class="muted">仅鲜货分类</span>
            <van-switch v-model="onlyFreshCat" size="18" />
          </div>
        </div>
        <van-field v-model="cfgKw" placeholder="搜索商品" style="background:var(--m-bg-soft);border-radius:6px;margin-bottom:8px;" />
        <div v-for="a in allFiltered" :key="a.id" class="picker-item" :class="{ on: isSel(a.id) }" @click="toggle(a)">
          <van-checkbox :model-value="isSel(a.id)" style="margin-right:4px;" />
          <span class="grow">{{ a.name }}</span>
          <span class="muted">{{ a.category }} · {{ a.unit }}</span>
        </div>

        <div class="sheet-foot">
          <van-button block plain @click="cfgShow = false">取消</van-button>
          <van-button block type="primary" :loading="cfgSaving" @click="saveConfig">保存清单</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 鲜货入库：进货单位选择 -->
    <van-action-sheet v-model:show="inUnitShow" :actions="inUnitActions" cancel-text="取消" @select="onInUnitSelect" />

    <!-- 昨日盘点预览弹层 -->
    <van-popup v-model:show="stShow" position="bottom" round :style="{ height: '86%' }">
      <div class="sheet-body">
        <div class="sheet-title">自动昨日盘点预览（{{ stPreview.stocktake_date || '' }}）</div>
        <div class="row" style="justify-content:space-between;margin-bottom:8px;">
          <div class="row" style="gap:4px;"><span class="muted">清零未列鲜货</span><van-switch v-model="stClearUnlisted" size="18" @change="refreshStocktakePreview" /></div>
          <div class="row" style="gap:4px;"><span class="muted">覆盖已盘</span><van-switch v-model="stReplace" size="18" /></div>
        </div>
        <div v-if="stPreview.already_synced_count > 0" class="alert warn">
          昨日已有 {{ stPreview.already_synced_count }} 条鲜货日清盘点，如需覆盖请开启「覆盖已盘」。
        </div>
        <div v-if="(stPreview.unmapped_categories || []).length" class="alert warn">
          未映射品类：{{ stPreview.unmapped_categories.join('、') }}
        </div>
        <div v-if="(stPreview.skipped_whitelist || []).length" class="muted" style="margin-bottom:6px;">
          白名单跳过 {{ stPreview.skipped_whitelist.length }} 项
        </div>
        <div v-for="(r, i) in stPreview.rows || []" :key="i" class="list-item row">
          <div class="grow">
            <div class="bold">{{ r.product_name || r.category }}</div>
            <div class="muted">系统 {{ fmtNum(r.current_stock) }} → 实盘 {{ fmtNum(r.target_stock) }} {{ r.unit }}</div>
          </div>
          <span class="mono bold" :class="num(r.diff) >= 0 ? 'down' : 'up'">{{ num(r.diff) >= 0 ? '+' : '' }}{{ fmtNum(r.diff) }}</span>
        </div>
        <div class="sheet-foot">
          <van-button block plain @click="stShow = false">取消</van-button>
          <van-button block type="primary" :loading="stApplying" @click="applyStocktake">确认写入盘点</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 鲜货设置弹层 -->
    <van-popup v-model:show="setShow" position="bottom" round :style="{ height: '82%' }">
      <div class="sheet-body">
        <div class="sheet-title">鲜货现采设置</div>
        <van-cell-group inset>
          <van-field v-model="setForm.jst_target_name" label="同步仓名" placeholder="芳谊昆明自持打单仓" />
          <van-field v-model="setForm.jst_target_co_id" label="仓 co_id" placeholder="留空自动匹配" />
        </van-cell-group>
        <div class="bold mt12" style="margin-bottom:6px;">盘点排除白名单（勾选后不被昨日盘点清零）</div>
        <div v-for="p in setProducts" :key="p.id" class="picker-item" @click="toggleWhitelist(p.id)">
          <van-checkbox :model-value="setForm.exclude_stocktake_ids.includes(p.id)" />
          <span class="grow" style="margin-left:6px;">{{ p.name }}</span>
          <span class="muted">{{ p.category }}</span>
        </div>
        <div class="sheet-foot">
          <van-button block plain @click="setShow = false">取消</van-button>
          <van-button block type="primary" :loading="setSaving" @click="saveSettings">保存设置</van-button>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { showToast, showConfirmDialog } from 'vant'
import api, { upload, postDownload } from '../api'
import AttachmentField from '../components/AttachmentField.vue'
import OperatorField from '../components/OperatorField.vue'
import PayStatusField from '../components/PayStatusField.vue'
import { fmtMoney, fmtNum, num, defaultUnit, unitFactor, todayStr } from '../utils/format'

const router = useRouter()
const route = useRoute()
function goBack() {
  if (window.history.length > 1) router.back()
  else router.replace('/mine')
}

const items = ref([])
const planFile = ref(null)
const sheetFile = ref(null)
const sheetDate = ref(todayStr())
const syncingJst = ref(false)
const wbTab = ref('order')
const orderItems = ref([])
const specDetail = ref([])
const voidRows = ref([])
const draftHint = ref('')
let draftTimer = null

const stShow = ref(false)
const stPreview = ref({})
const stClearUnlisted = ref(false)
const stReplace = ref(false)
const stApplying = ref(false)

const setShow = ref(false)
const setSaving = ref(false)
const setProducts = ref([])
const setForm = reactive({ jst_target_co_id: '', jst_target_name: '', exclude_stocktake_ids: [], category_map: {}, yield_rates: {} })

function calcDemand(it) {
  const need = Math.max(0, num(it.order_qty) - num(it.stock_qty))
  const yr = num(it.yield_rate) > 0 ? num(it.yield_rate) : 1
  return Math.ceil(need / yr)
}

async function load() {
  try {
    const d = await api('/api/fresh')
    items.value = d.items || []
  } catch (e) { showToast(e.message || '加载失败') }
}

function applyWorkbenchRes(r) {
  orderItems.value = (r.order_items || []).map((x) => ({
    ...x,
    stock_qty: x.stock_qty != null ? String(x.stock_qty) : '',
    yield_rate: x.yield_rate != null ? String(x.yield_rate) : '1',
    remark: x.remark || '',
  }))
  specDetail.value = r.spec_detail || []
  voidRows.value = r.void_rows || []
  if (r.date_str) sheetDate.value = r.date_str
}

async function loadDraft() {
  try {
    const res = await api(`/api/fresh/draft?date_str=${encodeURIComponent(sheetDate.value)}`)
    if (res && res.exists && res.draft) {
      applyWorkbenchRes(res.draft)
      draftHint.value = `已恢复 ${sheetDate.value} 草稿`
    } else {
      draftHint.value = ''
    }
  } catch (e) {}
}

function scheduleDraftSave() {
  clearTimeout(draftTimer)
  draftTimer = setTimeout(async () => {
    try {
      await api('/api/fresh/draft', 'POST', {
        date_str: sheetDate.value,
        draft: { date_str: sheetDate.value, order_items: orderItems.value, spec_detail: specDetail.value, void_rows: voidRows.value },
      })
      draftHint.value = `草稿已自动保存 ${new Date().toTimeString().slice(0, 5)}`
    } catch (e) {}
  }, 600)
}

async function syncJst() {
  syncingJst.value = true
  try {
    const r = await api('/api/fresh/sync-jst', 'POST', { date: sheetDate.value, co_id: '' })
    applyWorkbenchRes(r)
    draftHint.value = `已同步 ${r.target_name || '聚水潭'} · ${r.order_count || 0} 单（作废 ${r.void_count || 0}）`
    showToast(`同步成功：${r.order_count || 0} 单`)
    scheduleDraftSave()
  } catch (e) { showToast('同步失败：' + e.message) }
  syncingJst.value = false
}

async function doPlan(e) {
  const f = e.target.files && e.target.files[0]
  e.target.value = ''
  if (!f) return
  try {
    const r = await upload('/api/fresh/demand', f)
    applyWorkbenchRes(r)
    draftHint.value = `已解析订单 ${r.order_count || 0} 单`
    scheduleDraftSave()
  } catch (err) { showToast('解析失败：' + err.message) }
}

async function doImportSheet(e) {
  const f = e.target.files && e.target.files[0]
  e.target.value = ''
  if (!f) return
  try {
    const r = await upload('/api/fresh/import-sheet', f)
    if (r.order_items) applyWorkbenchRes(r)
    if (r.stocktake_preview) {
      stPreview.value = r.stocktake_preview
      stShow.value = true
    }
    showToast('采货表已导入')
  } catch (err) { showToast('导入失败：' + err.message) }
}

function exportExcel() {
  postDownload('/api/fresh/export-excel', {
    date_str: sheetDate.value,
    order_items: orderItems.value,
    spec_detail: specDetail.value,
    void_rows: voidRows.value,
  }, `鲜货采货表_${sheetDate.value}.xlsx`).catch((e) => showToast(e.message))
}

async function openStocktake() {
  stShow.value = true
  await refreshStocktakePreview()
}
async function refreshStocktakePreview() {
  try {
    const d = new Date(sheetDate.value + 'T00:00:00')
    d.setDate(d.getDate() - 1)
    const yest = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
    stPreview.value = await api('/api/fresh/stocktake-preview', 'POST', {
      sheet_date: sheetDate.value,
      stocktake_date: yest,
      clear_unlisted_fresh: stClearUnlisted.value,
      items: orderItems.value.map((it) => ({
        category: it.category || it.name,
        product_id: it.product_id || null,
        stock_qty: num(it.stock_qty),
        stock_provided: String(it.stock_qty || '').trim() !== '',
      })),
    })
  } catch (e) { showToast('预览盘点失败：' + e.message) }
}
async function applyStocktake() {
  stApplying.value = true
  try {
    const rows = (stPreview.value.rows || []).filter((r) => r.product_id && Math.abs(num(r.diff)) > 1e-6)
    const res = await api('/api/fresh/stocktake-apply', 'POST', {
      sheet_date: stPreview.value.sheet_date || sheetDate.value,
      stocktake_date: stPreview.value.stocktake_date,
      replace_existing: stReplace.value,
      items: rows.map((r) => ({
        product_id: r.product_id,
        target_stock: num(r.target_stock),
        source_tag: r.source_tag || 'fresh_sheet',
        remark: r.remark || '',
      })),
    })
    showToast(`已写入盘点 ${res.applied_count || 0} 项`)
    stShow.value = false
    load()
  } catch (e) { showToast('盘点失败：' + e.message) }
  stApplying.value = false
}

async function openSettings() {
  setShow.value = true
  try {
    const s = await api('/api/fresh/settings')
    setProducts.value = s.products || []
    Object.assign(setForm, {
      jst_target_co_id: s.jst_target_co_id || '',
      jst_target_name: s.jst_target_name || '',
      exclude_stocktake_ids: Array.isArray(s.exclude_stocktake_ids) ? [...s.exclude_stocktake_ids] : [],
      category_map: s.category_map || {},
      yield_rates: s.yield_rates || {},
    })
  } catch (e) { showToast(e.message) }
}
function toggleWhitelist(id) {
  const i = setForm.exclude_stocktake_ids.indexOf(id)
  if (i >= 0) setForm.exclude_stocktake_ids.splice(i, 1)
  else setForm.exclude_stocktake_ids.push(id)
}
async function saveSettings() {
  setSaving.value = true
  try {
    await api('/api/fresh/settings', 'POST', { ...setForm })
    showToast('设置已保存')
    setShow.value = false
    load()
  } catch (e) { showToast(e.message) }
  setSaving.value = false
}

/* ---------- 展示清单 ---------- */
const cfgShow = ref(false)
const cfgSaving = ref(false)
const cfgKw = ref('')
const onlyFreshCat = ref(true)
const all = ref([])
const sel = ref([])

const allFiltered = computed(() => {
  const s = (cfgKw.value || '').trim().toLowerCase()
  return all.value.filter((a) => {
    if (onlyFreshCat.value && a.category && !/鲜|蔬|菜|果|菌|肉|蛋/.test(a.category)) return false
    return !s || `${a.name || ''} ${a.category || ''}`.toLowerCase().includes(s)
  })
})
const isSel = (id) => sel.value.some((x) => x.id === id)

async function openConfig() {
  cfgShow.value = true
  try {
    const [opts, cur] = await Promise.all([api('/api/fresh/options?scope=all'), api('/api/fresh')])
    all.value = opts.items || []
    const ids = cur.ids && cur.ids.length ? cur.ids : (cur.items || []).map((x) => x.id)
    const byId = new Map(all.value.map((a) => [a.id, a]))
    sel.value = ids.map((id) => byId.get(id)).filter(Boolean)
  } catch (e) { showToast(e.message || '加载清单失败') }
}

function toggle(a) {
  const i = sel.value.findIndex((x) => x.id === a.id)
  if (i >= 0) sel.value.splice(i, 1)
  else sel.value.push(a)
}
function move(i, d) {
  const j = i + d
  if (j < 0 || j >= sel.value.length) return
  const arr = sel.value
  const tmp = arr[i]
  arr.splice(i, 1)
  arr.splice(j, 0, tmp)
}

async function saveConfig() {
  cfgSaving.value = true
  try {
    await api('/api/fresh/config', 'POST', { ids: sel.value.map((s) => s.id) })
    showToast('已保存')
    cfgShow.value = false
    await load()
  await loadDraft()
    if (tab.value === 'in') await loadInbound()   // 入库页签的清单跟着更新
  } catch (e) { showToast(e.message || '保存失败') }
  cfgSaving.value = false
}

/* =============== 鲜货入库 ===============
   只在「管理展示商品」里挑过的商品才会出现；填数量即可入库，单价自动带出（最近入库价 → 参考成本）。
   每个填了数量的商品各生成一张入库单（走 /api/inbounds/batch）。 */
const tab = ref('view')
const PROD = ref([])
const inList = ref([])          // 展示清单里的商品 id（顺序）
const inForm = reactive({ date: todayStr(), supplier: '', operator: '', remark: '', pay_status: 'paid', sync_to_ledger: true })
const inKw = ref('')
const pickIds = ref([])         // 勾选的商品 id：勾了就只入这些
const showDone = ref(false)     // 是否连「今日已入库」的行一起显示
const doneIds = ref([])         // 今日已入库的商品 id
const inSaving = ref(false)
const rowSaving = ref(0)
const whKey = ref('')           // 分仓 key：「今日已入库」按分仓隔离
const rowsMap = reactive({})    // {商品id: {qty, price, freight, handling, remark, unit, ...}}

const DONE_KEY = 'wsfc_fin_done'
const doneKey = () => (whKey.value ? `${DONE_KEY}:${whKey.value}` : DONE_KEY)
function loadDone() {
  try {
    const raw = JSON.parse(localStorage.getItem(doneKey()) || 'null')
    // 存的日期不是今天就当没有 → 天然实现「第二天 0 点恢复」
    if (raw && raw.date === todayStr() && Array.isArray(raw.ids)) return raw.ids.map(Number).filter(Boolean)
  } catch (e) { /* 存坏了就当没有 */ }
  return []
}
function saveDone(ids) {
  try { localStorage.setItem(doneKey(), JSON.stringify({ date: todayStr(), ids })) } catch (e) { /* 忽略 */ }
}

const prodById = computed(() => new Map(PROD.value.map((p) => [p.id, p])))
const inRows = computed(() => {
  const kw = (inKw.value || '').trim().toLowerCase()
  const matched = inList.value
    .map((id) => rowsMap[id])
    .filter((r) => r && prodById.value.get(r.id))
    .filter((r) => {
      const p = prodById.value.get(r.id)
      return !kw || `${p.name} ${p.category || ''}`.toLowerCase().includes(kw)
    })
  return showDone.value ? matched : matched.filter((r) => !doneIds.value.includes(r.id))
})
const doneCount = computed(() => inList.value.filter((id) => doneIds.value.includes(id)).length)

function buildRow(p) {
  return {
    id: p.id, name: p.name, category: p.category, unit: defaultUnit(p),
    qty: '', price: '', freight: '', handling: '', fee: '', remark: '',
  }
}
/** 单价自动带出：优先「最近一次录入的入库价」（按所选单位换算），没有入库记录时用参考成本 */
function setPrice(r, p) {
  if (!p) return
  const f = unitFactor(p, r.unit)
  const base = num(p.last_in_price) > 0 ? num(p.last_in_price) : num(p.unit_cost)
  r.price = base > 0 ? String(+(base * f).toFixed(6)) : ''
}
async function loadInbound() {
  try {
    if (!PROD.value.length) PROD.value = await api('/api/products')
    // only_list=true：只取「管理展示商品」里挑过的商品，没挑过的鲜货不会自己冒出来
    const cur = await api('/api/fresh?only_list=true')
    inList.value = (cur.items || []).map((x) => x.id)
    doneIds.value = loadDone()
  } catch (e) { showToast(e.message || '加载鲜货清单失败'); return }
  inList.value.forEach((id) => {
    const p = prodById.value.get(id)
    if (!p) return
    if (!rowsMap[id]) {
      rowsMap[id] = buildRow(p)
      setPrice(rowsMap[id], p)
    }
  })
}
function openInbound() { tab.value = 'in'; loadInbound() }

/** 商品列小字：分类（换过单位时补一句换算，和基础单位相同就不啰嗦） */
function convText(r) {
  const p = prodById.value.get(r.id)
  if (!p || !r.unit || r.unit === p.base_unit) return r.category || ''
  const f = unitFactor(p, r.unit)
  return f && f !== 1 ? `1${r.unit}=${fmtNum(f)}${p.base_unit}` : ''
}

const inUnitShow = ref(false)
const inUnitActions = ref([])
let inUnitRow = null
function openInUnit(r) {
  inUnitRow = r
  const p = prodById.value.get(r.id)
  const keys = Object.keys((p && p.conversions) || {})
  inUnitActions.value = (keys.length ? keys : [r.unit]).map((u) => ({ name: u, value: u }))
  inUnitShow.value = true
}
function onInUnitSelect(a) {
  if (!inUnitRow) return
  inUnitRow.unit = a.value
  inUnitRow.price = ''      // 换单位后单价要按新单位重算
  setPrice(inUnitRow, prodById.value.get(inUnitRow.id))
  inUnitShow.value = false
}

function togglePick(id) {
  pickIds.value = pickIds.value.includes(id) ? pickIds.value.filter((x) => x !== id) : [...pickIds.value, id]
}
/** 合计：填了数量的行才计入（没填数量的不会入库） */
const inSummary = computed(() => {
  let rows = 0, goods = 0, fee = 0
  inRows.value.forEach((r) => {
    const qty = num(r.qty)
    if (!(qty > 0)) return
    rows++
    goods += qty * num(r.price)
    fee += num(r.freight) + num(r.handling)
  })
  return { rows, goods, fee }
})
function inClearQty() {
  let n = 0
  inRows.value.forEach((r) => {
    if (num(r.qty) > 0) n++
    r.qty = ''
    r.freight = ''
    r.handling = ''
  })
  showToast(n ? `已清空 ${n} 个商品的数量` : '本来就没填数量')
}
function doneUndo(id) {
  doneIds.value = doneIds.value.filter((x) => x !== id)
  saveDone(doneIds.value)
}

/** 入库：传 list 只入这些行（行尾「入库」）；不传就按勾选 / 全部已填行 */
async function submitRows(list) {
  const targets = list && list.length
    ? list
    : (pickIds.value.length ? inRows.value.filter((r) => pickIds.value.includes(r.id)) : inRows.value)
  const items = []
  const bad = []
  targets.forEach((r) => {
    const qty = num(r.qty)
    if (!(qty > 0)) return   // 没填数量 = 今天不入库
    const raw = String(r.price == null ? '' : r.price).trim()
    if (raw === '' || isNaN(parseFloat(raw))) { bad.push(r.name); return }
    items.push({
      product_id: r.id, unit: r.unit, quantity: qty, unit_price: num(r.price),
      supplier: inForm.supplier, operator: inForm.operator, date: inForm.date,
      remark: r.remark || '', pay_status: inForm.pay_status,
      adjust_amount: 0, freight: num(r.freight), handling: num(r.handling), fee: num(r.fee),
      sync_to_ledger: !!inForm.sync_to_ledger,
    })
  })
  if (bad.length) { showToast(`这些商品没填单价：${bad.slice(0, 5).join('、')}${bad.length > 5 ? ' 等' : ''}`); return }
  if (!items.length) { showToast('还没填数量：先把今天要入库的数量填进「数量」'); return }
  const goods = items.reduce((s, it) => s + it.quantity * it.unit_price, 0)
  const fee = items.reduce((s, it) => s + it.freight + it.handling, 0)
  try {
    await showConfirmDialog({
      title: '确认入库',
      message: `确认入库 ${items.length} 个商品？\n日期 ${inForm.date}，货款 ${fmtMoney(goods)}${fee ? ` + 运费/装卸 ${fmtMoney(fee)}` : ''}，共 ${items.length} 张入库单`,
    })
  } catch (e) { return }
  try {
    const r = await api('/api/inbounds/batch', 'POST', { items })
    // 入库成功的商品记成「今日已入库」：先从列表隐藏，第二天 0 点自动回来
    doneIds.value = [...new Set([...doneIds.value, ...items.map((it) => it.product_id)])]
    saveDone(doneIds.value)
    items.forEach((it) => {
      const row = rowsMap[it.product_id]
      if (row) { row.qty = ''; row.freight = ''; row.handling = ''; row.remark = '' }
    })
    pickIds.value = pickIds.value.filter((x) => !items.some((it) => it.product_id === x))
    await loadInbound()   // 顺便刷新库存与单价
    showToast(`已入库 ${r.created} 张单${r.failed_count ? `，${r.failed_count} 行失败` : ''}`)
  } catch (e) { showToast('入库失败：' + e.message) }
}
async function submitAll() {
  inSaving.value = true
  await submitRows(null)
  inSaving.value = false
}
async function submitRow(r) {
  if (!(num(r.qty) > 0)) { showToast('先把这一行要入库的数量填上'); return }
  rowSaving.value = r.id
  await submitRows([r])
  rowSaving.value = 0
}

onMounted(async () => {
  if (route.query.tab === 'in') tab.value = 'in'   // 工作台「鲜货入库」可直接定位到入库页签
  await load()
  await loadDraft()
  try {
    const me = await api('/api/auth/me')
    whKey.value = (me && me.warehouse && (me.warehouse.key || me.warehouse.name)) || ''
  } catch (e) { /* 取不到就按全局 key 记 */ }
  if (tab.value === 'in') await loadInbound()
})
</script>

<style scoped>
.sub-page { min-height: 100vh; background: var(--m-bg); }
.order-idx {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 18px; height: 18px; border-radius: 50%; flex-shrink: 0;
  background: var(--m-primary-light); color: var(--m-primary); font-size: 11px; font-weight: 600; margin-right: 6px;
}
.suggest { color: var(--m-red); font-weight: 600; font-size: 12px; }
.ok { color: var(--m-green); font-size: 12px; }
.alert { border-radius: 8px; padding: 8px 10px; font-size: 12px; margin-bottom: 8px; }
.alert.warn { background: var(--m-amber-light); color: var(--m-amber); }

/* 鲜货入库 */
.in-row { padding: 10px 0; border-bottom: 1px dashed var(--m-border); }
.in-row.on { background: var(--m-green-light); border-radius: 8px; padding-left: 8px; padding-right: 8px; }
.in-row.done { opacity: .6; }
</style>
