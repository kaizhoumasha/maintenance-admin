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
        queued = WorkLine(line_code="QUEUED", line_name="排队作业", business_code="smt_manual")
        other = WorkLine(line_code="OTHER", line_name="其他", business_code="coarse_sorting")
        session.add_all((manual, auto, queued, other))
        await session.flush()
        for model, line, status, suffix, timestamp in (
            (ManualTask, manual, "EXECUTING", "active", 5),
            (AutoTask, auto, "QUEUED", "queued", 1),
            (AutoTask, auto, "EXECUTING", "active", 2),
            (AutoTask, auto, "COMPLETED", "finished", 0),
            (ManualTask, auto, "QUEUED", "other-owner", 3),
            (ManualTask, queued, "QUEUED", "only-queued", 1),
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
    return manual.id, auto.id, queued.id, other.id


async def test_sorting_task_monitoring_returns_statistics_only(client, admin, sorting_lines):
    manual, auto, _, _ = sorting_lines

    response = await client.get(
        f"/api/v1/work-lines/{manual}/sorting-task/monitoring", headers=admin
    )
    assert response.status_code == 200, response.text
    manual_payload = response.json()
    assert manual_payload["task"]["business_code"] == "smt_manual"
    assert manual_payload["task"]["task_id"] == "MANUAL-active"
    assert set(manual_payload["domain_stats"]) == {
        "transport",
        "bin_roller",
        "device",
        "wms",
    }
    assert manual_payload["detail"]["domains"] == [
        "transport",
        "bin_roller",
        "device",
        "wms",
    ]
    assert {
        stats["completeness"]["state"] for stats in manual_payload["domain_stats"].values()
    } == {"NOT_RECORDED"}
    assert "items" not in manual_payload
    assert "facts" not in manual_payload

    response = await client.get("/api/v1/sorting-tasks/AUTO-active/monitoring", headers=admin)
    assert response.status_code == 200, response.text
    auto_payload = response.json()
    assert auto_payload["task"]["business_code"] == "smt_auto"
    assert auto_payload["task"]["workline_id"] == auto


async def test_sorting_task_monitoring_rejects_cross_workline_task(client, admin, sorting_lines):
    manual, _, _, _ = sorting_lines
    response = await client.get(
        f"/api/v1/work-lines/{manual}/sorting-task/monitoring?task_id=AUTO-active",
        headers=admin,
    )
    assert response.status_code == 404, response.text

    response = await client.get("/api/v1/sorting-tasks/missing/monitoring", headers=admin)
    assert response.status_code == 404, response.text


async def test_workline_monitoring_selects_queued_task(client, admin, sorting_lines):
    _, _, queued, _ = sorting_lines

    response = await client.get(
        f"/api/v1/work-lines/{queued}/sorting-task/monitoring", headers=admin
    )

    assert response.status_code == 200, response.text
    assert response.json()["task"]["task_id"] == "QUEUED-only-queued"


async def test_sorting_task_list_defaults_to_open_and_filters_history(client, admin, sorting_lines):
    _, auto, _, _ = sorting_lines

    active = await client.get(
        f"/api/v1/work-lines/{auto}/sorting-tasks?start=1&end=20", headers=admin
    )
    assert active.status_code == 200, active.text
    payload = active.json()
    assert [item["task_id"] for item in payload["items"]] == ["AUTO-active", "AUTO-queued"]
    assert all(item["work_line_id"] == auto for item in payload["items"])

    completed = await client.get(
        f"/api/v1/work-lines/{auto}/sorting-tasks?status=COMPLETED&start=1&end=20",
        headers=admin,
    )
    assert completed.status_code == 200, completed.text
    assert [item["task_id"] for item in completed.json()["items"]] == ["AUTO-finished"]

    invalid = await client.get(
        f"/api/v1/work-lines/{auto}/sorting-tasks?status=UNKNOWN&start=1&end=20",
        headers=admin,
    )
    assert invalid.status_code == 400


async def test_sorting_task_history_is_evidence_only_and_monitoring_links_to_it(
    client, admin, sorting_lines
):
    _, auto, _, _ = sorting_lines

    monitoring = await client.get("/api/v1/sorting-tasks/AUTO-active/monitoring", headers=admin)
    assert monitoring.status_code == 200, monitoring.text
    assert monitoring.json()["detail"]["history_endpoint"] == (
        "/api/v1/sorting-tasks/AUTO-active/history"
    )

    history = await client.get(
        "/api/v1/sorting-tasks/AUTO-active/history",
        headers=admin,
        params={
            "from_at": "1970-01-01T00:00:00Z",
            "until_at": "1970-01-02T00:00:00Z",
            "limit": 20,
        },
    )
    assert history.status_code == 200, history.text
    events = history.json()["items"]
    assert any(event["event_type"] == "TASK_ISSUED" for event in events)
    assert all(event["event_type"] != "TASK_CLOSED" for event in events)
    assert all(event["task_id"] == "AUTO-active" for event in events)
