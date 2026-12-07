from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core import get_settings
from app.integrations.runtime_authority import require_reconciled
from app.models import ReliableMessage, RuntimeRetentionHold
from app.reliable.config import positive
from app.reliable.store import CLEANUP_BATCH_SIZE, TERMINAL
from app.reliable.store import cleanup_terminal as delete_terminal
from app.tasks._db import run_with_factory
from app.tasks.celery_app import celery_app


async def run_cleanup(factory, days, *, now=None, batch=CLEANUP_BATCH_SIZE) -> int:
    positive(days, "retention_days")
    await require_reconciled(factory)
    now = now or datetime.now(UTC)
    from app.businesses._components.bin_roller.retention import cleanup_closed

    while True:
        async with factory() as session, session.begin():
            if session.get_bind().dialect.name == "postgresql":
                await session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            removed = await cleanup_closed(session, cutoff=now - timedelta(days=days), limit=batch)
        if removed < batch:
            break

    total, cursor = 0, 0
    while True:
        async with factory() as session, session.begin():
            if session.get_bind().dialect.name == "postgresql":
                await session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            ids = tuple(
                await session.scalars(
                    select(ReliableMessage.id)
                    .where(
                        ReliableMessage.id > cursor,
                        ReliableMessage.status.in_(TERMINAL),
                        ReliableMessage.updated_at < now - timedelta(days=days),
                    )
                    .order_by(ReliableMessage.id)
                    .limit(batch)
                )
            )
            if not ids:
                return total
            from app.tasks.callback_tasks import _protected_roots

            protected, holds = await _protected_roots(session, (), runtime=True, message_ids=ids)
            candidates = (
                await session.scalars(
                    select(ReliableMessage.id)
                    .where(ReliableMessage.id.in_(set(ids) - protected))
                    .order_by(ReliableMessage.id)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            current = {identity: set() for identity in candidates}
            rows = await session.execute(
                select(
                    RuntimeRetentionHold.subject_id,
                    RuntimeRetentionHold.owner_kind,
                    RuntimeRetentionHold.owner_domain,
                    RuntimeRetentionHold.owner_id,
                ).where(
                    RuntimeRetentionHold.subject_kind == "WMS_MESSAGE",
                    RuntimeRetentionHold.subject_id.in_([str(value) for value in candidates]),
                )
            )
            for identity, kind, owner, value in rows:
                current[int(identity)].add((kind, owner, value))
            ids_to_delete = tuple(
                identity for identity in candidates if current[identity] == holds[identity]
            )
            total += await delete_terminal(
                session,
                now=now,
                retention_days=days,
                protected_ids=protected,
                candidate_ids=ids_to_delete,
            )
            cursor = ids[-1]


@celery_app.task(name="reliable.cleanup_terminal")
def cleanup_terminal() -> int:
    settings = get_settings()
    return run_with_factory(
        settings.DATABASE_URL, lambda f: run_cleanup(f, settings.RELIABLE_RETENTION_DAYS)
    )
