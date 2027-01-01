"""Original task completion uses real registered requests and settled public results."""

import json

import pytest
from sqlalchemy import func, select

from app.businesses.smt_auto.models import (
    AutoBinWork,
    AutoSupplyMember,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)
from app.core.identifiers import uuid7
from app.http_client import DeliveryState, HttpResult
from app.integrations import history as history_records
from app.integrations.wms_request import ADAPTERS, DECISIONS_PROTOCOL
from app.models import ReliableMessage
from app.reliable.store import AttemptOutcome, MessageStore
from app.reliable.types import MessageStatus
from tests.helpers import read_history_body, set_message_bodies


async def complete_result(host, data, *, status=200, code="DECIDED"):
    store = MessageStore(host.factory, records=history_records)
    claims = await store.claim(1, host.requests.outbox.targets)
    assert len(claims) == 1
    claim = claims[0]
    response = HttpResult(
        DeliveryState.HTTP_RESPONSE_COMPLETE,
        None,
        status,
        (),
        json.dumps(
            {
                "operation_id": claim.message.operation_id,
                "code": code,
                "timestamp": 30,
                "data": data,
            }
        ).encode(),
    )
    verdict = ADAPTERS[DECISIONS_PROTOCOL].classify_response(claim.message, response)
    outcome = (
        AttemptOutcome(MessageStatus.DONE, result=response, verdict=verdict)
        if (status, code) in ((200, "DECIDED"), (202, "PREPARE_ACCEPTED"))
        else AttemptOutcome(
            MessageStatus.PENDING,
            result=response,
            verdict=verdict,
            next_attempt_at=host.requests.clock(),
        )
    )
    assert await store.finish(claim, outcome)


async def empty_task(host, *, revision=1):
    async with host.factory.begin() as session:
        work = await session.scalar(select(AutoBinWork))
        await session.delete(work)
        task = await session.get(AutoTask, "t")
        task.plan_revision = revision
        if revision:
            from app.businesses.smt_auto.models import AutoTaskInput

            session.add(
                AutoTaskInput(
                    task_id="t",
                    operation="sorting.task.plan_delta@v1",
                    operation_id="plan",
                    request_timestamp=1,
                    first_received_at_ms=1,
                    effective_digest="digest",
                    contract_version="1",
                    effective_request={},
                    disposition="APPLIED",
                    requested_revision=1,
                    applied_plan_revision=1,
                )
            )


async def completed_supply(host, *, count, delivered=True):
    """Recover a closed feed checkpoint with its original registered WMS decision."""
    import importlib

    from app.businesses import catalog
    from app.businesses._components.bin_roller.composition import COMPONENT
    from app.businesses._components.bin_roller.ports import SourceFaceRef, SupplyChange
    from app.businesses.smt_auto.models import AutoSupplyMember, AutoTaskInput
    from app.core.identifiers import uuid7
    from app.integrations.wms_request import operation as registry

    host.entry.COMPONENTS = (host.entry.COMPONENTS[0], COMPONENT)
    catalog._validated_entries = None
    module = importlib.import_module(
        "app.businesses._components.bin_roller.request.bin_inbound_batch_v1"
    )
    if registry.lookup("bin.inbound_batch@v1") is None:
        registry.request_operation("bin.inbound_batch@v1", registry.Endpoint.DECISIONS)(
            module.InboundBatch
        )
    await empty_task(host)
    feed_operation_id = str(uuid7())
    async with host.factory.begin() as session:
        plan = await session.scalar(select(AutoTaskInput))
        plan.effective_request = {
            "target_rack": {"rack_id": "TARGET", "rack_face": "90"},
            "added_bin_source_racks": [{"rack_id": "R", "rack_face": ["90"]}],
        }
        session.add(
            AutoSupplyMember(
                task_id="t",
                plan_input_id=plan.id,
                plan_revision=1,
                rack_id="R",
                rack_face="90",
                rack_array_index=0,
                face_array_index=0,
                supply_change_id=plan.operation_id,
            )
        )
        await host.roller.apply_supply_change(
            session, SupplyChange(1, "t", plan.operation_id, (SourceFaceRef(1, "R", "90"),), ())
        )
        message = await host.requests.send(
            session,
            module.InboundBatch(task_id="t", rack_id="R", rack_face="90"),
            operation_id=feed_operation_id,
        )
        repo = host.roller.repository(1)
        face = (await session.execute(select(host.roller.tables["face_work"]))).mappings().one()
        await repo.update(
            session,
            "face_work",
            face["id"],
            phase="RETURN_WINDOW" if delivered else "WAIT_FEED_DECISION",
            feed_cursor=count if delivered else 0,
            feed_operation_id=feed_operation_id,
            feed_message_id=message.message_id,
        )
        if delivered:
            await repo.close(session, "face_work", face["id"], "COMPLETED")
    decision = (
        {"result": "RACK_FACE_DONE"}
        if not count
        else {
            "result": "READY",
            "bins": [
                {
                    "bin_code": f"A{i + 1:09}",
                    "source_locator": {
                        "type": "RACK_BIN_SLOT",
                        "rack_id": "R",
                        "rack_face": "90",
                        "slot_id": f"S{i + 1}",
                    },
                }
                for i in range(count)
            ],
        }
    )
    await complete_result(host, decision)
    if count:
        async with host.factory.begin() as session:
            assert await host.roller.production.accept_inbound_batch(
                session,
                task_id="t",
                work_line_id=1,
                source=SourceFaceRef(1, "R", "90"),
                operation_id=feed_operation_id,
                members=decision["bins"],
            )


async def terminal_bin(host, flow, *, index=0, now=110):
    work = await host.scan(timestamp=now, bin_code=f"A{index + 1:09}-C")
    await complete_result(host, {"result": "NO_WORK"})
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=now + 10
        )
        assert (
            await flow.release_bin(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=now + 20
            )
            == "RELEASING"
        )
        work = await session.get(AutoBinWork, work.id)
        return work


async def test_force_closed_task_consumes_completion_and_clears_task_pending(s5_roller):
    from app.businesses._components.sorting_task.request.sorting_task_completion_confirm_v1 import (
        CompletionConfirm,
    )
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await empty_task(host, revision=0)
    operation_id = str(uuid7())
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        task.status = "CANCELLED"
        task.pending = True
        payload = CompletionConfirm(task_id="t", last_applied_plan_revision=task.plan_revision)
        message = await host.requests.send(session, payload, operation_id=operation_id)
        session.add(
            AutoTaskRequest(
                task_id="t",
                purpose="COMPLETION",
                operation="sorting.task.completion_confirm@v1",
                operation_id=operation_id,
                message_id=message.message_id,
                requested_plan_revision=task.plan_revision,
                request_data=payload.model_dump(mode="json"),
            )
        )
    await complete_result(host, {"result": "COMPLETED"})
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=200) == "CANCELLED"
        task = await session.get(AutoTask, "t")
        assert task.status == "CANCELLED" and not task.pending


async def test_force_close_never_authorizes_a_new_release(s5_roller):
    from app.businesses._components.sorting_task.ports import ForceCloseRequest
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.task_service import AutoTaskService

    host = s5_roller
    work = await host.scan(timestamp=200, bin_code="A000000123-C")
    async with host.factory.begin() as session:
        service = AutoTaskService(roller=host.roller)
        await service.force_close_task(
            session,
            ForceCloseRequest(
                task_id="t",
                reason="manual",
                source="test",
                operator="tester",
                evidence={},
            ),
        )
        await service.force_close_task(
            session,
            ForceCloseRequest(
                task_id="t",
                reason="manual-again",
                source="test",
                operator="tester",
                evidence={},
            ),
        )
        flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
        assert (
            await flow.start_release(
                session,
                work_line_id=1,
                arrival_id=work.arrival_id,
                now_ms=220,
            )
            == "WAITING"
        )
        work = await session.get(AutoBinWork, work.id)
        assert work.status == "CANCELLED" and work.release_command_code is None
        passage = await host.roller.original_record(session, "bin_passage", work.arrival_id)
        assert passage["release_command_code"] is None and passage["closed_at"] is not None


async def test_cancelled_task_advances_racks_when_line_configuration_is_unavailable(
    s5_roller, monkeypatch
):
    from types import SimpleNamespace

    from app.businesses.smt_auto.service import SmtAutoService

    host = s5_roller
    calls = []

    class Flow:
        async def advance(self, session, *, task_id, now_ms):
            calls.append((task_id, now_ms))

    monkeypatch.setattr("app.businesses.smt_auto.service.SourceFlow", lambda _: Flow())
    monkeypatch.setattr("app.businesses.smt_auto.service.OutboundRacks", lambda _: Flow())

    service = SmtAutoService.__new__(SmtAutoService)
    service.dispatch = host.dispatch
    service.roller = host.roller
    service.wms = host.requests
    service.inbound = SimpleNamespace(settings={})
    service.outbound = SimpleNamespace(settings={})

    async def task_advance(session, *, task_id, now_ms, allow_new):
        return "CANCELLED"

    service.task_flow = SimpleNamespace(advance=task_advance)
    service.work_plans = None
    service.racks = Flow()

    async def unconfigured(session, work_line_id):
        return False

    service._configured = unconfigured

    from app.businesses.smt_auto.models import AutoTask

    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        task.status = "CANCELLED"
        task.pending = True
        await service.advance_original(session, "TASK", "t", now_ms=220)

    assert calls == [("t", 220)]


async def test_cancelled_rack_allows_departure_progress_when_line_configuration_is_unavailable(
    s5_roller,
):
    from app.businesses._components.rack_dispatch.contracts import JobOrigin
    from app.businesses.smt_auto.service import SmtAutoService
    from app.core.identifiers import uuid7
    from app.integrations.wms_transport import TransportCaller

    host = s5_roller
    allow_new_values = []

    class Racks:
        async def advance(self, session, *, job_id, now_ms, allow_new):
            allow_new_values.append(allow_new)

    service = SmtAutoService.__new__(SmtAutoService)
    service.dispatch = host.dispatch
    service.roller = host.roller
    service.wms = host.requests
    service.racks = Racks()

    async def unconfigured(session, work_line_id):
        return False

    service._configured = unconfigured

    async with host.factory.begin() as session:
        job_id = await host.dispatch.register(
            session,
            JobOrigin(
                "AUTO_OUTBOUND_TARGET",
                "FIRST_TARGET:1",
                1,
                "RACK-1",
                "t",
                "LINE",
                "RETURN_RACK",
                "90",
                TransportCaller("1"),
                str(uuid7()),
                {"device_code": "RACK_ARM"},
            ),
        )
        task = await session.get(AutoTask, "t")
        task.status = "CANCELLED"
        task.pending = False
        await service.advance_original(session, "RACK", job_id, now_ms=220)

    assert allow_new_values == [True]


async def test_force_closed_task_closes_stale_completion_confirm(s5_roller):
    from app.businesses._components.sorting_task.request.sorting_task_completion_confirm_v1 import (
        CompletionConfirm,
    )
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await empty_task(host, revision=0)
    operation_id = str(uuid7())
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        task.status = "CANCELLED"
        task.pending = True
        payload = CompletionConfirm(task_id="t", last_applied_plan_revision=task.plan_revision)
        message = await host.requests.send(session, payload, operation_id=operation_id)
        session.add(
            AutoTaskRequest(
                task_id="t",
                purpose="COMPLETION",
                operation="sorting.task.completion_confirm@v1",
                operation_id=operation_id,
                message_id=message.message_id,
                requested_plan_revision=task.plan_revision,
                request_data=payload.model_dump(mode="json"),
            )
        )
    await complete_result(host, {"result": "PLAN_REVISION_STALE", "current_plan_revision": 1})
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=200) == "CANCELLED"
        assert not (await session.get(AutoTask, "t")).pending
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=201) == "CANCELLED"
        assert not await session.scalar(
            select(AutoTaskRequest.unresolved)
            .where(AutoTaskRequest.task_id == "t")
            .order_by(AutoTaskRequest.id.desc())
            .limit(1)
        )


async def test_cancelled_task_consumes_completion_after_pending_was_cleared(s5_roller):
    from app.businesses._components.sorting_task.request.sorting_task_completion_confirm_v1 import (
        CompletionConfirm,
    )
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await empty_task(host, revision=0)
    operation_id = str(uuid7())
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        task.status = "CANCELLED"
        task.pending = False
        payload = CompletionConfirm(task_id="t", last_applied_plan_revision=task.plan_revision)
        message = await host.requests.send(session, payload, operation_id=operation_id)
        session.add(
            AutoTaskRequest(
                task_id="t",
                purpose="COMPLETION",
                operation="sorting.task.completion_confirm@v1",
                operation_id=operation_id,
                message_id=message.message_id,
                requested_plan_revision=task.plan_revision,
                request_data=payload.model_dump(mode="json"),
            )
        )
    await complete_result(host, {"result": "COMPLETED"})
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=200) == "CANCELLED"
        request = await session.scalar(
            select(AutoTaskRequest).where(
                AutoTaskRequest.task_id == "t", AutoTaskRequest.purpose == "COMPLETION"
            )
        )
        assert request.completion_result == {"result": "COMPLETED"}
        assert not request.unresolved and request.consumed_at_ms == 200


@pytest.mark.parametrize(
    ("cancelled", "scan3_code", "scan3_at", "expected"),
    [
        (True, "A000000002-B", 230, "CONFIRMING"),
        (False, "A000000002-B", 230, "WAITING"),
        (True, "A000000003-B", 230, "WAITING"),
        (True, "A000000002-B", 205, "WAITING"),
    ],
)
async def test_completion_accounts_for_original_cancelled_bin_at_scan3(
    s5_roller, cancelled, scan3_code, scan3_at, expected
):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=2)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    work = await terminal_bin(host, flow)
    await host.scan(point="SCAN1", timestamp=200, bin_code="A000000002-B")
    if cancelled:
        async with host.factory.begin() as session:
            cancel = AutoTaskInput(
                task_id="t",
                operation="sorting.task.cancel@v1",
                operation_id="cancel",
                request_timestamp=210,
                first_received_at_ms=210,
                effective_digest="cancel",
                contract_version="1",
                effective_request={
                    "cancel_scope": "PLAN_MEMBERS",
                    "bin_source_racks": [{"plan_revision": 1, "rack_id": "R", "rack_face": ["90"]}],
                },
                disposition="APPLIED",
            )
            session.add(cancel)
            await session.flush()
            member = await session.scalar(select(AutoSupplyMember))
            member.withdrawn_at_ms, member.withdrawn_by_input_id = 210, cancel.id
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=220) == "WAITING"
    await host.scan(point="SCAN3", timestamp=scan3_at, bin_code=scan3_code)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=240) == expected
        assert await session.scalar(select(func.count()).select_from(AutoBinWork)) == 2
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AutoBinWork)
                .where(AutoBinWork.arrival_id.is_not(None))
            )
            == 1
        )
    if expected == "CONFIRMING":
        await complete_result(host, {"result": "COMPLETED"})
        async with host.factory.begin() as session:
            assert await flow.advance(session, task_id="t", now_ms=250) == "CONFIRMING"
        assert (await host.result(work.release_command_code)).status_code == 200
        async with host.factory.begin() as session:
            assert (
                await flow.consume_release(
                    session, work_line_id=1, arrival_id=work.arrival_id, now_ms=251
                )
                == "RELEASED"
            )
            assert await flow.advance(session, task_id="t", now_ms=252) == "COMPLETED"


async def test_completion_accounts_for_recorded_manual_scan1_scan2_bypass(s5_roller):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=2)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    await terminal_bin(host, flow)
    async with host.factory.begin() as session:
        cancel = AutoTaskInput(
            task_id="t",
            operation="sorting.task.cancel@v1",
            operation_id="cancel",
            request_timestamp=210,
            first_received_at_ms=210,
            effective_digest="cancel",
            contract_version="1",
            effective_request={
                "cancel_scope": "PLAN_MEMBERS",
                "bin_source_racks": [{"plan_revision": 1, "rack_id": "R", "rack_face": ["90"]}],
            },
            disposition="APPLIED",
        )
        session.add(cancel)
        await session.flush()
        member = await session.scalar(select(AutoSupplyMember))
        member.withdrawn_at_ms, member.withdrawn_by_input_id = 210, cancel.id
        member.manual_bypass_evidence = {
            "kind": "MANUAL_SCAN1_SCAN2_BYPASS",
            "bin_code": "A000000002",
            "from_point": "SCAN1",
            "to_point": "SCAN2",
            "recorded_at_ms": 220,
        }
        assert await flow.advance(session, task_id="t", now_ms=230) == "CONFIRMING"


@pytest.mark.parametrize("count", [1, 2])
async def test_successful_supply_waits_for_bins_to_enter_production(s5_roller, count):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=count)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "WAITING"
        assert (await session.get(AutoTask, "t")).status == "EXECUTING"
        assert not await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
    for index in range(count):
        now = 110 + 100 * index
        work = await terminal_bin(host, flow, index=index, now=now)
        command_code = work.release_command_code
        async with host.factory.begin() as session:
            assert await flow.advance(session, task_id="t", now_ms=now + 40) == (
                "CONFIRMING" if index + 1 == count else "WAITING"
            )
        # A late tail Result must not change the already-saved confirmation basis.
        if index + 1 < count:
            assert (await host.result(command_code)).status_code == 200
            async with host.factory.begin() as session:
                assert (
                    await flow.consume_release(
                        session, work_line_id=1, arrival_id=work.arrival_id, now_ms=now + 50
                    )
                    == "RELEASED"
                )
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=400) == "CONFIRMING"
        assert (await session.get(AutoTask, "t")).status == "EXECUTING"
        confirmation = await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        assert confirmation.response_recorded_at_ms == 400
        assert confirmation.response_snapshot["data"]["result"] == "COMPLETED"
        operation_id = confirmation.operation_id
        assert await flow.advance(session, task_id="t", now_ms=401) == "CONFIRMING"
        task = await session.get(AutoTask, "t")
        assert await flow.retention_basis(session, task, now_ms=401) is None
        assert await flow.original_inprocess(session, work_line_id=1, bin_code=work.bin_code)
    assert (await host.result(command_code)).status_code == 200
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=410
            )
            == "RELEASED"
        )
        task = await session.get(AutoTask, "t")
        assert await flow.advance(session, task_id="t", now_ms=419) == "COMPLETED"
        assert (await session.get(AutoTaskRequest, confirmation.id)).response_recorded_at_ms == 400
        member = await session.scalar(select(AutoSupplyMember))
        assert member.status == "COMPLETED" and not member.pending
        assert (
            member.completion_basis["operation_id"] == operation_id and member.closed_at_ms == 419
        )
        assert list(
            await session.scalars(
                select(AutoTaskRequest.operation_id).where(AutoTaskRequest.purpose == "COMPLETION")
            )
        ) == [operation_id]
        assert await flow.retention_basis(session, task, now_ms=420) == task.confirmation_basis
        assert not await flow.original_inprocess(session, work_line_id=1, bin_code=work.bin_code)


@pytest.mark.parametrize("missing", ["decision", "command", "owner", "production"])
async def test_completion_requires_original_release_intent(s5_roller, missing):
    from sqlalchemy import update

    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=1)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    work = await terminal_bin(host, flow)
    async with host.factory.begin() as session:
        if missing == "decision":
            (await session.get(AutoBinWork, work.id)).release_decided_at_ms = None
        else:
            table = host.roller.tables["bin_passage"]
            key = {
                "command": "release_command_code",
                "owner": "scope_id",
                "production": "production_record_id",
            }[missing]
            await session.execute(update(table).values({key: "OTHER"}))
        assert await flow.advance(session, task_id="t", now_ms=200) == "WAITING"


async def test_saved_result_based_confirmation_remains_recoverable(s5_roller):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=1)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    work = await terminal_bin(host, flow)
    assert (await host.result(work.release_command_code)).status_code == 200
    async with host.factory.begin() as session:
        await flow.consume_release(session, work_line_id=1, arrival_id=work.arrival_id, now_ms=150)
        assert await flow.advance(session, task_id="t", now_ms=160) == "CONFIRMING"
        task = await session.get(AutoTask, "t")
        saved = await session.get(AutoBinWork, work.id)
        task.confirmation_basis = {
            **task.confirmation_basis,
            "bins": [[saved.id, saved.release_result_ref]],
        }
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=200) == "COMPLETED"
        task = await session.get(AutoTask, "t")
        assert await flow.retention_basis(session, task, now_ms=210) == task.confirmation_basis


@pytest.mark.parametrize("cancelled", [False, True])
async def test_inbound_retention_waits_for_original_tail_result(s5_roller, cancelled):
    from types import SimpleNamespace

    from app.businesses._components.sorting_task.contracts import Cancel
    from app.businesses._components.sorting_task.request.sorting_task_prepare_v1 import Prepare
    from app.businesses.smt_auto.archive import RETENTION_MS, Archive
    from app.businesses.smt_auto.rack_ports import AutoRackPorts
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.task_service import AutoTaskService
    from app.core.identifiers import uuid7

    host = s5_roller
    await empty_task(host, revision=0 if cancelled else 1)
    service = AutoTaskService(wms=host.requests)
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        task.business_type = "inbound"
        task.status = "PREPARING" if cancelled else "EXECUTING"
        prepare_id = str(uuid7())
        message = await host.requests.send(
            session, Prepare(task_id="t", workline_code="LINE"), operation_id=prepare_id
        )
        prepare = await session.scalar(select(AutoTaskRequest))
        prepare.operation_id = prepare_id
        prepare.message_id, prepare.unresolved = message.message_id, True
    await complete_result(host, {}, status=202, code="PREPARE_ACCEPTED")
    async with host.factory.begin() as session:
        await service.advance_prepare(session, task_id="t", now_ms=10)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    work = await terminal_bin(host, flow)
    if cancelled:
        async with host.factory.begin() as session:
            await service.accept_task_cancel(
                SimpleNamespace(
                    session=session,
                    operation="sorting.task.cancel@v1",
                    operation_id="cancel",
                    timestamp=160,
                    parsed={},
                ),
                Cancel(task_id="t", cancel_scope="TASK"),
            )
            await service.advance_prepare(session, task_id="t", now_ms=160)
    else:
        async with host.factory.begin() as session:
            assert await flow.advance(session, task_id="t", now_ms=160) == "CONFIRMING"
        await complete_result(host, {"result": "COMPLETED"})
        async with host.factory.begin() as session:
            assert await flow.advance(session, task_id="t", now_ms=170) == "CONFIRMING"
    archive = Archive(flow, AutoRackPorts(host.dispatch))
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        late = (task.closed_at_ms or 170) + RETENTION_MS + 100
        assert not await archive.clean(
            session, task_id="t", archive_ticket="backup-verified", now_ms=late
        )
    assert (await host.result(work.release_command_code)).status_code == 200
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=late
            )
            == "RELEASED"
        )
        if not cancelled:
            assert await flow.advance(session, task_id="t", now_ms=late) == "COMPLETED"
        assert not await archive.clean(
            session, task_id="t", archive_ticket="backup-verified", now_ms=late + RETENTION_MS - 1
        )
        assert await archive.clean(
            session, task_id="t", archive_ticket="backup-verified", now_ms=late + RETENTION_MS
        )


async def test_explicit_empty_supply_can_confirm_without_production(s5_roller):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=0)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "CONFIRMING"


async def test_saved_original_supply_confirmation_can_complete_and_retain(s5_roller):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=0)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "CONFIRMING"
        progress = await host.roller.get_supply_progress(session, work_line_id=1, task_id="t")
        task = await session.get(AutoTask, "t")
        task.confirmation_basis = {
            "plan_revision": 1,
            "inputs": ["plan"],
            "bins": [],
            "supply": [[1, "R", "90", list(progress[0].original_ids)]],
        }
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=200) == "COMPLETED"
        task = await session.get(AutoTask, "t")
        assert await flow.retention_basis(session, task, now_ms=300) is not None


@pytest.mark.parametrize("confirmation_sent", [False, True])
async def test_missing_original_supply_decision_cannot_close_task(s5_roller, confirmation_sent):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=0)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    if confirmation_sent:
        async with host.factory.begin() as session:
            assert await flow.advance(session, task_id="t", now_ms=100) == "CONFIRMING"
        await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        feed = await session.scalar(
            select(ReliableMessage).where(ReliableMessage.operation == "bin.inbound_batch@v1")
        )
        await set_message_bodies(session, feed, response_raw=None)
        assert await flow.advance(session, task_id="t", now_ms=200) == (
            "CONFLICT" if confirmation_sent else "WAITING"
        )
        assert (await session.get(AutoTask, "t")).status == "EXECUTING"


async def test_original_completion_recovery_uses_one_outbox_and_consumes_once(direction_host):
    from app.businesses.smt_auto.task_flow import TaskFlow

    await empty_task(direction_host)
    flow = TaskFlow(direction_host.requests, roller=None, dispatch=direction_host.dispatch)
    async with direction_host.factory.begin() as session:
        first = await flow.advance(session, task_id="t", now_ms=20)
        second = await flow.advance(session, task_id="t", now_ms=99)
        assert first == second == "CONFIRMING"
        assert await session.scalar(select(func.count()).select_from(ReliableMessage)) == 1
        request = await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        assert request.request_data == {"task_id": "t", "last_applied_plan_revision": 1}
    await complete_result(direction_host, {"result": "COMPLETED"})
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "COMPLETED"
        assert await flow.advance(session, task_id="t", now_ms=200) == "COMPLETED"
        assert (await session.get(AutoTask, "t")).closed_at_ms == 100


@pytest.mark.parametrize(
    "data",
    [
        {"result": "PLAN_REVISION_STALE", "current_plan_revision": 1},
        {"result": "COMPLETED", "retry_after_ms": 1000},
        {"result": "BUSINESS_IN_PROGRESS", "retry_after_ms": None},
    ],
)
async def test_invalid_completion_never_consumes_or_releases_confirmation_hold(
    direction_host, data
):
    from app.businesses.smt_auto.task_flow import TaskFlow

    await empty_task(direction_host)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch)
    async with direction_host.factory.begin() as session:
        await flow.advance(session, task_id="t", now_ms=20)
    await complete_result(direction_host, data)
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "CONFIRMING"
        request = await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        assert request.unresolved and request.consumed_at_ms is None


async def test_old_completed_preserves_new_plan_and_original_response(direction_host):
    from app.businesses.smt_auto.task_flow import TaskFlow

    await empty_task(direction_host)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch)
    async with direction_host.factory.begin() as session:
        await flow.advance(session, task_id="t", now_ms=20)
    await complete_result(direction_host, {"result": "COMPLETED"})
    async with direction_host.factory.begin() as session:
        (await session.get(AutoTask, "t")).plan_revision = 2
        assert await flow.advance(session, task_id="t", now_ms=100) == "CONFLICT"
        request = await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        assert request.response_snapshot["data"] == {"result": "COMPLETED"}
        assert request.unresolved
        assert (await session.get(AutoTask, "t")).status == "EXECUTING"


async def test_zero_plan_waits_for_wms_first_plan(direction_host):
    from app.businesses.smt_auto.task_flow import TaskFlow

    await empty_task(direction_host, revision=0)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch)
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=10000) == "WAITING"
        assert await flow.advance(session, task_id="t", now_ms=101) == "WAITING"


async def test_nonterminal_confirmation_resumes_original_held_first_plan_once(direction_host):
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.work_plans import WorkPlans

    await empty_task(direction_host)
    plans = WorkPlans(direction_host.requests, direction_host.dispatch)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch, work_plans=plans)
    async with direction_host.factory.begin() as session:
        await flow.advance(session, task_id="t", now_ms=20)
        session.add(
            AutoBinWork(
                work_line_id=1,
                arrival_id="held",
                device_code="SCAN2",
                raw_bin_code="A000000001-C",
                bin_code="A000000001",
                scanned_at=22,
                task_id="t",
                business_type="outbound",
                association="TASK",
                production_hold_reason="CONFIRMATION_PENDING",
            )
        )
    await complete_result(
        direction_host, {"result": "BUSINESS_IN_PROGRESS", "retry_after_ms": 1000}
    )
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "BUSINESS_IN_PROGRESS"
        await flow.resume_held(session, task_id="t", now_ms=101)
        from app.businesses.smt_auto.models import AutoOutboundDecisionRound

        rounds = tuple(await session.scalars(select(AutoOutboundDecisionRound)))
        assert len(rounds) == 1 and rounds[0].request_data["scanned_at"] == 22
        work = await session.scalar(select(AutoBinWork))
        assert work.task_id == "t" and work.production_hold_reason is None


async def test_in_progress_wait_and_stale_use_original_requested_version(direction_host):
    from app.businesses.smt_auto.task_flow import TaskFlow

    await empty_task(direction_host)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch)
    async with direction_host.factory.begin() as session:
        await flow.advance(session, task_id="t", now_ms=20)
    await complete_result(
        direction_host, {"result": "BUSINESS_IN_PROGRESS", "retry_after_ms": 1000}
    )
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "BUSINESS_IN_PROGRESS"
        assert await flow.advance(session, task_id="t", now_ms=1099) == "WAITING"
        assert await flow.advance(session, task_id="t", now_ms=1100) == "CONFIRMING"
        assert await session.scalar(select(func.count()).select_from(ReliableMessage)) == 2


@pytest.mark.parametrize("http_status,code", [(503, "UNAVAILABLE"), (200, "ACCEPTED")])
async def test_unknown_response_recovers_original_message_bytes(direction_host, http_status, code):
    from app.businesses.smt_auto.task_flow import TaskFlow

    await empty_task(direction_host)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch)
    async with direction_host.factory.begin() as session:
        await flow.advance(session, task_id="t", now_ms=20)
        message = await session.scalar(select(ReliableMessage))
        identity = (
            message.id,
            message.operation_id,
            await read_history_body(session, (message).request_record_id),
        )
    await complete_result(direction_host, {}, status=http_status, code=code)
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "CONFIRMING"
        message = await session.scalar(select(ReliableMessage))
        assert (
            message.id,
            message.operation_id,
            await read_history_body(session, (message).request_record_id),
        ) == identity
        assert await session.scalar(select(func.count()).select_from(ReliableMessage)) == 1


async def test_supply_requires_actual_complete_original_progress(s5_roller):
    from app.businesses._components.bin_roller.ports import SourceFaceRef, SupplyChange
    from app.businesses.smt_auto.models import AutoSupplyMember, AutoTaskInput
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await empty_task(host)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        plan = await session.scalar(select(AutoTaskInput))
        session.add(
            AutoSupplyMember(
                task_id="t",
                plan_input_id=plan.id,
                plan_revision=1,
                rack_id="R",
                rack_face="90",
                rack_array_index=0,
                face_array_index=0,
                supply_change_id="supply",
            )
        )
        await session.flush()
        assert await host.roller.get_supply_progress(session, work_line_id=1, task_id="t") == ()
        assert await flow.advance(session, task_id="t", now_ms=100) == "WAITING"
        await host.roller.apply_supply_change(
            session, SupplyChange(1, "t", "supply", (SourceFaceRef(1, "R", "90"),), ())
        )
        progress = await host.roller.get_supply_progress(session, work_line_id=1, task_id="t")
        assert len(progress) == 1 and progress[0].pending and not progress[0].feed_complete
        assert await flow.advance(session, task_id="t", now_ms=100) == "WAITING"
        assert await session.scalar(select(func.count()).select_from(ReliableMessage)) == 0


async def test_stale_missing_plan_keeps_original_arrival_held_until_recovery(direction_host):
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.work_plans import WorkPlans

    await empty_task(direction_host)
    plans = WorkPlans(direction_host.requests, direction_host.dispatch)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch, work_plans=plans)
    async with direction_host.factory.begin() as session:
        await flow.advance(session, task_id="t", now_ms=20)
        session.add(
            AutoBinWork(
                work_line_id=1,
                arrival_id="held",
                device_code="SCAN2",
                raw_bin_code="A000000001-C",
                bin_code="A000000001",
                scanned_at=22,
                task_id="t",
                business_type="outbound",
                association="TASK",
                production_hold_reason="CONFIRMATION_PENDING",
            )
        )
    await complete_result(
        direction_host, {"result": "PLAN_REVISION_STALE", "current_plan_revision": 3}
    )
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "PLAN_REVISION_STALE"
        work = await session.scalar(select(AutoBinWork))
        assert work.production_hold_reason == "CONFIRMATION_PENDING"
        (await session.get(AutoTask, "t")).plan_revision = 3
        await flow.advance(session, task_id="t", now_ms=101)
        assert work.production_hold_reason is None
        from app.businesses.smt_auto.models import AutoOutboundDecisionRound

        assert (
            await session.scalar(select(func.count()).select_from(AutoOutboundDecisionRound)) == 1
        )


async def test_retention_rechecks_original_completion_without_current_line(direction_host):
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.models import WorkLine

    await empty_task(direction_host)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch)
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=20) == "CONFIRMING"
    await complete_result(direction_host, {"result": "COMPLETED"})
    async with direction_host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "COMPLETED"
        task = await session.get(AutoTask, "t")
        assert task.direct_obligations_closed_at_ms == 100
        line = await session.get(WorkLine, 1)
        line.business_code = "other"
        assert await flow.retention_basis(session, task, now_ms=200) == task.confirmation_basis
        original = await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        original.consumed_at_ms = None
        assert await flow.retention_basis(session, task, now_ms=200) is None


async def test_original_completion_is_consumed_after_workline_disable(direction_host):
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.models import WorkLine

    host = direction_host
    await empty_task(host)
    flow = TaskFlow(host.requests, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=20) == "CONFIRMING"
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        line = await session.get(WorkLine, 1)
        line.is_enabled = False
        assert await flow.advance(session, task_id="t", now_ms=30, allow_new=False) == "COMPLETED"
        assert await session.scalar(select(func.count()).select_from(ReliableMessage)) == 1


async def test_missing_supply_rows_cannot_erase_an_applied_original_plan(direction_host):
    from app.businesses.smt_auto.models import AutoTaskInput
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = direction_host
    await empty_task(host)
    flow = TaskFlow(host.requests, dispatch=host.dispatch)
    async with host.factory.begin() as session:
        plan = await session.scalar(select(AutoTaskInput))
        plan.effective_request = {
            "added_bin_source_racks": [{"rack_id": "ORIGINAL", "rack_face": ["90"]}]
        }
        await session.flush()
        assert await flow.advance(session, task_id="t", now_ms=30) == "WAITING"
        assert await session.scalar(select(func.count()).select_from(ReliableMessage)) == 0


@pytest.mark.parametrize("revision, expected", [(1, "CONFIRMING"), (2, "WAITING")])
async def test_confirmation_ignores_blocked_target_but_requires_contiguous_plans(
    direction_host, revision, expected
):
    from app.businesses.smt_auto.task_flow import TaskFlow

    await empty_task(direction_host, revision=revision)
    flow = TaskFlow(direction_host.requests, dispatch=direction_host.dispatch)
    async with direction_host.factory.begin() as session:
        session.add(
            AutoTaskInput(
                task_id="t",
                operation="sorting.task.plan_delta@v1",
                operation_id="early",
                request_timestamp=1,
                first_received_at_ms=1,
                effective_digest="early",
                contract_version="v1",
                effective_request={"target_rack": {"rack_id": "unused", "rack_face": "90"}},
                disposition="BLOCKED",
                requested_revision=2,
            )
        )
        assert await flow.advance(session, task_id="t", now_ms=20) == expected


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_force_close_cancels_unarrived_batch_members(s5_roller):
    from app.businesses._components.sorting_task.ports import ForceCloseRequest
    from app.businesses.smt_auto.task_service import AutoTaskService

    host = s5_roller
    await completed_supply(host, count=2)
    async with host.factory.begin() as session:
        await AutoTaskService(roller=host.roller, wms=host.requests).force_close_task(
            session,
            ForceCloseRequest(
                task_id="t", reason="manual", source="test", operator="tester", evidence={}
            ),
        )
    async with host.factory.begin() as session:
        assert (await session.get(AutoTask, "t")).status == "CANCELLED"
        assert list(await session.scalars(select(AutoBinWork.status))) == ["CANCELLED"] * 2


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_same_revision_rescan_reuses_released_passage(s5_roller):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=2)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    work = await terminal_bin(host, flow)
    assert (await host.result(work.release_command_code)).status_code == 200
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=180
            )
            == "RELEASED"
        )
    await host.scan(timestamp=190, bin_code="A000000001-C")
    async with host.factory.begin() as session:
        table = host.roller.tables["bin_passage"]
        rows = list(
            (
                await session.execute(
                    select(
                        table.c.id,
                        table.c.production_record_id,
                        table.c.closed_at,
                        table.c.release_command_code,
                    )
                )
            ).all()
        )
        assert len(rows) == 1, rows


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_late_scan_binds_cancelled_batch_without_starting_work(s5_roller):
    from app.businesses._components.sorting_task.contracts import Cancel
    from app.businesses.smt_auto.task_service import AutoTaskService
    from app.integrations.wms_callback import CallbackContext

    host = s5_roller
    await completed_supply(host, count=2)
    async with host.factory.begin() as session:
        c = Cancel(
            task_id="t",
            cancel_scope="PLAN_MEMBERS",
            bin_source_racks=[dict(plan_revision=1, rack_id="R", rack_face=["90"])],
        )
        ctx = CallbackContext(
            session, 1, "cancel", 100, c.model_dump(mode="json"), operation="sorting.task.cancel@v1"
        )
        await AutoTaskService(roller=host.roller).accept_task_cancel(ctx, c)
    await host.scan(timestamp=190, bin_code="A000000001-C")
    async with host.factory.begin() as session:
        rows = list(
            (
                await session.execute(
                    select(AutoBinWork.status, AutoBinWork.production_hold_reason)
                )
            ).all()
        )
        assert rows == [("CANCELLED", None)] * 2
        arrived = await session.scalar(
            select(AutoBinWork).where(AutoBinWork.arrival_id.is_not(None))
        )
        assert arrived and not arrived.pending and arrived.release_command_code is None
        from app.businesses.smt_auto.task_flow import TaskFlow

        flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
        assert await flow.advance(session, task_id="t", now_ms=210) == "CONFIRMING"
    await host.scan(timestamp=220, bin_code="A000000002-C")
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=230) == "COMPLETED"


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_face_advance_ignores_locked_historical_task(s5_roller):
    from app.businesses.smt_auto.service import SmtAutoService

    host = s5_roller
    await completed_supply(host, count=2)
    async with host.factory.begin() as session:
        face = host.roller.tables["face_work"]
        fid = await session.scalar(select(face.c.id))
        await host.roller.repository(1).update(
            session, "face_work", fid, closed_at=None, close_reason=None, phase="WAIT_RACK"
        )
        session.add(
            AutoTask(
                task_id="old",
                business_type="outbound",
                work_line_id=1,
                workline_code="LINE",
                issued_operation_id="old",
                issued_timestamp=1,
                issued_data={},
                status="COMPLETED",
                dispatch_sequence=2,
                plan_revision=0,
            )
        )
    svc = SmtAutoService(host.dispatch.capabilities)
    svc.roller = host.roller
    async with host.factory.begin() as holder:
        await holder.get(AutoTask, "old", with_for_update=True)
        await svc.advance("FACE", fid, now_ms=101)


@pytest.mark.parametrize("withdraw_first", [False, True])
async def test_force_close_keeps_registered_completion_and_original_release(
    s5_roller, withdraw_first
):
    from app.businesses._components.sorting_task.contracts import Cancel
    from app.businesses._components.sorting_task.ports import ForceCloseRequest
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.task_service import AutoTaskService
    from app.integrations.wms_callback import CallbackContext

    host = s5_roller
    await completed_supply(host, count=1)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    work = await terminal_bin(host, flow)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=200) == "CONFIRMING"
        request = await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        operation_id = request.operation_id
        service = AutoTaskService(roller=host.roller, wms=host.requests)
        if withdraw_first:
            cancel = Cancel(
                task_id="t",
                cancel_scope="PLAN_MEMBERS",
                bin_source_racks=[dict(plan_revision=1, rack_id="R", rack_face=["90"])],
            )
            ctx = CallbackContext(
                session,
                1,
                "withdraw",
                201,
                cancel.model_dump(mode="json"),
                operation="sorting.task.cancel@v1",
            )
            await service.accept_task_cancel(ctx, cancel)
            assert (await session.get(AutoBinWork, work.id)).status == "CANCELLED"
        await service.force_close_task(
            session,
            ForceCloseRequest(
                task_id="t", reason="manual", source="test", operator="tester", evidence={}
            ),
        )
        assert (await session.get(ReliableMessage, request.message_id)).status == "PENDING"
    assert (await host.result(work.release_command_code)).status_code == 200
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=201
            )
            == "RELEASED"
        )
        assert await flow.advance(session, task_id="t", now_ms=202) == "CANCELLED"
        assert (await session.get(AutoBinWork, work.id)).status == "CANCELLED"
        requests = list(
            await session.scalars(
                select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
            )
        )
        assert (
            len(requests) == 1
            and requests[0].operation_id == operation_id
            and requests[0].response_recorded_at_ms == 202
            and not requests[0].unresolved
        )


async def test_waiting_release_preserves_first_confirmation_on_conflicting_evidence(
    s5_roller, monkeypatch
):
    from dataclasses import replace

    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=1)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    await terminal_bin(host, flow)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=200) == "CONFIRMING"
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=201) == "CONFIRMING"
        confirmation = await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        saved = confirmation.response_snapshot.copy()
        get_result = host.requests.get_result

        async def conflicting_result(session, **kwargs):
            result = await get_result(session, **kwargs)
            return replace(result, response_timestamp=result.response_timestamp + 1)

        monkeypatch.setattr(host.requests, "get_result", conflicting_result)
        assert await flow.advance(session, task_id="t", now_ms=202) == "CONFLICT"
        assert confirmation.unresolved and confirmation.response_recorded_at_ms == 201
        assert confirmation.response_snapshot == saved


@pytest.mark.parametrize("point", ["SCAN1", "SCAN2"])
async def test_scan_does_not_load_action_history_of_all_pending_racks(s5_roller, point):
    from sqlalchemy import event

    host = s5_roller
    await completed_supply(host, count=1)
    reads = []

    def observe(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("SELECT"):
            reads.append((statement, parameters))

    engine = host.factory.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        await host.scan(timestamp=190, point=point)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert not any(
        "JOIN" in sql and "rack_dispatch_action" in sql and "rack_dispatch_job" in sql
        for sql, _ in reads
    )
    # Task discovery before job locks needs the owner ID only. PREPARE is checked at
    # admission, and again for SCAN2 member binding and WORK_PLAN authorization.
    assert sum("sorting_task_requests" in sql and "PREPARE" in params for sql, params in reads) <= (
        1 if point == "SCAN1" else 3
    )


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_repeated_scan_preserves_earlier_assignment(s5_roller):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=2)
    async with host.factory.begin() as session:
        from app.businesses._components.sorting_task.contracts import PlanDelta
        from app.businesses.smt_auto.task_service import AutoTaskService
        from app.integrations.wms_callback import CallbackContext

        d = PlanDelta(
            task_id="t",
            plan_revision=2,
            added_bin_source_racks=[{"rack_id": "R2", "rack_face": ["90"]}],
        )
        ctx = CallbackContext(
            session,
            2,
            "plan2",
            2,
            d.model_dump(mode="json"),
            operation="sorting.task.plan_delta@v1",
        )
        await AutoTaskService(roller=host.roller).accept_task_plan_delta(ctx, d)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    work = await terminal_bin(host, flow)
    assert (await host.result(work.release_command_code)).status_code == 200
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=180
            )
            == "RELEASED"
        )
    await host.scan(timestamp=190, bin_code="A000000001-C")
    async with host.factory.begin() as session:
        rows = (
            await session.execute(
                select(
                    AutoBinWork.plan_revision,
                    AutoBinWork.status,
                    AutoBinWork.production_hold_reason,
                ).where(AutoBinWork.bin_code == "A000000001")
            )
        ).all()
        assert len(rows) == 1, rows


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("withdrawn_rack", ["R", None, "missing"])
async def test_cancel_keeps_registered_completion_and_original_release(s5_roller, withdrawn_rack):
    from app.businesses._components.sorting_task.contracts import Cancel
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.task_service import AutoTaskService
    from app.integrations.wms_callback import CallbackContext

    host = s5_roller
    await completed_supply(host, count=1)
    flow = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    work = await terminal_bin(host, flow)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=200) == "CONFIRMING"
        request = await session.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        operation_id = request.operation_id
        service = AutoTaskService(roller=host.roller, wms=host.requests)
        if withdrawn_rack:
            cancel = Cancel(
                task_id="t",
                cancel_scope="PLAN_MEMBERS",
                bin_source_racks=[
                    dict(
                        plan_revision=1,
                        rack_id=withdrawn_rack,
                        rack_face=["90"],
                    )
                ],
            )
            ctx = CallbackContext(
                session,
                1,
                "withdraw",
                201,
                cancel.model_dump(mode="json"),
                operation="sorting.task.cancel@v1",
            )
            await service.accept_task_cancel(ctx, cancel)

        assert (await session.get(ReliableMessage, request.message_id)).status == "PENDING"
    await complete_result(host, {"result": "COMPLETED", "trace_id": "ack"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=202) == "CONFIRMING"
    assert (await host.result(work.release_command_code)).status_code == 200
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=203
            )
            == "RELEASED"
        )
        states = [await flow.advance(session, task_id="t", now_ms=n) for n in (204, 205, 206)]
        task = await session.get(AutoTask, "t")
        assert states == ["COMPLETED"] * 3
        assert task.status == "COMPLETED" and not task.pending
        confirmations = list(
            await session.scalars(
                select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
            )
        )
        assert [r.operation_id for r in confirmations] == [operation_id]
        assert confirmations[0].response_recorded_at_ms == 202
        assert await flow.retention_basis(session, task, now_ms=207)


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("kind", ["BIN_RELEASE_RESULT", "SCAN2_RELEASE"])
async def test_release_lock_contention_defers_without_waiting(s5_roller, kind):
    import asyncio

    from app.businesses.smt_auto.locking import WorkLineBusy
    from app.businesses.smt_auto.service import SmtAutoService
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=1)
    work = await terminal_bin(
        host, TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
    )
    assert (await host.result(work.release_command_code)).status_code == 200
    svc = SmtAutoService(host.dispatch.capabilities)
    async with host.factory.begin() as holder:
        await holder.get(AutoBinWork, work.id, with_for_update=True)
        with pytest.raises(WorkLineBusy):
            await asyncio.wait_for(
                svc.advance(
                    kind, work.id if kind == "BIN_RELEASE_RESULT" else work.arrival_id, now_ms=250
                ),
                timeout=1.25,
            )


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_unused_target_is_closed_without_physical_arrival(s5_roller):
    from app.businesses._components.sorting_task.material_models import TargetRack
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = s5_roller
    await completed_supply(host, count=0)
    async with host.factory.begin() as session:
        plan = await session.scalar(select(AutoTaskInput))
        target = TargetRack(
            task_id="t",
            plan_input_id=plan.id,
            plan_revision=1,
            rack_id="TARGET",
            rack_face="90",
            rack_array_index=0,
        )
        session.add(target)
        f = TaskFlow(host.requests, roller=host.roller, dispatch=host.dispatch)
        assert await f.advance(session, task_id="t", now_ms=100) == "CONFIRMING"
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        result = await f.advance(session, task_id="t", now_ms=200)
        row = await session.get(TargetRack, target.id)
        assert result == "COMPLETED"
        assert row.arrived_at_ms is None and row.rack_job_id is None
        assert row.completion_basis["kind"] == "UNUSED_TARGET" and not row.pending


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize(
    "in_transit,index,authorized", [(False, 1, False), (True, 4, True), (True, 5, False)]
)
async def test_only_dispatched_batch_members_start_work(s5_roller, in_transit, index, authorized):
    host = s5_roller
    await completed_supply(host, count=6, delivered=False)
    if in_transit:
        async with host.factory.begin() as session:
            table = host.roller.tables["face_work"]
            face_id = await session.scalar(select(table.c.id))
            await host.roller.repository(1).update(
                session,
                "face_work",
                face_id,
                phase="FEED_MOVE",
                step_id="step",
                current_transport_task_id="move",
                current_client_request_id="client",
            )
    item = await host.scan(timestamp=109, bin_code=f"A{index:09}-C")
    async with host.factory.begin() as session:
        from app.businesses.smt_auto.models import AutoOutboundDecisionRound

        plans = list(await session.scalars(select(AutoOutboundDecisionRound.operation)))
        assert plans == (["outbound.bin.work_plan@v1"] if authorized else [])
        if not authorized:
            assert item.production_hold_reason == "UNRESOLVED_BATCH"


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("late", [False, True])
async def test_force_close_drains_prepare_before_archive(s5_roller, late):
    from app.businesses._components.sorting_task.ports import ForceCloseRequest
    from app.businesses._components.sorting_task.request.sorting_task_prepare_v1 import Prepare
    from app.businesses.smt_auto.archive import RETENTION_MS, Archive
    from app.businesses.smt_auto.service import SmtAutoService

    host = s5_roller
    await empty_task(host, revision=0)
    svc = SmtAutoService(host.dispatch.capabilities)
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        task.status = "PREPARING"
        task.business_type = "inbound"
        task.prepare_accepted = False
        task.prepare_accepted_at_ms = None
        op = str(uuid7())
        message = await host.requests.send(
            session, Prepare(task_id="t", workline_code="LINE"), operation_id=op
        )
        req = await session.scalar(select(AutoTaskRequest))
        req.operation_id = op
        req.message_id = message.message_id
        req.unresolved = True
        req.consumed_at_ms = None
        req.response_snapshot = None
    if late:
        store = MessageStore(host.factory, records=history_records)
        (claim,) = await store.claim(1, host.requests.outbox.targets)
    else:
        await complete_result(host, {}, status=202, code="PREPARE_ACCEPTED")
        async with host.factory.begin() as session:
            await svc.advance_prepare(session, task_id="t", now_ms=20)
    async with host.factory.begin() as session:
        await svc.force_close_task(
            session,
            ForceCloseRequest(
                task_id="t", reason="stop", source="test", operator="user", evidence={}
            ),
        )
    await complete_result(host, {"result": "COMPLETED", "trace_id": "ack"})
    await svc.advance("TASK", "t", now_ms=200)
    if late:
        response = HttpResult(
            DeliveryState.HTTP_RESPONSE_COMPLETE,
            None,
            202,
            (),
            json.dumps(
                dict(operation_id=op, code="PREPARE_ACCEPTED", timestamp=30, data={})
            ).encode(),
        )
        verdict = ADAPTERS[DECISIONS_PROTOCOL].classify_response(claim.message, response)
        assert await store.finish(
            claim, AttemptOutcome(MessageStatus.DONE, result=response, verdict=verdict)
        )
        await svc.scan_pending()
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        requests = list(await session.scalars(select(AutoTaskRequest).order_by(AutoTaskRequest.id)))
        assert task.status == "CANCELLED" and task.closed_at_ms
        assert not requests[0].unresolved, [(r.purpose, r.unresolved) for r in requests]
        archive = Archive(svc.task_flow, svc.racks)
        assert not task.pending
        last = max(r.consumed_at_ms for r in requests)
        assert not await archive.clean(
            session, task_id="t", now_ms=last + RETENTION_MS - 1, archive_ticket="proof"
        )
        assert await archive.clean(
            session,
            task_id="t",
            now_ms=last + RETENTION_MS + 10,
            archive_ticket="proof",
        )


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("confirmation_first", [False, True])
async def test_confirmation_arrival_asks_once_and_returns_independently(
    s5_roller, confirmation_first
):
    from app.businesses.smt_auto.models import AutoOutboundDecisionRound
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.task_service import AutoTaskService

    host = s5_roller
    await empty_task(host)
    flow = TaskFlow(
        host.requests, roller=host.roller, dispatch=host.dispatch, work_plans=host.work_plans
    )
    service = AutoTaskService(roller=host.roller, wms=host.requests)
    original = await terminal_bin(host, flow)
    async with host.factory.begin() as session:
        session.add(
            AutoTask(
                task_id="next",
                business_type="outbound",
                work_line_id=1,
                workline_code="LINE",
                issued_operation_id="issued2",
                issued_timestamp=2,
                issued_data={},
                status="QUEUED",
                dispatch_sequence=2,
            )
        )
        assert await flow.advance(session, task_id="t", now_ms=140) == "CONFIRMING"
    assert (await host.result(original.release_command_code)).status_code == 200
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=original.arrival_id, now_ms=150
            )
            == "RELEASED"
        )
    late = await host.scan(timestamp=155, bin_code="A000000002-C")
    await host.scan(timestamp=156, bin_code="A000000002-C")
    async with host.factory.begin() as session:
        plan = (
            await session.scalars(
                select(AutoOutboundDecisionRound).where(
                    AutoOutboundDecisionRound.bin_work_id == late.id
                )
            )
        ).one()
        assert plan.request_data == {"task_id": "t", "bin_code": "A000000002", "scanned_at": 155}
        assert late.release_command_code is None
    await complete_result(host, {"result": "COMPLETED"})
    if confirmation_first:
        async with host.factory.begin() as session:
            assert await flow.advance(session, task_id="t", now_ms=160) == "COMPLETED"
    await complete_result(host, {"result": "NO_WORK"})
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=late.arrival_id, now_ms=170
        )
        assert (
            await flow.start_release(
                session, work_line_id=1, arrival_id=late.arrival_id, now_ms=171
            )
            == "RELEASING"
        )
        work = await session.get(AutoBinWork, late.id)
        command = work.release_command_code
        assert command and work.terminal_basis["kind"] == "NO_WORK"
        assert await flow.advance(session, task_id="t", now_ms=180) == "COMPLETED"
        assert await service.prepare_next(session, work_line_id=1, now_ms=185) == "next"
        assert (
            await flow.retention_basis(session, await session.get(AutoTask, "t"), now_ms=186)
            is None
        )
    assert (await host.result(command)).status_code == 200
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=late.arrival_id, now_ms=190
            )
            == "RELEASED"
        )
        work = await session.get(AutoBinWork, late.id)
        assert work.task_id == "t" and work.status == "COMPLETED" and not work.pending
        task = await session.get(AutoTask, "t")
        assert await flow.retention_basis(session, task, now_ms=191) == task.confirmation_basis
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AutoTaskRequest)
                .where(AutoTaskRequest.purpose == "COMPLETION")
            )
            == 1
        )


async def start_feed_move(host):
    async with host.factory.begin() as session:
        face_id = await session.scalar(select(host.roller.tables["face_work"].c.id))
        await host.roller.repository(1).update(
            session,
            "face_work",
            face_id,
            phase="FEED_MOVE",
            step_id="step",
            current_transport_task_id="move",
            current_client_request_id="client",
        )


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("with_scan1", [False, True])
async def test_authorized_rescan_supersedes_early_observation_once(s5_roller, with_scan1):
    from app.businesses.smt_auto.models import AutoOutboundDecisionRound

    host = s5_roller
    await completed_supply(host, count=1, delivered=False)
    if with_scan1:
        await host.scan(point="SCAN1", timestamp=103, bin_code="A000000001-B")
    early = await host.scan(timestamp=105)
    assert early.production_hold_reason == "UNRESOLVED_BATCH"
    await host.scan(timestamp=106)
    async with host.factory.begin() as session:
        assert not await session.scalar(select(AutoOutboundDecisionRound))
    await start_feed_move(host)
    work = await host.scan(timestamp=110)
    await host.scan(timestamp=111)
    async with host.factory.begin() as session:
        plan = (await session.scalars(select(AutoOutboundDecisionRound))).one()
        assert work.origin_kind == "RACK_BATCH" and plan.bin_work_id == work.id
        assert plan.request_data["scanned_at"] == 110
        old = await session.get(AutoBinWork, early.id)
        if with_scan1:
            assert early.arrival_id in await host.roller.pending_snapshot_ids(
                session, kind="PASSAGE"
            )
        assert old.status == "SUPERSEDED" and old.release_command_code is None
        assert old.exception_basis["superseded_by_arrival_id"] == work.arrival_id
        assert (await host.roller.original_arrival(session, early.arrival_id))["scanned_at"] == 105


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_review_projection_is_task_scoped_and_clears_after_resolution(s5_roller):
    from app.businesses.smt_auto.task_service import AutoTaskService

    host = s5_roller
    await completed_supply(host, count=1, delivered=False)
    service = AutoTaskService()
    early = await host.scan(timestamp=105)
    async with host.factory.begin() as session:
        assert await service.task_review(session, task_id="t") == dict(
            review_required=True, review_reason="UNRESOLVED_BATCH"
        )
        assert await service.task_review(session, task_id="other") == dict(
            review_required=False, review_reason=None
        )
        work = await session.get(AutoBinWork, early.id)
        work.status = "SUPERSEDED"
        await session.flush()
        assert await service.task_review(session, task_id="t") == dict(
            review_required=False, review_reason=None
        )


@pytest.mark.parametrize("closed", [False, True])
async def test_confirmation_arrival_ready_never_grants_pick_after_task_completion(
    s5_roller, closed
):
    from app.businesses.smt_auto.models import AutoOutboundPlate
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.task_service import AutoTaskService

    host = s5_roller
    await empty_task(host)
    flow = TaskFlow(
        host.requests, roller=host.roller, dispatch=host.dispatch, work_plans=host.work_plans
    )
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "CONFIRMING"
    work = await host.scan(timestamp=110)
    decision = (
        {"result": "COMPLETED"}
        if closed
        else {"result": "BUSINESS_IN_PROGRESS", "retry_after_ms": 1000}
    )
    await complete_result(host, decision)
    await complete_result(
        host,
        dict(
            result="READY",
            cell_id="C1",
            cell_index=1,
            bin_type=8,
            reel_layer=2,
            reel_thickness=15.3,
            size_inch=7,
            reel_diameter=179,
        ),
    )
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=130
        )
        assert await session.scalar(select(AutoOutboundPlate)) is None
        assert await flow.advance(session, task_id="t", now_ms=135) == decision["result"]
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=136
        )
        plate = await session.scalar(select(AutoOutboundPlate))
        if closed:
            assert plate is None
            assert (await AutoTaskService().task_review(session, task_id="t"))[
                "review_reason"
            ] == "UNEXPECTED_RETURN_READY"
            assert (
                await flow.start_release(
                    session, work_line_id=1, arrival_id=work.arrival_id, now_ms=140
                )
                == "WAITING"
            )
        else:
            assert plate is not None and plate.bin_work_id == work.id


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_out_of_order_scan_after_another_bin_cannot_start_work(s5_roller):
    from app.businesses.smt_auto.models import AutoOutboundDecisionRound
    from app.integrations.ecs_callback import get_event
    from app.models import CallbackReceipt

    host = s5_roller
    await completed_supply(host, count=2, delivered=False)
    early = await host.scan(timestamp=105)
    await host.scan(timestamp=106, bin_code="A000000002-C")
    await start_feed_move(host)
    await host.scan(timestamp=104)
    async with host.factory() as session:
        original = await session.get(AutoBinWork, early.id)
        member = await session.get(AutoBinWork, early.exception_basis["pending_member_id"])
        assert original.status == "REVIEW" and member.arrival_id is None
        assert await session.scalar(select(AutoOutboundDecisionRound)) is None
        ids = await session.scalars(
            select(CallbackReceipt.receipt_id).where(CallbackReceipt.operation == "ecs.event")
        )
        events = [(await get_event(session, event_id=key)).record for key in ids]
        arrivals = {e.envelope["timestamp"]: e.application_ref.subject_id for e in events}
        assert arrivals[104] == arrivals[105] == early.arrival_id != arrivals[106]
        passage = host.roller.tables["bin_passage"]
        assert await session.scalar(select(func.count()).select_from(passage)) == 2
    valid = await host.scan(timestamp=110)
    async with host.factory() as session:
        plan = (await session.scalars(select(AutoOutboundDecisionRound))).one()
        assert plan.bin_work_id == valid.id == member.id
        assert plan.request_data["scanned_at"] == 110
        assert (await session.get(AutoBinWork, early.id)).status == "SUPERSEDED"


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("scenario", ["unfed", "in_flight", "unknown_bin"])
async def test_withdrawal_only_resolves_unique_unfed_early_scan(s5_roller, scenario):
    from app.businesses._components.sorting_task.contracts import Cancel
    from app.businesses.smt_auto.service import SmtAutoService
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.task_service import AutoTaskService
    from app.integrations.wms_callback import CallbackContext

    host = s5_roller
    await completed_supply(host, count=1, delivered=False)
    await host.scan(point="SCAN1", timestamp=103, bin_code="A000000001-B")
    early = await host.scan(
        timestamp=105, bin_code="A000000002-C" if scenario == "unknown_bin" else "A000000001-C"
    )
    if scenario == "in_flight":
        await start_feed_move(host)
    service = AutoTaskService(roller=host.roller, wms=host.requests)
    flow = TaskFlow(
        host.requests, roller=host.roller, dispatch=host.dispatch, work_plans=host.work_plans
    )
    async with host.factory.begin() as session:
        cancel = Cancel(
            task_id="t",
            cancel_scope="PLAN_MEMBERS",
            bin_source_racks=[dict(plan_revision=1, rack_id="R", rack_face=["90"])],
        )
        ctx = CallbackContext(
            session,
            1,
            "cancel",
            120,
            cancel.model_dump(mode="json"),
            operation="sorting.task.cancel@v1",
        )
        await service.accept_task_cancel(ctx, cancel)
        face_id = await session.scalar(select(host.roller.tables["face_work"].c.id))
    worker = SmtAutoService(host.dispatch.capabilities)
    worker.roller = host.roller
    if scenario == "in_flight":
        async with host.factory.begin() as session:
            assert await flow.advance(session, task_id="t", now_ms=135) == "WAITING"
            assert (await session.get(AutoBinWork, early.id)).status == "REVIEW"
        return
    assert await worker.advance("FACE", face_id, now_ms=140) == "CLOSED"
    if scenario == "unknown_bin":
        async with host.factory.begin() as session:
            assert await flow.advance(session, task_id="t", now_ms=150) == "WAITING"
            assert (await session.get(AutoBinWork, early.id)).status == "REVIEW"
        return
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=150) == "CONFIRMING"
        observation = await session.get(AutoBinWork, early.id)
        assert observation.status == "SUPERSEDED" and observation.release_command_code is None
        assert (
            observation.exception_basis["pending_member_id"]
            == early.exception_basis["pending_member_id"]
        )
        member = await session.get(AutoBinWork, observation.exception_basis["pending_member_id"])
        assert member.status == "CANCELLED" and member.arrival_id is None
        assert (
            observation.exception_basis["withdrawn_by_input_id"] == member.cancel_basis["input_id"]
        )
        assert early.arrival_id in await host.roller.pending_snapshot_ids(session, kind="PASSAGE")
        assert (await host.roller.original_arrival(session, early.arrival_id))["scanned_at"] == 105
        session.add(
            AutoTask(
                task_id="next",
                business_type="outbound",
                work_line_id=1,
                workline_code="LINE",
                issued_operation_id="issued2",
                issued_timestamp=2,
                issued_data={},
                status="QUEUED",
                dispatch_sequence=2,
            )
        )
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=190) == "COMPLETED"
        assert await service.prepare_next(session, work_line_id=1, now_ms=200) == "next"


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("interleaved", [False, True])
@pytest.mark.parametrize("repeat", [False, True])
async def test_rescan_must_follow_latest_unauthorized_observation(s5_roller, interleaved, repeat):
    from app.businesses.smt_auto.models import SortingDecisionRound
    from app.integrations.ecs_callback import get_event
    from app.models import CallbackReceipt

    host = s5_roller
    await completed_supply(host, count=2, delivered=False)
    early = await host.scan(timestamp=105)
    if interleaved:
        await host.scan(timestamp=106, bin_code="A000000002-C")
    if repeat:
        await host.scan(timestamp=110)
        await host.scan(timestamp=107)
    async with host.factory() as session:
        assert await session.scalar(select(SortingDecisionRound)) is None
        ids = await session.scalars(
            select(CallbackReceipt.receipt_id).where(CallbackReceipt.operation == "ecs.event")
        )
        events = [(await get_event(session, event_id=key)).record for key in ids]
        arrivals = {e.envelope["timestamp"]: e.application_ref.subject_id for e in events}
        if repeat:
            assert arrivals[110] == arrivals[107] == early.arrival_id
        reviews = await session.scalars(
            select(AutoBinWork).where(
                AutoBinWork.bin_code == early.bin_code, AutoBinWork.status == "REVIEW"
            )
        )
        assert reviews.one().scanned_at == 105

    await start_feed_move(host)
    await host.scan(timestamp=108)
    async with host.factory() as session:
        if repeat:
            assert await session.scalar(select(SortingDecisionRound)) is None
    await host.scan(timestamp=115)
    async with host.factory() as session:
        plan = (await session.scalars(select(SortingDecisionRound))).one()
        assert plan.bin_work_id == early.exception_basis["pending_member_id"]
        assert plan.request_data["scanned_at"] == (115 if repeat else 108)
        assert (await session.get(AutoBinWork, early.id)).status == "SUPERSEDED"


async def withdraw_supply_after_feed(host, service, *, delivered):
    from app.businesses._components.sorting_task.contracts import Cancel
    from app.integrations.wms_callback import CallbackContext

    # Recover the original feed cursor independently of the later withdrawal.
    repo = host.roller.repository(1)
    async with host.factory.begin() as session:
        face_id = await session.scalar(select(host.roller.tables["face_work"].c.id))
        await repo.update(
            session,
            "face_work",
            face_id,
            phase="RETURN_WINDOW" if delivered == 5 else "WAIT_FEED_DECISION",
            feed_cursor=delivered,
            step_id=None,
            current_transport_task_id=None,
            current_client_request_id=None,
        )
        if delivered == 5:
            await repo.close(session, "face_work", face_id, "COMPLETED")
    async with host.factory.begin() as session:
        cancel = Cancel(
            task_id="t",
            cancel_scope="PLAN_MEMBERS",
            bin_source_racks=[dict(plan_revision=1, rack_id="R", rack_face=["90"])],
        )
        ctx = CallbackContext(
            session,
            1,
            "cancel",
            120,
            cancel.model_dump(mode="json"),
            operation="sorting.task.cancel@v1",
        )
        await service.accept_task_cancel(ctx, cancel)
        if delivered < 5:
            await repo.close(session, "face_work", face_id, "COMPLETED")


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("interleaved", [False, True])
@pytest.mark.parametrize("scenario", ["normal", "early", "missing_proof"])
async def test_delivered_withdrawn_bin_rescan_checks_original_withdrawal(
    s5_roller, scenario, interleaved
):
    from app.businesses.smt_auto.models import SortingDecisionRound
    from app.businesses.smt_auto.task_flow import TaskFlow
    from app.businesses.smt_auto.task_service import AutoTaskService

    host = s5_roller
    await completed_supply(host, count=5, delivered=False)
    await start_feed_move(host)
    code = "A000000005-C"
    early_scan = scenario != "normal"
    if early_scan:
        early = await host.scan(timestamp=105, bin_code=code)
        assert early.production_hold_reason == "UNRESOLVED_BATCH"
    service = AutoTaskService(roller=host.roller, wms=host.requests)
    flow = TaskFlow(
        host.requests, roller=host.roller, dispatch=host.dispatch, work_plans=host.work_plans
    )
    await withdraw_supply_after_feed(host, service, delivered=5)
    if scenario == "missing_proof":
        async with host.factory.begin() as session:
            member = await session.get(AutoBinWork, early.exception_basis["pending_member_id"])
            member.cancel_basis = None
    if interleaved:
        await host.scan(timestamp=189, bin_code="A000000002-C")
    if early_scan:
        await host.scan(timestamp=104, bin_code=code)
        async with host.factory() as session:
            assert (await session.get(AutoBinWork, early.id)).status == "REVIEW"
            member = await session.get(AutoBinWork, early.exception_basis["pending_member_id"])
            assert member.arrival_id is None
    await host.scan(timestamp=190, bin_code=code)
    await host.scan(timestamp=195, bin_code=code)
    async with host.factory.begin() as session:
        assert await session.scalar(select(SortingDecisionRound)) is None
        if scenario == "missing_proof":
            assert await flow.advance(session, task_id="t", now_ms=210) == "WAITING"
            assert (await session.get(AutoBinWork, early.id)).status == "REVIEW"
            passage = host.roller.tables["bin_passage"]
            rows = await session.scalars(
                select(passage.c.id).where(passage.c.bin_code == "A000000005")
            )
            assert rows.all() == [early.arrival_id]
            return
        assert await flow.advance(session, task_id="t", now_ms=210) == "CONFIRMING"
        member = (
            await session.scalars(
                select(AutoBinWork).where(
                    AutoBinWork.bin_code == "A000000005", AutoBinWork.origin_kind == "RACK_BATCH"
                )
            )
        ).one()
        assert member.status == "CANCELLED" and not member.pending
        assert member.scanned_at == 190 and member.release_command_code is None
        if early_scan:
            observation = await session.get(AutoBinWork, early.id)
            assert observation.status == "SUPERSEDED"
            assert observation.exception_basis["superseded_by_arrival_id"] == member.arrival_id
        session.add(
            AutoTask(
                task_id="next",
                business_type="outbound",
                work_line_id=1,
                workline_code="LINE",
                issued_operation_id="issued2",
                issued_timestamp=2,
                issued_data={},
                status="QUEUED",
                dispatch_sequence=2,
            )
        )
    await complete_result(host, {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=220) == "COMPLETED"
        assert await service.prepare_next(session, work_line_id=1, now_ms=230) == "next"


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_early_scan_cannot_absorb_new_authorized_revision(s5_roller):
    from app.businesses._components.bin_roller.ports import SourceFaceRef
    from app.businesses._components.bin_roller.request.bin_inbound_batch_v1 import InboundBatch
    from app.businesses._components.sorting_task.contracts import PlanDelta
    from app.businesses.smt_auto.task_service import AutoTaskService
    from app.integrations.wms_callback import CallbackContext

    host = s5_roller
    await completed_supply(host, count=5, delivered=False)
    await start_feed_move(host)
    early = await host.scan(timestamp=105, bin_code="A000000005-C")
    face = host.roller.tables["face_work"]
    repo = host.roller.repository(1)
    service = AutoTaskService(roller=host.roller, wms=host.requests)
    await withdraw_supply_after_feed(host, service, delivered=4)
    operation_id = str(uuid7())
    async with host.factory.begin() as session:
        plan = PlanDelta(
            task_id="t",
            plan_revision=2,
            added_bin_source_racks=[dict(rack_id="R2", rack_face=["90"])],
        )
        ctx = CallbackContext(
            session,
            2,
            "plan2",
            125,
            plan.model_dump(mode="json"),
            operation="sorting.task.plan_delta@v1",
        )
        await service.accept_task_plan_delta(ctx, plan)
        message = await host.requests.send(
            session,
            InboundBatch(task_id="t", rack_id="R2", rack_face="90"),
            operation_id=operation_id,
        )
        other = await session.scalar(select(face.c.id).where(face.c.plan_revision == 2))
        await repo.update(
            session,
            "face_work",
            other,
            phase="RETURN_WINDOW",
            feed_cursor=1,
            feed_operation_id=operation_id,
            feed_message_id=message.message_id,
        )
    bins = [
        dict(
            bin_code="A000000005",
            source_locator=dict(type="RACK_BIN_SLOT", rack_id="R2", rack_face="90", slot_id="S1"),
        )
    ]
    await complete_result(host, dict(result="READY", bins=bins))
    async with host.factory.begin() as session:
        assert await host.roller.production.accept_inbound_batch(
            session,
            task_id="t",
            work_line_id=1,
            source=SourceFaceRef(2, "R2", "90"),
            operation_id=operation_id,
            members=bins,
        )
    work = await host.scan(timestamp=140, bin_code="A000000005-C")
    assert work and work.plan_revision == 2 and work.status == "AT_SCAN2"
    async with host.factory() as session:
        original = await session.get(AutoBinWork, early.exception_basis["pending_member_id"])
        assert original.status == "CANCELLED" and original.arrival_id is None
        assert (await session.get(AutoBinWork, early.id)).status == "REVIEW"
