from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from sentinel.db import (
    OWNER_ROLE,
    WEB_ROLE,
    DatabaseConfigError,
    connect_database,
    read_password,
)
from sentinel.reports import active_service_statuses, service_report

START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


@pytest.fixture
def database():
    owner_password = read_password("DB_OWNER_PASSWORD_FILE", "db_owner_password")
    reader_password = read_password("DB_WEB_PASSWORD_FILE", "db_web_password")
    service_id = f"report-test-{uuid4().hex}"
    with connect_database(OWNER_ROLE, owner_password) as owner, connect_database(WEB_ROLE, reader_password) as reader:
        try:
            yield owner, reader, service_id
        finally:
            with owner.transaction():
                owner.execute("DELETE FROM public.checks WHERE service_id = %s", (service_id,))
                owner.execute("DELETE FROM public.services WHERE id = %s", (service_id,))


def add_service(owner, service_id, *, active_from=START, retired_at=None, period_s=60):
    owner.execute(
        """
        INSERT INTO public.services
            (id, label, kind, hostname, ipv4, port, path, period_s, active_from, retired_at)
        VALUES (%s, 'Report fixture', 'http', 'fixture.sentinel.test', '172.30.250.10',
                8081, '/health', %s, %s, %s)
        """,
        (service_id, period_s, active_from, retired_at),
    )


def add_checks(owner, service_id, checks):
    rows = []
    for minute, state, duration in checks:
        slot_at = START + minute * MINUTE
        reason, network_status, http_stage_status, http_status = {
            "UP": ("ok", "ok", "ok", 200),
            "DOWN": ("http_status", "ok", "failed", 503),
            "UNKNOWN": ("probe_deadline", "unknown", "unknown", None),
        }[state]
        rows.append((
            service_id, slot_at, slot_at + timedelta(seconds=3), state, reason,
            network_status, network_status, http_stage_status,
            "172.30.250.10" if network_status == "ok" else None, duration, http_status,
        ))
    with owner.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO public.checks
                (service_id, slot_at, observed_at, state, reason_code, dns_status, tcp_status,
                 tls_status, http_stage_status, selected_ip, http_ms, http_status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'not_applicable', %s, %s, %s, %s)
            """,
            rows,
        )


def test_six_slot_history_separates_current_state_and_completed_slots(database):
    owner, reader, service_id = database
    add_service(owner, service_id)
    add_checks(owner, service_id, [
        (0, "UP", 20), (1, "DOWN", 500), (2, "DOWN", 600), (3, "UNKNOWN", None),
        (5, "UP", 80), (6, "DOWN", 700),
    ])
    as_of = START + 6 * MINUTE + timedelta(seconds=10)
    report = service_report(reader, service_id, as_of=as_of.astimezone(timezone(timedelta(hours=5, minutes=30))))
    assert datetime.fromisoformat(report["as_of"]) == as_of
    assert report["as_of"].endswith("+00:00")
    assert report["current_status"] == "DOWN"
    assert report["latest"]["slot_at"] == (START + 6 * MINUTE).isoformat()
    assert report["window_end"] == (START + 6 * MINUTE).isoformat()
    assert report["summary"] == {
        "expected": 6, "recorded": 5, "up": 2, "down": 2, "known": 4,
        "unknown": 1, "missing": 1, "observed_availability_pct": 50,
        "known_coverage": pytest.approx(4 / 6),
    }
    assert [row["state"] for row in report["recent_checks"]] == ["UP", "UNKNOWN", "DOWN", "DOWN", "UP"]
    assert [(event["type"], event["gap"], event["observed_at"]) for event in report["events"]] == [
        ("recovery", True, (START + 5 * MINUTE + timedelta(seconds=3)).isoformat()),
        ("failure", False, (START + MINUTE + timedelta(seconds=3)).isoformat()),
    ]
    assert len(report["buckets"]) == 12
    assert report["buckets"][0]["bucket_start"] == report["window_start"]
    assert (report["buckets"][0]["sample_count"], report["buckets"][0]["mean_http_ms"]) == (0, None)
    assert [(bucket["sample_count"], bucket["mean_http_ms"]) for bucket in report["buckets"][-2:]] == [
        (1, 20), (1, 80),
    ]


def test_events_carry_the_previous_known_state_across_the_window_boundary(database):
    owner, reader, service_id = database
    add_service(owner, service_id)
    add_checks(owner, service_id, [(3, "DOWN", 400), (5, "UNKNOWN", None), (6, "UP", 10)])
    earlier = service_report(reader, service_id, as_of=START + 5 * MINUTE)
    assert [(event["type"], event["previous_state"]) for event in earlier["events"]] == [("failure", None)]

    as_of = START + 65 * MINUTE
    report = service_report(reader, service_id, as_of=as_of)
    assert report["window_start"] == (START + 5 * MINUTE).isoformat()
    assert report["events"] == [{
        "slot_at": (START + 6 * MINUTE).isoformat(),
        "observed_at": (START + 6 * MINUTE + timedelta(seconds=3)).isoformat(),
        "type": "recovery",
        "previous_state": "DOWN",
        "previous_slot_at": (START + 3 * MINUTE).isoformat(),
        "gap": True,
    }]


def test_epoch_cadence_and_lifetime_determine_expected_slots_and_active_list(database):
    owner, reader, service_id = database
    activation, retirement = START + 2 * MINUTE, START + 16 * MINUTE
    add_service(owner, service_id, active_from=activation, retired_at=retirement, period_s=300)
    before = service_report(reader, service_id, as_of=START)
    assert before["summary"]["expected"] == 0
    assert before["summary"]["known_coverage"] is None
    assert before["current_status"] == "NO DATA"
    assert before["latest"] is None
    assert before["recent_checks"] == before["events"] == []
    assert all(bucket["mean_http_ms"] is None for bucket in before["buckets"])
    assert active_service_statuses(reader, as_of=activation)["services"] == [{
        "id": service_id, "label": "Report fixture", "kind": "http", "period_s": 300,
        "current_status": "NO DATA", "latest_state": None, "observed_at": None, "reason_code": None,
    }]
    assert active_service_statuses(reader, as_of=retirement)["services"] == []

    after = service_report(reader, service_id, as_of=retirement)
    assert after["summary"]["expected"] == after["summary"]["missing"] == 3
    assert after["summary"]["known_coverage"] == 0
    assert after["summary"]["observed_availability_pct"] is None


def test_stale_status_keeps_the_last_observed_state(database):
    owner, reader, service_id = database
    add_service(owner, service_id)
    add_checks(owner, service_id, [(0, "UNKNOWN", None)])
    threshold = START + 2 * MINUTE + timedelta(seconds=3)
    exact = service_report(reader, service_id, as_of=threshold)
    stale_at = threshold + timedelta(microseconds=1)
    stale = service_report(reader, service_id, as_of=stale_at)
    assert exact["current_status"] == stale["latest"]["state"] == "UNKNOWN"
    assert stale["current_status"] == "STALE"
    summary = active_service_statuses(reader, as_of=stale_at)["services"][0]
    assert (summary["current_status"], summary["latest_state"], summary["reason_code"]) == (
        "STALE", "UNKNOWN", "probe_deadline",
    )


def test_long_window_limits_recent_lists_without_limiting_counts_or_buckets(database):
    owner, reader, service_id = database
    add_service(owner, service_id)
    add_checks(owner, service_id, [
        (minute, "UP" if minute % 2 == 0 else "DOWN", minute if minute % 2 == 0 else 500)
        for minute in range(35)
    ])
    as_of = START + 35 * MINUTE
    report = service_report(reader, service_id, "24h", as_of=as_of)
    assert report["summary"]["recorded"] == report["summary"]["expected"] == 35
    assert len(report["recent_checks"]) == 30
    assert report["recent_checks_truncated"]
    assert len(report["events"]) == 20
    assert report["events_truncated"]
    assert report["recent_checks"][0]["slot_at"] == (START + 34 * MINUTE).isoformat()
    assert report["events"][0]["slot_at"] == (START + 34 * MINUTE).isoformat()
    assert len(report["buckets"]) == 24
    assert report["buckets"][-1] == {
        "bucket_start": (as_of - timedelta(hours=1)).isoformat(),
        "sample_count": 18, "mean_http_ms": 17,
    }


def test_unknown_id_and_invalid_report_inputs(database):
    _, reader, service_id = database
    assert service_report(reader, service_id, as_of=START) is None
    with pytest.raises(ValueError, match="lowercase slug"):
        service_report(reader, "bad/id")
    with pytest.raises(ValueError, match="window must"):
        service_report(reader, service_id, "7d")
    with pytest.raises(ValueError, match="UTC offset"):
        active_service_statuses(reader, as_of=START.replace(tzinfo=None))
    with reader.transaction():
        with pytest.raises(DatabaseConfigError, match="idle autocommit"):
            service_report(reader, service_id)


def test_last_verified_tls_expiry_keeps_its_original_timestamp(database):
    owner, reader, service_id = database
    add_service(owner, service_id)
    owner.execute("UPDATE public.services SET kind = 'https', port = 8443 WHERE id = %s", (service_id,))
    verified_at = START + timedelta(seconds=3)
    expires_at = START + timedelta(days=7)
    later_slot = START + 61 * MINUTE
    owner.execute(
        """
        INSERT INTO public.checks
            (service_id, slot_at, observed_at, state, reason_code, dns_status, tcp_status,
             tls_status, http_stage_status, http_status, tls_expires_at)
        VALUES (%s, %s, %s, 'UP', 'ok', 'ok', 'ok', 'ok', 'ok', 200, %s),
               (%s, %s, %s, 'DOWN', 'tls_certificate_invalid', 'ok', 'ok', 'failed', 'skipped', NULL, NULL)
        """,
        (service_id, START, verified_at, expires_at, service_id, later_slot, later_slot + timedelta(seconds=3)),
    )
    report = service_report(reader, service_id, as_of=START + 65 * MINUTE)
    assert report["latest"]["tls_expires_at"] is None
    assert report["latest"]["reason_code"] == "tls_certificate_invalid"
    assert report["last_verified_tls"] == {
        "verified_at": verified_at.isoformat(),
        "expires_at": expires_at.isoformat(),
    }
    assert len(report["recent_checks"]) == 1
