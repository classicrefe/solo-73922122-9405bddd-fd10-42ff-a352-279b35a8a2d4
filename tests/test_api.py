"""API 集成测试：占段、阻挡、绕起点、并发入账顺序、重启续用。"""
from __future__ import annotations

import asyncio
import os

import httpx
import pytest
from fastapi.testclient import TestClient

def _build_app(db_file: str, allow_reset: str = "true"):
    """每个测试用独立 DB 文件构建全新应用，杜绝模块级状态串扰。"""
    os.environ["SHUNT_DB"] = str(db_file)
    os.environ["ALLOW_RESET"] = allow_reset

    import importlib

    from app import db as database
    from app import seed
    from app import service

    importlib.reload(service)   # service 持有模块级 asyncio.Lock，每测一把新锁
    importlib.reload(database)
    importlib.reload(seed)

    from app import main as main_module

    importlib.reload(main_module)
    return main_module


@pytest.fixture()
def app_module(tmp_path):
    module = _build_app(tmp_path / "test.db")
    with TestClient(module.app) as client:
        yield module, client


def _reset(client: TestClient) -> None:
    r = client.post("/admin/reset")
    assert r.status_code == 200, r.text


def test_seed_state_and_tail_spans_segments(app_module):
    _, client = app_module
    _reset(client)
    state = client.get("/state").json()
    assert state["loop_length_mm"] == 5000
    assert [s["id"] for s in state["segments"]] == ["S1", "S2", "S3", "S4", "S5"]
    t1 = next(t for t in state["trains"] if t["id"] == "T1")
    # 车尾跨段：T1 同时压 S5（进站段）和 S1
    assert t1["occupied_segments"] == ["S5", "S1"]
    t2 = next(t for t in state["trains"] if t["id"] == "T2")
    # T2 车身 (1400, 2600]：占 S2/S3
    assert t2["occupied_segments"] == ["S2", "S3"]


def test_move_blocked_at_other_train_segment_entry(app_module):
    _, client = app_module
    _reset(client)
    r = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["actual_mm"] == 400            # 600 -> 1000（S2 入口）
    assert body["blocking_segment"] == "S2"
    assert body["head_after_mm"] == 1000
    # 车头 1000 时车尾 -200：S5 仍有 200 mm 重叠，没有腾出任何段
    assert body["freed_segments"] == []
    assert body["occupied_segments"] == ["S5", "S1"]

    state = client.get("/state").json()
    t1 = next(t for t in state["trains"] if t["id"] == "T1")
    assert t1["head_mm"] == 1000
    # 阻挡段仍由 T2 占着，同一段绝不同时被两车占用
    t2 = next(t for t in state["trains"] if t["id"] == "T2")
    assert "S2" in t2["occupied_segments"]
    assert set(t1["occupied_segments"]).isdisjoint(t2["occupied_segments"])


def test_freed_segment_when_tail_clears_it(app_module):
    _, client = app_module
    _reset(client)
    # T2 先前移 600（头 2600->3200，前方 S4 空），车尾 2000 正好离开 S2，腾出 S2
    r = client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 600})
    assert r.json()["actual_mm"] == 600
    assert r.json()["blocking_segment"] is None
    assert r.json()["freed_segments"] == ["S2"]
    # S2 空出后 T1 继续走：车头到 1200 时车尾恰好 0，S5 失去正长度重叠而腾出；
    # 车头进入 S2，但 S3 仍被 T2 占（入口 2000），在 2000 处被挡，共走 1400
    r = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 2000})
    assert r.json()["actual_mm"] == 1400
    assert r.json()["blocking_segment"] == "S3"
    assert r.json()["freed_segments"] == ["S5"]
    assert r.json()["occupied_segments"] == ["S1", "S2"]


def test_move_crossing_origin_and_full_request(app_module):
    _, client = app_module
    _reset(client)
    # T2 头 2600 前移 2800 -> 途中 S5 入口 4000 由 T1 占，距离 1400，被挡停在 4000
    r = client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 2800})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["actual_mm"] == 1400
    assert body["blocking_segment"] == "S5"
    assert body["head_after_mm"] == 4000
    assert body["freed_segments"] == ["S2"]

    # T1 走到 1200（在 S3 入口 2000 前被 T2 挡住），车尾恰好 0 而腾出 S5
    client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 2000})
    # 现在 S5 空出，T2 从 4000 走 900 -> 头 4900，跨过起点前无阻挡，请求全走
    r = client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 900})
    assert r.json()["actual_mm"] == 900
    assert r.json()["blocking_segment"] is None
    assert r.json()["head_after_mm"] == 4900
    # 车长 1200：车身 (3700, 4900]，占 S4/S5
    assert r.json()["occupied_segments"] == ["S4", "S5"]
    assert r.json()["freed_segments"] == ["S3"]
    # 再走 100 越过起点坐标 5000（头归一化为 0），S1 由 T1 占，正好挡在入口
    r = client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 500})
    assert r.json()["actual_mm"] == 100
    assert r.json()["blocking_segment"] == "S1"
    assert r.json()["head_after_mm"] == 0


def test_head_inside_other_train_segment_blocks_completely(app_module):
    _, client = app_module
    _reset(client)
    # 把 T2 经 S4/S5 挪到车头正好在起点 0（车身 (-1200,0]，占 S4/S5/S1）
    client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 2800})  # 挡在 4000
    client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 2000})  # T1 到 1200，腾 S5
    client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 900})   # T2 到 4900
    client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 500})   # 挡在起点 0
    # 此时 T1 停在 2000（占 S1/S2），T2 在 0（占 S4/S5）；
    # T1 前方 S4 入口 3000 由 T2 占，走 1000 停在入口
    blocked = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 5000})
    assert blocked.json()["actual_mm"] == 1000
    assert blocked.json()["blocking_segment"] == "S4"
    assert blocked.json()["head_after_mm"] == 3000
    # 已停在入口，再次请求一步都走不了
    again = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 100})
    assert again.json()["actual_mm"] == 0
    assert again.json()["blocking_segment"] == "S4"


def test_validation_errors(app_module):
    _, client = app_module
    _reset(client)
    assert client.post(
        "/trains/NOPE/move", json={"train_id": "NOPE", "distance_mm": 10}
    ).status_code == 404
    r = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 5001})
    assert r.status_code == 422
    r = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": -1})
    assert r.status_code == 422  # pydantic ge=0
    r = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 10})
    assert r.status_code == 200
    mismatch = client.post("/trains/T1/move", json={"train_id": "T2", "distance_mm": 10})
    assert mismatch.status_code == 400


def test_concurrent_moves_serialized_in_enqueue_order(app_module):
    main_module, client = app_module
    _reset(client)

    async def fire():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main_module.app),
            base_url="http://shunt",
        ) as ac:
            results = await asyncio.gather(
                ac.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000}),
                ac.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 3000}),
            )
            return [r.json() for r in results]

    t1_result, t2_result = asyncio.run(fire())

    # T1 先入账：挡在 S2 入口，走 400，暂无段腾出
    assert t1_result["journal_seq"] == 1
    assert t1_result["actual_mm"] == 400
    assert t1_result["blocking_segment"] == "S2"
    assert t1_result["freed_segments"] == []
    # T2 后入账：基于 T1 更新后的占段计算；T2 头 2600，S5（T1 占）入口 4000
    # 距离 1400，停在 4000；腾 S2
    assert t2_result["journal_seq"] == 2
    assert t2_result["actual_mm"] == 1400
    assert t2_result["blocking_segment"] == "S5"
    assert t2_result["head_after_mm"] == 4000
    assert t2_result["freed_segments"] == ["S2"]

    journal = client.get("/journal").json()
    assert [j["seq"] for j in journal] == [2, 1]  # 最新在前
    state = client.get("/state").json()
    t1 = next(t for t in state["trains"] if t["id"] == "T1")
    t2 = next(t for t in state["trains"] if t["id"] == "T2")
    assert set(t1["occupied_segments"]).isdisjoint(t2["occupied_segments"])


def test_state_survives_restart(tmp_path):
    db_file = tmp_path / "restart.db"
    module = _build_app(db_file)

    with TestClient(module.app) as client:
        client.post("/admin/reset")
        client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 200})  # 头 800

    # 模拟重启：同一个 SQLite 文件构建全新应用
    module2 = _build_app(db_file)
    with TestClient(module2.app) as client2:
        assert client2.get("/health").json()["seeded"] is False  # 非空库不重新播种
        state = client2.get("/state").json()
        t1 = next(t for t in state["trains"] if t["id"] == "T1")
        assert t1["head_mm"] == 800
        # 流水仍在，可接着调车
        journal = client2.get("/journal").json()
        assert len(journal) == 1
        r = client2.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000})
        assert r.json()["actual_mm"] == 200  # 800 -> 1000 仍被 S2 挡住
        assert r.json()["blocking_segment"] == "S2"
