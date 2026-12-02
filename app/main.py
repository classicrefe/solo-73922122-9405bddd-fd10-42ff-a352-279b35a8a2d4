"""FastAPI 单环线调车应用入口。

启动时打开 SQLite、建表（旧库原地补流水快照列）并在空库写入演示数据。
数据文件默认 /data/shunt.db（Compose 中为命名卷），进程重启后自动续用。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException

from . import db as database
from . import seed, service
from .schemas import (
    JournalEntry,
    MoveOut,
    MoveRequest,
    SegmentChangeOut,
    SegmentChangeRequest,
    StateOut,
)

ALLOW_RESET = os.environ.get("ALLOW_RESET", "false").lower() in {"1", "true", "yes"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    path = os.environ.get("SHUNT_DB", "/data/shunt.db")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = database.connect(path)
    database.init_db(conn)
    seeded = seed.seed_if_empty(conn)
    app.state.db = conn
    app.state.seeded = seeded
    try:
        yield
    finally:
        conn.close()


app = FastAPI(
    title="单环线调车 API",
    version="1.1.0",
    description=(
        "整数毫米的单环线调车。列车只向前走；车身与轨段正长度重叠才算占段，"
        "同一段不得被两辆车占用。遇别车占段时停在该段入口，返回实际走行距离、"
        "阻挡段与腾出的轨段，并记录入账时阻挡段/腾出段的起止坐标。"
        "改界接口把相邻两段的共享分界移到实测坐标；段号与环线起点不变，两段改后"
        "须为正长度。各车位置不动，若改界会让两车同占一段则整笔退回、保留原段界。"
        "前移与改界共用一把 FIFO 锁，各按入账时最新的段界与车位办理；"
        "重启后状态与流水都在。"
    ),
    lifespan=lifespan,
)


def get_conn() -> sqlite3.Connection:
    return app.state.db


@app.get("/health", tags=["运维"])
def health():
    return {"status": "ok", "seeded": app.state.seeded}


@app.get("/state", response_model=StateOut, tags=["调车"], summary="查询环线、段界与各车占段")
def state(conn: sqlite3.Connection = Depends(get_conn)):
    return service.get_state(conn)


@app.post(
    "/trains/{train_id}/move",
    response_model=MoveOut,
    tags=["调车"],
    summary="按车号前移（不超过一圈），与前移/改界并发时按入账顺序处理",
)
async def move_train(
    train_id: str,
    payload: MoveRequest,
    conn: sqlite3.Connection = Depends(get_conn),
):
    if payload.train_id != train_id:
        raise HTTPException(
            status_code=400,
            detail="路径车号与请求体 train_id 不一致",
        )
    try:
        return await service.move(conn, train_id, payload.distance_mm)
    except service.TrainNotFound:
        raise HTTPException(status_code=404, detail=f"列车 {train_id} 不存在")
    except service.InvalidDistance as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except database.ShuntError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post(
    "/segments/change-boundary",
    response_model=SegmentChangeOut,
    tags=["调车"],
    responses={409: {"description": "改界会让两车同占一段，已退回并保留原段界"}},
    summary="把相邻两段的分界改到实测坐标（冲突则退回，保留原段界）",
)
async def change_segment_boundary(
    payload: SegmentChangeRequest,
    conn: sqlite3.Connection = Depends(get_conn),
):
    try:
        return await service.change_boundary(
            conn,
            payload.left_segment,
            payload.right_segment,
            payload.new_boundary_mm,
        )
    except service.InvalidBoundary as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except service.BoundaryConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail())
    except database.ShuntError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get(
    "/journal",
    response_model=list[JournalEntry],
    tags=["调车"],
    summary="前移流水（最新在前），含入账时阻挡段/腾出段坐标；旧流水原字段照旧",
)
def journal(limit: int = 100, conn: sqlite3.Connection = Depends(get_conn)):
    limit = max(1, min(limit, 1000))
    return service.list_journal(conn, limit)


@app.post("/admin/reset", tags=["运维"], summary="清空并重建演示数据（需 ALLOW_RESET=true）")
def admin_reset(conn: sqlite3.Connection = Depends(get_conn)):
    if not ALLOW_RESET:
        raise HTTPException(status_code=403, detail="重置接口未启用（ALLOW_RESET）")
    with database.immediate_tx(conn):
        database.reset(conn)
    seed.seed_if_empty(conn)
    return {"status": "reset", "state": service.get_state(conn)}
