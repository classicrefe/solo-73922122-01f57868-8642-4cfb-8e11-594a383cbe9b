"""``/docs`` 演示剧本的固定字幕。

时间轴设计（毫秒，左闭右开、互不重叠）：

    0        4000     8000            14000    18000      20000     24000
    |-- S1 --|-- S2 --|------ S3 ------|-- S4 --|  gap  |---- S5 ----|

演示操作序列（见 scripts/verify_http.py 与 README）：

    advance 2000   -> S1 已上屏 [0,2000)
    mask @2000      -> 遮屏区间起点 2000（时钟照走）
    advance 12000   -> 遮屏下一次跨越 S1 尾 / S2 全部 / S3 头（跨多句）
    recover @12000  -> 按当前时刻命中 S3 [8000,14000)，错词“李教授”上屏
    advance 13000  -> S3 第 0 版实际显示 [12000,13000)
    correct CORR-DEMO-001 S3 -> “王教授”
    回单 displayed_intervals == [{12000,13000}]
"""
from __future__ import annotations

DEMO_CORRECTION_NO = "CORR-DEMO-001"
DEMO_CUE_NO = "3"

DEMO_CUES = [
    {
        "cue_no": "1",
        "text": "各位观众，晚上好，欢迎收看本次直播。",
        "start_ms": 0,
        "end_ms": 4000,
    },
    {
        "cue_no": "2",
        "text": "今天我们齐聚一堂，讨论气候变化应对。",
        "start_ms": 4000,
        "end_ms": 8000,
    },
    {
        # 含待勘误的错词：发言嘉宾姓氏译错（李 -> 王）。
        "cue_no": "3",
        "text": "下面有请李教授上台发言。",
        "start_ms": 8000,
        "end_ms": 14000,
    },
    {
        "cue_no": "4",
        "text": "感谢各位的关注，我们稍后继续。",
        "start_ms": 14000,
        "end_ms": 18000,
    },
    {
        # 时钟走到 14000 时它尚未开始；对它勘误应得到空回单（从未上过屏）。
        "cue_no": "5",
        "text": "明天上午九点还有一场专家访谈。",
        "start_ms": 20000,
        "end_ms": 24000,
    },
]

DEMO_CORRECTED_TEXT = "下面有请王教授上台发言。"
DEMO_REVERT_TEXT = "下面有请李教授上台发言。"
