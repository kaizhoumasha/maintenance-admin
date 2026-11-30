"""Add opening-machine start intent and reserved source fields."""

import sqlalchemy as sa
from alembic import op

revision = "opening_machine_starting_v1"
down_revision = "opening_machine_business_v1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("opening_machine_task", sa.Column("started_message_id", sa.BigInteger()))
    op.add_column("opening_machine_task", sa.Column("upper_carton_id", sa.String(128)))
    op.add_column("opening_machine_task", sa.Column("lower_carton_id", sa.String(128)))
    with op.batch_alter_table("opening_machine_task") as batch:
        batch.drop_constraint("opening_machine_task_state_check", type_="check")
        batch.create_check_constraint(
            "opening_machine_task_state_check",
            "state IN ('QUEUED','STARTING','STARTED','COMPLETED','CANCELLED')",
        )


def downgrade():
    with op.batch_alter_table("opening_machine_task") as batch:
        batch.drop_constraint("opening_machine_task_state_check", type_="check")
        batch.create_check_constraint(
            "opening_machine_task_state_check",
            "state IN ('QUEUED','STARTED','COMPLETED','CANCELLED')",
        )
    op.drop_column("opening_machine_task", "lower_carton_id")
    op.drop_column("opening_machine_task", "upper_carton_id")
    op.drop_column("opening_machine_task", "started_message_id")
