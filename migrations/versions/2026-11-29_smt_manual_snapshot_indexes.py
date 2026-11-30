"""Add bounded-read indexes for SMT manual snapshots."""

from alembic import op

revision = "smt_manual_snapshot_indexes_v1"
down_revision = "open_target_even_v1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "sorting_task_snapshot_queue_idx",
        "sorting_task",
        ["work_line_id", "status", "issued_timestamp", "dispatch_sequence", "task_id"],
    )
    op.create_index(
        "rack_action_snapshot_latest_idx",
        "rack_dispatch_action",
        ["owner_domain", "work_line_id", "job_id", "kind", "ordinal"],
    )


def downgrade():
    op.drop_index("rack_action_snapshot_latest_idx", table_name="rack_dispatch_action")
    op.drop_index("sorting_task_snapshot_queue_idx", table_name="sorting_task")
