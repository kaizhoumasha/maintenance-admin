"""Rename retired automatic positions in opening-machine workline bindings."""

from alembic import op

revision = "om_position_keys_20261222"
down_revision = "om_exact_qty_20261222"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        """
        UPDATE work_lines
        SET position_bindings = (
            (position_bindings::jsonb - 'PICKING_STATION' - 'OUTPUT_STATION')
            || CASE
                WHEN position_bindings::jsonb ? 'PICKING_STATION'
                THEN jsonb_build_object(
                    'WORK_POSITION', position_bindings::jsonb->'PICKING_STATION'
                )
                ELSE '{}'::jsonb
            END
        )::json
        WHERE business_code = 'opening_machine'
          AND position_bindings::jsonb ? 'PICKING_STATION'
        """
    )


def downgrade():
    raise RuntimeError("retired automatic position keys are not restored")
