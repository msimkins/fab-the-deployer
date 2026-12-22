# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

import tarfile
from pathlib import Path, PurePosixPath

from deploy.archive import create_source_archive, is_excluded


def test_is_excluded_patterns() -> None:
    assert is_excluded(PurePosixPath(".git/config"), [".git"])
    assert is_excluded(PurePosixPath("app/__pycache__/x.pyc"), ["__pycache__"])
    assert is_excluded(PurePosixPath("db.sqlite3"), ["*.sqlite3"])
    assert not is_excluded(PurePosixPath("app/views.py"), ["*.sqlite3", ".git"])


def test_default_excludes_skip_development_artifacts(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "manage.py").write_text("#!/usr/bin/env python\n", encoding="utf-8")
    for directory in (".vscode", ".idea", ".mypy_cache", ".ruff_cache", ".kilo", "dist", "build"):
        (project / directory).mkdir()
        (project / directory / "artifact").write_text("", encoding="utf-8")
    (project / "db.sqlite3").write_text("", encoding="utf-8")
    (project / "db.sqlite").write_text("", encoding="utf-8")
    (project / ".coverage").write_text("", encoding="utf-8")
    (project / "keep.txt").write_text("keep\n", encoding="utf-8")

    destination = tmp_path / "release.tar.gz"
    create_source_archive(project, destination)
    with tarfile.open(destination) as archive:
        names = set(archive.getnames())

    assert "manage.py" in names
    assert "keep.txt" in names
    for directory in (".vscode", ".idea", ".mypy_cache", ".ruff_cache", ".kilo", "dist", "build"):
        assert not any(name.startswith(f"{directory}/") for name in names)
    assert "db.sqlite3" not in names
    assert "db.sqlite" not in names
    assert ".coverage" not in names


def test_extra_excludes_are_configurable(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "keep.txt").write_text("keep\n", encoding="utf-8")
    (project / "notes.tar.gz").write_text("", encoding="utf-8")

    destination = tmp_path / "release.tar.gz"
    create_source_archive(project, destination, extra_excludes=["*.tar.gz"])
    with tarfile.open(destination) as archive:
        names = set(archive.getnames())

    assert "keep.txt" in names
    assert "notes.tar.gz" not in names


def test_archive_excludes_virtualenvs_and_secrets(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "manage.py").write_text("#!/usr/bin/env python\n", encoding="utf-8")
    (project / "config" / "settings.py").write_text("DEBUG = False\n", encoding="utf-8")
    (project / "requirements.txt").write_text("Django>=5\n", encoding="utf-8")
    (project / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (project / "db.sqlite3").write_text("", encoding="utf-8")
    (project / ".git").mkdir()
    (project / ".git" / "config").write_text("", encoding="utf-8")
    (project / ".venv").mkdir()
    (project / ".venv" / "pyvenv.cfg").write_text("", encoding="utf-8")
    (project / "__pycache__").mkdir()
    (project / "__pycache__" / "module.pyc").write_text("", encoding="utf-8")
    (project / "media").mkdir()
    (project / "media" / "upload.txt").write_text("", encoding="utf-8")
    (project / "keep.txt").write_text("keep\n", encoding="utf-8")

    destination = tmp_path / "release.tar.gz"
    create_source_archive(project, destination)
    with tarfile.open(destination) as archive:
        names = set(archive.getnames())

    assert "manage.py" in names
    assert "config/settings.py" in names
    assert "requirements.txt" in names
    assert "keep.txt" in names
    assert ".env" not in names
    assert "db.sqlite3" not in names
    assert ".git/config" not in names
    assert ".venv/pyvenv.cfg" not in names
    assert "__pycache__/module.pyc" not in names
    assert "media/upload.txt" not in names
