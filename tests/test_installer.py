# SPDX-License-Identifier: BSD-3-Clause
"""Tests for installing the deployment tool into another project."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from deploy.errors import DeployError
from deploy.installer import (
    RUNTIME_DEPENDENCIES,
    WRAPPER_TEMPLATE,
    install_deployment,
)


def test_install_copies_scripts_and_wrapper(tmp_path: Path) -> None:
    target = tmp_path / "project"
    target.mkdir()
    result = install_deployment(target, install_deps=False)

    assert result.tool_directory == target / ".deploy"
    assert (target / ".deploy" / "fabfile.py").is_file()
    assert (target / ".deploy" / "deploy" / "installer.py").is_file()
    assert (target / ".deploy" / "deploy" / "templates" / "nginx.conf.j2").is_file()
    assert (target / "deploy.example.yaml").is_file()
    assert result.wrapper.is_file()
    assert result.wrapper.read_text(encoding="utf-8") == WRAPPER_TEMPLATE
    assert stat.S_IMODE(result.wrapper.stat().st_mode) == 0o755
    pyproject = (target / ".deploy" / "pyproject.toml").read_text(encoding="utf-8")
    for dependency in RUNTIME_DEPENDENCIES:
        assert dependency in pyproject


def test_install_merges_existing_dependencies(tmp_path: Path) -> None:
    target = tmp_path / "project"
    target.mkdir()
    tool = target / ".deploy"
    tool.mkdir()
    (tool / "pyproject.toml").write_text(
        '[project]\nname = "custom"\nversion = "1.0"\ndependencies = ["Fabric>=3.2", "rich>=13"]\n',
        encoding="utf-8",
    )

    result = install_deployment(target, install_deps=False)
    pyproject = (tool / "pyproject.toml").read_text(encoding="utf-8")

    assert "rich>=13" in pyproject
    assert '"Fabric>=3.2"' in pyproject
    assert '"fabric>=3.2,<4"' not in pyproject
    assert sorted(result.added_dependencies) == sorted(["jinja2>=3.1,<4", "pyyaml>=6.0,<7"])


def test_install_refuses_to_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "project"
    target.mkdir()
    install_deployment(target, install_deps=False)

    with pytest.raises(DeployError, match="--force"):
        install_deployment(target, install_deps=False)


def test_force_updates_scripts_and_preserves_environment(tmp_path: Path) -> None:
    target = tmp_path / "project"
    target.mkdir()
    install_deployment(target, install_deps=False)
    marker = target / ".deploy" / ".venv" / "marker"
    marker.parent.mkdir()
    marker.write_text("keep", encoding="utf-8")

    install_deployment(target, force=True, install_deps=False)

    assert marker.read_text(encoding="utf-8") == "keep"


def test_dry_run_does_not_write(tmp_path: Path) -> None:
    target = tmp_path / "project"
    target.mkdir()

    install_deployment(target, install_deps=False, dry_run=True)

    assert not (target / ".deploy").exists()
    assert not (target / "bin").exists()
    assert not (target / "deploy.example.yaml").exists()


def test_missing_target_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(DeployError, match="does not exist"):
        install_deployment(tmp_path / "missing", install_deps=False)


def test_installer_refuses_symlink_destinations(tmp_path: Path) -> None:
    target = tmp_path / "project"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / ".deploy").symlink_to(outside, target_is_directory=True)

    with pytest.raises(DeployError, match="symbolic link"):
        install_deployment(target, install_deps=False)


def test_installer_refuses_symlink_wrapper(tmp_path: Path) -> None:
    target = tmp_path / "project"
    target.mkdir()
    (target / "bin").mkdir()
    outside = tmp_path / "outside"
    outside.write_text("keep", encoding="utf-8")
    (target / "bin" / "deploy").symlink_to(outside)

    with pytest.raises(DeployError, match="symbolic link"):
        install_deployment(target, install_deps=False)
    assert outside.read_text(encoding="utf-8") == "keep"
