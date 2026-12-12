"""Persist source events and trigger results for ECS commands."""

import sqlalchemy as sa
from alembic import op

revision = "ecs_command_trace_20261213"
down_revision = "baseline_20261211"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    # A fresh SQLite baseline creates tables from current ORM metadata.
    if "source_event_receipt_id" not in {
        column["name"] for column in inspector.get_columns("opening_machine_task")
    }:
        op.add_column("opening_machine_task", sa.Column("source_event_receipt_id", sa.BigInteger))
    if "source_event_receipt_id" in {
        column["name"] for column in inspector.get_columns("ecs_command")
    }:
        return
    op.add_column("ecs_command", sa.Column("source_event_receipt_id", sa.BigInteger))
    op.add_column("ecs_command", sa.Column("trigger_command_code", sa.Text))
    op.add_column(
        "ecs_command",
        sa.Column(
            "trigger_result_id",
            sa.Text,
            sa.CheckConstraint(
                "(trigger_command_code IS NULL) = (trigger_result_id IS NULL)",
                name=op.f("ecs_command_trigger_pair_check"),
            ),
        ),
    )
    op.create_index(
        "ecs_command_source_event_idx",
        "ecs_command",
        ["source_event_receipt_id", "created_at", "command_code"],
    )
    op.create_index(
        "ecs_command_trigger_idx", "ecs_command", ["trigger_command_code", "trigger_result_id"]
    )


def downgrade():
    op.drop_index("ecs_command_trigger_idx", table_name="ecs_command")
    op.drop_index("ecs_command_source_event_idx", table_name="ecs_command")
    op.drop_column("ecs_command", "trigger_result_id")
    op.drop_column("ecs_command", "trigger_command_code")
    op.drop_column("ecs_command", "source_event_receipt_id")
    op.drop_column("opening_machine_task", "source_event_receipt_id")
