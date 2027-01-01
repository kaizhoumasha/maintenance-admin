"""Shared task-scoped rack, bin, decision, and material ledgers."""

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, synonym, validates

from app.core.clock import unix_ms
from app.models.base import Base


def _now_ms():
    return unix_ms(datetime.now(UTC))


def _snapshot():
    return JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


def _owner_fk(column, target, *, alter=False):
    return ForeignKeyConstraint(
        [column, "task_id"],
        [target, target.split(".")[0] + ".task_id"],
        use_alter=alter,
        deferrable=True if alter else None,
    )


class SortingRack(Base):
    __tablename__ = "sorting_racks"
    __table_args__ = (
        UniqueConstraint("rack_assignment_id", "task_id"),
        _owner_fk("plan_input_id", "sorting_task_inputs.id"),
        _owner_fk("cancelled_by_input_id", "sorting_task_inputs.id"),
        _owner_fk(
            "first_work_plan_round_id", "sorting_decision_rounds.decision_round_id", alter=True
        ),
        Index(
            "sorting_face_identity",
            "task_id",
            "plan_revision",
            "assignment_kind",
            "rack_id",
            "rack_face",
            unique=True,
            postgresql_where=text("assignment_kind <> 'MANUAL_DIRECT_PICK'"),
            sqlite_where=text("assignment_kind <> 'MANUAL_DIRECT_PICK'"),
        ),
        Index(
            "sorting_manual_member_identity",
            "task_id",
            "plan_revision",
            "assignment_kind",
            "rack_id",
            "rack_face",
            "slot_id",
            unique=True,
            postgresql_where=text("assignment_kind = 'MANUAL_DIRECT_PICK'"),
            sqlite_where=text("assignment_kind = 'MANUAL_DIRECT_PICK'"),
        ),
        Index(
            "sorting_whole_rack",
            "task_id",
            "plan_revision",
            "assignment_kind",
            "rack_id",
            unique=True,
            postgresql_where=text("rack_face IS NULL"),
            sqlite_where=text("rack_face IS NULL"),
        ),
        CheckConstraint(
            "assignment_kind IN ('BIN_SOURCE_FACE','INBOUND_SOURCE_RACK',"
            "'OUTBOUND_TARGET_FACE','OUTBOUND_RETURN_FACE','MANUAL_DIRECT_PICK')",
            name="sorting_racks_assignment_kind",
        ),
        CheckConstraint("rack_role IN ('SUPPLY','TARGET','RETURN')", name="sorting_racks_role"),
        CheckConstraint(
            "status IN ('PLANNED','PENDING','STARTED','ACTIVE','COMPLETED','CANCELLED',"
            "'SUPERSEDED','REVIEW')",
            name="sorting_racks_status",
        ),
        CheckConstraint(
            "departure_state IN ('NOT_REQUESTED','WAITING','READY','ACCEPTED','UNKNOWN',"
            "'CLOSED','CLOSED_BY_SCOPE')",
            name="sorting_racks_departure_state",
        ),
        CheckConstraint(
            "arrival_state IN ('NOT_REQUESTED','REQUESTED','ARRIVED','FAILED','UNKNOWN')",
            name="sorting_racks_arrival_state",
        ),
        Index("sorting_racks_task_revision_status", "task_id", "plan_revision", "status"),
        Index(
            "sorting_racks_pending", "task_id", "pending", "next_check_at_ms", "rack_assignment_id"
        ),
        Index("sorting_racks_physical_status", "work_line_id", "status", "pending"),
    )

    id: Mapped[int] = mapped_column("rack_assignment_id", primary_key=True)
    rack_assignment_id = synonym("id")
    task_id: Mapped[str] = mapped_column(ForeignKey("sorting_task.task_id"), index=True)
    plan_revision: Mapped[int] = mapped_column(BigInteger)
    plan_input_id: Mapped[int | None] = mapped_column(Integer)
    work_line_id: Mapped[int | None] = mapped_column(BigInteger)
    workline_code: Mapped[str | None] = mapped_column(String(100))
    task_type: Mapped[str | None] = mapped_column(String(32))
    assignment_kind: Mapped[str] = mapped_column(
        String(32), default="MANUAL_DIRECT_PICK", server_default="MANUAL_DIRECT_PICK"
    )

    rack_id: Mapped[str] = mapped_column(String(100))
    rack_face: Mapped[str | None] = mapped_column(String(10))
    slot_id: Mapped[str | None] = mapped_column(String(100))
    rack_role: Mapped[str] = mapped_column(String(32), default="SUPPLY", server_default="SUPPLY")
    plan_operation_id: Mapped[str | None] = mapped_column(String(200))
    plan_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    rack_job_id: Mapped[str | None] = mapped_column(String(200))
    preparation_action_id: Mapped[str | None] = mapped_column(String(200))
    departure_job_id: Mapped[str | None] = mapped_column(String(200))
    departure_action_id: Mapped[str | None] = mapped_column(String(200))
    departure_state: Mapped[str] = mapped_column(
        String(32), default="NOT_REQUESTED", server_default="NOT_REQUESTED"
    )
    departure_submit_operation_id: Mapped[str | None] = mapped_column(String(200))
    departure_submit_message_id: Mapped[int | None] = mapped_column(BigInteger)
    departure_result_ref: Mapped[str | None] = mapped_column(String(200))
    departure_basis: Mapped[dict | None] = mapped_column(_snapshot())
    departure_observed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    arrival_state: Mapped[str] = mapped_column(
        String(32), default="NOT_REQUESTED", server_default="NOT_REQUESTED"
    )
    status: Mapped[str] = mapped_column(String(20), default="PLANNED", server_default="PLANNED")
    arrived_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    cancelled_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    cancelled_by_input_id: Mapped[int | None] = mapped_column(Integer)
    cancel_basis: Mapped[dict | None] = mapped_column(_snapshot())
    closed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    completion_basis: Mapped[dict | None] = mapped_column(_snapshot())
    pending: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    next_check_at_ms: Mapped[int | None] = mapped_column(BigInteger)

    rack_array_index: Mapped[int | None]
    face_array_index: Mapped[int | None]
    supply_change_id: Mapped[str | None] = mapped_column(String(200))
    manual_bypass_evidence: Mapped[dict | None] = mapped_column(_snapshot())
    withdrawn_at_ms = synonym("cancelled_at_ms")
    withdrawn_by_input_id = synonym("cancelled_by_input_id")
    first_work_plan_round_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    terminal_basis: Mapped[dict | None] = mapped_column(_snapshot())
    terminal_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    normal_plan_due: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    # MANUAL plan members reuse this ledger with their original string identity.
    manual_member_id: Mapped[str | None] = mapped_column("id", String(200), unique=True)
    kind: Mapped[str | None] = mapped_column(String(32))
    member_order: Mapped[int | None] = mapped_column(Integer)
    cancelled_operation_id: Mapped[str | None] = mapped_column(String(200))
    rack_work_id: Mapped[str | None] = mapped_column(String(200))
    arrival_report_operation_id: Mapped[str | None] = mapped_column(String(200))
    __mapper_args__ = {"polymorphic_on": assignment_kind}


class AutoSupplyMember(SortingRack):
    __mapper_args__ = {"polymorphic_identity": "BIN_SOURCE_FACE"}


class AutoInboundSourceMember(SortingRack):
    __mapper_args__ = {"polymorphic_identity": "INBOUND_SOURCE_RACK"}


class AutoOutboundSourceMember(SortingRack):
    __mapper_args__ = {"polymorphic_identity": "OUTBOUND_RETURN_FACE"}


class TargetRack(SortingRack):
    __mapper_args__ = {"polymorphic_identity": "OUTBOUND_TARGET_FACE"}


class SortingBin(Base):
    __tablename__ = "sorting_bins"
    __table_args__ = (
        UniqueConstraint("work_line_id", "arrival_id", name="sorting_bins_arrival_identity"),
        CheckConstraint(
            "association IN ('TASK','NO_TASK','EXCEPTION')", name="sorting_bins_association"
        ),
        CheckConstraint(
            "origin_kind IN ('RACK_BATCH','DIRECT_BIN')", name="sorting_bins_origin_kind"
        ),
        CheckConstraint(
            "status IN ('PENDING','AT_SCAN2','COMPLETED','CANCELLED','REVIEW','SUPERSEDED')",
            name="sorting_bins_status",
        ),
        UniqueConstraint("sorting_bin_id", "task_id"),
        _owner_fk("sorting_rack_id", "sorting_racks.rack_assignment_id"),
        UniqueConstraint("task_id", "plan_revision", "bin_member_ref", name="sorting_bin_ref"),
        Index(
            "sorting_bin_member",
            "task_id",
            "plan_revision",
            "bin_code",
            unique=True,
            postgresql_where=text("association='TASK' AND production_hold_reason IS NULL"),
            sqlite_where=text("association='TASK' AND production_hold_reason IS NULL"),
        ),
        CheckConstraint(
            "origin_kind <> 'RACK_BATCH' OR (sorting_rack_id IS NOT NULL AND "
            "bin_member_ref IS NOT NULL AND inbound_batch_operation_id IS NOT NULL "
            "AND task_id IS NOT NULL AND plan_revision IS NOT NULL AND bin_code IS NOT NULL)",
            name="batch_identity",
        ),
        CheckConstraint(
            "status <> 'COMPLETED' OR (scan2_release_command_code IS NOT NULL AND "
            "scan2_release_consumed_at_ms IS NOT NULL AND scan2_release_ref IS NOT NULL)",
            name="released",
        ),
        Index(
            "sorting_bin_due",
            "sorting_bin_id",
            postgresql_where=text("pending"),
            sqlite_where=text("pending = 1"),
        ),
        Index(
            "sorting_bin_release_due",
            "sorting_bin_id",
            postgresql_where=text(
                "scan2_release_command_code IS NOT NULL AND scan2_release_consumed_at_ms IS NULL"
            ),
            sqlite_where=text(
                "scan2_release_command_code IS NOT NULL AND scan2_release_consumed_at_ms IS NULL"
            ),
        ),
        Index("sorting_bins_batch", "task_id", "inbound_batch_operation_id"),
        Index("sorting_bins_task_revision_status", "task_id", "plan_revision", "status"),
        Index("sorting_bins_pending", "task_id", "pending", "next_check_at_ms", "sorting_bin_id"),
        Index("sorting_bins_workline_pending", "work_line_id", "status", "pending"),
    )

    id: Mapped[int] = mapped_column("sorting_bin_id", primary_key=True)
    sorting_bin_id = synonym("id")
    task_id: Mapped[str | None] = mapped_column(ForeignKey("sorting_task.task_id"), index=True)
    plan_revision: Mapped[int | None] = mapped_column(BigInteger)
    work_line_id: Mapped[int] = mapped_column(BigInteger)
    workline_code: Mapped[str | None] = mapped_column(String(100))
    task_type: Mapped[str | None] = mapped_column(String(32))
    sorting_rack_id: Mapped[int | None] = mapped_column(Integer)
    arrival_id: Mapped[str | None] = mapped_column(String(200))
    device_code: Mapped[str | None] = mapped_column(String(100))
    raw_bin_code: Mapped[str | None] = mapped_column(String(100))
    scanned_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    association: Mapped[str] = mapped_column(
        String(20), default="NO_TASK", server_default="NO_TASK"
    )
    origin_kind: Mapped[str] = mapped_column(
        String(20), default="DIRECT_BIN", server_default="DIRECT_BIN"
    )
    bin_member_ref: Mapped[str | None] = mapped_column(String(200))
    bin_code: Mapped[str | None] = mapped_column(String(100))
    bin_location: Mapped[str | None] = mapped_column(String(100))
    cell_id: Mapped[str | None] = mapped_column(String(100))
    inbound_batch_operation_id: Mapped[str | None] = mapped_column(String(200))
    inbound_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    arrival_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    status: Mapped[str] = mapped_column(String(20), default="PENDING", server_default="PENDING")
    scan2_release_ref: Mapped[str | None] = mapped_column(String(200))
    scan2_release_command_code: Mapped[str | None] = mapped_column(String(200))
    scan2_release_result_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    scan2_release_consumed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    scan2_released_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    cancelled_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    cancel_basis: Mapped[dict | None] = mapped_column(_snapshot())
    completion_basis: Mapped[dict | None] = mapped_column(_snapshot())
    pending: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    next_check_at_ms: Mapped[int | None] = mapped_column(BigInteger)

    business_type: Mapped[str | None] = mapped_column(String(20))
    production_hold_reason: Mapped[str | None] = mapped_column(String(100))
    confirmation_operation_id: Mapped[str | None] = mapped_column(String(200))
    exception_basis: Mapped[dict | None] = mapped_column(_snapshot())
    terminal_basis: Mapped[dict | None] = mapped_column(_snapshot())
    terminal_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    normal_plan_due: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    release_decided_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    # MANUAL keeps its admission and completion state in the same arrival row.
    scanned_at: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(200))
    admission_operation_id: Mapped[str | None] = mapped_column(String(200))
    completed_operation_id: Mapped[str | None] = mapped_column(String(200))
    completed_result: Mapped[str | None] = mapped_column(String(64))
    command_code: Mapped[str | None] = mapped_column(String(200))
    target_job_id: Mapped[str | None] = mapped_column(String(200))
    target_action_id: Mapped[str | None] = mapped_column(String(200))
    release_command_code = synonym("scan2_release_command_code")
    release_result_ref = synonym("scan2_release_ref")
    release_result_snapshot = synonym("scan2_release_result_snapshot")
    release_consumed_at_ms = synonym("scan2_release_consumed_at_ms")


def _subject(context):
    fields = context.get_current_parameters()
    if fields.get("material_id") is not None:
        return "MATERIAL"
    return "BIN" if fields.get("sorting_bin_id") is not None else "RACK_MEMBER"


class SortingDecisionRound(Base):
    __tablename__ = "sorting_decision_rounds"
    __table_args__ = (
        UniqueConstraint("decision_round_id", "task_id"),
        _owner_fk("previous_round_id", "sorting_decision_rounds.decision_round_id"),
        _owner_fk("material_id", "sorting_materials.material_id", alter=True),
        _owner_fk("trigger_plate_id", "sorting_materials.material_id", alter=True),
        _owner_fk("sorting_bin_id", "sorting_bins.sorting_bin_id"),
        _owner_fk("sorting_rack_id", "sorting_racks.rack_assignment_id"),
        CheckConstraint(
            "round_no >= 1 AND ((purpose = 'WORK_PLAN' AND material_id IS NULL "
            "AND ((sorting_bin_id IS NOT NULL AND source_preparation_action_id IS NULL) "
            "OR (sorting_bin_id IS NULL AND source_preparation_action_id IS NOT NULL))) "
            "OR (purpose <> 'WORK_PLAN' AND material_id IS NOT NULL AND sorting_bin_id IS NULL))",
            name="subject",
        ),
        Index("sorting_round_rack", "task_id", "sorting_rack_id", "purpose", "unresolved"),
        Index("sorting_round_material", "material_id", "purpose", "round_no"),
        Index("sorting_round_bin", "sorting_bin_id", "purpose", "round_no"),
        Index(
            "sorting_round_unresolved",
            "task_id",
            "purpose",
            "stage_key",
            unique=True,
            postgresql_where=text("unresolved"),
            sqlite_where=text("unresolved = 1"),
        ),
        UniqueConstraint("operation", "operation_id", name="sorting_decision_round_identity"),
        UniqueConstraint(
            "task_id", "purpose", "stage_key", "round_no", name="sorting_decision_round_stage"
        ),
        CheckConstraint(
            "purpose IN ('WORK_PLAN','EMPTY_DECIDE','MATERIAL_DECIDE')",
            name="sorting_decision_round_purpose",
        ),
        CheckConstraint(
            "subject_kind IN ('RACK_MEMBER','BIN','MATERIAL')",
            name="sorting_decision_round_subject_kind",
        ),
        CheckConstraint(
            "round_state IN ('REQUESTED','WAITING','ACCEPTED','REJECTED','RETRY','SOURCE_DONE',"
            "'UNKNOWN','CONFLICT')",
            name="sorting_decision_round_state",
        ),
        Index(
            "sorting_decision_round_pending",
            "task_id",
            "unresolved",
            "next_eligible_at_ms",
            "decision_round_id",
        ),
    )

    id: Mapped[int] = mapped_column("decision_round_id", primary_key=True)
    decision_round_id = synonym("id")
    task_id: Mapped[str] = mapped_column(ForeignKey("sorting_task.task_id"), index=True)
    purpose: Mapped[str] = mapped_column(String(30))
    subject_kind: Mapped[str] = mapped_column(String(20), default=_subject)
    source_preparation_action_id: Mapped[str | None] = mapped_column(String(200))
    trigger_plate_id: Mapped[int | None] = mapped_column(Integer)
    wait_recorded_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    business_type: Mapped[str] = mapped_column(String(20))
    __mapper_args__ = {"polymorphic_on": business_type}
    plate_id = synonym("material_id")
    bin_work_id = synonym("sorting_bin_id")
    request_data = synonym("request_snapshot")
    response_recorded_at_ms = synonym("response_received_at_ms")
    sorting_rack_id: Mapped[int | None] = mapped_column(Integer)
    sorting_bin_id: Mapped[int | None] = mapped_column(Integer)
    material_id: Mapped[int | None] = mapped_column(Integer)
    flow_kind: Mapped[str | None] = mapped_column(String(32))
    stage_key: Mapped[str] = mapped_column(String(200))
    round_no: Mapped[int] = mapped_column(Integer)
    normal_continuation: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    operation: Mapped[str] = mapped_column(String(128))
    operation_id: Mapped[str] = mapped_column(String(200))
    message_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    previous_round_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    request_snapshot: Mapped[dict] = mapped_column(_snapshot())
    source_rack_bindings: Mapped[dict | None] = mapped_column(_snapshot())
    response_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    round_state: Mapped[str] = mapped_column(String(20), default="REQUESTED")
    result: Mapped[str | None] = mapped_column(String(20))
    unresolved: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    retry_after_ms: Mapped[int | None] = mapped_column(BigInteger)
    next_eligible_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    requested_at_ms: Mapped[int] = mapped_column(BigInteger, default=_now_ms)
    response_received_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    consumed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    error_code: Mapped[str | None] = mapped_column(String(128))

    @validates("response_snapshot")
    def record_response(self, key, snapshot):
        data = (snapshot or {}).get("data") or {}
        if isinstance(data, dict):
            self.result = data.get("result")
            self.round_state = {
                "WAIT": "WAITING",
                "ACCEPT": "ACCEPTED",
                "READY": "ACCEPTED",
                "REJECT": "REJECTED",
                "RETRY": "RETRY",
                "SOURCE_DONE": "SOURCE_DONE",
                "SOURCE_ABSENT": "SOURCE_DONE",
                "NO_WORK": "SOURCE_DONE",
            }.get(self.result, "UNKNOWN")
        return snapshot


class AutoInboundDecisionRound(SortingDecisionRound):
    __mapper_args__ = {"polymorphic_identity": "inbound"}


class AutoOutboundDecisionRound(SortingDecisionRound):
    __mapper_args__ = {"polymorphic_identity": "outbound"}


class SortingMaterial(Base):
    __tablename__ = "sorting_materials"
    __table_args__ = (
        CheckConstraint(
            "flow_kind IN ('PUTAWAY','OUTBOUND_BIN','OUTBOUND_RACKSLOT')",
            name="sorting_materials_flow_kind",
        ),
        CheckConstraint(
            "grant_kind IN ('WORK_PLAN','NEXT_SOURCE_ACTION','EMPTY_RETRY')",
            name="sorting_materials_grant_kind",
        ),
        CheckConstraint(
            "source_kind IN ('RACK_BIN_CELL','BIN_CELL','RACK_SLOT')",
            name="sorting_materials_source_kind",
        ),
        CheckConstraint(
            "target_kind IN ('BIN_CELL','RACK_SLOT','NG_ZONE')",
            name="sorting_materials_target_kind",
        ),
        CheckConstraint(
            "business_status IN ('OPEN','COMPLETED','CANCELLED','REVIEW')",
            name="sorting_materials_business_status",
        ),
        CheckConstraint(
            "decision_state IN ('NOT_REQUESTED','PENDING','WAITING','ACCEPTED',"
            "'REJECTED','BARCODE_RESCAN')",
            name="sorting_materials_decision_state",
        ),
        CheckConstraint(
            "execution_state IN ('NOT_STARTED','PICKING','AT_SCAN','TARGET_PREPARING',"
            "'PUT_PENDING',"
            "'PUTTING','PUT_SUCCEEDED','FAILED','UNKNOWN')",
            name="sorting_materials_execution_state",
        ),
        CheckConstraint(
            "report_state IN ('NOT_REQUIRED','PENDING','RECORDED','DUPLICATE',"
            "'UNKNOWN','CONFLICT')",
            name="sorting_materials_report_state",
        ),
        CheckConstraint(
            "source_disposition IS NULL OR source_disposition IN ('CONTINUE','CLOSE')",
            name="sorting_materials_source_disposition",
        ),
        UniqueConstraint("material_id", "task_id"),
        _owner_fk("grant_round_id", "sorting_decision_rounds.decision_round_id"),
        _owner_fk("final_decision_round_id", "sorting_decision_rounds.decision_round_id"),
        _owner_fk("current_decision_round_id", "sorting_decision_rounds.decision_round_id"),
        _owner_fk("sorting_bin_id", "sorting_bins.sorting_bin_id"),
        _owner_fk("sorting_rack_id", "sorting_racks.rack_assignment_id"),
        _owner_fk("authorized_by_material_id", "sorting_materials.material_id"),
        _owner_fk("next_source_material_id", "sorting_materials.material_id"),
        UniqueConstraint("authorized_by_material_id", name="sorting_one_successor"),
        CheckConstraint(
            "(grant_kind='NEXT_SOURCE_ACTION') = (authorized_by_material_id IS NOT NULL)",
            name="grant_parent",
        ),
        CheckConstraint(
            "(next_source_material_id IS NULL) = (next_source_action_consumed_at_ms IS NULL)",
            name="consumption",
        ),
        CheckConstraint(
            "(flow_kind='PUTAWAY' AND business_type='inbound' AND source_kind='RACK_BIN_CELL' "
            "AND sorting_bin_id IS NOT NULL AND source_bin_code IS NOT NULL AND source_cell_id "
            "IS NOT NULL AND source_rack_id IS NOT NULL) OR "
            "(flow_kind='OUTBOUND_BIN' AND business_type='outbound' AND source_kind='BIN_CELL' "
            "AND sorting_bin_id IS NOT NULL AND sorting_rack_id IS NULL AND source_bin_code IS "
            "NOT NULL AND source_cell_id IS NOT NULL) OR "
            "(flow_kind='OUTBOUND_RACKSLOT' AND business_type='outbound' AND "
            "source_kind='RACK_SLOT' "
            "AND sorting_bin_id IS NULL AND sorting_rack_id IS NOT NULL AND source_rack_id IS "
            "NOT NULL AND source_rack_face IS NOT NULL AND source_slot_id IS NOT NULL)",
            name="source",
        ),
        CheckConstraint(
            "decision_state <> 'ACCEPTED' OR (target_kind IS NOT NULL AND "
            "((flow_kind='PUTAWAY' AND target_kind='BIN_CELL') OR "
            "(flow_kind<>'PUTAWAY' AND target_kind='RACK_SLOT')))",
            name="accept_target",
        ),
        CheckConstraint(
            "decision_state <> 'REJECTED' OR (target_kind IS NOT NULL AND target_kind='NG_ZONE')",
            name="reject_target",
        ),
        CheckConstraint(
            "execution_state <> 'PUT_SUCCEEDED' OR (put_state='SUCCEEDED' AND "
            "put_command_code IS NOT NULL AND put_result_ref IS NOT NULL AND put_consumed_at_ms "
            "IS NOT NULL)",
            name="put_success",
        ),
        CheckConstraint(
            "business_status <> 'COMPLETED' OR (completed_at_ms IS NOT NULL AND "
            "completion_basis IS NOT NULL AND (execution_state='PUT_SUCCEEDED' OR "
            "empty_observation IS NOT NULL) "
            "AND (NOT report_required OR (report_state IN ('RECORDED','DUPLICATE') AND "
            "report_consumed_at_ms IS NOT NULL)))",
            name="closure",
        ),
        Index(
            "sorting_material_source",
            "task_id",
            "source_kind",
            "source_rack_id",
            "source_bin_code",
            "source_cell_id",
        ),
        Index(
            "sorting_material_report_due",
            "material_id",
            postgresql_where=text(
                "report_message_id IS NOT NULL AND report_consumed_at_ms IS NULL"
            ),
            sqlite_where=text("report_message_id IS NOT NULL AND report_consumed_at_ms IS NULL"),
        ),
        CheckConstraint(
            "pick_state IN ('NOT_REQUESTED','PENDING','SENT','SUCCEEDED','FAILED','UNKNOWN') AND "
            "put_state IN ('NOT_REQUESTED','PENDING','SENT','SUCCEEDED','FAILED','UNKNOWN')",
            name="command_states",
        ),
        CheckConstraint(
            "business_status<>'CANCELLED' OR parent_cancelled_at_ms IS NOT NULL",
            name="cancel_evidence",
        ),
        CheckConstraint(
            "next_source_action IS NULL OR flow_kind='PUTAWAY'", name="inbound_successor"
        ),
        CheckConstraint(
            "scan_revision >= 1 AND scan_attempt_count >= 0 AND decision_attempt_count >= 0",
            name="attempts",
        ),
        Index(
            "sorting_material_due",
            "business_type",
            "material_id",
            postgresql_where=text("pending"),
            sqlite_where=text("pending = 1"),
        ),
        Index("sorting_material_bin", "sorting_bin_id", "material_id"),
        Index("sorting_material_rack", "sorting_rack_id", "material_id"),
        UniqueConstraint("grant_round_id", name="sorting_materials_grant_round"),
        Index(
            "sorting_materials_task_status",
            "task_id",
            "plan_revision",
            "flow_kind",
            "business_status",
        ),
        Index("sorting_materials_pending", "task_id", "pending", "next_check_at_ms", "material_id"),
        Index(
            "sorting_materials_decision_pending",
            "task_id",
            "decision_state",
            "decision_next_eligible_at_ms",
        ),
        Index(
            "sorting_materials_report_pending",
            "task_id",
            "report_state",
            "pending",
            "next_check_at_ms",
        ),
    )

    id: Mapped[int] = mapped_column("material_id", primary_key=True)
    material_id = synonym("id")
    task_id: Mapped[str] = mapped_column(ForeignKey("sorting_task.task_id"), index=True)
    work_line_id: Mapped[int] = mapped_column(BigInteger)
    workline_code: Mapped[str] = mapped_column(String(100))
    task_type: Mapped[str] = mapped_column(String(32))
    plan_revision: Mapped[int] = mapped_column(BigInteger)
    flow_kind: Mapped[str] = mapped_column(String(32))
    grant_kind: Mapped[str] = mapped_column(String(32))
    grant_round_id: Mapped[int] = mapped_column(Integer)
    grant_operation_id: Mapped[str] = mapped_column(String(200))
    grant_snapshot: Mapped[dict] = mapped_column(_snapshot())
    authorized_by_material_id: Mapped[int | None] = mapped_column(Integer)
    source_member_id = synonym("sorting_rack_id")
    source_locator = synonym("source_locator_snapshot")
    bin_work_id = synonym("sorting_bin_id")
    business_type: Mapped[str] = mapped_column(String(20))
    __mapper_args__ = {"polymorphic_on": business_type}
    pick_result_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    empty_observation: Mapped[dict | None] = mapped_column(_snapshot())
    target_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    put_result_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    report_data: Mapped[dict | None] = mapped_column(_snapshot())
    report_response: Mapped[dict | None] = mapped_column(_snapshot())
    source_kind: Mapped[str] = mapped_column(String(32))
    sorting_rack_id: Mapped[int | None] = mapped_column(Integer)
    sorting_bin_id: Mapped[int | None] = mapped_column(Integer)
    source_rack_id: Mapped[str | None] = mapped_column(String(100))
    source_rack_face: Mapped[str | None] = mapped_column(String(10))
    source_slot_id: Mapped[str | None] = mapped_column(String(100))
    source_bin_code: Mapped[str | None] = mapped_column(String(100))
    source_cell_id: Mapped[str | None] = mapped_column(String(100))
    source_locator_snapshot: Mapped[dict] = mapped_column(_snapshot())
    source_params: Mapped[dict] = mapped_column(_snapshot())
    source_rack_job_id: Mapped[str | None] = mapped_column(String(200))
    source_preparation_action_id: Mapped[str | None] = mapped_column(String(200))
    barcode: Mapped[str | None] = mapped_column(Text)
    scanned_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    thickness_mm: Mapped[float | None] = mapped_column(Numeric(asdecimal=False))
    scan_revision: Mapped[int] = mapped_column(Integer, default=1)
    scan_event_ref: Mapped[str | None] = mapped_column(String(200))
    scan_attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    platform_scan_revision: Mapped[int | None] = mapped_column(Integer)
    platform_scan_event_ref: Mapped[str | None] = mapped_column(String(200))
    scan_basis: Mapped[dict | None] = mapped_column(_snapshot())
    source_arrival_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    decision_state: Mapped[str] = mapped_column(String(32), default="NOT_REQUESTED")
    current_decision_round_id: Mapped[int | None] = mapped_column(Integer)
    final_decision_round_id: Mapped[int | None] = mapped_column(Integer)
    decision_operation_id: Mapped[str | None] = mapped_column(String(200))
    decision_message_id: Mapped[int | None] = mapped_column(BigInteger)
    decision_attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    decision_next_eligible_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    business_exception_code: Mapped[str | None] = mapped_column(Text)
    source_disposition: Mapped[str | None] = mapped_column(String(20))
    next_source_action: Mapped[dict | None] = mapped_column(_snapshot())
    next_source_action_digest: Mapped[str | None] = mapped_column(String(128))
    next_source_action_consumed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    next_source_material_id: Mapped[int | None] = mapped_column(Integer)
    target_kind: Mapped[str | None] = mapped_column(String(20))
    target_bin_code: Mapped[str | None] = mapped_column(String(100))
    target_cell_id: Mapped[str | None] = mapped_column(String(100))
    target_rack_id: Mapped[str | None] = mapped_column(String(100))
    target_rack_face: Mapped[str | None] = mapped_column(String(10))
    target_slot_id: Mapped[str | None] = mapped_column(String(100))
    target_zone_code: Mapped[str | None] = mapped_column(String(100))
    target_locator_snapshot: Mapped[dict | None] = mapped_column(_snapshot())
    target_params: Mapped[dict | None] = mapped_column(_snapshot())
    target_preparation: Mapped[str | None] = mapped_column(String(20))
    target_rack_job_id: Mapped[str | None] = mapped_column(String(200))
    target_preparation_action_id: Mapped[str | None] = mapped_column(String(200))
    target_preparation_state: Mapped[str | None] = mapped_column(String(20))
    execution_state: Mapped[str] = mapped_column(String(32), default="NOT_STARTED")
    pick_state: Mapped[str] = mapped_column(String(20), default="NOT_REQUESTED")
    pick_call_key: Mapped[str | None] = mapped_column(String(200), unique=True)
    pick_command_code: Mapped[str | None] = mapped_column(String(200), unique=True)
    pick_result_ref: Mapped[str | None] = mapped_column(String(200))
    pick_consumed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    put_state: Mapped[str] = mapped_column(String(20), default="NOT_REQUESTED")
    put_call_key: Mapped[str | None] = mapped_column(String(200), unique=True)
    put_command_code: Mapped[str | None] = mapped_column(String(200), unique=True)
    put_result_ref: Mapped[str | None] = mapped_column(String(200))
    put_consumed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    physical_failure_code: Mapped[str | None] = mapped_column(Text)
    physical_failure_basis: Mapped[dict | None] = mapped_column(_snapshot())
    source_closed_basis: Mapped[dict | None] = mapped_column(_snapshot())
    physical_closure_basis: Mapped[dict | None] = mapped_column(_snapshot())
    direct_obligations_closed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    report_required: Mapped[bool] = mapped_column(default=False)
    report_state: Mapped[str] = mapped_column(String(20), default="NOT_REQUIRED")
    report_operation_id: Mapped[str | None] = mapped_column(String(200), unique=True)
    report_message_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    report_response_ref: Mapped[str | None] = mapped_column(String(200))
    report_sent_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    report_consumed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    report_basis: Mapped[dict | None] = mapped_column(_snapshot())
    business_status: Mapped[str] = mapped_column(String(20), default="OPEN")
    parent_cancelled_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    parent_cancel_operation_id: Mapped[str | None] = mapped_column(String(200))
    parent_cancel_basis: Mapped[dict | None] = mapped_column(_snapshot())
    completion_basis: Mapped[dict | None] = mapped_column(_snapshot())
    completed_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    review_reason: Mapped[str | None] = mapped_column(String(128))
    pending: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    next_check_at_ms: Mapped[int | None] = mapped_column(BigInteger)

    @validates("source_locator_snapshot")
    def record_source(self, key, source):
        if self.business_type == "inbound":
            self.flow_kind, self.source_kind = "PUTAWAY", "RACK_BIN_CELL"
        elif source.get("type") == "RACK_SLOT":
            self.flow_kind, self.source_kind = "OUTBOUND_RACKSLOT", "RACK_SLOT"
        else:
            self.flow_kind, self.source_kind = "OUTBOUND_BIN", "BIN_CELL"
        for field in ("rack_id", "rack_face", "slot_id", "bin_code", "cell_id"):
            setattr(self, "source_" + field, source.get(field))
        return source


class AutoInboundPlate(SortingMaterial):
    __mapper_args__ = {"polymorphic_identity": "inbound"}


class AutoOutboundPlate(SortingMaterial):
    __mapper_args__ = {"polymorphic_identity": "outbound"}


__all__ = [
    "AutoInboundDecisionRound",
    "AutoInboundPlate",
    "AutoInboundSourceMember",
    "AutoOutboundDecisionRound",
    "AutoOutboundPlate",
    "AutoOutboundSourceMember",
    "AutoSupplyMember",
    "SortingBin",
    "SortingDecisionRound",
    "SortingMaterial",
    "SortingRack",
    "TargetRack",
]
