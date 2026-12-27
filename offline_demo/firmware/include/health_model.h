#pragma once
// On-device health model: early anomaly detection, a health score and
// root-cause diagnosis. Pure C++ with no Arduino dependency, so the same code
// runs on the ESP32 and in the host-side simulation
// (firmware/test/sim_health_model.cpp).
//
//   HeapTrend      catches a leak while free heap is still far above the
//                  fixed threshold: a CUSUM test on the drop below a learned
//                  baseline, confirmed by a "still falling" slope check that
//                  must hold for several seconds, so a one-off level shift
//                  (TLS session buffers, a reconnect) is absorbed into the
//                  baseline instead of raising an alarm. Abrupt collapses
//                  are left to the fixed threshold, which runs alongside.
//   RateBaseline   learned mean/variance of the app's message rate -> z-score
//   healthScore    0-100 from four sub-scores (memory, messaging, link,
//                  liveness): half their mean, half the weakest one
//   diagnose       ranks root-cause hypotheses from the evidence before the
//                  edge healer acts, and picks the action from the winner
//   diagnoseLink   the same for a lost connection, from WiFi disconnect
//                  reason codes, RSSI and whether only MQTT is failing
//
// All samples are taken once a second (EDGE_CHECK_INTERVAL_MS).

#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

namespace hm {

inline float clampf(float v, float lo, float hi) { return v < lo ? lo : (v > hi ? hi : v); }

// ---------------------------------------------------------------- heap trend

struct HeapTrendParams {
    float allowance;       // bytes below baseline tolerated as normal noise
    float alarmArea;       // CUSUM alarm level, byte-seconds of excess drop
    float minSlope;        // bytes/s; at least this steep a fall counts as a trend
    float baselineAlpha;   // re-baselining speed while the heap is flat
    int recentWindow;      // seconds; the fall must still be visible this recently
    int confirmSeconds;    // the alarm condition must hold this long in a row
    HeapTrendParams()
        : allowance(6144.0f), alarmArea(40960.0f), minSlope(-250.0f), baselineAlpha(0.05f),
          recentWindow(6), confirmSeconds(12) {}
};

class HeapTrend {
public:
    static const int WINDOW = 20;  // seconds of history for the slope fit
    static const int MEDIAN = 5;   // noise filter: median of the last 5 raw samples

    explicit HeapTrend(const HeapTrendParams& p = HeapTrendParams()) : p_(p) { reset(); }

    void reset() {
        init_ = false;
        smooth_ = baseline_ = 0;
        cusum_ = 0;
        n_ = 0;
        head_ = 0;
        nRaw_ = 0;
        slope_ = slopeRecent_ = 0;
        streak_ = 0;
        flatStreak_ = 0;
    }

    void update(float heap) {
        if (!init_) {
            smooth_ = baseline_ = heap;
            init_ = true;
        }
        // A median (not an EWMA) removes the short dips around each publish
        // but keeps a level shift sharp, so it can't masquerade as a slow fall.
        raw_[nRaw_ % MEDIAN] = heap;
        nRaw_++;
        smooth_ = median();
        buf_[head_] = smooth_;
        head_ = (head_ + 1) % WINDOW;
        if (n_ < WINDOW) {
            n_++;
        }
        slope_ = fitSlope(n_);
        slopeRecent_ = fitSlope(n_ < p_.recentWindow ? n_ : p_.recentWindow);

        // CUSUM on the drop below baseline, beyond the noise allowance.
        const float excess = (baseline_ - smooth_) - p_.allowance;
        cusum_ = cusum_ + excess;
        if (cusum_ < 0) {
            cusum_ = 0;
        }
        // Saturate: past twice the alarm level more evidence adds nothing,
        // and an unbounded sum would take minutes to unwind after a step.
        if (cusum_ > 2 * p_.alarmArea) {
            cusum_ = 2 * p_.alarmArea;
        }

        if (smooth_ > baseline_) {
            // Heap went up (freed memory, a restart): follow quickly.
            baseline_ += 0.2f * (smooth_ - baseline_);
        } else if (flat()) {
            // A drop that stopped falling is the new normal: re-baseline and
            // let the evidence for a leak decay.
            baseline_ += p_.baselineAlpha * (smooth_ - baseline_);
            cusum_ *= 0.9f;
        }
        // Settled: even the 20 s slope is flat, for several seconds in a row.
        // That was a level shift, not a leak: re-anchor outright.
        flatStreak_ = (ready() && slope_ > p_.minSlope * 0.5f) ? flatStreak_ + 1 : 0;
        if (flatStreak_ >= p_.recentWindow && cusum_ > 0) {
            baseline_ = smooth_;
            cusum_ = 0;
        }
        // While still falling the baseline is frozen, so a leak can't hide
        // by dragging the baseline down with it.

        // A leak keeps falling; a level shift stops within a few seconds.
        // Requiring the condition to persist is what tells them apart.
        streak_ = (ready() && cusum_ >= p_.alarmArea && falling()) ? streak_ + 1 : 0;
    }

    bool ready() const { return n_ >= WINDOW; }
    bool falling() const { return slope_ <= p_.minSlope && slopeRecent_ <= p_.minSlope; }
    // Not (or no longer) falling: slower than half the trend slope, or rising.
    bool flat() const { return n_ >= p_.recentWindow && slopeRecent_ > p_.minSlope * 0.5f; }
    bool alarm() const { return streak_ >= p_.confirmSeconds; }

    // 0..1, how close the CUSUM is to raising the alarm.
    float score() const { return clampf(cusum_ / p_.alarmArea, 0, 1); }
    float slope() const { return slope_; }
    float smoothed() const { return smooth_; }
    float baseline() const { return baseline_; }
    float cusum() const { return cusum_; }

    // Seconds until the heap reaches `floor` at the current rate, or -1 if
    // it isn't falling.
    float etaSeconds(float floor) const {
        if (!ready() || slope_ > p_.minSlope) {
            return -1;
        }
        const float eta = (smooth_ - floor) / -slope_;
        return eta < 0 ? 0 : eta;
    }

private:
    float median() const {
        const int k = nRaw_ < MEDIAN ? nRaw_ : MEDIAN;
        float v[MEDIAN];
        for (int i = 0; i < k; i++) {
            v[i] = raw_[i];
        }
        for (int i = 1; i < k; i++) {  // insertion sort, k <= 5
            const float x = v[i];
            int j = i - 1;
            while (j >= 0 && v[j] > x) {
                v[j + 1] = v[j];
                j--;
            }
            v[j + 1] = x;
        }
        return v[k / 2];
    }

    // Least-squares slope (bytes/s) over the last k samples.
    float fitSlope(int k) const {
        if (k < 3) {
            return 0;
        }
        float sx = 0, sy = 0, sxx = 0, sxy = 0;
        for (int i = 0; i < k; i++) {
            const int idx = (head_ - k + i + WINDOW) % WINDOW;
            const float x = (float)i, y = buf_[idx];
            sx += x;
            sy += y;
            sxx += x * x;
            sxy += x * y;
        }
        const float den = k * sxx - sx * sx;
        return den == 0 ? 0 : (k * sxy - sx * sy) / den;
    }

    HeapTrendParams p_;
    bool init_;
    float smooth_, baseline_, cusum_;
    float buf_[WINDOW];
    float raw_[MEDIAN];
    int nRaw_;
    int n_, head_;
    float slope_, slopeRecent_;
    int streak_;
    int flatStreak_;
};

// ------------------------------------------------------------- message rate

class RateBaseline {
public:
    RateBaseline() : mean_(0), var_(0), n_(0), z_(0) {}

    void update(float rate) {
        if (n_ == 0) {
            mean_ = rate;
        }
        const float sd = sqrtf(var_) + 0.5f;  // floor: the normal rate is ~0.2/s
        z_ = (rate - mean_) / sd;
        // Learn only from normal-looking samples so a flood can't become the baseline.
        if (n_ < 30 || z_ < 4) {
            const float a = n_ < 30 ? 1.0f / (n_ + 1) : 0.05f;
            const float d = rate - mean_;
            mean_ += a * d;
            var_ = (1 - a) * (var_ + a * d * d);
        }
        if (n_ < 1000) {
            n_++;
        }
    }

    float mean() const { return mean_; }
    float z() const { return z_; }

private:
    float mean_, var_;
    int n_;
    float z_;
};

// ------------------------------------------------------------- health score

struct HealthInputs {
    float freeHeap, heapLow, leakScore;
    float rateZ;
    bool online;
    float rssi;
    float heartbeatAgeMs, heartbeatStaleMs;
    bool configInSync;
    float buffered;
};

struct Health {
    int memory, messaging, link, liveness, overall;
};

inline Health healthScore(const HealthInputs& in) {
    Health h;
    const float thr = in.heapLow > 0 ? in.heapLow : 70000.0f;
    const float headroom = clampf((in.freeHeap - thr) / thr, 0, 1);
    h.memory = (int)lroundf(100 * headroom * (1 - 0.6f * in.leakScore));

    float msg = 100 - clampf((in.rateZ - 3) * 6, 0, 100);
    msg -= clampf(in.buffered * 2, 0, 40);
    h.messaging = (int)lroundf(clampf(msg, 0, 100));

    h.link = in.online ? (int)lroundf(clampf((in.rssi + 90) / 30, 0, 1) * 100) : 0;
    if (in.online && h.link < 10) {
        h.link = 10;  // connected, however weakly
    }

    float live = 100 * (1 - clampf(in.heartbeatAgeMs / in.heartbeatStaleMs, 0, 1));
    if (!in.configInSync) {
        live *= 0.5f;
    }
    h.liveness = (int)lroundf(live);

    const int lo = h.memory < h.messaging ? h.memory : h.messaging;
    const int lo2 = h.link < h.liveness ? h.link : h.liveness;
    const int worst = lo < lo2 ? lo : lo2;
    const float mean = (h.memory + h.messaging + h.link + h.liveness) / 4.0f;
    h.overall = (int)lroundf(0.5f * mean + 0.5f * worst);
    return h;
}

// ---------------------------------------------------------------- diagnosis

// What made the edge healer look: the detector that fired.
enum class Trigger : uint8_t { ConfigDrift, HeartbeatLost, HeapLow, HeapTrend, MessageFlood };

enum class Action : uint8_t { RestartApp, ReapplyConfig, Reboot };

inline const char* actionName(Action a) {
    switch (a) {
        case Action::RestartApp: return "restart_app";
        case Action::ReapplyConfig: return "reapply_desired_config";
        case Action::Reboot: return "reboot";
    }
    return "restart_app";
}

struct Features {
    Trigger trigger;
    float freeHeap, heapLow, maxAlloc;
    float heapSlope, leakScore, etaS;
    float rate, rateMean, rateZ;
    float heartbeatAgeMs, heartbeatStaleMs;
    bool configInSync;
};

static const int DIAG_EVIDENCE = 3;
static const int DIAG_TEXT = 56;

struct Diagnosis {
    const char* cause;
    Action action;
    float confidence;  // 0..1, share of the evidence behind the top cause
    const char* altCause;
    float altConfidence;
    char evidence[DIAG_EVIDENCE][DIAG_TEXT];
    int nEvidence;
};

namespace detail {
struct Hypothesis {
    const char* cause;
    Action action;
    float score;
};

inline void addEvidence(Diagnosis& d, const char* text) {
    if (d.nEvidence < DIAG_EVIDENCE) {
        strncpy(d.evidence[d.nEvidence], text, DIAG_TEXT - 1);
        d.evidence[d.nEvidence][DIAG_TEXT - 1] = '\0';
        d.nEvidence++;
    }
}
}  // namespace detail

// Each hypothesis collects weighted evidence; the best-supported one picks
// the action. A small "unexplained" prior keeps confidence honest when the
// evidence is thin.
inline Diagnosis diagnose(const Features& f) {
    using detail::Hypothesis;
    enum { HUNG, LEAK, FLOOD, FRAG, DRIFT, N };
    Hypothesis h[N] = {
        {"app_task_hung", Action::RestartApp, 0},
        {"memory_leak", Action::RestartApp, 0},
        {"runaway_producer", Action::RestartApp, 0},
        {"heap_fragmentation", Action::Reboot, 0},
        {"config_corruption", Action::ReapplyConfig, 0},
    };
    const bool hbStale = f.heartbeatAgeMs >= f.heartbeatStaleMs;
    const bool heapFalling = f.heapSlope <= -250;
    const bool heapLow = f.heapLow > 0 && f.freeHeap < f.heapLow;
    const bool flood = f.rateZ >= 6;
    const float fragRatio = f.freeHeap > 0 ? f.maxAlloc / f.freeHeap : 1;

    if (hbStale) { h[HUNG].score += 3; }
    if (hbStale && f.rate < 0.05f) { h[HUNG].score += 1; }
    if (!heapFalling && !hbStale) { h[HUNG].score -= 0.5f; }

    if (heapFalling) { h[LEAK].score += 2; }
    if (f.leakScore >= 1) { h[LEAK].score += 1; }
    if (heapLow) { h[LEAK].score += 1; }
    if (!flood && (heapFalling || heapLow)) { h[LEAK].score += 1; }

    if (flood) { h[FLOOD].score += 3; }
    if (f.rate > 5) { h[FLOOD].score += 1; }

    if (!heapFalling && fragRatio < 0.25f) { h[FRAG].score += 2.5f; }
    if (heapLow && fragRatio < 0.25f) { h[FRAG].score += 0.5f; }

    if (!f.configInSync) { h[DRIFT].score += 4; }

    // The detector that fired is itself (weak) evidence.
    switch (f.trigger) {
        case Trigger::HeartbeatLost: h[HUNG].score += 1; break;
        case Trigger::HeapLow:
        case Trigger::HeapTrend: h[LEAK].score += 0.5f; break;
        case Trigger::MessageFlood: h[FLOOD].score += 1; break;
        case Trigger::ConfigDrift: h[DRIFT].score += 1; break;
    }

    float total = 0.5f;  // unexplained prior
    int best = 0, second = -1;
    for (int i = 0; i < N; i++) {
        if (h[i].score < 0) { h[i].score = 0; }
        total += h[i].score;
        if (h[i].score > h[best].score) { best = i; }
    }
    for (int i = 0; i < N; i++) {
        if (i != best && (second < 0 || h[i].score > h[second].score)) { second = i; }
    }

    Diagnosis d;
    d.cause = h[best].cause;
    d.action = h[best].action;
    d.confidence = h[best].score / total;
    d.altCause = h[second].score > 0 ? h[second].cause : "";
    d.altConfidence = h[second].score / total;
    d.nEvidence = 0;

    char line[DIAG_TEXT];
    switch (best) {
        case HUNG:
            snprintf(line, sizeof(line), "no heartbeat for %.1f s", f.heartbeatAgeMs / 1000);
            detail::addEvidence(d, line);
            snprintf(line, sizeof(line), "msg rate %.1f/s (expected %.1f/s)", f.rate, f.rateMean);
            detail::addEvidence(d, line);
            break;
        case LEAK:
            snprintf(line, sizeof(line), "heap falling %.2f KB/s", -f.heapSlope / 1024);
            detail::addEvidence(d, line);
            if (f.etaS >= 0) {
                snprintf(line, sizeof(line), "exhaustion forecast in %.0f s", f.etaS);
            } else {
                snprintf(line, sizeof(line), "free heap %.0f KB (limit %.0f KB)", f.freeHeap / 1024,
                         f.heapLow / 1024);
            }
            detail::addEvidence(d, line);
            snprintf(line, sizeof(line), "msg rate normal (z=%.1f), not a flood", f.rateZ);
            detail::addEvidence(d, line);
            break;
        case FLOOD:
            snprintf(line, sizeof(line), "msg rate %.0f/s vs normal %.1f/s", f.rate, f.rateMean);
            detail::addEvidence(d, line);
            snprintf(line, sizeof(line), "rate z-score %.0f", f.rateZ);
            detail::addEvidence(d, line);
            break;
        case FRAG:
            snprintf(line, sizeof(line), "largest block %.0f%% of free heap", fragRatio * 100);
            detail::addEvidence(d, line);
            detail::addEvidence(d, "free heap stable: fragmented, not leaking");
            break;
        case DRIFT:
            detail::addEvidence(d, "running config differs from desired");
            break;
    }
    if (hbStale && best != HUNG) {
        detail::addEvidence(d, "app heartbeat also stale");
    }
    return d;
}

// ----------------------------------------------------------- link diagnosis

struct LinkFeatures {
    uint32_t reasonNoAp;      // 201 NO_AP_FOUND
    uint32_t reasonAuth;      // 2, 15, 202, 203, 204: rejected / handshake failed
    uint32_t reasonBeacon;    // 200 BEACON_TIMEOUT
    uint32_t reasonOther;
    float rssiBeforeLoss;     // dBm, 0 if unknown
    bool wifiUpMqttDown;      // WiFi associated but the broker was unreachable
    uint32_t driverResets;
};

struct LinkDiagnosis {
    const char* cause;
    const char* action;
    float confidence;
    char evidence[DIAG_EVIDENCE][DIAG_TEXT];
    int nEvidence;
};

// Reason codes are ESP-IDF wifi_err_reason_t values.
inline LinkDiagnosis diagnoseLink(const LinkFeatures& f) {
    LinkDiagnosis d;
    d.nEvidence = 0;
    const float total = 0.5f + f.reasonNoAp + f.reasonAuth + f.reasonBeacon + f.reasonOther +
                        (f.wifiUpMqttDown ? 3 : 0);
    char line[DIAG_TEXT];
    Diagnosis tmp;  // reuse the evidence helper
    tmp.nEvidence = 0;

    if (f.wifiUpMqttDown && f.reasonNoAp + f.reasonAuth + f.reasonBeacon == 0) {
        d.cause = "broker_unreachable";
        d.action = "mqtt_reconnect";
        d.confidence = 3 / total;
        detail::addEvidence(tmp, "WiFi associated, MQTT/TLS connect failing");
    } else if (f.reasonAuth > 0 && f.reasonAuth >= f.reasonNoAp) {
        d.cause = "auth_rejected";
        d.action = "reconnect_backoff";
        d.confidence = f.reasonAuth / total;
        snprintf(line, sizeof(line), "%lu auth/handshake rejections", (unsigned long)f.reasonAuth);
        detail::addEvidence(tmp, line);
    } else if (f.reasonNoAp > 0 && f.reasonNoAp >= f.reasonBeacon) {
        d.cause = "ap_unreachable";
        d.action = "reconnect_backoff";
        d.confidence = f.reasonNoAp / total;
        snprintf(line, sizeof(line), "AP not found on %lu scans", (unsigned long)f.reasonNoAp);
        detail::addEvidence(tmp, line);
        detail::addEvidence(tmp, "radio reset skipped: nothing to reconnect to");
    } else if (f.reasonBeacon > 0 || (f.rssiBeforeLoss < -85 && f.rssiBeforeLoss != 0)) {
        d.cause = "weak_signal";
        d.action = "radio_reset";
        d.confidence = (f.reasonBeacon + 1.0f) / (total + 1.0f);
        snprintf(line, sizeof(line), "%lu beacon timeouts", (unsigned long)f.reasonBeacon);
        detail::addEvidence(tmp, line);
    } else {
        d.cause = "link_dropped";
        d.action = "reconnect_backoff";
        d.confidence = 0.3f;
        detail::addEvidence(tmp, "no distinguishing disconnect reason");
    }
    if (f.rssiBeforeLoss != 0) {
        snprintf(line, sizeof(line), "RSSI before loss %.0f dBm", f.rssiBeforeLoss);
        detail::addEvidence(tmp, line);
    }
    if (f.driverResets > 0) {
        snprintf(line, sizeof(line), "%lu radio reset(s)", (unsigned long)f.driverResets);
        detail::addEvidence(tmp, line);
    }
    d.confidence = clampf(d.confidence, 0, 1);
    for (int i = 0; i < tmp.nEvidence; i++) {
        memcpy(d.evidence[i], tmp.evidence[i], DIAG_TEXT);
    }
    d.nEvidence = tmp.nEvidence;
    return d;
}

}  // namespace hm
