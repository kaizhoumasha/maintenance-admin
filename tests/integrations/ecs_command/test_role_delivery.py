import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from sqlalchemy import delete, select

from app.integrations import history as history_records
from app.integrations.ecs_command import compile_commands
from app.integrations.ecs_command.lifecycle import EcsLifecycle
from app.integrations.ecs_command.protocol import PROTOCOL
from app.models import Device, DeviceRoute, EcsCommand, WorkLine
from app.reliable.store import MessageStore
from app.services.device_routes import DeviceRoutes
from tests.helpers import EcsMove, add_bound_device, loopback_app, simulator_sender


@pytest.fixture
async def role_device(ecs):
    from app.core.identifiers import uuid7

    code = "role-" + uuid7().hex
    async with ecs.factory.begin() as session:
        line, device, route = await add_bound_device(session, code, "http://127.0.0.1:45841")
        line_id, device_id, route_id = line.id, device.id, route.id
    ecs.service.routes = DeviceRoutes(
        compile_commands(EcsMove)[0],
        annexes=ecs.service.annexes,
    )
    try:
        yield SimpleNamespace(
            ecs=ecs, code=code, line_id=line_id, device_id=device_id, route_id=route_id
        )
    finally:
        async with ecs.factory.begin() as session:
            await session.execute(delete(Device).where(Device.id == device_id))
            await session.execute(delete(DeviceRoute).where(DeviceRoute.id == route_id))
            await session.execute(delete(WorkLine).where(WorkLine.id == line_id))


async def create(device, key):
    ecs = device.ecs
    async with ecs.factory.begin() as session:
        return await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key=key,
            device_code=device.code,
            timeout_ms=30000,
            command=EcsMove.model_validate({"qty": 1}),
        )


async def test_loopback_only_receives_commands_from_current_configuration(role_device):
    from app.models import EcsCommand

    ecs = role_device.ecs
    peer = FastAPI()
    received = []

    @peer.post("/api/v1/device/command")
    async def command(request: Request):
        received.append(await request.json())
        return {"code": 200, "message": "ACK"}

    async with loopback_app(peer) as origin:
        async with ecs.factory.begin() as session:
            route = await session.get(DeviceRoute, role_device.route_id)
            route.ecs_origin = origin
        original = await create(role_device, "old")
        async with ecs.factory.begin() as session:
            line = await session.get(WorkLine, role_device.line_id, with_for_update=True)
            line.version += 1
        async with simulator_sender(ecs, {origin}) as sender:
            await sender.tick()
            async with asyncio.timeout(5):
                await asyncio.gather(*list(sender.inflight))
            assert received == []
            current = await create(role_device, "current")
            await sender.tick()
            async with asyncio.timeout(5):
                await asyncio.gather(*list(sender.inflight))
        assert [row["command_code"] for row in received] == [current.command_code]
        async with ecs.factory() as session:
            command_table = EcsCommand
            old = await session.scalar(
                select(command_table).where(command_table.command_code == original.command_code)
            )
            assert old.hold_reason == "AUTHORIZATION_REVOKED"
            assert (
                await ecs.service.get_by_call(session, owner=ecs.owner, call_key="old")
            ).command_code == original.command_code
