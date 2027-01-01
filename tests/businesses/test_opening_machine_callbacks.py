import json
from contextlib import AsyncExitStack
from time import time_ns

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.businesses.opening_machine.models import (
    OpeningAction,
    OpeningCarton,
    OpeningSupplyEntry,
    OpeningTask,
)
from app.core.identifiers import uuid7
from app.models import CallbackReceipt

# Start legacy migration exercises before the irreversible sorting cutover.
opening_migration = pytest.mark.parametrize(
    "callback_db", ["sqlite", pytest.param("om_wait_reason_20261227", id="postgres")], indirect=True
)


@pytest.fixture(params=["sqlite", pytest.param("head", id="postgres")])
async def callback_db(request, tmp_path, monkeypatch, sqlite_tables):
    from app.main import app
    from tests.migration_helpers import isolated_schema_database

    async with AsyncExitStack() as stack:
        if request.param != "sqlite":
            _, engine = await stack.enter_async_context(
                isolated_schema_database(request.getfixturevalue("pg_url"), revision=request.param)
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
        assert "OPEN_CARTON" in kinds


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


def _line_status(prefix="TRACE", *, without=None):
    from app.integrations.ecs_status import EcsStatusResponse
    from tests.helpers import ecs_status_document

    commands = {
        "ARM01": ["PICK_AND_PUT"],
        "ARM02": ["OPEN_CARTON"],
        "BUFFER": ["MOVE_BACKWARD", "TASK_COMPLETED"],
        "CLOSE": ["TASK_COMPLETED"],
    }
    events = {
        "SCAN1": ["SCAN_COMPLETED"],
        "NG": ["REJECTED_CARTON_REMOVED"],
        "ROLL": ["CARTON_ARRIVED"],
        "WORK": ["CARTON_ARRIVED"],
        "BUFFER": ["CARTON_ARRIVED"],
    }
    codes = [
        f"{prefix}-{name}" for name in (*commands, "SCAN1", "NG", "ROLL", "WORK", "A", "C", "E")
    ]
    body = ecs_status_document(*codes, status="IDLE")
    for row in body["devices"]:
        info = row["device"]
        name = info["device_code"].split("-")[-1]
        info["supported_commands"] = commands.get(name, [])
        info["supported_events"] = events.get(name, [])
        if info["device_code"] == without:
            info["supported_commands"] = ["MOVE_BACKWARD"]
            info["supported_events"] = []
    return EcsStatusResponse.model_validate_json(json.dumps(body))


@pytest.fixture
async def opening_line(callback_store, monkeypatch):
    from app.integrations import ecs_status

    async def status(origin):
        return _line_status("TRACE" if origin == "http://ecs.test" else "MOCK")

    monkeypatch.setattr(ecs_status, "query", status)
    return await _build_line(callback_store)


async def _build_line(
    callback_store, *, ecs_url="http://ecs.test", wms_url="http://wms.test", code=None
):
    from types import SimpleNamespace

    from app.businesses import catalog
    from app.businesses._shared.exception_notify import ExceptionNotify
    from app.businesses.opening_machine import composition
    from app.businesses.opening_machine.definition import POSITION_ROLES
    from app.businesses.opening_machine.mock_wms import OpeningMachineWmsMock
    from app.http_client import DeliveryState, HttpResult
    from app.integrations import history
    from app.integrations.ecs_command import EcsCommands, compile_commands
    from app.integrations.ecs_command.lifecycle import EcsLifecycle
    from app.integrations.ecs_command.protocol import PROTOCOL, EcsCommandAdapter
    from app.integrations.ecs_command.result import receive_ecs_result
    from app.integrations.wms_request import ADAPTERS, WmsRequests
    from app.models import Device, DeviceRoute, WorkLine
    from app.reliable import Outbox
    from app.reliable.config import TargetConfig
    from app.reliable.delivery import send_one
    from app.reliable.store import MessageStore
    from app.reliable.testing import ScriptedHttpClient
    from app.services.device_routes import DeviceRoutes, authorize_new_command

    task_id = code or str(uuid7())
    if code:
        from urllib.parse import urlsplit

        from app.services.opening_mock import prepare_line

        async with callback_store.begin() as session:
            await prepare_line(session, urlsplit(ecs_url).port)
    else:
        workline = WorkLine(
            line_code=task_id,
            line_name="Opening",
            business_code="opening_machine",
            device_bindings={
                "ARM01": "TRACE-ARM01",
                "ARM02": "TRACE-ARM02",
                "CARTON_SCAN": "TRACE-SCAN1",
                "BEFORE_WORK": "TRACE-ROLL",
                "NG_BUFFER": "TRACE-NG",
                "STATION_A": "TRACE-A",
                "STATION_C": "TRACE-C",
                "STATION_E": "TRACE-E",
                "WORK": "TRACE-WORK",
                "REMAINING_BUFFER": "TRACE-BUFFER",
            },
            position_bindings={key: key for key, _ in POSITION_ROLES},
        )
        async with callback_store.begin() as session:
            session.add(workline)
            await session.flush()
            for code in workline.device_bindings.values():
                route_id = str(uuid7())
                session.add(DeviceRoute(id=route_id, device_code=code, ecs_origin=ecs_url))
                await session.flush()
                session.add(
                    Device(
                        device_code=code,
                        display_name=code,
                        work_line_id=workline.id,
                        current_route_id=route_id,
                    )
                )
    mock = OpeningMachineWmsMock(task_id, "548")
    targets = {
        "opening-trace": TargetConfig("opening-trace", None, PROTOCOL, address_mode="SNAPSHOT")
    }
    for protocol in ADAPTERS:
        targets[protocol] = TargetConfig(protocol, wms_url, protocol)
    bindings, annexes = compile_commands(*composition.COMMANDS, ExceptionNotify)
    outbox = Outbox(targets, {**ADAPTERS, PROTOCOL: EcsCommandAdapter()}, records=history)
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
    wms = WmsRequests(
        outbox, owner_domain="opening_machine", contract_consumers=catalog.contract_consumers
    )

    async def deliver_wms(operation, *, scenario=None):
        (claim,) = await store.claim(2, targets)
        wire = json.loads(claim.message.request_raw)
        assert wire["operation"] == f"opening_machine.{operation}@v1"
        status, code, data = mock.receive(wire)
        if operation == "carton.validate" and scenario:
            raw = "R" * 200 if scenario == "canonical" else "U001"
            assert wire["data"] == dict(
                task_id=task_id, carton_id=raw, barcode=raw, expected_cover_type="UPPER"
            )
            assert data["available_pcs"] == 22
            if scenario == "canonical":
                data = {**data, "carton_id": "CANONICAL", "barcode": raw}
            if scenario == "wrong_cover":
                data = {**data, "cover_type": "LOWER"}
            if scenario == "protocol_reject":
                status, code, data = 422, "REJECTED", {"reason_code": "INVALID_DATA"}
            if scenario == "reject":
                data = {"decision": "REJECT", "reason_code": "INVALID_DATA"}
        if scenario == "oversize":
            data = {**data, "available_pcs": 2002}
        response = json.dumps(
            dict(operation_id=wire["operation_id"], code=code, timestamp=2, data=data)
        ).encode()
        client = ScriptedHttpClient(
            HttpResult(DeliveryState.HTTP_RESPONSE_COMPLETE, None, status, (), response)
        )
        await send_one(
            claim,
            store=store,
            targets=targets,
            adapters=outbox.adapters,
            clients={claim.message.target: client},
            clock=wms.clock,
            uniform=lambda low, high: high,
        )

        return wire

    service = composition.build_service(
        SimpleNamespace(session_factory=callback_store, ecs=ecs, wms=wms)
    )

    from app.businesses.opening_machine.contract import LineContract

    service.contracts[task_id] = LineContract(
        completion_device="MOCK-BUFFER" if task_id == "OPEN-MOCK-01" else "TRACE-BUFFER",
        pcs_per_board=2,
        exception_notify=True,
    )

    async def finish(kind, *, failed=False, result_data=None):
        (claim,) = await store.claim(2, targets)
        wire = json.loads(claim.message.request_raw)
        assert wire["task_type"] == kind
        assert await store.before_send(claim, targets["opening-trace"])
        async with callback_store.begin() as session:
            result = await receive_ecs_result(
                session,
                json.dumps(
                    dict(
                        command_code=wire["command_code"],
                        device_code=wire["device_code"],
                        result="FAILED" if failed else "SUCCESS",
                        error_detail={"code": "OPEN_FAILED", "msg": "blocked"} if failed else None,
                        finish_time=1,
                        data=result_data or {},
                    )
                ).encode(),
                ecs,
            )
        assert result.status_code == 200
        return wire

    return SimpleNamespace(
        code=task_id,
        mock=mock,
        store=store,
        targets=targets,
        adapters=outbox.adapters,
        ecs=ecs,
        service=service,
        deliver=deliver_wms,
        finish=finish,
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "reject",
        "protocol_reject",
        "wrong_cover",
        "early_arrival",
        "open_failed",
        "legacy_ambiguous",
        "legacy_wait",
        "legacy_scan",
        "oversize",
    ],
)
@opening_migration
async def test_scanned_carton_requires_outbound_open_and_arrival_before_loading(
    opening_line, scenario, callback_client, callback_store, monkeypatch
):
    import asyncio
    import json

    from app.businesses import catalog
    from app.businesses.opening_machine.models import OpeningAction, OpeningCarton
    from app.integrations.ecs_callback.receiver import receive_ecs_event
    from app.schemas.base import PageParams
    from app.services.device_bindings import resolve_binding
    from app.services.ecs_command_history import list_event_commands

    task_id, mock = opening_line.code, opening_line.mock
    store, targets = opening_line.store, opening_line.targets
    service, ecs = opening_line.service, opening_line.ecs
    issued = await callback_client.post(
        "/api/v1/wms/events",
        json=mock.submit_task(
            operation_id=str(uuid7()),
            task_id=task_id,
            upper_qty=2002 if scenario == "oversize" else 5,
            lower_qty=2,
            timestamp=1,
        ),
    )
    assert issued.status_code == 202, issued.text

    async def finish_command(kind, *, failed=False):
        wire = await opening_line.finish(kind, failed=failed)
        if kind == "OPEN_CARTON":
            assert wire["device_code"] == "TRACE-ARM02"
            assert wire["params"]["carton_id"] == "U001"
            assert wire["params"]["max_get_layers"] == 3
        return wire["command_code"]

    await service.scan_pending()
    await opening_line.deliver("task.started")
    await service.scan_pending()
    first = await finish_command("PICK_AND_PUT")

    async def scan_carton(timestamp, backend=None):
        async with callback_store.begin() as session:
            if backend is not None:
                backend.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            scan = await receive_ecs_event(
                session,
                json.dumps(
                    dict(
                        device_code="TRACE-SCAN1",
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

    postgres = callback_store.kw["bind"].dialect.name == "postgresql"

    async def advance_twice():
        if postgres:
            await asyncio.gather(service.scan_pending(), service.scan_pending())
        else:
            await service.scan_pending()
            await service.scan_pending()

    if scenario.startswith("legacy"):
        from tests.helpers import run_alembic

        engine = callback_store.kw["bind"]
        url = engine.url.render_as_string(hide_password=False)
        if postgres:
            await engine.dispose()
            down = await run_alembic(url, "downgrade", "om_task_completed_20261224")
            assert down.returncode == 0, down.stderr
        # Old ARM01 SUCCESS consumed the Result without leaving the action pending.
        async with callback_store.begin() as session:
            pick = await session.scalar(select(OpeningAction))
            pick.action_ref = f"{task_id}:PICK_AND_PUT:UPPER"
            pick.state = "APPLIED"
            pick.pending = False
            if scenario == "legacy_ambiguous":
                session.add(
                    OpeningAction(
                        id=str(uuid7()),
                        task_id=task_id,
                        kind="PICK_AND_PUT",
                        sequence_no=2,
                        state="APPLIED",
                        pending=False,
                        command_code=str(uuid7()),
                        device_code=pick.device_code,
                        action_ref=f"{task_id}:PICK_AND_PUT:LOWER",
                        request_data={"cover_type": "LOWER"},
                    )
                )
            if scenario == "legacy_scan":
                pick.carton_id = "U001"
                await session.execute(
                    text("UPDATE opening_machine_task SET upper_carton_id='U001'")
                )
        if postgres:
            await engine.dispose()
            up = await run_alembic(url, "upgrade", "head")
            assert up.returncode == 0, up.stderr
        await advance_twice()
        if scenario == "legacy_ambiguous":
            async with callback_store() as session:
                task = await session.scalar(select(OpeningTask))
                assert task.pending and task.wait_reason == "AMBIGUOUS_OPENING_ACTION"
            assert not await store.claim(1, targets)
            return
        if scenario == "legacy_wait":
            assert not await store.claim(1, targets)
            await scan_carton(2)
    elif postgres:
        await advance_with_concurrent_scan(2)
        # A distinct report reenters the callback while progression queues validation.
        await advance_with_concurrent_scan(3)
    else:
        await service.scan_pending()
        await scan_carton(2)
        await service.scan_pending()
    await service.scan_pending()
    await opening_line.deliver("carton.validate", scenario=scenario)
    await advance_twice()
    async with callback_store() as session:
        carton = await session.scalar(select(OpeningCarton))
        actions = (await session.scalars(select(OpeningAction).order_by(OpeningAction.id))).all()
        reasons = {
            "oversize": "LOAD_QUANTITY_EXCEEDED",
            "reject": "OUTBOUND_REJECTED",
            "wrong_cover": "INVALID_OUTBOUND_DECISION",
            "protocol_reject": "OUTBOUND_DELIVERY_FAILED",
        }
        if scenario in reasons:
            task = await session.scalar(select(OpeningTask))
            assert task.pending and task.state == "STARTED"
            assert task.wait_reason == reasons[scenario]
            assert task.upper_processed_qty == 0 and task.upper_carton_id is None
            assert actions[0].carton_id is None
            assert actions[0].request_data["barcode"] == "U001"
            if scenario == "reject":
                assert actions[0].request_data["wms_reason_code"] == "INVALID_DATA"
                await _deliver_ng(opening_line, first)
            assert carton is None
            assert [a.kind for a in actions] == ["PICK_AND_PUT"]
            assert not await store.claim(1, targets)
            return
        pick, opening = actions
        assert pick.command_code == first
        assert carton.source_command_code == first
        assert opening.kind == "OPEN_CARTON"
        assert opening.request_data["source_command_code"] == first
        assert (carton.state, carton.available_pcs) == ("RESERVED", 22)

    async def arrive(source, timestamp):
        async with callback_store.begin() as session:
            event = await receive_ecs_event(
                session,
                json.dumps(
                    dict(
                        device_code="TRACE-WORK",
                        event_type="CARTON_ARRIVED",
                        timestamp=timestamp,
                        data=dict(
                            location="OP-WORK01",
                            barcode="U001",
                            carton_id="U001",
                            cover_type="UPPER",
                            source_command_code=source,
                        ),
                    )
                ).encode(),
                resolve_binding=resolve_binding,
                resolve_input_target=catalog.input_target,
            )
            assert event.status_code == 200

    await arrive(first, 4)
    if scenario == "early_arrival":
        await arrive(first, time_ns() // 1_000_000)
        await service.scan_pending()
    second = await finish_command("OPEN_CARTON", failed=scenario == "open_failed")
    if scenario == "open_failed":
        await arrive(first, time_ns() // 1_000_000)
        await service.scan_pending()
        await service.scan_pending()
        async with callback_store() as session:
            assert (await session.scalar(select(OpeningCarton))).state == "RESERVED"
            failed_open = await session.scalar(
                select(OpeningAction).where(OpeningAction.kind == "OPEN_CARTON")
            )
            assert failed_open is not None and failed_open.state == "FAILED"
            assert (await session.scalar(select(OpeningTask))).upper_processed_qty == 0
        return
    if scenario != "early_arrival":
        await service.scan_pending()
        assert not await store.claim(1, targets)
        await arrive(first, time_ns() // 1_000_000)
    await advance_twice()
    async with callback_store() as session:
        opening = (
            await session.scalars(select(OpeningAction).where(OpeningAction.kind == "OPEN_CARTON"))
        ).one()
        carton = await session.scalar(select(OpeningCarton))
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert opening.request_data["source_command_code"] == first
        assert opening.request_data["planned_qty"] == 5
        assert opening.request_data["settled"] is True
        assert opening.request_data["settled_qty"] == 5
        assert opening.pending is False
        assert (task.upper_processed_qty, task.lower_processed_qty) == (5, 0)
        assert carton.available_pcs == 17
        trace = await list_event_commands(session, task.source_event_receipt_id, PageParams())
    upper, opened = trace.items
    assert (upper.command_code, opened.command_code) == (first, second)
    assert upper.trigger_result is None
    assert opened.trigger_result == upper.applied_result


@pytest.mark.parametrize("result_first", [True, False])
async def test_open_carton_result_settles_before_buffer_arrival_without_duplicate_deduction(
    opening_line, callback_store, callback_client, result_first
):
    line = opening_line
    task_id = line.code
    issued = await callback_client.post(
        "/api/v1/wms/events",
        json=line.mock.submit_task(
            operation_id=str(uuid7()),
            task_id=task_id,
            upper_qty=5,
            lower_qty=1,
            timestamp=1,
        ),
    )
    assert issued.status_code == 202, issued.text

    await line.service.scan_pending()
    await line.deliver("task.started")
    await line.service.scan_pending()
    pick = await line.finish("PICK_AND_PUT")
    await _opening_event(callback_store, "SCAN1", pick["command_code"], "U-CACHE")
    await line.service.scan_pending()
    await line.deliver("carton.validate")
    await line.service.scan_pending()
    opened = await line.finish("OPEN_CARTON")

    if not result_first:
        await _opening_event(
            callback_store,
            "BUFFER",
            pick["command_code"],
            "U-CACHE",
            "UPPER",
            timestamp=time_ns() // 1_000_000,
        )

    # Consume OPEN_CARTON SUCCESS before or after the physical buffer arrival.
    await line.service.scan_pending()
    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == opened["command_code"])
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == "U-CACHE")
        )
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert action.request_data["settled"] is True
        assert action.request_data["settled_qty"] == 5
        assert task.upper_processed_qty == 5

        assert carton.state == ("RESERVED" if result_first else "CACHED")

    if result_first:
        await _opening_event(
            callback_store,
            "BUFFER",
            pick["command_code"],
            "U-CACHE",
            "UPPER",
            timestamp=time_ns() // 1_000_000,
        )
    await line.service.scan_pending()

    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == opened["command_code"])
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == "U-CACHE")
        )
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert (carton.location, carton.state) == ("OP-BUFFER01", "CACHED")
        assert action.request_data["cache_arrived"] is True
        assert action.pending is False
        assert action.request_data["settled_qty"] == 5
        assert carton.available_pcs == 17
        assert task.upper_processed_qty == 5
        assert task.wait_reason is None

    await line.service.scan_pending()
    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == opened["command_code"])
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == "U-CACHE")
        )
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert action.request_data["settled_qty"] == 5
        assert carton.available_pcs == 17
        assert task.upper_processed_qty == 5


async def test_open_carton_success_allows_next_pick_before_carton_arrived(
    opening_line, callback_store, callback_client
):
    line = opening_line
    task_id = line.code
    issued = await callback_client.post(
        "/api/v1/wms/events",
        json=line.mock.submit_task(
            operation_id=str(uuid7()),
            task_id=task_id,
            upper_qty=30,
            lower_qty=1,
            timestamp=1,
        ),
    )
    assert issued.status_code == 202, issued.text

    await line.service.scan_pending()
    await line.deliver("task.started")
    await line.service.scan_pending()
    first_pick = await line.finish("PICK_AND_PUT")
    await _opening_event(callback_store, "SCAN1", first_pick["command_code"], "U-NEXT")
    await line.service.scan_pending()
    await line.deliver("carton.validate")
    await line.service.scan_pending()
    await line.finish("OPEN_CARTON")

    await line.service.scan_pending()
    await line.service.scan_pending()

    async with callback_store() as session:
        actions = (
            await session.scalars(
                select(OpeningAction)
                .where(OpeningAction.task_id == task_id)
                .order_by(OpeningAction.id)
            )
        ).all()

    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
    assert [action.kind for action in actions] == ["PICK_AND_PUT", "OPEN_CARTON", "PICK_AND_PUT"]
    assert task.state == "STARTED"


@pytest.mark.parametrize("cache_before_scan", [False, True])
async def test_v119_work_then_cache_reports_once_and_returns_with_pick_identity(
    opening_line, callback_store, callback_client, cache_before_scan
):
    line = opening_line
    advance = line.service.scan_pending

    async def start(task_id, sequence, upper, lower):
        body = line.mock.submit_task(
            operation_id=str(uuid7()),
            task_id=task_id,
            dispatch_sequence=sequence,
            upper_qty=upper,
            lower_qty=lower,
        )
        assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202
        await advance()
        await line.deliver("task.started")
        await advance()

    await start("first", 1, 5, 3)
    origins = {}
    for cover in ("UPPER", "LOWER"):
        pick = await line.finish("PICK_AND_PUT")
        origin = origins[cover] = pick["command_code"]
        await _opening_event(callback_store, "SCAN1", origin, cover)
        await advance()
        await line.deliver("carton.validate")
        await advance()
        opened = await line.finish("OPEN_CARTON")
        assert opened["params"]["source_command_code"] == origin
        now = time_ns() // 1_000_000
        await _opening_event(callback_store, "WORK", origin, cover, cover, timestamp=now)
        if cover == "UPPER":
            if not cache_before_scan:
                await advance()
            await _opening_event(callback_store, "BUFFER", origin, cover, cover, timestamp=now)
        await advance()
        await advance()
    report = await line.deliver("task.supply_report")
    assert [report["data"][side]["drawn_pcs"] for side in ("upper", "lower")] == [5, 3]
    await advance()
    done = line.mock.complete_task(
        operation_id=str(uuid7()),
        task_id="first",
        supply_report_operation_id=report["operation_id"],
    )
    assert (await callback_client.post("/api/v1/wms/events", json=done)).status_code == 202
    await advance()
    await line.finish("TASK_COMPLETED")
    await advance()
    await start("second", 2, 17, 13)
    await _scan_concurrently(line, callback_store)
    move = await line.finish("MOVE_BACKWARD")
    await advance()
    await _opening_event(callback_store, "WORK", origins["UPPER"], "UPPER", "UPPER", timestamp=1)
    await _opening_event(
        callback_store,
        "WORK",
        move["command_code"],
        "UPPER",
        "UPPER",
        timestamp=time_ns() // 1_000_000,
    )
    await advance()
    async with callback_store() as db:
        box = await db.scalar(select(OpeningCarton).where(OpeningCarton.carton_id == "UPPER"))
        assert (box.state, box.location, box.available_pcs) == ("AT_WORK", "OP-WORK01", 17)
    now = time_ns() // 1_000_000
    for _ in range(2):
        await _opening_event(
            callback_store, "WORK", origins["UPPER"], "UPPER", "UPPER", timestamp=now
        )
        await _scan_concurrently(line, callback_store)
    async with callback_store() as db:
        box = await db.scalar(select(OpeningCarton).where(OpeningCarton.carton_id == "UPPER"))
        assert (box.state, box.location, box.available_pcs) == ("CONSUMED", "OP-WORK01", 0)
        assert box.source_command_code == origins["UPPER"]
        task = await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "second"))
        assert task.upper_carton_id == "UPPER" and task.upper_processed_qty == 17
        assert task.lower_processed_qty == 13
        (action,) = (
            await db.scalars(select(OpeningAction).where(OpeningAction.task_id == "second"))
        ).all()
        assert action.command_code == move["command_code"] and not action.pending
    report = await line.deliver("task.supply_report")
    assert report["data"]["task_id"] == "second"
    assert [report["data"][side]["drawn_pcs"] for side in ("upper", "lower")] == [17, 13]
    await _scan_concurrently(line, callback_store)
    assert not await line.store.claim(1, line.targets)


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
                    pending=False,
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
                    pending=False,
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
                device_bindings={
                    "ARM01": "A",
                    "ARM02": "B",
                    "WORK": "W",
                    "CARTON_SCAN": "S",
                    "REMAINING_BUFFER": "OPEN-BUFFER",
                },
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
    from app.businesses.opening_machine.contract import LineContract

    service.contracts["OPEN-LINE-CLOSE"] = LineContract(
        completion_device="OPEN-BUFFER",
        pcs_per_board=2,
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
    from app.reliable.store import MessageStore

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
    service = composition.build_service(
        SimpleNamespace(wms=wms, session_factory=callback_store, ecs=None)
    )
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

    import asyncio

    if callback_db.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(service.scan_pending(), service.scan_pending())
    else:
        await service.scan_pending()
        await service.scan_pending()
    async with callback_store() as session:
        assert (
            await session.scalar(
                select(func.count(ReliableMessage.id)).where(
                    ReliableMessage.operation == "opening_machine.task.supply_report@v1",
                    ReliableMessage.operation_id == report_operation_id,
                )
            )
            == 1
        )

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
    assert completed_response.status_code == 409
    assert completed_response.json()["data"]["reason_code"] == "SUPPLY_REPORT_UNCONFIRMED"

    # A lease alone cannot prove that the original report could have reached WMS.
    store = MessageStore(callback_store, records=history_records)
    (claim,) = await store.claim(1, targets)
    await service.scan_pending()
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask))
        assert task.pending
        assert all(entry.pending for entry in await session.scalars(select(OpeningSupplyEntry)))
    assert await store.before_send(claim, targets[claim.message.target])
    await service.scan_pending()
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask))
        assert task.pending
        assert any(entry.pending for entry in await session.scalars(select(OpeningSupplyEntry)))
    async with callback_store.begin() as session:
        for entry in await session.scalars(select(OpeningSupplyEntry)):
            entry.pending = False


async def test_task_completed_requires_confirmed_supply_report_receipt(
    callback_db, callback_client
):
    task_id = "OPEN-COMPLETION-RECEIPT-001"
    operation_id = str(uuid7())
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code="OPEN-LINE-01",
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
                supply_report_operation_id=operation_id,
            )
        )
        session.add(
            OpeningSupplyEntry(
                id=str(uuid7()),
                task_id=task_id,
                carton_id="UPPER-RECEIPT-001",
                product_code="548",
                cover_type="UPPER",
                sequence_no=1,
                drawn_pcs=1,
                success_pcs=1,
                ng_pcs=0,
                operation_id=operation_id,
                pending=True,
                payload={},
            )
        )

    completion = {
        "operation_id": str(uuid7()),
        "operation": "opening_machine.task.completed@v1",
        "timestamp": 1,
        "data": {
            "task_id": task_id,
            "product_code": "548",
            "supply_report_operation_id": operation_id,
        },
    }
    response = await callback_client.post("/api/v1/wms/events", json=completion)
    assert response.status_code == 409
    assert response.json()["data"]["reason_code"] == "SUPPLY_REPORT_UNCONFIRMED"

    async with callback_db.begin() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert task.completed_operation_id is None
        assert task.state == "STARTED"

        entry = await session.scalar(
            select(OpeningSupplyEntry).where(OpeningSupplyEntry.task_id == task_id)
        )
        entry.pending = False
        session.add(
            OpeningSupplyEntry(
                id=str(uuid7()),
                task_id=task_id,
                carton_id="LOWER-RECEIPT-001",
                product_code="548",
                cover_type="LOWER",
                sequence_no=1,
                drawn_pcs=1,
                success_pcs=1,
                ng_pcs=0,
                operation_id=None,
                pending=False,
                payload={},
            )
        )

    response = await callback_client.post("/api/v1/wms/events", json=completion)
    assert response.status_code == 202

    async with callback_db() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert task.completed_operation_id is not None
        assert task.state == "COMPLETED"


async def test_task_completed_callback_concurrency_keeps_one_completion_fact(
    callback_db, callback_client, callback_store
):
    """Concurrent delivery of one completion operation is applied only once."""
    import asyncio

    task_id = "OPEN-COMPLETION-CONCURRENT-001"
    supply_operation_id = str(uuid7())
    lower_supply_operation_id = str(uuid7())
    completed_operation_id = str(uuid7())
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code="OPEN-LINE-01",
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
                    carton_id="UPPER-CONCURRENT-001",
                    product_code="548",
                    cover_type="UPPER",
                    sequence_no=1,
                    drawn_pcs=1,
                    success_pcs=1,
                    ng_pcs=0,
                    operation_id=lower_supply_operation_id,
                    pending=False,
                    payload={},
                ),
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id="LOWER-CONCURRENT-001",
                    product_code="548",
                    cover_type="LOWER",
                    sequence_no=1,
                    drawn_pcs=1,
                    success_pcs=1,
                    ng_pcs=0,
                    operation_id=supply_operation_id,
                    pending=False,
                    payload={},
                ),
            ]
        )

    completion = {
        "operation_id": completed_operation_id,
        "operation": "opening_machine.task.completed@v1",
        "timestamp": 1,
        "data": {
            "task_id": task_id,
            "product_code": "548",
            "supply_report_operation_id": supply_operation_id,
        },
    }
    if callback_db.kw["bind"].dialect.name == "postgresql":
        responses = await asyncio.gather(
            callback_client.post("/api/v1/wms/events", json=completion),
            callback_client.post("/api/v1/wms/events", json=completion),
        )
        assert sorted(response.status_code for response in responses) == [200, 202]
    else:
        first = await callback_client.post("/api/v1/wms/events", json=completion)
        second = await callback_client.post("/api/v1/wms/events", json=completion)
        assert [first.status_code, second.status_code] == [202, 200]

    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert task.completed_operation_id == completed_operation_id
        assert task.state == "COMPLETED"
        assert task.pending is True
        assert (
            await session.scalar(
                select(func.count(OpeningTask.id)).where(
                    OpeningTask.task_id == task_id,
                    OpeningTask.completed_operation_id == completed_operation_id,
                )
            )
            == 1
        )


async def test_supply_report_recovery_rechecks_completion_and_creates_one_close_action(
    opening_line, callback_db, callback_client, callback_store
):
    """A recovered report unlocks the original completion and one ECS close action."""
    from types import SimpleNamespace

    line = opening_line
    task_id = line.code
    supply_operation_id = str(uuid7())
    completion_operation_id = str(uuid7())
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
                supply_report_operation_id=supply_operation_id,
                supply_report_message_id=1,
            )
        )

        session.add_all(
            [
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id="UPPER-RECOVERY-001",
                    product_code="548",
                    cover_type="UPPER",
                    sequence_no=1,
                    drawn_pcs=1,
                    success_pcs=1,
                    ng_pcs=0,
                    operation_id=supply_operation_id,
                    pending=True,
                    payload={},
                ),
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id="LOWER-RECOVERY-001",
                    product_code="548",
                    cover_type="LOWER",
                    sequence_no=1,
                    drawn_pcs=1,
                    success_pcs=1,
                    ng_pcs=0,
                    operation_id=str(uuid7()),
                    pending=True,
                    payload={},
                ),
            ]
        )

    completion = {
        "operation_id": completion_operation_id,
        "operation": "opening_machine.task.completed@v1",
        "timestamp": 1,
        "data": {
            "task_id": task_id,
            "product_code": "548",
            "supply_report_operation_id": supply_operation_id,
        },
    }
    first = await callback_client.post("/api/v1/wms/events", json=completion)
    assert first.status_code == 409
    assert first.json()["data"]["reason_code"] == "SUPPLY_REPORT_UNCONFIRMED"

    receipt = SimpleNamespace(
        delivery_status="FAILED",
        response_code="UNAVAILABLE",
        dispatch_in_progress=False,
        delivery_uncertain=False,
    )

    async def get_result(*args, **kwargs):
        return receipt

    line.service.capabilities.wms.get_result = get_result
    assert await line.service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        entries = (
            await session.scalars(
                select(OpeningSupplyEntry).where(OpeningSupplyEntry.task_id == task_id)
            )
        ).all()
        assert task.pending is True
        assert all(entry.pending for entry in entries)

    receipt.delivery_status = "DONE"
    receipt.response_code = "RECORDED"
    assert await line.service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        entries = (
            await session.scalars(
                select(OpeningSupplyEntry).where(OpeningSupplyEntry.task_id == task_id)
            )
        ).all()
        assert task.pending is False
        assert task.wait_reason is None
        assert all(not entry.pending for entry in entries)

    accepted = await callback_client.post("/api/v1/wms/events", json=completion)
    assert accepted.status_code == 202
    receipt.delivery_status = "FAILED"
    assert await line.service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert task.pending is True
        assert task.wait_reason == "SUPPLY_REPORT_UNCONFIRMED"

    receipt.delivery_status = "DONE"
    assert await line.service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert task.wait_reason is None
        assert task.pending is True
    duplicate = await callback_client.post("/api/v1/wms/events", json=completion)
    assert duplicate.status_code == 200
    assert await line.service.scan_pending() == 1
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert task.state == "COMPLETED"
        assert task.pending is True
        assert (
            await session.scalar(
                select(func.count(OpeningAction.id)).where(
                    OpeningAction.task_id == task_id,
                    OpeningAction.kind == "TASK_COMPLETED",
                )
            )
            == 1
        )


async def test_v119_open_carton_result_http_failure_is_idempotent_and_preserves_quantity(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """The confirmed v1.19 Result envelope reaches WES through the HTTP callback route."""
    from app.integrations.ecs_command import CommandOwner
    from app.main import app

    line = opening_line
    pick = await _issued_pick(line, callback_client)
    await _opening_event(callback_store, "SCAN1", pick["command_code"], "U-V119-001")
    await line.service.scan_pending()
    await line.deliver("carton.validate")
    await line.service.scan_pending()

    (claim,) = await line.store.claim(1, line.targets)
    wire = json.loads(claim.message.request_raw)
    assert wire["task_type"] == "OPEN_CARTON"
    assert wire["device_code"] == "TRACE-ARM02"
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)

    result = {
        "command_code": wire["command_code"],
        "device_code": "TRACE-ARM02",
        "result": "FAILED",
        "finish_time": 1793836804000,
        "data": {"supplier_result": "CUTTER_BLOCKED"},
        "error_detail": {"code": "CUT_FAILED", "msg": "cutter blocked"},
        "supplier_extension": {"trace_id": "现场-v119"},
    }
    first = await callback_client.post("/api/v1/callback/result", json=result)
    assert first.status_code == 200
    duplicate = await callback_client.post("/api/v1/callback/result", json=result)
    assert duplicate.status_code == 200
    assert await line.service.scan_pending() == 1

    async with callback_store() as session:
        command = await line.ecs.get_command(
            session,
            owner=CommandOwner("opening_machine"),
            command_code=wire["command_code"],
        )
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == line.code))
        carton = await session.scalar(select(OpeningCarton))
        assert command.status == "FAILED"
        assert command.result["error_detail"]["code"] == "CUT_FAILED"
        assert task.upper_processed_qty == 0
        assert task.wait_reason == "OPEN_CARTON_FAILED"
        assert (carton.state, carton.available_pcs) == ("RESERVED", 22)


async def test_v119_move_backward_result_http_replay_settles_arrival(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.integrations.ecs_command import CommandOwner
    from app.main import app

    line = opening_line
    task_id = line.code
    origin = "PICK-CACHED-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id="CACHED-V119-001",
                barcode="CACHED-V119-001",
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == "CACHED-V119-001")
        )
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton.carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"work_arrived": True, "source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836805000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
        "supplier_extension": "ignored",
    }
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert await line.service.scan_pending() == 1
    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == "CACHED-V119-001")
        )
        assert action.pending is False
        assert (carton.location, carton.state, carton.source_command_code) == (
            "OP-WORK01",
            "AT_WORK",
            origin,
        )


@pytest.mark.parametrize("result_first", [True, False])
async def test_v119_move_backward_result_and_arrival_order_have_same_settlement(
    opening_line, callback_db, callback_client, callback_store, monkeypatch, result_first
):
    import asyncio

    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.integrations.ecs_command import CommandOwner
    from app.main import app

    line = opening_line
    task_id = line.code
    carton_id = "ORDER-V119-001"
    origin = "PICK-ORDER-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:ORDER:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:ORDER:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836807000,
        "data": {},
        "error_detail": None,
    }
    if result_first:
        assert (
            await callback_client.post("/api/v1/callback/result", json=result)
        ).status_code == 200
        assert await line.service.scan_pending() == 1
        await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    else:
        await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
        assert await line.service.scan_pending() == 1
        assert (
            await callback_client.post("/api/v1/callback/result", json=result)
        ).status_code == 200
    if callback_db.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(
            _opening_event(callback_store, "WORK", origin, carton_id, "UPPER"),
            _opening_event(callback_store, "WORK", origin, carton_id, "UPPER"),
        )
    else:
        await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
        await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert await line.service.scan_pending() == 1
    async with callback_store() as session:
        from app.models import EcsResultEvidence

        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )
        assert action.pending is False
        assert (carton.location, carton.state) == ("OP-WORK01", "AT_WORK")


async def test_v119_event_result_task_recovery_reaches_one_persisted_state(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """A failed Result delivery can recover after the worker is rebuilt and replayed."""
    from types import SimpleNamespace

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.controllers import ecs_result as result_controller
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = "RECOVERY-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:RECOVERY:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:RECOVERY:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836808000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }

    original = result_controller.receive_ecs_result

    async def unavailable(*args, **kwargs):
        raise RuntimeError("simulated callback transaction failure")

    monkeypatch.setattr(result_controller, "receive_ecs_result", unavailable)
    failed = await callback_client.post("/api/v1/callback/result", json=result)
    assert failed.status_code == 503

    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")

    monkeypatch.setattr(result_controller, "receive_ecs_result", original)
    accepted = await callback_client.post("/api/v1/callback/result", json=result)
    assert accepted.status_code == 200

    rebuilt = OpeningMachineService(
        SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
        TaskStarted,
    )
    rebuilt.contracts[task_id] = LineContract(
        completion_device="TRACE-BUFFER",
        pcs_per_board=2,
        exception_notify=True,
    )
    assert await rebuilt.scan_pending() == 1

    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert await rebuilt.scan_pending() == 1

    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert task.state == "STARTED"
        assert task.pending is True
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (
            await session.scalar(
                select(func.count(OpeningAction.id)).where(
                    OpeningAction.task_id == task_id,
                    OpeningAction.kind == "MOVE_BACKWARD",
                )
            )
            == 1
        )
        assert (carton.location, carton.state, carton.source_command_code) == (
            "OP-WORK01",
            "AT_WORK",
            origin,
        )
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


async def test_v119_power_restart_preserves_event_result_and_replay_idempotency(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """Persisted ECS facts survive a database reconnect and remain replay-safe."""
    from types import SimpleNamespace

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = "POWER-RECOVERY-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:POWER:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:POWER:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836809000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }
    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200

    # Simulate a power loss and process restart. The next service uses the same
    # durable database, while the old session pool and worker instance are gone.
    await callback_db.kw["bind"].dispose()
    rebuilt = OpeningMachineService(
        SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
        TaskStarted,
    )
    rebuilt.contracts[task_id] = LineContract(
        completion_device="TRACE-BUFFER",
        pcs_per_board=2,
        exception_notify=True,
    )
    assert await rebuilt.scan_pending() == 1

    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert await rebuilt.scan_pending() == 1

    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert task.state == "STARTED"
        assert task.pending is True
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (carton.location, carton.state, carton.source_command_code) == (
            "OP-WORK01",
            "AT_WORK",
            origin,
        )
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


@pytest.mark.parametrize("event_first", [True, False])
async def test_v119_power_restart_recovers_interleaved_event_and_result(
    opening_line, callback_db, callback_client, callback_store, monkeypatch, event_first
):
    """A restart between interleaved ECS callbacks keeps one recoverable state."""
    from types import SimpleNamespace

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = f"INTERLEAVED-V119-{event_first}"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:INTERLEAVED:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:INTERLEAVED:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836810000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }
    if event_first:
        await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    else:
        assert (
            await callback_client.post("/api/v1/callback/result", json=result)
        ).status_code == 200

    await callback_db.kw["bind"].dispose()

    rebuilt = OpeningMachineService(
        SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
        TaskStarted,
    )
    rebuilt.contracts[task_id] = LineContract(
        completion_device="TRACE-BUFFER",
        pcs_per_board=2,
        exception_notify=True,
    )
    if event_first:
        assert (
            await callback_client.post("/api/v1/callback/result", json=result)
        ).status_code == 200
    else:
        await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    assert await rebuilt.scan_pending() == 1

    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert await rebuilt.scan_pending() == 1

    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert task.pending is True
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (carton.location, carton.state, carton.source_command_code) == (
            "OP-WORK01",
            "AT_WORK",
            origin,
        )
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


async def test_v119_power_restart_concurrent_scan_and_replay_keep_one_evidence_set(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """Concurrent recovery scans and callback replays remain idempotent after restart."""
    import asyncio
    from types import SimpleNamespace

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = "CONCURRENT-RECOVERY-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:CONCURRENT:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:CONCURRENT:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836811000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }

    await callback_db.kw["bind"].dispose()
    rebuilt = OpeningMachineService(
        SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
        TaskStarted,
    )
    rebuilt.contracts[task_id] = LineContract(
        completion_device="TRACE-BUFFER",
        pcs_per_board=2,
        exception_notify=True,
    )
    if callback_db.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Concurrent callback transaction requires PostgreSQL")

    async def replay_event():
        await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")

    async def replay_result():
        response = await callback_client.post("/api/v1/callback/result", json=result)
        assert response.status_code == 200

    await asyncio.gather(
        rebuilt.scan_pending(),
        rebuilt.scan_pending(),
        replay_event(),
        replay_event(),
        replay_result(),
        replay_result(),
    )
    await asyncio.gather(rebuilt.scan_pending(), rebuilt.scan_pending())

    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert task.pending is True
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (carton.location, carton.state, carton.source_command_code) == (
            "OP-WORK01",
            "AT_WORK",
            origin,
        )
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


async def test_v119_postgres_restart_result_failure_retry_recovers_one_evidence_set(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """A failed PostgreSQL Result callback is retryable after restart without duplication."""
    if callback_db.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL retry validation requires the disposable PostgreSQL lane")
    from types import SimpleNamespace

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.controllers import ecs_result as result_controller
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = "PG-RETRY-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:PG-RETRY:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:PG-RETRY:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836812000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }

    await callback_db.kw["bind"].dispose()
    rebuilt = OpeningMachineService(
        SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
        TaskStarted,
    )
    rebuilt.contracts[task_id] = LineContract(
        completion_device="TRACE-BUFFER",
        pcs_per_board=2,
        exception_notify=True,
    )
    original = result_controller.receive_ecs_result
    failed_once = True

    async def fail_once(*args, **kwargs):
        nonlocal failed_once
        if failed_once:
            failed_once = False
            raise RuntimeError("simulated PostgreSQL callback transaction failure")
        return await original(*args, **kwargs)

    monkeypatch.setattr(result_controller, "receive_ecs_result", fail_once)
    first = await callback_client.post("/api/v1/callback/result", json=result)
    assert first.status_code == 503
    second = await callback_client.post("/api/v1/callback/result", json=result)
    assert second.status_code == 200
    assert await rebuilt.scan_pending() == 1
    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert await rebuilt.scan_pending() == 1

    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (carton.location, carton.state) == ("OP-WORK01", "AT_WORK")
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


async def test_v119_postgres_restart_multiple_failures_and_interleaved_replays_converge(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """Repeated failed retries, scans, and callback replays converge to one state."""
    if callback_db.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL recovery validation requires the disposable PostgreSQL lane")
    import asyncio
    from types import SimpleNamespace

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.controllers import ecs_result as result_controller
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = "PG-MULTI-RETRY-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:MULTI-RETRY:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:MULTI-RETRY:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836813000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }

    await callback_db.kw["bind"].dispose()
    rebuilt = OpeningMachineService(
        SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
        TaskStarted,
    )
    rebuilt.contracts[task_id] = LineContract(
        completion_device="TRACE-BUFFER",
        pcs_per_board=2,
        exception_notify=True,
    )
    original = result_controller.receive_ecs_result
    remaining_failures = 2

    async def fail_twice(*args, **kwargs):
        nonlocal remaining_failures
        if remaining_failures:
            remaining_failures -= 1
            raise RuntimeError("simulated repeated PostgreSQL callback failure")
        return await original(*args, **kwargs)

    monkeypatch.setattr(result_controller, "receive_ecs_result", fail_twice)

    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    first = await callback_client.post("/api/v1/callback/result", json=result)
    assert first.status_code == 503
    assert await rebuilt.scan_pending() == 1

    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    second = await callback_client.post("/api/v1/callback/result", json=result)
    assert second.status_code == 503
    await asyncio.gather(rebuilt.scan_pending(), rebuilt.scan_pending())

    third = await callback_client.post("/api/v1/callback/result", json=result)
    assert third.status_code == 200
    await asyncio.gather(
        rebuilt.scan_pending(),
        rebuilt.scan_pending(),
        _opening_event(callback_store, "WORK", origin, carton_id, "UPPER"),
        callback_client.post("/api/v1/callback/result", json=result),
        callback_client.post("/api/v1/callback/result", json=result),
    )
    assert await rebuilt.scan_pending() == 1

    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert task.pending is True
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (carton.location, carton.state, carton.source_command_code) == (
            "OP-WORK01",
            "AT_WORK",
            origin,
        )
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


async def test_v119_postgres_cross_process_replay_and_scan_keep_evidence_consistent(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """Independent service/database pools converge after duplicate callbacks and scans."""
    if callback_db.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Cross-process validation requires the disposable PostgreSQL lane")
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.database import create_database_engine
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = "PG-CROSS-PROCESS-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:CROSS-PROCESS:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:CROSS-PROCESS:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836814000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }
    await callback_db.kw["bind"].dispose()
    second_engine = create_database_engine(
        callback_db.kw["bind"].url.render_as_string(hide_password=False)
    )
    second_factory = async_sessionmaker(second_engine, expire_on_commit=False)
    try:
        first_service = OpeningMachineService(
            SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
            TaskStarted,
        )
        second_service = OpeningMachineService(
            SimpleNamespace(session_factory=second_factory, ecs=line.ecs, wms=SimpleNamespace()),
            TaskStarted,
        )
        contract = LineContract(
            completion_device="TRACE-BUFFER",
            pcs_per_board=2,
            exception_notify=True,
        )
        first_service.contracts[task_id] = contract
        second_service.contracts[task_id] = contract

        async def replay_event():
            await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")

        async def replay_result():
            response = await callback_client.post("/api/v1/callback/result", json=result)
            assert response.status_code == 200

        await asyncio.gather(
            first_service.scan_pending(),
            second_service.scan_pending(),
            replay_event(),
            replay_event(),
            replay_result(),
            replay_result(),
        )
        await asyncio.gather(first_service.scan_pending(), second_service.scan_pending())
    finally:
        await second_engine.dispose()

    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (carton.location, carton.state) == ("OP-WORK01", "AT_WORK")
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


async def test_v119_postgres_aborted_callback_and_competing_recovery_converge(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """An aborted Result callback recovers without duplicate evidence under competing scans."""
    if callback_db.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Process recovery validation requires the disposable PostgreSQL lane")
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.controllers import ecs_result as result_controller
    from app.database import create_database_engine
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = "PG-ABORTED-PROCESS-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:ABORTED:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:ABORTED:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836815000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }

    await callback_db.kw["bind"].dispose()
    second_engine = create_database_engine(
        callback_db.kw["bind"].url.render_as_string(hide_password=False)
    )
    second_factory = async_sessionmaker(second_engine, expire_on_commit=False)
    try:
        first_service = OpeningMachineService(
            SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
            TaskStarted,
        )
        second_service = OpeningMachineService(
            SimpleNamespace(session_factory=second_factory, ecs=line.ecs, wms=SimpleNamespace()),
            TaskStarted,
        )
        contract = LineContract(
            completion_device="TRACE-BUFFER",
            pcs_per_board=2,
            exception_notify=True,
        )
        first_service.contracts[task_id] = contract
        second_service.contracts[task_id] = contract
        entered = asyncio.Event()
        release = asyncio.Event()
        original = result_controller.receive_ecs_result

        async def aborting_receive(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(result_controller, "receive_ecs_result", aborting_receive)
        abandoned = asyncio.create_task(
            callback_client.post("/api/v1/callback/result", json=result)
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        release.set()
        monkeypatch.setattr(result_controller, "receive_ecs_result", original)

        retry = await callback_client.post("/api/v1/callback/result", json=result)
        assert retry.status_code == 200
        await asyncio.gather(
            first_service.scan_pending(),
            second_service.scan_pending(),
            _opening_event(callback_store, "WORK", origin, carton_id, "UPPER"),
            callback_client.post("/api/v1/callback/result", json=result),
        )
        await asyncio.gather(first_service.scan_pending(), second_service.scan_pending())
    finally:
        await second_engine.dispose()

    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (carton.location, carton.state) == ("OP-WORK01", "AT_WORK")
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


async def test_v119_postgres_callback_abort_after_write_rolls_back_and_recovers(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    """Cancellation after Result writes but before commit leaves no duplicate evidence."""
    if callback_db.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Transaction interruption validation requires the disposable PostgreSQL lane")
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.businesses.opening_machine.contract import LineContract
    from app.businesses.opening_machine.ecs_command import MoveBackward
    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.controllers import ecs_result as result_controller
    from app.database import create_database_engine
    from app.integrations.ecs_command import CommandOwner
    from app.main import app
    from app.models import EcsResultEvidence

    line = opening_line
    task_id = line.code
    carton_id = "PG-ABORT-AFTER-WRITE-V119-001"
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=True,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                barcode=carton_id,
                product_code="548",
                cover_type="UPPER",
                available_pcs=5,
                location="OP-BUFFER01",
                state="CACHED",
            )
        )
        command = await line.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=f"MOVE_BACKWARD:ABORT-AFTER-WRITE:{task_id}",
            device_code="TRACE-BUFFER",
            timeout_ms=30000,
            command=MoveBackward(
                source={"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
            ),
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        origin = str(uuid7())
        carton.source_command_code = origin
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task_id,
                carton_id=carton_id,
                kind="MOVE_BACKWARD",
                sequence_no=1,
                state="SENT",
                action_ref=f"MOVE_BACKWARD:ABORT-AFTER-WRITE:{task_id}",
                command_code=command.command_code,
                device_code="TRACE-BUFFER",
                request_data={"source_command_code": origin},
                pending=True,
            )
        )

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    await _opening_event(callback_store, "WORK", origin, carton_id, "UPPER")
    result = {
        "command_code": command.command_code,
        "device_code": "TRACE-BUFFER",
        "result": "SUCCESS",
        "finish_time": 1793836816000,
        "data": {"supplier_result": "MOVE_FINISHED"},
        "error_detail": None,
    }

    await callback_db.kw["bind"].dispose()
    second_engine = create_database_engine(
        callback_db.kw["bind"].url.render_as_string(hide_password=False)
    )
    second_factory = async_sessionmaker(second_engine, expire_on_commit=False)
    try:
        first_service = OpeningMachineService(
            SimpleNamespace(session_factory=callback_db, ecs=line.ecs, wms=SimpleNamespace()),
            TaskStarted,
        )
        second_service = OpeningMachineService(
            SimpleNamespace(session_factory=second_factory, ecs=line.ecs, wms=SimpleNamespace()),
            TaskStarted,
        )
        contract = LineContract(
            completion_device="TRACE-BUFFER",
            pcs_per_board=2,
            exception_notify=True,
        )
        first_service.contracts[task_id] = contract
        second_service.contracts[task_id] = contract
        original = result_controller.receive_ecs_result
        written = asyncio.Event()

        async def abort_after_write(*args, **kwargs):
            await original(*args, **kwargs)
            written.set()
            raise asyncio.CancelledError

        monkeypatch.setattr(result_controller, "receive_ecs_result", abort_after_write)
        abandoned = asyncio.create_task(
            callback_client.post("/api/v1/callback/result", json=result)
        )
        await asyncio.wait_for(written.wait(), timeout=2)
        aborted = await abandoned
        assert aborted.status_code == 500
        monkeypatch.setattr(result_controller, "receive_ecs_result", original)

        retry = await callback_client.post("/api/v1/callback/result", json=result)
        assert retry.status_code == 200
        await asyncio.gather(
            first_service.scan_pending(),
            second_service.scan_pending(),
            _opening_event(callback_store, "WORK", origin, carton_id, "UPPER"),
            callback_client.post("/api/v1/callback/result", json=result),
        )
        await asyncio.gather(first_service.scan_pending(), second_service.scan_pending())
    finally:
        await second_engine.dispose()

    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == command.command_code)
        )
        carton = await session.scalar(
            select(OpeningCarton).where(OpeningCarton.carton_id == carton_id)
        )
        assert action.state == "APPLIED"
        assert action.pending is False
        assert (carton.location, carton.state) == ("OP-WORK01", "AT_WORK")
        assert (
            await session.scalar(
                select(func.count(CallbackReceipt.id)).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.device_code == "TRACE-WORK",
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(EcsResultEvidence.command_code)).where(
                    EcsResultEvidence.command_code == command.command_code
                )
            )
            == 1
        )


async def test_v119_task_completed_result_http_retry_recovers_without_duplicate_action(
    opening_line, callback_db, callback_client, callback_store, monkeypatch
):
    from types import SimpleNamespace

    from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
    from app.businesses.opening_machine.service import OpeningMachineService
    from app.controllers import ecs_result as result_controller
    from app.main import app

    line = opening_line
    task_id = line.code
    completed_operation_id = str(uuid7())
    supply_operation_id = str(uuid7())
    async with callback_db.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=task_id,
                workline_code=task_id,
                product_code="548",
                task_version=1,
                requested_sets=1,
                execution_target_sets=1,
                dispatch_sequence=1,
                state="COMPLETED",
                pending=True,
                completed_operation_id=completed_operation_id,
                supply_report_operation_id=supply_operation_id,
            )
        )
        session.add_all(
            [
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id="U-TC-V119",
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
                    carton_id="L-TC-V119",
                    product_code="548",
                    cover_type="LOWER",
                    sequence_no=1,
                    drawn_pcs=1,
                    success_pcs=1,
                    ng_pcs=0,
                    operation_id=str(uuid7()),
                    pending=False,
                    payload={},
                ),
            ]
        )

    service = OpeningMachineService(
        SimpleNamespace(
            session_factory=callback_db,
            ecs=line.ecs,
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )
    service.contracts = line.service.contracts
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    monkeypatch.setattr(app.state, "ecs_result_committed", None, raising=False)
    assert await service.scan_pending() == 1
    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(
                OpeningAction.task_id == task_id, OpeningAction.kind == "TASK_COMPLETED"
            )
        )
        assert action is not None
        command_code = action.command_code
        device_code = action.device_code

    (claim,) = await line.store.claim(1, line.targets)
    assert await line.store.before_send(claim, line.targets["opening-trace"])
    result = {
        "command_code": command_code,
        "device_code": device_code,
        "result": "SUCCESS",
        "finish_time": 1793836806000,
        "data": {},
        "error_detail": None,
    }
    original = result_controller.receive_ecs_result

    async def unavailable(*args, **kwargs):
        raise RuntimeError("simulated callback transaction failure")

    monkeypatch.setattr(result_controller, "receive_ecs_result", unavailable)
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 503
    monkeypatch.setattr(result_controller, "receive_ecs_result", original)
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert (await callback_client.post("/api/v1/callback/result", json=result)).status_code == 200
    assert await service.scan_pending() == 1
    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(
                OpeningAction.task_id == task_id, OpeningAction.kind == "TASK_COMPLETED"
            )
        )
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert action.state == "APPLIED"
        assert action.pending is False
        assert task.pending is False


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


@pytest.fixture
async def opening_http(callback_db, callback_client, monkeypatch):
    from urllib.parse import urlsplit

    import httpx

    from app.businesses.opening_machine.mock_wms import OpeningMachineWmsMock
    from app.controllers import dev_mock_wms
    from app.core import get_settings
    from app.http_client import AsyncHttpClient
    from app.integrations.ecs_command.clients import DynamicClients
    from app.main import app
    from app.models import Permission, Role, User
    from app.services.opening_mock import LINE
    from scripts.opening_ecs_mock import create_app
    from tests.helpers import bearer, loopback_app, simulator_client_factory

    monkeypatch.setattr(dev_mock_wms, "_mode", dev_mock_wms.MockWmsMode.accept)
    async with callback_db.begin() as session:
        perm = await session.scalar(
            select(Permission).where(Permission.code == "dev:ecs:send_real")
        )
        if not perm:
            perm = Permission(code="dev:ecs:send_real", name="Commissioning")
        operator = User(
            username="mockadmin",
            email="mock@example.com",
            hashed_password="disabled",
            roles=[Role(name="opening-test", permissions=[perm])],
        )
        session.add(operator)
        await session.flush()
        user = operator.id
    async with AsyncExitStack() as stack:
        wes = await stack.enter_async_context(loopback_app(app))
        origin = await stack.enter_async_context(loopback_app(create_app(urlsplit(wes).port)))
        monkeypatch.setattr(
            get_settings(),
            "RELIABLE_TARGETS",
            {
                "targets": {
                    name: {"base_url": wes, "protocol": name}
                    for name in ("wms-facts", "wms-decisions")
                }
            },
        )
        line = await _build_line(callback_db, ecs_url=origin, wms_url=wes, code=LINE)
        monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
        monkeypatch.setattr(
            app.state, "opening_machine_wms_mock", OpeningMachineWmsMock(line.code, "548")
        )
        line.provider = DynamicClients(factory=simulator_client_factory([origin]))
        stack.push_async_callback(line.provider.aclose)
        line.clients = {}
        for name, target in line.targets.items():
            if target.base_url:
                line.clients[name] = client = AsyncHttpClient(target.http_config())
                stack.push_async_callback(client.aclose)
        line.peer = await stack.enter_async_context(
            httpx.AsyncClient(base_url=origin, trust_env=False)
        )
        line.operator = await stack.enter_async_context(
            httpx.AsyncClient(base_url=wes, headers=bearer(user), trust_env=False)
        )
        yield line


TASKS = "/api/v1/dev/opening-machine/wms/tasks"


async def test_opening_wms_http_controls_keep_original_task_and_revision(
    opening_http, callback_client
):
    client = opening_http.operator
    task = dict(task_id="control", upper_qty=10, lower_qty=6)
    path = TASKS + "/control"
    assert (await callback_client.post(TASKS, json=task)).status_code == 401
    first = await client.post(TASKS, json=task)
    assert first.status_code == 202, first.text
    replay = await client.post(TASKS, json=task)
    assert (
        replay.status_code == 200 and replay.json()["operation_id"] == first.json()["operation_id"]
    )
    assert (await client.post(TASKS, json={**task, "upper_qty": 8})).status_code == 409
    assert (await client.post(path + "/complete")).status_code == 409
    change = dict(task_version=2, upper_qty=8, lower_qty=4)
    assert (await client.put(path + "/quantities", json=change)).status_code == 202
    assert (await client.put(path + "/quantities", json=change)).status_code == 200
    assert (await client.post(path + "/cancel")).status_code == 202
    status = (await client.get(path)).json()
    assert status["cancelled"] and status["upper_qty"] == 8 and status["task_version"] == 2
    assert await opening_http.service.scan_pending() == 0


async def test_opening_http_refuses_nonlocal_device_route(opening_http, callback_db):
    from app.models import Device, DeviceRoute

    async with callback_db.begin() as session:
        device = await session.scalar(select(Device).where(Device.device_code == "MOCK-ARM01"))
        route = DeviceRoute(
            id=str(uuid7()), device_code=device.device_code, ecs_origin="http://ecs.invalid"
        )
        session.add(route)
        await session.flush()
        device.current_route_id = route.id
    response = await opening_http.operator.post(
        TASKS, json=dict(task_id="blocked", upper_qty=5, lower_qty=3)
    )
    assert response.status_code == 409
    async with callback_db() as session:
        assert await session.scalar(select(OpeningTask)) is None


async def _conflict_during_consumption(line, callback_store, monkeypatch, conflict):
    import asyncio

    from app.integrations.ecs_command.result import receive_ecs_result

    advance = line.service.scan_pending
    # Once the worker has read SUCCESS, a competing callback cannot commit
    # until that same transaction has finished consuming the result.
    original = line.ecs.get_command
    ready = asyncio.Event()
    resume = asyncio.Event()

    async def pause(*args, **kwargs):
        result = await original(*args, **kwargs)
        ready.set()
        await resume.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(line.ecs, "get_command", pause)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            group.create_task(advance())
            await ready.wait()
            async with callback_store.begin() as session:
                pid = await session.scalar(text("SELECT pg_backend_pid()"))
                delivery = group.create_task(
                    receive_ecs_result(session, json.dumps(conflict).encode(), line.ecs)
                )
                async with callback_store() as observer:
                    while not await observer.scalar(
                        text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}
                    ):
                        assert not delivery.done()
                        await observer.rollback()
                resume.set()
                assert (await delivery).status_code == 409


@pytest.mark.parametrize("order", ["success_first", "failure_first", "during_release"])
async def test_conflicting_close_is_serialized_with_line_release(
    opening_line, callback_store, callback_client, order, monkeypatch
):
    import asyncio

    from app.integrations.ecs_command.result import receive_ecs_result

    line = opening_line
    first = "X" * 77
    async with callback_store.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id=first,
                workline_code=line.code,
                product_code="548",
                task_version=1,
                requested_sets=1,
                dispatch_sequence=1,
                state="COMPLETED",
                completed_operation_id=str(uuid7()),
                pending=True,
            )
        )
    next_task = line.mock.submit_task(
        operation_id=str(uuid7()), task_id="next", upper_qty=1, lower_qty=1, dispatch_sequence=2
    )
    assert (await callback_client.post("/api/v1/wms/events", json=next_task)).status_code == 202
    advance = line.service.scan_pending
    await advance()
    failed_first = order == "failure_first"
    close = await line.finish("TASK_COMPLETED", failed=failed_first)
    conflict = dict(
        command_code=close["command_code"],
        device_code=close["device_code"],
        finish_time=2,
        data={},
        result="SUCCESS" if failed_first else "FAILED",
        error_detail=None if failed_first else {"code": "BUFFER_BUSY", "msg": "occupied"},
    )
    if order == "during_release" and callback_store.kw["bind"].dialect.name == "postgresql":
        await _conflict_during_consumption(line, callback_store, monkeypatch, conflict)
        async with callback_store() as session:
            assert not (
                await session.scalar(select(OpeningTask).where(OpeningTask.task_id == first))
            ).pending
        return
    async with callback_store.begin() as session:
        reply = await receive_ecs_result(session, json.dumps(conflict).encode(), line.ecs)
        assert reply.status_code == 409
    if callback_store.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(advance(), advance())
    await advance()
    await advance()
    async with callback_store() as session:
        tasks = {t.task_id: t for t in await session.scalars(select(OpeningTask))}
        assert tasks[first].pending and tasks[first].wait_reason == "CLOSE_RESULT_CONFLICT"
        assert tasks["next"].state == "QUEUED" and tasks["next"].started_operation_id is None
        (action,) = (await session.scalars(select(OpeningAction))).all()
        assert action.command_code == close["command_code"] and action.state != "APPLIED"
    assert not await line.store.claim(1, line.targets)


@pytest.mark.parametrize(
    "qty,started,cached",
    [
        (2000, False, False),
        (2002, False, False),
        (2014, False, True),
        (2014, True, False),
        (2014, True, True),
    ],
)
async def _opening_event(store, device, source, carton, cover=None, *, timestamp=1, mock=False):
    from app.businesses import catalog
    from app.integrations.ecs_callback.receiver import receive_ecs_event
    from app.services.device_bindings import resolve_binding

    data = dict(
        barcode=carton,
        source_command_code=source,
        location="OP-STATION_SCAN1" if mock else "CARTON_SCAN",
    )
    if cover:
        data.update(carton_id=carton, cover_type=cover, location="OP-WORK01")
        if device == "BUFFER":
            data.update(location="OP-BUFFER01", buffer_no=1)
    async with store.begin() as session:
        response = await receive_ecs_event(
            session,
            json.dumps(
                dict(
                    device_code=f"MOCK-{device}" if mock else f"TRACE-{device}",
                    event_type="CARTON_ARRIVED" if cover else "SCAN_COMPLETED",
                    timestamp=timestamp,
                    data=data,
                )
            ).encode(),
            resolve_binding=resolve_binding,
            resolve_input_target=catalog.input_target,
        )
        assert response.status_code == 200


async def _start_with_tail_boxes(
    line, store, client, *, upper=10, start_only=False, cache_evidence="valid"
):
    from app.businesses.opening_machine.ecs_command import OpenCarton
    from app.businesses.opening_machine.models import OpeningCarton
    from app.integrations.ecs_command import CommandOwner

    async with store.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id="old",
                workline_code=line.code,
                product_code="548",
                task_version=1,
                requested_sets=2,
                lower_processed_qty=2,
                dispatch_sequence=1,
                state="COMPLETED",
                pending=False,
            )
        )
        if upper <= 10 and cache_evidence != "missing":
            request = OpenCarton(
                task_id="old",
                carton_id="LOWER",
                product_code="548",
                cover_type="LOWER",
                max_get_layers=1,
                source_command_code=str(uuid7()),
            )
            ref = str(uuid7())
            command = await line.ecs.create(
                session,
                owner=CommandOwner("opening_machine"),
                call_key=ref,
                device_code="TRACE-ARM02",
                timeout_ms=30000,
                command=request,
            )
            session.add(
                OpeningAction(
                    id=str(uuid7()),
                    task_id="old",
                    carton_id="LOWER",
                    kind="OPEN_CARTON",
                    sequence_no=1,
                    state="APPLIED",
                    action_ref=ref,
                    command_code=command.command_code,
                    device_code="TRACE-ARM02",
                    request_data={
                        **request.model_dump(),
                        "planned_qty": 2,
                        "settled": True,
                        "cache_arrived": True,
                    },
                    pending=False,
                )
            )
        for cover, qty, loc, state in [
            ("UPPER", upper, "OP-WORK01", "AT_WORK"),
            ("LOWER", 6, "OP-BUFFER01", "CACHED"),
        ]:
            if upper > 10 and cover == "LOWER":
                continue
            session.add(
                OpeningCarton(
                    id=str(uuid7()),
                    task_id="old",
                    carton_id=cover,
                    barcode=cover,
                    product_code="548",
                    cover_type=cover,
                    available_pcs=qty,
                    location=loc,
                    state=state,
                    source_command_code=(
                        request.source_command_code
                        if cover == "LOWER"
                        and cache_evidence in {"valid", "conflict", "quantity", "open_only"}
                        else str(uuid7())
                    ),
                )
            )
    if upper <= 10 and cache_evidence != "missing":
        wire = await line.finish(
            "OPEN_CARTON",
            result_data={"actual_qty": 1} if cache_evidence == "quantity" else {},
        )
        if cache_evidence == "conflict":
            async with store.begin() as session:
                await _conflict(session, line, wire)
    for seq, name in [(2, "first"), (3, "next")]:
        body = line.mock.submit_task(
            operation_id=str(uuid7()),
            task_id=name,
            upper_qty=10,
            lower_qty=6,
            dispatch_sequence=seq,
        )
        assert (await client.post("/api/v1/wms/events", json=body)).status_code == 202
    if cache_evidence != "valid":
        return
    await line.service.scan_pending()
    await line.deliver("task.started")
    if not start_only:
        await line.service.scan_pending()


def _failure(wire):
    return dict(
        command_code=wire["command_code"],
        device_code=wire["device_code"],
        result="FAILED",
        data={},
        finish_time=2,
        error_detail={"code": "DEVICE_BUSY", "msg": "occupied"},
    )


async def _conflict(session, line, wire):
    from app.integrations.ecs_command.result import receive_ecs_result

    reply = await receive_ecs_result(session, json.dumps(_failure(wire)).encode(), line.ecs)
    assert reply.status_code == 409


@pytest.mark.parametrize("kind", ["PICK_AND_PUT", "OPEN_CARTON"])
async def test_result_conflict_blocks_action_consumption(
    opening_line, callback_store, callback_client, monkeypatch, kind
):
    import asyncio

    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    advance = line.service.scan_pending
    if kind in {"PICK_AND_PUT", "OPEN_CARTON"}:
        body = line.mock.submit_task(
            operation_id=str(uuid7()), task_id="first", upper_qty=10, lower_qty=6
        )
        assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202
        await advance()
        await line.deliver("task.started")
        await advance()
        wire = await line.finish("PICK_AND_PUT")
        await _opening_event(callback_store, "SCAN1", wire["command_code"], "UPPER")
        if kind == "OPEN_CARTON":
            await advance()
            await line.deliver("carton.validate")
            await advance()
            wire = await line.finish(kind)
            await _opening_event(callback_store, "WORK", wire["command_code"], "UPPER", "UPPER")

    if callback_store.kw["bind"].dialect.name == "postgresql":
        # Hold the conflicting writer open. The worker must wait for its commit.
        backend = asyncio.get_running_loop().create_future()
        original = line.ecs.get_command

        async def read(session, **kwargs):
            backend.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            return await original(session, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(line.ecs, "get_command", read)
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                async with callback_store.begin() as session:
                    await _conflict(session, line, wire)
                    worker = group.create_task(advance())
                    pid = await backend
                    async with callback_store() as observer:
                        while not await observer.scalar(
                            text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}
                        ):
                            assert not worker.done()
                            await observer.rollback()
        await asyncio.gather(advance(), advance())
    else:
        async with callback_store.begin() as session:
            await _conflict(session, line, wire)
        await advance()
    assert not await line.store.claim(1, line.targets)
    async with callback_store() as session:
        action = await session.scalar(
            select(OpeningAction).where(OpeningAction.command_code == wire["command_code"])
        )
        assert action.state == "SENT"
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
        assert task.wait_reason == "ACTION_RESULT_CONFLICT"
        assert task.pending and task.upper_processed_qty == (10 if kind == "MOVE_BACKWARD" else 0)
        if kind == "MOVE_BACKWARD":
            box = await session.scalar(
                select(OpeningCarton).where(OpeningCarton.carton_id == "LOWER")
            )
            assert box.state == "CACHED"


async def _scan_concurrently(line, store):
    import asyncio

    advance = line.service.scan_pending
    if store.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(advance(), advance())
    else:
        await advance()
        await advance()


async def _migrate_opening(store, direction, revision):
    from tests.helpers import run_alembic

    engine = store.kw["bind"]
    if engine.dialect.name == "postgresql":
        url = engine.url.render_as_string(hide_password=False)
        await engine.dispose()
        result = await run_alembic(url, direction, revision)
        assert result.returncode == 0, result.stderr


async def test_waiting_orders_do_not_starve_later_close(opening_line, callback_store):
    from app.models import WorkLine

    line = opening_line
    ids = sorted(str(uuid7()) for _ in range(101))
    async with callback_store.begin() as db:
        db.add(
            WorkLine(
                line_code="OTHER",
                line_name="Other",
                business_code="opening_machine",
                device_bindings={},
                position_bindings={},
            )
        )
        for index, identity in enumerate(ids):
            closing = index == 100
            db.add(
                OpeningTask(
                    id=identity,
                    task_id=str(index),
                    workline_code=line.code if index >= 50 else "OTHER",
                    product_code="548",
                    task_version=1,
                    requested_sets=2,
                    dispatch_sequence=index + 1,
                    state="COMPLETED" if closing else "STARTED",
                    pending=True,
                    execution_target_sets=2,
                    completed_operation_id=str(uuid7()) if closing else None,
                )
            )
    await _scan_concurrently(line, callback_store)
    close = await line.finish("TASK_COMPLETED")
    assert close["params"]["task_id"] == "100"
    await line.service.scan_pending(limit=25)
    async with callback_store() as db:
        assert not (
            await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "100"))
        ).pending
        assert await db.scalar(select(func.count()).select_from(OpeningAction)) == 1


@opening_migration
async def test_two_lines_claim_one_outbound_validation(
    opening_line, callback_store, callback_client
):
    from app.services.opening_mock import LINE

    second = await _build_line(callback_store, code=LINE, ecs_url="http://127.0.0.1:18881")
    opening_line.service.contracts.update(second.service.contracts)
    second.service.contracts.update(opening_line.service.contracts)
    picks = []
    for line in (opening_line, second):
        body = line.mock.submit_task(
            operation_id=str(uuid7()), task_id=line.code, upper_qty=10, lower_qty=6
        )
        assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202
        await line.service.scan_pending()
        await line.deliver("task.started")
        await line.service.scan_pending()
        picks.append(await line.finish("PICK_AND_PUT"))
    await _opening_event(callback_store, "SCAN1", picks[0]["command_code"], "SAME")
    await _opening_event(callback_store, "SCAN1", picks[1]["command_code"], "SAME", mock=True)
    if callback_store.kw["bind"].dialect.name == "postgresql":
        async with callback_store.begin() as db:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('opening_machine:outbound:SAME'))")
            )
            await _scan_concurrently(opening_line, callback_store)
            assert not await opening_line.store.claim(1, opening_line.targets)
    await _scan_concurrently(opening_line, callback_store)
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    await _migrate_opening(callback_store, "upgrade", "head")
    await _scan_concurrently(opening_line, callback_store)
    async with callback_store() as db:
        tasks = (await db.scalars(select(OpeningTask))).all()
        assert sum(t.wait_reason == "CARTON_VALIDATION_CONFLICT" for t in tasks) == 1
        actions = (await db.scalars(select(OpeningAction))).all()
        assert len(actions) == 2
        (owner,) = [a for a in actions if a.request_data.get("validation")]
        original = owner.request_data["validation"]["operation_id"]
    winner = opening_line if owner.task_id == opening_line.code else second
    validation = await winner.deliver("carton.validate")
    assert validation["operation_id"] == original
    await _scan_concurrently(winner, callback_store)
    opened = await winner.finish("OPEN_CARTON")
    assert opened["params"]["carton_id"] == "SAME"
    assert not await winner.store.claim(1, winner.targets)


async def _station_event(line, store, device, event_type, data, timestamp=1):
    from app.businesses import catalog
    from app.businesses.runtime import BusinessRuntime
    from app.integrations.ecs_callback.receiver import receive_ecs_event
    from app.services.device_bindings import resolve_binding

    async with store.begin() as session:
        result = await receive_ecs_event(
            session,
            json.dumps(
                dict(
                    device_code=f"TRACE-{device}",
                    event_type=event_type,
                    timestamp=timestamp,
                    data=data,
                )
            ).encode(),
            resolve_binding=resolve_binding,
            resolve_input_target=catalog.input_target,
            runtime=BusinessRuntime({}, {"opening_machine": line.service}),
        )
        assert result.status_code == 200


async def test_line_requires_confirmed_contract_and_device_bindings(
    opening_line, callback_store, callback_client
):
    line = opening_line
    contract = line.service.contracts.pop(line.code)
    body = line.mock.submit_task(
        operation_id=str(uuid7()), task_id=line.code, upper_qty=5, lower_qty=3
    )
    assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202
    await _scan_concurrently(line, callback_store)
    async with callback_store() as db:
        task = await db.scalar(select(OpeningTask))
        assert (task.state, task.wait_reason) == ("QUEUED", "ECS_CONTRACT_UNCONFIRMED")
    assert not await line.store.claim(1, line.targets)
    line.service.contracts[line.code] = contract
    await _scan_concurrently(line, callback_store)
    async with callback_store() as db:
        task = await db.scalar(select(OpeningTask))
        assert task.wait_reason is None


@pytest.mark.parametrize("scenario", ["canonical", "reject", "no_pick"])
async def test_original_pick_identity_and_refusal_recovery(
    opening_line, callback_store, callback_client, scenario
):
    import time

    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    body = line.mock.submit_task(
        operation_id=str(uuid7()), task_id=line.code, upper_qty=5, lower_qty=3
    )
    assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202
    await line.service.scan_pending()
    await line.deliver("task.started")
    await line.service.scan_pending()
    pick = await line.finish(
        "PICK_AND_PUT",
        result_data={
            "actual_qty": 0 if scenario == "no_pick" else 1,
            "pick_and_put_result": "PUT_FINISHED",
        },
    )
    code = pick["command_code"]
    assert pick["params"]["source"] == dict(
        location_type="BIN", location_id="UPPER_SOURCE", cover_type="UPPER", bin_type="548"
    )
    await _opening_event(callback_store, "ARM02", code, "OTHER")
    raw = "R" * 200 if scenario == "canonical" else "U001"
    await _opening_event(callback_store, "SCAN1", code, raw)
    await _scan_concurrently(line, callback_store)
    if scenario == "no_pick":
        assert not await line.store.claim(1, line.targets)
        async with callback_store() as db:
            assert (await db.scalar(select(OpeningTask))).wait_reason == "PICK_RESULT_UNCONFIRMED"
        return
    await line.deliver("carton.validate", scenario=scenario)
    await _scan_concurrently(line, callback_store)
    if scenario == "reject":
        await _deliver_ng(line, code)
        for idx, source in enumerate(("wrong", code, code)):
            await _station_event(
                line,
                callback_store,
                "NG",
                "REJECTED_CARTON_REMOVED",
                dict(location="STATION_INPUT01", source_command_code=source),
                idx + 1,
            )
            await _scan_concurrently(line, callback_store)
            if not idx:
                assert not await line.store.claim(1, line.targets)
        retry = await line.finish("PICK_AND_PUT")
        assert retry["command_code"] != code
        assert retry["params"] == pick["params"]
        assert not await line.store.claim(1, line.targets)
        return
    opening = await line.finish("OPEN_CARTON")
    assert opening["params"]["source_command_code"] == code
    assert opening["params"]["carton_id"] == "CANONICAL"
    identity = dict(
        carton_id="CANONICAL", barcode=raw, cover_type="UPPER", source_command_code=code
    )
    await _station_event(
        line,
        callback_store,
        "ROLL",
        "CARTON_ARRIVED",
        dict(**identity, location="OP-BUFFER_BEFORE_WORK"),
    )
    work = dict(**identity, location="OP-WORK01")
    await _station_event(line, callback_store, "WORK", "CARTON_ARRIVED", work, 1)
    await _scan_concurrently(line, callback_store)
    assert not await line.store.claim(1, line.targets)

    async def arrive(source):
        await _station_event(
            line,
            callback_store,
            "WORK",
            "CARTON_ARRIVED",
            {**work, "source_command_code": source},
            time.time_ns() // 1_000_000,
        )

    if callback_store.kw["bind"].dialect.name == "postgresql":
        import asyncio

        await asyncio.gather(arrive(code), arrive(opening["command_code"]), arrive(code))
    else:
        await arrive(code)
    await _scan_concurrently(line, callback_store)
    assert not await line.store.claim(1, line.targets)
    async with callback_store() as db:
        carton = await db.scalar(select(OpeningCarton))
        task = await db.scalar(select(OpeningTask))
        assert (carton.carton_id, carton.barcode, carton.available_pcs) == ("CANONICAL", raw, 17)
        assert (carton.state, carton.source_command_code) == ("AT_WORK", code)
        assert task.upper_processed_qty == 5 and task.wait_reason is None


async def test_station_events_report_once_with_matching_line(opening_line, callback_store):
    line = opening_line
    op = str(uuid7())
    async with callback_store.begin() as db:
        db.add(
            OpeningTask(
                id=str(uuid7()),
                workline_code=line.code,
                task_id="active",
                started_operation_id=op,
                task_version=1,
                product_code="548",
                requested_sets=2,
                dispatch_sequence=1,
                state="STARTED",
            )
        )
    await _station_event(
        line,
        callback_store,
        "A",
        "PALLETS_EMPTY",
        dict(location="STATION_A", start_operation_id="old"),
    )
    assert not await line.store.claim(1, line.targets)
    for device, event in (("A", "PALLETS_EMPTY"), ("C", "PALLETS_FULL"), ("E", "WASTE_FULL")):
        data = dict(location=f"STATION_{device}", start_operation_id=op)
        for _ in range(2):
            await _station_event(line, callback_store, device, event, data)
        report = await line.deliver("station.event_report")
        assert report["data"] == dict(
            workline_code=line.code, event_type=event, location=data["location"], occurred_at=1
        )
        assert not await line.store.claim(1, line.targets)


async def _issued_pick(line, client):
    body = line.mock.submit_task(
        operation_id=str(uuid7()), task_id=line.code, upper_qty=5, lower_qty=3
    )
    assert (await client.post("/api/v1/wms/events", json=body)).status_code == 202
    await line.service.scan_pending()
    await line.deliver("task.started")
    await line.service.scan_pending()
    return await line.finish("PICK_AND_PUT")


async def _deliver_ng(line, source, *, unavailable=False):
    from datetime import UTC, datetime

    from app.http_client import DeliveryState, HttpResult
    from app.reliable.store import AttemptOutcome
    from app.reliable.types import MessageStatus

    (claim,) = await line.store.claim(2, line.targets)
    adapter = line.adapters["ecs-command"]
    target = line.targets[claim.message.target]
    request = adapter.build_request(claim.message, target)
    assert (request.method, request.path) == ("POST", "/api/v1/device/command")
    assert json.loads(request.body) == {"source_command_code": source, "decision": "NG"}
    assert await line.store.before_send(claim, target)
    status, message = (503, "TEMPORARILY_UNAVAILABLE") if unavailable else (200, "ACK")
    result = HttpResult(
        DeliveryState.HTTP_RESPONSE_COMPLETE,
        None,
        status,
        (("content-type", "application/json"),),
        json.dumps({"code": status, "message": message}).encode(),
    )
    assert await line.store.finish(
        claim,
        AttemptOutcome(
            MessageStatus.PENDING if unavailable else MessageStatus.DONE,
            result=result,
            verdict=adapter.classify_response(claim.message, result),
            next_attempt_at=datetime.now(UTC) if unavailable else None,
        ),
    )
    return claim.message.operation_id, request.body


@pytest.mark.parametrize("early", [True, False])
async def test_removed_refusal_allows_fresh_validation_once(
    opening_line, callback_store, callback_client, early
):
    import asyncio

    line = opening_line
    pick = await _issued_pick(line, callback_client)
    code = pick["command_code"]
    await _opening_event(callback_store, "SCAN1", code, "U001")
    await line.service.scan_pending()
    first = await line.deliver("carton.validate", scenario="reject")
    if not early:
        await _scan_concurrently(line, callback_store)

    async def removed():
        await _station_event(
            line,
            callback_store,
            "NG",
            "REJECTED_CARTON_REMOVED",
            dict(location="STATION_INPUT01", source_command_code=code),
        )

    if callback_store.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(removed(), removed())
    else:
        await removed()
    await _scan_concurrently(line, callback_store)
    await removed()
    await _scan_concurrently(line, callback_store)
    original = await _deliver_ng(line, code, unavailable=True)
    await _scan_concurrently(line, callback_store)
    assert await _deliver_ng(line, code) == original
    await _scan_concurrently(line, callback_store)
    await _scan_concurrently(line, callback_store)
    retry = await line.finish("PICK_AND_PUT")
    assert retry["command_code"] != code
    await _opening_event(callback_store, "SCAN1", retry["command_code"], "U001")
    await _scan_concurrently(line, callback_store)
    second = await line.deliver("carton.validate")
    assert first["operation_id"] != second["operation_id"]
    await _scan_concurrently(line, callback_store)
    assert (await line.finish("OPEN_CARTON"))["params"]["source_command_code"] == retry[
        "command_code"
    ]
    assert not await line.store.claim(1, line.targets)


@opening_migration
async def test_upgrade_accepts_original_arm02_scan_once(
    opening_line, callback_store, callback_client
):
    line = opening_line
    pick = await _issued_pick(line, callback_client)
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    async with callback_store.begin() as db:
        action = await db.scalar(select(OpeningAction))
        data = action.request_data
        action.request_data = {
            **data,
            "source": {
                k: v for k, v in data["source"].items() if k not in {"bin_type", "cover_type"}
            },
        }
    await _migrate_opening(callback_store, "upgrade", "head")
    contract = line.service.contracts.pop(line.code)
    await _opening_event(callback_store, "ARM02", pick["command_code"], "U001")
    await _scan_concurrently(line, callback_store)
    assert not await line.store.claim(1, line.targets)
    line.service.contracts[line.code] = contract
    await _opening_event(callback_store, "ARM02", pick["command_code"], "U001")
    await _scan_concurrently(line, callback_store)
    assert (await line.deliver("carton.validate"))["data"]["barcode"] == "U001"
    assert not await line.store.claim(1, line.targets)


async def test_opening_callbacks_use_binding_and_command_identity_without_signer_allowlist(
    opening_line, callback_store, callback_client, monkeypatch
):
    from app.businesses.runtime import BusinessRuntime
    from app.main import app
    from app.models import WorkLine
    from app.services.device_bindings import resolve_binding

    line = opening_line
    pick = await _issued_pick(line, callback_client)
    monkeypatch.setattr(app.state, "ecs_commands", line.ecs, raising=False)
    monkeypatch.setattr(
        app.state,
        "business_runtime",
        BusinessRuntime({}, {"opening_machine": line.service}),
        raising=False,
    )
    monkeypatch.setattr(app.state, "ecs_event_binding_resolver", resolve_binding, raising=False)
    event = dict(
        device_code="TRACE-C",
        event_type="PALLETS_FULL",
        timestamp=1,
        data=dict(location="STATION_C"),
    )
    assert (await callback_client.post("/api/v1/callback/event", json=event)).status_code == 200
    async with callback_store.begin() as session:
        work = await session.scalar(select(WorkLine).where(WorkLine.line_code == line.code))
        work.device_bindings = {**work.device_bindings, "ARM01": "REPLACEMENT"}
    body = dict(
        command_code=pick["command_code"],
        device_code=pick["device_code"],
        result="SUCCESS",
        finish_time=1,
        data={},
    )
    assert (await callback_client.post("/api/v1/callback/result", json=body)).status_code == 200
    unknown = {**body, "command_code": str(uuid7())}
    assert (await callback_client.post("/api/v1/callback/result", json=unknown)).status_code == 404
    other = dict(device_code="UNRELATED", event_type="OTHER", timestamp=1, data={})
    assert (await callback_client.post("/api/v1/callback/event", json=other)).status_code == 200


@pytest.mark.parametrize("scanned", [True, False])
async def test_removal_without_rejection_never_releases_pick(
    opening_line, callback_store, callback_client, scanned
):
    line = opening_line
    code = (await _issued_pick(line, callback_client))["command_code"]
    if scanned:
        await _opening_event(callback_store, "SCAN1", code, "U001")
        await line.service.scan_pending()
    await _station_event(
        line,
        callback_store,
        "NG",
        "REJECTED_CARTON_REMOVED",
        dict(location="STATION_INPUT01", source_command_code=code),
    )
    if scanned:
        await line.deliver("carton.validate")
    await _scan_concurrently(line, callback_store)
    async with callback_store() as db:
        task = await db.scalar(select(OpeningTask))
        assert task.pending and task.wait_reason == (
            "REMOVAL_OUTBOUND_CONFLICT" if scanned else "REMOVAL_UNCONFIRMED"
        )
    assert not await line.store.claim(1, line.targets)


@pytest.mark.parametrize("decision", ["unrequested", "reject", "allow", "opened"])
@opening_migration
async def test_removal_survives_legacy_pick_and_committed_open(
    opening_line, callback_store, callback_client, decision
):
    import asyncio

    line = opening_line
    code = (await _issued_pick(line, callback_client))["command_code"]
    if decision != "unrequested":
        await _opening_event(callback_store, "SCAN1", code, "U001")
        await line.service.scan_pending()
        await line.deliver("carton.validate", scenario="reject" if decision == "reject" else None)
    if decision == "opened":
        await line.service.scan_pending()
    else:
        await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
        async with callback_store.begin() as db:
            pick = await db.scalar(select(OpeningAction))
            pick.state, pick.pending, pick.carton_id = "APPLIED", False, "U001"
            pick.request_data = {k: v for k, v in pick.request_data.items() if k != "barcode"}
        await _migrate_opening(callback_store, "upgrade", "head")

    async def removed(stamp):
        await _station_event(
            line,
            callback_store,
            "NG",
            "REJECTED_CARTON_REMOVED",
            dict(location="STATION_INPUT01", source_command_code=code),
            stamp,
        )

    async def first_receipt():
        async with callback_store() as db:
            pick = await db.scalar(select(OpeningAction).where(OpeningAction.command_code == code))
            return pick.request_data["removal_receipt"]

    await removed(1)
    receipt = await first_receipt()
    assert receipt
    if callback_store.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(removed(1), removed(2), line.service.scan_pending())
    else:
        await removed(1)
        await removed(2)
    await _scan_concurrently(line, callback_store)
    await _scan_concurrently(line, callback_store)
    assert await first_receipt() == receipt
    if decision == "reject":
        await _deliver_ng(line, code)
        await _scan_concurrently(line, callback_store)
        await _scan_concurrently(line, callback_store)
        assert (await line.finish("PICK_AND_PUT"))["command_code"] != code
    else:
        if decision == "opened":
            # Finish the original frozen command. Do not manufacture a replacement.
            original = await line.finish("OPEN_CARTON")
            await _opening_event(callback_store, "WORK", original["command_code"], "U001", "UPPER")
            await _scan_concurrently(line, callback_store)
        async with callback_store() as db:
            task = await db.scalar(select(OpeningTask))
            assert task.pending and task.wait_reason == (
                "REMOVAL_UNCONFIRMED" if decision == "unrequested" else "REMOVAL_OUTBOUND_CONFLICT"
            )
            assert task.upper_processed_qty == 0
    assert not await line.store.claim(1, line.targets)


async def test_missing_removal_binding_blocks_admission_until_restored(
    opening_line, callback_store, callback_client
):
    from app.models import WorkLine

    line = opening_line
    async with callback_store.begin() as db:
        workline = await db.scalar(select(WorkLine))
        original = workline.device_bindings
        workline.device_bindings = {k: v for k, v in original.items() if k != "NG_BUFFER"}
    body = line.mock.submit_task(
        operation_id=str(uuid7()), task_id=line.code, upper_qty=5, lower_qty=3
    )
    assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202
    await _scan_concurrently(line, callback_store)
    async with callback_store.begin() as db:
        task = await db.scalar(select(OpeningTask))
        assert (task.state, task.wait_reason) == ("QUEUED", "ECS_BINDING_INCOMPLETE")
        workline = await db.scalar(select(WorkLine))
        workline.device_bindings = original
    assert not await line.store.claim(1, line.targets)
    await _scan_concurrently(line, callback_store)
    await line.deliver("task.started")
    assert not await line.store.claim(1, line.targets)


@pytest.mark.parametrize("failed", [False, True])
@opening_migration
async def test_opening_alone_accounts_for_whole_carton_before_arrival(
    opening_line, callback_store, callback_client, failed
):
    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    contract = line.service.contracts[line.code]
    line.service.contracts[line.code] = contract.model_copy(update={"report_carton_opened": True})
    code = (await _issued_pick(line, callback_client))["command_code"]
    await _opening_event(callback_store, "SCAN1", code, "U001")
    await line.service.scan_pending()
    await line.deliver("carton.validate")
    await _scan_concurrently(line, callback_store)
    assert not line.mock.task_status(line.code)["outbound_cartons"]
    opened = await line.finish("OPEN_CARTON", failed=failed)
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    await _migrate_opening(callback_store, "upgrade", "head")
    line.service.contracts[line.code] = contract
    await _scan_concurrently(line, callback_store)
    if failed:
        await line.finish(
            "EXCEPTION_NOTIFY", result_data={"resolution": "CLEARED", "operator_note": "checked"}
        )
    else:
        wire = await line.deliver("carton.opened")
        assert wire["data"] == dict(
            task_id=line.code,
            product_code="548",
            carton_id="U001",
            cover_type="UPPER",
            command_code=opened["command_code"],
            outbound_qty=22,
        )
    await _scan_concurrently(line, callback_store)
    assert not await line.store.claim(1, line.targets)
    async with callback_store() as db:
        task = await db.scalar(select(OpeningTask))
        carton = await db.scalar(select(OpeningCarton))
        assert task.upper_processed_qty == (0 if failed else 5)
        assert (carton.state, carton.available_pcs) == ("RESERVED", 22 if failed else 17)
    assert bool(line.mock.task_status(line.code)["outbound_cartons"]) is not failed


async def test_legacy_removal_needs_fresh_confirmation_after_binding_restored(
    opening_line, callback_store, callback_client
):
    from app.models import WorkLine

    line = opening_line
    code = (await _issued_pick(line, callback_client))["command_code"]
    await _opening_event(callback_store, "SCAN1", code, "U001")
    await line.service.scan_pending()
    await line.deliver("carton.validate", scenario="reject")
    await _scan_concurrently(line, callback_store)
    await _deliver_ng(line, code)
    async with callback_store.begin() as db:
        workline = await db.scalar(select(WorkLine))
        original = workline.device_bindings
        workline.device_bindings = {k: v for k, v in original.items() if k != "NG_BUFFER"}

    async def confirm(stamp):
        await _station_event(
            line,
            callback_store,
            "NG",
            "REJECTED_CARTON_REMOVED",
            dict(location="STATION_INPUT01", source_command_code=code),
            stamp,
        )

    await confirm(1)
    async with callback_store.begin() as db:
        workline = await db.scalar(select(WorkLine))
        workline.device_bindings = original
    # An unregistered ACK remains a replay after rebinding. Only a fresh
    # observation of the original rejected pick can authorize another box.
    await confirm(1)
    await _scan_concurrently(line, callback_store)
    assert not await line.store.claim(1, line.targets)
    await confirm(2)
    await _scan_concurrently(line, callback_store)
    await _scan_concurrently(line, callback_store)
    assert (await line.finish("PICK_AND_PUT"))["command_code"] != code
    assert not await line.store.claim(1, line.targets)


async def test_queued_task_waits_for_complete_live_capabilities(
    opening_line, callback_store, callback_client, monkeypatch
):
    from app.integrations import ecs_status
    from app.integrations.ecs_status.client import utc_now
    from app.models import Device, DeviceRoute, WorkLine

    # A spare device on the same line must not cause a request to an unrelated ECS.
    async with callback_store.begin() as db:
        route_id = str(uuid7())
        db.add(DeviceRoute(id=route_id, device_code="SPARE", ecs_origin="http://spare.test"))
        await db.flush()
        db.add(
            Device(
                device_code="SPARE",
                display_name="SPARE",
                work_line_id=await db.scalar(select(WorkLine.id)),
                current_route_id=route_id,
            )
        )

    line = opening_line
    body = line.mock.submit_task(
        operation_id=str(uuid7()), task_id=line.code, upper_qty=5, lower_qty=3
    )
    assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202

    async def status(origin):
        assert origin == "http://ecs.test"
        if response is None:
            raise ecs_status.StatusQueryError(
                ecs_origin=origin,
                requested_device_code=None,
                completed_at=utc_now(),
                error_kind="TRANSPORT_ERROR",
            )
        return response

    monkeypatch.setattr(ecs_status, "query", status)
    for snapshot, reason in (
        (None, "DEVICE_STATUS_UNAVAILABLE"),
        (ecs_status.EcsStatusResponse(devices=()), "DEVICE_STATUS_UNAVAILABLE"),
        (_line_status(without="TRACE-BUFFER"), "DEVICE_COMMAND_UNSUPPORTED"),
        (_line_status(without="TRACE-SCAN1"), "DEVICE_EVENT_UNSUPPORTED"),
    ):
        response = snapshot
        await line.service.scan_pending()
        async with callback_store() as db:
            task = await db.scalar(select(OpeningTask))
            assert task.state == "QUEUED" and task.wait_reason == reason
        assert not await line.store.claim(1, line.targets)

    response = _line_status()
    await line.service.scan_pending()
    await line.deliver("task.started")
