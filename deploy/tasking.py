# SPDX-License-Identifier: BSD-3-Clause
"""Fabric task wrapper that attaches environment hosts from deploy.yaml."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

from fabric import task as fabric_task
from fabric.main import make_program

from .config import hosts_for_tasks

HOSTS = hosts_for_tasks()


def deployment_task(*args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Any]:
    """Register a Fabric task that defaults to the active environment's hosts.

    Args:
        *args: Positional options forwarded to :func:`fabric.task`.
        **kwargs: Keyword options forwarded to :func:`fabric.task`.

    Returns:
        A decorator producing a host-bound Fabric task.
    """
    kwargs.setdefault("hosts", HOSTS)
    return fabric_task(*args, **kwargs)


@fabric_task(default=True)
def list_tasks(c: Any) -> None:
    """List available tasks."""
    del c
    program = make_program()
    program.run([sys.argv[0] if sys.argv else "fab", "--list"], exit=False)
