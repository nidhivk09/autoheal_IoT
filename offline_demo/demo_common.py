"""
Shared configuration for every offline-demo process (hub, Django, scripts).

Everything the Azure deployment read from the repo-root .env is set here
instead, pointing at local services, so the existing code runs unchanged:

  Azure piece                      offline stand-in
  IoT Hub (devices: MQTT)          hub/mqtt_server.py   0.0.0.0:1883
  IoT Hub (service REST API)       hub/rest_api.py      https://localhost:8443
  Event Hub -> AKS ingestion       hub/ingestion.py     (in the hub process)
  Remediation Function + queue     hub/remediation.py   (in the hub process)
  Azure Database for PostgreSQL    pgserver (bundled Postgres 16, data/pg)
  Blob Storage (firmware images)   django_demo/firmware_store.py + firmware_bin/
  Escalation chat webhook          https://localhost:8443/escalations
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import sys
from pathlib import Path

DEMO_DIR = Path(__file__).resolve().parent
REPO_ROOT = DEMO_DIR.parent
DATA_DIR = DEMO_DIR / "data"
PG_DIR = DATA_DIR / "pg"
TLS_DIR = DATA_DIR / "tls"
FIRMWARE_DIR = DEMO_DIR / "firmware_bin"
FLEET_FILE = DEMO_DIR / "fleet.json"
SECRETS_FILE = DATA_DIR / "secrets.json"
TWINS_FILE = DATA_DIR / "twins.json"
DB_NAME = "autoheal"


def load_secrets() -> dict:
    DATA_DIR.mkdir(exist_ok=True)
    if SECRETS_FILE.exists():
        return json.loads(SECRETS_FILE.read_text())
    values = {
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(50),
        "INTERNAL_API_TOKEN": secrets.token_urlsafe(32),
        "HUB_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
    }
    SECRETS_FILE.write_text(json.dumps(values, indent=2))
    return values


def pg_dsn() -> str:
    return f"postgresql://postgres:@/{DB_NAME}?host={PG_DIR}"


def start_postgres():
    """Starts (or attaches to) the bundled Postgres; it keeps running after
    this process exits, until stop.sh."""
    import pgserver

    DATA_DIR.mkdir(exist_ok=True)
    server = pgserver.get_server(PG_DIR, cleanup_mode=None)
    exists = server.psql(f"SELECT 1 FROM pg_database WHERE datname = '{DB_NAME}';")
    if "1 row" not in exists:
        server.psql(f"CREATE DATABASE {DB_NAME};")
    return server


def configure_env() -> None:
    s = load_secrets()
    env = {
        "DJANGO_SETTINGS_MODULE": "django_demo.settings",
        "DJANGO_SECRET_KEY": s["DJANGO_SECRET_KEY"],
        "DJANGO_DEBUG": "True",
        "DJANGO_ALLOWED_HOSTS": "*",
        "POSTGRES_URL": "postgresql://postgres@localhost/autoheal",  # required by settings; overridden
        "INTERNAL_API_TOKEN": s["INTERNAL_API_TOKEN"],
        "IOTHUB_CONNECTION_STRING":
            f"HostName=localhost:8443;SharedAccessKeyName=iothubowner;SharedAccessKey={s['HUB_KEY']}",
        "REQUESTS_CA_BUNDLE": str(TLS_DIR / "cert.pem"),
        "DJANGO_INTERNAL_API_BASE": "http://127.0.0.1:8000",
        "REMEDIATION_DISPATCH_URL": "https://localhost:8443/api/remediation_dispatcher",
        "DASHBOARD_BASE_URL": "http://localhost:8000",
        "ESCALATION_WEBHOOK_URL": "https://localhost:8443/escalations",
        # blank out anything Azure-only so the repo-root .env can't leak in
        "FIRMWARE_STORAGE_CONNECTION_STRING": "", "FIRMWARE_CONTAINER": "firmware",
        "AZURE_SUBSCRIPTION_ID": "", "AZURE_TENANT_ID": "", "AZURE_CLIENT_ID": "", "AZURE_CLIENT_SECRET": "",
        "AZURE_RESOURCE_GROUP": "", "AZURE_IOTHUB_NAME": "", "AZURE_AKS_CLUSTER_NAME": "",
        "IOTHUB_EVENTHUB_COMPATIBLE_CONNECTION_STRING": "", "IOTHUB_EVENTHUB_COMPATIBLE_PATH": "",
    }
    os.environ.update(env)
    for p in (str(DEMO_DIR), str(REPO_ROOT / "webapp"), str(REPO_ROOT)):
        if p not in sys.path:
            sys.path.insert(0, p)


def load_fleet() -> list[dict]:
    return json.loads(FLEET_FILE.read_text())["devices"]
