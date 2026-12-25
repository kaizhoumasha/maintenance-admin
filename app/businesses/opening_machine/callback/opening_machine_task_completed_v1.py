from pydantic import Field
from sqlalchemy import select

from app.businesses.opening_machine.models import OpeningSupplyEntry, OpeningTask
from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import CallbackContext, Conflict, callback_operation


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
    if not await ctx.session.scalar(
        select(OpeningSupplyEntry.id).where(
            OpeningSupplyEntry.task_id == task.task_id,
            OpeningSupplyEntry.operation_id == payload.supply_report_operation_id,
        )
    ):
        raise Conflict({"task_id": payload.task_id, "reason_code": "REFERENCE_CONFLICT"})
    task.completed_operation_id = ctx.operation_id
    task.state = "COMPLETED"
    task.pending = True
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.completed@v1", data=TaskCompleted, echo_keys=("task_id",)
)(accept)
