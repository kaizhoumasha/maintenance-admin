from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class AutoSnapshotPosition(BaseModel):
    role: str
    name: str
    kind: Literal["position", "device"]
    position_code: str | None = None
    device_code: str | None = None
    capacity: int | None = None


class AutoPlatformScanEvent(BaseModel):
    id: UUID
    receipt_id: str | None
    event_type: str
    received_at_ms: int
    exchange_id: UUID | None
    handling_outcome: str | None
    data: dict[str, str | int]


class AutoSnapshotDecision(BaseModel):
    round_id: int
    purpose: str
    round_no: int
    operation: str
    operation_id: str
    message_id: int
    result: str | None
    response_observed_at_ms: int | None
    exchange_id: str | None
    response_recorded_at_ms: int | None
    consumed_at_ms: int | None
    wait_count: int
    first_wait_at_ms: int | None
    last_wait_at_ms: int | None
    next_eligible_at_ms: int | None


class AutoSnapshotCommand(BaseModel):
    command_code: str
    device_code: str | None
    status: str | None
    delivery_status: str | None
    ack_recorded: bool | None
    result_received: bool | None
    applied_result_id: str | None
    result_ref: str | None
    result: str | None
    consumed_at_ms: int | None
    hold_reason: str | None
    needs_reconciliation: bool | None


class AutoSnapshotReport(BaseModel):
    operation_id: str | None
    message_id: int | None
    response_code: str | None
    response_timestamp: int | None
    response_observed_at_ms: int | None
    exchange_id: str | None
    consumed_at_ms: int | None


class AutoArmCommand(BaseModel):
    task_id: str
    plate_id: int
    barcode: str | None
    step: Literal["pick", "put"]
    created_at_ms: int
    command: AutoSnapshotCommand


class AutoSnapshotLocator(BaseModel):
    type: str | None = None
    rack_id: str | None = None
    location_code: str | None = None
    rack_location: str | None = None
    rack_face: str | None = None
    slot_id: str | None = None
    rack_layer: int | None = None
    rack_column: int | None = None
    zone_code: str | None = None
    bin_code: str | None = None
    bin_location: str | None = None
    cell_id: str | int | None = None


class AutoSnapshotPlate(BaseModel):
    id: int
    pending: bool
    barcode: str | None
    source: AutoSnapshotLocator
    target: AutoSnapshotLocator | None
    source_rack_job_id: str | None
    source_preparation_action_id: str | None
    target_rack_job_id: str | None
    target_preparation_action_id: str | None
    grant: AutoSnapshotDecision | None
    decisions: list[AutoSnapshotDecision]
    pick: AutoSnapshotCommand | None
    put: AutoSnapshotCommand | None
    platform_scan_event_id: int | None
    scanned_at_ms: int | None
    report: AutoSnapshotReport | None
    direct_obligations_closed_at_ms: int | None
    closure_kind: str | None
    stage: str
    waiting_for: str | None
    last_progress_at_ms: int | None


class AutoSnapshotGroup(BaseModel):
    task_id: str | None
    business_type: Literal["inbound", "outbound"] | None
    task_status: str | None
    bin_work_id: int | None = None
    bin_code: str | None = None
    arrival_id: str | None = None
    scanned_at_ms: int | None = None
    pending: bool
    hold_reason: str | None = None
    terminal_kind: str | None = None
    release: AutoSnapshotCommand | None = None
    source_rack_job_id: str | None = None
    source_preparation_action_id: str | None = None
    work_plan: AutoSnapshotDecision | None = None
    waiting_for: str | None = None
    plates: list[AutoSnapshotPlate]


class AutoSnapshotRackJob(BaseModel):
    id: str
    task_id: str | None
    point: str | None
    rack_id: str
    state: str
    pending: bool
    actual_face: str | None
    position_action_id: str | None
    action_id: str | None
    action_kind: str | None
    action_phase: str | None
    transport_task_id: str | None
    operation_id: str | None
    message_id: int | None
    review_reason: str | None


class AutoSnapshotReturn(BaseModel):
    id: str
    bin_code: str | None
    return_state: str
    is_current: bool
    scan3_event_id: int | None
    scan4_event_id: int | None
    transport_task_id: str | None


class AutoSnapshotWork(BaseModel):
    groups: list[AutoSnapshotGroup]
    rack_jobs: list[AutoSnapshotRackJob]
    returns: list[AutoSnapshotReturn]
    per_resource_limit: int
    truncated: bool


class SmtAutoSnapshotFields(BaseModel):
    positions: list[AutoSnapshotPosition] | None
    work: AutoSnapshotWork | None
    platform_scan: list[AutoPlatformScanEvent] | None = None
    bin_arm: list[AutoArmCommand] | None = None
    rack_arm: list[AutoArmCommand] | None = None
