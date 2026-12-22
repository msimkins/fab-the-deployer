# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import pytest

from deploy.bootstrap import create_project_files
from deploy.errors import DeployError


def test_create_project_files_from_installed_templates(tmp_path: Path) -> None:
    created, preserved = create_project_files(tmp_path)

    assert [path.name for path in created] == ["fabfile.py", "deploy.yaml"]
    assert preserved == []
    for name in ("fabfile.py", "deploy.yaml"):
        expected = files("deploy").joinpath("templates", name).read_bytes()
        assert (tmp_path / name).read_bytes() == expected


def test_packaged_templates_match_repository_starters() -> None:
    root = Path(__file__).resolve().parents[1]

    assert (
        files("deploy").joinpath("templates", "fabfile.py").read_bytes()
        == (root / "fabfile.py").read_bytes()
    )
    assert (
        files("deploy").joinpath("templates", "deploy.yaml").read_bytes()
        == (root / "deploy.example.yaml").read_bytes()
    )


def test_create_project_files_preserves_existing_file(tmp_path: Path) -> None:
    fabfile = tmp_path / "fabfile.py"
    fabfile.write_text("# existing project fabfile\n", encoding="utf-8")

    created, preserved = create_project_files(tmp_path)

    assert [path.name for path in created] == ["deploy.yaml"]
    assert preserved == [fabfile]
    assert fabfile.read_text(encoding="utf-8") == "# existing project fabfile\n"


def test_create_project_files_force_replaces_existing_files(tmp_path: Path) -> None:
    fabfile = tmp_path / "fabfile.py"
    fabfile.write_text("# existing project fabfile\n", encoding="utf-8")

    created, preserved = create_project_files(tmp_path, force=True)

    assert [path.name for path in created] == ["fabfile.py", "deploy.yaml"]
    assert preserved == []
    assert fabfile.read_bytes() == files("deploy").joinpath("templates", "fabfile.py").read_bytes()


def test_create_project_files_requires_existing_directory(tmp_path: Path) -> None:
    with pytest.raises(DeployError, match="not a directory"):
        create_project_files(tmp_path / "missing")
