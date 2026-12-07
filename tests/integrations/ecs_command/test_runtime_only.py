import importlib
import sys

import pytest


@pytest.mark.parametrize(
    "module_name",
    [
        "app.integrations.ecs_command.lifecycle",
        "app.integrations.ecs_command.result",
        "app.integrations.ecs_command.results",
        "app.integrations.ecs_command.dev",
        "app.services.http_exchange_diagnostics",
        "app.services.http_exchange_history",
        "app.controllers.integration_history",
    ],
)
def test_runtime_modules_do_not_import_retired_history_models(module_name):
    module = importlib.import_module(module_name)

    assert not any(
        hasattr(module, name)
        for name in ("IntegrationExchange", "IntegrationRecord", "IntegrationReference")
    )
    assert "app.services.integration_history_service" not in sys.modules
