#!/usr/bin/env python3
"""
Clean slate before presenting: deletes all incidents, metrics and rollouts,
and puts every device's desired config back to fleet.json. Run while the
demo is up (it pushes the configs to the devices), or before ./start.sh.

    .venv/bin/python reset_demo.py [--keep-incidents]
"""
import sys

import demo_common

demo_common.configure_env()
demo_common.start_postgres()

import django  # noqa: E402

django.setup()

from devices.models import Device, DeviceMetric, FirmwareRollout  # noqa: E402
from devices.services import push_desired_config  # noqa: E402
from incidents.models import Incident  # noqa: E402

if "--keep-incidents" not in sys.argv:
    print("incidents deleted:", Incident.objects.all().delete()[0])
print("metrics deleted:", DeviceMetric.objects.all().delete()[0])
FirmwareRollout.objects.all().delete()
for d in demo_common.load_fleet():
    cfg = d["config"]
    dev = Device.objects.get(device_id=d["device_id"])
    dev.desired_telemetry_interval_s = cfg["telemetry_interval_s"]
    dev.desired_heap_low_bytes = cfg["heap_low_bytes"]
    dev.desired_edge_healing = cfg["edge_healing"]
    dev.desired_anomaly_detection = cfg["anomaly_detection"]
    dev.save()
    try:
        push_desired_config(dev)
        print(f"  {dev.device_id}: config reset and pushed")
    except Exception as exc:  # noqa: BLE001 - hub not running: applied on next start
        print(f"  {dev.device_id}: config reset (hub not reachable: {exc.__class__.__name__})")
