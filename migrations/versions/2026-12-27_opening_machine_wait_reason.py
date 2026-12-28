"""Expose opening task admission and reconciliation holds."""

import sqlalchemy as sa
from alembic import op

revision = "om_wait_reason_20261227"
down_revision = "om_task_completed_20261224"
branch_labels = None
depends_on = None


def upgrade():
    # Fresh SQLite baselines are built from current metadata.
    if op.get_bind().dialect.name == "sqlite" and any(
        column["name"] == "wait_reason"
        for column in sa.inspect(op.get_bind()).get_columns("opening_machine_task")
    ):
        return
    op.add_column("opening_machine_task", sa.Column("wait_reason", sa.String(64), nullable=True))


def downgrade():
    op.drop_column("opening_machine_task", "wait_reason")
