const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");

const productsSrc = fs.readFileSync(require.resolve("../static/js/04-products.js"), "utf8");
const financeSrc = fs.readFileSync(require.resolve("../static/js/07-finance.js"), "utf8");

function makeHarness(rows) {
  const elements = {
    repProductTable: { innerHTML: "" },
    repGoodsKw: { value: "" },
    repGoodsBusiness: { value: "all" },
    repGoodsOnly: { checked: false },
    repGoodsNoDelivery: { checked: false },
    repGoodsHint: { textContent: "" },
    repSpecTable: { innerHTML: "" },
    repSpecSumBar: { style: {}, innerHTML: "" },
    repConsumeKindSeg: { style: {}, innerHTML: "" },
    repSpecKw: { value: "" },
  };
  const ctx = vm.createContext({
    PRODUCTS: [],
    REP_CONSUME_SUB: "all",
    localStorage: { getItem() {}, removeItem() {} },
    sessionStorage: { getItem() {}, setItem() {} },
    document: { querySelector() {}, querySelectorAll: () => [] },
    $: (id) => elements[id],
    applyTableSort: (_t, list) => list,
    sortArrow: () => "",
    costSplitText: () => "",
    fmtMoney: (v) => `¥${Number(v || 0).toFixed(2)}`,
    fmtNum: String,
    esc: String,
    toast: () => {},
  });
  vm.runInContext(productsSrc, ctx);
  vm.runInContext(financeSrc, ctx);
  ctx.__rows = rows;
  vm.runInContext("REP_PROD_ROWS = __rows;", ctx);
  return { ctx, elements };
}

const SAMPLE_ROWS = [
  { name: "葫芦中果2个", spec: "未关联库存，待匹配", is_brush: true, source: "聚水潭出库", category: "水果", is_goods_category: true, qty: 206, amount: 4748.96, total_cogs: 4922.39, goods_cogs: 0 },
  { name: "高山土豆5斤", spec: "5斤装", is_dropship: true, source: "手动出库", category: "蔬菜", is_goods_category: true, qty: 30, amount: 600, total_cogs: 420, goods_cogs: 400 },
  { name: "云南芒果3斤", spec: "中果", source: "聚水潭出库", category: "水果", is_goods_category: true, qty: 50, amount: 1500, total_cogs: 900, goods_cogs: 800 },
  { name: "红富士苹果", spec: "精装礼盒", is_warehouse_in: true, source: "入仓", category: "水果", is_goods_category: true, qty: 20, amount: 1000, total_cogs: 700, goods_cogs: 650 },
  { name: "货损补款单", spec: "", is_recovery: true, source: "手动出库", category: "", is_goods_category: false, qty: 1, amount: 120, total_cogs: 0, goods_cogs: 0 },
];

test("repGoodsKw matches way tags (刷单 / 代发 / 库存 / 入仓送货 / 货款回收) and multi-keyword queries", () => {
  const { ctx, elements } = makeHarness(SAMPLE_ROWS);
  const run = (kw, business = "all") => {
    elements.repGoodsKw.value = kw;
    elements.repGoodsBusiness.value = business;
    ctx.renderReportGoods();
    return elements.repProductTable._rows.map((r) => r.name);
  };

  assert.deepEqual(run("刷单"), ["葫芦中果2个"]);
  assert.deepEqual(run("代发"), ["高山土豆5斤"]);
  assert.deepEqual(run("库存出库"), ["云南芒果3斤"]);
  assert.deepEqual(run("自发"), ["云南芒果3斤"]);
  assert.deepEqual(run("库存"), ["葫芦中果2个", "云南芒果3斤"]);
  assert.deepEqual(run("入仓"), ["红富士苹果"]);
  assert.deepEqual(run("入仓送货"), ["红富士苹果"]);
  assert.deepEqual(run("货款回收"), ["货损补款单"]);
  assert.deepEqual(run("刷单；代发"), ["葫芦中果2个", "高山土豆5斤"]);
  assert.deepEqual(run("代发：土豆"), ["高山土豆5斤"]);
  assert.deepEqual(run("聚水潭"), ["葫芦中果2个", "云南芒果3斤"]);
  assert.deepEqual(run("#蔬菜"), ["高山土豆5斤"]);
  assert.deepEqual(run("#代发"), ["高山土豆5斤"]);
  assert.deepEqual(run("#刷单"), ["葫芦中果2个"]);
  assert.deepEqual(run("#库存"), ["云南芒果3斤"]);
  assert.deepEqual(run("#库存出库"), ["云南芒果3斤"]);
  assert.deepEqual(run("#自发"), ["云南芒果3斤"]);
  assert.deepEqual(run("#入仓"), ["红富士苹果"]);
  assert.deepEqual(run("#入仓送货"), ["红富士苹果"]);
  assert.deepEqual(run("#货款回收"), ["货损补款单"]);
  assert.deepEqual(run("#聚水潭"), ["葫芦中果2个", "云南芒果3斤"]);
  assert.deepEqual(run("#刷单；#代发"), ["葫芦中果2个", "高山土豆5斤"]);
  assert.deepEqual(run("#蔬菜：#代发"), ["高山土豆5斤"]);
  assert.deepEqual(run("", "brush"), ["葫芦中果2个"]);
  assert.equal(elements.repGoodsHint.textContent, "匹配 1 / 5 个商品");
});

test("exclamation (!) / ！ exclusion syntax works globally, per-group, standalone, and with #tag", () => {
  const rows = [
    ...SAMPLE_ROWS,
    { name: "聚水潭代发番茄", spec: "3斤", is_dropship: true, source: "聚水潭出库", category: "蔬菜", is_goods_category: true, qty: 100, amount: 1200, total_cogs: 900, goods_cogs: 700 },
  ];
  const { ctx, elements } = makeHarness(rows);
  const run = (kw) => {
    elements.repGoodsKw.value = kw;
    ctx.renderReportGoods();
    return elements.repProductTable._rows.map((r) => r.name);
  };

  // User's exact example: 聚水潭出库；！刷单 === 聚水潭出库：库存出库；聚水潭出库：代发
  assert.deepEqual(run("聚水潭出库；！刷单"), ["云南芒果3斤", "聚水潭代发番茄"]);
  assert.deepEqual(run("聚水潭出库;!刷单"), ["云南芒果3斤", "聚水潭代发番茄"]);
  assert.deepEqual(run("聚水潭出库：！刷单"), ["云南芒果3斤", "聚水潭代发番茄"]);
  assert.deepEqual(run("聚水潭出库 ！ 刷单"), ["云南芒果3斤", "聚水潭代发番茄"]);
  assert.deepEqual(run("！刷单；聚水潭出库"), ["云南芒果3斤", "聚水潭代发番茄"]);
  assert.deepEqual(run("聚水潭出库；！#刷单"), ["云南芒果3斤", "聚水潭代发番茄"]);
  assert.deepEqual(run("聚水潭出库；#!刷单"), ["云南芒果3斤", "聚水潭代发番茄"]);

  // Multi-OR with global exclusion
  assert.deepEqual(run("库存出库；代发；！手动出库"), ["云南芒果3斤", "聚水潭代发番茄"]);
  // Standalone exclusion & multi-exclusion
  assert.deepEqual(run("！刷单"), ["高山土豆5斤", "云南芒果3斤", "红富士苹果", "货损补款单", "聚水潭代发番茄"]);
  assert.deepEqual(run("！刷单；！入仓；！货款回收"), ["高山土豆5斤", "云南芒果3斤", "聚水潭代发番茄"]);
  // Tag-only exclusion does not exclude spec text containing "库存"
  assert.deepEqual(run("！#库存"), ["葫芦中果2个", "高山土豆5斤", "红富士苹果", "货损补款单", "聚水潭代发番茄"]);
  // Per-group exclusion: (聚水潭出库 && !刷单) || 手动出库
  assert.deepEqual(run("聚水潭出库：！刷单；手动出库"), ["高山土豆5斤", "云南芒果3斤", "货损补款单", "聚水潭代发番茄"]);
  // Incomplete trailing exclamation while typing must not blank out results
  assert.deepEqual(run("聚水潭出库；！"), ["葫芦中果2个", "云南芒果3斤", "聚水潭代发番茄"]);
  assert.deepEqual(run("！"), rows.map((r) => r.name));
});

test("repProductTable tfoot displays pre-deduction revenue, deduction amount/rate, and way counts", () => {
  const rows = [
    { name: "商品A", spec: "3斤", source: "聚水潭出库", qty: 10, weight_kg: 15, amount: 970, gross_sales: 1000, total_cogs: 700, goods_cogs: 500, labor_cogs: 50, material_cogs: 50, express_cogs: 100 },
    { name: "商品B", spec: "5斤", is_dropship: true, source: "聚水潭出库", qty: 20, weight_kg: 50, amount: 1940, gross_sales: 2000, total_cogs: 1500, goods_cogs: 1200, express_cogs: 300 },
    { name: "商品C", spec: "2斤", is_brush: true, source: "聚水潭出库", qty: 5, weight_kg: 0, amount: 485, gross_sales: 500, total_cogs: 510, goods_cogs: 0, brush_cogs: 510 },
  ];
  const { ctx, elements } = makeHarness(rows);
  ctx.renderReportGoods();
  const html = elements.repProductTable.innerHTML;
  assert.match(html, /库存出库 1 · 代发 1 · 刷单 1/);
  assert.match(html, /刷单成本.*¥510\.00/);
  assert.match(html, /采购收入\(未扣点\) ¥3500\.00/);
  assert.match(html, /扣点 ¥105\.00 \(3\.00%\)/);
  assert.match(html, /未扣点 48\.6%/);
});

test("repSpecKw also matches #tag in spec rank and inventory consumption views", () => {
  const { ctx, elements } = makeHarness([]);
  ctx.__specData = {
    specs: [
      { name: "番茄3斤", orders: 10, qty: 10, dropship_qty: 10, category: "蔬菜" },
      { name: "彩椒3斤", orders: 8, qty: 8, dropship_qty: 0, category: "蔬菜" },
    ],
    rows: [{ date: "2026-11-01", cells: {} }],
    totals: { days: 1, orders: 18, qty: 18, dropship_qty: 10 },
  };
  ctx.__consData = {
    items: [
      { name: "5号纸箱", kind: "包材", category: "包材", qty: 100, amount: 95, movement_count: 10 },
      { name: "云南芒果", kind: "商品库存", category: "水果", qty: 50, amount: 800, movement_count: 20 },
    ],
  };
  vm.runInContext("REP_SPEC_DATA = __specData; REP_CONS_DATA = __consData;", ctx);

  elements.repSpecKw.value = "#代发";
  ctx.renderSpecView();
  assert.match(elements.repSpecTable.innerHTML, /番茄3斤/);
  assert.doesNotMatch(elements.repSpecTable.innerHTML, /彩椒3斤/);

  elements.repSpecKw.value = "#纯代发";
  ctx.renderSpecView();
  assert.match(elements.repSpecTable.innerHTML, /番茄3斤/);

  elements.repSpecKw.value = "#库存出库";
  ctx.renderConsumeView();
  assert.match(elements.repSpecTable.innerHTML, /云南芒果/);
  assert.doesNotMatch(elements.repSpecTable.innerHTML, /5号纸箱/);
});
