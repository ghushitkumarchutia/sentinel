from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus

from sentinel.config import SLUG
from sentinel.db import DatabaseConfigError, require_schema_version

WINDOWS = {
    "1h": (timedelta(hours=1), timedelta(minutes=5)),
    "24h": (timedelta(hours=24), timedelta(hours=1)),
}
DETAIL_QUERY = (Path(__file__).resolve().parents[1] / "sql" / "reports.sql").read_text(encoding="utf-8")
ACTIVE_QUERY = """
WITH parameters AS (SELECT %(as_of)s::timestamptz AS as_of)
SELECT jsonb_build_object(
    'as_of', p.as_of,
    'services', COALESCE((
        SELECT jsonb_agg(to_jsonb(summary) ORDER BY summary.id)
        FROM (
            SELECT s.id, s.label, s.kind, s.period_s,
                   latest.state AS latest_state, latest.observed_at, latest.reason_code,
                   CASE
                       WHEN latest.state IS NULL THEN 'NO DATA'
                       WHEN p.as_of - latest.observed_at > make_interval(secs => 2 * s.period_s)
                           THEN 'STALE'
                       ELSE latest.state
                   END AS current_status
            FROM public.services s
            LEFT JOIN LATERAL (
                SELECT c.state, c.observed_at, c.reason_code FROM public.checks c
                WHERE c.service_id = s.id AND c.slot_at BETWEEN s.active_from AND p.as_of
                  AND c.observed_at <= p.as_of
                  AND c.slot_at = date_bin(
                      make_interval(secs => s.period_s), c.slot_at, TIMESTAMPTZ '1970-01-01 00:00:00+00'
                  )
                ORDER BY c.slot_at DESC LIMIT 1
            ) latest ON true
            WHERE s.active_from <= p.as_of AND (s.retired_at IS NULL OR p.as_of < s.retired_at)
        ) summary
    ), '[]'::jsonb)
)
FROM parameters p
"""


def _utc_as_of(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.utcoffset() is None:
        raise ValueError("report time must include a UTC offset")
    return value.astimezone(UTC)


@contextmanager
def _report_snapshot(connection: psycopg.Connection):
    if not connection.autocommit or connection.info.transaction_status != TransactionStatus.IDLE:
        raise DatabaseConfigError("reports require an idle autocommit connection")
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        connection.execute("SET LOCAL TIME ZONE 'UTC'")
        require_schema_version(connection)
        yield


def active_service_statuses(connection: psycopg.Connection, *, as_of: datetime | None = None) -> dict:
    report_time = _utc_as_of(as_of)
    with _report_snapshot(connection):
        return connection.execute(ACTIVE_QUERY, {"as_of": report_time}).fetchone()[0]


def service_report(
    connection: psycopg.Connection, service_id: str, window: str = "1h", *, as_of: datetime | None = None,
) -> dict | None:
    if not isinstance(service_id, str) or len(service_id) > 63 or not SLUG.fullmatch(service_id):
        raise ValueError("service id must be a lowercase slug of at most 63 characters")
    if not isinstance(window, str) or window not in WINDOWS:
        raise ValueError("window must be 1h or 24h")
    span, bucket_width = WINDOWS[window]
    parameters = {
        "service_id": service_id, "window": window, "as_of": _utc_as_of(as_of),
        "span": span, "bucket_width": bucket_width,
    }
    with _report_snapshot(connection):
        row = connection.execute(DETAIL_QUERY, parameters).fetchone()
    return None if row is None else row[0]
