from pydantic import Field

from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import CallbackContext, callback_operation


class TaskQuantityUpdated(CallbackPayload):
    task_id: str = Field(min_length=1)
    task_version: int = Field(gt=0)
    requested_sets: int = Field(gt=0)


async def accept(ctx: CallbackContext, payload: TaskQuantityUpdated):
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.quantity_updated@v1", data=TaskQuantityUpdated, echo_keys=("task_id",)
)(accept)
