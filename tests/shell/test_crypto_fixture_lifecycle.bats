#!/usr/bin/env bats
# The Docker test fixture lifecycle itself (dec-sec step 01): every run removes what it created, including
# anonymous volumes Docker creates for an image's declared VOLUME, and only removes leftovers of runs whose
# process has ended. Requires Docker.

load crypto_fixture

setup() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client dind
}

teardown() {
    crypto_fixture_end
}

volumes_of() { docker inspect --format '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}' "$1"; }

@test "copying the docker CLI out of the dind image leaves no anonymous volume behind" {
    local before after
    before="$(docker volume ls -q | sort)"
    crypto_docker_cli "$CRYPTO_WORK"
    [ -x "$CRYPTO_WORK/docker" ]
    after="$(docker volume ls -q | sort)"
    [ "$before" = "$after" ] || { comm -13 <(echo "$before") <(echo "$after"); return 1; }
}

@test "ending a run removes its containers' anonymous volumes and verifies they are gone" {
    local id vols v
    id="$(crypto_run -d "$(crypto_image tls-probe-client)" sleep 300)"
    crypto_run -d -v /scratch "$(crypto_image tls-probe-client)" sleep 300 >/dev/null
    vols="$(for c in $(docker ps -q --filter "label=bioaf.test.run=$CRYPTO_RUN_ID"); do volumes_of "$c"; done)"
    [ -n "$vols" ]
    crypto_fixture_end
    for v in $vols; do
        run docker volume inspect "$v"
        [ "$status" -ne 0 ] || { echo "volume $v remains"; return 1; }
    done
    [ -z "$(docker ps -aq --filter "label=bioaf.test.run=$CRYPTO_RUN_ID")" ]
    : "$id"
}

@test "stale cleanup removes an ended run's resources and leaves a live run's alone" {
    local dead live
    dead="$(CRYPTO_PID=999999 crypto_run -d -v /scratch "$(crypto_image tls-probe-client)" sleep 300)"
    sleep 300 & local holder=$!
    live="$(CRYPTO_PID=$holder crypto_run -d "$(crypto_image tls-probe-client)" sleep 300)"
    local dead_vols
    dead_vols="$(volumes_of "$dead")"
    crypto_remove_stale
    run docker inspect "$dead"
    [ "$status" -ne 0 ]
    for v in $dead_vols; do run docker volume inspect "$v"; [ "$status" -ne 0 ]; done
    docker inspect "$live" >/dev/null
    kill "$holder"
}

# with_failing_docker <command...>: run a fixture function with a docker CLI whose every call fails.
with_failing_docker() {
    local stubs="$CRYPTO_WORK/failing-bin"
    mkdir -p "$stubs"
    printf '#!/bin/bash\necho "Cannot connect to the Docker daemon" >&2\nexit 1\n' > "$stubs/docker"
    chmod +x "$stubs/docker"
    run env PATH="$stubs:$PATH" bash -c 'source "$1"; shift; "$@"' _ "$BATS_TEST_DIRNAME/crypto_fixture.bash" "$@"
}

@test "cleanup that cannot query Docker is unverified and fails, never reported clean" {
    with_failing_docker env CRYPTO_RUN_ID="$CRYPTO_RUN_ID" CRYPTO_WORK="$CRYPTO_WORK/never" bash -c \
        'source "'"$BATS_TEST_DIRNAME"'/crypto_fixture.bash"; crypto_fixture_end'
    [ "$status" -ne 0 ]
    [[ "$output" == *unverified* ]]
}

@test "stale cleanup that cannot query Docker fails rather than finding nothing" {
    with_failing_docker crypto_remove_stale
    [ "$status" -ne 0 ]
    [[ "$output" == *unverified* ]]
}

@test "a run's ownership is decided by host and process: another host's run is never stale here" {
    run bash -c 'source "$1"; crypto_owner_ended "some-other-host" 999999' _ "$BATS_TEST_DIRNAME/crypto_fixture.bash"
    [ "$status" -ne 0 ]
    run bash -c 'source "$1"; crypto_owner_ended "$(crypto_host_id)" 999999' _ "$BATS_TEST_DIRNAME/crypto_fixture.bash"
    [ "$status" -eq 0 ]
    run bash -c 'source "$1"; crypto_owner_ended "$(crypto_host_id)" "$$"' _ "$BATS_TEST_DIRNAME/crypto_fixture.bash"
    [ "$status" -ne 0 ]
}

@test "a delivery run from another host is never removed as stale, and an ended one from this host is" {
    local other="decsec01d-0000aaaa-999999-1" mine
    mine="decsec01d-$(crypto_host_id)-999999-2"
    docker volume create --label "com.docker.compose.project=$other" "${other}_pgdata" >/dev/null
    docker volume create --label "com.docker.compose.project=$mine" "${mine}_pgdata" >/dev/null
    run bash -c 'source "$1"; crypto_remove_stale_delivery_runs' _ "$BATS_TEST_DIRNAME/crypto_fixture.bash"
    docker volume inspect "${other}_pgdata" >/dev/null
    local kept=$?
    docker volume rm "${other}_pgdata" >/dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$kept" -eq 0 ]
    run docker volume inspect "${mine}_pgdata"
    [ "$status" -ne 0 ]
}

@test "a command that outlives its deadline is stopped with status 124; a prompt one keeps its own status" {
    local start=$SECONDS
    run crypto_deadline 2 sleep 60
    [ "$status" -eq 124 ]
    [ $((SECONDS - start)) -le 5 ]
    run crypto_deadline 5 sh -c 'echo done; exit 3'
    [ "$status" -eq 3 ]
    [ "$output" = done ]
}

@test "a deadline stops the command's children too, so a captured output is never held open" {
    local start=$SECONDS
    # The child sleep inherits stdout; if it survived, run would wait for it to close the pipe.
    run crypto_deadline 2 sh -c 'sleep 30 & sleep 30; wait'
    [ "$status" -eq 124 ]
    [ $((SECONDS - start)) -le 6 ]
}
