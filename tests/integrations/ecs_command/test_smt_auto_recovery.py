import asyncio
import json
import time
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from sqlalchemy import select

from app.core.identifiers import uuid7
from app.integrations.ecs_command.service import CommandOwner
from app.models import EcsCommand, ReliableMessage
from tests.helpers import EcsMove, loopback_app, simulator_sender


async def test_smt_auto_held_unstarted_command_requeues_after_ecs_recovery(ecs):
    peer = FastAPI()
    requests = []

    @peer.post("/api/v1/device/command")
    async def command(request: Request):
        requests.append(await request.body())
        return {"code": 200, "message": "ACK"}

    async with loopback_app(peer) as origin:
        ecs.routes.origin = origin
        async with ecs.factory.begin() as session:
            original = await ecs.service.create(
                session,
                owner=CommandOwner("smt_auto"),
                call_key=str(uuid7()),
                device_code="D1",
                timeout_ms=30000,
                command=EcsMove(qty=1),
            )
            message = await session.scalar(
                select(ReliableMessage).where(ReliableMessage.operation_id == original.command_code)
            )
            command_row = await session.get(EcsCommand, original.command_code)
            message.status = "HELD"
            message.pause_reason = "LEASE_INTERRUPTED"
            message.next_attempt_at = None
            message.lease_not_started = True
            message.dispatch_started_at = None
            message.delivery_uncertain = False
            command_row.status = "RECONCILING"
            command_row.hold_reason = "LEASE_INTERRUPTED"

        now = datetime.now(UTC)
        async with simulator_sender(ecs, (origin,)) as sender:
            sender.clock = sender.store.clock = lambda: now
            assert await sender.store.maintain_snapshots(10, ecs.targets, time.monotonic() + 3) == 1
            async with ecs.factory() as session:
                message = await session.get(ReliableMessage, original.message_id)
                assert (message.status, message.pause_reason) == ("PENDING", None)
                assert message.dispatch_started_at is None
            assert await sender.tick(maintain=False) == 1
            await asyncio.gather(*sender.inflight)

        assert len(requests) == 1
        assert json.loads(requests[0])["command_code"] == original.command_code
        async with ecs.factory() as session:
            message = await session.get(ReliableMessage, original.message_id)
            assert message.status == "DONE"
            command_row = await session.get(EcsCommand, original.command_code)
            assert command_row.status == "WAITING_RESULT"
