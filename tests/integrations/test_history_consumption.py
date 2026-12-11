from datetime import UTC, datetime

import pytest

from app.integrations import history


@pytest.mark.asyncio
async def test_record_consumption_preserves_business_action_retention_hold(monkeypatch):
    calls = []

    async def save_hold(session, subject_kind, subject_id, owner_kind, owner_domain, owner_id):
        calls.append((session, subject_kind, subject_id, owner_kind, owner_domain, owner_id))

    monkeypatch.setattr(history, "_save_retention_hold", save_hold)
    source = history.SourceRef("ECS_COMMAND", "CMD-1", revision="digest-1")
    session = object()

    await history.record_consumption(
        session,
        owner_domain="coarse_sorting",
        action_id="ACTION-1",
        source=source,
        consumed_at=datetime.now(UTC),
    )

    assert calls == [
        (session, "ECS_COMMAND", "CMD-1", "BUSINESS_ACTION", "coarse_sorting", "ACTION-1")
    ]
