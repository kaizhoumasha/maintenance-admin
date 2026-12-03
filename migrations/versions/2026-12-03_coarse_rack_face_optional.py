"""Allow coarse rack replenishment without a target face."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "coarse_rack_face_optional_v1"
down_revision = "sort_force_close_perm_v1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = "enterprise_backend" if op.get_bind().dialect.name == "postgresql" else None
    with op.batch_alter_table("coarse_sorting_rack_preparation", schema=schema) as batch_op:
        batch_op.drop_constraint(op.f("coarse_sorting_rack_preparation_plan_check"), type_="check")
        batch_op.create_check_constraint(
            op.f("coarse_sorting_rack_preparation_plan_check"),
            "(mode='REPLENISH' AND old_rack_id IS NULL AND incoming_rack_id IS NOT NULL) OR "
            "(mode='REPLACE' AND old_rack_id IS NOT NULL AND incoming_rack_id IS NOT NULL "
            "AND incoming_rack_id <> old_rack_id) OR (mode='DEPART_ONLY' "
            "AND old_rack_id IS NOT NULL AND incoming_rack_id IS NULL "
            "AND incoming_target_face IS NULL)",
        )


def downgrade() -> None:
    bind = op.get_bind()
    schema = "enterprise_backend" if bind.dialect.name == "postgresql" else None
    table = sa.table(
        "coarse_sorting_rack_preparation",
        sa.column("mode"),
        sa.column("incoming_target_face"),
        schema=schema,
    )
    if bind.execute(
        sa.select(sa.func.count())
        .select_from(table)
        .where(
            table.c.mode.in_(("REPLENISH", "REPLACE")),
            table.c.incoming_target_face.is_(None),
        )
    ).scalar_one():
        raise CommandError(
            "cannot downgrade coarse rack face support while face-less preparations exist"
        )
    with op.batch_alter_table("coarse_sorting_rack_preparation", schema=schema) as batch_op:
        batch_op.drop_constraint(op.f("coarse_sorting_rack_preparation_plan_check"), type_="check")
        batch_op.create_check_constraint(
            op.f("coarse_sorting_rack_preparation_plan_check"),
            "(mode='REPLENISH' AND old_rack_id IS NULL AND incoming_rack_id IS NOT NULL "
            "AND incoming_target_face IS NOT NULL) OR (mode='REPLACE' AND old_rack_id IS NOT NULL "
            "AND incoming_rack_id IS NOT NULL AND incoming_rack_id <> old_rack_id "
            "AND incoming_target_face IS NOT NULL) OR (mode='DEPART_ONLY' "
            "AND old_rack_id IS NOT NULL AND incoming_rack_id IS NULL "
            "AND incoming_target_face IS NULL)",
        )
