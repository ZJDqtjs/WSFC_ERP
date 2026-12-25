/**
 * 工作台「全部功能」宫格的可显隐入口清单（对应桌面端「设置 → 模块显示」）。
 * 偏好按分仓隔离存在本机 localStorage（兼容旧全局键 erp_nav_hidden）。
 */
const NAV_KEY = 'erp_nav_hidden'

/** 京东广告分析（jdfenxi 挂载服务的手机版页面，与 ERP 同源，走 nginx 门禁鉴权） */
export const JD_AD_PHONE_URL = '/jdfenxi/phone/'

export const NAV_MODULES = [
  { key: 'ledger', label: '管理账中心', icon: 'balance-o', to: '/ledger' },
  { key: 'warehouse_in', label: '入仓', icon: 'shop-collect-o', to: '/warehouse-in' },
  { key: 'products', label: '商品管理', icon: 'goods-collect-o', to: '/products' },
  { key: 'packrules', label: '一单多货', icon: 'logistics', to: '/packrules' },
  { key: 'report', label: '财务报表', icon: 'bar-chart-o', to: '/report' },
  { key: 'adprofit', label: '广告利润', icon: 'chart-trending-o', to: '/adprofit' },
  { key: 'payables', label: '待付款', icon: 'bill-o', to: '/payables' },
  { key: 'reconcile', label: '代发核对', icon: 'orders-o', to: '/reconcile' },
  { key: 'fresh', label: '鲜货现采', icon: 'bag-o', to: '/fresh' },
  { key: 'fresh_in', label: '鲜货入库', icon: 'shop-o', to: '/fresh?tab=in' },
  { key: 'deduction', label: '扣点', icon: 'gold-coin-o', to: '/deduction' },
  { key: 'express', label: '快递费', icon: 'send-gift-o', to: '/express' },
  { key: 'eva', label: '待办中心', icon: 'bell-o', to: '/eva' },
  { key: 'jdads', label: '京东广告分析', icon: 'fire-o', to: JD_AD_PHONE_URL, external: true },
  { key: 'settings', label: '设置', icon: 'setting-o', to: '/settings' },
]

/** 工作台卡片类模块（不在「全部功能」宫格里，单独控制显隐；默认隐藏的需手动开启） */
export const HOME_CARDS = [
  { key: 'low_stock', label: '缺货预警', defaultVisible: false },
]

const CARD_KEY = 'erp_home_cards'

function cardKeyFor(whKey) {
  return whKey ? `${CARD_KEY}:${whKey}` : CARD_KEY
}

/** 工作台卡片是否显示（未设置过时按模块默认值，缺货预警默认隐藏） */
export function getHomeCardVisible(key, whKey = '') {
  const def = HOME_CARDS.find((c) => c.key === key)
  const fallback = def ? def.defaultVisible !== false : true
  try {
    const raw = (whKey && localStorage.getItem(cardKeyFor(whKey))) || localStorage.getItem(CARD_KEY)
    if (!raw) return fallback
    const obj = JSON.parse(raw)
    return obj && typeof obj[key] === 'boolean' ? obj[key] : fallback
  } catch (e) { return fallback }
}

export function setHomeCardVisible(key, visible, whKey = '') {
  let obj = {}
  try {
    const raw = (whKey && localStorage.getItem(cardKeyFor(whKey))) || localStorage.getItem(CARD_KEY)
    if (raw) {
      const v = JSON.parse(raw)
      if (v && typeof v === 'object' && !Array.isArray(v)) obj = v
    }
  } catch (e) { /* 忽略坏值 */ }
  obj[key] = !!visible
  try { localStorage.setItem(cardKeyFor(whKey), JSON.stringify(obj)) } catch (e) { /* 隐私模式忽略 */ }
  return !!visible
}

export function resetHomeCards(whKey = '') {
  try { localStorage.removeItem(cardKeyFor(whKey)) } catch (e) { /* 忽略 */ }
}

function keyFor(whKey) {
  return whKey ? `${NAV_KEY}:${whKey}` : NAV_KEY
}

/** 被隐藏的模块 key（存坏 / 旧值一律当没有） */
export function getHiddenNav(whKey = '') {
  try {
    const raw = (whKey && localStorage.getItem(keyFor(whKey))) || localStorage.getItem(NAV_KEY) || '[]'
    const v = JSON.parse(raw)
    return Array.isArray(v) ? v.filter((k) => NAV_MODULES.some((m) => m.key === k)) : []
  } catch (e) { return [] }
}

export function setHiddenNav(keys, whKey = '') {
  const clean = (keys || []).filter((k) => NAV_MODULES.some((m) => m.key === k))
  try { localStorage.setItem(keyFor(whKey), JSON.stringify(clean)) } catch (e) { /* 隐私模式忽略 */ }
  return clean
}
