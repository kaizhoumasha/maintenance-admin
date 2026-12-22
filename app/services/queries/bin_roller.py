"""Fact-preserving BinRoller queries; the four source tables remain distinct."""

from __future__ import annotations

from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.bin_roller.models import (
    BinPassage,
    BinReturn,
    FaceWork,
    WorklineState,
)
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
    events = []
    for row in rows:
        occurred = row.get("updated_at") or row.get("created_at")
        events.append(
            {
                "stable_id": f"{row['stable_id']}:observed",
                "evidence_id": f"{row['stable_id']}:observed",
                "event_type": {
                    "BIN_PASSAGE": "PASSAGE_SCAN2_RECORDED"
                    if row.get("scan2_event_id")
                    else "SCOPE_REGISTERED",
                    "FACE_WORK": "FACE_PHASE_OBSERVED",
                    "BIN_RETURN": "RETURN_STATE_OBSERVED",
                }[row["fact_type"]],
                "occurred_at": occurred,
                "recorded_at": occurred,
                "time_basis": "ROW_UPDATED_AT" if row.get("updated_at") else "ROW_CREATED_AT",
                "fact_type": row["fact_type"],
                "source": {
                    "kind": row["fact_type"],
                    "id": row["fact_id"],
                    "revision": row["revision"],
                },
                "evidence_refs": [],
            }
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
