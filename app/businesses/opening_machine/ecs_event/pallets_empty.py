from app.integrations.ecs_callback import EcsEventContext, ecs_event

from ._station import StationSignal, report


@ecs_event("PALLETS_EMPTY", device_role="STATION_A", data=StationSignal)
@ecs_event("PALLETS_EMPTY", device_role="STATION_B", data=StationSignal)
async def pallets_empty(ctx: EcsEventContext, payload: StationSignal) -> None:
    await report(ctx, payload, "PALLETS_EMPTY")
