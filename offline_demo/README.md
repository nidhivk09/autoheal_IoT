# Offline demo (no Azure)

Runs the whole self-healing system on this laptop, with no Azure and no
internet. Nothing outside this folder was changed. The existing webapp,
ingestion detector and remediation ladder run **unchanged**, pointed at local
stand-ins for each Azure service.

| Azure piece                         | Offline stand-in (this folder)                           |
|-------------------------------------|----------------------------------------------------------|
| IoT Hub, device side (MQTT)         | `hub/mqtt_server.py` on port **1884**, same topics        |
| IoT Hub, service REST API           | `hub/rest_api.py` on `https://localhost:8443` (same API)  |
| Event Hub → AKS ingestion service   | `hub/ingestion.py` (same SQL, same `detector.py`)         |
| Remediation Function + queue        | `hub/remediation.py` (same `remediation_logic.py`)        |
| Azure Database for PostgreSQL       | bundled Postgres 16 (`pgserver`), `data/pg`               |
| Blob Storage (firmware images)      | `django_demo/firmware_store.py` + `firmware_bin/`         |
| Escalation chat webhook             | shown on the hub console                                  |

**Fleet** (`fleet.json`): 6 devices.
- `esp32-01` is the **real ESP32**. It joins the same Wi-Fi as the laptop and talks to the hub directly.
- `esp32-02` … `esp32-06` are **simulated ESP32s**. They run a behavioural model of the firmware: the same edge healer, backoff, store-and-forward, OTA self-test/rollback and constants. They also run a line-for-line Python port of `health_model.h`, so detection, health score and diagnosis are computed, not scripted.
- `esp32-05` runs with edge healing **off**. It is the cloud-only baseline, so you can show the cloud escalation ladder.

## Setup (once, needs internet; already done on this Mac)

```bash
cd offline_demo
./setup.sh          # venv, TLS cert, builds firmware, creates DB + devices + login
```

## Start / stop

```bash
./start.sh              # all 6 devices simulated (esp32-01 included) - no board needed
./start.sh --real-esp   # esp32-01 is the real board over Wi-Fi + 5 simulated
./stop.sh
```

Device names and types on the dashboard don't say which devices are
simulated; the hub console (http://localhost:8080) still does.

- Dashboard: <http://localhost:8000>. Login: `admin` / `autoheal-demo`.
- Hub console: <http://localhost:8080>. Shows live device connections, every direct method and twin patch, recovery events, cloud detections, ladder runs and escalations. Keep it open next to the dashboard.
- Logs: `data/logs/hub.log`, `data/logs/django.log`.

Before presenting: `.venv/bin/python reset_demo.py` wipes incidents and restores configs.
`.venv/bin/python warmup_trials.py` (~15 min) runs real batch trials on the simulated devices, so the Analytics page has data.

## Connecting the real ESP32

The ESP32 and the laptop must be on the **same Wi-Fi**. A phone hotspot is easiest. It must be **2.4 GHz**; on iPhone, turn on *Maximize Compatibility*.

1. Join the laptop to the hotspot, then run `./start.sh --real-esp`. It prints the laptop's address.
2. Plug the ESP32 into the laptop over USB and run
   ```bash
   ./flash_esp.sh --ssid "<hotspot name>"           # asks for the Wi-Fi password
   ```
   This flashes the offline firmware (`1.1.0`) and provisions it with `device_id=esp32-01` and `host=<this-mac>.local`. The board finds the laptop over mDNS, so a changed IP doesn't matter.
3. Within ~10 s `esp32-01` shows **connected** on the hub console and **online** on the dashboard.

If it doesn't connect, fall back to plain `./start.sh` (simulated). To debug, watch the board's serial log with `.venv/bin/pio device monitor -d firmware`:
- `wifi: disconnected, reason=201`: wrong SSID, or the hotspot is 5 GHz only.
- `reason=15` or `204`: wrong password.
- `could not resolve hub host`: mDNS is blocked on that network. Re-provision with the laptop's IP, which `./start.sh` and the hub console both show:
  `.venv/bin/python provision_esp.py --ssid "<hotspot>" --host 192.168.x.y`
  (no reflash needed).

The board only needs to be flashed once. After that it reconnects whenever the laptop is on the same network. If you're on a new network, re-run `provision_esp.py`.

## What the demo can show

All from the dashboard, unless noted.

| Feature | How to trigger | What to point at |
|---|---|---|
| Fleet view, health scores | Devices page | 6 devices; health 0–100 |
| Edge healing (task hang, leak, flood, config drift) | Incidents → inject on `esp32-01` or any sim, mode *automated* | Healed on-device in 1–8 s; *detected by / resolved by = edge*; diagnosis + evidence |
| Root-cause diagnosis | any edge-healed incident | cause, confidence, runner-up, evidence lines |
| Early leak detection | `slow_leak` on a device with anomaly detection on (toggle on device page) | `heap_trend` fires ~25 s in, while heap is still far above the 70 KB limit; device page shows leak evidence + exhaustion forecast |
| Network loss + store-and-forward | `network_loss` | Device drops off the hub console, reconnects with backoff, *0 messages dropped*; diagnosis `ap_unreachable` |
| Cloud escalation ladder | `task_hang`, `memory_leak`, `config_drift` or `bad_firmware` on `esp32-05` (edge off) — not `message_flood`, see below | Hub console: detection → probe → restart_service → …; *resolved by cloud* |
| Approval mode | inject with mode *approval* on `esp32-05`, e.g. `bad_firmware` | ladder pauses at rollback/reboot; click **Approve** on the incident |
| Manual mode / human baseline | mode *manual*, click **Resolve manually** | |
| Fail-safe OTA | `bad_firmware` on an edge-on device | OTA → self-test fails after 60 s → automatic rollback, `ota_self_test_failed` |
| Canary firmware rollout | Devices → Firmware → roll out `1.2.0` | canary first; halts if a device rolls back (try the `-bad` image) |
| Device twin / desired config | device page: change interval, edge healing, anomaly detection | hub console shows the twin patch; drift detection uses it |
| Batch trials + analytics + CSV | Analytics → Run batch trial; Export CSV | MTTR/MTTD edge vs cloud, diagnosis accuracy, early-detection speed-up |

Timings to expect: edge heals 1–8 s, slow leak ~25–30 s, network loss
(30 s outage) ~33 s with edge on, cloud ladder ~33–40 s, bad firmware with
rollback ~90 s.

**On the real board:** every fault except `bad_firmware` takes 5–90 s. `bad_firmware` really OTA-flashes the broken image from the laptop (`http://<laptop>:8080/firmware/…`), and the board rolls itself back.

## Known limitation (existing code, not the demo)

With edge healing **off**, a `message_flood` is detected by the cloud, but the
ladder's first step (`probe` → `get_health`) finds the device "healthy",
because `get_health` has no message-rate check, so the incident is closed
as *resolved by self* while the flood keeps running (clear it from the
incident page or with `clear_fault`). The same happens with the real
firmware. Don't demo flood on the edge-off device; flood with edge healing on
works (healed on-device in ~3–4 s).

## What's different from the Azure deployment (say this if asked)

- The cloud tier runs on the laptop. The code paths are the same (REST API, topics, SQL, ladder), but there is no network latency to Azure.
- The real ESP32 uses plain MQTT to the laptop (no TLS/SAS) and HTTP OTA. These are the only firmware changes, in `firmware/src/iot_hub.cpp` and `firmware/src/ota.cpp` of this folder's copy. When there's no internet for NTP, the board takes its clock from the hub's twin reply.
- Simulated devices are behavioural models. Their free-heap and RSSI values are synthetic. The dashboard doesn't mark them; the hub console does.
- Hub-level Azure Monitor alerts (IoT Hub throttling, AKS crash loop) have no local equivalent and aren't part of the demo.
