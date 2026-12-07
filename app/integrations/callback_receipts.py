"""Original receipt identities live on active receipt-role exchanges."""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identifiers import uuid7
from app.core.strict_json import json_object
from app.integrations import history
from app.models import CallbackReceipt
from app.models.integration_history import RECEIPT_SEQUENCE
from app.reliable.lifecycle import ensure_savepoint_transaction

LOCK_TIMEOUT = "5s"


@dataclass(frozen=True)
class ReceiptView:
    id: int
    exchange_id: UUID
    operation: str
    operation_id: str
    device_code: str | None
    raw_digest: str
    effective_digest: str | None
    compare_mode: str
    status_code: int
    body: dict | None
    prepared_body: bytes | None
    resp_timestamp: int
    created_at: datetime
    event_envelope: dict | None
    event_context: dict | None
    application_ref: dict | None
    diagnostic: list | None
    reply_attempt_id: str | None


async def save_receipt_response(
    session,
    *,
    receipt_id: int,
    status_code: int,
    prepared_body: bytes,
    resp_timestamp: int,
    attempt_id: str,
    received_at: datetime,
    raw_body: bytes | None = None,
    reference_record_id: UUID | None = None,
    owner_domain: str | None = None,
    make_current: bool = True,
) -> UUID:
    receipt = await session.get(CallbackReceipt, receipt_id, with_for_update=True)
    if receipt is None or not receipt.active:
        raise history.EvidenceIntegrityError("original receipt unavailable")
    if make_current:
        receipt.owner_domain = receipt.owner_domain or owner_domain
        receipt.reply_wire = prepared_body
        receipt.reply_sha256 = sha256(prepared_body).hexdigest()
        receipt.reply_attempt_id = attempt_id
        receipt.status_code = status_code
        receipt.resp_timestamp = resp_timestamp
    return receipt.id


async def insert_receipt(
    session: AsyncSession,
    *,
    lock_timeout: str = LOCK_TIMEOUT,
    raw_body: bytes | None = None,
    prepared_body: bytes | None = None,
    attempt_id: str | None = None,
    peer_system: str | None = None,
    protocol: str = "callback",
    interaction_kind: str = "CALLBACK",
    defer_response: bool = False,
    request_record_id: UUID | None = None,
    response_record_id: UUID | None = None,
    message_type: str | None = None,
    **values,
) -> int | None:
    postgresql = session.get_bind().dialect.name == "postgresql"
    if postgresql:
        await session.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout}'"))
        receipt_id = await session.scalar(RECEIPT_SEQUENCE.next_value())
    else:
        await ensure_savepoint_transaction(session)
        receipt_id = await session.scalar(
            text("INSERT INTO _integration_receipt_sequence DEFAULT VALUES RETURNING id")
        )
        await session.execute(
            text("DELETE FROM _integration_receipt_sequence WHERE id=:id"), {"id": receipt_id}
        )
    body = values.pop("body")
    attempt_id = attempt_id or str(uuid7())
    insert = pg_insert if postgresql else sqlite_insert
    wire = (
        None
        if defer_response
        else history.encode_reply(body)
        if prepared_body is None
        else prepared_body
    )
    return await session.scalar(
        insert(CallbackReceipt)
        .values(
            **values,
            id=uuid7(),
            protocol=protocol,
            receipt_id=receipt_id,
            active=True,
            reply_wire=wire,
            reply_sha256=sha256(wire).hexdigest() if wire is not None else None,
            reply_attempt_id=attempt_id if wire is not None else None,
        )
        .on_conflict_do_nothing(
            index_elements=["operation", "operation_id"], index_where=text("active")
        )
        .returning(CallbackReceipt.receipt_id)
    )


async def find_receipt(
    session: AsyncSession, operation: str, operation_id: str, *, for_update: bool = False
) -> ReceiptView | None:
    return await _find_receipt(session, operation, operation_id, for_update=for_update)


async def find_receipt_state(
    session: AsyncSession, operation: str, operation_id: str, *, for_update: bool = False
) -> ReceiptView | None:
    """Read a receipt while allowing the response to remain pending."""
    return await _find_receipt(
        session, operation, operation_id, for_update=for_update, allow_pending=True
    )


async def _find_receipt(
    session: AsyncSession,
    operation: str,
    operation_id: str,
    *,
    for_update: bool = False,
    allow_pending: bool = False,
) -> ReceiptView | None:
    statement = select(CallbackReceipt).where(
        CallbackReceipt.active.is_(True),
        CallbackReceipt.operation == operation,
        CallbackReceipt.operation_id == operation_id,
    )
    if for_update:
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
        statement = statement.with_for_update().execution_options(populate_existing=True)
    receipt = await session.scalar(statement)
    if receipt is None:
        return None
    wire = receipt.reply_wire
    if wire is None and allow_pending:
        if receipt.reply_sha256 is not None or receipt.reply_attempt_id is not None:
            raise history.EvidenceIntegrityError("pending receipt reply metadata mismatch")
    elif wire is None or sha256(wire).hexdigest() != receipt.reply_sha256:
        raise history.EvidenceIntegrityError("original receipt reply integrity mismatch")
    return _receipt_view(receipt, wire, receipt.reply_attempt_id, allow_pending=allow_pending)


def _receipt_view(root, wire, reply_attempt_id, *, allow_pending: bool = False):
    body = json_object(wire) if wire is not None else None
    if body is None and not allow_pending:
        raise history.EvidenceIntegrityError("original receipt reply unavailable")
    return ReceiptView(
        root.receipt_id,
        root.id,
        root.operation,
        root.operation_id,
        root.device_code,
        root.raw_digest,
        root.effective_digest,
        root.compare_mode,
        root.status_code,
        body,
        wire,
        root.resp_timestamp,
        root.created_at,
        root.event_envelope,
        root.event_context,
        root.application_ref,
        root.diagnostic,
        reply_attempt_id,
    )


def receipt_model():
    return CallbackReceipt


def active_receipt(table):
    return table.active.is_(True)
