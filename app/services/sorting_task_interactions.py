import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select

from app.core.errors import AppError, ErrorCode
from app.models import EcsCommand, EcsHttpExchange, TransportHttpExchange, WmsHttpExchange
from app.schemas.sorting_task_runtime import (
    SortingTaskInteractionDetail,
    SortingTaskInteractionPage,
    SortingTaskInteractionParams,
    SortingTaskInteractionStep,
    SortingTaskInteractionSummary,
)

MODELS = (EcsHttpExchange, WmsHttpExchange, TransportHttpExchange)


def _utc(value):
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _body(exchange, side="request"):
    payload = getattr(exchange, f"{side}_payload", None)
    if isinstance(payload, dict):
        return payload
    raw = getattr(exchange, f"{side}_wire", None)
    if raw is None:
        return {}
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _data(exchange):
    body = _body(exchange)
    data = body.get("data")
    return data if isinstance(data, dict) else body


def _field(exchange, *names):
    for side in ("request", "response"):
        body = _body(exchange, side)
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        for name in names:
            value = data.get(name)
            if value is not None and isinstance(value, (str, int)):
                return str(value)
    return None


def _status(exchange):
    return (
        exchange.handling_outcome
        or exchange.protocol_verdict
        or exchange.attempt_state
        or "UNKNOWN"
    )


def _step_id(exchange_id: UUID, side: str) -> UUID:
    digit = "4" if side == "request" else "5"
    raw = exchange_id.hex
    return UUID(hex=raw[:12] + digit + raw[13:])


def _summary(exchange):
    return SortingTaskInteractionSummary(
        interaction_id=exchange.id,
        step_id=_step_id(exchange.id, "request"),
        exchange_id=exchange.id,
        interaction_type=exchange.interaction_kind,
        status=_status(exchange),
        occurred_at=_utc(exchange.started_at),
        work_line_id=_work_line_id(exchange),
        device_code=getattr(exchange, "device_code", None),
        location_code=_field(exchange, "location", "location_code", "position", "final_position"),
        bin_code=_field(exchange, "bin_code", "barcode"),
        task_id=_field(exchange, "task_id", "sorting_task_id"),
        transport_task_id=getattr(exchange, "transport_task_id", None),
        command_code=getattr(exchange, "command_code", None),
        receipt_id=exchange.receipt_id,
    )


def _work_line_id(exchange):
    data = _data(exchange)
    value = data.get("work_line_id") or data.get("workline_id")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _matches(item, params):
    for name in ("work_line_id", "device_code", "location_code", "bin_code", "status", "task_id"):
        expected = getattr(params, name)
        if expected is not None and getattr(item, name) != expected:
            return False
    if params.interaction_type is not None and item.interaction_type != params.interaction_type:
        return False
    return True


async def _load_exchanges(session, params):
    explicit = params.from_at is not None or params.until_at is not None
    if explicit and (params.from_at is None or params.until_at is None):
        raise AppError(ErrorCode.INVALID_REQUEST, "时间范围必须同时提供 from_at 和 until_at")
    until = params.until_at or datetime.now(UTC)
    since = params.from_at or until - timedelta(days=90)
    if until <= since or until - since > timedelta(days=90):
        raise AppError(ErrorCode.INVALID_REQUEST, "时间范围最多 90 天")
    rows = []
    for model in MODELS:
        statement = select(model).where(model.started_at >= since, model.started_at <= until)
        if params.device_code is not None and hasattr(model, "device_code"):
            statement = statement.where(model.device_code == params.device_code)
        if params.interaction_type is not None:
            statement = statement.where(model.interaction_kind == params.interaction_type)
        rows.extend((await session.scalars(statement)).all())
    return [row for row in rows if _matches(_summary(row), params)]


async def list_interactions(session, params: SortingTaskInteractionParams):
    rows = sorted(
        await _load_exchanges(session, params),
        key=lambda row: (_utc(row.started_at), row.id),
        reverse=True,
    )
    total = len(rows)
    page = rows[params.offset : params.offset + params.window_size]
    until = params.until_at or datetime.now(UTC)
    since = params.from_at or until - timedelta(days=90)
    return SortingTaskInteractionPage[SortingTaskInteractionSummary](
        items=[_summary(row) for row in page],
        total=total,
        start=params.start,
        end=params.end,
        from_at=since,
        until_at=until,
    )


async def _root(session, interaction_id: UUID):
    for model in MODELS:
        row = await session.scalar(select(model).where(model.id == interaction_id))
        if row is not None:
            return model, row
    raise AppError(ErrorCode.NOT_FOUND, "交互不存在")


async def _chain(session, model, root):
    if model is EcsHttpExchange:
        rows = [root]
        if root.interaction_kind == "EVENT" and root.receipt_id is not None:
            commands = list(
                await session.scalars(
                    select(EcsCommand).where(EcsCommand.source_event_receipt_id == root.receipt_id)
                )
            )
            codes = {command.command_code for command in commands}
            if codes:
                rows.extend(
                    await session.scalars(
                        select(EcsHttpExchange)
                        .where(EcsHttpExchange.command_code.in_(codes))
                        .order_by(EcsHttpExchange.started_at, EcsHttpExchange.id)
                    )
                )
        if root.command_code:
            command = await session.scalar(
                select(EcsCommand).where(EcsCommand.command_code == root.command_code)
            )
            if command and command.source_event_receipt_id is not None:
                rows.extend(
                    await session.scalars(
                        select(EcsHttpExchange)
                        .where(
                            EcsHttpExchange.receipt_id == command.source_event_receipt_id,
                            EcsHttpExchange.interaction_kind == "EVENT",
                        )
                        .order_by(EcsHttpExchange.started_at, EcsHttpExchange.id)
                    )
                )
        return _dedupe(rows)
    key = model.transport_task_id if model is TransportHttpExchange else model.operation_id
    if key is None:
        return [root]
    return list(
        await session.scalars(
            select(model)
            .where(
                (model.transport_task_id if model is TransportHttpExchange else model.operation_id)
                == key
            )
            .order_by(model.started_at, model.id)
        )
    )


def _dedupe(rows):
    return list({row.id: row for row in rows}.values())


def _step_type(exchange, side):
    kind = exchange.interaction_kind
    if kind == "EVENT":
        return "event"
    if kind == "COMMAND":
        return "wes_request" if side == "request" else "wes_ack"
    if kind == "RESULT":
        return "ecs_result"
    if kind in ("DECISION", "FACT", "CALLBACK"):
        return "wms_request" if side == "request" else "wms_ack"
    if kind == "SUBMIT":
        return "transport_request" if side == "request" else "transport_ack"
    return f"{kind.lower()}_{side}"


def _step(exchange, side):
    observed = exchange.started_at
    if side == "response":
        observed = exchange.response_observed_at or exchange.finished_at or exchange.started_at
    return SortingTaskInteractionStep(
        step_id=_step_id(exchange.id, side),
        step_type=_step_type(exchange, side),
        exchange_id=exchange.id,
        side=side,
        interaction_type=exchange.interaction_kind,
        status=_status(exchange),
        occurred_at=_utc(observed),
        work_line_id=_work_line_id(exchange),
        device_code=getattr(exchange, "device_code", None),
        location_code=_field(exchange, "location", "location_code", "position", "final_position"),
        bin_code=_field(exchange, "bin_code", "barcode"),
        task_id=_field(exchange, "task_id", "sorting_task_id"),
        transport_task_id=getattr(exchange, "transport_task_id", None),
        command_code=getattr(exchange, "command_code", None),
        receipt_id=exchange.receipt_id,
        payload_available=getattr(exchange, f"{side}_wire_state") == "FULL",
    )


async def get_interaction(session, interaction_id: UUID):
    model, root = await _root(session, interaction_id)
    summary = _summary(root)
    steps = []
    for exchange in await _chain(session, model, root):
        steps.append(_step(exchange, "request"))
        if exchange.response_observed_at is not None or exchange.response_wire_state == "FULL":
            steps.append(_step(exchange, "response"))
    steps.sort(key=lambda item: (item.occurred_at, item.step_id))
    return SortingTaskInteractionDetail(**summary.model_dump(), steps=steps)


def step_exchange_id(step_id: UUID):
    side = {4: "request", 5: "response"}.get(step_id.version)
    if side is None:
        raise AppError(ErrorCode.NOT_FOUND, "交互步骤不存在")
    return UUID(hex=step_id.hex[:12] + "7" + step_id.hex[13:]), side


async def read_step_payload(session, interaction_id: UUID, step_id: UUID):
    detail = await get_interaction(session, interaction_id)
    if step_id not in {step.step_id for step in detail.steps}:
        raise AppError(ErrorCode.NOT_FOUND, "交互步骤不存在")
    exchange_id, side = step_exchange_id(step_id)
    for model in MODELS:
        exchange = await session.scalar(select(model).where(model.id == exchange_id))
        if exchange is None:
            continue
        body = getattr(exchange, f"{side}_wire")
        state = getattr(exchange, f"{side}_wire_state")
        digest = getattr(exchange, f"{side}_wire_sha256")
        size = getattr(exchange, f"{side}_wire_bytes")
        if body is None:
            raise AppError(ErrorCode.NOT_FOUND, "正文不可用", detail=state)
        if size != len(body) or digest != sha256(body).hexdigest():
            raise AppError(ErrorCode.DATABASE_UNAVAILABLE, "正文完整性校验失败")
        peer = {
            EcsHttpExchange: "ECS",
            WmsHttpExchange: "WMS",
            TransportHttpExchange: "TRANSPORT",
        }[model]
        return body, state, digest, size, peer
    raise AppError(ErrorCode.NOT_FOUND, "交互步骤不存在")
