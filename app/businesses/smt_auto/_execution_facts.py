"""Shared AUTO fact reads; callers retain their transactions and business decisions."""

from pydantic import ValidationError

from app.businesses._components.sorting_task.contracts import PrepareAccepted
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
    view = await ecs.get_by_call(session, owner=owner, call_key=getattr(plate, f"{phase}_call_key"))
    if (
        view is None
        or view.command_code != getattr(plate, f"{phase}_command_code")
        or view.result is None
    ):
        return
    result = ResultEnvelope.model_validate(view.result).model_dump()
    setattr(plate, f"{phase}_result_snapshot", result)
    setattr(plate, f"{phase}_result_ref", canonical_digest(result))


async def ensure_exception_cleared(ecs, session, plate, *, owner, command_code, device_code):
    # Rack and completion evidence readers can reach this path via earlier arm failures.
    if session.info.get("smt_auto_periodic_check"):
        raise NeedsExceptionHandling
    snapshot = dict(plate.source_arrival_snapshot or {})
    notify = snapshot.get("exception_notify")
    if notify is not None:
        view = await ecs.get_command(session, owner=owner, command_code=notify.get("command_code"))
        if view is not None and view.result and view.result.get("result") == "SUCCESS":
            try:
                resolution = ExceptionNotifyResult.model_validate(view.result.get("data"))
            except ValidationError:
                resolution = None
            if resolution is not None and resolution.resolution == "CLEARED":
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
