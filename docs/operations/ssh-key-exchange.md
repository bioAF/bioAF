# SSH key exchange

What each SSH connection bioAF makes or manages negotiates, how to check it, and what changes for new Work Node
images. The key exchange protects recorded traffic from future decryption; it does not change who is trusted.
Host keys, user keys and their fingerprints are unchanged, and every path keeps its existing host verification.

The post-quantum hybrid groups are `mlkem768x25519-sha256` (ML-KEM, standardized; offered from OpenSSH 9.9, the default from 10.0) and
`sntrup761x25519-sha512` (Streamlined NTRU Prime, OpenSSH 9.0 and later). `curve25519-sha256` is classical. The
SSH identity keys (Ed25519 host and sync keys, RSA-4096 scientist keys, Ed25519 administrator keys) are classical
signatures in every case; that is separate follow-on work.

## What each path negotiates

| Path | Client | Server | Negotiates |
| --- | --- | --- | --- |
| Backend to a new Work Node (Stop-time save, liveness report) | Backend AsyncSSH 2.24.2 with pyca ML-KEM | Ubuntu 26.04 OpenSSH 10.2 | `mlkem768x25519-sha256` |
| Backend to an existing Work Node built before this release | Same | Ubuntu 22.04 OpenSSH 8.9 | `curve25519-sha256` (classical) |
| Git clone from a new Work Node | Ubuntu 26.04 OpenSSH 10.2 | Your Git server | ML-KEM when the server offers it |
| Git clone from an existing (22.04) Work Node | OpenSSH 8.9 | Your Git server | `curve25519-sha256`, even if the server offers SNTRUP |
| Git from an RStudio session terminal | Notebook image (Ubuntu 26.04, OpenSSH 10.2) | Your Git server | ML-KEM when the server offers it |
| Custom-pipeline clone and notebook autocommit | Pinned `alpine/git` (OpenSSH 10.6) | Your Git server | ML-KEM when the server offers it |
| Administrator to an Ubuntu 26.04 host | Your workstation's OpenSSH | OpenSSH 10.2 | With OpenSSH's own defaults: ML-KEM from 10.0+, SNTRUP from 9.0-9.9, classical from older clients. Your client's configuration can change this (macOS: see below) |

The backend's AsyncSSH has no SNTRUP (that would need liboqs, which bioAF does not install). A server that offers
only SNTRUP is refused rather than weakened; no bioAF-managed server is configured that way. bioAF sets no SSH key
exchange anywhere: all of these are library and distribution defaults.

The SSH client chooses among the algorithms both sides offer, so the workstation's configuration decides the
administrator path. macOS ships `/etc/ssh/crypto.conf`, which puts `ecdh-sha2-nistp256` first: a Mac with its
default configuration negotiates that classical exchange with a bioAF host even though its OpenSSH supports ML-KEM.
To prefer the hybrid exchange for bioAF hosts, add to `~/.ssh/config` (your own settings are read before the system's):

```text
Host <your bioAF host>
    KexAlgorithms ^mlkem768x25519-sha256
```

Then `ssh -G <your bioAF host> | grep kexalgorithms` lists `mlkem768x25519-sha256` first.

GitHub's SSH servers decide what Git clones to GitHub negotiate. A custom Git server negotiates whatever it supports;
bioAF does not certify custom servers, custom Work Node images or operator workstations.

## New Work Node images use Ubuntu 26.04

New Work Node environment builds start from Ubuntu 26.04 on both clouds (GCE family `ubuntu-2604-lts-amd64`;
Canonical's `ubuntu-resolute-26.04` AMIs), the same release new application hosts use. The image is labelled with its
base: GCE label `bioaf-base-os=ubuntu-2604`, AMI tag `bioaf:base-os=ubuntu-26.04`. Images without that label or tag
were built on Ubuntu 22.04.

- **Existing Environment Versions and running Work Nodes do not change.** They keep their image, their recorded
  host identity and their save and report path, and stay classical. Nothing is rebuilt or restarted for you.
- **To move an environment to 26.04**, rebuild it (or publish a new version). A rebuild creates a new build number
  and a new image; the earlier image is kept. Work Nodes launched from the new build negotiate ML-KEM with the
  backend.
- **Check the environment first.** The shipped scRNA-seq environment builds and runs on 26.04. A custom
  `environment.yml` that pins packages without 26.04-compatible builds, or that depends on Ubuntu 22.04 system
  libraries, may fail to build; keep using the previous build until it is fixed.
- **Going back** means launching from the previous build. A running node is never downgraded.

## Checking what the backend negotiates

The backend image carries a probe that uses the backend's own SSH library and connection rules (the `bioaf-sync`
account, the host key recorded at launch, nothing else). Run it in the running backend container:

```bash
# What the loaded library can negotiate (expect "status": "hybrid_capable").
docker compose exec backend python -m app.cli.ssh_transport_probe capability

# One Work Node: the product's own liveness report, with the key exchange observed.
docker compose exec backend python -m app.cli.ssh_transport_probe work-node --organization-id 1 --session-id 42
```

Both `connect` and `work-node` report the same evidence: the account, whether the pinned host key verified
(`trust`) and the login succeeded (`authenticated`), the server's SSH version string, the negotiated cipher and MAC,
every key exchange observed, the pinned host key's SHA256 fingerprint and a status: `hybrid_observed`, `classical_observed`, `kex_unobserved` (the library did not report an algorithm, which is
never counted as hybrid), or `failed` with an `error` (`host_key_rejected`, `authentication_failed`,
`key_exchange_failed`, `timeout`, `protocol_error`, `untrusted`, `unreachable`, `session_not_found`). No key, address
or command output is printed. Exit status: 0 observed, 1 failed, 2 invalid arguments. `--timeout SECONDS` (1-120, default 20) bounds the whole
command, including the session lookup and provider calls; it ends within that time plus two seconds even if a
provider call is stuck. The probe makes one
connection and changes nothing on the node; it observes AsyncSSH's own debug record for that one process only.

For the administrator path, run the [cryptography diagnostics](crypto-diagnostics.md) `--ssh-target` option from
your workstation, or `ssh -v <host> true 2>&1 | grep 'kex: algorithm'` after a successful login. The diagnostics
command runs `ssh -F /dev/null`, so it reports what OpenSSH's own defaults negotiate, not your configuration; the
`ssh -v` check shows what your configured client negotiates.

## Repeatable checks

Every pull request that changes an SSH input runs the backend, administrator and Git SSH fixtures
(`test_ssh_backend_transport.bats`, `test_ssh_admin_host.bats`, `test_git_ssh_clients.bats`) in the Transport Fixtures
job, every backend image build checks that the image just built is `hybrid_capable`, and every release runs the same
fixtures against its published backend image. Live acceptance case S5 ([crypto-acceptance.md](crypto-acceptance.md))
repeats the Work Node, user and Git observations above on published images, including a rekey; the ledger's
SSH rows ([crypto-inventory.md](crypto-inventory.md#coverage-state)) record the current state.

## Recovery

This change touches no key, fingerprint, login policy or firewall rule, so recovery access is unchanged. If a new
26.04 environment build fails, the previous build stays available. If a Work Node cannot be reached, it is reported
as before (`unreachable`, `untrusted`); Stop keeps the node when output cannot be saved.
