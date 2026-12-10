"""Drop the retired generic integration history tables after attestation."""

from alembic import op
from alembic.util import CommandError
from sqlalchemy import text

revision = "retire_legacy_history_v1"
down_revision = "coarse_rack_face_optional_v1"
branch_labels = None
depends_on = None

TABLES = ("integration_reference", "integration_record", "integration_exchange")
SCHEMA = "enterprise_backend"



def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    bind.exec_driver_sql(f"DROP TABLE {names}")


def downgrade() -> None:
    raise CommandError(
        "retired integration history cannot be recreated; restore the pre-retirement backup"
    )
