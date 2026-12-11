"""A state-backend and cloud-API stand-in for the Terraform transport fixtures (dec-sec step 04e).

``python api_standin.py hybrid|classical`` serves HTTPS on 8443 (Terraform's http state backend: no state yet) and
9443 (a cloud API: any request gets a small JSON answer) with /w/srv.crt and /w/srv.key. ``classical`` limits key
exchange to secp256r1; ``hybrid`` keeps OpenSSL's default (X25519MLKEM768 first). Only the handshake matters here;
the API answers are not meant to satisfy a provider.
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


class StateBackend(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _reply(self, code: int, body: bytes = b"") -> None:
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._reply(404)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._reply(200)

    def log_message(self, *args) -> None:
        pass


class CloudApi(StateBackend):
    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            self.rfile.read(length)
        body = json.dumps({"name": "b", "location": "US", "storageClass": "STANDARD", "kind": "storage#bucket"})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    do_GET = do_POST = do_PUT = do_HEAD = _answer


def serve(port: int, handler) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain("/w/srv.crt", "/w/srv.key")
    if MODE == "classical":
        context.set_ecdh_curve("prime256v1")
    server = http.server.ThreadingHTTPServer((HOST, port), handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


threading.Thread(target=serve, args=(8443, StateBackend), daemon=True).start()
serve(9443, CloudApi)
