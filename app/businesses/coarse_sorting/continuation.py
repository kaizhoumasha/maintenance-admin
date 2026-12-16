"""Automatic continuation rules for proven coarse-sorting failures."""

from app.businesses._shared.exception_notify import ExceptionDecision, ExceptionNotify


def notify_for_validation(result, reason):
    data = result.response_data if isinstance(result.response_data, dict) else {}
    detail = data.get("detail_message") or data.get("detailMessage") or reason
    return ExceptionNotify(
        exception_code=reason,
        action_required="RESCAN_OR_MANUAL_CHECK" if reason == "BARCODE_INVALID" else "MANUAL_CHECK",
        wms_decision=ExceptionDecision(
            operation=result.operation,
            operation_id=result.operation_id,
            response_timestamp=result.response_timestamp or 0,
            result="REJECT",
            business_exception_code=reason,
            detail_message=str(detail),
        ),
    )


def notify_for_command(command, *, exception_code):
    return ExceptionNotify(
        exception_code=exception_code,
        action_required="MANUAL_CHECK",
        source_command_code=command["command_code"],
    )
