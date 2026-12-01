"""FastAPI 入口：单路字幕勘误接口 + SQLite 更正回单。

启动：

    uvicorn app.main:app --host 0.0.0.0 --port 8000

或 ``docker compose up --build``，然后打开 http://localhost:8000/docs 演示。
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from . import service
from .db import DB_PATH, init_db
from .schemas import (
    AdvanceRequest,
    AdvanceResponse,
    CorrectionRequest,
    CueCreate,
    CueOut,
    MaskResponse,
    Receipt,
    RecoverResponse,
    Screen,
    SeedResponse,
    StateResponse,
    TimelineResponse,
)

API_DESCRIPTION = """
现场口译字幕勘误的单路接口：记录字幕条与播出时钟，控制遮屏/恢复/推进，
并为每次更正生成**更正回单**——列出被替换版本在播出时钟轴上**实际显示过的
左闭右开区间**（从未上屏则为空表）。

## 核心规则

- 每条字幕有编号、原文（第 0 版）和互不重叠的 `[start_ms, end_ms)` 毫秒区间。
- 播出时钟从 0 单调向前；`POST /api/clock/advance` 一次可越过多条字幕，
  被跨越的整段 `[旧时刻, 新时刻)` 视为一段播出时间。
- `POST /api/mask` 遮屏后时钟照走；`POST /api/recover` 恢复后按当前时刻显示
  命中的字幕最新版本。长遮屏只存起止区间，不逐毫秒记录。
- 推进 / 遮屏 / 恢复 / 更正严格按 SQLite 落库顺序（全局 `seq`）生效；
  更正只影响落库之后的显示。
- 同一句改回旧词也算新一版（`version_no` 仍 +1，版本行不可变）。
- 更正与回单在同一事务保存；同一 `correction_no` 重报同一请求返回原回单
  （响应 `replayed=true`，并带 `X-Idempotent-Replay: 1` 头）；
  同号不同内容返回 409。
- **换场是原子的**：`POST /api/demo/seed` 在同一个事务里备齐新剧本并启用。
  新剧本备齐前，字幕 / 进度 / 回单查询与并发的推进、更正仍按**完整的原场**办理；
  提交那一刻同时启用五条演示字幕、时钟归零、解除遮屏，旧场字幕与回单退出查询
  （仍以归档场完整留在 SQLite 库中）。载入失败（如补录字幕与剧本撞车）整体回滚，
  原场可继续播，已落库的推进 / 更正 / 回单原样保留。

## /docs 演示路径

1. `POST /api/demo/seed` 一键载入演示字幕（原子换场）；
2. `POST /api/clock/advance` `{"to_ms": 2000}`；
3. `POST /api/mask`；
4. `POST /api/clock/advance` `{"to_ms": 12000}`（遮屏跨越多句，看 crossed.visible）；
5. `POST /api/recover`（按 12000ms 命中字幕 3，错词“李教授”）；
6. `POST /api/clock/advance` `{"to_ms": 13000}`；
7. `POST /api/corrections` 更正号 `CORR-DEMO-001`、编号 `3`、
   新文本“下面有请王教授上台发言。”——回单区间应为 `[{"start_ms":12000,"end_ms":13000}]`；
8. 用同一更正号再发一次，验证返回原回单。
9. 想验证换场：先建几条字幕并推进，再 `POST /api/demo/seed`——
   `GET /api/state` 时钟归零、屏幕为剧本第一句，`GET /api/cues` 只剩 1..5，
   旧回单从 `GET /api/corrections` 中消失。

完整自动化核对见 `scripts/verify_http.py`。
"""


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="单路字幕勘误接口 · Subtitle Erratum API",
    version="1.0.0",
    description=API_DESCRIPTION,
    lifespan=lifespan,
    contact={"name": "现场口译字幕勘误"},
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 导入即确保表存在，方便 TestClient / 直接 uvicorn 启动。
init_db()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs", status_code=307)


@app.get("/api/health", tags=["系统"], summary="健康检查（含 SQLite 可用性）")
def health() -> dict:
    from .db import connect

    conn = connect()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "storage": "sqlite", "db_path": DB_PATH}


@app.post(
    "/api/reset",
    tags=["演示与运维"],
    summary="清空全部场次数据并重建表（演示/自测用，单事务完成）",
)
def reset() -> dict:
    return service.reset_all()


@app.post(
    "/api/demo/seed",
    response_model=SeedResponse,
    tags=["演示与运维"],
    summary="一键载入 /docs 演示剧本（原子换场：成功才启用新场，失败原场续播）",
)
def demo_seed() -> dict:
    return service.seed_demo()


# ---------------- 字幕条 ----------------


@app.post(
    "/api/cues",
    response_model=CueOut,
    status_code=201,
    tags=["字幕条"],
    summary="创建一条字幕（编号 + 原文 + 左闭右开毫秒区间）",
)
def create_cue(req: CueCreate) -> dict:
    return service.create_cue(req)


@app.get(
    "/api/cues",
    response_model=list[CueOut],
    tags=["字幕条"],
    summary="列出全部字幕及其版本（按区间起点排序）",
)
def list_cues() -> list[dict]:
    return service.list_cues()


@app.get(
    "/api/cues/{cue_no}",
    response_model=CueOut,
    tags=["字幕条"],
    summary="按编号查询单条字幕（含全部历史版本）",
)
def get_cue(cue_no: str) -> dict:
    return service.get_cue(cue_no)


# ---------------- 播出时钟与遮屏 ----------------


@app.post(
    "/api/clock/advance",
    response_model=AdvanceResponse,
    tags=["播出时钟"],
    summary="推进播出时钟到绝对时刻（可一次越过多句）",
)
def advance(req: AdvanceRequest) -> dict:
    return service.advance_clock(req.to_ms)


@app.post(
    "/api/mask",
    response_model=MaskResponse,
    tags=["遮屏控制"],
    summary="临时遮屏（时钟照走；重复调用为幂等 no-op）",
)
def mask() -> dict:
    return service.mask_screen()


@app.post(
    "/api/recover",
    response_model=RecoverResponse,
    tags=["遮屏控制"],
    summary="恢复显示：按当前时钟时刻给出应显示的字幕最新版本",
)
def recover() -> dict:
    return service.recover_screen()


@app.get(
    "/api/state",
    response_model=StateResponse,
    tags=["播出时钟"],
    summary="查询当前时钟、遮屏状态与当前屏幕内容",
)
def state() -> dict:
    return service.state_view()


@app.get(
    "/api/screen",
    response_model=Screen,
    tags=["播出时钟"],
    summary="当前屏幕快照（遮屏时 cue 为 null；按当前时刻命中最新版本）",
)
def screen() -> dict | None:
    return service.state_view()["screen"]


@app.get(
    "/api/timeline",
    response_model=TimelineResponse,
    tags=["播出时钟"],
    summary="重建到当前时刻的完整实际上屏时间轴（含遮屏/空档段）",
)
def timeline() -> dict:
    return service.timeline_view()


# ---------------- 更正与回单 ----------------


@app.post(
    "/api/corrections",
    response_model=Receipt,
    status_code=201,
    tags=["勘误与回单"],
    summary="提交字幕勘误并返回更正回单（同更正号重报返回原回单）",
)
def create_correction(req: CorrectionRequest, response: Response) -> dict:
    receipt = service.create_correction(req)
    if receipt.get("replayed"):
        response.status_code = 200
        response.headers["X-Idempotent-Replay"] = "1"
    return receipt


@app.get(
    "/api/corrections",
    response_model=list[Receipt],
    tags=["勘误与回单"],
    summary="列出全部更正回单（按落库顺序）",
)
def list_corrections() -> list[dict]:
    return service.list_corrections()


@app.get(
    "/api/corrections/{correction_no}",
    response_model=Receipt,
    tags=["勘误与回单"],
    summary="按更正号取回已保存的原回单",
)
def get_correction(correction_no: str) -> dict:
    return service.get_correction(correction_no)
