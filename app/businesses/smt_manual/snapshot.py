import json
from datetime import UTC, datetime

from sqlalchemy import case, exists, func, select

from app.businesses._components.bin_roller.models import BinReturn
from app.businesses._components.rack_dispatch.models import RackAction, RackJob
from app.businesses._components.sorting_task.models import SortingTaskRecord
from app.businesses.smt_manual.models import ManualBin
from app.core.clock import unix_ms
from app.core.errors import AppError, ErrorCode
from app.models import (
    Device,
    EcsHttpExchange,
    TransportHttpExchange,
    TransportTask,
    WmsHttpExchange,
    WorkLine,
)
from app.models.workline_position import WorkLinePosition
from app.schemas.smt_manual import SmtManualPosition, SmtManualRackAction, SmtManualRackRow

SECTIONS = frozenset(("task", "positions", "scans", "inlet", "outlet", "racks"))
RACK_POINTS = ("FIVE_RACK", "TRANSFER_RACK", "RETURN_RACK")
MAX_OPEN_TASKS = 1001
MAX_HISTORY_BINS = 10
MAX_CURRENT_RETURN_MEMBERS = 4


def parse_sections(value: str | None) -> set[str] | None:
    if value is None:
        return None
    sections = {part.strip() for part in value.split(",") if part.strip()}
    if not sections or not sections <= SECTIONS:
        raise AppError(ErrorCode.INVALID_REQUEST, "快照区域参数无效")
    return sections


def _revision(*values) -> str:
    return ":".join(str(value) for value in values)


async def _context(session, workline_id: int):
    line = await session.get(WorkLine, workline_id)
    if line is None or line.business_code != "smt_manual":
        raise AppError(ErrorCode.NOT_FOUND, "人工作业工作线不存在")
    positions = list(
        (
            await session.scalars(
                select(WorkLinePosition)
                .where(WorkLinePosition.work_line_id == workline_id)
                .order_by(WorkLinePosition.id)
            )
        ).all()
    )
    return line, positions


async def _task(session, workline_id: int):
    open_filter = (
        SortingTaskRecord.work_line_id == workline_id,
        SortingTaskRecord.status.in_(("QUEUED", "PREPARING", "EXECUTING")),
    )
    open_tasks = list(
        (
            await session.scalars(
                select(SortingTaskRecord)
                .where(*open_filter)
                .order_by(
                    case(
                        (SortingTaskRecord.status.in_(("PREPARING", "EXECUTING")), 0),
                        else_=1,
                    ),
                    SortingTaskRecord.issued_timestamp,
                    SortingTaskRecord.dispatch_sequence,
                    SortingTaskRecord.task_id,
                )
                .limit(MAX_OPEN_TASKS)
            )
        ).all()
    )
    selected = open_tasks[0] if open_tasks else None
    open_count = len(open_tasks)
    count_capped = open_count == MAX_OPEN_TASKS
    payload = None
    if selected:
        payload = {
            "task_id": selected.task_id,
            "business_type": selected.business_type,
            "status": selected.status,
            "issued_timestamp": selected.issued_timestamp,
            "other_open_count": max(0, open_count - 1),
            "other_open_count_capped": count_capped,
        }
    revision = _revision(
        selected.task_id if selected else "none",
        selected.queue_revision if selected else 0,
        selected.plan_revision if selected else 0,
        selected.status if selected else "none",
        open_count,
        count_capped,
    )
    return payload, selected.task_id if selected else None, bool(open_count), revision


async def _recent_task(session, workline_id: int):
    task = await session.scalar(
        select(SortingTaskRecord)
        .where(
            SortingTaskRecord.work_line_id == workline_id,
            SortingTaskRecord.status.in_(("COMPLETED", "CANCELLED")),
        )
        .order_by(
            SortingTaskRecord.closed_at_ms.desc().nullslast(),
            SortingTaskRecord.task_id.desc(),
        )
        .limit(1)
    )
    if task is None:
        return None
    return {
        "task_id": task.task_id,
        "business_type": task.business_type,
        "status": task.status,
        "issued_timestamp": task.issued_timestamp,
        "closed_at_ms": task.closed_at_ms,
        "cancel_reason": task.cancel_reason,
    }


async def _positions(session, line, positions, *, include_racks: bool):
    capacities = {
        point: next(
            (
                row.capacity
                for row in positions
                if row.position_code == line.position_bindings.get(point, point)
            ),
            None,
        )
        for point in RACK_POINTS
    }
    counts = {point: (0, 0) for point in RACK_POINTS}
    point_codes = {line.position_bindings.get(point, point): point for point in RACK_POINTS}
    if include_racks:
        rows = list(
            (
                await session.execute(
                    select(
                        RackJob.point,
                        func.count(RackJob.id).filter(RackJob.pending).label("pending_count"),
                        func.count(RackJob.id)
                        .filter(RackJob.pending & RackJob.current_action_id.is_not(None))
                        .label("transit_count"),
                    )
                    .where(
                        RackJob.owner_domain == "smt_manual",
                        RackJob.work_line_id == line.id,
                        RackJob.point.in_(tuple(point_codes)),
                    )
                    .group_by(RackJob.point)
                )
            ).all()
        )
        for point, pending_count, transit_count in rows:
            logical_point = point_codes.get(point)
            if logical_point in counts:
                counts[logical_point] = (pending_count, transit_count)
    result = []
    for code in ("INLET", *RACK_POINTS, "OUTLET"):
        occupied, transit = counts.get(code, (0, 0))
        result.append(
            SmtManualPosition(
                code=code,
                object="rack" if code in RACK_POINTS else "bin",
                capacity=capacities.get(code),
                occupied=occupied,
                in_transit=transit,
            )
        )
    return result, _revision(line.version, *(f"{k}:{v[0]}:{v[1]}" for k, v in counts.items()))


def _empty_racks():
    return {point: [] for point in RACK_POINTS}


async def _racks(session, line):
    point_codes = {line.position_bindings.get(point, point): point for point in RACK_POINTS}
    jobs = []
    for point_code in point_codes:
        jobs.extend(
            (
                await session.scalars(
                    select(RackJob)
                    .where(
                        RackJob.owner_domain == "smt_manual",
                        RackJob.work_line_id == line.id,
                        RackJob.point == point_code,
                    )
                    .order_by(RackJob.id.desc())
                    .limit(10)
                )
            ).all()
        )
    latest_action = RackAction.__table__.alias("latest_action")
    action_exists = exists(
        select(latest_action.c.id).where(
            latest_action.c.owner_domain == RackAction.owner_domain,
            latest_action.c.work_line_id == RackAction.work_line_id,
            latest_action.c.job_id == RackAction.job_id,
            latest_action.c.kind == RackAction.kind,
            (latest_action.c.ordinal > RackAction.ordinal)
            | (
                (latest_action.c.ordinal == RackAction.ordinal)
                & (latest_action.c.id > RackAction.id)
            ),
        )
    )
    actions = list(
        (
            await session.scalars(
                select(RackAction)
                .where(
                    RackAction.owner_domain == "smt_manual",
                    RackAction.work_line_id == line.id,
                    RackAction.job_id.in_([job.id for job in jobs]),
                    RackAction.kind.in_(("ENTER", "ROTATE", "DEPART")),
                    ~action_exists,
                )
                .order_by(RackAction.job_id, RackAction.kind, RackAction.ordinal.desc())
                .limit(max(1, len(jobs) * 3))
            )
        ).all()
    )
    by_job: dict[str, list[RackAction]] = {}
    for action in actions:
        by_job.setdefault(action.job_id, []).append(action)
    tasks = {action.transport_task_id: action for action in actions if action.transport_task_id}
    exchange = TransportHttpExchange
    submissions = {}
    reports = {}
    if tasks:
        rows = await session.execute(
            select(
                exchange.id,
                exchange.transport_task_id,
                exchange.interaction_kind,
                exchange.message_id,
                exchange.started_at,
                exchange.response_observed_at,
                exchange.request_wire_state,
                exchange.response_wire_state,
            )
            .outerjoin(TransportTask, TransportTask.transport_task_id == exchange.transport_task_id)
            .where(
                exchange.transport_task_id.in_(tasks),
                (exchange.interaction_kind == "SUBMIT")
                | (
                    (exchange.interaction_kind == "RESULT_CALLBACK")
                    & (exchange.task_match_state == "MATCHED")
                    & (exchange.handling_outcome == "ACCEPTED")
                    & (
                        (exchange.receipt_id == TransportTask.applied_result_receipt_id)
                        | TransportTask.applied_result_receipt_id.is_(None)
                    )
                ),
            )
            .order_by(
                case((exchange.protocol_verdict == "DELIVERED", 0), else_=1),
                exchange.started_at.desc(),
                exchange.id.desc(),
            )
        )
        for row in rows:
            task_id = row.transport_task_id
            if row.interaction_kind == "RESULT_CALLBACK":
                reports.setdefault(task_id, row)
            elif row.message_id == tasks[task_id].submit_message_id:
                submissions.setdefault(task_id, row)

    def interaction(row, at, wire_state):
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        return {
            "at_ms": unix_ms(at) if at is not None else None,
            "exchange_id": row.id if wire_state == "FULL" else None,
        }

    result = _empty_racks()
    for job in jobs:
        point = point_codes.get(job.point)
        if point not in result or len(result[point]) >= 10:
            continue
        mapped = {}
        for action in by_job.get(job.id, ()):
            submit = submissions.get(action.transport_task_id)
            report = reports.get(action.transport_task_id)
            mapped[action.kind.lower()] = SmtManualRackAction(
                submit={
                    "request": interaction(submit, submit.started_at, submit.request_wire_state),
                    "response": interaction(
                        submit, submit.response_observed_at, submit.response_wire_state
                    )
                    if submit.response_observed_at is not None
                    else None,
                }
                if submit
                else None,
                callback=interaction(report, report.started_at, report.request_wire_state)
                if report
                else None,
            )
        result[point].append(
            SmtManualRackRow(
                rack_id=job.rack_id,
                rack_face=job.initial_face,
                enter=mapped.get("enter", SmtManualRackAction()),
                rotate=mapped.get("rotate"),
                depart=mapped.get("depart", SmtManualRackAction()),
                actual_position=job.actual_position,
                actual_face=job.actual_face,
            )
        )
    revision = _revision(
        len(jobs),
        *(job.facts_revision for job in jobs),
        *(
            (row.id, row.response_observed_at, row.request_wire_state, row.response_wire_state)
            for row in (*submissions.values(), *reports.values())
        ),
    )
    return result, revision


async def _inlet(session, workline_id: int, task_id: str | None):
    statement = select(ManualBin).where(ManualBin.work_line_id == workline_id)
    if task_id is not None:
        statement = statement.where(ManualBin.task_id == task_id)
    rows = list(
        (await session.scalars(statement.order_by(ManualBin.scanned_at.desc()).limit(10))).all()
    )
    return {
        "bins": [
            {
                "recorded_at_ms": row.scanned_at,
                "bin_code": row.bin_code or row.raw_bin_code,
                "scan1": {"bin_code": row.raw_bin_code},
                "scan2": None,
                "release_consumed": row.completed_operation_id is not None,
            }
            for row in rows
        ]
    }, _revision(*(row.arrival_id for row in rows))


async def _outlet(session, workline_id: int):
    rows = list(
        (
            await session.scalars(
                select(BinReturn)
                .where(
                    BinReturn.owner_domain == "smt_manual",
                    BinReturn.work_line_id == workline_id,
                    BinReturn.closed_at.is_(None),
                )
                .order_by(BinReturn.first_scan4_received_at.desc().nullslast())
                .limit(MAX_HISTORY_BINS)
            )
        ).all()
    )
    return_batch = None
    from app.businesses._components.bin_roller.models import FaceWork

    face = await session.scalar(
        select(FaceWork)
        .where(
            FaceWork.owner_domain == "smt_manual",
            FaceWork.work_line_id == workline_id,
            FaceWork.closed_at.is_(None),
            FaceWork.window_id.is_not(None),
            FaceWork.return_operation_id.is_not(None),
        )
        .order_by(FaceWork.updated_at.desc())
    )
    if face:
        exchange = await session.scalar(
            select(WmsHttpExchange).where(
                WmsHttpExchange.operation_id == face.return_operation_id,
            )
        )
        if exchange:
            request = _exchange_body(exchange, "request") or {}
            response = _exchange_body(exchange, "response")
            response_data = response.get("data", response) if isinstance(response, dict) else {}
            request_data = request.get("data", request) if isinstance(request, dict) else {}
            moves = response_data.get("moves", []) if isinstance(response_data, dict) else []
            candidates = (
                request_data.get("return_candidates", []) if isinstance(request_data, dict) else []
            )
            candidate_by_bin = {
                item.get("bin_code"): item for item in candidates if isinstance(item, dict)
            }
            move_by_bin = {item.get("bin_code"): item for item in moves if isinstance(item, dict)}
            current_rows = list(
                (
                    await session.scalars(
                        select(BinReturn)
                        .where(
                            BinReturn.owner_domain == "smt_manual",
                            BinReturn.work_line_id == workline_id,
                            BinReturn.selected_face_work_id == face.id,
                            BinReturn.selected_step_id == face.step_id,
                            BinReturn.closed_at.is_(None),
                        )
                        .order_by(BinReturn.id)
                        .limit(MAX_CURRENT_RETURN_MEMBERS)
                    )
                ).all()
            )
            members = []
            for row in current_rows:
                candidate = candidate_by_bin.get(row.bin_code, {})
                move = move_by_bin.get(row.bin_code, {})
                members.append(
                    {
                        "sequence_no": candidate.get("sequence_no") or move.get("sequence_no"),
                        "bin_code": row.bin_code,
                        "return_state": row.return_state,
                        "target": move.get("target"),
                    }
                )
            return_batch = {
                "request": request,
                "response": response,
                "members": members,
                "history_limit": MAX_HISTORY_BINS,
                "current_batch_limit": MAX_CURRENT_RETURN_MEMBERS,
            }
    return {
        "bins": [
            {
                "recorded_at_ms": int(row.first_scan4_received_at.timestamp() * 1000)
                if row.first_scan4_received_at
                else None,
                "bin_code": row.bin_code,
                "scan1": None,
                "scan2": None,
                "release_consumed": row.scan4_consumed_result_id is not None,
                "return_state": row.return_state,
                "scan3": row.scan3_event_id,
                "scan4": row.scan4_event_id,
                "first_scan4_at_ms": int(row.first_scan4_received_at.timestamp() * 1000)
                if row.first_scan4_received_at
                else None,
            }
            for row in rows
        ],
        "return_batch": return_batch,
    }, _revision(*(row.id for row in rows))


def _json_body(raw: bytes | None):
    if raw is None:
        return None
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _exchange_body(exchange, side: str):
    payload = getattr(exchange, f"{side}_payload", None)
    if isinstance(payload, dict):
        return payload
    return _json_body(getattr(exchange, f"{side}_wire", None))


async def _scans(session, line, workline_id: int):
    devices = list(
        (await session.scalars(select(Device).where(Device.work_line_id == workline_id))).all()
    )
    by_code = {device.device_code: device for device in devices}
    roles = ("SCAN1", "SCAN2", "SCAN3", "SCAN4")
    codes = {line.device_bindings.get(role) for role in roles} - {None}
    exchanges = list(
        (
            await session.scalars(
                select(EcsHttpExchange)
                .where(
                    EcsHttpExchange.device_code.in_(codes),
                    EcsHttpExchange.interaction_kind.in_(("COMMAND", "EVENT", "RESULT")),
                )
                .order_by(EcsHttpExchange.started_at.desc(), EcsHttpExchange.id.desc())
                .limit(max(1, len(codes)) * 20)
            )
        ).all()
    )
    grouped = {code: [] for code in codes}
    lifecycles = {}
    for exchange in exchanges:
        kind = exchange.interaction_kind
        at = exchange.started_at
        if kind == "RESULT" and exchange.response_observed_at:
            at = exchange.response_observed_at
        at_ms = int(at.timestamp() * 1000) if at else None
        if exchange.device_code not in grouped:
            continue
        if kind == "EVENT":
            grouped[exchange.device_code].append(
                {
                    "kind": kind,
                    "at_ms": at_ms,
                    "body": _exchange_body(exchange, "request"),
                    "command_code": exchange.command_code,
                }
            )
            continue
        if exchange.command_code is None:
            continue
        lifecycle = lifecycles.setdefault(
            (exchange.device_code, exchange.command_code),
            {
                "kind": "COMMAND",
                "at_ms": at_ms,
                "body": None,
                "command_code": exchange.command_code,
                "wes_request": None,
                "ecs_ack": None,
                "ecs_result": None,
            },
        )
        lifecycle["at_ms"] = max(lifecycle["at_ms"] or 0, at_ms or 0)
        if kind == "COMMAND":
            lifecycle["kind"] = "RESULT" if lifecycle["ecs_result"] is not None else "COMMAND"
            if lifecycle["wes_request"] is None:
                lifecycle["wes_request"] = _exchange_body(exchange, "request")
                lifecycle["ecs_ack"] = _exchange_body(exchange, "response")
        elif kind == "RESULT":
            lifecycle["kind"] = "RESULT"
            if lifecycle["ecs_result"] is None:
                lifecycle["ecs_result"] = _exchange_body(exchange, "request")
        lifecycle["body"] = lifecycle["wes_request"]
    for (code, _), lifecycle in lifecycles.items():
        grouped[code].append(lifecycle)
    scans = []
    for role in roles:
        code = line.device_bindings.get(role)
        device = by_code.get(code)
        interactions = sorted(
            grouped.get(code, []),
            key=lambda item: (item["at_ms"] is None, -(item["at_ms"] or 0)),
        )[:10]
        scans.append(
            {
                "code": role,
                "device_id": device.id if device else None,
                "device_code": code,
                "interactions": interactions,
            }
        )
    return scans, _revision(*(len(item["interactions"]) for item in scans))


async def read_snapshot(session, workline_id: int, sections: set[str] | None):
    selected = sections or set(SECTIONS)
    line, position_rows = await _context(session, workline_id)
    task = task_id = task_open = task_revision = None
    recent_task = None
    positions = scans = inlet = outlet = racks = None
    revisions = {}
    if "task" in selected or "racks" in selected:
        task, task_id, task_open, task_revision = await _task(session, workline_id)
        recent_task = await _recent_task(session, workline_id)
        revisions["task"] = _revision(
            task_revision,
            recent_task["task_id"] if recent_task else "none",
            recent_task["status"] if recent_task else "none",
            recent_task["closed_at_ms"] if recent_task else None,
        )
    if "positions" in selected or "racks" in selected:
        positions, position_revision = await _positions(
            session, line, position_rows, include_racks="racks" in selected
        )
        revisions["positions"] = position_revision
    if "racks" in selected:
        racks, revisions["racks"] = await _racks(session, line)
    if "scans" in selected:
        scans, revisions["scans"] = await _scans(session, line, workline_id)
    if "inlet" in selected:
        inlet, revisions["inlet"] = await _inlet(session, workline_id, task_id)
    if "outlet" in selected:
        outlet, revisions["outlet"] = await _outlet(session, workline_id)
    all_loaded = selected == set(SECTIONS)
    outstanding = None
    if all_loaded:
        open_rack = await session.scalar(
            select(
                exists().where(
                    RackJob.owner_domain == "smt_manual",
                    RackJob.work_line_id == workline_id,
                    RackJob.pending,
                )
            )
        )
        open_return = await session.scalar(
            select(
                exists().where(
                    BinReturn.owner_domain == "smt_manual",
                    BinReturn.work_line_id == workline_id,
                    BinReturn.closed_at.is_(None),
                )
            )
        )
        open_bin = await session.scalar(
            select(
                exists().where(ManualBin.work_line_id == workline_id, ManualBin.pending.is_(True))
            )
        )
        outstanding = bool(
            not line.is_enabled and (task_open or open_rack or open_return or open_bin)
        )
    return {
        "observed_at_ms": int(datetime.now(UTC).timestamp() * 1000),
        "snapshot_revision": revisions,
        "work_line_id": line.id,
        "line_code": line.line_code,
        "line_name": line.line_name,
        "is_enabled": line.is_enabled,
        "outstanding": outstanding,
        "task": task,
        "recent_task": recent_task,
        "positions": [item.model_dump() for item in positions] if positions is not None else None,
        "scans": scans,
        "inlet": inlet,
        "outlet": outlet,
        "racks": racks,
    }
