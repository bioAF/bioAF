"""A small local SMTP server for transport tests.

It speaks just enough SMTP for ``smtplib``: EHLO, optional STARTTLS, AUTH PLAIN, MAIL, RCPT, DATA, QUIT. It records
what the client did in order (``events``) so a test can assert that credentials never arrived before TLS, or at all.

Modes:
- ``starttls``: plaintext listener that advertises STARTTLS (``offer_starttls=False`` hides it).
- ``implicit``: TLS from the first byte (SMTPS).
- ``plain``: no TLS at all.
"""

from __future__ import annotations

import base64
import socket
import ssl
import threading
from dataclasses import dataclass, field


@dataclass
class SmtpServer:
    mode: str
    server_context: ssl.SSLContext | None = None
    offer_starttls: bool = True
    events: list[str] = field(default_factory=list)
    messages: list[bytes] = field(default_factory=list)
    port: int = 0

    def __post_init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._sock.close()

    @property
    def authenticated(self) -> bool:
        return any(e.startswith("auth:") for e in self.events)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            conn.settimeout(5)
            try:
                self._session(conn)
            except (OSError, ssl.SSLError):
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _session(self, conn: socket.socket) -> None:
        tls = False
        if self.mode == "implicit":
            try:
                conn = self.server_context.wrap_socket(conn, server_side=True)
            except (OSError, ssl.SSLError):
                self.events.append("tls_failed")
                return
            tls = True
            self.events.append("tls")
        reader = conn.makefile("rb")

        def send(line: str) -> None:
            conn.sendall(line.encode() + b"\r\n")

        send("220 localhost ESMTP test")
        while True:
            raw = reader.readline()
            if not raw:
                return
            line = raw.decode(errors="replace").rstrip("\r\n")
            verb = line.split(" ", 1)[0].upper()
            if verb in ("EHLO", "HELO"):
                caps = ["250-localhost", "250-AUTH PLAIN"]
                if self.mode == "starttls" and self.offer_starttls and not tls:
                    caps.append("250-STARTTLS")
                caps.append("250 8BITMIME")
                conn.sendall(("\r\n".join(caps) + "\r\n").encode())
            elif verb == "STARTTLS" and self.mode == "starttls" and self.offer_starttls and not tls:
                send("220 ready")
                try:
                    conn = self.server_context.wrap_socket(conn, server_side=True)
                except (OSError, ssl.SSLError):
                    self.events.append("tls_failed")
                    return
                tls = True
                self.events.append("tls")
                reader = conn.makefile("rb")
            elif verb == "AUTH":
                parts = line.split(" ")
                token = parts[2] if len(parts) > 2 else ""
                try:
                    user = base64.b64decode(token).split(b"\0")[1].decode()
                except Exception:
                    user = "?"
                self.events.append(f"auth:{user}")
                send("235 ok")
            elif verb in ("MAIL", "RCPT", "RSET", "NOOP"):
                send("250 ok")
            elif verb == "DATA":
                send("354 go")
                body = b""
                while True:
                    chunk = reader.readline()
                    if not chunk or chunk == b".\r\n":
                        break
                    body += chunk
                self.messages.append(body)
                self.events.append("data")
                send("250 queued")
            elif verb == "QUIT":
                send("221 bye")
                return
            else:
                send("502 unsupported")
