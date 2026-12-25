/** 快递费统一计费工具（与桌面端 01-core.js 口径一致）：支持 tiered / steps / flat。 */
import { fmtNum } from './format'

export function expressNormTiers(raw) {
  if (!Array.isArray(raw)) return []
  const map = new Map()
  raw.forEach((t) => {
    const mk = Math.round((parseFloat(t && t.max_kg) || 0) * 10000) / 10000
    const fee = Math.round((parseFloat(t && t.fee) || 0) * 10000) / 10000
    if (mk > 0 && Number.isFinite(fee) && fee >= 0) map.set(mk, fee)
  })
  return [...map.entries()].sort((a, b) => a[0] - b[0]).map(([max_kg, fee]) => ({ max_kg, fee }))
}

export function expressModeLabel(mode) {
  if (mode === 'flat') return '每 kg 单价'
  if (mode === 'steps') return '分段阶梯'
  return '首重 + 续重'
}

export function expressCarrierSummary(c) {
  if (!c) return ''
  const mode = c.mode || 'tiered'
  if (mode === 'flat') return `每 kg ¥${fmtNum(c.rate_per_kg)}`
  const step = Number(c.extra_step_kg) > 0 ? Number(c.extra_step_kg) : 1
  const extra = Number(c.per_extra_kg) || 0
  if (mode === 'steps') {
    const tiers = expressNormTiers(c.tiers)
    if (tiers.length) {
      const segs = tiers.map((t) => `≤${fmtNum(t.max_kg)}kg ¥${fmtNum(t.fee)}`).join(' / ')
      const lastKg = tiers[tiers.length - 1].max_kg
      const tail = extra > 0
        ? `；超 ${fmtNum(lastKg)}kg 每超 ${fmtNum(step)}kg ¥${fmtNum(extra)}${c.round_up !== false ? '（向上取整）' : ''}`
        : ''
      return segs + tail
    }
  }
  const fk = Number(c.first_kg) > 0 ? Number(c.first_kg) : 1
  return `${fmtNum(fk)}kg 内 ¥${fmtNum(c.first_kg_fee)} + 每超 ${fmtNum(step)}kg ¥${fmtNum(extra)}${c.round_up !== false ? '（续重向上取整）' : ''}`
}

export function exprFee(cfg, w) {
  if (!cfg) return 0
  const weight = Math.max(0, Number(w) || 0)
  const mode = cfg.mode || 'tiered'
  if (mode === 'flat') return Math.round(weight * (Number(cfg.rate_per_kg) || 0) * 100) / 100
  const step = Number(cfg.extra_step_kg) > 0 ? Number(cfg.extra_step_kg) : 1
  const extra = Number(cfg.per_extra_kg) || 0
  const roundUp = cfg.round_up !== false
  if (mode === 'steps') {
    const tiers = expressNormTiers(cfg.tiers)
    if (tiers.length) {
      for (const t of tiers) {
        if (weight <= t.max_kg + 1e-9) return Math.round(t.fee * 100) / 100
      }
      const last = tiers[tiers.length - 1]
      const over = Math.max(0, weight - last.max_kg)
      if (over <= 1e-9) return Math.round(last.fee * 100) / 100
      const units = roundUp ? Math.ceil(Math.round((over / step) * 1e9) / 1e9) : (over / step)
      return Math.round((last.fee + units * extra) * 100) / 100
    }
  }
  const fk = Number(cfg.first_kg) > 0 ? Number(cfg.first_kg) : 1
  const firstFee = Number(cfg.first_kg_fee) || 0
  const over = Math.max(0, weight - fk)
  if (over <= 1e-9) return Math.round(firstFee * 100) / 100
  const units = roundUp ? Math.ceil(Math.round((over / step) * 1e9) / 1e9) : (over / step)
  return Math.round((firstFee + units * extra) * 100) / 100
}
