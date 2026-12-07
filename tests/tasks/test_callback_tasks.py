from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.integrations.callback_receipts import insert_receipt
from app.models import CallbackReceipt
from app.tasks.callback_tasks import run_cleanup


async def test_cleanup_uses_runtime_http_retention_without_legacy_history(db):
    now = datetime.now(UTC)
    await insert_receipt(
        db,
        operation="unknown@v1",
        operation_id="original",
        raw_digest="a" * 64,
        effective_digest=None,
        compare_mode="RAW",
        status_code=422,
        body={"code": "REJECTED"},
        resp_timestamp=1,
        created_at=now - timedelta(days=30),
    )
    await db.commit()
    factory = async_sessionmaker(db.bind)
    assert await run_cleanup(factory, 7, now=now, batch=1) == 0
    async with factory() as session:
        assert len(list(await session.scalars(select(CallbackReceipt)))) == 1


def test_cleanup_snapshots_uses_history_retention_setting(monkeypatch):
    from app.tasks import callback_tasks

    settings = []
    monkeypatch.setattr(
        callback_tasks,
        "_run",
        lambda cleanup, days_setting: settings.append((cleanup, days_setting)) or 0,
    )

    assert callback_tasks.cleanup_snapshots.run() == 0
    assert settings == [(callback_tasks.run_cleanup, "INTEGRATION_HISTORY_RETENTION_DAYS")]


@pytest.mark.parametrize("days", [0, -1, True])
async def test_cleanup_rejects_invalid_retention(db, days):
    with pytest.raises((TypeError, ValueError)):
        await run_cleanup(None, days)


async def test_receipt_cleanup_releases_only_expired_acceptance_slots(db):
    from app.tasks.callback_tasks import run_receipt_cleanup

    now = datetime.now(UTC)
    for age in (91, 89):
        await insert_receipt(
            db,
            operation="unknown@v1",
            operation_id=str(age),
            raw_digest="a" * 64,
            effective_digest=None,
            compare_mode="RAW",
            status_code=422,
            body={"code": "REJECTED"},
            resp_timestamp=1,
            created_at=now - timedelta(days=age),
        )
    await db.commit()
    factory = async_sessionmaker(db.bind)
    assert await run_receipt_cleanup(factory, 90, now=now, batch=1) == 1
    async with factory() as session:
        roots = list(await session.scalars(select(CallbackReceipt)))
        assert [r.operation_id for r in roots if r.active] == ["89"]
        assert len(roots) == 2
