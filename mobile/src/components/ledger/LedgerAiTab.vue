<template>
  <div>
    <div class="card">
      <div class="card-title">
        <span>AI 随手记</span>
        <span class="grow" />
        <van-button size="mini" plain type="primary" icon="photograph" @click="pickImg">选图/拍照</van-button>
        <input ref="imgInput" type="file" accept="image/*" style="display:none" @change="onImgPicked" />
      </div>
      <div class="chip-row" style="margin-bottom:8px;">
        <button v-for="ex in examples" :key="ex.label" type="button" class="chip-btn" @click="text = ex.text">
          {{ ex.label }}
        </button>
      </div>
      <van-field
        v-model="text"
        type="textarea"
        rows="3"
        autosize
        class="m-input"
        placeholder="例：今天付仓库房租18000管3个月，顺便买了100公斤番茄共450元..."
      />
      <div v-if="imgFile" class="row mt8" style="background:var(--m-bg-soft);padding:6px 10px;border-radius:8px;">
        <img v-if="imgPreview" :src="imgPreview" style="width:42px;height:42px;object-fit:cover;border-radius:6px;" @click="previewImg(imgPreview)" />
        <span class="grow muted ellipsis">{{ imgFile.name }}</span>
        <van-icon name="cross" @click="clearImg" />
      </div>
      <div class="row mt8">
        <van-button size="small" plain class="wh-sel-btn" @click="showWhPick = true">
          默认归属：{{ whLabel(defaultWh) }}
        </van-button>
        <span class="grow" />
        <van-button size="small" type="primary" :loading="parsing" @click="runParse">
          AI 拆解记账
        </van-button>
      </div>
    </div>

    <div v-if="parseRes" class="card">
      <div class="card-title">
        <span>识别草稿（{{ drafts.length }} 条）</span>
        <span class="grow" />
        <van-tag :type="parseRes.amount_balanced === false ? 'danger' : 'success'" plain>
          合计 {{ fmtMoney(draftTotal) }}
        </van-tag>
      </div>
      <div v-if="parseRes.summary" class="muted" style="margin-bottom:6px;">{{ parseRes.summary }}</div>
      <div v-if="parseRes.expected_total > 0 && parseRes.amount_balanced === false" class="alert warn">
        识别金额合计 {{ fmtMoney(draftTotal) }} 与预期总额 {{ fmtMoney(parseRes.expected_total) }} 不一致，请核对。
      </div>
      <div v-for="(w, wi) in parseRes.warnings || []" :key="wi" class="alert warn">{{ w }}</div>
      <div v-if="parseRes.attachment_url" class="mt8">
        <img
          :src="assetUrl(parseRes.attachment_url)"
          style="max-width:120px;max-height:120px;border-radius:8px;border:1px solid var(--m-border);"
          @click="previewImg(assetUrl(parseRes.attachment_url))"
        />
      </div>

      <div v-for="(it, idx) in drafts" :key="idx" class="draft-card">
        <div class="row" style="margin-bottom:6px;">
          <van-tag :type="confType(it.confidence)" round>
            {{ it.confidence === 'green' ? '高置信' : it.confidence === 'yellow' ? '待核对' : '需确认' }}
          </van-tag>
          <span class="bold grow ellipsis">{{ it.category || natureLabel(it.nature) }}</span>
          <van-icon name="delete-o" color="var(--m-red)" size="18" @click="drafts.splice(idx, 1)" />
        </div>
        <div v-for="(w, wi) in it.warnings || []" :key="wi" class="alert warn" style="margin:4px 0;">{{ w }}</div>

        <div class="form-row">
          <span class="lbl">性质</span>
          <div class="chip-row" style="justify-content:flex-end;">
            <button
              v-for="n in natures"
              :key="n.key"
              type="button"
              class="chip-btn"
              :class="{ active: it.nature === n.key }"
              @click="onNatureChange(it, n)"
            >{{ n.label }}</button>
          </div>
        </div>
        <div v-if="naturePresets(it.nature).length" class="chip-row" style="margin-bottom:6px;">
          <button
            v-for="p in naturePresets(it.nature)"
            :key="p"
            type="button"
            class="chip-btn"
            :class="{ active: it.category === p }"
            @click="it.category = p"
          >{{ p }}</button>
        </div>
        <div class="row" style="gap:6px;">
          <van-field v-model="it.category" class="m-input grow" placeholder="分类/科目" />
          <van-field v-model="it.date" class="m-date" type="date" />
        </div>
        <div class="row mt8" style="gap:6px;">
          <div class="grow">
            <div class="muted" style="font-size:11px;margin-bottom:2px;">金额(元)</div>
            <van-field v-model="it.amount" type="number" class="m-input" @update:model-value="onDraftAmt(it)" />
          </div>
          <div style="width:92px;">
            <div class="muted" style="font-size:11px;margin-bottom:2px;">手续费</div>
            <van-field v-model="it.fee" type="number" class="m-input" />
          </div>
          <div style="width:86px;">
            <div class="muted" style="font-size:11px;margin-bottom:2px;">方向</div>
            <van-button size="small" block plain @click="it.direction = it.direction === 'income' ? 'expense' : 'income'">
              {{ it.direction === 'income' ? '收入' : '支出' }}
            </van-button>
          </div>
        </div>

        <div class="form-row mt8" style="padding:4px 0;">
          <span class="lbl">归属</span>
          <van-button
            size="mini"
            plain
            :disabled="it.nature === 'express_settle'"
            @click="openScopePick(it)"
          >{{ it.nature === 'express_settle' ? '公司总部(锁定)' : whLabel(it.warehouse_key) }}</van-button>
        </div>

        <div v-if="it.nature === 'amortize'" class="row" style="gap:6px;">
          <div class="grow">
            <div class="muted" style="font-size:11px;">摊销起月</div>
            <van-field v-model="it.amort_start_month" class="m-input" placeholder="YYYY-MM" />
          </div>
          <div class="grow">
            <div class="muted" style="font-size:11px;">摊销止月</div>
            <van-field v-model="it.amort_end_month" class="m-input" placeholder="YYYY-MM" />
          </div>
        </div>
        <div v-if="it.nature === 'labor_settle' || it.nature === 'express_settle'" class="row mt8" style="gap:6px;">
          <span class="muted">归属账月</span>
          <van-field v-model="it.settle_month" class="m-input grow" placeholder="YYYY-MM" />
        </div>

        <!-- 货款采购：可选商品 + 数量/单价三向联动 + 自动同步商品成本 -->
        <div v-if="it.nature === 'goods_purchase'" class="goods-box mt8">
          <div class="row" style="margin-bottom:6px;">
            <span class="muted bold">关联商品（可选）</span>
            <span class="grow" />
            <van-button size="mini" plain type="primary" @click="openProdPick(it)">
              {{ it.ref_product_name || '选择商品' }}
            </van-button>
            <van-icon v-if="it.ref_product_id || it.ref_product_name" name="cross" @click="clearProd(it)" />
          </div>
          <div class="row" style="gap:6px;">
            <div class="grow">
              <div class="muted" style="font-size:11px;">数量</div>
              <van-field v-model="it.quantity" type="number" class="m-input" placeholder="可选" @update:model-value="onDraftQty(it)" />
            </div>
            <div style="width:66px;">
              <div class="muted" style="font-size:11px;">单位</div>
              <van-field v-model="it.unit" class="m-input" placeholder="公斤" />
            </div>
            <div class="grow">
              <div class="muted" style="font-size:11px;">单价</div>
              <van-field v-model="it.unit_price" type="number" class="m-input" placeholder="可选" @update:model-value="onDraftPrice(it)" />
            </div>
          </div>
          <div v-if="it.ref_product_id || it.ref_product_name" class="form-row" style="padding:4px 0 0;">
            <span class="muted">
              同步更新商品成本
              <template v-if="num(it.matched_current_cost_du) > 0">
                （当前 {{ fmtMoney(it.matched_current_cost_du) }}/{{ it.matched_default_unit || it.unit || '单位' }}）
              </template>
            </span>
            <van-switch v-model="it.sync_product_cost" size="18" />
          </div>
        </div>

        <div class="row mt8" style="gap:6px;">
          <van-field v-model="it.counterparty" class="m-input" style="width:38%;" placeholder="往来方" />
          <van-field v-model="it.remark" class="m-input grow" placeholder="备注" />
        </div>
        <div v-if="it.nature === 'period_expense' || it.is_ad_spend" class="form-row" style="padding:4px 0 0;">
          <span class="muted">记为广告实际消耗（避免与充值重复计费）</span>
          <van-switch v-model="it.is_ad_spend" size="18" />
        </div>
      </div>

      <van-field v-model="rememberRule" class="m-input mt8" label="记住规则" placeholder="可选：如 张三货款归属芳谊仓" />
      <div class="row mt12" style="gap:8px;">
        <van-button block plain @click="clearAll">清空</van-button>
        <van-button block type="primary" :loading="saving" :disabled="!drafts.length" @click="confirmSave">
          确认入账（{{ drafts.length }}）
        </van-button>
      </div>
    </div>

    <!-- 选择归属范围 -->
    <van-popup v-model:show="showWhPick" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">选择默认归属</div>
        <div
          v-for="s in scopes"
          :key="s.key"
          class="picker-item"
          :class="{ on: defaultWh === s.key }"
          @click="defaultWh = s.key; showWhPick = false"
        >
          <span class="grow">{{ s.name }}</span>
          <van-tag plain>{{ s.key === 'hq' ? '总部' : '分仓' }}</van-tag>
        </div>
      </div>
    </van-popup>

    <van-popup v-model:show="showScopePick" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">选择条目归属</div>
        <div
          v-for="s in scopes"
          :key="s.key"
          class="picker-item"
          :class="{ on: scopeTarget && scopeTarget.warehouse_key === s.key }"
          @click="pickScope(s)"
        >
          <span class="grow">{{ s.name }}</span>
          <van-tag plain>{{ s.key === 'hq' ? '总部' : '分仓' }}</van-tag>
        </div>
      </div>
    </van-popup>

    <!-- 关联商品选择（管理账跨仓） -->
    <van-popup v-model:show="showProdPick" position="bottom" round :style="{ height: '75%' }">
      <div class="sheet-body">
        <div class="sheet-title">选择关联商品</div>
        <van-search v-model="prodKw" placeholder="搜索商品名 / 分仓 / 分类" />
        <div
          v-for="p in filteredProds"
          :key="`${p.warehouse_key}:${p.id}`"
          class="picker-item"
          @click="pickProd(p)"
        >
          <div class="grow">
            <div class="bold">{{ p.name }}</div>
            <div class="muted">
              {{ p.warehouse_name }} · {{ p.category || '—' }} · {{ p.default_unit || p.base_unit }}
              <template v-if="num(p.current_cost_du) > 0"> · 现价 {{ fmtMoney(p.current_cost_du) }}</template>
            </div>
          </div>
        </div>
        <div v-if="!filteredProds.length" class="empty">无匹配商品</div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, computed } from 'vue'
import { showToast, showImagePreview } from 'vant'
import api, { upload, assetUrl } from '../../api'
import { fmtMoney, num, todayStr } from '../../utils/format'

const props = defineProps({
  natures: { type: Array, default: () => [] },
  scopes: { type: Array, default: () => [] },
  products: { type: Array, default: () => [] },
})
const emit = defineEmits(['saved'])

const examples = [
  { label: '房租摊销', text: '今天付仓库房租18000元管3个月，2026-12到2027-02' },
  { label: '货款采购', text: '今天买了100公斤草莓番茄共450元，转账手续费1元' },
  { label: '广告充值', text: '给京东快车充值5000元' },
  { label: '快递结账', text: '结上月京东快递费12800元' },
]

const text = ref('')
const defaultWh = ref('hq')
const imgInput = ref(null)
const imgFile = ref(null)
const imgPreview = ref('')
const parsing = ref(false)
const saving = ref(false)
const parseRes = ref(null)
const drafts = ref([])
const rememberRule = ref('')

const showWhPick = ref(false)
const showScopePick = ref(false)
const scopeTarget = ref(null)
const showProdPick = ref(false)
const prodTarget = ref(null)
const prodKw = ref('')

const draftTotal = computed(() => drafts.value.reduce((s, it) => s + num(it.amount), 0))
const filteredProds = computed(() => {
  const s = (prodKw.value || '').trim().toLowerCase()
  const wh = prodTarget.value && prodTarget.value.warehouse_key && prodTarget.value.warehouse_key !== 'hq'
    ? prodTarget.value.warehouse_key : ''
  return props.products.filter((p) => {
    if (wh && p.warehouse_key !== wh) return false
    if (!s) return true
    return `${p.name} ${p.warehouse_name} ${p.category}`.toLowerCase().includes(s)
  }).slice(0, 80)
})

function whLabel(k) {
  const f = props.scopes.find((s) => s.key === k)
  return f ? f.name : (k === 'hq' ? '公司总部' : k || '公司总部')
}
function natureLabel(k) {
  const f = props.natures.find((n) => n.key === k)
  return f ? f.label : k
}
function naturePresets(k) {
  const f = props.natures.find((n) => n.key === k)
  return (f && f.presets) || []
}
function confType(c) {
  return c === 'green' ? 'success' : c === 'yellow' ? 'warning' : 'danger'
}
function pickImg() { imgInput.value && imgInput.value.click() }
function onImgPicked(e) {
  const f = e.target.files && e.target.files[0]
  e.target.value = ''
  if (!f) return
  imgFile.value = f
  if (imgPreview.value) URL.revokeObjectURL(imgPreview.value)
  imgPreview.value = URL.createObjectURL(f)
}
function clearImg() {
  if (imgPreview.value) URL.revokeObjectURL(imgPreview.value)
  imgFile.value = null
  imgPreview.value = ''
}
function previewImg(src) { showImagePreview({ images: [src] }) }

async function runParse() {
  if (!text.value.trim() && !imgFile.value) { showToast('请输入描述或选择图片'); return }
  parsing.value = true
  try {
    let res
    if (imgFile.value) {
      res = await upload('/api/ledger/ai-parse-image', imgFile.value, {
        text: text.value.trim(),
        default_warehouse_key: defaultWh.value === 'hq' ? '' : defaultWh.value,
      })
    } else {
      res = await api('/api/ledger/ai-parse', 'POST', {
        text: text.value.trim(),
        default_warehouse_key: defaultWh.value === 'hq' ? '' : defaultWh.value,
      })
    }
    parseRes.value = res
    drafts.value = (res.items || []).map((it) => ({
      ...it,
      date: it.date || todayStr(),
      amount: String(it.amount != null ? it.amount : 0),
      fee: String(it.fee != null ? it.fee : 0),
      quantity: num(it.quantity) > 0 ? String(it.quantity) : '',
      unit_price: num(it.unit_price) > 0 ? String(it.unit_price) : '',
      unit: it.unit || it.matched_default_unit || '',
      sync_product_cost: !!it.sync_product_cost,
      is_ad_spend: !!it.is_ad_spend,
      warehouse_key: it.warehouse_key || defaultWh.value || 'hq',
      scope_type: it.scope_type || (it.warehouse_key === 'hq' ? 'hq' : 'warehouse'),
      attachments: res.attachment_url ? [res.attachment_url] : (it.attachments || []),
    }))
    if (!drafts.value.length) showToast('未拆解出账目，请补充金额与事项')
  } catch (err) {
    showToast('识别失败：' + err.message)
  }
  parsing.value = false
}

function onNatureChange(it, n) {
  it.nature = n.key
  if (n.direction && n.direction !== 'both') it.direction = n.direction
  if (n.key === 'express_settle') { it.warehouse_key = 'hq'; it.scope_type = 'hq' }
}

function onDraftQty(it) {
  const q = num(it.quantity)
  const p = num(it.unit_price)
  const a = num(it.amount)
  if (q > 0 && p > 0) it.amount = (q * p).toFixed(2)
  else if (q > 0 && a > 0 && !p) it.unit_price = (a / q).toFixed(4).replace(/\.?0+$/, '')
}
function onDraftPrice(it) {
  const q = num(it.quantity)
  const p = num(it.unit_price)
  if (q > 0 && p > 0) it.amount = (q * p).toFixed(2)
}
function onDraftAmt(it) {
  const q = num(it.quantity)
  const a = num(it.amount)
  if (q > 0 && a > 0) it.unit_price = (a / q).toFixed(4).replace(/\.?0+$/, '')
}

function openScopePick(it) { scopeTarget.value = it; showScopePick.value = true }
function pickScope(s) {
  if (scopeTarget.value) {
    scopeTarget.value.warehouse_key = s.key
    scopeTarget.value.scope_type = s.scope_type || (s.key === 'hq' ? 'hq' : 'warehouse')
  }
  showScopePick.value = false
}

function openProdPick(it) { prodTarget.value = it; prodKw.value = ''; showProdPick.value = true }
function pickProd(p) {
  if (prodTarget.value) {
    prodTarget.value.ref_product_id = p.id
    prodTarget.value.ref_product_name = p.name
    prodTarget.value.matched_current_cost_du = p.current_cost_du
    prodTarget.value.matched_default_unit = p.default_unit || p.base_unit
    if (!prodTarget.value.unit) prodTarget.value.unit = p.default_unit || p.base_unit
    if (p.warehouse_key && (!prodTarget.value.warehouse_key || prodTarget.value.warehouse_key === 'hq')) {
      prodTarget.value.warehouse_key = p.warehouse_key
      prodTarget.value.scope_type = 'warehouse'
    }
    if (num(prodTarget.value.unit_price) > 0) prodTarget.value.sync_product_cost = true
  }
  showProdPick.value = false
}
function clearProd(it) {
  it.ref_product_id = null
  it.ref_product_name = ''
  it.sync_product_cost = false
  it.matched_current_cost_du = 0
  it.matched_default_unit = ''
}

function clearAll() {
  parseRes.value = null
  drafts.value = []
  rememberRule.value = ''
  text.value = ''
  clearImg()
}

async function confirmSave() {
  saving.value = true
  try {
    const items = drafts.value.map((it) => ({
      date: it.date || todayStr(),
      direction: it.direction || 'expense',
      nature: it.nature || 'period_expense',
      category: (it.category || natureLabel(it.nature)).trim(),
      amount: num(it.amount),
      fee: num(it.fee),
      scope_type: it.nature === 'express_settle' ? 'hq' : (it.scope_type || (it.warehouse_key === 'hq' ? 'hq' : 'warehouse')),
      warehouse_key: it.nature === 'express_settle' ? 'hq' : (it.warehouse_key || 'hq'),
      amort_start_month: it.amort_start_month || '',
      amort_end_month: it.amort_end_month || '',
      settle_month: it.settle_month || '',
      pay_status: it.pay_status || 'paid',
      ref_product_id: it.ref_product_id || null,
      ref_product_name: it.ref_product_name || '',
      quantity: num(it.quantity),
      unit: it.unit || '',
      unit_price: num(it.unit_price),
      sync_product_cost: !!it.sync_product_cost,
      counterparty: it.counterparty || '',
      remark: it.remark || '',
      attachments: it.attachments || [],
      is_ad_spend: !!it.is_ad_spend,
      source: 'ai_chat',
    }))
    const res = await api('/api/ledger/ai-confirm', 'POST', {
      items,
      remember_rule: rememberRule.value.trim(),
    })
    const cu = (res.cost_updates || []).filter((x) => x && x.updated)
    const msg = `已入账 ${res.created_count} 条` + (cu.length ? `，同步更新 ${cu.length} 个商品成本` : '')
      + ((res.created_ad_ids || []).length ? `，写入 ${res.created_ad_ids.length} 条广告消耗` : '')
    showToast(msg)
    clearAll()
    emit('saved')
  } catch (err) {
    showToast('入账失败：' + err.message)
  }
  saving.value = false
}
</script>

<style scoped>
.wh-sel-btn { max-width: 58vw; }
.draft-card {
  border: 1px solid var(--m-border);
  border-radius: 10px;
  padding: 10px;
  margin-top: 8px;
  background: var(--m-bg-soft);
}
.goods-box {
  border: 1px dashed var(--m-border);
  border-radius: 8px;
  padding: 8px;
  background: var(--m-card);
}
</style>
