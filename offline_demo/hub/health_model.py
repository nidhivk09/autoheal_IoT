"""
Python port of firmware/include/health_model.h, used by the simulated ESP32s
so they run the same early-detection, health-score and diagnosis logic as
the real firmware. Kept line-for-line close to the C++ so the two can be
compared; see the header for the reasoning behind each rule.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field


def clampf(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else (hi if v > hi else v)


# ---------------------------------------------------------------- heap trend

@dataclass
class HeapTrendParams:
    allowance: float = 6144.0
    alarm_area: float = 40960.0
    min_slope: float = -250.0
    baseline_alpha: float = 0.05
    recent_window: int = 6
    confirm_seconds: int = 12


class HeapTrend:
    WINDOW = 20
    MEDIAN = 5

    def __init__(self, p: HeapTrendParams | None = None):
        self.p = p or HeapTrendParams()
        self.reset()

    def reset(self) -> None:
        self.init = False
        self.smooth = self.baseline = 0.0
        self.cusum = 0.0
        self.n = 0
        self.head = 0
        self.n_raw = 0
        self.raw = [0.0] * self.MEDIAN
        self.buf = [0.0] * self.WINDOW
        self.slope_ = self.slope_recent = 0.0
        self.streak = 0
        self.flat_streak = 0

    def update(self, heap: float) -> None:
        p = self.p
        if not self.init:
            self.smooth = self.baseline = heap
            self.init = True
        self.raw[self.n_raw % self.MEDIAN] = heap
        self.n_raw += 1
        self.smooth = self._median()
        self.buf[self.head] = self.smooth
        self.head = (self.head + 1) % self.WINDOW
        if self.n < self.WINDOW:
            self.n += 1
        self.slope_ = self._fit_slope(self.n)
        self.slope_recent = self._fit_slope(min(self.n, p.recent_window))

        excess = (self.baseline - self.smooth) - p.allowance
        self.cusum = max(0.0, self.cusum + excess)
        self.cusum = min(self.cusum, 2 * p.alarm_area)

        if self.smooth > self.baseline:
            self.baseline += 0.2 * (self.smooth - self.baseline)
        elif self.flat():
            self.baseline += p.baseline_alpha * (self.smooth - self.baseline)
            self.cusum *= 0.9
        self.flat_streak = self.flat_streak + 1 if (self.ready() and self.slope_ > p.min_slope * 0.5) else 0
        if self.flat_streak >= p.recent_window and self.cusum > 0:
            self.baseline = self.smooth
            self.cusum = 0.0
        self.streak = self.streak + 1 if (self.ready() and self.cusum >= p.alarm_area and self.falling()) else 0

    def ready(self) -> bool:
        return self.n >= self.WINDOW

    def falling(self) -> bool:
        return self.slope_ <= self.p.min_slope and self.slope_recent <= self.p.min_slope

    def flat(self) -> bool:
        return self.n >= self.p.recent_window and self.slope_recent > self.p.min_slope * 0.5

    def alarm(self) -> bool:
        return self.streak >= self.p.confirm_seconds

    def score(self) -> float:
        return clampf(self.cusum / self.p.alarm_area, 0, 1)

    def slope(self) -> float:
        return self.slope_

    def eta_seconds(self, floor: float) -> float:
        if not self.ready() or self.slope_ > self.p.min_slope:
            return -1
        return max(0.0, (self.smooth - floor) / -self.slope_)

    def _median(self) -> float:
        k = min(self.n_raw, self.MEDIAN)
        v = sorted(self.raw[:k])
        return v[k // 2]

    def _fit_slope(self, k: int) -> float:
        if k < 3:
            return 0.0
        sx = sy = sxx = sxy = 0.0
        for i in range(k):
            idx = (self.head - k + i + self.WINDOW) % self.WINDOW
            x, y = float(i), self.buf[idx]
            sx += x
            sy += y
            sxx += x * x
            sxy += x * y
        den = k * sxx - sx * sx
        return 0.0 if den == 0 else (k * sxy - sx * sy) / den


# ------------------------------------------------------------- message rate

class RateBaseline:
    def __init__(self):
        self.mean = 0.0
        self.var = 0.0
        self.n = 0
        self.z = 0.0

    def update(self, rate: float) -> None:
        if self.n == 0:
            self.mean = rate
        sd = math.sqrt(self.var) + 0.5
        self.z = (rate - self.mean) / sd
        if self.n < 30 or self.z < 4:
            a = 1.0 / (self.n + 1) if self.n < 30 else 0.05
            d = rate - self.mean
            self.mean += a * d
            self.var = (1 - a) * (self.var + a * d * d)
        if self.n < 1000:
            self.n += 1


# ------------------------------------------------------------- health score

def health_score(free_heap, heap_low, leak_score, rate_z, online, rssi, heartbeat_age_ms,
                 heartbeat_stale_ms, config_in_sync, buffered) -> dict:
    thr = heap_low if heap_low > 0 else 70000.0
    headroom = clampf((free_heap - thr) / thr, 0, 1)
    memory = round(100 * headroom * (1 - 0.6 * leak_score))

    msg = 100 - clampf((rate_z - 3) * 6, 0, 100)
    msg -= clampf(buffered * 2, 0, 40)
    messaging = round(clampf(msg, 0, 100))

    link = round(clampf((rssi + 90) / 30, 0, 1) * 100) if online else 0
    if online and link < 10:
        link = 10

    live = 100 * (1 - clampf(heartbeat_age_ms / heartbeat_stale_ms, 0, 1))
    if not config_in_sync:
        live *= 0.5
    liveness = round(live)

    worst = min(memory, messaging, link, liveness)
    mean = (memory + messaging + link + liveness) / 4.0
    return {"memory": memory, "messaging": messaging, "link": link, "liveness": liveness,
            "overall": round(0.5 * mean + 0.5 * worst)}


# ---------------------------------------------------------------- diagnosis

ACTION_NAMES = {"restart": "restart_app", "reapply": "reapply_desired_config", "reboot": "reboot"}


@dataclass
class Features:
    trigger: str  # config_drift | heartbeat_lost | heap_low | heap_trend | message_flood
    free_heap: float
    heap_low: float
    max_alloc: float
    heap_slope: float
    leak_score: float
    eta_s: float
    rate: float
    rate_mean: float
    rate_z: float
    heartbeat_age_ms: float
    heartbeat_stale_ms: float
    config_in_sync: bool


@dataclass
class Diagnosis:
    cause: str
    action: str
    confidence: float
    alt_cause: str = ""
    alt_confidence: float = 0.0
    evidence: list = field(default_factory=list)

    def as_json(self) -> dict:
        out = {"cause": self.cause, "conf": round(self.confidence, 2)}
        if self.alt_cause:
            out["alt"] = self.alt_cause
            out["alt_conf"] = round(self.alt_confidence, 2)
        out["ev"] = self.evidence[:3]
        return out


def diagnose(f: Features) -> Diagnosis:
    names = ["app_task_hung", "memory_leak", "runaway_producer", "heap_fragmentation", "config_corruption"]
    actions = ["restart", "restart", "restart", "reboot", "reapply"]
    HUNG, LEAK, FLOOD, FRAG, DRIFT = range(5)
    score = [0.0] * 5
    hb_stale = f.heartbeat_age_ms >= f.heartbeat_stale_ms
    heap_falling = f.heap_slope <= -250
    heap_low = f.heap_low > 0 and f.free_heap < f.heap_low
    flood = f.rate_z >= 6
    frag_ratio = f.max_alloc / f.free_heap if f.free_heap > 0 else 1

    if hb_stale:
        score[HUNG] += 3
    if hb_stale and f.rate < 0.05:
        score[HUNG] += 1
    if not heap_falling and not hb_stale:
        score[HUNG] -= 0.5
    if heap_falling:
        score[LEAK] += 2
    if f.leak_score >= 1:
        score[LEAK] += 1
    if heap_low:
        score[LEAK] += 1
    if not flood and (heap_falling or heap_low):
        score[LEAK] += 1
    if flood:
        score[FLOOD] += 3
    if f.rate > 5:
        score[FLOOD] += 1
    if not heap_falling and frag_ratio < 0.25:
        score[FRAG] += 2.5
    if heap_low and frag_ratio < 0.25:
        score[FRAG] += 0.5
    if not f.config_in_sync:
        score[DRIFT] += 4
    if f.trigger == "heartbeat_lost":
        score[HUNG] += 1
    elif f.trigger in ("heap_low", "heap_trend"):
        score[LEAK] += 0.5
    elif f.trigger == "message_flood":
        score[FLOOD] += 1
    elif f.trigger == "config_drift":
        score[DRIFT] += 1

    score = [max(0.0, s) for s in score]
    total = 0.5 + sum(score)
    best = 0
    for i in range(5):
        if score[i] > score[best]:
            best = i
    second = -1
    for i in range(5):
        if i != best and (second < 0 or score[i] > score[second]):
            second = i

    d = Diagnosis(cause=names[best], action=ACTION_NAMES[actions[best]], confidence=score[best] / total,
                  alt_cause=names[second] if score[second] > 0 else "", alt_confidence=score[second] / total)
    ev = d.evidence
    if best == HUNG:
        ev.append(f"no heartbeat for {f.heartbeat_age_ms / 1000:.1f} s")
        ev.append(f"msg rate {f.rate:.1f}/s (expected {f.rate_mean:.1f}/s)")
    elif best == LEAK:
        ev.append(f"heap falling {-f.heap_slope / 1024:.2f} KB/s")
        if f.eta_s >= 0:
            ev.append(f"exhaustion forecast in {f.eta_s:.0f} s")
        else:
            ev.append(f"free heap {f.free_heap / 1024:.0f} KB (limit {f.heap_low / 1024:.0f} KB)")
        ev.append(f"msg rate normal (z={f.rate_z:.1f}), not a flood")
    elif best == FLOOD:
        ev.append(f"msg rate {f.rate:.0f}/s vs normal {f.rate_mean:.1f}/s")
        ev.append(f"rate z-score {f.rate_z:.0f}")
    elif best == FRAG:
        ev.append(f"largest block {frag_ratio * 100:.0f}% of free heap")
        ev.append("free heap stable: fragmented, not leaking")
    elif best == DRIFT:
        ev.append("running config differs from desired")
    if hb_stale and best != HUNG:
        ev.append("app heartbeat also stale")
    del ev[3:]
    return d


def diagnose_link(no_ap: int, auth: int, beacon: int, other: int, rssi_before: float,
                  wifi_up_mqtt_down: bool, driver_resets: int) -> Diagnosis:
    total = 0.5 + no_ap + auth + beacon + other + (3 if wifi_up_mqtt_down else 0)
    ev: list[str] = []
    if wifi_up_mqtt_down and no_ap + auth + beacon == 0:
        cause, action, conf = "broker_unreachable", "mqtt_reconnect", 3 / total
        ev.append("WiFi associated, MQTT/TLS connect failing")
    elif auth > 0 and auth >= no_ap:
        cause, action, conf = "auth_rejected", "reconnect_backoff", auth / total
        ev.append(f"{auth} auth/handshake rejections")
    elif no_ap > 0 and no_ap >= beacon:
        cause, action, conf = "ap_unreachable", "reconnect_backoff", no_ap / total
        ev.append(f"AP not found on {no_ap} scans")
        ev.append("radio reset skipped: nothing to reconnect to")
    elif beacon > 0 or (rssi_before < -85 and rssi_before != 0):
        cause, action, conf = "weak_signal", "radio_reset", (beacon + 1.0) / (total + 1.0)
        ev.append(f"{beacon} beacon timeouts")
    else:
        cause, action, conf = "link_dropped", "reconnect_backoff", 0.3
        ev.append("no distinguishing disconnect reason")
    if rssi_before != 0:
        ev.append(f"RSSI before loss {rssi_before:.0f} dBm")
    if driver_resets > 0:
        ev.append(f"{driver_resets} radio reset(s)")
    return Diagnosis(cause=cause, action=action, confidence=clampf(conf, 0, 1), evidence=ev[:3])
