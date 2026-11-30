"""Align opening-machine constraints with the current ORM metadata."""

import sqlalchemy as sa
from alembic import op

revision = "opening_machine_align_v1"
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
    if op.get_bind().dialect.name != "postgresql":
        return
    for table, old_name, new_name in (
        (
            "opening_machine_action",
            "opening_machine_action_task_kind_sequence_key",
            "task_kind_sequence",
        ),
        ("opening_machine_carton", "opening_machine_carton_carton_id_key", "carton_id"),
        (
            "opening_machine_supply_entry",
            "opening_machine_supply_task_carton_sequence_key",
            "task_carton_sequence",
        ),
    ):
        op.execute(
            sa.text(
                f"""
                DO $migration$
                BEGIN
                    IF EXISTS (
                        SELECT 1
                        FROM pg_constraint c
                        JOIN pg_class t ON t.oid = c.conrelid
                        JOIN pg_namespace n ON n.oid = t.relnamespace
                        WHERE n.nspname = 'enterprise_backend'
                          AND t.relname = '{table}'
                          AND c.conname = '{old_name}'
                    ) AND NOT EXISTS (
                        SELECT 1
                        FROM pg_constraint c
                        JOIN pg_class t ON t.oid = c.conrelid
                        JOIN pg_namespace n ON n.oid = t.relnamespace
                        WHERE n.nspname = 'enterprise_backend'
                          AND t.relname = '{table}'
                          AND c.conname = '{new_name}'
                    ) THEN
                        EXECUTE format(
                            'ALTER TABLE %I.%I RENAME CONSTRAINT %I TO %I',
                            'enterprise_backend', '{table}', '{old_name}', '{new_name}'
                        );
                    END IF;
                END
                $migration$
                """
            )
        )


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        op.alter_column(
            "opening_machine_supply_entry",
            "carton_id",
            existing_type=sa.String(128),
            nullable=False,
        )
        return
    for table, old_name, new_name in (
        (
            "opening_machine_supply_entry",
            "task_carton_sequence",
            "opening_machine_supply_task_carton_sequence_key",
        ),
        ("opening_machine_carton", "carton_id", "opening_machine_carton_carton_id_key"),
        (
            "opening_machine_action",
            "task_kind_sequence",
            "opening_machine_action_task_kind_sequence_key",
        ),
    ):
        op.execute(
            sa.text(
                f"""
                DO $migration$
                BEGIN
                    IF EXISTS (
                        SELECT 1
                        FROM pg_constraint c
                        JOIN pg_class t ON t.oid = c.conrelid
                        JOIN pg_namespace n ON n.oid = t.relnamespace
                        WHERE n.nspname = 'enterprise_backend'
                          AND t.relname = '{table}'
                          AND c.conname = '{old_name}'
                    ) AND NOT EXISTS (
                        SELECT 1
                        FROM pg_constraint c
                        JOIN pg_class t ON t.oid = c.conrelid
                        JOIN pg_namespace n ON n.oid = t.relnamespace
                        WHERE n.nspname = 'enterprise_backend'
                          AND t.relname = '{table}'
                          AND c.conname = '{new_name}'
                    ) THEN
                        EXECUTE format(
                            'ALTER TABLE %I.%I RENAME CONSTRAINT %I TO %I',
                            'enterprise_backend', '{table}', '{old_name}', '{new_name}'
                        );
                    END IF;
                END
                $migration$
                """
            )
        )
    op.alter_column(
        "opening_machine_supply_entry",
        "carton_id",
        existing_type=sa.String(128),
        nullable=False,
    )
