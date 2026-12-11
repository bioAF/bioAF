# Cryptography follow-on work

Ordered implementation handoffs after the first post-quantum transport tranche. Coverage state for every path stays
in the ledger, [crypto-inventory.md](crypto-inventory.md#coverage-state); each item below names the ledger rows it would
change. Nothing here is implemented by the transport work, and each item needs its own numbered plan before any
deployment. Order reflects measured exposure on 2026-12-10; reorder when a measurement or advisory changes the risk,
recording why.

Confidentiality first: record-now-decrypt-later exposure (T1, K1) outranks future signature forgery (S1-S3), except
where a check is missing altogether (S1), which no algorithm change fixes.

| ID | Ledger rows | Sensitivity | Priority and rationale | Concrete change | Owner | Prerequisites | Keys, rotation and backups | Validation | Next action | Done when |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| T1 | TLS-12; TLS-09, TLS-11, TLS-13 | Infrastructure state, cloud credentials (high) | 1: the pinned providers are measured classical to cloud APIs | Upgrade hashicorp/google and hashicorp/aws to major versions built with hybrid-capable Go; finish the step-04a/04d live observations | Brent Mills (Terraform/provider owner) | Provider releases built with Go 1.24+; dec-aws 05/08/11 for the workload paths | State format and lock changes; no key change | Plan/apply on existing state with rollback; provider connections observed hybrid live | Write the provider-upgrade plan with state compatibility and rollback | Both providers observed hybrid on GCP and AWS and TLS-09/11/13 measured |
| K1 | MNT-05, MNT-06 | Host secrets in recovery bundles (high) | 2: RSA-OAEP wraps the bundle keys, so a recorded bundle is exposed to a future quantum attacker | Replace the RSA-only key wrap with a reviewed design (for example hybrid KEM wrapping, or provider KMS envelope encryption where KMS offers a post-quantum option) | Brent Mills | Step 00 publication; KMS/provider support on both clouds | Old bundles stay readable with the old key until retired; new key alongside, never regenerated in place; restore tested from historical bundles | Real restore from new and retained bundles on both clouds | Assess KMS post-quantum options and draft the wrapping plan | New bundles use the new wrap and every retained bundle restores |
| S1 | MNT-01, MNT-02, UPD-01, UPD-02 | Maintenance authority, software supply (high) | 3: release tags and images are not verified on the host at all (F-08); maintenance commands depend on Ed25519 | Verify release tags and image signatures on the host and in the updater first; then assess post-quantum signatures for maintenance commands | Brent Mills | A supported signing and verification toolchain for releases and images; step 00 publication for maintenance | Signing key custody and rotation; verifiers accept old and new keys during rotation | Tampered tag or image refused; rotation rehearsed | Choose the verifier and distribution path for release and image signatures | Host and updater refuse unsigned or mis-signed releases and images |
| S2 | SSH-04, SSH-05, SSH-06 | Host and repository access (medium) | 4: identities are classical, but key exchange is already hybrid on managed paths | Assess post-quantum or hybrid SSH signature support in OpenSSH and AsyncSSH; move user keys off RSA-4096; plan known-host updates | Brent Mills | Upstream OpenSSH/AsyncSSH support and Git host acceptance | Per-user key rotation; known-host distribution to nodes and pods; old keys revoked | Rejection of wrong or old keys; Git clone and Work Node save after rotation | Track upstream support; scope the RSA-to-Ed25519 user key move separately | New identities issued and old ones revoked without lost access |
| S3 | SIG-01, SIG-02, SIG-03, MNT-03, MNT-07 | Web, cloud and portal identity (medium) | 5: depends on CA, browser and provider support | Certificate chains, service-account assertions, signed URLs and portal identity as providers and browsers support post-quantum signatures; interim: short-lived certificates (already six days for IP certificates) | Brent Mills (providers own their roots) | CA/Browser Forum and provider support | Certificate renewal path unchanged; provider key rotation | Browser and API compatibility on every listener | Monitor CA and provider announcements; measure before claiming | Chains and identities migrated where supported, the rest recorded as provider-limited |

Separately scoped, not ordered above:

- **AES-256-GCM for stored secrets** (SYM-01): optional; a versioned ciphertext envelope, readers for Fernet kept,
  safe backfill and a verified restore of historical backups. Never regenerate keys or rewrite data as a shortcut.
- **Kernel WebSocket observation** (TLS-02, S2 `kernel_websocket`): the browser observer records no WebSocket
  handshakes, and Chrome's DevTools WebSocket events carry no TLS details, so S2 stays pending on this observation.
  Next action: add a validated route (for example a passive capture of the browser host's own kernel connection) and
  remove the `pending` marker in `scenarios.json`.
- **Mandatory hybrid transport** for defined sensitive workflows: a separate behavioral contract once peer coverage
  and recovery are proved.
- **AWS lifecycle defects found during transport validation**, which are not cryptography work: the cellxgene load
  balancer that blocks VPC deletion belongs to dec-aws 10, and a failed EKS teardown recorded as a GKE orphan belongs to
  dec-aws 14. Their released fixes gate the deferred AWS S6 and S7 cases in
  [crypto-acceptance.md](crypto-acceptance.md).
