"""调车业务服务。

并发前移由模块级 asyncio.Lock 串行化：FastAPI 的 asyncio 锁按协程获取
顺序（FIFO）放行，因此“入账顺序”即请求获得锁的顺序；每个请求在独立的
BEGIN IMMEDIATE 事务里读取最新占段、计算走行并提交，后办者看到的是
前一笔提交后的状态。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

from . import db as database
from .geometry import freed_segments, normalize, occupied_segments, simulate_move

_move_lock = asyncio.Lock()


class TrainNotFound(Exception):
    pass


class InvalidDistance(Exception):
    pass


def _snapshot(conn: sqlite3.Connection) -> tuple[list[dict], int, list[dict]]:
    segments = database.load_segments(conn)
    loop = database.loop_length(segments)
    trains = database.load_trains(conn)
    return segments, loop, trains


def get_state(conn: sqlite3.Connection) -> dict:
    segments, loop, trains = _snapshot(conn)
    occupancy = database.occupancy_map(conn, segments, loop)
    return {
        "loop_length_mm": loop,
        "segments": [
            {
                "id": s["id"],
                "seq": s["seq"],
                "start_mm": s["start_mm"],
                "end_mm": s["end_mm"],
                "length_mm": s["end_mm"] - s["start_mm"],
            }
            for s in segments
        ],
        "trains": [
            {
                "id": t["id"],
                "length_mm": t["length_mm"],
                "head_mm": t["head_mm"],
                "occupied_segments": occupancy[t["id"]],
            }
            for t in trains
        ],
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

    with database.immediate_tx(conn):
        conn.execute(
            "UPDATE trains SET head_mm = ? WHERE id = ?",
            (head_after, train_id),
        )
        cur = conn.execute(
            """
            INSERT INTO movement_journal(
                train_id, requested_mm, actual_mm, blocking_segment,
                freed_segments, head_before_mm, head_after_mm
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                train_id,
                distance_mm,
                actual_mm,
                blocking_seg,
                json.dumps(released, ensure_ascii=False),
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
        "freed_segments": released,
        "head_before_mm": head_before,
        "head_after_mm": head_after,
        "occupied_segments": after,
        "loop_length_mm": loop,
    }


async def move(conn: sqlite3.Connection, train_id: str, distance_mm: int) -> dict:
    """串行化的前移动作（按协程获取锁的先后顺序入账）。"""
    async with _move_lock:
        return await asyncio.to_thread(
            _move_unlocked, conn, train_id, distance_mm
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
        result.append(item)
    return result
