# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy import certificates
from deploy.certificates import certificate_name, install_arguments
from deploy.config import ConfigError, DeployConfig
from deploy.errors import DeployError
from deploy.templates import render_template
from deploy.web import acme_webroot


def make_context(tmp_path: Path, data: dict) -> SimpleNamespace:
    return SimpleNamespace(
        config=DeployConfig(data=data, environment="production", path=tmp_path / "deploy.yaml"),
        paths=SimpleNamespace(home="/home/deploy"),
    )


def test_certificate_install_arguments(tmp_path: Path) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example", "domains": ["example.com", "www.example.com"]},
            "certificates": {
                "email": "admin@example.com",
                "staging": True,
                "install_args": "--preferred-challenges http",
            },
            "web": {"ssl": {"certificate": "/etc/letsencrypt/live/example-lineage/fullchain.pem"}},
        },
    )
    arguments = install_arguments(
        ctx,
        ["example.com", "www.example.com"],
        "/var/www/example/acme-challenge",
    )
    assert certificate_name(ctx, ["example.com"]) == "example-lineage"
    assert arguments[:12] == [
        "certonly",
        "--webroot",
        "--webroot-path",
        "/var/www/example/acme-challenge",
        "--cert-name",
        "example-lineage",
        "--email",
        "admin@example.com",
        "--agree-tos",
        "--non-interactive",
        "--keep-until-expiring",
        "-d",
    ]
    assert arguments[12:] == [
        "example.com",
        "-d",
        "www.example.com",
        "--staging",
        "--preferred-challenges",
        "http",
    ]


def test_certificate_install_requires_email(tmp_path: Path) -> None:
    ctx = make_context(
        tmp_path,
        {"app": {"name": "example", "domains": ["example.com"]}, "certificates": {}},
    )
    with pytest.raises(ConfigError, match=r"certificates\.email"):
        install_arguments(ctx, ["example.com"], "/var/www/example/acme-challenge")


def test_certificate_install_rejects_wildcards(tmp_path: Path) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example", "domains": ["example.com"]},
            "certificates": {"email": "admin@example.com"},
        },
    )
    with pytest.raises(DeployError, match="Wildcard"):
        install_arguments(ctx, ["*.example.com"], "/var/www/example/acme-challenge")


def test_acme_webroot_defaults_and_override(tmp_path: Path) -> None:
    ctx = make_context(tmp_path, {"app": {"name": "example"}})
    assert acme_webroot(ctx) == "/var/www/example/acme-challenge"

    ctx = make_context(
        tmp_path,
        {"app": {"name": "example"}, "certificates": {"webroot": "srv/acme"}},
    )
    assert acme_webroot(ctx) == "/home/deploy/srv/acme"


def test_web_templates_include_acme_challenge() -> None:
    context = {
        "app_name": "example",
        "environment": "production",
        "service_name": "example",
        "domains": ["example.com"],
        "upstream": "127.0.0.1:8000",
        "static_root": None,
        "static_url": "/static/",
        "media_root": None,
        "media_url": "/media/",
        "client_max_body_size": "25m",
        "proxy_timeout": 60,
        "acme_webroot": "/var/www/example/acme-challenge",
        "ssl": {
            "enabled": True,
            "redirect_http": True,
            "certificate": "/etc/letsencrypt/live/example.com/fullchain.pem",
            "certificate_key": "/etc/letsencrypt/live/example.com/privkey.pem",
        },
    }
    nginx = render_template("nginx.conf.j2", **context)
    assert "location ^~ /.well-known/acme-challenge/" in nginx
    assert "root /var/www/example/acme-challenge;" in nginx
    assert "return 301 https://$host$request_uri;" in nginx

    apache = render_template("apache.conf.j2", **context)
    assert "Alias /.well-known/acme-challenge/" in apache
    assert "/var/www/example/acme-challenge/.well-known/acme-challenge/" in apache


def test_certificate_install_arguments_for_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example", "domains": ["example.com"]},
            "certificates": {"email": "admin@example.com"},
        },
    )
    nginx_args = install_arguments(
        ctx, ["example.com"], "/var/www/example/acme-challenge", authenticator="nginx"
    )
    assert nginx_args[:5] == [
        "certonly",
        "--nginx",
        "--cert-name",
        "example.com",
        "--email",
    ]
    assert "--webroot" not in nginx_args

    apache_args = install_arguments(
        ctx, ["example.com"], "/var/www/example/acme-challenge", authenticator="apache"
    )
    assert apache_args[:3] == ["certonly", "--apache", "--cert-name"]


def test_authenticator_auto_prefers_matching_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example", "domains": ["example.com"]},
            "web": {"server": "nginx"},
        },
    )
    monkeypatch.setattr(
        certificates, "_available_certbot_plugins", lambda _ctx: {"nginx", "webroot"}
    )
    assert certificates.certificate_authenticator(ctx, "nginx") == "nginx"

    monkeypatch.setattr(certificates, "_available_certbot_plugins", lambda _ctx: {"webroot"})
    assert certificates.certificate_authenticator(ctx, "nginx") == "webroot"
    assert certificates.certificate_authenticator(ctx, "apache") == "webroot"

    monkeypatch.setattr(certificates, "_available_certbot_plugins", lambda _ctx: {"apache"})
    assert certificates.certificate_authenticator(ctx, "apache") == "apache"


def test_authenticator_explicit_webroot(tmp_path: Path) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example", "domains": ["example.com"]},
            "certificates": {"authenticator": "webroot"},
            "web": {"server": "nginx"},
        },
    )
    assert certificates.certificate_authenticator(ctx, "nginx") == "webroot"


def test_certificate_install_supports_multiple_sans(tmp_path: Path) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example"},
            "certificates": {"email": "admin@example.com"},
        },
    )
    arguments = install_arguments(
        ctx,
        ["example.com", "www.example.com", "shop.example.com"],
        "/var/www/example/acme-challenge",
        authenticator="nginx",
    )
    domain_flags = [arguments[index + 1] for index, value in enumerate(arguments) if value == "-d"]
    assert domain_flags == ["example.com", "www.example.com", "shop.example.com"]


def test_certificate_install_dns_wildcard_arguments(tmp_path: Path) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example", "domains": ["*.example.com", "example.com"]},
            "certificates": {
                "email": "admin@example.com",
                "authenticator": "dns",
                "dns": {
                    "plugin": "dns-cloudflare",
                    "credentials": "/etc/letsencrypt/cloudflare.ini",
                    "propagation_seconds": 30,
                    "args": "--dns-cloudflare-zone example.com",
                },
            },
        },
    )
    arguments = install_arguments(
        ctx,
        ["*.example.com", "example.com"],
        "/var/www/example/acme-challenge",
        authenticator="dns",
    )
    assert arguments[:3] == ["certonly", "--dns-cloudflare", "--dns-cloudflare-credentials"]
    assert "/etc/letsencrypt/cloudflare.ini" in arguments
    assert "--dns-cloudflare-propagation-seconds" in arguments
    assert "30" in arguments
    assert "--dns-cloudflare-zone" in arguments
    assert certificate_name(ctx, ["*.example.com", "example.com"]) == "example.com"


def test_authenticator_auto_uses_dns_for_wildcards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example", "domains": ["*.example.com", "example.com"]},
            "certificates": {"dns": {"plugin": "cloudflare"}},
            "web": {"server": "nginx"},
        },
    )
    monkeypatch.setattr(
        certificates, "_available_certbot_plugins", lambda _ctx: {"nginx", "webroot"}
    )
    assert (
        certificates.certificate_authenticator(ctx, "nginx", ["*.example.com", "example.com"])
        == "dns"
    )


def test_auto_wildcard_requires_dns_plugin(tmp_path: Path) -> None:
    ctx = make_context(
        tmp_path,
        {
            "app": {"name": "example", "domains": ["*.example.com"]},
            "certificates": {"email": "admin@example.com"},
        },
    )
    with pytest.raises(ConfigError, match=r"dns\.plugin"):
        certificates.certificate_authenticator(ctx, "nginx", ["*.example.com"])
