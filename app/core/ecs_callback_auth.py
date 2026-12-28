"""Optional per-device signed ingress. The gateway must sign the exact forwarded bytes."""

import hmac
import time

from fastapi import Request

from app.core.config import get_settings
from app.strict_json import json_object


def authorized_owner(owner: str | None, device: str) -> bool:
    """Called after ingress signature verification with the locked business identity."""
    settings = get_settings()
    return (
        settings.ENVIRONMENT == "local"
        or owner != "opening_machine"
        or device in settings.ECS_CALLBACK_SIGNERS
    )


def authenticated_callback(request: Request, raw: bytes) -> bool:
    signers = get_settings().ECS_CALLBACK_SIGNERS
    if not signers:
        return True
    device = (json_object(raw) or {}).get("device_code")
    if not isinstance(device, str) or device not in signers:
        # Other installations share these routes and retain their existing ingress.
        return True
    signer = signers[device]
    headers = request.headers
    if any(len(headers.getlist(name)) != 1 for name in ("X-App-Id", "X-Timestamp", "X-Signature")):
        return False
    stamp = headers["X-Timestamp"]
    if (
        headers["X-App-Id"] != signer.app_id
        or len(stamp) != 13
        or not stamp.isascii()
        or not stamp.isdecimal()
        or abs(time.time_ns() // 1_000_000 - int(stamp)) > 300_000
    ):
        return False
    prefix = f"{signer.app_id}\n{stamp}\n{request.url.path}\n".encode()
    signature = hmac.digest(signer.app_secret.get_secret_value().encode(), prefix + raw, "sha256")
    return hmac.compare_digest(signature.hex().encode(), headers["X-Signature"].encode())
