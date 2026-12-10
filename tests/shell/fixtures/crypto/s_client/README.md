Sanitized `openssl s_client` (no -brief) stdout and exit status from the pinned probe client
python:3.12.16-slim-trixie (OpenSSL 3.5.9) against pinned nginx:1.31.10-alpine (OpenSSL 3.5.9) with a throwaway
test CA, captured 2026-12-08. Session IDs, resumption PSKs and ticket bytes replaced. The leaf certificates are
the discarded fixture certificates (no private keys).

`classical_tls12` is `-tls1_2` against the same peer (captured 2026-12-08, dec-sec step 02); its master key and
ticket bytes are replaced.
