"""业务操作：建条、推进、遮屏、恢复、更正（含幂等回单）、查询与演示种子。

所有写操作通过 ``write_tx`` 串行化并在单个 SQLite 事务内完成；只读接口用
``read_tx`` 的 ``BEGIN`` 快照，一次请求只会看到“完整的原场”或“完整的新场”。

换场（``POST /api/demo/seed``）的原子性：

1. 在**同一个** ``BEGIN IMMEDIATE`` 事务里新建 ``show(state='loading')``、
   把五条演示字幕及其 ``cue_create`` 事件写入**新场**、随后把旧场转
   ``archived``、把 ``runtime_state`` 切到新场（时钟 0、解除遮屏）；
2. 五条字幕备齐之前（事务未提交），并发的推进 / 更正 / 回单查询只会看到原场；
3. 任何一步失败（例如补录字幕与演示剧本某句区间相撞）→ **整个事务回滚**：
   新场与半成品字幕全部消失，原场仍是 active 场，时钟、遮屏、已落库的
   推进 / 更正 / 回单原样保留，可以继续播；
4. 提交成功则新场同时启用：屏幕上立刻是剧本第一句、时钟归零、旧场字幕与
   回单退出所有查询（仍以 archived 场完整留在库中）。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException

from . import timeline
from .db import WRITE_LOCK, connect, init_schema
from .schemas import CorrectionRequest, CueCreate


@contextmanager
def write_tx():
    """串行化写事务：进程锁 + BEGIN IMMEDIATE，异常回滚，结束关闭连接。"""
    with WRITE_LOCK:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


@contextmanager
def read_tx():
    """只读快照事务：同一请求内的多次查询看到同一版本的数据。"""
    conn = connect()
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def _state(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM runtime_state WHERE id = 1").fetchone()


def _active_show(conn: sqlite3.Connection) -> sqlite3.Row:
    state = _state(conn)
    show = conn.execute(
        "SELECT * FROM show WHERE id = ?", (int(state["active_show_id"] or 0),)
    ).fetchone()
    if show is None:
        raise HTTPException(status_code=500, detail="数据库缺少 active 场")
    return show


def _next_show_no(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute("SELECT COALESCE(MAX(show_no), 0) + 1 AS n FROM show").fetchone()["n"]
    )


def _cue_out(conn: sqlite3.Connection, cue: sqlite3.Row) -> dict:
    versions = [
        {
            "version_no": v["version_no"],
            "text": v["text"],
            "correction_no": v["correction_no"],
            "seq": v["seq"],
            "created_at": v["created_at"],
        }
        for v in conn.execute(
            "SELECT version_no, text, correction_no, seq, created_at "
            "FROM cue_version WHERE cue_id = ? ORDER BY version_no",
            (cue["id"],),
        ).fetchall()
    ]
    current = versions[-1]
    return {
        "cue_no": cue["cue_no"],
        "text": cue["text"],
        "start_ms": cue["start_ms"],
        "end_ms": cue["end_ms"],
        "current_version_no": current["version_no"],
        "current_text": current["text"],
        "versions": versions,
    }


def list_cues() -> list[dict]:
    with read_tx() as conn:
        show = _active_show(conn)
        cues = conn.execute(
            "SELECT * FROM cue WHERE show_id = ? ORDER BY start_ms, id",
            (show["id"],),
        ).fetchall()
        return [_cue_out(conn, c) for c in cues]


def get_cue(cue_no: str) -> dict:
    with read_tx() as conn:
        show = _active_show(conn)
        cue = conn.execute(
            "SELECT * FROM cue WHERE show_id = ? AND cue_no = ?",
            (show["id"], cue_no),
        ).fetchone()
        if cue is None:
            raise HTTPException(status_code=404, detail=f"字幕编号不存在: {cue_no}")
        return _cue_out(conn, cue)


def _insert_cue(
    conn: sqlite3.Connection, show_id: int, req: CueCreate, *, reserve: bool
) -> sqlite3.Row:
    """在指定场内插入一条字幕及其第 0 版；``reserve=False`` 供载入事务内部使用。"""
    cue_no = (req.cue_no or "").strip()
    if not cue_no:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM cue WHERE show_id = ?", (show_id,)
        ).fetchone()["c"]
        cue_no = f"C{count + 1}"
        while conn.execute(
            "SELECT 1 FROM cue WHERE show_id = ? AND cue_no = ?", (show_id, cue_no)
        ).fetchone():
            cue_no = f"C-{uuid4().hex[:8]}"
    elif conn.execute(
        "SELECT 1 FROM cue WHERE show_id = ? AND cue_no = ?", (show_id, cue_no)
    ).fetchone():
        raise HTTPException(status_code=409, detail=f"字幕编号已存在: {cue_no}")

    overlap = conn.execute(
        "SELECT cue_no, start_ms, end_ms FROM cue "
        "WHERE show_id = ? AND start_ms < ? AND end_ms > ? LIMIT 1",
        (show_id, req.end_ms, req.start_ms),
    ).fetchone()
    if overlap is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"区间与字幕 {overlap['cue_no']} "
                f"[{overlap['start_ms']}, {overlap['end_ms']}) 重叠；"
                "各条字幕区间必须互不重叠"
            ),
        )

    clock = int(_state(conn)["clock_ms"]) if reserve else 0
    seq = conn.execute(
        "INSERT INTO op_event (show_id, kind, clock_ms, detail) VALUES (?, 'cue_create', ?, ?)",
        (
            show_id,
            clock,
            json.dumps(
                {
                    "cue_no": cue_no,
                    "text": req.text,
                    "start_ms": req.start_ms,
                    "end_ms": req.end_ms,
                },
                ensure_ascii=False,
            ),
        ),
    ).lastrowid

    cue_id = conn.execute(
        "INSERT INTO cue (show_id, cue_no, text, start_ms, end_ms, created_seq) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (show_id, cue_no, req.text, req.start_ms, req.end_ms, seq),
    ).lastrowid
    conn.execute(
        "INSERT INTO cue_version (cue_id, version_no, text, correction_no, seq) "
        "VALUES (?, 0, ?, NULL, ?)",
        (cue_id, req.text, seq),
    )
    if reserve:
        conn.execute("UPDATE runtime_state SET updated_seq = ? WHERE id = 1", (seq,))
    return conn.execute("SELECT * FROM cue WHERE id = ?", (cue_id,)).fetchone()


def create_cue(req: CueCreate) -> dict:
    with write_tx() as conn:
        show = _active_show(conn)
        cue = _insert_cue(conn, int(show["id"]), req, reserve=True)
        return _cue_out(conn, cue)


def _crossed_cues(
    conn: sqlite3.Connection, show_id: int, old_ms: int, new_ms: int, masked: bool
) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM cue WHERE show_id = ? AND start_ms < ? AND end_ms > ? "
        "ORDER BY start_ms",
        (show_id, new_ms, old_ms),
    ).fetchall()
    result = []
    for cue in rows:
        version = conn.execute(
            "SELECT version_no, text FROM cue_version WHERE cue_id = ? "
            "ORDER BY version_no DESC LIMIT 1",
            (cue["id"],),
        ).fetchone()
        result.append(
            {
                "cue_no": cue["cue_no"],
                "start_ms": cue["start_ms"],
                "end_ms": cue["end_ms"],
                "overlap_start_ms": max(old_ms, cue["start_ms"]),
                "overlap_end_ms": min(new_ms, cue["end_ms"]),
                "version_no": version["version_no"],
                "text": version["text"],
                "visible": not masked,
            }
        )
    return result


def advance_clock(to_ms: int) -> dict:
    with write_tx() as conn:
        show = _active_show(conn)
        state = _state(conn)
        old_ms = int(state["clock_ms"])
        if to_ms < old_ms:
            raise HTTPException(
                status_code=400,
                detail=f"播出时钟只能从 0 向前推进：当前 {old_ms}ms，收到 {to_ms}ms",
            )

        if to_ms == old_ms:
            return {
                "clock_ms": old_ms,
                "previous_clock_ms": old_ms,
                "advanced_ms": 0,
                "masked": bool(state["masked"]),
                "crossed": [],
            }

        seq = conn.execute(
            "INSERT INTO op_event (show_id, kind, clock_ms, detail) "
            "VALUES (?, 'advance', ?, ?)",
            (
                show["id"],
                to_ms,
                json.dumps({"from_ms": old_ms, "to_ms": to_ms}, ensure_ascii=False),
            ),
        ).lastrowid
        conn.execute(
            "UPDATE runtime_state SET clock_ms = ?, updated_seq = ? WHERE id = 1",
            (to_ms, seq),
        )
        crossed = _crossed_cues(
            conn, int(show["id"]), old_ms, to_ms, bool(state["masked"])
        )
        return {
            "clock_ms": to_ms,
            "previous_clock_ms": old_ms,
            "advanced_ms": to_ms - old_ms,
            "masked": bool(state["masked"]),
            "crossed": crossed,
        }


def mask_screen() -> dict:
    with write_tx() as conn:
        show = _active_show(conn)
        state = _state(conn)
        clock = int(state["clock_ms"])
        if bool(state["masked"]):
            open_mask = conn.execute(
                "SELECT start_ms FROM mask_interval "
                "WHERE show_id = ? AND end_ms IS NULL ORDER BY id DESC LIMIT 1",
                (show["id"],),
            ).fetchone()
            return {
                "action": "already_masked",
                "changed": False,
                "clock_ms": clock,
                "masked": True,
                "mask_start_ms": open_mask["start_ms"] if open_mask else clock,
            }

        seq = conn.execute(
            "INSERT INTO op_event (show_id, kind, clock_ms, detail) "
            "VALUES (?, 'mask', ?, '{}')",
            (show["id"], clock),
        ).lastrowid
        conn.execute(
            "INSERT INTO mask_interval (show_id, start_seq, start_ms) VALUES (?, ?, ?)",
            (show["id"], seq, clock),
        )
        conn.execute(
            "UPDATE runtime_state SET masked = 1, updated_seq = ? WHERE id = 1",
            (seq,),
        )
        return {
            "action": "mask",
            "changed": True,
            "clock_ms": clock,
            "masked": True,
            "mask_start_ms": clock,
        }


def recover_screen() -> dict:
    with write_tx() as conn:
        show = _active_show(conn)
        state = _state(conn)
        clock = int(state["clock_ms"])
        if not bool(state["masked"]):
            return {
                "action": "already_visible",
                "changed": False,
                "clock_ms": clock,
                "masked": False,
                "mask_end_ms": None,
                "screen": {
                    "clock_ms": clock,
                    "masked": False,
                    "cue": timeline.current_screen(
                        conn, int(show["id"]), clock, False
                    ),
                },
            }

        seq = conn.execute(
            "INSERT INTO op_event (show_id, kind, clock_ms, detail) "
            "VALUES (?, 'recover', ?, '{}')",
            (show["id"], clock),
        ).lastrowid
        conn.execute(
            "UPDATE mask_interval SET end_ms = ?, end_seq = ? "
            "WHERE show_id = ? AND end_ms IS NULL",
            (clock, seq, show["id"]),
        )
        conn.execute(
            "UPDATE runtime_state SET masked = 0, updated_seq = ? WHERE id = 1",
            (seq,),
        )
        screen_cue = timeline.current_screen(conn, int(show["id"]), clock, False)
        return {
            "action": "recover",
            "changed": True,
            "clock_ms": clock,
            "masked": False,
            "mask_end_ms": clock,
            "screen": {"clock_ms": clock, "masked": False, "cue": screen_cue},
        }


def create_correction(req: CorrectionRequest) -> dict:
    correction_no = req.correction_no.strip()
    cue_no = req.cue_no.strip()
    new_text = req.new_text

    with write_tx() as conn:
        show = _active_show(conn)
        show_id = int(show["id"])

        existing = conn.execute(
            "SELECT * FROM correction WHERE show_id = ? AND correction_no = ?",
            (show_id, correction_no),
        ).fetchone()
        if existing is not None:
            # 幂等：同一更正号重报“原请求” → 原回单；内容不一致 → 409。
            if existing["cue_no"] != cue_no or existing["new_text"] != new_text:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"更正号 {correction_no} 已用于另一请求"
                        f"（原目标 {existing['cue_no']} / 原文本 "
                        f"{existing['new_text']!r}）；更正号不可复用"
                    ),
                )
            receipt = json.loads(existing["response_json"])
            receipt["replayed"] = True
            return receipt

        cue = conn.execute(
            "SELECT * FROM cue WHERE show_id = ? AND cue_no = ?", (show_id, cue_no)
        ).fetchone()
        if cue is None:
            raise HTTPException(
                status_code=404, detail=f"字幕编号不存在: {cue_no}"
            )

        replaced = conn.execute(
            "SELECT * FROM cue_version WHERE cue_id = ? ORDER BY version_no DESC LIMIT 1",
            (cue["id"],),
        ).fetchone()
        state = _state(conn)
        clock = int(state["clock_ms"])
        new_version_no = int(replaced["version_no"]) + 1

        # 先落更正事件拿到全局顺序号；回单重建以该 seq 为边界。
        seq = conn.execute(
            "INSERT INTO op_event (show_id, kind, clock_ms, detail) "
            "VALUES (?, 'correct', ?, ?)",
            (
                show_id,
                clock,
                json.dumps(
                    {
                        "cue_no": cue_no,
                        "cue_id": cue["id"],
                        "correction_no": correction_no,
                        "replaced_version_no": replaced["version_no"],
                        "new_version_no": new_version_no,
                        "new_text": new_text,
                    },
                    ensure_ascii=False,
                ),
            ),
        ).lastrowid

        intervals = timeline.displayed_intervals_for_version(
            conn, show_id, cue_no, int(replaced["version_no"]), int(seq)
        )
        total_ms = sum(i["end_ms"] - i["start_ms"] for i in intervals)

        receipt = {
            "correction_no": correction_no,
            "cue_no": cue_no,
            "cue_id": cue["id"],
            "replaced_version_no": int(replaced["version_no"]),
            "replaced_text": replaced["text"],
            "new_version_no": new_version_no,
            "new_text": new_text,
            "clock_ms_at_correction": clock,
            "masked_at_correction": bool(state["masked"]),
            "displayed_intervals": intervals,
            "displayed_total_ms": total_ms,
            "replayed": False,
        }

        # 改词与回单一起保存（同一事务）。
        conn.execute(
            """
            INSERT INTO correction (
                show_id, correction_no, cue_no, cue_id, new_text,
                replaced_version_no, replaced_text, new_version_no,
                seq, clock_ms, masked, total_displayed_ms, response_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                show_id,
                correction_no,
                cue_no,
                cue["id"],
                new_text,
                int(replaced["version_no"]),
                replaced["text"],
                new_version_no,
                seq,
                clock,
                1 if state["masked"] else 0,
                total_ms,
                json.dumps(receipt, ensure_ascii=False),
            ),
        )
        for ordinal, iv in enumerate(intervals):
            conn.execute(
                "INSERT INTO receipt_interval "
                "(show_id, correction_no, ordinal, start_ms, end_ms) "
                "VALUES (?, ?, ?, ?, ?)",
                (show_id, correction_no, ordinal, iv["start_ms"], iv["end_ms"]),
            )
        conn.execute(
            "INSERT INTO cue_version (cue_id, version_no, text, correction_no, seq) "
            "VALUES (?, ?, ?, ?, ?)",
            (cue["id"], new_version_no, new_text, correction_no, seq),
        )
        conn.execute(
            "UPDATE runtime_state SET updated_seq = ? WHERE id = 1", (seq,)
        )
        return receipt


def get_correction(correction_no: str) -> dict:
    with read_tx() as conn:
        show = _active_show(conn)
        row = conn.execute(
            "SELECT response_json FROM correction WHERE show_id = ? AND correction_no = ?",
            (show["id"], correction_no),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"更正号不存在: {correction_no}"
            )
        return json.loads(row["response_json"])


def list_corrections() -> list[dict]:
    with read_tx() as conn:
        show = _active_show(conn)
        rows = conn.execute(
            "SELECT response_json FROM correction WHERE show_id = ? ORDER BY seq, rowid",
            (show["id"],),
        ).fetchall()
        return [json.loads(r["response_json"]) for r in rows]


def state_view() -> dict:
    with read_tx() as conn:
        show = _active_show(conn)
        state = _state(conn)
        clock = int(state["clock_ms"])
        masked = bool(state["masked"])
        open_mask = conn.execute(
            "SELECT start_ms FROM mask_interval "
            "WHERE show_id = ? AND end_ms IS NULL ORDER BY id DESC LIMIT 1",
            (show["id"],),
        ).fetchone()
        screen_cue = timeline.current_screen(conn, int(show["id"]), clock, masked)
        return {
            "clock_ms": clock,
            "masked": masked,
            "current_seq": int(state["updated_seq"]),
            "open_mask": (
                {"start_ms": int(open_mask["start_ms"]), "end_ms": clock}
                if open_mask is not None
                else None
            ),
            "screen": {"clock_ms": clock, "masked": masked, "cue": screen_cue},
        }


def timeline_view() -> dict:
    with read_tx() as conn:
        show = _active_show(conn)
        state = _state(conn)
        return {
            "clock_ms": int(state["clock_ms"]),
            "masked": bool(state["masked"]),
            "pieces": timeline.build_timeline_pieces(conn, int(show["id"])),
        }


def reset_all() -> dict:
    from .db import reset_database

    reset_database()
    init_schema()
    return {"reset": True}


def seed_demo() -> dict:
    """原子换场：新建独立场并备齐 5 条演示字幕，一步提交；失败则原场原样续播。

    旧实现把“先重置全部数据、再逐条建字幕”拆成多个事务，中途撞车（例如另一位
    操作者补录的字幕与剧本某句区间重叠）会留下唯一一条“残场”字幕、原场回单
    也被清空，正是本次要修的问题。现在整个载入是单个事务，剧本在**独立的新场**
    里建条（不与旧场字幕做区间校验）：提交前原场仍是 active 场，提交后新场同时
    启用（时钟 0、解除遮屏、屏幕立刻是剧本第一句），旧场数据以 archived 场留在
    库中但退出查询；任何一步失败都整笔回滚，原场继续播。

    返回里的 ``switched`` 为 True 表示“当前视图已整体切到新剧本”，``reset``
    仅为兼容旧响应保留、语义同 ``switched``（并非物理清空旧场数据）。
    """
    from .seed import DEMO_CORRECTION_NO, DEMO_CUE_NO, DEMO_CUES

    with write_tx() as conn:
        show_id = conn.execute(
            "INSERT INTO show (show_no, state, created_seq) VALUES (?, 'loading', 0)",
            (_next_show_no(conn),),
        ).lastrowid
        seeded = [
            _cue_out(conn, _insert_cue(conn, int(show_id), CueCreate(**cue), reserve=False))
            for cue in DEMO_CUES
        ]

        last_seq = int(
            conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS s FROM op_event WHERE show_id = ?",
                (show_id,),
            ).fetchone()["s"]
        )
        conn.execute(
            "UPDATE show SET state = 'archived' WHERE state = 'active'"
        )
        conn.execute(
            "UPDATE show SET state = 'active', activated_seq = ?, "
            "activated_at = datetime('now','localtime') WHERE id = ?",
            (last_seq, show_id),
        )
        # 换场提交的同一刻：时钟归零、解除遮屏——旧场字幕与回单也在此退出查询。
        conn.execute(
            "UPDATE runtime_state SET active_show_id = ?, clock_ms = 0, masked = 0, "
            "updated_seq = ? WHERE id = 1",
            (show_id, last_seq),
        )
        return {
            "reset": True,
            "switched": True,
            "seeded": seeded,
            "demo_correction_no": DEMO_CORRECTION_NO,
            "demo_cue_no": DEMO_CUE_NO,
        }
