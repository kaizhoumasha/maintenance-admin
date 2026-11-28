from pydantic import Field
from sqlalchemy import select

from app.businesses.opening_machine.models import OpeningTask
from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import CallbackContext, Conflict, callback_operation


class TaskCompleted(CallbackPayload):
    task_id: str = Field(min_length=1)
    product_code: str = Field(min_length=1)
    supply_report_operation_id: str = Field(min_length=1)


async def accept(ctx: CallbackContext, payload: TaskCompleted):
    task = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == payload.task_id)
    )
    if task is None or task.completed_operation_id is not None:
        raise Conflict({"task_id": payload.task_id, "reason_code": "STATE_CONFLICT"})
    task.completed_operation_id = ctx.operation_id
    task.pending = True
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.completed@v1", data=TaskCompleted, echo_keys=("task_id",)
)(accept)
