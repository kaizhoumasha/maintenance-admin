"""Exercise AUTO facts and current gates through real public RackDispatch/outbox."""

from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from sqlalchemy import MetaData, func, select

from app.businesses._components.rack_dispatch.contracts import DirectHandoff, PointDemand, PointRef
from app.businesses._components.sorting_task.material_models import TargetRack
from app.businesses.smt_auto.models import (
    TABLES,
    AutoBinWork,
    AutoInboundDecisionRound,
    AutoInboundSourceMember,
    AutoOutboundSourceMember,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)
from app.businesses.smt_auto.rack_ports import AutoRackPorts, RackAuthorization, _ready
from app.core.identifiers import uuid7
from app.integrations.ecs_callback.binding import DeviceBinding
from app.models import Device, DeviceRoute, ReliableMessage, TransportTask, WorkLine
from app.models.base import Base
from tests.businesses.rack_dispatch import apply_outcome, origin, respond, store


def test_ready_accepts_legacy_snapshot_without_size_inch():
    assert _ready(
        {
            "result": "READY",
            "cell_id": "B1",
            "cell_index": 1,
            "bin_type": "TYPE-8",
            "reel_layer": 1,
            "reel_thickness": 20,
            "reel_diameter": 381,
            "trace_id": "trace-legacy",
            "diagnostic": {"peer": True},
        },
        bin_source=True,
    )


@pytest.fixture
async def rack_host():
    async with store("sqlite+aiosqlite://", owner="smt_auto") as (factory, dispatch):
        metadata = MetaData(schema=Base.metadata.schema)
        for table in (
            *TABLES.values(),
            Device.__table__,
            DeviceRoute.__table__,
            WorkLine.__table__,
        ):
            table.to_metadata(metadata)
        engine = factory.kw["bind"]
        async with engine.begin() as connection:
            await connection.run_sync(metadata.create_all)
        async with factory() as session:
            async with session.begin():
                line = await session.get(WorkLine, 12)
                line.device_bindings = {"EXPLICIT_TEST_ROLE": "ARM"}
                line.version = 1
                session.add(
                    DeviceRoute(id="route", device_code="ARM", ecs_origin="http://example.test")
                )
                await session.flush()
                session.add(
                    Device(
                        id=1,
                        device_code="ARM",
                        display_name="ARM",
                        work_line_id=12,
                        current_route_id="route",
                        version=1,
                    )
                )
                task = AutoTask(
                    task_id="task",
                    business_type="inbound",
                    work_line_id=12,
                    workline_code="LINE",
                    issued_operation_id="issued",
                    issued_timestamp=1,
                    issued_data={},
                    status="EXECUTING",
                    dispatch_sequence=1,
                    plan_revision=1,
                    prepare_accepted_at_ms=1,
                )
                session.add(task)
                await session.flush()
                plan = AutoTaskInput(
                    task_id="task",
                    operation="sorting.task.plan_delta@v1",
                    operation_id="plan",
                    request_timestamp=1,
                    first_received_at_ms=1,
                    effective_digest="d",
                    contract_version="v1",
                    effective_request={"added_source_racks": [{"rack_id": "rack"}]},
                    disposition="APPLIED",
                    applied_plan_revision=1,
                )
                session.add(plan)
                session.add(
                    AutoTaskRequest(
                        task_id="task",
                        purpose="PREPARE",
                        operation="sorting.task.prepare@v1",
                        operation_id="prepare",
                        message_id=500,
                        request_data={"task_id": "task", "workline_code": "LINE"},
                        response_snapshot={
                            "http_status": 202,
                            "code": "PREPARE_ACCEPTED",
                            "data": {},
                        },
                        consumed_at_ms=1,
                        unresolved=False,
                    )
                )
                await session.flush()
                member = AutoInboundSourceMember(
                    task_id="task",
                    plan_input_id=plan.id,
                    plan_revision=1,
                    rack_id="rack",
                    rack_array_index=0,
                )
                session.add(member)
                await session.flush()
            binding = DeviceBinding(
                device_id=1,
                device_code="ARM",
                device_version=1,
                work_line_id=12,
                work_line_version=1,
                device_role="EXPLICIT_TEST_ROLE",
                device_bindings={"EXPLICIT_TEST_ROLE": "ARM"},
                position_bindings={"RETURN_RACK": "P"},
                business_code="smt_auto",
            )
            authorization = RackAuthorization("INBOUND_MEMBER", member.id)
            original = replace(
                origin("AUTO_INBOUND_SOURCE"),
                source_ref=authorization.source_ref,
                initial_face=None,
                resources=asdict(binding),
            )
            ports = AutoRackPorts(dispatch)
            yield session, ports, dispatch, binding, authorization, original, member
            await session.rollback()
        # Only the test's independent copied metadata owns these extra tables.
        async with engine.begin() as connection:
            for table in sorted(
                metadata.tables.values(),
                key=lambda table: (
                    0 if table.name == "devices" else 1 if table.name == "device_routes" else 2,
                    -list(metadata.tables).index(table.key),
                ),
            ):
                if table.name != WorkLine.__tablename__:
                    await connection.run_sync(lambda sync, table=table: table.drop(sync))


async def test_current_member_grant_prepares_atomic_original_intent(rack_host):
    db, ports, dispatch, binding, auth, original, member = rack_host
    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    assert job == member.rack_job_id
    demand, handoff = await ports.facts(db, job_id=job)
    assert (demand.state, handoff.state) == ("CONTINUE", "CLEAR")
    assert len(demand.coverage) == 11 and all(c.anchor.key == ("task",) for c in demand.coverage)
    action = await ports.prepare(
        db, job_id=job, kind="ENTER", authorization=auth, face=None, original_binding=binding
    )
    assert action == member.preparation_action_id
    view = await dispatch.progress(db, job_id=job)
    assert view.actions[0].transport_task_id and view.actions[0].submit_message_id
    assert (
        await ports.prepare(
            db, job_id=job, kind="ENTER", authorization=auth, face=None, original_binding=binding
        )
        == action
    )


@pytest.mark.parametrize(
    "change",
    ["disabled", "line_version", "device_version", "point", "owner", "task", "rack", "face"],
)
async def test_identity_or_current_binding_drift_never_registers_intent(rack_host, change):
    db, ports, dispatch, binding, auth, original, member = rack_host
    if change == "disabled":
        (await db.get(WorkLine, 12)).is_enabled = False
    elif change == "line_version":
        (await db.get(WorkLine, 12)).version = 2
    elif change == "device_version":
        (await db.get(Device, 1)).version = 2
    elif change == "owner":
        (await db.get(WorkLine, 12)).business_code = "other"
    else:
        field = {"point": "point", "task": "task_id", "rack": "rack_id", "face": "initial_face"}[
            change
        ]
        original = replace(original, **{field: "OTHER"})
    await db.flush()
    assert await ports.register(db, original, authorization=auth, original_binding=binding) is None
    assert await dispatch.pending_upper_id(db, source_kinds=("AUTO_INBOUND_SOURCE",)) is None


async def test_withdrawal_blocks_new_prepare_without_swallowing_original_recovery(rack_host):
    db, ports, dispatch, binding, auth, original, member = rack_host
    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    member.withdrawn_at_ms = 2
    member.withdrawn_by_input_id = member.plan_input_id
    await db.flush()
    assert (
        await ports.prepare(
            db, job_id=job, kind="ENTER", authorization=auth, face=None, original_binding=binding
        )
        is None
    )
    assert not (await dispatch.progress(db, job_id=job)).actions
    demand, handoff = await ports.facts(db, job_id=job)
    assert demand.state == "UNKNOWN"  # A plan row is not withdrawal proof.
    assert (await ports.advance(db, job_id=job, now_ms=3)).pending


async def test_pending_old_original_work_protects_handoff_and_blocked_input_scope(rack_host):
    db, ports, dispatch, binding, auth, original, member = rack_host
    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    db.add(
        AutoBinWork(
            work_line_id=12,
            arrival_id="old",
            device_code="OLD",
            raw_bin_code="B",
            scanned_at=1,
            association="NO_TASK",
        )
    )
    await db.flush()
    demand, handoff = await ports.facts(db, job_id=job)
    assert (demand.state, handoff.state) == ("CONTINUE", "BLOCKED")
    assert (
        await ports.prepare(
            db, job_id=job, kind="ENTER", authorization=auth, face=None, original_binding=binding
        )
        is None
    )
    db.add(
        AutoTaskInput(
            task_id="task",
            operation="sorting.task.plan_delta@v1",
            operation_id="pending",
            request_timestamp=2,
            first_received_at_ms=2,
            effective_digest="p",
            contract_version="v1",
            effective_request={},
            disposition="BLOCKED",
            requested_revision=3,
        )
    )
    await db.flush()
    demand, handoff = await ports.facts(db, job_id=job)
    assert (demand.state, handoff.state) == ("CONTINUE", "BLOCKED")


async def test_cancelled_other_task_work_does_not_block_current_handoff(rack_host):
    db, ports, dispatch, binding, auth, original, member = rack_host
    old_task = AutoTask(
        task_id="old-task",
        business_type="inbound",
        work_line_id=12,
        workline_code="LINE",
        issued_operation_id="old-issued",
        issued_timestamp=2,
        issued_data={},
        status="CANCELLED",
        dispatch_sequence=2,
        plan_revision=1,
    )
    db.add(old_task)
    await db.flush()
    old_work = AutoBinWork(
        work_line_id=12,
        arrival_id="old-arrival",
        device_code="OLD",
        raw_bin_code="B-C",
        bin_code="B",
        scanned_at=2,
        task_id=old_task.task_id,
        business_type="inbound",
        association="TASK",
        pending=True,
    )
    db.add(old_work)
    await db.flush()
    db.add(
        AutoInboundDecisionRound(
            task_id=old_task.task_id,
            purpose="WORK_PLAN",
            bin_work_id=old_work.id,
            stage_key="old",
            round_no=1,
            operation="putaway.work_plan@v1",
            operation_id="old-plan",
            message_id=700,
            request_data={"task_id": old_task.task_id, "bin_code": "B", "scanned_at": 2},
            consumed_at_ms=2,
            unresolved=False,
        )
    )
    await db.flush()

    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    demand, handoff = await ports.facts(db, job_id=job)

    assert (demand.state, handoff.state) == ("CONTINUE", "CLEAR")


async def test_cancelled_task_releases_clear_inbound_source(rack_host):
    db, ports, dispatch, binding, auth, original, member = rack_host
    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    task = await db.get(AutoTask, "task")
    task.status = "CANCELLED"

    demand, handoff = await ports.facts(db, job_id=job)

    assert (demand.state, handoff.state) == ("NONE", "CLEAR")


@pytest.mark.parametrize("clear", [True, False])
async def test_cancelled_target_drops_demand_but_preserves_inflight_handoff(rack_host, clear):
    db, _, dispatch, binding, _, _, member = rack_host
    task = await db.get(AutoTask, "task")
    task.business_type = "outbound"
    task.status = "CANCELLED"
    member.rack_id = "RACK-1"
    plan = await db.get(AutoTaskInput, member.plan_input_id)
    plan.effective_request = {"target_rack": {"rack_id": "RACK-1", "rack_face": "90"}}
    await db.flush()

    class Outbound:
        async def target_clear(self, session, *, job_id):
            return clear

        async def target_demand(self, session, *, job, rows):
            return "CONTINUE"

    origin_target = replace(
        origin("AUTO_OUTBOUND_TARGET"),
        source_ref="FIRST_TARGET:1",
        task_id="task",
        rack_id="RACK-1",
        workline_code="LINE",
        point="P",
        resources=asdict(binding),
    )
    job = await dispatch.register(db, origin_target)
    ports = AutoRackPorts(dispatch, outbound=Outbound())

    demand, handoff = await ports.facts(db, job_id=job)

    assert (demand.state, handoff.state) == ("NONE", "CLEAR" if clear else "BLOCKED")


@pytest.mark.parametrize(
    "source_branch,old_obligation",
    [
        (branch, case)
        for branch in ("BIN_CELL", "RACK_SLOT")
        for case in [
            None,
            "PUT",
            "ALARM",
            "UNKNOWN_POSITION",
            "WAIT",
            "NO_WORK",
            "WRONG_OPERATION",
            "HTTP_ERROR",
            "WRONG_CODE",
            "MISSING_FIELDS",
            "WRONG_SUBJECT",
            "REPLAY_PENDING",
            "REPLAY_APPLIED",
            "ROLLBACK",
            "WRONG_FINAL_OPERATION",
            "WRONG_FINAL_SOURCE",
            "WRONG_FINAL_BARCODE",
            "INCOMPLETE_TARGET",
            "WRONG_TARGET_TYPE",
        ]
    ]
    + [
        ("BIN_CELL", case)
        for case in ("BIN_TYPE_BOOL", "BIN_TYPE_FLOAT", "BIN_TYPE_EMPTY", "BIN_TYPE_NULL")
    ]
    + [
        ("RACK_SLOT", case)
        for case in (
            "SOURCE_FAILED",
            "SOURCE_CANCELLED",
            "SOURCE_FAILED_WRONG_FACE",
            "SOURCE_CANCELLED_WRONG_POINT",
        )
    ],
)
async def test_final_plate_target_grant_can_rotate_but_never_overrides_old_facts(
    rack_host, old_obligation, source_branch
):
    from app.businesses.smt_auto.models import (
        AutoOutboundDecisionRound,
        AutoOutboundPlate,
    )
    from app.models import WorkLinePosition

    db, ports, dispatch, binding, auth, original, member = rack_host
    task = await db.get(AutoTask, "task")
    task.business_type = "outbound"
    plan = await db.get(AutoTaskInput, member.plan_input_id)
    plan.effective_request = {"target_rack": {"rack_id": "rack", "rack_face": "90"}}
    if source_branch == "RACK_SLOT":
        line = await db.get(WorkLine, 12)
        line.position_bindings = {**line.position_bindings, "SOURCE_TEST": "Q"}
        binding = replace(binding, position_bindings=dict(line.position_bindings))
        original = replace(original, resources=asdict(binding))
        db.add(WorkLinePosition(work_line_id=12, position_code="Q", capacity=None))
    first = RackAuthorization("FIRST_TARGET", plan.id)
    original = replace(
        original, source_kind="AUTO_OUTBOUND_TARGET", source_ref=first.source_ref, initial_face="90"
    )
    job = await ports.register(db, original, authorization=first, original_binding=binding)
    entry = await ports.prepare(
        db, job_id=job, kind="ENTER", authorization=first, face="90", original_binding=binding
    )
    assert entry
    view = await dispatch.progress(db, job_id=job)
    await apply_outcome(db, view.actions[-1], "SUCCEEDED")
    await ports.advance(db, job_id=job, now_ms=2)
    source_member, source_job, source_action = None, None, None
    if source_branch == "BIN_CELL":
        bin_ = AutoBinWork(
            work_line_id=12,
            task_id="task",
            arrival_id="bin",
            device_code="ARM",
            raw_bin_code="B",
            bin_code="B",
            scanned_at=1,
            association="TASK",
        )
        db.add(bin_)
        await db.flush()
        subject_fields = {"bin_work_id": bin_.id}
        ready = {
            "result": "READY",
            "cell_id": "B1",
            "cell_index": 1,
            "bin_type": "TYPE-8",
            "reel_layer": 1,
            "reel_thickness": 20,
            "size_inch": 15,
            "reel_diameter": 15,
            "trace_id": "trace-bin",
            "diagnostic": {"peer": True},
        }
        grant_request = {"task_id": "task", "bin_code": "B", "scanned_at": 1}
        source_locator = {"type": "BIN_CELL", "bin_code": "B", "cell_id": "B1"}
        final_request = {
            "task_id": "task",
            "bin_code": "B",
            "cell_id": "B1",
            "barcode": "BARCODE",
            "scanned_at": 3,
        }
    else:
        source_member = AutoOutboundSourceMember(
            task_id="task",
            plan_input_id=plan.id,
            plan_revision=1,
            rack_id="source",
            rack_face="90",
            rack_array_index=0,
        )
        db.add(source_member)
        await db.flush()
        source_auth = RackAuthorization("OUTBOUND_MEMBER", source_member.id)
        source_origin = replace(
            original,
            source_kind="AUTO_OUTBOUND_RETURN",
            source_ref=source_auth.source_ref,
            rack_id="source",
            point="Q",
            cycle_id=origin().cycle_id,
        )
        source_job = await ports.register(
            db, source_origin, authorization=source_auth, original_binding=binding
        )
        source_action = await ports.prepare(
            db,
            job_id=source_job,
            kind="ENTER",
            authorization=source_auth,
            face="90",
            original_binding=binding,
        )
        source_view = await dispatch.progress(db, job_id=source_job)
        source_status = (
            "FAILED"
            if old_obligation in ("SOURCE_FAILED", "SOURCE_FAILED_WRONG_FACE")
            else "CANCELLED"
            if old_obligation in ("SOURCE_CANCELLED", "SOURCE_CANCELLED_WRONG_POINT")
            else "SUCCEEDED"
        )
        await apply_outcome(
            db,
            source_view.actions[-1],
            source_status,
            point="OUTSIDE" if old_obligation == "SOURCE_CANCELLED_WRONG_POINT" else "Q",
            rack_id="source",
            arrival_face="270" if old_obligation == "SOURCE_FAILED_WRONG_FACE" else None,
        )
        await ports.advance(db, job_id=source_job, now_ms=2)
        subject_fields = {"source_preparation_action_id": source_action}
        ready = {
            "result": "READY",
            "rack_id": "source",
            "rack_face": "90",
            "slot_id": "S1",
            "rack_layer": 1,
            "rack_column": 1,
            "reel_thickness": 20,
            "size_inch": 15,
            "reel_diameter": 15,
            "trace_id": "trace-rack",
            "diagnostic": {"peer": True},
        }
        grant_request = {"task_id": "task", "rack_id": "source", "rack_face": "90", "arrived_at": 2}
        source_locator = {
            "type": "RACK_SLOT",
            "rack_id": "source",
            "rack_face": "90",
            "slot_id": "S1",
        }
        final_request = {
            "task_id": "task",
            "rack_id": "source",
            "rack_face": "90",
            "slot_id": "S1",
            "barcode": "BARCODE",
            "scanned_at": 3,
        }
    grant = AutoOutboundDecisionRound(
        task_id="task",
        purpose="WORK_PLAN",
        **subject_fields,
        stage_key="grant",
        round_no=1,
        operation="outbound.bin.work_plan@v1"
        if source_branch == "BIN_CELL"
        else "outbound.return_rack.work_plan@v1",
        operation_id="grant",
        message_id=600,
        request_data=grant_request,
        response_snapshot={"http_status": 200, "code": "DECIDED", "data": ready},
        consumed_at_ms=2,
        unresolved=False,
    )
    db.add(grant)
    await db.flush()
    target = {
        "type": "RACK_SLOT",
        "rack_id": "rack",
        "rack_face": "270",
        "slot_id": "S",
        "rack_layer": 1,
        "rack_column": 1,
    }
    plate = AutoOutboundPlate(
        task_id="task",
        bin_work_id=bin_.id if source_branch == "BIN_CELL" else None,
        source_member_id=source_member.id if source_member else None,
        source_rack_job_id=source_job,
        source_preparation_action_id=source_action,
        grant_kind="WORK_PLAN",
        grant_operation_id=grant.operation_id,
        work_line_id=1,
        workline_code="AUTO",
        task_type="AUTO",
        plan_revision=1,
        grant_round_id=grant.id,
        grant_snapshot=ready,
        source_locator=source_locator,
        barcode="BARCODE",
        scanned_at_ms=3,
        source_params={},
        source_arrival_snapshot={},
        pick_call_key="pick",
        target_rack_job_id=job,
        target_snapshot=target,
    )
    db.add(plate)
    await db.flush()
    decision = AutoOutboundDecisionRound(
        task_id="task",
        purpose="MATERIAL_DECIDE",
        plate_id=plate.id,
        stage_key="plate",
        round_no=1,
        operation="outbound.bin.material.decide@v1"
        if source_branch == "BIN_CELL"
        else "outbound.rackslot.material.decide@v1",
        operation_id="final",
        message_id=601,
        request_data=final_request,
        response_snapshot={
            "http_status": 200,
            "code": "DECIDED",
            "data": {"result": "ACCEPT", "target_locator": target, "target_preparation": "ROTATE"},
        },
        consumed_at_ms=3,
        unresolved=False,
    )
    db.add(decision)
    await db.flush()
    plate.final_decision_round_id = decision.id
    if old_obligation in ("PUT", "ALARM"):
        plate.put_call_key = "put"
        plate.put_command_code = "original-put"
        plate.put_result_snapshot = {"status": "FAILED"} if old_obligation == "ALARM" else None
    elif old_obligation == "UNKNOWN_POSITION":
        # Public unknown original result leaves no applied current position proof.
        await apply_outcome(db, view.actions[-1], "FAILED", revision=2)
        await ports.advance(db, job_id=job, now_ms=4)
    invalid_bin_types = {
        "BIN_TYPE_BOOL": True,
        "BIN_TYPE_FLOAT": 3.0,
        "BIN_TYPE_EMPTY": "",
        "BIN_TYPE_NULL": None,
    }
    invalid = old_obligation in invalid_bin_types or old_obligation in (
        "WAIT",
        "NO_WORK",
        "WRONG_OPERATION",
        "HTTP_ERROR",
        "WRONG_CODE",
        "MISSING_FIELDS",
        "WRONG_SUBJECT",
        "WRONG_FINAL_OPERATION",
        "WRONG_FINAL_SOURCE",
        "WRONG_FINAL_BARCODE",
        "INCOMPLETE_TARGET",
        "WRONG_TARGET_TYPE",
    )
    if old_obligation in invalid_bin_types:
        data = {**ready, "bin_type": invalid_bin_types[old_obligation]}
        grant.response_snapshot = {**grant.response_snapshot, "data": data}
        plate.grant_snapshot = data
    elif old_obligation in ("WAIT", "NO_WORK"):
        data = {"result": old_obligation}
        if old_obligation == "WAIT":
            data["retry_after_ms"] = 1000
        grant.response_snapshot = {**grant.response_snapshot, "data": data}
        plate.grant_snapshot = data
    elif old_obligation == "WRONG_OPERATION":
        grant.operation = (
            "outbound.return_rack.work_plan@v1"
            if source_branch == "BIN_CELL"
            else "outbound.bin.work_plan@v1"
        )
    elif old_obligation == "HTTP_ERROR":
        grant.response_snapshot = {**grant.response_snapshot, "http_status": 503}
    elif old_obligation == "WRONG_CODE":
        grant.response_snapshot = {**grant.response_snapshot, "code": "UNAVAILABLE"}
    elif old_obligation == "MISSING_FIELDS":
        grant.response_snapshot = {**grant.response_snapshot, "data": {"result": "READY"}}
        plate.grant_snapshot = {"result": "READY"}
    elif old_obligation == "WRONG_SUBJECT":
        grant.request_data = {**grant.request_data, "bin_code": "OTHER"}
    if old_obligation == "WRONG_FINAL_OPERATION":
        decision.operation = (
            "outbound.rackslot.material.decide@v1"
            if source_branch == "BIN_CELL"
            else "outbound.bin.material.decide@v1"
        )
    elif old_obligation == "WRONG_FINAL_SOURCE":
        decision.request_data = {
            **decision.request_data,
            "cell_id" if source_branch == "BIN_CELL" else "slot_id": "OTHER",
        }
    elif old_obligation == "WRONG_FINAL_BARCODE":
        decision.request_data = {**decision.request_data, "barcode": "OTHER"}
    elif old_obligation in ("INCOMPLETE_TARGET", "WRONG_TARGET_TYPE"):
        target = dict(target)
        if old_obligation == "INCOMPLETE_TARGET":
            del target["rack_column"]
        else:
            target["type"] = "BIN_CELL"
        plate.target_snapshot = target
        decision.response_snapshot = {
            **decision.response_snapshot,
            "data": {**decision.response_snapshot["data"], "target_locator": target},
        }
    await db.flush()
    source_invalid = isinstance(old_obligation, str) and old_obligation.startswith("SOURCE_")
    if invalid or source_invalid:
        assert (await ports.facts(db, job_id=job))[1].state != "CLEAR"
    intent_count = await db.scalar(select(func.count()).select_from(ReliableMessage))
    nested = await db.begin_nested() if old_obligation == "ROLLBACK" else None
    rotation_auth = RackAuthorization("PLATE_TARGET", plate.id)
    rotation = await ports.prepare(
        db,
        job_id=job,
        kind="ROTATE",
        authorization=rotation_auth,
        face="270",
        original_binding=binding,
    )
    current = await dispatch.progress(db, job_id=job)
    if old_obligation in (None, "REPLAY_PENDING", "REPLAY_APPLIED", "ROLLBACK"):
        assert rotation and rotation == plate.target_preparation_action_id
        assert current.actions[-1].kind == "ROTATE"
        assert current.actions[-1].source_ref == rotation_auth.source_ref
        assert current.actions[-1].submit_message_id
        if old_obligation in ("REPLAY_PENDING", "REPLAY_APPLIED"):
            if old_obligation == "REPLAY_APPLIED":
                await apply_outcome(db, current.actions[-1], "SUCCEEDED")
                await ports.advance(db, job_id=job, now_ms=5)
            replay_count = await db.scalar(select(func.count()).select_from(ReliableMessage))
            repeated = await ports.prepare(
                db,
                job_id=job,
                kind="ROTATE",
                authorization=rotation_auth,
                face="270",
                original_binding=binding,
            )
            assert repeated == rotation
            assert (
                await db.scalar(select(func.count()).select_from(ReliableMessage)) == replay_count
            )
            after = await dispatch.progress(db, job_id=job)
            assert len(after.actions) == len(current.actions)
            assert after.actions[-1].submit_message_id == current.actions[-1].submit_message_id
        if nested is not None:
            await nested.rollback()
            await db.refresh(plate)
            assert plate.target_preparation_action_id is None
            assert (
                await db.scalar(select(func.count()).select_from(ReliableMessage)) == intent_count
            )
            assert len((await dispatch.progress(db, job_id=job)).actions) == 1
    else:
        assert rotation is None
        assert len(current.actions) == 1
        assert await db.scalar(select(func.count()).select_from(ReliableMessage)) == intent_count


async def test_partial_withdrawal_keeps_demand_and_complete_original_scope_can_close(rack_host):
    db, ports, dispatch, binding, auth, original, member = rack_host
    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    task = await db.get(AutoTask, "task")
    task.plan_revision = 2
    plan = AutoTaskInput(
        task_id="task",
        operation="sorting.task.plan_delta@v1",
        operation_id="plan-2",
        request_timestamp=2,
        first_received_at_ms=2,
        effective_digest="d2",
        contract_version="v1",
        effective_request={"added_source_racks": [{"rack_id": "rack"}]},
        disposition="APPLIED",
        applied_plan_revision=2,
    )
    db.add(plan)
    await db.flush()
    second = AutoInboundSourceMember(
        task_id="task",
        plan_input_id=plan.id,
        plan_revision=2,
        rack_id="rack",
        rack_array_index=0,
        rack_job_id=job,
    )
    cancellation = AutoTaskInput(
        task_id="task",
        operation="sorting.task.cancel@v1",
        operation_id="withdraw",
        request_timestamp=3,
        first_received_at_ms=3,
        effective_digest="w",
        contract_version="v1",
        effective_request={
            "cancel_scope": "PLAN_MEMBERS",
            "source_racks": [
                {"plan_revision": 1, "rack_id": "rack"},
                {"plan_revision": 2, "rack_id": "rack"},
            ],
        },
        disposition="APPLIED",
    )
    db.add_all([second, cancellation])
    await db.flush()
    member.withdrawn_by_input_id, member.withdrawn_at_ms = cancellation.id, 3
    await db.flush()
    assert (await ports.facts(db, job_id=job))[0].state == "CONTINUE"
    second.withdrawn_by_input_id, second.withdrawn_at_ms = cancellation.id, 3
    await db.flush()
    demand, handoff = await ports.facts(db, job_id=job)
    assert (demand.state, handoff.state) == ("NONE", "CLEAR")
    assert (
        await ports.prepare(
            db, job_id=job, kind="ENTER", authorization=auth, face=None, original_binding=binding
        )
        is None
    )


@pytest.mark.parametrize("gate", ["disabled", "line_version", "predecessor"])
async def test_return_arrival_keeps_first_original_confirmation(rack_host, monkeypatch, gate):
    db, ports, dispatch, binding, _, original, inbound = rack_host
    (await db.get(AutoTask, "task")).business_type = "outbound"
    plan = await db.get(AutoTaskInput, inbound.plan_input_id)
    plan.effective_request = {"added_direct_pick_sources": [{"rack_id": "rack", "rack_face": "90"}]}
    member = AutoOutboundSourceMember(
        task_id="task",
        plan_input_id=plan.id,
        plan_revision=1,
        rack_id="rack",
        rack_face="90",
        rack_array_index=0,
    )
    db.add(member)
    await db.flush()
    auth = RackAuthorization("OUTBOUND_MEMBER", member.id)
    original = replace(
        original, source_kind="AUTO_OUTBOUND_RETURN", source_ref=auth.source_ref, initial_face="90"
    )
    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    entry = await ports.prepare(
        db, job_id=job, kind="ENTER", authorization=auth, face="90", original_binding=binding
    )
    assert entry == member.preparation_action_id
    view = await dispatch.progress(db, job_id=job)
    await apply_outcome(db, view.actions[-1], "SUCCEEDED")

    line = await db.get(WorkLine, 12)
    transport = dispatch.capabilities.transport
    read_predecessors = transport.list_unclosed_predecessors

    async def incomplete(session, **scope):
        return replace(await read_predecessors(session, **scope), complete=False)

    if gate == "disabled":
        line.is_enabled = False
    elif gate == "line_version":
        line.version += 1
    else:
        monkeypatch.setattr(transport, "list_unclosed_predecessors", incomplete)
    view = await ports.advance(db, job_id=job, now_ms=10)
    assert view.position_action_id == entry
    assert view.actions[-1].phase == "APPLIED"
    assert view.review_reason == ("UNRESOLVED_PREDECESSOR" if gate == "predecessor" else None)
    assert member.arrived_at_ms == 10
    assert member.status == "ACTIVE" and member.arrival_state == "ARRIVED"

    line.is_enabled, line.version = True, binding.work_line_version
    monkeypatch.setattr(transport, "list_unclosed_predecessors", read_predecessors)
    recovered = await ports.advance(db, job_id=job, now_ms=20)
    assert recovered.review_reason is None
    assert recovered.position_action_id == entry
    assert member.arrived_at_ms == 10


@pytest.mark.parametrize("gate", ["disabled", "line_version", "point_role", "arm_version"])
async def test_departure_waits_for_current_admission_and_consumes_original_decision(
    rack_host, gate
):
    db, ports, dispatch, binding, auth, original, member = rack_host
    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    await ports.prepare(
        db, job_id=job, kind="ENTER", authorization=auth, face=None, original_binding=binding
    )
    view = await dispatch.progress(db, job_id=job)
    await apply_outcome(db, view.actions[-1], "SUCCEEDED")
    cancellation = AutoTaskInput(
        task_id="task",
        operation="sorting.task.cancel@v1",
        operation_id="withdraw",
        request_timestamp=2,
        first_received_at_ms=2,
        effective_digest="w",
        contract_version="v1",
        effective_request={
            "cancel_scope": "PLAN_MEMBERS",
            "source_racks": [{"plan_revision": 1, "rack_id": "rack"}],
        },
        disposition="APPLIED",
    )
    db.add(cancellation)
    await db.flush()
    member.withdrawn_by_input_id, member.withdrawn_at_ms = cancellation.id, 2
    member.status = "CANCELLED"

    async def source_clear(session, *, job_id):
        return True

    ports = AutoRackPorts(dispatch, inbound=SimpleNamespace(source_clear=source_clear))
    root = (await ports.advance(db, job_id=job, now_ms=3)).actions[-1]
    assert root.kind == "DEPARTURE_DECIDE"
    assert member.departure_state == "WAITING" and member.departure_job_id == job
    await respond(
        db,
        root.decision_operation_id,
        200,
        "DECIDED",
        {"result": "READY", "rack_destination": {"type": "ZONE", "location_code": "Z"}},
    )
    intent_count = await db.scalar(select(func.count()).select_from(ReliableMessage))
    line = await db.get(WorkLine, 12)
    arm = await db.get(Device, binding.device_id)
    if gate == "disabled":
        line.is_enabled = False
    else:
        line.version += 1
        if gate == "line_version":
            line.device_bindings = {**line.device_bindings, "PLATFORM_SCANNER": "scanner"}
            line.position_bindings = {**line.position_bindings, "TRANSFER_RACK": "other"}
        elif gate == "point_role":
            line.position_bindings = {"TRANSFER_RACK": original.point}
        else:
            arm.version += 1
    resumed = await ports.advance(db, job_id=job, now_ms=4)
    if gate != "line_version":
        assert [(a.kind, a.phase) for a in resumed.actions] == [
            ("ENTER", "APPLIED"),
            ("DEPARTURE_DECIDE", "READY"),
        ]
        assert resumed.actions[-1].id == root.id
        assert resumed.actions[-1].decision_consumed_at_ms == 4
        assert await db.scalar(select(func.count()).select_from(ReliableMessage)) == intent_count
        line.is_enabled = True
        line.position_bindings = binding.position_bindings
        arm.version = binding.device_version
        resumed = await ports.advance(db, job_id=job, now_ms=5)
    assert resumed.origin.resources == asdict(binding)
    depart = resumed.actions[-1]
    assert depart.kind == "DEPART"
    assert depart.previous_action_id == root.id
    assert member.departure_action_id == depart.id and member.departure_state == "READY"
    assert member.departure_submit_operation_id == depart.submit_operation_id
    assert member.departure_submit_message_id == depart.submit_message_id
    assert await db.scalar(select(func.count()).select_from(ReliableMessage)) == intent_count + 1

    line.is_enabled = False
    await respond(
        db,
        depart.submit_operation_id,
        202,
        "RECEIVED",
        {"transport_task_id": depart.transport_task_id},
    )
    completed = await ports.advance(db, job_id=job, now_ms=6)
    assert completed.state == "COMPLETED"
    assert completed.actions[-1].id == depart.id
    assert member.departure_state == "CLOSED" and member.departure_result_ref
    assert member.departure_basis == completed.actions[-1].acceptance_basis
    assert member.status == "CANCELLED" and member.withdrawn_by_input_id == cancellation.id


async def test_new_arrival_releases_previous_sorting_rack_projection(rack_host, monkeypatch):
    db, ports, dispatch, _, _, _, member = rack_host
    previous = AutoInboundSourceMember(
        task_id="task",
        plan_input_id=member.plan_input_id,
        plan_revision=1,
        rack_id="previous",
        rack_array_index=1,
        rack_job_id="previous-job",
        arrived_at_ms=10,
        status="ACTIVE",
        pending=True,
    )
    db.add(previous)
    await db.flush()

    async def jobs(session, **kwargs):
        return (
            SimpleNamespace(id="previous-job"),
            SimpleNamespace(id="current-job"),
        )

    monkeypatch.setattr(dispatch, "jobs", jobs)
    await ports._supersede_point_members(
        db,
        work_line_id=12,
        point="P",
        current_job_id="current-job",
        current_action_id="current-action",
        now_ms=20,
    )

    assert previous.status == "SUPERSEDED"
    assert not previous.pending
    assert previous.terminal_basis == {
        "kind": "POINT_SUPERSEDED",
        "point": "P",
        "superseded_by_rack_job_id": "current-job",
        "superseded_by_action_id": "current-action",
        "observed_at_ms": 20,
    }


async def test_target_arrival_releases_previous_sorting_rack_projection(rack_host, monkeypatch):
    db, ports, dispatch, binding, _, _, member = rack_host
    task = await db.get(AutoTask, "task")
    task.business_type = "outbound"
    plan = await db.get(AutoTaskInput, member.plan_input_id)
    plan.effective_request = {"target_rack": {"rack_id": "target", "rack_face": "90"}}
    current = TargetRack(
        task_id="task",
        plan_input_id=plan.id,
        plan_revision=1,
        rack_id="target",
        rack_face="90",
        rack_array_index=0,
        status="PLANNED",
        pending=True,
    )
    previous = TargetRack(
        task_id="task",
        plan_input_id=plan.id,
        plan_revision=1,
        rack_id="previous",
        rack_face="90",
        rack_array_index=0,
        rack_job_id="previous-job",
        arrived_at_ms=10,
        status="ACTIVE",
        pending=True,
    )
    db.add_all((current, previous))
    await db.flush()

    authorization = RackAuthorization("FIRST_TARGET", plan.id)
    original = replace(
        origin("AUTO_OUTBOUND_TARGET"),
        source_ref=authorization.source_ref,
        task_id="task",
        rack_id="target",
        point="P",
        initial_face="90",
        resources=asdict(binding),
    )
    job = await ports.register(db, original, authorization=authorization, original_binding=binding)
    assert current.rack_job_id == job
    action = await ports.prepare(
        db,
        job_id=job,
        kind="ENTER",
        authorization=authorization,
        face="90",
        original_binding=binding,
    )
    assert action
    view = await dispatch.progress(db, job_id=job)
    await apply_outcome(db, view.actions[-1], "SUCCEEDED", rack_id="target")

    point = PointRef("smt_auto", 12, job, "target", "P")
    coverage = (await ports.facts(db, job_id=job))[0].coverage

    demand_state = ["CONTINUE"]

    async def facts(session, *, job_id):
        return PointDemand(point, demand_state[0], coverage), DirectHandoff(
            point, "CLEAR", coverage
        )

    async def jobs(session, **kwargs):
        return (
            SimpleNamespace(
                id="previous-job", actual_position={"kind": "RACK_POSITION", "location_code": "P"}
            ),
            SimpleNamespace(
                id=job, actual_position={"kind": "RACK_POSITION", "location_code": "P"}
            ),
        )

    monkeypatch.setattr(ports, "facts", facts)
    monkeypatch.setattr(dispatch, "jobs", jobs)
    await ports.advance(db, job_id=job, now_ms=20)

    assert previous.status == "SUPERSEDED"
    assert not previous.pending
    assert current.preparation_action_id == action
    assert current.arrived_at_ms == 20
    assert current.arrival_state == "ARRIVED"
    assert current.status == "ACTIVE"
    assert current.pending

    async def target_reports_closed(session, *, job_id):
        return True

    ports.outbound = SimpleNamespace(target_reports_closed=target_reports_closed)
    demand_state[0] = "NONE"
    progressed = await ports.advance(db, job_id=job, now_ms=21)
    root = progressed.actions[-1]
    assert root.kind == "DEPARTURE_DECIDE"
    await respond(
        db,
        root.decision_operation_id,
        200,
        "DECIDED",
        {"result": "READY", "rack_destination": {"type": "ZONE", "location_code": "Z"}},
    )
    departure = (await ports.advance(db, job_id=job, now_ms=22)).actions[-1]
    assert departure.kind == "DEPART"
    await respond(
        db,
        departure.submit_operation_id,
        202,
        "RECEIVED",
        {"transport_task_id": departure.transport_task_id},
    )
    closed = await ports.advance(db, job_id=job, now_ms=23)
    assert closed.state == "COMPLETED" and not closed.pending
    assert current.status == "COMPLETED"
    assert not current.pending
    assert current.departure_state == "CLOSED"
    assert current.completion_basis == {
        "kind": "DEPARTURE_ACK",
        "departure_job_id": job,
        "departure_action_id": departure.id,
        "observed_at_ms": 23,
    }


async def test_departure_ack_closes_active_sorting_rack_lifecycle(rack_host):
    db, ports, dispatch, binding, auth, original, member = rack_host
    job = await ports.register(db, original, authorization=auth, original_binding=binding)
    await ports.prepare(
        db, job_id=job, kind="ENTER", authorization=auth, face=None, original_binding=binding
    )
    entry = (await dispatch.progress(db, job_id=job)).actions[-1]
    await apply_outcome(db, entry, "SUCCEEDED")
    await ports.advance(db, job_id=job, now_ms=2)
    assert member.status == "ACTIVE" and member.arrival_state == "ARRIVED"

    async def source_clear(session, *, job_id):
        return True

    async def source_exhausted(session, **kwargs):
        return True

    inbound = SimpleNamespace(
        source_clear=source_clear,
        work_plans=SimpleNamespace(inbound_source_exhausted=source_exhausted),
    )
    ports = AutoRackPorts(dispatch, inbound=inbound)
    root = (await ports.advance(db, job_id=job, now_ms=3)).actions[-1]
    assert root.kind == "DEPARTURE_DECIDE"
    await respond(
        db,
        root.decision_operation_id,
        200,
        "DECIDED",
        {"result": "READY", "rack_destination": {"type": "ZONE", "location_code": "Z"}},
    )
    departure = (await ports.advance(db, job_id=job, now_ms=4)).actions[-1]
    assert departure.kind == "DEPART"
    await respond(
        db,
        departure.submit_operation_id,
        202,
        "RECEIVED",
        {"transport_task_id": departure.transport_task_id},
    )
    closed = await ports.advance(db, job_id=job, now_ms=5)
    assert closed.state == "COMPLETED" and not closed.pending
    assert member.status == "COMPLETED"
    assert not member.pending
    assert member.completion_basis == {
        "kind": "DEPARTURE_ACK",
        "departure_job_id": job,
        "departure_action_id": departure.id,
        "observed_at_ms": 5,
    }
    assert member.assignment_kind == "INBOUND_SOURCE_RACK"
    assert len((await dispatch.progress(db, job_id=job)).actions) == 3
    assert job not in await dispatch.runnable_auto_ids(db)

    await ports.advance(db, job_id=job, now_ms=6)
    assert member.status == "COMPLETED" and not member.pending


async def test_rack_arrivals_follow_observation_order_without_plan_order_gate(rack_host):
    db, ports, dispatch, binding, auth, original, first = rack_host
    plan = await db.get(AutoTaskInput, first.plan_input_id)
    plan.effective_request = {"added_source_racks": [{"rack_id": "rack"}, {"rack_id": "rack-b"}]}
    second = AutoInboundSourceMember(
        task_id="task",
        plan_input_id=plan.id,
        plan_revision=1,
        rack_id="rack-b",
        rack_array_index=1,
    )
    db.add(second)
    await db.flush()
    second_auth = RackAuthorization("INBOUND_MEMBER", second.id)
    second_origin = replace(
        original,
        rack_id="rack-b",
        source_ref=second_auth.source_ref,
        cycle_id=str(uuid7()),
    )

    second_job = await ports.register(
        db, second_origin, authorization=second_auth, original_binding=binding
    )
    second_action = await ports.prepare(
        db,
        job_id=second_job,
        kind="ENTER",
        authorization=second_auth,
        face=None,
        original_binding=binding,
    )
    await apply_outcome(
        db,
        (await dispatch.progress(db, job_id=second_job)).actions[-1],
        "SUCCEEDED",
        rack_id="rack-b",
    )
    action = (await dispatch.progress(db, job_id=second_job)).actions[-1]
    transport = await db.scalar(
        select(TransportTask).where(TransportTask.transport_task_id == action.transport_task_id)
    )
    assert transport is not None
    transport.applied_outcome = {**transport.applied_outcome, "arrival_face": None}
    await db.flush()
    await ports.advance(db, job_id=second_job, now_ms=10)
    assert second_action and second.arrived_at_ms == 10 and second.status == "ACTIVE"

    first_job = await ports.register(db, original, authorization=auth, original_binding=binding)
    await ports.prepare(
        db, job_id=first_job, kind="ENTER", authorization=auth, face=None, original_binding=binding
    )
    await apply_outcome(
        db, (await dispatch.progress(db, job_id=first_job)).actions[-1], "SUCCEEDED"
    )
    first_action = (await dispatch.progress(db, job_id=first_job)).actions[-1]
    first_transport = await db.scalar(
        select(TransportTask).where(
            TransportTask.transport_task_id == first_action.transport_task_id
        )
    )
    first_transport.applied_outcome = {**first_transport.applied_outcome, "arrival_face": None}
    await db.flush()
    await ports.advance(db, job_id=first_job, now_ms=20)
    assert first.arrived_at_ms == 20 and first.status == "ACTIVE"
    assert second.status == "SUPERSEDED" and not second.pending
    assert (await dispatch.progress(db, job_id=second_job)).id == second_job


async def test_new_task_arrival_supersedes_old_projection_without_cross_task_block(rack_host):
    db, ports, dispatch, binding, auth, original, current = rack_host
    old_task = AutoTask(
        task_id="old-task",
        business_type="inbound",
        work_line_id=12,
        workline_code="LINE",
        issued_operation_id="old-issued",
        issued_timestamp=1,
        issued_data={},
        status="CANCELLED",
        dispatch_sequence=1,
        plan_revision=1,
        prepare_accepted_at_ms=1,
        closed_at_ms=2,
        direct_obligations_closed_at_ms=2,
        pending=False,
    )
    db.add(old_task)
    await db.flush()
    old_plan = AutoTaskInput(
        task_id="old-task",
        operation="sorting.task.plan_delta@v1",
        operation_id="old-plan",
        request_timestamp=1,
        first_received_at_ms=1,
        effective_digest="old",
        contract_version="v1",
        effective_request={"added_source_racks": [{"rack_id": "old-rack"}]},
        disposition="APPLIED",
        applied_plan_revision=1,
    )
    db.add(old_plan)
    await db.flush()
    old_member = AutoInboundSourceMember(
        task_id="old-task",
        plan_input_id=old_plan.id,
        plan_revision=1,
        rack_id="old-rack",
        rack_array_index=0,
        arrived_at_ms=5,
        status="ACTIVE",
    )
    db.add(old_member)
    await db.flush()
    old_auth = RackAuthorization("INBOUND_MEMBER", old_member.id)
    old_origin = replace(
        original,
        task_id="old-task",
        rack_id="old-rack",
        source_ref=old_auth.source_ref,
        cycle_id=str(uuid7()),
    )
    old_job = await dispatch.register(db, old_origin)
    old_member.rack_job_id = old_job
    await db.flush()

    current_job = await ports.register(db, original, authorization=auth, original_binding=binding)
    await ports.prepare(
        db,
        job_id=current_job,
        kind="ENTER",
        authorization=auth,
        face=None,
        original_binding=binding,
    )
    await apply_outcome(
        db, (await dispatch.progress(db, job_id=current_job)).actions[-1], "SUCCEEDED"
    )
    current_action = (await dispatch.progress(db, job_id=current_job)).actions[-1]
    current_transport = await db.scalar(
        select(TransportTask).where(
            TransportTask.transport_task_id == current_action.transport_task_id
        )
    )
    current_transport.applied_outcome = {
        **current_transport.applied_outcome,
        "arrival_face": None,
    }
    await db.flush()
    await ports.advance(db, job_id=current_job, now_ms=10)

    assert current.status == "ACTIVE"
    assert old_member.status == "SUPERSEDED" and not old_member.pending
    assert (await dispatch.progress(db, job_id=old_job)).id == old_job
    assert old_job in await dispatch.runnable_auto_ids(db)
