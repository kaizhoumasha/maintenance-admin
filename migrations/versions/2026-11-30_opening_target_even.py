"""Require frozen opening-machine execution targets to be even."""

from alembic import op

revision = "open_target_even_v1"
down_revision = "open_action_carton_v1"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("opening_machine_task") as batch_op:
        batch_op.drop_constraint("opening_machine_task_quantities_check", type_="check")
        batch_op.create_check_constraint(
            "opening_machine_task_quantities_check",
            "requested_sets > 0 AND (execution_target_sets IS NULL OR "
            "(execution_target_sets > 0 AND execution_target_sets % 2 = 0))",
        )


def downgrade():
    with op.batch_alter_table("opening_machine_task") as batch_op:
        batch_op.drop_constraint("opening_machine_task_quantities_check", type_="check")
        batch_op.create_check_constraint(
            "opening_machine_task_quantities_check",
            "requested_sets > 0 AND (execution_target_sets IS NULL OR execution_target_sets > 0)",
        )
