"""Persist opening-machine ECS action intents."""

import sqlalchemy as sa
from alembic import op

revision = "opening_machine_actions_v1"
down_revision = "opening_machine_carton_state_v1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "opening_machine_action",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("task_id", sa.String(128), nullable=False),
        sa.Column("carton_id", sa.String(128), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("sequence_no", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), server_default="PENDING", nullable=False),
        sa.Column("call_key", sa.String(128), nullable=False),
        sa.Column("command_code", sa.String(36), unique=True),
        sa.Column("device_code", sa.String(128), nullable=False),
        sa.Column("request_data", sa.JSON(), nullable=False),
        sa.Column("pending", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.UniqueConstraint("task_id", "kind", "sequence_no", name="task_kind_sequence"),
        sa.UniqueConstraint("call_key", name="opening_machine_action_call_key_key"),
        sa.CheckConstraint(
            "kind IN ('PICK_AND_PUT','OPEN_CARTON','PICK_LAYER_QUOTA')",
            name="opening_machine_action_kind_check",
        ),
        sa.CheckConstraint(
            "state IN ('PENDING','SENT','APPLIED','FAILED')",
            name="opening_machine_action_state_check",
        ),
    )


def downgrade():
    op.drop_table("opening_machine_action")
