import importlib.util
from pathlib import Path

import pytest
from alembic.util import CommandError

ROOT = Path(__file__).parents[2]


def load_migration(name):
    path = ROOT / "migrations" / "versions" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "name,needle",
    [
        (
            "2026-11-06_integration_history_authority.py",
            "integration history authority downgrade is retired",
        ),
        (
            "2026-11-06_integration_history_contract.py",
            "integration history contract downgrade is retired",
        ),
    ],
)
def test_history_downgrades_refuse_reconstruction(name, needle):
    migration = load_migration(name)
    with pytest.raises(CommandError, match=needle):
        migration.downgrade()


def test_legacy_schema_reconstruction_module_is_removed():
    assert not (ROOT / "migrations" / "integration_history_legacy_schema_v2.py").exists()
