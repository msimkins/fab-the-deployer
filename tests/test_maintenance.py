from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy import web
from deploy.config import ConfigError, DeployConfig
from deploy.errors import DeployError
from deploy.web import maintenance_file, maintenance_root


def test_maintenance_page_defaults_to_shared_directory(tmp_path: Path) -> None:
    ctx = SimpleNamespace(
        config=DeployConfig(
            data={"app": {"name": "example"}},
            environment="production",
            path=tmp_path / "deploy.yaml",
        ),
        paths=SimpleNamespace(home="/home/deploy", shared="/home/deploy/apps/example/shared"),
    )
    assert maintenance_root(ctx) == "/home/deploy/apps/example/shared/maintenance"
    assert maintenance_file(ctx) == "/home/deploy/apps/example/shared/maintenance/index.html"


def test_maintenance_page_root_override(tmp_path: Path) -> None:
    ctx = SimpleNamespace(
        config=DeployConfig(
            data={
                "app": {"name": "example"},
                "web": {"maintenance": {"root": "apps/example/shared/custom"}},
            },
            environment="production",
            path=tmp_path / "deploy.yaml",
        ),
        paths=SimpleNamespace(home="/home/deploy", shared="/home/deploy/apps/example/shared"),
    )
    assert maintenance_root(ctx) == "/home/deploy/apps/example/shared/custom"
    assert maintenance_file(ctx) == "/home/deploy/apps/example/shared/custom/index.html"


def test_maintenance_bypass_token_is_rejected(tmp_path: Path) -> None:
    config = DeployConfig(
        data={"web": {"maintenance": {"bypass_token": "secret-token"}}},
        environment="production",
        path=tmp_path / "deploy.yaml",
    )
    ctx = SimpleNamespace(config=config)

    with pytest.raises(ConfigError, match="not supported"):
        web._reject_maintenance_bypass_token(ctx)


class FakeConnection:
    def __init__(self, *, has_setfacl: bool = True) -> None:
        self.has_setfacl = has_setfacl
        self.commands: list[str] = []

    def run(self, command: str, **kwargs: object) -> SimpleNamespace:
        self.commands.append(command)
        if command.startswith("command -v setfacl"):
            return SimpleNamespace(ok=self.has_setfacl, failed=not self.has_setfacl, stdout="")
        if command.startswith("id -u www-data"):
            return SimpleNamespace(ok=True, failed=False, stdout="33")
        if command.startswith("setfacl "):
            return SimpleNamespace(ok=True, failed=False, stdout="")
        raise AssertionError(f"Unexpected remote command: {command}")


def _maintenance_context(tmp_path: Path, connection: FakeConnection) -> SimpleNamespace:
    return SimpleNamespace(
        config=DeployConfig(
            data={"app": {"name": "example"}},
            environment="production",
            path=tmp_path / "deploy.yaml",
        ),
        paths=SimpleNamespace(
            home="/home/deploy",
            shared="/home/deploy/apps/example/shared",
        ),
        connection=connection,
    )


def test_maintenance_access_uses_named_acl_not_world_traversal(tmp_path: Path) -> None:
    connection = FakeConnection()
    ctx = _maintenance_context(tmp_path, connection)

    web._grant_maintenance_access(ctx, maintenance_root(ctx))

    acl_commands = [command for command in connection.commands if command.startswith("setfacl")]
    assert "setfacl -m u:www-data:rx -- /home/deploy/apps/example/shared/maintenance" in (
        acl_commands
    )
    assert "setfacl -m u:www-data:x -- /home/deploy" in acl_commands
    assert (
        "setfacl -m u:www-data:r -- /home/deploy/apps/example/shared/maintenance/index.html"
    ) in acl_commands
    assert all("chmod o+x" not in command for command in connection.commands)


def test_maintenance_access_fails_closed_without_setfacl(tmp_path: Path) -> None:
    connection = FakeConnection(has_setfacl=False)
    ctx = _maintenance_context(tmp_path, connection)

    with pytest.raises(DeployError, match="without setfacl"):
        web._grant_maintenance_access(ctx, maintenance_root(ctx))

    assert not any(command.startswith("setfacl") for command in connection.commands)


def test_web_site_config_is_installed_private(monkeypatch: pytest.MonkeyPatch) -> None:
    writes: list[tuple[str, str, int]] = []
    monkeypatch.setattr(web, "remote_is_dir", lambda ctx, path: True)
    monkeypatch.setattr(
        web,
        "write_remote_file",
        lambda ctx, content, destination, mode: writes.append((content, destination, mode)),
    )

    web._install_site(SimpleNamespace(), "secret-token", "/etc/nginx/site.conf", None)

    assert writes == [("secret-token", "/etc/nginx/site.conf", 0o600)]


def test_current_client_ips_from_ssh_connection(tmp_path: Path) -> None:
    connection = SimpleNamespace(
        run=lambda command, **kwargs: SimpleNamespace(
            ok=True, failed=False, stdout="203.0.113.25 54321 198.51.100.10 22"
        )
    )
    ctx = _maintenance_context(tmp_path, connection)
    assert web._current_client_ips(ctx) == ["203.0.113.25"]
    assert web._current_client_ips(ctx, "192.0.2.8, 2001:db8::1") == [
        "192.0.2.8",
        "2001:db8::1",
    ]


def test_maintenance_allow_ips_merges_config_and_server_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = SimpleNamespace(
        config=DeployConfig(
            data={
                "app": {"name": "example"},
                "web": {"maintenance": {"allow_ips": ["192.0.2.1"]}},
            },
            environment="production",
            path=tmp_path / "deploy.yaml",
        ),
        paths=SimpleNamespace(home="/home/deploy", shared="/home/deploy/apps/example/shared"),
    )
    monkeypatch.setattr(web, "_read_dynamic_bypass_ips", lambda _ctx: ["198.51.100.7"])
    assert web._maintenance_allow_ips(ctx) == ["192.0.2.1", "198.51.100.7"]
