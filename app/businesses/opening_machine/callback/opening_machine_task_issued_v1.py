from pydantic import Field

from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import CallbackContext, callback_operation


class TaskIssued(CallbackPayload):
    task_id: str = Field(min_length=1)
    workline_code: str = Field(min_length=1)
    product_code: str = Field(min_length=1)
    requested_sets: int = Field(gt=0)
    task_version: int = Field(gt=0)
    dispatch_sequence: int = Field(gt=0)


async def accept(ctx: CallbackContext, payload: TaskIssued):
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.issued@v1", data=TaskIssued, echo_keys=("task_id",)
)(accept)
