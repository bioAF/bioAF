#!/usr/bin/env bats
# install-aws.sh permissions (security plan 04B): a fresh install creates the role boundary and the
# installer-owned managed policies before attaching the app's, and tags the VM with its installation; --reconcile-permissions on an
# existing installation lists what it will claim, changes nothing without confirmation, and then
# bounds and tags only bioAF's own roles and resources before replacing the app policy. Every AWS
# call is a stub that records its arguments; nothing reaches AWS.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    local dir tool name
    export SYSTEM_BIN="$BATS_FILE_TMPDIR/system-bin"
    mkdir -p "$SYSTEM_BIN"
    for dir in /usr/bin /bin /usr/sbin /sbin; do
        for tool in "$dir"/*; do
            name="${tool##*/}"
            case "$name" in gcloud | gsutil | bq | aws | aws_completer | brew | curl | sleep) continue ;; esac
            [ -e "$SYSTEM_BIN/$name" ] || [ -L "$SYSTEM_BIN/$name" ] || ln -s "$tool" "$SYSTEM_BIN/$name"
        done
    done
}

setup() {
    TEST_DIR="$(mktemp -d)"
    export TEST_DIR
    export HOME="$TEST_DIR/home"
    export STUBS_DIR="$TEST_DIR/stubs"
    export CALL_LOG="$TEST_DIR/calls.log"
    export DOCS="$TEST_DIR/docs"
    export BIOAF_TTY="$TEST_DIR/tty"
    mkdir -p "$HOME" "$STUBS_DIR" "$DOCS"
    : > "$CALL_LOG"; : > "$BIOAF_TTY"
    export PATH="$STUBS_DIR:$SYSTEM_BIN"
    unset BIOAF_INSTALLER_REF AWS_DEFAULT_REGION AWS_REGION AWS_PROFILE
    printf '#!/usr/bin/env bash\necho Linux\n' > "$STUBS_DIR/uname"
    printf '#!/usr/bin/env bash\nexit 0\n' > "$STUBS_DIR/sleep"
    cat > "$STUBS_DIR/curl" <<'STUB'
#!/usr/bin/env bash
echo "curl $*" >> "$CALL_LOG"
case "$*" in *checkip.amazonaws.com*) printf '203.0.113.7'; exit 0 ;; esac
exit 1
STUB

    # aws: FAKE_EXISTING=1 is an installed account (bioaf-app, a VM, bioAF roles and resources);
    # FAKE_BOUNDARY=1 means the boundary policy already exists with FAKE_VERSIONS old versions.
    # Policy documents passed as file:// are copied into $DOCS for inspection.
    cat > "$STUBS_DIR/aws" <<'STUB'
#!/usr/bin/env bash
echo "aws $*" >> "$CALL_LOG"
for arg in "$@"; do
    case "$arg" in file://*) f="${arg#file://}"; [ -f "$f" ] && cp "$f" "$DOCS/$1-$2-$RANDOM$RANDOM" ;; esac
done
case "$*" in
    "--version") echo "aws-cli/2.31.0" ;;
    "sts get-caller-identity") ;;
    *"sts get-caller-identity --query Account"*) echo 123456789012 ;;
    *"sts get-caller-identity --query Arn"*) echo "arn:aws:iam::123456789012:user/me" ;;
    "configure get region") echo us-west-1 ;;
    *describe-vpcs*) echo vpc-default ;;
    *describe-subnets*) echo subnet-1 ;;
    *describe-key-pairs*) exit 255 ;;
    *create-key-pair*) echo KEY-MATERIAL ;;
    *describe-security-groups*IpPermissions*) ;;
    *describe-security-groups*) echo None ;;
    *create-security-group*) echo sg-1 ;;
    *"iam get-role "*) [ "${FAKE_EXISTING:-0}" = 1 ] || exit 254 ;;
    *"iam get-instance-profile"*--query*) echo bioaf-app ;;
    *"iam get-instance-profile"*) exit 254 ;;
    *"iam get-policy "*) [ "${FAKE_BOUNDARY:-0}" = 1 ] || exit 254 ;;
    *"iam list-policy-versions"*) n="${FAKE_VERSIONS:-0}"; out=""; for i in $(seq "$n" -1 1); do out="$out v$i"; done; echo "${out# }" ;;
    *"iam get-role-policy"*bioaf-app-starter*) [ "${FAKE_EXISTING:-0}" = 1 ] || exit 254 ;;
    *"iam get-role-policy"*) exit 254 ;;
    *"iam list-instance-profiles-for-role --role-name bioaf-acme-1-node"*) echo bioaf-work-node-1 ;;
    *"iam list-instance-profiles-for-role"*) ;;
    *"iam list-roles"*) [ "${FAKE_LIST_ROLES_FAIL:-0}" = 1 ] && { echo "AccessDenied" >&2; exit 254; }
        printf 'bioaf-app\tbioaf-acme-1-node\tbioaf-codebuild-image-build\tbioaf-ops-made'
        [ "${FAKE_LEGACY_WORK_NODE:-0}" = 1 ] && printf '\tbioaf-work-node-legacy1'
        printf '\n' ;;
    *"iam list-role-tags --role-name bioaf-ops-made"*) echo 0 ;;
    *"iam list-role-tags"*) [ "${FAKE_ROLE_TAGS_FAIL:-0}" = 1 ] && { echo "Throttling" >&2; exit 254; }
        echo 1 ;;
    *"resourcegroupstaggingapi tag-resources"*) if [ "${FAKE_TAG_FAIL:-0}" = 1 ]; then
        printf '{\n    "arn:aws:ec2:us-west-1:123456789012:subnet/subnet-c": {\n        "StatusCode": 403,\n        "ErrorCode": "AccessDeniedException",\n        "ErrorMessage": "not authorized"\n    }'
        [ "${FAKE_TAG_GONE:-0}" = 1 ] && printf ',\n    "arn:aws:ec2:us-west-1:123456789012:volume/vol-gone": {\n        "StatusCode": 400,\n        "ErrorCode": "InvalidVolume.NotFound",\n        "ErrorMessage": "The volume '"'"'vol-gone'"'"' does not exist."\n    }'
        printf '\n}\n'
        elif [ "${FAKE_TAG_GONE:-0}" = 1 ]; then
        # The shape AWS returned (us-west-1, 2026-12-10) for resources the tagging index still listed after deletion.
        printf '{\n    "arn:aws:ec2:us-west-1:123456789012:network-interface/eni-gone": {\n        "StatusCode": 400,\n        "ErrorCode": "InvalidNetworkInterfaceID.NotFound",\n        "ErrorMessage": "The networkInterface ID '"'"'eni-gone'"'"' does not exist"\n    },\n    "arn:aws:ec2:us-west-1:123456789012:volume/vol-gone": {\n        "StatusCode": 400,\n        "ErrorCode": "InvalidVolume.NotFound",\n        "ErrorMessage": "The volume '"'"'vol-gone'"'"' does not exist."\n    }\n}\n'
        else echo '{}'; fi ;;
    *"resourcegroupstaggingapi get-resources"*managed_by*) printf 'arn:aws:ec2:us-west-1:123456789012:vpc/vpc-c\tarn:aws:ec2:us-west-1:123456789012:subnet/subnet-c\n' ;;
    *"resourcegroupstaggingapi get-resources"*bioaf-managed*) printf 'arn:aws:ec2:us-west-1::image/ami-w\n' ;;
    *"ssm get-parameters"*) echo ami-0abc12345def67890 ;;
    *"ec2 describe-images"*) printf '099720109477\tx86_64\tubuntu-26.04-amd64-server\t2026-12-01\n' ;;
    *"describe-instances"*"--instance-ids"*VpcId*) echo vpc-app ;;
    *describe-instances*) if [ "${FAKE_EXISTING:-0}" = 1 ]; then echo i-app; else echo None; fi ;;
    *"run-instances"*) echo i-new ;;
    # CloudWatch Logs groups, stateful per group under $TEST_DIR/lg (<base>.tags: "<installation tag>\t<retention tag>",
    # <base>.days: the retention or None). Owner-approved change (review round 1, finding 5): the earlier double kept
    # no tags per group, so a retry after a failed retention write and a concurrent creator could not be modelled.
    # FAKE_LOG_GROUPS seeds both groups: owned (this installation's, 90 days), foreign (another tag, 90 days),
    # unretained (this installation's, never expiring), pending (created by an interrupted install, no retention) or
    # pending-retained (created by an interrupted install, 90 days set since). FAKE_CREATE_GROUP_FAIL=1 denies the
    # create; FAKE_CREATE_LOST=1 creates the group but loses the reply; FAKE_CREATE_RACE=1 has a concurrent owner
    # create it first (this installation's tag, no pending tag, 90 days). FAKE_RETENTION_FAIL=1 fails the retention
    # write; FAKE_UNTAG_FAIL=1 fails the untag.
    "logs "*|*" logs "*)
        lg="$TEST_DIR/lg"; mkdir -p "$lg"
        name=""; days=""; tags=""; prev=""
        for arg in "$@"; do
            case "$prev" in
                --log-group-name|--log-group-name-prefix) name="$arg" ;;
                --resource-arn) name="${arg#*:log-group:}" ;;
                --retention-in-days) days="$arg" ;;
                --tags) tags="$arg" ;;
            esac
            prev="$arg"
        done
        base="$lg/$(basename "$name")"
        if [ -n "${FAKE_LOG_GROUPS:-}" ] && [ ! -e "$lg/.seeded" ]; then
            for b in application workload; do
                case "$FAKE_LOG_GROUPS" in
                    owned) printf '123456789012-us-west-1\tNone\n' > "$lg/$b.tags"; echo 90 > "$lg/$b.days" ;;
                    foreign) printf '999999999999-us-west-1\tNone\n' > "$lg/$b.tags"; echo 90 > "$lg/$b.days" ;;
                    unretained) printf '123456789012-us-west-1\tNone\n' > "$lg/$b.tags"; echo None > "$lg/$b.days" ;;
                    pending) printf '123456789012-us-west-1\tpending\n' > "$lg/$b.tags"; echo None > "$lg/$b.days" ;;
                    pending-retained) printf '123456789012-us-west-1\tpending\n' > "$lg/$b.tags"; echo 90 > "$lg/$b.days" ;;
                esac
            done
            : > "$lg/.seeded"
        fi
        case "$*" in
            *"logs describe-log-groups"*)
                [ -e "$base.tags" ] || exit 0
                case "$*" in
                    *retentionInDays*)
                        cat "$base.days"
                        # FAKE_RETENTION_AFTER_READ: another writer sets this retention right after the read (once).
                        if [ -n "${FAKE_RETENTION_AFTER_READ:-}" ] && [ ! -e "$base.raced" ]; then
                            echo "$FAKE_RETENTION_AFTER_READ" > "$base.days"; : > "$base.raced"
                        fi ;;
                    *) echo "$name" ;;
                esac ;;
            *"logs create-log-group"*)
                [ "${FAKE_CREATE_GROUP_FAIL:-0}" = 1 ] && { echo "AccessDeniedException" >&2; exit 254; }
                if [ "${FAKE_CREATE_RACE:-0}" = 1 ]; then
                    printf '123456789012-us-west-1\tNone\n' > "$base.tags"; echo 90 > "$base.days"
                    echo "ResourceAlreadyExistsException" >&2; exit 254
                fi
                [ -e "$base.tags" ] && { echo "ResourceAlreadyExistsException" >&2; exit 254; }
                installation="$(printf '%s' "$tags" | tr ',' '\n' | sed -n 's/^bioaf:installation=//p')"
                retention="$(printf '%s' "$tags" | tr ',' '\n' | sed -n 's/^bioaf:retention=//p')"
                printf '%s\t%s\n' "${installation:-None}" "${retention:-None}" > "$base.tags"; echo None > "$base.days"
                [ "${FAKE_CREATE_LOST:-0}" = 1 ] && { echo "Read timeout on endpoint URL" >&2; exit 255; }
                exit 0 ;;
            *"logs put-retention-policy"*)
                [ "${FAKE_RETENTION_FAIL:-0}" = 1 ] && { echo "ThrottlingException" >&2; exit 254; }
                echo "$days" > "$base.days" ;;
            *"logs list-tags-for-resource"*)
                [ -e "$base.tags" ] || { echo "ResourceNotFoundException" >&2; exit 254; }
                case "$*" in
                    *"--query tags.\"bioaf:retention\""*) cut -f2 "$base.tags" ;;
                    *) cat "$base.tags" ;;
                esac ;;
            *"logs untag-resource"*)
                [ "${FAKE_UNTAG_FAIL:-0}" = 1 ] && { echo "ThrottlingException" >&2; exit 254; }
                owner="$(cut -f1 "$base.tags")"
                # FAKE_UNTAG_REOWNS: another installation's tag replaces this one's by the readback (review round 4, finding 9).
                [ -n "${FAKE_UNTAG_REOWNS:-}" ] && owner="$FAKE_UNTAG_REOWNS"
                printf '%s\tNone\n' "$owner" > "$base.tags.new" && mv "$base.tags.new" "$base.tags" ;;
        esac ;;
esac
exit 0
STUB
    chmod +x "$STUBS_DIR"/*
}

teardown() {
    rm -rf "$TEST_DIR"
}

answers() { printf '%s\n' "$@" > "$BIOAF_TTY"; }

calls() { grep "^aws $1" "$CALL_LOG" || true; }

line_of() { grep -n -- "$1" "$CALL_LOG" | head -1 | cut -d: -f1; }

app_policy() { cat "$(ls "$DOCS"/iam-* | while read -r f; do grep -l '"Sid":"Ec2ChangeOwned"' "$f"; done | tail -1)"; }

app_policies=(bioaf-app-access-core bioaf-app-access-control bioaf-app-access-roles bioaf-app-access-services)

@test "a fresh install creates the boundary and managed policies, then attaches the app's" {
    answers n
    run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ]
    [ -n "$(calls 'iam create-policy --policy-name bioaf-app-created-role-boundary')" ]
    for name in bioaf-role-s3-readwrite bioaf-role-s3-readonly bioaf-role-cluster-autoscaler bioaf-role-image-build "${app_policies[@]}"; do
        [ -n "$(calls "iam create-policy --policy-name $name")" ]
    done
    for name in "${app_policies[@]}"; do
        [ -n "$(calls "iam attach-role-policy --role-name bioaf-app --policy-arn arn:aws:iam::123456789012:policy/$name")" ]
    done
    # Managed policies only: nothing is written inline on the app role.
    [ -z "$(calls 'iam put-role-policy')" ]
    [ "$(line_of 'create-policy --policy-name bioaf-app-created-role-boundary')" -lt "$(line_of 'attach-role-policy --role-name bioaf-app')" ]
    policy="$(app_policy)"
    [[ "$policy" == *'"ec2:Vpc":"arn:aws:ec2:us-west-1:123456789012:vpc/vpc-default"'* ]]
    [[ "$policy" != *'"ec2:*"'* ]]
}

@test "a launched VM carries the installation tag" {
    answers y n n n
    run bash "$REPO/install-aws.sh" </dev/null
    launch="$(calls 'ec2 run-instances')"
    [[ "$launch" == *"Key=bioaf:installation,Value=123456789012-us-west-1"* ]]
}

@test "an existing boundary gets a new default version, pruning the oldest at IAM's limit" {
    answers n
    FAKE_BOUNDARY=1 FAKE_VERSIONS=4 run bash "$REPO/install-aws.sh" </dev/null
    [ -n "$(calls 'iam delete-policy-version --policy-arn arn:aws:iam::123456789012:policy/bioaf-app-created-role-boundary --version-id v1')" ]
    [ -n "$(calls 'iam create-policy-version')" ]
    [[ "$(calls 'iam create-policy-version')" == *"--set-as-default"* ]]
    [ -z "$(calls 'iam create-policy --policy-name')" ]
}

@test "reconcile changes nothing unless the operator confirms" {
    answers n
    FAKE_EXISTING=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -eq 0 ]
    [[ "$output" == *"bioaf-acme-1-node"* ]]
    [[ "$output" == *"vpc/vpc-c"* ]]
    [[ "$output" == *"Nothing was changed"* ]]
    [ -z "$(calls 'iam put-role')" ]
    [ -z "$(calls 'iam tag-role')" ]
    [ -z "$(calls 'resourcegroupstaggingapi tag-resources')" ]
    [ -z "$(calls 'iam create-policy')" ]
}

@test "reconcile bounds and tags only bioAF's own roles and resources, then replaces the app policy" {
    answers y
    FAKE_EXISTING=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -eq 0 ]
    boundary="arn:aws:iam::123456789012:policy/bioaf-app-created-role-boundary"
    [ -n "$(calls "iam put-role-permissions-boundary --role-name bioaf-acme-1-node --permissions-boundary $boundary")" ]
    [ -n "$(calls 'iam put-role-permissions-boundary --role-name bioaf-codebuild-image-build')" ]
    [ -z "$(calls 'iam put-role-permissions-boundary --role-name bioaf-app')" ]
    [ -z "$(calls 'iam put-role-permissions-boundary --role-name bioaf-ops-made')" ]
    [ -n "$(calls 'iam tag-role --role-name bioaf-acme-1-node --tags Key=bioaf:installation,Value=123456789012-us-west-1')" ]
    [ -n "$(calls 'iam tag-instance-profile --instance-profile-name bioaf-work-node-1 --tags Key=bioaf:installation,Value=123456789012-us-west-1')" ]
    tagged="$(calls 'resourcegroupstaggingapi tag-resources')"
    [[ "$tagged" == *"vpc/vpc-c"* && "$tagged" == *"subnet/subnet-c"* && "$tagged" == *"image/ami-w"* ]]
    [[ "$tagged" == *"bioaf:installation=123456789012-us-west-1"* ]]
    [ -n "$(calls 'ec2 create-tags --region us-west-1 --resources i-app')" ]
    for name in "${app_policies[@]}"; do
        [ -n "$(calls "iam attach-role-policy --role-name bioaf-app --policy-arn arn:aws:iam::123456789012:policy/$name")" ]
    done
    [ -n "$(calls 'iam delete-role-policy --role-name bioaf-app --policy-name bioaf-app-starter')" ]
    [ -z "$(calls 'iam put-role-policy')" ]
    [[ "$(app_policy)" == *'vpc/vpc-app'* ]]
    # The starter policy goes only after the new policies are attached, and attachment only after
    # the roles and resources are claimed.
    [ "$(line_of 'tag-resources')" -lt "$(line_of 'attach-role-policy --role-name bioaf-app')" ]
    [ "$(line_of 'attach-role-policy --role-name bioaf-app')" -lt "$(line_of 'delete-role-policy --role-name bioaf-app')" ]
    # Nothing else is created.
    [ -z "$(calls 'ec2 run-instances')" ]
    [ -z "$(calls 'ec2 create-key-pair')" ]
    [ -z "$(calls 'ec2 create-security-group')" ]
    [ -z "$(calls 'iam create-role')" ]
}

@test "reconcile without an installation stops before changing anything" {
    answers y
    run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"no installation to reconcile"* ]]
    [ -z "$(calls 'iam put-role')" ]
    [ -z "$(calls 'iam create-policy')" ]
    [ -z "$(calls 'iam attach-role-policy')" ]
}

@test "reconcile names an older installation's root-path Work Node role so the app can still pass it to EC2" {
    answers y
    FAKE_EXISTING=1 FAKE_LEGACY_WORK_NODE=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [[ "$output" == *"bioaf-work-node-legacy1"* ]]
    control="$(grep -l '"PassToEc2"' "$DOCS"/* | head -1)"
    [ -n "$control" ]
    grep -q '"arn:aws:iam::123456789012:role/bioaf-work-node-legacy1"' "$control"
    grep -q '"iam:PassedToService":"ec2.amazonaws.com"' "$control"
    ! grep -q '"arn:aws:iam::123456789012:role/bioaf-work-node-\*"' "$control"
}

@test "a fresh install names no root-path Work Node role" {
    answers y
    run bash "$REPO/install-aws.sh" </dev/null
    control="$(grep -l '"PassToEc2"' "$DOCS"/* 2>/dev/null | head -1)"
    [ -n "$control" ]
    ! grep -q 'role/bioaf-work-node-legacy' "$control"
}

@test "reconcile stops before changing any policy when listing roles fails" {
    answers y
    FAKE_EXISTING=1 FAKE_LIST_ROLES_FAIL=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -ne 0 ]
    [ -z "$(calls 'iam create-policy')" ]
    [ -z "$(calls 'iam attach-role-policy')" ]
    [ -z "$(calls 'iam tag-role')" ]
}

@test "reconcile stops before changing any policy when reading a role's tags fails" {
    answers y
    FAKE_EXISTING=1 FAKE_ROLE_TAGS_FAIL=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -ne 0 ]
    [ -z "$(calls 'iam create-policy')" ]
    [ -z "$(calls 'iam attach-role-policy')" ]
}

@test "a policy update without a reviewed list keeps the old policies when legacy role discovery fails" {
    source "$REPO/installer/aws_iam.sh"
    FAKE_LIST_ROLES_FAIL=1 run aws_iam_ensure_policies 123456789012 us-west-1 vpc-app vpc-default
    [ "$status" -ne 0 ]
    [ -z "$(calls 'iam create-policy')" ]
    FAKE_ROLE_TAGS_FAIL=1 FAKE_LEGACY_WORK_NODE=1 run aws_iam_ensure_policies 123456789012 us-west-1 vpc-app vpc-default
    [ "$status" -ne 0 ]
    [ -z "$(calls 'iam create-policy')" ]
}

@test "reconcile skips resources deleted since the tagging index listed them, and still completes" {
    answers y
    FAKE_EXISTING=1 FAKE_TAG_GONE=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    log="$(cat "$HOME/.bioaf/install-aws.log")"
    [[ "$log" == *"no longer exist"* && "$log" == *"eni-gone (InvalidNetworkInterfaceID.NotFound)"* ]] || { echo "$log"; return 1; }
    [[ "$log" == *"vol-gone (InvalidVolume.NotFound)"* ]]
    [ -n "$(calls 'iam attach-role-policy --role-name bioaf-app')" ]
}

@test "a real tagging failure still stops reconcile even when other listed resources are gone" {
    answers y
    FAKE_EXISTING=1 FAKE_TAG_FAIL=1 FAKE_TAG_GONE=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"AccessDeniedException"* ]]
    [ -z "$(calls 'iam attach-role-policy --role-name bioaf-app')" ]
}

@test "reconcile stops before replacing the app policy when any resource failed to tag" {
    answers y
    FAKE_EXISTING=1 FAKE_TAG_FAIL=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"subnet/subnet-c"* ]]
    [[ "$output" == *"AccessDeniedException"* ]]
    [ -z "$(calls 'iam attach-role-policy --role-name bioaf-app')" ]
    [ -z "$(calls 'iam delete-role-policy --role-name bioaf-app')" ]
}

# ---------------------------------------------------------------------------
# CloudWatch Logs groups (plan step 12): the installer alone creates this installation's application and workload
# groups, tags them and sets a 30-day retention on creation; an existing group of this installation keeps its own
# retention; a same-named group of anything else is never adopted.
# ---------------------------------------------------------------------------

groups_app="/bioaf/123456789012-us-west-1/application"
groups_work="/bioaf/123456789012-us-west-1/workload"

@test "a fresh install creates both log groups with the ownership tag and a 30-day retention" {
    answers n
    run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    for name in "$groups_app" "$groups_work"; do
        [ -n "$(calls "logs create-log-group --region us-west-1 --log-group-name $name --tags bioaf:installation=123456789012-us-west-1")" ]
        [ -n "$(calls "logs put-retention-policy --region us-west-1 --log-group-name $name --retention-in-days 30")" ]
    done
    # Before the app's policies are attached, so host logging works from the first boot.
    [ "$(line_of 'logs create-log-group')" -lt "$(line_of 'attach-role-policy --role-name bioaf-app')" ]
}

@test "an existing group of this installation keeps its own retention" {
    answers n
    FAKE_LOG_GROUPS=owned run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ -z "$(calls 'logs create-log-group')" ]
    [ -z "$(calls 'logs put-retention-policy')" ]
}

@test "an existing never-expiring group of this installation is not given a retention" {
    answers n
    FAKE_LOG_GROUPS=unretained run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ -z "$(calls 'logs put-retention-policy')" ]
}

@test "a same-named group of another installation is never adopted" {
    answers n
    FAKE_LOG_GROUPS=foreign run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"$groups_app"* && "$output" == *"not this installation"* ]] || { echo "$output"; return 1; }
    [ -z "$(calls 'logs create-log-group')" ]
    [ -z "$(calls 'logs put-retention-policy')" ]
    [ -z "$(calls 'iam attach-role-policy --role-name bioaf-app')" ]
}

@test "a group that could not be created stops the install before the app's policies are attached" {
    answers n
    FAKE_CREATE_GROUP_FAIL=1 run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -ne 0 ]
    [ -z "$(calls 'iam attach-role-policy --role-name bioaf-app')" ]
}

days_of() { cat "$TEST_DIR/lg/$1.days"; }
tags_of() { cat "$TEST_DIR/lg/$1.tags"; }

@test "a fresh group is created pending, given its retention, verified, then marked complete" {
    answers n
    run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ -n "$(calls "logs create-log-group --region us-west-1 --log-group-name $groups_app --tags bioaf:installation=123456789012-us-west-1,bioaf:retention=pending")" ]
    [ "$(days_of application)" = 30 ] && [ "$(days_of workload)" = 30 ]
    [ "$(tags_of application)" = "$(printf '123456789012-us-west-1\tNone')" ]
    [ "$(line_of "put-retention-policy --region us-west-1 --log-group-name $groups_app")" -lt "$(line_of "untag-resource --region us-west-1 --resource-arn arn:aws:logs:us-west-1:123456789012:log-group:$groups_app")" ]
}

@test "a failed retention write fails the install, and the retry completes it" {
    # Review round 1, finding 5: the retry checked only the tag and returned success with no retention set.
    answers n
    FAKE_RETENTION_FAIL=1 run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -ne 0 ]
    [ "$(days_of application)" = None ]
    [ -z "$(calls 'iam attach-role-policy --role-name bioaf-app')" ]
    # The retry: the installer's reconcile pass over the same account (the groups now exist, still pending).
    answers y
    FAKE_EXISTING=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(days_of application)" = 30 ] && [ "$(days_of workload)" = 30 ]
    [ "$(tags_of application)" = "$(printf '123456789012-us-west-1\tNone')" ]
}

@test "a create whose reply was lost is completed by the same pass" {
    answers n
    FAKE_CREATE_LOST=1 run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(days_of application)" = 30 ]
    [ "$(tags_of application)" = "$(printf '123456789012-us-west-1\tNone')" ]
}

@test "a concurrent owner's longer retention is never shortened" {
    # Review round 1, finding 5: a failed create still counted as this pass's, so its 30 days replaced the owner's 90.
    answers n
    FAKE_CREATE_RACE=1 run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(days_of application)" = 90 ] && [ "$(days_of workload)" = 90 ]
    [ -z "$(calls 'logs put-retention-policy')" ]
}

@test "an interrupted install's pending group is completed, keeping a retention set since" {
    answers n
    FAKE_LOG_GROUPS=pending run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(days_of application)" = 30 ]
    [ "$(tags_of workload)" = "$(printf '123456789012-us-west-1\tNone')" ]
    rm -rf "$TEST_DIR/lg"; : > "$CALL_LOG"
    answers y
    FAKE_EXISTING=1 FAKE_LOG_GROUPS=pending-retained run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(days_of application)" = 90 ]
    [ -z "$(calls 'logs put-retention-policy')" ]
    [ "$(tags_of application)" = "$(printf '123456789012-us-west-1\tNone')" ]
}

@test "the documented limit: a retention another writer sets between the read and the put is replaced" {
    # Review round 2, finding 12 (the owner's recommended disposition, pending acceptance): CloudWatch Logs has no
    # conditional retention write, so while bioaf:retention=pending the installer is the only supported retention
    # writer. This is the interleaving that contract excludes, simulated: the installer reads no retention, another
    # writer sets 90 days, the installer's put sets 30. The readback sees 30, so the pass cannot tell; the 90 is lost.
    answers n
    FAKE_RETENTION_AFTER_READ=90 run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(days_of application)" = 30 ] && [ "$(days_of workload)" = 30 ]
    [ "$(tags_of application)" = "$(printf '123456789012-us-west-1\tNone')" ]
    [ "$(calls 'logs put-retention-policy' | grep -c .)" -eq 2 ]
}

@test "after initialization the installer never manages retention again" {
    answers n
    run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    echo 7 > "$TEST_DIR/lg/application.days"; echo None > "$TEST_DIR/lg/workload.days"
    : > "$CALL_LOG"; answers y
    FAKE_EXISTING=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(days_of application)" = 7 ] && [ "$(days_of workload)" = None ]
    [ -z "$(calls 'logs put-retention-policy')" ] && [ -z "$(calls 'logs untag-resource')" ]
}

@test "a group whose completion could not be recorded fails the install and stays pending for the retry" {
    answers n
    FAKE_UNTAG_FAIL=1 run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -ne 0 ]
    [ "$(days_of application)" = 30 ]
    [ "$(tags_of application)" = "$(printf '123456789012-us-west-1\tpending')" ]
    [ -z "$(calls 'iam attach-role-policy --role-name bioaf-app')" ]
}

# Review round 4, finding 9: the readback after completion is the same ownership check as the first read, so a
# group whose owner changed by then fails the install instead of being used.
@test "a group whose ownership changed by the completion readback fails the install" {
    answers n
    FAKE_UNTAG_REOWNS=999999999999-us-west-1 run bash "$REPO/install-aws.sh" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"not this installation's"* ]] || { echo "$output"; false; }
    [ -z "$(calls 'iam attach-role-policy --role-name bioaf-app')" ]
}

@test "reconcile lists the log groups and creates the missing ones only after confirmation" {
    answers n
    FAKE_EXISTING=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [[ "$output" == *"$groups_app"* && "$output" == *"$groups_work"* ]]
    [ -z "$(calls 'logs create-log-group')" ]
    answers y
    FAKE_EXISTING=1 run bash "$REPO/install-aws.sh" --reconcile-permissions </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ -n "$(calls "logs create-log-group --region us-west-1 --log-group-name $groups_work")" ]
    [ "$(line_of 'logs create-log-group')" -lt "$(line_of 'attach-role-policy --role-name bioaf-app')" ]
}

@test "the collector policy is created with the others" {
    answers n
    run bash "$REPO/install-aws.sh" </dev/null
    [ -n "$(calls 'iam create-policy --policy-name bioaf-role-workload-log-collector')" ]
    # Never attached to the app role.
    [ -z "$(calls 'iam attach-role-policy --role-name bioaf-app --policy-arn arn:aws:iam::123456789012:policy/bioaf-role-workload-log-collector')" ]
}
