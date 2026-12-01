from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from sentinel.config import FIXTURE_HOSTNAME, FIXTURE_IPV4, Target
from sentinel.transform import no_evidence, normalize_observation

TARGET = Target("fixture-https", "Fixture HTTPS", "https", FIXTURE_HOSTNAME, FIXTURE_IPV4, 8443, 60, "/health")
SLOT = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)
COMPLETED = SLOT + timedelta(seconds=3)


def valid_result():
    return {
        "observed_at": "2026-12-01T19:30:02+05:30",
        "state": "UP",
        "reason_code": "ok",
        "stages": {
            "dns": {"status": "ok", "seconds": 0.0025},
            "tcp": {"status": "ok", "seconds": 0.001},
            "tls": {"status": "ok", "seconds": 0.01525},
            "http": {"status": "ok", "seconds": 0.028},
        },
        "selected_ip": str(FIXTURE_IPV4),
        "http_status": 200,
        "tls_expires_at": "2026-12-08T19:30:02+05:30",
    }


def test_normalization_keeps_trusted_envelope_and_rounds_durations_separately():
    offset = timezone(timedelta(hours=5, minutes=30))
    observation = normalize_observation(valid_result(), TARGET, SLOT.astimezone(offset), COMPLETED)
    assert observation.service_id == TARGET.id and observation.slot_at == SLOT
    assert observation.slot_at.tzinfo is observation.observed_at.tzinfo is UTC
    assert observation.observed_at == SLOT + timedelta(seconds=2)
    assert (observation.dns_ms, observation.tcp_ms, observation.tls_ms, observation.http_ms) == (3, 1, 15, 28)
    assert observation.selected_ip == FIXTURE_IPV4 and observation.http_status == 200
    assert observation.tls_expires_at == observation.observed_at + timedelta(days=7)
    assert observation.tls_expiring_soon


@pytest.mark.parametrize(
    ("remaining_days", "warn"),
    [(-1, False), (0, False), (1, True), (14, True), (15, False)],
)
def test_expiry_warning_has_inclusive_fourteen_day_cap(remaining_days, warn):
    raw = valid_result()
    raw["tls_expires_at"] = (SLOT + timedelta(seconds=2, days=remaining_days)).isoformat()
    observation = normalize_observation(raw, TARGET, SLOT, COMPLETED)
    assert observation.tls_expiring_soon == warn


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("observed_at",), "2026-12-01T14:00:02"),
        (("tls_expires_at",), None),
        (("tls_expires_at",), "date-not-valid"),
        (("http_status",), True),
        (("http_status",), 503),
        (("state",), "DOWN"),
        (("reason_code",), "unspecified_failure"),
        (("selected_ip",), "172.30.250.11"),
        (("stages", "tls", "status"), "not_applicable"),
        (("stages", "tls", "seconds"), None),
        (("stages", "tcp", "seconds"), -0.01),
        (("stages", "tcp", "seconds"), float("nan")),
        (("stages", "tcp", "seconds"), float("inf")),
        (("stages", "tcp", "seconds"), 9),
        (("stages", "tcp", "seconds"), True),
        (("stages", "tcp", "seconds"), "0.01"),
    ],
)
def test_malformed_payload_cannot_supply_target_evidence(path, value):
    raw = valid_result()
    container = raw
    for part in path[:-1]:
        container = container[part]
    container[path[-1]] = value
    observation = normalize_observation(raw, TARGET, SLOT, COMPLETED)
    assert (observation.state, observation.reason_code) == ("UNKNOWN", "invalid_result")
    assert observation.service_id == TARGET.id and observation.observed_at == COMPLETED
    assert observation.dns_ms is observation.tls_expires_at is observation.http_status is None


@pytest.mark.parametrize("raw", [None, [], {}, {"service_id": "untrusted-id"}])
def test_missing_or_extra_result_fields_use_the_trusted_envelope(raw):
    observation = normalize_observation(raw, TARGET, SLOT, COMPLETED)
    assert (observation.service_id, observation.slot_at, observation.observed_at) == (TARGET.id, SLOT, COMPLETED)
    assert (observation.state, observation.reason_code) == ("UNKNOWN", "invalid_result")
    assert observation.selected_ip is None


def test_http_503_preserves_successful_verified_tls():
    raw = valid_result()
    raw.update(state="DOWN", reason_code="http_status", http_status=503)
    raw["stages"]["http"]["status"] = "failed"
    observation = normalize_observation(raw, TARGET, SLOT, COMPLETED)
    assert (observation.state, observation.reason_code, observation.http_status) == ("DOWN", "http_status", 503)
    assert observation.tls_status == "ok" and observation.tls_expires_at is not None
    assert observation.http_ms == 28


def test_later_measurements_are_invalid_after_a_failed_prerequisite():
    raw = valid_result()
    raw.update(state="DOWN", reason_code="tcp_refused")
    raw["stages"]["tcp"]["status"] = "failed"
    observation = normalize_observation(raw, TARGET, SLOT, COMPLETED)
    assert observation.reason_code == "invalid_result"


def test_deadline_on_tcp_keeps_other_protocol_stages_inapplicable():
    target = replace(TARGET, kind="tcp", path=None, port=8081)
    observation = normalize_observation(no_evidence(target, "probe_deadline", COMPLETED), target, SLOT, COMPLETED)
    assert (observation.state, observation.reason_code) == ("UNKNOWN", "probe_deadline")
    assert observation.dns_status == observation.tcp_status == "unknown"
    assert observation.tls_status == observation.http_stage_status == "not_applicable"
    assert observation.tcp_ms is observation.http_ms is None


def test_unaligned_trusted_slot_is_rejected_before_normalization():
    target = replace(TARGET, period_s=300)
    with pytest.raises(ValueError, match="aligned"):
        normalize_observation(valid_result(), target, SLOT + timedelta(minutes=1), COMPLETED)
