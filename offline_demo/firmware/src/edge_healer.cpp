#include "edge_healer.h"

#include <ArduinoJson.h>
#include <Preferences.h>
#include <WiFi.h>

#include "app_component.h"
#include "app_state.h"
#include "connectivity.h"
#include "device_config.h"
#include "health_monitor.h"

namespace {

struct Healing {
    bool active = false;
    const char* signal = "";
    const char* action = "";
    double detectedAt = 0;
    double remediatedAt = 0;
    uint32_t deadlineMs = 0;
    bool (*verify)() = nullptr;
    hm::Diagnosis diagnosis;
};

Healing s_healing;
uint32_t s_lastCheckMs = 0;
uint32_t s_heapLowCount = 0;
uint32_t s_floodCount = 0;
uint32_t s_lastEnqueued = 0;
uint32_t s_lastRate = 0;
uint32_t s_heapAtDetect = 0;
bool s_bootEventPending = false;

bool verifyHeartbeat() { return app::heartbeatFresh(); }
bool verifyFloodStopped() { return s_lastRate <= EDGE_FLOOD_RATE_LIMIT; }
bool verifyConfig() { return cfg::inSync(); }
// Leak healed: heap is back above the threshold and has actually gone up
// since detection (the leaked memory was freed, not just "not lower yet").
bool verifyHeapRecovered() {
    const uint32_t heap = ESP.getFreeHeap();
    return heap >= cfg::desired().heapLowBytes && heap >= s_heapAtDetect + LEAK_RECOVERED_MARGIN_BYTES;
}

bool (*verifierFor(const char* cause))() {
    if (strcmp(cause, "app_task_hung") == 0) return verifyHeartbeat;
    if (strcmp(cause, "runaway_producer") == 0) return verifyFloodStopped;
    if (strcmp(cause, "config_corruption") == 0) return verifyConfig;
    return verifyHeapRecovered;  // memory_leak
}

void diagnosisJson(const hm::Diagnosis& d, JsonObject out) {
    out["cause"] = d.cause;
    out["conf"] = roundf(d.confidence * 100) / 100;
    if (d.altCause[0]) {
        out["alt"] = d.altCause;
        out["alt_conf"] = roundf(d.altConfidence * 100) / 100;
    }
    JsonArray ev = out["ev"].to<JsonArray>();
    for (int i = 0; i < d.nEvidence; i++) {
        ev.add(d.evidence[i]);
    }
}

// Detection -> diagnosis -> action. The detector that fired only says
// *something* is wrong; the diagnosis ranks the possible root causes from
// all the evidence and the winner picks the fix and how to verify it.
void heal(const char* signal, hm::Trigger trigger) {
    const hm::Diagnosis d = hm::diagnose(monitor::features(trigger));
    LOGI("edge: %s detected -> diagnosis %s (%.0f%%) -> %s", signal, d.cause, d.confidence * 100,
         hm::actionName(d.action));
    for (int i = 0; i < d.nEvidence; i++) {
        LOGI("edge:   - %s", d.evidence[i]);
    }
    const double detectedAt = nowEpoch();
    s_heapAtDetect = ESP.getFreeHeap();
    g_stats.edgeHeals++;

    if (d.action == hm::Action::Reboot) {
        // Fragmentation: only a fresh heap fixes it. Reported after boot.
        edge::storeBootEvent(signal, "reboot", detectedAt, d.cause, d.confidence);
        conn::noteIntentionalDisconnect();
        scheduleReboot(200, "edge: diagnosed heap fragmentation");
        return;
    }

    s_healing.active = true;
    s_healing.signal = signal;
    s_healing.action = hm::actionName(d.action);
    s_healing.detectedAt = detectedAt;
    s_healing.diagnosis = d;
    if (d.action == hm::Action::ReapplyConfig) {
        cfg::applyDesired();
    } else {
        app::restart();
    }
    s_healing.remediatedAt = nowEpoch();
    s_healing.deadlineMs = millis() + EDGE_VERIFY_TIMEOUT_MS;
    s_healing.verify = verifierFor(d.cause);
}

void serviceHealing(uint32_t now) {
    if (s_healing.verify()) {
        LOGI("edge: %s healed", s_healing.signal);
        JsonDocument diag;
        diagnosisJson(s_healing.diagnosis, diag.to<JsonObject>());
        edge::emitRecovery(s_healing.signal, "edge", s_healing.action, s_healing.detectedAt,
                           s_healing.remediatedAt, nowEpoch(), 0, diag.as<JsonObjectConst>());
        s_healing.active = false;
        monitor::resetHeapTrend();
    } else if ((int32_t)(now - s_healing.deadlineMs) >= 0) {
        LOGI("edge: %s not healed by %s, escalating to reboot", s_healing.signal, s_healing.action);
        edge::storeBootEvent(s_healing.signal, "reboot", s_healing.detectedAt, s_healing.diagnosis.cause,
                             s_healing.diagnosis.confidence);
        conn::noteIntentionalDisconnect();
        scheduleReboot(200, "edge escalation");
        s_healing.active = false;
    }
}

void flushBootEvent() {
    if (!s_bootEventPending || !conn::online() || g_stats.telemetryPublished == 0) {
        return;
    }
    Preferences prefs;
    prefs.begin("edge", false);
    const String signal = prefs.getString("sig", "");
    const String action = prefs.getString("act", "");
    const double detectedAt = prefs.getDouble("det", 0);
    const double remediatedAt = prefs.getDouble("rem", 0);
    const String cause = prefs.getString("dc", "");
    const float conf = prefs.getFloat("dp", 0);
    prefs.clear();
    prefs.end();
    s_bootEventPending = false;
    if (!signal.isEmpty()) {
        JsonDocument diag;
        if (!cause.isEmpty()) {
            diag["cause"] = cause;
            diag["conf"] = roundf(conf * 100) / 100;
            diag["ev"].add("restart did not fix it: rebooted");
        }
        edge::emitRecovery(signal.c_str(), "edge", action.c_str(), detectedAt, remediatedAt, nowEpoch(), 0,
                           diag.as<JsonObjectConst>());
    }
}

}  // namespace

namespace edge {

void begin() {
    Preferences prefs;
    prefs.begin("edge", true);
    s_bootEventPending = prefs.isKey("sig");
    prefs.end();
}

void loop() {
    flushBootEvent();

    const uint32_t now = millis();
    if (now - s_lastCheckMs < EDGE_CHECK_INTERVAL_MS) {
        return;
    }
    s_lastCheckMs = now;

    const uint32_t enqueued = g_stats.appEnqueued;
    s_lastRate = enqueued - s_lastEnqueued;
    s_lastEnqueued = enqueued;
    if (WiFi.status() == WL_CONNECTED) {
        g_stats.rssi = WiFi.RSSI();
    }
    // The health model always runs, so the score and forecast are in
    // telemetry even with edge healing off (the cloud-only baseline).
    monitor::sample(s_lastRate);

    if (s_healing.active) {
        serviceHealing(now);
        return;
    }
    if (!cfg::running().edgeHealing) {
        s_heapLowCount = 0;
        s_floodCount = 0;
        return;
    }

    if (!cfg::inSync()) {
        heal("config_drift", hm::Trigger::ConfigDrift);
        return;
    }
    if (!app::heartbeatFresh()) {
        heal("heartbeat_lost", hm::Trigger::HeartbeatLost);
        return;
    }

    const uint32_t heapLow = cfg::running().heapLowBytes;
    if (heapLow > 0 && ESP.getFreeHeap() < heapLow) {
        if (++s_heapLowCount >= HEAP_LOW_CONSECUTIVE) {
            s_heapLowCount = 0;
            heal("heap_low", hm::Trigger::HeapLow);
            return;
        }
    } else {
        s_heapLowCount = 0;
    }

    // Early warning: heap still above the threshold but steadily falling.
    if (cfg::running().anomalyDetection && monitor::heapTrendAlarm()) {
        heal("heap_trend", hm::Trigger::HeapTrend);
        return;
    }

    if (s_lastRate > EDGE_FLOOD_RATE_LIMIT) {
        if (++s_floodCount >= FLOOD_CONSECUTIVE) {
            s_floodCount = 0;
            heal("message_flood", hm::Trigger::MessageFlood);
            return;
        }
    } else {
        s_floodCount = 0;
    }
}

bool busy() { return s_healing.active; }

void emitRecovery(const char* signal, const char* healer, const char* action, double detectedAt,
                  double remediatedAt, double verifiedAt, uint32_t droppedDuring, JsonObjectConst diagnosis) {
    JsonDocument doc;
    doc["event"] = "recovered";
    doc["signal"] = signal;
    doc["healer"] = healer;
    doc["action"] = action;
    doc["detected_at"] = detectedAt;
    doc["remediated_at"] = remediatedAt;
    doc["verified_at"] = verifiedAt;
    doc["dropped_during"] = droppedDuring;
    doc["fw"] = FW_VERSION;
    if (!diagnosis.isNull() && diagnosis.size() > 0) {
        doc["diag"] = diagnosis;
    }
    char body[OUT_MSG_MAX];
    if (measureJson(doc) >= sizeof(body)) {
        doc["diag"].remove("ev");  // keep the event; the evidence is the part we can lose
    }
    serializeJson(doc, body, sizeof(body));
    if (!enqueueOut(MsgKind::Event, body)) {
        g_stats.dropped++;
    }
}

void storeBootEvent(const char* signal, const char* action, double detectedAt, const char* cause,
                    float confidence) {
    Preferences prefs;
    prefs.begin("edge", false);
    prefs.putString("dc", cause ? cause : "");
    prefs.putFloat("dp", confidence);
    prefs.putString("sig", signal);
    prefs.putString("act", action);
    prefs.putDouble("det", detectedAt);
    prefs.putDouble("rem", nowEpoch());
    prefs.end();
}

}  // namespace edge
