# Cryptography inventory and coverage ledger

Every connection, key and cryptographic mechanism bioAF uses, with who owns it, what protects it today, what
evidence exists, and what happens next. This is the single ledger the post-quantum transport work extends; later
steps update these rows rather than starting another inventory. How to collect evidence:
[crypto-diagnostics.md](crypto-diagnostics.md). How to run the repeatable acceptance cases and what bioAF protects:
[crypto-acceptance.md](crypto-acceptance.md). Ordered follow-on work: [crypto-followups.md](crypto-followups.md).

Reconciled on 2026-12-10 against release `v2026.12.26` (`c4921f05`), which contains the diagnostics (step 01), hybrid
web TLS (step 02), hybrid SSH (step 03) and outbound transport verification (step 04). Measured facts are local fixture
or harness evidence unless a row says `live`. Live evidence so far was taken on images built locally from branch
commits (named in each row), not on the published `v2026.12.26` images: same source, different image identity.
Evidence for one image identity does not certify a rebuilt one. The [Coverage state](#coverage-state) table gives every
row's current state, owner and next action. This is not complete post-quantum protection: certificates, SSH identities,
cloud identities and software signatures remain classical, and several peers are outside bioAF's control.

## How to read a row

- **Mechanism**: key establishment / authentication / bulk protection. "Library default" means bioAF configures
  nothing, so the client or server library decides.
- **Exposure**: whether a large quantum computer would matter. Classical key exchange (ECDHE, RSA key transport)
  is exposed to record-now-decrypt-later. Classical signatures (RSA, ECDSA, Ed25519) are exposed only to future
  forgery, which matters for long-lived trust anchors. Symmetric encryption, MACs and password hashes are not
  broken by known quantum attacks at these sizes and are kept.
- **Evidence**: `source` (read from code), `capability` (a library supports something), `fixture` (a real
  handshake against a local test peer), `live` (observed on a designated Installation), or `unmeasured`.
- **Finding IDs** (`F-..`) refer to privately tracked follow-ups; this page states only the protection limit.

## Live baseline: one GCP Installation (December 8, 2026)

One GCP Installation on Ubuntu 26.04.1 (Docker 29.10.1, containerd image store), running images built locally from
`9d081c68` (the step-01 branch):

- Both public listeners (application `:443`, notebook `:8443`) negotiated `X25519MLKEM768` over TLS 1.3 with a
  verified Let's Encrypt certificate (RSA-PSS signature), from an external client and from the pinned probe
  client, and on the server's loopback route from the host's own OpenSSL 3.5.5 and the probe client.
- Serving processes load OpenSSL 3.5.9 (nginx, frontend) and 3.5.10 (backend, notebook gateway). The host's
  OpenSSH 10.2p1 client offers `mlkem768x25519-sha256`.

Later live runs (below) extend TLS-01 and TLS-02 to AWS and to fresh GCP Installations.

## Live: web ingress on GCP and AWS (December 8-9, 2026)

Two throwaway Installations (GCP and AWS, Ubuntu 26.04) first on published `v2026.12.17` images, then on a candidate
built locally from `3e684fc6`, and the GCP Installation above at `8b0d7133` (local build). On both listeners and both
clouds, from the pinned probe client (OpenSSL 3.5.9) with public trust verified:

- a client offering `X25519` first gets a HelloRetryRequest and ends on `X25519MLKEM768`; a hybrid-first client
  negotiates it directly; an `X25519`-only TLS 1.3 client gets `X25519`; TLS 1.2 gets ECDHE (`X25519`). 320 timed
  handshakes, no failures; the retry costs about one round trip.
- Let's Encrypt IP certificates (ECDSA P-256 leaves, six-day lifetime) issued and renewed through the update agent;
  renewal failure with the CA unreachable kept the prior certificate, recovery and restart followed, and every state
  negotiated `X25519MLKEM768`. An organization-CA certificate verified against its CA (AWS).
- Workflows: sign-in and API, upload and download, Jupyter with WebSocket and reconnect, RStudio sign-in, a replayed
  notebook ticket refused (403), no ticket refused (401), cross-origin requests blocked.

Not proven live: a fresh installation that passes before any compensating restart (step 02's first-boot wait and a
never-restarted notebook gateway); updates were made with build, restart and migrate, not through the updater.

## Live: SSH on GCP and AWS (December 10, 2026)

The GCP Installation above and a throwaway AWS Installation (backends built locally from `15c521a0` through
`ae9a4dfc` on GCP and `4059a4e7` on AWS; the served AsyncSSH is `hybrid_capable`):

- Administrator SSH to Ubuntu 26.04.1 (OpenSSH 10.2p1, `mlkem768x25519-sha256` first): a Mac's OpenSSH 10.2p1 with
  `-F /dev/null` negotiates `mlkem768x25519-sha256`; with macOS's default `/etc/ssh/crypto.conf` it negotiates
  `ecdh-sha2-nistp256`.
- Backend to Work Node (`ssh_transport_probe work-node`): Ubuntu 26.04 nodes `mlkem768x25519-sha256`
  (`hybrid_observed`, host key verified) on both clouds; an existing Ubuntu 22.04 node `curve25519-sha256`
  (`classical_observed`, retained by design until its environment is rebuilt).
- User to Work Node with the user's bioAF key: 26.04 nodes `mlkem768x25519-sha256`; a 22.04 node
  `sntrup761x25519-sha512@openssh.com`.
- Git over SSH to GitHub (host key verified, authentication refused for want of a registered key): the pinned
  `alpine/git`, 26.04 nodes and the AWS Jupyter and RStudio pods `mlkem768x25519-sha256`; a 22.04 node
  `curve25519-sha256`.

## Live: one GCP and one AWS Installation (December 10-11, 2026)

One GCP Installation (GKE) and one throwaway AWS Installation (EKS, us-west-1), backend and notebook gateway images
built locally from `b569a0fa` (GCP) and `513463aa` (AWS, a later commit of the same branch), measured with the passive observer (`crypto_diagnostics.py --observe-container`) and the
browser observer from one workstation. Results are in TLS-07, TLS-08, TLS-10, TLS-12 and TLS-16. Other rows, other
regions, Ubuntu 22.04/24.04 hosts and RStudio sessions remain unmeasured live.

## Measured so far (fixtures and harnesses)

- The pinned nginx (`nginx:1.31.10-alpine`, OpenSSL 3.5.9) with bioAF's production TLS settings negotiates
  `X25519MLKEM768` with a client that offers it, and `X25519` with one that does not.
- Both listeners, run as `docker/docker-compose.yml` runs them (the production template rendered by the image),
  prefer the hybrid group with no explicit group setting: a client that lists `X25519` first and sends only an
  `X25519` key share is asked to retry with `X25519MLKEM768` and negotiates it. Classical TLS 1.3 clients and
  TLS 1.2 clients (ECDHE) keep access and are reported as classical (`tests/shell/test_tls_ingress_acceptance.bats`).
- Host clients: Ubuntu 22.04 (OpenSSL 3.0.2) and 24.04 (OpenSSL 3.0.13) offer no ML-KEM and negotiate `X25519`;
  Ubuntu 26.04 (OpenSSL 3.5.5) negotiates `X25519MLKEM768`. OpenSSH clients: 22.04 and 24.04 offer the hybrid
  `sntrup761x25519-sha512@openssh.com`; 26.04 also offers `mlkem768x25519-sha256`.
- SSH: Debian OpenSSH 10.0p1 client and server negotiate `mlkem768x25519-sha256` by default and `curve25519-sha256`
  when the server is limited to it, on authenticated connections with a pinned host key (fixture).
- The backend base image (Python 3.12, OpenSSL 3.5.9) and the frontend (Node, OpenSSL 3.5.9) link libraries that
  support ML-KEM. Python 3.12 cannot report a negotiated group itself; the collector's passive observer
  (`--observe-container`, step 04c) reads it from the connection instead.
- Workload storage tools in the pinned staging images (step 04d feasibility;
  `tests/shell/test_workload_cli_transport_observed.bats`): `gcloud storage` and `curl` in `google/cloud-sdk:594.0.1-slim`
  and `aws s3` in `amazon/aws-cli:2.42.5` offer `X25519MLKEM768` and `X25519` and negotiate `X25519MLKEM768` with a
  hybrid-preferring stand-in, `secp256r1` after a HelloRetryRequest with a classical-only one.
- Cloud SDK clients from the built backend image (step 04a feasibility; `tests/shell/test_cloud_sdk_transport_observed.bats`):
  boto3 (S3), google-cloud-storage and the gRPC Secret Manager client (grpcio 1.85.1, its own BoringSSL) each
  negotiate `X25519MLKEM768` with a hybrid-preferring stand-in and `secp256r1` after a HelloRetryRequest with a
  classical-only one. No client change was needed for the hybrid offer.
- Outbound integration clients from the built backend image (step 04f; `tests/shell/test_outbound_client_offer.bats`):
  the TLS context webhook delivery and URL fetch build (`httpx.create_ssl_context`) and httpx's default client offer
  `X25519MLKEM768` and `X25519` key shares and negotiate `X25519MLKEM768` with a hybrid-preferring stand-in. External
  providers (LLM, literature, GitHub, PostHog, Slack, webhook subscribers, user URLs, mail servers) were not
  contacted; what each negotiates is theirs and stays unknown until observed.
- Terraform from the built backend image (step 04e; `tests/shell/test_terraform_transport_observed.bats`), each
  binary observed on its own connection: Terraform core 1.17.2 (Go 1.26) negotiates `X25519MLKEM768` with a
  hybrid-preferring http state backend and `secp256r1` after a HelloRetryRequest with a classical-only one. The
  pinned providers, hashicorp/google 5.45.2 (Go 1.21) and hashicorp/aws 5.100.0 (Go 1.23 with `tlskyber=0`), offer
  only classical groups and negotiate `X25519` even with a hybrid-preferring API endpoint.
- Browser direct storage (step 04b; `tests/shell/test_browser_tls_observer_chrome.bats`): headless Google Chrome 158
  doing a CORS PUT and GET straight to a store stand-in (Python OpenSSL, not Cloud Storage or S3) negotiates
  `X25519MLKEM768` with a hybrid-preferring store and `P-256` with a classical-only one, per request, bytes intact.
- Kubernetes API clients from the built backend image (step 04c; `tests/shell/test_cluster_transport_observed.bats`):
  REST (urllib3), pod exec (websocket-client), gateway pod-proxy HTTP (httpx) and WebSocket (websockets), each
  observed on its own connection, negotiate `X25519MLKEM768` with a hybrid-preferring API server stand-in (Python
  OpenSSL, not Go) and `secp256r1` after a HelloRetryRequest with a classical-only one. A certificate from another
  authority or for another name is refused by every transport.
- SSH from the built backend image (step 03; `tests/shell/test_ssh_backend_transport.bats`): AsyncSSH 2.24.2 with
  cryptography 50.0.2 is ML-KEM capable through pyca (no SNTRUP). Against OpenSSH 10.0 it negotiates
  `mlkem768x25519-sha256`, including after a rekey; a curve25519-only server is classical; an SNTRUP-only server is
  refused. An Ubuntu 26.04 stand-in that ran the product's Work Node startup script negotiates ML-KEM and keeps the
  applied login policy, liveness report and Stop-time save; a 22.04 stand-in negotiates `curve25519-sha256` and keeps
  the same behavior.
- Git over SSH (`tests/shell/test_git_ssh_clients.bats`): the pinned `alpine/git` client (OpenSSH 10.6p2) and a 26.04
  Work Node negotiate ML-KEM with an OpenSSH 10.0 Git server; a 22.04 Work Node negotiates `curve25519-sha256` even
  though the server offers SNTRUP (OpenSSH 8.9 prefers curve25519). Strict host verification refuses a wrong key.
- Administrator SSH (`tests/shell/test_ssh_admin_host.bats`): an Ubuntu 26.04 host with the installer's policy
  negotiates ML-KEM with OpenSSH 10.0+ clients using OpenSSH's own defaults (macOS OpenSSH 10.2p1 with `-F /dev/null`,
  Ubuntu 26.04), SNTRUP with Ubuntu 24.04, and `curve25519-sha256` with Ubuntu 22.04 clients. Measured live (GCP and
  AWS Installations): a Mac with its default configuration negotiates `ecdh-sha2-nistp256`, because macOS
  `/etc/ssh/crypto.conf` puts it first; [SSH key exchange](ssh-key-exchange.md) gives the client setting.

## Ingress and internal hops

| ID | Path (initiator to peer) | Data | Owner | Mechanism today | Trust boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- | --- |
| TLS-01 | Browser to nginx `:443` (application, API) | All application data, session JWTs | `docker/nginx.conf` | TLS 1.2/1.3, groups library default; server certificate below (SIG-01) | Public internet to the VM | live (GCP and AWS, Dec 8-9 2026, local builds and published `v2026.12.17`): hybrid preferred, classical clients retained, renewal states hybrid; fixture: hybrid preferred, classical retained | Library defaults prefer hybrid (no explicit group setting). Step 05 S7: published-image upgrade through the updater and a fresh install with no compensating restart |
| TLS-02 | Browser to nginx `:8443` (notebook gateway origin) | Notebook sessions, cookies | `docker/nginx.conf` | Same as TLS-01 | Public internet to the VM | live (GCP and AWS, Dec 8-9 2026): as TLS-01, Jupyter WebSocket and reconnect, ticket and origin refusals | As TLS-01; S2/S3 observe the notebook origin during real sessions |
| TLS-03 | Browser or ACME CA to nginx `:80` | Health check, ACME HTTP-01, redirect | `docker/nginx.conf` | Plaintext by design; everything else redirects to HTTPS | Public internet | source | Keep; documented limitation |
| TLS-04 | nginx to backend `:8000`, frontend `:3000`, notebook gateway `:8001` | All proxied traffic | `docker/docker-compose.yml` | Plaintext HTTP on the Compose network; shared edge token header | Inside the VM | source | Record as internal plaintext hop; ingress protection is not end-to-end |
| TLS-05 | Backend, gateway and backend-init to PostgreSQL `db:5432` | Entire database | `backend/app/database.py`, Compose | No TLS configured; password authentication | Inside the VM (port not published) | source | Internal plaintext hop; no change planned in this tranche |
| TLS-06 | certbot (pinned container) to Let's Encrypt ACME | Certificate issuance | `installer/tls.sh` | HTTPS, certbot library defaults; certificate key type is certbot's default | Public internet | workflow (live, Dec 8-9 2026): IP certificates issued and renewed through the update agent; the ACME connection's group not observed | Observe certbot's connection with `--observe-container` during an S7 renewal |
| TLS-07 | Notebook gateway to Kubernetes API `pods/<pod>:<port>/proxy`, then API server to pod | Notebook traffic, Jupyter token header | `backend/app/notebook_gateway/transport.py` | HTTPS (httpx) and WSS (websockets) to the API server with the cluster CA (Python OpenSSL 3.5.10, library default groups, X25519MLKEM768 offered first); API server to pod is plain HTTP by Kubernetes semantics | VM to managed control plane; control plane to pod network | live (one GCP/GKE and one AWS/EKS Installation, gateway image built from `b569a0fa`, Dec 10-11 2026): opening a Jupyter session and running a cell over the kernel WebSocket, 113 (GKE) and 112 (EKS) gateway connections to the API server, all X25519MLKEM768, client offered X25519MLKEM768 then X25519, no retry; fixture: secp256r1 after a retry with a classical-only stand-in; wrong CA or name refused | Keep. Measured on one Installation per cloud; RStudio sessions not measured live. API-server-to-pod plaintext stays a documented limitation |

## Storage, cloud and workload clients

| ID | Path | Data | Owner | Mechanism today | Trust boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- | --- |
| TLS-08 | Browser direct to GCS / S3 with signed URLs | Research data uploads and downloads | `backend/app/adapters/storage/` | Browser TLS to the provider (Chrome offers X25519MLKEM768); URL signed by SIG-02 / SYM-04 | Public internet to provider | live (Chrome 158 from one workstation, `browser_tls_observer.py` at `b5dd5cd2`, Dec 11 2026): 1 MiB upload and signed-link download, bytes intact; Cloud Storage (GCS session upload, h2) and S3 (multipart, virtual-hosted bucket, http/1.1) preflight, upload and download all X25519MLKEM768 over TLS 1.3, none served from cache; fixture: P-256 with a classical store; a refused certificate is never reported protected; cached responses are reported `cached`, never as a negotiation | Keep. One Chrome, one network path per cloud; Safari/Firefox group unknown; large (multi-part, multi-GB) transfers and other regions not measured |
| TLS-09 | Backend to GCS (google-cloud-storage, requests) and S3 (boto3) | Research data, metadata | `backend/app/adapters/storage/` | TLS via Python OpenSSL 3.5.10, library default groups (X25519MLKEM768 offered); OAuth bearer or SigV4 | VM to provider | fixture (serving image, observed): boto3 and google-cloud-storage negotiate X25519MLKEM768 with a hybrid-preferring stand-in, secp256r1 after a retry with a classical one; Cloud Storage / S3 live unmeasured | Observe real transfers on GCP and AWS during S1/S4 (live pending, step 04a carry-over); dec-aws 05 delivered no storage client or transport change (S3 keeps its own client and exact signing snapshot) |
| TLS-10 | Backend to GKE / EKS API (kubernetes client) | Workload control, bearer token | `backend/app/adapters/kubernetes/`, `cluster_auth/` | TLS with the cluster CA (Python OpenSSL 3.5.10, X25519MLKEM768 offered first); REST via urllib3, pod exec via websocket-client, raw Service reads (notebook and cellxgene LoadBalancer lookups) via httpx; OAuth access token (GKE) or presigned STS token (EKS) | VM to managed control plane | live (one GKE and one EKS Installation, backend image built from `b569a0fa`, Dec 10-11 2026): `cluster_transport_probe all --installation` REST and pod exec `ok`, each on its own connection, X25519MLKEM768, client offered X25519MLKEM768 then X25519; Service reads exercised by a cellxgene publish reaching `published` with its load-balancer address on both clouds; fixture: secp256r1 after a retry with a classical-only stand-in; wrong CA or name refused | Keep. Measured on one Installation per cloud |
| TLS-11 | Backend to cloud control-plane APIs (Secret Manager over gRPC with grpcio's bundled BoringSSL; Compute, IAM, Cloud Build, ECR, CodeBuild, EC2 and others over REST) | Infrastructure control, secrets | `backend/app/adapters/` | REST: Python OpenSSL defaults; gRPC: grpcio 1.85.1 BoringSSL defaults, X25519MLKEM768 offered | VM to provider | fixture (serving image, observed): the gRPC Secret Manager client negotiates X25519MLKEM768 with a hybrid-preferring stand-in and secp256r1 after a retry with a classical one; live unmeasured | Observe each distinct transport against the real provider (live pending, step 04a carry-over); dec-aws 05 kept the transports: AWS STS validation now uses the credentials provider's client (botocore's default urllib3/OpenSSL transport, verified TLS, bounded timeouts and retries only) |
| TLS-12 | Terraform core and its providers (Go, in the backend container) to cloud APIs and state buckets; Packer and its plugins (Go, in Cloud Build / CodeBuild) | Infrastructure state, cloud credentials | `backend/app/services/terraform_executor.py`, `backend/app/adapters/image_build/` | Go `crypto/tls` defaults per binary (`scripts/security/go_buildinfo.py`): terraform 1.17.2 Go 1.26.10, packer 1.16.3 Go 1.26.11, packer plugins Go 1.26.10 offer X25519MLKEM768; hashicorp/google 5.45.2 (Go 1.21.13) and hashicorp/aws 5.100.0 (Go 1.23.10, `tlskyber=0`) offer only classical groups | VM to provider; cloud builder to provider | live (one AWS Installation, Dec 11 2026): during compute teardown the hashicorp/aws 5.100.0 provider's 7 connections to `ec2.us-west-1.amazonaws.com` offered X25519 only and were retried to secp256r1 (classical_observed); build info on GCP and AWS images: terraform go1.26.10 hybrid_default, aws provider go1.23.10 classical_default, tls provider go1.26.10 hybrid_default; fixture (serving image): Terraform core X25519MLKEM768 to a hybrid-preferring state backend; google and aws providers X25519 with a hybrid-preferring API. Packer: build info only. Terraform core and the google provider not observed live | Providers cannot negotiate hybrid at their pinned versions (classical confirmed live for aws); both are the last of their major lines, so the fix is a provider major upgrade (owner decision, own release). Observe Terraform core to its state bucket and the google provider on a GCP run |
| TLS-13 | Workload storage clients: pipeline stage-in/save containers (`google/cloud-sdk` slim: `gcloud storage`, `curl`; `amazon/aws-cli`: `aws s3`), Nextflow with Fusion, notebook and Work Node gcsfuse mounts, Work Node `gcloud`/`aws` | Research data | `backend/app/adapters/storage/`, `compute/`, `work_nodes/` | TLS library defaults of each image: cloud-sdk slim (Debian 13, curl on OpenSSL 3.5.9, gcloud's bundled Python), aws-cli 2.42.5 (bundled Python 3.14); gcsfuse 4.0.0 is Go 1.27.4 (hybrid by default, build info); Nextflow runs on the JVM from an unpinned image | Cluster or Work Node to provider | fixture (pinned staging images, observed): `gcloud storage`, `curl` and `aws s3` negotiate X25519MLKEM768 with a hybrid-preferring stand-in and secp256r1 after a retry with a classical one. Nextflow/Fusion, gcsfuse and Work Node CLIs: not observed. Live unmeasured | S4 observes a Pipeline Run's stage-in, task and save clients and S5 a Work Node's save once dec-aws 05/08/11 and step 04d deliver (pending); Nextflow's JVM TLS is unknown until observed; custom workload images need explicit support limits |
| TLS-14 | Metadata servers (GCE metadata, EC2 IMDSv2) | Instance credentials, identity tokens | Provider | Plain HTTP on the link-local address by provider design | Inside the instance | source | Not applicable to transport migration |

## Outbound integrations

| ID | Path | Data | Owner | Mechanism today | Trust boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- | --- |
| TLS-15 | Backend to webhook subscribers | Event payloads (sensitivity: organization data, per subscription) | `backend/app/services/webhook_transport.py` | HTTPS only, verified, DNS-pinned to the authorized address, one bounded attempt; body signed with SYM-03 | VM to subscriber (owner: the subscriber) | client offers X25519MLKEM768 (fixture: serving-image httpx, `tests/shell/test_outbound_client_offer.bats`); peer negotiation unknown per subscriber | Keep. Subscriber TLS is the subscriber's; operators can observe a delivery with `--observe-container` to that host. Not certified by bioAF |
| TLS-16 | Backend to SMTP server | Notification and reset mail, SMTP credentials | `backend/app/services/email_service.py` and two other send sites | STARTTLS or implicit TLS with a verified default context (chain and host name checked before login, no plaintext fallback; released in `v2026.12.26`); explicit `none` mode is plaintext by administrator choice | VM to mail server (owner: the operator's mail provider) | live (backend image built from `b569a0fa`, Dec 10-11 2026): test email sent through smtp.gmail.com:465 on the GCP Installation; on AWS, smtp.office365.com:587 STARTTLS verified then refused the dummy login, and connecting to Gmail by IP address (wrong name) on 587 and 465 was refused with the certificate message before credentials were sent; fixture: trusted, untrusted, wrong-name and STARTTLS-missing cases at all three send sites; mail server group not measured | F-01 fix released in `v2026.12.26` (validated live on pre-release builds; closing it on that evidence is the owner's decision). STARTTLS-missing live case not exercised (fixture only); observe the mail server's group with `--observe-container` during a test email |
| TLS-17 | Backend to LLM providers (Anthropic, OpenAI, Google) | Prompts, scientific text, API keys (high) | `backend/app/services/llm_provider_clients/` | HTTPS via httpx, verified; API key in a header (Google: query parameter, so it is part of the request line inside TLS) | VM to provider (owners: Anthropic, OpenAI, Google) | client offers X25519MLKEM768 (fixture: serving-image httpx, `tests/shell/test_outbound_client_offer.bats`); provider negotiation unknown (not contacted) | Observe each configured provider once on a designated Installation (live pending). Provider support is the provider's; record what is observed, do not infer from announcements |
| TLS-18 | Backend to literature sources (OpenAlex, PubMed, Semantic Scholar, Europe PMC, bioRxiv, ENA, GEO) | Queries, optional API keys (low to medium) | `backend/app/services/literature/` | HTTPS via httpx, verified | VM to provider (owners: each source) | client offers X25519MLKEM768 (fixture: serving-image httpx, `tests/shell/test_outbound_client_offer.bats`); peer negotiation unknown | Observe on a designated Installation when literature validation runs (live pending); classical answers stay recorded as the source's limitation |
| TLS-19 | Backend to user URLs (reference data import, lab document fetch) | Downloaded datasets, optional user Authorization header (medium) | `backend/app/services/public_fetch.py`, `lab_document_upload_service.py` | HTTPS verified when https (plain http is permitted by import policy); DNS-pinned, public addresses only | VM to arbitrary peer (owner: whoever serves the URL) | client offers X25519MLKEM768 (fixture: serving-image httpx, `tests/shell/test_outbound_client_offer.bats`); arbitrary peers unknown by definition | Support limit: bioAF verifies and pins but cannot make an arbitrary server hybrid. Plain-http imports stay a documented policy choice |
| TLS-20 | Backend to GitHub (release check, GitOps with a personal access token, nf-core catalog) | Release metadata, repository writes with a PAT (high for GitOps) | `upgrade_service.py`, `gitops_service.py`, `nf_core_registry_service.py` | HTTPS via httpx, verified; PAT bearer for GitOps | VM to GitHub (owner: GitHub) | client offers X25519MLKEM768 (fixture: serving-image httpx, `tests/shell/test_outbound_client_offer.bats`); GitHub negotiation unknown (not contacted) | Observe a release check on a designated Installation (live pending) |
| TLS-21 | Backend to PostHog installation metrics | Anonymous install metrics (low) | `backend/app/services/install_metrics/` | HTTPS via httpx, verified | VM to PostHog (owner: PostHog) | client offers X25519MLKEM768 (fixture: serving-image httpx, `tests/shell/test_outbound_client_offer.bats`); PostHog negotiation unknown | Observe when metrics are enabled on a designated Installation (live pending) |
| TLS-22 | Backend to Slack (OAuth, messages) | Channel messages, bot token (medium) | `slack_oauth_service.py`, `notification_channels/slack_adapter.py` | HTTPS via httpx, verified; OAuth state signed with SYM-02; no inbound Slack requests are accepted | VM to Slack (owner: Slack) | client offers X25519MLKEM768 (fixture: serving-image httpx, `tests/shell/test_outbound_client_offer.bats`); Slack negotiation unknown | Observe a notification on an Installation with Slack configured (live pending) |
| TLS-23 | Python and R SDKs to the bioAF API | Research data, API keys | `sdk/python`, `sdk/r` | Client TLS defaults (requests, httr2/curl) to TLS-01 | User machine to VM | unmeasured | Step 05 support statement |
| TLS-24 | Backend networking self-check to its own name | A nonce only | `backend/app/api/networking.py` | HTTPS with verification off by design (reachability check, no credentials) | VM to itself | source | Keep; documented limitation |
| TLS-25 | Backend to Meilisearch `http://meilisearch:7700` | Search index | `backend/app/services/search_service.py` | Plain HTTP, no key; no Meilisearch service is defined in Compose | Would be internal | source | Disabled path: no action unless enabled |

## Host, update and software supply

| ID | Path | Data | Owner | Mechanism today | Trust boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- | --- |
| UPD-01 | Host `git fetch` / `checkout` of release tags from GitHub | bioAF source | `bioaf` | HTTPS (git, curl defaults); tags are signed in CI but not verified on the host (F-08) | VM to GitHub | source | Follow-on: release signing segment |
| UPD-02 | Docker pulls of bioAF images from ghcr.io by release tag; existence check only (F-08); third-party images digest-pinned | Application images | `bioaf`, `docker/docker-compose.yml` | Docker (Go) TLS defaults; digest pins for upstream images | VM to registries | source | Follow-on: image signature verification |
| UPD-03 | apt from Ubuntu and Docker repositories | Host packages | Installers, host maintenance | apt signatures; Docker key fetched over HTTPS without a fingerprint pin (F-09) | VM to mirrors | source | Follow-on |
| UPD-04 | Build inputs: HashiCorp releases (GPG, RSA-4096 key, pinned SHA-256), PGDG apt (pinned key fingerprint), hash-pinned Python and R packages; Miniforge and the Nextflow image are not pinned (F-10) | Build tooling | `docker/Dockerfile.backend`, `docker/image-inputs.json`, `environment_build_service.py` | Signatures and SHA-256 pins | Build to vendors | source | Follow-on |

## SSH

| ID | Path | Data | Owner | Mechanism today | Trust boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- | --- |
| SSH-01 | Administrator OpenSSH to the VM | Full host access | `installer/ssh_access.sh` | KEX library default (client and Ubuntu sshd, not configured by bioAF); Ed25519 administrator key; public key only | Laptop to VM | live (GCP and AWS 26.04 hosts, Dec 10 2026): Mac OpenSSH 10.2p1 with `-F /dev/null` ML-KEM, with macOS's default configuration `ecdh-sha2-nistp256`; fixture (26.04 host): ML-KEM from OpenSSH 10.0+ clients, SNTRUP from 9.0-9.9 clients such as 24.04, classical from 22.04 clients | Workstation clients older than OpenSSH 9.0, or a Mac's default configuration, stay classical: [SSH key exchange](ssh-key-exchange.md) gives the client setting |
| SSH-02 | Recovery probe through IAP (GCP) or EC2 Instance Connect (AWS) | Host access | `installer/ssh_access.sh` | Throwaway Ed25519 key; host keys checked | Laptop to VM via provider | workflow (live): GCP IAP probe and EC2 Instance Connect check succeeded (Dec 7 and 10, 2026); key exchange not observed | Observe the probe's key exchange on the next disposable install (S7) |
| SSH-03 | Installer bootstrap SSH (GCP `gcloud` RSA-4096 key; AWS provider-generated key pair) | Host access | `install-gcp.sh`, `install-aws.sh` | KEX library default; AWS first contact is trust-on-first-use (F-06) | Laptop to VM | workflow (live): installs succeeded on GCP and AWS (Dec 7-10, 2026); key exchange not recorded | Record the bootstrap connection's key exchange on the next disposable install (S7); F-06 tracked separately |
| SSH-04 | Backend (AsyncSSH) to Work Node `bioaf-sync` | Stop-time save, liveness | `backend/app/adapters/work_nodes/node_ssh.py` | KEX AsyncSSH default (pyca ML-KEM first); per-launch Ed25519 client and host keys, host key pinned | VM to Work Node | live (GCP and AWS, Dec 10 2026, local builds): 26.04 nodes `mlkem768x25519-sha256` with the host key verified, an existing 22.04 node `curve25519-sha256`; fixture: ML-KEM to 26.04 images, classical to 22.04 images, rekey stays ML-KEM | New Work Node images use Ubuntu 26.04; existing 22.04 images stay classical until the environment is rebuilt (by design). S5 repeats on the published images with rekey |
| SSH-05 | User to Work Node and RStudio, and Git from them, with the user's bioAF key | User sessions, repositories | `session_credential_service.py`, `work_nodes/`, `notebooks/` | RSA-4096 user key (private key stored encrypted, SYM-01, and placed on nodes and pods); Work Node sshd policy publickey plus password | User / node to Git host | live (Dec 10 2026): a Mac with the user's key to 26.04 nodes `mlkem768x25519-sha256`, to a 22.04 node `sntrup761x25519-sha512@openssh.com` | Key-type migration is follow-on S2 ([crypto-followups.md](crypto-followups.md)) |
| SSH-06 | Git over SSH from Work Nodes, RStudio and custom pipelines | Source code | `backend/app/platform/git_trust.py` | Strict host-key checking against shipped and operator-approved keys; pipeline and autocommit client is the pinned `alpine/git` (OpenSSH 10.6p2); Work Node clones from a custom host without an approved key skip host verification (F-05) | Node / pod to Git host | fixture: ML-KEM from `alpine/git` and 26.04 Work Nodes, classical from 22.04 Work Nodes; notebook image (scipy-notebook 2026-11-30, OpenSSH 10.2p1): an RStudio session user's clone negotiates ML-KEM with strict checking (fixture); the RStudio startup clone and autocommit sidecar do not authenticate and RStudio does not start (pre-existing, issue #250); live (Dec 10 2026, GitHub host key verified): `alpine/git`, 26.04 nodes and AWS Jupyter/RStudio pods `mlkem768x25519-sha256`, a 22.04 node `curve25519-sha256` | Git server capability is the server owner's; F-05 tracked separately |

## Browser maintenance and recovery (released as groundwork; not deployed)

These paths are in source only. The portal, coordinator and enrollment services are not published, so deployed
identities, runtimes and negotiation are unknown. They depend on step 00's remaining publication and
acceptance; this ledger records the design and will take live evidence when step 00 delivers it.

| ID | Path | Data | Owner | Mechanism (designed) | Trust boundary | Evidence | Next action |
| --- | --- | --- | --- | --- | --- | --- | --- |
| MNT-01 | Host maintenance agent to portal (Cloud Run / API Gateway) | Maintenance commands and status | `scripts/host_maintenance_agent.py`, `maintenance/` | HTTPS from host Python (host OpenSSL); every request signed with the agent's Ed25519 key | VM to provider front end | source | After step 00 publication: live observation |
| MNT-02 | Portal to agent commands | Fixed maintenance steps | `maintenance/bioaf_maintenance/portal.py` | Ed25519 signatures, portal key pinned by the agent on first enrollment | Provider to VM | source | Follow-on signatures |
| MNT-03 | Instance identity at agent registration | Enrollment binding | `maintenance/bioaf_maintenance/identity.py` | GCE identity token (RS256, Google keys) or EC2 instance identity signature (RSA, AWS regional certificate) | Provider | source | Step 00 packaging; follow-on signatures |
| MNT-04 | Recovery bundle upload to GCS / S3 | Encrypted host secrets | Agent, portal | HTTPS; V4 signed URL (signBlob) or SigV4 presigned URL | VM to provider | source | After step 00 publication |
| MNT-05 | Recovery bundle encryption | `docker/.env` keyring, TLS and SSH host keys | `installer/host_maintenance_steps.sh` | AES-256-CTR with HMAC-SHA256; both keys wrapped with RSA-OAEP-SHA256 to an RSA-3072 key (record-now-decrypt-later exposure through the RSA wrap) | Stored in the recovery bucket | source | Follow-on: post-quantum key wrapping |
| MNT-06 | Recovery key | Bundle keys | Cloud KMS / AWS KMS | RSA-3072 OAEP-SHA256 in KMS (GCP software protection) | Customer cloud account | source | Follow-on |
| MNT-07 | Administrator sign-in to the portal | Maintenance authority | `maintenance/bioaf_maintenance/hosting.py`, CloudFormation template | GCP: IAP (assertion ES256) plus admin list; AWS: Cognito with TOTP, JWT authorizer | Browser to provider | source | After step 00 publication |
| MNT-08 | Enrollment (GCP OAuth enrollment service; AWS CloudFormation) | Delegated administrator consent | `maintenance/bioaf_maintenance/enrollment/`, CloudFormation template | OAuth 2.0 with PKCE, HMAC-SHA256 state and cookie; AWS console | Browser to provider | source | After step 00 publication |
| MNT-09 | Coordinator and scheduled cleanup calls | Maintenance orchestration | `maintenance/deploy/` | Google-signed OIDC tokens; AWS IAM (SigV4) | Inside the provider | source | Provider-managed |
| MNT-10 | Portal state and signing-key storage | Operation state, portal signing key | `maintenance/` | Provider default encryption (no customer-managed key) | Customer cloud account | source | Follow-on |

## Public-key authentication and signatures

| ID | Use | Owner | Mechanism today | Evidence | Next action |
| --- | --- | --- | --- | --- | --- |
| SIG-01 | Server certificate on TLS-01/02: Let's Encrypt IP or DNS certificate (certbot default key type), an organization's uploaded certificate (any key type), or the installer's self-signed RSA-2048 fallback | `installer/tls.sh`, `install.sh` | Classical (RSA or ECDSA); forgery exposure only | live (Dec 8-9 2026): Let's Encrypt DNS certificate `rsa_pss_rsae_sha256` (GCP), Let's Encrypt IP certificates `ecdsa_secp256r1_sha256` (GCP and AWS), an organization-CA certificate verified against its CA | Follow-on S3 certificate migration ([crypto-followups.md](crypto-followups.md)) |
| SIG-02 | GCS V4 signed URLs | `backend/app/adapters/storage/gcs.py` | RSA-SHA256 by a service account key or IAM signBlob | source | Follow-on (provider) |
| SIG-03 | Service account key JSON (when configured) | `backend/app/adapters/credentials/` | RS256 JWT assertion; key stored encrypted (SYM-01) | source | Follow-on (provider) |
| SIG-04 | GKE / EKS cluster certificates; EKS OIDC provider thumbprint | Terraform | Provider certificates; the thumbprint is a SHA-1 certificate fingerprint used as an identifier, not a signature | source | Provider-managed |

## Symmetric protection and hashing (kept)

| ID | Use | Owner | Mechanism | Note |
| --- | --- | --- | --- | --- |
| SYM-01 | Encrypted database columns (SSH private keys, provider and integration secrets, upload session handles) | `backend/app/platform/encryption_service.py` | Fernet (AES-128-CBC with HMAC-SHA256), MultiFernet key rotation | Kept; an AES-256-GCM migration is separate follow-on work |
| SYM-02 | Session, invite, content, setup and notebook-cookie tokens; Slack OAuth state | `backend/app/services/auth_service.py`, `notebook_access_grant.py` | JWT HS256 with one installation secret | Kept |
| SYM-03 | Webhook payload signatures | `backend/app/services/webhook_service.py` | HMAC-SHA256 with a per-subscription secret | Kept |
| SYM-04 | AWS SigV4 (S3, presigned URLs, EKS tokens) | Provider SDKs | HMAC-SHA256 chain | Kept |
| SYM-05 | Bucket encryption at rest | Terraform | S3 SSE-S3 (AES-256); GCS Google-managed | Kept |
| SYM-06 | Backups (`pg_dump` to the backup bucket) | `backend/app/services/backup_service.py` | No client-side encryption; encrypted columns stay Fernet ciphertext; SHA-256 integrity marker | Bucket encryption only |
| SYM-07 | Notebook access tickets; edge token | `notebook_access_grant.py`, nginx | Random 256-bit tickets stored as SHA-256, single use; shared random edge token | Kept |
| HASH-01 | Passwords, API keys, setup codes | `auth_service.py`, `api_key_service.py` | bcrypt, 12 rounds | Kept |
| HASH-02 | Password reset codes and links | `auth_service.py` | Six-digit code stored as SHA-256; reset link token stored as issued (F-07) | Tracked separately |
| HASH-03 | Integrity pins (image digests, downloads, backups, evidence) | Various | SHA-256 | Kept |

## Coverage state

Reconciled 2026-12-10. One state per row: `measured` (dated live evidence for that path; see the row for its scope),
`pending prerequisite` (the named owner and next action must happen first), `provider-limited` (the peer decides; bioAF
records what it observes), `failed`, `documented limitation` (plaintext or out of scope by design) or `kept`
(symmetric protection that needs no migration). Measured rows were measured on locally built images; the step-05
acceptance cases ([crypto-acceptance.md](crypto-acceptance.md)) repeat them on published images. Transport coverage is
incomplete while any required managed path is pending, and it is never complete post-quantum security.

| ID | State | Owner | Evidence | Next action |
| --- | --- | --- | --- | --- |
| TLS-01 | measured | Brent Mills | live 2026-12-08/09 (GCP, AWS; local builds and published `v2026.12.17`) | S7 on published images through the updater; step-02 fresh-install proof (first boot, never-restarted gateway) |
| TLS-02 | measured | Brent Mills | live 2026-12-08/09 (GCP, AWS) | S2/S3 observe the notebook origin in real sessions on published images; the browser's kernel WebSocket stays pending until a validated WebSocket observation route exists (the browser observer records none) |
| TLS-03 | documented limitation | Brent Mills | source; ACME HTTP-01 used live 2026-12-08 | Keep: plaintext health, ACME and redirect only |
| TLS-04 | documented limitation | Brent Mills | source | Keep; stated as an internal plaintext hop in the support statement |
| TLS-05 | documented limitation | Brent Mills | source | Keep; database port not published |
| TLS-06 | pending prerequisite | Brent Mills | workflow 2026-12-08/09; group not observed | Observe certbot during an S7 renewal |
| TLS-07 | measured | Brent Mills | live 2026-12-10/11 (GKE, EKS; local builds `b569a0fa`, `513463aa`) | S2/S3 on published images; RStudio sessions under the observer |
| TLS-08 | provider-limited | Brent Mills (provider: Google, AWS) | live 2026-12-11 (Chrome 158, hybrid on both stores) | S1 16 MiB multipart and interruption; Safari/Firefox group unknown |
| TLS-09 | pending prerequisite | Brent Mills | fixture (serving image) | S1/S4 live observation (dec-aws 05: no client change) |
| TLS-10 | measured | Brent Mills | live 2026-12-10/11 (GKE, EKS) | S6 on GCP; AWS after dec-aws 10 |
| TLS-11 | pending prerequisite | Brent Mills | fixture (serving image) | Observe each control-plane transport live (dec-aws 05: transports unchanged) |
| TLS-12 | provider-limited | Brent Mills (Terraform/provider owner) | live 2026-12-11 (AWS provider `classical_observed`) | Follow-on T1: provider major upgrade in its own release |
| TLS-13 | pending prerequisite | Brent Mills | fixture (pinned staging images) | S4/S5 after dec-aws 05/08/11 and step 04d |
| TLS-14 | documented limitation | Provider | source | Not applicable to transport migration |
| TLS-15 | provider-limited | Brent Mills (subscriber owns its TLS) | fixture (client offers hybrid) | Observe a delivery to a named subscriber on request |
| TLS-16 | provider-limited | Brent Mills (mail provider owns its TLS) | live 2026-12-10/11 (trust verified, group not measured) | Observe the group during a test email; owner decides F-01 closure |
| TLS-17 | provider-limited | Brent Mills (LLM providers) | fixture (client offers hybrid) | Observe each configured provider once on a designated Installation |
| TLS-18 | provider-limited | Brent Mills (literature sources) | fixture (client offers hybrid) | Observe during literature validation on a designated Installation |
| TLS-19 | provider-limited | Brent Mills | fixture (client offers hybrid) | Support limit: arbitrary peers; plain-http imports stay a policy choice |
| TLS-20 | provider-limited | Brent Mills (GitHub) | fixture (client offers hybrid) | Observe a release check on a designated Installation |
| TLS-21 | provider-limited | Brent Mills (PostHog) | fixture (client offers hybrid) | Observe when metrics are enabled on a designated Installation |
| TLS-22 | provider-limited | Brent Mills (Slack) | fixture (client offers hybrid) | Observe a notification on an Installation with Slack configured |
| TLS-23 | pending prerequisite | Brent Mills | unmeasured | Measure the Python and R SDK clients' offers against TLS-01 |
| TLS-24 | documented limitation | Brent Mills | source | Keep: reachability check without credentials |
| TLS-25 | documented limitation | Brent Mills | source | Disabled path: no action unless enabled |
| UPD-01 | pending prerequisite | Brent Mills | source; S7 local adapter proof uses a verified bundle instead | Follow-on S1 release verification; S7 public-delivery case after a release |
| UPD-02 | pending prerequisite | Brent Mills | source; release fixture verification records published digests | Follow-on S1 image signature verification; S7 public-delivery case |
| UPD-03 | pending prerequisite | Brent Mills | source | Follow-on (F-09) |
| UPD-04 | pending prerequisite | Brent Mills | source | Follow-on (F-10) |
| SSH-01 | measured | Brent Mills | live 2026-12-10 (GCP, AWS 26.04 hosts) | Operator client guidance; S7 records it on the published release |
| SSH-02 | pending prerequisite | Brent Mills | workflow 2026-12-07/10; key exchange not observed | Observe on the next disposable install (S7) |
| SSH-03 | pending prerequisite | Brent Mills | workflow 2026-12-07/10; key exchange not recorded | Record on the next disposable install (S7); F-06 separately |
| SSH-04 | measured | Brent Mills | live 2026-12-10 (GCP, AWS; 22.04 nodes classical by design) | S5 on published images with rekey; step-03 AWS legacy role and route proofs |
| SSH-05 | measured | Brent Mills | live 2026-12-10 (GCP, AWS) | Follow-on S2 user key type |
| SSH-06 | measured | Brent Mills | live 2026-12-10 (GCP, AWS) | Issue #250 (RStudio startup clone and autocommit); F-05 separately |
| MNT-01 | pending prerequisite | Brent Mills | source (step 00 unpublished) | After step 00 publication: live observation |
| MNT-02 | pending prerequisite | Brent Mills | source | Follow-on S1 maintenance command authentication |
| MNT-03 | pending prerequisite | Brent Mills | source | Step 00 packaging; follow-on S3 |
| MNT-04 | pending prerequisite | Brent Mills | source | After step 00 publication |
| MNT-05 | pending prerequisite | Brent Mills | live 2026-12-07 decrypt with a test key (not KMS) | Follow-on K1 key wrapping; KMS restore after step 00 publication |
| MNT-06 | pending prerequisite | Brent Mills | source | Follow-on K1 |
| MNT-07 | pending prerequisite | Brent Mills | source | After step 00 publication |
| MNT-08 | pending prerequisite | Brent Mills | source | After step 00 publication |
| MNT-09 | provider-limited | Provider | source | Provider-managed |
| MNT-10 | pending prerequisite | Brent Mills | source | Follow-on |
| SIG-01 | measured | Brent Mills | live 2026-12-08/09 (leaf key types recorded) | Follow-on S3 certificate migration |
| SIG-02 | pending prerequisite | Brent Mills (Google) | source | Follow-on S3 (provider signing support) |
| SIG-03 | pending prerequisite | Brent Mills (Google) | source | Follow-on S3 |
| SIG-04 | provider-limited | Provider | source | Provider-managed |
| SYM-01 | kept | Brent Mills | source | Kept; optional AES-256-GCM work is separately scoped |
| SYM-02 | kept | Brent Mills | source | Keep |
| SYM-03 | kept | Brent Mills | source | Keep |
| SYM-04 | kept | Brent Mills | source | Keep |
| SYM-05 | kept | Brent Mills | source | Keep |
| SYM-06 | kept | Brent Mills | source | Keep |
| SYM-07 | kept | Brent Mills | source | Keep |
| HASH-01 | kept | Brent Mills | source | Keep |
| HASH-02 | kept | Brent Mills | source | F-07 tracked separately |
| HASH-03 | kept | Brent Mills | source | Keep |
