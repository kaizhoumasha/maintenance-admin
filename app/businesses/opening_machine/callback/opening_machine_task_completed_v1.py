from pydantic import Field

from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import CallbackContext, callback_operation


class TaskCompleted(CallbackPayload):
    task_id: str = Field(min_length=1)
    product_code: str = Field(min_length=1)
    supply_report_operation_id: str = Field(min_length=1)


async def accept(ctx: CallbackContext, payload: TaskCompleted):
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.completed@v1", data=TaskCompleted, echo_keys=("task_id",)
)(accept)
