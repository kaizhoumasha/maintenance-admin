# ruff: noqa: F405
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.businesses.smt_auto._outbound_support import *  # noqa: F401,F403


async def test_old_task_put_does_not_block_current_task_pick(decided_outbound):
    host = decided_outbound
    old = SimpleNamespace(
        task_id="old-task",
        source_arrival_snapshot={"put_command": {"params": {"source": "SCAN"}}},
        bin_work_id=1,
    )
    current = SimpleNamespace(task_id="current-task")
    session = SimpleNamespace(scalars=AsyncMock(return_value=[old]))
    host.outbound._result = AsyncMock(return_value=None)

    allowed, handoff = await host.outbound._platform_handoff(
        session,
        work_line_id=1,
        plate=current,
        rack_arm_code="ARM02",
        normal=True,
    )

    assert (allowed, handoff) == (True, None)


async def test_material_decide_supplies_target_when_plan_has_no_target(decided_outbound):
    host = decided_outbound
    async with host.factory.begin() as session:
        plan = await session.scalar(select(AutoTaskInput).where(AutoTaskInput.task_id == "t"))
        plan.effective_request = {
            "task_id": "t",
            "plan_revision": 1,
            "added_bin_source_racks": [{"rack_id": "BIN", "rack_face": ["A"]}],
        }
        session.add(
            AutoTaskInput(
                task_id="t",
                operation="sorting.task.plan_delta@v1",
                operation_id="plan-2",
                request_timestamp=2,
                first_received_at_ms=2,
                effective_digest="d2",
                contract_version="v1",
                disposition="APPLIED",
                applied_plan_revision=2,
                effective_request={
                    "task_id": "t",
                    "plan_revision": 2,
                    "target_rack": {"rack_id": "target", "rack_face": "A"},
                },
            )
        )

    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.target_rack_job_id
        jobs = await host.dispatch.jobs(
            session, work_line_id=1, source_kinds=("AUTO_OUTBOUND_TARGET",)
        )
        job = next(job for job in jobs if job.id == plate.target_rack_job_id)
        assert job.origin.rack_id == "target"
        assert job.origin.source_kind == "AUTO_OUTBOUND_TARGET"


@pytest.mark.parametrize(
    "outbound_host", [("ARM02", "ARM01", "NO_TARGET", ("target", "NEW", "A"))], indirect=True
)
async def test_arm01_picks_before_material_decide_supplies_target(decided_outbound):
    host = decided_outbound
    from app.businesses.smt_auto.outbound_racks import OutboundRacks

    async with host.factory.begin() as session:
        plan = await session.scalar(select(AutoTaskInput).where(AutoTaskInput.task_id == "t"))
        plan.effective_request = {
            "task_id": "t",
            "plan_revision": 1,
            "added_bin_source_racks": [{"rack_id": "BIN", "rack_face": ["A"]}],
        }
        plate = await session.get(AutoOutboundPlate, host.plate_id)
        assert plate.pick_result_ref and plate.scanned_at_ms
        assert plate.target_rack_job_id is None and plate.put_command_code is None

    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        await OutboundRacks(host.outbound).advance(session, task_id="t", now_ms=61)
        jobs = await host.dispatch.jobs(
            session, work_line_id=1, source_kinds=("AUTO_OUTBOUND_TARGET",)
        )
        job = next(job for job in jobs if job.origin.rack_id == "target")
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=62
        )
        assert plate.target_rack_job_id == job.id


@pytest.mark.parametrize(
    "outbound_host", [("ARM04", "ARM03", None, ("610002", "OUT63", "90"))], indirect=True
)
@pytest.mark.parametrize("departure_position", ["OUT63", "SMT_B"])
async def test_same_transfer_rack_reenters_after_departure_without_replace(
    decided_outbound, departure_position
):
    from app.businesses.smt_auto.outbound_racks import OutboundRacks
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = decided_outbound
    racks = OutboundRacks(host.outbound)
    flow = TaskFlow(
        host.requests, roller=host.roller, dispatch=host.dispatch, outbound=host.outbound
    )
    locator = dict(
        type="RACK_SLOT",
        rack_id="610002",
        rack_face="90",
        slot_id="A1",
        rack_layer=1,
        rack_column=1,
    )
    operation = "outbound.bin.material.decide@v1"
    await host.settle(operation, {"result": "ACCEPT", "target_locator": locator})
    async with host.factory.begin() as session:
        first = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        old_job_id, put_code = first.target_rack_job_id, first.put_command_code
    await host.settle("outbound.bin.work_plan@v1", {"result": "NO_WORK"})
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=61)
        old_bin = await session.get(AutoBinWork, host.work_id)
        assert (
            await flow.release_bin(
                session, work_line_id=1, arrival_id=old_bin.arrival_id, now_ms=61
            )
            == "RELEASING"
        )
        release_code = old_bin.release_command_code
    assert (await host.result(release_code)).status_code == 200
    assert (await host.arm_result(put_code)).status_code == 200
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=70)
        await flow.consume_release(
            session, work_line_id=1, arrival_id=old_bin.arrival_id, now_ms=71
        )
    await host.settle("outbound.material.movement_report@v1", {}, "RECORDED")
    async with host.factory.begin() as session:
        await host.outbound.advance_report(session, plate_id=host.plate_id, now_ms=72)
        await racks.advance(session, task_id="t", now_ms=73)
    await host.settle(
        "rack.departure_decide@v1",
        {"result": "READY", "rack_destination": {"type": "ZONE", "location_code": "SMT_B"}},
    )
    async with host.factory.begin() as session:
        await racks.advance(session, task_id="t", now_ms=74)
        await racks.advance(session, task_id="t", now_ms=75)
        old_job = await host.dispatch.progress(session, job_id=old_job_id)
        depart = old_job.actions[-1]
        assert depart.kind == "DEPART"
        await respond(
            session,
            depart.submit_operation_id,
            202,
            "RECEIVED",
            {"transport_task_id": depart.transport_task_id},
        )
        await racks.advance(session, task_id="t", now_ms=76)
        assert (await host.dispatch.progress(session, job_id=old_job_id)).state == "COMPLETED"
    work = await host.scan(timestamp=90, bin_code="A000000002-C")
    async with host.factory.begin() as session:
        await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=91
        )
    await host.settle(
        "outbound.bin.work_plan@v1",
        dict(
            result="READY",
            cell_id="C2",
            cell_index=2,
            bin_type=3,
            reel_layer=1,
            reel_thickness=15.3,
            size_inch=7,
            reel_diameter=7,
        ),
    )
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=92
        )
        plate_id = await session.scalar(
            select(AutoOutboundPlate.id).where(AutoOutboundPlate.bin_work_id == work.id)
        )
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=93)
        pick_code = plate.pick_command_code
    assert (await host.arm_result(pick_code, scan=True)).status_code == 200
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=94)
    await host.settle(
        operation,
        {
            "result": "ACCEPT",
            "detailMessage": "OK",
            "target_locator": {**locator, "slot_id": "A2", "label": "A2"},
        },
    )
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=95)
        await racks.advance(session, task_id="t", now_ms=96)
        assert plate.target_rack_job_id is None and plate.put_command_code is None

        await apply_outcome(
            session, depart, "CANCELLED", point=departure_position, rack_id="610002"
        )
        await racks.advance(session, task_id="t", now_ms=97)
        await racks.advance(session, task_id="t", now_ms=98)
        jobs = await host.dispatch.jobs(
            session, work_line_id=1, source_kinds=("AUTO_OUTBOUND_TARGET",)
        )
        if departure_position == "OUT63":
            assert len(jobs) == 1
            assert plate.target_rack_job_id is None and plate.put_command_code is None
            return
        assert len(jobs) == 2
        returned = next(job for job in jobs if job.id != old_job_id)
        assert returned.origin.rack_id == "610002"
        (enter,) = returned.actions
        assert (enter.kind, enter.target, enter.target_face) == (
            "ENTER",
            {"kind": "RACK_POSITION", "location_code": "OUT63"},
            "90",
        )
        assert enter.submit_operation_id != depart.submit_operation_id
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=99)
        assert plate.put_command_code is None
        await apply_outcome(
            session, enter, "SUCCEEDED", point="OUT63", rack_id="610002", arrival_face="90"
        )
        await racks.advance(session, task_id="t", now_ms=100)
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=101)
        assert plate.put_command_code and plate.target_preparation_action_id == enter.id
        command = await session.scalar(
            select(IntegrationExchange).where(
                IntegrationExchange.command_code == plate.put_command_code
            )
        )
        assert command.device_code == "ARM04"


async def test_final_decision_put_and_work_plan_roll_back_together(decided_outbound):
    host = decided_outbound
    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="ACCEPT",
            target_locator=dict(
                type="RACK_SLOT",
                rack_id="target",
                rack_face="A",
                slot_id="A1",
                rack_layer=1,
                rack_column=1,
            ),
        ),
    )
    rounds = (
        select(func.count())
        .select_from(AutoOutboundDecisionRound)
        .where(AutoOutboundDecisionRound.operation == "outbound.bin.work_plan@v1")
    )
    async with host.factory() as session:
        await session.begin()
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.put_command_code
        assert await session.scalar(rounds) == 2
        await session.rollback()
    async with host.factory.begin() as session:
        plate = await session.get(AutoOutboundPlate, host.plate_id)
        assert plate.put_command_code is None
        assert plate.final_decision_round_id is None
        assert await session.scalar(rounds) == 1
        assert (
            await session.scalar(
                select(func.count())
                .select_from(IntegrationExchange)
                .where(IntegrationExchange.role == "ECS_COMMAND")
            )
            == 1
        )
        await host.outbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=70)
        assert plate.put_command_code
        await host.outbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=71)
        assert await session.scalar(rounds) == 2
        assert (
            await session.scalar(
                select(func.count())
                .select_from(IntegrationExchange)
                .where(IntegrationExchange.role == "ECS_COMMAND")
            )
            == 2
        )
