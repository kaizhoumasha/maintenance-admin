"""Add independent opening-machine business facts."""

import sqlalchemy as sa
from alembic import op

revision = "opening_machine_business_v1"
down_revision = "coarse_put_failure_v1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "opening_machine_task",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("task_id", sa.String(128), nullable=False),
        sa.Column("workline_code", sa.String(128), nullable=False),
        sa.Column("product_code", sa.String(128), nullable=False),
        sa.Column("task_version", sa.BigInteger(), nullable=False),
        sa.Column("requested_sets", sa.BigInteger(), nullable=False),
        sa.Column("execution_target_sets", sa.BigInteger()),
        sa.Column("dispatch_sequence", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), server_default="QUEUED", nullable=False),
        sa.Column("pending", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("started_operation_id", sa.String(36)),
        sa.Column("completed_operation_id", sa.String(36)),
        sa.UniqueConstraint("task_id", name="task_id"),
        sa.CheckConstraint(
            "state IN ('QUEUED','STARTED','COMPLETED','CANCELLED')",
            name="opening_machine_task_state_check",
        ),
        sa.CheckConstraint(
            "requested_sets > 0 AND (execution_target_sets IS NULL OR execution_target_sets > 0)",
            name="opening_machine_task_quantities_check",
        ),
    )
    op.create_index("opening_machine_task_pending_idx", "opening_machine_task", ["pending", "id"])
    op.create_table(
        "opening_machine_carton",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("carton_id", sa.String(128), nullable=False),
        sa.Column("task_id", sa.String(128), nullable=False),
        sa.Column("product_code", sa.String(128), nullable=False),
        sa.Column("cover_type", sa.String(8), nullable=False),
        sa.Column("barcode", sa.String(512), nullable=False),
        sa.Column("available_pcs", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), server_default="AVAILABLE", nullable=False),
        sa.UniqueConstraint("carton_id", name="carton_id"),
        sa.CheckConstraint(
            "cover_type IN ('UPPER','LOWER')", name="opening_machine_carton_cover_type_check"
        ),
        sa.CheckConstraint("available_pcs >= 0", name="opening_machine_carton_available_pcs_check"),
    )
    op.create_table(
        "opening_machine_supply_entry",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("task_id", sa.String(128), nullable=False),
        sa.Column("carton_id", sa.String(128), nullable=True),
        sa.Column("product_code", sa.String(128), nullable=False),
        sa.Column("cover_type", sa.String(8), nullable=False),
        sa.Column("sequence_no", sa.BigInteger(), nullable=False),
        sa.Column("drawn_pcs", sa.BigInteger(), nullable=False),
        sa.Column("success_pcs", sa.BigInteger(), nullable=False),
        sa.Column("ng_pcs", sa.BigInteger(), nullable=False),
        sa.Column("operation_id", sa.String(36), unique=True),
        sa.Column("pending", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.UniqueConstraint(
            "task_id",
            "carton_id",
            "sequence_no",
            name="task_carton_sequence",
        ),
        sa.CheckConstraint(
            "cover_type IN ('UPPER','LOWER')", name="opening_machine_supply_cover_type_check"
        ),
        sa.CheckConstraint(
            "drawn_pcs >= 0 AND success_pcs >= 0 AND ng_pcs >= 0",
            name="opening_machine_supply_counts_nonnegative_check",
        ),
        sa.CheckConstraint(
            "drawn_pcs = success_pcs + ng_pcs", name="opening_machine_supply_counts_check"
        ),
    )


def downgrade():
    op.drop_table("opening_machine_supply_entry")
    op.drop_index("opening_machine_task_pending_idx", table_name="opening_machine_task")
    op.drop_table("opening_machine_carton")
    op.drop_table("opening_machine_task")
