# TLS observer samples

Real `tshark` 4.4.19 field output (the observer's `FIELDS`, tab separated, `occurrence=a`, `aggregator=,`) from a
capture in a client container's network namespace while Python 3.12 / OpenSSL 3.5 made three connections:

- stream 0: to a default (hybrid-preferring) server, certificate verified, request completed;
- stream 1: to a server limited to secp256r1, after a HelloRetryRequest, completed;
- stream 2: to the hybrid server with an untrusted certificate; the client sent an alert.

Addresses are the throwaway Docker network's. Derived samples (edited from that capture, named for the case):
`no_server_hello` (stream 0 with its ServerHello removed), `tls12` (final ServerHello rewritten to TLS 1.2 with no
key share), `prestandard` (stream 0's selected group rewritten to the pre-standard X25519Kyber768Draft00, 25497),
`interleaved` (rows of streams 0 and 1 out of order), `garbage` (not tshark output).
