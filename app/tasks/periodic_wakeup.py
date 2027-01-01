"""Bounded publication for recurring and immediate business wakeups."""

from __future__ import annotations

import copy
from collections.abc import Callable
from functools import partial
from threading import Event, Thread
from time import monotonic

from celery.beat import PersistentScheduler
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from app.core.config import get_settings
from app.core.identifiers import uuid7

PERIODIC_TRIGGER_KIND = "periodic"
IMMEDIATE_TRIGGER_KIND = "immediate"
TRIGGER_KIND_HEADER = "trigger_kind"
BUSINESS_HEADER = "business"
LEASE_TOKEN_HEADER = "periodic_lease_token"
IMMEDIATE_TOKEN_HEADER = "immediate_wakeup_token"
# Legacy celery publications may still hold live leases behind a long backlog.
# Keep stop/fence state shared, but let dedicated queues publish immediately.
IMMEDIATE_KEY_PREFIX = "celery:immediate-wakeup:dedicated:"
LEASE_KEY_PREFIX = "celery:periodic-wakeup:dedicated:"
COMPLETED_KEY_PREFIX = "celery:periodic-wakeup-completed:"
CLAIM_KEY_PREFIX = "celery:periodic-wakeup-claim:"
STOPPED_KEY_PREFIX = "celery:periodic-wakeup-stopped:"
FENCE_KEY_PREFIX = "celery:periodic-wakeup-fence:"
BUSY_KEY_PREFIX = "celery:periodic-wakeup-busy:"
MAX_BUSY_YIELDS = 3
RECHECK_TASK = "business.recheck_stopped"
RECHECK_SECONDS = 60
# A queued Beat tick must not block recovery for several minutes after a worker
# disappears. Running scans renew this lease from the worker heartbeat.
LEASE_SECONDS = 30
PERIODIC_TASK_EXPIRES_SECONDS = 10
MAX_HEARTBEAT_SECONDS = 900

# A queued scan sees all earlier commits. Once claimed, the first new commit
# reserves the next publication. Later commits join that same scan.
_RESERVE_IMMEDIATE = """
redis.call('del', KEYS[2], KEYS[3])
local queued = redis.call('hget', KEYS[1], 'queued')
if queued then return {queued, 0} end
if redis.call('hexists', KEYS[1], 'owner') == 1 then
    redis.call('hsetnx', KEYS[1], 'next', ARGV[1])
    return {redis.call('hget', KEYS[1], 'next'), 0}
end
redis.call('hdel', KEYS[1], 'done')
redis.call('hset', KEYS[1], 'queued', ARGV[1])
redis.call('expire', KEYS[1], ARGV[2])
return {ARGV[1], 1}
"""

_CLAIM_IMMEDIATE = """
-- Allow a delayed delivery after expiry only if no newer scan owns the slot.
if redis.call('exists', KEYS[1]) == 1 and
   redis.call('hget', KEYS[1], 'queued') ~= ARGV[1] then return 0 end
redis.call('hset', KEYS[1], 'owner', ARGV[2])
redis.call('hdel', KEYS[1], 'queued')
redis.call('expire', KEYS[1], ARGV[3])
return 1
"""

_RENEW_IMMEDIATE = """
if redis.call('hget', KEYS[1], 'owner') ~= ARGV[1] then return 0 end
return redis.call('expire', KEYS[1], ARGV[2])
"""

_FINISH_IMMEDIATE = """
if redis.call('hget', KEYS[1], 'owner') ~= ARGV[1] then return nil end
local followup = redis.call('hget', KEYS[1], 'next')
redis.call('del', KEYS[1])
if followup then
    redis.call('hset', KEYS[1], 'queued', followup)
else
    -- Reject duplicate deliveries without blocking a new publication.
    redis.call('hset', KEYS[1], 'done', 1)
end
redis.call('expire', KEYS[1], ARGV[2])
return followup
"""

_CANCEL_IMMEDIATE = """
if redis.call('hget', KEYS[1], 'queued') == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

_ACQUIRE = """
if redis.call('exists', KEYS[2]) == 1 then return 0 end
return redis.call('set', KEYS[1], ARGV[1], 'EX', ARGV[2], 'NX')
"""

_RESUME_IF_STOPPED = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# Replace the publication token with a unique execution token in one operation.
# A redelivery can recover a missing lease only while no completion is recorded.
_CLAIM = """
if redis.call('exists', KEYS[4]) == 1 then return 0 end
local owner = redis.call('get', KEYS[1])
if owner and owner ~= ARGV[1] then return 0 end
if not owner and redis.call('exists', KEYS[2]) == 1 then return 0 end
if redis.call('exists', KEYS[3]) == 1 then return 0 end
redis.call('set', KEYS[1], ARGV[2], 'EX', ARGV[3])
-- Only this execution may stop publication. A new immediate wake revokes that right.
redis.call('set', KEYS[5], ARGV[2], 'EX', ARGV[4])
return 1
"""

_YIELD_IF_BUSY = """
-- A stale execution must exit without spending the new owner's budget.
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 1 end
if tonumber(redis.call('get', KEYS[2]) or '0') >= tonumber(ARGV[2]) then return 0 end
redis.call('incr', KEYS[2])
redis.call('expire', KEYS[2], ARGV[3])
return 1
"""

_RELEASE_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[2], ARGV[1], 'EX', ARGV[2])
    if ARGV[4] == '1' then redis.call('del', KEYS[5]) end
    if redis.call('get', KEYS[4]) == ARGV[1] then
        if ARGV[3] == '1' then redis.call('set', KEYS[3], ARGV[1]) end
        redis.call('del', KEYS[4])
    end
    return redis.call('del', KEYS[1])
end
return 0
"""

_RENEW_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""


def lease_key(business: str) -> str:
    return f"{LEASE_KEY_PREFIX}{business}"


def completed_key(business: str) -> str:
    return f"{COMPLETED_KEY_PREFIX}{business}"


def stopped_key(business: str) -> str:
    return f"{STOPPED_KEY_PREFIX}{business}"


def fence_key(business: str) -> str:
    return f"{FENCE_KEY_PREFIX}{business}"


def claim_key(business: str, token: str) -> str:
    return f"{CLAIM_KEY_PREFIX}{business}:{token}"


class WakeupHeartbeat:
    def __init__(self, ttl: int, renew: Callable[[], bool]):
        self.interval = max(1, ttl // 3)
        self.renew = renew
        self.deadline = monotonic() + MAX_HEARTBEAT_SECONDS
        self.stop_event = Event()
        self.thread = Thread(target=self._run, name="wakeup-lease", daemon=True)
        self.thread.start()

    def _run(self):
        while True:
            remaining = self.deadline - monotonic()
            if remaining <= 0 or self.stop_event.wait(min(self.interval, remaining)):
                return
            try:
                if not self.renew():
                    return
            except RedisError:
                continue

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=1)


class PeriodicWakeupLease:
    def __init__(self, redis_url: str, *, ttl: int = LEASE_SECONDS):
        self.redis = Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
            retry=Retry(NoBackoff(), 0),
        )
        self.ttl = ttl

    def resume(self, business: str) -> None:
        self.redis.delete(stopped_key(business), fence_key(business))

    def reserve_immediate(self, business: str, token: str) -> tuple[str, bool]:
        selected, publish = self.redis.eval(
            _RESERVE_IMMEDIATE,
            3,
            IMMEDIATE_KEY_PREFIX + business,
            stopped_key(business),
            fence_key(business),
            token,
            self.ttl,
        )
        return selected, bool(publish)

    def claim_immediate(self, business: str, token: str) -> str | None:
        owner = str(uuid7())
        claimed = self.redis.eval(
            _CLAIM_IMMEDIATE, 1, IMMEDIATE_KEY_PREFIX + business, token, owner, self.ttl
        )
        return owner if claimed else None

    def immediate_heartbeat(self, business: str, owner: str) -> WakeupHeartbeat:
        def renew():
            return bool(
                self.redis.eval(
                    _RENEW_IMMEDIATE, 1, IMMEDIATE_KEY_PREFIX + business, owner, self.ttl
                )
            )

        return WakeupHeartbeat(self.ttl, renew)

    def finish_immediate(self, business: str, owner: str) -> str | None:
        return self.redis.eval(
            _FINISH_IMMEDIATE, 1, IMMEDIATE_KEY_PREFIX + business, owner, self.ttl
        )

    def cancel_immediate(self, business: str, token: str) -> None:
        self.redis.eval(_CANCEL_IMMEDIATE, 1, IMMEDIATE_KEY_PREFIX + business, token)

    def stopped_token(self, business: str) -> str | None:
        return self.redis.get(stopped_key(business))

    def resume_if_stopped(self, business: str, stopped: str) -> bool:
        return bool(self.redis.eval(_RESUME_IF_STOPPED, 1, stopped_key(business), stopped))

    def acquire(self, business: str, token: str) -> bool:
        return bool(
            self.redis.eval(
                _ACQUIRE,
                2,
                lease_key(business),
                stopped_key(business),
                token,
                self.ttl,
            )
        )

    def claim(self, business: str, token: str) -> str | None:
        execution_token = str(uuid7())
        claimed = self.redis.eval(
            _CLAIM,
            5,
            lease_key(business),
            completed_key(business),
            claim_key(business, token),  # Respect claims from workers during rolling upgrades.
            stopped_key(business),
            fence_key(business),
            token,
            execution_token,
            self.ttl,
            self.ttl + MAX_HEARTBEAT_SECONDS,
        )
        return execution_token if claimed else None

    def renew(self, business: str, token: str) -> bool:
        return bool(
            self.redis.eval(
                _RENEW_IF_OWNER,
                1,
                lease_key(business),
                token,
                self.ttl,
            )
        )

    def heartbeat(self, business: str, token: str) -> WakeupHeartbeat:
        return WakeupHeartbeat(self.ttl, partial(self.renew, business, token))

    def should_yield(self, business: str, token: str) -> bool:
        return bool(
            self.redis.eval(
                _YIELD_IF_BUSY,
                2,
                lease_key(business),
                BUSY_KEY_PREFIX + business,
                token,
                MAX_BUSY_YIELDS,
                self.ttl,
            )
        )

    def release(
        self, business: str, token: str, *, terminal: bool = False, scanned: bool = False
    ) -> bool:
        return bool(
            self.redis.eval(
                _RELEASE_IF_OWNER,
                5,
                lease_key(business),
                completed_key(business),
                stopped_key(business),
                fence_key(business),
                BUSY_KEY_PREFIX + business,
                token,
                self.ttl,
                "1" if terminal else "0",
                "1" if scanned else "0",
            )
        )


def get_periodic_wakeup_lease() -> PeriodicWakeupLease:
    return PeriodicWakeupLease(get_settings().REDIS_URL)


def periodic_business(entry) -> str | None:
    if entry.task == RECHECK_TASK:
        return RECHECK_TASK
    if entry.task != "business.advance_pending" or len(entry.args) != 1:
        return None
    business = entry.args[0]
    return business if isinstance(business, str) else None


class PeriodicWakeupScheduler(PersistentScheduler):
    """Skip a recurring business publish while its prior trigger is valid."""

    def __init__(self, *args, **kwargs):
        self.periodic_lease = PeriodicWakeupLease(get_settings().REDIS_URL)
        super().__init__(*args, **kwargs)

    def apply_async(self, entry, producer=None, advance=True, **kwargs):
        business = periodic_business(entry)
        if business is None:
            return super().apply_async(entry, producer=producer, advance=advance, **kwargs)

        token = str(uuid7())
        try:
            acquired = self.periodic_lease.acquire(business, token)
        except RedisError:
            return None
        if not acquired:
            return None

        scheduled = copy.copy(entry)
        options = dict(scheduled.options)
        headers = dict(options.get("headers") or {})
        headers.update(
            {
                TRIGGER_KIND_HEADER: PERIODIC_TRIGGER_KIND,
                BUSINESS_HEADER: business,
                LEASE_TOKEN_HEADER: token,
            }
        )
        options["headers"] = headers
        scheduled.options = options
        try:
            return super().apply_async(scheduled, producer=producer, advance=advance, **kwargs)
        except Exception:
            try:
                self.periodic_lease.release(business, token)
            except RedisError:
                pass
            raise
