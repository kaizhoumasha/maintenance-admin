from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

Section = Literal["task", "positions", "scans", "inlet", "outlet", "racks"]


class SmtManualTask(BaseModel):
    task_id: str
    business_type: Literal["inbound", "outbound"]
    status: Literal["PREPARING", "EXECUTING", "QUEUED"]
    issued_timestamp: int
    other_open_count: int
    other_open_count_capped: bool = False


class SmtManualRecentTask(BaseModel):
    task_id: str
    business_type: Literal["inbound", "outbound"]
    status: Literal["COMPLETED", "CANCELLED"]
    issued_timestamp: int
    closed_at_ms: int | None
    cancel_reason: str | None


class SmtManualPosition(BaseModel):
    code: str
    object: Literal["bin", "rack"]
    capacity: int | None
    occupied: int = 0
    in_transit: int = 0


class SmtManualScan(BaseModel):
    code: str
    device_id: int | None
    device_code: str | None
    interactions: list[dict] = Field(default_factory=list)


class SmtManualRackInteraction(BaseModel):
    at_ms: int | None
    exchange_id: UUID | None


class SmtManualRackSubmit(BaseModel):
    request: SmtManualRackInteraction
    response: SmtManualRackInteraction | None = None


class SmtManualRackAction(BaseModel):
    submit: SmtManualRackSubmit | None = None
    callback: SmtManualRackInteraction | None = None


class SmtManualRackRow(BaseModel):
    rack_id: str
    rack_face: str | None
    enter: SmtManualRackAction
    rotate: SmtManualRackAction | None
    depart: SmtManualRackAction
    actual_position: dict | None = None
    actual_face: str | None = None


class SmtManualSnapshot(BaseModel):
    observed_at_ms: int
    snapshot_revision: dict[str, str]
    work_line_id: int
    line_code: str
    line_name: str
    is_enabled: bool
    outstanding: bool | None
    task: SmtManualTask | None
    recent_task: SmtManualRecentTask | None
    positions: list[SmtManualPosition] | None
    scans: list[SmtManualScan] | None
    inlet: dict | None
    outlet: dict | None
    racks: dict[str, list[SmtManualRackRow]] | None
