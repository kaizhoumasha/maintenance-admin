from pydantic import Field

from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import CallbackContext


class TaskRef(CallbackPayload):
    task_id: str = Field(min_length=1)


async def accept(ctx: CallbackContext, payload: TaskRef):
    return {"task_id": payload.task_id}
