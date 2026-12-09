### Infrastructure

- **Post-quantum key exchange on both web origins is now tested on every change.** The application (`:443`)
  and notebook (`:8443`) listeners already prefer hybrid `X25519MLKEM768` key exchange with no configuration
  change; tests now run nginx exactly as deployed and fail if either listener stops supporting or preferring
  it. Clients without post-quantum support (classical TLS 1.3 and TLS 1.2) keep working and are reported as
  classical. See [Cryptography diagnostics](docs/operations/crypto-diagnostics.md).
- **The cryptography report now recognizes verified TLS 1.2 connections.** They were reported as an
  inspection error; they are now reported as classical.
- **Setup right after a new cloud VM starts no longer reports Docker missing.** If the VM's first-boot
  script is still installing Docker, `./bioaf setup` waits for it (up to 15 minutes) instead of failing
  with "docker compose ... NOT FOUND".
- **Notebooks open on a new installation without a restart.** On a fresh install the notebook gateway
  started before the compute stack existed and refused every session launched afterwards ("This session
  cannot be opened here") until bioAF was restarted. It now reads the cluster when it first needs it.
- **Notebooks keep opening after `./bioaf restart`.** `stop`, `start` and `restart` now include the notebook
  gateway. Before, a restart left it running while the database restarted underneath it, and opening a
  notebook failed until its stale connections were replaced. `./bioaf status` lists it too.
