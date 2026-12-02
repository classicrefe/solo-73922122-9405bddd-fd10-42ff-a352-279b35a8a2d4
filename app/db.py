"""SQLite 持久化层：轨段顺序/长度、列车车长/车头位置、前移流水。

所有连接均启用外键、WAL 与 10 秒忙等待；写事务统一使用 BEGIN IMMEDIATE，
配合应用层 asyncio.Lock，保证并发前移与改界严格按入账顺序串行提交，
且进程重启后状态可直接续用。

流水表在旧版字段之外新增三项“入账时点快照”：
    blocking_start_mm / blocking_end_mm  阻挡段在该笔前移入账时的起止坐标
    freed_ranges                         腾出段在该笔前移入账时的起止坐标
旧库启动时用 ALTER TABLE 补齐（新列可空），原有列与旧行数据一概不动。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS segments (
    id        TEXT PRIMARY KEY,
    seq       INTEGER NOT NULL UNIQUE,
    start_mm  INTEGER NOT NULL,
    end_mm    INTEGER NOT NULL,
    CHECK (end_mm > start_mm AND start_mm >= 0)
);

CREATE TABLE IF NOT EXISTS trains (
    id        TEXT PRIMARY KEY,
    length_mm INTEGER NOT NULL,
    head_mm   INTEGER NOT NULL,
    CHECK (length_mm > 0 AND head_mm >= 0)
);

CREATE TABLE IF NOT EXISTS movement_journal (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    train_id         TEXT NOT NULL REFERENCES trains(id),
    requested_mm     INTEGER NOT NULL,
    actual_mm        INTEGER NOT NULL,
    blocking_segment TEXT,
    freed_segments   TEXT NOT NULL,
    head_before_mm   INTEGER NOT NULL,
    head_after_mm    INTEGER NOT NULL,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    blocking_start_mm INTEGER,
    blocking_end_mm   INTEGER,
    freed_ranges      TEXT
);
"""

# 旧库缺失的列；全部可空，旧流水补列后原字段照旧、新字段为 NULL。
JOURNAL_MIGRATION_COLUMNS = (
    ("blocking_start_mm", "INTEGER"),
    ("blocking_end_mm", "INTEGER"),
    ("freed_ranges", "TEXT"),
)


class ShuntError(Exception):
    """领域/数据错误，由 API 层映射成 HTTP 4xx。"""


def db_path() -> str:
    return os.environ.get("SHUNT_DB", "/data/shunt.db")


def connect(database: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(
        database or db_path(),
        timeout=10.0,
        isolation_level=None,  # 事务由代码显式控制
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


@contextmanager
def immediate_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """立即加写锁的事务上下文；异常即回滚（改界冲突退回原段界依赖此语义）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def migrate_journal(conn: sqlite3.Connection) -> None:
    """给旧库的 movement_journal 补新列；已存在则跳过。"""
    existing = _table_columns(conn, "movement_journal")
    for name, ddl in JOURNAL_MIGRATION_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE movement_journal ADD COLUMN {name} {ddl}")


def init_db(conn: sqlite3.Connection) -> None:
    """建表（旧库原地升级）并做静态一致性校验。"""
    conn.executescript(SCHEMA)
    migrate_journal(conn)
    segments = load_segments(conn)
    if segments:
        validate_segments(segments)
        loop = loop_length(segments)
        for row in conn.execute("SELECT * FROM trains"):
            if row["length_mm"] > loop:
                raise ShuntError(
                    f"列车 {row['id']} 车长 {row['length_mm']} 超过环线长度 {loop}"
                )
            if row["head_mm"] >= loop:
                raise ShuntError(
                    f"列车 {row['id']} 车头位置 {row['head_mm']} 超出环线长度 {loop}"
                )


def validate_segments(segments: list[sqlite3.Row | dict]) -> None:
    """校验轨段按顺时针首尾相接、恰好拼成一圈。"""
    if not segments:
        raise ShuntError("环线至少需要一个轨段")
    ordered = sorted(segments, key=lambda s: s["seq"])
    first = ordered[0]
    if first["start_mm"] != 0:
        raise ShuntError("第一个轨段必须从坐标 0 开始")
    cursor = 0
    for seg in ordered:
        if seg["start_mm"] != cursor:
            raise ShuntError(
                f"轨段 {seg['id']} 起点 {seg['start_mm']} 与上一段终点 {cursor} 不衔接"
            )
        cursor = seg["end_mm"]
    if cursor <= 0:
        raise ShuntError("环线总长度必须为正")


def load_segments(conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute("SELECT * FROM segments ORDER BY seq")
    ]


def loop_length(segments: list[dict]) -> int:
    return max(seg["end_mm"] for seg in segments)


def load_trains(conn: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM trains ORDER BY id")]


def occupancy_map(conn: sqlite3.Connection, segments: list[dict], loop: int) -> dict[str, list[str]]:
    """计算 {列车 id: 占用轨段 id 列表}，并校验同一段不被两辆车同时占用。"""
    from .geometry import occupied_segments

    trains = load_trains(conn)
    result: dict[str, list[str]] = {}
    owners: dict[str, str] = {}
    for train in trains:
        occ = occupied_segments(
            train["head_mm"], train["length_mm"], segments, loop
        )
        for seg_id in occ:
            if seg_id in owners:
                raise ShuntError(
                    f"轨段 {seg_id} 同时被列车 {owners[seg_id]} 与 {train['id']} 占用"
                )
            owners[seg_id] = train["id"]
        result[train["id"]] = occ
    return result


def occupancy_with_conflicts(
    trains: list[dict], segments: list[dict], loop: int
) -> tuple[dict[str, list[str]], list[str]]:
    """按给定车位置与段界重算占段；返回 (占段图, 冲突段号列表)，不抛异常。

    用于改界预演：冲突段号即“改界后会被两车同时正长度占用”的轨段。
    """
    from .geometry import occupied_segments

    result: dict[str, list[str]] = {}
    owners: dict[str, str] = {}
    conflicts: list[str] = []
    for train in trains:
        occ = occupied_segments(
            train["head_mm"], train["length_mm"], segments, loop
        )
        result[train["id"]] = occ
        for seg_id in occ:
            if seg_id in owners and seg_id not in conflicts:
                conflicts.append(seg_id)
            owners.setdefault(seg_id, train["id"])
    return result, conflicts


def reset(conn: sqlite3.Connection) -> None:
    """清空全部业务数据（仅在 ALLOW_RESET 开启时可经 HTTP 调用）。"""
    conn.execute("DELETE FROM movement_journal")
    conn.execute("DELETE FROM trains")
    conn.execute("DELETE FROM segments")
    # 同步清掉 AUTOINCREMENT 计数，让重置后的演示流水从 1 开始
    conn.execute("DELETE FROM sqlite_sequence WHERE name='movement_journal'")
