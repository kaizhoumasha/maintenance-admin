"""Business-level SORTING-TASK monitoring orchestration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.bin_roller.models import BinPassage, BinReturn, FaceWork
from app.businesses._components.rack_dispatch.models import RackAction, RackJob
from app.businesses._components.sorting_task.models import SortingTaskRecord
from app.businesses.smt_auto.models import (
    AutoInboundPlate,
    AutoOutboundPlate,
    AutoTaskInput,
    AutoTaskRequest,
)
from app.businesses.smt_manual.models import ManualBin, ManualInput, ManualRequest
from app.core.errors import AppError, ErrorCode
from app.models import (
    CallbackReceipt,
    EcsCommand,
    EcsHttpExchange,
    EcsResultEvidence,
    EcsSendEvidence,
    ReliableDeliveryAttempt,
    ReliableMessage,
    TransportHttpExchange,
    TransportTask,
    WmsHttpExchange,
    WorkLine,
)
from app.schemas.sorting_task_monitoring import (
    SortingTaskBusinessState,
    SortingTaskDomainStats,
    SortingTaskMonitoringDetail,
    SortingTaskMonitoringResponse,
    SortingTaskMonitoringTask,
)
from app.services.queries.common import Completeness, utc_now

DOMAINS = ("transport", "bin_roller", "device", "wms")
TERMINAL_MESSAGE_STATES = {"DONE", "FAILED", "EXPIRED", "ABANDONED"}
TERMINAL_COMMAND_STATES = {"SUCCEEDED", "FAILED", "CANCELLED", "DONE"}


@dataclass(frozen=True)
class TaskEvidence:
    operation_ids: frozenset[str] = frozenset()
    command_codes: frozenset[str] = frozenset()
    transport_task_ids: frozenset[str] = frozenset()
    message_ids: frozenset[int] = frozenset()
    uuid_operation_ids: frozenset[UUID] = frozenset()


@dataclass(frozen=True)
class DomainFacts:
    related_count: int
    open_count: int
    anomaly_count: int
    completeness: Completeness = field(default_factory=Completeness)


def _count_statement(model, *conditions):
    return select(func.count()).select_from(model).where(*conditions)


async def _count(session: AsyncSession, model, *conditions) -> int:
    return int(await session.scalar(_count_statement(model, *conditions)) or 0)


def _uuid_values(values: set[str] | frozenset[str]) -> frozenset[UUID]:
    result = set()
    for value in values:
        try:
            result.add(UUID(value))
        except (ValueError, AttributeError):
            continue
    return frozenset(result)


def _merge_ids(*values: list[str] | set[str] | frozenset[str] | None) -> frozenset[str]:
    return frozenset(item for group in values if group for item in group if item is not None)


async def _collect_business_evidence(
    session: AsyncSession, task: SortingTaskRecord, *, expected_owner: str
) -> TaskEvidence:
    if task.owner_domain != expected_owner:
        raise AppError(ErrorCode.NOT_FOUND, "SORTING 任务业务域不匹配")
    operation_ids: set[str] = {task.issued_operation_id}
    command_codes: set[str] = set()
    transport_task_ids: set[str] = set()
    message_ids: set[int] = set()

    rack_actions = await session.scalars(
        select(RackAction)
        .join(RackJob, RackJob.id == RackAction.job_id)
        .where(
            RackJob.task_id == task.task_id,
            RackJob.owner_domain == task.owner_domain,
            RackJob.work_line_id == task.work_line_id,
        )
    )
    for action in rack_actions:
        if action.transport_task_id:
            transport_task_ids.add(action.transport_task_id)
        if action.submit_operation_id:
            operation_ids.add(action.submit_operation_id)
        if action.submit_message_id:
            message_ids.add(action.submit_message_id)
        if action.decision_operation_id:
            operation_ids.add(action.decision_operation_id)
        if action.message_id:
            message_ids.add(action.message_id)

    if task.owner_domain == "smt_manual":
        inputs = list(
            await session.scalars(
                select(ManualInput).where(
                    ManualInput.task_id == task.task_id,
                    ManualInput.work_line_id == task.work_line_id,
                )
            )
        )
        requests = list(
            await session.scalars(
                select(ManualRequest).where(
                    ManualRequest.task_id == task.task_id,
                    ManualRequest.work_line_id == task.work_line_id,
                )
            )
        )
        bins = list(
            await session.scalars(
                select(ManualBin).where(
                    ManualBin.task_id == task.task_id,
                    ManualBin.work_line_id == task.work_line_id,
                )
            )
        )
        for row in (*inputs, *requests):
            operation_ids.add(row.operation_id)
        for row in requests:
            message_ids.add(row.message_id)
        for row in bins:
            if row.command_code:
                command_codes.add(row.command_code)
    else:
        inputs = list(
            await session.scalars(
                select(AutoTaskInput).where(AutoTaskInput.task_id == task.task_id)
            )
        )
        requests = list(
            await session.scalars(
                select(AutoTaskRequest).where(AutoTaskRequest.task_id == task.task_id)
            )
        )
        plates = list(
            await session.scalars(
                select(AutoInboundPlate).where(AutoInboundPlate.task_id == task.task_id)
            )
        )
        outbound = list(
            await session.scalars(
                select(AutoOutboundPlate).where(AutoOutboundPlate.task_id == task.task_id)
            )
        )
        for row in (*inputs, *requests):
            operation_ids.add(row.operation_id)
        for row in requests:
            message_ids.add(row.message_id)
        for row in (*plates, *outbound):
            command_codes.update(
                value for value in (row.pick_command_code, row.put_command_code) if value
            )
            if row.report_operation_id:
                operation_ids.add(row.report_operation_id)
            if row.report_message_id:
                message_ids.add(row.report_message_id)

    return TaskEvidence(
        operation_ids=frozenset(operation_ids),
        command_codes=frozenset(command_codes),
        transport_task_ids=frozenset(transport_task_ids),
        message_ids=frozenset(message_ids),
        uuid_operation_ids=_uuid_values(operation_ids),
    )


class SortingTaskMonitoringReader(Protocol):
    async def read(self, session: AsyncSession, task: SortingTaskRecord) -> TaskEvidence: ...


class SmtManualMonitoringReader:
    async def read(self, session: AsyncSession, task: SortingTaskRecord) -> TaskEvidence:
        return await _collect_business_evidence(session, task, expected_owner="smt_manual")


class SmtAutoMonitoringReader:
    async def read(self, session: AsyncSession, task: SortingTaskRecord) -> TaskEvidence:
        return await _collect_business_evidence(session, task, expected_owner="smt_auto")


async def _transport_facts(
    session: AsyncSession, task: SortingTaskRecord, evidence: TaskEvidence
) -> DomainFacts:
    conditions = [
        TransportTask.owner_domain == task.owner_domain,
        TransportTask.workline_id == str(task.work_line_id),
    ]
    relation = [TransportTask.operation_id.in_(evidence.operation_ids)]
    if evidence.transport_task_ids:
        relation.append(TransportTask.transport_task_id.in_(evidence.transport_task_ids))
    rows = list(await session.scalars(select(TransportTask).where(*conditions, or_(*relation))))
    return DomainFacts(
        related_count=len(rows),
        open_count=sum(row.pending_outcome is not None for row in rows),
        anomaly_count=sum(bool(row.pending_result_source_unknown) for row in rows),
    )


async def _bin_roller_facts(session: AsyncSession, task: SortingTaskRecord) -> DomainFacts:
    def scope(model):
        conditions = [
            model.scope_id == task.task_id,
            model.owner_domain == task.owner_domain,
            model.work_line_id == task.work_line_id,
        ]
        if model is BinPassage:
            conditions.append(model.scope_kind == "TASK")
        return conditions

    rows = []
    for model in (BinPassage, FaceWork, BinReturn):
        rows.extend(await session.scalars(select(model).where(*scope(model))))
    return DomainFacts(
        related_count=len(rows),
        open_count=sum(row.closed_at is None for row in rows),
        anomaly_count=sum(getattr(row, "return_state", None) == "WAIT_FACT" for row in rows),
    )


async def _device_facts(
    session: AsyncSession, task: SortingTaskRecord, evidence: TaskEvidence
) -> DomainFacts:
    receipt_conditions = [
        CallbackReceipt.operation == "ecs.event",
        CallbackReceipt.owner_domain == task.owner_domain,
        CallbackReceipt.operation_id.in_(evidence.operation_ids),
    ]
    receipt_ids = set(
        await session.scalars(select(CallbackReceipt.receipt_id).where(*receipt_conditions))
    )
    command_conditions = []
    if evidence.command_codes:
        command_conditions.append(EcsCommand.command_code.in_(evidence.command_codes))
    if receipt_ids:
        command_conditions.append(EcsCommand.source_event_receipt_id.in_(receipt_ids))
    commands = (
        list(await session.scalars(select(EcsCommand).where(or_(*command_conditions))))
        if command_conditions
        else []
    )
    command_codes = {row.command_code for row in commands}
    send_count = (
        await _count(
            session,
            EcsSendEvidence,
            EcsSendEvidence.command_code.in_(command_codes),
        )
        if command_codes
        else 0
    )
    result_count = (
        await _count(
            session,
            EcsResultEvidence,
            EcsResultEvidence.command_code.in_(command_codes),
        )
        if command_codes
        else 0
    )
    http_count = (
        await _count(
            session,
            EcsHttpExchange,
            EcsHttpExchange.command_code.in_(command_codes),
        )
        if command_codes
        else 0
    )
    return DomainFacts(
        related_count=len(receipt_ids) + len(commands) + send_count + result_count + http_count,
        open_count=sum(row.status not in TERMINAL_COMMAND_STATES for row in commands),
        anomaly_count=sum(row.blocked or row.needs_reconciliation for row in commands),
    )


async def _wms_facts(
    session: AsyncSession, task: SortingTaskRecord, evidence: TaskEvidence
) -> DomainFacts:
    message_conditions = [
        ReliableMessage.protocol.in_(("wms-decisions", "wms-facts", "wms-transport")),
        or_(
            and_(
                ReliableMessage.operation_id.in_(evidence.operation_ids),
                ReliableMessage.scope_owner == task.owner_domain,
            ),
            ReliableMessage.id.in_(evidence.message_ids),
        ),
    ]
    messages = list(await session.scalars(select(ReliableMessage).where(*message_conditions)))
    message_ids = {row.id for row in messages}
    attempts = (
        list(
            await session.scalars(
                select(ReliableDeliveryAttempt).where(
                    ReliableDeliveryAttempt.message_id.in_(message_ids)
                )
            )
        )
        if message_ids
        else []
    )
    http_count = 0
    if evidence.uuid_operation_ids:
        http_count += int(
            await session.scalar(
                select(func.count())
                .select_from(WmsHttpExchange)
                .join(ReliableMessage, ReliableMessage.id == WmsHttpExchange.message_id)
                .where(
                    WmsHttpExchange.operation_id.in_(evidence.uuid_operation_ids),
                    ReliableMessage.scope_owner == task.owner_domain,
                )
            )
            or 0
        )
    if evidence.transport_task_ids:
        http_count += await _count(
            session,
            TransportHttpExchange,
            TransportHttpExchange.transport_task_id.in_(evidence.transport_task_ids),
        )
    receipts = list(
        await session.scalars(
            select(CallbackReceipt).where(
                CallbackReceipt.protocol == "wms-callback",
                CallbackReceipt.owner_domain == task.owner_domain,
                CallbackReceipt.operation_id.in_(evidence.operation_ids),
            )
        )
    )
    application_count = sum(
        row.application_ref is not None or row.diagnostic is not None for row in receipts
    )
    return DomainFacts(
        related_count=(
            len(messages) + len(attempts) + http_count + len(receipts) + application_count
        ),
        open_count=sum(row.status not in TERMINAL_MESSAGE_STATES for row in messages),
        anomaly_count=sum(row.delivery_uncertain for row in messages),
    )


def _business_stage(
    task: SortingTaskRecord, facts: dict[str, DomainFacts]
) -> SortingTaskBusinessState:
    basis = ["sorting_task.status"]
    if task.status == "QUEUED":
        return SortingTaskBusinessState(stage="QUEUED", stage_basis=basis)
    if task.status == "PREPARING":
        return SortingTaskBusinessState(stage="PREPARING", stage_basis=basis)
    if task.status == "CANCELLED":
        return SortingTaskBusinessState(stage="CANCELLED", stage_basis=basis)
    if task.status == "COMPLETED":
        return SortingTaskBusinessState(stage="COMPLETED", stage_basis=basis)
    anomalies = (
        ["DOMAIN_FACT_ANOMALY"] if any(item.anomaly_count for item in facts.values()) else []
    )
    if facts["transport"].open_count:
        return SortingTaskBusinessState(
            stage="WAIT_TRANSPORT_RESULT",
            stage_basis=[*basis, "transport_task.pending_outcome"],
            anomalies=anomalies,
        )
    if facts["bin_roller"].open_count:
        return SortingTaskBusinessState(
            stage="WAIT_BIN_ROLLER",
            stage_basis=[*basis, "bin_roller_face_work.phase"],
            anomalies=anomalies,
        )
    if facts["device"].open_count:
        return SortingTaskBusinessState(
            stage="WAIT_DEVICE_RESULT",
            stage_basis=[*basis, "ecs_command.status"],
            anomalies=anomalies,
        )
    if facts["wms"].open_count:
        return SortingTaskBusinessState(
            stage="WAIT_WMS_RESULT",
            stage_basis=[*basis, "reliable_message.status"],
            anomalies=anomalies,
        )
    return SortingTaskBusinessState(stage="EXECUTING", stage_basis=basis, anomalies=anomalies)


def _merge_completeness(facts: dict[str, DomainFacts]) -> dict[str, Any]:
    merged = Completeness()
    for domain, fact in facts.items():
        for limitation in fact.completeness.limitations:
            merged.add(f"{domain}:{limitation}", fact.completeness.state)
    return merged.as_dict()


def _stats(fact: DomainFacts, *, detail_available: bool) -> SortingTaskDomainStats:
    return SortingTaskDomainStats(
        related_count=fact.related_count,
        open_count=fact.open_count,
        anomaly_count=fact.anomaly_count,
        detail_available=detail_available,
        completeness=fact.completeness.as_dict(),
    )


def _query_links(task: SortingTaskRecord, evidence: TaskEvidence, facts: dict[str, DomainFacts]):
    owner = quote(task.owner_domain, safe="")
    workline = quote(str(task.work_line_id), safe="")
    links = {
        "transport": [
            f"/api/v1/transports/{quote(task_id, safe='')}/history"
            for task_id in sorted(evidence.transport_task_ids)
        ],
        "bin_roller": [],
        "device": [
            f"/api/v1/device-interactions?owner_domain={owner}&command_code={quote(code, safe='')}"
            for code in sorted(evidence.command_codes)
        ],
        "wms": [
            f"/api/v1/wms/operations/{quote(operation_id, safe='')}/history?owner_domain={owner}"
            for operation_id in sorted(evidence.operation_ids)
        ],
    }
    if facts["bin_roller"].related_count:
        links["bin_roller"].append(
            f"/api/v1/bin-roller/scopes/{quote(task.task_id, safe='')}/history"
            f"?owner_domain={owner}&workline_id={workline}"
        )
    return links


async def read_monitoring(
    session: AsyncSession, task_id: str, *, workline_id: int | None = None
) -> dict[str, Any]:
    task = await session.get(SortingTaskRecord, task_id)
    if task is None or (workline_id is not None and task.work_line_id != workline_id):
        raise AppError(ErrorCode.NOT_FOUND, "SORTING 任务不存在")
    line = await session.get(WorkLine, task.work_line_id)
    if line is None or line.business_code != task.owner_domain:
        raise AppError(ErrorCode.NOT_FOUND, "SORTING 任务工作线不匹配")

    readers: dict[str, SortingTaskMonitoringReader] = {
        "smt_manual": SmtManualMonitoringReader(),
        "smt_auto": SmtAutoMonitoringReader(),
    }
    evidence = await readers[task.owner_domain].read(session, task)
    facts = {
        "transport": await _transport_facts(session, task, evidence),
        "bin_roller": await _bin_roller_facts(session, task),
        "device": await _device_facts(session, task, evidence),
        "wms": await _wms_facts(session, task, evidence),
    }
    for fact in facts.values():
        if fact.related_count == 0:
            fact.completeness.add("NO_RELATED_FACTS", "NOT_RECORDED")
    query_links = _query_links(task, evidence, facts)
    response = SortingTaskMonitoringResponse(
        task=SortingTaskMonitoringTask(
            task_id=task.task_id,
            task_type="SORTING",
            business_code=task.owner_domain,
            status=task.status,
            workline_id=task.work_line_id,
            queue_revision=task.queue_revision,
            plan_revision=task.plan_revision,
            revision={"queue": task.queue_revision, "plan": task.plan_revision},
        ),
        business=_business_stage(task, facts),
        domain_stats={
            domain: _stats(facts[domain], detail_available=bool(query_links[domain]))
            for domain in DOMAINS
        },
        detail=SortingTaskMonitoringDetail(
            domains=list(DOMAINS),
            query_links=query_links,
        ),
        observed_at=utc_now(),
        completeness=_merge_completeness(facts),
    )
    return response.model_dump(mode="json")
