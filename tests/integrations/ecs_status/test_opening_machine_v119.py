"""Confirmed opening-machine ECS v1.19 device-status contract baseline."""

import json
import os

import pytest

from app.integrations.ecs_status import query

STATUS_ORIGIN = "http://10.24.209.31:8080"

EXPECTED_DEVICES = {
    "OP-ARM01": {
        "role": "INPUT_ARM",
        "supported_commands": ("PICK_AND_PUT",),
        "supported_events": (),
    },
    "OP-ARM02": {
        "role": "CUT_ARM",
        "supported_commands": ("OPEN_CARTON",),
        "supported_events": (),
    },
    "OP-STATION_INPUT01": {
        "role": "INPUT_STATION",
        "supported_commands": (),
        "supported_events": (),
    },
    "OP-STATION_NGBUFFER1": {
        "role": "NG_BUFFER",
        "supported_commands": (),
        "supported_events": ("REJECTED_CARTON_REMOVED",),
    },
    "OP-STATION_SCAN1": {
        "role": "SCAN_STATION",
        "supported_commands": (),
        "supported_events": ("SCAN_COMPLETED",),
    },
    "OP-BUFFER_BEFORE_WORK": {
        "role": "BUFFER_BEFORE_WORK",
        "supported_commands": (),
        "supported_events": ("CARTON_ARRIVED",),
    },
    "OP-WORK01": {
        "role": "WORK",
        "supported_commands": (),
        "supported_events": ("CARTON_ARRIVED", "DEPARTED"),
    },
    "OP-BUFFER01": {
        "role": "REMAINING_BUFFER",
        "supported_commands": ("MOVE_BACKWARD",),
        "supported_events": ("CARTON_ARRIVED",),
    },
}


def v119_status_document():
    devices = []
    for device_code, contract in EXPECTED_DEVICES.items():
        devices.append(
            {
                "device": {
                    "device_code": device_code,
                    "device_name": device_code,
                    "device_type": "ROBOTIC_ARM"
                    if device_code in {"OP-ARM01", "OP-ARM02"}
                    else "STATION",
                    "role": contract["role"],
                    "supported_commands": list(contract["supported_commands"]),
                    "supported_events": list(contract["supported_events"]),
                },
                "state": {
                    "device_code": device_code,
                    "mode": "AUTO",
                    "status": "IDLE",
                    "is_online": True,
                    "current_command_code": None,
                    "scenario": "success",
                    "updated_at": 1793836800000,
                },
            }
        )
    return {"devices": devices, "extension": {"supplier": "P9.ECS.BreakBox"}}


def test_v119_status_contract_covers_opening_workline_devices_and_capabilities():
    from app.integrations.ecs_status import EcsStatusResponse

    parsed = EcsStatusResponse.model_validate_json(json.dumps(v119_status_document()))
    actual = {
        item.device.device_code: {
            "role": item.device.role,
            "supported_commands": item.device.supported_commands,
            "supported_events": item.device.supported_events,
        }
        for item in parsed.devices
    }
    assert actual == EXPECTED_DEVICES
    assert all(code.startswith("OP-") for code in actual)


@pytest.mark.asyncio
async def test_confirmed_status_endpoint_can_be_checked_against_the_v119_shape():
    if os.getenv("OPENING_ECS_STATUS_LIVE") != "1":
        pytest.skip("set OPENING_ECS_STATUS_LIVE=1 for the现场 ECS status check")

    result = await query(STATUS_ORIGIN)
    actual = {
        item.device.device_code: {
            "role": item.device.role,
            "supported_commands": item.device.supported_commands,
            "supported_events": item.device.supported_events,
        }
        for item in result.devices
    }
    missing = set(EXPECTED_DEVICES) - set(actual)
    assert not missing, f"现场 ECS 缺少 v1.19 必需设备: {sorted(missing)}"
    assert all(code.startswith("OP-") for code in actual)
    assert {code: actual[code] for code in EXPECTED_DEVICES} == EXPECTED_DEVICES


@pytest.mark.asyncio
async def test_confirmed_status_endpoint_exposes_recoverable_v119_states_for_required_devices():
    """The live status contract must preserve a state that the WES gate can recover from."""
    if os.getenv("OPENING_ECS_STATUS_LIVE") != "1":
        pytest.skip("set OPENING_ECS_STATUS_LIVE=1 for the现场 ECS status check")

    result = await query(STATUS_ORIGIN)
    states = {
        item.device.device_code: item.state
        for item in result.devices
        if item.device.device_code in EXPECTED_DEVICES
    }
    assert set(states) == set(EXPECTED_DEVICES)
    for device_code, state in states.items():
        assert state.device_code == device_code
        assert state.status in {
            "UNKNOWN",
            "IDLE",
            "RUNNING",
            "ERROR",
            "OFFLINE",
            "PAUSED",
            "STOPPED",
        }
        assert isinstance(state.is_online, bool)
