"""Report station facts once in the ECS receiver's transaction."""

from pydantic import Field
from sqlalchemy import select

from app.core.identifiers import uuid7
from app.integrations.ecs_callback import CallbackPayload, EcsEventContext
from app.models import WorkLine

from ..models import OpeningTask
from ..request.opening_machine_station_event_report_v1 import StationEventReport


class StationSignal(CallbackPayload):
    location: str = Field(min_length=1)
    start_operation_id: str | None = Field(default=None, min_length=1)


async def report(ctx: EcsEventContext, payload: StationSignal, event_type: str) -> None:
    from app.businesses.runtime import require_runtime

    if payload.location != ctx.device_role:
        ctx.note("OPENING_STATION_MISMATCH")
        return
    line = await ctx.session.scalar(
        select(WorkLine.line_code).where(WorkLine.id == ctx.work_line_id)
    )
    if event_type == "PALLETS_EMPTY" or payload.start_operation_id is not None:
        if not payload.start_operation_id or not await ctx.session.scalar(
            select(OpeningTask.id).where(
                OpeningTask.workline_code == line,
                OpeningTask.state == "STARTED",
                OpeningTask.started_operation_id == payload.start_operation_id,
            )
        ):
            ctx.note("OPENING_STATION_TASK_MISMATCH")
            return
    service = require_runtime(ctx).services["opening_machine"]
    await service.capabilities.wms.send(
        ctx.session,
        StationEventReport(
            workline_code=line,
            event_type=event_type,
            location=payload.location,
            occurred_at=ctx.timestamp,
        ),
        operation_id=str(uuid7()),
    )
