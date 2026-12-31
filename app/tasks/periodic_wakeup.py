"""Bounded publication for recurring business wakeups."""

from __future__ import annotations

import copy
import logging
from threading import Event, Thread
from time import monotonic

from celery.beat import PersistentScheduler
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from app.core.config import get_settings
from app.core.identifiers import uuid7
from app.diagnostics import log_exception

logger = logging.getLogger(__name__)

PERIODIC_TRIGGER_KIND = "periodic"
IMMEDIATE_TRIGGER_KIND = "immediate"
TRIGGER_KIND_HEADER = "trigger_kind"
BUSINESS_HEADER = "business"
LEASE_TOKEN_HEADER = "periodic_lease_token"
LEASE_KEY_PREFIX = "celery:periodic-wakeup:"
COMPLETED_KEY_PREFIX = "celery:periodic-wakeup-completed:"
CLAIM_KEY_PREFIX = "celery:periodic-wakeup-claim:"
STOPPED_KEY_PREFIX = "celery:periodic-wakeup-stopped:"
FENCE_KEY_PREFIX = "celery:periodic-wakeup-fence:"
RECHECK_SECONDS = 60
LEASE_SECONDS = 300
MAX_HEARTBEAT_SECONDS = 900

_ACQUIRE = """
local stopped = redis.call('get', KEYS[2])
if stopped and stopped ~= ARGV[3] then return 0 end
if not redis.call('set', KEYS[1], ARGV[1], 'EX', ARGV[2], 'NX') then return 0 end
if stopped then redis.call('del', KEYS[2]) end
return 1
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

_RELEASE_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[2], ARGV[1], 'EX', ARGV[2])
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
            redis_url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
            retry=Retry(NoBackoff(), 0),
        )
        self.ttl = ttl

    def resume(self, business: str) -> None:
        self.redis.delete(stopped_key(business), fence_key(business))

    def stopped_token(self, business: str) -> str | None:
        return self.redis.get(stopped_key(business))

    def acquire(self, business: str, token: str, *, resume_token: str | None = None) -> bool:
        return bool(
            self.redis.eval(
                _ACQUIRE,
                2,
                lease_key(business),
                stopped_key(business),
                token,
                self.ttl,
                resume_token or "",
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

    def heartbeat(self, business: str, token: str) -> PeriodicWakeupHeartbeat:
        return PeriodicWakeupHeartbeat(self, business, token)

    def release(self, business: str, token: str, *, terminal: bool = False) -> bool:
        return bool(
            self.redis.eval(
                _RELEASE_IF_OWNER,
                4,
                lease_key(business),
                completed_key(business),
                stopped_key(business),
                fence_key(business),
                token,
                self.ttl,
                "1" if terminal else "0",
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
        self.next_check: dict[str, float] = {}
        super().__init__(*args, **kwargs)

    def apply_async(self, entry, producer=None, advance=True, **kwargs):
        business = periodic_business(entry)
        if business is None:
            return super().apply_async(entry, producer=producer, advance=advance, **kwargs)

        token = str(uuid7())
        try:
            stopped = self.periodic_lease.stopped_token(business)
            if stopped:
                from app.tasks.business_tasks import has_pending_work

                now = monotonic()
                if now < self.next_check.get(business, 0):
                    return None
                self.next_check[business] = now + RECHECK_SECONDS
                try:
                    if not has_pending_work(business):
                        return None
                except Exception as error:
                    log_exception(
                        logger,
                        "Periodic wakeup recheck failed",
                        error,
                        component="celery",
                        phase="recheck",
                        context={"task": entry.task, "target": business},
                    )
                    return None
            acquired = self.periodic_lease.acquire(business, token, resume_token=stopped)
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
