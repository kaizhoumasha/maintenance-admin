"""Broker isolation and cross-worker serialization of pending scans."""

import asyncio
from types import SimpleNamespace

import pytest

from app.tasks import business_tasks as tasks
from app.tasks.celery_app import celery_app


@pytest.mark.parametrize(
    ("name", "kind", "expected"),
    [
        ("business.advance_pending", "immediate", "business.immediate"),
        ("business.advance_pending", "periodic", "business.periodic"),
        ("business.recheck_stopped", "periodic", "business.recovery"),
        ("transport.scan_stuck", None, "celery"),
    ],
)
def test_worker_subscriptions_include_each_published_queue(name, kind, expected):
    options = {"headers": {"trigger_kind": kind}} if kind else {}
    assert expected in {q.name for q in celery_app.conf.task_queues or ()} | {
        celery_app.conf.task_default_queue
    }
    assert celery_app.amqp.router.route(options, name)["queue"].name == expected


def test_sorting_uses_only_shared_pending_task_and_releases_results():
    from app.tasks.periodic_wakeup import LEASE_SECONDS, PERIODIC_TASK_EXPIRES_SECONDS

    assert PERIODIC_TASK_EXPIRES_SECONDS < LEASE_SECONDS
    for business in ("smt_auto", "smt_manual"):
        entry = celery_app.conf.beat_schedule[f"advance-business-{business}"]
        assert entry["task"] == "business.advance_pending"
        assert entry["args"] == (business,)
        assert entry["options"]["ignore_result"] is True
        assert entry["options"]["expires"] == PERIODIC_TASK_EXPIRES_SECONDS
    assert not any(name.startswith(("smt_auto.", "smt_manual.")) for name in celery_app.tasks)


@pytest.mark.parametrize("trigger", ["periodic", "immediate", "exact"])
async def test_legacy_scan_serializes_only_its_own_business(pg_sessions, monkeypatch, trigger):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def scan(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        return 1

    async def check():
        return False

    runtime = SimpleNamespace(
        progressions={"smt_auto": scan, "smt_manual": scan},
        periodic_terminals={"smt_auto": check},
    )
    monkeypatch.setattr(tasks, "_runtime", lambda *_: runtime)
    kwargs = {"operation": "test@v1", "operation_id": "op", "notified_at_ms": 42}
    options = kwargs if trigger == "exact" else {}
    if trigger == "periodic":
        # A periodic scan that has exhausted its yields must also serialize.
        options = {"evaluate_terminal": True, "yield_if_busy": lambda: False}
    legacy = asyncio.create_task(tasks.advance_pending(pg_sessions, "smt_auto"))
    await asyncio.wait_for(entered.wait(), 5)
    other = asyncio.create_task(tasks.advance_pending(pg_sessions, "smt_auto", **options))
    try:
        assert await asyncio.wait_for(tasks.advance_pending(pg_sessions, "smt_manual"), 3) == 1
        done, _ = await asyncio.wait([other], timeout=0.2)
        assert not done, "a second scan entered before the original finished"
        assert calls == [{}, {}]
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(legacy, other), 5)
    assert results[1] == (tasks.PendingAdvanceResult(1, False) if trigger == "periodic" else 1)
    assert calls[-1] == (kwargs if trigger == "exact" else {})


async def test_scan_failure_allows_next_business_scan(pg_sessions, monkeypatch):
    async def fail():
        raise RuntimeError("scan failed")

    async def succeed():
        return 1

    runtime = SimpleNamespace(progressions={"xray": fail})
    monkeypatch.setattr(tasks, "_runtime", lambda *_: runtime)
    with pytest.raises(RuntimeError, match="scan failed"):
        await tasks.advance_pending(pg_sessions, "xray")
    runtime.progressions["xray"] = succeed
    assert await asyncio.wait_for(tasks.advance_pending(pg_sessions, "xray"), 3) == 1


async def test_discovery_guard_ends_before_execution(pg_sessions, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def scan(*, discovery_guard=None, operation_id=None, **kwargs):
        if operation_id:
            return 2
        if discovery_guard:
            async with discovery_guard() as acquired:
                assert acquired
                calls.append("discovered")
        entered.set()
        await release.wait()
        return 1

    runtime = SimpleNamespace(
        progressions={"auto": scan}, services={"auto": SimpleNamespace(scoped_pending=True)}
    )
    monkeypatch.setattr(tasks, "_runtime", lambda *_: runtime)
    sweep = asyncio.create_task(tasks.advance_pending(pg_sessions, "auto"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert (
            await asyncio.wait_for(
                tasks.advance_pending(pg_sessions, "auto", operation="test@v1", operation_id="id"),
                2,
            )
            == 2
        )
        assert calls == ["discovered"]
    finally:
        release.set()
        await sweep


async def test_yielded_discovery_does_not_stop_or_reset_periodic_scans(pg_sessions, monkeypatch):
    async def scan(*, discovery_guard, **kwargs):
        async with discovery_guard() as acquired:
            assert not acquired
            return 0

    async def terminal():
        pytest.fail("a yielded scan has no terminal evidence")

    runtime = SimpleNamespace(
        progressions={"auto": scan},
        services={"auto": SimpleNamespace(scoped_pending=True)},
        periodic_terminals={"auto": terminal},
    )
    monkeypatch.setattr(tasks, "_runtime", lambda *_: runtime)
    async with tasks._scan_guard(pg_sessions, "auto", None):
        result = await tasks.advance_pending(
            pg_sessions, "auto", evaluate_terminal=True, yield_if_busy=lambda: True
        )
    assert result == 0
