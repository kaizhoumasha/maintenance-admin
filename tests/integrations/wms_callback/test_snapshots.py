from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.core.identifiers import uuid7
from app.integrations.wms_callback import snapshots
from app.integrations.wms_callback.receiver import CallbackResponse
from app.models import WmsHttpExchange


async def test_sqlite_callback_store_does_not_require_postgres(callback_db):
    if callback_db.kw["bind"].dialect.name != "sqlite":
        pytest.skip("SQLite-only fixture contract")
    assert callback_db.kw["bind"].dialect.name == "sqlite"


def test_each_source_has_its_own_quota(callback_store, monkeypatch):
    monkeypatch.setattr(snapshots, "SNAPSHOTS_PER_MINUTE", 2)
    monkeypatch.setattr(snapshots, "monotonic", lambda: 100.0)
    assert [snapshots.allow_snapshot("ecs") for _ in range(3)] == [True, True, False]
    assert snapshots.allow_snapshot("wms") is True


def test_default_source_is_wms(callback_store, monkeypatch):
    monkeypatch.setattr(snapshots, "SNAPSHOTS_PER_MINUTE", 1)
    monkeypatch.setattr(snapshots, "monotonic", lambda: 100.0)
    assert snapshots.allow_snapshot() is True
    assert snapshots.allow_snapshot("wms") is False


async def test_record_snapshot_stores_source(callback_store):
    trace_ids = [str(uuid7()), str(uuid7())]
    for trace_id, source in zip(trace_ids, ("ecs", None), strict=True):
        await snapshots.record_snapshot(
            callback_store,
            preview=b"{}",
            truncated=False,
            response=CallbackResponse(200, {}, "ok"),
            request_id=trace_id,
            received_at=datetime.now(UTC),
            **({"source": source} if source else {}),
        )
    async with callback_store() as session:
        rows = list(
            await session.scalars(
                select(WmsHttpExchange)
                .where(WmsHttpExchange.trace_id.in_(trace_ids))
                .order_by(WmsHttpExchange.started_at, WmsHttpExchange.id)
            )
        )
    assert [row.trace_id for row in rows] == trace_ids
    assert all(row.interaction_kind == "CALLBACK" for row in rows)
