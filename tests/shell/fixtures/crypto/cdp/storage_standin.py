"""An object-store stand-in for browser transfer fixtures (dec-sec step 04b): PUT and GET of whole objects with CORS.

``python storage_standin.py hybrid|classical PORT`` with /w/leaf.pem and /w/leaf.key. ``classical`` limits key
exchange to secp256r1; ``hybrid`` keeps OpenSSL's default (X25519MLKEM768 first). Objects live in memory.
``/redirect/OTHER_PORT/rest`` answers 307 to ``https://localhost:OTHER_PORT/rest`` (query kept), for redirect fixtures.
"""

import hashlib
import http.server
import socket
import ssl
import sys
import urllib.parse

# The container's own address: reachable on its Docker network and through a published port, not on every interface.
HOST = socket.gethostbyname(socket.gethostname())

MODE, PORT = sys.argv[1], int(sys.argv[2])
BLOBS: dict[str, bytes] = {}
HITS = [0]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "PUT, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "content-type, x-goog-resumable")
        self.send_header("Access-Control-Expose-Headers", "etag")

    def _key(self) -> str:
        return self.path.split("?", 1)[0]

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _redirected(self) -> bool:
        if not self.path.startswith("/redirect/"):
            return False
        port, _, rest = self.path[len("/redirect/") :].partition("/")
        self.send_response(307)
        self._cors()
        self.send_header("Location", f"https://localhost:{int(port)}/{urllib.parse.quote(rest, safe='/')}")
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    def do_PUT(self) -> None:
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self._redirected():
            return
        BLOBS[self._key()] = data
        self.send_response(200)
        self._cors()
        self.send_header("ETag", f'"{hashlib.md5(data).hexdigest()}"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if self._redirected():
            return
        if self.path == "/hits":
            # How many times a cacheable object was actually fetched from this server.
            body = str(HITS[0]).encode()
            self.send_response(200)
            self._cors()
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/cacheable/"):
            HITS[0] += 1
            body = b"cacheable"
            self.send_response(200)
            self._cors()
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        data = BLOBS.get(self._key(), b"")
        self.send_response(200 if data else 404)
        self._cors()
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)


context.minimum_version = ssl.TLSVersion.TLSv1_2
context.load_cert_chain("/w/leaf.pem", "/w/leaf.key")
if MODE == "classical":
    context.set_ecdh_curve("prime256v1")
server = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
