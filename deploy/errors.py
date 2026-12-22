# SPDX-License-Identifier: BSD-3-Clause
"""Exceptions raised by deployment tasks."""


class DeployError(RuntimeError):
    """A user-facing deployment error with an actionable message."""
