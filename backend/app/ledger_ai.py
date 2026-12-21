"""AI 随手记共享解析与确定性防重护栏（系统内对话框 & 微信群收件箱共用）。

职责分工：
- LLM 只负责把老板口语/截图里的非结构化描述抽成初始 JSON 条目；
- 本模块负责「确定性规则护栏」：
  1. 7 种会计性质强制规范与防重复扣减拦截（货款/包材/代发实付→解耦直记、广告充值→预付划转、月结快递→物流实付防重、工资→实发人工）；
  2. 复合房租/押金/水电自动拆分与金额 100% 守恒校验；
  3. 残次品/尾货变现无重量直录（绝不逼填公斤数与单价）；
  4. 归属自动路由（分仓 vs 公司总部 hq）；
  5. 三色置信度标记（green=可直接确认 / yellow=需核对摊销或调差 / red=金额或必填项异常）。
"""
from __future__ import annotations

import json
import re
from datetime import date as _date

from sqlalchemy.orm import Session

from .database import DEFAULT_WAREHOUSE_KEY, current_warehouse_name, get_sessionmaker, get_warehouses, key_exists
from .routers.express_reconcile import express_reconciliation_for_month
from .routers.ledger import (
    DATE_RE,
    HQ_KEY,
    LEDGER_NATURES,
    MONTH_RE,
    _AD_PREPAY_KEYWORDS,
    _GOODS_PURCHASE_KEYWORDS,
    _HQ_KEYWORDS,
    _LABOR_SETTLE_KEYWORDS,
    _parse_month_from_text,
    add_months,
    labor_reconciliation_for_month,
    month_list,
)

LEDGER_AI_SYSTEM_PROMPT = """你是「企业解耦财务管理账」的随手记财务解析助手。老板会用口语、微信消息、或转账/收据截图描述日常资金收支，请你把每笔事项拆解为标准化的 7 性质台账草稿 JSON。

7 种会计性质（nature，必须精确使用以下英文键）：
1. "goods_purchase"（货款/包材/代发实付）：采货货款、菜农结款、代发结款、纸箱/泡沫箱/冰袋/标签等包材采购款、进货大车运费与装卸费、买菜/进货支出。**不强迫填重量和单价**；但如果老板顺带说了具体商品、数量、单位或单价（如“买了500公斤土豆花了1400元”“红彩椒单价3.2元/公斤”“10号纸箱1000个共350元”），请一并提取到 ref_product_name、quantity、unit、unit_price，方便入账时顺便自动更新商品成本！没提就填 0 / 空字符串，严禁编造。
2. "period_expense"（当期期间费用）：单月房租、水电费、垃圾费、网线费、售后赔付、增值税、财务代理费、办公室杂费、转账手续费等，直接进发生当月利润表。
3. "amortize"（跨期待摊费用）：一次性付多个月的房租/场租（如半年房租、2个月仓库房租）、办公桌椅/设备、年度软件费等；必须填 amort_start_month 和 amort_end_month（YYYY-MM）。
4. "asset_transfer"（押金/预付/划转）：广告费充值（京准通/京东投放充值）、房租押金、平台保证金、押金退回、股东注资/分红、银行卡互转。绝不进利润表！
5. "labor_settle"（实发工资/人工）：实发工资与人工支出（分仓打包月结工资、源头直发工资、入仓工资、临时工资、或总部/运营工资均可）；填 settle_month（YYYY-MM），分仓工资填对应仓 key，总部工资填 "hq"。
6. "express_settle"（物流/快递实付）：大额月结快递账单实付（如“9月快递费20万”、“付京东快递月结款”）；必须填 settle_month（YYYY-MM），归属固定为 "hq"。若该月已导入京东物流账单，利润表自动优先取账单总额并跳过本条防重复扣减。注意：几十元的办公室顺丰零星快递仍归 "period_expense"。
7. "defect_recovery"（残次品/尾货变现及其他收入）：残次货品/尾货打包卖出收钱（如“残次牛奶芋头卖了1000”、“卖废纸箱155”）、供应商破损补偿/返利；direction 为 "income"，金额填正数，ref_product_name 填关联品名，不需要重量和单价，解耦财务口径直接增利！

关键拆单与归属规则：
- 一句话里含多笔事项、或一笔付款里混合了不同性质（例如「付了14150，含6个月房租+1个月押金+150水电」），**必须拆成多条记录**，且拆出金额之和必须严格等于总金额！
- 归属（warehouse_key）：总部办公室、财务代理费、增值税、全公司软件接口费、广告费充值、月结快递、总部员工工资 → 归属 "hq"（公司总部）；提到具体仓库名称或品类（如蔬菜类 → 对应蔬菜仓，干货类 → 对应干货仓）→ 填对应分仓 key。
- 如果老板提到「赊欠 / 未付 / 待付 / 欠款」，pay_status 填 "unpaid"，否则默认 "paid"。
- 如果提到了“线下推广 / 好评卡片 / 宣传拍摄 / 达人推广”，请在 category 写明并设 is_ad_spend=true（方便同步进广告消耗表）。

请只输出一个紧凑 JSON 对象（不要 markdown 代码块或多余文字）：
{
  "summary": "一句话概括本次识别的事项",
  "expected_total": 0,
  "items": [
    {
      "date": "YYYY-MM-DD",
      "direction": "expense" | "income",
      "nature": "goods_purchase" | "period_expense" | "amortize" | "asset_transfer" | "labor_settle" | "express_settle" | "defect_recovery",
      "category": "类目名称",
      "amount": 100.0,
      "fee": 0.0,
      "warehouse_key": "hq 或 分仓key",
      "amort_start_month": "",
      "amort_end_month": "",
      "settle_month": "",
      "pay_status": "paid" | "unpaid",
      "ref_product_name": "",
      "quantity": 0.0,
      "unit": "",
      "unit_price": 0.0,
      "counterparty": "",
      "remark": "",
      "is_ad_spend": false
    }
  ]
}"""


def infer_warehouse_key(text: str, default_wh_key: str = HQ_KEY) -> tuple[str, str]:
    """根据文本关键词推断归属分仓或公司总部 hq。"""
    s = (text or "").strip()
    if any(k in s for k in _HQ_KEYWORDS):
        return HQ_KEY, "命中公司总部公共费用关键词"
    whs = get_warehouses()
    for w in whs:
        k = w["key"]
        nm = w.get("name") or ""
        short = nm.replace("仓", "").strip()
        if (nm and nm in s) or (short and len(short) >= 2 and short in s):
            return k, f"提及「{nm}」"
    if any(k in s for k in ("蔬菜", "西芹", "土豆", "玉米", "辣椒", "番茄", "芋头")):
        for w in whs:
            if "蔬菜" in (w.get("name") or "") or w["key"] == "wh01":
                return w["key"], "命中蔬菜仓线索"
    if any(k in s for k in ("干货", "木耳", "姬松茸", "菌")):
        for w in whs:
            if "干货" in (w.get("name") or "") or w["key"] == "aosidi":
                return w["key"], "命中干货仓线索"
    if default_wh_key and (default_wh_key == HQ_KEY or key_exists(default_wh_key)):
        return default_wh_key, "沿用当前会话归属"
    return HQ_KEY, "默认归属公司总部"


def _maybe_split_compound_rent(item: dict, fallback_text: str) -> list[dict]:
    """确定性拆分：如 14150 含「6个月房租+1个月押金+水电费150」，自动拆成 3 条且金额严格守恒。"""
    full = f"{item.get('category', '')} {item.get('remark', '')} {fallback_text}"
    m_compound = re.search(r"(\d+)\s*个月房租.*?(\d+)\s*个月押金", full)
    if not m_compound:
        return [item]
    amt = round(float(item.get("amount") or 0.0), 2)
    rent_m = int(m_compound.group(1))
    dep_m = int(m_compound.group(2))
    m_util = re.search(r"水电(?:费)?\s*(\d+(?:\.\d+)?)", full)
    util_amt = round(float(m_util.group(1)), 2) if m_util else 0.0
    rem = round(amt - util_amt, 2)
    if rent_m <= 0 or dep_m < 0 or rem <= 0:
        return [item]
    per_m = rem / (rent_m + dep_m)
    dep_amt = round(per_m * dep_m, 2)
    rent_amt = round(rem - dep_amt, 2)
    start_ym = (str(item.get("date") or _date.today().isoformat()))[:7]
    end_ym = add_months(start_ym, rent_m - 1)
    cat = str(item.get("category") or "房租").strip()
    out = [{
        **item,
        "direction": "expense",
        "nature": "amortize",
        "category": cat if "房租" in cat else f"{cat}房租",
        "amount": rent_amt,
        "amort_start_month": start_ym,
        "amort_end_month": end_ym,
        "remark": f"{item.get('remark', '')} [自动拆分：{rent_m}个月房租]".strip(),
    }]
    if dep_amt > 0:
        out.append({
            **item,
            "fee": 0.0,
            "direction": "expense",
            "nature": "asset_transfer",
            "category": "房租押金",
            "amount": dep_amt,
            "amort_start_month": "",
            "amort_end_month": "",
            "remark": f"{item.get('remark', '')} [自动拆分：{dep_m}个月押金，不进利润]".strip(),
        })
    if util_amt > 0:
        out.append({
            **item,
            "fee": 0.0,
            "direction": "expense",
            "nature": "period_expense",
            "category": "水电费",
            "amount": util_amt,
            "amort_start_month": "",
            "amort_end_month": "",
            "remark": f"{item.get('remark', '')} [自动拆分：水电费]".strip(),
        })
    return out


def normalize_and_guard_ledger_items(
    raw_items: list[dict],
    source_text: str = "",
    default_date: str = "",
    default_wh_key: str = HQ_KEY,
    expected_total: float = 0.0,
    central_db: Session | None = None,
) -> dict:
    """对 AI（或规则解析）产出的台账草稿执行确定性防重护栏、金额校验与三色置信度评级。"""
    today_iso = default_date if DATE_RE.match(default_date or "") else _date.today().isoformat()

    # 若只有 1 条且备注里混了房租+押金+水电，先做确定性拆单
    expanded: list[dict] = []
    for it in (raw_items or []):
        if not isinstance(it, dict):
            continue
        if len(raw_items) == 1:
            expanded.extend(_maybe_split_compound_rent(it, source_text))
        else:
            expanded.append(it)

    own_session = central_db is None
    cdb = central_db or get_sessionmaker(DEFAULT_WAREHOUSE_KEY)()
    out_items: list[dict] = []
    global_warnings: list[str] = []

    try:
        for raw in expanded:
            day = str(raw.get("date") or "").strip()[:10]
            if not DATE_RE.match(day):
                day = today_iso
            cat = str(raw.get("category") or raw.get("name") or "").strip()[:64]
            rmk = str(raw.get("remark") or "").strip()[:500]
            ref_prod = str(raw.get("ref_product_name") or "").strip()[:128]
            combined = f"{cat} {rmk} {ref_prod} {source_text}".strip()

            try:
                amt = round(abs(float(raw.get("amount") or 0.0)), 2)
                fee = round(max(0.0, float(raw.get("fee") or 0.0)), 2)
                qty = round(max(0.0, float(raw.get("quantity") or 0.0)), 4)
                up = round(max(0.0, float(raw.get("unit_price") or 0.0)), 4)
            except (TypeError, ValueError):
                amt, fee, qty, up = 0.0, 0.0, 0.0, 0.0
            unit = _norm_ledger_unit(str(raw.get("unit") or "").strip())
            ref_pid = int(raw.get("ref_product_id") or 0) or None

            nature = str(raw.get("nature") or "period_expense").strip()
            if nature not in LEDGER_NATURES:
                nature = "period_expense"

            direction = str(raw.get("direction") or "").strip().lower()
            if direction not in ("income", "expense"):
                direction = LEDGER_NATURES[nature]["direction"] or "expense"

            wh_key = str(raw.get("warehouse_key") or "").strip()
            if not wh_key or (wh_key != HQ_KEY and not key_exists(wh_key)):
                wh_key, _wh_why = infer_warehouse_key(f"{cat} {rmk} {source_text}", default_wh_key)

            amort_s = str(raw.get("amort_start_month") or "").strip()
            amort_e = str(raw.get("amort_end_month") or "").strip()
            settle_m = str(raw.get("settle_month") or "").strip()
            pay_status = "unpaid" if str(raw.get("pay_status") or "").strip() == "unpaid" else "paid"

            warnings: list[str] = []
            confidence = "green"

            # ---- 护栏 0：货款 / 包材 / 代发实付自动归入 goods_purchase（与库存入库解耦） ----
            if (
                nature == "period_expense"
                and direction != "income"
                and any(k in f"{cat} {rmk}" for k in _GOODS_PURCHASE_KEYWORDS)
                and not any(x in f"{cat} {rmk}" for x in ("废纸箱", "纸箱收入", "废品", "押金", "房租", "水电"))
            ):
                nature = "goods_purchase"
                direction = "expense"
                warnings.append("已识别为「货款/包材/代发实付」，直接计入财务实付净利，与库存入库完全解耦")

            # ---- 护栏 1：广告费充值强转 asset_transfer（绝不进期间费用） ----
            if any(k in f"{cat} {rmk}" for k in _AD_PREPAY_KEYWORDS) or ("京准通" in f"{cat} {rmk}" and "充" in f"{cat} {rmk}"):
                if nature != "asset_transfer":
                    warnings.append("防重护栏：广告费充值属预付划转，已自动调整为「押金/预付/划转」，不扣减当期利润")
                nature = "asset_transfer"
                direction = "expense"
                wh_key = HQ_KEY

            # ---- 护栏 2：押金 / 保证金强转 asset_transfer ----
            if ("押金" in cat or "保证金" in cat) and "房租" not in cat.replace("房租押金", ""):
                if nature != "asset_transfer":
                    warnings.append("防重护栏：押金/保证金为往来资产，已自动调整为「押金/预付/划转」，不进利润表")
                nature = "asset_transfer"

            # ---- 护栏 3：大额月结快递强转 express_settle + 检查是否与京东账单重叠 ----
            if (
                nature == "period_expense"
                and ("快递费" in cat or "快递月结" in cat or "京东快递" in f"{cat} {rmk}")
                and "办公室" not in f"{cat} {rmk}"
                and "顺丰" not in f"{cat} {rmk}"
                and "顺风" not in f"{cat} {rmk}"
                and amt >= 2000
            ):
                nature = "express_settle"
                warnings.append("防重护栏：识别为月结快递账单，已转为「物流/快递实付」（导入京东账单后将自动以账单为准避免重复扣减）")

            if nature == "express_settle":
                direction = "expense"
                wh_key = HQ_KEY
                if not MONTH_RE.match(settle_m):
                    settle_m = _parse_month_from_text(f"{cat} {rmk} {source_text}", day)
                try:
                    erec = express_reconciliation_for_month(cdb, settle_m)
                    if erec.get("source") == "express_bill":
                        warnings.append(
                            f"防重提示：{settle_m} 已导入京东物流账单 ¥{erec.get('actual_express', 0):.2f}，"
                            "财务利润表将优先取京东账单实付并自动跳过本条，避免重复扣减"
                        )
                    else:
                        est = erec.get("system_estimated", 0.0)
                        warnings.append(
                            f"已归为「物流/快递实付」（{settle_m}）；运营估单快递参考 ¥{est:.2f}，"
                            "月底导入京东账单后将自动以账单为准避免重复扣减"
                        )
                except Exception:
                    pass
                if confidence == "green":
                    confidence = "yellow"

            # ---- 护栏 4：工资/人工自动归入 labor_settle（支持分仓与总部，解耦模式全额计入） ----
            cat_rmk = f"{cat} {rmk}"
            if nature == "period_expense" and (
                any(k in cat_rmk for k in _LABOR_SETTLE_KEYWORDS)
                or ("工资" in cat_rmk and not any(x in cat_rmk for x in ("财务代理", "代理费", "社保代理")))
            ):
                nature = "labor_settle"
                warnings.append("已归入「实发工资/人工」，解耦财务口径实发全额计入利润表")

            if nature == "labor_settle":
                direction = "expense"
                if not MONTH_RE.match(settle_m):
                    settle_m = _parse_month_from_text(f"{cat} {rmk} {source_text}", day)
                if wh_key == HQ_KEY:
                    warnings.append("归属公司总部人工/工资，解耦财务口径实发全额进利润表")
                elif key_exists(wh_key):
                    try:
                        lrec = labor_reconciliation_for_month(cdb, wh_key, settle_m)
                        est = lrec.get("estimated_labor", 0.0)
                        warnings.append(f"{lrec['warehouse_name']} {settle_m} 运营估单打包人工参考 ¥{est:.2f}（解耦财务口径按实发全额计入）")
                    except Exception:
                        pass

            # ---- 护栏 5：残次品 / 尾货变现无重量直录 ----
            if (
                any(k in combined for k in ("残次", "次品", "次货", "尾货", "卖废", "废纸箱"))
                and direction == "income"
            ) or nature == "defect_recovery":
                nature = "defect_recovery"
                direction = "income"
                fee = 0.0
                pay_status = "paid"
                if not cat:
                    cat = "残次品变现"
                warnings.append("残次品/其他变现：无需填公斤数和单价，解耦财务口径直接增利")

            # ---- 护栏 6：跨期待摊起止月完整性检查 ----
            if nature == "amortize":
                direction = "expense"
                if not (MONTH_RE.match(amort_s) and MONTH_RE.match(amort_e) and month_list(amort_s, amort_e)):
                    # 尝试从文本抽「N个月」自动补全起止月
                    m_cnt = re.search(r"(\d+)\s*个月", f"{cat} {rmk} {source_text}")
                    if m_cnt and int(m_cnt.group(1)) >= 2:
                        n_m = min(int(m_cnt.group(1)), 60)
                        amort_s = day[:7]
                        amort_e = add_months(amort_s, n_m - 1)
                        warnings.append(f"已自动按 {n_m} 个月设定摊销区间：{amort_s} ~ {amort_e}（可调整）")
                        if confidence == "green":
                            confidence = "yellow"
                    else:
                        amort_s = day[:7]
                        amort_e = add_months(amort_s, 1)
                        confidence = "yellow"
                        warnings.append("跨期待摊费用请核对起止摊销月份")
            else:
                amort_s, amort_e = "", ""

            # ---- 护栏 7：采购商品数量/单价自动补全与商品成本联动匹配 ----
            matched_prod = None
            sync_product_cost = False
            if nature == "goods_purchase":
                # 兜底从备注/原文提取可能漏抽的数量与单价（多条草稿时仅看当前条目备注防串台）
                hint_src = f"{cat} {rmk} {source_text}" if len(expanded) == 1 else f"{cat} {rmk}"
                if qty <= 0 and up <= 0:
                    eq, eu, eup = _extract_qty_unit_price(hint_src)
                    if eq > 0:
                        qty = eq
                    if eup > 0:
                        up = eup
                    if eu and not unit:
                        unit = eu
                if amt <= 0 and qty > 0 and up > 0:
                    amt = round(qty * up, 2)
                elif amt > 0 and qty > 0 and up <= 0:
                    up = round(amt / qty, 4)

                from .ledger_sync import match_product_for_ledger

                match_query = ref_prod or hint_src
                matched_prod = match_product_for_ledger(match_query, wh_key)
                if matched_prod:
                    ref_pid = int(matched_prod["id"])
                    ref_prod = matched_prod["name"]
                    if wh_key == HQ_KEY and matched_prod.get("warehouse_key"):
                        wh_key = matched_prod["warehouse_key"]
                    if not unit:
                        unit = matched_prod.get("default_unit") or ""
                    if up > 0:
                        sync_product_cost = True if raw.get("sync_product_cost") is None else bool(raw.get("sync_product_cost"))
                        cur_du = float(matched_prod.get("current_cost_du") or 0.0)
                        du = matched_prod.get("default_unit") or unit or "单位"
                        cur_str = f"¥{cur_du:g}/{du}" if cur_du > 0 else "暂无成本"
                        warnings.append(
                            f"成本联动：已匹配「{ref_prod}」（{matched_prod.get('warehouse_name') or ''}，现成本 {cur_str}），"
                            f"确认入账将自动按 ¥{up:g}/{unit or du} 更新商品成本（不动库存数量）"
                        )
            else:
                qty, unit, up, ref_pid, sync_product_cost = 0.0, "", 0.0, None, False

            # ---- 护栏 8：金额与类目兜底 ----
            if not cat:
                cat = LEDGER_NATURES[nature]["label"]
                confidence = "yellow"
            if amt <= 0:
                confidence = "red"
                warnings.append("金额为 0 或未识别，请手动补填金额")

            # 强制方向与 scope_type 一致
            forced_dir = LEDGER_NATURES[nature]["direction"]
            if forced_dir:
                direction = forced_dir
            scope_type = HQ_KEY if wh_key == HQ_KEY else "warehouse"
            if direction == "income":
                fee = 0.0
                pay_status = "paid"

            out_items.append({
                "date": day,
                "direction": direction,
                "nature": nature,
                "nature_label": LEDGER_NATURES[nature]["label"],
                "category": cat,
                "amount": amt,
                "fee": fee,
                "scope_type": scope_type,
                "warehouse_key": wh_key,
                "warehouse_name": "公司总部" if scope_type == HQ_KEY else current_warehouse_name(wh_key),
                "amort_start_month": amort_s,
                "amort_end_month": amort_e,
                "settle_month": settle_m if nature in ("labor_settle", "express_settle") else "",
                "pay_status": pay_status,
                "ref_product_name": ref_prod,
                "ref_product_id": ref_pid,
                "quantity": qty,
                "unit": unit,
                "unit_price": up,
                "sync_product_cost": sync_product_cost,
                "matched_current_cost_du": float(matched_prod["current_cost_du"]) if matched_prod else 0.0,
                "matched_default_unit": (matched_prod.get("default_unit") or "") if matched_prod else "",
                "counterparty": str(raw.get("counterparty") or "").strip()[:128],
                "remark": rmk,
                "is_ad_spend": bool(raw.get("is_ad_spend")),
                "confidence": confidence,
                "warnings": warnings,
            })

        # ---- 金额守恒强校验 ----
        sum_amt = round(sum(float(x["amount"] or 0.0) for x in out_items), 2)
        exp_tot = round(float(expected_total or 0.0), 2)
        amount_balanced = True
        if exp_tot > 0 and abs(sum_amt - exp_tot) > 0.05:
            amount_balanced = False
            global_warnings.append(
                f"金额守恒预警：原始总金额 ¥{exp_tot:.2f} 与拆分明细合计 ¥{sum_amt:.2f} 不一致（差 {sum_amt - exp_tot:+.2f}），请核对后再入账"
            )
            for x in out_items:
                x["confidence"] = "red"
    finally:
        if own_session:
            cdb.close()

    return {
        "items": out_items,
        "total_amount": round(sum(float(x["amount"] or 0.0) for x in out_items), 2),
        "expected_total": round(float(expected_total or 0.0), 2),
        "amount_balanced": amount_balanced,
        "warnings": global_warnings,
    }


_LEDGER_UNIT_PAT = r"(?:公斤|千克|kg|KG|Kg|斤|克|g|G|个|箱|袋|瓶|件|包|套|捆|盒|提)"


def _norm_ledger_unit(u: str) -> str:
    s = (u or "").strip()
    if s in ("kg", "KG", "Kg", "千克"):
        return "公斤"
    if s in ("g", "G"):
        return "克"
    return s[:32]


def _extract_qty_unit_price(text: str) -> tuple[float, str, float]:
    """从口语文本中提取可选的 (数量, 单位, 单价)；未出现返回 (0.0, '', 0.0)。"""
    s = (text or "").strip()
    if not s:
        return 0.0, "", 0.0
    qty, unit, up = 0.0, "", 0.0
    used_spans: list[tuple[int, int]] = []

    # 1) 单价：如「单价3.2元/公斤」「单价 3.2」「3.2元/公斤」「0.35元一个」「每斤2.5元」
    m_up = re.search(
        rf"(?:单价|进价|成本价?)(?:为|是|涨到|降到|调到|:|：)?\s*(\d+(?:\.\d+)?)\s*(?:元|块)?\s*(?:[/每1一]\s*({_LEDGER_UNIT_PAT}))?",
        s,
    )
    if not m_up:
        m_up = re.search(
            rf"(\d+(?:\.\d+)?)\s*(?:元|块)\s*(?:/|每|一)\s*({_LEDGER_UNIT_PAT})",
            s,
        )
    if not m_up:
        m_up = re.search(
            rf"每\s*({_LEDGER_UNIT_PAT})\s*(\d+(?:\.\d+)?)\s*(?:元|块)",
            s,
        )
        if m_up:
            up = round(float(m_up.group(2)), 4)
            unit = _norm_ledger_unit(m_up.group(1))
            used_spans.append(m_up.span())
            m_up = None
    if m_up:
        up = round(float(m_up.group(1)), 4)
        if m_up.group(2):
            unit = _norm_ledger_unit(m_up.group(2))
        used_spans.append(m_up.span())

    # 2) 数量 + 单位：如「500公斤」「1000个」（跳过单价片段，避免把「1个」当数量）
    for m_q in re.finditer(rf"(\d+(?:\.\d+)?)\s*({_LEDGER_UNIT_PAT})", s):
        a, b = m_q.span()
        if any(not (b <= ua or a >= ub) for ua, ub in used_spans):
            continue
        # 避开商品名自带规格后缀（如「10号纸箱」「冰糖橙4.5斤」前的编号）
        if m_q.start() > 0 and s[m_q.start() - 1] in ("#", "号"):
            continue
        q_val = round(float(m_q.group(1)), 4)
        if q_val > 0:
            qty = q_val
            if not unit:
                unit = _norm_ledger_unit(m_q.group(2))
            break

    return qty, unit, up


def quick_rule_parse_ledger_text(text: str, default_date: str = "", default_wh_key: str = HQ_KEY) -> list[dict]:
    """轻量确定性兜底解析（当 LLM 未配置或离线单元测试时也能解析常见老板随手记句子）。"""
    s = (text or "").strip()
    if not s:
        return []
    today_iso = default_date if DATE_RE.match(default_date or "") else _date.today().isoformat()
    # 按句号/分号/换行/“顺便”切分多笔事项
    parts = [p.strip() for p in re.split(r"[；;\n。]+|顺便|另外|还有(?=[^0-9])", s) if p.strip()]
    raw_items: list[dict] = []
    for p in parts:
        # 跳过纯水电附加（属于前一条复合房租时保留原文整体解析）
        if re.search(r"\d+\s*个月房租.*?\d+\s*个月押金", s) and len(parts) > 1 and "房租" in s:
            parts = [s]
            break

    from .ledger_sync import match_product_for_ledger

    for p in parts:
        qty_v, unit_v, up_v = _extract_qty_unit_price(p)
        # 剔除单价与「数量+单位」片段后再找总金额，避免把单价或公斤数误当总金额
        cleaned = re.sub(
            rf"(?:单价|进价|成本价?)(?:为|是|涨到|降到|调到|:|：)?\s*\d+(?:\.\d+)?\s*(?:元|块)?\s*(?:[/每1一]\s*{_LEDGER_UNIT_PAT})?",
            " ",
            p,
        )
        cleaned = re.sub(rf"\d+(?:\.\d+)?\s*(?:元|块)\s*(?:/|每|一)\s*{_LEDGER_UNIT_PAT}", " ", cleaned)
        cleaned = re.sub(rf"每\s*{_LEDGER_UNIT_PAT}\s*\d+(?:\.\d+)?\s*(?:元|块)", " ", cleaned)
        cleaned = re.sub(rf"\d+(?:\.\d+)?\s*{_LEDGER_UNIT_PAT}", " ", cleaned)

        amt_val = 0.0
        for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(万|w|W|元|块|个月|月|号|日|斤|公斤|kg)?", cleaned):
            unit_m = m.group(2) or ""
            if unit_m in ("个月", "月", "号", "日", "斤", "公斤", "kg"):
                continue
            v = float(m.group(1))
            if unit_m in ("万", "w", "W"):
                v *= 10000.0
            if v > amt_val:
                amt_val = v
        if amt_val <= 0 and qty_v > 0 and up_v > 0:
            amt_val = round(qty_v * up_v, 2)
        if amt_val <= 0:
            continue
        if amt_val > 0 and qty_v > 0 and up_v <= 0:
            up_v = round(amt_val / qty_v, 4)

        is_income = any(k in p for k in ("卖了", "卖出", "收了", "收到", "收回", "收入", "补偿", "返利", "退回"))
        wh_key, _ = infer_warehouse_key(p, default_wh_key)
        matched_prod = None if is_income else match_product_for_ledger(p, wh_key)
        is_goods = (
            not is_income
            and (
                any(k in p for k in _GOODS_PURCHASE_KEYWORDS)
                or (matched_prod is not None and (qty_v > 0 or up_v > 0 or any(k in p for k in ("买了", "买", "进了", "采购", "进货", "补货"))))
            )
            and not any(x in p for x in ("废纸箱", "纸箱收入", "废品", "押金", "房租", "广告"))
        )
        is_labor = (
            not is_income
            and (
                any(k in p for k in _LABOR_SETTLE_KEYWORDS)
                or ("工资" in p and "代理" not in p)
            )
        )
        is_express = (
            not is_income
            and "快递" in p
            and amt_val >= 2000
            and not any(x in p for x in ("顺丰", "顺风", "办公室"))
        )
        if is_income:
            nature = "defect_recovery"
        elif is_goods:
            nature = "goods_purchase"
        elif is_labor:
            nature = "labor_settle"
        elif is_express:
            nature = "express_settle"
        else:
            nature = "period_expense"
        if nature == "defect_recovery":
            cat = "残次品变现"
        elif nature == "goods_purchase":
            cat = (
                "代发结款" if "代发" in p else
                "包材采购" if any(k in p for k in ("包材", "纸箱", "泡沫箱", "冰袋", "标签", "标贴", "贴纸", "礼盒")) else
                "进货大车运费" if "大车运费" in p else
                "采货货款"
            )
        elif nature == "labor_settle":
            cat = "打包月结工资" if any(k in p for k in _LABOR_SETTLE_KEYWORDS) else "实发工资"
        elif nature == "express_settle":
            cat = "京东快递月结" if "京东" in p else "快递月结"
        else:
            cat = (
                "广告费充值" if ("广告" in p and "充" in p) else
                "房租" if ("房租" in p or "场租" in p) else
                "快递费" if "快递" in p else
                "水电费" if "水电" in p or "电费" in p else
                "售后赔付" if "赔付" in p else
                p[:12]
            )
        raw_items.append({
            "date": today_iso,
            "direction": "income" if is_income else "expense",
            "nature": nature,
            "category": cat,
            "amount": round(amt_val, 2),
            "warehouse_key": wh_key,
            "ref_product_name": matched_prod["name"] if (nature == "goods_purchase" and matched_prod) else "",
            "ref_product_id": matched_prod["id"] if (nature == "goods_purchase" and matched_prod) else None,
            "quantity": qty_v if nature == "goods_purchase" else 0.0,
            "unit": unit_v if nature == "goods_purchase" else "",
            "unit_price": up_v if nature == "goods_purchase" else 0.0,
            "remark": p,
        })
    return raw_items


def parse_ledger_with_ai(
    text: str,
    default_wh_key: str = HQ_KEY,
    image_data_uri: str = "",
    central_db: Session | None = None,
) -> dict:
    """调用云端 LLM（带 AiMemory 记忆注入）把老板随手记文字/截图解析为 7 性质台账草稿；无 LLM 时自动降级规则解析。"""
    from .config import llm_config
    from .routers import ai as ai_mod

    today_iso = _date.today().isoformat()
    cfg = llm_config()
    whs = get_warehouses()
    wh_desc = "、".join([f"{HQ_KEY}=公司总部"] + [f"{w['key']}={w['name']}" for w in whs])

    used_llm = False
    summary = ""
    expected_total = 0.0
    raw_items: list[dict] = []

    if cfg.get("api_key") and cfg.get("base_url") and cfg.get("model"):
        try:
            mem_block = ""
            try:
                with get_sessionmaker(DEFAULT_WAREHOUSE_KEY)() as mdb:
                    mem_block = ai_mod._memory_block(mdb, text)
            except Exception:
                mem_block = ""
            user_prompt = (
                f"今天日期：{today_iso}\n"
                f"可用归属 warehouse_key：{wh_desc}\n"
                f"当前会话默认分仓：{default_wh_key}\n"
                f"{mem_block}\n"
                f"老板描述：{text or '（请识别下方财务/转账凭证图片）'}"
            )
            if image_data_uri:
                user_content = [
                    {"type": "text", "text": user_prompt},
                    {"type": "image_url", "image_url": {"url": image_data_uri}},
                ]
            else:
                user_content = user_prompt

            resp = ai_mod._make_client(cfg).chat.completions.create(
                model=cfg["model"],
                messages=[
                    {"role": "system", "content": LEDGER_AI_SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
                temperature=0.1,
                max_tokens=1600,
            )
            content = (resp.choices[0].message.content or "").strip() if resp.choices else ""
            parsed = ai_mod._extract_json(content)
            if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
                used_llm = True
                summary = str(parsed.get("summary") or "").strip()
                expected_total = float(parsed.get("expected_total") or 0.0)
                raw_items = parsed["items"]
        except Exception as exc:
            print(f"[AI随手记] LLM 解析降级为规则引擎：{exc}")

    if not raw_items:
        raw_items = quick_rule_parse_ledger_text(text, today_iso, default_wh_key)

    guarded = normalize_and_guard_ledger_items(
        raw_items,
        source_text=text,
        default_date=today_iso,
        default_wh_key=default_wh_key,
        expected_total=expected_total,
        central_db=central_db,
    )
    return {
        "ok": True,
        "used_llm": used_llm,
        "summary": summary or (text[:80] if text else "财务凭证识别"),
        **guarded,
    }
