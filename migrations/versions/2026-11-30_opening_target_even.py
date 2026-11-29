"""Require frozen opening-machine execution targets to be even."""

from alembic import op

revision = "open_target_even_v1"
down_revision = "open_action_carton_v1"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint(
        "opening_machine_task_quantities_check", "opening_machine_task", type_="check"
    )
    op.create_check_constraint(
        "opening_machine_task_quantities_check",
        "opening_machine_task",
        "requested_sets > 0 AND (execution_target_sets IS NULL OR "
        "(execution_target_sets > 0 AND execution_target_sets % 2 = 0))",
    )


def downgrade():
    op.drop_constraint(
        "opening_machine_task_quantities_check", "opening_machine_task", type_="check"
    )
    op.create_check_constraint(
        "opening_machine_task_quantities_check",
        "opening_machine_task",
        "requested_sets > 0 AND (execution_target_sets IS NULL OR execution_target_sets > 0)",
    )
