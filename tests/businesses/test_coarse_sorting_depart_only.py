"""Only-depart scheduling and independent idle release through original public ports."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from app.businesses._components.rack_dispatch.contracts import (
    Coverage,
    DirectHandoff,
    FactRef,
    JobOrigin,
    PointDemand,
    PointRef,
)
from app.businesses._components.rack_dispatch.service import RackDispatch
from app.businesses.coarse_sorting.ecs_command import MoveForward, MoveToNg, PutToBin
from app.businesses.coarse_sorting.models import RackPreparation
from app.core.identifiers import uuid7
from app.integrations.ecs_command import compile_commands
from app.integrations.wms_transport import TransportCaller, TransportService
from app.models import TransportTask, WorkLine, WorkLinePosition
from app.reliable import ScopeRef
from app.services.device_routes import DeviceRoutes
from tests.helpers import (
    allocated,
    deliver_transport_callback,
    enable_racks,
    reach_allocate,
    reach_move,
)


async def fresh_allocate(flow, *, timestamp=1793206799001):
    assert (
        await flow.post(flow.event(timestamp=timestamp, changes={"thickness_mm": 20}))
    ).status_code == 200
    row = (await flow.rows())[-1]
    assert await flow.service.advance(row["id"]) == "AWAITING_VALIDATION_RESULT"
    await flow.dispatch()
    assert await flow.service.advance(row["id"]) == "AWAITING_MOVE_RESULT"
    row = (await flow.rows())[-1]
    await flow.dispatch()
    assert (await flow.result(row)).status_code == 200
    assert await flow.service.advance(row["id"]) == "AWAITING_ALLOCATION_RESULT"
    await flow.dispatch()
    return row


async def depart_only(flow):
    flow.peer.allocate = {
        "result": "DEPART_REQUIRED",
        "workline_code": flow.workline,
        "current_rack": {"rack_id": "OLD"},
    }
    row = await reach_allocate(flow)
    enable_racks(flow)
    assert await flow.service.advance(row["id"]) == "AWAITING_RACK"
    row = (await flow.rows())[0]
    return row, row["rack_preparation_id"]


async def accept_departure(flow, prep, destination="ZONE"):
    flow.peer.departure = {
        "result": "READY",
        "rack_destination": {"type": destination, "location_code": "DEST"},
    }
    assert await flow.service.advance_preparation(prep) == "AWAITING_DEPARTURE_RESULT"
    await flow.dispatch()
    assert await flow.service.advance_preparation(prep) == "AWAITING_RACK_ACCEPTANCE"
    await flow.dispatch()
    assert await flow.service.advance_preparation(prep) == "DEPART_ACCEPTED"


@pytest.mark.parametrize("mode", ["DEPART_REQUIRED", "REPLACE_REQUIRED"])
async def test_normal_reel_completes_after_rack_change_while_ng_closes_independently(rack, mode):
    flow = rack
    ng_location = "STATION_NG_PLATFORM1"
    bindings, annexes = compile_commands(MoveForward, MoveToNg, PutToBin)
    flow.commands.annexes = annexes
    flow.commands.routes = DeviceRoutes(bindings, annexes=annexes)
    enable_racks(flow)
    flow.service = replace(flow.service, ng_locations={flow.workline: ng_location})
    async with flow.factory.begin() as session:
        line = await session.get(WorkLine, flow.line_ids[0])
        line.position_bindings = {**line.position_bindings, "NG_COMPLETION": ng_location}
    flow.runtime.services["coarse_sorting"] = flow.service
    sweep = flow.service.scan_pending
    flow.runtime.progressions["coarse_sorting"] = sweep

    incoming = {"rack_id": "NEW", "target_face": "90"}
    flow.peer.allocate = {
        "result": mode,
        "workline_code": flow.workline,
        "current_rack": {"rack_id": "OLD"},
        **({"incoming_rack": incoming} if mode == "REPLACE_REQUIRED" else {}),
    }
    normal = await reach_allocate(flow)
    assert await flow.service.advance(normal["id"]) == "AWAITING_RACK"
    prep = (await flow.rows())[0]["rack_preparation_id"]
    if mode == "DEPART_REQUIRED":
        await accept_departure(flow, prep)
        flow.peer.allocate = {"result": "WAIT", "workline_code": flow.workline}
        assert await flow.service.advance(normal["id"]) == "AWAITING_ALLOCATION_RESULT"
        assert await flow.dispatch() == 1
        assert await flow.service.advance(normal["id"]) == "NO_AVAILABLE_RACK"
        assert await flow.dispatch() == 0
        assert len(flow.peer.transports) == 1
        flow.now += timedelta(seconds=6)
        flow.peer.allocate = {
            "result": "REPLENISH_REQUIRED",
            "workline_code": flow.workline,
            "incoming_rack": incoming,
        }
        assert await flow.service.advance(normal["id"]) == "AWAITING_ALLOCATION_RESULT"
        assert await flow.dispatch() == 1
        assert await flow.service.advance(normal["id"]) == "AWAITING_RACK"
        next_prep = (await flow.rows())[0]["rack_preparation_id"]
        assert next_prep != prep
        prep = next_prep
    else:
        flow.peer.departure = {
            "result": "READY",
            "rack_destination": {"type": "ZONE", "location_code": "DEST"},
        }
        assert await flow.service.advance_preparation(prep) == "AWAITING_DEPARTURE_RESULT"
        assert await flow.dispatch() == 1
        assert await flow.service.advance_preparation(prep) == "AWAITING_RACK_ACCEPTANCE"
        assert await flow.dispatch() == 1

    assert await flow.service.advance_preparation(prep) == "AWAITING_RACK_RESULT"
    assert await flow.dispatch() == 1
    old, new = (wire["data"] for wire in flow.peer.transports)
    assert (old["rack_id"], new["rack_id"]) == ("OLD", "NEW")
    assert old["transport_task_id"] != new["transport_task_id"]
    assert new["target_face"] == "90"

    flow.peer.decision = {"result": "NG", "reason_code": "BARCODE_INVALID"}
    assert (await flow.post(flow.event(timestamp=1793206799001))).status_code == 200
    await sweep()
    assert await flow.dispatch() == 1
    await sweep()
    assert await flow.dispatch() == 1
    forward, ng = map(json.loads, flow.peer.commands)
    assert (forward["task_type"], ng["task_type"]) == ("MOVE_FORWARD", "MOVE_TO_NG")
    assert ng["device_code"] == normal["device_code"]
    assert ng["params"]["barcode"] == forward["params"]["barcode"]
    assert ng["command_code"] != forward["command_code"]
    assert [row["state"] for row in await flow.rows()] == ["AWAITING_RACK", "AWAITING_NG"]
    assert (
        await flow.result(
            normal,
            command_code=ng["command_code"],
            device_code=ng["device_code"],
            data={"actual_qty": 1, "location": ng_location},
        )
    ).status_code == 200
    await sweep()
    waiting, rejected = await flow.rows()
    assert (waiting["state"], rejected["state"]) == ("AWAITING_RACK", "NG_COMPLETED")
    assert await flow.dispatch() == 0
    assert not flow.peer.reports

    await deliver_transport_callback(
        flow.factory,
        "transport.task.resulted@v1",
        {
            "transport_task_id": new["transport_task_id"],
            "kind": "RACK_MOVE",
            "outcome_revision": 1,
            "rack_id": "NEW",
            "status": "SUCCEEDED",
            "final_position": new["target"],
            "arrival_face": "90",
        },
    )
    assert await flow.service.advance_preparation(prep) == "READY"
    flow.peer.allocate = allocated(flow, rack_id="NEW")
    await sweep()
    assert await flow.dispatch() == 1
    await sweep()
    assert await flow.dispatch() == 1
    put = json.loads(flow.peer.commands[-1])
    assert put["task_type"] == "PUT_TO_BIN"
    assert put["params"]["bin_cell_location"] == flow.peer.allocate["cell_index"]
    assert not flow.peer.reports
    assert (
        await flow.result(
            normal,
            command_code=put["command_code"],
            device_code=flow.output,
            data={"actual_qty": 1, "location": "STATION_OUTPUT1"},
        )
    ).status_code == 200
    assert await flow.service.advance(normal["id"]) == "AWAITING_REPORT_RESULT"
    assert await flow.dispatch() == 1
    (report,) = map(json.loads, flow.peer.reports)
    for field in ("bin_code", "bin_location", "cell_id", "cell_index"):
        assert report["data"][field] == flow.peer.allocate[field]
    assert report["data"]["binding_id"] == "BIND-ORIGINAL"
    assert await flow.service.advance(normal["id"]) == "COMPLETED"
    allocations = [
        message
        for message in map(json.loads, flow.peer.requests)
        if message["operation"] == "inbound.coarse_sorting.storage_allocate@v1"
    ]
    assert len(allocations) == (4 if mode == "DEPART_REQUIRED" else 2)
    assert len({message["operation_id"] for message in allocations}) == len(allocations)
    assert all(
        message["data"] == {"workline_code": flow.workline, "binding_id": "BIND-ORIGINAL"}
        for message in allocations
    )
    assert await flow.service.advance(normal["id"]) == "COMPLETED"
    assert await flow.dispatch() == 0
    assert len(flow.peer.commands) == 3
    assert len(flow.peer.transports) == 2


@pytest.mark.parametrize("stopped", [False, True], ids=["active", "closed-by-scope"])
async def test_wms_presence_waits_for_another_owners_original_entry(rack, stopped):
    _, prep = await depart_only(rack)
    line_id = rack.line_ids[0]
    scope = ScopeRef("smt_manual", "LINE", str(line_id))
    other = RackDispatch(
        scope.owner_domain,
        replace(
            rack.service.capabilities,
            transport=TransportService(rack.outbox, owner_domain=scope.owner_domain),
        ),
    )
    async with rack.factory.begin() as session:
        line = await session.get(WorkLine, line_id)
        point = line.position_bindings["OUTPUT_RACK"]
        line.business_code = scope.owner_domain
        await session.flush()
        job_id = await other.register(
            session,
            JobOrigin(
                "ROLLER_DRAIN",
                "other-entry",
                line_id,
                "OTHER",
                None,
                line.line_code,
                point,
                "90",
                TransportCaller(line.line_code, point),
                str(uuid7()),
                {"positions": {"OUTPUT_RACK": point}},
            ),
            scope=scope,
        )
        assert await other.prepare(
            session, job_id=job_id, kind="ENTER", source_ref="other-entry", face="90"
        )
        line.business_code = "coarse_sorting"

    rack.peer.transport_status, rack.peer.transport_code = 409, "CONFLICT"
    rack.peer.departure = {
        "result": "READY",
        "rack_destination": {"type": "ZONE", "location_code": "DEST"},
    }
    before = len(rack.peer.requests)
    if not stopped:
        assert await rack.service.advance_preparation(prep) == "WMS_PRESENCE_UNPROVED"
    assert await rack.dispatch() == 1
    async with rack.factory.begin() as session:
        if stopped:
            await rack.outbox.stop_scope(session, scope, reason="LINE_STOPPED")
            await other.close_scope(session, scope, reason="LINE_STOPPED")
        original = await other.progress(session, job_id=job_id)
        assert original.state == ("CLOSED_BY_SCOPE" if stopped else "ACTIVE")
        assert original.pending and original.actual_position is None
        assert original.position_action_id is None
        assert (
            original.actions[0].transport_task_id
            == rack.peer.transports[0]["data"]["transport_task_id"]
        )

    assert await rack.service.advance_preparation(prep) == "WMS_PRESENCE_UNPROVED"
    assert await rack.dispatch() == 0
    assert len(rack.peer.requests) == before
    assert len(rack.peer.transports) == 1
    async with rack.factory() as session:
        (adoption,) = await rack.service.rack_dispatch.jobs(
            session, work_line_id=line_id, source_kinds=("COARSE_WMS_PRESENT",)
        )
        assert not adoption.actions

    ref = PointRef(scope.owner_domain, line_id, job_id, "OTHER", point)
    coverage = Coverage(
        "line",
        (scope.owner_domain, str(line_id), job_id, "OTHER", point),
        FactRef("scope", (scope.scope_id,), ("1",)),
        (),
    )
    async with rack.factory.begin() as session:
        released = await other.advance(
            session,
            job_id=job_id,
            demand=PointDemand(ref, "NONE", (coverage,)),
            handoff=DirectHandoff(ref, "CLEAR", (coverage,)),
            now_ms=1,
        )
        assert not released.pending and released.actions == original.actions
    rack.peer.transport_status, rack.peer.transport_code = 202, "RECEIVED"
    await accept_departure(rack, prep)
    assert [item["data"]["rack_id"] for item in rack.peer.transports] == ["OTHER", "OLD"]


@pytest.mark.parametrize("shared_preparation", [False, True], ids=["direct", "rack"])
async def test_allocation_waits_for_another_worklines_original_move_of_same_rack(
    rack, shared_preparation
):
    if shared_preparation:
        enable_racks(rack)
    line_id = rack.line_ids[1]
    scope = ScopeRef("smt_manual", "LINE", str(line_id))
    other = RackDispatch(
        scope.owner_domain,
        replace(
            rack.service.capabilities,
            transport=TransportService(rack.outbox, owner_domain=scope.owner_domain),
        ),
    )
    rack_id = "SAME-RACK"
    async with rack.factory.begin() as session:
        line = await session.get(WorkLine, line_id)
        point = line.position_bindings["OUTPUT_RACK"]
        line.business_code = scope.owner_domain
        session.add(WorkLinePosition(work_line_id=line.id, position_code=point, capacity=1))
        await session.flush()
        job_id = await other.register(
            session,
            JobOrigin(
                "ROLLER_DRAIN",
                "other-entry",
                line_id,
                rack_id,
                None,
                line.line_code,
                point,
                "90",
                TransportCaller(line.line_code, point),
                str(uuid7()),
                {"positions": {"OUTPUT_RACK": point}},
            ),
            scope=scope,
        )
        assert await other.prepare(
            session, job_id=job_id, kind="ENTER", source_ref="other-entry", face="90"
        )

        registered = await other.progress(session, job_id=job_id)
        task_id = registered.actions[0].transport_task_id

    try:
        assert await rack.dispatch() == 1
        wire = rack.peer.transports[-1]["data"]
        rack.peer.allocate = allocated(rack, rack_id=rack_id)
        row = await reach_allocate(rack)
        original = (await rack.action_rows(row["id"]))[-1]
        assert await rack.service.advance(row["id"]) == "RACK_STATE_CONFLICT"
        assert await rack.dispatch() == 0
        assert [item["kind"] for item in await rack.action_rows(row["id"])] == [
            "VALIDATE_BIND",
            "MOVE_FORWARD",
            "ALLOCATE_STORAGE",
        ]
        assert (await rack.rows())[0]["current_action_id"] == original["id"]

        ref = PointRef(scope.owner_domain, line_id, job_id, rack_id, point)
        coverage = Coverage(
            "line",
            (scope.owner_domain, str(line_id), job_id, rack_id, point),
            FactRef("scope", (scope.scope_id,), ("1",)),
            (),
        )
        await deliver_transport_callback(
            rack.factory,
            "transport.task.resulted@v1",
            {
                "transport_task_id": wire["transport_task_id"],
                "kind": "RACK_MOVE",
                "outcome_revision": 1,
                "rack_id": rack_id,
                "status": "FAILED",
                "final_position": {"kind": "RACK_POSITION", "location_code": "EXTERNAL-UNMANAGED"},
                "failure_code": "RCS_EXECUTION_FAILED",
            },
        )
        async with rack.factory.begin() as session:
            pending = await other.progress(session, job_id=job_id)
            assert (
                pending.pending
                and pending.actions[0].transport_task_id == wire["transport_task_id"]
            )
            released = await other.advance(
                session,
                job_id=job_id,
                demand=PointDemand(ref, "NONE", (coverage,)),
                handoff=DirectHandoff(ref, "CLEAR", (coverage,)),
                now_ms=1,
            )
            assert not released.pending and released.closure_reason == "NOT_ARRIVED"
        assert await rack.service.advance(row["id"]) == "AWAITING_PUT_RESULT"
        assert await rack.dispatch() == 1
        assert json.loads(rack.peer.commands[-1])["task_type"] == "PUT_TO_BIN"
        assert (await rack.action_rows(row["id"]))[-1]["predecessor_action_id"] == original["id"]
    finally:
        async with rack.factory.begin() as session:
            await session.execute(
                delete(TransportTask).where(
                    TransportTask.owner_domain == scope.owner_domain,
                    TransportTask.transport_task_id == task_id,
                )
            )
            await session.execute(
                delete(WorkLinePosition).where(WorkLinePosition.work_line_id == line_id)
            )


@pytest.mark.parametrize("destination", ["ZONE", "RACK_POSITION"])
@pytest.mark.parametrize("status,code", [(202, "RECEIVED"), (200, "DUPLICATE")])
async def test_only_depart_acceptance_ends_chain_and_reallocates_each_original_binding(
    rack, destination, status, code
):
    flow = rack
    row, prep = await depart_only(flow)
    flow.peer.transport_status, flow.peer.transport_code = status, code
    second = await reach_move(flow, timestamp=1793206799001)
    await flow.dispatch()
    assert (await flow.result(second)).status_code == 200
    assert await flow.service.advance(second["id"]) == "AWAITING_RACK"
    await accept_departure(flow, prep, destination)
    assert len(flow.peer.transports) == 1
    wire = flow.peer.transports[0]["data"]
    assert wire["rack_id"] == "OLD" and wire["rcs_template_id"] == "F01"
    async with flow.factory() as session:
        saved = (await session.execute(select(RackPreparation))).scalar_one()
        assert saved.mode == "DEPART_ONLY" and saved.incoming_rack_id is None
        actions = list(
            (
                await session.execute(
                    select(flow.actions).where(flow.actions.c.preparation_id == prep)
                )
            ).mappings()
        )
    assert len(actions) == 2
    by_kind = {action["kind"]: action for action in actions}
    assert by_kind.keys() == {"DEPARTURE_DECIDE", "MOVE_RACK_OUT"}
    assert by_kind["MOVE_RACK_OUT"]["predecessor_action_id"] == by_kind["DEPARTURE_DECIDE"]["id"]
    for item in (row, second):
        assert await flow.service.advance(item["id"]) == "AWAITING_ALLOCATION_RESULT"
        action = [a for a in await flow.action_rows(item["id"]) if a["kind"] == "ALLOCATE_STORAGE"][
            -1
        ]
        assert action["request_data"] == {
            "workline_code": flow.workline,
            "binding_id": "BIND-ORIGINAL",
        }
        assert action["input_preparation_id"] == prep
    assert await flow.dispatch() == 2
    assert len(flow.peer.transports) == 1


async def test_depart_missing_acceptance_keeps_original_action(rack):
    row, prep = await depart_only(rack)
    rack.peer.transport_id = "WRONG"
    rack.peer.departure = {
        "result": "READY",
        "rack_destination": {"type": "ZONE", "location_code": "STORE"},
    }
    await rack.service.advance_preparation(prep)
    await rack.dispatch()
    await rack.service.advance_preparation(prep)
    await rack.dispatch()
    for _ in range(2):
        assert await rack.service.advance_preparation(prep) == "AWAITING_RACK_ACCEPTANCE"
    assert len(rack.peer.transports) == 1
    assert await rack.service.advance(row["id"]) == "AWAITING_RACK"


async def test_depart_acceptance_survives_original_late_failure_and_wait_requery(rack):
    row, prep = await depart_only(rack)
    await accept_departure(rack, prep)
    wire = rack.peer.transports[0]["data"]
    await deliver_transport_callback(
        rack.factory,
        "transport.task.resulted@v1",
        {
            "transport_task_id": wire["transport_task_id"],
            "kind": "RACK_MOVE",
            "outcome_revision": 1,
            "rack_id": "OLD",
            "status": "FAILED",
            "position_unknown": True,
            "failure_code": "POSITION_UNKNOWN",
        },
    )
    async with rack.factory() as session:
        action = (
            (
                await session.execute(
                    select(rack.actions).where(
                        rack.actions.c.preparation_id == prep,
                        rack.actions.c.kind == "MOVE_RACK_OUT",
                    )
                )
            )
            .mappings()
            .one()
        )
        result = await rack.service.rack_dispatch.final_result(
            session, job_id=action["rack_job_id"], action_id=action["rack_action_id"]
        )
        assert result.outcome["status"] == "FAILED"
    assert await rack.service.advance_preparation(prep) == "DEPART_ACCEPTED"
    assert await rack.service.advance(row["id"]) == "AWAITING_ALLOCATION_RESULT"
    rack.peer.allocate = {"result": "WAIT", "workline_code": rack.workline}
    await rack.dispatch()
    assert await rack.service.advance(row["id"]) == "NO_AVAILABLE_RACK"
    rack.now += timedelta(seconds=6)
    assert await rack.service.advance(row["id"]) == "AWAITING_ALLOCATION_RESULT"
    assert len(rack.peer.transports) == 1


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("kind", ["ALLOCATED", "DEPART_REQUIRED", "REPLACE_REQUIRED"])
async def test_departed_rack_cannot_be_allocated_or_departed_again(rack, fresh, kind):
    row, prep = await depart_only(rack)
    await accept_departure(rack, prep)
    decision = allocated(rack)
    decision["rack_id"] = "OLD"
    if kind != "ALLOCATED":
        decision = {
            "result": kind,
            "workline_code": rack.workline,
            "current_rack": {"rack_id": "OLD"},
        }
        if kind == "REPLACE_REQUIRED":
            decision["incoming_rack"] = {"rack_id": "NEW", "target_face": "90"}
    rack.peer.allocate = decision
    if fresh:
        row = await fresh_allocate(rack)
    else:
        await rack.service.advance(row["id"])
        await rack.dispatch()
    assert await rack.service.advance(row["id"]) == "RACK_STATE_CONFLICT"
    assert len(rack.peer.transports) == 1
    assert not any(a["kind"] == "PUT_TO_BIN" for a in await rack.action_rows(row["id"]))


async def test_simultaneous_only_depart_decisions_share_one_preparation(rack):
    rack.peer.allocate = {
        "result": "DEPART_REQUIRED",
        "workline_code": rack.workline,
        "current_rack": {"rack_id": "OLD"},
    }
    rows = [await reach_allocate(rack, timestamp=1793206799000 + i) for i in range(2)]
    enable_racks(rack)
    if rack.factory.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(*(rack.service.advance(row["id"]) for row in rows))
    else:
        for row in rows:
            await rack.service.advance(row["id"])
    rows = await rack.rows()
    assert {row["state"] for row in rows} == {"AWAITING_RACK"}
    assert len({row["rack_preparation_id"] for row in rows}) == 1


async def placed_with_original_rack(flow, *, finish=True, report=True):
    flow.peer.allocate = {
        "result": "REPLENISH_REQUIRED",
        "workline_code": flow.workline,
        "incoming_rack": {"rack_id": "NEW", "target_face": "90"},
    }
    row = await reach_allocate(flow)
    enable_racks(flow)
    await flow.service.advance(row["id"])
    prep = (await flow.rows())[0]["rack_preparation_id"]
    await flow.service.advance_preparation(prep)
    await flow.dispatch()
    wire = flow.peer.transports[-1]["data"]
    await deliver_transport_callback(
        flow.factory,
        "transport.task.resulted@v1",
        {
            "transport_task_id": wire["transport_task_id"],
            "kind": "RACK_MOVE",
            "outcome_revision": 1,
            "rack_id": "NEW",
            "status": "SUCCEEDED",
            "final_position": wire["target"],
            "arrival_face": "90",
        },
    )
    assert await flow.service.advance_preparation(prep) == "READY"
    flow.peer.allocate = allocated(flow, rack_id="NEW")
    await flow.service.advance(row["id"])
    await flow.dispatch()
    assert await flow.service.advance(row["id"]) == "AWAITING_PUT_RESULT"
    await flow.dispatch()
    if finish:
        put = json.loads(flow.peer.commands[-1])
        assert (
            await flow.result(
                row,
                command_code=put["command_code"],
                device_code=flow.output,
                data={"actual_qty": 1, "location": "STATION_OUTPUT1"},
            )
        ).status_code == 200
        assert await flow.service.advance(row["id"]) == "AWAITING_REPORT_RESULT"
        if report:
            await flow.dispatch()
            assert await flow.service.advance(row["id"]) == "COMPLETED"
    async with flow.factory() as session:
        public = (
            await flow.service.rack_dispatch.jobs(
                session, work_line_id=flow.line_ids[0], source_kinds=("COARSE_INCOMING",)
            )
        )[0]
    return row, prep, public.id


async def idle_depart(flow, public_id):
    flow.peer.departure = {
        "result": "READY",
        "rack_destination": {"type": "ZONE", "location_code": "STORE"},
    }
    await flow.service.advance_idle_rack(public_id)
    await flow.dispatch()
    await flow.service.advance_idle_rack(public_id)
    await flow.dispatch()
    await flow.service.advance_idle_rack(public_id)
    async with flow.factory() as session:
        return await flow.service.rack_dispatch.progress(session, job_id=public_id)


@pytest.mark.parametrize("conflict_source", ["older-closed", "older-unresolved", "current"])
async def test_idle_departure_scopes_closed_put_conflict_to_original_rack(rack, conflict_source):
    first, _, first_rack_id = await placed_with_original_rack(rack, finish=False)
    first_put = json.loads(rack.peer.commands[-1])
    failed = {
        "result": "FAILED",
        "data": {"actual_qty": 0, "pick_and_put_result": "PUT_FAILED"},
        "error_detail": {"code": "1005", "msg": "Cancelled by operator"},
    }
    success = {"result": "SUCCESS", "data": {"actual_qty": 1, "location": "STATION_OUTPUT1"}}
    assert (
        await rack.result(
            first, command_code=first_put["command_code"], device_code=rack.output, **failed
        )
    ).status_code == 200
    assert await rack.service.advance(first["id"]) == "AWAITING_REPORT_RESULT"
    assert await rack.dispatch() == 1
    closed_first = conflict_source != "older-unresolved"
    if closed_first:
        assert await rack.service.advance(first["id"]) == "COMPLETED"
    first_rack = await idle_depart(rack, first_rack_id)
    if closed_first:
        assert not first_rack.pending and first_rack.closure_reason == "DEPARTURE_ACK"
    else:
        assert first_rack.pending
        return

    rack.peer.allocate = {
        "result": "REPLENISH_REQUIRED",
        "workline_code": rack.workline,
        "incoming_rack": {"rack_id": "NEXT", "target_face": "180"},
    }
    second = await fresh_allocate(rack)
    assert await rack.service.advance(second["id"]) == "AWAITING_RACK"
    preparation_id = (await rack.rows())[-1]["rack_preparation_id"]
    assert await rack.service.advance_preparation(preparation_id) == "AWAITING_RACK_RESULT"
    assert await rack.dispatch() == 1
    incoming = rack.peer.transports[-1]["data"]
    assert incoming["rack_id"] == "NEXT"
    await deliver_transport_callback(
        rack.factory,
        "transport.task.resulted@v1",
        {
            "transport_task_id": incoming["transport_task_id"],
            "kind": "RACK_MOVE",
            "outcome_revision": 1,
            "rack_id": "NEXT",
            "status": "SUCCEEDED",
            "final_position": incoming["target"],
            "arrival_face": "180",
        },
    )
    assert await rack.service.advance_preparation(preparation_id) == "READY"
    rack.peer.allocate = allocated(rack, rack_id="NEXT")
    assert await rack.service.advance(second["id"]) == "AWAITING_ALLOCATION_RESULT"
    assert await rack.dispatch() == 1
    assert await rack.service.advance(second["id"]) == "AWAITING_PUT_RESULT"
    assert await rack.dispatch() == 1
    second_put = json.loads(rack.peer.commands[-1])
    assert (
        await rack.result(
            second, command_code=second_put["command_code"], device_code=rack.output, **success
        )
    ).status_code == 200
    assert await rack.service.advance(second["id"]) == "AWAITING_REPORT_RESULT"
    assert await rack.dispatch() == 1
    assert await rack.service.advance(second["id"]) == "COMPLETED"

    async with rack.factory() as session:
        racks = await rack.service.rack_dispatch.jobs(
            session, work_line_id=rack.line_ids[0], source_kinds=("COARSE_INCOMING",)
        )
    second_rack = next(item for item in racks if item.origin.source_ref == preparation_id)
    assert second_rack.id != first_rack_id
    original, put, changed = (
        (second, second_put, failed)
        if conflict_source == "current"
        else (first, first_put, success)
    )
    response = await rack.result(
        original, command_code=put["command_code"], device_code=rack.output, **changed
    )
    assert response.status_code == 409
    assert response.json()["message"] == "IDEMPOTENCY_CONFLICT"

    transports = len(rack.peer.transports)
    second_rack = await idle_depart(rack, second_rack.id)
    if conflict_source == "older-closed":
        assert not second_rack.pending and second_rack.closure_reason == "DEPARTURE_ACK"
        assert [a.kind for a in second_rack.actions] == ["ENTER", "DEPARTURE_DECIDE", "DEPART"]
        assert len(rack.peer.transports) == transports + 1
    else:
        assert second_rack.pending
        assert [a.kind for a in second_rack.actions] == ["ENTER"]
        assert len(rack.peer.transports) == transports
    previous, following = await rack.rows()
    assert previous["report_status"] == ("COMPLETED" if closed_first else "PENDING")
    assert following["report_status"] == "COMPLETED"


@pytest.mark.parametrize("failed", [False, True], ids=["placed", "not-placed"])
async def test_idle_rack_departs_without_preparation_while_put_report_recovers(rack, failed):
    row, prep, public_id = await placed_with_original_rack(rack, finish=not failed, report=False)
    rack.peer.report_code = None
    if failed:
        put = json.loads(rack.peer.commands[-1])
        assert (
            await rack.result(
                row,
                command_code=put["command_code"],
                device_code=rack.output,
                result="FAILED",
                data={},
                error_detail={"code": "BLOCKED", "msg": "mock failure"},
            )
        ).status_code == 200
        assert await rack.service.advance(row["id"]) == "AWAITING_REPORT_RESULT"
    public = await idle_depart(rack, public_id)
    assert public.pending
    assert [a.kind for a in public.actions] == ["ENTER"]
    original = (await rack.rows())[0]
    assert original["state"] == "AWAITING_REPORT"
    assert original["put_result"] == ("FAILED" if failed else "SUCCESS")
    assert original["report_status"] == "PENDING"
    assert original["pending"]
    async with rack.factory() as session:
        assert len(list(await session.scalars(select(RackPreparation)))) == 1
    assert len(rack.peer.transports) == 1
    assert await rack.service.advance_preparation(prep) == "READY"


@pytest.mark.parametrize("demand", ["put", "failed_put", "scan", "allocation", "missing_pointer"])
async def test_idle_release_retains_uncertain_demand_and_original_direct_responsibility(
    rack, demand
):
    row, _, public_id = await placed_with_original_rack(
        rack, finish=demand not in {"put", "failed_put"}
    )
    if demand == "failed_put":
        put = json.loads(rack.peer.commands[-1])
        assert (
            await rack.result(
                row,
                command_code=put["command_code"],
                device_code=rack.output,
                result="FAILED",
                data={"actual_qty": 1},
                error_detail={"code": "BLOCKED", "msg": "mock failure"},
            )
        ).status_code == 200
        assert await rack.service.advance(row["id"]) == "PUT_RECONCILIATION_REQUIRED"
        assert (await rack.rows())[0]["pending"]
        assert not rack.peer.reports
    elif demand == "scan":
        assert (await rack.post(rack.event(timestamp=1793206799001))).status_code == 200
    elif demand == "allocation":
        rack.peer.allocate = {"result": "WAIT", "workline_code": rack.workline}
        await fresh_allocate(rack)
    elif demand == "missing_pointer":
        async with rack.factory.begin() as session:
            await session.execute(
                rack.table.update()
                .where(rack.table.c.id == row["id"])
                .values(allocation_action_id=rack.table.c.current_action_id)
            )
    public = await idle_depart(rack, public_id)
    assert public.pending
    assert not any(a.kind == "DEPARTURE_DECIDE" for a in public.actions)
    assert len(rack.peer.transports) == 1


async def test_idle_acceptance_fences_new_reel_old_rack_allocation(rack):
    _, _, public_id = await placed_with_original_rack(rack)
    public = await idle_depart(rack, public_id)
    assert not public.pending
    rack.peer.allocate = allocated(rack, rack_id="NEW")
    row = await fresh_allocate(rack)
    assert await rack.service.advance(row["id"]) == "RACK_STATE_CONFLICT"
    assert len(rack.peer.transports) == 2


async def test_pending_sweep_independently_advances_idle_rack(rack):
    await placed_with_original_rack(rack)
    rack.peer.report_code = None
    rack.peer.departure = {
        "result": "READY",
        "rack_destination": {"type": "ZONE", "location_code": "STORE"},
    }
    for _ in range(3):
        await rack.service.scan_pending(limit=1)
        await rack.dispatch()
    assert len(rack.peer.transports) == 2


@pytest.mark.parametrize("change", ["point", "output_version", "disabled"])
async def test_idle_departure_requires_current_original_point_authority(rack, change):
    from app.models import Device, WorkLine

    _, _, public_id = await placed_with_original_rack(rack)
    async with rack.factory.begin() as session:
        line = await session.get(WorkLine, rack.line_ids[0])
        if change == "point":
            line.position_bindings = {**line.position_bindings, "OUTPUT_RACK": "OTHER"}
        elif change == "disabled":
            line.is_enabled = False
        else:
            output = await session.scalar(select(Device).where(Device.device_code == rack.output))
            output.version += 1
    public = await idle_depart(rack, public_id)
    assert public.pending
    assert not any(a.kind == "DEPARTURE_DECIDE" for a in public.actions)


async def test_accepted_departure_can_replenish_same_rack_only_after_new_original_arrival(rack):
    row, prep = await depart_only(rack)
    await accept_departure(rack, prep)
    rack.peer.allocate = {
        "result": "REPLENISH_REQUIRED",
        "workline_code": rack.workline,
        "incoming_rack": {"rack_id": "OLD", "target_face": "180"},
    }
    await rack.service.advance(row["id"])
    await rack.dispatch()
    assert await rack.service.advance(row["id"]) == "AWAITING_RACK"
    new_prep = (await rack.rows())[0]["rack_preparation_id"]
    assert new_prep != prep
    assert await rack.service.advance_preparation(new_prep) == "AWAITING_RACK_RESULT"
    await rack.dispatch()
    assert await rack.service.advance_preparation(new_prep) == "AWAITING_RACK_RESULT"
    assert await rack.service.advance(row["id"]) == "AWAITING_RACK"
    wire = rack.peer.transports[-1]["data"]
    await deliver_transport_callback(
        rack.factory,
        "transport.task.resulted@v1",
        {
            "transport_task_id": wire["transport_task_id"],
            "kind": "RACK_MOVE",
            "outcome_revision": 1,
            "rack_id": "OLD",
            "status": "SUCCEEDED",
            "final_position": wire["target"],
            "arrival_face": "180",
        },
    )
    assert await rack.service.advance_preparation(new_prep) == "READY"
    rack.peer.allocate = allocated(rack, rack_id="OLD")
    await rack.service.advance(row["id"])
    await rack.dispatch()
    assert await rack.service.advance(row["id"]) == "AWAITING_PUT_RESULT"
    assert len(rack.peer.transports) == 2


@pytest.mark.parametrize("exhaust", [False, True])
async def test_idle_serialization_conflict_retries_entire_transaction(rack, monkeypatch, exhaust):
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.businesses._components.rack_dispatch.models import RackJob

    if rack.factory.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL serialization contract")
    _, _, public_id = await placed_with_original_rack(rack)
    execute, sessions = AsyncSession.execute, []

    async def collide(session, statement, *args, **kwargs):
        result = await execute(session, statement, *args, **kwargs)
        if (
            getattr(statement, "is_select", False)
            and getattr(statement, "_for_update_arg", None) is None
            and RackJob.__table__ in statement.get_final_froms()
            and (await session.connection())
            .sync_connection.get_execution_options()
            .get("isolation_level")
            == "SERIALIZABLE"
            and session not in sessions
        ):
            sessions.append(session)
            if len(sessions) == 1 or exhaust:
                async with rack.factory.begin() as writer:
                    await writer.execute(
                        RackJob.__table__.update()
                        .where(RackJob.id == public_id)
                        .values(review_reason=f"WRITE_{len(sessions)}")
                    )
        return result

    monkeypatch.setattr(AsyncSession, "execute", collide)
    if exhaust:
        with pytest.raises(DBAPIError) as error:
            await rack.service.advance_idle_rack(public_id)
        assert error.value.orig.sqlstate == "40001"
    else:
        await rack.service.advance_idle_rack(public_id)
    assert len(sessions) == (3 if exhaust else 2)
    assert len({id(session) for session in sessions}) == len(sessions)
    assert all(not session.in_transaction() for session in sessions)
    async with rack.factory() as session:
        public = await rack.service.rack_dispatch.progress(session, job_id=public_id)
        assert sum(a.kind == "DEPARTURE_DECIDE" for a in public.actions) == (0 if exhaust else 1)


async def test_idle_accepted_original_allows_same_rack_after_distinct_reentry(rack):
    _, old_prep, original = await placed_with_original_rack(rack)
    assert not (await idle_depart(rack, original)).pending
    rack.peer.allocate = {
        "result": "REPLENISH_REQUIRED",
        "workline_code": rack.workline,
        "incoming_rack": {"rack_id": "NEW", "target_face": "180"},
    }
    row = await fresh_allocate(rack)
    assert await rack.service.advance(row["id"]) == "AWAITING_RACK"
    prep = (await rack.rows())[-1]["rack_preparation_id"]
    assert prep != old_prep
    await rack.service.advance_preparation(prep)
    await rack.dispatch()
    assert await rack.service.advance(row["id"]) == "AWAITING_RACK"
    wire = rack.peer.transports[-1]["data"]
    await deliver_transport_callback(
        rack.factory,
        "transport.task.resulted@v1",
        {
            "transport_task_id": wire["transport_task_id"],
            "kind": "RACK_MOVE",
            "outcome_revision": 1,
            "rack_id": "NEW",
            "status": "SUCCEEDED",
            "final_position": wire["target"],
            "arrival_face": "180",
        },
    )
    assert await rack.service.advance_preparation(prep) == "READY"
    rack.peer.allocate = allocated(rack, rack_id="NEW")
    await rack.service.advance(row["id"])
    await rack.dispatch()
    assert await rack.service.advance(row["id"]) == "AWAITING_PUT_RESULT"
    assert len(rack.peer.transports) == 3


async def test_late_only_depart_decision_is_retained_without_restarting_old_rack_chain(rack):
    rack.peer.allocate = {
        "result": "DEPART_REQUIRED",
        "workline_code": rack.workline,
        "current_rack": {"rack_id": "OLD"},
    }
    first = await reach_allocate(rack)
    second = await fresh_allocate(rack)
    enable_racks(rack)
    assert await rack.service.advance(second["id"]) == "AWAITING_RACK"
    prep = (await rack.rows())[-1]["rack_preparation_id"]
    await accept_departure(rack, prep)
    assert await rack.service.advance(first["id"]) == "AWAITING_RACK"
    action = [a for a in await rack.action_rows(first["id"]) if a["kind"] == "ALLOCATE_STORAGE"][0]
    assert action["evidence_history"][-1]["data"]["result"] == "DEPART_REQUIRED"
    assert action["result_preparation_id"] == prep
    assert await rack.service.advance(first["id"]) == "AWAITING_ALLOCATION_RESULT"
    assert len(rack.peer.transports) == 1
