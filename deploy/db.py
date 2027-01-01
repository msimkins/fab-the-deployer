# SPDX-License-Identifier: BSD-3-Clause
"""Database maintenance tasks for PostgreSQL, MySQL/MariaDB, and SQLite."""

from __future__ import annotations

import io
import posixpath
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import runtime
from .config import expand_env_references
from .django import django_db_config, ensure_env, resolve_django_path
from .errors import DeployError
from .health import healthcheck
from .remote import (
    Context,
    command_exists,
    current_release,
    ensure_layout,
    format_result_error,
    load_context,
    quote,
    remote_exists,
    remove_remote,
    require_file,
    write_private_file,
)
from .service import service_is_active as app_is_active
from .service import start_service as start_app
from .service import stop_service as stop_app
from .tasking import deployment_task

BACKUP_RE = re.compile(r"\.(dump|sql|sql\.gz|sqlite3|sqlite3\.gz)$")
LABEL_RE = re.compile(r"[^A-Za-z0-9._-]+")
BACKUP_EXTENSIONS = {
    "postgres": "dump",
    "mysql": "sql.gz",
    "sqlite": "sqlite3.gz",
}
ENGINE_ALIASES = {
    "postgres": "django.db.backends.postgresql",
    "postgresql": "django.db.backends.postgresql",
    "pgsql": "django.db.backends.postgresql",
    "mysql": "django.db.backends.mysql",
    "mariadb": "django.db.backends.mysql",
    "sqlite": "django.db.backends.sqlite3",
    "sqlite3": "django.db.backends.sqlite3",
}


def _connection_value(connection: dict[str, Any], name: str) -> Any:
    """Read a connection key case-insensitively.

    Args:
        connection: ``database.connection`` mapping.
        name: Uppercase key name, such as ``NAME``.

    Returns:
        The configured value, or ``None``.
    """
    for key in (name, name.lower(), name.upper()):
        if key in connection:
            return connection[key]
    return None


def _explicit_database(ctx: Context, alias: str) -> dict[str, Any] | None:
    """Build database settings from the optional ``database.connection`` config.

    Args:
        ctx: Host context.
        alias: Django database alias to label the settings with.

    Returns:
        Django-style database settings, or ``None`` when not configured.

    Raises:
        DeployError: If the explicit connection block is incomplete.
    """
    connection = ctx.config.section("database.connection")
    if not connection:
        return None
    connection = expand_env_references(connection)
    if not isinstance(connection, dict):
        raise DeployError("database.connection must be a mapping.")
    engine = str(_connection_value(connection, "ENGINE") or "").strip()
    if not engine:
        raise DeployError("database.connection.engine is required.")
    engine = ENGINE_ALIASES.get(engine.lower(), engine)
    data = {
        "ENGINE": engine,
        "NAME": _connection_value(connection, "NAME"),
        "USER": _connection_value(connection, "USER"),
        "PASSWORD": _connection_value(connection, "PASSWORD"),
        "HOST": _connection_value(connection, "HOST"),
        "PORT": _connection_value(connection, "PORT"),
        "ALIAS": alias,
        "BASE_DIR": _connection_value(connection, "BASE_DIR"),
    }
    if not data["NAME"]:
        raise DeployError("database.connection.name is required.")
    if _backend(data) == "sqlite" and not str(data["NAME"]).startswith("/"):
        data["BASE_DIR"] = data["BASE_DIR"] or current_release(ctx)
    return data


def database_config(ctx: Context, requested_alias: str = "") -> tuple[dict[str, Any], str]:
    """Resolve database settings from deploy.yaml overrides or Django's ``DATABASES``.

    Args:
        ctx: Host context.
        requested_alias: Alias from the command line; defaults to ``database.alias``.

    Returns:
        A ``(settings, source_description)`` tuple.
    """
    alias = requested_alias or str(ctx.config.get("database.alias", "default"))
    explicit = _explicit_database(ctx, alias)
    if explicit is not None:
        return explicit, "deploy.yaml database.connection"
    try:
        return django_db_config(ctx, alias), f"Django settings DATABASES[{alias!r}]"
    except DeployError as exc:
        raise DeployError(
            f"Could not auto-detect database settings for alias {alias!r}. "
            "Check the active release and shared/.env, or declare database.connection "
            "in deploy.yaml.\n"
            f"{exc}"
        ) from exc


def _backend(database: dict[str, Any]) -> str:
    """Map a Django database engine to a maintenance backend.

    Args:
        database: Django-style database settings.

    Returns:
        One of ``postgres``, ``mysql``, or ``sqlite``.
    """
    engine = str(database.get("ENGINE") or "")
    if "postgresql" in engine or "postgis" in engine:
        return "postgres"
    if "sqlite3" in engine:
        return "sqlite"
    if "mysql" in engine or "mariadb" in engine:
        return "mysql"
    raise DeployError(
        f"Unsupported database engine {engine!r}. Supported: PostgreSQL, MySQL/MariaDB, SQLite."
    )


def _sqlite_path(database: dict[str, Any]) -> str:
    """Return the absolute SQLite database file path.

    Args:
        database: Django-style database settings.

    Returns:
        The resolved database file path.
    """
    name = resolve_django_path(database.get("NAME"), database.get("BASE_DIR"))
    if not name:
        raise DeployError("SQLite database NAME is empty.")
    return name


def _database_label(database: dict[str, Any]) -> str:
    """Return a file-name-safe label for a database.

    Args:
        database: Django-style database settings.

    Returns:
        A sanitized database name or alias.
    """
    raw = str(database.get("NAME") or database.get("ALIAS") or "database")
    label = LABEL_RE.sub("-", raw).strip("-.")
    return label or "database"


def _timestamp() -> str:
    """Return a UTC timestamp suitable for backup and temporary file names.

    Returns:
        A ``YYYYmmdd-HHMMSS`` timestamp.
    """
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def _clean_label(label: str) -> str:
    """Sanitize a user-supplied backup label.

    Args:
        label: Raw label from the command line.

    Returns:
        A safe label, or an empty string when no label was given.
    """
    cleaned = LABEL_RE.sub("-", label).strip("-.")
    if label and not cleaned:
        raise DeployError(f"Invalid backup label: {label!r}")
    return cleaned


def _backup_files(ctx: Context) -> list[str]:
    """List recognized backup files, newest first.

    Args:
        ctx: Host context.

    Returns:
        Backup file names without directory components.
    """
    result = ctx.connection.run(
        f"find {quote(ctx.paths.backups)} -maxdepth 1 -type f -printf '%f\\n'",
        hide=True,
        warn=True,
    )
    if not result.ok:
        return []
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return sorted(
        (name for name in names if BACKUP_RE.search(name) and "/" not in name),
        reverse=True,
    )


def _resolve_backup_name(name: str) -> str:
    """Validate a backup file name or absolute path.

    Args:
        name: User-supplied backup name or path.

    Returns:
        A normalized file name or absolute path.
    """
    candidate = name.strip()
    if not candidate:
        raise DeployError("Pass a backup name (see `db-backups`) or --latest.")
    if candidate.startswith("/"):
        return posixpath.normpath(candidate)
    if "/" in candidate or candidate in {".", ".."}:
        raise DeployError("Backup name must be a file name, not a path.")
    return candidate


def _backup_path(ctx: Context, name: str) -> str:
    """Resolve an absolute path or a backup directory file name.

    Args:
        ctx: Host context.
        name: Absolute path or backup file name.

    Returns:
        The remote backup path.
    """
    if name.startswith("/"):
        return name
    return posixpath.join(ctx.paths.backups, name)


def _require_binary(ctx: Context, key: str, default: str) -> str:
    """Return a configured database client executable, failing when it is absent.

    Args:
        ctx: Host context.
        key: ``database.*`` config key naming the executable.
        default: Fallback executable name.

    Returns:
        The executable name or path.
    """
    configured = str(ctx.config.get(f"database.{key}", default))
    if not command_exists(ctx, configured):
        raise DeployError(
            f"Required database client {configured!r} was not found on the server. "
            f"Install the database client tools or set database.{key}."
        )
    return configured


def _connection_arguments(database: dict[str, Any]) -> list[str]:
    """Build PostgreSQL client host, port, and user arguments.

    Args:
        database: Django-style database settings.

    Returns:
        Argument list entries that still require shell quoting.
    """
    arguments: list[str] = []
    host = database.get("HOST")
    port = database.get("PORT")
    user = database.get("USER")
    if host:
        arguments.extend(["-h", str(host)])
    if port:
        arguments.extend(["-p", str(port)])
    if user:
        arguments.extend(["-U", str(user)])
    return arguments


def _write_pgpass(ctx: Context, database: dict[str, Any]) -> str | None:
    """Write a temporary mode-0600 ``PGPASSFILE`` for PostgreSQL clients.

    Args:
        ctx: Host context.
        database: Django-style database settings.

    Returns:
        The temporary file path, or ``None`` when no password is configured.
    """
    password = database.get("PASSWORD")
    if not password:
        return None
    host = str(database.get("HOST") or "localhost")
    if host.startswith("/"):
        host = "localhost"
    port = str(database.get("PORT") or "*")
    name = str(database.get("NAME") or "*")
    user = str(database.get("USER") or "*")
    fields = [host, port, name, user, str(password)]
    if any("\n" in field or "\r" in field for field in fields):
        raise DeployError("Database connection values cannot contain newlines.")
    escaped = [field.replace("\\", "\\\\").replace(":", "\\:") for field in fields]
    path = posixpath.join(ctx.paths.tmp, f".pgpass-{_timestamp()}")
    write_private_file(ctx, ":".join(escaped) + "\n", path)
    return path


def _write_mysql_defaults(ctx: Context, database: dict[str, Any]) -> str:
    """Write a temporary mode-0600 MySQL client option file.

    Args:
        ctx: Host context.
        database: Django-style database settings.

    Returns:
        The temporary option file path.
    """

    def option(value: str) -> str:
        """Escape one MySQL option-file value.

        Args:
            value: Raw option value.

        Returns:
            An escaped value for a double-quoted option.
        """
        return value.replace("\\", "\\\\").replace('"', '\\"')

    lines = ["[client]"]
    for key, value in (
        ("user", database.get("USER")),
        ("password", database.get("PASSWORD")),
        ("host", database.get("HOST")),
        ("port", database.get("PORT")),
    ):
        if value:
            text = str(value)
            if "\n" in text or "\r" in text:
                raise DeployError(f"Database {key} cannot contain newlines.")
            lines.append(f'{key}="{option(text)}"')
    path = posixpath.join(ctx.paths.tmp, f".mysql-{_timestamp()}.cnf")
    write_private_file(ctx, "\n".join(lines) + "\n", path)
    return path


def _backup_destination(ctx: Context, database: dict[str, Any], label: str) -> tuple[str, str]:
    """Return the backup path and backend for a database.

    Args:
        ctx: Host context.
        database: Django-style database settings.
        label: Optional label included in the file name.

    Returns:
        A ``(destination, backend)`` tuple.
    """
    backend = _backend(database)
    db_label = _database_label(database)
    suffix = f"_{_clean_label(label)}" if label else ""
    filename = f"{db_label}_{_timestamp()}{suffix}.{BACKUP_EXTENSIONS[backend]}"
    return posixpath.join(ctx.paths.backups, filename), backend


def _create_postgres_backup(
    ctx: Context, database: dict[str, Any], destination: str, pgpass: str | None
) -> None:
    """Dump a PostgreSQL database in custom format.

    Args:
        ctx: Host context.
        database: Django-style database settings.
        destination: Remote backup file path.
        pgpass: Optional temporary password file.
    """
    pg_dump = _require_binary(ctx, "pg_dump", "pg_dump")
    name = str(database.get("NAME") or "")
    if not name:
        raise DeployError("PostgreSQL database NAME is empty.")
    arguments = ["--format=custom", "--no-owner", "--no-acl", "--file", destination]
    arguments.extend(_connection_arguments(database))
    arguments.append(name)
    prefix = f"PGPASSFILE={quote(pgpass)} " if pgpass else ""
    command = f"{prefix}{quote(pg_dump)} " + " ".join(quote(argument) for argument in arguments)
    result = ctx.connection.run(command, hide=False, warn=True)
    if result.failed:
        remove_remote(ctx, destination)
        raise DeployError(f"pg_dump failed:\n{format_result_error(result)}")


def _create_mysql_backup(
    ctx: Context, database: dict[str, Any], destination: str, defaults_file: str
) -> None:
    """Dump and gzip a MySQL/MariaDB database.

    Args:
        ctx: Host context.
        database: Django-style database settings.
        destination: Remote compressed backup path.
        defaults_file: Temporary MySQL option file with credentials.
    """
    mysqldump = _require_binary(ctx, "mysqldump", "mysqldump")
    name = str(database.get("NAME") or "")
    if not name:
        raise DeployError("MySQL database NAME is empty.")
    temporary = destination + ".sql.tmp"
    command = (
        f"{quote(mysqldump)} --defaults-extra-file={quote(defaults_file)} "
        "--single-transaction --quick --routines --triggers --no-tablespaces "
        f"--default-character-set=utf8mb4 {quote(name)} > {quote(temporary)}"
    )
    result = ctx.connection.run(command, hide=False, warn=True)
    if result.failed:
        remove_remote(ctx, temporary)
        raise DeployError(f"mysqldump failed:\n{format_result_error(result)}")
    result = ctx.connection.run(
        f"gzip -c {quote(temporary)} > {quote(destination)} && rm -f {quote(temporary)}",
        hide=True,
        warn=True,
    )
    if result.failed:
        remove_remote(ctx, temporary)
        remove_remote(ctx, destination)
        raise DeployError(f"Could not compress MySQL backup:\n{format_result_error(result)}")


def _create_sqlite_backup(ctx: Context, database: dict[str, Any], destination: str) -> None:
    """Back up SQLite using Python's online backup API, then gzip it.

    Args:
        ctx: Host context.
        database: Django-style database settings.
        destination: Remote compressed backup path.
    """
    path = _sqlite_path(database)
    require_file(ctx, path, "Check DATABASES['default']['NAME'] for the SQLite database.")
    python = runtime.venv_python(ctx)
    require_file(ctx, python, "Run `deploy` first to create the application environment.")
    temporary = destination + ".tmp"
    script = (
        "import sqlite3, sys\n"
        "source = sqlite3.connect(sys.argv[1])\n"
        "target = sqlite3.connect(sys.argv[2])\n"
        "source.backup(target)\n"
        "target.close()\n"
        "source.close()\n"
    )
    result = ctx.connection.run(
        f"{quote(python)} -c {quote(script)} {quote(path)} {quote(temporary)}",
        hide=True,
        warn=True,
    )
    if result.failed:
        remove_remote(ctx, temporary)
        raise DeployError(f"SQLite backup failed:\n{format_result_error(result)}")
    result = ctx.connection.run(
        f"gzip -c {quote(temporary)} > {quote(destination)} && rm -f {quote(temporary)}",
        hide=True,
        warn=True,
    )
    if result.failed:
        remove_remote(ctx, temporary)
        remove_remote(ctx, destination)
        raise DeployError(f"Could not compress SQLite backup:\n{format_result_error(result)}")


def _verify_backup(ctx: Context, source: str, backend: str) -> None:
    """Verify that a backup file is non-empty and structurally readable.

    PostgreSQL custom dumps are listed with ``pg_restore --list``, gzip-compressed
    backups are tested with ``gzip -t``, and SQLite backups run ``PRAGMA integrity_check``.

    Args:
        ctx: Host context.
        source: Remote backup path.
        backend: ``postgres``, ``mysql``, or ``sqlite``.

    Raises:
        DeployError: If the backup is missing, empty, or fails verification.
    """
    nonempty = ctx.connection.run(f"test -s {quote(source)}", hide=True, warn=True)
    if nonempty.failed:
        raise DeployError(f"Backup file is missing or empty: {source}")
    if backend == "postgres" and source.endswith(".dump"):
        pg_restore = _require_binary(ctx, "pg_restore", "pg_restore")
        result = ctx.connection.run(
            f"{quote(pg_restore)} --list {quote(source)} > /dev/null",
            hide=True,
            warn=True,
        )
        if result.failed:
            raise DeployError(
                f"pg_restore could not read backup {source}:\n{format_result_error(result)}"
            )
        return
    if backend == "sqlite":
        temporary: str | None = None
        sqlite_file = source
        try:
            if source.endswith(".gz"):
                temporary = posixpath.join(ctx.paths.tmp, f".verify-{_timestamp()}.sqlite3")
                _gunzip_to(ctx, source, temporary)
                sqlite_file = temporary
            python = str(ctx.config.get("app.python", "python3"))
            script = (
                "import sqlite3, sys\n"
                "connection = sqlite3.connect(sys.argv[1])\n"
                "result = connection.execute('PRAGMA integrity_check').fetchone()[0]\n"
                "connection.close()\n"
                "print(result)\n"
                "raise SystemExit(0 if result == 'ok' else 1)\n"
            )
            check = ctx.connection.run(
                f"{quote(python)} -c {quote(script)} {quote(sqlite_file)}",
                hide=True,
                warn=True,
            )
            if check.failed or check.stdout.strip() != "ok":
                raise DeployError(
                    "SQLite backup failed an integrity check: "
                    f"{check.stdout.strip() or format_result_error(check)}"
                )
        finally:
            if temporary:
                remove_remote(ctx, temporary)
        return
    if source.endswith(".gz"):
        result = ctx.connection.run(f"gzip -t {quote(source)}", hide=True, warn=True)
        if result.failed:
            raise DeployError(
                f"gzip could not read backup {source}:\n{format_result_error(result)}"
            )


def _perform_backup(
    ctx: Context,
    alias: str,
    label: str = "",
    keep: int | None = None,
    *,
    verify: bool = True,
) -> str:
    """Run a backup for a database alias and prune older backups.

    Args:
        ctx: Host context.
        alias: Django database alias.
        label: Optional label included in the file name.
        keep: Number of backups to retain; negative values disable pruning.
        verify: Verify the new backup before pruning old ones.

    Returns:
        The remote backup path.
    """
    ensure_layout(ctx)
    ensure_env(ctx, quiet=True)
    database, _ = database_config(ctx, alias)
    destination, backend = _backup_destination(ctx, database, label)
    pgpass = _write_pgpass(ctx, database) if backend == "postgres" else None
    mysql_defaults = _write_mysql_defaults(ctx, database) if backend == "mysql" else None
    try:
        print(f"Backing up {backend} database {database.get('NAME')} to {destination}.")
        if backend == "postgres":
            _create_postgres_backup(ctx, database, destination, pgpass)
        elif backend == "mysql":
            assert mysql_defaults is not None
            _create_mysql_backup(ctx, database, destination, mysql_defaults)
        else:
            _create_sqlite_backup(ctx, database, destination)
        ctx.connection.run(f"chmod 600 {quote(destination)}", hide=True)
        size = ctx.connection.run(
            f"ls -lh {quote(destination)}", hide=True, warn=True
        ).stdout.strip()
        print(size or destination)
    finally:
        if pgpass:
            ctx.connection.run(f"rm -f {quote(pgpass)}", hide=True, warn=True)
        if mysql_defaults:
            ctx.connection.run(f"rm -f {quote(mysql_defaults)}", hide=True, warn=True)

    if verify:
        _verify_backup(ctx, destination, backend)
        print(f"Verified backup {destination}")

    keep_count = int(keep if keep is not None else ctx.config.get("database.backup_keep", 14))
    if keep_count >= 0:
        _prune_matching(ctx, max(1, keep_count), prefix=f"{_database_label(database)}_")
    return destination


def _prune_matching(ctx: Context, keep: int, prefix: str = "") -> None:
    """Delete backups older than the newest ``keep`` entries.

    Args:
        ctx: Host context.
        keep: Number of newest backups to retain.
        prefix: Optional file name prefix filter, such as a database name.
    """
    names = _backup_files(ctx)
    if prefix:
        names = [name for name in names if name.startswith(prefix)]
    for name in names[keep:]:
        remove_remote(ctx, posixpath.join(ctx.paths.backups, name))
        print(f"Pruned old backup {name}")


def _gunzip_to(ctx: Context, source: str, destination: str) -> None:
    """Decompress a gzip file to a remote path.

    Args:
        ctx: Host context.
        source: Remote gzip file.
        destination: Remote decompressed output path.
    """
    result = ctx.connection.run(
        f"gzip -dc {quote(source)} > {quote(destination)}", hide=True, warn=True
    )
    if result.failed:
        remove_remote(ctx, destination)
        raise DeployError(f"Could not decompress {source}:\n{format_result_error(result)}")


def _restore_postgres(
    ctx: Context, database: dict[str, Any], source: str, pgpass: str | None
) -> None:
    """Restore PostgreSQL from a custom dump or plain SQL file.

    Args:
        ctx: Host context.
        database: Django-style database settings.
        source: Remote backup path (``.dump``, ``.sql``, or ``.sql.gz``).
        pgpass: Optional temporary password file.
    """
    name = str(database.get("NAME") or "")
    if not name:
        raise DeployError("PostgreSQL database NAME is empty.")
    arguments = _connection_arguments(database)
    prefix = f"PGPASSFILE={quote(pgpass)} " if pgpass else ""
    temporary: str | None = None
    if source.endswith(".dump"):
        pg_restore = _require_binary(ctx, "pg_restore", "pg_restore")
        command = (
            f"{prefix}{quote(pg_restore)} --clean --if-exists --no-owner --no-acl "
            f"--dbname={quote(name)} "
            + " ".join(quote(argument) for argument in arguments)
            + f" {quote(source)}"
        )
    else:
        psql = _require_binary(ctx, "psql", "psql")
        sql_file = source
        if source.endswith(".gz"):
            temporary = posixpath.join(ctx.paths.tmp, f".restore-{_timestamp()}.sql")
            _gunzip_to(ctx, source, temporary)
            sql_file = temporary
        command = (
            f"{prefix}{quote(psql)} -X -v ON_ERROR_STOP=1 -P pager=off "
            + " ".join(quote(argument) for argument in arguments)
            + f" -d {quote(name)} -f {quote(sql_file)}"
        )
    try:
        result = ctx.connection.run(command, hide=False, warn=True)
        if result.failed:
            raise DeployError(f"PostgreSQL restore failed:\n{format_result_error(result)}")
    finally:
        if temporary:
            remove_remote(ctx, temporary)


def _restore_mysql(ctx: Context, database: dict[str, Any], source: str, defaults_file: str) -> None:
    """Restore MySQL/MariaDB from plain or gzipped SQL.

    Args:
        ctx: Host context.
        database: Django-style database settings.
        source: Remote backup path.
        defaults_file: Temporary MySQL option file with credentials.
    """
    mysql = _require_binary(ctx, "mysql", "mysql")
    name = str(database.get("NAME") or "")
    if not name:
        raise DeployError("MySQL database NAME is empty.")
    temporary: str | None = None
    sql_file = source
    if source.endswith(".gz"):
        temporary = posixpath.join(ctx.paths.tmp, f".restore-{_timestamp()}.sql")
        _gunzip_to(ctx, source, temporary)
        sql_file = temporary
    command = (
        f"{quote(mysql)} --defaults-extra-file={quote(defaults_file)} {quote(name)} "
        f"< {quote(sql_file)}"
    )
    try:
        result = ctx.connection.run(command, hide=False, warn=True)
        if result.failed:
            raise DeployError(f"MySQL restore failed:\n{format_result_error(result)}")
    finally:
        if temporary:
            remove_remote(ctx, temporary)


def _restore_sqlite(ctx: Context, database: dict[str, Any], source: str) -> None:
    """Verify and atomically replace a SQLite database file.

    Args:
        ctx: Host context.
        database: Django-style database settings.
        source: Remote backup path.
    """
    database_path = _sqlite_path(database)
    directory = posixpath.dirname(database_path)
    if not remote_exists(ctx, directory):
        raise DeployError(f"SQLite database directory does not exist: {directory}")
    python = runtime.venv_python(ctx)
    temporary = posixpath.join(ctx.paths.tmp, f".restore-{_timestamp()}.sqlite3")
    staged = database_path + f".restore-{_timestamp()}"
    try:
        if source.endswith(".gz"):
            _gunzip_to(ctx, source, temporary)
        else:
            result = ctx.connection.run(
                f"cp {quote(source)} {quote(temporary)}", hide=True, warn=True
            )
            if result.failed:
                raise DeployError(f"Could not copy SQLite backup:\n{format_result_error(result)}")
        integrity_script = (
            "import sqlite3, sys; "
            "c = sqlite3.connect(sys.argv[1]); "
            'print(c.execute("PRAGMA integrity_check").fetchone()[0]); '
            "c.close()"
        )
        check = ctx.connection.run(
            f"{quote(python)} -c {quote(integrity_script)} {quote(temporary)}",
            hide=True,
            warn=True,
        )
        if not check.ok or check.stdout.strip() != "ok":
            raise DeployError(
                "The SQLite backup failed an integrity check: "
                f"{check.stdout.strip() or format_result_error(check)}"
            )
        ctx.connection.run(
            f"cp {quote(temporary)} {quote(staged)} && chmod 600 {quote(staged)}",
            hide=True,
        )
        ctx.connection.run(
            f"rm -f {quote(database_path + '-wal')} {quote(database_path + '-shm')} "
            f"&& mv -f {quote(staged)} {quote(database_path)}",
            hide=True,
            warn=True,
        )
    finally:
        remove_remote(ctx, temporary)
        remove_remote(ctx, staged)


def _safe_service_active(ctx: Context) -> bool:
    """Return whether the app service is active, tolerating systemd failures.

    Args:
        ctx: Host context.

    Returns:
        ``True`` when the service was verified to be active.
    """
    try:
        return app_is_active(ctx)
    except Exception:
        return False


def _service_cleanup(ctx: Context, was_active: bool, pgpass: str | None, mysql: str | None) -> None:
    """Remove temporary credential files and restart a stopped app.

    Args:
        ctx: Host context.
        was_active: Whether the app was stopped for the operation.
        pgpass: PostgreSQL password file to delete.
        mysql: MySQL option file to delete.
    """
    if pgpass:
        ctx.connection.run(f"rm -f {quote(pgpass)}", hide=True, warn=True)
    if mysql:
        ctx.connection.run(f"rm -f {quote(mysql)}", hide=True, warn=True)
    if was_active:
        print("Starting the application after restore.")
        start_app(ctx)


@deployment_task
def db_backup(
    c: Context,
    label: str = "",
    keep: str | None = None,
    database: str = "",
    verify: bool = True,
) -> None:
    """Create a compressed PostgreSQL/MySQL/SQLite backup under shared/backups."""
    ctx = load_context(c)
    path = _perform_backup(ctx, database, label=label, keep=keep, verify=verify)
    print(f"Backup complete: {path}")


@deployment_task
def db_backups(c: Context) -> None:
    """List database backup files (newest first)."""
    ctx = load_context(c)
    names = _backup_files(ctx)
    if not names:
        print("No backups found.")
        return
    print(f"{'Modified':<17} {'Size':>10}  Name")
    for name in names:
        result = ctx.connection.run(
            f"find {quote(ctx.paths.backups)} -maxdepth 1 -type f -name {quote(name)} "
            "-printf '%TY-%Tm-%Td %TH:%TM %s'",
            hide=True,
            warn=True,
        )
        fields = result.stdout.strip().split()
        if len(fields) >= 3 and fields[-1].isdigit():  # noqa: PLR2004
            modified = " ".join(fields[:2])
            size = int(fields[-1])
            print(f"{modified:<17} {size:>10}  {name}")
        else:
            print(f"{'':<17} {'':>10}  {name}")


@deployment_task
def db_download(c: Context, name: str, local: str = "") -> None:
    """Download a backup from the server (default: ./backups/<name>)."""
    ctx = load_context(c)
    resolved = _resolve_backup_name(name)
    remote_path = _backup_path(ctx, resolved)
    filename = posixpath.basename(remote_path)
    require_file(ctx, remote_path, "See `db-backups`.")
    destination = Path(local).expanduser() if local else Path.cwd() / "backups" / filename
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    ctx.connection.get(remote=remote_path, local=str(destination))
    destination.chmod(0o600)
    print(f"Downloaded {remote_path} -> {destination}")


@deployment_task
def db_upload(c: Context, local: str) -> None:
    """Upload a local file into shared/backups for later restore."""
    ctx = load_context(c)
    source = Path(local).expanduser().resolve()
    if not source.is_file():
        raise DeployError(f"Local backup does not exist: {source}")
    ensure_layout(ctx)
    remote_path = posixpath.join(ctx.paths.backups, source.name)
    ctx.connection.put(local=str(source), remote=remote_path)
    ctx.connection.run(f"chmod 600 {quote(remote_path)}", hide=True)
    print(f"Uploaded {source} -> {remote_path}")


def _resolve_restore_source(
    ctx: Context, name: str, latest: bool, database: str
) -> tuple[dict[str, Any], str, str]:
    """Resolve a backup file and its database backend for verification or restore.

    Args:
        ctx: Host context.
        name: Backup file name or absolute path.
        latest: Select the newest backup for the database instead of ``name``.
        database: Django database alias override.

    Returns:
        A ``(database_settings, backend, source)`` tuple.
    """
    db_settings, _ = database_config(ctx, database)
    backend = _backend(db_settings)
    if latest:
        prefix = f"{_database_label(db_settings)}_"
        matching = [item for item in _backup_files(ctx) if item.startswith(prefix)]
        if not matching:
            raise DeployError(f"No backups are available for database {db_settings.get('NAME')}.")
        name = matching[0]
    if not name:
        raise DeployError("Pass a backup name or --latest.")
    source = _backup_path(ctx, _resolve_backup_name(name))
    require_file(ctx, source, "See `db-backups` or upload a backup with `db-upload`.")
    return db_settings, backend, source


@deployment_task
def db_verify(
    c: Context,
    name: str = "",
    latest: bool = False,
    database: str = "",
) -> None:
    """Verify a backup file without restoring it."""
    ctx = load_context(c)
    ensure_layout(ctx)
    _, backend, source = _resolve_restore_source(ctx, name, latest, database)
    _verify_backup(ctx, source, backend)
    print(f"Backup OK: {source}")


def _report_restore_dry_run(
    ctx: Context,
    source: str,
    backend: str,
    database_settings: dict[str, Any],
    *,
    safety: bool,
    stop_service: bool,
) -> None:
    """Print a restore plan and verify the backup without changing anything.

    Args:
        ctx: Host context.
        source: Remote backup path.
        backend: Database backend.
        database_settings: Django-style database settings.
        safety: Whether a safety backup would be created.
        stop_service: Whether the service would be stopped.
    """
    print(
        f"Dry run: would restore {backend} database {database_settings.get('NAME')} from {source}."
    )
    print(f"Safety backup: {'yes' if safety else 'no'}")
    print(f"Stop service during restore: {'yes' if stop_service else 'no'}")
    _verify_backup(ctx, source, backend)
    print("Backup verification passed; nothing was changed.")


@deployment_task
def db_restore(
    c: Context,
    name: str = "",
    latest: bool = False,
    confirm: bool = False,
    safety: bool = True,
    stop_service: bool = True,
    database: str = "",
    dry_run: bool = False,
) -> None:
    """Restore a backup; requires --confirm. Creates a pre-restore safety backup."""
    ctx = load_context(c)
    ensure_layout(ctx)
    db_settings, backend, source = _resolve_restore_source(ctx, name, latest, database)
    if dry_run:
        _report_restore_dry_run(
            ctx, source, backend, db_settings, safety=safety, stop_service=stop_service
        )
        return
    if not confirm:
        raise DeployError(
            "Database restore is destructive and requires --confirm. A safety backup is "
            "created first unless --no-safety is passed."
        )

    if safety:
        print("Creating a pre-restore safety backup.")
        _perform_backup(ctx, db_settings.get("ALIAS", "default"), label="pre-restore", keep=-1)
    if backend == "sqlite" and not stop_service:
        print("WARNING: restoring SQLite while the app is running can corrupt the database.")

    was_active = _safe_service_active(ctx) if stop_service else False
    if was_active:
        print("Stopping the application before restore.")
        stop_app(ctx)
    pgpass = _write_pgpass(ctx, db_settings) if backend == "postgres" else None
    mysql_defaults = _write_mysql_defaults(ctx, db_settings) if backend == "mysql" else None
    try:
        print(f"Restoring {backend} database {db_settings.get('NAME')} from {source}.")
        if backend == "postgres":
            _restore_postgres(ctx, db_settings, source, pgpass)
        elif backend == "mysql":
            assert mysql_defaults is not None
            _restore_mysql(ctx, db_settings, source, mysql_defaults)
        else:
            _restore_sqlite(ctx, db_settings, source)
        print("Restore completed.")
    finally:
        _service_cleanup(ctx, was_active, pgpass, mysql_defaults)
    if was_active:
        healthcheck(ctx, required=False)


def _query_command(ctx: Context, database: dict[str, Any], backend: str, mysql: str | None) -> str:
    """Build the remote command that executes SQL from stdin.

    Args:
        ctx: Host context.
        database: Django-style database settings.
        backend: Backend returned by :func:`_backend`.
        mysql: Temporary MySQL option file, when applicable.

    Returns:
        A shell command reading SQL from standard input.
    """
    name = str(database.get("NAME") or "")
    if backend == "postgres":
        psql = _require_binary(ctx, "psql", "psql")
        arguments = " ".join(quote(argument) for argument in _connection_arguments(database))
        return f"{quote(psql)} -X -v ON_ERROR_STOP=1 -P pager=off {arguments} -d {quote(name)}"
    if backend == "mysql":
        mysql_client = _require_binary(ctx, "mysql", "mysql")
        assert mysql is not None
        return f"{quote(mysql_client)} --table --defaults-extra-file={quote(mysql)} {quote(name)}"
    script = (
        "import sqlite3, sys\n"
        "connection = sqlite3.connect(sys.argv[1])\n"
        "cursor = connection.execute(sys.stdin.read())\n"
        "if cursor.description:\n"
        "    print(' | '.join(column[0] for column in cursor.description))\n"
        "    for row in cursor.fetchall():\n"
        "        print(' | '.join('' if value is None else str(value) for value in row))\n"
        "else:\n"
        "    connection.commit()\n"
        "    print('OK')\n"
        "connection.close()\n"
    )
    return f"{quote(runtime.venv_python(ctx))} -c {quote(script)} {quote(_sqlite_path(database))}"


@deployment_task
def db_query(c: Context, sql: str = "", file: str = "", database: str = "") -> None:
    """Run a SQL query (--sql) or a local SQL file (--file) against a Django database."""
    ctx = load_context(c)
    ensure_layout(ctx)
    if bool(sql) == bool(file):
        raise DeployError("Pass exactly one of --sql or --file.")
    if file:
        local_file = Path(file).expanduser().resolve()
        if not local_file.is_file():
            raise DeployError(f"Local SQL file does not exist: {local_file}")
        sql = local_file.read_text(encoding="utf-8")
    if not sql.strip():
        raise DeployError("The SQL query is empty.")

    database_values, _ = database_config(ctx, database)
    backend = _backend(database_values)
    ensure_env(ctx, quiet=True)
    pgpass = _write_pgpass(ctx, database_values) if backend == "postgres" else None
    mysql_defaults = _write_mysql_defaults(ctx, database_values) if backend == "mysql" else None
    try:
        command = _query_command(ctx, database_values, backend, mysql_defaults)
        prefix = f"PGPASSFILE={quote(pgpass)} " if pgpass else ""
        result = ctx.connection.run(
            f"{prefix}{command}", in_stream=io.StringIO(sql), hide=False, warn=True
        )
        if result.failed:
            raise DeployError(f"Database query failed:\n{format_result_error(result)}")
    finally:
        if pgpass:
            ctx.connection.run(f"rm -f {quote(pgpass)}", hide=True, warn=True)
        if mysql_defaults:
            ctx.connection.run(f"rm -f {quote(mysql_defaults)}", hide=True, warn=True)


@deployment_task
def db_info(c: Context, database: str = "") -> None:
    """Show detected database settings and their source (never the password)."""
    ctx = load_context(c)
    data, source = database_config(ctx, database)
    print(f"Source: {source}")
    print(f"Alias:  {data.get('ALIAS')}")
    print(f"Engine: {str(data.get('ENGINE') or '').rsplit('.', 1)[-1]}")
    print(f"Name:   {data.get('NAME')}")
    print(f"Host:   {data.get('HOST') or '(local socket/default)'}")
    print(f"Port:   {data.get('PORT') or '(default)'}")
    print(f"User:   {data.get('USER') or '(default)'}")


@deployment_task
def db_prune(c: Context, keep: int = 7) -> None:
    """Delete old backups, keeping the newest N files."""
    ctx = load_context(c)
    if int(keep) < 0:
        raise DeployError("--keep must be zero or greater.")
    _prune_matching(ctx, int(keep))
