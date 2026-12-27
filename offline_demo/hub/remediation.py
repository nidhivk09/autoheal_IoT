"""
Offline replacement for the Azure Function pair remediation_dispatcher +
remediation_worker: validates a job, queues it, and runs the unchanged
escalation ladder (cloud/functions/shared_code/remediation_logic.py) on a
worker thread. The ladder talks to devices through device_client.py, which
calls the hub's IoT Hub-compatible REST API, and to Django through
django_api.py, exactly as in Azure.
"""
from __future__ import annotations

import collections
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger("remediation")

REQUIRED_FIELDS = {"detection": ("device_id", "signal"), "approval": ("incident_id", "action")}


class Remediation:
    def __init__(self):
        from shared_code.remediation_logic import handle_job  # cloud/functions on sys.path

        self._handle_job = handle_job
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ladder")
        self.history: collections.deque = collections.deque(maxlen=50)

    def dispatch(self, payload: dict) -> bool:
        kind = payload.get("kind")
        required = REQUIRED_FIELDS.get(kind)
        if required is None or any(not payload.get(f) for f in required):
            logger.warning("rejected remediation request: %s", payload)
            return False
        logger.info("queued %s job: %s", kind, payload)
        self.pool.submit(self._run, payload)
        return True

    def _run(self, job: dict) -> None:
        started = time.time()
        try:
            result = self._handle_job(job)
        except Exception:  # noqa: BLE001 - same policy as the Function: log and drop
            logger.exception("remediation job failed: %s", job)
            result = {"error": "exception (see hub log)"}
        logger.info("remediation job %s -> %s", job.get("kind"), json.dumps(result, default=str))
        self.history.appendleft((started, job, result))
