# SPDX-License-Identifier: BSD-3-Clause
"""Move the ``Unreleased`` changelog entries under the current release version."""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from datetime import date
from pathlib import Path

UNRELEASED_RE = re.compile(r"^## \[Unreleased\]\s*$", re.MULTILINE)
SECTION_RE = re.compile(r"^## \[[^\]]+\]", re.MULTILINE)


def _read_project_version(pyproject: Path) -> str:
    """Read the version from ``pyproject.toml``.

    Args:
        pyproject: Path to the project's ``pyproject.toml``.

    Returns:
        The configured project version.

    Raises:
        ValueError: If the version is missing.
    """
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, dict) or not isinstance(project.get("version"), str):
        raise ValueError(f"Could not find project.version in {pyproject}")
    return str(project["version"])


def update_changelog(path: Path, version: str, release_date: str) -> bool:
    """Record ``Unreleased`` entries under ``version`` and add a fresh section.

    Args:
        path: Path to ``CHANGELOG.md``.
        version: Released version, without a leading ``v``.
        release_date: Release date in ``YYYY-MM-DD`` form.

    Returns:
        ``True`` when the file was updated, ``False`` when it was already current.

    Raises:
        ValueError: If the file structure is invalid or the version already exists
            while ``Unreleased`` still contains entries.
    """
    text = path.read_text(encoding="utf-8")
    match = UNRELEASED_RE.search(text)
    if match is None:
        raise ValueError(f"{path} is missing a '## [Unreleased]' section.")
    next_section = SECTION_RE.search(text, match.end())
    end = next_section.start() if next_section is not None else len(text)
    content = text[match.end() : end].strip("\n")
    version_heading = re.compile(rf"^## \[{re.escape(version)}\]", re.MULTILINE)
    if version_heading.search(text):
        if content.strip():
            raise ValueError(f"{path} already has a section for {version}; bump the version first.")
        return False
    if not content.strip():
        raise ValueError(
            f"{path} has no entries under '## [Unreleased]'; add changelog entries first."
        )
    before = text[: match.start()]
    after = text[next_section.start() :] if next_section is not None else ""
    updated = f"{before}## [Unreleased]\n\n## [{version}] - {release_date}\n\n{content}\n"
    if after:
        updated += f"\n{after.lstrip(chr(10))}"
    path.write_text(updated, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    """Run the changelog update command.

    Args:
        argv: Optional CLI arguments.

    Returns:
        Process exit status.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Version to release (defaults to pyproject.toml)")
    parser.add_argument(
        "--date", default=date.today().isoformat(), help="Release date (YYYY-MM-DD)"
    )
    parser.add_argument("--file", type=Path, default=Path("CHANGELOG.md"), help="Changelog path")
    args = parser.parse_args(argv)
    try:
        version = args.version or _read_project_version(Path("pyproject.toml"))
        changed = update_changelog(args.file, version, args.date)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if changed:
        print(f"Updated {args.file} for {version} ({args.date}).")
    else:
        print(f"{args.file} is already updated for {version}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
