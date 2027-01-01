"""Assemble task resources and delegate to the catalog-owned business pending entry."""

import logging
from collections.abc import Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from functools import partial

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from sqlalchemy import text

from app.business_wakeups import finish_immediate
from app.businesses import catalog
from app.businesses.runtime import build_runtime
from app.core import get_settings
from app.diagnostics import log_exception
from app.integrations.ecs_command import EcsCommands
from app.integrations.ecs_command.lifecycle import EcsLifecycle
from app.integrations.ecs_command.protocol import PROTOCOL, EcsCommandAdapter
from app.integrations.ecs_command.runtime import TARGET, ecs_runtime_config
from app.integrations.wms_request import ADAPTERS as WMS_ADAPTERS
from app.integrations.wms_transport import ADAPTERS as TRANSPORT_ADAPTERS
from app.reliable import Outbox
from app.services.device_routes import DeviceRoutes, authorize_new_command
from app.tasks._db import run_with_factory
from app.tasks.celery_app import celery_app
from app.tasks.periodic_wakeup import (
    BUSINESS_HEADER,
    IMMEDIATE_TOKEN_HEADER,
    IMMEDIATE_TRIGGER_KIND,
    LEASE_TOKEN_HEADER,
    PERIODIC_TRIGGER_KIND,
    RECHECK_TASK,
    TRIGGER_KIND_HEADER,
    get_periodic_wakeup_lease,
)
from app.xray_dispatch_trace import DispatchTrace, track_worker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PendingAdvanceResult:
    progressed: int
    terminal: bool


@dataclass
class _BusyHints:
    """Short-lived scheduling hints for component IDs without a host deadline."""

    redis: Redis
    business: str
    deferred: bool = False
    available: bool = True

    def _key(self, kind, identity):
        return f"celery:pending-busy:{self.business}:{kind}:{identity}"

    async def due(self, kind, ids):
        if not self.available:
            return ids
        try:
            busy = await self.redis.mget([self._key(kind, identity) for identity in ids])
        except RedisError:
            self.available = False
            return ids
        self.deferred |= any(busy)
        return tuple(identity for identity, held in zip(ids, busy, strict=True) if not held)

    async def defer(self, kind, identity, delay_ms):
        self.deferred = True
        if self.available:
            try:
                await self.redis.set(self._key(kind, identity), "1", px=delay_ms)
            except RedisError:
                # Original database work remains pending for the next scan.
                self.available = False


def _runtime(factory, business: str | None):
    from app.integrations import history as history_records

    bindings, annexes = catalog.validated_command_contracts()
    commands = EcsCommands(
        None,
        TARGET,
        DeviceRoutes(bindings, annexes=annexes),
        annexes,
        authorize_new=authorize_new_command,
    )
    config = ecs_runtime_config(get_settings(), commands)
    outbox = Outbox(
        config.targets,
        {**WMS_ADAPTERS, **TRANSPORT_ADAPTERS, PROTOCOL: EcsCommandAdapter()},
        lifecycles={PROTOCOL: EcsLifecycle(commands)},
        records=history_records,
    )
    commands.outbox = outbox
    return build_runtime(
        outbox=outbox,
        ecs_commands=commands,
        session_factory=factory,
        business_code=business,
    )


@asynccontextmanager
async def _scan_guard(
    factory, business: str, yield_if_busy: Callable[[], bool] | None, *, scoped=False
):
    # Hold only a session lock, never a business transaction, across the scan.
    # PostgreSQL queues contenders, so even exact notifications keep their identity.
    async with factory() as guard:
        if guard.get_bind().dialect.name != "postgresql":
            yield True
            return
        connection = await guard.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
        if scoped:
            # Discovery uses its own snapshot, even with a one-slot pool.
            connection.sync_connection.detach()
        try:
            keys = "hashtext('business.advance_pending'), hashtext(:code)"
            params = {"code": business}
            if yield_if_busy is not None:
                acquired = await guard.scalar(text(f"SELECT pg_try_advisory_lock({keys})"), params)
                if acquired:
                    yield True
                    return
                try:
                    skip = yield_if_busy()
                except RedisError:
                    # If the yield count is unknown, queue for a full scan.
                    skip = False
                if skip:
                    yield False
                    return
            await guard.execute(text(f"SELECT pg_advisory_lock({keys})"), params)
            yield True
        finally:
            # A session lock must never return to the pool, even on cancellation.
            await guard.invalidate()


async def advance_pending(
    factory,
    business: str,
    operation=None,
    operation_id=None,
    notified_at_ms=None,
    evaluate_terminal: bool = False,
    yield_if_busy: Callable[[], bool] | None = None,
) -> int | PendingAdvanceResult:
    runtime = _runtime(factory, business)
    yielded = False

    @asynccontextmanager
    async def guard():
        nonlocal yielded
        async with _scan_guard(factory, business, yield_if_busy, scoped=scoped) as acquired:
            yielded = not acquired
            yield acquired

    service = getattr(runtime, "services", {}).get(business)
    scoped = getattr(service, "scoped_pending", False) is True
    async with nullcontext(True) if scoped else guard() as acquired:
        if not acquired:
            logger.info("Periodic scan yielded to active scan", extra={"business": business})
            return 0
        kwargs = {"discovery_guard": guard} if scoped else {}
        if operation is not None:
            kwargs.update(
                operation=operation, operation_id=operation_id, notified_at_ms=notified_at_ms
            )
        hints = None
        if scoped and getattr(service, "component_busy_hints", False) is True:
            async with Redis.from_url(
                get_settings().REDIS_URL,
                socket_connect_timeout=1,
                socket_timeout=1,
                retry=Retry(NoBackoff(), 0),
            ) as redis:
                hints = _BusyHints(redis, business)
                result = await runtime.progressions[business](**kwargs, busy_hints=hints)
        else:
            result = await runtime.progressions[business](**kwargs)
        if yielded or not evaluate_terminal:
            return result
        checker = runtime.periodic_terminals.get(business)
        return PendingAdvanceResult(
            progressed=result,
            terminal=checker is not None and not (hints and hints.deferred) and await checker(),
        )


def has_pending_work(business: str) -> bool:
    """Read durable work after a missed notification, without advancing it."""

    async def check(factory):
        checker = _runtime(factory, business).periodic_terminals.get(business)
        return checker is None or not await checker()

    return run_with_factory(get_settings().DATABASE_URL, check, timeout=5)


@celery_app.task(name=RECHECK_TASK, ignore_result=True, bind=True)
def recheck_stopped(self) -> None:
    """Restore the normal scan on missed notifications or inconclusive checks."""
    headers = self.request.headers or {}
    token = headers.get(LEASE_TOKEN_HEADER)
    if headers.get(BUSINESS_HEADER) != RECHECK_TASK or not isinstance(token, str):
        return
    lease = get_periodic_wakeup_lease()
    owner = lease.claim(RECHECK_TASK, token)
    if not owner:
        return
    try:
        for business in catalog.progressions():
            stopped = lease.stopped_token(business)
            if not stopped:
                continue
            try:
                if not has_pending_work(business):
                    continue
            except Exception as error:
                # A slow or failed read must not permanently suppress durable work.
                log_exception(
                    logger,
                    "Periodic wakeup recheck failed",
                    error,
                    component="celery",
                    phase="recheck",
                    context={"task": RECHECK_TASK, "target": business},
                )
            lease.resume_if_stopped(business, stopped)
    finally:
        lease.release(RECHECK_TASK, owner)


@celery_app.task(name="business.advance_pending", ignore_result=True, bind=True)
def advance_business_pending(
    self, business: str, operation=None, operation_id=None, notified_at_ms=None
) -> int:
    request = self.request
    headers = request.headers or {}
    periodic = headers.get(TRIGGER_KIND_HEADER) == PERIODIC_TRIGGER_KIND
    immediate_token = headers.get(IMMEDIATE_TOKEN_HEADER)
    lease = None
    heartbeat = None
    yield_if_busy = None
    if periodic:
        lease_token = headers.get(LEASE_TOKEN_HEADER)
        if headers.get(BUSINESS_HEADER) != business or not isinstance(lease_token, str):
            return 0
        lease = get_periodic_wakeup_lease()
        try:
            execution_token = lease.claim(business, lease_token)
        except RedisError:
            return 0
        if not execution_token:
            return 0
        heartbeat = lease.heartbeat(business, execution_token)
        if operation is None and operation_id is None:
            yield_if_busy = partial(lease.should_yield, business, execution_token)
    elif (
        headers.get(TRIGGER_KIND_HEADER) == IMMEDIATE_TRIGGER_KIND
        and operation is None
        and isinstance(immediate_token, str)
    ):
        try:
            lease = get_periodic_wakeup_lease()
            execution_token = lease.claim_immediate(business, immediate_token)
        except RedisError:
            # The notification is already delivered. Keep the original scan available.
            lease = None
            logger.warning("Immediate wakeup claim unavailable", extra={"business": business})
        else:
            if not execution_token:
                return 0
            heartbeat = lease.immediate_heartbeat(business, execution_token)
    terminal = False
    scanned = False
    trace = DispatchTrace.read(request.id, request.headers) if business == "xray" else None
    try:
        with track_worker(trace):
            outcome = run_with_factory(
                get_settings().DATABASE_URL,
                partial(
                    advance_pending,
                    business=business,
                    operation=operation,
                    operation_id=operation_id,
                    notified_at_ms=notified_at_ms,
                    evaluate_terminal=periodic,
                    yield_if_busy=yield_if_busy,
                ),
            )
        if isinstance(outcome, PendingAdvanceResult):
            scanned = yield_if_busy is not None
            terminal = outcome.terminal
            return outcome.progressed
        return outcome
    finally:
        if heartbeat is not None:
            heartbeat.close()
        if lease is not None and not periodic:
            finish_immediate(lease, business, execution_token)
        elif lease is not None:
            try:
                lease.release(business, execution_token, terminal=terminal, scanned=scanned)
            except RedisError:
                pass
