# 单环线调车 API

FastAPI + SQLite 的单环线模型列车调车服务。所有距离均为**整数毫米**，全程整数运算，
列车只沿顺时针方向前移。除前移外，调车员可把相邻两段的分界改到实测坐标。

## 1. 领域规则与坐标约定

- 环线顺时针展开到数轴 `[0, L)`，坐标 `0` 与 `L` 是同一个物理点（起点）。
- 列车车头坐标 `head ∈ [0, L)`，车身为开区间 `(tail, head]`，其中 `tail = head − 车长`
  （按需减一圈提升到数轴上）。
- 轨段为半开区间 `[start, end)`，按 `seq` 顺时针首尾相接恰好拼成一圈。
- **正长度重叠才算占段**：车身与轨段仅在端点贴合（重叠长度 0）时不算占用。
- 同一轨段不得同时被两辆车占用；每次写库前后都会全量校验该不变量。
- 前移时只看其他列车的占段：
  - 若车头已在某个别车占段内部，一步都不能走（实际距离 0）；
  - 否则沿顺时针找请求距离内最先到达的**占段入口**，停在入口坐标上
    （车头恰好等于入口，零重叠故不构成占用）；
  - 没有阻挡则按请求距离走满。请求距离不得为负、不得超过一圈。
- 响应返回实际走行距离、阻挡段（无阻挡为 `null`）、腾出的轨段（按顺时针顺序），
  同时落一笔流水，重启后状态与流水都在。
- **改界**：相邻两段（`left`、`right`，`right` 是 `left` 按 `seq` 的直接后继）的共享分界
  移到 `new_boundary_mm`。只改 `left.end_mm` 与 `right.start_mm`：
  - 段号、`seq`、环线起点（首段起点恒为 0）均不变；
  - 新分界须严格落在两段合并区间内，改后两段各自长度为正（`> 0` mm）；
  - 各列车车头一律不动，只按新段界重算占段；若改界会让两车同占一段，整笔退回、
    **原段界保持原样**（409 说明冲突段）；没有任何一次写入发生。
  - 跨环线起点的相邻对（末段, 首段）不可改界：起点固定（422）。
  - 改界不是前移事件，不写入前移流水；成功后段界立即持久化。

## 2. 目录结构

```
app/
  geometry.py   纯几何/占段/阻挡/改界计算，无 I/O，整数运算
  db.py         SQLite 连接、建表、旧库补列升级、一致性校验、事务
  seed.py       演示环线与列车的初始数据（空库才播种）
  service.py    调车业务：asyncio 锁串行化 + 占段快照 + 流水入账 + 改界预演
  schemas.py    Pydantic 请求/响应模型
  main.py       FastAPI 应用、路由、生命周期
tests/          46 个 pytest 用例（几何单测 + API 集成测试）
Dockerfile      python:3.11-slim，单 uvicorn worker
docker-compose.yml  命名卷 shunt-data 持久化 /data/shunt.db
```

## 3. 并发与持久化

- 前移与改界共用同一把进程内 `asyncio.Lock`（FIFO）串行化，入账顺序即协程获锁顺序；
  每个请求在独立的 `BEGIN IMMEDIATE` 事务中读取**最新**段界与车位、计算、更新并写
  `movement_journal`，后办者一定看到前一笔提交后的状态。改界与并发前移交错时，
  前移按入账时最新的段界计算阻挡入口与占段。
- 改界的冲突判定在写事务前完成；冲突即抛错、不写库，事务本身也具备回滚语义，
  不会留下半改的段界。
- SQLite 启用 WAL、外键与 10 s 忙等待；数据文件位于命名卷，容器/进程重启后自动续用，
  非空库不会重复播种，改界后的段界随库持久化。
- 单 worker 部署：锁在进程内生效。如需多副本，应改为单写者或借助数据库写锁队列
  （当前 `BEGIN IMMEDIATE` 已保证不并发写，但入账顺序在多进程下不再有 FIFO 保证）。

## 4. 流水与坐标快照

`movement_journal` 表保持原有列不变，新增三列（可空）：

| 列 | 含义 |
| --- | --- |
| `blocking_start_mm` / `blocking_end_mm` | 阻挡段在**该笔前移入账时**的 `[start, end)` |
| `freed_ranges` | 腾出段在**该笔前移入账时**的起止坐标（JSON 数组，按腾出顺序） |

- 之后再有改界，旧流水的 `blocking_segment` / `freed_segments` 仍是当时的段号，
  其坐标快照也仍是当时的实测段界，不会被新段界“追溯改写”。
- 旧库升级：启动时 `init_db` 用 `ALTER TABLE` 原地补齐新列，旧行原字段照旧、
  新列为 `NULL`（API 返回 `null`），旧流水照常可查；升级后可继续前移/改界。

## 5. 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查，含本次启动是否执行了播种 |
| GET | `/state` | 环线总长、各轨段区间、各车车头与当前占段 |
| POST | `/trains/{train_id}/move` | 入参 `{"train_id": "T1", "distance_mm": 3000}` |
| POST | `/segments/change-boundary` | 改界：`{"left_segment":"S2","right_segment":"S3","new_boundary_mm":2350}` |
| GET | `/journal?limit=100` | 前移流水，最新在前；含入账时的阻挡/腾出坐标快照 |
| POST | `/admin/reset` | 清空并重建演示数据（需 `ALLOW_RESET=true`） |

错误码：未知车号 404；前移距离为负 422（pydantic）；超过一圈 422；
路径车号与请求体不一致 400；占段不变量被破坏 409。
改界：段号未知 / 不相邻 / 参数次序反（右段不是左段后继）/ 跨起点 / 新分界越界或
会让某段长度为 0 → 422；会让两车同占一段 → **409**，响应体
`detail` 含 `conflict_segments`、`boundary_before_mm`、`proposed_left/right` 与
退回后实际生效的 `segments` / `trains`。

启动后打开 `http://localhost:8000/docs` 可直接试车。

## 6. 演示数据（5000 mm 环线，5 个轨段各 1000 mm）

| 轨段 | 区间(mm) | 列车 | 车长 | 初始车头 | 初始占段 |
| --- | --- | --- | --- | --- | --- |
| S1 | [0,1000) | T1 | 1200 | 600 | S5、S1（车尾跨段，压在进站段 S5 上） |
| S2 | [1000,2000) | T2 | 1200 | 2600 | S2、S3 |
| S3 | [2000,3000) | | | | |
| S4 | [3000,4000) | | | | |
| S5 | [4000,5000) | | | | |

### 在 /docs 里的推荐试车步骤

1. **改界前后（compare）**（先 `POST /admin/reset`）
   - `GET /state`：S2 `[1000,2000)`、S3 `[2000,3000)`。
   - `POST /segments/change-boundary`：`left_segment=S2, right_segment=S3, new_boundary_mm=2350`
     → 返回 `left_end_mm=2350`、`right_start_mm=2350`，`changed=true`；两车车头不变。
   - `GET /state`：S2 `[1000,2350)`、S3 `[2350,3000)`，其余段与段号不变。
   - `T1` 前移 `3000` → 实走 `400`，挡在 `S2` 入口 1000；
     `blocking_start_mm=1000, blocking_end_mm=2350` 即改界后入账时的 S2 区间。
   - `POST /segments/change-boundary`：`left_segment=S1, right_segment=S2, new_boundary_mm=500`
     → **409**，`conflict_segments=["S2"]`（T1 车身与 T2 车身都会压到 S2），
     `GET /state` 确认 S1/S2 仍为 `[0,1000)` / `[1000,2000)`。
2. **改界 + 前移交错**
   - reset 后并发提交 `T1` 前移 `3000` 与 S1/S2 改界到 `1200`：两笔都按入账顺序处理，
     先入账的一笔决定另一笔看到的段界；`GET /journal` 可核对 T1 那笔的
     `blocking_start_mm/blocking_end_mm` 究竟是 1000 还是 1200（都合法、且与入账顺序一致）。
3. **旧流水查询**
   - 造两笔流水（T1 前移、T2 前移 600 腾 S2），再把 S2/S3 改界到 2600；
     `GET /journal` 中旧流水仍显示 S2 的入账时坐标 `[1000,2000)`，不受新段界影响。
4. **车尾跨段 + 阻挡 + 腾段**（reset 后，原行为）
   - `T1` 前移 `3000` → 实走 `400`，挡在 `S2` 入口（车头 1000），暂无段腾出。
   - `T2` 前移 `600` → 全走，车头 3200，腾出 `S2`。
   - `T1` 再前移 `2000` → 实走 `1400`，被 `S3` 挡在入口 2000，腾出 `S5`。
5. **并发前移**（reset 后）：同一时刻并发交替提交 T1/T2 的 move 请求，
   然后 `GET /journal` 查看入账顺序，所有流水序号连续、占段始终互斥。

## 7. 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
# 数据保存在命名卷 shunt-data，docker compose restart 后可接着调车
```

### 本地直接运行

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
SHUNT_DB=./shunt.db ALLOW_RESET=true .venv/bin/uvicorn app.main:app --port 8000
```

### 自测

```bash
.venv/bin/pip install pytest httpx
.venv/bin/python -m pytest tests/ -q
```

## 8. 实测结果（本仓库开发环境）

- `pytest`：**46 passed**。原 27 个前移/几何用例全部保留并通过，新增 19 个用例覆盖：
  改界成功（段号/seq/起点不变、车头不动）、分界向前后两侧移、冲突 409 退回且库不变、
  段号未知/不相邻/次序反/跨起点/越界/零长度/负数各类 422、同坐标幂等、
  改界跨重启持久化、改界→前移与 前移→改界 两种交错各按最新段界计算、
  并发 move+change 串行、冲突后流水与车位不受影响、流水入账时坐标快照不被后续改界改写、
  旧库启动补列后旧流水可查且新列为 null、旧库可继续前移/改界。
- 真实 uvicorn + HTTP 端到端（`curl`）：
  - 改界前 S2 `[1000,2000)`、S3 `[2000,3000)` → 改到 2350 后为 `[1000,2350)` / `[2350,3000)`，
    两车车头与占段不变；
  - 改界后 T1 前移 3000 实走 400、`blocking_segment=S2`、快照 `[1000,2350]`；
  - 冲突改界 S1/S2→500 返回 409、`conflict_segments=["S2"]`，`/state` 段界原样、
    `/journal` 无新增；
  - 并发 move + change 两笔均 200，随后再前移按新段界 1200 计算阻挡，流水两笔分别记录
    `[1000,2000)` 与 `[1200,2000)` 两套入账时坐标；
  - 改界到 2600 后复查旧流水，S2 的腾出快照仍为 `[1000,2000)`。
- Docker：本开发沙箱无 Docker 守护进程（无 `docker`/`podman`、无 socket），
  镜像未在此处实际构建；compose 已通过 YAML 解析校验，构建步骤与上方本地运行一致。
