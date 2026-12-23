"""Fact-preserving BinRoller queries; the four source tables remain distinct."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.bin_roller.models import (
    BinPassage,
    BinReturn,
    FaceWork,
    WorklineState,
)
from app.models import CallbackReceipt
from app.services.queries.common import as_utc, paginate_items


def _common(row, fact_type: str) -> dict[str, Any]:
    return {
        "stable_id": f"{fact_type}:{row.id}",
        "fact_id": str(row.id),
        "fact_type": fact_type,
        "owner_domain": row.owner_domain,
        "work_line_id": row.work_line_id,
        "scope_id": getattr(row, "scope_id", None),
        "revision": row.revision,
        "created_at": as_utc(getattr(row, "created_at", None)),
        "updated_at": as_utc(getattr(row, "updated_at", None)),
        "closed_at": as_utc(getattr(row, "closed_at", None)),
        "close_reason": getattr(row, "close_reason", None),
        "time_basis": "ROW_UPDATED_AT",
    }


def _passage(row: BinPassage) -> dict[str, Any]:
    return _common(row, "BIN_PASSAGE") | {
        "scope_kind": row.scope_kind,
        "bin_code": row.bin_code,
        "scan1_event_id": row.scan1_event_id,
        "scan1_visit_key": row.scan1_visit_key,
        "scan2_event_id": row.scan2_event_id,
        "scan2_visit_key": row.scan2_visit_key,
        "scan1_command_code": row.scan1_command_code,
        "scan1_consumed_result_id": row.scan1_consumed_result_id,
        "production_record_id": row.production_record_id,
        "release_command_code": row.release_command_code,
        "release_consumed_result_id": row.release_consumed_result_id,
    }


def _face(row: FaceWork) -> dict[str, Any]:
    return _common(row, "FACE_WORK") | {
        "purpose": row.purpose,
        "plan_revision": row.plan_revision,
        "change_id": row.change_id,
        "rack_id": row.rack_id,
        "rack_face": row.rack_face,
        "rack_job_id": row.rack_job_id,
        "preparation_action_id": row.preparation_action_id,
        "demand_state": row.demand_state,
        "phase": row.phase,
        "feed_operation_id": row.feed_operation_id,
        "feed_message_id": row.feed_message_id,
        "feed_cursor": row.feed_cursor,
        "window_id": row.window_id,
        "window_kind": row.window_kind,
        "step_id": row.step_id,
        "return_operation_id": row.return_operation_id,
        "return_message_id": row.return_message_id,
        "current_client_request_id": row.current_client_request_id,
        "current_transport_task_id": row.current_transport_task_id,
        "consumed_outcome_revision": row.consumed_outcome_revision,
        "review_reason": row.review_reason,
    }


def _return(row: BinReturn) -> dict[str, Any]:
    return _common(row, "BIN_RETURN") | {
        "bin_code": row.bin_code,
        "scan3_event_id": row.scan3_event_id,
        "scan3_visit_key": row.scan3_visit_key,
        "scan3_command_code": row.scan3_command_code,
        "scan3_consumed_result_id": row.scan3_consumed_result_id,
        "first_scan4_event_id": row.first_scan4_event_id,
        "first_scan4_received_at": as_utc(row.first_scan4_received_at),
        "fifo_visit_key": row.fifo_visit_key,
        "scan4_event_id": row.scan4_event_id,
        "scan4_visit_key": row.scan4_visit_key,
        "scan4_command_code": row.scan4_command_code,
        "scan4_consumed_result_id": row.scan4_consumed_result_id,
        "is_current": row.is_current,
        "return_state": row.return_state,
        "selected_face_work_id": row.selected_face_work_id,
        "selected_step_id": row.selected_step_id,
        "transport_task_id": row.transport_task_id,
        "client_request_id": row.client_request_id,
        "caller": row.caller,
        "consumed_outcome_revision": row.consumed_outcome_revision,
    }


def _state(row: WorklineState) -> dict[str, Any]:
    return {
        "stable_id": f"WORKLINE_STATE:{row.owner_domain}:{row.work_line_id}",
        "fact_id": f"{row.owner_domain}:{row.work_line_id}",
        "fact_type": "WORKLINE_STATE",
        "owner_domain": row.owner_domain,
        "work_line_id": row.work_line_id,
        "line_run_id": row.line_run_id,
        "revision": row.revision,
        "updated_at": as_utc(row.updated_at),
        "drain_phase": row.drain_phase,
        "drain_operation_id": row.drain_operation_id,
        "drain_message_id": row.drain_message_id,
        "drain_retry_at": as_utc(row.drain_retry_at),
        "candidate_cursor": row.candidate_cursor,
        "drain_review_reason": row.drain_review_reason,
        "time_basis": "ROW_UPDATED_AT",
    }


def _filters(params) -> dict[str, Any]:
    return {
        key: value
        for key in (
            "owner_domain",
            "workline_id",
            "scope_id",
            "scope_kind",
            "bin_code",
            "fact_type",
            "purpose",
            "phase",
            "return_state",
            "open_only",
        )
        if (value := getattr(params, key, None)) not in (None, False)
    }


def _workline_id(params) -> int | None:
    if params.workline_id is None:
        return None
    try:
        return int(params.workline_id)
    except (TypeError, ValueError):
        from app.core.errors import AppError, ErrorCode

        raise AppError(ErrorCode.INVALID_REQUEST, "workline_id 必须是整数") from None


async def _scope_rows(session: AsyncSession, params, *, page_limit: int | None = None):
    workline_id = _workline_id(params)
    statements = [select(BinPassage), select(FaceWork), select(BinReturn)]
    rows: list[dict[str, Any]] = []
    for statement, mapper in (
        (statements[0], _passage),
        (statements[1], _face),
        (statements[2], _return),
    ):
        model = statement.column_descriptions[0]["type"]
        if params.owner_domain is not None:
            statement = statement.where(model.owner_domain == params.owner_domain)
        if workline_id is not None:
            statement = statement.where(model.work_line_id == workline_id)
        if params.scope_id is not None:
            statement = statement.where(model.scope_id == params.scope_id)
        if params.open_only:
            statement = statement.where(model.closed_at.is_(None))
        if page_limit is not None:
            statement = statement.order_by(model.updated_at.desc(), model.id.desc()).limit(
                page_limit
            )
        values = list(await session.scalars(statement))
        rows.extend(mapper(value) for value in values)
    return rows


async def list_scopes(session: AsyncSession, params):
    post_filters = (
        params.scope_kind,
        params.bin_code,
        params.fact_type,
        params.purpose,
        params.phase,
        params.return_state,
    )
    page_limit = None if params.cursor or any(post_filters) else params.limit + 1
    rows = await _scope_rows(session, params, page_limit=page_limit)
    if params.scope_kind:
        rows = [row for row in rows if row.get("scope_kind") == params.scope_kind]
    if params.bin_code:
        rows = [row for row in rows if row.get("bin_code") == params.bin_code]
    if params.fact_type:
        rows = [row for row in rows if row["fact_type"] == params.fact_type]
    if params.purpose:
        rows = [row for row in rows if row.get("purpose") == params.purpose]
    if params.phase:
        rows = [row for row in rows if row.get("phase") == params.phase]
    if params.return_state:
        rows = [row for row in rows if row.get("return_state") == params.return_state]
    for row in rows:
        row["sort_at"] = row.get("updated_at") or row.get("created_at")
        row["visibility_at"] = row.get("created_at")
    return await paginate_items(
        rows, query_kind="bin-roller.scopes", filters=_filters(params), params=params
    )


async def get_scope(session: AsyncSession, scope_id: str, params):
    params.scope_id = scope_id
    rows = await _scope_rows(session, params)
    if not rows:
        return None
    return {
        "scope_id": scope_id,
        "owner_domain": params.owner_domain,
        "work_line_id": int(params.workline_id),
        "facts": sorted(
            rows,
            key=lambda row: (row.get("updated_at") or row["created_at"], row["stable_id"]),
            reverse=True,
        ),
        "completeness": {"state": "COMPLETE", "limitations": []},
    }


async def scope_exists(session: AsyncSession, scope_id: str, params) -> bool:
    workline_id = _workline_id(params)
    for model in (BinPassage, FaceWork, BinReturn):
        statement = select(
            exists().where(
                model.scope_id == scope_id,
                model.owner_domain == params.owner_domain,
                model.work_line_id == workline_id,
            )
        )
        if await session.scalar(statement):
            return True
    return False


async def history(session: AsyncSession, scope_id: str, params):
    rows = await _scope_rows(session, params)
    rows = [row for row in rows if row.get("scope_id") == scope_id]
    scan_ids = {
        row[field]
        for row in rows
        for field in (
            "scan1_event_id",
            "scan2_event_id",
            "scan3_event_id",
            "scan4_event_id",
        )
        if row.get(field) is not None
    }
    receipts = {}
    if scan_ids:
        receipts = {
            row.receipt_id: row
            for row in await session.scalars(
                select(CallbackReceipt).where(
                    CallbackReceipt.operation == "ecs.event",
                    CallbackReceipt.receipt_id.in_(scan_ids),
                )
            )
        }
    events = []

    def append_event(
        *,
        stable_id: str,
        event_type: str,
        occurred_at,
        recorded_at,
        time_basis: str,
        fact_type: str,
        source_kind: str,
        source_id: str,
        revision: int | None = None,
        evidence_refs: list | None = None,
    ):
        source = {"kind": source_kind, "id": source_id}
        if revision is not None:
            source["revision"] = revision
        events.append(
            {
                "stable_id": stable_id,
                "evidence_id": stable_id,
                "event_type": event_type,
                "occurred_at": as_utc(occurred_at),
                "recorded_at": as_utc(recorded_at),
                "time_basis": time_basis,
                "fact_type": fact_type,
                "source": source,
                "evidence_refs": evidence_refs or [],
            }
        )

    def append_row_event(row, event_type: str, suffix: str, *, occurred_at=None):
        occurred = occurred_at or row.get("updated_at") or row.get("created_at")
        append_event(
            stable_id=f"{row['stable_id']}:{suffix}",
            event_type=event_type,
            occurred_at=occurred,
            recorded_at=occurred,
            time_basis="ROW_UPDATED_AT" if row.get("updated_at") else "ROW_CREATED_AT",
            fact_type=row["fact_type"],
            source_kind=row["fact_type"],
            source_id=row["fact_id"],
            revision=row.get("revision"),
        )

    def append_scan_event(row, field: str, event_type: str):
        receipt = receipts.get(row.get(field))
        if receipt is None:
            return
        envelope = receipt.event_envelope if isinstance(receipt.event_envelope, dict) else {}
        timestamp = envelope.get("timestamp")
        occurred_at = (
            datetime.fromtimestamp(timestamp / 1000, UTC)
            if isinstance(timestamp, int)
            else receipt.created_at
        )
        append_event(
            stable_id=f"{row['stable_id']}:{event_type}",
            event_type=event_type,
            occurred_at=occurred_at,
            recorded_at=receipt.created_at,
            time_basis="SOURCE_EVENT_TIME" if isinstance(timestamp, int) else "SOURCE_RECEIVED_AT",
            fact_type=row["fact_type"],
            source_kind="CALLBACK_RECEIPT",
            source_id=str(receipt.receipt_id),
            evidence_refs=[],
        )

    for row in rows:
        registration_type = (
            "FACE_WORK_REGISTERED" if row["fact_type"] == "FACE_WORK" else "SCOPE_REGISTERED"
        )
        append_row_event(row, registration_type, "registered", occurred_at=row.get("created_at"))
        if row["fact_type"] == "BIN_PASSAGE":
            append_scan_event(row, "scan1_event_id", "PASSAGE_SCAN1_RECORDED")
            append_scan_event(row, "scan2_event_id", "PASSAGE_SCAN2_RECORDED")
            if row.get("scan1_command_code") or row.get("release_command_code"):
                append_row_event(row, "PASSAGE_DIRECTION_COMMAND_RECORDED", "direction")
            if (
                row.get("scan1_command_code")
                and row.get("scan1_consumed_result_id")
                or row.get("release_command_code")
                and row.get("release_consumed_result_id")
            ):
                append_row_event(row, "PASSAGE_RESULT_CONSUMED", "result")
            if row.get("closed_at") is not None and row.get("close_reason") is not None:
                append_row_event(row, "PASSAGE_CLOSED", "closed", occurred_at=row["closed_at"])
        elif row["fact_type"] == "FACE_WORK":
            if row.get("rack_job_id") and row.get("preparation_action_id"):
                append_row_event(row, "FACE_RACK_PREPARATION_LINKED", "rack")
            if row.get("feed_operation_id") and row.get("feed_message_id"):
                append_row_event(row, "FACE_FEED_REQUEST_RECORDED", "feed")
            if row.get("return_operation_id") and row.get("return_message_id"):
                append_row_event(row, "FACE_RETURN_REQUEST_RECORDED", "return")
            append_row_event(row, "FACE_PHASE_OBSERVED", "phase")
            if row.get("window_id") and row.get("window_kind"):
                append_row_event(row, "FACE_WINDOW_OBSERVED", "window")
            if row.get("current_client_request_id") and row.get("current_transport_task_id"):
                append_row_event(row, "FACE_TRANSPORT_LINKED", "transport")
            if row.get("consumed_outcome_revision") is not None:
                append_row_event(row, "FACE_OUTCOME_CONSUMED", "outcome")
            if row.get("review_reason"):
                append_row_event(row, "FACE_REVIEW_RECORDED", "review")
            if row.get("closed_at") is not None and row.get("close_reason") is not None:
                append_row_event(row, "FACE_WORK_CLOSED", "closed", occurred_at=row["closed_at"])
        elif row["fact_type"] == "BIN_RETURN":
            append_scan_event(row, "scan3_event_id", "RETURN_SCAN3_RECORDED")
            append_scan_event(row, "scan4_event_id", "RETURN_SCAN4_RECORDED")
            if (
                row.get("first_scan4_event_id")
                and row.get("first_scan4_received_at")
                and row.get("fifo_visit_key")
            ):
                append_row_event(
                    row,
                    "RETURN_SCAN4_FIFO_ANCHORED",
                    "fifo",
                    occurred_at=row["first_scan4_received_at"],
                )
            append_row_event(row, "RETURN_STATE_OBSERVED", "state")
            if row.get("selected_face_work_id") and row.get("selected_step_id"):
                append_row_event(row, "RETURN_FACE_SELECTED", "face")
            if (
                row.get("transport_task_id")
                and row.get("client_request_id")
                and row.get("caller")
            ):
                append_row_event(row, "RETURN_TRANSPORT_LINKED", "transport")
            if row.get("consumed_outcome_revision") is not None:
                append_row_event(row, "RETURN_OUTCOME_CONSUMED", "outcome")
            if row.get("closed_at") is not None and row.get("close_reason") is not None:
                append_row_event(row, "BIN_RETURN_CLOSED", "closed", occurred_at=row["closed_at"])

    state = await session.scalar(
        select(WorklineState).where(
            WorklineState.owner_domain == params.owner_domain,
            WorklineState.work_line_id == _workline_id(params),
            WorklineState.line_run_id == scope_id,
        )
    )
    if state is not None:
        state_row = _state(state)
        append_event(
            stable_id=f"{state_row['stable_id']}:observed",
            event_type="WORKLINE_STATE_OBSERVED",
            occurred_at=state_row["updated_at"],
            recorded_at=state_row["updated_at"],
            time_basis="ROW_UPDATED_AT",
            fact_type="WORKLINE_STATE",
            source_kind="WORKLINE_STATE",
            source_id=state_row["fact_id"],
            revision=state_row["revision"],
        )
        if state.drain_operation_id and state.drain_message_id:
            append_event(
                stable_id=f"{state_row['stable_id']}:request",
                event_type="WORKLINE_DRAIN_REQUEST_RECORDED",
                occurred_at=state.updated_at,
                recorded_at=state.updated_at,
                time_basis="ROW_UPDATED_AT",
                fact_type="WORKLINE_STATE",
                source_kind="WORKLINE_STATE",
                source_id=state_row["fact_id"],
                revision=state.revision,
            )
        append_event(
            stable_id=f"{state_row['stable_id']}:phase",
            event_type="WORKLINE_DRAIN_PHASE_OBSERVED",
            occurred_at=state.updated_at,
            recorded_at=state.updated_at,
            time_basis="ROW_UPDATED_AT",
            fact_type="WORKLINE_STATE",
            source_kind="WORKLINE_STATE",
            source_id=state_row["fact_id"],
            revision=state.revision,
        )
        if state.candidate_cursor is not None:
            append_event(
                stable_id=f"{state_row['stable_id']}:cursor",
                event_type="WORKLINE_DRAIN_CURSOR_OBSERVED",
                occurred_at=state.updated_at,
                recorded_at=state.updated_at,
                time_basis="ROW_UPDATED_AT",
                fact_type="WORKLINE_STATE",
                source_kind="WORKLINE_STATE",
                source_id=state_row["fact_id"],
                revision=state.revision,
            )
        if state.drain_review_reason:
            append_event(
                stable_id=f"{state_row['stable_id']}:review",
                event_type="WORKLINE_REVIEW_RECORDED",
                occurred_at=state.updated_at,
                recorded_at=state.updated_at,
                time_basis="ROW_UPDATED_AT",
                fact_type="WORKLINE_STATE",
                source_kind="WORKLINE_STATE",
                source_id=state_row["fact_id"],
                revision=state.revision,
            )

    for event in events:
        event["sort_at"] = event["occurred_at"]
        event["visibility_at"] = event["recorded_at"]
    return await paginate_items(
        events,
        query_kind="bin-roller.history",
        filters={
            "scope_id": scope_id,
            "owner_domain": params.owner_domain,
            "workline_id": params.workline_id,
        },
        params=params,
    )


async def current_workline(session: AsyncSession, workline_id: int, owner_domain: str):
    params = type(
        "Params",
        (),
        {
            "owner_domain": owner_domain,
            "workline_id": str(workline_id),
            "scope_id": None,
            "open_only": True,
        },
    )()
    facts = await _scope_rows(session, params)
    state = await session.scalar(
        select(WorklineState).where(
            WorklineState.work_line_id == workline_id,
            *([WorklineState.owner_domain == owner_domain] if owner_domain else []),
        )
    )
    return {
        "workline_id": workline_id,
        "owner_domain": owner_domain,
        "facts": facts,
        "workline_state": _state(state) if state else None,
        "completeness": {"state": "COMPLETE", "limitations": []},
    }
