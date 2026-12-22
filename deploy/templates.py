# SPDX-License-Identifier: BSD-3-Clause
"""Jinja template rendering for environment, service, and web server files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

TEMPLATE_DIR = Path(__file__).parent / "templates"


def _systemd_escape(value: Any) -> str:
    """Escape percent signs for systemd unit files.

    Args:
        value: Value to escape.

    Returns:
        The value with ``%`` doubled.
    """
    return str(value).replace("%", "%%")


def _pyrepr(value: Any) -> str:
    """Render a value as a Python literal for gunicorn configuration files.

    Args:
        value: Value to render.

    Returns:
        The value's ``repr``.
    """
    return repr(value)


_ENV = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=False,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)
_ENV.filters["systemd_escape"] = _systemd_escape
_ENV.filters["pyrepr"] = _pyrepr


def render_template(name: str, **context: Any) -> str:
    """Render a bundled Jinja template.

    Undefined variables raise an error so missing template context fails deployments
    instead of silently producing an invalid file.

    Args:
        name: Template file name inside ``templates/``.
        **context: Template variables.

    Returns:
        The rendered text.
    """
    return _ENV.get_template(name).render(**context)


def template_names() -> list[str]:
    """List bundled template file names.

    Returns:
        Sorted ``*.j2`` file names.
    """
    return sorted(path.name for path in TEMPLATE_DIR.glob("*.j2"))
