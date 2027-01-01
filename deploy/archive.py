# SPDX-License-Identifier: BSD-3-Clause
"""Local source archiving with secret and build-artifact exclusions."""

from __future__ import annotations

import fnmatch
import os
import posixpath
import tarfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath

DEFAULT_EXCLUDES = (
    ".git",
    ".hg",
    ".svn",
    ".kilo",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".pyre",
    ".tox",
    ".nox",
    ".hypothesis",
    ".ipynb_checkpoints",
    ".vscode",
    ".idea",
    "node_modules",
    ".DS_Store",
    "*.py[cod]",
    "*.sqlite",
    "*.sqlite3",
    "*.db",
    ".coverage",
    ".coverage.*",
    "htmlcov",
    "dist",
    "build",
    "*.egg-info",
    ".env",
    ".env.*",
    ".envrc",
    ".secrets",
    ".aws",
    ".ssh",
    "deploy.local.yaml",
    "deploy.local.yml",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "id_rsa*",
    "id_ed25519*",
    "secrets.*",
    "media",
    "staticfiles",
    "backups",
)


def is_excluded(relative: PurePosixPath, patterns: tuple[str, ...] | list[str]) -> bool:
    """Return whether a relative path matches an exclusion pattern.

    Patterns containing ``/`` match against the full relative path; other patterns match
    individual path components, so ``__pycache__`` excludes it at any depth.

    Args:
        relative: Path relative to the project root.
        patterns: Glob patterns to test.

    Returns:
        ``True`` when the path should be excluded.
    """
    text = relative.as_posix()
    for pattern in patterns:
        if "/" in pattern:
            if fnmatch.fnmatch(text, pattern):
                return True
            continue
        if any(fnmatch.fnmatch(part, pattern) for part in relative.parts):
            return True
    return False


def _tar_filter(
    patterns: tuple[str, ...],
) -> Callable[[tarfile.TarInfo], tarfile.TarInfo | None]:
    """Build a ``tarfile`` filter that drops excluded members.

    Args:
        patterns: Glob patterns to exclude.

    Returns:
        A filter callable suitable for :meth:`tarfile.TarFile.add`.
    """

    def filter_func(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        """Return the member unchanged, or ``None`` to skip it.

        Args:
            info: Archive member metadata.

        Returns:
            The member or ``None`` when excluded.
        """
        relative = PurePosixPath(info.name)
        if relative.parts and is_excluded(relative, patterns):
            return None
        return info

    return filter_func


def create_source_archive(
    source: Path,
    destination: Path,
    extra_excludes: list[str] | tuple[str, ...] = (),
) -> Path:
    """Create a gzip-compressed tar archive of a project directory.

    Symlinked directories are archived as links and never followed. Excluded secrets
    (``.env``), virtualenvs, caches, local databases, and media are skipped.

    Args:
        source: Local project directory.
        destination: Local archive path to create.
        extra_excludes: Additional glob patterns from ``app.exclude``.

    Returns:
        The destination path.
    """
    patterns = (*DEFAULT_EXCLUDES, *extra_excludes)
    source = source.resolve()
    if not source.is_dir():
        raise ValueError(f"Source is not a directory: {source}")

    with tarfile.open(destination, "w:gz") as archive:
        for root, directories, files in os.walk(source, followlinks=False):
            root_path = Path(root)
            relative_root = PurePosixPath(root_path.relative_to(source).as_posix())

            kept_directories = []
            for directory in sorted(directories):
                relative = (
                    relative_root / directory if relative_root.parts else PurePosixPath(directory)
                )
                if is_excluded(relative, patterns):
                    continue
                full_path = root_path / directory
                if full_path.is_symlink():
                    archive.add(full_path, arcname=relative.as_posix(), recursive=False)
                    continue
                kept_directories.append(directory)
                archive.add(
                    full_path,
                    arcname=relative.as_posix(),
                    recursive=False,
                    filter=_tar_filter(patterns),
                )
            directories[:] = kept_directories

            for filename in sorted(files):
                relative = (
                    relative_root / filename if relative_root.parts else PurePosixPath(filename)
                )
                if is_excluded(relative, patterns):
                    continue
                archive.add(
                    root_path / filename,
                    arcname=relative.as_posix(),
                    recursive=False,
                    filter=_tar_filter(patterns),
                )
    return destination


def validate_tar_archive(archive_path: Path) -> None:
    """Reject archive members that could escape the extraction directory or create devices.

    Args:
        archive_path: Tar archive to inspect.

    Raises:
        ValueError: If the archive contains unsafe paths, links, or special files.
    """
    with tarfile.open(archive_path) as archive:
        for member in archive.getmembers():
            relative = PurePosixPath(member.name)
            if member.name.startswith("/") or ".." in relative.parts:
                raise ValueError(f"Archive member has an unsafe path: {member.name!r}")
            if member.ischr() or member.isblk() or member.isfifo():
                raise ValueError(f"Archive member is a special file: {member.name!r}")
            if member.issym():
                joined = posixpath.normpath(
                    posixpath.join(posixpath.dirname(member.name), member.linkname)
                )
                if member.linkname.startswith("/") or joined == ".." or joined.startswith("../"):
                    raise ValueError(f"Archive symlink escapes the project root: {member.name!r}")
            if member.islnk():
                joined = posixpath.normpath(member.linkname)
                if member.linkname.startswith("/") or joined == ".." or joined.startswith("../"):
                    raise ValueError(f"Archive hard link escapes the project root: {member.name!r}")
