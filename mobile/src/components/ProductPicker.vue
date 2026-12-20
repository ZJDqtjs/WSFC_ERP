<template>
  <van-popup
    :show="show"
    position="bottom"
    round
    :style="{ height: typeTabs ? '88%' : '82%' }"
    @update:show="(v) => emit('update:show', v)"
  >
    <div class="pk-head">
      <span class="pk-title">{{ title }}</span>
      <van-icon name="cross" size="18" @click="emit('update:show', false)" />
    </div>

    <van-search v-model="kw" placeholder="搜索名称 / 编码 / #分类（；隔开多词）" />

    <van-tabs v-if="typeTabs" v-model:active="ptype" shrink>
      <van-tab title="全部" name="" />
      <van-tab title="订单" name="order" />
      <van-tab title="库存" name="stock" />
    </van-tabs>

    <div class="pk-cats">
      <van-tag
        v-for="c in cats"
        :key="c"
        :type="pcat === c ? 'primary' : 'default'"
        round
        @click="pcat = pcat === c ? '' : c"
      >{{ c }}</van-tag>
      <van-tag v-if="pcat" plain type="danger" round @click="pcat = ''">清除筛选</van-tag>
    </div>

    <div class="pk-list">
      <div v-for="p in filtered" :key="p.id" class="pk-item" @click="onPick(p)">
        <div class="grow pk-info">
          <div class="pk-name">
            <span class="pk-badge" :class="p.product_type === 'order' ? 'is-order' : 'is-stock'">
              {{ p.product_type === 'order' ? '订单' : '库存' }}
            </span>
            {{ p.name }}
          </div>
          <div class="muted">
            {{ p.category || '—' }} · 单位 {{ p.default_unit || p.base_unit || '—' }}
            <template v-if="noteStock"> · 库存 {{ stockText(p) }}</template>
            <template v-if="costHint(p)"> · {{ costHint(p) }}</template>
            <template v-if="p.warehouse_party"> · {{ p.warehouse_party }}</template>
            <template v-if="p.stock_product_name"> · 扣库存：{{ p.stock_product_name }}×{{ p.multiplier }}</template>
          </div>
        </div>
        <van-icon name="chevron-right" color="#c8c9cc" />
      </div>
      <van-empty v-if="!filtered.length" description="无匹配商品" />
    </div>
  </van-popup>
</template>

<script setup>
import { ref, computed } from 'vue'
import { fmtNum, fmtMoney, defaultUnit, unitFactor, shrink, refCostPrimary, num } from '../utils/format'
import { splitSearchKeywords, prodCatsOf, prodSearchHay, searchHit } from '../utils/search'

const props = defineProps({
  show: { type: Boolean, default: false },
  title: { type: String, default: '选择商品' },
  products: { type: Array, default: () => [] },
  typeTabs: { type: Boolean, default: true },
  noteStock: { type: Boolean, default: true },
})
const emit = defineEmits(['update:show', 'pick'])

const kw = ref('')
const ptype = ref('')
const pcat = ref('')

const cats = computed(() => shrink(props.products.map((p) => p.category)))
const filtered = computed(() => {
  const kws = splitSearchKeywords(kw.value)
  return props.products.filter((p) =>
    searchHit(prodSearchHay(p), kws, prodCatsOf(p, props.products)) &&
    (!ptype.value || p.product_type === ptype.value) &&
    (!pcat.value || p.category === pcat.value)
  )
})

function costHint(p) {
  if (!p) return ''
  const du = defaultUnit(p)
  const f = unitFactor(p, du)
  if (p.category === '人工' && num(p.unit_cost) > 0) return `人工 ${fmtMoney(num(p.unit_cost) * f)}/${du}`
  if (num(p.last_in_price) > 0) return `上次 ${fmtMoney(p.last_in_price)}/${p.last_in_unit || du}`
  const c = refCostPrimary(p)
  if (c > 0) return `参考 ${fmtMoney(c * f)}/${du}`
  return ''
}

function stockText(p) {
  const du = defaultUnit(p)
  return `${fmtNum((+p.stock || 0) / unitFactor(p, du))} ${du}`
}

function onPick(p) {
  emit('pick', p)
  emit('update:show', false)
}
</script>

<style scoped>
.pk-head { display: flex; align-items: center; justify-content: space-between; padding: 14px 16px 4px; }
.pk-title { font-weight: 600; font-size: 16px; }
.pk-cats { display: flex; flex-wrap: wrap; gap: 8px; padding: 10px 16px; max-height: 76px; overflow-y: auto; }
.pk-cats .van-tag { cursor: pointer; }
.pk-list { height: calc(100% - 160px); overflow-y: auto; padding: 0 4px 24px; }
.pk-item { display: flex; align-items: center; gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--m-border-light); }
.pk-item:active { background: var(--m-bg-soft); }
.pk-info { min-width: 0; }
.pk-name { font-weight: 600; font-size: 14px; margin-bottom: 2px; word-break: break-all; color: var(--m-text); }
.pk-badge { display: inline-block; font-size: 10px; font-weight: 500; padding: 1px 5px; border-radius: 4px; vertical-align: 1px; margin-right: 4px; }
.pk-badge.is-stock { background: var(--m-primary-light); color: var(--m-primary); }
.pk-badge.is-order { background: var(--m-amber-light); color: var(--m-amber); }
</style>
