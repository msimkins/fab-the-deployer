# SPDX-License-Identifier: BSD-3-Clause
"""Configuration loading for deploy.yaml, environment overlays, and hosts."""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import DeployError

CONFIG_ENV_VAR = "FAB_THE_DEPLOYER_CONFIG"
ENVIRONMENT_ENV_VAR = "DEPLOY_ENV"
CONFIG_FILENAMES = ("deploy.yaml", "deploy.yml")
LOCAL_CONFIG_FILENAMES = ("deploy.local.yaml", "deploy.local.yml")
APP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MISSING = object()


class ConfigError(DeployError):
    """Invalid or incomplete deployment configuration."""


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overlay`` into ``base`` without mutating either input.

    Args:
        base: Base mapping, typically the ``default`` config section.
        overlay: Higher-precedence mapping, such as an environment or local override.

    Returns:
        A new mapping containing the merged values.
    """
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def find_config_path(start: Path | None = None) -> Path | None:
    """Locate the deployment config file.

    ``FAB_THE_DEPLOYER_CONFIG`` wins when set, otherwise ``deploy.yaml``/``deploy.yml`` is
    searched from ``start`` upwards, then from the current directory upwards.

    Args:
        start: Optional directory from which to begin the upward search.

    Returns:
        The resolved config path, or ``None`` when no config file exists.
    """
    explicit = os.environ.get(CONFIG_ENV_VAR)
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise ConfigError(f"{CONFIG_ENV_VAR} points to a missing file: {path}")
        return path.resolve()

    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        for filename in CONFIG_FILENAMES:
            candidate = directory / filename
            if candidate.is_file():
                return candidate
    return None


def _load_yaml(path: Path) -> dict[str, Any]:
    """Read a YAML file and assert that it contains a mapping.

    Args:
        path: YAML file to load.

    Returns:
        The parsed mapping, or an empty mapping for an empty document.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"Config file {path} must contain a YAML mapping.")
    return data


def _select_environment(raw: dict[str, Any], requested: str | None) -> tuple[str, dict[str, Any]]:
    """Choose the active environment and return its overlay mapping.

    Args:
        raw: The complete parsed config document.
        requested: Environment name from ``DEPLOY_ENV``, if any.

    Returns:
        A ``(name, overlay)`` tuple; the overlay is empty when no environments exist.
    """
    environments = raw.get("environments") or {}
    if not isinstance(environments, dict):
        raise ConfigError("'environments' must be a mapping of environment names to settings.")

    name = requested or raw.get("default_environment")
    if not name and len(environments) == 1:
        name = next(iter(environments))
    if not name:
        if environments:
            available = ", ".join(sorted(environments))
            raise ConfigError(
                "Multiple environments are configured; set DEPLOY_ENV to one of: "
                f"{available} (or set default_environment)."
            )
        name = "default"

    if environments:
        if name not in environments:
            available = ", ".join(sorted(environments))
            raise ConfigError(f"Unknown environment {name!r}; available: {available}.")
        overlay = environments[name] or {}
        if not isinstance(overlay, dict):
            raise ConfigError(f"Environment {name!r} must be a mapping.")
    else:
        overlay = {}
    return str(name), overlay


def _normalize_host(entry: Any) -> str | dict[str, Any]:
    """Validate a host entry and convert an ``identity`` key to Fabric connect kwargs.

    Args:
        entry: Host string or Fabric connection mapping from the config.

    Returns:
        A host string or a normalized Fabric connection mapping.
    """
    if isinstance(entry, str):
        if not entry.strip():
            raise ConfigError("Host entries cannot be empty strings.")
        return entry
    if not isinstance(entry, dict):
        raise ConfigError(f"Host entry must be a string or mapping, got: {entry!r}")
    host = copy.deepcopy(entry)
    if "identity" in host:
        identity = host.pop("identity")
        connect_kwargs = host.setdefault("connect_kwargs", {})
        connect_kwargs.setdefault("key_filename", str(Path(str(identity)).expanduser()))
    strict = host.pop("strict_host_keys", None)
    if strict is not None and not isinstance(strict, bool):
        raise ConfigError(f"Host 'strict_host_keys' must be true or false: {entry!r}")
    if not host.get("host"):
        raise ConfigError(f"Host mapping is missing 'host': {entry!r}")
    return host


def _hostname_from_entry(entry: Any) -> str:
    """Extract the hostname from a Fabric host string or mapping.

    Args:
        entry: Host string or normalized host mapping.

    Returns:
        The hostname without user or port components.
    """
    text = str(entry.get("host", "")) if isinstance(entry, dict) else str(entry)
    if "://" in text:
        text = text.split("://", 1)[1]
    if "@" in text:
        text = text.rsplit("@", 1)[1]
    if text.startswith("["):
        return text[1:].split("]", 1)[0]
    if text.count(":") == 1:
        return text.split(":", 1)[0]
    return text


@dataclass(frozen=True)
class DeployConfig:
    """Merged deployment configuration for one environment.

    Attributes:
        data: Fully merged configuration values (defaults plus environment overlay).
        environment: Name of the selected environment.
        path: Path to the config file that was loaded.
    """

    data: dict[str, Any]
    environment: str
    path: Path

    @property
    def directory(self) -> Path:
        """Directory containing the config file, used to resolve relative paths."""
        return self.path.parent

    @property
    def hosts(self) -> list[str | dict[str, Any]]:
        """Configured Fabric hosts for the active environment.

        Returns:
            Host strings and/or normalized Fabric connection mappings.
        """
        hosts = self.data.get("hosts") or []
        if not isinstance(hosts, list):
            raise ConfigError("'hosts' must be a list.")
        return [_normalize_host(host) for host in hosts]

    @property
    def app_name(self) -> str:
        """Validated ``app.name`` value used for directories and unit names.

        Returns:
            The application name.

        Raises:
            ConfigError: If the name is missing or contains unsafe characters.
        """
        name = self.require("app.name")
        if not isinstance(name, str) or not APP_NAME_RE.match(name):
            raise ConfigError(
                "'app.name' must contain only letters, numbers, dots, underscores, and dashes."
            )
        return name

    def strict_host_keys_for(self, connection: Any) -> bool:
        """Return whether SSH host keys must be verified for a connection.

        Uses ``security.strict_host_keys`` (default ``true``) and allows a per-host
        ``strict_host_keys`` override in the matching ``hosts`` entry.

        Args:
            connection: Active Fabric connection.

        Returns:
            ``True`` when unknown or changed host keys should be rejected.
        """
        default = bool(self.get("security.strict_host_keys", True))
        target = getattr(connection, "host", None)
        for entry in self.data.get("hosts") or []:
            if _hostname_from_entry(entry) != target:
                continue
            if isinstance(entry, dict) and "strict_host_keys" in entry:
                return bool(entry["strict_host_keys"])
            return default
        return default

    def get(self, dotted: str, default: Any = _MISSING) -> Any:
        """Look up a nested value using a dotted key.

        Args:
            dotted: Dot-separated path, such as ``service.bind``.
            default: Value to return when the key is absent. When omitted, a missing key
                raises :class:`ConfigError`.

        Returns:
            The configured value or ``default``.
        """
        current: Any = self.data
        for part in dotted.split("."):
            if not isinstance(current, dict) or part not in current:
                if default is _MISSING:
                    raise ConfigError(f"Missing required config value: {dotted}")
                return default
            current = current[part]
        return current

    def require(self, dotted: str) -> Any:
        """Return a nested value, rejecting missing, empty, and null values.

        Args:
            dotted: Dot-separated path to the required value.

        Returns:
            The configured value.
        """
        value = self.get(dotted, None)
        if value is None or value == "":
            raise ConfigError(f"Missing required config value: {dotted}")
        return value

    def section(self, dotted: str) -> dict[str, Any]:
        """Return a mapping config section, defaulting to an empty mapping.

        Args:
            dotted: Dot-separated path to the section.

        Returns:
            The section mapping.
        """
        value = self.get(dotted, {})
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ConfigError(f"Config value {dotted!r} must be a mapping.")
        return value

    def local_path(self, value: str) -> Path:
        """Resolve a local path relative to the config file directory.

        Args:
            value: Absolute, ``~``-prefixed, or config-relative path.

        Returns:
            The resolved local path.
        """
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = self.directory / path
        return path.resolve()

    def base_template_values(self) -> dict[str, str]:
        """Return values commonly substituted into templates and paths.

        Returns:
            A mapping with ``app`` and ``env`` keys.
        """
        return {"app": self.app_name, "env": self.environment}


def load_config(path: Path | None = None) -> DeployConfig:
    """Load, merge, and validate the deployment configuration.

    Local ``deploy.local.yaml`` overrides are deep-merged over the main file before the
    selected environment overlay is applied.

    Args:
        path: Explicit config path. When omitted, :func:`find_config_path` is used.

    Returns:
        The merged configuration for the active environment.
    """
    config_path = path or find_config_path()
    if config_path is None:
        raise ConfigError(
            "No deploy.yaml found. Copy deploy.example.yaml to deploy.yaml, or set "
            f"{CONFIG_ENV_VAR}."
        )
    config_path = config_path.resolve()
    raw = _load_yaml(config_path)

    for local_name in LOCAL_CONFIG_FILENAMES:
        local_path = config_path.parent / local_name
        if local_path.is_file():
            raw = deep_merge(raw, _load_yaml(local_path))

    base = raw.get("default")
    if base is None:
        base = {
            key: value
            for key, value in raw.items()
            if key not in {"default", "environments", "default_environment"}
        }
    if not isinstance(base, dict):
        raise ConfigError("'default' must be a mapping.")

    requested = os.environ.get(ENVIRONMENT_ENV_VAR) or None
    environment, overlay = _select_environment(raw, requested)
    merged = deep_merge(base, overlay)
    for key in ("default", "environments", "default_environment"):
        merged.pop(key, None)
    return DeployConfig(data=merged, environment=environment, path=config_path)


def hosts_for_tasks() -> list[str | dict[str, Any]]:
    """Best-effort host list used to parameterize Fabric tasks at import time."""
    try:
        return load_config().hosts
    except Exception:
        return []


def expand_env_references(value: Any) -> Any:
    """Expand ``${NAME}`` references from the local environment, recursively.

    Args:
        value: String, mapping, list, or scalar config value.

    Returns:
        A copy of the value with references replaced.

    Raises:
        ConfigError: If a referenced local environment variable is not set.
    """
    if isinstance(value, dict):
        return {key: expand_env_references(item) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_env_references(item) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        """Substitute one ``${NAME}`` reference or fail when it is unset.

        Args:
            match: Regular expression match containing the variable name.

        Returns:
            The local environment value.
        """
        name = match.group(1)
        if name not in os.environ:
            raise ConfigError(
                f"Environment variable {name!r} referenced by deploy config is not set locally."
            )
        return os.environ[name]

    return ENV_REF_RE.sub(replace, value)
