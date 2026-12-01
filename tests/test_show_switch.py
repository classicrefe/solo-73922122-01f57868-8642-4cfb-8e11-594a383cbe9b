"""换场（`POST /api/demo/seed`）原子性、失败续播、并发与旧库迁移测试。

对应本次修复的验收点：

* 新剧本备齐前，字幕 / 进度（state/timeline）/ 回单查询照常返回**原场**数据；
* 与载入并发的推进 / 更正，每次都按**完整的原场或新场**办理（不会读到半成品）；
* 载入成功时同时启用五条字幕、时钟归零、解除遮屏，旧场字幕与回单退出查询；
* 载入失败（例如补录字幕与剧本某句相撞）后原场可继续播，已落库的推进 /
  更正 / 回单全部保留；
* 沿用现有 SQLite 库：旧版单场库启动时原地迁移，数据与回单不丢。
"""
from __future__ import annotations

import json
import sqlite3
import threading

import pytest

from app import service
from app.db import connect
from app.schemas import CorrectionRequest, CueCreate


def _make_legacy_show(client) -> dict:
    """在当前库里铺一个“原场”：两条字幕、推进一次、一张回单。"""
    client.post(
        "/api/cues",
        json={"cue_no": "OLD-A", "text": "原场第一句", "start_ms": 0, "end_ms": 4000},
    )
    client.post(
        "/api/cues",
        json={"cue_no": "OLD-B", "text": "原场第二句", "start_ms": 4000, "end_ms": 8000},
    )
    client.post("/api/clock/advance", json={"to_ms": 3000})
    r = client.post(
        "/api/corrections",
        json={"correction_no": "OLD-1", "cue_no": "OLD-A", "new_text": "原场第一句（已改）"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _db_counts() -> dict:
    conn = connect()
    try:
        return {
            "cues": conn.execute("SELECT COUNT(*) FROM cue").fetchone()[0],
            "receipts": conn.execute("SELECT COUNT(*) FROM correction").fetchone()[0],
            "shows": [
                (r["show_no"], r["state"])
                for r in conn.execute(
                    "SELECT * FROM show ORDER BY show_no"
                ).fetchall()
            ],
            "cues_by_show": [
                (r["show_no"], r["cue_no"])
                for r in conn.execute(
                    "SELECT s.show_no, c.cue_no FROM cue c JOIN show s ON s.id = c.show_id "
                    "ORDER BY s.show_no, c.start_ms"
                ).fetchall()
            ],
        }
    finally:
        conn.close()


# ------------------------------------------------------------------ 成功换场

def test_seed_switch_archives_legacy_and_queries_only_new_show(client):
    legacy_receipt = _make_legacy_show(client)

    r = client.post("/api/demo/seed")
    assert r.status_code == 200, r.text
    assert [c["cue_no"] for c in r.json()["seeded"]] == ["1", "2", "3", "4", "5"]

    # 换场同时启用：五条字幕、时钟归零、解除遮屏、屏幕立刻是剧本第一句
    state = client.get("/api/state").json()
    assert state["clock_ms"] == 0
    assert state["masked"] is False
    assert state["screen"]["cue"]["cue_no"] == "1"
    assert [c["cue_no"] for c in client.get("/api/cues").json()] == [
        "1", "2", "3", "4", "5",
    ]

    # 旧场字幕与回单已退出查询
    assert client.get("/api/corrections").json() == []
    assert client.get("/api/corrections/OLD-1").status_code == 404
    assert client.get("/api/cues/OLD-A").status_code == 404
    # 时间轴：原场播放过的片段（含 OLD-A）不再出现；新场时钟 0 尚未走表
    pieces = client.get("/api/timeline").json()["pieces"]
    assert not any(p.get("cue_no") in ("OLD-A", "OLD-B") for p in pieces)

    # 但旧场数据并未删除：以 archived 场完整留在库里（回单快照原样可查）
    counts = _db_counts()
    assert counts["shows"] == [(1, "archived"), (2, "active")]
    assert counts["receipts"] == 1
    archived_rows = [(no, cno) for no, cno in counts["cues_by_show"] if no == 1]
    assert archived_rows == [(1, "OLD-A"), (1, "OLD-B")]

    conn = connect()
    try:
        snapshot = conn.execute(
            "SELECT response_json FROM correction WHERE show_id = 1 "
            "AND correction_no = 'OLD-1'"
        ).fetchone()
        assert snapshot is not None
        assert json.loads(snapshot["response_json"])["displayed_intervals"] == legacy_receipt[
            "displayed_intervals"
        ]
    finally:
        conn.close()

    # 换场后在新场继续走剧本：遮屏跨句的推进照常可用
    adv = client.post("/api/clock/advance", json={"to_ms": 2000}).json()
    assert adv["previous_clock_ms"] == 0
    assert [c["cue_no"] for c in adv["crossed"]] == ["1"]


# ------------------------------------------------------------------ 载入失败

def test_failed_seed_preserves_original_show_and_playback_continues(client):
    legacy_receipt = _make_legacy_show(client)
    before = client.get("/api/state").json()

    # 模拟另一位操作者：在载入事务中途补录一条与剧本 S2 [4000,8000) 相撞的字幕
    real_insert = service._insert_cue
    fired = {"done": False}

    def racing_insert(conn, show_id, req, *, reserve):
        if not fired["done"] and getattr(req, "cue_no", None) == "2":
            fired["done"] = True
            real_insert(
                conn,
                show_id,
                CueCreate(cue_no="SUP", text="补录句", start_ms=3000, end_ms=5000),
                reserve=False,
            )
        return real_insert(conn, show_id, req, reserve=reserve)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service, "_insert_cue", racing_insert)
        r = client.post("/api/demo/seed")
    assert r.status_code == 409, r.text
    assert "重叠" in r.json()["detail"]

    # 原场查询数据（字幕 / 进度 / 回单）原封不动
    state = client.get("/api/state").json()
    assert state == before
    assert [c["cue_no"] for c in client.get("/api/cues").json()] == ["OLD-A", "OLD-B"]
    receipts = client.get("/api/corrections").json()
    assert [x["correction_no"] for x in receipts] == ["OLD-1"]
    assert receipts[0]["displayed_intervals"] == legacy_receipt["displayed_intervals"]
    assert client.get("/api/corrections/OLD-1").status_code == 200

    # 没有留下半成品新场 / 补录字幕，旧场仍唯一 active
    counts = _db_counts()
    assert counts["cues"] == 2
    assert counts["shows"] == [(1, "active")]

    # 原场继续播：推进、遮屏、更正都照常落库
    adv = client.post("/api/clock/advance", json={"to_ms": 6000}).json()
    assert adv["clock_ms"] == 6000
    assert adv["previous_clock_ms"] == 3000
    r2 = client.post(
        "/api/corrections",
        json={"correction_no": "OLD-2", "cue_no": "OLD-B", "new_text": "原场第二句（补改）"},
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["displayed_intervals"] == [{"start_ms": 4000, "end_ms": 6000}]
    assert [x["correction_no"] for x in client.get("/api/corrections").json()] == [
        "OLD-1", "OLD-2",
    ]


# ------------------------------------------------------------------ 并发

def test_writes_racing_a_failing_load_land_entirely_on_old_show(client, monkeypatch):
    """载入因撞车回滚时，与之并发的推进 / 更正都在完整的原场上生效。"""
    _make_legacy_show(client)  # 原场时钟 3000，回单 OLD-1
    real_insert = service._insert_cue
    reached = threading.Event()
    release = threading.Event()
    load_result: dict = {}

    def blocking_insert(conn, show_id, req, *, reserve):
        if getattr(req, "cue_no", None) == "2":
            reached.set()
            assert release.wait(timeout=10), "test did not release seed"
            # 在载入事务内制造撞车：与剧本 S2 [4000,8000) 重叠
            real_insert(
                conn,
                show_id,
                CueCreate(cue_no="SUP", text="补录句", start_ms=3000, end_ms=5000),
                reserve=False,
            )
        return real_insert(conn, show_id, req, reserve=reserve)

    monkeypatch.setattr(service, "_insert_cue", blocking_insert)

    def run_seed():
        try:
            load_result["seed"] = service.seed_demo()
        except Exception as exc:  # noqa: BLE001
            load_result["seed_error"] = exc

    seed_thread = threading.Thread(target=run_seed, daemon=True)
    seed_thread.start()
    assert reached.wait(timeout=10), "seed never reached partial state"

    # 载入尚未提交时：查询仍是原场
    assert service.state_view()["clock_ms"] == 3000
    assert [c["cue_no"] for c in service.list_cues()] == ["OLD-A", "OLD-B"]

    write_results: dict = {}

    def run_advance():
        write_results["advance"] = service.advance_clock(6000)

    def run_correction():
        write_results["correction"] = service.create_correction(
            CorrectionRequest(
                correction_no="RACE-1", cue_no="OLD-B", new_text="原场第二句（竞态改）"
            )
        )

    advance_thread = threading.Thread(target=run_advance, daemon=True)
    correction_thread = threading.Thread(target=run_correction, daemon=True)
    advance_thread.start()
    correction_thread.start()
    import time

    time.sleep(0.3)
    assert advance_thread.is_alive() and correction_thread.is_alive()
    release.set()
    seed_thread.join(timeout=10)
    advance_thread.join(timeout=10)
    correction_thread.join(timeout=10)

    assert "seed_error" in load_result, load_result
    assert load_result["seed_error"].status_code == 409
    # 并发的两笔写入整笔落在原场：时钟从 3000 到 6000，更正的是原场 OLD-B
    adv = write_results["advance"]
    assert adv["previous_clock_ms"] == 3000 and adv["clock_ms"] == 6000, adv
    assert [c["cue_no"] for c in adv["crossed"]] == ["OLD-A", "OLD-B"], adv
    assert adv["crossed"][1]["overlap_start_ms"] == 4000
    assert adv["crossed"][1]["overlap_end_ms"] == 6000
    corr = write_results["correction"]
    assert corr["cue_no"] == "OLD-B" and corr["replaced_version_no"] == 0, corr
    assert corr["displayed_intervals"] == [{"start_ms": 4000, "end_ms": 6000}], corr
    # 原场数据仍在且新增厘清：字幕两条、回单两张、无半成品新场
    assert [c["cue_no"] for c in service.list_cues()] == ["OLD-A", "OLD-B"]
    assert [x["correction_no"] for x in service.list_corrections()] == ["OLD-1", "RACE-1"]
    assert _db_counts()["shows"] == [(1, "active")]


def test_concurrent_queries_and_writes_see_complete_old_or_new_show(client, monkeypatch):
    """载入事务持有写锁期间：读照常返回原场；并发的推进/更正排队后按新场办理。"""
    _make_legacy_show(client)
    real_insert = service._insert_cue
    reached = threading.Event()   # 载入已写入部分字幕（半成品）
    release = threading.Event()   # 允许载入继续提交
    results: dict = {}

    def blocking_insert(conn, show_id, req, *, reserve):
        row = real_insert(conn, show_id, req, reserve=reserve)
        if getattr(req, "cue_no", None) == "3" and not reached.is_set():
            reached.set()
            assert release.wait(timeout=10), "test did not release seed"
        return row

    monkeypatch.setattr(service, "_insert_cue", blocking_insert)

    def run_seed():
        try:
            results["seed"] = service.seed_demo()
        except Exception as exc:  # noqa: BLE001
            results["seed_error"] = exc

    seed_thread = threading.Thread(target=run_seed, daemon=True)
    seed_thread.start()
    assert reached.wait(timeout=10), "seed never reached partial state"

    # —— 半成品期间：三个查询都必须是完整的原场数据 ——
    state = client.get("/api/state").json()
    assert state["clock_ms"] == 3000
    assert [c["cue_no"] for c in client.get("/api/cues").json()] == ["OLD-A", "OLD-B"]
    assert [x["correction_no"] for x in client.get("/api/corrections").json()] == ["OLD-1"]
    assert client.get("/api/timeline").json()["clock_ms"] == 3000
    # 半成品新场字幕（1、2、3 中已写入的部分）不会出现在查询里
    assert client.get("/api/cues/1").status_code == 404

    # —— 并发的写入：等写锁释放后，整笔在新场上办理 ——
    write_results: dict = {}

    def run_advance():
        write_results["advance"] = service.advance_clock(1500)

    def run_correction():
        write_results["correction"] = service.create_correction(
            CorrectionRequest(
                correction_no="NEW-1", cue_no="3", new_text="下面有请王教授上台发言。"
            )
        )

    advance_thread = threading.Thread(target=run_advance, daemon=True)
    correction_thread = threading.Thread(target=run_correction, daemon=True)
    advance_thread.start()
    correction_thread.start()

    # 让两个写线程真正阻塞在写锁上，再放行载入
    import time

    time.sleep(0.3)
    assert advance_thread.is_alive() and correction_thread.is_alive()
    release.set()
    seed_thread.join(timeout=10)
    advance_thread.join(timeout=10)
    correction_thread.join(timeout=10)

    assert "seed" in results, results
    adv = write_results["advance"]
    assert adv["previous_clock_ms"] == 0, adv          # 在新场（时钟 0）上推进
    assert adv["crossed"][0]["cue_no"] == "1", adv
    corr = write_results["correction"]
    assert corr["replaced_version_no"] == 0, corr     # 新场 S3 的 v0
    assert corr["displayed_intervals"] == [], corr    # 新场此刻时钟 1500，S3 未上屏
    # 新场里确实有这次更正
    assert [x["correction_no"] for x in service.list_corrections()] == ["NEW-1"]
    assert service.state_view()["clock_ms"] == 1500
    assert [c["cue_no"] for c in service.list_cues()] == ["1", "2", "3", "4", "5"]


# ------------------------------------------------------------------ 旧库迁移

_LEGACY_SCHEMA = """
CREATE TABLE runtime_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    clock_ms INTEGER NOT NULL DEFAULT 0,
    masked INTEGER NOT NULL DEFAULT 0,
    updated_seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE cue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cue_no TEXT NOT NULL UNIQUE,
    text TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    created_seq INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE cue_version (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cue_id INTEGER NOT NULL REFERENCES cue(id),
    version_no INTEGER NOT NULL,
    text TEXT NOT NULL,
    correction_no TEXT,
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (cue_id, version_no)
);
CREATE TABLE op_event (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    clock_ms INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE mask_interval (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_seq INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER,
    end_seq INTEGER
);
CREATE TABLE correction (
    correction_no TEXT PRIMARY KEY,
    cue_no TEXT NOT NULL,
    cue_id INTEGER NOT NULL,
    new_text TEXT NOT NULL,
    replaced_version_no INTEGER NOT NULL,
    replaced_text TEXT NOT NULL,
    new_version_no INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    clock_ms INTEGER NOT NULL,
    masked INTEGER NOT NULL,
    total_displayed_ms INTEGER NOT NULL DEFAULT 0,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE receipt_interval (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_no TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    UNIQUE (correction_no, ordinal)
);
"""


def test_legacy_database_is_migrated_in_place(tmp_path, monkeypatch):
    """旧版单场库（无 show_id）启动即迁移；字幕、时钟、回单全部保留可查。"""
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(_LEGACY_SCHEMA)
    conn.execute(
        "INSERT INTO runtime_state (id, clock_ms, masked, updated_seq) VALUES (1, 4000, 0, 4)"
    )
    conn.execute(
        "INSERT INTO cue (id, cue_no, text, start_ms, end_ms, created_seq) "
        "VALUES (1, 'L1', '旧句', 0, 8000, 1)"
    )
    conn.execute(
        "INSERT INTO cue_version (id, cue_id, version_no, text, correction_no, seq) "
        "VALUES (1, 1, 0, '旧句', NULL, 1)"
    )
    conn.execute(
        "INSERT INTO op_event (seq, kind, clock_ms, detail) "
        "VALUES (1, 'cue_create', 0, '{\"cue_no\": \"L1\", \"text\": \"旧句\", "
        "\"start_ms\": 0, \"end_ms\": 8000}')"
    )
    conn.execute(
        "INSERT INTO op_event (seq, kind, clock_ms, detail) "
        "VALUES (2, 'advance', 4000, '{\"from_ms\": 0, \"to_ms\": 4000}')"
    )
    receipt = {
        "correction_no": "LEGACY-1",
        "cue_no": "L1",
        "cue_id": 1,
        "replaced_version_no": 0,
        "replaced_text": "旧句",
        "new_version_no": 1,
        "new_text": "旧句改",
        "clock_ms_at_correction": 4000,
        "masked_at_correction": False,
        "displayed_intervals": [{"start_ms": 0, "end_ms": 4000}],
        "displayed_total_ms": 4000,
        "replayed": False,
    }
    conn.execute(
        "INSERT INTO cue_version (id, cue_id, version_no, text, correction_no, seq) "
        "VALUES (2, 1, 1, '旧句改', 'LEGACY-1', 3)"
    )
    conn.execute(
        "INSERT INTO op_event (seq, kind, clock_ms, detail) "
        "VALUES (3, 'correct', 4000, '{\"cue_no\": \"L1\", \"cue_id\": 1, "
        "\"correction_no\": \"LEGACY-1\", \"replaced_version_no\": 0, "
        "\"new_version_no\": 1, \"new_text\": \"旧句改\"}')"
    )
    conn.execute(
        "INSERT INTO correction VALUES ('LEGACY-1', 'L1', 1, '旧句改', 0, '旧句', 1, "
        "3, 4000, 0, 4000, ?, datetime('now','localtime'))",
        (json.dumps(receipt, ensure_ascii=False),),
    )
    conn.execute(
        "INSERT INTO receipt_interval (correction_no, ordinal, start_ms, end_ms) "
        "VALUES ('LEGACY-1', 0, 0, 4000)"
    )
    conn.commit()
    conn.close()

    from app import db as db_module

    monkeypatch.setattr(db_module, "DB_PATH", str(db_file))
    db_module.init_db()

    # 迁移后立即可查：原场成为 show 1，时钟与回单原样
    assert [c["cue_no"] for c in service.list_cues()] == ["L1"]
    state = service.state_view()
    assert state["clock_ms"] == 4000
    assert state["screen"]["cue"]["cue_no"] == "L1"
    assert service.get_correction("LEGACY-1")["displayed_intervals"] == [
        {"start_ms": 0, "end_ms": 4000}
    ]
    assert service.list_corrections()[0]["correction_no"] == "LEGACY-1"

    # 迁移幂等：再次 init 不重复建场、不改数据
    db_module.init_db()
    assert [c["cue_no"] for c in service.list_cues()] == ["L1"]
    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("SELECT COUNT(*) FROM show").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM receipt_interval WHERE correction_no='LEGACY-1'"
        ).fetchone()[0] == 1
    finally:
        conn.close()

    # 迁移后的旧场可直接延续播放 / 勘误
    service.advance_clock(6000)
    r = service.create_correction(
        CorrectionRequest(correction_no="LEGACY-2", cue_no="L1", new_text="旧句再改")
    )
    assert r["displayed_intervals"] == [{"start_ms": 4000, "end_ms": 6000}]
