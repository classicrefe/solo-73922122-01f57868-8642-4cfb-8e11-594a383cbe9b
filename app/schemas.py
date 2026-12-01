"""请求 / 响应模型。字段名使用英文，说明使用中文，便于 /docs 演示。"""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class Interval(BaseModel):
    """左闭右开的毫秒区间 ``[start_ms, end_ms)``。"""

    start_ms: int = Field(..., ge=0, description="区间起点（含），毫秒")
    end_ms: int = Field(..., description="区间终点（不含），毫秒，须大于 start_ms")


class CueCreate(BaseModel):
    cue_no: str | None = Field(
        None,
        min_length=1,
        max_length=64,
        description="字幕编号（如 \"1\"、\"S-007\"）；省略时自动生成 C1、C2…",
        examples=["3"],
    )
    text: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="字幕原文：首次入库的整句文本，即该句第 0 版。",
        examples=["下面有请李教授上台发言。"],
    )
    start_ms: int = Field(..., ge=0, description="字幕区间起点（含），毫秒", examples=[8000])
    end_ms: int = Field(..., ge=0, description="字幕区间终点（不含），毫秒；须大于起点", examples=[14000])

    @model_validator(mode="after")
    def _check_range(self) -> "CueCreate":
        if self.end_ms <= self.start_ms:
            raise ValueError("字幕区间必须满足 end_ms > start_ms（左闭右开）")
        return self


class AdvanceRequest(BaseModel):
    to_ms: int = Field(
        ...,
        ge=0,
        description="把播出时钟推进到的绝对时刻（毫秒）。只能前进；一次可跨过多条字幕。",
        examples=[12000],
    )


class CorrectionRequest(BaseModel):
    correction_no: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="更正号（客户端生成的幂等键）。同一更正号重报同一请求时返回原回单；"
        "同号不同内容返回 409。",
        examples=["CORR-DEMO-001"],
    )
    cue_no: str = Field(..., min_length=1, max_length=64, description="要勘误的字幕编号", examples=["3"])
    new_text: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="勘误后的整句文本。即使与某旧版文字完全相同（改回旧词），也会生成新一版。",
        examples=["下面有请王教授上台发言。"],
    )


class VersionOut(BaseModel):
    version_no: int = Field(..., description="句内版本号，原文为 0，每次更正 +1")
    text: str
    correction_no: str | None = Field(None, description="产生该版本的更正号；原文版为 null")
    seq: int = Field(..., description="落库顺序号")
    created_at: str | None = None


class CueOut(BaseModel):
    cue_no: str
    text: str = Field(..., description="原文（第 0 版）文本")
    start_ms: int
    end_ms: int
    current_version_no: int
    current_text: str
    versions: list[VersionOut]


class ReceiptInterval(BaseModel):
    start_ms: int
    end_ms: int


class Receipt(BaseModel):
    """更正回单：被替换版本实际显示过的区间（空表表示从未上屏）。"""

    correction_no: str
    cue_no: str
    cue_id: int
    replaced_version_no: int = Field(..., description="本次被替换掉的版本号")
    replaced_text: str = Field(..., description="被替换版本的文本（即待核查的错词所在版本）")
    new_version_no: int = Field(..., description="更正后生成的新版本号（改回旧词也会 +1）")
    new_text: str
    clock_ms_at_correction: int = Field(..., description="更正落库时的播出时钟")
    masked_at_correction: bool = Field(..., description="更正落库时是否处于遮屏")
    displayed_intervals: list[ReceiptInterval] = Field(
        ..., description="被替换版本实际显示过的左闭右开区间；从未显示则为 []"
    )
    displayed_total_ms: int = Field(..., description="显示区间总时长（毫秒）")
    replayed: bool = Field(..., description="true 表示凭同一更正号重报、返回的是原回单")


class ScreenCue(BaseModel):
    cue_no: str
    start_ms: int
    end_ms: int
    version_no: int
    text: str


class Screen(BaseModel):
    clock_ms: int
    masked: bool
    cue: ScreenCue | None = Field(None, description="当前时钟时刻命中的字幕最新版本；遮屏或空档为 null")


class CrossedCue(BaseModel):
    cue_no: str
    start_ms: int
    end_ms: int
    overlap_start_ms: int
    overlap_end_ms: int
    version_no: int
    text: str
    visible: bool = Field(..., description="本次推进跨越该句的时间段内是否未遮屏、实际可见")


class AdvanceResponse(BaseModel):
    clock_ms: int
    previous_clock_ms: int
    advanced_ms: int
    masked: bool
    crossed: list[CrossedCue]


class MaskResponse(BaseModel):
    action: str = Field(..., description="mask 或 already_masked")
    changed: bool
    clock_ms: int
    masked: bool
    mask_start_ms: int | None = None


class RecoverResponse(BaseModel):
    action: str = Field(..., description="recover 或 already_visible")
    changed: bool
    clock_ms: int
    masked: bool
    mask_end_ms: int | None = None
    screen: Screen | None = None


class StateResponse(BaseModel):
    clock_ms: int
    masked: bool
    current_seq: int
    open_mask: Interval | None = Field(None, description="尚未恢复的遮屏区间起点信息")
    screen: Screen | None = None


class TimelinePiece(BaseModel):
    kind: str = Field(..., description="cue / masked / gap")
    start_ms: int
    end_ms: int
    cue_no: str | None = None
    version_no: int | None = None
    text: str | None = None


class TimelineResponse(BaseModel):
    clock_ms: int
    masked: bool
    pieces: list[TimelinePiece]


class SeedResponse(BaseModel):
    reset: bool = Field(
        ..., description="兼容字段：为 true 表示当前视图已整体切到新剧本（旧场以归档场保留，非物理清空）"
    )
    switched: bool = Field(
        ..., description="为 true 表示本次原子换场成功，新场已同时启用（时钟归零、解除遮屏）"
    )
    seeded: list[CueOut]
    demo_correction_no: str
    demo_cue_no: str
