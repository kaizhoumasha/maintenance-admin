import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.businesses.smt_auto import service as service_module
from app.businesses.smt_auto.locking import WorkLineBusy, lock_line, lock_workline
from app.businesses.smt_auto.models import AutoBinWork
from app.models import WorkLine
from app.reliable.lifecycle import database_failure_code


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


async def test_sweep_skips_workline_busy_and_continues(monkeypatch):
    service = _service_for_pending_test()
    service._pending = lambda _now_ms: {}

    class SnapshotSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        @asynccontextmanager
        async def begin(self):
            yield

    service.capabilities = SimpleNamespace(session_factory=SnapshotSession)

    async def pending_snapshot_ids(*args, **kwargs):
        return ()

    service.dispatch = SimpleNamespace(
        pending_snapshot_ids=pending_snapshot_ids,
        runnable_auto_ids=pending_snapshot_ids,
    )
    monkeypatch.setattr(service_module, "RACK_SOURCES", ())
    monkeypatch.setattr(service_module, "ROLLER_KINDS", ())

    class Snapshot:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def rewind(self):
            return None

        def kinds(self):
            return ("TASK",)

        def read_batch(self, kind, limit):
            if not hasattr(self, "read"):
                self.read = True
                return ("busy", "ready")
            return ()

    monkeypatch.setattr(service_module, "PendingSnapshot", Snapshot)
    calls = []

    async def advance(kind, record_id, **kwargs):
        calls.append(record_id)
        if record_id == "busy":
            raise WorkLineBusy(5)
        return "DONE"

    service.advance = advance
    monkeypatch.setattr(
        service_module,
        "log_exception",
        lambda *args, **kwargs: pytest.fail("WorkLineBusy must not be logged as a normal failure"),
    )

    assert await service.scan_pending() == 2
    assert calls == ["busy", "ready"]


async def test_busy_pending_is_not_failed_and_can_be_retried_after_contention(monkeypatch):
    service = _service_for_pending_test()
    service._pending = lambda _now_ms: {}

    class SnapshotSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        @asynccontextmanager
        async def begin(self):
            yield

    service.capabilities = SimpleNamespace(session_factory=SnapshotSession)

    async def runnable_auto_ids(*args, **kwargs):
        return ()

    service.dispatch = SimpleNamespace(runnable_auto_ids=runnable_auto_ids)
    monkeypatch.setattr(service_module, "ROLLER_KINDS", ())
    monkeypatch.setattr(service_module, "RACK_SOURCES", ())

    class Snapshot:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def rewind(self):
            return None

        def kinds(self):
            return ("BIN",)

        def read_batch(self, kind, limit):
            if not hasattr(self, "read"):
                self.read = True
                return ("bin-1",)
            return ()

    monkeypatch.setattr(service_module, "PendingSnapshot", Snapshot)
    attempts = []

    async def advance(kind, record_id, **kwargs):
        attempts.append(record_id)
        if len(attempts) == 1:
            raise WorkLineBusy(5)
        return "ADVANCED"

    service.advance = advance
    assert await service.scan_pending() == 1
    assert attempts == ["bin-1"]

    # A later Beat/sweep sees the same pending identity and can make progress.
    assert await service.scan_pending() == 1
    assert attempts == ["bin-1", "bin-1"]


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


async def test_archive_and_bin_release_progressions_propagate_workline_nowait(monkeypatch):
    service = object.__new__(service_module.SmtAutoService)
    calls = []

    async def lock_workline(session, work_line_id, *, nowait=False):
        calls.append((work_line_id, nowait))

    monkeypatch.setattr(service_module, "lock_workline", lock_workline)

    archive_calls = []

    async def clean_archive(session, **kwargs):
        archive_calls.append(kwargs)
        return "ARCHIVED"

    service.archive = SimpleNamespace(clean=clean_archive)
    assert (
        await service.advance_original(
            SimpleNamespace(), "ARCHIVE", "task-1", now_ms=1, nowait=True
        )
        == "ARCHIVED"
    )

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

    assert archive_calls == [{"task_id": "task-1", "now_ms": 1, "nowait": True}]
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
    from app.businesses.smt_auto.models import AutoTask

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
