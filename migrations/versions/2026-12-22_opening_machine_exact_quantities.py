"""Allow exact opening-machine targets after manual handling replaces ARM03/ARM04."""

from alembic import op

revision = "om_exact_qty_20261222"
down_revision = "om_remove_quota_20261222"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        "ALTER TABLE opening_machine_task "
        "DROP CONSTRAINT IF EXISTS opening_machine_task_opening_machine_task_quantities_ch_09b8"
    )
    op.execute(
        "ALTER TABLE opening_machine_task ADD CONSTRAINT "
        "opening_machine_task_opening_machine_task_quantities_ch_09b8 "
        "CHECK (requested_sets > 0 AND "
        "(execution_target_sets IS NULL OR execution_target_sets > 0))"
    )


def downgrade():
    raise RuntimeError("exact manual quantities are not reverted to even targets")
