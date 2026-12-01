# 单路字幕勘误接口 · Subtitle Erratum API

现场口译发现字幕译错后，需要回答一个问题：**错词到底有没有上过屏、上了多久？**
本项目用 FastAPI 提供单路字幕勘误接口，用 SQLite 留存每条**更正回单**：
回单列出“被替换版本”在播出时钟轴上**实际显示过的左闭右开毫秒区间**；
从未显示过就返回空表。支持遮屏跨句、恢复后改词、版本追加（改回旧词也算新版）、
更正号幂等重报，并用 Docker Compose 一键启动、在 `/docs` 完成演示。

---

## 1. 需求与实现对照

| 题目要求 | 实现位置 / 行为 |
| --- | --- |
| FastAPI 单路字幕勘误接口 | `app/main.py`，13 个路由，全部带中文摘要与 OpenAPI 说明 |
| SQLite 留存更正回单 | `app/db.py` 建表；`correction` + `receipt_interval` 持久化回单与区间，`response_json` 保存原回单快照 |
| 每条字幕有编号、原文、`[start_ms,end_ms)` 毫秒区间，互不重叠 | `POST /api/cues`；Pydantic 校验 `end>start`，服务端拒绝区间重叠（409），端点相接（`[0,1000)` 与 `[1000,2000)`）允许 |
| 播出时钟从 0 往前推，可一次越过多句 | `POST /api/clock/advance {"to_ms": n}`，只许前进（回退 400）；响应 `crossed` 列出本次跨越的全部字幕及可见性 |
| 控场可临时遮屏，遮屏时钟照走 | `POST /api/mask` / `POST /api/recover`；遮屏不冻结时钟，推进照常 |
| 恢复时按当前时刻显示 | `recover` 响应与 `GET /api/state`、`GET /api/screen` 按 `start<=t<end` 命中唯一字幕的**最新版本**；遮屏时为 `null` |
| 改词只影响往后的显示 | 更正只追加新版本；时间线重建按事件顺序分段，更正边界之前仍归旧版本 |
| 同一句改回旧词也算新一版 | `cue_version` 只追加、`version_no` 单调 +1；文字与 v0 相同也生成新行（测试 `test_revert_to_old_text_creates_new_version`） |
| 回单列出被替换版本实际显示过的区间，没显示过给空表 | `app/timeline.py` 重建时间线并求交；空结果返回 `displayed_intervals: []` |
| 推进、遮屏、恢复、更正按落库顺序生效 | 所有写操作向 `op_event` 插入全局自增 `seq`，重建严格按 `seq` 重放；写事务串行化（进程锁 + `BEGIN IMMEDIATE`） |
| 改词和回单一起保存 | 更正、新版本、回单主表、区间表、操作日志在**同一个 SQLite 事务**提交 |
| 同一更正号重报原请求返回原回单 | `correction_no` 为主键幂等键：同号同内容返回落库快照（200 + `X-Idempotent-Replay: 1`，`replayed=true`）；同号不同内容 409 |
| 换场原子性：新剧本备齐前查询照常返回原场 | `app/service.py` 的 `seed_demo` 在单个 `BEGIN IMMEDIATE` 事务内新建 `show(loading)` + 五条字幕；`runtime_state.active_show_id` 仅在成功提交时切到新场。载入中途（事务未提交）并发的字幕/进度/回单查询与推进/更正都按**完整原场**办理（`tests/test_show_switch.py`） |
| 换场同时启用五条字幕、时钟归零、解除遮屏，旧场退出查询 | 提交时 `runtime_state` 切到新场并置 `clock_ms=0, masked=0`；所有查询按 `active_show_id` 过滤。旧场以 `show.state='archived'` 留在 SQLite 中，字幕/回单不再可查（但数据不删） |
| 补录与下一句不再撞车 | 新剧本在**独立的新场**里建条，旧场（含任何补录字幕）的区间不参与剧本的区间重叠校验；旧版“先重置再在原表建条”的撞车故障从结构上消除（`verify_http.py` 第 17 步复现） |
| 载入失败后原场可继续播，已落库的推进/更正/回单照留 | 载入事务内任何异常/校验失败 → 整个事务回滚：`loading` 新场与半成品字幕消失，原场仍是 active，时钟/遮屏/回单原样，后续推进与更正继续在原场生效（`tests/test_show_switch.py` 以故障注入逐笔断言） |
| 与载入并发的推进/更正每次按完整原场或新场办理 | 写操作走同一把写锁 + `BEGIN IMMEDIATE`：载入事务提交前它们排在原场之后并整笔在原场生效，提交后整笔落在新场；读操作 `BEGIN` 快照只见旧或新 |
| 沿用现有 SQLite 库 | 旧版单场库启动时由 `app/db.py::_migrate_legacy` 原地迁移为 archived-safe 的 `show 1`，字幕/时钟/回单全部保留；无需换库、无需手工迁移 |
| 长时间遮屏无须逐毫秒记录 | 遮屏只存 `mask_interval` 的起止时钟（一行范围）；回单区间由范围求交得到 |
| Docker Compose 启动，在 /docs 演示遮屏跨句与恢复后改词 | `Dockerfile` + `docker-compose.yml`（命名卷持久化 + healthcheck）；`POST /api/demo/seed` 一键载入剧本；下文第 5 节给出 /docs 点击脚本；`scripts/verify_http.py` 自动核对 |
| 完工核对改动并自测 | `tests/`（19 项 pytest）、`scripts/verify_http.py`（63 项 HTTP 断言）、`scripts/selfcheck.sh` 一键跑全部；结果见第 7 节 |

---

## 2. 时间线与回单的语义模型（重要约定）

系统不逐毫秒录屏，而是用**事件 + 时钟轴区间**重建“实际显示过什么”：

1. **时钟轴**：整数毫秒，从 `0` 开始。每次 `advance(to_ms)` 把时钟从旧值移到绝对目标值，
   整段 `[旧值, 新值)` 就是本次推进覆盖的播出时间；相邻推进首尾相接，覆盖 `[0, 当前时钟)`。
   一次推进可以跨过任意多条字幕区间。
2. **事件序**：建条 / 推进 / 遮屏 / 恢复 / 更正都在落库时写入 `op_event.seq`，
   并盖上当时的时钟戳。重建时按 `seq` 重放：在应用当前事件的变更**之前**，
   先把 `[上一事件时钟戳, 本事件时钟戳)` 记为一个原始显示段，段内的遮屏状态与各句版本恒定。
   因此更正事件自身构成旧版本的结束边界——**改词只影响往后**。
3. **屏幕内容**：一个原始段若未遮屏，再与每条字幕的固定区间 `[start_ms,end_ms)` 求交
   （左闭右开，所以边界时刻归新句），命中的字幕取该段生效的版本。
4. **回单区间**：对本次更正所替换的版本 `V`，收集所有“未遮屏、命中该句、当时版本正是 V”
   的子区间，合并相交/相邻段后返回。被遮屏覆盖的部分、更正落库之后的部分、
   字幕区间之外的部分都不计入。
5. **同一时钟戳上的多个操作**按 `seq` 定先后；零长度段（同一毫秒内的连续操作）不产生时长。
   这与左闭右开约定一致：区间只统计有播出时长的覆盖段。
6. **场（show）是时钟轴的作用域**：每个场有独立的时钟轴与事件序。换场（`/api/demo/seed`）
   提交后新场从 0 重建；旧场事件、字幕、回单仍留在库中（`show.state='archived'`），
   但不参与任何查询。载入事务未提交前，一切查询与写入都仍按原场办理。

示例（演示剧本，单位 ms）：

```
时钟轴  0        2000      4000     8000      12000   13000     14000  18000      20000    24000
       |-- S1 --+---- S1 尾 ----|-- S2 --|-- S3 头 --+-- S3 --+-- S3 --|-- S4 --|  gap  |-- S5 --|
操作   advance  ↑mask                              ↑recover  advance  correct
                 │←──────── 遮屏 [2000,12000) ────────→│← 实显 →│         CORR-001
                 │  遮屏跨句：S1尾/S2/S3头 全部不可见    │ [12000,13000) S3 v0 错词“李教授”在屏
```

于是对 `CORR-DEMO-001`（把 S3 的“李教授”改成“王教授”）的回单就是：

```json
"displayed_intervals": [{"start_ms": 12000, "end_ms": 13000}]
"displayed_total_ms": 1000
```

而遮屏期间跨过的 S3 段落 `[8000,12000)` 明确不计入——这正是“错词有没有上过屏”的答案。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── main.py          # FastAPI 路由、OpenAPI 中文文档、CORS、启动初始化
│   ├── service.py       # 业务操作、写事务、幂等回单、演示种子入口
│   ├── timeline.py      # 事件序重放、显示段重建、回单区间求交/合并
│   ├── db.py            # SQLite schema（按场隔离 show_id）、连接、写锁、旧库迁移、重置
│   ├── schemas.py       # Pydantic 请求/响应模型（带中文说明）
│   └── seed.py          # /docs 演示剧本（5 条字幕的固定时间轴）
├── tests/
│   ├── conftest.py      # 每测试独立 SQLite + TestClient
│   ├── test_api.py      # 14 个语义测试
│   └── test_show_switch.py  # 5 个换场原子性 / 失败续播 / 并发 / 旧库迁移测试
├── scripts/
│   ├── verify_http.py   # 纯标准库 HTTP 端到端核对（63 项断言，容器验收用）
│   ├── demo.sh          # 等待服务并运行 verify_http.py
│   ├── selfcheck.sh     # pytest + 临时库起服务 + HTTP 核对，一键自检
│   └── run_local.sh     # 非 Docker 本地启动（优先 .venv）
├── Dockerfile           # python:3.12-slim +  pinned requirements + healthcheck
├── docker-compose.yml   # 单服务、8000 端口、命名卷 errata-data:/data
├── requirements.txt     # 运行时依赖（实测版本）
├── requirements-dev.txt  # 测试依赖
├── pyproject.toml       # pytest 配置
└── .dockerignore / .gitignore
```

---

## 4. 启动

### 方式 A：Docker Compose（题目要求，推荐）

```bash
cd /workspace
docker compose up --build
```

- 服务地址：<http://localhost:8000>
- **Swagger 演示文档：<http://localhost:8000/docs>**
- 健康检查：<http://localhost:8000/api/health>（Compose 自带 healthcheck）
- SQLite 数据文件在命名卷 `subtitle-errata-data` 内的 `/data/subtitles.db`，
  容器重建不丢回单；`POST /api/reset` 可清空重来。
- 换场数据也持久化在同一个库：旧场以归档场保存，换场只是让它退出查询，
  不会因容器重启而重新出现。

容器起来后可运行自动核对（与第 5 节同一条剧本）：

```bash
bash scripts/demo.sh                 # 默认 http://127.0.0.1:8000
# 或
python3 scripts/verify_http.py --base-url http://localhost:8000
```

### 方式 B：本地 Python 运行

```bash
cd /workspace
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：bash scripts/run_local.sh
```

一键自检（自动跑 pytest 并在 8123 端口用临时库起服务做 HTTP 核对）：

```bash
bash scripts/selfcheck.sh
```

---

## 5. 在 `/docs` 演示：遮屏跨句与恢复后改词

打开 <http://localhost:8000/docs>，按下面顺序操作（每个接口点 **Try it out**）。
演示剧本可先一键载入（等价于手工建 5 条字幕）：

**① `POST /api/demo/seed`** —— 原子换场：提交前原场照常可查可播，提交后才启用新场：

| 编号 | 原文 | 区间 ms |
| --- | --- | --- |
| 1 | 各位观众，晚上好，欢迎收看本次直播。 | `[0, 4000)` |
| 2 | 今天我们齐聚一堂，讨论气候变化应对。 | `[4000, 8000)` |
| 3 | 下面有请**李**教授上台发言。（错词：李→王） | `[8000, 14000)` |
| 4 | 感谢各位的关注，我们稍后继续。 | `[14000, 18000)` |
| 5 | 明天上午九点还有一场专家访谈。 | `[20000, 24000)` |

**② `POST /api/clock/advance`**，body `{"to_ms": 2000}`
→ 时钟到 2000；响应 `crossed` 显示 S1 在 `[0,2000)` 可见。

**③ `POST /api/mask`**
→ `changed=true, mask_start_ms=2000`，屏幕被遮。

**④ `POST /api/clock/advance`**，body `{"to_ms": 12000}`
→ 遮屏中一次跨过 S1 尾 `[2000,4000)`、S2 `[4000,8000)`、S3 头 `[8000,12000)`；
响应里三条 `crossed[].visible` 全为 `false`——**遮屏跨句**成立，时钟照走到 12000。

**⑤ `POST /api/recover`**
→ 按当前时刻 12000 命中 S3（`[8000,14000)` 左闭右开），
响应 `screen.cue` 为编号 `3`、`version_no=0`、文本含“李教授”——**恢复后按当前时刻显示**。

**⑥ `POST /api/clock/advance`**，body `{"to_ms": 13000}`
→ S3 错词版本在恢复后实际走过 `[12000,13000)`。

**⑦ `POST /api/corrections`**，body：

```json
{
  "correction_no": "CORR-DEMO-001",
  "cue_no": "3",
  "new_text": "下面有请王教授上台发言。"
}
```

返回 201，回单关键字段：

```json
{
  "correction_no": "CORR-DEMO-001",
  "replaced_version_no": 0,
  "replaced_text": "下面有请李教授上台发言。",
  "new_version_no": 1,
  "clock_ms_at_correction": 13000,
  "masked_at_correction": false,
  "displayed_intervals": [{"start_ms": 12000, "end_ms": 13000}],
  "displayed_total_ms": 1000,
  "replayed": false
}
```

结论：错词“李教授”在遮屏跨句期间（`[8000,12000)`）没有上屏；
恢复后到勘误前确实上屏了 `[12000,13000)` 共 1000ms——回单把它精确列出。

**⑧ 幂等重报**：在 `/docs` 用完全相同的 body 再发一次 `POST /api/corrections`
→ 返回 **200**，响应头 `X-Idempotent-Replay: 1`，body 中 `replayed=true`，
区间与原回单逐字段一致；`GET /api/corrections/CORR-DEMO-001` 仍取回落库的原回单。

**可继续演示的两个规则**（`scripts/verify_http.py` 已自动断言）：

- 再 `advance` 到 `14000`，然后用 `CORR-DEMO-002` 把 S3 文本**改回**“下面有请李教授上台发言。”
  → 新版本号是 **2**（不是复用 v0）；v1“王教授”的回单区间为 `[{13000,14000}]`。
- 在时钟 14000 对尚未开始的 S5（`[20000,24000)`）发 `CORR-EMPTY-001`
  → 回单 `displayed_intervals: []`（没显示过就给空表）。

**⑨ 换场与续播**（也可以手工在 `/docs` 演示）：

- 先建几条“原场”字幕（例如一条 `[10000,12000)` 上过屏并改过词），
  `advance` 到该时刻，留一张回单；
- `GET /api/cues`、`GET /api/corrections`、`GET /api/state` 都是原场数据；
- 发 `POST /api/demo/seed`：返回 200 后同一刻 —— `GET /api/state` 时钟 `0`、
  `masked=false`、屏幕是剧本第 1 句；`GET /api/cues` 只剩 `1..5`；
  `GET /api/corrections` 变空、旧更正号 `GET` 返回 404（旧场已退出查询）。
- **补录不再撞车**：在原场里补录一条与剧本 S2 `[4000,8000)` 重叠的字幕
  （如 `[5000,6000)`），再 `POST /api/demo/seed` 仍然成功——因为剧本在
  **独立的新场**里建条，旧场字幕不参与新区间的重叠校验。
- **续播**：若载入在事务中途因任何异常失败，整个载入回滚——`loading` 新场与
  半成品字幕一并消失，原场时钟、遮屏、字幕、回单原样保留，直接继续
  `POST /api/clock/advance` / `POST /api/corrections` 即可（`tests/test_show_switch.py`
  用故障注入逐笔断言；`scripts/verify_http.py` 第 17、18 步在真实服务上核对
  “有相撞补录时载入仍成功”与“换场后新场照常推进 / 更正”）。

等价 curl 序列见 `scripts/verify_http.py`（它会打印每一步的 ✅/❌ 与完整回单）。

---

## 6. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 307 跳转 `/docs` |
| GET | `/api/health` | 健康检查 + SQLite 路径 |
| POST | `/api/reset` | 清空全部场次数据并重建表（单事务，演示/自测） |
| POST | `/api/demo/seed` | 原子换场：备齐 5 条演示字幕才启用新场；失败回滚、原场续播（响应含 `switched=true`） |
| POST | `/api/cues` | 建字幕（`cue_no?`、`text`、`start_ms`、`end_ms`） |
| GET | `/api/cues` | 字幕列表（含当前版本） |
| GET | `/api/cues/{cue_no}` | 单条字幕 + 全部版本 |
| POST | `/api/clock/advance` | 推进时钟到 `to_ms`（绝对、单调） |
| POST | `/api/mask` | 遮屏（重复调用幂等 no-op） |
| POST | `/api/recover` | 恢复并返回当前屏幕 |
| GET | `/api/state` | 时钟 / 遮屏 / 未闭合遮屏区间 / 当前屏幕 |
| GET | `/api/screen` | 当前屏幕快照（`Screen`） |
| GET | `/api/timeline` | 重建到当前时刻的完整上屏时间轴（cue/masked/gap 片段） |
| POST | `/api/corrections` | 提交勘误，返回回单（同号重报返回原回单） |
| GET | `/api/corrections` | 全部回单（按落库顺序） |
| GET | `/api/corrections/{correction_no}` | 按更正号取原回单 |

错误约定：参数非法 422；区间重叠/编号重复/更正号复用冲突 409；
字幕或更正号不存在 404；时钟回退 400。错误体为 `{"detail": ...}`。

---

## 7. 实测结果（本次完工核对）

在本工作沙箱（Linux x86_64，Python 3.11.2 + venv，FastAPI 0.165.0 / Pydantic 2.14.4 /
Uvicorn 0.55.0，SQLite 随 Python 内置）中实际执行：

1. **单元/语义测试**：`.venv/bin/python -m pytest -q`
   → **`19 passed`**。除原有 14 项外，新增 `tests/test_show_switch.py` 5 项：
   - 换场成功：五条字幕启用、时钟归零、解除遮屏、屏幕为第 1 句，旧场字幕与回单退出查询
     （旧场以 `archived` 场完整留在库中，回单快照可核对）；
   - 载入失败（故障注入制造事务内撞车）：原场 state/字幕/回单逐字段不变，
     没有半成品新场，推进与更正继续在原场落库；
   - 并发（成功换场）：载入事务半成品期间三个查询只见完整原场；并发的
     `advance`/`correction` 阻塞在写锁上、提交后整笔落在新场（`previous_clock_ms=0`、
     更正的是新场 S3）；
   - 并发（失败换场）：与失败载入并发的推进/更正整笔落在完整原场；
   - 旧库迁移：真实旧版 schema（无 `show_id`）原地迁移为 `show 1`，字幕/时钟/回单保留，
     迁移幂等，迁移后可继续推进/更正并可再次换场。
2. **HTTP 端到端核对**：用 uvicorn 启动 `app.main:app` 后运行
   `python3 scripts/verify_http.py` → **通过 63 项，失败 0 项**
   （原 49 项 + 第 16 步换场语义 7 项 + 第 17/18 步补录隔离与换场后续播 7 项），
   完整打印 `CORR-DEMO-001` 回单。
3. **真实 HTTP 并发实测**：另起服务，3 个读线程持续轮询 `cues / corrections / state`，
   同时并发执行 `demo/seed`、`clock/advance`、`corrections`。轮询只观察到
   `('OLD-A','OLD-B')` 与 `('1'..'5')` 两种完整字幕集、`{OLD-1}` 与 `{NEW-1}` 两种完整回单集，
   未出现半成品；并发写入的 `advance` 记录 `previous_clock_ms=0`（整笔在新场办理），
   更正落在新场 S3 且回单为空（新场时钟 1200 未到 S3）。
4. **旧库实测**：用 git 中**原始版本代码**生成真实旧库（含两张回单），再用新代码启动：
   `cue.show_id` 自动补齐、`show 1` 建为 active、时钟 14000 与两张回单区间
   `[{12000,13000}]`、`[{13000,14000}]` 原样可查，随后 `advance`/更正照常工作；
   再 `demo/seed` 后 `show 1` 转 archived，新场正常启用。
5. **文档面**：`GET /docs` 返回 Swagger UI 页面（含中文标题），
   `/openapi.json` 含 13 个路径与中文字段说明；`GET /` 307 → `/docs`。
6. **Dockerfile 运行面模拟**：按 Dockerfile 相同布局（仅拷贝 `app/`、`DB_PATH=/data/...`）
   启动 `uvicorn app.main:app --host 0.0.0.0 --port 8000`，`/api/health`、`/docs`、
   `/api/demo/seed` 与换场查询均正常（数据文件落在指定目录）。

> 说明：本构建沙箱内**没有 Docker 守护进程，也没有 docker CLI**（无 root/sudo），
> 且外网仅 PyPI 可达、GitHub 与 Docker Hub 均不可达，因此未能下载 Compose 插件、
> 也无法实际 `docker compose build/up`。Dockerfile 使用官方 `python:3.12-slim`，
> `requirements.txt` 锁定的版本与本次本地实测环境完全一致（`pip install -r requirements.txt`
> 成功安装同一组版本），构建步骤为标准 `pip install` + 拷贝 `app/`；
> 在任何装有 Docker Compose 的环境执行 `docker compose up --build` 即可启动，
> 随后 `bash scripts/demo.sh` 可复现全部 63 项核对。该项为**唯一未在本机闭环的余项**。

---

## 8. 设计取舍与余项

- **时间语义是区间重建而非逐毫秒埋点**：题目明确“长时间遮屏无须逐毫秒记录”，
  本实现把每次推进覆盖的 `[旧,新)` 作为播出段，结合事件序与遮屏范围求交，
  既满足回单区间精确性，又只存范围行。若后续需要真实墙钟时长（操作者实际点击间隔），
  可在事件表加 `wall_ts`，与播出时钟轴解耦。
- **单频道、单进程、SQLite**：与“单路字幕”定位匹配；写事务用进程锁 +
  `BEGIN IMMEDIATE` 串行化。Compose 默认单 worker；如需多副本需换用外部数据库
  并以数据库序列保证顺序。
- **无鉴权**：定位为控场内网演示/工具接口；若上生产需加控场登录与操作审计。
- **更正载荷为整句新文本**：模型以“版本”为单位（同句任意修改都产生新版本），
  自然支持“改回旧词也算新版”；如需词级 find/replace，可在请求层加补丁字段，
  版本机制与回单算法无需改动。
- **换场用“场”而不是“删表重建”**：换场保留旧场数据（archived）而非物理删除，
  既满足“旧场退出查询”，又避免“载入失败就丢原场回单”的不可逆操作；
  代价是库会随演示次数增长。若需回收空间，可在停机时清理 archived 场
  （`DELETE FROM show WHERE state='archived'` 及其数据），运行期不做自动清理。
- **单进程假设**：并发正确性依赖“进程内写锁 + SQLite `BEGIN IMMEDIATE` 串行化
  写事务 + 读用 `BEGIN` 快照”。Compose 默认单 worker（`CMD` 未指定 `--workers`）；
  如改成多 worker，SQLite 的写锁仍保证写事务串行，但需确认部署环境的 WAL 与
  busy_timeout 配置，或改用外部数据库。
- 运行期数据库与 `.venv/` 已在 `.gitignore` / `.dockerignore` 中排除；
  仓库交付物为源码、测试、脚本、Dockerfile 与 compose 文件。
