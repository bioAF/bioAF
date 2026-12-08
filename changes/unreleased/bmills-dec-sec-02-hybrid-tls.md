### Infrastructure

- **Post-quantum key exchange on both web origins is now tested on every change.** The application (`:443`)
  and notebook (`:8443`) listeners already prefer hybrid `X25519MLKEM768` key exchange with no configuration
  change; tests now run nginx exactly as deployed and fail if either listener stops supporting or preferring
  it. Clients without post-quantum support (classical TLS 1.3 and TLS 1.2) keep working and are reported as
  classical. See [Cryptography diagnostics](docs/operations/crypto-diagnostics.md).
- **The cryptography report now recognizes verified TLS 1.2 connections.** They were reported as an
  inspection error; they are now reported as classical.
