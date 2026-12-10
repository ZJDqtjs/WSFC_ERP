"""重算「彩椒」系列人工计件单价（按新价格表重算全部历史出库人工成本）。

背景（用户 2026-12-08 提出）：
- 彩椒打包的计件单价改成 1.5斤=0.5 元/单、3斤=0.6 元/单、4.5斤=0.7 元/单；
- 12-02 / 12-03 / 12-04 这三天单价上浮 0.1（即 0.6 / 0.7 / 0.8）；
- 历史出库单里这些人工行一部分还是旧的 0.8 元/单（甚至有一条 -1.2），
  要按新价格表把 11-19 以来的全部人工成本重算一遍。

口径：
- 只动「人工」分类的这 8 个彩椒商品；人工是服务类商品，没有 FIFO 批次，
  它的单价就是商品上的「参考成本」(unit_cost)，出库结算也按它结转，
  所以这里同时把 unit_cost / avg_cost 一起改成新单价。
- 每单人工成本 = 该行数量(单) × 当日单价；同时改写
  outbound_lines.unit_price/amount/cogs、stock_movements.amount、outbounds.total_cogs。
- 不跑 recompute_product：那会把人工流水按「一个统一单价」重放，
  日期浮动（12-02~04 +0.1）会被抹掉。

用法:
    python fix_labor_rate_pepper.py                      # dry-run，只打印
    python fix_labor_rate_pepper.py --apply              # 实际写入
    python fix_labor_rate_pepper.py --wh wh01            # 指定分仓（默认当前仓）
    python fix_labor_rate_pepper.py --since 2026-11-19   # 只重算该日期（含）之后的流水
"""
import sys
from collections import defaultdict

from sqlalchemy import select, text

from app.database import get_current_key, get_sessionmaker
from app.models import Outbound, OutboundLine, Product, StockMovement

APPLY = "--apply" in sys.argv

# 商品 id → 基础单价（元/单）。名称里的规格是商品口径，重算前会核对名称含「彩椒」。
RATES = {
    450: 0.50,   # 山东彩椒1.5斤(单果200g+打包
    452: 0.50,   # 彩椒净重1.5斤(120g+打包
    444: 0.60,   # 山东彩椒3斤(单果200g+打包
    447: 0.60,   # 山东彩椒3斤(单果160g+打包
    457: 0.60,   # 山东彩椒3斤(单果100g+打包
    454: 0.60,   # 彩椒净重3斤(120g+打包
    446: 0.70,   # 山东彩椒4.5斤(单果200g+打包
    456: 0.70,   # 彩椒净重4.5斤(120g+打包
}
# 这三天单价上浮 0.1 元/单
BUMP_DATES = {"2026-12-02", "2026-12-03", "2026-12-04"}
BUMP = 0.10


def _arg(name: str, default: str = "") -> str:
    for i, a in enumerate(sys.argv):
        if a == name and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default


WH = _arg("--wh").strip()
SINCE = _arg("--since").strip()


def rate_of(pid: int, day: str) -> float:
    base = RATES[pid]
    return round(base + (BUMP if day in BUMP_DATES else 0.0), 4)


def main() -> int:
    key = WH or get_current_key()
    db = get_sessionmaker(key)()
    try:
        print(f"{'【写入】' if APPLY else '【dry-run】'} 分仓 {key}，起始日期={SINCE or '不限'}\n")
        total_old = total_new = 0.0
        touched_out: set[int] = set()
        plan: list[tuple[int, float, float]] = []
        for pid, base in sorted(RATES.items()):
            p = db.get(Product, pid)
            if not p:
                print(f"  [跳过] #{pid}：该分仓没有这个商品")
                continue
            if p.category != "人工" or "彩椒" not in (p.name or ""):
                print(f"  [跳过] #{pid} {p.name}：分类={p.category}，名称不含「彩椒」（id 可能已变动，请核对）")
                continue
            old_sum = new_sum = 0.0
            rows = 0
            for line, day in db.execute(
                select(OutboundLine, Outbound.date)
                .join(Outbound, Outbound.id == OutboundLine.outbound_id)
                .where(OutboundLine.product_id == pid, OutboundLine.line_type == "pack")
            ).all():
                if SINCE and (day or "") < SINCE:
                    continue
                r = rate_of(pid, day or "")
                amt = round((line.quantity_base or 0.0) * r, 2)
                old_sum += line.cogs or 0.0
                new_sum += amt
                rows += 1
                if abs((line.cogs or 0.0) - amt) > 1e-6:
                    touched_out.add(line.outbound_id)
                line.unit_price = r
                line.amount = amt
                line.cogs = amt
            for mv in db.execute(
                select(StockMovement).where(StockMovement.product_id == pid)
            ).scalars():
                if SINCE and (mv.date or "") < SINCE:
                    continue
                mv.amount = round(abs(mv.quantity_base or 0.0) * rate_of(pid, mv.date or ""), 2)
            if APPLY:
                p.unit_cost = base
                p.avg_cost = base
            plan.append((pid, old_sum, new_sum))
            total_old += old_sum
            total_new += new_sum
            print(f"  #{pid} {p.name}：单价 {p.unit_cost:g} → {base:g}，人工行 {rows} 条，"
                  f"成本 {old_sum:.2f} → {new_sum:.2f}（{new_sum - old_sum:+.2f}）")
        if not plan:
            print("没有需要重算的商品")
            return 0

        print(f"\n受影响出库单 {len(touched_out)} 张；人工成本合计 {total_old:.2f} → {total_new:.2f}"
              f"（{total_new - total_old:+.2f} 元，即毛利同向变动）")

        if APPLY and touched_out:
            db.flush()
            ids = list(touched_out)
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                db.execute(
                    text(
                        "UPDATE outbounds SET total_cogs = "
                        "COALESCE((SELECT ROUND(SUM(cogs), 2) FROM outbound_lines "
                        "WHERE outbound_id = outbounds.id), 0) "
                        f"WHERE id IN ({','.join(str(int(x)) for x in chunk)})"
                    )
                )
            db.flush()
        if APPLY:
            db.commit()
            print("已写入（出库行成本、库存流水金额、出库单总成本、商品参考成本/均价）")
        else:
            db.rollback()
            print("dry-run 结束：确认无误后加 --apply 写入")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
