"""
Offline replacement for cloud/ingestion_service/main.py: the same SQL
writes, the same per-device detector (imported unchanged from
cloud/ingestion_service/detector.py), fed from the local hub instead of
IoT Hub's Event Hub endpoint.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Callable

import psycopg2
import requests

from detector import Detection, DesiredConfig, FleetDetector  # cloud/ingestion_service (on sys.path)

logger = logging.getLogger("ingestion")

SWEEP_INTERVAL_SECONDS = 5
_NON_METRIC_KEYS = {"ts", "seq"}


class Ingestion:
    def __init__(self, db_dsn: str, django_base: str, token: str, dispatch: Callable[[dict], None]):
        self.db_dsn = db_dsn
        self.django_base = django_base.rstrip("/")
        self.token = token
        self.dispatch = dispatch
        self.detector = FleetDetector(on_detection=self._on_detection)
        self.q: queue.Queue = queue.Queue(maxsize=20000)
        self.outbound = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ingest-out")
        self.detections: list[tuple[float, str, str]] = []

    # called on the hub's threads: just queue
    def on_d2c(self, device_id: str, payload: bytes, props: dict) -> None:
        try:
            self.q.put_nowait((device_id, payload, props))
        except queue.Full:
            logger.warning("ingestion queue full, dropping message from %s", device_id)

    def start(self) -> None:
        threading.Thread(target=self._worker, name="ingestion", daemon=True).start()
        threading.Thread(target=self._sweeper, name="sweeper", daemon=True).start()

    def _connect(self):
        conn = psycopg2.connect(self.db_dsn)
        conn.autocommit = True
        return conn

    def _on_detection(self, detection: Detection) -> None:
        logger.info("DETECTION %s on %s: %s", detection.signal, detection.device_id, detection.evidence)
        self.detections.append((time.time(), detection.device_id, detection.signal))
        self.outbound.submit(self.dispatch, detection.as_job())

    def _forward_event(self, device_id: str, event: dict) -> None:
        logger.info("recovery event from %s: %s", device_id, event)

        def post():
            try:
                r = requests.post(f"{self.django_base}/internal/recovery-events/",
                                  json={"device_id": device_id, "event": event},
                                  headers={"Authorization": f"Bearer {self.token}"}, timeout=15)
                if r.status_code >= 300:
                    logger.warning("recovery event -> %s %s", r.status_code, r.text[:200])
            except requests.RequestException as exc:
                logger.warning("recovery event post failed: %s", exc)
        self.outbound.submit(post)

    def _worker(self) -> None:
        conn = None
        while True:
            item = self.q.get()
            try:
                if conn is None or conn.closed:
                    conn = self._connect()
                with conn.cursor() as cursor:
                    self._handle(cursor, *item)
            except psycopg2.Error:
                logger.exception("ingestion DB error")
                conn = None
            except Exception:  # noqa: BLE001
                logger.exception("ingestion error")

    def _handle(self, cursor, device_id: str, payload: bytes, props: dict) -> None:
        try:
            body = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if props.get("type") == "event":
            self._forward_event(device_id, body)
            return
        replay = props.get("replay") == "1"
        now = datetime.now(timezone.utc)
        ts = body.get("ts")
        measured_at = (datetime.fromtimestamp(ts, tz=timezone.utc)
                       if replay and isinstance(ts, (int, float)) and ts > 1e9 else now)
        fw = body.get("fw") if isinstance(body.get("fw"), str) else None
        cursor.execute(
            """
            INSERT INTO devices_device (device_id, display_name, device_type, is_physical, ip_address,
                                        status, last_seen, firmware_version)
            VALUES (%s, %s, 'esp32', TRUE, '', 'online', %s, COALESCE(%s, ''))
            ON CONFLICT (device_id) DO UPDATE
                SET last_seen = EXCLUDED.last_seen,
                    status = 'online',
                    firmware_version = COALESCE(%s, devices_device.firmware_version)
            RETURNING id, desired_telemetry_interval_s, desired_heap_low_bytes, desired_edge_healing
            """,
            (device_id, device_id, now, fw, fw),
        )
        pk, interval, heap_low, edge = cursor.fetchone()
        rows = [(pk, measured_at, k, float(v)) for k, v in body.items()
                if k not in _NON_METRIC_KEYS and isinstance(v, (int, float))]
        if rows:
            cursor.executemany(
                'INSERT INTO devices_devicemetric (device_id, "timestamp", metric, value) VALUES (%s, %s, %s, %s)',
                rows,
            )
        self.detector.observe(device_id, body, DesiredConfig(interval, heap_low, edge), replay)

    def _sweeper(self) -> None:
        conn = None
        while True:
            try:
                if conn is None or conn.closed:
                    conn = self._connect()
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT device_id, EXTRACT(EPOCH FROM (now() - last_seen))
                        FROM devices_device
                        WHERE last_seen > now() - interval '1 hour'
                          AND (maintenance_until IS NULL OR maintenance_until < now())
                        """
                    )
                    self.detector.sweep({d: float(age) for d, age in cursor.fetchall()})
            except psycopg2.Error:
                logger.exception("staleness sweep failed")
                conn = None
            time.sleep(SWEEP_INTERVAL_SECONDS)
