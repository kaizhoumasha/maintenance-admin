"""Persist manual carton load accounting and the load request action."""

import sqlalchemy as sa
from alembic import op

revision = "om_load_request_20261223"
down_revision = "om_carton_loc_20261222"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.add_column("opening_machine_task", sa.Column("upper_qty", sa.BigInteger(), nullable=True))
    op.add_column("opening_machine_task", sa.Column("lower_qty", sa.BigInteger(), nullable=True))
    op.add_column(
        "opening_machine_task",
        sa.Column("upper_processed_qty", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "opening_machine_task",
        sa.Column("lower_processed_qty", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column("opening_machine_carton", sa.Column("source_command_code", sa.String(length=36)))
    op.execute(
        "ALTER TABLE opening_machine_task ADD CONSTRAINT "
        "opening_machine_task_cover_quantities_check "
        "CHECK ((upper_qty IS NULL OR upper_qty > 0) AND "
        "(lower_qty IS NULL OR lower_qty > 0) AND upper_processed_qty >= 0 AND "
        "lower_processed_qty >= 0)"
    )
    op.execute(
        "ALTER TABLE opening_machine_action "
        "DROP CONSTRAINT IF EXISTS opening_machine_action_opening_machine_action_kind_check_check"
    )
    op.execute(
        "ALTER TABLE opening_machine_action ADD CONSTRAINT "
        "opening_machine_action_opening_machine_action_kind_check_check "
        "CHECK (kind IN ('PICK_AND_PUT', 'OPEN_CARTON', 'PICK_LAYER_QUOTA', 'CARTON_LOAD_REQUEST', "
        "'MOVE_BACKWARD', 'EXCEPTION_NOTIFY'))"
    )


def downgrade():
    raise RuntimeError("manual carton load accounting is retained")
