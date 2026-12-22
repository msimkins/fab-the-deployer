# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from deploy.config import (
    ENVIRONMENT_ENV_VAR,
    ConfigError,
    DeployConfig,
    expand_env_references,
    load_config,
)
from deploy.db import ENGINE_ALIASES, database_config


def write_config(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "deploy.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_environment_overlay_and_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENVIRONMENT_ENV_VAR, "production")
    path = write_config(
        tmp_path,
        {
            "default": {
                "app": {"name": "example", "source": "app", "domain": "example.com"},
                "service": {"workers": 2, "timeout": 30},
                "paths": {"base": "apps/{app}"},
            },
            "environments": {
                "production": {
                    "hosts": [
                        {
                            "host": "203.0.113.10",
                            "user": "deploy",
                            "port": 2222,
                            "identity": "/tmp/deploy-key",
                        }
                    ],
                    "service": {"workers": 5},
                    "app": {"domain": "prod.example.com"},
                }
            },
        },
    )
    config = load_config(path)
    assert config.environment == "production"
    assert config.app_name == "example"
    assert config.get("service.workers") == 5
    assert config.get("service.timeout") == 30
    assert config.get("app.domain") == "prod.example.com"
    hosts = config.hosts
    assert hosts == [
        {
            "host": "203.0.113.10",
            "user": "deploy",
            "port": 2222,
            "connect_kwargs": {"key_filename": "/tmp/deploy-key"},
        }
    ]


def test_single_environment_is_selected_automatically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENVIRONMENT_ENV_VAR, raising=False)
    path = write_config(
        tmp_path,
        {
            "default": {"app": {"name": "example"}},
            "environments": {"staging": {"hosts": ["deploy@staging"]}},
        },
    )
    config = load_config(path)
    assert config.environment == "staging"
    assert config.hosts == ["deploy@staging"]


def test_unknown_environment_lists_choices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENVIRONMENT_ENV_VAR, "missing")
    path = write_config(
        tmp_path,
        {
            "default": {"app": {"name": "example"}},
            "environments": {"staging": {}, "production": {}},
        },
    )
    with pytest.raises(ConfigError, match="production"):
        load_config(path)


def test_local_override_is_merged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENVIRONMENT_ENV_VAR, raising=False)
    path = write_config(
        tmp_path,
        {
            "default": {"app": {"name": "example"}, "service": {"workers": 2}},
            "environments": {"production": {}},
        },
    )
    (tmp_path / "deploy.local.yaml").write_text(
        yaml.safe_dump({"default": {"service": {"workers": 7}}}), encoding="utf-8"
    )
    config = load_config(path)
    assert config.get("service.workers") == 7


def test_missing_required_value(tmp_path: Path) -> None:
    path = write_config(tmp_path, {"default": {"app": {"name": "example"}}})
    config = load_config(path)
    with pytest.raises(ConfigError, match=r"app\.source"):
        config.require("app.source")


def test_app_name_validation(tmp_path: Path) -> None:
    path = write_config(tmp_path, {"default": {"app": {"name": "bad name"}}})
    config = load_config(path)
    with pytest.raises(ConfigError, match=r"app\.name"):
        _ = config.app_name


def test_expand_env_references(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PASSWORD", "s3cret")
    value = {"env": {"PASSWORD": "${DB_PASSWORD}", "OTHER": "plain"}}
    assert expand_env_references(value) == {"env": {"PASSWORD": "s3cret", "OTHER": "plain"}}


def test_expand_env_references_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MISSING_VALUE", raising=False)
    with pytest.raises(ConfigError, match="MISSING_VALUE"):
        expand_env_references("${MISSING_VALUE}")


def _config(data: dict, tmp_path: Path) -> DeployConfig:
    return DeployConfig(data=data, environment="test", path=tmp_path / "deploy.yaml")


def test_explicit_database_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PASSWORD", "from-env")
    config = _config(
        {
            "database": {
                "alias": "reports",
                "connection": {
                    "engine": "postgresql",
                    "name": "example",
                    "user": "deploy",
                    "password": "${DB_PASSWORD}",
                    "host": "db.internal",
                    "port": 5432,
                },
            }
        },
        tmp_path,
    )
    context = SimpleNamespace(config=config)
    data, source = database_config(context)
    assert source == "deploy.yaml database.connection"
    assert data["ENGINE"] == "django.db.backends.postgresql"
    assert data["ALIAS"] == "reports"
    assert data["PASSWORD"] == "from-env"
    assert data["HOST"] == "db.internal"


@pytest.mark.parametrize(
    ("short", "expected"),
    [
        ("sqlite3", "django.db.backends.sqlite3"),
        ("mariadb", "django.db.backends.mysql"),
    ],
)
def test_explicit_database_engine_aliases(short: str, expected: str) -> None:
    assert ENGINE_ALIASES[short] == expected


def test_explicit_database_config_requires_name(tmp_path: Path) -> None:
    config = _config(
        {"database": {"connection": {"engine": "postgresql"}}},
        tmp_path,
    )
    with pytest.raises(Exception, match=r"database\.connection\.name"):
        database_config(SimpleNamespace(config=config))
