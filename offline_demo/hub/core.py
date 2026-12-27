"""
The local stand-in for Azure IoT Hub.

Devices (the real ESP32 over MQTT, the simulated ones in-process) speak the
IoT Hub device protocol: the same topics the firmware uses with Azure.

  device -> hub   devices/{id}/messages/events/{props}           telemetry / events
                  $iothub/methods/res/{status}/?$rid={rid}       direct-method reply
                  $iothub/twin/GET/?$rid={rid}                   read twin
                  $iothub/twin/PATCH/properties/reported/?$rid=  reported properties
  hub -> device   $iothub/methods/POST/{name}/?$rid={rid}        direct method
                  $iothub/twin/res/{status}/?$rid={rid}          twin reply
                  $iothub/twin/PATCH/properties/desired/?$version=N

Unlike a generic MQTT broker, routing is per device (like IoT Hub): a
method for esp32-01 only ever goes to esp32-01's connection.

The service side (Django, the remediation ladder) reaches this through
rest_api.py, which mirrors the IoT Hub REST API.
"""
from __future__ import annotations

import collections
import copy
import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import parse_qsl, unquote

logger = logging.getLogger("hub")


class Session(Protocol):
    kind: str          # "mqtt" (real device) or "sim"
    local_ip: str      # the hub's address as seen by this device (for OTA URLs)
    peer: str

    def send(self, topic: str, payload: bytes) -> None: ...
    def close(self) -> None: ...


def _deep_merge(dst: dict, patch: dict) -> None:
    for k, v in patch.items():
        if v is None:
            dst.pop(k, None)
        elif isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = copy.deepcopy(v)


class Hub:
    def __init__(self, state_file: Path):
        self._lock = threading.RLock()
        self._state_file = state_file
        self.sessions: dict[str, Session] = {}
        self.connected_at: dict[str, float] = {}
        self.last_message_at: dict[str, float] = {}
        self.twins: dict[str, dict] = {}
        self._pending: dict[str, tuple[threading.Event, list]] = {}
        self._rid = 0
        self.on_d2c: Callable[[str, bytes, dict], None] | None = None  # ingestion
        self.log: collections.deque = collections.deque(maxlen=300)    # for the console page
        self.escalations: collections.deque = collections.deque(maxlen=50)
        self.counters = collections.Counter()
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        if self._state_file.exists():
            self.twins = json.loads(self._state_file.read_text())

    def _save(self) -> None:
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.twins, indent=2))
        tmp.replace(self._state_file)

    def _twin(self, device_id: str) -> dict:
        return self.twins.setdefault(device_id, {"desired": {}, "reported": {}, "version": 1})

    def note(self, device_id: str, text: str) -> None:
        self.log.appendleft((time.time(), device_id, text))

    # ------------------------------------------------------------ connections
    def attach(self, device_id: str, session: Session) -> None:
        with self._lock:
            old = self.sessions.get(device_id)
            self.sessions[device_id] = session
            self.connected_at[device_id] = time.time()
        if old is not None and old is not session:
            # IoT Hub drops the older connection when a device id reconnects
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass
        logger.info("%s connected (%s %s)", device_id, session.kind, session.peer)
        self.note(device_id, f"connected ({session.kind} {session.peer})")

    def detach(self, device_id: str, session: Session) -> None:
        with self._lock:
            if self.sessions.get(device_id) is not session:
                return
            del self.sessions[device_id]
        logger.info("%s disconnected", device_id)
        self.note(device_id, "disconnected")

    def is_connected(self, device_id: str) -> bool:
        return device_id in self.sessions

    # ---------------------------------------------------------- device -> hub
    def on_publish(self, device_id: str, topic: str, payload: bytes) -> None:
        self.last_message_at[device_id] = time.time()
        if topic.startswith(f"devices/{device_id}/messages/events/"):
            props = dict(parse_qsl(unquote(topic.split("/messages/events/", 1)[1]).replace("$.", "_sys_"),
                                   keep_blank_values=True))
            self.counters["d2c"] += 1
            if props.get("type") == "event":
                self.note(device_id, f"recovery event: {payload[:160].decode(errors='replace')}")
            if self.on_d2c:
                self.on_d2c(device_id, payload, props)
        elif topic.startswith("$iothub/methods/res/"):
            status = int(topic.split("/")[3])
            rid = topic.split("$rid=", 1)[1]
            with self._lock:
                waiter = self._pending.pop(rid, None)
            if waiter:
                try:
                    body = json.loads(payload or b"{}")
                except json.JSONDecodeError:
                    body = {}
                waiter[1].extend([status, body])
                waiter[0].set()
        elif topic.startswith("$iothub/twin/GET/"):
            rid = topic.split("$rid=", 1)[1]
            with self._lock:
                twin = self._twin(device_id)
                body = {"desired": {**twin["desired"], "$version": twin["version"], "server_time": time.time()},
                        "reported": twin["reported"]}
            self._send(device_id, f"$iothub/twin/res/200/?$rid={rid}", body)
        elif topic.startswith("$iothub/twin/PATCH/properties/reported/"):
            rid = topic.split("$rid=", 1)[1]
            try:
                patch = json.loads(payload or b"{}")
            except json.JSONDecodeError:
                patch = {}
            with self._lock:
                _deep_merge(self._twin(device_id)["reported"], patch)
                self._save()
            self._send(device_id, f"$iothub/twin/res/204/?$rid={rid}&$version=1", None)
        else:
            logger.debug("ignored topic from %s: %s", device_id, topic)

    def _send(self, device_id: str, topic: str, body) -> bool:
        session = self.sessions.get(device_id)
        if session is None:
            return False
        data = b"" if body is None else json.dumps(body).encode()
        try:
            session.send(topic, data)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.info("send to %s failed: %s", device_id, exc)
            return False

    # --------------------------------------------------------- service -> hub
    def invoke_method(self, device_id: str, method: str, payload: dict, timeout_s: float) -> tuple[int, dict]:
        """Returns (http_status, body) exactly like POST /twins/{id}/methods:
        200 {"status", "payload"}, 404 device not online, 504 timeout."""
        session = self.sessions.get(device_id)
        if session is None:
            self.note(device_id, f"method {method}: device not online")
            return 404, {"errorCode": 404103, "message": "DeviceNotOnline"}
        if method == "ota_update" and isinstance(payload.get("url"), str):
            # firmware_store hands out URLs with a placeholder host: fill in the
            # laptop address this device actually reaches us on.
            payload = {**payload, "url": payload["url"].replace("__HUB_HOST__", session.local_ip)}
        with self._lock:
            self._rid += 1
            rid = str(self._rid)
            waiter = (threading.Event(), [])
            self._pending[rid] = waiter
        self.counters["methods"] += 1
        self._send(device_id, f"$iothub/methods/POST/{method}/?$rid={rid}", payload or {})
        if not waiter[0].wait(timeout_s):
            with self._lock:
                self._pending.pop(rid, None)
            self.note(device_id, f"method {method}: timed out after {timeout_s:.0f}s")
            return 504, {"errorCode": 504101, "message": "GatewayTimeout"}
        status, body = waiter[1]
        self.note(device_id, f"method {method}({_short(payload)}) -> {status}")
        return 200, {"status": status, "payload": body}

    def get_twin(self, device_id: str) -> dict:
        with self._lock:
            twin = self._twin(device_id)
            return {
                "deviceId": device_id,
                "connectionState": "Connected" if self.is_connected(device_id) else "Disconnected",
                "properties": {
                    "desired": {**copy.deepcopy(twin["desired"]), "$version": twin["version"]},
                    "reported": copy.deepcopy(twin["reported"]),
                },
            }

    def update_desired(self, device_id: str, desired: dict) -> dict:
        with self._lock:
            twin = self._twin(device_id)
            _deep_merge(twin["desired"], desired)
            twin["version"] += 1
            version = twin["version"]
            self._save()
        self.note(device_id, f"twin desired patch v{version}: {_short(desired)}")
        self._send(device_id, f"$iothub/twin/PATCH/properties/desired/?$version={version}",
                   {**desired, "$version": version, "server_time": time.time()})
        return self.get_twin(device_id)


def _short(obj, n: int = 120) -> str:
    text = json.dumps(obj, separators=(",", ":"))
    return text if len(text) <= n else text[: n - 3] + "..."
