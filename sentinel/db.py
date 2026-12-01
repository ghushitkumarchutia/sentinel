import os
from dataclasses import astuple, fields
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from sentinel.config import Target, parse_target
from sentinel.transform import Observation

SCHEMA_VERSION = 1
OWNER_ROLE = "sentinel_owner"
WEB_ROLE = "sentinel_web"
WORKER_ROLE = "sentinel_worker"
CHECK_FIELDS = tuple(field.name for field in fields(Observation))
CHECK_COLUMNS = sql.SQL(", ").join(map(sql.Identifier, CHECK_FIELDS))
CHECK_VALUES = sql.SQL("({})").format(
    sql.SQL(", ").join([sql.Placeholder()] * len(CHECK_FIELDS))
)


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


def require_schema_version(connection: psycopg.Connection) -> None:
    version = connection.execute("SELECT version FROM public.schema_version").fetchone()
    if version != (SCHEMA_VERSION,):
        raise DatabaseConfigError(f"database schema version must be {SCHEMA_VERSION}")


def _catalog_target(row: dict) -> Target:
    if row["path"] is None:
        del row["path"]
    return parse_target(row)


def select_active_target(
    connection: psycopg.Connection, service_id: str, as_of: datetime,
) -> tuple[Target, datetime]:
    require_schema_version(connection)
    with connection.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT id, label, kind, hostname, host(ipv4) AS ipv4, port, period_s, path, "
            "active_from, retired_at FROM public.services WHERE id = %s",
            (service_id,),
        ).fetchone()
    if row is None:
        raise DatabaseConfigError("target id is absent from the PostgreSQL catalog")
    active_from, retired_at = row.pop("active_from"), row.pop("retired_at")
    target = _catalog_target(row)
    if as_of.utcoffset() is None:
        raise ValueError("sample time must include a UTC offset")
    utc = as_of.astimezone(UTC)
    cadence_minutes = target.period_s // 60
    slot = utc.replace(minute=utc.minute - utc.minute % cadence_minutes, second=0, microsecond=0)
    if slot < active_from or (retired_at is not None and slot >= retired_at):
        raise DatabaseConfigError("target is inactive for the current cadence slot")
    return target, slot


def select_due_targets(connection: psycopg.Connection, slot: datetime) -> list[Target]:
    require_schema_version(connection)
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            WITH tick AS (SELECT %s::timestamptz AS slot_at)
            SELECT s.id, s.label, s.kind, s.hostname, host(s.ipv4) AS ipv4,
                   s.port, s.period_s, s.path
            FROM public.services s CROSS JOIN tick
            WHERE s.active_from <= tick.slot_at
              AND (s.retired_at IS NULL OR tick.slot_at < s.retired_at)
              AND tick.slot_at = date_bin(
                  make_interval(secs => s.period_s), tick.slot_at,
                  TIMESTAMPTZ '1970-01-01 00:00:00+00'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM public.checks c
                  WHERE c.service_id = s.id AND c.slot_at = tick.slot_at
              )
            ORDER BY s.id
            """,
            (slot,),
        )
        return [_catalog_target(row) for row in rows]


def insert_observations(connection: psycopg.Connection, batch: tuple[Observation, ...]) -> int:
    if not batch:
        return 0
    query = sql.SQL(
        "INSERT INTO public.checks ({}) VALUES {} ON CONFLICT (service_id, slot_at) DO NOTHING"
    ).format(CHECK_COLUMNS, sql.SQL(", ").join([CHECK_VALUES] * len(batch)))
    parameters = tuple(value for observation in batch for value in astuple(observation))
    with connection.transaction():
        return connection.execute(query, parameters).rowcount


def insert_observation(connection: psycopg.Connection, observation: Observation) -> bool:
    return insert_observations(connection, (observation,)) == 1
