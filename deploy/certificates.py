# SPDX-License-Identifier: BSD-3-Clause
"""Let's Encrypt certificate renewal and status tasks using certbot."""

from __future__ import annotations

import re
import shlex

from fabric.runners import Result

from .config import ConfigError
from .errors import DeployError
from .remote import (
    Context,
    command_exists,
    ensure_remote_dir,
    format_result_error,
    load_context,
    quote,
    remote_is_dir,
    sudo_run,
)
from .tasking import deployment_task
from .web import _ssl_config, acme_webroot, reload_web, setup_web, web_domains, web_server

CERTBOT_LIVE_RE = re.compile(r"^/etc/letsencrypt/live/([^/]+)/")
CERT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _certbot(ctx: Context) -> str:
    """Return the configured certbot executable, failing when it is absent.

    Args:
        ctx: Host context.

    Returns:
        The certbot executable name or absolute path.
    """
    configured = str(ctx.config.get("certificates.certbot", "certbot"))
    if not command_exists(ctx, configured):
        raise DeployError(
            f"certbot executable {configured!r} was not found. Install certbot on the "
            "server or set certificates.certbot."
        )
    return configured


def _use_sudo(ctx: Context) -> bool:
    """Return whether certbot should run through sudo.

    Args:
        ctx: Host context.

    Returns:
        ``True`` unless ``certificates.use_sudo`` is false.
    """
    return bool(ctx.config.get("certificates.use_sudo", True))


def renewal_arguments(ctx: Context, *, dry_run: bool = False) -> list[str]:
    """Build the ``certbot renew`` argument list from configuration.

    Args:
        ctx: Host context.
        dry_run: Append ``--dry-run`` to exercise renewal without changing certificates.

    Returns:
        Argument list entries that still require shell quoting.
    """
    arguments = ["renew"]
    arguments.extend(
        shlex.split(str(ctx.config.get("certificates.renew_args", "--non-interactive")))
    )
    if dry_run:
        arguments.append("--dry-run")
    return arguments


def _run_certbot(ctx: Context, arguments: list[str], *, hide: bool = False) -> Result:
    """Run certbot with the given arguments.

    Args:
        ctx: Host context.
        arguments: certbot arguments, already unquoted.
        hide: Hide command output.

    Returns:
        The command result.
    """
    command = " ".join([quote(_certbot(ctx)), *[quote(argument) for argument in arguments]])
    if _use_sudo(ctx):
        return sudo_run(ctx, command, hide=hide, warn=True)
    return ctx.connection.run(command, hide=hide, warn=True)


def certificate_name(ctx: Context, domains: list[str]) -> str:
    """Return the certbot certificate lineage name.

    Args:
        ctx: Host context.
        domains: Configured application domains.

    Returns:
        A validated certbot ``--cert-name`` value.
    """
    configured = str(ctx.config.get("certificates.cert_name", "") or "").strip()
    if not configured:
        ssl = ctx.config.section("web.ssl")
        certificate = str(ssl.get("certificate", "") or "")
        match = CERTBOT_LIVE_RE.match(certificate)
        if match:
            configured = match.group(1)
    if not configured and domains:
        configured = next((domain for domain in domains if "*" not in domain), domains[0])
        if configured.startswith("*."):
            configured = configured[2:]
    if not configured or not CERT_NAME_RE.match(configured):
        raise ConfigError(
            "'certificates.cert_name' or app.domain must provide a valid certificate name."
        )
    return configured


def _certificate_email(ctx: Context) -> str:
    """Return the ACME account email used for registration.

    Args:
        ctx: Host context.

    Returns:
        The configured email address.

    Raises:
        ConfigError: If ``certificates.email`` is missing or invalid.
    """
    email = str(ctx.config.get("certificates.email", "") or "").strip()
    if not email or "@" not in email or any(character.isspace() for character in email):
        raise ConfigError(
            "Set certificates.email to a valid address before running certificate-install."
        )
    return email


def _dns_plugin(ctx: Context) -> str:
    """Return the normalized certbot DNS plugin name.

    Args:
        ctx: Host context.

    Returns:
        A plugin identifier such as ``cloudflare`` or ``route53``.

    Raises:
        ConfigError: If ``certificates.dns.plugin`` is missing or invalid.
    """
    plugin = str(ctx.config.get("certificates.dns.plugin", "") or "").strip().lower()
    if plugin.startswith("dns-"):
        plugin = plugin[4:]
    if not plugin or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", plugin):
        raise ConfigError(
            "Wildcard or DNS-01 certificates require certificates.dns.plugin "
            "(for example cloudflare or route53)."
        )
    return plugin


def _dns_arguments(ctx: Context) -> list[str]:
    """Build certbot DNS plugin arguments from ``certificates.dns``.

    Args:
        ctx: Host context.

    Returns:
        Arguments selecting and configuring the DNS plugin.
    """
    plugin = _dns_plugin(ctx)
    arguments = [f"--dns-{plugin}"]
    credentials = str(ctx.config.get("certificates.dns.credentials", "") or "").strip()
    if credentials:
        arguments.extend([f"--dns-{plugin}-credentials", credentials])
    propagation = ctx.config.get("certificates.dns.propagation_seconds", None)
    if propagation not in (None, ""):
        try:
            seconds = int(propagation)
        except (TypeError, ValueError) as exc:
            raise ConfigError("'certificates.dns.propagation_seconds' must be an integer.") from exc
        if seconds < 0:
            raise ConfigError("'certificates.dns.propagation_seconds' cannot be negative.")
        arguments.extend([f"--dns-{plugin}-propagation-seconds", str(seconds)])
    dns_extra = str(ctx.config.get("certificates.dns.args", "") or "").strip()
    if dns_extra:
        arguments.extend(shlex.split(dns_extra))
    return arguments


def install_arguments(
    ctx: Context,
    domains: list[str],
    webroot: str,
    *,
    authenticator: str = "webroot",
    staging: bool = False,
    cert_name: str | None = None,
) -> list[str]:
    """Build the ``certbot certonly`` argument list for a new certificate.

    Args:
        ctx: Host context.
        domains: Domains to include in the certificate.
        webroot: Web server document root for HTTP-01 challenges.
        authenticator: Certbot authenticator: ``nginx``, ``apache``, ``webroot``, or ``dns``.
        staging: Use the Let's Encrypt staging environment.
        cert_name: Optional certificate lineage name override.

    Returns:
        Argument list entries that still require shell quoting.
    """
    if not domains:
        raise ConfigError("Set app.domain or app.domains before requesting a certificate.")
    wildcards = [domain for domain in domains if "*" in domain]
    if authenticator not in {"nginx", "apache", "webroot", "dns"}:
        raise ConfigError("certificates.authenticator must be nginx, apache, webroot, or dns.")
    if wildcards and authenticator != "dns":
        raise DeployError(
            "Wildcard domains require a DNS-01 challenge: "
            f"{', '.join(wildcards)}. Set certificates.authenticator: dns and configure "
            "certificates.dns.plugin."
        )
    name = cert_name or certificate_name(ctx, domains)
    arguments = ["certonly"]
    if authenticator == "webroot":
        arguments.extend(["--webroot", "--webroot-path", webroot])
    elif authenticator == "dns":
        arguments.extend(_dns_arguments(ctx))
    else:
        arguments.append(f"--{authenticator}")
    arguments.extend(
        [
            "--cert-name",
            name,
            "--email",
            _certificate_email(ctx),
            "--agree-tos",
            "--non-interactive",
            "--keep-until-expiring",
        ]
    )
    for domain in domains:
        arguments.extend(["-d", domain])
    if staging or bool(ctx.config.get("certificates.staging", False)):
        arguments.append("--staging")
    extra = str(ctx.config.get("certificates.install_args", "") or "").strip()
    if extra:
        arguments.extend(shlex.split(extra))
    return arguments


def _ensure_webroot(ctx: Context, webroot: str) -> None:
    """Create the ACME challenge webroot when it does not exist.

    Args:
        ctx: Host context.
        webroot: Absolute remote webroot directory.
    """
    if remote_is_dir(ctx, webroot):
        return
    command = f"mkdir -p {quote(webroot)} && chmod 755 {quote(webroot)}"
    if _use_sudo(ctx):
        sudo_run(ctx, command, hide=True)
    else:
        ensure_remote_dir(ctx, webroot, "755")


@deployment_task
def certificate_install(c: Context, staging: bool = False) -> None:
    """Obtain a Let's Encrypt certificate and enable TLS on the web server."""
    ctx = load_context(c)
    domains = web_domains(ctx)
    server = web_server(ctx)
    authenticator = certificate_authenticator(ctx, server, domains)
    webroot = acme_webroot(ctx)
    if authenticator == "webroot":
        _ensure_webroot(ctx, webroot)
    if authenticator == "dns":
        print("Using DNS-01 challenges; skipping the HTTP challenge configuration.")
    else:
        print(f"Configuring {server} for ACME challenges.")
        setup_web(ctx, server, ssl_enabled=False)
    arguments = install_arguments(
        ctx, domains, webroot, authenticator=authenticator, staging=staging
    )
    print(
        f"Obtaining a certificate for {', '.join(domains)} with certbot "
        f"({authenticator} authenticator)."
    )
    result = _run_certbot(ctx, arguments)
    if result.failed:
        raise DeployError(
            f"certbot certificate installation failed:\n{format_result_error(result)}"
        )
    print(f"Certificate obtained for {', '.join(domains)}.")
    setup_web(ctx, server, ssl_enabled=True)
    if not bool(ctx.config.get("web.ssl.enabled", False)):
        print(
            "NOTE: web.ssl.enabled is false in deploy.yaml; set it to true so later "
            "web-setup and deploy runs keep TLS enabled."
        )


def _available_certbot_plugins(ctx: Context) -> set[str] | None:
    """Return installed certbot plugin names, or ``None`` when probing fails.

    Args:
        ctx: Host context.

    Returns:
        Plugin names reported by ``certbot plugins``, or ``None``.
    """
    result = _run_certbot(ctx, ["plugins"], hide=True)
    if result.failed:
        return None
    plugins = set(re.findall(r"^\s*\*\s+([A-Za-z0-9_-]+)\b", result.stdout, re.MULTILINE))
    return plugins or None


def certificate_authenticator(
    ctx: Context, server: str | None = None, domains: list[str] | None = None
) -> str:
    """Choose the certbot authenticator, preferring the web server plugin.

    ``certificates.authenticator: auto`` uses DNS-01 when any requested name is
    a wildcard, otherwise the nginx/apache plugin when the configured web server
    plugin is installed, and otherwise falls back to webroot.

    Args:
        ctx: Host context.
        server: Optional configured web server name.
        domains: Optional list of certificate names (SANs).

    Returns:
        ``nginx``, ``apache``, ``webroot``, or ``dns``.
    """
    configured = str(ctx.config.get("certificates.authenticator", "auto") or "auto")
    configured = configured.strip().lower()
    if configured not in {"auto", "nginx", "apache", "webroot", "dns"}:
        raise ConfigError(
            "certificates.authenticator must be one of: auto, nginx, apache, webroot, dns."
        )
    wildcard = any("*" in domain for domain in (domains or []))
    if configured == "auto":
        if wildcard:
            _dns_plugin(ctx)
            return "dns"
        web_server_name = server or web_server(ctx)
        plugins = _available_certbot_plugins(ctx)
        if web_server_name in {"nginx", "apache"} and (
            plugins is None or web_server_name in plugins
        ):
            return web_server_name
        return "webroot"
    if configured == "dns":
        _dns_plugin(ctx)
        return configured
    if wildcard:
        raise DeployError(
            "Wildcard domains require `certificates.authenticator: dns` and "
            "certificates.dns.plugin."
        )
    if configured in {"nginx", "apache"}:
        plugins = _available_certbot_plugins(ctx)
        if plugins is not None and configured not in plugins:
            raise DeployError(
                f"certificates.authenticator is {configured!r} but the certbot "
                f"{configured} plugin is not installed. Install it or use "
                "'authenticator: webroot'."
            )
    return configured


@deployment_task
def certificate_renew(c: Context, dry_run: bool = False, reload: bool = True) -> None:
    """Renew Let's Encrypt certificates with certbot and reload the web server."""
    ctx = load_context(c)
    arguments = renewal_arguments(ctx, dry_run=dry_run)
    print(
        "Running certbot renewal"
        + (" (dry run)" if dry_run else "")
        + (" with sudo." if _use_sudo(ctx) else ".")
    )
    result = _run_certbot(ctx, arguments)
    if result.failed:
        raise DeployError(f"certbot renewal failed:\n{format_result_error(result)}")
    print("certbot renewal completed.")
    if dry_run:
        print("Dry run only; the web server was not reloaded.")
        return
    if reload and bool(ctx.config.get("certificates.reload_web", True)):
        reload_web(ctx)


@deployment_task
def certificate_status(c: Context) -> None:
    """Show certbot certificate status and renewal timer information."""
    ctx = load_context(c)
    result = _run_certbot(ctx, ["certificates"])
    if result.failed:
        raise DeployError(
            f"Could not read certbot certificate status:\n{format_result_error(result)}"
        )
    if command_exists(ctx, "systemctl"):
        timers = ctx.connection.run(
            "systemctl list-timers 'certbot.timer' --no-pager", hide=False, warn=True
        )
        if timers.failed:
            print("certbot.timer is not installed; schedule `certificate-renew` manually.")


@deployment_task
def certificate_check(c: Context, warn_days: int = 30) -> None:
    """Check certificate expiry and print the configured certificate subject."""
    ctx = load_context(c)
    ssl = _ssl_config(ctx, enabled_override=True)
    certificate = str(ssl["certificate"])
    if not command_exists(ctx, "openssl"):
        raise DeployError("openssl was not found on the server; install it to check certificates.")
    inspect = ctx.connection.run(
        f"openssl x509 -in {quote(certificate)} -noout -subject -enddate -issuer",
        hide=True,
        warn=True,
    )
    if inspect.failed:
        raise DeployError(
            f"Could not read certificate {certificate}. Is it installed and readable by the "
            f"deploy user?\n{format_result_error(inspect)}"
        )
    for line in inspect.stdout.splitlines():
        print(line.strip())
    expired = ctx.connection.run(
        f"openssl x509 -in {quote(certificate)} -noout -checkend 0", hide=True, warn=True
    )
    if expired.failed:
        raise DeployError(f"Certificate {certificate} has expired. Run `certificate-renew`.")
    seconds = int(warn_days) * 86400
    expiring = ctx.connection.run(
        f"openssl x509 -in {quote(certificate)} -noout -checkend {seconds}",
        hide=True,
        warn=True,
    )
    if expiring.failed:
        print(
            f"WARNING: certificate {certificate} expires within {int(warn_days)} days. "
            "Renew it with `certificate-renew`."
        )
    else:
        print(f"Certificate is valid for at least {int(warn_days)} more days.")
