"""Read-only WES interaction facts from current persisted tables."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CallbackReceipt,
    ReliableDeliveryAttempt,
    ReliableMessage,
    TransportHttpExchange,
    WmsHttpExchange,
)
from app.services.queries.common import as_utc, paginate_items


def _base(fact_type: str, fact_id: str, source_kind: str) -> dict[str, Any]:
    return {
        "stable_id": f"{fact_type}:{fact_id}",
        "fact_id": f"{fact_type}:{fact_id}",
        "fact_type": fact_type,
        "source": {"kind": source_kind, "id": fact_id},
    }


def _request(row: ReliableMessage) -> dict[str, Any]:
    return _base("REQUEST", str(row.id), "RELIABLE_MESSAGE") | {
        "message_id": row.id,
        "target": row.target,
        "protocol": row.protocol,
        "operation": row.operation,
        "operation_id": row.operation_id,
        "business_key": row.business_key,
        "scope_owner": row.scope_owner,
        "owner_domain": row.scope_owner,
        "transport_task_id": row.business_key if row.protocol == "wms-transport" else None,
        "scope_kind": row.scope_kind,
        "scope_id": row.scope_id,
        "exchange_id": str(row.exchange_id),
        "request_record_id": str(row.request_record_id),
        "delivery_snapshot": row.delivery_snapshot,
        "request_sha256": row.frozen_request_sha256,
        "request_body_state": "FULL" if row.frozen_request_wire is not None else "UNAVAILABLE",
        "request_bytes": len(row.frozen_request_wire)
        if row.frozen_request_wire is not None
        else None,
        "status": row.status,
        "delivery_uncertain": row.delivery_uncertain,
        "pause_reason": row.pause_reason,
        "fail_reason": row.fail_reason,
        "replacement_blocked": row.replacement_blocked,
        "attempts": row.attempts,
        "not_received_count": row.not_received_count,
        "dispatch_attempt_count": row.dispatch_attempt_count,
        "last_attempt_at": as_utc(row.last_attempt_at),
        "dispatch_started_at": as_utc(row.dispatch_started_at),
        "terminal_response_at": as_utc(row.terminal_response_at),
        "last_response_record_id": str(row.last_response_record_id)
        if row.last_response_record_id
        else None,
        "terminal_response_record_id": str(row.terminal_response_record_id)
        if row.terminal_response_record_id
        else None,
        "superseded_by_message_id": row.superseded_by_message_id,
        "created_at": as_utc(row.created_at),
        "updated_at": as_utc(row.updated_at),
        "expires_at": as_utc(row.expires_at),
        "observed_at": as_utc(row.created_at),
        "time_basis": "MESSAGE_CREATED_AT",
    }


def _attempt(
    row: ReliableDeliveryAttempt, message: ReliableMessage | None = None
) -> dict[str, Any]:
    return _base("DELIVERY_ATTEMPT", str(row.id), "RELIABLE_DELIVERY_ATTEMPT") | {
        "attempt_id": str(row.id),
        "message_id": row.message_id,
        "lease_id": row.lease_id,
        "exchange_id": str(row.exchange_id),
        "request_record_id": str(row.request_record_id),
        "protocol": row.protocol,
        "operation": row.operation,
        "operation_id": row.operation_id,
        "business_key": row.business_key,
        "owner_domain": message.scope_owner if message else None,
        "transport_task_id": row.business_key if row.protocol == "wms-transport" else None,
        "started_at": as_utc(row.started_at),
        "response_observed_at": as_utc(row.response_observed_at),
        "response_completed_at": as_utc(row.response_completed_at),
        "finished_at": as_utc(row.finished_at),
        "attempt_state": row.attempt_state,
        "response_state": row.response_state,
        "response_verdict": row.response_verdict,
        "failure_kind": row.failure_kind,
        "close_reason": row.close_reason,
        "response_http_status": row.response_http_status,
        "response_record_id": str(row.response_record_id) if row.response_record_id else None,
        "response_wire_present": row.response_wire is not None,
        "late": row.late,
        "revision": row.revision,
        "observed_at": as_utc(row.response_observed_at or row.started_at),
        "time_basis": "RESPONSE_OBSERVED_AT" if row.response_observed_at else "ATTEMPT_STARTED_AT",
    }


def _http(
    row, source_kind: str, fact_kind: str, message: ReliableMessage | None = None
) -> dict[str, Any]:
    return _base("HTTP_EXCHANGE", str(row.id), source_kind) | {
        "protocol": "wms-transport" if source_kind == "TRANSPORT_HTTP_EXCHANGE" else None,
        "interaction_kind": row.interaction_kind,
        "owner_domain": message.scope_owner if message else None,
        "initiator": row.initiator,
        "traffic_source": row.traffic_source,
        "operation_id": str(row.operation_id) if getattr(row, "operation_id", None) else None,
        "operation": getattr(row, "operation", None),
        "transport_task_id": getattr(row, "transport_task_id", None),
        "task_match_state": getattr(row, "task_match_state", None),
        "command_code": None,
        "exchange_id": str(row.id),
        "started_at": as_utc(row.started_at),
        "response_observed_at": as_utc(row.response_observed_at),
        "finished_at": as_utc(row.finished_at),
        "http_method": row.http_method,
        "endpoint_path": row.endpoint_path,
        "peer_endpoint": row.peer_endpoint,
        "trace_id": row.trace_id,
        "request_wire_state": row.request_wire_state,
        "response_wire_state": row.response_wire_state,
        "request_wire_sha256": row.request_wire_sha256,
        "response_wire_sha256": row.response_wire_sha256,
        "request_wire_bytes": row.request_wire_bytes,
        "response_wire_bytes": row.response_wire_bytes,
        "attempt_state": row.attempt_state,
        "failure_kind": row.failure_kind,
        "close_reason": row.close_reason,
        "http_status": row.http_status,
        "protocol_code": row.protocol_code,
        "protocol_verdict": row.protocol_verdict,
        "handling_outcome": row.handling_outcome,
        "reason_code": row.reason_code,
        "reported_result": row.reported_result,
        "message_id": row.message_id,
        "lease_id": row.lease_id,
        "receipt_id": row.receipt_id,
        "replayed_from_id": str(row.replayed_from_id) if row.replayed_from_id else None,
        "source_revision": row.source_revision,
        "observed_at": as_utc(row.response_observed_at or row.finished_at or row.started_at),
        "time_basis": "RESPONSE_OBSERVED_AT" if row.response_observed_at else "HTTP_STARTED_AT",
        "http_source_kind": fact_kind,
    }


def _receipt(row: CallbackReceipt) -> dict[str, Any]:
    return _base("CALLBACK_RECEIPT", str(row.receipt_id), "WMS_CALLBACK_RECEIPT") | {
        "receipt_id": row.receipt_id,
        "receipt_uuid": str(row.id),
        "protocol": row.protocol,
        "operation": row.operation,
        "operation_id": row.operation_id,
        "owner_domain": row.owner_domain,
        "device_code": row.device_code,
        "status_code": row.status_code,
        "active": row.active,
        "raw_digest": row.raw_digest,
        "effective_digest": row.effective_digest,
        "application_ref": row.application_ref,
        "diagnostic": row.diagnostic,
        "reply_sha256": row.reply_sha256,
        "reply_attempt_id": row.reply_attempt_id,
        "created_at": as_utc(row.created_at),
        "observed_at": as_utc(row.created_at),
        "time_basis": "RECEIPT_CREATED_AT",
    }


def _application(row: CallbackReceipt) -> dict[str, Any]:
    return _base(
        "APPLICATION",
        str(row.receipt_id),
        "WMS_CALLBACK_RECEIPT",
    ) | {
        "receipt_id": row.receipt_id,
        "owner_domain": row.owner_domain,
        "operation_id": row.operation_id,
        "application_ref": row.application_ref,
        "diagnostic": row.diagnostic,
        "active": row.active,
        "created_at": as_utc(row.created_at),
        "observed_at": as_utc(row.created_at),
        "time_basis": "RECEIPT_CREATED_AT",
    }


async def _items(
    session: AsyncSession, page_limit: int | None = None, params=None
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    message_statement = select(ReliableMessage).where(
        ReliableMessage.protocol.in_(("wms-decisions", "wms-facts", "wms-transport"))
    )
    attempt_statement = select(ReliableDeliveryAttempt).where(
        ReliableDeliveryAttempt.protocol.in_(("wms-decisions", "wms-facts", "wms-transport"))
    )
    wms_http_statement = select(WmsHttpExchange)
    transport_http_statement = select(TransportHttpExchange)
    receipt_statement = select(CallbackReceipt).where(CallbackReceipt.protocol == "wms-callback")
    if params:
        if params.owner_domain is not None:
            message_statement = message_statement.where(
                ReliableMessage.scope_owner == params.owner_domain
            )
            attempt_statement = attempt_statement.join(
                ReliableMessage, ReliableMessage.id == ReliableDeliveryAttempt.message_id
            ).where(ReliableMessage.scope_owner == params.owner_domain)
            receipt_statement = receipt_statement.where(
                CallbackReceipt.owner_domain == params.owner_domain
            )
        if params.transport_task_id is not None:
            message_statement = message_statement.where(
                ReliableMessage.protocol == "wms-transport",
                ReliableMessage.business_key == params.transport_task_id,
            )
            attempt_statement = attempt_statement.where(
                ReliableDeliveryAttempt.protocol == "wms-transport",
                ReliableDeliveryAttempt.business_key == params.transport_task_id,
            )
            transport_http_statement = transport_http_statement.where(
                TransportHttpExchange.transport_task_id == params.transport_task_id
            )
    if page_limit is not None:
        message_statement = message_statement.order_by(
            ReliableMessage.created_at.desc(), ReliableMessage.id.desc()
        ).limit(page_limit)
        attempt_statement = attempt_statement.order_by(
            ReliableDeliveryAttempt.started_at.desc(), ReliableDeliveryAttempt.id.desc()
        ).limit(page_limit)
        wms_http_statement = wms_http_statement.order_by(
            WmsHttpExchange.started_at.desc(), WmsHttpExchange.id.desc()
        ).limit(page_limit)
        transport_http_statement = transport_http_statement.order_by(
            TransportHttpExchange.started_at.desc(), TransportHttpExchange.id.desc()
        ).limit(page_limit)
        receipt_statement = receipt_statement.order_by(
            CallbackReceipt.created_at.desc(), CallbackReceipt.receipt_id.desc()
        ).limit(page_limit)
    messages = list(await session.scalars(message_statement))
    items.extend(_request(row) for row in messages)
    attempts = list(await session.scalars(attempt_statement))
    message_by_id = {row.id: row for row in messages}
    items.extend(_attempt(row, message_by_id.get(row.message_id)) for row in attempts)
    items.extend(
        _http(row, "WMS_HTTP_EXCHANGE", "WMS_HTTP_EXCHANGE", message_by_id.get(row.message_id))
        for row in await session.scalars(wms_http_statement)
    )
    items.extend(
        _http(
            row,
            "TRANSPORT_HTTP_EXCHANGE",
            "TRANSPORT_HTTP_EXCHANGE",
            message_by_id.get(row.message_id),
        )
        for row in await session.scalars(transport_http_statement)
    )
    receipts = list(await session.scalars(receipt_statement))
    items.extend(_receipt(row) for row in receipts)
    items.extend(
        _application(row)
        for row in receipts
        if row.application_ref is not None or row.diagnostic is not None
    )
    for item in items:
        item["sort_at"] = item.get("observed_at")
        item["visibility_at"] = item.get("created_at") or item.get("observed_at")
    return items


def _filters(params):
    return {
        key: value
        for key in (
            "operation_id",
            "message_id",
            "transport_task_id",
            "receipt_id",
            "exchange_id",
            "owner_domain",
            "interaction_kind",
            "fact_type",
        )
        if (value := getattr(params, key, None)) is not None
    }


def _matches(item, params):
    for key in (
        "operation_id",
        "message_id",
        "transport_task_id",
        "receipt_id",
        "owner_domain",
        "interaction_kind",
    ):
        value = getattr(params, key, None)
        if value is not None and item.get(key) != value:
            return False
    if params.exchange_id and item.get("exchange_id") != params.exchange_id:
        return False
    if params.fact_type and item["fact_type"] != params.fact_type:
        return False
    return True


async def list_interactions(session: AsyncSession, params):
    post_filter = any(
        getattr(params, name, None) is not None
        for name in (
            "owner_domain",
            "operation_id",
            "message_id",
            "transport_task_id",
            "receipt_id",
            "exchange_id",
            "interaction_kind",
            "fact_type",
        )
    )
    page_limit = None if params.cursor or post_filter else params.limit + 1
    rows = [item for item in await _items(session, page_limit, params) if _matches(item, params)]
    return await paginate_items(
        rows, query_kind="wms-interactions.list", filters=_filters(params), params=params
    )


async def get_interaction(session: AsyncSession, interaction_id: str):
    if ":" not in interaction_id:
        return None
    for item in await _items(session):
        if item["fact_id"] == interaction_id:
            return item | {"completeness": {"state": "COMPLETE", "limitations": []}}
    return None


async def operation_history(session: AsyncSession, operation_id: str, params):
    params.operation_id = operation_id
    return await list_interactions(session, params)
