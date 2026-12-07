import pytest
from pydantic import ValidationError

from app.core.config import Settings

BASE = {"DATABASE_URL": "sqlite+aiosqlite://", "REDIS_URL": "redis://x/0"}


@pytest.mark.parametrize("days", [0, -1, True, False, 1.5])
def test_snapshot_retention_requires_positive_integer_days(days):
    with pytest.raises(ValidationError, match="CALLBACK_SNAPSHOT_RETENTION_DAYS"):
        Settings(_env_file=None, **BASE, CALLBACK_SNAPSHOT_RETENTION_DAYS=days)


def _settings(**kw):
    return Settings(_env_file=None, **BASE, **kw)


def test_weak_jwt_secret_rejected_outside_local():
    with pytest.raises(ValidationError, match="JWT_SECRET_KEY"):
        _settings(ENVIRONMENT="production", JWT_SECRET_KEY="secret-string")


def test_strong_jwt_secret_ok_outside_local():
    _settings(ENVIRONMENT="production", JWT_SECRET_KEY="x" * 32)


def test_weak_jwt_secret_allowed_in_local():
    _settings(ENVIRONMENT="local", JWT_SECRET_KEY="secret-string")


def test_cors_origins_parsed_from_comma_list():
    s = _settings(JWT_SECRET_KEY="k", CORS_ORIGINS=" http://a.com, http://b.com ,")
    assert s.cors_origins == ["http://a.com", "http://b.com"]
    assert _settings(JWT_SECRET_KEY="k", CORS_ORIGINS="").cors_origins == []


def test_retired_runtime_authority_setting_is_rejected():
    with pytest.raises(ValidationError, match="INTEGRATION_RUNTIME_AUTHORITY is retired"):
        _settings(JWT_SECRET_KEY="k", INTEGRATION_RUNTIME_AUTHORITY="false")


def test_retired_runtime_authority_environment_setting_is_rejected(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setenv("INTEGRATION_RUNTIME_AUTHORITY", "true")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="INTEGRATION_RUNTIME_AUTHORITY is retired"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_app_name_drives_title_celery_and_logger():
    # 子进程里设置 APP_NAME:模块导入时就取名,当前进程已导入过,没法再改
    import json
    import os
    import subprocess
    import sys

    code = (
        "from app.core.config import Settings; Settings.model_config['env_file'] = None;"
        "from app.main import app; from app.tasks.celery_app import celery_app;"
        "from app.core import logger; print(app.title, celery_app.main, logger.name)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        env={
            **os.environ,
            "APP_NAME": "demo-admin",
            "RELIABLE_TARGETS": json.dumps(
                {
                    "targets": {
                        "test-decisions": {
                            "base_url": "http://127.0.0.1:1",
                            "protocol": "wms-decisions",
                        },
                        "test-facts": {
                            "base_url": "http://127.0.0.1:1",
                            "protocol": "wms-facts",
                        },
                        "test-transport": {
                            "base_url": "http://127.0.0.1:1",
                            "protocol": "wms-transport",
                        },
                    }
                }
            ),
        },
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.split() == ["demo-admin"] * 3
