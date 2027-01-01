"""Shared sorting task input and request ledgers.

These tables are business-state ledgers.  They retain the accepted operation
identity, plan/revision facts, and pending business intent that the sorting
orchestrator needs for idempotency and recovery.  HTTP exchange history lives
in the integration history tables and is linked by operation/message identity.
"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

from .models import SortingTaskRecord


class SortingTaskInput(Base):
    __tablename__ = "sorting_task_inputs"
    __table_args__ = (
        UniqueConstraint("operation", "operation_id", name="sorting_input_identity"),
        UniqueConstraint("id", "task_id"),
        Index(
            "sorting_input_plan",
            "task_id",
            "applied_plan_revision",
            unique=True,
            postgresql_where=text("applied_plan_revision IS NOT NULL"),
            sqlite_where=text("applied_plan_revision IS NOT NULL"),
        ),
        CheckConstraint(
            "disposition IS NULL OR disposition IN ('BLOCKED','REJECTED','APPLIED','DUPLICATE')",
            name="sorting_input_disposition",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("sorting_task.task_id"), index=True)
    operation: Mapped[str] = mapped_column(String(200))
    operation_id: Mapped[str] = mapped_column(String(200))
    request_timestamp: Mapped[int | None] = mapped_column(BigInteger)
    first_received_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    effective_digest: Mapped[str | None] = mapped_column(String(128))
    contract_version: Mapped[str | None] = mapped_column(String(50))
    effective_request: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    disposition: Mapped[str | None] = mapped_column(String(20))
    block_reason: Mapped[str | None] = mapped_column(String(100))
    business_outcome: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    outcome_recorded_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    requested_revision: Mapped[int | None] = mapped_column(BigInteger)
    plan_revision: Mapped[int | None] = mapped_column(BigInteger)
    applied_plan_revision: Mapped[int | None] = mapped_column(BigInteger)
    applied_queue_revision: Mapped[int | None] = mapped_column(BigInteger)
    canonical_input_id: Mapped[int | None] = mapped_column(ForeignKey("sorting_task_inputs.id"))
    supply_change_id: Mapped[str | None] = mapped_column(String(200))
    target_job_id: Mapped[str | None] = mapped_column(String(100))
    target_preparation_action_id: Mapped[str | None] = mapped_column(String(100))
    source_rack_job_id: Mapped[str | None] = mapped_column(String(100))
    source_preparation_action_id: Mapped[str | None] = mapped_column(String(100))
    supply_change: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))

    # MANUAL uses the same task input ledger with a business-specific shape.
    receipt_id: Mapped[int | None] = mapped_column(BigInteger)
    work_line_id: Mapped[int | None] = mapped_column(BigInteger)
    timestamp: Mapped[int | None] = mapped_column(BigInteger)
    payload: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    state: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(200))
    is_plan_record: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    rack_id: Mapped[str | None] = mapped_column(String(100))
    rack_face: Mapped[str | None] = mapped_column(String(20))
    bin_code: Mapped[str | None] = mapped_column(String(100))
    arrival_id: Mapped[str | None] = mapped_column(String(200))
    completed_at: Mapped[int | None] = mapped_column(BigInteger)
    completion_result: Mapped[str | None] = mapped_column(String(64))
    original_operation_id: Mapped[str | None] = mapped_column(String(200))
    target_action_id: Mapped[str | None] = mapped_column(String(200))

    task: Mapped[SortingTaskRecord] = relationship()


class SortingTaskRequest(Base):
    __tablename__ = "sorting_task_requests"
    __table_args__ = (
        UniqueConstraint("operation", "operation_id", name="sorting_request_identity"),
        Index(
            "sorting_request_message",
            "message_id",
            unique=True,
            postgresql_where=text("purpose IS NOT NULL"),
            sqlite_where=text("purpose IS NOT NULL"),
        ),
        Index(
            "sorting_request_open",
            "task_id",
            "purpose",
            unique=True,
            postgresql_where=text("unresolved"),
            sqlite_where=text("unresolved = 1"),
        ),
        Index("sorting_request_due", "task_id", "purpose", "unresolved", "next_eligible_at_ms"),
        CheckConstraint(
            "purpose IS NULL OR purpose IN ('PREPARE','COMPLETION')",
            name="sorting_request_purpose",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("sorting_task.task_id"), index=True)
    purpose: Mapped[str | None] = mapped_column(String(32))
    operation: Mapped[str] = mapped_column(String(200))
    operation_id: Mapped[str] = mapped_column(String(200))
    message_id: Mapped[int] = mapped_column(BigInteger)
    requested_plan_revision: Mapped[int | None] = mapped_column(BigInteger)
    request_data: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    response_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    response_recorded_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    consumed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    unresolved: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    completion_result: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    retry_after_ms: Mapped[int | None] = mapped_column(BigInteger)
    next_eligible_at_ms: Mapped[int | None] = mapped_column(BigInteger)

    # MANUAL request facts share this durable request ledger.
    kind: Mapped[str | None] = mapped_column(String(32))
    work_line_id: Mapped[int | None] = mapped_column(BigInteger)
    arrival_id: Mapped[str | None] = mapped_column(String(200))
    rack_work_id: Mapped[str | None] = mapped_column(String(200))
    action_id: Mapped[str | None] = mapped_column(String(200))
    plan_revision: Mapped[int | None] = mapped_column(BigInteger)
    request_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    basis: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    response: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    state: Mapped[str | None] = mapped_column(String(32), default="REQUESTED")
    decision_code: Mapped[str | None] = mapped_column(String(64))
    saved_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    due_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    previous_operation_id: Mapped[str | None] = mapped_column(String(200))

    task: Mapped[SortingTaskRecord] = relationship()


__all__ = ["SortingTaskInput", "SortingTaskRequest"]
