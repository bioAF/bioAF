# Transport acceptance and what bioAF protects

How to verify, after each release, which bioAF connections negotiate hybrid post-quantum key exchange, how to find a
connection that has become classical, how to rehearse an update and its recovery, and exactly what bioAF does and
does not protect. Per-path state, owners and next actions are in the single ledger,
[crypto-inventory.md](crypto-inventory.md#coverage-state); this page links to it instead of keeping its own status.
Collection tools: [crypto-diagnostics.md](crypto-diagnostics.md). SSH specifics: [ssh-key-exchange.md](ssh-key-exchange.md).
Ordered follow-on work: [crypto-followups.md](crypto-followups.md).

## What bioAF protects (support statement)

- **Key exchange.** The application (`:443`) and notebook (`:8443`) listeners prefer the standardized hybrid group
  `X25519MLKEM768` on TLS 1.3 and keep classical TLS 1.3 and TLS 1.2 clients working; a classical client gets a
  classical connection. bioAF's own outbound clients (backend Python, the notebook gateway, Kubernetes clients, cloud
  SDKs, workload storage tools, Terraform core, Packer) offer the hybrid group first. Managed SSH (administrator access
  to Ubuntu 26.04 hosts, the backend to Work Nodes, users and Git from 26.04 Work Nodes) prefers
  `mlkem768x25519-sha256`. Each path's measured state is in the ledger.
- **What a peer decides.** Cloud provider APIs and storage, mail servers, LLM and literature providers, GitHub,
  webhook subscribers, user-supplied URLs and custom images choose their own groups. bioAF records what it observes
  and does not certify them. The pinned Terraform Google and AWS providers cannot negotiate hybrid groups (follow-on
  T1).
- **Classical by design or by age.** Ubuntu 22.04 Work Nodes and hosts, OpenSSH clients older than 9.0, a Mac with its
  default SSH configuration, and TLS 1.2 clients stay classical until upgraded.
- **Symmetric encryption** (AES-GCM and ChaCha20-Poly1305 inside these connections, Fernet for stored secrets, bucket
  encryption, HMAC and password hashes) is kept; it needs no post-quantum replacement at these sizes.
- **Signatures are classical.** Certificates, SSH host and user keys, cloud identities, signed URLs, release and image
  provenance and maintenance commands use RSA, ECDSA or Ed25519. A hybrid key exchange does not make them
  post-quantum.
- **Plaintext hops inside the VM** (nginx to the application containers, the database connection, the Kubernetes API
  server to a pod) are not encrypted by bioAF. Ingress protection is not end-to-end encryption of every hop.
- **This is not complete post-quantum security**, and partial coverage must never be described as fully post-quantum
  authentication or encryption.

Recovery implications: restoring an earlier release or image can restore an earlier runtime whose groups differ.
Service and data come first; record the protection change in the ledger rather than treating recovery as acceptance.
Reverting this verification tooling changes no transport policy.

## Evidence classes

`source` (read from code), `capability` (a library supports it), `fixture` (a real handshake against a local peer from
the same image a release ships), `live` (observed on a designated Installation). A fixture pass is regression evidence
for those images, never live acceptance; a live observation describes that client, route and date only. Evidence for
one image identity does not certify a rebuilt image.

## Repeatable checks in CI and at release

| Where | When | What runs |
| --- | --- | --- |
| Pull request: Transport Fixtures (`crypto-fixtures-1`, `crypto-fixtures-2`) | The change classifier selects them when a transport input changes (nginx, Compose, Dockerfiles, image inputs, installers, the updater and maintenance delivery, dependency declarations, diagnostics, fixtures, cloud, cluster, SSH, notebook and Work Node adapters, outbound client owners, Terraform, workflows), for any API, service or SDK code or other unmapped path, an empty diff or the `ci:full` label | Every Docker transport fixture suite in [`tests/shell/suites.json`](../../tests/shell/suites.json), after a ten-minute bounded prefetch of the digest-pinned fixture images |
| Pull request: Shell Tests | Every full-mode pull request | The remaining (network-free or stubbed) Bats suites |
| Pull request: Build Backend Image | Backend, image or image-input changes | The image just built must load an ML-KEM capable AsyncSSH (`ssh_transport_probe capability`) |
| Release: Verify Published Transport | Every release that publishes images, with no path selection | The complete fixture matrix against the backend image the release just published, by digest |
| Release: Record Transport Verification | After publication and verification, whatever they did | The release body's managed block and, when unverified, one issue per tag |

The merge gate accepts a skipped Transport Fixtures job only from a successful classification that left it out; a
skipped run carries no fixture evidence. A missing Docker, Chrome or native capability, an exhausted image download or
an incomplete capture fails the job as an infrastructure or incomplete failure. One retry is allowed for an identified
registry transport failure; a failed negotiation, trust check or data digest is never retried into a pass.

Regression triggers: any change in the selected paths above, every Dependabot update of an image, lock or action, and
every release. A pull request whose fixtures show a hybrid path becoming classical fails; the change, not the test,
needs fixing.

### Reading a release's verification status

The release notes carry a block headed **Transport fixture verification**:

- `pending`: publication or verification has not finished, or a newer run is recording.
- `passed`: publication, the verification job and both shards succeeded, each shard's result file naming this run,
  attempt and the backend digest it tested (a result from another attempt reads as stale, never success). The shards exercise the published backend image (serving process
  and notebook gateway) and the digest-pinned nginx; all four published digests are listed so a rebuilt image is
  visible.
- `unverified`: anything else, with the reason. An issue titled "Transport fixture verification unverified for
  `<tag>`" holds the failed stage, the run, the digests and the history; it closes when the same release later passes.

A pass is fixture verification of the published images, not live acceptance on an Installation.

## Live acceptance (S1-S7)

Live acceptance runs only when the owner asks, against named targets, within a recorded budget. It never runs
automatically, on a schedule or against arbitrary production targets. The cases are defined once in
[`scenarios.json`](../../tests/integration/fixtures/crypto-acceptance/scenarios.json):

| Case | Workflow | Ledger rows |
| --- | --- | --- |
| S1 research transfer | 1 MiB and 16 MiB fixtures up and down through browser grants (GCS resumable, S3 multipart with two or more parts), SHA-256 compared; grant, CORS, expiry, interruption | TLS-01, TLS-08 |
| S2 Jupyter | `print(6*7)`, save `42`, reconnect and reopen; authorization and origin refusals | TLS-01, TLS-02, TLS-07 |
| S3 RStudio | `sum(1:6)`, save `21`, reconnect and reopen; Git startup clone and push (pending issue #250) | TLS-02, TLS-07, SSH-06 |
| S4 pipeline | The two-process Custom Pipeline in `pipeline/main.nf`; output equals `expected.json`'s `pipeline_output` (pending dec-aws 05/08/11 and step 04d) | TLS-09, TLS-13 |
| S5 Work Node and Git | `bioaf-scrna.yml` node, heartbeat, `s5_scanpy.py`, a clone at a recorded commit, Stop and compare the saved digest | SSH-04 to SSH-06, TLS-13 |
| S6 cellxgene | `make_h5ad.py` data, publish, view, unpublish, resources removed (AWS deferred until dec-aws 10) | TLS-10 |
| S7 release and recovery | Published baselines updated through their own updater to a private candidate; fresh install; renewal success, failure and recovery (AWS failed-teardown recovery deferred until dec-aws 14) | TLS-01, TLS-02, UPD-01, UPD-02, SIG-01 |

Inputs: `python3 -I tests/integration/fixtures/crypto-acceptance/generate.py --out <dir>` writes the transfer files and
expected outputs (their digests are in `expected.json`). The `.h5ad` and scanpy results depend on library versions:
record their digests per run.

### 1. Worksheet

Write a worksheet before anything is created. It names the approval (who, when and where it is recorded), the cleanup
owner, the budget (at most $75 per cloud, new work stopping at $60, each installation at most 24 hours from creation
through cleanup), any owning releases that have shipped, and each target with its provider, kind (`disposable` or
`blackbird`), frozen commit, frozen image identities and approved cases. Record each image as the ID the installation
runs (`docker inspect --format '{{.Image}}' <container>`), which is what the collector reports for each serving
container; keep the published or locally built digests beside it in `status.md`:

```json
{
  "schema": "bioaf-transport-acceptance-worksheet/1",
  "approved_by": "<owner>",
  "approved_at": "<UTC time>",
  "approval_reference": "<where the request and its scope are recorded>",
  "cleanup_owner": "<owner>",
  "budget": {"per_cloud_usd": 75, "stop_new_work_usd": 60, "installation_lifetime_hours": 24},
  "released_dependencies": [],
  "targets": [
    {"name": "gcp-1", "provider": "gcp", "kind": "disposable", "revision": "<40-hex commit>",
     "images": {"bioaf-backend": "sha256:<image ID>", "bioaf-frontend": "sha256:<image ID>"},
     "clients": {"notebook_gateway": "<gateway container>", "backend": "<backend container>"},
     "peers": {"application": "<host>:443", "notebook": "<host>:8443", "storage": "<host>:443",
               "cluster_api": "<host>:<port>", "git": "<host>:22", "work_node": "<host>:22",
               "work_node_host_key": "SHA256:<host key fingerprint>"},
     "cases": ["S1", "S2", "S3", "S5", "S6", "S7"]}
  ]
}
```

```bash
python3 scripts/security/transport_acceptance.py plan --worksheet worksheet.json
```

The plan refuses a worksheet outside the approved scope (a budget or lifetime above the ceiling, an unknown case or
provider, a target without a full commit and digests, a Blackbird case beyond S1-S3) and shows, per target and case,
what may run, what is deferred to a named owning release, and what is pending a named prerequisite. At most one
disposable application VM and one worker or Work Node per cloud are active at a time; check incurred cost before each
phase and stop new work at the stop amount, or when a cost query fails.

### 2. Run and record

Run each runnable case through the product's normal pages and APIs, observing its connections with the existing tools:
the passive observer (`crypto_diagnostics.py --observe-container`) for service and gateway connections, the browser
observer for storage transfers, `ssh_transport_probe work-node` for Work Nodes, and the probe clients for the listeners
(see [crypto-diagnostics.md](crypto-diagnostics.md)). Put every sanitized report in the results
directory's `reports/` folder and record one result file per target and case. Each observation names the report row it
came from:

```json
{
  "schema": "bioaf-transport-acceptance-result/1",
  "target": "gcp-1", "case": "S1", "revision": "<frozen commit>",
  "images": {"bioaf-backend": "sha256:<image ID>", "bioaf-frontend": "sha256:<image ID>"},
  "recorded_at": "<UTC time>",
  "assertions": {"download_digest": {"outcome": "passed", "detail": "sha256 matches expected.json"}},
  "observations": {
    "browser_to_application_443": {"status": "hybrid_observed", "trust": "verified", "group": "X25519MLKEM768",
                                   "evidence": {"report": "gcp-1-s1-collector.json", "row": 0}},
    "browser_to_storage_request_bound": {"status": "hybrid_observed", "trust": "verified",
                                         "group": "X25519MLKEM768",
                                         "evidence": {"report": "gcp-1-s1-browser.json", "request": 3}}
  },
  "reports": ["gcp-1-s1-collector.json"]
}
```

`peers` names, for every observation role the target's cases use (each observation's `peer` in `scenarios.json`), the
peer its evidence must show: `host:port`, or for the Work Node probe its host key fingerprint. `clients` names the container each passive capture must be of, for every
observation `client` role its cases use (for example `notebook_gateway` and `backend`). Run every passive or browser
capture with `--operation-ref <target>.<case>` (target names are letters, digits, `_` or `-`).

Evidence locators: a collector report (`crypto_diagnostics.py`) row by its index in `observations` (`row`), plus
`connection` for a passive observer row; a browser observer report by `request` index; an `ssh_transport_probe` report
by name alone. The evaluator reads the row itself: it takes the group or key exchange and trust from the report,
classifies the group with the collector's own lists (every exchange of an SSH connection, rekeys included, must be
hybrid), and fails the observation when the result's claim differs or the report labels a group inconsistently. The row must
be the required connection: the observation's protocol (TLS or SSH), one of its allowed sources (probe, passive
observer, browser observer or the Work Node SSH probe), the target's peer for its role and, for a capture, this
target and case's operation reference; a passive capture must be of the observation's client container and a
browser row of its allowed request types; one row is evidence for one observation only, and a rekey observation needs
more than one exchange. An observation marked `pending` in `scenarios.json` (today the S2 kernel WebSocket, which no
observer can yet record) keeps its case pending whatever was recorded for it. A partial collector report, a capture that is not `observed`, or a probe that reported an
error makes the observation incomplete.
Every report must be generated between the worksheet's approval and the result, and each result needs at least one
collector report taken on that installation (`--checkout`) that shows the frozen commit and every frozen image
running; otherwise the case is stale. Assertion outcomes are `passed`, `failed`, `infrastructure` or `incomplete`.
Never put signed URL queries, tokens, cookies, private keys or scientific content in a result or report: the evaluator
scans every file in `reports/` and refuses such evidence outright.

### 3. Clean up, then evaluate

Clean up each installation as soon as its cases finish: product teardown first, then provider cleanup within the
recorded scope, then a provider listing of what remains. Never sweep an account or project by name, and never touch
Blackbird or shared resources. Record one cleanup file per target:

```json
{"schema": "bioaf-transport-acceptance-cleanup/1", "target": "gcp-1", "outcome": "passed", "remaining": []}
```

```bash
python3 scripts/security/transport_acceptance.py evaluate --worksheet worksheet.json --results results/
```

Each case gets one outcome: `deferred`, `pending` (no result), `stale` (another commit or image), `failed` (an
assertion failed, a path bioAF controls was classical, or trust failed even with hybrid negotiation), `infrastructure`,
`incomplete` (an assertion or observation missing or unknown) or `passed`. An assertion a pending or deferred
dependency holds back keeps its case `pending` or `deferred` even when a pass was recorded for it; a failure recorded
for it still fails the case. A provider path observed classical is
listed as provider-limited. Cleanup is reported separately; a failed cleanup fails the run even when every case passed.
Update the ledger rows from the evaluated outcomes.

### Blackbird smoke scope

On the long-lived demonstration Installation only: read its health, image identities and sanitized diagnostics; run
the observer within bounded targets and time; run S1 with the deterministic fixtures in a designated test project
(deleting only the objects that run created); run S2 and S3 with at most one test session at a time, removing only that
run's outputs. No candidate deployment, updater rehearsal, configuration change, failure injection, renewal exercise or
teardown. Git checks use an approved test repository and never push to an existing branch.

## S7: rehearsing an update to a private candidate

The published updater installs only published releases. The rehearsal adds a test-only artifact source
([`tests/integration/candidate_delivery/`](../../tests/integration/candidate_delivery/)) that replaces exactly release
discovery, image availability, the candidate image pull and the Git fetch source; backup, locks, settings checks, the
Work Node gate, the database upgrade, readiness and status stay the installed release's own code. It is never part
of a release and never configured on a customer Installation.

1. Package the candidate once, from one commit, with the release's own version stamping:
   `tests/integration/candidate_delivery/package.sh --commit <sha> --version <YYYY.M.9001> --out <dir>`. It writes
   verified image archives, a Git bundle and `manifest.json`; the local tag and images are removed and nothing is pushed.
2. Install the source release from its unmodified published images and verify it.
3. Stage the package on the instance, outside the checkout, and commit the guarded hook into the checkout:
   `inject.sh <checkout>` (records the diff checksum).
4. Give the update agent `BIOAF_TEST_ARTIFACT_SOURCE=<staged dir>` with a systemd drop-in, request the update through
   the release's own API (`POST /api/upgrades/execute`) as an administrator, and let its agent run it. The browser's
   "update available" banner asks GitHub and cannot name a private candidate; the API request is the same one its
   button makes.
5. Bad artifacts first: a checksum mismatch and a missing archive must stop the update at the image check with nothing
   changed. Then the verified candidate must complete with data, settings, backup and running images checked.
6. Remove the staged directory, local tag and drop-in: `remove.sh --checkout <dir> --staged <dir> --version <v>
   --dropin <file>`.

`tests/integration/candidate_update_from_release.sh <source tag> <staged dir>` runs steps 2-5 on a local Docker host.
The result proves the released update lifecycle with private delivery for those candidate contents. It does not prove
public release discovery, registry download or publication provenance: after an authorized release, repeat one
source-to-published-release update through unmodified discovery and download and record it separately. Any rebuilt
image or packaging change invalidates earlier results for the affected cases.

The fresh-install case installs the same candidate package on a new instance and records first boot before any
restart (the step-02 carry-over). Renewal success, failure with the CA unreachable, and recovery run only on disposable
targets.
