from sqlalchemy import select

from app.businesses.opening_machine.models import OpeningTask
from app.integrations.wms_callback.registry import CallbackContext, Conflict, callback_operation

from ._common import TaskRef


async def accept(ctx: CallbackContext, payload: TaskRef):
    task = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == payload.task_id)
    )
    if task is None or task.state != "QUEUED":
        raise Conflict({"task_id": payload.task_id, "reason_code": "STATE_CONFLICT"})
    task.state = "CANCELLED"
    task.pending = False
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.cancelled@v1", data=TaskRef, echo_keys=("task_id",)
)(accept)
