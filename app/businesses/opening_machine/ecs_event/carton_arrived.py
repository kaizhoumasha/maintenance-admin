"""Persist the business location of an opening-machine carton."""

from typing import Annotated, Literal

from pydantic import Field
from sqlalchemy import select, text

from app.integrations.ecs_callback import CallbackPayload, EcsEventContext, ecs_event
from app.models import WorkLine

from ..models import OpeningAction, OpeningCarton, OpeningTask


class ArrivalIdentity(CallbackPayload):
    carton_id: Annotated[str, Field(min_length=1)] | None = None
    cover_type: Literal["UPPER", "LOWER"]
    barcode: Annotated[str, Field(min_length=1)]
    source_command_code: Annotated[str, Field(min_length=1)]


class TransitArrival(ArrivalIdentity):
    location: Literal["OP-BUFFER_BEFORE_WORK"]


@ecs_event("CARTON_ARRIVED", device_role="BEFORE_WORK", data=TransitArrival)
async def transit_arrived(ctx: EcsEventContext, payload: TransitArrival) -> None:
    # This roller position is internal to ECS. The receiver persists the receipt.
    return


class CartonArrivedData(ArrivalIdentity):
    location: Literal["OP-WORK01", "OP-BUFFER01"]
    buffer_no: Annotated[int, Field(strict=True, ge=1, le=4)] | None = None


async def carton_arrived(ctx: EcsEventContext, payload: CartonArrivedData) -> None:
    carton_identity = payload.carton_id or payload.barcode
    bind = ctx.session.get_bind() if hasattr(ctx.session, "get_bind") else None
    if bind is not None and bind.dialect.name == "postgresql":
        await ctx.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"opening_machine:carton_location:{payload.location}"},
        )
    identity_filter = (
        OpeningCarton.carton_id == payload.carton_id
        if payload.carton_id is not None
        else OpeningCarton.barcode == payload.barcode
    )
    carton = await ctx.session.scalar(
        select(OpeningCarton).where(identity_filter).with_for_update()
    )
    if carton is None:
        ctx.note("OPENING_CARTON_NOT_FOUND", carton_id=carton_identity)
        return
    if (
        payload.carton_id is not None and carton.carton_id != payload.carton_id
    ) or carton.barcode != payload.barcode:
        ctx.note("OPENING_CARTON_IDENTITY_CONFLICT", carton_id=carton_identity)
        return
    if carton.cover_type != payload.cover_type:
        ctx.note("OPENING_CARTON_COVER_CONFLICT", carton_id=carton_identity)
        return
    if payload.location == "OP-BUFFER01" and payload.buffer_no is None:
        ctx.note("OPENING_CARTON_BUFFER_NUMBER_MISSING", carton_id=carton_identity)
        return
    if payload.location == "OP-WORK01" and payload.buffer_no is not None:
        ctx.note("OPENING_CARTON_BUFFER_NUMBER_UNEXPECTED", carton_id=carton_identity)
        return
    work = payload.location == "OP-WORK01"
    if ctx.device_role != ("WORK" if work else "REMAINING_BUFFER"):
        ctx.note("OPENING_ARRIVAL_SOURCE_CONFLICT", carton_id=carton.carton_id)
        return
    line_code = select(WorkLine.line_code).where(WorkLine.id == ctx.work_line_id).scalar_subquery()
    if hasattr(ctx.session, "scalars"):
        # A reported carton already occupies the platform even if the worker has
        # not consumed OPEN_CARTON SUCCESS yet.
        arrived = (
            select(OpeningAction.id)
            .where(
                OpeningAction.carton_id == OpeningCarton.carton_id,
                OpeningAction.state.in_(("SENT", "APPLIED")),
                (OpeningAction.pending.is_(True) | (OpeningAction.state == "SENT")),
                OpeningAction.request_data["work_arrived" if work else "cache_arrived"]
                .as_boolean()
                .is_(True),
            )
            .exists()
        )
        occupied = (
            await ctx.session.scalars(
                select(OpeningCarton)
                .join(OpeningTask, OpeningTask.task_id == OpeningCarton.task_id)
                .where(
                    OpeningTask.workline_code == line_code,
                    OpeningCarton.carton_id != carton.carton_id,
                    (
                        (OpeningCarton.location == payload.location)
                        & OpeningCarton.state.in_(("AT_WORK", "CACHED"))
                    )
                    | arrived,
                )
                .with_for_update()
            )
        ).first()
        if occupied is not None:
            ctx.note(
                "OPENING_CARTON_LOCATION_OCCUPIED",
                location=payload.location,
                carton_id=occupied.carton_id,
            )
            return
    if carton.state == "CONSUMED":
        ctx.note("OPENING_CARTON_ALREADY_CONSUMED", carton_id=carton.carton_id)
        return
    if (work and carton.state == "AT_WORK") or (not work and carton.state == "CACHED"):
        return
    if work and carton.state == "RESERVED":
        kind = "OPEN_CARTON"
    elif work and carton.state == "CACHED":
        kind = "MOVE_BACKWARD"
    elif not work and carton.state in ("AT_WORK", "RESERVED"):
        open_action = await ctx.session.scalar(
            select(OpeningAction.id)
            .join(OpeningTask, OpeningTask.task_id == OpeningAction.task_id)
            .where(
                OpeningTask.workline_code == line_code,
                OpeningTask.state == "STARTED",
                OpeningAction.kind == "OPEN_CARTON",
                OpeningAction.carton_id == carton.carton_id,
                OpeningAction.state.in_(("SENT", "APPLIED")),
            )
        )
        if open_action is None:
            ctx.note("OPENING_ACTION_NOT_ELIGIBLE", carton_id=carton.carton_id)
            return
        kind = "OPEN_CARTON"
    else:
        ctx.note("OPENING_ARRIVAL_SOURCE_CONFLICT", carton_id=carton.carton_id)
        return

    # The action belongs to the consuming order. The carton retains its original order.
    eligible = (
        select(OpeningAction)
        .join(OpeningTask, OpeningTask.task_id == OpeningAction.task_id)
        .where(
            OpeningTask.workline_code == line_code,
            OpeningTask.state == "STARTED",
            OpeningAction.kind == kind,
            OpeningAction.carton_id == carton.carton_id,
            OpeningAction.state.in_(("SENT", "APPLIED")),
        )
        .with_for_update()
    )
    action = await ctx.session.scalar(eligible)
    event_source_commands = (
        {action.command_code, carton.source_command_code}
        if action is not None and kind == "MOVE_BACKWARD"
        else {carton.source_command_code}
    )
    if (
        action is None
        or payload.source_command_code not in event_source_commands
        or action.request_data.get("source_command_code", carton.source_command_code)
        != carton.source_command_code
        or (
            "issued_at_ms" in action.request_data
            and ctx.timestamp < action.request_data["issued_at_ms"]
        )
    ):
        ctx.note("OPENING_ACTION_NOT_ELIGIBLE", carton_id=carton.carton_id)
        return
    task = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == action.task_id).with_for_update()
    )
    if task is None:
        return
    if not work:
        if carton.location == "OP-BUFFER01":
            # Legacy settlement left AT_WORK at the buffer. A repeated arrival
            # cannot replace the worker's locked checks or change legacy pending.
            return
        other = "lower" if carton.cover_type == "UPPER" else "upper"
        if getattr(task, f"{other}_processed_qty") >= (
            getattr(task, f"{other}_qty") or task.requested_sets
        ):
            ctx.note("OPENING_FINAL_CARTON_STAYS_AT_WORK", carton_id=carton.carton_id)
            return
        # Cache arrival supersedes the work position, including before Result consumption.
        action.request_data = {**action.request_data, "work_arrived": False, "cache_arrived": True}
        carton.location = "OP-BUFFER01"
        carton.state = "CACHED"
        if action.request_data.get("settled"):
            action.pending = False
            setattr(task, f"{carton.cover_type.lower()}_carton_id", carton.carton_id)
        task.pending = True
        return
    if kind == "MOVE_BACKWARD" and action.state == "APPLIED" and not action.pending:
        # An old worker could clear pending before arrival. A later load makes
        # this event a replay, even if the carton is now back in the buffer.
        if await ctx.session.scalar(
            select(OpeningAction.id).where(
                OpeningAction.task_id == action.task_id,
                OpeningAction.carton_id == carton.carton_id,
                OpeningAction.kind == "CARTON_LOAD_REQUEST",
            )
        ):
            ctx.note("OPENING_ACTION_NOT_ELIGIBLE", carton_id=carton.carton_id)
            return
        action.pending = True
        action.request_data = {**action.request_data, "work_arrived": True}
    elif kind == "OPEN_CARTON" and action.state == "APPLIED" and action.request_data.get("settled"):
        carton.location = payload.location
        carton.state = "AT_WORK" if carton.available_pcs else "CONSUMED"
        action.request_data = {**action.request_data, "work_arrived": True}
        action.pending = False
        setattr(task, f"{carton.cover_type.lower()}_carton_id", carton.carton_id)
    elif kind == "OPEN_CARTON" or action.state == "SENT":
        # The event may arrive before the worker consumes the command Result.
        action.request_data = {**action.request_data, "work_arrived": True}
    else:
        carton.location = payload.location
        carton.state = "AT_WORK" if work else "CACHED"
        action.request_data = {**action.request_data, "work_arrived": True}
        setattr(task, f"{carton.cover_type.lower()}_carton_id", carton.carton_id)
    task.pending = True


ecs_event("CARTON_ARRIVED", device_role="WORK", data=CartonArrivedData)(carton_arrived)
ecs_event("CARTON_ARRIVED", device_role="REMAINING_BUFFER", data=CartonArrivedData)(carton_arrived)
