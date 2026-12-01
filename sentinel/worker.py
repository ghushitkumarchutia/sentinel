import errno
import fcntl
import json
import signal
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import TextIO

import psycopg

from sentinel.config import ConfigError
from sentinel.db import (
    WORKER_ROLE,
    DatabaseConfigError,
    connect_database,
    insert_observations,
    read_password,
    select_due_targets,
)
from sentinel.probe import run_probe
from sentinel.transform import PROBE_DEADLINE_SECONDS, Observation, normalize_observation

LOCK_FILE = Path("/var/lib/sentinel/worker.lock")
MINUTE = timedelta(minutes=1)
CLOCK_POLL_SECONDS = 1
CLOCK_STEP_SECONDS = 1
RETRYABLE_SQLSTATES = {"40001", "40P01", "55P03", "57014", "57P01", "57P02", "57P03", "53300"}


class Shutdown:
    def __init__(self) -> None:
        self.requested = False

    def request(self, *_signal) -> None:
        self.requested = True

    def wait(self, seconds: float) -> bool:
        if not self.requested and seconds > 0:
            sleep(seconds)
        return self.requested


def utc_now() -> datetime:
    return datetime.now(UTC)


def _minute(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0)


def _log(event: str, **fields) -> None:
    print(json.dumps({"event": event, "timestamp": utc_now().isoformat(), **fields}), flush=True)


def acquire_lock(handle: TextIO, shutdown: Shutdown) -> bool:
    waiting = False
    while not shutdown.requested:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            if not waiting:
                _log("worker_waiting_for_lock")
                waiting = True
            shutdown.wait(CLOCK_POLL_SECONDS)
    return False


def minute_slots(shutdown: Shutdown) -> Iterator[datetime]:
    wall, steady = utc_now(), monotonic()
    last_slot = _minute(wall)
    while not shutdown.requested:
        next_slot = last_slot + MINUTE
        remaining = (next_slot - wall).total_seconds()
        if shutdown.wait(min(CLOCK_POLL_SECONDS, remaining)):
            break
        now, elapsed = utc_now(), monotonic()
        slot = _minute(now)
        if slot > last_slot:
            wall_step = (now - wall).total_seconds() - (elapsed - steady)
            if slot != next_slot or wall_step > CLOCK_STEP_SECONDS:
                _log("ticks_omitted", reason_code="clock_advance", ticks=(slot - last_slot) // MINUTE)
                last_slot = slot
            else:
                last_slot = slot
                yield slot
                now, elapsed = utc_now(), monotonic()
                if _minute(now) > last_slot:
                    _log("ticks_omitted", reason_code="tick_overrun", ticks=(_minute(now) - last_slot) // MINUTE)
                    last_slot = _minute(now)
        wall, steady = now, elapsed


def _error_code(error: Exception) -> str:
    if isinstance(error, psycopg.Error) and error.sqlstate:
        return error.sqlstate
    return type(error).__name__


def _retryable(error: psycopg.Error) -> bool:
    state = error.sqlstate
    if state is None:
        return isinstance(error, (psycopg.OperationalError, psycopg.InterfaceError))
    return state.startswith("08") or state in RETRYABLE_SQLSTATES


def store_batch(password: str, slot: datetime, batch: tuple[Observation, ...]) -> int | None:
    for attempt in (1, 2):
        try:
            with connect_database(WORKER_ROLE, password) as connection:
                return insert_observations(connection, batch)
        except psycopg.Error as error:
            if attempt == 1 and _retryable(error):
                _log("batch_retry", slot_at=slot.isoformat(), db_error=_error_code(error))
                sleep(1)
                continue
            _log(
                "batch_discarded", slot_at=slot.isoformat(), attempted=len(batch),
                attempts=attempt, db_error=_error_code(error),
            )
            return None


def collect_minute(password: str, slot: datetime, shutdown: Shutdown) -> None:
    started = monotonic()
    deadline = started + (slot + MINUTE - utc_now()).total_seconds()
    try:
        with connect_database(WORKER_ROLE, password) as connection:
            due = select_due_targets(connection, slot)
    except (psycopg.Error, ConfigError, DatabaseConfigError) as error:
        _log(
            "tick_skipped", slot_at=slot.isoformat(),
            reason_code="catalog_unavailable", db_error=_error_code(error),
        )
        return

    observations = []
    for target in due:
        if (
            shutdown.requested
            or _minute(utc_now()) != slot
            or monotonic() + PROBE_DEADLINE_SECONDS > deadline
        ):
            break
        raw = run_probe(target)
        observation = normalize_observation(raw, target, slot, utc_now())
        observations.append(observation)
        _log(
            "observation_collected", slot_at=slot.isoformat(), service_id=target.id,
            state=observation.state, reason_code=observation.reason_code,
            dns_status=observation.dns_status, dns_ms=observation.dns_ms,
            tcp_status=observation.tcp_status, tcp_ms=observation.tcp_ms,
            tls_status=observation.tls_status, tls_ms=observation.tls_ms,
            http_stage_status=observation.http_stage_status, http_ms=observation.http_ms,
            tls_expiring_soon=observation.tls_expiring_soon,
        )
    inserted = store_batch(password, slot, tuple(observations)) if observations else 0
    _log(
        "tick_finished", slot_at=slot.isoformat(), elapsed_ms=round((monotonic() - started) * 1000),
        due=len(due), collected=len(observations), inserted=inserted,
        conflicts=len(observations) - inserted if inserted is not None else None,
        omitted=len(due) - (len(observations) if inserted is not None else 0),
    )


def main() -> int:
    shutdown = Shutdown()
    signal.signal(signal.SIGTERM, shutdown.request)
    signal.signal(signal.SIGINT, shutdown.request)
    try:
        with LOCK_FILE.open("a") as handle:
            if not acquire_lock(handle, shutdown):
                return 0
            password = read_password("DB_WORKER_PASSWORD_FILE", "db_worker_password")
            _log("worker_started")
            try:
                for slot in minute_slots(shutdown):
                    collect_minute(password, slot, shutdown)
            finally:
                _log("worker_stopped")
    except (OSError, DatabaseConfigError) as error:
        _log("worker_failed", error=_error_code(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
