"""
Django settings for the offline demo: the project's own settings
(webapp/config/settings.py, unchanged), with
  - the database pointed at the bundled local Postgres
  - controller.firmware_store (Azure Blob Storage) swapped for a local one
"""
import sys

import demo_common

demo_common.configure_env()

from config.settings import *  # noqa: E402,F401,F403

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": demo_common.DB_NAME,
        "USER": "postgres",
        "PASSWORD": "",
        "HOST": str(demo_common.PG_DIR),  # unix socket directory
        "CONN_HEALTH_CHECKS": True,
    }
}

from django_demo import firmware_store as _local_store  # noqa: E402

sys.modules["controller.firmware_store"] = _local_store
