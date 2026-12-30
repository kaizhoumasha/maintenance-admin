"""Check line capabilities before sending task.started, without holding locks over HTTP."""

from sqlalchemy import select

from app.integrations import ecs_status
from app.models import Device, DeviceRoute, WorkLine

COMMANDS = {
    "ARM01": "PICK_AND_PUT",
    "ARM02": "OPEN_CARTON",
    "REMAINING_BUFFER": "MOVE_BACKWARD",
}
EVENTS = {
    "CARTON_SCAN": "SCAN_COMPLETED",
    "NG_BUFFER": "REJECTED_CARTON_REMOVED",
    "BEFORE_WORK": "CARTON_ARRIVED",
    "WORK": "CARTON_ARRIVED",
    "REMAINING_BUFFER": "CARTON_ARRIVED",
}


def _routes():
    return (
        select(Device.work_line_id, Device.device_code, DeviceRoute.ecs_origin)
        .join(DeviceRoute, Device.current_route_id == DeviceRoute.id)
        .where(Device.device_code == DeviceRoute.device_code)
    )


async def read_capabilities(session_factory, line_codes):
    if not line_codes:
        return {}
    async with session_factory() as session:
        routes = await session.execute(
            _routes()
            .add_columns(WorkLine.device_bindings)
            .join(WorkLine, Device.work_line_id == WorkLine.id)
            .where(
                WorkLine.line_code.in_(line_codes),
                WorkLine.business_code == "opening_machine",
                WorkLine.is_enabled.is_(True),
            )
        )
        origins = {origin for _, code, origin, bindings in routes if code in bindings.values()}

    devices = {}
    for origin in origins:
        try:
            result = await ecs_status.query(origin)
        except (ecs_status.StatusQueryError, ValueError):
            continue
        for row in result.devices:
            devices[origin, row.device.device_code] = row.device
    return devices


async def lock_devices(session, line_ids, devices):
    # Resolve current routes again after locking the lines, before locking their tasks.
    if not line_ids:
        return {}
    routes = await session.execute(
        _routes()
        .where(Device.work_line_id.in_(line_ids))
        .order_by(Device.id)
        .with_for_update(of=Device)
    )
    bound = {}
    for line_id, code, origin in routes:
        bound.setdefault(line_id, {})[code] = devices.get((origin, code))
    return bound


def admission_error(bindings, completion_device, bound):
    if any(code not in bound for code in bindings.values()):
        return "ECS_BINDING_INCOMPLETE"
    if any(bound[code] is None for code in bindings.values()):
        return "DEVICE_STATUS_UNAVAILABLE"
    for role, code in bindings.items():
        commands = bound[code].supported_commands or ()
        if role in COMMANDS and COMMANDS[role] not in commands:
            return "DEVICE_COMMAND_UNSUPPORTED"
        if code == completion_device and "TASK_COMPLETED" not in commands:
            return "DEVICE_COMMAND_UNSUPPORTED"
        if role in EVENTS and EVENTS[role] not in (bound[code].supported_events or ()):
            return "DEVICE_EVENT_UNSUPPORTED"
    return None
