from pydantic import Field
from sqlalchemy import select

from app.businesses.opening_machine.models import OpeningSupplyEntry, OpeningTask
from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import (
    Accepted,
    CallbackContext,
    Conflict,
    callback_operation,
)


class TaskCompleted(CallbackPayload):
    task_id: str = Field(min_length=1)
    product_code: str = Field(min_length=1)
    supply_report_operation_id: str = Field(min_length=1)


async def accept(ctx: CallbackContext, payload: TaskCompleted):
    task = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == payload.task_id).with_for_update()
    )
    if task is None or task.completed_operation_id is not None:
        raise Conflict({"task_id": payload.task_id, "reason_code": "STATE_CONFLICT"})
    if task.state != "STARTED" or task.product_code != payload.product_code:
        raise Conflict({"task_id": payload.task_id, "reason_code": "STATE_CONFLICT"})
    if task.supply_report_operation_id != payload.supply_report_operation_id:
        raise Conflict({"task_id": payload.task_id, "reason_code": "REFERENCE_CONFLICT"})
    entries = (
        await ctx.session.scalars(
            select(OpeningSupplyEntry)
            .where(OpeningSupplyEntry.task_id == task.task_id)
            .with_for_update()
        )
    ).all()
    if not entries or any(entry.pending for entry in entries):
        raise Conflict({"task_id": payload.task_id, "reason_code": "SUPPLY_REPORT_UNCONFIRMED"})
    if {entry.cover_type for entry in entries} != {"UPPER", "LOWER"}:
        raise Conflict({"task_id": payload.task_id, "reason_code": "SUPPLY_REPORT_INCOMPLETE"})
    if not any(entry.operation_id == payload.supply_report_operation_id for entry in entries):
        raise Conflict({"task_id": payload.task_id, "reason_code": "REFERENCE_CONFLICT"})
    task.completed_operation_id = ctx.operation_id
    task.state = "COMPLETED"
    task.pending = True
    return {"task_id": payload.task_id}


async def recheck(ctx: CallbackContext, payload: TaskCompleted, original_response):
    return Accepted(await accept(ctx, payload))


handler = callback_operation(
    "opening_machine.task.completed@v1",
    data=TaskCompleted,
    echo_keys=("task_id",),
    recheck=recheck,
)(accept)
