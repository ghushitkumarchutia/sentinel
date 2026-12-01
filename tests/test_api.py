from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest

from sentinel import web
from sentinel.db import OWNER_ROLE, WEB_ROLE, DatabaseConfigError, connect_database, read_password


@pytest.fixture
def client():
    with web.app.test_client() as client:
        yield client


@pytest.fixture
def catalog_service():
    service_id = f"api-test-{uuid4().hex}"
    active_from = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=40)
    password = read_password("DB_OWNER_PASSWORD_FILE", "db_owner_password")
    with connect_database(OWNER_ROLE, password) as owner:
        owner.execute(
            """
            INSERT INTO public.services
                (id, label, kind, hostname, ipv4, port, path, period_s, active_from)
            VALUES (%s, 'API fixture', 'http', 'fixture.sentinel.test', '172.30.250.10',
                    8081, '/health', 60, %s)
            """,
            (service_id, active_from),
        )
        try:
            yield owner, service_id, active_from
        finally:
            with owner.transaction():
                owner.execute("DELETE FROM public.checks WHERE service_id = %s", (service_id,))
                owner.execute("DELETE FROM public.services WHERE id = %s", (service_id,))


def test_health_and_web_database_role(client):
    assert client.get("/livez").json == {"status": "alive"}
    assert client.get("/readyz").json == {"status": "ready"}
    with web.database_connection() as connection:
        assert connection.execute("SELECT current_user").fetchone() == (WEB_ROLE,)
        assert connection.execute(
            "SELECT has_table_privilege(current_user, 'public.checks', 'INSERT')"
        ).fetchone() == (False,)


def test_active_service_and_detail_with_no_samples(client, catalog_service):
    _, service_id, _ = catalog_service
    services = client.get("/api/v1/services")
    assert services.status_code == 200
    item = next(item for item in services.json["services"] if item["id"] == service_id)
    assert item["current_status"] == "NO DATA"
    assert item["observed_at"] is None

    response = client.get(f"/api/v1/services/{service_id}")
    assert response.status_code == 200
    assert response.cache_control.no_store
    report = response.json
    assert datetime.fromisoformat(report["as_of"]).tzinfo == UTC
    assert report["window"] == "1h"
    assert report["current_status"] == "NO DATA"
    assert report["latest"] is None
    assert report["summary"]["observed_availability_pct"] is None
    assert report["summary"]["missing"] == report["summary"]["expected"]
    assert report["recent_checks"] == report["events"] == []


def test_stale_detail_preserves_state_and_truncates_lists(client, catalog_service):
    owner, service_id, active_from = catalog_service
    owner.execute(
        """
        INSERT INTO public.checks
            (service_id, slot_at, observed_at, state, reason_code, dns_status, tcp_status,
             tls_status, http_stage_status, http_ms, http_status)
        SELECT %s, slot, slot + interval '1 second',
               CASE WHEN mod(tick, 2) = 0 THEN 'UP' ELSE 'DOWN' END,
               CASE WHEN mod(tick, 2) = 0 THEN 'ok' ELSE 'http_status' END,
               'ok', 'ok', 'not_applicable',
               CASE WHEN mod(tick, 2) = 0 THEN 'ok' ELSE 'failed' END,
               20, CASE WHEN mod(tick, 2) = 0 THEN 200 ELSE 503 END
        FROM generate_series(0, 34) AS tick
        CROSS JOIN LATERAL (SELECT %s::timestamptz + make_interval(mins => tick) AS slot) AS slots
        """,
        (service_id, active_from),
    )
    response = client.get(f"/api/v1/services/{service_id}?window=24h")
    assert response.status_code == 200
    report = response.json
    assert report["window"] == "24h"
    assert report["current_status"] == "STALE"
    assert report["latest"]["state"] == "UP"
    assert report["summary"]["known"] == 35
    assert len(report["buckets"]) == 24
    assert report["recent_checks_truncated"] and len(report["recent_checks"]) == 30
    assert report["events_truncated"] and len(report["events"]) == 20


def test_retired_id_remains_queryable(client, catalog_service):
    owner, service_id, active_from = catalog_service
    owner.execute(
        "UPDATE public.services SET retired_at = %s WHERE id = %s",
        (active_from + timedelta(minutes=1), service_id),
    )
    assert all(item["id"] != service_id for item in client.get("/api/v1/services").json["services"])
    assert client.get(f"/api/v1/services/{service_id}").status_code == 200


@pytest.mark.parametrize(
    ("suffix", "code"),
    [
        ("Invalid", "invalid_service_id"),
        ("not_a_slug", "invalid_service_id"),
        ("a" * 64, "invalid_service_id"),
        ("fixture-http?window=", "invalid_window"),
        ("fixture-http?window=7d", "invalid_window"),
        ("fixture-http?window=1h&window=24h", "invalid_window"),
    ],
)
def test_bad_inputs_are_rejected_before_connecting(client, monkeypatch, suffix, code):
    monkeypatch.setattr(web, "database_connection", lambda: pytest.fail("Database connection attempted"))
    response = client.get(f"/api/v1/services/{suffix}")
    assert response.status_code == 400
    assert response.json["error"]["code"] == code


def test_unknown_service_and_unsupported_mutation(client):
    response = client.get(f"/api/v1/services/missing-{uuid4().hex}")
    assert response.status_code == 404
    assert response.json["error"]["code"] == "not_found"
    response = client.post("/api/v1/services")
    assert response.status_code == 405
    assert response.json["error"]["code"] == "method_not_allowed"
    assert {"GET", "HEAD"} <= set(response.headers["Allow"].split(", "))


@pytest.mark.parametrize("failure", [psycopg.OperationalError, DatabaseConfigError])
def test_storage_errors_are_safe_and_liveness_stays_available(client, monkeypatch, caplog, failure):
    def unavailable():
        raise failure("internal database connection detail")

    monkeypatch.setattr(web, "database_connection", unavailable)
    for path in ("/readyz", "/api/v1/services", "/api/v1/services/fixture-http"):
        response = client.get(path)
        assert response.status_code == 503
        assert response.json == {
            "error": {
                "code": "storage_unavailable",
                "message": "Monitoring data is temporarily unavailable.",
            },
        }
    assert "internal database connection detail" not in caplog.text
    assert client.get("/livez").status_code == 200
    assert client.get("/").status_code == 200


def test_unexpected_host_is_rejected(client):
    response = client.get("/livez", headers={"Host": "outside.example"})
    assert response.status_code == 400
    assert response.json["error"]["code"] == "bad_request"
