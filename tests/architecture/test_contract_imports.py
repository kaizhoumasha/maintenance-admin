import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import METADATA_ONLY_GUARD

SETTINGS = {
    "APP_NAME": "contract-import-probe",
    "ENVIRONMENT": "production",
    "DATABASE_URL": "sqlite+aiosqlite://",
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "JWT_SECRET_KEY": "test-secret-test-secret-test-secret-32",
}

PUBLIC_EXPORTS = {
    "HTTP_STATUS": "errors",
    "AppError": "errors",
    "ErrorCode": "errors",
    "ErrorResponse": "errors",
    "error_responses": "errors",
    "SessionDep": "database",
    "Settings": "config",
    "get_settings": "config",
    "get_trace_id": "request_context",
    "get_current_user": "deps",
    "require_permission": "deps",
    "logger": "logger",
    "register_exception_handlers": "handlers",
    "set_trace_id": "request_context",
    "setup_logging": "logger",
    "trace_id_var": "request_context",
    "hash_password": "security",
    "verify_password": "security",
}

NO_NETWORK = """
import socket

def forbidden(*args, **kwargs):
    raise AssertionError("network connection during import")

socket.socket.connect = forbidden
socket.socket.connect_ex = forbidden
socket.create_connection = forbidden
"""


def _cold_process(tmp_path, code, *, settings=None):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n" + code,
            str(Path(__file__).resolve().parents[2]),
        ],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], **(settings or {})},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("order", ["public_first", "submodule_first", "star"])
def test_core_public_exports_keep_identity_in_both_import_orders(tmp_path, order):
    _cold_process(
        tmp_path,
        NO_NETWORK
        + f"""
from importlib import import_module
import logging

exports = {PUBLIC_EXPORTS!r}
order = {order!r}
if order == "submodule_first":
    logger_module = import_module("app.core.logger")
    from app.core import logger
    assert logger is logger_module.logger
    for module in set(exports.values()):
        import_module("app.core." + module)

import app.core as core
assert set(core.__all__) == set(exports)
namespace = {{}}
if order == "star":
    exec("from app.core import *", namespace)
else:
    for name in exports:
        exec("from app.core import " + name, namespace)

for name, module in exports.items():
    original = getattr(import_module("app.core." + module), name)
    assert namespace[name] is original, name
    assert getattr(core, name) is original, name
assert isinstance(core.logger, logging.Logger)
assert core.logger.name == core.get_settings().APP_NAME == "contract-import-probe"
""",
        settings=SETTINGS,
    )


@pytest.mark.parametrize("entry", ["app.main", "app.tasks.celery_app"])
def test_api_and_worker_bootstrap_keep_public_core_exports(tmp_path, entry):
    _cold_process(
        tmp_path,
        NO_NETWORK
        + f"""
from importlib import import_module
import logging

entry = import_module({entry!r})
if {entry!r} == "app.main":
    assert entry.app.title == "contract-import-probe"
else:
    assert entry.celery_app.main == "contract-import-probe"
    entry.celery_app.loader.import_default_modules()

import app.core as core
for name, module in {PUBLIC_EXPORTS!r}.items():
    assert getattr(core, name) is getattr(import_module("app.core." + module), name), name
assert isinstance(core.logger, logging.Logger)
assert core.logger.name == core.get_settings().APP_NAME == "contract-import-probe"
""",
        settings=SETTINGS,
    )


@pytest.mark.parametrize("name", ["SessionDep", "logger"])
def test_runtime_exports_still_require_settings(tmp_path, name):
    _cold_process(
        tmp_path,
        f"""
from pydantic import ValidationError
try:
    from app.core import {name}
except ValidationError as error:
    assert {{item["loc"] for item in error.errors()}} == {{
        ("DATABASE_URL",), ("REDIS_URL",), ("JWT_SECRET_KEY",)
    }}
else:
    raise AssertionError("runtime export must validate required settings")
""",
    )


def test_contract_discovery_does_not_initialize_runtime_resources(tmp_path):
    _cold_process(
        tmp_path,
        METADATA_ONLY_GUARD
        + """
import app.core as core
from app.businesses import catalog
from app.integrations.discovery import load_formal_modules
from app.integrations.wms_callback.registry import operations

assert not hasattr(core, "missing_export")
fallback = object()
assert getattr(core, "missing_export", fallback) is fallback
try:
    core.missing_export
except AttributeError as error:
    assert "missing_export" in str(error)
else:
    raise AssertionError("unknown core export must raise AttributeError")

load_formal_modules()
commands, annexes = catalog.validate_business_contracts()
assert any(c.device_role == 'CONVEYOR' and c.task_type == 'MOVE_FORWARD' for c in commands)
assert all((command.annex_id, command.annex_version) in annexes for command in commands)
assert "coarse_sorting" in {definition.code for definition in catalog.definitions()}
assert "transport.task.resulted@v1" in operations()
""",
    )


def test_runtime_model_import_does_not_load_retired_history_models(tmp_path):
    _cold_process(
        tmp_path,
        """
import sys

import app.tasks.reliable_tasks
import app.models as models

assert not {"IntegrationExchange", "IntegrationRecord", "IntegrationReference"} & set(
    vars(models)
)
assert "app.models.integration_history" not in sys.modules
""",
        settings=SETTINGS,
    )
