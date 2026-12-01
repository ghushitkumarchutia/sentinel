import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege

from sentinel.config import load_targets
from sentinel.setup_db import OWNER_ROLE, WEB_ROLE, WORKER_ROLE, SetupError, bootstrap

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
