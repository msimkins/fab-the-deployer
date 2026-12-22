# SPDX-License-Identifier: BSD-3-Clause
"""Generate starter Fabric and deployment configuration files."""

from __future__ import annotations

import argparse
import sys
from importlib.resources import files
from pathlib import Path

from .errors import DeployError

TEMPLATE_FILES = ("fabfile.py", "deploy.yaml")


def create_project_files(
    directory: Path | None = None, *, force: bool = False
) -> tuple[list[Path], list[Path]]:
    """Create starter files from templates bundled with the installed package.

    Args:
        directory: Destination directory, defaulting to the current working directory.
        force: Replace existing regular files.

    Returns:
        The paths created or replaced, and the existing paths preserved.

    Raises:
        DeployError: If the destination or a packaged template cannot be used.
    """
    target = (directory or Path.cwd()).expanduser().resolve()
    if not target.is_dir():
        raise DeployError(f"Destination is not a directory: {target}")

    template_directory = files("deploy").joinpath("templates")
    created: list[Path] = []
    preserved: list[Path] = []
    pending: list[tuple[Path, bytes]] = []
    for name in TEMPLATE_FILES:
        destination = target / name
        if destination.is_symlink():
            raise DeployError(f"Refusing to write through symbolic link: {destination}")
        if destination.exists() and not force:
            preserved.append(destination)
            continue
        if destination.exists() and not destination.is_file():
            raise DeployError(f"Destination exists but is not a regular file: {destination}")
        try:
            content = template_directory.joinpath(name).read_bytes()
        except OSError as exc:
            raise DeployError(f"Could not read packaged template {name}: {exc}") from exc
        pending.append((destination, content))

    for destination, content in pending:
        try:
            if force:
                destination.write_bytes(content)
            else:
                with destination.open("xb") as output:
                    output.write(content)
        except FileExistsError:
            preserved.append(destination)
        except OSError as exc:
            raise DeployError(f"Could not create {destination}: {exc}") from exc
        else:
            created.append(destination)
    return created, preserved


def build_parser() -> argparse.ArgumentParser:
    """Build the bootstrap command argument parser."""
    parser = argparse.ArgumentParser(
        prog="fabinit",
        description="Create fabfile.py and deploy.yaml from the installed package templates.",
    )
    parser.add_argument(
        "directory",
        nargs="?",
        type=Path,
        default=Path.cwd(),
        help="Destination directory (default: current directory).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace existing regular fabfile.py and deploy.yaml files.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Generate starter files and report the outcome.

    Args:
        argv: Arguments excluding the program name; defaults to ``sys.argv[1:]``.

    Returns:
        A process exit code.
    """
    args = build_parser().parse_args(argv)
    try:
        created, preserved = create_project_files(args.directory, force=args.force)
    except DeployError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for path in created:
        print(f"Created {path}")
    for path in preserved:
        print(f"Preserved existing {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
