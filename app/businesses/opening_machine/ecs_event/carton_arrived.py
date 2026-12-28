"""Persist the business location of an opening-machine carton."""

from typing import Annotated, Literal

from pydantic import Field
from sqlalchemy import or_, select, text

from app.integrations.ecs_callback import CallbackPayload, EcsEventContext, ecs_event
from app.models import WorkLine

from ..models import OpeningAction, OpeningCarton, OpeningTask


class ArrivalIdentity(CallbackPayload):
    carton_id: Annotated[str, Field(min_length=1)]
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
    buffer_no: Annotated[int, Field(strict=True, ge=1, le=1)] | None = None


async def carton_arrived(ctx: EcsEventContext, payload: CartonArrivedData) -> None:
    bind = ctx.session.get_bind() if hasattr(ctx.session, "get_bind") else None
    if bind is not None and bind.dialect.name == "postgresql":
        await ctx.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"opening_machine:carton_location:{payload.location}"},
        )
    carton = await ctx.session.scalar(
        select(OpeningCarton)
        .where(
            or_(
                OpeningCarton.carton_id == payload.carton_id,
                OpeningCarton.barcode == payload.barcode,
            )
        )
        .with_for_update()
    )
    if carton is None:
        ctx.note("OPENING_CARTON_NOT_FOUND", carton_id=payload.carton_id)
        return
    if carton.carton_id != payload.carton_id or carton.barcode != payload.barcode:
        ctx.note("OPENING_CARTON_IDENTITY_CONFLICT", carton_id=payload.carton_id)
        return
    if carton.cover_type != payload.cover_type:
        ctx.note("OPENING_CARTON_COVER_CONFLICT", carton_id=payload.carton_id)
        return
    if payload.location == "OP-BUFFER01" and payload.buffer_no is None:
        ctx.note("OPENING_CARTON_BUFFER_NUMBER_MISSING", carton_id=payload.carton_id)
        return
    if payload.location == "OP-WORK01" and payload.buffer_no is not None:
        ctx.note("OPENING_CARTON_BUFFER_NUMBER_UNEXPECTED", carton_id=payload.carton_id)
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
                    OpeningCarton.carton_id != payload.carton_id,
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
    elif not work and carton.state == "AT_WORK":
        kind = "CARTON_LOAD_REQUEST"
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
    # Existing installations echo the individual action code. v1.19 keeps the
    # ARM01 identity across moves, including those on a later work order.
    action = await ctx.session.scalar(
        eligible.where(OpeningAction.command_code == payload.source_command_code)
    )
    if action is None:
        origin = await ctx.session.scalar(
            select(OpeningAction.id).where(
                OpeningAction.kind == "OPEN_CARTON",
                OpeningAction.task_id == carton.task_id,
                OpeningAction.carton_id == carton.carton_id,
                OpeningAction.request_data["source_command_code"].as_string()
                == payload.source_command_code,
            )
        )
        if origin is not None:
            # Never apply a delayed arrival from a previous visit. The ECS
            # timestamp is frozen on retries. Ambiguous visits require review.
            matches = (await ctx.session.scalars(eligible.limit(2))).all()
            if len(matches) == 1:
                candidate = matches[0]
                issued = candidate.request_data.get("issued_at_ms")
                if type(issued) is int and ctx.timestamp >= issued:
                    action = candidate
    if action is None or (
        kind == "OPEN_CARTON" and action.command_code != carton.source_command_code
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
        if action.state == "APPLIED" and carton.source_command_code != action.command_code:
            # Old settled loads retained their input source. Reserve the buffer
            # until the worker verifies the original Result under the command lock.
            if action.pending or (
                carton.source_command_code is not None
                and carton.source_command_code != action.request_data.get("source_command_code")
            ):
                ctx.note("OPENING_ARRIVAL_SOURCE_CONFLICT", carton_id=carton.carton_id)
                return
            action.request_data = {
                **action.request_data,
                "cache_arrived": True,
                "settled_cache_arrival": True,
            }
            action.pending = True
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
    elif kind == "OPEN_CARTON" or action.state == "SENT":
        # The event may arrive before the worker consumes the command Result.
        arrival_flag = "work_arrived" if work else "cache_arrived"
        action.request_data = {**action.request_data, arrival_flag: True}
    else:
        carton.location = payload.location
        carton.state = "AT_WORK" if work else "CACHED"
        carton.source_command_code = action.command_code
        setattr(task, f"{carton.cover_type.lower()}_carton_id", carton.carton_id)
    task.pending = True


ecs_event("CARTON_ARRIVED", device_role="WORK", data=CartonArrivedData)(carton_arrived)
ecs_event("CARTON_ARRIVED", device_role="REMAINING_BUFFER", data=CartonArrivedData)(carton_arrived)
