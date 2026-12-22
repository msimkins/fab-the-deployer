# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy import runtime
from deploy.certificates import renewal_arguments
from deploy.config import ENVIRONMENT_ENV_VAR, ConfigError, DeployConfig, load_config
from deploy.runtime import choose_manager


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"uv.lock", "pyproject.toml", "requirements.txt"}, "uv"),
        ({"poetry.lock", "pyproject.toml"}, "poetry"),
        ({"pdm.lock", "pyproject.toml"}, "pdm"),
        ({"Pipfile.lock", "Pipfile"}, "pipenv"),
        ({"Pipfile"}, "pipenv"),
        ({"requirements.txt"}, "pip"),
        ({"pyproject.toml"}, "uv"),
        (set(), "none"),
    ],
)
def test_auto_manager_detection(files: set[str], expected: str) -> None:
    assert choose_manager("auto", files) == expected


def test_explicit_manager_wins() -> None:
    assert choose_manager("pip", {"uv.lock"}) == "pip"
    assert choose_manager("none", {"requirements.txt"}) == "none"


def test_unknown_manager_is_rejected() -> None:
    with pytest.raises(ConfigError, match=r"app\.package_manager"):
        choose_manager("hatch", {"pyproject.toml"})


def test_example_config_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENVIRONMENT_ENV_VAR, raising=False)
    path = Path(__file__).resolve().parents[1] / "deploy.example.yaml"
    config = load_config(path)
    assert config.environment == "production"
    assert config.app_name == "example"
    assert config.get("app.package_manager", "auto") in {
        "auto",
        "pip",
        "uv",
        "poetry",
        "pdm",
        "pipenv",
        "none",
    }
    assert config.get("database.alias") == "default"
    assert len(config.hosts) == 1


@pytest.mark.parametrize(
    ("manager", "expected"),
    [
        ("uv", "UV_PROJECT_ENVIRONMENT=/app/releases/r/.venv /usr/bin/uv run --no-sync python"),
        ("poetry", "POETRY_VIRTUALENVS_IN_PROJECT=true /usr/bin/poetry run python"),
        ("pdm", "PDM_VENV_IN_PROJECT=1 /usr/bin/pdm run python"),
        ("pipenv", "PIPENV_VENV_IN_PROJECT=1 /usr/bin/pipenv run python"),
    ],
)
def test_manage_prefix_uses_manager(
    monkeypatch: pytest.MonkeyPatch, manager: str, expected: str
) -> None:
    ctx = SimpleNamespace(config=SimpleNamespace(), paths=SimpleNamespace())
    monkeypatch.setattr(runtime, "detect_manager", lambda *args: manager)
    monkeypatch.setattr(runtime, "_manager_binary", lambda *args: f"/usr/bin/{manager}")
    monkeypatch.setattr(runtime, "venv_dir", lambda *args: "/app/releases/r/.venv")
    assert runtime.manage_prefix(ctx, "/app/releases/r") == expected


def test_pip_manage_prefix_uses_shared_python(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = SimpleNamespace(config=SimpleNamespace(), paths=SimpleNamespace())
    monkeypatch.setattr(runtime, "detect_manager", lambda *args: "pip")
    monkeypatch.setattr(runtime, "venv_python", lambda *args: "/app/venv/bin/python")
    assert runtime.manage_prefix(ctx, "/app/releases/r") == "/app/venv/bin/python"


def test_certificate_renewal_arguments(tmp_path: Path) -> None:
    config = DeployConfig(
        data={"certificates": {"renew_args": "--non-interactive --cert-name example"}},
        environment="test",
        path=tmp_path / "deploy.yaml",
    )
    ctx = SimpleNamespace(config=config)
    assert renewal_arguments(ctx) == [
        "renew",
        "--non-interactive",
        "--cert-name",
        "example",
    ]
    assert renewal_arguments(ctx, dry_run=True)[-1] == "--dry-run"
