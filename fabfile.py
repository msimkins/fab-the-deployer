# SPDX-License-Identifier: BSD-3-Clause
"""Fabric entrypoint. Run tasks with ``DEPLOY_ENV=production uv run fab --list``."""

from deploy.app import (  # noqa: F401
    deploy,
    doctor,
    info,
    releases,
    releases_prune,
    rollback,
    setup,
    ssh,
)
from deploy.certificates import (  # noqa: F401
    certificate_check,
    certificate_install,
    certificate_renew,
    certificate_status,
)
from deploy.config_tasks import (  # noqa: F401
    config_check,
    config_diff,
    config_show,
    config_update,
    env_rotate_secret,
)
from deploy.db import (  # noqa: F401
    db_backup,
    db_backups,
    db_download,
    db_info,
    db_prune,
    db_query,
    db_restore,
    db_upload,
    db_verify,
)
from deploy.django import (  # noqa: F401
    check_deploy,
    collectstatic,
    createsuperuser,
    dbshell,
    env_init,
    env_show,
    makemigrations,
    manage,
    migrate,
    runtests,
    shell,
    showmigrations,
)
from deploy.housekeeping import (  # noqa: F401
    disk_check,
    logs_prune,
    releases_size,
)
from deploy.security import security_audit  # noqa: F401
from deploy.service import (  # noqa: F401
    restart,
    service_install,
    service_logs,
    service_restart,
    service_start,
    service_status,
    service_stop,
)
from deploy.tasking import list_tasks  # noqa: F401
from deploy.web import (  # noqa: F401
    maintenance_disable,
    maintenance_disable_bypass,
    maintenance_enable,
    maintenance_enable_bypass,
    maintenance_status,
    web_permissions,
    web_reload,
    web_setup,
)
