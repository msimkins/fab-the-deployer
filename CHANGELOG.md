# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.0] - 2027-01-01

### Added

- `security-audit` task (and `doctor --security`) checking `.env`/backup modes, debug
  mode, loopback binding, TLS and certificate expiry, security headers, SSH host-key
  verification, and systemd unit hardening.
- `security.strict_host_keys` (default `true`) with per-host `hosts[].strict_host_keys`
  overrides; SSH host keys are now verified against `~/.ssh/known_hosts` by default.
- `config-diff`, `env-rotate-secret`, `certificate-check`, `db-verify`,
  `db-restore --dry-run`, `deploy --dry-run`, `logs-prune`, `releases-size`, and
  `disk-check` tasks.
- `db-backup` verifies new backups by default (`--no-verify` to skip), and downloaded
  backups are written with mode `0600`.
- `web.ssl.ciphers`, `web.ssl.session_tickets`, nginx `client_body_timeout`,
  `client_header_timeout`, `send_timeout`, and optional `web.nginx.rate_limit`; TLS
  session cache settings and hardened systemd unit directives.
- Archive validation for external `.tar.gz` sources (path traversal, escaping links,
  special files) and extraction with `--no-same-permissions`; expanded default secret
  exclusions (`.envrc`, `.secrets`, `.aws`, `.ssh`, `*.pem`, `*.key`, `*.p12`, `*.pfx`,
  `*.jks`, `id_rsa*`, `id_ed25519*`, `secrets.*`).
- `config-show --unmask`; all `app.env` values are masked by default.
- Comprehensive configuration and task documentation including staging examples.

- `config-update` Fabric task to re-render the remote `.env`, gunicorn/systemd files, and
  nginx/Apache configuration from an edited `deploy.yaml` without uploading a release,
  with `--env`, `--force-env`, `--web`, `--restart`, and `--dry-run` options.
- `config-check` and `config-show` local tasks for validating the merged configuration and
  printing it with secret-looking values masked.
- `docs/configuration.md` reference covering every configuration option, plus a fully
  commented `deploy.example.yaml`/`deploy.yaml` starter containing production settings
  and a commented staging overlay.
- `web.security_headers` option adding `X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy`, and HSTS (when TLS is enabled) to nginx and Apache site configs.

### Changed

- `config-update --env` refreshes generated environment variables while preserving the
  existing `DJANGO_SECRET_KEY`; `--force-env` still rotates it.

### Security

- The installer now refuses to write tool files, wrapper files, or the example config
  through symbolic links.
- SSH host key verification is enforced by default with a per-host/global opt-out.
- `write_private_file` now writes atomically through a private temporary file and
  `os.replace`, avoiding symlink following and truncated `.env` files.
- Web template inputs (upstream, static/media URLs, certificate paths, template paths,
  ciphers, and security headers) are validated to prevent config injection.
- `apply_static_acl` ancestor traversal no longer matches sibling home-directory prefixes.
- `config-check` now runs the full security-header, TLS, and upstream validators.
- Web server templates emit configurable security headers and warn when `service.bind`
  listens on all interfaces instead of loopback.
- `db-download` writes downloaded backups with mode `0600`.

## [0.1.0] - 2026-12-22

### Added

- `Makefile` with common development, version-bump, changelog, release-tagging, and PyPI build targets.
- Installable `fabinit` command to generate `fabfile.py` and `deploy.yaml` from package templates.
- Maintenance access now uses user-specific ACLs instead of world traversal permissions;
  token-based bypass is removed, and generated web config files use mode `0600`.
- Local installer command (`uv run python install.py <project>` / `python -m
  deploy.installer`) that copies the deployment scripts into a target project's `.deploy`
  directory, merges only missing tool dependencies into its uv project, installs them, and
  creates an executable `bin/deploy` wrapper.
- `pre-commit` development dependency with a `.pre-commit-config.yaml` covering file
  hygiene, Ruff lint/format, and pytest.
- Ruff docstring (`D`), annotation (`ANN`), and additional correctness/security rules, with
  Google-style docstrings on every module, class, and public function.
- Fabric task suite for self-contained Django 5+ deployments under a user-owned directory.
- Environment-scoped host configuration from `deploy.yaml`, with local overrides in
  `deploy.local.yaml` and automatic host attachment to Fabric tasks.
- Atomic release upload, activation, pruning, listing, and rollback.
- Systemd **user** service management with optional lingering, gunicorn configuration, and
  journal log access.
- Automatic Python dependency-manager detection for uv, Poetry, PDM, Pipenv, pip, and
  explicit `none`, using manager-specific install commands and manage.py prefixes.
- Per-release virtualenvs for uv/Poetry/PDM/Pipenv and a shared virtualenv for pip.
- Django `manage.py` wrappers for migrations, static files, shell, dbshell, tests, checks,
  superusers, and arbitrary commands.
- PostgreSQL, MySQL/MariaDB, and SQLite database backup, restore, query, prune, download,
  and upload tasks.
- Database auto-detection from Django `DATABASES`, plus an optional explicit
  `database.connection` configuration.
- nginx and apache virtual-host templates with optional SSL, static/media aliases, and
  configurable paths.
- Let's Encrypt certificate renewal and status tasks using certbot.
- Static/media ACL helper for web server access to files under a private home directory.
- Health checks, deployment diagnostics, and an environment file generator with automatic
  secret-key generation.
- uv-managed development environment, pytest coverage for configuration, archives,
  templates, and dependency-manager detection, and Ruff lint/format configuration.
- GitHub Actions CI running lint, format checks, and tests on Python 3.11 and 3.13.
- README, contribution guidelines, and this changelog.

### Security

- Remote `.env` is created with mode `0600`.
- Database passwords are passed through temporary `0600` `PGPASSFILE`/MySQL option files
  rather than command-line arguments.
- Backups are stored in a `0700` directory with `0600` files.
- sudo is limited to system web-server operations, certbot renewal, and systemd lingering
  when required.
