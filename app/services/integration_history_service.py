"""Body-free history projections; execution remains with original public result ports."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import case, func, or_, select, tuple_

from app.core.errors import AppError, ErrorCode
from app.integrations.ecs_callback import EventApplicationRef
from app.integrations.history import read_bodies
from app.integrations.runtime_authority import enabled
from app.models import (
    CallbackReceipt,
    EcsCommand,
    EcsResultEvidence,
    ReliableMessage,
    RuntimeRetentionHold,
    TransportTask,
)
from app.models.integration_history import IntegrationExchange as Exchange
from app.models.integration_history import IntegrationRecord as Record
from app.models.integration_history import IntegrationReference as Reference
from app.schemas.query import parse_filter
from app.services.filtering import FieldSpec, apply_filter

EXCHANGE_FIELDS = (
    "id",
    "schema_version",
    "role",
    "peer_system",
    "protocol",
    "direction",
    "interaction_kind",
    "operation",
    "operation_id",
    "message_type",
    "identity_kind",
    "identity_value",
    "owner_domain",
    "device_code",
    "created_at",
    "recorded_at",
    "capture_origin",
    "coverage",
    "command_code",
    "receipt_id",
    "receipt_active",
    "request_record_id",
    "ack_record_id",
    "current_response_record_id",
    "status",
    "delivery_status",
    "status_code",
    "needs_reconciliation",
    "applied_result_id",
    "task_type",
    "application_ref",
)
RECORD_FIELDS = (
    "id",
    "exchange_id",
    "record_kind",
    "evidence_class",
    "attempt_id",
    "parent_record_id",
    "direction",
    "occurred_at",
    "recorded_at",
    "capture_origin",
    "http_status",
    "network_state",
    "protocol_verdict",
    "protocol_code",
    "business_result",
    "application_state",
    "late",
    "outcome_revision",
    "body_record_id",
    "source_kind",
    "source_key",
    "source_version",
    "response_record_id",
)
SAFE_METADATA = {
    "purged_at",
    "attempt_count",
    "recorded_delivery_state",
    "source",
    "request_id",
    "trace_id",
    "truncated",
    "coverage_reason",
    "response_scope",
    "owner_domain",
    "action_id",
    "source_kind",
    "source_identity",
    "source_revision",
    "trigger_record_id",
    "outcome",
    "projection_state",
}


def utc_now():
    return datetime.now(UTC)


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _invalid():
    return AppError(ErrorCode.INVALID_REQUEST, "历史查询参数无效")


async def _page(session, statement, *, params, at, identity, exact):
    explicit = params.from_at is not None or params.until_at is not None
    if explicit and (params.from_at is None or params.until_at is None):
        raise _invalid()
    if explicit and not timedelta(0) < params.until_at - params.from_at <= timedelta(days=90):
        raise _invalid()
    default_window = not explicit and not exact
    if default_window and params.start != 1:
        raise _invalid()
    until = params.until_at if explicit else utc_now()
    since = params.from_at if explicit else until - timedelta(days=90)
    if explicit:
        statement = statement.where(at >= params.from_at, at <= params.until_at)
    elif default_window:
        statement = statement.where(at >= since, at <= until)
    total = await session.scalar(
        select(func.count()).select_from(statement.order_by(None).subquery())
    )
    with session.no_autoflush:
        rows = list(
            (
                await session.execute(
                    statement.order_by(at.desc(), identity.desc())
                    .offset(params.offset)
                    .limit(params.window_size)
                )
            ).mappings()
        )
    return (
        rows,
        total or 0,
        since if default_window or explicit else None,
        until if default_window or explicit else None,
    )


def _exchange_statement():
    return select(*(getattr(Exchange, name) for name in EXCHANGE_FIELDS))


def _runtime_row(*, identity, role, protocol, operation, operation_id, created_at, **values):
    row = {name: None for name in EXCHANGE_FIELDS}
    row.update(
        {
            "id": identity,
            "schema_version": 1,
            "role": role,
            "peer_system": (
                "ECS"
                if protocol.startswith("ecs-")
                else "TRANSPORT"
                if protocol == "wms-transport"
                else "WMS"
            ),
            "protocol": protocol,
            "direction": "INBOUND" if role == "RECEIPT" else "OUTBOUND",
            "interaction_kind": "RECEIPT" if role == "RECEIPT" else "REQUEST",
            "operation": operation,
            "operation_id": operation_id,
            "identity_kind": "OPERATION_ID",
            "identity_value": operation_id,
            "created_at": created_at,
            "recorded_at": created_at,
            "capture_origin": "LIVE",
            "coverage": "COMPLETE",
            "status": "UNKNOWN",
            "delivery_status": "UNKNOWN",
            "needs_reconciliation": False,
            **values,
        }
    )
    return row


def _runtime_filter_matches(row, group):
    if group is None:
        return True

    def condition_matches(condition):
        value = row.get(condition.field)
        if condition.field in {"created_at", "recorded_at"} and value is not None:
            value = _utc(value)
        expected = condition.value
        if condition.field in {"created_at", "recorded_at"}:

            def parse_time(raw):
                if not isinstance(raw, str):
                    raise _invalid()
                try:
                    parsed = datetime.fromisoformat(raw)
                except ValueError:
                    raise _invalid() from None
                if parsed.tzinfo is None:
                    raise _invalid()
                return parsed.astimezone(UTC)

            if condition.op == "ilike":
                raise _invalid()
            if isinstance(expected, str):
                expected = parse_time(expected)
            elif isinstance(expected, list):
                expected = [parse_time(item) for item in expected]
        if condition.op == "eq":
            return value == expected
        if condition.op == "in":
            return value in expected
        if condition.op == "ilike":
            import re

            pattern = re.escape(expected).replace(r"%", ".*").replace(r"_", ".")
            return re.fullmatch(pattern, str(value or ""), flags=re.IGNORECASE) is not None
        if condition.op == "ge":
            return value is not None and value >= expected
        if condition.op == "le":
            return value is not None and value <= expected
        if condition.op == "between":
            return value is not None and expected[0] <= value <= expected[1]
        if condition.op == "is_null":
            return value is None
        if condition.op == "not_null":
            return value is not None
        return False

    results = [
        _runtime_filter_matches(row, child)
        if hasattr(child, "couple")
        else condition_matches(child)
        for child in group.conditions
    ]
    if group.couple == "or":
        return any(results)
    if group.couple == "not":
        return not results[0]
    return all(results)


async def _runtime_page(session, params, rows):
    from_at, until_at = params.from_at, params.until_at
    explicit = from_at is not None or until_at is not None
    if explicit and (from_at is None or until_at is None):
        raise _invalid()
    if explicit and not timedelta(0) < until_at - from_at <= timedelta(days=90):
        raise _invalid()
    if not explicit and params.start != 1:
        raise _invalid()
    if from_at is None and until_at is None:
        until_at = utc_now()
        from_at = until_at - timedelta(days=90)
    filter_group = parse_filter(params.filter)
    allowed_fields = {
        "peer_system",
        "direction",
        "operation",
        "device_code",
        "owner_domain",
        "identity_kind",
        "identity_value",
        "role",
        "protocol",
        "coverage",
        "created_at",
    }
    if filter_group is not None:

        def fields(group):
            for child in group.conditions:
                if hasattr(child, "conditions"):
                    yield from fields(child)
                else:
                    yield child.field

        unsupported = set(fields(filter_group)) - allowed_fields
        if unsupported:
            raise _invalid()

        def operators(group):
            for child in group.conditions:
                if hasattr(child, "conditions"):
                    yield from operators(child)
                elif child.op not in {"eq", "in"}:
                    raise _invalid()

        tuple(operators(filter_group))
    rows = [
        row
        for row in rows
        if from_at <= _utc(row["created_at"]) <= until_at
        and all(
            getattr(params, field) is None or row.get(field) == getattr(params, field)
            for field in (
                "peer_system",
                "direction",
                "operation",
                "device_code",
                "owner_domain",
                "identity_kind",
                "identity_value",
            )
        )
        and _runtime_filter_matches(row, filter_group)
    ]
    rows.sort(key=lambda row: (_utc(row["created_at"]), row["id"]), reverse=True)
    total = len(rows)
    rows = rows[params.offset : params.offset + params.window_size]
    return rows, total, from_at, until_at


async def _runtime_reference_rows(session, params):
    reference = (params.reference_kind, params.reference_namespace, params.reference_value)
    all_rows = any(value is None for value in reference)
    if all_rows:
        holds = []
    else:
        holds = list(
            await session.scalars(
                select(RuntimeRetentionHold).where(
                    RuntimeRetentionHold.owner_kind == reference[0],
                    RuntimeRetentionHold.owner_domain == reference[1],
                    RuntimeRetentionHold.owner_id == reference[2],
                )
            )
        )
    rows = {}
    source_messages = []
    if all_rows:
        receipts = list(
            await session.scalars(select(CallbackReceipt).where(CallbackReceipt.active))
        )
        for receipt in receipts:
            rows[receipt.id] = _runtime_row(
                identity=receipt.id,
                role="RECEIPT",
                protocol=receipt.protocol,
                operation=receipt.operation,
                operation_id=receipt.operation_id,
                created_at=receipt.created_at,
                device_code=receipt.device_code,
                owner_domain=receipt.owner_domain,
                status_code=receipt.status_code,
                application_ref=receipt.application_ref,
                receipt_id=receipt.receipt_id,
            )
        messages = list(await session.scalars(select(ReliableMessage)))
        for message in messages:
            rows[message.exchange_id] = _runtime_row(
                identity=message.exchange_id,
                role="OUTGOING",
                protocol=message.protocol or "wms-decisions",
                operation=message.operation,
                operation_id=message.operation_id,
                created_at=message.created_at,
                owner_domain=(message.business_key or "").removeprefix("business:") or None,
                delivery_status=message.status,
            )
        tasks = list(await session.scalars(select(TransportTask)))
        for task in tasks:
            rows[task.submission_exchange_id] = _runtime_row(
                identity=task.submission_exchange_id,
                role="OUTGOING",
                protocol="wms-transport",
                operation="transport.task.submit@v1",
                operation_id=task.operation_id,
                created_at=task.created_at,
                owner_domain=task.owner_domain,
                device_code=task.station_id,
                status=task.outcome_status or "UNKNOWN",
                delivery_status="UNKNOWN",
            )
    elif not holds:
        return []
    command_codes = {hold.subject_id for hold in holds if hold.subject_kind == "ECS_COMMAND"}
    for hold in holds:
        if hold.subject_kind == "RECEIPT":
            receipt = await session.get(CallbackReceipt, int(hold.subject_id))
            if receipt is not None and receipt.active:
                rows[receipt.id] = _runtime_row(
                    identity=receipt.id,
                    role="RECEIPT",
                    protocol=receipt.protocol,
                    operation=receipt.operation,
                    operation_id=receipt.operation_id,
                    created_at=receipt.created_at,
                    device_code=receipt.device_code,
                    owner_domain=receipt.owner_domain,
                    status_code=receipt.status_code,
                    application_ref=receipt.application_ref,
                    receipt_id=receipt.receipt_id,
                )
        elif hold.subject_kind == "WMS_MESSAGE":
            message = await session.get(ReliableMessage, int(hold.subject_id))
            if message is not None:
                source_messages.append(message)
                rows[message.exchange_id] = _runtime_row(
                    identity=message.exchange_id,
                    role="OUTGOING",
                    protocol=message.protocol or "wms-decisions",
                    operation=message.operation,
                    operation_id=message.operation_id,
                    created_at=message.created_at,
                    owner_domain=(message.business_key or "").removeprefix("business:") or None,
                    delivery_status=message.status,
                )
        elif hold.subject_kind == "TRANSPORT_TASK":
            task = await session.scalar(
                select(TransportTask).where(TransportTask.transport_task_id == hold.subject_id)
            )
            if task is not None:
                rows[task.submission_exchange_id] = _runtime_row(
                    identity=task.submission_exchange_id,
                    role="OUTGOING",
                    protocol="wms-transport",
                    operation="transport.task.submit@v1",
                    operation_id=task.operation_id,
                    created_at=task.created_at,
                    owner_domain=task.owner_domain,
                    device_code=task.station_id,
                    status=task.outcome_status or "UNKNOWN",
                    delivery_status="UNKNOWN",
                )
    command_codes.update(
        message.operation_id for message in source_messages if message.operation == "ecs.command"
    )
    commands = list(
        await session.scalars(select(EcsCommand).where(EcsCommand.command_code.in_(command_codes)))
    )
    for command in commands:
        rows[command.id] = _runtime_row(
            identity=command.id,
            role="ECS_COMMAND",
            protocol="ecs-command",
            operation="ecs.command",
            operation_id=command.command_code,
            created_at=command.created_at,
            owner_domain=command.owner_domain,
            device_code=command.device_code,
            command_code=command.command_code,
            task_type=command.task_type,
            delivery_status=command.delivery_status,
            status=command.status,
            applied_result_id=command.applied_result_id,
            ack_record_id=command.ack_record_id,
            needs_reconciliation=command.needs_reconciliation,
        )
        evidence = await session.scalar(
            select(EcsResultEvidence)
            .where(EcsResultEvidence.command_code == command.command_code)
            .order_by(EcsResultEvidence.occurred_at.desc())
        )
        if evidence and evidence.receipt_id is not None:
            receipt = await session.get(CallbackReceipt, evidence.receipt_id)
            if receipt is not None and receipt.active:
                rows[receipt.id] = _runtime_row(
                    identity=receipt.id,
                    role="RECEIPT",
                    protocol="ecs-result",
                    operation=receipt.operation,
                    operation_id=receipt.operation_id,
                    created_at=receipt.created_at,
                    status_code=receipt.status_code,
                    application_ref=receipt.application_ref,
                    receipt_id=receipt.receipt_id,
                )
    return list(rows.values())


async def _runtime_row_by_id(session, exchange_id):
    receipt = (
        (
            await session.execute(
                select(
                    CallbackReceipt.id,
                    CallbackReceipt.operation,
                    CallbackReceipt.operation_id,
                    CallbackReceipt.protocol,
                    CallbackReceipt.created_at,
                    CallbackReceipt.device_code,
                    CallbackReceipt.owner_domain,
                    CallbackReceipt.status_code,
                    CallbackReceipt.application_ref,
                    CallbackReceipt.receipt_id,
                ).where(CallbackReceipt.id == exchange_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if receipt is not None:
        return _runtime_row(
            identity=receipt["id"],
            role="RECEIPT",
            protocol=receipt["protocol"],
            operation=receipt["operation"],
            operation_id=receipt["operation_id"],
            created_at=receipt["created_at"],
            device_code=receipt["device_code"],
            owner_domain=receipt["owner_domain"],
            status_code=receipt["status_code"],
            application_ref=receipt["application_ref"],
            receipt_id=receipt["receipt_id"],
        )
    command = (
        (
            await session.execute(
                select(
                    EcsCommand.id,
                    EcsCommand.command_code,
                    EcsCommand.owner_domain,
                    EcsCommand.task_type,
                    EcsCommand.created_at,
                    EcsCommand.delivery_status,
                    EcsCommand.status,
                    EcsCommand.applied_result_id,
                    EcsCommand.device_code,
                    EcsCommand.ack_record_id,
                    EcsCommand.needs_reconciliation,
                ).where(EcsCommand.id == exchange_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if command is not None:
        return _runtime_row(
            identity=command["id"],
            role="ECS_COMMAND",
            protocol="ecs-command",
            operation="ecs.command",
            operation_id=command["command_code"],
            created_at=command["created_at"],
            owner_domain=command["owner_domain"],
            command_code=command["command_code"],
            task_type=command["task_type"],
            delivery_status=command["delivery_status"],
            status=command["status"],
            applied_result_id=command["applied_result_id"],
            device_code=command["device_code"],
            ack_record_id=command["ack_record_id"],
            needs_reconciliation=command["needs_reconciliation"],
        )
    task = await session.scalar(
        select(TransportTask).where(TransportTask.submission_exchange_id == exchange_id)
    )
    if task is not None:
        return _runtime_row(
            identity=task.submission_exchange_id,
            role="OUTGOING",
            protocol="wms-transport",
            operation="transport.task.submit@v1",
            operation_id=task.operation_id,
            created_at=task.created_at,
            owner_domain=task.owner_domain,
            device_code=task.station_id,
            status=task.outcome_status or "UNKNOWN",
            delivery_status="UNKNOWN",
        )
    message = await session.scalar(
        select(ReliableMessage).where(ReliableMessage.exchange_id == exchange_id)
    )
    if message is not None:
        return _runtime_row(
            identity=message.exchange_id,
            role="OUTGOING",
            protocol=message.protocol or "wms-decisions",
            operation=message.operation,
            operation_id=message.operation_id,
            created_at=message.created_at,
            owner_domain=(message.business_key or "").removeprefix("business:") or None,
            delivery_status=message.status,
        )
    return None


async def _summaries(session, rows):
    if not rows:
        return []
    ids = tuple(row["id"] for row in rows)
    with session.no_autoflush:
        messages = list(
            (
                await session.execute(
                    select(
                        ReliableMessage.exchange_id,
                        ReliableMessage.status,
                        ReliableMessage.delivery_uncertain,
                        ReliableMessage.last_verdict,
                        ReliableMessage.last_http_status,
                        ReliableMessage.last_response_record_id,
                        ReliableMessage.terminal_response_record_id,
                    ).where(ReliableMessage.exchange_id.in_(ids))
                )
            ).mappings()
        )
        tasks = list(
            (
                await session.execute(
                    select(
                        TransportTask.submission_exchange_id,
                        TransportTask.outcome_status,
                        TransportTask.applied_outcome_revision,
                        TransportTask.transport_task_id,
                    ).where(TransportTask.submission_exchange_id.in_(ids))
                )
            ).mappings()
        )
        facts = list(
            (
                await session.execute(
                    select(
                        Record.id,
                        Record.exchange_id,
                        Record.record_kind,
                        Record.semantic_digest,
                        Record.outcome_revision,
                        Record.applied,
                        Record.protocol_code,
                    ).where(
                        Record.exchange_id.in_(ids),
                        Record.evidence_class == "CORE",
                        or_(
                            (Record.record_kind == "RESULT_EVIDENCE")
                            & tuple_(Record.exchange_id, Record.semantic_digest).in_(
                                [
                                    (row["id"], row["applied_result_id"])
                                    for row in rows
                                    if row["applied_result_id"] is not None
                                ]
                            ),
                            (Record.record_kind == "RESULT_APPLIED")
                            & tuple_(Record.exchange_id, Record.outcome_revision).in_(
                                [
                                    (
                                        task["submission_exchange_id"],
                                        task["applied_outcome_revision"],
                                    )
                                    for task in tasks
                                    if task["applied_outcome_revision"] is not None
                                ]
                            ),
                            Record.id.in_(
                                [
                                    row["current_response_record_id"]
                                    for row in rows
                                    if row["current_response_record_id"] is not None
                                ]
                            ),
                        ),
                    )
                )
            ).mappings()
        )
    output = []
    private = {
        "command_code",
        "receipt_id",
        "receipt_active",
        "request_record_id",
        "ack_record_id",
        "current_response_record_id",
        "status",
        "delivery_status",
        "status_code",
        "needs_reconciliation",
        "applied_result_id",
        "task_type",
        "application_ref",
    }
    for row in rows:
        item = {key: value for key, value in row.items() if key not in private}
        item["created_at"], item["recorded_at"] = (
            _utc(item["created_at"]),
            _utc(item["recorded_at"]),
        )
        item["message_type"] = item["message_type"] or row["task_type"]
        originals = [m for m in messages if m["exchange_id"] == row["id"]]
        task_rows = [t for t in tasks if t["submission_exchange_id"] == row["id"]]
        message = originals[0] if len(originals) == 1 else None
        task = task_rows[0] if len(task_rows) == 1 else None
        item["delivery"] = {
            "state": row["delivery_status"] or (message["status"] if message else "UNKNOWN"),
            "uncertain": message["delivery_uncertain"] if message else None,
        }
        reply = next(
            (fact for fact in facts if fact["id"] == row["current_response_record_id"]), None
        )
        item["protocol_result"] = {
            "code": reply["protocol_code"] if reply else None,
            "verdict": message["last_verdict"] if message else None,
            "http_status": row["status_code"]
            if row["current_response_record_id"]
            else (message["last_http_status"] if message else None),
            "response_scope": "PROTOCOL_PREPARED"
            if row["current_response_record_id"]
            else "PEER_OBSERVATION",
            "ack_received": row["ack_record_id"] is not None
            if row["role"] == "ECS_COMMAND"
            else None,
            "source_record_id": row["current_response_record_id"]
            or (
                message["last_response_record_id"] or message["terminal_response_record_id"]
                if message
                else None
            )
            or row["ack_record_id"],
        }
        item["application"] = {
            "state": row["status"]
            or (task["outcome_status"] if task and task["outcome_status"] else "UNKNOWN"),
            "outcome_revision": task["applied_outcome_revision"] if task else None,
            "needs_reconciliation": row["needs_reconciliation"],
        }
        applied = None
        if row["applied_result_id"] is not None:
            applied = next(
                (
                    fact
                    for fact in facts
                    if fact["exchange_id"] == row["id"]
                    and fact["record_kind"] == "RESULT_EVIDENCE"
                    and fact["applied"] is True
                    and fact["semantic_digest"] == row["applied_result_id"]
                ),
                None,
            )
        elif task and task["applied_outcome_revision"] is not None:
            applied = next(
                (
                    fact
                    for fact in facts
                    if fact["exchange_id"] == row["id"]
                    and fact["record_kind"] == "RESULT_APPLIED"
                    and fact["outcome_revision"] == task["applied_outcome_revision"]
                ),
                None,
            )
        item["application"]["source_record_id"] = applied["id"] if applied else None
        if applied is None and (
            row["status"] in {"SUCCEEDED", "FAILED"}
            or (task and task["applied_outcome_revision"] is not None)
        ):
            item["application"].update(
                recorded_state=item["application"]["state"],
                state="UNKNOWN",
                evidence_reason="APPLIED_EVIDENCE_UNAVAILABLE",
            )
        if row.get("application_ref"):
            try:
                ref = EventApplicationRef(**row["application_ref"])
            except (ValueError, TypeError):
                item["application"].update(
                    state="UNKNOWN", evidence_reason="INVALID_APPLICATION_REFERENCE"
                )
            else:
                item["application"].update(state="RECORDED_APPLICATION", reference=asdict(ref))
        output.append(item)
    return output


async def list_exchanges(session, params):
    if params.initiator is not None:
        raise _invalid()
    runtime_rows = await _runtime_reference_rows(session, params)
    if runtime_rows is not None:
        runtime_rows, total, from_at, until_at = await _runtime_page(session, params, runtime_rows)
        return {
            "items": await _summaries(session, runtime_rows),
            "total": total,
            "start": params.start,
            "end": params.end,
            "from_at": from_at,
            "until_at": until_at,
        }
    statement = _exchange_statement()
    for name in (
        "peer_system",
        "direction",
        "operation",
        "device_code",
        "owner_domain",
        "identity_kind",
        "identity_value",
    ):
        value = getattr(params, name)
        if value is not None:
            statement = statement.where(getattr(Exchange, name) == value)
    reference = (params.reference_kind, params.reference_namespace, params.reference_value)
    if any(v is not None for v in reference):
        if any(v is None for v in reference):
            raise _invalid()
        matched = (
            select(Reference.exchange_id)
            .where(
                Reference.reference_kind == reference[0],
                Reference.namespace == reference[1],
                Reference.value_digest == sha256(reference[2].encode()).hexdigest(),
                Reference.reference_value == reference[2],
            )
            .cte("matching_references")
        )
        original = select(matched.c.exchange_id)
        edge = Reference.__table__.alias("history_edge")
        neighbors = (
            select(edge.c.exchange_id)
            .where(edge.c.reference_kind == "EXCHANGE", edge.c.related_exchange_id.in_(original))
            .union(
                select(edge.c.related_exchange_id).where(
                    edge.c.reference_kind == "EXCHANGE", edge.c.exchange_id.in_(original)
                )
            )
        )
        statement = statement.where(or_(Exchange.id.in_(original), Exchange.id.in_(neighbors)))
    fields = {
        name: FieldSpec(getattr(Exchange, name), str, ("eq", "in"))
        for name in (
            "peer_system",
            "protocol",
            "direction",
            "operation",
            "device_code",
            "owner_domain",
            "role",
            "coverage",
        )
    }
    statement = apply_filter(statement, parse_filter(params.filter), fields)
    rows, total, from_at, until_at = await _page(
        session,
        statement,
        params=params,
        at=Exchange.created_at,
        identity=Exchange.id,
        exact=params.identity_value is not None
        or (
            params.reference_value is not None
            and params.reference_kind
            in {
                "RELIABLE_MESSAGE",
                "TRANSPORT_TASK",
                "BUSINESS_TASK",
                "BUSINESS_PREPARATION",
                "BUSINESS_ACTION",
                "EXCHANGE",
            }
        ),
    )
    return {
        "items": await _summaries(session, rows),
        "total": total,
        "start": params.start,
        "end": params.end,
        "from_at": from_at,
        "until_at": until_at,
    }


async def get_exchange(session, exchange_id):
    if enabled():
        row = await _runtime_row_by_id(session, exchange_id)
        if row is not None:
            (result,) = await _summaries(session, (row,))
            subject_ids = {str(exchange_id)}
            if row["role"] == "RECEIPT":
                receipt_id = await session.scalar(
                    select(CallbackReceipt.receipt_id).where(CallbackReceipt.id == exchange_id)
                )
                if receipt_id is not None:
                    subject_ids.add(str(receipt_id))
            elif row["role"] == "ECS_COMMAND":
                subject_ids.add(str(row["operation_id"]))
            else:
                message_id = await session.scalar(
                    select(ReliableMessage.id).where(ReliableMessage.exchange_id == exchange_id)
                )
                if message_id is not None:
                    subject_ids.add(str(message_id))
                task_id = await session.scalar(
                    select(TransportTask.transport_task_id).where(
                        TransportTask.submission_exchange_id == exchange_id
                    )
                )
                if task_id is not None:
                    subject_ids.add(task_id)
            subject_kinds = {
                "RECEIPT"
                if row["role"] == "RECEIPT"
                else "ECS_COMMAND"
                if row["role"] == "ECS_COMMAND"
                else "WMS_MESSAGE"
            }
            if row["protocol"] == "wms-transport":
                subject_kinds = {"TRANSPORT_TASK"}
            holds = list(
                await session.scalars(
                    select(RuntimeRetentionHold).where(
                        RuntimeRetentionHold.subject_kind.in_(subject_kinds),
                        RuntimeRetentionHold.subject_id.in_(subject_ids),
                    )
                )
            )
            references = [
                {
                    "reference_kind": hold.owner_kind,
                    "namespace": hold.owner_domain,
                    "reference_value": hold.owner_id,
                    "relation_role": "OWNER",
                    "source_record_id": None,
                    "related_exchange_id": None,
                }
                for hold in holds[:100]
            ]
            result.update(
                command_code=row["command_code"],
                receipt_id=row["receipt_id"],
                receipt_active=row["receipt_active"],
                request_record_id=row["request_record_id"],
                ack_record_id=row["ack_record_id"],
                current_response_record_id=row["current_response_record_id"],
                references=references,
                references_truncated=len(holds) > 100,
            )
            return result
    with session.no_autoflush:
        row = (
            (await session.execute(_exchange_statement().where(Exchange.id == exchange_id)))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "交互记录不存在")
    (result,) = await _summaries(session, (row,))
    result.update(
        {
            key: row[key]
            for key in (
                "command_code",
                "receipt_id",
                "receipt_active",
                "request_record_id",
                "ack_record_id",
                "current_response_record_id",
            )
        }
    )
    with session.no_autoflush:
        refs = list(
            (
                await session.execute(
                    select(
                        Reference.exchange_id,
                        Reference.reference_kind,
                        Reference.namespace,
                        Reference.reference_value,
                        Reference.relation_role,
                        Reference.source_record_id,
                        Reference.related_exchange_id,
                    )
                    .where(
                        or_(
                            Reference.exchange_id == exchange_id,
                            Reference.related_exchange_id == exchange_id,
                        )
                    )
                    .order_by(Reference.created_at, Reference.id)
                    .limit(101)
                )
            ).mappings()
        )
    result["references"] = [dict(ref) for ref in refs[:100]]
    result["references_truncated"] = len(refs) > 100
    return result


async def list_records(session, exchange_id, params):
    runtime_row = await _runtime_row_by_id(session, exchange_id) if enabled() else None
    if runtime_row is not None:
        records = []
        message = await session.scalar(
            select(ReliableMessage).where(ReliableMessage.exchange_id == exchange_id)
        )
        if message is not None:
            records.append(
                {
                    "id": message.request_record_id,
                    "exchange_id": exchange_id,
                    "record_kind": "REQUEST_REGISTERED",
                    "evidence_class": "CORE",
                    "direction": "OUTBOUND",
                    "attempt_id": None,
                    "parent_record_id": None,
                    "occurred_at": message.created_at,
                    "recorded_at": message.created_at,
                    "capture_origin": "LIVE",
                    "http_status": None,
                    "network_state": None,
                    "protocol_verdict": None,
                    "protocol_code": None,
                    "business_result": None,
                    "application_state": None,
                    "late": None,
                    "outcome_revision": None,
                    "body_record_id": None,
                    "body_state": "UNAVAILABLE",
                    "body_sha256": message.frozen_request_sha256,
                    "stored_bytes": len(message.frozen_request_wire or b""),
                    "source_kind": None,
                    "source_key": None,
                    "source_version": None,
                    "response_record_id": None,
                    "metadata": None,
                    "side": "request",
                }
            )
        receipt = await session.scalar(
            select(CallbackReceipt).where(CallbackReceipt.id == exchange_id)
        )
        if receipt is not None:
            records.append(
                {
                    "id": receipt.id,
                    "exchange_id": exchange_id,
                    "record_kind": "RESPONSE_PREPARED",
                    "evidence_class": "CORE",
                    "direction": "INBOUND",
                    "attempt_id": receipt.reply_attempt_id,
                    "parent_record_id": None,
                    "occurred_at": receipt.created_at,
                    "recorded_at": receipt.created_at,
                    "capture_origin": "LIVE",
                    "http_status": receipt.status_code,
                    "network_state": None,
                    "protocol_verdict": None,
                    "protocol_code": None,
                    "business_result": None,
                    "application_state": None,
                    "late": None,
                    "outcome_revision": None,
                    "body_record_id": None,
                    "body_state": "UNAVAILABLE",
                    "body_sha256": receipt.reply_sha256,
                    "stored_bytes": len(receipt.reply_wire or b""),
                    "source_kind": None,
                    "source_key": None,
                    "source_version": None,
                    "response_record_id": None,
                    "metadata": None,
                    "side": "response",
                }
            )
        command = await session.scalar(select(EcsCommand).where(EcsCommand.id == exchange_id))
        if command is not None:
            records.append(
                {
                    "id": command.id,
                    "exchange_id": exchange_id,
                    "record_kind": "REQUEST_REGISTERED",
                    "evidence_class": "CORE",
                    "direction": "OUTBOUND",
                    "attempt_id": None,
                    "parent_record_id": None,
                    "occurred_at": command.created_at,
                    "recorded_at": command.created_at,
                    "capture_origin": "LIVE",
                    "http_status": None,
                    "network_state": None,
                    "protocol_verdict": None,
                    "protocol_code": None,
                    "business_result": None,
                    "application_state": command.status,
                    "late": None,
                    "outcome_revision": None,
                    "body_record_id": None,
                    "body_state": "UNAVAILABLE",
                    "body_sha256": command.request_sha256,
                    "stored_bytes": len(command.request_wire or b""),
                    "source_kind": "ECS_COMMAND",
                    "source_key": command.command_code,
                    "source_version": None,
                    "response_record_id": None,
                    "metadata": None,
                    "side": "request",
                }
            )
            evidences = list(
                await session.scalars(
                    select(EcsResultEvidence).where(
                        EcsResultEvidence.command_code == command.command_code
                    )
                )
            )
            for evidence in evidences:
                records.append(
                    {
                        "id": uuid5(
                            NAMESPACE_URL,
                            f"runtime-record:{command.id}:result:{evidence.semantic_digest}",
                        ),
                        "exchange_id": exchange_id,
                        "record_kind": "RESULT_EVIDENCE",
                        "evidence_class": "CORE",
                        "direction": "INBOUND",
                        "attempt_id": evidence.attempt_id,
                        "parent_record_id": None,
                        "occurred_at": evidence.occurred_at,
                        "recorded_at": evidence.occurred_at or command.created_at,
                        "capture_origin": "LIVE",
                        "http_status": evidence.http_status,
                        "network_state": None,
                        "protocol_verdict": None,
                        "protocol_code": None,
                        "business_result": None,
                        "application_state": "APPLIED" if evidence.applied else "RECORDED",
                        "late": None,
                        "outcome_revision": None,
                        "body_record_id": None,
                        "body_state": "UNAVAILABLE",
                        "body_sha256": evidence.response_sha256,
                        "stored_bytes": len(evidence.response_wire or b""),
                        "source_kind": "ECS_RESULT",
                        "source_key": command.command_code,
                        "source_version": evidence.semantic_digest,
                        "response_record_id": None,
                        "metadata": None,
                        "side": "response",
                    }
                )
        task = await session.scalar(
            select(TransportTask).where(TransportTask.submission_exchange_id == exchange_id)
        )
        if task is not None:
            records.append(
                {
                    "id": task.submission_exchange_id,
                    "exchange_id": exchange_id,
                    "record_kind": "REQUEST_REGISTERED",
                    "evidence_class": "CORE",
                    "direction": "OUTBOUND",
                    "attempt_id": None,
                    "parent_record_id": None,
                    "occurred_at": task.created_at,
                    "recorded_at": task.created_at,
                    "capture_origin": "LIVE",
                    "http_status": None,
                    "network_state": None,
                    "protocol_verdict": None,
                    "protocol_code": None,
                    "business_result": None,
                    "application_state": task.outcome_status,
                    "late": None,
                    "outcome_revision": task.applied_outcome_revision,
                    "body_record_id": None,
                    "body_state": "UNAVAILABLE",
                    "body_sha256": None,
                    "stored_bytes": None,
                    "source_kind": "TRANSPORT_TASK",
                    "source_key": task.transport_task_id,
                    "source_version": None,
                    "response_record_id": None,
                    "metadata": None,
                    "side": "request",
                }
            )
            if task.submission_acceptance is not None:
                records.append(
                    {
                        **records[-1],
                        "id": task.acceptance_response_record_id
                        or uuid5(NAMESPACE_URL, f"runtime-record:{exchange_id}:acceptance"),
                        "record_kind": "HTTP_RESPONSE_OBSERVED",
                        "direction": "INBOUND",
                        "http_status": task.submission_acceptance.get("http_status"),
                        "application_state": "ACCEPTED",
                        "side": "response",
                    }
                )
            if task.applied_outcome is not None:
                records.append(
                    {
                        **records[-1],
                        "id": uuid5(NAMESPACE_URL, f"runtime-record:{exchange_id}:outcome"),
                        "record_kind": "RESULT_APPLIED",
                        "direction": "INBOUND",
                        "application_state": task.outcome_status,
                        "outcome_revision": task.applied_outcome_revision,
                    }
                )
        records = [
            item
            for item in records
            if (params.record_kind is None or item["record_kind"] == params.record_kind)
            and (params.evidence_class is None or item["evidence_class"] == params.evidence_class)
        ]
        if params.from_at is not None or params.until_at is not None:
            if params.from_at is None or params.until_at is None:
                raise _invalid()
            if not timedelta(0) < params.until_at - params.from_at <= timedelta(days=90):
                raise _invalid()
            records = [
                item
                for item in records
                if params.from_at <= _utc(item["recorded_at"]) <= params.until_at
            ]
        filter_group = parse_filter(params.filter)
        if filter_group is not None:
            allowed_fields = {"record_kind", "evidence_class", "direction", "capture_origin"}

            def record_filter_fields(group):
                for child in group.conditions:
                    if hasattr(child, "conditions"):
                        yield from record_filter_fields(child)
                    else:
                        yield child.field

            if set(record_filter_fields(filter_group)) - allowed_fields:
                raise _invalid()

            def record_filter_ops(group):
                for child in group.conditions:
                    if hasattr(child, "conditions"):
                        yield from record_filter_ops(child)
                    else:
                        if child.op not in {"eq", "in"}:
                            raise _invalid()

            tuple(record_filter_ops(filter_group))
            records = [item for item in records if _runtime_filter_matches(item, filter_group)]
        records.sort(key=lambda item: (_utc(item["recorded_at"]), item["id"]), reverse=True)
        total = len(records)
        records = records[params.offset : params.offset + params.window_size]
        return {
            "items": records,
            "total": total,
            "start": params.start,
            "end": params.end,
            "from_at": params.from_at,
            "until_at": params.until_at,
        }
    with session.no_autoflush:
        if await session.scalar(select(Exchange.id).where(Exchange.id == exchange_id)) is None:
            raise AppError(ErrorCode.NOT_FOUND, "交互记录不存在")
    body = Record.__table__.alias("canonical_body")
    statement = (
        select(
            *(getattr(Record, name) for name in RECORD_FIELDS),
            Record.details.label("metadata"),
            *(
                case(
                    (Record.body_record_id.is_not(None), body.c[name]), else_=getattr(Record, name)
                ).label(name)
                for name in ("body_state", "body_sha256", "stored_bytes")
            ),
        )
        .outerjoin(body, body.c.id == Record.body_record_id)
        .where(Record.exchange_id == exchange_id)
    )
    if params.record_kind:
        statement = statement.where(Record.record_kind == params.record_kind)
    if params.evidence_class:
        statement = statement.where(Record.evidence_class == params.evidence_class)
    fields = {
        name: FieldSpec(getattr(Record, name), str, ("eq", "in"))
        for name in ("record_kind", "evidence_class", "direction", "capture_origin")
    }
    statement = apply_filter(statement, parse_filter(params.filter), fields)
    rows, total, from_at, until_at = await _page(
        session,
        statement,
        params=params,
        at=Record.recorded_at,
        identity=Record.id,
        exact=True,
    )
    items = []
    for row in rows:
        item = dict(row)
        for name in ("occurred_at", "recorded_at"):
            if item[name] is not None:
                item[name] = _utc(item[name])
        item["body_state"] = item["body_state"] or "UNAVAILABLE"
        item["metadata"] = {
            key: value for key, value in (item["metadata"] or {}).items() if key in SAFE_METADATA
        } or None
        if item["record_kind"] == "RESPONSE_PREPARED":
            item["metadata"] = {"response_scope": "PROTOCOL_PREPARED", **(item["metadata"] or {})}
        items.append(item)
    return {
        "items": items,
        "total": total,
        "start": params.start,
        "end": params.end,
        "from_at": from_at,
        "until_at": until_at,
    }


async def get_body(session, record_id):
    bodies = await read_bodies(session, record_ids=(record_id,))
    stored = bodies.get(record_id)
    if stored is None:
        raise AppError(ErrorCode.NOT_FOUND, "证据记录不存在")
    if stored.raw_body is None:
        raise AppError(ErrorCode.NOT_FOUND, "正文不可用", detail=stored.body_state)
    return stored
