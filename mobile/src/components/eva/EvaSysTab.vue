<template>
  <div>
    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:8px;">
        <span class="bold">系统与财务待办</span>
        <van-button size="mini" type="primary" icon="plus" @click="openEdit(null)">新建待办</van-button>
      </div>
      <div class="chip-row" style="margin-bottom:6px;">
        <button v-for="s in statusOpts" :key="s.key" type="button" class="chip-btn" :class="{ active: status === s.key }" @click="status = s.key; load()">{{ s.label }}</button>
      </div>
      <div class="chip-row">
        <button v-for="c in catOpts" :key="c.key" type="button" class="chip-btn" :class="{ active: category === c.key }" @click="category = c.key; load()">{{ c.label }}</button>
      </div>
    </div>

    <div class="card">
      <div v-if="!items.length" class="empty">暂无系统待办</div>
      <div v-for="t in items" :key="t.id" class="list-item">
        <div class="row">
          <van-tag :type="priTag(t.priority)" plain size="mini">{{ t.priority_label || t.priority }}</van-tag>
          <van-tag plain size="mini" style="margin-left:4px;">{{ t.category_label || t.category }}</van-tag>
          <span class="bold grow ellipsis" style="margin-left:6px;">{{ t.title }}</span>
        </div>
        <div v-if="t.detail" class="item-meta">{{ t.detail }}</div>
        <div class="item-meta">
          {{ t.warehouse_name || '全公司' }}
          <template v-if="t.due_date"> · 截止 {{ t.due_date }}</template>
          <template v-if="t.resolved_at"> · 处理于 {{ t.resolved_at.slice(0, 16) }}</template>
        </div>
        <div class="row" style="gap:6px;margin-top:6px;justify-content:flex-end;flex-wrap:wrap;">
          <van-button v-if="linkPath(t.link_page)" size="mini" plain type="primary" @click="$router.push(linkPath(t.link_page))">前往处理</van-button>
          <van-button v-if="t.status === 'pending'" size="mini" plain type="success" @click="setStatus(t, 'done')">完成</van-button>
          <van-button v-if="t.status === 'pending'" size="mini" plain @click="setStatus(t, 'ignored')">忽略</van-button>
          <van-button v-else size="mini" plain @click="setStatus(t, 'pending')">重开</van-button>
          <van-button size="mini" plain @click="openEdit(t)">改</van-button>
          <van-button size="mini" plain type="danger" @click="del(t)">删</van-button>
        </div>
      </div>
    </div>

    <van-popup v-model:show="showEdit" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">{{ form.id ? '编辑待办' : '新建待办' }}</div>
        <van-cell-group inset>
          <van-field v-model="form.title" label="标题" placeholder="必填" />
          <van-field v-model="form.detail" type="textarea" rows="2" autosize label="详情" placeholder="可选" />
          <van-field label="分类">
            <template #input>
              <div class="chip-row">
                <button v-for="c in catOpts.filter((x) => x.key)" :key="c.key" type="button" class="chip-btn" :class="{ active: form.category === c.key }" @click="form.category = c.key">{{ c.label }}</button>
              </div>
            </template>
          </van-field>
          <van-field label="优先级">
            <template #input>
              <div class="chip-row">
                <button type="button" class="chip-btn" :class="{ active: form.priority === 'high' }" @click="form.priority = 'high'">高</button>
                <button type="button" class="chip-btn" :class="{ active: form.priority === 'normal' }" @click="form.priority = 'normal'">普通</button>
                <button type="button" class="chip-btn" :class="{ active: form.priority === 'low' }" @click="form.priority = 'low'">低</button>
              </div>
            </template>
          </van-field>
          <van-field v-model="form.due_date" type="date" label="截止日期" />
        </van-cell-group>
        <div class="sheet-foot">
          <van-button block plain @click="showEdit = false">取消</van-button>
          <van-button block type="primary" :loading="saving" @click="save">保存</van-button>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { showToast, showConfirmDialog } from 'vant'
import api from '../../api'

const emit = defineEmits(['changed'])
const statusOpts = [
  { key: 'pending', label: '待处理' },
  { key: 'done', label: '已完成' },
  { key: 'ignored', label: '已忽略' },
]
const catOpts = [
  { key: '', label: '全部分类' },
  { key: 'finance', label: '财务核对' },
  { key: 'stock', label: '库存盘点' },
  { key: 'fresh', label: '鲜货现采' },
  { key: 'general', label: '日常待办' },
]

const status = ref('pending')
const category = ref('')
const items = ref([])
const showEdit = ref(false)
const saving = ref(false)
const form = ref({ id: null, title: '', detail: '', category: 'general', priority: 'normal', due_date: '' })

const priTag = (p) => (p === 'high' ? 'danger' : p === 'low' ? 'default' : 'primary')
const linkPath = (lp) => {
  if (!lp) return ''
  const map = { ledger: '/ledger', report: '/report', payables: '/payables', stock: '/stock', fresh: '/fresh', inbound: '/inbound', outbound: '/outbound', warehouse_in: '/warehouse-in' }
  return map[String(lp).replace(/^#?\//, '')] || ''
}

async function load() {
  try {
    const q = new URLSearchParams({ status: status.value })
    if (category.value) q.set('category', category.value)
    const r = await api(`/api/todos?${q}`)
    items.value = r.items || []
    emit('changed', r.pending_count || 0)
  } catch (e) { showToast('加载系统待办失败：' + e.message) }
}

function openEdit(t) {
  form.value = t
    ? { id: t.id, title: t.title || '', detail: t.detail || '', category: t.category || 'general', priority: t.priority || 'normal', due_date: t.due_date || '' }
    : { id: null, title: '', detail: '', category: 'general', priority: 'normal', due_date: '' }
  showEdit.value = true
}

async function save() {
  if (!form.value.title.trim()) { showToast('请填写标题'); return }
  saving.value = true
  try {
    const body = {
      title: form.value.title.trim(),
      detail: form.value.detail.trim(),
      category: form.value.category,
      priority: form.value.priority,
      due_date: form.value.due_date,
    }
    if (form.value.id) await api(`/api/todos/${form.value.id}`, 'PATCH', body)
    else await api('/api/todos', 'POST', body)
    showToast('已保存')
    showEdit.value = false
    load()
  } catch (e) { showToast(e.message) }
  saving.value = false
}

async function setStatus(t, st) {
  try {
    await api(`/api/todos/${t.id}`, 'PATCH', { status: st })
    showToast('已更新状态')
    load()
  } catch (e) { showToast(e.message) }
}

async function del(t) {
  try { await showConfirmDialog({ title: '删除待办', message: `确认删除「${t.title}」？` }) } catch (e) { return }
  try {
    await api(`/api/todos/${t.id}`, 'DELETE')
    showToast('已删除')
    load()
  } catch (e) { showToast(e.message) }
}

defineExpose({ load })
onMounted(load)
</script>
