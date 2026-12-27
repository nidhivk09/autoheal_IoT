#!/usr/bin/env python3
"""
Fills the Analytics page before the demo by running real batch trials (the
dashboard's own trial runner, dashboard/scheduler.py:run_batch_trial) on the
SIMULATED devices, in parallel, edge healing on vs off. Takes ~15 minutes.
The real ESP32 is left alone. Every incident is genuinely produced by the
running system; the devices are simulated, and marked so on the dashboard.

    .venv/bin/python warmup_trials.py [--trials 3]
"""
import argparse
import threading

import demo_common

demo_common.configure_env()

import django  # noqa: E402

django.setup()

from dashboard.scheduler import run_batch_trial  # noqa: E402
from devices.models import Device  # noqa: E402
from devices.services import push_desired_config  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--trials", type=int, default=3)
ap.add_argument("--only", help="run just this device's plan, e.g. esp32-06")
args = ap.parse_args()
n = args.trials

PLAN = {
    "esp32-02": [("task_hang", True), ("task_hang", False)],
    "esp32-03": [("memory_leak", True), ("memory_leak", False), ("slow_leak", True)],
    "esp32-04": [("config_drift", True), ("config_drift", False)],
    "esp32-05": [("network_loss", True), ("network_loss", False), ("bad_firmware", True)],
    "esp32-06": [("message_flood", True), ("message_flood", False), ("slow_leak", True)],
}


def run_device(device_id: str, plan) -> None:
    for fault, edge in plan:
        anomaly = None
        if fault == "slow_leak":
            # early detection on vs off: anomaly_detection toggled, edge on
            run_batch_trial(device_id, fault, "automated", max(1, n - 1), edge_healing=True,
                            anomaly_detection=False)
            anomaly = True
        print(f"[{device_id}] {fault} edge={'on' if edge else 'off'} x{n}", flush=True)
        run_batch_trial(device_id, fault, "automated", n, edge_healing=edge, anomaly_detection=anomaly)
    # back to the fleet.json config
    cfg = next(d["config"] for d in demo_common.load_fleet() if d["device_id"] == device_id)
    dev = Device.objects.get(device_id=device_id)
    dev.desired_edge_healing, dev.desired_anomaly_detection = cfg["edge_healing"], cfg["anomaly_detection"]
    dev.save()
    push_desired_config(dev)
    print(f"[{device_id}] done", flush=True)


# trials keep the runner's default 15 s gap: the cloud flood detector only
# re-arms after a quiet 10 s window, so back-to-back floods would go unseen
threads = [threading.Thread(target=run_device, args=item) for item in PLAN.items()
           if not args.only or item[0] == args.only]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("warm-up complete: open http://localhost:8000/ (Analytics)")
