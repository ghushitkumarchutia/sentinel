import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import psycopg
import pytest

from sentinel import worker
from sentinel.config import load_targets
from sentinel.transform import no_evidence, normalize_observation

SLOT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self, wall):
        self.wall = wall
        self.elapsed = 1000

    def advance(self, seconds):
        self.wall += timedelta(seconds=seconds)
        self.elapsed += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock(SLOT + timedelta(seconds=54))
    monkeypatch.setattr(worker, "utc_now", lambda: clock.wall)
    monkeypatch.setattr(worker, "monotonic", lambda: clock.elapsed)
    monkeypatch.setattr(worker, "sleep", clock.advance)
    return clock


@pytest.fixture
def targets():
    return load_targets(Path(__file__).resolve().parents[1] / "config" / "targets.toml")


def test_scheduler_waits_for_next_minute_and_skips_overrun(clock, capsys):
    slots = worker.minute_slots(worker.Shutdown())
    assert next(slots) == SLOT + timedelta(minutes=1)
    clock.advance(135)
    assert next(slots) == SLOT + timedelta(minutes=4)
    log = json.loads(capsys.readouterr().out)
    assert (log["event"], log["reason_code"], log["ticks"]) == ("ticks_omitted", "tick_overrun", 2)


def test_scheduler_skips_forward_clock_steps_even_across_one_boundary(clock, monkeypatch, capsys):
    def stepped_sleep(seconds):
        clock.advance(seconds)
        clock.wall += timedelta(seconds=12)
        monkeypatch.setattr(worker, "sleep", clock.advance)

    monkeypatch.setattr(worker, "sleep", stepped_sleep)
    assert next(worker.minute_slots(worker.Shutdown())) == SLOT + timedelta(minutes=2)
    log = json.loads(capsys.readouterr().out)
    assert (log["reason_code"], log["ticks"]) == ("clock_advance", 1)


def test_scheduler_never_reuses_a_minute_after_clock_moves_back(clock):
    shutdown = worker.Shutdown()
    slots = worker.minute_slots(shutdown)
    assert next(slots) == SLOT + timedelta(minutes=1)
    clock.wall -= timedelta(seconds=90)
    assert next(slots) == SLOT + timedelta(minutes=2)
    shutdown.request()
    assert list(slots) == []


def test_waiting_worker_stops_without_acquiring_the_shared_lock(tmp_path, monkeypatch, capsys):
    path = tmp_path / "worker.lock"
    shutdown = worker.Shutdown()
    monkeypatch.setattr(worker, "sleep", lambda seconds: shutdown.request())
    with path.open("a") as first, path.open("a") as second:
        assert worker.acquire_lock(first, worker.Shutdown())
        assert not worker.acquire_lock(second, shutdown)
    assert json.loads(capsys.readouterr().out)["event"] == "worker_waiting_for_lock"
    with path.open("a") as released:
        assert worker.acquire_lock(released, worker.Shutdown())


@pytest.mark.parametrize("error", [psycopg.OperationalError(), psycopg.errors.LockNotAvailable()])
def test_database_replay_uses_the_same_normalized_batch_on_a_new_connection(clock, targets, monkeypatch, error):
    completed_at = SLOT + timedelta(seconds=2)
    target = targets[0]
    batch = (normalize_observation(no_evidence(target, "probe_error", completed_at), target, SLOT, completed_at),)
    first, second = object(), object()
    connect = Mock(side_effect=[nullcontext(first), nullcontext(second)])
    insert = Mock(side_effect=[error, 0])
    monkeypatch.setattr(worker, "connect_database", connect)
    monkeypatch.setattr(worker, "insert_observations", insert)
    assert worker.store_batch("test-password", SLOT, batch) == 0
    assert connect.call_count == 2
    assert [call.args[0] for call in insert.call_args_list] == [first, second]
    assert all(call.args[1] is batch for call in insert.call_args_list)
    assert clock.elapsed == 1001


@pytest.mark.parametrize(
    ("error", "attempts"),
    [(psycopg.errors.CheckViolation(), 1), (psycopg.OperationalError(), 2)],
)
def test_worker_discards_a_failed_batch_after_its_retry_limit(clock, targets, monkeypatch, error, attempts):
    target = targets[0]
    batch = (normalize_observation(None, target, SLOT, clock.wall),)
    connect = Mock(return_value=nullcontext(object()))
    insert = Mock(side_effect=error)
    monkeypatch.setattr(worker, "connect_database", connect)
    monkeypatch.setattr(worker, "insert_observations", insert)
    assert worker.store_batch("test-password", SLOT, batch) is None
    assert connect.call_count == insert.call_count == attempts


def test_database_lookup_failure_skips_the_tick_without_a_probe(monkeypatch, capsys):
    probe = Mock()
    insert = Mock()
    monkeypatch.setattr(worker, "connect_database", Mock(side_effect=psycopg.OperationalError()))
    monkeypatch.setattr(worker, "run_probe", probe)
    monkeypatch.setattr(worker, "store_batch", insert)
    worker.collect_minute("test-password", SLOT, worker.Shutdown())
    probe.assert_not_called()
    insert.assert_not_called()
    log = json.loads(capsys.readouterr().out)
    assert (log["event"], log["reason_code"], log["slot_at"]) == (
        "tick_skipped", "catalog_unavailable", SLOT.isoformat(),
    )


def test_shutdown_flushes_current_probe_without_starting_another(clock, targets, monkeypatch):
    clock.wall = SLOT
    shutdown = worker.Shutdown()

    def collect(target):
        shutdown.request()
        clock.advance(2)
        return no_evidence(target, "probe_error", clock.wall)

    probe = Mock(side_effect=collect)
    insert = Mock(return_value=1)
    monkeypatch.setattr(worker, "connect_database", Mock(return_value=nullcontext(object())))
    monkeypatch.setattr(worker, "select_due_targets", Mock(return_value=targets))
    monkeypatch.setattr(worker, "run_probe", probe)
    monkeypatch.setattr(worker, "store_batch", insert)
    worker.collect_minute("test-password", SLOT, shutdown)
    probe.assert_called_once_with(targets[0])
    assert insert.call_count == 1
    password, stored_slot, observations = insert.call_args.args
    assert password == "test-password"
    assert stored_slot == SLOT
    assert [(row.service_id, row.observed_at) for row in observations] == [(targets[0].id, clock.wall)]


def test_worker_does_not_start_a_probe_that_cannot_fit_in_the_minute(clock, targets, monkeypatch):
    probe = Mock()
    insert = Mock()
    monkeypatch.setattr(worker, "connect_database", Mock(return_value=nullcontext(object())))
    monkeypatch.setattr(worker, "select_due_targets", Mock(return_value=targets))
    monkeypatch.setattr(worker, "run_probe", probe)
    monkeypatch.setattr(worker, "store_batch", insert)
    worker.collect_minute("test-password", SLOT, worker.Shutdown())
    probe.assert_not_called()
    insert.assert_not_called()
