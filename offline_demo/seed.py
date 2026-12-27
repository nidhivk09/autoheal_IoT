#!/usr/bin/env python3
"""
One-time setup of the demo database: migrations, the device inventory from
fleet.json, each device's twin desired config, and a dashboard login.
Safe to run again (updates in place, keeps incidents and metrics).
"""
import json
import os
import sys

import demo_common

demo_common.configure_env()
demo_common.start_postgres()

import django  # noqa: E402

django.setup()

from django.contrib.auth import get_user_model  # noqa: E402
from django.core.management import call_command  # noqa: E402

from devices.models import Device  # noqa: E402

call_command("migrate", interactive=False, verbosity=1)

fleet = demo_common.load_fleet()
twins = json.loads(demo_common.TWINS_FILE.read_text()) if demo_common.TWINS_FILE.exists() else {}
for d in fleet:
    cfg = d["config"]
    Device.objects.update_or_create(device_id=d["device_id"], defaults=dict(
        display_name=d["display_name"],
        device_type="esp32",
        is_physical=bool(d.get("physical")),
        desired_telemetry_interval_s=cfg["telemetry_interval_s"],
        desired_heap_low_bytes=cfg["heap_low_bytes"],
        desired_edge_healing=cfg["edge_healing"],
        desired_anomaly_detection=cfg["anomaly_detection"],
    ))
    twin = twins.setdefault(d["device_id"], {"desired": {}, "reported": {}, "version": 1})
    twin["desired"]["config"] = dict(cfg)
    print(f"  device {d['device_id']:14s} {'REAL' if d.get('physical') else 'sim '}  {d['display_name']}")
demo_common.TWINS_FILE.write_text(json.dumps(twins, indent=2))

User = get_user_model()
username = os.environ.get("DEMO_USER", "admin")
password = os.environ.get("DEMO_PASSWORD", "autoheal-demo")
user, created = User.objects.get_or_create(username=username, defaults={"is_staff": True, "is_superuser": True})
if created:
    user.set_password(password)
    user.save()
    print(f"  dashboard login created: {username} / {password}")
else:
    print(f"  dashboard login exists: {username}")
