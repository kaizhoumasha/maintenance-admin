from app.main import app


def test_monitoring_query_routes_are_mounted():
    paths = app.openapi()["paths"]
    assert "/api/v1/transports" in paths
    assert "/api/v1/transports/{transport_task_id}/history" in paths
    assert "/api/v1/bin-roller/scopes" in paths
    assert "/api/v1/bin-roller/work-lines/{workline_id}/current" in paths
    assert "/api/v1/device-interactions" in paths
    assert "/api/v1/devices/{device_code}/interactions" in paths
    assert "/api/v1/wms-interactions" in paths
    assert "/api/v1/wms/operations/{operation_id}/history" in paths
