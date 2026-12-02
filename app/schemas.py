"""请求/响应模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class MoveRequest(BaseModel):
    train_id: str = Field(..., description="车号，如 T1")
    distance_mm: int = Field(
        ..., ge=0, description="前移距离（毫米，非负，且不得超过一圈）"
    )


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
    freed_segments: list[str]
    head_before_mm: int
    head_after_mm: int
    occupied_segments: list[str]
    loop_length_mm: int


class JournalEntry(BaseModel):
    seq: int
    train_id: str
    requested_mm: int
    actual_mm: int
    blocking_segment: str | None
    freed_segments: list[str]
    head_before_mm: int
    head_after_mm: int
    created_at: str
