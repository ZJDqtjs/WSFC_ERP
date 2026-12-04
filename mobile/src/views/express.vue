<template>
  <div class="sub-page">
    <van-nav-bar title="快递费规则" left-arrow fixed placeholder @click-left="goBack" />
    <div style="padding:12px;">
      <!-- 快递公司列表：每家一套计费规则，出库时可按单选择 -->
      <div class="card">
        <div class="card-title">
          <span class="grow">快递公司（{{ carriers.length }}）</span>
          <van-button size="mini" plain type="primary" icon="plus" @click="addCarrier">新增</van-button>
          <HelpTip
            title="快递费计算口径"
            text="出库按整单毛重（商品净重之和 + 0.1kg 箱重）自动算快递费并计入成本；默认用「默认快递」的规则，也可以在出库关联结算里按单换成其他快递公司。"
          />
        </div>

        <div v-if="!carriers.length" class="empty">暂无快递规则，点「新增」添加（如 京东快递 / 中通 / 顺丰）</div>
        <div v-for="c in carriers" :key="c.id" class="list-item">
          <div class="row">
            <span class="grow item-title">
              {{ c.name }}
              <van-tag v-if="c.id === defaultId" type="primary" plain style="margin-left:4px;">默认</van-tag>
            </span>
            <span class="bold">{{ fmtMoney(fee(c, 1)) }}/kg 起</span>
          </div>
          <div class="item-meta">{{ summary(c) }}<template v-if="c.note"> · {{ c.note }}</template></div>
          <div class="row" style="gap:8px;margin-top:6px;justify-content:flex-end;">
            <van-button size="mini" plain @click="editCarrier(c)">编辑</van-button>
            <van-button v-if="c.id !== defaultId" size="mini" plain type="primary" @click="setDefault(c)">设为默认</van-button>
            <van-button size="mini" plain type="danger" :disabled="carriers.length <= 1" @click="delCarrier(c)">删除</van-button>
          </div>
        </div>
      </div>

      <!-- 计费预览 -->
      <div class="card">
        <div class="card-title">计费预览（毛重 = 净重 + 0.1kg 箱重）</div>
        <div class="muted" style="margin-bottom:6px;">
          按「{{ previewName }}」的规则：{{ previewSummary }}
        </div>
        <div v-for="w in weights" :key="w" class="list-item">
          <div class="row">
            <span class="grow">毛重 {{ w }} kg</span>
            <span class="bold">{{ fmtMoney(fee(previewCfg, w)) }}</span>
          </div>
        </div>
      </div>
    </div>

    <!-- 编辑 / 新增一家快递公司 -->
    <van-popup v-model:show="editShow" position="bottom" round :style="{ maxHeight: '88%' }">
      <div class="sheet-body">
        <div class="sheet-title">{{ editing.id ? '编辑计费规则' : '新增快递公司' }}</div>

        <van-cell-group inset>
          <van-field v-model="editing.name" label="名称" placeholder="如 京东快递 / 中通" />
          <van-field v-model="editing.note" label="备注" placeholder="可留空" />
          <van-field label="计费方式">
            <template #input>
              <van-radio-group v-model="editing.mode" direction="horizontal">
                <van-radio name="tiered">首重 + 续重</van-radio>
                <van-radio name="flat">每 kg 单价</van-radio>
              </van-radio-group>
            </template>
          </van-field>
          <template v-if="editing.mode === 'tiered'">
            <van-field v-model="editing.first_kg_fee" type="number" label="1kg 以内" placeholder="首重，如 3.6">
              <template #button><span class="muted">元</span></template>
            </van-field>
            <van-field v-model="editing.per_extra_kg" type="number" label="每超 1kg" placeholder="续重，如 1">
              <template #button><span class="muted">元</span></template>
            </van-field>
            <van-field label="续重向上取整">
              <template #input><van-switch v-model="editing.round_up" size="20" /></template>
            </van-field>
          </template>
          <van-field v-else v-model="editing.rate_per_kg" type="number" label="每 1kg 单价" placeholder="如 3.6">
            <template #button><span class="muted">元</span></template>
          </van-field>
        </van-cell-group>

        <div class="muted" style="margin:8px 4px;">保存后实时生效；已出库单的成本不受影响。</div>

        <div class="row" style="gap:8px;margin-top:10px;">
          <van-button block plain @click="editShow = false">取消</van-button>
          <van-button block type="primary" :loading="saving" @click="saveCarrier">保存计费规则</van-button>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { showToast, showConfirmDialog } from 'vant'
import api from '../api'
import { fmtMoney, num } from '../utils/format'

const router = useRouter()
function goBack() {
  if (window.history.length > 1) router.back()
  else router.replace('/mine')
}

const weights = [1, 2, 3, 5, 10]
const carriers = ref([])      // [{id,name,mode,first_kg_fee,per_extra_kg,rate_per_kg,round_up,note}]
const defaultId = ref('')
const saving = ref(false)
const editShow = ref(false)
const editing = reactive({
  id: '', name: '', note: '', mode: 'tiered',
  first_kg_fee: 3.6, per_extra_kg: 1, rate_per_kg: 3.6, round_up: true,
})

/** 与后端 compute_express_fee 口径一致 */
function fee(c, w) {
  if (!c) return 0
  if (c.mode === 'flat') return Math.round(num(w) * num(c.rate_per_kg) * 100) / 100
  let over = Math.max(0, num(w) - 1)
  if (c.round_up && over > 0) over = Math.ceil(over)
  return Math.round((num(c.first_kg_fee) + over * num(c.per_extra_kg)) * 100) / 100
}
function summary(c) {
  return c.mode === 'flat'
    ? `每 kg ${fmtMoney(c.rate_per_kg)}`
    : `1kg 内 ${fmtMoney(c.first_kg_fee)} + 每超 1kg ${fmtMoney(c.per_extra_kg)}${c.round_up ? '（续重向上取整）' : ''}`
}

/** 预览用：编辑中的那家优先，否则默认快递 */
const previewCfg = computed(() => {
  if (editShow.value && editing.name) return editing
  return carriers.value.find((c) => c.id === defaultId.value) || carriers.value[0] || null
})
const previewName = computed(() => (previewCfg.value ? previewCfg.value.name : '—'))
const previewSummary = computed(() => (previewCfg.value ? summary(previewCfg.value) : '—'))

const doc = () => ({ default_carrier: defaultId.value || (carriers.value[0] || {}).id || '', carriers: carriers.value })

async function load() {
  try {
    const r = await api('/api/express/rule')
    carriers.value = r.carriers || []
    defaultId.value = r.default_carrier || (carriers.value[0] || {}).id || ''
  } catch (e) { showToast('加载规则失败：' + e.message) }
}

function addCarrier() {
  Object.assign(editing, {
    id: '', name: '', note: '', mode: 'tiered',
    first_kg_fee: 3.6, per_extra_kg: 1, rate_per_kg: 3.6, round_up: true,
  })
  editShow.value = true
}
function editCarrier(c) {
  Object.assign(editing, {
    id: c.id, name: c.name || '', note: c.note || '',
    mode: c.mode === 'flat' ? 'flat' : 'tiered',
    first_kg_fee: c.first_kg_fee ?? 3.6, per_extra_kg: c.per_extra_kg ?? 1,
    rate_per_kg: c.rate_per_kg ?? 3.6, round_up: !!c.round_up,
  })
  editShow.value = true
}

async function saveCarrier() {
  const name = (editing.name || '').trim()
  if (!name) { showToast('请填写快递公司名称'); return }
  const bad = editing.mode === 'tiered'
    ? [num(editing.first_kg_fee), num(editing.per_extra_kg)]
    : [num(editing.rate_per_kg)]
  if (bad.some((v) => !Number.isFinite(v) || v < 0)) { showToast('请填写正确的费用（≥ 0）'); return }

  const cfg = {
    id: editing.id || `c${Date.now().toString(36)}`,
    name,
    note: (editing.note || '').trim(),
    mode: editing.mode,
    first_kg_fee: num(editing.first_kg_fee),
    per_extra_kg: num(editing.per_extra_kg),
    rate_per_kg: num(editing.rate_per_kg),
    round_up: !!editing.round_up,
  }
  const list = carriers.value.map((c) => ({ ...c }))
  const i = list.findIndex((c) => c.id === cfg.id)
  if (i >= 0) list[i] = cfg
  else list.push(cfg)
  const def = defaultId.value || cfg.id
  saving.value = true
  try {
    const saved = await api('/api/express/rule', 'PUT', { default_carrier: def, carriers: list })
    carriers.value = saved.carriers || []
    defaultId.value = saved.default_carrier || ''
    editShow.value = false
    showToast('快递费规则已保存')
  } catch (e) { showToast('保存失败：' + e.message) }
  saving.value = false
}

async function setDefault(c) {
  try {
    const saved = await api('/api/express/rule', 'PUT', { default_carrier: c.id, carriers: carriers.value })
    carriers.value = saved.carriers || carriers.value
    defaultId.value = saved.default_carrier || c.id
    showToast(`已设为默认快递：${c.name}`)
  } catch (e) { showToast('设置失败：' + e.message) }
}

async function delCarrier(c) {
  if (carriers.value.length <= 1) { showToast('至少要保留一家快递公司'); return }
  try {
    await showConfirmDialog({ title: '删除快递公司', message: `确认删除「${c.name}」的计费规则？已出库单的成本不受影响。` })
  } catch (e) { return }
  const list = carriers.value.filter((x) => x.id !== c.id)
  try {
    const saved = await api('/api/express/rule', 'PUT', {
      default_carrier: defaultId.value === c.id ? (list[0] || {}).id || '' : defaultId.value,
      carriers: list,
    })
    carriers.value = saved.carriers || list
    defaultId.value = saved.default_carrier || ''
    showToast('已删除该快递公司')
  } catch (e) { showToast('删除失败：' + e.message) }
}

onMounted(load)
</script>

<style scoped>
.sub-page { min-height: 100vh; background: var(--m-bg); }
</style>
