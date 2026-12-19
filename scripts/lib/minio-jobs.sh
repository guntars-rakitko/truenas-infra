# shellcheck shell=bash
# minio-jobs.sh — the backup jobs and restore drills that use MinIO, and the one user each of
# them has.
# Sourced by setup-minio-users.sh and roll-minio-user.sh; it runs nothing by itself.
# tests/test_minio_users.py holds the table, the policies and how the keys travel.
#
# One row per job, the same on both instances:
#   <job>|<bucket>|<access>|<Doppler access-key name>|<Doppler secret-key name>
#
# access: rwd  read, write, delete: the client prunes its own bucket (Barman's retention,
#              Litestream's)
#         rw   read and write: nothing the job runs deletes (MinIO's lifecycle rule expires
#              etcd-snapshots)
#         r    read: a restore drill, which only restores
#
# The pair lives in Doppler `infrastructure/{dev,prd}`, where the cluster reads it too: the
# backups' since kube-infra#2108, a drill's once kube-infra#2294 is on its cluster.
# The user's access key is the first value, its policy is `backup-<job>`.
MINIO_JOBS=(
    "giks-db|postgres-backups|rwd|KUBE_MINIO_GIKS_DB_ACCESS_KEY_ID|KUBE_MINIO_GIKS_DB_SECRET_ACCESS_KEY"
    "w1-db|postgres-backups-w1|rwd|KUBE_MINIO_W1_DB_ACCESS_KEY_ID|KUBE_MINIO_W1_DB_SECRET_ACCESS_KEY"
    "etcd-backup|etcd-snapshots|rw|KUBE_MINIO_ETCD_BACKUP_ACCESS_KEY_ID|KUBE_MINIO_ETCD_BACKUP_SECRET_ACCESS_KEY"
    "pocket-id|pocket-id-litestream|rwd|KUBE_POCKET_ID_LITESTREAM_ACCESS_KEY|KUBE_POCKET_ID_LITESTREAM_SECRET_KEY"
    "giks-drill|postgres-backups|r|KUBE_MINIO_GIKS_DRILL_ACCESS_KEY_ID|KUBE_MINIO_GIKS_DRILL_SECRET_ACCESS_KEY"
    "w1-drill|postgres-backups-w1|r|KUBE_MINIO_W1_DRILL_ACCESS_KEY_ID|KUBE_MINIO_W1_DRILL_SECRET_ACCESS_KEY"
)

# <alias> → its Doppler config and its S3 endpoint
minio_instance() {
    # shellcheck disable=SC2034  # read by the scripts that source this file
    case "$1" in
        nas-dev) MINIO_CFG=dev MINIO_URL=https://s3-dev.w1.lv:9000 ;;
        nas-prd) MINIO_CFG=prd MINIO_URL=https://s3-prd.w1.lv:9000 ;;
        *) return 1 ;;
    esac
}

# <job> → JOB, BUCKET, ACCESS, AK_NAME, SK_NAME
minio_job() {
    local row
    for row in "${MINIO_JOBS[@]}"; do
        if [[ "${row%%|*}" == "$1" ]]; then
            # shellcheck disable=SC2034  # read by the scripts that source this file
            IFS='|' read -r JOB BUCKET ACCESS AK_NAME SK_NAME <<<"$row"
            return 0
        fi
    done
    return 1
}

# <bucket> <access>: the policy document. Object actions on the one bucket, plus the bucket
# reads S3 clients need (list, locate, and for a job that writes, list unfinished uploads). `r`
# is what Barman's restore and WAL fetch use, and no more. No `kms:` action: the server encrypts
# and decrypts for these users without one, in a bucket with SSE-S3 set and in one AIStor
# encrypts by itself (tested with mc, Barman and Litestream on the pinned release, 2026-12-17;
# repeat it when that release moves).
minio_policy_json() {
    local bucket=$1 on_bucket='"s3:GetBucketLocation", "s3:ListBucket"' on_objects='"s3:GetObject"'
    case "$2" in
        r) ;;
        rw | rwd)
            on_bucket+=', "s3:ListBucketMultipartUploads"'
            on_objects+=', "s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"'
            [[ "$2" == rw ]] || on_objects+=', "s3:DeleteObject"' ;;
        *) echo "ERROR: no such access: '$2'" >&2; return 1 ;;
    esac
    cat <<JSON
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [${on_bucket}],
      "Resource": ["arn:aws:s3:::${bucket}"]
    },
    {
      "Effect": "Allow",
      "Action": [${on_objects}],
      "Resource": ["arn:aws:s3:::${bucket}/*"]
    }
  ]
}
JSON
}

# <alias>: "<access key> <policies> <status>" per user; "-" for a user with no policy
minio_users() {
    local out
    out=$(mc admin user list "$1" --json) || return 1
    [[ -z "$out" ]] || jq -r '[.accessKey, (.policyName // "" | if . == "" then "-" else . end), .userStatus] | join(" ")' <<<"$out"
}

# <alias> <access key>: its policies, "-" for none, "absent" when there is no such user
minio_user_policies() {
    local users ak policies _status
    users=$(minio_users "$1") || return 1
    while read -r ak policies _status; do
        [[ "$ak" == "$2" ]] && { echo "$policies"; return 0; }
    done <<<"$users"
    echo absent
}

# <alias> <access key>, after minio_job: may this job have this key? Prints the user's policies as
# minio_user_policies does. A key that already belongs to a user with another policy is refused:
# `attach` ADDS a policy, so the user would keep the other one.
minio_check_job_key() {
    local alias=$1 ak=$2 has
    has=$(minio_user_policies "$alias" "$ak") || { echo "ERROR $alias $JOB: cannot list the users" >&2; return 1; }
    case "$has" in
        absent | - | "backup-${JOB}") echo "$has" ;;
        *)
            echo "ERROR $alias $JOB: the key in Doppler ($ak) belongs to a user with the policy '$has'." >&2
            echo "      Give the job its own user: scripts/roll-minio-user.sh $alias $JOB" >&2
            return 1 ;;
    esac
}

# <alias> <access key> <secret key>, after minio_job: make sure the user exists and has exactly
# the job's policy. The secret key goes on stdin, where `mc admin user add` asks for it: as an
# argument it would show in `ps` (printf is a shell builtin, so it has no command line).
minio_ensure_job_user() {
    local alias=$1 ak=$2 sk=$3 policy="backup-${JOB}" has file
    has=$(minio_check_job_key "$alias" "$ak") || return 1
    file=$(mktemp) || return 1
    if ! minio_policy_json "$BUCKET" "$ACCESS" >"$file" || ! mc admin policy create "$alias" "$policy" "$file" >/dev/null; then
        rm -f "$file"
        echo "ERROR $alias $JOB: could not write the policy $policy" >&2
        return 1
    fi
    rm -f "$file"
    printf '%s\n%s\n' "$ak" "$sk" | mc admin user add "$alias" >/dev/null \
        || { echo "ERROR $alias $JOB: could not add the user" >&2; return 1; }
    if [[ "$has" != "$policy" ]]; then
        mc admin policy attach "$alias" "$policy" --user "$ak" >/dev/null \
            || { echo "ERROR $alias $JOB: could not attach $policy to $ak" >&2; return 1; }
    fi
    has=$(minio_user_policies "$alias" "$ak") || has='unknown'
    [[ "$has" == "$policy" ]] \
        || { echo "ERROR $alias $JOB: the user $ak has the policy '$has', not exactly '$policy'" >&2; return 1; }
}

# <tool>...: every one on PATH, and a signed-in Doppler
minio_need() {
    local tool
    for tool in "$@"; do
        command -v "$tool" >/dev/null 2>&1 || { echo "ERROR: $tool is not installed" >&2; return 1; }
    done
    doppler whoami >/dev/null 2>&1 || { echo "ERROR: doppler CLI not signed in. Run 'doppler login' first." >&2; return 1; }
}

# After minio_instance: the names Doppler holds for it, as JSON. Asked first, so that a name that
# is absent and a read that failed are told apart.
minio_doppler_names() {
    doppler secrets --only-names --project infrastructure --config "$MINIO_CFG" --json \
        || { echo "ERROR: cannot read Doppler infrastructure/$MINIO_CFG" >&2; return 1; }
}

# <name>: its value, after minio_instance
minio_doppler_get() {
    doppler secrets get "$1" --project infrastructure --config "$MINIO_CFG" --plain \
        || { echo "ERROR: cannot read $1 from Doppler infrastructure/$MINIO_CFG" >&2; return 1; }
}
