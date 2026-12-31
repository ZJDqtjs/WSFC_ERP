const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const source = fs.readFileSync(require.resolve("../static/js/07-finance.js"), "utf8");

function report(api) {
  const elements = {
    repLoading: { style: {} }, repRangeHint: {}, repBasisContent: { insertAdjacentHTML() {} },
    repDateFrom: { value: "2026-12-01" }, repDateTo: { value: "2026-12-30" },
  };
  const ctx = vm.createContext({
    api, AbortController, setTimeout, clearTimeout, localStorage: { getItem() {} },
    document: { querySelector() {}, querySelectorAll: () => [] },
    $: id => elements[id], fmtMoney: String, fmtNum: String, esc: String,
    toast: assert.fail,
  });
  vm.runInContext(source, ctx);
  return { ctx, elements };
}

test("basis renders without requesting compact summary or blocking controls", async () => {
  const calls = [];
  const { ctx, elements } = report(async path => {
    calls.push(path);
    return { warehouses: [{ warehouse: { name: "昆明蔬菜仓" } }] };
  });
  const pending = ctx.loadReport();
  assert.equal(elements.repLoading.style.display, "none");
  await pending;
  assert.equal(calls.length, 1);
  assert.match(calls[0], /^\/api\/report\/basis\?/);
  assert.match(elements.repRangeHint.textContent, /昆明蔬菜仓/);
});

test("a failed overview remains retryable and a stalled request is aborted", async () => {
  const { ctx, elements } = report(async () => { throw new Error("断线"); });
  await ctx.loadReport();
  assert.match(elements.repBasisContent.innerHTML, /重试/);
  assert.equal(vm.runInContext("REP_TAB_LOADED.size", ctx), 0);
  ctx.api = (url, method, body, { signal }) => new Promise((resolve, reject) =>
    signal.addEventListener("abort", () => reject(signal.reason)));
  await assert.rejects(ctx.repFetch("/test", 5), /超时/);
});
