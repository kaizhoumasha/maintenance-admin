from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class SortingTaskForceCloseIn(BaseModel):
    reason: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=100)
    evidence: dict[str, Any] = Field(default_factory=dict)


class SortingTaskForceCloseOut(BaseModel):
    task_id: str
    status: str
    idempotent: bool


class SortingTaskForceNgAndResumeIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    reason: str = Field(min_length=1, max_length=200)


class SortingTaskForceNgAndResumeOut(BaseModel):
    task_id: str
    bin_work_id: int
    idempotent: bool
    release_state: str
    release_command_code: str
    bin_code: str
