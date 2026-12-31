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
    "outbound_host",
    [("ARM02", "ARM01", "NO_TARGET", ("610029", "P", "90"))],
    indirect=True,
)
async def test_previous_releasing_target_does_not_block_new_target_transport(outbound_host):
    host = outbound_host
    from app.businesses._components.rack_dispatch.models import RackJob
    from app.businesses.smt_auto.outbound_racks import OutboundRacks
    from app.models import ReliableMessage

    async with host.factory.begin() as session:
        plan = await session.scalar(select(AutoTaskInput).where(AutoTaskInput.task_id == "t"))
        plan.effective_request = {
            "task_id": "t",
            "plan_revision": 1,
            "target_rack": {"rack_id": "610029", "rack_face": "90"},
        }
        binding = await resolve_binding(session, "ARM02")
        old_origin = replace(
            origin("AUTO_OUTBOUND_TARGET"),
            work_line_id=1,
            task_id="old-task",
            workline_code="LINE",
            rack_id="610029",
            point="P",
            initial_face="90",
            resources=asdict(binding),
        )
        old_job_id = await host.dispatch.register(session, old_origin)
        old_job = await session.get(RackJob, old_job_id)
        old_job.state = "RELEASING"
        old_job.release_requested = True

        await OutboundRacks(host.outbound).advance(session, task_id="t", now_ms=20)

        current_job = await session.scalar(
            select(RackJob).where(
                RackJob.task_id == "t",
                RackJob.source_kind == "AUTO_OUTBOUND_TARGET",
                RackJob.rack_id == "610029",
            )
        )
        assert current_job is not None
        assert current_job.id != old_job_id
        assert old_job.state == "RELEASING"
        assert old_job.pending is True
        action = await host.dispatch.progress(session, job_id=current_job.id)
        assert action.actions[-1].kind == "ENTER"
        assert action.actions[-1].transport_task_id is not None
        submit = await session.scalar(
            select(ReliableMessage).where(
                ReliableMessage.operation == "transport.task.submit@v1",
                ReliableMessage.business_key == action.actions[-1].transport_task_id,
            )
        )
        assert submit is not None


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
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 1
        await host.outbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=70)
        assert plate.put_command_code
        await host.outbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=71)
        assert await session.scalar(rounds) == 2
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 2
