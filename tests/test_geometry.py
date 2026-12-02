"""纯几何逻辑单元测试（整数毫米，无 I/O）。"""
from __future__ import annotations

import pytest

from app.geometry import (
    freed_segments,
    lifted_body,
    normalize,
    occupied_segments,
    simulate_move,
)

SEGMENTS_4000 = [
    {"id": "S1", "seq": 1, "start_mm": 0, "end_mm": 1000},
    {"id": "S2", "seq": 2, "start_mm": 1000, "end_mm": 2000},
    {"id": "S3", "seq": 3, "start_mm": 2000, "end_mm": 3000},
    {"id": "S4", "seq": 4, "start_mm": 3000, "end_mm": 4000},
]
LOOP = 4000

SEGMENTS_5000 = SEGMENTS_4000 + [
    {"id": "S5", "seq": 5, "start_mm": 4000, "end_mm": 5000},
]


def test_normalize_and_lifted_body():
    assert normalize(4600, LOOP) == 600
    assert normalize(0, LOOP) == 0
    assert lifted_body(600, 1200, LOOP) == (-600, 600)
    # 车头恰好在起点：开区间 (head-L, head)
    assert lifted_body(0, 1200, LOOP) == (-1200, 0)


def test_occupied_tail_spans_segments():
    # T1: 车头 600，车长 1200，车尾 -600 -> 压 S4 与 S1
    assert occupied_segments(600, 1200, SEGMENTS_4000, LOOP) == ["S4", "S1"]


def test_occupied_head_at_segment_entry_zero_overlap_not_counted():
    # 车头正好在 S4 入口 3000，车身 (2000, 3000]：S3 正长度重叠，S4 仅端点贴合不算
    assert occupied_segments(3000, 1000, SEGMENTS_4000, LOOP) == ["S3"]


def test_occupied_cross_origin():
    # 车头 400，车长 1200，车尾 -800 -> S4 与 S1
    assert occupied_segments(400, 1200, SEGMENTS_4000, LOOP) == ["S4", "S1"]


def test_occupied_tail_exactly_at_origin():
    # 车尾正好在 0：区间 (0, 1000]，S4 端点贴合不算占段
    assert occupied_segments(1000, 1000, SEGMENTS_4000, LOOP) == ["S1"]


def test_occupied_full_loop_train_touches_all_but_boundary():
    # 车长等于一圈：除车头所在边界外每段都有正长度重叠
    occ = occupied_segments(600, LOOP, SEGMENTS_4000, LOOP)
    assert sorted(occ) == ["S1", "S2", "S3", "S4"]


def test_occupied_single_segment_full_loop():
    one = [{"id": "ALL", "seq": 1, "start_mm": 0, "end_mm": LOOP}]
    assert occupied_segments(600, LOOP, one, LOOP) == ["ALL"]


def test_simulate_blocked_at_entry():
    # T1 头 600 占 S4/S1；T2 占 S2 -> 入口 1000，走 400 即停
    actual, block = simulate_move(
        600, 1200, 2500, LOOP, SEGMENTS_4000, {"S2": "T2"}
    )
    assert (actual, block) == (400, "S2")


def test_simulate_block_zero_when_head_already_inside_other_segment():
    # 车头落在别车占段内部，一步不能走
    actual, block = simulate_move(
        1500, 100, 100, LOOP, SEGMENTS_4000, {"S2": "T2"}
    )
    assert (actual, block) == (0, "S2")


def test_simulate_head_at_entry_means_blocked_zero():
    # 车头恰好顶在占段入口，重叠为 0 但前移即冲突
    actual, block = simulate_move(
        1000, 500, 300, LOOP, SEGMENTS_4000, {"S2": "T2"}
    )
    assert (actual, block) == (0, "S2")


def test_simulate_block_beyond_request_distance_is_ignored():
    # 阻挡入口距离 400，只请求 300 -> 按请求走完，无阻挡
    actual, block = simulate_move(
        600, 1200, 300, LOOP, SEGMENTS_4000, {"S2": "T2"}
    )
    assert (actual, block) == (300, None)


def test_simulate_blocking_segment_behind_uses_next_lap():
    # 占段 S3 在身后（车头 3400 在 S4 内），其下一圈入口距离 2600
    actual, block = simulate_move(
        3400, 100, 3000, LOOP, SEGMENTS_4000, {"S3": "T2"}
    )
    assert (actual, block) == (2600, "S3")


def test_simulate_closest_segment_wins():
    actual, block = simulate_move(
        600, 1200, 2500, LOOP, SEGMENTS_4000,
        {"S2": "T2", "S3": "T2"},
    )
    assert (actual, block) == (400, "S2")


def test_simulate_full_lap_request_without_blockers():
    actual, block = simulate_move(600, 1200, LOOP, LOOP, SEGMENTS_4000, {})
    assert (actual, block) == (LOOP, None)


def test_simulate_request_distance_exactly_entry_distance_stops_there():
    # 请求距离恰好等于阻挡入口距离：停在入口，仍算被挡
    actual, block = simulate_move(600, 1200, 400, LOOP, SEGMENTS_4000, {"S2": "T2"})
    assert (actual, block) == (400, "S2")


def test_full_loop_train_blocks_everything_in_single_segment_ring():
    one = [{"id": "ALL", "seq": 1, "start_mm": 0, "end_mm": LOOP}]
    # 一辆车长等于一圈占住唯一轨段；另一辆在任何位置都立即被挡
    actual, block = simulate_move(123, 10, 500, LOOP, one, {"ALL": "T1"})
    assert (actual, block) == (0, "ALL")


def test_freed_segments_order_follows_before():
    assert freed_segments(["S4", "S1", "S2"], ["S1", "S2"]) == ["S4"]
    assert freed_segments(["S1"], ["S1", "S2"]) == []


def test_five_segment_loop_demo_occupancy():
    # 5000 mm 环线上的演示列车
    assert occupied_segments(600, 1200, SEGMENTS_5000, 5000) == ["S5", "S1"]
    assert occupied_segments(2600, 1200, SEGMENTS_5000, 5000) == ["S2", "S3"]
    # T2 绕过起点后车头 400：车身 (-800, 400]，占 S5/S1
    assert occupied_segments(400, 1200, SEGMENTS_5000, 5000) == ["S5", "S1"]
    # T1 车头 1200 时车尾恰好 0，S5 端点贴合不算；车头已进 S2 200 mm
    assert occupied_segments(1200, 1200, SEGMENTS_5000, 5000) == ["S1", "S2"]


def test_five_segment_simulate_block_and_cross_origin():
    others = {"S2": "T2", "S3": "T2"}
    # T1 头 600，S2 入口 1000，距离 400
    assert simulate_move(600, 1200, 2500, 5000, SEGMENTS_5000, others) == (400, "S2")
    # T2 头 2600 一路空到 S5/S1（T1 占），S5 入口 4000 距离 1400
    others2 = {"S5": "T1", "S1": "T1"}
    assert simulate_move(2600, 1200, 2800, 5000, SEGMENTS_5000, others2) == (1400, "S5")
