### Infrastructure

- **A read-only cryptography report for your server.** `python3 scripts/security/crypto_diagnostics.py` reports
  the TLS and SSH libraries your server and each running bioAF service use, whether they support post-quantum
  (hybrid ML-KEM) key exchange, and, for listeners you name, what a real verified connection actually
  negotiated, and, for an SSH server you name, the key exchange of one authenticated connection. An optional
  probe container (Python 3.12 Debian image with OpenSSL 3.5, pulled only with
  `--allow-pull`) measures this from any host. It changes nothing and reads no secrets. See
  [Cryptography diagnostics](docs/operations/crypto-diagnostics.md) and the
  [cryptography inventory](docs/operations/crypto-inventory.md).
- **Host maintenance no longer guesses Docker's image store.** A store bioAF cannot recognize is reported as
  unknown in host status, and maintenance refuses to start (before stopping anything) rather than risk
  being unable to prove the store was preserved.
