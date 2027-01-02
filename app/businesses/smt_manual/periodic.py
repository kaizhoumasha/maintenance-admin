"""Read-only proofs of external waits. Missing facts always keep the sweep enabled."""

from sqlalchemy import select

from app.businesses._components.bin_roller.rack_flow import (
    applied_preparation,
    evaluate_roller_point,
)
from app.businesses._components.bin_roller.scan_flow import get_scan_result
from app.core.clock import unix_ms

from .models import RACK_COMPLETION_OPERATIONS


async def _awaiting_wms(host, session, message_id, operation, operation_id):
    if not message_id or not operation_id:
        return False
    result = await host.capabilities.wms.get_result(
        session, message_id=message_id, operation=operation, operation_id=operation_id
    )
    return (
        result.availability == "FOUND"
        and result.message_id == message_id
        and result.operation == operation
        and result.operation_id == operation_id
        and result.response_state == "NONE"
        and result.delivery_terminal is False
    )


async def _request_wait(host, session, kind, operation_id, **scope):
    requests = host.repository.tables["request"]
    query = select(requests).filter_by(kind=kind, operation_id=operation_id, **scope)
    row = (await session.execute(query)).mappings().one_or_none()
    return bool(
        row
        and row["state"] == "REQUESTED"
        and row["response"] is None
        and await _awaiting_wms(host, session, row["message_id"], row["operation"], operation_id)
    )


async def _task_wait(host, session, task_id):
    tables = host.repository.tables
    task = await host.repository.task(session, task_id)
    line = task["work_line_id"]
    if task["status"] == "QUEUED":
        tasks = tables["task"].c
        return task["not_before_ms"] is None and await session.scalar(
            select(
                select(tasks.task_id)
                .where(
                    tasks.task_type == "MANUAL",
                    tasks.work_line_id == line,
                    tasks.status.in_(("PREPARING", "EXECUTING")),
                )
                .exists()
            )
        )
    if task["status"] not in ("PREPARING", "EXECUTING"):
        return False
    notices = tables["input"].c
    if await session.scalar(
        select(notices.operation_id)
        .where(
            notices.task_id == task_id,
            notices.state == "PENDING",
            notices.operation.in_(RACK_COMPLETION_OPERATIONS),
        )
        .limit(1)
    ):
        return False
    if not task["prepare_accepted"]:
        return await _request_wait(
            host,
            session,
            "PREPARE",
            task["prepare_operation_id"],
            task_id=task_id,
            work_line_id=line,
            message_id=task["prepare_message_id"],
        )
    # A new plan can introduce local work independently of an existing external wait.
    members = tables["member"].c
    if await session.scalar(
        select(members.rack_assignment_id)
        .where(
            members.task_id == task_id,
            members.kind == "DIRECT",
            members.status == "PENDING",
            members.rack_work_id.is_(None),
        )
        .limit(1)
    ):
        return False
    if task["target_rack"]:
        plan = await host.manual_racks.original_target_plan(session, task)
        if not plan or not plan["target_job_id"] or not plan["target_action_id"]:
            return False
    if task["confirmation_operation_id"]:
        confirmation = await host.repository.confirmation(session, task)
        if confirmation is None or confirmation["due_at_ms"] is not None:
            return False
        if confirmation["state"] == "REQUESTED":
            return await _request_wait(
                host,
                session,
                "COMPLETION_CONFIRM",
                task["confirmation_operation_id"],
                task_id=task_id,
                work_line_id=line,
            )
        if confirmation["decision_code"] == "PLAN_REVISION_STALE":
            return task["plan_revision"] < confirmation["response"]["data"]["current_plan_revision"]
        return confirmation["state"] == "CONFLICT" and confirmation["decision_code"] in (
            "COMPLETION_DELIVERY_TERMINAL",
            "INVALID_COMPLETION_DECISION",
        )
    if task["plan_revision"] == 0:
        return host.first_plan_wait_ms is None
    # Reuse the actual completion gate; a last consumed result can make confirmation due.
    ready, _ = await host._completion_basis(session, task, unix_ms(host.capabilities.wms.clock()))
    return not ready


def _awaiting_transport(result):
    return (
        result.availability == "FOUND"
        and result.submission_state == "AVAILABLE"
        and result.submission_delivery_status in ("PENDING", "SENDING", "DONE", "EXPIRED")
        and result.submission_http_status not in (409, 422)
        and result.outcome is None
        and not result.has_pending_outcome
        and result.position_observation is None
    )


def _same_motion(action, result):
    return (
        result is not None
        and not result.has_pending_outcome
        and result.outcome == action.outcome
        and result.position_observation == action.position_observation
        and result.outcome_revision == action.outcome_revision
    )


async def _rack_wait(host, session, job_id):
    job = await host.rack_dispatch.progress(session, job_id=job_id)
    if not job or not job.pending or job.state == "CLOSED_BY_SCOPE":
        return False
    if not job.actions:
        origin = job.origin
        if (
            job.state != "ACTIVE"
            or job.release_requested
            or job.current_action_id
            or job.review_reason
            or job.admission_order is None
            or not origin.caller
            or origin.resources is None
            or origin.source_kind not in ("ROLLER_ORDINARY", "MANUAL_RETURN")
            or not await host.rack_dispatch.at_entry_capacity(session, origin)
        ):
            return False
        if origin.source_kind == "ROLLER_ORDINARY":
            demand, handoff = await evaluate_roller_point(host.roller, session, job)
        else:
            demand, handoff = await host.manual_racks.evaluate_manual_point(session, job)
        return demand.state == "CONTINUE" and handoff.state == "CLEAR"
    action = job.actions[-1]
    if action.id != job.current_action_id:
        return False
    # RackDispatch refreshes earlier preparations before consuming the next decision.
    for prior in job.actions[:-1]:
        if prior.kind in ("ENTER", "ROTATE") and prior.phase != "WITHDRAWN":
            previous = await host.rack_dispatch.final_result(
                session, job_id=job.id, action_id=prior.id
            )
            if not _same_motion(prior, previous):
                return False
    if action.kind == "DEPARTURE_DECIDE":
        return action.phase == "REGISTERED" and await _awaiting_wms(
            host, session, action.message_id, action.operation, action.decision_operation_id
        )
    result = await host.rack_dispatch.final_result(session, job_id=job_id, action_id=action.id)
    if (
        not result
        or result.submission_message_id != action.submit_message_id
        or result.submission_target != action.submit_target
    ):
        return False
    if action.phase == "REGISTERED":
        if not _awaiting_transport(result):
            return False
        if action.kind == "DEPART" or (
            action.kind == "ROTATE" and action.template == "CTU02" and not action.acceptance_basis
        ):
            # The public reader validates both saved ACKs and original response bytes.
            acceptance = await host.capabilities.transport.get_submission_acceptance(
                session,
                transport_task_id=action.transport_task_id,
                client_request_id=action.client_request_id,
                caller=action.caller,
            )
            return acceptance.state == "MISSING"
        if (
            action.kind == "ENTER"
            and job.origin.source_kind == "MANUAL_RETURN"
            and result.submission_delivery_uncertain
        ):
            # Cancellation can consume a retained rejection even after the outbox expired.
            members = host.repository.tables["member"].c
            cancelled = await session.scalar(
                select(members.rack_assignment_id)
                .where(
                    members.rack_work_id == job.id,
                    members.preparation_action_id == action.id,
                    members.status == "CANCELLED",
                    members.cancelled_operation_id.is_not(None),
                )
                .limit(1)
            )
            if cancelled and await host.rack_dispatch.retained_uncertain_rejection(
                session, action, result
            ):
                return False
        return action.kind in ("ENTER", "ROTATE") and not job.release_requested
    if job.release_requested or not _same_motion(action, result):
        return False
    if action.phase == "REVIEW":
        return (
            job.review_reason == "UNRESOLVED_EXECUTION"
            and bool((action.outcome or {}).get("position_unknown"))
            and not action.actual_position
        )
    if not applied_preparation(job):
        return False
    if job.origin.source_kind == "MANUAL_RETURN":
        member = host.repository.tables["member"].c
        return await session.scalar(
            select(
                select(member.rack_assignment_id)
                .where(
                    member.rack_work_id == job.id,
                    member.preparation_action_id == action.id,
                    member.status.in_(("PENDING", "STARTED")),
                )
                .exists()
            )
        )
    if job.origin.source_kind == "MANUAL_TRANSFER":
        demand, handoff = await host.manual_racks.evaluate_manual_point(session, job)
        return demand.state == "CONTINUE" and handoff.state != "UNKNOWN"
    face = host.roller.tables["face_work"].c
    # The corresponding face must itself prove that it is blocked below.
    return await session.scalar(
        select(
            select(face.id)
            .where(
                face.owner_domain == "smt_manual",
                face.rack_job_id == job.id,
                face.closed_at.is_(None),
                face.preparation_action_id == action.id,
                face.phase != "WAIT_RACK",
            )
            .exists()
        )
    )


async def _face_wait(host, session, face):
    if not face["rack_job_id"] or face["demand_state"] == "WITHDRAWN":
        return False
    phase = face["phase"]
    job = await host.rack_dispatch.progress(session, job_id=face["rack_job_id"])
    if not job or not job.pending or job.origin.rack_id != face["rack_id"]:
        return False
    if not job.actions:
        # The same snapshot always checks the pending RACK_CYCLE for capacity.
        return (
            phase == "WAIT_RACK"
            and face["purpose"] == "SUPPLY"
            and face["demand_state"] == "ACTIVE"
            and not face["preparation_action_id"]
            and job.origin.source_kind == "ROLLER_ORDINARY"
            and job.origin.task_id == face["scope_id"]
            and job.origin.work_line_id == face["work_line_id"]
        )
    if phase == "WAIT_RACK":
        # RACK_CYCLE independently checks the latest original Result.
        move = job.actions[-1]
        return move.kind in ("ENTER", "ROTATE") and move.phase == "REGISTERED"
    if phase in ("WAIT_FEED_DECISION", "WAIT_RETURN_DECISION"):
        from app.businesses._components.bin_roller.request.bin_inbound_batch_v1 import (
            OPERATION as FEED,
        )
        from app.businesses._components.bin_roller.request.bin_return_batch_v1 import (
            OPERATION as RETURN,
        )

        prefix, operation = ("feed", FEED) if phase == "WAIT_FEED_DECISION" else ("return", RETURN)
        return await _awaiting_wms(
            host, session, face[prefix + "_message_id"], operation, face[prefix + "_operation_id"]
        )
    if phase not in ("FEED_MOVE", "RETURN_MOVE") or not job.origin.caller:
        return False
    result = await host.capabilities.transport.get_result(
        session,
        transport_task_id=face["current_transport_task_id"],
        client_request_id=face["current_client_request_id"],
        caller=job.origin.caller,
    )
    return (
        _awaiting_transport(result)
        and result.owner_domain == "smt_manual"
        and result.cycle_id == job.id
        and result.kind == "BIN_MOVE"
        and result.transport_task_id == face["current_transport_task_id"]
        and result.client_request_id == face["current_client_request_id"]
    )


async def _return_wait(host, session, row):
    for point in ("scan3", "scan4"):
        code = row[point + "_command_code"]
        if code and not row[point + "_consumed_result_id"]:
            view = await get_scan_result(host.roller, session, code)
            if not view or view.result is not None:
                return False
    if row["return_state"] == "WAITING":
        return True
    if row["return_state"] == "READY":
        # DRAIN must also prove the same line is blocked.
        lines = host.roller.tables["workline_state"].c
        return row["is_current"] and await session.scalar(
            select(
                select(lines.line_run_id)
                .where(
                    lines.owner_domain == row["owner_domain"],
                    lines.work_line_id == row["work_line_id"],
                    lines.line_run_id.is_not(None),
                )
                .exists()
            )
        )
    if row["return_state"] in ("ALLOCATING", "MOVING"):
        faces = host.roller.tables["face_work"].c
        return await session.scalar(
            select(
                select(faces.id)
                .where(
                    faces.id == row["selected_face_work_id"],
                    faces.step_id == row["selected_step_id"],
                    faces.closed_at.is_(None),
                    faces.owner_domain == "smt_manual",
                    faces.work_line_id == row["work_line_id"],
                )
                .exists()
            )
        )
    return False


async def external_wait(host, session, kind, identity):
    if kind == "TASK":
        return await _task_wait(host, session, identity)
    if kind == "MANUAL_BIN":
        bins = host.repository.tables["manual_bin"]
        work = (
            (await session.execute(select(bins).where(bins.c.arrival_id == identity)))
            .mappings()
            .one()
        )
        return work["state"] == "ADMISSION_PENDING" and await _request_wait(
            host,
            session,
            "BIN_ADMISSION",
            work["admission_operation_id"],
            arrival_id=identity,
            task_id=work["task_id"],
            work_line_id=work["work_line_id"],
        )
    if kind == "RACK_REPORT":
        return await _request_wait(host, session, "RACK_ARRIVAL_REPORT", identity)
    if kind in ("MANUAL_RACK", "RACK_CYCLE"):
        return await _rack_wait(host, session, identity)
    roller = host.roller
    if kind in ("PASSAGE", "SCAN2_RELEASE"):
        read = roller.get_scan_result if kind == "PASSAGE" else roller.get_scan2_release_result
        view = await read(session, arrival_id=identity)
        return view is not None and view.result is None
    if kind == "FACE":
        return await _face_wait(
            host, session, await roller.original_record(session, "face_work", identity)
        )
    if kind == "RETURN":
        return await _return_wait(
            host, session, await roller.original_record(session, "bin_return", identity)
        )
    if kind == "DRAIN":
        lines = roller.tables["workline_state"]
        line = (
            (
                await session.execute(
                    select(lines).filter_by(owner_domain="smt_manual", line_run_id=identity)
                )
            )
            .mappings()
            .one_or_none()
        )
        if not line or line["drain_retry_at"] is not None:
            return False
        from app.businesses._components.bin_roller import return_flow

        if line["drain_phase"] == "USING":
            manifest = await return_flow.read_drain_manifest(roller, session, line)
            cursor = line["candidate_cursor"]
            if not manifest or cursor is None or not 0 <= cursor < len(manifest.get("racks", ())):
                return False
            jobs = await roller.rack_dispatch.jobs(
                session,
                work_line_id=line["work_line_id"],
                source_kinds=("ROLLER_DRAIN",),
                source_ref=line["drain_operation_id"],
            )
            matches = [j for j in jobs if j.origin.rack_id == manifest["racks"][cursor]["rack_id"]]
            # Only a pending original is also checked by RACK_CYCLE.
            return len(matches) == 1 and matches[0].pending
        if line["drain_phase"] == "REQUESTED":
            return await _awaiting_wms(
                host,
                session,
                line["drain_message_id"],
                return_flow.DRAIN_OPERATION,
                line["drain_operation_id"],
            )
        if line["drain_phase"] == "IDLE":
            return await return_flow._has_direct_box_move(
                session, roller.repository(line["work_line_id"])
            )
    return False
