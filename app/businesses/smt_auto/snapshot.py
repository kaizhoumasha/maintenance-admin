"""Read-only projections of original SMT AUTO business and execution facts."""

from collections import defaultdict
from datetime import UTC

from sqlalchemy import func, literal, or_, select, tuple_, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.bin_roller.composition import COMPONENT as BIN_ROLLER
from app.businesses._components.bin_roller.models import BinReturn
from app.businesses._components.rack_dispatch.models import RackAction, RackJob
from app.core.clock import unix_ms
from app.core.strict_json import canonical_digest
from app.integrations.http_exchanges import operation_uuid
from app.models import (
    EcsCommand,
    EcsHttpExchange,
    EcsResultEvidence,
    WmsHttpExchange,
    WorkLine,
    WorkLinePosition,
)
from app.schemas.smt_auto_snapshot import AutoSnapshotLocator

from .definition import DEFINITION
from .models import (
    AutoBinWork,
    AutoInboundDecisionRound,
    AutoInboundPlate,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoTask,
)

OWNER = DEFINITION.code
AUTO_SECTIONS = frozenset({"task", "positions", "work"})
ARM_SECTIONS = {"bin_arm": "BIN_ARM", "rack_arm": "RACK_ARM"}
DEVICE_HISTORY_LIMIT = 10
WORK_LIMIT = 40
ACTIVE = ("PREPARING", "EXECUTING")


async def _positions(session: AsyncSession, line: WorkLine):
    capacities = dict(
        (
            await session.execute(
                select(WorkLinePosition.position_code, WorkLinePosition.capacity).where(
                    WorkLinePosition.work_line_id == line.id
                )
            )
        ).all()
    )
    positions = []
    for slot in (*BIN_ROLLER.position_slots, *DEFINITION.position_slots):
        code = line.position_bindings.get(slot.slot_key)
        positions.append(
            dict(
                role=slot.slot_key,
                name=slot.display_name,
                kind="position",
                position_code=code,
                capacity=capacities.get(code),
            )
        )
    for role in (*BIN_ROLLER.device_roles, *DEFINITION.device_roles):
        positions.append(
            dict(
                role=role.role_key,
                name=role.display_name,
                kind="device",
                device_code=line.device_bindings.get(role.role_key),
            )
        )
    return positions


async def _visible_rows(session, model, line_id, recent_work_task_id, task_id=None):
    live = or_(model.pending, AutoTask.status.in_(ACTIVE))
    visible = (
        model.task_id == task_id
        if task_id is not None
        else (or_(live, AutoTask.task_id == recent_work_task_id) if recent_work_task_id else live)
    )
    rows = await session.execute(
        select(model, AutoTask.status)
        .outerjoin(AutoTask, AutoTask.task_id == model.task_id)
        .where(
            AutoTask.work_line_id == line_id
            if model is not AutoBinWork
            else model.work_line_id == line_id,
            visible,
        )
        .order_by(model.pending.desc(), live.desc().nullslast(), model.id.desc())
        .limit(WORK_LIMIT + 1)
    )
    return rows.all()


async def _decisions(session, model, *, task_ids, bin_ids, plate_ids, rack_action_ids):
    if not (task_ids and (bin_ids or plate_ids or rack_action_ids)):
        return []
    # Partition by the persisted stage key so scan revisions and retries stay distinct.
    stage = (model.task_id, model.stage_key)
    latest = (
        select(
            model.id,
            func.row_number()
            .over(partition_by=stage, order_by=model.round_no.desc())
            .label("rank"),
            func.count(model.wait_recorded_at_ms).over(partition_by=stage).label("wait_count"),
            func.min(model.wait_recorded_at_ms).over(partition_by=stage).label("first_wait_at_ms"),
            func.max(model.wait_recorded_at_ms).over(partition_by=stage).label("last_wait_at_ms"),
        )
        .where(
            model.task_id.in_(task_ids),
            or_(
                model.bin_work_id.in_(bin_ids),
                model.plate_id.in_(plate_ids),
                model.source_preparation_action_id.in_(rack_action_ids),
            ),
        )
        .subquery()
    )
    # Retain the latest stage per original subject and purpose when a rescan changed its key.
    ranked = (
        select(
            latest,
            func.row_number()
            .over(
                partition_by=(
                    model.task_id,
                    model.purpose,
                    model.bin_work_id,
                    model.plate_id,
                    model.source_preparation_action_id,
                ),
                order_by=model.id.desc(),
            )
            .label("subject_rank"),
        )
        .join(model, model.id == latest.c.id)
        .where(latest.c.rank == 1)
        .subquery()
    )
    return (
        await session.execute(
            select(model, ranked.c.wait_count, ranked.c.first_wait_at_ms, ranked.c.last_wait_at_ms)
            .join(ranked, ranked.c.id == model.id)
            .where(ranked.c.subject_rank == 1)
            .order_by(model.id)
        )
    ).all()


async def _wms_replies(session, originals):
    keys = {
        (message_id, operation, operation_id)
        for message_id, operation, raw_id in originals
        if message_id is not None
        and raw_id is not None
        and (operation_id := operation_uuid(raw_id)) is not None
    }
    if not keys:
        return {}
    exchange = WmsHttpExchange
    ranked = (
        select(
            exchange.id,
            exchange.message_id,
            exchange.operation,
            exchange.operation_id,
            exchange.response_observed_at,
            func.row_number()
            .over(
                partition_by=(exchange.message_id, exchange.operation, exchange.operation_id),
                order_by=(exchange.response_observed_at.desc(), exchange.id.desc()),
            )
            .label("rank"),
        )
        .where(
            exchange.initiator == "WES",
            exchange.interaction_kind.in_(("DECISION", "FACT")),
            exchange.protocol_verdict == "DELIVERED",
            exchange.response_observed_at.is_not(None),
            exchange.message_id.in_({key[0] for key in keys}),
            tuple_(exchange.message_id, exchange.operation, exchange.operation_id).in_(keys),
        )
        .subquery()
    )
    rows = await session.execute(select(ranked).where(ranked.c.rank == 1))
    return {
        (row.message_id, row.operation, str(row.operation_id)): dict(
            exchange_id=str(row.id),
            response_observed_at_ms=_utc_ms(row.response_observed_at),
        )
        for row in rows
    }


def _decision_summary(
    round_, wait_count=0, first_wait_at_ms=None, last_wait_at_ms=None, *, reply=None
):
    reply = reply or {}
    return dict(
        round_id=round_.id,
        purpose=round_.purpose,
        round_no=round_.round_no,
        operation=round_.operation,
        operation_id=round_.operation_id,
        message_id=round_.message_id,
        result=_object(_object(round_.response_snapshot).get("data")).get("result"),
        response_observed_at_ms=reply.get("response_observed_at_ms"),
        exchange_id=reply.get("exchange_id"),
        response_recorded_at_ms=round_.response_recorded_at_ms,
        consumed_at_ms=round_.consumed_at_ms,
        wait_count=wait_count,
        first_wait_at_ms=first_wait_at_ms,
        last_wait_at_ms=last_wait_at_ms,
        next_eligible_at_ms=round_.next_eligible_at_ms,
    )


def _object(value):
    return value if isinstance(value, dict) else {}


def _utc_ms(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return unix_ms(value)


async def _command_metadata(session, codes):
    if not codes:
        return {}
    result_received = (
        select(EcsResultEvidence.command_code)
        .where(EcsResultEvidence.command_code == EcsCommand.command_code)
        .exists()
    )
    rows = (
        await session.execute(
            select(
                EcsCommand.command_code,
                EcsCommand.device_code,
                EcsCommand.status,
                EcsCommand.delivery_status,
                EcsCommand.ack_record_id,
                EcsCommand.applied_result_id,
                result_received.label("result_received"),
                EcsCommand.hold_reason,
                EcsCommand.needs_reconciliation,
            ).where(EcsCommand.owner_domain == OWNER, EcsCommand.command_code.in_(codes))
        )
    ).mappings()
    return {row["command_code"]: row for row in rows}


def _command(commands, code, result_ref, snapshot, consumed_at_ms):
    if code is None:
        return None
    row = commands.get(code, {})
    return dict(
        command_code=code,
        device_code=row.get("device_code"),
        status=row.get("status"),
        delivery_status=row.get("delivery_status"),
        ack_recorded=row.get("ack_record_id") is not None if row else None,
        result_received=row.get("result_received") if row else (True if result_ref else None),
        applied_result_id=row.get("applied_result_id"),
        result_ref=result_ref,
        result=_object(snapshot).get("result"),
        consumed_at_ms=consumed_at_ms,
        hold_reason=row.get("hold_reason"),
        needs_reconciliation=row.get("needs_reconciliation"),
    )


def _command_wait(command):
    if command["needs_reconciliation"] or command["hold_reason"]:
        return "RECONCILIATION"
    if command["applied_result_id"] or command["result_ref"]:
        return "WES_APPLY_RESULT"
    if command["result_received"]:
        return "WES_REVIEW_RESULT"
    if command["status"] in {"REJECTED", "FAILED"} or command["delivery_status"] in {
        "FAILED",
        "EXPIRED",
        "ABANDONED",
    }:
        return "ECS_DELIVERY_FAILED"
    if command["ack_recorded"]:
        return "ECS_RESULT"
    if command["status"] is None:
        return "EVIDENCE_INCOMPLETE"
    return "ECS_DELIVERY"


def _decision_wait(decision):
    if decision is None:
        return None
    if (
        decision["response_recorded_at_ms"] is not None
        or decision["response_observed_at_ms"] is not None
    ) and decision["consumed_at_ms"] is None:
        return "WES_APPLY_DECISION"
    if decision["response_recorded_at_ms"] is None:
        return "WMS_DECISION"
    if decision["result"] == "WAIT":
        return "WMS_AUTHORIZATION"
    return None


def _stage(plate, pick, put, report, decisions):
    if plate.direct_obligations_closed_at_ms is not None:
        return "CLOSED", None
    if plate.report_consumed_at_ms is not None:
        return "REPORT_APPLIED", "EVIDENCE_INCOMPLETE" if plate.pending else None
    if report is not None:
        return "MOVEMENT_REPORT", (
            "WES_APPLY_REPORT" if report["response_observed_at_ms"] is not None else "WMS_REPORT"
        )
    if put is not None:
        if put["applied_result_id"] and put["status"] == "FAILED":
            reconciliation = put["needs_reconciliation"] or put["hold_reason"]
            return "PUT_FAILED", "RECONCILIATION" if reconciliation else None
        if put["consumed_at_ms"] is None:
            return "PUT", _command_wait(put) if plate.pending else None
        stage = "PUT_FAILED" if put["result"] in {"FAIL", "FAILED"} else "PUT_APPLIED"
        return stage, "EVIDENCE_INCOMPLETE" if plate.pending else None
    if plate.pending:
        for decision in reversed(decisions):
            if waiting := _decision_wait(decision):
                return decision["purpose"], waiting
    if plate.scanned_at_ms is not None:
        return "SCANNED", "EVIDENCE_INCOMPLETE" if plate.pending else None
    if plate.pick_consumed_at_ms is not None:
        return "PICK_APPLIED", "EVIDENCE_INCOMPLETE" if plate.pending else None
    if pick is not None:
        return "PICK", _command_wait(pick) if plate.pending else None
    return "GRANTED", "EVIDENCE_INCOMPLETE" if plate.pending else None


def _locator(value):
    return {
        field: item
        for field, item in _object(value).items()
        if field in AutoSnapshotLocator.model_fields and type(item) in (str, int)
    }


def _plate(plate, commands, decisions, grant, report_reply):
    pick = _command(
        commands,
        plate.pick_command_code,
        plate.pick_result_ref,
        plate.pick_result_snapshot,
        plate.pick_consumed_at_ms,
    )
    put = _command(
        commands,
        plate.put_command_code,
        plate.put_result_ref,
        plate.put_result_snapshot,
        plate.put_consumed_at_ms,
    )
    report = None
    if plate.report_operation_id is not None or plate.report_message_id is not None:
        reply = _object(plate.report_response)
        report = dict(
            operation_id=plate.report_operation_id,
            message_id=plate.report_message_id,
            response_code=reply.get("code"),
            response_timestamp=reply.get("timestamp"),
            response_observed_at_ms=report_reply.get("response_observed_at_ms"),
            exchange_id=report_reply.get("exchange_id"),
            consumed_at_ms=plate.report_consumed_at_ms,
        )
    stage, waiting_for = _stage(plate, pick, put, report, decisions)
    target = _object(plate.target_snapshot)
    return dict(
        id=plate.id,
        pending=plate.pending,
        barcode=plate.barcode,
        source=_locator(plate.source_locator),
        target=_locator(target.get("target") or target.get("ng") or target) or None,
        source_rack_job_id=plate.source_rack_job_id,
        source_preparation_action_id=plate.source_preparation_action_id,
        target_rack_job_id=plate.target_rack_job_id,
        target_preparation_action_id=plate.target_preparation_action_id,
        grant=grant,
        decisions=decisions,
        pick=pick,
        put=put,
        platform_scan_event_id=_object(
            _object(plate.source_arrival_snapshot).get("pick_command")
        ).get("platform_scan_event_id"),
        scanned_at_ms=plate.scanned_at_ms,
        report=report,
        direct_obligations_closed_at_ms=plate.direct_obligations_closed_at_ms,
        closure_kind=_object(plate.physical_closure_basis).get("kind"),
        stage=stage,
        waiting_for=waiting_for,
        last_progress_at_ms=max(
            (
                value
                for value in (
                    plate.pick_consumed_at_ms,
                    plate.scanned_at_ms,
                    plate.put_consumed_at_ms,
                    plate.report_consumed_at_ms,
                    plate.direct_obligations_closed_at_ms,
                )
                if value is not None
            ),
            default=None,
        ),
    )


async def _rack_rows(session, line_id, task_id=None):
    return (
        await session.execute(
            select(RackJob, RackAction, AutoTask.status, AutoTask.business_type)
            .outerjoin(
                RackAction,
                (RackAction.id == RackJob.current_action_id)
                & (RackAction.job_id == RackJob.id)
                & (RackAction.owner_domain == RackJob.owner_domain)
                & (RackAction.work_line_id == RackJob.work_line_id),
            )
            .outerjoin(
                AutoTask,
                (AutoTask.task_id == RackJob.task_id)
                & (AutoTask.work_line_id == RackJob.work_line_id),
            )
            .where(
                RackJob.owner_domain == OWNER,
                RackJob.work_line_id == line_id,
                RackJob.pending,
                *((RackJob.task_id == task_id,) if task_id is not None else ()),
            )
            .order_by(RackJob.id)
            .limit(WORK_LIMIT + 1)
        )
    ).all()


def _rack_snapshot(job, action):
    return dict(
        id=job.id,
        task_id=job.task_id,
        point=job.point,
        rack_id=job.rack_id,
        state=job.state,
        pending=job.pending,
        actual_face=job.actual_face,
        position_action_id=job.position_action_id,
        action_id=action.id if action else None,
        action_kind=action.kind if action else None,
        action_phase=action.phase if action else None,
        transport_task_id=action.transport_task_id if action else None,
        operation_id=(action.decision_operation_id or action.submit_operation_id)
        if action
        else None,
        message_id=(action.message_id or action.submit_message_id) if action else None,
        review_reason=job.review_reason,
    )


async def _return_rows(session, line_id, task_id=None):
    return (
        (
            await session.execute(
                select(
                    BinReturn.id,
                    BinReturn.bin_code,
                    BinReturn.return_state,
                    BinReturn.is_current,
                    BinReturn.scan3_event_id,
                    BinReturn.scan4_event_id,
                    BinReturn.transport_task_id,
                )
                .where(
                    BinReturn.owner_domain == OWNER,
                    BinReturn.work_line_id == line_id,
                    BinReturn.closed_at.is_(None),
                    *((BinReturn.scope_id == task_id,) if task_id is not None else ()),
                )
                .order_by(BinReturn.id)
                .limit(WORK_LIMIT + 1)
            )
        )
        .mappings()
        .all()
    )


def _group(task_id, status, direction, **fields):
    return dict(
        task_id=task_id,
        task_status=status,
        business_type=direction,
        pending=False,
        plates=[],
        **fields,
    )


async def _work(session, line_id, task_id=None):
    recent_work_task_id = await session.scalar(
        select(AutoTask.task_id)
        .where(
            AutoTask.work_line_id == line_id,
            AutoTask.owner_domain == OWNER,
            AutoTask.status.in_(("COMPLETED", "CANCELLED")),
            or_(
                select(AutoBinWork.id).where(AutoBinWork.task_id == AutoTask.task_id).exists(),
                select(AutoInboundPlate.id)
                .where(AutoInboundPlate.task_id == AutoTask.task_id)
                .exists(),
                select(AutoOutboundPlate.id)
                .where(AutoOutboundPlate.task_id == AutoTask.task_id)
                .exists(),
            ),
        )
        .order_by(AutoTask.closed_at_ms.desc().nullslast(), AutoTask.task_id.desc())
        .limit(1)
    )
    bins = await _visible_rows(session, AutoBinWork, line_id, recent_work_task_id, task_id)
    inbound = await _visible_rows(session, AutoInboundPlate, line_id, recent_work_task_id, task_id)
    outbound = await _visible_rows(
        session, AutoOutboundPlate, line_id, recent_work_task_id, task_id
    )
    racks = await _rack_rows(session, line_id, task_id)
    returns = await _return_rows(session, line_id, task_id)
    truncated = any(len(rows) > WORK_LIMIT for rows in (bins, inbound, outbound, racks, returns))
    bins, inbound, outbound, racks, returns = (
        rows[:WORK_LIMIT] for rows in (bins, inbound, outbound, racks, returns)
    )
    codes = {row.release_command_code for row, _ in bins if row.release_command_code}
    codes.update(
        code
        for rows in (inbound, outbound)
        for row, _ in rows
        for code in (row.pick_command_code, row.put_command_code)
        if code
    )
    commands = await _command_metadata(session, codes)
    bins_by_key = {}
    rack_groups = {}
    rack_by_action = {
        (job.task_id, job.position_action_id): (job, status)
        for job, _, status, _ in racks
        if job.task_id and job.position_action_id
    }
    bin_decisions = {}
    for direction, plates, decision_type in (
        ("inbound", inbound, AutoInboundDecisionRound),
        ("outbound", outbound, AutoOutboundDecisionRound),
    ):
        direction_bins = [row for row, _ in bins if row.business_type == direction]
        rounds = await _decisions(
            session,
            decision_type,
            task_ids={
                *(row.task_id for row in direction_bins),
                *(row.task_id for row, _ in plates),
                *(job.task_id for job, _, _, kind in racks if kind == direction),
            }
            - {None},
            bin_ids={row.id for row in direction_bins},
            plate_ids={row.id for row, _ in plates},
            rack_action_ids={
                job.position_action_id
                for job, _, _, kind in racks
                if job.position_action_id and kind == direction
            },
        )
        grant_ids = {row.grant_round_id for row, _ in plates if row.grant_round_id}
        grants = (
            {
                (row.task_id, row.id): _decision_summary(row)
                for row in await session.scalars(
                    select(decision_type).where(decision_type.id.in_(grant_ids))
                )
            }
            if grant_ids
            else {}
        )
        report_operation = (
            "putaway.material.movement_report@v1"
            if direction == "inbound"
            else "outbound.material.movement_report@v1"
        )
        wms_replies = await _wms_replies(
            session,
            [
                (round_.message_id, round_.operation, round_.operation_id)
                for round_, *_ in rounds
                if round_.consumed_at_ms is None
            ]
            + [
                (row.report_message_id, report_operation, row.report_operation_id)
                for row, _ in plates
                if row.report_consumed_at_ms is None
            ],
        )
        plate_decisions = defaultdict(list)
        for round_, count, first_wait, last_wait in rounds:
            decision = _decision_summary(
                round_,
                count,
                first_wait,
                last_wait,
                reply=wms_replies.get((round_.message_id, round_.operation, round_.operation_id)),
            )
            if round_.bin_work_id is not None:
                bin_decisions[round_.task_id, round_.bin_work_id] = decision
            elif round_.source_preparation_action_id is not None:
                subject = (round_.task_id, round_.source_preparation_action_id)
                original = rack_by_action.get(subject)
                if original is None:
                    continue
                job, status = original
                group = rack_groups.setdefault(
                    subject,
                    _group(
                        round_.task_id,
                        status,
                        direction,
                        source_rack_job_id=job.id,
                        source_preparation_action_id=round_.source_preparation_action_id,
                    ),
                )
                group.update(
                    pending=job.pending,
                    work_plan=decision,
                    waiting_for=_decision_wait(decision) if status in ACTIVE else None,
                )
            elif round_.plate_id is not None:
                plate_decisions[round_.task_id, round_.plate_id].append(decision)
        for row, status in plates:
            if row.bin_work_id is not None:
                subject = (row.task_id, row.bin_work_id)
                group = bins_by_key.setdefault(
                    subject, _group(row.task_id, status, direction, bin_work_id=row.bin_work_id)
                )
            else:
                subject = (row.task_id, row.source_preparation_action_id or f"plate:{row.id}")
                group = rack_groups.setdefault(
                    subject,
                    _group(
                        row.task_id,
                        status,
                        direction,
                        source_rack_job_id=row.source_rack_job_id,
                        source_preparation_action_id=row.source_preparation_action_id,
                    ),
                )
            group["pending"] |= row.pending
            grant = grants.get((row.task_id, row.grant_round_id))
            group["plates"].append(
                _plate(
                    row,
                    commands,
                    plate_decisions[row.task_id, row.id],
                    grant,
                    wms_replies.get(
                        (row.report_message_id, report_operation, row.report_operation_id), {}
                    ),
                )
            )
    for row, status in bins:
        subject = row.task_id, row.id
        group = bins_by_key.setdefault(
            subject, _group(row.task_id, status, row.business_type, bin_work_id=row.id)
        )
        release = _command(
            commands,
            row.release_command_code,
            row.release_result_ref,
            row.release_result_snapshot,
            row.release_consumed_at_ms,
        )
        decision = bin_decisions.get(subject)
        waiting = None
        if row.pending and release is not None and row.release_consumed_at_ms is None:
            waiting = _command_wait(release)
        elif row.pending and row.terminal_at_ms is None and row.production_hold_reason is None:
            waiting = _decision_wait(decision)
        group.update(
            bin_code=row.bin_code,
            arrival_id=row.arrival_id,
            scanned_at_ms=row.scanned_at,
            pending=group["pending"] or row.pending,
            hold_reason=row.production_hold_reason,
            terminal_kind=_object(row.terminal_basis).get("kind"),
            release=release,
            work_plan=decision,
            waiting_for=waiting,
        )
    groups = [*bins_by_key.values(), *rack_groups.values()]
    return dict(
        groups=groups,
        rack_jobs=[_rack_snapshot(job, action) for job, action, _, _ in racks],
        returns=[dict(row) for row in returns],
        per_resource_limit=WORK_LIMIT,
        truncated=truncated,
    )


async def _platform_scan_events(session: AsyncSession, line: WorkLine):
    code = line.device_bindings.get("PLATFORM_SCANNER")
    if not code:
        return []
    exchange = EcsHttpExchange
    rows = await session.execute(
        select(
            exchange.id,
            exchange.receipt_id,
            exchange.event_type,
            exchange.started_at,
            exchange.request_wire_state,
            exchange.handling_outcome,
            exchange.request_payload,
        )
        .where(
            exchange.device_code == code,
            exchange.initiator == "PEER",
            exchange.interaction_kind == "EVENT",
            exchange.event_type == "SCAN_COMPLETED",
            exchange.replayed_from_id.is_(None),
            exchange.handling_outcome.is_distinct_from("REPLAYED"),
        )
        .order_by(exchange.started_at.desc(), exchange.id.desc())
        .limit(DEVICE_HISTORY_LIMIT)
    )
    return [
        dict(
            id=str(row.id),
            receipt_id=str(row.receipt_id) if row.receipt_id is not None else None,
            event_type=row.event_type,
            received_at_ms=_utc_ms(row.started_at),
            exchange_id=str(row.id) if row.request_wire_state == "FULL" else None,
            handling_outcome=row.handling_outcome,
            data={
                key: value
                for key, value in _object(row.request_payload).items()
                if key in {"barcode", "location", "scan_revision", "previous_command_code"}
                and type(value) in (str, int)
            },
        )
        for row in rows
    ]


async def _arm_commands(session: AsyncSession, line: WorkLine, role: str, task_id=None):
    code = line.device_bindings.get(role)
    if not code:
        return []

    plate_commands = union_all(
        *(
            select(
                plate.task_id,
                plate.id.label("plate_id"),
                plate.barcode,
                literal(step).label("step"),
                getattr(plate, f"{step}_command_code").label("command_code"),
                getattr(plate, f"{step}_result_ref").label("result_ref"),
                getattr(plate, f"{step}_result_snapshot").label("result_snapshot"),
                getattr(plate, f"{step}_consumed_at_ms").label("consumed_at_ms"),
            )
            .join(AutoTask, AutoTask.task_id == plate.task_id)
            .where(
                AutoTask.work_line_id == line.id,
                AutoTask.owner_domain == OWNER,
                *((AutoTask.task_id == task_id,) if task_id is not None else ()),
            )
            for plate in (AutoInboundPlate, AutoOutboundPlate)
            for step in ("pick", "put")
        )
    ).subquery()
    command = EcsCommand
    rows = (
        await session.execute(
            select(plate_commands, command.created_at)
            .join(command, command.command_code == plate_commands.c.command_code)
            .where(command.owner_domain == OWNER, command.device_code == code)
            .order_by(command.created_at.desc(), command.command_code.desc())
            .limit(DEVICE_HISTORY_LIMIT)
        )
    ).all()
    commands = await _command_metadata(session, {row.command_code for row in rows})
    return [
        dict(
            task_id=row.task_id,
            plate_id=row.plate_id,
            barcode=row.barcode,
            step=row.step,
            created_at_ms=_utc_ms(row.created_at),
            command=_command(
                commands, row.command_code, row.result_ref, row.result_snapshot, row.consumed_at_ms
            ),
        )
        for row in rows
    ]


async def read_snapshot(
    session: AsyncSession, line: WorkLine, sections: set[str], *, task_id: str | None = None
):
    positions = await _positions(session, line) if "positions" in sections else None
    work = await _work(session, line.id, task_id) if "work" in sections else None
    platform_scan = (
        await _platform_scan_events(session, line) if "platform_scan" in sections else None
    )
    arm_commands = {
        section: await _arm_commands(session, line, role, task_id) if section in sections else None
        for section, role in ARM_SECTIONS.items()
    }
    return dict(
        positions=positions,
        work=work,
        platform_scan=platform_scan,
        **arm_commands,
        has_pending_work=bool(
            work
            and (work["rack_jobs"] or work["returns"] or any(g["pending"] for g in work["groups"]))
        ),
        snapshot_revision={
            name: canonical_digest(value)
            for name, value in (
                ("positions", positions),
                ("work", work),
                ("platform_scan", platform_scan),
                *arm_commands.items(),
            )
            if value is not None
        },
    )
