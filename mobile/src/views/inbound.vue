<template>
  <div>
    <div class="seg">
      <div class="seg-item" :class="{ active: tab === 'new' }" @click="tab = 'new'">新增入库单</div>
      <div class="seg-item" :class="{ active: tab === 'list' }" @click="switchList">入库记录</div>
    </div>

    <!-- ============ 新增入库单 ============ -->
    <template v-if="tab === 'new'">
      <div class="card">
        <div class="card-title">
          <span class="grow">新增入库单 <HelpTip title="入库说明" text="按采购单位录入，系统自动折算到基础单位并重算先进先出成本。" /></span>
          <van-button size="mini" plain type="primary" icon="down" @click="batchShow = true">批量入库</van-button>
        </div>
        <van-cell-group inset>
          <van-field v-model="form.date" label="日期" type="date" />
          <van-field v-model="form.supplier" label="供应商" placeholder="可留空" />
          <OperatorField v-model="form.operator" />
          <PayStatusField
            v-model="form.pay_status"
            allow-partial
            hint="待付款：先进「待付款账单」，点「已支付」后才计入财务报表；部分付款：已付部分计入报表，未付余额留在待付款账单"
          />
          <van-cell title="同步记入管理账">
            <template #right-icon><van-switch v-model="form.sync_to_ledger" size="20" /></template>
          </van-cell>
          <AttachmentField v-model="form.remark" />
        </van-cell-group>

        <div class="divider"></div>
        <div class="row" style="justify-content:space-between;">
          <span class="bold">入库明细（{{ rows.length }} 行）</span>
          <span class="muted">
            {{ form.pay_status === 'partial' ? `应付 ${fmtMoney(totalDue)} · 已付 ${fmtMoney(totalPaid)} · 未付 ${fmtMoney(totalUnpaid)}` : `合计 ${fmtMoney(totalAmount)}${totalAdjust ? ` · 实付 ${fmtMoney(totalDue)}` : ''}` }}
          </span>
        </div>

        <div v-for="(r, i) in rows" :key="i" class="io-row">
          <div class="row" style="justify-content:space-between;">
            <span class="grow io-name" @click="openPicker(i)">
              <template v-if="r.product_id">{{ r.name }}</template>
              <template v-else><span class="placeholder">＋ 点击选择商品</span></template>
            </span>
            <van-icon v-if="rows.length > 1" name="delete-o" color="#ee0a24" @click="rows.splice(i, 1)" />
          </div>
          <div v-if="r.product_id" class="muted io-hint" @click="openUnit(i)">
            进货单位：{{ r.unit }}（点此切换） · 折算 {{ conversionText(r) }}
          </div>
          <div class="row mt8">
            <van-field v-model="r.qty" type="number" label="数量" @update:model-value="calcRow(r)" />
            <van-field v-model="r.price" type="number" label="单价" @update:model-value="calcRow(r)" />
            <div class="io-amount">{{ fmtMoney(rowAmount(r)) }}</div>
          </div>
          <div v-if="r.product_id" class="row mt8" style="gap:6px;">
            <van-field v-model="r.adjust" type="number" label="调整" placeholder="0.00" @update:model-value="calcRow(r)" />
            <van-field v-model="r.fee" type="number" label="手续费" placeholder="0" />
          </div>
          <div v-if="r.product_id" class="row mt8" style="gap:6px;">
            <van-field v-model="r.freight" type="number" label="运费" placeholder="0" />
            <van-field v-model="r.handling" type="number" label="装卸" placeholder="0" />
          </div>
          <div v-if="r.product_id && num(r.qty) === 0 && (num(r.freight) > 0 || num(r.handling) > 0 || num(r.fee) > 0)" class="row mt8">
            <van-button size="mini" plain type="primary" @click="openFeeTargetPick(i)">
              {{ r.fee_for_id ? `并入 ${r._fee_for_code || ('单#' + r.fee_for_id)}` : '纯运费单：选择并入批次（留空=待摊）' }}
            </van-button>
            <van-icon v-if="r.fee_for_id" name="cross" @click="r.fee_for_id = null; r._fee_for_code = ''" />
          </div>
          <div v-if="form.pay_status === 'partial' && r.product_id" class="row mt8 partial-row">
            <van-field v-model="r.paid" type="number" label="已付" placeholder="0.00" />
            <span class="grow"></span>
            <span class="muted" style="font-size:12px;text-align:right;">
              应付 {{ fmtMoney(rowDue(r)) }}<br />
              未付 {{ fmtMoney(Math.max(0, rowDue(r) - num(r.paid))) }} 进待付款账单
            </span>
          </div>
          <div v-if="r.product_id" class="muted io-note">{{ adjustHint(r) }}</div>
        </div>

        <div class="row" style="gap:8px;margin-top:10px;">
          <van-button size="small" plain type="primary" icon="plus" @click="addRow">加一行</van-button>
          <van-button size="small" plain @click="clearRows">清空</van-button>
        </div>
      </div>

      <div class="card" style="padding:12px;">
        <van-button block round type="success" :loading="saving" @click="submit">确认入库</van-button>
      </div>
    </template>

    <!-- ============ 入库记录 ============ -->
    <template v-else>
      <div class="card">
        <div class="row wrap" style="gap:6px;">
          <van-field v-model="filter.from" type="date" class="m-date" />
          <van-field v-model="filter.to" type="date" class="m-date" />
          <van-button size="small" type="primary" @click="loadList">筛选</van-button>
        </div>
        <div class="chip-row mt8">
          <button type="button" class="chip-btn" @click="quick(0)">今天</button>
          <button type="button" class="chip-btn" @click="quick(7)">近7天</button>
          <button type="button" class="chip-btn" @click="quick(null)">全部</button>
        </div>
        <van-field v-model="kw" placeholder="搜索单号 / 商品 / 供应商 / #分类…" class="m-input mt8" />
        <div class="row mt8" style="justify-content:flex-end;">
          <van-button size="mini" plain type="danger" @click="openCrossReturn">跨批采购退货</van-button>
        </div>

        <!-- 筛选实时汇总：笔数 / 数量（按单位分组）/ 应付 / 已付 / 未付 / 货款与附加费用 -->
        <div v-if="filteredList.length" class="io-sum">
          <div class="row">
            <span class="grow">
              {{ kw.trim() || filter.from || filter.to ? '筛选结果' : '当前列表' }}
              <b>{{ listSum.n }}</b> 笔{{ listSum.n === list.length ? '' : ` / 共 ${list.length} 笔` }}
            </span>
            <span>应付 <b>{{ fmtMoney(listSum.due) }}</b></span>
          </div>
          <div class="muted" style="margin-top:2px;">数量合计 {{ listSum.qtyText }}</div>
          <div class="muted">
            已付 <b style="color:#107c10;">{{ fmtMoney(listSum.paid) }}</b>
            ／ 未付 <b style="color:#d13438;">{{ fmtMoney(listSum.unpaid) }}</b>
            <template v-if="listSum.pend">（待结算 {{ listSum.pend }} 笔）</template>
          </div>
          <div class="muted">
            货款 {{ fmtMoney(listSum.goods) }}<template v-if="listSum.extras"> · {{ listSum.extras }}</template>
          </div>
        </div>

        <div v-if="selected.length" class="batch-bar">
          <span class="muted">已选 {{ selected.length }} 条 · 合计 {{ fmtMoney(selectedAmount) }}</span>
          <van-button size="mini" type="danger" @click="batchDelete">批量删除</van-button>
          <van-button size="mini" plain @click="selected = []">取消</van-button>
        </div>
        <div class="row" style="justify-content:space-between;margin-top:8px;">
          <span class="muted">共 {{ list.length }} 条</span>
          <van-button size="mini" plain @click="toggleAll">{{ allSelected ? '取消全选' : '全选' }}</van-button>
        </div>

        <van-pull-refresh v-model="refreshing" @refresh="loadList">
          <div v-if="!filteredList.length" class="empty">暂无入库记录</div>
          <div v-for="r in filteredList" :key="r.id" class="list-item">
            <div class="row">
              <van-checkbox
                :model-value="selected.includes(r.id)"
                style="margin-right:8px;"
                @click="toggleSel(r.id)"
              />
              <span class="grow item-title">{{ r.product_name }}</span>
              <van-tag v-if="r.is_return" type="danger" plain style="margin-right:4px;">退货</van-tag>
              <van-tag v-if="r.fee_pending" type="warning" plain style="margin-right:4px;">待摊运费</van-tag>
              <van-tag v-else-if="r.fee_for_code" type="success" plain style="margin-right:4px;">并入{{ r.fee_for_code }}</van-tag>
              <van-tag v-else-if="r.fee_skipped" plain style="margin-right:4px;">已跳过重复费</van-tag>
              <van-tag v-if="r.pay_status === 'partial'" type="warning" plain style="margin-right:6px;">部分付款</van-tag>
              <van-tag v-else-if="r.pay_status === 'unpaid'" type="warning" plain style="margin-right:6px;">待付款</van-tag>
              <span class="bold">{{ fmtMoney(finalOf(r)) }}</span>
            </div>
            <div class="item-meta">
              {{ r.code }} · {{ fmtNum(r.quantity) }}{{ r.unit }} × {{ fmtMoney(r.unit_price) }} · {{ r.date }}
              <template v-if="num(r.returned_qty) > 0"> · 已退 {{ fmtNum(r.returned_qty) }}</template>
              <template v-if="r.return_of_code"> · 原单 {{ r.return_of_code }}</template>
            </div>
            <div v-if="num(r.adjust_amount)" class="item-meta" style="color:#ed6a0c;">
              调整 {{ num(r.adjust_amount) > 0 ? '+' : '−' }}{{ fmtMoney(Math.abs(num(r.adjust_amount))) }} · 商品金额 {{ fmtMoney(r.total_amount) }}
            </div>
            <div v-if="r.pay_status === 'partial'" class="item-meta" style="color:#b45309;">
              已付 {{ fmtMoney(r.paid_amount) }} · 未付 {{ fmtMoney(r.unpaid_amount) }}（应付 {{ fmtMoney(r.due_amount) }}，余额在待付款账单）
            </div>
            <div v-if="num(r.compensation)" class="item-meta" style="color:#07c160;">
              供应商补偿 -{{ fmtMoney(r.compensation) }}（已记其他收支，冲减期间费用）
            </div>
            <div class="item-meta">
              {{ r.supplier || '无供应商' }}{{ r.operator ? ' · ' + r.operator : '' }}
              <span style="float:right;">
                <van-button v-if="!r.is_return" size="mini" plain type="danger" @click="openReturn(r)">退货</van-button>
                <van-button size="mini" plain type="primary" @click="openEdit(r)">改</van-button>
                <van-button size="mini" plain type="danger" @click="del(r)">删除</van-button>
              </span>
            </div>
            <RemarkView v-if="r.remark" :remark="r.remark" />
          </div>
        </van-pull-refresh>
      </div>
    </template>

    <!-- 单位选择 -->
    <van-action-sheet v-model:show="unitShow" :actions="unitActions" cancel-text="取消" @select="onUnitSelect" />

    <ProductPicker
      v-model:show="pickerShow"
      title="选择入库商品"
      :products="pickableProducts"
      :type-tabs="false"
      @pick="onPick"
    />

    <!-- 修改入库单（只允许改 供应商 / 日期 / 付款状态） -->
    <van-popup v-model:show="editShow" position="bottom" round>
      <div class="sheet-body">
        <div class="sheet-title">修改入库单</div>
        <div class="muted" style="margin-bottom:10px;">
          {{ editForm.code }} · {{ editForm.product_name }} · 商品金额 {{ fmtMoney(editForm.total_amount) }}
          <template v-if="num(editForm.adjust_amount)">
            （调整 {{ num(editForm.adjust_amount) > 0 ? '+' : '−' }}{{ fmtMoney(Math.abs(num(editForm.adjust_amount))) }}，实付 {{ fmtMoney(editForm.total_amount + num(editForm.adjust_amount)) }}）
          </template>
        </div>
        <van-cell-group inset>
          <van-field
            v-model="editForm.quantity"
            type="number"
            :label="`数量（${editForm.unit || '单位'}）`"
            @update:model-value="onEditChanged"
          />
          <van-field
            v-model="editForm.unit_price"
            type="number"
            :label="`单价（元/${editForm.unit || '单位'}）`"
            @update:model-value="onEditChanged"
          />
        </van-cell-group>

        <!-- 影响范围：未被出库用到 → 可快速更改；已用到 → 列出受影响订单 -->
        <div v-if="editImpactLoading" class="io-note" style="padding:6px 16px;">正在核算影响范围…</div>
        <div v-else-if="editImpactError" class="alert err" style="margin:6px 16px;">{{ editImpactError }}</div>
        <div
          v-else-if="editImpact"
          class="impact"
          :class="editImpact.affected_count ? 'warn' : 'ok'"
        >
          <div class="bold">
            <template v-if="editImpact.affected_count">会影响 {{ editImpact.affected_count }} 张出库单，保存后按 FIFO 重算成本与毛利</template>
            <template v-else-if="editImpact.used">这批货已有出库用到，但按当前改动订单成本没有变化</template>
            <template v-else>可快速更改：这批货还没有被出库/包装消耗用到</template>
          </div>
          <div class="muted" style="margin-top:3px;">
            本单金额 {{ fmtMoney(editImpact.old_total_amount) }} → <b>{{ fmtMoney(editImpact.new_total_amount) }}</b>；
            库存 {{ fmtNum(num(editImpact.stock_before) / editImpactFactor) }}{{ editImpactUnit }} →
            <b>{{ fmtNum(num(editImpact.stock_after) / editImpactFactor) }}{{ editImpactUnit }}</b>；
            均价 {{ fmtMoney(num(editImpact.avg_cost_before) * editImpactFactor) }} →
            {{ fmtMoney(num(editImpact.avg_cost_after) * editImpactFactor) }}/{{ editImpactUnit }}
          </div>
          <div v-if="editImpact.affected_outbounds && editImpact.affected_outbounds.length" class="muted" style="margin-top:3px;">
            <div v-for="o in editImpact.affected_outbounds.slice(0, 5)" :key="o.id">
              {{ o.code }} · {{ o.date }}{{ o.customer ? ' · ' + o.customer : '' }}：
              成本 {{ fmtMoney(o.cogs_before) }} → {{ fmtMoney(o.cogs_after) }}
              （{{ num(o.delta) >= 0 ? '+' : '−' }}{{ fmtMoney(Math.abs(num(o.delta))) }}）
            </div>
            <div v-if="editImpact.affected_count > 5">…等共 {{ editImpact.affected_count }} 张</div>
          </div>
          <div v-if="editImpact.warnings && editImpact.warnings.length" style="margin-top:3px;color:#d13438;">
            ⚠ {{ editImpact.warnings.join('；') }}
          </div>
        </div>

        <van-cell-group inset>
          <van-field v-model="editForm.supplier" label="供应商" placeholder="可留空" />
          <van-field v-model="editForm.date" label="日期" type="date" @update:model-value="onEditChanged" />
          <PayStatusField
            v-model="editForm.pay_status"
            allow-partial
            hint="待付款：先进「待付款账单」，点「已支付」后才计入财务报表；部分付款：已付部分计入报表，未付余额留在待付款账单"
          />
          <van-field
            v-if="editForm.pay_status === 'partial'"
            v-model="editForm.paid_amount"
            type="number"
            label="已付金额"
            placeholder="0.00"
          >
            <template #button><span class="muted">元</span></template>
          </van-field>
          <div v-if="editForm.pay_status === 'partial'" class="muted io-note" style="padding:0 16px 8px;">
            应付 {{ fmtMoney(editDue) }} · 已付 {{ fmtMoney(editPaid) }} · 未付 {{ fmtMoney(editUnpaid) }}（余额进待付款账单）
          </div>
          <van-field v-model="editForm.compensation" type="number" label="供应商补偿" placeholder="0.00">
            <template #button><span class="muted">元</span></template>
          </van-field>
          <van-field v-model="editForm.freight" type="number" label="运费" placeholder="0.00" @update:model-value="onEditChanged" />
          <van-field v-model="editForm.handling" type="number" label="装卸费" placeholder="0.00" @update:model-value="onEditChanged" />
          <van-field v-model="editForm.fee" type="number" label="转账手续费" placeholder="0.00" />
          <div class="muted io-note" style="padding:0 16px 8px;">
            选填：供应商退的钱 / 赔偿。保存后自动记一笔负数的「其他收支 → 供应商补偿」冲减期间费用；填 0 或清空即取消。不改货款与批次成本。
          </div>
        </van-cell-group>
        <div class="muted io-note" style="margin:8px 4px;">
          保存后操作员记为当前登录账号。数量 / 单价可直接修改（保存前会先核算影响范围，已有出库用到这批货时列出受影响订单并重算成本）；商品如需更换请删除后重新入库。
        </div>
        <div class="row" style="gap:8px;">
          <van-button block plain @click="editShow = false">取消</van-button>
          <van-button block type="success" :loading="editSaving" @click="saveEdit">保存</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 采购退货（退给供应商）：生成负数入库单，库存按 FIFO 出库 -->
    <van-popup v-model:show="rtShow" position="bottom" round :style="{ maxHeight: '86%' }">
      <div class="sheet-body">
        <div class="sheet-title">采购退货 · 退给供应商</div>
        <div class="muted" style="margin-bottom:8px;line-height:1.5;">
          原单 {{ rtInfo.code }} · {{ rtInfo.product_name }} · 供应商 {{ rtInfo.supplier || '—' }} · {{ rtInfo.date }}<br />
          退回的货按 FIFO 出库（不影响其它成本口径）；退款金额 = 退货数量 × 退货单价，并直接冲减这张入库单的应付。
        </div>
        <div v-if="(rtInfo.returns || []).length" class="muted" style="margin-bottom:8px;">
          已生成退货单：{{ (rtInfo.returns || []).map((x) => `${x.code}（${x.date}，${fmtNum(Math.abs(num(x.quantity)))}${rtInfo.unit || ''}，${fmtMoney(x.total_amount)}）`).join('、') }}
        </div>

        <van-cell-group inset>
          <van-field
            v-model="rtForm.quantity"
            type="number"
            :label="`退货数量（${rtInfo.unit || ''}）`"
            @update:model-value="rtOnQty"
            @blur="rtClampQty"
          />
          <div class="muted io-note" style="padding:0 16px 8px;">
            还能退 {{ fmtNum(rtInfo.remaining) }}{{ rtInfo.unit || '' }}（原入库 {{ fmtNum(rtInfo.quantity) }}，已退 {{ fmtNum(rtInfo.returned) }}）
          </div>
          <van-field
            v-model="rtForm.unit_price"
            type="number"
            :label="`退货单价（元/${rtInfo.unit || ''}）`"
            @update:model-value="rtOnPrice"
          />
          <div class="muted io-note" style="padding:0 16px 8px;">默认原进价；次货按约定折价退时改这里</div>
          <van-field
            v-model="rtForm.total"
            type="number"
            label="退货总金额"
            placeholder="自动计算，可手改反算"
            @update:model-value="rtOnTotal"
          />
          <van-field v-model="rtForm.date" label="退货日期" type="date" />
          <van-cell title="同步记入管理账">
            <template #right-icon><van-switch v-model="rtForm.sync_to_ledger" size="20" /></template>
          </van-cell>
          <div v-if="rtInfo.pay_status === 'unpaid'" class="muted io-note" style="padding:0 16px 8px;color:var(--m-amber);">
            原单待付款/赊账，默认不勾：直接冲减待付款余额，避免重复记退款收入。
          </div>
          <van-field v-model="rtForm.remark" label="备注" placeholder="如：次货 / 破损 / 规格不符" />
        </van-cell-group>

        <div class="alert ok" style="margin-top:10px;">{{ rtHint }}</div>

        <div class="row" style="gap:8px;margin-top:12px;">
          <van-button block plain @click="rtShow = false">取消</van-button>
          <van-button block type="success" :loading="rtSaving" @click="rtSubmit">确认退货</van-button>
        </div>
      </div>
    </van-popup>

    <!-- 批量入库 -->
    <van-popup v-model:show="batchShow" position="bottom" round :style="{ height: '88%' }">
      <div class="sheet-body">
        <div class="sheet-title">批量入库</div>
        <div class="muted" style="margin-bottom:10px;">
          按模板填写后上传，先解析预览（可勾选、改数量单价），确认后才真正入库。若商品类别配置了扣点，单价将按 原价×(1-扣点%) 自动折算。
        </div>
        <div class="row" style="gap:8px;margin-bottom:10px;">
          <van-button size="small" plain type="primary" icon="down" @click="downloadTpl('inbounds')">下载模板</van-button>
          <van-button size="small" plain icon="upgrade" @click="batchFile && batchFile.click()">选择 Excel</van-button>
        </div>
        <input ref="batchFile" type="file" accept=".xlsx" style="display:none" @change="parseBatch" />

        <div v-if="batchParsing" class="empty">正在解析…</div>

        <template v-if="batchItems.length">
          <div class="row" style="justify-content:space-between;margin-bottom:6px;">
            <span class="bold">解析出 {{ batchItems.length }} 行</span>
            <van-button size="mini" plain @click="toggleBatchAll">{{ batchAllOn ? '全部取消' : '全部勾选' }}</van-button>
          </div>
          <div v-for="(it, i) in batchItems" :key="i" class="io-row">
            <div class="row">
              <van-checkbox v-model="it._on" style="margin-right:8px;" />
              <span class="grow io-name">{{ it.product_name }}</span>
              <span class="muted">{{ it.unit }}</span>
            </div>
            <div class="row mt8">
              <van-field v-model="it.quantity" type="number" label="数量" />
              <van-field v-model="it.unit_price" type="number" label="单价" />
              <div class="io-amount">{{ fmtMoney(num(it.quantity) * num(it.unit_price)) }}</div>
            </div>
            <div class="muted">{{ it.supplier || '无供应商' }} · {{ it.date }}</div>
          </div>
          <div v-if="batchFailed.length" class="alert err">
            解析失败 {{ batchFailed.length }} 条：{{ batchFailed.slice(0, 5).map((f) => f.reason).join('；') }}
          </div>
        </template>

        <div class="sheet-foot">
          <van-button block plain @click="batchShow = false">关闭</van-button>
          <van-button block type="success" :disabled="!batchItems.length" :loading="batchSaving" @click="confirmBatch">
            确认入库
          </van-button>
        </div>
      </div>
    </van-popup>

    <!-- 选择并入批次（零数量运费单） -->
    <van-popup v-model:show="feeTargetShow" position="bottom" round :style="{ maxHeight: '72%' }">
      <div class="sheet-body">
        <div class="sheet-title">选择要并入的入库单</div>
        <div class="picker-item" @click="pickFeeTarget(null)"><span class="muted">不并入（留作待摊，下次同品入库自动并入）</span></div>
        <div v-for="t in feeTargetList" :key="t.id" class="picker-item" @click="pickFeeTarget(t)">
          <div class="grow">
            <div class="bold">{{ t.code }} · {{ t.date }}</div>
            <div class="muted">{{ fmtNum(t.quantity) }}{{ t.unit }} × ¥{{ t.unit_price }} · 现有运费 ¥{{ t.freight || 0 }}</div>
          </div>
        </div>
        <div v-if="!feeTargetList.length" class="empty">暂无可并入的历史入库单</div>
      </div>
    </van-popup>

    <!-- 跨批采购退货 -->
    <van-popup v-model:show="crtShow" position="bottom" round :style="{ height: '90%' }">
      <div class="sheet-body">
        <div class="sheet-title">跨批采购退货</div>
        <van-cell-group inset>
          <van-cell title="商品" :value="crtForm.product_name || '点击选择'" is-link @click="openCrtProductPick" />
          <van-field v-model="crtForm.date" type="date" label="退货日期" />
          <van-field v-model="crtForm.supplier" label="供应商" placeholder="可选" />
          <van-field v-model="crtForm.quantity" type="number" :label="`退货数量(${crtForm.unit || ''})`" @update:model-value="crtOnQty" />
          <van-field v-model="crtForm.unit_price" type="number" label="退货单价" @update:model-value="crtOnPrice" />
          <van-field v-model="crtForm.total" type="number" label="退货总金额" placeholder="自动或手改反算" @update:model-value="crtOnTotal" />
          <van-cell title="成本核销方式">
            <template #right-icon>
              <div class="chip-row">
                <button type="button" class="chip-btn" :class="{ active: crtForm.cost_mode === 'auto' }" @click="crtForm.cost_mode = 'auto'">FIFO</button>
                <button type="button" class="chip-btn" :class="{ active: crtForm.cost_mode === 'batches' }" @click="crtForm.cost_mode = 'batches'">选批次</button>
                <button type="button" class="chip-btn" :class="{ active: crtForm.cost_mode === 'custom' }" @click="crtForm.cost_mode = 'custom'">手填</button>
              </div>
            </template>
          </van-cell>
          <van-field v-if="crtForm.cost_mode === 'custom'" v-model="crtForm.cost_unit_price" type="number" label="原采购单价" />
          <van-cell title="同步记入管理账">
            <template #right-icon><van-switch v-model="crtForm.sync_to_ledger" size="20" /></template>
          </van-cell>
          <van-field v-model="crtForm.remark" label="备注" placeholder="可选" />
        </van-cell-group>
        <div v-if="crtForm.cost_mode === 'batches' && crtBatches.length" class="card mt8" style="padding:10px;">
          <div class="muted" style="margin-bottom:4px;">勾选原批次（按剩余量加权）</div>
          <div v-for="b in crtBatches" :key="b.id" class="list-item row" @click="toggleCrtBatch(b.id)">
            <van-checkbox :model-value="crtBatchIds.includes(b.id)" />
            <div class="grow" style="margin-left:6px;">
              <div class="bold">{{ b.code }} · {{ b.date }}</div>
              <div class="muted">剩 {{ fmtNum(b.remain_du) }}{{ crtForm.unit }} · 含运 ¥{{ b.landed_per_du }}/{{ crtForm.unit }}</div>
            </div>
          </div>
        </div>
        <div v-if="crtAvgDu > 0" class="muted" style="padding:6px 4px;">参考均价：{{ fmtMoney(crtAvgDu) }}/{{ crtForm.unit }} · 现有库存：{{ fmtNum(crtStockDu) }}{{ crtForm.unit }}</div>
        <div class="sheet-foot">
          <van-button block plain @click="crtShow = false">取消</van-button>
          <van-button block type="danger" :loading="crtSaving" @click="submitCrossReturn">确认跨批退货</van-button>
        </div>
      </div>
    </van-popup>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onActivated } from 'vue'
import { showToast, showConfirmDialog } from 'vant'
import api, { upload, downloadFile } from '../api'
import ProductPicker from '../components/ProductPicker.vue'
import AttachmentField from '../components/AttachmentField.vue'
import RemarkView from '../components/RemarkView.vue'
import OperatorField from '../components/OperatorField.vue'
import PayStatusField from '../components/PayStatusField.vue'
import { ensureUserName } from '../utils/user'
import { fmtMoney, fmtNum, num, defaultUnit, unitFactor, todayStr } from '../utils/format'
import { splitSearchKeywords, prodCatsOf, searchHit } from '../utils/search'

const tab = ref('new')
const refreshing = ref(false)

// ---------- 新增 ----------
const form = reactive({ date: todayStr(), supplier: '', operator: '', remark: '', pay_status: 'paid', sync_to_ledger: true })
const rows = ref([newRow()])
const saving = ref(false)

function newRow() {
  return { product_id: '', name: '', unit: '', qty: '1', price: '0', adjust: '', paid: '', freight: '', handling: '', fee: '', fee_for_id: null, _fee_for_code: '' }
}
const round2 = (v) => Math.round((+v || 0) * 100) / 100
const totalAmount = computed(() => rows.value.reduce((s, r) => s + rowAmount(r), 0))
// 金额调整（抹零/凑整）：正=多付给供应商，负=少付。只影响实付，商品成本按原价不变
const totalAdjust = computed(() => rows.value.reduce((s, r) => s + (r.product_id ? num(r.adjust) : 0), 0))
const rowAmount = (r) => (r.product_id ? num(r.qty) * num(r.price) : 0)
/** 本行应付合计 = 货款 + 金额调整（与后端 pay_due 口径一致） */
const rowDue = (r) => round2(rowAmount(r) + num(r.adjust))
const totalDue = computed(() => round2(totalAmount.value + totalAdjust.value))
// 部分付款：已付金额是唯一真相；已付款=应付全额，待付款=0
const totalPaid = computed(() => {
  if (form.pay_status === 'paid') return totalDue.value
  if (form.pay_status !== 'partial') return 0
  const sum = rows.value
    .filter((r) => r.product_id)
    .reduce((s, r) => s + Math.min(Math.max(num(r.paid), 0), rowDue(r)), 0)
  return round2(sum)
})
const totalUnpaid = computed(() => round2(Math.max(totalDue.value - totalPaid.value, 0)))
const rowFinal = (r) => rowAmount(r) + num(r.adjust)
const finalOf = (r) => num(r.final_amount != null ? r.final_amount : num(r.total_amount) + num(r.adjust_amount))
function adjustHint(r) {
  const base = rowAmount(r)
  const adj = num(r.adjust)
  if (!adj) return '正=多付，负=少付；差额自动记「金额调整」其他收支（商品成本不变）'
  return `商品金额 ${fmtMoney(base)} ${adj > 0 ? '+' : '−'} ${fmtMoney(Math.abs(adj))} · 差额记「金额调整」其他收支`
}
function calcRow() {}

function conversionText(r) {
  const f = num(r._factor) || 1
  const du = r.unit || ''
  if (!du) return '—'
  return `1 ${du} = ${fmtNum(f)} ${r._base_unit || ''}`
}

function addRow() { rows.value.push(newRow()) }
function clearRows() { rows.value = [newRow()] }

async function submit() {
  const lines = rows.value.filter((r) => r.product_id)
  if (!lines.length) { showToast('请至少选择一条商品'); return }
  for (const r of lines) {
    const q = num(r.qty)
    const hasFee = num(r.freight) > 0 || num(r.handling) > 0 || num(r.fee) > 0
    if (q < 0 || (q === 0 && !hasFee)) { showToast(`「${r.name}」数量必须大于 0（或填写运费/装卸/手续费作纯费用单）`); return }
  }
  const partial = form.pay_status === 'partial'
  if (partial) {
    for (const [i, r] of lines.entries()) {
      const due = rowDue(r)
      const paid = round2(num(r.paid))
      if (!(paid > 0)) { showToast(`第 ${i + 1} 行选了「部分付款」，请填已付金额（应付 ${fmtMoney(due)}）`); return }
      if (paid >= due - 0.005) { showToast(`第 ${i + 1} 行已付已够 ${fmtMoney(due)}，付款状态请选「已付款」`); return }
    }
  }
  await ensureProducts()
  if (!(await confirmPriceWarnings(lines))) return
  // 待摊运费冲突检查
  const pfModes = new Map()
  for (const [i, r] of lines.entries()) {
    if (num(r.qty) > 0) {
      try {
        const pf = await api(`/api/inbounds/pending-fees?product_id=${r.product_id}&date=${encodeURIComponent(form.date)}&own_fee=${round2(num(r.freight) + num(r.handling))}`)
        if (pf && pf.count > 0) {
          try {
            await showConfirmDialog({
              title: '检测到待摊运费',
              message: `「${r.name}」已有 ${pf.count} 笔待摊运费（合计 ${fmtMoney(pf.total)}）。点「确认」累加并入本次入库；点「取消」跳过待摊。`,
            })
            pfModes.set(i, 'add')
          } catch (_) {
            pfModes.set(i, 'skip')
          }
        }
      } catch (_) {}
    }
  }
  saving.value = true
  try {
    const items = lines.map((r, i) => ({
      product_id: +r.product_id,
      unit: r.unit || '个',
      quantity: num(r.qty),
      unit_price: num(r.price),
      supplier: form.supplier,
      operator: form.operator,
      date: form.date,
      remark: form.remark,
      pay_status: form.pay_status,
      paid_amount: partial ? round2(num(r.paid)) : 0,
      adjust_amount: num(r.adjust),
      freight: num(r.freight),
      handling: num(r.handling),
      fee: num(r.fee),
      fee_for_id: r.fee_for_id || null,
      pending_fee_mode: pfModes.get(i) || '',
      sync_to_ledger: !!form.sync_to_ledger,
    }))
    const res = await api('/api/inbounds/batch', 'POST', { items })
    if (res.failed_count > 0 && !res.created) {
      throw new Error((res.failed || []).map((x) => x.reason || x.error).join('；') || '入库失败')
    }
    const adjustTotal = lines.reduce((s, r) => s + num(r.adjust), 0)
    showToast(
      `已入库 ${res.created} 条`
      + (res.ledger_synced ? `（同步管理账 ${res.ledger_synced} 条）` : '')
      + (adjustTotal ? `（调整 ${adjustTotal > 0 ? '+' : '−'}${Math.abs(adjustTotal).toFixed(2)}）` : '')
      + (form.pay_status === 'unpaid' ? '（待付款）' : '')
    )
    clearRows()
    form.pay_status = 'paid'
    loadList()
  } catch (e) { showToast('入库失败：' + e.message) }
  saving.value = false
}

/* ---------- 商品 / 单位选择 ---------- */
const PRODUCTS = ref([])
const pickerShow = ref(false)
let pickIndex = 0
const pickableProducts = computed(() =>
  PRODUCTS.value.filter((p) => p.is_active && p.product_type === 'stock' && !['人工', '快递'].includes(p.category))
)

async function ensureProducts() {
  if (PRODUCTS.value.length) return
  try { PRODUCTS.value = await api('/api/products') } catch (e) {}
}

/**
 * 入库单价变动确认：本次录入价与「该商品最近一次入库价」不同就列出来让用户确认。
 * products.last_in_price 是「每基础单位」价格，比较前先按本次单位换算。
 */
function priceWarnings(lines) {
  const out = []
  for (const r of lines) {
    const pid = +(r.product_id || 0)
    if (!pid) continue
    const cur = num(r.price != null ? r.price : r.unit_price)
    if (!(cur > 0)) continue          // 未填价不提示
    const p = PRODUCTS.value.find((x) => x.id === pid)
    if (!p) continue
    const lastBase = num(p.last_in_price)
    if (!(lastBase > 0)) continue     // 还没入过库
    const unit = r.unit || defaultUnit(p)
    const f = num(r._factor) || unitFactor(p, unit) || 1
    const last = lastBase * f
    if (Math.abs(cur - last) <= 1e-4) continue
    const ratio = last > 0 ? cur / last : 1
    const mismatch = ratio >= 3 || ratio <= 1 / 3 ? '【⚠ 疑似单位未换算】' : ''
    const pct = last ? ((cur - last) / last) * 100 : 0
    out.push(`${mismatch}${p.name}：最近入库 ${fmtMoney(last)}/${unit}（${p.last_in_date || '日期未知'}）`
      + ` → 本次 ${fmtMoney(cur)}/${unit}（${pct >= 0 ? '涨' : '降'} ${Math.abs(pct).toFixed(1)}%）`)
  }
  return out
}

/** 有价格差异时弹二次确认；返回 true = 继续提交 */
async function confirmPriceWarnings(lines) {
  const warns = priceWarnings(lines)
  if (!warns.length) return true
  const list = warns.slice(0, 10)
  const more = warns.length > list.length ? `；…另有 ${warns.length - list.length} 个商品存在差异` : ''
  try {
    await showConfirmDialog({
      title: '入库单价与最近一次不同',
      message: `${list.join('；')}${more}。\n\n确认价格无误、仍按本次单价入库吗？`,
    })
    return true
  } catch (e) { return false }
}
let crtPickMode = false
async function openPicker(i) {
  crtPickMode = false
  pickIndex = i
  await ensureProducts()
  pickerShow.value = true
}
function onPick(p) {
  if (crtPickMode) {
    crtPickMode = false
    onCrtProductPicked(p)
    return
  }
  const r = rows.value[pickIndex]
  r.product_id = p.id
  r.name = p.name
  r.unit = defaultUnit(p)
  r._factor = unitFactor(p, r.unit)
  r._base_unit = p.base_unit
  r._conversions = p.conversions || {}
  r.fee_for_id = null
  r._fee_for_code = ''
  const autoPrice = num(p.last_in_price) > 0 ? num(p.last_in_price) * r._factor
    : (num(p.unit_cost) > 0 ? num(p.unit_cost) * r._factor : 0)
  if (autoPrice > 0) r.price = String(+(autoPrice.toFixed(4)))
}

const unitShow = ref(false)
let unitIndex = 0
const unitActions = ref([])
function openUnit(i) {
  const r = rows.value[i]
  if (!r.product_id) return
  unitIndex = i
  unitActions.value = Object.keys(r._conversions || {}).map((u) => ({ name: u, value: u }))
  if (!unitActions.value.length) unitActions.value = [{ name: r.unit || '个', value: r.unit || '个' }]
  unitShow.value = true
}
function onUnitSelect(a) {
  const r = rows.value[unitIndex]
  const fOld = num(r._factor) || 1
  const fNew = num((r._conversions || {})[a.value]) || 1
  if (num(r.price) > 0 && fOld !== fNew) {
    r.price = String(+((num(r.price) / fOld * fNew).toFixed(4)))
  }
  r.unit = a.value
  r._factor = fNew
  unitShow.value = false
}

/* 零数量纯费用单选择并入批次 */
const feeTargetShow = ref(false)
const feeTargetList = ref([])
let feeTargetIdx = -1
async function openFeeTargetPick(i) {
  const r = rows.value[i]
  if (!r || !r.product_id) return
  feeTargetIdx = i
  try {
    feeTargetList.value = await api(`/api/inbounds/fee-targets?product_id=${r.product_id}`)
    feeTargetShow.value = true
  } catch (e) { showToast(e.message) }
}
function pickFeeTarget(t) {
  const r = rows.value[feeTargetIdx]
  if (r) {
    r.fee_for_id = t ? t.id : null
    r._fee_for_code = t ? t.code : ''
  }
  feeTargetShow.value = false
}

/* ---------- 记录 ---------- */
const list = ref([])
const kw = ref('')
const filter = reactive({ from: '', to: '' })
const selected = ref([])

/* ---------- 采购退货（单笔 + 三向联动 + sync_to_ledger + 偏离确认） ---------- */
const rtShow = ref(false)
const rtSaving = ref(false)
const rtId = ref(0)
const rtInfo = ref({})
const rtForm = reactive({ quantity: '', unit_price: '', total: '', date: todayStr(), remark: '', sync_to_ledger: true })
let rtLastEdit = 'qty' // 'qty' | 'price'
const rtHint = computed(() => {
  const q = num(rtForm.quantity)
  const price = num(rtForm.unit_price)
  const refund = rtForm.total !== '' ? num(rtForm.total) : round2(q * price)
  const base = round2(q * num(rtInfo.value.unit_price))
  const diff = round2(refund - base)
  return `退款 ${fmtMoney(refund)}（= ${fmtNum(q)}${rtInfo.value.unit || ''} × ${fmtMoney(price)}）`
    + (Math.abs(diff) > 0.005 ? `，与原进价差额 ${fmtMoney(diff)}` : '')
    + '。库存按 FIFO 出库。'
})

async function openReturn(r) {
  try {
    const info = await api(`/api/inbounds/${r.id}/returnable`)
    if (!(num(info.remaining) > 0)) { showToast('这张入库单已经退完了'); return }
    rtId.value = r.id
    rtInfo.value = info || {}
    const up = info.unit_price != null ? String(info.unit_price) : ''
    Object.assign(rtForm, {
      quantity: String(info.remaining),
      unit_price: up,
      total: '',
      date: todayStr(),
      remark: '',
      sync_to_ledger: (info.pay_status || r.pay_status || 'paid') !== 'unpaid',
    })
    rtLastEdit = 'qty'
    rtShow.value = true
  } catch (e) { showToast('读取可退信息失败：' + e.message) }
}
function rtOnQty() {
  rtLastEdit = 'qty'
  const q = num(rtForm.quantity)
  const p = num(rtForm.unit_price)
  if (q > 0 && p >= 0) rtForm.total = String(round2(q * p))
}
function rtClampQty() {
  const remain = num(rtInfo.value.remaining)
  if (num(rtForm.quantity) > remain) {
    rtForm.quantity = String(remain)
    showToast(`超出可退上限，已截断为 ${remain}`)
    rtOnQty()
  }
}
function rtOnPrice() {
  rtLastEdit = 'price'
  const q = num(rtForm.quantity)
  const p = num(rtForm.unit_price)
  if (q > 0 && p >= 0) rtForm.total = String(round2(q * p))
}
function rtOnTotal() {
  const tot = num(rtForm.total)
  const q = num(rtForm.quantity)
  const p = num(rtForm.unit_price)
  if (tot <= 0) return
  if (rtLastEdit === 'price' && p > 0) {
    const nq = Math.min(num(rtInfo.value.remaining) || Infinity, +(tot / p).toFixed(4))
    rtForm.quantity = String(nq)
  } else if (q > 0) {
    rtForm.unit_price = String(+(tot / q).toFixed(4))
  }
}
async function rtSubmit() {
  rtClampQty()
  const qty = num(rtForm.quantity)
  const price = num(rtForm.unit_price)
  if (!(qty > 0)) { showToast('请填写退货数量'); return }
  if (price < 0) { showToast('退货单价不能为负数'); return }
  if (!rtForm.date) { showToast('请选择退货日期'); return }
  const origP = num(rtInfo.value.unit_price)
  if (origP > 0 && price > 0 && (price / origP < 0.3 || price / origP > 3)) {
    try {
      await showConfirmDialog({
        title: '退货单价异常提醒',
        message: `退货单价 ${fmtMoney(price)} 与原进价 ${fmtMoney(origP)} 偏离超过 3 倍或低于 30%，仍确认退货？`,
      })
    } catch (e) { return }
  }
  rtSaving.value = true
  try {
    const r = await api(`/api/inbounds/${rtId.value}/return`, 'POST', {
      quantity: qty,
      unit_price: price,
      date: rtForm.date,
      remark: (rtForm.remark || '').trim(),
      sync_to_ledger: !!rtForm.sync_to_ledger,
    })
    rtShow.value = false
    showToast(`已退货 ${r.code}：退款 ${fmtMoney(-num(r.total_amount))}` + (r.ledger_synced ? '（已同步管理账）' : ''))
    loadList()
  } catch (e) { showToast('退货失败：' + e.message) }
  rtSaving.value = false
}

/* ---------- 跨批采购退货 ---------- */
const crtShow = ref(false)
const crtSaving = ref(false)
const crtBatches = ref([])
const crtBatchIds = ref([])
const crtAvgDu = ref(0)
const crtStockDu = ref(0)
let crtLastEdit = 'qty'
const crtForm = reactive({
  product_id: null, product_name: '', unit: '', date: todayStr(), supplier: '',
  quantity: '', unit_price: '', total: '', cost_mode: 'auto', cost_unit_price: '',
  sync_to_ledger: true, remark: '',
})
async function openCrossReturn() {
  await ensureProducts()
  Object.assign(crtForm, {
    product_id: null, product_name: '', unit: '', date: todayStr(), supplier: '',
    quantity: '', unit_price: '', total: '', cost_mode: 'auto', cost_unit_price: '',
    sync_to_ledger: true, remark: '',
  })
  crtBatches.value = []
  crtBatchIds.value = []
  crtAvgDu.value = 0
  crtStockDu.value = 0
  crtShow.value = true
}
function openCrtProductPick() { crtPickMode = true; pickerShow.value = true }
async function onCrtProductPicked(p) {
  crtForm.product_id = p.id
  crtForm.product_name = p.name
  crtForm.unit = defaultUnit(p)
  try {
    const res = await api(`/api/inbounds/batches?product_id=${p.id}&limit=40`)
    crtBatches.value = res.batches || []
    crtAvgDu.value = num(res.avg_cost_du)
    crtStockDu.value = num(res.stock_du)
    crtForm.unit = res.default_unit || crtForm.unit
    if (crtAvgDu.value > 0) crtForm.unit_price = String(+(crtAvgDu.value.toFixed(4)))
  } catch (e) { showToast(e.message) }
}
function toggleCrtBatch(id) {
  const i = crtBatchIds.value.indexOf(id)
  if (i >= 0) crtBatchIds.value.splice(i, 1)
  else crtBatchIds.value.push(id)
}
function crtOnQty() {
  crtLastEdit = 'qty'
  if (num(crtForm.quantity) > 0 && num(crtForm.unit_price) >= 0) crtForm.total = String(round2(num(crtForm.quantity) * num(crtForm.unit_price)))
}
function crtOnPrice() {
  crtLastEdit = 'price'
  if (num(crtForm.quantity) > 0 && num(crtForm.unit_price) >= 0) crtForm.total = String(round2(num(crtForm.quantity) * num(crtForm.unit_price)))
}
function crtOnTotal() {
  const tot = num(crtForm.total)
  if (tot <= 0) return
  if (crtLastEdit === 'price' && num(crtForm.unit_price) > 0) crtForm.quantity = String(+(tot / num(crtForm.unit_price)).toFixed(4))
  else if (num(crtForm.quantity) > 0) crtForm.unit_price = String(+(tot / num(crtForm.quantity)).toFixed(4))
}
async function submitCrossReturn() {
  if (!crtForm.product_id) { showToast('请选择商品'); return }
  const qty = num(crtForm.quantity)
  const price = num(crtForm.unit_price)
  if (!(qty > 0)) { showToast('请填写退货数量'); return }
  if (crtAvgDu.value > 0 && price > 0 && (price / crtAvgDu.value < 0.3 || price / crtAvgDu.value > 3)) {
    try {
      await showConfirmDialog({
        title: '退货单价异常提醒',
        message: `退货单价 ${fmtMoney(price)} 与参考均价 ${fmtMoney(crtAvgDu.value)} 偏离较大，仍确认跨批退货？`,
      })
    } catch (e) { return }
  }
  let costUnit = null
  if (crtForm.cost_mode === 'custom') costUnit = num(crtForm.cost_unit_price)
  else if (crtForm.cost_mode === 'batches' && crtBatchIds.value.length) {
    const chosen = crtBatches.value.filter((b) => crtBatchIds.value.includes(b.id))
    const wSum = chosen.reduce((s, b) => s + num(b.remain_du), 0)
    if (wSum > 0) costUnit = chosen.reduce((s, b) => s + num(b.remain_du) * num(b.landed_per_du), 0) / wSum
  }
  crtSaving.value = true
  try {
    const res = await api('/api/inbounds/purchase-return', 'POST', {
      product_id: crtForm.product_id,
      unit: crtForm.unit,
      quantity: qty,
      unit_price: price,
      date: crtForm.date || todayStr(),
      supplier: crtForm.supplier.trim(),
      remark: crtForm.remark.trim(),
      cost_mode: crtForm.cost_mode,
      cost_unit_price: costUnit,
      sync_to_ledger: !!crtForm.sync_to_ledger,
    })
    crtShow.value = false
    showToast(`跨批退货成功：退款 ${fmtMoney(res.refund_amount)}` + (res.ledger_synced ? '（已同步管理账）' : ''))
    loadList()
  } catch (e) { showToast('跨批退货失败：' + e.message) }
  crtSaving.value = false
}

const filteredList = computed(() => {
  const kws = splitSearchKeywords(kw.value)
  if (!kws.length) return list.value
  return list.value.filter((r) =>
    searchHit(`${r.code || ''} ${r.product_name || ''} ${r.supplier || ''} ${r.remark || ''}`, kws, prodCatsOf(r, PRODUCTS.value))
  )
})
/** 筛选结果实时汇总：数量按单位分组（公斤/箱/袋不能直接相加），金额按应付口径 */
const listSum = computed(() => {
  const rows = filteredList.value
  const qtyMap = new Map()
  let goods = 0, adjust = 0, freight = 0, handling = 0, fee = 0
  let due = 0, paid = 0, unpaid = 0, pend = 0
  for (const r of rows) {
    const u = (r.unit || '').trim()
    qtyMap.set(u, (qtyMap.get(u) || 0) + num(r.quantity))
    goods += num(r.total_amount)
    adjust += num(r.adjust_amount)
    freight += num(r.freight)
    handling += num(r.handling)
    fee += num(r.fee)
    due += num(r.due_amount)
    paid += num(r.paid_amount)
    unpaid += num(r.unpaid_amount)
    if ((r.pay_status || 'paid') !== 'paid') pend += 1
  }
  const extras = [
    adjust ? `调整 ${adjust > 0 ? '+' : '−'}${fmtMoney(Math.abs(adjust))}` : '',
    freight ? `运费 ${fmtMoney(freight)}` : '',
    handling ? `装卸 ${fmtMoney(handling)}` : '',
    fee ? `手续费 ${fmtMoney(fee)}` : '',
  ].filter(Boolean).join(' · ')
  const qtyText = [...qtyMap.entries()].map(([u, q]) => `${fmtNum(q)}${u ? ' ' + u : ''}`).join(' / ') || '0'
  return { n: rows.length, qtyText, goods, due, paid, unpaid, pend, extras }
})

const selectedAmount = computed(() =>
  list.value.filter((r) => selected.value.includes(r.id)).reduce((s, r) => s + finalOf(r), 0)
)
const allSelected = computed(() => filteredList.value.length > 0 && filteredList.value.every((r) => selected.value.includes(r.id)))

async function loadList() {
  try {
    const q = []
    if (filter.from) q.push(`date_from=${filter.from}`)
    if (filter.to) q.push(`date_to=${filter.to}`)
    list.value = await api('/api/inbounds' + (q.length ? '?' + q.join('&') : ''))
    selected.value = selected.value.filter((id) => list.value.some((r) => r.id === id))
  } catch (e) { showToast(e.message || '加载失败') }
  refreshing.value = false
}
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
function toggleSel(id) {
  const i = selected.value.indexOf(id)
  if (i >= 0) selected.value.splice(i, 1)
  else selected.value.push(id)
}
function toggleAll() {
  selected.value = allSelected.value ? [] : filteredList.value.map((r) => r.id)
}
async function del(r) {
  try {
    await showConfirmDialog({ title: '删除入库单', message: `确认删除 ${r.code}（${r.product_name}）？库存与成本会自动回退。` })
  } catch (e) { return }
  try {
    await api(`/api/inbounds/${r.id}`, 'DELETE')
    showToast('已删除')
    loadList()
  } catch (e) { showToast(e.message || '删除失败') }
}
async function batchDelete() {
  try {
    await showConfirmDialog({ title: '批量删除入库单', message: `确认删除已选 ${selected.value.length} 条入库单？` })
  } catch (e) { return }
  try {
    const r = await api('/api/inbounds/batch-delete', 'POST', { ids: selected.value })
    showToast(`已删除 ${r.deleted} 条`)
    selected.value = []
    loadList()
  } catch (e) { showToast(e.message || '删除失败') }
}

function switchList() {
  tab.value = 'list'
  loadList()
}

/* ---------- 修改单据（数量 / 单价 / 日期 / 供应商 / 付款状态） ---------- */
const editShow = ref(false)
const editSaving = ref(false)
const editForm = reactive({
  id: null, code: '', product_name: '', total_amount: 0, adjust_amount: 0,
  quantity: '', unit_price: '', unit: '', freight: '0', handling: '0', fee: '0', fee_for_id: null,
  supplier: '', date: todayStr(), pay_status: 'paid', paid_amount: '', compensation: '',
})
// 修改前的影响范围评估（后端 /api/inbounds/{id}/impact，不落库）
const editImpact = ref(null)
const editImpactLoading = ref(false)
const editImpactError = ref('')
const editImpactKey = ref('')
const editOrigin = { quantity: 0, unit_price: 0, date: '' }
let editTimer = null

const editImpactUnit = computed(() => editImpact.value?.unit || editImpact.value?.base_unit || '')
const editImpactFactor = computed(() => num(editImpact.value?.unit_factor) || 1)

/** 数量/单价/日期改动：防抖后重新核算影响范围（否则每次输入都打一次 FIFO 重放） */
function onEditChanged() {
  editImpact.value = null
  editImpactKey.value = ''
  clearTimeout(editTimer)
  editTimer = setTimeout(() => previewImpact(true), 400)
}

/** 调后端核算影响范围；force=false 时相同输入复用上次结果 */
async function previewImpact(silent) {
  const qty = num(editForm.quantity)
  const price = num(editForm.unit_price)
  const hasFee = num(editForm.freight) > 0 || num(editForm.handling) > 0 || num(editForm.fee) > 0
  if (qty < 0 || (qty === 0 && !hasFee)) {
    editImpact.value = null
    editImpactError.value = '数量必须大于 0（纯费用单需填运费/装卸/手续费）'
    return null
  }
  if (price < 0) {
    editImpact.value = null
    editImpactError.value = '单价不能为负数'
    return null
  }
  const key = `${qty}|${price}|${editForm.date}`
  if (editImpact.value && editImpactKey.value === key) return editImpact.value
  editImpactLoading.value = true
  editImpactError.value = ''
  try {
    const r = await api(
      `/api/inbounds/${editForm.id}/impact?quantity=${qty}&unit_price=${price}&date=${encodeURIComponent(editForm.date || '')}`
    )
    editImpact.value = r
    editImpactKey.value = key
    return r
  } catch (e) {
    editImpact.value = null
    editImpactKey.value = ''
    editImpactError.value = '影响核算失败：' + (e.message || '请重试')
    if (!silent) showToast(editImpactError.value)
    return null
  } finally {
    editImpactLoading.value = false
  }
}
const editGoods = computed(() => round2(num(editForm.quantity) * num(editForm.unit_price)))
const editDue = computed(() => round2(editGoods.value + num(editForm.adjust_amount)))
const editPaid = computed(() => {
  if (editForm.pay_status === 'paid') return editDue.value
  if (editForm.pay_status !== 'partial') return 0
  return round2(Math.min(Math.max(num(editForm.paid_amount), 0), editDue.value))
})
const editUnpaid = computed(() => round2(Math.max(editDue.value - editPaid.value, 0)))

function openEdit(r) {
  Object.assign(editForm, {
    id: r.id,
    code: r.code,
    product_name: r.product_name,
    total_amount: num(r.total_amount),
    adjust_amount: num(r.adjust_amount),
    quantity: String(num(r.quantity)),
    unit_price: String(num(r.unit_price)),
    unit: r.unit || '',
    freight: String(num(r.freight)),
    handling: String(num(r.handling)),
    fee: String(num(r.fee)),
    fee_for_id: r.fee_for_id || null,
    supplier: r.supplier || '',
    date: r.date || todayStr(),
    pay_status: ['paid', 'partial', 'unpaid'].includes(r.pay_status) ? r.pay_status : 'paid',
    paid_amount: r.pay_status === 'partial' && num(r.paid_amount) > 0 ? String(num(r.paid_amount)) : '',
    compensation: num(r.compensation) > 0 ? String(num(r.compensation)) : '',
  })
  editOrigin.quantity = num(r.quantity)
  editOrigin.unit_price = num(r.unit_price)
  editOrigin.date = r.date || ''
  editImpact.value = null
  editImpactError.value = ''
  editImpactKey.value = ''
  editShow.value = true
  previewImpact(true)   // 打开就先算一遍：可快速更改，还是会影响哪些单
}

async function saveEdit() {
  if (!editForm.date) { showToast('请选择入库日期'); return }
  const qty = num(editForm.quantity)
  const price = num(editForm.unit_price)
  const hasFee = num(editForm.freight) > 0 || num(editForm.handling) > 0 || num(editForm.fee) > 0
  if (qty < 0 || (qty === 0 && !hasFee)) { showToast('数量必须大于 0（纯费用单需填费用）'); return }
  if (price < 0) { showToast('单价不能为负数'); return }
  const compensation = round2(num(editForm.compensation))
  if (compensation < 0) { showToast('供应商补偿不能为负数'); return }
  let paidAmount = 0
  if (editForm.pay_status === 'partial') {
    paidAmount = round2(num(editForm.paid_amount))
    if (!(paidAmount > 0)) { showToast(`部分付款请填已付金额（应付 ${fmtMoney(editDue.value)}）`); return }
    if (paidAmount >= editDue.value - 0.005) { showToast(`已付已够 ${fmtMoney(editDue.value)}，付款状态请选「已付款」`); return }
  }
  const qtyChanged = Math.abs(qty - editOrigin.quantity) > 1e-9 || Math.abs(price - editOrigin.unit_price) > 1e-9
  const dateChanged = editForm.date !== editOrigin.date
  // 数量/单价/日期改动：保存前再核算一次影响范围，有受影响的出库单就先让用户确认
  let impact = null
  if (qtyChanged || dateChanged) {
    impact = await previewImpact(false)
    if (!impact) { showToast('影响核算失败，请重试'); return }
    const warns = (impact.warnings || []).join('；')
    if (impact.affected_count > 0) {
      const list = (impact.affected_outbounds || []).slice(0, 8)
        .map((o) => `${o.code}（${o.date}${o.customer ? ' · ' + o.customer : ''}，成本 ${num(o.delta) >= 0 ? '+' : '−'}${fmtMoney(Math.abs(num(o.delta)))}）`)
        .join('\n')
      const more = impact.affected_count > 8 ? `\n…等共 ${impact.affected_count} 张` : ''
      try {
        await showConfirmDialog({
          title: '该批次已被出库使用',
          message: `保存后会重算 ${impact.affected_count} 张出库单的成本与毛利：\n${list}${more}\n\n确认修改？`,
        })
      } catch (e) { return }
    } else if (warns) {
      try { await showConfirmDialog({ title: '注意', message: `${warns}\n\n确认继续？` }) } catch (e) { return }
    }
  }
  editSaving.value = true
  try {
    const payload = {
      supplier: (editForm.supplier || '').trim(),
      date: editForm.date,
      pay_status: editForm.pay_status,
      paid_amount: paidAmount,
      compensation,
      freight: num(editForm.freight),
      handling: num(editForm.handling),
      fee: num(editForm.fee),
    }
    if (qtyChanged) {
      payload.quantity = qty
      payload.unit_price = price
    }
    await api(`/api/inbounds/${editForm.id}`, 'PUT', payload)
    editShow.value = false
    showToast('已保存，操作员记为当前登录账号'
      + (qtyChanged ? '；数量/单价已更新' : '')
      + (impact && impact.affected_count ? `；已重算 ${impact.affected_count} 张出库单成本` : '')
      + (compensation > 0 ? `；供应商补偿 ${fmtMoney(compensation)} 已计入其他收支` : ''))
    loadList()
  } catch (e) { showToast('保存失败：' + e.message) }
  editSaving.value = false
}

/* ---------- 批量入库 ---------- */
const batchShow = ref(false)
const batchFile = ref(null)
const batchParsing = ref(false)
const batchSaving = ref(false)
const batchItems = ref([])
const batchFailed = ref([])
const batchAllOn = computed(() => batchItems.value.length > 0 && batchItems.value.every((i) => i._on))

function downloadTpl(kind) {
  downloadFile(`/api/templates/${kind}`, `${kind}_template.xlsx`).catch((e) => showToast(e.message))
}

async function parseBatch(e) {
  const f = e.target.files && e.target.files[0]
  e.target.value = ''
  if (!f) return
  batchParsing.value = true
  batchItems.value = []
  batchFailed.value = []
  try {
    const r = await upload('/api/import/inbounds/preview', f)
    batchItems.value = (r.items || []).map((it) => ({ ...it, _on: true }))
    batchFailed.value = r.failed || []
    if (!batchItems.value.length) showToast('未解析出可入库的数据')
  } catch (err) { showToast('解析失败：' + err.message) }
  batchParsing.value = false
}

function toggleBatchAll() {
  const v = !batchAllOn.value
  batchItems.value.forEach((i) => { i._on = v })
}

async function confirmBatch() {
  const items = batchItems.value
    .filter((i) => i._on && num(i.quantity) > 0)
    .map((i) => ({
      product_id: i.product_id,
      product_name: i.product_name,
      unit: i.unit,
      quantity: num(i.quantity),
      unit_price: num(i.unit_price),
      supplier: i.supplier,
      date: i.date,
      operator: i.operator,
      remark: i.remark,
    }))
  if (!items.length) { showToast('没有勾选可入库的数据'); return }
  await ensureProducts()
  if (!(await confirmPriceWarnings(items))) return
  batchSaving.value = true
  try {
    const r = await api('/api/import/inbounds/confirm', 'POST', { items })
    showToast(`已入库 ${r.created} 条${r.failed_count ? `，失败 ${r.failed_count}` : ''}`)
    batchShow.value = false
    batchItems.value = []
    const dates = items.map((i) => i.date).filter(Boolean).sort()
    if (dates.length) { filter.from = dates[0]; filter.to = dates[dates.length - 1] }
    tab.value = 'list'
    loadList()
  } catch (e) { showToast('确认入库失败：' + e.message) }
  batchSaving.value = false
}

onMounted(async () => {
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
.io-hint { color: #1989fa; font-size: 12px; cursor: pointer; }
.io-amount { min-width: 76px; text-align: right; font-weight: 600; font-variant-numeric: tabular-nums; font-size: 13px; }
.io-note { font-size: 12px; line-height: 1.5; }
/* 筛选结果实时汇总条 */
.io-sum {
  margin-top: 8px;
  padding: 8px 10px;
  border: 1px solid #e8f0fb;
  border-radius: 8px;
  background: var(--m-primary-light);
  font-size: 12.5px;
  color: var(--m-text);
  line-height: 1.6;
}
.io-sum b { color: #0067c0; }
/* 改单影响范围面板 */
.impact {
  margin: 6px 16px;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 12.5px;
  line-height: 1.6;
}
.impact.ok { background: #e8f7ee; color: #07a05a; }
.impact.warn { background: #fffbe8; color: #b45309; }
.impact .muted { color: inherit; opacity: 0.85; }
.batch-bar {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  background: var(--m-amber-light); border-radius: 8px; padding: 8px 10px; margin-top: 8px;
}
.alert { border-radius: 8px; padding: 8px 10px; font-size: 12px; margin-top: 8px; }
.alert.err { background: #fff1f0; color: #ee0a24; }
</style>
