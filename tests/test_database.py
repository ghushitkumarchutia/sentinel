import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege

from sentinel import check_once
from sentinel.config import load_targets
from sentinel.db import DatabaseConfigError, insert_observations, select_due_targets
from sentinel.setup_db import OWNER_ROLE, WEB_ROLE, WORKER_ROLE, SetupError, bootstrap
from sentinel.transform import no_evidence, normalize_observation

MANIFEST_PATH = Path(os.environ.get("SENTINEL_TARGETS_FILE", "/app/config/targets.toml"))
INSERT_CHECK = """
INSERT INTO public.checks (
    service_id, slot_at, observed_at, state, reason_code, dns_status, tcp_status,
    tls_status, http_stage_status
) VALUES ('fixture-tcp', %s, %s, 'UP', 'ok', 'ok', 'ok', 'not_applicable', 'not_applicable')
"""


def password(secret):
    return Path("/run/secrets", secret).read_text().rstrip("\n")


def connect(role, secret):
    return psycopg.connect(
        host=os.environ["DB_HOST"], dbname=os.environ["DB_NAME"], user=role,
        password=password(secret), autocommit=True, connect_timeout=2,
    )


@pytest.fixture
def owner():
    with connect(OWNER_ROLE, "db_owner_password") as connection:
        yield connection


def run_setup(path=MANIFEST_PATH):
    return subprocess.run(
        [sys.executable, "-m", "sentinel.setup_db"],
        env={**os.environ, "SENTINEL_TARGETS_FILE": str(path)},
        capture_output=True, text=True, timeout=15,
    )


def catalog(connection):
    return connection.execute("SELECT * FROM public.services ORDER BY id").fetchall()


def fixture_slot(connection):
    return connection.execute(
        "SELECT active_from FROM public.services WHERE id = 'fixture-tcp'"
    ).fetchone()[0]


def test_bootstrap_has_current_schema_and_preserves_catalog_on_repeat(owner):
    assert owner.execute("SELECT version FROM public.schema_version").fetchall() == [(1,)]
    before = catalog(owner)
    assert {row[0] for row in before} == {"fixture-tcp", "fixture-http", "fixture-https"}
    slot = fixture_slot(owner)
    inserted = owner.execute(
        INSERT_CHECK + " ON CONFLICT DO NOTHING RETURNING slot_at", (slot, slot)
    ).fetchone()
    try:
        result = run_setup()
        assert result.returncode == 0, result.stderr
        assert catalog(owner) == before
        assert owner.execute(
            "SELECT state FROM public.checks WHERE service_id = 'fixture-tcp' AND slot_at = %s", (slot,)
        ).fetchone() == ("UP",)
    finally:
        if inserted:
            owner.execute(
                "DELETE FROM public.checks WHERE service_id = 'fixture-tcp' AND slot_at = %s", (slot,)
            )


@pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        ("port = 8081", "port = 99999", "port must be"),
        ("period_s = 60", "period_s = 300", "changed its endpoint or cadence"),
    ],
)
def test_failed_setup_leaves_catalog_untouched(owner, tmp_path, before, after, message):
    snapshot = catalog(owner)
    manifest = tmp_path / "invalid.toml"
    manifest.write_text(MANIFEST_PATH.read_text().replace(before, after, 1))
    result = run_setup(manifest)
    assert result.returncode == 1
    assert message in result.stderr
    assert catalog(owner) == snapshot


def test_wrong_schema_version_blocks_setup(owner):
    snapshot = catalog(owner)
    targets = load_targets(MANIFEST_PATH)
    passwords = {WEB_ROLE: password("db_web_password"), WORKER_ROLE: password("db_worker_password")}
    with owner.transaction(force_rollback=True):
        owner.execute("UPDATE public.schema_version SET version = 2")
        with pytest.raises(SetupError, match="schema version must be 1"):
            bootstrap(owner, targets, passwords)
        assert catalog(owner) == snapshot


def test_reader_cannot_write_and_worker_can_only_insert_checks(owner):
    slot = fixture_slot(owner)
    with connect(WEB_ROLE, "db_web_password") as reader:
        assert reader.execute("SELECT version FROM public.schema_version").fetchone() == (1,)
        assert len(catalog(reader)) == 3
        with pytest.raises(InsufficientPrivilege):
            reader.execute(INSERT_CHECK, (slot, slot))
        with pytest.raises(InsufficientPrivilege):
            reader.execute("CREATE TEMP TABLE forbidden (id integer)")

    with connect(WORKER_ROLE, "db_worker_password") as worker:
        with worker.transaction(force_rollback=True):
            worker.execute(INSERT_CHECK, (slot, slot))
            assert worker.execute("SELECT count(*) FROM public.checks").fetchone()[0] >= 1
        with pytest.raises(InsufficientPrivilege):
            worker.execute("UPDATE public.services SET label = 'modified' WHERE id = 'fixture-tcp'")
        with pytest.raises(InsufficientPrivilege):
            worker.execute("DELETE FROM public.checks WHERE service_id = 'fixture-tcp'")


def test_runtime_roles_use_scram_passwords(owner):
    assert owner.execute(
        "SELECT bool_and(rolpassword LIKE 'SCRAM-SHA-256$%') FROM pg_catalog.pg_authid "
        "WHERE rolname IN ('sentinel_web', 'sentinel_worker')"
    ).fetchone() == (True,)
    with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
        psycopg.connect(
            host=os.environ["DB_HOST"], dbname=os.environ["DB_NAME"], user=WEB_ROLE,
            password="not-the-generated-password", connect_timeout=2,
        )


def test_check_constraints_and_replay_key(owner):
    slot = fixture_slot(owner)
    with owner.transaction(force_rollback=True):
        owner.execute(INSERT_CHECK, (slot, slot))
        assert owner.execute(
            INSERT_CHECK + " ON CONFLICT (service_id, slot_at) DO NOTHING", (slot, slot)
        ).rowcount == 0
        with pytest.raises(CheckViolation), owner.transaction():
            owner.execute(
                "UPDATE public.checks SET dns_ms = -1 WHERE service_id = 'fixture-tcp' AND slot_at = %s",
                (slot,),
            )


def test_catalog_replacement_retires_old_id_at_the_new_activation(owner):
    targets = load_targets(MANIFEST_PATH)
    replaced = targets[0]
    successor = replace(replaced, id="fixture-tcp-revised", period_s=300)
    passwords = {WEB_ROLE: password("db_web_password"), WORKER_ROLE: password("db_worker_password")}
    with owner.transaction(force_rollback=True):
        bootstrap(owner, [successor, *targets[1:]], passwords)
        retired_at, active_from = owner.execute(
            "SELECT old.retired_at, new.active_from FROM public.services old, public.services new "
            "WHERE old.id = %s AND new.id = %s",
            (replaced.id, successor.id),
        ).fetchone()
        assert retired_at == active_from
        assert active_from.second == active_from.microsecond == 0
        with pytest.raises(SetupError, match="cannot reuse retired target"):
            bootstrap(owner, targets, passwords)


def test_staged_https_observation_reaches_postgresql_as_worker(owner):
    service_id = "fixture-https"
    slot = owner.execute(
        "SELECT active_from FROM public.services WHERE id = %s", (service_id,)
    ).fetchone()[0]
    with connect(WORKER_ROLE, "db_worker_password") as worker:
        observation, stored = check_once.observe_once(worker, service_id, slot)
    try:
        assert stored
        assert (observation.state, observation.reason_code, observation.http_status) == ("UP", "ok", 200)
        assert observation.tls_expiring_soon
        persisted = owner.execute(
            "SELECT observed_at, state, dns_status, tcp_status, tls_status, http_stage_status, "
            "dns_ms, tcp_ms, tls_ms, http_ms, http_status, tls_expires_at, selected_ip "
            "FROM public.checks WHERE service_id = %s AND slot_at = %s",
            (service_id, slot),
        ).fetchone()
        assert persisted == (
            observation.observed_at, "UP", "ok", "ok", "ok", "ok",
            observation.dns_ms, observation.tcp_ms, observation.tls_ms, observation.http_ms,
            200, observation.tls_expires_at, observation.selected_ip,
        )
        assert all(value is not None and value >= 0 for value in persisted[6:10])
    finally:
        if stored:
            owner.execute(
                "DELETE FROM public.checks WHERE service_id = %s AND slot_at = %s", (service_id, slot)
            )


def test_an_inactive_or_unknown_catalog_target_never_starts_a_probe(owner, monkeypatch):
    def fail_if_called(target):
        pytest.fail(f"Unexpected probe for {target.id}")

    monkeypatch.setattr(check_once, "run_probe", fail_if_called)
    before_activation = fixture_slot(owner) - timedelta(minutes=1)
    with connect(WORKER_ROLE, "db_worker_password") as worker:
        with pytest.raises(DatabaseConfigError, match="inactive"):
            check_once.observe_once(worker, "fixture-tcp", before_activation)
        with pytest.raises(DatabaseConfigError, match="absent"):
            check_once.observe_once(worker, "unknown-target", before_activation)


def test_observation_rejects_an_open_transaction(owner, monkeypatch):
    monkeypatch.setattr(check_once, "run_probe", lambda target: pytest.fail("Unexpected probe"))
    with connect(WORKER_ROLE, "db_worker_password") as worker, worker.transaction():
        worker.execute("SELECT 1")
        with pytest.raises(DatabaseConfigError, match="idle autocommit"):
            check_once.observe_once(worker, "fixture-tcp", fixture_slot(owner))


def test_worker_batch_is_atomic_and_replay_preserves_the_first_result(owner):
    slot = fixture_slot(owner) + timedelta(minutes=10)
    completed_at = slot + timedelta(seconds=1)
    batch = tuple(
        normalize_observation(no_evidence(target, "probe_error", completed_at), target, slot, completed_at)
        for target in load_targets(MANIFEST_PATH)[:2]
    )
    invalid = replace(batch[1], dns_ms=-1)
    with connect(WORKER_ROLE, "db_worker_password") as worker, worker.transaction(force_rollback=True):
        with pytest.raises(CheckViolation):
            insert_observations(worker, (batch[0], invalid))
        query = "SELECT service_id, reason_code FROM public.checks WHERE slot_at = %s ORDER BY service_id"
        assert worker.execute(query, (slot,)).fetchall() == []
        assert insert_observations(worker, batch) == 2
        replay = (replace(batch[0], reason_code="probe_deadline"), batch[1])
        assert insert_observations(worker, replay) == 0
        assert worker.execute(query, (slot,)).fetchall() == sorted(
            (observation.service_id, "probe_error") for observation in batch
        )


def test_due_targets_respect_activation_retirement_grid_and_stored_checks(owner):
    slot = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
    earlier = slot - timedelta(minutes=1)
    with owner.transaction(force_rollback=True):
        owner.execute(
            "UPDATE public.services SET active_from = %s, retired_at = %s WHERE id = 'fixture-tcp'",
            (earlier, slot),
        )
        owner.execute(
            "UPDATE public.services SET active_from = %s, period_s = 300 WHERE id = 'fixture-http'",
            (earlier,),
        )
        owner.execute("UPDATE public.services SET active_from = %s WHERE id = 'fixture-https'", (slot,))
        assert [target.id for target in select_due_targets(owner, earlier)] == ["fixture-tcp"]
        due = select_due_targets(owner, slot)
        assert [target.id for target in due] == ["fixture-http", "fixture-https"]
        completed_at = slot + timedelta(seconds=1)
        https = due[1]
        observation = normalize_observation(
            no_evidence(https, "probe_deadline", completed_at), https, slot, completed_at,
        )
        assert insert_observations(owner, (observation,)) == 1
        assert [target.id for target in select_due_targets(owner, slot)] == ["fixture-http"]
        assert [target.id for target in select_due_targets(owner, slot + timedelta(minutes=1))] == [
            "fixture-https"
        ]
