from typing import Any, Literal

from pydantic import BaseModel, Field


class SortingTaskForceCloseIn(BaseModel):
    reason: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=100)
    evidence: dict[str, Any] = Field(default_factory=dict)


class SortingTaskForceCloseOut(BaseModel):
    task_id: str
    status: str
    idempotent: bool


class SortingTaskSummary(BaseModel):
    task_id: str
    business_type: Literal["inbound", "outbound"]
    status: Literal["PREPARING", "EXECUTING", "QUEUED"]
    issued_timestamp: int
    other_open_count: int
    other_open_count_capped: bool = False


class SortingTaskRecentSummary(BaseModel):
    task_id: str
    business_type: Literal["inbound", "outbound"]
    status: Literal["COMPLETED", "CANCELLED"]
    issued_timestamp: int
    closed_at_ms: int | None
    cancel_reason: str | None


class SortingTaskSnapshot(BaseModel):
    observed_at_ms: int
    snapshot_revision: dict[str, str]
    work_line_id: int
    line_code: str
    line_name: str
    is_enabled: bool
    outstanding: bool | None
    task: SortingTaskSummary | None
    recent_task: SortingTaskRecentSummary | None
