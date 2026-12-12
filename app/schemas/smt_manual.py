from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.sorting_task import SortingTaskSnapshot


class SmtManualPosition(BaseModel):
    code: str
    object: Literal["bin", "rack"]
    capacity: int | None
    occupied: int = 0
    in_transit: int = 0


class SmtManualScanEvent(BaseModel):
    receipt_id: str | None
    event_type: str
    received_at_ms: int | None
    exchange_id: UUID | None
    data: dict | None


class SmtManualScanRequest(BaseModel):
    sent_at_ms: int | None
    exchange_id: UUID | None
    params: dict | None


class SmtManualScanAck(BaseModel):
    received_at_ms: int | None
    exchange_id: UUID | None
    payload: dict | None


class SmtManualScanCallback(BaseModel):
    received_at_ms: int | None
    exchange_id: UUID | None
    result: str | None
    data: dict | None


class SmtManualScanSubmit(BaseModel):
    request: SmtManualScanRequest
    ack: SmtManualScanAck | None


class SmtManualScanCommand(BaseModel):
    command_code: str
    device_code: str
    task_type: str
    trigger_command_code: str | None
    submit: SmtManualScanSubmit
    callback: SmtManualScanCallback | None


class SmtManualScanTrace(BaseModel):
    event: SmtManualScanEvent
    commands: list[SmtManualScanCommand]


class SmtManualScan(BaseModel):
    code: str
    device_id: int | None
    device_code: str | None
    events: list[SmtManualScanTrace] = Field(default_factory=list)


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


class SmtManualSortingTaskSnapshot(SortingTaskSnapshot):
    business_code: Literal["smt_manual"]
    positions: list[SmtManualPosition] | None
    scans: list[SmtManualScan] | None
    inlet: dict | None
    outlet: dict | None
    racks: dict[str, list[SmtManualRackRow]] | None
