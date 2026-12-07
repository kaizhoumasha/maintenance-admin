"""Retired legacy integration-history backfill entry point."""

import json

from alembic.util import CommandError

RETIREMENT_ERROR = (
    "legacy integration history backfill is retired; "
    "restore a pre-cutover backup for historical reconstruction"
)


class LegacyBackfillRetired(CommandError):
    """Raised when a removed historical backfill path is invoked."""


def _retired(*_args, **_kwargs):
    raise LegacyBackfillRetired(RETIREMENT_ERROR)


backfill_batch = _retired
reconcile = _retired


def main(_argv=None):
    print(json.dumps({"error": "LEGACY_HISTORY_BACKFILL_RETIRED"}))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
