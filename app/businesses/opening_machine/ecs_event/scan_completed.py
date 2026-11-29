"""Associate the scanned carton identity with the original PICK_AND_PUT action."""

from pydantic import Field
from sqlalchemy import select

from app.integrations.ecs_callback import CallbackPayload, EcsEventContext, ecs_event

from ..models import OpeningAction, OpeningTask


class ScanCompletedData(CallbackPayload):
    location: str = Field(min_length=1)
    barcode: str = Field(min_length=1)
    source_command_code: str = Field(min_length=1)


@ecs_event("SCAN_COMPLETED", device_role="ARM02", data=ScanCompletedData)
async def scan_completed(ctx: EcsEventContext, payload: ScanCompletedData) -> None:
    action = await ctx.session.scalar(
        select(OpeningAction)
        .where(OpeningAction.command_code == payload.source_command_code)
        .with_for_update()
    )
    if action is None or action.kind != "PICK_AND_PUT":
        ctx.note("OPENING_ACTION_NOT_FOUND", source_command_code=payload.source_command_code)
        return
    if action.state not in {"SENT", "APPLIED"} or action.device_code != ctx.device_code:
        ctx.note("OPENING_ACTION_NOT_ELIGIBLE", source_command_code=payload.source_command_code)
        return
    if action.carton_id is not None:
        if action.carton_id != payload.barcode:
            ctx.note("OPENING_CARTON_CONFLICT", carton_id=action.carton_id)
        return
    task = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == action.task_id).with_for_update()
    )
    if task is None or task.state != "STARTED":
        ctx.note("OPENING_TASK_NOT_FOUND", task_id=action.task_id)
        return
    action.carton_id = payload.barcode
    cover_type = (action.request_data or {}).get("cover_type")
    if cover_type == "UPPER":
        task.upper_carton_id = payload.barcode
    elif cover_type == "LOWER":
        task.lower_carton_id = payload.barcode
    else:
        ctx.note("OPENING_COVER_TYPE_MISSING", action_id=action.id)
