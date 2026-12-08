import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from time import monotonic

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identifiers import uuid7
from app.core.strict_json import json_object
from app.diagnostics import log_exception
from app.integrations.http_exchanges import body_fields, operation_uuid, save_observation
from app.models import WmsHttpExchange

from .receiver import CallbackResponse

logger = logging.getLogger(__name__)
SNAPSHOTS_PER_MINUTE = 120
SNAPSHOT_BODY_BYTES = 64 * 1024
SNAPSHOT_PREVIEW_BYTES = SNAPSHOT_BODY_BYTES // 4 * 3  # base64 后恰好不超过 64 KiB
SNAPSHOT_TIMEOUT_S = 2
_windows: dict[str, list] = {}  # 来源 -> [窗口起点, 已写入, 已丢弃]


def allow_snapshot(source: str = "wms") -> bool:
    now = monotonic()
    window = _windows.setdefault(source, [0.0, 0, 0])
    if now - window[0] >= 60:
        if window[2]:
            logger.warning("callback snapshots dropped source=%s count=%s", source, window[2])
        window[:] = [now, 0, 0]
    if window[1] >= SNAPSHOTS_PER_MINUTE:
        window[2] += 1
        if window[2] == 1:
            logger.warning("callback snapshot rate limit reached source=%s", source)
        return False
    window[1] += 1
    return True


async def record_snapshot(
    factory: Callable[[], AsyncSession],
    *,
    preview: bytes,
    truncated: bool,
    response: CallbackResponse,
    request_id: str,
    received_at: datetime,
    source: str | None = None,
    body_available: bool = True,
    response_scope: str = "HTTP",
) -> None:
    try:
        async with asyncio.timeout(SNAPSHOT_TIMEOUT_S):
            raw_response = response.prepared_body
            parsed = json_object(preview) if not truncated and body_available else None
            values = dict(
                id=uuid7(received_at),
                initiator="PEER",
                interaction_kind="CALLBACK",
                traffic_source="PEER",
                started_at=received_at,
                finished_at=received_at,
                http_method="POST",
                endpoint_path="/api/v1/events",
                trace_id=request_id,
                attempt_state="RESPONSE_PREPARED",
                http_status=response.status_code if response_scope == "HTTP" else None,
                protocol_code=str(response.status_code) if response_scope != "HTTP" else None,
                handling_outcome=response.outcome,
                receipt_id=response.receipt_id,
                reason_code=response.diagnostic_reason,
                operation_id=operation_uuid((response.body or {}).get("operation_id")),
                operation=(response.body or {}).get("operation"),
                source_revision=0,
            )
            request_state = (
                "UNAVAILABLE" if not body_available else "PREVIEW" if truncated else "FULL"
            )
            response_state = "FULL" if raw_response else "UNAVAILABLE"
            values.update(
                body_fields("request", preview if body_available else None, request_state, parsed)
            )
            values.update(body_fields("response", raw_response, response_state, response.body))
            await save_observation(factory, WmsHttpExchange, values)
    except Exception as error:
        log_exception(
            logger,
            "callback snapshot failed",
            error,
            component="callback",
            phase="snapshot",
            level=logging.WARNING,
            context={"source": source, "request_id": request_id},
        )
