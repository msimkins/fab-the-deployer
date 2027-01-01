# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy import web
from deploy.config import ConfigError, DeployConfig
from deploy.templates import render_template

COMMON = {
    "app_name": "example",
    "environment": "production",
    "service_name": "example",
    "domains": ["example.com", "www.example.com"],
    "upstream": "127.0.0.1:8000",
    "static_root": "/home/deploy/apps/example/shared/staticfiles",
    "static_url": "/static/",
    "media_root": "/home/deploy/apps/example/shared/media",
    "media_url": "/media/",
    "client_max_body_size": "25m",
    "proxy_timeout": 60,
    "ssl": {
        "enabled": False,
        "redirect_http": True,
        "certificate": "/etc/letsencrypt/live/example.com/fullchain.pem",
        "certificate_key": "/etc/letsencrypt/live/example.com/privkey.pem",
    },
}


def test_nginx_http_config() -> None:
    rendered = render_template("nginx.conf.j2", **COMMON)
    assert "server_name example.com www.example.com;" in rendered
    assert "proxy_pass http://127.0.0.1:8000;" in rendered
    assert "alias /home/deploy/apps/example/shared/staticfiles/;" in rendered
    assert "listen 443" not in rendered


def test_nginx_ssl_redirect_config() -> None:
    context = dict(COMMON)
    context["ssl"] = {**COMMON["ssl"], "enabled": True}
    rendered = render_template("nginx.conf.j2", **context)
    assert "return 301 https://$host$request_uri;" in rendered
    assert "listen 443 ssl;" in rendered
    assert "ssl_certificate /etc/letsencrypt/live/example.com/fullchain.pem;" in rendered


def test_apache_http_config() -> None:
    rendered = render_template("apache.conf.j2", **COMMON)
    assert "<VirtualHost *:80>" in rendered
    assert "ProxyPass / http://127.0.0.1:8000/ retry=0" in rendered
    assert "Alias /static/ /home/deploy/apps/example/shared/staticfiles/" in rendered
    assert 'RequestHeader set X-Forwarded-Proto "http"' in rendered
    assert "X-Forwarded-Host" not in rendered
    assert "443" not in rendered


def test_apache_ssl_config() -> None:
    context = dict(COMMON)
    context["ssl"] = {**COMMON["ssl"], "enabled": True}
    rendered = render_template("apache.conf.j2", **context)
    assert "Redirect permanent / https://example.com/" in rendered
    assert "<VirtualHost *:443>" in rendered
    assert "SSLEngine on" in rendered


def test_systemd_unit_escapes_percent() -> None:
    rendered = render_template(
        "systemd-user.service.j2",
        app_name="example",
        environment="production",
        service_name="example",
        current_dir="/home/deploy/apps/100%/current",
        env_file="/home/deploy/apps/example/shared/.env",
        venv="/home/deploy/apps/example/venv",
        gunicorn="/home/deploy/apps/example/venv/bin/gunicorn",
        gunicorn_conf="/home/deploy/apps/example/shared/gunicorn.conf.py",
        wsgi_target="config.wsgi:application",
        restart_sec=5,
        stop_timeout=40,
    )
    assert "WorkingDirectory=/home/deploy/apps/100%%/current" in rendered
    assert "EnvironmentFile=/home/deploy/apps/example/shared/.env" in rendered
    assert "Environment=VIRTUAL_ENV=/home/deploy/apps/example/venv" in rendered
    assert (
        "Environment=PATH=/home/deploy/apps/example/venv/bin:"
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    ) in rendered
    assert "UnsetEnvironment=PYTHONHOME PYTHONPATH" in rendered
    assert "ExecStart=/home/deploy/apps/example/venv/bin/gunicorn" in rendered


def test_gunicorn_config_is_valid_python() -> None:
    rendered = render_template(
        "gunicorn.conf.py.j2",
        bind="127.0.0.1:8000",
        workers=3,
        worker_class="gthread",
        threads=2,
        timeout=60,
        graceful_timeout=30,
        keepalive=5,
        max_requests=1000,
        max_requests_jitter=100,
        access_log="/home/deploy/apps/example/shared/logs/access.log",
        error_log="/home/deploy/apps/example/shared/logs/error.log",
        log_level="info",
    )
    compile(rendered, "gunicorn.conf.py", "exec")
    assert "bind = '127.0.0.1:8000'" in rendered
    assert "worker_class = 'gthread'" in rendered


def test_gunicorn_sync_worker_omits_threads() -> None:
    rendered = render_template(
        "gunicorn.conf.py.j2",
        bind="127.0.0.1:8000",
        workers=3,
        worker_class="sync",
        threads=2,
        timeout=60,
        graceful_timeout=30,
        keepalive=5,
        max_requests=1000,
        max_requests_jitter=100,
        access_log="/tmp/a.log",
        error_log="/tmp/e.log",
        log_level="info",
    )
    assert "threads" not in rendered


def test_env_template() -> None:
    rendered = render_template(
        "env.j2",
        env={"DJANGO_DEBUG": "false", "DJANGO_SECRET_KEY": "abc\\$def"},
    )
    assert 'DJANGO_DEBUG="false"' in rendered
    assert 'DJANGO_SECRET_KEY="abc\\$def"' in rendered


def test_nginx_maintenance_config() -> None:
    context = dict(COMMON)
    context.update(
        {
            "maintenance": True,
            "maintenance_file": "/var/www/example/maintenance/index.html",
            "maintenance_root": "/var/www/example/maintenance",
        }
    )
    rendered = render_template("nginx.conf.j2", **context)
    assert "return 503;" in rendered
    assert "error_page 503 /maintenance.html;" in rendered
    assert "alias /var/www/example/maintenance/index.html;" in rendered
    assert "if ($maintenance_bypass = 0)" in rendered
    assert "proxy_pass http://127.0.0.1:8000;" in rendered
    assert "$cookie_maintenance_bypass" not in rendered


def test_apache_maintenance_config() -> None:
    context = dict(COMMON)
    context.update(
        {
            "maintenance": True,
            "maintenance_file": "/var/www/example/maintenance/index.html",
            "maintenance_root": "/var/www/example/maintenance",
        }
    )
    rendered = render_template("apache.conf.j2", **context)
    assert "ErrorDocument 503 /maintenance.html" in rendered
    assert "Alias /maintenance.html /var/www/example/maintenance/index.html" in rendered
    assert "RewriteRule ^ - [R=503,L]" in rendered
    assert "ProxyPass / http://127.0.0.1:8000/" in rendered
    assert "%{HTTP_COOKIE}" not in rendered


def test_maintenance_page_template() -> None:
    rendered = render_template(
        "maintenance.html.j2",
        app_name="example",
        title="Back soon",
        message="Service is being upgraded.",
    )
    assert "<title>Back soon - example</title>" in rendered
    assert "<h1>Back soon</h1>" in rendered
    assert "Service is being upgraded." in rendered


def test_nginx_security_headers() -> None:
    context = dict(COMMON)
    context["security_headers"] = [
        {"name": "X-Content-Type-Options", "value": "nosniff"},
        {"name": "Strict-Transport-Security", "value": "max-age=31536000"},
    ]
    rendered = render_template("nginx.conf.j2", **context)
    assert 'add_header X-Content-Type-Options "nosniff" always;' in rendered
    assert 'add_header Strict-Transport-Security "max-age=31536000" always;' in rendered


def test_apache_security_headers() -> None:
    context = dict(COMMON)
    context["security_headers"] = [{"name": "X-Content-Type-Options", "value": "nosniff"}]
    rendered = render_template("apache.conf.j2", **context)
    assert 'Header always set X-Content-Type-Options "nosniff"' in rendered


def test_security_headers_config_defaults_and_overrides(tmp_path: Path) -> None:
    def ctx(data: dict) -> SimpleNamespace:
        return SimpleNamespace(
            config=DeployConfig(data=data, environment="production", path=tmp_path / "deploy.yaml")
        )

    headers = {item["name"]: item["value"] for item in web._security_headers(ctx({}), False)}
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "Strict-Transport-Security" not in headers

    tls = {item["name"]: item["value"] for item in web._security_headers(ctx({}), True)}
    assert "Strict-Transport-Security" in tls

    overridden = {
        item["name"]: item["value"]
        for item in web._security_headers(
            ctx(
                {
                    "web": {
                        "security_headers": {
                            "X-Frame-Options": "DENY",
                            "Referrer-Policy": None,
                            "X-Custom": "value",
                        }
                    }
                }
            ),
            False,
        )
    }
    assert overridden["X-Frame-Options"] == "DENY"
    assert "Referrer-Policy" not in overridden
    assert overridden["X-Custom"] == "value"

    assert web._security_headers(ctx({"web": {"security_headers": False}}), True) == []

    with pytest.raises(ConfigError, match="header name"):
        web._security_headers(ctx({"web": {"security_headers": {"Bad Name": "x"}}}), False)
    with pytest.raises(ConfigError, match="Invalid character"):
        web._security_headers(ctx({"web": {"security_headers": {"X-Test": 'bad"value'}}}), False)


def test_systemd_unit_includes_hardening() -> None:
    rendered = render_template(
        "systemd-user.service.j2",
        app_name="example",
        environment="production",
        service_name="example",
        current_dir="/home/deploy/apps/example/current",
        env_file="/home/deploy/apps/example/shared/.env",
        venv="/home/deploy/apps/example/venv",
        gunicorn="/home/deploy/apps/example/venv/bin/gunicorn",
        gunicorn_conf="/home/deploy/apps/example/shared/gunicorn.conf.py",
        wsgi_target="config.wsgi:application",
        restart_sec=5,
        stop_timeout=40,
    )
    for directive in (
        "PrivateDevices=true",
        "ProtectKernelTunables=true",
        "ProtectKernelModules=true",
        "ProtectControlGroups=true",
        "ProtectClock=true",
        "ProtectHostname=true",
        "LockPersonality=true",
        "RestrictRealtime=true",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
    ):
        assert directive in rendered


def test_tls_templates_include_session_and_cipher_settings() -> None:
    context = dict(COMMON)
    context["ssl"] = {
        **COMMON["ssl"],
        "enabled": True,
        "ciphers": "ECDHE-RSA-AES128-GCM-SHA256",
        "session_tickets": False,
    }
    nginx = render_template("nginx.conf.j2", **context)
    assert "ssl_ciphers ECDHE-RSA-AES128-GCM-SHA256;" in nginx
    assert "ssl_session_cache shared:SSL:10m;" in nginx
    assert "ssl_session_tickets off;" in nginx
    assert "client_body_timeout 60s;" in nginx
    assert "limit_req_zone" in render_template(
        "nginx.conf.j2",
        **{
            **context,
            "rate_limit": {
                "zone": "example_limit",
                "size": "10m",
                "rate": "10r/s",
                "burst": 20,
            },
        },
    )
    apache = render_template("apache.conf.j2", **context)
    assert "SSLCipherSuite ECDHE-RSA-AES128-GCM-SHA256" in apache
    assert "SSLSessionTickets off" in apache
