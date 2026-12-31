#!/bin/sh
# Inside the disposable Docker-in-Docker container: the EC2 host path with the real Docker daemon.
#
# The pinned AWS for Fluent Bit image runs the committed docker/fluent-bit-host.conf, parsers and Lua filter, with
# only its CloudWatch Logs output replaced by a local file (the provider output section is checked separately).
# Each corpus case is a container whose output Docker's fluentd logging driver submits over the Unix socket, with
# exactly the logging options of docker/docker-compose.logging-ec2.yml. Then: the collector is stopped, a service
# keeps starting and writing (the driver is asynchronous and non-blocking), and after the collector restarts new
# lines arrive once.
set -eu

IMAGE_FLUENT="$1"
IMAGE_BUSYBOX="$2"
INSTALLATION="$3"
SOCKET_DIR=/run/bioaf-log-collector
CAPTURE=/capture

until docker info >/dev/null 2>&1; do sleep 1; done
docker load -q -i /images/fluent-bit.tar >/dev/null
docker load -q -i /images/busybox.tar >/dev/null

mkdir -p "$SOCKET_DIR" "$CAPTURE" /etc/bioaf-log-collector /var/lib/bioaf-log-collector
sed "s/@BIOAF_LOG_INSTALLATION@/${INSTALLATION}/" /repo/docker/fluent-bit-host.lua > /etc/bioaf-log-collector/fluent-bit-host.lua
# Local capture at the output boundary: the [OUTPUT] section is replaced, everything before it is kept as shipped.
awk '/^\[OUTPUT\]/ { exit } { print }' /repo/docker/fluent-bit-host.conf > /etc/bioaf-log-collector/fluent-bit.conf
cat >> /etc/bioaf-log-collector/fluent-bit.conf <<'CONF'
[OUTPUT]
    Name   file
    Match  bioaf.host
    Path   /capture
    File   records.jsonl
    Format plain
CONF

collector() {
    docker run -d --name bioaf-log-collector --log-driver local \
        -v "$SOCKET_DIR":"$SOCKET_DIR" -v /etc/bioaf-log-collector:/etc/bioaf-log-collector:ro \
        -v /var/lib/bioaf-log-collector:/var/lib/bioaf-log-collector -v "$CAPTURE":"$CAPTURE" \
        "$IMAGE_FLUENT" /fluent-bit/bin/fluent-bit -c /etc/bioaf-log-collector/fluent-bit.conf >/dev/null
    i=0
    until [ -S "$SOCKET_DIR/forward.sock" ] || [ "$i" -ge 30 ]; do sleep 1; i=$((i + 1)); done
    [ -S "$SOCKET_DIR/forward.sock" ] || { docker logs bioaf-log-collector >&2; exit 1; }
}

# The driver options of docker/docker-compose.logging-ec2.yml, read from the committed file.
driver_opts() {
    awk '/^  options:/ { on = 1; next } on && /^      [a-z-]+: / { sub(/^      /, ""); k = $1; sub(/:$/, "", k); $1 = ""; v = substr($0, 2); gsub(/"/, "", v); printf "--log-opt %s=%s ", k, v; next } on && !/^      / { exit }' \
        /repo/docker/docker-compose.logging-ec2.yml
}
OPTS="$(driver_opts)"

run_case() {  # run_case FILE: one case per line, "labels<TAB>stream<TAB>base64 line"
    while IFS="$(printf '\t')" read -r labels stream line64; do
        set --
        for kv in $labels; do set -- "$@" --label "$kv"; done
        # shellcheck disable=SC2086
        docker run --rm --log-driver fluentd $OPTS "$@" -e LINE64="$line64" -e STREAM="$stream" "$IMAGE_BUSYBOX" \
            sh -c 'text="$(echo "$LINE64" | base64 -d)"; if [ "$STREAM" = stderr ]; then printf "%s\n" "$text" >&2; else printf "%s\n" "$text"; fi' \
            >/dev/null 2>&1
    done < "$1"
}

collector
run_case /work/cases.tsv
sleep 4
docker stop -t 10 bioaf-log-collector >/dev/null
cp "$CAPTURE/records.jsonl" /work/first.jsonl 2>/dev/null || : > /work/first.jsonl

# The collector is down: a service still starts and writes without blocking (the record is lost, not replayed).
start=$(date +%s)
run_case /work/while-down.tsv
echo "$(( $(date +%s) - start ))" > /work/while-down-seconds
docker rm -f bioaf-log-collector >/dev/null
rm -f "$CAPTURE/records.jsonl"
collector
run_case /work/after-restart.tsv
sleep 4
docker stop -t 10 bioaf-log-collector >/dev/null
cp "$CAPTURE/records.jsonl" /work/after.jsonl 2>/dev/null || : > /work/after.jsonl
docker logs bioaf-log-collector > /work/collector.log 2>&1 || true

# A prolonged outage through saturation and recovery (review round 1, finding 12): one service writes 100 lines,
# the collector stops, the service writes 20,000 lines (past both of Docker's buffers), the collector comes back,
# and the service writes 100 more. What reached the collector and what Docker's local cache (docker logs) kept are
# counted per phase by fluent_bit_check.py.
docker rm -f bioaf-log-collector >/dev/null
rm -f "$CAPTURE/records.jsonl"
collector
set --
for kv in $(cat /work/flood/labels); do set -- "$@" --label "$kv"; done
start=$(date +%s)
# shellcheck disable=SC2086
docker run -d --name bioaf-flood --log-driver fluentd $OPTS "$@" -v /work/flood:/flood:ro "$IMAGE_BUSYBOX" \
    sh -c 'cat /flood/pre; sleep 6; cat /flood/down; sleep 14; cat /flood/post' >/dev/null
sleep 3
docker stop -t 10 bioaf-log-collector >/dev/null
sleep 11
docker rm -f bioaf-log-collector >/dev/null
collector
docker wait bioaf-flood >/dev/null
echo "$(( $(date +%s) - start ))" > /work/flood-seconds
sleep 6
docker stop -t 10 bioaf-log-collector >/dev/null
cp "$CAPTURE/records.jsonl" /work/flood.jsonl 2>/dev/null || : > /work/flood.jsonl
docker logs bioaf-flood > /work/flood-local.txt 2>&1 || true
docker rm -f bioaf-flood >/dev/null
echo "fixture run complete"
