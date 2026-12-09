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
