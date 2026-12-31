#!/usr/bin/env bash
# The EC2 host install path end to end, against real systemd, Docker and Compose (review round 1, acceptance).
#
# The Bats suites prove ordering and outcomes with stub systemctl and docker; fluent_bit_fixture.sh proves the
# collector's parsing behind Docker's fluentd driver. This runs what an operator's host runs: the shipped ./bioaf
# verifies the host (a loopback stand-in for the EC2 instance metadata service), installs the managed collector
# set (unit, config, filter: validated together with the pinned image's dry run and systemd-analyze, installed,
# activated once, verified by its socket), and starts the services through compose_up with the rendered Compose
# override, then checks each running container's driver and labels. The services are stand-ins (busybox) under
# the real override and the real project name; no AWS credentials exist, so the collector's CloudWatch output fails
# and its filesystem buffer is where receipt is observed.
#
# Scenarios, each checked, never just printed:
#   A  a fresh host: the collector set is installed, enabled, active and listening; each file carries its marker
#   B  a second pass changes nothing (files and the unit's start time unchanged)
#   C  compose_up starts the services with the fluentd driver, this installation's label and the project
#   D  the backend's formatter-shaped marker line reaches the collector; an unlabeled container's never does
#   E  the metadata service stops answering on a configured host: compose_up refuses and recreates nothing
#
# Needs Linux with systemd as PID 1, Docker with Compose v2, passwordless sudo, python3 and curl. It installs and
# removes /etc/systemd/system/bioaf-log-collector.service and /etc/bioaf-log-collector, so it runs only on a
# disposable host (a CI runner or a throwaway VM/container), declared with:
#   BIOAF_SYSTEMD_TEST_HOST=disposable tests/integration/host_logging/ec2_install_systemd.sh [EVIDENCE_DIR]
set -uo pipefail

if [ "${BIOAF_SYSTEMD_TEST_HOST:-}" != disposable ]; then
    echo "Refusing to run: set BIOAF_SYSTEMD_TEST_HOST=disposable on a host whose systemd units may be changed." >&2
    exit 2
fi
for tool in systemctl systemd-analyze docker python3 curl git; do
    command -v "$tool" >/dev/null || { echo "Missing $tool." >&2; exit 2; }
done
[ "$(ps -o comm= -p 1)" = systemd ] || { echo "systemd is not PID 1 here." >&2; exit 2; }
sudo -n true || { echo "Needs passwordless sudo." >&2; exit 2; }
docker compose version >/dev/null || { echo "Needs Docker Compose v2." >&2; exit 2; }
UNIT=/etc/systemd/system/bioaf-log-collector.service
if [ -e "$UNIT" ] || [ -e /etc/bioaf-log-collector ]; then
    echo "Refusing to run: a bioAF log collector is already installed here." >&2
    exit 2
fi

REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
EVIDENCE="${1:-}"
WORK="$(mktemp -d)"
chmod 755 "$WORK"
D="$WORK/bioAF"
INSTALLATION="aws-123456789012-us-west-1"
MARKER="ec2-install-marker-$$"
FOREIGN="ec2-install-foreign-$$"
FAILURES=0
IMDS_PID=""

check() {  # check <name> <command...>: record a pass or a failure, never stop early
    local name="$1"; shift
    if "$@"; then echo "ok   $name"; else echo "FAIL $name"; FAILURES=$((FAILURES + 1)); fi
}

cleanup() {
    [ -n "$IMDS_PID" ] && kill "$IMDS_PID" 2>/dev/null
    (cd "$D/docker" 2>/dev/null && docker compose --env-file .env -f docker-compose.yml -f docker-compose.logging-ec2.yml down -t 1 >/dev/null 2>&1)
    docker rm -f bioaf-ec2-foreign >/dev/null 2>&1
    sudo systemctl disable --now bioaf-log-collector.service >/dev/null 2>&1
    sudo rm -f "$UNIT"
    sudo systemctl daemon-reload
    sudo rm -rf /etc/bioaf-log-collector /var/lib/bioaf-log-collector /run/bioaf-log-collector
    rm -rf "$WORK"
    if [ -e "$UNIT" ] || [ -e /etc/bioaf-log-collector ]; then echo "FAIL cleanup left the collector installed"; exit 1; fi
}
trap cleanup EXIT

# The checkout as shipped (tracked files, working copies), with stand-in services under the real file names.
mkdir -p "$D"
git -C "$REPO" ls-files -z | tar -C "$REPO" --null -T - -cf - | tar -xf - -C "$D"
[ -f "$D/installer/cloud_identity.sh" ] || { echo "FAIL the checkout copy is incomplete"; exit 1; }
cat > "$D/docker/docker-compose.yml" <<'YAML'
# Stand-ins for bioAF's six services (busybox), so the real logging override applies to every service it names.
x-standin: &standin
  image: busybox:1.37
  command: ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]
services:
  db: *standin
  backend-init: *standin
  backend:
    image: busybox:1.37
    command: ["sh", "-c", "printf '%s\n' \"$$MARKER_LINE\"; trap 'exit 0' TERM; while :; do sleep 1; done"]
    environment:
      BIOAF_LOG_DELIVERY: ${BIOAF_LOG_DELIVERY:-stdout}
      MARKER_LINE: ${MARKER_LINE:-}
  notebook-gateway: *standin
  frontend: *standin
  nginx: *standin
YAML
MARKER_LINE="$(python3 -I -c 'import json,sys; print(json.dumps({"time": "2026-12-31T00:00:00.000000Z", "severity": "INFO", "logger": "bioaf", "message": sys.argv[1]}))' "$MARKER")"
printf 'BIOAF_CLOUD_PROVIDER=aws\nBIOAF_AWS_ACCOUNT_ID=123456789012\nBIOAF_AWS_REGION=us-west-1\nMARKER_LINE=%s\n' "$MARKER_LINE" > "$D/docker/.env"
docker pull -q busybox:1.37 >/dev/null

# The EC2 instance metadata service, on loopback: IMDSv2 token, then the identity document.
PORT="$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
python3 -I - "$PORT" <<'PY' &
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class Imds(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        self._send(200, b"TOKEN") if self.path == "/latest/api/token" else self._send(404)

    def do_GET(self):
        if self.path == "/latest/dynamic/instance-identity/document" and self.headers.get("X-aws-ec2-metadata-token") == "TOKEN":
            self._send(200, json.dumps({"accountId": "123456789012", "region": "us-west-1"}).encode())
        else:
            self._send(404)

HTTPServer(("127.0.0.1", int(sys.argv[1])), Imds).serve_forever()
PY
IMDS_PID=$!
export CLOUD_IDENTITY_METADATA="http://127.0.0.1:$PORT"
for _ in $(seq 50); do curl -sf -X PUT "$CLOUD_IDENTITY_METADATA/latest/api/token" >/dev/null && break; sleep 0.1; done

bioaf() { (cd "$D" && bash ./bioaf "$@"); }
in_bioaf() { (cd "$D" && bash -c "source ./bioaf >/dev/null; $1"); }

# A: a fresh host.
check "A: ensure-cloud-logging installs the collector" bioaf ensure-cloud-logging
check "A: the unit is enabled" sudo systemctl is-enabled --quiet bioaf-log-collector.service
check "A: the unit is active" sudo systemctl is-active --quiet bioaf-log-collector.service
check "A: the collector listens on its socket" sudo test -S /run/bioaf-log-collector/forward.sock
for f in "$UNIT" /etc/bioaf-log-collector/fluent-bit.conf /etc/bioaf-log-collector/fluent-bit-host.lua; do
    check "A: $f carries its marker" sudo grep -q '^# bioaf-managed: log-collector-[a-z]*/v1 sha256=' "$f"
done

# B: a second pass changes nothing.
before="$(sudo stat -c '%n %Y' "$UNIT" /etc/bioaf-log-collector/* | sort)"
started="$(systemctl show -p ActiveEnterTimestampMonotonic --value bioaf-log-collector.service)"
check "B: a second pass succeeds" bioaf ensure-cloud-logging
check "B: the collector's files exist" test -n "$before"
check "B: no file was rewritten" test "$before" = "$(sudo stat -c '%n %Y' "$UNIT" /etc/bioaf-log-collector/* | sort)"
check "B: the collector was not restarted" test "$started" = "$(systemctl show -p ActiveEnterTimestampMonotonic --value bioaf-log-collector.service)"

# C: the services start through compose_up with the override, and every running container is checked.
check "C: compose_up starts the services and verifies them" in_bioaf "compose_up -d"
inspect() {
    docker ps -q --filter label=com.docker.compose.project=docker | xargs docker inspect --format \
        '{{index .Config.Labels "com.docker.compose.service"}} {{.HostConfig.LogConfig.Type}} {{index .Config.Labels "io.bioaf.installation"}}'
}
running="$(inspect | sort)"
check "C: six services run" test "$(printf '%s\n' "$running" | grep -c .)" -eq 6
check "C: each uses the fluentd driver with this installation's label" \
    test -z "$(printf '%s\n' "$running" | awk -v i="$INSTALLATION" '$2 != "fluentd" || $3 != i')"

# D: receipt. With no AWS credentials the CloudWatch output keeps retrying, so the record waits in the collector's
# filesystem buffer; a container without this installation's label is never admitted by the filter.
docker run -d --name bioaf-ec2-foreign --log-driver fluentd --log-opt fluentd-address=unix:///run/bioaf-log-collector/forward.sock \
    --log-opt tag=bioaf.host busybox:1.37 sh -c "echo '{\"time\": \"2026-12-31T00:00:00.000000Z\", \"severity\": \"INFO\", \"logger\": \"bioaf\", \"message\": \"$FOREIGN\"}'; sleep 30" >/dev/null
received=false
for _ in $(seq 60); do
    if sudo grep -rqa "$MARKER" /var/lib/bioaf-log-collector/buffers 2>/dev/null; then received=true; break; fi
    sleep 0.5
done
check "D: the backend's marker reached the collector" test "$received" = true
sleep 2
check "D: the unlabeled container's line was never admitted" bash -c "! sudo grep -rqa '$FOREIGN' /var/lib/bioaf-log-collector/buffers"

# E: the metadata service stops answering on a host whose docker/.env names its cloud.
ids_before="$(docker ps -q --filter label=com.docker.compose.project=docker | sort)"
check "E: the services are running before the check" test -n "$ids_before"
kill "$IMDS_PID"; wait "$IMDS_PID" 2>/dev/null; IMDS_PID=""
check "E: compose_up refuses without a verified host" bash -c "! (cd '$D' && bash -c 'source ./bioaf >/dev/null; compose_up -d --force-recreate backend')"
check "E: nothing was recreated" test "$ids_before" = "$(docker ps -q --filter label=com.docker.compose.project=docker | sort)"

if [ -n "$EVIDENCE" ]; then
    mkdir -p "$EVIDENCE"
    { systemctl --version | head -1; docker version --format 'docker {{.Server.Version}}'; docker compose version; } > "$EVIDENCE/ec2-install-environment.txt"
    # shellcheck disable=SC2024  # the evidence file is the invoking user's; only the read needs root
    sudo journalctl -u bioaf-log-collector.service --no-pager -n 200 > "$EVIDENCE/ec2-install-collector.log" 2>&1 || true
fi
if [ "$FAILURES" -ne 0 ]; then
    echo "EC2 install path: $FAILURES check(s) failed"
    exit 1
fi
echo "EC2 install path passed (systemd $(systemctl --version | head -1 | awk '{print $2}'))"
