# SPDX-License-Identifier: BSD-3-Clause
"""Security audit task for an existing deployment."""

from __future__ import annotations

import ipaddress

from .config import ConfigError
from .errors import DeployError
from .remote import Context, command_exists, load_context, quote, remote_exists
from .service import unit_path
from .tasking import deployment_task
from .web import _security_headers, _ssl_config

EXPECTED_HEADERS = ("X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy")
CERT_WARN_SECONDS = 2592000
MODE_FILE = "600"
MODE_DIR = "700"


def _add(findings: list[tuple[str, str]], level: str, message: str) -> None:
    """Append one audit finding.

    Args:
        findings: Accumulated ``(level, message)`` pairs.
        level: ``OK``, ``WARN``, or ``FAIL``.
        message: Human-readable finding text.
    """
    findings.append((level, message))


def _remote_mode(ctx: Context, path: str) -> str | None:
    """Return the octal mode of a remote file or directory.

    Args:
        ctx: Host context.
        path: Remote path.

    Returns:
        The mode string such as ``600``, or ``None`` when unavailable.
    """
    result = ctx.connection.run(f"stat -c %a {quote(path)}", hide=True, warn=True)
    if result.failed:
        return None
    return result.stdout.strip() or None


def _loopback_bind(bind: str) -> bool:
    """Return whether a gunicorn bind address is loopback or a Unix socket.

    Args:
        bind: ``service.bind`` value.

    Returns:
        ``True`` when the bind address is not publicly reachable.
    """
    if bind.startswith("unix:"):
        return True
    host = bind.rsplit(":", 1)[0] if ":" in bind else bind
    host = host.strip("[]")
    if host in {"localhost", "::1"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _audit_env(ctx: Context, findings: list[tuple[str, str]]) -> None:
    """Audit shared/.env permissions and debug mode.

    Args:
        ctx: Host context.
        findings: Findings list to append to.
    """
    if not remote_exists(ctx, ctx.paths.env_file):
        _add(findings, "WARN", "shared/.env does not exist yet")
        return
    mode = _remote_mode(ctx, ctx.paths.env_file)
    if mode == MODE_FILE:
        _add(findings, "OK", "shared/.env is mode 600")
    else:
        _add(findings, "FAIL", f"shared/.env has mode {mode or 'unknown'}, expected 600")
    debug = ctx.connection.run(
        f"grep -m1 '^DJANGO_DEBUG=' {quote(ctx.paths.env_file)}", hide=True, warn=True
    )
    value = ""
    if debug.ok and "=" in debug.stdout:
        value = debug.stdout.split("=", 1)[1].strip().strip("\"'").lower()
    if value in {"true", "1", "yes", "on"}:
        _add(findings, "FAIL", "DJANGO_DEBUG is enabled in shared/.env")
    else:
        _add(findings, "OK", "DJANGO_DEBUG is not enabled")


def _audit_backups(ctx: Context, findings: list[tuple[str, str]]) -> None:
    """Audit backup directory and file permissions.

    Args:
        ctx: Host context.
        findings: Findings list to append to.
    """
    if not remote_exists(ctx, ctx.paths.backups):
        return
    mode = _remote_mode(ctx, ctx.paths.backups)
    if mode == MODE_DIR:
        _add(findings, "OK", "shared/backups is mode 700")
    else:
        _add(findings, "FAIL", f"shared/backups has mode {mode or 'unknown'}, expected 700")
    wide = ctx.connection.run(
        f"find {quote(ctx.paths.backups)} -maxdepth 1 -type f ! -perm 600 -printf '%f\\n'",
        hide=True,
        warn=True,
    )
    names = [line.strip() for line in wide.stdout.splitlines() if line.strip()] if wide.ok else []
    if names:
        _add(findings, "FAIL", f"Backup files not mode 600: {', '.join(names[:5])}")


def _audit_tls(ctx: Context, findings: list[tuple[str, str]]) -> dict[str, object]:
    """Audit TLS settings and certificate expiry.

    Args:
        ctx: Host context.
        findings: Findings list to append to.

    Returns:
        The validated SSL configuration mapping.
    """
    try:
        ssl = _ssl_config(ctx)
    except ConfigError as exc:
        _add(findings, "FAIL", f"SSL configuration invalid: {exc}")
        return {"enabled": False}
    if not ssl.get("enabled", False):
        _add(findings, "WARN", "TLS is disabled (web.ssl.enabled is false)")
        return ssl
    _add(findings, "OK", "TLS is enabled")
    if not bool(ssl.get("redirect_http", True)):
        _add(findings, "WARN", "web.ssl.redirect_http is disabled")
    certificate = str(ssl.get("certificate", ""))
    if not command_exists(ctx, "openssl") or not certificate:
        return ssl
    expired = ctx.connection.run(
        f"openssl x509 -in {quote(certificate)} -noout -checkend 0", hide=True, warn=True
    )
    if expired.failed:
        _add(findings, "FAIL", f"TLS certificate is missing or expired: {certificate}")
        return ssl
    expiring = ctx.connection.run(
        f"openssl x509 -in {quote(certificate)} -noout -checkend {CERT_WARN_SECONDS}",
        hide=True,
        warn=True,
    )
    if expiring.failed:
        _add(findings, "WARN", "TLS certificate expires within 30 days")
    else:
        _add(findings, "OK", "TLS certificate is valid for at least 30 days")
    return ssl


def _audit_headers(ctx: Context, findings: list[tuple[str, str]], ssl_enabled: bool) -> None:
    """Audit configured response security headers.

    Args:
        ctx: Host context.
        findings: Findings list to append to.
        ssl_enabled: Whether TLS is enabled.
    """
    try:
        headers = {item["name"]: item["value"] for item in _security_headers(ctx, ssl_enabled)}
    except ConfigError as exc:
        _add(findings, "FAIL", f"Security headers invalid: {exc}")
        return
    missing = [name for name in EXPECTED_HEADERS if name not in headers]
    if missing:
        _add(findings, "WARN", f"Missing security headers: {', '.join(missing)}")
    elif ssl_enabled and "Strict-Transport-Security" not in headers:
        _add(findings, "WARN", "HSTS is disabled while TLS is enabled")
    else:
        _add(findings, "OK", "Security headers are configured")


def _audit_unit(ctx: Context, findings: list[tuple[str, str]]) -> None:
    """Audit the generated systemd unit for hardening directives.

    Args:
        ctx: Host context.
        findings: Findings list to append to.
    """
    if not remote_exists(ctx, unit_path(ctx)):
        return
    unit = ctx.connection.run(f"cat {quote(unit_path(ctx))}", hide=True, warn=True)
    text = unit.stdout if unit.ok else ""
    if "NoNewPrivileges=true" in text and "PrivateTmp=true" in text:
        _add(findings, "OK", "systemd unit hardening directives are present")
    else:
        _add(findings, "WARN", "systemd unit is missing hardening directives")


def collect_security_findings(ctx: Context) -> list[tuple[str, str]]:
    """Inspect configuration and remote files for common deployment weaknesses.

    Args:
        ctx: Host context.

    Returns:
        A list of ``(level, message)`` findings where level is ``OK``, ``WARN``, or
        ``FAIL``.
    """
    findings: list[tuple[str, str]] = []
    _audit_env(ctx, findings)
    _audit_backups(ctx, findings)
    bind = str(ctx.config.get("service.bind", "127.0.0.1:8000"))
    if _loopback_bind(bind):
        _add(findings, "OK", f"service.bind is loopback ({bind})")
    else:
        _add(findings, "FAIL", f"service.bind is publicly reachable ({bind})")
    ssl = _audit_tls(ctx, findings)
    _audit_headers(ctx, findings, bool(ssl.get("enabled", False)))
    if ctx.config.strict_host_keys_for(ctx.connection):
        _add(findings, "OK", "SSH host key verification is enabled")
    else:
        _add(findings, "WARN", "SSH host key verification is disabled for this host")
    _audit_unit(ctx, findings)
    return findings


def report_security_findings(findings: list[tuple[str, str]]) -> None:
    """Print audit findings and raise when any check failed.

    Args:
        findings: Audit findings from :func:`collect_security_findings`.

    Raises:
        DeployError: If at least one finding has level ``FAIL``.
    """
    failures = 0
    for level, message in findings:
        print(f"[{level}] {message}")
        if level == "FAIL":
            failures += 1
    warnings = sum(1 for level, _ in findings if level == "WARN")
    print(f"Security audit: {failures} failure(s), {warnings} warning(s).")
    if failures:
        raise DeployError(f"Security audit found {failures} failure(s).")


@deployment_task
def security_audit(c: Context) -> None:
    """Check file permissions, debug mode, bind address, TLS, headers, and hardenings."""
    ctx = load_context(c)
    report_security_findings(collect_security_findings(ctx))
