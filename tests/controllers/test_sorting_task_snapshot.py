import pytest

from app.businesses.smt_auto.models import AutoTask
from app.businesses.smt_manual.models import ManualTask
from app.main import app
from app.models import WorkLine


@pytest.fixture
async def sorting_lines(client, monkeypatch):
    factory = app.state.audit_session_factory
    monkeypatch.setattr(app.state, "integration_history_session_factory", factory)
    async with factory.begin() as session:
        manual = WorkLine(line_code="MANUAL", line_name="手工作业", business_code="smt_manual")
        auto = WorkLine(line_code="AUTO", line_name="自动作业", business_code="smt_auto")
        other = WorkLine(line_code="OTHER", line_name="其他", business_code="coarse_sorting")
        session.add_all((manual, auto, other))
        await session.flush()
        for model, line, status, suffix, timestamp in (
            (ManualTask, manual, "EXECUTING", "active", 5),
            (AutoTask, auto, "QUEUED", "queued", 1),
            (AutoTask, auto, "EXECUTING", "active", 2),
            (AutoTask, auto, "COMPLETED", "finished", 0),
            (ManualTask, auto, "QUEUED", "other-owner", 3),
        ):
            task_id = f"{line.line_code}-{suffix}"
            session.add(
                model(
                    task_id=task_id,
                    business_type="inbound",
                    work_line_id=line.id,
                    workline_code=line.line_code,
                    issued_operation_id=task_id,
                    issued_timestamp=timestamp,
                    issued_data={},
                    status=status,
                    dispatch_sequence=timestamp,
                    closed_at_ms=4 if status == "COMPLETED" else None,
                )
            )
    return manual.id, auto.id, other.id


async def test_sorting_task_returns_manual_snapshot(client, admin, sorting_lines):
    manual, _, _ = sorting_lines
    response = await client.get(f"/api/v1/work-lines/{manual}/sorting-task", headers=admin)
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["business_code"] == "smt_manual"
    assert snapshot["task"]["task_id"] == "MANUAL-active"
    assert set(snapshot["snapshot_revision"]) == {
        "task",
        "positions",
        "scans",
        "inlet",
        "outlet",
        "racks",
    }


async def test_sorting_task_returns_selected_manual_history_snapshot(client, admin, sorting_lines):
    manual, _, _ = sorting_lines
    factory = app.state.audit_session_factory
    async with factory.begin() as session:
        session.add(
            ManualTask(
                task_id="MANUAL-finished",
                business_type="inbound",
                work_line_id=manual,
                workline_code="MANUAL",
                issued_operation_id="MANUAL-finished",
                issued_timestamp=0,
                issued_data={},
                status="COMPLETED",
                dispatch_sequence=0,
                closed_at_ms=4,
            )
        )
    response = await client.get(
        f"/api/v1/work-lines/{manual}/sorting-task?task_id=MANUAL-finished&sections=task",
        headers=admin,
    )
    assert response.status_code == 200, response.text
    assert response.json()["task"]["task_id"] == "MANUAL-finished"
    assert response.json()["task"]["status"] == "COMPLETED"


async def test_sorting_task_list_and_selected_history_snapshot(client, admin, sorting_lines):
    _, auto, _ = sorting_lines
    response = await client.get(
        f"/api/v1/work-lines/{auto}/sorting-tasks?start=1&end=50", headers=admin
    )
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["current_task_id"] == "AUTO-active"
    assert [item["task_id"] for item in page["items"]] == [
        "AUTO-active",
        "AUTO-queued",
        "AUTO-finished",
    ]
    assert page["items"][2]["closed_at_ms"] == 4
    assert page["items"][2]["plan_revision"] == 0

    response = await client.get(
        f"/api/v1/work-lines/{auto}/sorting-task?task_id=AUTO-finished&sections=task",
        headers=admin,
    )
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["task"]["task_id"] == "AUTO-finished"
    assert snapshot["task"]["status"] == "COMPLETED"
    assert snapshot["task"]["closed_at_ms"] == 4


async def test_sorting_task_list_prioritizes_queued_tasks_over_newer_closed_tasks(
    client, admin, sorting_lines
):
    _, auto, _ = sorting_lines
    factory = app.state.audit_session_factory
    async with factory.begin() as session:
        session.add(
            AutoTask(
                task_id="AUTO-newer-finished",
                business_type="inbound",
                work_line_id=auto,
                workline_code="AUTO",
                issued_operation_id="AUTO-newer-finished",
                issued_timestamp=10,
                issued_data={},
                status="COMPLETED",
                dispatch_sequence=10,
                closed_at_ms=10,
            )
        )
    response = await client.get(
        f"/api/v1/work-lines/{auto}/sorting-tasks?start=1&end=50", headers=admin
    )
    assert response.status_code == 200, response.text
    assert [item["task_id"] for item in response.json()["items"][:2]] == [
        "AUTO-active",
        "AUTO-queued",
    ]


async def test_sorting_task_list_applies_status_filter(client, admin, sorting_lines):
    _, auto, _ = sorting_lines
    response = await client.get(
        f"/api/v1/work-lines/{auto}/sorting-tasks",
        params={
            "start": 1,
            "end": 50,
            "filter": '{"conditions":[{"field":"status","op":"eq","value":"QUEUED"}]}',
        },
        headers=admin,
    )
    assert response.status_code == 200, response.text
    assert [item["task_id"] for item in response.json()["items"]] == ["AUTO-queued"]


async def test_sorting_task_snapshot_returns_404_for_unknown_task_id(client, admin, sorting_lines):
    _, auto, _ = sorting_lines
    response = await client.get(
        f"/api/v1/work-lines/{auto}/sorting-task?task_id=missing&sections=task",
        headers=admin,
    )
    assert response.status_code == 404, response.text


async def test_sorting_task_auto_summary_is_scoped_and_supports_partial_refresh(
    client, admin, sorting_lines
):
    _, auto, _ = sorting_lines
    path = f"/api/v1/work-lines/{auto}/sorting-task"
    response = await client.get(f"{path}?sections=task", headers=admin)
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["business_code"] == "smt_auto"
    assert snapshot["task"]["task_id"] == "AUTO-active"
    assert snapshot["task"]["other_open_count"] == 1
    assert snapshot["recent_task"]["task_id"] == "AUTO-finished"
    assert snapshot["positions"] is None
    assert snapshot["work"] is None
    assert set(snapshot["snapshot_revision"]) == {"task"}

    response = await client.get(path, headers=admin)
    assert response.status_code == 200, response.text
    full = response.json()
    assert full["task"] == snapshot["task"]
    assert full["positions"] is not None
    assert full["work"] is not None
    assert full["outstanding"] is False


async def test_sorting_task_rejects_unsupported_lines_and_sections(client, admin, sorting_lines):
    manual, auto, other = sorting_lines
    prefix = "/api/v1/work-lines"
    for path, status in (
        (f"{manual}/sorting-task?sections=work", 400),
        (f"{auto}/sorting-task?sections=inlet", 400),
        (f"{manual}/smt-manual", 404),
        (f"{other}/sorting-task", 404),
        ("999/sorting-task", 404),
    ):
        response = await client.get(f"{prefix}/{path}", headers=admin)
        assert response.status_code == status, response.text


async def test_sorting_task_auto_full_snapshot_reads_postgresql(
    client, admin, monkeypatch, pg_sessions
):
    from app.core.identifiers import uuid7

    monkeypatch.setattr(app.state, "integration_history_session_factory", pg_sessions)
    async with pg_sessions.begin() as session:
        line = WorkLine(
            line_code=f"AUTO-{uuid7().hex}",
            line_name="自动作业",
            business_code="smt_auto",
        )
        session.add(line)
        await session.flush()
        workline_id = line.id

    try:
        response = await client.get(f"/api/v1/work-lines/{workline_id}/sorting-task", headers=admin)
        assert response.status_code == 200, response.text
        snapshot = response.json()
        assert snapshot["business_code"] == "smt_auto"
        assert snapshot["work"]["groups"] == []
        assert set(snapshot["snapshot_revision"]) == {"task", "positions", "work"}
    finally:
        async with pg_sessions.begin() as session:
            await session.delete(await session.get(WorkLine, workline_id))
