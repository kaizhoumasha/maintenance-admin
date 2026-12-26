"""Persist the active opening-machine supply report identity."""

import sqlalchemy as sa
from alembic import op

revision = "om_supply_report_20261224"
down_revision = "om_load_request_20261223"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.add_column(
        "opening_machine_task",
        sa.Column("supply_report_operation_id", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "opening_machine_task",
        sa.Column("supply_report_message_id", sa.BigInteger(), nullable=True),
    )


def downgrade():
    raise RuntimeError("opening-machine supply report identity is retained")
