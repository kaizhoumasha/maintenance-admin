import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select

from app.businesses.smt_auto.locking import lock_workline
from app.businesses.smt_auto.models import AutoBinWork, AutoOutboundDecisionRound, AutoOutboundPlate
from app.businesses.smt_auto.task_flow import TaskFlow
from app.businesses.smt_auto.transactions import AutoS1Transactions
from tests.businesses.smt_auto._outbound_support import decided_outbound, outbound_host  # noqa: F401


@pytest.mark.parametrize("blocker", ["bin", "round", "report", "evidence"])
async def test_completion_stops_at_first_definite_blocker(decided_outbound, blocker):  # noqa: F811
    host = decided_outbound
    checks = []

    async def closed(session, plate):
        checks.append(plate.id)
        return False

    flow = TaskFlow(
        host.requests,
        roller=host.roller,
        dispatch=host.dispatch,
        outbound=SimpleNamespace(closed=closed),
    )
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        plate = await session.get(AutoOutboundPlate, host.plate_id)
        decision = await session.scalar(
            select(AutoOutboundDecisionRound).where(AutoOutboundDecisionRound.unresolved)
        )
        assert decision
        if blocker != "bin":
            work.release_decided_at_ms = 51
        if blocker != "round":
            for original in await session.scalars(
                select(AutoOutboundDecisionRound).where(
                    AutoOutboundDecisionRound.task_id == "t", AutoOutboundDecisionRound.unresolved
                )
            ):
                original.unresolved = False
        if blocker != "report":
            plate.report_consumed_at_ms = 52
        history = range(1000, 1499 if blocker == "bin" else 1001)
        await session.execute(
            insert(AutoOutboundDecisionRound),
            [
                dict(
                    id=i,
                    task_id="t",
                    sorting_bin_id=work.id,
                    purpose="WORK_PLAN",
                    stage_key="history",
                    round_no=i,
                    operation="outbound.bin.work_plan@v1",
                    operation_id=f"history-{i}",
                    message_id=i,
                    request_snapshot={},
                    unresolved=False,
                )
                for i in history
            ],
        )
        await session.execute(
            insert(AutoOutboundPlate),
            [
                dict(
                    task_id="t",
                    sorting_bin_id=work.id,
                    grant_kind="WORK_PLAN",
                    grant_operation_id=f"history-{i}",
                    work_line_id=1,
                    workline_code="AUTO",
                    task_type="AUTO",
                    plan_revision=1,
                    grant_round_id=i,
                    grant_snapshot={},
                    source_locator_snapshot={
                        "type": "BIN_CELL",
                        "bin_code": work.bin_code,
                        "cell_id": "B1",
                    },
                    flow_kind="OUTBOUND_BIN",
                    source_kind="BIN_CELL",
                    source_bin_code=work.bin_code,
                    source_cell_id="B1",
                    source_params={},
                    source_arrival_snapshot={},
                    pick_call_key=f"history-{i}",
                    report_consumed_at_ms=52,
                    pending=False,
                )
                for i in history
            ],
        )
        await session.flush()
        assert await flow.advance(session, task_id="t", now_ms=100) == "WAITING"
        assert len(checks) == (1 if blocker == "evidence" else 0)


async def test_task_lock_timing_covers_first_acquisition_through_commit(s5_roller, caplog):
    class Service:
        async def advance_original(self, session, kind, record_id, **kwargs):
            await lock_workline(session, 1)
            await lock_workline(session, 1)
            return "WAITING"

    entry = AutoS1Transactions(
        SimpleNamespace(session_factory=s5_roller.factory), service=Service()
    )
    with caplog.at_level(logging.INFO, logger="app.businesses.smt_auto.transactions"):
        assert await entry.advance("TASK", "t", now_ms=10) == "WAITING"
    (metrics,) = [
        record.args for record in caplog.records if record.msg == "SMT AUTO lock timing %s"
    ]
    assert metrics["work_line_id"] == 1 and metrics["kind"] == "TASK"
    assert 0 < metrics["workline_lock_hold_ms"] <= metrics["transaction_ms"]
    assert metrics["workline_lock_wait_ms"] >= 0


async def test_task_reports_completion_cost_without_replaying_open_bin_history(
    decided_outbound,  # noqa: F811
    caplog,
):
    host = decided_outbound
    flow = TaskFlow(
        host.requests, roller=host.roller, dispatch=host.dispatch, outbound=host.outbound
    )
    entry = AutoS1Transactions(
        SimpleNamespace(session_factory=host.factory, wms=host.requests), task_flow=flow
    )
    with caplog.at_level(logging.INFO, logger="app.businesses.smt_auto.transactions"):
        assert await entry.advance("TASK", "t", now_ms=100) == "WAITING"
    (metric,) = [
        record.args for record in caplog.records if record.msg == "SMT AUTO lock timing %s"
    ]
    assert metric["task_id"] == "t" and metric["plate_check_count"] == 0
    assert 0 < metric["completion_check_ms"] <= metric["workline_lock_hold_ms"]


@pytest.mark.parametrize("terminal", [False, True])
async def test_no_target_report_replay_when_departure_is_impossible(
    outbound_host,  # noqa: F811
    terminal,
    monkeypatch,
):
    from app.businesses._components.rack_dispatch.models import RackJob
    from app.businesses.smt_auto.rack_ports import AutoRackPorts

    host = outbound_host
    ports = AutoRackPorts(host.dispatch, outbound=host.outbound)
    calls = []

    async def report_check(session, *, job_id):
        calls.append(job_id)
        return False

    monkeypatch.setattr(host.outbound, "target_reports_closed", report_check)
    async with host.factory.begin() as session:
        job = await session.scalar(
            select(RackJob).where(RackJob.source_kind == "AUTO_OUTBOUND_TARGET")
        )
        if terminal:
            job.pending = False
            job.state = "COMPLETED"
            job.closure_reason = "LEGACY_CLOSED"
            job.closure_basis = {"reason": "LEGACY_CLOSED"}
            await session.flush()
        state = job.state
        before = await host.dispatch.progress(session, job_id=job.id)
        after = await ports.advance(session, job_id=job.id, now_ms=100)
        assert after.state == state and after.actions == before.actions
        assert not calls
