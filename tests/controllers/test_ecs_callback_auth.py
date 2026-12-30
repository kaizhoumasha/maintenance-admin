import hmac
import json
import secrets
import time

import pytest

from app.core.config import CallbackSigner, get_settings


@pytest.mark.parametrize("route", ["event", "result"])
async def test_signed_device_rejects_forged_and_expired_callbacks_before_receipt(
    callback_client, monkeypatch, route
):
    from app.main import app

    # A correctly signed result reaches the real command lookup.
    monkeypatch.setattr(app.state, "ecs_commands", object(), raising=False)
    path = f"/api/v1/callback/{route}"
    secret = secrets.token_hex(32)
    device = "SIGNED-TEST"
    monkeypatch.setattr(
        get_settings(),
        "ECS_CALLBACK_SIGNERS",
        {
            device: CallbackSigner(app_id="peer", app_secret=secret),
            "OTHER": CallbackSigner(app_id="peer", app_secret=secrets.token_hex(32)),
        },
    )
    raw = json.dumps(
        dict(device_code=device, timestamp=1, event_type="TEST_EVENT", data={})
        if route == "event"
        else dict(device_code=device, command_code="unknown", finish_time=1, result="SUCCESS")
    ).encode()

    def signed(stamp, body=raw):
        digest = hmac.digest(
            secret.encode(), f"peer\n{stamp}\n{path}\n".encode() + body, "sha256"
        ).hex()
        return {"X-App-Id": "peer", "X-Timestamp": str(stamp), "X-Signature": digest}

    now = time.time_ns() // 1_000_000
    for headers, body in (
        ({}, raw),
        (signed(now - 400000), raw),
        (signed(now), raw + b" "),
        ({**signed(now), "X-App-Id": "wrong"}, raw),
    ):
        assert (await callback_client.post(path, content=body, headers=headers)).status_code == 403
    other = raw.replace(b"SIGNED-TEST", b"OTHER")
    assert (
        await callback_client.post(path, content=other, headers=signed(now, other))
    ).status_code == 403
    headers = signed(now)
    for name, value in headers.items():
        duplicate = [*headers.items(), (name.lower(), value)]
        assert (await callback_client.post(path, content=raw, headers=duplicate)).status_code == 403
    for _ in range(2):
        result = await callback_client.post(path, content=raw, headers=signed(now))
        assert result.status_code == (200 if route == "event" else 404)
