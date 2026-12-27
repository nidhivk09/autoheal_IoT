from django.db import models

from devices.models import Device


class FaultType(models.TextChoices):
    NETWORK_LOSS = "network_loss", "Network loss (AP outage)"
    TASK_HANG = "task_hang", "Task hang (app component stops)"
    MEMORY_LEAK = "memory_leak", "Memory leak"
    SLOW_LEAK = "slow_leak", "Slow memory leak (gradual)"
    MESSAGE_FLOOD = "message_flood", "Message flood (runaway telemetry)"
    CONFIG_DRIFT = "config_drift", "Config drift"
    BAD_FIRMWARE = "bad_firmware", "Bad firmware update"
    # Raised by real detections that don't belong to an injected trial.
    ORGANIC = "organic", "Organic (not injected)"


INJECTABLE_FAULT_TYPES = [c for c in FaultType.choices if c[0] != FaultType.ORGANIC]

# Which recovery-event signals count as healing which injected fault. An
# edge event with any other signal during a trial is logged as an action but
# doesn't resolve the incident.
EXPECTED_SIGNALS = {
    FaultType.NETWORK_LOSS: {"link_lost"},
    FaultType.TASK_HANG: {"heartbeat_lost"},
    FaultType.MEMORY_LEAK: {"heap_low", "heap_trend"},
    FaultType.SLOW_LEAK: {"heap_low", "heap_trend"},
    FaultType.MESSAGE_FLOOD: {"message_flood"},
    FaultType.CONFIG_DRIFT: {"config_drift"},
    FaultType.BAD_FIRMWARE: {"ota_self_test_failed"},
}


# The root cause the on-device diagnosis should name for each injected
# fault: used to score diagnosis accuracy. network_loss is a simulated AP
# outage, so "the AP is unreachable" is the right answer.
EXPECTED_CAUSES = {
    FaultType.NETWORK_LOSS: {"ap_unreachable"},
    FaultType.TASK_HANG: {"app_task_hung"},
    FaultType.MEMORY_LEAK: {"memory_leak"},
    FaultType.SLOW_LEAK: {"memory_leak"},
    FaultType.MESSAGE_FLOOD: {"runaway_producer"},
    FaultType.CONFIG_DRIFT: {"config_corruption"},
}

# Display names for diagnosed causes.
CAUSE_LABELS = {
    "app_task_hung": "App task hung",
    "memory_leak": "Memory leak",
    "runaway_producer": "Runaway message producer",
    "heap_fragmentation": "Heap fragmentation",
    "config_corruption": "Config corruption",
    "ap_unreachable": "Access point unreachable",
    "weak_signal": "Weak Wi-Fi signal",
    "auth_rejected": "Wi-Fi authentication rejected",
    "broker_unreachable": "Broker unreachable",
    "link_dropped": "Link dropped (no clear cause)",
}


class RemediationMode(models.TextChoices):
    MANUAL = "manual", "Manual"
    AUTOMATED = "automated", "Automated"
    APPROVAL = "approval", "Automated, approval for disruptive steps"


class Tier(models.TextChoices):
    EDGE = "edge", "Edge (on-device)"
    CLOUD = "cloud", "Cloud"
    HUMAN = "human", "Human"
    # Recovered without any credited remediation (e.g. the baseline
    # firmware's fixed-interval retry after the outage ended).
    SELF = "self", "Self-recovered"


class Incident(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="incidents")
    fault_type = models.CharField(max_length=30, choices=FaultType.choices)
    remediation_mode = models.CharField(max_length=20, choices=RemediationMode.choices)
    # Experiment condition: was on-device healing enabled for this trial?
    edge_healing = models.BooleanField(null=True)
    # Experiment condition: early (trend) leak detection on the device?
    anomaly_detection = models.BooleanField(null=True)

    injected_at = models.DateTimeField()
    detected_at = models.DateTimeField(null=True, blank=True)
    remediation_started_at = models.DateTimeField(null=True, blank=True)
    remediated_at = models.DateTimeField(null=True, blank=True)
    verified_healthy_at = models.DateTimeField(null=True, blank=True)

    detected_by = models.CharField(max_length=10, choices=Tier.choices, blank=True)
    detection_signal = models.CharField(max_length=40, blank=True)
    resolved_by = models.CharField(max_length=10, choices=Tier.choices, blank=True)
    escalated_at = models.DateTimeField(null=True, blank=True)
    # Disruptive ladder step waiting for a human to approve (approval mode),
    # as "<detection signal>:<step>" so the Function can resume that ladder.
    pending_action = models.CharField(max_length=60, blank=True)
    # Telemetry messages the device dropped while it was offline.
    messages_dropped = models.IntegerField(null=True, blank=True)
    # The device's root-cause diagnosis from the credited recovery event:
    # {"cause", "conf", "alt", "alt_conf", "ev": [evidence, ...]}
    diagnosis = models.JSONField(null=True, blank=True)

    trial_number = models.IntegerField(default=1)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-injected_at"]

    def __str__(self) -> str:
        return f"{self.device.device_id} / {self.fault_type} / {self.remediation_mode} #{self.trial_number}"

    @property
    def mttd_seconds(self) -> float | None:
        if self.detected_at:
            return (self.detected_at - self.injected_at).total_seconds()
        return None

    @property
    def mttr_seconds(self) -> float | None:
        if self.verified_healthy_at:
            return (self.verified_healthy_at - self.injected_at).total_seconds()
        return None

    @property
    def diagnosis_cause(self) -> str:
        return (self.diagnosis or {}).get("cause", "")

    @property
    def diagnosis_label(self) -> str:
        cause = self.diagnosis_cause
        return CAUSE_LABELS.get(cause, cause.replace("_", " ").capitalize())

    @property
    def diagnosis_confidence_pct(self) -> int | None:
        conf = (self.diagnosis or {}).get("conf")
        return round(conf * 100) if isinstance(conf, (int, float)) else None

    @property
    def diagnosis_alt_label(self) -> str:
        alt = (self.diagnosis or {}).get("alt", "")
        return CAUSE_LABELS.get(alt, alt.replace("_", " ").capitalize()) if alt else ""

    @property
    def diagnosis_alt_pct(self) -> int | None:
        conf = (self.diagnosis or {}).get("alt_conf")
        return round(conf * 100) if isinstance(conf, (int, float)) else None

    @property
    def diagnosis_correct(self) -> bool | None:
        """Did the device name the injected fault's root cause? None when
        there is no diagnosis or nothing to compare against."""
        expected = EXPECTED_CAUSES.get(self.fault_type)
        if not self.diagnosis_cause or expected is None:
            return None
        return self.diagnosis_cause in expected

    @property
    def pending_step(self) -> str:
        return self.pending_action.partition(":")[2] or self.pending_action

    @property
    def is_resolved(self) -> bool:
        return self.verified_healthy_at is not None

    @property
    def phase(self) -> str:
        """Human-readable state, used by the live-status incident page."""
        if self.verified_healthy_at:
            return "recovered"
        if self.pending_action:
            return "awaiting approval"
        if self.escalated_at:
            return "escalated"
        if self.remediation_started_at:
            return "remediating"
        if self.detected_at:
            return "detected"
        return "injected"


class RemediationAction(models.Model):
    """One step taken to heal an incident, by any tier - the per-incident
    timeline, and the history the remediation Function's circuit breaker
    counts (cloud/functions/shared_code/remediation_logic.py)."""

    incident = models.ForeignKey(Incident, on_delete=models.CASCADE, related_name="actions")
    tier = models.CharField(max_length=10, choices=Tier.choices)
    action = models.CharField(max_length=40)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    success = models.BooleanField(null=True)
    detail = models.TextField(blank=True)

    class Meta:
        ordering = ["started_at"]

    def __str__(self) -> str:
        return f"{self.tier}:{self.action} for incident {self.incident_id}"
