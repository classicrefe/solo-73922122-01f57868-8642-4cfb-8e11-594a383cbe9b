"""语义自测：逐条对应任务要求。

运行：``.venv/bin/pytest -q`` 或 ``pytest -q``。
"""
from __future__ import annotations

import sqlite3

import pytest


def seed_demo(client) -> dict:
    r = client.post("/api/demo/seed")
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data["seeded"]) == 5
    return data


# ---------------------------------------------------------------- 基础与文档

def test_health_docs_and_root(client):
    assert client.get("/api/health").status_code == 200
    docs = client.get("/docs")
    assert docs.status_code == 200 and "swagger" in docs.text.lower()
    spec = client.get("/openapi.json").json()
    for path in (
        "/api/cues",
        "/api/clock/advance",
        "/api/mask",
        "/api/recover",
        "/api/corrections",
        "/api/demo/seed",
        "/api/timeline",
    ):
        assert path in spec["paths"], path
    root = client.get("/", follow_redirects=False)
    assert root.status_code == 307
    assert root.headers["location"] == "/docs"


# ---------------------------------------------------------------- 字幕条约束

def test_cue_create_validation_and_non_overlap(client):
    r = client.post(
        "/api/cues",
        json={"cue_no": "1", "text": "第一句", "start_ms": 0, "end_ms": 4000},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["current_version_no"] == 0
    assert body["versions"][0]["correction_no"] is None

    # 左闭右开：端点相接不算重叠
    r = client.post(
        "/api/cues",
        json={"cue_no": "2", "text": "第二句", "start_ms": 4000, "end_ms": 8000},
    )
    assert r.status_code == 201, r.text

    # 真正重叠 -> 409
    r = client.post(
        "/api/cues",
        json={"cue_no": "X", "text": "重叠", "start_ms": 3000, "end_ms": 5000},
    )
    assert r.status_code == 409
    assert "1" in r.json()["detail"]

    # 区间非法 -> 422
    r = client.post(
        "/api/cues",
        json={"cue_no": "Y", "text": "零长度", "start_ms": 10, "end_ms": 10},
    )
    assert r.status_code == 422

    # 编号唯一 -> 409
    r = client.post(
        "/api/cues",
        json={"cue_no": "1", "text": "重复编号", "start_ms": 9000, "end_ms": 10000},
    )
    assert r.status_code == 409

    # 省略编号自动生成
    r = client.post(
        "/api/cues", json={"text": "自动编号", "start_ms": 9000, "end_ms": 10000}
    )
    assert r.status_code == 201
    assert r.json()["cue_no"].startswith("C")


# ---------------------------------------------------------------- 时钟推进

def test_advance_crosses_multiple_cues_and_only_forward(client):
    seed_demo(client)
    r = client.post("/api/clock/advance", json={"to_ms": 12000})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["clock_ms"] == 12000
    assert body["previous_clock_ms"] == 0
    assert body["advanced_ms"] == 12000
    crossed_nos = [c["cue_no"] for c in body["crossed"]]
    assert crossed_nos == ["1", "2", "3"]
    cue3 = next(c for c in body["crossed"] if c["cue_no"] == "3")
    assert cue3["overlap_start_ms"] == 8000
    assert cue3["overlap_end_ms"] == 12000
    assert cue3["version_no"] == 0

    # 回退被拒绝
    r = client.post("/api/clock/advance", json={"to_ms": 1000})
    assert r.status_code == 400

    # 原地推进是 no-op
    r = client.post("/api/clock/advance", json={"to_ms": 12000})
    assert r.status_code == 200 and r.json()["advanced_ms"] == 0


# ---------------------------------------------------------------- 遮屏跨句 + 恢复

def test_mask_across_sentences_then_recover_shows_current_cue(client):
    seed_demo(client)

    client.post("/api/clock/advance", json={"to_ms": 2000})

    r = client.post("/api/mask")
    assert r.status_code == 200
    mask = r.json()
    assert mask["changed"] is True and mask["mask_start_ms"] == 2000

    state = client.get("/api/state").json()
    assert state["masked"] is True
    assert state["screen"]["cue"] is None
    assert state["open_mask"] == {"start_ms": 2000, "end_ms": 2000}

    # 遮屏期间时钟照走，一次跨越多句
    r = client.post("/api/clock/advance", json={"to_ms": 12000})
    adv = r.json()
    assert adv["masked"] is True
    assert [c["cue_no"] for c in adv["crossed"]] == ["1", "2", "3"]
    assert all(c["visible"] is False for c in adv["crossed"])

    # 重复遮屏幂等
    again = client.post("/api/mask").json()
    assert again["changed"] is False

    # 恢复：按当前时刻 12000ms 命中 S3 [8000,14000)，显示第 0 版原文
    r = client.post("/api/recover")
    rec = r.json()
    assert rec["changed"] is True and rec["masked"] is False
    assert rec["mask_end_ms"] == 12000
    cue = rec["screen"]["cue"]
    assert cue is not None
    assert cue["cue_no"] == "3"
    assert cue["version_no"] == 0
    assert "李教授" in cue["text"]

    # 重复恢复幂等
    rec2 = client.post("/api/recover").json()
    assert rec2["changed"] is False
    assert rec2["screen"]["cue"]["cue_no"] == "3"


def test_long_mask_recorded_as_range_not_per_ms(client, monkeypatch, tmp_path):
    seed_demo(client)
    client.post("/api/mask")  # @0
    client.post("/api/clock/advance", json={"to_ms": 1_000_000})
    client.post("/api/recover")  # @1_000_000

    timeline = client.get("/api/timeline").json()
    masked_pieces = [
        {k: p[k] for k in ("kind", "start_ms", "end_ms")}
        for p in timeline["pieces"]
        if p["kind"] == "masked"
    ]
    assert masked_pieces == [
        {"kind": "masked", "start_ms": 0, "end_ms": 1_000_000}
    ]

    # 数据库里遮屏区间只有一行范围记录
    from app.db import DB_PATH

    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT start_ms, end_ms FROM mask_interval"
        ).fetchall()
        assert rows == [(0, 1_000_000)]
        # 操作日志只有 5 条建条 + mask/advance/recover，没有逐毫秒记录
        assert conn.execute("SELECT COUNT(*) FROM op_event").fetchone()[0] == 8
    finally:
        conn.close()


# ---------------------------------------------------------------- 回单核心

def test_receipt_demo_mask_crossing_then_correct_after_recover(client):
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 2000})
    client.post("/api/mask")
    client.post("/api/clock/advance", json={"to_ms": 12000})
    client.post("/api/recover")
    client.post("/api/clock/advance", json={"to_ms": 13000})

    r = client.post(
        "/api/corrections",
        json={
            "correction_no": "CORR-DEMO-001",
            "cue_no": "3",
            "new_text": "下面有请王教授上台发言。",
        },
    )
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["replayed"] is False
    assert receipt["cue_no"] == "3"
    assert receipt["replaced_version_no"] == 0
    assert receipt["new_version_no"] == 1
    assert "李教授" in receipt["replaced_text"]
    assert receipt["clock_ms_at_correction"] == 13000
    assert receipt["masked_at_correction"] is False
    # 遮屏跨越的 [8000,12000) 不计入；恢复后实际显示 [12000,13000)
    assert receipt["displayed_intervals"] == [
        {"start_ms": 12000, "end_ms": 13000}
    ]
    assert receipt["displayed_total_ms"] == 1000

    # 时间轴里能看到同一段 S3 v0 实际上屏片段与遮屏段
    tl = client.get("/api/timeline").json()
    assert any(
        p["kind"] == "cue"
        and p["cue_no"] == "3"
        and p["version_no"] == 0
        and p["start_ms"] == 12000
        and p["end_ms"] == 13000
        for p in tl["pieces"]
    )
    assert any(
        p["kind"] == "masked" and p["start_ms"] == 2000 and p["end_ms"] == 12000
        for p in tl["pieces"]
    )

    # 当前屏幕已是新版本（改词只影响往后）
    state = client.get("/api/state").json()
    assert state["screen"]["cue"]["cue_no"] == "3"
    assert state["screen"]["cue"]["version_no"] == 1
    assert "王教授" in state["screen"]["cue"]["text"]


def test_correction_never_displayed_gives_empty_receipt(client):
    seed_demo(client)
    # 时钟停在 0，字幕 5 的区间 [20000,24000) 从未被推进覆盖
    r = client.post(
        "/api/corrections",
        json={
            "correction_no": "CORR-EMPTY-1",
            "cue_no": "5",
            "new_text": "明天上午九点另有一场访谈。",
        },
    )
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["displayed_intervals"] == []
    assert receipt["displayed_total_ms"] == 0
    assert receipt["replaced_version_no"] == 0
    assert receipt["new_version_no"] == 1


def test_display_split_by_mask_yields_multiple_intervals(client):
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "错词句子", "start_ms": 0, "end_ms": 10000},
    )
    client.post("/api/clock/advance", json={"to_ms": 2000})
    client.post("/api/mask")  # @2000
    client.post("/api/clock/advance", json={"to_ms": 4000})  # 遮屏 [2000,4000)
    client.post("/api/recover")  # @4000
    client.post("/api/clock/advance", json={"to_ms": 6000})  # 恢复后 [4000,6000)
    r = client.post(
        "/api/corrections",
        json={"correction_no": "CORR-SPLIT", "cue_no": "A", "new_text": "正确句子"},
    )
    assert r.status_code == 201
    assert r.json()["displayed_intervals"] == [
        {"start_ms": 0, "end_ms": 2000},
        {"start_ms": 4000, "end_ms": 6000},
    ]


def test_order_effects_persistence_sequence_correction_while_masked(client):
    client.post(
        "/api/cues",
        json={"cue_no": "A", "text": "旧词", "start_ms": 0, "end_ms": 10000},
    )
    client.post("/api/clock/advance", json={"to_ms": 5000})
    client.post("/api/mask")  # @5000
    # 遮屏中更正：被替换 v0 只显示过 [0,5000)
    r1 = client.post(
        "/api/corrections",
        json={"correction_no": "C1", "cue_no": "A", "new_text": "新词"},
    )
    assert r1.status_code == 201
    assert r1.json()["displayed_intervals"] == [{"start_ms": 0, "end_ms": 5000}]
    assert r1.json()["masked_at_correction"] is True

    # 恢复后按当前时刻显示的是更正后的最新版本
    rec = client.post("/api/recover").json()
    assert rec["screen"]["cue"]["version_no"] == 1
    assert rec["screen"]["cue"]["text"] == "新词"

    client.post("/api/clock/advance", json={"to_ms": 6000})
    r2 = client.post(
        "/api/corrections",
        json={"correction_no": "C2", "cue_no": "A", "new_text": "更新词"},
    )
    assert r2.status_code == 201
    # v1 只在恢复后的 [5000,6000) 显示过
    assert r2.json()["replaced_version_no"] == 1
    assert r2.json()["displayed_intervals"] == [{"start_ms": 5000, "end_ms": 6000}]


# ---------------------------------------------------------------- 幂等与版本

def test_idempotent_replay_returns_original_receipt(client):
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 5000})
    payload = {
        "correction_no": "CORR-IDEM",
        "cue_no": "1",
        "new_text": "各位观众晚上好（修订）",
    }
    first = client.post("/api/corrections", json=payload)
    assert first.status_code == 201
    first_json = first.json()

    second = client.post("/api/corrections", json=payload)
    assert second.status_code == 200
    assert second.headers.get("x-idempotent-replay") == "1"
    second_json = second.json()
    assert second_json["replayed"] is True
    # 原回单内容（区间/版本/总时长）完全一致
    for key in (
        "correction_no",
        "cue_no",
        "replaced_version_no",
        "new_version_no",
        "displayed_intervals",
        "displayed_total_ms",
        "replaced_text",
        "new_text",
    ):
        assert second_json[key] == first_json[key]

    # 只产生了一个新版本、一条回单
    cue = client.get("/api/cues/1").json()
    assert len(cue["versions"]) == 2
    receipts = client.get("/api/corrections").json()
    assert [r["correction_no"] for r in receipts] == ["CORR-IDEM"]

    # GET 取回的是落库原回单（replayed 标记保持 false）
    fetched = client.get("/api/corrections/CORR-IDEM").json()
    assert fetched["replayed"] is False
    assert fetched["displayed_intervals"] == first_json["displayed_intervals"]

    # 同更正号换内容 -> 409，且不产生新版本
    conflict = client.post(
        "/api/corrections",
        json={
            "correction_no": "CORR-IDEM",
            "cue_no": "1",
            "new_text": "完全不同的内容",
        },
    )
    assert conflict.status_code == 409
    cue = client.get("/api/cues/1").json()
    assert len(cue["versions"]) == 2


def test_revert_to_old_text_creates_new_version(client):
    client.post(
        "/api/cues",
        json={"cue_no": "R", "text": "错词A", "start_ms": 0, "end_ms": 20000},
    )
    client.post("/api/clock/advance", json={"to_ms": 1000})
    r1 = client.post(
        "/api/corrections",
        json={"correction_no": "R1", "cue_no": "R", "new_text": "对词B"},
    )
    assert r1.json()["new_version_no"] == 1
    assert r1.json()["displayed_intervals"] == [{"start_ms": 0, "end_ms": 1000}]

    client.post("/api/clock/advance", json={"to_ms": 2000})
    # 改回与 v0 完全相同的文字，仍是新一版
    r2 = client.post(
        "/api/corrections",
        json={"correction_no": "R2", "cue_no": "R", "new_text": "错词A"},
    )
    assert r2.status_code == 201
    body = r2.json()
    assert body["new_version_no"] == 2
    assert body["replaced_version_no"] == 1
    assert body["replaced_text"] == "对词B"
    assert body["displayed_intervals"] == [{"start_ms": 1000, "end_ms": 2000}]

    cue = client.get("/api/cues/R").json()
    assert [v["version_no"] for v in cue["versions"]] == [0, 1, 2]
    assert cue["versions"][0]["text"] == cue["versions"][2]["text"] == "错词A"
    assert cue["versions"][2]["correction_no"] == "R2"
    assert cue["current_version_no"] == 2


def test_unknown_cue_correction_404_and_nothing_saved(client):
    r = client.post(
        "/api/corrections",
        json={"correction_no": "NOPE", "cue_no": "MISSING", "new_text": "x"},
    )
    assert r.status_code == 404
    assert client.get("/api/corrections").json() == []


# ---------------------------------------------------------------- 持久化

def test_receipt_persisted_in_sqlite_across_requests(client, monkeypatch, tmp_path):
    db_file = tmp_path / "restart.db"
    monkeypatch.setattr("app.db.DB_PATH", str(db_file))
    from app.db import init_db

    init_db()

    assert client.post(
        "/api/cues",
        json={"cue_no": "P", "text": "持久句", "start_ms": 0, "end_ms": 10000},
    ).status_code == 201
    client.post("/api/clock/advance", json={"to_ms": 3000})
    r = client.post(
        "/api/corrections",
        json={"correction_no": "P-1", "cue_no": "P", "new_text": "持久句改"},
    )
    assert r.status_code == 201

    # 直接打开 SQLite 文件核对落库内容（模拟进程重启后文件仍在）
    conn = sqlite3.connect(db_file)
    try:
        assert conn.execute("SELECT clock_ms FROM runtime_state").fetchone()[0] == 3000
        assert conn.execute("SELECT COUNT(*) FROM correction").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM cue_version").fetchone()[0] == 2
        assert conn.execute(
            "SELECT start_ms, end_ms FROM receipt_interval"
        ).fetchall() == [(0, 3000)]
    finally:
        conn.close()

    # 新的请求处理（每请求新连接）仍能取回原回单
    fetched = client.get("/api/corrections/P-1")
    assert fetched.status_code == 200
    assert fetched.json()["displayed_intervals"] == [{"start_ms": 0, "end_ms": 3000}]


def test_correction_and_receipt_committed_together(client):
    """回单区间表与 correction 主表、新版本在同一事务可见。"""
    seed_demo(client)
    client.post("/api/clock/advance", json={"to_ms": 500})
    client.post(
        "/api/corrections",
        json={"correction_no": "T-1", "cue_no": "1", "new_text": "x"},
    )
    from app.db import DB_PATH

    conn = sqlite3.connect(DB_PATH)
    try:
        main = conn.execute(
            "SELECT correction_no, new_version_no, total_displayed_ms, response_json "
            "FROM correction WHERE correction_no='T-1'"
        ).fetchone()
        assert main is not None
        ivs = conn.execute(
            "SELECT start_ms, end_ms FROM receipt_interval "
            "WHERE correction_no='T-1' ORDER BY ordinal"
        ).fetchall()
        assert ivs == [(0, 500)]
        assert conn.execute(
            "SELECT version_no, correction_no FROM cue_version "
            "WHERE cue_id=(SELECT id FROM cue WHERE cue_no='1') ORDER BY version_no"
        ).fetchall() == [(0, None), (1, "T-1")]
    finally:
        conn.close()
