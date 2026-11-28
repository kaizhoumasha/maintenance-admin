import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.businesses.smt_manual.snapshot import _scans, _task, read_snapshot


class _ScalarResult:
    def __init__(self, rows=()):
        self.rows = rows

    def all(self):
        return list(self.rows)


class _Session:
    def __init__(self):
        self.calls = []

    async def get(self, model, value):
        self.calls.append(("get", model.__name__))
        return SimpleNamespace(
            id=value,
            business_code="smt_manual",
            line_code="KT16",
            line_name="KT16",
            is_enabled=True,
            version=1,
            device_bindings={},
            position_bindings={},
        )

    async def scalars(self, statement):
        self.calls.append(("scalars", str(statement)))
        return _ScalarResult()


class _HistorySession:
    def __init__(self, fixture):
        self.fixture = fixture
        self.calls = 0

    async def scalars(self, statement):
        self.calls += 1
        if self.calls == 1:
            return _ScalarResult([SimpleNamespace(id=7, device_code="SCAN-1")])
        if self.calls == 2:

            def created(value):
                return datetime.fromtimestamp(value / 1000, UTC)

            return _ScalarResult(
                [
                    SimpleNamespace(
                        device_code=self.fixture["command"]["device_code"],
                        interaction_kind=self.fixture["command"]["interaction_kind"],
                        command_code=self.fixture["command"]["command_code"],
                        created_at=created(self.fixture["command"]["created_at_ms"]),
                        input_raw=json.dumps(self.fixture["command"]["input"]).encode(),
                        current_response_record_id=None,
                        id="command",
                    ),
                    SimpleNamespace(
                        device_code=self.fixture["event"]["device_code"],
                        interaction_kind=self.fixture["event"]["interaction_kind"],
                        command_code=None,
                        created_at=created(self.fixture["event"]["created_at_ms"]),
                        input_raw=None,
                        event_envelope=self.fixture["event"]["event"],
                        current_response_record_id=None,
                        id="event",
                    ),
                    SimpleNamespace(
                        device_code=self.fixture["result"]["device_code"],
                        interaction_kind=self.fixture["result"]["interaction_kind"],
                        command_code=self.fixture["result"]["command_code"],
                        created_at=created(self.fixture["result"]["created_at_ms"]),
                        input_raw=None,
                        event_envelope=None,
                        current_response_record_id="result",
                        id="result-exchange",
                    ),
                ]
            )
        return _ScalarResult(
            [
                SimpleNamespace(
                    id="result",
                    raw_body=json.dumps(self.fixture["result"]["response"]).encode(),
                    occurred_at=datetime.fromtimestamp(3, UTC),
                )
            ]
        )


class _TaskSession:
    def __init__(self):
        self.statements = []

    async def scalars(self, statement):
        self.statements.append(str(statement))
        return _ScalarResult()


@pytest.mark.asyncio
async def test_task_selection_counts_in_database_and_limits_selected_row():
    session = _TaskSession()

    task, task_id, has_open, _ = await _task(session, 3)

    assert task is None
    assert task_id is None
    assert has_open is False
    assert len(session.statements) == 1
    assert "LIMIT" in session.statements[0].upper()


@pytest.mark.asyncio
async def test_partial_positions_refresh_does_not_read_task_or_history():
    session = _Session()

    result = await read_snapshot(session, 3, {"positions"})

    assert result["positions"]
    assert result["task"] is None
    assert result["scans"] is None
    assert result["racks"] is None
    assert len(session.calls) == 2
    assert not any("sorting_task" in call[1] for call in session.calls if call[0] == "scalars")


@pytest.mark.asyncio
async def test_scan_history_fixture_keeps_command_event_result_order():
    fixture = json.loads((Path(__file__).parent / "fixtures" / "snapshot_history.json").read_text())
    session = _HistorySession(fixture)
    line = SimpleNamespace(device_bindings={"SCAN1": "SCAN-1"}, position_bindings={})

    scans, _ = await _scans(session, line, 3)

    assert [item["kind"] for item in scans[0]["interactions"]] == ["RESULT", "EVENT", "COMMAND"]
    assert scans[0]["interactions"][0]["body"] == fixture["result"]["response"]
