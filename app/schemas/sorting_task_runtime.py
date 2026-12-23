from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, field_validator

from app.schemas.base import PageParams
from app.schemas.integration_history import UtcTime


class SortingTaskInteractionParams(PageParams):
    from_at: AwareDatetime | None = None
    until_at: AwareDatetime | None = None
    work_line_id: int | None = None
    device_code: str | None = None
    location_code: str | None = None
    bin_code: str | None = None
    status: str | None = None
    interaction_type: str | None = None
    task_id: str | None = None

    @field_validator(
        "device_code", "location_code", "bin_code", "status", "interaction_type", "task_id"
    )
    @classmethod
    def valid_text(cls, value):
        if value is not None:
            value.encode("utf-8")
            if not value or "\x00" in value:
                raise ValueError("invalid query text")
        return value


class SortingTaskInteractionSummary(BaseModel):
    interaction_id: UUID
    step_id: UUID
    exchange_id: UUID
    interaction_type: str
    status: str
    occurred_at: UtcTime
    work_line_id: int | None = None
    device_code: str | None = None
    location_code: str | None = None
    bin_code: str | None = None
    task_id: str | None = None
    transport_task_id: str | None = None
    command_code: str | None = None
    receipt_id: int | None = None


class SortingTaskInteractionStep(BaseModel):
    step_id: UUID
    step_type: str
    exchange_id: UUID
    side: Literal["request", "response"]
    interaction_type: str
    status: str
    occurred_at: UtcTime
    work_line_id: int | None = None
    device_code: str | None = None
    location_code: str | None = None
    bin_code: str | None = None
    task_id: str | None = None
    transport_task_id: str | None = None
    command_code: str | None = None
    receipt_id: int | None = None
    payload_available: bool


class SortingTaskInteractionDetail(SortingTaskInteractionSummary):
    steps: list[SortingTaskInteractionStep]


class SortingTaskInteractionPage[T](BaseModel):
    items: list[T]
    total: int
    start: int
    end: int
    from_at: UtcTime | None
    until_at: UtcTime | None
