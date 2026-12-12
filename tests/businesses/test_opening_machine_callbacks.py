from contextlib import AsyncExitStack

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.businesses.opening_machine.models import OpeningTask
from app.core.identifiers import uuid7
from app.models import CallbackReceipt


@pytest.fixture(params=["sqlite", "postgres"])
async def callback_db(request, tmp_path, monkeypatch, sqlite_tables):
    from app.main import app
    from tests.migration_helpers import isolated_schema_database

    async with AsyncExitStack() as stack:
        if request.param == "postgres":
            _, engine = await stack.enter_async_context(
                isolated_schema_database(request.getfixturevalue("pg_url"))
            )
        else:
            engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'opening.db'}")
            stack.push_async_callback(engine.dispose)
            await sqlite_tables(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(app.state, "callback_session_factory", factory, raising=False)
        yield factory


async def test_issued_callback_persists_task_and_replays(callback_client, callback_store):
    body = {
        "operation_id": str(uuid7()),
        "operation": "opening_machine.task.issued@v1",
        "timestamp": 1,
        "data": {
            "task_id": "OPEN-CB-001",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "requested_sets": 5,
            "task_version": 1,
            "dispatch_sequence": 1,
        },
    }
    first = await callback_client.post("/api/v1/wms/events", json=body)
    replay = await callback_client.post("/api/v1/wms/events", json=body)
    assert first.status_code == 202
    assert replay.status_code == 200
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == "OPEN-CB-001"))
        assert task is not None
        assert task.pending is True
        assert task.state == "QUEUED"
        receipt = await session.get(CallbackReceipt, task.source_event_receipt_id)
        assert receipt.owner_domain == "opening_machine"
        assert receipt.operation_id == body["operation_id"]


async def test_quantity_update_rejects_reordered_revision(callback_client):
    issued = {
        "operation_id": str(uuid7()),
        "operation": "opening_machine.task.issued@v1",
        "timestamp": 1,
        "data": {
            "task_id": "OPEN-CB-002",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "requested_sets": 5,
            "task_version": 1,
            "dispatch_sequence": 1,
        },
    }
    assert (await callback_client.post("/api/v1/wms/events", json=issued)).status_code == 202
    update = {
        "operation": "opening_machine.task.quantity_updated@v1",
        "timestamp": 2,
        "data": {"task_id": "OPEN-CB-002", "task_version": 2, "requested_sets": 7},
    }
    first = await callback_client.post(
        "/api/v1/wms/events", json={**update, "operation_id": str(uuid7())}
    )
    stale = await callback_client.post(
        "/api/v1/wms/events", json={**update, "operation_id": str(uuid7())}
    )
    assert first.status_code == 202
    assert stale.status_code == 409


async def test_issued_event_traces_through_both_arm01_results(
    callback_client, callback_store, monkeypatch
):
    import asyncio
    import json
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.businesses import catalog
    from app.businesses.opening_machine import composition
    from app.businesses.opening_machine.definition import POSITION_ROLES
    from app.businesses.opening_machine.ecs_command import PickAndPut
    from app.businesses.opening_machine.models import OpeningAction
    from app.integrations import history
    from app.integrations.ecs_callback.receiver import receive_ecs_event
    from app.integrations.ecs_command import EcsCommands, compile_commands
    from app.integrations.ecs_command.lifecycle import EcsLifecycle
    from app.integrations.ecs_command.protocol import PROTOCOL, EcsCommandAdapter
    from app.integrations.ecs_command.result import receive_ecs_result
    from app.models import Device, DeviceRoute, WorkLine
    from app.reliable import Outbox
    from app.reliable.config import TargetConfig
    from app.reliable.store import MessageStore
    from app.schemas.base import PageParams
    from app.services.device_bindings import resolve_binding
    from app.services.device_routes import DeviceRoutes, authorize_new_command
    from app.services.ecs_command_history import list_event_commands

    task_id = str(uuid7())
    workline = WorkLine(
        line_code=task_id,
        line_name="Opening",
        business_code="opening_machine",
        device_bindings={"ARM01": "TRACE-ARM01", "ARM02": "TRACE-ARM02"},
        position_bindings={key: key for key, _ in POSITION_ROLES},
    )
    async with callback_store.begin() as session:
        session.add(workline)
        await session.flush()
        for code in workline.device_bindings.values():
            route_id = str(uuid7())
            session.add(DeviceRoute(id=route_id, device_code=code, ecs_origin="http://ecs.test"))
            await session.flush()
            session.add(
                Device(
                    device_code=code,
                    display_name=code,
                    work_line_id=workline.id,
                    current_route_id=route_id,
                )
            )
    issued = await callback_client.post(
        "/api/v1/wms/events",
        json={
            "operation_id": str(uuid7()),
            "operation": "opening_machine.task.issued@v1",
            "timestamp": 1,
            "data": {
                "task_id": task_id,
                "workline_code": task_id,
                "product_code": "548",
                "requested_sets": 2,
                "task_version": 1,
                "dispatch_sequence": 1,
            },
        },
    )
    assert issued.status_code == 202, issued.text

    targets = {
        "opening-trace": TargetConfig("opening-trace", None, PROTOCOL, address_mode="SNAPSHOT")
    }
    bindings, annexes = compile_commands(PickAndPut)
    outbox = Outbox(targets, {PROTOCOL: EcsCommandAdapter()}, records=history)
    ecs = EcsCommands(
        outbox,
        "opening-trace",
        routes=DeviceRoutes(bindings, annexes=annexes),
        annexes=annexes,
        authorize_new=authorize_new_command,
    )
    lifecycle = {PROTOCOL: EcsLifecycle(ecs)}
    outbox.lifecycles = lifecycle
    store = MessageStore(callback_store, lifecycles=lifecycle, records=history)
    wms = SimpleNamespace(
        clock=lambda: datetime.now(UTC),
        send=AsyncMock(return_value=SimpleNamespace(message_id=42)),
        get_result=AsyncMock(
            return_value=SimpleNamespace(response_code="RECORDED", delivery_status="DONE")
        ),
    )
    service = composition.build_service(
        SimpleNamespace(session_factory=callback_store, ecs=ecs, wms=wms)
    )

    async def finish_command(sequence):
        async with callback_store() as session:
            action = await session.scalar(
                select(OpeningAction).where(
                    OpeningAction.task_id == task_id, OpeningAction.sequence_no == sequence
                )
            )
        (claim,) = await store.claim(1, targets)
        assert await store.before_send(claim, targets["opening-trace"])
        async with callback_store.begin() as session:
            result = await receive_ecs_result(
                session,
                json.dumps(
                    dict(
                        command_code=action.command_code,
                        device_code=action.device_code,
                        result="SUCCESS",
                        finish_time=sequence,
                        data={},
                    )
                ).encode(),
                ecs,
            )
        assert result.status_code == 200
        return action.command_code

    await service.scan_pending()
    await service.scan_pending()
    first = await finish_command(1)

    async def scan_carton(timestamp, backend=None):
        async with callback_store.begin() as session:
            if backend is not None:
                backend.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            scan = await receive_ecs_event(
                session,
                json.dumps(
                    dict(
                        device_code="TRACE-ARM02",
                        event_type="SCAN_COMPLETED",
                        timestamp=timestamp,
                        data=dict(
                            location="CARTON_SCAN", barcode="U001", source_command_code=first
                        ),
                    )
                ).encode(),
                resolve_binding=resolve_binding,
                resolve_input_target=catalog.input_target,
            )
            assert scan.status_code == 200

    async def advance_with_concurrent_scan(timestamp):
        advancing = asyncio.Event()
        resume = asyncio.Event()
        scan_backend = asyncio.get_running_loop().create_future()
        original = ecs.get_command

        async def pause_result_consumption(*args, **kwargs):
            advancing.set()
            await resume.wait()
            return await original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(ecs, "get_command", pause_result_consumption)
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                group.create_task(service.scan_pending())
                await advancing.wait()
                group.create_task(scan_carton(timestamp, scan_backend))
                pid = await scan_backend
                async with callback_store() as observer:
                    while not await observer.scalar(
                        text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}
                    ):
                        await observer.rollback()
                resume.set()

    if callback_store.kw["bind"].dialect.name == "postgresql":
        await advance_with_concurrent_scan(2)
        # A distinct report reenters the callback while progression creates the lower pick.
        await advance_with_concurrent_scan(3)
    else:
        await service.scan_pending()
        await scan_carton(2)
        await service.scan_pending()
    second = await finish_command(2)
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        trace = await list_event_commands(session, task.source_event_receipt_id, PageParams())
    upper, lower = trace.items
    assert (upper.command_code, lower.command_code) == (first, second)
    assert upper.trigger_result is None
    assert lower.trigger_result == upper.applied_result
    assert lower.applied_result is not None
