# SPDX-License-Identifier: BSD-3-Clause
"""Housekeeping tasks for old logs, release sizes, and disk space checks."""

from __future__ import annotations

from .app import _active_release_name, _list_releases
from .errors import DeployError
from .remote import (
    Context,
    load_context,
    quote,
    remote_exists,
    remove_remote,
)
from .tasking import deployment_task

KIB = 1024
MAX_PERCENT = 100


def _du_kib(ctx: Context, path: str) -> int:
    """Return the disk usage of a remote path in kibibytes.

    Args:
        ctx: Host context.
        path: Remote path to measure.

    Returns:
        Used size in KiB, or ``0`` when the path is missing.
    """
    if not remote_exists(ctx, path):
        return 0
    result = ctx.connection.run(f"du -sk {quote(path)}", hide=True, warn=True)
    if result.failed:
        return 0
    fields = result.stdout.strip().split()
    if not fields or not fields[0].isdigit():
        return 0
    return int(fields[0])


def _format_size(kib: int) -> str:
    """Format a size in kibibytes for display.

    Args:
        kib: Size in KiB.

    Returns:
        A human-readable size string.
    """
    if kib >= KIB * KIB:
        return f"{kib / (KIB * KIB):.2f} GiB"
    if kib >= KIB:
        return f"{kib / KIB:.1f} MiB"
    return f"{kib} KiB"


@deployment_task
def logs_prune(c: Context, days: int = 14) -> None:
    """Delete rotated log files older than the given number of days."""
    ctx = load_context(c)
    if int(days) < 0:
        raise DeployError("--days must be zero or greater.")
    result = ctx.connection.run(
        f"find {quote(ctx.paths.logs)} -maxdepth 1 -type f "
        "\\( -name '*log.*' -o -name '*.gz' -o -name '*.old' \\) "
        f"-mtime +{int(days)} -print",
        hide=True,
        warn=True,
    )
    if not result.ok:
        raise DeployError("Could not inspect the logs directory.")
    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not names:
        print(f"No rotated log files older than {int(days)} days.")
        return
    for path in names:
        remove_remote(ctx, path)
        print(f"Removed old log {path}")
    print(f"Removed {len(names)} old log file(s).")


@deployment_task
def releases_size(c: Context) -> None:
    """Show disk usage for releases and database backups."""
    ctx = load_context(c)
    names = _list_releases(ctx)
    active = _active_release_name(ctx)
    total = 0
    if names:
        print(f"{'Size':>10}  Release")
        for name in names:
            kib = _du_kib(ctx, ctx.paths.release(name))
            total += kib
            marker = " *" if name == active else ""
            print(f"{_format_size(kib):>10}  {name}{marker}")
        print(f"{_format_size(total):>10}  Total releases")
    else:
        print("No releases deployed.")
    backups = _du_kib(ctx, ctx.paths.backups)
    logs = _du_kib(ctx, ctx.paths.logs)
    print(f"{_format_size(backups):>10}  Backups ({ctx.paths.backups})")
    print(f"{_format_size(logs):>10}  Logs ({ctx.paths.logs})")


@deployment_task
def disk_check(c: Context, warn_percent: int = 85, min_free_mb: int = 512) -> None:
    """Check free space on the deployment filesystem and fail on low disk."""
    ctx = load_context(c)
    if not 1 <= int(warn_percent) <= MAX_PERCENT:
        raise DeployError("--warn-percent must be between 1 and 100.")
    if int(min_free_mb) < 0:
        raise DeployError("--min-free-mb must be zero or greater.")
    result = ctx.connection.run(f"df -Pk {quote(ctx.paths.home)}", hide=True, warn=True)
    if not result.ok or not result.stdout.strip():
        raise DeployError("Could not read disk usage with df.")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if len(lines) < 2:  # noqa: PLR2004
        raise DeployError(f"Unexpected df output:\n{result.stdout.strip()}")
    fields = lines[1].split()
    if len(fields) < 5 or not fields[3].isdigit():  # noqa: PLR2004
        raise DeployError(f"Unexpected df output:\n{result.stdout.strip()}")
    available_kib = int(fields[3])
    available_mb = available_kib // KIB
    used_percent = int(fields[4].rstrip("%"))
    print(f"Disk usage: {used_percent}% used, {available_mb} MiB available on {fields[-1]}")
    problems: list[str] = []
    if used_percent >= int(warn_percent):
        problems.append(f"usage {used_percent}% >= {int(warn_percent)}%")
    if available_mb < int(min_free_mb):
        problems.append(f"free space {available_mb} MiB < {int(min_free_mb)} MiB")
    if problems:
        raise DeployError("Low disk space on the deployment filesystem: " + "; ".join(problems))
    print("Disk space OK.")
