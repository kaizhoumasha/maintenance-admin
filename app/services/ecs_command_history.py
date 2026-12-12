"""Read persisted EVENT and applied RESULT references without loading protocol bodies."""

from datetime import UTC

from sqlalchemy import func, select

from app.core.errors import AppError, ErrorCode
from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence
from app.schemas.integration_history import (
    CommandResultReference,
    CommandSourceEvent,
    CommandTraceDetail,
    CommandTraceItem,
    EventCommandTrace,
)


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _commands():
    command = EcsCommand
    applied = EcsResultEvidence.__table__.alias("trace_applied_result")
    trigger = EcsResultEvidence.__table__.alias("trace_trigger_result")
    return (
        select(
            command.command_code,
            command.owner_domain,
            command.device_code,
            command.task_type,
            command.created_at,
            command.status,
            command.delivery_status,
            command.needs_reconciliation,
            command.trigger_command_code,
            command.trigger_result_id,
            command.applied_result_id,
            command.source_event_receipt_id,
            applied.c.receipt_id.label("result_receipt_id"),
            trigger.c.receipt_id.label("trigger_receipt_id"),
        )
        .select_from(command)
        .outerjoin(
            applied,
            (applied.c.command_code == command.command_code)
            & (applied.c.semantic_digest == command.applied_result_id),
        )
        .outerjoin(
            trigger,
            (trigger.c.command_code == command.trigger_command_code)
            & (trigger.c.semantic_digest == command.trigger_result_id),
        )
    )


def _item(row):
    trigger = (
        CommandResultReference(
            command_code=row.trigger_command_code,
            applied_result_id=row.trigger_result_id,
            receipt_id=row.trigger_receipt_id,
        )
        if row.trigger_result_id is not None
        else None
    )
    applied = (
        CommandResultReference(
            command_code=row.command_code,
            applied_result_id=row.applied_result_id,
            receipt_id=row.result_receipt_id,
        )
        if row.applied_result_id is not None
        else None
    )
    return CommandTraceItem(
        **(dict(row) | {"created_at": _utc(row.created_at)}),
        trigger_result=trigger,
        applied_result=applied,
    )


async def _event(session, receipt_id):
    if receipt_id is None:
        return None
    receipt = CallbackReceipt
    row = (
        (
            await session.execute(
                select(
                    receipt.receipt_id,
                    receipt.protocol,
                    receipt.operation,
                    receipt.operation_id,
                    receipt.device_code,
                    receipt.event_envelope["event_type"].as_string().label("event_type"),
                    receipt.created_at.label("received_at"),
                ).where(
                    receipt.receipt_id == receipt_id,
                    receipt.protocol.in_(("ecs-event", "wms-callback")),
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    return CommandSourceEvent(**(dict(row) | {"received_at": _utc(row.received_at)}))


async def get_command_trace(session, command_code):
    row = (
        (await session.execute(_commands().where(EcsCommand.command_code == command_code)))
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "ECS 命令不存在")
    return CommandTraceDetail(
        **_item(row).model_dump(), source_event=await _event(session, row.source_event_receipt_id)
    )


async def list_event_commands(session, receipt_id, params):
    source = await _event(session, receipt_id)
    if source is None:
        raise AppError(ErrorCode.NOT_FOUND, "入站事件不存在")
    condition = EcsCommand.source_event_receipt_id == receipt_id
    total = await session.scalar(select(func.count()).select_from(EcsCommand).where(condition))
    rows = (
        await session.execute(
            _commands()
            .where(condition)
            .order_by(EcsCommand.created_at, EcsCommand.command_code)
            .offset(params.offset)
            .limit(params.window_size)
        )
    ).mappings()
    return EventCommandTrace(
        source_event=source,
        items=[_item(row) for row in rows],
        total=total,
        start=params.start,
        end=params.end,
    )
