# Sentinel

Sentinel monitors authorized TCP, HTTP, and HTTPS endpoints from a single host. It records DNS resolution, TCP reachability, TLS verification and expiry, and HTTP response status and timing. PostgreSQL stores the observations and Flask serves a read-only dashboard and API through Nginx.

## Quick start

Use Git, Docker with the Compose plugin, and `curl`. Allow about 4 GiB of Docker memory and 10 GiB of free disk space. The tested workstation used Docker Engine 29.8.2 and Compose 5.6.0. The default setup uses loopback port 8080 and Docker subnet `172.30.250.0/28`. Check that the port is free and the subnet does not overlap with local, VPN, or Docker routes. [Preflight checks](docs/runbook.md#first-hour-preflight)

Run from the repository root. The preparation step generates local database credentials and the fixture's TLS certificates. The build uses pinned images and Python dependencies.

```sh
(
  set -eu
  umask 077
  mkdir -p .local
  docker compose config --quiet
  docker compose --profile tools run --rm --no-deps --user "$(id -u):$(id -g)" prepare
  docker compose up -d --build --wait --wait-timeout 90
  curl -fsS http://127.0.0.1:8080/readyz
)
```

Readiness returns `{"status":"ready"}`. Open the dashboard and allow the worker to reach its first scheduled UTC slot. The three default checks run every 60 seconds against the same fixture. Use `docker compose down` to stop the local stack while preserving its database volume. [Local dashboard](http://127.0.0.1:8080/)

## Configuration

Copy `.env.example` to `.env` when overriding defaults. Use the configured proxy port in the dashboard and API URLs.

| Setting                 | Default                 | Purpose                                                       |
| ----------------------- | ----------------------- | ------------------------------------------------------------- |
| `SENTINEL_HTTP_PORT`    | `8080`                  | Loopback port published by Nginx                              |
| `SENTINEL_DB_NAME`      | `sentinel`              | Database name for a new PostgreSQL volume                     |
| `SENTINEL_LOCAL_DIR`    | `./.local`              | Directory for generated secrets and the fixture health marker |
| `SENTINEL_TARGETS_PATH` | `./config/targets.toml` | Read-only target manifest mounted into setup                  |

Create the configured local directory before running `prepare`. The manifest accepts one to three authorized checks with a 60- or 300-second cadence. Use a new service ID when changing an endpoint or cadence so earlier observations retain their meaning. [Environment example](.env.example) · [Target manifest](config/targets.toml) · [Apply a catalog change](docs/runbook.md#scheduled-collection)

## Tests and fault exercise

With the default Compose stack running, reproduce the fixture failure and recovery.

```sh
./scripts/check-demo.sh
```

The script checks that HTTP and HTTPS return 503 while TCP stays reachable and TLS verification succeeds. It then verifies recovery, stale status during a worker pause, and data persistence through PostgreSQL container replacement. Follow the isolated test procedure to run the full pytest suite with separate secrets and volumes. [Isolated tests and fault exercise](docs/runbook.md#local-fault-and-recovery-exercise)

## Architecture

```mermaid
flowchart LR
    Browser["Browser"] -->|Loopback or SSH tunnel| Proxy["Nginx reverse proxy"]
    Proxy --> Web["Gunicorn and Flask"]
    Web -->|Read reports| DB[("PostgreSQL")]
    Setup["One-shot setup"] -->|Initialize schema and catalog| DB
    Worker["Python worker"] -->|Probe| Fixture["Controlled fixture"]
    Worker -->|Write observations| DB
```

Nginx is the only service that publishes a host port, and it binds to loopback. PostgreSQL runs on an internal Compose network. A database key on `(service_id, slot_at)` prevents duplicate observations when a batch is retried.

**Observed availability** divides UP results by known results (UP and DOWN). **Known coverage** divides known results by expected slots. Reporting both keeps missed checks visible. Every measurement describes what the worker observed from its host. [Reporting rules](docs/runbook.md#state-and-reporting-rules)

## HTTP interface

| Endpoint                            | Purpose                                                                                       |
| ----------------------------------- | --------------------------------------------------------------------------------------------- |
| `GET /`                             | Dashboard                                                                                     |
| `GET /livez`                        | Web process liveness                                                                          |
| `GET /readyz`                       | Read access to the expected database schema version                                           |
| `GET /api/v1/services`              | Active services and their current status                                                      |
| `GET /api/v1/services/<service_id>` | Latest observation, recent checks, coverage, latency buckets, and failure and recovery events |

Service detail accepts `window=1h` (default) or `window=24h`.

```sh
curl -fsS 'http://127.0.0.1:8080/api/v1/services/fixture-https?window=1h'
```

## AWS deployment and cleanup

The verified deployment used Ubuntu 24.04 LTS on EC2 in Sydney with Terraform 1.17.2, Docker Engine 29.10.1, and Compose 5.8.1. Terraform limited inbound SSH to the operator's IPv4 `/32`. The dashboard was reached through an SSH tunnel to the EC2 proxy's loopback port.

The demo stack was decommissioned after a verified PostgreSQL restore. The runbook covers provisioning, host setup, deployment of a tested commit, access through SSH, and backup and resource reconciliation before and after teardown. [Sydney infrastructure](docs/runbook.md#sydney-infrastructure) · [EC2 deployment](docs/runbook.md#deploy-on-ec2) · [Backup and teardown](docs/runbook.md#backup-restore-and-teardown)

## Verified results

The EC2 run passed **145 tests** at revision `9fcb368`. After a host reboot, the worker resumed automatically and each target reported **59 of 60 known slots**. The final disposable restore matched **1,497 stored observations** before AWS teardown. [Test output](docs/evidence/tests.txt) · [Measured observations](docs/evidence/observations.json) · [Deployment record](docs/evidence/deployment.md)

<details>
<summary>HTTPS dashboard captured on EC2</summary>

![Sentinel dashboard showing the HTTPS fixture, historical coverage, and its failure and recovery events](docs/evidence/dashboard.png)

</details>

For startup, proxy, certificate, or SSH issues, use the runbook's troubleshooting checks. [Troubleshooting](docs/runbook.md#troubleshooting)
