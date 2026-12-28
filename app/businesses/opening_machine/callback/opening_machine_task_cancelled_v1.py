from sqlalchemy import select

from app.businesses.opening_machine.models import OpeningAction, OpeningTask
from app.integrations.wms_callback.registry import CallbackContext, Conflict, callback_operation

from ._common import TaskRef


async def accept(ctx: CallbackContext, payload: TaskRef):
    task = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == payload.task_id).with_for_update()
    )
    if task is None or task.state != "QUEUED":
        raise Conflict({"task_id": payload.task_id, "reason_code": "STATE_CONFLICT"})
    if await ctx.session.scalar(
        select(OpeningAction.id).where(OpeningAction.task_id == task.task_id).limit(1)
    ):
        raise Conflict({"task_id": payload.task_id, "reason_code": "ACTION_EXISTS"})
    task.state = "CANCELLED"
    task.wait_reason = None
    task.pending = False
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.cancelled@v1", data=TaskRef, echo_keys=("task_id",)
)(accept)
