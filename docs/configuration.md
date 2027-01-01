# Configuration reference

`deploy.yaml` is the single source of truth for a deployment. It has a `default`
section that applies to every environment and an `environments` section whose blocks
are deep-merged over the defaults. Select an environment with `DEPLOY_ENV`; when it is
unset `default_environment` is used, or the only configured environment.

`deploy.local.yaml` (ignored by Git) is deep-merged over `deploy.yaml` before the
environment overlay, which makes it a good place for private hostnames or overrides.
`FAB_THE_DEPLOYER_CONFIG=/path/to/file.yaml` loads a different file entirely.

The starter `deploy.example.yaml` (also created by `fabinit` as `deploy.yaml` and
copied into projects by `install.py`) contains a production configuration and a
commented-out staging overlay. `${NAME}` references in `app.env` and
`database.connection` are expanded from your **local** environment when the remote
`.env` is generated, so secrets stay out of YAML.

## Inspecting and applying configuration changes

```bash
# Validate deploy.yaml locally without touching a server
DEPLOY_ENV=production uv run fab config-check

# Show the fully merged environment with secrets masked (all app.env values masked)
DEPLOY_ENV=production uv run fab config-show
DEPLOY_ENV=production uv run fab config-show --unmask

# Compare installed remote config files with what deploy.yaml would render
DEPLOY_ENV=production uv run fab config-diff

# Re-render remote config files after editing deploy.yaml (no new release upload)
DEPLOY_ENV=production uv run fab config-update

# Also regenerate shared/.env from the updated app.env (keeps DJANGO_SECRET_KEY)
DEPLOY_ENV=production uv run fab config-update --env

# Rotate DJANGO_SECRET_KEY and regenerate shared/.env (invalidates sessions)
DEPLOY_ENV=production uv run fab config-update --force-env

# Re-render the nginx/Apache site config from updated web.* values
DEPLOY_ENV=production uv run fab config-update --web

# Update service config and restart the app
DEPLOY_ENV=production uv run fab config-update --restart

# Rotate DJANGO_SECRET_KEY (backs up .env, restarts service unless --no-restart)
DEPLOY_ENV=production uv run fab env-rotate-secret

# Preview changes without writing anything
DEPLOY_ENV=production uv run fab config-update --web --dry-run
```

`config-update` updates the gunicorn configuration and systemd user unit by default.
Pass `--no-service` to skip them, `--no-env` is not needed because an existing `.env`
is preserved unless `--env` or `--force-env` is given. `--web` requires an active
release because Django settings are read from it. `config-update --env` writes a
mode-`0600` backup of the previous `.env` next to it.

## `app`

| Key | Default | Description |
| --- | --- | --- |
| `name` | required | Short application name used for directories, unit names, and default site names. Letters, digits, dots, underscores, and dashes only. |
| `source` | required | Local Django project directory or `.tar.gz` archive, relative to `deploy.yaml`. Pass `--source` to `deploy` to override. The archive root must contain `manage.py`. |
| `python` | `python3` | Remote Python interpreter used to create the shared virtualenv and run helpers. Must be Python 3.10+ for Django 5. |
| `settings` | none | Django settings module written to `DJANGO_SETTINGS_MODULE` in `shared/.env`. |
| `wsgi` | Django `WSGI_APPLICATION` | Gunicorn target in `module:attribute` form (a dotted path is converted automatically). Auto-detected when omitted. |
| `domain` | none | Primary hostname used by the web server, certificates, and health checks. |
| `domains` | `[app.domain]` | All hostnames served by the app and passed to certbot as subject alternative names. Wildcards (`*.example.com`) require DNS-01. |
| `allowed_hosts` | domains + `localhost`, `127.0.0.1` | Values exported as `DJANGO_ALLOWED_HOSTS` (comma-separated). |
| `static_url` | `/static/` | Exported as `DJANGO_STATIC_URL`. Non-local URLs (absolute or `/`) disable the web server static alias. |
| `media_url` | `/media/` | Exported as `DJANGO_MEDIA_URL`. Same alias rules as `static_url`. |
| `package_manager` | `auto` | `auto`, `pip`, `uv`, `poetry`, `pdm`, `pipenv`, or `none`. `auto` detects from lock/manifest files (uv.lock, poetry.lock, pdm.lock, Pipfile, requirements.txt, pyproject.toml). |
| `package_manager_path` | manager name | Absolute remote path (or `~/...`) to the manager executable when it is not on the deploy user's `PATH`. |
| `include_dev_dependencies` | `false` | Install development dependency groups for uv, Poetry, PDM, and Pipenv. Ignored for pip requirements files. |
| `extras` | `[]` | Extra uv dependency groups passed as `--extra`. |
| `requirements` | `requirements.txt` | Requirements file for the pip manager, relative to the release root. Set `false` to skip pip installs. |
| `manage_py` | `manage.py` | Path to `manage.py` inside the release (must be relative). |
| `collectstatic` | `true` | Run `collectstatic --noinput` during `deploy`. |
| `collectstatic_clear` | `false` | Add `--clear` to the deploy-time `collectstatic` run. |
| `asset_commands` | `[]` | Extra `manage.py` commands run in order after `collectstatic` during `deploy`, for example `["compress"]`. Arguments are parsed with `shlex`. |
| `exclude` | example patterns | Additional local glob patterns excluded from the release archive. Defaults already exclude `.git`, virtualenvs, caches, editors, `node_modules`, local databases (`.sqlite`, `.sqlite3`, `.db`), coverage output, `dist`, `build`, `*.egg-info`, media, staticfiles, backups, `.env*`, `.envrc`, `.secrets`, `.aws`, `.ssh`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `id_rsa*`, `id_ed25519*`, `secrets.*`, and `deploy.local.*`. Archives passed directly via `app.source`/`--source` are validated against path traversal, escaping links, and special files before upload, and extraction disables ownership and permission copying. |
| `env` | `{}` | Variables written to `shared/.env` with mode `0600`. Generated defaults include `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_STATIC_ROOT`, `DJANGO_MEDIA_ROOT`, `DJANGO_STATIC_URL`, `DJANGO_MEDIA_URL`, and `DJANGO_SETTINGS_MODULE`; entries here override them. Supports `${NAME}` expansion from the local environment. |

## `paths`

| Key | Default | Description |
| --- | --- | --- |
| `base` | `apps/{app}` | Remote application root. Relative paths are resolved from the deploy user's home directory. `{app}` and `{env}` are replaced with the app and environment names. Must not resolve to `/` or the home directory itself. |

The layout under `paths.base` is `releases/<timestamp>`, `current` (atomic symlink),
`shared/{.env,gunicorn.conf.py,backups,logs,media,staticfiles,maintenance}`,
`tmp`, and `venv` (shared pip virtualenv). Directories use `750` unless noted;
`shared/tmp` and `shared/backups` use `700`.

## `releases`

| Key | Default | Description |
| --- | --- | --- |
| `keep` | `5` | Number of newest releases retained after `deploy`. The active release is always preserved. Negative values disable pruning. |

## `service`

| Key | Default | Description |
| --- | --- | --- |
| `name` | `app.name` | Systemd user unit and site base name. Validated like `app.name`. |
| `bind` | `127.0.0.1:8000` | Gunicorn bind address. Keep it on loopback so the app is only reachable through the web server; a `0.0.0.0:`/`[::]:` bind prints a warning. |
| `workers` | `3` | Gunicorn worker processes. |
| `threads` | `2` | Threads per worker. Values above 1 select the `gthread` worker class; `1` uses `sync`. |
| `timeout` | `60` | Gunicorn request timeout in seconds. |
| `graceful_timeout` | `30` | Graceful shutdown timeout in seconds. The systemd unit's `TimeoutStopSec` is this value plus 10. |
| `keepalive` | `5` | Keep-alive seconds for gthread workers. |
| `max_requests` | `1000` | Recycle a worker after this many requests. `0` disables recycling. |
| `max_requests_jitter` | `100` | Random jitter added to `max_requests` to avoid synchronized restarts. |
| `log_level` | `info` | Gunicorn log level. Logs go to `shared/logs/` and the systemd journal. |
| `restart_sec` | `5` | Seconds systemd waits before restarting a failed unit. |
| `linger` | `true` | Enable systemd user lingering so the user service starts at boot. |
| `gunicorn` | `gunicorn>=22` | Requirement installed into the application environment when gunicorn is missing. |

The generated systemd user unit includes `NoNewPrivileges`, `PrivateTmp`,
`PrivateDevices`, `ProtectKernelTunables`, `ProtectKernelModules`, `ProtectControlGroups`,
`ProtectClock`, `ProtectHostname`, `LockPersonality`, `RestrictRealtime`,
`RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`, and `SystemCallArchitectures=native`.

## `healthcheck`

| Key | Default | Description |
| --- | --- | --- |
| `enabled` | `true` | Run loopback HTTP health checks after `deploy` and `restart`. |
| `path` | `/` | Path requested from gunicorn. |
| `host` | first configured domain | `Host` header sent with the check. |
| `port` | port from `service.bind` | TCP port for the check. Required when `service.bind` is not TCP (for example a Unix socket). |
| `attempts` | `5` | Number of attempts before failing. |
| `timeout` | `5` | Per-attempt timeout in seconds. |
| `delay` | `2` | Seconds between attempts. |

A successful check is any HTTP status below 500.

## `web`

| Key | Default | Description |
| --- | --- | --- |
| `server` | `nginx` | `nginx` or `apache` (aliases `apache2`, `httpd`). |
| `site_name` | `app.name` | Site file base name and identifier for the maintenance bypass variable. |
| `upstream` | derived from `service.bind` | Loopback `host:port` the web server proxies to. Required when `service.bind` is a Unix socket. Must not include a scheme. |
| `user` | `www-data` (or server default) | Web server OS user granted ACL access to static, media, and maintenance files. Use `nginx` on RHEL nginx and `apache` on RHEL Apache. |
| `serve_static` | `true` | Add static and media locations/aliases for `STATIC_ROOT`/`MEDIA_ROOT`. |
| `client_max_body_size` | `25m` | Maximum request body size (nginx directive syntax). |
| `proxy_timeout` | `60` | Proxy read timeout in seconds. |
| `manage_service` | `true` | Run the server config test and reload after installing the site file. Set `false` to install only and reload manually. |
| `security_headers` | see below | Response security headers added to the site. Set `false` to disable all. A mapping overrides or adds headers; set a value to `null`, `false`, or `""` to remove one. `Strict-Transport-Security` is only emitted when `ssl.enabled` is true. |
| `ssl.enabled` | `false` | Serve HTTPS. When false the site only listens on HTTP. |
| `ssl.certificate` | derived | TLS certificate chain path. Omit to derive `/etc/letsencrypt/live/<cert_name>/fullchain.pem`. |
| `ssl.certificate_key` | derived | TLS private key path. |
| `ssl.redirect_http` | `true` | Redirect port 80 requests to HTTPS when SSL is enabled. |
| `ssl.ciphers` | modern ECDHE AES-GCM list | OpenSSL cipher list used for TLS 1.2 in nginx `ssl_ciphers` and Apache `SSLCipherSuite`. |
| `ssl.session_tickets` | `false` | Emit TLS session tickets (`ssl_session_tickets`/`SSLSessionTickets`). Disabled by default. |
| `maintenance.title` | `We'll be back soon` | Heading on the built-in maintenance page. |
| `maintenance.message` | built-in text | Body text on the maintenance page. |
| `maintenance.root` | `<shared>/maintenance` | Remote directory holding `index.html`. Relative paths resolve from the deploy user's home directory. |
| `maintenance.allow_ips` | `[]` | IP addresses or CIDRs that bypass maintenance mode. Merged with the dynamic bypass list managed by `maintenance-enable-bypass`. |
| `maintenance.bypass_token` | not supported | Setting a non-empty value is a configuration error: token bypass was removed because cookies can be sent before an HTTP-to-HTTPS redirect. Use allowlisted IPs instead. |

Default `security_headers`:

```yaml
security_headers:
  X-Content-Type-Options: nosniff
  X-Frame-Options: SAMEORIGIN
  Referrer-Policy: strict-origin-when-cross-origin
  Strict-Transport-Security: "max-age=31536000"
```

### `web.nginx`

| Key | Default | Description |
| --- | --- | --- |
| `config_dir` | `/etc/nginx/sites-available` | Directory for the site file. RHEL: `/etc/nginx/conf.d`. |
| `enabled_dir` | `/etc/nginx/sites-enabled` | Directory for the enabling symlink. Set `null` when no symlink is needed (RHEL). |
| `test_command` | `nginx -t` | Configuration test command. |
| `reload_command` | `systemctl reload nginx` | Reload command run after a successful test. |
| `filename` | `{site}.conf` | Site file name template; `{site}` is `web.site_name`. |
| `client_body_timeout` | `60` | nginx `client_body_timeout` in seconds (slowloris protection). |
| `client_header_timeout` | `60` | nginx `client_header_timeout` in seconds. |
| `send_timeout` | `60` | nginx `send_timeout` in seconds. |
| `rate_limit` | disabled | Optional nginx per-IP request rate limit mapping: `rate` (for example `10r/s`), `burst` requests, and `size` shared-memory zone (for example `10m`). Emits `limit_req_zone` and `limit_req` for the proxied application location. |

### `web.apache`

| Key | Default | Description |
| --- | --- | --- |
| `config_dir` | `/etc/apache2/sites-available` | Directory for the site file. |
| `enabled_dir` | `/etc/apache2/sites-enabled` | Directory for the enabling symlink. Set `null` if unused. |
| `test_command` | `apache2ctl configtest` | Configuration test command. |
| `reload_command` | `systemctl reload apache2` | Reload command run after a successful test. |
| `filename` | `{site}.conf` | Site file name template; `{site}` is `web.site_name`. |
| `modules` | `[proxy, proxy_http, headers]` | Apache modules enabled with `a2enmod` when missing. `ssl` and `rewrite` are added automatically for HTTPS and maintenance mode. RHEL-style systems must enable modules manually. |

## `certificates`

| Key | Default | Description |
| --- | --- | --- |
| `certbot` | `certbot` | certbot executable name or absolute path. |
| `authenticator` | `auto` | `auto`, `nginx`, `apache`, `webroot`, or `dns`. `auto` prefers the configured web server's certbot plugin when installed, uses `dns` for wildcard names, and otherwise falls back to `webroot`. |
| `email` | none | ACME account email; required for `certificate-install`. |
| `staging` | `false` | Use the Let's Encrypt staging environment. |
| `webroot` | `/var/www/{app}/acme-challenge` | HTTP-01 challenge document root. |
| `cert_name` | first non-wildcard domain | Certbot lineage name (`--cert-name`). Also used to derive default certificate paths. |
| `install_args` | `""` | Extra arguments appended to `certbot certonly`, parsed with `shlex`. |
| `dns.plugin` | none | Certbot DNS plugin name (for example `cloudflare` or `route53`); a leading `dns-` is accepted and normalized. Required for `authenticator: dns` and wildcards. |
| `dns.credentials` | none | Plugin credentials file passed as `--dns-<plugin>-credentials`. |
| `dns.propagation_seconds` | none | Passed as `--dns-<plugin>-propagation-seconds`. |
| `dns.args` | `""` | Extra arguments for the DNS plugin, parsed with `shlex`. |
| `renew_args` | `--non-interactive` | Extra arguments for `certbot renew`, parsed with `shlex`. |
| `use_sudo` | `true` | Run certbot through sudo. |
| `reload_web` | `true` | Test and reload the web server after a successful renewal. |

## `database`

| Key | Default | Description |
| --- | --- | --- |
| `alias` | `default` | Django `DATABASES` alias used when `--database` is not passed. |
| `connection` | auto-detected | Explicit connection override used instead of reading Django settings. Keys: `engine` (`postgres`/`postgresql`/`pgsql`, `mysql`/`mariadb`, `sqlite`/`sqlite3`, or a Django backend path), `name`, `user`, `password`, `host`, `port`, and optional `base_dir`. Supports `${NAME}` expansion from the local environment. For SQLite a relative `name` resolves against the active release or `base_dir`. |
| `backup_keep` | `14` | Backups retained after `db-backup`. |
| `pg_dump` | `pg_dump` | PostgreSQL dump client executable. |
| `pg_restore` | `pg_restore` | PostgreSQL custom-format restore client executable. |
| `psql` | `psql` | PostgreSQL SQL client executable. |
| `mysqldump` | `mysqldump` | MySQL/MariaDB dump client executable. |
| `mysql` | `mysql` | MySQL/MariaDB client executable. |

## `privileges`

| Key | Default | Description |
| --- | --- | --- |
| `allow_sudo` | `true` | Permit narrowly scoped sudo escalation for web server config installation/tests/reloads, Apache module enabling, certbot, and systemd lingering. When `false`, tasks fail with the exact command to run manually. |
| `sudo_password_env` | `DEPLOY_SUDO_PASSWORD` | Local environment variable supplying a sudo password when passwordless sudo is unavailable. Never commit this variable. |

Deployment, dependency installation, `manage.py` tasks, database maintenance, backups,
and the systemd **user** service never require sudo.

## `security`

| Key | Default | Description |
| --- | --- | --- |
| `strict_host_keys` | `true` | Reject SSH connections whose host key is missing from `~/.ssh/known_hosts` or has changed. Set `false` to restore Fabric's permissive auto-add behavior, or override per host with `hosts[].strict_host_keys`. |

## Environment overlays and stages

Each key in `environments.<name>` uses the same shape as `default` and is deep-merged
over it. A typical staging overlay changes hosts, paths, domains/settings, service name,
and certificate settings while keeping the production defaults:

```yaml
environments:
  production:
    hosts:
      - host: 203.0.113.10
        user: deploy
        port: 22
        identity: ~/.ssh/deploy_ed25519
  staging:
    hosts:
      - host: 198.51.100.20
        user: deploy
        port: 22
        identity: ~/.ssh/deploy_ed25519
    paths:
      base: apps/{app}/{env}
    app:
      settings: config.settings.staging
      domain: staging.example.com
      domains: [staging.example.com]
      allowed_hosts: [staging.example.com]
      env:
        DJANGO_DEBUG: "true"
    service:
      name: example-staging
      workers: 2
    web:
      site_name: example-staging
    certificates:
      staging: true
      cert_name: staging.example.com
      webroot: /var/www/example-staging/acme-challenge
```

Hosts accept Fabric connection strings (`deploy@host:22`) as well as mappings with
`host`, `user`, `port`, `identity`, `strict_host_keys`, or raw `connect_kwargs`.
`-H user@host` overrides configured hosts for a single command.

## Related commands

- `fab config-check`, `fab config-show`, `fab config-diff`, `fab config-update` – inspect,
  compare, and apply config.
- `fab env-rotate-secret` – rotate `DJANGO_SECRET_KEY` with backup and restart.
- `fab doctor [--security]` – verify host, Python, layout, service, web, and database
  prerequisites, optionally running the security audit.
- `fab security-audit` – check `.env`/backup permissions, debug mode, bind address, TLS,
  certificate expiry, security headers, SSH host-key verification, and unit hardening.
- `fab certificate-check` – report certificate subject/expiry and warn within 30 days.
- `fab db-backup` verifies new backups by default (`--no-verify` to skip); `fab db-verify`
  validates a stored backup; `fab db-restore --dry-run` prints the restore plan and
  verifies the backup without changing anything.
- `fab deploy --dry-run` – print the deploy plan, source archive size, and security-relevant
  settings without uploading anything.
- `fab logs-prune`, `fab releases-size`, `fab disk-check` – housekeeping and disk alerts.
- `fab env-init`, `fab env-init --force`, `fab env-show` – manage `shared/.env` directly.
- `fab web-setup`, `fab web-reload`, `fab web-permissions` – apply/reload web config.
- `fab startup` equivalents: `fab deploy`, `fab service-install`, `fab restart`.
