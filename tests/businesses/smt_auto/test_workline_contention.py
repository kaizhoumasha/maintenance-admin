import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.businesses._components.bin_roller.models import BinPassage
from app.businesses._components.rack_dispatch.models import RackAction, RackJob
from app.businesses.smt_auto import service as service_module
from app.businesses.smt_auto.locking import WorkLineBusy, lock_line, lock_workline
from app.businesses.smt_auto.models import AutoBinWork, AutoTask
from app.core.clock import unix_ms
from app.models import WorkLine
from app.reliable.lifecycle import database_failure_code
from app.tasks import business_tasks
from tests.businesses.smt_auto._outbound_support import (  # noqa: F401
    decided_outbound,
    outbound_host,
)


@pytest.mark.parametrize("auto_receiver", ["postgres"], indirect=True)
async def test_nowait_workline_lock_maps_55p03_and_rolls_back(auto_receiver):
    flow = auto_receiver

    async with flow.factory() as holder:
        async with holder.begin():
            await holder.scalar(
                select(WorkLine.id).where(WorkLine.id == flow.line_id).with_for_update()
            )
            async with flow.factory() as contender:
                with pytest.raises(WorkLineBusy) as caught:
                    async with contender.begin():
                        await lock_line(contender, None, flow.line_id, nowait=True)
                assert caught.value.work_line_id == flow.line_id
                assert database_failure_code(caught.value.__cause__) == "55P03"

                async with contender.begin():
                    assert (
                        await contender.scalar(
                            select(WorkLine.id).where(WorkLine.id == flow.line_id)
                        )
                        == flow.line_id
                    )

    async with flow.factory.begin() as session:
        assert await lock_line(session, None, flow.line_id, nowait=True) == {}


@pytest.mark.parametrize("auto_receiver", ["postgres"], indirect=True)
async def test_workline_busy_does_not_serialize_another_line(auto_receiver):
    flow = auto_receiver
    async with flow.factory.begin() as setup:
        other = WorkLine(
            line_code="AUTO-OTHER",
            line_name="AUTO-OTHER",
            business_code="smt_auto",
            is_enabled=True,
        )
        setup.add(other)
        await setup.flush()
        other_id = other.id

    async with flow.factory() as holder:
        async with holder.begin():
            await holder.scalar(
                select(WorkLine.id).where(WorkLine.id == flow.line_id).with_for_update()
            )
            async with flow.factory.begin() as contender:
                assert await lock_line(contender, None, other_id, nowait=True) == {}


@pytest.mark.parametrize("auto_receiver", ["postgres"], indirect=True)
async def test_concurrent_progression_has_one_winner_and_one_busy(auto_receiver):
    flow = auto_receiver
    async with flow.factory.begin() as setup:
        work = AutoBinWork(
            work_line_id=flow.line_id,
            arrival_id="arrival-1",
            device_code="scan2",
            raw_bin_code="BIN-1",
            bin_code="BIN-1",
            scanned_at=1,
            association="TASK",
            business_type="outbound",
            pending=True,
        )
        setup.add(work)
        await setup.flush()
        work_id = work.id

    barrier = asyncio.Barrier(2)
    contention = asyncio.Event()
    progressed = []

    class Service:
        async def advance_original(self, session, kind, record_id, **kwargs):
            assert (kind, record_id) == ("BIN", work_id)
            assert kwargs == {"now_ms": 1, "nowait": True}
            async with asyncio.timeout(10):
                await barrier.wait()
                try:
                    await lock_workline(session, flow.line_id, nowait=True)
                except WorkLineBusy:
                    contention.set()
                    raise
                # Hold the row until PostgreSQL has rejected the competing NOWAIT.
                await contention.wait()
            subject = await session.get(AutoBinWork, work_id)
            assert subject is not None and subject.pending
            subject.pending = False
            progressed.append(record_id)
            return "ADVANCED"

    entry = service_module.AutoS1Transactions(flow.transactions.capabilities, service=Service())
    outcomes = await asyncio.gather(
        entry.advance("BIN", work_id, now_ms=1),
        entry.advance("BIN", work_id, now_ms=1),
        return_exceptions=True,
    )

    assert outcomes.count("ADVANCED") == 1, outcomes
    (busy,) = [outcome for outcome in outcomes if isinstance(outcome, WorkLineBusy)]
    assert busy.work_line_id == flow.line_id
    assert database_failure_code(busy.__cause__) == "55P03"
    assert progressed == [work_id]

    async with flow.factory.begin() as verify:
        subject = await verify.get(AutoBinWork, work_id)
        assert subject is not None and subject.pending is False


def _service_for_pending_test():
    service = object.__new__(service_module.SmtAutoService)
    service.wms = SimpleNamespace(clock=lambda: datetime.now(UTC))
    return service


async def test_exact_wakeup_returns_without_sweep_when_workline_is_busy(monkeypatch):
    service = _service_for_pending_test()

    async def advance(*args, **kwargs):
        raise WorkLineBusy(5)

    service.advance = advance
    service._pending = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("a busy exact wakeup must not start a full sweep")
    )

    assert (
        await service.scan_pending(
            operation="putaway.material.decide@v1", operation_id="operation-1"
        )
        == 0
    )


async def test_sweep_skips_workline_busy_and_continues(s5_roller, monkeypatch):
    service = service_module.SmtAutoService(s5_roller.dispatch.capabilities)
    calls = []

    async def advance(kind, record_id, **kwargs):
        calls.append(kind)
        if kind == "TASK":
            raise WorkLineBusy(1)
        return "DONE"

    service.advance = advance
    monkeypatch.setattr(
        service_module,
        "log_exception",
        lambda *args, **kwargs: pytest.fail("WorkLineBusy must not be logged as a normal failure"),
    )
    assert await service.scan_pending() == 2
    assert calls == ["TASK", "BIN"]


async def test_busy_pending_is_not_failed_and_can_be_retried_after_contention(s5_roller):
    service = service_module.SmtAutoService(s5_roller.dispatch.capabilities)
    now = datetime.now(UTC)
    service.wms.clock = lambda: now
    attempts = []

    async def advance(kind, record_id, **kwargs):
        if kind == "BIN":
            attempts.append(record_id)
            if len(attempts) == 1:
                raise WorkLineBusy(1)
        return "ADVANCED"

    service.advance = advance
    assert await service.scan_pending() == 2
    assert await service.scan_pending() == 1
    now += timedelta(seconds=1)
    assert await service.scan_pending() == 2
    assert len(attempts) == 2 and attempts[0] == attempts[1]


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_sweep_visits_bounded_component_pages_without_chasing_new_arrivals(
    s5_roller, monkeypatch
):
    service = service_module.SmtAutoService(s5_roller.dispatch.capabilities)

    def passage(number):
        return BinPassage(
            id=str(number),
            scope_id="t",
            scope_kind="TASK",
            owner_domain="smt_auto",
            work_line_id=1,
            scan2_event_id=number,
            scan2_visit_key=str(number),
            release_command_code=f"release-{number}",
        )

    async with s5_roller.factory.begin() as setup:
        setup.add_all([passage(1), passage(3)])
    read = service.roller.pending_snapshot_ids
    seen = []

    async def bounded(session, **kwargs):
        assert kwargs["limit"] == 1
        return await read(session, **kwargs)

    monkeypatch.setattr(service.roller, "pending_snapshot_ids", bounded)

    async def advance(kind, record_id, **kwargs):
        if kind == "SCAN2_RELEASE":
            seen.append(record_id)
            if record_id == "1":
                async with s5_roller.factory.begin() as session:
                    session.add(passage(2))

    service.advance = advance
    await service.scan_pending(limit=1)
    assert seen == ["1", "3"]


@pytest.mark.parametrize("auto_receiver", ["sqlite"], indirect=True)
async def test_busy_defer_persists_only_the_pending_identity_and_is_due_later(
    auto_receiver, monkeypatch
):
    from app.businesses.smt_auto.service import SmtAutoService

    flow = auto_receiver
    async with flow.factory.begin() as setup:
        work = AutoBinWork(
            work_line_id=flow.line_id,
            arrival_id="busy-arrival",
            device_code="scan2",
            raw_bin_code="BIN-C",
            bin_code="BIN",
            scanned_at=1,
            association="TASK",
            pending=True,
        )
        setup.add(work)
        await setup.flush()
        work_id = work.id

    service = object.__new__(SmtAutoService)
    service.capabilities = SimpleNamespace(session_factory=flow.factory)
    monkeypatch.setattr(service_module.random, "uniform", lambda _start, _stop: 300)
    await service._defer_busy("BIN", work_id, 1000)

    async with flow.factory.begin() as verify:
        row = await verify.get(AutoBinWork, work_id)
        assert row.pending is True
        assert row.next_check_at_ms == 1300
        assert not (await verify.scalars(service._pending(1299)["BIN"])).all()
        assert (await verify.scalars(service._pending(1300)["BIN"])).all() == [work_id]


async def test_report_progressions_lock_workline_nowait_before_consuming(monkeypatch):
    service = object.__new__(service_module.SmtAutoService)
    calls = []

    async def lock_workline(session, work_line_id, *, nowait=False):
        calls.append((work_line_id, nowait))

    monkeypatch.setattr(service_module, "lock_workline", lock_workline)

    class Session:
        def __init__(self, values):
            self.values = iter(values)

        async def scalar(self, _query):
            return next(self.values)

    inbound_calls = []

    async def advance_inbound_report(session, **kwargs):
        inbound_calls.append(kwargs)
        return "INBOUND"

    service.inbound = SimpleNamespace(advance_report=advance_inbound_report)
    assert (
        await service.advance_original(
            Session((11, 7)), "INBOUND_REPORT", "inbound-op", now_ms=1, nowait=True
        )
        == "INBOUND"
    )

    outbound_calls = []

    async def advance_outbound_report(session, **kwargs):
        outbound_calls.append(kwargs)
        return "OUTBOUND"

    service.outbound = SimpleNamespace(advance_report=advance_outbound_report)
    assert (
        await service.advance_original(Session((9,)), "OUTBOUND_REPORT", 9, now_ms=1, nowait=True)
        == "OUTBOUND"
    )

    assert calls == [(7, True), (9, True)]
    assert inbound_calls == [{"plate_id": 11, "now_ms": 1}]
    assert outbound_calls == [{"plate_id": 9, "now_ms": 1}]


async def test_bin_release_progression_propagate_workline_nowait(monkeypatch):
    service = object.__new__(service_module.SmtAutoService)
    calls = []

    async def lock_workline(session, work_line_id, *, nowait=False):
        calls.append((work_line_id, nowait))

    monkeypatch.setattr(service_module, "lock_workline", lock_workline)

    class Session:
        async def get(self, _model, _record_id):
            return SimpleNamespace(work_line_id=7, arrival_id="arrival-1")

    release_calls = []

    async def consume_release(session, **kwargs):
        release_calls.append(kwargs)
        return "RELEASED"

    service.task_flow = SimpleNamespace(consume_release=consume_release)
    assert (
        await service.advance_original(Session(), "BIN_RELEASE_RESULT", 11, now_ms=1, nowait=True)
        == "RELEASED"
    )

    assert release_calls == [{"work_line_id": 7, "arrival_id": "arrival-1", "now_ms": 1}]
    assert calls == [(7, True)]


async def test_archive_clean_passes_workline_nowait_to_lock(monkeypatch):
    from app.businesses.smt_auto.archive import Archive

    calls = []

    async def lock_line(session, dispatch, work_line_id, *, task_id, nowait=False):
        calls.append((dispatch, work_line_id, task_id, nowait))

    monkeypatch.setattr("app.businesses.smt_auto.locking.lock_line", lock_line)

    class Session:
        async def get(self, _model, _task_id):
            return SimpleNamespace(
                business_type="inbound",
                status="COMPLETED",
                work_line_id=7,
                closed_at_ms=None,
                pending=False,
                details_cleaned=False,
            )

        async def refresh(self, _task):
            return None

    dispatch = object()
    archive = Archive(None, SimpleNamespace(dispatch=dispatch))
    assert await archive.clean(Session(), task_id="task-1", now_ms=1, nowait=True) is False
    assert calls == [(dispatch, 7, "task-1", True)]


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_scan_runs_tasks_in_parallel_and_skips_locked_candidates(s5_roller):
    host = s5_roller
    async with host.factory.begin() as session:
        for line in (2, 3):
            session.add(
                WorkLine(
                    id=line,
                    line_code=f"L{line}",
                    line_name=f"L{line}",
                    business_code="smt_auto",
                    is_enabled=True,
                )
            )
            await session.flush()
            session.add(
                AutoTask(
                    task_id=str(line),
                    business_type="outbound",
                    work_line_id=line,
                    workline_code=f"L{line}",
                    issued_operation_id=f"issue-{line}",
                    issued_timestamp=1,
                    issued_data={},
                    status="EXECUTING",
                    dispatch_sequence=line,
                    plan_revision=0,
                )
            )
    svc = service_module.SmtAutoService(host.dispatch.capabilities)
    started = set()
    concurrent = asyncio.Event()

    async def advance(kind, record_id, **kwargs):
        if kind == "TASK":
            started.add(record_id)
            if len(started) == 2:
                concurrent.set()
            await concurrent.wait()

    svc.advance = advance
    async with host.factory.begin() as holder:
        await holder.get(AutoTask, "3", with_for_update=True)
        await asyncio.wait_for(svc.scan_pending(), 3)
    assert started == {"t", "2"}


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_overlapping_workers_claim_each_candidate_until_advance_returns(
    s5_roller, monkeypatch
):
    host = s5_roller

    def runtime(*_):
        service = service_module.SmtAutoService(host.dispatch.capabilities)
        service.advance = advance
        return SimpleNamespace(
            services={"smt_auto": service}, progressions={"smt_auto": service.scan_pending}
        )

    seen = []

    async def advance(kind, record_id, **kwargs):
        seen.append((kind, record_id))
        if kind == "TASK" and len(seen) == 1:
            await business_tasks.advance_pending(host.factory, "smt_auto")
            await business_tasks.advance_pending(
                host.factory,
                "smt_auto",
                operation="putaway.material.decide@v1",
                operation_id="fresh",
            )
        return "ADVANCED"

    monkeypatch.setattr(business_tasks, "_runtime", runtime)
    async with asyncio.timeout(5):
        await business_tasks.advance_pending(host.factory, "smt_auto")
    assert seen.count(("TASK", "t")) == 1
    assert ("INBOUND_DECISION", "fresh") in seen
    await business_tasks.advance_pending(host.factory, "smt_auto")
    assert seen.count(("TASK", "t")) == 2


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_busy_reschedules_eligible_tasks_without_changing_pending(s5_roller):
    host = s5_roller
    svc = service_module.SmtAutoService(host.dispatch.capabilities)
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        task.pending = False
    async with host.factory.begin() as holder:
        await holder.get(WorkLine, 1, with_for_update=True)
        await svc.scan_pending()
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        assert task.pending is False
        assert task.next_check_at_ms is not None
        assert await session.scalar(svc._pending(task.next_check_at_ms - 1)["TASK"]) is None
        assert await session.scalar(svc._pending(task.next_check_at_ms)["TASK"]) == "t"


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_busy_backoff_starts_when_contention_occurs_during_a_slow_sweep(s5_roller):
    host = s5_roller
    svc = service_module.SmtAutoService(host.dispatch.capabilities)
    now = datetime.now(UTC)
    svc.wms.clock = lambda: now

    async def advance(kind, record_id, **kwargs):
        nonlocal now
        if kind == "TASK":
            now += timedelta(seconds=5)
            raise WorkLineBusy(1)

    svc.advance = advance
    await svc.scan_pending()
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "t")
        assert task.pending
        assert 250 <= task.next_check_at_ms - unix_ms(now) <= 750


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("outbound_host", [("ARM02", "ARM01")], indirect=True)
@pytest.mark.parametrize("locked", [RackJob, RackAction, BinPassage])
async def test_nowait_covers_rack_jobs_actions_and_roller_checkpoints(decided_outbound, locked):  # noqa: F811
    host = decided_outbound
    async with host.factory.begin() as holder, host.factory() as contender:
        assert await holder.scalar(select(locked.id).with_for_update())
        with pytest.raises(WorkLineBusy) as busy:
            async with contender.begin(), asyncio.timeout(1):
                await lock_line(
                    contender, host.dispatch, 1, task_id="t", roller=host.roller, nowait=True
                )
        assert busy.value.work_line_id == 1
        assert database_failure_code(busy.value.__cause__) == "55P03"


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_busy_components_defer_only_the_original_candidate_across_workers(
    s5_roller,
    real_redis,
    monkeypatch,
):
    from app.core.identifiers import uuid7

    host = s5_roller
    async with host.factory.begin() as session:
        session.add(
            BinPassage(
                id=str(uuid7()),
                scope_id="t",
                scope_kind="TASK",
                owner_domain="smt_auto",
                work_line_id=1,
                scan2_event_id=11,
                scan2_visit_key="visit",
                release_command_code="release-1",
            )
        )
        session.add(
            RackJob(
                id=str(uuid7()),
                owner_domain="smt_auto",
                work_line_id=1,
                task_id="t",
                original_cycle_id="cycle",
                source_kind="AUTO_OUTBOUND_TARGET",
                source_ref="target",
                rack_id="R1",
            )
        )

    calls = []

    async def advance(kind, record_id, **kwargs):
        calls.append(kind)
        if kind in ("RACK", "SCAN2_RELEASE"):
            raise WorkLineBusy(1)

    async def terminal():
        return True

    def runtime(*_):
        service = service_module.SmtAutoService(host.dispatch.capabilities)
        service.advance = advance
        return SimpleNamespace(
            services={"smt_auto": service},
            progressions={"smt_auto": service.scan_pending},
            periodic_terminals={"smt_auto": terminal},
        )

    monkeypatch.setattr(business_tasks, "_runtime", runtime)
    monkeypatch.setattr(service_module, "_busy_retry_delay_ms", lambda: 750)
    await business_tasks.advance_pending(host.factory, "smt_auto")
    assert {"RACK", "SCAN2_RELEASE"} <= set(calls)
    calls.clear()
    result = await business_tasks.advance_pending(host.factory, "smt_auto", evaluate_terminal=True)
    assert {"TASK", "BIN"} <= set(calls)
    assert not {"RACK", "SCAN2_RELEASE"}.intersection(calls)
    assert not result.terminal
    await asyncio.sleep(0.8)
    await business_tasks.advance_pending(host.factory, "smt_auto")
    assert {"RACK", "SCAN2_RELEASE"} <= set(calls)


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_scoped_worker_can_run_with_a_single_pooled_connection(s5_roller, monkeypatch):
    from dataclasses import replace

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    original = s5_roller.factory.kw["bind"]
    engine = create_async_engine(
        original.url,
        execution_options=original.get_execution_options(),
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.5,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    service = service_module.SmtAutoService(
        replace(s5_roller.dispatch.capabilities, session_factory=factory)
    )
    runtime = SimpleNamespace(
        services={"smt_auto": service}, progressions={"smt_auto": service.scan_pending}
    )
    seen = []

    async def advance(kind, record_id, **kwargs):
        async with factory() as session:
            seen.append(await session.scalar(select(AutoTask.task_id)))

    service.advance = advance
    monkeypatch.setattr(business_tasks, "_runtime", lambda *_: runtime)
    try:
        await business_tasks.advance_pending(factory, "smt_auto")
        assert seen == ["t", "t"]
        assert engine.pool.checkedout() == 0
    finally:
        await engine.dispose()


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_line_passage_does_not_admit_unrelated_task_rows(s5_roller):
    service = service_module.SmtAutoService(s5_roller.dispatch.capabilities)
    async with s5_roller.factory.begin() as session:
        session.add(
            BinPassage(
                id="line-passage",
                scope_id="run",
                scope_kind="LINE",
                owner_domain="smt_auto",
                work_line_id=1,
                scan1_event_id=1,
                scan1_visit_key="visit",
            )
        )

    async def consume(session, work):
        return work.record_id

    service.roller.advance = consume
    async with s5_roller.factory.begin() as holder:
        await holder.get(AutoTask, "t", with_for_update=True)
        assert await service.advance("PASSAGE", "line-passage") == "line-passage"


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_independent_rack_candidates_progress_concurrently(s5_roller):
    from dataclasses import replace

    from tests.businesses.rack_dispatch import origin

    h = s5_roller
    svc = service_module.SmtAutoService(h.dispatch.capabilities)
    async with h.factory.begin() as s:
        s.add(
            WorkLine(
                id=2, line_code="L2", line_name="L2", business_code="smt_auto", is_enabled=True
            )
        )
        await s.flush()
        s.add(
            AutoTask(
                task_id="t2",
                business_type="outbound",
                work_line_id=2,
                workline_code="L2",
                issued_operation_id="i2",
                issued_timestamp=1,
                issued_data={},
                status="EXECUTING",
                dispatch_sequence=1,
                plan_revision=0,
            )
        )
        await s.flush()
        ids = set()
        for line, tid in [(1, "t"), (2, "t2")]:
            ids.add(
                await svc.dispatch.register(
                    s,
                    replace(
                        origin("AUTO_OUTBOUND_RETURN"),
                        task_id=tid,
                        point="Q",
                        work_line_id=line,
                        source_ref=tid,
                    ),
                )
            )
    start = set()
    both = asyncio.Event()
    timedout = []

    async def advance(kind, record_id, **kwargs):
        if kind == "RACK":
            start.add(record_id)
            if start == ids:
                both.set()
            try:
                await asyncio.wait_for(both.wait(), timeout=0.5)
            except TimeoutError:
                timedout.append(record_id)

    svc.advance = advance
    await svc.scan_pending()
    assert start == ids, (start, ids)
    assert not timedout, timedout


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_report_skips_contended_material_row(decided_outbound):  # noqa: F811
    from app.businesses.smt_auto.models import AutoOutboundPlate

    h = decided_outbound
    service = service_module.SmtAutoService(h.dispatch.capabilities)
    async with h.factory.begin() as holder:
        await holder.get(AutoOutboundPlate, h.plate_id, with_for_update=True)
        with pytest.raises(service_module.WorkLineBusy):
            await asyncio.wait_for(
                service.advance("OUTBOUND_REPORT", h.plate_id, now_ms=55), timeout=1.25
            )


async def queued_pair(host):
    service = service_module.SmtAutoService(host.dispatch.capabilities)
    service.roller = host.roller
    async with host.factory.begin() as session:
        line = await session.get(WorkLine, 1)
        line.position_bindings = dict(INBOUND_LEFT="L", INBOUND_RIGHT="R")
        (await session.get(AutoTask, "t")).status = "COMPLETED"
        await session.delete(await session.scalar(select(AutoBinWork)))
        for sequence, key in enumerate(("head", "tail"), 2):
            session.add(
                AutoTask(
                    task_id=key,
                    business_type="outbound",
                    work_line_id=1,
                    workline_code="LINE",
                    issued_operation_id=f"issued{sequence}",
                    issued_timestamp=sequence,
                    issued_data={},
                    status="QUEUED",
                    dispatch_sequence=sequence,
                )
            )
    return service


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("hold_head", [False, True])
@pytest.mark.parametrize("sweep", [False, True])
async def test_queued_task_only_prepares_its_own_turn_without_waiting(s5_roller, hold_head, sweep):
    host = s5_roller
    service = await queued_pair(host)
    async with host.factory.begin() as holder:
        if hold_head:
            await holder.get(AutoTask, "head", with_for_update=True)
        if sweep:
            await asyncio.wait_for(service.scan_pending(), 1.5)
        else:
            assert await asyncio.wait_for(service.advance("TASK", "tail", now_ms=201), 1.5) is None
        assert await holder.get(WorkLine, 1, with_for_update={"nowait": True})
        expected = "PREPARING" if sweep and not hold_head else "QUEUED"
        assert (await holder.get(AutoTask, "head", populate_existing=True)).status == expected
        assert (await holder.get(AutoTask, "tail")).status == "QUEUED"
    await service.scan_pending()
    async with host.factory() as session:
        assert (await session.get(AutoTask, "head")).status == "PREPARING"
        assert (await session.get(AutoTask, "tail")).status == "QUEUED"


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("deferred", [True, False])
async def test_queue_distinguishes_dispatch_time_from_worker_backoff(s5_roller, deferred):
    host = s5_roller
    service = await queued_pair(host)
    future = unix_ms(service.wms.clock()) + 60000
    async with host.factory.begin() as session:
        head = await session.get(AutoTask, "head")
        if deferred:
            head.next_check_at_ms = future
        else:
            head.not_before_ms = future
    assert await service.scan_pending() == (0 if deferred else 1)
    async with host.factory() as session:
        assert (await session.get(AutoTask, "head")).status == "QUEUED"
        assert (await session.get(AutoTask, "tail")).status == (
            "QUEUED" if deferred else "PREPARING"
        )
