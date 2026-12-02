"""调车业务服务。

并发前移与改界共用一把模块级 asyncio.Lock 串行化：FastAPI 的 asyncio
锁按协程获取顺序（FIFO）放行，因此“入账顺序”即请求获得锁的顺序；每个
请求在独立的 BEGIN IMMEDIATE 事务里读取**最新**段界与车位、完成计算并提交，
后办者看到的是前一笔提交后的状态。改界冲突时抛错、整笔不写库，
段界保持原样。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

from . import db as database
from .geometry import (
    freed_segments,
    move_boundary,
    normalize,
    occupied_segments,
    ring_neighbor_segments,
    segment_ranges,
    simulate_move,
)

_op_lock = asyncio.Lock()


class TrainNotFound(Exception):
    pass


class InvalidDistance(Exception):
    pass


class InvalidBoundary(Exception):
    """改界请求本身无效（段号未知/不相邻/跨起点/新分界越界或过期），映射 422。"""


class BoundaryConflict(Exception):
    """改界会让两车同占一段；整笔未落库，原段界保留，映射 409。"""

    def __init__(
        self,
        left_segment: str,
        right_segment: str,
        boundary_before_mm: int,
        requested_boundary_mm: int,
        conflict_segments: list[str],
        segment_rows: list[dict],
        train_rows: list[dict],
        occupancy: dict[str, list[str]],
        loop: int,
        new_left: dict,
        new_right: dict,
    ) -> None:
        message = (
            f"改界 {left_segment}/{right_segment} 至 {requested_boundary_mm} mm "
            f"会让两车同占轨段 {'、'.join(conflict_segments)}，"
            f"已退回并保留原段界 {boundary_before_mm} mm"
        )
        super().__init__(message)
        self.left_segment = left_segment
        self.right_segment = right_segment
        self.boundary_before_mm = boundary_before_mm
        self.requested_boundary_mm = requested_boundary_mm
        self.conflict_segments = conflict_segments
        self.segment_rows = segment_rows
        self.train_rows = train_rows
        self.occupancy = occupancy
        self.loop = loop
        self.new_left = new_left
        self.new_right = new_right

    def detail(self) -> dict:
        """409 响应体：被拒的改界预演、冲突段，以及退回后实际生效的段界与车位。"""
        return {
            "error": "boundary_conflict",
            "message": str(self),
            "left_segment": self.left_segment,
            "right_segment": self.right_segment,
            "boundary_before_mm": self.boundary_before_mm,
            "requested_boundary_mm": self.requested_boundary_mm,
            "conflict_segments": self.conflict_segments,
            # 若强行改界，两段本会变成的区间（仅说明，未落库）
            "proposed_left": {
                "start_mm": self.new_left["start_mm"],
                "end_mm": self.new_left["end_mm"],
            },
            "proposed_right": {
                "start_mm": self.new_right["start_mm"],
                "end_mm": self.new_right["end_mm"],
            },
            # 退回后实际生效（未改动）的段界与车位
            "loop_length_mm": self.loop,
            "segments": _segments_out(self.segment_rows),
            "trains": _trains_out(self.train_rows, self.occupancy),
        }


def _snapshot(conn: sqlite3.Connection) -> tuple[list[dict], int, list[dict]]:
    segments = database.load_segments(conn)
    loop = database.loop_length(segments)
    trains = database.load_trains(conn)
    return segments, loop, trains


def _segments_out(segments: list[dict]) -> list[dict]:
    return [
        {
            "id": s["id"],
            "seq": s["seq"],
            "start_mm": s["start_mm"],
            "end_mm": s["end_mm"],
            "length_mm": s["end_mm"] - s["start_mm"],
        }
        for s in segments
    ]


def _trains_out(
    trains: list[dict], occupancy: dict[str, list[str]]
) -> list[dict]:
    return [
        {
            "id": t["id"],
            "length_mm": t["length_mm"],
            "head_mm": t["head_mm"],
            "occupied_segments": occupancy[t["id"]],
        }
        for t in trains
    ]


def get_state(conn: sqlite3.Connection) -> dict:
    segments, loop, trains = _snapshot(conn)
    occupancy = database.occupancy_map(conn, segments, loop)
    return {
        "loop_length_mm": loop,
        "segments": _segments_out(segments),
        "trains": _trains_out(trains, occupancy),
    }


def _move_unlocked(conn: sqlite3.Connection, train_id: str, distance_mm: int) -> dict:
    segments, loop, trains = _snapshot(conn)
    train = next((t for t in trains if t["id"] == train_id), None)
    if train is None:
        raise TrainNotFound(train_id)
    if distance_mm < 0:
        raise InvalidDistance("前移距离不能为负")
    if distance_mm > loop:
        raise InvalidDistance(f"前移距离 {distance_mm} 超过一圈 {loop} mm")

    occupancy = database.occupancy_map(conn, segments, loop)
    before = occupancy[train_id]
    other_occupancy: dict[str, str] = {}
    for other_id, seg_ids in occupancy.items():
        if other_id == train_id:
            continue
        for seg_id in seg_ids:
            other_occupancy[seg_id] = other_id

    actual_mm, blocking_seg = simulate_move(
        train["head_mm"],
        train["length_mm"],
        distance_mm,
        loop,
        segments,
        other_occupancy,
    )
    head_before = train["head_mm"]
    head_after = normalize(head_before + actual_mm, loop)
    after = occupied_segments(head_after, train["length_mm"], segments, loop)
    released = freed_segments(before, after)

    # 入账时点的段界快照：日后即使改界，这笔流水仍按当时坐标可查。
    blocking_range = (
        segment_ranges([blocking_seg], segments)[0] if blocking_seg else None
    )
    released_ranges = segment_ranges(released, segments)

    with database.immediate_tx(conn):
        conn.execute(
            "UPDATE trains SET head_mm = ? WHERE id = ?",
            (head_after, train_id),
        )
        cur = conn.execute(
            """
            INSERT INTO movement_journal(
                train_id, requested_mm, actual_mm, blocking_segment,
                blocking_start_mm, blocking_end_mm, freed_segments, freed_ranges,
                head_before_mm, head_after_mm
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                train_id,
                distance_mm,
                actual_mm,
                blocking_seg,
                blocking_range["start_mm"] if blocking_range else None,
                blocking_range["end_mm"] if blocking_range else None,
                json.dumps(released, ensure_ascii=False),
                json.dumps(released_ranges, ensure_ascii=False),
                head_before,
                head_after,
            ),
        )
        journal_seq = cur.lastrowid

    return {
        "journal_seq": journal_seq,
        "train_id": train_id,
        "requested_mm": distance_mm,
        "actual_mm": actual_mm,
        "blocking_segment": blocking_seg,
        "blocking_start_mm": (
            blocking_range["start_mm"] if blocking_range else None
        ),
        "blocking_end_mm": blocking_range["end_mm"] if blocking_range else None,
        "freed_segments": released,
        "freed_ranges": released_ranges,
        "head_before_mm": head_before,
        "head_after_mm": head_after,
        "occupied_segments": after,
        "loop_length_mm": loop,
    }


async def move(conn: sqlite3.Connection, train_id: str, distance_mm: int) -> dict:
    """串行化的前移动作（按协程获取锁的先后顺序入账）。"""
    async with _op_lock:
        return await asyncio.to_thread(
            _move_unlocked, conn, train_id, distance_mm
        )


def _change_boundary_unlocked(
    conn: sqlite3.Connection,
    left_segment: str,
    right_segment: str,
    new_boundary_mm: int,
) -> dict:
    """改界预演 -> 冲突退回 -> 事务内落库。整段在 FIFO 锁与写事务内完成，
    因此并发前移看到的是“要么旧段界+旧车位，要么新段界+旧车位”，不会半改。"""
    segments, loop, trains = _snapshot(conn)
    try:
        left, right = ring_neighbor_segments(segments, left_segment, right_segment)
    except ValueError as exc:
        raise InvalidBoundary(str(exc)) from exc

    current_boundary = right["start_mm"]
    try:
        new_segments = move_boundary(
            segments, left_segment, right_segment, new_boundary_mm
        )
    except ValueError as exc:
        raise InvalidBoundary(str(exc)) from exc

    new_left = next(s for s in new_segments if s["id"] == left_segment)
    new_right = next(s for s in new_segments if s["id"] == right_segment)

    # 各车车头一律不动，只在新段界下重算占段；两车同占即整笔退回。
    new_occupancy, conflicts = database.occupancy_with_conflicts(
        trains, new_segments, loop
    )

    result = {
        "left_segment": left_segment,
        "right_segment": right_segment,
        "boundary_before_mm": current_boundary,
        "boundary_after_mm": new_right["start_mm"],
        "left_start_mm": new_left["start_mm"],
        "left_end_mm": new_left["end_mm"],
        "right_start_mm": new_right["start_mm"],
        "right_end_mm": new_right["end_mm"],
        "changed": not conflicts,
        "conflict_segments": conflicts,
        "trains": _trains_out(trains, new_occupancy),
        "loop_length_mm": loop,
    }

    if conflicts:
        raise BoundaryConflict(
            left_segment=left_segment,
            right_segment=right_segment,
            boundary_before_mm=current_boundary,
            requested_boundary_mm=new_boundary_mm,
            conflict_segments=conflicts,
            segment_rows=segments,
            train_rows=trains,
            occupancy=database.occupancy_map(conn, segments, loop),
            loop=loop,
            new_left=new_left,
            new_right=new_right,
        )

    with database.immediate_tx(conn):
        conn.execute(
            "UPDATE segments SET end_mm = ? WHERE id = ?",
            (new_left["end_mm"], left_segment),
        )
        conn.execute(
            "UPDATE segments SET start_mm = ? WHERE id = ?",
            (new_right["start_mm"], right_segment),
        )
        # 事务内复核：写入后仍首尾相接成圈，两车占段仍互斥。
        updated = database.load_segments(conn)
        database.validate_segments(updated)
        database.occupancy_map(conn, updated, loop)

    return result


async def change_boundary(
    conn: sqlite3.Connection,
    left_segment: str,
    right_segment: str,
    new_boundary_mm: int,
) -> dict:
    """串行化的改界动作：与前移共用同一把锁，按取得锁的顺序办理。"""
    async with _op_lock:
        return await asyncio.to_thread(
            _change_boundary_unlocked,
            conn,
            left_segment,
            right_segment,
            new_boundary_mm,
        )


def list_journal(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM movement_journal ORDER BY seq DESC LIMIT ?",
        (limit,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["freed_segments"] = json.loads(item["freed_segments"])
        raw = item.get("freed_ranges")
        item["freed_ranges"] = json.loads(raw) if raw is not None else None
        result.append(item)
    return result
