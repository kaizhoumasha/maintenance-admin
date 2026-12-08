from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from app.core.identifiers import uuid7
from app.models.integration_history import IntegrationExchange, IntegrationRecord


async def test_duplicate_fact_requires_equal_content(callback_store):
    from app.integrations.history import (
        EvidenceIntegrityError,
        RecordDraft,
        read_bodies,
        write_record,
    )

    exchange_id = uuid7()
    async with callback_store.begin() as session:
        session.add(
            IntegrationExchange(
                id=exchange_id,
                role="DIAGNOSTIC",
                protocol="ecs-event",
                direction="INBOUND",
                interaction_kind="EVENT",
                identity_kind="DIAGNOSTIC",
                identity_value="test",
                created_at=datetime(2026, 11, 7, tzinfo=UTC),
            )
        )
        await session.flush()
        draft = RecordDraft(
            exchange_id=exchange_id,
            record_kind="CALLBACK_RECEIVED",
            event_key="original",
            direction="INBOUND",
            raw_body=b"\x00original\xff",
        )
        first = await write_record(session, draft=draft)
        assert await write_record(session, draft=draft) == first
        with pytest.raises(EvidenceIntegrityError):
            await write_record(session, draft=replace(draft, raw_body=b"different"))
        bodies = await read_bodies(session, record_ids=(first,))
        assert bodies[first].raw_body == b"\x00original\xff"
        assert bodies[first].stored_bytes == 10
        assert (
            await session.scalar(
                select(func.count())
                .select_from(IntegrationRecord)
                .where(IntegrationRecord.exchange_id == exchange_id)
            )
            == 1
        )


async def test_unknown_body_and_confirmed_empty_body_stay_distinct(callback_store):
    from app.integrations.history import RecordDraft, read_bodies, write_record

    async with callback_store.begin() as session:
        exchange = IntegrationExchange(
            role="DIAGNOSTIC",
            protocol="ecs-event",
            direction="INBOUND",
            interaction_kind="EVENT",
            identity_kind="DIAGNOSTIC",
            identity_value="body",
            created_at=datetime(2026, 11, 7, tzinfo=UTC),
        )
        session.add(exchange)
        await session.flush()
        draft = RecordDraft(
            exchange_id=exchange.id,
            record_kind="CALLBACK_RECEIVED",
            event_key="unknown",
            direction="INBOUND",
        )
        missing = await write_record(session, draft=draft)
        empty = await write_record(session, draft=replace(draft, event_key="empty", raw_body=b""))
        bodies = await read_bodies(session, record_ids=(missing, empty))
        assert bodies[missing].raw_body is None
        assert bodies[missing].body_state == "UNAVAILABLE"
        assert bodies[empty].raw_body == b""
        assert bodies[empty].body_state == "FULL"


async def test_body_reference_cannot_form_chain(callback_store):
    from app.integrations.history import EvidenceIntegrityError, RecordDraft, write_record

    async with callback_store.begin() as session:
        exchange = IntegrationExchange(
            role="DIAGNOSTIC",
            protocol="ecs-event",
            direction="INBOUND",
            interaction_kind="EVENT",
            identity_kind="DIAGNOSTIC",
            identity_value="references",
            created_at=datetime(2026, 11, 7, tzinfo=UTC),
        )
        session.add(exchange)
        await session.flush()
        draft = RecordDraft(
            exchange_id=exchange.id,
            record_kind="CALLBACK_RECEIVED",
            event_key="canonical",
            direction="INBOUND",
            raw_body=b"canonical",
        )
        original = await write_record(session, draft=draft)
        reference = await write_record(
            session,
            draft=replace(
                draft,
                event_key="reference",
                raw_body=None,
                body_record_id=original,
            ),
        )
        with pytest.raises(EvidenceIntegrityError):
            await write_record(
                session,
                draft=replace(
                    draft,
                    event_key="chain",
                    raw_body=None,
                    body_record_id=reference,
                ),
            )


async def test_metadata_projection_does_not_persist_unknown_fields(callback_store):
    from app.integrations.history import RecordDraft, write_record

    async with callback_store.begin() as session:
        exchange = IntegrationExchange(
            role="DIAGNOSTIC",
            protocol="ecs-event",
            direction="INBOUND",
            interaction_kind="EVENT",
            identity_kind="DIAGNOSTIC",
            identity_value="projection",
            created_at=datetime(2026, 11, 7, tzinfo=UTC),
        )
        session.add(exchange)
        await session.flush()
        record_id = await write_record(
            session,
            draft=RecordDraft(
                exchange_id=exchange.id,
                record_kind="CALLBACK_RECEIVED",
                event_key="projection",
                direction="INBOUND",
                details={"authorization": "must not persist"},
            ),
        )
        record = await session.get(IntegrationRecord, record_id)
        assert record.details == {"projection_state": "UNAVAILABLE"}


async def test_legacy_preview_does_not_invent_receipt_association(callback_store):
    from app.integrations.wms_callback.receiver import CallbackResponse
    from app.integrations.wms_callback.snapshots import record_snapshot

    await record_snapshot(
        callback_store,
        preview=b'{"x',
        truncated=True,
        response=CallbackResponse(400, None, "invalid"),
        request_id="reused-trace",
        received_at=datetime(2026, 11, 7, tzinfo=UTC),
        source=None,
    )
    async with callback_store() as session:
        diagnostic = await session.scalar(
            select(IntegrationRecord).where(
                IntegrationRecord.record_kind == "CALLBACK_RECEIVED",
                IntegrationRecord.details["request_id"].as_string() == "reused-trace",
            )
        )
        assert diagnostic is not None
        assert diagnostic.raw_body == b'{"x'
        assert diagnostic.body_state == "PREVIEW"
        root = await session.get(IntegrationExchange, diagnostic.exchange_id)
        assert root.role == "DIAGNOSTIC"
        assert root.receipt_id is None
        assert diagnostic.details["source"] is None


async def test_diagnostic_body_cannot_become_authoritative_reply(callback_store):
    from app.integrations.history import EvidenceIntegrityError, RecordDraft, write_record

    async with callback_store.begin() as session:
        root = IntegrationExchange(
            role="DIAGNOSTIC",
            protocol="ecs-event",
            direction="INBOUND",
            interaction_kind="EVENT",
            identity_kind="DIAGNOSTIC",
            identity_value="authority",
            created_at=datetime(2026, 11, 7, tzinfo=UTC),
        )
        session.add(root)
        await session.flush()
        diagnostic = await write_record(
            session,
            draft=RecordDraft(
                exchange_id=root.id,
                record_kind="RESPONSE_PREPARED",
                evidence_class="DIAGNOSTIC",
                event_key="diagnostic",
                direction="OUTBOUND",
                raw_body=b'{"code":200}',
            ),
        )
        with pytest.raises(EvidenceIntegrityError):
            await write_record(
                session,
                draft=RecordDraft(
                    exchange_id=root.id,
                    record_kind="RESPONSE_PREPARED",
                    event_key="core",
                    direction="OUTBOUND",
                    body_record_id=diagnostic,
                ),
            )
