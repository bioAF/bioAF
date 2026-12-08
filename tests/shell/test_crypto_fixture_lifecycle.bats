#!/usr/bin/env bats
# The Docker test fixture lifecycle itself (dec-sec step 01): every run removes what it created, including
# anonymous volumes Docker creates for an image's declared VOLUME, and only removes leftovers of runs whose
# process has ended. Requires Docker.

load crypto_fixture

setup() {
    crypto_fixture_begin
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
