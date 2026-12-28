from app.integrations.ecs_callback import EcsEventContext, ecs_event

from ._station import StationSignal, report


@ecs_event("PALLETS_FULL", device_role="STATION_C", data=StationSignal)
@ecs_event("PALLETS_FULL", device_role="STATION_D", data=StationSignal)
async def pallets_full(ctx: EcsEventContext, payload: StationSignal) -> None:
    await report(ctx, payload, "PALLETS_FULL")
