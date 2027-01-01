"""Bound outbound work without weakening the original completion checks."""

# ruff: noqa: F811
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.businesses._components.rack_dispatch.models import RackJob
from app.businesses.smt_auto.models import (
    AutoBinWork,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoTaskRequest,
)
from app.businesses.smt_auto.outbound_racks import OutboundRacks
from app.businesses.smt_auto.task_flow import TaskFlow
from tests.businesses.rack_dispatch import origin
from tests.businesses.smt_auto._outbound_support import (  # noqa: F401
    decided_outbound,
    outbound_host,
)


@pytest.mark.parametrize("state", ["COMPLETED", "NOT_ARRIVED"])
async def test_finished_target_never_reenters_rack_progression(outbound_host, state):
    host = outbound_host
    racks = OutboundRacks(host.outbound)
    racks.ports.advance = AsyncMock(wraps=racks.ports.advance)
    async with host.factory.begin() as session:
        job = await session.scalar(
            select(RackJob).where(RackJob.source_kind == "AUTO_OUTBOUND_TARGET")
        )
        job.state, job.pending = state, False
        job.closure_reason = "LEGACY_CLOSED" if state == "COMPLETED" else state
        job.closure_basis = {"reason": job.closure_reason}
        await session.flush()
        before = await host.dispatch.progress(session, job_id=job.id)
        await racks.advance(session, task_id="t", now_ms=100)
        after = await host.dispatch.progress(session, job_id=job.id)
        assert after == before
        assert job.id not in [call.kwargs["job_id"] for call in racks.ports.advance.await_args_list]


async def test_active_target_progresses_alongside_completed_return(outbound_host):
    host = outbound_host
    racks = OutboundRacks(host.outbound)
    racks.ports.advance = AsyncMock(wraps=racks.ports.advance)
    async with host.factory.begin() as session:
        target = await session.scalar(
            select(RackJob).where(RackJob.source_kind == "AUTO_OUTBOUND_TARGET")
        )
        returned = replace(
            origin("AUTO_OUTBOUND_RETURN"),
            work_line_id=1,
            task_id="t",
            point="Q",
            resources=target.resources,
        )
        job_id = await host.dispatch.register(session, returned)
        job = await session.get(RackJob, job_id)
        job.state, job.pending = "COMPLETED", False
        job.closure_reason = "LEGACY_CLOSED"
        job.closure_basis = {"reason": job.closure_reason}
        await session.flush()
        await racks.advance(session, task_id="t", now_ms=100)
        assert {call.kwargs["job_id"] for call in racks.ports.advance.await_args_list} == {
            target.id
        }


@pytest.mark.parametrize("blocker", ["unreleased_bin", "unresolved_decision", "missing_report"])
async def test_open_work_rules_out_completion_before_evidence_reads(decided_outbound, blocker):
    host = decided_outbound
    flow = TaskFlow(
        host.requests, roller=host.roller, dispatch=host.dispatch, outbound=host.outbound
    )
    host.outbound.closed = AsyncMock(wraps=host.outbound.closed)
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        if blocker != "unreleased_bin":
            work.release_decided_at_ms = 51
        decision = await session.scalar(
            select(AutoOutboundDecisionRound).where(AutoOutboundDecisionRound.unresolved)
        )
        if blocker != "unresolved_decision":
            decision.unresolved = False
        if blocker != "missing_report":
            plate = await session.get(AutoOutboundPlate, host.plate_id)
            plate.report_consumed_at_ms = 52
        await session.flush()
        assert await flow.advance(session, task_id="t", now_ms=100) == "WAITING"
        host.outbound.closed.assert_not_awaited()
        assert not await session.scalar(
            select(AutoTaskRequest.id).where(AutoTaskRequest.purpose == "COMPLETION")
        )


async def test_unconsumed_target_report_prevents_historical_evidence_reads(decided_outbound):
    host = decided_outbound
    host.outbound.closed = AsyncMock(wraps=host.outbound.closed)
    async with host.factory.begin() as session:
        job = await session.scalar(
            select(RackJob).where(RackJob.source_kind == "AUTO_OUTBOUND_TARGET")
        )
        first = await session.get(AutoOutboundPlate, host.plate_id)
        first.target_rack_job_id = job.id
        first.report_consumed_at_ms = 51
        grant = AutoOutboundDecisionRound(
            task_id="t",
            bin_work_id=host.work_id,
            purpose="WORK_PLAN",
            stage_key="next",
            round_no=2,
            operation="outbound.bin.work_plan@v1",
            operation_id="next",
            message_id=900,
            request_data={},
            unresolved=False,
        )
        session.add(grant)
        await session.flush()
        last = AutoOutboundPlate(
            task_id="t",
            bin_work_id=host.work_id,
            target_rack_job_id=job.id,
            grant_kind="WORK_PLAN",
            grant_operation_id=grant.operation_id,
            work_line_id=1,
            workline_code="AUTO",
            task_type="AUTO",
            plan_revision=1,
            grant_round_id=grant.id,
            grant_snapshot={},
            source_locator=first.source_locator,
            source_params={},
            source_arrival_snapshot={},
            pick_call_key="next",
        )
        session.add(last)
        await session.flush()
        assert not await host.outbound.target_reports_closed(session, job_id=job.id)
        host.outbound.closed.assert_not_awaited()

        # Consumed timestamps alone cannot replace the original WMS and ECS evidence.
        last.report_consumed_at_ms = 52
        await session.flush()
        assert not await host.outbound.target_reports_closed(session, job_id=job.id)
        host.outbound.closed.assert_awaited()
