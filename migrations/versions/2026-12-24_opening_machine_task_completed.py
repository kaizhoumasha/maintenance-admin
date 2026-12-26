"""Allow the ECS task-completed closing action."""

from alembic import op

revision = "om_task_completed_20261224"
down_revision = "om_supply_report_20261224"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        "ALTER TABLE opening_machine_action "
        "DROP CONSTRAINT IF EXISTS opening_machine_action_opening_machine_action_kind_check_check"
    )
    op.execute(
        "ALTER TABLE opening_machine_action ADD CONSTRAINT "
        "opening_machine_action_opening_machine_action_kind_check_check "
        "CHECK (kind IN ('PICK_AND_PUT', 'OPEN_CARTON', 'PICK_LAYER_QUOTA', 'CARTON_LOAD_REQUEST', "
        "'MOVE_BACKWARD', 'TASK_COMPLETED', 'EXCEPTION_NOTIFY'))"
    )


def downgrade():
    raise RuntimeError("opening-machine completion action is retained")
