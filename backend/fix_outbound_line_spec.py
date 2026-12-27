"""回填出库明细里为空的「规格」（sale 行），消掉财务报表 · 规格出库排行里的「未标规格」。

背景（2026-12-27 用户反馈 12 月财务报表出现 726 单「未标规格」）：
- 出库行的 spec 有两个来源：聚水潭导入会写外部商品名（jst_spec_label）；其余路径走
  services.build_order 回退商品资料里的「规格说明」p.spec —— 但大多数订单商品没填规格说明
  （wh01 227 个订单商品里 210 个 p.spec 为空），于是京东POP 导入 / 货款回收 / 刷单建出来的
  sale 行 spec 全是空串，报表把不同商品、甚至 单/公斤 两种单位一起归到「未标规格」，
  数量加出来是错误的（12 月显示 2726.15 单 = 732 单 + 1994.2 公斤）。
- 修复口径：
  1) 代码：build_order / POP 导入 / 线下折让 的规格回退顺序改为 p.spec → p.name
     （商品名本身就是规格描述，和聚水潭口径一致）；
  2) 本脚本：按同一口径回填历史 sale 行的空 spec（各分仓）；
     p.spec 和 p.name 都为空的极少数行跳过并打印。

用法:
    python fix_outbound_line_spec.py          # dry-run，只打印
    python fix_outbound_line_spec.py --apply  # 实际写入
"""
import sys

from sqlalchemy import func, select, update

from app.database import get_sessionmaker, get_warehouses
from app.models import OutboundLine, Product

APPLY = "--apply" in sys.argv
CHUNK = 400


def _fallback_spec(p: Product | None) -> str:
    if p is None:
        return ""
    return (p.spec or "").strip() or (p.name or "").strip()


def _fix_warehouse(db) -> tuple[int, int, list[tuple[str, int]]]:
    """回填一个分仓。返回 (将修行数, 无法回填行数, [(新规格, 行数) 前几名])。"""
    rows = db.execute(
        select(OutboundLine.id, OutboundLine.product_id).where(
            OutboundLine.line_type == "sale",
            func.trim(func.coalesce(OutboundLine.spec, "")) == "",
        )
    ).all()
    if not rows:
        return 0, 0, []
    by_pid: dict[int, list[int]] = {}
    for line_id, pid in rows:
        by_pid.setdefault(pid, []).append(line_id)

    products = {p.id: p for p in db.scalars(select(Product).where(Product.id.in_(list(by_pid)))).all()}
    fixed = 0
    skipped = 0
    stat: dict[str, int] = {}
    for pid, ids in by_pid.items():
        spec = _fallback_spec(products.get(pid))
        if not spec:
            skipped += len(ids)
            continue
        stat[spec] = stat.get(spec, 0) + len(ids)
        fixed += len(ids)
        if APPLY:
            for i in range(0, len(ids), CHUNK):
                chunk = ids[i:i + CHUNK]
                db.execute(update(OutboundLine).where(OutboundLine.id.in_(chunk)).values(spec=spec))
    top = sorted(stat.items(), key=lambda kv: -kv[1])[:8]
    return fixed, skipped, top


def main() -> int:
    warehouses = get_warehouses() or []
    if not warehouses:
        print("未找到任何分仓")
        return 0
    print(f"{'【写入】' if APPLY else '【dry-run】'} 回填空规格（sale 行）→ 商品规格说明 / 商品名\n")
    total_fix = 0
    total_skip = 0
    for wh in warehouses:
        key, name = wh.get("key"), wh.get("name") or wh.get("key")
        db = get_sessionmaker(key)()
        try:
            fixed, skipped, top = _fix_warehouse(db)
            if not fixed and not skipped:
                continue
            print(f"==== 分仓 {name}（{key}）：{'将回填' if not APPLY else '回填'} {fixed} 行，跳过 {skipped} 行 ====")
            for spec, n in top:
                print(f"    {spec}  ×{n}")
            if APPLY:
                db.commit()
                print("    已提交")
            print("")
            total_fix += fixed
            total_skip += skipped
        finally:
            db.close()
    if APPLY:
        print(f"完成：回填 {total_fix} 行，跳过 {total_skip} 行")
    else:
        print(f"dry-run 结束：将回填 {total_fix} 行，跳过 {total_skip} 行；确认后加 --apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())