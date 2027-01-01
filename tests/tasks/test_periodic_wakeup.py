import asyncio
from datetime import UTC, datetime
from queue import Empty
from types import SimpleNamespace

import pytest
from celery import Celery
from redis.exceptions import RedisError
from sqlalchemy import text

from app.core.identifiers import uuid7


@pytest.fixture
def publisher_app(monkeypatch):
    from app.tasks import business_tasks as tasks

    app = Celery(
        "periodic-wakeup-test",
        broker="memory://",
        backend="redis://127.0.0.1:1/0",
        set_as_current=False,
    )
    app.conf.task_default_queue = "periodic_" + uuid7().hex

    def advance(business, operation=None, operation_id=None, notified_at_ms=None):
        return 0

    task = app.task(name="business.advance_pending", shared=False, lazy=False)(advance)
    monkeypatch.setattr(tasks, "advance_business_pending", task)
    try:
        yield app
    finally:
        app.close()


class FakePeriodicLease:
    instances = []

    def __init__(self, *_args, **_kwargs):
        self.owners = {}
        self.completed = {}
        self.claimed = set()
        self.instances.append(self)

    def stopped_token(self, business):
        return None

    def resume(self, business):
        self.resumed = business

    def acquire(self, business, token):
        if business in self.owners:
            return False
        self.owners[business] = token
        return True

    def claim(self, business, token):
        owner = self.owners.get(business)
        if owner is not None and owner != token:
            return None
        if owner is None and business in self.completed:
            return None
        if (business, token) in self.claimed:
            return None
        execution_token = str(uuid7())
        self.owners[business] = execution_token
        return execution_token

    def heartbeat(self, business, token):
        return FakeHeartbeat()

    def should_yield(self, business, token):
        return False

    def release(self, business, token, *, terminal=False, scanned=False):
        if self.owners.get(business) == token:
            self.completed[business] = token
            self.claimed.discard((business, token))
            del self.owners[business]
            return True
        return False


class FakeHeartbeat:
    def close(self):
        return None


def periodic_scheduler(monkeypatch, publisher_app):
    from app.tasks import periodic_wakeup

    FakePeriodicLease.instances.clear()
    monkeypatch.setattr(periodic_wakeup, "PeriodicWakeupLease", FakePeriodicLease)
    return periodic_wakeup.PeriodicWakeupScheduler(app=publisher_app, lazy=True)


def queue_messages(app):
    with app.connection_for_write() as connection:
        queue = connection.SimpleQueue(app.conf.task_default_queue)
        try:
            messages = []
            while True:
                try:
                    messages.append(queue.get(block=False))
                except Empty:
                    return messages
        finally:
            queue.close()


def test_periodic_scheduler_publishes_only_one_business_trigger(monkeypatch, publisher_app):
    from app.tasks.celery_app import celery_app

    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    monkeypatch.setattr(publisher_app, "now", lambda: now[0])
    scheduler = periodic_scheduler(monkeypatch, publisher_app)
    entry = scheduler.Entry(
        name="business-pending",
        app=publisher_app,
        last_run_at=now[0],
        **celery_app.conf.beat_schedule["advance-business-coarse_sorting"],
    )

    with publisher_app.connection_for_write() as connection, connection.Producer() as producer:
        scheduler.apply_async(entry, producer=producer, advance=False)
        scheduler.apply_async(entry, producer=producer, advance=False)

    messages = queue_messages(publisher_app)
    assert len(messages) == 1
    assert messages[0].headers["trigger_kind"] == "periodic"
    assert messages[0].headers["business"] == "coarse_sorting"
    assert messages[0].headers["periodic_lease_token"]
    assert messages[0].headers["expires"]
    messages[0].ack()


def test_celery_beat_uses_the_periodic_wakeup_scheduler():
    from app.tasks.celery_app import celery_app
    from app.tasks.periodic_wakeup import PeriodicWakeupScheduler

    assert celery_app.conf.beat_scheduler is PeriodicWakeupScheduler


def test_immediate_wakeup_does_not_use_periodic_lease(publisher_app, monkeypatch):
    from app import business_wakeups
    from app.tasks import business_tasks

    FakePeriodicLease.instances.clear()
    monkeypatch.setattr(business_wakeups, "get_periodic_wakeup_lease", FakePeriodicLease)
    monkeypatch.setattr(
        business_tasks, "advance_business_pending", publisher_app.tasks["business.advance_pending"]
    )

    business_wakeups.enqueue_business("coarse_sorting", operation="x@v1", operation_id="op-1")

    messages = queue_messages(publisher_app)
    assert len(messages) == 1
    assert messages[0].headers["trigger_kind"] == "immediate"
    [lease] = FakePeriodicLease.instances
    assert lease.resumed == "coarse_sorting"
    assert not lease.owners
    assert not lease.claimed
    messages[0].ack()


def test_periodic_task_releases_lease_after_success(monkeypatch):
    from app.tasks import business_tasks

    FakePeriodicLease.instances.clear()
    lease = FakePeriodicLease()
    lease.owners["coarse_sorting"] = "lease-1"
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease, raising=False)
    monkeypatch.setattr(business_tasks, "run_with_factory", lambda _url, _work: 7)

    task = business_tasks.advance_business_pending
    task.push_request(
        id="task-1",
        headers={
            "trigger_kind": "periodic",
            "business": "coarse_sorting",
            "periodic_lease_token": "lease-1",
        },
    )
    try:
        assert task.run("coarse_sorting") == 7
    finally:
        task.pop_request()

    assert lease.owners == {}


def test_periodic_task_drops_duplicate_delivery_with_same_token(monkeypatch):
    from app.tasks import business_tasks

    lease = FakePeriodicLease()
    lease.owners["coarse_sorting"] = "lease-1"
    lease.claimed.add(("coarse_sorting", "lease-1"))
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease, raising=False)
    run_calls = []
    monkeypatch.setattr(business_tasks, "run_with_factory", lambda *_args: run_calls.append(True))

    task = business_tasks.advance_business_pending
    task.push_request(
        id="task-duplicate",
        headers={
            "trigger_kind": "periodic",
            "business": "coarse_sorting",
            "periodic_lease_token": "lease-1",
        },
    )
    try:
        assert task.run("coarse_sorting") == 0
    finally:
        task.pop_request()

    assert run_calls == []


def test_periodic_task_releases_recovered_lease_when_claim_fails(monkeypatch):
    from app.tasks import business_tasks

    lease = FakePeriodicLease()

    def fail_claim(_business, _token):
        raise RedisError("redis claim failed")

    monkeypatch.setattr(lease, "claim", fail_claim)
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease, raising=False)

    task = business_tasks.advance_business_pending
    task.push_request(
        id="task-claim-failure",
        headers={
            "trigger_kind": "periodic",
            "business": "coarse_sorting",
            "periodic_lease_token": "expired",
        },
    )
    try:
        assert task.run("coarse_sorting") == 0
    finally:
        task.pop_request()

    assert lease.owners == {}


def test_periodic_task_does_not_complete_other_claim_when_recovery_claim_fails(monkeypatch):
    from app.tasks import business_tasks

    lease = FakePeriodicLease()
    lease.claimed.add(("coarse_sorting", "expired"))
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease, raising=False)

    task = business_tasks.advance_business_pending
    task.push_request(
        id="task-existing-claim",
        headers={
            "trigger_kind": "periodic",
            "business": "coarse_sorting",
            "periodic_lease_token": "expired",
        },
    )
    try:
        assert task.run("coarse_sorting") == 0
    finally:
        task.pop_request()

    assert lease.owners == {}
    assert lease.completed == {}
    assert ("coarse_sorting", "expired") in lease.claimed


def test_periodic_task_drops_message_after_newer_periodic_task_completed(monkeypatch):
    from app.tasks import business_tasks

    lease = FakePeriodicLease()
    lease.completed["coarse_sorting"] = "newer-token"
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease, raising=False)
    run_calls = []
    monkeypatch.setattr(business_tasks, "run_with_factory", lambda *_args: run_calls.append(True))

    task = business_tasks.advance_business_pending
    task.push_request(
        id="task-1",
        headers={
            "trigger_kind": "periodic",
            "business": "coarse_sorting",
            "periodic_lease_token": "old-token",
        },
    )
    try:
        assert task.run("coarse_sorting") == 0
    finally:
        task.pop_request()

    assert run_calls == []


def test_periodic_task_drops_stale_lease_without_running_business(monkeypatch):
    from app.tasks import business_tasks

    lease = FakePeriodicLease()
    lease.owners["coarse_sorting"] = "current-token"
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease, raising=False)
    run_calls = []
    monkeypatch.setattr(business_tasks, "run_with_factory", lambda *_args: run_calls.append(True))

    task = business_tasks.advance_business_pending
    task.push_request(
        id="task-1",
        headers={
            "trigger_kind": "periodic",
            "business": "coarse_sorting",
            "periodic_lease_token": "expired",
        },
    )
    try:
        assert task.run("coarse_sorting") == 0
    finally:
        task.pop_request()

    assert run_calls == []


def test_periodic_task_recovers_after_expired_lease(monkeypatch):
    from app.tasks import business_tasks

    lease = FakePeriodicLease()
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease, raising=False)
    monkeypatch.setattr(business_tasks, "run_with_factory", lambda _url, _work: 3)

    task = business_tasks.advance_business_pending
    task.push_request(
        id="task-1",
        headers={
            "trigger_kind": "periodic",
            "business": "coarse_sorting",
            "periodic_lease_token": "expired",
        },
    )
    try:
        assert task.run("coarse_sorting") == 3
    finally:
        task.pop_request()

    assert lease.owners == {}


def test_periodic_task_releases_lease_after_failure(monkeypatch):
    from app.tasks import business_tasks

    lease = FakePeriodicLease()
    lease.owners["coarse_sorting"] = "lease-1"
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease, raising=False)

    def fail(*_args):
        raise RuntimeError("transient")

    monkeypatch.setattr(business_tasks, "run_with_factory", fail)

    task = business_tasks.advance_business_pending
    task.push_request(
        id="task-1",
        headers={
            "trigger_kind": "periodic",
            "business": "coarse_sorting",
            "periodic_lease_token": "lease-1",
        },
    )
    try:
        with pytest.raises(RuntimeError, match="transient"):
            task.run("coarse_sorting")
    finally:
        task.pop_request()

    assert lease.owners == {}


def test_beat_restart_preserves_overdue_maintenance(publisher_app, tmp_path, monkeypatch):
    from celery.schedules import crontab

    from app.tasks.periodic_wakeup import PeriodicWakeupScheduler

    now = [datetime(2026, 1, 1, 2, 59, tzinfo=UTC)]
    monkeypatch.setattr(publisher_app, "now", lambda: now[0])
    publisher_app.conf.beat_schedule = {
        "maintenance": {
            "task": "audit.archive_old",
            "schedule": crontab(hour=3, minute=0, app=publisher_app),
        }
    }
    filename = str(tmp_path / "beat")
    scheduler = PeriodicWakeupScheduler(app=publisher_app, schedule_filename=filename)
    scheduler.close()
    now[0] = datetime(2026, 1, 1, 3, 1, tzinfo=UTC)
    restarted = PeriodicWakeupScheduler(app=publisher_app, schedule_filename=filename)
    try:
        assert restarted.schedule["maintenance"].is_due().is_due
    finally:
        restarted.close()


@pytest.fixture
def lease_prefix():
    return f"test:{uuid7()}:"


@pytest.fixture
def redis_lease(real_redis, monkeypatch, lease_prefix):
    import os

    from app.tasks import periodic_wakeup

    # The shared recheck uses a fixed business key even across parallel pytest workers.
    prefix = lease_prefix
    for name in (
        "IMMEDIATE_KEY_PREFIX",
        "LEASE_KEY_PREFIX",
        "COMPLETED_KEY_PREFIX",
        "STOPPED_KEY_PREFIX",
        "FENCE_KEY_PREFIX",
        "BUSY_KEY_PREFIX",
    ):
        monkeypatch.setattr(periodic_wakeup, name, prefix + getattr(periodic_wakeup, name))
    lease = periodic_wakeup.PeriodicWakeupLease(os.environ["TEST_REDIS_URL"])
    try:
        yield lease
    finally:
        for key in lease.redis.scan_iter(match=f"{prefix}*"):
            lease.redis.delete(key)
        lease.redis.close()


@pytest.fixture
def periodic_tick(pg_worker_url, redis_lease, monkeypatch):
    from app.tasks import business_tasks as tasks

    monkeypatch.setattr(tasks.get_settings(), "DATABASE_URL", pg_worker_url)
    monkeypatch.setattr(tasks, "get_periodic_wakeup_lease", lambda: redis_lease)

    def tick(code):
        token = str(uuid7())
        assert redis_lease.acquire(code, token)
        task = tasks.advance_business_pending
        task.push_request(
            headers={"trigger_kind": "periodic", "business": code, "periodic_lease_token": token}
        )
        try:
            return task.run(code)
        finally:
            task.pop_request()

    return tick


@pytest.fixture
def periodic_worker(periodic_tick, monkeypatch):
    from app.tasks import business_tasks as tasks

    calls = []

    def runtime(factory, business):
        async def scan():
            calls.append(("scan", business))
            return 1

        async def check():
            calls.append(("check", business))
            return False

        return SimpleNamespace(progressions={business: scan}, periodic_terminals={business: check})

    monkeypatch.setattr(tasks, "_runtime", runtime)
    return periodic_tick, calls


async def hold_scan(session, code):
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('business.advance_pending'), hashtext(:code))"),
        {"code": code},
    )


async def test_busy_periodic_preserves_future_retry(periodic_tick, pg_sessions, redis_lease):
    from app.businesses.xray.models import Reel

    deadline = int(datetime(2100, 1, 1, tzinfo=UTC).timestamp() * 1000)
    identity = str(uuid7())
    async with pg_sessions.begin() as session:
        session.add(
            Reel(
                id=identity,
                work_line_id=1,
                workline_code="X",
                device_id=1,
                device_code="D",
                reel_id=identity,
                next_check_at_ms=deadline,
            )
        )
    try:
        async with pg_sessions.begin() as holder:
            await hold_scan(holder, "xray")
            assert await asyncio.wait_for(asyncio.to_thread(periodic_tick, "xray"), 3) == 0
        assert await asyncio.to_thread(periodic_tick, "xray") == 0
        assert redis_lease.stopped_token("xray") is None
        async with pg_sessions() as session:
            reel = await session.get(Reel, identity)
            assert reel.pending and reel.next_check_at_ms == deadline
    finally:
        async with pg_sessions.begin() as session:
            await session.delete(await session.get(Reel, identity))


async def test_busy_periodic_yields_then_waits_and_resets_after_scan(
    periodic_worker, pg_sessions, redis_lease, wait_for_lock
):
    tick, calls = periodic_worker
    code = "smt_auto"
    assert redis_lease.reserve_immediate(code, "first") == ("first", True)
    owner = redis_lease.claim_immediate(code, "first")
    assert redis_lease.reserve_immediate(code, "next") == ("next", False)
    async with pg_sessions.begin() as holder:
        await hold_scan(holder, code)
        for _ in range(3):
            assert await asyncio.wait_for(asyncio.to_thread(tick, code), 3) == 0
            assert redis_lease.stopped_token(code) is None
        assert calls == []
        assert await asyncio.wait_for(asyncio.to_thread(tick, "smt_manual"), 3) == 1
        assert redis_lease.finish_immediate(code, owner) == "next"
        fourth = asyncio.create_task(asyncio.to_thread(tick, code))
        await wait_for_lock(fourth)
        assert not fourth.done()
        assert calls == [("scan", "smt_manual"), ("check", "smt_manual")]
    assert await asyncio.wait_for(fourth, 5) == 1
    assert calls[-2:] == [("scan", code), ("check", code)]
    async with pg_sessions.begin() as holder:
        await hold_scan(holder, code)
        assert await asyncio.wait_for(asyncio.to_thread(tick, code), 3) == 0


async def test_busy_counter_unavailable_waits_instead_of_skipping(
    periodic_worker, pg_sessions, redis_lease, wait_for_lock, monkeypatch
):
    tick, calls = periodic_worker
    attempted = []

    def unavailable(*args):
        attempted.append(True)
        raise RedisError("counter unavailable")

    monkeypatch.setattr(redis_lease, "should_yield", unavailable)
    async with pg_sessions.begin() as holder:
        await hold_scan(holder, "smt_auto")
        pending = asyncio.create_task(asyncio.to_thread(tick, "smt_auto"))
        await wait_for_lock(pending)
        assert not pending.done()
        assert not calls
    assert await asyncio.wait_for(pending, 5) == 1
    assert attempted


def test_stale_execution_cannot_spend_or_reset_yields(redis_lease):
    from app.tasks.periodic_wakeup import lease_key

    code = uuid7().hex
    assert redis_lease.acquire(code, "first")
    old = redis_lease.claim(code, "first")
    redis_lease.redis.delete(lease_key(code))
    for i in range(4):
        assert redis_lease.acquire(code, str(i))
        owner = redis_lease.claim(code, str(i))
        assert redis_lease.should_yield(code, old)
        assert redis_lease.should_yield(code, owner) is (i < 3)
        assert not redis_lease.release(code, old, scanned=True)
        assert redis_lease.release(code, owner)


@pytest.mark.parametrize("replacement", ["new_owner", "completed"])
def test_worker_rechecks_ownership_at_claim(monkeypatch, redis_lease, replacement):
    from app.tasks import business_tasks

    business = uuid7().hex
    lease = redis_lease
    assert lease.acquire(business, "old")
    claim = lease.claim

    def race(code, token):
        assert lease.release(code, token)
        if replacement == "new_owner":
            assert lease.acquire(code, "new")
        return claim(code, token)

    monkeypatch.setattr(lease, "claim", race)
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease)
    monkeypatch.setattr(business_tasks, "run_with_factory", lambda *_: 7)
    task = business_tasks.advance_business_pending
    task.push_request(
        headers={"trigger_kind": "periodic", "business": business, "periodic_lease_token": "old"}
    )
    try:
        assert task.run(business) == 0
    finally:
        task.pop_request()


def test_old_worker_cannot_release_redelivered_execution(monkeypatch, redis_lease):
    from app.tasks import business_tasks
    from app.tasks.periodic_wakeup import claim_key, lease_key

    business = uuid7().hex
    lease = redis_lease
    assert lease.acquire(business, "original")
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: lease)

    def expire_and_redeliver(*_):
        lease.redis.delete(lease_key(business), claim_key(business, "original"))
        assert lease.acquire(business, "original")
        assert lease.claim(business, "original")
        return 1

    monkeypatch.setattr(business_tasks, "run_with_factory", expire_and_redeliver)
    task = business_tasks.advance_business_pending
    task.push_request(
        headers={
            "trigger_kind": "periodic",
            "business": business,
            "periodic_lease_token": "original",
        }
    )
    try:
        assert task.run(business) == 1
        assert not lease.acquire(business, "next")
    finally:
        task.pop_request()


def test_only_claimed_execution_can_renew_or_release(redis_lease):
    from concurrent.futures import ThreadPoolExecutor

    business = uuid7().hex
    assert redis_lease.acquire(business, "publication")
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: redis_lease.claim(business, "publication"), range(8)))
    winners = [token for token in claims if token]
    assert len(winners) == 1
    assert not redis_lease.renew(business, "publication")
    assert not redis_lease.release(business, "publication")
    assert redis_lease.renew(business, winners[0])
    assert redis_lease.release(business, winners[0])
    assert not redis_lease.claim(business, "publication")
    assert redis_lease.acquire(business, "next")


@pytest.mark.parametrize(
    "code", ["smt_auto", "smt_manual", "coarse_sorting", "xray", "opening_machine"]
)
async def test_empty_business_reaches_terminal_via_worker(callback_db, code):
    from app.tasks.business_tasks import advance_pending

    outcome = await advance_pending(callback_db, code, evaluate_terminal=True)
    assert outcome.progressed == 0
    assert outcome.terminal is True


async def test_zero_due_preserves_future_retry_and_active_opening_task(callback_db):
    from app.businesses.opening_machine.models import OpeningTask
    from app.businesses.xray.models import Reel
    from app.tasks.business_tasks import advance_pending

    async with callback_db.begin() as session:
        session.add(
            Reel(
                id=str(uuid7()),
                work_line_id=1,
                workline_code="X",
                device_id=1,
                device_code="D",
                reel_id=str(uuid7()),
                next_check_at_ms=int(datetime(2100, 1, 1, tzinfo=UTC).timestamp() * 1000),
            )
        )
        session.add(
            OpeningTask(
                id=str(uuid7()),
                task_id="T",
                workline_code="O",
                product_code="P",
                task_version=1,
                requested_sets=1,
                dispatch_sequence=1,
                state="STARTED",
                pending=False,
            )
        )
    for code in ("xray", "opening_machine"):
        outcome = await advance_pending(callback_db, code, evaluate_terminal=True)
        assert outcome.progressed == 0
        assert outcome.terminal is False


@pytest.mark.parametrize("terminal,wake", [(True, False), (True, True), (False, False)])
def test_stop_requires_current_execution_and_no_new_wakeup(
    redis_lease, monkeypatch, terminal, wake
):
    from app.tasks import business_tasks as tasks

    business = uuid7().hex
    lease = redis_lease
    assert lease.acquire(business, "published")
    monkeypatch.setattr(tasks, "get_periodic_wakeup_lease", lambda: lease)

    def advance(*_):
        if wake:
            lease.resume(business)
            assert not lease.acquire(business, "racer")
        return tasks.PendingAdvanceResult(0, terminal)

    monkeypatch.setattr(tasks, "run_with_factory", advance)
    task = tasks.advance_business_pending
    task.push_request(
        headers={
            "trigger_kind": "periodic",
            "business": business,
            tasks.LEASE_TOKEN_HEADER: "published",
        }
    )
    try:
        assert task.run(business) == 0
    finally:
        task.pop_request()
    if terminal and not wake:
        assert not lease.acquire(business, "suppressed")
        assert not lease.claim(business, "stale")
        lease.resume(business)
    assert lease.acquire(business, "next")


def test_new_immediate_resumes_before_broker_failure(redis_lease, publisher_app, monkeypatch):
    from app import business_wakeups
    from app.tasks import business_tasks

    business = uuid7().hex
    monkeypatch.setattr(business_wakeups.catalog, "progressions", lambda: [business])
    monkeypatch.setattr(business_wakeups, "get_periodic_wakeup_lease", lambda: redis_lease)
    assert redis_lease.acquire(business, "published")
    owner = redis_lease.claim(business, "published")
    assert redis_lease.release(business, owner, terminal=True)
    assert not redis_lease.acquire(business, "blocked")

    def unavailable(**_):
        raise ConnectionError

    monkeypatch.setattr(business_tasks.advance_business_pending, "apply_async", unavailable)
    with pytest.raises(ConnectionError):
        business_wakeups.enqueue_business(business)
    assert redis_lease.acquire(business, "fallback")


@pytest.mark.parametrize("code", ["smt_auto", "smt_manual"])
async def test_sorting_stops_only_after_its_own_task_closes(callback_db, code):
    from app.businesses.smt_auto.models import AutoTask
    from app.businesses.smt_manual.models import ManualTask
    from app.tasks.business_tasks import _runtime

    model = AutoTask if code == "smt_auto" else ManualTask
    other = "smt_manual" if code == "smt_auto" else "smt_auto"
    checks = _runtime(callback_db, None).periodic_terminals
    task_id = str(uuid7())
    async with callback_db.begin() as session:
        session.add(
            model(
                task_id=task_id,
                business_type="outbound",
                work_line_id=1,
                workline_code="SMT",
                issued_operation_id=str(uuid7()),
                issued_timestamp=1,
                issued_data={},
                dispatch_sequence=1,
                status="EXECUTING",
                pending=False,
            )
        )
    assert not await checks[code]()
    assert await checks[other]()
    async with callback_db.begin() as session:
        task = await session.get(model, task_id)
        task.status = "COMPLETED"
    assert await checks[code]()


def stop_business(lease, code):
    assert lease.acquire(code, "first")
    owner = lease.claim(code, "first")
    assert lease.release(code, owner, terminal=True)
    return owner


def test_beat_does_not_query_stopped_businesses_before_publishing_active_work(
    redis_lease, publisher_app, monkeypatch
):
    from app.tasks import business_tasks, periodic_wakeup

    scheduler = periodic_wakeup.PeriodicWakeupScheduler(app=publisher_app, lazy=True)
    scheduler.periodic_lease = redis_lease
    checks = []
    monkeypatch.setattr(business_tasks, "has_pending_work", lambda code: checks.append(code))
    codes = [uuid7().hex for _ in range(5)]
    for code in codes[:-1]:
        stop_business(redis_lease, code)
    with publisher_app.connection_for_write() as connection, connection.Producer() as producer:
        for code in codes:
            entry = scheduler.Entry(
                name=code,
                task="business.advance_pending",
                args=(code,),
                options={"ignore_result": True},
                schedule=5,
                app=publisher_app,
            )
            scheduler.apply_async(entry, producer=producer, advance=False)
    assert not checks
    [message] = queue_messages(publisher_app)
    assert message.payload[0] == [codes[-1]]
    message.ack()


@pytest.mark.parametrize("failure", [None, TimeoutError, RuntimeError])
def test_stopped_scheduler_recovers_missed_wakeup_once(
    redis_lease, publisher_app, monkeypatch, failure
):
    from app.tasks import business_tasks, periodic_wakeup
    from app.tasks.celery_app import celery_app

    code, idle, changed = (uuid7().hex for _ in range(3))
    monkeypatch.setattr(business_tasks.catalog, "progressions", lambda: [code, idle, changed])
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: redis_lease)
    for business in (code, idle, changed):
        stop_business(redis_lease, business)
    scheduler = periodic_wakeup.PeriodicWakeupScheduler(app=publisher_app, lazy=True)
    scheduler.periodic_lease = redis_lease
    entry = scheduler.Entry(
        name="job",
        task="business.advance_pending",
        args=(code,),
        options={"ignore_result": True},
        schedule=5,
        app=publisher_app,
    )
    checks = []

    def pending(business):
        checks.append(business)
        if business == changed:
            redis_lease.resume(changed)
            stop_business(redis_lease, changed)
            return True
        if business == code and failure:
            raise failure
        return business == code

    monkeypatch.setattr(business_tasks, "has_pending_work", pending)
    with publisher_app.connection_for_write() as connection, connection.Producer() as producer:
        for _ in range(2):
            scheduler.apply_async(entry, producer=producer, advance=False)
        assert not queue_messages(publisher_app)
        assert not checks
        config = celery_app.conf.beat_schedule["recheck-stopped-businesses"]
        assert config["schedule"] == 60
        recheck = scheduler.Entry(name="recheck", app=publisher_app, **config)
        for _ in range(2):
            scheduler.apply_async(recheck, producer=producer, advance=False)
        [probe] = queue_messages(publisher_app)
        assert probe.headers["task"] == "business.recheck_stopped"
        assert probe.headers["expires"]
        assert not checks
        task = celery_app.tasks[probe.headers["task"]]
        for _ in range(2):
            task.push_request(headers=probe.headers)
            try:
                task.run(*probe.payload[0])
            finally:
                task.pop_request()
        probe.ack()
        assert checks == [code, idle, changed]
        assert redis_lease.stopped_token(idle)
        assert redis_lease.stopped_token(changed)
        assert not redis_lease.stopped_token(code)

        # The next probe can detect a missed notification after an idle round.
        monkeypatch.setattr(business_tasks, "has_pending_work", lambda name: name == idle)
        scheduler.apply_async(recheck, producer=producer, advance=False)
        [next_probe] = queue_messages(publisher_app)
        task.push_request(headers=next_probe.headers)
        try:
            task.run(*next_probe.payload[0])
        finally:
            task.pop_request()
        next_probe.ack()
        assert not redis_lease.stopped_token(idle)
        assert redis_lease.stopped_token(changed)
        for _ in range(2):
            scheduler.apply_async(entry, producer=producer, advance=False)
    [message] = queue_messages(publisher_app)
    assert message.headers["trigger_kind"] == "periodic"
    assert redis_lease.claim(code, message.headers["periodic_lease_token"])
    message.ack()


def test_business_beat_tick_expires_before_its_recovery_lease():
    from app.tasks.celery_app import celery_app
    from app.tasks.periodic_wakeup import LEASE_SECONDS, PERIODIC_TASK_EXPIRES_SECONDS

    assert 0 < PERIODIC_TASK_EXPIRES_SECONDS < LEASE_SECONDS
    for business in ("smt_auto", "smt_manual"):
        options = celery_app.conf.beat_schedule[f"advance-business-{business}"]["options"]
        assert options["expires"] == PERIODIC_TASK_EXPIRES_SECONDS


@pytest.mark.parametrize("redis_down", [False, True])
def test_immediate_publication_survives_stopped_or_unavailable_gate(
    redis_lease, publisher_app, monkeypatch, redis_down
):
    from app import business_wakeups

    code = uuid7().hex
    monkeypatch.setattr(business_wakeups.catalog, "progressions", lambda: [code])
    monkeypatch.setattr(business_wakeups, "get_periodic_wakeup_lease", lambda: redis_lease)
    assert redis_lease.acquire(code, "publish")
    owner = redis_lease.claim(code, "publish")
    assert redis_lease.release(code, owner, terminal=True)
    if redis_down:

        def unavailable(_code):
            raise RedisError

        monkeypatch.setattr(redis_lease, "resume", unavailable)
    business_wakeups.enqueue_business(code, "test@v1", "operation-1")
    [message] = queue_messages(publisher_app)
    assert message.headers["trigger_kind"] == "immediate"
    assert message.payload[0][:3] == [code, "test@v1", "operation-1"]
    assert "periodic_lease_token" not in message.headers
    message.ack()
    if not redis_down:
        assert redis_lease.acquire(code, "next")


def test_stale_release_and_recheck_cannot_replace_new_stop(redis_lease):
    from app.tasks.periodic_wakeup import lease_key

    code = uuid7().hex
    assert redis_lease.acquire(code, "old")
    old = redis_lease.claim(code, "old")
    redis_lease.redis.delete(lease_key(code))
    assert redis_lease.acquire(code, "next")
    new = redis_lease.claim(code, "next")
    assert not redis_lease.release(code, old, terminal=True)
    assert redis_lease.stopped_token(code) is None
    assert redis_lease.release(code, new, terminal=True)
    assert not redis_lease.resume_if_stopped(code, old)
    assert redis_lease.stopped_token(code) == new


@pytest.fixture
def immediate_flow(redis_lease, publisher_app, monkeypatch):
    from app import business_wakeups
    from app.tasks import business_tasks
    from app.tasks.celery_app import celery_app

    monkeypatch.setattr(business_wakeups, "get_periodic_wakeup_lease", lambda: redis_lease)
    monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", lambda: redis_lease)
    task = celery_app.tasks["business.advance_pending"]

    def consume(message, scan):
        with monkeypatch.context() as worker:
            worker.setattr(business_tasks, "run_with_factory", lambda _, work: scan())
            task.push_request(id=message.headers["id"], headers=message.headers)
            try:
                return task.run(*message.payload[0])
            finally:
                task.pop_request()

    return business_wakeups.enqueue_business, consume


def test_concurrent_wakeups_merge_by_business_and_resume_beat(
    immediate_flow, publisher_app, redis_lease
):
    from concurrent.futures import ThreadPoolExecutor

    wake, consume = immediate_flow
    code = "smt_manual"
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(wake, [code] * 32))
    # Even an event folded into the queued scan must fence a periodic terminal decision.
    assert redis_lease.acquire(code, "beat")
    owner = redis_lease.claim(code, "beat")
    wake(code)
    assert redis_lease.release(code, owner, terminal=True)
    assert redis_lease.acquire(code, "fallback")
    wake("coarse_sorting")
    messages = queue_messages(publisher_app)
    assert [m.payload[0] for m in messages] == [[code], ["coarse_sorting"]]
    for message in messages:
        assert consume(message, lambda: 1) == 1
        assert consume(message, lambda: pytest.fail("duplicate delivery")) == 0
        message.ack()
    wake(code)
    [fresh] = queue_messages(publisher_app)
    assert consume(fresh, lambda: 2) == 2
    fresh.ack()


def test_events_during_each_scan_schedule_one_followup_after_exit(immediate_flow, publisher_app):
    wake, consume = immediate_flow
    code = "smt_manual"
    wake(code)
    for _ in range(2):
        [current] = queue_messages(publisher_app)

        def during_scan(current=current):
            for _ in range(12):
                wake(code)
            assert queue_messages(publisher_app) == []
            assert consume(current, lambda: pytest.fail("concurrent duplicate")) == 0
            return 3

        assert consume(current, during_scan) == 3
        current.ack()
        wake(code)  # Joins the followup queued by the worker.
    [last] = queue_messages(publisher_app)
    assert consume(last, lambda: 0) == 0
    last.ack()
    assert queue_messages(publisher_app) == []


def test_failed_scan_still_wakes_for_new_events(immediate_flow, publisher_app):
    wake, consume = immediate_flow
    code = "smt_manual"
    wake(code)
    [current] = queue_messages(publisher_app)

    def fail():
        wake(code)
        wake(code)
        raise RuntimeError("scan failed")

    with pytest.raises(RuntimeError, match="scan failed"):
        consume(current, fail)
    current.ack()
    [retry] = queue_messages(publisher_app)
    assert consume(retry, lambda: 1) == 1
    retry.ack()


def test_failed_followup_does_not_hold_slot_or_mask_result(
    immediate_flow, publisher_app, redis_lease, monkeypatch
):
    wake, consume = immediate_flow
    code = "smt_manual"
    wake(code)
    [current] = queue_messages(publisher_app)

    def fail_publish(**_):
        raise ConnectionError

    def during_scan():
        wake(code)
        return 5

    with monkeypatch.context() as blocked:
        blocked.setattr(
            publisher_app.tasks["business.advance_pending"], "apply_async", fail_publish
        )
        assert consume(current, during_scan) == 5
    current.ack()
    assert redis_lease.acquire(code, "beat")
    wake(code)
    [next_event] = queue_messages(publisher_app)
    assert consume(next_event, lambda: 1) == 1
    next_event.ack()


def test_exact_operations_and_legacy_scans_do_not_take_shared_slot(immediate_flow, publisher_app):
    wake, consume = immediate_flow
    code = "smt_auto"
    wake(code)
    operation = "putaway.material.decide@v1"
    for identity in ("a", "b"):
        wake(code, operation, identity)
    publisher_app.tasks["business.advance_pending"].apply_async(
        args=(code,), headers={"trigger_kind": "immediate"}, ignore_result=True
    )
    shared, first, second, legacy = queue_messages(publisher_app)
    assert [m.payload[0][:3] for m in (first, second)] == [
        [code, operation, "a"],
        [code, operation, "b"],
    ]
    for message in (first, second, legacy):
        assert consume(message, lambda: 1) == 1
        message.ack()
    wake(code)
    assert queue_messages(publisher_app) == []
    assert consume(shared, lambda: 2) == 2
    shared.ack()


def test_expired_owner_cannot_overwrite_a_new_queued_scan(
    immediate_flow, publisher_app, redis_lease
):
    from app.tasks.periodic_wakeup import IMMEDIATE_KEY_PREFIX

    wake, consume = immediate_flow
    code = "smt_manual"
    lock_name = IMMEDIATE_KEY_PREFIX + code
    wake(code)
    [old] = queue_messages(publisher_app)

    def lose_ownership():
        wake(code)
        assert 0 < redis_lease.redis.ttl(lock_name) <= redis_lease.ttl
        redis_lease.redis.pexpire(lock_name, 0)
        wake(code)
        return 1

    assert consume(old, lose_ownership) == 1
    assert consume(old, lambda: pytest.fail("stale delivery")) == 0
    old.ack()
    wake(code)
    [replacement] = queue_messages(publisher_app)
    redis_lease.redis.pexpire(lock_name, 0)
    assert consume(replacement, lambda: 2) == 2
    replacement.ack()


@pytest.mark.parametrize("phase", ["publisher", "worker"])
def test_unavailable_immediate_lease_still_scans(immediate_flow, publisher_app, monkeypatch, phase):
    from app import business_wakeups
    from app.tasks import business_tasks

    def unavailable():
        raise RedisError

    wake, consume = immediate_flow
    code = "smt_manual"
    if phase == "publisher":
        monkeypatch.setattr(business_wakeups, "get_periodic_wakeup_lease", unavailable)
    else:
        monkeypatch.setattr(business_tasks, "get_periodic_wakeup_lease", unavailable)
    wake(code)
    [message] = queue_messages(publisher_app)
    assert consume(message, lambda: 7) == 7
    message.ack()


def test_xray_merged_triggers_trace_the_queued_and_followup_tasks(
    immediate_flow, publisher_app, caplog
):
    import logging

    caplog.set_level(logging.INFO, logger="app.xray_dispatch_trace")
    wake, consume = immediate_flow
    triggers = [str(uuid7()) for _ in range(4)]
    for identity in triggers[:2]:
        wake("xray", operation_id=identity)
    [first] = queue_messages(publisher_app)

    def during_scan():
        for identity in triggers[2:]:
            wake("xray", operation_id=identity)
        return 1

    assert consume(first, during_scan) == 1
    first.ack()
    [second] = queue_messages(publisher_app)
    assert consume(second, lambda: 1) == 1
    second.ack()
    committed = [r for r in caplog.records if getattr(r, "stage", "") == "wms_result_committed"]
    assert [r.task_id for r in committed] == [first.headers["id"]] * 2 + [second.headers["id"]] * 2
    for record, identity in zip(committed, triggers, strict=True):
        assert identity in record.getMessage()


def test_slow_scan_keeps_merged_events_until_handoff(immediate_flow, publisher_app, redis_lease):
    import time

    wake, consume = immediate_flow
    code = "smt_manual"
    redis_lease.ttl = 3
    wake(code)
    [current] = queue_messages(publisher_app)

    def slow_scan():
        wake(code)
        time.sleep(redis_lease.ttl + 0.1)
        wake(code)
        assert queue_messages(publisher_app) == []
        return 1

    assert consume(current, slow_scan) == 1
    current.ack()
    [next_scan] = queue_messages(publisher_app)
    assert consume(next_scan, lambda: 2) == 2
    next_scan.ack()


def test_late_broker_error_preserves_newer_reservation(
    immediate_flow, publisher_app, redis_lease, monkeypatch
):
    from app.tasks.periodic_wakeup import IMMEDIATE_KEY_PREFIX

    wake, consume = immediate_flow
    code = "smt_manual"
    task = publisher_app.tasks["business.advance_pending"]
    publish = task.apply_async

    def lost_response(**kwargs):
        monkeypatch.setattr(task, "apply_async", publish)
        redis_lease.redis.pexpire(IMMEDIATE_KEY_PREFIX + code, 0)
        wake(code)
        raise ConnectionError

    monkeypatch.setattr(task, "apply_async", lost_response)
    with pytest.raises(ConnectionError):
        wake(code)
    wake(code)
    [replacement] = queue_messages(publisher_app)
    assert consume(replacement, lambda: 1) == 1
    replacement.ack()


def test_business_publications_bypass_legacy_backlog(publisher_app, redis_lease, monkeypatch):
    from app import business_wakeups
    from app.tasks.celery_app import celery_app
    from app.tasks.periodic_wakeup import PeriodicWakeupScheduler

    monkeypatch.setattr(business_wakeups, "get_periodic_wakeup_lease", lambda: redis_lease)
    publisher_app.conf.update(
        task_queues=celery_app.conf.task_queues,
        task_routes=celery_app.conf.task_routes,
    )
    scheduler = PeriodicWakeupScheduler(app=publisher_app, lazy=True)
    scheduler.periodic_lease = redis_lease
    with publisher_app.connection_for_write() as connection, connection.Producer() as producer:
        legacy = connection.SimpleQueue(publisher_app.conf.task_default_queue)
        legacy.put("untouched")
        business_wakeups.enqueue_business("smt_manual")
        business_wakeups.enqueue_business("smt_auto", "test@v1", "op")
        for key in ("advance-business-smt_manual", "recheck-stopped-businesses"):
            entry = scheduler.Entry(
                name=key, app=publisher_app, **celery_app.conf.beat_schedule[key]
            )
            scheduler.apply_async(entry, producer=producer, advance=False)
        for name, arguments in [
            ("business.immediate", [["smt_manual"], ["smt_auto", "test@v1", "op"]]),
            ("business.periodic", [["smt_manual"]]),
            ("business.recovery", [[]]),
        ]:
            with connection.SimpleQueue(name) as queue:
                for expected in arguments:
                    message = queue.get(block=False)
                    assert message.payload[0][:3] == expected
                    if name == "business.recovery":
                        assert message.headers["task"] == "business.recheck_stopped"
                        assert message.headers["expires"]
                    message.ack()
                assert queue.qsize() == 0
        assert legacy.qsize() == 1
        untouched = legacy.get(block=False)
        assert untouched.payload == "untouched"
        untouched.ack()
        legacy.close()


@pytest.mark.parametrize("kind", ["immediate", "periodic", "recovery"])
def test_queued_legacy_lease_cannot_suppress_dedicated_publication(redis_lease, lease_prefix, kind):
    from app.tasks import periodic_wakeup as wake

    code = wake.RECHECK_TASK if kind == "recovery" else "smt_manual"
    prefix = lease_prefix
    redis = redis_lease.redis
    if kind == "immediate":
        key = f"{prefix}celery:immediate-wakeup:{code}"
        redis.hset(key, "queued", "legacy")
        redis.expire(key, 300)
        assert redis_lease.reserve_immediate(code, "fresh") == ("fresh", True)
        assert redis.hget(key, "queued") == "legacy"
        assert not redis_lease.claim_immediate(code, "legacy")
    else:
        key = f"{prefix}celery:periodic-wakeup:{code}"
        redis.set(key, "legacy", ex=300)
        assert redis_lease.acquire(code, "fresh")
        assert redis.get(key) == "legacy"
        assert not redis_lease.claim(code, "legacy")
