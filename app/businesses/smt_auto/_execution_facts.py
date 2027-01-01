"""Shared AUTO fact reads; callers retain their transactions and business decisions."""

from pydantic import ValidationError

from app.businesses._components.sorting_task.contracts import CompletionDecision, PrepareAccepted
from app.businesses._shared.exception_notify import ExceptionNotify, ExceptionNotifyResult
from app.core.strict_json import canonical_digest
from app.integrations.ecs_command.contracts import ResultEnvelope


def accepted_prepare(task, requests):
    original = [r for r in requests if r.task_id == task.task_id and r.purpose == "PREPARE"]
    if len(original) != 1:
        return False
    request = original[0]
    if (
        request.operation != "sorting.task.prepare@v1"
        or request.unresolved
        or request.consumed_at_ms is None
        or request.request_data != {"task_id": task.task_id, "workline_code": task.workline_code}
        or not isinstance(request.response_snapshot, dict)
    ):
        return False
    response = request.response_snapshot
    try:
        PrepareAccepted.parse(
            response.get("http_status"), response.get("code"), response.get("data")
        )
    except (ValueError, TypeError):
        return False
    return True


async def confirmed_completion(requests, session, task, original):
    """Check the original envelope and raw snapshot, then parse only contract fields."""
    if (
        original.operation != "sorting.task.completion_confirm@v1"
        or original.requested_plan_revision != task.plan_revision
        or original.request_data
        != {"task_id": task.task_id, "last_applied_plan_revision": task.plan_revision}
    ):
        return False
    result = await requests.get_result(
        session,
        message_id=original.message_id,
        operation=original.operation,
        operation_id=original.operation_id,
    )
    if (
        (result.message_id, result.operation, result.operation_id)
        != (original.message_id, original.operation, original.operation_id)
        or result.availability != "FOUND"
        or result.response_state != "VALID"
        or original.response_snapshot
        != dict(
            http_status=result.http_status,
            code=result.response_code,
            timestamp=result.response_timestamp,
            data=result.response_data,
        )
    ):
        return False
    try:
        decision = CompletionDecision.parse(
            result.http_status, result.response_code, result.response_data
        )
    except (ValueError, TypeError):
        return False
    return decision.result == "COMPLETED"


def plans_contiguous(task, inputs):
    rows = [r for r in inputs if r.task_id == task.task_id and r.applied_plan_revision is not None]
    return sorted(r.applied_plan_revision for r in rows) == list(
        range(1, task.plan_revision + 1)
    ) and all(
        r.disposition == "APPLIED" and r.operation == "sorting.task.plan_delta@v1" for r in rows
    )


class NeedsExceptionHandling(Exception):
    """Only normal advancement may register or settle an exception notification."""


async def observe_arm_result(ecs, session, plate, phase, *, owner):
    if getattr(plate, f"{phase}_consumed_at_ms") is not None:
        return
    view = await ecs.get_by_call(session, owner=owner, call_key=getattr(plate, f"{phase}_call_key"))
    snapshot = (
        plate.target_snapshot
        if phase == "put" and plate.flow_kind == "PUTAWAY"
        else plate.source_arrival_snapshot
    )
    command = (snapshot or {}).get(f"{phase}_command", {})
    if (
        view is None
        or view.command_code != getattr(plate, f"{phase}_command_code")
        or view.device_code != command.get("device_code")
        or view.task_type != "PICK_AND_PUT"
    ):
        return
    if view.result is None:
        if view.status == "UNKNOWN" or view.hold_reason or view.needs_reconciliation:
            setattr(plate, f"{phase}_state", "UNKNOWN")
            plate.execution_state = "UNKNOWN"
        elif view.ack_received:
            setattr(plate, f"{phase}_state", "SENT")
        return
    result = ResultEnvelope.model_validate(view.result).model_dump()
    if (
        result["command_code"] != view.command_code
        or result["device_code"] != view.device_code
        or view.hold_reason
        or (view.status, result["result"]) not in (("SUCCEEDED", "SUCCESS"), ("FAILED", "FAILED"))
    ):
        return
    if view.status == "FAILED":
        setattr(plate, f"{phase}_state", "FAILED")
        plate.execution_state = "FAILED"
        plate.physical_failure_code = (result.get("error_detail") or {}).get("code") or result[
            "data"
        ].get("pick_and_put_result")
        plate.physical_failure_basis = result
    setattr(plate, f"{phase}_result_snapshot", result)
    setattr(plate, f"{phase}_result_ref", canonical_digest(result))


async def notification_cleared(ecs, session, owner, notify):
    view = await ecs.get_command(session, owner=owner, command_code=notify["command_code"])
    if (
        view is None
        or view.command_code != notify["command_code"]
        or view.task_type != "EXCEPTION_NOTIFY"
        or view.device_code != notify["device_code"]
        or view.status != "SUCCEEDED"
        or view.hold_reason
        or not view.result
        or view.result.get("result") != "SUCCESS"
    ):
        return False
    try:
        return ExceptionNotifyResult.model_validate(view.result.get("data")).resolution == "CLEARED"
    except ValidationError:
        return False


async def ensure_exception_cleared(ecs, session, plate, *, owner, command_code, device_code):
    if plate.parent_cancelled_at_ms is not None:
        # Cancellation drains already registered notifications in the owning flow.
        return False
    # Rack and completion evidence readers can reach this path via earlier arm failures.
    if session.info.get("smt_auto_periodic_check"):
        raise NeedsExceptionHandling
    snapshot = dict(plate.source_arrival_snapshot or {})
    notify = snapshot.get("exception_notify")
    if notify is not None:
        if await notification_cleared(ecs, session, owner, notify):
            plate.pending = False
            return True
        return False
    try:
        command = await ecs.create(
            session,
            owner=owner,
            call_key=f"{plate.task_id}:EXCEPTION_NOTIFY:{command_code}",
            device_code=device_code,
            timeout_ms=0,
            command=ExceptionNotify(
                exception_code="PICK_AND_PUT_FAILED",
                action_required="MANUAL_CHECK",
                source_command_code=command_code,
            ),
        )
    except (LookupError, ValueError):
        return False
    snapshot["exception_notify"] = {
        "command_code": command.command_code,
        "device_code": device_code,
        "source_command_code": command_code,
    }
    plate.source_arrival_snapshot = snapshot
    return False


async def read_decision(requests, session, round_):
    result = await requests.get_result(
        session,
        message_id=round_.message_id,
        operation=round_.operation,
        operation_id=round_.operation_id,
    )
    if (
        (result.message_id, result.operation, result.operation_id)
        != (round_.message_id, round_.operation, round_.operation_id)
        or result.availability != "FOUND"
        or result.response_state != "VALID"
        or (result.http_status, result.response_code) != (200, "DECIDED")
    ):
        return None
    return result


async def arrival_is_open(roller, session, work):
    if roller is None:
        return False
    original = await roller.original_arrival(session, work.arrival_id)
    return (
        original.get("work_line_id") == work.work_line_id
        and original.get("task_id") == work.task_id
        and original.get("bin_code") == work.bin_code
        and original.get("raw_bin_code") == work.raw_bin_code
        and original.get("device_code") == work.device_code
        and original.get("scanned_at") == work.scanned_at
        and original.get("closed_at") is None
        and original.get("scan2_event_id") is not None
        and original.get("release_command_code") is None
    )


async def read_movement_report(requests, session, plate, operation, *, consuming=False):
    report = await requests.get_result(
        session,
        message_id=plate.report_message_id,
        operation=operation,
        operation_id=plate.report_operation_id,
    )
    identity = (report.message_id, report.operation, report.operation_id)
    if identity != (
        plate.report_message_id,
        operation,
        plate.report_operation_id,
    ) or report.availability in ("IDENTITY_MISMATCH", "INVALID"):
        if consuming:
            plate.report_state = "CONFLICT"
            plate.review_reason = "REPORT_IDENTITY_CONFLICT"
            plate.business_status = "REVIEW"
            plate.pending = False
        return None
    if (
        report.availability == "FOUND"
        and report.response_state == "VALID"
        and report.http_status == 200
        and report.response_code in ("RECORDED", "DUPLICATE")
        and report.response_data == {}
    ):
        return report
    if consuming and (report.delivery_terminal or report.delivery_uncertain):
        plate.report_state = "UNKNOWN"
    return None
