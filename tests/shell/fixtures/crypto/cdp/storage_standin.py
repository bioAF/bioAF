"""An object-store stand-in for browser transfer fixtures (dec-sec step 04b): PUT and GET of whole objects with CORS.

``python storage_standin.py hybrid|classical PORT`` with /w/leaf.pem and /w/leaf.key. ``classical`` limits key
exchange to secp256r1; ``hybrid`` keeps OpenSSL's default (X25519MLKEM768 first). Objects live in memory.
"""

import http.server, ssl, sys, hashlib
mode, port = sys.argv[1], int(sys.argv[2])
blobs = {}
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "PUT, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "content-type, x-goog-resumable")
        self.send_header("Access-Control-Expose-Headers", "etag")
    def do_OPTIONS(self):
        self.send_response(204); self.cors(); self.send_header("Content-Length","0"); self.end_headers()
    def do_PUT(self):
        n = int(self.headers.get("Content-Length", 0)); data = self.rfile.read(n); blobs[self.path.split("?")[0]] = data
        self.send_response(200); self.cors(); self.send_header("ETag", '"%s"' % hashlib.md5(data).hexdigest()); self.send_header("Content-Length","0"); self.end_headers()
    def do_GET(self):
        data = blobs.get(self.path.split("?")[0], b"")
        self.send_response(200 if data else 404); self.cors(); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def log_message(self, *a): pass
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain("/w/leaf.pem", "/w/leaf.key")
if mode == "classical": ctx.set_ecdh_curve("prime256v1")
srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), H); srv.socket = ctx.wrap_socket(srv.socket, server_side=True); srv.serve_forever()
