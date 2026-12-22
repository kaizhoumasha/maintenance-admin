"""Fact-preserving TransportTask queries."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.rack_dispatch.models import RackAction
from app.models import (
    ReliableDeliveryAttempt,
    ReliableMessage,
    TransportHttpExchange,
    TransportTask,
)
from app.services.queries.common import as_utc, paginate_items


def _lifecycle(actions: list[RackAction]) -> dict[str, Any]:
    if not actions:
        return {"relation": "NOT_RECORDED", "type": "UNKNOWN"}
    if len(actions) != 1:
        return {"relation": "AMBIGUOUS", "type": "UNKNOWN", "action_count": len(actions)}
    action = actions[0]
    kinds = {"ENTER": "ENTRY", "ROTATE": "ROTATION", "DEPART": "DEPARTURE"}
    lifecycle = kinds.get(action.kind)
    if lifecycle is None:
        return {"relation": "NOT_RECORDED", "type": "UNKNOWN"}
    return {
        "relation": "MATCHED",
        "type": lifecycle,
        "rack_id": (action.target or {}).get("rack_id")
        if isinstance(action.target, dict)
        else None,
        "dispatch_job_id": action.job_id,
        "dispatch_action_id": action.id,
        "dispatch_action_kind": action.kind,
        "action_phase": action.phase,
        "action_ordinal": action.ordinal,
    }


def _summary(task: TransportTask, lifecycle: dict[str, Any]) -> dict[str, Any]:
    return {
        "stable_id": task.transport_task_id,
        "transport_task_id": task.transport_task_id,
        "client_request_id": task.client_request_id,
        "operation_id": task.operation_id,
        "kind": task.kind,
        "workline_id": task.workline_id,
        "station_id": task.station_id,
        "owner_domain": task.owner_domain,
        "created_at": as_utc(task.created_at),
        "cycle_id": task.cycle_id,
        "rack_lifecycle_type": lifecycle.get("type") if task.kind.startswith("RACK_") else None,
        "outcome_state": task.outcome_status,
        "pending_outcome": task.pending_outcome is not None,
        "applied_outcome_revision": task.applied_outcome_revision,
        "time_basis": "TASK_CREATED_AT",
    }


def _filters(params) -> dict[str, Any]:
    return {
        key: value
        for key in (
            "workline_id",
            "owner_domain",
            "kind",
            "state",
            "cycle_id",
            "rack_lifecycle_type",
        )
        if (value := getattr(params, key, None)) is not None
    }


async def list_transports(session: AsyncSession, params):
    statement = select(TransportTask)
    if params.workline_id is not None:
        statement = statement.where(TransportTask.workline_id == params.workline_id)
    if params.owner_domain is not None:
        statement = statement.where(TransportTask.owner_domain == params.owner_domain)
    if params.kind is not None:
        statement = statement.where(TransportTask.kind == params.kind)
    if params.cycle_id is not None:
        statement = statement.where(TransportTask.cycle_id == params.cycle_id)
    if params.state is not None:
        statement = statement.where(TransportTask.outcome_status == params.state)
    if params.cursor or params.rack_lifecycle_type is not None:
        tasks_limit = None
    else:
        tasks_limit = params.limit + 1
    statement = statement.order_by(
        TransportTask.created_at.desc(), TransportTask.transport_task_id.desc()
    )
    if tasks_limit is not None:
        statement = statement.limit(tasks_limit)
    rows = await session.scalars(statement)
    tasks = list(rows)
    actions = (
        list(
            await session.scalars(
                select(RackAction).where(
                    RackAction.transport_task_id.in_([task.transport_task_id for task in tasks])
                )
            )
        )
        if tasks
        else []
    )
    by_task: dict[str, list[RackAction]] = {}
    for action in actions:
        by_task.setdefault(action.transport_task_id, []).append(action)
    if params.rack_lifecycle_type is not None:
        tasks = [
            task
            for task in tasks
            if task.kind.startswith("RACK_")
            and _lifecycle(by_task.get(task.transport_task_id, [])).get("type")
            == params.rack_lifecycle_type
        ]
    items = []
    for task in tasks:
        item = _summary(task, _lifecycle(by_task.get(task.transport_task_id, [])))
        item["sort_at"] = as_utc(task.created_at)
        item["visibility_at"] = as_utc(task.created_at)
        items.append(item)
    return await paginate_items(
        items, query_kind="transport.list", filters=_filters(params), params=params
    )


async def get_transport(session: AsyncSession, transport_task_id: str) -> dict[str, Any] | None:
    task = await session.scalar(
        select(TransportTask).where(TransportTask.transport_task_id == transport_task_id)
    )
    if task is None:
        return None
    actions = list(
        await session.scalars(
            select(RackAction).where(RackAction.transport_task_id == transport_task_id)
        )
    )
    message = await session.scalar(
        select(ReliableMessage).where(ReliableMessage.operation_id == task.operation_id)
    )
    attempts = list(
        await session.scalars(
            select(ReliableDeliveryAttempt)
            .where(ReliableDeliveryAttempt.operation_id == task.operation_id)
            .order_by(ReliableDeliveryAttempt.started_at.desc())
        )
    )
    exchange = await session.scalar(
        select(TransportHttpExchange)
        .where(TransportHttpExchange.transport_task_id == transport_task_id)
        .order_by(TransportHttpExchange.started_at.desc())
    )
    lifecycle = _lifecycle(actions)
    response = None
    if exchange is not None:
        response = {
            "state": exchange.protocol_verdict or exchange.attempt_state or "UNKNOWN",
            "http_status": exchange.http_status,
            "protocol_code": exchange.protocol_code,
            "exchange_id": str(exchange.id),
            "recorded_at": as_utc(exchange.response_observed_at or exchange.finished_at),
        }
    elif attempts and attempts[0].response_http_status is not None:
        response = {
            "state": attempts[0].response_verdict or "OBSERVED",
            "http_status": attempts[0].response_http_status,
            "recorded_at": as_utc(attempts[0].response_observed_at or attempts[0].finished_at),
        }
    return {
        **_summary(task, lifecycle),
        "rack_lifecycle": lifecycle,
        "submission": {
            "state": "ACCEPTED" if task.submission_acceptance else "RECORDED",
            "exchange_id": str(task.submission_exchange_id)
            if task.submission_exchange_id
            else None,
            "acceptance_request_record_id": str(task.acceptance_request_record_id)
            if task.acceptance_request_record_id
            else None,
            "acceptance_response_record_id": str(task.acceptance_response_record_id)
            if task.acceptance_response_record_id
            else None,
            "delivery_state": message.status if message else None,
            "delivery_uncertain": message.delivery_uncertain if message else None,
            "attempt_count": len(attempts),
            "response": response,
        },
        "outcome": {
            "state": task.outcome_status,
            "pending": task.pending_outcome is not None,
            "pending_revision": (task.pending_outcome or {}).get("revision")
            if isinstance(task.pending_outcome, dict)
            else None,
            "applied_revision": task.applied_outcome_revision,
            "applied_result_receipt_id": task.applied_result_receipt_id,
            "applied_trigger_receipt_id": task.applied_trigger_receipt_id,
            "position_observation": task.position_observation,
            "member_facts": task.member_positions,
        },
        "closure": {
            "state": "CLOSED"
            if task.outcome_status in {"CLOSED", "COMPLETED", "SUCCEEDED", "FAILED", "CANCELLED"}
            else "UNDETERMINED",
            "reason": None,
            "basis": {},
        },
        "evidence_refs": [],
    }


async def history(session: AsyncSession, transport_task_id: str, params):
    task = await session.scalar(
        select(TransportTask).where(TransportTask.transport_task_id == transport_task_id)
    )
    if task is None:
        return None
    items: list[dict[str, Any]] = [
        {
            "stable_id": f"task:{task.transport_task_id}",
            "evidence_id": f"task:{task.transport_task_id}",
            "event_type": "TASK_REGISTERED",
            "occurred_at": as_utc(task.created_at),
            "recorded_at": as_utc(task.created_at),
            "time_basis": "TASK_CREATED_AT",
            "source": {"kind": "TRANSPORT_TASK", "id": task.transport_task_id},
            "transport_task_id": task.transport_task_id,
            "state": {"outcome": task.outcome_status},
            "evidence_refs": [],
        }
    ]
    attempts = list(
        await session.scalars(
            select(ReliableDeliveryAttempt).where(
                ReliableDeliveryAttempt.operation_id == task.operation_id
            )
        )
    )
    for attempt in attempts:
        if attempt.started_at:
            items.append(
                {
                    "stable_id": f"attempt:{attempt.id}:started",
                    "evidence_id": f"attempt:{attempt.id}:started",
                    "event_type": "DELIVERY_ATTEMPT_STARTED",
                    "occurred_at": as_utc(attempt.started_at),
                    "recorded_at": as_utc(attempt.started_at),
                    "time_basis": "ATTEMPT_STARTED_AT",
                    "source": {"kind": "RELIABLE_DELIVERY_ATTEMPT", "id": str(attempt.id)},
                    "transport_task_id": task.transport_task_id,
                    "state": {"attempt_state": attempt.attempt_state},
                    "evidence_refs": [],
                }
            )
        if attempt.finished_at:
            items.append(
                {
                    "stable_id": f"attempt:{attempt.id}:finished",
                    "evidence_id": f"attempt:{attempt.id}:finished",
                    "event_type": "DELIVERY_ATTEMPT_FINISHED",
                    "occurred_at": as_utc(attempt.finished_at),
                    "recorded_at": as_utc(attempt.finished_at),
                    "time_basis": "ATTEMPT_FINISHED_AT",
                    "source": {"kind": "RELIABLE_DELIVERY_ATTEMPT", "id": str(attempt.id)},
                    "transport_task_id": task.transport_task_id,
                    "state": {"attempt_state": attempt.attempt_state},
                    "evidence_refs": [],
                }
            )
    exchanges = list(
        await session.scalars(
            select(TransportHttpExchange).where(
                TransportHttpExchange.transport_task_id == transport_task_id
            )
        )
    )
    for exchange in exchanges:
        occurred = exchange.response_observed_at or exchange.finished_at or exchange.started_at
        items.append(
            {
                "stable_id": f"exchange:{exchange.id}",
                "evidence_id": f"exchange:{exchange.id}",
                "event_type": "HTTP_RESPONSE_OBSERVED"
                if exchange.response_observed_at
                else "SUBMISSION_RECONCILED",
                "occurred_at": as_utc(occurred),
                "recorded_at": as_utc(exchange.finished_at or exchange.started_at),
                "time_basis": "HTTP_RESPONSE_OBSERVED_AT"
                if exchange.response_observed_at
                else "HTTP_STARTED_AT",
                "source": {"kind": "TRANSPORT_HTTP_EXCHANGE", "id": str(exchange.id)},
                "transport_task_id": transport_task_id,
                "state": {
                    "http_status": exchange.http_status,
                    "protocol": exchange.protocol_verdict,
                },
                "evidence_refs": [],
            }
        )
    for item in items:
        item["sort_at"] = item["occurred_at"]
        item["visibility_at"] = item["recorded_at"]
    return await paginate_items(
        items,
        query_kind="transport.history",
        filters={"transport_task_id": transport_task_id},
        params=params,
    )
