# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy import config_tasks, django
from deploy.config import ConfigError, DeployConfig
from deploy.security import _loopback_bind


def test_mask_value_hides_secret_like_keys() -> None:
    masked = config_tasks._mask_value(
        "",
        {
            "app": {
                "env": {
                    "DJANGO_SECRET_KEY": "value",
                    "DATABASE_PASSWORD": "value",
                    "DJANGO_DEBUG": "false",
                }
            },
            "list": ["plain"],
        },
    )
    env = masked["app"]["env"]
    assert env["DJANGO_SECRET_KEY"] == "***"
    assert env["DATABASE_PASSWORD"] == "***"
    assert env["DJANGO_DEBUG"] == "false"
    assert masked["list"] == ["plain"]


def test_validate_local_config_reports_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "project"
    source.mkdir()
    (tmp_path / "deploy.yaml").write_text(
        "\n".join(
            [
                "default:",
                "  app:",
                "    name: example",
                "    source: project",
                "    domain: example.com",
                "environments:",
                "  production:",
                "    hosts: [deploy@203.0.113.10]",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DEPLOY_ENV", "production")
    monkeypatch.chdir(tmp_path)

    summary, warnings = config_tasks._validate_local_config()

    assert summary["environment"] == "production"
    assert summary["domains"] == ["example.com"]
    assert summary["web_server"] == "nginx"
    assert warnings == []


def test_validate_local_config_rejects_bypass_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "deploy.yaml").write_text(
        "default:\n  app: {name: example, source: ., domain: example.com}\n"
        "  web:\n    maintenance:\n      bypass_token: secret\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DEPLOY_ENV", raising=False)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ConfigError, match="not supported"):
        config_tasks._validate_local_config()


def test_validate_local_config_rejects_bad_security_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "deploy.yaml").write_text(
        "default:\n  app: {name: example, source: ., domain: example.com}\n"
        "  web:\n    security_headers: [bad]\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("DEPLOY_ENV", raising=False)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ConfigError, match="security_headers"):
        config_tasks._validate_local_config()


class EnvConnection:
    def __init__(self) -> None:
        self.commands: list[str] = []

    def run(self, command: str, **kwargs: object) -> SimpleNamespace:
        self.commands.append(command)
        if "sed -n" in command:
            return SimpleNamespace(ok=True, failed=False, stdout="old\\$secret\n")
        return SimpleNamespace(ok=True, failed=False, stdout="")


def test_update_env_preserves_existing_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[tuple[str, str]] = []
    monkeypatch.setattr(django, "remote_exists", lambda ctx, path: True)
    monkeypatch.setattr(
        django,
        "write_private_file",
        lambda ctx, content, destination: written.append((content, destination)),
    )
    ctx = SimpleNamespace(
        connection=EnvConnection(),
        config=DeployConfig(
            data={"app": {"name": "example"}, "app.env": {"DJANGO_DEBUG": "false"}},
            environment="production",
            path=tmp_path / "deploy.yaml",
        ),
        paths=SimpleNamespace(
            env_file="/home/deploy/apps/example/shared/.env",
            static="/home/deploy/apps/example/shared/staticfiles",
            media="/home/deploy/apps/example/shared/media",
        ),
    )

    django.update_env(ctx, quiet=True)

    content, destination = written[0]
    assert destination == "/home/deploy/apps/example/shared/.env"
    assert 'DJANGO_SECRET_KEY="old\\$secret"' in content
    assert 'DJANGO_DEBUG="false"' in content
    assert any("chmod 600" in command for command in ctx.connection.commands)


def test_update_environment_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(config_tasks, "ensure_env", lambda ctx, **kw: calls.append(f"init:{kw}"))
    monkeypatch.setattr(config_tasks, "update_env", lambda ctx, **kw: calls.append("update"))
    ctx = SimpleNamespace(paths=SimpleNamespace(env_file="/tmp/.env"))

    config_tasks._update_environment(ctx, env=True, force_env=False)
    config_tasks._update_environment(ctx, env=True, force_env=True)
    assert calls == ["update", "init:{'force': True}"]


def test_update_service_skips_without_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_tasks, "current_release", lambda ctx: None)
    installed: list[bool] = []
    monkeypatch.setattr(config_tasks, "install_service", lambda ctx: installed.append(True))

    assert config_tasks._update_service(SimpleNamespace(), service=True, restart=False) is None
    assert installed == []


def test_update_service_installs_and_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_tasks, "current_release", lambda ctx: "/home/a/releases/1")
    events: list[str] = []
    monkeypatch.setattr(config_tasks, "install_service", lambda ctx: events.append("install"))
    monkeypatch.setattr(config_tasks, "restart_service", lambda ctx: events.append("restart"))

    release = config_tasks._update_service(SimpleNamespace(), service=True, restart=True)

    assert release == "/home/a/releases/1"
    assert events == ["install", "restart"]


def test_mask_config_masks_all_env_values_by_default(tmp_path: Path) -> None:
    config = DeployConfig(
        data={"app": {"name": "example", "env": {"DJANGO_DEBUG": "false", "OTHER": "x"}}},
        environment="production",
        path=tmp_path / "deploy.yaml",
    )
    masked = config_tasks._mask_config(config)
    assert masked["app"]["env"] == {"DJANGO_DEBUG": "***", "OTHER": "***"}
    unmasked = config_tasks._mask_config(config, unmask_env=True)
    assert unmasked["app"]["env"]["DJANGO_DEBUG"] == "false"


def test_loopback_bind_detection() -> None:
    assert _loopback_bind("127.0.0.1:8000") is True
    assert _loopback_bind("localhost:8000") is True
    assert _loopback_bind("[::1]:8000") is True
    assert _loopback_bind("unix:/run/app.sock") is True
    assert _loopback_bind("0.0.0.0:8000") is False
    assert _loopback_bind("203.0.113.10:8000") is False
