"""Remove inbound material-decision continuation grants."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "smt_auto_inbound_work_plan_v1"
down_revision = "coarse_rack_face_optional_v1"
branch_labels = None
depends_on = None

PLATE = "smt_auto_inbound_plate"
GRANT_CHECK = f"{PLATE}_inbound_plate_grant_check"
ORIGIN_CHECK = f"{PLATE}_inbound_plate_grant_origin_check"
PARENT_UNIQUE = f"{PLATE}_grant_parent_plate_id_key"
PARENT_FK = "inbound_plate_parent_fk"


def _locked_schema(bind):
    if bind.dialect.name != "postgresql":
        return None, ""
    schema = "enterprise_backend"
    prefix = f"{schema}."
    bind.exec_driver_sql(f"LOCK TABLE {prefix}{PLATE} IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    return schema, prefix


def _require_idle(bind, prefix):
    legacy_next = bind.scalar(
        sa.text(f"SELECT EXISTS (SELECT 1 FROM {prefix}{PLATE} WHERE grant_kind='NEXT')")
    )
    if legacy_next:
        raise CommandError(
            "SMT AUTO inbound legacy NEXT grants remain; reconcile or archive them before cutover"
        )
    pending = bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {prefix}{PLATE} WHERE pending)"))
    if pending:
        raise CommandError("SMT AUTO inbound work is still pending; reconcile before cutover")


def upgrade():
    bind = op.get_bind()
    schema, prefix = _locked_schema(bind)
    _require_idle(bind, prefix)
    with op.batch_alter_table(PLATE, schema=schema) as batch:
        batch.drop_constraint(op.f(GRANT_CHECK), type_="check")
        batch.drop_constraint(op.f(ORIGIN_CHECK), type_="check")
        batch.drop_constraint(PARENT_FK, type_="foreignkey")
        batch.drop_constraint(op.f(PARENT_UNIQUE), type_="unique")
        batch.drop_column("grant_parent_plate_id")
        batch.drop_column("next_source_action")
        batch.create_check_constraint(op.f(GRANT_CHECK), "grant_kind IN ('READY','RETRY')")
        batch.create_check_constraint(op.f(ORIGIN_CHECK), "grant_round_id IS NOT NULL")


def downgrade():
    bind = op.get_bind()
    schema, prefix = _locked_schema(bind)
    _require_idle(bind, prefix)
    with op.batch_alter_table(PLATE, schema=schema) as batch:
        batch.drop_constraint(op.f(GRANT_CHECK), type_="check")
        batch.drop_constraint(op.f(ORIGIN_CHECK), type_="check")
        batch.add_column(sa.Column("grant_parent_plate_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("next_source_action", sa.JSON(), nullable=True))
        batch.create_unique_constraint(PARENT_UNIQUE, ["grant_parent_plate_id"])
        batch.create_foreign_key(
            PARENT_FK,
            PLATE,
            ["grant_parent_plate_id", "task_id"],
            ["id", "task_id"],
            referent_schema=schema,
        )
        batch.create_check_constraint(op.f(GRANT_CHECK), "grant_kind IN ('READY','NEXT','RETRY')")
        batch.create_check_constraint(
            op.f(ORIGIN_CHECK),
            "(grant_kind = 'NEXT' AND grant_parent_plate_id IS NOT NULL AND "
            "grant_round_id IS NULL) OR (grant_kind IN ('READY','RETRY') AND "
            "grant_round_id IS NOT NULL AND grant_parent_plate_id IS NULL)",
        )
