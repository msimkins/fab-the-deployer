# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from deploy import web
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


def test_strict_host_keys_default_and_overrides(tmp_path: Path) -> None:
    config = DeployConfig(
        data={
            "hosts": [
                {"host": "203.0.113.10", "strict_host_keys": False},
                "deploy@198.51.100.20:22",
            ],
            "security": {"strict_host_keys": True},
        },
        environment="production",
        path=tmp_path / "deploy.yaml",
    )
    assert config.strict_host_keys_for(SimpleNamespace(host="203.0.113.10")) is False
    assert config.strict_host_keys_for(SimpleNamespace(host="198.51.100.20")) is True

    default_config = DeployConfig(
        data={"hosts": ["deploy@example.test"]},
        environment="production",
        path=tmp_path / "deploy.yaml",
    )
    assert default_config.strict_host_keys_for(SimpleNamespace(host="example.test")) is True

    permissive = DeployConfig(
        data={"security": {"strict_host_keys": False}},
        environment="production",
        path=tmp_path / "deploy.yaml",
    )
    assert permissive.strict_host_keys_for(SimpleNamespace(host="example.test")) is False


def test_hosts_normalization_removes_strict_flag(tmp_path: Path) -> None:
    config = DeployConfig(
        data={"hosts": [{"host": "203.0.113.10", "strict_host_keys": False}]},
        environment="production",
        path=tmp_path / "deploy.yaml",
    )
    assert config.hosts == [{"host": "203.0.113.10"}]


def test_web_validators_reject_injection(tmp_path: Path) -> None:
    def ctx(data: dict) -> SimpleNamespace:
        return SimpleNamespace(
            config=DeployConfig(data=data, environment="production", path=tmp_path / "deploy.yaml")
        )

    with pytest.raises(ConfigError, match=r"web.upstream"):
        web._upstream(ctx({"web": {"upstream": "127.0.0.1:8000; include /etc/passwd"}}))
    with pytest.raises(ConfigError, match="Invalid character"):
        web._security_headers(ctx({"web": {"security_headers": {"X-A": 'a"b'}}}), False)
    with pytest.raises(ConfigError, match="static/media URL"):
        web._local_url("/static/; evil", "/static/")
    with pytest.raises(ConfigError, match=r"web.ssl.certificate"):
        web._ssl_config(
            ctx(
                {
                    "web": {
                        "ssl": {
                            "enabled": True,
                            "certificate": "/etc/ssl/a;b.pem",
                            "certificate_key": "/etc/ssl/a.key",
                        }
                    }
                }
            )
        )
