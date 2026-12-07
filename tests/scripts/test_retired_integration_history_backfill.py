import json

import pytest
from alembic.util import CommandError

from scripts import backfill_integration_history as history


@pytest.mark.asyncio
async def test_backfill_entry_point_refuses_without_touching_session():
    class Session:
        def add(self, _value):
            raise AssertionError("retired backfill must not create history rows")

    with pytest.raises(CommandError, match="backfill is retired"):
        await history.backfill_batch(Session(), source="callback_receipt", after=None, limit=1)


@pytest.mark.asyncio
async def test_reconcile_entry_point_refuses_without_touching_session():
    with pytest.raises(CommandError, match="backfill is retired"):
        await history.reconcile(object(), phase="final", writer_evidence=None)


def test_cli_reports_stable_retirement_error(capsys):
    assert history.main(["copy"]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "LEGACY_HISTORY_BACKFILL_RETIRED"}
