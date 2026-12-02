"""单环线轨道几何与占段计算。

全部使用整数毫米，不做任何浮点运算。
坐标约定：环线顺时针展开到数轴 [0, L)，0 与 L 是同一个物理点（起点）。
列车车头坐标 head 落在 [0, L)，车身占据开区间 (tail, head]，
其中 tail = head - length（按需减一圈提升到数轴上）。
轨段占据 [start, end)。两端点正好贴合（重叠长度为 0）不算占段。
"""
from __future__ import annotations

from typing import Iterable, Mapping


def normalize(head_mm: int, loop_mm: int) -> int:
    """把任意整数坐标归一化到 [0, L)。"""
    return head_mm % loop_mm


def lifted_body(head_mm: int, length_mm: int, loop_mm: int) -> tuple[int, int]:
    """返回提升到数轴上的车身开区间 (tail, head)，head 取 [0, L) 内的副本。

    前置条件：0 < length_mm <= loop_mm。
    """
    h = head_mm % loop_mm
    t = h - length_mm
    return t, h


def occupied_segments(
    head_mm: int,
    length_mm: int,
    segments: Iterable[dict],
    loop_mm: int,
) -> list[str]:
    """返回列车当前正长度重叠的轨段 id，按顺时针（自车尾向车头）排序。

    segments 的每个元素为 {"id", "start_mm", "end_mm"}，
    start/end 为 [0, L] 上的半开区间 [start, end)。
    """
    tail, head = lifted_body(head_mm, length_mm, loop_mm)
    hits: list[tuple[int, str]] = []
    for seg in segments:
        seg_id = seg["id"]
        a, b = seg["start_mm"], seg["end_mm"]
        # 车身区间长度 <= L，检查 -L/0/+L 三个副本足以覆盖全部重叠。
        for shift in (-loop_mm, 0, loop_mm):
            aa, bb = a + shift, b + shift
            # 开区间相交且重叠长度严格大于 0：bb > tail 且 aa < head
            if bb > tail and aa < head:
                hits.append((aa, seg_id))
                break  # 同一轨段的不同副本只计一次
    hits.sort(key=lambda item: item[0])
    seen: set[str] = set()
    ordered: list[str] = []
    for _, seg_id in hits:
        if seg_id not in seen:
            seen.add(seg_id)
            ordered.append(seg_id)
    return ordered


def simulate_move(
    head_mm: int,
    length_mm: int,
    distance_mm: int,
    loop_mm: int,
    segments: Iterable[dict],
    other_occupancy: Mapping[str, str],
) -> tuple[int, str | None]:
    """计算一次前移的实际距离与阻挡段。

    other_occupancy: {轨段 id: 占用该车的 id}，只包含其他列车。
    返回 (actual_mm, blocking_segment_id)；无阻挡时 blocking_segment_id 为 None。

    规则：列车只向前（顺时针）走。途中任一其他列车占段的入口一旦落在
    请求距离内，就停在该入口（车头坐标恰好等于入口，重叠长度为 0 故不构成占用）；
    取入口距离最小的占段为阻挡段。
    """
    h = head_mm % loop_mm
    best_dist: int | None = None
    best_seg: str | None = None

    for seg in segments:
        seg_id = seg["id"]
        if seg_id not in other_occupancy:
            continue
        a, b = seg["start_mm"], seg["end_mm"]
        if a < h < b:
            # 车头已经在该占段内部：一步都不能走。
            entry_dist = 0
        else:
            # h == a 时入口就是当前点（距离 0）；h == b 时该段在身后，取一圈后的入口。
            entry_dist = (a - h) % loop_mm
        if entry_dist > distance_mm:
            continue
        if best_dist is None or entry_dist < best_dist:
            best_dist, best_seg = entry_dist, seg_id

    if best_dist is None:
        return distance_mm, None
    return best_dist, best_seg


def freed_segments(before: list[str], after: list[str]) -> list[str]:
    """前移后腾出的轨段，保持 before 的顺时针顺序。"""
    after_set = set(after)
    return [seg_id for seg_id in before if seg_id not in after_set]


def segment_ranges(seg_ids: Iterable[str], segments: Iterable[dict]) -> list[dict]:
    """按给定顺序返回段号对应的 [start, end) 坐标快照。"""
    by_id = {seg["id"]: seg for seg in segments}
    return [
        {"start_mm": by_id[seg_id]["start_mm"], "end_mm": by_id[seg_id]["end_mm"]}
        for seg_id in seg_ids
        if seg_id in by_id
    ]


def ring_neighbor_segments(
    segments: Iterable[dict], left_id: str, right_id: str
) -> tuple[dict, dict]:
    """校验两段在环线上相邻并返回 (left, right)。

    left 必须是 right 的直接前驱（按 seq 顺时针）。跨环线起点的相邻对
    （末段, 首段）不允许改界：环线起点固定为 0，移动该分界会把首段起点
    挪离 0，违反“保留环线起点”的约定。
    """
    ordered = sorted(segments, key=lambda s: s["seq"])
    ids = [seg["id"] for seg in ordered]
    if left_id not in ids or right_id not in ids:
        raise ValueError(f"轨段 {left_id} 或 {right_id} 不存在")
    idx = ids.index(left_id)
    if idx == len(ids) - 1:
        raise ValueError(
            f"轨段 {left_id} 与 {right_id} 跨环线起点相邻，起点固定不可改界"
        )
    if ids[idx + 1] != right_id:
        raise ValueError(f"轨段 {left_id} 与 {right_id} 在环线上不相邻")
    return ordered[idx], ordered[idx + 1]


def move_boundary(
    segments: list[dict],
    left_id: str,
    right_id: str,
    new_boundary_mm: int,
) -> list[dict]:
    """返回改界后的轨段副本：相邻两段分界移到 new_boundary_mm。

    段号、seq 与环线起点不变；只改 left 的 end_mm 与 right 的 start_mm。
    新分界须严格落在两段合并区间 (left.start_mm, right.end_mm)，
    改后两段各为正长度。
    """
    ordered = sorted(segments, key=lambda s: s["seq"])
    result = [dict(seg) for seg in ordered]
    left = next(s for s in result if s["id"] == left_id)
    right = next(s for s in result if s["id"] == right_id)
    if not (left["start_mm"] < new_boundary_mm < right["end_mm"]):
        raise ValueError(
            f"新分界 {new_boundary_mm} 不在两段合并区间 "
            f"({left['start_mm']}, {right['end_mm']})，改后两段须各为正长度"
        )
    left["end_mm"] = new_boundary_mm
    right["start_mm"] = new_boundary_mm
    return result
