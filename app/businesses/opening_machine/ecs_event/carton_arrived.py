"""Persist the business location of an opening-machine carton."""

from typing import Annotated, Literal

from pydantic import Field
from sqlalchemy import or_, select, text

from app.integrations.ecs_callback import CallbackPayload, EcsEventContext, ecs_event

from ..models import OpeningCarton, OpeningTask


class CartonArrivedData(CallbackPayload):
    location: Literal["OP-WORK01", "OP-BUFFER01"]
    carton_id: Annotated[str, Field(min_length=1)]
    cover_type: Literal["UPPER", "LOWER"]
    barcode: Annotated[str, Field(min_length=1)]
    source_command_code: Annotated[str, Field(min_length=1)]
    buffer_no: Annotated[int, Field(strict=True, ge=1, le=4)] | None = None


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
    if hasattr(ctx.session, "scalars"):
        occupied = (
            await ctx.session.scalars(
                select(OpeningCarton)
                .where(
                    OpeningCarton.location == payload.location,
                    OpeningCarton.carton_id != payload.carton_id,
                    OpeningCarton.state.in_(("AT_WORK", "CACHED")),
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
    carton.location = payload.location
    carton.state = "CACHED" if payload.location == "OP-BUFFER01" else "AT_WORK"
    carton.source_command_code = payload.source_command_code
    task = await ctx.session.scalar(
        select(OpeningTask).where(OpeningTask.task_id == carton.task_id).with_for_update()
    )
    if task is not None:
        if carton.cover_type == "UPPER":
            task.upper_carton_id = carton.carton_id
        else:
            task.lower_carton_id = carton.carton_id
        task.pending = True


ecs_event("CARTON_ARRIVED", device_role="WORK", data=CartonArrivedData)(carton_arrived)
ecs_event("CARTON_ARRIVED", device_role="REMAINING_BUFFER", data=CartonArrivedData)(carton_arrived)
