import errno
import json
import socket
import ssl
import subprocess
import sys
from dataclasses import replace
from ipaddress import IPv4Address
from itertools import count
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import urllib3

from sentinel import probe
from sentinel.config import FIXTURE_HOSTNAME, FIXTURE_IPV4, FIXTURE_PORTS, Target


def target(kind):
    return Target(
        f"fixture-{kind}", "Fixture", kind, FIXTURE_HOSTNAME, FIXTURE_IPV4,
        FIXTURE_PORTS[kind], 60, None if kind == "tcp" else "/health",
    )


def answer(address, port):
    return socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (str(address), port)


@pytest.fixture
def network(monkeypatch):
    resolver = Mock(return_value=[
        answer("192.0.2.44", 8443), answer(FIXTURE_IPV4, 8443),
    ])
    stream = MagicMock()
    stream.__enter__.return_value = stream
    socket_factory = Mock(return_value=stream)
    secured = MagicMock()
    secured.__enter__.return_value = secured
    secured.getpeercert.return_value = {"notAfter": "Dec  8 14:00:00 2026 GMT"}
    context = Mock()
    context.wrap_socket.return_value = secured
    context_factory = Mock(return_value=context)
    response = Mock()
    response.status = 200
    pool = Mock()
    pool.urlopen.return_value = response
    http_pool, https_pool = Mock(return_value=pool), Mock(return_value=pool)
    ticks = count(step=0.125)
    monkeypatch.setattr(probe, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(probe.socket, "getaddrinfo", resolver)
    monkeypatch.setattr(probe.socket, "socket", socket_factory)
    monkeypatch.setattr(probe.ssl, "create_default_context", context_factory)
    monkeypatch.setattr(probe.urllib3, "HTTPConnectionPool", http_pool)
    monkeypatch.setattr(probe.urllib3, "HTTPSConnectionPool", https_pool)
    return SimpleNamespace(
        resolver=resolver, stream=stream, socket_factory=socket_factory, context=context,
        context_factory=context_factory, response=response, pool=pool, http_pool=http_pool,
        https_pool=https_pool,
    )


def test_tcp_uses_only_the_approved_address(network):
    result = probe.probe_target(target("tcp"))
    assert result["state"] == "UP"
    assert result["selected_ip"] == str(FIXTURE_IPV4)
    assert result["stages"] == {
        "dns": {"status": "ok", "seconds": 0.125},
        "tcp": {"status": "ok", "seconds": 0.125},
        "tls": {"status": "not_applicable", "seconds": None},
        "http": {"status": "not_applicable", "seconds": None},
    }
    network.resolver.assert_called_once_with(FIXTURE_HOSTNAME, 8081, socket.AF_INET, socket.SOCK_STREAM)
    network.socket_factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
    network.stream.connect.assert_called_once_with((str(FIXTURE_IPV4), 8081))
    network.stream.settimeout.assert_called_once_with(2)
    network.stream.__exit__.assert_called_once()
    network.http_pool.assert_not_called()
    network.https_pool.assert_not_called()


@pytest.mark.parametrize("resolver_error", [None, socket.gaierror(socket.EAI_NONAME, "missing")])
def test_no_ipv4_skips_all_connections(network, resolver_error):
    network.resolver.return_value = []
    network.resolver.side_effect = resolver_error
    result = probe.probe_target(target("https"))
    assert (result["state"], result["reason_code"]) == ("DOWN", "dns_no_ipv4")
    assert result["stages"]["dns"] == {"status": "failed", "seconds": 0.125}
    assert result["stages"]["tcp"]["status"] == result["stages"]["tls"]["status"] == "skipped"
    assert result["stages"]["http"]["status"] == "skipped"
    network.socket_factory.assert_not_called()


def test_temporary_dns_error_is_unknown(network):
    network.resolver.side_effect = socket.gaierror(socket.EAI_AGAIN, "temporary")
    result = probe.probe_target(target("http"))
    assert (result["state"], result["reason_code"]) == ("UNKNOWN", "dns_temporary_error")
    assert result["stages"]["dns"]["status"] == "unknown"
    assert result["stages"]["tcp"]["status"] == result["stages"]["http"]["status"] == "skipped"
    network.socket_factory.assert_not_called()


def test_dns_address_mismatch_has_no_outbound_connection(network):
    network.resolver.return_value = [answer("192.0.2.44", 8443)]
    result = probe.probe_target(target("https"))
    assert (result["state"], result["reason_code"]) == ("UNKNOWN", "address_changed")
    assert result["selected_ip"] is None
    network.socket_factory.assert_not_called()
    network.https_pool.assert_not_called()


@pytest.mark.parametrize(
    ("error", "state", "reason"),
    [
        (ConnectionRefusedError(), "DOWN", "tcp_refused"),
        (ConnectionResetError(), "DOWN", "tcp_reset"),
        (TimeoutError(), "DOWN", "tcp_timeout"),
        (OSError(errno.EHOSTUNREACH, "unreachable"), "DOWN", "tcp_unreachable"),
        (OSError(errno.EMFILE, "local limit"), "UNKNOWN", "tcp_error"),
    ],
)
def test_tcp_errors_close_socket_and_preserve_dns(network, error, state, reason):
    network.stream.connect.side_effect = error
    result = probe.probe_target(target("https"))
    assert (result["state"], result["reason_code"]) == (state, reason)
    assert result["stages"]["dns"]["status"] == "ok"
    assert result["stages"]["tls"]["status"] == result["stages"]["http"]["status"] == "skipped"
    network.stream.close.assert_called_once()
    network.https_pool.assert_not_called()


def test_https_checks_sni_and_host_then_closes_after_headers(network):
    result = probe.probe_target(target("https"))
    assert (result["state"], result["http_status"]) == ("UP", 200)
    assert result["tls_expires_at"] == "2026-12-08T14:00:00+00:00"
    assert result["stages"]["tls"]["seconds"] == result["stages"]["http"]["seconds"] == 0.125
    network.context_factory.assert_called_once_with(cafile=probe.FIXTURE_CA_FILE)
    assert network.context.hostname_checks_common_name is False
    network.context.wrap_socket.assert_called_once_with(
        network.stream, server_hostname=FIXTURE_HOSTNAME,
    )
    arguments, options = network.https_pool.call_args
    assert arguments == (str(FIXTURE_IPV4),)
    assert options["port"] == 8443
    assert options["server_hostname"] == options["assert_hostname"] == FIXTURE_HOSTNAME
    assert options["timeout"].connect_timeout == options["timeout"].read_timeout == 2
    assert options["ssl_context"] is network.context
    network.pool.urlopen.assert_called_once_with(
        "GET", "/health", headers={"Host": f"{FIXTURE_HOSTNAME}:8443"},
        preload_content=False, redirect=False, retries=False,
    )
    network.response.close.assert_called_once()
    network.response.read.assert_not_called()
    network.pool.close.assert_called_once()


def test_nonfixture_https_uses_only_system_trust(network):
    approved = replace(target("https"), hostname="service.example",
                       ipv4=IPv4Address("93.184.216.34"), port=443)
    network.resolver.return_value = [answer(approved.ipv4, approved.port)]
    result = probe.probe_target(approved)
    assert result["state"] == "UP"
    network.context_factory.assert_called_once_with(cafile=None)
    assert network.pool.urlopen.call_args.kwargs["headers"] == {"Host": approved.hostname}


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (ssl.SSLCertVerificationError("invalid certificate"), "tls_certificate_invalid"),
        (TimeoutError(), "tls_timeout"),
    ],
)
def test_failed_tls_skips_http_and_has_no_expiry_evidence(network, failure, reason):
    network.context.wrap_socket.side_effect = failure
    result = probe.probe_target(target("https"))
    assert (result["state"], result["reason_code"]) == ("DOWN", reason)
    assert result["stages"]["tcp"]["status"] == "ok"
    assert result["stages"]["http"]["status"] == "skipped"
    assert result["tls_expires_at"] is None
    network.stream.__exit__.assert_called_once()
    network.https_pool.assert_not_called()


def test_missing_fixture_ca_is_a_local_failure(network):
    network.context_factory.side_effect = FileNotFoundError()
    result = probe.probe_target(target("https"))
    assert (result["state"], result["reason_code"]) == ("UNKNOWN", "tls_context_error")
    assert result["stages"]["tcp"]["status"] == "ok"
    assert result["stages"]["tls"]["status"] == "unknown"
    network.context.wrap_socket.assert_not_called()


@pytest.mark.parametrize("status", [302, 503])
def test_returned_http_failure_is_recorded_without_redirects_or_retries(network, status):
    network.response.status = status
    result = probe.probe_target(target("http"))
    assert (result["state"], result["reason_code"], result["http_status"]) == ("DOWN", "http_status", status)
    assert result["stages"]["http"]["status"] == "failed"
    network.pool.urlopen.assert_called_once_with(
        "GET", "/health", headers={"Host": f"{FIXTURE_HOSTNAME}:8081"},
        preload_content=False, redirect=False, retries=False,
    )
    network.response.close.assert_called_once()
    network.pool.close.assert_called_once()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (urllib3.exceptions.SSLError("second handshake failed"), "http_tls_error"),
        (urllib3.exceptions.ReadTimeoutError(None, "/health", "headers timed out"), "http_timeout"),
        (urllib3.exceptions.NewConnectionError(None, "connection refused"), "http_transport_error"),
    ],
)
def test_http_transport_failure_retains_verified_tls_evidence(network, error, reason):
    network.pool.urlopen.side_effect = error
    result = probe.probe_target(target("https"))
    assert (result["state"], result["reason_code"]) == ("DOWN", reason)
    assert result["stages"]["tls"]["status"] == "ok"
    assert result["tls_expires_at"] == "2026-12-08T14:00:00+00:00"
    assert result["http_status"] is None
    network.pool.close.assert_called_once()


def test_whole_child_deadline_uses_fixed_command_and_marks_missing_evidence(monkeypatch):
    run = Mock(side_effect=subprocess.TimeoutExpired(["python", "-m", "sentinel.probe"], 8))
    monkeypatch.setattr(probe.subprocess, "run", run)
    result = probe.run_probe(target("tcp"))
    assert (result["state"], result["reason_code"]) == ("UNKNOWN", "probe_deadline")
    assert result["stages"]["dns"] == {"status": "unknown", "seconds": None}
    assert result["stages"]["tls"] == {"status": "not_applicable", "seconds": None}
    args, options = run.call_args
    assert args[0] == [sys.executable, "-m", "sentinel.probe"]
    assert options["timeout"] == 8 and options.get("shell", False) is False
    sent = json.loads(options["input"])
    assert sent["ipv4"] == str(FIXTURE_IPV4) and "path" not in sent


@pytest.mark.parametrize("stdout", ["{broken", "x" * 4097])
def test_invalid_child_output_is_rejected(monkeypatch, stdout):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout, ""))
    monkeypatch.setattr(probe.subprocess, "run", run)
    assert probe.run_probe(target("https")) is None


def test_unexpected_child_failure_supplies_no_evidence(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 1, "", "private exception details"))
    monkeypatch.setattr(probe.subprocess, "run", run)
    result = probe.run_probe(target("https"))
    assert (result["state"], result["reason_code"]) == ("UNKNOWN", "probe_error")
    assert "private exception details" not in json.dumps(result)
