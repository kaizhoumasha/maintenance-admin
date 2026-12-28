"""Associate the scanned carton identity with the original PICK_AND_PUT action."""

from pydantic import Field
from sqlalchemy import select

from app.integrations.ecs_callback import CallbackPayload, EcsEventContext, ecs_event
from app.models import WorkLine

from ..models import OpeningAction, OpeningTask


class ScanCompletedData(CallbackPayload):
    location: str = Field(min_length=1)
    barcode: str = Field(min_length=1)
    source_command_code: str = Field(min_length=1)


@ecs_event("SCAN_COMPLETED", device_role="CARTON_SCAN", data=ScanCompletedData)
@ecs_event("SCAN_COMPLETED", device_role="ARM02", data=ScanCompletedData)
async def scan_completed(ctx: EcsEventContext, payload: ScanCompletedData) -> None:
    original_action = select(OpeningAction).where(
        OpeningAction.command_code == payload.source_command_code,
        OpeningAction.kind == "PICK_AND_PUT",
    )
    task_id = await ctx.session.scalar(original_action.with_only_columns(OpeningAction.task_id))
    if task_id is None:
        ctx.note("OPENING_ACTION_NOT_FOUND", source_command_code=payload.source_command_code)
        return
    original_line = select(WorkLine.id).where(
        WorkLine.id == ctx.work_line_id,
        WorkLine.line_code == OpeningTask.workline_code,
    )
    # Match scan_pending's task-before-action lock order.
    task = await ctx.session.scalar(
        select(OpeningTask)
        .where(OpeningTask.task_id == task_id, original_line.exists())
        .with_for_update()
    )
    if task is None or task.state != "STARTED":
        ctx.note("OPENING_TASK_NOT_FOUND", task_id=task_id)
        return
    action = await ctx.session.scalar(
        original_action.where(OpeningAction.task_id == task_id).with_for_update()
    )
    if action is None:
        ctx.note("OPENING_ACTION_NOT_FOUND", source_command_code=payload.source_command_code)
        return
    arm01 = ctx.binding.device_bindings.get("ARM01")
    if action.state not in {"SENT", "APPLIED"} or action.device_code != arm01:
        ctx.note("OPENING_ACTION_NOT_ELIGIBLE", source_command_code=payload.source_command_code)
        return
    # Before the independent scanner, ARM01 requests carried the cover only
    # at the top level. Never infer legacy ownership just from a missing binding.
    source = action.request_data.get("source") or {}
    legacy = (
        source.get("location_type") == "BIN"
        and source.get("location_id")
        and "cover_type" not in source
        and "bin_type" not in source
    )
    if ctx.device_role == "ARM02" and not legacy:
        ctx.note("OPENING_SCAN_SOURCE_CONFLICT")
        return
    if action.request_data.get("removed"):
        ctx.note("OPENING_ACTION_NOT_ELIGIBLE", action_id=action.id)
        return
    scanned = action.request_data.get("barcode", action.carton_id)
    if scanned is not None:
        if scanned != payload.barcode:
            ctx.note("OPENING_CARTON_CONFLICT", carton_id=action.carton_id)
        return
    cover_type = (action.request_data or {}).get("cover_type")
    if cover_type not in {"UPPER", "LOWER"}:
        ctx.note("OPENING_COVER_TYPE_MISSING", action_id=action.id)
        return
    if payload.location != ctx.binding.position_bindings.get("CARTON_SCAN"):
        ctx.note("OPENING_SCAN_LOCATION_CONFLICT", action_id=action.id)
        return
    if len(payload.barcode) > 512:
        ctx.note("OPENING_BARCODE_TOO_LONG", action_id=action.id)
        return
    # The current WMS contract uses the scan as the proposed carton identity.
    # Bind the task only once WMS confirms outbound stock.
    action.request_data = {**action.request_data, "barcode": payload.barcode}
    task.pending = True
