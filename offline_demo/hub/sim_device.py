"""
A simulated ESP32 running a behavioural model of the firmware
(firmware/src/*.cpp). It talks to the hub with the same IoT Hub topics as the
real board, so everything downstream (ingestion, detector, escalation
ladder, Django) treats it exactly like hardware.

Modelled from the firmware, with the same constants:
  app task       200 ms tick, heartbeat, telemetry every telemetry_interval_s,
                 leak / slow leak / flood / hang faults
  edge healer    1 s checks: config drift, heartbeat (5 s), heap_low x3,
                 heap_trend (health_model port), flood > 5/s x3;
                 diagnose -> act -> verify within 5 s -> else reboot
  connectivity   edge on: backoff 1-2-4-8 s, store-and-forward buffer,
                 link diagnosis from reason codes; edge off: fixed 30 s retry,
                 telemetry dropped while offline
  OTA            two slots, 60 s self-test (3 live telemetry publishes),
                 rollback on failure (edge on) or trusted blindly (edge off)
Free heap, RSSI and timing are synthetic.
"""
from __future__ import annotations

import json
import logging
import queue
import random
import threading
import time

from . import health_model as hm
from .core import Hub

logger = logging.getLogger("sim")

APP_TICK_S = 0.2
HEARTBEAT_STALE_S = 5.0
EDGE_VERIFY_TIMEOUT_S = 5.0
HEAP_LOW_CONSECUTIVE = 3
EDGE_FLOOD_RATE_LIMIT = 5
FLOOD_CONSECUTIVE = 3
LEAK_RECOVERED_MARGIN = 4096
LEAK_CHUNK = 4096
SLOW_LEAK_CHUNK = 256
LEAK_FLOOR = 45000
FLOOD_MSGS_PER_TICK = 20
BACKOFF_MIN_S, BACKOFF_MAX_S = 1.0, 8.0
NAIVE_WIFI_RETRY_S = 30.0
WIFI_DRIVER_RESET_AFTER = 8
CONNECT_TIME_S = 1.2      # association + DHCP + MQTT connect
BOOT_TIME_S = 3.5
OTA_DOWNLOAD_S = 12.0
OTA_SELF_TEST_S = 60.0
OTA_SELF_TEST_MIN_PUBLISHES = 3
BUFFER_MAX = 240          # ~96 KB of LittleFS at ~400 B/message


class SimSession:
    kind = "sim"
    local_ip = "127.0.0.1"
    peer = "in-process"

    def __init__(self, dev: "SimDevice"):
        self.dev = dev
        self.closed = False

    def send(self, topic: str, payload: bytes) -> None:
        if not self.closed:
            self.dev.inbox.put((topic, payload))

    def close(self) -> None:
        self.closed = True


class SimDevice:
    def __init__(self, hub: Hub, device_id: str, base_heap: int, rssi: int, fw_version: str, seed: int):
        self.hub = hub
        self.id = device_id
        self.rng = random.Random(seed)
        self.base_heap = base_heap
        self.base_rssi = rssi
        self.mac = "24:6F:28:%02X:%02X:%02X" % (seed & 0xFF, (seed * 7) & 0xFF, (seed * 13) & 0xFF)
        self.inbox: queue.Queue = queue.Queue()
        self.lock = threading.RLock()

        self.desired = {"telemetry_interval_s": 5, "heap_low_bytes": 70000, "edge_healing": True,
                        "anomaly_detection": True}
        self.running = dict(self.desired)

        # firmware slots
        self.version = fw_version
        self.other_version: str | None = None
        self.slot = 0
        self.bad_build = False
        self.prev_version = ""
        self.updated_at = 0.0
        self.ota_pending = False
        self.self_test_active = False
        self.self_test_start = 0.0
        self.last_rollback: dict | None = None
        self.last_error = ""
        self.pending_ota: tuple[float, str, str] | None = None
        self.pending_rollback_at: float | None = None

        # power / boot
        self.reset_reason = 1  # ESP_RST_POWERON
        self.reboot_at: float | None = None
        self.booting_until: float | None = None
        self.boot_event: dict | None = None

        # connectivity
        self.session: SimSession | None = None
        self.online = False
        self.ever_online = False
        self.intentional = False
        self.connecting_until: float | None = None
        self.next_attempt = 0.0
        self.backoff = BACKOFF_MIN_S
        self.failures = 0
        self.reasons = {"no_ap": 0, "auth": 0, "beacon": 0, "other": 0}
        self.rssi_before = 0
        self.driver_resets = 0
        self.outage: tuple[float, float] | None = None
        self.outage_tracked = False
        self.outage_start_epoch = 0.0
        self.wifi_restored_epoch = 0.0
        self.dropped_at_outage = 0
        self.rid = 0

        # stats
        self.stats = dict(published=0, dropped=0, wifi_reconnects=0, mqtt_reconnects=0, edge_heals=0)
        self.buffer: list[tuple[str, dict]] = []
        self.outbox: list[tuple[str, dict]] = []
        self.rssi = rssi
        self.report_pending = True

        self._boot(time.monotonic(), first=True)

    # =============================================================== lifecycle
    def _boot(self, now: float, first: bool = False) -> None:
        self.boot_mono = now
        self.app_running = True
        self.hang = self.leak_on = self.flood = False
        self.leak_chunk = LEAK_CHUNK
        self.leaked = 0
        self.last_heartbeat = now
        self.app_enqueued = 0
        self.last_enqueued = 0
        self.last_rate = 0
        self.seq = 0
        self.first_telemetry = True
        self.last_telemetry = now
        self.last_publish = -1e9
        self.telemetry_published = 0
        self.min_free_heap = 10 ** 9
        self.running = dict(self.desired)
        self.trend = hm.HeapTrend()
        self.rate = hm.RateBaseline()
        self.health = None
        self.healing: dict | None = None
        self.heap_low_count = self.flood_count = 0
        self.last_edge = now
        self.tls_extra = 0
        self.ota_boot(now)
        self.connecting_until = now + (0.3 if first else CONNECT_TIME_S)

    def _event(self, fmt: str, *args) -> None:
        """Device-side events go to the hub console as well as the log."""
        text = fmt % args if args else fmt
        logger.info("%s: %s", self.id, text)
        self.hub.note(self.id, text)

    def ota_boot(self, now: float) -> None:
        if not self.ota_pending:
            return
        if not self.running["edge_healing"]:
            self._ota_accept("edge healing off: new image trusted without self-test")
            return
        self.self_test_active = True
        self.self_test_start = now

    def _ota_accept(self, why: str) -> None:
        self._event("ota image %s accepted (%s)", self.version, why)
        self.ota_pending = False
        self.self_test_active = False
        self.report_pending = True

    def schedule_reboot(self, delay: float, reason: str) -> None:
        self._event("reboot in %.1fs (%s)", delay, reason)
        self.intentional = True
        self.reboot_at = time.monotonic() + delay

    def _power_cycle(self, now: float) -> None:
        self.reboot_at = None
        self._drop_link(now, intentional=True)
        self.app_running = False
        self.booting_until = now + BOOT_TIME_S
        self.reset_reason = 3  # ESP_RST_SW

    def start(self) -> None:
        threading.Thread(target=self._run, name=f"sim-{self.id}", daemon=True).start()

    def _run(self) -> None:
        next_tick = time.monotonic()
        while True:
            next_tick += APP_TICK_S
            try:
                with self.lock:
                    self._tick(time.monotonic())
            except Exception:  # noqa: BLE001
                logger.exception("%s: tick failed", self.id)
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.monotonic()

    def _tick(self, now: float) -> None:
        if self.booting_until is not None:
            if now < self.booting_until:
                return
            self.booting_until = None
            self._boot(now)
        if self.reboot_at is not None and now >= self.reboot_at:
            self._power_cycle(now)
            return
        if self.pending_ota and now >= self.pending_ota[0]:
            self._start_ota_download(now)
        if self.pending_rollback_at is not None and now >= self.pending_rollback_at:
            self.pending_rollback_at = None
            self._rollback(now, from_self_test=False)
            return

        self._process_inbox()
        if self.app_running:
            self._app_tick(now)
        self._connectivity(now)
        if now - self.last_edge >= 1.0:
            self.last_edge = now
            self._edge(now)
            self._ota_loop(now)
            self._flush_boot_event()
        if self.report_pending and self.online:
            self._report()
        self._drain(now)

    # ===================================================================== heap
    def _heap_nominal(self) -> float:
        return self.base_heap - self.leaked - self.tls_extra

    def free_heap(self, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        h = self._heap_nominal() + self.rng.gauss(0, 1200)
        if now - self.last_publish < 0.4:
            h -= 8000  # TLS/MQTT buffers around each publish
        h = int(max(h, LEAK_FLOOR - 3000))
        self.min_free_heap = min(self.min_free_heap, h)
        return h

    def max_alloc(self, heap: int) -> int:
        return int(min(heap * 0.68, 113_792))

    # ======================================================================= app
    def _app_tick(self, now: float) -> None:
        if self.hang:
            return
        self.last_heartbeat = now
        if self.leak_on and self._heap_nominal() >= LEAK_FLOOR + self.leak_chunk:
            self.leaked += self.leak_chunk
        if self.flood:
            for _ in range(FLOOD_MSGS_PER_TICK):
                self.seq += 1
                self._enqueue("telemetry", {"ts": round(time.time(), 3), "seq": self.seq})
                self.app_enqueued += 1
        interval = self.running["telemetry_interval_s"]
        if self.first_telemetry or now - self.last_telemetry >= interval:
            self.first_telemetry = False
            self.last_telemetry = now
            self._emit_telemetry(now)

    def _emit_telemetry(self, now: float) -> None:
        if self.bad_build:
            return  # the bad_firmware regression: sampled, never sent
        heap = self.free_heap(now)
        self.seq += 1
        doc = {
            "ts": round(time.time(), 3), "seq": self.seq, "fw": self.version,
            "uptime_s": int(now - self.boot_mono), "free_heap": heap, "min_free_heap": self.min_free_heap,
            "max_alloc_heap": self.max_alloc(heap), "rssi": self.rssi,
            "wifi_reconnects": self.stats["wifi_reconnects"], "mqtt_reconnects": self.stats["mqtt_reconnects"],
            "edge_heals": self.stats["edge_heals"], "buffered": len(self.buffer), "dropped": self.stats["dropped"],
            "reset_reason": self.reset_reason,
            "telemetry_interval_s": self.running["telemetry_interval_s"],
            "heap_low_bytes": self.running["heap_low_bytes"],
            "edge_healing": self.running["edge_healing"],
            "anomaly_detection": self.running["anomaly_detection"],
        }
        if self.health:
            doc.update(self.health)
        self._enqueue("telemetry", doc)
        self.app_enqueued += 1

    def app_restart(self) -> None:
        self._event("app: restarting component")
        self.hang = self.leak_on = self.flood = False
        self.leaked = 0
        self.last_heartbeat = time.monotonic()

    def heartbeat_fresh(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return now - self.last_heartbeat < HEARTBEAT_STALE_S

    # =================================================================== outbox
    def _enqueue(self, kind: str, body: dict) -> None:
        self.outbox.append((kind, body))

    def _publish(self, kind: str, body: dict, replay: bool, now: float) -> None:
        topic = f"devices/{self.id}/messages/events/$.ct=application%2Fjson&$.ce=utf-8"
        if kind == "event":
            topic += "&type=event"
        if replay:
            topic += "&replay=1"
        self.hub.on_publish(self.id, topic, json.dumps(body).encode())
        self.stats["published"] += 1
        if kind == "telemetry" and not replay:
            self.telemetry_published += 1
            self.last_publish = now

    def _drain(self, now: float) -> None:
        pending, self.outbox = self.outbox, []
        for kind, body in pending:
            if self.online:
                self._publish(kind, body, False, now)
            elif (kind == "event" or self.running["edge_healing"]) and len(self.buffer) < BUFFER_MAX:
                self.buffer.append((kind, body))
            else:
                self.stats["dropped"] += 1
        if self.online and self.buffer:
            for kind, body in self.buffer[:5]:
                self._publish(kind, body, True, now)
            del self.buffer[:5]

    # ============================================================= connectivity
    def _outage_active(self, now: float) -> bool:
        if self.outage is None:
            return False
        start, end = self.outage
        if now >= end:
            self.outage = None
            self._event("simulated network outage over")
            return False
        return now >= start

    def _drop_link(self, now: float, intentional: bool) -> None:
        was_online = self.online
        self.online = False
        self.connecting_until = None
        if self.session:
            self.session.close()
            self.hub.detach(self.id, self.session)
            self.session = None
        if not was_online:
            return
        self.reasons = {"no_ap": 0, "auth": 0, "beacon": 0, "other": 0}
        self.rssi_before = self.rssi
        self.driver_resets = 0
        if not intentional and not self.intentional and self.ever_online:
            self.outage_tracked = True
            self.outage_start_epoch = time.time()
            self.wifi_restored_epoch = 0.0
            self.dropped_at_outage = self.stats["dropped"]
            self._event("link lost")

    def _schedule_attempt(self, now: float) -> None:
        if self.running["edge_healing"]:
            self.next_attempt = now + self.backoff
            self.backoff = min(self.backoff * 2, BACKOFF_MAX_S)
        else:
            self.next_attempt = now + NAIVE_WIFI_RETRY_S

    def _connectivity(self, now: float) -> None:
        if self.booting_until is not None:
            return
        outage = self._outage_active(now)
        if self.online:
            if outage:
                self._drop_link(now, intentional=False)
            else:
                self.rssi = int(self.base_rssi + self.rng.gauss(0, 2))
                return
        if self.connecting_until is not None:
            if now >= self.connecting_until:
                self._go_online(now)
            return
        if now < self.next_attempt:
            return
        if outage:
            # simulated AP outage: the scan finds no AP (reason 201 NO_AP_FOUND)
            self.reasons["no_ap"] += 1
            self.failures += 1
            if self.running["edge_healing"] and self.failures % WIFI_DRIVER_RESET_AFTER == 0:
                d = self._link_diagnosis()
                if d.cause == "ap_unreachable":
                    self._event("edge: AP unreachable, skipping WiFi driver reset")
                else:
                    self.driver_resets += 1
            self._schedule_attempt(now)
            return
        self.wifi_restored_epoch = time.time()
        self.connecting_until = now + CONNECT_TIME_S

    def _link_diagnosis(self) -> hm.Diagnosis:
        r = self.reasons
        return hm.diagnose_link(r["no_ap"], r["auth"], r["beacon"], r["other"], self.rssi_before, False,
                                self.driver_resets)

    def _go_online(self, now: float) -> None:
        self.connecting_until = None
        self.failures = 0
        self.backoff = BACKOFF_MIN_S
        self.session = SimSession(self)
        self.hub.attach(self.id, self.session)
        self.online = True
        if self.ever_online:
            self.stats["mqtt_reconnects"] += 1
            self.stats["wifi_reconnects"] += 1
        self.ever_online = True
        self.rid += 1
        self.hub.on_publish(self.id, f"$iothub/twin/GET/?$rid=get{self.rid}", b"")
        self.report_pending = True
        if self.outage_tracked:
            d = self._link_diagnosis()
            edge = self.running["edge_healing"]
            action = "reconnect_backoff" if edge else "fixed_interval_retry"
            t = time.time()
            self._emit_recovery("link_lost", "edge" if edge else "none", action, self.outage_start_epoch,
                                self.wifi_restored_epoch or t, t,
                                self.stats["dropped"] - self.dropped_at_outage, d.as_json())
        self.outage_tracked = False
        self.intentional = False

    # =================================================================== twin
    def _process_inbox(self) -> None:
        while True:
            try:
                topic, payload = self.inbox.get_nowait()
            except queue.Empty:
                return
            try:
                body = json.loads(payload) if payload else {}
            except json.JSONDecodeError:
                body = {}
            if topic.startswith("$iothub/methods/POST/"):
                name, rid = topic[len("$iothub/methods/POST/"):].split("/?$rid=")
                status, res = self._method(name, body)
                if self.online:
                    self.hub.on_publish(self.id, f"$iothub/methods/res/{status}/?$rid={rid}",
                                        json.dumps(res).encode())
            elif topic.startswith("$iothub/twin/res/200/") and "$rid=get" in topic:
                self._on_desired(body.get("desired") or {})
            elif topic.startswith("$iothub/twin/PATCH/properties/desired/"):
                self._on_desired(body)

    def _on_desired(self, desired: dict) -> None:
        config = desired.get("config")
        if isinstance(config, dict):
            nxt = dict(self.desired)
            if isinstance(config.get("telemetry_interval_s"), int):
                nxt["telemetry_interval_s"] = max(1, min(300, config["telemetry_interval_s"]))
            if isinstance(config.get("heap_low_bytes"), int):
                nxt["heap_low_bytes"] = max(0, min(200000, config["heap_low_bytes"]))
            for key in ("edge_healing", "anomaly_detection"):
                if isinstance(config.get(key), bool):
                    nxt[key] = config[key]
            self.desired = nxt
        self.running = dict(self.desired)  # always reapply (reconcile_token nudge)
        self.report_pending = True

    def _report(self) -> None:
        patch = {"firmware": self.fw_status(), "config": dict(self.running),
                 "config_in_sync": self.running == self.desired,
                 "device": {"chip": "ESP32-D0WD-V3", "mac": self.mac,
                            "reset_reason": self.reset_reason}}
        self.rid += 1
        self.hub.on_publish(self.id, f"$iothub/twin/PATCH/properties/reported/?$rid=rep{self.rid}",
                            json.dumps(patch).encode())
        self.report_pending = False

    # ================================================================ methods
    def _method(self, name: str, p: dict) -> tuple[int, dict]:
        now = time.monotonic()
        if name == "get_health":
            interval = self.desired["telemetry_interval_s"]
            flowing = self.telemetry_published > 0 and now - self.last_publish < max(3 * interval, 15)
            heap = self.free_heap(now)
            checks = {"telemetry_flowing": flowing, "heap_ok": heap >= self.desired["heap_low_bytes"],
                      "config_in_sync": self.running == self.desired, "app_heartbeat": self.heartbeat_fresh(now)}
            return 200, {"checks": checks, "healthy": all(checks.values()), "free_heap": heap,
                         "uptime_s": int(now - self.boot_mono), "edge_healing": self.running["edge_healing"],
                         "edge_busy": self.healing is not None or self.self_test_active,
                         "firmware": self.fw_status()}
        if name == "restart_service":
            self.app_restart()
            return 200, {"restarted": "app"}
        if name == "reboot":
            self.schedule_reboot(0.5, "reboot direct method")
            return 202, {"accepted": True}
        if name == "reconnect_network":
            self.intentional = True
            self._drop_link(now, intentional=True)
            self.next_attempt = now + 0.5
            self.backoff = BACKOFF_MIN_S
            return 202, {"accepted": True}
        if name == "apply_desired_config":
            self.running = dict(self.desired)
            self.report_pending = True
            return 200, {"config_in_sync": True}
        if name == "ota_update":
            url = p.get("url", "")
            if not url.startswith("http"):
                return 400, {"error": "url must be http(s)"}
            if self.self_test_active:
                return 409, {"error": "self-test of the current image still running"}
            self.pending_ota = (now + 0.5, url, p.get("version", ""))
            return 202, {"accepted": True, "version": p.get("version", "")}
        if name == "rollback_firmware":
            if self.other_version is None:
                return 409, {"error": "no valid image in the other OTA slot"}
            self.pending_rollback_at = now + 0.5
            return 202, {"accepted": True}
        if name == "inject_fault":
            return self._inject(p.get("type", ""), p)
        if name == "clear_fault":
            return self._clear(p.get("type", ""))
        return 404, {"error": "unknown method"}

    def _inject(self, t: str, p: dict) -> tuple[int, dict]:
        now = time.monotonic()
        res: dict = {}
        if t == "network_loss":
            duration = max(5, min(600, int(p.get("duration_s", 30))))
            self.outage = (now + 0.5, now + 0.5 + duration)
            res["duration_s"] = duration
        elif t == "task_hang":
            self.hang = True
        elif t in ("memory_leak", "slow_leak"):
            self.leak_chunk = LEAK_CHUNK if t == "memory_leak" else SLOW_LEAK_CHUNK
            self.leak_on = True
        elif t == "message_flood":
            self.flood = True
        elif t == "config_drift":
            self.running["telemetry_interval_s"] = 20
            self.running["heap_low_bytes"] = 0
        else:
            return 400, {"error": "unknown fault type"}
        self._event("FAULT INJECTED: %s", t)
        res["injected"] = t
        return 200, res

    def _clear(self, t: str) -> tuple[int, dict]:
        if t == "network_loss":
            self.outage = None
        elif t == "task_hang":
            self.hang = False
        elif t in ("memory_leak", "slow_leak"):
            self.leak_on = False
            self.leaked = 0
        elif t == "message_flood":
            self.flood = False
        elif t == "config_drift":
            self.running = dict(self.desired)
        else:
            return 400, {"error": "unknown fault type"}
        return 200, {"cleared": t}

    # ==================================================================== OTA
    def fw_status(self) -> dict:
        out = {"version": self.version, "partition": f"app{self.slot}",
               "state": "self_test" if self.self_test_active else "valid",
               "previous_version": self.prev_version, "updated_at": self.updated_at,
               "since_update_s": int(time.time() - self.updated_at) if self.updated_at else -1,
               "rollback_possible": self.other_version is not None, "last_error": self.last_error}
        if self.last_rollback:
            out["last_rollback"] = dict(self.last_rollback)
        return out

    def _start_ota_download(self, now: float) -> None:
        _, url, version = self.pending_ota
        self.pending_ota = None
        self._event("ota: downloading %s", version)
        self.intentional = True
        self._drop_link(now, intentional=True)
        self.app_running = False
        # the download + flash, then the reboot into the new slot
        self.booting_until = now + OTA_DOWNLOAD_S + BOOT_TIME_S
        self.other_version, self.prev_version = self.version, self.version
        self.slot ^= 1
        self.version = version or url.rsplit("/", 1)[-1]
        self.bad_build = "bad" in url or "bad" in self.version
        self.updated_at = time.time()
        self.ota_pending = True
        self.reset_reason = 3

    def _ota_loop(self, now: float) -> None:
        if not self.self_test_active:
            return
        if self.online and self.telemetry_published >= OTA_SELF_TEST_MIN_PUBLISHES:
            self._ota_accept("self-test passed")
        elif now - self.self_test_start > OTA_SELF_TEST_S:
            if self.running["edge_healing"]:
                self._event("ota: self-test failed")
                self.self_test_active = False
                t = time.time()
                self.last_rollback = {"from": self.version, "reason": "self_test_failed", "at": t}
                self.boot_event = {"signal": "ota_self_test_failed", "action": "ota_rollback",
                                   "detected_at": t, "remediated_at": t, "diag": None}
                self._rollback(now, from_self_test=True)
            else:
                self._ota_accept("edge healing turned off during self-test")

    def _rollback(self, now: float, from_self_test: bool) -> None:
        if self.other_version is None:
            self.last_error = "no valid image in the other OTA slot"
            return
        self._event("ota: rolling back to %s", self.other_version)
        self.version, self.other_version = self.other_version, self.version
        self.slot ^= 1
        self.bad_build = "bad" in self.version
        self.ota_pending = False
        self.self_test_active = False
        self.intentional = True
        self._power_cycle(now)

    def _flush_boot_event(self) -> None:
        if self.boot_event is None or not self.online or self.telemetry_published == 0:
            return
        ev, self.boot_event = self.boot_event, None
        self._emit_recovery(ev["signal"], "edge", ev["action"], ev["detected_at"], ev["remediated_at"],
                            time.time(), 0, ev["diag"])

    # ============================================================= edge healer
    def _features(self, trigger: str, now: float) -> hm.Features:
        heap = self.free_heap(now)
        low = self.running["heap_low_bytes"] or self.desired["heap_low_bytes"]
        return hm.Features(trigger=trigger, free_heap=heap, heap_low=low, max_alloc=self.max_alloc(heap),
                           heap_slope=self.trend.slope(), leak_score=self.trend.score(),
                           eta_s=self.trend.eta_seconds(low), rate=self.last_rate, rate_mean=self.rate.mean,
                           rate_z=self.rate.z, heartbeat_age_ms=(now - self.last_heartbeat) * 1000,
                           heartbeat_stale_ms=HEARTBEAT_STALE_S * 1000,
                           config_in_sync=self.running == self.desired)

    def _edge(self, now: float) -> None:
        if not self.app_running:
            return
        self.last_rate = self.app_enqueued - self.last_enqueued
        self.last_enqueued = self.app_enqueued
        heap = self.free_heap(now)
        self.trend.update(heap)
        self.rate.update(self.last_rate)
        low = self.running["heap_low_bytes"] or self.desired["heap_low_bytes"]
        h = hm.health_score(heap, low, self.trend.score(), self.rate.z, self.online, self.rssi,
                            (now - self.last_heartbeat) * 1000, HEARTBEAT_STALE_S * 1000,
                            self.running == self.desired, len(self.buffer))
        self.health = {"health": h["overall"], "h_mem": h["memory"], "h_msg": h["messaging"],
                       "h_link": h["link"], "h_live": h["liveness"], "heap_slope": round(self.trend.slope()),
                       "heap_eta_s": round(self.trend.eta_seconds(low)),
                       "leak_score": round(self.trend.score(), 2), "rate_z": round(self.rate.z, 1)}

        if self.healing:
            self._service_healing(now)
            return
        if not self.running["edge_healing"]:
            self.heap_low_count = self.flood_count = 0
            return
        if self.running != self.desired:
            self._heal("config_drift", now)
            return
        if not self.heartbeat_fresh(now):
            self._heal("heartbeat_lost", now)
            return
        heap_low = self.running["heap_low_bytes"]
        if heap_low > 0 and heap < heap_low:
            self.heap_low_count += 1
            if self.heap_low_count >= HEAP_LOW_CONSECUTIVE:
                self.heap_low_count = 0
                self._heal("heap_low", now)
                return
        else:
            self.heap_low_count = 0
        if self.running["anomaly_detection"] and self.trend.alarm():
            self._heal("heap_trend", now)
            return
        if self.last_rate > EDGE_FLOOD_RATE_LIMIT:
            self.flood_count += 1
            if self.flood_count >= FLOOD_CONSECUTIVE:
                self.flood_count = 0
                self._heal("message_flood", now)
        else:
            self.flood_count = 0

    def _heal(self, signal: str, now: float) -> None:
        d = hm.diagnose(self._features(signal, now))
        self._event("edge: %s detected -> diagnosis %s (%.0f%%) -> %s", signal, d.cause,
                    d.confidence * 100, d.action)
        detected_at = time.time()
        self.heap_at_detect = self.free_heap(now)
        self.stats["edge_heals"] += 1
        if d.action == "reboot":
            self.boot_event = {"signal": signal, "action": "reboot", "detected_at": detected_at,
                               "remediated_at": time.time(), "diag": d.as_json()}
            self.schedule_reboot(0.2, "edge: diagnosed heap fragmentation")
            return
        if d.action == "reapply_desired_config":
            self.running = dict(self.desired)
            self.report_pending = True
        else:
            self.app_restart()
        self.healing = {"signal": signal, "action": d.action, "detected_at": detected_at,
                        "remediated_at": time.time(), "deadline": now + EDGE_VERIFY_TIMEOUT_S, "diag": d}

    def _verified(self, cause: str, now: float) -> bool:
        if cause == "app_task_hung":
            return self.heartbeat_fresh(now)
        if cause == "runaway_producer":
            return self.last_rate <= EDGE_FLOOD_RATE_LIMIT
        if cause == "config_corruption":
            return self.running == self.desired
        heap = self.free_heap(now)
        return heap >= self.desired["heap_low_bytes"] and heap >= self.heap_at_detect + LEAK_RECOVERED_MARGIN

    def _service_healing(self, now: float) -> None:
        h = self.healing
        if self._verified(h["diag"].cause, now):
            self._event("edge: %s healed", h["signal"])
            self._emit_recovery(h["signal"], "edge", h["action"], h["detected_at"], h["remediated_at"],
                                time.time(), 0, h["diag"].as_json())
            self.healing = None
            self.trend.reset()
        elif now >= h["deadline"]:
            self._event("edge: %s not healed, escalating to reboot", h["signal"])
            diag = h["diag"].as_json()
            diag["ev"] = ["restart did not fix it: rebooted"]
            self.boot_event = {"signal": h["signal"], "action": "reboot", "detected_at": h["detected_at"],
                               "remediated_at": time.time(), "diag": diag}
            self.healing = None
            self.schedule_reboot(0.2, "edge escalation")

    def _emit_recovery(self, signal, healer, action, detected_at, remediated_at, verified_at, dropped,
                       diag: dict | None) -> None:
        doc = {"event": "recovered", "signal": signal, "healer": healer, "action": action,
               "detected_at": detected_at, "remediated_at": remediated_at, "verified_at": verified_at,
               "dropped_during": dropped, "fw": self.version}
        if diag:
            doc["diag"] = diag
        self._enqueue("event", doc)
