# Sentinel runbook

## Decision 001 — Authorized targets and observations

The [approved development plan](../dev/Sentinel-Development-Plan.md) governs implementation. It selects urllib3 for connections to a pinned address, SQL for historical aggregation, and Terraform for the later AWS deployment.

[The target manifest](../config/targets.toml) authorizes three checks against one project-owned Docker fixture. The TCP and HTTP checks share port 8081. HTTPS uses port 8443. Both web checks request `/health`. The Compose `probe` network reserves `172.30.250.10` for `fixture.sentinel.test` on `172.30.250.0/28`. These three checks share one host and failure domain. The `.test` name is reserved for private testing. [RFC 2606](https://www.rfc-editor.org/rfc/rfc2606.html)

The manifest is a TOML `targets` array containing one to three entries. Each entry has an immutable lowercase slug `id` of 1–63 characters, a label, kind, ASCII DNS hostname, approved IPv4 address, port in 1–65535 and `period_s` of 60 or 300. HTTP and HTTPS require an origin-relative path of at most 256 characters with no scheme, authority, query, fragment or control characters. TCP omits the path. Setup rejects duplicate IDs, unknown fields and malformed entries. The fixture is the sole private-address exception. A future external target requires explicit operator authorization and a pinned, globally routable unicast IPv4 address.

### Request, probe and storage paths

| Path                    | Expected behavior                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Browser to database     | The browser uses `127.0.0.1:8080` in development. On EC2, laptop port 18080 forwards through SSH to that loopback address on the instance. Nginx passes the request to Gunicorn/Flask on `front` via port 8000. Flask reads PostgreSQL on the internal `data` network via port 5432. Only Nginx publishes a port.                                                                                                                     |
| AWS route               | VPC `10.42.0.0/16` contains the public `10.42.1.0/24` subnet. Its route table retains the VPC-local route and sends `0.0.0.0/0` to the internet gateway. The instance gets a public IPv4. The security group accepts TCP 22 from the operator's current public IPv4 `/32`. The route enables reachability and the security group controls access.                                                                                     |
| Worker to target        | Resolve the approved name from the worker's network namespace. If the pinned IPv4 appears in the answer, connect to that IP and the configured port. For HTTPS, verify the leaf's chain and DNS SAN using the fixture CA. On the separate web request, preserve the HTTP `Host` authority, including a non-default port, and the HTTPS SNI name. The worker receives the CA certificate. The CA signing key stays off runtime mounts. |
| Observation to database | One row uses the key `(service_id, slot_at)`. `slot_at` is the scheduled UTC instant on the cadence grid. `observed_at` records completion. A retry of the same normalized result uses the same key and `ON CONFLICT DO NOTHING`, leaving the original sample intact. A different service can use the same slot.                                                                                                                      |

Compose supplies DNS within its networks. The worker's lookup can use cached answers, and DNS can use UDP or TCP. SSH protects the operator connection, while HTTPS verification authenticates the monitored endpoint. [Compose networking](https://docs.docker.com/compose/how-tos/networking/) · [AWS routing](https://docs.aws.amazon.com/vpc/latest/userguide/route-table-options.html) · [TLS service identity](https://www.rfc-editor.org/rfc/rfc9525.html) · [PostgreSQL conflict handling](https://www.postgresql.org/docs/17/sql-insert.html)

### State and reporting rules

| State                          | Meaning                                                                                                                                                                                                                                |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `UP`                           | All applicable stages succeed. A TCP check ends at connection success. HTTP and HTTPS require an HTTP 2xx response, and HTTPS also requires a verified certificate.                                                                    |
| `DOWN`                         | A stage reports a target failure from the worker's location, such as no IPv4 answer, a refused connection, an attributable I/O timeout, failed certificate verification or a non-2xx HTTP status. Keep evidence from completed stages. |
| `UNKNOWN`                      | The worker cannot determine health. Examples include a transient resolver error, an answer missing the approved IP, a probe deadline or an invalid result. An address mismatch prevents the connection.                                |
| Missing, `NO DATA` and `STALE` | A missing slot has no stored row. Before the first row, display `NO DATA`. A latest observation older than two periods is `STALE`, with its last observed state still visible.                                                         |

Use stage statuses `ok`, `failed`, `unknown`, `skipped` and `not_applicable`. An HTTP 503 can follow successful DNS, TCP and TLS. A certificate-expiry warning applies when a verified leaf has at most 14 days of positive validity left.

Activation is inclusive and retirement exclusive at UTC minute boundaries. A changed endpoint or cadence requires a new ID. Calculate observed availability as `up / (up + down)` and known coverage as `(up + down) / expected`. Count expected slots on the Unix-epoch cadence grid within the active lifetime and reporting window. The current UTC minute is outside completed history. Report unknown and missing counts separately. An empty denominator displays no data.

The first known `DOWN`, or a known `UP → DOWN` transition, records a failure. A known `DOWN → UP` transition records recovery. Skip repeated states, flag intervening unknown or missing slots and carry in the preceding known sample at a window boundary. The sequence `UP, DOWN, DOWN, UNKNOWN, missing, UP` yields 50% availability, 4/6 known coverage, one failure and one recovery.

## First-hour preflight

On 1 December 2026, Docker Desktop reported Engine 29.8.2, Compose 5.6.0 and 3.82 GiB of usable memory. Terraform 1.17.2 ran locally and the workstation had 59 GiB free. Both loopback ports could bind. The fixture subnet had no overlap with the inspected host routes or Docker networks. Disposable checks verified Compose DNS, file access by UID, build-context exclusions and PostgreSQL replay behavior.

- Check `docker info`, `docker compose version`, `terraform version` and available disk. The local target is roughly 4 GiB for Docker and 10 GiB free on the workstation.
- Check that `127.0.0.1:8080` and `127.0.0.1:18080` can bind. Compare `172.30.250.0/28` against host routes and Docker IPAM ranges. On macOS use `netstat -rn -f inet` for the host routes. Recheck if a VPN, Docker network or published service changes.
- Keep generated project credentials and database dumps under `.local/`, outside Git and the build context. Save Terraform plans with a `.tfplan` suffix. Track the nonsecret environment and Terraform examples and the provider lock file when they are introduced. [Git ignore rules](https://git-scm.com/docs/gitignore) · [Docker build context](https://docs.docker.com/build/concepts/context/#dockerignore-files)

### AWS preflight

The operator chose Sydney (`ap-southeast-2`). Read-only checks on 1 December 2026 confirmed the account and region, the matching `sentinel-ec2` public key, `t3.small` availability, the operator's public IPv4, and access to AWS Budgets. IAM policy simulation allowed all 34 tested EC2/VPC actions. Recheck the regional AMI and operator IPv4 before provisioning and configure a budget alert.

The preflight found Canonical Ubuntu 24.04 amd64 AMI `ami-0c66e65aa653719c5`. To repeat the selection, use `aws ec2 describe-images` in Sydney with Canonical owner `099720109477`. Filter for state `available`, architecture `x86_64`, HVM, EBS and name `ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*`. Pin the verified regional AMI during the Terraform phase. [AWS identity](https://docs.aws.amazon.com/cli/latest/reference/sts/get-caller-identity.html) · [Canonical AMI lookup](https://ubuntu.com/aws/docs/aws-how-to/instances/find-ubuntu-images/) · [AWS key pairs](https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-key-pairs.html)

## Local bootstrap

From the repository root, prepare the local secrets, then start the Compose stack.

```sh
umask 077
mkdir -p .local
docker compose --profile tools run --rm --no-deps --user "$(id -u):$(id -g)" prepare
docker compose up -d --build
docker compose wait setup
docker compose logs setup
```

Setup reports schema version 1 and the number of configured targets. The PostgreSQL volume preserves the catalog and observations across container replacement. PostgreSQL and the fixture are reachable on their Compose networks.

### Open the dashboard

Open [Sentinel on loopback](http://127.0.0.1:8080/). Select a service and history window, then use Refresh for an immediate update. The page updates every minute while it is visible. `SENTINEL_HTTP_PORT` changes the local proxy port and defaults to 8080.

Nginx publishes only the loopback port. The web service uses the PostgreSQL reader role. `/livez` checks the web process, and `/readyz` checks the database schema. Nginx resolves the web container through Docker DNS when its address changes. [Nginx upstream resolution](https://nginx.org/en/docs/http/ngx_http_upstream_module.html#server) · [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)

```sh
docker compose exec -T proxy nginx -t
curl -fsS http://127.0.0.1:8080/readyz
```

For a 502, check `docker compose ps` and `docker compose logs proxy web`. A 503 from readiness or the report API indicates a failed database or schema check. Look for the error class or SQLSTATE in the web log.

Preparation uses the OpenSSL binary already in the pinned Debian-based PostgreSQL image. It keeps the generated files inside the private `.local/` directory. Individual Compose secret mounts let their intended consumers read the required files. The local CA signing key is discarded after issuance. To renew an expired certificate, stop the fixture, move `.local/secrets/fixture` aside, rerun preparation and recreate the fixture so it loads the new certificate. [Compose file secrets](https://docs.docker.com/compose/how-tos/use-secrets/) · [OpenSSL certificate extensions](https://docs.openssl.org/3.5/man5/x509v3_config/)

The fixture returns 200 from `/health` while `.local/fixture-health/healthy` exists and 503 when that file is absent. Preparation preserves the marker's current state after the first run.

### Scheduled collection

After setup succeeds and the fixture is healthy, the worker waits until the next UTC minute. It holds an exclusive file lock on the project's shared `worker_lock` volume for its lifetime. A second worker waits for that lock. This protects collection within one Compose project on one host. [Python file locks](https://docs.python.org/3.14/library/fcntl.html#fcntl.flock)

Use `docker compose logs worker` to see JSON log entries for collected observations, inserted rows, replay conflicts and skipped ticks. If the database is unavailable at target lookup, collection skips that minute. A transient batch write failure gets one replay of the same observations. Following restart, the worker starts at the next UTC minute. Skipped and uncommitted slots appear as gaps in history.

For a catalog change, stop collection while applying the updated manifest.

```sh
docker compose stop worker
docker compose run --rm setup && docker compose up -d worker
```

### Record one observation

From the repository root, select an active target ID for a single check.

```sh
docker compose --profile tools run --rm --build check-once fixture-https
```

The command reads the PostgreSQL catalog using the worker role and chooses the current UTC slot on the target's cadence. A newly configured target becomes eligible at its first aligned slot. The command gives the probe subprocess eight seconds to return a result, validates the result, and inserts one observation. The output reports stage timings in milliseconds, certificate expiry and a `stored` flag. A false flag means the database already holds that service and slot. The observation state describes the target, while the command exit code reports whether the check could be processed. [Python subprocess timeout](https://docs.python.org/3.14/library/subprocess.html#subprocess.run) · [urllib3 pinned HTTPS transport](https://urllib3.readthedocs.io/en/2.8.0/advanced-usage.html#custom-sni-hostname)

## Local fault and recovery exercise

Use `sentinel-test` as a disposable Compose project with its own secrets and volumes. Stop the regular stack to release the fixture subnet and proxy port while preserving its database volume.

```sh
docker compose down

(
  set -eu
  umask 077
  export COMPOSE_PROJECT_NAME=sentinel-test
  export SENTINEL_LOCAL_DIR=./.local/test
  mkdir -p "$SENTINEL_LOCAL_DIR"
  trap 'docker compose --profile test down --volumes' 0
  trap 'exit 1' HUP INT TERM
  docker compose --profile tools run --rm --no-deps --user "$(id -u):$(id -g)" prepare
  docker compose up -d db setup fixture
  docker compose wait setup
  docker compose --profile test run --rm --build tests pytest -q
  docker compose up -d --wait --wait-timeout 75
  ./scripts/check-demo.sh
)
```

[The demo check](../scripts/check-demo.sh) uses the three fixture targets at 60-second intervals. It changes the marker and checks the reports through Nginx for a new batch within two minutes of each change. It verifies HTTP 503 alongside working TCP and verified TLS, then checks one failure and one recovery for each web target. An exit or handled interruption restores the marker to its original state.

The script pauses the worker until reports show `STALE` with last state `UP`. While writes are paused, it compares the service count, check count and latest slot before and after replacing the PostgreSQL container. After unpausing, it waits for a fresh healthy batch. [Compose pause](https://docs.docker.com/reference/cli/docker/compose/pause/) · [Docker volume lifecycle](https://docs.docker.com/engine/storage/volumes/#a-volumes-lifecycle)

Restart the regular stack after the test project releases the fixture subnet.

```sh
docker compose up -d --wait --wait-timeout 75
```

## Sydney infrastructure

Use the MFA-backed temporary AWS operator session. Confirm that the account is on the active AWS Free Plan and that the US$5 monthly budget has a verified email recipient. The actual-cost alert triggers above US$4 before credits. AWS can report spending after a delay, so check credit usage and schedule teardown for the end of the demo. Sydney list rates checked on 2 December 2026 put the instance, 20 GiB gp3 root disk and public IPv4 at about US$0.41 for 12 hours or US$1.63 for 48 hours, before credits, taxes and transfer. [AWS Free Plan](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html) · [Budget notifications](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html) · [AWS Pricing Calculator](https://calculator.aws/) · [Public IPv4 pricing](https://aws.amazon.com/vpc/pricing/)

From the repository root, set `AWS_PROFILE` to the temporary operator profile. Copy `infra/terraform.tfvars.example` to the ignored `infra/terraform.tfvars` under `umask 077`. Set the expected account ID and current public IPv4 `/32`. Recheck that the pinned Canonical AMI and the imported key pair exist in Sydney. Keep the input file, plans, state and backups on encrypted local storage with a single operator.

```sh
umask 077
aws sts get-caller-identity
aws freetier get-account-plan-state --region us-east-1
terraform -chdir=infra fmt -check
terraform -chdir=infra init -input=false -lockfile=readonly
terraform -chdir=infra validate
terraform -chdir=infra plan -input=false -out=demo.tfplan
terraform -chdir=infra show demo.tfplan
```

Review the saved plan and confirm the account and alert before applying. Check the pinned Ubuntu 24.04 amd64 AMI, matching key pair, source IPv4 `/32` for TCP 22, TCP 80 and 443 egress, Standard CPU credits, IMDSv2 and encrypted 20 GiB gp3 root disk. Replan if the operator IP or inputs change.

```sh
terraform -chdir=infra apply -input=false demo.tfplan
terraform -chdir=infra plan -input=false -detailed-exitcode
```

The second plan exits with 0 for no changes, 1 for an error or 2 for a difference. After an interrupted apply, preserve the state and inspect a fresh plan before retrying. [Terraform plan](https://developer.hashicorp.com/terraform/cli/commands/plan) · [Terraform local backend](https://developer.hashicorp.com/terraform/language/backend/local)

In the Sydney VPC console, follow `sentinel-public` from the subnet to its associated route table. Verify the local route for `10.42.0.0/16` and the active IPv4 default route through an attached internet gateway. Use the Terraform instance ID to verify its subnet, public IPv4, security group, metadata settings and attached encrypted root volume in EC2. This establishes the network path and the instance settings for the deployment phase. [AWS route tables](https://docs.aws.amazon.com/vpc/latest/userguide/VPC_Route_Tables.html)
