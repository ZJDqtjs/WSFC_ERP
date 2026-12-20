/** 金额 / 数量 / 单位换算的统一格式化工具（与桌面端 app.js 口径一致）。 */

export const num = (v) => {
  const n = typeof v === 'number' ? v : parseFloat(v)
  return Number.isFinite(n) ? n : 0
}

/** 金额：¥1,234.50 */
export const fmtMoney = (v) =>
  '¥' + num(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

/** 数量：最多 4 位小数，去掉无意义的尾随 0（100 / 1.5 / 0.0025） */
export const fmtNum = (v) => {
  const n = num(v)
  const s = n.toFixed(4).replace(/\.?0+$/, '')
  return s === '' || s === '-' || s === '-0' ? '0' : s
}

/** 带正负号的差异展示：+2 / -1.5 */
export const fmtSign = (v) => {
  const n = num(v)
  return (n > 0 ? '+' : '') + fmtNum(n)
}

export const defaultUnit = (p) => (p && (p.default_unit || p.base_unit)) || ''

export const unitFactor = (p, unit) => num(((p && p.conversions) || {})[unit]) || 1

/** 基础单位数量 → 展示单位字符串，如 “95 公斤” */
export const fmtStock = (p) => {
  if (!p) return '—'
  if (p.stock_display) return p.stock_display
  const du = defaultUnit(p)
  const f = unitFactor(p, du)
  return `${fmtNum(num(p.stock) / f)} ${du}`
}

/** 基础单位单价 → 展示单位单价字符串，如 “¥3.00/公斤” */
export const fmtCost = (p, field = 'avg_cost') => {
  const du = defaultUnit(p)
  const f = unitFactor(p, du)
  return `${fmtMoney(num(p && p[field]) * f)}/${du}`
}

/** 人工（服务类）商品以手填参考成本为准，其余商品优先库存均价 */
export const refCostPrimary = (p) => {
  if (!p) return 0
  const avg = num(p.avg_cost)
  const unit = num(p.unit_cost)
  if (p.category === '人工') return unit > 0 ? unit : avg
  return avg > 0 ? avg : unit
}

/** 商品在某单位下的售价（基础单位单价 × 换算系数） */
export const priceOf = (p, unit) => {
  if (!p) return 0
  const f = unitFactor(p, unit)
  if (num(p.sale_price) > 0) return num(p.sale_price) * f
  const c = refCostPrimary(p)
  return c > 0 ? c * f : 0
}

export const pad2 = (n) => String(n).padStart(2, '0')

export const todayStr = () => {
  const d = new Date()
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`
}

export const monthStartStr = () => todayStr().slice(0, 8) + '01'

export const curMonthStr = () => todayStr().slice(0, 7)

export const shiftMonth = (ym, delta) => {
  const [y, m] = String(ym || curMonthStr()).split('-').map(Number)
  const d = new Date(y || new Date().getFullYear(), (m || 1) - 1 + delta, 1)
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}`
}

export const lastMonthRangeStr = () => {
  const d = new Date()
  const first = new Date(d.getFullYear(), d.getMonth() - 1, 1)
  const last = new Date(d.getFullYear(), d.getMonth(), 0)
  return [
    `${first.getFullYear()}-${pad2(first.getMonth() + 1)}-${pad2(first.getDate())}`,
    `${last.getFullYear()}-${pad2(last.getMonth() + 1)}-${pad2(last.getDate())}`,
  ]
}

export const daysAgoStr = (n) => {
  const d = new Date()
  d.setDate(d.getDate() - n)
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`
}

/** 昨天（京东账单 19:00 才出，工作台/报表默认看昨天） */
export const yesterdayStr = () => daysAgoStr(1)

/** 是否为合法的相对调整串：+100 / -1.5 */
export const isRelAdjust = (s) => /^[+-]\d+(\.\d+)?$/.test((s || '').trim())

export const moveTypeLabel = (t) =>
  ({
    in: '入库',
    out: '出库',
    pack_out: '关联扣减',
    adjust: '盘点',
    cost: '均价重估',
    avg: '均价重估',
    ucost: '成本单价',
    cost_set: '成本校准',
    transfer: '分仓转移',
    work: '工作量',
    warehouse_in: '入仓',
    warehouse_in_goods: '入仓出货',
  }[t] || t || '')

export const shrink = (arr) => [...new Set((arr || []).filter(Boolean))]
