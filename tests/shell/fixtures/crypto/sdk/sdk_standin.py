"""A cloud SDK stand-in for the backend client fixtures (dec-sec step 04a feasibility).

``python sdk_standin.py hybrid|classical`` with /w/srv.crt and /w/srv.key:
- 9443: HTTPS/1.1 REST. ``GET /`` answers an empty S3 bucket list (XML); anything else a small JSON document.
- 10443: TLS offering ALPN ``h2`` for gRPC clients. Only the handshake matters: the connection is closed after it.
``classical`` limits key exchange to secp256r1; ``hybrid`` keeps OpenSSL's default (X25519MLKEM768 first).
"""

import http.server
import json
import socket
import ssl
import sys
import threading

# The container's own address: reachable on its Docker network and through a published port, not on every interface.
HOST = socket.gethostbyname(socket.gethostname())

MODE = sys.argv[1]
S3_LIST = (
    b'<?xml version="1.0" encoding="UTF-8"?><ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    b"<Owner><ID>fixture</ID></Owner><Buckets></Buckets></ListAllMyBucketsResult>"
)


def context(alpn=None) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain("/w/srv.crt", "/w/srv.key")
    if MODE == "classical":
        ctx.set_ecdh_curve("prime256v1")
    if alpn:
        ctx.set_alpn_protocols(alpn)
    return ctx


class Rest(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            self.rfile.read(length)
        if self.path.split("?", 1)[0] == "/":
            body, kind = S3_LIST, "application/xml"
        else:
            body, kind = json.dumps({"name": "b", "kind": "storage#bucket"}).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_HEAD = _answer

    def log_message(self, *args) -> None:
        pass


def grpc_port() -> None:
    ctx = context(["h2"])
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((HOST, 10443))
    listener.listen(16)
    while True:
        conn, _ = listener.accept()
        try:
            tls = ctx.wrap_socket(conn, server_side=True)
            tls.settimeout(2)
            try:
                tls.recv(65536)
            except OSError:
                pass
            tls.close()
        except OSError:
            conn.close()


threading.Thread(target=grpc_port, daemon=True).start()
server = http.server.ThreadingHTTPServer((HOST, 9443), Rest)
server.socket = context().wrap_socket(server.socket, server_side=True)
server.serve_forever()
