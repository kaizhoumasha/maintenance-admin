"""Align opening-machine constraints with the current ORM metadata."""

import sqlalchemy as sa
from alembic import op

revision = "opening_machine_constraint_alignment_v1"
down_revision = "smt_manual_snapshot_indexes_v1"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "opening_machine_supply_entry",
        "carton_id",
        existing_type=sa.String(128),
        nullable=True,
    )
    op.execute(
        'ALTER TABLE "enterprise_backend"."opening_machine_action" '
        'RENAME CONSTRAINT "opening_machine_action_task_kind_sequence_key" '
        'TO "task_kind_sequence"'
    )
    op.execute(
        'ALTER TABLE "enterprise_backend"."opening_machine_carton" '
        'RENAME CONSTRAINT "opening_machine_carton_carton_id_key" TO "carton_id"'
    )
    op.execute(
        'ALTER TABLE "enterprise_backend"."opening_machine_supply_entry" '
        'RENAME CONSTRAINT "opening_machine_supply_task_carton_sequence_key" '
        'TO "task_carton_sequence"'
    )


def downgrade():
    op.execute(
        'ALTER TABLE "enterprise_backend"."opening_machine_supply_entry" '
        'RENAME CONSTRAINT "task_carton_sequence" '
        'TO "opening_machine_supply_task_carton_sequence_key"'
    )
    op.execute(
        'ALTER TABLE "enterprise_backend"."opening_machine_carton" '
        'RENAME CONSTRAINT "carton_id" TO "opening_machine_carton_carton_id_key"'
    )
    op.execute(
        'ALTER TABLE "enterprise_backend"."opening_machine_action" '
        'RENAME CONSTRAINT "task_kind_sequence" '
        'TO "opening_machine_action_task_kind_sequence_key"'
    )
    op.alter_column(
        "opening_machine_supply_entry",
        "carton_id",
        existing_type=sa.String(128),
        nullable=False,
    )
