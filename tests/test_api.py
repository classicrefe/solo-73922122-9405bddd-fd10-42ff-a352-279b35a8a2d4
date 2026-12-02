"""API 集成测试：占段、阻挡、绕起点、并发入账顺序、重启续用、改界。"""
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


def _segments(client: TestClient) -> dict[str, tuple[int, int]]:
    state = client.get("/state").json()
    return {s["id"]: (s["start_mm"], s["end_mm"]) for s in state["segments"]}


def _change(client: TestClient, left: str, right: str, new_boundary: int):
    return client.post(
        "/segments/change-boundary",
        json={
            "left_segment": left,
            "right_segment": right,
            "new_boundary_mm": new_boundary,
        },
    )


# ---------- 敬版基线用例（前移语义保持不变） ----------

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


# ---------- 改界 ----------

def test_change_boundary_happy_path_keeps_ids_and_heads(app_module):
    _, client = app_module
    _reset(client)
    before_heads = {
        t["id"]: t["head_mm"] for t in client.get("/state").json()["trains"]
    }
    r = _change(client, "S2", "S3", 2350)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True
    assert body["boundary_before_mm"] == 2000
    assert body["boundary_after_mm"] == 2350
    assert (body["left_start_mm"], body["left_end_mm"]) == (1000, 2350)
    assert (body["right_start_mm"], body["right_end_mm"]) == (2350, 3000)
    state = client.get("/state").json()
    # 段号与 seq 不变，环线长度/起点不变
    assert [s["id"] for s in state["segments"]] == ["S1", "S2", "S3", "S4", "S5"]
    assert state["segments"][0]["start_mm"] == 0
    assert state["loop_length_mm"] == 5000
    assert _segments(client)["S2"] == (1000, 2350)
    assert _segments(client)["S3"] == (2350, 3000)
    # 各车位置不动，占段按新段界重算（T1 600 车身 (-600,600] 仍只压 S5/S1）
    for train in state["trains"]:
        assert train["head_mm"] == before_heads[train["id"]]
    # 没有新流水（改界不入前移流水）
    assert client.get("/journal").json() == []


def test_change_boundary_left_can_grow_and_right_shrink(app_module):
    _, client = app_module
    _reset(client)
    # 新分界落在 S3 区间：S2 变长到 2500，S3 缩到 [2500,3000)
    r = _change(client, "S2", "S3", 2500)
    assert r.status_code == 200, r.text
    assert r.json()["left_end_mm"] == 2500
    assert _segments(client)["S3"] == (2500, 3000)
    # T2 头部 2600 仍在 S3 内；车身 (1400,2600] 压 S2/S3，与 T1 仍互斥
    t2 = next(t for t in client.get("/state").json()["trains"] if t["id"] == "T2")
    assert t2["occupied_segments"] == ["S2", "S3"]
    t1 = next(t for t in client.get("/state").json()["trains"] if t["id"] == "T1")
    assert set(t1["occupied_segments"]).isdisjoint(t2["occupied_segments"])


def test_change_boundary_conflict_reverts_and_keeps_original(app_module):
    _, client = app_module
    _reset(client)
    # T1 占 S5/S1，T2 占 S2/S3。把 S1/S2 分界移到 500：S2 变成 [500,2000)，
    # T1 车身 (-600,600] 与 T2 车身 (1400,2600] 同时正长度压住 S2 -> 冲突。
    r = _change(client, "S1", "S2", 500)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "boundary_conflict"
    assert detail["conflict_segments"] == ["S2"]
    assert detail["boundary_before_mm"] == 1000
    assert detail["requested_boundary_mm"] == 500
    # 退回后段界与车位原样，且两车占段仍互斥
    assert _segments(client)["S1"] == (0, 1000)
    assert _segments(client)["S2"] == (1000, 2000)
    assert detail["segments"][0]["end_mm"] == 1000
    state = client.get("/state").json()
    t1 = next(t for t in state["trains"] if t["id"] == "T1")
    t2 = next(t for t in state["trains"] if t["id"] == "T2")
    assert t1["head_mm"] == 600 and t2["head_mm"] == 2600
    assert set(t1["occupied_segments"]).isdisjoint(t2["occupied_segments"])
    # 冲突不改库：紧接一次合法改界仍按原段界计算
    ok = _change(client, "S2", "S3", 2350)
    assert ok.status_code == 200
    assert ok.json()["boundary_before_mm"] == 2000


def test_change_boundary_validation_errors(app_module):
    _, client = app_module
    _reset(client)
    # 段号不存在
    r = _change(client, "S1", "S9", 1500)
    assert r.status_code == 422
    # 不相邻（S1 与 S3 之间隔着 S2）
    assert _change(client, "S1", "S3", 1500).status_code == 422
    # 参数顺序反了：右段必须是左段的直接后继
    assert _change(client, "S2", "S1", 500).status_code == 422
    # 跨环线起点相邻对：起点固定，不可改界
    assert _change(client, "S5", "S1", 4800).status_code == 422
    # 新分界越界（等于左段起点 / 右段终点 / 在两段区间外）
    assert _change(client, "S1", "S2", 0).status_code == 422
    assert _change(client, "S1", "S2", 2000).status_code == 422
    assert _change(client, "S1", "S2", 5000).status_code == 422
    # 负坐标被 pydantic 拦下
    assert client.post(
        "/segments/change-boundary",
        json={"left_segment": "S1", "right_segment": "S2", "new_boundary_mm": -1},
    ).status_code == 422
    # 全部失败请求都没改库
    assert _segments(client) == {
        "S1": (0, 1000), "S2": (1000, 2000), "S3": (2000, 3000),
        "S4": (3000, 4000), "S5": (4000, 5000),
    }


def test_change_boundary_idempotent_same_coordinate(app_module):
    _, client = app_module
    _reset(client)
    r = _change(client, "S2", "S3", 2000)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["boundary_before_mm"] == 2000
    assert body["boundary_after_mm"] == 2000
    assert _segments(client)["S2"] == (1000, 2000)


def test_change_boundary_persists_across_restart(tmp_path):
    db_file = tmp_path / "boundary.db"
    module = _build_app(db_file)
    with TestClient(module.app) as client:
        client.post("/admin/reset")
        assert _change(client, "S2", "S3", 2350).status_code == 200
        # 改界后前移按新段界计算
        r = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000})
        assert r.json()["blocking_segment"] == "S2"
        assert r.json()["blocking_start_mm"] == 1000
        assert r.json()["blocking_end_mm"] == 2350

    module2 = _build_app(db_file)
    with TestClient(module2.app) as client2:
        assert client2.get("/health").json()["seeded"] is False
        state = client2.get("/state").json()
        assert state["segments"][1]["end_mm"] == 2350
        assert state["segments"][2]["start_mm"] == 2350
        journal = client2.get("/journal").json()
        # 重启后仍能看到该笔阻挡段的当时坐标
        assert journal[0]["blocking_segment"] == "S2"
        assert journal[0]["blocking_start_mm"] == 1000
        assert journal[0]["blocking_end_mm"] == 2350


# ---------- 前移与改界交错、按入账时最新段界办理 ----------

def test_interleaved_move_then_boundary_uses_latest_state(app_module):
    _, client = app_module
    _reset(client)
    # T1 先移到 1000（挡在 S2 入口，占 S5/S1）；此时 S2 仍由 T2 占
    client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000})
    # 再把 S1/S2 分界移到 1200：T1 车头 1000 仍全在 S1 内，T2 车身 (1400,2600]
    # 压 S2[1200,2000) 600 mm；两车仍互斥 -> 允许
    r = _change(client, "S1", "S2", 1200)
    assert r.status_code == 200, r.text
    assert _segments(client)["S2"] == (1200, 2000)
    # T1 现在再前移：S2 入口变成 1200，只能从 1000 走 200 停下
    moved = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000})
    assert moved.json()["actual_mm"] == 200
    assert moved.json()["blocking_segment"] == "S2"
    assert moved.json()["blocking_start_mm"] == 1200
    assert moved.json()["blocking_end_mm"] == 2000


def test_interleaved_boundary_then_move_uses_latest_state(app_module):
    _, client = app_module
    _reset(client)
    # 先把 S2/S3 分界放到 2600：T2 车头 2600 恰在新分界，车身 (1400,2600]
    # 只正长度压 S2，S3 零重叠；T1 仍只压 S5/S1 -> 允许
    r = _change(client, "S2", "S3", 2600)
    assert r.status_code == 200, r.text
    assert r.json()["boundary_after_mm"] == 2600
    # T2 再前移 500：S3 起点已是 2600，无阻挡，可走到 3100（车身 (1900,3100]）
    r2 = client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 500})
    assert r2.json()["actual_mm"] == 500
    assert r2.json()["blocking_segment"] is None
    assert r2.json()["freed_segments"] == []  # 车身仍压 S2/S3
    assert r2.json()["occupied_segments"] == ["S2", "S3", "S4"]  # 车头 3100 已进 S4


def test_concurrent_move_and_boundary_both_serialized(app_module):
    main_module, client = app_module
    _reset(client)

    async def fire():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main_module.app),
            base_url="http://shunt",
        ) as ac:
            move_req = ac.post(
                "/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000}
            )
            change_req = ac.post(
                "/segments/change-boundary",
                json={
                    "left_segment": "S1",
                    "right_segment": "S2",
                    "new_boundary_mm": 1200,
                },
            )
            move_res, change_res = await asyncio.gather(move_req, change_req)
            return move_res, change_res

    move_res, change_res = asyncio.run(fire())
    assert move_res.status_code == 200, move_res.text
    assert change_res.status_code == 200, change_res.text
    # 两笔都基于最新段界/车位：无论谁先入账，结果都自洽且互斥
    state = client.get("/state").json()
    assert state["segments"][0]["end_mm"] == 1200
    assert state["segments"][1]["start_mm"] == 1200
    t1 = next(t for t in state["trains"] if t["id"] == "T1")
    t2 = next(t for t in state["trains"] if t["id"] == "T2")
    assert set(t1["occupied_segments"]).isdisjoint(t2["occupied_segments"])
    # T1 的流水用当时段界快照；阻挡段是 S2，其起止坐标即入账时 S2 的区间
    journal = client.get("/journal").json()
    assert len(journal) == 1
    entry = journal[0]
    assert entry["blocking_segment"] == "S2"
    # 若改界先入账，阻挡入口是 1200；若前移先入账，入口是 1000
    assert (entry["blocking_start_mm"], entry["blocking_end_mm"]) in {
        (1000, 2000), (1200, 2000)
    }


def test_conflict_after_move_keeps_journal_and_state(app_module):
    _, client = app_module
    _reset(client)
    # 前移一笔产生流水，再尝试冲突改界：流水与车头都不受影响
    moved = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000})
    assert moved.json()["journal_seq"] == 1
    r = _change(client, "S1", "S2", 500)
    assert r.status_code == 409
    assert _segments(client)["S1"] == (0, 1000)
    journal = client.get("/journal").json()
    assert len(journal) == 1
    assert journal[0]["blocking_start_mm"] == 1000
    assert journal[0]["blocking_end_mm"] == 2000


# ---------- 流水快照与旧库兼容 ----------

def test_journal_records_blocking_and_freed_ranges_at_entry(app_module):
    _, client = app_module
    _reset(client)
    client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000})
    client.post("/trains/T2/move", json={"train_id": "T2", "distance_mm": 600})
    # 改界会改变 S2 的坐标，但旧流水保留入账时的坐标
    assert _change(client, "S1", "S2", 1500).status_code == 200
    journal = client.get("/journal").json()
    assert [j["seq"] for j in journal] == [2, 1]
    t2_entry = journal[0]
    assert t2_entry["freed_segments"] == ["S2"]
    assert t2_entry["freed_ranges"] == [{"start_mm": 1000, "end_mm": 2000}]
    assert t2_entry["blocking_segment"] is None
    assert t2_entry["blocking_start_mm"] is None
    t1_entry = journal[1]
    assert t1_entry["blocking_segment"] == "S2"
    assert t1_entry["blocking_start_mm"] == 1000
    assert t1_entry["blocking_end_mm"] == 2000
    assert t1_entry["freed_segments"] == []
    assert t1_entry["freed_ranges"] == []


def test_legacy_database_journal_still_readable(tmp_path):
    """旧版库（无快照列）启动时应原地补列，旧流水原字段照旧、新字段为 null。"""
    import sqlite3

    from app import db as database

    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE segments (
            id TEXT PRIMARY KEY, seq INTEGER NOT NULL UNIQUE,
            start_mm INTEGER NOT NULL, end_mm INTEGER NOT NULL,
            CHECK (end_mm > start_mm AND start_mm >= 0)
        );
        CREATE TABLE trains (
            id TEXT PRIMARY KEY, length_mm INTEGER NOT NULL, head_mm INTEGER NOT NULL,
            CHECK (length_mm > 0 AND head_mm >= 0)
        );
        CREATE TABLE movement_journal (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            train_id TEXT NOT NULL REFERENCES trains(id),
            requested_mm INTEGER NOT NULL,
            actual_mm INTEGER NOT NULL,
            blocking_segment TEXT,
            freed_segments TEXT NOT NULL,
            head_before_mm INTEGER NOT NULL,
            head_after_mm INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO segments VALUES ('S1', 1, 0, 1000);
        INSERT INTO segments VALUES ('S2', 2, 1000, 2000);
        INSERT INTO segments VALUES ('S3', 3, 2000, 3000);
        INSERT INTO segments VALUES ('S4', 4, 3000, 4000);
        INSERT INTO segments VALUES ('S5', 5, 4000, 5000);
        INSERT INTO trains VALUES ('T1', 1200, 1000);
        INSERT INTO trains VALUES ('T2', 1200, 2600);
        INSERT INTO movement_journal(
            train_id, requested_mm, actual_mm, blocking_segment,
            freed_segments, head_before_mm, head_after_mm
        ) VALUES
            ('T1', 3000, 400, 'S2', '[]', 600, 1000),
            ('T2', 2800, 1400, 'S5', '["S2"]', 2600, 4000);
        """
    )
    conn.commit()
    conn.close()

    module = _build_app(db_file)
    with TestClient(module.app) as client:
        assert client.get("/health").json()["seeded"] is False
        journal = client.get("/journal").json()
        assert [j["seq"] for j in journal] == [2, 1]
        old = journal[1]
        # 旧字段原样
        assert old["train_id"] == "T1"
        assert old["requested_mm"] == 3000
        assert old["actual_mm"] == 400
        assert old["blocking_segment"] == "S2"
        assert old["freed_segments"] == []
        assert (old["head_before_mm"], old["head_after_mm"]) == (600, 1000)
        # 新快照列为 null，而不是报错或篡改旧值
        assert old["blocking_start_mm"] is None
        assert old["blocking_end_mm"] is None
        assert old["freed_ranges"] is None
        # 旧库仍可继续前移，新流水带快照
        r = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 100})
        assert r.status_code == 200
        # 车头 1000 已顶在 S2 入口：一步都走不了，阻挡段快照即当前 S2 区间
        assert r.json()["actual_mm"] == 0
        assert r.json()["blocking_start_mm"] == 1000
        assert r.json()["blocking_end_mm"] == 2000
        columns = {
            row[1]
            for row in sqlite3.connect(db_file).execute(
                "PRAGMA table_info(movement_journal)"
            )
        }
        assert {"blocking_start_mm", "blocking_end_mm", "freed_ranges"} <= columns


def test_legacy_database_can_change_boundary(tmp_path):
    import sqlite3

    db_file = tmp_path / "legacy_boundary.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE segments (
            id TEXT PRIMARY KEY, seq INTEGER NOT NULL UNIQUE,
            start_mm INTEGER NOT NULL, end_mm INTEGER NOT NULL,
            CHECK (end_mm > start_mm AND start_mm >= 0)
        );
        CREATE TABLE trains (
            id TEXT PRIMARY KEY, length_mm INTEGER NOT NULL, head_mm INTEGER NOT NULL,
            CHECK (length_mm > 0 AND head_mm >= 0)
        );
        CREATE TABLE movement_journal (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            train_id TEXT NOT NULL REFERENCES trains(id),
            requested_mm INTEGER NOT NULL,
            actual_mm INTEGER NOT NULL,
            blocking_segment TEXT,
            freed_segments TEXT NOT NULL,
            head_before_mm INTEGER NOT NULL,
            head_after_mm INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO segments VALUES ('S1', 1, 0, 1000);
        INSERT INTO segments VALUES ('S2', 2, 1000, 2000);
        INSERT INTO segments VALUES ('S3', 3, 2000, 3000);
        INSERT INTO segments VALUES ('S4', 4, 3000, 4000);
        INSERT INTO segments VALUES ('S5', 5, 4000, 5000);
        INSERT INTO trains VALUES ('T1', 1200, 600);
        INSERT INTO trains VALUES ('T2', 1200, 2600);
        INSERT INTO movement_journal(
            train_id, requested_mm, actual_mm, blocking_segment,
            freed_segments, head_before_mm, head_after_mm
        ) VALUES ('T1', 3000, 400, 'S2', '[]', 600, 1000);
        """
    )
    conn.commit()
    conn.close()

    module = _build_app(db_file)
    with TestClient(module.app) as client:
        r = _change(client, "S2", "S3", 2350)
        assert r.status_code == 200, r.text
        assert _segments(client)["S2"] == (1000, 2350)
        # 旧流水仍可查、新段界已生效
        journal = client.get("/journal").json()
        assert journal[0]["actual_mm"] == 400
        assert journal[0]["blocking_start_mm"] is None
        moved = client.post("/trains/T1/move", json={"train_id": "T1", "distance_mm": 3000})
        assert moved.json()["actual_mm"] == 400   # 600 -> 1000 仍被 S2 入口挡
