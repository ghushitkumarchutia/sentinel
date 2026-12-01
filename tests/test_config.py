from ipaddress import IPv4Address

import pytest

from sentinel.config import ConfigError, Target, load_targets

MANIFEST = """
[[targets]]
id = "fixture-https"
label = "Fixture HTTPS"
kind = "https"
hostname = "fixture.sentinel.test"
ipv4 = "172.30.250.10"
port = 8443
period_s = 60
path = "/health"
"""


def parse(tmp_path, contents):
    path = tmp_path / "targets.toml"
    path.write_text(contents, encoding="utf-8")
    return load_targets(path)


def test_loads_canonical_target(tmp_path):
    targets = parse(tmp_path, MANIFEST.replace("fixture.sentinel.test", "FIXTURE.SENTINEL.TEST."))
    assert targets == [
        Target(
            "fixture-https", "Fixture HTTPS", "https", "fixture.sentinel.test",
            IPv4Address("172.30.250.10"), 8443, 60, "/health",
        )
    ]


def test_loads_tcp_without_path(tmp_path):
    contents = (
        MANIFEST.replace('kind = "https"', 'kind = "tcp"')
        .replace("port = 8443", "port = 8081")
        .replace('path = "/health"', "")
    )
    assert parse(tmp_path, contents)[0].path is None


def test_accepts_explicit_global_unicast_address(tmp_path):
    contents = (
        MANIFEST.replace("fixture.sentinel.test", "service.example")
        .replace("172.30.250.10", "93.184.216.34")
        .replace("port = 8443", "port = 65535")
        .replace("period_s = 60", "period_s = 300")
    )
    target = parse(tmp_path, contents)[0]
    assert (str(target.ipv4), target.port, target.period_s) == ("93.184.216.34", 65535, 300)


@pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        ('id = "fixture-https"', 'id = "Fixture/HTTPS"', "id must be"),
        ('id = "fixture-https"', f'id = "{"a" * 64}"', "id must be"),
        ('label = "Fixture HTTPS"', 'label = " "', "label must be"),
        ('kind = "https"', 'kind = ["https"]', "kind must be"),
        ('kind = "https"', 'kind = "tcp"', "missing or unknown fields"),
        ('path = "/health"', "", "missing or unknown fields"),
        ('path = "/health"', 'path = "/health"\nusername = "operator"', "missing or unknown fields"),
        ("fixture.sentinel.test", "münich.test", "ASCII DNS name"),
        ("fixture.sentinel.test", "localhost:8081", "ASCII DNS name"),
        ("fixture.sentinel.test", "169.254.169.254", "ASCII DNS name"),
        ("172.30.250.10", "2001:db8::10", "IPv4 address"),
        ("172.30.250.10", "172.30.250.11", "must match the Compose fixture"),
        ("fixture.sentinel.test", "other.test", "must match the Compose fixture"),
        ("port = 8443", "port = true", "integer between"),
        ("port = 8443", "port = 65536", "integer between"),
        ("port = 8443", "port = 443", "must match the Compose fixture"),
        ("period_s = 60", "period_s = 120", "period_s must be"),
        ("period_s = 60", "period_s = true", "period_s must be"),
        ('path = "/health"', 'path = "//other.test/health"', "origin-relative"),
        ('path = "/health"', 'path = "https://user:password@other.test/"', "origin-relative"),
        ('path = "/health"', 'path = "/health?debug=true"', "origin-relative"),
        ('path = "/health"', 'path = "/health#fragment"', "origin-relative"),
        ('path = "/health"', 'path = "/health\\tstatus"', "origin-relative"),
        ('path = "/health"', f'path = "/{"a" * 256}"', "origin-relative"),
    ],
)
def test_rejects_invalid_fields(tmp_path, before, after, message):
    with pytest.raises(ConfigError, match=message):
        parse(tmp_path, MANIFEST.replace(before, after))


@pytest.mark.parametrize(
    "address",
    ["0.0.0.0", "10.2.3.4", "100.64.0.1", "127.0.0.1",
     "169.254.169.254", "192.0.2.10", "224.0.0.1", "240.0.0.1"],
)
def test_rejects_disallowed_nonfixture_addresses(tmp_path, address):
    contents = MANIFEST.replace("fixture.sentinel.test", "other.test").replace("172.30.250.10", address)
    with pytest.raises(ConfigError, match="globally routable unicast"):
        parse(tmp_path, contents)


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("targets = [", "valid TOML"),
        ("targets = []", "one to three"),
        ("extra = true\n" + MANIFEST, "no other top-level fields"),
        (MANIFEST * 4, "one to three"),
        (MANIFEST * 2, "duplicate target id"),
    ],
)
def test_rejects_invalid_catalogs(tmp_path, contents, message):
    with pytest.raises(ConfigError, match=message):
        parse(tmp_path, contents)
