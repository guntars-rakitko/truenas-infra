#!/usr/bin/env bash
# setup-minio-users.sh — give every job (a backup, a restore drill) its MinIO user: the pair
# Doppler holds, with a policy for the job's own bucket. Idempotent. Run it after a fresh MinIO
# bootstrap, or after editing the policies.
#
#   ./scripts/setup-minio-users.sh [--dry-run] [nas-dev] [nas-prd]     (default: both)
#
# The jobs, their buckets and their Doppler names: scripts/lib/minio-jobs.sh. The clusters read
# the same pairs through DopplerSecret CRDs (the backups' since kube-infra#2108, the drills' once
# kube-infra#2294 is on that cluster), so Doppler `infrastructure/{dev,prd}` is the one copy. A NEW
# pair (a rotation, or a job that has none yet) comes from roll-minio-user.sh.
#
# It exits 1 when any job on a named instance is left without its user (a dry run: when the real
# run would leave one so). It never disables or removes a user: the ones that are no job's current
# key are listed as OTHER. It sees Doppler and MinIO, not the clusters, so an OTHER user may still
# be in use.
#
# Prereqs: mc with the aliases set up (docs/runbooks/rotate-minio-credentials.md § The laptop's
# aliases), a signed-in doppler CLI, jq.

set -euo pipefail
# shellcheck source=scripts/lib/minio-jobs.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/minio-jobs.sh"

dry=0
aliases=()
for arg in "$@"; do
    case "$arg" in
        --dry-run) dry=1 ;;
        nas-dev | nas-prd) aliases+=("$arg") ;;
        *) echo "usage: $0 [--dry-run] [nas-dev] [nas-prd]" >&2; exit 2 ;;
    esac
done
[[ ${#aliases[@]} -gt 0 ]] || aliases=(nas-dev nas-prd)
minio_need mc doppler jq || exit 1

failed=0
for alias in "${aliases[@]}"; do
    minio_instance "$alias"
    if ! users=$(minio_users "$alias" 2>/dev/null); then
        echo "ERROR $alias: cannot list the users (alias missing or instance unreachable)" >&2
        failed=1
        continue
    fi

    names=$(minio_doppler_names) || { failed=1; continue; }

    current=' ' unread=0
    for row in "${MINIO_JOBS[@]}"; do
        minio_job "${row%%|*}"
        ak='' sk=''
        if jq -e --arg a "$AK_NAME" --arg s "$SK_NAME" 'has($a) and has($s)' <<<"$names" >/dev/null; then
            if ! { ak=$(minio_doppler_get "$AK_NAME") && sk=$(minio_doppler_get "$SK_NAME"); }; then
                failed=1 unread=1
                continue
            fi
        fi
        if [[ -z "$ak" || -z "$sk" ]]; then
            echo "ERROR $alias $JOB: no pair in Doppler infrastructure/$MINIO_CFG ($AK_NAME, $SK_NAME)." >&2
            echo "      Make one: scripts/roll-minio-user.sh $alias $JOB" >&2
            failed=1
            continue
        fi
        current+="$ak "
        if (( dry )); then
            if now=$(minio_check_job_key "$alias" "$ak"); then
                echo "PLAN  $alias $JOB — user $ak, policy backup-$JOB on $BUCKET ($ACCESS); now: $now"
            else
                failed=1
            fi
        elif minio_ensure_job_user "$alias" "$ak" "$sk"; then
            echo "OK    $alias $JOB — user $ak, policy backup-$JOB on $BUCKET ($ACCESS)"
        else
            failed=1
        fi
        unset ak sk
    done

    if (( unread )); then
        echo "ERROR $alias: not every job's key could be read, so the other users are not listed" >&2
        continue
    fi
    while read -r ak policies status; do
        [[ -z "$ak" || "$current" == *" $ak "* ]] || echo "OTHER $alias — user $ak ($policies, $status) is no job's current key in Doppler; it may still be in use"
    done <<<"$users"
done

echo
echo "Verify: mc admin user list <alias>"
exit "$failed"
