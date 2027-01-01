"""Material transitions operate on evidence validated by the owning flow."""

from app.core.strict_json import canonical_digest


def grant_fields(task, grant, revision):
    return dict(
        work_line_id=task.work_line_id,
        workline_code=task.workline_code,
        task_type=task.task_type,
        plan_revision=revision,
        grant_operation_id=grant.operation_id,
    )


def decision_requested(material, decision):
    if material.final_decision_round_id is not None or material.parent_cancelled_at_ms is not None:
        raise ValueError("material cannot request another decision")
    if material.current_decision_round_id == decision.id:
        return
    material.current_decision_round_id = decision.id
    material.decision_attempt_count += 1
    material.decision_operation_id = decision.operation_id
    material.decision_message_id = decision.message_id
    material.decision_state = "PENDING"
    material.decision_next_eligible_at_ms = None
    material.execution_state = "AT_SCAN"
    material.pick_state = "SUCCEEDED"
    command = material.source_arrival_snapshot.get("pick_command", {})
    material.platform_scan_revision = command.get("platform_scan_revision", 1)
    event_id = command.get("platform_scan_event_id")
    material.platform_scan_event_ref = str(event_id) if event_id is not None else None
    material.scan_event_ref = material.platform_scan_event_ref or material.pick_result_ref
    material.thickness_mm = decision.request_data["thickness_mm"]
    scan = {key: decision.request_data[key] for key in ("barcode", "scanned_at", "thickness_mm")}
    if material.scan_basis != scan:
        material.scan_attempt_count += 1
        material.scan_revision = material.scan_attempt_count
        material.scan_basis = scan


def decision_received(material, decision):
    if decision.task_id != material.task_id or decision.plate_id != material.id:
        raise ValueError("decision subject mismatch")
    if material.final_decision_round_id not in (None, decision.id):
        raise ValueError("material already decided")
    data = decision.response_snapshot["data"]
    if data["result"] == "WAIT":
        material.decision_state = "WAITING"
        material.decision_next_eligible_at_ms = decision.next_eligible_at_ms
        return
    inbound = material.flow_kind == "PUTAWAY"
    code = data.get("business_exception_code")
    material.business_exception_code = (
        code if data["result"] == "REJECT" and isinstance(code, str) else None
    )
    material.source_disposition = (
        data.get("source_disposition") if data["result"] == "REJECT" else None
    )
    if (
        inbound
        and data["result"] == "REJECT"
        and material.business_exception_code == "BARCODE_INVALID"
    ):
        material.decision_state = "BARCODE_RESCAN"
        return
    if data["result"] == "REJECT":
        material.decision_state = "REJECTED"
        target = data["ng_locator"]
        material.target_kind = "NG_ZONE"
        material.target_zone_code = target["zone_code"]
    elif data["result"] == "ACCEPT":
        material.decision_state = "ACCEPTED"
        target = data["target" if inbound else "target_locator"]
        material.target_kind = "BIN_CELL" if inbound else "RACK_SLOT"
        for key in ("bin_code", "cell_id") if inbound else ("rack_id", "rack_face", "slot_id"):
            setattr(material, f"target_{key}", target[key])
        material.target_params = target
        if not inbound:
            material.target_preparation = data.get("target_preparation")
    else:
        raise ValueError("nonterminal material decision")
    material.target_locator_snapshot = target
    material.target_preparation_state = "PENDING" if material.target_preparation else "NOT_REQUIRED"
    material.execution_state = "TARGET_PREPARING" if material.target_preparation else "PUT_PENDING"
    material.report_required = not inbound or data["result"] == "ACCEPT"
    material.report_state = "PENDING" if material.report_required else "NOT_REQUIRED"


def command_created(material, phase, code):
    if material.parent_cancelled_at_ms is not None or material.business_status != "OPEN":
        raise ValueError("stopped material")
    if phase == "pick" and material.execution_state == "NOT_STARTED":
        material.pick_command_code = code
        material.pick_state = "PENDING"
        material.execution_state = "PICKING"
    elif phase == "put" and material.execution_state in ("PUT_PENDING", "TARGET_PREPARING"):
        if material.target_preparation and not material.target_preparation_action_id:
            raise ValueError("missing target preparation")
        if material.target_preparation:
            material.target_preparation_state = "APPLIED"
        material.put_command_code = code
        material.put_state = "PENDING"
        material.execution_state = "PUTTING"
    else:
        raise ValueError("invalid command transition")


def put_succeeded(material, result, now_ms):
    if material.put_consumed_at_ms is not None:
        return
    if (
        result.command_code != material.put_command_code
        or result.result != "SUCCESS"
        or result.data.get("actual_qty") != 1
        or result.data.get("pick_and_put_result") != "PUT_FINISHED"
    ):
        raise ValueError("invalid put evidence")
    material.put_consumed_at_ms = now_ms
    material.put_result_snapshot = result.model_dump()
    material.put_result_ref = canonical_digest(material.put_result_snapshot)
    material.execution_state = "PUT_SUCCEEDED"
    material.put_state = "SUCCEEDED"
    if not material.report_required and material.parent_cancelled_at_ms is None:
        complete(material, now_ms)


def complete(material, now_ms):
    if material.business_status != "OPEN":
        return
    if material.empty_observation is not None and material.physical_closure_basis:
        basis = material.physical_closure_basis
    else:
        if material.execution_state != "PUT_SUCCEEDED" or material.put_consumed_at_ms is None:
            raise ValueError("unverified put")
        basis = {"put_result_ref": material.put_result_ref}
        if material.report_required:
            code = (material.report_response or {}).get("code")
            if code not in ("RECORDED", "DUPLICATE") or material.report_consumed_at_ms is None:
                raise ValueError("missing report")
            basis["report_operation_id"] = material.report_operation_id
    if material.review_reason:
        material.business_status = "REVIEW"
        return
    material.business_status = "COMPLETED"
    material.completed_at_ms = now_ms
    material.completion_basis = basis
    material.direct_obligations_closed_at_ms = now_ms


def finish_cancel(material, now_ms, *, unresolved=False):
    if material.business_status == "COMPLETED":
        material.pending = unresolved
        return
    if material.business_status != "OPEN":
        return
    if material.report_message_id is None:
        material.report_required = False
        material.report_state = "NOT_REQUIRED"
    notify = (material.source_arrival_snapshot or {}).get("exception_notify")
    material.pending = bool(
        unresolved
        or (notify and notify.get("consumed_at_ms") is None)
        or (material.pick_command_code and material.pick_consumed_at_ms is None)
        or (material.put_command_code and material.put_consumed_at_ms is None)
        or (material.report_message_id and material.report_consumed_at_ms is None)
    )
    if not material.pending:
        if material.review_reason:
            material.business_status = "REVIEW"
            return
        material.business_status = "CANCELLED"
        material.direct_obligations_closed_at_ms = now_ms


def cancelled_and_drained(material):
    return (
        material.parent_cancelled_at_ms is not None
        and material.business_status == "CANCELLED"
        and not material.pending
        and material.direct_obligations_closed_at_ms is not None
    )


def record_report(material, report, now_ms):
    material.report_response = dict(
        http_status=report.http_status,
        code=report.response_code,
        timestamp=report.response_timestamp,
        data=report.response_data,
    )
    material.report_consumed_at_ms = now_ms
    material.report_state = report.response_code
    material.report_basis = material.report_response
    material.report_response_ref = canonical_digest(material.report_response)
    complete(material, now_ms)
