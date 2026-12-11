# Cryptography diagnostics

`scripts/security/crypto_diagnostics.py` reports which cryptography a bioAF Installation actually uses for key
establishment and what real TLS connections negotiate, so you can see where post-quantum (hybrid ML-KEM)
protection is in place and where it is not. It is read-only: it changes no configuration, keys, certificates,
containers or data, needs no database or application secrets, and never reads `docker/.env` or private keys.

The source inventory of every connection and key it relates to is in [crypto-inventory.md](crypto-inventory.md).

## What it does and does not tell you

- **Local capability** (the default): the host's `openssl`, OpenSSH client and Python, the Docker runtime and
  image store, each running bioAF service's own TLS library (`nginx -V`, the backend's Python `ssl`, the
  frontend's Node), the checkout's revision and the deployment generation `host-state/deployments.json` records
  as running. Capability is not negotiation: a library that supports ML-KEM may still negotiate a classical group.
- **Live TLS observations** (only for targets you name): one verified handshake per target and client, recording
  the protocol, cipher, negotiated group, peer signature type, trust result, and the SHA-256 and expiry of the
  certificate the peer presented on that same connection.
- **Live SSH observations** (only for a server and account you name): the key exchange of one authenticated
  connection with a pinned host key.
- An observation describes that client's connection over that route. It does not certify what a browser, a
  cloud SDK, a Kubernetes pod or a Work Node negotiates; those paths stay unmeasured in the inventory until they
  are observed directly.
- A hybrid key exchange does not make the certificate or SSH identity post-quantum. Key establishment and
  authentication are reported separately.

## Requirements

- `python3` 3.10 or newer (the host minimum; nothing to install).
- Optional: `openssl` for local capability and host-tool probes, `ssh` for OpenSSH capability, and Docker access
  (the user that runs bioAF) for runtime, service and container-probe inspection. A missing tool is reported,
  not installed.

## Running it

From the Installation's checkout (the release carries the script):

```bash
cd ~/bioAF
python3 scripts/security/crypto_diagnostics.py --output ~/crypto-report.json
```

Options:

| Option | Meaning |
| --- | --- |
| `--tls-target HOST:PORT` | A listener to probe (up to 8; DNS name, IPv4 or `[IPv6]`). Needs `--client`. Nothing is probed without it. |
| `--client host` / `--client container` | Which TLS client makes the handshake. Both may be given; each is its own observation. |
| `--verify-name NAME` | The DNS name or IP the certificate must match (default: the target host). |
| `--ca-file PEM` | An explicit public CA bundle (only `CERTIFICATE` blocks are accepted). Default: the client's own public trust store. |
| `--allow-pull` | With `--client container`: allow pulling the approved probe image if it is not already present. |
| `--image-metadata JSON` | The reviewed `docker/image-inputs.json` to take the probe image identity from (default: the one beside the script). |
| `--container-network bridge\|host` | Network for container probes (default `bridge`). Use `host` on Linux to reach a listener on the host's loopback. |
| `--checkout DIR` | The bioAF checkout to describe (default: the one the script is in). |
| `--ssh-target HOST:PORT` | An SSH server to observe once. Needs the three options below. |
| `--ssh-user NAME`, `--ssh-identity FILE`, `--ssh-known-hosts FILE` | The account, its private key file (read only by `ssh`, never by the collector) and a `known_hosts` file holding the server's public host key. |
| `--timeout SECONDS` | Per command and handshake, 1-120 (default 10). |
| `--output FILE` | Write the JSON report to FILE instead of standard output. |

Exit status describes whether the requested inspection completed, not how secure anything is:

| Code | Meaning |
| --- | --- |
| `0` | Everything requested completed. Classical results can still be present. |
| `1` | A valid but partial report: a tool, container, Docker, trust check, timeout, image or cleanup prevented a requested inspection. `errors` names each category. |
| `2` | Invalid invocation or unsafe target (for example a URL, credentials or shell characters). Nothing ran. |
| `3` | No report could be delivered (output failure, or the run was interrupted; any probe container was removed first). |

## Choosing a TLS client

Ubuntu 22.04 and 24.04 ship OpenSSL 3.0, which cannot offer ML-KEM, so `--client host` on those hosts always
negotiates a classical group, whatever the server supports. Ubuntu 26.04's OpenSSL 3.5 can. To measure whether
a listener negotiates hybrid key exchange from any host, use `--client container`: a short-lived container from
the approved probe image (Python 3.12 Debian image with OpenSSL 3.5, recorded as `tls-probe-client` in
`docker/image-inputs.json`).

Examples (run on the Installation's server; bioAF's certificate covers its public IP or name):

```bash
# From outside: probe the public listeners with both clients.
python3 scripts/security/crypto_diagnostics.py --tls-target bioaf.example.org:443 \
    --tls-target bioaf.example.org:8443 --client host --client container

# On the server: loopback route to nginx, verifying the certificate's public IP.
python3 scripts/security/crypto_diagnostics.py --tls-target 127.0.0.1:443 --verify-name 203.0.113.10 \
    --client container --container-network host
```

The report keeps every route and client separate. A loopback observation does not prove the externally routed
path, and a host-tool result never overrides a container result for the same target.

The collector reports what the client's default offer negotiated. To check that a listener *prefers* the hybrid
group, offer the classical group first from an OpenSSL 3.5 client; it then sends only an `X25519` key share:

```bash
host=bioaf.example.org port=443
out="$(timeout 20 openssl s_client -connect "$host:$port" -groups X25519:X25519MLKEM768 -verify_return_error \
    -verify_hostname "$host" -msg </dev/null 2>&1)"; status=$?
echo "openssl exit status: $status"
printf '%s\n' "$out" | grep -E "ServerHello|^Verification|Negotiated TLS1.3 group|Peer Temp Key"
```

The result counts only if the exit status is `0` and the output includes `Verification: OK`. Status `124` means the
handshake did not finish within 20 seconds; any other non-zero status, or a `Verification error` line, means the
connection failed or the certificate did not verify, so nothing about the key exchange can be concluded. Never
retry with verification disabled.

For a verified connection, two ServerHello lines (the first is the server's retry request) followed by
`Negotiated TLS1.3 group: X25519MLKEM768` mean the server asked for and got the hybrid share. One ServerHello and
`Peer Temp Key: X25519` means it accepted the classical share. Repeat with `port=8443`. The output is kept in a
shell variable, not a file, because it includes session details.

### Trust

Verification is never disabled. A wrong name, untrusted issuer or expired certificate is reported as
`trust: failed` with the reason, and never as a negotiated result, even though the handshake may have selected
a hybrid group.

- **Public certificates** (Let's Encrypt IP or DNS certificates): the client's public trust store is enough.
  Renewal changes the recorded fingerprint and expiry; that is evidence, not a new pin.
- **Private CA**: ask your PKI administrator (or your organization's internal CA distribution) for the public
  root and intermediate certificates as PEM. Save them to a separate file outside bioAF's certificate directory
  and pass it with `--ca-file`. Never point it at `docker/certs` or any file holding a private key; such a file
  is refused. For container probes the bundle is piped into the container; no host directory is mounted.

## SSH observations

`--ssh-target` runs one `ssh -v` connection that executes `true`, with strict host-key checking against the
`known_hosts` file you give, no SSH agent, no configuration file and no password prompts. The negotiated key
exchange is reported only when the host key verified and the user key authenticated: OpenSSH settles the key
exchange before it checks the host key, so a refused connection still shows an algorithm, and that is never
counted. A changed or unknown host key is `trust: failed`; a refused user key is `authentication_failed`.
The host's OpenSSH client decides what is offered (Ubuntu 22.04 and 24.04 offer the hybrid
`sntrup761x25519-sha512@openssh.com`; 26.04 also offers `mlkem768x25519-sha256`). Offering is not preferring:
Ubuntu 22.04's OpenSSH 8.9 lists curve25519 first and negotiates classical even with a server that offers SNTRUP.

The collector observes OpenSSH clients only. For the backend's own SSH to Work Nodes (AsyncSSH), use
`python -m app.cli.ssh_transport_probe` in the backend container; see [SSH key exchange](ssh-key-exchange.md).

## Observing a service's own TLS connections

The TLS client options above measure the probe's connection, not what a bioAF service negotiates. To see what a
running container's own clients actually negotiate with a peer (for example the backend or notebook gateway to the
Kubernetes API server), observe that container passively while the operation happens:

| Option | Meaning |
| --- | --- |
| `--observe-container NAME` | The running container whose connections are observed (name or ID). |
| `--observe-peer HOST:PORT` | Only connections to this peer are reported. The name is resolved inside the container's own network namespace. |
| `--observe-seconds N` | How long to watch, 1-120 (default 30). |
| `--operation-ref REF` | A short label for what you did during the window (letters, digits, `.`, `_`, `-`). Recorded in the report. |
| `--allow-build` | Allow building the observer image (fetches Debian's tshark package) if it is not already present. |
| `--allow-pull` | Allow pulling the approved probe image the observer is built from. |

How it works: the observer image is the approved probe image plus Debian's `tshark` at an exact version. One
container joins the target's network namespace with only the `NET_RAW` capability (non-promiscuous capture,
read-only filesystem, no new privileges) and streams packets for the peer's port to a second container that has no
network, no capabilities and no root, which decodes the TLS handshakes. Nothing is written to disk: no packet
capture, key log, header or payload is kept. Every observer container runs with Docker logging disabled
(`--log-driver none`), so the packet stream never reaches Docker's log store or the installation's log destination. The target container is not changed, restarted or given any
privilege. Both observer containers are removed when the run ends, fails, times out or is interrupted.

When the collector prints `perform the operation now`, do the operation (open the notebook, run the probe below).
Each connection to the peer during the window is reported separately, oldest first:

- `group`: the key-establishment group of the final ServerHello (TLS 1.3); `hello_retry`/`retry_group` when the
  server first asked for a different share; `client_offered_key_shares`: what the client sent first.
- `client_outcome`: `continued` (the client sent encrypted records and no alert) or `refused` (it sent an alert).
  Some clients (Python asyncio: httpx, websockets) close without an alert when they refuse a certificate; those
  connections are `unknown`, never established.
- `status`: `hybrid_observed`, `classical_observed`, `not_established` (refused) or `unknown` (TLS 1.2, a
  pre-standard Kyber group, nothing seen, or no sign the client went on). `none_seen` for the whole observation
  means no connection to that peer happened in the window. Unknown, refused and empty windows make the run partial.
- `incomplete` for the whole observation means the window may be missing connections: the capture reached its
  packet limit (`observation_incomplete_packet_limit`), the kernel dropped packets
  (`observation_incomplete_packets_dropped`), the capture never reported its packet count, or there were more than
  256 connections to the peer (`observation_incomplete_connection_limit`) or more decoded rows than the decoder
  limit (`observation_incomplete_row_limit`). The connections that
  were decoded are still listed, but the run is partial and is never a result. Decoder output past its limit
  (`observation_oversized`) reports no connections at all. Watch a shorter window or a quieter peer and run again.

A group alone never proves the certificate verified. Pair each observation with the operation's own result (the
probe's `outcome`, or the notebook opening).

### Kubernetes API connections (backend and notebook gateway)

The backend's Kubernetes REST and pod-exec clients, and the gateway's pod-proxy HTTP and WebSocket clients, are four
different TLS clients. Measure each on its own connection:

```bash
# On the server, from the checkout (~/bioAF).
dc="docker compose -f docker/docker-compose.yml --env-file docker/.env"
# The API server endpoint the backend uses is the probe's "target":
$dc exec backend python -m app.cli.cluster_transport_probe rest --installation
api=203.0.113.20:443   # the "target" printed above

# Backend REST and exec: observe the backend container while the probe uses the Installation's own cluster
# client (exec needs a running notebook session of yours: organization and session IDs from Notebooks).
python3 scripts/security/crypto_diagnostics.py --observe-container "$($dc ps -q backend)" --observe-peer "$api" \
    --observe-seconds 40 --operation-ref backend-rest-exec --allow-pull --allow-build --output ~/k8s-backend.json &
# when it prints "perform the operation now":
$dc exec backend python -m app.cli.cluster_transport_probe all --installation --organization-id 1 --session-id 42
wait

# Gateway HTTP and WebSocket: observe the notebook gateway while you open that notebook in the browser.
python3 scripts/security/crypto_diagnostics.py --observe-container "$($dc ps -q notebook-gateway)" \
    --observe-peer "$api" --observe-seconds 60 --operation-ref gateway-open-notebook --output ~/k8s-gateway.json
```

The probe prints one JSON document with each transport's outcome (`ok`, `tls_failed`, `unauthorized`, `unreachable`,
`timeout`, `protocol_error`, `session_not_found`, `session_not_running`) and no token, header or body. The probe runs
REST then exec, so the backend observation's connections appear in that order. The gateway opens several
connections while a notebook loads; each is listed. Observing during other activity can add connections; use a
quiet moment and say so in `--operation-ref`.

## Go tools: Terraform, providers and Packer

Terraform, its providers, Packer and Packer's plugins use Go's own TLS, not OpenSSL. What a Go program offers by
default depends on the Go release it was built with and the default GODEBUG settings it carries, both recorded in the
executable:

```bash
python3 scripts/security/go_buildinfo.py /path/to/terraform /path/to/terraform-provider-google_v5.45.2_x5
```

`default_key_exchange` is `hybrid_default` (Go 1.24 or later, X25519MLKEM768 offered), `pre_standard_default` (Go
1.23, the Kyber draft), `classical_default` or `unknown`. That is capability, not measurement: a program can choose
its own groups and a `GODEBUG` environment variable can change the default. To measure, observe the backend
container while bioAF runs Terraform (for example during an infrastructure update), naming a host only one binary
reaches (Terraform core reaches the state bucket; a provider reaches its API, such as `compute.googleapis.com:443` or
`ec2.us-east-1.amazonaws.com:443`):

```bash
python3 scripts/security/crypto_diagnostics.py --observe-container "$($dc ps -q backend)" \
    --observe-peer compute.googleapis.com:443 --observe-seconds 120 --operation-ref terraform-plan --output ~/tf.json
```

The cloud providers bioAF pins today (hashicorp/google 5.45.2, hashicorp/aws 5.100.0) offer only classical groups.
Packer and its plugins run in Cloud Build or CodeBuild, where this collector cannot observe them; their build info
shows Go 1.26 (hybrid by default).

## Browser transfers to Cloud Storage and S3

Uploads and downloads of files go from the browser straight to the bucket with signed links; they never pass through
nginx, so the listener measurements above say nothing about them. `scripts/security/browser_tls_observer.py` watches
a Chrome you start with remote debugging and reports, for each request to the storage host you name, what Chrome
negotiated for that very request.

1. Start a separate Chrome profile with DevTools on loopback only (it can control that browser, so do not use your
   everyday profile, and close it when done):

   ```bash
   "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9222 \
       --remote-debugging-address=127.0.0.1 --user-data-dir="$(mktemp -d)"
   ```

2. Sign in to bioAF in that window and open the page you will upload from.
3. Start the observer with the bucket's host, then upload and download a file when it says
   `perform the transfer now`:

   ```bash
   # GCP: signed links and resumable uploads use storage.googleapis.com.
   python3 scripts/security/browser_tls_observer.py --storage-host storage.googleapis.com --seconds 180 \
       --operation-ref upload-download --output ~/browser-storage.json
   # AWS: virtual-hosted bucket names, for example my-bucket.s3.us-east-1.amazonaws.com.
   python3 scripts/security/browser_tls_observer.py --storage-host my-bucket.s3.us-east-1.amazonaws.com ...
   ```

Each request is listed with its method, type (`Preflight` for CORS checks), HTTP status and protocol (`http/1.1`,
`h2`, `h3`), Chrome's connection id (requests on one reused connection share it), and the TLS protocol, key-exchange
group and cipher Chrome reports for it, or Chrome's error. `X25519MLKEM768` is `hybrid_observed`; `X25519` or `P-256`
is `classical_observed`; a response without a group is `unknown`, and a request that failed before any response is
`not_established`. A request that failed after its response keeps that response's group and lists the error: a
download Chrome hands to its download manager ends this way (`net::ERR_ABORTED`). A response Chrome served from its cache or a service worker is `cached`: no connection was made for it, so it
keeps no TLS facts, is never evidence of a negotiation, and makes the run exit non-zero (disable the cache in that
profile, or use fresh signed links, and repeat). Requests are listed in the order
Chrome reports them, which can put an upload before its CORS preflight. Paths, signed query strings, headers, bodies
and certificate details are never kept: each event is reduced to those fields as it arrives, and the observer asks
Chrome to leave request bodies out of the events altogether. `--storage-host` takes an exact host (optionally `:port`) or `*.suffix` for subdomains only.

Each redirect hop is its own request with its own response: a bucket that answers `307` is listed with that `307`
and the TLS facts of that hop, and a hop to a host you did not name is not reported (and never lends its group to the
named host). Status `incomplete` (error `incomplete_request_limit`, `incomplete_devtools_message_too_large` or
`incomplete_devtools_volume_limit`) means a limit cut the window short: the requests listed are real, but others may
be missing, so the run is not a result. Close other tabs or watch a shorter window. The report is written to a fresh
file that replaces `--output` (never through a link at that path), readable only by you.

What this covers: Chrome on your machine, to that provider endpoint, through your network (a proxy that terminates
TLS would be the connection Chrome reports; the proxy's own connection to the provider is not observed). Safari and
Firefox do not expose the group this way; their transfers are checked for correctness only and their group is
unknown. HTTP/3 is reported as `h3`, not disabled.

## The container probe

The probe image is found only by the local image identities the reviewed `docker/image-inputs.json` approves
for your Docker image store, checked for `linux/amd64`, and run by that identity with `--pull=never` in a fresh
container that is read-only, unprivileged, without capabilities, without bioAF's environment or volumes, and
removed afterwards. A tag that merely matches the probe's name is never used.

Docker reports a different local identity depending on the image store and how the image arrived:

| Image store (`docker info`) | How the image arrived | Approved local identity |
| --- | --- | --- |
| classic (`overlay2` and other graph drivers) | pull, or load of either archive below | config `sha256:d497f3e5...` |
| containerd (`driver-type io.containerd.snapshotter.v1`) | pull | index `sha256:5b5fe805...` (accepted only through its approved linux/amd64 manifest) |
| containerd | load of an archive saved on containerd with `--platform linux/amd64` | manifest `sha256:4a68d316...` |
| containerd | load of an archive saved on a classic store | `sha256:8c2e8c32...` |

The full values are in `docker/image-inputs.json` (`tls-probe-client` > `identities`). The report records the
image store, the identity kind and value it matched, any repository digests Docker shows (an archive load has
none), and the probe's OpenSSL version. If the store is not recognized, the image is missing, the identity or
platform does not match, or the metadata is inconsistent, nothing is run and the report is partial (exit 1).

**Connected servers:** pass `--allow-pull` once; only the approved pin is pulled, then verified like any other
image. Without the flag the collector never contacts a registry. bioAF's install, setup and update never pull
the probe image.

**Disconnected servers:**

1. On a connected machine with Docker: `docker pull --platform linux/amd64 <tls-probe-client reference>` and
   `docker save --platform linux/amd64 <reference> -o tls-probe-client.tar`.
2. Move `tls-probe-client.tar` and the reviewed `docker/image-inputs.json` through your normal artifact process.
3. On the server: `docker load -i tls-probe-client.tar`, then run the collector with `--client container`
   (and `--image-metadata` if the checkout's own file is not the reviewed one). The loaded image has no
   repository digest; it is verified by its approved local identity instead.

A pulled or loaded probe image stays in Docker's image cache until you remove it
(`docker image rm <identity from the report>`); it does not affect bioAF.

## Fresh installations, upgrades and older releases

- **Fresh installation:** the checkout includes the script; it works before `./bioaf setup` (no database or
  secrets needed) and after.
- **After an update:** `./bioaf update` checks out the new release, which carries the script. Nothing is rerun
  and nothing runs automatically.
- **An older release you are not upgrading:** copy the fixed file set from a reviewed bioAF release into a fresh
  directory outside the checkout, keeping the layout:

  | File | Purpose |
  | --- | --- |
  | `scripts/security/crypto_diagnostics.py` | The collector |
  | `scripts/docker_runtime.py` | The Docker image-store classifier it uses |
  | `docker/image-inputs.json` | Only for `--client container`: the reviewed probe identity |

  Take the SHA-256 of each file from a trusted copy of that release (for example
  `git -C <trusted clone> show <tag>:<path> | sha256sum`), not from the copied files. Copy them over your existing
  SSH or SCP access, check the hashes, and run with `--checkout` pointing at the Installation's checkout:

  ```bash
  mkdir -m 700 /tmp/bioaf-crypto && cd /tmp/bioaf-crypto   # the copied files go here, same relative paths
  sha256sum scripts/security/crypto_diagnostics.py scripts/docker_runtime.py
  python3 scripts/security/crypto_diagnostics.py --checkout ~/bioAF --output ~/crypto-report.json
  rm -rf /tmp/bioaf-crypto
  ```

  The report's `collector.files` repeats the hashes it ran from, separately from the checkout revision and the
  running deployment, so a newer collector inspecting older containers is visible as such.

## Using reports in acceptance runs

A targeted acceptance run ([crypto-acceptance.md](crypto-acceptance.md)) cites these reports. For each observation it
needs, copy the status (`hybrid_observed`, `classical_observed`, `unknown`), the trust result and the negotiated group
into that case's result file and list the sanitized report under `reports`; `transport_acceptance.py evaluate` refuses
evidence that contains signed URL queries, tokens or private keys. Record the revision and image digests the report's
`installation` and `serving_containers` sections show: a result from another revision or image is stale, never a pass.
A report with `completeness: partial` or an `inspection_error` leaves the observation incomplete.

## Keeping the evidence

Reports contain host names, image identities, certificate fingerprints and library versions; they contain no
secrets. Keep them with your other operational records, and compare runs by observation time, client identity and
certificate fingerprint. Record a finding in the inventory only after reviewing it; the collector never edits
the inventory.
