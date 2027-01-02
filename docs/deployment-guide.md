# bioAF Deployment Guide

## Prerequisites

- **Docker** and **Docker Compose** (v2 plugin)
- **Git**
- **openssl** (for secret generation during install)
- **Python 3.10 or newer** on the host, with its standard library (host management helpers)

The application services run in Docker. Host management also uses the host's `python3` (the backend
container's interpreter does not count): `./install.sh`, `./bioaf setup`, `start`, `restart`, `build`,
`update` and the update agent check it before changing anything and stop with installation guidance if it
is missing, older than 3.10 or incomplete. `help`, `status`, `stop`, `logs` and commands that only run in
the backend container work without it. If the distribution's own `python3` is older than 3.10 (for example
Ubuntu 20.04, Debian 11, RHEL 9 or Amazon Linux 2023), installing its `python3` package does not help:
install a newer interpreter beside it (for example `python3.11`) and link it as `/usr/local/bin/python3`,
which comes before `/usr/bin` on the default PATH of both login shells and systemd services, so `./bioaf`
and the update agent both use it. The error message prints these steps. Managed Linux installs use
systemd for the update agent and, on GCE, the Ops Agent. Cloud provisioning scripts run on your local
machine and can install the cloud CLI. See [Configuration](configuration.md) for settings sources and
[Current Architecture](architecture.md) for workload boundaries.

## One-Command GCP Setup

The fastest path from zero to a running instance on Google Cloud. Run this
on your local machine (macOS or Linux):

```bash
curl -fsSL https://raw.githubusercontent.com/bioAF/bioAF/main/install-gcp.sh | bash
```

The script installs/checks local cloud tooling, authenticates, selects the project and enables the
services declared in `install-gcp.sh` (not just Compute, Storage and IAM). It creates scoped service
accounts and impersonation bindings without downloading JSON keys, configures networking, provisions
the VM and writes a local prefill file at `~/.bioaf/prefill.yaml`.

Use its automatic handoff, or follow the printed manual worksheet to copy the prefill to
`~/.bioaf-prefill.yaml` on the VM and connect there. On that VM, after the prefill has been copied:

```bash
git clone https://github.com/bioAF/bioAF.git
cd bioAF
./bioaf setup --prefill "$HOME/.bioaf-prefill.yaml"
```

Use the VM name, zone, project and account details printed by your installer rather than assuming the
defaults. The prefill supplies the VM-default credential and bootstrap/Sheets-reader account settings
for the web wizard. Open the printed URL and use the setup code to complete administrator setup.

### Pinned installer versions

The one-liners above run the installer from `main`, and an installer run that
way downloads its helper files (`installer/*.sh`) from `main` too: a piped
script cannot tell which URL it came from. To install from a release tag or a
commit, pass the same ref to the script with `--ref` (or `BIOAF_INSTALLER_REF`):

```bash
REF="vYYYY.M.N"  # Replace with an actual release tag or commit
curl -fsSL "https://raw.githubusercontent.com/bioAF/bioAF/$REF/install-gcp.sh" \
  | bash -s -- --ref "$REF"
```

Release tags use `vYYYY.M.N` with an unpadded month, for example `v2026.9.1`.
Pinning needs an installer that has `--ref`: releases after v2026.11.22. Earlier
installers (v2026.11.22 and before) do not know the option, and always download
their helpers from `main`, so pinning them is not possible.

`main` moves; use a commit when you need the exact same files again. A ref that
does not exist, or helpers that fail to download completely, stop the
installer; it never falls back to `main`. A script run from a clone uses the
helpers beside it and never looks in the current directory.

`--ref` governs only the installer's helper files. The automatic setup it
offers at the end still clones bioAF on the VM and pulls `main` before running
`./bioaf setup`; to set up another version there, choose the manual option and
run `./bioaf setup --version YYYY.M.N` with the intended numeric release on the VM.

## One-Command AWS Setup

To deploy on AWS instead of GCP, use the sibling installer. Run it on your
local machine (macOS or Linux):

```bash
curl -fsSL https://raw.githubusercontent.com/bioAF/bioAF/main/install-aws.sh | bash
```

The script walks you through:

1. Installing the AWS CLI v2 (if not present). On a Mac it installs it with
   Homebrew, installing Homebrew first if needed; that asks for your Mac password.
2. Verifying your AWS credentials (`aws sts get-caller-identity`)
3. Selecting a region
4. Creating an EC2 key pair for SSH (private key saved locally)
5. Creating a security group (ports 80 and 443 from anywhere, port 22 from you)
6. Creating the `bioaf-app` IAM role + instance profile, its installation-scoped policy and the
   boundary for roles bioAF creates
7. Launching an Ubuntu 26.04 LTS (amd64) EC2 VM (IMDSv2-only) with the profile attached, from the
   Canonical AMI resolved for your region
8. Stamping the install as `cloud_provider: aws`

The VM authenticates to AWS through its instance profile (the analog of the GCP
VM's attached service account), so no long-lived credentials are stored. The profile
can change only this installation's resources; an installation set up before that
change moves over with `./install-aws.sh --reconcile-permissions` (see
[AWS permissions reconciliation](operations/aws-permissions-reconcile.md)). Install bioAF in a
dedicated AWS account that holds nothing else; the reconciliation guide explains why. The
script then offers to finish setup on the VM for you, or prints a worksheet so
you can SSH in and run `./bioaf setup` yourself.

Pass options after `bash -s --` in the one-liner, or to the cloned script, e.g.
`./install-aws.sh --region us-east-1 --ssh-cidr 203.0.113.7/32` (the
`--option=value` form works too; `--help` lists them). SSH (port 22) is opened
only to your current public IPv4 address unless you pass `--ssh-cidr`; if that
address cannot be detected the installer stops before creating anything and
asks for `--ssh-cidr`. Reusing an existing `bioaf-allow-web` security group
keeps any SSH rules it already has, and the installer lists broader ones.
Open the printed URL, enter the setup code and follow the wizard. AWS has S3, EKS, EC2 and image-build
implementations, but several platform-service factories and cellxgene parity remain incomplete. A
successful EC2 host install does not prove each workload path works. Review
[Cloud support](architecture.md#cloud-support) before relying on a specific AWS workflow.

## Quick Deploy (Existing Server)

If you already have a Linux server, install Docker, the Compose v2 plugin, Git, openssl and Python 3
(3.10 or newer) before using the host management script. Verify Python 3 explicitly:

```bash
python3 --version
git clone https://github.com/bioAF/bioAF.git
cd bioAF
./bioaf setup
```

`setup` handles everything automatically:

1. Checks prerequisites (Docker, Docker Compose, Git, openssl, Python 3.10+)
2. Generates `docker/.env` with secure random credentials
3. Generates self-signed TLS certificates
4. Removes any stale database volumes from a previous install
5. Pulls pre-built images from GitHub Container Registry
6. Starts services in dependency order (db, backend, frontend, nginx)
7. Runs database migrations
8. Prints a one-time setup code and the access URL

bioAF requires a Linux server. Running `./bioaf setup` on macOS or Windows
will print instructions for setting up a GCP instance.

## Installer

`./install.sh` can also be run standalone for more control. `setup` calls
it automatically when needed.

- `./install.sh` -- interactive install (checks prereqs, generates env + certs)
- `./install.sh --non-interactive` -- accept all defaults, no prompts
- `./install.sh --force` -- regenerate secrets (breaks existing DB volume)
- `./install.sh check-prereqs` -- only check prerequisites
- `./install.sh generate-env` -- only generate env file
- `./install.sh generate-certs` -- only generate TLS certificates

## Architecture

```text
                :80 (redirect)
                :443 (HTTPS)
                      |
                    nginx
                   /     \
           /api/*          /*
             |              |
          backend        frontend
        (FastAPI)       (Next.js)
          :8000           :3000
             |
          PostgreSQL
           :5432
```

All four services run as Docker containers orchestrated by Docker Compose. nginx handles TLS termination
and routing, including `/api/v1/integrations` to the same FastAPI backend. HTTP redirects to HTTPS except
for health checks and the ACME challenge path. The backend owns its workers and Terraform subprocesses;
Kubernetes and Work Node VMs are separate cloud resources. See the [architecture diagram](architecture.md).

### Container identities and backend-init

The backend, notebook gateway and frontend run as the unprivileged service identity **65532:65532**; notebooks keep
their own 1000:100. Only `backend-init` runs as root, once per start and to completion before the backend and
gateway start, with a fixed operation (`bootstrap` by default; `./bioaf` also runs `prepare`, `schema-upgrade` and
`schema-downgrade <revision>`). It:

1. reads `BIOAF_ENCRYPTION_KEYS` from `docker/.env` and publishes the read-only copy the services read
   ([encryption key rotation](operations/encryption-key-rotation.md)); it generates a key only for a fresh
   installation or an upgrade from before encryption keys existed, and never for an installation that had one;
2. checks the settings;
3. gives `update-requests/`, `update-status/` and `tls-upload/` named POSIX ACLs for the account that owns
   `docker/.env` and for 65532 (the directories keep their owner; the owning group and other users get nothing
   extra), makes the GEO advisory report volume 65532's, and keeps `backups/` private to the operator;
4. runs the database upgrade (below).

The host filesystem must support POSIX ACLs (ext4 and xfs, the defaults on the supported GCE and EC2 images, do).
On a filesystem or user-namespace mapping that cannot represent them, `backend-init` stops with the path and the
reason instead of opening anything up. Its exit status: 0 prepared (and, for `bootstrap`, the schema outcome
recorded), 1 an explicit schema operation failed, 64 an unsupported operation, 70 a check could not run, 73 an
unsafe or unwritable mount, 78 settings or keys rejected. `./bioaf logs backend-init` shows the last run.

A container started outside Compose needs the keyring supplied (`BIOAF_ENCRYPTION_KEYS`, or a prepared read-only
file in `BIOAF_ENCRYPTION_KEYS_FILE`), writable paths for what it writes, and an already upgraded database; it never
creates a key of its own.

## Service Management

```bash
./bioaf start               # Start all services
./bioaf stop                # Stop all services
./bioaf restart             # Stop then start
./bioaf status              # Show service status
./bioaf logs                # Tail all logs
./bioaf logs backend        # Tail logs for one service
```

## Database Operations

```bash
./bioaf migrate             # Upgrade the database (verified backup first); retry after a failure
./bioaf migrate-down REVISION  # Downgrade to REVISION (backs up first); leaves the backend stopped
./bioaf backup              # Dump database to backups/ directory (gzipped, verified)
./bioaf seed path/to/script.py  # Run a seed script inside the backend container
./bioaf dbshell             # Open a psql session
./bioaf reset-db            # Drop and recreate database (destructive, with confirmation)
```

### Check for shared file storage references

Before this release, two files uploaded into one experiment with the same name were stored at the same
path, so the second upload replaced the first's bytes while both records stayed. New uploads are stored
under each file's own ID. To find records that already share one stored object, run this read-only query
in `./bioaf dbshell`. It changes nothing, and bioAF never runs it on its own.

```sql
WITH refs AS (
    SELECT id, organization_id, deleted_at, storage_deleted,
           COALESCE(NULLIF(storage_uri, ''), NULLIF(gcs_uri, '')) AS uri
    FROM files
)
SELECT uri,
       COUNT(*) AS total_references,
       COUNT(*) FILTER (
           WHERE deleted_at IS NULL AND storage_deleted IS FALSE
       ) AS live_references,
       ARRAY_AGG(id ORDER BY id) AS file_ids,
       ARRAY_AGG(DISTINCT organization_id) AS organization_ids
FROM refs
WHERE uri IS NOT NULL
GROUP BY uri
HAVING COUNT(*) > 1
ORDER BY total_references DESC, uri;
```

Reading the result:

- Each row is one stored URI that more than one file record names. `live_references` counts records that
  are not deleted and whose bytes are not marked deleted; the other references are historical.
- A row shows only that records share a reference. It does not show which bytes each record originally
  held, or whether an older object version can recover them. Some shared references are intentional.
- The query matches exact URIs only. Different spellings of one object, or references to object versions,
  need separate inspection, as do uploads still waiting to be filed (`upload_checkpoints` rows in stage
  `received` or `cancelling`).
- The result spans every organization on the installation; share it only with installation operators.
- Investigating or repairing what it finds (restoring versions, rewriting URIs, deleting duplicates) is
  separate work. bioAF does not change these records or objects.

## Debugging

```bash
./bioaf shell               # Open sh in backend container
./bioaf shell frontend      # Open sh in frontend container
./bioaf logs backend        # Tail backend logs
./bioaf dbshell             # Open psql
```

## Logging

### What the backend writes

The backend writes each log record as one JSON object on one line of stdout: `time` (UTC),
`severity` (`DEBUG` to `CRITICAL`), `logger` (`bioaf` or `bioaf.<module>`), `message`, and, when
present, `exception` (the whole traceback, chained causes included), `stack`, and `fields`
(structured data). Newlines, control characters and Unicode line separators are escaped inside the
line, so a traceback or a hostile request path can never start a forged record. Production logs
`INFO` and above. Passing `BIOAF_DEBUG=true` to the application enables `DEBUG`, but production Compose
hardcodes it to `false`; a value in `docker/.env` alone does not change that mapping. There is no text format and no switching on
environment or terminal.

### Choosing the delivery path

`BIOAF_LOG_DELIVERY` selects exactly one centralized path for each source. There is no automatic fallback between
them, including during a collector outage.

| Value | Who ships the backend's records | Other installation output | Use it when |
| --- | --- | --- | --- |
| `stdout` (default, both Compose files) | The host's managed collector reads the container output | Same collector, projected (below) | Supported GCE and EC2 installs (`./bioaf setup` installs and configures the collector) |
| `direct` | The backend itself, to its cloud's sink | Stays local (`./bioaf logs`) | Nothing collects container output. Never together with a collector that does, or every backend record is ingested twice |

| Host | Managed collector (`stdout`) | Direct sink (`direct`) |
| --- | --- | --- |
| GCE | The Google Cloud Ops Agent reads Docker's json-file logs | Cloud Logging in the project in platform config, as the app's configured Google identity |
| EC2 | AWS for Fluent Bit (`bioaf-log-collector.service`), fed by Docker's fluentd driver over a Unix socket | CloudWatch Logs `/bioaf/<account>-<region>/application`, stream `direct.backend`, as the instance profile |
| Anything else | Nothing is collected or changed | As GCE or EC2, by the installation's stored cloud |

`./bioaf setup`, `start`, `restart` and `update` read the value Compose will give the backend (from
`docker compose config`, so `docker/.env` and your shell environment both count) and normalize it with the
application's own rule (`backend/app/log_delivery_rule.py`): surrounding whitespace and case are ignored, anything
but `stdout` or `direct` stops the command. They identify the host first: a GCE VM by its metadata project, an EC2
instance by its IMDSv2 identity document. When `docker/.env` names a cloud, account or region the host contradicts,
nothing is changed and the command stops.

In `direct` mode no collector is installed or reconfigured, and the command stops while one already collects
container output:

- GCE: the agent config (`/etc/google-cloud-ops-agent/config.yaml`) must be absent, contain only comments, or
  contain the line `# bioaf-log-delivery: no-container-logs`, which you add after checking that your config reads
  no container logs. A bioAF-managed or previously shipped config, any other config, and a config that cannot be
  read all stop the command.
- EC2: bioAF's collector must not be installed (`/etc/bioaf-log-collector` and its unit absent), and the
  CloudWatch agent, when present, must not read `/var/lib/docker/containers`.

In `stdout` mode the backend builds no log client and reads no credentials for logging. In `direct` mode stdout is
still written; a direct sink that cannot be built is reported once with its operation and category
(`configuration`, `credentials`, `client` or `timeout`) and the backend keeps running with stdout only.

### What the host collector exports

Both managed collectors are rendered from one definition, `installer/host_log_policy.py`. They admit a line only
from this installation's own services (`db`, `backend-init`, `backend`, `notebook-gateway`, `frontend`, `nginx`),
decided from the labels Docker records with each line (`io.bioaf.installation`, which `./bioaf` sets to the
verified host's installation, and Compose's project, service and one-off labels), never from the text. Containers
of another Compose project, another installation, Compose one-off runs (`./bioaf migrate`, settings checks) and
anything started outside Compose are not exported. For an admitted line they keep the service, the stream and the
time, and add:

| Source | Exported |
| --- | --- |
| `backend` stdout | The application record in `JsonFormatter`'s exact shape: `severity`, `logger`, `message`, `exception`, `stack`, `fields`. Its own time is the entry time |
| `backend` and `notebook-gateway` stderr | `event: startup` or `event: shutdown` for Uvicorn's lifecycle lines |
| `nginx` and `notebook-gateway` stdout | `event: request` with `method` and `status` of a request line; never the target, query string, client address or user agent |
| `db` | `event: startup` or `event: shutdown` |
| `frontend` stdout | `event: startup` |
| `backend-init` | `event: maintenance_complete` or `maintenance_failed` |

Every other body is withheld: a line that is not one of these keeps only its service, stream and time. In
particular Uvicorn tracebacks, nginx error lines, SQL errors, unrecognized JSON, a backend-shaped record written to
any other stream or service, and a backend record that names one of the exported fields or a
`logging.googleapis.com/...` field at its top level are never exported. The full output stays on the host:
`./bioaf logs <service>` (Docker keeps it as before; on EC2 through Docker's dual logging).

The Compose logging override is `docker/docker-compose.logging-gce.yml` or `docker/docker-compose.logging-ec2.yml`;
`./bioaf` adds it to every Compose command only for `stdout` delivery on a verified host. A change of driver or
labels recreates the containers on the next `start` or `update`. Lines written before the change (by containers
without the labels) are not exported and are never backfilled.

### The GCE collector: Ops Agent config

`docker/ops-agent-config.yaml` (schema v3) is rendered with the verified installation and reconciled into
`/etc/google-cloud-ops-agent/config.yaml` before any service is replaced:

- The installed file starts with `# bioaf-managed: ops-agent-config/v3 sha256=...`. A current file is left alone
  (no restart), but the agent's log collectors must be running; if not, the agent is restarted once.
- The config earlier releases installed, or an unedited managed copy of any version, is replaced: the candidate is
  validated with the agent's own config generator for both of its log subagents, installed atomically, the agent is
  restarted, and its collectors must come back. If they do not, the previous file is put back only when it is
  confirmed safe. A previous file that collects every container's raw output (the config of earlier releases), or
  one that could not be inspected, is never restarted: bioAF installs `docker/ops-agent-config-fallback.yaml`
  instead and keeps the previous file as `config.yaml.bioaf-unsafe`. The fallback collects no container output, so
  service logs stop reaching Cloud Logging until the next successful `./bioaf start` or update; the agent's syslog
  and host metrics keep working. See [When an update of a host collector fails](#when-an-update-of-a-host-collector-fails).
- An operator-managed config (the line `# bioaf-managed: operator`) is never changed, and the agent is never
  restarted for it, but its log collectors must be running: otherwise the command stops before starting any
  service.
- Any other file (your own config, or a managed copy edited after install) is left unchanged and the command
  fails. The candidate is saved to `host-only/ops-agent-config-v3.candidate` (mode 600; never mounted into the
  backend). Merge it, or add the line `# bioaf-managed: operator` to keep managing it yourself.
- Validation and restart output goes to the terminal when there is one, otherwise to
  `host-only/ops-agent-config-v3.log`.

### The EC2 collector: AWS for Fluent Bit

`./bioaf` installs `bioaf-log-collector.service`, which runs the pinned AWS for Fluent Bit image (3.6.0, by
digest) with `docker/fluent-bit-host.conf` and `docker/fluent-bit-host.lua` from `/etc/bioaf-log-collector/`. The
services' fluentd driver writes to `/run/bioaf-log-collector/forward.sock` (root only, no TCP listener); the
collector reads no Docker files and has no Docker socket. Records go to `/bioaf/<account>-<region>/application`,
one stream per service (`host.<service>`), with the instance profile's credentials. Each file is validated with the
collector's own dry run (the unit with `systemd-analyze verify`), installed through the same managed-file rules as
on GCE (identities `log-collector-config/v1`, `log-collector-lua/v1`, `log-collector-unit/v1`), and the collector
must come back with its socket. The installer creates the log group (see the AWS permissions guide); the collector
never creates groups or changes retention.

The driver is asynchronous and non-blocking: a stopped collector never delays a service's start, stop or a
request. Docker holds a service's output for the collector in two separate per-container buffers, both in memory
and sized together for the host (at most about 120 MiB across the six services): the non-blocking delivery buffer
(4 MB) and the fluentd driver's event buffer (1,024 lines). While the collector is down, lines past them are
dropped from the centralized copy, never replayed; once it is back, what the event buffer held is delivered and
new lines arrive as usual. Measured in the EC2 fixture (AWS for Fluent Bit 3.6.0, Docker in Docker): a service
wrote 100 lines, then 20,000 during an outage of about 11 seconds, then 100 after recovery. The centralized copy
received all 100 before, 1,023 of the 20,000 and all 100 after (18,977 lost); the service never waited.

The local copy (`./bioaf logs`, Docker's dual-logging cache: 5 files of 20 MB per container) kept all 20,200
lines in that run, but it is not a guarantee: Docker documents that the cache is not written when a remote logging
driver has a network issue, and that its ring buffer can drop lines under slow writes. Treat neither copy as
complete across a collector outage.

### Checking the effective path

```bash
grep BIOAF_LOG_DELIVERY docker/.env                              # unset means stdout
docker compose -f docker/docker-compose.yml config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["backend"]["environment"]["BIOAF_LOG_DELIVERY"])'
# GCE
grep -m1 bioaf-managed /etc/google-cloud-ops-agent/config.yaml
systemctl is-active google-cloud-ops-agent-opentelemetry-collector google-cloud-ops-agent-fluent-bit
# EC2
systemctl is-active bioaf-log-collector
sudo test -S /run/bioaf-log-collector/forward.sock && echo socket-present
docker inspect -f '{{.HostConfig.LogConfig.Type}}' "$(docker compose -f docker/docker-compose.yml ps -q backend)"   # fluentd on EC2 stdout
```

Finding records:

- GCE, Logs Explorer: `labels."bioaf/service"="backend" jsonPayload.logger=~"^bioaf"`. Requests:
  `jsonPayload.event="request"`.
- AWS, CloudWatch Logs Insights on `/bioaf/<account>-<region>/application`:
  `fields @timestamp, severity, logger, message | filter service = "backend"` (stdout delivery) or the stream
  `direct.backend` (direct delivery).
- A controlled marker proves delivery: `docker compose exec backend python -c 'import logging; logging.getLogger("bioaf.check").warning("delivery-marker-<random>")'`,
  then search for it. It arrives once.

Switching paths: stop the services (`./bioaf stop`), change `BIOAF_LOG_DELIVERY` in `docker/.env`, then
`./bioaf start`. From `stdout` to `direct` on GCE, remove container collection from the agent config first (or
restore `/etc/google-cloud-ops-agent/config.yaml.package-default`); on EC2, `sudo systemctl disable --now
bioaf-log-collector` and remove `/etc/bioaf-log-collector` and the unit. Old stdout is not shipped again after a
switch: Docker's existing files belong to containers without the labels, and the next start recreates them.

### What is redacted, and what is not

- Every backend record (message, traceback, stack, structured fields) has the live values of these settings
  replaced with `***`: SMTP password, JWT signing key, the Slack client and signing secret slots, each
  `BIOAF_ENCRYPTION_KEYS` key, and the database URL password (decoded and as written in the URL). Values shorter
  than four characters and the repository's public placeholders are not matched. Only current values are matched:
  rotated-out secrets, other encodings, fragments, and organization credentials stored in the database (Slack bot
  tokens, webhook URLs, per-organization secrets) are protected only by not being logged in the first place.
- A record that cannot be formatted or sanitized is replaced by `log record withheld: ...` with its severity and
  logger, never passed through.
- Request logs carry method, path, status and duration only: no headers, query string or body.
- Output the backend does not own (Uvicorn's own stderr, other libraries' root-logger output, import-time errors,
  the database, frontend and nginx containers) is not redacted by the application. Since this release the managed
  collectors export none of its bodies (see the table above); it stays in the local container logs, where nginx's
  access log still records full request lines with query strings.

### Delivery limits

Delivery is best effort and never blocks a request.

- Managed collector: records wait in Docker's log files (GCE) or the collector's bounded buffer (EC2, 16 MiB in
  memory, 256 MiB on disk, three retries) and are shipped when the destination recovers, subject to those
  bounds and the destination's retention.
- Direct sink: each sanitized record waits in one in-memory buffer (at most 10,000 records and 8 MiB) for a single
  sending thread. The size counted is everything the buffer keeps for the record (message, exception and stack
  text, labels, HTTP request details and structured fields), not only its stdout line; a record over 256 KiB, or
  one that does not fit, is dropped whole (stdout keeps it). Losses and failures are reported on the backend's
  stderr at most once a minute as `direct log sink dropped records (oversize=N queue_full=N send_failed=N
  rejected=N unsent_at_stop=N; last_failure=<category>)`, and a recovery once as `direct log sink recovered`.
  Records the cloud rejects (CloudWatch's too-old or too-new events) count as `rejected`. On shutdown the sink
  gets 2 seconds to drain after owned work has stopped; the sending thread keeps sending for at most 1.5 seconds
  after the stop, then drops what is still queued (`unsent_at_stop`), and ends as soon as a send in progress
  returns, even when the buffer was full.

### Rollback

Rolling the application back to an earlier release also runs that release's `./bioaf`. On GCE this release seals
its agent config (its marker line ends in `sealed`), so an earlier release does not take it for its own and never
replaces it with its broader collection: that release's `./bioaf start` or update stops before starting the
services and leaves the file unchanged. To run the earlier release with this release's narrow v3 collection, add
the line `# bioaf-managed: operator` to `/etc/google-cloud-ops-agent/config.yaml` and start again. If this
release's own agent restart fails, bioAF never restarts a predecessor that collects all container output: it
installs a fallback that collects nothing from containers, keeps the old file aside as
`config.yaml.bioaf-unsafe`, and reports the failure. On EC2 an earlier release does not know the
collector: it keeps running and receives nothing once the services are recreated without the fluentd driver;
remove it with `sudo systemctl disable --now bioaf-log-collector`. Log groups, their history and retention are
never removed by a rollback. If a rollback's `./bioaf start` stops on the agent config, run it in a terminal to
see the cause, then mark the current (v3) file as operator-managed as above. Do not merge the earlier release's
candidate (`host-only/ops-agent-config-v2.candidate`) into it: that config forwards every container's raw output,
which this release never restores.

### When an update of a host collector fails

Each managed collector update (the Ops Agent config on GCE; the collector's config, filter and unit on EC2) keeps
a record beside its file (`<file>.bioaf-activating`) from before the first file is replaced until the outcome is
settled. A pass that was interrupted (a reboot, a killed command) is recovered by the next `./bioaf start` or
update before anything else: the previous files are restored, restarted and checked, or a fresh EC2 install is
stopped, and only then is the record removed. bioAF stops, changing nothing further, whenever it cannot establish
the state it needs (a file, record or service status it cannot read), and reports it:

- `activation_failed` or `rolled_back_safe`: the new files did not come up and the previous ones (or, on GCE, the
  safe fallback) are running again. Fix the cause shown in `host-only/<identity>.log` and rerun.
- `rollback_failed`: bioAF could not restore or confirm the previous state (for example a file changed while it
  was updating, a backup is missing, the collector could not be confirmed stopped, or a status could not be read).
  The record and the `.bioaf-previous` backups are kept, and the next run tries again. Fix what the message names
  (usually a permission, a read error or a service that did not stop) and rerun; bioAF then finishes the recovery
  itself. Do not copy a `.bioaf-previous` or `.bioaf-unsafe` file back by hand: on GCE the previous config can be
  an earlier release's, which forwards every container's raw output (the `.bioaf-unsafe` copy is kept only as
  evidence, and `.bioaf-previous` can hold the same content). If you must settle the host by hand, copy this
  release's safe fallback (`docker/ops-agent-config-fallback.yaml`) to `/etc/google-cloud-ops-agent/config.yaml`
  and add the line `# bioaf-managed: operator` to it (or use your own config with that line), restart the agent
  and confirm it is running, then remove `config.yaml.bioaf-activating` (and `.committed`, if present) and rerun.
  To hand the file back to bioAF later, delete it and run `./bioaf start`: bioAF installs its own config. On EC2, stop the collector
  (`sudo systemctl disable --now bioaf-log-collector`) before removing its record.
- `commit_failed`: the new files are active and verified, but bioAF could not mark the update complete. The next
  run treats it as unfinished: it restores and restarts the previous version, then installs this one again (a
  brief restart of the collector). Fix the permission problem the message names, then rerun.
- `commit_unconfirmed`: the new files are active and verified, and bioAF tried to mark the update complete but
  could not confirm the mark. The next run checks again: with the mark in place it finishes without restarting
  anything; without it, it restores the previous version and installs this one again. Fix the read problem the
  message names, then rerun.
- `record_kept`: the update was verified and marked committed (`<file>.bioaf-activating.committed`), but the
  record could not be removed. The next run removes it without undoing or restarting anything, as long as the
  files are still the ones installed. If a file changed in between, or cannot be read, the record and its mark are
  kept; resolve the file, then rerun.

While the Ops Agent fallback is active, service logs stay in Docker's local logs on the host (`docker logs`) but
are not sent to Cloud Logging, and lines written meanwhile are not backfilled later. Nothing already delivered is
lost.

## Updating

Each release's notes carry a **Transport fixture verification** block (pending, passed or unverified) for its
published images; [Transport acceptance](operations/crypto-acceptance.md) explains it and how to check an
Installation's connections after updating.

From the CLI:

```bash
./bioaf update              # Update to the latest release
./bioaf update YYYY.M.N     # Replace with the intended release; month is unpadded
```

This backs up the database, fetches the target version tag from GitHub,
pulls pre-built images, checks the new backend's configuration, restarts
services, upgrades the database, and waits until the backend reports ready.
The new release's image tag is written to `docker/.env` only after its
configuration check passes, so a rejected check leaves the current release
pinned and running.

From the UI, admins can click the **Install Update** button on the
**Settings > Platform Info** page when a new version is available. This
triggers the same update process through a host-side update agent.

Each update is recorded as an operation in `host-state/deployments.json` (a random ID, its original start
and source version, its target and completion time); a retry of the same unfinished target keeps it. When an
update completes, the updater asks the backend to record it for
[installation metrics](installation-metrics.md). A report is reserved only if an admin chose to share before
the update started, and a failure there never changes the update's outcome. To stop all reporting on a host,
set `BIOAF_INSTALL_METRICS_DISABLED=1` in `docker/.env` and restart the backend. A deliberate copy of an
installation that keeps running beside the original needs its own identity:
`./bioaf reset-install-metrics-identity --confirm`.

An update never changes cloud infrastructure. When the new release's infrastructure definitions differ from
what this installation last applied, the updater asks the backend to record a notice (the backend also
checks at startup), and administrators apply the changes from the app. See
[Infrastructure Changes After an Update](user-guide-admin.md#infrastructure-changes-after-an-update).

### Running work nodes and the update

Work nodes launched before this release keep the key the backend uses to save their outputs only in the
running backend's memory. Before the updater replaces the backend, it checks (from the new release's image,
against your cloud provider's list of work node VMs) that none of those older work nodes may still exist.
If any might, the update waits and says:

> Some older work nodes are still running. Finish saving your work and stop them when convenient, then
> retry the update. bioAF will leave them running.

Nothing is stopped for you, and the current installation keeps running. Use **View work nodes** and
**Check again** on **Settings > Platform Info**. If the check cannot reach your cloud provider, the update
says **bioAF could not check whether this update is safe. Your current installation is still running. Try
again shortly.** While the backend is replaced, new work node launches are paused for a few minutes and
then reopen; work nodes launched after this release keep running through later normal updates.

For the final check the updater freezes the old backend (`docker pause`, which keeps its memory and so
those keys), waits about 30 seconds so any VM it had already requested shows in the provider's list, and
checks again. If the check passes, the frozen backend is stopped and replaced, never resumed, so a launch
it accepted just before launches paused cannot start a VM afterwards. If the check fails, or anything
before the restart fails, the old backend resumes. The app does not answer during that window, so the
restart warning is shown before it. If the updater itself is killed while the backend is frozen, the
update agent notices within a few seconds that no update is running and brings the backend back by its
state: a frozen backend is resumed on the release it was running (**The update stopped before it
finished. bioAF is running again and nothing was changed. Retry the update.**); a stopped one is started
again (**... bioAF has been restarted. Retry the update.**). Launches reopen only once the backend reports
ready. If it does not, the update page says **The update stopped before it finished and bioAF did not
start again. On the bioAF server run ./bioaf start, or contact support.** and the agent tries again
every five minutes. A resumed backend's release is read from its own container image. In the rare case
it cannot be read, launches stay paused, the page says **... it could not tell which release to keep.
Contact support before updating or restarting bioAF.**, and `./bioaf start` refuses until support
confirms the release and removes `update-gate/release-unknown`.

**One-time retry from an older release.** An updater from v0.13.0 through v2026.11.21 cannot run that
check, so the first attempt only prepares the new update helper and stops without changing bioAF:

> The update helper is ready. bioAF and your work nodes are still running. Retry the update to continue.

An older update page may first show **Update failed: encryption key bootstrap failed** or **Update failed:
Update process exited with code 1**. That is this preparation step, not a problem with your encryption key:
do not change any keys. Retry the update (**Install Update** again, or `./bioaf update YYYY.M.N`); the retry
runs the new updater and its work node check. Releases older than v0.13.0 need support before updating
while work nodes are running.

### The update agent

The agent is the `bioaf-update-agent` systemd service. It runs as the
account that owns the checkout and watches `update-requests/`, which the
backend container can write. It treats every file there as untrusted: a
trigger is read once without following links, must be a regular JSON file
with a `version` like `1.2.3` (optional integer `upgrade_id`, optional
string `requested_at`), and anything else is removed without running an
update. Only `./bioaf update <version>` is ever run.

- **Status.** `update-status/current.json` is written by `./bioaf update`
  and, when the update stopped without recording why, by the agent. Both
  write a complete JSON record through a private staging directory
  (`host-state/`, never mounted) and rename it into place at mode 0644; a
  link planted in `update-status/` is replaced, not followed.
- **Log.** The agent and the update it runs log to `host-only/agent.log`
  (directory 0700, file 0600, never mounted). If that log cannot be opened
  safely (wrong owner, permissions, or a link), they log to the service
  output instead: `sudo journalctl -u bioaf-update-agent`. The older
  `update-status/agent.log` is no longer written; you can delete it.
- **Python.** The agent checks the host's `python3` when it starts. Without a
  usable one (3.10 or newer) it exits before touching triggers, status or its
  log, and says why in `sudo journalctl -u bioaf-update-agent`; systemd keeps
  retrying it. Install `python3`, then `sudo systemctl restart bioaf-update-agent`.
- **Unit.** `./bioaf setup` (after any `--version` checkout), `./bioaf
  start` and every update reconcile `/etc/systemd/system/bioaf-update-agent.service`
  with the release's template, rendered with the checkout path and account.
  The installed unit starts with `# bioaf-managed: update-agent-unit/v1 sha256=...`.
  A current unit is left alone; a unit an earlier release wrote for this
  checkout is replaced after `systemd-analyze verify`, then reloaded,
  enabled and restarted, and restored if that fails. Any other unit is left
  unchanged and the step fails, with the candidate saved to
  `host-only/update-agent-unit-v1.candidate`; add the line
  `# bioaf-managed: operator` to keep managing it yourself. The checkout
  path may contain only letters, digits and `. _ / + @ -`.
- **Restart timing.** A stopped agent is started. A running agent whose
  code differs from the code on disk is restarted. Before changing anything
  bioAF pauses the agent (SIGSTOP) and continues only if it was between
  polls, so no update can start before the restart; every start or restart
  must leave the agent still running a few seconds later, or the previous
  unit is restored. If the agent is running an update (for example the
  update that installs this release), nothing changes then: a transient
  `bioaf-update-agent-activation` unit, running as the checkout's account,
  repeats the same steps once that update has finished (outcome:
  `sudo journalctl -u bioaf-update-agent-activation`). A failure is reported
  and does not stop `./bioaf start` or an update; `./bioaf setup` stops.
- **From an older release.** The first update from a release before this
  one runs that release's agent and updater, so that update's own status
  and log writes still use the older code. The new release's
  `install.sh ensure-encryption-key` step schedules the unit and agent
  update for when that update finishes, so later updates use the new agent.

### How the database is upgraded

Every way of upgrading the database (backend-init starting a new version,
`./bioaf update`, `./bioaf migrate`, `./bioaf setup`, `./bioaf reset-db`, the
update agent, and the update command of any older release) goes through the
same steps, run by `backend-init` (the serving backend never migrates):

1. **One at a time.** A database lock makes a second attempt wait, then find
   nothing left to do.
2. **Recovery backup first.** Before anything changes, the backend writes a
   PostgreSQL 16 dump to `backups/` on the host
   (`bioaf_pre_upgrade_<from>_to_<to>_<time>.dump`, with a `.json` manifest
   naming the database revision, tool versions and checksum). It is kept only
   if `pg_dump` succeeded and the dump lists data for every table. Each dump
   holds the whole database, so `backups/` is private (0700) and every bioAF
   backup in it is 0600, owned by the account that owns `backups/` (the
   operator who runs `./bioaf`), so that account can restore without root. If the
   backup cannot be made (no space, directory not writable, dump unreadable),
   **nothing is changed** and the update stops with the reason. Free space
   needed: about 1.5 times the database size plus 512 MiB.
3. **Upgrade and check**, then record the result in
   `update-status/schema-upgrade.json`.

Older data is repaired automatically on the way; no manual SQL is needed.
One visible case: before release v0.15.0 a sample's ID did not have to be
unique within an experiment. If yours had repeats, each of those samples now
has its own ID (`<old ID>~<sample number>`), the old ID is shown beside it as
"before upgrade", and looking up or creating a sample by the repeated old ID
answers with the candidates instead of choosing one.

About a minute after the backend starts on a newly upgraded database, it also
reports experiments whose GEO export needs a decision about legacy files: files
without a Sample link whose names match a Sample (GEO export no longer uses
names to decide which Sample a file belongs to). The report runs in the
background with a time limit; it never stops or fails an update and the
application is already serving while it runs. Counts appear under
`geo_association_advisory` in `update-status/schema-upgrade.json`, with the report's
name under `report`. The file and Sample details are in a private report in the
`advisory-reports` volume (never beside the recovery backups); save a copy that only
you can read with
`./bioaf geo-association-report <report> --output <file>`. Reports written by
releases before that volume are still in
`backups/bioaf_geo_association_advisory_<revision>_<time>.jsonl` and the same
command copies them from there. Resolve each
one in the running application from the experiment's **Export to GEO**,
**Check Readiness** (see the GEO export guide). Only those experiments' GEO
downloads wait for a decision. If the report could not complete (for example a
timeout), it says `failed` and runs again the next time the backend starts;
GEO readiness checks every export regardless.

Until the upgrade has completed, the backend answers every request with a
"finishing an upgrade" message and does no background work. The web app
shows that message and picks up by itself when the backend is ready.

### Compute mode

`BIOAF_COMPUTE_MODE` decides whether the compute, notebook, storage and
work-node adapters simulate their work or contact their real backends. It does
not choose the cloud or the compute stack (those come from the platform
configuration).

| Value | Meaning |
| --- | --- |
| `kubernetes` (alias `k8s`) | Real backends. The bundled Compose file supplies it when `docker/.env` leaves the mode unset or empty. |
| `local` | Simulation, for development. Not a full offline mode: cellxgene, for example, has no simulation. |

Case and surrounding spaces are ignored. Any other value, or an empty value
given to the backend directly, stops it at startup with a message naming the
setting. Each start logs the effective value:
`Compute configuration: mode=kubernetes simulation=disabled active_compute_stack=kubernetes`
(`./bioaf logs backend`). The mode and the active stack are read once at
startup; a change applies after the backend is recreated.

Outside the bundled Compose file (custom launchers, `uvicorn` by hand, Alembic
or CLI commands), the setting has no default and must be supplied. The host's
`docker/.env` is mounted at `/host/.env` in `backend-init` only; no serving
container mounts it, and none reads it as its own `.env`.

#### If the backend rejects its configuration

The backend checks its settings before touching the database, and `./bioaf
update` and `./bioaf migrate` check them in a one-off container first. A
configuration problem is reported as one: the database is not changed and no
backup is needed. Correct the value in `docker/.env` (or wherever your
launcher sets it, and make sure an exported shell variable is not overriding
the file), then:

- **During an update** (status step `settings_preflight`): run the same
  `./bioaf update <version>` again. It recreates both the backend and the
  frontend. Do not recreate only the backend to resume an update: the frontend
  could stay on the old release while the updater considers the update done.
  The current release keeps running until the check passes, so no image
  rollback is needed.
- **Otherwise** (`./bioaf migrate`, a manual start): recreate the backend so
  it receives the new value (a restart keeps the old one), from the
  repository root: `./bioaf recreate backend` (through `./bioaf`, so the backend keeps this host's managed log
  collection; plain `docker compose -f docker/docker-compose.yml` would start it without the logging override)

An updater from an older release that is already running when it checks out
this one keeps its old messages: it can pin the new release, start a backend
that rejects its mode, and report a database upgrade failure. Correct the
mode and run `./bioaf update <version>` again; the new updater checks the
settings, backs up, applies the corrected configuration to the services and
then completes the upgrade. A release older than this check has no checker;
`./bioaf update` and `./bioaf migrate` then report that the configuration could
not be checked (not that it is invalid). Use that release's own `./bioaf` for
it.

#### Configuration-only rollback

To return to the previous release after a configuration failure outside an
update, keep the database, the volumes and `docker/.env`'s encryption keys as
they are. Set `BIOAF_IMAGE_TAG` in `docker/.env` to the previous release's tag,
including its `v` (for example `BIOAF_IMAGE_TAG=v2026.11.20`), make sure no
exported `BIOAF_IMAGE_TAG` overrides it, and recreate only the backend:

```bash
./bioaf recreate backend
```

A configuration-only rollback keeps this checkout's `docker/docker-compose.yml`, so it works only to a release
with the same container contract (both with `backend-init`). To return to a release from before `backend-init`,
check out that release's tag so its own Compose file, entrypoint and lifecycle are used (`./bioaf update
<version>` does this); its backend reads `BIOAF_ENCRYPTION_KEYS` from `docker/.env` again, which is unchanged.
The `bioaf-keys` and `advisory-reports` volumes stay in place and are used again when you return.

This change adds no database migration, so no restore, reset or Alembic
downgrade is involved. Both the older `${BIOAF_COMPUTE_MODE:-k8s}` and the
current `${BIOAF_COMPUTE_MODE:-kubernetes}` Compose spellings give either
release a valid mode. Do not follow the database-restore steps below for a
configuration failure.

### If an update fails

1. Read `update-status/schema-upgrade.json` (and `./bioaf logs backend`).
   It names the step that failed (`backup`, `migrate`, `validate`) and why.
   If the update stopped at `settings_preflight` (Checking backend
   configuration), the database was not touched: see
   [If the backend rejects its configuration](#if-the-backend-rejects-its-configuration).
2. Fix the cause (for example free disk space), then retry with
   `./bioaf migrate` or `./bioaf update <version>`. Retrying works when the
   new version's images are already installed; a completed upgrade is never
   repeated and earlier backups are never overwritten.
3. To return to the state before the update instead, you need three things
   from the same moment: the dump in `backups/`, `docker/.env` (its
   `BIOAF_ENCRYPTION_KEYS` decrypts the stored secrets; the manifest lists
   fingerprints of the keys that were in use), and the release the dump came
   from. Verify the dump against its manifest before stopping services. On GCE, first make the Ops Agent config
   usable by the earlier release: it refuses this release's sealed config, so mark
   `/etc/google-cloud-ops-agent/config.yaml` operator-managed as described in [Rollback](#rollback) before anything
   is stopped. Restore the dump while the current checkout is still in place, so the database starts through this
   release's `./bioaf recreate db` (with this host's managed log collection; earlier releases do not have the
   command, and plain `docker compose` would start it without the logging override). Then check out the dump's
   release, pin its tag, and start it with that release's own `./bioaf start`, which reconciles its own host log
   collection.

   Compare the `db` image of the two releases first. This prints it for the dump's release (`git show
   vPREVIOUS:docker/docker-compose.yml`) and, with `cat docker/docker-compose.yml` in place of `git show ...`, for
   this checkout:

   ```bash
   git show vPREVIOUS:docker/docker-compose.yml \
       | awk '/^  db:/{f=1; next} f && /^  [^ ]/{exit} f && /^    image:/{print $2; exit}'
   ```

   A dump restores into another minor version of the same PostgreSQL major version: for example `v2026.11.20` uses `postgres:16-alpine` and this release a digest-pinned
   `postgres:16.16`, both PostgreSQL 16. If the major versions differ, do not restore with this checkout's
   database: check out the dump's release first and restore with its own Compose file instead.
   The example uses the default `bioaf` database/user names; adapt these if your installation changed them.
   Replace `TIMESTAMP` and `PREVIOUS` (the dump's release, for example `2026.11.20`) and check the file exists
   before proceeding:

   ```bash
   DUMP="backups/bioaf_pre_upgrade_TIMESTAMP.dump"
   DC="docker compose -f docker/docker-compose.yml --env-file docker/.env"
   if test -s "$DUMP"; then
       ./bioaf stop &&
       ./bioaf recreate db &&
       for _ in $(seq 60); do $DC exec -T db pg_isready -U bioaf -q && break; sleep 2; done &&
       $DC exec -T db pg_isready -U bioaf -q &&
       $DC exec -T db sh -c 'dropdb -U bioaf bioaf && createdb -U bioaf bioaf' &&
       $DC exec -T db pg_restore -U bioaf -d bioaf --exit-on-error --single-transaction --no-owner --no-acl < "$DUMP" &&
       git checkout "vPREVIOUS" &&
       sed -i "s/^BIOAF_IMAGE_TAG=.*/BIOAF_IMAGE_TAG=vPREVIOUS/" docker/.env &&
       ./bioaf start
   else
       printf '%s\n' "Dump missing or empty; no services or databases were changed."
   fi
   ```

   `exec` only runs commands in the database container that `./bioaf recreate db` started; it creates no container.
   A gzipped SQL backup from `./bioaf backup` or an older update restores the
   same way with `gunzip -c backups/<file>.sql.gz | ... exec -T db psql -U bioaf -d bioaf`.
   Alembic downgrades are not a substitute: they do not undo data repairs.

### Disk use and deployment generations

`./bioaf update`, `./bioaf build` and `./bioaf setup` run one at a time on a host. A second one started while
another runs stops at once with "Another bioAF update, build or setup is running" (exit status 75) and changes
nothing; an in-app update refused that way is retried by the update agent when the first finishes.

Each records, in `host-state/deployments.json` (readable by the host operator only), which backend and frontend
images run now (**current**, by image ID), which ran before (**previous**), and an operation that has started
but whose images are not yet running (**candidate**). The current and previous generations' images also carry
their own local tag, shown as `local_tag` (`gen-<backend>-<frontend>`), so a rebuild under the same version
cannot remove the images a rollback needs; `images_present` is `false` if a generation's images are no longer
on the host (for example, removed by hand), and that generation cannot be rolled back to. If an update or build is interrupted, the next one says
"An earlier ... did not finish" and replaces it. `./bioaf build` changes the deployed version
(`BIOAF_IMAGE_TAG` in `docker/.env`) only after the build succeeds; the new images become current when
`./bioaf start` or `restart` runs them.

Before pulling or building, the updater frees space and checks it has enough:

| What | Rule | Override |
| --- | --- | --- |
| bioAF images | Removed unless a container (running or stopped) uses them, they are the current, previous or candidate generation, or they carry the version being installed. Other images are never touched. | - |
| Build cache | Never removed: it belongs to the host's shared Docker builder. Over 5 GiB, the updater says so and gives the command to free it | `BIOAF_BUILD_CACHE_BYTES` |
| Updater backups in `backups/` | The backups each update made (its recovery set) are kept for the current and previous generations. Of the rest, the 2 newest of each kind (`bioaf_pre_update_*.sql.gz`, `bioaf_pre_upgrade_*.dump` with its `.json`) are kept. Nothing is removed without a readable record. Backups from `./bioaf backup` (`bioaf_<timestamp>.sql.gz`) are never removed. | `BIOAF_KEEP_UPDATE_DUMPS` |
| Free space | 3.5 GiB for new images plus 1.5x the database for the backup must leave max(3 GiB, 10% of the disk) free, or the update stops before changing anything | `BIOAF_NEW_IMAGES_BYTES`, `BIOAF_DISK_FLOOR_MIN_BYTES`, `BIOAF_DISK_FLOOR_PERCENT` |
| Update agent log | `host-only/agent.log` rotates at 10 MiB, keeping `agent.log.1` and `agent.log.2` | `AGENT_LOG_MAX_BYTES` (agent environment) |

These budgets are provisional starting values. Removing an image's tag does not always free its bytes: layers
shared with kept images stay. During an update the host holds up to three generations of images (the incoming
one, current, and previous) until the next update removes the oldest.

Rolling back images is not the same as restoring the database: the previous generation's images may not run
against a database the new release migrated. To go back, follow the restore steps above with the backup listed
as the current generation's `recovery` in `host-state/deployments.json` (made before that update), set
`BIOAF_IMAGE_TAG` in `docker/.env` to the previous generation's `local_tag` shown there, and run
`./bioaf restart`. The two generations then swap: the one you returned to is current, and the one you left is
previous, so you can return to it the same way.

If the record is missing or damaged, the updater reports it and removes no images. A damaged record can be
deleted to start fresh: the next update or start records what is running, and images are pruned again from the
update after that.

## Reinstalling

This is a destructive reset for an intentional fresh installation. It removes the PostgreSQL volume,
host configuration (including encryption keys) and the default TLS certificate/key files. Before running
it, create and verify a database backup and save the matching `docker/.env`, encryption keyring, certificates
and any other recovery configuration outside the checkout. Retained cloud files and encrypted backup
records can still require the original keys after a new setup generates a different keyring.

After preserving that recovery material, the following resets an installation using the default paths:

```bash
./bioaf stop
docker compose -f docker/docker-compose.yml --env-file docker/.env down -v   # Destroys the database volume
rm docker/.env docker/certs/tls.crt docker/certs/tls.key
./bioaf setup
```

Removing the configuration and certificates makes `setup` generate fresh ones. This procedure does not
restore prior data or preserve the old encryption keys automatically. Ordinary image updates use the
[Updating](#updating) workflow and retain the database/configuration.

## Manual GCP VM Deployment

If you prefer to set up the GCP infrastructure manually instead of using
`install-gcp.sh`:

1. Create a VM (e2-medium or larger recommended):

   ```bash
   gcloud compute instances create bioaf \
     --zone=us-central1-a \
     --machine-type=e2-medium \
     --image-family=ubuntu-2604-lts-amd64 \
     --image-project=ubuntu-os-cloud \
     --boot-disk-size=30GB \
     --tags=bioaf
   ```

2. Open ports 80 and 443 in the firewall:

   ```bash
   gcloud compute firewall-rules create bioaf-allow-web \
     --allow=tcp:80,tcp:443 \
     --target-tags=bioaf \
     --source-ranges=0.0.0.0/0
   ```

3. SSH into the VM and install Docker:

   ```bash
   gcloud compute ssh bioaf --zone=us-central1-a
   # Follow Docker's official install instructions for Ubuntu
   ```

4. Clone and deploy:

   ```bash
   git clone https://github.com/bioAF/bioAF.git
   cd bioAF
   ./bioaf setup
   ```

5. Access at `https://<VM_EXTERNAL_IP>`.

## Checksum Verification Storage Costs

When a file arrives with an expected MD5 (an upload that supplied one, or a fetchngs samplesheet that
lists one), bioAF compares it with the stored bytes before the file is ready:

- **GCS:** objects uploaded whole carry an MD5 that bioAF trusts. Composite objects do not, and are read
  in full.
- **S3:** only a single-part object stored with SSE-S3 has an ETag that is its MD5. Uploads and copies of
  8 MiB or more are multipart, and SSE-KMS/SSE-C objects never qualify, so plan for a **full read of
  every large checksummed file** on AWS (one GET of the object, streamed in 8 MiB chunks).

## Post-Deploy Configuration

### SMTP

For email notifications and user invitations, configure SMTP in
Settings > Integrations after logging in.

With STARTTLS (port 587) or SSL/TLS (port 465), bioAF verifies the mail server's certificate and host name
before it sends the SMTP username and password. If the server uses a private certificate authority, add that
CA to the backend's trust store (`SSL_CERT_FILE`); bioAF never falls back to an unverified or plaintext
connection. A STARTTLS server that does not offer STARTTLS is refused. **None (port 25)** sends the credentials
and mail in plaintext and is only for a relay on a trusted network.

### Component Activation

From **Infrastructure > Components**, enable the available notebook, pipeline and visualization components
your team needs. Prerequisites can include provisioned compute/storage and a ready image; a toggle does
not always start an independent Terraform apply.
See [Compute Stack Setup](guides/compute-stack-setup.md) for the supported paths.

### HTTPS certificates and notebook access

bioAF serves the application on 443 and notebooks on 8443, on the same server and certificate. Notebooks
open on their own port so notebook pages cannot read the bioAF sign-in.

- **Public installations with only an IP address:** the installers keep the server's public address static
  (a GCP static address, an AWS Elastic IP) and request a Let's Encrypt certificate for it at the end of
  setup. These certificates last about six days; the update agent renews them automatically. To request one
  by hand or after the address changes: `./bioaf tls-issue-ip` on the server. Port 80 must stay reachable
  from the internet for renewal.
- **Public installations with a domain:** use Settings > Networking as before.
- **Private installations:** no public certificate authority issues certificates for private addresses.
  Upload a server certificate from your organization's own certificate authority in **Settings >
  Networking > Certificate from your organization** (needs permission to configure infrastructure). It
  must name the address people use for bioAF, and their devices must already trust that authority. bioAF
  does not renew an uploaded certificate: upload its replacement before it expires.

Every certificate is installed the same way: checked, swapped into place, checked by nginx, and the previous
one restored if nginx refuses it.

The installers open tcp:8443 like 443. An installation created before this release needs no manual step:
within a minute of starting after the update (and every six hours after), bioAF makes tcp:8443 reachable
from exactly the sources that can reach its HTTPS port, using the same cloud access it uses for the
server's SSH rules:

- GCP: for each firewall rule that allows or denies tcp:443 on the server, a `bioaf-notebook-gateway-*`
  rule matching only tcp:8443 with the same action, priority and sources, so exceptions to HTTPS apply to
  notebooks too.
- AWS: the sources of each HTTPS permission are added for tcp:8443 on the same security group, described
  as `bioAF notebook gateway`.

Notebook access narrows or closes when HTTPS does. bioAF changes only the 8443 access it created: rules
for port 443 and any 8443 rules you added yourself are never modified, so access to the web portal is
unchanged. If it cannot reconcile the port, the backend log says so and only opening notebooks is affected.

### Notebook sessions started before protected access

Sessions started before this release were reachable at a public address with no notebook sign-in. After
updating, run on the server:

```bash
./bioaf contain-notebook-exposure          # list them
./bioaf contain-notebook-exposure --apply  # remove their public address
```

`--apply` removes only the public address: the sessions keep running and nothing is deleted. Those sessions
cannot be opened from bioAF afterwards; their owners should **Stop** them (outputs in `/outputs` are saved)
and start a new session. Until every listed session is contained or stopped, the installation still has an
exposed notebook.

### Backup Configuration

Review [Backup & Recovery](user-guide-admin.md#backup--recovery), including creation-time checksums,
legacy-backup confirmation, strict import and the one-hour Accept/Reject review. Preparation checks both
scratch space and, in production Compose, the read-only database-volume capacity view. The UI workflow is
separate from host/updater dumps.

Backups are configured with sensible defaults. Review and adjust retention
policies in Infrastructure > Backup & Recovery.

## Teardown

### Remove Managed Cloud Compute

Use **Infrastructure > Components > Teardown** for the managed compute stack. This action keeps storage
buckets. **Destroy Storage** is a separate destructive operation offered after compute removal. It empties
and deletes managed buckets and removes storage-module messaging resources, including GCP Pub/Sub topics
and subscriptions. On AWS it can also remove managed image-build infrastructure when deployed. Preserve
and verify files and required configuration first. See [Life After bioAF](life-after-bioaf.md).

Destroy Storage acts only on buckets bioAF has established as this installation's, pauses uploads and
stops before deleting anything while uploads are still running, and can be run again after a failure to
continue where it stopped. The next storage deployment creates buckets with new names. See
[Uploads and Destroy Storage](user-guide-admin.md#uploads-and-destroy-storage).

### Stop the Application Host

From the host checkout:

```bash
./bioaf stop
```

Stopping services keeps PostgreSQL's Docker volume and does not remove other cloud resources. Deleting
the application VM or running a volume-removal command such as `docker compose down -v` can destroy the
host database. That is not the same as cloud-compute teardown and is not required just to stop bioAF.
Save verified database backups, keys and host configuration before permanently removing the host or volumes.
