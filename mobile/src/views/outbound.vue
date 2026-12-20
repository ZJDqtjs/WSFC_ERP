<script>
// 批量导入的跨页面状态（模块级单例）：
// <script setup> 里的变量随页面卸载而重建，用户「去新增商品」再返回会清空解析结果；
// 放到模块作用域后，返回时自动恢复上次解析结果与 AI 方案，无需重新选文件。
const batchState = {
  kind: 'outbound',
  fileObj: null, // 最近一次选择的 File，供「重新解析」
  fileName: '',
  orders: [],
  failed: [],
  unmapped: [],
  skip: {},
  aiPlan: null,
  aiSig: '',
}
</script>

<template>
  <div>
    <div class="seg">
      <div class="seg-item" :class="{ active: tab === 'new' }" @click="tab = 'new'">新增出库单</div>
      <div class="seg-item" :class="{ active: tab === 'list' }" @click="switchList">出库记录</div>
    </div>

    <!-- ============ 新增出库单 ============ -->
    <template v-if="tab === 'new'">
      <div class="card">
        <div class="card-title">
          <span class="grow">新增出库 / 销售单 <HelpTip title="出库说明" text="卖商品会自动结转关联包装材料、打包人工与快递费。" /></span>
          <van-button size="mini" plain icon="cash-back-record" @click="openQuickRecovery">货款回收</van-button>
          <van-button size="mini" plain @click="openDiscount">优惠折让</van-button>
          <van-button size="mini" plain type="primary" icon="down" @click="openBatch('jushuitan')">聚水潭</van-button>
          <van-button size="mini" plain icon="exchange" @click="openBatch('brush')">导入刷单</van-button>
          <van-button size="mini" plain icon="edit" @click="openManualBrush">手动刷单</van-button>
          <van-button size="mini" plain icon="down" @click="openBatch('outbound')">批量</van-button>
        </div>
        <van-cell-group inset>
          <van-field v-model="form.date" label="日期" type="date" />
          <van-field v-model="form.customer" label="客户" placeholder="可留空" />
          <OperatorField v-model="form.operator" />
          <PayStatusField v-model="form.pay_status" hint="待付款（未回款）：整单先进「待付款账单」，收款后才计入财务报表" />
          <AttachmentField v-model="form.remark" />
        </van-cell-group>

        <div class="divider"></div>
        <div class="row" style="justify-content:space-between;">
          <span class="bold">销售商品行（{{ rows.length }}）</span>
          <span class="muted">小计 {{ fmtMoney(saleAmount) }}</span>
        </div>

        <div v-for="(r, i) in rows" :key="i" class="io-row">
          <div class="row" style="justify-content:space-between;">
            <span class="grow io-name" @click="openPicker(i)">
              <template v-if="r.product_id">{{ r.name }}</template>
              <template v-else><span class="placeholder">＋ 点击选择商品</span></template>
            </span>
            <van-icon v-if="rows.length > 1" name="delete-o" color="#ee0a24" @click="removeRow(i)" />
          </div>
          <div v-if="r.product_id" class="muted io-hint" @click="openUnit(i)">
            销售单位：{{ r.unit }}（点此切换） · 折算 {{ fmtNum(num(r.qty) * num(r._factor)) }} {{ r._base_unit }}
          </div>
          <div class="row mt8">
            <van-field v-model="r.qty" type="number" label="数量" />
            <van-field v-model="r.price" type="number" label="单价" />
            <div class="io-amount">{{ fmtMoney(rowAmount(r)) }}</div>
          </div>
        </div>
        <div class="row" style="gap:8px;margin-top:10px;">
          <van-button size="small" plain type="primary" icon="plus" @click="addRow">加一行</van-button>
          <van-button size="small" plain @click="clearRows">清空</van-button>
        </div>
      </div>

      <!-- 预览结算结果 -->
      <div v-if="preview" class="card">
        <div class="card-title">
          <span class="grow">关联结算（包装材料 / 固定费用）</span>
          <van-button size="mini" plain @click="preview = null">取消</van-button>
        </div>

        <div v-for="w in preview.warnings || []" :key="w" class="alert warn">⚠ {{ w }}（仍可继续，可先补货）</div>

        <div v-if="!(preview.pack_lines || []).length" class="empty" style="padding:12px 0;">
          无关联结算项（该商品未配置包装清单）
        </div>
        <div v-for="(pl, i) in preview.pack_lines || []" :key="i" class="pack-line">
          <div class="row">
            <span class="grow item-title">
              {{ pl.product_name }}
              <van-tag v-if="pl.manual" type="primary" plain style="margin-left:4px;">手动</van-tag>
              <van-tag plain style="margin-left:4px;">{{ settleCatLabel(packSettleCat(pl)) }}</van-tag>
            </span>
            <van-icon name="cross" color="#ee0a24" @click="removePackLine(i)" />
          </div>
          <div class="row mt8">
            <span class="muted" @click="openPackUnit(i)">
              单位 {{ pl.unit }}（点击切换）
            </span>
            <div class="grow"></div>
            <van-field v-model="pl.quantity" type="number" label="数量" />
            <div class="io-amount">{{ fmtMoney(packLineCost(pl)) }}</div>
          </div>
          <!-- 自动快递费行：可按单换快递公司、可手改本单实际快递费 -->
          <div v-if="isAutoExpressRow(pl)" class="row mt8" style="gap:8px;align-items:center;flex-wrap:wrap;">
            <select
              class="pick"
              :value="pl._carrier || expressCarrier || expressDefault"
              @change="onCarrierChange(i, $event.target.value)"
            >
              <option v-for="c in expressList" :key="c.id" :value="c.id">{{ c.name }}</option>
            </select>
            <div class="grow"></div>
            <van-field
              :model-value="pl._fee != null ? String(pl._fee) : String(packLineUnitPrice(pl))"
              type="number"
              label="快递费/单"
              style="max-width:180px;"
              @update:model-value="(v) => onExpressFeeInput(pl, v)"
            />
            <van-button v-if="pl._fee != null" size="mini" plain @click="resetExpressFee">恢复自动</van-button>
          </div>
          <div class="muted">{{ fmtMoney(packLineUnitPrice(pl)) }}/{{ pl.unit }} · 成本小计 {{ fmtMoney(packLineCost(pl)) }}</div>
        </div>

        <div class="row" style="gap:8px;margin-top:10px;">
          <van-button size="small" plain type="primary" icon="plus" @click="openPackPicker">添加关联物品</van-button>
          <HelpTip title="添加关联物品" text="手动挑选本单实际用到的包材 / 人工 / 快递费等（任意商品都可选），数量按本单用量填，提交时一并结转成本。" />
        </div>

        <div class="divider"></div>
        <div class="form-row">
          <span class="lbl">固定费用合计</span>
          <div class="inline-field">
            <van-field v-model="packFeeTotal" type="number" style="width:96px;" @update:model-value="onFeeInput" />
            <span class="muted">元</span>
          </div>
        </div>

        <div class="form-row">
          <span class="lbl">金额调整 <HelpTip title="金额调整" text="正=加收，负=抹零；差额自动记「金额调整」其他收支，商品成本不变。" /></span>
          <div class="inline-field">
            <van-field v-model="form.adjust" type="number" style="width:96px;" placeholder="0.00" />
            <span class="muted">元</span>
          </div>
        </div>

        <div class="divider"></div>
        <div class="row" style="justify-content:space-between;">
          <span class="lbl">实收包含 <HelpTip title="实收金额口径" text="勾选的类别会计入「实收金额」与报表收入（客户随货款付回）；成本照旧含包材/快递。固定成本仅在客户付回时勾选。" /></span>
          <div class="row" style="gap:6px;">
            <van-button size="mini" plain @click="setSettleAll(true)">全选</van-button>
            <van-button size="mini" plain @click="setSettleAll(false)">清空</van-button>
          </div>
        </div>
        <van-checkbox-group v-model="settleCats" direction="horizontal" style="margin-top:6px;">
          <van-checkbox
            v-for="c in SETTLE_OPTS"
            :key="c.key"
            :name="c.key"
            shape="square"
            style="margin:0 12px 6px 0;"
          >{{ c.label }}</van-checkbox>
        </van-checkbox-group>
        <div v-if="settleHint" class="muted" style="margin-top:2px;">{{ settleHint }}</div>

        <div class="stat-grid cols2" style="margin-top:10px;">
          <div class="stat"><div class="label">销售收入</div><div class="value">{{ fmtMoney(totals.amount) }}</div></div>
          <div class="stat accent">
            <div class="label">实收金额</div>
            <div class="value">{{ fmtMoney(totals.final) }}</div>
            <div v-if="totals.settleIn" class="sub">含代收 {{ fmtMoney(totals.settleIn) }}</div>
          </div>
          <div class="stat"><div class="label">结转成本</div><div class="value">{{ fmtMoney(totals.cogs) }}</div></div>
          <div class="stat success"><div class="label">毛利</div><div class="value">{{ fmtMoney(totals.gross) }}</div></div>
          <div class="stat success"><div class="label">净利</div><div class="value">{{ fmtMoney(totals.net) }}</div></div>
        </div>
        <div class="muted" style="margin-top:6px;">
          结转成本含商品成本、包装耗材{{ autoExpress ? '与快递费' : '' }}；毛利 = 收入 − 成本。
          <template v-if="totals.settleIn">
            实收含客户代收的{{ settleCatsLabel() }} {{ fmtMoney(totals.settleIn) }}。
          </template>
          <template v-if="totals.adjust">
            实收 = 收入 {{ fmtMoney(totals.amount) }}{{ totals.settleIn ? ' + 代收 ' + fmtMoney(totals.settleIn) : '' }} {{ totals.adjust > 0 ? '+' : '−' }} {{ fmtMoney(Math.abs(totals.adjust)) }} = {{ fmtMoney(totals.final) }}，净利按实收口径。
          </template>
          合计成本 {{ fmtMoney(totals.cogs) }}。
          <template v-if="!autoExpress">已关闭自动计快递费，本单不算快递费。</template>
        </div>

        <van-button block round type="success" style="margin-top:12px;" :loading="saving" @click="submit">确认出库</van-button>
      </div>

      <div v-else class="card">
        <div class="form-row">
          <span class="lbl">自动计快递费</span>
          <div class="grow"></div>
          <van-switch v-model="autoExpress" size="20" />
        </div>
        <div class="muted" style="margin-bottom:8px;">
          按整单毛重自动结算快递费；不需要就关掉（在预览里删掉「快递费」行也会自动关掉）。
        </div>
        <van-button block round type="primary" :loading="previewing" @click="doPreview">预览结算</van-button>
        <div class="muted" style="margin-top:8px;">建议先预览：会带出泡沫箱 / 泡沫垫 / 打包费等关联结算项与库存预警。</div>
      </div>
    </template>

    <!-- ============ 出库记录 ============ -->
    <template v-else>
      <div class="card">
        <div class="row wrap" style="gap:6px;">
          <van-field v-model="filter.from" type="date" style="max-width:132px;background:var(--m-bg-soft);border-radius:6px;padding:6px 10px;" />
          <van-field v-model="filter.to" type="date" style="max-width:132px;background:var(--m-bg-soft);border-radius:6px;padding:6px 10px;" />
          <van-button size="small" type="primary" @click="loadList">筛选</van-button>
          <van-button size="small" plain @click="quick(0)">今天</van-button>
          <van-button size="small" plain @click="quick(1)">昨天</van-button>
          <van-button size="small" plain @click="quick(null)">全部</van-button>
        </div>
        <van-field v-model="kw" placeholder="筛选单号 / 客户 / #分类" style="background:var(--m-bg-soft);border-radius:6px;margin-top:8px;" />

        <div v-if="selectedIds.length" class="batch-bar">
          <span class="muted">已选 {{ selectedIds.length }} 单</span>
          <van-button size="mini" type="danger" @click="batchDelete">批量删除</van-button>
          <van-button size="mini" plain @click="selectedIds = []">取消</van-button>
        </div>
        <div class="muted" style="margin-top:8px;">共 {{ list.length }} 单，合并 {{ entries.length }} 行</div>
        <div v-if="capped" class="muted" style="margin-top:4px;">仅显示最近 3000 单，更早的记录请选择日期范围筛选。</div>

        <van-pull-refresh v-model="refreshing" @refresh="loadList">
          <div v-if="!entries.length" class="empty">暂无出库记录</div>
          <div v-for="e in entries" :key="e.key" class="list-item">
            <div class="row">
              <van-checkbox :model-value="e.ids.every((id) => selectedIds.includes(id))" style="margin-right:8px;" @click="toggleEntry(e)" />
              <span class="grow item-title ellipsis">
                {{ e.code }}
                <van-tag v-if="e.isGroup" type="primary" plain style="margin-left:4px;">批次</van-tag>
                <van-tag v-else-if="e.rec.is_price_discount" type="primary" plain style="margin-left:4px;">优惠折让</van-tag>
                <van-tag v-else-if="e.rec.is_return" type="danger" plain style="margin-left:4px;">退货</van-tag>
                <van-tag v-else-if="e.rec.is_multi" type="warning" plain style="margin-left:4px;">一单多货</van-tag>
              </span>
              <span class="bold">{{ fmtMoney(e.amount) }}</span>
            </div>
            <div class="item-meta">
              {{ e.customer || '—' }} · {{ e.date }} · 成本 {{ fmtMoney(e.cogs) }} · 费用 {{ fmtMoney(e.fee) }} · 净利
              <b :class="e.net >= 0 ? 'up' : 'down'">{{ fmtMoney(e.net) }}</b>
            </div>
            <div v-if="!e.isGroup && num(e.rec.adjust_amount)" class="item-meta" style="color:#ed6a0c;">
              调整 {{ num(e.rec.adjust_amount) > 0 ? '+' : '−' }}{{ fmtMoney(Math.abs(num(e.rec.adjust_amount))) }} · 销售收入 {{ fmtMoney(e.rec.total_amount) }}
            </div>
            <div v-if="e.isGroup" class="item-meta">
              {{ e.records.length }} 单 · {{ e.products }} 种商品
              {{ e.multiRule ? ' · 规则：' + e.multiRule : '' }}
            </div>
            <RemarkView v-else-if="e.rec.remark" :remark="e.rec.remark" />
            <div class="row" style="gap:8px;margin-top:6px;">
              <van-button v-if="e.isGroup" size="mini" plain type="primary" @click="openGroup(e)">查看批次明细</van-button>
              <van-button v-else size="mini" plain @click="toggleDetail(e)">{{ detailId === e.rec.id ? '收起明细' : '查看明细' }}</van-button>
              <van-button
                v-if="!e.isGroup && !e.rec.is_return"
                size="mini"
                plain
                type="danger"
                @click="openReturn(e.rec)"
              >退货</van-button>
              <van-button size="mini" plain type="primary" @click="e.isGroup ? openGroupEdit(e) : openEdit(e.rec)">改</van-button>
              <div class="grow"></div>
              <van-button size="mini" plain type="danger" @click="delEntry(e)">删除</van-button>
            </div>

            <!-- 单条明细展开 -->
            <div v-if="!e.isGroup && detailId === e.rec.id" class="detail-box">
              <div v-for="(l, i) in e.rec.lines || []" :key="i" class="detail-line">
                <div class="row">
                  <span class="grow">{{ l.product_name }}</span>
                  <van-tag :type="e.rec.is_return ? 'danger' : (l.line_type === 'sale' ? 'primary' : 'warning')" plain>
                    {{ e.rec.is_return ? '退货' : (l.line_type === 'sale' ? '销售' : '包装消耗') }}
                  </van-tag>
                </div>
                <div class="muted">
                  {{ fmtNum(l.quantity) }}{{ l.unit }} = {{ fmtNum(l.quantity_base) }}{{ l.base_unit || '' }}
                  · 金额 {{ fmtMoney(l.amount) }} · 成本 {{ fmtMoney(l.cogs) }}
                  <template v-if="l.pack_fee"> · 费 {{ fmtMoney(l.pack_fee) }}</template>
                  <template v-if="l.spec"> · {{ l.spec }}</template>
                </div>
              </div>
            </div>
          </div>
        </van-pull-refresh>
      </div>
    </template>

    <!-- 销售单位选择 -->
    <van-action-sheet v-model:show="unitShow" :actions="unitActions" cancel-text="取消" @select="onUnitSelect" />
    <!-- 包材单位选择 -->
    <van-action-sheet v-model:show="packUnitShow" :actions="packUnitActions" cancel-text="取消" @select="onPackUnitSelect" />

    <ProductPicker
      v-model:show="pickerShow"
      title="选择销售商品"
      :products="pickableProducts"
      @pick="onPick"
    />

    <!-- 手动挑选关联出库物品（包材 / 人工 / 快递费等，任意在用商品都可选） -->
    <ProductPicker
      v-model:show="packPickerShow"
      title="选择关联出库物品"
      :products="allPickableProducts"
      :type-tabs="false"
      @pick="onPickPack"
    />

    <!-- 批次内选择要修改的出库单 -->
    <van-popup v-model:show="groupEditShow" position="bottom" round :style="{ height: '70%' }">
      <div class="sheet-body">
        <div class="sheet-title">选择要修改的出库单</div>
        <div class="muted" style="margin-bottom:8px;">
          批次共 {{ groupEditRecs.length }} 单（只能改 客户 / 出库日期 / 付款状态）
        </div>
        <div v-for="o in groupEditRecs" :key="o.id" class="list-item">
          <div class="row">
            <span class="grow item-title">
              {{ o.code }}
              <van-tag v-if="o.is_price_discount" type="primary" plain style="margin-left:4px;">优惠折让</van-tag>
              <van-tag v-else-if="o.is_return" type="danger" plain style="margin-left:4px;">退货</van-tag>
            </span>
            <span class="bold">{{ fmtMoney(finalOf(o)) }}</span>
          </div>
          <div class="item-meta">
            {{ o.customer || '—' }} · {{ o.date }}
            <span style="float:right;">
              <van-button v-if="!o.is_return" size="mini" plain type="danger" @click="openReturn(o)">退货</van-button>
              <van-button size="mini" plain type="primary" @click="openEdit(o)">改</van-button>
            </span>
          </div>
        </div>
        <div class="sheet-foot">
          <van-button block plain @click="groupEditShow = false">关闭</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 货款回收 / 二次转卖：双模式 + 三向联动 + 锁成本 + sync_to_ledger -->
    <van-popup v-model:show="qrShow" position="bottom" round :style="{ height: '92%' }">
      <div class="sheet-body">
        <div class="sheet-title">货款回收 / 二次转卖</div>
        <div class="seg" style="margin-bottom:8px;">
          <button type="button" class="seg-item" :class="{ active: qr.mode === 'stock' }" @click="qr.mode = 'stock'; qr.inQty = '0'; qrCalc()">从库存转卖/回收</button>
          <button type="button" class="seg-item" :class="{ active: qr.mode === 'buy_sell' }" @click="qr.mode = 'buy_sell'; if (num(qr.inQty) <= 0) qr.inQty = qr.outQty || '1'; qrCalc()">现采现卖</button>
        </div>

        <van-cell-group inset>
          <van-field v-model="qr.date" label="日期" type="date" />
          <van-field :model-value="qrProductName" readonly label="商品" placeholder="点击选择" @click="openQrPicker" />
          <van-field :model-value="qr.unit" readonly label="单位" placeholder="点击选择" @click="openQrUnit" />
          <van-field v-model="qr.customer" label="客户" placeholder="可不填" />
          <van-cell title="同步记入管理账">
            <template #right-icon><van-switch v-model="qr.sync_to_ledger" size="20" /></template>
          </van-cell>
        </van-cell-group>

        <template v-if="qr.mode === 'buy_sell'">
          <div class="divider"></div>
          <div class="bold">入库（现采）</div>
          <van-cell-group inset>
            <van-field v-model="qr.inQty" type="number" label="数量" @update:model-value="qrInOnQty" />
            <van-field v-model="qr.inPrice" type="number" label="单价" placeholder="0.00" @update:model-value="qrInOnPrice" />
            <van-field v-model="qr.inTotal" type="number" label="采购总额" placeholder="自动或手改反算" @update:model-value="qrInOnTotal" />
            <van-field v-model="qr.inFreight" type="number" label="运费" placeholder="0" @update:model-value="qrCalc" />
            <van-field v-model="qr.inHandling" type="number" label="装卸费" placeholder="0" @update:model-value="qrCalc" />
            <van-field v-model="qr.inAdjust" type="number" label="调整" placeholder="正=多付，负=少付" @update:model-value="qrCalc" />
          </van-cell-group>
        </template>
        <template v-else>
          <div class="divider"></div>
          <div class="row" style="justify-content:space-between;margin-bottom:6px;">
            <span class="bold">库存成本方式</span>
            <div class="chip-row">
              <button type="button" class="chip-btn" :class="{ active: qr.cost_mode === 'auto' }" @click="qr.cost_mode = 'auto'; qrCalc()">FIFO</button>
              <button type="button" class="chip-btn" :class="{ active: qr.cost_mode === 'batches' }" @click="qr.cost_mode = 'batches'">选批次</button>
              <button type="button" class="chip-btn" :class="{ active: qr.cost_mode === 'custom' }" @click="qr.cost_mode = 'custom'">锁单价</button>
            </div>
          </div>
          <van-cell-group v-if="qr.cost_mode === 'custom'" inset>
            <van-field v-model="qr.cost_unit_price" type="number" :label="`成本单价(元/${qr.unit})`" placeholder="锁定本次出库成本" />
          </van-cell-group>
          <div v-if="qr.cost_mode === 'batches' && qrBatches.length" class="card" style="padding:8px;">
            <div v-for="b in qrBatches" :key="b.id" class="list-item row" @click="toggleQrBatch(b.id)">
              <van-checkbox :model-value="qrBatchIds.includes(b.id)" />
              <div class="grow" style="margin-left:6px;">
                <div class="bold">{{ b.code }} · {{ b.date }}</div>
                <div class="muted">剩 {{ fmtNum(b.remain_du) }}{{ qr.unit }} · 含运 ¥{{ b.landed_per_du }}</div>
              </div>
            </div>
          </div>
        </template>

        <div class="divider"></div>
        <div class="bold">出库（回收/转卖）</div>
        <van-cell-group inset>
          <van-field v-model="qr.outQty" type="number" label="数量" @update:model-value="qrOutOnQty" />
          <van-field v-model="qr.outPrice" type="number" label="单价" placeholder="0.00" @update:model-value="qrOutOnPrice" />
          <van-field v-model="qr.outTotal" type="number" label="回款总额" placeholder="自动或手改反算" @update:model-value="qrOutOnTotal" />
          <van-field v-model="qr.outFreight" type="number" label="运费" placeholder="0" @update:model-value="qrCalc" />
          <van-field v-model="qr.outHandling" type="number" label="装卸费" placeholder="0" @update:model-value="qrCalc" />
          <van-field v-model="qr.outFee" type="number" label="手续费" placeholder="0" @update:model-value="qrCalc" />
          <van-field v-model="qr.outAdjust" type="number" label="调整" placeholder="正=加收，负=抹零" @update:model-value="qrCalc" />
        </van-cell-group>

        <AttachmentField v-model="qr.remark" />

        <div class="alert ok" style="margin-top:10px;">{{ qrProfitText }}</div>

        <div class="row" style="gap:8px;margin-top:12px;">
          <van-button block plain @click="qrShow = false">取消</van-button>
          <van-button block type="success" :loading="qrSaving" @click="qrSubmit">确认回收</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 线下优惠 / 价格折让 -->
    <van-popup v-model:show="discShow" position="bottom" round :style="{ maxHeight: '82%' }">
      <div class="sheet-body">
        <div class="sheet-title">线下优惠 / 价格折让</div>
        <div class="muted" style="margin-bottom:8px;">生成 YH 零数量折让单，仅冲减收入与利润，不动库存（无需再记管理账）。</div>
        <div class="seg" style="margin-bottom:8px;">
          <button type="button" class="seg-item" :class="{ active: disc.mode === 'total' }" @click="disc.mode = 'total'">按总额折让</button>
          <button type="button" class="seg-item" :class="{ active: disc.mode === 'by_qty' }" @click="disc.mode = 'by_qty'">按件折让</button>
        </div>
        <van-cell-group inset>
          <van-cell title="商品" :value="disc.product_name || '点击选择'" is-link @click="openDiscPick" />
          <van-field v-model="disc.date" type="date" label="日期" />
          <van-field v-if="disc.mode === 'total'" v-model="disc.discount_amount" type="number" label="折让总额" placeholder="元" />
          <template v-else>
            <van-field v-model="disc.qty" type="number" label="折让件数" placeholder="件" />
            <van-field v-model="disc.per_unit_discount" type="number" label="单件折让" placeholder="元/件" />
          </template>
          <van-field v-model="disc.customer" label="客户/店铺" placeholder="可选" />
          <van-field v-model="disc.remark" label="原因备注" placeholder="可选" />
        </van-cell-group>
        <div class="sheet-foot">
          <van-button block plain @click="discShow = false">取消</van-button>
          <van-button block type="primary" :loading="discSaving" @click="submitDiscount">确认折让</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 手动刷单出库（含按净重自动算快递费 & 跨仓原单冲销） -->
    <van-popup v-model:show="mbShow" position="bottom" round :style="{ height: '90%' }">
      <div class="sheet-body">
        <div class="sheet-title">手动刷单出库</div>
        <van-cell-group inset>
          <van-cell title="商品" :value="mb.product_name || '点击选择'" is-link @click="openMbPick" />
          <van-field v-model="mb.date" type="date" label="日期" />
          <van-field v-model="mb.order_count" type="number" label="刷单单数" placeholder="1" />
          <van-field v-model="mb.qty_per_order" type="number" label="每单数量" placeholder="1" />
          <van-field v-model="mb.warehouse_party" label="仓储方" placeholder="如 沛沛佳pop" />
        </van-cell-group>
        <van-button block plain type="primary" size="small" style="margin:8px 0;" :loading="mbPreviewing" @click="previewManualBrush">
          预览快递费 &amp; 查找可冲销原单
        </van-button>

        <template v-if="mbPrev">
          <div class="alert ok">
            单件净重 {{ mbPrev.per_order_weight_kg || 0 }}kg · {{ mbPrev.carrier_name || '默认快递' }}
            预估每单运费 {{ fmtMoney(mbPrev.per_order_express_fee) }} · 模式：{{ mbPrev.mode }}
          </div>
          <van-cell-group inset style="margin-top:8px;">
            <van-field v-model="mb.unit_price" type="number" label="结算单价" />
            <van-field v-model="mb.unit_brush_cost" type="number" label="单笔刷单费" />
            <van-field v-model="mb.per_order_express_fee" type="number" label="每单快递费" />
            <van-field v-model="mb.remark" label="备注" placeholder="可选" />
          </van-cell-group>
          <div v-if="(mbPrev.candidates || []).length" class="card mt8" style="padding:8px;">
            <div class="bold" style="margin-bottom:4px;">勾选要回冲的同日正常单（{{ mbRevertKeys.length }}/{{ mbPrev.candidates.length }}）</div>
            <div v-for="c in mbPrev.candidates" :key="`${c.wh_key}:${c.outbound_id}`" class="list-item row" @click="toggleMbRevert(c)">
              <van-checkbox :model-value="mbRevertKeys.includes(`${c.wh_key}:${c.outbound_id}`)" />
              <div class="grow" style="margin-left:6px;">
                <div class="bold">{{ c.code }} · {{ c.wh_name }}</div>
                <div class="muted">{{ c.date }} · {{ c.customer || '—' }} · {{ fmtNum(c.qty) }}{{ c.unit }} · {{ fmtMoney(c.total_amount) }}</div>
              </div>
            </div>
          </div>
        </template>

        <div class="sheet-foot">
          <van-button block plain @click="mbShow = false">取消</van-button>
          <van-button block type="primary" :disabled="!mbPrev" :loading="mbSaving" @click="confirmManualBrush">确认手动刷单</van-button>
        </div>
      </div>
    </van-popup>

    <van-action-sheet v-model:show="qrUnitShow" :actions="qrUnitActions" cancel-text="取消" @select="onQrUnitSelect" />
    <ProductPicker
      v-model:show="qrPickerShow"
      title="选择商品"
      :products="allPickableProducts"
      :note-stock="false"
      @pick="onQrPick"
    />

    <!-- 销售退货（红冲）：退回的货按原单结转成本回补库存，收入/成本反向冲减 -->
    <van-popup v-model:show="returnShow" position="bottom" round :style="{ height: '88%' }">
      <div class="sheet-body">
        <div class="sheet-title">销售退货 · 红冲</div>
        <div class="muted" style="margin-bottom:8px;line-height:1.5;">
          原单 {{ rtInfo.code }} · 客户 {{ rtInfo.customer || '—' }} · {{ rtInfo.date }}<br />
          退回的货按原单结转成本重新入库；收入与成本按数量比例反向冲减，财务报表自动净额。
        </div>
        <div v-if="(rtInfo.returns || []).length" class="muted" style="margin-bottom:8px;">
          已生成退货单：{{ (rtInfo.returns || []).map((x) => `${x.code}（${x.date}，${fmtMoney(x.total_amount)}）`).join('、') }}
        </div>

        <div v-for="l in rtLines" :key="l.line_id" class="io-row">
          <div class="row">
            <span class="grow io-name">
              {{ l.product_name }}
              <van-tag v-if="l.is_dropship" type="warning" plain style="margin-left:4px;">代发</van-tag>
            </span>
            <span class="muted">{{ fmtNum(l.remaining) }}{{ l.unit }} 可退</span>
          </div>
          <div class="muted" style="font-size:12px;">
            原 {{ fmtNum(l.quantity) }}{{ l.unit }} × {{ fmtMoney(l.unit_price) }}
            · 已退 {{ l.returned ? fmtNum(l.returned) + l.unit : '—' }}
            <template v-if="l.spec"> · {{ l.spec }}</template>
          </div>
          <div class="row mt8">
            <van-field
              v-model="l._qty"
              type="number"
              label="本次退货"
              placeholder="0"
              :disabled="l.remaining <= 0"
              @update:model-value="rtClamp(l)"
            />
            <div class="io-amount">{{ fmtMoney(rtLineAmount(l)) }}</div>
          </div>
        </div>

        <van-cell-group inset style="margin-top:8px;">
          <van-field v-model="rtDate" label="退货日期" type="date" />
          <van-field v-model="rtRemark" label="原因 / 备注" placeholder="如：客户用剩退回 / 质量问题" />
        </van-cell-group>
        <div class="muted" style="margin:6px 4px;line-height:1.5;">
          合计：退货金额 <b>¥{{ rtTotal.amount.toFixed(2) }}</b>，冲减成本 <b>¥{{ rtTotal.cogs.toFixed(2) }}</b>
          （按原单结转成本），毛利反向 <b>¥{{ (rtTotal.amount - rtTotal.cogs).toFixed(2) }}</b>
        </div>
        <div class="sheet-foot">
          <van-button block plain @click="returnShow = false">取消</van-button>
          <van-button block type="danger" :loading="rtSaving" @click="submitReturn">确认退货</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 修改出库单（只允许改 客户 / 日期 / 付款状态） -->
    <van-popup v-model:show="editShow" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">修改出库单</div>
        <div class="muted" style="margin-bottom:10px;">
          {{ editForm.code }} · 销售收入 {{ fmtMoney(editForm.total_amount) }}
          <template v-if="num(editForm.adjust_amount)">
            （调整 {{ num(editForm.adjust_amount) > 0 ? '+' : '−' }}{{ fmtMoney(Math.abs(num(editForm.adjust_amount))) }}，实收 {{ fmtMoney(editForm.total_amount + num(editForm.adjust_amount)) }}）
          </template>
        </div>
        <van-cell-group inset>
          <van-field v-model="editForm.customer" label="客户" placeholder="可留空" />
          <van-field v-model="editForm.date" label="日期" type="date" />
          <PayStatusField v-model="editForm.pay_status" hint="待付款：先进「待付款账单」，点「已支付」后才计入财务报表" />
          <van-field label="代收结算">
            <template #input>
              <div class="chip-row">
                <button v-for="op in SETTLE_OPTS" :key="op.key" type="button" class="chip-btn" :class="{ active: editForm.settle_cats.includes(op.key) }" @click="toggleEditSettle(op.key)">
                  {{ op.label }}
                </button>
              </div>
            </template>
          </van-field>
        </van-cell-group>
        <div class="muted" style="font-size:12px;line-height:1.5;margin:8px 4px;">
          保存后操作员记为当前登录账号。商品 / 数量 / 价格如需更正，请删除后重新出库。
        </div>
        <div class="row" style="gap:8px;">
          <van-button block plain @click="editShow = false">取消</van-button>
          <van-button block type="success" :loading="editSaving" @click="saveEdit">保存</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 批量导入（批量出库 / 聚水潭） -->
    <van-popup v-model:show="batchShow" position="bottom" round :style="{ height: '90%' }">
      <div class="sheet-body">
        <div class="sheet-title">{{ batchCfg.title }}</div>
        <div class="muted" style="margin-bottom:10px;">{{ batchCfg.hint }}</div>
        <div class="row wrap" style="gap:8px;margin-bottom:10px;">
          <van-button v-if="batchCfg.tpl" size="small" plain type="primary" icon="down" @click="downloadTpl">下载模板</van-button>
          <van-button size="small" plain icon="upgrade" @click="batchFile && batchFile.click()">选择 Excel</van-button>
          <van-button
            v-if="jstLike && batchFileObj"
            size="small"
            plain
            icon="replay"
            :loading="batchParsing"
            @click="reparse"
          >重新解析{{ batchFileName ? '（' + batchFileName + '）' : '' }}</van-button>
        </div>
        <input ref="batchFile" type="file" accept=".xlsx" style="display:none" @change="parseBatch" />

        <div v-if="batchParsing" class="empty">正在解析…</div>

        <!-- 刷单出库：仓储方推错仓时，确认会先回冲已入账的原出库单 -->
        <div v-if="batchKind === 'brush' && batchRevert.length" class="alert warn">
          ⚠ 有 <b>{{ batchRevert.length }}</b> 张单已在系统里按「正常出库」入过账（仓储方推错仓）。
          确认刷单出库时会先删除原单、回滚库存，并在「盘点记录」里留回冲明细，再按刷单口径入账。
          <div v-for="(o, i) in batchRevert.slice(0, 5)" :key="i" class="muted" style="font-size:12px;">
            {{ o.code }} · {{ o.date }} · {{ fmtMoney(o.total_amount) }}
            <template v-if="o.lines && o.lines.length">
              （{{ o.lines.map((l) => `${l.product_name} ${fmtNum(l.quantity)}${l.unit}`).join('、') }}）
            </template>
          </div>
        </div>

        <!-- 聚水潭 / 刷单出库：不逐单展示，汇总相同商品名的总体预览 -->
        <template v-if="jstLike && batchOrders.length">
          <div class="row" style="justify-content:space-between;margin-bottom:6px;">
            <span class="bold">共 {{ batchOrders.length }} 单 · {{ aggProducts.length }} 种商品</span>
            <span class="bold">合计 {{ fmtMoney(aggTotalAmount) }}</span>
          </div>
          <div v-for="(p, i) in aggProducts" :key="i" class="agg-row">
            <div class="row">
              <span class="grow ellipsis bold">{{ p.name }}</span>
              <span class="muted">{{ p.orders }} 单</span>
            </div>
            <div class="row">
              <span class="grow muted ellipsis">
                单位 {{ p.unit || '—' }} · 总数量 {{ fmtNum(p.qty) }} · 均价 {{ fmtMoney(p.price) }} · 每单 {{ fmtMoney(p.perOrder) }}
              </span>
              <span class="bold">{{ fmtMoney(p.amount) }}</span>
            </div>
            <div v-if="p.deduct" class="muted" style="font-size:11px;">{{ p.deduct }}</div>
          </div>

          <!-- 芳谊放单仓：逐单填「我刷这单的成本」，实时算结算价与最终利润 -->
          <div v-if="brushOrders.length" class="brush-box">
            <div class="bold" style="font-size:13.5px;">
              💳 {{ brushWh.join('、') }} · 逐单刷单结算（{{ brushOrders.length }} 单）
            </div>
            <div class="muted" style="font-size:11px;margin:4px 0;">
              结算价 = 结算收入（已扣店铺扣点） − 快递+包装固定费；利润 = 结算价 − 刷单成本。
              已填 {{ brushFilled }} / {{ brushOrders.length }} 单，未填按 0 计；也可以只填「本次刷单总成本」用下面的「按总额分摊」自动摊到各单。
              这些金额会写进出库单并进报表。
            </div>
            <!-- 一键批量①：每单同一个成本 -->
            <div class="brush-batch">
              <van-field v-model="batchBrushCost" type="number" placeholder="每单同一个成本，如 1475" input-align="right" style="flex:1;" />
              <van-button size="mini" type="primary" @click="brushApply(false)">应用到全部 {{ brushOrders.length }} 单</van-button>
            </div>
            <div class="row" style="gap:8px;margin:6px 0 2px;">
              <van-button size="mini" plain @click="brushApply(true)">只填未填的</van-button>
              <van-button size="mini" plain @click="brushClearCost">清空成本</van-button>
            </div>
            <!-- 一键批量②：只填本次刷单总成本，自动分摊到各单 -->
            <div class="brush-batch">
              <van-field v-model="batchBrushTotal" type="number" placeholder="本次刷单总成本，如 3000" input-align="right" style="flex:1;" />
              <select v-model="brushSplitMode" class="brush-mode">
                <option value="revenue">按结算收入占比</option>
                <option value="avg">平均分摊</option>
              </select>
              <van-button size="mini" type="primary" @click="brushDistribute">按总额分摊</van-button>
            </div>
            <div v-for="(o, bi) in brushOrders" :key="'brush' + bi" class="brush-row">
              <div class="row">
                <span class="grow ellipsis bold">{{ o.doc_no || '（无单号）' }}</span>
                <span class="muted">{{ o.date }}</span>
              </div>
              <div class="muted ellipsis" style="font-size:11px;">{{ brushGoods(o) }}</div>
              <div class="row" style="gap:6px;align-items:center;margin-top:4px;">
                <span class="muted" style="font-size:11px;white-space:nowrap;">结算 {{ fmtMoney(brushIncome(o)) }}</span>
                <van-field v-model="o.brush_fee" type="number" label="快递+包装" label-width="66" input-align="right" style="flex:1;" />
                <van-field v-model="o.brush_cost" type="number" label="刷单成本" label-width="66" input-align="right" placeholder="我刷这单的成本" style="flex:1.2;" />
              </div>
              <div class="row" style="justify-content:flex-end;gap:4px;">
                <span class="muted" style="font-size:12px;">利润</span>
                <span class="bold" :style="{ color: brushProfit(o) >= 0 ? '#07c160' : '#ee0a24' }">{{ fmtMoney(brushProfit(o)) }}</span>
              </div>
            </div>
            <div class="row" style="justify-content:space-between;border-top:1px dashed #e5e5e5;padding-top:6px;">
              <span class="bold">合计利润</span>
              <span class="bold" :style="{ color: brushTotalProfit >= 0 ? '#07c160' : '#ee0a24' }">{{ fmtMoney(brushTotalProfit) }}</span>
            </div>
          </div>
        </template>

        <template v-else-if="batchOrders.length">
          <div class="row" style="justify-content:space-between;margin-bottom:6px;">
            <span class="bold">解析出 {{ batchOrders.length }} 单</span>
            <van-button size="mini" plain @click="toggleBatchAll">{{ batchAllOn ? '全部取消' : '全部勾选' }}</van-button>
          </div>
          <div v-for="(o, oi) in batchOrders" :key="oi" class="io-row">
            <div class="row">
              <van-checkbox v-model="o._on" style="margin-right:8px;" />
              <span class="grow io-name">{{ o.doc_no || '（无单号）' }}</span>
              <span class="muted">{{ o.date }}</span>
            </div>
            <div class="muted">{{ o.customer || '—' }}{{ o.pack_fee ? ' · 打包费 ' + fmtMoney(o.pack_fee) : '' }}{{ o.pack_rule_name ? ' · 规则：' + o.pack_rule_name : '' }}</div>
            <div v-for="(l, li) in o.lines" :key="li" class="batch-line">
              <span class="grow ellipsis">{{ l.product_name }}{{ l.deduct ? `（${l.deduct}）` : '' }}</span>
              <van-field v-model="l.quantity" type="number" style="width:74px;" />
              <van-field v-model="l.price" type="number" style="width:84px;" />
              <span class="io-amount">{{ fmtMoney(num(l.quantity) * num(l.price)) }}</span>
            </div>
          </div>
        </template>

        <div v-if="batchUnmapped.length" class="alert warn">
          ⚠ 未关联商品 {{ batchUnmapped.length }} 个，可点「去新增商品」按该名称新建（保存后回来点「重新解析」即按名称自动匹配）：
          <div class="unmapped-list">
            <div v-for="c in batchUnmapped" :key="c" class="unmapped-item">
              <span class="grow ellipsis">{{ c }}</span>
              <van-button size="mini" plain type="primary" icon="plus" @click="goNewProduct(c)">去新增商品</van-button>
            </div>
          </div>
          <div v-if="jstLike" style="margin-top:8px;">
            <div v-if="brushHit.length" class="muted" style="font-size:12px;margin-bottom:6px;">
              本文件含放单仓单据（{{ brushHit.join('、') }}），已<b>不自动</b>跑 AI 归并（放单仓商品名多是占位名，自动新增会建出垃圾商品）——这些商品请点「去新增商品」新建，或到「聚水潭关联」页手动关联。
            </div>
            <van-button size="mini" plain type="primary" :loading="aiPreviewing" @click="aiAutoPreview">
              {{ brushHit.length ? '仍要跑一次 AI 归并' : '重新生成 AI 方案' }}
            </van-button>
          </div>
        </div>

        <!-- AI 自动新增方案（只试算，用户确认后才真正新增） -->
        <div v-if="batchKind === 'jushuitan' && aiPreviewing" class="alert ok">🤖 AI 正在归并商品并生成新增方案…</div>
        <div v-else-if="batchKind === 'jushuitan' && aiPlan" class="ai-plan">
          <div class="bold">🤖 AI 自动新增方案（尚未写入，确认后才生效）</div>
          <div class="muted">{{ aiPlan.message }}</div>
          <div v-if="aiNewProducts.length" style="margin-top:6px;">
            <b>将新增 {{ aiNewProducts.length }} 个库存大类</b>
            <div class="muted">{{ aiNewProducts.map((x) => `${x.name}（${x.category}）`).join('、') }}</div>
          </div>
          <div v-if="(aiPlan.mappings || []).length" style="margin-top:6px;">
            <b>将关联 {{ aiPlan.mappings.length }} 个商品名</b>
            <div v-for="m in aiPlan.mappings" :key="m.code" class="muted ellipsis">{{ m.code }} → {{ m.target }}</div>
          </div>
          <div v-if="(aiPlan.leftover || []).length" style="margin-top:6px;">
            <b>仍无法自动关联 {{ aiPlan.leftover.length }} 个</b>，请手动新增：
            <div class="unmapped-list">
              <div v-for="c in aiPlan.leftover" :key="c" class="unmapped-item">
                <span class="grow ellipsis">{{ c }}</span>
                <van-button size="mini" plain type="primary" icon="plus" @click="goNewProduct(c)">去新增商品</van-button>
              </div>
            </div>
          </div>
          <div class="row" style="gap:8px;margin-top:10px;">
            <van-button block size="small" plain :loading="aiPreviewing" @click="aiAutoPreview">重新生成方案</van-button>
            <van-button block size="small" type="primary" :loading="aiApplying" @click="aiApplyPlan">确认新增并重新解析</van-button>
          </div>
        </div>
        <div v-if="batchSkipText" class="alert warn">⚠ 跳过：{{ batchSkipText }}</div>
        <div v-if="batchFailed.length" class="alert err">
          解析失败 {{ batchFailed.length }} 条：{{ batchFailed.slice(0, 5).map((f) => f.reason).join('；') }}
        </div>

        <div class="sheet-foot">
          <van-button block plain @click="batchShow = false">关闭</van-button>
          <van-button block type="success" :disabled="!batchOrders.length" :loading="batchSaving" @click="confirmBatch">
            确认出库
          </van-button>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, reactive, computed, watch, onMounted, onActivated } from 'vue'
import { useRouter } from 'vue-router'
import { showToast, showConfirmDialog } from 'vant'
import api, { upload, downloadFile } from '../api'
import ProductPicker from '../components/ProductPicker.vue'
import AttachmentField from '../components/AttachmentField.vue'
import RemarkView from '../components/RemarkView.vue'
import OperatorField from '../components/OperatorField.vue'
import PayStatusField from '../components/PayStatusField.vue'
import { ensureUserName } from '../utils/user'
import { fmtMoney, fmtNum, num, defaultUnit, unitFactor, priceOf, todayStr, daysAgoStr } from '../utils/format'
import { exprFee } from '../utils/express'
import { splitSearchKeywords, prodCatsOf, searchHit } from '../utils/search'

const router = useRouter()
const tab = ref('new')
const refreshing = ref(false)

/* ---------- 新增 ---------- */
const form = reactive({ date: todayStr(), customer: '', operator: '', remark: '', pay_status: 'paid', adjust: '' })
const rows = ref([newRow()])
const saving = ref(false)
const previewing = ref(false)
const preview = ref(null)
const packFeeTotal = ref('0')
// 是否按整单毛重自动结算快递费（关掉就不加快递费行；预览里删掉「快递费」行也会自动关掉）
const autoExpress = ref(true)
// 固定费用合计是否被手动改过（改过就别让「预览结算」覆盖掉用户的数）
const feeManual = ref(false)

/* ---------- 多快递公司：本单可选快递公司 / 手改快递费（在「快递费」页维护各司规则） ---------- */
const expressList = ref([])       // [{id,name,mode,first_kg_fee,per_extra_kg,rate_per_kg,round_up}]
const expressDefault = ref('')    // 默认快递公司 id
const expressCarrier = ref('')    // 本单显式选择（空 = 按商品绑定 / 默认快递）
const expressManual = ref(null)   // 手填的快递费（null = 按毛重规则自动算）

async function loadExpressCarriers() {
  try {
    const r = await api('/api/express/rule')
    expressList.value = r.carriers || []
    expressDefault.value = r.default_carrier || (expressList.value[0] || {}).id || ''
  } catch (e) { expressList.value = []; expressDefault.value = '' }
}
/** 本单选用的快递公司：显式选过 → 自动快递费行上的选择 → 空（后端按商品绑定 / 默认快递） */
function outCarrierId() {
  if (expressCarrier.value) return expressCarrier.value
  const row = (preview.value?.pack_lines || []).find((p) => p.express_weight != null)
  return (row && row._carrier) || null
}
/** 是否「按整单毛重自动算出的快递费行」（只有这种行能切快递公司 / 手改费用） */
function isAutoExpressRow(pl) { return !!(pl && pl.express_weight != null) }
function onCarrierChange(i, id) {
  const pl = preview.value.pack_lines[i]
  if (pl) pl._carrier = id
  expressCarrier.value = id
  expressManual.value = null     // 换了公司：手填金额作废，改按新公司规则算
  doPreview()
}
function onExpressFeeInput(pl, v) {
  const raw = String(v == null ? '' : v).trim()
  pl._fee = raw === '' ? null : num(raw)
  expressManual.value = pl._fee
}
function resetExpressFee() {
  expressManual.value = null
  const row = (preview.value?.pack_lines || []).find((p) => p.express_weight != null)
  if (row) row._fee = null
  doPreview()
}


/* ---------- 实收金额口径：客户承担的关联结算（包材 / 人工 / 快递费 / 固定成本） ----------
   客户付款里含包材/工时/运费时勾上（默认全勾），勾选后计入「实收金额」与报表收入；
   成本侧的包材/快递照旧结转。选择记在浏览器里，下一单沿用（与桌面端同一口径）。 */
const SETTLE_OPTS = [
  { key: 'material', label: '包材 / 耗材' },
  { key: 'labor', label: '人工（打包费）' },
  { key: 'express', label: '快递费' },
  { key: 'fee', label: '固定成本' },
]
const SETTLE_LABEL = { material: '包材', labor: '人工', express: '快递费', fee: '固定成本' }
const settleCatLabel = (k) => SETTLE_LABEL[k] || '其他'

function loadSettleCats() {
  try {
    const v = JSON.parse(localStorage.getItem('settleCats') || 'null')
    // 没记录过就保持表单默认（全勾）；显式存过（含全不选）才覆盖
    if (Array.isArray(v)) return v.filter((k) => k in SETTLE_LABEL)
  } catch (e) { /* 隐私模式忽略 */ }
  return ['material', 'labor', 'express']
}
const settleCats = ref(loadSettleCats())
watch(settleCats, (v) => {
  try { localStorage.setItem('settleCats', JSON.stringify(v || [])) } catch (e) { /* 忽略 */ }
}, { deep: true })
function setSettleAll(on) { settleCats.value = on ? SETTLE_OPTS.map((c) => c.key) : [] }
const settleCatsLabel = () => (settleCats.value || []).map((k) => SETTLE_LABEL[k]).filter(Boolean).join('、')

/** 关联结算行归到「实收」的哪一类（与后端 services.pack_settle_cat 口径一致） */
function packSettleCat(pl) {
  if (pl && pl.settle_cat) return pl.settle_cat
  const p = PRODUCTS.value.find((x) => x.id === (pl && pl.product_id))
  const c = ((p && p.category) || '').trim()
  const n = ((p && p.name) || '').trim()
  if (c === '人工') return 'labor'
  if (c === '快递') return 'express'
  if (n.endsWith('打包')) return 'labor'
  return 'material'
}
/** 勾选的关联结算合计（= 客户代收，计入实收金额） */
function settleIncomeLocal() {
  const p = preview.value
  if (!p) return 0
  const cats = settleCats.value || []
  let sum = 0
  ;(p.pack_lines || []).forEach((pl) => {
    if (cats.includes(packSettleCat(pl))) sum += packLineCost(pl)
  })
  if (cats.includes('fee')) sum += num(packFeeTotal.value)
  return Math.round(sum * 100) / 100
}
const settleHint = computed(() => {
  const s = settleIncomeLocal()
  return s
    ? `客户代收：${settleCatsLabel()} ${fmtMoney(s)} → 实收 ${fmtMoney(saleAmount.value + s + num(form.adjust))}`
    : '当前：实收 = 货款 + 调整（客户不承担关联结算）'
})

function newRow() {
  return { product_id: '', name: '', unit: '', qty: '1', price: '0', _factor: 1, _base_unit: '', _product: null }
}
const saleAmount = computed(() => rows.value.reduce((s, r) => s + rowAmount(r), 0))
const rowAmount = (r) => (r.product_id ? num(r.qty) * num(r.price) : 0)

function addRow() { rows.value.push(newRow()) }
function clearRows() {
  rows.value = [newRow()]
  preview.value = null
  form.adjust = ''
  feeManual.value = false
  expressManual.value = null
  expressCarrier.value = ''
}
function removeRow(i) { rows.value.splice(i, 1) }

/** 实收金额（= 销售收入 + 抹零/凑整调整） */
const finalOf = (o) => num(o.final_amount != null ? o.final_amount : num(o.total_amount) + num(o.adjust_amount))

function saleLines() {
  return rows.value
    .filter((r) => r.product_id && num(r.qty) > 0)
    .map((r) => ({ product_id: +r.product_id, unit: r.unit, quantity: num(r.qty), price: num(r.price) }))
}

async function doPreview() {
  const lines = saleLines()
  if (!lines.length) { showToast('请至少添加一行销售商品'); return }
  previewing.value = true
  try {
    if (!expressList.value.length) await loadExpressCarriers()   // 快递费行要能选公司
    const r = await api('/api/outbounds/preview', 'POST', {
      lines,
      auto_express: autoExpress.value,
      // 手动挑选的关联物品带上：后端追加在自动带出的结算项后面，一起按 FIFO 算成本
      extra_pack_lines: manualPackLines(),
      settle_cats: settleCats.value,      // 实收含哪些关联结算（后端据此回 settle_income）
      express_fee: expressManual.value,   // 手动改过快递费：预览也按这个金额算，与提交一致
      express_carrier: outCarrierId(),    // 本单绑定的快递公司（不选 = 商品绑定 / 默认快递）
    })
    applyPreview(r)
  } catch (e) { showToast('预览失败：' + e.message) }
  previewing.value = false
}

/** 接管服务端预览结果：记下每行「原展示单位」，换单位后 FIFO 单价不再适用 */
function applyPreview(r) {
  ;(r.pack_lines || []).forEach((pl) => { pl._orig_unit = pl.unit })
  // 快递费：手改金额 / 选中的公司要沿用，别被这次预览重置
  const exp = (r.pack_lines || []).find((p) => p.express_weight != null)
  if (exp) {
    exp._fee = expressManual.value
    if (expressCarrier.value) exp._carrier = expressCarrier.value
  }
  preview.value = r
  // 固定费用：手动改过就保留用户的数（服务端建议值不覆盖）
  if (!feeManual.value) packFeeTotal.value = String(r.total_fee != null ? r.total_fee : 0)
}
/** 固定费用被手动改过 → 记住，别被「预览结算」覆盖 */
function onFeeInput() { feeManual.value = true }
/** 手动挑选的关联物品：重新预览时交回后端，一起按 FIFO 算成本 */
function manualPackLines() {
  return (preview.value?.pack_lines || [])
    .filter((pl) => pl.manual && num(pl.quantity) > 0)
    .map((pl) => ({ product_id: pl.product_id, unit: pl.unit, quantity: num(pl.quantity) }))
}
/** 是否是「按整单毛重自动算出来的快递费行」（提交时要排除：后端会自己按 auto_express 再算） */
function isAutoExpressLine(pl) {
  if (pl.manual) return false
  const p = PRODUCTS.value.find((x) => x.id === pl.product_id)
  return !!(p && p.category === '快递')
}

/* 预览区成本重算（包材数量/单位被手动改过时）
   成本优先采用后端 build_order 给出的先进先出(FIFO)单位成本（unit_price，按展示单位），
   与保存后的出库单一致；缺失时回退「库存均价 or 参考成本 × 单位换算系数」估算。
   快递费行的商品无库存成本，直接沿用后端给出的每单费用（unit_price）。 */
function packLineBaseCost(pl) {
  const p = PRODUCTS.value.find((x) => x.id === pl.product_id)
  if (p && p.category === '快递') return 0
  return p ? (num(p.avg_cost) || num(p.unit_cost)) : 0
}
function packLineUnitPrice(pl) {
  // 快递费行：手填金额优先（与提交时 express_fee 一致）
  if (isAutoExpressRow(pl) && pl._fee != null) return num(pl._fee)
  // 单位被改过：后端的 FIFO 单价是按原单位给的，不再适用 → 用库存均价估算兜底
  const sameUnit = pl._orig_unit == null || pl._orig_unit === pl.unit
  const up = sameUnit ? num(pl.unit_price) : 0
  if (up > 0) return up
  const base = packLineBaseCost(pl)
  if (base > 0) {
    const p = PRODUCTS.value.find((x) => x.id === pl.product_id)
    return base * unitFactor(p, pl.unit)
  }
  return 0
}
/** 关联物品选择器 + 手动行（后端会按 FIFO 实算成本，重新预览时继续带上） */
const packPickerShow = ref(false)
async function openPackPicker() {
  if (!preview.value) { showToast('先点「预览结算」，再挑关联出库物品'); return }
  await ensureProducts()
  packPickerShow.value = true
}
function onPickPack(p) {
  const list = preview.value.pack_lines
  const unit = defaultUnit(p)
  list.push({
    product_id: p.id, product_name: p.name, unit, quantity: 1,
    unit_price: 0, manual: true, settle_cat: packSettleCat({ product_id: p.id }),
    _orig_unit: unit,
  })
  showToast(`已添加关联物品：${p.name}（数量按本单用量改）`)
  doPreview()   // 立刻重算一次：让它按 FIFO 出准成本，而不是停留在均价估算
}
function packLineCost(pl) {
  return packLineUnitPrice(pl) * num(pl.quantity)
}
function removePackLine(i) {
  const pl = (preview.value.pack_lines || [])[i]
  const p = pl && PRODUCTS.value.find((x) => x.id === pl.product_id)
  // 删掉「快递费」行 → 同步关闭自动计快递费，否则重新预览/提交时又被自动算上
  if (p && p.category === '快递') {
    autoExpress.value = false
    showToast('已关闭自动计快递费，本单不算快递费')
  }
  preview.value.pack_lines.splice(i, 1)
  calcPreview()
}

const totals = computed(() => {
  const p = preview.value
  if (!p) return { amount: 0, settleIn: 0, final: 0, adjust: 0, cogs: 0, gross: 0, net: 0 }
  const amount = (p.sale_lines || []).reduce((s, l) => s + num(l.amount), 0)
  const goodsCogs = (p.sale_lines || []).reduce((s, l) => s + num(l.cogs), 0)
  const packCogs = (p.pack_lines || []).reduce((s, l) => s + packLineCost(l), 0)
  const fee = num(packFeeTotal.value)
  const adjust = num(form.adjust)      // 抹零/凑整：正=加收，负=抹零（差额记「金额调整」其他收支）
  const settleIn = settleIncomeLocal() // 客户随货款付回的关联结算（勾选的类别）
  const final = amount + settleIn + adjust   // 实收金额
  const cogs = goodsCogs + packCogs
  // 毛利 = 收入 + 代收 − 成本；净利按实收口径（抹零差额已计入其他收支）
  return { amount, settleIn, final, adjust, cogs, gross: amount + settleIn - cogs, net: final - cogs - fee }
})
function calcPreview() {}

async function submit() {
  const lines = saleLines()
  if (!lines.length) { showToast('请至少添加一行销售商品'); return }
  // 自动算出来的「快递费」行不提交：后端会按整单毛重自己结算（提交会被算两遍）
  const packLines = (preview.value?.pack_lines || [])
    .filter((l) => num(l.quantity) > 0 && !isAutoExpressLine(l))
    .map((l) => ({
      product_id: l.product_id,
      unit: l.unit,
      quantity: num(l.quantity),
      is_labor: !!l.is_labor,
      sale_product_id: l.sale_product_id != null ? l.sale_product_id : null,
    }))
  saving.value = true
  try {
    const adjust = num(form.adjust)   // 抹零/凑整：差额自动记「金额调整」其他收支
    const settleIn = settleIncomeLocal()
    const r = await api('/api/outbounds', 'POST', {
      customer: form.customer,
      operator: form.operator,
      date: form.date,
      remark: form.remark,
      lines,
      pack_lines: packLines,
      pack_fee_total: num(packFeeTotal.value),
      auto_express: autoExpress.value,   // 与预览一致：关掉就不再自动加快递费
      pay_status: form.pay_status,
      adjust_amount: adjust,
      settle_cats: settleCats.value,     // 实收含哪些关联结算（客户随货款付回来的包材/人工/运费）
      express_fee: expressManual.value,  // 手改过快递费：按手填金额落库（空=后端按毛重自动算）
      express_carrier: outCarrierId(),   // 本单绑定的快递公司（不选=商品绑定/默认快递）
    })
    const warns = (r.warnings || []).length ? '\n⚠ ' + r.warnings.join('；') : ''
    const settleTip = settleIn ? `（实收含${settleCatsLabel()} ${fmtMoney(settleIn)}）` : ''
    showToast(
      '出库成功'
      + (adjust ? `（调整 ${adjust > 0 ? '+' : '−'}${Math.abs(adjust).toFixed(2)}，已记其他收支）` : '')
      + settleTip
      + (form.pay_status === 'unpaid' ? '（待付款，已进待付款账单）' : '')
      + warns
    )
    clearRows()
    form.customer = ''
    form.remark = ''
    form.pay_status = 'paid'
    autoExpress.value = true   // 复位：下一笔仍默认自动计快递费
    feeManual.value = false
    loadList()
  } catch (e) { showToast('出库失败：' + e.message) }
  saving.value = false
}

/* ---------- 商品 / 单位 ---------- */
/* ---------- 货款回收：同一商品快速入库 + 按销售价出库，算这一笔的净利 ---------- */
const qrShow = ref(false)
const qrSaving = ref(false)
const qrPickerShow = ref(false)
const qrUnitShow = ref(false)
const qrUnitActions = ref([])
const qrProduct = ref(null)
const qr = reactive({
  mode: 'stock', cost_mode: 'auto', cost_unit_price: '', sync_to_ledger: true,
  date: todayStr(), customer: '', unit: '',
  inQty: '0', inPrice: '', inTotal: '', inFreight: '', inHandling: '', inAdjust: '',
  outQty: '1', outPrice: '', outTotal: '', outFreight: '', outHandling: '', outFee: '', outAdjust: '',
  remark: '',
})
const qrBatches = ref([])
const qrBatchIds = ref([])
let qrInLast = 'qty'
let qrOutLast = 'qty'
const qrFifoCost = ref(null)
const qrFifoWarn = ref('')
let qrTimer = null
let qrSeq = 0

function qrInOnQty() {
  qrInLast = 'qty'
  if (num(qr.inQty) > 0 && num(qr.inPrice) >= 0) qr.inTotal = String(round2(num(qr.inQty) * num(qr.inPrice)))
  qrCalc()
}
function qrInOnPrice() {
  qrInLast = 'price'
  if (num(qr.inQty) > 0 && num(qr.inPrice) >= 0) qr.inTotal = String(round2(num(qr.inQty) * num(qr.inPrice)))
  qrCalc()
}
function qrInOnTotal() {
  const t = num(qr.inTotal)
  if (t <= 0) return
  if (qrInLast === 'price' && num(qr.inPrice) > 0) qr.inQty = String(+(t / num(qr.inPrice)).toFixed(4))
  else if (num(qr.inQty) > 0) qr.inPrice = String(+(t / num(qr.inQty)).toFixed(4))
  qrCalc()
}
function qrOutOnQty() {
  qrOutLast = 'qty'
  if (num(qr.outQty) > 0 && num(qr.outPrice) >= 0) qr.outTotal = String(round2(num(qr.outQty) * num(qr.outPrice)))
  qrCalc()
}
function qrOutOnPrice() {
  qrOutLast = 'price'
  if (num(qr.outQty) > 0 && num(qr.outPrice) >= 0) qr.outTotal = String(round2(num(qr.outQty) * num(qr.outPrice)))
  qrCalc()
}
function qrOutOnTotal() {
  const t = num(qr.outTotal)
  if (t <= 0) return
  if (qrOutLast === 'price' && num(qr.outPrice) > 0) qr.outQty = String(+(t / num(qr.outPrice)).toFixed(4))
  else if (num(qr.outQty) > 0) qr.outPrice = String(+(t / num(qr.outQty)).toFixed(4))
  qrCalc()
}
function toggleQrBatch(id) {
  const i = qrBatchIds.value.indexOf(id)
  if (i >= 0) qrBatchIds.value.splice(i, 1)
  else qrBatchIds.value.push(id)
}

/* 线下优惠 / 价格折让 */
const discShow = ref(false)
const discSaving = ref(false)
const disc = reactive({ mode: 'total', product_id: null, product_name: '', date: todayStr(), discount_amount: '', qty: '', per_unit_discount: '', customer: '', remark: '' })
let qrPickTarget = 'qr'
function openDiscount() {
  ensureProducts().then(() => {
    Object.assign(disc, { mode: 'total', product_id: null, product_name: '', date: todayStr(), discount_amount: '', qty: '', per_unit_discount: '', customer: '', remark: '' })
    discShow.value = true
  })
}
function openDiscPick() { qrPickTarget = 'disc'; ensureProducts().then(() => { qrPickerShow.value = true }) }
async function submitDiscount() {
  if (!disc.product_id) { showToast('请选择商品'); return }
  const body = {
    product_id: disc.product_id,
    date: disc.date || todayStr(),
    customer: disc.customer.trim(),
    remark: disc.remark.trim(),
    discount_amount: disc.mode === 'total' ? num(disc.discount_amount) : 0,
    qty: disc.mode === 'by_qty' ? num(disc.qty) : 0,
    per_unit_discount: disc.mode === 'by_qty' ? num(disc.per_unit_discount) : 0,
  }
  if (disc.mode === 'total' && body.discount_amount <= 0) { showToast('请填写折让总额'); return }
  if (disc.mode === 'by_qty' && (body.qty <= 0 || body.per_unit_discount <= 0)) { showToast('请填写件数与单件折让'); return }
  discSaving.value = true
  try {
    const r = await api('/api/outbounds/price-discount', 'POST', body)
    discShow.value = false
    showToast(`已生成优惠折让单 ${(r.order && r.order.code) || ''}`)
    loadList()
  } catch (e) { showToast('提交失败：' + e.message) }
  discSaving.value = false
}

/* 手动刷单出库 */
const mbShow = ref(false)
const mbPreviewing = ref(false)
const mbSaving = ref(false)
const mbPrev = ref(null)
const mbRevertKeys = ref([])
const mb = reactive({
  product_id: null, product_name: '', date: todayStr(), order_count: '1', qty_per_order: '1',
  warehouse_party: '', unit_price: '', unit_brush_cost: '', per_order_express_fee: '', remark: '',
})
async function openManualBrush() {
  await ensureProducts()
  mbPrev.value = null
  mbRevertKeys.value = []
  try {
    const opts = await api('/api/brush-out/manual/options')
    if (opts.default_brush_fee != null) mb.unit_brush_cost = String(opts.default_brush_fee)
    if (!mb.warehouse_party && (opts.brush_warehouses || []).length) mb.warehouse_party = opts.brush_warehouses[0]
  } catch (e) {}
  mbShow.value = true
}
function openMbPick() { qrPickTarget = 'mb'; ensureProducts().then(() => { qrPickerShow.value = true }) }
async function previewManualBrush() {
  if (!mb.product_id) { showToast('请选择商品'); return }
  mbPreviewing.value = true
  try {
    const r = await api('/api/brush-out/manual/preview', 'POST', {
      product_id: mb.product_id,
      date: mb.date || todayStr(),
      order_count: num(mb.order_count) || 1,
      qty_per_order: num(mb.qty_per_order) || 1,
      warehouse_party: mb.warehouse_party.trim(),
    })
    mbPrev.value = r
    mb.unit_price = String(r.default_price || 0)
    mb.per_order_express_fee = String(r.per_order_express_fee || 0)
    mbRevertKeys.value = (r.recommended || []).map((x) => `${x.wh_key}:${x.outbound_id}`)
  } catch (e) { showToast('预览失败：' + e.message) }
  mbPreviewing.value = false
}
function toggleMbRevert(c) {
  const k = `${c.wh_key}:${c.outbound_id}`
  const i = mbRevertKeys.value.indexOf(k)
  if (i >= 0) mbRevertKeys.value.splice(i, 1)
  else mbRevertKeys.value.push(k)
}
async function confirmManualBrush() {
  mbSaving.value = true
  try {
    const targets = mbRevertKeys.value.map((k) => {
      const [wh_key, oid] = k.split(':')
      return { wh_key, outbound_id: +oid }
    })
    const r = await api('/api/brush-out/manual/confirm', 'POST', {
      product_id: mb.product_id,
      date: mb.date || todayStr(),
      order_count: num(mb.order_count) || 1,
      qty_per_order: num(mb.qty_per_order) || 1,
      unit_price: num(mb.unit_price),
      unit_brush_cost: num(mb.unit_brush_cost),
      per_order_express_fee: num(mb.per_order_express_fee),
      warehouse_party: mb.warehouse_party.trim(),
      revert_targets: targets,
      remark: mb.remark.trim(),
    })
    mbShow.value = false
    showToast(`手动刷单已入账 ${r.created || 0} 单，净利 ${fmtMoney(r.net_profit)}`)
    loadList()
  } catch (e) { showToast('提交失败：' + e.message) }
  mbSaving.value = false
}

const qrProductName = computed(() => (qrProduct.value ? qrProduct.value.name : ''))
const qrOutFees = computed(() => num(qr.outFreight) + num(qr.outHandling) + num(qr.outFee))
const qrProfitText = computed(() => {
  const inQty = num(qr.inQty)
  const revenue = num(qr.outQty) * num(qr.outPrice)
  const outAdjust = num(qr.outAdjust)
  if (inQty > 0) {
    // 有本次采购：成本按本批到岸价算
    const purchase = inQty * num(qr.inPrice) + num(qr.inFreight) + num(qr.inHandling)
    const landed = purchase / inQty
    const net = revenue + outAdjust - num(qr.outQty) * landed - qrOutFees.value - num(qr.inAdjust)
    return `净利 ${fmtMoney(net)} · 出库收入净额 ${fmtMoney(revenue + outAdjust)} − 入库成本净额 ${fmtMoney(num(qr.outQty) * landed + num(qr.inAdjust))} − 出库费用 ${fmtMoney(qrOutFees.value)}`
  }
  if (qrFifoCost.value == null) {
    return `净利 计算中…（入库填 0：按库存 FIFO 成本计算）${qrFifoWarn.value ? ' · ' + qrFifoWarn.value : ''}`
  }
  const net = revenue + outAdjust - qrFifoCost.value - qrOutFees.value
  return `净利 ${fmtMoney(net)} · 出库收入净额 ${fmtMoney(revenue + outAdjust)} − 出库成本(FIFO) ${fmtMoney(qrFifoCost.value)} − 出库费用 ${fmtMoney(qrOutFees.value)}`
})

function openQuickRecovery() {
  ensureProducts().then(() => { qrShow.value = true })
}
function openQrPicker() { qrPickTarget = 'qr'; ensureProducts().then(() => { qrPickerShow.value = true }) }
async function onQrPick(p) {
  if (qrPickTarget === 'disc') { disc.product_id = p.id; disc.product_name = p.name; qrPickTarget = 'qr'; return }
  if (qrPickTarget === 'mb') { mb.product_id = p.id; mb.product_name = p.name; mb.warehouse_party = p.warehouse_party || mb.warehouse_party; mbPrev.value = null; qrPickTarget = 'qr'; return }
  qrProduct.value = p
  qr.unit = defaultUnit(p)
  fillQrPrice()
  qrBatchIds.value = []
  try {
    const b = await api(`/api/inbounds/batches?product_id=${p.id}&limit=40`)
    qrBatches.value = b.batches || []
  } catch (e) { qrBatches.value = [] }
  qrCalc()
}
/** 入库单价自动带出：最近入库价 → 参考成本（按所选单位换算），可手改 */
function fillQrPrice() {
  const p = qrProduct.value
  if (!p) return
  const f = unitFactor(p, qr.unit)
  const lastBase = num(p.last_in_price)
  const refBase = num(p.unit_cost)
  const base = lastBase > 0 ? lastBase : refBase
  qr.inPrice = base > 0 ? String(+(base * f).toFixed(6)) : ''
}
function openQrUnit() {
  const p = qrProduct.value
  if (!p) { showToast('先选商品'); return }
  const keys = Object.keys(p.conversions || {})
  qrUnitActions.value = (keys.length ? keys : [qr.unit]).map((u) => ({ name: u, value: u }))
  qrUnitShow.value = true
}
function onQrUnitSelect(a) {
  qr.unit = a.value
  fillQrPrice()
  qrUnitShow.value = false
  qrCalc()
}
/** 入库为 0 时成本要按库存 FIFO 实算：借用出库预览接口取真实成本（防抖） */
function qrCalc() {
  if (num(qr.inQty) > 0) { qrFifoCost.value = null; qrFifoWarn.value = ''; return }
  const p = qrProduct.value
  const qty = num(qr.outQty)
  if (!p || !qr.unit || !(qty > 0)) return
  clearTimeout(qrTimer)
  qrTimer = setTimeout(async () => {
    const seq = ++qrSeq
    try {
      const r = await api('/api/outbounds/preview', 'POST', {
        lines: [{ product_id: p.id, unit: qr.unit, quantity: qty, price: num(qr.outPrice) }],
        auto_express: false, extra_pack_lines: [], settle_cats: [],
      })
      if (seq !== qrSeq) return
      qrFifoCost.value = Math.round(num(r.total_cogs) * 100) / 100
      qrFifoWarn.value = (r.warnings || []).join('；')
    } catch (e) {
      if (seq !== qrSeq) return
      qrFifoCost.value = null
      qrFifoWarn.value = '成本预览失败：' + e.message
    }
  }, 300)
}
async function qrSubmit() {
  const p = qrProduct.value
  if (!p) { showToast('请选择商品'); return }
  const inQty = qr.mode === 'buy_sell' ? num(qr.inQty) : 0
  const outQty = num(qr.outQty)
  if (!qr.unit) { showToast('请选择单位'); return }
  if (inQty < 0 || !(outQty > 0)) { showToast('出库数量要大于 0'); return }
  if (inQty > 0 && outQty > inQty + 1e-9) { showToast('出库数量不能大于本次入库数量'); return }
  let costUnit = null
  if (qr.mode === 'stock') {
    if (qr.cost_mode === 'custom') costUnit = num(qr.cost_unit_price)
    else if (qr.cost_mode === 'batches' && qrBatchIds.value.length) {
      const chosen = qrBatches.value.filter((b) => qrBatchIds.value.includes(b.id))
      const wSum = chosen.reduce((s, b) => s + num(b.remain_du), 0)
      if (wSum > 0) costUnit = chosen.reduce((s, b) => s + num(b.remain_du) * num(b.landed_per_du), 0) / wSum
    }
  }
  qrSaving.value = true
  try {
    const r = await api('/api/outbounds/quick-recovery', 'POST', {
      date: qr.date || todayStr(),
      product_id: p.id,
      unit: qr.unit,
      in_quantity: inQty, in_price: num(qr.inPrice),
      in_freight: num(qr.inFreight), in_handling: num(qr.inHandling), in_adjust: num(qr.inAdjust),
      out_quantity: outQty, out_price: num(qr.outPrice),
      out_freight: num(qr.outFreight), out_handling: num(qr.outHandling), out_fee: num(qr.outFee),
      out_adjust: num(qr.outAdjust),
      cost_mode: qr.mode === 'stock' ? qr.cost_mode : 'auto',
      cost_unit_price: costUnit,
      sync_to_ledger: !!qr.sync_to_ledger,
      customer: (qr.customer || '').trim(),
      remark: qr.remark || '',
    })
    qrShow.value = false
    const warns = (r.warnings || []).length ? `\n⚠ ${r.warnings.join('；')}` : ''
    const inTip = r.inbound_code ? `入库 ${r.inbound_code} / ` : '（库存转卖）'
    showToast(`货款回收已入账：${inTip}出库 ${r.outbound_code}，净利 ${fmtMoney(r.net_profit)}${r.ledger_synced ? '（已同步管理账）' : ''}${warns}`)
    loadList()
  } catch (e) { showToast('货款回收失败：' + e.message) }
  qrSaving.value = false
}

const PRODUCTS = ref([])
const pickerShow = ref(false)
let pickIndex = 0
const pickableProducts = computed(() =>
  PRODUCTS.value.filter((p) => p.is_active && !['人工', '快递'].includes(p.category))
)
// 手动挑选关联出库物品：任意在用商品都可选（含包材 / 人工 / 快递费）
const allPickableProducts = computed(() => PRODUCTS.value.filter((p) => p.is_active))
async function ensureProducts() {
  if (PRODUCTS.value.length) return
  try { PRODUCTS.value = await api('/api/products') } catch (e) {}
}
async function openPicker(i) {
  pickIndex = i
  await ensureProducts()
  pickerShow.value = true
}
function onPick(p) {
  const r = rows.value[pickIndex]
  r.product_id = p.id
  r.name = p.name
  r._product = p
  r.unit = p.product_type === 'order' ? '单' : defaultUnit(p)
  r._factor = p.product_type === 'order' ? 1 : unitFactor(p, r.unit)
  r._base_unit = p.base_unit
  r._conversions = p.conversions || {}
  const pr = p.product_type === 'order' ? num(p.sale_price) : priceOf(p, r.unit)
  r.price = pr > 0 ? pr.toFixed(2) : '0'
  if (preview.value) preview.value = null
}

const unitShow = ref(false)
let unitIndex = 0
const unitActions = ref([])
function openUnit(i) {
  const r = rows.value[i]
  if (!r.product_id) return
  unitIndex = i
  const convs = r._product && r._product.product_type === 'order' ? { 单: 1 } : r._conversions || {}
  unitActions.value = Object.keys(convs).map((u) => ({ name: u, value: u }))
  if (!unitActions.value.length) unitActions.value = [{ name: r.unit, value: r.unit }]
  unitShow.value = true
}
function onUnitSelect(a) {
  const r = rows.value[unitIndex]
  r.unit = a.value
  r._factor = num((r._conversions || {})[a.value]) || 1
  const pr = r._product ? priceOf(r._product, a.value) : 0
  if (pr > 0) r.price = pr.toFixed(2)
  unitShow.value = false
  if (preview.value) preview.value = null
}

const packUnitShow = ref(false)
let packIndex = 0
const packUnitActions = ref([])
function openPackUnit(i) {
  packIndex = i
  const pl = preview.value.pack_lines[i]
  const p = PRODUCTS.value.find((x) => x.id === pl.product_id)
  const convs = (p && p.conversions) || { [pl.unit]: 1 }
  packUnitActions.value = Object.keys(convs).map((u) => ({ name: u, value: u }))
  packUnitShow.value = true
}
function onPackUnitSelect(a) {
  const pl = preview.value.pack_lines[packIndex]
  pl.unit = a.value
  // 换了单位：后端给的 FIFO 单价是按原单位算的，清掉让它回退库存均价估算
  if (pl._orig_unit != null && pl._orig_unit !== a.value) pl.unit_price = 0
  packUnitShow.value = false
}

/* ---------- 记录列表 ---------- */
const list = ref([])
const kw = ref('')
// 默认今天：wh01 出库单已 12.8 万张（近 30 天 5.2 万张），30 天区间后端要序列化几万单，
// 移动端直接 504 并把整站拖垮（2026-12-20）；后端也有 3000 单硬上限兜底
const filter = reactive({ from: todayStr(), to: todayStr() })
const capped = ref(false)
const selectedIds = ref([])
const detailId = ref(null)

const entries = computed(() => {
  const s = (kw.value || '').trim().toLowerCase()
  const groups = new Map()
  const out = []
  for (const o of list.value) {
    if (o.import_group) {
      if (!groups.has(o.import_group)) groups.set(o.import_group, [])
      groups.get(o.import_group).push(o)
    } else {
      out.push({
        key: `s${o.id}`, isGroup: false, rec: o, ids: [o.id], code: o.code, customer: o.customer,
        date: o.date, amount: finalOf(o), cogs: num(o.total_cogs), fee: num(o.total_fee),
        net: num(o.net_profit), products: 0, multiRule: o.multi_rule || '',
      })
    }
  }
  for (const [key, recs] of groups) {
    const ids = recs.map((r) => r.id)
    const customers = [...new Set(recs.map((r) => r.customer).filter(Boolean))]
    const dates = recs.map((r) => r.date).sort()
    const productSet = new Set()
    recs.forEach((r) => (r.lines || []).forEach((l) => { if (l.line_type === 'sale') productSet.add(l.product_id) }))
    out.push({
      key: `g${key}`, isGroup: true, records: recs, importGroup: key, ids,
      code: `批量 · ${recs.length}单`,
      customer: customers.join(' / ') || '—',
      date: dates[0] === dates[dates.length - 1] ? dates[0] : `${dates[0]} ~ ${dates[dates.length - 1]}`,
      amount: recs.reduce((s, r) => s + finalOf(r), 0),
      cogs: recs.reduce((s, r) => s + num(r.total_cogs), 0),
      fee: recs.reduce((s, r) => s + num(r.total_fee), 0),
      net: recs.reduce((s, r) => s + num(r.net_profit), 0),
      products: productSet.size,
      multiRule: '',
    })
  }
  const kws = splitSearchKeywords(s)
  const filtered = kws.length
    ? out.filter((e) => {
        const recs = e.isGroup ? e.records : [e.rec]
        const hay = e.isGroup
          ? [e.code, e.customer, e.date, ...recs.map((r) => `${r.code} ${r.customer || ''} ${(r.lines || []).map((l) => l.product_name).join(' ')}`)]
          : [e.code, e.customer || '', (e.rec.lines || []).map((l) => l.product_name).join(' ')]
        const cats = []
        for (const r of recs) {
          for (const l of r.lines || []) {
            for (const c of prodCatsOf(l, PRODUCTS.value)) if (!cats.includes(c)) cats.push(c)
          }
        }
        return searchHit(hay.join(' '), kws, cats)
      })
    : out
  return filtered.sort((a, b) => (b.ids[0] || 0) - (a.ids[0] || 0))
})

async function loadList() {
  try {
    const q = []
    if (filter.from) q.push(`date_from=${filter.from}`)
    if (filter.to) q.push(`date_to=${filter.to}`)
    list.value = await api('/api/outbounds' + (q.length ? '?' + q.join('&') : ''))
    // 后端对任何筛选都硬截断在 OUTBOUND_LIST_CAP=3000 单，触顶时提示一下
    capped.value = list.value.length >= 3000
    selectedIds.value = selectedIds.value.filter((id) => list.value.some((r) => r.id === id))
  } catch (e) { showToast(e.message || '加载失败') }
  refreshing.value = false
}
function switchList() { tab.value = 'list'; loadList() }
function quick(days) {
  if (days === null) { filter.from = ''; filter.to = '' }
  else {
    const d = new Date()
    d.setDate(d.getDate() - days)
    filter.from = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
    filter.to = todayStr()
  }
  loadList()
}
function toggleEntry(e) {
  const all = e.ids.every((id) => selectedIds.value.includes(id))
  if (all) selectedIds.value = selectedIds.value.filter((id) => !e.ids.includes(id))
  else selectedIds.value = [...new Set([...selectedIds.value, ...e.ids])]
}
function toggleDetail(e) { detailId.value = detailId.value === e.rec.id ? null : e.rec.id }
function openGroup(e) { router.push(`/ogroup/${encodeURIComponent(e.importGroup)}`) }

/* ---------- 销售退货（红冲）：退回的货按原单结转成本回补库存，收入/成本反向冲减 ---------- */
const returnShow = ref(false)
const rtInfo = ref({})
const rtLines = ref([])
const rtDate = ref(todayStr())
const rtRemark = ref('')
const rtSaving = ref(false)
const round2 = (v) => Math.round((+v || 0) * 100) / 100

async function openReturn(o) {
  groupEditShow.value = false
  try {
    const info = await api(`/api/outbounds/${o.id}/returnable`)
    const lines = info.lines || []
    if (!lines.length) { showToast('这张单没有可退货的销售行'); return }
    rtInfo.value = info
    rtLines.value = lines.map((l) => ({ ...l, _qty: '' }))
    rtDate.value = todayStr()
    rtRemark.value = ''
    returnShow.value = true
  } catch (e) { showToast('读取可退信息失败：' + e.message) }
}

function rtQty(l) {
  let q = num(l._qty)
  if (q < 0) q = 0
  if (q > l.remaining + 1e-9) q = l.remaining
  return q
}
function rtClamp(l) {
  const q = rtQty(l)
  if (num(l._qty) !== q) l._qty = q ? String(q) : ''
}
function rtLineAmount(l) {
  const q = rtQty(l)
  return l.quantity ? round2(num(l.amount) * q / l.quantity) : 0
}
function rtLineCogs(l) {
  const q = rtQty(l)
  return l.quantity ? round2(num(l.cogs) * q / l.quantity) : 0
}
const rtTotal = computed(() => {
  let amount = 0, cogs = 0
  rtLines.value.forEach((l) => { amount += rtLineAmount(l); cogs += rtLineCogs(l) })
  return { amount: round2(amount), cogs: round2(cogs) }
})

async function submitReturn() {
  if (!rtDate.value) { showToast('请选择退货日期'); return }
  const items = rtLines.value
    .filter((l) => rtQty(l) > 0)
    .map((l) => ({ line_id: l.line_id, quantity: rtQty(l) }))
  if (!items.length) { showToast('请填写要退货的数量'); return }
  rtSaving.value = true
  try {
    const r = await api(`/api/outbounds/${rtInfo.value.id}/return`, 'POST', {
      items, date: rtDate.value, remark: (rtRemark.value || '').trim(),
    })
    returnShow.value = false
    showToast(`已退货，生成红冲单 ${r.code}：收入 ${fmtMoney(r.total_amount)}，成本 ${fmtMoney(r.total_cogs)}（库存已按原成本回补）`)
    loadList()
  } catch (e) { showToast('退货失败：' + e.message) }
  rtSaving.value = false
}

/* ---------- 修改单据（只允许改 客户 / 日期 / 付款状态） ---------- */
const editShow = ref(false)
const editSaving = ref(false)
const groupEditShow = ref(false)
const groupEditRecs = ref([])
const editForm = reactive({
  id: null, code: '', total_amount: 0, adjust_amount: 0,
  customer: '', date: todayStr(), pay_status: 'paid', settle_cats: [],
})

function toggleEditSettle(k) {
  const i = editForm.settle_cats.indexOf(k)
  if (i >= 0) editForm.settle_cats.splice(i, 1)
  else editForm.settle_cats.push(k)
}

function openGroupEdit(e) {
  groupEditRecs.value = e.records || []
  groupEditShow.value = true
}

function openEdit(o) {
  groupEditShow.value = false
  Object.assign(editForm, {
    id: o.id,
    code: o.code,
    total_amount: num(o.total_amount),
    adjust_amount: num(o.adjust_amount),
    customer: o.customer || '',
    date: o.date || todayStr(),
    pay_status: o.pay_status === 'unpaid' ? 'unpaid' : 'paid',
    settle_cats: Array.isArray(o.settle_cats) ? [...o.settle_cats] : [],
  })
  editShow.value = true
}

async function saveEdit() {
  if (!editForm.date) { showToast('请选择出库日期'); return }
  editSaving.value = true
  try {
    await api(`/api/outbounds/${editForm.id}`, 'PUT', {
      customer: (editForm.customer || '').trim(),
      date: editForm.date,
      pay_status: editForm.pay_status,
      settle_cats: editForm.settle_cats,
    })
    editShow.value = false
    showToast('已保存，操作员记为当前登录账号')
    loadList()
  } catch (e) { showToast('保存失败：' + e.message) }
  editSaving.value = false
}

async function delEntry(e) {
  const msg = e.isGroup ? `确认删除该批次共 ${e.ids.length} 单？库存与成本会自动回退。` : `确认删除 ${e.code}？库存与成本会自动回退。`
  try { await showConfirmDialog({ title: '删除出库', message: msg }) } catch (err) { return }
  try {
    if (e.isGroup) await api('/api/outbounds/batch-delete', 'POST', { ids: e.ids })
    else await api(`/api/outbounds/${e.rec.id}`, 'DELETE')
    showToast('已删除')
    loadList()
  } catch (err) { showToast(err.message || '删除失败') }
}
async function batchDelete() {
  try { await showConfirmDialog({ title: '批量删除出库', message: `确认删除已选 ${selectedIds.value.length} 单？` }) } catch (e) { return }
  try {
    const r = await api('/api/outbounds/batch-delete', 'POST', { ids: selectedIds.value })
    showToast(`已删除 ${r.deleted} 单`)
    selectedIds.value = []
    loadList()
  } catch (e) { showToast(e.message || '删除失败') }
}

/* ---------- 批量导入 ---------- */
const BATCH_CFG = {
  outbound: {
    title: '批量出库',
    tpl: '/api/templates/outbounds',
    preview: '/api/import/outbounds/preview',
    confirm: '/api/import/outbounds/confirm',
    hint: '按模板填写后上传，先解析到列表供你检查（可勾选、改数量单价），确认后才真正出库。',
  },
  jushuitan: {
    title: '导入聚水潭出库单',
    tpl: '',
    preview: '/api/jushuitan/import/preview',
    confirm: '/api/jushuitan/import/confirm',
    hint: '上传聚水潭导出的「销售出库单_*.xlsx」，自动识别商品并按件数×每件规格结算。先解析预览（自动试算 AI 新增方案），确认后才出库。未关联商品可点「去新增商品」新建，或一键确认 AI 自动新增。「仓储方」为芳谊放单仓的订单，确认框里会逐单让你填刷单成本并核算利润。',
  },
  brush: {
    title: '刷单出库',
    tpl: '',
    preview: '/api/brush-out/preview',
    confirm: '/api/brush-out/confirm',
    hint: '放单仓刷单专用：上传聚水潭导出的「销售出库单_*.xlsx」，全部按刷单口径入账（不扣库存、不耗包材，成本 = 刷单成本 + 快递+包装固定费）。仓储方是芳谊放单仓的直接按刷单流程走；若是别的仓且这些单已被自动出库当正常单出了库，确认时会先回冲原单（删单回滚库存，并在「盘点记录」里留回冲明细），再建刷单单——收入只保留刷单这一份。',
  },
}
const batchKind = ref(batchState.kind)
const batchShow = ref(false)
const batchFile = ref(null)                 // 隐藏的 file input
const batchFileObj = ref(batchState.fileObj) // 最近一次选择的文件，供「重新解析」
const batchFileName = ref(batchState.fileName)
const batchParsing = ref(false)
const batchSaving = ref(false)
const batchOrders = ref(batchState.orders)
const batchFailed = ref(batchState.failed)
const batchUnmapped = ref(batchState.unmapped)
const batchSkip = ref(batchState.skip)
const aiPlan = ref(batchState.aiPlan)
const aiPreviewing = ref(false)
const aiApplying = ref(false)
// 放单仓名单（后端下发，见 backend/app/brush.py）：这些「仓储方」的订单要逐单填刷单成本
const brushWh = ref([])
const brushHit = ref([])      // 本次解析命中的放单仓（有它就不自动跑 AI 归并）
const batchBrushCost = ref('') // 一键批量①：每单同一个刷单成本
const batchBrushTotal = ref('') // 一键批量②：本次刷单总成本
const brushSplitMode = ref('revenue') // 总成本分摊方式：revenue 按结算收入占比 / avg 平均
// 刷单出库：需要先回冲的已入账出库单（仓储方推错仓时才会有）
const batchRevert = ref([])

const batchCfg = computed(() => BATCH_CFG[batchKind.value])
// 聚水潭 / 刷单出库共用同一套解析预览（订单结构一致，只是入账口径不同）
const jstLike = computed(() => batchKind.value === 'jushuitan' || batchKind.value === 'brush')
const batchAllOn = computed(() => batchOrders.value.length > 0 && batchOrders.value.every((o) => o._on))
const batchSkipText = computed(() =>
  Object.entries(batchSkip.value).filter(([, v]) => v > 0).map(([k, v]) => `${k} ${v}单`).join('、')
)
const aiNewProducts = computed(() => ((aiPlan.value && aiPlan.value.products) || []).filter((x) => x.is_new))

// 汇总相同商品名（同单位）：订单数 / 总数量 / 均价 / 每单金额 / 总金额
const aggProducts = computed(() => {
  const map = new Map()
  batchOrders.value.forEach((o) => {
    (o.lines || []).forEach((l) => {
      const key = `${l.product_name || ''}\u0000${l.unit || ''}`
      let g = map.get(key)
      if (!g) { g = { name: l.product_name, unit: l.unit, deduct: '', docs: new Set(), qty: 0, amount: 0 }; map.set(key, g) }
      g.docs.add(o.doc_no || '')
      g.qty += num(l.quantity)
      g.amount += num(l.amount)
      if (!g.deduct && l.deduct) g.deduct = l.deduct
    })
  })
  return [...map.values()].map((g) => {
    const n = g.docs.size
    return {
      name: g.name, unit: g.unit, deduct: g.deduct, orders: n, qty: g.qty, amount: g.amount,
      price: g.qty ? g.amount / g.qty : 0, perOrder: n ? g.amount / n : 0,
    }
  }).sort((a, b) => b.amount - a.amount)
})
const aggTotalAmount = computed(() => aggProducts.value.reduce((s, x) => s + x.amount, 0))

/* ---------- 芳谊放单仓：逐单刷单结算（结算价 = 结算收入 − 快递+包装固定费；利润 = 结算价 − 刷单成本） ---------- */
const brushOrders = computed(() => batchOrders.value.filter((o) => o.warehouse && brushWh.value.includes(o.warehouse)))
function brushIncome(o) { return (o.lines || []).reduce((s, l) => s + num(l.amount), 0) }
function brushGoods(o) {
  return (o.lines || []).map((l) => `${l.product_name || ''} × ${fmtNum(l.quantity)}${l.unit || ''}`).join(' ／ ')
}
function brushProfit(o) { return brushIncome(o) - num(o.brush_fee) - num(o.brush_cost) }
const brushTotalProfit = computed(() => brushOrders.value.reduce((s, o) => s + brushProfit(o), 0))
const brushFilled = computed(() => brushOrders.value.filter((o) => num(o.brush_cost) > 0).length)
/* 一键批量：同一个刷单成本填到各单（onlyBlank=true 只补还没填的），单子多时先统一填再挑个别改 */
function brushApply(onlyBlank) {
  if (String(batchBrushCost.value).trim() === '') { showToast('请先填一个刷单成本，如 1475'); return }
  const v = num(batchBrushCost.value)
  let n = 0
  brushOrders.value.forEach((o) => {
    if (onlyBlank && num(o.brush_cost) > 0) return
    o.brush_cost = String(v)
    n++
  })
  showToast(n ? `已把刷单成本 ${fmtMoney(v)} 填到 ${n} 单` : '没有需要填的单（都已填过）')
}
/* 只填「本次刷单总成本」，按结算收入占比（推荐）或平均分摊到各单，不用逐单输；
   尾差落在最大的一单上，保证各单之和 == 你填的总额 */
function brushDistribute() {
  if (String(batchBrushTotal.value).trim() === '') { showToast('请先填本次刷单总成本，如 3000'); return }
  const total = num(batchBrushTotal.value)
  const list = brushOrders.value
  if (!list.length) return
  const w = list.map((o) => (brushSplitMode.value === 'avg' ? 1 : brushIncome(o)))
  if (brushSplitMode.value !== 'avg' && !w.some((x) => x > 0)) { showToast('这些单没有结算收入，请改用「平均分摊」'); return }
  const sum = w.reduce((s, x) => s + x, 0) || 1
  const vals = w.map((x) => Math.round(total * (x / sum) * 100) / 100)
  const diff = Math.round((total - vals.reduce((s, x) => s + x, 0)) * 100) / 100
  if (diff) {
    let k = 0
    vals.forEach((v, i) => { if (v > vals[k]) k = i })
    vals[k] = Math.round((vals[k] + diff) * 100) / 100
  }
  list.forEach((o, i) => { o.brush_cost = String(vals[i]) })
  showToast(`已按${brushSplitMode.value === 'avg' ? '平均' : '结算收入占比'}把总额 ${fmtMoney(total)} 分摊到 ${list.length} 单`)
}
function brushClearCost() {
  let n = 0
  brushOrders.value.forEach((o) => { if (num(o.brush_cost) > 0) { o.brush_cost = ''; n++ } })
  showToast(n ? `已清空 ${n} 单的刷单成本` : '本来就没填')
}

// 把当前解析状态写回模块级单例，供离开页面（去新增商品）后返回时恢复
function syncBatch() {
  batchState.kind = batchKind.value
  batchState.orders = batchOrders.value
  batchState.failed = batchFailed.value
  batchState.unmapped = batchUnmapped.value
  batchState.skip = batchSkip.value
  batchState.aiPlan = aiPlan.value
  batchState.fileObj = batchFileObj.value
  batchState.fileName = batchFileName.value
}

async function openBatch(kind) {
  if (batchState.kind !== kind) resetBatch(kind) // 切换导入类型时清空上次结果
  batchKind.value = kind
  batchShow.value = true
  await ensureProducts()
}
function resetBatch(kind) {
  batchKind.value = kind
  batchFileObj.value = null
  batchFileName.value = ''
  batchOrders.value = []
  batchFailed.value = []
  batchUnmapped.value = []
  batchSkip.value = {}
  aiPlan.value = null
  brushWh.value = []
  brushHit.value = []
  batchRevert.value = []
  batchBrushCost.value = ''
  batchBrushTotal.value = ''
  batchState.aiSig = ''
  syncBatch()
}
function downloadTpl() { downloadFile(batchCfg.value.tpl, `${batchKind.value}_template.xlsx`).catch((e) => showToast(e.message)) }

async function parseBatch(e) {
  const f = e.target.files && e.target.files[0]
  e.target.value = ''
  if (!f) return
  batchFileObj.value = f
  batchFileName.value = f.name
  await runParse(f)
}
async function reparse() {
  if (!batchFileObj.value) { showToast('请先选择 Excel 文件'); return }
  await runParse(batchFileObj.value)
}
async function runParse(f) {
  batchParsing.value = true
  batchOrders.value = []
  batchFailed.value = []
  batchUnmapped.value = []
  batchSkip.value = {}
  aiPlan.value = null
  try {
    const r = await upload(batchCfg.value.preview, f)
    brushWh.value = r.brush_warehouse_names || []
    brushHit.value = r.brush_warehouses || []
    batchRevert.value = r.revert || []
    // 放单仓订单：带出「快递+包装固定费」的自动值（可改）与「刷单成本」输入位
    batchOrders.value = (r.orders || []).map((o) => ({
      ...o, _on: true,
      brush_fee: o.brush_fee_auto != null ? String(o.brush_fee_auto) : '0',
      brush_cost: '',
    }))
    batchFailed.value = r.failed || []
    batchUnmapped.value = r.unmapped_codes || []
    batchSkip.value = r.skip || {}
    syncBatch()
    if (!batchOrders.value.length) showToast('未解析出可出库的单据')
    // 聚水潭：解析后自动试算 AI 新增方案（不落库），把方案交给用户确认；同一批未关联只自动试算一次。
    // 放单仓单据（仓储方=芳谊放单仓）不自动跑：平台商品名多是放单仓占位名，自动新增会建出垃圾商品。
    if (batchKind.value === 'jushuitan' && batchUnmapped.value.length && !brushHit.value.length) {
      const sig = batchUnmapped.value.slice().sort().join('\u0001')
      if (sig !== batchState.aiSig) { batchState.aiSig = sig; aiAutoPreview() }
    }
  } catch (err) { showToast('解析失败：' + err.message) }
  batchParsing.value = false
}

function toggleBatchAll() {
  const v = !batchAllOn.value
  batchOrders.value.forEach((o) => { o._on = v })
}

/* 未关联商品 → 新页面打开「新增商品」并按该名称预填 */
function goNewProduct(code) {
  batchShow.value = false
  router.push({ path: '/products', query: { new: code } })
}

/* 只试算不落库：AI 归并库存大类，把方案展示给用户确认 */
async function aiAutoPreview() {
  const codes = batchUnmapped.value.filter(Boolean)
  if (!codes.length) { showToast('没有可关联的商品名'); return }
  aiPreviewing.value = true
  try {
    const r = await api('/api/mappings/ai-suggest', 'POST', { source: 'jushuitan', codes, apply: false })
    aiPlan.value = r
  } catch (e) {
    aiPlan.value = null
    showToast('AI 自动解析失败：' + e.message)
  }
  syncBatch()
  aiPreviewing.value = false
}

/* 用户确认后：真正新增库存大类 + 建立编码关联，然后重新解析出库单 */
async function aiApplyPlan() {
  const codes = batchUnmapped.value.filter(Boolean)
  if (!codes.length) { showToast('没有可关联的商品名'); return }
  aiApplying.value = true
  try {
    const r = await api('/api/mappings/ai-suggest', 'POST', { source: 'jushuitan', codes, apply: true })
    showToast(r.message || 'AI 关联完成')
    aiPlan.value = null
    batchState.aiSig = '' // 允许重新解析后按新的未关联集合再自动试算
    if (batchFileObj.value) await runParse(batchFileObj.value)
  } catch (e) { showToast('AI 关联失败：' + e.message) }
  aiApplying.value = false
}

async function confirmBatch() {
  const orders = batchOrders.value
    .filter((o) => o._on)
    .map((o) => {
      const lines = (o.lines || [])
        .filter((l) => l.product_id && num(l.quantity) > 0)
        .map((l) => ({ product_id: l.product_id, unit: l.unit, quantity: num(l.quantity), price: num(l.price), gross_sales: num(l.gross_sales) }))
      return {
        doc_no: o.doc_no, date: o.date, customer: o.customer, operator: o.operator, remark: o.remark,
        pack_fee: num(o.pack_fee), lines,
        pack_rule_id: o.pack_rule_id || null,
        pack_rule_name: o.pack_rule_name || '',
        pack_lines: o.pack_lines || [],
        // 放单仓：仓储方 + 我刷这单的成本 + 本单结算用的「快递+包装固定费」
        warehouse: o.warehouse || '',
        brush_cost: num(o.brush_cost),
        brush_fee: num(o.brush_fee),
      }
    })
    .filter((o) => o.lines.length)
  if (!orders.length) { showToast('没有勾选可出库的单据'); return }
  batchSaving.value = true
  try {
    const r = await api(batchCfg.value.confirm, 'POST', { orders })
    let msg = `已创建 ${r.created} 个出库单`
    if (r.failed_count) msg += `，失败 ${r.failed_count}`
    if (r.revert_note) msg += `；${r.revert_note}（盘点记录已留回冲明细）`
    showToast(msg)
    batchShow.value = false
    resetBatch(batchKind.value) // 清空并同步模块级状态，避免下次进入还看到旧结果
    const dates = orders.map((o) => o.date).filter(Boolean).sort()
    if (dates.length) { filter.from = dates[0]; filter.to = dates[dates.length - 1] }
    tab.value = 'list'
    loadList()
  } catch (e) { showToast('确认出库失败：' + e.message) }
  batchSaving.value = false
}

onMounted(async () => {
  ensureProducts()
  loadExpressCarriers()   // 快递费行要能选公司
  form.operator = await ensureUserName()   // 操作员固定为当前登录账号
  loadList()
})
onActivated(() => { if (tab.value === 'list') loadList() })
</script>

<style scoped>
.io-row { padding: 10px 0; border-bottom: 1px solid #f5f5f5; }
.io-row:last-child { border-bottom: none; }
.io-name { font-weight: 600; font-size: 14px; }
.io-name .placeholder { color: #1989fa; font-weight: 500; }
.io-hint { color: #1989fa; font-size: 12px; }
.io-amount { min-width: 76px; text-align: right; font-weight: 600; font-variant-numeric: tabular-nums; font-size: 13px; }
.pack-line { padding: 8px 0; border-bottom: 1px dashed #f0f0f0; }
.batch-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; background: #fff7e6; border-radius: 8px; padding: 8px 10px; margin-top: 8px; }
.alert { border-radius: 8px; padding: 8px 10px; font-size: 12px; margin-top: 8px; }
.alert.warn { background: #fffbe8; color: #ed6a0c; }
.alert.err { background: #fff1f0; color: #ee0a24; }
.alert.ok { background: #f0f9eb; color: #07c160; }
.unmapped-list { margin-top: 6px; }
.unmapped-item { display: flex; align-items: center; gap: 8px; padding: 4px 0; }
.unmapped-item .ellipsis { font-size: 12px; }
.ai-plan { background: var(--m-bg-soft); border-radius: 8px; padding: 10px; margin-top: 8px; font-size: 12px; }
.agg-row { padding: 8px 0; border-bottom: 1px solid #f5f5f5; }
.agg-row:last-child { border-bottom: none; }
.agg-row .bold { font-size: 13.5px; }
.agg-row .muted { font-size: 12px; }
/* 芳谊放单仓逐单刷单结算 */
.brush-box { background: #f0f7ff; border-radius: 8px; padding: 10px; margin-top: 8px; }
.brush-batch { display: flex; align-items: center; gap: 6px; margin: 6px 0 2px; }
.brush-batch :deep(.van-field) { padding: 4px 8px; background: var(--m-card); border-radius: 6px; }
.brush-batch :deep(.van-button) { flex: none; }
.brush-mode { padding: 5px 4px; font-size: 12px; border: none; border-radius: 6px; background: var(--m-card); color: var(--m-text); }
.brush-row { padding: 8px 0; border-bottom: 1px solid #e8eef7; }
.brush-row:last-of-type { border-bottom: none; }
.brush-row .muted { font-size: 12px; }
.brush-row :deep(.van-field) { padding: 2px 6px; background: var(--m-card); border-radius: 6px; }
.brush-row :deep(.van-field__label) { font-size: 11px; color: var(--m-muted); }
.detail-box { background: var(--m-bg-soft); border-radius: 8px; padding: 8px 10px; margin-top: 8px; }
.detail-line { padding: 5px 0; border-bottom: 1px solid #ececec; font-size: 13px; }
.detail-line:last-child { border-bottom: none; }
.batch-line { display: flex; align-items: center; gap: 6px; padding: 6px 0 0 22px; }
.pick {
  font-size: 13px; padding: 3px 6px; border: 1px solid #dcdee0;
  border-radius: 6px; background: var(--m-card); color: var(--m-text); max-width: 46%;
}
</style>
