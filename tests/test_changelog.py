# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_changelog.py"


def test_update_changelog_moves_unreleased_entries(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- New feature.\n\n"
        "## [0.1.0] - 2026-01-01\n\n### Added\n\n- Initial release.\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--version",
            "0.2.0",
            "--date",
            "2026-12-22",
            "--file",
            str(changelog),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Updated" in result.stdout
    assert changelog.read_text(encoding="utf-8") == (
        "# Changelog\n\n## [Unreleased]\n\n## [0.2.0] - 2026-12-22\n\n"
        "### Added\n\n- New feature.\n\n## [0.1.0] - 2026-01-01\n\n"
        "### Added\n\n- Initial release.\n"
    )

    second = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--version",
            "0.2.0",
            "--date",
            "2026-12-22",
            "--file",
            str(changelog),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert second.returncode == 0
    assert "already updated" in second.stdout


def test_update_changelog_rejects_empty_unreleased(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Changelog\n\n## [Unreleased]\n\n## [0.1.0] - 2026-01-01\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--version", "0.2.0", "--file", str(changelog)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "no entries" in result.stderr


def test_update_changelog_rejects_existing_version_with_entries(tmp_path: Path) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Changelog\n\n## [Unreleased]\n\n- Pending.\n\n## [0.2.0] - 2026-01-01\n\n- Old.\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="bump the version"):
        spec = importlib.util.spec_from_file_location("update_changelog", SCRIPT)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.update_changelog(changelog, "0.2.0", "2026-12-22")
