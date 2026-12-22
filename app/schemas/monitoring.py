"""Schemas shared by the four read-only monitoring capabilities."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class MonitoringParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    limit: int = Field(50, ge=1, le=200)
    cursor: str | None = Field(None, max_length=2048)
    from_at: datetime | None = None
    until_at: datetime | None = None
    owner_domain: str | None = Field(None, min_length=1, max_length=128)
    workline_id: str | None = Field(None, min_length=1, max_length=128)
    device_code: str | None = Field(None, min_length=1, max_length=128)
    kind: str | None = Field(None, min_length=1, max_length=32)
    state: str | None = Field(None, min_length=1, max_length=64)
    cycle_id: str | None = Field(None, min_length=1, max_length=128)
    rack_lifecycle_type: Literal["ENTRY", "ROTATION", "DEPARTURE", "UNKNOWN"] | None = None
    scope_id: str | None = Field(None, min_length=1, max_length=256)
    scope_kind: Literal["TASK", "LINE"] | None = None
    bin_code: str | None = Field(None, min_length=1, max_length=128)
    fact_type: str | None = Field(None, min_length=1, max_length=64)
    purpose: Literal["SUPPLY", "DRAIN"] | None = None
    phase: str | None = Field(None, min_length=1, max_length=64)
    return_state: str | None = Field(None, min_length=1, max_length=64)
    interaction_kind: str | None = Field(None, min_length=1, max_length=64)
    event_type: str | None = Field(None, min_length=1, max_length=128)
    result_state: str | None = Field(None, min_length=1, max_length=64)
    operation_id: str | None = Field(None, min_length=1, max_length=256)
    message_id: int | None = Field(None, ge=1)
    receipt_id: int | None = Field(None, ge=1)
    exchange_id: str | None = Field(None, min_length=1, max_length=128)
    command_code: str | None = Field(None, min_length=1, max_length=256)
    transport_task_id: str | None = Field(None, min_length=1, max_length=256)
    open_only: bool = False

    @model_validator(mode="after")
    def check_range(self):
        if (self.from_at is None) != (self.until_at is None):
            raise ValueError("from_at 和 until_at 必须同时提供")
        return self


class CompletenessOut(BaseModel):
    state: Literal["COMPLETE", "PARTIAL", "UNKNOWN", "NOT_RECORDED", "CONFLICT"]
    limitations: list[str] = Field(default_factory=list)


class PageOut(BaseModel):
    next_cursor: str | None = None
    has_more: bool = False


class MonitoringEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")

    items: list[dict[str, Any]]
    summary: dict[str, Any] = Field(default_factory=dict)
    page: PageOut = Field(default_factory=PageOut)
    observed_at: datetime
    completeness: CompletenessOut
