from datetime import UTC, datetime, timedelta

from app.businesses.smt_auto.models import AutoTask
from app.models import WorkLine
from app.schemas.monitoring import MonitoringParams
from app.schemas.sorting_task_monitoring import SortingTaskListParams
from app.services.queries import sorting_task


async def _task(line, task_id, *, status, issued_timestamp):
    return AutoTask(
        task_id=task_id,
        business_type="inbound",
        work_line_id=line.id,
        workline_code=line.line_code,
        issued_operation_id=f"issued-{task_id}",
        issued_timestamp=issued_timestamp,
        issued_data={},
        status=status,
        dispatch_sequence=issued_timestamp,
        closed_at_ms=issued_timestamp + 1 if status == "COMPLETED" else None,
    )


async def test_list_tasks_defaults_to_open_and_returns_workline_identity(db):
    line = WorkLine(line_code="AUTO", line_name="自动作业", business_code="smt_auto")
    db.add(line)
    await db.flush()
    db.add_all(
        [
            await _task(line, "TASK-OPEN", status="EXECUTING", issued_timestamp=20),
            await _task(line, "TASK-CLOSED", status="COMPLETED", issued_timestamp=10),
        ]
    )
    await db.flush()

    page = await sorting_task.list_tasks(db, line.id, SortingTaskListParams(start=1, end=20))

    assert [item["task_id"] for item in page["items"]] == ["TASK-OPEN"]
    assert page["items"][0]["work_line_id"] == line.id

    history = await sorting_task.list_tasks(
        db,
        line.id,
        SortingTaskListParams(start=1, end=20, status="COMPLETED"),
    )
    assert [item["task_id"] for item in history["items"]] == ["TASK-CLOSED"]


async def test_task_history_contains_saved_issue_without_inventing_close(db):
    line = WorkLine(line_code="AUTO", line_name="自动作业", business_code="smt_auto")
    db.add(line)
    await db.flush()
    timestamp = int(datetime.now(UTC).timestamp() * 1000)
    db.add(await _task(line, "TASK-HISTORY", status="COMPLETED", issued_timestamp=timestamp))
    await db.flush()

    page = await sorting_task.task_history(
        db,
        "TASK-HISTORY",
        MonitoringParams(
            limit=20,
            from_at=datetime.fromtimestamp(timestamp / 1000, UTC).replace(microsecond=0),
            until_at=(
                datetime.fromtimestamp(timestamp / 1000, UTC).replace(microsecond=0)
                + timedelta(seconds=1)
            ),
        ),
    )

    assert page is not None
    assert [item["event_type"] for item in page["items"]] == ["TASK_ISSUED"]
    assert page["items"][0]["source"] == {"kind": "SORTING_TASK", "id": "TASK-HISTORY"}
    assert page["completeness"]["state"] == "COMPLETE"
