from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.businesses.smt_auto.locking import lock_line
from app.businesses.smt_auto.models import (
    AutoBinWork,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoOutboundSourceMember,
    AutoSupplyMember,
    AutoTaskInput,
)
from app.businesses.smt_auto.transactions import AutoS1Transactions
from tests.businesses.smt_auto._outbound_support import (  # noqa: F401
    accepted_target,
    decided_outbound,
    outbound_host,  # noqa: F811
)


async def test_reuse_is_limited_to_covered_jobs_in_one_advance(
    outbound_host,  # noqa: F811
    monkeypatch,
):
    host = outbound_host
    locks = AsyncMock(wraps=host.dispatch.lock_admission_jobs)
    monkeypatch.setattr(host.dispatch, "lock_admission_jobs", locks)

    class Service:
        async def advance_original(self, session, kind, record_id, **kwargs):
            first = await lock_line(session, host.dispatch, 1, roller=host.roller)
            assert first and await lock_line(session, host.dispatch, 1) == first
            await lock_line(session, host.dispatch, 1, include_job_ids=("historical",))
            assert "historical" in locks.call_args.kwargs["job_ids"]
            await lock_line(session, host.dispatch, 1, include_job_ids=("other",))
            await lock_line(session, host.dispatch, 1, roller=host.roller)
            await lock_line(session, host.dispatch, 1, include_job_ids=("historical",))

    entry = AutoS1Transactions(SimpleNamespace(session_factory=host.factory), service=Service())
    for expected in (3, 6):
        await entry.advance("TASK", "t", now_ms=10)
        assert locks.await_count == expected


async def test_partial_admission_cannot_cover_full_line_or_rolled_back_savepoint(
    outbound_host,  # noqa: F811
    monkeypatch,
):
    host = outbound_host
    locks = AsyncMock(wraps=host.dispatch.lock_admission_actions)
    monkeypatch.setattr(host.dispatch, "lock_admission_actions", locks)

    class Service:
        async def advance_original(self, session, kind, record_id, **kwargs):
            await lock_line(session, host.dispatch, 1, task_id="t")
            nested = await session.begin_nested()
            await lock_line(session, host.dispatch, 1, roller=host.roller)
            await nested.rollback()
            await lock_line(session, host.dispatch, 1, roller=host.roller)

    entry = AutoS1Transactions(SimpleNamespace(session_factory=host.factory), service=Service())
    await entry.advance("TASK", "t", now_ms=10)
    assert locks.await_count == 3


@pytest.mark.parametrize("mode", ["history", "replace", "missing"])
async def test_active_target_checks_only_when_release_is_possible(
    decided_outbound,  # noqa: F811
    mode,
    monkeypatch,
):
    host = decided_outbound
    target = (
        accepted_target(rack_id="other", preparation="REPLACE")
        if mode == "replace"
        else accepted_target()
    )
    await host.settle("outbound.bin.material.decide@v1", target)
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.final_decision_round_id is not None
        assert bool(plate.put_call_key) == (mode != "replace")
        rows = {
            m: list(await session.scalars(select(m)))
            for m in (
                AutoTaskInput,
                AutoBinWork,
                AutoOutboundSourceMember,
                AutoSupplyMember,
                AutoOutboundPlate,
                AutoOutboundDecisionRound,
            )
        }
        (job,) = await host.dispatch.jobs(
            session, work_line_id=1, source_kinds=("AUTO_OUTBOUND_TARGET",)
        )
        if mode == "missing":
            plan = rows[AutoTaskInput][0]
            plan.effective_request = {
                **plan.effective_request,
                "added_bin_source_racks": [{"rack_id": "r", "rack_face": ["90"]}],
            }
        reads = AsyncMock(wraps=host.requests.get_result)
        monkeypatch.setattr(host.requests, "get_result", reads)
        result = await host.outbound.target_demand(session, job=job, rows=rows)
        assert result == {"history": "CONTINUE", "replace": "NONE", "missing": "UNKNOWN"}[mode]
        if mode == "history":
            assert not reads.await_count
        if mode == "replace":
            assert reads.await_count


async def test_newly_admitted_job_requires_full_lock_and_recheck(
    outbound_host,  # noqa: F811
    monkeypatch,
):
    host = outbound_host
    added = SimpleNamespace(id="new-job")
    jobs = AsyncMock(side_effect=[(), (), (), (added,), (added,), (added,), (added,)])
    monkeypatch.setattr(host.dispatch, "admission_jobs", jobs)
    locks = AsyncMock(wraps=host.dispatch.lock_admission_jobs)
    monkeypatch.setattr(host.dispatch, "lock_admission_jobs", locks)

    class Service:
        async def advance_original(self, session, kind, record_id, **kwargs):
            await lock_line(session, host.dispatch, 1)
            await lock_line(session, host.dispatch, 1)

    entry = AutoS1Transactions(SimpleNamespace(session_factory=host.factory), service=Service())
    await entry.advance("TASK", "t", now_ms=10)
    assert locks.await_count == 2
    assert locks.call_args.kwargs["job_ids"] == ("new-job",)
