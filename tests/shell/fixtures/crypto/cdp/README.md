# Chrome DevTools protocol samples

Real `Network.requestWillBeSent`, `Network.responseReceived`, `Network.loadingFinished` and `Network.loadingFailed`
events from headless Google Chrome 158 (macOS) while a page on `http://127.0.0.1:18080` PUT then GET an object
directly to two local storage stand-ins (Python 3.12 / OpenSSL 3.5 with CORS):

- `https://localhost:18443`: default groups (hybrid preferred);
- `https://localhost:18444`: limited to secp256r1.

`trusted.json`: Chrome trusted the stand-in's key for this run (`--ignore-certificate-errors-spki-list`).
`untrusted.json`: no such flag; Chrome refused the certificate (`net::ERR_CERT_AUTHORITY_INVALID`).
The URLs carry a fake signature query (`X-Goog-Signature=SECRETSIG`) to prove the observer never keeps it.
