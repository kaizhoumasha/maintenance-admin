from celery import Celery, bootsteps
from celery.schedules import crontab
from kombu import Queue

from app.businesses import catalog
from app.core import get_settings
from app.integrations.discovery import load_runtime_contracts
from app.tasks._db import check_worker_database
from app.tasks.diagnostics import install_celery_diagnostics
from app.tasks.periodic_wakeup import (
    IMMEDIATE_TRIGGER_KIND,
    LEASE_SECONDS,
    PERIODIC_TASK_EXPIRES_SECONDS,
    PERIODIC_TRIGGER_KIND,
    RECHECK_SECONDS,
    RECHECK_TASK,
    TRIGGER_KIND_HEADER,
    PeriodicWakeupScheduler,
)
from app.xray_dispatch_trace import SOURCE

install_celery_diagnostics()
settings = get_settings()
load_runtime_contracts(settings)

celery_app = Celery(
    settings.APP_NAME,
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=[
        "app.tasks.user_tasks",
        "app.tasks.audit_tasks",
        "app.tasks.reliable_tasks",
        "app.tasks.callback_tasks",
        "app.tasks.transport_tasks",
        "app.tasks.business_tasks",
    ],
)


class CheckRuntimeAuthority(bootsteps.StartStopStep):
    def create(self, worker):
        check_worker_database(get_settings().DATABASE_URL)


celery_app.steps["worker"].add(CheckRuntimeAuthority)

IMMEDIATE_QUEUE = "business.immediate"
PERIODIC_QUEUE = "business.periodic"
RECOVERY_QUEUE = "business.recovery"


def route_business(name, args, kwargs, options, **extra) -> str | None:
    if name == RECHECK_TASK:
        return RECOVERY_QUEUE
    if name == "business.advance_pending":
        kind = (options.get("headers") or {}).get(TRIGGER_KIND_HEADER)
        if kind == IMMEDIATE_TRIGGER_KIND:
            return IMMEDIATE_QUEUE
        if kind == PERIODIC_TRIGGER_KIND:
            return PERIODIC_QUEUE
    return None


celery_app.conf.update(
    task_queues=tuple(
        Queue(name, routing_key=name)
        for name in ("celery", IMMEDIATE_QUEUE, PERIODIC_QUEUE, RECOVERY_QUEUE)
    ),
    task_routes=(route_business,),
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone=settings.APP_TIMEZONE,
    enable_utc=True,
    task_track_started=True,
    beat_scheduler=PeriodicWakeupScheduler,
    # crontab 按 APP_TIMEZONE 解释；协议和数据库仍用 UTC
    beat_schedule={
        **{
            f"advance-business-{business}": {
                "task": "business.advance_pending",
                "args": (business,),
                "schedule": 5.0,
                "options": {
                    "ignore_result": True,
                    "expires": PERIODIC_TASK_EXPIRES_SECONDS,
                    **({"headers": {SOURCE: "beat"}} if business == "xray" else {}),
                },
            }
            for business in catalog.progressions()
        },
        "recheck-stopped-businesses": {
            "task": RECHECK_TASK,
            "schedule": RECHECK_SECONDS,
            "options": {"ignore_result": True, "expires": LEASE_SECONDS},
        },
        "cleanup-callback-snapshots": {
            "task": "callback.cleanup_snapshots",
            "schedule": crontab(hour=3, minute=30),
        },
        "scan-stuck-transport-tasks": {
            "task": "transport.scan_stuck",
            "schedule": crontab(minute="*/10"),
        },
        "cleanup-callback-receipts": {
            "task": "callback.cleanup_receipts",
            "schedule": crontab(hour=3, minute=45),
        },
        "archive-audit": {"task": "audit.archive_old", "schedule": crontab(hour=3, minute=0)},
        "cleanup-reliable": {
            "task": "reliable.cleanup_terminal",
            "schedule": crontab(hour=3, minute=15),
        },
    },
)
