#!/bin/sh
set -eu
umask 077

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

cleanup() {
    status=$?
    trap - 0
    trap '' HUP INT TERM
    if [ "$status" = 0 ] && [ "$completed" = 0 ]; then
        status=1
    fi
    if [ -n "$report_pid" ]; then
        kill "$report_pid" 2>/dev/null || :
        wait "$report_pid" 2>/dev/null || :
    fi
    if [ -f "$marker_backup" ]; then
        mv -f "$marker_backup" "$marker" || status=1
    elif [ "$remove_marker_on_exit" = 1 ]; then
        rm -f "$marker" || status=1
    fi
    if [ "$recreating_db" = 1 ]; then
        docker compose up -d --no-deps --wait --wait-timeout 45 db || status=1
    fi
    if [ "$pausing_worker" = 1 ] && [ "$(docker inspect --format '{{.State.Paused}}' "$worker_id")" = true ]; then
        docker compose unpause worker || status=1
    fi
    if [ -n "$mount_check" ]; then
        rm -f "$mount_check" || status=1
    fi
    rm -f "$report_file" || status=1
    rmdir "$work_dir" || status=1
    exit "$status"
}

check_reports() {
    docker compose exec -T web python - "$@" > "$report_file" <<'PY' &
import json
import sys
from datetime import UTC, datetime
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from sentinel.config import FIXTURE_HOSTNAME, FIXTURE_PORTS
from sentinel.db import WEB_ROLE, connect_database, read_password, require_schema_version

CADENCE = 60
KINDS = ("tcp", "http", "https")
OPENER = build_opener(ProxyHandler({}))


def reports_before(deadline):
    reports = {}
    for kind in KINDS:
        request = Request(
            f"http://proxy:8080/api/v1/services/fixture-{kind}?window=1h",
            headers={"Host": "127.0.0.1"},
        )
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        with OPENER.open(request, timeout=min(3, remaining)) as response:
            report = json.load(response)
        service = report["service"]
        path = None if kind == "tcp" else "/health"
        if (
            (service["kind"], service["period_s"], service["hostname"], service["port"], service["path"])
            != (kind, CADENCE, FIXTURE_HOSTNAME, FIXTURE_PORTS[kind], path)
            or service["retired_at"] is not None
        ):
            raise SystemExit(f"Expected an active 60-second fixture-{kind} service.")
        reports[kind] = report
    return reports


def matching_slot(reports, status, previous, since, stale):
    slots = set()
    for kind, report in reports.items():
        check = report["latest"]
        state = "UP" if kind == "tcp" or status == 200 else "DOWN"
        if (
            check is None or report["current_status"] != ("STALE" if stale else state)
            or check["state"] != state or check["dns_status"] != "ok" or check["tcp_status"] != "ok"
        ):
            return None
        slot = datetime.fromisoformat(check["slot_at"])
        observed = datetime.fromisoformat(check["observed_at"])
        if previous is not None and slot <= previous:
            return None
        if since is not None and (slot <= since or observed < since):
            return None
        if kind != "tcp" and (
            check["http_status"] != status
            or check["http_stage_status"] != ("ok" if status == 200 else "failed")
            or check["reason_code"] != ("ok" if status == 200 else "http_status")
        ):
            return None
        if kind == "https" and (
            check["tls_status"] != "ok" or check["tls_expires_at"] is None
            or datetime.fromisoformat(check["tls_expires_at"]) <= observed
        ):
            return None
        slots.add(slot)
    return slots.pop() if len(slots) == 1 else None


def verify_events(reports, baseline, failed, recovered):
    for kind in ("http", "https"):
        events = [
            (datetime.fromisoformat(event["slot_at"]), event["type"], event["previous_state"])
            for event in reports[kind]["events"]
        ]
        transitions = sorted(event for event in events if baseline < event[0] <= recovered)
        if (
            [(event[1], event[2]) for event in transitions] != [("failure", "UP"), ("recovery", "DOWN")]
            or not transitions[0][0] <= failed < transitions[1][0]
        ):
            raise SystemExit(f"Expected one failure and one recovery for fixture-{kind}.")


def wait_for_slot(status, previous=None, since=None, stale=False):
    budget = 2 * CADENCE + (15 if stale else 0)
    if since is not None:
        budget -= max(0, (datetime.now(UTC) - since).total_seconds())
    deadline = monotonic() + budget
    expected = "STALE with last state UP" if stale else f"fixture HTTP {status} with working TCP and TLS"
    detail = "no reports received"
    while monotonic() < deadline:
        try:
            reports = reports_before(deadline)
        except HTTPError as error:
            if error.code == 404:
                raise SystemExit("The configured fixture services are required for this demo.") from None
            detail = f"API HTTP {error.code}"
        except (OSError, ValueError) as error:
            detail = type(error).__name__
        else:
            detail = ", ".join(f"{kind} {report['current_status']}" for kind, report in reports.items())
            slot = matching_slot(reports, status, previous, since, stale)
            if slot is not None and monotonic() <= deadline:
                return slot, reports
        sleep(max(0, min(1, deadline - monotonic())))
    raise SystemExit(f"Timed out waiting for {expected} ({detail}).")


def database_snapshot():
    password = read_password("DB_WEB_PASSWORD_FILE", "db_web_password")
    with connect_database(WEB_ROLE, password) as connection:
        require_schema_version(connection)
        services, checks, latest = connection.execute(
            "SELECT (SELECT count(*) FROM public.services), count(*), max(slot_at) FROM public.checks"
        ).fetchone()
    if latest is None:
        raise SystemExit("The persistence check requires stored observations.")
    return {"services": services, "checks": checks, "latest_slot": latest.isoformat()}


action, *args = sys.argv[1:]
if action == "snapshot":
    print(json.dumps(database_snapshot()))
elif action == "stale":
    baseline, failed, recovered = map(datetime.fromisoformat, args)
    slot, reports = wait_for_slot(200, stale=True)
    verify_events(reports, baseline, failed, recovered)
    print(slot.isoformat())
else:
    status, after, changed = args
    previous = datetime.fromisoformat(after) if after else None
    since = datetime.fromtimestamp(int(changed), UTC) if changed else None
    slot, _ = wait_for_slot(int(status), previous, since)
    print(slot.isoformat())
PY
    report_pid=$!
    if wait "$report_pid"; then
        report_pid=
    else
        report_status=$?
        report_pid=
        return "$report_status"
    fi
}

[ "$#" -eq 0 ] || fail "Select the Compose project with COMPOSE_PROJECT_NAME."
cd "$(dirname "$0")/.."

proxy_address=$(docker compose port proxy 8080)
case "$proxy_address" in
    127.0.0.1:*) ;;
    *) fail "Expected a published IPv4 loopback proxy address." ;;
esac
curl --noproxy '*' -fsS --max-time 6 "http://$proxy_address/readyz" > /dev/null

worker_id=$(docker compose ps -q worker)
[ -n "$worker_id" ] || fail "Start the Compose worker before running the demo."
[ "$(docker inspect --format '{{.State.Running}} {{.State.Paused}}' "$worker_id")" = "true false" ] ||
    fail "The demo requires one running, unpaused worker."

marker_dir=$(docker compose config --format json fixture | docker compose exec -T web python -c '
import json
import sys

volumes = json.load(sys.stdin)["services"]["fixture"]["volumes"]
print(next(volume["source"] for volume in volumes
           if volume["type"] == "bind" and volume["target"] == "/run/fixture-health"))
')
marker=$marker_dir/healthy
work_dir=$marker_dir/.check-demo
marker_backup=$work_dir/healthy
report_file=$work_dir/report
report_pid=
mount_check=
remove_marker_on_exit=0
recreating_db=0
pausing_worker=0
completed=0

mkdir "$work_dir" || fail "Could not reserve the demo directory $work_dir."
trap cleanup 0
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

mount_check=$(mktemp "$work_dir/mount.XXXXXXXX")
docker compose exec -T fixture test -f "/run/fixture-health/${work_dir##*/}/${mount_check##*/}" ||
    fail "The running fixture uses a different health directory. Check the Compose project and local directory."
[ ! -L "$marker" ] && { [ ! -e "$marker" ] || [ -f "$marker" ]; } ||
    fail "Expected a regular health marker."

changed=
if [ ! -f "$marker" ]; then
    remove_marker_on_exit=1
    changed=$(date +%s)
    : > "$marker"
fi
check_reports slot 200 "" "$changed"
baseline_slot=$(cat "$report_file")
printf 'Healthy baseline at %s\n' "$baseline_slot"

changed=$(date +%s)
if [ "$remove_marker_on_exit" = 1 ]; then
    rm "$marker"
else
    mv "$marker" "$marker_backup"
fi
printf 'Fixture health marker removed. Waiting for a committed HTTP 503 batch.\n'
check_reports slot 503 "$baseline_slot" "$changed"
failed_slot=$(cat "$report_file")
printf 'HTTP and HTTPS returned 503 at %s. TCP stayed UP and HTTPS verified TLS.\n' "$failed_slot"

changed=$(date +%s)
if [ "$remove_marker_on_exit" = 1 ]; then
    : > "$marker"
else
    mv "$marker_backup" "$marker"
fi
printf 'Fixture health marker restored. Waiting for a committed recovery batch.\n'
check_reports slot 200 "$failed_slot" "$changed"
recovered_slot=$(cat "$report_file")
printf 'HTTP and HTTPS returned 200 at %s\n' "$recovered_slot"

pausing_worker=1
docker compose pause worker
printf 'Worker paused. Waiting for STALE and completed failure and recovery events.\n'
check_reports stale "$baseline_slot" "$failed_slot" "$recovered_slot"
stale_slot=$(cat "$report_file")
printf 'All three services are STALE with last state UP. HTTP and HTTPS each have one failure and one recovery.\n'

check_reports snapshot
before=$(cat "$report_file")
db_id=$(docker compose ps -q db)
[ -n "$db_id" ] || fail "The database container could not be identified."
recreating_db=1
docker compose up -d --no-deps --force-recreate --wait --wait-timeout 45 db
recreating_db=0
new_db_id=$(docker compose ps -q db)
[ -n "$new_db_id" ] && [ "$new_db_id" != "$db_id" ] || fail "Expected a new database container."
check_reports snapshot
after=$(cat "$report_file")
[ "$before" = "$after" ] || fail "PostgreSQL snapshot changed after recreation. Before $before. After $after."
printf 'PostgreSQL recreated and retained %s\n' "$after"

changed=$(date +%s)
docker compose unpause worker
pausing_worker=0
check_reports slot 200 "$stale_slot" "$changed"
resumed_slot=$(cat "$report_file")
printf 'Collection resumed with a fresh UP batch at %s\n' "$resumed_slot"
completed=1
