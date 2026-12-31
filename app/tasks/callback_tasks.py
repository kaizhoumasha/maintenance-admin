from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, tuple_

from app.core import get_settings
from app.integrations.runtime_authority import require_reconciled
from app.models import CallbackReceipt, RuntimeRetentionHold, TransportTask
from app.reliable.config import positive
from app.tasks._db import run_with_factory
from app.tasks.celery_app import celery_app


async def history_cleanup_ready(factory):
    await require_reconciled(factory)
    return True


async def _protected_roots(session, roots, *, message_ids=()):
    """Original business locks precede history locks for purge and summary deletion."""
    from app.businesses._components.bin_roller.retention import (
        _lock_lines,
        _message_references,
        event_reference_lines,
        protected_event_ids,
        protected_message_ids,
    )
    from app.businesses.coarse_sorting.models import (
        TERMINAL_JOB_STATES,
        CoarseSortingAction,
        CoarseSortingJob,
        RackPreparation,
    )
    from app.businesses.coarse_sorting.retention import wms_message_references as coarse_references
    from app.businesses.smt_auto.retention import wms_message_references as auto_references
    from app.businesses.smt_manual.retention import wms_message_references as manual_references
    from app.businesses.xray.retention import event_references as xray_events
    from app.businesses.xray.retention import message_references as xray_references

    receipts = {row.receipt_id: row.id for row in roots if row.receipt_id is not None}
    messages = {value: value for value in message_ids}
    subjects = {("RECEIPT", str(value)): root for value, root in receipts.items()} | {
        ("WMS_MESSAGE", str(value)): value for value in message_ids
    }
    reference_rows = (
        await session.execute(
            select(
                RuntimeRetentionHold.subject_kind,
                RuntimeRetentionHold.subject_id,
                RuntimeRetentionHold.owner_kind,
                RuntimeRetentionHold.owner_domain,
                RuntimeRetentionHold.owner_id,
            ).where(
                tuple_(RuntimeRetentionHold.subject_kind, RuntimeRetentionHold.subject_id).in_(
                    list(subjects)
                )
            )
        )
    ).all()
    references = [
        (subjects[(subject, identity)], kind, domain, value)
        for subject, identity, kind, domain, value in reference_rows
    ]
    observed = {root: set() for root in subjects.values()}
    for root, kind, domain, value in references:
        observed[root].add((kind, domain, value))
    protected = set()

    async def business_references(session, **scope):
        return (
            *await coarse_references(session, **scope),
            *await auto_references(session, **scope),
            *await manual_references(session, **scope),
            *await xray_references(session, **scope),
        )

    actions = [
        (root, value)
        for root, kind, namespace, value in references
        if kind == "BUSINESS_ACTION" and namespace == "coarse_sorting"
    ]
    lines = await event_reference_lines(session, candidate_ids=tuple(receipts))
    lines.update(line for line, _ in await xray_events(session, candidate_ids=tuple(receipts)))
    hints = (
        await _message_references(session, set(messages), business_references=business_references)
        if messages
        else []
    )
    lines.update(line for line, _ in hints)
    if actions:
        action = CoarseSortingAction.__table__
        job, prep = CoarseSortingJob.__table__, RackPreparation.__table__
        query = (
            select(
                action.c.id,
                action.c.job_id,
                action.c.preparation_id,
                job.c.state.label("job_state"),
                job.c.work_line_id,
                prep.c.work_line_id.label("prep_line"),
                job.c.pending,
                prep.c.state,
            )
            .select_from(
                action.outerjoin(job, action.c.job_id == job.c.id).outerjoin(
                    prep, action.c.preparation_id == prep.c.id
                )
            )
            .where(action.c.id.in_([value for _, value in actions]))
        )
        hints = (await session.execute(query)).mappings().all()
        lines.update(row["work_line_id"] or row["prep_line"] for row in hints)
    owner_queries = {}
    for kind, table in (
        ("BUSINESS_TASK", CoarseSortingJob.__table__),
        ("BUSINESS_PREPARATION", RackPreparation.__table__),
    ):
        values = [
            value
            for _, reference_kind, namespace, value in references
            if reference_kind == kind and namespace == "coarse_sorting"
        ]
        if values:
            columns = [table.c.id, table.c.work_line_id, table.c.state]
            if kind == "BUSINESS_TASK":
                columns.append(table.c.pending)
            owner_query = select(*columns).where(table.c.id.in_(values))
            owner_queries[kind] = owner_query
            lines.update(row.work_line_id for row in await session.execute(owner_query))
    await _lock_lines(session, lines)
    protected.update(
        receipts[value]
        for _, value in await xray_events(session, candidate_ids=tuple(receipts))
        if value in receipts
    )
    protected.update(
        receipts[value]
        for value in await protected_event_ids(session, candidate_ids=tuple(receipts))
        if value in receipts
    )
    protected.update(
        messages[value]
        for value in await protected_message_ids(
            session,
            candidate_ids=tuple(messages),
            business_references=business_references,
        )
    )
    known = set()
    if actions:
        current = {row["id"]: row for row in (await session.execute(query)).mappings()}
        for root, value in actions:
            row = current.get(value)
            if row is None:
                protected.add(root)
                continue
            known.add((root, "BUSINESS_ACTION", "coarse_sorting", value))
            for kind, column in (
                ("BUSINESS_TASK", "job_id"),
                ("BUSINESS_PREPARATION", "preparation_id"),
            ):
                if row[column]:
                    known.add((root, kind, "coarse_sorting", row[column]))
            if (
                row["job_id"] is not None
                and (row["pending"] or row["job_state"] not in TERMINAL_JOB_STATES)
            ) or (
                row["preparation_id"] is not None
                and row["state"] not in {"READY", "DEPART_ACCEPTED"}
            ):
                protected.add(root)
    for kind, owner_query in owner_queries.items():
        current = {row["id"]: row for row in (await session.execute(owner_query)).mappings()}
        for root, reference_kind, namespace, value in references:
            if reference_kind != kind or namespace != "coarse_sorting":
                continue
            row = current.get(value)
            if row is None:
                protected.add(root)
                continue
            known.add((root, kind, namespace, value))
            closed = row["state"] in (
                TERMINAL_JOB_STATES if kind == "BUSINESS_TASK" else {"READY", "DEPART_ACCEPTED"}
            )
            if not closed or (kind == "BUSINESS_TASK" and row["pending"]):
                protected.add(root)
    for reference in references:
        if reference[1].startswith("BUSINESS_") and tuple(reference) not in known:
            protected.add(reference[0])
    return protected, observed


async def run_history_cleanup(factory, days=90, *, now=None, batch=500) -> int:
    positive(days, "INTEGRATION_HISTORY_RETENTION_DAYS")
    return await _cleanup_http(factory, days, now, batch)


async def run_cleanup(factory, days, *, now=None, batch=500) -> int:
    positive(days, "CALLBACK_SNAPSHOT_RETENTION_DAYS")
    return await _cleanup_http(factory, days, now, batch)


async def _cleanup_http(factory, days, now, batch):
    positive(batch, "batch")
    await require_reconciled(factory)
    from app.businesses._components.rack_dispatch.service import pending_auto_message_ids
    from app.businesses.smt_manual.retention import manual_http_ids, roller_delivery_keys
    from app.integrations.http_exchanges import cleanup_exchanges
    from app.models import ReliableDeliveryAttempt as Attempt

    return (
        await cleanup_exchanges(
            factory,
            days,
            now=now,
            limit=batch,
            protected_message_ids=pending_auto_message_ids().union_all(
                select(manual_http_ids().c.message_id),
                select(Attempt.message_id).where(
                    tuple_(Attempt.protocol, Attempt.business_key).in_(roller_delivery_keys())
                ),
            ),
        )
        or 0
    )


async def run_receipt_cleanup(factory, days, *, now=None, batch=500):
    positive(days, "RELIABLE_RETENTION_DAYS")
    positive(batch, "batch")
    await require_reconciled(factory)
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    total = cursor = 0
    receipt = CallbackReceipt
    while True:
        async with factory.begin() as session:
            if session.get_bind().dialect.name == "postgresql":
                await session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            candidates = (
                await session.execute(
                    select(receipt.id, receipt.receipt_id)
                    .where(
                        receipt.active.is_(True),
                        receipt.receipt_id > cursor,
                        receipt.created_at < cutoff,
                    )
                    .order_by(receipt.receipt_id)
                    .limit(batch)
                )
            ).all()
            if not candidates:
                return total
            protected, holds = await _protected_roots(session, candidates)
            ids = tuple(row.receipt_id for row in candidates if row.id not in protected)
            locked = (
                await session.scalars(
                    select(receipt)
                    .where(receipt.active.is_(True), receipt.receipt_id.in_(ids))
                    .order_by(receipt.receipt_id)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for row in locked:
                current = set(
                    (
                        await session.execute(
                            select(
                                RuntimeRetentionHold.owner_kind,
                                RuntimeRetentionHold.owner_domain,
                                RuntimeRetentionHold.owner_id,
                            ).where(
                                RuntimeRetentionHold.subject_kind == "RECEIPT",
                                RuntimeRetentionHold.subject_id == str(row.receipt_id),
                            )
                        )
                    ).all()
                )
                if current != holds[row.id]:
                    continue
                if await session.scalar(
                    select(TransportTask.id)
                    .where(
                        or_(
                            TransportTask.pending_result_receipt_id == row.receipt_id,
                            TransportTask.applied_result_receipt_id == row.receipt_id,
                            TransportTask.applied_trigger_receipt_id == row.receipt_id,
                        )
                    )
                    .limit(1)
                ):
                    continue
                row.active = False
                row.reply_wire = row.reply_sha256 = None
                total += 1
            cursor = candidates[-1].receipt_id


def _run(cleanup, days_setting: str) -> int:
    settings = get_settings()
    return run_with_factory(
        settings.DATABASE_URL, lambda f: cleanup(f, getattr(settings, days_setting))
    )


@celery_app.task(name="callback.cleanup_snapshots")
def cleanup_snapshots() -> int:
    return _run(run_cleanup, "INTEGRATION_HISTORY_RETENTION_DAYS")


@celery_app.task(name="callback.cleanup_receipts")
def cleanup_receipts() -> int:
    settings = get_settings()

    async def cleanup(factory):
        await require_reconciled(factory)
        released = await run_receipt_cleanup(factory, settings.RELIABLE_RETENTION_DAYS)
        await run_history_cleanup(factory, settings.INTEGRATION_HISTORY_RETENTION_DAYS)
        return released

    return run_with_factory(settings.DATABASE_URL, cleanup)
