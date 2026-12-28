"""Independent opening-machine business facts and pending work."""

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Index,
    String,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.orm import Mapped, aliased, mapped_column

from app.models.base import Base


class OpeningTask(Base):
    __tablename__ = "opening_machine_task"
    __table_args__ = (
        CheckConstraint(
            "state IN ('QUEUED','STARTING','STARTED','COMPLETED','CANCELLED')", name="state"
        ),
        CheckConstraint(
            "requested_sets > 0 AND (execution_target_sets IS NULL OR execution_target_sets > 0)",
            name="quantities",
        ),
        CheckConstraint(
            "(upper_qty IS NULL OR upper_qty > 0) AND (lower_qty IS NULL OR lower_qty > 0) "
            "AND upper_processed_qty >= 0 AND lower_processed_qty >= 0",
            name="cover_quantities",
        ),
        UniqueConstraint("task_id", name="task_id"),
        Index("opening_machine_task_pending_idx", "pending", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128))
    workline_code: Mapped[str] = mapped_column(String(128))
    product_code: Mapped[str] = mapped_column(String(128))
    task_version: Mapped[int] = mapped_column(BigInteger)
    requested_sets: Mapped[int] = mapped_column(BigInteger)
    execution_target_sets: Mapped[int | None] = mapped_column(BigInteger)
    dispatch_sequence: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16), server_default="QUEUED")
    pending: Mapped[bool] = mapped_column(server_default=text("true"))
    wait_reason: Mapped[str | None] = mapped_column(String(64))
    source_event_receipt_id: Mapped[int | None] = mapped_column(BigInteger)
    started_operation_id: Mapped[str | None] = mapped_column(String(36))
    started_message_id: Mapped[int | None] = mapped_column(BigInteger)
    upper_carton_id: Mapped[str | None] = mapped_column(String(128))
    lower_carton_id: Mapped[str | None] = mapped_column(String(128))
    upper_qty: Mapped[int | None] = mapped_column(BigInteger)
    lower_qty: Mapped[int | None] = mapped_column(BigInteger)
    upper_processed_qty: Mapped[int] = mapped_column(BigInteger, server_default="0")
    lower_processed_qty: Mapped[int] = mapped_column(BigInteger, server_default="0")
    supply_report_operation_id: Mapped[str | None] = mapped_column(String(36))
    supply_report_message_id: Mapped[int | None] = mapped_column(BigInteger)
    completed_operation_id: Mapped[str | None] = mapped_column(String(36))


class OpeningCarton(Base):
    __tablename__ = "opening_machine_carton"
    __table_args__ = (
        CheckConstraint("cover_type IN ('UPPER','LOWER')", name="cover_type"),
        CheckConstraint("available_pcs >= 0", name="available_pcs"),
        CheckConstraint("location IN ('OP-WORK01','OP-BUFFER01')", name="location"),
        CheckConstraint(
            "state IN ('AVAILABLE','AT_WORK','CACHED','RESERVED','CONSUMED')", name="state"
        ),
        UniqueConstraint("carton_id", name="carton_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    carton_id: Mapped[str] = mapped_column(String(128))
    task_id: Mapped[str] = mapped_column(String(128))
    product_code: Mapped[str] = mapped_column(String(128))
    cover_type: Mapped[str] = mapped_column(String(8))
    barcode: Mapped[str] = mapped_column(String(512))
    available_pcs: Mapped[int] = mapped_column(BigInteger)
    location: Mapped[str] = mapped_column(String(64), server_default="OP-WORK01")
    source_command_code: Mapped[str | None] = mapped_column(String(36))
    state: Mapped[str] = mapped_column(String(16), server_default="AVAILABLE")


class OpeningSupplyEntry(Base):
    __tablename__ = "opening_machine_supply_entry"
    __table_args__ = (
        CheckConstraint("cover_type IN ('UPPER','LOWER')", name="cover_type"),
        CheckConstraint(
            "drawn_pcs >= 0 AND success_pcs >= 0 AND ng_pcs >= 0", name="counts_nonnegative"
        ),
        CheckConstraint("drawn_pcs = success_pcs + ng_pcs", name="counts"),
        UniqueConstraint("task_id", "carton_id", "sequence_no", name="task_carton_sequence"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128))
    carton_id: Mapped[str | None] = mapped_column(String(128))
    product_code: Mapped[str] = mapped_column(String(128))
    cover_type: Mapped[str] = mapped_column(String(8))
    sequence_no: Mapped[int] = mapped_column(BigInteger)
    drawn_pcs: Mapped[int] = mapped_column(BigInteger)
    success_pcs: Mapped[int] = mapped_column(BigInteger)
    ng_pcs: Mapped[int] = mapped_column(BigInteger)
    operation_id: Mapped[str | None] = mapped_column(String(36), unique=True)
    pending: Mapped[bool] = mapped_column(server_default=text("true"))
    payload: Mapped[dict] = mapped_column(JSON)


class OpeningAction(Base):
    __tablename__ = "opening_machine_action"
    __table_args__ = (
        CheckConstraint(
            "kind IN ("
            "'PICK_AND_PUT','OPEN_CARTON','CARTON_LOAD_REQUEST','MOVE_BACKWARD',"
            "'TASK_COMPLETED','EXCEPTION_NOTIFY'"
            ")",
            name="kind",
        ),
        CheckConstraint("state IN ('PENDING','SENT','APPLIED','FAILED')", name="state"),
        UniqueConstraint("task_id", "kind", "sequence_no", name="task_kind_sequence"),
        UniqueConstraint("call_key", name="opening_machine_action_call_key_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128))
    carton_id: Mapped[str | None] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(32))
    sequence_no: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16), server_default="PENDING")
    action_ref: Mapped[str] = mapped_column("call_key", String(128))
    command_code: Mapped[str | None] = mapped_column(String(36), unique=True)
    device_code: Mapped[str] = mapped_column(String(128))
    request_data: Mapped[dict] = mapped_column(JSON)
    pending: Mapped[bool] = mapped_column(server_default=text("true"))

    @classmethod
    def has_carton_successor(cls):
        """Old workers cleared pending before the scan or arrival was consumed."""
        successor = aliased(cls)
        return (
            select(successor.id)
            .where(
                successor.task_id == cls.task_id,
                successor.id != cls.id,
                successor.kind.in_(("OPEN_CARTON", "CARTON_LOAD_REQUEST")),
                successor.carton_id == cls.carton_id,
            )
            .exists()
        )
