### Infrastructure

- **New Work Node images use Ubuntu 26.04, so the backend's SSH to them is post-quantum.** Work Node environment
  builds on GCP and AWS now start from Ubuntu 26.04, whose OpenSSH negotiates the hybrid `mlkem768x25519-sha256`
  key exchange with the backend (Stop-time save and liveness reports) and with Git servers that support it. Existing
  Environment Versions and running Work Nodes are unchanged and stay classical; rebuild an environment to move it to
  26.04. New images are labelled `bioaf-base-os` (GCP) / `bioaf:base-os` (AWS). See
  [SSH key exchange](docs/operations/ssh-key-exchange.md).
- **The Git client for custom-pipeline clones and notebook autocommit is now pinned.** It was pulled as
  `alpine/git:latest`; it is now one recorded release (git 2.56.1, OpenSSH 10.6p2). Host verification is unchanged.
- **New `python -m app.cli.ssh_transport_probe`** in the backend reports whether its SSH library can negotiate
  post-quantum key exchange and what it negotiated with a given Work Node. No keys or command output are printed.

### Fixes

- **Work Node image builds work in every GCP region.** The builder VM's zone was picked from fixed suffixes, so
  regions without a `-f` zone (such as `us-east1`) failed every build. The zone now comes from the region's real
  zones.
- **AWS Work Node image builds and launches work again.** The build role can now launch Canonical's Ubuntu images
  (AWS reports their owner as `amazon`), and the app can pass Work Node roles to EC2 (AWS does not supply the role's
  tags for that check, so the pass is scoped by role path and the EC2 service). Run
  `install-aws.sh --reconcile-permissions` on an existing AWS installation to apply this.
- **New AWS installations deploy their cluster again.** New EKS clusters start at Kubernetes 1.36 (1.31 is no
  longer accepted by AWS). Existing clusters keep their version; the Cluster Autoscaler now matches each cluster's
  running version, and is left unchanged if that version cannot be read.
- **A second AWS compute deploy no longer cuts the application off from its cluster.** The route back to the
  application network is now kept with the cluster's route table, so later deploys keep it.
- **An unreachable cluster no longer freezes the application.** Kubernetes calls now run in the background with a
  time limit and a single attempt, so the rest of bioAF keeps responding.
- **AWS permission reconcile completes when resources were deleted recently.** Resources that no longer exist are
  reported and skipped instead of stopping the run.
- **macOS administrators:** a Mac's default SSH configuration negotiates the classical `ecdh-sha2-nistp256` key
  exchange; [SSH key exchange](docs/operations/ssh-key-exchange.md) shows the one-line client setting that
  prefers the post-quantum exchange.
