"""Read-only ECS interaction facts with typed identities and redacted bodies."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CallbackReceipt,
    EcsCommand,
    EcsHttpExchange,
    EcsResultEvidence,
    EcsSendEvidence,
)
from app.services.queries.common import as_utc, paginate_items


def _base(fact_type: str, fact_id: str, *, owner_domain=None, device_code=None):
    return {
        "stable_id": f"{fact_type}:{fact_id}",
        "fact_id": f"{fact_type}:{fact_id}",
        "fact_type": fact_type,
        "owner_domain": owner_domain,
        "device_code": device_code,
    }


def _event(row: CallbackReceipt) -> dict[str, Any]:
    envelope = row.event_envelope if isinstance(row.event_envelope, dict) else {}
    context = row.event_context if isinstance(row.event_context, dict) else None
    return _base(
        "EVENT", str(row.receipt_id), owner_domain=row.owner_domain, device_code=row.device_code
    ) | {
        "receipt_id": row.receipt_id,
        "receipt_uuid": str(row.id),
        "operation": row.operation,
        "operation_id": row.operation_id,
        "protocol": row.protocol,
        "status_code": row.status_code,
        "event_type": envelope.get("event_type"),
        "event_timestamp": envelope.get("timestamp") or envelope.get("event_timestamp"),
        "event_context": context,
        "raw_digest": row.raw_digest,
        "effective_digest": row.effective_digest,
        "compare_mode": row.compare_mode,
        "active": row.active,
        "reply_sha256": row.reply_sha256,
        "reply_attempt_id": row.reply_attempt_id,
        "application_ref": row.application_ref,
        "created_at": as_utc(row.created_at),
        "observed_at": as_utc(row.created_at),
        "time_basis": "RECEIPT_CREATED_AT",
    }


def _command(row: EcsCommand) -> dict[str, Any]:
    return _base(
        "COMMAND", row.command_code, owner_domain=row.owner_domain, device_code=row.device_code
    ) | {
        "command_code": row.command_code,
        "command_uuid": str(row.id),
        "task_type": row.task_type,
        "target": row.target,
        "call_key_digest": row.call_key_digest,
        "request_sha256": row.request_sha256,
        "route": row.route,
        "delivery_snapshot": row.delivery_snapshot,
        "created_at": as_utc(row.created_at),
        "expires_at": as_utc(row.expires_at),
        "dispatch_started_at": as_utc(row.dispatch_started_at),
        "status": row.status,
        "delivery_status": row.delivery_status,
        "hold_reason": row.hold_reason,
        "blocked": row.blocked,
        "needs_reconciliation": row.needs_reconciliation,
        "source_event_receipt_id": row.source_event_receipt_id,
        "trigger_command_code": row.trigger_command_code,
        "trigger_result_id": row.trigger_result_id,
        "applied_result_id": row.applied_result_id,
        "ack_record_id": str(row.ack_record_id) if row.ack_record_id else None,
        "observed_at": as_utc(row.created_at),
        "time_basis": "COMMAND_CREATED_AT",
    }


def _send(row: EcsSendEvidence, command: EcsCommand | None = None) -> dict[str, Any]:
    ident = f"{row.command_code}|{row.lease_id}|{row.attempt_revision}"
    return _base(
        "SEND_EVIDENCE",
        ident,
        owner_domain=command.owner_domain if command else None,
        device_code=command.device_code if command else None,
    ) | {
        "command_code": row.command_code,
        "lease_id": row.lease_id,
        "attempt_revision": row.attempt_revision,
        "outcome": row.outcome,
        "occurred_at": as_utc(row.occurred_at),
        "observation_id": str(row.observation_id) if row.observation_id else None,
        "http_status": row.http_status,
        "response_present": row.response_wire is not None,
        "late": row.late,
        "observed_at": as_utc(row.occurred_at),
        "time_basis": "SEND_EVIDENCE_OCCURRED_AT" if row.occurred_at else "UNKNOWN",
    }


def _result(row: EcsResultEvidence, command: EcsCommand | None = None) -> dict[str, Any]:
    payload = row.effective_payload if isinstance(row.effective_payload, dict) else {}
    result = (
        payload.get("result") if isinstance(payload.get("result"), dict) else payload.get("result")
    )
    state = result.get("state") if isinstance(result, dict) else result
    return _base(
        "RESULT_EVIDENCE",
        f"{row.command_code}|{row.semantic_digest}",
        owner_domain=command.owner_domain if command else None,
        device_code=command.device_code if command else None,
    ) | {
        "command_code": row.command_code,
        "semantic_digest": row.semantic_digest,
        "result_state": state if isinstance(state, str) else None,
        "applied": row.applied,
        "http_status": row.http_status,
        "response_sha256": row.response_sha256,
        "attempt_id": row.attempt_id,
        "receipt_id": row.receipt_id,
        "occurred_at": as_utc(row.occurred_at),
        "observed_at": as_utc(row.occurred_at),
        "time_basis": "RESULT_EVIDENCE_OCCURRED_AT" if row.occurred_at else "UNKNOWN",
    }


def _http(row: EcsHttpExchange, command: EcsCommand | None = None) -> dict[str, Any]:
    return _base(
        "HTTP_EXCHANGE",
        str(row.id),
        owner_domain=command.owner_domain if command else None,
        device_code=row.device_code,
    ) | {
        "exchange_id": str(row.id),
        "initiator": row.initiator,
        "traffic_source": row.traffic_source,
        "interaction_kind": row.interaction_kind,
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
        "command_code": row.command_code,
        "task_type": row.task_type,
        "event_type": row.event_type,
        "message_id": row.message_id,
        "lease_id": row.lease_id,
        "receipt_id": row.receipt_id,
        "replayed_from_id": str(row.replayed_from_id) if row.replayed_from_id else None,
        "source_revision": row.source_revision,
        "observed_at": as_utc(row.response_observed_at or row.finished_at or row.started_at),
        "time_basis": "HTTP_RESPONSE_OBSERVED_AT"
        if row.response_observed_at
        else "HTTP_STARTED_AT",
    }


async def _items(
    session: AsyncSession, page_limit: int | None = None, params=None
) -> list[dict[str, Any]]:
    rows = []
    event_statement = select(CallbackReceipt).where(CallbackReceipt.operation == "ecs.event")
    command_statement = select(EcsCommand)
    send_statement = select(EcsSendEvidence)
    result_statement = select(EcsResultEvidence)
    http_statement = select(EcsHttpExchange)
    if params and (params.device_code is not None or params.owner_domain is not None):
        command_filters = []
        if params.device_code is not None:
            event_statement = event_statement.where(
                CallbackReceipt.device_code == params.device_code
            )
            command_filters.append(EcsCommand.device_code == params.device_code)
            http_statement = http_statement.where(EcsHttpExchange.device_code == params.device_code)
        if params.owner_domain is not None:
            event_statement = event_statement.where(
                CallbackReceipt.owner_domain == params.owner_domain
            )
            command_filters.append(EcsCommand.owner_domain == params.owner_domain)
        command_statement = command_statement.where(*command_filters)
        send_statement = send_statement.join(
            EcsCommand, EcsCommand.command_code == EcsSendEvidence.command_code
        ).where(*command_filters)
        result_statement = result_statement.join(
            EcsCommand, EcsCommand.command_code == EcsResultEvidence.command_code
        ).where(*command_filters)
    if page_limit is not None:
        event_statement = event_statement.order_by(CallbackReceipt.created_at.desc()).limit(
            page_limit
        )
        command_statement = command_statement.order_by(EcsCommand.created_at.desc()).limit(
            page_limit
        )
        send_statement = send_statement.order_by(EcsSendEvidence.occurred_at.desc()).limit(
            page_limit
        )
        result_statement = result_statement.order_by(EcsResultEvidence.occurred_at.desc()).limit(
            page_limit
        )
        http_statement = http_statement.order_by(EcsHttpExchange.started_at.desc()).limit(
            page_limit
        )
    commands = {row.command_code: row for row in await session.scalars(command_statement)}
    rows.extend(_event(row) for row in await session.scalars(event_statement))
    rows.extend(_command(row) for row in commands.values())
    rows.extend(
        _send(row, commands.get(row.command_code)) for row in await session.scalars(send_statement)
    )
    rows.extend(
        _result(row, commands.get(row.command_code))
        for row in await session.scalars(result_statement)
    )
    rows.extend(
        _http(row, commands.get(row.command_code))
        for row in await session.scalars(http_statement)
    )
    for row in rows:
        row["sort_at"] = row.get("observed_at")
        row["visibility_at"] = row.get("created_at") or row.get("observed_at")
    return rows


def _filters(params) -> dict[str, Any]:
    return {
        key: value
        for key in (
            "device_code",
            "owner_domain",
            "interaction_kind",
            "event_type",
            "result_state",
            "command_code",
            "receipt_id",
            "exchange_id",
        )
        if (value := getattr(params, key, None)) is not None
    }


def _matches(item: dict[str, Any], params) -> bool:
    for key in ("device_code", "owner_domain", "interaction_kind", "event_type", "command_code"):
        value = getattr(params, key, None)
        if value is not None and item.get(key) != value:
            return False
    if params.fact_type and item["fact_type"] != params.fact_type:
        return False
    if params.receipt_id is not None and item.get("receipt_id") != params.receipt_id:
        return False
    if params.exchange_id is not None and item.get("exchange_id") != params.exchange_id:
        return False
    if params.result_state is not None and item.get("result_state") != params.result_state:
        return False
    return True


async def list_interactions(session: AsyncSession, params):
    post_filter = any(
        getattr(params, name, None) is not None
        for name in (
            "owner_domain",
            "interaction_kind",
            "event_type",
            "result_state",
            "command_code",
            "receipt_id",
            "exchange_id",
            "fact_type",
        )
    )
    page_limit = None if params.cursor or post_filter else params.limit + 1
    rows = [row for row in await _items(session, page_limit, params) if _matches(row, params)]
    return await paginate_items(
        rows, query_kind="device-interactions.list", filters=_filters(params), params=params
    )


async def get_interaction(session: AsyncSession, interaction_id: str) -> dict[str, Any] | None:
    if ":" not in interaction_id:
        return None
    fact_type, value = interaction_id.split(":", 1)
    items = await _items(session)
    for item in items:
        if item["fact_id"] == interaction_id:
            return item | {"completeness": {"state": "COMPLETE", "limitations": []}}
    return None


async def list_device_interactions(session: AsyncSession, device_code: str, params):
    params.device_code = device_code
    return await list_interactions(session, params)
