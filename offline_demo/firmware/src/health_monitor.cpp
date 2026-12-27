#include "health_monitor.h"

#include <Arduino.h>

#include "app_state.h"
#include "connectivity.h"
#include "device_config.h"
#include "offline_buffer.h"

namespace {

hm::HeapTrend s_trend;
hm::RateBaseline s_rate;
uint32_t s_lastRate = 0;

// Latest snapshot, read by the app task for telemetry.
volatile int s_health = 100, s_hMem = 100, s_hMsg = 100, s_hLink = 0, s_hLive = 100;
volatile float s_slope = 0, s_eta = -1, s_leakScore = 0, s_rateZ = 0;
volatile bool s_ready = false;

float heapLow() {
    const uint32_t low = cfg::running().heapLowBytes;
    return low > 0 ? (float)low : (float)cfg::desired().heapLowBytes;
}

}  // namespace

namespace monitor {

void sample(uint32_t appMsgsLastSecond) {
    s_lastRate = appMsgsLastSecond;
    s_trend.update((float)ESP.getFreeHeap());
    s_rate.update((float)appMsgsLastSecond);

    hm::HealthInputs in;
    in.freeHeap = (float)ESP.getFreeHeap();
    in.heapLow = heapLow();
    in.leakScore = s_trend.score();
    in.rateZ = s_rate.z();
    in.online = conn::online();
    in.rssi = (float)g_stats.rssi;
    in.heartbeatAgeMs = (float)(millis() - g_stats.lastHeartbeatMs);
    in.heartbeatStaleMs = (float)HEARTBEAT_STALE_MS;
    in.configInSync = cfg::inSync();
    in.buffered = (float)buffer::count();
    const hm::Health h = hm::healthScore(in);

    s_health = h.overall;
    s_hMem = h.memory;
    s_hMsg = h.messaging;
    s_hLink = h.link;
    s_hLive = h.liveness;
    s_slope = s_trend.slope();
    s_eta = s_trend.etaSeconds(in.heapLow);
    s_leakScore = s_trend.score();
    s_rateZ = s_rate.z();
    s_ready = true;
}

bool heapTrendAlarm() { return s_trend.alarm(); }

void resetHeapTrend() { s_trend.reset(); }

hm::Features features(hm::Trigger trigger) {
    hm::Features f;
    f.trigger = trigger;
    f.freeHeap = (float)ESP.getFreeHeap();
    f.heapLow = heapLow();
    f.maxAlloc = (float)ESP.getMaxAllocHeap();
    f.heapSlope = s_trend.slope();
    f.leakScore = s_trend.score();
    f.etaS = s_trend.etaSeconds(f.heapLow);
    f.rate = (float)s_lastRate;
    f.rateMean = s_rate.mean();
    f.rateZ = s_rate.z();
    f.heartbeatAgeMs = (float)(millis() - g_stats.lastHeartbeatMs);
    f.heartbeatStaleMs = (float)HEARTBEAT_STALE_MS;
    f.configInSync = cfg::inSync();
    return f;
}

void fillTelemetry(JsonDocument& doc) {
    if (!s_ready) {
        return;
    }
    doc["health"] = s_health;
    doc["h_mem"] = s_hMem;
    doc["h_msg"] = s_hMsg;
    doc["h_link"] = s_hLink;
    doc["h_live"] = s_hLive;
    doc["heap_slope"] = (int)lroundf(s_slope);
    doc["heap_eta_s"] = (int)lroundf(s_eta);
    doc["leak_score"] = roundf(s_leakScore * 100) / 100;
    doc["rate_z"] = roundf(s_rateZ * 10) / 10;
}

}  // namespace monitor
