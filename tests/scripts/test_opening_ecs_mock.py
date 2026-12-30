from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI

from scripts.opening_ecs_mock import create_app
from tests.helpers import loopback_app


@pytest.mark.asyncio
async def test_status_advertises_commands_for_each_device():
    async with loopback_app(create_app()) as origin, httpx.AsyncClient(base_url=origin) as client:
        response = await client.get("/api/v1/device/status")
    devices = {
        row["device"]["device_code"]: row["device"]["supported_commands"]
        for row in response.raise_for_status().json()["devices"]
    }
    events = {
        row["device"]["device_code"]: row["device"]["supported_events"]
        for row in response.json()["devices"]
    }
    assert "SCAN_COMPLETED" in events["MOCK-SCAN1"]
    assert "REJECTED_CARTON_REMOVED" in events["MOCK-NG"]
    for code in ("MOCK-ROLL", "MOCK-WORK", "MOCK-BUFFER"):
        assert "CARTON_ARRIVED" in events[code]
    assert "PICK_AND_PUT" in devices["MOCK-ARM01"]
    assert "OPEN_CARTON" not in devices["MOCK-ARM01"]
    assert "OPEN_CARTON" in devices["MOCK-ARM02"]
    assert "MOVE_BACKWARD" in devices["MOCK-BUFFER"]
    assert "TASK_COMPLETED" in devices["MOCK-CLOSE"]


@pytest.mark.asyncio
async def test_restart_preserves_gate_and_original_result(tmp_path):
    wes = FastAPI()
    received = []

    @wes.post("/api/v1/callback/result")
    async def capture(body: dict):
        received.append(body)
        return {"code": 200}

    command = {
        "command_code": "pick-1",
        "device_code": "MOCK-ARM01",
        "task_type": "PICK_AND_PUT",
        "priority": 1,
        "timestamp": 1793836804000,
        "timeout": 30000,
        "params": {
            "start_operation_id": "op-1",
            "source": {
                "location_id": "STATION_A",
                "location_type": "BIN",
                "bin_type": "548",
                "cover_type": "UPPER",
            },
            "target": {"location_id": "STATION_INPUT01", "location_type": "BIN"},
        },
    }
    async with loopback_app(wes) as origin:
        for first in (True, False):
            app = create_app(urlsplit(origin).port, state_file=tmp_path / "state.json")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as peer:
                if first:
                    (await peer.post("/api/v1/device/command", json=command)).raise_for_status()
                    (await peer.put("/mock/status?status=ERROR")).raise_for_status()
                assert (await peer.get("/mock/commands")).json() == [command]
                devices = (await peer.get("/api/v1/device/status")).json()["devices"]
                assert {item["state"]["status"] for item in devices} == {"ERROR"}
                response = await peer.post(
                    "/mock/commands/pick-1/result", json={"result": "SUCCESS"}
                )
                response.raise_for_status()
    assert len(received) == 2
    assert received[0] == received[1]
