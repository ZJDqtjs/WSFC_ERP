import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException
from app.routers.express import _validate_carrier
from app.services import compute_express_fee, normalize_express_carrier, normalize_express_config


def test_tiered_custom_first_and_step_kg():
    # 老规则兼容：未传 first_kg / extra_step_kg 默认 1kg
    legacy = normalize_express_carrier({"id": "jd", "name": "京东", "mode": "tiered", "first_kg_fee": 3.6, "per_extra_kg": 1.0, "round_up": True})
    assert legacy["first_kg"] == 1.0
    assert legacy["extra_step_kg"] == 1.0
    assert compute_express_fee(0.5, legacy) == 3.6
    assert compute_express_fee(1.0, legacy) == 3.6
    assert compute_express_fee(1.1, legacy) == 4.6
    assert compute_express_fee(2.0, legacy) == 4.6
    assert compute_express_fee(2.1, legacy) == 5.6

    # 自定义 0.5kg 首重 + 每超 0.5kg 加收 0.8（向上取整）
    half = normalize_express_carrier({
        "id": "yt", "name": "圆通", "mode": "tiered",
        "first_kg": 0.5, "first_kg_fee": 2.5,
        "extra_step_kg": 0.5, "per_extra_kg": 0.8, "round_up": True,
    })
    assert compute_express_fee(0.4, half) == 2.5
    assert compute_express_fee(0.5, half) == 2.5
    assert compute_express_fee(0.51, half) == 3.3
    assert compute_express_fee(1.0, half) == 3.3
    assert compute_express_fee(1.01, half) == 4.1
    assert compute_express_fee(1.5, half) == 4.1

    # 自定义 3kg 首重 + 每超 1kg 加收 1.2（不向上取整）
    heavy = normalize_express_carrier({
        "id": "sf", "name": "顺丰", "mode": "tiered",
        "first_kg": 3.0, "first_kg_fee": 5.0,
        "extra_step_kg": 1.0, "per_extra_kg": 1.2, "round_up": False,
    })
    assert compute_express_fee(2.8, heavy) == 5.0
    assert compute_express_fee(3.0, heavy) == 5.0
    assert compute_express_fee(3.5, heavy) == 5.6

    # 浮点边界：0.4 - 0.1 = 0.3，除以 0.1 应为精确 3 段而非 4 段
    fp_edge = normalize_express_carrier({
        "id": "fp", "name": "浮点测试", "mode": "tiered",
        "first_kg": 0.1, "first_kg_fee": 1.0,
        "extra_step_kg": 0.1, "per_extra_kg": 0.5, "round_up": True,
    })
    assert compute_express_fee(0.4, fp_edge) == 2.5


def test_steps_mode_and_overflow():
    steps = normalize_express_carrier({
        "id": "st", "name": "分段快递", "mode": "steps",
        "tiers": [
            {"max_kg": 3.0, "fee": 5.0},
            {"max_kg": 0.5, "fee": 2.5},
            {"max_kg": 1.0, "fee": 3.0},
        ],
        "extra_step_kg": 0.5, "per_extra_kg": 0.6, "round_up": True,
    })
    # 自动按 max_kg 升序排列
    assert [t["max_kg"] for t in steps["tiers"]] == [0.5, 1.0, 3.0]
    assert compute_express_fee(0.3, steps) == 2.5
    assert compute_express_fee(0.5, steps) == 2.5
    assert compute_express_fee(0.6, steps) == 3.0
    assert compute_express_fee(1.0, steps) == 3.0
    assert compute_express_fee(2.5, steps) == 5.0
    assert compute_express_fee(3.0, steps) == 5.0
    assert compute_express_fee(3.2, steps) == 5.6
    assert compute_express_fee(3.5, steps) == 5.6
    assert compute_express_fee(3.6, steps) == 6.2


def test_flat_mode_and_validation():
    flat = normalize_express_carrier({"id": "fl", "name": "按斤", "mode": "flat", "rate_per_kg": 2.5})
    assert compute_express_fee(2.0, flat) == 5.0
    assert compute_express_fee(1.1, flat) == 2.75

    # 校验非法输入
    for bad in [
        {"name": "A", "mode": "tiered", "first_kg": 0},
        {"name": "A", "mode": "tiered", "extra_step_kg": -1},
        {"name": "A", "mode": "steps", "tiers": []},
        {"name": "A", "mode": "steps", "tiers": [{"max_kg": 0, "fee": 3}]},
    ]:
        try:
            _validate_carrier(bad)
            raise AssertionError(f"Expected HTTPException for {bad}")
        except HTTPException:
            pass

    doc = normalize_express_config({"default_carrier": "st", "carriers": [flat]})
    assert doc["default_carrier"] == "fl"
