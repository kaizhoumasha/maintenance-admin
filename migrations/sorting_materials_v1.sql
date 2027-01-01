-- Shared sorting business ledgers. These tables are not HTTP exchange logs.
-- callback_receipt, wms_http_exchange, ecs_command/ecs_http_exchange, and
-- transport_task/transport_http_exchange retain transport history. The input
-- ledger records accepted WMS facts and plan application, while the request
-- ledger records the unresolved business intent and its consumed outcome.
-- operation_id/message_id are correlation keys into that history, and the
-- snapshots preserve the exact business basis needed for idempotent replay.

CREATE TABLE enterprise_backend.sorting_task_inputs (
    id SERIAL NOT NULL,
    task_id VARCHAR(100) NOT NULL,
    operation VARCHAR(200) NOT NULL,
    operation_id VARCHAR(200) NOT NULL,
    request_timestamp BIGINT,
    first_received_at_ms BIGINT,
    effective_digest VARCHAR(128),
    contract_version VARCHAR(50),
    effective_request JSON,
    disposition VARCHAR(20),
    block_reason VARCHAR(100),
    business_outcome JSON,
    outcome_recorded_at_ms BIGINT,
    requested_revision BIGINT,
    plan_revision BIGINT,
    applied_plan_revision BIGINT,
    applied_queue_revision BIGINT,
    canonical_input_id INTEGER,
    supply_change_id VARCHAR(200),
    target_job_id VARCHAR(100),
    target_preparation_action_id VARCHAR(100),
    source_rack_job_id VARCHAR(100),
    source_preparation_action_id VARCHAR(100),
    supply_change JSON,
    receipt_id BIGINT,
    work_line_id BIGINT,
    timestamp BIGINT,
    payload JSON,
    state VARCHAR(32),
    reason VARCHAR(200),
    is_plan_record BOOLEAN DEFAULT false NOT NULL,
    rack_id VARCHAR(100),
    rack_face VARCHAR(20),
    bin_code VARCHAR(100),
    arrival_id VARCHAR(200),
    completed_at BIGINT,
    completion_result VARCHAR(64),
    original_operation_id VARCHAR(200),
    target_action_id VARCHAR(200),
    CONSTRAINT sorting_task_inputs_pkey PRIMARY KEY (id),
    CONSTRAINT sorting_input_identity UNIQUE (operation, operation_id),
    CONSTRAINT sorting_task_inputs_id_key UNIQUE (id, task_id),
    CONSTRAINT sorting_task_inputs_sorting_input_disposition_check CHECK (disposition IS NULL OR disposition IN ('BLOCKED','REJECTED','APPLIED','DUPLICATE')),
    CONSTRAINT sorting_task_inputs_task_id_fkey FOREIGN KEY(task_id) REFERENCES enterprise_backend.sorting_task (task_id),
    CONSTRAINT sorting_task_inputs_canonical_input_id_fkey FOREIGN KEY(canonical_input_id) REFERENCES enterprise_backend.sorting_task_inputs (id)
);

CREATE UNIQUE INDEX sorting_input_plan ON enterprise_backend.sorting_task_inputs (task_id, applied_plan_revision) WHERE applied_plan_revision IS NOT NULL;

CREATE INDEX sorting_task_inputs_task_id_idx ON enterprise_backend.sorting_task_inputs (task_id);

CREATE TABLE enterprise_backend.sorting_task_requests (
    id SERIAL NOT NULL,
    task_id VARCHAR(100) NOT NULL,
    purpose VARCHAR(32),
    operation VARCHAR(200) NOT NULL,
    operation_id VARCHAR(200) NOT NULL,
    message_id BIGINT NOT NULL,
    requested_plan_revision BIGINT,
    request_data JSON,
    response_snapshot JSON,
    response_recorded_at_ms BIGINT,
    consumed_at_ms BIGINT,
    unresolved BOOLEAN DEFAULT true NOT NULL,
    completion_result JSON,
    retry_after_ms BIGINT,
    next_eligible_at_ms BIGINT,
    kind VARCHAR(32),
    work_line_id BIGINT,
    arrival_id VARCHAR(200),
    rack_work_id VARCHAR(200),
    action_id VARCHAR(200),
    plan_revision BIGINT,
    request_snapshot JSONB,
    basis JSONB,
    response JSONB,
    state VARCHAR(32) DEFAULT 'REQUESTED',
    decision_code VARCHAR(64),
    saved_at_ms BIGINT,
    due_at_ms BIGINT,
    previous_operation_id VARCHAR(200),
    CONSTRAINT sorting_task_requests_pkey PRIMARY KEY (id),
    CONSTRAINT sorting_request_identity UNIQUE (operation, operation_id),
    CONSTRAINT sorting_task_requests_sorting_request_purpose_check CHECK (purpose IS NULL OR purpose IN ('PREPARE','COMPLETION')),
    CONSTRAINT sorting_task_requests_task_id_fkey FOREIGN KEY(task_id) REFERENCES enterprise_backend.sorting_task (task_id)
);

CREATE INDEX sorting_request_due ON enterprise_backend.sorting_task_requests (task_id, purpose, unresolved, next_eligible_at_ms);

CREATE UNIQUE INDEX sorting_request_message ON enterprise_backend.sorting_task_requests (message_id) WHERE purpose IS NOT NULL;

CREATE UNIQUE INDEX sorting_request_open ON enterprise_backend.sorting_task_requests (task_id, purpose) WHERE unresolved;

CREATE INDEX sorting_task_requests_task_id_idx ON enterprise_backend.sorting_task_requests (task_id);

CREATE TABLE enterprise_backend.sorting_racks (
    rack_assignment_id SERIAL NOT NULL,
    task_id VARCHAR(100) NOT NULL,
    plan_revision BIGINT NOT NULL,
    plan_input_id INTEGER,
    work_line_id BIGINT,
    workline_code VARCHAR(100),
    task_type VARCHAR(32),
    assignment_kind VARCHAR(32) DEFAULT 'MANUAL_DIRECT_PICK' NOT NULL,
    rack_id VARCHAR(100) NOT NULL,
    rack_face VARCHAR(10),
    slot_id VARCHAR(100),
    rack_role VARCHAR(32) DEFAULT 'SUPPLY' NOT NULL,
    plan_operation_id VARCHAR(200),
    plan_snapshot JSONB,
    rack_job_id VARCHAR(200),
    preparation_action_id VARCHAR(200),
    departure_job_id VARCHAR(200),
    departure_action_id VARCHAR(200),
    departure_state VARCHAR(32) DEFAULT 'NOT_REQUESTED' NOT NULL,
    departure_submit_operation_id VARCHAR(200),
    departure_submit_message_id BIGINT,
    departure_result_ref VARCHAR(200),
    departure_basis JSONB,
    departure_observed_at_ms BIGINT,
    arrival_state VARCHAR(32) DEFAULT 'NOT_REQUESTED' NOT NULL,
    status VARCHAR(20) DEFAULT 'PLANNED' NOT NULL,
    arrived_at_ms BIGINT,
    cancelled_at_ms BIGINT,
    cancelled_by_input_id INTEGER,
    cancel_basis JSONB,
    closed_at_ms BIGINT,
    completion_basis JSONB,
    pending BOOLEAN DEFAULT true NOT NULL,
    next_check_at_ms BIGINT,
    rack_array_index INTEGER,
    face_array_index INTEGER,
    supply_change_id VARCHAR(200),
    manual_bypass_evidence JSONB,
    first_work_plan_round_id INTEGER,
    terminal_basis JSONB,
    terminal_at_ms BIGINT,
    normal_plan_due BOOLEAN DEFAULT false NOT NULL,
    id VARCHAR(200),
    kind VARCHAR(32),
    member_order INTEGER,
    cancelled_operation_id VARCHAR(200),
    rack_work_id VARCHAR(200),
    arrival_report_operation_id VARCHAR(200),
    CONSTRAINT sorting_racks_pkey PRIMARY KEY (rack_assignment_id),
    CONSTRAINT sorting_racks_rack_assignment_id_key UNIQUE (rack_assignment_id, task_id),
    CONSTRAINT sorting_racks_plan_input_id_fkey FOREIGN KEY(plan_input_id, task_id) REFERENCES enterprise_backend.sorting_task_inputs (id, task_id),
    CONSTRAINT sorting_racks_cancelled_by_input_id_fkey FOREIGN KEY(cancelled_by_input_id, task_id) REFERENCES enterprise_backend.sorting_task_inputs (id, task_id),
    CONSTRAINT sorting_racks_sorting_racks_assignment_kind_check CHECK (assignment_kind IN ('BIN_SOURCE_FACE','INBOUND_SOURCE_RACK','OUTBOUND_TARGET_FACE','OUTBOUND_RETURN_FACE','MANUAL_DIRECT_PICK')),
    CONSTRAINT sorting_racks_sorting_racks_role_check CHECK (rack_role IN ('SUPPLY','TARGET','RETURN')),
    CONSTRAINT sorting_racks_sorting_racks_status_check CHECK (status IN ('PLANNED','PENDING','STARTED','ACTIVE','COMPLETED','CANCELLED','SUPERSEDED','REVIEW')),
    CONSTRAINT sorting_racks_sorting_racks_departure_state_check CHECK (departure_state IN ('NOT_REQUESTED','WAITING','READY','ACCEPTED','UNKNOWN','CLOSED','CLOSED_BY_SCOPE')),
    CONSTRAINT sorting_racks_sorting_racks_arrival_state_check CHECK (arrival_state IN ('NOT_REQUESTED','REQUESTED','ARRIVED','FAILED','UNKNOWN')),
    CONSTRAINT sorting_racks_task_id_fkey FOREIGN KEY(task_id) REFERENCES enterprise_backend.sorting_task (task_id),
    CONSTRAINT sorting_racks_first_work_plan_round_id_key UNIQUE (first_work_plan_round_id)
);

CREATE INDEX sorting_racks_pending ON enterprise_backend.sorting_racks (task_id, pending, next_check_at_ms, rack_assignment_id);

CREATE INDEX sorting_racks_physical_status ON enterprise_backend.sorting_racks (work_line_id, status, pending);

CREATE INDEX sorting_racks_task_id_idx ON enterprise_backend.sorting_racks (task_id);

CREATE INDEX sorting_racks_task_revision_status ON enterprise_backend.sorting_racks (task_id, plan_revision, status);

CREATE UNIQUE INDEX sorting_whole_rack ON enterprise_backend.sorting_racks (task_id, plan_revision, assignment_kind, rack_id) WHERE rack_face IS NULL;

CREATE UNIQUE INDEX sorting_face_identity ON enterprise_backend.sorting_racks (task_id, plan_revision, assignment_kind, rack_id, rack_face) WHERE assignment_kind <> 'MANUAL_DIRECT_PICK';

CREATE UNIQUE INDEX sorting_manual_member_identity ON enterprise_backend.sorting_racks (task_id, plan_revision, assignment_kind, rack_id, rack_face, slot_id) WHERE assignment_kind = 'MANUAL_DIRECT_PICK';

CREATE TABLE enterprise_backend.sorting_bins (
    sorting_bin_id SERIAL NOT NULL,
    task_id VARCHAR(100),
    plan_revision BIGINT,
    work_line_id BIGINT NOT NULL,
    workline_code VARCHAR(100),
    task_type VARCHAR(32),
    sorting_rack_id INTEGER,
    arrival_id VARCHAR(200),
    device_code VARCHAR(100),
    raw_bin_code VARCHAR(100),
    scanned_at_ms BIGINT,
    scanned_at BIGINT,
    association VARCHAR(20) DEFAULT 'NO_TASK' NOT NULL,
    origin_kind VARCHAR(20) DEFAULT 'DIRECT_BIN' NOT NULL,
    bin_member_ref VARCHAR(200),
    bin_code VARCHAR(100),
    bin_location VARCHAR(100),
    cell_id VARCHAR(100),
    inbound_batch_operation_id VARCHAR(200),
    inbound_snapshot JSONB,
    arrival_snapshot JSONB,
    status VARCHAR(20) DEFAULT 'PENDING' NOT NULL,
    scan2_release_ref VARCHAR(200),
    scan2_release_command_code VARCHAR(200),
    scan2_release_result_snapshot JSONB,
    scan2_release_consumed_at_ms BIGINT,
    scan2_released_at_ms BIGINT,
    cancelled_at_ms BIGINT,
    cancel_basis JSONB,
    completion_basis JSONB,
    pending BOOLEAN DEFAULT true NOT NULL,
    next_check_at_ms BIGINT,
    business_type VARCHAR(20),
    production_hold_reason VARCHAR(100),
    confirmation_operation_id VARCHAR(200),
    exception_basis JSONB,
    terminal_basis JSONB,
    terminal_at_ms BIGINT,
    normal_plan_due BOOLEAN DEFAULT false NOT NULL,
    release_decided_at_ms BIGINT,
    state VARCHAR(32),
    reason VARCHAR(200),
    admission_operation_id VARCHAR(200),
    completed_operation_id VARCHAR(200),
    completed_result VARCHAR(64),
    command_code VARCHAR(200),
    target_job_id VARCHAR(200),
    target_action_id VARCHAR(200),
    CONSTRAINT sorting_bins_pkey PRIMARY KEY (sorting_bin_id),
    CONSTRAINT sorting_bins_arrival_identity UNIQUE (work_line_id, arrival_id),
    CONSTRAINT sorting_bins_sorting_bins_association_check CHECK (association IN ('TASK','NO_TASK','EXCEPTION')),
    CONSTRAINT sorting_bins_sorting_bins_origin_kind_check CHECK (origin_kind IN ('RACK_BATCH','DIRECT_BIN')),
    CONSTRAINT sorting_bins_sorting_bins_status_check CHECK (status IN ('PENDING','AT_SCAN2','COMPLETED','CANCELLED','REVIEW','SUPERSEDED')),
    CONSTRAINT sorting_bins_sorting_bin_id_key UNIQUE (sorting_bin_id, task_id),
    CONSTRAINT sorting_bins_sorting_rack_id_fkey FOREIGN KEY(sorting_rack_id, task_id) REFERENCES enterprise_backend.sorting_racks (rack_assignment_id, task_id),
    CONSTRAINT sorting_bin_ref UNIQUE (task_id, plan_revision, bin_member_ref),
    CONSTRAINT sorting_bins_batch_identity_check CHECK (origin_kind <> 'RACK_BATCH' OR (sorting_rack_id IS NOT NULL AND bin_member_ref IS NOT NULL AND inbound_batch_operation_id IS NOT NULL AND task_id IS NOT NULL AND plan_revision IS NOT NULL AND bin_code IS NOT NULL)),
    CONSTRAINT sorting_bins_released_check CHECK (status <> 'COMPLETED' OR (scan2_release_command_code IS NOT NULL AND scan2_release_consumed_at_ms IS NOT NULL AND scan2_release_ref IS NOT NULL)),
    CONSTRAINT sorting_bins_task_id_fkey FOREIGN KEY(task_id) REFERENCES enterprise_backend.sorting_task (task_id)
);


CREATE INDEX sorting_bin_due ON enterprise_backend.sorting_bins (sorting_bin_id) WHERE pending;

CREATE UNIQUE INDEX sorting_bin_member ON enterprise_backend.sorting_bins (task_id, plan_revision, bin_code) WHERE association='TASK' AND production_hold_reason IS NULL;

CREATE INDEX sorting_bin_release_due ON enterprise_backend.sorting_bins (sorting_bin_id) WHERE scan2_release_command_code IS NOT NULL AND scan2_release_consumed_at_ms IS NULL;

CREATE INDEX sorting_bins_batch ON enterprise_backend.sorting_bins (task_id, inbound_batch_operation_id);

CREATE INDEX sorting_bins_pending ON enterprise_backend.sorting_bins (task_id, pending, next_check_at_ms, sorting_bin_id);

CREATE INDEX sorting_bins_task_id_idx ON enterprise_backend.sorting_bins (task_id);

CREATE INDEX sorting_bins_task_revision_status ON enterprise_backend.sorting_bins (task_id, plan_revision, status);

CREATE INDEX sorting_bins_workline_pending ON enterprise_backend.sorting_bins (work_line_id, status, pending);

CREATE TABLE enterprise_backend.sorting_decision_rounds (
    decision_round_id SERIAL NOT NULL,
    task_id VARCHAR(100) NOT NULL,
    purpose VARCHAR(30) NOT NULL,
    subject_kind VARCHAR(20) NOT NULL,
    source_preparation_action_id VARCHAR(200),
    trigger_plate_id INTEGER,
    wait_recorded_at_ms BIGINT,
    business_type VARCHAR(20) NOT NULL,
    sorting_rack_id INTEGER,
    sorting_bin_id INTEGER,
    material_id INTEGER,
    flow_kind VARCHAR(32),
    stage_key VARCHAR(200) NOT NULL,
    round_no INTEGER NOT NULL,
    normal_continuation BOOLEAN DEFAULT false NOT NULL,
    operation VARCHAR(128) NOT NULL,
    operation_id VARCHAR(200) NOT NULL,
    message_id BIGINT NOT NULL,
    previous_round_id INTEGER,
    request_snapshot JSONB NOT NULL,
    source_rack_bindings JSONB,
    response_snapshot JSONB,
    round_state VARCHAR(20) NOT NULL,
    result VARCHAR(20),
    unresolved BOOLEAN DEFAULT true NOT NULL,
    retry_after_ms BIGINT,
    next_eligible_at_ms BIGINT,
    requested_at_ms BIGINT NOT NULL,
    response_received_at_ms BIGINT,
    consumed_at_ms BIGINT,
    error_code VARCHAR(128),
    CONSTRAINT sorting_decision_rounds_pkey PRIMARY KEY (decision_round_id),
    CONSTRAINT sorting_decision_rounds_decision_round_id_key UNIQUE (decision_round_id, task_id),
    CONSTRAINT sorting_decision_rounds_previous_round_id_fkey FOREIGN KEY(previous_round_id, task_id) REFERENCES enterprise_backend.sorting_decision_rounds (decision_round_id, task_id),
    CONSTRAINT sorting_decision_rounds_sorting_bin_id_fkey FOREIGN KEY(sorting_bin_id, task_id) REFERENCES enterprise_backend.sorting_bins (sorting_bin_id, task_id),
    CONSTRAINT sorting_decision_rounds_sorting_rack_id_fkey FOREIGN KEY(sorting_rack_id, task_id) REFERENCES enterprise_backend.sorting_racks (rack_assignment_id, task_id),
    CONSTRAINT sorting_decision_rounds_subject_check CHECK (round_no >= 1 AND ((purpose = 'WORK_PLAN' AND material_id IS NULL AND ((sorting_bin_id IS NOT NULL AND source_preparation_action_id IS NULL) OR (sorting_bin_id IS NULL AND source_preparation_action_id IS NOT NULL))) OR (purpose <> 'WORK_PLAN' AND material_id IS NOT NULL AND sorting_bin_id IS NULL))),
    CONSTRAINT sorting_decision_round_identity UNIQUE (operation, operation_id),
    CONSTRAINT sorting_decision_round_stage UNIQUE (task_id, purpose, stage_key, round_no),
    CONSTRAINT sorting_decision_rounds_sorting_decision_round_purpose_check CHECK (purpose IN ('WORK_PLAN','EMPTY_DECIDE','MATERIAL_DECIDE')),
    CONSTRAINT sorting_decision_rounds_sorting_decision_round_subject__0f63 CHECK (subject_kind IN ('RACK_MEMBER','BIN','MATERIAL')),
    CONSTRAINT sorting_decision_rounds_sorting_decision_round_state_check CHECK (round_state IN ('REQUESTED','WAITING','ACCEPTED','REJECTED','RETRY','SOURCE_DONE','UNKNOWN','CONFLICT')),
    CONSTRAINT sorting_decision_rounds_task_id_fkey FOREIGN KEY(task_id) REFERENCES enterprise_backend.sorting_task (task_id),
    CONSTRAINT sorting_decision_rounds_message_id_key UNIQUE (message_id),
    CONSTRAINT sorting_decision_rounds_previous_round_id_key UNIQUE (previous_round_id)
);

CREATE INDEX sorting_decision_round_pending ON enterprise_backend.sorting_decision_rounds (task_id, unresolved, next_eligible_at_ms, decision_round_id);

CREATE INDEX sorting_decision_rounds_task_id_idx ON enterprise_backend.sorting_decision_rounds (task_id);

CREATE INDEX sorting_round_bin ON enterprise_backend.sorting_decision_rounds (sorting_bin_id, purpose, round_no);

CREATE INDEX sorting_round_material ON enterprise_backend.sorting_decision_rounds (material_id, purpose, round_no);

CREATE INDEX sorting_round_rack ON enterprise_backend.sorting_decision_rounds (task_id, sorting_rack_id, purpose, unresolved);

CREATE UNIQUE INDEX sorting_round_unresolved ON enterprise_backend.sorting_decision_rounds (task_id, purpose, stage_key) WHERE unresolved;

CREATE TABLE enterprise_backend.sorting_materials (
    material_id SERIAL NOT NULL,
    task_id VARCHAR(100) NOT NULL,
    work_line_id BIGINT NOT NULL,
    workline_code VARCHAR(100) NOT NULL,
    task_type VARCHAR(32) NOT NULL,
    plan_revision BIGINT NOT NULL,
    flow_kind VARCHAR(32) NOT NULL,
    grant_kind VARCHAR(32) NOT NULL,
    grant_round_id INTEGER NOT NULL,
    grant_operation_id VARCHAR(200) NOT NULL,
    grant_snapshot JSONB NOT NULL,
    authorized_by_material_id INTEGER,
    business_type VARCHAR(20) NOT NULL,
    pick_result_snapshot JSONB,
    empty_observation JSONB,
    target_snapshot JSONB,
    put_result_snapshot JSONB,
    report_data JSONB,
    report_response JSONB,
    source_kind VARCHAR(32) NOT NULL,
    sorting_rack_id INTEGER,
    sorting_bin_id INTEGER,
    source_rack_id VARCHAR(100),
    source_rack_face VARCHAR(10),
    source_slot_id VARCHAR(100),
    source_bin_code VARCHAR(100),
    source_cell_id VARCHAR(100),
    source_locator_snapshot JSONB NOT NULL,
    source_params JSONB NOT NULL,
    source_rack_job_id VARCHAR(200),
    source_preparation_action_id VARCHAR(200),
    barcode TEXT,
    scanned_at_ms BIGINT,
    thickness_mm NUMERIC,
    scan_revision INTEGER NOT NULL,
    scan_event_ref VARCHAR(200),
    scan_attempt_count INTEGER NOT NULL,
    platform_scan_revision INTEGER,
    platform_scan_event_ref VARCHAR(200),
    scan_basis JSONB,
    source_arrival_snapshot JSONB,
    decision_state VARCHAR(32) NOT NULL,
    current_decision_round_id INTEGER,
    final_decision_round_id INTEGER,
    decision_operation_id VARCHAR(200),
    decision_message_id BIGINT,
    decision_attempt_count INTEGER NOT NULL,
    decision_next_eligible_at_ms BIGINT,
    business_exception_code TEXT,
    source_disposition VARCHAR(20),
    next_source_action JSONB,
    next_source_action_digest VARCHAR(128),
    next_source_action_consumed_at_ms BIGINT,
    next_source_material_id INTEGER,
    target_kind VARCHAR(20),
    target_bin_code VARCHAR(100),
    target_cell_id VARCHAR(100),
    target_rack_id VARCHAR(100),
    target_rack_face VARCHAR(10),
    target_slot_id VARCHAR(100),
    target_zone_code VARCHAR(100),
    target_locator_snapshot JSONB,
    target_params JSONB,
    target_preparation VARCHAR(20),
    target_rack_job_id VARCHAR(200),
    target_preparation_action_id VARCHAR(200),
    target_preparation_state VARCHAR(20),
    execution_state VARCHAR(32) NOT NULL,
    pick_state VARCHAR(20) NOT NULL,
    pick_call_key VARCHAR(200),
    pick_command_code VARCHAR(200),
    pick_result_ref VARCHAR(200),
    pick_consumed_at_ms BIGINT,
    put_state VARCHAR(20) NOT NULL,
    put_call_key VARCHAR(200),
    put_command_code VARCHAR(200),
    put_result_ref VARCHAR(200),
    put_consumed_at_ms BIGINT,
    physical_failure_code TEXT,
    physical_failure_basis JSONB,
    source_closed_basis JSONB,
    physical_closure_basis JSONB,
    direct_obligations_closed_at_ms BIGINT,
    report_required BOOLEAN NOT NULL,
    report_state VARCHAR(20) NOT NULL,
    report_operation_id VARCHAR(200),
    report_message_id BIGINT,
    report_response_ref VARCHAR(200),
    report_sent_at_ms BIGINT,
    report_consumed_at_ms BIGINT,
    report_basis JSONB,
    business_status VARCHAR(20) NOT NULL,
    parent_cancelled_at_ms BIGINT,
    parent_cancel_operation_id VARCHAR(200),
    parent_cancel_basis JSONB,
    completion_basis JSONB,
    completed_at_ms BIGINT,
    review_reason VARCHAR(128),
    pending BOOLEAN DEFAULT true NOT NULL,
    next_check_at_ms BIGINT,
    CONSTRAINT sorting_materials_pkey PRIMARY KEY (material_id),
    CONSTRAINT sorting_materials_sorting_materials_flow_kind_check CHECK (flow_kind IN ('PUTAWAY','OUTBOUND_BIN','OUTBOUND_RACKSLOT')),
    CONSTRAINT sorting_materials_sorting_materials_grant_kind_check CHECK (grant_kind IN ('WORK_PLAN','NEXT_SOURCE_ACTION','EMPTY_RETRY')),
    CONSTRAINT sorting_materials_sorting_materials_source_kind_check CHECK (source_kind IN ('RACK_BIN_CELL','BIN_CELL','RACK_SLOT')),
    CONSTRAINT sorting_materials_sorting_materials_target_kind_check CHECK (target_kind IN ('BIN_CELL','RACK_SLOT','NG_ZONE')),
    CONSTRAINT sorting_materials_sorting_materials_business_status_check CHECK (business_status IN ('OPEN','COMPLETED','CANCELLED','REVIEW')),
    CONSTRAINT sorting_materials_sorting_materials_decision_state_check CHECK (decision_state IN ('NOT_REQUESTED','PENDING','WAITING','ACCEPTED','REJECTED','BARCODE_RESCAN')),
    CONSTRAINT sorting_materials_sorting_materials_execution_state_check CHECK (execution_state IN ('NOT_STARTED','PICKING','AT_SCAN','TARGET_PREPARING','PUT_PENDING','PUTTING','PUT_SUCCEEDED','FAILED','UNKNOWN')),
    CONSTRAINT sorting_materials_sorting_materials_report_state_check CHECK (report_state IN ('NOT_REQUIRED','PENDING','RECORDED','DUPLICATE','UNKNOWN','CONFLICT')),
    CONSTRAINT sorting_materials_sorting_materials_source_disposition_check CHECK (source_disposition IS NULL OR source_disposition IN ('CONTINUE','CLOSE')),
    CONSTRAINT sorting_materials_material_id_key UNIQUE (material_id, task_id),
    CONSTRAINT sorting_materials_grant_round_id_fkey FOREIGN KEY(grant_round_id, task_id) REFERENCES enterprise_backend.sorting_decision_rounds (decision_round_id, task_id),
    CONSTRAINT sorting_materials_final_decision_round_id_fkey FOREIGN KEY(final_decision_round_id, task_id) REFERENCES enterprise_backend.sorting_decision_rounds (decision_round_id, task_id),
    CONSTRAINT sorting_materials_current_decision_round_id_fkey FOREIGN KEY(current_decision_round_id, task_id) REFERENCES enterprise_backend.sorting_decision_rounds (decision_round_id, task_id),
    CONSTRAINT sorting_materials_sorting_bin_id_fkey FOREIGN KEY(sorting_bin_id, task_id) REFERENCES enterprise_backend.sorting_bins (sorting_bin_id, task_id),
    CONSTRAINT sorting_materials_sorting_rack_id_fkey FOREIGN KEY(sorting_rack_id, task_id) REFERENCES enterprise_backend.sorting_racks (rack_assignment_id, task_id),
    CONSTRAINT sorting_materials_authorized_by_material_id_fkey FOREIGN KEY(authorized_by_material_id, task_id) REFERENCES enterprise_backend.sorting_materials (material_id, task_id),
    CONSTRAINT sorting_materials_next_source_material_id_fkey FOREIGN KEY(next_source_material_id, task_id) REFERENCES enterprise_backend.sorting_materials (material_id, task_id),
    CONSTRAINT sorting_one_successor UNIQUE (authorized_by_material_id),
    CONSTRAINT sorting_materials_grant_parent_check CHECK ((grant_kind='NEXT_SOURCE_ACTION') = (authorized_by_material_id IS NOT NULL)),
    CONSTRAINT sorting_materials_consumption_check CHECK ((next_source_material_id IS NULL) = (next_source_action_consumed_at_ms IS NULL)),
    CONSTRAINT sorting_materials_source_check CHECK ((flow_kind='PUTAWAY' AND business_type='inbound' AND source_kind='RACK_BIN_CELL' AND sorting_bin_id IS NOT NULL AND source_bin_code IS NOT NULL AND source_cell_id IS NOT NULL AND source_rack_id IS NOT NULL) OR (flow_kind='OUTBOUND_BIN' AND business_type='outbound' AND source_kind='BIN_CELL' AND sorting_bin_id IS NOT NULL AND sorting_rack_id IS NULL AND source_bin_code IS NOT NULL AND source_cell_id IS NOT NULL) OR (flow_kind='OUTBOUND_RACKSLOT' AND business_type='outbound' AND source_kind='RACK_SLOT' AND sorting_bin_id IS NULL AND sorting_rack_id IS NOT NULL AND source_rack_id IS NOT NULL AND source_rack_face IS NOT NULL AND source_slot_id IS NOT NULL)),
    CONSTRAINT sorting_materials_accept_target_check CHECK (decision_state <> 'ACCEPTED' OR (target_kind IS NOT NULL AND ((flow_kind='PUTAWAY' AND target_kind='BIN_CELL') OR (flow_kind<>'PUTAWAY' AND target_kind='RACK_SLOT')))),
    CONSTRAINT sorting_materials_reject_target_check CHECK (decision_state <> 'REJECTED' OR (target_kind IS NOT NULL AND target_kind='NG_ZONE')),
    CONSTRAINT sorting_materials_put_success_check CHECK (execution_state <> 'PUT_SUCCEEDED' OR (put_state='SUCCEEDED' AND put_command_code IS NOT NULL AND put_result_ref IS NOT NULL AND put_consumed_at_ms IS NOT NULL)),
    CONSTRAINT sorting_materials_closure_check CHECK (business_status <> 'COMPLETED' OR (completed_at_ms IS NOT NULL AND completion_basis IS NOT NULL AND (execution_state='PUT_SUCCEEDED' OR empty_observation IS NOT NULL) AND (NOT report_required OR (report_state IN ('RECORDED','DUPLICATE') AND report_consumed_at_ms IS NOT NULL)))),
    CONSTRAINT sorting_materials_command_states_check CHECK (pick_state IN ('NOT_REQUESTED','PENDING','SENT','SUCCEEDED','FAILED','UNKNOWN') AND put_state IN ('NOT_REQUESTED','PENDING','SENT','SUCCEEDED','FAILED','UNKNOWN')),
    CONSTRAINT sorting_materials_cancel_evidence_check CHECK (business_status<>'CANCELLED' OR parent_cancelled_at_ms IS NOT NULL),
    CONSTRAINT sorting_materials_inbound_successor_check CHECK (next_source_action IS NULL OR flow_kind='PUTAWAY'),
    CONSTRAINT sorting_materials_attempts_check CHECK (scan_revision >= 1 AND scan_attempt_count >= 0 AND decision_attempt_count >= 0),
    CONSTRAINT sorting_materials_grant_round UNIQUE (grant_round_id),
    CONSTRAINT sorting_materials_task_id_fkey FOREIGN KEY(task_id) REFERENCES enterprise_backend.sorting_task (task_id),
    CONSTRAINT sorting_materials_pick_call_key_key UNIQUE (pick_call_key),
    CONSTRAINT sorting_materials_pick_command_code_key UNIQUE (pick_command_code),
    CONSTRAINT sorting_materials_put_call_key_key UNIQUE (put_call_key),
    CONSTRAINT sorting_materials_put_command_code_key UNIQUE (put_command_code),
    CONSTRAINT sorting_materials_report_operation_id_key UNIQUE (report_operation_id),
    CONSTRAINT sorting_materials_report_message_id_key UNIQUE (report_message_id)
);

CREATE INDEX sorting_material_bin ON enterprise_backend.sorting_materials (sorting_bin_id, material_id);

CREATE INDEX sorting_material_due ON enterprise_backend.sorting_materials (business_type, material_id) WHERE pending;

CREATE INDEX sorting_material_rack ON enterprise_backend.sorting_materials (sorting_rack_id, material_id);

CREATE INDEX sorting_material_report_due ON enterprise_backend.sorting_materials (material_id) WHERE report_message_id IS NOT NULL AND report_consumed_at_ms IS NULL;

CREATE INDEX sorting_material_source ON enterprise_backend.sorting_materials (task_id, source_kind, source_rack_id, source_bin_code, source_cell_id);

CREATE INDEX sorting_materials_decision_pending ON enterprise_backend.sorting_materials (task_id, decision_state, decision_next_eligible_at_ms);

CREATE INDEX sorting_materials_pending ON enterprise_backend.sorting_materials (task_id, pending, next_check_at_ms, material_id);

CREATE INDEX sorting_materials_report_pending ON enterprise_backend.sorting_materials (task_id, report_state, pending, next_check_at_ms);

CREATE INDEX sorting_materials_task_id_idx ON enterprise_backend.sorting_materials (task_id);

CREATE INDEX sorting_materials_task_status ON enterprise_backend.sorting_materials (task_id, plan_revision, flow_kind, business_status);

ALTER TABLE enterprise_backend.sorting_racks ADD CONSTRAINT sorting_racks_first_work_plan_round_id_fkey FOREIGN KEY(first_work_plan_round_id, task_id) REFERENCES enterprise_backend.sorting_decision_rounds (decision_round_id, task_id) DEFERRABLE;

ALTER TABLE enterprise_backend.sorting_decision_rounds ADD CONSTRAINT sorting_decision_rounds_material_id_fkey FOREIGN KEY(material_id, task_id) REFERENCES enterprise_backend.sorting_materials (material_id, task_id) DEFERRABLE;

ALTER TABLE enterprise_backend.sorting_decision_rounds ADD CONSTRAINT sorting_decision_rounds_trigger_plate_id_fkey FOREIGN KEY(trigger_plate_id, task_id) REFERENCES enterprise_backend.sorting_materials (material_id, task_id) DEFERRABLE;
