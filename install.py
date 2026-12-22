# SPDX-License-Identifier: BSD-3-Clause
"""Convenience entrypoint for installing fab-the-deployer into another project."""

from deploy.installer import main

if __name__ == "__main__":
    raise SystemExit(main())
