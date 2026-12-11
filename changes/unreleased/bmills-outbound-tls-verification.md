### Security

- Verify the mail server's certificate and host name before bioAF sends SMTP credentials, for STARTTLS and
  SSL/TLS, at every send path (notifications, email channels and the admin test email). A STARTTLS server that
  does not offer STARTTLS is refused instead of falling back to plaintext; the test email explains either refusal.
- Always verify the Kubernetes API server when reading a Service's load-balancer address for notebook sessions and
  cellxgene publications. A missing cluster CA now falls back to the system trust store, never to no verification.

### Operations

- Add passive observation of a running service's own TLS connections to `scripts/security/crypto_diagnostics.py`
  (`--observe-container`, `--observe-peer`), reporting the key-exchange group each connection negotiated without
  keeping packets or payloads.
- Add `python -m app.cli.cluster_transport_probe` to check the backend's Kubernetes REST and exec transports and the
  notebook gateway's pod-proxy transports, and `scripts/security/browser_tls_observer.py` to record what Chrome
  negotiates for direct uploads and downloads to Cloud Storage and S3.
- Add `scripts/security/go_buildinfo.py` to report the Go release and default key exchange of Terraform, its
  providers and Packer.
