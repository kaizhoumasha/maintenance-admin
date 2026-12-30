from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.identifiers import uuid7
from app.models import TransportTask
from app.schemas.monitoring import MonitoringParams
from app.services.queries import transport


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("ENTER", "ENTRY"), ("ROTATE", "ROTATION"), ("DEPART", "DEPARTURE")],
)
def test_transport_lifecycle_maps_only_physical_actions(kind, expected):
    action = SimpleNamespace(
        kind=kind,
        target={"rack_id": "rack-1"},
        job_id="job-1",
        id="action-1",
        phase="REGISTERED",
        ordinal=1,
    )
    assert transport._lifecycle([action])["type"] == expected
    assert transport._lifecycle([])["type"] == "UNKNOWN"


def test_departure_decide_is_not_physical_departure():
    action = SimpleNamespace(
        kind="DEPARTURE_DECIDE",
        target={"rack_id": "rack-1"},
        job_id="job-1",
        id="action-1",
        phase="READY",
        ordinal=1,
    )
    assert transport._lifecycle([action])["type"] == "UNKNOWN"


def test_departure_lifecycle_exposes_source_and_frozen_rack_identity():
    action = SimpleNamespace(
        kind="DEPART",
        source={"kind": "RACK_POSITION", "location_code": "KT11"},
        target={"kind": "ZONE", "location_code": "WH01"},
        job_id="job-1",
        id="action-1",
        phase="ACCEPTED",
        ordinal=2,
        acceptance_basis={"response_code": "OK"},
        accepted_at_ms=1797722280523,
    )
    task = SimpleNamespace(frozen={"rack_id": "510042"})

    lifecycle = transport._lifecycle([action], task)

    assert lifecycle["type"] == "DEPARTURE"
    assert lifecycle["rack_id"] == "510042"
    assert lifecycle["source"] == {"kind": "RACK_POSITION", "location_code": "KT11"}
    assert lifecycle["target"] == {"kind": "ZONE", "location_code": "WH01"}
    assert lifecycle["action_phase"] == "ACCEPTED"
    assert lifecycle["accepted_at_ms"] == 1797722280523


async def test_transport_list_and_detail_preserve_task_identity(db):
    task = TransportTask(
        submission_exchange_id=uuid7(),
        client_request_id="client-1",
        transport_task_id="transport-1",
        operation_id="operation-1",
        kind="RACK_MOVE",
        input_digest="a" * 64,
        workline_id="12",
        station_id="station-1",
        owner_domain="smt_auto",
        created_at=datetime(2026, 12, 22, 17, tzinfo=UTC),
        outcome_status="SUCCEEDED",
    )
    db.add(task)
    await db.commit()

    page = await transport.list_transports(db, MonitoringParams(limit=10))
    assert page["items"][0]["transport_task_id"] == "transport-1"
    assert page["items"][0]["rack_lifecycle_type"] == "UNKNOWN"

    detail = await transport.get_transport(db, "transport-1")
    assert detail["transport_task_id"] == "transport-1"
    assert detail["rack_lifecycle"]["relation"] == "NOT_RECORDED"
    assert detail["submission"]["response"] is None
    assert detail["closure"]["state"] == "CLOSED"
