"""Explicit local commissioning resources. Never repoint a registered device."""

from urllib.parse import urlsplit

from sqlalchemy import select

from app.businesses.opening_machine.models import OpeningTask
from app.core.identifiers import uuid7
from app.models import Device, DeviceRoute, WorkLine

LINE = "OPEN-MOCK-01"
DEVICES = {
    "ARM01": "MOCK-ARM01",
    "ARM02": "MOCK-ARM02",
    "CARTON_SCAN": "MOCK-SCAN1",
    "BEFORE_WORK": "MOCK-ROLL",
    "NG_BUFFER": "MOCK-NG",
    "WORK": "MOCK-WORK",
    "REMAINING_BUFFER": "MOCK-BUFFER",
    "COMPLETION": "MOCK-CLOSE",
}
POSITIONS = {
    "UPPER_SOURCE": "STATION_A",
    "LOWER_SOURCE": "STATION_B",
    "CARTON_INLET": "STATION_INPUT01",
    "CARTON_SCAN": "OP-STATION_SCAN1",
    "WORK_POSITION": "OP-WORK01",
    "REMAINING_BUFFER": "OP-BUFFER01",
    "NG_BUFFER": "OP-NG01",
}


async def task_wait_reason(session, task_id: str) -> str | None:
    return await session.scalar(
        select(OpeningTask.wait_reason).where(
            OpeningTask.workline_code == LINE, OpeningTask.task_id == task_id
        )
    )


async def mock_origin(session):
    line = await session.scalar(select(WorkLine).where(WorkLine.line_code == LINE))
    if (
        not line
        or not line.is_enabled
        or line.business_code != "opening_machine"
        or line.device_bindings != DEVICES
        or line.position_bindings != POSITIONS
    ):
        return None
    routes = (
        await session.execute(
            select(Device.device_code, DeviceRoute.ecs_origin)
            .join(DeviceRoute, Device.current_route_id == DeviceRoute.id)
            .where(Device.work_line_id == line.id, Device.device_code == DeviceRoute.device_code)
        )
    ).all()
    if {code for code, _ in routes} != set(DEVICES.values()) or len(
        {origin for _, origin in routes}
    ) != 1:
        return None
    origin = routes[0].ecs_origin
    try:
        port = urlsplit(origin).port
    except ValueError:
        return None
    return origin if port and origin == f"http://127.0.0.1:{port}" else None


async def prepare_line(session, port: int):
    if not 1 <= port <= 65535:
        raise ValueError("Invalid ECS port")
    origin = f"http://127.0.0.1:{port}"
    if await mock_origin(session) == origin:
        return
    if await session.scalar(
        select(WorkLine.id).where(WorkLine.line_code == LINE)
    ) or await session.scalar(select(Device.id).where(Device.device_code.in_(DEVICES.values()))):
        raise ValueError("Existing mock line or device conflicts with requested configuration")
    line = WorkLine(
        line_code=LINE,
        line_name="开箱机本地联调",
        business_code="opening_machine",
        device_bindings=DEVICES,
        position_bindings=POSITIONS,
    )
    session.add(line)
    await session.flush()
    for code in DEVICES.values():
        route = DeviceRoute(id=str(uuid7()), device_code=code, ecs_origin=origin)
        session.add(route)
        await session.flush()
        session.add(
            Device(
                device_code=code, display_name=code, work_line_id=line.id, current_route_id=route.id
            )
        )
