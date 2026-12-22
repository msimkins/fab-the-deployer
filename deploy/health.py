# SPDX-License-Identifier: BSD-3-Clause
"""Application health checks run from the server against the loopback upstream."""

from __future__ import annotations

import re

from . import runtime
from .django import configured_domains
from .errors import DeployError
from .remote import Context, current_release, quote, remote_exists

_BIND_PORT_RE = re.compile(r":(\d+)$")


def bind_port(ctx: Context) -> int | None:
    """Return the TCP port to health check.

    Args:
        ctx: Host context.

    Returns:
        The explicit ``healthcheck.port`` or the port from ``service.bind``; ``None`` when
        the bind address is not TCP.
    """
    configured = ctx.config.get("healthcheck.port", None)
    if configured:
        return int(configured)
    bind = str(ctx.config.get("service.bind", "127.0.0.1:8000"))
    match = _BIND_PORT_RE.search(bind)
    if not match:
        return None
    return int(match.group(1))


def healthcheck(ctx: Context, *, required: bool = True) -> bool:
    """Request the health check path on the loopback interface.

    Args:
        ctx: Host context.
        required: Raise on failure instead of printing a warning.

    Returns:
        ``True`` when the app answered with a status below 500.
    """
    if not bool(ctx.config.get("healthcheck.enabled", True)):
        print("Health check disabled by config.")
        return True

    release = current_release(ctx)
    if not release:
        if required:
            raise DeployError("Cannot health check without an active release.")
        return False

    port = bind_port(ctx)
    if port is None:
        message = "Cannot health check a non-TCP service.bind value; set healthcheck.port."
        if required:
            raise DeployError(message)
        print(message)
        return False

    path = str(ctx.config.get("healthcheck.path", "/"))
    if not path.startswith("/"):
        path = "/" + path
    domain = ctx.config.get("healthcheck.host", None)
    if not domain:
        domains = configured_domains(ctx.config)
        domain = domains[0] if domains else ctx.config.get("app.domain", "localhost")
    host_header = str(domain)
    timeout = int(ctx.config.get("healthcheck.timeout", 5))
    attempts = int(ctx.config.get("healthcheck.attempts", 5))
    delay = float(ctx.config.get("healthcheck.delay", 2))

    script = (
        "import http.client, sys, time\n"
        "port = int(sys.argv[1]); path = sys.argv[2]; host = sys.argv[3]\n"
        f"attempts = {attempts}; timeout = {timeout}; delay = {delay}\n"
        "last = 'no response'\n"
        "for attempt in range(attempts):\n"
        "    try:\n"
        "        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)\n"
        "        connection.request('GET', path, headers={'Host': host})\n"
        "        status = connection.getresponse().status\n"
        "        connection.close()\n"
        "        if status < 500:\n"
        "            print(status)\n"
        "            sys.exit(0)\n"
        "        last = 'HTTP %s' % status\n"
        "    except Exception as exc:\n"
        "        last = str(exc)\n"
        "    time.sleep(delay)\n"
        "sys.exit('health check failed: ' + last)\n"
    )
    python = runtime.venv_python(ctx, release)
    if not remote_exists(ctx, python):
        raise DeployError(f"The application environment is missing ({python}). Run `deploy` first.")
    command = (
        f"{quote(python)} -c {quote(script)} {quote(str(port))} {quote(path)} {quote(host_header)}"
    )
    result = ctx.connection.run(command, hide=True, warn=True)
    if not result.ok:
        message = (
            f"Health check failed for http://127.0.0.1:{port}{path} "
            f"(Host: {host_header}).\n{result.stderr.strip()}\n"
            f"Inspect logs with: uv run fab service-logs"
        )
        if required:
            raise DeployError(message)
        print(message)
        return False
    print(f"Health check OK (HTTP {result.stdout.strip()}).")
    return True
