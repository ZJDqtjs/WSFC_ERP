from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


class Unit(Base):
    """计量单位。weight 类有固定的克数换算，count 类由商品自定义换算系数。"""

    __tablename__ = "units"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    category: Mapped[str] = mapped_column(String(16))  # weight / count
    gram_per_unit: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_standard: Mapped[bool] = mapped_column(Boolean, default=False)


class Product(Base):
    """商品。product_type:
    - stock 库存商品（大类，如 佛手柑大果）：真实库存，可入库/盘点
    - order 订单商品（小类，如 佛手柑大果2个）：用于出库销售，不存库存，
            通过 stock_product_id + multiplier 关联到库存商品，出库时按倍数扣减大类库存。
    conversions: {单位名: 每1单位=多少基础单位}；pack_items: 销售关联商品清单(包材/人工)。"""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(128), default="", index=True)  # 商品编码（主编码）
    # 多端商品：同一规格在多个店铺/端各有一个编码（如京东多店铺的 skuId）。
    # 开关打开后 codes 生效；主编码 code 仍保留，作为「没匹配到店铺」时的兜底编码。
    multi_code: Mapped[bool] = mapped_column(Boolean, default=False)
    # 额外编码：[{code, shop}]，shop = 该编码所属店铺（与出库单的客户/店铺名一致）。
    # 对外成本表（/api/open/sku-costs）按「店铺 → 编码」把出库销量拆到各自的 SKU 上；
    # shop 留空 = 通用编码（任何没匹配到店铺的订单都归它）。
    codes: Mapped[list] = mapped_column(JSON, default=list)
    name: Mapped[str] = mapped_column(String(128), index=True)
    category: Mapped[str] = mapped_column(String(64), default="")  # 商品类型/分类
    sub_category_code: Mapped[str] = mapped_column(String(32), default="")  # 包材/耗材二级分类编码（空=按规则自动归类）
    product_type: Mapped[str] = mapped_column(String(8), default="stock")  # stock 库存 / order 订单
    base_unit: Mapped[str] = mapped_column(String(32))  # 基础单位：通常 克 或 个
    default_unit: Mapped[str] = mapped_column(String(32), default="")  # 默认出库/展示单位，如 斤
    spec: Mapped[str] = mapped_column(String(255), default="")  # 规格说明，如 每个约150克
    sale_price: Mapped[float] = mapped_column(Float, default=0.0)  # 默认售价(每基础单位)
    unit_cost: Mapped[float] = mapped_column(Float, default=0.0)  # 参考成本/采购单价(每基础单位)
    weight_kg: Mapped[float] = mapped_column(Float, default=0.0)  # 单件毛重(kg/默认单位)，用于自动计算快递费
    # 包邮：该商品出库时不参与快递费结算（订单商品勾了它、或其关联的库存大类勾了，都算包邮）；
    # 整单所有销售行都是包邮时不会生成「快递费(自动)」行。
    free_shipping: Mapped[bool] = mapped_column(Boolean, default=False)
    # 这个商品默认发哪家快递（存「快递费」页配置的快递公司 id；空=用默认快递）。
    # 出库时按它决定本单用哪家快递公司的规则计费，出库单的关联结算里仍可按单覆盖。
    express_carrier: Mapped[str] = mapped_column(String(64), default="")
    conversions: Mapped[dict] = mapped_column(JSON, default=dict)  # {单位: 换算到基础单位的系数}
    # 销售关联商品/包装清单：[{product_id, quantity, unit}]
    pack_items: Mapped[list] = mapped_column(JSON, default=list)
    pack_fee: Mapped[float] = mapped_column(Float, default=0.0)  # 每单固定人工/包装费
    # 订单商品自带的按单人工打包费（元/单，默认单位「单」；>0 时出库自动生成「商品名+打包」人工费并计工作量）
    labor_cost: Mapped[float] = mapped_column(Float, default=0.0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # 订单商品 → 库存商品 的关联（解耦）
    stock_product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id"), nullable=True, index=True
    )  # 关联的库存商品（大类）；多关联时为首项（兼容旧逻辑/扣点分类）
    multiplier: Mapped[float] = mapped_column(Float, default=1.0)  # 1单订单商品 = multiplier × 库存商品默认单位
    # 订单商品 → 库存商品 的**多扣减关联**：[{product_id, multiplier}, ...]
    # 卖 1 单该订单商品时依次扣减这些库存商品（如 礼盒 = 苹果1斤 + 梨1斤）；空 = 代发（不扣库存）
    stock_links: Mapped[list] = mapped_column(JSON, default=list)
    # 多套扣减方案（可选）：[{name, links:[{product_id, multiplier}]}, ...]
    # 配了多套时，出库自动选一套：比较每套方案里库存商品「最近一次采购入库」的日期，谁最新用谁；
    # 都没入过库或日期并列 → 用第一套。为空 = 只有 stock_links 那一套（老数据口径不变）。
    stock_schemes: Mapped[list] = mapped_column(JSON, default=list)
    # 仓储方（聚水潭出库单的「仓储方」列，如 云南芳谊昆明（干货）仓）：
    # 出库单没有 SKU 列时，平台商品名是唯一线索；同一个名字可能既是代发（芳谊仓）又在本仓扣库存，
    # 只能靠这个字段把两条商品记录分开（见 imports._resolve_jst_product）。
    # 空 = 不限（任何仓储方都能匹配）；多个用 、,; 分隔，命中任一即匹配。
    warehouse_party: Mapped[str] = mapped_column(String(128), default="")

    # 缓存聚合（由库存流水重算）
    stock: Mapped[float] = mapped_column(Float, default=0.0)
    avg_cost: Mapped[float] = mapped_column(Float, default=0.0)
    stock_value: Mapped[float] = mapped_column(Float, default=0.0)
    workload: Mapped[float] = mapped_column(Float, default=0.0)  # 人工分类的工作量（单，正数）

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Inbound(Base):
    """入库单。"""

    __tablename__ = "inbounds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    unit: Mapped[str] = mapped_column(String(32))
    quantity: Mapped[float] = mapped_column(Float)  # 以所选单位计
    quantity_base: Mapped[float] = mapped_column(Float)  # 折算成基础单位
    unit_price: Mapped[float] = mapped_column(Float)  # 所选单位的单价
    total_amount: Mapped[float] = mapped_column(Float)  # 商品金额（数量×单价），= 批次成本，不随金额调整变化
    # 金额调整（抹零/凑整）：正=多付给供应商，负=少付。实付金额 = total_amount + adjust_amount；
    # 商品成本仍按 total_amount（不变），差额自动记一笔「金额调整」的其他收支（见 services.create_inbound）
    adjust_amount: Mapped[float] = mapped_column(Float, default=0.0)
    # 入库运费 / 装卸费 / 转账手续费（选填）：计入该批次的到岸成本（StockMovement.amount = 商品金额 + 这几项），
    # FIFO 结转后自动体现在该品的毛利与库存均价上；同时在「其他收支」生成 ref_type="inbound_fee"
    # 的镜像行供查询（报表期间费用会排除镜像行，避免与成本口径重复扣减，见 services/报告聚合）。
    # 与金额调整不同：调整差额不改成本、只记开支；这几项改成本、镜像行不重复进期间费用。
    freight: Mapped[float] = mapped_column(Float, default=0.0)
    handling: Mapped[float] = mapped_column(Float, default=0.0)
    fee: Mapped[float] = mapped_column(Float, default=0.0)  # 付款给供应商产生的转账手续费（同运费口径）
    # 数量为 0 的「只记运费/装卸费」单：费用并入哪一张有数量的入库单（该批次到岸成本）。
    # 空 = 待摊：等该商品下一次有数量入库时自动并入；并入后写回目标批次 id。
    # fee_in_cost：这笔费用是否计入批次成本（True=计入；False=历史仅开支 / 与本次运费重复被跳过）。
    fee_for_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fee_in_cost: Mapped[bool] = mapped_column(Boolean, default=False)
    supplier: Mapped[str] = mapped_column(String(64), default="")
    operator: Mapped[str] = mapped_column(String(32), default="")
    date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    remark: Mapped[str] = mapped_column(String(255), default="")
    # 付款状态：paid 已付款（默认，直接进报表）/ partial 部分付款 / unpaid 待付款（先进「待付款账单」，点「已支付」后才进报表）
    pay_status: Mapped[str] = mapped_column(String(8), default="paid")
    paid_at: Mapped[str] = mapped_column(String(10), default="")  # 标记已支付那天（YYYY-MM-DD）
    # 部分付款（pay_status="partial"）时已付的那部分：0 < paid_amount < 应付合计
    # （应付合计 = 货款 + 金额调整 + 运费 + 装卸，与「待付款账单」的应付口径一致）。
    # 已付部分进报表、未付部分进待付款账单；paid/unpaid 时它统一记全额/0，方便报表直接取用。
    paid_amount: Mapped[float] = mapped_column(Float, default=0.0)
    # 供应商补偿（元，正数=供应商补给我们的钱，如破损赔偿/返利）：
    # 保存后镜像记一笔「其他收支 → 供应商补偿」负数行（ref_type=inbound_comp），冲减期间费用、计入报表净利。
    # 不冲减货款/应付合计，也不影响批次成本（FIFO）。
    compensation: Mapped[float] = mapped_column(Float, default=0.0)
    # 采购退货（退给供应商）：数量 / 金额记**负数**，库存按 FIFO 出库（见 services.create_purchase_return）。
    # 复用入库表是为了让报表的「采购」天然按加法净额，不用到处加减项；退货单本身不再进待付款账单。
    is_return: Mapped[bool] = mapped_column(Boolean, default=False)
    return_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 退货对应的原入库单 id
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    product: Mapped[Product] = relationship()


class Outbound(Base):
    """出库/销售单。一个订单可含多行商品，并自动结转关联商品(包装材料)与固定费用。"""

    __tablename__ = "outbounds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), index=True)
    import_group: Mapped[str] = mapped_column(String(32), index=True, default="")  # 批量导入批次号，空=单条
    # 平台订单号（京东 POP 店 orderId）：定时导入按它去重（重跑不重复建单），
    # 订单状态回撤（已出库 → 已取消）时也按它找回原单做红冲。空 = 非平台单（手动/聚水潭走备注单号）。
    external_no: Mapped[str] = mapped_column(String(64), index=True, default="")
    pack_rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 命中的一单多货规则ID
    pack_rule_name: Mapped[str] = mapped_column(String(255), default="")  # 规则名快照（规则改动不影响历史）
    customer: Mapped[str] = mapped_column(String(64), default="")
    operator: Mapped[str] = mapped_column(String(32), default="")
    date: Mapped[str] = mapped_column(String(10), index=True)
    remark: Mapped[str] = mapped_column(String(255), default="")
    total_amount: Mapped[float] = mapped_column(Float, default=0.0)  # 销售收入（商品原价）
    # 金额调整（给客户抹零/凑整）：正=加收，负=抹零。实收金额 = total_amount + adjust_amount；
    # 商品成本（total_cogs）不受影响，差额自动记一笔「金额调整」的其他收支（见 services.create_outbound）
    adjust_amount: Mapped[float] = mapped_column(Float, default=0.0)
    total_cogs: Mapped[float] = mapped_column(Float, default=0.0)  # 商品成本+包装材料成本
    total_fee: Mapped[float] = mapped_column(Float, default=0.0)  # 人工/打包等固定费用
    # 客户随货款一起付给我们的关联结算（包材/人工/快递费）——「实收金额」口径：
    #   实收金额 = total_amount + adjust_amount + settle_income
    # 关联结算成本本来就在 total_cogs 里（毛利被它扣掉），这部分是客户代付回来的钱，
    # 所以收入侧也要计一笔，包材/快递才不至于把毛利吃成负数。
    # settle_cats 记录客户承担了哪几类：material / labor / express（逗号分隔；空 = 不计入，旧口径）。
    settle_income: Mapped[float] = mapped_column(Float, default=0.0)
    settle_cats: Mapped[str] = mapped_column(String(64), default="")
    # 芳谊放单仓「刷单结算」（口径见 app/brush.py）：
    #   brush_cost=我刷这单的成本（导入确认时手填）；brush_fee=本单结算用的「快递+包装固定费」
    #   （0=用系统自动值，用户可覆盖）；brush_auto_fee=出库时系统自动算出的快递+包装费快照（用于还原覆盖差额）。
    # 非放单仓订单三列都是 0，对利润无影响。
    brush_cost: Mapped[float] = mapped_column(Float, default=0.0)
    brush_fee: Mapped[float] = mapped_column(Float, default=0.0)
    brush_auto_fee: Mapped[float] = mapped_column(Float, default=0.0)
    # 付款状态：paid 已付款/已回款（默认，整单进报表）/ unpaid 待付款（未回款，整单先进待付款账单，不进报表）
    pay_status: Mapped[str] = mapped_column(String(8), default="paid")
    paid_at: Mapped[str] = mapped_column(String(10), default="")
    # 销售退货单（红冲单）：金额/数量/成本都是负数，库存按原单结转成本回补（见 services.create_sales_return）。
    # 复用出库表是为了让报表的收入/成本/商品明细直接按加法净额，不用到处改口径。
    is_return: Mapped[bool] = mapped_column(Boolean, default=False)
    return_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 退货对应的原出库单 id
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    lines: Mapped[list["OutboundLine"]] = relationship(
        back_populates="outbound", cascade="all, delete-orphan"
    )


class OutboundLine(Base):
    """出库单行。line_type: sale=销售商品, pack=关联结算的包装材料。
    sale_product_id：pack 行所属的销售商品（小类）ID，用于打包人工+耗材按销售商品组合统计；sale 行为空。"""

    __tablename__ = "outbound_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    outbound_id: Mapped[int] = mapped_column(ForeignKey("outbounds.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    line_type: Mapped[str] = mapped_column(String(8), default="sale")  # sale / pack
    sale_product_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # pack 行所属销售商品 ID
    spec: Mapped[str] = mapped_column(String(64), default="")  # 销售行规格来源，如 每件2斤 / 每件1单
    unit: Mapped[str] = mapped_column(String(32))
    quantity: Mapped[float] = mapped_column(Float)
    quantity_base: Mapped[float] = mapped_column(Float)
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    cogs: Mapped[float] = mapped_column(Float, default=0.0)  # 该行成本
    gross_sales: Mapped[float] = mapped_column(Float, default=0.0)  # 扣点前销售金额（原始金额，未扣店铺扣点）
    pack_fee: Mapped[float] = mapped_column(Float, default=0.0)  # 该行固定费用(sale 行)
    # True = 订单商品自带的按单人工打包结算行（product_id 指向该订单商品，统计名「商品名+打包」，计工作量与人工费）
    is_labor: Mapped[bool] = mapped_column(Boolean, default=False)
    # 代发（订单商品未关联库存大类）：不扣任何库存，只记代发数量与代发成本
    is_dropship: Mapped[bool] = mapped_column(Boolean, default=False)
    # 退货行专用：指向被冲减的原销售行 id（累计已退数量按它校验，见 services.create_sales_return）
    src_line_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    outbound: Mapped[Outbound] = relationship(back_populates="lines")
    product: Mapped[Product] = relationship()


class DropshipBill(Base):
    """代发应付账单（待付款 → 代发页签的数据源）。

    出库单里命中「代发商品」（订单小类没关联库存大类 stock_links）的销售行，按「商品 × 规格」
    自动生成一条：金额 = 该行代发成本 cogs = 成本单价(每基础单位) × 基础数量。

    口径说明：代发成本本来就已计入该出库单的结转成本（OutboundLine.cogs / Outbound.total_cogs，
    报表毛利口径不变），这张表只是把「要付给代发方的钱」登记成待付款项，方便按规格核对付款；
    因此它不参与报表的期间费用聚合。付款状态独立于出库单（出库单的 pay_status 是客户回款）。
    随出库单同步：改日期/操作员跟着改，删单级联删除。
    """

    __tablename__ = "dropship_bills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    outbound_id: Mapped[int] = mapped_column(ForeignKey("outbounds.id"), index=True)
    outbound_code: Mapped[str] = mapped_column(String(32), default="")
    date: Mapped[str] = mapped_column(String(10), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    product_name: Mapped[str] = mapped_column(String(128), default="")  # 下单时的商品名快照
    spec: Mapped[str] = mapped_column(String(64), default="")  # 规格（每件2斤 等；空=无规格）
    unit: Mapped[str] = mapped_column(String(32), default="")
    base_unit: Mapped[str] = mapped_column(String(32), default="")  # 基础单位快照（成本单价按它计）
    quantity: Mapped[float] = mapped_column(Float, default=0.0)  # 单量（按下单单位）
    quantity_base: Mapped[float] = mapped_column(Float, default=0.0)  # 折算基础单位数量
    unit_cost: Mapped[float] = mapped_column(Float, default=0.0)  # 成本单价（每基础单位）
    amount: Mapped[float] = mapped_column(Float, default=0.0)  # 应付金额 = 单价 × 量（= 该行 cogs）
    sale_price: Mapped[float] = mapped_column(Float, default=0.0)  # 销售单价（核对参考，不计入应付）
    sale_amount: Mapped[float] = mapped_column(Float, default=0.0)  # 销售金额（核对参考）
    operator: Mapped[str] = mapped_column(String(32), default="")
    pay_status: Mapped[str] = mapped_column(String(8), default="unpaid")  # unpaid 待付代发方 / paid 已付
    paid_at: Mapped[str] = mapped_column(String(10), default="")  # 标记已支付那天（YYYY-MM-DD）
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class StockMovement(Base):
    """库存流水（源数据）。move_type: in / out / pack_out / adjust / avg / ucost。quantity_base 有符号。"""

    __tablename__ = "stock_movements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    move_type: Mapped[str] = mapped_column(String(16))
    quantity_base: Mapped[float] = mapped_column(Float)  # +入库 / -出库
    amount: Mapped[float] = mapped_column(Float, default=0.0)  # 入库金额 / 出库成本
    ref_type: Mapped[str] = mapped_column(String(16), default="")  # inbound / outbound / manual
    ref_id: Mapped[int] = mapped_column(Integer, nullable=True)
    # 出库行 id（仅出库产生的流水）：一行出库明细可能对应多条流水（订单商品关联多个库存商品），
    # 供 FIFO 成本重算精确回写到对应出库行；空 = 旧数据（按顺序一一对应）
    line_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # 指定批次成本：True = 本次出库优先消耗「最新入库批次」，而不是先进先出。
    # 用于「货款回收」这种买这批、卖这批的场景，保证该单成本/净利与录入时的入库成本一致。
    cost_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    # 盘点原因分类（仅 move_type='adjust' 有意义）：
    # - real_loss       : 真实损耗 / 腐烂报废 / 次品转出（计入月度盘点损益结转）
    # - book_correction : 账务纠错 / 漏入库 / 期初校正（仅修正库存数量，永不进利润表）
    # - fresh_daily     : 鲜货现采自动日清盘点（盘亏计入真实损耗，盘盈视作漏入库纠错不进利润）
    # - ""              : 历史未分类旧记录（默认不参与月度结转，避免漏入库历史盘盈污染利润）
    adjust_reason: Mapped[str] = mapped_column(String(24), default="", index=True)
    date: Mapped[str] = mapped_column(String(10), index=True)
    operator: Mapped[str] = mapped_column(String(32), default="")
    remark: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    product: Mapped[Product] = relationship()


class FinanceRecord(Base):
    """财务流水。type: income/expense；category: 销售收入/采购支出/包装耗材/人工打包费/其他。"""

    __tablename__ = "finance_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(8))  # income / expense
    category: Mapped[str] = mapped_column(String(32))
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True)
    amount: Mapped[float] = mapped_column(Float)  # 正数
    date: Mapped[str] = mapped_column(String(10), index=True)
    operator: Mapped[str] = mapped_column(String(32), default="")
    remark: Mapped[str] = mapped_column(String(255), default="")
    ref_type: Mapped[str] = mapped_column(String(16), default="")
    ref_id: Mapped[int] = mapped_column(Integer, nullable=True)
    # 付款状态：由来源单据（入库/出库/其他收支）带过来，或有手动记账时自己设
    pay_status: Mapped[str] = mapped_column(String(8), default="paid")
    paid_at: Mapped[str] = mapped_column(String(10), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    product: Mapped[Product | None] = relationship()


class OtherExpense(Base):
    """其他收支：仓库/经营中发生的零散支出（网线费、安装费、机器费、样品费等）。

    独立于 FinanceRecord（财务流水）：这里只按「费用类型 + 日期」记账，用于经营分析页的
    按日/按月/按类型统计；财务报表把它并入「期间费用」，从毛利中扣减得到净利。
    """

    __tablename__ = "other_expenses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(32), index=True)  # 费用类型：网线费/安装费/机器费/样品费…
    amount: Mapped[float] = mapped_column(Float, default=0.0)  # 入账金额（元，正数；已含手续费）
    fee: Mapped[float] = mapped_column(Float, default=0.0)  # 其中转账手续费（元，仅备查，已算进 amount）
    date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    remark: Mapped[str] = mapped_column(String(255), default="")
    operator: Mapped[str] = mapped_column(String(32), default="")
    # 付款状态：paid 已付款（默认，直接进报表）/ unpaid 待付款（先进「待付款账单」）
    pay_status: Mapped[str] = mapped_column(String(8), default="paid")
    paid_at: Mapped[str] = mapped_column(String(10), default="")
    # 来源单据（入库/出库的金额调整自动生成的开支）：单据删除/改日期时同步维护
    ref_type: Mapped[str] = mapped_column(String(16), default="")  # inbound / outbound / ""（手工登记）
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class User(Base):
    """系统用户（业务员）。业务员使用 SSH 指纹（Ed25519 私钥）登录；
    管理员账号保留密码用于引导登录。不开放注册，由管理员在密钥管理页创建。"""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), default="")  # 空串=仅密钥登录
    name: Mapped[str] = mapped_column(String(64), default="")  # 业务员姓名
    role: Mapped[str] = mapped_column(String(16), default="user")  # admin / user
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    public_key: Mapped[str | None] = mapped_column(String(512), nullable=True)  # OpenSSH 公钥
    fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)  # SHA256 指纹
    key_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class PackRule(Base):
    """一单多货合并打包规则（多货打包）。区别于一单一货的 pack_items/pack_fee。

    name 为组合标识(如 '七彩土豆3斤*1,京鲜生七彩花生1斤*1')；
    items 为组合条目列表 [{product_id, name, quantity}]（product_id 可空=未关联订单商品）：
    - box_type 纸箱型号(如 '7号+8号')
    - labor_price 工人单价(元/单，可空)
    - box_ratio 箱单比(默认 1)
    - remark 备注
    """

    __tablename__ = "pack_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    items: Mapped[list] = mapped_column(JSON, default=list)
    box_type: Mapped[str] = mapped_column(String(64), default="")
    box_items: Mapped[list] = mapped_column(JSON, default=list)  # [{product_id,name,quantity}] 箱型号关联的包材纸箱
    labor_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    box_ratio: Mapped[float] = mapped_column(Float, default=1.0)
    remark: Mapped[str] = mapped_column(String(255), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class CodeMapping(Base):
    """外部单据商品编码 → 系统商品 的关联（如聚水潭商品名称）。"""

    __tablename__ = "code_mappings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(32), default="jushuitan", index=True)
    external_code: Mapped[str] = mapped_column(String(128), index=True)
    external_name: Mapped[str] = mapped_column(String(255), default="")
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True)
    auto_score: Mapped[float] = mapped_column(Float, default=0.0)  # 自动匹配得分
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    product: Mapped[Product | None] = relationship()


class Deduction(Base):
    """扣点规则：按商品类别设置入库扣点百分比。

    批量导入→入库 解析「进货单价」时，若商品类别命中规则，
    实际入库单价 = 原单价 × (1 - percent/100)，直接以折算价作为入库成本。
    """

    __tablename__ = "deductions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # 商品类别，与 Product.category 精确匹配
    percent: Mapped[float] = mapped_column(Float, default=0.0)  # 扣点百分比 0~99.99，如 7 表示 7%
    remark: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class WarehouseProduct(Base):
    """入仓品：按「袋」采购的备货商品（半加工等），与库存商品(Product)解耦。

    采购价、运费均以「袋」为单位（每袋采购价 / 每袋运费）；运费暂留空，后续在系统维护。
    用于「入仓」台账与入仓成本核算（入仓成本 = 数量 × (采购价 + 运费)）。
    """

    __tablename__ = "warehouse_products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), index=True)  # 入仓品名称
    category: Mapped[str] = mapped_column(String(64), default="")  # 类目，如 半加工叶梅
    sku: Mapped[str] = mapped_column(String(64), default="")  # SKU
    barcode: Mapped[str] = mapped_column(String(64), default="")  # 69 码
    box_spec: Mapped[float] = mapped_column(Float, default=0.0)  # 箱规（袋/箱）
    purchase_price: Mapped[float] = mapped_column(Float, default=0.0)  # 采购价（元/袋）＝给「我」的收入单价
    freight: Mapped[float] = mapped_column(Float, default=0.0)  # 运费（元/袋），暂空待维护
    # 固定成本（元/袋）：每袋（每单）的打包费、不好量化的包材或额外费用。
    # 只用在成本口径（对外 /api/open/sku-costs 的包材部分），不改入仓记录的毛利计算。
    fixed_cost: Mapped[float] = mapped_column(Float, default=0.0)
    stock_product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id"), nullable=True, index=True
    )  # 关联的库存商品（成本按库存管理的均价/参考成本计算）
    # 每袋**数量**（按「关联库存商品」的默认单位计，成本口径）：每袋商品成本 = 本值 × 库存单位成本。
    # 例：关联「冻干七彩花生（瓶，12.5 元/瓶）」时填 1 = 每袋 1 瓶 → 12.50 元/袋。
    # 注意它同时被当作「净重」使用的前提是库存单位本身按重量计（公斤/斤/克），
    # 瓶/个 这类计数单位不算重量 —— 那种情况用下面的 bag_net_weight 单独维护净重。
    bag_weight: Mapped[float] = mapped_column(Float, default=0.0)
    # 每袋净重（**重量统计口径**，与上面的「数量」是两回事）：报表「商品销售明细 → 重量(kg)」按
    # 袋数 × 本值 计算。例：花生按瓶入、每瓶 228g → bag_net_weight=228、bag_net_unit="克"。
    # 留空（0）时回退按 bag_weight × 库存默认单位折算（公斤/斤/克 才有意义）。
    bag_net_weight: Mapped[float] = mapped_column(Float, default=0.0)
    bag_net_unit: Mapped[str] = mapped_column(String(8), default="克")  # 每袋净重单位：克/两/斤/公斤
    # 代发成本（元/袋）：**不关联库存商品**时直接手填的每袋商品成本（本仓不持有该商品库存，
    # 成本无从按库存均价推算，只能手填）。关联了库存商品时忽略此值，成本按 净重 × 库存单位成本 算。
    dropship_cost: Mapped[float] = mapped_column(Float, default=0.0)
    shelf_life: Mapped[str] = mapped_column(String(32), default="")  # 保质期，如 半年/一年
    remark: Mapped[str] = mapped_column(String(255), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # 关联结算（随货包材）：**每袋**入仓品配套消耗的包材清单 [{product_id, quantity, unit}]。
    # 入仓时按「每袋用量 × 入仓袋数」结算：扣减包材库存并计入入仓成本（口径同出库的 pack_items）。
    pack_items: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class WarehouseIn(Base):
    """入仓记录：某入仓品入库数量与成本（按袋）。

    amount = 数量 × (采购价 + 运费)；采购价/运费均为快照，后续可在系统单独维护。
    可按「采购单号 + 配送中心」保留入仓明细，供导入《入仓配送明细》常温贴单使用。
    pack_items / pack_cost：入仓时按入仓品「关联结算（随货包材）」结算出来的包材明细快照与成本合计，
    计入毛利（毛利 = 收入 − 商品成本 − 运费 − 包材成本），并同步扣减包材库存。
    """

    __tablename__ = "warehouse_ins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), index=True)  # 入仓单号 RC{date}-NNN
    product_id: Mapped[int | None] = mapped_column(
        ForeignKey("warehouse_products.id"), nullable=True, index=True
    )  # 关联入仓品（可空，导入未匹配时留空）
    product_name: Mapped[str] = mapped_column(String(128), default="")  # 名称快照
    category: Mapped[str] = mapped_column(String(64), default="")
    unit: Mapped[str] = mapped_column(String(16), default="袋")
    purchase_no: Mapped[str] = mapped_column(String(64), default="")  # 采购单号
    center: Mapped[str] = mapped_column(String(64), default="")  # 配送中心
    quantity: Mapped[float] = mapped_column(Float, default=0.0)  # 数量（袋）
    box_count: Mapped[float] = mapped_column(Float, default=0.0)  # 箱数
    box_spec: Mapped[float] = mapped_column(Float, default=0.0)  # 箱规（袋/箱）
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)  # 采购价（元/袋）＝收入单价（扣点前）
    deduction_percent: Mapped[float] = mapped_column(Float, default=0.0)  # 采购价扣点%快照
    freight: Mapped[float] = mapped_column(Float, default=0.0)  # 运费（元/袋）
    # 运费来源：'' = 按入仓品资料的「每袋运费」；'actual' = 按运输账单（运输转运费）里该采购单的
    # 实际结算金额重算过（见 routers/warehouse_in.py 的 /freight/apply）
    freight_source: Mapped[str] = mapped_column(String(16), default="")
    # 成本口径：收入 = 数量×采购价；商品成本 = 数量×每袋净重×库存单位成本；运费 = 数量×运费单价
    stock_product_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 关联库存商品
    bag_weight: Mapped[float] = mapped_column(Float, default=0.0)  # 每袋净重快照（基础单位）
    unit_cost: Mapped[float] = mapped_column(Float, default=0.0)  # 库存单位成本快照（元/基础单位）
    # 每袋商品成本（元/袋）快照：关联库存商品时 = 净重 × 单位成本；未关联（代发）时取入仓品的「代发成本」。
    # 商品成本 cogs = 数量 × bag_cost，成本口径集中在这一个值上（老数据为 0，读取时回退按净重×单位成本算）。
    bag_cost: Mapped[float] = mapped_column(Float, default=0.0)
    cogs: Mapped[float] = mapped_column(Float, default=0.0)  # 商品成本
    amount: Mapped[float] = mapped_column(Float, default=0.0)  # 收入合计（=数量×采购价）
    freight_total: Mapped[float] = mapped_column(Float, default=0.0)  # 运费合计
    # 随货包材结算快照 + 成本：pack_items=[{product_id,name,unit,quantity,quantity_base,cost}]，pack_cost 为合计
    pack_items: Mapped[list] = mapped_column(JSON, default=list)
    pack_cost: Mapped[float] = mapped_column(Float, default=0.0)
    # 固定成本（元/袋）+ 合计：入仓时从入仓品资料快照下来（每袋打包费 / 难量化包材 / 额外费用）。
    # 老记录默认 0 → 口径不变；只有新建 / 编辑过的记录才带上。
    fixed_cost: Mapped[float] = mapped_column(Float, default=0.0)
    fixed_total: Mapped[float] = mapped_column(Float, default=0.0)
    profit: Mapped[float] = mapped_column(Float, default=0.0)  # 毛利 = 收入 - 商品成本 - 运费 - 包材成本 - 固定成本
    date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    operator: Mapped[str] = mapped_column(String(32), default="")
    remark: Mapped[str] = mapped_column(String(255), default="")
    import_group: Mapped[str] = mapped_column(String(32), default="")  # 导入批次号，空=手动
    # 付款状态：paid 已付款（默认）/ unpaid 待付款（先进「待付款账单」）
    pay_status: Mapped[str] = mapped_column(String(8), default="paid")
    paid_at: Mapped[str] = mapped_column(String(10), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    product: Mapped[WarehouseProduct | None] = relationship()


class AiMemory(Base):
    """AI 识别记忆：用户在补充说明里给出的「别名 / 换算口径」，之后每次识别自动带上。

    例：「京东箱子就是纸箱：京东8号->8号纸箱」「清芹就是水果西芹」
        「一件清芹就是13公斤水果西芹」（装箱换算）
    只记"规则型"的句子（含 就是 / -> / → / 统一叫 等，或 一件X=13公斤 这类装箱换算），
    不记普通的业务描述（如"今天入库100斤木耳25一斤"），避免把流水描述当规则。
    """

    __tablename__ = "ai_memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String(500), default="")               # 记忆原文（用户怎么说就怎么记）
    norm: Mapped[str] = mapped_column(String(500), default="", unique=True, index=True)  # 去空白/大小写的去重键
    kind: Mapped[str] = mapped_column(String(16), default="alias")           # alias 别名 / unit 装箱换算 / other
    source: Mapped[str] = mapped_column(String(16), default="image")         # image / text / hint / manual
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class WechatIngestBatch(Base):
    """微信群消息推送批次（存在默认主库，跨分仓共享，用于幂等去重与排查日志）。"""

    __tablename__ = "wechat_ingest_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    group_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    group_name: Mapped[str] = mapped_column(String(128), default="")
    min_seq: Mapped[str] = mapped_column(String(64), default="")
    max_seq: Mapped[str] = mapped_column(String(64), default="")
    msg_count: Mapped[int] = mapped_column(Integer, default=0)
    img_count: Mapped[int] = mapped_column(Integer, default=0)
    messages_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)  # queued/processing/todo_created/ignored/error
    ai_reason: Mapped[str] = mapped_column(String(500), default="")
    error: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class WechatTodo(Base):
    """微信群自动识别出的包材/货品入库待办（存在默认主库，确认时按 warehouse_key 写入对应分仓）。"""

    __tablename__ = "wechat_todos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(Integer, default=0, index=True)
    group_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    group_name: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending/auto_confirmed/confirmed/ignored
    todo_kind: Mapped[str] = mapped_column(String(16), default="inbound", index=True)  # inbound/ledger/mixed
    warehouse_key: Mapped[str] = mapped_column(String(64), default="aosidi")
    warehouse_reason: Mapped[str] = mapped_column(String(255), default="")
    title: Mapped[str] = mapped_column(String(255), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    ai_reason: Mapped[str] = mapped_column(String(500), default="")
    draft_json: Mapped[str] = mapped_column(Text, default="{}")
    attachments_json: Mapped[str] = mapped_column(Text, default="[]")
    confirmed_inbound_ids: Mapped[str] = mapped_column(String(255), default="")
    confirmed_ledger_ids: Mapped[str] = mapped_column(String(255), default="")
    confirmed_by: Mapped[str] = mapped_column(String(32), default="")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    auto_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    review_json: Mapped[str] = mapped_column(Text, default="")
    rejected_by: Mapped[str] = mapped_column(String(32), default="")
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reject_reason: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class AiReviewRecord(Base):
    """工作台 AI 识别多轮评审与自动入库留痕记录（存在默认主库，跨分仓共享，支持驳回重判）。"""

    __tablename__ = "ai_review_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(24), default="ai_image", index=True)  # ai_text / ai_image
    warehouse_key: Mapped[str] = mapped_column(String(64), default="aosidi", index=True)
    status: Mapped[str] = mapped_column(String(20), default="need_review", index=True)  # auto_confirmed / need_review / rejected
    title: Mapped[str] = mapped_column(String(255), default="")
    input_text: Mapped[str] = mapped_column(Text, default="")
    image_url: Mapped[str] = mapped_column(String(255), default="")
    draft_json: Mapped[str] = mapped_column(Text, default="{}")
    review_json: Mapped[str] = mapped_column(Text, default="{}")
    inbound_ids: Mapped[str] = mapped_column(String(255), default="")
    operator: Mapped[str] = mapped_column(String(32), default="")
    rejected_by: Mapped[str] = mapped_column(String(32), default="")
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reject_reason: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class ReconcileJob(Base):
    """代发单据核对任务：上传后在后台提取 + 比对，结果落库，用户可离开页面稍后回来查看。"""

    __tablename__ = "reconcile_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filename: Mapped[str] = mapped_column(String(255), default="")
    file_path: Mapped[str] = mapped_column(String(512), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending/processing/done/failed
    params_json: Mapped[str] = mapped_column(Text, default="{}")  # text/date_from/date_to
    doc_rows_json: Mapped[str] = mapped_column(Text, default="")  # 提取出的单据明细（重新核对不再调 AI）
    result_json: Mapped[str] = mapped_column(Text, default="")
    summary_json: Mapped[str] = mapped_column(Text, default="")  # 列表用的小摘要
    error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LedgerEntry(Base):
    """中央轻量管理账（存在默认中央库，跨分仓共享，含公司总部维度）。

    6 种会计性质（nature），彻底取代靠字符串猜和用负数存收入：
    - period_expense : 当期期间费用（直接进发生月利润表）
    - amortize       : 跨期待摊费用（按 amort_start_month ~ amort_end_month 按月均摊进利润表）
    - asset_transfer : 押金 / 预付 / 广告费充值 / 内部划转（绝不进利润表，只反映在余额/预付区）
    - labor_settle   : 分仓打包人工实发核销（指定 warehouse_key + settle_month，仅 实发 - 预估 差额进利润）
    - express_settle : 月结快递实付核销（指定 settle_month，与京东快递 SKU 回冲配合，仅 实付 - 预估 差额进利润）
    - defect_recovery: 残次品/尾货变现及其他非销售收入（免填重量/单价，与盘点损耗对冲）
    """

    __tablename__ = "ledger_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    direction: Mapped[str] = mapped_column(String(8), default="expense", index=True)  # expense / income
    nature: Mapped[str] = mapped_column(String(24), default="period_expense", index=True)
    category: Mapped[str] = mapped_column(String(64), default="", index=True)
    amount: Mapped[float] = mapped_column(Float, default=0.0)  # 恒为正数（元）
    fee: Mapped[float] = mapped_column(Float, default=0.0)  # 其中转账手续费（元，备查或单独统计）
    scope_type: Mapped[str] = mapped_column(String(16), default="warehouse", index=True)  # warehouse / hq
    warehouse_key: Mapped[str] = mapped_column(String(64), default="hq", index=True)  # 具体分仓 key 或 "hq"
    amort_start_month: Mapped[str] = mapped_column(String(7), default="")  # YYYY-MM
    amort_end_month: Mapped[str] = mapped_column(String(7), default="")  # YYYY-MM
    settle_month: Mapped[str] = mapped_column(String(7), default="", index=True)  # YYYY-MM（核销归属月）
    pay_status: Mapped[str] = mapped_column(String(8), default="paid", index=True)  # paid / unpaid
    paid_at: Mapped[str] = mapped_column(String(10), default="")
    ref_product_name: Mapped[str] = mapped_column(String(128), default="")  # 残次品/赔付/采购关联品名
    ref_product_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 关联分仓商品 id（选填，用于同步商品成本）
    quantity: Mapped[float] = mapped_column(Float, default=0.0)  # 采购数量（选填，0=未填）
    unit: Mapped[str] = mapped_column(String(32), default="")  # 采购单位（选填，如 公斤/斤/个）
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)  # 采购单价（元/所选单位，选填）
    sync_product_cost: Mapped[bool] = mapped_column(Boolean, default=False)  # 是否已将本次采购单价同步更新商品成本
    counterparty: Mapped[str] = mapped_column(String(128), default="")  # 收付款方/供应商/平台
    remark: Mapped[str] = mapped_column(String(500), default="")
    attachments_json: Mapped[str] = mapped_column(Text, default="[]")
    source: Mapped[str] = mapped_column(String(24), default="manual", index=True)  # manual/ai_chat/wechat/migrated/auto_sync
    sync_key: Mapped[str] = mapped_column(String(128), default="", index=True)  # 业务单据同步幂等键（如 inbound:wh01:123）
    legacy_wh_key: Mapped[str] = mapped_column(String(64), default="", index=True)
    legacy_oe_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    operator: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class ExpressBillBatch(Base):
    """京东物流月结账单导入批次（中央库）：支持同月多主体/多科目并存（收派服务费 / 运输转运费 / 仓储服务费）。"""

    __tablename__ = "express_bill_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    settle_month: Mapped[str] = mapped_column(String(7), index=True)  # YYYY-MM
    bill_no: Mapped[str] = mapped_column(String(64), default="", index=True)  # 京东结算单号 BR...（同单号重导幂等替换）
    bill_type: Mapped[str] = mapped_column(String(24), default="delivery", index=True)  # delivery/transfer/storage/generic
    subject_name: Mapped[str] = mapped_column(String(128), default="")  # 费用科目原文：收派服务费/运输转运费-冷链TC/仓储服务费-通用
    customer_name: Mapped[str] = mapped_column(String(128), default="")  # 账单客户名称（如：示例商贸有限公司-010K0000001）
    carrier: Mapped[str] = mapped_column(String(64), default="京东快递")
    filename: Mapped[str] = mapped_column(String(255), default="")
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    matched_count: Mapped[int] = mapped_column(Integer, default=0)
    total_actual: Mapped[float] = mapped_column(Float, default=0.0)       # 账单实付合计
    matched_actual: Mapped[float] = mapped_column(Float, default=0.0)     # 成功归属到 SKU/单据的实付
    unmatched_actual: Mapped[float] = mapped_column(Float, default=0.0)   # 未归属余量（归总部或待补仓数据）
    system_estimated: Mapped[float] = mapped_column(Float, default=0.0)   # 对应口径的系统预估运费（按单据匹配）
    diff_amount: Mapped[float] = mapped_column(Float, default=0.0)        # 本批次估实差额 = total_actual - system_estimated
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)  # active / archived
    remark: Mapped[str] = mapped_column(String(500), default="")
    operator: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class ExpressBillItem(Base):
    """京东物流月结账单回冲明细行（归属到运单/采购单/SKU/分仓）。"""

    __tablename__ = "express_bill_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("express_bill_batches.id"), index=True)
    settle_month: Mapped[str] = mapped_column(String(7), index=True)  # YYYY-MM
    waybill_no: Mapped[str] = mapped_column(String(64), default="", index=True)
    purchase_no: Mapped[str] = mapped_column(String(64), default="", index=True)  # 运输转运费匹配的入仓采购单号
    sku_code: Mapped[str] = mapped_column(String(128), default="", index=True)
    product_name: Mapped[str] = mapped_column(String(128), default="")
    fee_type: Mapped[str] = mapped_column(String(64), default="")  # 费用类型：生鲜特惠运费/冷链TC转运费/TC集货仓存储费…
    sender: Mapped[str] = mapped_column(String(64), default="")    # 寄件人（未匹配归因用，如 生鲜产地仓干货）
    warehouse_key: Mapped[str] = mapped_column(String(64), default="hq", index=True)  # 匹配到的分仓或 hq
    outbound_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    outbound_code: Mapped[str] = mapped_column(String(32), default="")
    actual_fee: Mapped[float] = mapped_column(Float, default=0.0)      # 账单实付运费（含附加费）
    estimated_fee: Mapped[float] = mapped_column(Float, default=0.0)   # 对应系统估单快递费（按分摊）
    diff_fee: Mapped[float] = mapped_column(Float, default=0.0)        # actual - estimated
    match_method: Mapped[str] = mapped_column(String(24), default="unmatched")  # waybill/return_waybill/purchase_no/sku/unmatched
    remark: Mapped[str] = mapped_column(String(255), default="")


class StockLossClosure(Base):
    """月度库存盘点损益结转单（中央库）：把盘盈/盘亏净额正式结转进该月管理利润表，与残次品变现收入闭环。"""

    __tablename__ = "stock_loss_closures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    month: Mapped[str] = mapped_column(String(7), index=True)  # YYYY-MM
    warehouse_key: Mapped[str] = mapped_column(String(64), index=True)
    gain_value: Mapped[float] = mapped_column(Float, default=0.0)   # 盘盈入账价值（正数）
    loss_value: Mapped[float] = mapped_column(Float, default=0.0)   # 盘亏成本价值（正数）
    net_loss: Mapped[float] = mapped_column(Float, default=0.0)     # 净损耗 = loss_value - gain_value（正=净亏）
    gain_lines: Mapped[int] = mapped_column(Integer, default=0)
    loss_lines: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="closed", index=True)  # closed / void
    remark: Mapped[str] = mapped_column(String(255), default="")
    operator: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class AdAccountConfig(Base):
    """店铺广告账号配置（中央库）：可视化维护账号→分仓归属，取代缺失的 ad_account_wh.json 与硬编码列表。"""

    __tablename__ = "ad_account_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # 如 main / b / acct3 / offline
    label: Mapped[str] = mapped_column(String(128), default="")
    platform: Mapped[str] = mapped_column(String(32), default="jd")  # jd / taobao / douyin / offline
    warehouse_key: Mapped[str] = mapped_column(String(64), default="hq", index=True)  # 分仓 key 或 hq
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    remark: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class AdDailySpend(Base):
    """本地化按天广告消耗表（中央库）：统一承接 jdfenxi 同步（京准通/CPS）与手工/AI 录入的线下推广费。"""

    __tablename__ = "ad_daily_spends"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    account_key: Mapped[str] = mapped_column(String(64), default="", index=True)
    account_label: Mapped[str] = mapped_column(String(128), default="")
    platform: Mapped[str] = mapped_column(String(32), default="jd", index=True)
    channel: Mapped[str] = mapped_column(String(24), default="jzt", index=True)  # jzt / cps / offline / other
    warehouse_key: Mapped[str] = mapped_column(String(64), default="hq", index=True)
    sku_code: Mapped[str] = mapped_column(String(128), default="", index=True)  # 空=店级/公共推广
    sku_name: Mapped[str] = mapped_column(String(255), default="")
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    source: Mapped[str] = mapped_column(String(24), default="jdfenxi_sync")  # jdfenxi_sync / manual / ai
    remark: Mapped[str] = mapped_column(String(255), default="")
    operator: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class AdWalletSnapshot(Base):
    """广告账号余额快照（中央库）：从 jdfenxi 同步的每日充值/消耗/可用余额，供余额表秒查。"""

    __tablename__ = "ad_wallet_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    account_key: Mapped[str] = mapped_column(String(64), index=True)
    account_label: Mapped[str] = mapped_column(String(128), default="")
    warehouse_key: Mapped[str] = mapped_column(String(64), default="hq", index=True)
    recharge: Mapped[float] = mapped_column(Float, default=0.0)
    spend: Mapped[float] = mapped_column(Float, default=0.0)
    balance: Mapped[float] = mapped_column(Float, default=0.0)
    source: Mapped[str] = mapped_column(String(24), default="jdfenxi_sync")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class SystemTodo(Base):
    """通用系统/财务/库存待办（中央库）：供手动记待办及系统自动挂起核对项（如临时工资归类核对）。"""

    __tablename__ = "system_todos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(24), default="general", index=True)  # finance/stock/fresh/general
    priority: Mapped[str] = mapped_column(String(16), default="normal", index=True)   # high/normal/low
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)    # pending/done/ignored
    warehouse_key: Mapped[str] = mapped_column(String(64), default="hq", index=True)
    due_date: Mapped[str] = mapped_column(String(10), default="")
    link_page: Mapped[str] = mapped_column(String(64), default="")   # 快捷跳转页（如 ledger / fresh / stock）
    meta_json: Mapped[str] = mapped_column(Text, default="{}")
    source: Mapped[str] = mapped_column(String(24), default="manual", index=True)     # manual / system
    dedupe_key: Mapped[str] = mapped_column(String(128), default="", index=True)
    operator: Mapped[str] = mapped_column(String(32), default="")
    resolved_by: Mapped[str] = mapped_column(String(32), default="")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class FinanceMonthAdjust(Base):
    """月度财务存货人工估调（中央库）：可选记录月底大额囤货/去库存对解耦财务净利的 rough 估调额，零库存表依赖。"""

    __tablename__ = "finance_month_adjusts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    month: Mapped[str] = mapped_column(String(7), index=True)  # YYYY-MM
    warehouse_key: Mapped[str] = mapped_column(String(64), default="all", index=True)  # all 或具体分仓 key
    amount: Mapped[float] = mapped_column(Float, default=0.0)  # 有符号：正=月底库存增加(增利)，负=去库存(减利)
    remark: Mapped[str] = mapped_column(String(255), default="")
    operator: Mapped[str] = mapped_column(String(32), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class TaskQueueItem(Base):
    """持久化后台任务队列（中央库）：双通道串行处理单据写入(doc)与外部同步/重跑(sync)。"""

    __tablename__ = "task_queue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(16), default="doc", index=True)  # doc / sync
    task_type: Mapped[str] = mapped_column(String(48), default="api_call", index=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    summary: Mapped[str] = mapped_column(String(500), default="")
    warehouse_key: Mapped[str] = mapped_column(String(64), default="", index=True)
    warehouse_name: Mapped[str] = mapped_column(String(64), default="")
    operator: Mapped[str] = mapped_column(String(64), default="")
    user_id: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)  # queued/running/done/failed/cancelled
    step: Mapped[str] = mapped_column(String(255), default="")
    progress_current: Mapped[int] = mapped_column(Integer, default=0)
    progress_total: Mapped[int] = mapped_column(Integer, default=0)
    dedupe_key: Mapped[str] = mapped_column(String(128), default="", index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    result_message: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
