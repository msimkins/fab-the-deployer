# SPDX-License-Identifier: BSD-3-Clause
"""Tasks for inspecting and applying deployment configuration."""

from __future__ import annotations

import difflib
import ipaddress
import re
from typing import Any

import yaml
from fabric import task as fabric_task

from .config import ConfigError, load_config
from .django import configured_domains, ensure_env, render_env_content, update_env
from .errors import DeployError
from .remote import (
    Context,
    current_release,
    ensure_layout,
    load_context,
    quote,
    remote_exists,
)
from .service import install_service, render_service_files, restart_service, unit_path
from .tasking import deployment_task
from .web import (
    _config_paths,
    _request_limits,
    _security_headers,
    _server_config,
    _site_timeouts,
    _ssl_config,
    _upstream,
    render_web_config,
    setup_web,
    web_server,
)

SECRET_KEY_RE = re.compile(r"(SECRET|TOKEN|PASSWORD|PASSWD|KEY|CREDENTIAL|PRIVATE)", re.IGNORECASE)


def _mask_value(key: str, value: Any) -> Any:
    """Recursively mask values whose environment variable name looks secret.

    Args:
        key: Name associated with the value.
        value: Config value to inspect.

    Returns:
        The value with secret-looking entries replaced by ``***``.
    """
    if isinstance(value, dict):
        return {str(k): _mask_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_value(key, item) for item in value]
    if SECRET_KEY_RE.search(key) and value not in (None, ""):
        return "***"
    return value


def _validate_local_config() -> tuple[dict[str, Any], list[str]]:
    """Validate configuration values that do not require a remote connection.

    Returns:
        A ``(summary, warnings)`` tuple.

    Raises:
        ConfigError: If a configured value is invalid.
    """
    config = load_config()
    app_name = config.app_name
    config.require("app.source")
    domains = configured_domains(config)
    if not domains:
        raise ConfigError("Set app.domain or app.domains in deploy.yaml.")
    warnings: list[str] = []
    if str(config.get("web.maintenance.bypass_token", "") or "").strip():
        raise ConfigError(
            "'web.maintenance.bypass_token' is not supported; use "
            "web.maintenance.allow_ips or `maintenance-enable-bypass` instead."
        )
    allow_ips = config.get("web.maintenance.allow_ips", [])
    if allow_ips in (None, ""):
        allow_ips = []
    if isinstance(allow_ips, str):
        allow_ips = [item.strip() for item in allow_ips.split(",") if item.strip()]
    if not isinstance(allow_ips, list) or not all(isinstance(item, str) for item in allow_ips):
        raise ConfigError("'web.maintenance.allow_ips' must be a list of IP addresses.")
    for entry in allow_ips:
        try:
            ipaddress.ip_network(entry.strip(), strict=False)
        except ValueError as exc:
            raise ConfigError(f"Invalid maintenance allow IP: {entry!r}") from exc
    headers = config.get("web.security_headers", None)
    if headers is not None and headers is not False and not isinstance(headers, dict):
        raise ConfigError("'web.security_headers' must be a mapping or false.")
    local_context = _LocalContext(config)
    _security_headers(local_context, True)
    _ssl_config(local_context)
    _upstream(local_context)
    server_name = web_server(local_context)
    server_settings = _server_config(local_context, server_name)
    _request_limits(local_context, server_name, server_settings)
    _site_timeouts(server_settings)
    if not config.hosts:
        warnings.append("No hosts are configured for this environment.")
    source = config.local_path(str(config.require("app.source")))
    if not source.exists():
        warnings.append(f"Local app.source does not exist yet: {source}")
    summary = {
        "environment": config.environment,
        "config": str(config.path),
        "app": app_name,
        "domains": domains,
        "web_server": web_server(local_context),
        "hosts": len(config.hosts),
    }
    return summary, warnings


class _LocalContext:
    """Minimal context exposing only the configuration to pure helpers."""

    def __init__(self, config: Any) -> None:
        """Store the loaded configuration.

        Args:
            config: Loaded :class:`deploy.config.DeployConfig`.
        """
        self.config = config


@fabric_task
def config_check(c: Any) -> None:
    """Validate deploy.yaml for the active environment without contacting a host."""
    del c
    summary, warnings = _validate_local_config()
    print(f"Config OK: {summary['config']}")
    print(f"Environment: {summary['environment']}")
    print(f"App:         {summary['app']}")
    print(f"Domains:     {', '.join(summary['domains'])}")
    print(f"Web server:  {summary['web_server']}")
    print(f"Hosts:       {summary['hosts']}")
    for warning in warnings:
        print(f"WARNING: {warning}")


def _mask_config(config: Any, *, unmask_env: bool = False) -> dict[str, Any]:
    """Return a copy of config data with secrets masked.

    Args:
        config: Loaded deployment configuration.
        unmask_env: Show ``app.env`` values instead of masking all of them.

    Returns:
        Masked configuration mapping.
    """
    masked = _mask_value("", config.data)
    app = masked.get("app")
    if not unmask_env and isinstance(app, dict) and isinstance(app.get("env"), dict):
        app["env"] = {
            key: ("***" if value not in (None, "") else value) for key, value in app["env"].items()
        }
    return masked


@fabric_task
def config_show(c: Any, unmask: bool = False) -> None:
    """Print the merged config for the active environment with secrets masked."""
    del c
    config = load_config()
    masked = _mask_config(config, unmask_env=unmask)
    print(f"# Environment: {config.environment}")
    print(f"# Config file: {config.path}")
    print(yaml.safe_dump(masked, sort_keys=False).rstrip())


def _update_environment(ctx: Context, *, env: bool, force_env: bool) -> None:
    """Create or re-render the remote environment file according to flags.

    Args:
        ctx: Host context.
        env: Re-render an existing file while preserving its secret key.
        force_env: Back up and regenerate the file with a new secret key.
    """
    if force_env:
        ensure_env(ctx, force=True)
    elif env:
        update_env(ctx)
    elif not remote_exists(ctx, ctx.paths.env_file):
        ensure_env(ctx)
    else:
        print(f"Keeping existing environment file {ctx.paths.env_file} (use --env to update).")


def _update_service(ctx: Context, *, service: bool, restart: bool) -> str | None:
    """Re-render the gunicorn and systemd service files.

    Args:
        ctx: Host context.
        service: Whether service files should be updated.
        restart: Restart the service after installing the unit.

    Returns:
        The active release path, or ``None`` when there is no active release.
    """
    release = current_release(ctx)
    if not service:
        return release
    if not release:
        print("Skipping service update: no active release. Run `deploy` first.")
        return None
    install_service(ctx)
    if restart:
        restart_service(ctx)
    else:
        print("Service unit updated; run `service-restart` to apply runtime changes.")
    return release


@deployment_task
def config_update(
    c: Context,
    env: bool = False,
    force_env: bool = False,
    service: bool = True,
    web: bool = False,
    server: str = "",
    restart: bool = False,
    dry_run: bool = False,
) -> None:
    """Re-render remote config files from deploy.yaml without uploading a release."""
    ctx = load_context(c)
    if dry_run:
        print(f"Would update configuration for {ctx.config.environment} on {ctx.connection.host}.")
        print(f"Base directory: {ctx.paths.base}")
        if env or force_env:
            print(f"Would rewrite {ctx.paths.env_file} (mode 0600).")
        if service:
            print(f"Would re-render {ctx.paths.gunicorn_conf} and the systemd user unit.")
        if web:
            print(f"Would re-render the {web_server(ctx, server or None)} site configuration.")
        return

    ensure_layout(ctx)
    _update_environment(ctx, env=env, force_env=force_env)
    release = _update_service(ctx, service=service, restart=restart)

    if web:
        if not release:
            raise DeployError("Cannot update web configuration without an active release.")
        setup_web(ctx, server or None)
        print(f"Updated {web_server(ctx, server or None)} configuration.")


def _remote_content(ctx: Context, path: str) -> str | None:
    """Read a remote file, returning ``None`` when it does not exist.

    Args:
        ctx: Host context.
        path: Absolute remote path.

    Returns:
        File content or ``None``.
    """
    if not remote_exists(ctx, path):
        return None
    result = ctx.connection.run(f"cat {quote(path)}", hide=True, warn=True)
    if result.failed:
        return None
    return result.stdout


def _mask_env_content(content: str) -> str:
    """Replace secret-looking environment values with ``***`` before diffing.

    Args:
        content: Rendered environment file text.

    Returns:
        Text safe to display in a diff.
    """
    lines: list[str] = []
    for line in content.splitlines():
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if match and SECRET_KEY_RE.search(match.group(1)):
            lines.append(f'{match.group(1)}="***"')
        else:
            lines.append(line)
    return "\n".join(lines)


def _print_diff(label: str, path: str, current: str | None, desired: str) -> bool:
    """Print a unified diff for one remote file.

    Args:
        label: Human-readable file description.
        path: Remote path.
        current: Currently installed content, or ``None`` when missing.
        desired: Content that would be rendered.

    Returns:
        ``True`` when the file differs.
    """
    if current == desired:
        print(f"  {label}: up to date ({path})")
        return False
    if current is None:
        print(f"  {label}: missing on server ({path})")
        current = ""
    diff = difflib.unified_diff(
        current.splitlines(),
        desired.splitlines(),
        fromfile=f"{path} (installed)",
        tofile=f"{path} (rendered)",
        lineterm="",
    )
    print(f"  {label}: differs ({path})")
    for line in diff:
        print(line)
    return True


@deployment_task
def config_diff(
    c: Context,
    env: bool = False,
    service: bool = True,
    web: bool = True,
    server: str = "",
) -> None:
    """Show differences between installed remote config files and rendered config."""
    ctx = load_context(c)
    print(f"Configuration diff for {ctx.config.environment} on {ctx.connection.host}:")
    changed = False
    if env:
        desired = render_env_content(ctx, preserve_existing_secret=True)
        current = _remote_content(ctx, ctx.paths.env_file)
        changed |= _print_diff(
            "environment",
            ctx.paths.env_file,
            None if current is None else _mask_env_content(current),
            _mask_env_content(desired),
        )
    release = current_release(ctx)
    if service:
        if release:
            gunicorn_conf, unit = render_service_files(ctx)
            changed |= _print_diff(
                "gunicorn config",
                ctx.paths.gunicorn_conf,
                _remote_content(ctx, ctx.paths.gunicorn_conf),
                gunicorn_conf,
            )
            changed |= _print_diff(
                "systemd unit",
                unit_path(ctx),
                _remote_content(ctx, unit_path(ctx)),
                unit,
            )
        else:
            print("  service: skipped (no active release)")
    if web:
        if release:
            active_server = web_server(ctx, server or None)
            config_path, _, _, _, _ = _config_paths(ctx, active_server)
            changed |= _print_diff(
                f"{active_server} site config",
                config_path,
                _remote_content(ctx, config_path),
                render_web_config(ctx, active_server),
            )
        else:
            print("  web: skipped (no active release)")
    if not changed:
        print("No configuration differences found.")


@deployment_task
def env_rotate_secret(c: Context, restart: bool = True) -> None:
    """Rotate DJANGO_SECRET_KEY, backing up and re-rendering shared/.env."""
    ctx = load_context(c)
    ensure_env(ctx, force=True)
    print("DJANGO_SECRET_KEY rotated; existing sessions and signed tokens are invalidated.")
    if not restart:
        print("Restart the service to apply the new secret: uv run fab service-restart")
        return
    if current_release(ctx) and remote_exists(ctx, unit_path(ctx)):
        restart_service(ctx)
        print("Service restarted with the new secret key.")
    else:
        print("No installed service unit found; the new secret applies on next start.")
