# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
