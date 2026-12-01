import os
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from sentinel.config import Target, parse_target
from sentinel.transform import Observation

SCHEMA_VERSION = 1
OWNER_ROLE = "sentinel_owner"
WEB_ROLE = "sentinel_web"
WORKER_ROLE = "sentinel_worker"


class DatabaseConfigError(ValueError):
    pass


def read_password(variable: str, secret: str) -> str:
    path = Path(os.environ.get(variable, f"/run/secrets/{secret}"))
    try:
        password = path.read_text(encoding="utf-8").rstrip("\n")
    except (OSError, UnicodeError):
        raise DatabaseConfigError(f"could not read the {secret} secret") from None
    if not password or not password.isprintable():
        raise DatabaseConfigError(f"{secret} must contain one nonempty password")
    return password


def connect_database(role: str, password: str) -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ.get("DB_HOST", "db"),
        dbname=os.environ.get("DB_NAME", "sentinel"),
        user=role,
        password=password,
        connect_timeout=2,
        options="-c timezone=UTC -c lock_timeout=1s -c statement_timeout=3s",
        autocommit=True,
    )


def select_active_target(
    connection: psycopg.Connection, service_id: str, as_of: datetime,
) -> tuple[Target, datetime]:
    version = connection.execute("SELECT version FROM public.schema_version").fetchone()
    if version != (SCHEMA_VERSION,):
        raise DatabaseConfigError(f"database schema version must be {SCHEMA_VERSION}")
    with connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT id, label, kind, hostname, host(ipv4) AS ipv4, port, period_s, path, "
            "active_from, retired_at FROM public.services WHERE id = %s",
            (service_id,),
        ).fetchone()
    if row is None:
        raise DatabaseConfigError("target id is absent from the PostgreSQL catalog")
    active_from, retired_at = row.pop("active_from"), row.pop("retired_at")
    if row["path"] is None:
        del row["path"]
    target = parse_target(row)
    if as_of.utcoffset() is None:
        raise ValueError("sample time must include a UTC offset")
    utc = as_of.astimezone(UTC)
    cadence_minutes = target.period_s // 60
    slot = utc.replace(minute=utc.minute - utc.minute % cadence_minutes, second=0, microsecond=0)
    if slot < active_from or (retired_at is not None and slot >= retired_at):
        raise DatabaseConfigError("target is inactive for the current cadence slot")
    return target, slot


def insert_observation(connection: psycopg.Connection, observation: Observation) -> bool:
    return connection.execute(
        """
        INSERT INTO public.checks (
            service_id, slot_at, observed_at, state, reason_code, dns_status, tcp_status,
            tls_status, http_stage_status, selected_ip, dns_ms, tcp_ms, tls_ms,
            http_ms, http_status, tls_expires_at
        ) VALUES (
            %(service_id)s, %(slot_at)s, %(observed_at)s, %(state)s, %(reason_code)s,
            %(dns_status)s, %(tcp_status)s, %(tls_status)s, %(http_stage_status)s,
            %(selected_ip)s, %(dns_ms)s, %(tcp_ms)s, %(tls_ms)s,
            %(http_ms)s, %(http_status)s, %(tls_expires_at)s
        )
        ON CONFLICT (service_id, slot_at) DO NOTHING
        """,
        asdict(observation),
    ).rowcount == 1
