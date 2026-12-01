from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address

from sentinel.config import Target

PROBE_DEADLINE_SECONDS = 8
STAGES_BY_KIND = {
    "tcp": ("dns", "tcp"),
    "http": ("dns", "tcp", "http"),
    "https": ("dns", "tcp", "tls", "http"),
}
STAGES = ("dns", "tcp", "tls", "http")
STAGE_FAILURES = {
    "dns_no_ipv4": ("dns", "failed"),
    "dns_temporary_error": ("dns", "unknown"),
    "dns_error": ("dns", "unknown"),
    "address_changed": ("dns", "unknown"),
    "tcp_refused": ("tcp", "failed"),
    "tcp_reset": ("tcp", "failed"),
    "tcp_timeout": ("tcp", "failed"),
    "tcp_unreachable": ("tcp", "failed"),
    "tcp_error": ("tcp", "unknown"),
    "tls_context_error": ("tls", "unknown"),
    "tls_certificate_invalid": ("tls", "failed"),
    "tls_timeout": ("tls", "failed"),
    "tls_handshake_failed": ("tls", "failed"),
    "tls_error": ("tls", "unknown"),
    "http_status": ("http", "failed"),
    "http_timeout": ("http", "failed"),
    "http_tls_error": ("http", "failed"),
    "http_transport_error": ("http", "failed"),
}
NO_EVIDENCE_REASONS = {"probe_deadline", "probe_error", "invalid_result"}
RESULT_FIELDS = {
    "observed_at", "state", "reason_code", "stages", "selected_ip", "http_status", "tls_expires_at",
}


@dataclass(frozen=True, slots=True)
class Observation:
    service_id: str
    slot_at: datetime
    observed_at: datetime
    state: str
    reason_code: str
    dns_status: str
    tcp_status: str
    tls_status: str
    http_stage_status: str
    selected_ip: IPv4Address | None
    dns_ms: int | None
    tcp_ms: int | None
    tls_ms: int | None
    http_ms: int | None
    http_status: int | None
    tls_expires_at: datetime | None

    @property
    def tls_expiring_soon(self) -> bool:
        if self.tls_expires_at is None:
            return False
        return timedelta(0) < self.tls_expires_at - self.observed_at <= timedelta(days=14)


def stages_without_measurements(kind: str, status: str) -> dict:
    return {
        stage: {
            "status": status if stage in STAGES_BY_KIND[kind] else "not_applicable",
            "seconds": None,
        }
        for stage in STAGES
    }


def no_evidence(target: Target, reason: str, completed_at: datetime) -> dict:
    return {
        "observed_at": completed_at.isoformat(),
        "state": "UNKNOWN",
        "reason_code": reason,
        "stages": stages_without_measurements(target.kind, "unknown"),
        "selected_ip": None,
        "http_status": None,
        "tls_expires_at": None,
    }


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("timestamp must include a UTC offset")
    return value.astimezone(UTC)


def _read_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("expected an ISO 8601 timestamp")
    return _utc(datetime.fromisoformat(value))


def _read_stage(value: object) -> tuple[str, int | None]:
    if not isinstance(value, dict) or value.keys() != {"status", "seconds"}:
        raise ValueError("invalid stage fields")
    status = value["status"]
    if status not in ("ok", "failed", "unknown", "skipped", "not_applicable"):
        raise ValueError("invalid stage status")
    seconds = value["seconds"]
    if seconds is None:
        return status, None
    if (
        status in ("skipped", "not_applicable")
        or type(seconds) not in (float, int)
        or not 0 <= seconds <= PROBE_DEADLINE_SECONDS
    ):
        raise ValueError("invalid stage duration")
    return status, int(seconds * 1000 + 0.5)


def _verify_sequence(stages: dict, applicable: tuple[str, ...], state: str, reason: str) -> None:
    if any(stages[name] != ("not_applicable", None) for name in STAGES if name not in applicable):
        raise ValueError("a stage outside the target protocol supplied evidence")
    if all(stages[name] == ("unknown", None) for name in applicable):
        if state != "UNKNOWN" or reason not in NO_EVIDENCE_REASONS:
            raise ValueError("invalid result without stage evidence")
        return

    expected_state = "UP"
    for name in applicable:
        status, duration = stages[name]
        if expected_state != "UP":
            if (status, duration) != ("skipped", None):
                raise ValueError("downstream stages must be skipped")
            continue
        if duration is None or status not in ("ok", "failed", "unknown"):
            raise ValueError("an attempted stage requires a status and duration")
        if status != "ok":
            if not (
                STAGE_FAILURES.get(reason) == (name, status)
                or (reason == "probe_error" and status == "unknown")
            ):
                raise ValueError("failure reason does not match its stage")
            expected_state = "DOWN" if status == "failed" else "UNKNOWN"
    if state != expected_state or (state == "UP" and reason != "ok"):
        raise ValueError("overall state disagrees with stage evidence")


def _parse_result(raw: object, target: Target, slot_at: datetime) -> Observation:
    if not isinstance(raw, dict) or raw.keys() != RESULT_FIELDS:
        raise ValueError("invalid result fields")
    status_map = raw["stages"]
    if not isinstance(status_map, dict) or status_map.keys() != set(STAGES):
        raise ValueError("invalid stage names")
    stages = {name: _read_stage(status_map[name]) for name in STAGES}
    state, reason = raw["state"], raw["reason_code"]
    if not isinstance(state, str) or not isinstance(reason, str):
        raise ValueError("invalid state or reason")
    _verify_sequence(stages, STAGES_BY_KIND[target.kind], state, reason)

    selected_ip = target.ipv4 if stages["dns"][0] == "ok" else None
    if raw["selected_ip"] != (str(selected_ip) if selected_ip is not None else None):
        raise ValueError("selected address does not match DNS evidence")

    http_status = raw["http_status"]
    if http_status is not None and (type(http_status) is not int or not 100 <= http_status <= 599):
        raise ValueError("invalid HTTP status")
    if stages["http"][0] == "ok":
        if http_status is None or not 200 <= http_status < 300:
            raise ValueError("successful HTTP stage requires a 2xx response")
    elif reason == "http_status":
        if http_status is None or 200 <= http_status < 300:
            raise ValueError("HTTP status failure requires a non-2xx response")
    elif http_status is not None:
        raise ValueError("unexpected HTTP response")

    expires_at = raw["tls_expires_at"]
    if (expires_at is not None) != (stages["tls"][0] == "ok"):
        raise ValueError("certificate expiry requires a verified TLS stage")
    return Observation(
        service_id=target.id,
        slot_at=slot_at,
        observed_at=_read_timestamp(raw["observed_at"]),
        state=state,
        reason_code=reason,
        dns_status=stages["dns"][0],
        tcp_status=stages["tcp"][0],
        tls_status=stages["tls"][0],
        http_stage_status=stages["http"][0],
        selected_ip=selected_ip,
        dns_ms=stages["dns"][1],
        tcp_ms=stages["tcp"][1],
        tls_ms=stages["tls"][1],
        http_ms=stages["http"][1],
        http_status=http_status,
        tls_expires_at=_read_timestamp(expires_at) if expires_at is not None else None,
    )


def normalize_observation(
    raw: object, target: Target, slot_at: datetime, completed_at: datetime,
) -> Observation:
    slot_at = _utc(slot_at)
    completed_at = _utc(completed_at)
    if slot_at.second or slot_at.microsecond or slot_at.minute % (target.period_s // 60):
        raise ValueError("slot must be aligned to the target cadence")
    try:
        return _parse_result(raw, target, slot_at)
    except (ValueError, OverflowError):
        return _parse_result(no_evidence(target, "invalid_result", completed_at), target, slot_at)
