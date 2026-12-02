"""请求/响应模型。

前移与改界共用一把 FIFO 办理锁，但流水只记前移事件（它是“前移流水”）：
    MoveOut          前移：requested/actual/blocking/freed + 入账时点坐标快照
    SegmentChangeOut 改界：两段号码、改前/改后分界、两段区间、各车重算后的占段
    JournalEntry     流水通用视图：旧字段原样保留，新增快照字段在旧流水上为 null
"""
from __future__ import annotations

from pydantic import BaseModel, Field


class MoveRequest(BaseModel):
    train_id: str = Field(..., description="车号，如 T1")
    distance_mm: int = Field(
        ..., ge=0, description="前移距离（毫米，非负，且不得超过一圈）"
    )


class SegmentChangeRequest(BaseModel):
    left_segment: str = Field(
        ..., description="相邻两段中顺时针在前（较小 seq、共享分界的左段）段号"
    )
    right_segment: str = Field(
        ..., description="相邻两段中顺时针在后（较大 seq、共享分界的右段）段号"
    )
    new_boundary_mm: int = Field(
        ...,
        ge=0,
        description=(
            "新分界坐标（整数毫米）；须严格落在两段合并区间内，改后两段各为正长度。"
        ),
    )


class RangeOut(BaseModel):
    start_mm: int
    end_mm: int


class SegmentOut(BaseModel):
    id: str
    seq: int
    start_mm: int
    end_mm: int
    length_mm: int


class TrainOut(BaseModel):
    id: str
    length_mm: int
    head_mm: int
    occupied_segments: list[str]


class StateOut(BaseModel):
    loop_length_mm: int
    segments: list[SegmentOut]
    trains: list[TrainOut]


class MoveOut(BaseModel):
    journal_seq: int
    train_id: str
    requested_mm: int
    actual_mm: int
    blocking_segment: str | None
    # 阻挡段在“本笔前移入账时”的起止坐标；无阻挡为 null
    blocking_start_mm: int | None = None
    blocking_end_mm: int | None = None
    freed_segments: list[str]
    # 腾出段在“本笔前移入账时”的起止坐标；无腾段为空列表
    freed_ranges: list[RangeOut] = Field(default_factory=list)
    head_before_mm: int
    head_after_mm: int
    occupied_segments: list[str]
    loop_length_mm: int


class SegmentChangeOut(BaseModel):
    left_segment: str
    right_segment: str
    boundary_before_mm: int
    boundary_after_mm: int
    left_start_mm: int
    left_end_mm: int
    right_start_mm: int
    right_end_mm: int
    changed: bool = Field(..., description="true=已改界；false=冲突已退回、段界未变")
    conflict_segments: list[str] = Field(
        default_factory=list,
        description="冲突退回时会同时被两车正长度占用的段号",
    )
    trains: list[TrainOut]
    loop_length_mm: int


class JournalEntry(BaseModel):
    seq: int
    train_id: str
    requested_mm: int
    actual_mm: int
    blocking_segment: str | None
    blocking_start_mm: int | None = None
    blocking_end_mm: int | None = None
    freed_segments: list[str]
    freed_ranges: list[RangeOut] | None = None
    head_before_mm: int
    head_after_mm: int
    created_at: str
