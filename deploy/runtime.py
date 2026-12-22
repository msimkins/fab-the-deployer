# SPDX-License-Identifier: BSD-3-Clause
"""Python dependency manager detection, installation, and run prefixes."""

from __future__ import annotations

import posixpath

from .config import ConfigError
from .errors import DeployError
from .remote import (
    Context,
    command_exists,
    current_release,
    format_result_error,
    quote,
    remote_exists,
    require_file,
)

MANAGERS = {"auto", "pip", "uv", "poetry", "pdm", "pipenv", "none"}
LOCK_FILES = {
    "uv": ("uv.lock",),
    "poetry": ("poetry.lock",),
    "pdm": ("pdm.lock",),
    "pipenv": ("Pipfile.lock", "Pipfile"),
}


def choose_manager(configured: str, files: set[str]) -> str:
    """Select the dependency manager for a project.

    Args:
        configured: ``app.package_manager`` value (``auto`` or an explicit manager).
        files: Release-relative manifest and lock file names that exist.

    Returns:
        ``pip``, ``uv``, ``poetry``, ``pdm``, ``pipenv``, or ``none``.
    """
    configured = configured.strip().lower()
    if configured not in MANAGERS:
        raise ConfigError(
            f"Unknown app.package_manager {configured!r}; use auto, pip, uv, poetry, "
            "pdm, pipenv, or none."
        )
    if configured != "auto":
        return configured
    for manager in ("uv", "poetry", "pdm", "pipenv"):
        if any(name in files for name in LOCK_FILES[manager]):
            return manager
    if "requirements.txt" in files:
        return "pip"
    if "pyproject.toml" in files:
        return "uv"
    return "none"


def _cache(ctx: Context) -> dict[str, str]:
    """Return the per-connection cache of detected managers.

    Args:
        ctx: Host context.

    Returns:
        A mutable mapping of release path to manager name.
    """
    cache = getattr(ctx.connection, "_fab_the_deployer_manager_cache", None)
    if cache is None:
        cache = {}
        ctx.connection._fab_the_deployer_manager_cache = cache
    return cache


def _files_in_release(ctx: Context, release: str) -> set[str]:
    """Return which known manifest and lock files exist in a release.

    Args:
        ctx: Host context.
        release: Release directory to inspect.

    Returns:
        File names present at the release root.
    """
    candidates = {
        "uv.lock",
        "poetry.lock",
        "pdm.lock",
        "Pipfile",
        "Pipfile.lock",
        "pyproject.toml",
        "requirements.txt",
    }
    found: set[str] = set()
    for name in candidates:
        if remote_exists(ctx, posixpath.join(release, name)):
            found.add(name)
    return found


def detect_manager(ctx: Context, release: str | None = None) -> str:
    """Detect and cache the dependency manager for a release.

    Args:
        ctx: Host context.
        release: Release directory; defaults to the active release.

    Returns:
        The selected manager name.
    """
    release = release or current_release(ctx)
    if not release:
        raise DeployError("Cannot detect a Python manager without an active release.")
    cache = _cache(ctx)
    if release in cache:
        return cache[release]
    configured = str(ctx.config.get("app.package_manager", "auto"))
    manager = choose_manager(configured, _files_in_release(ctx, release))
    if manager == "none":
        requirements = ctx.config.get("app.requirements", "requirements.txt")
        if (
            requirements
            and requirements is not False
            and remote_exists(ctx, posixpath.join(release, str(requirements)))
        ):
            manager = "pip"
    cache[release] = manager
    return manager


def _manager_binary(ctx: Context, manager: str) -> str | None:
    """Return the remote path of a manager executable, verifying it exists.

    Args:
        ctx: Host context.
        manager: Manager name.

    Returns:
        The executable name or path, or ``None`` for pip and none.
    """
    if manager in {"pip", "none"}:
        return None
    configured = ctx.config.get("app.package_manager_path", None)
    binary = str(configured) if configured else manager
    if binary.startswith("~/"):
        binary = posixpath.join(ctx.paths.home, binary[2:])
    if not command_exists(ctx, binary):
        raise DeployError(
            f"The {manager} executable {binary!r} was not found on the server. Install it "
            "for the deploy user or set app.package_manager_path to its absolute path. "
            "Use app.package_manager: pip to install from requirements.txt instead."
        )
    return binary


def venv_dir(ctx: Context, release: str, manager: str | None = None) -> str:
    """Return the virtualenv directory for a release and manager.

    Args:
        ctx: Host context.
        release: Release directory.
        manager: Manager name; detected when omitted.

    Returns:
        The shared venv for pip/none, otherwise the release ``.venv``.
    """
    manager = manager or detect_manager(ctx, release)
    if manager in {"pip", "none"}:
        return ctx.paths.venv
    return posixpath.join(release, ".venv")


def venv_python(ctx: Context, release: str | None = None) -> str:
    """Return the Python executable inside the release environment.

    Args:
        ctx: Host context.
        release: Release directory; defaults to the active release.

    Returns:
        Absolute path to the environment Python.
    """
    release = release or current_release(ctx)
    if not release:
        raise DeployError("No active release; run `deploy` first.")
    manager = detect_manager(ctx, release)
    return posixpath.join(venv_dir(ctx, release, manager), "bin", "python")


def gunicorn_path(ctx: Context, release: str | None = None) -> str:
    """Return the gunicorn executable inside the release environment.

    Args:
        ctx: Host context.
        release: Release directory; defaults to the active release.

    Returns:
        Absolute path to the gunicorn executable.
    """
    release = release or current_release(ctx)
    if not release:
        raise DeployError("No active release; run `deploy` first.")
    manager = detect_manager(ctx, release)
    return posixpath.join(venv_dir(ctx, release, manager), "bin", "gunicorn")


def service_venv(ctx: Context) -> str:
    """Return the virtualenv path to embed in the systemd unit.

    Manager-based releases use the path through ``current`` so the unit stays valid
    across deploys and rollbacks.

    Args:
        ctx: Host context.

    Returns:
        Absolute virtualenv directory.
    """
    release = current_release(ctx)
    if not release:
        raise DeployError("No active release; run `deploy` first.")
    manager = detect_manager(ctx, release)
    if manager in {"pip", "none"}:
        return ctx.paths.venv
    return posixpath.join(ctx.paths.current, ".venv")


def service_gunicorn(ctx: Context) -> str:
    """Return the gunicorn path to embed in the systemd unit.

    Manager-based releases use the path through ``current`` so the unit stays valid
    across deploys and rollbacks.

    Args:
        ctx: Host context.

    Returns:
        Absolute gunicorn path.
    """
    return posixpath.join(service_venv(ctx), "bin", "gunicorn")


def manage_prefix(ctx: Context, release: str) -> str:
    """Return the command prefix that runs Python with the release environment.

    Args:
        ctx: Host context.
        release: Release directory.

    Returns:
        A quoted command prefix, optionally with manager environment variables.
    """
    manager = detect_manager(ctx, release)
    if manager in {"pip", "none"}:
        return quote(venv_python(ctx, release))
    binary = _manager_binary(ctx, manager)
    assert binary is not None
    environment = venv_dir(ctx, release, manager)
    if manager == "uv":
        return f"UV_PROJECT_ENVIRONMENT={quote(environment)} {quote(binary)} run --no-sync python"
    if manager == "poetry":
        return f"POETRY_VIRTUALENVS_IN_PROJECT=true {quote(binary)} run python"
    if manager == "pdm":
        return f"PDM_VENV_IN_PROJECT=1 {quote(binary)} run python"
    return f"PIPENV_VENV_IN_PROJECT=1 {quote(binary)} run python"


def _uv_command(ctx: Context, release: str, binary: str) -> str:
    """Build the ``uv sync`` command for a release.

    Args:
        ctx: Host context.
        release: Release directory.
        binary: Resolved uv executable path.

    Returns:
        The shell command to run.
    """
    include_dev = bool(ctx.config.get("app.include_dev_dependencies", False))
    environment = venv_dir(ctx, release, "uv")
    arguments = ["sync", "--no-install-project"]
    if remote_exists(ctx, posixpath.join(release, "uv.lock")):
        arguments.append("--frozen")
    if not include_dev:
        arguments.append("--no-dev")
    extras = ctx.config.get("app.extras", []) or []
    if not isinstance(extras, list):
        raise ConfigError("app.extras must be a list.")
    for extra in extras:
        arguments.extend(["--extra", str(extra)])
    args = " ".join(quote(argument) for argument in arguments)
    return (
        f"cd {quote(release)} && UV_PROJECT_ENVIRONMENT={quote(environment)} "
        f"UV_LINK_MODE=copy {quote(binary)} {args}"
    )


def _install_with_manager(ctx: Context, release: str, manager: str) -> None:
    """Install dependencies with uv, Poetry, PDM, or Pipenv.

    Args:
        ctx: Host context.
        release: Release directory.
        manager: Non-pip manager name.
    """
    binary = _manager_binary(ctx, manager)
    assert binary is not None
    include_dev = bool(ctx.config.get("app.include_dev_dependencies", False))
    if manager == "uv":
        command = _uv_command(ctx, release, binary)
    elif manager == "poetry":
        arguments = ["install", "--no-root", "--no-interaction"]
        if not include_dev:
            arguments.extend(["--only", "main"])
        command = (
            f"cd {quote(release)} && POETRY_VIRTUALENVS_IN_PROJECT=true "
            f"{quote(binary)} " + " ".join(quote(argument) for argument in arguments)
        )
    elif manager == "pdm":
        has_lock = remote_exists(ctx, posixpath.join(release, "pdm.lock"))
        arguments = ["sync" if has_lock else "install"]
        arguments.extend(["--no-self"])
        if not include_dev:
            arguments.append("--prod")
        command = f"cd {quote(release)} && PDM_VENV_IN_PROJECT=1 {quote(binary)} " + " ".join(
            quote(argument) for argument in arguments
        )
    else:
        has_lock = remote_exists(ctx, posixpath.join(release, "Pipfile.lock"))
        arguments = ["sync" if has_lock else "install", "--bare"]
        if include_dev:
            arguments.append("--dev")
        command = f"cd {quote(release)} && PIPENV_VENV_IN_PROJECT=1 {quote(binary)} " + " ".join(
            quote(argument) for argument in arguments
        )

    print(f"Installing dependencies with {manager}.")
    result = ctx.connection.run(command, hide=False, warn=True)
    if result.failed:
        raise DeployError(
            f"{manager} dependency installation failed:\n{format_result_error(result)}"
        )
    python = venv_python(ctx, release)
    if not remote_exists(ctx, python):
        raise DeployError(
            f"{manager} finished but no virtualenv Python exists at {python}. Check the "
            "manager configuration and project files."
        )


def _install_pip(ctx: Context, release: str) -> None:
    """Install requirements into the shared virtualenv with pip.

    Args:
        ctx: Host context.
        release: Release directory containing the requirements file.
    """
    configured = ctx.config.get("app.requirements", "requirements.txt")
    if configured is False or configured is None:
        print("No app.requirements configured; skipping pip install.")
        return
    requirements = str(configured)
    if requirements.startswith("/"):
        raise ConfigError("app.requirements must be relative to the project root.")
    path = posixpath.normpath(posixpath.join(release, requirements))
    if not remote_exists(ctx, path):
        raise DeployError(
            f"Requirements file not found in release: {requirements}. "
            "Set app.requirements or use app.package_manager."
        )
    require_file(ctx, ctx.paths.venv_python(), "The shared virtualenv is missing.")
    print(f"Installing Python dependencies from {requirements}.")
    command = (
        f"cd {quote(release)} && PIP_DISABLE_PIP_VERSION_CHECK=1 "
        f"{quote(ctx.paths.venv_python())} -m pip install --no-input "
        f"--disable-pip-version-check -r {quote(path)}"
    )
    result = ctx.connection.run(command, hide=False, warn=True)
    if result.failed:
        raise DeployError(f"Dependency installation failed:\n{format_result_error(result)}")


def install_dependencies(ctx: Context, release: str, *, enabled: bool = True) -> str:
    """Detect the manager and install the release's dependencies.

    Args:
        ctx: Host context.
        release: Release directory.
        enabled: When false, only report the detected manager.

    Returns:
        The detected manager name.
    """
    manager = detect_manager(ctx, release)
    print(f"Detected Python dependency manager: {manager}")
    if not enabled:
        print("Skipping dependency installation (--no-requirements).")
        return manager
    if manager == "none":
        print("No dependency manifest found; skipping installation.")
        return manager
    if manager == "pip":
        _install_pip(ctx, release)
    else:
        _install_with_manager(ctx, release, manager)
    return manager


def ensure_gunicorn(ctx: Context, release: str | None = None) -> None:
    """Install gunicorn into the release environment when it is missing.

    Args:
        ctx: Host context.
        release: Release directory; defaults to the active release.
    """
    release = release or current_release(ctx)
    if not release:
        raise DeployError("No active release; run `deploy` first.")
    target = gunicorn_path(ctx, release)
    if remote_exists(ctx, target):
        return
    manager = detect_manager(ctx, release)
    python = venv_python(ctx, release)
    require_file(
        ctx,
        python,
        "Install dependencies first (`deploy`), or install gunicorn into the app environment.",
    )
    requirement = str(ctx.config.get("service.gunicorn", "gunicorn>=22"))
    if manager == "uv":
        binary = _manager_binary(ctx, "uv")
        assert binary is not None
        command = (
            f"{quote(binary)} pip install --python {quote(python)} "
            f"--disable-pip-version-check {quote(requirement)}"
        )
    else:
        command = (
            f"{quote(python)} -m pip install --no-input --disable-pip-version-check "
            f"{quote(requirement)}"
        )
    print(f"Installing {requirement} into the application environment.")
    result = ctx.connection.run(command, hide=False, warn=True)
    if result.failed:
        raise DeployError(f"Could not install gunicorn:\n{format_result_error(result)}")
    require_file(ctx, target, "Gunicorn installation did not produce a gunicorn executable.")


def manager_summary(ctx: Context, release: str | None = None) -> str:
    """Return a human-readable manager and environment summary.

    Args:
        ctx: Host context.
        release: Release directory; defaults to the active release.

    Returns:
        Text such as ``uv (/home/deploy/apps/x/releases/.../.venv)``.
    """
    release = release or current_release(ctx)
    if not release:
        return "unknown (no active release)"
    manager = detect_manager(ctx, release)
    return f"{manager} ({venv_dir(ctx, release, manager)})"
