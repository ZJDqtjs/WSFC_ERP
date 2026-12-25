<template>
  <div class="sub-page">
    <van-nav-bar title="广告利润" left-arrow fixed placeholder @click-left="goBack" />
    <div style="padding:12px;">
      <!-- 紧凑筛选卡 -->
      <div class="card">
        <div class="row wrap" style="gap:6px;">
          <van-field v-model="df" type="date" class="m-date" />
          <van-field v-model="dt" type="date" class="m-date" />
          <van-button size="small" type="primary" @click="quickKey = ''; load()">查询</van-button>
          <van-button size="small" plain icon="replay" :loading="loading" @click="load(true)" />
        </div>
        <div class="chip-row mt8">
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'yesterday' }" @click="quick('yesterday')">昨天</button>
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'today' }" @click="quick('today')">今天</button>
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'month' }" @click="quick('month')">本月</button>
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'lastmonth' }" @click="quick('lastmonth')">上月</button>
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'all' }" @click="quick('all')">全部</button>
          <span class="grow"></span>
          <button type="button" class="chip-btn" :class="{ active: scope === 'all' }" @click="setScope('all')">全仓</button>
          <button type="button" class="chip-btn" :class="{ active: scope === 'one' }" @click="setScope('one')">单仓</button>
        </div>
        <div v-if="scope === 'one' && whOptions.length" class="row mt8" style="gap:6px;">
          <span class="muted">选择分仓</span>
          <select v-model="selectedWh" class="pick grow" @change="load()">
            <option value="">当前分仓</option>
            <option v-for="w in whOptions" :key="w.key" :value="w.key">{{ w.name }}</option>
          </select>
        </div>
        <div class="row mt8" style="justify-content:space-between;">
          <span class="muted" style="display:inline-flex;align-items:center;">排除其他收支 <HelpTip title="口径说明" :text="rangeHint || '与财务报表口径一致，排除零散其他收支。'" /></span>
          <div class="row" style="gap:8px;">
            <van-button size="mini" plain type="primary" :loading="backfilling" @click="startBackfill">补抓缺失</van-button>
            <van-switch v-model="excludeOther" size="18" @update:model-value="onExcludeChange" />
          </div>
        </div>
        <div v-if="backfillMsg" class="alert warn" style="margin-top:6px;">{{ backfillMsg }}</div>
      </div>

      <!-- 主口径切换 -->
      <div class="seg">
        <div class="seg-item" :class="{ active: view === 'overview' }" @click="view = 'overview'">财务口径</div>
        <div class="seg-item" :class="{ active: view === 'whin' }" @click="view = 'whin'">入仓台账</div>
        <div class="seg-item" :class="{ active: view === 'sku' }" @click="view = 'sku'">成交 · SKU</div>
      </div>

      <!-- 财务口径：与财务报表同一套账，含入仓台账备货结算 -->
      <div v-if="view === 'overview'" class="card">
        <div class="card-title">
          <span class="grow">利润表 · 财务口径</span>
          <span class="muted" style="font-size:11px;font-weight:400;">{{ generatedAt }}</span>
        </div>
        <div v-if="loading" class="empty">加载中…</div>
        <template v-else>
          <div class="stat-grid cols2">
            <div class="stat accent"><div class="label">{{ pre }}销售收入</div><div class="value">{{ fmtMoney(erp.revenue) }}</div><div class="sub">{{ erp.order_count || 0 }} 单</div></div>
            <div class="stat success"><div class="label">{{ pre }}毛利（广告前）</div><div class="value">{{ fmtMoney(profit.gross_before_ads) }}</div><div class="sub">毛利率 {{ pctOf(profit.gross_before_ads) }}</div></div>
            <div class="stat danger"><div class="label">CPS 花费</div><div class="value">{{ fmtMoney(profit.cps_total) }}</div><div class="sub">{{ cpsSource }}</div></div>
            <div class="stat danger"><div class="label">京准通花费</div><div class="value">{{ fmtMoney(profit.jzt_total) }}</div><div class="sub">投放花费</div></div>
            <div class="stat warn"><div class="label">广告费合计</div><div class="value">{{ fmtMoney(profit.ads_total) }}</div><div class="sub">占收入 {{ pctOf(profit.ads_total) }}</div></div>
            <div class="stat" :class="num(profit.gross_after_ads) >= 0 ? 'success' : 'danger'">
              <div class="label">{{ pre }}毛利（广告后）</div>
              <div class="value">{{ fmtMoney(profit.gross_after_ads) }}</div>
              <div class="sub">毛利 − 广告费</div>
            </div>
            <div class="stat danger"><div class="label">{{ pre }}净利（广告前）</div><div class="value">{{ fmtMoney(profit.net_before_ads) }}</div><div class="sub">净利率 {{ pctOf(profit.net_before_ads) }}</div></div>
            <div class="stat" :class="num(profit.net_after_ads) >= 0 ? 'success' : 'danger'">
              <div class="label">{{ pre }}净利（广告后）</div>
              <div class="value">{{ fmtMoney(profit.net_after_ads) }}</div>
              <div class="sub">净利率 {{ pctOf(profit.net_after_ads) }}</div>
            </div>
          </div>
          <div v-if="warnings.length" class="alert warn" style="margin-top:8px;">
            <div v-for="(w, i) in warnings" :key="i">⚠ {{ w }}</div>
          </div>
          <div v-if="!(summary.ads || {}).service_ok && summary.generated_at" class="alert warn" style="margin-top:8px;">
            ⚠ 广告数据读取异常，广告费按 0 计入
          </div>
        </template>
      </div>

      <!-- 利润桥 -->
      <div v-if="view === 'overview'" class="card">
        <div class="card-title">
          利润表明细 · 财务口径
          <HelpTip title="财务口径说明" text="与「财务报表」同一套口径，本页只额外扣减广告费；已含入仓台账备货结算。" />
        </div>
        <div v-for="b in bridge" :key="b.name" class="bridge-row">
          <span class="grow" :class="{ bold: b.bold }">{{ b.name }}</span>
          <span class="mono" :class="[b.bold ? 'bold' : '', num(b.value) >= 0 ? 'down' : 'up']">{{ fmtMoney(b.value) }}</span>
          <span class="muted mono" style="width:64px;text-align:right;">{{ pctOf(b.value) }}</span>
        </div>
      </div>

      <!-- 按店铺账号 -->
      <div v-if="view === 'overview'" class="card">
        <div class="card-title">
          按店铺账号广告费
          <HelpTip title="广告费缓存说明" text="来自挂载服务「花费一览」本地缓存，按账号+区间整段读取；所选区间存在缺口日期时不计入广告费，请到挂载服务补抓。" />
        </div>
        <div v-if="!accounts.length" class="empty">所选区间没有可用的花费缓存</div>
        <div v-for="a in accounts" :key="a.label" class="list-item">
          <div class="row">
            <span class="grow bold">{{ a.label }}</span>
            <span class="bold up">{{ fmtMoney(a.total) }}</span>
          </div>
          <div class="item-meta">CPS {{ fmtMoney(a.cps) }} · 京准通 {{ fmtMoney(a.jzt) }} · 覆盖 {{ a.covered }} 天</div>
          <div v-if="a.gaps" class="item-meta" style="color:var(--m-amber);">缺口：{{ a.gaps }}</div>
        </div>
      </div>

      <!-- 入仓台账 -->
      <div v-if="view === 'whin'" class="card">
        <div class="card-title">
          入仓台账（备货结算）
          <HelpTip title="入仓台账口径" text="备货入仓结算口径，已计入财务口径，非京东实际成交；同一批货不会在成交口径重复计入。" />
        </div>
        <div v-if="loading" class="empty">加载中…</div>
        <template v-else>
          <div class="stat-grid cols2">
            <div class="stat accent"><div class="label">入仓收入</div><div class="value">{{ fmtMoney(whIn.revenue) }}</div></div>
            <div class="stat warn"><div class="label">入仓成本</div><div class="value">{{ fmtMoney(whIn.cogs) }}</div></div>
            <div class="stat success"><div class="label">入仓毛利</div><div class="value">{{ fmtMoney(whIn.gross) }}</div></div>
            <div class="stat"><div class="label">入仓单数</div><div class="value">{{ whIn.count || 0 }}</div><div class="sub">{{ fmtNum(whIn.qty) }} 袋</div></div>
          </div>
          <div v-if="!whRows.length" class="empty">所选区间没有入仓台账</div>
          <div v-for="(r, i) in whRows" :key="i" class="list-item">
            <div class="row">
              <span class="grow bold">{{ r.name || '—' }}</span>
              <span class="muted mono">{{ fmtNum(r.qty) }}{{ r.unit || '' }}</span>
            </div>
            <div class="item-meta mono">收入 {{ fmtMoney(r.revenue) }} · 成本 {{ fmtMoney(r.cogs) }} · 毛利 {{ fmtMoney(r.gross) }}</div>
          </div>
        </template>
      </div>

      <!-- 成交口径 -->
      <div v-if="view === 'sku'" class="card">
        <div class="card-title">
          利润表 · 成交口径
          <HelpTip title="成交口径说明" text="ERP 出库销售 + 入仓品京东实际成交，不含入仓备货台账，合计对应下方 SKU 明细。" />
        </div>
        <div v-if="skuLoading" class="empty">按 SKU 加载中…</div>
        <template v-else>
          <div v-for="b in dealRows" :key="b.name" class="bridge-row">
            <span class="grow" :class="{ bold: b.bold }">{{ b.name }}</span>
            <span class="mono" :class="{ bold: b.bold }">{{ fmtMoney(b.value) }}</span>
          </div>
          <div class="card-title" style="margin-top:12px;">与经营汇总对账（差额来源）</div>
          <p v-for="warning in (sku?.basis_bridge?.profit_cache_warnings || [])" :key="warning" class="muted">{{ warning }}</p>
          <p v-if="sku?.basis_bridge?.overlap_warehouse_skus" class="muted">部分入仓 SKU 与 ERP 编码重叠，成交明细优先使用 ERP，需核对归属。</p>
          <div v-if="sku?.basis_bridge?.catalog_audit" class="muted">
            <p>全仓未建档成交 SKU {{ sku.basis_bridge.catalog_audit.totals.no_catalog.count }} 个，毛利 {{ fmtMoney(sku.basis_bridge.catalog_audit.totals.no_catalog.gross) }}，未计入入仓成交。</p>
            <details><summary>查看待核对 SKU（前 50 项）</summary>
              <div v-for="r in sku.basis_bridge.catalog_audit.review_rows" :key="r.sku" class="list-item">{{ r.sku }} · {{ r.name }} · {{ r.reason === 'overlap' ? '编码重叠' : '未建档' }} · {{ fmtMoney(r.gross) }}</div>
            </details>
          </div>
          <div v-for="b in reconRows" :key="b.name" class="bridge-row">
            <span class="grow">{{ b.name }}</span>
            <span class="mono">{{ fmtMoney(b.value) }}</span>
          </div>
        </template>
      </div>

      <!-- 按 SKU 明细（成交口径） -->
      <div v-if="view === 'sku'" class="card">
        <div class="card-title">SKU 明细 · 成交口径</div>
        <div class="muted" style="font-size:12px;line-height:1.5;">{{ skuStat }}</div>

        <div class="row wrap" style="gap:8px;align-items:center;margin:10px 0 6px;">
          <select v-model="skuSort" class="pick">
            <option value="ads">按广告费</option>
            <option value="revenue">按销售额</option>
            <option value="gross">按广告前毛利</option>
            <option value="gross_after">按广告后毛利</option>
          </select>
          <van-switch v-model="splitCode" size="18" @update:model-value="onSplitChange" />
          <span class="muted" style="font-size:12px;">按京东SKU拆行</span>
          <van-switch v-model="onlyAds" size="18" />
          <span class="muted" style="font-size:12px;">有广告</span>
          <van-switch v-model="onlyLoss" size="18" />
          <span class="muted" style="font-size:12px;">仅亏损</span>
        </div>
        <div v-if="splitCode" class="alert warn" style="margin-bottom:6px;">
          已启用按京东 SKU 拆行：多编码商品按各 SKU 单独核对销量与广告费，总计与合并口径一致。
        </div>
        <van-search v-model="skuKw" placeholder="搜索 SKU / 商品名 / 状态标签" shape="round" />

        <div v-if="skuLoading" class="empty">按 SKU 加载中…</div>
        <template v-else>
          <div v-if="!skuShown.length" class="empty">
            {{ skuKw || onlyAds ? '没有符合条件的 SKU' : '所选区间没有可用的 SKU 数据' }}
          </div>
          <div v-for="r in skuShown" :key="r.source + '-' + r.sku + '-' + r.name" class="sku-item">
            <div class="row">
              <span class="grow sku-name">{{ r.name || '—' }}</span>
              <van-tag v-if="r.source === 'profit'" type="warning" plain>入仓品</van-tag>
              <van-tag v-else-if="r.ad_only && r.is_warehouse_in" type="warning" plain>入仓品无利润缓存</van-tag>
              <van-tag v-else-if="r.ad_only && r.unknown" type="danger" plain>未匹配 ERP</van-tag>
              <van-tag v-else-if="r.ad_only" type="warning" plain>有资料 · 无成交</van-tag>
              <van-tag v-else-if="r.no_code" plain>未填编码</van-tag>
            </div>
            <div class="item-meta mono">{{ r.sku || '—' }}{{ r.qty ? ` · ${fmtNum(r.qty)}${r.unit || ''}` : '' }}</div>
            <div class="sku-metrics">
              <span>销售额 <b>{{ fmtMoney(r.revenue) }}</b></span>
              <span>广告前毛利 <b>{{ fmtMoney(r.gross_before) }}</b></span>
              <span>CPS <b>{{ fmtMoney(r.cps) }}</b></span>
              <span>京准通 <b>{{ fmtMoney(r.jzt) }}</b></span>
              <span>广告费 <b>{{ fmtMoney(r.ads_total) }}</b></span>
              <span>广告后 <b :class="num(r.gross_after) >= 0 ? 'down' : 'up'">{{ fmtMoney(r.gross_after) }}</b></span>
              <span class="muted">
                毛利率 {{ r.gp_rate == null ? (num(r.revenue) ? ((num(r.gross_after) / num(r.revenue)) * 100).toFixed(1) + '%' : '—') : (num(r.gp_rate) * 100).toFixed(1) + '%' }}
                · 费率 {{ r.ad_rate == null ? '—' : (num(r.ad_rate) * 100).toFixed(1) + '%' }}
                · ROI {{ r.roi == null ? '—' : num(r.roi).toFixed(2) }}
                · 毛利/广告 {{ num(r.ads_total) > 0 ? (num(r.gross_before) / num(r.ads_total)).toFixed(2) : '—' }}
              </span>
            </div>
          </div>

          <div v-if="skuRows.length" class="sku-total">
            <div class="row">
              <span class="grow bold">筛选合计 {{ skuRows.length }} 个 SKU</span>
              <span class="bold">{{ fmtMoney(skuFilteredTotals.ads) }}</span>
            </div>
            <div class="muted" style="font-size:12px;line-height:1.5;">
              销售额 {{ fmtMoney(skuFilteredTotals.rev) }}
              · 广告前毛利 {{ fmtMoney(skuFilteredTotals.gross) }}
              · 广告费 {{ fmtMoney(skuFilteredTotals.ads) }}
              · 广告后 {{ fmtMoney(skuFilteredTotals.after) }}
            </div>
            <div v-if="num(skuTotals.warehouse_sku_count)" class="muted" style="font-size:12px;line-height:1.5;">
              其中入仓品 {{ skuTotals.warehouse_sku_count }} 个 · 成交 {{ fmtNum(skuTotals.warehouse_qty) }} 件
              · 销售额 {{ fmtMoney(skuTotals.warehouse_revenue) }}
              · 毛利 {{ fmtMoney(skuTotals.warehouse_gross) }}
              · 广告费 {{ fmtMoney(skuTotals.warehouse_ads) }}
              · 广告后 {{ fmtMoney(skuTotals.warehouse_net) }}
            </div>
          </div>
          <van-button
            v-if="skuRows.length > SKU_LIMIT && !skuFull"
            block
            size="small"
            plain
            style="margin-top:8px;"
            @click="skuFull = true"
          >显示全部（共 {{ skuRows.length }} 条）</van-button>
        </template>

        <div class="muted" style="font-size:12px;margin-top:8px;line-height:1.5;">
          广告花费按缓存段整段读取后按 SKU 汇总；ERP 商品编码需填京东 skuId 才能匹配。入仓品的成交件数与毛利取 jdfenxi「月度利润」本地缓存，利润 = 入仓品毛利 − 广告费。本页为成交口径；财务口径与入仓台账在页签单独查看，差额见上方对账。
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { showToast } from 'vant'
import api from '../api'
import { fmtMoney, fmtNum, num, todayStr, yesterdayStr, monthStartStr } from '../utils/format'
import { getExcludeOther, setExcludeOther } from '../utils/reportPref'

const router = useRouter()
function goBack() {
  if (window.history.length > 1) router.back()
  else router.replace('/mine')
}

const SKU_LIMIT = 40
const df = ref(monthStartStr())
const dt = ref(todayStr())
const quickKey = ref('month')
const scope = ref('all')          // all 全仓总览 / one 单仓
const selectedWh = ref('')
const whOptions = ref([])
const view = ref('overview')      // overview 财务口径 / whin 入仓台账 / sku 成交口径
const excludeOther = ref(getExcludeOther())
const loading = ref(false)
const summary = ref({})
const sku = ref(null)
const skuLoading = ref(false)
const skuKw = ref('')
const onlyAds = ref(false)
const onlyLoss = ref(false)
const splitCode = ref(localStorage.getItem('adpSkuSplit') === '1')
const skuSort = ref('ads')
const skuFull = ref(false)
const backfilling = ref(false)
const backfillMsg = ref('')
let bfTimer = null

function onExcludeChange(v) {
  setExcludeOther(v)
  load()
}
function onSplitChange(v) {
  try { localStorage.setItem('adpSkuSplit', v ? '1' : '0') } catch (e) {}
  loadSku(buildQs())
}

const erp = computed(() => summary.value.erp || {})
const profit = computed(() => summary.value.profit || {})
const warnings = computed(() => summary.value.warnings || [])
const pre = computed(() => (erp.value.is_all ? '全仓' : ''))
// CPS 口径由后端给（团长活动按天缓存 / 花费一览缓存），前端只在缺省时回落到「付款佣金」
const cpsSource = computed(() => (summary.value.ads || {}).cps_source_label || '付款佣金')
const generatedAt = computed(() => (summary.value.generated_at ? `数据时间 ${summary.value.generated_at}` : ''))
const rangeHint = computed(() => {
  const r = summary.value.range || {}
  if (!r.start) return '选择区间后查询'
  const caliber = erp.value.exclude_other_expense
    ? `已排除其他收支 ${fmtMoney(erp.value.excluded_other_expense)}`
    : `含其他收支 ${fmtMoney(erp.value.excluded_other_expense)}`
  const wh = erp.value.is_all ? '全仓合计' : ((erp.value.warehouse && erp.value.warehouse.name) || '当前分仓')
  return `统计区间 ${r.start} ~ ${r.end}（${r.days} 天） · ${wh} · ${caliber}`
    + (erp.value.is_all ? '' : ' · 广告费为店铺合计（店铺未与分仓映射）')
})

const pctOf = (v) => (num(erp.value.revenue) ? ((num(v) / num(erp.value.revenue)) * 100).toFixed(1) + '%' : '—')

const bridge = computed(() => {
  const e = erp.value
  const p = profit.value
  return [
    { name: '销售收入', value: num(e.revenue) },
    { name: '结转成本', value: -num(e.cogs) },
    ...(num(e.brush_cost) ? [{ name: '刷单成本', value: -num(e.brush_cost) }] : []),
    { name: '毛利（广告前）', value: num(p.gross_before_ads), bold: true },
    { name: '期间费用', value: -num(e.expense) },
    { name: '净利润（广告前）', value: num(p.net_before_ads), bold: true },
    { name: 'CPS 花费', value: -num(p.cps_total) },
    { name: '京准通花费', value: -num(p.jzt_total) },
    { name: '广告费合计', value: -num(p.ads_total) },
    { name: '毛利（广告后）', value: num(p.gross_after_ads), bold: true },
    { name: '净利润（广告后）', value: num(p.net_after_ads), bold: true },
  ]
})

const accounts = computed(() => {
  const map = new Map()
  const merge = (kind, part) => {
    ;((part && part.accounts) || []).forEach((a) => {
      const k = a.label || a.key
      const m = map.get(k) || { label: k, cps: null, jzt: null }
      m[kind] = a
      map.set(k, m)
    })
  }
  const ads = summary.value.ads || {}
  ;((ads.all_accounts) || []).forEach((a) => {
    const k = a.label || a.key
    if (!map.has(k)) map.set(k, { label: k, cps: null, jzt: null })
  })
  merge('cps', ads.cps)
  merge('jzt', ads.jzt)
  return [...map.values()].map((m) => {
    const cps = m.cps ? num(m.cps.total) : 0
    const jzt = m.jzt ? num(m.jzt.total) : 0
    const gaps = []
    if (m.cps && (m.cps.gaps || []).length) gaps.push('CPS 缺 ' + m.cps.gaps.join('、'))
    if (m.jzt && (m.jzt.gaps || []).length) gaps.push('京准通 缺 ' + m.jzt.gaps.join('、'))
    return {
      label: m.label,
      cps,
      jzt,
      total: cps + jzt,
      covered: `${m.cps ? (m.cps.covered_days || 0) : '—'}${m.jzt ? ' / ' + (m.jzt.covered_days || 0) : ''}`,
      gaps: gaps.join('；'),
    }
  }).sort((a, b) => b.total - a.total)
})

const skuTotals = computed(() => (sku.value && sku.value.totals) || {})
const skuRows = computed(() => {
  const list = (sku.value && sku.value.rows) || []
  const kws = (skuKw.value || '').toLowerCase().split(/[；;\s]+/).filter(Boolean)
  const filtered = list.filter((r) => {
    if (onlyAds.value && !(num(r.ads_total) > 0)) return false
    if (onlyLoss.value && !(num(r.gross_after) < 0)) return false
    if (!kws.length) return true
    const tag = r.source === 'profit' ? '入仓品' : (r.ad_only && r.is_warehouse_in ? '入仓品无利润缓存' : (r.ad_only && r.unknown ? '未匹配erp' : (r.ad_only ? '有资料无成交' : (r.no_code ? '未填编码' : ''))))
    const hay = `${r.sku || ''} ${r.name || ''} ${tag}`.toLowerCase()
    return kws.some((k) => hay.includes(k))
  })
  const sorters = {
    ads: (a, b) => num(b.ads_total) - num(a.ads_total) || num(b.revenue) - num(a.revenue),
    revenue: (a, b) => num(b.revenue) - num(a.revenue) || num(b.ads_total) - num(a.ads_total),
    gross: (a, b) => num(b.gross_before) - num(a.gross_before) || num(b.ads_total) - num(a.ads_total),
    gross_after: (a, b) => num(b.gross_after) - num(a.gross_after) || num(b.ads_total) - num(a.ads_total),
  }
  return filtered.slice().sort(sorters[skuSort.value] || sorters.ads)
})
const skuFilteredTotals = computed(() => skuRows.value.reduce((a, r) => ({
  rev: a.rev + num(r.revenue),
  gross: a.gross + num(r.gross_before),
  ads: a.ads + num(r.ads_total),
  after: a.after + num(r.gross_after),
}), { rev: 0, gross: 0, ads: 0, after: 0 }))
const skuShown = computed(() => (skuFull.value ? skuRows.value : skuRows.value.slice(0, SKU_LIMIT)))
const skuStat = computed(() => {
  const t = skuTotals.value
  if (!sku.value) return '按商品编码（京东 skuId）匹配挂载服务的 SKU 花费'
  const pr = (sku.value.profit_ranges || []).slice(-1)[0]
  // 旧接口没有 unknown_skus/no_sales_skus 时退回 ad_only_skus
  const unknownN = t.unknown_skus != null ? num(t.unknown_skus) : num(t.ad_only_skus)
  return `${t.sku_count || 0} 个 SKU · 匹配广告 ${t.matched_skus || 0} 个 · 未匹配广告 ${unknownN} 个`
    + (num(t.no_sales_skus) ? ` · 有资料无成交 ${num(t.no_sales_skus)} 个${num(t.no_sales_ads) > 0.005 ? `（广告费 ${fmtMoney(t.no_sales_ads)}）` : ''}` : '')
    + (num(t.warehouse_sku_count) ? ` · 入仓品 ${t.warehouse_sku_count} 个（利润缓存 ${pr || '无'}）` : '')
    + (num(t.unmatched_ads) > 0.005 ? ` · 未匹配广告费 ${fmtMoney(t.unmatched_ads)}` : '')
})

/* 入仓台账（备货结算）：财务口径里含它，成交口径不含它 */
const whIn = computed(() => summary.value.warehouse_in || {})
const whRows = computed(() => whIn.value.rows || [])

/* 成交口径利润表 + 与财务口径的对账：与桌面端同一套接口合计 */
const dealRows = computed(() => {
  const t = skuTotals.value
  const rev = num(t.revenue_total != null ? t.revenue_total : t.erp_revenue)
  const gross = num(t.gross_before)
  return [
    { name: '销售收入', value: rev },
    { name: '结转成本', value: -(rev - gross) },
    { name: '毛利（广告前）', value: gross, bold: true },
    { name: '广告费合计', value: -num(t.ads_total) },
    { name: '广告后毛利', value: num(t.gross_after), bold: true },
  ]
})
const reconRows = computed(() => {
  const p = profit.value
  const w = whIn.value
  const t = skuTotals.value
  const b = sku.value?.basis_bridge
  return [
    ...(b ? [
      { name: '经营汇总收入（含送货）', value: num(b.operating_revenue) },
      { name: '减：入仓送货金额', value: -num(b.delivery_revenue) },
      { name: '加：入仓品实际成交金额', value: num(b.actual_warehouse_revenue) },
      { name: '收入其他差额', value: num(b.revenue_residual) },
    ] : []),
    { name: '经营汇总毛利（广告前）', value: num(b?.operating_gross ?? p.gross_before_ads) },
    { name: '减：入仓台账毛利', value: -num(w.gross) },
    { name: '加：入仓品京东成交毛利', value: num(t.warehouse_gross) },
    { name: '毛利其他差额', value: num(b?.gross_residual ?? (num(t.gross_before) - (num(p.gross_before_ads) - num(w.gross) + num(t.warehouse_gross)))) },
    { name: '广告费差异', value: num(t.ads_total) - num(p.ads_total) },
    { name: '广告后毛利差额（财务 − 成交）', value: num(p.gross_after_ads) - num(t.gross_after) },
    { name: '财务口径净利润另扣期间费用', value: num(erp.value.expense) },
  ]
})

function lastMonthRange() {
  const n = new Date()
  const f = (x) => `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}-${String(x.getDate()).padStart(2, '0')}`
  return [f(new Date(n.getFullYear(), n.getMonth() - 1, 1)), f(new Date(n.getFullYear(), n.getMonth(), 0))]
}

function quick(kind) {
  quickKey.value = kind
  const t = todayStr()
  if (kind === 'yesterday') { df.value = yesterdayStr(); dt.value = yesterdayStr() }
  else if (kind === 'today') { df.value = t; dt.value = t }
  else if (kind === 'month') { df.value = monthStartStr(); dt.value = t }
  else if (kind === 'all') { df.value = ''; dt.value = '' }
  else { const [a, b] = lastMonthRange(); df.value = a; dt.value = b }
  load()
}

function setScope(v) {
  if (scope.value === v) return
  scope.value = v
  load()
}

function buildQs(refresh = false) {
  const whParam = scope.value === 'all' ? '&wh=all' : (selectedWh.value ? `&wh=${encodeURIComponent(selectedWh.value)}` : '')
  return `date_from=${df.value || ''}&date_to=${dt.value || ''}`
    + `&exclude_other=${excludeOther.value ? 1 : 0}`
    + whParam
    + (refresh ? '&refresh=1' : '')
}

async function load(refresh = false) {
  loading.value = true
  skuFull.value = false
  const qs = buildQs(refresh)
  try {
    summary.value = await api(`/api/adprofit/summary?${qs}`)
  } catch (e) {
    showToast('加载广告利润失败：' + e.message)
    loading.value = false
    return
  }
  loading.value = false
  loadSku(qs)
}

async function loadSku(qs) {
  skuLoading.value = true
  try {
    sku.value = await api(`/api/adprofit/skus?${qs}${splitCode.value ? '&split_code=1' : ''}`)
  } catch (e) {
    sku.value = null
    showToast('按 SKU 明细加载失败：' + e.message)
  }
  skuLoading.value = false
}

async function startBackfill() {
  backfilling.value = true
  try {
    await api(`/api/adprofit/backfill?date_from=${df.value || ''}&date_to=${dt.value || ''}`, 'POST')
    backfillMsg.value = '正在后台补抓缺失花费缓存…'
    pollBackfill()
  } catch (e) {
    showToast('补抓失败：' + e.message)
    backfilling.value = false
  }
}
async function pollBackfill() {
  clearTimeout(bfTimer)
  try {
    const st = await api('/api/adprofit/backfill/status')
    if (st.running) {
      backfillMsg.value = st.message || '后台补抓进行中…'
      bfTimer = setTimeout(pollBackfill, 2500)
    } else {
      backfilling.value = false
      backfillMsg.value = st.message || '补抓已完成'
      if (st.ok !== false) load(true)
    }
  } catch (e) {
    backfilling.value = false
  }
}

onMounted(async () => {
  try {
    const w = await api('/api/warehouses')
    whOptions.value = w.warehouses || []
  } catch (e) {}
  load()
})
onUnmounted(() => clearTimeout(bfTimer))
</script>

<style scoped>
.sub-page { min-height: 100vh; background: var(--m-bg); }
.mono { font-variant-numeric: tabular-nums; }
.bridge-row { display: flex; align-items: center; gap: 8px; padding: 6px 0; border-bottom: 1px solid var(--m-border-light); font-size: 13px; }
.bridge-row:last-child { border-bottom: none; }
.alert { border-radius: 8px; padding: 8px 10px; font-size: 12px; line-height: 1.5; }
.alert.warn { background: var(--m-amber-light); color: var(--m-amber); }
.pick { font-size: 13px; padding: 5px 6px; border: 1px solid var(--m-border); border-radius: 6px; background: var(--m-card); color: var(--m-text); }
.sku-item { padding: 10px 0; border-bottom: 1px solid var(--m-border-light); }
.sku-item:last-of-type { border-bottom: none; }
.sku-name { font-weight: 600; font-size: 14px; }
.sku-metrics { display: flex; flex-wrap: wrap; gap: 4px 12px; margin-top: 6px; font-size: 12px; color: var(--m-text-sec); }
.sku-metrics b { color: var(--m-text); font-variant-numeric: tabular-nums; }
.sku-total { margin-top: 8px; padding-top: 8px; border-top: 1px dashed var(--m-border); }
</style>
