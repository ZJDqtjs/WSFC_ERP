"""只读 FIFO 成本构成追溯。无法验证的流水保留为未拆分金额。"""
from collections import deque


def replay_cost_components(moves, inbound_components, target_ids, diagnostics=None):
    """按业务日期、流水 ID 顺序处理，返回目标出库的货款、费用及未拆分金额。

    inbound_components 按入库单 ID 保存 (商品货款, 已计入批次的费用)。
    调价、锁价、未回补负库存及无来源入库无法可靠还原采购构成。
    """
    layers = deque()
    backorders = deque()
    targets = {}
    for m in moves:
        qty = float(m.quantity_base or 0)
        amount = float(m.amount or 0)
        if m.move_type == "ucost":
            continue
        if m.move_type in ("avg", "cost", "cost_set"):
            for layer in layers:
                layer[1] = None
                layer[2] = "revaluation"
            continue
        if qty > 0:
            components = inbound_components.get(m.ref_id) if m.ref_type == "inbound" and m.move_type == "in" else None
            unit = None
            reason = f"other_inbound:{m.ref_type or 'unknown'}:{m.move_type or 'unknown'}"
            if components and abs(sum(components) - amount) < 0.011:
                unit = (components[0] / qty, components[1] / qty)
                reason = ""
            elif m.ref_type == "inbound":
                reason = "inbound_mismatch" if components else "missing_inbound"
            remaining = qty
            # 与库存 FIFO 相同，后续入库优先回补超卖；回补成本归回原出库。
            while remaining > 1e-9 and backorders:
                entry = backorders[0]
                take = min(remaining, entry[0])
                state = entry[1]
                if state is not None:
                    state["pending"] -= take
                    if unit is None:
                        state["reason"] = state["reason"] or reason
                    else:
                        state["goods"] += take * unit[0]
                        state["fees"] += take * unit[1]
                entry[0] -= take
                remaining -= take
                if entry[0] <= 1e-9:
                    backorders.popleft()
            if remaining > 1e-9:
                layers.append([remaining, unit, reason])
            continue
        if qty >= 0:
            continue
        remaining = -qty
        latest = bool(m.cost_locked)
        known_goods = known_fees = 0.0
        reason = "locked" if latest else ""
        while remaining > 1e-9 and layers:
            layer = layers[-1] if latest else layers[0]
            take = min(remaining, layer[0])
            if layer[1] is None:
                reason = reason or layer[2]
            else:
                known_goods += take * layer[1][0]
                known_fees += take * layer[1][1]
            layer[0] -= take
            remaining -= take
            if layer[0] <= 1e-9:
                layers.pop() if latest else layers.popleft()
        state = None
        if m.id in target_ids:
            state = targets[m.id] = {"goods": known_goods, "fees": known_fees, "reason": reason,
                                    "pending": remaining, "amount": amount,
                                    "product_id": getattr(m, "product_id", None), "date": getattr(m, "date", None)}
        if remaining > 1e-9 and not (latest and "[锁价]" in str(m.remark or "")):
            backorders.append([remaining, state])
    results = {}
    for mid, state in targets.items():
        amount = state["amount"]
        reason = state["reason"] or ("negative_stock" if state["pending"] > 1e-9 else "")
        if not reason and abs(state["goods"] + state["fees"] - amount) > 0.00011:
            reason = "movement_mismatch"
        if reason:
            results[mid] = (0.0, 0.0, amount)
            if diagnostics is not None:
                entry = diagnostics.setdefault(reason, {"count": 0, "amount": 0.0, "samples": []})
                entry["count"] += 1
                entry["amount"] += amount
                if len(entry["samples"]) < 5:
                    entry["samples"].append({"movement_id": mid, "product_id": state["product_id"], "date": state["date"]})
        else:
            goods, fees = state["goods"], state["fees"]
            results[mid] = (goods, fees, amount - goods - fees)
    return results
