#!/usr/bin/env python3
"""
The offline demo's "cloud": local IoT Hub (MQTT + REST), ingestion,
remediation ladder and the simulated ESP32s, in one process.

Started by start.sh; run directly with:  .venv/bin/python run_hub.py
"""
from __future__ import annotations

import logging
import os
import sys
import threading

import demo_common

demo_common.configure_env()
sys.path.insert(0, str(demo_common.REPO_ROOT / "cloud" / "ingestion_service"))  # detector.py
sys.path.insert(0, str(demo_common.REPO_ROOT / "cloud" / "functions"))          # shared_code

from hub.core import Hub  # noqa: E402
from hub.ingestion import Ingestion  # noqa: E402
from hub.mqtt_server import make_server  # noqa: E402
from hub.remediation import Remediation  # noqa: E402
from hub.rest_api import lan_addresses, local_hostname, serve_public, serve_tls  # noqa: E402
from hub.sim_device import SimDevice  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                    stream=sys.stdout)
logging.getLogger("urllib3").setLevel(logging.WARNING)


def label_physical_devices(fleet: list[dict], simulated: bool) -> None:
    """Keeps the inventory's is_physical flag in step with --simulate-esp (not
    shown in the UI) and the display names in step with fleet.json."""
    import psycopg2

    conn = psycopg2.connect(demo_common.pg_dsn())
    conn.autocommit = True
    with conn.cursor() as cur:
        for d in fleet:
            physical = bool(d.get("physical")) and not simulated
            cur.execute(
                "UPDATE devices_device SET display_name=%s, is_physical=%s, device_type='esp32' WHERE device_id=%s",
                (d["display_name"], physical, d["device_id"]),
            )
    conn.close()


def main() -> None:
    demo_common.start_postgres()
    hub = Hub(demo_common.TWINS_FILE)
    remediation = Remediation()
    secrets = demo_common.load_secrets()
    ingestion = Ingestion(demo_common.pg_dsn(), "http://127.0.0.1:8000", secrets["INTERNAL_API_TOKEN"],
                          remediation.dispatch)
    hub.on_d2c = ingestion.on_d2c
    ingestion.start()

    sims = {}
    fleet = demo_common.load_fleet()
    # ./start.sh --simulate-esp: no board today, simulate esp32-01 as well
    simulate_real = os.environ.get("DEMO_SIMULATE_REAL") == "1"
    for i, d in enumerate(fleet):
        if d.get("physical") and not simulate_real:
            continue
        params = d.get("sim") or {"base_heap": 165000, "rssi": -64}
        sim = SimDevice(hub, d["device_id"], params["base_heap"], params["rssi"],
                        fw_version=params.get("fw", "1.1.0"), seed=1000 + i)
        sim.desired = dict(d["config"])
        sim.running = dict(d["config"])
        sims[d["device_id"]] = sim

    servers = [
        ("mqtt", make_server(hub, "0.0.0.0", 1884)),
        ("rest", serve_tls(hub, remediation, ingestion, sims, demo_common.FIRMWARE_DIR,
                           demo_common.TLS_DIR / "cert.pem", demo_common.TLS_DIR / "key.pem")),
        ("http", serve_public(hub, remediation, ingestion, sims, demo_common.FIRMWARE_DIR)),
    ]
    for name, server in servers:
        threading.Thread(target=server.serve_forever, name=name, daemon=True).start()
    for sim in sims.values():
        sim.start()

    label_physical_devices(fleet, simulate_real)
    real = [d["device_id"] for d in fleet if d.get("physical") and d["device_id"] not in sims]
    logging.info("=" * 70)
    logging.info("local hub up. Real ESP32 (%s) should connect to MQTT at %s:1884 (or %s)",
                 ", ".join(real), local_hostname(), " / ".join(lan_addresses()))
    logging.info("hub console: http://localhost:8080   dashboard: http://localhost:8000")
    logging.info("%d simulated devices running: %s", len(sims), ", ".join(sims))
    logging.info("=" * 70)
    threading.Event().wait()


if __name__ == "__main__":
    main()
