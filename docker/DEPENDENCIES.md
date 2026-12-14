# Image and download inputs

[`image-inputs.json`](image-inputs.json) records every external image and downloaded executable that bioAF's builds
and workloads use: application base images, the uv copy, Compose services, CI database services, storage staging
images, Cloud Build steps and the Terraform/Packer downloads. Backend and frontend packages keep their own
authorities ([backend/DEPENDENCIES.md](../backend/DEPENDENCIES.md), [frontend/DEPENDENCIES.md](../frontend/DEPENDENCIES.md)).

`backend/tests/test_image_inputs.py` reads the real consumers and fails when any of them pulls an image that is not
digest-pinned, uses a pin the inventory does not record for it, or keeps a second unpinned spelling of a recorded
repository. Recipes rendered from Python strings (cellxgene, conda and notebook builds) and the images adapters
return are covered the same way as Dockerfiles.

## Fields

| Field | Meaning |
| --- | --- |
| `reference` | The exact string consumers use: `repository:tag@sha256:<index digest>`. The tag is for readers; the digest decides what is pulled. Cloud Build builders publish no version tags and are pinned by digest alone. |
| `amd64_digest` | The linux/amd64 manifest the index resolves to. linux/amd64 is the only acceptance architecture; arm64 is not advertised until separately tested. |
| `source_owner`, `version`, `support_horizon` | Who publishes it, what it contains and how long it is supported. |
| `kind` | `base` (FROM), `copy-from` (COPY --from), `service` (Compose/CI service), `staging` (storage init containers), `build-step`, `helper`. |
| `consumers` | Every file that uses the pin. A refresh changes all of them together. |
| `status` | `pinned`, or `interim` with `status_reason`: pinned now, but the plan selects a different foundation that has not landed yet. |

`downloads` records each fetched executable with the hash and signature check its consumer performs before use.
`limitations` records inputs that cannot be pinned or rebuilt bit for bit, so they are not mistaken for covered.

## Selected foundations still pending

The application images are moving to Docker Hardened Images (DHI) Community bases: Python 3.12 (Debian) for the
backend, gateway and maintenance image, Node 24 for the frontend and Python 3.11 for cellxgene. bioAF consumes only
public, digest-pinned GHCR copies of those bases, published by the isolated
[base image copy workflow](../.github/workflows/base-images.yml), so no build (including fork and Dependabot pull
requests and customer cloud builds) needs a DHI account. Until the copies exist, the affected entries stay
`interim` on their current upstream bases, already digest-pinned and non-root.

## Publishing the DHI base copies

[`base-images.json`](base-images.json) lists each DHI Community base bioAF needs and its public GHCR target
(`ghcr.io/bioaf/base-python`, `ghcr.io/bioaf/base-node`). [`scripts/base_images.py`](../scripts/base_images.py)
copies a base only when its upstream index digest has been reviewed and recorded, the upstream still has that
digest, and its signature verifies against Docker's DHI signing key committed at `docker/keys/dhi-signing.pub`. It
copies with `cosign copy`, so signatures and attestations (SBOM, provenance) travel with the image, then proves the
GHCR copy has the same digest and pulls with an empty Docker configuration.

One-time setup by the maintainer:

1. Create a free Docker account for bioAF and a read-only access token for it.
2. In the repository settings, create the environment `base-image-copy`, restrict it to `main`, and add
   `DHI_USERNAME` and `DHI_TOKEN` as environment secrets. No other workflow references them
   (`backend/tests/test_base_image_copy.py`).
3. Commit Docker's DHI public signing key as `docker/keys/dhi-signing.pub`, after checking it against Docker's
   documentation. Without it the copy refuses.
4. Run the Base images workflow with `mode: resolve`, review the printed digests and record each one as
   `reviewed_digest` in `base-images.json` through a pull request.
5. Run the workflow with `mode: copy`. After the first publication, set each `base-*` GHCR package's visibility to
   public and run `copy` again: the run fails until anonymous pulls work.
6. Record the copied digests in `image-inputs.json` and switch the consuming Dockerfiles in a reviewed pull request.

The schedule runs `resolve` weekly; it never publishes.

## Updating a pin

The repository maintainer (`@brent-mills-engineering`) owns base, artifact and lock updates. Ordinary refreshes are
reviewed weekly; security advisories are assessed as they arrive and are not held for the weekly review. Nothing
deploys automatically, and scientific EnvironmentVersions are never replaced silently.

```bash
python3 scripts/image_inputs.py drift          # moved image digests and newer Terraform/Packer/plugin releases
python3 scripts/image_inputs.py apply <name> '<repository:tag@sha256:...>' --amd64-digest sha256:...
```

`apply` refuses a reference without a digest, a different repository, or a consumer that no longer holds the
recorded pin. Dependabot also proposes Dockerfile and Compose updates; such a pull request fails
`test_image_inputs.py` until the same pin is applied to the inventory and its other consumers with `apply`. Review
the upstream release notes and changelog, run the image builds and smoke checks, and record the evidence in the pull
request.

### Diagnostics observer image

The cryptography diagnostics' passive TLS observer (`scripts/security/tls_observer.py`,
[crypto-diagnostics.md](../docs/operations/crypto-diagnostics.md)) is not a service image and is never published. It
is built on the operator's host, only with `--allow-build`, `FROM` the `tls-probe-client` reference recorded here (by
digest) plus Debian's `tshark` and `wireshark-common` at exactly `TSHARK_VERSION` in that module (signed Debian
archive). A Debian point release that withdraws that version makes the build fail rather than take another one:
update `TSHARK_VERSION`, rerun `tests/shell/test_tls_observer_container.bats` and
`tests/shell/test_cluster_transport_observed.bats`, and record the new version in the pull request.

### Distribution packages in service images

A pinned base digest freezes its Debian or Alpine packages at the base's build date. The backend application stage
runs `apt-get upgrade` and the frontend runner runs `apk upgrade`. Docker reuses an unchanged RUN layer from its cache
indefinitely, so each upgrade consumes a `SECURITY_REFRESH` build argument that every supported build path sets to a
value unique to that build: the Build and Release workflows pass the workflow run, and every `./bioaf` build
(`build`, `setup --local-build`, and setup's build from source when no release image can be pulled) passes one
through `docker-compose.yml` (its `dc_build` wrapper). Those builds always fetch the current updates
(`backend/tests/test_security_refresh.py`). A plain `docker build` without the argument still upgrades, but may reuse
an older cached layer. `tests/integration/service_image_packages.sh` (Build workflow) checks floors for fixes known to be
newer than the pinned bases; raise a floor when a reviewed fix lands, and drop it once the base itself carries the
fix. The same script keeps the service images free of package managers their processes never run (global pip in the
backend, npm/npx/corepack/yarn in the frontend runner) and of cairo and gdk-pixbuf, which WeasyPrint does not load.
Work node and notebook/analysis images are user machines and keep their tools.

### Pipeline Environment storage CLI

A conda pipeline Environment image carries the storage CLI its Job uses to save `/outputs`, chosen by the storage
adapter (`pipeline_runtime_layer`). On S3 it is the AWS CLI v2 bundle copied from the pinned `aws-cli` reference, the
same pin the stage-inputs container runs, so refreshing that pin refreshes both. On GCS it is `google-cloud-cli` from
Google's signed apt repository, resolved at build time (a recorded limitation). Rebuilding an Environment Version picks
up the current CLI; existing images are never changed. `BIOAF_PIPELINE_IMAGE_TESTS=1 pytest
backend/tests/test_pipeline_environment_image.py` builds both images for linux/amd64 and runs the save against local
stand-ins; run it after a refresh of either input.

Terraform is verified twice before extraction: `SHA256SUMS` must carry a valid signature whose primary key is
HashiCorp Security's `C874011F0AB405110D02105534365D9472D7468F` (committed as
`backend/release-keys/hashicorp-security.asc`), and the archive must match both that list and the recorded hash.

## Go executables (Terraform, Packer)

Terraform and Packer link the Go standard library and all their modules into one binary. A newer Go package or OS
base in the image does not change them, and the image has no Go toolchain. Their findings are fixed only by
moving to a release built from fixed dependencies. Each such download records `version`, `binary_sha256` (the
extracted executable), `go_version` and `evidence`, a file under [`executable-evidence/`](executable-evidence/)
written by [`scripts/executable_evidence.py`](../scripts/executable_evidence.py) from the released binary itself. That
file holds the Go release and every linked module from the binary's build information, the scan used, and each
advisory a binary-mode scan still reports, with its disposition (`not affected with evidence`, `unresolved`, or `out
of core scope with follow-up`) and evidence. A download with an `unresolved` finding is `interim`, and its
`status_reason` names each one. `backend/tests/test_executable_inputs.py` checks that the inventory, the evidence and
every consumer agree. The Build workflow extracts the packaged executable from the built image and runs
`executable_evidence.py verify` against it, so a hash, Go or module difference fails the build.

The current pin is Terraform 1.17.2 (go1.26.10). It is interim: GO-2026-6859 (fixed in Go 1.26.11), GO-2026-6974 and
GO-2026-6975 (fixed in OpenTelemetry 1.47.0) remain in this release. The owner approved shipping it on 2026-11-30 as a
scoped exception for these three (bioAF never runs the code paths they need), not as a closure. Follow-up due
2026-12-31: inspect the next 1.17.x release's actual binary (not its release notes) and replace the pin with the first
one whose binary scan no longer reports them.

Packer is pinned the same way: Packer 1.16.3 (go1.26.11) for the AWS CodeBuild download, the digest-pinned
`hashicorp/packer:1.16.3` Cloud Build step on GCP (its `/bin/packer` is the same signed release binary), and the
googlecompute 1.2.9 and amazon 1.8.4 plugins, which the templates require at exactly those versions. `packer init`
installs each plugin into `PACKER_PLUGIN_PATH`, and the build checks the installed binary against its recorded
`sha256` before `packer build`. All four entries are interim: Packer links the unmaintained
`golang.org/x/crypto/openpgp` (GO-2026-5932, no fixed version), and both plugins still carry GO-2026-6974
(OpenTelemetry 1.47.0). A Packer or plugin move updates `_PACKER_VERSION`/`_PACKER_SHA256` and the plugin hash in
`backend/app/adapters/image_build/aws.py`, `PACKER_IMAGE` and the plugin hash and template versions in
`backend/app/services/environment_build_service.py`, the inventory entries and their evidence together.

The weekly review covers these executables too. A version number or a supported Go line is not proof that an
advisory is fixed, so the review checks both:

- `drift` lists a newer stable Terraform, Packer or plugin release, and reports a failed release lookup as
  `unknown`, never as current. Signing keys and other vendors' packages are listed as not checked.
- Each recorded executable is scanned again with the current vulnerability database: download and verify the
  archive, extract it, run `govulncheck -mode=binary -format json <binary> > scan.json`, then
  `python3 scripts/executable_evidence.py verify docker/executable-evidence/<name>.json <binary> --govulncheck
  scan.json`. A new advisory fails until it is fixed by a move or acknowledged in the evidence with a disposition.

Moving Terraform:

1. Download the signed `linux_amd64` archive, check the signature and hashes as above, and extract the binary.
2. Scan it: `govulncheck -mode=binary -format json terraform > scan.json`. Review each reported advisory and write
   the acknowledged list (osv, disposition, evidence).
3. `python3 scripts/executable_evidence.py record terraform <version> terraform --zip-sha256 <archive sha256>
   --acknowledge acknowledged.json --output docker/executable-evidence/terraform.json`, then
   `verify ... --govulncheck scan.json` must pass.
4. Update the version and hash in `docker/Dockerfile.backend`, the inventory entry (URL, `sha256`, `binary_sha256`,
   `go_version`, `status`), the `terraform_version` of the CI validation job, and this section.
5. Read the intervening Terraform upgrade notes. Plans are not carried across Terraform versions, and the backend
   backs up each module's raw remote state before the new binary first uses it
   ([operations guide](../docs/operations/terraform-version-upgrades.md)).
