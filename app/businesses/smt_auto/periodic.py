"""Conservative read-only proofs for outbound BIN work. Unknown paths keep scanning."""

from sqlalchemy import select
from sqlalchemy.orm import aliased

from app.businesses._components.bin_roller.feed_flow import move_result_state
from app.businesses._components.bin_roller.rack_flow import (
    applied_preparation,
    evaluate_roller_point,
)
from app.businesses._shared.periodic import awaiting_result

from ._execution_facts import arrival_is_open
from .models import (
    AutoBinWork,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoOutboundSourceMember,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)
from .roller_ports import matching_arrival


async def _task_wait(host, session, task, now_ms):
    if (
        task.status != "EXECUTING"
        or task.business_type != "outbound"
        or not task.plan_revision
        or task.next_check_at_ms is not None
        or task.confirmation_next_check_at_ms is not None
        or not await host.ports.prepared(session, task)
    ):
        return False
    # TASK also prepares return/target racks and resumes work held for confirmation.
    for model, condition in (
        (
            AutoTaskRequest,
            AutoTaskRequest.unresolved | AutoTaskRequest.next_eligible_at_ms.is_not(None),
        ),
        (AutoOutboundSourceMember, AutoOutboundSourceMember.terminal_basis.is_(None)),
        (AutoBinWork, AutoBinWork.production_hold_reason.is_not(None)),
        (
            AutoOutboundPlate,
            AutoOutboundPlate.final_decision_round_id.is_not(None)
            & AutoOutboundPlate.put_call_key.is_(None),
        ),
    ):
        if await session.scalar(
            select(model.id).where(model.task_id == task.task_id, condition).limit(1)
        ):
            return False
    inputs = (
        await session.scalars(
            select(AutoTaskInput)
            .where(AutoTaskInput.task_id == task.task_id)
            .order_by(AutoTaskInput.applied_plan_revision)
        )
    ).all()
    plans = [i for i in inputs if i.applied_plan_revision is not None]
    if any(i.disposition == "BLOCKED" for i in inputs) or [
        i.applied_plan_revision for i in plans
    ] != list(range(1, task.plan_revision + 1)):
        return False
    first = next((p for p in plans if p.effective_request.get("target_rack")), None)
    if first and not (first.target_job_id and first.target_preparation_action_id):
        return False
    # A consumed WAIT keeps its deadline until the successor round exists.
    decision = AutoOutboundDecisionRound
    successor = aliased(decision)
    if await session.scalar(
        select(decision.id)
        .where(
            decision.task_id == task.task_id,
            decision.unresolved
            | (
                decision.next_eligible_at_ms.is_not(None)
                & ~select(successor.id).where(successor.previous_round_id == decision.id).exists()
            ),
        )
        .limit(1)
    ):
        return False
    return await host.task_flow._basis(session, task, now_ms) is None


async def _plate_wait(host, session, plate):
    snapshot = plate.source_arrival_snapshot
    if (
        not plate.bin_work_id
        or plate.next_check_at_ms is not None
        or plate.report_message_id is not None
        or plate.empty_observation is not None
        or snapshot.get("pending_platform_scan")
        or snapshot.get("exception_notify")
    ):
        return False
    # An unissued successor may become runnable on PUT ACK alone.
    phase = "put" if plate.put_command_code else "pick"
    command = snapshot.get(phase + "_command") or {}
    call = getattr(plate, phase + "_call_key")
    if not call or not command.get("device_code") or getattr(plate, phase + "_result_ref"):
        return False
    if phase == "pick" and (
        plate.scanned_at_ms is not None or command.get("platform_scan_event_id")
    ):
        return False
    view = await host.capabilities.ecs.get_by_call(
        session, owner=host.roller.context, call_key=call
    )
    return (
        awaiting_result(view, getattr(plate, phase + "_command_code"))
        and view.device_code == command["device_code"]
        and view.task_type == "PICK_AND_PUT"
    )


def _awaiting_transport(result):
    return (
        result.submission_state == "AVAILABLE"
        and result.submission_delivery_status == "DONE"
        and result.closure == "OPEN"
        and result.closure_reason == "AWAITING_RESULT"
        and not result.has_pending_outcome
        and result.outcome is None
        and result.position_observation is None
    )


async def _rack_wait(host, session, job, faces):
    if not job or not job.pending or job.state != "ACTIVE" or job.release_requested:
        return False
    ordinary = job.origin.source_kind == "ROLLER_ORDINARY"
    if ordinary:
        if not faces:
            return False
        demand, handoff = await evaluate_roller_point(host.roller, session, job)
    elif job.origin.source_kind == "AUTO_OUTBOUND_TARGET":
        demand, handoff = await host.racks.facts(session, job_id=job.id)
    else:
        return False
    if demand.state != "CONTINUE" or handoff.state == "UNKNOWN":
        return False
    if not job.actions:
        return (
            ordinary
            and handoff.state == "CLEAR"
            and not job.review_reason
            and not job.current_action_id
            and job.admission_order is not None
            and await host.dispatch.at_entry_capacity(session, job.origin)
        )
    # A revised result for an earlier position can also make the cycle runnable.
    for action in job.actions:
        if action.kind not in ("ENTER", "ROTATE") or action.due_at_ms is not None:
            return False
        result = await host.dispatch.final_result(session, job_id=job.id, action_id=action.id)
        if (
            not result
            or result.has_pending_outcome
            or result.submission_message_id != action.submit_message_id
            or result.submission_target != action.submit_target
            or result.outcome_revision != action.outcome_revision
            or result.outcome != action.outcome
            or result.position_observation != action.position_observation
        ):
            return False
        if action.phase == "REGISTERED":
            return (
                action.id == job.current_action_id == job.actions[-1].id
                and action.kind == "ENTER"
                and _awaiting_transport(result)
            )
        if action.phase != "APPLIED":
            return False
    if not applied_preparation(job):
        return False
    if ordinary:
        return any(
            f["preparation_action_id"] == job.current_action_id and f["phase"] == "FEED_MOVE"
            for f in faces
        )
    return True


async def _face_wait(host, session, face, job):
    if (
        not job
        or face["purpose"] != "SUPPLY"
        or face["demand_state"] != "ACTIVE"
        or job.origin.rack_id != face["rack_id"]
        or job.origin.task_id != face["scope_id"]
        or job.origin.work_line_id != face["work_line_id"]
        or face["review_reason"]
    ):
        return False
    if face["phase"] == "WAIT_RACK":
        return not job.actions or job.actions[-1].phase == "REGISTERED"
    if face["phase"] != "FEED_MOVE" or face["preparation_action_id"] != job.current_action_id:
        return False
    task_id, client_id = face["current_transport_task_id"], face["current_client_request_id"]
    result = await host.capabilities.transport.get_result(
        session, transport_task_id=task_id, client_request_id=client_id, caller=job.origin.caller
    )
    return (
        _awaiting_transport(result)
        and move_result_state(
            result,
            owner=host.roller.context.domain,
            task_id=task_id,
            client_id=client_id,
            caller=job.origin.caller,
            cycle_id=job.id,
        )
        == "WAITING"
    )


def _ids(pending, kind):
    if kind in pending.kinds():
        while page := pending.read_batch(kind, 100):
            yield from page


async def external_wait(host, session, pending, now_ms):
    supported = {
        "TASK",
        "OUTBOUND_PLATE",
        "BIN",
        "BIN_RELEASE_RESULT",
        "PASSAGE",
        "SCAN2_RELEASE",
        "RACK",
        "FACE",
        "RACK_CYCLE",
    }
    if set(pending.kinds()) - supported:
        return False
    for kind in ("PASSAGE", "SCAN2_RELEASE"):
        for identity in _ids(pending, kind):
            row = await host.roller.original_record(session, "bin_passage", identity)
            scan = kind == "PASSAGE"
            read = host.roller.get_scan_result if scan else host.roller.get_scan2_release_result
            view = await read(session, arrival_id=identity)
            if not awaiting_result(
                view, row["scan1_command_code" if scan else "release_command_code"]
            ):
                return False
            if view.task_type not in (
                ("MOVE_FORWARD", "MOVE_RIGHT") if scan else ("MOVE_FORWARD",)
            ):
                return False
    waiting_tasks = set()
    waiting_bins = set()
    for key in _ids(pending, "OUTBOUND_PLATE"):
        plate = await session.get(AutoOutboundPlate, key)
        if not await _plate_wait(host, session, plate):
            return False
        waiting_bins.add((plate.task_id, plate.bin_work_id))
    releases = set(_ids(pending, "BIN_RELEASE_RESULT"))
    for key in _ids(pending, "BIN"):
        work = await session.get(AutoBinWork, key)
        if work.normal_plan_due or work.next_check_at_ms is not None or work.production_hold_reason:
            return False
        if key in releases:
            releases.remove(key)
            if not await matching_arrival(host.roller, session, work):
                return False
            view = await host.roller.get_scan2_release_result(session, arrival_id=work.arrival_id)
            if (
                not awaiting_result(view, work.release_command_code)
                or view.device_code != work.device_code
                or view.task_type != "MOVE_FORWARD"
            ):
                return False
        elif (
            (work.task_id, work.id) not in waiting_bins
            or work.association != "TASK"
            or work.business_type != "outbound"
            or work.terminal_basis
            or work.release_command_code
            or not await arrival_is_open(host.roller, session, work)
            or await host.task_flow._bin_terminal(session, work, for_release=True)
        ):
            return False
        waiting_bins.discard((work.task_id, work.id))
        if work.task_id:
            waiting_tasks.add(work.task_id)
    if waiting_bins or releases:
        return False
    faces = {}
    for identity in _ids(pending, "FACE"):
        face = await host.roller.original_record(session, "face_work", identity)
        faces.setdefault(face["rack_job_id"], []).append(face)
    for kind in ("RACK", "RACK_CYCLE"):
        for key in _ids(pending, kind):
            job = await host.dispatch.progress(session, job_id=key)
            group = faces.pop(key, [])
            if not await _rack_wait(host, session, job, group):
                return False
            for face in group:
                if not await _face_wait(host, session, face, job):
                    return False
                waiting_tasks.add(face["scope_id"])
    if faces:
        return False
    for key in _ids(pending, "TASK"):
        if key not in waiting_tasks or not await _task_wait(
            host, session, await session.get(AutoTask, key), now_ms
        ):
            return False
    return True
