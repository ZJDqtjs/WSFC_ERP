/** 快递费统一计费工具（与桌面端 01-core.js 口径一致）：支持 tiered / steps / flat / zone。 */
import { fmtNum } from './format'

export function expressNormProv(s) {
  let t = String(s || '').trim()
  for (const suf of ['维吾尔自治区', '壮族自治区', '回族自治区', '自治区', '特别行政区', '省', '市']) {
    if (t.length > suf.length && t.endsWith(suf)) { t = t.slice(0, -suf.length); break }
  }
  return t
}

export function expressNormZones(raw) {
  if (!Array.isArray(raw)) return []
  const out = []
  raw.forEach((z) => {
    if (!z || typeof z !== 'object') return
    const name = String(z.name || '').trim()
    if (!name) return
    const provRaw = Array.isArray(z.provinces) ? z.provinces : String(z.provinces || '').split(/[\s,，、;；/]+/)
    const provinces = [...new Set(provRaw.map(expressNormProv).filter(Boolean))]
    out.push({
      name, provinces,
      tiers: expressNormTiers(z.tiers),
      over_mode: z.over_mode === 'step' ? 'step' : 'per_kg',
      over_step_kg: Number(z.over_step_kg) > 0 ? Number(z.over_step_kg) : 1,
      over_price: Math.max(0, Number(z.over_price) || 0),
    })
  })
  return out
}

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
  if (mode === 'zone') return '区域阶梯'
  return '首重 + 续重'
}

export function expressCarrierSummary(c) {
  if (!c) return ''
  const extras = []
  if (Number(c.label_fee) > 0) extras.push(`面单费 ¥${fmtNum(c.label_fee)}/单`)
  if (Number(c.vol_divisor) > 0) extras.push(`计泡系数 ${fmtNum(c.vol_divisor)}`)
  const extraTail = extras.length ? `；${extras.join('；')}` : ''
  const mode = c.mode || 'tiered'
  if (mode === 'zone') {
    const zones = expressNormZones(c.zones)
    if (!zones.length) return '按目的区域阶梯（未配置区域）' + extraTail
    const parts = zones.map((z) => {
      const first = z.tiers.length ? z.tiers[0].fee : 0
      const last = z.tiers.length ? z.tiers[z.tiers.length - 1] : null
      let tail = ''
      if (z.over_price > 0) {
        tail = z.over_mode === 'step'
          ? `，续重每${fmtNum(z.over_step_kg)}kg ¥${fmtNum(z.over_price)}`
          : `${last ? `，超${fmtNum(last.max_kg)}kg` : ''} ¥${fmtNum(z.over_price)}/kg×重量`
      }
      return `${z.name} ¥${fmtNum(first)}起${z.tiers.length > 1 ? `~${fmtNum(last.fee)}` : ''}${tail}`
    })
    return `按目的区域阶梯（${zones.length} 区）：${parts.join('；')}${extraTail}`
  }
  if (mode === 'flat') return `每 kg ¥${fmtNum(c.rate_per_kg)}${extraTail}`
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
      return segs + tail + extraTail
    }
  }
  const fk = Number(c.first_kg) > 0 ? Number(c.first_kg) : 1
  return `${fmtNum(fk)}kg 内 ¥${fmtNum(c.first_kg_fee)} + 每超 ${fmtNum(step)}kg ¥${fmtNum(extra)}${c.round_up !== false ? '（续重向上取整）' : ''}${extraTail}`
}

export function exprFee(cfg, w, zone, volumeCm3) {
  if (!cfg) return 0
  let weight = Math.max(0, Number(w) || 0)
  const vd = Number(cfg.vol_divisor) || 0
  const vol = Number(volumeCm3) || 0
  if (vd > 0 && vol > 0) weight = Math.max(weight, Math.round((vol / vd) * 1000) / 1000)
  const labelFee = Math.max(0, Number(cfg.label_fee) || 0)
  const mode = cfg.mode || 'tiered'
  if (mode === 'zone') {
    const zones = expressNormZones(cfg.zones)
    if (!zones.length) return Math.round(labelFee * 100) / 100
    let z = null
    const key = String(zone || '').trim()
    if (key) {
      z = zones.find((x) => x.name === key)
      if (!z) {
        const nk = expressNormProv(key)
        z = zones.find((x) => (x.provinces || []).some((p) => {
          const np = expressNormProv(p)
          return np && (np === nk || key.includes(np) || np.includes(nk))
        }))
      }
    }
    if (!z) z = zones[0]
    let base = 0
    const hit = z.tiers.find((t) => weight <= t.max_kg + 1e-9)
    if (hit) base = hit.fee
    else if (z.over_mode === 'step') {
      const last = z.tiers.length ? z.tiers[z.tiers.length - 1] : null
      const step = Number(z.over_step_kg) > 0 ? Number(z.over_step_kg) : 1
      if (last) {
        const over = Math.max(0, weight - last.max_kg)
        base = last.fee + Math.ceil(Math.round((over / step) * 1e9) / 1e9) * z.over_price
      } else {
        base = Math.ceil(Math.round((weight / step) * 1e9) / 1e9) * z.over_price
      }
    } else {
      base = weight * z.over_price
    }
    return Math.round((base + labelFee) * 100) / 100
  }
  if (mode === 'flat') return Math.round((weight * (Number(cfg.rate_per_kg) || 0) + labelFee) * 100) / 100
  const step = Number(cfg.extra_step_kg) > 0 ? Number(cfg.extra_step_kg) : 1
  const extra = Number(cfg.per_extra_kg) || 0
  const roundUp = cfg.round_up !== false
  if (mode === 'steps') {
    const tiers = expressNormTiers(cfg.tiers)
    if (tiers.length) {
      for (const t of tiers) {
        if (weight <= t.max_kg + 1e-9) return Math.round((t.fee + labelFee) * 100) / 100
      }
      const last = tiers[tiers.length - 1]
      const over = Math.max(0, weight - last.max_kg)
      if (over <= 1e-9) return Math.round((last.fee + labelFee) * 100) / 100
      const units = roundUp ? Math.ceil(Math.round((over / step) * 1e9) / 1e9) : (over / step)
      return Math.round((last.fee + units * extra + labelFee) * 100) / 100
    }
  }
  const fk = Number(cfg.first_kg) > 0 ? Number(cfg.first_kg) : 1
  const firstFee = Number(cfg.first_kg_fee) || 0
  const over = Math.max(0, weight - fk)
  if (over <= 1e-9) return Math.round((firstFee + labelFee) * 100) / 100
  const units = roundUp ? Math.ceil(Math.round((over / step) * 1e9) / 1e9) : (over / step)
  return Math.round((firstFee + units * extra + labelFee) * 100) / 100
}
