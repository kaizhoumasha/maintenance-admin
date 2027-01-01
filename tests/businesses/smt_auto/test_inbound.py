"""Normal inbound consumes actual ECS results and actual WMS outbox responses."""

import importlib
import json
import sys
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.businesses.smt_auto.models import (
    AutoBinWork,
    AutoInboundDecisionRound,
    AutoInboundPlate,
    AutoInboundSourceMember,
    AutoTask,
    AutoTaskInput,
)
from app.businesses.smt_auto.rack_ports import AutoRackPorts, RackAuthorization
from app.http_client import DeliveryState, HttpResult
from app.integrations import history as history_records
from app.integrations.ecs_command import compile_commands
from app.integrations.ecs_command.result import receive_ecs_result
from app.integrations.ecs_command.service import CommandOwner
from app.integrations.wms_request import ADAPTERS, FACTS_PROTOCOL
from app.models import (
    Device,
    DeviceRoute,
    EcsCommand,
    ReliableMessage,
    WorkLine,
    WorkLinePosition,
)
from app.reliable.config import TargetConfig
from app.reliable.store import AttemptOutcome, MessageStore
from app.reliable.types import MessageStatus
from app.services.device_bindings import resolve_binding
from tests.businesses.rack_dispatch import apply_outcome, origin


@pytest.fixture(params=[("ARM02", "ARM01"), ("ARM04", "ARM03")])
async def inbound_host(s5_roller, request, monkeypatch):
    host = s5_roller
    rack_arm, bin_arm = request.param[:2]
    for name in (
        "putaway_material_decide_v1",
        "putaway_material_movement_report_v1",
        "putaway_source_empty_decide_v1",
    ):
        module = f"app.businesses.smt_auto.request.{name}"
        if module in sys.modules:
            importlib.reload(sys.modules[module])
        else:
            importlib.import_module(module)
    from app.businesses.smt_auto.ecs_command import PickAndPut

    if "app.businesses.smt_auto.inbound" in sys.modules:
        importlib.reload(sys.modules["app.businesses.smt_auto.inbound"])
    from app.businesses.smt_auto.inbound import Inbound, PhysicalSettings

    ecs = host.roller.capabilities.ecs
    from app.businesses import catalog
    from app.businesses.smt_auto.definition import DEFINITION
    from app.integrations.wms_callback import registry as callbacks

    monkeypatch.setattr(callbacks, "_registry", {})
    from app.businesses._components.rack_dispatch.composition import COMPONENT as RACK_COMPONENT
    from app.businesses._components.sorting_task.composition import COMPONENT

    host.entry.COMPONENTS = (*host.entry.COMPONENTS, RACK_COMPONENT)
    original_rack_modules = {
        name: dict(sys.modules[name].__dict__) if name in sys.modules else None
        for name in RACK_COMPONENT.entry_modules
    }
    for module in RACK_COMPONENT.entry_modules:
        if module in sys.modules:
            importlib.reload(sys.modules[module])
        else:
            importlib.import_module(module)
    for module in COMPONENT.entry_modules:
        if ".request." not in module:
            if module in sys.modules:
                importlib.reload(sys.modules[module])
            else:
                importlib.import_module(module)

    host.entry.DEFINITION = replace(
        DEFINITION,
        initial_entries=tuple(e for e in DEFINITION.initial_entries if e.kind == "wms_callback"),
    )
    host.entry.COMMANDS = (PickAndPut,)
    host.entry.PROGRESSION = "scan_pending"
    name = "app.businesses.smt_auto.callback.putaway_source_rack_exhausted_v1"
    host.entry.ENTRY_MODULES = (*host.entry.ENTRY_MODULES, name)
    if name in sys.modules:
        importlib.reload(sys.modules[name])
    else:
        importlib.import_module(name)
    catalog.validate_business_contracts()
    _, annexes = compile_commands(PickAndPut)
    ecs.annexes.update(annexes)
    host.requests.outbox.targets["facts"] = TargetConfig(
        "facts", "http://example.test", FACTS_PROTOCOL
    )
    async with host.factory.begin() as session:
        old_work = await session.scalar(select(AutoBinWork))
        await session.delete(old_work)
        await session.flush()
        task = await session.get(AutoTask, "t")
        task.business_type, task.plan_revision = "inbound", 1
        line = await session.get(WorkLine, 1)
        line.version = 1
        line.device_bindings = {"RACK_ARM": rack_arm, "BIN_ARM": bin_arm, "SCAN2": "SCAN2"}
        line.position_bindings = {"INBOUND_LEFT": "P", "INBOUND_RIGHT": "Q"}
        session.add(WorkLinePosition(work_line_id=1, position_code="P", capacity=None))
        session.add(WorkLinePosition(work_line_id=1, position_code="Q", capacity=None))
        for index, code in enumerate((rack_arm, bin_arm, "SCAN2"), start=1):
            route_id = f"r{index}"
            session.add(DeviceRoute(id=route_id, device_code=code, ecs_origin="http://ecs.test"))
            await session.flush()
            session.add(
                Device(
                    id=index,
                    device_code=code,
                    display_name=code,
                    work_line_id=1,
                    current_route_id=route_id,
                    version=1,
                )
            )
        plan = AutoTaskInput(
            task_id="t",
            operation="sorting.task.plan_delta@v1",
            operation_id="plan",
            request_timestamp=1,
            first_received_at_ms=1,
            effective_digest="d",
            contract_version="v1",
            disposition="APPLIED",
            applied_plan_revision=1,
            effective_request={"added_source_racks": [{"rack_id": "rack"}, {"rack_id": "other"}]},
        )
        session.add(plan)
        await session.flush()
        for index, (rack_id, point) in enumerate((("rack", "P"), ("other", "Q"))):
            member = AutoInboundSourceMember(
                task_id="t",
                plan_input_id=plan.id,
                plan_revision=1,
                rack_id=rack_id,
                rack_array_index=index,
            )
            session.add(member)
            await session.flush()
            if len(request.param) > 2:
                continue
            binding = await resolve_binding(session, rack_arm)
            auth = RackAuthorization("INBOUND_MEMBER", member.id)
            job_origin = replace(
                origin("AUTO_INBOUND_SOURCE"),
                work_line_id=1,
                task_id="t",
                source_ref=auth.source_ref,
                initial_face=None,
                rack_id=rack_id,
                point=point,
                resources=asdict(binding),
            )
            ports = AutoRackPorts(host.dispatch)
            job = await ports.register(
                session, job_origin, authorization=auth, original_binding=binding
            )
            assert job
            action = await ports.prepare(
                session,
                job_id=job,
                kind="ENTER",
                authorization=auth,
                face=None,
                original_binding=binding,
            )
            progress = await host.dispatch.progress(session, job_id=job)
            await apply_outcome(
                session, progress.actions[-1], "SUCCEEDED", point=point, rack_id=rack_id
            )
            await ports.advance(session, job_id=job, now_ms=10)
            assert action
    work = await host.scan()
    host.work_id = work.id
    line_settings = PhysicalSettings(
        work_line_id=1,
        work_line_version=1,
        source_locations=(("P", "STATION_A"), ("Q", "STATION_B")),
    )
    host.inbound = Inbound(
        host.requests,
        ecs,
        host.dispatch,
        host.roller,
        settings=PhysicalSettings(
            line_settings.work_line_id,
            line_settings.work_line_version,
            line_settings.source_locations,
        ),
    )
    host.ecs = ecs

    pending_claims = []

    async def settle(operation, data, code="DECIDED"):
        store = MessageStore(host.factory, records=history_records)
        pending_claims.extend(await store.claim(100, host.requests.outbox.targets))
        claims = pending_claims
        matching = [c for c in claims if c.message.operation == operation]
        assert len(matching) == 1
        claim = matching[0]
        pending_claims.remove(claim)
        response = HttpResult(
            DeliveryState.HTTP_RESPONSE_COMPLETE,
            None,
            200,
            (),
            json.dumps(
                dict(operation_id=claim.message.operation_id, code=code, timestamp=100, data=data)
            ).encode(),
        )
        protocol = "wms-facts" if code == "RECORDED" else "wms-decisions"
        verdict = ADAPTERS[protocol].classify_response(claim.message, response)
        assert await store.finish(
            claim, AttemptOutcome(MessageStatus.DONE, result=response, verdict=verdict)
        )

    async def result(
        code, *, scan=False, status="SUCCESS", empty=False, error_code="STOPPED", **extra
    ):
        store = MessageStore(
            host.factory, lifecycles=ecs.outbox.lifecycles, records=history_records
        )
        for claim in await store.claim(100, ecs.outbox.targets):
            assert await store.before_send(claim, ecs.outbox.targets["ecs"])
        async with host.factory.begin() as session:
            view = await ecs.get_command(session, owner=CommandOwner("smt_auto"), command_code=code)
            data = dict(actual_qty=1, pick_and_put_result="PUT_FINISHED")
            if empty:
                data = dict(
                    actual_qty=0, pick_and_put_result="PICK_EMPTY" if empty is True else empty
                )
            if scan:
                data.update(barcode="原始料盘," * 60, scanned_at=88, thickness_mm=20)
            body = dict(
                command_code=code,
                device_code=view.device_code,
                result=status,
                finish_time=99,
                data=data | extra,
            )
            if status == "FAILED":
                body["error_detail"] = dict(code=error_code, msg="stopped")
            return await receive_ecs_result(session, json.dumps(body).encode(), ecs)

    async def platform_scan(
        command_code, barcode="原始料盘," * 60, timestamp=88, revision=1, thickness_mm=20
    ):
        async with host.factory.begin() as session:
            ctx = SimpleNamespace(
                session=session,
                work_line_id=1,
                timestamp=timestamp,
                receipt_id=revision,
                note=lambda reason: None,
            )
            payload = SimpleNamespace(
                previous_command_code=command_code,
                barcode=barcode,
                thickness_mm=thickness_mm,
                scan_revision=revision,
            )
            return await host.inbound.accept_platform_scan(ctx, payload)

    host.settle, host.arm_result, host.platform_scan = settle, result, platform_scan
    yield host
    for name, namespace in original_rack_modules.items():
        if namespace is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name].__dict__.clear()
            sys.modules[name].__dict__.update(namespace)


@pytest.mark.parametrize("put_failed", [False, True])
@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_one_normal_plate_original_public_physical_report_chain(inbound_host, put_failed):
    host = inbound_host
    source = dict(
        rack_id="rack",
        location_code="P",
        bin_code="SOURCE",
        bin_location="B",
        cell_id="CELL",
        bin_type="TYPE-A",
        cell_index=1,
        reel_layer=1,
        reel_thickness=20,
        size_inch=15,
        reel_diameter=381,
        reel_totalthickness=20,
    )
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=20
        )
    await host.settle("putaway.work_plan@v1", dict(result="READY", source=source))
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=30
        )
        plate = await session.scalar(select(AutoInboundPlate))
        assert plate
        plate_id = plate.id
        await host.inbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=40)
        assert plate.pick_command_code
        pick_code = plate.pick_command_code
        command = await session.scalar(
            select(EcsCommand).where(
                EcsCommand.command_code == pick_code,
            )
        )
        raw = json.loads(command.request_wire)
        assert raw["params"]["source"]["reel_diameter"] == 15
        assert raw["params"]["source"]["bin_type"] == "TYPE-A"
        assert plate.source_params["reel_diameter"] == 381
        assert json.loads(command.request_wire)["timeout"] == 0
    assert (await host.arm_result(pick_code)).status_code == 200
    assert await host.platform_scan(pick_code, thickness_mm=18.5)
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=50)
        assert plate.scanned_at_ms == 88
        assert plate.barcode == "原始料盘," * 60
        decision = await session.scalar(
            select(AutoInboundDecisionRound).where(
                AutoInboundDecisionRound.plate_id == plate_id,
                AutoInboundDecisionRound.purpose == "MATERIAL_DECIDE",
            )
        )
        assert decision is not None
        assert decision.request_data["thickness_mm"] == 18.5
        assert not await host.inbound.closed(session, plate)
    target = dict(
        bin_code="A000000001",
        cell_id="DEST",
        bin_type=9,
        cell_index=2,
        reel_layer=0,
        reel_thickness=20,
        size_inch=13,
        reel_diameter=330.2,
        reel_totalthickness=0,
    )
    decision = dict(result="ACCEPT", target=target, detailMessage="OK")
    await host.settle("putaway.material.decide@v1", decision)
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=60)
        assert plate.put_command_code, {
            "target_snapshot": plate.target_snapshot,
            "final_decision_round_id": plate.final_decision_round_id,
            "pending": plate.pending,
        }
        put_code = plate.put_command_code
        command = await session.scalar(
            select(EcsCommand).where(
                EcsCommand.command_code == put_code,
            )
        )
        raw = json.loads(command.request_wire)
        assert raw["timeout"] == 0
        assert raw["params"]["target"]["reel_layer"] == 0
        assert raw["params"]["target"]["reel_totalthickness"] == 0
        assert raw["params"]["target"]["bin_type"] == "9"
        assert raw["params"]["target"]["reel_diameter"] == 13
        assert plate.target_snapshot["target"]["reel_diameter"] == 330.2
    assert await host.platform_scan(
        pick_code, barcode="后续条码,Q2000,MCL21X106KOQNNNE", timestamp=89, revision=2
    )
    async with host.factory.begin() as session:
        plate = await session.get(AutoInboundPlate, plate_id)
        assert plate.barcode == "原始料盘," * 60
    assert (
        await host.arm_result(put_code, status="FAILED" if put_failed else "SUCCESS")
    ).status_code == 200
    if put_failed:
        async with host.factory.begin() as session:
            plate = await host.inbound.advance(
                session, work_line_id=1, plate_id=plate_id, now_ms=70
            )
            assert plate.report_message_id is None
            assert plate.put_state == plate.execution_state == "FAILED"
            assert plate.physical_failure_basis["command_code"] == put_code
            assert plate.pending
            assert not await host.inbound.closed(session, plate)
        return
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=70)
        assert plate.report_data["occurred_at"] == 99
        assert not await host.inbound.closed(session, plate)
    await host.settle("putaway.material.movement_report@v1", {}, "RECORDED")
    async with host.factory.begin() as session:
        plate = await host.inbound.advance_report(session, plate_id=plate_id, now_ms=80)
        assert await host.inbound.closed(session, plate)
        work = await session.get(AutoBinWork, host.work_id)
        assert plate.business_status == "COMPLETED" and plate.report_state == "RECORDED"
        assert await host.inbound.bin_closed(session, work)
        for now in (81, 90):
            await host.inbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=now)
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 2
        assert await session.scalar(select(func.count()).select_from(ReliableMessage)) == 7
        from app.businesses.smt_auto.task_flow import TaskFlow

        flow = TaskFlow(
            host.requests, roller=host.roller, dispatch=host.dispatch, inbound=host.inbound
        )
        assert (
            await flow.release_bin(session, work_line_id=1, arrival_id=work.arrival_id, now_ms=120)
            == "RELEASING"
        )
        release_code = work.release_command_code
    assert (await host.result(release_code)).status_code == 200
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        assert (
            await flow.release_bin(session, work_line_id=1, arrival_id=work.arrival_id, now_ms=110)
            == "RELEASED"
        )
        assert not await flow.original_inprocess(session, work_line_id=1, bin_code=work.bin_code)
        # Active rack membership remains an independent task obligation.
        assert (await session.get(AutoTask, "t")).status == "EXECUTING"
        assert await flow.advance(session, task_id="t", now_ms=111) == "WAITING"
        from app.businesses.smt_auto.inbound_contracts import RackExhausted
        from app.integrations.wms_callback import CallbackContext

        for member in await session.scalars(select(AutoInboundSourceMember)):
            progress = await host.dispatch.progress(session, job_id=member.rack_job_id)
            action = next(a for a in progress.actions if a.id == member.preparation_action_id)
            ctx = CallbackContext(
                session,
                1,
                f"exhaust-{member.id}",
                112,
                {},
                operation="putaway.source.rack_exhausted@v1",
            )
            await host.inbound.accept_source_rack_exhausted(
                ctx,
                RackExhausted(
                    task_id="t", rack_id=member.rack_id, transport_task_id=action.transport_task_id
                ),
            )
        assert await flow.advance(session, task_id="t", now_ms=113) == "CONFIRMING"
    await host.settle("sorting.task.completion_confirm@v1", {"result": "COMPLETED"})
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=114) == "COMPLETED"
        task = await session.get(AutoTask, "t")
        assert await flow.retention_basis(session, task, now_ms=115) == task.confirmation_basis
        from app.businesses.smt_auto.archive import RETENTION_MS, Archive
        from tests.businesses.rack_dispatch import respond

        ports = AutoRackPorts(host.dispatch, inbound=host.inbound)
        archive = Archive(flow, ports)
        member = await session.scalar(
            select(AutoInboundSourceMember).where(AutoInboundSourceMember.rack_id == "rack")
        )
        job_id = member.rack_job_id
        progress = await ports.advance(session, job_id=job_id, now_ms=116)
        original = progress.actions[-1]
        assert original.kind == "DEPARTURE_DECIDE"
        assert member.status == "COMPLETED" and member.arrival_state == "ARRIVED"
        assert member.departure_state == "WAITING" and member.departure_result_ref is None
        assert not await archive.clean(
            session,
            task_id=task.task_id,
            archive_ticket="backup-verified",
            now_ms=114 + RETENTION_MS,
        )
        assert not task.details_cleaned
        assert await session.scalar(select(func.count()).select_from(AutoInboundPlate)) == 1
        assert (await ports.facts(session, job_id=job_id))[0].state == "NONE"
        await respond(
            session,
            original.decision_operation_id,
            200,
            "DECIDED",
            dict(result="READY", rack_destination=dict(type="ZONE", location_code="Z")),
        )
        after_archive = 115 + RETENTION_MS
        progress = await ports.advance(session, job_id=job_id, now_ms=after_archive)
        departure = progress.actions[-1]
        assert departure.kind == "DEPART"
        await respond(
            session,
            departure.submit_operation_id,
            202,
            "RECEIVED",
            dict(transport_task_id=departure.transport_task_id),
        )
        assert (
            await ports.advance(session, job_id=job_id, now_ms=after_archive)
        ).state == "COMPLETED"


def ready_source():
    return dict(
        rack_id="rack",
        location_code="P",
        bin_code="SOURCE",
        bin_location="B",
        cell_id="CELL",
        bin_type=3,
        cell_index=1,
        reel_layer=1,
        reel_thickness=20,
        size_inch=15,
        reel_diameter=15,
        reel_totalthickness=20,
    )


@pytest.fixture
async def ready_inbound(inbound_host):
    host = inbound_host
    source = ready_source()
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=20
        )
    await host.settle("putaway.work_plan@v1", dict(result="READY", source=source))
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=30
        )
        plate = await session.scalar(select(AutoInboundPlate))
        host.plate_id = plate.id
    return host


@pytest.mark.parametrize("invalid", ["binding", "withdrawn", "original_job", "arrival"])
async def test_pick_requires_original_source_binding_and_arrival(ready_inbound, invalid):
    host = ready_inbound
    async with host.factory.begin() as session:
        plate = await session.get(AutoInboundPlate, host.plate_id)
        if invalid == "binding":
            line = await session.get(WorkLine, 1)
            line.version += 1
        elif invalid == "withdrawn":
            member = await session.scalar(select(AutoInboundSourceMember))
            member.withdrawn_at_ms = 31
        elif invalid == "original_job":
            plate.source_rack_job_id = "different-original"
        else:
            passage = host.roller.tables["bin_passage"]
            await session.execute(
                passage.update()
                .where(passage.c.id == (await session.get(AutoBinWork, host.work_id)).arrival_id)
                .values(release_command_code="original-release-already-started")
            )
        await host.inbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=40)
        assert plate.pick_command_code is None
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 0


async def decide_exhaustion(host, *, consume=True, detail_message=None):
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
        pick_code = plate.pick_command_code
    await host.arm_result(pick_code, scan=True)
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=50)
    target = dict(
        bin_code="A000000001",
        cell_id="DEST",
        bin_type=3,
        cell_index=1,
        reel_layer=0,
        reel_thickness=20,
        size_inch=15,
        reel_diameter=15,
        reel_totalthickness=0,
    )
    decision = dict(
        result="ACCEPT",
        target=target,
        source_rack_exhausted=True,
        trace_id="trace-exhausted",
        diagnostic={"peer": True},
    )
    if detail_message is not None:
        decision["detailMessage"] = detail_message
    await host.settle("putaway.material.decide@v1", decision)
    if consume:
        async with host.factory.begin() as session:
            plate = await host.inbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=60
            )
            assert plate.put_command_code


async def add_bin_work(host, session, arrival):
    session.add(
        AutoBinWork(
            work_line_id=1,
            arrival_id=arrival,
            device_code="SCAN2",
            raw_bin_code=f"{arrival}-C",
            bin_code=arrival,
            scanned_at=61,
            task_id="t",
            business_type="inbound",
            association="TASK",
        )
    )
    await session.flush()
    return await host.work_plans.start_bin(session, work_line_id=1, arrival_id=arrival, now_ms=70)


async def test_exhausted_original_source_is_removed_from_later_work_plan(ready_inbound):
    host = ready_inbound
    await decide_exhaustion(host)
    async with host.factory.begin() as session:
        later = await add_bin_work(host, session, "later")
        assert later.request_data["source_racks"] == [{"rack_id": "other", "location_code": "Q"}]
        plate = await session.get(AutoInboundPlate, host.plate_id)
        demand, handoff = await AutoRackPorts(host.dispatch, inbound=host.inbound).facts(
            session, job_id=plate.source_rack_job_id
        )
        assert demand.state == "NONE"
        assert handoff.state == "CLEAR"
        assert not await host.inbound.closed(session, plate)


async def test_inbound_work_plan_wait_refreshes_only_source_scope(inbound_host):
    host = inbound_host
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        arrival_id = work.arrival_id
        first = await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=arrival_id, now_ms=20
        )
        original = first.request_data
    await host.settle("putaway.work_plan@v1", {"result": "WAIT", "retry_after_ms": 10})
    async with host.factory.begin() as session:
        first = await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=arrival_id, now_ms=30
        )
        member = await session.scalar(
            select(AutoInboundSourceMember).where(AutoInboundSourceMember.rack_id == "other")
        )
        member.withdrawn_at_ms = 31
        before_due = await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=arrival_id, now_ms=39
        )
        assert before_due.id == first.id
        retry = await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=arrival_id, now_ms=40
        )
        assert [item["rack_id"] for item in original["source_racks"]] == ["rack", "other"]
        assert first.request_data == original
        assert retry.previous_round_id == first.id
        assert retry.request_data == {**original, "source_racks": original["source_racks"][:1]}
        assert set(retry.source_rack_bindings) == {"rack"}


@pytest.mark.parametrize(
    "wait",
    [
        {"result": "WAIT", "retry_after_ms": True},
        {"result": "WAIT", "retry_after_ms": 0},
    ],
)
async def test_invalid_material_wait_stays_original_and_unresolved(ready_inbound, wait):
    host = ready_inbound
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
        pick_code = plate.pick_command_code
    assert (await host.arm_result(pick_code, scan=True)).status_code == 200
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=50)
    await host.settle("putaway.material.decide@v1", wait)
    async with host.factory.begin() as session:
        for now_ms in (60, 100000):
            plate = await host.inbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=now_ms
            )
            assert plate.put_command_code is None
        (original,) = (
            await session.scalars(
                select(AutoInboundDecisionRound).where(
                    AutoInboundDecisionRound.plate_id == host.plate_id
                )
            )
        ).all()
        assert original.unresolved
        assert original.wait_recorded_at_ms is None
        assert original.next_eligible_at_ms is None


@pytest.mark.parametrize("decision", ["WAIT", "ACCEPT"])
async def test_broken_material_predecessor_cannot_advance(ready_inbound, decision):
    host = ready_inbound
    operation = "putaway.material.decide@v1"

    async def advance(session, now_ms):
        return await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=now_ms
        )

    async with host.factory.begin() as session:
        pick_code = (await advance(session, 40)).pick_command_code
    assert (await host.arm_result(pick_code, scan=True)).status_code == 200
    async with host.factory.begin() as session:
        await advance(session, 50)
    await host.settle(operation, {"result": "WAIT", "retry_after_ms": 10})
    async with host.factory.begin() as session:
        await advance(session, 60)
        await advance(session, 70)

    if decision == "WAIT":
        await host.settle(operation, {"result": "WAIT", "retry_after_ms": 10})
        async with host.factory.begin() as session:
            await advance(session, 80)
    else:
        await host.settle(
            operation,
            {
                "result": "ACCEPT",
                "target": dict(
                    bin_code="A000000001",
                    cell_id="DEST",
                    bin_type=3,
                    cell_index=1,
                    reel_layer=0,
                    reel_thickness=20,
                    size_inch=15,
                    reel_diameter=15,
                    reel_totalthickness=0,
                ),
            },
        )
    async with host.factory.begin() as session:
        successor = await session.scalar(
            select(AutoInboundDecisionRound).where(
                AutoInboundDecisionRound.plate_id == host.plate_id,
                AutoInboundDecisionRound.round_no == 2,
            )
        )
        successor.previous_round_id = None
        outbox_count = await session.scalar(select(func.count()).select_from(ReliableMessage))
        plate = await advance(session, 90)
        assert plate.final_decision_round_id is None
        assert plate.put_command_code is None
        assert (
            await session.scalar(select(func.count()).select_from(ReliableMessage)) == outbox_count
        )


async def test_ng_reject_waits_for_rescan_before_putaway(ready_inbound):
    host = ready_inbound
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
        code = plate.pick_command_code
    assert (await host.arm_result(code, scan=True)).status_code == 200
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=50)
    await host.settle(
        "putaway.material.decide@v1",
        dict(
            result="REJECT",
            business_exception_code="BARCODE_INVALID",
            ng_locator=dict(type="NG_ZONE", zone_code="STATION_NG"),
            source_disposition="CLOSE",
        ),
    )
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.put_command_code is None
        assert plate.pending
        pick_code = plate.pick_command_code
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=61
        )
        assert plate.decision_state == "BARCODE_RESCAN"
        assert plate.decision_attempt_count == 1 and plate.final_decision_round_id is None
        assert not plate.put_command_code
    for _ in range(2):
        assert await host.platform_scan(pick_code, barcode="重扫条码,Q2000,MCL21X106KOQNNNE")
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=70
        )
        assert plate.put_command_code is None
        assert plate.pending
        rounds = list(
            await session.scalars(
                select(AutoInboundDecisionRound).where(
                    AutoInboundDecisionRound.plate_id == plate.id,
                    AutoInboundDecisionRound.purpose == "MATERIAL_DECIDE",
                )
            )
        )
        assert len(rounds) == 2
        assert plate.scan_revision == plate.decision_attempt_count == 2
        assert plate.decision_state == "PENDING" and plate.pick_command_code == pick_code
        assert rounds[-1].request_data["barcode"] == "重扫条码,Q2000,MCL21X106KOQNNNE"


@pytest.mark.parametrize("exhausted", [False, True])
async def test_source_absent_continues_original_bin_and_only_explicit_exhaustion(
    ready_inbound, exhausted
):
    host = ready_inbound
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
        code = plate.pick_command_code
    assert (await host.arm_result(code, status="FAILED", empty=True)).status_code == 200
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=50)
    decision = dict(result="SOURCE_ABSENT", trace_id="trace-empty", diagnostic={"peer": True})
    if exhausted:
        decision["source_rack_exhausted"] = True
    await host.settle("putaway.source.empty_decide@v1", decision)
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.report_message_id is None
        assert await host.inbound.closed(session, plate)
        assert (
            await host.work_plans.inbound_source_exhausted(
                session,
                task_id="t",
                job_id=plate.source_rack_job_id,
                preparation_action_id=plate.source_preparation_action_id,
            )
            is exhausted
        )
        work = await session.get(AutoBinWork, host.work_id)
        assert not await host.inbound.bin_closed(session, work)
    await host.settle("putaway.work_plan@v1", dict(result="NO_WORK"))
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=70
        )
        assert await host.inbound.bin_closed(session, work)


@pytest.mark.parametrize("outcome", ["SOURCE_ABSENT"])
@pytest.mark.parametrize("gate", ["disabled", "stale_generation"])
async def test_original_exception_continues_after_current_gate_returns(
    ready_inbound, outcome, gate
):
    host = ready_inbound
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
        pick_code = plate.pick_command_code
    if outcome == "NG":
        assert (await host.arm_result(pick_code, scan=True)).status_code == 200
    else:
        assert (await host.arm_result(pick_code, status="FAILED", empty=True)).status_code == 200
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=50)
    if outcome == "NG":
        await host.settle(
            "putaway.material.decide@v1",
            dict(
                result="REJECT",
                business_exception_code="MATERIAL_REJECTED",
                ng_locator=dict(type="NG_ZONE", zone_code="STATION_NG"),
                source_disposition="CLOSE",
            ),
        )
        async with host.factory.begin() as session:
            plate = await host.inbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=60
            )
            put_code = plate.put_command_code
        assert (await host.arm_result(put_code)).status_code == 200
    else:
        put_code = None
        await host.settle("putaway.source.empty_decide@v1", dict(result="SOURCE_ABSENT"))
    async with host.factory.begin() as session:
        line = await session.get(WorkLine, 1)
        original_version = line.version
        if gate == "disabled":
            line.is_enabled = False
        else:
            line.version += 1
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=70
        )
        assert await host.inbound.closed(session, plate)
        assert plate.pending
        assert not await session.scalar(
            select(AutoInboundDecisionRound.id).where(
                AutoInboundDecisionRound.trigger_plate_id == plate.id
            )
        )
        line = await session.get(WorkLine, 1)
        line.is_enabled, line.version = True, original_version
    for now in (80, 90):
        async with host.factory.begin() as session:
            plate = await host.inbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=now
            )
            assert await host.inbound.closed(session, plate)
            assert not plate.pending
            assert (plate.pick_command_code, plate.put_command_code) == (pick_code, put_code)
            rounds = list(
                await session.scalars(
                    select(AutoInboundDecisionRound).where(
                        AutoInboundDecisionRound.trigger_plate_id == plate.id
                    )
                )
            )
            assert len(rounds) == 1
            work = await session.get(AutoBinWork, host.work_id)
            assert rounds[0].request_data["scanned_at"] == work.scanned_at


async def test_exhausted_source_handoff_does_not_wait_for_independent_put_report(ready_inbound):
    host = ready_inbound
    await decide_exhaustion(host, detail_message="OK")
    async with host.factory.begin() as session:
        plate = await session.get(AutoInboundPlate, host.plate_id)
        demand, handoff = await AutoRackPorts(host.dispatch, inbound=host.inbound).facts(
            session, job_id=plate.source_rack_job_id
        )
        assert demand.state == "NONE"
        assert handoff.state == "CLEAR"


@pytest.mark.parametrize("inbound_host", [("ARM02", "ARM01", "new")], indirect=True)
async def test_empty_source_wait_closes_last_bin_without_next_work_plan(inbound_host, monkeypatch):
    host = inbound_host
    host.work_plans.inbound = host.inbound

    async def not_ready(session, subject):
        return False

    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        round_ = await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=20
        )
        assert round_.request_data["source_racks"] == []
        assert await host.work_plans._last_inbound_source_wait_ready(session, work)
    await host.settle("putaway.work_plan@v1", {"result": "WAIT", "retry_after_ms": 10})
    ready = host.work_plans._last_inbound_source_wait_ready
    monkeypatch.setattr(host.work_plans, "_last_inbound_source_wait_ready", not_ready)
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=30
        )
        assert work.terminal_basis is None
    monkeypatch.setattr(host.work_plans, "_last_inbound_source_wait_ready", ready)
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=40
        )
        assert work.terminal_basis == {
            "kind": "SOURCE_RACKS_EXHAUSTED",
            "round_id": round_.id,
            "operation_id": round_.operation_id,
        }
        assert (
            await host.work_plans.start_bin(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=50
            )
            is None
        )
        from app.businesses.smt_auto.task_flow import TaskFlow

        flow = TaskFlow(
            host.requests, roller=host.roller, dispatch=host.dispatch, inbound=host.inbound
        )
        assert (
            await flow.release_bin(session, work_line_id=1, arrival_id=work.arrival_id, now_ms=50)
            == "RELEASING"
        )


@pytest.mark.parametrize("inbound_host", [("ARM02", "ARM01", "new")], indirect=True)
async def test_departure_acceptance_allows_last_source_release(inbound_host, monkeypatch):
    host = inbound_host
    host.work_plans.inbound = host.inbound

    async def progress(session, *, job_id):
        action = SimpleNamespace(
            id="depart",
            kind="DEPART",
            phase="ACCEPTED",
            completion_rule="ACCEPTED_DEPARTURE",
            acceptance_basis={"http_status": 202, "code": "RECEIVED"},
            accepted_at_ms=10,
        )
        return SimpleNamespace(
            closure_reason="DEPARTURE_ACK",
            current_action_id="depart",
            actions=(action,),
        )

    monkeypatch.setattr(host.dispatch, "progress", progress)
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        members = list(
            await session.scalars(
                select(AutoInboundSourceMember).where(
                    AutoInboundSourceMember.task_id == work.task_id
                )
            )
        )
        for member in members:
            member.rack_job_id = f"job-{member.id}"
            member.preparation_action_id = f"action-{member.id}"
        await session.flush()
        assert await host.work_plans._last_inbound_source_wait_ready(session, work)


async def test_same_rack_new_plan_member_reuses_original_admission(ready_inbound):
    from app.businesses.smt_auto.source_flow import SourceFlow

    host = ready_inbound
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        task.plan_revision = 2
        plan = AutoTaskInput(
            task_id="t",
            operation="sorting.task.plan_delta@v1",
            operation_id="plan2",
            request_timestamp=2,
            first_received_at_ms=2,
            effective_digest="d2",
            contract_version="v1",
            disposition="APPLIED",
            applied_plan_revision=2,
            effective_request={"added_source_racks": [{"rack_id": "rack"}]},
        )
        session.add(plan)
        await session.flush()
        original = await session.scalar(
            select(AutoInboundSourceMember).where(AutoInboundSourceMember.rack_id == "rack")
        )
        member = AutoInboundSourceMember(
            task_id="t", plan_input_id=plan.id, plan_revision=2, rack_id="rack", rack_array_index=0
        )
        session.add(member)
        await session.flush()
        flow = SourceFlow(host.inbound)
        await flow.advance(session, task_id="t", now_ms=50)
        assert member.rack_job_id == original.rack_job_id
        assert member.preparation_action_id == original.preparation_action_id
        original.withdrawn_at_ms = 51
        bindings = await host.work_plans._lock_line(session, 1)
        sources, proofs = await host.work_plans._inbound_sources(session, task, bindings)
        assert {"rack_id": "rack", "location_code": "P"} in sources
        assert proofs["rack"]["preparation_action_id"] == original.preparation_action_id


async def test_initial_empty_notification_uses_original_transport_and_waits_for_arrival(
    inbound_host,
):
    from app.businesses.smt_auto.inbound_contracts import RackExhausted
    from app.integrations.wms_callback import CallbackContext

    host = inbound_host
    async with host.factory.begin() as session:
        member = await session.scalar(
            select(AutoInboundSourceMember).where(AutoInboundSourceMember.rack_id == "rack")
        )
        progress = await host.dispatch.progress(session, job_id=member.rack_job_id)
        action = next(a for a in progress.actions if a.id == member.preparation_action_id)
        payload = RackExhausted(
            task_id="t", rack_id="rack", transport_task_id=action.transport_task_id
        )
        ctx = CallbackContext(
            session, 1, "empty-notice", 55, {}, operation="putaway.source.rack_exhausted@v1"
        )
        await host.inbound.accept_source_rack_exhausted(ctx, payload)
        await host.inbound.accept_source_rack_exhausted(ctx, payload)
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AutoTaskInput)
                .where(AutoTaskInput.operation == ctx.operation)
            )
            == 1
        )
        assert await host.work_plans.inbound_source_exhausted(
            session,
            task_id="t",
            job_id=member.rack_job_id,
            preparation_action_id=member.preparation_action_id,
        )
        assert not await host.work_plans.inbound_source_exhausted(
            session, task_id="t", job_id=member.rack_job_id, preparation_action_id="new-arrival"
        )


@pytest.mark.parametrize("inbound_host", [("ARM02", "ARM01", "new")], indirect=True)
async def test_source_flow_retries_existing_job_without_preparation(inbound_host, monkeypatch):
    from app.businesses.smt_auto.source_flow import SourceFlow

    host = inbound_host
    flow = SourceFlow(host.inbound)
    original_prepare = flow.ports.prepare
    failed = set()
    calls = 0

    async def prepare(*args, **kwargs):
        nonlocal calls
        calls += 1
        job_id = kwargs["job_id"]
        if job_id not in failed:
            failed.add(job_id)
            return None
        return await original_prepare(*args, **kwargs)

    monkeypatch.setattr(flow.ports, "prepare", prepare)
    async with host.factory.begin() as session:
        await flow.advance(session, task_id="t", now_ms=40)
        members = list(
            await session.scalars(
                select(AutoInboundSourceMember).order_by(AutoInboundSourceMember.id)
            )
        )
        assert all(
            member.rack_job_id and member.preparation_action_id is None for member in members
        )
        first_calls = calls
        await flow.advance(session, task_id="t", now_ms=41)
        assert calls > first_calls


@pytest.mark.parametrize("inbound_host", [("ARM02", "ARM01", "new")], indirect=True)
async def test_source_candidates_prepare_left_then_right_without_claiming_arrival(inbound_host):
    from app.businesses.smt_auto.source_flow import SourceFlow
    from app.integrations.wms_transport import TransportCaller

    host = inbound_host
    flow = SourceFlow(host.inbound)
    async with host.factory.begin() as session:
        await flow.advance(session, task_id="t", now_ms=40)
        members = list(
            await session.scalars(
                select(AutoInboundSourceMember).order_by(AutoInboundSourceMember.rack_array_index)
            )
        )
        assert all(m.rack_job_id and m.preparation_action_id for m in members)
        jobs = [await host.dispatch.progress(session, job_id=m.rack_job_id) for m in members]
        assert [j.origin.point for j in jobs] == ["P", "Q"]
        assert all(j.origin.caller == TransportCaller("1") for j in jobs)
        assert all(len(j.actions) == 1 and j.actions[0].kind == "ENTER" for j in jobs)
        task = await session.get(AutoTask, "t")
        bindings = await host.work_plans._lock_line(session, 1)
        assert await host.work_plans._inbound_sources(session, task, bindings) == ([], {})
        from app.businesses.smt_auto.inbound_contracts import RackExhausted
        from app.integrations.wms_callback import CallbackContext

        member = members[0]
        action = jobs[0].actions[0]
        ctx = CallbackContext(
            session, 1, "early-empty", 40, {}, operation="putaway.source.rack_exhausted@v1"
        )
        await host.inbound.accept_source_rack_exhausted(
            ctx,
            RackExhausted(
                task_id="t", rack_id=member.rack_id, transport_task_id=action.transport_task_id
            ),
        )
        assert not await host.work_plans.inbound_source_exhausted(
            session,
            task_id="t",
            job_id=member.rack_job_id,
            preparation_action_id=member.preparation_action_id,
        )
        await apply_outcome(session, action, "SUCCEEDED", point="P", rack_id="rack")
        await flow.advance(session, task_id="t", now_ms=41)
        assert await host.work_plans.inbound_source_exhausted(
            session,
            task_id="t",
            job_id=member.rack_job_id,
            preparation_action_id=member.preparation_action_id,
        )
        await flow.advance(session, task_id="t", now_ms=41)
        assert (
            len(
                await host.dispatch.jobs(
                    session, work_line_id=1, source_kinds=("AUTO_INBOUND_SOURCE",)
                )
            )
            == 2
        )
        from tests.businesses.rack_dispatch import respond

        job_id = member.rack_job_id
        root = (await host.dispatch.progress(session, job_id=job_id)).actions[-1]
        assert root.kind == "DEPARTURE_DECIDE"
        await respond(
            session,
            root.decision_operation_id,
            200,
            "DECIDED",
            dict(result="WAIT", retry_after_ms=10),
        )
        await flow.advance(session, task_id="t", now_ms=50)
        await flow.advance(session, task_id="t", now_ms=60)
        successor = (await host.dispatch.progress(session, job_id=job_id)).actions[-1]
        assert successor.id != root.id and successor.previous_action_id == root.id
        await respond(
            session,
            successor.decision_operation_id,
            200,
            "DECIDED",
            dict(result="READY", rack_destination=dict(type="ZONE", location_code="Z")),
        )
        await flow.advance(session, task_id="t", now_ms=61)
        depart = (await host.dispatch.progress(session, job_id=job_id)).actions[-1]
        assert depart.kind == "DEPART" and depart.template == "F01"
        await respond(
            session,
            depart.submit_operation_id,
            202,
            "RECEIVED",
            dict(transport_task_id=depart.transport_task_id),
        )
        await flow.advance(session, task_id="t", now_ms=62)
        assert (await host.dispatch.progress(session, job_id=job_id)).state == "COMPLETED"


@pytest.mark.parametrize(
    "status,stage", [("SUCCESS", True), ("FAILED", "PICK_FAILED"), ("FAILED", "PUT_FAILED")]
)
async def test_nonempty_outcome_does_not_authorize_empty_decision(ready_inbound, status, stage):
    host = ready_inbound
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
        code = plate.pick_command_code
    assert (await host.arm_result(code, status=status, empty=stage)).status_code == 200
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=50)
        assert not await session.scalar(
            select(AutoInboundDecisionRound.id).where(
                AutoInboundDecisionRound.purpose == "EMPTY_DECIDE"
            )
        )


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_next_source_grants_one_pick_before_current_put_result(ready_inbound):
    from app.businesses._components.sorting_task.material_models import (
        SortingDecisionRound,
        SortingMaterial,
    )

    host = ready_inbound
    async with host.factory.begin() as session:
        first = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
        source = {**first.source_locator, **first.source_params}
    await host.arm_result(first.pick_command_code, scan=True)
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=50)
    target = dict(
        bin_code="A000000001",
        cell_id="DEST",
        bin_type=9,
        cell_index=2,
        reel_layer=0,
        reel_thickness=20,
        size_inch=13,
        reel_diameter=330.2,
        reel_totalthickness=0,
    )
    data = dict(result="ACCEPT", target=target, next_source_action=source, detailMessage="OK")
    await host.settle("putaway.material.decide@v1", data)
    async with host.factory() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=59)
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 3
        await session.rollback()
    async with host.factory.begin() as session:
        original = await session.get(SortingMaterial, host.plate_id)
        assert original.next_source_material_id is None and original.put_command_code is None
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 1
    for now in (60, 61):
        async with host.factory.begin() as session:
            await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=now)
    async with host.factory.begin() as session:
        first, second = list(
            await session.scalars(select(SortingMaterial).order_by(SortingMaterial.material_id))
        )
        assert first.flow_kind == "PUTAWAY" and first.execution_state == "PUTTING"
        assert first.decision_state == "ACCEPTED" and first.put_consumed_at_ms is None
        assert first.next_source_action == source and first.next_source_action_consumed_at_ms == 60
        assert first.next_source_material_id == second.material_id
        assert second.authorized_by_material_id == first.material_id
        assert second.grant_kind == "NEXT_SOURCE_ACTION"
        assert second.grant_round_id == first.final_decision_round_id
        assert second.pick_command_code and second.pick_command_code != first.put_command_code
        assert second.execution_state == "PICKING" and second.target_kind is None
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 3
        decision = await session.get(SortingDecisionRound, first.final_decision_round_id)
        assert decision.response_snapshot["data"] == data
        assert decision.round_state == "ACCEPTED"


async def cancel_source(session, rack_id="rack"):
    from app.businesses._components.sorting_task.contracts import Cancel
    from app.businesses.smt_auto.task_service import AutoTaskService

    ctx = SimpleNamespace(
        session=session,
        operation="sorting.task.cancel@v1",
        operation_id="stop" if rack_id == "rack" else f"stop-{rack_id}",
        timestamp=41,
        parsed={},
    )
    await AutoTaskService().accept_task_cancel(
        ctx,
        Cancel(
            task_id="t",
            cancel_scope="PLAN_MEMBERS",
            source_racks=[dict(rack_id=rack_id, plan_revision=1)],
        ),
    )


@pytest.mark.parametrize("sent", [False, True])
async def test_member_cancel_preserves_pick_evidence_without_new_action(ready_inbound, sent):
    host = ready_inbound
    async with host.factory.begin() as session:
        if sent:
            await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=40)
        plate = await session.get(AutoInboundPlate, host.plate_id)
        await cancel_source(session)
        assert plate.parent_cancel_operation_id == "stop"
        assert plate.pending is sent
    if sent:
        await host.arm_result(plate.pick_command_code, scan=True)
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=50
        )
        assert plate.business_status == "CANCELLED" and not plate.pending
        assert plate.pick_state == ("SUCCEEDED" if sent else "NOT_REQUESTED")
        assert plate.decision_operation_id is None and plate.put_command_code is None
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == int(sent)

        assert await host.inbound.source_clear(session, job_id=plate.source_rack_job_id)
        work = await session.get(AutoBinWork, host.work_id)
        args = dict(work_line_id=1, arrival_id=work.arrival_id)
        plan = await host.inbound.work_plans.start_bin(session, **args, now_ms=51)
        assert plan.round_no == 2 and plan.unresolved
        assert plan.request_data["source_racks"] == [dict(rack_id="other", location_code="Q")]
        assert (await host.inbound.work_plans.start_bin(session, **args, now_ms=52)).id == plan.id
    await host.settle("putaway.work_plan@v1", dict(result="NO_WORK"))
    async with host.factory.begin() as session:
        from app.businesses.smt_auto.task_flow import TaskFlow

        await host.inbound.work_plans.consume_bin(session, **args, now_ms=60)
        flow = TaskFlow(
            host.requests, roller=host.roller, dispatch=host.dispatch, inbound=host.inbound
        )
        assert await flow.start_release(session, **args, now_ms=61) == "RELEASING"


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize(
    "phase", ["decide", "put", "report", "completed", "invalid_successor", "withdrawn"]
)
async def test_inbound_late_evidence_never_launches_cancelled_successor(ready_inbound, phase):
    host = ready_inbound

    async def advance(now_ms):
        async with host.factory.begin() as session:
            return await host.inbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=now_ms
            )

    first = await advance(40)
    await host.arm_result(first.pick_command_code, scan=True)
    await advance(50)
    target = dict(
        bin_code="A000000001",
        cell_id="DEST",
        bin_type=9,
        cell_index=2,
        reel_layer=0,
        reel_thickness=20,
        size_inch=13,
        reel_diameter=330.2,
        reel_totalthickness=0,
    )
    data = dict(result="ACCEPT", target=target, detailMessage="OK")
    if phase in ("decide", "invalid_successor", "withdrawn"):
        source = {**first.source_locator, **first.source_params}
        if phase == "invalid_successor":
            source["rack_id"] = "unassigned"
        if phase == "withdrawn":
            source.update(rack_id="other", location_code="Q")
            async with host.factory.begin() as session:
                await cancel_source(session, "other")
        data["next_source_action"] = source
    if phase == "decide":
        async with host.factory.begin() as session:
            await cancel_source(session)
    await host.settle("putaway.material.decide@v1", data)
    first = await advance(60)
    if phase == "decide":
        assert first.business_status == "CANCELLED" and first.decision_state == "ACCEPTED"
        assert first.put_command_code is None and first.next_source_material_id is None
        assert first.next_source_action_consumed_at_ms is None
        assert first.report_state == "NOT_REQUIRED" and not first.report_required
        return
    assert first.put_command_code
    if phase == "withdrawn":
        assert first.next_source_material_id is None
        assert first.next_source_action_consumed_at_ms is None
        assert first.next_source_action == source
    if phase == "put":
        async with host.factory.begin() as session:
            await cancel_source(session)
            work = await session.get(AutoBinWork, host.work_id)
            assert not await host.inbound.bin_closed(session, work)
    await host.arm_result(first.put_command_code)
    first = await advance(70)
    assert first.execution_state == "PUT_SUCCEEDED"
    if phase == "put":
        assert first.business_status == "CANCELLED" and first.report_message_id is None
        assert first.report_state == "NOT_REQUIRED" and not first.report_required
        async with host.factory.begin() as session:
            work = await session.get(AutoBinWork, host.work_id)
            assert await host.inbound.bin_closed(session, work)
            work.terminal_basis = {**work.terminal_basis, "operation_id": "unrelated"}
            assert not await host.inbound.bin_closed(session, work)
        return
    assert first.report_message_id
    if phase == "report":
        async with host.factory.begin() as session:
            await cancel_source(session)
    await host.settle("putaway.material.movement_report@v1", {}, "RECORDED")
    async with host.factory.begin() as session:
        first = await host.inbound.advance_report(session, plate_id=first.id, now_ms=80)
        assert first.report_state == "RECORDED" and first.report_response_ref
        if phase == "completed":
            await cancel_source(session)
            assert first.parent_cancel_operation_id == "stop"
            assert first.business_status == "COMPLETED" and first.completed_at_ms == 80
            return
        if phase == "invalid_successor":
            assert first.business_status == "REVIEW" and not first.completed_at_ms
        else:
            assert first.business_status == "COMPLETED" and first.completed_at_ms == 80
            if phase == "report":
                assert first.parent_cancel_operation_id == "stop"
        assert not first.pending
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 2


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_exact_decision_busy_keeps_pending_until_retry(ready_inbound):
    from app.businesses.smt_auto.service import SmtAutoService

    host = ready_inbound
    svc = SmtAutoService(replace(host.dispatch.capabilities, ecs=host.ecs))
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
    await host.arm_result(plate.pick_command_code, scan=True)
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=50
        )
    op = "putaway.material.decide@v1"
    await host.settle(op, dict(result="WAIT", retry_after_ms=100))
    async with host.factory.begin() as holder:
        await holder.get(WorkLine, 1, with_for_update=True)
        assert await svc.scan_pending(operation=op, operation_id=plate.decision_operation_id) == 0
    async with host.factory.begin() as session:
        original = await session.get(AutoInboundPlate, host.plate_id)
        assert original.pending and original.next_check_at_ms is not None
        assert original.decision_operation_id == plate.decision_operation_id
        due = original.next_check_at_ms
    assert await svc.advance("INBOUND_PLATE", host.plate_id, now_ms=due - 1) == "WAITING"
    await svc.advance("INBOUND_PLATE", host.plate_id, now_ms=due)
    async with host.factory.begin() as session:
        original = await session.get(AutoInboundPlate, host.plate_id)
        assert original.next_check_at_ms is None
        assert (
            original.decision_state == "WAITING"
            and original.decision_operation_id == plate.decision_operation_id
        )
        assert original.decision_next_eligible_at_ms == due + 100


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("stage", ["pick", "decide"])
@pytest.mark.parametrize("conflict", ["write", "commit"])
async def test_retry_reuses_original_intent(ready_inbound, stage, conflict):
    from sqlalchemy import event
    from sqlalchemy.exc import DBAPIError

    from app.businesses.smt_auto.transactions import AutoS1Transactions

    host = ready_inbound
    if stage == "decide":
        async with host.factory.begin() as session:
            plate = await host.inbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=40
            )
        await host.arm_result(plate.pick_command_code, scan=True)
    attempts = []

    class Advance:
        async def advance_original(self, session, kind, record_id, *, now_ms, nowait):
            p = await host.inbound.advance(
                session, work_line_id=1, plate_id=record_id, now_ms=now_ms
            )
            command = await session.scalar(
                select(EcsCommand).where(EcsCommand.command_code == p.pick_command_code)
            )
            attempts.append(
                (
                    p.pick_call_key,
                    p.pick_command_code,
                    command.request_wire,
                    p.decision_operation_id,
                    (await session.get(ReliableMessage, p.decision_message_id)).frozen_request_wire
                    if p.decision_message_id
                    else None,
                )
            )
            if len(attempts) == 1:

                def fail(_):
                    raise DBAPIError(None, None, SimpleNamespace(sqlstate="40001"), False)

                if conflict == "commit":
                    event.listen(session.sync_session, "before_commit", fail, once=True)
                else:
                    fail(None)

    await AutoS1Transactions(host.dispatch.capabilities, service=Advance()).advance(
        "INBOUND_PLATE", host.plate_id, now_ms=50
    )
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    async with host.factory.begin() as session:
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 1
        assert await session.scalar(
            select(func.count())
            .select_from(AutoInboundDecisionRound)
            .where(AutoInboundDecisionRound.purpose == "MATERIAL_DECIDE")
        ) == int(stage == "decide")


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_late_ready_for_withdrawn_source_replans_only_remaining_sources(inbound_host):
    host = inbound_host
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        args = dict(work_line_id=1, arrival_id=work.arrival_id)
        first = await host.work_plans.start_bin(session, **args, now_ms=20)
        await cancel_source(session)
    await host.settle("putaway.work_plan@v1", dict(result="READY", source=ready_source()))
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(session, **args, now_ms=30)
        assert not await session.scalar(select(AutoInboundPlate.id))
        retry = await host.work_plans.start_bin(session, **args, now_ms=40)
        assert retry.previous_round_id == first.id
        assert retry.request_data["source_racks"] == [dict(rack_id="other", location_code="Q")]


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_other_rack_lock_does_not_block_material_pick(ready_inbound):
    import asyncio

    host = ready_inbound
    async with host.factory.begin() as holder:
        assert await holder.scalar(
            select(AutoInboundSourceMember.id)
            .where(AutoInboundSourceMember.rack_id == "other")
            .with_for_update()
        )
        async with asyncio.timeout(3), host.factory.begin() as session:
            plate = await host.inbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=40
            )
            assert plate.pick_command_code


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_last_withdrawn_source_drains_empty_wait_once(ready_inbound):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = ready_inbound
    async with host.factory.begin() as session:
        await cancel_source(session)
        await cancel_source(session, "other")
        work = await session.get(AutoBinWork, host.work_id)
        args = dict(work_line_id=1, arrival_id=work.arrival_id)
        plan = await host.inbound.work_plans.start_bin(session, **args, now_ms=51)
        assert plan.round_no == 2 and plan.request_data["source_racks"] == []
    await host.settle("putaway.work_plan@v1", {"result": "WAIT", "retry_after_ms": 10})
    async with host.factory.begin() as session:
        await host.inbound.work_plans.consume_bin(session, **args, now_ms=60)
        assert await host.inbound.work_plans.start_bin(session, **args, now_ms=75) is None
        flow = TaskFlow(
            host.requests, roller=host.roller, dispatch=host.dispatch, inbound=host.inbound
        )
        assert await flow.start_release(session, **args, now_ms=80) == "RELEASING"


async def test_cancelled_arm_failure_drains_original_notification(ready_inbound):
    from app.businesses._shared.exception_notify import ExceptionNotify

    host = ready_inbound
    _, annexes = compile_commands(ExceptionNotify)
    host.ecs.annexes.update(annexes)
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
    assert (
        await host.arm_result(plate.pick_command_code, status="FAILED", empty="PICK_FAILED")
    ).status_code == 200
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=50
        )
        notification = plate.source_arrival_snapshot["exception_notify"]["command_code"]
        await cancel_source(session)
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=51
        )
        assert plate.pending and plate.direct_obligations_closed_at_ms is None
    assert (
        await host.arm_result(notification, resolution="CLEARED", operator_note="checked")
    ).status_code == 200
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=52
        )
        assert not plate.pending and plate.business_status == "CANCELLED"
        assert plate.source_arrival_snapshot["exception_notify"]["consumed_at_ms"] == 52
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 2


async def test_withdrawal_preserves_granted_pick_from_other_rack(ready_inbound):
    host = ready_inbound

    async def advance(plate_id, now):
        async with host.factory.begin() as session:
            return await host.inbound.advance(
                session, work_line_id=1, plate_id=plate_id, now_ms=now
            )

    first = await advance(host.plate_id, 40)
    await host.arm_result(first.pick_command_code, scan=True)
    await advance(first.id, 50)
    source = {
        **first.source_locator,
        **first.source_params,
        "rack_id": "other",
        "location_code": "Q",
    }
    target = dict(
        bin_code="A000000001",
        cell_id="DEST",
        bin_type=9,
        cell_index=2,
        reel_layer=0,
        reel_thickness=20,
        size_inch=13,
        reel_diameter=330.2,
        reel_totalthickness=0,
    )
    await host.settle(
        "putaway.material.decide@v1",
        dict(result="ACCEPT", target=target, next_source_action=source),
    )
    async with host.factory.begin() as session:
        (await session.get(WorkLine, 1)).is_enabled = False
    first = await advance(first.id, 60)
    async with host.factory.begin() as session:
        child = await session.get(AutoInboundPlate, first.next_source_material_id)
        assert child is not None and not child.pick_command_code
        await cancel_source(session)
        (await session.get(WorkLine, 1)).is_enabled = True
    child = await advance(child.id, 70)
    assert child.pick_command_code and child.parent_cancelled_at_ms is None
    first = await advance(first.id, 71)
    assert first.business_status == "CANCELLED" and not first.put_command_code


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("extra", [{}, {"trace_id": "x"}])
async def test_empty_retry_accepts_extra_fields(ready_inbound, extra):
    host = ready_inbound
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
        code = plate.pick_command_code
    assert (await host.arm_result(code, status="FAILED", empty=True)).status_code == 200
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=50)

    await host.settle("putaway.source.empty_decide@v1", dict(result="RETRY", **extra))
    async with host.factory.begin() as session:
        await host.inbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=60)
        child = await session.scalar(
            select(AutoInboundPlate).where(AutoInboundPlate.id != host.plate_id)
        )
        assert child
        await host.inbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=70)
        assert child.pick_command_code


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("extra", [{}, {"trace_id": "x"}])
async def test_inbound_wait_accepts_extra_fields(inbound_host, extra):
    host = inbound_host
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        args = dict(work_line_id=1, arrival_id=work.arrival_id)
        await host.work_plans.start_bin(session, **args, now_ms=20)
    await host.settle("putaway.work_plan@v1", dict(result="WAIT", retry_after_ms=10, **extra))
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(session, **args, now_ms=30)
        await host.work_plans.start_bin(session, **args, now_ms=40)
    await host.settle("putaway.work_plan@v1", dict(result="READY", source=ready_source()))
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(session, **args, now_ms=50)
        child = await session.scalar(select(AutoInboundPlate))
        assert child
        await host.inbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=60)
        assert child.pick_command_code


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_cancel_before_pick_failure_prevents_new_notification(ready_inbound):
    from app.businesses._shared.exception_notify import ExceptionNotify

    host = ready_inbound
    _, annexes = compile_commands(ExceptionNotify)
    host.ecs.annexes.update(annexes)
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
    async with host.factory.begin() as session:
        await cancel_source(session)
    assert (
        await host.arm_result(plate.pick_command_code, status="FAILED", empty="PICK_FAILED")
    ).status_code == 200
    async with host.factory.begin() as session:
        await host.inbound.source_clear(session, job_id=plate.source_rack_job_id)
        commands = list(await session.scalars(select(EcsCommand.task_type)))
        assert commands == ["PICK_AND_PUT"], commands


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_force_close_during_material_decision_does_not_deadlock(ready_inbound):
    import asyncio

    from app.businesses._components.sorting_task.ports import ForceCloseRequest
    from app.businesses.smt_auto.locking import lock_line
    from app.businesses.smt_auto.task_service import AutoTaskService

    host = ready_inbound
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
    await host.arm_result(plate.pick_command_code, scan=True)
    material = asyncio.Event()
    task = asyncio.Event()

    async def worker():
        async with host.factory.begin() as session:
            await session.connection(execution_options={"isolation_level": "SERIALIZABLE"})
            bindings = await lock_line(
                session,
                host.dispatch,
                1,
                roller=host.roller,
                task_id="t",
                material_id=host.plate_id,
                nowait=True,
            )
            material.set()
            await task.wait()
            plate = await host.inbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=50, bindings=bindings
            )
            assert plate.decision_operation_id

    async def admin():
        await material.wait()
        async with host.factory.begin() as session:
            from sqlalchemy import event

            conn = await session.connection()

            @event.listens_for(conn.sync_connection, "after_cursor_execute", once=True)
            def admitted(*args):
                task.set()

            await AutoTaskService().force_close_task(
                session,
                ForceCloseRequest(
                    task_id="t", reason="x", source="test", operator="user", evidence={}
                ),
            )

    async with asyncio.timeout(7):
        await asyncio.gather(worker(), admin())
    async with host.factory.begin() as session:
        stopped = await session.get(AutoInboundPlate, host.plate_id)
        assert stopped.parent_cancelled_at_ms and stopped.decision_operation_id
        assert not stopped.put_command_code


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_long_ecs_failure_code_is_preserved(ready_inbound):
    host = ready_inbound
    from app.businesses._shared.exception_notify import ExceptionNotify

    _, annexes = compile_commands(ExceptionNotify)
    host.ecs.annexes.update(annexes)
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=40
        )
    assert (
        await host.arm_result(
            plate.pick_command_code, status="FAILED", empty="PICK_FAILED", error_code="X" * 129
        )
    ).status_code == 200
    async with host.factory.begin() as session:
        plate = await host.inbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=55
        )
        assert plate.physical_failure_code == "X" * 129


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_inbound_report_skips_contended_material_row(ready_inbound):
    import asyncio

    from app.businesses.smt_auto.locking import WorkLineBusy
    from app.businesses.smt_auto.service import SmtAutoService

    h = ready_inbound
    service = SmtAutoService(h.dispatch.capabilities)
    async with h.factory.begin() as holder:
        await holder.get(AutoInboundPlate, h.plate_id, with_for_update=True)
        with pytest.raises(WorkLineBusy):
            await asyncio.wait_for(
                service.advance("INBOUND_REPORT", h.plate_id, now_ms=55), timeout=1.25
            )


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("withdrawn", [False, True])
async def test_material_decision_only_contends_for_active_sources(ready_inbound, withdrawn):
    import asyncio

    from app.businesses.smt_auto.locking import WorkLineBusy
    from app.businesses.smt_auto.service import SmtAutoService

    host = ready_inbound
    service = SmtAutoService(replace(host.dispatch.capabilities, ecs=host.ecs))
    service.inbound = host.inbound
    first = await service.advance("INBOUND_PLATE", host.plate_id, now_ms=40)
    assert (await host.arm_result(first.pick_command_code, scan=True)).status_code == 200
    decisions = select(AutoInboundDecisionRound).where(
        AutoInboundDecisionRound.plate_id == host.plate_id,
        AutoInboundDecisionRound.purpose == "MATERIAL_DECIDE",
    )
    if withdrawn:
        async with host.factory.begin() as session:
            await cancel_source(session, "other")
    async with host.factory.begin() as holder:
        assert await holder.scalar(
            select(AutoInboundSourceMember.id)
            .where(AutoInboundSourceMember.rack_id == "other")
            .with_for_update()
        )
        if withdrawn:
            result = await asyncio.wait_for(
                service.advance("INBOUND_PLATE", host.plate_id, now_ms=50), 1.5
            )
            assert result.decision_operation_id
            decision = (await holder.scalars(decisions)).one()
            assert decision.request_data["source_racks"] == [
                dict(rack_id="rack", location_code="P")
            ]
            return
        with pytest.raises(WorkLineBusy):
            await asyncio.wait_for(service.advance("INBOUND_PLATE", host.plate_id, now_ms=50), 1.5)
        assert await holder.get(WorkLine, 1, with_for_update={"nowait": True})
        assert await holder.scalar(decisions) is None
    retry = await service.advance("INBOUND_PLATE", host.plate_id, now_ms=60)
    await service.advance("INBOUND_PLATE", host.plate_id, now_ms=70)
    async with host.factory() as session:
        original = (await session.scalars(decisions)).one()
        assert original.operation_id == retry.decision_operation_id
        assert original.request_data["source_racks"] == [
            dict(rack_id="rack", location_code="P"),
            dict(rack_id="other", location_code="Q"),
        ]


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("successor", ["other", "same", "none"])
async def test_next_source_contention_releases_line_and_preserves_grant(ready_inbound, successor):
    import asyncio

    from app.businesses.smt_auto.locking import WorkLineBusy
    from app.businesses.smt_auto.service import SmtAutoService

    host = ready_inbound
    service = SmtAutoService(replace(host.dispatch.capabilities, ecs=host.ecs))
    service.inbound = host.inbound
    first = await service.advance("INBOUND_PLATE", host.plate_id, now_ms=40)
    assert (await host.arm_result(first.pick_command_code, scan=True)).status_code == 200
    await service.advance("INBOUND_PLATE", host.plate_id, now_ms=50)
    target = dict(
        bin_code="A000000001",
        cell_id="DEST",
        bin_type=9,
        cell_index=2,
        reel_layer=0,
        reel_thickness=20,
        size_inch=13,
        reel_diameter=330.2,
        reel_totalthickness=0,
    )
    answer = dict(result="ACCEPT", target=target)
    if successor != "none":
        source = {**first.source_locator, **first.source_params}
        if successor == "other":
            source.update(rack_id="other", location_code="Q")
        answer["next_source_action"] = source
    await host.settle("putaway.material.decide@v1", answer)
    async with host.factory.begin() as holder:
        other = await holder.scalar(
            select(AutoInboundSourceMember.id)
            .where(AutoInboundSourceMember.rack_id == "other")
            .with_for_update()
        )
        assert other
        advance = service.advance("INBOUND_PLATE", host.plate_id, now_ms=60)
        if successor == "other":
            with pytest.raises(WorkLineBusy):
                await asyncio.wait_for(advance, 1.5)
            plate = await holder.get(AutoInboundPlate, host.plate_id)
            assert plate.pending and plate.final_decision_round_id is None
            assert plate.put_command_code is None and plate.next_source_material_id is None
            assert await holder.scalar(select(func.count()).select_from(EcsCommand)) == 1
        else:
            assert (await asyncio.wait_for(advance, 1.5)).put_command_code
        assert await holder.get(WorkLine, 1, with_for_update={"nowait": True})
    result = await service.advance("INBOUND_PLATE", host.plate_id, now_ms=70)
    again = await service.advance("INBOUND_PLATE", host.plate_id, now_ms=80)
    assert result.put_command_code and result.put_command_code == again.put_command_code
    assert result.next_source_material_id == again.next_source_material_id
    async with host.factory() as session:
        if successor != "none":
            child = await session.get(AutoInboundPlate, result.next_source_material_id)
            assert child.pick_command_code and child.pick_command_code != result.put_command_code
            assert (child.sorting_rack_id == other) == (successor == "other")
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == (
            2 if successor == "none" else 3
        )
