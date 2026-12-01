import socket
import ssl
from http.client import HTTPConnection, HTTPSConnection

import pytest

from sentinel.config import FIXTURE_HOSTNAME, FIXTURE_IPV4

CA_FILE = "/run/secrets/fixture_ca"


def test_compose_dns_and_http_fixture():
    addresses = socket.getaddrinfo(FIXTURE_HOSTNAME, 8081, socket.AF_INET, socket.SOCK_STREAM)
    assert {address[4][0] for address in addresses} == {str(FIXTURE_IPV4)}
    connection = HTTPConnection(FIXTURE_HOSTNAME, 8081, timeout=2)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b"ok\n"
    finally:
        connection.close()


def test_verified_https_with_fixture_ca():
    context = ssl.create_default_context(cafile=CA_FILE)
    connection = HTTPSConnection(FIXTURE_HOSTNAME, 8443, context=context, timeout=2)
    try:
        connection.connect()
        certificate = connection.sock.getpeercert()
        assert ("DNS", FIXTURE_HOSTNAME) in certificate["subjectAltName"]
        lifespan = ssl.cert_time_to_seconds(certificate["notAfter"]) - ssl.cert_time_to_seconds(
            certificate["notBefore"]
        )
        assert lifespan == 7 * 24 * 60 * 60
        connection.request("GET", "/health")
        assert connection.getresponse().status == 200
    finally:
        connection.close()


def test_https_requires_fixture_trust():
    connection = HTTPSConnection(FIXTURE_HOSTNAME, 8443, timeout=2)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            connection.connect()
    finally:
        connection.close()


def test_https_rejects_the_wrong_identity():
    context = ssl.create_default_context(cafile=CA_FILE)
    connection = HTTPSConnection(str(FIXTURE_IPV4), 8443, context=context, timeout=2)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            connection.connect()
    finally:
        connection.close()
