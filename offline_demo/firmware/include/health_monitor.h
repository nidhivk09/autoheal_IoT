#pragma once
// Runs the on-device health model (health_model.h) against live readings.
// sample() is called once a second from the edge healer on the main loop;
// fillTelemetry() is called from the app task and only reads the latest
// snapshot (word-sized values, single writer).
//
// Telemetry fields added:
//   health            0-100 overall score
//   h_mem h_msg h_link h_live   sub-scores
//   heap_slope        bytes/s, negative = falling
//   heap_eta_s        forecast seconds until free heap reaches heap_low_bytes, -1 = not falling
//   leak_score        0-1, how close the trend detector is to raising the alarm
//   rate_z            message-rate z-score against the learned baseline

#include <ArduinoJson.h>

#include "health_model.h"

namespace monitor {
void sample(uint32_t appMsgsLastSecond);
bool heapTrendAlarm();
// After a heal the old trend is history: start learning again.
void resetHeapTrend();
hm::Features features(hm::Trigger trigger);
void fillTelemetry(JsonDocument& doc);
}  // namespace monitor
