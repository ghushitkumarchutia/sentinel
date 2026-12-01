import argparse
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime

import psycopg

from sentinel.config import ConfigError
from sentinel.db import (
    WORKER_ROLE,
    DatabaseConfigError,
    connect_database,
    insert_observation,
    read_password,
    select_active_target,
)
from sentinel.probe import run_probe
from sentinel.transform import Observation, normalize_observation


def observe_once(
    connection: psycopg.Connection, service_id: str, as_of: datetime,
) -> tuple[Observation, bool]:
    if not connection.autocommit or connection.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise DatabaseConfigError("single observations require an idle autocommit connection")
    target, slot = select_active_target(connection, service_id, as_of)
    raw = run_probe(target)
    observation = normalize_observation(raw, target, slot, datetime.now(UTC))
    return observation, insert_observation(connection, observation)


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect one observation for a configured target")
    parser.add_argument("service_id", help="an active target ID from the PostgreSQL catalog")
    args = parser.parse_args()
    try:
        password = read_password("DB_WORKER_PASSWORD_FILE", "db_worker_password")
        with connect_database(WORKER_ROLE, password) as connection:
            observation, stored = observe_once(connection, args.service_id, datetime.now(UTC))
    except (ConfigError, DatabaseConfigError) as error:
        print(f"Check failed: {error}", file=sys.stderr)
        return 1
    except psycopg.Error as error:
        print(f"Check failed: PostgreSQL {error.sqlstate or type(error).__name__}", file=sys.stderr)
        return 1

    payload = asdict(observation)
    for field in ("slot_at", "observed_at", "tls_expires_at"):
        if payload[field] is not None:
            payload[field] = payload[field].isoformat()
    if payload["selected_ip"] is not None:
        payload["selected_ip"] = str(payload["selected_ip"])
    payload["tls_expiring_soon"] = observation.tls_expiring_soon
    payload["stored"] = stored
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
