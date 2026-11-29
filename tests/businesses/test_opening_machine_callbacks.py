from sqlalchemy import select

from app.businesses.opening_machine.models import OpeningTask
from app.core.identifiers import uuid7


async def test_issued_callback_persists_task_and_replays(callback_client, callback_store):
    body = {
        "operation_id": str(uuid7()),
        "operation": "opening_machine.task.issued@v1",
        "timestamp": 1,
        "data": {
            "task_id": "OPEN-CB-001",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "requested_sets": 5,
            "task_version": 1,
            "dispatch_sequence": 1,
        },
    }
    first = await callback_client.post("/api/v1/wms/events", json=body)
    replay = await callback_client.post("/api/v1/wms/events", json=body)
    assert first.status_code == 202
    assert replay.status_code == 200
    async with callback_store() as session:
        task = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == "OPEN-CB-001"))
        assert task is not None
        assert task.pending is True
        assert task.state == "QUEUED"


async def test_quantity_update_rejects_reordered_revision(callback_client):
    issued = {
        "operation_id": str(uuid7()),
        "operation": "opening_machine.task.issued@v1",
        "timestamp": 1,
        "data": {
            "task_id": "OPEN-CB-002",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "requested_sets": 5,
            "task_version": 1,
            "dispatch_sequence": 1,
        },
    }
    assert (await callback_client.post("/api/v1/wms/events", json=issued)).status_code == 202
    update = {
        "operation": "opening_machine.task.quantity_updated@v1",
        "timestamp": 2,
        "data": {"task_id": "OPEN-CB-002", "task_version": 2, "requested_sets": 7},
    }
    first = await callback_client.post(
        "/api/v1/wms/events", json={**update, "operation_id": str(uuid7())}
    )
    stale = await callback_client.post(
        "/api/v1/wms/events", json={**update, "operation_id": str(uuid7())}
    )
    assert first.status_code == 202
    assert stale.status_code == 409
