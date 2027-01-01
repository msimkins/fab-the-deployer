# SPDX-License-Identifier: BSD-3-Clause
"""nginx and Apache virtual host configuration and static file permissions."""

from __future__ import annotations

import ipaddress
import posixpath
import re
from typing import Any

from fabric.runners import Result

from .config import APP_NAME_RE, ConfigError
from .django import configured_domains, django_web_config, ensure_env
from .errors import DeployError
from .remote import (
    Context,
    allow_sudo,
    command_exists,
    ensure_remote_dir,
    link_remote,
    load_context,
    quote,
    remote_exists,
    remote_is_dir,
    require_current_release,
    sudo_run,
    write_remote_file,
)
from .service import service_name
from .tasking import deployment_task
from .templates import render_template

DOMAIN_RE = re.compile(r"^[A-Za-z0-9*_.-]+$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
UPSTREAM_RE = re.compile(r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+):([0-9]{1,5})$")
BODY_SIZE_RE = re.compile(r"^[0-9]+[kKmMgG]?$")
RATE_RE = re.compile(r"^[1-9][0-9]*r/[sm]$")
ZONE_SIZE_RE = re.compile(r"^[0-9]+[kKmMgG]?$")
CONTROL_CHAR_LIMIT = 0x20
FORBIDDEN_TEMPLATE_CHARS = set(";{}\\\"'`#$&|<>") | {"\n", "\r", "\t", "\x00"}
DEFAULT_TLS_CIPHERS = (
    "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:"
    "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384"
)
DEFAULT_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000",
}

SERVER_DEFAULTS: dict[str, dict[str, Any]] = {
    "nginx": {
        "config_dir": "/etc/nginx/sites-available",
        "enabled_dir": "/etc/nginx/sites-enabled",
        "test_command": "nginx -t",
        "reload_command": "systemctl reload nginx",
        "user": "www-data",
        "filename": "{site}.conf",
        "client_body_timeout": 60,
        "client_header_timeout": 60,
        "send_timeout": 60,
    },
    "apache": {
        "config_dir": "/etc/apache2/sites-available",
        "enabled_dir": "/etc/apache2/sites-enabled",
        "test_command": "apache2ctl configtest",
        "reload_command": "systemctl reload apache2",
        "user": "www-data",
        "filename": "{site}.conf",
        "modules": ["proxy", "proxy_http", "headers"],
    },
}


def _validate_template_value(value: str, label: str) -> str:
    """Reject characters that could break out of a generated web server directive.

    Args:
        value: Value to validate.
        label: Config key name used in the error message.

    Returns:
        The validated value.

    Raises:
        ConfigError: If the value contains whitespace, control, or directive characters.
    """
    if not value:
        raise ConfigError(f"{label} cannot be empty.")
    if any(character.isspace() or ord(character) < CONTROL_CHAR_LIMIT for character in value):
        raise ConfigError(f"{label} cannot contain whitespace or control characters.")
    if any(character in FORBIDDEN_TEMPLATE_CHARS for character in value):
        raise ConfigError(f"{label} contains characters that are unsafe in web config.")
    return value


def _validate_template_path(value: str, label: str) -> str:
    """Validate an absolute remote path used in a web server template.

    Args:
        value: Path to validate.
        label: Config key name used in the error message.

    Returns:
        The validated path.

    Raises:
        ConfigError: If the path is relative or contains unsafe characters.
    """
    _validate_template_value(value, label)
    if not value.startswith("/"):
        raise ConfigError(f"{label} must be an absolute path: {value!r}")
    return value


def web_server(ctx: Context, override: str | None = None) -> str:
    """Return the normalized web server name.

    Args:
        ctx: Host context.
        override: Optional ``--server`` value that takes precedence over config.

    Returns:
        ``nginx`` or ``apache``.
    """
    raw = str(override or ctx.config.get("web.server", "nginx")).strip().lower()
    if raw in {"apache", "apache2", "httpd"}:
        return "apache"
    if raw == "nginx":
        return "nginx"
    raise ConfigError(f"Unsupported web server {raw!r}; use nginx or apache.")


def _server_config(ctx: Context, server: str) -> dict[str, Any]:
    """Merge server defaults with the ``web.<server>`` config section.

    Args:
        ctx: Host context.
        server: ``nginx`` or ``apache``.

    Returns:
        The merged server settings.
    """
    defaults = dict(SERVER_DEFAULTS[server])
    configured = ctx.config.section(f"web.{server}")
    modules = configured.get("modules")
    defaults.update(configured)
    if server == "apache":
        defaults["modules"] = list(
            dict.fromkeys([*SERVER_DEFAULTS["apache"]["modules"], *(modules or [])])
        )
    return defaults


def web_domains(ctx: Context) -> list[str]:
    """Return validated domain names for the virtual host.

    Args:
        ctx: Host context.

    Returns:
        Non-empty hostname strings.
    """
    domains = configured_domains(ctx.config)
    if not domains:
        raise ConfigError("Set app.domain or app.domains before configuring a web server.")
    cleaned = []
    for raw_domain in domains:
        domain = raw_domain.strip()
        if not domain or not DOMAIN_RE.match(domain):
            raise ConfigError(f"Invalid domain name: {domain!r}")
        cleaned.append(domain)
    return cleaned


def _upstream(ctx: Context) -> str:
    """Resolve the loopback ``host:port`` the web server proxies to.

    Args:
        ctx: Host context.

    Returns:
        An upstream address without a scheme.
    """
    configured = ctx.config.get("web.upstream", None)
    if configured:
        upstream = str(configured)
    else:
        bind = str(ctx.config.get("service.bind", "127.0.0.1:8000"))
        if bind.startswith("unix:"):
            raise ConfigError(
                "web.upstream must be set when service.bind uses a Unix socket; "
                "this deployment template expects a loopback TCP upstream."
            )
        if bind.startswith(":"):
            upstream = f"127.0.0.1{bind}"
        elif bind.startswith(("0.0.0.0:", "[::]:", "*:")):
            port = bind.rsplit(":", 1)[1]
            upstream = f"127.0.0.1:{port}"
            print(
                "WARNING: service.bind listens on all interfaces. Prefer "
                "127.0.0.1:<port> so gunicorn is only reachable through the web server."
            )
        else:
            upstream = bind
    if upstream.startswith(("http://", "https://")):
        raise ConfigError("web.upstream must be host:port, without a scheme.")
    match = UPSTREAM_RE.match(upstream)
    if not match or not 0 < int(match.group(2)) <= 65535:  # noqa: PLR2004
        raise ConfigError(f"Invalid web.upstream {upstream!r}; expected host:port.")
    return upstream


def _nginx_rate_limit(ctx: Context, settings: dict[str, Any]) -> dict[str, Any] | None:
    """Validate optional nginx request-rate limiting settings.

    Args:
        ctx: Host context.
        settings: Merged ``web.nginx`` settings.

    Returns:
        A mapping with ``zone``, ``size``, ``rate``, and ``burst`` or ``None`` when disabled.
    """
    raw = settings.get("rate_limit")
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("'web.nginx.rate_limit' must be a mapping.")
    rate = str(raw.get("rate", "10r/s"))
    if not RATE_RE.match(rate):
        raise ConfigError("web.nginx.rate_limit.rate must look like 10r/s or 60r/m.")
    size = str(raw.get("size", "10m"))
    if not ZONE_SIZE_RE.match(size):
        raise ConfigError("web.nginx.rate_limit.size must look like 10m.")
    try:
        burst = int(raw.get("burst", 20))
    except (TypeError, ValueError) as exc:
        raise ConfigError("web.nginx.rate_limit.burst must be an integer.") from exc
    if burst < 0:
        raise ConfigError("web.nginx.rate_limit.burst cannot be negative.")
    site = str(ctx.config.get("web.site_name", ctx.config.app_name))
    zone = re.sub(r"[^A-Za-z0-9_]", "_", site) + "_limit"
    return {"zone": zone, "size": size, "rate": rate, "burst": burst}


def _security_headers(ctx: Context, ssl_enabled: bool) -> list[dict[str, str]]:
    """Build response security headers for nginx and Apache.

    ``web.security_headers`` defaults to a safe set of headers. A mapping adds or
    overrides individual headers, and setting a value to ``false`` or ``null`` removes
    it. Strict-Transport-Security is only emitted when TLS is enabled.

    Args:
        ctx: Host context.
        ssl_enabled: Whether the generated virtual host serves HTTPS.

    Returns:
        A list of ``{"name": ..., "value": ...}`` mappings.
    """
    raw = ctx.config.get("web.security_headers", None)
    if raw is False:
        return []
    headers = dict(DEFAULT_SECURITY_HEADERS)
    if raw is not None:
        if not isinstance(raw, dict):
            raise ConfigError("'web.security_headers' must be a mapping or false.")
        for name, value in raw.items():
            if value is None or value is False or value == "":
                headers.pop(str(name), None)
                continue
            headers[str(name)] = str(value)
    if not ssl_enabled:
        headers.pop("Strict-Transport-Security", None)
    result: list[dict[str, str]] = []
    for name, value in headers.items():
        if not HEADER_NAME_RE.match(name):
            raise ConfigError(f"Invalid security header name: {name!r}")
        if any(character in value for character in ('"', "\\", "\n", "\r", "\x00")):
            raise ConfigError(f"Invalid character in security header {name!r}.")
        result.append({"name": name, "value": value})
    return result


def _local_url(value: Any, default: str) -> str | None:
    """Normalize a Django static/media URL to a local path prefix.

    Args:
        value: URL from Django settings.
        default: Fallback URL.

    Returns:
        A leading-slash path ending in ``/``, or ``None`` for absolute or root URLs.
    """
    text = str(value or default)
    if text.startswith(("http://", "https://", "//")):
        return None
    if any(character.isspace() or ord(character) < CONTROL_CHAR_LIMIT for character in text):
        raise ConfigError(f"Invalid static/media URL {text!r}: whitespace is not allowed.")
    if not text.startswith("/"):
        text = "/" + text
    if not text.endswith("/"):
        text += "/"
    if text == "/":
        return None
    return _validate_template_value(text, "static/media URL")


def acme_webroot(ctx: Context) -> str:
    """Return the document root used for Let's Encrypt HTTP-01 challenges.

    Args:
        ctx: Host context.

    Returns:
        An absolute remote directory path.
    """
    raw = str(ctx.config.get("certificates.webroot", "") or "").strip()
    if not raw:
        raw = posixpath.join("/var/www", ctx.config.app_name, "acme-challenge")
    if raw.startswith("~"):
        raw = ctx.paths.home + raw[1:]
    elif not raw.startswith("/"):
        raw = posixpath.join(ctx.paths.home, raw)
    path = posixpath.normpath(raw)
    if any(character.isspace() for character in path):
        raise ConfigError("'certificates.webroot' cannot contain whitespace.")
    return path


def maintenance_root(ctx: Context) -> str:
    """Return the remote directory holding the maintenance page.

    Args:
        ctx: Host context.

    Returns:
        An absolute remote directory path.
    """
    raw = str(ctx.config.get("web.maintenance.root", "") or "").strip()
    if not raw:
        return posixpath.join(ctx.paths.shared, "maintenance")
    if raw.startswith("~"):
        raw = ctx.paths.home + raw[1:]
    elif not raw.startswith("/"):
        raw = posixpath.join(ctx.paths.home, raw)
    path = posixpath.normpath(raw)
    if any(character.isspace() for character in path):
        raise ConfigError("'web.maintenance.root' cannot contain whitespace.")
    return path


def maintenance_file(ctx: Context) -> str:
    """Return the remote path of the maintenance HTML file.

    Args:
        ctx: Host context.

    Returns:
        The absolute remote file path.
    """
    return posixpath.join(maintenance_root(ctx), "index.html")


def maintenance_is_active(ctx: Context) -> bool:
    """Return whether the maintenance page has been enabled on the server.

    Args:
        ctx: Host context.

    Returns:
        ``True`` when the maintenance page file exists.
    """
    return remote_exists(ctx, maintenance_file(ctx))


def maintenance_bypass_file(ctx: Context) -> str:
    """Return the remote file holding dynamically added bypass IPs.

    Args:
        ctx: Host context.

    Returns:
        The absolute remote file path.
    """
    return posixpath.join(ctx.paths.shared, "maintenance-bypass-ips")


def _validate_bypass_ip(value: str) -> str:
    """Validate and return an IP address or CIDR string.

    Args:
        value: Candidate IP or CIDR string.

    Returns:
        The trimmed input string.

    Raises:
        ConfigError: If the value is not a valid IP address or network.
    """
    cleaned = value.strip()
    if not cleaned or any(character.isspace() for character in cleaned):
        raise ConfigError(f"Invalid maintenance allow IP: {value!r}")
    try:
        ipaddress.ip_network(cleaned, strict=False)
    except ValueError as exc:
        raise ConfigError(f"Invalid maintenance allow IP: {cleaned!r}") from exc
    return cleaned


def _read_dynamic_bypass_ips(ctx: Context) -> list[str]:
    """Read dynamically added maintenance bypass IPs from the server.

    Args:
        ctx: Host context.

    Returns:
        A list of validated IP/CIDR strings.
    """
    if getattr(ctx, "connection", None) is None:
        return []
    path = maintenance_bypass_file(ctx)
    if not remote_exists(ctx, path):
        return []
    result = ctx.connection.run(f"cat {quote(path)}", hide=True, warn=True)
    if result.failed:
        return []
    ips: list[str] = []
    for line in result.stdout.splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        ips.append(_validate_bypass_ip(value))
    return ips


def _write_dynamic_bypass_ips(ctx: Context, ips: list[str]) -> None:
    """Persist dynamically added maintenance bypass IPs on the server.

    Args:
        ctx: Host context.
        ips: Validated IP/CIDR strings to store.
    """
    path = maintenance_bypass_file(ctx)
    if not ips:
        if remote_exists(ctx, path):
            command = f"rm -f {quote(path)}"
            result = ctx.connection.run(command, hide=True, warn=True)
            if result.failed:
                sudo_run(ctx, command, hide=True)
        return
    if not remote_is_dir(ctx, ctx.paths.shared):
        ensure_remote_dir(ctx, ctx.paths.shared, "750")
    content = "\n".join(ips) + "\n"
    write_remote_file(ctx, content, path, mode=0o600)


def _maintenance_allow_ips(ctx: Context) -> list[str]:
    """Return validated IP addresses allowed to bypass maintenance mode.

    Args:
        ctx: Host context.

    Returns:
        A list of IP/CIDR strings from config and the server bypass list.
    """
    raw = ctx.config.get("web.maintenance.allow_ips", [])
    if raw in (None, ""):
        allow_ips: list[str] = []
    else:
        if isinstance(raw, str):
            raw = [item.strip() for item in raw.split(",") if item.strip()]
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise ConfigError("'web.maintenance.allow_ips' must be a list of IP addresses.")
        allow_ips = [_validate_bypass_ip(item) for item in raw]
    return list(dict.fromkeys([*allow_ips, *_read_dynamic_bypass_ips(ctx)]))


def _current_client_ips(ctx: Context, override: str = "") -> list[str]:
    """Return the current SSH client IP address(es) to use for maintenance bypass.

    Args:
        ctx: Host context.
        override: Optional comma-separated IP/CIDR override.

    Returns:
        A list of validated IP/CIDR strings.
    """
    if override.strip():
        raw = [item for item in override.split(",") if item.strip()]
        return [_validate_bypass_ip(item) for item in raw]
    result = ctx.connection.run('printf "%s" "$SSH_CONNECTION"', hide=True, warn=True)
    candidates: list[str] = []
    if result.ok and result.stdout.strip():
        candidates.append(result.stdout.split()[0])
    if not candidates:
        fallback = ctx.connection.run('printf "%s" "$SSH_CLIENT"', hide=True, warn=True)
        if fallback.ok and fallback.stdout.strip():
            candidates.append(fallback.stdout.split()[0])
    ips: list[str] = []
    for candidate in candidates:
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            continue
        ips.append(candidate)
    if not ips:
        raise DeployError(
            "Could not determine the current SSH client IP address. "
            "Pass --ip=<address> to maintenance-enable-bypass/disable-bypass."
        )
    return list(dict.fromkeys(ips))


def _reject_maintenance_bypass_token(ctx: Context) -> None:
    """Reject the unsafe token-based maintenance bypass configuration.

    Args:
        ctx: Host context.

    Raises:
        ConfigError: If a bypass token is configured.
    """
    token = str(ctx.config.get("web.maintenance.bypass_token", "") or "").strip()
    if token:
        raise ConfigError(
            "'web.maintenance.bypass_token' is not supported because cookies can be sent "
            "before an HTTP-to-HTTPS redirect. Use web.maintenance.allow_ips or "
            "`maintenance-enable-bypass` instead."
        )


def maintenance_bypass_var(ctx: Context) -> str:
    """Return the nginx geo variable name for maintenance IP bypasses.

    Args:
        ctx: Host context.

    Returns:
        A valid nginx variable name without the leading ``$``.
    """
    site = str(ctx.config.get("web.site_name", ctx.config.app_name))
    safe_site = re.sub(r"[^A-Za-z0-9_]", "_", site)
    return f"maintenance_bypass_{safe_site}"


def render_maintenance_page(ctx: Context) -> str:
    """Render the built-in maintenance HTML page.

    Args:
        ctx: Host context.

    Returns:
        The rendered HTML document.
    """
    return render_template(
        "maintenance.html.j2",
        app_name=ctx.config.app_name,
        title=str(ctx.config.get("web.maintenance.title", "We'll be back soon")),
        message=str(
            ctx.config.get(
                "web.maintenance.message",
                "The site is temporarily unavailable for maintenance. Please try again shortly.",
            )
        ),
    )


def _ssl_config(ctx: Context, *, enabled_override: bool | None = None) -> dict[str, Any]:
    """Validate and return TLS settings for the web server templates.

    Args:
        ctx: Host context.
        enabled_override: Force TLS on or off, bypassing ``web.ssl.enabled``.

    Returns:
        The ``web.ssl`` section with normalized flags and paths.
    """
    ssl = dict(ctx.config.section("web.ssl"))
    ssl["enabled"] = (
        bool(ssl.get("enabled", False)) if enabled_override is None else enabled_override
    )
    ssl["redirect_http"] = bool(ssl.get("redirect_http", True))
    if ssl["enabled"]:
        certificate = ssl.get("certificate")
        certificate_key = ssl.get("certificate_key")
        if not certificate or not certificate_key:
            domains = configured_domains(ctx.config)
            cert_name = str(ctx.config.get("certificates.cert_name", "") or "").strip()
            if not cert_name and domains:
                cert_name = domains[0].strip()
            if not cert_name:
                raise ConfigError(
                    "web.ssl.enabled requires web.ssl.certificate and web.ssl.certificate_key "
                    "(or app.domain/certificates.cert_name to derive the certbot paths)."
                )
            certificate = certificate or f"/etc/letsencrypt/live/{cert_name}/fullchain.pem"
            certificate_key = certificate_key or f"/etc/letsencrypt/live/{cert_name}/privkey.pem"
        ssl["certificate"] = _validate_template_path(str(certificate), "web.ssl.certificate")
        ssl["certificate_key"] = _validate_template_path(
            str(certificate_key), "web.ssl.certificate_key"
        )
    ciphers = str(ssl.get("ciphers", DEFAULT_TLS_CIPHERS))
    if any(character in ciphers for character in ('"', "'", "\n", "\r", "\x00", ";", "{")):
        raise ConfigError("web.ssl.ciphers contains invalid characters.")
    ssl["ciphers"] = ciphers
    ssl["session_tickets"] = bool(ssl.get("session_tickets", False))
    return ssl


def _validated_static_media_roots(
    static_root: Any, media_root: Any
) -> tuple[str | None, str | None]:
    """Validate optional STATIC_ROOT and MEDIA_ROOT paths for web templates.

    Args:
        static_root: Raw STATIC_ROOT value.
        media_root: Raw MEDIA_ROOT value.

    Returns:
        A ``(static_root, media_root)`` tuple of validated paths or ``None``.
    """
    static = _validate_template_path(str(static_root), "STATIC_ROOT") if static_root else None
    media = _validate_template_path(str(media_root), "MEDIA_ROOT") if media_root else None
    return static, media


def _request_limits(
    ctx: Context, server: str, settings: dict[str, Any]
) -> tuple[str, dict[str, Any] | None]:
    """Validate body size and optional nginx rate limiting settings.

    Args:
        ctx: Host context.
        server: Selected web server.
        settings: Merged web server settings.

    Returns:
        A ``(client_max_body_size, rate_limit)`` tuple.
    """
    body_size = str(ctx.config.get("web.client_max_body_size", "25m"))
    if not BODY_SIZE_RE.match(body_size):
        raise ConfigError("web.client_max_body_size must look like 25m or 1048576.")
    rate_limit = _nginx_rate_limit(ctx, settings) if server == "nginx" else None
    return body_size, rate_limit


def _site_timeouts(settings: dict[str, Any]) -> dict[str, int]:
    """Validate nginx client/send timeout settings.

    Args:
        settings: Merged nginx server settings.

    Returns:
        A mapping of validated timeout values in seconds.
    """
    result: dict[str, int] = {}
    for key, default in (
        ("client_body_timeout", 60),
        ("client_header_timeout", 60),
        ("send_timeout", 60),
    ):
        try:
            value = int(settings.get(key, default))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"web.nginx.{key} must be an integer.") from exc
        if value <= 0:
            raise ConfigError(f"web.nginx.{key} must be greater than zero.")
        result[key] = value
    return result


def build_web_context(
    ctx: Context,
    server: str,
    *,
    ssl_enabled: bool | None = None,
    maintenance: bool | None = None,
) -> dict[str, Any]:
    """Collect the template context for a web server virtual host.

    Args:
        ctx: Host context.
        server: ``nginx`` or ``apache``.
        ssl_enabled: Force TLS on or off, bypassing ``web.ssl.enabled``.
        maintenance: Force maintenance mode on or off, bypassing the server state.

    Returns:
        Template variables for the selected web server.
    """
    ensure_env(ctx, quiet=True)
    release = require_current_release(ctx)
    web = django_web_config(ctx)
    serve_static = bool(ctx.config.get("web.serve_static", True))

    static_root = web["static_root"] if serve_static else None
    media_root = web["media_root"] if serve_static else None
    static_url = _local_url(web["static_url"], "/static/")
    media_url = _local_url(web["media_url"], "/media/")
    static_root, media_root = _validated_static_media_roots(static_root, media_root)

    if serve_static:
        for label, root in (("STATIC_ROOT", static_root), ("MEDIA_ROOT", media_root)):
            if root and release in root:
                print(
                    f"WARNING: {label} ({root}) is inside a release. It will break after the "
                    "next deploy; point it at a shared directory such as "
                    f"{ctx.paths.static} or {ctx.paths.media}."
                )
        if static_root is None:
            print(
                "WARNING: STATIC_ROOT is not set in Django settings; nginx/apache will not "
                f"serve static files. Configure STATIC_ROOT={ctx.paths.static}."
            )
        if static_url is None:
            print("WARNING: STATIC_URL is not a local path; the web config will not alias it.")
            static_root = None
        if static_root and not remote_exists(ctx, static_root):
            print(f"WARNING: STATIC_ROOT {static_root} does not exist yet; run `collectstatic`.")
        if media_url is None:
            print("WARNING: MEDIA_URL is absolute; the web server config will not alias it.")
            media_root = None
        if media_root and not remote_exists(ctx, media_root):
            if media_root.startswith(ctx.paths.home + "/"):
                ensure_remote_dir(ctx, media_root, "750")
            else:
                print(f"WARNING: MEDIA_ROOT {media_root} does not exist.")
                media_root = None

    domains = web_domains(ctx)
    ssl = _ssl_config(ctx, enabled_override=ssl_enabled)
    security_headers = _security_headers(ctx, bool(ssl["enabled"]))
    maintenance_active = maintenance_is_active(ctx) if maintenance is None else maintenance
    _reject_maintenance_bypass_token(ctx)
    allow_ips = _maintenance_allow_ips(ctx)
    acme_root = _validate_template_path(acme_webroot(ctx), "certificates.webroot")
    maint_root = _validate_template_path(maintenance_root(ctx), "web.maintenance.root")
    server_settings = _server_config(ctx, server)
    client_max_body_size = str(ctx.config.get("web.client_max_body_size", "25m"))
    if not BODY_SIZE_RE.match(client_max_body_size):
        raise ConfigError("web.client_max_body_size must look like 25m or 1048576.")
    rate_limit = _nginx_rate_limit(ctx, server_settings) if server == "nginx" else None

    timeouts = _site_timeouts(server_settings)
    return {
        "app_name": ctx.config.app_name,
        "environment": ctx.config.environment,
        "service_name": service_name(ctx),
        "domains": domains,
        "upstream": _upstream(ctx),
        "static_root": static_root.rstrip("/") if static_root else None,
        "static_url": static_url,
        "media_root": media_root.rstrip("/") if media_root else None,
        "media_url": media_url,
        "client_max_body_size": client_max_body_size,
        "proxy_timeout": int(ctx.config.get("web.proxy_timeout", 60)),
        "rate_limit": rate_limit,
        "ssl": ssl,
        "security_headers": security_headers,
        "acme_webroot": acme_root,
        "client_body_timeout": timeouts["client_body_timeout"],
        "client_header_timeout": timeouts["client_header_timeout"],
        "send_timeout": timeouts["send_timeout"],
        "maintenance": maintenance_active,
        "maintenance_file": maint_root + "/index.html",
        "maintenance_root": maint_root,
        "maintenance_allow_ips": allow_ips,
        "maintenance_allow_ip_patterns": [re.escape(ip) for ip in allow_ips],
        "maintenance_var": maintenance_bypass_var(ctx),
        "server": server,
    }


def render_web_config(
    ctx: Context,
    server: str,
    *,
    ssl_enabled: bool | None = None,
    maintenance: bool | None = None,
) -> str:
    """Render the nginx or Apache configuration for the application.

    Args:
        ctx: Host context.
        server: ``nginx`` or ``apache``.
        ssl_enabled: Force TLS on or off, bypassing ``web.ssl.enabled``.
        maintenance: Force maintenance mode on or off, bypassing the server state.

    Returns:
        The rendered configuration text.
    """
    context = build_web_context(ctx, server, ssl_enabled=ssl_enabled, maintenance=maintenance)
    template = "nginx.conf.j2" if server == "nginx" else "apache.conf.j2"
    return render_template(template, **context)


def _config_paths(ctx: Context, server: str) -> tuple[str, str | None, str, str, dict[str, Any]]:
    """Return the install path, enable link, test/reload commands, and settings.

    Args:
        ctx: Host context.
        server: ``nginx`` or ``apache``.

    Returns:
        A ``(config_path, site_link, test_command, reload_command, settings)`` tuple.
    """
    settings = _server_config(ctx, server)
    site = str(ctx.config.get("web.site_name", ctx.config.app_name))
    if not APP_NAME_RE.match(site):
        raise ConfigError("web.site_name contains invalid characters.")
    filename = str(settings["filename"]).format(site=site)
    if not filename or "/" in filename or filename in {".", ".."}:
        raise ConfigError("web nginx/apache filename must be a plain file name.")
    config_dir = str(settings["config_dir"])
    enabled_dir = settings.get("enabled_dir")
    enabled_dir = str(enabled_dir) if enabled_dir else None
    config_path = posixpath.join(config_dir, filename)
    site_link = posixpath.join(enabled_dir, filename) if enabled_dir else None
    return (
        config_path,
        site_link,
        str(settings["test_command"]),
        str(settings["reload_command"]),
        settings,
    )


def _apache_modules(
    settings: dict[str, Any], ssl: dict[str, Any], *, maintenance: bool = False
) -> list[str]:
    """Return Apache modules required by the site, adding ``ssl`` when enabled.

    Args:
        settings: Merged Apache server settings.
        ssl: Validated SSL settings.
        maintenance: Whether maintenance mode requires the rewrite module.

    Returns:
        Deduplicated module names.
    """
    modules = list(settings.get("modules") or [])
    if ssl.get("enabled") and "ssl" not in modules:
        modules.append("ssl")
    if maintenance and "rewrite" not in modules:
        modules.append("rewrite")
    return modules


def _enable_apache_modules(
    ctx: Context,
    settings: dict[str, Any],
    ssl: dict[str, Any],
    *,
    maintenance: bool = False,
) -> None:
    """Enable missing Apache modules with ``a2enmod`` when available.

    Args:
        ctx: Host context.
        settings: Merged Apache server settings.
        ssl: Validated SSL settings.
        maintenance: Whether maintenance mode requires the rewrite module.
    """
    modules = _apache_modules(settings, ssl, maintenance=maintenance)
    if not modules:
        return
    loaded = ctx.connection.run("apache2ctl -M", hide=True, warn=True)
    if not loaded.ok:
        print("WARNING: could not list Apache modules; relying on configtest to verify them.")
        return
    output = loaded.stdout.lower()
    missing = [module for module in modules if f"{module}_module" not in output]
    if not missing:
        return
    if not command_exists(ctx, "a2enmod"):
        print(
            "WARNING: missing Apache modules "
            f"({', '.join(missing)}), but a2enmod is unavailable; enable them manually."
        )
        return
    for module in missing:
        print(f"  sudo required to enable Apache module {module}")
        sudo_run(ctx, f"a2enmod {quote(module)}", hide=False)


def _install_site(ctx: Context, content: str, config_path: str, site_link: str | None) -> None:
    """Install the site file and, when configured, enable it with a symlink.

    Args:
        ctx: Host context.
        content: Rendered configuration text.
        config_path: Destination path in the available-sites directory.
        site_link: Optional enabled-sites symlink path.
    """
    config_dir = posixpath.dirname(config_path)
    if not remote_is_dir(ctx, config_dir):
        raise DeployError(
            f"Web server configuration directory does not exist: {config_dir}. "
            "Is the web server installed?"
        )
    write_remote_file(ctx, content, config_path, mode=0o600)
    print(f"Installed web server config: {config_path}")
    if site_link:
        link_dir = posixpath.dirname(site_link)
        if not remote_is_dir(ctx, link_dir):
            raise DeployError(f"Web server enabled-sites directory does not exist: {link_dir}")
        link_remote(ctx, config_path, site_link)
        print(f"Enabled site: {site_link}")


def test_web_config(ctx: Context, command: str) -> Result:
    """Run the web server configuration test, retrying with sudo when permitted.

    Args:
        ctx: Host context.
        command: Server config test command.

    Returns:
        The final command result.
    """
    result = ctx.connection.run(command, hide=False, warn=True)
    if result.failed and allow_sudo(ctx):
        print("Configuration test failed as the deploy user; retrying with sudo.")
        result = sudo_run(ctx, command, hide=False, warn=True)
    return result


def setup_web(
    ctx: Context,
    server_override: str | None = None,
    *,
    dry_run: bool = False,
    ssl_enabled: bool | None = None,
    maintenance: bool | None = None,
) -> str:
    """Render, install, test, and reload the web server site configuration.

    Args:
        ctx: Host context.
        server_override: Optional ``--server`` value.
        dry_run: Print the configuration without installing it.
        ssl_enabled: Force TLS on or off, bypassing ``web.ssl.enabled``.
        maintenance: Force maintenance mode on or off, bypassing the server state.

    Returns:
        The rendered configuration.
    """
    server = web_server(ctx, server_override)
    maintenance_active = maintenance_is_active(ctx) if maintenance is None else maintenance
    content = render_web_config(
        ctx, server, ssl_enabled=ssl_enabled, maintenance=maintenance_active
    )
    if dry_run:
        print(content)
        return content

    config_path, site_link, test_command, reload_command, settings = _config_paths(ctx, server)
    if server == "apache":
        _enable_apache_modules(
            ctx,
            settings,
            _ssl_config(ctx, enabled_override=ssl_enabled),
            maintenance=maintenance_active,
        )

    _install_site(ctx, content, config_path, site_link)

    if not bool(ctx.config.get("web.manage_service", True)):
        print("web.manage_service is false; validate and reload manually:")
        print(f"  sudo {test_command}")
        print(f"  sudo {reload_command}")
        return content

    print(f"Testing {server} configuration.")
    result = test_web_config(ctx, test_command)
    if result.failed:
        raise DeployError(
            f"{server} configuration test failed. The site config was installed at "
            f"{config_path}, but the running server was not reloaded.\n"
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    print(f"Reloading {server}.")
    sudo_run(ctx, reload_command, hide=False)
    print(f"Web server configured for {', '.join(web_domains(ctx))}.")
    return content


def _ensure_maintenance_dir(ctx: Context, root: str) -> None:
    """Create a private maintenance directory when missing and secure its mode.

    Args:
        ctx: Host context.
        root: Absolute remote directory path.
    """
    if not remote_is_dir(ctx, root):
        command = f"mkdir -p {quote(root)}"
        result = ctx.connection.run(command, hide=True, warn=True)
        if result.failed:
            sudo_run(ctx, command, hide=True)
    command = f"chmod 700 {quote(root)}"
    result = ctx.connection.run(command, hide=True, warn=True)
    if result.failed:
        sudo_run(ctx, command, hide=True)


def _grant_maintenance_access(ctx: Context, root: str) -> None:
    """Grant only the web server user access to the maintenance page and its path.

    Args:
        ctx: Host context.
        root: Maintenance page directory on the server.
    """
    server = web_server(ctx)
    settings = _server_config(ctx, server)
    web_user = str(ctx.config.get("web.user", settings.get("user", "www-data")))
    if not APP_NAME_RE.match(web_user):
        raise ConfigError("web.user contains invalid characters.")
    if not command_exists(ctx, "setfacl"):
        raise DeployError(
            "Cannot safely grant the web server access to the maintenance page without "
            "setfacl. Install the acl package and retry."
        )
    if not ctx.connection.run(f"id -u {quote(web_user)}", hide=True, warn=True).ok:
        raise DeployError(f"Web server user does not exist: {web_user}")

    home = posixpath.normpath(ctx.paths.home)
    directories = [root]
    current = posixpath.dirname(root)
    while current == home or current.startswith(home + "/"):
        directories.append(current)
        if current == home:
            break
        current = posixpath.dirname(current)
    for directory in directories:
        permissions = "rx" if directory == root else "x"
        acl = quote(f"u:{web_user}:{permissions}")
        command = f"setfacl -m {acl} -- {quote(directory)}"
        result = ctx.connection.run(command, hide=True, warn=True)
        if result.failed:
            sudo_run(ctx, command, hide=True)

    page_acl = quote(f"u:{web_user}:r")
    command = f"setfacl -m {page_acl} -- {quote(maintenance_file(ctx))}"
    result = ctx.connection.run(command, hide=True, warn=True)
    if result.failed:
        sudo_run(ctx, command, hide=True)


def _write_maintenance_page(ctx: Context) -> None:
    """Install the rendered maintenance HTML page on the server.

    Args:
        ctx: Host context.
    """
    root = maintenance_root(ctx)
    _ensure_maintenance_dir(ctx, root)
    write_remote_file(ctx, render_maintenance_page(ctx), maintenance_file(ctx), mode=0o600)
    _grant_maintenance_access(ctx, root)


def _remove_maintenance_page(ctx: Context) -> None:
    """Remove the remote maintenance HTML page if it exists.

    Args:
        ctx: Host context.
    """
    path = maintenance_file(ctx)
    if not remote_exists(ctx, path):
        return
    command = f"rm -f {quote(path)}"
    result = ctx.connection.run(command, hide=True, warn=True)
    if result.failed:
        sudo_run(ctx, command, hide=True)


@deployment_task
def maintenance_enable_bypass(c: Context, ip: str = "") -> None:
    """Add the current SSH client IP address to the maintenance bypass list."""
    ctx = load_context(c)
    ips = _current_client_ips(ctx, ip)
    existing = _read_dynamic_bypass_ips(ctx)
    added = [address for address in ips if address not in existing]
    if added:
        _write_dynamic_bypass_ips(ctx, [*existing, *added])
        if maintenance_is_active(ctx):
            setup_web(ctx, maintenance=True)
        print(f"Added {', '.join(added)} to the maintenance bypass list.")
    else:
        print(f"{', '.join(ips)} is already in the maintenance bypass list.")
    if not maintenance_is_active(ctx):
        print("Maintenance mode is not enabled; the bypass will apply next enable.")


@deployment_task
def maintenance_disable_bypass(c: Context, ip: str = "") -> None:
    """Remove the current SSH client IP address from the maintenance bypass list."""
    ctx = load_context(c)
    ips = _current_client_ips(ctx, ip)
    existing = _read_dynamic_bypass_ips(ctx)
    removed = [address for address in ips if address in existing]
    if removed:
        remaining = [address for address in existing if address not in ips]
        _write_dynamic_bypass_ips(ctx, remaining)
        if maintenance_is_active(ctx):
            setup_web(ctx, maintenance=True)
        print(f"Removed {', '.join(removed)} from the maintenance bypass list.")
    else:
        print(f"{', '.join(ips)} is not in the maintenance bypass list.")


@deployment_task
def maintenance_enable(c: Context) -> None:
    """Enable the web server maintenance page."""
    ctx = load_context(c)
    _write_maintenance_page(ctx)
    setup_web(ctx, maintenance=True)
    print("Maintenance mode enabled.")


@deployment_task
def maintenance_disable(c: Context) -> None:
    """Disable the web server maintenance page."""
    ctx = load_context(c)
    setup_web(ctx, maintenance=False)
    _remove_maintenance_page(ctx)
    try:
        ips = _current_client_ips(ctx)
    except DeployError as exc:
        print(f"WARNING: could not clean up the current IP from the bypass list: {exc}")
    else:
        existing = _read_dynamic_bypass_ips(ctx)
        removed = [address for address in ips if address in existing]
        if removed:
            remaining = [address for address in existing if address not in ips]
            _write_dynamic_bypass_ips(ctx, remaining)
            print(f"Removed {', '.join(removed)} from the maintenance bypass list.")
    print("Maintenance mode disabled.")


@deployment_task
def maintenance_status(c: Context) -> None:
    """Show whether the maintenance page is enabled."""
    ctx = load_context(c)
    if maintenance_is_active(ctx):
        print(f"Maintenance mode is enabled ({maintenance_file(ctx)}).")
    else:
        print("Maintenance mode is disabled.")


def apply_static_acl(ctx: Context, server_override: str | None = None) -> None:
    """Grant the web server user read access to static and media roots via ACLs.

    Args:
        ctx: Host context.
        server_override: Optional ``--server`` value used to pick the web user.
    """
    server = web_server(ctx, server_override)
    settings = _server_config(ctx, server)
    web_user = str(ctx.config.get("web.user", settings.get("user", "www-data")))
    if not APP_NAME_RE.match(web_user):
        raise ConfigError("web.user contains invalid characters.")
    if not command_exists(ctx, "id"):
        raise DeployError("Cannot verify the web server user on this host.")

    webcfg = django_web_config(ctx)
    roots = [
        path
        for path in (webcfg.get("static_root"), webcfg.get("media_root"))
        if path and remote_exists(ctx, path)
    ]
    if not roots:
        print("No existing STATIC_ROOT/MEDIA_ROOT paths to grant to the web server.")
        return
    if not command_exists(ctx, "setfacl"):
        print(
            "WARNING: setfacl is not installed. The web server may be unable to traverse "
            "your home directory. Install acl, serve static with WhiteNoise, or set "
            "web.serve_static: false."
        )
        return
    if not ctx.connection.run(f"id -u {quote(web_user)}", hide=True, warn=True).ok:
        raise DeployError(f"Web server user does not exist: {web_user}")

    ancestors: set[str] = set()
    for root in roots:
        current = posixpath.dirname(root)
        while current == ctx.paths.home or current.startswith(ctx.paths.home + "/"):
            ancestors.add(current)
            if current == ctx.paths.home:
                break
            current = posixpath.dirname(current)
    for directory in sorted(ancestors, key=len):
        ctx.connection.run(f"setfacl -m u:{quote(web_user)}:x {quote(directory)}", hide=True)
    for root in roots:
        print(f"Granting {web_user} read access to {root}")
        ctx.connection.run(f"setfacl -R -m u:{quote(web_user)}:rX {quote(root)}", hide=True)
        ctx.connection.run(
            f"find {quote(root)} -type d -exec setfacl -m d:u:{quote(web_user)}:rX {{}} +",
            hide=True,
        )


@deployment_task
def web_setup(c: Context, server: str = "", dry_run: bool = False) -> None:
    """Render and install nginx/apache config, test it, and reload the web server."""
    ctx = load_context(c)
    setup_web(ctx, server or None, dry_run=dry_run)


@deployment_task
def web_permissions(c: Context, server: str = "") -> None:
    """Grant the web server ACL access to STATIC_ROOT and MEDIA_ROOT."""
    ctx = load_context(c)
    apply_static_acl(ctx, server or None)


def reload_web(ctx: Context, server_override: str | None = None) -> None:
    """Test and reload the web server after a configuration or certificate change.

    Args:
        ctx: Host context.
        server_override: Optional server name that takes precedence over config.
    """
    active = web_server(ctx, server_override)
    _, _, test_command, reload_command, _ = _config_paths(ctx, active)
    result = test_web_config(ctx, test_command)
    if result.failed:
        raise DeployError(f"{active} configuration test failed.\n{result.stderr.strip()}")
    sudo_run(ctx, reload_command, hide=False)
    print(f"Reloaded {active}.")


@deployment_task
def web_reload(c: Context, server: str = "") -> None:
    """Test and reload the configured web server without reinstalling its site file."""
    reload_web(load_context(c), server or None)
