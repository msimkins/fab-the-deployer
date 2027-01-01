# SPDX-License-Identifier: BSD-3-Clause
"""Install the Fabric deployment tool into another project directory."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import DeployError

SOURCE_ROOT = Path(__file__).resolve().parent.parent
TOOL_DIRECTORY = ".deploy"
RUNTIME_DEPENDENCIES = (
    "fabric>=3.2,<4",
    "jinja2>=3.1,<4",
    "pyyaml>=6.0,<7",
)
WRAPPER_TEMPLATE = """#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
export PYTHONPATH="$root/.deploy${PYTHONPATH:+:$PYTHONPATH}"
exec uv run --project "$root/.deploy" fab -r "$root/.deploy" "$@"
"""
TOOL_GITIGNORE = """__pycache__/
*.py[cod]
.venv/
"""
DEPENDENCY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass
class InstallResult:
    """Outcome of an installation run.

    Attributes:
        target: Absolute target project directory.
        tool_directory: Absolute path of the installed ``.deploy`` directory.
        wrapper: Absolute path of the generated ``bin/deploy`` wrapper.
        dependencies: Runtime dependencies declared for the tool environment.
        added_dependencies: Dependencies appended to the generated manifest.
        installed_dependencies: Whether ``uv sync`` was executed.
    """

    target: Path
    tool_directory: Path
    wrapper: Path
    dependencies: list[str] = field(default_factory=list)
    added_dependencies: list[str] = field(default_factory=list)
    installed_dependencies: bool = False


def _dependency_name(specification: str) -> str:
    """Return the normalized distribution name from a dependency specification.

    Args:
        specification: PEP 508-style requirement, such as ``fabric>=3.2,<4``.

    Returns:
        The lowercase normalized project name.
    """
    match = DEPENDENCY_NAME_RE.match(specification.strip())
    if not match:
        return ""
    return re.sub(r"[-_.]+", "-", match.group(0)).lower()


def _existing_dependencies(path: Path) -> list[str]:
    """Read dependency strings from a generated tool pyproject file.

    Args:
        path: Candidate ``pyproject.toml``.

    Returns:
        Declared dependency strings, or an empty list when the file is absent or invalid.
    """
    if not path.is_file():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    dependencies = data.get("project", {}).get("dependencies", [])
    if not isinstance(dependencies, list):
        return []
    return [str(item) for item in dependencies]


def _merge_dependencies(existing: list[str]) -> tuple[list[str], list[str]]:
    """Add missing runtime dependencies without duplicating existing ones.

    Args:
        existing: Dependency strings already declared in the tool manifest.

    Returns:
        A ``(merged, added)`` tuple.
    """
    names = {_dependency_name(specification) for specification in existing}
    merged = list(existing)
    added: list[str] = []
    for dependency in RUNTIME_DEPENDENCIES:
        name = _dependency_name(dependency)
        if name and name not in names:
            merged.append(dependency)
            added.append(dependency)
            names.add(name)
    return merged, added


def _write_tool_pyproject(tool_directory: Path) -> tuple[list[str], list[str]]:
    """Create or update the tool's pyproject with all required dependencies.

    Args:
        tool_directory: Installed ``.deploy`` directory.

    Returns:
        A ``(dependencies, added_dependencies)`` tuple.
    """
    pyproject = tool_directory / "pyproject.toml"
    dependencies, added = _merge_dependencies(_existing_dependencies(pyproject))
    lines = [
        "[project]",
        'name = "fab-the-deployer"',
        'version = "0.1.0"',
        'requires-python = ">=3.11"',
        "dependencies = [",
        *[f"  {json.dumps(dependency)}," for dependency in dependencies],
        "]",
        "",
        "[tool.uv]",
        "package = false",
        "",
    ]
    pyproject.write_text("\n".join(lines), encoding="utf-8")
    return dependencies, added


def _validate_target(target: Path) -> Path:
    """Resolve and validate the target project directory.

    Args:
        target: User-supplied target path.

    Returns:
        The absolute target directory.

    Raises:
        DeployError: If the target is missing, not a directory, or is the source tree.
    """
    resolved = target.expanduser().resolve()
    if not resolved.exists():
        raise DeployError(f"Target project directory does not exist: {resolved}")
    if not resolved.is_dir():
        raise DeployError(f"Target is not a directory: {resolved}")
    if resolved == SOURCE_ROOT:
        raise DeployError("Refusing to install the deployment tool into its own source tree.")
    return resolved


def _reject_symlink(path: Path, label: str) -> None:
    """Refuse to write through a symbolic link.

    Args:
        path: Path that is about to be written.
        label: Human-readable role of the path for the error message.

    Raises:
        DeployError: If ``path`` is a symbolic link.
    """
    if path.is_symlink():
        raise DeployError(
            f"Refusing to write {label} through symbolic link: {path}. "
            "Remove the symlink and rerun the installer."
        )


def _check_conflicts(tool_directory: Path, wrapper: Path, force: bool) -> None:
    """Reject an install that would overwrite files without ``--force``.

    Existing symbolic links at any write target are always rejected so the installer
    cannot be tricked into modifying files outside the target project.

    Args:
        tool_directory: Installed ``.deploy`` directory.
        wrapper: Generated ``bin/deploy`` wrapper.
        force: Whether overwriting is permitted.
    """
    if wrapper.parent.exists() and not wrapper.parent.is_dir():
        raise DeployError(f"{wrapper.parent} exists but is not a directory.")
    if tool_directory.exists() and not tool_directory.is_dir():
        raise DeployError(f"{tool_directory} exists but is not a directory.")
    _reject_symlink(tool_directory, "the tool directory")
    _reject_symlink(tool_directory / "deploy", "the deployment package")
    _reject_symlink(tool_directory / "fabfile.py", "the Fabric entrypoint")
    _reject_symlink(tool_directory / "pyproject.toml", "the tool manifest")
    _reject_symlink(tool_directory / ".gitignore", "the tool gitignore")
    _reject_symlink(wrapper.parent, "the wrapper directory")
    _reject_symlink(wrapper, "the wrapper")
    if force:
        return
    existing_tool = tool_directory / "deploy"
    existing_fabfile = tool_directory / "fabfile.py"
    if existing_tool.exists() or existing_fabfile.exists():
        raise DeployError(
            f"{tool_directory} already contains deployment scripts. "
            "Rerun with --force to update them; the tool virtualenv is preserved."
        )
    if wrapper.exists() and (
        not wrapper.is_file() or wrapper.read_text(encoding="utf-8") != WRAPPER_TEMPLATE
    ):
        raise DeployError(
            f"{wrapper} already exists and was not created by this installer. "
            "Use --force to replace it."
        )


def _copy_scripts(tool_directory: Path, force: bool) -> None:
    """Copy the deployment package and Fabric entrypoint into the tool directory.

    Args:
        tool_directory: Installed ``.deploy`` directory.
        force: Remove previous copies before writing.
    """
    destination = tool_directory / "deploy"
    if destination.exists():
        if not force:
            raise DeployError(f"{destination} already exists; rerun with --force.")
        shutil.rmtree(destination)
    shutil.copytree(
        SOURCE_ROOT / "deploy",
        destination,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    shutil.copy2(SOURCE_ROOT / "fabfile.py", tool_directory / "fabfile.py")


def _write_wrapper(wrapper: Path) -> None:
    """Install the executable ``bin/deploy`` wrapper.

    Args:
        wrapper: Destination wrapper path.
    """
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(WRAPPER_TEMPLATE, encoding="utf-8")
    wrapper.chmod(0o755)


def _install_dependencies(tool_directory: Path) -> None:
    """Install tool dependencies with ``uv sync``.

    Args:
        tool_directory: Installed ``.deploy`` directory.
    """
    uv = shutil.which("uv")
    if not uv:
        raise DeployError("uv was not found on PATH. Install uv first or rerun with --no-deps.")
    result = subprocess.run(
        [uv, "sync", "--project", str(tool_directory)],
        check=False,
    )
    if result.returncode != 0:
        raise DeployError(
            "uv sync failed for the installed tool. Fix the error above, or rerun the "
            "installer with --no-deps and install dependencies manually."
        )


def _dry_run_report(
    tool_directory: Path,
    wrapper: Path,
    dependencies: list[str],
    added: list[str],
    *,
    install_deps: bool,
) -> None:
    """Print the actions a dry run would take.

    Args:
        tool_directory: Planned ``.deploy`` directory.
        wrapper: Planned wrapper path.
        dependencies: Dependencies that would be declared.
        added: Dependencies that would be newly added.
        install_deps: Whether dependencies would be synchronized.
    """
    print(f"Would install deployment scripts into {tool_directory}")
    print(f"Would install wrapper {wrapper}")
    print("Tool dependencies:")
    for dependency in dependencies:
        marker = " (new)" if dependency in added else ""
        print(f"  {dependency}{marker}")
    if install_deps:
        print(f"Would run: uv sync --project {tool_directory}")


def _print_next_steps(target: Path) -> None:
    """Print post-install usage instructions.

    Args:
        target: Target project directory.
    """
    print("Next steps:")
    print(f"  cd {target}")
    print("  cp deploy.example.yaml deploy.yaml")
    print("  edit deploy.yaml for your application and hosts")
    print("  DEPLOY_ENV=production ./bin/deploy --list")
    print("  DEPLOY_ENV=production ./bin/deploy deploy")


def install_deployment(
    target: Path,
    *,
    force: bool = False,
    install_deps: bool = True,
    dry_run: bool = False,
) -> InstallResult:
    """Install deployment scripts, the uv tool environment, and a target wrapper.

    The target project's own dependency manifest is not modified; the tool uses an
    isolated ``.deploy`` uv environment so Fabric and Jinja dependencies cannot conflict
    with the Django application.

    Args:
        target: Existing project directory to install into.
        force: Replace previously installed deployment scripts and wrapper.
        install_deps: Run ``uv sync`` to install missing tool dependencies.
        dry_run: Report planned actions without changing the filesystem.

    Returns:
        Details about the installation.

    Raises:
        DeployError: If the target, existing files, or dependency installation is invalid.
    """
    target = _validate_target(target)
    tool_directory = target / TOOL_DIRECTORY
    wrapper = target / "bin" / "deploy"
    example_config = target / "deploy.example.yaml"
    _check_conflicts(tool_directory, wrapper, force)
    _reject_symlink(example_config, "the example configuration")

    dependencies, added = _merge_dependencies(
        _existing_dependencies(tool_directory / "pyproject.toml")
    )
    if dry_run:
        _dry_run_report(
            tool_directory,
            wrapper,
            dependencies,
            added,
            install_deps=install_deps,
        )
        return InstallResult(
            target=target,
            tool_directory=tool_directory,
            wrapper=wrapper,
            dependencies=dependencies,
            added_dependencies=added,
            installed_dependencies=False,
        )

    tool_directory.mkdir(parents=True, exist_ok=True)
    _copy_scripts(tool_directory, force)
    dependencies, added = _write_tool_pyproject(tool_directory)
    gitignore = tool_directory / ".gitignore"
    if force or not gitignore.exists():
        gitignore.write_text(TOOL_GITIGNORE, encoding="utf-8")
    _write_wrapper(wrapper)
    if force or not example_config.exists():
        shutil.copy2(SOURCE_ROOT / "deploy.example.yaml", example_config)

    installed = False
    if install_deps:
        _install_dependencies(tool_directory)
        installed = True

    print(f"Installed deployment scripts in {tool_directory}.")
    if added:
        print("Added tool dependencies: " + ", ".join(added))
    else:
        print("All required tool dependencies were already declared.")
    if installed:
        print(f"Installed dependencies in {tool_directory / '.venv'}.")
    elif install_deps:
        print("No dependencies were installed.")
    else:
        print("Dependency installation skipped (--no-deps).")
    print(f"Created executable wrapper {wrapper}.")
    _print_next_steps(target)
    return InstallResult(
        target=target,
        tool_directory=tool_directory,
        wrapper=wrapper,
        dependencies=dependencies,
        added_dependencies=added,
        installed_dependencies=installed,
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the installer argument parser.

    Returns:
        A configured parser.
    """
    parser = argparse.ArgumentParser(
        prog="install.py",
        description=(
            "Copy fab-the-deployer into another project directory and install its isolated "
            "dependencies."
        ),
    )
    parser.add_argument("target", type=Path, help="Existing Django project directory.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace previously installed scripts and wrapper (the tool venv is kept).",
    )
    parser.add_argument(
        "--no-deps",
        action="store_true",
        help="Copy scripts without running uv sync.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned files and dependencies without changing anything.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the installer command-line interface.

    Args:
        argv: Arguments excluding the program name; defaults to ``sys.argv[1:]``.

    Returns:
        A process exit code.
    """
    args = build_parser().parse_args(argv)
    try:
        install_deployment(
            args.target,
            force=args.force,
            install_deps=not args.no_deps,
            dry_run=args.dry_run,
        )
    except DeployError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
