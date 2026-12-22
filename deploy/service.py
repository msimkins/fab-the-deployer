# SPDX-License-Identifier: BSD-3-Clause
"""Systemd user service and gunicorn process management."""

from __future__ import annotations

import posixpath
import time
from typing import Any

from fabric.runners import Result

from . import runtime
from .config import APP_NAME_RE, ConfigError
from .django import django_web_config, ensure_env, wsgi_target
from .errors import DeployError
from .health import healthcheck
from .remote import (
    Context,
    allow_sudo,
    ensure_remote_dir,
    format_result_error,
    load_context,
    quote,
    require_current_release,
    require_file,
    sudo_run,
    write_remote_file,
)
from .tasking import deployment_task
from .templates import render_template


def service_name(ctx: Context) -> str:
    """Return the validated service name used for the unit and logs.

    Args:
        ctx: Host context.

    Returns:
        The configured service name, defaulting to ``app.name``.
    """
    name = str(ctx.config.get("service.name", ctx.config.app_name))
    if not APP_NAME_RE.match(name):
        raise ConfigError("'service.name' contains invalid characters.")
    return name


def unit_name(ctx: Context) -> str:
    """Return the systemd user unit name.

    Args:
        ctx: Host context.

    Returns:
        The unit file name, including ``.service``.
    """
    return f"{service_name(ctx)}.service"


def unit_path(ctx: Context) -> str:
    """Return the absolute remote path of the systemd user unit.

    Args:
        ctx: Host context.

    Returns:
        The unit file path under ``~/.config/systemd/user``.
    """
    return posixpath.join(ctx.paths.home, ".config", "systemd", "user", unit_name(ctx))


def _uid(ctx: Context) -> str:
    """Return the deploy user's numeric UID, caching it on the connection.

    Args:
        ctx: Host context.

    Returns:
        The UID as a string.
    """
    cached = getattr(ctx.connection, "_fab_the_deployer_uid", None)
    if cached:
        return cached
    uid = ctx.connection.run("id -u", hide=True).stdout.strip()
    ctx.connection._fab_the_deployer_uid = uid
    return uid


def _runtime_env(ctx: Context) -> str:
    """Return the environment prefix needed to reach the user systemd manager.

    Args:
        ctx: Host context.

    Returns:
        Shell assignments for ``XDG_RUNTIME_DIR`` and the user D-Bus address.
    """
    runtime_dir = f"/run/user/{_uid(ctx)}"
    return f"XDG_RUNTIME_DIR={runtime_dir} DBUS_SESSION_BUS_ADDRESS=unix:path={runtime_dir}/bus "


def _systemctl(ctx: Context, arguments: str, **kwargs: Any) -> Result:
    """Run ``systemctl --user`` with the user manager environment.

    Args:
        ctx: Host context.
        arguments: Arguments passed to ``systemctl --user``.
        **kwargs: Extra options forwarded to :meth:`fabric.Connection.run`.

    Returns:
        The command result.
    """
    prefix = _runtime_env(ctx)
    return ctx.connection.run(f"{prefix}systemctl --user {arguments}", **kwargs)


def _journalctl(ctx: Context, arguments: str, **kwargs: Any) -> Result:
    """Run ``journalctl --user`` with the user manager environment.

    Args:
        ctx: Host context.
        arguments: Arguments passed to ``journalctl --user``.
        **kwargs: Extra options forwarded to :meth:`fabric.Connection.run`.

    Returns:
        The command result.
    """
    prefix = _runtime_env(ctx)
    return ctx.connection.run(f"{prefix}journalctl --user {arguments}", **kwargs)


def _manager_unavailable(result: Result) -> bool:
    """Detect output indicating the systemd user bus cannot be reached.

    Args:
        result: Failed ``systemctl --user`` result.

    Returns:
        ``True`` when the failure looks like an unreachable user manager.
    """
    text = f"{result.stderr}\n{result.stdout}".lower()
    markers = (
        "failed to connect to bus",
        "no medium found",
        "connection refused",
        "failed to connect to user scope bus",
    )
    return any(marker in text for marker in markers)


def _linger_enabled(ctx: Context) -> bool:
    """Return whether systemd user lingering is enabled for the deploy user.

    Args:
        ctx: Host context.

    Returns:
        ``True`` when lingering is enabled.
    """
    result = ctx.connection.run(
        "loginctl show-user $(id -un) -p Linger --value", hide=True, warn=True
    )
    return result.ok and result.stdout.strip() == "yes"


def _enable_linger(ctx: Context) -> None:
    """Enable lingering so the user service starts at boot, escalating only if needed.

    Args:
        ctx: Host context.
    """
    if not bool(ctx.config.get("service.linger", True)):
        return
    if _linger_enabled(ctx):
        return
    result = ctx.connection.run("loginctl enable-linger $(id -un)", hide=True, warn=True)
    if result.ok:
        print("Enabled systemd user lingering (service starts at boot).")
        return
    if allow_sudo(ctx):
        result = sudo_run(ctx, "loginctl enable-linger $(id -un)", hide=True, warn=True)
        if result.ok:
            print("Enabled systemd user lingering via sudo (service starts at boot).")
            return
    print(
        "WARNING: could not enable lingering. The user service will start after the next "
        "login, not at boot. Run manually: sudo loginctl enable-linger $(id -un)"
    )


def ensure_user_manager(ctx: Context) -> None:
    """Ensure the systemd user manager is reachable from this SSH session.

    Args:
        ctx: Host context.

    Raises:
        DeployError: When the user bus cannot be reached even after enabling lingering.
    """
    result = _systemctl(ctx, "show-environment", hide=True, warn=True)
    if result.ok:
        return
    if not _manager_unavailable(result):
        raise DeployError(
            "systemctl --user failed; cannot manage the application service.\n"
            f"{format_result_error(result)}"
        )

    _enable_linger(ctx)
    result = _systemctl(ctx, "show-environment", hide=True, warn=True)
    if result.ok:
        return
    if allow_sudo(ctx):
        uid = _uid(ctx)
        print("Starting the systemd user manager (requires sudo).")
        sudo_run(ctx, f"systemctl start user@{uid}.service", hide=True, warn=True)
        time.sleep(1)
        result = _systemctl(ctx, "show-environment", hide=True, warn=True)
        if result.ok:
            return
    raise DeployError(
        "The systemd user manager is not reachable over this SSH session. Enable lingering "
        "and reconnect:\n  sudo loginctl enable-linger $(id -un)\n"
        f"{format_result_error(result)}"
    )


def _gunicorn_settings(ctx: Context) -> dict[str, Any]:
    """Build gunicorn configuration values from the ``service`` config section.

    Args:
        ctx: Host context.

    Returns:
        Template variables for ``gunicorn.conf.py.j2``.
    """
    cfg = ctx.config
    threads = int(cfg.get("service.threads", 2))
    worker_class = "gthread" if threads > 1 else "sync"
    graceful_timeout = int(cfg.get("service.graceful_timeout", 30))
    return {
        "bind": str(cfg.get("service.bind", "127.0.0.1:8000")),
        "workers": int(cfg.get("service.workers", 3)),
        "threads": threads,
        "worker_class": worker_class,
        "timeout": int(cfg.get("service.timeout", 60)),
        "graceful_timeout": graceful_timeout,
        "keepalive": int(cfg.get("service.keepalive", 5)),
        "max_requests": int(cfg.get("service.max_requests", 1000)),
        "max_requests_jitter": int(cfg.get("service.max_requests_jitter", 100)),
        "access_log": posixpath.join(ctx.paths.logs, "gunicorn-access.log"),
        "error_log": posixpath.join(ctx.paths.logs, "gunicorn-error.log"),
        "log_level": str(cfg.get("service.log_level", "info")),
        "restart_sec": int(cfg.get("service.restart_sec", 5)),
        "stop_timeout": graceful_timeout + 10,
    }


def render_service_files(ctx: Context) -> tuple[str, str]:
    """Render the gunicorn config and systemd user unit.

    Args:
        ctx: Host context.

    Returns:
        A ``(gunicorn_config, unit_file)`` tuple.
    """
    ensure_env(ctx, quiet=True)
    require_current_release(ctx)
    web = django_web_config(ctx)
    target = wsgi_target(ctx, web)
    gunicorn = _gunicorn_settings(ctx)
    gunicorn_conf = render_template("gunicorn.conf.py.j2", **gunicorn)
    service = service_name(ctx)
    unit = render_template(
        "systemd-user.service.j2",
        app_name=ctx.config.app_name,
        environment=ctx.config.environment,
        service_name=service,
        current_dir=ctx.paths.current,
        env_file=ctx.paths.env_file,
        venv=runtime.service_venv(ctx),
        gunicorn=runtime.service_gunicorn(ctx),
        gunicorn_conf=ctx.paths.gunicorn_conf,
        wsgi_target=target,
        restart_sec=gunicorn["restart_sec"],
        stop_timeout=gunicorn["stop_timeout"],
    )
    return gunicorn_conf, unit


def install_service(ctx: Context) -> None:
    """Install the gunicorn config and systemd user unit, then enable the service.

    Args:
        ctx: Host context.
    """
    release = require_current_release(ctx)
    runtime.ensure_gunicorn(ctx, release)
    gunicorn_conf, unit = render_service_files(ctx)
    write_remote_file(ctx, gunicorn_conf, ctx.paths.gunicorn_conf, mode=0o644)
    unit_dir = posixpath.dirname(unit_path(ctx))
    ensure_remote_dir(ctx, unit_dir, mode="750")
    write_remote_file(ctx, unit, unit_path(ctx), mode=0o644)
    _enable_linger(ctx)
    ensure_user_manager(ctx)
    _systemctl(ctx, "daemon-reload", hide=True)
    _systemctl(ctx, f"enable {quote(unit_name(ctx))}", hide=True)
    print(f"Installed user service {unit_name(ctx)} at {unit_path(ctx)}")


def _require_unit(ctx: Context) -> None:
    """Fail unless the systemd user unit has been installed.

    Args:
        ctx: Host context.
    """
    require_file(
        ctx,
        unit_path(ctx),
        "Run `service-install` (or `deploy`) to install the systemd user service.",
    )


def service_is_active(ctx: Context) -> bool:
    """Return whether the application service is currently active.

    Args:
        ctx: Host context.

    Returns:
        ``True`` when ``systemctl --user is-active`` succeeds.
    """
    result = _systemctl(ctx, f"is-active --quiet {quote(unit_name(ctx))}", hide=True, warn=True)
    return result.ok


def _wait_until_active(ctx: Context) -> None:
    """Poll until the unit is active, then fail with status details.

    Args:
        ctx: Host context.

    Raises:
        DeployError: If the unit does not become active within the timeout.
    """
    for _ in range(15):
        if service_is_active(ctx):
            print(f"{unit_name(ctx)} is active.")
            return
        time.sleep(1)
    status = _systemctl(ctx, f"status --no-pager -l {quote(unit_name(ctx))}", hide=True, warn=True)
    raise DeployError(f"{unit_name(ctx)} did not become active.\n{format_result_error(status)}")


def start_service(ctx: Context) -> None:
    """Start the application service and wait for it to become active.

    Args:
        ctx: Host context.
    """
    _require_unit(ctx)
    ensure_user_manager(ctx)
    _systemctl(ctx, f"start {quote(unit_name(ctx))}", hide=False)
    _wait_until_active(ctx)


def stop_service(ctx: Context) -> None:
    """Stop the application service if it is running.

    Args:
        ctx: Host context.
    """
    _require_unit(ctx)
    if not service_is_active(ctx):
        print(f"{unit_name(ctx)} is already inactive.")
        return
    _systemctl(ctx, f"stop {quote(unit_name(ctx))}", hide=False)
    print(f"Stopped {unit_name(ctx)}")


def restart_service(ctx: Context, *, wait: bool = True) -> None:
    """Restart the application service.

    Args:
        ctx: Host context.
        wait: Wait for the unit to become active after restarting.
    """
    _require_unit(ctx)
    ensure_user_manager(ctx)
    _systemctl(ctx, f"restart {quote(unit_name(ctx))}", hide=False)
    if not wait:
        print(f"Restarted {unit_name(ctx)}")
        return
    _wait_until_active(ctx)


@deployment_task
def service_install(c: Context) -> None:
    """Install the systemd user unit and gunicorn config, then enable the service."""
    install_service(load_context(c))


@deployment_task
def service_start(c: Context) -> None:
    """Start the application's systemd user service."""
    start_service(load_context(c))


@deployment_task
def service_stop(c: Context) -> None:
    """Stop the application's systemd user service."""
    stop_service(load_context(c))


@deployment_task
def service_restart(c: Context) -> None:
    """Restart the application's systemd user service."""
    restart_service(load_context(c))


@deployment_task
def restart(c: Context) -> None:
    """Restart the application and run its health check."""
    ctx = load_context(c)
    restart_service(ctx)
    healthcheck(ctx, required=False)


@deployment_task
def service_status(c: Context) -> None:
    """Show unit, active state, and recent status for the application service."""
    ctx = load_context(c)
    _require_unit(ctx)
    enabled = _systemctl(ctx, f"is-enabled {quote(unit_name(ctx))}", hide=True, warn=True)
    active = _systemctl(ctx, f"is-active {quote(unit_name(ctx))}", hide=True, warn=True)
    print(f"Unit:    {unit_name(ctx)}")
    print(f"Enabled: {enabled.stdout.strip() or 'unknown'}")
    print(f"Active:  {active.stdout.strip() or 'unknown'}")
    status = _systemctl(ctx, f"status --no-pager -l {quote(unit_name(ctx))}", hide=False, warn=True)
    if status.failed:
        print(format_result_error(status))


@deployment_task
def service_logs(c: Context, lines: int = 100, follow: bool = False) -> None:
    """Show journal logs for the application service (optionally follow)."""
    ctx = load_context(c)
    _require_unit(ctx)
    suffix = " -f" if follow else ""
    _journalctl(
        ctx,
        f"-u {quote(unit_name(ctx))} -n {int(lines)} --no-pager{suffix}",
        hide=False,
        pty=bool(follow),
    )
