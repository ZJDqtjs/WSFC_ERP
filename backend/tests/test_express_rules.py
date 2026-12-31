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


def _yt_zone_carrier(**overrides):
    raw = {
        "id": "yt", "name": "李总家圆通快递", "mode": "zone",
        "label_fee": 4.15, "vol_divisor": 8000,
        "zones": [
            {"name": "普通地区", "provinces": ["天津", "河北", "浙江"],
             "tiers": [{"max_kg": 1, "fee": 1.6}, {"max_kg": 2, "fee": 2.25},
                       {"max_kg": 3, "fee": 2.7}, {"max_kg": 5, "fee": 3.9}],
             "over_mode": "per_kg", "over_price": 2},
            {"name": "北上深", "provinces": ["北京", "上海", "广东"],
             "tiers": [{"max_kg": 1, "fee": 2.6}, {"max_kg": 2, "fee": 3.25},
                       {"max_kg": 3, "fee": 3.7}, {"max_kg": 5, "fee": 5.7}],
             "over_mode": "per_kg", "over_price": 2.5},
            {"name": "西北、海南", "provinces": ["海南", "甘肃", "青海", "宁夏"],
             "tiers": [{"max_kg": 1, "fee": 3}, {"max_kg": 2, "fee": 4},
                       {"max_kg": 3, "fee": 5}, {"max_kg": 5, "fee": 8}],
             "over_mode": "per_kg", "over_price": 3.5},
            {"name": "内蒙", "provinces": ["内蒙古"],
             "tiers": [{"max_kg": 1, "fee": 6}],
             "over_mode": "step", "over_step_kg": 1, "over_price": 6},
            {"name": "偏远地区", "provinces": ["西藏", "新疆"],
             "tiers": [{"max_kg": 1, "fee": 14}],
             "over_mode": "step", "over_step_kg": 1, "over_price": 14},
        ],
    }
    raw.update(overrides)
    return normalize_express_carrier(raw)


def test_zone_mode_round_table():
    yt = _yt_zone_carrier()
    # 普通地区：分段价 + 面单费 4.15
    assert compute_express_fee(0.5, yt) == 5.75
    assert compute_express_fee(1.0, yt) == 5.75
    assert compute_express_fee(1.5, yt) == 6.4
    assert compute_express_fee(2.0, yt) == 6.4
    assert compute_express_fee(3.0, yt) == 6.85
    assert compute_express_fee(5.0, yt) == 8.05
    # 5.01kg 以上：重量 × 单价 2 元/KG
    assert compute_express_fee(6.0, yt) == 16.15
    assert compute_express_fee(10.0, yt) == 24.15

    # 按省份 / 区域名定位（省份带「省/市」后缀也能命中）
    assert compute_express_fee(0.5, yt, zone="北京") == 6.75
    assert compute_express_fee(0.5, yt, zone="北京市") == 6.75
    assert compute_express_fee(4.0, yt, zone="上海市") == 9.85
    assert compute_express_fee(6.0, yt, zone="广东省") == 19.15
    assert compute_express_fee(2.0, yt, zone="西北、海南") == 8.15
    assert compute_express_fee(6.0, yt, zone="宁夏") == 25.15

    # 6+6 / 14+14：首 kg 固定 + 每续 1kg 加收
    assert compute_express_fee(1.0, yt, zone="内蒙古") == 10.15
    assert compute_express_fee(2.0, yt, zone="内蒙古") == 16.15
    assert compute_express_fee(3.0, yt, zone="内蒙古") == 22.15
    assert compute_express_fee(0.8, yt, zone="西藏") == 18.15
    assert compute_express_fee(1.0, yt, zone="新疆") == 18.15
    assert compute_express_fee(2.5, yt, zone="新疆") == 46.15

    # 未匹配的省份回落到第一个区域（普通地区）
    assert compute_express_fee(0.5, yt, zone="未知地方") == 5.75


def test_volumetric_weight_and_label_fee():
    yt = _yt_zone_carrier()
    # 30×20×20=12000cm³ ÷ 8000 = 1.5kg，实重 0.5kg → 按 1.5kg 计（2.25 + 4.15）
    assert compute_express_fee(0.5, yt, volume_cm3=12000) == 6.4
    # 实重更大时取实重
    assert compute_express_fee(2.0, yt, volume_cm3=12000) == 6.4
    # 不计泡（系数 0）时忽略体积
    no_vol = _yt_zone_carrier(vol_divisor=0)
    assert compute_express_fee(0.5, no_vol, volume_cm3=12000) == 5.75
    # 面单费为 0 时单纯按分段价
    no_label = _yt_zone_carrier(label_fee=0)
    assert compute_express_fee(0.5, no_label) == 1.6
    assert compute_express_fee(6.0, no_label) == 12.0


def test_zone_validation():
    bad_list = [
        {"name": "A", "mode": "zone", "zones": []},
        {"name": "A", "mode": "zone", "zones": [{"name": "", "tiers": [{"max_kg": 1, "fee": 2}]}]},
        {"name": "A", "mode": "zone", "zones": [
            {"name": "普通", "tiers": [{"max_kg": 1, "fee": 2}]},
            {"name": "普通", "tiers": [{"max_kg": 2, "fee": 3}]},
        ]},
        {"name": "A", "mode": "zone", "zones": [{"name": "普通", "tiers": [{"max_kg": 1, "fee": -1}]}]},
        {"name": "A", "mode": "zone", "zones": [{"name": "普通", "tiers": [], "over_price": 0}]},
        {"name": "A", "mode": "zone", "zones": [
            {"name": "普通", "tiers": [{"max_kg": 1, "fee": 2}], "over_mode": "step", "over_step_kg": 0}
        ]},
        {"name": "A", "mode": "tiered", "label_fee": -1},
        {"name": "A", "mode": "tiered", "vol_divisor": -100},
    ]
    for bad in bad_list:
        try:
            _validate_carrier(bad)
            raise AssertionError(f"Expected HTTPException for {bad}")
        except HTTPException:
            pass

    # 合法配置能通过
    _validate_carrier(_yt_zone_carrier())
    _validate_carrier({
        "name": "A", "mode": "zone", "label_fee": 0, "vol_divisor": 0,
        "zones": [{"name": "普通", "tiers": [{"max_kg": 1, "fee": 2}], "over_mode": "step",
                   "over_step_kg": 1, "over_price": 2}],
    })
