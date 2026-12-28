from typing import Annotated

from pydantic import Field, model_validator
from sqlalchemy import select

from app.businesses.opening_machine.models import OpeningTask
from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import CallbackContext, Conflict, callback_operation


class TaskQuantityUpdated(CallbackPayload):
    task_id: str = Field(min_length=1)
    task_version: Annotated[int, Field(strict=True, gt=0)]
    requested_sets: Annotated[int, Field(strict=True, gt=0)] | None = None
    upper_qty: Annotated[int, Field(strict=True, gt=0)] | None = None
    lower_qty: Annotated[int, Field(strict=True, gt=0)] | None = None

    @model_validator(mode="after")
    def normalize_quantities(self):
        if self.requested_sets is None:
            if self.upper_qty is None or self.lower_qty is None:
                raise ValueError("requested_sets or both upper_qty and lower_qty are required")
            self.requested_sets = max(self.upper_qty, self.lower_qty)
        return self


async def accept(ctx: CallbackContext, payload: TaskQuantityUpdated):
    task = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == payload.task_id).with_for_update()
    )
    if task is None or task.state != "QUEUED" or payload.task_version != task.task_version + 1:
        raise Conflict({"task_id": payload.task_id, "reason_code": "STATE_CONFLICT"})
    task.task_version = payload.task_version
    task.requested_sets = payload.requested_sets
    task.upper_qty = payload.upper_qty or payload.requested_sets
    task.lower_qty = payload.lower_qty or payload.requested_sets
    task.wait_reason = None
    task.pending = True
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.quantity_updated@v1", data=TaskQuantityUpdated, echo_keys=("task_id",)
)(accept)
