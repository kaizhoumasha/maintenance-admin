from app.integrations.ecs_callback import EcsEventContext, ecs_event

from ._station import StationSignal, report


@ecs_event("WASTE_FULL", device_role="STATION_E", data=StationSignal)
@ecs_event("WASTE_FULL", device_role="STATION_F", data=StationSignal)
async def waste_full(ctx: EcsEventContext, payload: StationSignal) -> None:
    await report(ctx, payload, "WASTE_FULL")
