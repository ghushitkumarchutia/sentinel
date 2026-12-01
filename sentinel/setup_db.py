import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from sentinel.config import ConfigError, Target, load_targets

SCHEMA_VERSION = 1
SCHEMA_FILE = Path(__file__).resolve().parents[1] / "sql" / "001_schema.sql"
OWNER_ROLE = "sentinel_owner"
WEB_ROLE = "sentinel_web"
WORKER_ROLE = "sentinel_worker"
MEASUREMENT_FIELDS = ("kind", "hostname", "ipv4", "port", "path", "period_s")


class SetupError(ValueError):
    pass


def _read_password(variable: str, secret: str) -> str:
    path = Path(os.environ.get(variable, f"/run/secrets/{secret}"))
    try:
        password = path.read_text(encoding="utf-8").rstrip("\n")
    except (OSError, UnicodeError):
        raise SetupError(f"could not read the {secret} secret") from None
    if not password or not password.isprintable():
        raise SetupError(f"{secret} must contain one nonempty password")
    return password


def _apply_schema(connection: psycopg.Connection) -> None:
    exists = connection.execute(
        "SELECT to_regclass('public.schema_version') IS NOT NULL"
    ).fetchone()[0]
    if not exists:
        connection.execute(SCHEMA_FILE.read_text(encoding="utf-8"), prepare=False)
    version = connection.execute("SELECT version FROM public.schema_version").fetchone()
    if version != (SCHEMA_VERSION,):
        raise SetupError(f"database schema version must be {SCHEMA_VERSION}")


def _grant_runtime_access(connection: psycopg.Connection, passwords: dict[str, str]) -> None:
    for name, password in passwords.items():
        existing = connection.execute(
            "SELECT oid FROM pg_catalog.pg_roles WHERE rolname = %s", (name,)
        ).fetchone()
        role = sql.Identifier(name)
        if existing is None:
            connection.execute(sql.SQL("CREATE ROLE {}").format(role))
        elif connection.execute(
            "SELECT 1 FROM pg_catalog.pg_auth_members WHERE member = %s LIMIT 1", existing
        ).fetchone():
            raise SetupError(f"{name} has a role membership outside the setup contract")

        verifier = connection.pgconn.encrypt_password(
            password.encode(), name.encode(), b"scram-sha-256"
        )
        connection.execute(
            sql.SQL(
                "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD {}"
            ).format(role, sql.Literal(verifier.decode("ascii")))
        )

    roles = sql.SQL(", ").join(map(sql.Identifier, passwords))
    database = sql.Identifier(connection.info.dbname)
    connection.execute(
        sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC, {}").format(database, roles)
    )
    connection.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM PUBLIC, {}").format(roles))
    connection.execute(
        sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, {}").format(roles)
    )
    connection.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database, roles))
    connection.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(roles))
    connection.execute(
        sql.SQL("GRANT SELECT ON public.schema_version, public.services, public.checks TO {}").format(
            roles
        )
    )
    connection.execute(
        sql.SQL("GRANT INSERT ON public.checks TO {}").format(sql.Identifier(WORKER_ROLE))
    )


def _sync_catalog(connection: psycopg.Connection, targets: list[Target]) -> None:
    with connection.cursor(row_factory=dict_row) as cursor:
        current = {
            row["id"]: row
            for row in cursor.execute(
                "SELECT id, label, kind, hostname, ipv4, port, path, period_s, retired_at "
                "FROM public.services"
            )
        }

    for target in targets:
        previous = current.get(target.id)
        if previous is None:
            continue
        if previous["retired_at"] is not None:
            raise SetupError(f"cannot reuse retired target id {target.id}")
        if any(previous[field] != getattr(target, field) for field in MEASUREMENT_FIELDS):
            raise SetupError(f"target {target.id} changed its endpoint or cadence; use a new id")

    next_minute = connection.execute(
        "SELECT date_trunc('minute', statement_timestamp(), 'UTC') + interval '1 minute'"
    ).fetchone()[0]
    connection.execute(
        "UPDATE public.services SET retired_at = GREATEST(%s, active_from) "
        "WHERE retired_at IS NULL AND NOT (id = ANY(%s))",
        (next_minute, [target.id for target in targets]),
    )
    for target in targets:
        previous = current.get(target.id)
        if previous is None:
            connection.execute(
                "INSERT INTO public.services (id, label, kind, hostname, ipv4, port, path, "
                "period_s, active_from) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    target.id, target.label, target.kind, target.hostname, target.ipv4, target.port,
                    target.path, target.period_s, next_minute,
                ),
            )
        elif previous["label"] != target.label:
            connection.execute(
                "UPDATE public.services SET label = %s WHERE id = %s", (target.label, target.id)
            )


def bootstrap(connection: psycopg.Connection, targets: list[Target], passwords: dict[str, str]) -> None:
    with connection.transaction():
        connection.execute("SET LOCAL search_path TO pg_catalog, public")
        connection.execute("SET LOCAL lock_timeout TO '1s'")
        connection.execute("SET LOCAL statement_timeout TO '3s'")
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('sentinel.setup'))")
        _apply_schema(connection)
        _sync_catalog(connection, targets)
        _grant_runtime_access(connection, passwords)


def main() -> int:
    try:
        manifest = Path(os.environ.get("SENTINEL_TARGETS_FILE", "/app/config/targets.toml"))
        targets = load_targets(manifest)
        owner_password = _read_password("DB_OWNER_PASSWORD_FILE", "db_owner_password")
        passwords = {
            WEB_ROLE: _read_password("DB_WEB_PASSWORD_FILE", "db_web_password"),
            WORKER_ROLE: _read_password("DB_WORKER_PASSWORD_FILE", "db_worker_password"),
        }
        if len({owner_password, *passwords.values()}) != 3:
            raise SetupError("the database roles require three distinct passwords")
        with psycopg.connect(
            host=os.environ.get("DB_HOST", "db"),
            dbname=os.environ.get("DB_NAME", "sentinel"),
            user=OWNER_ROLE,
            password=owner_password,
            connect_timeout=2,
            autocommit=True,
        ) as connection:
            bootstrap(connection, targets, passwords)
    except (ConfigError, SetupError) as error:
        print(f"Setup failed: {error}", file=sys.stderr)
        return 1
    except OSError:
        print("Setup failed: could not read the schema file", file=sys.stderr)
        return 1
    except psycopg.Error as error:
        print(f"Setup failed: PostgreSQL {error.sqlstate or type(error).__name__}", file=sys.stderr)
        return 1
    print(f"Schema {SCHEMA_VERSION} ready with {len(targets)} configured targets")
    return 0


if __name__ == "__main__":
    sys.exit(main())
