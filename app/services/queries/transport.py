"""Fact-preserving TransportTask queries."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.rack_dispatch.models import RackAction
from app.models import (
    CallbackReceipt,
    ReliableDeliveryAttempt,
    ReliableMessage,
    TransportHttpExchange,
    TransportTask,
)
from app.services.queries.common import as_utc, paginate_items


def _lifecycle(actions: list[RackAction], task: TransportTask | None = None) -> dict[str, Any]:
    if not actions:
        return {"relation": "NOT_RECORDED", "type": "UNKNOWN"}
    if len(actions) != 1:
        return {"relation": "AMBIGUOUS", "type": "UNKNOWN", "action_count": len(actions)}
    action = actions[0]
    kinds = {"ENTER": "ENTRY", "ROTATE": "ROTATION", "DEPART": "DEPARTURE"}
    lifecycle = kinds.get(action.kind)
    if lifecycle is None:
        return {"relation": "NOT_RECORDED", "type": "UNKNOWN"}

    action_target = getattr(action, "target", None)
    action_source = getattr(action, "source", None)
    target = action_target if isinstance(action_target, dict) else None
    source = action_source if isinstance(action_source, dict) else None
    task_frozen = getattr(task, "frozen", None) if task is not None else None
    frozen = task_frozen if isinstance(task_frozen, dict) else None
    rack_id = next(
        (
            value.get("rack_id")
            for value in (target, source, frozen)
            if isinstance(value, dict) and value.get("rack_id")
        ),
        None,
    )
    return {
        "relation": "MATCHED",
        "type": lifecycle,
        "rack_id": rack_id,
        "source": source or (frozen or {}).get("source"),
        "target": target or (frozen or {}).get("target"),
        "actual_position": getattr(action, "actual_position", None),
        "position_observation": getattr(action, "position_observation", None),
        "acceptance_basis": getattr(action, "acceptance_basis", None),
        "accepted_at_ms": getattr(action, "accepted_at_ms", None),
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
            and _lifecycle(by_task.get(task.transport_task_id, []), task).get("type")
            == params.rack_lifecycle_type
        ]
    items = []
    for task in tasks:
        item = _summary(task, _lifecycle(by_task.get(task.transport_task_id, []), task))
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
    lifecycle = _lifecycle(actions, task)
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


def _from_epoch_ms(value: Any) -> datetime | None:
    if not isinstance(value, int):
        return None
    return datetime.fromtimestamp(value / 1000, UTC)


async def history(session: AsyncSession, transport_task_id: str, params):
    task = await session.scalar(
        select(TransportTask).where(TransportTask.transport_task_id == transport_task_id)
    )
    if task is None:
        return None

    items: list[dict[str, Any]] = []

    def append_event(
        *,
        stable_id: str,
        event_type: str,
        occurred_at,
        recorded_at,
        time_basis: str,
        source_kind: str,
        source_id: str,
        state: dict[str, Any],
        revision: int | None = None,
    ):
        source = {"kind": source_kind, "id": source_id}
        if revision is not None:
            source["revision"] = revision
        items.append(
            {
                "stable_id": stable_id,
                "evidence_id": stable_id,
                "event_type": event_type,
                "occurred_at": as_utc(occurred_at),
                "recorded_at": as_utc(recorded_at),
                "time_basis": time_basis,
                "source": source,
                "transport_task_id": task.transport_task_id,
                "state": state,
                "evidence_refs": [],
            }
        )

    append_event(
        stable_id=f"task:{task.transport_task_id}",
        event_type="TASK_REGISTERED",
        occurred_at=task.created_at,
        recorded_at=task.created_at,
        time_basis="TASK_CREATED_AT",
        source_kind="TRANSPORT_TASK",
        source_id=task.transport_task_id,
        state={"outcome": task.outcome_status},
    )

    acceptance = task.submission_acceptance
    if isinstance(acceptance, dict):
        accepted_at = _from_epoch_ms(acceptance.get("accepted_at"))
        if accepted_at is not None:
            recorded_at = _from_epoch_ms(acceptance.get("saved_at")) or accepted_at
            append_event(
                stable_id=f"acceptance:{task.transport_task_id}",
                event_type="SUBMISSION_ACCEPTANCE_RECORDED",
                occurred_at=accepted_at,
                recorded_at=recorded_at,
                time_basis="SUBMISSION_ACCEPTED_AT",
                source_kind="TRANSPORT_TASK",
                source_id=task.transport_task_id,
                state={"response_code": acceptance.get("response_code")},
            )

    attempts = list(
        await session.scalars(
            select(ReliableDeliveryAttempt).where(
                ReliableDeliveryAttempt.operation_id == task.operation_id
            )
        )
    )
    for attempt in attempts:
        if attempt.started_at:
            append_event(
                stable_id=f"attempt:{attempt.id}:started",
                event_type="DELIVERY_ATTEMPT_STARTED",
                occurred_at=attempt.started_at,
                recorded_at=attempt.started_at,
                time_basis="ATTEMPT_STARTED_AT",
                source_kind="RELIABLE_DELIVERY_ATTEMPT",
                source_id=str(attempt.id),
                state={"attempt_state": attempt.attempt_state},
            )
        if attempt.finished_at:
            append_event(
                stable_id=f"attempt:{attempt.id}:finished",
                event_type="DELIVERY_ATTEMPT_FINISHED",
                occurred_at=attempt.finished_at,
                recorded_at=attempt.finished_at,
                time_basis="ATTEMPT_FINISHED_AT",
                source_kind="RELIABLE_DELIVERY_ATTEMPT",
                source_id=str(attempt.id),
                state={"attempt_state": attempt.attempt_state},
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
        event_type = {
            "RESULT_CALLBACK": "RESULT_CALLBACK_RECEIVED",
            "POSITION_CALLBACK": "POSITION_CALLBACK_RECEIVED",
        }.get(
            exchange.interaction_kind,
            "HTTP_RESPONSE_OBSERVED" if exchange.response_observed_at else "SUBMISSION_RECONCILED",
        )
        append_event(
            stable_id=f"exchange:{exchange.id}",
            event_type=event_type,
            occurred_at=occurred,
            recorded_at=exchange.finished_at or exchange.started_at,
            time_basis="HTTP_RESPONSE_OBSERVED_AT"
            if exchange.response_observed_at
            else "HTTP_STARTED_AT",
            source_kind="TRANSPORT_HTTP_EXCHANGE",
            source_id=str(exchange.id),
            state={
                "http_status": exchange.http_status,
                "protocol": exchange.protocol_verdict,
            },
        )

    receipt_ids = {
        receipt_id
        for receipt_id in (
            task.pending_result_receipt_id,
            task.applied_result_receipt_id,
            task.applied_trigger_receipt_id,
            (task.position_observation or {}).get("arrival_receipt_id")
            if isinstance(task.position_observation, dict)
            else None,
        )
        if receipt_id is not None
    }
    receipts = {}
    if receipt_ids:
        receipts = {
            row.receipt_id: row
            for row in await session.scalars(
                select(CallbackReceipt).where(CallbackReceipt.receipt_id.in_(receipt_ids))
            )
        }

    pending_receipt = receipts.get(task.pending_result_receipt_id)
    if task.pending_outcome is not None and pending_receipt is not None:
        append_event(
            stable_id=f"outcome:{pending_receipt.receipt_id}:recorded",
            event_type="OUTCOME_RECORDED",
            occurred_at=pending_receipt.created_at,
            recorded_at=pending_receipt.created_at,
            time_basis="CALLBACK_RECEIVED_AT",
            source_kind="CALLBACK_RECEIPT",
            source_id=str(pending_receipt.receipt_id),
            state={"revision": (task.pending_outcome or {}).get("revision")},
        )

    applied_receipt = receipts.get(task.applied_result_receipt_id)
    if task.applied_outcome is not None and applied_receipt is not None:
        append_event(
            stable_id=f"outcome:{applied_receipt.receipt_id}:applied",
            event_type="OUTCOME_APPLIED",
            occurred_at=applied_receipt.created_at,
            recorded_at=applied_receipt.created_at,
            time_basis="CALLBACK_RECEIVED_AT",
            source_kind="CALLBACK_RECEIPT",
            source_id=str(applied_receipt.receipt_id),
            state={"revision": task.applied_outcome_revision},
        )

    observation = task.position_observation
    observation_receipt = receipts.get(
        observation.get("arrival_receipt_id") if isinstance(observation, dict) else None
    )
    if observation is not None and observation_receipt is not None:
        append_event(
            stable_id=f"position:{observation_receipt.receipt_id}",
            event_type="POSITION_OBSERVATION_RECORDED",
            occurred_at=observation_receipt.created_at,
            recorded_at=observation_receipt.created_at,
            time_basis="CALLBACK_RECEIVED_AT",
            source_kind="CALLBACK_RECEIPT",
            source_id=str(observation_receipt.receipt_id),
            state={"observation": observation},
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
