from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.businesses.opening_machine.service import OpeningMachineService


class _Session:
    def __init__(self, task):
        self.task = task

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def begin(self):
        return self

    async def scalars(self, query):
        return SimpleNamespace(all=lambda: [self.task])


@pytest.mark.asyncio
async def test_scan_pending_selects_queued_task_and_sends_started_intent():
    task = SimpleNamespace(
        task_id="OPEN-001",
        workline_code="OPEN-LINE-01",
        product_code="548",
        task_version=1,
        requested_sets=5,
        execution_target_sets=None,
        state="QUEUED",
        pending=True,
        started_operation_id=None,
        started_message_id=None,
    )
    sent = {}

    async def send(session, payload, *, operation_id):
        sent.update(payload=payload, operation_id=operation_id)
        return SimpleNamespace(message_id=42)

    wms = SimpleNamespace(
        send=send,
        clock=lambda: datetime(2026, 11, 28, tzinfo=UTC),
    )
    service = OpeningMachineService(
        SimpleNamespace(session_factory=lambda: _Session(task), wms=wms)
    )

    assert await service.scan_pending() == 1
    assert task.state == "STARTING"
    assert task.execution_target_sets == 6
    assert task.pending is False
    assert task.started_message_id == 42
    assert sent["payload"].task_id == "OPEN-001"
    assert sent["payload"].execution_target_sets == 6
