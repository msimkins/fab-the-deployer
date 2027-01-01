# SPDX-License-Identifier: BSD-3-Clause
"""Release lifecycle tasks: setup, deploy, releases, rollback, and diagnostics."""

from __future__ import annotations

import os
import posixpath
import re
import shlex
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from . import runtime
from .archive import create_source_archive, validate_tar_archive
from .config import ConfigError
from .db import database_config
from .django import ensure_env, run_manage
from .errors import DeployError
from .health import healthcheck
from .remote import (
    Context,
    atomic_symlink,
    command_exists,
    current_release,
    ensure_layout,
    format_result_error,
    load_context,
    quote,
    remote_exists,
    remove_remote,
    require_current_release,
    require_file,
)
from .security import collect_security_findings, report_security_findings
from .service import install_service, restart_service, service_is_active, unit_path
from .tasking import deployment_task

RELEASE_RE = re.compile(r"^[0-9]{8}-[0-9]{6}(-[0-9]+)?$")
MINIMUM_PYTHON = (3, 10)
MINIMUM_DJANGO_MAJOR = 5
PROBE = f"import sys; raise SystemExit(0 if sys.version_info >= {MINIMUM_PYTHON} else 1)"


def _check_python(ctx: Context) -> str:
    """Verify the remote Python version meets the Django 5 minimum.

    Args:
        ctx: Host context.

    Returns:
        The remote Python version string.
    """
    python = str(ctx.config.get("app.python", "python3"))
    if not command_exists(ctx, python):
        raise DeployError(f"Remote Python interpreter {python!r} was not found. Set app.python.")
    probe = 'import sys; print("%d.%d.%d" % sys.version_info[:3])'
    result = ctx.connection.run(f"{quote(python)} -c {quote(probe)}", hide=True)
    version_text = result.stdout.strip()
    parts = tuple(int(part) for part in version_text.split(".") if part.isdigit())
    if parts < MINIMUM_PYTHON:
        minimum = ".".join(str(part) for part in MINIMUM_PYTHON)
        raise DeployError(
            f"Django 5 requires Python {minimum} or newer; remote has {version_text}."
        )
    return version_text


def ensure_venv(ctx: Context, *, upgrade: bool = False) -> None:
    """Create or validate the shared virtualenv used by pip deployments.

    Args:
        ctx: Host context.
        upgrade: Also upgrade pip, setuptools, and wheel in an existing virtualenv.
    """
    python = str(ctx.config.get("app.python", "python3"))
    if remote_exists(ctx, ctx.paths.venv_python()):
        at_least = ctx.connection.run(
            f"{quote(ctx.paths.venv_python())} -c {quote(PROBE)}",
            hide=True,
            warn=True,
        )
        if not at_least.ok:
            raise DeployError(
                f"The existing virtualenv at {ctx.paths.venv} uses Python < 3.10. "
                "Remove it and rerun deploy."
            )
        if upgrade:
            _upgrade_pip(ctx)
        return

    version = _check_python(ctx)
    print(f"Creating virtualenv at {ctx.paths.venv} (Python {version}).")
    result = ctx.connection.run(
        f"{quote(python)} -m venv {quote(ctx.paths.venv)}", hide=True, warn=True
    )
    if result.failed:
        raise DeployError(
            "Could not create the virtualenv. Install the venv module on the server "
            "(for Debian/Ubuntu: sudo apt install python3-venv).\n"
            f"{format_result_error(result)}"
        )
    _upgrade_pip(ctx)


def _upgrade_pip(ctx: Context) -> None:
    """Upgrade the packaging tools inside the shared virtualenv.

    Args:
        ctx: Host context.
    """
    print("Upgrading pip, setuptools, and wheel in the virtualenv.")
    result = ctx.connection.run(
        f"{quote(ctx.paths.venv_python())} -m pip install --upgrade "
        "--disable-pip-version-check --no-input pip setuptools wheel",
        hide=True,
        warn=True,
    )
    if result.failed:
        raise DeployError(f"Could not upgrade pip:\n{format_result_error(result)}")


def _resolve_source(ctx: Context, override: str) -> Path:
    """Resolve and validate the local project directory or source archive.

    Args:
        ctx: Host context.
        override: ``--source`` value from the command line, if any.

    Returns:
        The resolved local source path.
    """
    if override:
        source = Path(override).expanduser().resolve()
    else:
        configured = str(ctx.config.require("app.source"))
        source = ctx.config.local_path(configured)
    if not source.exists():
        raise DeployError(f"Local application source does not exist: {source}")
    if not source.is_dir() and not source.is_file():
        raise DeployError(f"Local application source is not a file or directory: {source}")
    if source.is_file():
        if not tarfile.is_tarfile(source):
            raise DeployError(f"Source archive is not a readable tar file: {source}")
        try:
            validate_tar_archive(source)
        except (OSError, ValueError, tarfile.TarError) as exc:
            raise DeployError(f"Source archive failed safety validation: {exc}") from exc
    return source


def _build_local_archive(ctx: Context, source: Path) -> tuple[Path, Path | None]:
    """Archive a project directory, or pass through an existing archive.

    Args:
        ctx: Host context.
        source: Local source directory or tar archive.

    Returns:
        A ``(archive, temporary)`` tuple; ``temporary`` is the file to delete afterwards.
    """
    if not source.is_dir():
        return source, None
    extra = ctx.config.get("app.exclude", [])
    if extra is None:
        extra = []
    if not isinstance(extra, list):
        raise ConfigError("'app.exclude' must be a list of glob patterns.")
    descriptor, temporary_path = tempfile.mkstemp(prefix="fab-the-deployer-", suffix=".tar.gz")
    os.close(descriptor)
    target = Path(temporary_path)
    try:
        create_source_archive(source, target, extra)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    print(f"Built source archive from {source} ({target.stat().st_size // 1024} KiB).")
    return target, target


def _release_name(ctx: Context) -> str:
    """Generate a unique UTC timestamp release name.

    Args:
        ctx: Host context.

    Returns:
        A release directory name that does not collide with existing paths.
    """
    base = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    name = base
    suffix = 2
    while remote_exists(ctx, ctx.paths.release(name)) or remote_exists(
        ctx, ctx.paths.staging_release(name)
    ):
        name = f"{base}-{suffix}"
        suffix += 1
    return name


def _upload_and_extract(ctx: Context, archive: Path, name: str) -> str:
    """Upload an archive and extract it into a staging directory.

    Args:
        ctx: Host context.
        archive: Local archive to upload.
        name: Release name used for staging and the remote archive.

    Returns:
        The staging directory path.

    Raises:
        DeployError: If extraction fails or the archive has no manage.py at its root.
    """
    c = ctx.connection
    staging = ctx.paths.staging_release(name)
    remote_archive = posixpath.join(ctx.paths.tmp, f"{name}.tar.gz")
    c.put(local=str(archive), remote=remote_archive)
    c.run(f"rm -rf -- {quote(staging)} && mkdir -p {quote(staging)}", hide=True)
    try:
        result = c.run(
            f"tar --no-same-owner --no-same-permissions -xf {quote(remote_archive)} "
            f"-C {quote(staging)}",
            hide=True,
            warn=True,
        )
        if result.failed:
            raise DeployError(
                f"Could not extract the release archive:\n{format_result_error(result)}"
            )
        manage_py = ctx.paths.manage_py(staging, ctx.config)
        if not remote_exists(ctx, manage_py):
            configured_manage = ctx.config.get("app.manage_py", "manage.py")
            raise DeployError(
                f"The release archive does not contain {configured_manage} at its root. "
                "Archive the Django project directory itself, not its parent."
            )
        return staging
    except Exception:
        c.run(f"rm -rf -- {quote(staging)}", hide=True, warn=True)
        raise
    finally:
        c.run(f"rm -f -- {quote(remote_archive)}", hide=True, warn=True)


def _check_django(ctx: Context, release: str) -> None:
    """Verify Django 5+ is installed in the release environment.

    Args:
        ctx: Host context.
        release: Release directory to inspect.
    """
    python = runtime.venv_python(ctx, release)
    require_file(ctx, python, "Install dependencies before checking Django.")
    result = ctx.connection.run(
        f"{quote(python)} -c {quote('import django; print(django.get_version())')}",
        hide=True,
        warn=True,
    )
    if result.failed:
        raise DeployError(
            "Django is not installed in the application environment. Add Django 5+ to the "
            f"project dependencies.\n{format_result_error(result)}"
        )
    version = result.stdout.strip()
    try:
        major = int(version.split(".", 1)[0])
    except ValueError as exc:
        raise DeployError(f"Could not parse the installed Django version: {version!r}") from exc
    if major < MINIMUM_DJANGO_MAJOR:
        raise DeployError(
            f"Django {version} is installed, but this deployment requires Django 5 or newer."
        )
    print(f"Using Django {version}.")


def _run_checks(ctx: Context, release: str) -> None:
    """Run Django's system checks in a release.

    Args:
        ctx: Host context.
        release: Release directory to check.
    """
    print("Running Django system checks.")
    result = run_manage(ctx, ["check"], release=release, warn=True)
    if result.failed:
        raise DeployError(f"Django system checks failed:\n{format_result_error(result)}")


def _collect_static(ctx: Context, release: str) -> None:
    """Run collectstatic in a release unless disabled by configuration.

    Args:
        ctx: Host context.
        release: Release directory to collect from.
    """
    if not bool(ctx.config.get("app.collectstatic", True)):
        print("Skipping collectstatic (app.collectstatic is false).")
        return
    print("Collecting static files.")
    args = ["collectstatic", "--noinput"]
    if bool(ctx.config.get("app.collectstatic_clear", False)):
        args.append("--clear")
    result = run_manage(ctx, args, release=release, warn=True)
    if result.failed:
        raise DeployError(
            "collectstatic failed. Ensure STATIC_ROOT is configured and writable.\n"
            f"{format_result_error(result)}"
        )


def _run_asset_commands(ctx: Context, release: str) -> None:
    """Run configured ``manage.py`` asset commands in a release.

    Commands come from ``app.asset_commands`` and run in order after static files
    have been collected.

    Args:
        ctx: Host context.
        release: Release directory to run the commands in.
    """
    configured = ctx.config.get("app.asset_commands", [])
    if configured is None:
        configured = []
    if isinstance(configured, str):
        configured = [configured]
    if not isinstance(configured, list) or not all(
        isinstance(command, str) for command in configured
    ):
        raise ConfigError("'app.asset_commands' must be a list of manage.py commands.")
    for raw_command in configured:
        args = shlex.split(raw_command)
        if not args:
            continue
        print(f"Running asset command: {raw_command}")
        result = run_manage(ctx, args, release=release, warn=True)
        if result.failed:
            raise DeployError(
                f"Asset command {raw_command!r} failed:\n{format_result_error(result)}"
            )


def _list_releases(ctx: Context) -> list[str]:
    """List release directory names, newest first.

    Args:
        ctx: Host context.

    Returns:
        Timestamp-named release directories.
    """
    result = ctx.connection.run(
        f"find {quote(ctx.paths.releases)} -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'",
        hide=True,
        warn=True,
    )
    if not result.ok:
        return []
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return sorted((name for name in names if RELEASE_RE.match(name)), reverse=True)


def _prune_releases(ctx: Context, keep: int) -> None:
    """Delete old releases while always preserving the active one.

    Args:
        ctx: Host context.
        keep: Number of newest releases to retain; negative values disable pruning.
    """
    if keep < 0:
        return
    releases = _list_releases(ctx)
    active = _active_release_name(ctx)
    protected = set(releases[:keep])
    if active:
        protected.add(active)
    removed = 0
    for name in releases:
        if name in protected:
            continue
        remove_remote(ctx, ctx.paths.release(name))
        print(f"Removed old release {name}")
        removed += 1
    if not removed:
        print(f"No releases pruned (keeping {len(protected)}).")


def _active_release_name(ctx: Context) -> str | None:
    """Return the directory name of the active release.

    Args:
        ctx: Host context.

    Returns:
        The release name, or ``None`` when no release is active.
    """
    if not remote_exists(ctx, ctx.paths.current):
        return None
    result = ctx.connection.run(f"readlink -f {quote(ctx.paths.current)}", hide=True, warn=True)
    if not result.ok or not result.stdout.strip():
        return None
    return posixpath.basename(result.stdout.strip())


def _keep_count(ctx: Context, keep: str | None) -> int:
    """Return the configured number of releases to keep.

    Args:
        ctx: Host context.
        keep: Optional command-line override.

    Returns:
        The release retention count.
    """
    return int(keep if keep is not None else ctx.config.get("releases.keep", 5))


def _print_deploy_plan(
    ctx: Context,
    source: Path,
    archive: Path,
    *,
    migrate: bool,
    keep: str | None,
    check_health: bool,
    requirements: bool,
) -> None:
    """Print what ``deploy --dry-run`` would do without contacting the server further.

    Args:
        ctx: Host context.
        source: Resolved local source path.
        archive: Built local archive path.
        migrate: Whether migrations would run.
        keep: Release retention override.
        check_health: Whether health checks would run.
        requirements: Whether dependencies would be installed.
    """
    keep_count = _keep_count(ctx, keep)
    print("Deploy dry run (no remote changes made):")
    print(f"  Host:                 {ctx.connection.host}")
    print(f"  Environment:          {ctx.config.environment}")
    print(f"  Base directory:       {ctx.paths.base}")
    print(f"  Current release:      {current_release(ctx) or 'none'}")
    print(f"  Source:               {source}")
    print(f"  Archive size:         {archive.stat().st_size // 1024} KiB")
    print(f"  Dependency manager:   {ctx.config.get('app.package_manager', 'auto')}")
    print(f"  Install requirements: {'yes' if requirements else 'no'}")
    print(f"  Migrate:              {'yes' if migrate else 'no'}")
    collectstatic = bool(ctx.config.get("app.collectstatic", True))
    print(f"  Collectstatic:        {'yes' if collectstatic else 'no'}")
    print(f"  Keep releases:        {keep_count}")
    print(f"  Health check:         {'yes' if check_health else 'no'}")
    env_state = "exists" if remote_exists(ctx, ctx.paths.env_file) else "missing"
    print(f"  Environment file:     {env_state}")


def _run_deploy_dry_run(
    ctx: Context,
    source: str,
    *,
    migrate: bool,
    keep: str | None,
    check_health: bool,
    requirements: bool,
) -> None:
    """Build the release archive locally and print the deploy plan.

    Args:
        ctx: Host context.
        source: ``--source`` override, if any.
        migrate: Whether migrations would run.
        keep: Release retention override.
        check_health: Whether health checks would run.
        requirements: Whether dependencies would be installed.
    """
    source_path = _resolve_source(ctx, source)
    archive, cleanup = _build_local_archive(ctx, source_path)
    try:
        _print_deploy_plan(
            ctx,
            source_path,
            archive,
            migrate=migrate,
            keep=keep,
            check_health=check_health,
            requirements=requirements,
        )
    finally:
        if cleanup is not None:
            cleanup.unlink(missing_ok=True)


@deployment_task
def deploy(
    c: Context,
    source: str = "",
    migrate: bool = True,
    keep: str | None = None,
    check_health: bool = True,
    requirements: bool = True,
    dry_run: bool = False,
) -> None:
    """Upload a release, install dependencies, migrate, activate, and restart the app."""
    ctx = load_context(c)
    if dry_run:
        _run_deploy_dry_run(
            ctx,
            source,
            migrate=migrate,
            keep=keep,
            check_health=check_health,
            requirements=requirements,
        )
        return
    ensure_layout(ctx)
    ensure_env(ctx)

    local_archive, cleanup = _build_local_archive(ctx, _resolve_source(ctx, source))
    name = _release_name(ctx)
    release = ctx.paths.release(name)
    activated = False
    released = False
    try:
        print(f"Deploying release {name} to {ctx.paths.base}.")
        staging = _upload_and_extract(ctx, local_archive, name)
        ctx.connection.run(f"mv {quote(staging)} {quote(release)}", hide=True)
        released = True

        manager = runtime.detect_manager(ctx, release)
        if manager in {"pip", "none"}:
            ensure_venv(ctx)
        runtime.install_dependencies(ctx, release, enabled=requirements)
        _check_django(ctx, release)
        _run_checks(ctx, release)
        if migrate:
            print("Applying database migrations.")
            result = run_manage(ctx, ["migrate", "--noinput"], release=release, warn=True)
            if result.failed:
                raise DeployError(f"Database migrations failed:\n{format_result_error(result)}")
        _collect_static(ctx, release)
        _run_asset_commands(ctx, release)

        atomic_symlink(ctx, posixpath.join("releases", name), ctx.paths.current)
        activated = True
        print(f"Activated release {name}.")

        install_service(ctx)
        restart_service(ctx)
        if check_health:
            healthcheck(ctx, required=True)

        _prune_releases(ctx, _keep_count(ctx, keep))
        print(f"Deployment complete: {release}")
    except Exception:
        if activated:
            print(
                f"Release {name} is active at {release}, but a later deployment step failed. "
                "Inspect the error and use `rollback` if necessary."
            )
        elif released:
            print(f"Release {name} was created at {release} but was not activated.")
        else:
            remove_remote(ctx, ctx.paths.staging_release(name))
        raise
    finally:
        if cleanup is not None:
            cleanup.unlink(missing_ok=True)


@deployment_task
def setup(c: Context) -> None:
    """Create the remote directory layout and shared environment file."""
    ctx = load_context(c)
    ensure_layout(ctx)
    ensure_env(ctx)
    print(f"Base directory: {ctx.paths.base}")
    print(f"Environment:    {ctx.paths.env_file}")
    print("The application environment is created by `deploy`.")


@deployment_task
def releases(c: Context) -> None:
    """List deployed releases, newest first."""
    ctx = load_context(c)
    names = _list_releases(ctx)
    active = _active_release_name(ctx)
    if not names:
        print("No releases deployed.")
        return
    for name in names:
        marker = "*" if name == active else " "
        print(f"{marker} {name}")


@deployment_task
def releases_prune(c: Context, keep: int = 5) -> None:
    """Delete old releases, always preserving the active release."""
    ctx = load_context(c)
    if int(keep) < 0:
        raise DeployError("--keep must be zero or greater.")
    _prune_releases(ctx, int(keep))


@deployment_task
def rollback(c: Context, release: str = "") -> None:
    """Activate a previous release and restart (does not reverse migrations/deps)."""
    ctx = load_context(c)
    names = _list_releases(ctx)
    if not names:
        raise DeployError("No releases are available to roll back to.")
    active = _active_release_name(ctx)
    if release:
        target = release
        if not RELEASE_RE.match(target):
            raise DeployError(f"Invalid release name: {target!r}")
    else:
        if active not in names:
            raise DeployError("The active release is unknown; specify --release.")
        index = names.index(active)
        if index + 1 >= len(names):
            raise DeployError("There is no older release to roll back to.")
        target = names[index + 1]

    target_path = ctx.paths.release(target)
    if not remote_exists(ctx, target_path):
        raise DeployError(f"Release does not exist: {target}")
    require_file(
        ctx,
        ctx.paths.manage_py(target_path, ctx.config),
        "Release is incomplete; choose another release.",
    )
    require_file(ctx, ctx.paths.env_file, "Run `env-init` or `deploy` first.")
    print(
        "Rolling back code only: database migrations and shared-venv dependencies are "
        "not reversed. Verify schema compatibility."
    )
    atomic_symlink(ctx, posixpath.join("releases", target), ctx.paths.current)
    print(f"Activated release {target}.")
    install_service(ctx)
    restart_service(ctx)
    healthcheck(ctx, required=False)


@deployment_task
def doctor(c: Context, security: bool = False) -> None:
    """Check the host, Python, layout, service, and database client prerequisites."""
    ctx = load_context(c)
    print(f"Host:        {ctx.connection.host}")
    print(f"Environment: {ctx.config.environment}")
    print(f"Base:        {ctx.paths.base}")
    print(f"Home:        {ctx.paths.home}")
    release = current_release(ctx)
    print(f"Current:     {_active_release_name(ctx) or 'none'}")
    print(f"Manager:     {runtime.manager_summary(ctx, release) if release else 'unknown'}")
    print(f"Env file:    {'yes' if remote_exists(ctx, ctx.paths.env_file) else 'no'}")
    if release:
        print(
            "Environment: "
            f"{'yes' if remote_exists(ctx, runtime.venv_python(ctx, release)) else 'no'} "
            f"({runtime.venv_python(ctx, release)})"
        )
    print(f"Unit:        {'yes' if remote_exists(ctx, unit_path(ctx)) else 'no'}")

    try:
        print(f"Python:      {_check_python(ctx)}")
    except DeployError as exc:
        print(f"Python:      ERROR: {exc}")
    for command in ("tar", "gzip", "mktemp", "readlink", "find"):
        status = "ok" if command_exists(ctx, command) else "MISSING"
        print(f"{command:<12} {status}")
    disk = ctx.connection.run(f"df -h {quote(ctx.paths.home)} | tail -n 1", hide=True, warn=True)
    if disk.ok:
        print(f"Disk:        {disk.stdout.strip()}")
    if remote_exists(ctx, ctx.paths.env_file) and _active_release_name(ctx):
        try:
            database, source = database_config(ctx)
            engine = str(database.get("ENGINE", "")).rsplit(".", 1)[-1]
            print(f"Database:    {engine} ({database.get('NAME')}) from {source}")
            clients = {
                "postgresql": ("pg_dump", "pg_restore", "psql"),
                "sqlite3": (),
                "mysql": ("mysqldump", "mysql"),
            }
            for binary in clients.get(engine, ()):
                status = "ok" if command_exists(ctx, binary) else "MISSING"
                print(f"{binary:<12} {status}")
        except Exception as exc:
            print(f"Database:    could not inspect ({exc})")
    print("Privileges:  deployment, manage.py, database, and service tasks use no sudo.")
    print("             sudo is used only to install/test/reload web server configs.")
    if security:
        print("")
        print("Security audit:")
        report_security_findings(collect_security_findings(ctx))


@deployment_task
def ssh(c: Context) -> None:
    """Open an interactive shell in the current release with its venv activated."""
    ctx = load_context(c)
    release = require_current_release(ctx)
    manager = runtime.detect_manager(ctx, release)
    venv = runtime.venv_dir(ctx, release, manager)
    activate = posixpath.join(venv, "bin", "activate")
    require_file(ctx, activate, "Install the application environment with `deploy` first.")
    require_file(
        ctx,
        ctx.paths.env_file,
        "Run `env-init` or `deploy` to create the environment file.",
    )
    print(f"Opening shell on {ctx.connection.host} in {ctx.paths.current} with {venv} activated.")
    command = (
        f"cd {quote(ctx.paths.current)} && "
        f"set -a && . {quote(ctx.paths.env_file)} && set +a && "
        f". {quote(activate)} && "
        "exec bash --norc --noprofile -i"
    )
    ctx.connection.run(command, pty=True, warn=True)
    print("Shell session ended.")


@deployment_task
def info(c: Context) -> None:
    """Show release, service, and database summary information."""
    ctx = load_context(c)
    names = _list_releases(ctx)
    active = _active_release_name(ctx)
    print(f"Environment:    {ctx.config.environment}")
    print(f"Base directory: {ctx.paths.base}")
    print(f"Current:        {active or 'none'}")
    release = current_release(ctx)
    print(f"Manager:        {runtime.manager_summary(ctx, release) if release else 'unknown'}")
    print(f"Releases:       {', '.join(names) if names else 'none'}")
    print(f"Service unit:   {unit_path(ctx)}")
    if remote_exists(ctx, ctx.paths.env_file):
        print("Environment:    configured (values hidden)")
    try:
        print(f"Service active: {'yes' if service_is_active(ctx) else 'no'}")
    except Exception as exc:
        print(f"Service active: unknown ({exc})")
