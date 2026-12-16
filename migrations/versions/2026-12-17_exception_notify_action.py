"""Allow the shared exception notification to be recorded by both flows."""

from alembic import op

revision = "exception_notify_action_20261217"
down_revision = "ecs_command_trace_20261213"
branch_labels = None
depends_on = None

COARSE_KIND = """
kind IN (
    'VALIDATE_BIND', 'MOVE_FORWARD', 'ALLOCATE_STORAGE', 'PUT_TO_BIN',
    'REPORT_COMPLETION', 'MOVE_TO_NG', 'EXCEPTION_NOTIFY', 'DEPARTURE_DECIDE',
    'MOVE_RACK_OUT', 'MOVE_RACK_IN'
)
"""
COARSE_PROTOCOL = """
(
    kind IN ('VALIDATE_BIND', 'ALLOCATE_STORAGE', 'REPORT_COMPLETION', 'DEPARTURE_DECIDE')
    AND operation IS NOT NULL AND operation_id IS NOT NULL AND message_id IS NOT NULL
    AND command_owner IS NULL AND call_key IS NULL
    AND command_code IS NULL AND device_code IS NULL
) OR (
    kind IN ('MOVE_FORWARD', 'PUT_TO_BIN', 'MOVE_TO_NG', 'EXCEPTION_NOTIFY')
    AND operation IS NULL AND operation_id IS NULL AND message_id IS NULL
    AND command_owner IS NOT NULL AND call_key IS NOT NULL
    AND command_code IS NOT NULL AND device_code IS NOT NULL
    AND (kind = 'EXCEPTION_NOTIFY' OR resource_snapshot IS NOT NULL)
) OR (
    kind IN ('MOVE_RACK_IN', 'MOVE_RACK_OUT')
    AND operation IS NULL AND operation_id IS NULL AND message_id IS NULL
    AND command_owner IS NULL AND call_key IS NULL AND command_code IS NULL
    AND device_code IS NULL AND resource_snapshot IS NOT NULL
    AND transport_task_id IS NOT NULL AND client_request_id IS NOT NULL
    AND cycle_id IS NOT NULL AND transport_caller IS NOT NULL
)
"""
OPENING_KIND = """
kind IN ('PICK_AND_PUT', 'OPEN_CARTON', 'PICK_LAYER_QUOTA', 'EXCEPTION_NOTIFY')
"""


def _check(table, name, expression):
    op.execute(f'ALTER TABLE "{table}" DROP CONSTRAINT IF EXISTS "{name}"')
    op.execute(f'ALTER TABLE "{table}" ADD CONSTRAINT "{name}" CHECK ({expression})')


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    _check("coarse_sorting_action", "coarse_sorting_action_kind_check", COARSE_KIND)
    _check("coarse_sorting_action", "coarse_sorting_action_protocol_check", COARSE_PROTOCOL)
    _check(
        "opening_machine_action",
        "opening_machine_action_opening_machine_action_kind_check_check",
        OPENING_KIND,
    )


def downgrade():
    raise RuntimeError("exception notification actions remain part of the current schema")
