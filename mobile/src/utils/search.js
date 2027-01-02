/**
 * 多关键词、#分类/标签 与 !排除 搜索工具（与桌面端 04-products.js 口径一致）。
 * - 「；」「;」分隔平行 OR 组（例：「牛油果；芒果」）
 * - 「：」「:」、空格、逗号、顿号、竖线分隔递进 AND 条件（例：「牛油果：进口」）
 * - 「#」「＃」开头的词按商品分类/标签筛选（关联结算订单商品自动回退匹配关联库存品的分类）
 * - 「!」「！」开头的词表示排除（纯排除段全局生效，例：「聚水潭出库；！刷单」「！#刷单」）
 */

export function splitSearchKeywords(raw) {
  const normalized = String(raw || '')
    .toLowerCase()
    .replace(/(^|[；;：:，,、\s|｜])([!！])\s+/g, '$1$2')
  const groups = normalized
    .split(/[；;]+/)
    .map((g) => g.split(/[：:，,、\s|｜]+/).filter(Boolean))
    .filter((g) => g.length)
  const flat = groups.flat()
  flat.groups = groups
  return flat
}

function buildIndex(list) {
  const rawById = new Map()
  for (const p of list) {
    if (p && p.id != null) rawById.set(p.id, String(p.category || '').trim())
  }
  const byId = new Map()
  const byName = new Map()
  const addName = (nm, cats) => {
    const k = String(nm || '').trim().toLowerCase()
    if (!k || !cats.length) return
    let set = byName.get(k)
    if (!set) { set = new Set(); byName.set(k, set) }
    for (const c of cats) set.add(c)
  }
  for (const p of list) {
    if (!p) continue
    const cats = []
    const own = String(p.category || '').trim()
    if (own) cats.push(own)
    else {
      const sids = []
      if (p.stock_product_id) sids.push(p.stock_product_id)
      if (Array.isArray(p.stock_links)) {
        for (const l of p.stock_links) if (l && l.product_id) sids.push(l.product_id)
      }
      if (Array.isArray(p.stock_schemes)) {
        for (const sc of p.stock_schemes) {
          for (const l of (sc && sc.links) || []) if (l && l.product_id) sids.push(l.product_id)
        }
      }
      for (const sid of sids) {
        const sc = rawById.get(sid)
        if (sc && !cats.includes(sc)) cats.push(sc)
      }
    }
    byId.set(p.id, cats)
    addName(p.name, cats)
  }
  return { byId, byName }
}

export function prodCatsOf(idOrObj, products = [], extraCat = '') {
  const idx = buildIndex(Array.isArray(products) ? products : [])
  const out = new Set()
  const pushStr = (s) => {
    for (const part of String(s || '').split(/[；;，,、/\s]+/)) {
      const t = part.trim()
      if (t) out.add(t)
    }
  }
  let pid = null
  let name = ''
  if (idOrObj && typeof idOrObj === 'object') {
    if (idOrObj.category) pushStr(idOrObj.category)
    if (idOrObj.product_category) pushStr(idOrObj.product_category)
    pid = idOrObj.product_id != null ? idOrObj.product_id : idOrObj.id
    name = idOrObj.product_name || idOrObj.name || ''
  } else {
    pid = idOrObj
  }
  if (extraCat) pushStr(extraCat)
  if (pid != null && idx.byId.has(pid)) {
    for (const c of idx.byId.get(pid)) out.add(c)
  }
  if (name) {
    const byN = idx.byName.get(String(name).trim().toLowerCase())
    if (byN) for (const c of byN) out.add(c)
  }
  return [...out]
}

function parseSearchToken(rawToken) {
  let s = String(rawToken || '').trim()
  let neg = false
  let isTag = false
  while (s) {
    if (s.startsWith('!') || s.startsWith('！')) {
      neg = true
      s = s.slice(1).trim()
    } else if (s.startsWith('#') || s.startsWith('＃')) {
      isTag = true
      s = s.slice(1).trim()
    } else {
      break
    }
  }
  return { neg, isTag, target: s }
}

export function searchHit(hay, kwsOrRaw, cats = []) {
  const kws = Array.isArray(kwsOrRaw) ? kwsOrRaw : splitSearchKeywords(kwsOrRaw)
  const groups = (kws && kws.groups) || (kws && kws.length ? [kws] : [])
  if (!groups.length) return true
  const text = Array.isArray(hay) ? hay.filter(Boolean).join(' ').toLowerCase() : String(hay || '').toLowerCase()
  let catList = null
  const getCats = () => {
    if (catList !== null) return catList
    const raw = Array.isArray(cats) ? cats : (cats ? [cats] : [])
    catList = raw
      .flatMap((c) => String(c || '').split(/[；;，,、/\s]+/))
      .map((c) => c.trim().toLowerCase())
      .filter(Boolean)
    return catList
  }
  const hitAtom = (tok) => {
    if (!tok.target) return true
    const matched = tok.isTag
      ? getCats().some((c) => c.includes(tok.target))
      : text.includes(tok.target)
    return tok.neg ? !matched : matched
  }
  const posGroups = []
  const globalExcludes = []
  for (const g of groups) {
    const parsed = g.map(parseSearchToken)
    if (parsed.every((t) => t.neg)) {
      for (const t of parsed) if (t.target) globalExcludes.push(t)
    } else {
      posGroups.push(parsed)
    }
  }
  const posOk = !posGroups.length || posGroups.some((g) => g.every(hitAtom))
  if (!posOk) return false
  return globalExcludes.every(hitAtom)
}

/** 拼接商品可搜索文本（含编码、多端编码/店铺/分档、仓储方、关联库存名）。 */
export function prodSearchHay(p) {
  if (!p) return ''
  const parts = [p.name, p.category, p.code, p.warehouse_party, p.stock_product_name]
  if (Array.isArray(p.codes)) {
    for (const c of p.codes) {
      if (c) parts.push(c.code, c.shop, c.label)
    }
  }
  if (Array.isArray(p.stock_schemes)) {
    for (const sc of p.stock_schemes) {
      if (!sc) continue
      parts.push(sc.name)
      for (const l of sc.links || []) if (l && l.name) parts.push(l.name)
    }
  }
  return parts.filter(Boolean).join(' ')
}
