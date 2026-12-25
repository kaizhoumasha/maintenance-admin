from typing import Annotated

from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.businesses.opening_machine.models import OpeningTask
from app.core.identifiers import uuid7
from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_callback.registry import CallbackContext, Conflict, callback_operation


class TaskIssued(CallbackPayload):
    task_id: str = Field(min_length=1)
    workline_code: str = Field(min_length=1)
    product_code: str = Field(min_length=1)
    requested_sets: Annotated[int, Field(strict=True, gt=0)] | None = None
    upper_qty: Annotated[int, Field(strict=True, gt=0)] | None = None
    lower_qty: Annotated[int, Field(strict=True, gt=0)] | None = None
    task_version: Annotated[int, Field(strict=True, gt=0)]
    dispatch_sequence: Annotated[int, Field(strict=True, gt=0)]

    @model_validator(mode="after")
    def normalize_quantities(self):
        if self.requested_sets is None:
            if self.upper_qty is None or self.lower_qty is None:
                raise ValueError("requested_sets or both upper_qty and lower_qty are required")
            self.requested_sets = max(self.upper_qty, self.lower_qty)
        return self


def _same_issue(existing: OpeningTask, payload: TaskIssued) -> bool:
    return (
        existing.task_version == payload.task_version
        and existing.requested_sets == payload.requested_sets
        and existing.product_code == payload.product_code
        and existing.workline_code == payload.workline_code
        and existing.dispatch_sequence == payload.dispatch_sequence
        and (existing.upper_qty or existing.requested_sets)
        == (payload.upper_qty or payload.requested_sets)
        and (existing.lower_qty or existing.requested_sets)
        == (payload.lower_qty or payload.requested_sets)
    )


async def accept(ctx: CallbackContext, payload: TaskIssued):
    from app.businesses.runtime import bind_callback_business

    bind_callback_business(ctx, "opening_machine")
    existing = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == payload.task_id)
    )
    if existing is not None:
        if not _same_issue(existing, payload):
            raise Conflict({"task_id": payload.task_id, "reason_code": "STATE_CONFLICT"}) from None
        return {"task_id": payload.task_id}
    try:
        async with ctx.session.begin_nested():
            ctx.session.add(
                OpeningTask(
                    id=str(uuid7()),
                    task_id=payload.task_id,
                    workline_code=payload.workline_code,
                    product_code=payload.product_code,
                    task_version=payload.task_version,
                    requested_sets=payload.requested_sets,
                    dispatch_sequence=payload.dispatch_sequence,
                    upper_qty=payload.upper_qty or payload.requested_sets,
                    lower_qty=payload.lower_qty or payload.requested_sets,
                    pending=True,
                    source_event_receipt_id=ctx.receipt_id,
                )
            )
            await ctx.session.flush()
    except IntegrityError:
        existing = await ctx.session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == payload.task_id)
        )
        if existing is None:
            raise
        if not _same_issue(existing, payload):
            raise Conflict({"task_id": payload.task_id, "reason_code": "STATE_CONFLICT"}) from None
    return {"task_id": payload.task_id}


handler = callback_operation(
    "opening_machine.task.issued@v1", data=TaskIssued, echo_keys=("task_id",)
)(accept)
