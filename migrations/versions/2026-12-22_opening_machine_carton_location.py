"""Persist opening-machine carton locations and the new cache states."""

import sqlalchemy as sa
from alembic import op

revision = "om_carton_loc_20261222"
down_revision = "om_position_keys_20261222"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.add_column(
        "opening_machine_carton",
        sa.Column("location", sa.String(length=64), nullable=False, server_default="OP-WORK01"),
    )
    op.alter_column("opening_machine_carton", "location", server_default=None)
    op.execute(
        "ALTER TABLE opening_machine_carton "
        "DROP CONSTRAINT IF EXISTS opening_machine_carton_opening_machine_carton_state_check_check"
    )
    op.execute(
        "ALTER TABLE opening_machine_carton "
        "DROP CONSTRAINT IF EXISTS "
        "opening_machine_carton_opening_machine_carton_location_check_check"
    )
    op.execute(
        "ALTER TABLE opening_machine_carton ADD CONSTRAINT "
        "opening_machine_carton_opening_machine_carton_location_check_check "
        "CHECK (location IN ('OP-WORK01', 'OP-BUFFER01'))"
    )
    op.execute(
        "ALTER TABLE opening_machine_carton ADD CONSTRAINT "
        "opening_machine_carton_opening_machine_carton_state_check_check "
        "CHECK (state IN ('AVAILABLE', 'AT_WORK', 'CACHED', 'RESERVED', 'CONSUMED'))"
    )
    op.execute(
        "ALTER TABLE opening_machine_action "
        "DROP CONSTRAINT IF EXISTS opening_machine_action_opening_machine_action_kind_check_check"
    )
    op.execute(
        "ALTER TABLE opening_machine_action ADD CONSTRAINT "
        "opening_machine_action_opening_machine_action_kind_check_check "
        "CHECK (kind IN ('PICK_AND_PUT', 'OPEN_CARTON', 'PICK_LAYER_QUOTA', "
        "'MOVE_BACKWARD', 'EXCEPTION_NOTIFY'))"
    )


def downgrade():
    raise RuntimeError("opening-machine carton locations are retained")
