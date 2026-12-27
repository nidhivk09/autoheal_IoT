#pragma once
// Tier-1 (on-device) self-healing. Runs once a second from the main loop
// when running config edge_healing is on:
//
//   detector (signal)                       fires when
//   config_drift                            running config != desired
//   heartbeat_lost                          app heartbeat stale (5s)
//   heap_low                                free heap < heap_low_bytes x3
//   heap_trend (if anomaly_detection)       heap steadily falling, still above
//                                           the threshold (health_model.h)
//   message_flood                           app sends > 5 msg/s for 3s
//
// A detector firing doesn't pick the fix. The healer first diagnoses
// (hm::diagnose): it ranks root causes from all the evidence (heap level
// and slope, message-rate z-score, heartbeat age, fragmentation, config)
// and the winner decides the action and how to verify it:
//
//   app_task_hung       restart app component   heartbeat resumes
//   memory_leak         restart app component   heap back up
//   runaway_producer    restart app component   rate normal
//   config_corruption   reapply desired config  configs match
//   heap_fragmentation  reboot                  reported after boot
//
// If verification fails within 5s the healer escalates to a reboot and
// reports the heal after coming back. The diagnosis (cause, confidence,
// runner-up, evidence) travels with the recovery event as "diag". Link loss and OTA self-test failures
// are handled in connectivity.cpp and ota.cpp but reported through here.
//
// Every heal becomes a "recovered" event (message property type=event) that
// the ingestion service forwards to Django to timestamp the incident.

#include <ArduinoJson.h>
#include <stdint.h>

namespace edge {
void begin();
void loop();
// True while a heal is waiting for verification.
bool busy();

void emitRecovery(const char* signal, const char* healer, const char* action, double detectedAt,
                  double remediatedAt, double verifiedAt, uint32_t droppedDuring,
                  JsonObjectConst diagnosis = JsonObjectConst());

// For heals that finish with a reboot: saved to NVS and emitted once the
// device is back online and sending telemetry.
void storeBootEvent(const char* signal, const char* action, double detectedAt, const char* cause = "",
                    float confidence = 0);
}  // namespace edge
