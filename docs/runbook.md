# Sentinel runbook

## Decision 001 — Authorized targets and observations

Sentinel uses urllib3 to connect to a pinned address, SQL for historical aggregation, and Terraform to provision its AWS host.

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
  trap 'docker compose --profile test --profile tools down --volumes' 0
  trap 'exit 1' HUP INT TERM
  docker compose --profile tools run --rm --no-deps --user "$(id -u):$(id -g)" prepare
  docker compose up -d --build --wait --wait-timeout 90 proxy fixture
  docker compose --profile test run --rm --no-deps --build tests python -m pytest -q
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

## Deploy on EC2

Use the EC2 system log to verify the ED25519 host fingerprint before accepting the first SSH connection. On the workstation, set the SSH key path and capture the instance address from Terraform.

```sh
sentinel_key="$HOME/.ssh/sentinel-ec2"
sentinel_host="ubuntu@$(terraform -chdir=infra output -raw public_ip)"
ssh -o HostKeyAlgorithms=ssh-ed25519 -o IdentitiesOnly=yes -i "$sentinel_key" "$sentinel_host"
```

On Ubuntu, run `sudo apt-get update` and `sudo apt-get --with-new-pkgs upgrade`. Reboot if `/var/run/reboot-required` exists, then verify `timedatectl show -p NTPSynchronized --value` reports `yes`. Configure Docker's signed `noble` apt repository from the installation guide. Check the package versions with `apt-cache madison docker-ce docker-ce-cli docker-compose-plugin` before installing the verified releases.

```sh
sentinel_engine='5:29.10.1-1~ubuntu.24.04~noble'
sentinel_compose='5.8.1-1~ubuntu.24.04~noble'
sudo apt-get install "docker-ce=$sentinel_engine" "docker-ce-cli=$sentinel_engine" \
  containerd.io docker-buildx-plugin "docker-compose-plugin=$sentinel_compose"
sudo systemctl enable --now docker.service containerd.service
sudo docker version
sudo docker compose version
```

Add the following settings in `/etc/ssh/sshd_config.d/10-sentinel.conf`. Keep the current session open, validate with `sudo sshd -t`, then use `sudo systemctl reload ssh`. Confirm a second key-only connection and inspect the effective settings with `sudo sshd -T`. [EC2 host fingerprint](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/connection-prereqs-general.html) · [Docker on Ubuntu](https://docs.docker.com/engine/install/ubuntu/) · [OpenSSH server settings](https://man.openbsd.org/sshd_config)

```text
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AuthenticationMethods publickey
AllowTcpForwarding local
PermitOpen 127.0.0.1:8080
```

From the workstation, transfer a tested commit into an unused deployment directory. The revision below is the one recorded in the Sydney evidence. The outer directory is private and the archived configuration stays readable by the application UID inside Compose.

```sh
(
  set -eu
  set -o pipefail
  sentinel_revision=9fcb368269376ab779b51d5dfed52c24b586ffbc
  git archive "$sentinel_revision" |
    ssh -T -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -i "$sentinel_key" "$sentinel_host" '
      set -eu
      umask 077
      mkdir "$HOME/sentinel"
      cd "$HOME/sentinel"
      umask 022
      tar --extract --file - --no-same-owner
    '
)
```

On EC2, generate the host-local inputs and start Compose. The sequential build reduces peak resource use on the small instance.

```sh
cd "$HOME/sentinel"
umask 077
mkdir -p .local
sudo docker compose config --quiet
sudo docker compose --profile tools run --rm --no-deps --user "$(id -u):$(id -g)" prepare
sudo docker compose --parallel 1 up -d --build --wait --wait-timeout 120
sudo docker compose exec -T proxy nginx -t
sudo docker compose port proxy 8080
```

Open the tunnel from the workstation and leave it running while using the dashboard. In a second terminal, use `curl -fsS http://127.0.0.1:18080/readyz`. Check that the instance publishes the proxy at `127.0.0.1:8080` and that direct laptop connections to EC2 ports 8080, 8000 and 5432 fail. [OpenSSH forwarding](https://man.openbsd.org/ssh.1#L) · [Sydney deployment evidence](evidence/deployment.md)

```sh
ssh -N -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -i "$sentinel_key" \
  -o ExitOnForwardFailure=yes -L 127.0.0.1:18080:127.0.0.1:8080 "$sentinel_host"
```

## Backup, restore and teardown

Run these commands from the workstation with the verified SSH host and key from the deployment steps. Use the default database name `sentinel` and keep the archive on encrypted local storage. Finish the previous validation exercise before stopping collection. Stopping the worker gracefully lets it flush its current batch. Keep one operator through export and teardown.

```sh
umask 077
mkdir -p .local/backups
sentinel_backup=$(mktemp -d "$PWD/.local/backups/sydney.XXXXXXXX")
cat > "$sentinel_backup/counts.sql" <<'SQL'
SET TIME ZONE 'UTC';
SELECT (SELECT version FROM public.schema_version),
       (SELECT count(*) FROM public.services),
       count(*), max(slot_at)
FROM public.checks;
SQL
(
  set -eu
  ssh -T -o StrictHostKeyChecking=yes -i "$sentinel_key" "$sentinel_host" \
    'cd "$HOME/sentinel" && sudo docker compose stop -t 30 worker'
  ssh -T -o StrictHostKeyChecking=yes -i "$sentinel_key" "$sentinel_host" \
    'cd "$HOME/sentinel" && sudo docker compose exec -T db psql -XAtq -v ON_ERROR_STOP=1 -U sentinel_owner -d sentinel' \
    < "$sentinel_backup/counts.sql" > "$sentinel_backup/source.txt"
  ssh -T -o StrictHostKeyChecking=yes -i "$sentinel_key" "$sentinel_host" \
    'cd "$HOME/sentinel" && sudo docker compose exec -T db pg_dump -Fc -U sentinel_owner -d sentinel' \
    > "$sentinel_backup/sentinel.dump.part"
  mv "$sentinel_backup/sentinel.dump.part" "$sentinel_backup/sentinel.dump"
)
```

Restore the archive into a temporary PostgreSQL container with no network and compare the schema version, service count, check count and latest slot. The container uses the same pinned image as Compose. Removing it also removes its anonymous data volume. During a future application restore, setup can recreate role grants. [PostgreSQL custom dump](https://www.postgresql.org/docs/17/app-pgdump.html) · [PostgreSQL restore](https://www.postgresql.org/docs/17/app-pgrestore.html)

```sh
(
  set -eu
  sentinel_pg=$(docker compose config --images db)
  POSTGRES_PASSWORD=$(docker run --rm --network none --entrypoint openssl "$sentinel_pg" rand -hex 32)
  export POSTGRES_PASSWORD
  sentinel_restore=$(docker run -d --rm --network none --env POSTGRES_PASSWORD \
    --env POSTGRES_DB=sentinel_restore "$sentinel_pg" -c timezone=UTC)
  unset POSTGRES_PASSWORD
  trap 'docker stop "$sentinel_restore" >/dev/null' 0
  trap 'exit 1' HUP INT TERM
  sentinel_tries=0
  until docker exec "$sentinel_restore" pg_isready -q -h 127.0.0.1 -U postgres -d sentinel_restore; do
    sentinel_tries=$((sentinel_tries + 1))
    test "$sentinel_tries" -lt 45
    sleep 1
  done
  docker exec -i "$sentinel_restore" pg_restore --no-owner --no-acl --single-transaction \
    -U postgres -d sentinel_restore < "$sentinel_backup/sentinel.dump"
  docker exec -i "$sentinel_restore" psql -XAtq -v ON_ERROR_STOP=1 -U postgres -d sentinel_restore \
    < "$sentinel_backup/counts.sql" > "$sentinel_backup/restored.txt"
  cmp "$sentinel_backup/source.txt" "$sentinel_backup/restored.txt"
)
```

On any backup or restore error, keep the EC2 instance and run `sudo docker compose start worker` in its project directory. Retry the backup after resolving the error. Keep the private archive and Terraform state. Once the restore matches, record the expected resource IDs privately and review the saved plan. Termination deletes the instance's root EBS volume and the database it contains. [EBS volume deletion](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/preserving-volumes-on-termination.html)

```sh
umask 077
terraform -chdir=infra state list
terraform -chdir=infra plan -destroy -input=false -out=destroy.tfplan
terraform -chdir=infra show destroy.tfplan
```

Confirm the account, Sydney region and expected project-only deletions. Apply the saved plan and check for an empty state list. A saved destroy plan applies the exact actions from the review. [Terraform destroy](https://developer.hashicorp.com/terraform/cli/commands/destroy) · [Apply a saved plan](https://developer.hashicorp.com/terraform/cli/commands/apply)

```sh
terraform -chdir=infra apply -input=false destroy.tfplan
terraform -chdir=infra state list
```

In the Sydney EC2 and VPC consoles, filter by the `Project=sentinel` tag and check the recorded instance, volume and network IDs. Verify termination, root volume deletion, and release of the public IP. A terminated instance can still appear in the instance list. Check its state and review volumes, snapshots and Elastic IPs for retained resources. The budget alert and imported SSH key pair are account prerequisites outside the Terraform plan. [AWS instance termination](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/terminating-instances.html)

## Troubleshooting

| Symptom                         | Check                                                                                                                                                                                         |
| ------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 502 from Nginx                  | Check `docker compose ps` and `docker compose logs proxy web`. Verify the web health check and the `front` network before restarting services.                                                |
| 503 from `/readyz`              | Check the database health, setup exit status and web SQLSTATE. A fixture 503 appears in the service report while the API remains ready.                                                       |
| Empty or stale dashboard        | Check the target activation time, latest slot, synchronized clock and `docker compose logs worker`. Look for an active lock holder, skipped tick or failed transaction.                       |
| Fixture TLS failure             | Verify the leaf expiry and hostname, the worker's CA mount and the clock. Use the fixture renewal steps above when the leaf expires.                                                          |
| SSH tunnel fails                | Check that local port 18080 is free, the key matches the registered pair and the security group includes the operator's current IPv4 `/32`. Compare the host fingerprint before reconnecting. |
| Terraform operation interrupted | Preserve the state and inspect a fresh plan and AWS inventory before retrying.                                                                                                                |
