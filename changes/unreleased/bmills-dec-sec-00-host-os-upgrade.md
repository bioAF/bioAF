### Infrastructure

- **New installations run Ubuntu 26.04 LTS.** `install-gcp.sh` and `install-aws.sh` resolve one exact
  Canonical Ubuntu 26.04 amd64 image before creating the server, check its architecture (and, on AWS, that
  Canonical published it), and stop with a plain message if it cannot be found instead of falling back to an
  older release. Rerunning an installer against an existing server never changes its operating system.
- **bioAF now manages automatic security updates on its server, unless your organization does.** Ubuntu
  installs security updates daily; bioAF turns off automatic reboots and holds back Docker and containerd
  updates (installing them restarts every bioAF container) for planned maintenance. A server that already has
  its own update settings keeps them, and bioAF reports that someone needs to choose who manages updates.
  Setup, every update, and `./bioaf start` (without ever waiting on package downloads) keep the settings
  current.
- **bioAF reports its server's operating system health.** The release, Canonical's end of support, upgrade
  availability, security updates waiting, needed restarts and the Docker image store are published for
  bioAF and refreshed every six hours. Anything bioAF cannot check is reported as unknown, never as healthy.
- **Groundwork for browser-run server maintenance.** A new host maintenance agent, independent of Docker,
  runs fixed, signed maintenance steps; bioAF can hold back new work and check what is still running before
  maintenance; and the maintenance portal, coordinator and recovery-point code for GCP and AWS is included.
  Setting it up from the browser is not available in this release yet: the screens are awaiting review and the
  portal artifacts are not yet published. See [Ubuntu host maintenance and upgrades](../../docs/operations/ubuntu-host-upgrades.md).
- While a server maintenance operation is recorded on the server, `./bioaf start`, `restart`, `setup`,
  `update` and `build` wait for it to finish; `stop` and `status` still work.
