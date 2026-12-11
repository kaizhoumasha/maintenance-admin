"""Runtime evidence ports backed by current execution tables."""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select

from app.core.identifiers import uuid7
from app.integrations import http_exchanges as _runtime
from app.models import (
    CallbackReceipt,
    EcsCommand,
    EcsSendEvidence,
    ReliableDeliveryAttempt,
    ReliableMessage,
    RuntimeRetentionHold,
    TransportTask,
)
from app.reliable import lifecycle as _lifecycle

close_attempt = _runtime.close_attempt
dispatch_attempt_summary = _runtime.dispatch_attempt_summary
dispatch_history_incomplete = _runtime.dispatch_history_incomplete
note_response = _runtime.note_response
open_attempt = _runtime.open_attempt
record_late_not_sent = _runtime.record_late_not_sent
reset_retry_budget = _runtime.reset_retry_budget
EvidenceIntegrityError = _lifecycle.EvidenceIntegrityError
EvidencePersistenceError = _lifecycle.EvidencePersistenceError


@dataclass(frozen=True)
class SourceRef:
    kind: str
    identity: str
    revision: int | None = None


async def register(session, *, message, protocol: str, exchange_id: UUID | None = None):
    return exchange_id or message.exchange_id or uuid7(), message.request_record_id or uuid7()


async def requests(session, *, record_ids: tuple[UUID, ...]) -> dict[UUID, bytes]:
    return {}


async def frozen_requests(session, *, rows):
    result = {}
    for row in rows:
        raw = row.frozen_request_wire
        digest = row.frozen_request_sha256
        if raw is None or digest != sha256(raw).hexdigest():
            raise EvidenceIntegrityError("frozen request integrity mismatch")
        result[row.request_record_id] = raw
    return result


async def link_message(session, *, exchange_id, message_id, at):
    return None


async def opened(session, *, claim, at: datetime) -> UUID:
    if not claim.lease_id or claim.message.exchange_id is None:
        raise EvidenceIntegrityError("send gate requires original identity")
    attempt = await session.get(ReliableDeliveryAttempt, (claim.message_id, claim.lease_id))
    if attempt is not None:
        return attempt.id
    identity = uuid7(at)
    await open_attempt(
        session, claim=claim, protocol=claim.dispatch_protocol, at=at, identity=identity
    )
    if claim.dispatch_protocol == "ecs-command":
        session.add(
            EcsSendEvidence(
                command_code=claim.message.operation_id,
                lease_id=claim.lease_id,
                attempt_revision=0,
                outcome="OPEN_ATTEMPT",
                occurred_at=at,
            )
        )
    return identity


async def finished(session, *, claim, outcome, at: datetime, late: bool):
    if outcome.result is None or (
        outcome.result.body is None and outcome.result.status_code is None
    ):
        return None
    attempt = await session.get(
        ReliableDeliveryAttempt, (claim.message_id, claim.lease_id), with_for_update=True
    )
    if attempt is None:
        return None
    identity = attempt.response_record_id or uuid7()
    await note_response(session, claim=claim, outcome=outcome, record_id=identity, at=at, late=late)
    return identity


async def read_bodies(session, *, record_ids):
    return {}


async def link_source(
    session, *, source, owner_domain, reference_kind, namespace, value, relation_role, at
):
    if not reference_kind.startswith("BUSINESS_"):
        return None
    if source.kind == "WMS_MESSAGE":
        subject = await session.get(ReliableMessage, int(source.identity), with_for_update=True)
        subject_kind = "WMS_MESSAGE"
    elif source.kind == "ECS_COMMAND":
        subject = await session.get(EcsCommand, source.identity, with_for_update=True)
        subject_kind = "ECS_COMMAND"
    elif source.kind == "TRANSPORT_TASK":
        subject = await session.scalar(
            select(TransportTask)
            .where(TransportTask.transport_task_id == source.identity)
            .with_for_update()
        )
        subject_kind = "TRANSPORT_TASK"
    else:
        raise ValueError("unsupported consumption source")
    if subject is None:
        return None
    await _save_retention_hold(
        session, subject_kind, str(source.identity), reference_kind, namespace, value
    )
    return (
        getattr(subject, "exchange_id", None)
        or getattr(subject, "submission_exchange_id", None)
        or getattr(subject, "id", None)
    )


async def link_receipt(
    session,
    *,
    receipt_id,
    reference_kind,
    namespace,
    value,
    relation_role,
    at,
    related_exchange_id=None,
):
    if not reference_kind.startswith("BUSINESS_"):
        return None
    receipt = await session.get(CallbackReceipt, receipt_id, with_for_update=True)
    if receipt is None:
        return None
    await _save_retention_hold(
        session, "RECEIPT", str(receipt_id), reference_kind, namespace, value
    )
    return receipt.id


async def record_consumption(session, *, owner_domain, action_id, source, consumed_at):
    await _save_retention_hold(
        session,
        source.kind,
        str(source.identity),
        "BUSINESS_ACTION",
        owner_domain,
        str(action_id),
    )
    return None


async def _save_retention_hold(session, subject, identity, kind, owner, value):
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    await session.execute(
        insert(RuntimeRetentionHold)
        .values(
            subject_kind=subject,
            subject_id=identity,
            owner_kind=kind,
            owner_domain=owner,
            owner_id=value,
        )
        .on_conflict_do_nothing()
    )
