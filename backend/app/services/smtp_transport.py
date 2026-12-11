"""The one SMTP send path: connect, secure, log in, send.

TLS modes verify the server certificate chain and host name (``ssl.create_default_context``, so a private CA is
trusted through the process trust store, ``SSL_CERT_FILE``/``SSL_CERT_DIR``) before credentials are sent. A failed
handshake, or a STARTTLS server that does not offer STARTTLS, raises before login; there is no plaintext fallback.
``none`` is the administrator's explicit plaintext mode and is unchanged.
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import Message

TIMEOUT_SECONDS = 10


def send_message(
    msg: Message,
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    encryption: str,
) -> None:
    if encryption == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_SECONDS, context=ssl.create_default_context()) as server:
            server.login(username, password)
            server.send_message(msg)
        return
    with smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS) as server:
        if encryption != "none":
            server.starttls(context=ssl.create_default_context())
        server.login(username, password)
        server.send_message(msg)


def send_with_settings(msg: Message, smtp_settings) -> None:
    send_message(
        msg,
        host=smtp_settings.smtp_host,
        port=smtp_settings.smtp_port,
        username=smtp_settings.smtp_username,
        password=smtp_settings.smtp_password,
        encryption=getattr(smtp_settings, "smtp_encryption", "starttls"),
    )
