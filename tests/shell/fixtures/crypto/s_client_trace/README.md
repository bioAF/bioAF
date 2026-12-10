Sanitized `openssl s_client -trace` output and exit status from the pinned probe client
python:3.12.16-slim-trixie (OpenSSL 3.5.9) against pinned nginx:1.31.10-alpine (OpenSSL 3.5.9) with bioAF's
production listener TLS lines and a throwaway test CA, captured 2026-12-08 (dec-sec step 02):

- `retried`: `-groups X25519:X25519MLKEM768` (X25519-only initial share; the server retries to the hybrid group)
- `direct`: `-groups X25519MLKEM768:X25519`
- `tls12`: `-tls1_2`

Session IDs, the TLS 1.2 master key, ticket bytes and key-share public values are replaced with REDACTED. The
certificates are the discarded fixture certificates (no private keys).
