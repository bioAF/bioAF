"""Inside the disposable Linux container: run the pinned Ops Agent's own config engine and log pipeline on the corpus.

The engine renders ``docker/ops-agent-config.yaml`` (installation substituted) exactly as the agent's systemd
units do, against a loopback stand-in for the GCE metadata server (the engine drops every user pipeline outside
GCE). The routing is checked first: the bioAF pipeline must render into exactly one of the agent's subagents.
Then that subagent runs with its input path patterns redirected to the synthetic Docker log tree and its Cloud
Logging exporter replaced by a local file; parsers, filters and routing are kept as generated. The corpus is
exported, the collector is restarted with its cursor intact, and new lines must arrive once.

Exit status 0 only when every check passes; one JSON summary line is printed. No cloud is contacted.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

FIXTURE = Path("/fixture")
REPO = Path("/repo")
AGENT = Path("/agent/opt/google-cloud-ops-agent")
WORK = Path("/work")
INSTALLATION = "gcp-fixture-project"
sys.path.insert(0, str(FIXTURE))
import corpus  # noqa: E402

METADATA = {
    "project/project-id": "fixture-project",
    "project/numeric-project-id": "123456789",
    "instance/id": "1234567890123456789",
    "instance/zone": "projects/123456789/zones/us-east1-b",
    "instance/name": "bioaf-fixture",
    "instance/hostname": "bioaf-fixture.c.fixture-project.internal",
    "instance/machine-type": "projects/123456789/machineTypes/e2-standard-4",
    "instance/network-interfaces/": "0/\n",
    "instance/network-interfaces/0/ip": "10.0.0.2",
    "instance/network-interfaces/0/network": "projects/123456789/networks/default",
    "instance/network-interfaces/0/access-configs/": "0/\n",
    "instance/network-interfaces/0/access-configs/0/external-ip": "",
    "instance/attributes/": "",
    "instance/attributes": "",
    "instance/tags": "[]",
    "instance/service-accounts/default/scopes": "https://www.googleapis.com/auth/cloud-platform\n",
}


class Metadata(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def do_GET(self):
        path = self.path.split("?")[0].removeprefix("/computeMetadata/v1/")
        found = path in METADATA or path == ""
        body = METADATA.get(path, "").encode() if found else b"not found"
        self.send_response(200 if found else 404)
        self.send_header("Metadata-Flavor", "Google")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def fail(message: str, **detail) -> None:
    print(json.dumps({"result": "fail", "message": message, **detail}))
    sys.exit(1)


def render(config: Path, service: str) -> Path:
    out = WORK / f"render-{service}"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    env = dict(os.environ, GCE_METADATA_HOST="127.0.0.1:8099")
    engine = AGENT / "libexec/google_cloud_ops_agent_engine"
    result = subprocess.run(
        [
            str(engine),
            f"-service={service}",
            "-in",
            str(config),
            "-out",
            str(out),
            "-logs",
            str(out),
            "-state",
            str(out),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        fail("the engine rejected the config", service=service, stderr=result.stderr[-2000:])
    return out


def otel_pipeline(otel: dict) -> str:
    names = [n for n in otel["service"]["pipelines"] if n.startswith("logs/") and "docker" in n]
    if len(names) != 1:
        fail("the bioAF docker pipeline did not render exactly once into the collector", pipelines=names)
    return names[0]


def localize(otel: dict, pipeline: str, logs: Path, out: Path, storage: Path) -> dict:
    """Keep the generated docker pipeline; redirect its inputs and replace its exporter with a local file."""
    spec = otel["service"]["pipelines"][pipeline]
    [receiver] = spec["receivers"]
    rec = otel["receivers"][receiver]
    patterns = rec["include"]
    if patterns != ["/var/lib/docker/containers/*/*.log"]:
        fail("unexpected input paths", include=patterns)
    rec["include"] = [str(logs) + "/*/*.log"]
    otel["extensions"]["file_storage"]["directory"] = str(storage)
    otel["exporters"] = {"file/capture": {"path": str(out), "format": "json"}}
    spec["exporters"] = ["file/capture"]
    otel["service"]["pipelines"] = {pipeline: spec}
    keep = set(spec["processors"])
    otel["processors"] = {k: v for k, v in otel["processors"].items() if k in keep}
    otel["receivers"] = {receiver: rec}
    otel["service"]["telemetry"] = {"metrics": {"level": "none"}, "logs": {"level": "warn"}}
    otel["service"]["extensions"] = ["file_storage"]
    otel["extensions"] = {"file_storage": otel["extensions"]["file_storage"]}
    otel.pop("connectors", None)
    return otel


def _value(v: dict):
    if "stringValue" in v:
        return v["stringValue"]
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return v["doubleValue"]
    if "boolValue" in v:
        return v["boolValue"]
    if "kvlistValue" in v:
        return {kv["key"]: _value(kv["value"]) for kv in v["kvlistValue"].get("values", [])}
    if "arrayValue" in v:
        return [_value(x) for x in v["arrayValue"].get("values", [])]
    return None


def exported(path: Path) -> list[dict]:
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        for rl in json.loads(line).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for record in sl.get("logRecords", []):
                    body = _value(record.get("body", {})) or {}
                    attributes = {kv["key"]: _value(kv["value"]) for kv in record.get("attributes", [])}
                    rows.append({"body": body, "attributes": attributes, "severity": record.get("severityText")})
    return rows


def run_collector(config: Path, out: Path, expect: int, seconds: float = 40.0) -> list[dict]:
    collector = AGENT / "subagents/opentelemetry-collector/otelopscol"
    proc = subprocess.Popen([str(collector), "--config", str(config)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + seconds
    rows: list[dict] = []
    while time.monotonic() < deadline:
        time.sleep(1)
        rows = exported(out)
        if len(rows) >= expect:
            time.sleep(2)  # anything extra (a duplicate) arrives too
            rows = exported(out)
            break
    proc.terminate()
    try:
        output, _ = proc.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        output, _ = proc.communicate()
    if proc.returncode not in (0, -15):
        fail("the collector did not stop cleanly", returncode=proc.returncode, output=output.decode()[-2000:])
    return rows


def canonical(row: dict) -> str:
    body = dict(row["body"])
    return json.dumps(body, sort_keys=True)


def main() -> None:
    threading.Thread(
        target=http.server.ThreadingHTTPServer(("127.0.0.1", 8099), Metadata).serve_forever, daemon=True
    ).start()
    WORK.mkdir(parents=True, exist_ok=True)
    config = WORK / "config.yaml"
    config.write_text(
        (REPO / "docker/ops-agent-config.yaml").read_text().replace("@BIOAF_LOG_INSTALLATION@", INSTALLATION)
    )

    # Routing: the pipeline renders into the OpenTelemetry collector and not into Fluent Bit.
    otel_dir = render(config, "otel")
    fluent_dir = render(config, "fluentbit")
    if "bioaf" in (fluent_dir / "fluent_bit_main.conf").read_text():
        fail("the bioAF pipeline also rendered into Fluent Bit")
    otel = yaml.safe_load((otel_dir / "otel.yaml").read_text())
    pipeline = otel_pipeline(otel)

    logs, out, storage = WORK / "containers", WORK / "export.json", WORK / "storage"
    for path in (logs, storage):
        shutil.rmtree(path, ignore_errors=True)
        path.mkdir(parents=True)
    out.unlink(missing_ok=True)
    corpus.write_docker_json(logs, INSTALLATION)
    local = WORK / "otel-local.yaml"
    local.write_text(yaml.safe_dump(localize(otel, pipeline, logs, out, storage)))

    want = sorted(
        json.dumps({k: v for k, v in row.items() if k != "name"}, sort_keys=True)
        for row in corpus.expected(INSTALLATION)
    )
    rows = run_collector(local, out, len(want))
    if os.environ.get("BIOAF_FIXTURE_DEBUG"):
        for row in rows:
            print(json.dumps(row["body"], sort_keys=True), file=sys.stderr)
    got = sorted(canonical(row) for row in rows)
    text = out.read_text() if out.exists() else ""
    if corpus.SECRET in text:
        fail("a withheld body reached the export", leaked=[r for r in got if corpus.SECRET in r][:5])
    if got != want:
        detail = {"rows": rows} if os.environ.get("BIOAF_FIXTURE_DEBUG") else {}
        fail(
            "the export differs from the policy",
            missing=[w for w in want if w not in got],
            unexpected=[g for g in got if g not in want],
            **detail,
        )
    labels = {row["attributes"].get("bioaf/service") for row in rows}
    if labels != {json.loads(w)["service"] for w in want}:
        fail("the service label is not set from the envelope", labels=sorted(map(str, labels)))

    # Restart with the cursor intact: only the new line arrives, once.
    first = len(rows)
    backend = next(c for c in corpus.cases(INSTALLATION) if c["name"] == "app-record")
    cid = corpus.container_id(backend["labels"])
    with (logs / cid / f"{cid}-json.log").open("a") as handle:
        line = corpus._app("WARNING", "corpus-after-restart")
        handle.write(
            json.dumps(
                {
                    "log": line + "\n",
                    "stream": "stdout",
                    "attrs": backend["labels"],
                    "time": "2026-12-30T10:05:00.000000000Z",
                }
            )
            + "\n"
        )
    out2 = WORK / "export-after-restart.json"
    restarted = yaml.safe_load(local.read_text())
    restarted["exporters"]["file/capture"]["path"] = str(out2)
    local2 = WORK / "otel-local-restart.yaml"
    local2.write_text(yaml.safe_dump(restarted))
    rows = run_collector(local2, out2, 1, seconds=30)
    after = [canonical(r) for r in rows]
    if len(after) != 1 or "corpus-after-restart" not in after[0]:
        fail("a restart replayed or lost records", after=after)
    print(
        json.dumps(
            {
                "result": "pass",
                "collector": "ops-agent-otel",
                "exported": first,
                "cases": len(want),
                "after_restart": len(after),
            }
        )
    )


if __name__ == "__main__":
    main()
