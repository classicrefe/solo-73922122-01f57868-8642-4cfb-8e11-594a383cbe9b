"""播出时间线重建与回单区间计算（按场隔离）。

语义模型（与 README / /docs 说明一致）：

* 播出时钟是毫秒轴，从 0 单调前进；一次 ``advance(to_ms)`` 把整段
  ``[旧时刻, 新时刻)`` 作为一段播出时间 traversed，一次可以跨过多条字幕。
* 推进 / 遮屏 / 恢复 / 更正 / 建条都是 ``op_event`` 里按 ``seq`` 落库的事件，
  重建时严格按 ``seq`` 顺序应用，因此“落库顺序即生效顺序”。
* 每个事件带 ``show_id``，重建**只重放当前 active 场**的事件。换场时新场从
  时钟 0、未遮屏、五条全新字幕开始；旧场事件与回单仍留在库中，但不再参与
  查询——换场提交的那一刻，旧场字幕与回单即退出所有查询。
* 遍历事件时，在“应用当前事件的变更之前”，先把 ``[游标, 本事件时钟戳)``
  记为一段原始显示段，配置（是否遮屏、各句当前版本）取自此前已落库的事件。
  更正事件自身所在的边界段使用的仍是**被替换的旧版本**——改词只影响往后。
* 回单区间 = 被替换版本所处的原始显示段，与该字幕 ``[start_ms, end_ms)``
  求交、剔除遮屏段、合并相邻区间。没求到交集就是空表。
* 上述“时钟轴”是**每个场各自**的时钟轴：换场后新场从 0 开始重建，旧场
  的区间与回单仍以归档场保存在库里，互不干扰。

长遮屏只体现为遮屏段的起止范围，不需要逐毫秒记录。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RawSegment:
    """两个相邻事件时钟戳之间的一段，配置在该段内恒定。"""

    start_ms: int
    end_ms: int
    masked: bool
    #: cue_no -> (version_no, text)，该段生效的各句当前版本
    versions: dict[str, tuple[int, str]] = field(default_factory=dict)


def _load_events(
    conn: sqlite3.Connection, show_id: int, upto_seq: int | None
) -> list[sqlite3.Row]:
    if upto_seq is None:
        sql = (
            "SELECT seq, kind, clock_ms, detail FROM op_event "
            "WHERE show_id = ? ORDER BY seq"
        )
        args: tuple[Any, ...] = (show_id,)
    else:
        sql = (
            "SELECT seq, kind, clock_ms, detail FROM op_event "
            "WHERE show_id = ? AND seq <= ? ORDER BY seq"
        )
        args = (show_id, upto_seq)
    return list(conn.execute(sql, args).fetchall())


def walk_segments(
    conn: sqlite3.Connection, show_id: int, upto_seq: int | None = None
) -> list[RawSegment]:
    """按落库顺序重放 active 场事件，产出原始显示段（已丢弃零长度段）。"""
    cursor = 0
    masked = False
    versions: dict[str, tuple[int, str]] = {}
    segments: list[RawSegment] = []

    for ev in _load_events(conn, show_id, upto_seq):
        t = int(ev["clock_ms"])
        # 事件时钟戳单调不减（推进接口强制）；此处稳健处理相等/异常回退。
        seg_end = max(t, cursor)
        if seg_end > cursor:
            segments.append(RawSegment(cursor, seg_end, masked, dict(versions)))

        detail = json.loads(ev["detail"] or "{}")
        kind = ev["kind"]
        if kind == "cue_create":
            versions[str(detail["cue_no"])] = (0, str(detail["text"]))
        elif kind == "mask":
            masked = True
        elif kind == "recover":
            masked = False
        elif kind == "correct":
            versions[str(detail["cue_no"])] = (
                int(detail["new_version_no"]),
                str(detail["new_text"]),
            )
        # advance 不改变遮屏/版本；时钟推进已由本事件戳体现在分段边界上。
        cursor = seg_end

    return segments


def merge_intervals(intervals: list[tuple[int, int]]) -> list[dict[str, int]]:
    """合并相交/相邻的左闭右开区间，返回 ``[{"start_ms", "end_ms"}]``（升序）。"""
    cleaned = sorted(
        (int(a), int(b)) for a, b in intervals if b is not None and a is not None and b > a
    )
    merged: list[list[int]] = []
    for start, end in cleaned:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return [{"start_ms": s, "end_ms": e} for s, e in merged]


def displayed_intervals_for_version(
    conn: sqlite3.Connection,
    show_id: int,
    cue_no: str,
    version_no: int,
    boundary_seq: int,
) -> list[dict[str, int]]:
    """计算某更正回单所需的“被替换版本实际显示过的区间”。

    ``boundary_seq`` 是本次更正事件的 seq：遍历包含该事件，但它的版本变更
    在边界段之后才应用，因此边界段仍归属被替换版本。
    """
    cue = conn.execute(
        "SELECT start_ms, end_ms FROM cue WHERE show_id = ? AND cue_no = ?",
        (show_id, cue_no),
    ).fetchone()
    if cue is None:
        return []

    collected: list[tuple[int, int]] = []
    for seg in walk_segments(conn, show_id, upto_seq=boundary_seq):
        if seg.masked:
            continue  # 遮屏期间不上屏
        version = seg.versions.get(cue_no)
        if version is None or version[0] != version_no:
            continue
        lo = max(seg.start_ms, int(cue["start_ms"]))
        hi = min(seg.end_ms, int(cue["end_ms"]))
        if lo < hi:
            collected.append((lo, hi))

    return merge_intervals(collected)


def current_screen(
    conn: sqlite3.Connection, show_id: int, clock_ms: int, masked: bool
) -> dict[str, Any] | None:
    """当前时钟时刻 ``t`` 屏幕上应显示的内容（左闭右开命中唯一字幕 + 最新版本）。"""
    if masked:
        return None
    row = conn.execute(
        """
        SELECT c.cue_no AS cue_no,
               c.start_ms AS start_ms,
               c.end_ms   AS end_ms,
               cv.version_no AS version_no,
               cv.text     AS text
          FROM cue c
          JOIN cue_version cv ON cv.cue_id = c.id
         WHERE c.show_id = ?
           AND c.start_ms <= ? AND c.end_ms > ?
           AND cv.version_no = (
               SELECT MAX(version_no) FROM cue_version WHERE cue_id = c.id
           )
         ORDER BY c.start_ms
         LIMIT 1
        """,
        (show_id, clock_ms, clock_ms),
    ).fetchone()
    return dict(row) if row is not None else None


def build_timeline_pieces(
    conn: sqlite3.Connection, show_id: int
) -> list[dict[str, Any]]:
    """重建到当前时钟为止的完整实际上屏时间轴（裁剪到每条字幕区间并合并相邻同态段）。

    产出的每一段形如：

    * ``{"kind": "cue", "start_ms", "end_ms", "cue_no", "version_no", "text"}``
    * ``{"kind": "masked", "start_ms", "end_ms"}``
    * ``{"kind": "gap", "start_ms", "end_ms"}``（无字幕命中或字幕尚未入库）
    """
    raw_pieces: list[dict[str, Any]] = []

    for seg in walk_segments(conn, show_id):
        if seg.masked:
            raw_pieces.append(
                {"kind": "masked", "start_ms": seg.start_ms, "end_ms": seg.end_ms}
            )
            continue

        cues = conn.execute(
            """
            SELECT id, cue_no, start_ms, end_ms FROM cue
             WHERE show_id = ? AND start_ms < ? AND end_ms > ?
             ORDER BY start_ms
            """,
            (show_id, seg.end_ms, seg.start_ms),
        ).fetchall()

        cursor = seg.start_ms
        for cue in cues:
            lo = max(seg.start_ms, int(cue["start_ms"]))
            hi = min(seg.end_ms, int(cue["end_ms"]))
            if lo > cursor:
                raw_pieces.append(
                    {"kind": "gap", "start_ms": cursor, "end_ms": lo}
                )
            version = seg.versions.get(str(cue["cue_no"]))
            if version is None:
                raw_pieces.append({"kind": "gap", "start_ms": lo, "end_ms": hi})
            else:
                raw_pieces.append(
                    {
                        "kind": "cue",
                        "start_ms": lo,
                        "end_ms": hi,
                        "cue_no": str(cue["cue_no"]),
                        "version_no": int(version[0]),
                        "text": version[1],
                    }
                )
            cursor = hi

        if cursor < seg.end_ms:
            raw_pieces.append(
                {"kind": "gap", "start_ms": cursor, "end_ms": seg.end_ms}
            )

    # 合并相邻且屏幕状态完全相同的片段（跨事件边界的同版本连续显示）。
    merged: list[dict[str, Any]] = []
    for piece in raw_pieces:
        if not merged or piece["start_ms"] != merged[-1]["end_ms"]:
            merged.append(dict(piece))
            continue
        last = merged[-1]
        same = last["kind"] == piece["kind"]
        if same and last["kind"] == "cue":
            same = (
                last["cue_no"] == piece["cue_no"]
                and last["version_no"] == piece["version_no"]
            )
        if same:
            last["end_ms"] = piece["end_ms"]
        else:
            merged.append(dict(piece))
    return merged
