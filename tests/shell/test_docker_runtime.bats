#!/usr/bin/env bats
# The one Docker image-store classifier (dec-sec step 01): scripts/docker_runtime.py, shared by host status,
# host maintenance and the cryptography diagnostics. A store is reported only from evidence Docker gives:
# containerd needs the exact snapshotter marker, classic needs a known graph driver and no driver-type entry,
# and anything else (unreadable, malformed, contradictory or unrecognized) is unknown, never a guess.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

# classify <docker info JSON>: the store for that `docker info --format '{{json .}}'` output.
classify() {
    run bash -c 'printf "%s" "$1" | python3 -I "$2/scripts/docker_runtime.py" store' _ "$1" "$REPO"
}

# fields <docker info JSON>: "<engine> <store> <data-root>" as host maintenance records them.
fields() {
    run bash -c 'printf "%s" "$1" | python3 -I "$2/scripts/docker_runtime.py" maintenance-fields' _ "$1" "$REPO"
}

CONTAINERD='{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]],"DockerRootDir":"/var/lib/docker"}'

@test "the exact containerd snapshotter marker is the containerd image store" {
    classify "$CONTAINERD"
    [ "$status" -eq 0 ]
    [ "$output" = containerd ]
}

@test "each known graph driver without a driver-type entry is the classic store" {
    local driver
    for driver in overlay2 fuse-overlayfs btrfs zfs vfs; do
        classify "{\"ServerVersion\":\"27.5.1\",\"Driver\":\"$driver\",\"DriverStatus\":[[\"Backing Filesystem\",\"extfs\"]],\"DockerRootDir\":\"/var/lib/docker\"}"
        [ "$status" -eq 0 ]
        [ "$output" = classic ] || { echo "driver $driver gave $output"; return 1; }
    done
    classify '{"ServerVersion":"27.5.1","Driver":"overlay2","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}'
    [ "$output" = classic ]
    classify '{"ServerVersion":"27.5.1","Driver":"overlay2","DriverStatus":null,"DockerRootDir":"/var/lib/docker"}'
    [ "$output" = classic ]
}

@test "an unrecognized or ambiguous response is unknown rather than classic" {
    local info
    for info in \
        '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' \
        '{"ServerVersion":"29.1.2","Driver":"devicemapper","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' \
        '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v2"]]}' \
        '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","not io.containerd.snapshotter.v1"]]}' \
        '{"ServerVersion":"29.1.2","Driver":"overlay2","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]]}' \
        '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"],["driver-type","other"]]}' \
        '{"ServerVersion":"29.1.2","Driver":"overlay2","DriverStatus":[["driver-type"]]}' \
        '{"ServerVersion":"29.1.2","Driver":"overlay2","DriverStatus":"overlay2"}' \
        '{"ServerVersion":"29.1.2","DriverStatus":[]}' \
        '{"ServerVersion":"29.1.2","Driver":7,"DriverStatus":[]}' \
        '{"Driver":"overlay2","DriverStatus":[]}' \
        '["overlay2"]' \
        'not json' \
        ''; do
        classify "$info"
        [ "$status" -eq 0 ]
        [ "$output" = unknown ] || { echo "input $info gave $output"; return 1; }
    done
}

@test "maintenance fields report engine, strict store and data-root" {
    fields "$CONTAINERD"
    [ "$status" -eq 0 ]
    [ "$output" = "29.1.2 containerd /var/lib/docker" ]
    fields '{"ServerVersion":"27.5.1","Driver":"overlay2","DriverStatus":[],"DockerRootDir":"/srv/docker"}'
    [ "$output" = "27.5.1 classic /srv/docker" ]
    fields '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}'
    [ "$status" -eq 0 ]
    [ "$output" = "29.1.2 unknown /var/lib/docker" ]
}

@test "maintenance fields fail when Docker gave no readable answer" {
    fields 'not json'
    [ "$status" -ne 0 ]
    [ -z "$output" ]
    fields '{"Driver":"overlay2"}'
    [ "$status" -ne 0 ]
}

@test "the classifier loads by file path under python3 -I, without the checkout on the import path" {
    # host_os_status.py loads the shared helper by file path: python3 -I on 3.11+ does not put the script's
    # directory on sys.path, so an import by name would fail on supported hosts.
    run python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("docker_runtime", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(mod.classify_image_store({"ServerVersion": "29.1.2", "Driver": "overlay2", "DriverStatus": []}))
print(mod.classify_image_store(None))' "$REPO/scripts/docker_runtime.py"
    [ "$status" -eq 0 ]
    [ "$output" = "classic
unknown" ]
}
