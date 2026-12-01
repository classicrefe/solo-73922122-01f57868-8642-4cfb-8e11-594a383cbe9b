"""SQLite 持久层：表结构、连接、写串行化、按“场”隔离与旧库迁移。

数据模型的核心是**场（show）**：每次载入演示剧本都会在同一个事务里新建一个
“新场”，等五条字幕备齐后才一次性启用；在此之前原场仍是 active 场，查询与
推进/更正都针对原场。字段说明：

* ``show.state``：``loading``（事务内备料）→ ``active``（当前场）→ ``archived``（旧场）。
  载入事务一旦回滚，``loading`` 行随事务一起消失；提交后旧场才转 archived。
* ``runtime_state`` 只描述**当前 active 场**的时钟 / 遮屏 / 最近操作序号。
* ``cue`` / ``op_event`` / ``mask_interval`` / ``correction`` / ``receipt_interval``
  都带 ``show_id``，因此旧场字幕与回单仍完整保留在库中，但所有面向用户的查询
  只按 active 场过滤——换场提交的那一刻，旧场数据“退出查询”。
* 写操作仍由 ``write_tx()`` 串行化（进程锁 + ``BEGIN IMMEDIATE``）；只读接口用
  ``read_tx()`` 的 ``BEGIN`` 快照事务，保证一次请求只会看到“完整的原场”或
  “完整的新场”，不会读到换场中间态。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

#: 数据库文件路径；可用环境变量 ``DB_PATH`` 覆盖（容器内为 /data/subtitles.db）。
DB_PATH: str = os.environ.get(
    "DB_PATH",
    str(Path(__file__).resolve().parent.parent / "data" / "subtitles.db"),
)

#: 进程内写锁。单进程 uvicorn 下把所有写事务串行化，与 SQLite 的写锁双重保险。
WRITE_LOCK = threading.RLock()


SCHEMA_STATEMENTS: tuple[str, ...] = (
    # ---- 场次：一次载入 = 一个 show；同一时刻最多一个 active ----
    """
    CREATE TABLE IF NOT EXISTS show (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        show_no       INTEGER NOT NULL UNIQUE,             -- 场次号，从 1 递增
        state         TEXT NOT NULL DEFAULT 'active'
                      CHECK (state IN ('loading', 'active', 'archived')),
        created_seq   INTEGER NOT NULL DEFAULT 0,          -- 建场时首个操作序号
        activated_seq INTEGER,                             -- 启用（换场）时最后操作序号
        created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        activated_at  TEXT
    )
    """,
    # ---- 运行时状态：永远指向 active 场 ----
    """
    CREATE TABLE IF NOT EXISTS runtime_state (
        id             INTEGER PRIMARY KEY CHECK (id = 1),
        active_show_id INTEGER REFERENCES show(id),        -- 当前启用场
        clock_ms       INTEGER NOT NULL DEFAULT 0,         -- 播出时钟（毫秒，从 0 单调前进）
        masked         INTEGER NOT NULL DEFAULT 0,         -- 0=正常显示 1=遮屏
        updated_seq    INTEGER NOT NULL DEFAULT 0
    )
    """,
    # ---- 字幕条：按场隔离，不同场可使用相同编号 ----
    """
    CREATE TABLE IF NOT EXISTS cue (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        show_id     INTEGER NOT NULL REFERENCES show(id),
        cue_no      TEXT NOT NULL,                         -- 场内字幕编号
        text        TEXT NOT NULL,                         -- 原文（第 0 版文本）
        start_ms    INTEGER NOT NULL CHECK (start_ms >= 0),
        end_ms      INTEGER NOT NULL CHECK (end_ms > start_ms),  -- 左闭右开 [start, end)
        created_seq INTEGER NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        UNIQUE (show_id, cue_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cue_version (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        cue_id        INTEGER NOT NULL REFERENCES cue(id),
        version_no    INTEGER NOT NULL,                    -- 同一句内从 0 递增；改回旧词也 +1
        text          TEXT NOT NULL,
        correction_no TEXT,                                -- 产生该版本的更正号；v0 为 NULL
        seq           INTEGER NOT NULL,                    -- 落库顺序号（op_event.seq）
        created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        UNIQUE (cue_id, version_no)
    )
    """,
    # ---- 全局操作日志：推进 / 遮屏 / 恢复 / 更正 / 建条，按 seq 顺序生效 ----
    """
    CREATE TABLE IF NOT EXISTS op_event (
        seq        INTEGER PRIMARY KEY AUTOINCREMENT,
        show_id    INTEGER NOT NULL REFERENCES show(id),   -- 事件所属场
        kind       TEXT NOT NULL,                          -- cue_create|advance|mask|recover|correct
        clock_ms   INTEGER NOT NULL,                       -- 落库时刻盖上的播出时钟
        detail     TEXT NOT NULL DEFAULT '{}',             -- JSON 细节
        created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
    )
    """,
    # ---- 遮屏区间（时钟轴上的范围，长遮屏只存起止，不逐毫秒记录）----
    """
    CREATE TABLE IF NOT EXISTS mask_interval (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        show_id    INTEGER NOT NULL REFERENCES show(id),
        start_seq  INTEGER NOT NULL REFERENCES op_event(seq),
        start_ms   INTEGER NOT NULL,
        end_ms     INTEGER,                                -- NULL 表示当前仍在遮屏
        end_seq    INTEGER REFERENCES op_event(seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS correction (
        show_id                 INTEGER NOT NULL REFERENCES show(id),
        correction_no           TEXT NOT NULL,             -- 场内更正号（幂等键）
        cue_no                  TEXT NOT NULL,
        cue_id                  INTEGER NOT NULL REFERENCES cue(id),
        new_text                TEXT NOT NULL,
        replaced_version_no     INTEGER NOT NULL,          -- 被替换版本号
        replaced_text           TEXT NOT NULL,             -- 被替换版本的文本（错词所在版本）
        new_version_no          INTEGER NOT NULL,
        seq                     INTEGER NOT NULL,
        clock_ms                INTEGER NOT NULL,
        masked                  INTEGER NOT NULL,
        total_displayed_ms      INTEGER NOT NULL DEFAULT 0,
        response_json           TEXT NOT NULL,             -- 原回单完整快照，重报时原样返回
        created_at              TEXT NOT NULL DEFAULT (datetime('now','localtime')),
        PRIMARY KEY (show_id, correction_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS receipt_interval (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        show_id       INTEGER NOT NULL,
        correction_no TEXT NOT NULL,
        ordinal       INTEGER NOT NULL,
        start_ms      INTEGER NOT NULL,
        end_ms        INTEGER NOT NULL,
        UNIQUE (show_id, correction_no, ordinal),
        FOREIGN KEY (show_id, correction_no)
            REFERENCES correction(show_id, correction_no)
    )
    """,
    # ---- 索引 ----
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_show_one_active ON show(state) WHERE state = 'active'",
    "CREATE INDEX IF NOT EXISTS idx_show_no            ON show(show_no)",
    "CREATE INDEX IF NOT EXISTS idx_cue_show_interval  ON cue(show_id, start_ms, end_ms)",
    "CREATE INDEX IF NOT EXISTS idx_version_cue        ON cue_version(cue_id, version_no)",
    "CREATE INDEX IF NOT EXISTS idx_op_show_seq        ON op_event(show_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_mask_show_open     ON mask_interval(show_id, end_ms)",
    "CREATE INDEX IF NOT EXISTS idx_receipt_show       ON receipt_interval(show_id, correction_no, ordinal)",
)


def connect() -> sqlite3.Connection:
    """打开一个新连接（行工厂为 Row，开启外键与忙等待）。"""
    path = DB_PATH
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _is_legacy_schema(conn: sqlite3.Connection) -> bool:
    """旧库（单场、cue 无 show_id）需要迁移；新库或空库返回 False。"""
    if not _table_exists(conn, "cue"):
        return False
    cols = {row[1] for row in conn.execute("PRAGMA table_info(cue)").fetchall()}
    return "show_id" not in cols


def _create_schema(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA_STATEMENTS:
        conn.execute(statement)


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """把旧版单场库整体迁移为 “show 1”：数据（含回单）全部保留。

    在同一个 SQLite 事务里读取旧表、重建新表、回填数据；失败则整体回滚，
    旧库保持原样。旧库所有字幕/事件/回单归入第 1 场（active）。
    """
    if not _is_legacy_schema(conn):
        return

    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        cues = conn.execute(
            "SELECT id, cue_no, text, start_ms, end_ms, created_seq, created_at FROM cue"
        ).fetchall()
        versions = conn.execute(
            "SELECT id, cue_id, version_no, text, correction_no, seq, created_at "
            "FROM cue_version"
        ).fetchall()
        events = conn.execute(
            "SELECT seq, kind, clock_ms, detail, created_at FROM op_event"
        ).fetchall()
        masks = conn.execute(
            "SELECT id, start_seq, start_ms, end_ms, end_seq FROM mask_interval"
        ).fetchall()
        corrections = conn.execute(
            "SELECT correction_no, cue_no, cue_id, new_text, replaced_version_no, "
            "replaced_text, new_version_no, seq, clock_ms, masked, total_displayed_ms, "
            "response_json, created_at FROM correction"
        ).fetchall()
        intervals = conn.execute(
            "SELECT id, correction_no, ordinal, start_ms, end_ms FROM receipt_interval"
        ).fetchall()
        legacy_state = conn.execute(
            "SELECT clock_ms, masked, updated_seq FROM runtime_state WHERE id = 1"
        ).fetchone()

        for table in (
            "receipt_interval",
            "correction",
            "mask_interval",
            "op_event",
            "cue_version",
            "cue",
            "runtime_state",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute("DROP TABLE IF EXISTS show")
        # sqlite_sequence 是内部表，不能 DROP，只能清空。
        if _table_exists(conn, "sqlite_sequence"):
            conn.execute("DELETE FROM sqlite_sequence")

        _create_schema(conn)

        first_seq = min((int(c["created_seq"]) for c in cues), default=0)
        last_seq = max((int(e["seq"]) for e in events), default=0)
        conn.execute(
            "INSERT INTO show (id, show_no, state, created_seq, activated_seq, activated_at) "
            "VALUES (1, 1, 'active', ?, ?, datetime('now','localtime'))",
            (first_seq, last_seq),
        )
        for c in cues:
            conn.execute(
                "INSERT INTO cue (id, show_id, cue_no, text, start_ms, end_ms, created_seq, created_at) "
                "VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
                (
                    int(c["id"]), c["cue_no"], c["text"], int(c["start_ms"]),
                    int(c["end_ms"]), int(c["created_seq"]), c["created_at"],
                ),
            )
        for v in versions:
            conn.execute(
                "INSERT INTO cue_version (id, cue_id, version_no, text, correction_no, seq, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    int(v["id"]), int(v["cue_id"]), int(v["version_no"]), v["text"],
                    v["correction_no"], int(v["seq"]), v["created_at"],
                ),
            )
        for e in events:
            conn.execute(
                "INSERT INTO op_event (seq, show_id, kind, clock_ms, detail, created_at) "
                "VALUES (?, 1, ?, ?, ?, ?)",
                (
                    int(e["seq"]), e["kind"], int(e["clock_ms"]), e["detail"],
                    e["created_at"],
                ),
            )
        for m in masks:
            conn.execute(
                "INSERT INTO mask_interval (id, show_id, start_seq, start_ms, end_ms, end_seq) "
                "VALUES (?, 1, ?, ?, ?, ?)",
                (
                    int(m["id"]), int(m["start_seq"]), int(m["start_ms"]),
                    None if m["end_ms"] is None else int(m["end_ms"]),
                    None if m["end_seq"] is None else int(m["end_seq"]),
                ),
            )
        for x in corrections:
            conn.execute(
                "INSERT INTO correction (show_id, correction_no, cue_no, cue_id, new_text, "
                "replaced_version_no, replaced_text, new_version_no, seq, clock_ms, masked, "
                "total_displayed_ms, response_json, created_at) "
                "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    x["correction_no"], x["cue_no"], int(x["cue_id"]), x["new_text"],
                    int(x["replaced_version_no"]), x["replaced_text"],
                    int(x["new_version_no"]), int(x["seq"]), int(x["clock_ms"]),
                    int(x["masked"]), int(x["total_displayed_ms"]), x["response_json"],
                    x["created_at"],
                ),
            )
        for iv in intervals:
            conn.execute(
                "INSERT INTO receipt_interval (id, show_id, correction_no, ordinal, start_ms, end_ms) "
                "VALUES (?, 1, ?, ?, ?, ?)",
                (
                    int(iv["id"]), iv["correction_no"], int(iv["ordinal"]),
                    int(iv["start_ms"]), int(iv["end_ms"]),
                ),
            )
        clock_ms = int(legacy_state["clock_ms"]) if legacy_state else 0
        masked = int(legacy_state["masked"]) if legacy_state else 0
        updated_seq = int(legacy_state["updated_seq"]) if legacy_state else last_seq
        conn.execute(
            "INSERT INTO runtime_state (id, active_show_id, clock_ms, masked, updated_seq) "
            "VALUES (1, 1, ?, ?, ?)",
            (clock_ms, masked, updated_seq),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def _ensure_active_show(conn: sqlite3.Connection) -> None:
    """保证 runtime_state 指向一个真实存在的 active 场；空库自动建第 1 场。"""
    state = conn.execute("SELECT * FROM runtime_state WHERE id = 1").fetchone()
    if state is None:
        conn.execute(
            "INSERT INTO runtime_state (id, active_show_id, clock_ms, masked, updated_seq) "
            "VALUES (1, NULL, 0, 0, 0)"
        )
        state = conn.execute("SELECT * FROM runtime_state WHERE id = 1").fetchone()

    show = None
    if state["active_show_id"] is not None:
        show = conn.execute(
            "SELECT * FROM show WHERE id = ?", (int(state["active_show_id"]),)
        ).fetchone()
    if show is not None:
        return

    # 指针失效但库里还有一个 active 场（例如异常退出留下的状态）：认领它，
    # 不能再建第二个 active（idx_show_one_active 是部分唯一索引）。
    existing_active = conn.execute(
        "SELECT * FROM show WHERE state = 'active' ORDER BY id LIMIT 1"
    ).fetchone()
    if existing_active is not None:
        conn.execute(
            "UPDATE runtime_state SET active_show_id = ? WHERE id = 1",
            (int(existing_active["id"]),),
        )
        return

    next_no = conn.execute(
        "SELECT COALESCE(MAX(show_no), 0) + 1 AS n FROM show"
    ).fetchone()["n"]
    show_id = conn.execute(
        "INSERT INTO show (show_no, state, created_seq, activated_seq, activated_at) "
        "VALUES (?, 'active', 0, 0, datetime('now','localtime'))",
        (int(next_no),),
    ).lastrowid
    conn.execute(
        "UPDATE runtime_state SET active_show_id = ? WHERE id = 1", (show_id,)
    )


def init_schema(conn: sqlite3.Connection | None = None) -> None:
    """建表并写入唯一的运行时状态行；旧版单场库先行迁移。可对已有连接调用。"""
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        _migrate_legacy(conn)
        _create_schema(conn)
        _ensure_active_show(conn)
        conn.commit()
    finally:
        if own:
            conn.close()


def init_db() -> None:
    """应用启动时调用：确保数据库、表与 active 场就绪。"""
    init_schema()


def reset_database() -> None:
    """清空**全部**场次数据并重建 schema（演示 / 自测用；新场号从头开始）。

    整个清空在单个事务里完成：并发的只读请求要么看到清空前的完整数据，
    要么看到清空后的空库，不会观察到“表被删了一半”的中间态。
    """
    with WRITE_LOCK:
        conn = connect()
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            for table in (
                "receipt_interval",
                "correction",
                "mask_interval",
                "op_event",
                "cue_version",
                "cue",
                "runtime_state",
                "show",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            # sqlite_sequence 是内部表，不能 DROP，只能清空（AUTOINCREMENT 计数从头开始）。
            if _table_exists(conn, "sqlite_sequence"):
                conn.execute("DELETE FROM sqlite_sequence")
            _create_schema(conn)
            _ensure_active_show(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                conn.execute("PRAGMA foreign_keys = ON")
            finally:
                conn.close()
