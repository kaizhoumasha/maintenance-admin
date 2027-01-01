"""Bounded S1 entry must own fresh whole transactions, including failed commits."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import DBAPIError

from app.businesses.runtime import Capabilities


def failure(code, wrapped=False):
    error = DBAPIError(None, None, SimpleNamespace(sqlstate=code))
    if wrapped:
        from app.reliable.lifecycle import EvidencePersistenceError

        evidence = EvidencePersistenceError("integration evidence unavailable")
        evidence.__cause__ = error
        return evidence
    return error


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("kind", ["PREPARE_NEXT", "PREPARE_RESULT"])
@pytest.mark.parametrize("phase", ["body", "commit"])
async def test_serialization_restarts_the_whole_transaction(kind, phase, wrapped):
    from app.businesses.smt_auto.transactions import AutoS1Transactions

    events, sessions = [], []

    class Session:
        async def __aenter__(self):
            sessions.append(self)
            events.append("open")
            return self

        async def __aexit__(self, *args):
            events.append("close")

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        @asynccontextmanager
        async def begin(self):
            events.append("begin")
            try:
                yield
                events.append("commit")
                if phase == "commit" and len(sessions) < 3:
                    raise failure("40001", wrapped)
            except BaseException:
                events.append("rollback")
                raise

        async def connection(self, *, execution_options):
            assert execution_options == {"isolation_level": "SERIALIZABLE"}
            assert events[-1] == "begin"
            events.append("isolation")

    class Host:
        async def run(self, session, **kwargs):
            assert events[-1] == "isolation"
            assert kwargs == {
                ("work_line_id" if kind == "PREPARE_NEXT" else "task_id"): "id",
                "now_ms": 9,
            }
            events.append("body")
            if phase == "body" and len(sessions) < 3:
                raise failure("40001", wrapped)
            return "done"

        prepare_next = run
        advance_prepare = run

    entry = AutoS1Transactions(Capabilities(None, None, None, Session))
    entry.host = Host()
    assert await entry.advance(kind, "id", now_ms=9) == "done"
    assert len({id(session) for session in sessions}) == 3
    assert events.count("rollback") == 2 and events.count("body") == 3
    assert events[-2:] == ["commit", "close"]


async def test_serialization_retry_uses_bounded_jitter_and_keeps_work_identity(monkeypatch):
    from app.businesses.smt_auto import transactions as module
    from app.businesses.smt_auto.transactions import AutoS1Transactions

    sessions = []
    sleeps = []
    calls = []

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    monkeypatch.setattr(module.random, "uniform", lambda _start, _stop: 0.5)

    class Session:
        async def __aenter__(self):
            sessions.append(self)
            return self

        async def __aexit__(self, *args):
            return False

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        @asynccontextmanager
        async def begin(self):
            yield
            if len(sessions) < 3:
                raise failure("40001")

    class Host:
        async def prepare_next(self, session, **kwargs):
            calls.append(kwargs)
            return "done"

    entry = AutoS1Transactions(Capabilities(None, None, None, Session))
    entry.host = Host()
    assert await entry.advance("PREPARE_NEXT", "line-1", now_ms=9) == "done"

    assert calls == [{"work_line_id": "line-1", "now_ms": 9}] * 3
    assert sleeps == [0.0255, 0.0505]
    assert all(delay <= 0.1 for delay in sleeps)


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("code,attempts", [("40001", 3), ("23505", 1)])
async def test_failure_propagates_without_unbounded_retry(code, attempts, wrapped):
    from app.businesses.smt_auto.transactions import AutoS1Transactions

    opened = []

    class Session:
        async def __aenter__(self):
            opened.append(self)
            return self

        async def __aexit__(self, *args):
            pass

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        @asynccontextmanager
        async def begin(self):
            yield
            raise failure(code, wrapped)

    class Host:
        async def prepare_next(self, session, **kwargs):
            return "uncommitted"

    entry = AutoS1Transactions(Capabilities(None, None, None, Session))
    entry.host = Host()
    from app.reliable.lifecycle import EvidencePersistenceError

    with pytest.raises(EvidencePersistenceError if wrapped else DBAPIError) as caught:
        await entry.advance("PREPARE_NEXT", 1, now_ms=9)
    original = caught.value.__cause__ if wrapped else caught.value
    assert original.orig.sqlstate == code and len(opened) == attempts
    with pytest.raises(ValueError):
        await entry.advance("PRODUCTION", 1, now_ms=9)
    assert len(opened) == attempts


@pytest.mark.parametrize("phase", ["body", "commit"])
async def test_changed_rack_lock_set_restarts_fresh_whole_transaction(phase):
    from app.businesses._components.bin_roller.service import RackLockSetChanged
    from app.businesses.smt_auto.transactions import AutoS1Transactions

    sessions = []

    class Session:
        async def __aenter__(self):
            sessions.append(self)
            return self

        async def __aexit__(self, *args):
            pass

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        @asynccontextmanager
        async def begin(self):
            yield
            if phase == "commit" and len(sessions) < 3:
                raise RackLockSetChanged("changed")

    class Host:
        async def advance(self, session, **kwargs):
            assert kwargs == {"task_id": "t", "now_ms": 9}
            if phase == "body" and len(sessions) < 3:
                raise RackLockSetChanged("changed")
            return "confirmed"

    entry = AutoS1Transactions(Capabilities(None, None, None, Session), task_flow=Host())
    assert await entry.advance("TASK", "t", now_ms=9) == "confirmed"
    assert len({id(s) for s in sessions}) == 3


async def test_workline_busy_rolls_back_without_retrying():
    from app.businesses.smt_auto.locking import WorkLineBusy
    from app.businesses.smt_auto.transactions import AutoS1Transactions

    events, sessions = [], []

    class Session:
        async def __aenter__(self):
            sessions.append(self)
            events.append("open")
            return self

        async def __aexit__(self, *args):
            events.append("close")

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        @asynccontextmanager
        async def begin(self):
            events.append("begin")
            try:
                yield
            except BaseException:
                events.append("rollback")
                raise
            else:
                events.append("commit")

        async def connection(self, *, execution_options):
            assert execution_options == {"isolation_level": "SERIALIZABLE"}
            events.append("isolation")

    class Host:
        async def prepare_next(self, session, **kwargs):
            raise WorkLineBusy(7)

    entry = AutoS1Transactions(Capabilities(None, None, None, Session))
    entry.host = Host()
    with pytest.raises(WorkLineBusy) as caught:
        await entry.advance("PREPARE_NEXT", 7, now_ms=9)

    assert caught.value.work_line_id == 7
    assert len(sessions) == 1
    assert events == ["open", "begin", "isolation", "rollback", "close"]


async def test_service_progression_requests_workline_nowait():
    from app.businesses.smt_auto.transactions import AutoS1Transactions

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        @asynccontextmanager
        async def begin(self):
            yield

    class Service:
        async def advance_original(self, session, kind, record_id, **kwargs):
            assert (kind, record_id) == ("TASK", "task-1")
            assert kwargs == {"now_ms": 9, "nowait": True}
            return "DONE"

    entry = AutoS1Transactions(Capabilities(None, None, None, Session), service=Service())
    assert await entry.advance("TASK", "task-1", now_ms=9) == "DONE"


async def test_service_progression_workline_busy_rolls_back_without_retrying():
    from app.businesses.smt_auto.locking import WorkLineBusy
    from app.businesses.smt_auto.transactions import AutoS1Transactions

    events, sessions = [], []

    class Session:
        async def __aenter__(self):
            sessions.append(self)
            events.append("open")
            return self

        async def __aexit__(self, *args):
            events.append("close")

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        @asynccontextmanager
        async def begin(self):
            events.append("begin")
            try:
                yield
            except BaseException:
                events.append("rollback")
                raise
            else:
                events.append("commit")

        async def connection(self, *, execution_options):
            assert execution_options == {"isolation_level": "SERIALIZABLE"}
            events.append("isolation")

    class Service:
        async def advance_original(self, session, kind, record_id, **kwargs):
            assert kwargs == {"now_ms": 9, "nowait": True}
            raise WorkLineBusy(7)

    entry = AutoS1Transactions(Capabilities(None, None, None, Session), service=Service())
    with pytest.raises(WorkLineBusy) as caught:
        await entry.advance("TASK", "task-1", now_ms=9)

    assert caught.value.work_line_id == 7
    assert len(sessions) == 1
    assert events == ["open", "begin", "isolation", "rollback", "close"]
