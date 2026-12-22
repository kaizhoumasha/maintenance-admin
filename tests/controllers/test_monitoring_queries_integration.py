from datetime import UTC, datetime

from app.main import app
from tests.helpers import bearer, make_user_with_perms
from tests.services.queries.test_monitoring_integration import _seed_four_domains

WINDOW = {
    "from_at": datetime(2026, 12, 22, 9, tzinfo=UTC).isoformat(),
    "until_at": datetime(2026, 12, 22, 11, tzinfo=UTC).isoformat(),
}


async def _seed(client, monkeypatch):
    factory = app.state.audit_session_factory
    monkeypatch.setattr(app.state, "integration_history_session_factory", factory)
    async with factory() as session:
        return await _seed_four_domains(session)


async def test_monitoring_apis_read_all_four_domains_and_redact_body(client, admin, monkeypatch):
    ids = await _seed(client, monkeypatch)
    query = {"limit": 10, **WINDOW}

    transports = await client.get("/api/v1/transports", headers=admin, params=query)
    assert transports.status_code == 200, transports.text
    assert transports.json()["items"][0]["transport_task_id"] == ids["transport_id"]
    transport_id = ids["transport_id"]
    detail = await client.get(f"/api/v1/transports/{transport_id}", headers=admin)
    assert detail.status_code == 200
    history = await client.get(
        f"/api/v1/transports/{transport_id}/history", headers=admin, params=query
    )
    assert history.status_code == 200 and history.json()["items"]

    scopes = await client.get(
        "/api/v1/bin-roller/scopes",
        headers=admin,
        params={**query, "owner_domain": "smt_auto", "workline_id": "12"},
    )
    assert scopes.status_code == 200
    assert {item["fact_type"] for item in scopes.json()["items"]} == {
        "BIN_PASSAGE",
        "FACE_WORK",
        "BIN_RETURN",
    }
    scope = ids["scope"]
    scope_params = {**query, "owner_domain": "smt_auto", "workline_id": "12"}
    scope_detail = await client.get(
        f"/api/v1/bin-roller/scopes/{scope}", headers=admin, params=scope_params
    )
    assert scope_detail.status_code == 200
    scope_history = await client.get(
        f"/api/v1/bin-roller/scopes/{scope}/history", headers=admin, params=scope_params
    )
    assert scope_history.status_code == 200 and scope_history.json()["items"]
    current = await client.get(
        "/api/v1/bin-roller/work-lines/12/current",
        headers=admin,
        params={"owner_domain": "smt_auto"},
    )
    assert current.status_code == 200

    device_params = {**query, "owner_domain": "smt_auto", "device_code": "BIN-ARM-1"}
    devices = await client.get("/api/v1/device-interactions", headers=admin, params=device_params)
    assert devices.status_code == 200
    assert {item["fact_type"] for item in devices.json()["items"]} == {
        "EVENT",
        "COMMAND",
        "SEND_EVIDENCE",
        "RESULT_EVIDENCE",
        "HTTP_EXCHANGE",
    }
    assert all("do-not-return" not in str(item) for item in devices.json()["items"])
    interaction_id = devices.json()["items"][0]["fact_id"]
    interaction = await client.get(f"/api/v1/device-interactions/{interaction_id}", headers=admin)
    assert interaction.status_code == 200
    by_device = await client.get(
        "/api/v1/devices/BIN-ARM-1/interactions", headers=admin, params=query
    )
    assert by_device.status_code == 200

    wms_params = {**query, "owner_domain": "smt_auto"}
    wms = await client.get("/api/v1/wms-interactions", headers=admin, params=wms_params)
    assert wms.status_code == 200
    assert {item["fact_type"] for item in wms.json()["items"]} == {
        "REQUEST",
        "DELIVERY_ATTEMPT",
        "HTTP_EXCHANGE",
        "CALLBACK_RECEIPT",
        "APPLICATION",
    }
    assert all("do-not-return" not in str(item) for item in wms.json()["items"])
    wms_id = wms.json()["items"][0]["fact_id"]
    wms_detail = await client.get(f"/api/v1/wms-interactions/{wms_id}", headers=admin)
    assert wms_detail.status_code == 200
    operation_history = await client.get(
        "/api/v1/wms/operations/wms-operation-1/history",
        headers=admin,
        params=wms_params,
    )
    assert operation_history.status_code == 200 and operation_history.json()["items"]


async def test_monitoring_apis_require_history_permission(client, admin, monkeypatch):
    await _seed(client, monkeypatch)
    denied = await make_user_with_perms(client, admin, [])
    headers = bearer(denied)
    response = await client.get("/api/v1/transports", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"] == "integration:history:read"


async def test_monitoring_api_rejects_invalid_window_and_tampered_cursor(
    client, admin, monkeypatch
):
    await _seed(client, monkeypatch)
    invalid = await client.get(
        "/api/v1/transports",
        headers=admin,
        params={"from_at": WINDOW["from_at"]},
    )
    assert invalid.status_code == 400

    first = await client.get(
        "/api/v1/transports",
        headers=admin,
        params={"limit": 1, **WINDOW},
    )
    assert first.status_code == 200
    cursor = first.json()["page"]["next_cursor"] or "tampered"
    tampered = await client.get(
        "/api/v1/transports",
        headers=admin,
        params={"limit": 1, **WINDOW, "cursor": cursor + "x"},
    )
    assert tampered.status_code == 400
