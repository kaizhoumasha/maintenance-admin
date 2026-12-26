import json
from contextlib import AsyncExitStack

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.businesses.opening_machine.models import OpeningAction, OpeningSupplyEntry, OpeningTask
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


async def test_postgres_head_contains_manual_load_accounting_columns(callback_db):
    engine = callback_db.kw.get("bind")
    assert engine is not None
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL migration integration requires the disposable PostgreSQL lane")
    async with callback_db() as session:
        columns = (
            (
                await session.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name = 'opening_machine_task'"
                    )
                )
            )
            .scalars()
            .all()
        )
        carton_columns = (
            (
                await session.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name = 'opening_machine_carton'"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {
            "upper_qty",
            "lower_qty",
            "upper_processed_qty",
            "lower_processed_qty",
            "supply_report_operation_id",
            "supply_report_message_id",
        } <= set(columns)
        assert "source_command_code" in carton_columns
        kinds = (
            await session.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'opening_machine_action'::regclass "
                    "AND conname = 'opening_machine_action_opening_machine_action_kind_check_check'"
                )
            )
        ).scalar_one()
        assert "CARTON_LOAD_REQUEST" in kinds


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


async def test_issued_callback_accepts_explicit_upper_and_lower_quantities(
    callback_client, callback_store
):
    body = {
        "operation_id": str(uuid7()),
        "operation": "opening_machine.task.issued@v1",
        "timestamp": 1,
        "data": {
            "task_id": "OPEN-CB-QTY-001",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "upper_qty": 10,
            "lower_qty": 6,
            "task_version": 1,
            "dispatch_sequence": 1,
        },
    }
    response = await callback_client.post("/api/v1/wms/events", json=body)
    assert response.status_code == 202, response.text
    async with callback_store() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "OPEN-CB-QTY-001")
        )
    assert task.requested_sets == 10
    assert task.upper_qty == 10
    assert task.lower_qty == 6


async def test_task_submit_callback_accepts_spec_operation(callback_client, callback_store):
    body = {
        "operation_id": str(uuid7()),
        "operation": "opening_machine.task.submit@v1",
        "timestamp": 1,
        "data": {
            "task_id": "OPEN-CB-SUBMIT-001",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "upper_qty": 10,
            "lower_qty": 6,
            "task_version": 1,
            "dispatch_sequence": 1,
        },
    }
    response = await callback_client.post("/api/v1/wms/events", json=body)
    assert response.status_code == 202, response.text
    async with callback_store() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "OPEN-CB-SUBMIT-001")
        )
    assert task.upper_qty == 10
    assert task.lower_qty == 6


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


async def test_submit_supply_report_and_completed_integrate_with_wms_mock(
    callback_db, callback_client, callback_store
):
    """Run the WMS MOCK protocol and persisted WES callback lifecycle together."""
    from app.businesses.opening_machine.mock_wms import (
        SUPPLY_REPORT,
        TASK_STARTED,
        OpeningMachineWmsMock,
    )

    task_id = "OPEN-PG-E2E-001"
    submit_operation_id = str(uuid7())
    start_operation_id = str(uuid7())
    supply_operation_id = str(uuid7())
    complete_operation_id = str(uuid7())
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")

    submitted = mock.submit_task(
        operation_id=submit_operation_id,
        task_id=task_id,
        upper_qty=10,
        lower_qty=6,
        timestamp=1,
    )
    submit_response = await callback_client.post("/api/v1/wms/events", json=submitted)
    assert submit_response.status_code == 202, submit_response.text

    started = {
        "operation_id": start_operation_id,
        "operation": TASK_STARTED,
        "timestamp": 2,
        "data": {
            "task_id": task_id,
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "task_version": 1,
            "execution_target_sets": 10,
        },
    }
    assert mock.receive(started) == (200, "RECORDED", {})

    supply = {
        "operation_id": supply_operation_id,
        "operation": SUPPLY_REPORT,
        "timestamp": 3,
        "data": {
            "task_id": task_id,
            "product_code": "548",
            "execution_target_sets": 10,
            "upper": {"drawn_pcs": 10, "success_pcs": 9, "ng_pcs": 1},
            "lower": {"drawn_pcs": 6, "success_pcs": 6, "ng_pcs": 0},
        },
    }
    assert mock.receive(supply) == (200, "RECORDED", {})

    async with callback_store.begin() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert task is not None
        task.state = "STARTED"
        task.execution_target_sets = 10
        task.started_operation_id = start_operation_id
        task.supply_report_operation_id = supply_operation_id
        session.add_all(
            [
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id="UPPER-CARTON-001",
                    product_code="548",
                    cover_type="UPPER",
                    sequence_no=1,
                    drawn_pcs=10,
                    success_pcs=9,
                    ng_pcs=1,
                    operation_id=supply_operation_id,
                    payload=supply["data"],
                ),
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id="LOWER-CARTON-001",
                    product_code="548",
                    cover_type="LOWER",
                    sequence_no=1,
                    drawn_pcs=6,
                    success_pcs=6,
                    ng_pcs=0,
                    payload=supply["data"],
                ),
            ]
        )

    invalid_completion = {
        "operation_id": str(uuid7()),
        "operation": "opening_machine.task.completed@v1",
        "timestamp": 4,
        "data": {
            "task_id": task_id,
            "product_code": "548",
            "supply_report_operation_id": str(uuid7()),
        },
    }
    invalid_response = await callback_client.post("/api/v1/wms/events", json=invalid_completion)
    assert invalid_response.status_code == 409
    assert invalid_response.json()["data"]["reason_code"] == "REFERENCE_CONFLICT"

    completed = mock.complete_task(
        operation_id=complete_operation_id,
        task_id=task_id,
        supply_report_operation_id=supply_operation_id,
        timestamp=5,
    )
    complete_response = await callback_client.post("/api/v1/wms/events", json=completed)
    assert complete_response.status_code == 202, complete_response.text
    replay = await callback_client.post("/api/v1/wms/events", json=completed)
    assert replay.status_code == 200

    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert task is not None
        assert task.completed_operation_id == complete_operation_id
        assert task.state == "COMPLETED"
        assert task.pending is True


async def test_completed_dispatches_one_ecs_close_and_releases_workline(
    callback_db, callback_client, callback_store
):
    import asyncio
    from types import SimpleNamespace

    from app.businesses.opening_machine.definition import POSITION_ROLES
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.models import WorkLine

    task_id = "OPEN-CLOSE-E2E-001"
    supply_operation_id = str(uuid7())
    completed_operation_id = str(uuid7())
    async with callback_store.begin() as session:
        session.add(
            WorkLine(
                line_code="OPEN-LINE-CLOSE",
                line_name="Opening close",
                business_code="opening_machine",
                device_bindings={"REMAINING_BUFFER": "OPEN-BUFFER"},
                position_bindings={key: key for key, _ in POSITION_ROLES},
            )
        )
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code="OPEN-LINE-CLOSE",
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
                supply_report_operation_id=supply_operation_id,
            )
        )
        session.add_all(
            [
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id="UPPER-CLOSE",
                    product_code="548",
                    cover_type="UPPER",
                    sequence_no=1,
                    drawn_pcs=1,
                    success_pcs=1,
                    ng_pcs=0,
                    operation_id=supply_operation_id,
                    pending=False,
                    payload={},
                ),
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id="LOWER-CLOSE",
                    product_code="548",
                    cover_type="LOWER",
                    sequence_no=1,
                    drawn_pcs=1,
                    success_pcs=1,
                    ng_pcs=0,
                    pending=False,
                    payload={},
                ),
            ]
        )

    completed = {
        "operation_id": completed_operation_id,
        "operation": "opening_machine.task.completed@v1",
        "timestamp": 5,
        "data": {
            "task_id": task_id,
            "product_code": "548",
            "supply_report_operation_id": supply_operation_id,
        },
    }
    response = await callback_client.post("/api/v1/wms/events", json=completed)
    assert response.status_code == 202, response.text
    replay = await callback_client.post("/api/v1/wms/events", json=completed)
    assert replay.status_code == 200
    assert replay.json()["code"] == "DUPLICATE"
    duplicate = await callback_client.post(
        "/api/v1/wms/events", json={**completed, "operation_id": str(uuid7())}
    )
    assert duplicate.status_code == 409

    created = []
    command_codes = []
    result_status = None

    async def create(session, **kwargs):
        created.append(kwargs)
        return SimpleNamespace(command_code="close-command-001")

    async def get_command(session, **kwargs):
        command_codes.append(kwargs["command_code"])
        if result_status is None:
            return SimpleNamespace(command_code="close-command-001", result=None)
        return SimpleNamespace(
            command_code="close-command-001",
            result={"result": result_status},
            applied_result_id="close-result-001",
            error_detail=(
                {"code": "BUFFER_NOT_READY", "message": "buffer is still occupied"}
                if result_status == "FAILED"
                else None
            ),
        )

    service = OpeningMachineService(
        SimpleNamespace(
            session_factory=callback_db,
            ecs=SimpleNamespace(create=create, get_command=get_command),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )
    assert await service.scan_pending() == 1
    assert len(created) == 1
    assert created[0]["device_code"] == "OPEN-BUFFER"
    assert created[0]["command"].task_id == task_id
    assert created[0]["command"].notice_operation_id == completed_operation_id

    async with callback_store() as session:
        assert (
            await session.scalar(
                select(func.count(OpeningAction.id)).where(
                    OpeningAction.task_id == task_id,
                    OpeningAction.kind == "TASK_COMPLETED",
                )
            )
            == 1
        )
    if callback_db.kw["bind"].dialect.name == "postgresql":
        concurrent = await asyncio.gather(service.scan_pending(), service.scan_pending())
        assert concurrent == [1, 1]
        assert len(created) == 1
    result_status = "UNKNOWN"
    assert await service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(
                OpeningAction.task_id == task_id, OpeningAction.kind == "TASK_COMPLETED"
            )
        )
        assert task.pending is True
        assert action.state == "SENT"
    result_status = "FAILED"
    assert await service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(
                OpeningAction.task_id == task_id, OpeningAction.kind == "TASK_COMPLETED"
            )
        )
        assert task.pending is True
        assert action.state == "FAILED"
    assert await service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(
                OpeningAction.task_id == task_id, OpeningAction.kind == "TASK_COMPLETED"
            )
        )
        assert task.pending is True
        assert action.state == "FAILED"
    assert len(created) == 1
    result_status = "SUCCESS"
    if callback_db.kw["bind"].dialect.name == "postgresql":
        recovery = await asyncio.gather(service.scan_pending(), service.scan_pending())
        assert sorted(recovery) == [0, 1]
    else:
        assert await service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(
                OpeningAction.task_id == task_id, OpeningAction.kind == "TASK_COMPLETED"
            )
        )
        assert task.pending is False
        assert action.state == "APPLIED"
    expected_reads = 6 if callback_db.kw["bind"].dialect.name == "postgresql" else 4
    assert command_codes == ["close-command-001"] * expected_reads
    result_status = "FAILED"  # A late stale callback cannot reopen a completed task.
    assert await service.scan_pending() == 0
    assert await service.scan_pending() == 0
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(
                OpeningAction.task_id == task_id, OpeningAction.kind == "TASK_COMPLETED"
            )
        )
        assert task.pending is False
        assert action.state == "APPLIED"
    async with callback_store() as session:
        assert (
            await session.scalar(
                select(func.count(OpeningAction.id)).where(
                    OpeningAction.task_id == task_id,
                    OpeningAction.kind == "TASK_COMPLETED",
                )
            )
            == 1
        )


async def test_supply_report_service_persists_entries_and_uses_real_wms_request_chain(
    callback_db, callback_client, callback_store
):
    from types import SimpleNamespace

    from app.businesses import catalog
    from app.businesses.opening_machine import composition
    from app.businesses.opening_machine.mock_wms import (
        SUPPLY_REPORT,
        TASK_STARTED,
        OpeningMachineWmsMock,
    )
    from app.integrations import history as history_records
    from app.integrations.wms_request import ADAPTERS, FACTS_PROTOCOL, WmsRequests
    from app.models import ReliableMessage
    from app.reliable import Outbox
    from app.reliable.config import TargetConfig

    task_id = "OPEN-SUPPLY-SERVICE-001"
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    submitted = mock.submit_task(
        operation_id=str(uuid7()),
        task_id=task_id,
        upper_qty=10,
        lower_qty=6,
        timestamp=1,
    )
    response = await callback_client.post("/api/v1/wms/events", json=submitted)
    assert response.status_code == 202, response.text

    start = {
        "operation_id": str(uuid7()),
        "operation": TASK_STARTED,
        "data": {
            "task_id": task_id,
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "task_version": 1,
            "execution_target_sets": 10,
        },
    }
    assert mock.receive(start) == (200, "RECORDED", {})

    targets = {
        "wms-facts": TargetConfig("wms-facts", "http://wms.test", FACTS_PROTOCOL),
    }
    wms = WmsRequests(
        Outbox(targets, ADAPTERS, records=history_records),
        owner_domain="opening_machine",
        contract_consumers=catalog.contract_consumers,
    )
    service = composition.build_service(SimpleNamespace(wms=wms))
    assert service.task_supply_report.__name__ == "TaskSupplyReport"
    report_operation_id = str(uuid7())
    report = {
        "drawn_pcs": 10,
        "success_pcs": 9,
        "ng_pcs": 1,
    }
    lower_report = {"drawn_pcs": 6, "success_pcs": 6, "ng_pcs": 0}

    async with callback_store.begin() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        task.state = "STARTED"
        task.execution_target_sets = 10
        task.upper_carton_id = "UPPER-SERVICE-001"
        task.lower_carton_id = "LOWER-SERVICE-001"
        task.upper_processed_qty = 10
        task.lower_processed_qty = 6
        reference = await service.submit_supply_report(
            session,
            task_id=task_id,
            product_code="548",
            execution_target_sets=10,
            upper=report,
            lower=lower_report,
            operation_id=report_operation_id,
        )
        message = await session.get(ReliableMessage, reference.message_id)
        assert message is not None
        frozen = json.loads(message.frozen_request_wire)
        assert frozen["operation"] == SUPPLY_REPORT
        assert frozen["operation_id"] == report_operation_id
        assert frozen["data"]["upper"] == report

    assert mock.receive(frozen) == (200, "RECORDED", {})

    async with callback_store() as session:
        entries = (
            await session.scalars(
                select(OpeningSupplyEntry)
                .where(OpeningSupplyEntry.task_id == task_id)
                .order_by(OpeningSupplyEntry.cover_type)
            )
        ).all()
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert [(entry.cover_type, entry.drawn_pcs) for entry in entries] == [
            ("LOWER", 6),
            ("UPPER", 10),
        ]
        assert sum(entry.operation_id == report_operation_id for entry in entries) == 1
        assert task.supply_report_operation_id == report_operation_id
        assert task.supply_report_message_id == reference.message_id

    async with callback_store.begin() as session:
        duplicate = await service.submit_supply_report(
            session,
            task_id=task_id,
            product_code="548",
            execution_target_sets=10,
            upper=report,
            lower=lower_report,
            operation_id=report_operation_id,
        )
        assert duplicate.message_id == reference.message_id

    async with callback_store() as session:
        assert (
            await session.scalar(
                select(func.count(OpeningSupplyEntry.id)).where(
                    OpeningSupplyEntry.task_id == task_id
                )
            )
            == 2
        )

    completed = mock.complete_task(
        operation_id=str(uuid7()),
        task_id=task_id,
        supply_report_operation_id=report_operation_id,
        timestamp=2,
    )
    completed_response = await callback_client.post("/api/v1/wms/events", json=completed)
    assert completed_response.status_code == 202, completed_response.text


async def test_supply_report_receipt_retry_and_settlement_on_postgres(
    callback_db, callback_client, callback_store
):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from app.businesses import catalog
    from app.businesses.opening_machine.mock_wms import OpeningMachineWmsMock
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.request.opening_machine_task_supply_report_v1 import (
        TaskSupplyReport,
    )
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.http_client import DeliveryState, HttpResult
    from app.integrations import history as history_records
    from app.integrations.wms_request import ADAPTERS, FACTS_PROTOCOL, WmsRequests
    from app.models import ReliableMessage
    from app.reliable import Outbox
    from app.reliable.config import TargetConfig
    from app.reliable.delivery import send_one
    from app.reliable.store import MessageStore
    from app.reliable.testing import FakeClock, ScriptedHttpClient

    task_id = "OPEN-SUPPLY-RETRY-001"
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    submitted = mock.submit_task(
        operation_id=str(uuid7()), task_id=task_id, upper_qty=4, lower_qty=4, timestamp=1
    )
    assert (await callback_client.post("/api/v1/wms/events", json=submitted)).status_code == 202
    assert mock.receive(
        {
            "operation_id": str(uuid7()),
            "operation": "opening_machine.task.started@v1",
            "data": {
                "task_id": task_id,
                "workline_code": "OPEN-LINE-01",
                "product_code": "548",
                "task_version": 1,
                "execution_target_sets": 4,
            },
        }
    ) == (200, "RECORDED", {})

    clock = FakeClock(datetime(2026, 12, 24, tzinfo=UTC))
    target = TargetConfig(
        "wms-facts",
        "http://wms.test",
        FACTS_PROTOCOL,
        retry_base_s=1,
        retry_cap_s=1,
    )
    outbox = Outbox({target.name: target}, ADAPTERS, clock=clock, records=history_records)
    wms = WmsRequests(
        outbox,
        clock=clock,
        owner_domain="opening_machine",
        contract_consumers=catalog.contract_consumers,
    )
    service = OpeningMachineService(
        SimpleNamespace(session_factory=callback_db, wms=wms, ecs=None),
        TaskStarted,
        TaskSupplyReport,
    )
    operation_id = str(uuid7())
    async with callback_store.begin() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        task.state = "STARTED"
        task.execution_target_sets = 4
        task.upper_carton_id = "UPPER-RETRY-001"
        task.lower_carton_id = "LOWER-RETRY-001"
        task.upper_processed_qty = 4
        task.lower_processed_qty = 4
        reference = await service.submit_supply_report(
            session,
            task_id=task_id,
            product_code="548",
            execution_target_sets=4,
            upper={"drawn_pcs": 4, "success_pcs": 4, "ng_pcs": 0},
            lower={"drawn_pcs": 4, "success_pcs": 4, "ng_pcs": 0},
            operation_id=operation_id,
        )
        message = await session.get(ReliableMessage, reference.message_id)
        request_wire = message.frozen_request_wire

    unavailable = json.dumps(
        {
            "operation_id": operation_id,
            "code": "UNAVAILABLE",
            "timestamp": 2,
            "data": {},
        }
    ).encode()
    recorded = json.dumps(
        {
            "operation_id": operation_id,
            "code": "RECORDED",
            "timestamp": 3,
            "data": {},
        }
    ).encode()
    client = ScriptedHttpClient(
        HttpResult(DeliveryState.HTTP_RESPONSE_COMPLETE, None, 503, (), unavailable),
        HttpResult(DeliveryState.HTTP_RESPONSE_COMPLETE, None, 200, (), recorded),
    )
    store = MessageStore(callback_db, clock=clock, records=history_records)

    claim = (await store.claim(1, outbox.targets))[0]
    await send_one(
        claim,
        store=store,
        targets=outbox.targets,
        adapters=outbox.adapters,
        clients={target.name: client},
        clock=clock,
        uniform=lambda low, high: high,
    )
    async with callback_store() as session:
        row = await session.get(ReliableMessage, reference.message_id)
        entries = (
            await session.scalars(
                select(OpeningSupplyEntry).where(OpeningSupplyEntry.task_id == task_id)
            )
        ).all()
        assert row.status == "PENDING"
        assert row.attempts == 1
        assert row.last_verdict == "NOT_RECEIVED"
        assert all(entry.pending for entry in entries)

    clock.advance(2)
    claim = (await store.claim(1, outbox.targets))[0]
    await send_one(
        claim,
        store=store,
        targets=outbox.targets,
        adapters=outbox.adapters,
        clients={target.name: client},
        clock=clock,
        uniform=lambda low, high: high,
    )
    async with callback_store() as session:
        row = await session.get(ReliableMessage, reference.message_id)
        assert row.status == "DONE"
        assert row.last_http_status == 200
        assert row.terminal_response_wire == recorded

    assert mock.receive(json.loads(request_wire)) == (200, "RECORDED", {})
    assert await service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        entries = (
            await session.scalars(
                select(OpeningSupplyEntry).where(OpeningSupplyEntry.task_id == task_id)
            )
        ).all()
        assert task.pending is False
        assert all(not entry.pending for entry in entries)
