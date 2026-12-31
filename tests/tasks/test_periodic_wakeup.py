from datetime import UTC, datetime
from queue import Empty

import pytest
from celery import Celery
from redis.exceptions import RedisError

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

    def release(self, business, token):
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
    messages[0].ack()


def test_celery_beat_uses_the_periodic_wakeup_scheduler():
    from app.tasks.celery_app import celery_app
    from app.tasks.periodic_wakeup import PeriodicWakeupScheduler

    assert celery_app.conf.beat_scheduler is PeriodicWakeupScheduler


def test_immediate_wakeup_does_not_use_periodic_lease(publisher_app, monkeypatch):
    from app import business_wakeups
    from app.tasks import business_tasks, periodic_wakeup

    FakePeriodicLease.instances.clear()
    monkeypatch.setattr(periodic_wakeup, "PeriodicWakeupLease", FakePeriodicLease)
    monkeypatch.setattr(
        business_tasks, "advance_business_pending", publisher_app.tasks["business.advance_pending"]
    )

    business_wakeups.enqueue_business("coarse_sorting", operation="x@v1", operation_id="op-1")

    messages = queue_messages(publisher_app)
    assert len(messages) == 1
    assert messages[0].headers["trigger_kind"] == "immediate"
    assert not FakePeriodicLease.instances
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
def redis_lease(real_redis):
    import os

    from app.tasks.periodic_wakeup import PeriodicWakeupLease

    lease = PeriodicWakeupLease(os.environ["TEST_REDIS_URL"])
    try:
        yield lease
    finally:
        lease.redis.close()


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
