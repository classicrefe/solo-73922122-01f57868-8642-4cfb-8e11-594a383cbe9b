"""SQLite 持久层：表结构、连接、写串行化。

所有状态变更（推进 / 遮屏 / 恢复 / 更正 / 建条）都在 ``write_tx()`` 中完成：
先拿进程内写锁，再 ``BEGIN IMMEDIATE`` 拿到数据库写锁，保证落库顺序即生效顺序。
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

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS runtime_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    clock_ms      INTEGER NOT NULL DEFAULT 0,          -- 播出时钟（毫秒，从 0 单调前进）
    masked        INTEGER NOT NULL DEFAULT 0,          -- 0=正常显示 1=遮屏
    updated_seq   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    cue_no      TEXT NOT NULL UNIQUE,                  -- 字幕编号
    text        TEXT NOT NULL,                         -- 原文（第 0 版文本）
    start_ms    INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms      INTEGER NOT NULL CHECK (end_ms > start_ms),  -- 左闭右开 [start, end)
    created_seq INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS cue_version (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    cue_id        INTEGER NOT NULL REFERENCES cue(id),
    version_no    INTEGER NOT NULL,                    -- 同一句内从 0 递增；改回旧词也 +1
    text          TEXT NOT NULL,
    correction_no TEXT,                                -- 产生该版本的更正号；v0 为 NULL
    seq           INTEGER NOT NULL,                    -- 落库顺序号（op_event.seq）
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (cue_id, version_no)
);

-- 全局操作日志：推进 / 遮屏 / 恢复 / 更正 / 建条，按 seq 顺序生效。
CREATE TABLE IF NOT EXISTS op_event (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,                          -- cue_create|advance|mask|recover|correct
    clock_ms   INTEGER NOT NULL,                       -- 落库时刻盖上的播出时钟
    detail     TEXT NOT NULL DEFAULT '{}',             -- JSON 细节
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 遮屏区间（时钟轴上的范围，长遮屏只存起止，不逐毫秒记录）。
CREATE TABLE IF NOT EXISTS mask_interval (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    start_seq  INTEGER NOT NULL REFERENCES op_event(seq),
    start_ms   INTEGER NOT NULL,
    end_ms     INTEGER,                                 -- NULL 表示当前仍在遮屏
    end_seq    INTEGER REFERENCES op_event(seq)
);

CREATE TABLE IF NOT EXISTS correction (
    correction_no           TEXT PRIMARY KEY,          -- 更正号（幂等键）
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
    created_at              TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS receipt_interval (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_no TEXT NOT NULL REFERENCES correction(correction_no),
    ordinal       INTEGER NOT NULL,
    start_ms      INTEGER NOT NULL,
    end_ms        INTEGER NOT NULL,
    UNIQUE (correction_no, ordinal)
);

CREATE INDEX IF NOT EXISTS idx_cue_interval       ON cue(start_ms, end_ms);
CREATE INDEX IF NOT EXISTS idx_version_cue        ON cue_version(cue_id, version_no);
CREATE INDEX IF NOT EXISTS idx_op_seq             ON op_event(seq);
CREATE INDEX IF NOT EXISTS idx_mask_open          ON mask_interval(end_ms);
CREATE INDEX IF NOT EXISTS idx_receipt_correction ON receipt_interval(correction_no, ordinal);
"""


def connect() -> sqlite3.Connection:
    """打开一个新连接（行工厂为 Row，开启外键与忙等待）。"""
    path = DB_PATH
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_schema(conn: sqlite3.Connection | None = None) -> None:
    """建表并写入唯一的运行时状态行。可对已有连接调用。"""
    own = conn is None
    conn = conn or connect()
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT OR IGNORE INTO runtime_state (id, clock_ms, masked, updated_seq) "
            "VALUES (1, 0, 0, 0)"
        )
        conn.commit()
    finally:
        if own:
            conn.close()


def init_db() -> None:
    """应用启动时调用：确保数据库与表就绪。"""
    init_schema()


def reset_database() -> None:
    """清空全部业务数据并重建 schema（演示 / 自测用）。"""
    with WRITE_LOCK:
        conn = connect()
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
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
            # AUTOINCREMENT 计数随上表删除而清空；sqlite_sequence 为内部表不可 DROP。
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
            ).fetchone():
                conn.execute("DELETE FROM sqlite_sequence")
            conn.execute("PRAGMA foreign_keys = ON")
            init_schema(conn)
        finally:
            conn.close()
