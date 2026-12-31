"""Read-only evidence for suspending a scan while ECS owns the next step."""

from app.integrations.ecs_command.contracts import CommandView


def awaiting_result(view: CommandView | None, code: str | None) -> bool:
    return bool(
        code
        and view
        and view.command_code == code
        and view.status == "WAITING_RESULT"
        and view.delivery_status == "DONE"
        and view.ack_received
        and view.result is None
        and view.applied_result_id is None
        and not view.needs_reconciliation
        and not view.hold_reason
    )
