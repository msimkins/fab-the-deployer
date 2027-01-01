# SPDX-License-Identifier: BSD-3-Clause
"""Remote filesystem, path, and privilege helpers shared by every task module."""

from __future__ import annotations

import io
import os
import posixpath
import shlex
from dataclasses import dataclass
from typing import Any

from fabric import Connection
from fabric.runners import Result
from paramiko.client import AutoAddPolicy, RejectPolicy

from .config import DeployConfig, load_config
from .errors import DeployError


def quote(value: str) -> str:
    """Quote a value for safe interpolation into a remote shell command.

    Args:
        value: Text to quote.

    Returns:
        A POSIX shell-safe representation of the value.
    """
    return shlex.quote(value)


def require_connection(connection: Any) -> Connection:
    """Ensure a task received a host-bound Fabric connection.

    Args:
        connection: The ``c`` argument passed by Fabric to a task.

    Returns:
        The same connection, narrowed to :class:`fabric.Connection`.

    Raises:
        DeployError: If the task was invoked without a target host.
    """
    if not isinstance(connection, Connection) or not getattr(connection, "host", None):
        raise DeployError(
            "This task needs a target host. Set DEPLOY_ENV to an environment with hosts "
            "in deploy.yaml, or pass -H user@host. Example: "
            "DEPLOY_ENV=production uv run fab deploy"
        )
    return connection


def get_home(connection: Connection) -> str:
    """Return the remote home directory, caching it on the connection.

    Args:
        connection: Active Fabric connection.

    Returns:
        The absolute remote home directory.
    """
    cached = getattr(connection, "_fab_the_deployer_home", None)
    if cached:
        return cached
    result = connection.run('printf "%s" "$HOME"', hide=True)
    home = result.stdout.strip()
    if not home.startswith("/"):
        raise DeployError(f"Could not determine remote home directory (got {home!r}).")
    connection._fab_the_deployer_home = home
    return home


def _resolve_remote_path(raw: str, home: str) -> str:
    """Resolve a configured remote path against ``$HOME`` and validate it.

    Args:
        raw: Absolute path or path relative to the remote home directory.
        home: Absolute remote home directory.

    Returns:
        A normalized absolute remote path.
    """
    if "${" in raw:
        raise DeployError(f"Unsupported variable in remote path: {raw!r}")
    if raw.startswith("~"):
        path = home + raw[1:]
    elif raw.startswith("/"):
        path = raw
    else:
        path = posixpath.join(home, raw)
    path = posixpath.normpath(path)
    if any(character.isspace() for character in path):
        raise DeployError(
            f"Remote path {path!r} contains whitespace; systemd and shell commands "
            "require whitespace-free deployment paths."
        )
    return path


@dataclass(frozen=True)
class Paths:
    """Resolved remote directory layout for one application.

    Attributes:
        home: Remote home directory of the deploy user.
        base: Application root directory.
        releases: Directory containing release checkouts.
        shared: Directory containing persistent shared state.
        current: Symlink to the active release.
        venv: Shared virtualenv used by pip projects.
        tmp: Private temporary directory for uploads and credentials.
        backups: Private database backup directory.
        logs: Gunicorn log directory.
        env_file: Generated environment file.
        gunicorn_conf: Generated gunicorn configuration.
        static: Shared static files directory.
        media: Shared media directory.
    """

    home: str
    base: str
    releases: str
    shared: str
    current: str
    venv: str
    tmp: str
    backups: str
    logs: str
    env_file: str
    gunicorn_conf: str
    static: str
    media: str

    @classmethod
    def from_connection(cls, connection: Connection, config: DeployConfig) -> Paths:
        """Build the layout for a connection and configuration.

        Args:
            connection: Active Fabric connection.
            config: Deployment configuration.

        Returns:
            The resolved remote layout.
        """
        home = get_home(connection)
        app = config.app_name
        raw_base = str(config.get("paths.base", "apps/{app}"))
        raw_base = raw_base.replace("{app}", app).replace("{env}", config.environment)
        base = _resolve_remote_path(raw_base, home)
        if base in {"/", home}:
            raise DeployError(
                f"paths.base resolves to {base!r}; choose a dedicated application directory."
            )
        shared = posixpath.join(base, "shared")
        return cls(
            home=home,
            base=base,
            releases=posixpath.join(base, "releases"),
            shared=shared,
            current=posixpath.join(base, "current"),
            venv=posixpath.join(base, "venv"),
            tmp=posixpath.join(shared, "tmp"),
            backups=posixpath.join(shared, "backups"),
            logs=posixpath.join(shared, "logs"),
            env_file=posixpath.join(shared, ".env"),
            gunicorn_conf=posixpath.join(shared, "gunicorn.conf.py"),
            static=posixpath.join(shared, "staticfiles"),
            media=posixpath.join(shared, "media"),
        )

    def release(self, name: str) -> str:
        """Return the absolute path of a named release.

        Args:
            name: Release directory name.

        Returns:
            The absolute release path.
        """
        return posixpath.join(self.releases, name)

    def staging_release(self, name: str) -> str:
        """Return the temporary extraction path used before activation.

        Args:
            name: Release directory name.

        Returns:
            The absolute staging path.
        """
        return posixpath.join(self.releases, f".staging-{name}")

    def venv_python(self) -> str:
        """Return the shared virtualenv Python used by pip deployments.

        Returns:
            Absolute path to the Python executable.
        """
        return posixpath.join(self.venv, "bin", "python")

    def venv_pip(self) -> str:
        """Return the shared virtualenv pip executable.

        Returns:
            Absolute path to the pip executable.
        """
        return posixpath.join(self.venv, "bin", "pip")

    def venv_gunicorn(self) -> str:
        """Return the shared virtualenv gunicorn executable.

        Returns:
            Absolute path to the gunicorn executable.
        """
        return posixpath.join(self.venv, "bin", "gunicorn")

    def manage_py(self, release: str, config: DeployConfig) -> str:
        """Return the manage.py path inside a release.

        Args:
            release: Absolute release directory.
            config: Deployment configuration providing ``app.manage_py``.

        Returns:
            Absolute path to manage.py.
        """
        relative = str(config.get("app.manage_py", "manage.py"))
        if relative.startswith("/"):
            raise DeployError("app.manage_py must be relative to the release directory.")
        return posixpath.join(release, relative)


@dataclass(frozen=True)
class Context:
    """Everything a task needs to operate on one host.

    Attributes:
        connection: Active Fabric connection.
        config: Merged deployment configuration.
        paths: Resolved remote directory layout.
    """

    connection: Connection
    config: DeployConfig
    paths: Paths


def configure_host_key_policy(connection: Connection, config: DeployConfig) -> None:
    """Apply strict or permissive SSH host-key verification before connecting.

    Args:
        connection: Fabric connection that has not necessarily opened yet.
        config: Loaded deployment configuration.
    """
    client = getattr(connection, "client", None)
    if client is None:
        return
    if config.strict_host_keys_for(connection):
        client.set_missing_host_key_policy(RejectPolicy())
    else:
        client.set_missing_host_key_policy(AutoAddPolicy())


def load_context(connection: Any) -> Context:
    """Build a task context from the Fabric connection argument.

    Args:
        connection: The ``c`` argument passed by Fabric to a task.

    Returns:
        The host context.
    """
    connection = require_connection(connection)
    config = load_config()
    configure_host_key_policy(connection, config)
    paths = Paths.from_connection(connection, config)
    return Context(connection=connection, config=config, paths=paths)


def ensure_layout(ctx: Context) -> None:
    """Create the application directory layout with restrictive modes.

    Args:
        ctx: Host context.
    """
    c, p = ctx.connection, ctx.paths
    directories = (
        (p.base, "750"),
        (p.releases, "755"),
        (p.shared, "750"),
        (p.tmp, "700"),
        (p.backups, "700"),
        (p.logs, "750"),
    )
    for path, mode in directories:
        c.run(f"mkdir -p {quote(path)} && chmod {mode} {quote(path)}", hide=True)


def ensure_remote_dir(ctx: Context, path: str, mode: str = "750") -> None:
    """Create a directory under the deploy user's control.

    Args:
        ctx: Host context.
        path: Absolute remote directory.
        mode: Octal permission string to apply.
    """
    ctx.connection.run(f"mkdir -p {quote(path)} && chmod {mode} {quote(path)}", hide=True)


def remote_exists(ctx: Context, path: str) -> bool:
    """Check whether a remote path exists (files, directories, and symlinks).

    Args:
        ctx: Host context.
        path: Remote path to test.

    Returns:
        ``True`` when the path exists.
    """
    return ctx.connection.run(f"test -e {quote(path)}", hide=True, warn=True).ok


def remote_is_dir(ctx: Context, path: str) -> bool:
    """Check whether a remote path is a directory.

    Args:
        ctx: Host context.
        path: Remote path to test.

    Returns:
        ``True`` when the path is a directory.
    """
    return ctx.connection.run(f"test -d {quote(path)}", hide=True, warn=True).ok


def require_file(ctx: Context, path: str, hint: str | None = None) -> None:
    """Fail unless a remote path is a regular file.

    Args:
        ctx: Host context.
        path: Remote file path.
        hint: Optional remediation text appended to the error.

    Raises:
        DeployError: If the file is missing.
    """
    if not ctx.connection.run(f"test -f {quote(path)}", hide=True, warn=True).ok:
        message = f"Required remote file is missing: {path}"
        if hint:
            message += f"\n{hint}"
        raise DeployError(message)


def command_exists(ctx: Context, command: str) -> bool:
    """Check whether a command is available on the remote ``PATH`` or at an absolute path.

    Args:
        ctx: Host context.
        command: Executable name or absolute path.

    Returns:
        ``True`` when the command can be found.
    """
    return ctx.connection.run(
        f"command -v {quote(command)} >/dev/null 2>&1", hide=True, warn=True
    ).ok


def allow_sudo(ctx: Context) -> bool:
    """Return whether privileged operations are permitted by configuration.

    Args:
        ctx: Host context.

    Returns:
        ``True`` unless ``privileges.allow_sudo`` is false.
    """
    return bool(ctx.config.get("privileges.allow_sudo", True))


def sudo_run(ctx: Context, command: str, **kwargs: Any) -> Result:
    """Run a command with sudo, honoring ``privileges.allow_sudo`` and password settings.

    Args:
        ctx: Host context.
        command: Command line to run as root.
        **kwargs: Extra options forwarded to :meth:`fabric.Connection.sudo`.

    Returns:
        The command result.

    Raises:
        DeployError: If sudo is disabled, including the manual command to run instead.
    """
    if not allow_sudo(ctx):
        raise DeployError(
            "This operation requires sudo, but privileges.allow_sudo is false. "
            f"Run manually as an administrator: sudo {command}"
        )
    password_env = str(ctx.config.get("privileges.sudo_password_env", "DEPLOY_SUDO_PASSWORD"))
    password = os.environ.get(password_env)
    if password:
        kwargs.setdefault("password", password)
    return ctx.connection.sudo(command, **kwargs)


def _directory_writable(ctx: Context, directory: str) -> bool:
    """Return whether the deploy user can write to a remote directory.

    Args:
        ctx: Host context.
        directory: Remote directory to test.

    Returns:
        ``True`` when the directory is writable.
    """
    return ctx.connection.run(f"test -w {quote(directory)}", hide=True, warn=True).ok


def write_remote_file(
    ctx: Context,
    content: str,
    destination: str,
    mode: int = 0o644,
    *,
    allow_sudo_fallback: bool = True,
) -> None:
    """Install a file, escalating only when the destination directory is not writable.

    The sudo path validates an uploaded staging file without following symlinks, then copies
    it into a root-owned temporary file before atomically replacing the destination.

    Args:
        ctx: Host context.
        content: File content.
        destination: Absolute remote destination path.
        mode: Octal file mode to apply.
        allow_sudo_fallback: Permit sudo when the deploy user cannot write the directory.

    Raises:
        DeployError: If the directory is missing or the file cannot be installed.
    """
    c = ctx.connection
    directory = posixpath.dirname(destination) or "."
    if not remote_is_dir(ctx, directory):
        raise DeployError(f"Remote directory does not exist: {directory}")

    if not _directory_writable(ctx, directory):
        if not allow_sudo_fallback:
            raise DeployError(
                f"Cannot write {destination} as the deploy user and sudo fallback is disabled."
            )
        print(f"  sudo required to install {destination}")
        owner = c.run("id -u", hide=True).stdout.strip()
        if not owner.isdecimal():
            raise DeployError("Could not determine the deploy user's remote UID.")
        temp = c.run("mktemp", hide=True).stdout.strip()
        if not temp:
            raise DeployError("Could not create a temporary remote file.")
        script = (
            "import os, shutil, stat, sys, tempfile\n"
            "source, destination, mode, owner = sys.argv[1:]\n"
            "source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n"
            "try:\n"
            "    source_info = os.fstat(source_fd)\n"
            "    if not stat.S_ISREG(source_info.st_mode) or source_info.st_uid != int(owner) "
            "or source_info.st_nlink != 1:\n"
            "        raise OSError('staged source is not a private regular file')\n"
            "    target_fd, staged = tempfile.mkstemp("
            "prefix='.' + os.path.basename(destination) + '.', "
            "dir=os.path.dirname(destination) or '.')\n"
            "    try:\n"
            "        with os.fdopen(source_fd, 'rb') as input_file, "
            "os.fdopen(target_fd, 'wb') as output_file:\n"
            "            source_fd = -1\n"
            "            shutil.copyfileobj(input_file, output_file)\n"
            "            os.fchmod(output_file.fileno(), int(mode, 8))\n"
            "        os.replace(staged, destination)\n"
            "    except BaseException:\n"
            "        os.unlink(staged)\n"
            "        raise\n"
            "finally:\n"
            "    if source_fd >= 0:\n"
            "        os.close(source_fd)\n"
        )
        try:
            c.put(io.BytesIO(content.encode("utf-8")), remote=temp)
            python = str(ctx.config.get("app.python", "python3"))
            command = (
                f"{quote(python)} -c {quote(script)} {quote(temp)} {quote(destination)} "
                f"{quote(f'{mode:o}')} {owner}"
            )
            sudo_run(ctx, command, hide=True)
        finally:
            c.run(f"rm -f -- {quote(temp)}", hide=True, warn=True)
        return

    temp = c.run("mktemp", hide=True).stdout.strip()
    if not temp:
        raise DeployError("Could not create a temporary remote file.")
    try:
        c.put(io.BytesIO(content.encode("utf-8")), remote=temp)
        c.run(f"chmod {mode:o} {quote(temp)}", hide=True)
        c.run(f"install -m {mode:o} {quote(temp)} {quote(destination)}", hide=True)
    finally:
        c.run(f"rm -f {quote(temp)}", hide=True, warn=True)


def write_private_file(ctx: Context, content: str, destination: str) -> None:
    """Atomically create a mode-0600 file without following destination symlinks.

    The content is streamed to a private temporary file in the destination directory
    and moved into place with ``os.replace`` so an existing symlink is replaced rather
    than followed and an interrupted write cannot truncate the live file.

    Args:
        ctx: Host context.
        content: File content, typically secrets.
        destination: Absolute remote destination path.
    """
    c = ctx.connection
    directory = posixpath.dirname(destination)
    if not remote_is_dir(ctx, directory):
        raise DeployError(f"Remote directory does not exist: {directory}")
    script = (
        "import os, sys, tempfile\n"
        "destination = sys.argv[1]\n"
        "directory = os.path.dirname(destination) or '.'\n"
        "data = sys.stdin.buffer.read()\n"
        "fd, temp = tempfile.mkstemp("
        "prefix='.' + os.path.basename(destination) + '.', dir=directory)\n"
        "try:\n"
        "    os.fchmod(fd, 0o600)\n"
        "    with os.fdopen(fd, 'wb') as output:\n"
        "        fd = -1\n"
        "        output.write(data)\n"
        "        output.flush()\n"
        "        os.fsync(output.fileno())\n"
        "    os.replace(temp, destination)\n"
        "except BaseException:\n"
        "    if fd >= 0:\n"
        "        os.close(fd)\n"
        "    try:\n"
        "        os.unlink(temp)\n"
        "    except OSError:\n"
        "        pass\n"
        "    raise\n"
    )
    python = str(ctx.config.get("app.python", "python3"))
    result = c.run(
        f"{quote(python)} -c {quote(script)} {quote(destination)}",
        in_stream=io.StringIO(content),
        hide=True,
        warn=True,
    )
    if result.failed:
        raise DeployError(
            f"Could not write private file {destination}:\n{format_result_error(result)}"
        )


def link_remote(ctx: Context, target: str, link: str) -> None:
    """Create or replace a symlink, escalating only when the parent is not writable.

    Args:
        ctx: Host context.
        target: Symlink target.
        link: Symlink path.
    """
    directory = posixpath.dirname(link)
    command = f"ln -sfn {quote(target)} {quote(link)}"
    if _directory_writable(ctx, directory):
        ctx.connection.run(command, hide=True)
    else:
        print(f"  sudo required to create symlink {link}")
        sudo_run(ctx, command, hide=True)


def atomic_symlink(ctx: Context, target: str, link: str) -> None:
    """Atomically point ``link`` at ``target`` using a staged symlink and rename.

    Args:
        ctx: Host context.
        target: Symlink target.
        link: Symlink path to replace.
    """
    c = ctx.connection
    staged = f"{link}.new"
    c.run(f"rm -f {quote(staged)}", hide=True, warn=True)
    c.run(f"ln -s {quote(target)} {quote(staged)}", hide=True)
    c.run(f"mv -Tf {quote(staged)} {quote(link)}", hide=True)


def current_release(ctx: Context) -> str | None:
    """Return the absolute path of the active release.

    Args:
        ctx: Host context.

    Returns:
        The resolved release directory, or ``None`` when nothing is active.
    """
    c, p = ctx.connection, ctx.paths
    result = c.run(f"readlink -f {quote(p.current)}", hide=True, warn=True)
    if not result.ok:
        return None
    release = result.stdout.strip()
    if not release or not remote_is_dir(ctx, release):
        return None
    return release


def require_current_release(ctx: Context) -> str:
    """Return the active release or fail with an actionable message.

    Args:
        ctx: Host context.

    Returns:
        The resolved release directory.
    """
    release = current_release(ctx)
    if not release:
        raise DeployError(f"No active release at {ctx.paths.current}. Run `deploy` first.")
    return release


def remove_remote(ctx: Context, path: str) -> None:
    """Recursively remove a remote path, ignoring failures.

    Args:
        ctx: Host context.
        path: Remote path to delete.
    """
    ctx.connection.run(f"rm -rf -- {quote(path)}", hide=True, warn=True)


def format_result_error(result: Result) -> str:
    """Combine a failed command's stderr and stdout for error messages.

    Args:
        result: Result returned by a Fabric/Invoke command.

    Returns:
        The trimmed combined output.
    """
    parts = []
    if result.stderr and result.stderr.strip():
        parts.append(result.stderr.strip())
    if result.stdout and result.stdout.strip():
        parts.append(result.stdout.strip())
    return "\n".join(parts)
