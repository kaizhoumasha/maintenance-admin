"""Bounded publication for recurring business wakeups."""

from __future__ import annotations

import copy
from threading import Event, Thread
from time import monotonic

from celery.beat import PersistentScheduler
from redis import Redis
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.identifiers import uuid7

PERIODIC_TRIGGER_KIND = "periodic"
IMMEDIATE_TRIGGER_KIND = "immediate"
TRIGGER_KIND_HEADER = "trigger_kind"
BUSINESS_HEADER = "business"
LEASE_TOKEN_HEADER = "periodic_lease_token"
LEASE_KEY_PREFIX = "celery:periodic-wakeup:"
COMPLETED_KEY_PREFIX = "celery:periodic-wakeup-completed:"
CLAIM_KEY_PREFIX = "celery:periodic-wakeup-claim:"
LEASE_SECONDS = 300
MAX_HEARTBEAT_SECONDS = 900

# Replace the publication token with a unique execution token in one operation.
# A redelivery can recover a missing lease only while no completion is recorded.
_CLAIM = """
local owner = redis.call('get', KEYS[1])
if owner and owner ~= ARGV[1] then return 0 end
if not owner and redis.call('exists', KEYS[2]) == 1 then return 0 end
if redis.call('exists', KEYS[3]) == 1 then return 0 end
redis.call('set', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""

_RELEASE_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[2], ARGV[1], 'EX', ARGV[2])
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


def claim_key(business: str, token: str) -> str:
    return f"{CLAIM_KEY_PREFIX}{business}:{token}"


class PeriodicWakeupHeartbeat:
    def __init__(self, lease: PeriodicWakeupLease, business: str, token: str):
        self.lease = lease
        self.business = business
        self.token = token
        self.deadline = monotonic() + MAX_HEARTBEAT_SECONDS
        self.stop_event = Event()
        self.thread = Thread(target=self._run, name="periodic-wakeup-lease", daemon=True)
        self.thread.start()

    def _run(self):
        interval = max(1, self.lease.ttl // 3)
        while True:
            remaining = self.deadline - monotonic()
            if remaining <= 0 or self.stop_event.wait(min(interval, remaining)):
                return
            try:
                if not self.lease.renew(self.business, self.token):
                    return
            except RedisError:
                continue

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=1)


class PeriodicWakeupLease:
    def __init__(self, redis_url: str, *, ttl: int = LEASE_SECONDS):
        self.redis = Redis.from_url(
            redis_url, decode_responses=True, socket_connect_timeout=1, socket_timeout=1
        )
        self.ttl = ttl

    def acquire(self, business: str, token: str) -> bool:
        return bool(self.redis.set(lease_key(business), token, nx=True, ex=self.ttl))

    def claim(self, business: str, token: str) -> str | None:
        execution_token = str(uuid7())
        claimed = self.redis.eval(
            _CLAIM,
            3,
            lease_key(business),
            completed_key(business),
            claim_key(business, token),  # Respect claims from workers during rolling upgrades.
            token,
            execution_token,
            self.ttl,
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

    def heartbeat(self, business: str, token: str) -> PeriodicWakeupHeartbeat:
        return PeriodicWakeupHeartbeat(self, business, token)

    def release(self, business: str, token: str) -> bool:
        return bool(
            self.redis.eval(
                _RELEASE_IF_OWNER,
                2,
                lease_key(business),
                completed_key(business),
                token,
                self.ttl,
            )
        )


def get_periodic_wakeup_lease() -> PeriodicWakeupLease:
    return PeriodicWakeupLease(get_settings().REDIS_URL)


def periodic_business(entry) -> str | None:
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
