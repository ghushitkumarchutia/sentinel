# Sydney deployment verification

Sentinel ran on an Ubuntu Server 24.04 LTS amd64 EC2 instance in Sydney (`ap-southeast-2`). The deployed revision was `9fcb368269376ab779b51d5dfed52c24b586ffbc`. The host verified the SHA-256 checksum of the Git archive before extracting it. The isolated EC2 test suite passed all 145 tests for that revision. [Test output](tests.txt)

## Host setup and access

I checked the ED25519 host key against the EC2 system log before signing in. After patching Ubuntu, I verified synchronized time and key-only SSH. Root, password and keyboard-interactive login were disabled. SSH allowed local forwarding only to `127.0.0.1:8080`. [EC2 host fingerprint](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/connection-prereqs-general.html) · [OpenSSH server settings](https://man.openbsd.org/sshd_config)

Docker Engine 29.10.1 and Compose 5.8.1 came from Docker's signed Ubuntu package repository. Docker was enabled at boot. The host generated its own Compose secret files and fixture certificates. Compose validation, `nginx -t` and the schema readiness check passed. Only the proxy published a port, on host loopback. `/readyz` returned `200` through the local SSH tunnel. Direct laptop connections to EC2 ports 8080, 8000 and 5432 failed. The AWS account still reported an active Free Plan after the reboot. [Docker installation on Ubuntu](https://docs.docker.com/engine/install/ubuntu/) · [OpenSSH local forwarding](https://man.openbsd.org/ssh.1#L)

## Failure, recovery and restart

| UTC observation or action | Verified result                                                                                                                                                            |
| ------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1 Dec 2026 21:15:00       | All three fixture targets were UP.                                                                                                                                         |
| 1 Dec 2026 21:16:00       | HTTP and HTTPS returned 503. The TCP-only check stayed UP. HTTPS recorded DNS at 17 ms, TCP at 0 ms, verified TLS at 88 ms and HTTP at 9 ms.                               |
| 1 Dec 2026 21:17:00       | HTTP and HTTPS returned 200. Each reported one failure and one recovery.                                                                                                   |
| 1 Dec 2026 21:20:00       | Collection resumed after the worker pause. The PostgreSQL container replacement had retained three services, nine checks and the 21:17 slot.                               |
| 2 Dec 2026 05:22:55       | Reboot requested. Ubuntu reported a new boot at 05:23:05.                                                                                                                  |
| 2 Dec 2026 05:24:00       | The worker committed three fresh UP observations after Docker restarted the existing containers. The one-shot setup start time and pre-reboot observations were preserved. |

The 05:23 UTC slot was missing for each target. The first post-reboot one-hour report showed 59 known results from 60 expected slots for each target. A direct PostgreSQL query using the application reader role matched the API counts and missing slots. [Measured observations](observations.json) · [Docker restart policies](https://docs.docker.com/engine/containers/start-containers-automatically/)

The HTTPS dashboard was captured over the SSH tunnel on 2 December 2026 at 05:25:02 UTC. Its 24-hour view shows the fixture failure and recovery, verified certificate expiry and three missing slots across the pause and reboot. [Dashboard capture](dashboard.png)

## Image identifiers

| Image                                       | Identifier                                                                |
| ------------------------------------------- | ------------------------------------------------------------------------- |
| CPython base image index                    | `sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604` |
| uv build image index                        | `sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f` |
| PostgreSQL image index                      | `sha256:97fb53376be3e4fb1a8a61421daa69dcc3bf2fa39bda3259f5245f9a455af1a9` |
| Nginx image index for the proxy and fixture | `sha256:755983e0e0e568e4c86297cc91485d7a6f9fb73e42d8a19cdba3eac9e8b8cfc9` |
| Setup image on EC2                          | `sha256:0dfcfb56733f3a6665dbb0128b2db61a9d0707f2769efc46d584084f46faab19` |
| Web image on EC2                            | `sha256:7440e0eb4d7162ce8892138fce6de55064a038ca9e043f2bc4632caead01e61f` |
| Worker image on EC2                         | `sha256:464aedf36a7c46644de8c93d0a8c896269f4ed6e88f9ac707ac2ef2b8e49b15a` |
| Test image on EC2                           | `sha256:31fa7da38434c86f2f34fabc3a6897876cd43e02aa53db473d0cdb1840e18368` |

## Backup and teardown

The demo tag `sentinel-demo` points to the tested application revision above. The worker stopped gracefully before export. A PostgreSQL 17.12 custom archive was streamed off-host over SSH and stored with mode `0600` under `.local/backups/` on encrypted local storage.

| Recovery check | Frozen EC2 database     | Disposable PostgreSQL 17.12 restore |
| -------------- | ----------------------- | ----------------------------------- |
| Schema version | 1                       | 1                                   |
| Services       | 3                       | 3                                   |
| Observations   | 1,497                   | 1,497                               |
| Latest slot    | 2 Dec 2026 05:36:00 UTC | 2 Dec 2026 05:36:00 UTC             |

The ordered row checksums matched for the schema version, service catalog and observations. The isolated restore completed at 05:38:02 UTC and its temporary container and volume were removed. The runbook's restore commands passed a second test against the same archive. [Backup and restore procedure](../runbook.md#backup-restore-and-teardown)

The saved destroy plan applied 11 project deletions. Terraform listed zero state entries after the apply. The Sydney inventory confirmed the terminated instance, deleted root volume and network interface, and released public IPv4. At 05:44:51 UTC, no retained Sentinel volumes, snapshots, Elastic IPs or VPC resources were found. The EC2 dashboard also showed zero running instances, volumes, snapshots and Elastic IPs. AWS reported the Free Plan as active.
