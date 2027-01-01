# SPDX-License-Identifier: BSD-3-Clause
"""Django environment generation, settings introspection, and manage.py tasks."""

from __future__ import annotations

import json
import posixpath
import re
import secrets
import shlex
from datetime import UTC, datetime
from typing import Any

from fabric.runners import Result

from . import runtime
from .config import ConfigError, expand_env_references
from .errors import DeployError
from .remote import (
    Context,
    format_result_error,
    load_context,
    quote,
    remote_exists,
    require_current_release,
    require_file,
    write_private_file,
)
from .tasking import deployment_task
from .templates import render_template

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
JSON_SENTINEL = "__FAB_THE_DEPLOYER_JSON__"


def _dotenv_value(key: str, value: Any) -> str:
    """Format one value for the shell-compatible remote environment file.

    Args:
        key: Environment variable name.
        value: Scalar value from configuration.

    Returns:
        An escaped value suitable for a double-quoted ``KEY="value"`` line.
    """
    if not ENV_KEY_RE.match(key):
        raise ConfigError(f"Invalid environment variable name: {key!r}")
    if value is None:
        return ""
    if isinstance(value, bool):
        value = "true" if value else "false"
    elif not isinstance(value, (str, int, float)):
        raise ConfigError(f"Environment variable {key} must be a scalar value.")
    text = str(value)
    if "\n" in text or "\r" in text or "\x00" in text:
        raise ConfigError(f"Environment variable {key} cannot contain newlines or NUL bytes.")
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


def configured_domains(config_data: Any) -> list[str]:
    """Return the configured app domains from ``app.domains`` or ``app.domain``.

    Args:
        config_data: Deployment configuration object.

    Returns:
        A list of hostname strings, possibly empty.
    """
    config = config_data
    raw = config.get("app.domains", None)
    if raw is None:
        domain = config.get("app.domain", None)
        raw = [domain] if domain else []
    if isinstance(raw, str):
        raw = [item.strip() for item in raw.split(",") if item.strip()]
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError("'app.domain' or 'app.domains' must provide hostname strings.")
    return raw


def build_env(ctx: Context) -> dict[str, str]:
    """Build the remote environment file contents from config defaults and overrides.

    Args:
        ctx: Host context.

    Returns:
        Mapping of variable names to escaped values, including a generated secret key.
    """
    cfg = ctx.config
    env_config = expand_env_references(cfg.section("app.env"))
    if not isinstance(env_config, dict):
        raise ConfigError("'app.env' must be a mapping.")

    settings_module = cfg.get("app.settings", None)
    allowed_hosts = cfg.get("app.allowed_hosts", None)
    if allowed_hosts is None:
        allowed_hosts = [*configured_domains(cfg), "localhost", "127.0.0.1"]
    elif isinstance(allowed_hosts, str):
        allowed_hosts = [item.strip() for item in allowed_hosts.split(",") if item.strip()]
    if not isinstance(allowed_hosts, list):
        raise ConfigError("'app.allowed_hosts' must be a list of hostnames.")

    defaults: dict[str, Any] = {
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(64),
        "DJANGO_DEBUG": "false",
        "DJANGO_ALLOWED_HOSTS": ",".join(str(host) for host in allowed_hosts),
        "DJANGO_STATIC_ROOT": ctx.paths.static,
        "DJANGO_MEDIA_ROOT": ctx.paths.media,
        "DJANGO_STATIC_URL": str(cfg.get("app.static_url", "/static/")),
        "DJANGO_MEDIA_URL": str(cfg.get("app.media_url", "/media/")),
    }
    if settings_module:
        defaults["DJANGO_SETTINGS_MODULE"] = str(settings_module)

    merged = {**defaults, **{str(key): value for key, value in env_config.items()}}
    quoted = {key: _dotenv_value(key, value) for key, value in sorted(merged.items())}
    return quoted


def ensure_env(ctx: Context, *, force: bool = False, quiet: bool = False) -> str:
    """Create the shared environment file, preserving it unless ``force`` is set.

    Args:
        ctx: Host context.
        force: Back up and regenerate an existing environment file.
        quiet: Suppress informational output.

    Returns:
        The remote environment file path.
    """
    path = ctx.paths.env_file
    if remote_exists(ctx, path) and not force:
        ctx.connection.run(f"chmod 600 {quote(path)}", hide=True)
        if not quiet:
            print(f"Environment file already exists: {path}")
        return path
    if remote_exists(ctx, path) and force:
        backup = f"{path}.bak-{_timestamp()}"
        ctx.connection.run(f"cp -p {quote(path)} {quote(backup)}", hide=True)
        ctx.connection.run(f"chmod 600 {quote(backup)}", hide=True)
        print(f"Previous environment file backed up to {backup}")
    env = build_env(ctx)
    content = render_template("env.j2", env=env)
    write_private_file(ctx, content, path)
    if not quiet:
        print(f"Wrote {path} with {len(env)} variables (mode 0600)")
    return path


def _timestamp() -> str:
    """Return a UTC timestamp suitable for file names.

    Returns:
        A ``YYYYmmdd-HHMMSS`` timestamp.
    """
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def _existing_secret_key(ctx: Context) -> str | None:
    """Read the escaped ``DJANGO_SECRET_KEY`` value from the remote environment file.

    The value is returned internally only and is never printed or logged.

    Args:
        ctx: Host context.

    Returns:
        The escaped value stored between quotes, or ``None`` when it cannot be read.
    """
    path = ctx.paths.env_file
    result = ctx.connection.run(
        f"sed -n 's/^DJANGO_SECRET_KEY=\"\\(.*\\)\"$/\\1/p' {quote(path)} | tail -n 1",
        hide=True,
        warn=True,
    )
    if not result.ok:
        return None
    value = result.stdout.strip()
    return value or None


def render_env_content(ctx: Context, *, preserve_existing_secret: bool = True) -> str:
    """Render the remote environment file content.

    Args:
        ctx: Host context.
        preserve_existing_secret: Reuse the stored ``DJANGO_SECRET_KEY`` when present.

    Returns:
        The rendered file content.
    """
    env = build_env(ctx)
    if preserve_existing_secret:
        existing_secret = _existing_secret_key(ctx)
        if existing_secret is not None:
            env["DJANGO_SECRET_KEY"] = existing_secret
    return render_template("env.j2", env=env)


def update_env(ctx: Context, *, quiet: bool = False) -> str:
    """Re-render the remote environment file while preserving its secret key.

    A backup of the previous file is written next to it with mode ``0600``. If no
    environment file exists yet, one is created with a new secret key.

    Args:
        ctx: Host context.
        quiet: Suppress informational output.

    Returns:
        The remote environment file path.
    """
    path = ctx.paths.env_file
    if not remote_exists(ctx, path):
        return ensure_env(ctx, quiet=quiet)
    backup = f"{path}.bak-{_timestamp()}"
    ctx.connection.run(f"cp -p {quote(path)} {quote(backup)}", hide=True)
    ctx.connection.run(f"chmod 600 {quote(backup)}", hide=True)
    content = render_env_content(ctx)
    write_private_file(ctx, content, path)
    if not quiet:
        count = sum(1 for line in content.splitlines() if "=" in line)
        print(f"Updated {path} with {count} variables (mode 0600); backup at {backup}")
    return path


def _manage_command(ctx: Context, release: str, args: list[str]) -> str:
    """Build the remote command that runs manage.py with the production environment.

    Args:
        ctx: Host context.
        release: Release directory containing manage.py.
        args: manage.py arguments, already unquoted.

    Returns:
        A shell command that sources the environment file before running manage.py.
    """
    require_file(
        ctx,
        ctx.paths.env_file,
        "Run `env-init` or `deploy` to create the environment file.",
    )
    manage_py = ctx.paths.manage_py(release, ctx.config)
    require_file(
        ctx,
        manage_py,
        "Check app.manage_py and the contents of the uploaded release.",
    )
    python_prefix = runtime.manage_prefix(ctx, release)
    require_file(
        ctx,
        runtime.venv_python(ctx, release),
        "Install the application environment with `deploy` first.",
    )
    command = " ".join(quote(argument) for argument in args)
    return (
        f"cd {quote(release)} && "
        f"set -a && . {quote(ctx.paths.env_file)} && set +a && "
        f"{python_prefix} {quote(manage_py)} {command}"
    )


def run_manage(
    ctx: Context,
    args: list[str],
    *,
    release: str | None = None,
    pty: bool = False,
    hide: bool = False,
    warn: bool = False,
    capture: bool = False,
    in_stream: Any = None,
) -> Result:
    """Run a manage.py command on the server.

    Args:
        ctx: Host context.
        args: manage.py arguments, already unquoted.
        release: Release to run in; defaults to the active release.
        pty: Allocate a pseudo-terminal, required for interactive commands.
        hide: Suppress command output.
        warn: Treat a non-zero exit as non-fatal.
        capture: Capture output and raise on failure instead of printing it.
        in_stream: Optional stream forwarded to the command's stdin.

    Returns:
        The command result.
    """
    release = release or require_current_release(ctx)
    command = _manage_command(ctx, release, args)
    if capture:
        hide = True
    result = ctx.connection.run(
        command,
        pty=pty,
        hide=hide,
        warn=warn or capture,
        in_stream=in_stream,
    )
    if capture and not result.ok and not warn:
        raise DeployError(
            f"manage.py {' '.join(args)} failed on {ctx.connection.host}.\n"
            f"{format_result_error(result)}"
        )
    return result


def django_values(ctx: Context, keys: list[str], *, release: str | None = None) -> dict[str, Any]:
    """Read Django settings values through ``manage.py shell``.

    Args:
        ctx: Host context.
        keys: Settings attribute names to read.
        release: Release to inspect; defaults to the active release.

    Returns:
        A mapping of requested setting names to values, plus ``BASE_DIR``.
    """
    code = (
        "import json\n"
        "from django.conf import settings\n"
        f"keys = {keys!r}\n"
        "values = {key: getattr(settings, key, None) for key in keys}\n"
        "values['BASE_DIR'] = str(getattr(settings, 'BASE_DIR', '') or '')\n"
        f"print({JSON_SENTINEL!r} + json.dumps(values, default=str))\n"
    )
    result = run_manage(ctx, ["shell", "-c", code], release=release, capture=True)
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(JSON_SENTINEL):
            try:
                return json.loads(line[len(JSON_SENTINEL) :])
            except json.JSONDecodeError as exc:
                raise DeployError(f"Could not decode Django settings output: {exc}") from exc
    raise DeployError(
        "Could not read Django settings. The app may be misconfigured or the "
        f"production settings module may be missing.\n{format_result_error(result)}"
    )


def django_db_config(ctx: Context, alias: str = "default") -> dict[str, Any]:
    """Read one Django database configuration without exposing it in command output.

    Args:
        ctx: Host context.
        alias: Django ``DATABASES`` alias.

    Returns:
        Database settings including engine, name, user, password, host, and port.
    """
    code = (
        "import json\n"
        "from django.conf import settings\n"
        f"alias = {alias!r}\n"
        "if alias not in settings.DATABASES:\n"
        "    raise SystemExit('Unknown database alias: ' + alias)\n"
        "db = settings.DATABASES[alias]\n"
        "values = {key: db.get(key) for key in "
        "('ENGINE', 'NAME', 'USER', 'PASSWORD', 'HOST', 'PORT')}\n"
        "values['BASE_DIR'] = str(getattr(settings, 'BASE_DIR', '') or '')\n"
        f"print({JSON_SENTINEL!r} + json.dumps(values, default=str))\n"
    )
    result = run_manage(ctx, ["shell", "-c", code], capture=True)
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(JSON_SENTINEL):
            data = json.loads(line[len(JSON_SENTINEL) :])
            data["ALIAS"] = alias
            return data
    raise DeployError(f"Could not read database settings for alias {alias!r}.")


def resolve_django_path(value: Any, base_dir: Any) -> str | None:
    """Resolve a possibly relative Django path against ``BASE_DIR``.

    Args:
        value: Setting value, usually a path string.
        base_dir: Django ``BASE_DIR``.

    Returns:
        A normalized absolute path, or ``None`` when the value is empty.
    """
    if not value:
        return None
    text = str(value)
    if text.startswith("/"):
        return posixpath.normpath(text)
    base = str(base_dir or "")
    if not base:
        return posixpath.normpath(text)
    return posixpath.normpath(posixpath.join(base, text))


def django_web_config(ctx: Context) -> dict[str, Any]:
    """Collect the static/media and WSGI settings used by the web server and service.

    Args:
        ctx: Host context.

    Returns:
        A mapping with resolved static/media roots and URLs and the WSGI application.
    """
    values = django_values(
        ctx, ["STATIC_ROOT", "STATIC_URL", "MEDIA_ROOT", "MEDIA_URL", "WSGI_APPLICATION"]
    )
    base_dir = values.get("BASE_DIR")
    return {
        "static_root": resolve_django_path(values.get("STATIC_ROOT"), base_dir),
        "static_url": values.get("STATIC_URL") or "/static/",
        "media_root": resolve_django_path(values.get("MEDIA_ROOT"), base_dir),
        "media_url": values.get("MEDIA_URL") or "/media/",
        "wsgi_application": values.get("WSGI_APPLICATION"),
    }


def wsgi_target(ctx: Context, web: dict[str, Any] | None = None) -> str:
    """Return a gunicorn-compatible ``module:attribute`` WSGI target.

    Args:
        ctx: Host context.
        web: Optional result of :func:`django_web_config` to avoid another remote call.

    Returns:
        The WSGI application target.
    """
    configured = ctx.config.get("app.wsgi", None)
    target = str(configured) if configured else str((web or {}).get("wsgi_application") or "")
    if not target:
        raise ConfigError(
            "Could not determine the WSGI application. Set app.wsgi "
            "(for example config.wsgi:application) or WSGI_APPLICATION in Django settings."
        )
    if any(character.isspace() for character in target):
        raise ConfigError("The WSGI application target cannot contain whitespace.")
    if ":" not in target:
        module, _, attribute = target.rpartition(".")
        if not module or not attribute:
            raise ConfigError(f"Invalid WSGI target {target!r}; use module:attribute.")
        target = f"{module}:{attribute}"
    return target


@deployment_task
def manage(c: Context, command: str, pty: bool = False) -> None:
    """Run any manage.py command, e.g. manage --command "showmigrations --plan"."""
    ctx = load_context(c)
    args = shlex.split(command)
    if not args:
        raise DeployError("Pass a manage.py command via --command.")
    run_manage(ctx, args, pty=pty)


@deployment_task
def migrate(c: Context, app: str = "", fake: bool = False) -> None:
    """Run Django migrations (--noinput)."""
    ctx = load_context(c)
    args = ["migrate", "--noinput"]
    if app:
        args.append(app)
    if fake:
        args.append("--fake")
    run_manage(ctx, args)


@deployment_task
def makemigrations(c: Context, app: str = "", name: str = "") -> None:
    """Create Django migrations."""
    ctx = load_context(c)
    args = ["makemigrations"]
    if app:
        args.append(app)
    if name:
        args.extend(["--name", name])
    run_manage(ctx, args)


@deployment_task
def collectstatic(c: Context, clear: bool = False) -> None:
    """Collect static files using the production settings."""
    ctx = load_context(c)
    args = ["collectstatic", "--noinput"]
    if clear:
        args.append("--clear")
    run_manage(ctx, args)


@deployment_task
def createsuperuser(c: Context, noinput: bool = False) -> None:
    """Create a Django superuser interactively."""
    ctx = load_context(c)
    args = ["createsuperuser"]
    if noinput:
        args.append("--noinput")
    run_manage(ctx, args, pty=not noinput)


@deployment_task
def shell(c: Context) -> None:
    """Open an interactive Django shell."""
    ctx = load_context(c)
    run_manage(ctx, ["shell"], pty=True)


@deployment_task
def dbshell(c: Context) -> None:
    """Open an interactive database shell via manage.py dbshell."""
    ctx = load_context(c)
    run_manage(ctx, ["dbshell"], pty=True)


@deployment_task
def showmigrations(c: Context, app: str = "") -> None:
    """Show migration status."""
    ctx = load_context(c)
    args = ["showmigrations"]
    if app:
        args.append(app)
    run_manage(ctx, args)


@deployment_task
def runtests(c: Context, labels: str = "", keepdb: bool = False) -> None:
    """Run the Django test suite (use --labels "app.tests.TestCase")."""
    ctx = load_context(c)
    args = ["test", *shlex.split(labels)]
    if keepdb:
        args.append("--keepdb")
    run_manage(ctx, args)


@deployment_task
def check_deploy(c: Context) -> None:
    """Run Django's deployment checks."""
    ctx = load_context(c)
    run_manage(ctx, ["check", "--deploy"])


@deployment_task
def env_init(c: Context, force: bool = False) -> None:
    """Create shared/.env once; --force backs up and regenerates it."""
    ctx = load_context(c)
    ensure_env(ctx, force=force)


@deployment_task
def env_show(c: Context) -> None:
    """List environment variable names (values are never printed)."""
    ctx = load_context(c)
    path = ctx.paths.env_file
    if not remote_exists(ctx, path):
        raise DeployError(f"No environment file at {path}; run `env-init`.")
    result = ctx.connection.run(
        f"awk -F= '/^[A-Za-z_][A-Za-z0-9_]*=/ {{print $1}}' {quote(path)} | sort",
        hide=True,
    )
    print(result.stdout.rstrip())
