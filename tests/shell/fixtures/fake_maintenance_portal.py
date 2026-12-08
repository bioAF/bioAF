"""A loopback stand-in for the bioAF maintenance portal, for the host agent's tests.

python3 fake_maintenance_portal.py <dir> <portal-private-key.pem> <openssl>

Writes the port to <dir>/port. Records every request to <dir>/requests.jsonl with whether the agent's
signature verified against the key it registered. Answers /agent/poll from <dir>/queue.json (a list):
an entry {"command": {...}} is signed with the portal key; {"raw": {...}} is sent as given; the queue is
consumed in order, and an empty queue answers with no command.
"""

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer

DIR, PORTAL_KEY, OPENSSL = sys.argv[1], sys.argv[2], sys.argv[3]


def _sign(data: bytes) -> str:
    with tempfile.NamedTemporaryFile() as handle:
        handle.write(data)
        handle.flush()
        out = subprocess.run(
            [OPENSSL, "pkeyutl", "-sign", "-rawin", "-inkey", PORTAL_KEY, "-in", handle.name],
            capture_output=True,
            check=True,
        ).stdout
    return base64.b64encode(out).decode()


def _verify(pub: str, data: bytes, sig: str) -> bool:
    with tempfile.TemporaryDirectory() as work:
        p, m, s = (os.path.join(work, n) for n in ("p", "m", "s"))
        open(p, "w").write(pub)
        open(m, "wb").write(data)
        open(s, "wb").write(base64.b64decode(sig))
        return (
            subprocess.run(
                [OPENSSL, "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", p, "-in", m, "-sigfile", s],
                capture_output=True,
            ).returncode
            == 0
        )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/agent/keys":
            self.send_response(404)
            self.end_headers()
            return
        out = json.dumps({
            "portal_public_key": open(os.path.join(DIR, "portal.pub")).read(),
            "recovery_public_key": open(os.path.join(DIR, "recovery.pub")).read(),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        # Only the two upload addresses the tests use; the stored name never comes from the request.
        stored = {"/upload/bin": "upload-bin", "/upload/json": "upload-json"}.get(self.path)
        if stored is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        open(os.path.join(DIR, stored), "wb").write(body)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        canonical = "\n".join(
            [
                "POST",
                self.path,
                hashlib.sha256(body).hexdigest(),
                self.headers.get("X-Bioaf-Timestamp", ""),
                self.headers.get("X-Bioaf-Nonce", ""),
                self.headers.get("X-Bioaf-Installation", ""),
            ]
        ).encode()
        data = json.loads(body or b"{}")
        pub_path = os.path.join(DIR, "agent.pub")
        if self.path == "/agent/register":
            open(pub_path, "w").write(data["public_key"])
        signature_ok = os.path.exists(pub_path) and _verify(
            open(pub_path).read(), canonical, self.headers.get("X-Bioaf-Signature", "")
        )
        with open(os.path.join(DIR, "requests.jsonl"), "a") as log:
            log.write(json.dumps({"path": self.path, "body": data, "signature_ok": signature_ok}) + "\n")
        answer = {}
        if self.path == "/agent/ack" and os.path.exists(os.path.join(DIR, "fail-ack")):
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/agent/poll":
            queue_path = os.path.join(DIR, "queue.json")
            queue = json.load(open(queue_path)) if os.path.exists(queue_path) else []
            if queue:
                entry = queue.pop(0)
                json.dump(queue, open(queue_path, "w"))
                if "raw" in entry:
                    answer = entry["raw"]
                else:
                    command = entry["command"]
                    canonical_cmd = json.dumps(command, sort_keys=True, separators=(",", ":")).encode()
                    answer = {"command": command, "signature": _sign(canonical_cmd)}
        out = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


server = HTTPServer(("127.0.0.1", 0), Handler)
open(os.path.join(DIR, "port"), "w").write(str(server.server_address[1]))
server.serve_forever()
