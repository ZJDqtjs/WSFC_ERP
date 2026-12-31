"""AI 智能录入：调用云端大模型，把用户口语拆分为 入库/出库 结构化参数。

- LLM 配置在 product_rules.json 的 llm 段（base_url / model）；api_key 等敏感项放在被忽略的 config.local.json
- 通过官方 openai 客户端调用（标准 OpenAI 兼容协议 /chat/completions），支持流式输出
- 大模型只负责"理解 + 抽取"，商品匹配与单位换算在服务端做（更快、更可靠），前端弹确认框核对
- 商品资料不给模型看，而是给它只读工具（search_products / get_product）：票据上只写品名
  （哈斯 + 规格 160-190）时，它自己查本仓资料再对上「哈斯牛油果大果」，而不是照抄名字新建重复商品。
  工具权限见 AI_TOOLS 上方注释（只读 / 白名单 / 分仓隔离 / 限次审计）
- 提速要点：采用流式返回（首 token 约 1~2 秒）；匹配与单位换算仍以服务端为准
"""
import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openai import OpenAI
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import ai_consensus as consensus_mod
from ..auth import get_current_user
from ..config import llm_config
from ..database import (
    DEFAULT_WAREHOUSE_KEY,
    current_warehouse_name,
    get_current_key,
    get_db,
    get_sessionmaker,
    get_warehouses,
)
from ..models import AiMemory, AiReviewRecord, Inbound, OtherExpense, Outbound, OutboundLine, Product, Unit, User
from ..services import build_order, get_or_create_express_product, pay_due
from .others import INCOME_PRESET_CATEGORIES, PRESET_CATEGORIES

router = APIRouter(prefix="/api/ai", tags=["ai"])
log = logging.getLogger("ai")

ROOT = Path(__file__).resolve().parent.parent.parent

# AI 票据图片保存目录（backend/data/uploads）：记录备注可引用 /uploads/xxx.jpg 预览
UPLOAD_DIR = ROOT / "data" / "uploads"

# 单位别名 -> 系统换算表里的标准名
UNIT_ALIASES = {
    "g": "克", "克": "克",
    "kg": "千克", "千克": "千克", "公斤": "公斤", "斤": "斤",
    "个": "个", "件": "件", "袋": "袋", "包": "包", "盒": "盒", "箱": "箱", "份": "份", "单": "单",
}

# 语言要求：本模型（blian_qwen35_plus / Qwen3 系）的 reasoning 通道是英文（实测提示词改不动），
# 所以改为要求它在正文里先写一段中文「思路」，用户看到的就是中文分析；另外再要求一次中文思考。
ZH_LANG_RULE = """

语言要求：无论用户使用什么语言，你必须用简体中文作答，上面要求的「思路」必须逐行使用简体中文书写。
最后再次强调：只输出「思路」（简体中文，3~6 行）和一个 JSON 对象，不要输出任何其他解释、前后缀或 markdown 代码块标记。"""

SYSTEM_PROMPT = """你是「企业台账系统」的自然语言录入解析器。用户会用口语描述入库（进货/采购/进仓/商品单独记运费）、出库（销售/卖出/发货）、盘点、或其他收支（日常开支/场租/水电/日用品/设备维修/其他收入），例如：
- 入库：今天入库了100斤木耳，25一斤
- 商品单独运费入库：我今天草莓番茄花了100运费（→ type="inbound"，草莓番茄 quantity=0, unit_price=0, freight=100）
- 出库：出库2单七彩土豆3斤，每单15元，客户叫张三
- 其他收支：今天花了300买碗筷，花了场租500（→ type="expense"，expenses 里拆成两笔）
- 二次转手 / 次货处理 / 货款回收：今天二次转手了40公斤红彩椒和黄彩椒的次货，总共卖出了410元（→ type="recovery"，记录 total_quantity=40、total_revenue=410 与两个商品，缺失的拆分和成本口径交由系统追问用户）
- 线下折让 / 价格优惠：张三那批土豆品相不好给优惠了50元（→ type="discount"）
- 赊欠结清 / 账单核销：今天给金米饭转了1000还欠款 / 结清金米饭的赊欠（→ type="pay_settle"）
- 混合多类业务：今天入库100斤土豆200元，顺便花了50买碗筷和300场租（→ type="multi"，actions 里分别放 inbound 和 expense）

处理要求：
1. 判断业务类型 type：
   - 入库 -> "inbound"：采购进货，**或者给某个具体库存商品单独记运费/装卸费/转账手续费**（如「今天草莓番茄花了100运费」「鲜紫土豆装卸费50」→ 属于该商品的零数量费用入库单，不要归到 expense！）；
   - 出库 -> "outbound"：常规销售/卖出/发货给客户；
   - 二次转手 / 次货处理 / 货款回收 -> "recovery"：明确提到「二次转手 / 转卖 / 处理次货 / 次品卖了 / 尾货处理 / 货款回收 / 现买现卖」，或者多个商品混在一起只给了总重量和总售价（如「转手了40公斤红彩椒和黄彩椒的次货，总共卖了410元」）。
     - **禁止瞎猜拆分**：如果用户只说了「40公斤红彩椒和黄彩椒总共卖410元」，**不要自己平分成 20/20**！把 `total_quantity: 40`、`total_revenue: 410` 写在顶层，`lines` 里列出 `红彩椒` 和 `黄彩椒`（各自未知的 `quantity` 填 0、`out_price` 填 0），`cost_mode` 留空字符串 `""`（只有用户明确说了「按均价 / 按批次 / 进价多少」时才填 `cost_mode`）。系统会自动弹出方案卡片追问用户！
   - 线下折让 / 价格优惠 -> "discount"：不退货、不动库存，只给客户减免/便宜/补差/折让一笔钱（如「土豆品相不好便宜了50」）；输出 `lines: [{ "product": "...", "discount_amount": 50, "qty": 0, "customer": "...", "remark": "..." }]`。
   - 赊欠结清 / 账单核销 -> "pay_settle"：还清/结清/支付之前的赊欠/待付款账单（如「给金米饭转了1000还欠款」「结清12月5号金米饭的赊欠」）；可先调用 `list_unpaid_bills` 查未付账单，输出 `keyword`（供应商/客户/单号关键词）、`pay_amount`（本次付款金额，没提填 0）、`fee`（转账手续费，没提填 0）、`bill_ids`（若能唯一定位则填对应 id 列表，否则留空由用户勾选）。
   - 盘点 -> "stocktake"：盘库/盘点库存/清点/实盘/校对库存。
     - stocktake（盘点）时：quantity 默认是「实盘数量」（盘点后的库存数），系统会按「实盘数 − 当前库存」换算成增减量去调整库存；unit 照写；unit_price 一律填 0；不需要供应商/客户。
     - 若用户说的是增减（「多了 100 个 / 少了 3 斤 / 盘盈 / 盘亏」），quantity 就填那个增减量，并在该行加 "rel": true。
     - 用户没提「盘点 / 盘库 / 实盘 / 结存」等词时，一律不要输出 stocktake（否则会凭空调整库存）。
   - 其他收支 -> "expense"：不涉及具体库存商品进出的日常开支或非销售收入，例如买碗筷/生活用品、场租/房租、水电费、网线费、安装费、机器费、设备维修、办公用品、餐饮费、工资、杂费、供应商补偿/返利/废品收入等。
     - **区分原则**：提到具体商品（如草莓番茄、鲜紫土豆等库存商品）的运费/装卸费/手续费 → `type="inbound"`（零数量费用入库单，用于计入该商品批次成本）；日常杂项开支（买碗筷、场租、水电、维修等）→ `type="expense"`。
   - 复合多类业务 -> "multi"：当用户**一句话里同时包含两种及以上不同业务**（例如既有采购入库、又有日常开支买碗筷/场租）时，输出 `"type": "multi"`，在 `"actions": [ ... ]` 里按顺序放每个子业务对象（每个子对象与单业务结构完全一致）。单一业务不要包进 multi。
2. 商品名称 product：输出用户提到的商品名称（原词即可，简洁，不要加多余说明）。
3. 数量、单位、单价：直接保留用户表述的数字与单位（如 quantity=100, unit="斤", unit_price=25），禁止自行换算单位、禁止改数字。
   - **商品单独记运费/装卸费/手续费（零数量费用入库单）**：没有采购数量时，`quantity` 必须填 `0`、`unit_price` 必须填 `0`，把费用金额填进对应的 `freight`（运费）/ `handling`（装卸费）/ `fee`（转账手续费）；禁止把运费金额填成 `unit_price` 或编造 `quantity=1`！
4. category 商品分类：逐条判断该商品属于哪一类，按以下四选一输出原词：
   - "库存商品"：采购入库/库存货品（如 木耳、佛手柑大果、七彩土豆）
   - "订单商品"：销售的小规格商品（如 佛手柑大果2个、七彩土豆3斤）
   - "包材"：包装材料（如 纸箱、泡沫箱、胶带、保鲜袋）
   - "人工"：打包人工/劳务（如 某某打包、人工打包费）
   无法判断时不输出该字段（省略）。
5. 日期 date：用户没说具体日期就用"今天"（今天的日期见用户消息），格式 YYYY-MM-DD。
   - 一句话里不同商品可能各有日期（如「8月17日入库木耳100斤，8月20日入库自封袋10丝37公斤」）：
     把各自的日期写进对应行的 date 字段；顶层 date 写其中出现最多（或最后一个）的日期。
   - 只有一个日期时只写顶层 date，行里不用重复写 date。
6. supplier（入库时的供应商）/ customer（出库时的客户）/ remark（备注）：有则提取，没有给空字符串。
7. 一句话可能包含多行/多个商品，lines 里逐行列出；单价统一理解为"每 unit 单位的金额"。
8. **付款状态（pay_status / paid_amount）**：
   - 若用户描述或补充说明里出现「赊欠 / 赊账 / 挂账 / 欠款 / 未付 / 未付款 / 待付 / 待付款 / 应付 / 月结 / 暂欠 / 未结 / 赊还」等字样 → `pay_status` 填 `"unpaid"`；
   - 若提到部分付款（如「先付300」「已付500欠200」「定金200」「预付300」「部分付款」）→ `pay_status` 填 `"partial"`，并填 `paid_amount`（已付金额数字）；
   - **默认规则**：只有在完全没有提到赊欠/未付/应付/部分付款、且用户未补充说明时，才默认 `"paid"`（可省略或填 `"paid"`）；
   - 不同行付款状态不同时可分别写在对应行的 `pay_status` / `paid_amount` 里；整单一致时写在顶层即可。
9. **入库附加费用与金额调整（只对 type="inbound" 输出，不要把它们当成商品放进 lines，也不要放进 charges）**：
   - `freight`：运费 / 物流费 / 快递费 / 送货费（≥0）；
   - `handling`：装卸费 / 搬运费 / 上下车费 / 过磅费（≥0）；
   - `fee`：转账手续费 / 手续费（≥0）；
   - `adjust_amount`：金额调整 / 抹零 / 优惠 / 折扣 / 凑整（**正=多付，负=少付/抹零/优惠**，如「抹零5元」「少收5元」填 `-5`）；
   - 明确属于某一行的费用写进该行，整单费用写在顶层即可；没有则省略。
10. **其他收支明细 expenses（只对 type="expense" 输出）**：一句话里有多笔开支/收入时逐笔列出，每项结构：
   `{ "kind": "expense" | "income", "category": "费用类型", "amount": 金额, "fee": 手续费, "date": "YYYY-MM-DD", "pay_status": "paid" | "unpaid", "remark": "事项说明" }`
   - `kind`：日常支出填 `"expense"`（默认）；供应商补偿/返利/赔偿/废品收入/利息等非销售收入填 `"income"`；
   - `category`：简洁的费用类型（≤12字），如 `场租`、`房租`、`水电费`、`网线费`、`安装费`、`机器费`、`样品费`、`设备维修`、`搬运费`、`办公用品`、`生活用品`、`餐饮费`、`工资`、`供应商补偿`、`返利`、`其他`（例：「花了300买碗筷」→ `category: "生活用品"`, `remark: "买碗筷"`；「花了场租500」→ `category: "场租"`, `remark: "场租"`）；
   - `amount`：金额正数（若支出含转账手续费，amount 为含手续费合计，fee 填其中手续费）；
   - `pay_status`：没提到赊欠/未付/待付/应付时默认 `"paid"`，收入恒为 `"paid"`。
11. charges 出库附加项（只对 type="outbound" 输出；入库/其他收支不要输出）：用户描述里除商品以外的费用项，
   如 包材（泡沫箱/保温袋/自封袋/冰袋/吸水纸/纸箱）、人工工时（工时/人工打包费）、运费（运费/快递费/邮费）、其他杂费。
   每项输出 { "name": "原词", "amount": 金额, "quantity": 数量, "unit": "单位", "for": "属于哪个商品（可省略）" }：
   - 只给了金额、说不好量化（工时、胶带这类）→ amount 填金额，quantity 填 0，unit 留空；
   - 同时给了数量与单价（如「泡沫箱 2 个 2 元」）→ quantity 填 2、unit 填「个」，amount 填该项总金额 4；
   - 「运费」按金额写进 charges（name 用「运费」）；
   - 商品货价（货价/货款/售价×数量）**不要**放进 charges；quantity 与 unit 只在确实提到数量时才填。
   - 用户用重量描述商品（「规格/g」「7000g」「3000克」这类）：quantity = 克数 ÷ 1000、unit 填「公斤」
     —— 例如「天麻大果 7000g」= quantity 7、unit 公斤（这是唯一允许的换算：系统里重量按公斤存）。
     商品名照用户说的写（如「天麻大果」），不要因为只有规格就编造商品名，也不要自己编 charges。
11. **优先匹配本仓已有商品**：你有工具可以查本仓商品资料（search_products / get_product）。
   - 用户说的名字与商品档案不一致、或你不确定时，**先调用工具查**，用查到的**原名**输出 product
     （不另起名字、不加空格、不简写、不写别名）；查到多个候选时按规格/重量/等级/用途挑最接近的那个
     （如「哈斯 160-190」→「哈斯牛油果大果」；「净重1.5公斤的礼盒」→「哈斯牛油果3斤礼盒」，1 公斤=2 斤）；
   - 查过资料、确实没有对应商品的，才照用户说的原样输出（那种会走「新建商品」流程）；
   - 查资料只允许用工具，不要凭空猜名字，也不要把工具返回的内容原样抄进 JSON。

输出格式：先用简体中文写 3~6 行「思路」，每行一句话，说明：判断的业务类型与付款状态、每条商品的数量与单位是怎么来的、准备匹配还是新建商品；
然后再另起一行输出一个 JSON 对象。除「思路」文字和这个 JSON 之外，不要输出任何其他内容（不要解释、不要前后缀、不要 markdown 代码块标记）。
JSON 要紧凑输出：单行、无缩进无换行、字段间不留多余空格；supplier/customer/remark 为空、或费用为 0 时省略该字段。
JSON 结构：
{
  "type": "inbound" | "outbound" | "stocktake" | "expense" | "recovery" | "discount" | "pay_settle" | "multi",
  "date": "YYYY-MM-DD",
  "supplier": "",
  "customer": "",
  "remark": "",
  "pay_status": "paid" | "partial" | "unpaid",
  "paid_amount": 0,
  "adjust_amount": 0,
  "freight": 0,
  "handling": 0,
  "fee": 0,
  "total_quantity": 0,
  "total_revenue": 0,
  "cost_mode": "",
  "keyword": "",
  "pay_amount": 0,
  "lines": [
    { "category": "库存商品", "product": "商品名称", "quantity": 100, "unit": "斤", "unit_price": 25, "date": "YYYY-MM-DD", "pay_status": "paid", "paid_amount": 0, "adjust_amount": 0, "freight": 0, "handling": 0, "fee": 0, "out_price": 0, "revenue": 0, "in_quantity": 0, "in_price": 0, "cost_mode": "", "cost_unit_price": 0, "discount_amount": 0 }
  ],
  "expenses": [
    { "kind": "expense", "category": "生活用品", "amount": 300, "fee": 0, "date": "YYYY-MM-DD", "pay_status": "paid", "remark": "买碗筷" }
  ],
  "actions": [],
  "charges": [
    { "name": "运费", "amount": 10.6 },
    { "name": "泡沫箱", "amount": 4, "quantity": 2, "unit": "个" },
    { "name": "工时", "amount": 2 }
  ]
}""" + ZH_LANG_RULE

IMAGE_SYSTEM_PROMPT = """你是「企业台账系统」的采购票据识别助手。用户会提供一张采购发票 / 送货单 / 销货单 / 出货结算表的图片，请从中提取信息。

处理要求：
1. 业务类型判断：**拿不准/没有任何出库特征时，一律按入库（type = "inbound"）识别** —— 本系统默认用图片录「采购入库」，出库情况很少：
   - 默认 → type = "inbound"：采购发票 / 送货单 / 进货单 / 进货或到货明细表（哪怕表头写「客户」「批次号」这类列、或来源是京东/平台，只要没有明确的销售特征就是入库），supplier 填票据上的供货来源；
   - 只有**明确**是 出货 / 销售 / 发货给客户 / 结算 / 代发（标题写了，或列名出现 泡沫箱/保温袋/胶带/工时/运费/货价 这类代发结算特征，或用户补充说明里说了）→ type = "outbound"，customer 填客户名；
   - 「库存盘点表 / 实盘单 / 结存表」（只有品名 + 实盘数量，没有单价/金额，或标题写着 盘点/实盘/结存/盘库）→ type = "stocktake"：quantity 取该行的实盘数量（系统会据此换算成增减量调整库存），unit 照写，unit_price 一律 0，不需要供应商；
   - 「其他收支 / 费用报销 / 日常开支票据」（水电费、房租/场租、维修费、网线费、办公/生活用品、非商品采购小票，或用户补充说明说记其他开支/费用）→ type = "expense"，把各笔开支/收入放进 `expenses` 数组（每项 `{ "kind": "expense"|"income", "category": "费用类型", "amount": 金额, "fee": 手续费, "date": "YYYY-MM-DD", "pay_status": "paid"|"unpaid", "remark": "说明" }`）；
   - 「商品单独运费/装卸费票据」（物流单/货运单且明确针对某个库存商品，如用户补充说「草莓番茄的运费」）→ type = "inbound"，该商品 `quantity: 0`、`unit_price: 0`，金额填进 `freight` / `handling` / `fee`；
   - 表里有「件数/毛重/皮重/标准净重/合计净重」这类列：quantity 取「合计净重」（或净重）那一列，unit 用表头写的单位（公斤/斤），unit_price 取「单价」列。
2. 逐条提取每条采购商品的：商品名称（product）、数量（quantity）、单位（unit，如 张/个/斤/公斤/袋/箱）、单价（unit_price，每单位的金额，保留小数）。
   - product 必须逐字照抄票据上的名称（保留括号、规格、编号等），不要改写、缩写、纠错，也不要自行补「干货」等字样；名称中不要插入空格。
   - quantity 取票据上直接列出的数量（如「数额」列）为准；若数量写成算式（如「2960-1500-1308=152」「2214-1587=627个」），取等号后面的结果作为 quantity。不要用「计算明细」里的算式重算；票据上没有单价的，unit_price 一律填 0，禁止拿明细里的数字当单价。
3. category 商品分类：逐条判断属于"库存商品"（货品/蔬菜/干货）、"包材"（纸箱/泡沫箱/胶带/包装袋等包装材料）、还是"人工"（打包劳务）；销售小规格的"订单商品"一般不出现，出现也按"库存商品"处理。无法判断时不输出该字段（省略）。
4. 用户消息里可能带「补充说明」：它优先级最高，用于纠正/解释图片内容（比如说明"京东箱子就是纸箱"，或给出「京东8号->8号纸箱」这类别名对应）。
   - 若补充说明给了对应关系，product 必须输出右边的正式名称，不要仍写图片上的别名。
   - 给的是举例时（如只给了「京东8号->8号纸箱」），请按同样规律套用到同类条目（京东四号→4号纸箱、京东11号→11号纸箱）。
5. supplier / customer：入库（默认）填 supplier（票据上的供货来源，如「京东」或卖方公司名）、customer 留空；只有 outbound 才填 customer、supplier 留空。两者不要同时填。
6. 日期 date：票据上若有日期就用它（格式 YYYY-MM-DD），没有就用"今天"（今天的日期见用户消息）。
   - 重点：对账单 / 汇总送货单常是「逐行单据日期」（每行第一列写着 2026-08-17、2026-08-25……），
     必须把每一行的单据日期写进该行 lines 的 date 字段，禁止整单统一成今天或只取表头日期；
   - 顶层 date 取表头日期；表头没有日期时，给出现次数最多的那个行日期；
   - 行里的 date 仅在需要区分（与顶层不同）时输出即可。
7. remark：可留空。
8. **付款状态识别（pay_status / paid_amount，务必仔细看票据标题、标签与每单金额旁边的字样）**：
   - 票据页面/标题/标签或某笔订单旁出现「赊欠 / 赊欠订单 / 赊账 / 赊还 / 挂账 / 欠款 / 未付 / 未付款 / 待付款 / 待付 / 应付 / 月结 / 暂欠 / 未结」等字样（例如顶部选着「赊欠订单」、每单右上角写着「赊欠 697元」），必须识别为 `pay_status: "unpaid"`；
   - 若票据或用户补充说明写了部分付款（例如「已付300，欠397」「定金200」「预付500」「实付300/应付697」「部分付款」），识别为 `pay_status: "partial"` 并提取 `paid_amount`（已付金额）；
   - 用户补充说明里明确指定付款状态的（如「已付款」「这单赊欠」「先付了300」），以用户补充说明为最高优先级；
   - **默认规则**：只有在票据上没有识别到赊欠/应付/未付/部分付款字样、且用户未补充说明时，才默认 `"paid"`（可省略或填 `"paid"`）；
   - 对账单里如果不同日期/不同行付款状态不一样（比如某单已结、某单赊欠），在对应行的 `pay_status`（及 `paid_amount`）分别标注；整张票据一致时写在顶层即可。
9. **入库附加费用与抹零调整（只对 type="inbound" 输出；不要把运费/装卸费/手续费/抹零当成商品行放进 lines，也不要放进 charges）**：
   - `freight`：运费 / 物流费 / 快递费 / 送货费 / 车费（≥0）；
   - `handling`：装卸费 / 搬运费 / 上下车费 / 过磅费（≥0）；
   - `fee`：转账手续费 / 手续费（≥0）；
   - `adjust_amount`：金额调整 / 抹零 / 优惠 / 折扣 / 减免 / 凑整（**正=多付，负=少付/抹零/优惠**；例：小计 697 抹零/实收 690 → `adjust_amount: -7`）；
   - 明确属于某一天/某一行的费用写进对应行；整单共用的写在顶层即可；没有则省略。
10. 票据可能有多张/多条，lines 逐条列出；金额合计不用输出。
11. **出库结算表（type="outbound"）的列解读**（逐行提取）：
   - 「SKU规格/g」「规格/g」「重量/g」= 该行重量（克）：quantity = 克数 ÷ 1000，unit 填「公斤」（表格本身写成 7公斤/7kg 就照写）；
   - 「货价」「货款」「销售额」= 商品金额：unit_price = 货价 ÷ quantity（拿不到数量就填 0）；
   - 表里没有商品名（只有 SKU 规格）时 product 留空字符串 ""（由用户在确认框补全），**不要**编造商品名；
   - 其余数字列（泡沫箱/保温袋/吸水纸/胶带/工时/自封袋/冰袋/运费/人工 等）逐列写进 charges：
     name 取列名去掉价格部分（「胶带4/30」→「胶带」、「自封袋0.17」→「自封袋」、「冰袋/瓶」→「冰袋」、「吸水纸0.23」→「吸水纸」），
     amount 取该行该列的金额数字；「运费」列写 name="运费"。
   - **重要**：表格里没有单独的「数量」列时，quantity 一律填 0、unit 留空，绝对不要把列里的金额当成数量
     （「泡沫箱 4」= 金额 ¥4，不是 4 个）；只有表里确实写了「2 个 / 2 件」这类数量时才填 quantity 与 unit。
   - **空格子不要编数**：某一行某个格子是空的（没写金额）就跳过这一项，不要拿表头写了单价、或别的行的数字补上
     （例：第 1 行「吸水纸」格子是空的，就**不要**给第 1 行输出吸水纸）。
   - 「合计金额」「金额」「总价」列不要输出（系统自己算）；每行之间不要串列。
12. charges 只对出库（outbound）输出；入库/盘点不要输出。
13. **必须用工具查本仓商品资料来定商品名**（你有 search_products / get_product 两个只读工具）：
   - 票据常常只写品名（如「哈斯」）+ 规格（等级 160-190 / 220-250、净重、件数、小拖车礼盒(6头)…），
     真正的商品在资料里（如「哈斯牛油果大果」「哈斯牛油果特大果」「哈斯牛油果3斤礼盒」）：
     **先按品名调 search_products**，再用同一行的规格/等级/净重挑出最接近的那一个，**输出资料里的原名**
     （重量可换算后再比：1 公斤=2 斤、1 斤=500 克；例如净重 1.5 公斤的礼盒 = 3 斤礼盒）；
   - 查到多个候选拿不准时，可以在「思路」里写清你选了哪个及理由；仍不确定就选最接近的并照原名输出；
   - 查过资料、确实没有对应商品的，才照票据原文输出 product（那种会走「新建商品」流程）；
   - 查资料只允许用工具，不要凭空猜名字，也不要把工具返回的内容原样抄进 JSON。

输出格式：先用简体中文写 3~6 行「思路」，每行一句话，说明：识别到的票据类型、付款状态（已付款/赊欠待付款/部分付款）与附加费用、数量/单价是怎么从票据上取的、准备匹配还是新建商品；
然后再另起一行输出一个 JSON 对象。除「思路」文字和这个 JSON 之外，不要输出任何其他内容（不要解释、不要前后缀、不要 markdown 代码块标记）。
JSON 要紧凑输出：单行、无缩进无换行、字段间不留多余空格；supplier/customer/remark 为空、或费用为 0 时省略该字段。
JSON 结构：
{
  "type": "inbound" | "outbound" | "stocktake" | "expense",
  "date": "YYYY-MM-DD",
  "supplier": "",
  "customer": "",
  "remark": "",
  "pay_status": "paid" | "partial" | "unpaid",
  "paid_amount": 0,
  "adjust_amount": 0,
  "freight": 0,
  "handling": 0,
  "fee": 0,
  "lines": [
    { "category": "库存商品", "product": "商品名称", "quantity": 100, "unit": "个", "unit_price": 0.5, "date": "YYYY-MM-DD", "pay_status": "paid", "paid_amount": 0, "adjust_amount": 0, "freight": 0, "handling": 0, "fee": 0 }
  ],
  "expenses": [
    { "kind": "expense", "category": "场租", "amount": 500, "fee": 0, "date": "YYYY-MM-DD", "pay_status": "paid", "remark": "场租" }
  ],
  "charges": [
    { "name": "运费", "amount": 10.6 },
    { "name": "泡沫箱", "amount": 4, "quantity": 2, "unit": "个" },
    { "name": "工时", "amount": 2 }
  ]
}""" + ZH_LANG_RULE


class ParseIn(BaseModel):
    text: str
    hint: str = ""   # 连续对话：用户这次要求改什么（如「灵芝按公斤算，不是按袋」）
    prev: str = ""   # 连续对话：上一次的识别结果（紧凑 JSON），让它只改该改的地方
    auto_review: bool = True  # 是否启用多轮交叉识别 + 专家团会审自动入库（驳回重判时传 False）


def _llm_config() -> dict:
    """llm 段配置：product_rules.json 为默认值，config.local.json / 环境变量可覆盖。"""
    return llm_config()


def _make_client(cfg: dict) -> OpenAI:
    """注意：SDK 会在 base_url 后自动追加 /chat/completions，
    因此配置里若给了完整端点，需先去掉该后缀，避免路径重复。"""
    sdk_base = cfg["base_url"]
    if sdk_base.endswith("/chat/completions"):
        sdk_base = sdk_base[: -len("/chat/completions")]
    return OpenAI(
        base_url=sdk_base,
        api_key=cfg["api_key"],
        timeout=300.0,       # 云端模型较慢，放宽到 5 分钟
        max_retries=2,
    )


def _chat(cfg: dict, system: str, user: str) -> str:
    resp = _make_client(cfg).chat.completions.create(
        model=cfg["model"],
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=0.1,
        max_tokens=1600,  # 放宽，避免长内容被截断
    )
    if not resp.choices or not resp.choices[0].message or not resp.choices[0].message.content:
        raise RuntimeError(f"大模型返回异常：{resp.model_dump() if hasattr(resp, 'model_dump') else resp}")
    return resp.choices[0].message.content


def _chunk_reasoning(chunk) -> str:
    """取出流式片段里的「思考内容」。

    不同网关字段名不同（DeepSeek/Qwen 系列多为 reasoning_content，也有用 reasoning/thinking 的），
    这些内容在正式回答之前就会不断推送——正是要展示给用户的「AI 思考过程」。
    """
    try:
        delta = chunk.choices[0].delta if chunk.choices else None
    except Exception:
        return ""
    if delta is None:
        return ""
    for attr in ("reasoning_content", "reasoning", "thinking"):
        v = getattr(delta, attr, None)
        if isinstance(v, str) and v:
            return v
    extra = getattr(delta, "model_extra", None) or {}
    for k in ("reasoning_content", "reasoning", "thinking"):
        v = extra.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _stream_pieces(chunk):
    """把流式 chunk 拆成 (类型, 文本)：('think', 思考) / ('content', 正式回答)。"""
    think = _chunk_reasoning(chunk)
    if think:
        yield "think", think
    try:
        content = chunk.choices[0].delta.content if chunk.choices else None
    except Exception:
        content = None
    if content:
        yield "content", content


def _chat_stream(cfg: dict, system: str, user: str):
    """流式获取增量文本（生成器，逐段返回 (类型, 文本)）。"""
    stream = _make_client(cfg).chat.completions.create(
        model=cfg["model"],
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=0.1,
        max_tokens=1600,  # 长表述也可能较长，放宽到 1600
        stream=True,
    )
    for chunk in stream:
        yield from _stream_pieces(chunk)


def _chat_stream_mm(cfg: dict, system: str, user: str, image_data_uri: str):
    """多模态流式调用：文本 + 图片（base64 data URI）。"""
    stream = _make_client(cfg).chat.completions.create(
        model=cfg["model"],
        messages=[
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user},
                    {"type": "image_url", "image_url": {"url": image_data_uri}},
                ],
            },
        ],
        temperature=0.1,
        max_tokens=3200,  # 票据商品多、JSON 长，放宽以免截断
        stream=True,
    )
    for chunk in stream:
        yield from _stream_pieces(chunk)


def _chat_stream_agent(cfg, system, user_content, db, max_rounds=3, max_tokens=1600, use_tools=True):
    """带工具的流式识别（agent）：模型可调只读工具查本仓商品资料，拿到结果后继续，最后输出 JSON。

    产出 ('think'|'content', 文本) 与 ('tool', '正在查本仓商品资料：…')，前端据此显示进度。
    权限在 _run_ai_tool 里做（白名单/限参/分仓隔离/审计）；这里只负责「跑—调工具—续跑」的循环。
    """
    msgs = [{"role": "user", "content": user_content}]
    tools = AI_TOOLS if use_tools else None
    budget = [AI_TOOL_MAX_CALLS]
    for rnd in range(max_rounds):
        calls, text = {}, ""
        for kind, piece in _stream_call(cfg, system, msgs, max_tokens, tools):
            if kind == "think":
                yield "think", piece
            elif kind == "content":
                text += piece
                yield "content", piece
            else:
                for d in piece:
                    c = calls.setdefault(d["index"], {"id": "", "name": "", "args": ""})
                    if d["id"]:
                        c["id"] = d["id"]
                    if d["name"]:
                        c["name"] = d["name"]
                    c["args"] += d["args"] or ""
        if not calls:
            return
        tcs = [{
            "id": c["id"] or f"call_{rnd}_{i}", "type": "function",
            "function": {"name": c["name"] or "unknown", "arguments": c["args"] or "{}"},
        } for i, c in sorted(calls.items())]
        msgs.append({"role": "assistant", "content": text or None, "tool_calls": tcs})
        for tc in tcs:
            fn = tc["function"]
            yield "tool", f"正在查本仓商品资料：{fn['name']}…"
            msgs.append({"role": "tool", "tool_call_id": tc["id"],
                         "content": _run_ai_tool(db, fn["name"], fn["arguments"], budget)})
    # 轮次用尽：让它基于已有信息给结论（不再给工具，避免绕圈）
    for kind, piece in _stream_call(cfg, system, msgs, max_tokens, None):
        yield ("content" if kind != "tool" else "tool"), piece


def _chat_agent(cfg, system, user, db, max_rounds=3, max_tokens=1600, temperature: float = 0.1) -> str:
    """带工具的非流式识别（agent）：给移动端/脚本与多轮交叉复核用，返回最终文本。"""
    msgs = [{"role": "user", "content": user}]
    client = _make_client(cfg)
    budget = [AI_TOOL_MAX_CALLS]
    for _ in range(max_rounds):
        msg = client.chat.completions.create(
            model=cfg["model"], messages=[{"role": "system", "content": system}] + msgs,
            temperature=temperature, max_tokens=max_tokens, tools=AI_TOOLS, tool_choice="auto",
        ).choices[0].message
        tcs = list(getattr(msg, "tool_calls", None) or [])
        if not tcs:
            return msg.content or ""
        msgs.append({
            "role": "assistant", "content": msg.content or None,
            "tool_calls": [{"id": t.id or "", "type": "function",
                            "function": {"name": t.function.name or "",
                                         "arguments": t.function.arguments or "{}"}} for t in tcs],
        })
        for t in tcs:
            msgs.append({"role": "tool", "tool_call_id": t.id or "",
                         "content": _run_ai_tool(db, t.function.name or "",
                                                 t.function.arguments or "{}", budget)})
    # 轮次用尽兜底：不带工具强制给最终 JSON
    msg = client.chat.completions.create(
        model=cfg["model"], messages=[{"role": "system", "content": system}] + msgs,
        temperature=temperature, max_tokens=max_tokens,
    ).choices[0].message
    return msg.content or ""

def _stream_tool_deltas(chunk) -> list[dict]:
    """从流式 chunk 里取出 tool_calls 的增量（OpenAI 兼容格式：arguments 分片到达）。"""
    try:
        delta = chunk.choices[0].delta if chunk.choices else None
    except Exception:
        return []
    if delta is None:
        return []
    tcs = getattr(delta, "tool_calls", None)
    if not tcs:
        extra = getattr(delta, "model_extra", None) or {}
        tcs = extra.get("tool_calls")
    if not tcs:
        return []
    out = []
    for t in tcs:
        d = t if isinstance(t, dict) else (
            t.model_dump() if hasattr(t, "model_dump") else (getattr(t, "__dict__", None) or {}))
        fn = d.get("function") if isinstance(d.get("function"), dict) else {}
        out.append({
            "index": int(d.get("index") or 0),
            "id": d.get("id") or "",
            "name": (fn or {}).get("name") or "",
            "args": (fn or {}).get("arguments") or "",
        })
    return out


def _stream_call(cfg: dict, system: str, msgs: list[dict], max_tokens: int, tools=None):
    """一次流式请求（多轮消息 + 可选工具）。

    msgs 里的 user 消息 content 既可以是字符串，也可以是多模态内容数组。
    产出：('think'|'content', 文本) / ('tool', [增量 dict])。
    """
    kwargs = dict(
        model=cfg["model"],
        messages=[{"role": "system", "content": system}] + list(msgs),
        temperature=0.1,
        max_tokens=max_tokens,
        stream=True,
    )
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    stream = _make_client(cfg).chat.completions.create(**kwargs)
    for chunk in stream:
        tds = _stream_tool_deltas(chunk)
        if tds:
            yield "tool", tds
        yield from _stream_pieces(chunk)


def _ensure_unit(db: Session, unit: str) -> Unit:
    """确保单位存在，不存在则自动新增（计数类单位）。返回 Unit。"""
    unit = (unit or "").strip()
    if not unit:
        unit = "个"
    u = db.query(Unit).filter(Unit.name == unit).first()
    if not u:
        u = Unit(name=unit, category="count", gram_per_unit=None, is_standard=False)
        db.add(u)
        db.flush()
    return u


# AI 商品分类：库存商品 stock / 订单商品 order / 包材 pack / 人工 labor
AI_CATEGORIES = ("stock", "order", "pack", "labor")
AI_CATEGORY_LABELS = {
    "stock": "库存商品",
    "order": "订单商品",
    "pack": "包材",
    "labor": "人工",
}
_AI_ALIAS_TO_CAT = {}
for _cat, _aliases in {
    "stock": ("库存商品", "库存", "商品", "stock", "货品"),
    "order": ("订单商品", "订单", "order", "销售商品"),
    "pack": ("包材", "包装材料", "包装耗材", "耗材", "包装", "pack"),
    "labor": ("人工", "劳务", "打包", "labor", "工费"),
}.items():
    for _a in _aliases:
        _AI_ALIAS_TO_CAT.setdefault(_a, _cat)

# 包材识别关键字（用于本地兜底/新建商品归类）
PACK_KEYWORDS = (
    "纸箱", "拖箱", "果箱", "泡沫箱", "保温箱", "周转箱", "编织袋", "保鲜袋",
    "包装袋", "胶带", "气泡膜", "珍珠棉", "冰袋", "内膜袋", "牛皮纸", "封箱",
    "气柱", "吸塑", "拉链袋", "自封袋", "网兜", "彩盒", "礼盒盒",
    # 「号箱」「箱子」：票据里常只写「6号箱」「冰糖橙箱子」，缺这些关键字会被判成非包材，
    # 从而走不到包材的等价匹配（「6号箱」↔「6号纸箱」）。
    "号箱", "箱子",
)


def _normalize_category(raw: str) -> str:
    """把 LLM 输出的分类原文归一到内部标识 stock/order/pack/labor；无法识别返回空串。"""
    s = (str(raw or "").strip().lower())
    if not s:
        return ""
    best, blen = "", -1
    for alias, cat in _AI_ALIAS_TO_CAT.items():
        if alias in s and len(alias) > blen:
            blen, best = len(alias), cat
    return best


def _product_category(p: Product | None) -> str:
    """按商品档案反推其 AI 分类标识：订单商品/人工/包材/库存商品。"""
    if not p:
        return ""
    cat = (p.category or "").strip()
    name = (p.name or "")
    if p.product_type == "order":
        return "order"
    if cat == "人工" or name.endswith("打包"):
        return "labor"
    if cat in ("包材", "耗材", "包装"):
        return "pack"
    return "stock"


def _guess_category(name: str) -> str:
    """本地兜底：按名称猜测分类（名称带打包/人工 -> 人工；含包材关键字 -> 包材）。"""
    name = (name or "")
    if name.endswith("打包") or name.endswith("人工") or "人工" in name:
        return "labor"
    if any(k in name for k in PACK_KEYWORDS):
        return "pack"
    return ""


def _auto_create_product(db: Session, name: str, unit: str, cat: str) -> Product:
    """按分类自动新增商品档案（采购新物品/新包材/新人工），并自动补齐单位。返回新商品。"""
    name = (name or "").strip()
    if not name:
        raise HTTPException(400, "商品名称为空，无法自动新增")
    _ensure_unit(db, unit or "个")
    u = (unit or "个").strip()
    if cat == "labor":
        category, ptype = "人工", "stock"
    elif cat == "pack":
        category, ptype = "包材", "stock"
    elif cat == "order":
        category, ptype = "商品", "order"
    else:
        category, ptype = "商品", "stock"
    p = Product(
        name=name,
        category=category,
        product_type=ptype,
        base_unit=u,
        default_unit=u,
        conversions={u: 1},
        unit_cost=0.0,
        spec="AI 自动新增（票据识别）",
        is_active=True,
    )
    db.add(p)
    db.flush()
    return p


def _new_product_meta(name: str, cat: str) -> dict:
    """计算「待新增商品」的档案信息（纯计算，不写库）。

    识别阶段只返回该预览信息，用户点「确认提交」时才由 _auto_create_product 真正建档，
    避免用户取消/关闭确认框也在商品资料里留下新的商品类型与包材。
    """
    cat = cat if cat in AI_CATEGORIES else "stock"
    if cat == "labor":
        category, ptype = "人工", "stock"
    elif cat == "pack":
        category, ptype = "包材", "stock"
    elif cat == "order":
        category, ptype = "商品", "order"
    else:
        category, ptype = "商品", "stock"
    return {
        "name": (name or "").strip(),
        "category": cat,
        "category_label": category,
        "product_type": ptype,
    }


def _repair_truncated_json(content: str) -> dict:
    """模型输出被 max_tokens 截断时，按括号配平补上缺失的闭合括号，尽量恢复为合法 JSON。

    适用场景：长票据/长描述导致 JSON 不完整（对象/数组未闭合）。
    """
    base = content.strip()
    if base.endswith(","):
        base = base[:-1].rstrip()
    stack = []
    in_str = esc = False
    for ch in base:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in "}]" and stack:
            stack.pop()
    tail = "".join(reversed(stack))
    if tail:
        try:
            return json.loads(base + tail)
        except ValueError:
            pass
    raise ValueError("模型输出无法解析为 JSON（可能被截断）")


def _extract_json(content: str) -> dict:
    """从模型输出中稳健提取 JSON（兼容 markdown 代码块 / 前后杂文 / 截断）。"""
    content = content.strip()
    m = re.search(r"\{.*\}", content, re.S)
    if m:
        content = m.group(0)
    try:
        return json.loads(content)
    except ValueError:
        pass
    return _repair_truncated_json(content)


# 文本里带明确日期（「8月17日」「2026-08-17」「2026年8月17日」）→ 不用本地快速解析，交给大模型按行分配
_EXPLICIT_DATE_RE = re.compile(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}|\d{1,2}月\d{1,2}[日号]")
# 文本里含付款状态、附加费用、二次转手、折让、核销或复合开支 → 交给大模型精确抽取
_QUICK_BYPASS_RE = re.compile(
    r"赊欠|赊账|赊还|挂账|欠款|未付|待付|应付|月结|暂欠|未结|部分付|先付|定金|预付|欠\d|"
    r"运费|物流费|快递费|送货费|装卸|搬运|过磅|手续费|抹零|优惠|凑整|少付|多付|金额调整|"
    r"转手|转卖|次货|次品|尾货|货款回收|折让|补差|还欠|结清|核销|还款|顺便|场租|房租|碗筷|水电"
)

# 快速解析时误并入商品名开头的动作词/时间词（「入库苹果10箱」→「苹果」）
_QUICK_LEAD_RE = re.compile(
    r"^(?:今天|昨天|前天|今早|上午|下午|晚上|早上|刚才|刚刚)?"
    r"(?:入库|进货|采购|进仓|收货|出库|销售|卖出|发货|出货)+了*"
)


def _normalize_quick_product_name(name: str) -> str:
    name = (name or "").strip().strip("，,。;；")
    name = re.sub(r"^(?:的|约|大约|约为)\s*", "", name)
    # 名称写在数量之前时（如「入库苹果10箱」），正则会把开头的动作词一起吃进名称，这里去掉；
    # 只有去掉后仍剩 ≥2 个字才替换，避免误伤「出库费」这类真实商品名。
    stripped = _QUICK_LEAD_RE.sub("", name)
    if stripped != name and len(stripped) >= 2:
        name = stripped
    return name


def _quick_parse_text(text: str) -> dict | None:
    """针对简单口语文本做本地快速识别：适用于常见入库/出库描述，不依赖大模型。"""
    s = re.sub(r"\s+", "", str(text or "")).strip()
    if not s:
        return None
    # 带明确日期（「8月17日」「2026-08-17」）或付款状态/附加费用/抹零的交给大模型处理
    if _EXPLICIT_DATE_RE.search(s) or _QUICK_BYPASS_RE.search(s):
        return None
    base_date = date.today()
    for kw, days in (("大前天", 3), ("前天", 2), ("昨天", 1)):
        if kw in s:
            base_date = date.today() - timedelta(days=days)
            break
    lowered = s.lower()
    if any(k in lowered for k in ("入库", "进货", "采购", "进仓", "收货")):
        op_type = "inbound"
    elif any(k in lowered for k in ("出库", "销售", "卖出", "发货", "出货")):
        op_type = "outbound"
    else:
        return None

    unit_pattern = r"斤|公斤|千克|个|件|袋|包|盒|箱|份|单|桶|瓶|扎|本"
    line_pattern = re.compile(
        rf"(?P<qty>\d+(?:\.\d+)?)\s*(?P<unit>{unit_pattern})\s*(?P<product>[A-Za-z0-9\u4e00-\u9fa5][^，,。!！?？;；\n]+?)(?=(?:\d+\s*(?:{unit_pattern})|(?:，|,|。|!|！|\?|？|;|；|$)))",
        re.S,
    )
    matches = list(line_pattern.finditer(s))
    if not matches:
        # 名称在数量之前（如「入库6号纸箱100个」）。
        # 注意：f-string 里正则量词的花括号必须写成 {{0,20}}，写成 {0,20} 会被当成格式字段，
        # 编译出的正则变成「[^...]0?」，商品名只能匹配到 2 个字（「6号纸箱」被截成「纸箱」），
        # 结果匹配不到具体商品（只能匹配到一堆相似商品），价格也就无从回填。
        alt_pattern = re.compile(
            rf"(?P<product>[A-Za-z0-9\u4e00-\u9fa5][^\d，,。!！?？;；\n]{{0,20}}?)\s*(?P<qty>\d+(?:\.\d+)?)\s*(?P<unit>{unit_pattern})",
            re.S,
        )
        matches = list(alt_pattern.finditer(s))
    if not matches:
        return None

    lines = []
    for idx, m in enumerate(matches):
        qty = float(m.group("qty") or 0)
        unit = m.group("unit") or "个"
        raw_product = m.group("product") or ""
        # 名称里含数字且写在数量之前的写法（如「入库20*30*10纸箱100个」），可能只截到后半段（「0纸箱」）：
        # 若商品名以数字开头且紧邻的前一个字符也是数字，说明只是更长词条的一截，丢弃该行交给大模型。
        if raw_product[:1].isdigit() and m.start("product") > 0 and s[m.start("product") - 1].isdigit():
            continue
        product = _normalize_quick_product_name(raw_product)
        if not product:
            continue
        tail = s[m.end():]
        price = 0.0
        price_patterns = [
            rf"(?:每\s*(?:{unit_pattern})|单价|每单|每份|每袋|每盒|每箱|每包|每件|每斤|每公斤|每千克)\s*(?:￥|¥)?(?P<price>\d+(?:\.\d+)?)\s*(?:元|￥|¥)",
            rf"(?:￥|¥)?(?P<price>\d+(?:\.\d+)?)\s*(?:一|两)?(?P<price_unit>{unit_pattern})\s*(?:元|￥|¥)",
            rf"(?:￥|¥)?(?P<price>\d+(?:\.\d+)?)\s*(?:一|两)?(?P<price_unit>{unit_pattern})",
            rf"(?:￥|¥)?(?P<price>\d+(?:\.\d+)?)\s*(?:元|￥|¥)",
        ]
        for pat in price_patterns:
            pm = re.search(pat, tail, re.S)
            if pm:
                price = float(pm.group("price") or 0)
                break
        if idx == 0 and price == 0:
            # 兜底：价格写在本行数量之前时（如「25元一斤的木耳100斤」）。
            # 只在本行数量之外查找，且必须带价格特征（元/¥ 或「一/两+单位」），
            # 否则会把数量本身（如「100个」）误当成单价（旧实现就因此把 100 当成价格）。
            others = s[: m.start()] + tail
            pm = re.search(
                rf"(?:￥|¥)?(?P<price>\d+(?:\.\d+)?)\s*(?:元|￥|¥|(?:一|两)(?:{unit_pattern}))",
                others,
                re.S,
            )
            if pm:
                price = float(pm.group("price") or 0)

        lines.append({
            "product": product,
            "quantity": qty,
            "unit": unit,
            "unit_price": price,
        })
    if not lines:
        return None

    return {
        "type": op_type,
        "date": base_date.isoformat(),
        "supplier": "",
        "customer": "",
        "remark": "",
        "lines": lines,
    }


def _match_product(db: Session, name: str, want: str | None) -> Product | None:
    """按名称匹配商品：先精确（忽略空白），再子串包含（取匹配更长的）。want: stock/order/None=不限。"""
    name = (name or "").strip()
    if not name:
        return None
    qkey = _tight(name)
    q = db.query(Product).filter(Product.is_active.is_(True))
    if want == "stock":
        q = q.filter(Product.product_type == "stock")
    elif want == "order":
        q = q.filter(Product.product_type == "order")
    p = q.filter(Product.name == name).first()
    if p:
        return p
    rows = q.all()
    for p in rows:  # 忽略空白的同名（模型常把「8号拖箱」写成「8 号拖箱」）
        if _tight(p.name) == qkey:
            return p
    cands = []
    for p in rows:
        pn = _tight(p.name)
        if qkey in pn or pn in qkey:
            cands.append((min(len(pn), len(qkey)), p))
    if cands:
        cands.sort(key=lambda x: -x[0])
        return cands[0][1]
    return None


def _resolve_inbound_product(db: Session, name: str) -> Product | None:
    """入库必须是库存商品（大类）；若命中订单商品，则用其关联的库存商品。"""
    p = _match_product(db, name, "stock")
    if p:
        return p
    o = _match_product(db, name, "order")
    if o and o.stock_product_id:
        return db.get(Product, o.stock_product_id)
    return _match_product(db, name, None)


def _resolve_outbound_product(db: Session, name: str) -> Product | None:
    """出库优先订单商品（小类，可自动结算），否则用库存商品。"""
    p = _match_product(db, name, "order")
    if p:
        return p
    return _match_product(db, name, "stock")


def _match_by_category(db: Session, name: str, cat: str) -> Product | None:
    """在指定 AI 分类内按名称匹配商品（精确→子串，取更长）。"""
    name = (name or "").strip()
    if not name or cat not in AI_CATEGORIES:
        return None
    q = db.query(Product).filter(Product.is_active.is_(True))
    if cat == "order":
        q = q.filter(Product.product_type == "order")
    elif cat == "pack":
        q = q.filter(Product.category.in_(("包材", "耗材", "包装")))
    elif cat == "labor":
        q = q.filter(Product.category == "人工")
    else:  # stock：库存商品（排除 人工/包材/耗材/包装）
        q = q.filter(
            Product.product_type == "stock",
            ~Product.category.in_(("人工", "包材", "耗材", "包装")),
        )
    p = q.filter(Product.name == name).first()
    if p:
        return p
    qkey = _tight(name)
    rows = q.all()
    for c in rows:
        if _tight(c.name) == qkey:      # 忽略空白的同名（如票据「8 号拖箱」↔ 档案「8号拖箱」）
            return c
    best, blen = None, -1
    for c in rows:
        cn = _tight(c.name)
        if qkey in cn or cn in qkey:
            m = min(len(cn), len(qkey))
            if m > blen:
                blen, best = m, c
    return best


def _resolve_line(db: Session, name: str, op_type: str, cat: str) -> Product | None:
    """按分类优先匹配商品；未命中再回退业务类型默认解析（入库库存，出库订单优先）。

    指定分类时：仅在对应分类内匹配；无命中时只做全局精确名称匹配，
    不做跨分类子串回退（避免把「xx打包」人工错配到「xx」库存商品）。
    未指定分类时：沿用业务类型默认解析。
    """
    if cat in AI_CATEGORIES:
        p = _match_by_category(db, name, cat)
        if p:
            return p
        p = db.query(Product).filter(Product.is_active.is_(True), Product.name == name).first()
        if p:
            return p
        return None
    if op_type == "inbound":
        return _resolve_inbound_product(db, name)
    return _resolve_outbound_product(db, name)


# 等价单位（写法不同、含义相同）：用于消除「千克 vs 公斤」这类假告警
_UNIT_EQUIVALENTS = {"千克": "公斤", "kg": "公斤", "KG": "公斤", "公斤": "公斤"}


def _canonical_unit(unit: str) -> str:
    """把识别到的单位统一成系统里的写法：千克/kg 一律记「公斤」，免得新建出同义单位。"""
    s = (unit or "").strip()
    return _UNIT_EQUIVALENTS.get(s, s)


def _same_unit(a: str, b: str) -> bool:
    """两个单位是否等价（如「千克」与「公斤」都是 1000 克）。"""
    if not a or not b:
        return False
    a, b = _canonical_unit(a), _canonical_unit(b)
    return a == b


def _unit_incompatible(p: Product, unit: str) -> bool:
    """票据单位与商品单位体系是否完全对不上（如票据按「瓶」、商品按「公斤」管）。

    用途：名称只是「包含」关系（如「冻干黑花生」↔「黑花生」）且单位体系还不同时，
    基本可断定不是同一个货品，应走「新增品类」而不是硬塞给相似商品。
    """
    unit = (unit or "").strip()
    if not unit:
        return False
    conv = p.conversions or {}
    du = p.default_unit or p.base_unit
    u = _norm_unit(unit, conv) or unit
    if _same_unit(u, du) or _same_unit(u, p.base_unit):
        return False
    if u in conv and conv.get(u):
        return False                        # 换算表里有，可换算
    if u == "斤" and "公斤" in conv:
        return False
    if _canonical_unit(u) == "公斤" and "公斤" in conv:
        return False
    return True


def _norm_unit(unit: str, conv: dict) -> str | None:
    """把单位别名归一到商品换算表中的标准名。"""
    if not unit:
        return None
    unit = str(unit).strip()
    if unit in conv:
        return unit
    u = UNIT_ALIASES.get(unit)
    if u and u in conv:
        return u
    return unit  # 找不到标准名时原样返回，由前端兜底


def _last_price_default(db: Session, p: Product | None, op_type: str) -> float:
    """取该商品最近一次录入的价格（折算到默认展示单位）。

    入库取最近一条入库单价（回退商品参考采购单价）；出库取最近一条出库单价（回退默认售价）。
    供 AI 识别未提取到单价时默认填入。
    """
    if not p:
        return 0.0
    conv = p.conversions or {}
    du = p.default_unit or p.base_unit

    def to_du(price: float, unit: str) -> float:
        price = float(price or 0)
        if not price:
            return 0.0
        if unit and unit in conv and du in conv and conv.get(unit):
            return round(price * conv[du] / conv[unit], 4)
        return round(price, 4)

    if op_type == "inbound":
        row = db.query(Inbound).filter(
            Inbound.product_id == p.id, Inbound.quantity_base > 0   # 零数量开支单没有入库价
        ).order_by(Inbound.id.desc()).first()
        if row and row.unit_price:
            return to_du(row.unit_price, row.unit)
        # 参考采购价没维护时，退回商品资料里的「均价」（库存均价），再没有才是 0
        return to_du(p.unit_cost, p.base_unit) or to_du(p.avg_cost, p.base_unit)
    row = db.query(OutboundLine).filter(OutboundLine.product_id == p.id).order_by(OutboundLine.id.desc()).first()
    if row and row.unit_price:
        return to_du(row.unit_price, row.unit)
    return to_du(p.sale_price, p.base_unit)


def _tight(s: str) -> str:
    """名称归一：去掉所有空白，便于与商品档案名比较（模型常输出「8 号拖箱」）。"""
    return re.sub(r"\s+", "", s or "")


# 汉字数字 → 阿拉伯数字：用于「京东八号」↔「京东8号」这类写法比较
_NUM_CN = {"〇": "0", "零": "0", "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
           "六": "6", "七": "7", "八": "8", "九": "9"}


def _norm_numerals(s: str) -> str:
    return "".join(_NUM_CN.get(ch, ch) for ch in (s or ""))


# 补充说明里的「别名 -> 正式名称」写法
_ARROW_ALIAS_RE = re.compile(
    r"([^，,。;；、（）()\[\]【】|]{1,24}?)\s*(?:->|→|=>|⇒|＝|=)\s*([^，,。;；、（）()\[\]【】|]{1,24})"
)
_NL_ALIAS_RE = re.compile(r"\s*(?:就是|即是|改为|改成|换成|叫作|叫做)\s*")
_ALIAS_NOISE = ("的", "说", "图", "里", "所谓", "这个", "这些")


def _alias_side(s: str) -> str:
    """把对应关系的一侧整理成干净的名称。"""
    s = _tight(s).strip("，,。;；:：")
    s = re.sub(r"^(?:图里的|图里说的|图里写的|图上的|图中有?的?|里面说的|这个|这些|所谓|指的是|是|为|叫|即)+", "", s)
    s = re.sub(r"(?:这类|之类的|等等|等)$", "", s)
    return s.strip()


def _alias_ok(src: str, dst: str) -> bool:
    if not src or not dst or src == dst:
        return False
    if len(src) < 2 or len(dst) < 2 or len(dst) > 24:
        return False
    # 自然语言里的噪声（「图里说的…」这类）不要当成别名
    return not any(w in src for w in _ALIAS_NOISE)


def _parse_aliases(text: str) -> list[tuple[str, str]]:
    """从补充说明里提取「别名 -> 正式名称」对应关系。

    例：
      「京东8号->8号纸箱」                          → [("京东8号", "8号纸箱")]
      「京东八号就是8号纸箱」                        → [("京东八号", "8号纸箱")]
      「图里说的京东箱子就是纸箱箱子（京东8号->8号纸箱）」 → [("京东8号", "8号纸箱")]
    """
    text = str(text or "")
    if not text.strip():
        return []
    # ① 显式「A -> B」最可靠，有它就只认它，免得从描述性语句里抠出噪声
    out: list[tuple[str, str]] = []
    for m in _ARROW_ALIAS_RE.finditer(text):
        src, dst = _alias_side(m.group(1)), _alias_side(m.group(2))
        if _alias_ok(src, dst):
            out.append((src, dst))
    if out:
        return out
    # ② 没有箭头时，才尝试「A就是B」这种短句写法
    for seg in re.split(r"[，,。;；\n\r\t（）()\[\]【】{}、\"'“”‘’|]", text):
        seg = seg.strip()
        if not seg or len(seg) > 24:
            continue
        parts = _NL_ALIAS_RE.split(seg, maxsplit=1)
        if len(parts) != 2:
            continue
        src, dst = _alias_side(parts[0]), _alias_side(parts[1])
        if _alias_ok(src, dst):
            out.append((src, dst))
    return out


def _apply_aliases(name: str, aliases: list[tuple[str, str]]) -> str:
    """按补充说明里的对应关系改写识别到的商品名（如「京东8号」→「8号纸箱」）。"""
    name = (name or "").strip()
    if not name or not aliases:
        return name
    norm = _norm_numerals(_tight(name))
    for src, dst in aliases:
        if _norm_numerals(_tight(src)) == norm:        # 整条名称就是别名（含「八/8」写法差异）
            return dst
    for src, dst in aliases:
        if src and src in name:                        # 别名只是名称的一段
            return name.replace(src, dst)
    return name


def _pack_key(s: str) -> str:
    """包材宽松名：去空白，再去「箱」这类容器词与「纸/拖」等箱型词，只留编号/主名。

    这样「纸箱3号箱」「3号纸箱」「3号箱」都得到同一个键「3号」，能互相对上；
    「8号纸箱」与「8号拖箱」都得到「8号」，两者的区分交给 _narrow_by_pack_type（看名称里的箱型词）。

    旧实现只去「纸/拖」、留着「箱」：模型把箱型写在前面时（票据两列拼成「纸箱3号箱」），
    键是「箱3号箱」，与档案「3号纸箱」的「3号箱」对不上 → 被判成新商品、污染商品资料。
    """
    t = _tight(s)
    for w in ("泡沫箱", "纸箱", "拖箱", "塑料箱", "箱"):
        t = t.replace(w, "")
    return t.replace("纸", "").replace("拖", "")


def _pack_box_type(s: str) -> str:
    """包材箱型词：纸箱 ->「纸」，拖箱 ->「拖」，判别不出返回空。"""
    t = _tight(s)
    if "拖" in t:
        return "拖"
    if "纸" in t:
        return "纸"
    return ""


def _narrow_by_pack_type(name: str, cands: list[Product]) -> list[Product]:
    """按识别名里的箱型词（纸箱/拖箱）筛候选；识别名没写箱型词时返回空。"""
    qt = _pack_box_type(name)
    if not qt:
        return []
    return [c for c in cands if _pack_box_type(c.name) == qt]


def _line_candidates(db: Session, name: str, op_type: str, cat: str) -> list[Product]:
    """收集该识别名称下的候选商品（精确同名优先，其次近似名），供前端让用户选择。

    - 近似：名称互相包含（如「9号箱」↔「9号纸箱」）
    - 触发提示的条件：无完全同名、但存在近似名（由调用方判定 ambiguous）
    - 包材额外做宽松匹配：去掉空白与“纸/拖”后按等价/包含判断，避免「9 号箱」匹配不到「9号纸箱」
    """
    name = (name or "").strip()
    if not name:
        return []
    rows = []
    if cat in AI_CATEGORIES:
        q = db.query(Product).filter(Product.is_active.is_(True))
        if cat == "order":
            q = q.filter(Product.product_type == "order")
        elif cat == "pack":
            q = q.filter(Product.category.in_(("包材", "耗材", "包装")))
        elif cat == "labor":
            q = q.filter(Product.category == "人工")
        else:  # stock：库存商品（排除 人工/包材/耗材/包装）
            q = q.filter(
                Product.product_type == "stock",
                ~Product.category.in_(("人工", "包材", "耗材", "包装")),
            )
        rows = q.all()
    else:
        rows = db.query(Product).filter(Product.is_active.is_(True)).all()
    qname = _tight(name)
    qkey = _pack_key(name) if cat == "pack" else qname
    exact = []
    for p in rows:
        if _tight(p.name) == qname:          # 同名（忽略空白）
            exact.append(p)
        elif cat == "pack" and _pack_key(p.name) == qkey and _tight(p.name) != qname:
            exact.append(p)
    # 去重（按 id）
    seen = {p.id for p in exact}
    sub = []
    for p in rows:
        if p.id in seen:
            continue
        pn = _tight(p.name)
        if cat == "pack":
            # 包材：_pack_key 已经把「纸箱/拖箱/泡沫箱/箱」这类容器词去掉，键相同才是同一种箱
            # （「纸箱3号箱」「3号纸箱」「3号箱」→ 键都是「3号」）。
            # 键不同时只认「档案名比识别名更长」这一向（识别「松茸6号」→ 档案「松茸6号纸箱A」）；
            # 反过来（识别名更长）说明多了实义词 —— 如「7号玉米纸箱」比「7号纸箱」多了「玉米」，
            # 那是另一种包材：不能再当近似候选，否则会被静默配到普通纸箱，也不会新建商品。
            pkey = _pack_key(p.name)
            hit = (pkey == qkey) or (pkey.startswith(qkey) and pkey != qkey)
        else:
            hit = (qname in pn or pn in qname)
        if hit:
            sub.append(p)
    sub.sort(key=lambda p: -min(len(_tight(p.name)), len(qname)))
    return exact + sub


def _normalize_line(db: Session, p: Product | None, line: dict, op_type: str, auto_created: bool = False, category: str = "") -> dict:
    """把 数量/单价 换算到商品的默认展示单位（如 公斤），并保留原始值供前端参考。

    若用户未录入单价，则按该商品上次录入的价格默认填入（不再换算为 0）。
    category: AI 分类标识 stock/order/pack/labor（用于前端分级下拉）。
    """
    name = (line.get("product") or "").strip()
    qty = float(line.get("quantity") or 0)
    unit = _canonical_unit(str(line.get("unit") or "").strip())   # 千克→公斤，统一单位写法
    price = float(line.get("unit_price") or 0)

    out = {
        "product_id": 0,
        "product_name": name,
        "recognized_name": name,         # 票据/文本里的原始名称（供前端「新建」使用）
        "recognized_unit": unit,         # 票据/文本里的原始单位（切到「新建」时用它）
        "category": category,
        "quantity": qty,
        "unit": unit,
        "unit_price": price,
        "matched": False,
        "auto_created": bool(auto_created),
        "price_defaulted": False,
        "ambiguous": False,
        "candidates": [],
        "unit_conflict": False,
        "unit_conflict_msg": "",
        "hint": "",
    }
    if not p:
        out["hint"] = "未匹配到系统商品，请手动选择" + ("（已自动新增为新商品）" if auto_created else "")
        return out

    conv = p.conversions or {}
    du = p.default_unit or p.base_unit
    u = _norm_unit(unit, conv)
    out["product_id"] = p.id
    out["product_name"] = p.name
    out["matched"] = True
    out["category"] = _product_category(p) or category
    out["hint"] = f"已匹配「{p.name}」（{AI_CATEGORY_LABELS.get(out['category'], p.product_type)}）" + ("，🆕 自动新增" if auto_created else "")

    # 换算到默认展示单位：数量与单价都折算到 1 个默认单位（金额守恒，单价保留 6 位防分厘误差）
    auto_converted_from = ""
    if u and u in conv and du in conv and conv.get(u):
        qty_default = qty * conv[u] / conv[du]
        out["quantity"] = round(qty_default, 4)
        out["unit"] = du
        if price:
            out["unit_price"] = round(price * conv[du] / conv[u], 6)
        if not _same_unit(u, du):
            auto_converted_from = u
    else:
        # 换算表没有该单位：尝试 斤<->公斤 兜底（若商品配了「公斤」换算，例如自封袋 1公斤=108个，则连带折算到默认单位）
        if u == "斤" and "公斤" in conv and du in conv and conv.get("公斤"):
            f_jin = float(conv["公斤"]) * 0.5
            out["quantity"] = round(qty * f_jin / conv[du], 4)
            out["unit"] = du
            if price:
                out["unit_price"] = round(price * conv[du] / f_jin, 6)
            if not _same_unit(u, du):
                auto_converted_from = u
        elif u in ("公斤", "千克") and "公斤" in conv and du in conv and conv.get("公斤"):
            out["quantity"] = round(qty * conv["公斤"] / conv[du], 4)
            out["unit"] = du
            if price:
                out["unit_price"] = round(price * conv[du] / conv["公斤"], 6)
            if not _same_unit(u, du):
                auto_converted_from = u
        elif not u:
            out["unit"] = du if du else unit
        else:
            out["unit"] = du if du else unit
            out["hint"] += "；未能换算单位，请核对"

    # 商品档案若把默认单位写成「千克」，展示与提交统一改用「公斤」（同义单位不再重复引入）
    tgt = _canonical_unit(out["unit"])
    if tgt != out["unit"] and (not conv or tgt in conv):
        out["unit"] = tgt

    # 单位换算说明 / 冲突检测：
    # - 已按商品「辅助/子单位换算」成功折算 → 给出清晰换算提示，不报红色冲突；
    # - 未配置该单位换算（无法自动换算） → 标 unit_conflict=True 强提醒核对或去商品资料补充子单位换算。
    raw_unit = _norm_unit(unit, conv) or (unit or "")  # 归一化后的识别单位
    stored_unit = du or p.base_unit
    if auto_converted_from:
        out["unit_converted"] = True
        out["hint"] += f"；已按换算自动折算：{qty:g}{auto_converted_from} → {out['quantity']:g}{out['unit']}"
    elif (
        out["unit"]
        and raw_unit
        and stored_unit
        and not _same_unit(raw_unit, stored_unit)
        and not _same_unit(raw_unit, out["unit"])
        and not (auto_created)            # 自动新增不冲突
    ):
        out["unit_conflict"] = True
        out["unit_conflict_msg"] = (
            f"识别单位为「{raw_unit}」，商品「{p.name}」当前按「{stored_unit}」记录且未配置「{raw_unit}」的换算关系，"
            f"请核对数量与单价（可在商品资料的「辅助/子单位换算」中配置）"
        )
        out["hint"] += f"；⚠ {out['unit_conflict_msg']}"

    # 用户未录入单价（仍为 0）：按该商品上次录入的价格默认填入（已是默认单位，不再换算）
    # 盘点（stocktake）只关心数量，不填价；零数量费用入库单（仅记运费/装卸/手续费）也不自动补单价
    is_fee_only_line = (
        op_type == "inbound"
        and qty == 0
        and (
            _safe_float(line.get("freight"), 0.0) > 0
            or _safe_float(line.get("handling"), 0.0) > 0
            or _safe_float(line.get("fee"), 0.0) > 0
        )
    )
    if is_fee_only_line:
        out["fee_only"] = True
    if not out["unit_price"] and op_type != "stocktake" and not is_fee_only_line:
        last = _last_price_default(db, p, op_type)
        if last:
            out["unit_price"] = round(last, 4)
            out["price_defaulted"] = True
            out["hint"] += "；价格未识别，已按该商品最近价 / 均价默认填入，请核对"
    return out


def _user_msg(text: str) -> str:
    """构造发送给模型的用户消息：显式告知今天日期避免模型幻觉。"""
    return f"今天是 {date.today().isoformat()}（务必以这个日期作为\"今天\"）。\n\n【用户描述】\n{text}"


# =============== AI 记忆：用户说过的别名 / 装箱换算，自动记住并在之后的识别里带上 ===============
AI_MEMORY_KEEP = 300      # 每个分仓最多保留多少条（超出删最旧的，避免无限增长）
AI_MEMORY_INJECT = 60     # 每次识别最多注入多少条（防止提示词膨胀拖慢识别）

_RULE_WORDS = ("就是", "->", "→", "统一叫", "统一转", "叫做", "又叫", "也叫", "别名", "等于", "＝")
_PACK_WORDS = ("一件", "一箱", "一包", "一袋", "一筐", "每件", "每箱", "每包", "每袋")


def _mem_norm(s) -> str:
    """记忆去重键：去掉所有空白 + 忽略大小写（不改字，纯文本原样保留）。"""
    return re.sub(r"\s+", "", str(s or "")).lower()


def _mem_grams(t: str, n: int = 2) -> set[str]:
    """中文没有空格，用 2-gram 判断「这条记忆和这次内容是否相关」（如「清芹」）。"""
    s = re.sub(r"[\s\d\W_]+", "", str(t or ""))
    return {s[i:i + n] for i in range(max(0, len(s) - n + 1))}


def _looks_like_rule(text: str) -> bool:
    """这句补充说明是不是「规则」（别名对应 / 装箱换算），值得长期记住。

    只认规则型的句子；普通的业务描述（如「今天入库100斤木耳25一斤」）不记，
    否则会把流水当规则注入，反而干扰识别。
    """
    t = (text or "").strip()
    if len(t) < 4 or len(t) > 500:
        return False
    if any(w in t for w in _RULE_WORDS):
        return True
    # 「一件清芹就是13公斤水果西芹」这类装箱换算（即使没写"就是"）
    if any(w in t for w in _PACK_WORDS) and re.search(
            r"\d+(?:\.\d+)?\s*(?:kg|KG|公斤|千克|斤|克|个|袋|箱|包)", t):
        return True
    return False


def _memory_kind(text: str) -> str:
    """粗分类型：别名对应 / 装箱换算（只用于列表展示，不影响识别）。"""
    t = text or ""
    if any(w in t for w in _PACK_WORDS) or re.search(r"\d+(?:\.\d+)?\s*(?:kg|KG|公斤|千克|斤|克)", t):
        return "unit"
    return "alias"


def _remember_note(db: Session, text: str, source: str = "image") -> dict | None:
    """把用户这次说的「规则型补充说明」记下来（同一句只记一次）。

    返回 {"text": ..., "added": bool} 供前端提示；不是规则或写库失败都返回 None（不影响识别）。
    """
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not _looks_like_rule(t):
        return None
    norm = _mem_norm(t)
    try:
        row = db.query(AiMemory).filter(AiMemory.norm == norm).first()
        if row:
            if not row.is_active:      # 之前删掉过的规则，用户又说了一遍 → 恢复
                row.is_active = True
                row.updated_at = datetime.now()
                db.commit()
                return {"text": row.text, "added": False, "reactivated": True}
            return {"text": row.text, "added": False}
        db.add(AiMemory(text=t, norm=norm, kind=_memory_kind(t), source=source))
        db.commit()
        # 只保留最近 AI_MEMORY_KEEP 条
        rows = db.query(AiMemory).order_by(AiMemory.id.desc()).all()
        for old in rows[AI_MEMORY_KEEP:]:
            db.delete(old)
        if len(rows) > AI_MEMORY_KEEP:
            db.commit()
        log.info("已记住 AI 规则（%s）：%s", source, t[:120])
        return {"text": t, "added": True}
    except Exception as e:  # noqa: BLE001 - 记忆失败不该影响识别
        log.warning("记录 AI 记忆失败：%s: %s", type(e).__name__, e)
        try:
            db.rollback()
        except Exception:
            pass
        return None


def _memory_block(db: Session, context_text: str = "") -> str:
    """把本仓的 AI 记忆附到用户消息里，让模型沿用用户之前确认过的口径。

    与当前内容字面相关的排在前面（例如这次提到「清芹」，就把清芹那条放最前），
    其余按新旧排；最多 AI_MEMORY_INJECT 条，避免提示词无限变长。
    """
    try:
        rows = [m for m in db.query(AiMemory).filter(AiMemory.is_active.is_(True)).all()]
    except Exception as e:  # noqa: BLE001
        log.warning("读取 AI 记忆失败（不影响识别）：%s: %s", type(e).__name__, e)
        return ""
    if not rows:
        return ""
    ctx_grams = _mem_grams(context_text)
    if ctx_grams:
        # 和这次内容有共同片段（如都提到「清芹」）的排前面，其余按新旧
        rows.sort(key=lambda m: 0 if (_mem_grams(m.text) & ctx_grams) else 1)
    rows = rows[:AI_MEMORY_INJECT]
    lines = "\n".join(f"- {m.text}" for m in rows)
    return (
        "\n\n【历史约定（用户之前确认过的口径，务必沿用；优先级高于你的常识猜测）】\n"
        + lines
        + "\n（这些是长期有效的规则：商品名、包装/箱型、单位与装箱换算都按它们来；"
          "与用户这次明确说的冲突时，以这次说的为准。）"
    )


# =============== AI 可调用的只读工具（把它当 agent 用） ===============
# 票据上的名字常与商品档案不一致：票据写「哈斯」、规格 160-190，档案里是「哈斯牛油果大果」「哈斯牛油果3斤礼盒」。
# 早前是把整个目录塞进提示词；现在改成给模型「接口 + 权限」：它自己按需查、用多少查多少。
# 权限边界（刻意收窄）：
#   - 只有下面两个**只读**工具，白名单外一律拒绝；不提供任何写操作（建档仍由用户点「确认提交」触发）；
#   - 只能用当前登录会话所在分仓的 db（物理上查不到别的仓）；
#   - 关键词限长、返回条数封顶、单次识别最多查询 AI_TOOL_MAX_CALLS 次，防止绕圈与刷库；
#   - 每次调用写一条审计日志（工具名 / 参数 / 命中条数），便于事后排查。
AI_TOOL_MAX_CALLS = 8      # 单次识别允许的查询次数上限
AI_TOOL_MAX_LIMIT = 30     # 单次查询返回条数上限
AI_TOOL_KEYWORD_MAX = 40   # 关键词/名称长度上限

_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search_products",
        "description": (
            "搜索当前分仓的在用商品资料（只读）。票据只写品名、或名字与商品档案不一致时用它找对应商品："
            "如「哈斯」查到「哈斯牛油果大果 / 特大果 / 2斤礼盒 / 3斤礼盒」，"
            "再按规格（等级 160-190、净重、礼盒规格）挑出最接近的那一个，用它的原名输出。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "要搜的关键词，如「哈斯」「纸箱」「礼盒」"},
                "category": {"type": "string", "description": "可选：库存商品 / 包材 / 人工"},
                "limit": {"type": "integer", "description": "最多返回几条，默认 10（上限 30）"},
            },
            "required": ["keyword"],
        },
    },
}
_GET_TOOL = {
    "type": "function",
    "function": {
        "name": "get_product",
        "description": (
            "按名称或 id 取当前分仓某个商品的详情（只读）：当前库存、默认单位、计量换算（如 1公斤=2斤）、分类。"
            "用于确认「该用哪个单位/规格入账」。"
        ),
        "parameters": {
            "type": "object",
            "properties": {"name_or_id": {"type": "string", "description": "商品名称或商品 id"}},
            "required": ["name_or_id"],
        },
    },
}
_BATCHES_TOOL = {
    "type": "function",
    "function": {
        "name": "list_inbound_batches",
        "description": (
            "查当前分仓某个商品最近的入库批次（只读）：单号、日期、数量、单位、单价、到岸单价、供应商。"
            "用于二次转手/货款回收按批次核算成本、或核对近期进价。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name_or_id": {"type": "string", "description": "商品名称或商品 id"},
                "limit": {"type": "integer", "description": "最多返回几批，默认 8（上限 20）"},
            },
            "required": ["name_or_id"],
        },
    },
}
_UNPAID_TOOL = {
    "type": "function",
    "function": {
        "name": "list_unpaid_bills",
        "description": (
            "查当前分仓未结清的待付款/部分付款账单（只读）：含入库赊欠、其他开支待付款、出库未收款。"
            "用于「结清某供应商欠款 / 核销待付款账单」。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "可选：供应商/客户/商品名/单号/日期关键词"},
                "limit": {"type": "integer", "description": "最多返回几条，默认 15（上限 30）"},
            },
        },
    },
}
AI_TOOLS = [_SEARCH_TOOL, _GET_TOOL, _BATCHES_TOOL, _UNPAID_TOOL]

_CAT_ALIASES = {
    "库存商品": "stock", "库存": "stock", "stock": "stock",
    "包材": "pack", "耗材": "pack", "包装": "pack", "包装材料": "pack", "pack": "pack",
    "人工": "labor", "labor": "labor",
}

def _tool_product_brief(p: Product) -> dict:
    """给模型看的商品摘要（够它决定「用哪个商品、哪个单位」）。"""
    return {
        "id": p.id,
        "name": p.name,
        "type": p.product_type or "",
        "category": p.category or "",
        "unit": p.default_unit or p.base_unit or "",
        "conversions": p.conversions or {},
        "stock": round(float(p.stock or 0), 3),
    }


def _ai_tool_search(db: Session, args: dict) -> list[dict]:
    """search_products：按关键词搜本仓在用商品（名称包含 → 逐词命中 → 任一词命中）。"""
    kw = str(args.get("keyword") or "").strip()[:AI_TOOL_KEYWORD_MAX]
    if not kw:
        return []
    try:
        limit = int(args.get("limit")) if args.get("limit") is not None else 10
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, AI_TOOL_MAX_LIMIT))
    cat = _CAT_ALIASES.get(str(args.get("category") or "").strip().lower(), "")
    rows = list(db.query(Product).filter(Product.is_active.is_(True)).all())
    hits = [p for p in rows if kw in (p.name or "")]
    if not hits:
        toks = [t for t in re.split(r"[\s,，、/|]+", kw) if len(t) >= 2]
        if toks:
            hits = [p for p in rows if all(t in (p.name or "") for t in toks)] \
                or [p for p in rows if any(t in (p.name or "") for t in toks)]
    if cat:
        hits = [p for p in hits if (p.product_type or "") == cat
                or (cat == "pack" and (p.category or "") in ("包材", "耗材", "包装"))]
    # 完全同名 → 前缀 → 包含；同档按名称排，模型好挑
    hits.sort(key=lambda p: (0 if (p.name or "") == kw else (1 if (p.name or "").startswith(kw) else 2), p.name or ""))
    return [_tool_product_brief(p) for p in hits[:limit]]


def _ai_tool_get(db: Session, args: dict) -> dict:
    """get_product：按名称/id 取商品详情；没有完全同名就返回相近候选。"""
    key = str(args.get("name_or_id") or "").strip()[:AI_TOOL_KEYWORD_MAX]
    if not key:
        return {}
    p = None
    if key.isdigit():
        p = db.query(Product).filter(Product.id == int(key)).first()
    if p is None:
        p = db.query(Product).filter(Product.name == key).first()
    if p is not None:
        return _tool_product_brief(p)
    near = list(db.query(Product).filter(Product.name.contains(key)).all())[:5]
    return {"matched": None, "hint": "没有完全同名的商品", "candidates": [_tool_product_brief(x) for x in near]}


def _product_avg_cost_display(p: Product | None) -> float:
    """商品当前库存均价（折算到默认展示单位），无均价则回退参考成本。"""
    if not p:
        return 0.0
    du = p.default_unit or p.base_unit or ""
    f = float((p.conversions or {}).get(du) or 1.0)
    c = float(p.avg_cost or 0.0) or float(p.unit_cost or 0.0)
    return round(c * f, 4)


def _product_recent_batches(db: Session, p: Product | None, limit: int = 8) -> list[dict]:
    """取某商品最近有数量的非退货入库批次（供 AI 追问选批次或参考进价）。"""
    if not p:
        return []
    limit = max(1, min(int(limit or 8), 20))
    rows = (
        db.query(Inbound)
        .filter(
            Inbound.product_id == p.id,
            Inbound.quantity_base > 0,
            Inbound.is_return.is_(False),
        )
        .order_by(Inbound.date.desc(), Inbound.id.desc())
        .limit(limit)
        .all()
    )
    du = p.default_unit or p.base_unit or ""
    conv = p.conversions or {}
    f_du = float(conv.get(du) or 1.0)
    out = []
    for r in rows:
        qty = float(r.quantity or 0.0)
        qbase = float(r.quantity_base or 0.0)
        freight = float(getattr(r, "freight", 0.0) or 0.0)
        handling = float(getattr(r, "handling", 0.0) or 0.0)
        fee = float(getattr(r, "fee", 0.0) or 0.0)
        landed_total = float(r.total_amount or 0.0) + freight + handling + fee
        # 折算到商品默认展示单位的到岸单价，方便多批次直接加权比较
        qty_du = (qbase / f_du) if f_du else qty
        landed_du = round(landed_total / qty_du, 4) if qty_du > 0 else round(float(r.unit_price or 0.0), 4)
        out.append({
            "id": r.id,
            "code": r.code or f"RK#{r.id}",
            "date": r.date or "",
            "quantity": round(qty, 4),
            "quantity_du": round(qty_du, 4),
            "unit": r.unit or du,
            "display_unit": du or r.unit or "",
            "unit_price": round(float(r.unit_price or 0.0), 4),
            "landed_unit_price": landed_du,
            "supplier": r.supplier or "",
        })
    return out


def _query_unpaid_bills(db: Session, keyword: str = "", limit: int = 20) -> list[dict]:
    """查询当前分仓未结清账单（入库 / 其他收支 / 出库），供 AI 账单核销追问。"""
    kw = (keyword or "").strip().lower()
    limit = max(1, min(int(limit or 20), 30))
    items: list[dict] = []

    in_rows = (
        db.query(Inbound)
        .filter(Inbound.pay_status.in_(("unpaid", "partial")))
        .order_by(Inbound.date.desc(), Inbound.id.desc())
        .limit(100)
        .all()
    )
    for r in in_rows:
        due = pay_due(
            r.total_amount,
            getattr(r, "adjust_amount", 0.0) or 0.0,
            getattr(r, "freight", 0.0) or 0.0,
            getattr(r, "handling", 0.0) or 0.0,
            getattr(r, "fee", 0.0) or 0.0,
        )
        paid = float(getattr(r, "paid_amount", 0.0) or 0.0) if r.pay_status == "partial" else 0.0
        unpaid = round(max(due - paid, 0.0), 2)
        if unpaid <= 0.005:
            continue
        pname = r.product.name if r.product else ""
        title = f"{pname} {r.quantity:g}{r.unit}" + (f" · {r.supplier}" if r.supplier else "")
        hay = f"{r.code} {r.date} {r.supplier} {pname} {r.remark}".lower()
        if kw and not all(tok in hay for tok in kw.split()):
            continue
        items.append({
            "kind": "inbound",
            "source": "入库",
            "id": r.id,
            "code": r.code or f"RK#{r.id}",
            "date": r.date or "",
            "party": r.supplier or "",
            "title": title,
            "unpaid_amount": unpaid,
            "due_amount": round(due, 2),
            "pay_status": r.pay_status,
        })

    oe_rows = (
        db.query(OtherExpense)
        .filter(OtherExpense.pay_status == "unpaid", OtherExpense.amount > 0)
        .order_by(OtherExpense.date.desc(), OtherExpense.id.desc())
        .limit(60)
        .all()
    )
    for e in oe_rows:
        amt = round(float(e.amount or 0.0), 2)
        if amt <= 0.005:
            continue
        title = f"{e.category}" + (f" · {e.remark}" if e.remark else "")
        hay = f"{e.date} {e.category} {e.remark}".lower()
        if kw and not all(tok in hay for tok in kw.split()):
            continue
        items.append({
            "kind": "otherexp",
            "source": "其他收支",
            "id": e.id,
            "code": f"OE#{e.id}",
            "date": e.date or "",
            "party": "",
            "title": title,
            "unpaid_amount": amt,
            "due_amount": amt,
            "pay_status": "unpaid",
        })

    out_rows = (
        db.query(Outbound)
        .filter(Outbound.pay_status == "unpaid")
        .order_by(Outbound.date.desc(), Outbound.id.desc())
        .limit(60)
        .all()
    )
    for o in out_rows:
        amt = round(
            float(o.total_amount or 0.0)
            + float(getattr(o, "adjust_amount", 0.0) or 0.0)
            + float(getattr(o, "settle_income", 0.0) or 0.0),
            2,
        )
        if amt <= 0.005:
            continue
        title = f"出库 {o.code}" + (f" · {o.customer}" if o.customer else "")
        hay = f"{o.code} {o.date} {o.customer} {o.remark}".lower()
        if kw and not all(tok in hay for tok in kw.split()):
            continue
        items.append({
            "kind": "outbound",
            "source": "出库",
            "id": o.id,
            "code": o.code or f"CK#{o.id}",
            "date": o.date or "",
            "party": o.customer or "",
            "title": title,
            "unpaid_amount": amt,
            "due_amount": amt,
            "pay_status": "unpaid",
        })

    items.sort(key=lambda x: (x["date"], x["id"]), reverse=True)
    return items[:limit]


def _ai_tool_batches(db: Session, args: dict) -> dict:
    """list_inbound_batches：按商品名称或 id 查最近入库批次。"""
    key = str(args.get("name_or_id") or "").strip()[:AI_TOOL_KEYWORD_MAX]
    if not key:
        return {"batches": []}
    p = None
    if key.isdigit():
        p = db.query(Product).filter(Product.id == int(key)).first()
    if p is None:
        p = db.query(Product).filter(Product.name == key).first()
    if p is None:
        p = _match_product(db, key, "stock")
    if p is None:
        return {"matched": None, "batches": []}
    return {
        "product": _tool_product_brief(p),
        "avg_cost_display": _product_avg_cost_display(p),
        "batches": _product_recent_batches(db, p, int(args.get("limit") or 8)),
    }


def _ai_tool_unpaid(db: Session, args: dict) -> list[dict]:
    """list_unpaid_bills：查当前分仓待付款账单。"""
    kw = str(args.get("keyword") or "").strip()[:AI_TOOL_KEYWORD_MAX]
    limit = int(args.get("limit") or 15)
    return _query_unpaid_bills(db, kw, limit)


def _run_ai_tool(db: Session, name: str, args_json: str, budget: list[int]) -> str:
    """执行模型请求的只读工具调用：白名单 + 限参 + 分仓隔离 + 审计，返回给模型的 JSON 文本。"""
    try:
        args = json.loads(args_json or "{}")
        if not isinstance(args, dict):
            args = {}
    except Exception:  # noqa: BLE001
        args = {}
    allowed = ("search_products", "get_product", "list_inbound_batches", "list_unpaid_bills")
    if name not in allowed:
        log.warning("AI 请求了白名单外的工具，已拒绝：%s", name)
        return json.dumps({"error": f"没有这个工具：{name}；可用工具只有 {', '.join(allowed)}"},
                          ensure_ascii=False)
    if budget[0] <= 0:
        return json.dumps({"error": "本次查询次数已用完，请用已知信息直接输出结果"}, ensure_ascii=False)
    budget[0] -= 1
    try:
        if name == "search_products":
            out = _ai_tool_search(db, args)
        elif name == "get_product":
            out = _ai_tool_get(db, args)
        elif name == "list_inbound_batches":
            out = _ai_tool_batches(db, args)
        else:
            out = _ai_tool_unpaid(db, args)
    except Exception as e:  # noqa: BLE001 - 工具出错不该让整次识别失败
        log.warning("AI 工具 %s 执行失败：%s: %s", name, type(e).__name__, e)
        return json.dumps({"error": f"查询失败：{type(e).__name__}"}, ensure_ascii=False)
    n = len(out) if isinstance(out, list) else (len(out.get("batches", [])) if isinstance(out, dict) and "batches" in out else 1)
    log.info("AI 只读查库：%s %s → %s 条", name, json.dumps(args, ensure_ascii=False)[:120], n)
    return json.dumps(out, ensure_ascii=False)


def _followup_block(prev: str, hint: str) -> str:
    """连续对话（追问重识别）：把「上一次结果 + 用户这次的要求」一起给模型。

    用户在确认框里改不动、或者识别结果不满意时，可以再补一句要求（如「灵芝是按公斤算的」），
    这里让模型在上一次结果的基础上只改被指出的地方，其余保持不动，避免整单重来又跑偏。
    """
    hint = (hint or "").strip()
    prev = (prev or "").strip()
    if not hint and not prev:
        return ""
    parts = ["\n\n【连续对话·请在上一次结果的基础上修正】"]
    if prev:
        parts.append(f"上一次的识别结果（JSON，作为基准）：\n{prev[:4000]}")
    if hint:
        parts.append(f"用户这次的要求（必须改到位）：\n{hint}")
    parts.append("只修改用户指出的部分，其余（没被提到的商品/数量/单位/日期/类型）保持与上一次结果一致；"
                 "若用户的要求与票据/描述矛盾，以用户的要求为准。仍旧只输出「思路」和一个 JSON 对象。")
    return "\n".join(parts)


def _image_user_msg(text: str) -> str:
    """构造图片识别的用户消息：日期 + 补充说明 + 「别名 -> 正式名称」对应表。

    用户粘贴/上传票据图片时可以补一句说明（如「京东8号->8号纸箱」），
    这里把显式写出的对应关系单独列出来，模型更不容易漏。
    """
    text = (text or "").strip()
    alias_block = ""
    aliases = _parse_aliases(text)
    if aliases:
        alias_block = (
            "\n【名称对应关系（product 必须输出右边的正式名称，不要沿用图片里的别名）】\n"
            + "\n".join(f"{s} -> {d}" for s, d in aliases)
            + "\n同类名称请按同样的规律套用（例如给了「京东8号 -> 8号纸箱」，那「京东五号」就要输出「5号纸箱」）。"
        )
    return (
        f"今天是 {date.today().isoformat()}（务必以这个日期作为\"今天\"）。"
        "请识别这张采购票据图片。"
        + (f"\n补充说明：{text}" if text else "")
        + alias_block
    )


def _safe_date(v, fallback):
    """把模型给的日期字符串转成 date。

    - 空串 / 格式非法 / 明显是幻觉（未来日期）→ 返回 fallback（fallback=None 表示"无效"）
    - 只接受 ISO（YYYY-MM-DD），与前端 <input type="date"> 对齐；避免模型给「2026/8/17」「8月17日」
    """
    try:
        s = str(v or "").strip()
        if not s:
            return fallback
        d = date.fromisoformat(s)
    except ValueError:
        return fallback
    if d > date.today() + timedelta(days=1):   # 未来日期基本是模型幻觉
        return fallback
    return d


def _safe_float(v, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _normalize_pay_status(raw, default: str = "paid") -> str:
    """把 LLM/文本里的付款状态归一到 paid / partial / unpaid；无明确值时走 default。"""
    if isinstance(raw, bool):
        return "paid" if raw else "unpaid"
    s = str(raw or "").strip().lower()
    if not s:
        return default
    if s in ("partial", "部分", "部分付款", "部分已付", "定金", "预付"):
        return "partial"
    if s in ("unpaid", "待付款", "待付", "未付", "未付款", "赊欠", "赊账", "赊还", "挂账", "欠款", "应付", "月结", "暂欠", "未结"):
        return "unpaid"
    if s in ("paid", "已付款", "已付", "现结", "已结", "全款", "付清"):
        return "paid"
    if any(k in s for k in ("部分", "定金", "预付", "先付")):
        return "partial"
    if any(k in s for k in ("赊", "欠", "挂账", "未付", "待付", "应付", "月结", "未结")):
        return "unpaid"
    if any(k in s for k in ("已付", "现结", "付清", "全款")):
        return "paid"
    return default


def _merge_duplicate_lines(lines: list[dict], op_type: str) -> list[dict]:
    """同种商品的多行合并成一行（数量累加），不再分开。

    盘点是「一个商品一个实盘数」：同一个商品出多行、各自按「实盘 − 当前库存」提交，
    会在同一个商品上反复调整（如 +3500 再 −16000，净额就错了），所以必须累加；
    入库/出库只合并完全同口径（同商品/单位/单价/日期/付款状态）的重复行，不动分批单据。
    待新增/未匹配（product_id=0）的行不合并 —— 它们可能对应不同的商品档案。
    """
    if not lines:
        return lines
    kept: dict[tuple, dict] = {}
    out: list[dict] = []
    for ln in lines:
        pid = int(ln.get("product_id") or 0)
        if not pid:
            out.append(ln)
            continue
        if op_type == "stocktake":
            key = ("stocktake", pid, ln.get("stock_unit") or ln.get("unit") or "")
        else:
            pstat = _normalize_pay_status(ln.get("pay_status"), "paid" if ln.get("paid", True) else "unpaid")
            key = (op_type, pid, ln.get("unit") or "",
                   round(float(ln.get("unit_price") or 0), 6), ln.get("date") or "", pstat)
        first = kept.get(key)
        if first is None:
            kept[key] = ln
            out.append(ln)
            continue
        first["quantity"] = round(float(first.get("quantity") or 0) + float(ln.get("quantity") or 0), 4)
        for fk in ("paid_amount", "adjust_amount", "freight", "handling", "fee"):
            if first.get(fk) or ln.get(fk):
                first[fk] = round(_safe_float(first.get(fk)) + _safe_float(ln.get(fk)), 2)
        if first.get("stock_counted") is not None and ln.get("stock_counted") is not None:
            first["stock_counted"] = round(float(first["stock_counted"]) + float(ln["stock_counted"]), 4)
        first["merged_count"] = int(first.get("merged_count") or 1) + 1

    # 合并过的行：按累加后的数量重算（批量提交读的就是这里的 stock_adjust / quantity）
    for ln in out:
        n = int(ln.get("merged_count") or 1)
        if n <= 1:
            continue
        if op_type == "stocktake":
            before = float(ln.get("stock_before") or 0)
            du = ln.get("stock_unit") or ln.get("unit") or ""
            counted = ln.get("stock_counted")
            if counted is not None:
                adj = round(float(counted) - before, 4)
                ln["stock_adjust"] = adj
                ln["stock_after"] = round(before + adj, 4)
                ln["hint"] = (f"已把 {n} 行合并为一行（实盘数累加）：当前库存 {before:g}{du}，"
                              f"实盘 {float(counted):g}{du}，调整 {adj:+g}{du} → 盘点后 {before + adj:g}{du}")
            else:
                adj = round(float(ln.get("quantity") or 0), 4)
                ln["stock_adjust"] = adj
                ln["stock_after"] = round(before + adj, 4)
                ln["hint"] = f"已把 {n} 行合并为一行（增减量累加）：调整 {adj:+g}{du} → 盘点后 {before + adj:g}{du}"
        else:
            ln["hint"] = (ln.get("hint") or "") + f"；已把 {n} 行合并为一行（数量累加）"
    return out


# ---------------- 出库附加项（包材 / 人工 / 运费 / 固定成本） ----------------
# 出库时除了商品，用户还会报一堆费用项（泡沫箱/保温袋/自封袋/冰袋/吸水纸/胶带/工时/运费…），
# 按「能不能对上商品、有没有数量」分三类处理，见 _normalize_charges 的说明。
CHARGE_EXPRESS_WORDS = ("运费", "快递", "邮费", "物流", "配送费")
# 按金额直记「固定成本」的项目：人工/工时，以及胶带这类零碎、不好按数量量化的小耗材
# （用户明确要求：这些东西不要求建商品，直接汇总进固定成本并写清金额）
CHARGE_LABOR_WORDS = ("工时", "人工", "手工", "劳务", "打包费", "胶带", "胶布")


def _charge_name(raw: str) -> str:
    """费用项名称归一：去掉列名里夹带的单价与括号说明（「胶带4/30」→「胶带」、「吸水纸0.23」→「吸水纸」）。"""
    s = str(raw or "").strip()
    s = re.sub(r"[（(][^)）]*[)）]", "", s)                      # 括号里的补充说明
    s = re.sub(r"[\d.]+\s*(?:[/／]\s*[\d.]+)?\s*(?:元|块|¥|￥)?", "", s)   # 「4/30」「0.23」这类单价
    s = s.strip(" /／-—,，、:：.·")
    return s or str(raw or "").strip()


def _charge_amount(v) -> float:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return 0.0


def _charge_candidates(db: Session, name: str, limit: int = 6) -> list[Product]:
    """给费用项找候选商品（包材/人工/其他都算），供确认框里手动改。"""
    cands: list[Product] = []
    seen: set[int] = set()
    for cat in ("pack", "labor", ""):
        for p in _line_candidates(db, name, "outbound", cat):
            if p.id not in seen:
                seen.add(p.id)
                cands.append(p)
    return cands[:limit]


def _charge_unit_cost(p: Product, unit: str) -> float:
    """该商品在 unit 单位下的单位成本（先用库存均价，无则参考成本）——用于「按金额反推数量」。"""
    conv = (p.conversions or {}).get(unit or "")
    if not conv:
        return 0.0
    c = float(p.avg_cost or 0.0) or float(p.unit_cost or 0.0)
    return round(c * float(conv), 6)


def _normalize_charges(db: Session, parsed: dict, op_type: str) -> list[dict]:
    """把出库附加项（商品行之外的费用项）归一到确认框里那一行行可改的结构。

    kind 含义（用户在确认框里可以改）：
    - pack：挂在商品上的关联结算（包材/耗材）——有数量就按数量，只给金额就按该商品单位成本反推数量，
      金额仍按给你的那个数记（qty_est 标出来），这样结算表的金额不会因为成本口径不同而跑掉；
    - labor：人工（工时/打包）——有商品也能挂上，但默认按「固定成本」金额记（见下）；
    - express：运费/快递费 —— 按识别金额记一条快递费行（与按重量自动算的金额不同也照记）；
    - fee：固定成本（工时、胶带这类不好量化的）—— 汇总进「固定成本」并写进备注。

    前端把用户改过的 kind / 商品 / 数量 / 单位回传时，这里**以用户的选择为准**。
    """
    if op_type != "outbound":
        return []
    out: list[dict] = []
    seen: set[tuple[str, float]] = set()
    for raw in (parsed.get("charges") or []):
        if not isinstance(raw, dict):
            continue
        name = _charge_name(raw.get("name") or raw.get("product") or "")
        if not name:
            continue
        amount = _charge_amount(raw.get("amount"))
        try:
            qty = round(float(raw.get("quantity") or 0), 6)
        except (TypeError, ValueError):
            qty = 0.0
        unit = _canonical_unit(str(raw.get("unit") or "").strip())
        if amount <= 0 and qty <= 0:
            continue
        key = (name, amount)
        if key in seen:      # 同一行里重复的列
            continue
        seen.add(key)
        is_express = any(w in name for w in CHARGE_EXPRESS_WORDS)
        is_fixed = any(w in name for w in CHARGE_LABOR_WORDS)   # 工时/人工/胶带：默认按金额记固定成本
        cands = [] if is_express else _charge_candidates(db, name)
        # 用户在确认框里选过商品（或服务端唯一命中）→ 用这个商品
        picked = None
        pid_in = int(raw.get("product_id") or 0)
        if pid_in:
            picked = db.get(Product, pid_in)
        if picked is None and cands:
            tight = _tight(name)
            same = [c for c in cands if _tight(c.name) == tight or _pack_key(c.name) == _pack_key(name)]
            if len(same) == 1:
                picked = same[0]
        kind_in = str(raw.get("kind") or "").strip().lower()
        if kind_in in ("pack", "labor", "express", "fee"):
            kind = kind_in
        elif is_express:
            kind = "express"
        elif is_fixed:
            kind = "fee"
        else:
            kind = "pack" if picked is not None else "fee"
        item = {
            "name": name, "amount": amount, "quantity": qty, "unit": unit,
            "kind": kind, "product_id": picked.id if picked else 0,
            "product_name": picked.name if picked else "",
            "category": _product_category(picked) if picked else "",
            "qty_est": False, "unit_cost": 0.0,
            "candidates": [
                {
                    "product_id": c.id, "name": c.name, "category": _product_category(c),
                    "unit": c.default_unit or c.base_unit or "",
                }
                for c in cands
            ],
        }
        if kind in ("pack", "labor"):
            if picked is None:
                item["kind"] = "fee"          # 没商品就只能按金额记（用户可在确认框里挑商品）
            else:
                du = picked.default_unit or picked.base_unit or "个"
                if not item["unit"] or item["unit"] not in (picked.conversions or {}):
                    item["unit"] = du if du in (picked.conversions or {}) else (
                        next(iter(picked.conversions or {}), du)
                    )
                if item["quantity"] <= 0 and amount > 0:
                    # 结算表只写金额的列（泡沫箱 2.2）→ 按该商品单位成本反推数量（2.2 ÷ 1.10 = 2 个），
                    # 金额仍按结算表的数记账（提交时传显式成本），避免成本口径不同把金额改掉
                    cost = _charge_unit_cost(picked, item["unit"])
                    if cost > 0:
                        item["quantity"] = round(amount / cost, 4)
                        item["qty_est"] = True
                        item["unit_cost"] = cost
                if item["quantity"] <= 0:
                    item["kind"] = "fee"      # 没有数量、也反推不出来 → 按金额进固定成本
        out.append(item)
    return out


def _attach_outbound_charges(db: Session, result: dict, parsed: dict,
                             fee_override: float | None = None) -> None:
    """给出库结果补上「关联结算预览 + 固定成本 + 实收金额」，确认框里直接核对（含金额与备注）。

    预览用的就是服务端口径（build_order）：商品自带包装清单自动带出包材/快递，识别到的附加项追加进去，
    所以确认框里看到的金额 = 提交后的金额。fee_override：用户在确认框里直接改过的固定成本。
    """
    charges = _normalize_charges(db, parsed, "outbound")
    # 能挂到商品上的（包材/人工）进关联结算；工时/胶带这类按金额的进固定成本；运费单独按金额记快递费
    pack_items = [c for c in charges if c["kind"] in ("pack", "labor") and c["product_id"] and c["quantity"] > 0]
    fee_items = [c for c in charges if c["kind"] == "fee" and c["amount"] > 0]
    express_items = [c for c in charges if c["kind"] == "express" and c["amount"] > 0]
    fee_total = round(sum(c["amount"] for c in fee_items), 2)
    if fee_override is not None:
        fee_total = round(float(fee_override), 2)
    result["charges"] = charges
    result["fee_total"] = fee_total
    note_items = [*pack_items, *fee_items, *express_items]
    result["fee_note"] = "、".join(f"{c['name']} ¥{c['amount']:.2f}" for c in note_items if c["amount"] > 0)

    sale_lines = [
        {
            "product_id": int(l["product_id"]),
            "unit": (l.get("unit") or "").strip(),
            "quantity": float(l.get("quantity") or 0),
            "price": float(l.get("unit_price") or 0),
        }
        for l in (result.get("lines") or [])
        if l.get("product_id") and not l.get("_deleted")
    ]
    missing = [l for l in (result.get("lines") or []) if not l.get("product_id")]
    # 客户承担的类别：包材/人工/快递费默认全含（与结算表一致），识别到按金额记的固定成本时再加上「固定成本」
    cats = ["material", "labor", "express"] + (["fee"] if fee_total > 0 else [])
    result["settle_cats"] = ",".join(cats)
    result["auto_express"] = not express_items     # 识别到运费就按识别金额记，不再按重量自动加一条
    extra_pack = [
        {
            "product_id": c["product_id"], "unit": c["unit"], "quantity": c["quantity"],
            # 数量是按金额反推出来的（结算表只给了金额）→ 用显式成本保证金额和结算表一致
            "cogs": c["amount"] if c.get("qty_est") else None,
        }
        for c in pack_items
    ]
    if express_items:
        had_express = db.query(Product).filter(Product.category == "快递").first() is not None
        ep = get_or_create_express_product(db)
        if not had_express:
            # 新建的「快递费(自动)」商品必须落库：确认框按 id 引用它提交，随请求回滚就会「关联商品ID不存在」
            db.commit()
        amount = round(sum(c["amount"] for c in express_items), 2)
        extra_pack.append({"product_id": ep.id, "unit": "单", "quantity": 1, "cogs": amount})
    result["extra_pack_lines"] = extra_pack
    if not sale_lines or missing:
        # 商品还没补齐（用户没说是哪个商品 / 有歧义待确认）时先不预览，等确认框里补全后由服务端重算
        result["preview"] = None
        if missing:
            result["preview_hint"] = "有商品还没确认，选好商品后包材/快递/实收金额会自动算出来"
        return
    try:
        order = build_order(
            db, sale_lines, [], fee_total or None,
            bool(result["auto_express"]), allow_self_stock=True,
            extra_pack_lines=extra_pack, settle_cats=cats,
        )
    except Exception as e:  # noqa: BLE001 - 预览失败不该让识别整体失败
        result["preview"] = None
        result["preview_hint"] = f"关联结算预览失败：{e}"
        return
    result["pack_lines"] = [
        {
            "product_id": r["product_id"], "product_name": r["product_name"],
            "unit": r["unit"], "quantity": r["quantity"], "quantity_base": r["quantity_base"],
            "unit_price": r["unit_price"], "amount": r["amount"],
            "category": r.get("category") or "", "settle_cat": r.get("settle_cat") or "",
            "source": "识别" if r.get("manual") else "自动",
        }
        for r in order["pack_lines"]
    ]
    result["preview"] = {
        "amount": order["total_amount"],
        "cogs": order["total_cogs"],
        "pack_cogs": order["pack_cogs"],
        "fee": order["total_fee"],
        "settle_income": order["settle_income"],
        "final_amount": round(order["total_amount"] + order["settle_income"], 2),
        "gross_profit": order["gross_profit"],
    }
    if order.get("warnings"):
        result["warnings"] = list(order["warnings"])
    result["preview_hint"] = "包材/快递/固定成本都按服务端口径算好了：上面金额与提交后一致，可改商品/数量后再提交"


def _build_expense_result(parsed: dict, text: str) -> dict:
    """把「其他收支 / 日常开支」的识别结果规范化（对应 POST /api/other-expenses）。"""
    raw_items = parsed.get("expenses") or parsed.get("lines") or []
    if not raw_items:
        raise HTTPException(400, "未能从描述中提取到其他收支明细，请补充费用类型与金额")
    item_dates = [_safe_date(it.get("date"), None) for it in raw_items if isinstance(it, dict)]
    valid_dates = [x for x in item_dates if x]
    common_date = max(set(valid_dates), key=valid_dates.count) if valid_dates else None
    doc_date = _safe_date(parsed.get("date"), None) or common_date or date.today()
    doc_pay_status = _normalize_pay_status(parsed.get("pay_status"), "paid")
    if doc_pay_status == "partial":
        doc_pay_status = "unpaid"

    out_lines = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        raw_kind = str(it.get("kind") or "expense").strip().lower()
        kind = "income" if raw_kind in ("income", "收入", "其他收入", "补偿", "返利") else "expense"
        cat = str(it.get("category") or it.get("product") or it.get("name") or "").strip()[:32]
        rmk = str(it.get("remark") or "").strip()
        if not cat:
            cat = rmk[:16] if rmk else "其他"
        amt = round(abs(_safe_float(it.get("amount"), 0.0)), 2)
        if amt <= 0:
            # 兼容模型误填成 unit_price / quantity
            amt = round(abs(_safe_float(it.get("unit_price"), 0.0) * max(1.0, _safe_float(it.get("quantity"), 1.0))), 2)
        if amt <= 0:
            continue
        fee = 0.0 if kind == "income" else round(min(max(0.0, _safe_float(it.get("fee"), 0.0)), amt), 2)
        pstat = "paid" if kind == "income" else _normalize_pay_status(it.get("pay_status"), doc_pay_status)
        if pstat == "partial":
            pstat = "unpaid"
        d = (_safe_date(it.get("date"), doc_date) or doc_date).isoformat()
        out_lines.append({
            "kind": kind,
            "category": cat,
            "amount": amt,
            "fee": fee,
            "date": d,
            "pay_status": pstat,
            "paid": (pstat == "paid"),
            "remark": rmk,
        })
    if not out_lines:
        raise HTTPException(400, "未能提取到有效的其他收支金额，请补充每笔开支的金额")
    return {
        "type": "expense",
        "date": doc_date.isoformat(),
        "supplier": "",
        "customer": "",
        "remark": str(parsed.get("remark") or ""),
        "pay_status": doc_pay_status,
        "lines": out_lines,
        "preset_categories": list(dict.fromkeys([*PRESET_CATEGORIES, *INCOME_PRESET_CATEGORIES, "场租", "房租", "生活用品", "餐饮费", "工资"])),
        "raw": text,
    }


def _norm_cost_mode(raw) -> str:
    s = str(raw or "").strip().lower()
    if s in ("auto", "fifo", "均价", "库存均价", "自动"):
        return "auto"
    if s in ("batches", "batch", "批次", "按批次", "入库批次"):
        return "batches"
    if s in ("custom", "manual", "手填", "指定", "进货价"):
        return "custom"
    return ""


def _build_recovery_result(db: Session, parsed: dict, text: str) -> dict:
    """二次转手 / 次货处理 / 货款回收（对接 POST /api/outbounds/quick-recovery）。

    支持多商品共享总重量/总售价（如「40公斤红彩椒和黄彩椒次货，共卖410元」）：
    若未拆分数量/售价或未指明成本核算口径，自动返回 status="need_clarification" 与结构化 questions[]。
    """
    lines_in = parsed.get("lines") or []
    if not lines_in:
        raise HTTPException(400, "未能识别二次转手的商品明细，请补充商品名称")
    doc_date = _safe_date(parsed.get("date"), None) or date.today()
    aliases = _parse_aliases(text)
    total_qty = round(max(0.0, _safe_float(parsed.get("total_quantity"), 0.0)), 4)
    total_rev = round(max(0.0, _safe_float(parsed.get("total_revenue"), 0.0)), 2)
    doc_cost_mode = _norm_cost_mode(parsed.get("cost_mode"))
    customer = str(parsed.get("customer") or "").strip()
    remark = str(parsed.get("remark") or "").strip()

    out_lines = []
    for ln in lines_in:
        if not isinstance(ln, dict):
            continue
        name = str(ln.get("product") or "").strip()
        if aliases and name:
            name = _apply_aliases(name, aliases)
        p = _resolve_inbound_product(db, name) if name else None
        du = (p.default_unit or p.base_unit) if p else (_canonical_unit(str(ln.get("unit") or "").strip()) or "公斤")
        unit = _canonical_unit(str(ln.get("unit") or "").strip()) or du
        qty = round(max(0.0, _safe_float(ln.get("quantity"), 0.0)), 4)
        # 斤 → 公斤换算（与商品默认单位对齐）
        if p and unit == "斤" and du == "公斤" and qty > 0:
            qty = round(qty * 0.5, 4)
            unit = "公斤"
        elif p and du:
            unit = du
        out_price = round(max(0.0, _safe_float(ln.get("out_price") or ln.get("unit_price"), 0.0)), 4)
        rev = round(max(0.0, _safe_float(ln.get("revenue"), 0.0)), 2)
        if rev <= 0 and qty > 0 and out_price > 0:
            rev = round(qty * out_price, 2)
        elif out_price <= 0 and qty > 0 and rev > 0:
            out_price = round(rev / qty, 4)
        in_qty = round(max(0.0, _safe_float(ln.get("in_quantity"), 0.0)), 4)
        in_price = round(max(0.0, _safe_float(ln.get("in_price"), 0.0)), 4)
        cm = _norm_cost_mode(ln.get("cost_mode")) or doc_cost_mode
        cost_up = _safe_float(ln.get("cost_unit_price"), -1.0)
        if cost_up >= 0 and not cm:
            cm = "custom"
        avg_cost = _product_avg_cost_display(p)
        conv_f = float((p.conversions or {}).get(du) or 1.0) if p else 1.0
        stock_disp = round((float(p.stock or 0.0) / conv_f), 4) if p else 0.0
        batches = _product_recent_batches(db, p, limit=8) if p else []
        d = (_safe_date(ln.get("date"), doc_date) or doc_date).isoformat()
        out_lines.append({
            "product_id": p.id if p else 0,
            "product_name": p.name if p else name,
            "recognized_name": name,
            "matched": bool(p),
            "unit": unit,
            "quantity": qty,
            "out_price": out_price,
            "revenue": rev,
            "in_quantity": in_qty,
            "in_price": in_price,
            "cost_mode": cm,
            "cost_unit_price": round(cost_up, 4) if cost_up >= 0 else None,
            "batch_ids": [],
            "avg_cost": avg_cost,
            "stock_display": stock_disp,
            "batches": batches,
            "date": d,
            "customer": str(ln.get("customer") or customer).strip(),
            "remark": str(ln.get("remark") or remark).strip(),
        })

    if not out_lines:
        raise HTTPException(400, "未能提取到有效的二次转手商品")

    # 单商品且给了顶层总量/总价时直接补到该行
    if len(out_lines) == 1:
        x = out_lines[0]
        if x["quantity"] <= 0 and total_qty > 0:
            x["quantity"] = total_qty
        if x["revenue"] <= 0 and total_rev > 0:
            x["revenue"] = total_rev
            if x["quantity"] > 0:
                x["out_price"] = round(x["revenue"] / x["quantity"], 4)

    # 确定性规则检查：是否需要向用户追问拆分 & 成本口径
    sum_qty = round(sum(x["quantity"] for x in out_lines), 4)
    sum_rev = round(sum(x["revenue"] for x in out_lines), 2)
    need_split = (
        len(out_lines) > 1
        and (
            any(x["quantity"] <= 0 for x in out_lines)
            or (total_qty > 0 and abs(sum_qty - total_qty) > 0.01)
            or (total_rev > 0 and any(x["revenue"] <= 0 for x in out_lines))
        )
    )
    need_cost_plan = any(x["in_quantity"] <= 0 and not x["cost_mode"] for x in out_lines)

    questions = []
    if need_split:
        questions.append({
            "id": "split",
            "kind": "split",
            "title": "请确认各商品的卖出数量与金额拆分",
            "hint": "可点击「均分」或「按当前库存比例分」，也可直接手动填写",
            "total_quantity": total_qty or sum_qty,
            "total_revenue": total_rev or sum_rev,
            "unit": out_lines[0]["unit"] or "公斤",
        })
    if need_cost_plan:
        questions.append({
            "id": "cost_plan",
            "kind": "cost_plan",
            "title": "这批货的成本按哪种方案核算？",
            "hint": "不同方案只影响本次转手的毛利核算口径，系统会精确按所选方案锁定成本",
            "options": [
                {"value": "auto", "label": "① 按当前库存均价 / FIFO 自动结转", "desc": "系统按现有库存先进先出自动结转成本"},
                {"value": "batches", "label": "② 按指定入库批次成本结转", "desc": "从下方勾选对应的入库批次，按批次加权到岸价核算"},
                {"value": "custom", "label": "③ 手动输入进货单价", "desc": "直接填这批货的进货单价（元/单位）"},
            ],
        })

    # 若不需追问，默认补齐 auto 与预计成本/毛利
    for x in out_lines:
        if not x["cost_mode"] and not need_cost_plan:
            x["cost_mode"] = "auto"
        est_up = (
            float(x["cost_unit_price"])
            if (x["cost_mode"] in ("custom", "batches") and x["cost_unit_price"] is not None)
            else float(x["avg_cost"] or 0.0)
        )
        x["est_cogs"] = round(x["quantity"] * est_up, 2)
        x["est_profit"] = round(x["revenue"] - x["est_cogs"], 2)

    return {
        "type": "recovery",
        "status": "need_clarification" if questions else "ready",
        "questions": questions,
        "date": doc_date.isoformat(),
        "supplier": "",
        "customer": customer,
        "remark": remark,
        "total_quantity": total_qty or sum_qty,
        "total_revenue": total_rev or sum_rev,
        "lines": out_lines,
        "raw": text,
    }


def _build_discount_result(db: Session, parsed: dict, text: str) -> dict:
    """线下折让 / 价格优惠（对接 POST /api/outbounds/price-discount）。"""
    lines_in = parsed.get("lines") or []
    if not lines_in:
        raise HTTPException(400, "未能识别折让商品与金额，请补充商品名和折让金额")
    doc_date = _safe_date(parsed.get("date"), None) or date.today()
    aliases = _parse_aliases(text)
    customer = str(parsed.get("customer") or "").strip()
    remark = str(parsed.get("remark") or "").strip()
    out_lines = []
    for ln in lines_in:
        if not isinstance(ln, dict):
            continue
        name = str(ln.get("product") or "").strip()
        if aliases and name:
            name = _apply_aliases(name, aliases)
        p = _resolve_outbound_product(db, name) if name else None
        amt = round(abs(_safe_float(ln.get("discount_amount") or ln.get("amount") or ln.get("unit_price"), 0.0)), 2)
        if amt <= 0:
            continue
        qty = round(max(0.0, _safe_float(ln.get("qty") or ln.get("quantity"), 0.0)), 4)
        per_unit = round(amt / qty, 4) if qty > 0 else 0.0
        d = (_safe_date(ln.get("date"), doc_date) or doc_date).isoformat()
        out_lines.append({
            "product_id": p.id if p else 0,
            "product_name": p.name if p else name,
            "recognized_name": name,
            "matched": bool(p),
            "discount_amount": amt,
            "qty": qty,
            "per_unit_discount": per_unit,
            "date": d,
            "customer": str(ln.get("customer") or customer).strip(),
            "remark": str(ln.get("remark") or remark).strip(),
        })
    if not out_lines:
        raise HTTPException(400, "未能提取到有效的折让金额（需大于 0）")
    return {
        "type": "discount",
        "status": "ready",
        "date": doc_date.isoformat(),
        "supplier": "",
        "customer": customer,
        "remark": remark,
        "lines": out_lines,
        "raw": text,
    }


def _build_pay_settle_result(db: Session, parsed: dict, text: str) -> dict:
    """赊欠结清 / 待付款账单核销（对接 POST /api/payables/pay）。"""
    doc_date = _safe_date(parsed.get("date"), None) or date.today()
    kw = str(parsed.get("keyword") or parsed.get("supplier") or parsed.get("customer") or "").strip()
    pay_amount = round(max(0.0, _safe_float(parsed.get("pay_amount") or parsed.get("amount"), 0.0)), 2)
    fee = round(max(0.0, _safe_float(parsed.get("fee"), 0.0)), 2)
    bills = _query_unpaid_bills(db, kw, limit=25)
    if not bills and kw:
        # 关键词过细没命中时，兜底返回全部未结清账单让用户勾选
        bills = _query_unpaid_bills(db, "", limit=25)
    raw_ids = {int(x) for x in (parsed.get("bill_ids") or []) if str(x).isdigit()}
    selected_bills = [b for b in bills if b["id"] in raw_ids] if raw_ids else ([] if len(bills) != 1 else bills)
    for b in bills:
        b["selected"] = any(s["id"] == b["id"] and s["kind"] == b["kind"] for s in selected_bills)
    need_pick = (len(bills) > 1 and not selected_bills) or (len(bills) == 0)
    questions = []
    if need_pick:
        questions.append({
            "id": "bill_pick",
            "kind": "bill_pick",
            "title": "请选择本次要结清核销的待付款账单",
            "hint": (f"本次付款参考金额 ¥{pay_amount:.2f}，请勾选对应的未结清账单" if pay_amount > 0 else "勾选本次已支付结清的账单"),
            "pay_amount": pay_amount,
        })
    return {
        "type": "pay_settle",
        "status": "need_clarification" if questions else "ready",
        "questions": questions,
        "date": doc_date.isoformat(),
        "keyword": kw,
        "pay_amount": pay_amount,
        "fee": fee,
        "remark": str(parsed.get("remark") or "").strip(),
        "lines": bills,
        "raw": text,
    }


def _build_multi_result(db: Session, parsed: dict, text: str) -> dict:
    """一句话混合多类操作（如同时录入库单 + 其他开支）：逐个规范化后统一返回。"""
    raw_actions = parsed.get("actions") or []
    if not raw_actions:
        raise HTTPException(400, "未能识别复合操作明细")
    doc_date = _safe_date(parsed.get("date"), None) or date.today()
    built = []
    for act in raw_actions:
        if not isinstance(act, dict):
            continue
        if not act.get("date"):
            act["date"] = doc_date.isoformat()
        try:
            sub = _build_result(db, act, text)
            built.append(sub)
        except HTTPException:
            continue
    if not built:
        raise HTTPException(400, "复合指令中没有可执行的有效明细")
    if len(built) == 1:
        return built[0]
    return {
        "type": "multi",
        "status": "ready",
        "date": doc_date.isoformat(),
        "remark": str(parsed.get("remark") or "").strip(),
        "actions": built,
        "lines": [ln for a in built for ln in (a.get("lines") or [])],
        "raw": text,
    }


def _build_result(db: Session, parsed: dict, text: str) -> dict:
    """把模型抽取结果规范化：校验类型/日期，匹配商品，换算单位。

    text（补充说明）里若写了「别名 -> 正式名称」对应关系，会在匹配前先改写商品名，
    这样用户粘贴票据后可以补一句「京东8号->8号纸箱」来纠正识别结果。
    """
    op_type = str(parsed.get("type", "")).strip().lower()
    if op_type in ("multi", "composite", "混合"):
        return _build_multi_result(db, parsed, text)
    if op_type in ("recovery", "quick_recovery", "quick-recovery", "二次转手", "转手", "货款回收", "次货处理"):
        return _build_recovery_result(db, parsed, text)
    if op_type in ("discount", "price_discount", "price-discount", "折让", "优惠", "价格折让"):
        return _build_discount_result(db, parsed, text)
    if op_type in ("pay_settle", "settle", "payable", "核销", "还款", "结清"):
        return _build_pay_settle_result(db, parsed, text)
    if op_type in ("expense", "other_expense", "other-expense", "其他收支", "其他开支", "开支"):
        return _build_expense_result(parsed, text)
    if op_type not in ("inbound", "outbound", "stocktake"):
        raise HTTPException(400, "无法识别业务类型（入库 / 出库 / 盘点 / 其他收支 / 二次转手 / 折让 / 账单核销），请换个说法")
    lines_in = parsed.get("lines") or []
    if not lines_in:
        raise HTTPException(400, "未能从描述中提取商品明细，请补充商品名称、数量与价格")

    aliases = _parse_aliases(text)
    # ---- 日期：顶层（表头）日期 + 逐行（单据）日期 ----
    # 对账单/汇总送货单每行各有「单据日期」，只取表头会全部落成同一天（用户反馈过这个问题）。
    line_dates = [_safe_date(ln.get("date"), None) for ln in lines_in]
    valid_line_dates = [x for x in line_dates if x]
    # 顶层缺失时，用出现最多的行日期兜底
    common_date = max(set(valid_line_dates), key=valid_line_dates.count) if valid_line_dates else None
    doc_date = _safe_date(parsed.get("date"), None) or common_date or date.today()
    # ---- 付款状态：没识别到赊欠/应付/未付/部分付款时才默认 paid ----
    doc_pay_status = _normalize_pay_status(parsed.get("pay_status"), "paid")
    doc_paid_amount = round(max(0.0, _safe_float(parsed.get("paid_amount"), 0.0)), 2)
    if doc_pay_status == "paid" and doc_paid_amount > 0:
        doc_pay_status = "partial"
    lines = []
    for ln in lines_in:
        name = ln.get("product", "")
        if aliases:
            real_name = _apply_aliases(name, aliases)
            if real_name != name:
                ln["product"] = real_name      # 按补充说明换成正式名称
                name = real_name
        cat = _normalize_category(ln.get("category", ""))
        if not cat:
            cat = _guess_category(name)
        p = _resolve_line(db, name, op_type, cat)
        auto = False
        cands = _line_candidates(db, name, op_type, cat)
        if cat == "pack":
            # 包材判定分四级，优先级从高到低：
            #   ① 同名（忽略空白）：票据「8号拖箱」必须命中档案里的「8号拖箱」，绝不串到「8号纸箱」
            #   ② 去「箱/纸/拖」后等价且唯一：「3号箱」→「3号纸箱」；「纸箱3号箱」（票据两列拼起来）→「3号纸箱」
            #   ③ 前缀近似且唯一，且只认「档案名更长」这一向：「松茸6号」→「松茸6号箱」
            #      （反向 = 识别名更长，说明多了实义词，如「7号玉米纸箱」vs「7号纸箱」，是另一种包材，
            #        不能配 —— 否则会静默记到普通纸箱上、也不会新建商品）
            #   ④ 同编号多箱型时按名称里的箱型词定位：「纸箱8号箱」→「8号纸箱」
            # 仍剩多个候选（如「8号箱」同时对上 8号纸箱 / 8号拖箱）才算歧义，交给用户挑选。
            qname = _tight(name)
            qkey = _pack_key(name)
            exact_name = [c for c in cands if _tight(c.name) == qname]
            loose = [c for c in cands if c not in exact_name and _pack_key(c.name) == qkey]
            sub = [
                c for c in cands
                if c not in exact_name and c not in loose
                and _pack_key(c.name) != qkey
                and _pack_key(c.name).startswith(qkey)
            ]
            cands = exact_name + loose + sub
            # 识别名里写了箱型词（纸箱/拖箱）时，同箱型的候选排前面
            narrowed = _narrow_by_pack_type(name, loose or sub)
            if narrowed:
                others = [c for c in cands if all(c.id != n.id for n in narrowed)]
                cands = narrowed + others
            if exact_name:
                exact_hit = True
                p = exact_name[0]
            elif len(loose) == 1:
                exact_hit = True
                p = loose[0]
            elif not loose and len(sub) == 1:
                exact_hit = True
                p = sub[0]
            elif len(narrowed) == 1:
                # 同编号有多个箱型候选（如「8号纸箱」「8号拖箱」）：
                # 识别名里带了箱型词就能唯一定位（「纸箱8号箱」→「8号纸箱」），直接采信
                exact_hit = True
                p = narrowed[0]
            else:
                exact_hit = False
                p = None       # 没有/有多个等价 → 交由用户选择
        else:
            name_t = _tight(name)
            # 只是「包含」关系、且计量单位体系也对不上（票据「瓶」vs 商品「公斤」）的候选直接剔除：
            # 那不是同一个货品，应该按新品类处理（如「冻干黑花生 464 瓶」不该塞进「黑花生」）。
            raw_unit = ln.get("unit", "")
            cands = [
                c for c in cands
                if _tight(c.name) == name_t or _tight(c.name).startswith(name_t)
                or not _unit_incompatible(c, raw_unit)
            ]
            exact_name = [c for c in cands if _tight(c.name) == name_t]
            # 「票据名是商品名的前缀」算可靠命中：如「香菇」→「香菇干货」、「七彩花生米」→「七彩花生米（去壳）」。
            # 反之（票据「冻干黑花生」落到商品「黑花生」）只是「包含」命中，商品可能不是同一个，
            # 不能静默采信，必须标成待确认让用户核对（否则会把 A 商品的数量记到 B 商品上）。
            prefix = [c for c in cands if c not in exact_name and _tight(c.name).startswith(name_t)]
            rest = [c for c in cands if c not in exact_name and c not in prefix]
            cands = exact_name + prefix + rest
            if exact_name:
                exact_hit = True
                p = exact_name[0]
            elif len(prefix) == 1:
                exact_hit = True
                p = prefix[0]
            elif prefix:
                exact_hit = False
                p = None                  # 多个前缀候选（如「黑花生」对上「黑花生米（去壳）」等）→ 用户挑
            elif p is not None and _tight(p.name).startswith(name_t):
                exact_hit = True          # 分类内没命中但全局命中了前缀同名（罕见）
            else:
                exact_hit = False         # 仅「包含」命中 → 交给用户确认
            # p 是被剔除的模糊候选（或单位对不上）时，不再沿用
            if p is not None and all(c.id != p.id for c in cands):
                p = None
        similar = [c for c in cands if c.id != (p.id if p else None)]
        # 非完全命中（含仅「包含」命中）或存在其他候选 => 歧义：不自动新增，交由用户确认
        ambiguous = (not exact_hit) and (p is not None or bool(similar))
        pending_new = None
        if p is None and not ambiguous and op_type in ("inbound", "stocktake"):
            # 入库 / 盘点遇到的新物品（无任何相似商品）：识别阶段只生成「待新增档案」预览，绝不写库。
            # 用户点「确认提交」时才真正建档（见 materialize_products），取消则不产生任何商品/包材数据。
            pending_new = _new_product_meta(_tight(name), cat or "stock")
            auto = True
        category = _product_category(p) if p else (cat or "")
        ln_out = _normalize_line(db, p, ln, op_type, auto_created=auto, category=category)
        ln_out["ambiguous"] = ambiguous
        if ambiguous and p is not None and all(c.id != p.id for c in cands):
            cands = [p] + cands      # 保证默认选中的那一个一定在候选列表里
        ln_out["candidates"] = (
            [
                {
                    "product_id": c.id,
                    "name": c.name,
                    "category": _product_category(c),
                    "unit": c.default_unit or c.base_unit,
                    "last_price": _last_price_default(db, c, op_type),  # 供前端选中候选后回填价格
                }
                for c in cands
            ]
            if ambiguous else []
        )
        if pending_new:
            ln_out["product_name"] = pending_new["name"]     # 用归一后的名称（去掉模型多余空格）
            ln_out["new_product"] = {**pending_new, "unit": _canonical_unit(ln.get("unit")) or "个"}
            ln_out["hint"] = (
                f"🆕 系统暂无此商品，确认提交后将新增到「{pending_new['category_label']}」，"
                f"新商品没有历史价，请填写单价（取消不会创建）"
            )
        if ambiguous:
            names = "、".join(c["name"] for c in ln_out["candidates"])
            rec = ln_out.get("recognized_name") or name
            only_approx = not any(_tight(c["name"]) == _tight(rec) for c in ln_out["candidates"])
            if only_approx:
                ln_out["hint"] = (
                    f"⚠ 没有与「{rec}」完全同名的商品，最接近的是（{names}），"
                    f"请确认识别对没有（不是同一商品时，可在下拉里选「🆕 新建」）"
                )
            else:
                ln_out["hint"] = f"⚠ 识别到多个相似商品（{names}），请确认选哪一个"
            # 歧义行也先按默认候选（列表第一个，即前端默认选中的那个）的最近价填入，
            # 免得用户看到空单价；用户改选其他候选时前端会跟着刷新。
            if not ln_out["unit_price"] and ln_out["candidates"] and ln_out["candidates"][0]["last_price"]:
                first = ln_out["candidates"][0]
                ln_out["unit_price"] = first["last_price"]
                ln_out["price_defaulted"] = True
                ln_out["hint"] += f"；已按默认候选「{first['name']}」最近价 {first['last_price']} 填入，请核对"
        # 该行的单据日期（没有就用顶层/表头日期），提交时按行落到各自单据上
        ln_out["date"] = (_safe_date(ln.get("date"), doc_date) or doc_date).isoformat()
        # 该行的付款状态与入库附加费用（没有识别到赊欠/应付/部分付款时才默认已付款）
        ln_pay_status = _normalize_pay_status(ln.get("pay_status"), doc_pay_status)
        ln_paid_amount = round(max(0.0, _safe_float(ln.get("paid_amount"), 0.0)), 2)
        if ln_pay_status == "paid" and ln_paid_amount > 0:
            ln_pay_status = "partial"
        if ln_pay_status != "partial":
            ln_paid_amount = 0.0
        ln_out["pay_status"] = ln_pay_status
        ln_out["paid"] = (ln_pay_status == "paid")
        ln_out["paid_amount"] = ln_paid_amount
        if op_type == "inbound":
            ln_out["adjust_amount"] = round(_safe_float(ln.get("adjust_amount"), 0.0), 2)
            ln_out["freight"] = round(max(0.0, _safe_float(ln.get("freight"), 0.0)), 2)
            ln_out["handling"] = round(max(0.0, _safe_float(ln.get("handling"), 0.0)), 2)
            ln_out["fee"] = round(max(0.0, _safe_float(ln.get("fee"), 0.0)), 2)
        # 盘点：算好「当前库存 / 增减量 / 盘点后」，确认框里显示并可修改；
        # 提交走既有 /api/adjust 的 +/- 增减模式（不做覆盖）
        if op_type == "stocktake":
            _conv = (p.conversions or {}) if p is not None else {}
            _du = (p.default_unit or p.base_unit) if p is not None else (ln_out.get("unit") or "")
            _f = _conv.get(_du, 1) or 1
            _before = round(((p.stock or 0) / _f) if p is not None else 0.0, 4)
            _qty = round(float(ln_out.get("quantity") or 0), 4)
            # 默认按「实盘数 − 当前库存」算增减；用户明确说了增减（rel=true）时，数量本身就是增减量
            _adjust = _qty if ln.get("rel") else round(_qty - _before, 4)
            ln_out["stock_before"] = _before
            ln_out["stock_unit"] = _du
            ln_out["stock_adjust"] = _adjust
            ln_out["stock_after"] = round(_before + _adjust, 4)
            # 实盘数（原始识别值）：用户在确认框里换成别的商品后，前端据此重新算增减量
            # （否则会拿新商品的实盘数去减旧商品的库存，增减量就错了）
            ln_out["stock_counted"] = None if ln.get("rel") else _qty
            ln_out["stock_rel"] = bool(ln.get("rel"))
            ln_out["unit_price"] = 0.0
            ln_out["hint"] = f"当前库存 {_before:g}{_du}，调整 {_adjust:+g}{_du} → 盘点后 {_before + _adjust:g}{_du}"
        lines.append(ln_out)

    # 同种商品合并成一行（数量累加）：避免同一个商品上反复调整（盘点尤其必须）
    lines = _merge_duplicate_lines(lines, op_type)

    # 入库：整单级别的附加费用（运费/装卸费/手续费/抹零调整）与部分付款金额落到明细行
    if op_type == "inbound" and lines:
        fee_specs = (
            ("adjust_amount", "金额调整", True),
            ("freight", "运费", False),
            ("handling", "装卸费", False),
            ("fee", "转账手续费", False),
        )
        attached_notes = []
        for fk, flabel, allow_neg in fee_specs:
            val = _safe_float(parsed.get(fk), 0.0)
            val = round(val if allow_neg else max(0.0, val), 2)
            if val != 0 and not any(_safe_float(x.get(fk), 0.0) != 0 for x in lines):
                lines[0][fk] = val
                attached_notes.append(f"{flabel} {val:+g}" if allow_neg else f"{flabel} ¥{val:g}")
        if attached_notes and len(lines) > 1:
            note = "已将整单 " + "、".join(attached_notes) + " 暂挂到第 1 行，可按需移到其他行"
            lines[0]["hint"] = (lines[0].get("hint") + "；" if lines[0].get("hint") else "") + note

        # 零数量费用入库单（仅记运费/装卸/手续费，不增库存）：清除自动补的参考单价，并给出明确说明
        for x in lines:
            extra_fee = float(x.get("freight") or 0) + float(x.get("handling") or 0) + float(x.get("fee") or 0)
            if float(x.get("quantity") or 0) == 0 and extra_fee > 0:
                x["fee_only"] = True
                if x.get("price_defaulted"):
                    x["unit_price"] = 0.0
                    x["price_defaulted"] = False
                fee_tip = "零数量费用单（仅记运费/装卸/手续费，不增库存；提交后按商品批次待摊或计入成本）"
                if fee_tip not in (x.get("hint") or ""):
                    x["hint"] = (x.get("hint") + "；" if x.get("hint") else "") + fee_tip

        # 整单部分付款（顶层给了 paid_amount，且行上没分别写 paid_amount）：按行顺序分配，保持总已付精确一致
        if doc_pay_status == "partial" and doc_paid_amount > 0 and not any(_safe_float(x.get("paid_amount"), 0.0) > 0 for x in lines):
            rem = doc_paid_amount
            for x in lines:
                if x.get("pay_status") != "partial":
                    continue
                due = round(
                    float(x.get("quantity") or 0) * float(x.get("unit_price") or 0)
                    + float(x.get("adjust_amount") or 0)
                    + float(x.get("freight") or 0)
                    + float(x.get("handling") or 0)
                    + float(x.get("fee") or 0),
                    2,
                )
                if rem <= 0.005:
                    x["pay_status"] = "unpaid"
                    x["paid"] = False
                    x["paid_amount"] = 0.0
                elif due > 0 and rem >= due - 0.005:
                    x["pay_status"] = "paid"
                    x["paid"] = True
                    x["paid_amount"] = 0.0
                    rem = round(max(0.0, rem - due), 2)
                else:
                    x["pay_status"] = "partial"
                    x["paid"] = False
                    x["paid_amount"] = round(rem, 2)
                    rem = 0.0

        # 单行部分付款校验：若已付金额 >= 应付金额（且应付 > 0），归为已付款
        for x in lines:
            if x.get("pay_status") == "partial":
                due = round(
                    float(x.get("quantity") or 0) * float(x.get("unit_price") or 0)
                    + float(x.get("adjust_amount") or 0)
                    + float(x.get("freight") or 0)
                    + float(x.get("handling") or 0)
                    + float(x.get("fee") or 0),
                    2,
                )
                pa = round(max(0.0, _safe_float(x.get("paid_amount"), 0.0)), 2)
                if due > 0 and pa >= due - 0.005:
                    x["pay_status"] = "paid"
                    x["paid"] = True
                    x["paid_amount"] = 0.0
                else:
                    x["paid"] = False
                    x["paid_amount"] = pa

    result = {
        "type": op_type,
        "date": doc_date.isoformat(),
        "supplier": str(parsed.get("supplier") or ""),
        "customer": str(parsed.get("customer") or ""),
        "remark": str(parsed.get("remark") or ""),
        "pay_status": doc_pay_status,
        "lines": lines,
        "raw": text,
    }
    # 出库：顺手把「包材/快递/固定成本」按服务端口径算出来（确认框直接核对金额，见 _attach_outbound_charges）
    if op_type == "outbound":
        _attach_outbound_charges(db, result, parsed)
    return result


@router.post("/parse")
def parse_ai(data: ParseIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    text = (data.text or "").strip()
    if not text:
        raise HTTPException(400, "请输入描述文字")
    quick = _quick_parse_text(text)
    if quick:
        try:
            return _build_result(db, quick, text)
        except HTTPException:
            raise
    cfg = _llm_config()
    if not cfg.get("api_key"):
        raise HTTPException(400, "未配置 LLM（product_rules.json 的 llm 段）")
    try:
        parsed = _extract_json(_chat_agent(cfg, SYSTEM_PROMPT, _user_msg(text), db))
        return _build_result(db, parsed, text)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"调用/解析大模型失败：{type(e).__name__}: {e}")


def _ai_review_title(result: dict, fallback: str) -> str:
    lines = (result or {}).get("lines") or []
    if lines:
        first = lines[0]
        nm = str(first.get("product_name") or first.get("recognized_name") or "商品").strip()
        qty = first.get("quantity")
        unit = str(first.get("unit") or "").strip()
        base = f"{nm} {qty}{unit}".strip()
        return (f"{base} 等{len(lines)}项" if len(lines) > 1 else base)[:240]
    return (fallback or "AI 入库识别")[:240]


def _stream_consensus_review(
    *,
    db: Session,
    cfg: dict,
    source: str,
    wh_key: str,
    wh_name: str,
    op_name: str,
    result: dict,
    system_prompt: str,
    base_user_content,
    raw_text: str,
    image_url: str = "",
    max_tokens: int = 2400,
    pass1_model: str = "",
):
    """对工作台 AI 入库结果执行「多轮独立识别 + 专家团会审」，无异议则直接入库并落留痕。

    作为生成器产出阶段提示字典（供 SSE 推送），结果直接回写进 `result["review"]` 与 `result["auto_inbound"]`。
    """
    auto_cfg = consensus_mod.get_auto_review_config()
    if not (auto_cfg.get("enabled") and auto_cfg.get("ai_input_enabled")):
        return
    if (result or {}).get("type") != "inbound" or not (result or {}).get("lines"):
        return

    total_passes = max(2, int(auto_cfg.get("passes") or 2))
    llm_model = str(cfg.get("model") or "")
    pass_items = [
        {"pass": 1, "warehouse_key": wh_key, "draft": result, "model": pass1_model or llm_model},
    ]

    for pno in range(2, total_passes + 1):
        yield {"stage": f"🔍 交叉复核中（第 {pno}/{total_passes} 轮独立识别）…"}
        extra_note = "\n\n【独立复核要求】请从头对照原始内容/票据图片，独立核对每一项商品、数量、单位、单价、日期、运费与付款状态，切勿漏项或误读。"
        if isinstance(base_user_content, list):
            p_content = [dict(x) for x in base_user_content]
            if p_content and p_content[0].get("type") == "text":
                p_content[0]["text"] = str(p_content[0].get("text") or "") + extra_note
        else:
            p_content = str(base_user_content) + extra_note
        try:
            raw_i = _chat_agent(
                cfg,
                system_prompt,
                p_content,
                db,
                max_rounds=3,
                max_tokens=max_tokens,
                temperature=0.25 if pno == 2 else 0.35,
            )
            parsed_i = _extract_json(raw_i) if raw_i.strip() else {}
            draft_i = _build_result(db, parsed_i or {}, raw_text or "(图片票据识别)")
            pass_items.append({"pass": pno, "warehouse_key": wh_key, "draft": draft_i, "model": llm_model})
        except Exception as exc:  # noqa: BLE001
            log.warning("[ai_review] pass %d failed: %s", pno, exc)
            pass_items.append({"pass": pno, "warehouse_key": wh_key, "draft": {"type": "error", "lines": []}, "model": llm_model})

    cmp_res = consensus_mod.compare_inbound_passes(pass_items, db, auto_cfg)
    panel_res = None
    auto_ids: list[int] = []
    auto_codes: list[str] = []
    verdict = "need_review"
    verdict_summary = "；".join(cmp_res.get("disagreements") or [])[:240] or "多轮识别未达成一致，转人工审核"

    if cmp_res.get("consensus"):
        yield {"stage": "👨‍⚖️ 专家团会审中（票据核验 / 仓储商品 / 财务风控）…"}
        img_paths = []
        if image_url:
            p = UPLOAD_DIR / Path(image_url).name
            if p.is_file():
                img_paths.append(p)
        panel_res = consensus_mod.run_expert_panel(
            source_label=f"工作台 AI 录入（{wh_name}）",
            source_text=raw_text or "(票据图片识别)",
            image_paths=img_paths,
            warehouse_key=wh_key,
            warehouse_name=wh_name,
            draft=result,
            price_context=cmp_res.get("price_context") or [],
        )
        if panel_res.get("unanimous"):
            yield {"stage": "✅ 专家团全票无异议，正在自动入库…"}
            try:
                exec_res = consensus_mod.execute_auto_inbound(
                    wh_key,
                    result,
                    remark_prefix="AI专家团多轮评审自动入库",
                    attachment_urls=[image_url] if image_url else [],
                    operator=f"AI专家团({op_name})"[:32],
                    sync_to_ledger=bool(auto_cfg.get("sync_to_ledger", True)),
                )
                auto_ids = exec_res["inbound_ids"]
                auto_codes = exec_res["inbound_codes"]
                verdict = "auto_approved"
                verdict_summary = f"{len(pass_items)} 轮独立识别一致，3 位专家全票无异议，已自动入库（{'、'.join(auto_codes)}）"
            except Exception as aexc:  # noqa: BLE001
                log.exception("[ai_review] auto inbound failed: %s", aexc)
                verdict = "need_review"
                verdict_summary = f"自动入库写入异常，已安全转人工审核：{aexc}"[:240]
        else:
            verdict_summary = str(panel_res.get("summary") or "专家团提出异议，转人工审核")

    review_payload = consensus_mod.build_review_record_payload(
        cmp_res=cmp_res,
        panel_res=panel_res,
        verdict=verdict,
        verdict_summary=verdict_summary,
        auto_inbound_ids=auto_ids,
        auto_inbound_codes=auto_codes,
    )

    # 持久化留痕到中央库（无论是否自动入库，均保留完整评审记录，供回溯或驳回重判）
    rec_id = 0
    cdb = get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    try:
        rec = AiReviewRecord(
            source=source,
            warehouse_key=wh_key,
            status="auto_confirmed" if verdict == "auto_approved" else "need_review",
            title=_ai_review_title(result, raw_text),
            input_text=(raw_text or "")[:4000],
            image_url=image_url or "",
            draft_json=json.dumps(result, ensure_ascii=False),
            review_json=json.dumps(review_payload, ensure_ascii=False),
            inbound_ids=",".join(str(x) for x in auto_ids),
            operator=op_name,
            created_at=datetime.now(),
            updated_at=datetime.now(),
        )
        cdb.add(rec)
        cdb.commit()
        cdb.refresh(rec)
        rec_id = rec.id
    except Exception as rexc:  # noqa: BLE001
        log.warning("[ai_review] save AiReviewRecord failed: %s", rexc)
    finally:
        cdb.close()

    result["review"] = review_payload
    result["review_record_id"] = rec_id
    if verdict == "auto_approved":
        result["auto_inbound"] = {
            "record_id": rec_id,
            "inbound_ids": auto_ids,
            "inbound_codes": auto_codes,
            "warehouse_key": wh_key,
            "warehouse_name": wh_name,
        }


@router.post("/parse/stream")
def parse_stream(data: ParseIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """流式解析：优先返回本地快速识别结果，随后补全大模型精修结果；开启专家团评审时无异议可直接自动入库。"""
    text = (data.text or "").strip()
    if not text:
        raise HTTPException(400, "请输入描述文字")
    cfg = _llm_config()
    if not cfg.get("api_key"):
        raise HTTPException(400, "未配置 LLM（product_rules.json 的 llm 段）")
    wh_key = get_current_key()
    wh_name = current_warehouse_name(wh_key)
    op_name = user.name or user.username or "管理员"

    def event(obj: dict) -> str:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

    def gen():
        try:
            # 记忆：这次说的若是「别名对应 / 装箱换算」这类规则，自动记下来（回执推给前端提示）
            for _note, _src in ((text, "text"), (data.hint, "hint")):
                _mem = _remember_note(db, _note, _src)
                if _mem and (_mem.get("added") or _mem.get("reactivated")):
                    yield event({"memory": _mem})
            user_msg = _user_msg(text) + _memory_block(db, text) + _followup_block(data.prev, data.hint)
            # 追问（连续对话）时不走本地快速识别：用户要的是按他的要求重新识别，规则式解析满足不了
            if not (data.hint or "").strip():
                quick = _quick_parse_text(text)
                if quick:
                    try:
                        quick_result = _build_result(db, quick, text)
                        if data.auto_review and quick_result.get("type") == "inbound":
                            for ev in _stream_consensus_review(
                                db=db, cfg=cfg, source="ai_text", wh_key=wh_key, wh_name=wh_name,
                                op_name=op_name, result=quick_result, system_prompt=SYSTEM_PROMPT,
                                base_user_content=user_msg, raw_text=text, max_tokens=1600, pass1_model="quick_rule",
                            ):
                                yield event(ev)
                        # 本地快速识别已成功：直接返回
                        yield event({"result": quick_result, "source": "quick", "confidence": "high"})
                        return
                    except HTTPException:
                        pass
            yield event({"stage": "正在调用大模型识别…" if not (data.hint or "").strip()
                         else "正在按你的要求重新识别…"})
            buf = ""
            # agent：模型可调只读工具查本仓商品资料（见 AI_TOOLS / _run_ai_tool 的权限边界）
            for kind, piece in _chat_stream_agent(cfg, SYSTEM_PROMPT, user_msg, db, max_tokens=1600):
                if kind == "think":
                    yield event({"think": piece})     # 模型的思考过程，实时展示
                elif kind == "content":
                    buf += piece
                    yield event({"delta": piece})     # 正式输出
                else:
                    yield event({"stage": f"🤖 {piece}"})   # 正在查本仓商品资料
            parsed = None
            try:
                parsed = _extract_json(buf)
            except Exception:  # noqa: BLE001
                parsed = None
            has_payload = bool(
                parsed and (
                    parsed.get("lines") or parsed.get("expenses") or parsed.get("actions")
                    or str(parsed.get("type") or "").strip().lower() in ("pay_settle", "settle", "payable")
                )
            )
            if not has_payload:
                # 工具没查到、模型也没给出明细 → 再跑一次「不用工具」，让它照票据原文输出（走新建流程）
                yield event({"stage": "没对上库存资料，再按原始内容识别一次…"})
                buf2 = ""
                for kind2, piece2 in _chat_stream_agent(cfg, SYSTEM_PROMPT, user_msg, db,
                                                         max_tokens=4200, use_tools=False):
                    if kind2 == "content":
                        buf2 += piece2
                if buf2.strip():
                    try:
                        parsed = _extract_json(buf2)
                    except Exception:  # noqa: BLE001
                        pass
            result = _build_result(db, parsed or {}, text)
            if data.auto_review and not (data.hint or "").strip() and result.get("type") == "inbound":
                for ev in _stream_consensus_review(
                    db=db, cfg=cfg, source="ai_text", wh_key=wh_key, wh_name=wh_name,
                    op_name=op_name, result=result, system_prompt=SYSTEM_PROMPT,
                    base_user_content=user_msg, raw_text=text, max_tokens=1600,
                ):
                    yield event(ev)
            yield event({"result": result, "source": "llm", "confidence": "high"})

        except HTTPException as e:
            yield event({"error": e.detail})
        except Exception as e:
            yield event({"error": f"{type(e).__name__}: {e}"})
        yield event({"done": True})

    return StreamingResponse(gen(), media_type="text/event-stream")


def _image_data_uri(data: bytes, filename: str) -> str:
    """把上传的图片字节转成 data URI（base64），供多模态模型使用。"""
    import base64

    ext = Path(filename).suffix.lower().lstrip(".")
    mime = {
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
    }.get(ext, "image/jpeg")
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _save_invoice(data: bytes, filename: str) -> str:
    """把票据图片保存到 data/uploads，返回可公开访问的 /uploads/xxx.jpg 相对路径。"""
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    ext = Path(filename).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        ext = ".jpg"
    name = f"invoice_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
    (UPLOAD_DIR / name).write_bytes(data)
    return f"/uploads/{name}"


@router.post("/parse-image/stream")
async def parse_image_stream(
    file: UploadFile = File(...),
    text: str = Form(""),
    hint: str = Form(""),   # 连续对话：用户这次要求改什么
    prev: str = Form(""),   # 连续对话：上一次的识别结果（紧凑 JSON）
    auto_review: str = Form("1"),  # "1" 开启多轮交叉识别 + 专家团会审自动入库；驳回重判时传 "0"
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """多模态图片识别：识别采购票据（发票/送货单），自动新增新商品与新单位；开启专家团评审时无异议可直接自动入库。"""
    cfg = _llm_config()
    if not cfg.get("api_key"):
        raise HTTPException(400, "未配置 LLM（product_rules.json 的 llm 段）")
    data = await file.read()
    if not data:
        raise HTTPException(400, "未读取到图片内容")
    wh_key = get_current_key()
    wh_name = current_warehouse_name(wh_key)
    op_name = user.name or user.username or "管理员"
    want_auto_review = str(auto_review).strip().lower() not in ("0", "false", "no", "off")
    # 保存票据图片，供确认框预览与记录备注引用
    image_url = _save_invoice(data, file.filename or "invoice.jpg")

    # 补充说明里若有「别名 -> 正式名称」，额外列一遍并提示可类推，让模型少犯错
    # 追问（连续对话）时再带上「上一次结果 + 用户要求」，只改被指出的地方
    # 商品资料不再塞进提示词：改成给模型只读工具，让它自己查（见 AI_TOOLS / _run_ai_tool）
    user_msg = _image_user_msg(text) + _memory_block(db, text) + _followup_block(prev, hint)

    def event(obj: dict) -> str:
        return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

    def gen():
        try:
            # 先把已存下的票据地址回执给前端：后面识别失败/重试时还能凭它取回原图，不用重新粘贴
            yield event({"image_url": image_url})
            # 记忆：补充说明/追问里若是「别名对应 / 装箱换算」，自动记下来（回执推给前端提示）
            for _note, _src in ((text, "image"), (hint, "hint")):
                _mem = _remember_note(db, _note, _src)
                if _mem and (_mem.get("added") or _mem.get("reactivated")):
                    yield event({"memory": _mem})
            uri = _image_data_uri(data, file.filename or "invoice.jpg")
            yield event({"stage": "正在按你的要求重新识别票据…" if (hint or "").strip()
                         else "正在调用大模型识别票据…"})
            buf = ""
            user_content = [
                {"type": "text", "text": user_msg},
                {"type": "image_url", "image_url": {"url": uri}},
            ]
            for kind, piece in _chat_stream_agent(cfg, IMAGE_SYSTEM_PROMPT, user_content, db, max_tokens=3200):
                if kind == "think":
                    yield event({"think": piece})     # 模型的思考过程，实时展示
                elif kind == "content":
                    buf += piece
                    yield event({"delta": piece})     # 正式输出
                else:
                    yield event({"stage": f"🤖 {piece}"})   # 正在查本仓商品资料
            parsed = None
            try:
                parsed = _extract_json(buf)
            except Exception:  # noqa: BLE001
                parsed = None
            has_payload = bool(
                parsed and (
                    parsed.get("lines") or parsed.get("expenses") or parsed.get("actions")
                    or str(parsed.get("type") or "").strip().lower() in ("pay_settle", "settle", "payable")
                )
            )
            if not has_payload:
                # 工具没查到、模型也没给出明细 → 再跑一次「不用工具」，让它照票据原文输出（走新建流程）
                yield event({"stage": "没对上库存资料，再按票据原文识别一次…"})
                buf2 = ""
                for kind2, piece2 in _chat_stream_agent(cfg, IMAGE_SYSTEM_PROMPT, user_content, db,
                                                         max_tokens=4200, use_tools=False):
                    if kind2 == "content":
                        buf2 += piece2
                if buf2.strip():
                    try:
                        parsed = _extract_json(buf2)
                    except Exception:  # noqa: BLE001
                        pass
            result = _build_result(db, parsed or {}, text or "(图片票据识别)")
            result["image_url"] = image_url  # 供前端确认框展示与备注挂图
            if want_auto_review and not (hint or "").strip() and result.get("type") == "inbound":
                for ev in _stream_consensus_review(
                    db=db, cfg=cfg, source="ai_image", wh_key=wh_key, wh_name=wh_name,
                    op_name=op_name, result=result, system_prompt=IMAGE_SYSTEM_PROMPT,
                    base_user_content=user_content, raw_text=text or (file.filename or "票据图片"),
                    image_url=image_url, max_tokens=3200,
                ):
                    yield event(ev)
            yield event({"result": result})

        except HTTPException as e:
            yield event({"error": e.detail})
        except Exception as e:
            yield event({"error": f"{type(e).__name__}: {e}"})
        yield event({"done": True})

    return StreamingResponse(gen(), media_type="text/event-stream")


class OutboundPreviewIn(BaseModel):
    """AI 确认框里改了商品 / 数量后重算：关联结算（包材/快递）+ 固定成本 + 实收金额。"""

    lines: list[dict] = []
    charges: list[dict] = []          # 识别到的附加项（原样回传，口径见 _normalize_charges）
    fee_total: float | None = None    # 用户在确认框里直接改过的固定成本（优先）


@router.post("/outbound-preview")
def outbound_preview(
    data: OutboundPreviewIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """按服务端口径重算一张出库单的关联结算与实收金额（确认框里商品/数量改动后点一下即可）。

    口径与提交完全一致（都走 services.build_order）：商品自带包装清单自动带出包材/快递，
    识别到的附加项追加进去；工时/胶带这类按金额记的进「固定成本」，金额写进备注。
    """
    result: dict = {"type": "outbound", "lines": data.lines}
    _attach_outbound_charges(db, result, {"charges": data.charges}, fee_override=data.fee_total)
    return {
        "pack_lines": result.get("pack_lines") or [],
        "preview": result.get("preview"),
        "preview_hint": result.get("preview_hint") or "",
        "fee_total": result.get("fee_total"),
        "fee_note": result.get("fee_note") or "",
        "charges": result.get("charges") or [],
        "settle_cats": result.get("settle_cats") or "",
        "auto_express": bool(result.get("auto_express", True)),
        "extra_pack_lines": result.get("extra_pack_lines") or [],
        "warnings": result.get("warnings") or [],
    }


class ResolveClarificationIn(BaseModel):
    """前端结构化追问卡片的回答：由后端精确计算拆分、批次加权成本、账单勾选项，无需重跑大模型。"""

    draft: dict
    answers: dict = {}


def _resolve_clarification_impl(db: Session, draft: dict, answers: dict) -> dict:
    """确定性合并用户的追问方案回答，生成 status='ready' 的可执行草稿。"""
    import copy

    out = copy.deepcopy(draft or {})
    op_type = str(out.get("type") or "").strip().lower()
    ans = answers or {}

    if op_type == "recovery":
        lines = out.get("lines") or []
        splits = {int(s["index"]): s for s in (ans.get("splits") or []) if isinstance(s, dict) and "index" in s}
        line_costs = ans.get("line_costs") or {}
        global_cm = _norm_cost_mode(ans.get("cost_mode")) or "auto"

        for idx, ln in enumerate(lines):
            if ln.get("_deleted"):
                continue
            sp = splits.get(idx)
            if sp:
                if sp.get("product_id"):
                    pid = int(sp["product_id"])
                    if pid != int(ln.get("product_id") or 0):
                        p = db.get(Product, pid)
                        if p:
                            ln["product_id"] = p.id
                            ln["product_name"] = p.name
                            ln["matched"] = True
                            ln["unit"] = p.default_unit or p.base_unit or ln.get("unit") or "公斤"
                            ln["avg_cost"] = _product_avg_cost_display(p)
                            ln["batches"] = _product_recent_batches(db, p, limit=8)
                qty = round(max(0.0, _safe_float(sp.get("quantity"), ln.get("quantity") or 0.0)), 4)
                rev = round(max(0.0, _safe_float(sp.get("revenue"), ln.get("revenue") or 0.0)), 2)
                ln["quantity"] = qty
                ln["revenue"] = rev
                ln["out_price"] = round(rev / qty, 4) if qty > 0 else 0.0

            lc = line_costs.get(str(idx)) or line_costs.get(idx) or {}
            cm = _norm_cost_mode(lc.get("cost_mode")) or global_cm
            ln["cost_mode"] = cm
            unit = ln.get("unit") or "公斤"

            if cm == "batches":
                bids = [int(x) for x in (lc.get("batch_ids") or []) if str(x).isdigit()]
                if not bids:
                    raise HTTPException(400, f"「{ln.get('product_name') or '第 ' + str(idx + 1) + ' 行'}」选择了按批次成本，请至少勾选 1 个入库批次")
                p = db.get(Product, int(ln.get("product_id") or 0))
                conv = (p.conversions or {}) if p else {}
                f_du = float(conv.get(unit) or 1.0)
                rows = (
                    db.query(Inbound)
                    .filter(Inbound.id.in_(bids), Inbound.quantity_base > 0)
                    .all()
                )
                if not rows:
                    raise HTTPException(400, "勾选的入库批次不存在或无有效数量")
                total_cost = 0.0
                total_qty_du = 0.0
                codes = []
                for r in rows:
                    freight = float(getattr(r, "freight", 0.0) or 0.0)
                    handling = float(getattr(r, "handling", 0.0) or 0.0)
                    fee = float(getattr(r, "fee", 0.0) or 0.0)
                    total_cost += float(r.total_amount or 0.0) + freight + handling + fee
                    q_du = (float(r.quantity_base or 0.0) / f_du) if f_du else float(r.quantity or 0.0)
                    total_qty_du += q_du
                    codes.append(r.code or f"RK#{r.id}")
                w_price = round(total_cost / total_qty_du, 4) if total_qty_du > 0 else 0.0
                ln["cost_unit_price"] = w_price
                ln["batch_ids"] = [r.id for r in rows]
                ln["cost_note"] = f"按 {len(rows)} 批入库加权成本 ¥{w_price:g}/{unit}（{'、'.join(codes[:3])}）"
            elif cm == "custom":
                cu = _safe_float(lc.get("cost_unit_price"), -1.0)
                if cu < 0:
                    raise HTTPException(400, f"「{ln.get('product_name') or '第 ' + str(idx + 1) + ' 行'}」请填写有效的进货单价（≥0）")
                ln["cost_unit_price"] = round(cu, 4)
                ln["batch_ids"] = []
                ln["cost_note"] = f"手填进货单价 ¥{ln['cost_unit_price']:g}/{unit}"
            else:
                ln["cost_mode"] = "auto"
                ln["cost_unit_price"] = None
                ln["batch_ids"] = []
                ln["cost_note"] = f"按当前库存 FIFO / 均价自动结转（参考均价 ¥{float(ln.get('avg_cost') or 0):g}/{unit}）"

            est_up = (
                float(ln["cost_unit_price"])
                if (ln["cost_mode"] in ("custom", "batches") and ln["cost_unit_price"] is not None)
                else float(ln.get("avg_cost") or 0.0)
            )
            qty = float(ln.get("quantity") or 0.0)
            rev = float(ln.get("revenue") or 0.0)
            ln["est_cogs"] = round(qty * est_up, 2)
            ln["est_profit"] = round(rev - ln["est_cogs"], 2)

        out["total_quantity"] = round(sum(float(x.get("quantity") or 0) for x in lines if not x.get("_deleted")), 4)
        out["total_revenue"] = round(sum(float(x.get("revenue") or 0) for x in lines if not x.get("_deleted")), 2)
        out["status"] = "ready"
        out["questions"] = []
        return out

    if op_type == "pay_settle":
        sel_keys = set(str(k) for k in (ans.get("selected_keys") or []))
        lines = out.get("lines") or []
        for b in lines:
            key = f"{b.get('kind')}:{b.get('id')}"
            b["selected"] = key in sel_keys
        if not any(b.get("selected") for b in lines):
            raise HTTPException(400, "请至少勾选 1 笔要核销结清的账单")
        if "fee" in ans:
            out["fee"] = round(max(0.0, _safe_float(ans.get("fee"), 0.0)), 2)
        out["status"] = "ready"
        out["questions"] = []
        return out

    out["status"] = "ready"
    out["questions"] = []
    return out


@router.post("/resolve-clarification")
def resolve_clarification(
    data: ResolveClarificationIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """合并用户在前端追问卡片中的方案选择，返回可直接核对提交的 ready 草稿（无需再调大模型）。"""
    return _resolve_clarification_impl(db, data.draft, data.answers)


class NewProductIn(BaseModel):
    name: str
    category: str = "stock"
    unit: str = ""


class MaterializeIn(BaseModel):
    items: list[NewProductIn]


@router.post("/products")
def materialize_products(
    data: MaterializeIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """确认提交时，把识别出的「新物品」真正写入商品档案。

    识别阶段（/parse、/parse/stream、/parse-image/stream）不写库；
    只有用户点「确认提交」调用本接口后才创建商品（含商品类型/包材/单位）；
    同名商品已存在则直接复用，不重复创建。
    """
    results = []
    created_any = False
    for it in data.items:
        name = (it.name or "").strip()
        if not name:
            continue
        p = db.query(Product).filter(Product.name == name).first()
        created = False
        if not p:
            # 单位统一：千克/kg → 公斤，避免新建出与「公斤」同义的计量单位
            unit = _canonical_unit(it.unit) or "个"
            p = _auto_create_product(db, name, unit, it.category or "stock")
            created = True
        results.append({
            "name": name,
            "product_id": p.id,
            "category": _product_category(p),
            "created": created,
        })
        created_any = created_any or created
    if created_any:
        db.commit()
    return {"items": results}


@router.get("/last-price")
def last_price(
    product_id: int,
    op_type: str = "inbound",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """返回某商品最近一次的录入单价（折算到默认展示单位），供确认框切换商品后回填价格。"""
    p = db.get(Product, product_id)
    if not p:
        raise HTTPException(404, "商品不存在")
    price = _last_price_default(db, p, "outbound" if op_type == "outbound" else "inbound")
    return {"product_id": p.id, "price": price, "unit": p.default_unit or p.base_unit, "op_type": op_type}


# 注：AI 盘点没有单独的接口——前端直接调用既有的 POST /api/adjust
# （+/- 增减模式），与手工盘点完全同一套库存流水、FIFO 批次与成本口径，可在盘点记录里回退。


# =============== AI 记忆（管理接口） ===============
# 识别时用户在补充说明里说的「X就是Y」「一件X=13公斤」这类规则会自动记下（见 _remember_note），
# 这里提供查看 / 手动添加 / 删除；只有本仓可见（db 会话本身就是当前分仓）。
class MemoryIn(BaseModel):
    text: str


@router.get("/memories")
def list_memories(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """本仓的 AI 记忆：识别时会自动带上，这里可查看与删除。"""
    rows = db.query(AiMemory).filter(AiMemory.is_active.is_(True)).order_by(AiMemory.id.desc()).all()
    return [{
        "id": m.id,
        "text": m.text,
        "kind": m.kind,
        "source": m.source,
        "created_at": m.created_at.strftime("%Y-%m-%d %H:%M") if m.created_at else "",
    } for m in rows]


@router.post("/memories")
def add_memory(data: MemoryIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """手动记住一条规则（同一句不会重复）。"""
    t = re.sub(r"\s+", " ", (data.text or "")).strip()
    if len(t) < 2:
        raise HTTPException(400, "记忆内容太短")
    if len(t) > 500:
        raise HTTPException(400, "记忆内容太长（≤500 字）")
    norm = _mem_norm(t)
    row = db.query(AiMemory).filter(AiMemory.norm == norm).first()
    if row:
        row.is_active = True
        row.updated_at = datetime.now()
    else:
        db.add(AiMemory(text=t, norm=norm, kind=_memory_kind(t), source="manual"))
    db.commit()
    log.info("手动新增 AI 规则：%s", t[:120])
    return {"ok": True, "text": t}


@router.delete("/memories/{mem_id}")
def del_memory(mem_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """删除一条记忆（之后识别不再按它；历史单据不受影响）。"""
    row = db.query(AiMemory).filter(AiMemory.id == mem_id).first()
    if not row:
        raise HTTPException(404, "记忆不存在")
    db.delete(row)
    db.commit()
    return {"ok": True}


@router.delete("/memories")
def clear_memories(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """清空本仓的全部 AI 记忆。"""
    db.query(AiMemory).delete()
    db.commit()
    return {"ok": True}


# =============== AI 多轮评审 + 自动入库配置、留痕查询与驳回重判 ===============
class AutoReviewConfigIn(BaseModel):
    enabled: bool | None = None
    wechat_enabled: bool | None = None
    ai_input_enabled: bool | None = None
    passes: int | None = None
    max_auto_amount: float | None = None
    allow_zero_price: bool | None = None
    sync_to_ledger: bool | None = None
    blacklist_groups: list[str] | None = None


@router.get("/auto-review-config")
def get_auto_review_cfg(user: User = Depends(get_current_user)):
    return consensus_mod.get_auto_review_config()


@router.post("/auto-review-config")
def set_auto_review_cfg(data: AutoReviewConfigIn, user: User = Depends(get_current_user)):
    patch = {k: v for k, v in data.model_dump().items() if v is not None}
    return consensus_mod.save_auto_review_config(patch)


def _review_rec_to_dict(r: AiReviewRecord, wh_map: dict[str, dict]) -> dict:
    try:
        draft = json.loads(r.draft_json or "{}")
    except Exception:
        draft = {}
    try:
        review = json.loads(r.review_json or "{}")
    except Exception:
        review = {}
    wh = wh_map.get(r.warehouse_key) or {}
    return {
        "id": r.id,
        "source": r.source,
        "warehouse_key": r.warehouse_key,
        "warehouse_name": wh.get("name") or r.warehouse_key,
        "status": r.status,
        "title": r.title,
        "input_text": r.input_text,
        "image_url": r.image_url,
        "draft": draft,
        "review": review,
        "inbound_ids": [int(x) for x in (r.inbound_ids or "").split(",") if x.strip().isdigit()],
        "operator": r.operator,
        "rejected_by": r.rejected_by or "",
        "rejected_at": r.rejected_at.isoformat(timespec="seconds") if r.rejected_at else "",
        "reject_reason": r.reject_reason or "",
        "created_at": r.created_at.isoformat(timespec="seconds") if r.created_at else "",
    }


@router.get("/reviews")
def list_ai_reviews(
    status: str = "auto_confirmed",
    limit: int = 60,
    user: User = Depends(get_current_user),
):
    """列出工作台 AI 识别的多轮评审与自动入库留痕记录（按分仓或全部，支持驳回重判）。"""
    from sqlalchemy import desc as _desc, func as _func, select as _select

    cdb = get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    try:
        whs = get_warehouses()
        wh_map = {w["key"]: w for w in whs}
        q = _select(AiReviewRecord)
        if status and status != "all":
            q = q.where(AiReviewRecord.status == status)
        rows = cdb.execute(q.order_by(_desc(AiReviewRecord.id)).limit(max(1, min(limit, 200)))).scalars().all()
        auto_count = int(
            cdb.execute(_select(_func.count(AiReviewRecord.id)).where(AiReviewRecord.status == "auto_confirmed")).scalar() or 0
        )
        return {
            "auto_confirmed_count": auto_count,
            "config": consensus_mod.get_auto_review_config(),
            "records": [_review_rec_to_dict(r, wh_map) for r in rows],
        }
    finally:
        cdb.close()


class RejectReviewIn(BaseModel):
    reason: str = ""


@router.post("/reviews/{record_id}/reject")
def reject_ai_review(
    record_id: int,
    body: RejectReviewIn,
    user: User = Depends(get_current_user),
):
    """驳回重判工作台 AI 自动入库记录：安全撤回入库单 + 留痕 + 返回原草稿/图片供人工重判。"""
    reason = (body.reason or "").strip()
    op_name = user.name or user.username or "管理员"
    wh_map = {w["key"]: w for w in get_warehouses()}

    cdb = get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    try:
        rec = cdb.get(AiReviewRecord, record_id)
        if not rec:
            raise HTTPException(404, "评审记录不存在")
        if rec.status != "auto_confirmed":
            raise HTTPException(400, "只有「AI 自动入库」记录需要撤回驳回")

        wh_key = rec.warehouse_key
        inbound_ids = [int(x) for x in (rec.inbound_ids or "").split(",") if x.strip().isdigit()]
        rb = {"deleted": 0, "missing": 0, "inbound_ids": inbound_ids}
        if inbound_ids:
            try:
                rb = consensus_mod.rollback_inbounds(wh_key, inbound_ids)
            except ValueError as e:
                raise HTTPException(400, str(e))

        try:
            rev = json.loads(rec.review_json or "{}") if rec.review_json else {}
        except Exception:
            rev = {}
        if not isinstance(rev, dict):
            rev = {}
        hist = list(rev.get("reject_history") or [])
        now = datetime.now()
        hist.append({
            "at": now.isoformat(timespec="seconds"),
            "by": op_name,
            "reason": reason or "人工驳回重判",
            "rolled_back_inbound_ids": inbound_ids,
            "deleted_count": rb["deleted"],
            "warehouse_key": wh_key,
        })
        rev["reject_history"] = hist
        rev["verdict"] = "rejected"
        rev["verdict_summary"] = f"已由 {op_name} 驳回重判（撤回 {rb['deleted']} 条入库单）" + (f"：{reason}" if reason else "")

        rec.status = "rejected"
        rec.inbound_ids = ""
        rec.rejected_by = op_name
        rec.rejected_at = now
        rec.reject_reason = (reason or "人工驳回重判")[:500]
        rec.review_json = json.dumps(rev, ensure_ascii=False)
        rec.updated_at = now
        cdb.commit()

        # 若驳回意见包含别名/换算规则，自动写入目标分仓 AI 记忆
        mem_info = None
        if reason and wh_key in wh_map:
            wdb = get_sessionmaker(wh_key)()
            try:
                mem_info = _remember_note(wdb, reason, "hint")
            except Exception:
                mem_info = None
            finally:
                wdb.close()

        return {
            "ok": True,
            "rolled_back": rb,
            "record": _review_rec_to_dict(rec, wh_map),
            "memory": mem_info,
        }
    finally:
        cdb.close()
