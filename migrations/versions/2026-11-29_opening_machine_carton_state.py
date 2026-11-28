"""Constrain opening-machine carton lifecycle states."""

import sqlalchemy as sa
from alembic import op

revision = "opening_machine_carton_state_v1"
down_revision = "opening_machine_starting_v1"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("opening_machine_carton") as batch:
        batch.create_check_constraint(
            "opening_machine_carton_state_check",
            "state IN ('AVAILABLE','RESERVED','CONSUMED')",
        )


def downgrade():
    with op.batch_alter_table("opening_machine_carton") as batch:
        batch.drop_constraint("opening_machine_carton_state_check", type_="check")
