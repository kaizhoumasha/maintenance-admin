from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.schemas.monitoring import MonitoringParams
from app.services.queries.common import CursorCodec, paginate_items


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:26379/0")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret-test-secret-test-secret-32")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_cursor_is_bound_to_query_and_filter():
    now = datetime(2026, 12, 23, tzinfo=UTC)
    cursor = CursorCodec.encode(
        query_kind="transport.list",
        filters={"kind": "RACK_MOVE"},
        since=now - timedelta(days=1),
        until=now,
        observed_upper_bound=now,
        sort_version="1",
        sort_at=now - timedelta(hours=1),
        stable_id="transport-001",
        time_basis="TASK_CREATED_AT",
    )
    decoded = CursorCodec.decode(
        cursor,
        query_kind="transport.list",
        filters={"kind": "RACK_MOVE"},
        since=now - timedelta(days=1),
        until=now,
        sort_version="1",
    )
    assert decoded["stable_id"] == "transport-001"
    with pytest.raises(AppError):
        CursorCodec.decode(
            cursor,
            query_kind="transport.list",
            filters={"kind": "BIN_MOVE"},
            since=now - timedelta(days=1),
            until=now,
            sort_version="1",
        )


@pytest.mark.asyncio
async def test_paginate_items_reuses_default_window_from_cursor(monkeypatch):
    from app.services.queries import common

    observed = datetime(2026, 12, 23, 10, tzinfo=UTC)
    monkeypatch.setattr(common, "utc_now", lambda: observed)
    params = MonitoringParams(limit=1)
    rows = [
        {
            "stable_id": "two",
            "sort_at": observed - timedelta(minutes=2),
            "visibility_at": observed - timedelta(minutes=2),
        },
        {
            "stable_id": "one",
            "sort_at": observed - timedelta(minutes=1),
            "visibility_at": observed - timedelta(minutes=1),
        },
    ]
    first = await paginate_items(rows, query_kind="test.list", filters={}, params=params)
    params.cursor = first["page"]["next_cursor"]
    monkeypatch.setattr(common, "utc_now", lambda: observed + timedelta(seconds=1))
    second = await paginate_items(rows, query_kind="test.list", filters={}, params=params)
    assert [item["stable_id"] for item in second["items"]] == ["two"]


@pytest.mark.asyncio
async def test_paginate_items_keeps_snapshot_bound_and_uses_keyset():
    observed = datetime(2026, 12, 23, 10, tzinfo=UTC)
    params = MonitoringParams(limit=1)
    rows = [
        {
            "stable_id": "two",
            "sort_at": observed - timedelta(minutes=2),
            "visibility_at": observed - timedelta(minutes=2),
            "time_basis": "ROW_CREATED_AT",
        },
        {
            "stable_id": "one",
            "sort_at": observed - timedelta(minutes=1),
            "visibility_at": observed - timedelta(minutes=1),
            "time_basis": "ROW_CREATED_AT",
        },
    ]
    first = await paginate_items(
        [dict(row) for row in rows],
        query_kind="test.list",
        filters={},
        params=params,
        observed_at=observed,
    )
    assert first["items"][0]["stable_id"] == "one"
    assert first["page"]["has_more"] is True
    params.cursor = first["page"]["next_cursor"]
    second = await paginate_items(
        [dict(row) for row in rows]
        + [
            {
                "stable_id": "new",
                "sort_at": observed - timedelta(minutes=3),
                "visibility_at": observed + timedelta(seconds=1),
            }
        ],
        query_kind="test.list",
        filters={},
        params=params,
        observed_at=observed,
    )
    assert [item["stable_id"] for item in second["items"]] == ["two"]
