# fab-the-deployer

Self-contained Fabric tasks for deploying a Django 5+ application to a Linux VPS. The
application, environments, releases, logs, media, static files, and database backups all
live under one user-owned directory (default `~/apps/<app>`). The app runs as a systemd **user**
service, so deployment, `manage.py`, database maintenance, and restarts do not need sudo.

It auto-detects pip, uv, Poetry, PDM, or Pipenv projects and uses the appropriate
dependency-install and run commands. sudo is used only for operations that genuinely
require it: installing/testing/reloading nginx/apache configuration, enabling Apache
modules, Let's Encrypt renewal with certbot, and enabling systemd user lingering when the
server does not allow it directly.

## Requirements

Local:

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- SSH access to the VPS

Remote:

- Linux with systemd user services (`logind`)
- Python 3.10+ with the `venv` module (Django 5 minimum)
- `tar`, `gzip`, `find`, `readlink`
- The dependency manager used by your app, if not pip: `uv`, `poetry`, `pdm`, or `pipenv`
- nginx or apache installed if you use the web-server tasks
- certbot if you use the certificate renewal tasks
- Database client tools if you use database maintenance:
  - PostgreSQL: `pg_dump`, `pg_restore`, `psql`
  - MySQL/MariaDB: `mysqldump`, `mysql`
  - SQLite: no CLI needed; the detected application environment's Python is used
- `acl` (`setfacl`) for maintenance-page access; also used to grant nginx/apache access to
  static/media files under your home directory

## Quick start

```bash
uv sync
uv run fabinit
$EDITOR deploy.yaml
DEPLOY_ENV=production uv run fab doctor
DEPLOY_ENV=production uv run fab deploy
DEPLOY_ENV=production uv run fab web-setup --server nginx
DEPLOY_ENV=production uv run fab web-permissions
```

`deploy` creates the directory layout and `.env`, uploads a release, detects the Python
dependency manager and installs dependencies, runs checks and migrations, collects static
files, installs the systemd user unit, restarts the app, and health checks it. Run
`web-setup` once after the first deploy (or whenever the domain/static paths change), then
`web-permissions` so the web server can traverse your home directory and read
`STATIC_ROOT`/`MEDIA_ROOT`.

`setup` is optional; it only prepares the directory layout and `.env`.

After editing `deploy.yaml`, re-render the remote configuration without uploading a new
release:

```bash
uv run fab config-check                 # validate config locally
uv run fab config-show                  # merged config with secrets masked
uv run fab config-diff                  # diff installed remote files vs rendered config
uv run fab config-update                # update gunicorn/systemd config
uv run fab config-update --env          # also regenerate shared/.env (keeps secret key)
uv run fab config-update --web          # also re-render nginx/apache config
```

The `fabinit` command creates `fabfile.py` and `deploy.yaml` from templates bundled with the
installed package. Existing files are preserved; use `uv run fabinit --force` to replace
them. `uv sync` installs both `fabinit` and Fabric's `fab` command into the project venv.

Fabric exposes task names with hyphens on the command line (for example,
`web-setup`), while the Python functions use underscores. Running `uv run fab` with no task lists all available tasks. List tasks explicitly or
show per-task options with:

```bash
uv run fab --list
DEPLOY_ENV=production uv run fab --help deploy
```

## Installing into another project

Run the installer from this checkout to copy the deployment tool into an existing Django
project:

```bash
uv run python install.py /path/to/django-project
# or: uv run python -m deploy.installer /path/to/django-project
```

The installer creates an isolated tool environment so Fabric and its dependencies do not
contaminate the Django application's runtime environment:

```
/path/to/django-project/
├── bin/deploy                 # executable wrapper for all Fabric tasks
├── deploy.example.yaml        # starter config (existing file is preserved)
└── .deploy/
    ├── deploy/                # deployment package
    ├── fabfile.py
    ├── pyproject.toml         # tool dependencies; missing ones are added
    ├── uv.lock
    └── .venv/                 # tool-only virtualenv
```

It detects the target's existing `.deploy/pyproject.toml`, adds only missing `fabric`,
`jinja2`, and `pyyaml` dependencies, and runs `uv sync` in `.deploy` unless `--no-deps` is
supplied. The target application's own `pyproject.toml` and lockfile are not modified.
The `.deploy/.venv` directory is ignored by the generated `.deploy/.gitignore`; commit the
`.deploy` project files and `bin/deploy`, but not the virtualenv.

Useful options:

```bash
uv run python install.py ../myproject --dry-run
uv run python install.py ../myproject --no-deps
uv run python install.py ../myproject --force   # update scripts/wrapper, keep .venv
```

After installation:

```bash
cd /path/to/django-project
cp deploy.example.yaml deploy.yaml
# edit deploy.yaml for your app and hosts
DEPLOY_ENV=production ./bin/deploy --list
DEPLOY_ENV=production ./bin/deploy deploy
```

`bin/deploy` runs the installed copy with `uv run --project .deploy` from the target
project root and loads the target's `deploy.yaml`. The installer refuses to overwrite
existing deployment scripts or a non-identical wrapper unless `--force` is used.

## Configuration

`deploy.yaml` has a `default` section and per-environment overlays under `environments`.
The environment is selected by `DEPLOY_ENV`; if it is unset, `default_environment` or a
single configured environment is used. `deploy.local.yaml` is deep-merged over
`deploy.yaml` and ignored by Git, which is useful for private local overrides.

```yaml
default:
  app:
    name: example
    source: ../example
    python: python3
    settings: config.settings.production
    domain: example.com
    domains: [example.com, www.example.com]
    allowed_hosts: [example.com, www.example.com]
    package_manager: auto
    include_dev_dependencies: false
    requirements: requirements.txt
    manage_py: manage.py
    collectstatic: true
    env:
      DJANGO_DEBUG: "false"
      DATABASE_URL: "${DATABASE_URL}"
  paths:
    base: apps/{app}
  service:
    bind: 127.0.0.1:8000
    workers: 3
    threads: 2
  web:
    server: nginx
    ssl:
      enabled: false
  certificates:
    certbot: certbot
    renew_args: --non-interactive
    use_sudo: true
    reload_web: true
  database:
    alias: default
    backup_keep: 14
  privileges:
    allow_sudo: true

environments:
  production:
    hosts:
      - host: 203.0.113.10
        user: deploy
        port: 22
        identity: ~/.ssh/deploy_ed25519
```

Hosts in an environment are attached to every task automatically. A host may also be a
Fabric connection string such as `deploy@203.0.113.10:22`. `-H user@host` overrides the
configured hosts. `FAB_THE_DEPLOYER_CONFIG=/path/to/deploy.yaml` selects a different file.

`${NAME}` references inside `app.env` and `database.connection` are expanded from your
**local** environment when the remote `.env` is generated or maintenance connects. This
keeps database passwords out of YAML and Git.

Important keys:

| Key | Default | Purpose |
| --- | --- | --- |
| `app.source` | required | Local Django project directory or `.tar.gz`, relative to `deploy.yaml` |
| `app.settings` | none | Sets `DJANGO_SETTINGS_MODULE` in the remote `.env` |
| `app.wsgi` | Django `WSGI_APPLICATION` | Gunicorn target; auto-detected when omitted |
| `app.package_manager` | `auto` | `auto`, `pip`, `uv`, `poetry`, `pdm`, `pipenv`, or `none` |
| `app.package_manager_path` | manager name | Absolute remote path to the manager executable |
| `app.include_dev_dependencies` | `false` | Install dev dependency groups |
| `app.extras` | `[]` | Extra dependency groups for uv (`--extra`) |
| `app.asset_commands` | `[]` | `manage.py` commands run after `collectstatic` during deploy (for example `compress`) |
| `paths.base` | `apps/{app}` | Remote directory; relative to `$HOME` |
| `releases.keep` | `5` | Releases retained by `deploy` |
| `service.bind` | `127.0.0.1:8000` | Gunicorn bind address |
| `service.linger` | `true` | Enable systemd user lingering for boot startup |
| `service.gunicorn` | `gunicorn>=22` | Installed into the app environment if absent |
| `web.server` | `nginx` | `nginx` or `apache` |
| `web.serve_static` | `true` | Add static/media locations to the web config |
| `web.manage_service` | `true` | Test and reload nginx/apache |
| `web.user` | `www-data` | Web server user used for ACLs |
| `web.maintenance.title` | `We'll be back soon` | Maintenance page heading |
| `web.maintenance.message` | built-in message | Maintenance page body text |
| `web.maintenance.root` | `shared/maintenance` | Remote maintenance page directory |
| `web.maintenance.allow_ips` | `[]` | IPs/CIDRs that bypass maintenance mode |
| `database.alias` | `default` | Django `DATABASES` alias to auto-detect |
| `database.connection` | none | Explicit connection override for maintenance tasks |
| `database.backup_keep` | `14` | Backups retained after `db-backup` |
| `certificates.certbot` | `certbot` | Certbot executable |
| `certificates.authenticator` | `auto` | Certbot authenticator (`auto`, `nginx`, `apache`, `webroot`, `dns`) |
| `certificates.email` | none | ACME account email for `certificate-install` |
| `certificates.webroot` | `/var/www/{app}/acme-challenge` | HTTP-01 challenge document root |
| `certificates.cert_name` | first domain | Certbot certificate lineage name |
| `certificates.staging` | `false` | Use the Let's Encrypt staging environment |
| `certificates.install_args` | `""` | Extra arguments for `certbot certonly` |
| `certificates.dns.plugin` | none | Certbot DNS plugin name for DNS-01/wildcards |
| `certificates.dns.credentials` | none | DNS plugin credentials file |
| `certificates.dns.propagation_seconds` | none | DNS propagation wait passed to plugin |
| `certificates.dns.args` | `""` | Extra arguments for the DNS plugin |
| `certificates.renew_args` | `--non-interactive` | Extra arguments for `certbot renew` |
| `certificates.use_sudo` | `true` | Run certbot through sudo |
| `certificates.reload_web` | `true` | Reload nginx/apache after a successful renewal |
| `privileges.allow_sudo` | `true` | Permit escalation when an operation needs it |
| `privileges.sudo_password_env` | `DEPLOY_SUDO_PASSWORD` | Local env var supplying a sudo password |

The complete annotated key list, including every nginx/Apache path and database client
override, is in `deploy.example.yaml`. A comprehensive, user-friendly reference for every
option lives in [`docs/configuration.md`](docs/configuration.md).

`deploy.example.yaml` (and the `deploy.yaml` created by `fabinit`) ships with a complete
production configuration and a commented-out `staging` environment overlay you can copy
into `environments`. New installs therefore get sensible, production-ready defaults;
overriding only `hosts`, `app.domain`, and `paths.base` is enough for most apps.

`web.security_headers` adds safe response headers (`X-Content-Type-Options`,
`X-Frame-Options`, `Referrer-Policy`, and HSTS when TLS is enabled) by default. Override
or remove individual headers in `deploy.yaml`, or set `web.security_headers: false`.

SSH host-key verification is enabled by default (`security.strict_host_keys: true`):
unknown or changed server keys are rejected against `~/.ssh/known_hosts`. Add the host
key first (for example with `ssh-keyscan` reviewed against a trusted channel), or set
`strict_host_keys: false` globally or on a specific host entry. Keep `service.bind` on
loopback so gunicorn is only reachable through the web server.

### Django settings

The remote `.env` is consumed by systemd and by the Fabric `manage.py` wrapper. It is not
automatically read by Django itself, so read the values from `os.environ`:

```python
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = os.environ.get("DJANGO_DEBUG", "false").lower() == "true"
ALLOWED_HOSTS = os.environ["DJANGO_ALLOWED_HOSTS"].split(",")
STATIC_ROOT = Path(os.environ["DJANGO_STATIC_ROOT"])
MEDIA_ROOT = Path(os.environ["DJANGO_MEDIA_ROOT"])
STATIC_URL = os.environ.get("DJANGO_STATIC_URL", "/static/")
MEDIA_URL = os.environ.get("DJANGO_MEDIA_URL", "/media/")
```

`deploy` generates a strong `DJANGO_SECRET_KEY` on first run. `env-init --force` backs up
and regenerates `.env`, which changes the secret key and invalidates existing sessions.
`env-show` lists variable names without printing values.

### Python dependency managers

Before installing dependencies, `deploy` inspects the uploaded release and detects the
project's manager. Detection order for `app.package_manager: auto`:

| Release files | Manager | Install command | manage.py prefix |
| --- | --- | --- | --- |
| `uv.lock` | uv | `uv sync --no-install-project` | `uv run --no-sync python` |
| `poetry.lock` | Poetry | `poetry install --no-root` | `poetry run python` |
| `pdm.lock` | PDM | `pdm sync --no-self` | `pdm run python` |
| `Pipfile` / `Pipfile.lock` | Pipenv | `pipenv sync` or `pipenv install` | `pipenv run python` |
| `requirements.txt` (or configured `app.requirements`) | pip | `python -m pip install -r ...` | absolute venv Python |
| `pyproject.toml` only | uv | `uv sync` (generates a lock) | `uv run --no-sync python` |
| none of the above | none | skipped | absolute venv Python |

The manager creates an isolated `.venv` **inside each release** for uv, Poetry, PDM, and
Pipenv. Because of that, `rollback` restores both code and dependencies for those
projects. pip deployments keep the existing shared `venv` at the application root, which
is faster but means a rollback may need a matching `pip install`.

For pip, `include_dev_dependencies` has no effect; dev packages are whatever the
requirements file contains. The manager must be installed for the deploy user and
available on `PATH` during SSH commands. Set `app.package_manager_path` to an absolute
remote path if it is not, or set
`app.package_manager: pip` to force requirements-file installation. `--source` is
resolved from the current directory; `app.source` is resolved from the `deploy.yaml`
directory. `--no-requirements`
skips dependency installation; it is only safe when the target release environment already
exists. Run `doctor` to see the detected manager and environment.

Poetry, PDM, and Pipenv are configured to create their virtualenv in the project directory
(`POETRY_VIRTUALENVS_IN_PROJECT`, `PDM_VENV_IN_PROJECT`, `PIPENV_VENV_IN_PROJECT`). uv uses
`UV_PROJECT_ENVIRONMENT` set to the release `.venv`. gunicorn is installed into the
detected environment if the project does not already include it; for non-pip managers this
uses the environment's `pip`, so include gunicorn in the project dependencies if the
manager creates a pip-less environment. manage.py tasks use the same manager prefix shown
above, with the production `.env` sourced first.

### Remote layout

```
~/apps/example/
├── current -> releases/20261025-131500
├── releases/
│   └── 20261025-131500/
│       └── .venv/          # uv / Poetry / PDM / Pipenv deployments
├── shared/
│   ├── .env
│   ├── gunicorn.conf.py
│   ├── backups/
│   ├── logs/
│   ├── media/
│   └── staticfiles/
└── venv/                   # shared environment for pip deployments
```

For pip projects, the shared virtualenv makes deploys fast but rollback only reverts code.
If a deployment changed dependencies, a rollback may need a matching `pip install`.
Manager-based projects keep dependencies in the release, so rollback restores them too.
Database migrations are never reversed automatically. `rollback` re-renders the systemd
unit for the target release, so switching between pip and manager deployments is supported.

## Application tasks

```bash
uv run fab deploy                          # default task
uv run fab deploy --source ../other-app
uv run fab deploy --no-migrate
uv run fab deploy --no-requirements --no-check-health
uv run fab deploy --keep 3
uv run fab setup
uv run fab releases
uv run fab releases-prune --keep 3
uv run fab rollback
uv run fab rollback --release 20261025-120000
uv run fab doctor
uv run fab doctor --security
uv run fab info
uv run fab deploy --dry-run
uv run fab config-check
uv run fab config-show
uv run fab config-diff
uv run fab config-update
uv run fab config-update --env
uv run fab config-update --web
uv run fab env-rotate-secret
uv run fab security-audit
uv run fab certificate-check
uv run fab logs-prune --days 14
uv run fab releases-size
uv run fab disk-check --warn-percent 85 --min-free-mb 512
```

The release is uploaded as a compressed archive with development artifacts excluded by
default: `.git`, virtualenvs, `__pycache__`, test/linter/type-checker caches (`.pytest_cache`,
`.mypy_cache`, `.ruff_cache`), editors (`.vscode`, `.idea`, `.kilo`), `node_modules`,
local databases (`*.sqlite`, `*.sqlite3`, `*.db`), coverage output, `dist`, `build`,
`*.egg-info`, media, staticfiles, `backups`, and `.env` files. Add project-specific patterns
with `app.exclude` in `deploy.yaml`. The active release is switched with an atomic symlink.

Health checks request `http://127.0.0.1:<port>/` from the server with the configured
`Host` header and accept status codes below 500. Configure `healthcheck.path`,
`healthcheck.host`, `healthcheck.attempts`, and `healthcheck.timeout` as needed.

### Configuration tasks

`config-check` validates `deploy.yaml` locally (YAML, selected environment, required
keys, domains, maintenance IPs, TLS settings, upstream address, and security header
settings) without contacting a server. `config-show` prints the merged configuration for
the active environment with secret-looking values and all `app.env` values masked as
`***`; pass `--unmask` to show actual `app.env` values.

`config-diff` compares the installed remote `.env` (secret values masked), gunicorn
config, systemd unit, and nginx/Apache site config against what the current `deploy.yaml`
would render, without changing anything.

`config-update` re-renders remote files from the current `deploy.yaml` without building
or uploading a release:

```bash
uv run fab config-update --dry-run       # print planned actions only
uv run fab config-update                 # update gunicorn.conf.py + systemd user unit
uv run fab config-update --env           # regenerate shared/.env, preserving DJANGO_SECRET_KEY
uv run fab config-update --force-env     # rotate DJANGO_SECRET_KEY and regenerate shared/.env
uv run fab config-update --web           # re-render nginx/apache config (needs active release)
uv run fab config-update --restart       # restart the service after updating its unit
```

Existing environment files are preserved unless `--env` or `--force-env` is passed.
`--env` writes a mode-`0600` backup next to `.env` and keeps the existing secret key;
`--force-env` keeps the existing `env-init --force` behavior of generating a new secret
key. `--web` reads `STATIC_ROOT`/`MEDIA_ROOT` from Django in the active release.
`env-rotate-secret` rotates `DJANGO_SECRET_KEY` with a backup and restarts the service
(`--no-restart` to skip), warning that existing sessions are invalidated.

`deploy --dry-run` builds the local release archive and prints the deploy plan (host,
base directory, archive size, dependency manager, migration/static steps, retention, and
whether `.env` exists) without uploading or changing anything.

### manage.py tasks

The generic task runs any manage.py command against the active release with the remote
`.env` loaded:

```bash
uv run fab manage --command "showmigrations --plan"
uv run fab manage --command "check --deploy"
uv run fab manage --command "dumpdata --indent 2 myapp"
```

Convenience wrappers:

```bash
uv run fab migrate
uv run fab migrate --app myapp --fake
uv run fab makemigrations --app myapp --name add_field
uv run fab collectstatic
uv run fab collectstatic --clear
uv run fab createsuperuser
uv run fab shell
uv run fab dbshell
uv run fab showmigrations
uv run fab runtests --labels "myapp.tests"
uv run fab check-deploy
uv run fab env-init
uv run fab env-init --force
uv run fab env-show
```

Fabric command arguments are parsed with `shlex` and quoted before execution; shell
redirection or piping is not supported in `manage --command`.

## Web server tasks

```bash
uv run fab web-setup --server nginx
uv run fab web-setup --server apache
uv run fab web-setup --dry-run
uv run fab web-permissions
uv run fab web-reload
```

Templates are in `deploy/templates/`. The nginx template installs into
`/etc/nginx/sites-available` and enables a symlink in `/etc/nginx/sites-enabled` by
default. The Apache template uses `/etc/apache2/sites-available` and
`/etc/apache2/sites-enabled` and enables missing `proxy`, `proxy_http`, `headers`, and
`ssl` modules with `a2enmod`.

Both template configurations are configurable for other distributions. For RHEL-style
nginx, set `web.nginx.config_dir: /etc/nginx/conf.d`, `web.nginx.enabled_dir: null`, and
`web.user: nginx` (RHEL Apache uses `web.user: apache`). The automatic `a2enmod` step is
Debian/Ubuntu-specific; enable Apache modules manually on RHEL-style systems.

`web-setup` installs the site file before running the server's config test. If the test
fails, the new file stays in place for inspection but the running server is not reloaded.

To enable TLS with certbot, set:

```yaml
certificates:
  authenticator: auto
  email: admin@example.com
  webroot: /var/www/example/acme-challenge
  cert_name: example.com
  staging: false

web:
  ssl:
    enabled: true
    certificate: /etc/letsencrypt/live/example.com/fullchain.pem
    certificate_key: /etc/letsencrypt/live/example.com/privkey.pem
    redirect_http: true
```

Then run:

```bash
uv run fab certificate-install
```

`certificate-install` configures the HTTP web server, obtains a certificate with
`certbot certonly`, and then installs and reloads the TLS web configuration.
`certificates.authenticator: auto` (the default) prefers the certbot `nginx` plugin when
nginx is the configured web server, uses the `apache` plugin when Apache is configured, and
falls back to `webroot` when the relevant plugin is unavailable; wildcard names require
DNS-01 and select `dns` automatically. Set `authenticator` to `nginx`, `apache`, `webroot`,
or `dns` to choose explicitly. Webroot mode creates the configured challenge directory and
serves `/.well-known/acme-challenge/` from it. DNS-01 uses
`certificates.dns.plugin` (for example `cloudflare` or `route53`), optional
`certificates.dns.credentials`, `certificates.dns.propagation_seconds`, and
`certificates.dns.args`. Every entry in `app.domains` (or `app.domain`) is passed as a
subject alternative name (`-d`); wildcard entries such as `*.example.com` are supported with
DNS-01.
If `web.ssl.certificate`/`certificate_key` are omitted, the standard
`/etc/letsencrypt/live/<certificates.cert_name>/fullchain.pem` and `privkey.pem` paths are
used; `certificates.cert_name` defaults to the first domain (or the lineage name in the
configured certificate path). Use `--staging` to exercise issuance against the Let's
Encrypt staging environment, and `certificates.install_args` for additional certbot
options. Set `web.ssl.enabled: true` in `deploy.yaml` after installing so later
`web-setup`/`deploy` runs keep TLS enabled.

### Let's Encrypt renewals

```bash
uv run fab certificate-renew --dry-run
uv run fab certificate-renew
uv run fab certificate-status
```

`certificate-renew` runs `certbot renew` through sudo, then tests and reloads the
configured nginx/apache server on success. Use `--no-reload` to skip the reload. A dry run
never reloads the web server. `certificate-status` shows `certbot certificates` and the
state of `certbot.timer`. `certificate-check` prints the configured certificate's subject,
issuer, and expiry, fails if it is expired, and warns when it expires within 30 days
(`--warn-days`).

Configuration:

```yaml
certificates:
  certbot: certbot
  authenticator: auto
  email: admin@example.com
  staging: false
  webroot: /var/www/example/acme-challenge
  cert_name: example.com
  install_args: ""
  renew_args: --non-interactive
  use_sudo: true
  reload_web: true
```

`certificates.certbot` may be an absolute path. `certificates.renew_args` is parsed with
`shlex` and passed to `certbot renew`; `use_sudo: false` runs certbot as the deploy user
(usually only useful with a custom permission setup).

Most certbot packages install `certbot.timer`; `certificate-status` reports it. If no timer
exists, schedule renewal outside Fabric with root cron or a systemd timer, for example:

```cron
17 3 * * * /usr/bin/certbot renew --quiet --deploy-hook "systemctl reload nginx"
```

Run `certificate-renew` manually after changing certificate paths, or rerun
`web-setup` if the nginx/apache SSL configuration itself changed.

### Interactive shell

```bash
uv run fab ssh
```

Opens an interactive shell on the target host in the active release's `current` symlink,
sources `shared/.env`, and activates the project's virtualenv (the shared venv for pip
projects or the release `.venv` for uv/Poetry/PDM/Pipenv projects), so `manage.py` and the
project's installed commands work immediately.

### Maintenance mode

```bash
uv run fab maintenance-enable
uv run fab maintenance-enable-bypass
uv run fab maintenance-status
uv run fab maintenance-disable-bypass
uv run fab maintenance-disable
```

`maintenance-enable` writes a built-in maintenance HTML page and reconfigures the web server
to return HTTP 503 with that page for application requests; the admin/health endpoints and
ACME challenge path remain available. `maintenance-disable` restores the normal site
configuration and removes the page, and also removes the current client IP from the dynamic
bypass list. `maintenance-enable-bypass` adds the current SSH client IP (or `--ip`) to the
server-side dynamic bypass list (`<shared>/maintenance-bypass-ips`) and reloads the web
configuration when maintenance is active; `maintenance-disable-bypass` removes it. These
addresses are merged with `web.maintenance.allow_ips`. The maintenance page location and
text are configured under `web.maintenance`:

```yaml
web:
  maintenance:
    title: We'll be back soon
    message: The site is temporarily unavailable for maintenance. Please try again shortly.
    root: apps/example/shared/maintenance
    allow_ips:
      - 203.0.113.10
```

By default the page is stored under the application's shared directory at
`<shared>/maintenance/index.html` (or the configured `web.maintenance.root`). The page file
is also the on-server state marker, so a later `web-setup` preserves maintenance mode until
`maintenance-disable` is run. Requests from `web.maintenance.allow_ips` (IPs or CIDRs) bypass
the maintenance page and are proxied normally. Use `maintenance-enable-bypass` to add the
current SSH client IP (or a supplied `--ip`) temporarily. Token-based bypass has been removed:
cookies can be sent in plaintext before an HTTP-to-HTTPS redirect, and query-string tokens can
appear in access logs. A legacy non-empty `web.maintenance.bypass_token` setting now causes an
explicit configuration error. The generated web-server config is installed with mode `0600`;
the maintenance page and directory use private permissions, with ACLs granting only the
configured web-server user access to the page and its path.

### Security audit and housekeeping

```bash
uv run fab security-audit
uv run fab doctor --security
uv run fab logs-prune --days 14
uv run fab releases-size
uv run fab disk-check --warn-percent 85 --min-free-mb 512
```

`security-audit` (also available as `doctor --security`) checks `shared/.env` mode and
debug mode, backup directory/file permissions, loopback binding, TLS and certificate
expiry, security headers/HSTS, SSH host-key verification, and systemd unit hardening. It
raises a non-zero failure when a `FAIL` finding is present. `logs-prune` removes rotated
gunicorn log files older than `--days`; `releases-size` reports per-release, backup, and
log disk usage; `disk-check` fails when usage or free space crosses its thresholds.

### Static and media permissions

If `~/apps/...` is under a home directory with mode `750`, nginx/apache cannot traverse it
even when files are world-readable. `web-permissions` uses POSIX ACLs to grant the web
server user execute access on the parent path and read access on the actual
`STATIC_ROOT`/`MEDIA_ROOT` reported by Django. No sudo is needed for ACLs you own.

If `setfacl` is unavailable, the task prints a warning; use WhiteNoise to serve static
files, set `web.serve_static: false`, or adjust home directory permissions deliberately.

## Database maintenance

Backups are written to `shared/backups` with mode `0600` under a `0700` directory.
PostgreSQL uses custom-format `pg_dump`; MySQL uses a compressed `mysqldump`; SQLite uses
Python's online backup API. Credentials are passed through temporary `0600` `PGPASSFILE` /
MySQL option files, never through command-line passwords. If a Django database password
is configured, it is read from Django settings on the server and the temporary credential
file is removed after the command.

### How the database is selected

By default, database tasks **auto-detect** the current database from the active release's
Django settings. They run `manage.py shell` with `shared/.env` loaded and read
`DATABASES[database.alias]`, including engine, name, host, port, user, and password. Set
`database.alias` (default `default`) or pass `--database <alias>` to choose another alias.
`db-info` prints the detected source, engine, name, host, port, and user, but never the
password.

If the application cannot be imported (for example, during disaster recovery) or you want
maintenance to use a separately declared setup, add an explicit connection block. It takes
precedence over auto-detection, and `${NAME}` references are expanded from your local
environment:

```yaml
database:
  alias: default
  connection:
    engine: postgresql       # postgresql, mysql/mariadb, or sqlite3
    name: example
    user: example
    password: "${DB_PASSWORD}"
    host: 127.0.0.1
    port: 5432
```

For SQLite, use an absolute database `name` or set `base_dir`; a relative name is resolved
against the active release. This explicit block is the configuration file of record for
maintenance tasks when present, while the default remains zero-duplication auto-detection.

```bash
uv run fab db-info
uv run fab db-backup
uv run fab db-backup --label before-upgrade
uv run fab db-backup --database default --keep 7
uv run fab db-backup --no-verify
uv run fab db-backups
uv run fab db-verify --latest
uv run fab db-download --name example_20261025-131500.dump
uv run fab db-upload --local ./backups/example_20261025-131500.dump
uv run fab db-query --sql "select count(*) from auth_user;"
uv run fab db-query --file ./reports/users.sql
uv run fab db-prune --keep 7
```

Restore is destructive and requires `--confirm`. By default it creates a pre-restore safety
backup, stops the systemd user service, restores, restarts the service, and health checks:

```bash
uv run fab db-restore --latest --dry-run
uv run fab db-restore --latest --confirm
uv run fab db-restore --name example_20261025-131500.dump --confirm
uv run fab db-restore --name backup.sql.gz --confirm --no-safety --no-stop-service
uv run fab db-restore --latest --confirm --database reports
```

Downloaded backups are created with mode `0600` locally.

New backups are verified automatically (`pg_restore --list`, `gzip -t`, or SQLite
`PRAGMA integrity_check`) before old backups are pruned; use `--no-verify` to skip.
`db-verify` validates an existing backup, and `db-restore --dry-run` prints the restore
plan and runs backup verification without changing anything or requiring `--confirm`.

PostgreSQL backups are restored with `pg_restore --clean --if-exists`; plain `.sql` and
`.sql.gz` files are also accepted. SQLite restores run `PRAGMA integrity_check` before
replacing the database file. MySQL restores accept `.sql` and `.sql.gz`.

Database access still depends on your Django `DATABASES` settings and the server's normal
authentication (peer authentication, `~/.pgpass`, MySQL client config, or the credentials
embedded by your settings).

## Service tasks

```bash
uv run fab service-install
uv run fab service-start
uv run fab service-stop
uv run fab service-status
uv run fab service-restart
uv run fab restart
uv run fab service-logs --lines 200
uv run fab service-logs --follow
```

The unit is installed at `~/.config/systemd/user/<service.name>.service` with a
`gunicorn.conf.py` in `shared/`. Logs go to `shared/logs/` and the systemd journal.
`service-install` enables lingering when possible so the user service starts at boot. The
unit applies `NoNewPrivileges`, `PrivateTmp`, `PrivateDevices`, kernel/clock/hostname
protection, `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`, and related hardening.

`security.strict_host_keys` defaults to `true`, so SSH host keys must match
`~/.ssh/known_hosts`. Set it to `false` globally or on a host entry to opt out.

If the SSH session cannot reach the user manager, `service-install` tries
`loginctl enable-linger` and, only when necessary and permitted, starts
`user@<uid>.service` with sudo. An unreachable user bus produces instructions rather than
falling back to a root-owned system service.

## Privileges

No sudo:

- uploading releases, dependency-manager runs, migrations, collectstatic, manage.py commands
- database backup/restore/query
- creating and controlling the systemd **user** service

sudo only when required:

- installing a site file or enabling symlink under `/etc/nginx` or `/etc/apache2`
- testing and reloading nginx/apache
- `a2enmod` for missing Apache modules
- creating the ACME challenge webroot and running certbot (`certificate-install`)
- Let's Encrypt renewal with certbot (`certificate-renew`)
- enabling lingering or starting the user manager when the server does not permit it
  directly

Set `privileges.allow_sudo: false` to make any required escalation fail with the exact
command to run manually. `web.manage_service: false` installs the config but leaves the
test/reload to you.

Sudo must be usable non-interactively. Prefer a narrowly scoped `NOPASSWD` sudoers rule
for the web-server reload/test, `a2enmod`, `loginctl`, and `certbot` commands. If sudo needs
a password, set `DEPLOY_SUDO_PASSWORD` in your local environment (or configure Fabric's
`sudo.password`); `privileges.sudo_password_env` changes the environment variable name.
Never commit that variable or a sudoers rule that grants unrestricted sudo.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full workflow, testing expectations,
review criteria, and merge requirements. User-visible changes are recorded in
[CHANGELOG.md](CHANGELOG.md) under `Unreleased`.

## Development

```bash
uv sync
uv run pre-commit install
uv run pre-commit run --all-files
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

`pre-commit` is a development dependency and is configured in `.pre-commit-config.yaml`.
The hooks run file hygiene checks, Ruff linting with autofix, Ruff formatting, and the
pytest suite. Run `uv run pre-commit install` once per clone so the checks run before each
commit; `uv run pre-commit run --all-files` checks the whole tree on demand.

## License

fab-the-deployer is released under the [BSD 3-Clause License](LICENSE).
