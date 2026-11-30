"""Align the opening-machine task constraint with ORM metadata."""

import sqlalchemy as sa
from alembic import op

revision = "opening_task_align_v1"
down_revision = "opening_machine_align_v1"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        sa.text(
            """
            DO $migration$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM pg_constraint c
                    JOIN pg_class t ON t.oid = c.conrelid
                    JOIN pg_namespace n ON n.oid = t.relnamespace
                    WHERE n.nspname = 'enterprise_backend'
                      AND t.relname = 'opening_machine_task'
                      AND c.conname = 'opening_machine_task_task_id_key'
                ) AND NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint c
                    JOIN pg_class t ON t.oid = c.conrelid
                    JOIN pg_namespace n ON n.oid = t.relnamespace
                    WHERE n.nspname = 'enterprise_backend'
                      AND t.relname = 'opening_machine_task'
                      AND c.conname = 'task_id'
                ) THEN
                    ALTER TABLE enterprise_backend.opening_machine_task
                    RENAME CONSTRAINT opening_machine_task_task_id_key TO task_id;
                END IF;
            END
            $migration$
            """
        )
    )


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        sa.text(
            """
            DO $migration$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM pg_constraint c
                    JOIN pg_class t ON t.oid = c.conrelid
                    JOIN pg_namespace n ON n.oid = t.relnamespace
                    WHERE n.nspname = 'enterprise_backend'
                      AND t.relname = 'opening_machine_task'
                      AND c.conname = 'task_id'
                ) THEN
                    ALTER TABLE enterprise_backend.opening_machine_task
                    RENAME CONSTRAINT task_id TO opening_machine_task_task_id_key;
                END IF;
            END
            $migration$
            """
        )
    )
