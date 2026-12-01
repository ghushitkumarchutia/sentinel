import errno
import json
import socket
import ssl
import subprocess
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from time import monotonic

import urllib3

from sentinel.config import FIXTURE_HOSTNAME, Target, parse_target
from sentinel.transform import (
    PROBE_DEADLINE_SECONDS,
    STAGE_FAILURES,
    no_evidence,
    stages_without_measurements,
)

IO_TIMEOUT_SECONDS = 2
FIXTURE_CA_FILE = "/run/secrets/fixture_ca"
MAX_RESULT_LENGTH = 4096
NO_IPV4_ERRORS = {socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}


class _ProbeFailure(Exception):
    pass


def _resolve(target: Target) -> None:
    try:
        answers = socket.getaddrinfo(
            target.hostname, target.port, socket.AF_INET, socket.SOCK_STREAM
        )
    except socket.gaierror as error:
        if error.errno in NO_IPV4_ERRORS:
            raise _ProbeFailure("dns_no_ipv4") from None
        if error.errno == socket.EAI_AGAIN:
            raise _ProbeFailure("dns_temporary_error") from None
        raise _ProbeFailure("dns_error") from None
    except OSError:
        raise _ProbeFailure("dns_error") from None
    if not answers:
        raise _ProbeFailure("dns_no_ipv4")
    if not any(answer[4][0] == str(target.ipv4) for answer in answers):
        raise _ProbeFailure("address_changed")


def _connect_tcp(target: Target) -> socket.socket:
    try:
        stream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        raise _ProbeFailure("tcp_error") from None
    try:
        stream.settimeout(IO_TIMEOUT_SECONDS)
        stream.connect((str(target.ipv4), target.port))
    except OSError as error:
        stream.close()
        if isinstance(error, ConnectionRefusedError):
            raise _ProbeFailure("tcp_refused") from None
        if isinstance(error, ConnectionResetError):
            raise _ProbeFailure("tcp_reset") from None
        if isinstance(error, TimeoutError):
            raise _ProbeFailure("tcp_timeout") from None
        if error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
            raise _ProbeFailure("tcp_unreachable") from None
        raise _ProbeFailure("tcp_error") from None
    return stream


def _verify_tls(target: Target, stream: socket.socket) -> tuple[ssl.SSLContext, datetime]:
    try:
        context = ssl.create_default_context(
            cafile=FIXTURE_CA_FILE if target.hostname == FIXTURE_HOSTNAME else None
        )
        context.hostname_checks_common_name = False
    except OSError:
        raise _ProbeFailure("tls_context_error") from None

    try:
        with context.wrap_socket(stream, server_hostname=target.hostname) as secured:
            certificate = secured.getpeercert()
            expires_at = datetime.fromtimestamp(ssl.cert_time_to_seconds(certificate["notAfter"]), UTC)
    except ssl.SSLCertVerificationError:
        raise _ProbeFailure("tls_certificate_invalid") from None
    except TimeoutError:
        raise _ProbeFailure("tls_timeout") from None
    except (ssl.SSLError, ConnectionError):
        raise _ProbeFailure("tls_handshake_failed") from None
    except OSError:
        raise _ProbeFailure("tls_error") from None
    return context, expires_at


def _get_http_status(target: Target, context: ssl.SSLContext | None) -> tuple[int, float]:
    if target.path is None:
        raise ValueError("HTTP probes require an origin-relative path")
    address = str(target.ipv4)
    timeout = urllib3.Timeout(connect=IO_TIMEOUT_SECONDS, read=IO_TIMEOUT_SECONDS)
    if context is None:
        pool = urllib3.HTTPConnectionPool(address, port=target.port, timeout=timeout)
    else:
        pool = urllib3.HTTPSConnectionPool(
            address,
            port=target.port,
            timeout=timeout,
            ssl_context=context,
            server_hostname=target.hostname,
            assert_hostname=target.hostname,
        )
    default_port = 443 if context is not None else 80
    authority = target.hostname if target.port == default_port else f"{target.hostname}:{target.port}"

    try:
        started = monotonic()
        response = pool.urlopen(
            "GET", target.path, headers={"Host": authority},
            preload_content=False, redirect=False, retries=False,
        )
        elapsed = monotonic() - started
        try:
            status = response.status
        finally:
            response.close()
    except (urllib3.exceptions.SSLError, ssl.SSLError):
        raise _ProbeFailure("http_tls_error") from None
    except urllib3.exceptions.NewConnectionError:
        raise _ProbeFailure("http_transport_error") from None
    except (urllib3.exceptions.TimeoutError, TimeoutError):
        raise _ProbeFailure("http_timeout") from None
    except (urllib3.exceptions.HTTPError, ConnectionError):
        raise _ProbeFailure("http_transport_error") from None
    finally:
        pool.close()
    if type(status) is not int or not 100 <= status <= 599:
        raise _ProbeFailure("http_transport_error")
    return status, elapsed


def _measure(stages: dict, name: str, operation, *args):
    started = monotonic()
    status = "unknown"
    try:
        result = operation(*args)
    except _ProbeFailure as error:
        status = STAGE_FAILURES[str(error)][1]
        raise
    except Exception:
        raise _ProbeFailure("probe_error") from None
    else:
        status = "ok"
        return result
    finally:
        stages[name] = {"status": status, "seconds": monotonic() - started}


def probe_target(target: Target) -> dict:
    stages = stages_without_measurements(target.kind, "skipped")
    selected_ip = None
    context, expires_at = None, None
    http_status = None
    state, reason = "UP", "ok"
    try:
        _measure(stages, "dns", _resolve, target)
        selected_ip = str(target.ipv4)
        with _measure(stages, "tcp", _connect_tcp, target) as stream:
            if target.kind == "https":
                context, expires_at = _measure(stages, "tls", _verify_tls, target, stream)
        if target.kind != "tcp":
            http_status, elapsed = _measure(stages, "http", _get_http_status, target, context)
            stages["http"]["seconds"] = elapsed
            if not 200 <= http_status < 300:
                stages["http"]["status"] = "failed"
                state, reason = "DOWN", "http_status"
    except _ProbeFailure as error:
        reason = str(error)
        state = "DOWN" if STAGE_FAILURES.get(reason, (None, "unknown"))[1] == "failed" else "UNKNOWN"
    return {
        "observed_at": datetime.now(UTC).isoformat(),
        "state": state,
        "reason_code": reason,
        "stages": stages,
        "selected_ip": selected_ip,
        "http_status": http_status,
        "tls_expires_at": expires_at.isoformat() if expires_at is not None else None,
    }


def run_probe(target: Target) -> object:
    request = asdict(target)
    request["ipv4"] = str(target.ipv4)
    if target.path is None:
        del request["path"]
    try:
        child = subprocess.run(
            [sys.executable, "-m", "sentinel.probe"],
            input=json.dumps(request),
            capture_output=True,
            encoding="utf-8",
            timeout=PROBE_DEADLINE_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return no_evidence(target, "probe_deadline", datetime.now(UTC))
    except OSError:
        return no_evidence(target, "probe_error", datetime.now(UTC))
    except UnicodeError:
        return None
    if child.returncode:
        return no_evidence(target, "probe_error", datetime.now(UTC))
    if len(child.stdout) > MAX_RESULT_LENGTH:
        return None
    try:
        return json.loads(child.stdout)
    except (ValueError, RecursionError):
        return None


def main() -> int:
    try:
        target = parse_target(json.load(sys.stdin))
        print(json.dumps(probe_target(target), allow_nan=False))
    except (ValueError, OSError, RecursionError):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
