<template>
  <div class="sub-page">
    <van-nav-bar title="快递费规则" left-arrow fixed placeholder @click-left="goBack" />
    <div style="padding:12px;">
      <!-- 快递公司列表 -->
      <div class="card">
        <div class="card-title">
          <span class="grow">快递公司（{{ carriers.length }}）</span>
          <van-button size="mini" plain type="primary" icon="plus" @click="addCarrier">新增</van-button>
          <HelpTip
            title="快递费计算口径"
            text="出库按整单毛重（商品净重之和 + 0.1kg 箱重）自动算快递费并计入成本；点击任一行即可切换编辑对应规则。"
          />
        </div>

        <div v-if="!carriers.length" class="empty">暂无快递规则，点「新增」添加（如 京东快递 / 中通 / 顺丰）</div>
        <div
          v-for="c in carriers"
          :key="c.id"
          class="list-item"
          :class="{ 'expr-active': c.id === editing.id && editShow }"
          @click="editCarrier(c)"
        >
          <div class="row">
            <span class="grow item-title">
              {{ c.name }}
              <van-tag v-if="c.id === defaultId" type="primary" plain style="margin-left:4px;">默认</van-tag>
              <van-tag plain style="margin-left:4px;">{{ expressModeLabel(c.mode) }}</van-tag>
            </span>
            <span class="bold mono">{{ fmtMoney(exprFee(c, 1)) }} /1kg</span>
          </div>
          <div class="item-meta">{{ expressCarrierSummary(c) }}<template v-if="c.note"> · {{ c.note }}</template></div>
          <div class="row" style="gap:8px;margin-top:6px;justify-content:flex-end;" @click.stop>
            <van-button size="mini" plain @click="editCarrier(c)">编辑</van-button>
            <van-button v-if="c.id !== defaultId" size="mini" plain type="primary" @click="setDefault(c)">设为默认</van-button>
            <van-button size="mini" plain type="danger" :disabled="carriers.length <= 1" @click="delCarrier(c)">删除</van-button>
          </div>
        </div>
      </div>

      <!-- 计费预览 + 任意净重试算 -->
      <div class="card">
        <div class="card-title">计费预览（毛重 = 净重 + 0.1kg 箱重）</div>
        <div class="muted" style="margin-bottom:8px;">
          按「{{ previewName }}」：{{ previewSummary }}
        </div>
        <div class="row" style="gap:6px;margin-bottom:10px;" v-if="previewCfg && previewCfg.mode === 'zone'">
          <span class="muted">目的区域</span>
          <select v-model="calcZone" class="m-input" style="flex:1;padding:6px 8px;border:1px solid var(--m-border);border-radius:8px;background:var(--m-bg-soft);">
            <option v-for="z in expressZones(previewCfg)" :key="z.name" :value="z.name">{{ z.name }}</option>
          </select>
        </div>
        <div class="row" style="gap:6px;margin-bottom:10px;">
          <span class="muted">试算净重</span>
          <van-field v-model="calcNetKg" type="number" class="m-input" style="width:100px;" placeholder="如 1.2" />
          <span class="muted">kg</span>
          <span v-if="calcOut" class="grow mono bold" style="text-align:right;color:var(--m-primary);">{{ calcOut }}</span>
        </div>
        <div class="preview-grid">
          <div v-for="w in previewWeights" :key="w" class="preview-cell">
            <span class="muted">毛重 {{ fmtNum(w) }}kg</span>
            <span class="bold mono">{{ fmtMoney(exprFee(previewCfg, w, calcZone)) }}</span>
          </div>
        </div>
      </div>
    </div>

    <!-- 编辑 / 新增弹层（按计费模式分块） -->
    <van-popup v-model:show="editShow" position="bottom" round :style="{ maxHeight: '90vh' }">
      <div class="sheet-body">
        <div class="sheet-title">{{ editing.id ? '编辑计费规则' : '新增快递公司' }}</div>

        <van-cell-group inset>
          <van-field v-model="editing.name" label="名称" placeholder="如 京东快递 / 中通" />
          <van-field v-model="editing.note" label="备注" placeholder="可留空" />
        </van-cell-group>

        <div class="seg mt8">
          <button type="button" class="seg-item" :class="{ active: editing.mode === 'tiered' }" @click="setMode('tiered')">首重 + 续重</button>
          <button type="button" class="seg-item" :class="{ active: editing.mode === 'steps' }" @click="setMode('steps')">分段阶梯</button>
          <button type="button" class="seg-item" :class="{ active: editing.mode === 'flat' }" @click="setMode('flat')">每 kg 单价</button>
          <button type="button" class="seg-item" :class="{ active: editing.mode === 'zone' }" @click="setMode('zone')">区域阶梯</button>
        </div>

        <!-- 首重块 -->
        <van-cell-group v-if="editing.mode === 'tiered'" inset title="首重规则">
          <van-field v-model="editing.first_kg" type="number" label="首重重量" placeholder="如 1 或 0.5">
            <template #button><span class="muted">kg</span></template>
          </van-field>
          <van-field v-model="editing.first_kg_fee" type="number" :label="`${fmtNum(num(editing.first_kg) || 1)}kg 内收费`" placeholder="如 3.6">
            <template #button><span class="muted">元</span></template>
          </van-field>
        </van-cell-group>

        <!-- 分段阶梯块 -->
        <div v-if="editing.mode === 'steps'" class="card" style="padding:10px;margin-bottom:10px;">
          <div class="row" style="margin-bottom:6px;">
            <span class="bold grow">分段阶梯</span>
            <van-button size="mini" plain @click="applyTierPreset">填常用预设</van-button>
            <van-button size="mini" plain type="primary" icon="plus" @click="addTier">加一档</van-button>
          </div>
          <div v-if="!editing.tiers.length" class="empty" style="padding:8px 0;">请添加阶梯档位或点「填常用预设」</div>
          <div v-for="(t, i) in editing.tiers" :key="i" class="row" style="gap:6px;margin-bottom:6px;">
            <span class="muted">≤</span>
            <van-field v-model="t.max_kg" type="number" class="m-input" style="width:76px;" placeholder="kg" />
            <span class="muted">kg →</span>
            <van-field v-model="t.fee" type="number" class="m-input grow" placeholder="元" />
            <span class="muted">元</span>
            <van-icon name="delete-o" color="var(--m-red)" size="18" @click="editing.tiers.splice(i, 1)" />
          </div>
        </div>

        <!-- 共用续重块（tiered & steps） -->
        <van-cell-group v-if="editing.mode === 'tiered' || editing.mode === 'steps'" inset :title="editing.mode === 'steps' ? '超过最高段后续重规则' : '续重规则'">
          <van-field v-model="editing.extra_step_kg" type="number" label="续重步长" placeholder="如 1 或 0.5">
            <template #button><span class="muted">kg</span></template>
          </van-field>
          <van-field v-model="editing.per_extra_kg" type="number" :label="`每超 ${fmtNum(num(editing.extra_step_kg) || 1)}kg`" placeholder="如 1">
            <template #button><span class="muted">元</span></template>
          </van-field>
          <van-cell title="续重向上取整">
            <template #right-icon><van-switch v-model="editing.round_up" size="20" /></template>
          </van-cell>
        </van-cell-group>

        <!-- 按重量单价块 -->
        <van-cell-group v-if="editing.mode === 'flat'" inset title="单价规则">
          <van-field v-model="editing.rate_per_kg" type="number" label="每 1kg 单价" placeholder="如 3.6">
            <template #button><span class="muted">元</span></template>
          </van-field>
        </van-cell-group>

        <!-- 区域阶梯块：按目的省份分区，每区一套重量分段价目表 -->
        <div v-if="editing.mode === 'zone'" class="card" style="padding:10px;margin-bottom:10px;">
          <div class="row" style="margin-bottom:6px;">
            <span class="bold grow">目的区域（{{ editing.zones.length }}）</span>
            <van-button size="mini" plain @click="applyZonePreset">圆通模板</van-button>
            <van-button size="mini" plain type="primary" icon="plus" @click="addZone">加区域</van-button>
          </div>
          <div v-if="!editing.zones.length" class="empty" style="padding:8px 0;">请添加目的区域，或点「圆通模板」填入</div>
          <div v-for="(z, zi) in editing.zones" :key="zi" class="card" style="padding:8px;margin-bottom:8px;background:var(--m-bg-soft);">
            <div class="row" style="gap:6px;margin-bottom:4px;">
              <van-field v-model="z.name" class="m-input grow" placeholder="区域名如 普通地区 / 北上深" />
              <van-icon name="delete-o" color="var(--m-red)" size="18" @click="editing.zones.splice(zi, 1)" />
            </div>
            <van-field v-model="z.provinces" class="m-input" label="省份" placeholder="如 北京、上海、广东" />
            <div class="row" style="margin:6px 0 4px;">
              <span class="muted grow">重量分段</span>
              <van-button size="mini" plain @click="addZoneTier(z)">＋ 重量段</van-button>
            </div>
            <div v-for="(t, ti) in z.tiers" :key="ti" class="row" style="gap:4px;margin-bottom:4px;">
              <span class="muted">≤</span>
              <van-field v-model="t.max_kg" type="number" class="m-input" style="width:64px;" placeholder="kg" />
              <span class="muted">kg →</span>
              <van-field v-model="t.fee" type="number" class="m-input grow" placeholder="元" />
              <van-icon name="delete-o" color="var(--m-red)" size="16" @click="z.tiers.splice(ti, 1)" />
            </div>
            <div class="row" style="gap:6px;margin-top:4px;flex-wrap:wrap;">
              <select v-model="z.over_mode" class="m-input" style="padding:5px 6px;border:1px solid var(--m-border);border-radius:6px;background:#fff;font-size:12px;">
                <option value="per_kg">超重按 重量×单价</option>
                <option value="step">超重按 每续Nkg加收</option>
              </select>
              <span class="muted">单价</span>
              <van-field v-model="z.over_price" type="number" class="m-input" style="width:64px;" placeholder="元" />
              <template v-if="z.over_mode === 'step'">
                <span class="muted">每续</span>
                <van-field v-model="z.over_step_kg" type="number" class="m-input" style="width:56px;" placeholder="kg" />
                <span class="muted">kg</span>
              </template>
            </div>
          </div>
        </div>

        <!-- 所有模式共用：面单费与计泡系数 -->
        <van-cell-group inset title="附加费与计泡">
          <van-field v-model="editing.label_fee" type="number" label="每单面单费" placeholder="如 4.15；不加收填 0">
            <template #button><span class="muted">元/单</span></template>
          </van-field>
          <van-field v-model="editing.vol_divisor" type="number" label="计泡系数" placeholder="如 8000；0 = 不计泡">
            <template #button><span class="muted">÷cm³</span></template>
          </van-field>
        </van-cell-group>

        <div class="muted" style="margin:8px 4px;">
          预览：{{ expressCarrierSummary(normalizedEditing) }} · 保存后实时生效，不影响已出库历史单。
        </div>

        <div class="sheet-foot">
          <van-button block plain @click="editShow = false">取消</van-button>
          <van-button block type="primary" :loading="saving" @click="saveCarrier">保存计费规则</van-button>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import { showToast, showConfirmDialog } from 'vant'
import api from '../api'
import { fmtMoney, fmtNum, num } from '../utils/format'
import { exprFee, expressNormTiers, expressNormZones, expressCarrierSummary, expressModeLabel } from '../utils/express'

const router = useRouter()
function goBack() {
  if (window.history.length > 1) router.back()
  else router.replace('/mine')
}

const carriers = ref([])
const defaultId = ref('')
const saving = ref(false)
const editShow = ref(false)
const calcNetKg = ref('')
const calcZone = ref('')

function expressZones(cfg) {
  return expressNormZones(cfg && cfg.zones)
}

const editing = reactive({
  id: '',
  name: '',
  note: '',
  mode: 'tiered',
  first_kg: 1,
  first_kg_fee: 3.6,
  extra_step_kg: 1,
  per_extra_kg: 1,
  tiers: [],
  rate_per_kg: 3.6,
  round_up: true,
  zones: [],
  label_fee: 0,
  vol_divisor: 0,
})

const normalizedEditing = computed(() => ({
  id: editing.id || '',
  name: (editing.name || '').trim(),
  note: (editing.note || '').trim(),
  mode: editing.mode,
  first_kg: num(editing.first_kg) > 0 ? num(editing.first_kg) : 1,
  first_kg_fee: num(editing.first_kg_fee),
  extra_step_kg: num(editing.extra_step_kg) > 0 ? num(editing.extra_step_kg) : 1,
  per_extra_kg: num(editing.per_extra_kg),
  tiers: expressNormTiers(editing.tiers),
  rate_per_kg: num(editing.rate_per_kg),
  round_up: editing.round_up !== false,
  zones: expressNormZones(editing.zones),
  label_fee: Math.max(0, num(editing.label_fee)),
  vol_divisor: Math.max(0, num(editing.vol_divisor)),
}))

const previewCfg = computed(() => {
  if (editShow.value) return normalizedEditing.value
  return carriers.value.find((c) => c.id === defaultId.value) || carriers.value[0] || null
})
const previewName = computed(() => (previewCfg.value ? previewCfg.value.name || '未命名' : '—'))
const previewSummary = computed(() => (previewCfg.value ? expressCarrierSummary(previewCfg.value) : '—'))

watch(previewCfg, (cfg) => {
  const zs = expressZones(cfg)
  if (!zs.some((z) => z.name === calcZone.value)) calcZone.value = (zs[0] || {}).name || ''
}, { immediate: true })

const previewWeights = computed(() => {
  const cfg = previewCfg.value
  const wSet = new Set([0.5, 1, 1.5, 2, 3, 5, 10])
  if (cfg) {
    if (cfg.mode === 'tiered' && num(cfg.first_kg) > 0) {
      wSet.add(num(cfg.first_kg))
      wSet.add(Math.round((num(cfg.first_kg) + (num(cfg.extra_step_kg) || 1)) * 1000) / 1000)
    } else if (cfg.mode === 'steps' && Array.isArray(cfg.tiers)) {
      const tiers = expressNormTiers(cfg.tiers)
      tiers.forEach((t) => wSet.add(t.max_kg))
      if (tiers.length) {
        wSet.add(Math.round((tiers[tiers.length - 1].max_kg + (num(cfg.extra_step_kg) || 1)) * 1000) / 1000)
      }
    } else if (cfg.mode === 'zone') {
      expressZones(cfg).forEach((z) => z.tiers.forEach((t) => { if (t.max_kg <= 20) wSet.add(t.max_kg) }))
      wSet.add(6)
    }
  }
  return [...wSet].filter((v) => v > 0).sort((a, b) => a - b).slice(0, 9)
})

const calcOut = computed(() => {
  if (!previewCfg.value) return ''
  const raw = String(calcNetKg.value || '').trim()
  const net = parseFloat(raw)
  if (raw === '' || !Number.isFinite(net) || net < 0) return ''
  const gross = Math.round((net + 0.1) * 1000) / 1000
  const zoneTxt = previewCfg.value.mode === 'zone' && calcZone.value ? ` · ${calcZone.value}` : ''
  return `毛重 ${fmtNum(gross)}kg${zoneTxt} → ${fmtMoney(exprFee(previewCfg.value, gross, calcZone.value))}`
})

async function load() {
  try {
    const r = await api('/api/express/rule')
    carriers.value = r.carriers || []
    defaultId.value = r.default_carrier || (carriers.value[0] || {}).id || ''
  } catch (e) { showToast('加载规则失败：' + e.message) }
}

function setMode(m) {
  editing.mode = m
  if (m === 'steps' && !editing.tiers.length) {
    const fk = num(editing.first_kg) || 1
    const ff = num(editing.first_kg_fee) || 3.6
    const step = num(editing.extra_step_kg) || 1
    const ex = num(editing.per_extra_kg) || 1
    editing.tiers = fk < 1
      ? [{ max_kg: fk, fee: ff }, { max_kg: 1, fee: +(ff + ex).toFixed(2) }, { max_kg: 3, fee: +(ff + ex * 3).toFixed(2) }]
      : [{ max_kg: fk, fee: ff }, { max_kg: +(fk + step).toFixed(2), fee: +(ff + ex).toFixed(2) }]
  }
}

function addTier() {
  const existing = editing.tiers.map((t) => num(t.max_kg)).filter((v) => v > 0)
  const last = existing.length ? Math.max(...existing) : 0
  editing.tiers.push({ max_kg: last === 0 ? 0.5 : (last < 1 ? 1 : last + 1), fee: '' })
}
function applyTierPreset() {
  editing.tiers = [
    { max_kg: 0.5, fee: 2.5 },
    { max_kg: 1, fee: 3 },
    { max_kg: 2, fee: 4 },
    { max_kg: 3, fee: 5 },
  ]
  if (!(num(editing.extra_step_kg) > 0)) editing.extra_step_kg = 1
}

function addZone() {
  editing.zones.push({
    name: '', provinces: '', tiers: [],
    over_mode: 'per_kg', over_step_kg: 1, over_price: 2,
  })
}
function addZoneTier(z) {
  const existing = (z.tiers || []).map((t) => num(t.max_kg)).filter((v) => v > 0)
  const last = existing.length ? Math.max(...existing) : 0
  z.tiers.push({ max_kg: last === 0 ? 1 : (last < 3 ? last + 1 : last + 2), fee: '' })
}
function applyZonePreset() {
  editing.zones = [
    { name: '普通地区', provinces: '天津、重庆、河北、山西、江苏、浙江、安徽、福建、江西、山东、河南、湖北、湖南、广西、四川、贵州、云南、陕西、台湾、香港、澳门',
      tiers: [{ max_kg: 1, fee: 1.6 }, { max_kg: 2, fee: 2.25 }, { max_kg: 3, fee: 2.7 }, { max_kg: 5, fee: 3.9 }],
      over_mode: 'per_kg', over_step_kg: 1, over_price: 2 },
    { name: '北上深', provinces: '北京、上海、广东',
      tiers: [{ max_kg: 1, fee: 2.6 }, { max_kg: 2, fee: 3.25 }, { max_kg: 3, fee: 3.7 }, { max_kg: 5, fee: 5.7 }],
      over_mode: 'per_kg', over_step_kg: 1, over_price: 2.5 },
    { name: '东三省', provinces: '辽宁、吉林、黑龙江',
      tiers: [{ max_kg: 1, fee: 2.6 }, { max_kg: 2, fee: 3.25 }, { max_kg: 3, fee: 3.7 }, { max_kg: 5, fee: 5.7 }],
      over_mode: 'per_kg', over_step_kg: 1, over_price: 2.5 },
    { name: '西北、海南', provinces: '海南、甘肃、青海、宁夏',
      tiers: [{ max_kg: 1, fee: 3 }, { max_kg: 2, fee: 4 }, { max_kg: 3, fee: 5 }, { max_kg: 5, fee: 8 }],
      over_mode: 'per_kg', over_step_kg: 1, over_price: 3.5 },
    { name: '内蒙', provinces: '内蒙古',
      tiers: [{ max_kg: 1, fee: 6 }], over_mode: 'step', over_step_kg: 1, over_price: 6 },
    { name: '偏远地区', provinces: '西藏、新疆',
      tiers: [{ max_kg: 1, fee: 14 }], over_mode: 'step', over_step_kg: 1, over_price: 14 },
  ]
  if (!(num(editing.label_fee) > 0)) editing.label_fee = 4.15
  if (!(num(editing.vol_divisor) > 0)) editing.vol_divisor = 8000
}

function addCarrier() {
  Object.assign(editing, {
    id: '', name: '', note: '', mode: 'tiered',
    first_kg: 1, first_kg_fee: 3.6, extra_step_kg: 1, per_extra_kg: 1,
    tiers: [], rate_per_kg: 3.6, round_up: true,
    zones: [], label_fee: 0, vol_divisor: 0,
  })
  editShow.value = true
}
function editCarrier(c) {
  Object.assign(editing, {
    id: c.id,
    name: c.name || '',
    note: c.note || '',
    mode: ['tiered', 'steps', 'flat', 'zone'].includes(c.mode) ? c.mode : 'tiered',
    first_kg: num(c.first_kg) > 0 ? c.first_kg : 1,
    first_kg_fee: c.first_kg_fee ?? 3.6,
    extra_step_kg: num(c.extra_step_kg) > 0 ? c.extra_step_kg : 1,
    per_extra_kg: c.per_extra_kg ?? 1,
    tiers: Array.isArray(c.tiers) ? c.tiers.map((t) => ({ max_kg: t.max_kg, fee: t.fee })) : [],
    rate_per_kg: c.rate_per_kg ?? 3.6,
    round_up: c.round_up !== false,
    zones: Array.isArray(c.zones) ? c.zones.map((z) => ({
      name: z.name || '',
      provinces: Array.isArray(z.provinces) ? z.provinces.join('、') : String(z.provinces || ''),
      tiers: Array.isArray(z.tiers) ? z.tiers.map((t) => ({ max_kg: t.max_kg, fee: t.fee })) : [],
      over_mode: z.over_mode === 'step' ? 'step' : 'per_kg',
      over_step_kg: num(z.over_step_kg) > 0 ? z.over_step_kg : 1,
      over_price: z.over_price ?? 0,
    })) : [],
    label_fee: num(c.label_fee) > 0 ? c.label_fee : 0,
    vol_divisor: num(c.vol_divisor) > 0 ? c.vol_divisor : 0,
  })
  editShow.value = true
}

async function saveCarrier() {
  const cfg = normalizedEditing.value
  if (!cfg.name) { showToast('请填写快递公司名称'); return }
  if (cfg.mode === 'steps' && !cfg.tiers.length) { showToast('分段阶梯模式请至少填写一个档位'); return }
  if (cfg.mode === 'zone') {
    if (!cfg.zones.length) { showToast('区域阶梯模式请至少添加一个目的区域'); return }
    const names = new Set()
    for (const z of cfg.zones) {
      if (!z.name) { showToast('区域名称不能为空'); return }
      if (names.has(z.name)) { showToast(`区域名称「${z.name}」重复`); return }
      names.add(z.name)
      if (!z.tiers.length && !(z.over_price > 0)) { showToast(`区域「${z.name}」请填写重量段或超重单价`); return }
    }
  }
  const id = cfg.id || `c${Date.now().toString(36)}`
  const full = { ...cfg, id }
  const list = carriers.value.map((c) => ({ ...c }))
  const i = list.findIndex((c) => c.id === id)
  if (i >= 0) list[i] = { ...list[i], ...full }
  else list.push(full)
  const def = defaultId.value || id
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
.expr-active { background: var(--m-primary-light); border-radius: 8px; padding: 10px 8px; }
.preview-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 6px; }
.preview-cell {
  display: flex; align-items: center; justify-content: space-between;
  padding: 6px 10px; border-radius: 8px;
  background: var(--m-bg-soft); border: 1px solid var(--m-border);
  font-size: 12.5px;
}
</style>
