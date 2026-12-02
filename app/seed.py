"""演示用初始数据：5 个轨段拼成 5000 mm 单环线，2 列车。

顺时针坐标（毫米）：
    S1 [   0, 1000)   S2 [1000, 2000)   S3 [2000, 3000)
    S4 [3000, 4000)   S5 [4000, 5000)

T1 车长 1200，车头 600  -> 车尾在 -600，车尾跨 S5/S1（压在进站段上的场景）
T2 车长 1200，车头 2600 -> 车身 (1400, 2600]，占 S2/S3
两车初始占段互不重叠；S4 全空，T2 可经 S4、S5 绕过起点。
"""
from __future__ import annotations

from .db import immediate_tx, load_segments, occupancy_map, validate_segments

SEED_SEGMENTS = [
    ("S1", 1, 0, 1000),
    ("S2", 2, 1000, 2000),
    ("S3", 3, 2000, 3000),
    ("S4", 4, 3000, 4000),
    ("S5", 5, 4000, 5000),
]

SEED_TRAINS = [
    ("T1", 1200, 600),
    ("T2", 1200, 2600),
]


def seed_if_empty(conn: sqlite3.Connection) -> bool:
    """库为空时写入演示数据；已有数据则跳过。返回是否执行了写入。"""
    has_segments = conn.execute("SELECT 1 FROM segments LIMIT 1").fetchone()
    if has_segments:
        return False
    with immediate_tx(conn):
        conn.executemany(
            "INSERT INTO segments(id, seq, start_mm, end_mm) VALUES (?, ?, ?, ?)",
            SEED_SEGMENTS,
        )
        conn.executemany(
            "INSERT INTO trains(id, length_mm, head_mm) VALUES (?, ?, ?)",
            SEED_TRAINS,
        )
    segments = load_segments(conn)
    validate_segments(segments)
    loop = max(s["end_mm"] for s in segments)
    occupancy_map(conn, segments, loop)  # 写入后立即校验无占段冲突
    return True
