<template>
  <div>
    <div class="card">
      <div class="row">
        <div class="avatar">{{ initial }}</div>
        <div class="grow">
          <div style="font-weight:700;font-size:17px;">{{ user.name || user.username || '—' }}</div>
          <div class="muted">{{ roleText }} · 企业台账系统</div>
        </div>
        <van-tag v-if="user.warehouse" type="primary" plain>{{ user.warehouse.name }}</van-tag>
      </div>
    </div>

    <van-cell-group inset title="业务管理">
      <van-cell title="待办中心" :value="todoCount ? `待处理 ${todoCount}` : '无待办'" icon="bell-o" is-link to="/eva" />
      <van-cell title="入仓" value="贴单导入 / 运费" icon="shop-collect-o" is-link to="/warehouse-in" />
      <van-cell title="商品管理" icon="goods-collect-o" is-link to="/products" />
      <van-cell title="一单多货" value="打包规则" icon="logistics" is-link to="/packrules" />
      <van-cell title="鲜货现采" icon="bag-o" is-link to="/fresh" />
    </van-cell-group>

    <van-cell-group inset title="经营分析">
      <van-cell title="管理账中心" value="AI随手记 / 利润 / 回冲" icon="balance-o" is-link to="/ledger" />
      <van-cell title="财务报表" icon="bar-chart-o" is-link to="/report" />
      <van-cell title="广告利润" value="含广告费" icon="chart-trending-o" is-link to="/adprofit" />
      <van-cell title="京东广告分析" value="广告效果 / 月度利润" icon="fire-o" is-link @click="openJdAds" />
      <van-cell title="代发核对" value="异步对账" icon="orders-o" is-link to="/reconcile" />
      <van-cell title="待付款账单" icon="bill-o" is-link to="/payables" />
      <van-cell title="其他收支" value="只读归档" icon="balance-list-o" is-link to="/otherexp" />
      <van-cell title="库存管理" :value="lowStockCount ? `缺货 ${lowStockCount} 项` : '正常'" icon="shopping-cart-o" is-link to="/stock" />
    </van-cell-group>

    <van-cell-group inset title="规则设置">
      <van-cell title="扣点设置" icon="gold-coin-o" is-link to="/deduction" />
      <van-cell title="快递费规则" icon="send-gift-o" is-link to="/express" />
    </van-cell-group>

    <van-cell-group inset title="数据与系统">
      <van-cell title="切换分仓" :value="user.warehouse ? user.warehouse.name : ''" icon="cluster-o" is-link @click="$router.push({ path: '/settings', query: { panel: 'wh' } })" />
      <van-cell title="系统设置" value="备份 / 导入 / 聚水潭" icon="setting-o" is-link to="/settings" />
    </van-cell-group>

    <div style="margin: 20px 16px;">
      <van-button round block type="danger" plain @click="logout">退出登录</van-button>
    </div>

    <p class="muted" style="text-align:center;padding-bottom:12px;">
      企业台账 · 移动端 PWA · v{{ version }}
    </p>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { showConfirmDialog, showToast } from 'vant'
import { useRouter } from 'vue-router'
import api from '../api'
import { JD_AD_PHONE_URL } from '../utils/navModules'

const router = useRouter()
const user = ref({})
const lowStockCount = ref(0)
const todoCount = ref(0)
const version = '0.4.0'

const roleText = computed(() => (user.value.role === 'admin' ? '管理员' : '业务员'))

// 头像占位字：中文姓名末字才是姓氏（「小王」→「王」），字母账号沿用首字母
const initial = computed(() => {
  const n = ((user.value.name || user.value.username || '') + '').trim()
  if (!n) return '管'
  return /^[A-Za-z]/.test(n) ? n.charAt(0).toUpperCase() : n.slice(-1)
})

onMounted(async () => {
  try { user.value = await api('/api/auth/me') } catch (e) {}
  try {
    const d = await api('/api/dashboard')
    lowStockCount.value = (d.low_stock || []).length
  } catch (e) {}
  try {
    const [sys, wx, jst, pop] = await Promise.all([
      api('/api/todos?status=pending').catch(() => null),
      api('/api/wechat/todos?status=pending').catch(() => null),
      api('/api/jst-auto/pending').catch(() => null),
      api('/api/pop-auto/settings').catch(() => null),
    ])
    todoCount.value =
      (sys && Number(sys.pending_count) || 0) +
      (wx && Number(wx.pending_count) || 0) +
      (jst && Number(jst.count) || 0) +
      (pop && Number(pop.pending_count) || 0)
  } catch (e) {}
})

function openJdAds() {
  window.location.href = JD_AD_PHONE_URL
}

async function logout() {
  try {
    await showConfirmDialog({ title: '退出登录', message: '确认退出当前账号？' })
  } catch (e) { return }
  try { await api('/api/auth/logout', 'POST') } catch (e) {}
  localStorage.removeItem('erp_authed')
  showToast('已退出')
  router.replace('/login')
}
</script>

<style scoped>
.avatar {
  width: 40px;
  height: 40px;
  flex-shrink: 0;
  border-radius: 50%;
  background: linear-gradient(135deg, #1989fa, #61b6ff);
  color: #fff;
  font-size: 17px;
  font-weight: 700;
  display: flex;
  align-items: center;
  justify-content: center;
}
</style>
