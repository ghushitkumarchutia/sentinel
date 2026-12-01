import re
import tomllib
from dataclasses import dataclass
from ipaddress import AddressValueError, IPv4Address
from pathlib import Path

FIXTURE_HOSTNAME = "fixture.sentinel.test"
FIXTURE_IPV4 = IPv4Address("172.30.250.10")
FIXTURE_PORTS = {"tcp": 8081, "http": 8081, "https": 8443}
TARGET_FIELDS = {"id", "label", "kind", "hostname", "ipv4", "port", "period_s"}
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
ORIGIN_PATH = re.compile(r"/(?!/)(?:[A-Za-z0-9._~!$&'()*+,;=:@/-]|%[0-9A-Fa-f]{2})*")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Target:
    id: str
    label: str
    kind: str
    hostname: str
    ipv4: IPv4Address
    port: int
    period_s: int
    path: str | None


def is_service_id(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 63 and SLUG.fullmatch(value) is not None


def parse_target(raw: object) -> Target:
    if not isinstance(raw, dict):
        raise ConfigError("expected a target table")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in FIXTURE_PORTS:
        raise ConfigError("kind must be tcp, http, or https")
    fields = TARGET_FIELDS if kind == "tcp" else TARGET_FIELDS | {"path"}
    if fields != raw.keys():
        raise ConfigError("target has missing or unknown fields for its kind")

    target_id = raw["id"]
    if not is_service_id(target_id):
        raise ConfigError("id must be a lowercase slug of at most 63 characters")

    label = raw["label"]
    if not isinstance(label, str) or not label.strip() or not label.isprintable():
        raise ConfigError("label must be nonempty printable text")

    hostname = raw["hostname"]
    if not isinstance(hostname, str) or not hostname.isascii():
        raise ConfigError("hostname must be an ASCII DNS name")
    hostname = hostname.removesuffix(".").lower()
    labels = hostname.split(".")
    if (
        len(hostname) > 253
        or labels[-1].isdigit()
        or not all(DNS_LABEL.fullmatch(part) for part in labels)
    ):
        raise ConfigError("hostname must be an ASCII DNS name")

    address = raw["ipv4"]
    if not isinstance(address, str):
        raise ConfigError("ipv4 must be an IPv4 address")
    try:
        ipv4 = IPv4Address(address)
    except AddressValueError:
        raise ConfigError("ipv4 must be an IPv4 address") from None

    port = raw["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError("port must be an integer between 1 and 65535")
    if hostname == FIXTURE_HOSTNAME or ipv4 == FIXTURE_IPV4:
        if (hostname, ipv4, port) != (FIXTURE_HOSTNAME, FIXTURE_IPV4, FIXTURE_PORTS[kind]):
            raise ConfigError("fixture hostname, IPv4 address, and port must match the Compose fixture")
    elif not ipv4.is_global or ipv4.is_multicast or ipv4.is_reserved:
        raise ConfigError("ipv4 must be globally routable unicast or the reserved fixture address")

    period_s = raw["period_s"]
    if type(period_s) is not int or period_s not in (60, 300):
        raise ConfigError("period_s must be 60 or 300")

    path = raw.get("path")
    if kind != "tcp" and (
        not isinstance(path, str) or len(path) > 256 or not ORIGIN_PATH.fullmatch(path)
    ):
        raise ConfigError("path must be an origin-relative URL path of at most 256 characters")

    return Target(target_id, label.strip(), kind, hostname, ipv4, port, period_s, path)


def load_targets(path: Path) -> list[Target]:
    try:
        with path.open("rb") as manifest:
            document = tomllib.load(manifest)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ConfigError("could not read a valid TOML target manifest") from None

    raw_targets = document.get("targets")
    if (
        document.keys() != {"targets"}
        or not isinstance(raw_targets, list)
        or not 1 <= len(raw_targets) <= 3
    ):
        raise ConfigError("manifest must contain one to three targets and no other top-level fields")

    targets = []
    ids = set()
    for index, raw in enumerate(raw_targets, start=1):
        try:
            target = parse_target(raw)
        except ConfigError as error:
            raise ConfigError(f"target {index}: {error}") from None
        if target.id in ids:
            raise ConfigError(f"duplicate target id: {target.id}")
        ids.add(target.id)
        targets.append(target)
    return targets
