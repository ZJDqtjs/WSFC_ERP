<template>
  <div class="sub-page">
    <van-nav-bar title="财务报表" left-arrow fixed placeholder @click-left="goBack" />
    <div style="padding:12px;">
      <!-- 紧凑筛选卡：日期 + 快捷胶囊 + 范围 + 口径 -->
      <div v-if="decoupledNet" class="card" style="cursor:pointer;" @click="$router.push('/ledger?tab=profit')">
        <div class="row">
          <div class="grow">
            <div class="muted" style="font-size:11.5px;">管理账本月净利（财务实付解耦口径）</div>
            <div class="bold mono" style="font-size:18px;margin-top:2px;" :class="num(decoupledNet.net_profit) >= 0 ? 'down' : 'up'">
              {{ fmtMoney(decoupledNet.net_profit) }}
            </div>
          </div>
          <van-button size="mini" plain type="primary">看 8 步利润桥 →</van-button>
        </div>
      </div>

      <div class="card">
        <div class="row wrap" style="gap:6px;">
          <van-field v-model="df" type="date" placeholder="起" class="m-date" />
          <van-field v-model="dt" type="date" placeholder="止" class="m-date" />
          <van-button size="small" type="primary" @click="load">查询</van-button>
        </div>
        <div class="chip-row mt8">
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'yesterday' }" @click="quick('yesterday')">昨天</button>
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'today' }" @click="quick('today')">今天</button>
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'month' }" @click="quick('month')">本月</button>
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'lastmonth' }" @click="quick('lastmonth')">上月</button>
          <button type="button" class="chip-btn" :class="{ active: quickKey === 'all' }" @click="quick('all')">全部</button>
          <span class="grow"></span>
          <button type="button" class="chip-btn" :class="{ active: scope === 'all' }" @click="setScope('all')">全仓</button>
          <button type="button" class="chip-btn" :class="{ active: scope === 'one' }" @click="setScope('one')">单仓</button>
        </div>
        <div class="row mt8" style="gap:8px;">
          <van-field
            v-if="tab === 'goods'"
            v-model="gkw"
            clearable
            placeholder="筛选商品 / 规格 / #刷单 / #代发…"
            class="m-input grow"
          />
          <button v-if="scope === 'one'" type="button" class="chip-btn active" @click="whShow = true">
            {{ whName }} ▾
          </button>
        </div>
        <div class="row mt8" style="justify-content:space-between;">
          <span class="muted" style="display:inline-flex;align-items:center;">
            {{ excludeOther ? '排除其他收支' : '含其他收支' }}
            <HelpTip title="报表口径" text="开启「排除其他收支」后只看商品售卖利润，不计入零散其他收支。切换查看分仓仅切换报表数据，不改变当前工作分仓。" />
          </span>
          <van-switch v-model="excludeOther" size="18" @update:model-value="onExcludeOther" />
        </div>
      </div>

      <!-- 商品筛选生效时的提示条：给出该商品的销量 / 销售额 / 成本 / 毛利（两种视角通用） -->
      <div v-if="gkwQ && tab === 'goods'" class="gfilter">
        <div class="row">
          <van-icon name="filter-o" />
          <span class="grow">已筛选商品「<b>{{ gkwTrim }}</b>」· 匹配 <b>{{ gTotal.n }}</b> 个</span>
          <van-button size="mini" plain @click="clearGkw">清除</van-button>
        </div>
        <div class="muted" style="margin-top:4px;">
          <template v-if="gTotal.n">
            销量 {{ fmtNum(gTotal.qty) }} · 销售额 {{ fmtMoney(gTotal.amount) }} · 总成本 {{ fmtMoney(gTotal.cogs) }} ·
            毛利 <b :class="gTotal.gross >= 0 ? 'up' : 'down'">{{ fmtMoney(gTotal.gross) }}</b>
            <template v-if="gTotal.rate != null"> · 毛利率 {{ gTotal.rate.toFixed(1) }}%</template>
          </template>
          <template v-else>本期没有匹配「{{ gkwTrim }}」的商品销售记录</template>
        </div>
        <div class="muted" style="margin-top:2px;">
          上面的汇总卡仍是整期全部商品的口径；只看这个商品请切到「商品」分区。
          <a style="color:#1989fa;" @click="tab = 'goods'">看商品明细 ›</a>
        </div>
      </div>

      <!-- 分区 tab：全仓总览 / 单仓总览 两种视角都用（数据源由请求的 wh 决定） -->
      <div class="seg">
        <div class="seg-item" :class="{ active: tab === 'basis' }" @click="selectTab('basis')">口径总览</div>
        <div class="seg-item" :class="{ active: tab === 'summary' }" @click="selectTab('summary')">经营汇总 · 含送货</div>
        <div class="seg-item" :class="{ active: tab === 'cash' }" @click="selectTab('cash')">现金流</div>
        <div class="seg-item" :class="{ active: tab === 'balance' }" @click="selectTab('balance')">余额</div>
        <div class="seg-item" :class="{ active: tab === 'expense' }" @click="selectTab('expense')">支出</div>
        <div class="seg-item" :class="{ active: tab === 'goods' }" @click="selectTab('goods')">商品</div>
        <div class="seg-item" :class="{ active: tab === 'flow' }" @click="selectTab('flow')">流水</div>
      </div>

      <template v-if="tab === 'basis'">
        <div class="card">
          <div class="card-title">业务口径核对</div>
          <div v-if="basisLoading" class="muted">正在核对金额…</div>
          <div v-else-if="basisError" class="empty">{{ basisError }}</div>
          <template v-else-if="basis">
            <div v-if="basis.failed?.length" class="muted">部分分仓读取失败，金额不完整。</div>
            <div class="stat-grid">
              <div class="stat accent"><div class="label">正常库存出库 · 商品结转成本</div><div class="value">{{ fmtMoney(basisSum('stock', 'goods_cost')) }}</div></div>
              <div class="stat"><div class="label">正常代发 · 商品成本</div><div class="value">{{ fmtMoney(basisSum('dropship', 'goods_cost')) }}</div></div>
              <div class="stat"><div class="label">正常出库 · 扣点后货款</div><div class="value">{{ fmtMoney(basisSum('stock', 'sales_net') + basisSum('dropship', 'sales_net')) }}</div></div>
            </div>
            <p class="muted">按出库日期统计，排除未回款、刷单、货款回收和入仓。商品结转成本可能含采购批次运卸费。</p>
            <div v-for="w in basis.warehouses" :key="w.warehouse.key" class="list-item">
              <div class="bold">{{ w.warehouse.name }}</div>
              <div v-for="r in w.sales" :key="r.business + r.payment" class="item-meta">
                {{ basisLabels[r.business] }} · {{ r.payment === 'included' ? '纳入' : '未回款' }} · 货款 {{ fmtMoney(r.sales_net) }} · 商品成本 {{ fmtMoney(r.goods_cost) }}
              </div>
            </div>
          </template>
        </div>
        <div v-if="basis && !basisLoading && !basisError" class="card">
          <div class="card-title">入仓送货 · 按送货日期</div>
          <div v-for="w in basis.warehouses" :key="w.warehouse.key">
            <div v-for="r in w.delivery" :key="String(r.linked) + r.payment" class="list-item">
              <div>{{ w.warehouse.name }} · {{ r.linked ? '已关联库存' : '未关联库存' }} · {{ r.payment === 'included' ? '纳入' : '未付款' }}</div>
              <div class="item-meta">送货 {{ fmtMoney(r.delivery_net) }} · 商品成本 {{ fmtMoney(r.goods_cost) }} · 运费 {{ fmtMoney(r.freight) }} · 包材 {{ fmtMoney(r.pack) }} · 固定费用 {{ fmtMoney(r.fixed) }}</div>
            </div>
          </div>
          <p class="muted">京东实际成交见广告利润的成交口径。未关联库存的送货没有商品扣减流水。</p>
          <div class="card-title">商品库存扣减 · 按流水日期</div>
          <div v-for="w in basis.warehouses" :key="w.warehouse.key">
            <div v-for="r in w.inventory" :key="r.source" class="item-meta">{{ w.warehouse.name }} · {{ basisSources[r.source] }} · {{ fmtMoney(r.amount) }}</div>
          </div>
          <div class="chip-row mt8">
            <van-button size="mini" plain @click="loadBasisDiff('stock')">出库差异单</van-button>
            <van-button size="mini" plain @click="loadBasisDiff('delivery')">关联入仓差异单</van-button>
          </div>
          <p v-if="diffMessage" class="muted">{{ diffMessage }}</p>
          <div v-for="r in basisDiff" :key="r.warehouse + r.code" class="list-item">
            <div>{{ r.warehouse }} · {{ r.code }} · {{ r.date }}</div>
            <div class="item-meta">单据 {{ fmtMoney(r.document_cost) }} · 流水 {{ r.movement_cost == null ? '无关联' : fmtMoney(r.movement_cost) }} · 差额 {{ r.difference }}</div>
          </div>
          <div class="card-title mt8">采购货款拆分</div>
          <p class="muted">正常库存出库按 FIFO 批次追溯。无法核实的金额保留为未拆分。</p>
          <van-button size="small" plain :loading="purchaseLoading" @click="loadPurchaseParts">计算批次构成</van-button>
          <p v-if="purchaseError" class="muted">{{ purchaseError }}</p>
          <div v-for="r in purchaseParts" :key="r.warehouse" class="list-item">
            <div>{{ r.warehouse }} · 销售行成本 {{ fmtMoney(r.sales_cost) }}</div>
            <div class="item-meta">采购货款 {{ fmtMoney(r.purchase_goods) }} · 批次费用 {{ fmtMoney(r.capitalized_fees) }} · 未拆分 {{ fmtMoney(r.unallocated) }} · 单据差额 {{ fmtMoney(r.document_adjustment) }}</div>
            <details><summary>未拆分原因</summary>
              <div v-for="(v, k) in r.unallocated_reasons" :key="k" class="item-meta">
                {{ purchaseReason(k) }} · {{ v.count }} 笔 · {{ fmtMoney(v.amount) }}
                <details v-if="v.samples?.length"><summary>流水示例</summary>
                  <div v-for="s in v.samples" :key="s.movement_id">{{ s.product_name || s.product_id || '未知商品' }} · {{ s.date }} · 流水 #{{ s.movement_id }}</div>
                </details>
              </div>
            </details>
          </div>
        </div>
      </template>

      <!-- 汇总 -->
      <template v-if="tab === 'summary'">
      <!-- 全仓总览：全仓合计 + 各分仓收入 / 支出 / 利润（支出/商品/流水分区用 wh=all 的合并数据） -->
      <template v-if="scope === 'all'">
        <div class="stat-grid" style="margin-bottom:12px;">
          <div class="stat accent"><div class="label">全仓销售收入</div><div class="value">{{ fmtMoney(allTot.revenue) }}</div><div class="sub">{{ allTot.orders || 0 }} 单 · {{ allTot.warehouse_count || 0 }} 个分仓</div></div>
          <div class="stat warn"><div class="label">全仓结转成本</div><div class="value">{{ fmtMoney(allTot.cogs) }}</div><div class="sub">毛利 {{ fmtMoney(allTot.gross) }}（{{ pct(allTot.gross, allTot.revenue) }}）</div></div>
          <div class="stat danger"><div class="label">全仓支出</div><div class="value">{{ fmtMoney(allTot.total_expense) }}</div><div class="sub">采购 {{ fmtMoney(allTot.purchase) }} ＋ 期间费用 {{ fmtMoney(allTot.expense) }}</div></div>
          <div class="stat" :class="num(allTot.net_profit) >= 0 ? 'success' : 'danger'"><div class="label">全仓净利润</div><div class="value">{{ fmtMoney(allTot.net_profit) }}</div><div class="sub">净利率 {{ pct(allTot.net_profit, allTot.revenue) }}</div></div>
        </div>
        <div class="card">
          <div class="card-title"><span class="grow">各分仓收入 / 支出 / 利润</span></div>
          <div v-if="!allItems.length" class="empty">暂无分仓数据</div>
          <div v-for="w in allItems" :key="w.key" class="list-item" @click="viewWarehouse(w.key)">
            <div class="row">
              <span class="grow item-title">
                {{ w.name }}
                <van-tag v-if="w.key === allCurrent" type="primary" plain style="margin-left:6px;">当前</van-tag>
              </span>
              <span class="bold" :class="num(w.net_profit) >= 0 ? 'up' : 'down'">{{ fmtMoney(w.net_profit) }}</span>
            </div>
            <div class="item-meta">收入 {{ fmtMoney(w.revenue) }} · 成本 {{ fmtMoney(w.cogs) }} · 毛利 {{ fmtMoney(w.gross) }}（{{ pct(w.gross, w.revenue) }}）</div>
            <div class="item-meta">期间费用 {{ fmtMoney(w.expense) }} · 采购 {{ fmtMoney(w.purchase) }} · 订单 {{ w.orders || 0 }} · 库存 {{ fmtMoney(w.stock_value) }}</div>
            <div v-if="w.error" class="item-meta down">{{ w.error }}</div>
          </div>
          <div v-if="allItems.length" class="row" style="margin-top:8px;">
            <span class="grow bold">全仓合计</span>
            <span class="bold" :class="num(allTot.net_profit) >= 0 ? 'up' : 'down'">{{ fmtMoney(allTot.net_profit) }}</span>
          </div>
        </div>
        <div class="muted" style="font-size:12px;padding:2px;">
          每个分仓独立账套，只统计「已付款」单据{{ allPendingText }}。点任一分仓可看它的单仓明细。
        </div>
      </template>

      <!-- 单仓总览：以下为原有内容（汇总 / 支出 / 商品 / 流水） -->
      <template v-else>
      <div class="stat-grid" style="margin-bottom:12px;">
        <div class="stat accent">
          <div class="label">销售收入</div>
          <div class="value">{{ fmtMoney(rep.revenue) }}</div>
          <div class="sub">{{ rep.order_count || 0 }} 单<template v-if="rep.warehouse_in_count"> · 入仓 {{ rep.warehouse_in_count }}</template></div>
        </div>
        <div class="stat warn">
          <div class="label">结转成本</div>
          <div class="value">{{ fmtMoney(rep.cogs) }}</div>
          <div class="sub">含关联结算 {{ fmtMoney(rep.pack_cost_total) }}<template v-if="rep.warehouse_in_cogs"> · 入仓 {{ fmtMoney(rep.warehouse_in_cogs) }}</template></div>
        </div>
        <div class="stat success"><div class="label">毛利</div><div class="value">{{ fmtMoney(rep.gross_profit) }}</div><div class="sub">{{ rep.revenue ? ((rep.gross_profit / rep.revenue) * 100).toFixed(1) + '%' : '—' }}</div></div>
        <div v-if="num(rep.brush_cost)" class="stat danger">
          <div class="label">刷单成本</div>
          <div class="value">{{ fmtMoney(rep.brush_cost) }}</div>
          <div class="sub">本金 {{ fmtMoney(rep.brush_input_cost) }} · 费 {{ fmtMoney(rep.brush_fee_cost) }}</div>
        </div>
        <div class="stat danger">
          <div class="label">期间费用</div>
          <div class="value">{{ fmtMoney(rep.expense) }}</div>
          <div class="sub">其他 {{ fmtMoney(rep.other_expense) }} · 手工 {{ fmtMoney(rep.manual_expense) }}<template v-if="num(rep.ad_prepay_expense)"> · 含广告充值 {{ fmtMoney(rep.ad_prepay_expense) }}</template></div>
        </div>
        <div class="stat" :class="rep.net_profit >= 0 ? 'success' : 'danger'"><div class="label">净利润</div><div class="value">{{ fmtMoney(rep.net_profit) }}</div></div>
        <div class="stat"><div class="label">本期进货</div><div class="value">{{ fmtMoney(rep.purchase) }}</div></div>
        <div class="stat danger"><div class="label">本期总支出</div><div class="value">{{ fmtMoney(rep.total_expense) }}</div><div class="sub">含采购 {{ fmtMoney(rep.purchase) }}</div></div>
      </div>
      <div v-if="rep.brush_excluded" class="alert warn" style="margin-bottom:10px;">
        当前口径已排除刷单（{{ rep.brush_excluded }}）
      </div>
      <div class="stat-grid cols2" style="margin-bottom:12px;">
        <div class="stat accent"><div class="label">当前库存总值</div><div class="value">{{ fmtMoney(rep.stock_value) }}</div></div>
        <div class="stat"><div class="label">本期入库单数</div><div class="value">{{ rep.inbound_count || 0 }}</div></div>
      </div>

      <!-- 销售成本构成 -->
      <div class="card">
        <div class="card-title"><span class="grow">销售成本构成</span><span class="muted">{{ rep.cogs ? '合计 ' + fmtMoney(rep.cogs) : '' }}</span></div>
        <div v-if="!rep.cogs" class="empty">本期无销售成本</div>
        <template v-else>
          <div class="cost-stack">
            <span
              v-for="(r, i) in costRows.filter((x) => x.value > 0)"
              :key="i"
              :style="{ width: pctOf(r.value) + '%', background: r.color }"
            ></span>
          </div>
          <div v-for="(r, i) in costRows" :key="i" class="list-item">
            <div class="row">
              <span class="dot" :style="{ background: r.color }"></span>
              <span class="grow item-title">
                {{ r.name }}
                <van-tag v-if="r.tag" type="warning" plain style="margin-left:4px;">{{ r.tag }}</van-tag>
              </span>
              <span class="bold">{{ fmtMoney(r.value) }}</span>
            </div>
            <div class="item-meta">
              {{ pctOf(r.value).toFixed(1) }}% · {{ r.tag ? '出库时按包装清单自动结算，已计入结转成本' : '销售商品本身的先进先出成本' }}
            </div>
          </div>
          <div class="divider"></div>
          <div class="row">
            <span class="grow bold">结转成本合计</span>
            <span class="bold">{{ fmtMoney(rep.cogs) }}</span>
          </div>
          <div v-if="!rep.pack_cost_total" class="alert warn">
            本期没有包材 / 人工 / 快递等关联结算成本。若商品已配置包装清单，请确认出库时是否生成了关联结算行。
          </div>
        </template>
      </div>
      </template>   <!-- /单仓总览·汇总 -->

      </template>

      <!-- 现金流量表（直接法·实收实付）：与利润表分开，只认已经收/付的钱 -->
      <template v-else-if="tab === 'cash'">
        <div class="card">
          <div class="card-title">
            <span class="grow">现金流量表（经营收付）</span>
            <van-button size="mini" plain icon="replay" :loading="cashLoading" @click="loadCashflow(true)">刷新</van-button>
          </div>
          <div class="muted" style="margin-bottom:8px;">{{ cashHint }}</div>
          <div v-if="cashLoading && !cash" class="empty">加载中…</div>
          <div v-else-if="cashError" class="alert warn">{{ cashError }}</div>
          <template v-else-if="cash">
            <div class="stat-grid" style="margin-bottom:12px;">
              <div class="stat accent"><div class="label">期初账面现金</div><div class="value">{{ fmtMoney(cash.opening_cash) }}</div><div class="sub">累计净现金流</div></div>
              <div class="stat success"><div class="label">经营流入</div><div class="value">{{ fmtMoney(cash.inflow && cash.inflow.total) }}</div><div class="sub">销售 / 入仓 / 其他</div></div>
              <div class="stat danger"><div class="label">经营流出</div><div class="value">{{ fmtMoney(cash.outflow && cash.outflow.total) }}</div><div class="sub">采购 / 代发 / 广告</div></div>
              <div class="stat" :class="num(cash.net) >= 0 ? 'success' : 'danger'"><div class="label">本期净现金流</div><div class="value">{{ fmtMoney(cash.net) }}</div><div class="sub">流入 − 流出</div></div>
              <div class="stat accent"><div class="label">期末账面现金</div><div class="value">{{ fmtMoney(cash.closing_cash) }}</div><div class="sub">期初 + 本期净额</div></div>
            </div>
            <div class="card-title" style="margin-top:4px;">经营活动现金流入</div>
            <div v-for="r in cashInRows" :key="r.name" class="list-item">
              <div class="row">
                <span class="grow item-title">{{ r.name }}</span>
                <span class="bold" :class="r.value < 0 ? 'down' : 'up'">{{ fmtMoney(r.value) }}</span>
              </div>
              <div v-if="r.desc" class="item-meta">{{ r.desc }}</div>
            </div>
            <div class="row" style="margin-top:6px;">
              <span class="grow bold">流入合计</span>
              <span class="bold">{{ fmtMoney(cash.inflow && cash.inflow.total) }}</span>
            </div>
            <div class="card-title" style="margin-top:12px;">经营活动现金流出</div>
            <div v-for="r in cashOutRows" :key="r.name" class="list-item">
              <div class="row">
                <span class="grow item-title">{{ r.name }}</span>
                <span class="bold" :class="r.value < 0 ? 'up' : 'down'">{{ fmtMoney(r.value) }}</span>
              </div>
              <div v-if="r.desc" class="item-meta">{{ r.desc }}</div>
            </div>
            <div class="row" style="margin-top:6px;">
              <span class="grow bold">流出合计</span>
              <span class="bold">{{ fmtMoney(cash.outflow && cash.outflow.total) }}</span>
            </div>
            <div class="divider"></div>
            <div class="row">
              <span class="grow bold">本期净现金流</span>
              <span class="bold" :class="num(cash.net) >= 0 ? 'up' : 'down'">{{ fmtMoney(cash.net) }}</span>
            </div>
            <template v-if="cash.warehouses && cash.warehouses.length">
              <div class="card-title" style="margin-top:12px;">各分仓现金流</div>
              <div v-for="w in cash.warehouses" :key="w.key" class="list-item">
                <div class="row">
                  <span class="grow item-title">{{ w.name || w.key }}</span>
                  <span class="bold" :class="num(w.net) >= 0 ? 'up' : 'down'">{{ fmtMoney(w.net) }}</span>
                </div>
                <div class="item-meta">期初 {{ fmtMoney(w.opening_cash) }} · 期末 {{ fmtMoney(w.closing_cash) }}</div>
              </div>
            </template>
          </template>
        </div>
      </template>

      <!-- 余额表：资产 / 往来 / 预付 / 盘点差异，与损益分开看 -->
      <template v-else-if="tab === 'balance'">
        <div class="card">
          <div class="card-title">
            <span class="grow">余额表（资产 / 往来 / 预付）</span>
            <van-button size="mini" plain icon="replay" :loading="balLoading" @click="loadBalance(true)">刷新</van-button>
          </div>
          <div class="muted" style="margin-bottom:8px;">{{ balHint }}</div>
          <div v-if="balLoading && !bal" class="empty">加载中…</div>
          <div v-else-if="balError" class="alert warn">{{ balError }}</div>
          <template v-else-if="bal">
            <div class="stat-grid" style="margin-bottom:12px;">
              <div class="stat accent"><div class="label">库存结存总值</div><div class="value">{{ fmtMoney(bal.inventory && bal.inventory.stock_value) }}</div><div class="sub">{{ (bal.inventory && bal.inventory.product_count) || 0 }} 种商品</div></div>
              <div class="stat danger"><div class="label">应付未付</div><div class="value">{{ fmtMoney(bal.payables && bal.payables.total) }}</div><div class="sub">要付出去</div></div>
              <div class="stat success"><div class="label">应收未收</div><div class="value">{{ fmtMoney(bal.receivables && bal.receivables.total) }}</div><div class="sub">要收进来</div></div>
              <div class="stat"><div class="label">广告账户余额</div><div class="value">{{ adBalanceText }}</div><div class="sub">jdfenxi 流水</div></div>
            </div>
            <div v-for="r in balRows" :key="r.name" class="list-item">
              <div class="row">
                <van-tag plain>{{ r.kind }}</van-tag>
                <span class="grow item-title" style="margin-left:6px;">{{ r.name }}</span>
                <span class="bold">{{ r.value == null ? '—' : fmtMoney(r.value) }}</span>
              </div>
              <div class="item-meta">{{ r.desc }}</div>
            </div>
            <template v-if="bal.warehouses && bal.warehouses.length">
              <div class="card-title" style="margin-top:12px;">各分仓余额</div>
              <div v-for="w in bal.warehouses" :key="w.key" class="list-item">
                <div class="row">
                  <span class="grow item-title">{{ w.name || w.key }}</span>
                  <span class="bold">库存 {{ fmtMoney(w.inventory && w.inventory.stock_value) }}</span>
                </div>
                <div class="item-meta">
                  应付 {{ fmtMoney(w.payables_total) }} · 应收 {{ fmtMoney(w.receivables_total) }} ·
                  盘点差异 {{ fmtMoney(w.count_diff && w.count_diff.net_value) }}
                </div>
              </div>
            </template>
            <div v-if="balWarnings" class="alert warn" style="margin-top:8px;">提示：{{ balWarnings }}</div>
          </template>
        </div>
      </template>

      <!-- 支出（期间费用 = 其他收支 + 手工记账） -->
      <template v-else-if="tab === 'expense'">
      <div class="card">
        <div class="card-title">
          <span class="grow">支出</span>
          <span class="bold up">{{ fmtMoney(rep.total_expense) }}</span>
        </div>
        <div class="muted" style="margin-bottom:8px;">
          采购 {{ fmtMoney(rep.purchase) }} + 其他收支 {{ fmtMoney(rep.other_expense) }} + 手工记账 {{ fmtMoney(rep.manual_expense) }}<template v-if="num(rep.brush_expense)"> + 刷单成本 {{ fmtMoney(rep.brush_expense) }}</template>；
          其中期间费用 {{ fmtMoney(rep.expense) }} 从毛利中扣减（采购已计入结转成本，不重复扣）
        </div>
        <div v-if="staleApi" class="alert warn" style="margin-bottom:8px;">
          明细数据缺失：后端未返回「按日 / 按月支出明细」或缺少采购字段，说明后端服务还是旧版本，请更新并重启后端后刷新。
        </div>
        <div class="seg" style="margin-bottom:8px;">
          <div class="seg-item" :class="{ active: expTab === 'cat' }" @click="expTab = 'cat'">按类型</div>
          <div class="seg-item" :class="{ active: expTab === 'day' }" @click="expTab = 'day'">按日</div>
          <div class="seg-item" :class="{ active: expTab === 'month' }" @click="expTab = 'month'">按月</div>
          <div class="seg-item" :class="{ active: expTab === 'item' }" @click="expTab = 'item'">逐笔</div>
        </div>

        <!-- 按类型：其他收支 + 手工记账 -->
        <template v-if="expTab === 'cat'">
          <div v-if="!rep.purchase && !Object.keys(rep.other_expenses || {}).length && !Object.keys(rep.manual_fees || {}).length" class="empty">本期无支出</div>
          <div v-if="rep.purchase" class="muted" style="margin:4px 0;">采购支出（进货）</div>
          <div v-if="rep.purchase" class="list-item">
            <div class="row">
              <van-tag type="primary" plain>采购支出</van-tag>
              <span class="grow"></span>
              <span class="bold up">{{ fmtMoney(rep.purchase) }}</span>
            </div>
          </div>
          <div v-if="Object.keys(rep.other_expenses || {}).length" class="muted" style="margin:8px 0 4px;">其他收支（网线费 / 安装费 / 机器费 / 样品费…）</div>
          <div v-for="(v, k) in rep.other_expenses || {}" :key="'o' + k" class="list-item">
            <div class="row">
              <van-tag type="danger" plain>{{ k }}</van-tag>
              <span class="grow"></span>
              <span class="bold up">{{ fmtMoney(v) }}</span>
            </div>
          </div>
          <div v-if="Object.keys(rep.manual_fees || {}).length" class="muted" style="margin:8px 0 4px;">手工记账（财务流水中的支出）</div>
          <div v-for="(v, k) in rep.manual_fees || {}" :key="'m' + k" class="list-item">
            <div class="row">
              <van-tag plain>{{ k }}</van-tag>
              <span class="grow"></span>
              <span class="bold up">{{ fmtMoney(v) }}</span>
            </div>
          </div>
        </template>

        <!-- 按日 -->
        <template v-else-if="expTab === 'day'">
          <div v-if="!expDays.length" class="empty">本期无支出</div>
          <div v-for="d in expDays" :key="d.date" class="list-item" @click="openExpDrill(d.date, '')">
            <div class="row">
              <span class="grow item-title">{{ d.date }}</span>
              <span class="bold up">{{ fmtMoney(d.total) }}</span>
            </div>
            <div class="item-meta">
              采购 {{ fmtMoney(d.purchase) }} · 其他收支 {{ fmtMoney(d.other_expense) }} · 手工记账 {{ fmtMoney(d.manual_expense) }} · {{ d.count }} 笔 · <span class="muted">明细 ›</span>
            </div>
            <div class="exp-track" style="margin-top:6px;"><span class="exp-fill" :style="{ width: pctOfExp(d.total) + '%' }" /></div>
          </div>
          <div v-if="expDayTruncated" class="muted">共有 {{ (rep.expense_by_day || []).length }} 天支出，仅显示最近 {{ MAX_EXP_DAYS }} 天</div>
        </template>

        <!-- 按月 -->
        <template v-else-if="expTab === 'month'">
          <div v-if="!(rep.expense_by_month || []).length" class="empty">本期无支出</div>
          <div v-for="(m, i) in rep.expense_by_month || []" :key="m.month" class="list-item" @click="openExpDrill(m.month, '')">
            <div class="row">
              <span class="grow item-title">{{ m.month }}</span>
              <span class="bold up">{{ fmtMoney(m.total) }}</span>
            </div>
            <div class="item-meta">
              采购 {{ fmtMoney(m.purchase) }} · 其他收支 {{ fmtMoney(m.other_expense) }} · 手工记账 {{ fmtMoney(m.manual_expense) }} · {{ m.count }} 笔 · <span class="muted">明细 ›</span>
              <template v-if="expMomText(i) !== '—'"> · 环比 <b :class="expMom(i) >= 0 ? 'up' : 'down'">{{ expMomText(i) }}</b></template>
            </div>
          </div>
        </template>

        <!-- 逐笔明细：每一条支出（采购 / 其他收支 / 手工记账），与「支出合计」同口径 -->
        <template v-else>
          <div v-if="!expItems.length" class="empty">本期无支出</div>
          <div v-for="(r, i) in expItems" :key="i" class="list-item">
            <div class="row">
              <van-tag :type="r.source === '采购' ? 'primary' : (r.source === '其他收支' ? 'warning' : 'default')" plain>{{ r.source }}</van-tag>
              <span class="grow item-title ellipsis" style="margin-left:6px;">{{ r.item || r.category }}</span>
              <span class="bold up">{{ fmtMoney(r.amount) }}</span>
            </div>
            <div class="item-meta">
              {{ r.date }}{{ r.operator ? ' · ' + r.operator : '' }}{{ r.auto ? ' · 单据自动生成' : '' }}{{ r.ref ? ' · ' + r.ref : '' }}
            </div>
            <div v-if="r.remark" class="item-meta">{{ r.remark }}</div>
          </div>
          <div v-if="expItems.length" class="muted" style="margin-top:6px;">
            共 {{ (rep.expense_items || []).length }} 笔{{ expItemsTruncated ? '，仅显示最近 ' + MAX_EXP_ITEMS + ' 笔' : '' }}
          </div>
        </template>

        <div class="divider"></div>
        <div class="row">
          <span class="grow bold">支出合计（采购＋其他＋手工）</span>
          <span class="bold up">{{ fmtMoney(rep.total_expense) }}</span>
        </div>
        <div class="row" style="margin-top:2px;">
          <span class="grow muted">其中期间费用（从毛利中扣减，采购已计入结转成本）</span>
          <span class="muted">{{ fmtMoney(rep.expense) }}</span>
        </div>
        <div class="row" style="margin-top:8px;">
          <span class="grow"></span>
          <van-button size="mini" plain type="primary" @click="$router.push('/ledger?tab=ai')">去管理账中心记账 →</van-button>
        </div>
      </div>
      </template>

      <!-- 商品 -->
      <template v-else-if="tab === 'goods'">
      <div class="seg" style="margin-bottom:8px;">
        <button type="button" class="seg-item" :class="{ active: goodsView === 'product' }" @click="goodsView = 'product'">按商品汇总</button>
        <button type="button" class="seg-item" :class="{ active: goodsView === 'spec' }" @click="goodsView = 'spec'; loadSpecs()">规格出库排行</button>
      </div>

      <div v-if="goodsView === 'spec'" class="card">
        <div class="card-title">
          <span class="grow">规格出库排行</span>
          <div class="chip-row">
            <button type="button" class="chip-btn" :class="{ active: specMode === 'rank' }" @click="specMode = 'rank'">排行</button>
            <button type="button" class="chip-btn" :class="{ active: specMode === 'day' }" @click="specMode = 'day'">按日</button>
          </div>
        </div>
        <div class="chip-row" style="margin-bottom:8px;">
          <button type="button" class="chip-btn" :class="{ active: specFilter === 'all' }" @click="specFilter = 'all'">全部</button>
          <button type="button" class="chip-btn" :class="{ active: specFilter === 'self' }" @click="specFilter = 'self'">自营</button>
          <button type="button" class="chip-btn" :class="{ active: specFilter === 'dropship' }" @click="specFilter = 'dropship'">代发</button>
        </div>
        <div v-if="specLoading" class="empty">加载规格排行中…</div>
        <div v-else-if="!specShown.length" class="empty">本期无规格出库数据</div>
        <div v-for="(s, si) in specShown.slice(0, 120)" :key="si" class="list-item">
          <div class="row">
            <span class="grow item-title ellipsis">{{ s.product_name || s.name }}<template v-if="s.spec"> · {{ s.spec }}</template></span>
            <van-tag v-if="s.is_dropship" type="warning" plain size="mini">代发</van-tag>
            <span class="bold mono">{{ fmtNum(s.qty || s.quantity) }} {{ s.unit || '单' }}</span>
          </div>
          <div class="item-meta">
            <template v-if="s.date">{{ s.date }} · </template>
            金额 {{ fmtMoney(s.amount || s.revenue) }} · 成本 {{ fmtMoney(s.cogs) }}
          </div>
        </div>
      </div>

      <div v-else class="card">
        <div class="card-title">
          <span class="grow">商品业务明细</span>
          <span class="muted">成本为总成本 · 入仓品按入仓成本</span>
        </div>
        <div class="chip-row mt8">
          <button v-for="b in businessOptions" :key="b.value" type="button" class="chip-btn"
            :class="{ active: goodsBusiness === b.value }" @click="goodsBusiness = b.value">{{ b.label }}</button>
        </div>
        <div class="row mt8" style="gap:12px;">
          <label><input type="checkbox" v-model="goodsOnly" /> 仅商品本体</label>
          <label v-if="goodsBusiness === 'all'"><input type="checkbox" v-model="excludeDelivery" /> 排除入仓送货</label>
        </div>
        <div v-if="gkwQ" class="row" style="margin-bottom:6px;">
          <span class="grow muted" style="font-size:12px;">
            匹配「{{ gkwTrim }}」<b>{{ byProduct.length }}</b> / {{ byProductAll.length }} 个商品
          </span>
          <van-button size="mini" plain @click="clearGkw">清除筛选</van-button>
        </div>
        <div v-if="!byProduct.length" class="empty">
          {{ gkwQ && byProductAll.length ? '没有匹配「' + gkwTrim + '」的商品，换个关键词试试' : '本期无销售' }}
        </div>
        <div v-for="(p, i) in byProduct" :key="i" class="list-item">
          <div class="row">
            <span class="grow item-title">{{ p.name }}</span>
            <van-tag :type="isWarehouseIn(p) ? 'success' : (p.is_dropship ? 'warning' : 'primary')" plain style="margin-left:4px;">
              {{ wayOf(p) }}
            </van-tag>
            <span class="bold" style="margin-left:6px;">{{ fmtMoney(revenueOf(p)) }}</span>
          </div>
          <div class="item-meta">
            <template v-if="p.spec">规格 {{ p.spec }} · </template>销量 {{ fmtNum(p.qty) }}{{ p.unit || '' }} · 重量 {{ fmtKg(p.weight_kg) }}
          </div>
          <div class="item-meta">
            总成本 {{ fmtMoney(totalCogsOf(p)) }} · 毛利
            <b :class="grossProfitOf(p) >= 0 ? 'up' : 'down'">{{ fmtMoney(grossProfitOf(p)) }}</b>
            · 毛利率
            <b :class="grossProfitOf(p) >= 0 ? 'up' : 'down'">{{ gpRateText(p) }}</b>
          </div>
          <div class="item-meta">
            商品成本 {{ fmtMoney(goodsCogsOf(p)) }} · 货款占比 {{ goodsRateText(p) }} · 每件 {{ perPieceText(p) }}
          </div>
          <div v-if="costSplitText(p)" class="item-meta cost-split">{{ costSplitText(p) }}</div>
        </div>
        <template v-if="byProduct.length">
          <div class="divider"></div>
          <div class="row">
            <span class="grow bold">{{ gkwQ ? '筛选合计' : '本期合计' }}（{{ gTotal.n }} 个商品）</span>
            <span class="bold">{{ fmtMoney(gTotal.revenue) }}</span>
          </div>
          <div class="row" style="margin-top:2px;">
            <span class="grow muted">采购收入(未扣点) {{ fmtMoney(gTotal.grossSales) }}</span>
            <span class="muted">扣点 {{ fmtMoney(gTotal.deduction) }}<template v-if="gTotal.deducRate != null">（{{ gTotal.deducRate.toFixed(2) }}%）</template></span>
          </div>
          <div class="row" style="margin-top:2px;">
            <span class="grow muted">销量 {{ fmtNum(gTotal.qty) }} · 总成本 {{ fmtMoney(gTotal.cogs) }}</span>
            <span class="bold" :class="gTotal.gross >= 0 ? 'up' : 'down'">
              毛利 {{ fmtMoney(gTotal.gross) }}<template v-if="gTotal.rate != null">（{{ gTotal.rate.toFixed(1) }}%）</template>
            </span>
          </div>
        </template>
      </div>
      </template>

      <!-- 流水 -->
      <template v-else>
      <div class="card">
        <div class="card-title">
          <span class="grow">财务流水（共 {{ finTotal }} 条）</span>
          <van-button size="mini" plain type="primary" icon="plus" @click="openFinance">手动记账</van-button>
        </div>
        <div class="chip-row" style="margin-bottom:8px;">
          <button type="button" class="chip-btn" :class="{ active: finKind === 'all' }" @click="finKind = 'all'">全部</button>
          <button type="button" class="chip-btn" :class="{ active: finKind === 'income' }" @click="finKind = 'income'">仅收入</button>
          <button type="button" class="chip-btn" :class="{ active: finKind === 'expense' }" @click="finKind = 'expense'">仅支出</button>
          <button type="button" class="chip-btn" :class="{ active: finKind === 'manual' }" @click="finKind = 'manual'">手工记账</button>
        </div>
        <div class="muted" style="font-size:12px;margin-bottom:6px;">
          当前已载入 {{ finance.length }} 条 · 收入 <b class="down">{{ fmtMoney(finSum.inc) }}</b> · 支出 <b class="up">{{ fmtMoney(finSum.exp) }}</b> · 净额 <b>{{ fmtMoney(finSum.inc - finSum.exp) }}</b>
        </div>
        <van-field v-model="fkw" placeholder="筛选分类 / 商品 / 备注 / 操作员" style="background:var(--m-bg-soft);border-radius:6px;" />
        <div v-if="!financeFiltered.length" class="empty">本期无财务流水</div>
        <div v-for="f in financeFiltered" :key="f.id" class="list-item">
          <div class="row">
            <van-tag :type="f.type === 'income' ? 'success' : 'danger'" plain>{{ f.type === 'income' ? '收入' : '支出' }}</van-tag>
            <van-tag v-if="f.pay_status === 'unpaid'" type="warning" plain style="margin-left:4px;">待付</van-tag>
            <span class="grow item-title" style="margin-left:6px;">{{ f.category }}</span>
            <span :class="f.type === 'income' ? 'down' : 'up'">{{ f.type === 'income' ? '+' : '-' }}{{ fmtMoney(f.amount) }}</span>
          </div>
          <div class="item-meta">
            <template v-if="f.warehouse">{{ f.warehouse }} · </template>{{ f.date }}{{ f.product_name ? ' · ' + f.product_name : '' }}{{ f.operator ? ' · ' + f.operator : '' }}
            <template v-if="f.ref_type !== 'manual'"> · 单据自动生成</template>
          </div>
          <div v-if="f.remark" class="item-meta">{{ f.remark }}</div>
          <div v-if="f.ref_type === 'manual'" class="row" style="margin-top:6px;">
            <van-button size="mini" plain type="danger" @click="delFinance(f)">删除</van-button>
          </div>
        </div>
        <div v-if="finance.length < finTotal" style="display:flex;align-items:center;justify-content:center;gap:8px;padding:12px 0;">
          <van-button size="small" plain type="primary" :loading="finLoading" @click="loadMoreFinance">
            加载更多（{{ finance.length }} / {{ finTotal }}）
          </van-button>
        </div>
        <div v-else-if="finance.length" style="text-align:center;color:var(--m-muted);font-size:12px;padding:10px 0;">
          共 {{ finTotal }} 条（已全部载入）
        </div>
      </div>
      </template>

      <!-- 查看分仓选择 -->
      <van-action-sheet v-model:show="whShow" :actions="whActions" title="查看哪个分仓" cancel-text="取消" @select="pickWh" />
    </div>

    <!-- 手动记账 -->
    <van-popup v-model:show="finShow" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">手动记账</div>
        <van-cell-group inset>
          <van-field label="类型">
            <template #input>
              <van-radio-group v-model="fin.type" direction="horizontal">
                <van-radio name="expense">支出</van-radio>
                <van-radio name="income">收入</van-radio>
              </van-radio-group>
            </template>
          </van-field>
          <van-field v-model="fin.category" label="分类" placeholder="如 人工费 / 房租 / 其他支出" />
          <van-field v-model="fin.amount" type="number" label="金额" placeholder="0.00" />
          <van-field v-model="fin.date" label="日期" type="date" />
          <van-field label="付款状态">
            <template #input>
              <van-radio-group v-model="fin.pay_status" direction="horizontal">
                <van-radio name="paid">已付/已收</van-radio>
                <van-radio name="unpaid">待付/待收</van-radio>
              </van-radio-group>
            </template>
          </van-field>
          <OperatorField v-model="fin.operator" />
          <van-field v-model="fin.remark" label="备注" placeholder="可留空" />
        </van-cell-group>
        <div class="sheet-foot">
          <van-button block plain @click="finShow = false">取消</van-button>
          <van-button block type="primary" :loading="finSaving" @click="submitFinance">保存</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 支出下钻：点某天/某月看该时段构成明细（采购 / 其他收支 / 手工记账） -->
    <van-popup v-model:show="drillShow" position="bottom" round :style="{ height: '86%' }">
      <div class="sheet-body">
        <div class="sheet-title">
          {{ drillTitle }}
          <span class="muted" style="font-size:12px;">共 {{ drillRows.length }} 笔 · {{ fmtMoney(drillSum) }}</span>
        </div>
        <div class="seg" style="margin-bottom:8px;">
          <div v-for="t in DRILL_TABS" :key="t.v" class="seg-item" :class="{ active: drillSrc === t.v }" @click="drillSrc = t.v">{{ t.label }}</div>
        </div>
        <div v-if="!drillRows.length" class="empty">
          {{ Array.isArray(rep.expense_items) ? '该时段没有此类支出' : '后端未返回逐笔明细字段（expense_items）：请更新并重启后端服务' }}
        </div>
        <div v-for="(r, i) in drillRows" :key="i" class="list-item">
          <div class="row">
            <van-tag :type="r.source === '采购' ? 'primary' : (r.source === '其他收支' ? 'warning' : 'default')" plain>{{ r.source }}</van-tag>
            <span class="grow item-title ellipsis" style="margin-left:6px;">{{ r.item || r.category }}</span>
            <span class="bold up">{{ fmtMoney(r.amount) }}</span>
          </div>
          <div class="item-meta">
            {{ r.warehouse ? r.warehouse + ' · ' : '' }}{{ r.date }}{{ r.operator ? ' · ' + r.operator : '' }}{{ r.auto ? ' · 单据自动生成' : '' }}{{ r.ref ? ' · ' + r.ref : '' }}
          </div>
          <div v-if="r.remark" class="item-meta">{{ r.remark }}</div>
        </div>
        <div v-if="drillRows.length" class="row" style="margin-top:10px;">
          <span class="grow bold">合计（{{ drillRows.length }} 笔）</span>
          <span class="bold up">{{ fmtMoney(drillSum) }}</span>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { showToast, showConfirmDialog } from 'vant'
import api from '../api'
import OperatorField from '../components/OperatorField.vue'
import { fmtMoney, fmtNum, num, todayStr, yesterdayStr, lastMonthRangeStr, curMonthStr } from '../utils/format'
import { userName, ensureUserName } from '../utils/user'
import { getExcludeOther, setExcludeOther, excludeOtherQs } from '../utils/reportPref'
import { splitSearchKeywords, searchHit } from '../utils/search'

const router = useRouter()
const route = useRoute()

/* 报表口径：是否排除其他收支（开关在本页顶部，与 web 端共用同一偏好） */
const excludeOther = ref(getExcludeOther())

function onExcludeOther(v) {
  setExcludeOther(v)
  showToast(v ? '已排除其他收支：只看商品售卖利润' : '已计入其他收支：含全部期间费用')
  load()   // 口径变了，按新口径重算
}

function goBack() {
  if (window.history.length > 1) router.back()
  else router.replace('/mine')
}

/* 默认区间 = 昨天：京东账单 19:00 才出，白天看「今天」几乎恒为 0 */
const df = ref(yesterdayStr())
const dt = ref(yesterdayStr())
const quickKey = ref('yesterday')
const rep = ref({})
const decoupledNet = ref(null)
const finance = ref([])
const finTotal = ref(0)
const finLoading = ref(false)
const finKind = ref('all')
const fkw = ref('')
const goodsView = ref('product')
const specMode = ref('rank')
const specFilter = ref('all')
const specData = ref(null)
const specLoading = ref(false)
let inited = false

/* ---------- 商品名称筛选（与时间区间叠加；输入即生效，不必点「查询」） ---------- */
const gkw = ref('')
const gkwTrim = computed(() => gkw.value.trim())
const gkwQ = computed(() => gkwTrim.value.toLowerCase())
function clearGkw() { gkw.value = ''; goodsBusiness.value = 'all'; goodsOnly.value = false; excludeDelivery.value = false }

const byProductAll = computed(() => rep.value.by_product || [])
/** 出库方式：入仓（入仓品卖到京东）/ 刷单 / 货款回收 / 代发（别人发货）/ 库存出库 */
const isWarehouseIn = (p) => !!p.is_warehouse_in
const wayOf = (p) => (isWarehouseIn(p) ? '入仓' : (p.is_brush ? '刷单' : (p.is_recovery ? '货款回收' : (p.is_dropship ? '代发' : '库存出库'))))
const goodsBusiness = ref('all')
const goodsOnly = ref(false)
const excludeDelivery = ref(false)
const businessOptions = [
  { value: 'all', label: '全部业务' }, { value: 'stock', label: '库存出库' },
  { value: 'dropship', label: '代发' }, { value: 'delivery', label: '入仓送货' },
  { value: 'brush', label: '刷单' }, { value: 'recovery', label: '货款回收' },
]

/** 商品名称 / 规格 / 出库方式 / 来源任一命中即可（直接搜或加 # 按大标签/分类筛，如 #代发 #刷单 #库存 #入仓 #蔬菜） */
const byProduct = computed(() => {
  const kws = splitSearchKeywords(gkwTrim.value)
  const labels = { stock: '库存出库', dropship: '代发', delivery: '入仓', brush: '刷单', recovery: '货款回收' }
  return byProductAll.value.filter(p => {
    if (goodsBusiness.value !== 'all' && wayOf(p) !== labels[goodsBusiness.value]) return false
    if (goodsOnly.value && !p.is_goods_category) return false
    if (goodsBusiness.value === 'all' && excludeDelivery.value && isWarehouseIn(p)) return false
    if (!kws.length) return true
    const way = wayOf(p)
    const wayExtra = isWarehouseIn(p) ? '入仓送货' : (way === '库存出库' ? '自发' : '')
    const tags = [way, wayExtra, ...(p.source ? String(p.source).split('＋') : []), p.category || ''].filter(Boolean)
    return searchHit(`${p.name || ''} ${p.spec || ''} ${way} ${wayExtra} ${p.source || ''}`, kws, tags)
  })
})
/** 筛选结果的合计：销量 / 销售额（含未扣点采购收入与扣点）/ 总成本 / 毛利 / 毛利率 */
const gTotal = computed(() => {
  const rows = byProduct.value
  const amount = rows.reduce((a, p) => a + num(p.amount), 0)
  const settle = rows.reduce((a, p) => a + num(p.settle_income), 0)
  const revenue = amount + settle
  const grossSales = rows.reduce((a, p) => a + (num(p.gross_sales) || num(p.amount)), 0)
  const deduction = grossSales - amount
  const qty = rows.reduce((a, p) => a + num(p.qty), 0)
  const cogs = rows.reduce((a, p) => a + totalCogsOf(p), 0)
  const gross = revenue - cogs
  return {
    n: rows.length, qty, amount, revenue, grossSales, deduction,
    deducRate: grossSales ? (deduction / grossSales) * 100 : null,
    cogs, gross, rate: revenue ? (gross / revenue) * 100 : null,
  }
})

const COST_COLORS = { 包材耗材: '#ff976a', 人工打包费: '#7232dd', 快递运费: '#07c160', 其他关联结算: '#969799', 入仓运费: '#00b8d9', 入仓包材: '#ffc400' }
const pctOf = (v) => (rep.value.cogs ? (v / rep.value.cogs) * 100 : 0)

// 商品总成本：后端 by_product.total_cogs（商品成本 + 打包人工/耗材 + 快递费），
// 旧版后端不返回该字段，回退到 cogs（此时等于商品本身成本），避免整列显示成 ¥0.00
const totalCogsOf = (p) => num(p.total_cogs != null ? p.total_cogs : p.cogs)
/* 收入口径：货款 + 客户代收的关联结算（包材/人工/快递费）——与 web 报表同口径 */
const revenueOf = (p) => num(p.amount) + num(p.settle_income)
const grossProfitOf = (p) => revenueOf(p) - totalCogsOf(p)
/* 商品结转成本不含单独结算的快递/人工/包材，可能含采购批次运卸费。 */
const goodsCogsOf = (p) => num(p.goods_cogs != null ? p.goods_cogs : p.cogs)
/* 货款占比 = 商品成本 ÷ 收入（含代收） */
function goodsRateText(p) {
  const rev = revenueOf(p)
  return rev ? ((goodsCogsOf(p) / rev) * 100).toFixed(1) + '%' : '—'
}
/** 每件均值 = 收入 ÷ 销量 */
function perPieceText(p) {
  const q = num(p.qty)
  return q ? fmtMoney(revenueOf(p) / q) + '/件' : '—'
}

// 重量（kg）：后端 by_product.weight_kg 是净重（口径同出库结算快递费），0 显示「—」
const fmtKg = (v) => { const n = num(v); return n ? n.toFixed(2) : '—' }

// 毛利率分母用扣点前销售金额（gross_sales），无值时回退实收金额——与出库批次页口径一致
function gpRateText(p) {
  const denom = num(p.gross_sales) || num(p.amount)
  if (!denom) return '—'
  const rate = p.gp_rate != null ? num(p.gp_rate) : (grossProfitOf(p) / denom) * 100
  return rate.toFixed(1) + '%'
}

// 成本构成小字：代发成本/商品成本 ＋ 打包人工 ＋ 耗材 ＋ 其他关联结算 ＋ 快递费（有哪项列哪项）。
// 后端已把关联结算拆成 labor_cogs / material_cogs / other_cogs / express_cogs；
// 旧后端只给合并的 pack_cogs 时，退回「打包人工+耗材」展示。
function costSplitText(p) {
  const express = num(p.express_cogs)
  const oldPack = num(p.pack_cogs)
  const split = p.labor_cogs != null || p.material_cogs != null || p.other_cogs != null
  const labor = split ? num(p.labor_cogs) : 0
  const material = split ? num(p.material_cogs) : 0
  const other = split ? num(p.other_cogs) : 0
  const isWi = isWarehouseIn(p)   // 入仓行：material/express 字段装的是「包材/运费」，标签要换
  const fixed = num(p.fixed_cogs)   // 入仓品固定成本（每袋打包费 / 难量化包材）
  if (!(p.is_dropship || oldPack || express || labor || material || other || fixed)) return ''
  const goods = num(p.goods_cogs != null ? p.goods_cogs : p.cogs)
  const parts = [`${p.is_dropship ? '代发成本' : '商品成本'} ${fmtMoney(goods)}`]
  if (split) {
    if (labor) parts.push(`打包人工 ${fmtMoney(labor)}`)
    if (material) parts.push(`${isWi ? '包材' : '耗材'} ${fmtMoney(material)}`)
    if (other) parts.push(`其他关联结算 ${fmtMoney(other)}`)
  } else if (oldPack) {
    parts.push(`打包人工+耗材 ${fmtMoney(oldPack)}`)
  }
  if (express) parts.push(`${isWi ? '运费' : '快递费'} ${fmtMoney(express)}`)
  if (fixed) parts.push(`固定成本 ${fmtMoney(fixed)}`)
  return parts.join(' ＋ ')
}

const costRows = computed(() => {
  const goods = rep.value.goods_cogs != null ? rep.value.goods_cogs : num(rep.value.cogs) - num(rep.value.pack_cost_total)
  const packs = rep.value.pack_costs || {}
  const rows = [{ name: '商品成本', value: goods, color: '#1989fa', tag: '' }]
  Object.entries(packs)
    .sort((a, b) => b[1] - a[1])
    .forEach(([k, v]) => rows.push({ name: k, value: v, color: COST_COLORS[k] || '#969799', tag: '自动结算' }))
  // 入仓（入仓品卖到京东）的运费/随货包材：同样已计入结转成本，列出来成本构成才能和成本合计对上
  const wiFreight = num(rep.value.warehouse_in_freight)
  const wiPack = num(rep.value.warehouse_in_pack)
  if (wiFreight) rows.push({ name: '入仓运费', value: wiFreight, color: COST_COLORS['入仓运费'], tag: '入仓' })
  if (wiPack) rows.push({ name: '入仓包材', value: wiPack, color: COST_COLORS['入仓包材'], tag: '入仓' })
  return rows
})

/* ---------- 顶层：全仓总览 / 单仓总览（单仓可切换查看其他分仓，仅查看不改工作分仓） ---------- */
const scope = ref('one')      // all 全仓总览 / one 单仓总览
const whKey = ref('')         // 单仓总览查看的分仓 key；'' = 当前分仓
const whList = ref([])
const whCurrent = ref('')
const whShow = ref(false)
const allItems = ref([])
const allTot = ref({})
const allCurrent = ref('')
const allPendingText = ref('')

const whName = computed(() => {
  const w = whList.value.find((x) => x.key === whKey.value) || whList.value.find((x) => x.is_current)
  return w ? w.name : '当前分仓'
})
const isCurrent = computed(() => !whKey.value || whKey.value === whCurrent.value)
const whActions = computed(() =>
  whList.value.map((w) => ({ name: `${w.name}${w.is_current ? '（当前分仓）' : ''}`, key: w.key }))
)
const pct = (v, base) => (num(base) ? ((num(v) / num(base)) * 100).toFixed(1) + '%' : '—')

async function ensureWh() {
  if (whList.value.length) return
  try {
    const d = await api('/api/warehouses')
    whList.value = d.warehouses || []
    whCurrent.value = d.current || ''
  } catch (e) { /* 拿不到就用当前分仓 */ }
}
function setScope(v) { scope.value = v; load() }
function pickWh(a) { whKey.value = a.key; whShow.value = false; load() }
/** 全仓总览点某个分仓 → 回到单仓总览看它的明细 */
function viewWarehouse(key) { whKey.value = key; scope.value = 'one'; load() }

/* ---------- 报表分区 tab（利润表 / 现金流 / 余额 / 支出 / 商品 / 流水）与支出子页签 ---------- */
const tab = ref('basis')
const basis = ref(null)
const basisLoading = ref(false)
const basisError = ref('')
const basisLabels = { stock: '库存出库', dropship: '代发', brush: '刷单', recovery: '货款回收' }
const basisSources = { stock: '正常出库', delivery: '入仓商品扣减', recovery: '货款回收', brush: '刷单', other: '其他或未纳入报表的出库' }
let basisRequest = 0
const basisDiff = ref([])
const purchaseParts = ref([])
const purchaseReasons = { locked: '锁价或指定批次', revaluation: '成本重估', other_inbound: '非采购入库来源', inbound_mismatch: '采购单与入库流水金额不符', missing_inbound: '缺少可用采购单', negative_stock: '负库存出库', movement_mismatch: '重放金额与流水不符', other: '其他差额' }
function purchaseReason(k) {
  if (k.startsWith('other_inbound:')) return ({ 'manual:adjust': '盘点或手工调整入库', 'transfer:adjust': '转仓入库', 'outbound:in': '销售退货入库' })[k.slice(14)] || `其他入库 ${k.slice(14)}`
  return purchaseReasons[k] || k
}
const purchaseLoading = ref(false)
const purchaseError = ref('')
let purchaseRequest = 0
async function loadPurchaseParts() {
  const request = ++purchaseRequest
  purchaseLoading.value = true
  purchaseError.value = ''
  try {
    const d = await api(`/api/report/basis/purchase-components?date_from=${df.value}&date_to=${dt.value}${whQs()}`)
    if (request !== purchaseRequest) return
    purchaseParts.value = d.warehouses || []
    if (d.failed?.length) purchaseError.value = '部分分仓读取失败，金额不完整。'
  } catch (e) {
    if (request === purchaseRequest) purchaseError.value = e.message || '批次拆分失败'
  } finally {
    if (request === purchaseRequest) purchaseLoading.value = false
  }
}
const diffMessage = ref('')
let diffRequest = 0
async function loadBasisDiff(source) {
  const request = ++diffRequest
  basisDiff.value = []
  diffMessage.value = '正在核对…'
  try {
    const d = await api(`/api/report/basis/differences?date_from=${df.value}&date_to=${dt.value}${whQs()}&source=${source}`)
    if (request !== diffRequest) return
    basisDiff.value = d.rows || []
    diffMessage.value = `显示差额最大的前 50 单${d.failed?.length ? '，部分分仓读取失败' : ''}`
  } catch (e) {
    if (request === diffRequest) diffMessage.value = e.message || '加载失败'
  }
}
function basisSum(business, field) {
  return (basis.value?.warehouses || []).flatMap(w => w.sales || [])
    .filter(r => r.business === business && r.payment === 'included')
    .reduce((sum, r) => sum + (Number(r[field]) || 0), 0)
}
async function loadBasis() {
  const request = ++basisRequest
  ++diffRequest
  ++purchaseRequest
  purchaseParts.value = []
  purchaseLoading.value = false
  purchaseError.value = ''
  basisDiff.value = []
  diffMessage.value = ''
  basisLoading.value = true
  basisError.value = ''
  try {
    const d = await api(`/api/report/basis?date_from=${df.value}&date_to=${dt.value}${whQs()}`)
    if (request === basisRequest) basis.value = d
  } catch (e) {
    if (request === basisRequest) basisError.value = e.message || '口径加载失败'
  } finally {
    if (request === basisRequest) basisLoading.value = false
  }
}
const expTab = ref('cat')   // cat 按类型 / day 按日 / month 按月 / item 逐笔

/* 现金流 / 余额按需加载：不拖慢默认的利润表（月度汇总本来就重） */
const cash = ref(null)
const cashLoading = ref(false)
const cashError = ref('')
let cashKey = ''
const bal = ref(null)
const balLoading = ref(false)
const balError = ref('')
let balKey = ''

function whQs() {
  return scope.value === 'all' ? '&wh=all' : (whKey.value ? `&wh=${encodeURIComponent(whKey.value)}` : '')
}

function selectTab(t) {
  tab.value = t
  if (t === 'basis') loadBasis()
  else if (t === 'cash') loadCashflow()
  else if (t === 'balance') loadBalance()
}

const cashHint = computed(() => {
  const d = cash.value
  if (!d) return '只认已经收/付的钱，与利润表口径分开'
  const r = d.range || {}
  return `统计区间 ${r.date_from || '最早'} ~ ${r.date_to || '最新'}`
    + (d.is_all ? ` · 全仓合计（${d.warehouse_count || 0} 个分仓）` : (d.warehouse && d.warehouse.name ? ` · ${d.warehouse.name}` : ''))
    + ' · 只认已收付的钱'
})
const cashInRows = computed(() => {
  const inf = (cash.value && cash.value.inflow) || {}
  return [
    { name: '销售回款（退货已净掉）', value: num(inf.sales), desc: '已回款出库单的实收金额' },
    { name: '入仓结算回款', value: num(inf.warehouse_in), desc: '京东支付入仓货款' },
    { name: '手工记账收入', value: num(inf.manual_income), desc: '财务流水页登记的收入' },
    { name: '其他收入（补偿/退款）', value: num(inf.other_income), desc: '供应商补偿、负数其他收支' },
  ]
})
const cashOutRows = computed(() => {
  const out = (cash.value && cash.value.outflow) || {}
  return [
    { name: '采购付款', value: num(out.purchase), desc: '已付入库单（含运费/装卸/手续费/金额调整）' },
    { name: '代发付款', value: num(out.dropship), desc: '已付代发账单' },
    { name: '广告充值', value: num(out.ad_prepay), desc: '充进京准通账户的预付款' },
    { name: '其他收支支出', value: num(out.other_expense), desc: '手工登记的其他支出与赔付' },
    { name: '人工打包费', value: num(out.pack_fee), desc: '出库带出的打包人工费' },
    { name: '手工记账支出', value: num(out.manual_expense), desc: '财务流水页登记的支出' },
  ]
})

async function loadCashflow(force) {
  const key = `${df.value}|${dt.value}|${whQs()}`
  if (!force && cash.value && cashKey === key) return
  cashLoading.value = true
  cashError.value = ''
  try {
    const d = await api(`/api/report/cashflow?date_from=${df.value || ''}&date_to=${dt.value || ''}${whQs()}`)
    cash.value = d
    cashKey = key
  } catch (e) {
    cash.value = null
    cashKey = ''
    cashError.value = '现金流量表加载失败：' + (e.message || '请稍后重试')
  }
  cashLoading.value = false
}

const balHint = computed(() => {
  const b = bal.value
  if (!b) return '截至所选截止日；只回答「钱和货还在哪」，不改变利润表口径'
  const inv = b.inventory || {}
  return `截至 ${b.as_of || '今天'}`
    + (b.warehouse && b.warehouse.name ? ` · ${b.warehouse.name}` : '')
    + (b.is_all ? `（${b.warehouse_count || 0} 个分仓）` : '')
    + (inv.basis === 'as_of' ? ` · 库存已按 FIFO 回算到 ${b.as_of}` : ' · 库存为当前结存')
})
const adBalanceText = computed(() => {
  const ad = (bal.value && bal.value.ad_prepay) || {}
  return ad.balance == null ? '—' : fmtMoney(ad.balance)
})
const balRows = computed(() => {
  const b = bal.value || {}
  const inv = b.inventory || {}
  const pay = b.payables || {}
  const rec = b.receivables || {}
  const ad = b.ad_prepay || {}
  const cd = b.count_diff || {}
  const neg = num(inv.negative_count)
  const srcText = (m) => Object.entries(m || {})
    .filter(([, v]) => Math.abs(num(v)) >= 0.005)
    .map(([k, v]) => `${k} ${fmtMoney(v)}`).join(' · ')
  const stockDesc = inv.basis === 'as_of'
    ? `按库存流水 FIFO 回算到 ${b.as_of}（当前库存 ${fmtMoney(inv.stock_value_current)}）`
    : '按 FIFO 批次结存（当前库存）'
  return [
    {
      kind: '资产', name: '库存结存总值', value: num(inv.stock_value),
      desc: (neg ? `其中 ${neg} 个商品为负库存（数量 ${fmtNum(inv.negative_qty)}），需盘点冲正；` : '') + stockDesc,
    },
    {
      kind: '资产', name: '广告账户可用余额', value: ad.balance == null ? null : num(ad.balance),
      desc: ad.balance == null
        ? 'jdfenxi 广告费流水读取失败，可稍后刷新重试'
        : `来源 jdfenxi 广告费流水；当前可用余额 ${fmtMoney(ad.balance_current)}；区间充值 ${fmtMoney(ad.recharged_period)} − 消费 ${fmtMoney(ad.spent_total)}`,
    },
    { kind: '负债', name: '应付未付（要付出去）', value: num(pay.total), desc: srcText(pay.by_source) || '没有未结清的应付款' },
    { kind: '应收', name: '应收未收（要收进来）', value: num(rec.total), desc: srcText(rec.by_source) || '没有未回款的应收款' },
    {
      kind: '盘点', name: '区间内盘点差异（未计入损益）', value: num(cd.net_value),
      desc: `盘盈入账 ${fmtMoney(cd.gain_value)}（${cd.gain_lines || 0} 笔） / 盘亏成本 ${fmtMoney(cd.loss_value)}（${cd.loss_lines || 0} 笔）`
        + (num(cd.booked_expense) ? `；已记「库存损耗」费用 ${fmtMoney(cd.booked_expense)}` : '；盘亏只冲库存，未记「库存损耗」费用'),
    },
  ]
})
const balWarnings = computed(() => {
  const b = bal.value || {}
  return [...(b.warnings || []), ...((b.ad_prepay || {}).warnings || [])].filter(Boolean).join('；')
})

async function loadBalance(force) {
  const key = `${df.value}|${dt.value}|${whQs()}`
  if (!force && bal.value && balKey === key) return
  balLoading.value = true
  balError.value = ''
  try {
    const d = await api(`/api/report/balances?date_from=${df.value || ''}&date_to=${dt.value || ''}${whQs()}`)
    bal.value = d
    balKey = key
  } catch (e) {
    bal.value = null
    balKey = ''
    balError.value = '余额表加载失败：' + (e.message || '不影响利润表数据，可稍后重试')
  }
  balLoading.value = false
}
const MAX_EXP_DAYS = 90
const expDays = computed(() => (rep.value.expense_by_day || []).slice(0, MAX_EXP_DAYS))
const expDayTruncated = computed(() => (rep.value.expense_by_day || []).length > MAX_EXP_DAYS)

/* 逐笔支出明细：采购 / 其他收支 / 手工记账（与「支出合计」同口径） */
const MAX_EXP_ITEMS = 100
const expItems = computed(() => (rep.value.expense_items || []).slice(0, MAX_EXP_ITEMS))
const expItemsTruncated = computed(() => (rep.value.expense_items || []).length > MAX_EXP_ITEMS)

/* 支出下钻：点按日/按月的某条，弹层看该时段构成（二级页面） */
const DRILL_TABS_ALL = [
  { v: '', label: '全部' },
  { v: '采购', label: '采购' },
  { v: '刷单成本', label: '刷单' },
  { v: '其他收支', label: '其他' },
  { v: '手工记账', label: '手工' },
]
// 已排除其他收支时，逐笔明细里不会有该来源，对应筛选项一并隐藏
const DRILL_TABS = computed(() =>
  excludeOther.value ? DRILL_TABS_ALL.filter((t) => t.v !== '其他收支') : DRILL_TABS_ALL
)
const drillShow = ref(false)
const drillKey = ref('')
const drillSrc = ref('')
function openExpDrill(key, src = '') {
  drillKey.value = key
  drillSrc.value = src
  drillShow.value = true
}
const drillItems = computed(() => {
  const k = drillKey.value
  if (!k) return rep.value.expense_items || []
  const isMonth = /^\d{4}-\d{2}$/.test(k)
  return (rep.value.expense_items || []).filter((r) => (isMonth ? (r.date || '').slice(0, 7) === k : r.date === k))
})
const drillRows = computed(() => (drillSrc.value ? drillItems.value.filter((r) => r.source === drillSrc.value) : drillItems.value))
const drillSum = computed(() => drillRows.value.reduce((a, r) => a + (r.amount || 0), 0))
const drillTitle = computed(() => {
  const k = drillKey.value
  if (!k) return '支出明细'
  return `${k}${/^\d{4}-\d{2}$/.test(k) ? '（整月）' : '（当天）'}支出明细`
})

/** 后端未更新时（没返回逐日/逐月明细，或行内缺少采购字段）给出明确提示 */
const staleApi = computed(() =>
  !Array.isArray(rep.value.expense_by_day) || !Array.isArray(rep.value.expense_by_month)
  || (rep.value.expense_by_day || []).some((r) => r.purchase == null)
)

/** 单日/单月支出占本期「全部支出（含采购）」的百分比（用于占比条） */
function pctOfExp(v) {
  const t = num(rep.value.total_expense)
  return t ? Math.min(100, (num(v) / t) * 100).toFixed(1) : '0.0'
}

/** 环比：expense_by_month 为倒序，下一项即上一个月 */
function expMom(i) {
  const list = rep.value.expense_by_month || []
  const cur = list[i]
  const prev = list[i + 1]
  if (!cur || !prev || !num(prev.total)) return null
  return ((num(cur.total) - num(prev.total)) / num(prev.total)) * 100
}
function expMomText(i) {
  const d = expMom(i)
  return d == null ? '—' : `${d >= 0 ? '+' : ''}${d.toFixed(1)}%`
}

const specShown = computed(() => {
  if (!specData.value) return []
  const src = specMode.value === 'day' ? (specData.value.rows || []) : (specData.value.specs || [])
  return src.filter((s) => {
    if (specFilter.value === 'self' && s.is_dropship) return false
    if (specFilter.value === 'dropship' && !s.is_dropship) return false
    return true
  })
})
async function loadSpecs() {
  specLoading.value = true
  try {
    const whqs = scope.value === 'all' ? '&wh=all' : (whKey.value ? `&wh=${encodeURIComponent(whKey.value)}` : '')
    specData.value = await api(`/api/report/sales-by-spec?date_from=${df.value}&date_to=${dt.value}${whqs}`)
  } catch (e) { showToast('加载规格排行失败：' + e.message) }
  specLoading.value = false
}

const financeFiltered = computed(() => {
  const s = (fkw.value || '').trim().toLowerCase()
  const g = gkwQ.value
  return finance.value.filter((f) => {
    if (finKind.value === 'income' && f.type !== 'income') return false
    if (finKind.value === 'expense' && f.type !== 'expense') return false
    if (finKind.value === 'manual' && f.ref_type !== 'manual') return false
    if (g && !String(f.product_name || '').toLowerCase().includes(g)) return false
    if (!s) return true
    return [f.category, f.product_name, f.remark, f.operator, f.type].join(' ').toLowerCase().includes(s)
  })
})
const finSum = computed(() => financeFiltered.value.reduce((a, f) => ({
  inc: a.inc + (f.type === 'income' ? num(f.amount) : 0),
  exp: a.exp + (f.type === 'expense' ? num(f.amount) : 0),
}), { inc: 0, exp: 0 }))

const FIN_PAGE = 100
async function loadMoreFinance() {
  finLoading.value = true
  try {
    const whqs = scope.value === 'all' ? '&wh=all' : (whKey.value ? `&wh=${encodeURIComponent(whKey.value)}` : '')
    const r = await api(`/api/finance?date_from=${df.value}&date_to=${dt.value}${whqs}&limit=${FIN_PAGE}&offset=${finance.value.length}`)
    const rows = Array.isArray(r) ? r : (r.rows || [])
    finance.value = finance.value.concat(rows)
    if (!Array.isArray(r) && r.total != null) finTotal.value = r.total
  } catch (e) { showToast(e.message) }
  finLoading.value = false
}

async function load() {
  await ensureWh()
  if (tab.value === 'basis') loadBasis()
  if (scope.value === 'all') {
    try {
      const d = await api(`/api/report/all-warehouses?date_from=${df.value}&date_to=${dt.value}${excludeOtherQs()}`)
      allItems.value = d.items || []
      allTot.value = d.total || {}
      allCurrent.value = d.current || ''
      const p = allTot.value.pending || {}
      allPendingText.value = (p.payables_amount || p.receivables_amount)
        ? `；另有 ${p.payables_count || 0} 笔待付款 ${fmtMoney(p.payables_amount)} / ${p.receivables_count || 0} 笔待收款 ${fmtMoney(p.receivables_amount)} 未计入`
        : ''
      inited = true
    } catch (e) { showToast(e.message || '加载失败') }
  }
  try {
    const whqs = scope.value === 'all'
      ? '&wh=all'
      : (whKey.value ? `&wh=${encodeURIComponent(whKey.value)}` : '')
    const [r1, r2, ps] = await Promise.all([
      api(`/api/report/summary?date_from=${df.value}&date_to=${dt.value}${whqs}${excludeOtherQs()}`),
      api(`/api/finance?date_from=${df.value}&date_to=${dt.value}${whqs}&limit=${FIN_PAGE}&offset=0`),
      api(`/api/report/profit-statement?month=${curMonthStr()}&wh=all&mode=decoupled`).catch(() => null),
    ])
    rep.value = r1
    if (Array.isArray(r2)) {
      finance.value = r2
      finTotal.value = r2.length
    } else {
      finance.value = r2.rows || []
      finTotal.value = r2.total != null ? r2.total : finance.value.length
    }
    if (ps && ps.finance) decoupledNet.value = ps.finance
    inited = true
  } catch (e) { showToast(e.message || '加载失败') }
  if (tab.value === 'cash') loadCashflow(true)
  else if (tab.value === 'balance') loadBalance(true)
  else if (tab.value === 'goods' && goodsView.value === 'spec') loadSpecs()
}

function quick(kind) {
  quickKey.value = kind
  if (kind === 'yesterday') { df.value = yesterdayStr(); dt.value = yesterdayStr() }
  else if (kind === 'today') { df.value = todayStr(); dt.value = todayStr() }
  else if (kind === 'month') { df.value = todayStr().slice(0, 8) + '01'; dt.value = todayStr() }
  else if (kind === 'lastmonth') { const [a, b] = lastMonthRangeStr(); df.value = a; dt.value = b }
  else { df.value = ''; dt.value = '' }
  load()
}

/* ---------- 手动记账 ---------- */
const finShow = ref(false)
const finSaving = ref(false)
const fin = reactive({ type: 'expense', category: '其他支出', amount: '', date: todayStr(), pay_status: 'paid', operator: '', remark: '' })

async function openFinance() {
  fin.type = 'expense'
  fin.category = '其他支出'
  fin.amount = ''
  fin.date = todayStr()
  fin.pay_status = 'paid'
  fin.operator = await ensureUserName()
  fin.remark = ''
  finShow.value = true
}

async function submitFinance() {
  if (!(num(fin.amount) > 0)) { showToast('金额必须大于 0'); return }
  finSaving.value = true
  try {
    await api('/api/finance', 'POST', {
      type: fin.type,
      category: fin.category.trim() || (fin.type === 'income' ? '销售收入' : '其他支出'),
      amount: num(fin.amount),
      date: fin.date,
      pay_status: fin.pay_status,
      operator: fin.operator || userName.value,
      remark: fin.remark,
    })
    showToast('已记账')
    finShow.value = false
    load()
  } catch (e) { showToast(e.message || '保存失败') }
  finSaving.value = false
}

async function delFinance(f) {
  try { await showConfirmDialog({ title: '删除财务记录', message: `确认删除 ${f.date} ${f.category} ${fmtMoney(f.amount)}？` }) } catch (e) { return }
  try {
    await api(`/api/finance/${f.id}`, 'DELETE')
    showToast('已删除')
    load()
  } catch (e) { showToast(e.message || '删除失败') }
}

/** 工作台统计卡片深链进来时带上口径：/report?quick=yesterday&tab=summary */
function applyQuery() {
  const q = route.query || {}
  const k = String(q.quick || '')
  if (k === 'yesterday' || k === 'today' || k === 'month' || k === 'all') {
    quickKey.value = k
    if (k === 'yesterday') { df.value = yesterdayStr(); dt.value = yesterdayStr() }
    else if (k === 'today') { df.value = todayStr(); dt.value = todayStr() }
    else if (k === 'month') { df.value = todayStr().slice(0, 8) + '01'; dt.value = todayStr() }
    else { df.value = ''; dt.value = '' }
  }
  const t = String(q.tab || '')
  if (['basis', 'summary', 'cash', 'balance', 'expense', 'goods', 'flow'].includes(t)) tab.value = t
}

onMounted(() => { applyQuery(); if (!inited) load() })
</script>

<style scoped>
.sub-page { min-height: 100vh; background: var(--m-bg); }
.caliber {
  display: flex; align-items: center; gap: 8px;
  padding: 8px 10px; margin-bottom: 8px;
  border-radius: 6px; background: #e8f7ee; color: #07a05a;
  font-size: 12px; line-height: 1.5;
}
.caliber.off { background: #f2f3f5; color: var(--m-text-sec); }
/* 商品名称筛选提示条 */
.gfilter {
  background: #eef6ff;
  border: 1px solid #cfe4ff;
  color: #1a6fd4;
  border-radius: 8px;
  padding: 8px 10px;
  margin-bottom: 8px;
  font-size: 12.5px;
  line-height: 1.5;
}
.gfilter .muted { color: #5a7ea6; }
.gfilter a { cursor: pointer; }
.cost-stack { display: flex; height: 12px; border-radius: 6px; overflow: hidden; background: #f2f3f5; margin-bottom: 10px; }
.dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 6px; flex-shrink: 0; }
.cost-split { color: var(--m-muted); font-size: 11px; }
.exp-track { height: 6px; background: #f2f3f5; border-radius: 3px; overflow: hidden; display: block; }
.exp-fill { display: block; height: 100%; background: #f97316; border-radius: 3px; min-width: 2px; }
.alert { border-radius: 8px; padding: 8px 10px; font-size: 12px; margin-top: 8px; }
.alert.warn { background: #fffbe8; color: #ed6a0c; }
</style>
