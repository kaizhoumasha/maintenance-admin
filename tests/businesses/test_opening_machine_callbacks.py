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


@pytest.fixture
async def opening_line(callback_store):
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
        load_contract="OPEN_ONLY_THEN_LOAD_RESULT_AFTER_TRANSFER",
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
        if kind in {"OPEN_CARTON", "CARTON_LOAD_REQUEST"}:
            assert wire["device_code"] == "TRACE-ARM02"
            assert wire["params"]["carton_id"] == "U001"
            assert wire["params"]["max_get_layers"] == 3
        if kind == "CARTON_LOAD_REQUEST":
            assert wire["params"]["planned_qty"] == 5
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
            assert carton is None
            assert [a.kind for a in actions] == ["PICK_AND_PUT"]
            assert not await store.claim(1, targets)
            return
        pick, opening = actions
        assert pick.command_code == first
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
        await arrive(opening.command_code, 5)
        await service.scan_pending()
    second = await finish_command("OPEN_CARTON", failed=scenario == "open_failed")
    if scenario == "open_failed":
        await arrive(second, 6)
        await service.scan_pending()
        await service.scan_pending()
        async with callback_store() as session:
            assert (await session.scalar(select(OpeningCarton))).state == "RESERVED"
            assert not await session.scalar(
                select(OpeningAction).where(OpeningAction.kind == "CARTON_LOAD_REQUEST")
            )
            assert (await session.scalar(select(OpeningTask))).upper_processed_qty == 0
        return
    if scenario != "early_arrival":
        await service.scan_pending()
        assert not await store.claim(1, targets)
        await arrive(second, 6)
    await advance_twice()
    async with callback_store() as session:
        load = (
            await session.scalars(
                select(OpeningAction).where(OpeningAction.kind == "CARTON_LOAD_REQUEST")
            )
        ).one()
        assert load.request_data["source_command_code"] == second
        assert (load.request_data["planned_qty"], load.request_data["max_get_layers"]) == (5, 3)
        assert (await session.scalar(select(OpeningCarton))).available_pcs == 22
    third = await finish_command("CARTON_LOAD_REQUEST")
    await advance_twice()
    await arrive(second, 7)
    await service.scan_pending()
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == task_id))
        assert (task.upper_processed_qty, task.lower_processed_qty) == (5, 0)
        assert (await session.scalar(select(OpeningCarton))).available_pcs == 17
        trace = await list_event_commands(session, task.source_event_receipt_id, PageParams())
    upper, opened, loaded = trace.items
    assert (upper.command_code, opened.command_code, loaded.command_code) == (first, second, third)
    assert upper.trigger_result is None
    assert opened.trigger_result == upper.applied_result
    assert loaded.trigger_result == opened.applied_result
    assert loaded.applied_result is not None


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
        load_contract="OPEN_ONLY_THEN_LOAD_RESULT_AFTER_TRANSFER",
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

    # A lease alone cannot prove that the original report could have reached WMS.
    store = MessageStore(callback_store, records=history_records)
    (claim,) = await store.claim(1, targets)
    await service.scan_pending()
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask))
        assert task.pending and task.wait_reason == "SUPPLY_REPORT_UNCONFIRMED"
        assert all(entry.pending for entry in await session.scalars(select(OpeningSupplyEntry)))
    assert await store.before_send(claim, targets[claim.message.target])
    await service.scan_pending()
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask))
        assert task.pending and task.wait_reason is None
        assert not any(entry.pending for entry in await session.scalars(select(OpeningSupplyEntry)))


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


@pytest.mark.parametrize(
    "second_targets,scenario",
    [
        ((12, 10), "normal"),
        ((40, 60), "normal"),
        ((20, 35), "normal"),
        ((12, 10), "legacy_buffer"),
        ((6, 10), "work_conflict"),
        ((6, 10), "three_orders"),
        ((6, 13), "cache_conflict"),
    ],
)
async def test_consecutive_orders_consume_work_then_cache_before_new_cartons(
    opening_line, callback_store, callback_client, second_targets, scenario
):
    import asyncio

    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    advance = line.service.scan_pending
    upper_loads = []
    first, second = str(uuid7()), str(uuid7())
    # Receipt order must not override the dispatch sequence.
    for seq, task_id, (upper, lower) in [(2, second, second_targets), (1, first, (10, 6))]:
        envelope = line.mock.submit_task(
            operation_id=str(uuid7()),
            task_id=task_id,
            upper_qty=upper,
            lower_qty=lower,
            dispatch_sequence=seq,
        )
        response = await callback_client.post("/api/v1/wms/events", json=envelope)
        assert response.status_code == 202

    async def start(task_id):
        await advance()
        started = await line.deliver("task.started")
        assert started["data"]["task_id"] == task_id
        await advance()

    async def load(carton, cover, qty, *, cache=False):
        wire = await line.finish("CARTON_LOAD_REQUEST")
        params = wire["params"]
        assert (params["carton_id"], params["cover_type"], params["planned_qty"]) == (
            carton,
            cover,
            qty,
        )
        if carton == "U1":
            upper_loads.append(wire)
        if cache and cover == "LOWER":
            await _opening_event(callback_store, "BUFFER", wire["command_code"], carton, cover)
        await advance()
        if cache and cover == "UPPER":
            await advance()
            assert not await line.store.claim(1, line.targets)
            await _opening_event(callback_store, "BUFFER", wire["command_code"], carton, cover)
        await advance()

    async def supply(carton, cover, qty, *, cache=False):
        pick = await line.finish("PICK_AND_PUT")
        assert pick["params"]["source"]["cover_type"] == cover
        await _opening_event(callback_store, "SCAN1", pick["command_code"], carton)
        await advance()
        validation = await line.deliver("carton.validate")
        assert validation["data"]["barcode"] == carton
        await advance()
        opened = await line.finish("OPEN_CARTON")
        await _opening_event(callback_store, "WORK", opened["command_code"], carton, cover)
        await advance()
        await load(carton, cover, qty, cache=cache)

    async def complete(task_id, targets):
        report = await line.deliver("task.supply_report")
        assert tuple(report["data"][side]["drawn_pcs"] for side in ("upper", "lower")) == targets
        if task_id == second:
            await advance()
        assert not await line.store.claim(1, line.targets)
        notice = line.mock.complete_task(
            operation_id=str(uuid7()),
            task_id=task_id,
            supply_report_operation_id=report["operation_id"],
        )
        assert (await callback_client.post("/api/v1/wms/events", json=notice)).status_code == 202
        await advance()
        await advance()
        close = await line.finish("TASK_COMPLETED")
        assert close["params"]["task_id"] == task_id
        await advance()
        async with callback_store() as session:
            entries = (
                await session.scalars(
                    select(OpeningSupplyEntry).where(OpeningSupplyEntry.task_id == task_id)
                )
            ).all()
            assert len(entries) == 2 and not any(e.pending for e in entries)

    await start(first)
    await supply("U1", "UPPER", 10, cache=True)
    await supply("L1", "LOWER", 6)
    await complete(first, (10, 6))
    async with callback_store() as session:
        boxes = {
            c.carton_id: (c.location, c.available_pcs)
            for c in await session.scalars(select(OpeningCarton))
        }
        assert boxes == {"U1": ("OP-BUFFER01", 12), "L1": ("OP-WORK01", 10)}

    if scenario == "legacy_buffer":
        # Both events predate the upgrade. The old settlement overwrote state
        # but left the buffer location and the original load command intact.
        await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
        async with callback_store.begin() as session:
            box = await session.scalar(select(OpeningCarton).where(OpeningCarton.carton_id == "U1"))
            box.state = "AT_WORK"
        await _migrate_opening(callback_store, "upgrade", "head")
        await _scan_concurrently(line, callback_store)
        async with callback_store() as session:
            box = await session.scalar(select(OpeningCarton).where(OpeningCarton.carton_id == "U1"))
            assert (box.state, box.available_pcs) == ("CACHED", 12)
    await start(second)
    await load("L1", "LOWER", 10)
    move = await line.finish("MOVE_BACKWARD")
    assert move["params"] == {
        "source": {"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
    }
    if second_targets != (20, 35):
        await advance()
        await _opening_event(callback_store, "WORK", "stale", "U1", "UPPER")
        await advance()
        assert not await line.store.claim(1, line.targets)
    await _opening_event(callback_store, "WORK", move["command_code"], "U1", "UPPER")
    if callback_store.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(advance(), advance())
    else:
        await advance()
    if second_targets[0] == 6:
        cached = scenario == "cache_conflict"
        await load("U1", "UPPER", 6, cache=cached)
        if cached:
            await supply("L2", "LOWER", 3)
        await complete(second, second_targets)
        await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
        await _migrate_opening(callback_store, "upgrade", "head")
        if scenario.endswith("_conflict"):
            async with callback_store.begin() as session:
                await _conflict(session, line, upper_loads[0])
        third = str(uuid7())
        envelope = line.mock.submit_task(
            operation_id=str(uuid7()),
            task_id=third,
            upper_qty=6,
            lower_qty=13 if cached else 3,
            dispatch_sequence=3,
        )
        assert (await callback_client.post("/api/v1/wms/events", json=envelope)).status_code == 202
        await _scan_concurrently(line, callback_store)
        if scenario.endswith("_conflict"):
            async with callback_store() as session:
                task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == third))
                reason = "LEGACY_CACHE_UNCONFIRMED" if cached else "LEGACY_SUPPLY_UNCONFIRMED"
                assert (task.state, task.wait_reason) == ("QUEUED", reason)
            assert not await line.store.claim(1, line.targets)
            return
        await line.deliver("task.started")
        await _scan_concurrently(line, callback_store)
        await load("U1", "UPPER", 6)
        await supply("L2", "LOWER", 3)
        await complete(third, (6, 3))
        assert not await line.store.claim(1, line.targets)
        return
    await load("U1", "UPPER", 12)
    if second_targets == (40, 60):
        await supply("L2", "LOWER", 16)
        await supply("L3", "LOWER", 16)
        await supply("U2", "UPPER", 22)
        await supply("L4", "LOWER", 16)
        await supply("U3", "UPPER", 6, cache=True)
        await supply("L5", "LOWER", 2)
    elif second_targets == (20, 35):
        await supply("L2", "LOWER", 16)
        await supply("L3", "LOWER", 9, cache=True)
        await supply("U2", "UPPER", 8)
    await complete(second, second_targets)
    async with callback_store() as session:
        tasks = (await session.scalars(select(OpeningTask))).all()
        assert len(tasks) == 2 and all(t.state == "COMPLETED" and not t.pending for t in tasks)
        boxes = {c.carton_id: c for c in await session.scalars(select(OpeningCarton))}
        for code in ("U1", "L1"):
            assert (boxes[code].task_id, boxes[code].state, boxes[code].available_pcs) == (
                first,
                "CONSUMED",
                0,
            )
        assert len(boxes) == {(12, 10): 2, (40, 60): 8, (20, 35): 5}[second_targets]
        if second_targets == (20, 35):
            assert (boxes["L3"].state, boxes["L3"].available_pcs) == ("CACHED", 7)
            assert (boxes["U2"].state, boxes["U2"].available_pcs) == ("AT_WORK", 14)
        if second_targets == (40, 60):
            assert (boxes["U3"].state, boxes["U3"].available_pcs) == ("CACHED", 16)
            assert (boxes["L5"].state, boxes["L5"].available_pcs) == ("AT_WORK", 14)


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


@pytest.mark.parametrize("failure", [False, True])
async def test_opening_http_delivery_waits_and_recovers_without_reissuing(
    opening_http, callback_db, failure
):
    from app.businesses.opening_machine.models import OpeningCarton
    from app.reliable.delivery import send_one

    line = opening_http
    advance = line.service.scan_pending
    peer = line.peer
    operator = line.operator
    task_id = "A" * 128
    task_path = TASKS + "/" + task_id
    response = await operator.post(TASKS, json=dict(task_id=task_id, upper_qty=5, lower_qty=3))
    assert response.status_code == 202, response.text

    async def send(operation):
        (claim,) = await line.store.claim(2, line.targets)
        wire = json.loads(claim.message.request_raw)
        assert wire.get("task_type", wire.get("operation")) == operation
        await send_one(
            claim,
            store=line.store,
            targets=line.targets,
            adapters=line.adapters,
            clients=line.clients,
            clock=line.store.clock,
            provider=line.provider,
            uniform=lambda lo, hi: lo,
        )
        return wire

    async def result(command, *, failed=False, data=None):
        body = {"result": "SUCCESS"}
        if failed:
            body = {"result": "FAILED", "error_detail": {"code": "BUFFER_BUSY", "msg": "occupied"}}
        if data is not None:
            body["data"] = data
        return await peer.post(f"/mock/commands/{command['command_code']}/result", json=body)

    async def event(command, device, **data):
        code = command["command_code"]
        response = await peer.post(
            f"/mock/commands/{code}/event",
            json={"device_code": device, "data": dict(**data, source_command_code=code)},
        )
        assert response.status_code == 200, response.text

    async def waiting():
        await advance()
        assert not await line.store.claim(1, line.targets)

    await advance()
    await send("opening_machine.task.started@v1")
    await advance()
    assert (await peer.put("/mock/available?value=false")).status_code == 200
    original = await send("PICK_AND_PUT")
    assert (await peer.get("/mock/commands")).json() == []
    await advance()
    assert (await peer.put("/mock/available?value=true")).status_code == 200
    for cover, qty in (("UPPER", 5), ("LOWER", 3)):
        barcode = "BOX-" + cover
        pick = await send("PICK_AND_PUT")
        if cover == "UPPER":
            assert pick == original
        assert pick["params"]["source"]["cover_type"] == cover
        assert (await peer.get("/mock/commands")).json()[-1] == pick
        await waiting()
        assert (await result(pick)).status_code == 200
        await waiting()
        await event(pick, "MOCK-SCAN1", location="OP-STATION_SCAN1", barcode=barcode)
        await advance()
        if cover == "UPPER":
            mode = "/api/v1/dev/mock-wms/mode"
            assert (await operator.put(mode, json={"mode": "unavailable"})).status_code == 200
            validation = await send("opening_machine.carton.validate@v1")
            await advance()
            assert (await operator.put(mode, json={"mode": "accept"})).status_code == 200
            assert await send("opening_machine.carton.validate@v1") == validation
        else:
            await send("opening_machine.carton.validate@v1")
        await advance()
        opened = await send("OPEN_CARTON")
        assert opened["params"] == {
            "task_id": task_id,
            "carton_id": barcode,
            "product_code": "548",
            "cover_type": cover,
            "max_get_layers": (qty + 1) // 2,
            "source_command_code": pick["command_code"],
        }
        assert (await result(opened)).status_code == 200
        await waiting()
        identity = dict(barcode=barcode, carton_id=barcode, cover_type=cover)
        if callback_db.kw["bind"].dialect.name == "postgresql":
            import asyncio

            await asyncio.gather(
                event(opened, "MOCK-WORK", location="OP-WORK01", **identity),
                event(opened, "MOCK-WORK", location="OP-WORK01", **identity),
            )
        else:
            await event(opened, "MOCK-WORK", location="OP-WORK01", **identity)
        await advance()
        load = await send("CARTON_LOAD_REQUEST")
        assert load["params"] == {
            "task_id": task_id,
            "carton_id": barcode,
            "product_code": "548",
            "cover_type": cover,
            "planned_qty": qty,
            "max_get_layers": (qty + 1) // 2,
            "source_command_code": opened["command_code"],
        }
        assert load["params"]["planned_qty"] == qty
        await waiting()
        if failure:
            assert (await result(load, failed=True)).status_code == 200
            await advance()
            alarm = await send("EXCEPTION_NOTIFY")
            assert alarm["params"]["source_command_code"] == load["command_code"]
            cleared = await peer.post(
                f"/mock/commands/{alarm['command_code']}/result",
                json={
                    "result": "SUCCESS",
                    "clearance": {"resolution": "CLEARED", "operator_note": "checked"},
                },
            )
            assert cleared.status_code == 200, cleared.text
            await waiting()
            assert (await result(load)).status_code == 409
            await waiting()
            async with callback_db() as session:
                task = await session.scalar(select(OpeningTask))
                assert task.pending and task.upper_processed_qty == 0
                assert (await session.scalar(select(OpeningCarton))).available_pcs == 22
            assert (await operator.post(task_path + "/complete")).status_code == 409
            return
        assert (await result(load, data={"actual_qty": qty})).status_code == 200
        assert (await result(load, data={"actual_qty": qty})).status_code == 200
        await advance()
        if cover == "UPPER":
            await waiting()
            await event(load, "MOCK-BUFFER", location="OP-BUFFER01", buffer_no=1, **identity)
        await advance()

    async def complete(task_path, expected_task_id):
        import asyncio

        report = await send("opening_machine.task.supply_report@v1")
        await advance()
        status = (await operator.get(task_path)).json()
        assert status["supply_report_operation_id"] == report["operation_id"]
        assert (await operator.post(task_path + "/complete")).status_code == 202
        assert (await operator.post(task_path + "/complete")).status_code == 200
        await advance()
        close = await send("TASK_COMPLETED")
        await waiting()
        assert close["params"]["task_id"] == expected_task_id
        assert close["params"]["product_code"] == "548"
        assert isinstance(close["params"].get("notice_operation_id"), str)
        if callback_db.kw["bind"].dialect.name == "postgresql":
            close_results = await asyncio.gather(result(close), result(close))
            assert [response.status_code for response in close_results] == [200, 200]
            assert sorted(await asyncio.gather(advance(), advance())) == [0, 1]
        else:
            assert (await result(close)).status_code == 200
            await advance()

    await complete(task_path, task_id)
    async with callback_db() as session:
        task = await session.scalar(select(OpeningTask))
        assert (task.state, task.pending, task.upper_processed_qty, task.lower_processed_qty) == (
            "COMPLETED",
            False,
            5,
            3,
        )
        boxes = {
            box.cover_type: (box.state, box.available_pcs)
            for box in await session.scalars(select(OpeningCarton))
        }
        assert boxes == {"UPPER": ("CACHED", 17), "LOWER": ("AT_WORK", 13)}

    second = "HTTP-002"
    response = await operator.post(
        TASKS, json=dict(task_id=second, upper_qty=17, lower_qty=5, dispatch_sequence=2)
    )
    assert response.status_code == 202
    await waiting()
    await waiting()
    second_path = TASKS + "/" + second
    assert (await operator.get(second_path)).json()["wes_wait_reason"] == "BOTH_POSITIONS_OCCUPIED"
    async with callback_db() as session:
        queued = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == second))
        assert queued.state == "QUEUED" and queued.pending and queued.started_operation_id is None
        assert queued.upper_processed_qty == queued.lower_processed_qty == 0
        assert {
            c.cover_type: c.available_pcs for c in await session.scalars(select(OpeningCarton))
        } == {"UPPER": 17, "LOWER": 13}
    changed = await operator.put(
        second_path + "/quantities", json=dict(task_version=2, upper_qty=17, lower_qty=13)
    )
    assert changed.status_code == 202
    await advance()
    assert (await operator.get(second_path)).json()["wes_wait_reason"] is None
    await send("opening_machine.task.started@v1")
    await advance()
    work = await send("CARTON_LOAD_REQUEST")
    assert (work["params"]["carton_id"], work["params"]["planned_qty"]) == ("BOX-LOWER", 13)
    assert (await result(work)).status_code == 200
    await advance()
    await advance()
    move = await send("MOVE_BACKWARD")
    assert move["params"] == {
        "source": {"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}
    }
    assert (await result(move)).status_code == 200
    await waiting()
    await event(
        move,
        "MOCK-WORK",
        location="OP-WORK01",
        carton_id="BOX-UPPER",
        barcode="BOX-UPPER",
        cover_type="UPPER",
    )
    await advance()
    cache = await send("CARTON_LOAD_REQUEST")
    assert (cache["params"]["carton_id"], cache["params"]["planned_qty"]) == ("BOX-UPPER", 17)
    assert (await result(cache)).status_code == 200
    await advance()
    await advance()
    await complete(TASKS + "/" + second, second)
    async with callback_db() as session:
        tasks = (await session.scalars(select(OpeningTask))).all()
        assert len(tasks) == 2 and all(not t.pending and t.state == "COMPLETED" for t in tasks)
        boxes = (await session.scalars(select(OpeningCarton))).all()
        assert len(boxes) == 2 and all(
            c.state == "CONSUMED" and c.available_pcs == 0 for c in boxes
        )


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
async def test_tail_load_respects_device_limit(
    opening_line, callback_store, callback_client, qty, started, cached
):
    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    async with callback_store.begin() as session:
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id="old",
                workline_code=line.code,
                product_code="548",
                task_version=1,
                requested_sets=6,
                dispatch_sequence=1,
                state="COMPLETED",
                pending=False,
            )
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id="old",
                carton_id="L",
                barcode="L",
                product_code="548",
                cover_type="LOWER",
                available_pcs=2014,
                location="OP-BUFFER01" if cached else "OP-WORK01",
                state="CACHED" if cached else "AT_WORK",
                source_command_code=str(uuid7()),
            )
        )
    body = line.mock.submit_task(
        operation_id=str(uuid7()), task_id="new", upper_qty=12, lower_qty=qty, dispatch_sequence=2
    )
    assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202
    if started:
        async with callback_store.begin() as session:
            task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == "new"))
            task.state = "STARTED"
            task.started_operation_id = str(uuid7())
            task.execution_target_sets = qty
    await line.service.scan_pending()
    if qty == 2000:
        await line.deliver("task.started")
        await line.service.scan_pending()
        load = await line.finish("CARTON_LOAD_REQUEST")
        assert load["params"]["planned_qty"] == 2000
        return
    await line.service.scan_pending()
    assert not await line.store.claim(1, line.targets)
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == "new"))
        assert task.state == ("STARTED" if started else "QUEUED")
        assert task.pending and task.wait_reason == "LOAD_QUANTITY_EXCEEDED"
        assert (await session.scalar(select(OpeningCarton))).available_pcs == 2014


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
    from app.businesses.opening_machine.ecs_command import CartonLoadRequest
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
            request = CartonLoadRequest(
                task_id="old",
                carton_id="LOWER",
                product_code="548",
                cover_type="LOWER",
                planned_qty=2,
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
                command=request.as_open_carton() if cache_evidence == "open_only" else request,
            )
            session.add(
                OpeningAction(
                    id=str(uuid7()),
                    task_id="old",
                    carton_id="LOWER",
                    kind="CARTON_LOAD_REQUEST",
                    sequence_no=1,
                    state="APPLIED",
                    action_ref=ref,
                    command_code=command.command_code,
                    device_code="TRACE-ARM02",
                    request_data=request.model_dump(),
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
                        command.command_code
                        if cover == "LOWER"
                        and cache_evidence in {"valid", "conflict", "quantity", "open_only"}
                        else str(uuid7())
                    ),
                )
            )
    if upper <= 10 and cache_evidence != "missing":
        wire = await line.finish(
            "OPEN_CARTON" if cache_evidence == "open_only" else "CARTON_LOAD_REQUEST",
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


@pytest.mark.parametrize(
    "kind", ["PICK_AND_PUT", "OPEN_CARTON", "CARTON_LOAD_REQUEST", "MOVE_BACKWARD"]
)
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
    else:
        await _start_with_tail_boxes(line, callback_store, callback_client)
        wire = await line.finish("CARTON_LOAD_REQUEST")
        if kind == "MOVE_BACKWARD":
            await advance()
            await advance()
            wire = await line.finish(kind)
            await _opening_event(callback_store, "WORK", wire["command_code"], "LOWER", "LOWER")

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
        if kind == "CARTON_LOAD_REQUEST":
            box = await session.scalar(
                select(OpeningCarton).where(OpeningCarton.carton_id == "UPPER")
            )
            assert (box.available_pcs, box.state) == (10, "AT_WORK")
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


@pytest.mark.parametrize(
    "scenario", ["arrival_first", "worker_first", "settled", "conflict", "quantity", "fallback"]
)
async def test_upgrade_resumes_original_return_and_unreported_supply(
    opening_line, callback_store, callback_client, scenario
):
    line = opening_line
    advance = line.service.scan_pending

    await _start_with_tail_boxes(line, callback_store, callback_client)
    await line.finish("CARTON_LOAD_REQUEST")
    await _scan_concurrently(line, callback_store)
    move = await line.finish("MOVE_BACKWARD")
    await advance()

    async def arrive():
        await _opening_event(callback_store, "WORK", move["command_code"], "LOWER", "LOWER")

    settled = scenario in {"settled", "conflict", "quantity", "fallback"}
    if settled:
        await arrive()
        await advance()
        load = await line.finish(
            "CARTON_LOAD_REQUEST", result_data={"actual_qty": 5 if scenario == "quantity" else 6}
        )
        if scenario != "quantity":
            await advance()
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    async with callback_store.begin() as session:
        # The old worker cleared pending either before arrival or on the final load.
        if settled:
            await session.execute(
                text("UPDATE opening_machine_task SET pending=false WHERE task_id='first'")
            )
            if scenario == "conflict":
                await _conflict(session, line, load)
            elif scenario in {"quantity", "fallback"}:
                action = await session.scalar(
                    select(OpeningAction).where(OpeningAction.command_code == load["command_code"])
                )
                if scenario == "quantity":
                    # A legacy worker booked the full plan despite the short result.
                    action.state = "APPLIED"
                    action.pending = False
                    await session.execute(
                        text(
                            "UPDATE opening_machine_task SET lower_processed_qty=6 "
                            "WHERE task_id='first'"
                        )
                    )
                else:
                    action.request_data = {**action.request_data, "ecs_command_type": "OpenCarton"}
        else:
            move_action = await session.scalar(
                select(OpeningAction).where(OpeningAction.command_code == move["command_code"])
            )
            move_action.pending = False
    await _migrate_opening(callback_store, "upgrade", "head")
    if not settled:
        if scenario == "worker_first":
            await _scan_concurrently(line, callback_store)
            assert not await line.store.claim(1, line.targets)
        await arrive()
        await arrive()
        await _scan_concurrently(line, callback_store)
        load = await line.finish("CARTON_LOAD_REQUEST")
        assert load["params"]["source_command_code"] == move["command_code"]
        assert load["params"]["planned_qty"] == 6
    await _scan_concurrently(line, callback_store)
    async with callback_store() as session:
        tasks = {t.task_id: t for t in await session.scalars(select(OpeningTask))}
        assert tasks["next"].state == "QUEUED"
        entries = (await session.scalars(select(OpeningSupplyEntry))).all()
        assert (
            await session.scalar(
                select(func.count())
                .select_from(OpeningAction)
                .where(OpeningAction.kind == "MOVE_BACKWARD")
            )
            == 1
        )
        if scenario in {"conflict", "quantity", "fallback"}:
            assert tasks["first"].wait_reason == "LEGACY_SUPPLY_UNCONFIRMED"
            assert not entries and not await line.store.claim(1, line.targets)
            return
        assert sorted((e.cover_type, e.drawn_pcs) for e in entries) == [("LOWER", 6), ("UPPER", 10)]
    report = await line.deliver("task.supply_report")
    notice = line.mock.complete_task(
        operation_id=str(uuid7()),
        task_id="first",
        supply_report_operation_id=report["operation_id"],
    )
    assert (await callback_client.post("/api/v1/wms/events", json=notice)).status_code == 202
    await _scan_concurrently(line, callback_store)
    await line.finish("TASK_COMPLETED")
    await _scan_concurrently(line, callback_store)
    # Concurrent scans may both have selected candidates before release committed.
    await advance()
    started = await line.deliver("task.started")
    assert started["data"]["task_id"] == "next"


async def test_committed_load_is_not_deducted_again_after_late_conflict(
    opening_line, callback_store, callback_client, monkeypatch
):
    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    await _start_with_tail_boxes(line, callback_store, callback_client)
    wire = await line.finish("CARTON_LOAD_REQUEST")
    if callback_store.kw["bind"].dialect.name == "postgresql":
        await _conflict_during_consumption(line, callback_store, monkeypatch, _failure(wire))
    else:
        await line.service.scan_pending()
    async with callback_store.begin() as session:
        await _conflict(session, line, wire)
    await line.service.scan_pending()
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
        box = await session.scalar(select(OpeningCarton).where(OpeningCarton.carton_id == "UPPER"))
        assert (task.upper_processed_qty, box.available_pcs, box.state) == (10, 0, "CONSUMED")


@pytest.mark.parametrize("first_state", ["STARTING", "STARTED", "COMPLETED"])
async def test_upgrade_blocks_competing_orders_outside_scan_page(
    opening_line, callback_store, callback_client, first_state
):
    import asyncio

    line = opening_line
    advance = line.service.scan_pending
    await _start_with_tail_boxes(line, callback_store, callback_client, upper=12, start_only=True)
    # Generate two genuine WMS start receipts as the old scheduler could do.
    async with callback_store.begin() as db:
        first = await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
        first.state, first.pending = "COMPLETED", False
    await advance()
    await line.deliver("task.started")
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    async with callback_store.begin() as db:
        await db.execute(
            text(
                "UPDATE opening_machine_task SET state=:state, pending=true, "
                "completed_operation_id=:notice "
                "WHERE task_id='first'"
            ),
            dict(state=first_state, notice=str(uuid7()) if first_state == "COMPLETED" else None),
        )
    await _migrate_opening(callback_store, "upgrade", "head")
    await advance(limit=1)
    if callback_store.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(advance(), advance())
    else:
        await advance()
    async with callback_store() as db:
        tasks = {t.task_id: t for t in await db.scalars(select(OpeningTask))}
        assert tasks["next"].wait_reason == "MULTIPLE_ACTIVE_TASKS"
        if first_state != "COMPLETED":
            assert tasks["first"].wait_reason == "MULTIPLE_ACTIVE_TASKS"
        assert not await db.scalar(
            select(OpeningAction).where(OpeningAction.kind != "TASK_COMPLETED")
        )
    if first_state == "COMPLETED":
        await line.finish("TASK_COMPLETED")
        await advance()
        await advance()
        load = await line.finish("CARTON_LOAD_REQUEST")
        assert load["params"]["planned_qty"] == 10
        assert load["params"]["task_id"] == "next"
    assert not await line.store.claim(1, line.targets)


@pytest.mark.parametrize(
    "scenario",
    [
        "settled",
        "early",
        "wrong_source",
        "conflict",
        "later_move",
        "tied_move",
        "contested",
        "fallback",
        "unproven",
        "projected_conflict",
        "projected_move",
        "projected_success",
    ],
)
async def test_upgrade_settles_buffered_tail_once(
    opening_line, callback_store, callback_client, scenario
):
    import asyncio

    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    advance = line.service.scan_pending
    await _start_with_tail_boxes(line, callback_store, callback_client, upper=22, start_only=True)
    if scenario == "fallback":
        async with callback_store.begin() as db:
            (await db.scalar(select(OpeningCarton))).source_command_code = None
    await advance()
    load = await line.finish("CARTON_LOAD_REQUEST")
    code = load["command_code"]
    settled = scenario not in {"early", "wrong_source", "contested"}
    if settled:
        await advance()
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    async with callback_store.begin() as db:
        box = await db.scalar(select(OpeningCarton))
        if scenario.startswith("projected_"):
            box.location = "OP-BUFFER01"
        elif scenario in {"fallback", "unproven"}:
            box.source_command_code = None
        elif settled:
            box.source_command_code = load["params"]["source_command_code"]
        else:
            box.location, box.state = "OP-BUFFER01", "CACHED"
            box.source_command_code = str(uuid7()) if scenario == "wrong_source" else code
        if scenario in {"conflict", "projected_conflict"}:
            await _conflict(db, line, load)
        if scenario == "contested":
            await db.execute(
                text("UPDATE opening_machine_task SET state='STARTED' WHERE task_id='next'")
            )
        if scenario in {"later_move", "tied_move", "projected_move"}:
            move_id = str(uuid7())
            if scenario == "tied_move":
                load_id = await db.scalar(
                    select(OpeningAction.id).where(OpeningAction.command_code == code)
                )
                move_id = load_id[:13] + "-7000-8000-000000000000"
            db.add(
                OpeningAction(
                    id=move_id,
                    task_id="old",
                    carton_id="UPPER",
                    kind="MOVE_BACKWARD",
                    sequence_no=0,
                    state="APPLIED",
                    action_ref=str(uuid7()),
                    command_code=str(uuid7()),
                    device_code="TRACE-BUFFER",
                    request_data={},
                    pending=False,
                )
            )
    await _migrate_opening(callback_store, "upgrade", "head")

    async def arrive(timestamp):
        await _opening_event(callback_store, "BUFFER", code, "UPPER", "UPPER", timestamp=timestamp)

    if scenario == "projected_conflict":
        await _scan_concurrently(line, callback_store)
        async with callback_store() as db:
            task = await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
            assert task.wait_reason == "LEGACY_CACHE_UNCONFIRMED"
    if settled:
        await arrive(1)
    if callback_store.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(advance(), advance(), arrive(2))
    else:
        await advance()
        await arrive(2)
    await advance()
    async with callback_store() as db:
        task = await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
        box = await db.scalar(select(OpeningCarton))
        loads = (
            await db.scalars(
                select(OpeningAction).where(OpeningAction.kind == "CARTON_LOAD_REQUEST")
            )
        ).all()
        assert len(loads) == 1 and loads[0].command_code == code
        if scenario in {
            "wrong_source",
            "conflict",
            "later_move",
            "tied_move",
            "unproven",
            "projected_conflict",
            "projected_move",
        }:
            assert task.wait_reason == (
                "ACTION_RESULT_CONFLICT" if scenario == "conflict" else "LEGACY_CACHE_UNCONFIRMED"
            )
            assert (task.upper_processed_qty, box.available_pcs) == (
                (10, 12) if settled else (0, 22)
            )
            if scenario.startswith("projected_"):
                assert task.pending and box.location == "OP-BUFFER01"
                assert box.source_command_code == code
                assert not await db.scalar(
                    select(OpeningAction.id).where(OpeningAction.kind == "PICK_AND_PUT")
                )
            assert box.state == ("AT_WORK" if settled else "CACHED")
            assert not await line.store.claim(1, line.targets)
            return
        assert not loads[0].pending and task.upper_processed_qty == 10
        assert (box.location, box.state, box.available_pcs, box.source_command_code) == (
            "OP-BUFFER01",
            "CACHED",
            12,
            code,
        )
        if scenario == "contested":
            assert task.wait_reason == "MULTIPLE_ACTIVE_TASKS"
            assert not await line.store.claim(1, line.targets)
            return
    pick = await line.finish("PICK_AND_PUT")
    assert pick["params"]["source"]["cover_type"] == "LOWER"


@pytest.mark.parametrize("state", ["STARTING", "STARTED"])
async def test_upgrade_holds_started_order_until_tail_can_be_parked(
    opening_line, callback_store, callback_client, state
):
    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    await _start_with_tail_boxes(line, callback_store, callback_client, start_only=True)
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    async with callback_store.begin() as db:
        await db.execute(
            text("UPDATE opening_machine_task SET state=:state WHERE task_id='first'"),
            dict(state=state),
        )
        upper = await db.scalar(select(OpeningCarton).where(OpeningCarton.cover_type == "UPPER"))
        upper.available_pcs = 22
    await _migrate_opening(callback_store, "upgrade", "head")
    await _scan_concurrently(line, callback_store)
    async with callback_store.begin() as db:
        task = await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
        assert (task.state, task.wait_reason, task.upper_processed_qty) == (
            "STARTED",
            "BOTH_POSITIONS_OCCUPIED",
            0,
        )
        assert not await db.scalar(select(OpeningAction).where(OpeningAction.task_id == "first"))
        assert not await line.store.claim(1, line.targets)
        # After physical reconciliation the work carton can be emptied.
        upper = await db.scalar(select(OpeningCarton).where(OpeningCarton.cover_type == "UPPER"))
        upper.available_pcs = 10
    await _scan_concurrently(line, callback_store)
    load = await line.finish("CARTON_LOAD_REQUEST")
    assert load["params"]["planned_qty"] == 10
    assert not await line.store.claim(1, line.targets)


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


@pytest.mark.parametrize("evidence", ["missing", "unrelated", "conflict", "quantity", "open_only"])
async def test_upgrade_blocks_unverified_cached_carton(
    opening_line, callback_store, callback_client, evidence
):
    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    await _start_with_tail_boxes(line, callback_store, callback_client, cache_evidence=evidence)
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    await _migrate_opening(callback_store, "upgrade", "head")
    await _scan_concurrently(line, callback_store)
    async with callback_store() as db:
        first = await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
        assert (first.state, first.wait_reason) == ("QUEUED", "LEGACY_CACHE_UNCONFIRMED")
        box = await db.scalar(select(OpeningCarton).where(OpeningCarton.carton_id == "LOWER"))
        assert (box.state, box.available_pcs) == ("CACHED", 6)
        assert not await db.scalar(select(OpeningAction.id).where(OpeningAction.task_id == "first"))
    assert not await line.store.claim(1, line.targets)


async def test_conflict_after_final_load_prevents_supply_report(
    opening_line, callback_store, callback_client
):
    line = opening_line
    await _start_with_tail_boxes(line, callback_store, callback_client)
    await line.finish("CARTON_LOAD_REQUEST")
    await line.service.scan_pending()
    await line.service.scan_pending()
    move = await line.finish("MOVE_BACKWARD")
    await _opening_event(callback_store, "WORK", move["command_code"], "LOWER", "LOWER")
    await line.service.scan_pending()
    load = await line.finish("CARTON_LOAD_REQUEST")
    await line.service.scan_pending()
    async with callback_store.begin() as db:
        await _conflict(db, line, load)
    await _scan_concurrently(line, callback_store)
    async with callback_store() as db:
        task = await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
        assert (task.upper_processed_qty, task.lower_processed_qty) == (10, 6)
        assert task.pending and task.wait_reason == "ACTION_RESULT_CONFLICT"
        assert not task.supply_report_operation_id and not task.supply_report_message_id
        assert not await db.scalar(select(OpeningSupplyEntry.id))
    assert not await line.store.claim(1, line.targets)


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


async def test_line_requires_confirmed_contract_and_signed_devices(
    opening_line, callback_store, callback_client
):
    line = opening_line
    contract = line.service.contracts.pop(line.code)
    body = line.mock.submit_task(
        operation_id=str(uuid7()), task_id=line.code, upper_qty=5, lower_qty=3
    )
    assert (await callback_client.post("/api/v1/wms/events", json=body)).status_code == 202
    for reason in ("ECS_CONTRACT_UNCONFIRMED", "ECS_AUTH_UNCONFIGURED"):
        await _scan_concurrently(line, callback_store)
        async with callback_store() as db:
            task = await db.scalar(select(OpeningTask))
            assert (task.state, task.wait_reason) == ("QUEUED", reason)
        assert not await line.store.claim(1, line.targets)
        line.service.contracts[line.code] = contract
        line.service.signed_devices = frozenset({"TRACE-ARM01"})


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
    load = await line.finish("CARTON_LOAD_REQUEST", result_data={"actual_qty": 4})
    assert load["params"]["planned_qty"] == 5
    await _scan_concurrently(line, callback_store)
    async with callback_store() as db:
        carton = await db.scalar(select(OpeningCarton))
        task = await db.scalar(select(OpeningTask))
        assert (carton.carton_id, carton.barcode, carton.available_pcs) == ("CANONICAL", raw, 22)
        assert task.upper_processed_qty == 0 and task.wait_reason == "LOAD_QUANTITY_DISCREPANCY"
    assert not await line.store.claim(1, line.targets)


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


async def test_unsigned_opening_station_and_original_result_denied(
    opening_line, callback_store, callback_client, monkeypatch
):
    from app.businesses.runtime import BusinessRuntime
    from app.core.config import get_settings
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
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "production")
    monkeypatch.setattr(get_settings(), "ECS_CALLBACK_SIGNERS", {})
    event = dict(
        device_code="TRACE-C",
        event_type="PALLETS_FULL",
        timestamp=1,
        data=dict(location="STATION_C"),
    )
    assert (await callback_client.post("/api/v1/callback/event", json=event)).status_code == 403
    assert not await line.store.claim(1, line.targets)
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
    assert (await callback_client.post("/api/v1/callback/result", json=body)).status_code == 403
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


@pytest.mark.parametrize("source", ["input", "missing"])
@pytest.mark.parametrize("evidence", ["open_only", "quantity", "conflict", "tie", "valid"])
async def test_upgrade_checks_prior_load_before_reusing_work_tail(
    opening_line, callback_store, callback_client, source, evidence
):
    from app.businesses.opening_machine.models import OpeningCarton

    line = opening_line
    await _start_with_tail_boxes(
        line,
        callback_store,
        callback_client,
        cache_evidence="unrelated" if evidence == "valid" else evidence,
    )
    await _migrate_opening(callback_store, "downgrade", "om_task_completed_20261224")
    async with callback_store.begin() as db:
        upper = await db.scalar(select(OpeningCarton).where(OpeningCarton.carton_id == "UPPER"))
        upper.state, upper.available_pcs = "CONSUMED", 0
        lower = await db.scalar(select(OpeningCarton).where(OpeningCarton.carton_id == "LOWER"))
        load = await db.scalar(select(OpeningAction))
        lower.location, lower.state = "OP-WORK01", "AT_WORK"
        lower.source_command_code = (
            load.request_data["source_command_code"] if source == "input" else None
        )
        if evidence == "tie":
            # The suffix cannot order two settlements in the same millisecond.
            db.add(
                OpeningAction(
                    id=load.id[:13] + str(uuid7())[13:],
                    task_id=load.task_id,
                    carton_id=load.carton_id,
                    kind=load.kind,
                    sequence_no=2,
                    state="APPLIED",
                    action_ref=str(uuid7()),
                    command_code=str(uuid7()),
                    device_code=load.device_code,
                    request_data=load.request_data,
                    pending=False,
                )
            )
    await _migrate_opening(callback_store, "upgrade", "head")
    await _scan_concurrently(line, callback_store)
    if evidence == "valid":
        await line.deliver("task.started")
        await _scan_concurrently(line, callback_store)
        wire = await line.finish("CARTON_LOAD_REQUEST")
        assert (wire["params"]["carton_id"], wire["params"]["planned_qty"]) == ("LOWER", 6)
    else:
        async with callback_store() as db:
            first = await db.scalar(select(OpeningTask).where(OpeningTask.task_id == "first"))
            assert (first.state, first.wait_reason) == ("QUEUED", "LEGACY_SUPPLY_UNCONFIRMED")
            assert (
                await db.scalar(
                    select(OpeningCarton.available_pcs).where(OpeningCarton.carton_id == "LOWER")
                )
                == 6
            )
    assert not await line.store.claim(1, line.targets)


@pytest.mark.parametrize("decision", ["unrequested", "reject", "allow", "opened"])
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


@pytest.mark.parametrize("recovery", ["conflict", "success", "legacy_conflict"])
async def test_load_registration_retry_rechecks_opening_and_preserves_outbound(
    opening_line, callback_store, callback_client, monkeypatch, recovery
):
    from app.businesses.opening_machine.models import OpeningCarton
    from app.integrations.ecs_command import UnsupportedEcsCommand

    line = opening_line
    code = (await _issued_pick(line, callback_client))["command_code"]
    await _opening_event(callback_store, "SCAN1", code, "U001")
    await line.service.scan_pending()
    await line.deliver("carton.validate")
    await line.service.scan_pending()
    opened = await line.finish("OPEN_CARTON")
    await _opening_event(callback_store, "WORK", opened["command_code"], "U001", "UPPER")

    async def unavailable(*args, **kwargs):
        raise UnsupportedEcsCommand("unsupported")

    with monkeypatch.context() as patch:
        patch.setattr(line.ecs, "create", unavailable)
        await _scan_concurrently(line, callback_store)
    async with callback_store.begin() as db:
        assert (await db.scalar(select(OpeningTask))).wait_reason == "LOAD_COMMAND_UNSUPPORTED"
        if recovery == "legacy_conflict":
            action = await db.scalar(
                select(OpeningAction).where(OpeningAction.kind == "OPEN_CARTON")
            )
            action.pending = False
            (await db.scalar(select(OpeningCarton))).state = "AT_WORK"
        if recovery != "success":
            await _conflict(db, line, opened)
    await _scan_concurrently(line, callback_store)
    if recovery == "success":
        load = await line.finish("CARTON_LOAD_REQUEST")
        assert load["params"]["source_command_code"] == opened["command_code"]
    else:
        async with callback_store() as db:
            task = await db.scalar(select(OpeningTask))
            assert task.pending and task.wait_reason == "ACTION_RESULT_CONFLICT"
            assert task.upper_processed_qty == 0
    assert not await line.store.claim(1, line.targets)


@pytest.mark.parametrize("failed", [False, True])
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
        assert task.upper_processed_qty == 0
        assert (carton.state, carton.available_pcs) == ("RESERVED", 22)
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
