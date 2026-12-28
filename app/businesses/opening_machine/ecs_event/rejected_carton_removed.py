"""Only a confirmed outbound refusal can be released by removal of its original box."""

from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app.integrations.ecs_callback import CallbackPayload, EcsEventContext, ecs_event
from app.models import WorkLine

from ..models import OpeningAction, OpeningTask


class RejectedCartonRemoved(CallbackPayload):
    location: Literal["STATION_INPUT01"]
    source_command_code: str = Field(min_length=1)


@ecs_event("REJECTED_CARTON_REMOVED", device_role="NG_BUFFER", data=RejectedCartonRemoved)
async def removed(ctx: EcsEventContext, payload: RejectedCartonRemoved) -> None:
    row = (
        await ctx.session.execute(
            select(OpeningAction, OpeningTask)
            .join(OpeningTask, OpeningTask.task_id == OpeningAction.task_id)
            .join(WorkLine, WorkLine.line_code == OpeningTask.workline_code)
            .where(
                WorkLine.id == ctx.work_line_id,
                OpeningTask.state == "STARTED",
                OpeningTask.wait_reason == "OUTBOUND_REJECTED",
                OpeningAction.kind == "PICK_AND_PUT",
                OpeningAction.state == "APPLIED",
                OpeningAction.pending.is_(True),
                OpeningAction.command_code == payload.source_command_code,
            )
            .with_for_update()
        )
    ).one_or_none()
    if row is None or row[0].request_data.get("validation_error") != "OUTBOUND_REJECTED":
        ctx.note("OPENING_REMOVAL_NOT_ELIGIBLE")
        return
    pick, task = row
    pick.request_data = {**pick.request_data, "removed": True, "removal_receipt": ctx.receipt_id}
    pick.pending = False
    task.wait_reason = None
    task.pending = True
