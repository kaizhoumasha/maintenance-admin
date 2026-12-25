from app.integrations.wms_callback.registry import callback_operation

from .opening_machine_task_issued_v1 import TaskIssued
from .opening_machine_task_issued_v1 import accept as accept_issued


async def accept(ctx, payload):
    return await accept_issued(ctx, payload)


handler = callback_operation(
    "opening_machine.task.submit@v1", data=TaskIssued, echo_keys=("task_id",)
)(accept)
