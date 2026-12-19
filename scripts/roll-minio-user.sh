#!/usr/bin/env bash
# roll-minio-user.sh — give one job (a backup, a restore drill) a NEW MinIO user and put its keys in Doppler. For a
# rotation, and for a job that has no user yet. Dry run by default.
#
#   ./scripts/roll-minio-user.sh <nas-dev|nas-prd> <job> [--apply]
#
# The jobs: scripts/lib/minio-jobs.sh. With --apply it
#   1. makes a new access key and secret key, and the user with the job's policy;
#   2. checks the new key: it lists the job's own bucket, another one answers "Access Denied",
#      and a read-only job's key is refused an upload;
#   3. writes both halves into Doppler `infrastructure/{dev,prd}` in ONE write, so the cluster
#      never syncs a new access key with an old secret key.
# The job's old user stays as it is, enabled. What follows (the consumer switched and proven, the
# old user disabled, then removed) is docs/runbooks/rotate-minio-credentials.md § A job's user.
#
# The secret key is on no command line and in no output. It is in one file for the length of
# step 2: mc's config in a private temporary directory, which the exit trap removes.

set -euo pipefail
# shellcheck source=scripts/lib/minio-jobs.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/minio-jobs.sh"

usage() {
    echo "usage: $0 <nas-dev|nas-prd> <job> [--apply]" >&2
    echo "jobs: $(for row in "${MINIO_JOBS[@]}"; do printf '%s ' "${row%%|*}"; done)" >&2
    exit 2
}
[[ $# -eq 2 || ( $# -eq 3 && "$3" == --apply ) ]] || usage
alias=$1
minio_instance "$alias" || usage
minio_job "$2" || usage
apply=$(( $# == 3 ))

minio_need mc doppler jq openssl || exit 1
minio_users "$alias" >/dev/null 2>&1 \
    || { echo "ERROR $alias: cannot list the users (alias missing or instance unreachable)" >&2; exit 1; }
names=$(minio_doppler_names) || exit 1
old=''
if jq -e --arg n "$AK_NAME" 'has($n)' <<<"$names" >/dev/null; then
    old=$(minio_doppler_get "$AK_NAME") || exit 1
fi

echo "job       $JOB on $alias, bucket $BUCKET ($ACCESS)"
echo "new user  policy backup-$JOB"
echo "Doppler   infrastructure/$MINIO_CFG: $AK_NAME + $SK_NAME, $([[ -n "$old" ]] && echo "replacing the pair of $old" || echo "new names")"
if (( ! apply )); then
    echo "Dry run: nothing was written. Add --apply."
    exit 0
fi

umask 077
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

ak=$(openssl rand -hex 10 | tr a-f A-F)
sk=$(openssl rand -hex 20)
[[ ${#ak} -eq 20 && ${#sk} -eq 40 ]] || { echo "ERROR: openssl made no key" >&2; exit 1; }

drop_new_user() {
    mc admin user remove "$alias" "$ak" >/dev/null 2>&1 \
        || echo "      The new user $ak may still exist: mc admin user remove $alias $ak" >&2
}

TMPDIR=$tmp minio_ensure_job_user "$alias" "$ak" "$sk" || { drop_new_user; exit 1; }
echo "OK    user $ak made, policy backup-$JOB"

# Only "Access Denied" is a refusal: `mc ls` also fails on a host it cannot reach, and on an
# alias it does not know it reads a local directory of that name.
for row in "${MINIO_JOBS[@]}"; do
    other=$(cut -d'|' -f2 <<<"$row")
    [[ "$other" == "$BUCKET" ]] || break
done
printf '{"url": "%s", "accessKey": "%s", "secretKey": "%s", "api": "s3v4", "path": "auto"}' "$MINIO_URL" "$ak" "$sk" \
    | MC_CONFIG_DIR="$tmp/mc" mc alias import new >/dev/null \
    || { echo "ERROR: could not set up the check of the new key" >&2; drop_new_user; exit 1; }
if ! MC_CONFIG_DIR="$tmp/mc" mc ls "new/$BUCKET" >/dev/null; then
    echo "ERROR: the new key cannot list $BUCKET. Doppler is unchanged." >&2
    drop_new_user
    exit 1
fi
if said=$(MC_CONFIG_DIR="$tmp/mc" mc ls "new/$other" 2>&1 >/dev/null) || [[ "$said" != *"Access Denied"* ]]; then
    echo "ERROR: listing $other with the new key was not refused with Access Denied. Doppler is unchanged." >&2
    drop_new_user
    exit 1
fi
echo "OK    the new key lists $BUCKET; $other answers Access Denied"
# mc words a refused upload differently from a refused list.
if [[ "$ACCESS" == r ]]; then
    probe="$BUCKET/roll-minio-user-write-check-$ak"
    if said=$(MC_CONFIG_DIR="$tmp/mc" mc pipe "new/$probe" 2>&1 >/dev/null </dev/null); then
        echo "ERROR: the new key may write to $BUCKET, and $JOB only reads. Doppler is unchanged." >&2
        mc rm "$alias/$probe" >/dev/null || echo "      Remove $alias/$probe by hand." >&2
        drop_new_user
        exit 1
    elif [[ "$said" != *"Insufficient permissions"* ]]; then
        echo "ERROR: an upload to $BUCKET with the new key was not refused for its permissions. Doppler is unchanged." >&2
        echo "      If $alias/$probe exists (an empty object), remove it by hand." >&2
        drop_new_user
        exit 1
    fi
    echo "OK    the new key is refused an upload to $BUCKET"
fi
rm -rf "$tmp/mc"

# `upload` sets only the keys it is given. --silent and >/dev/null: it prints the config's values.
if ! printf '{"%s": "%s", "%s": "%s"}' "$AK_NAME" "$ak" "$SK_NAME" "$sk" \
    | doppler secrets upload /dev/stdin --project infrastructure --config "$MINIO_CFG" --silent >/dev/null; then
    echo "ERROR: the Doppler write failed, or its answer got lost. The new user stays, because Doppler may name it." >&2
    echo "      Read $AK_NAME (infrastructure/$MINIO_CFG): unless it is $ak, run mc admin user remove $alias $ak" >&2
    exit 1
fi
unset sk
now=$(doppler secrets get "$AK_NAME" --project infrastructure --config "$MINIO_CFG" --plain) || now='unreadable'
[[ "$now" == "$ak" ]] || { echo "ERROR: Doppler's $AK_NAME is '$now' after the write, not $ak" >&2; exit 1; }
echo "OK    Doppler infrastructure/$MINIO_CFG names the new pair"
echo
echo "Next, in docs/runbooks/rotate-minio-credentials.md § A job's user: prove $JOB on the new key."
if [[ -n "$old" ]]; then
    has=$(minio_user_policies "$alias" "$old") || has='unknown'
    case "$has" in
        absent) ;;
        "backup-$JOB")
            echo "Only then:"
            echo "  mc admin user disable $alias $old" ;;
        *) echo "Leave the old key's user $old enabled: its policy is '$has', so other jobs may use it." ;;
    esac
fi
