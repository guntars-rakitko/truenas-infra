#!/usr/bin/env bash
# setup-minio-buckets.sh — create the canonical backup buckets on both
# MinIO instances. Idempotent: re-running with the same buckets is a
# no-op. Run after a fresh MinIO bootstrap (or after editing this file).
#
# Why this exists: bucket creation was a manual `mc mb` step until
# 2026-04-29. A fresh NAS rebuild would silently leave every backup
# track (then Velero, Longhorn and SQL CronJobs; today CNPG, etcd
# snapshots, Litestream) failing with "bucket missing".
#
# Prereqs:
#   - mc installed locally (`brew install minio-mc`)
#   - the aliases `nas-prd` (https://s3-prd.w1.lv:9000) and `nas-dev`
#     (https://s3-dev.w1.lv:9000), set from the root keys in Doppler
#     `infrastructure/ops` on stdin, never with the password as an argument:
#     docs/runbooks/rotate-minio-credentials.md § The laptop's aliases
#
# Verification: `mc ls nas-{dev,prd}` lists every bucket in BUCKETS below.
# (No count here on purpose: this line said "nine" for two buckets after it
# stopped being true. CLAUDE.md § setup-minio-buckets.sh carries the count.)

set -euo pipefail

# ─── Desired state ───────────────────────────────────────────────────────────
# One bucket per backup track per cluster. Same names on both clusters
# (separation is at the alias level, not the bucket name).
ALIASES=(nas-dev nas-prd)
# longhorn, velero and pvc-backups were DELETED at the Q170S1 teardown (2026-10-06,
# kube-infra#1443): their only writers were the retired kub-* clusters, and pvc-backups'
# restic design was declined. cluster-agent was DELETED 2026-10-17, when the agent left
# the NAS: an orphan, its state.db copies were never built. Don't re-add them;
# tests/test_minio_setup_scripts.py fails if this list creates one.
BUCKETS=(
    archive              # Long-term archive, NO ILM on purpose: the final GIKS v1 database backup (2026-10-29) and anything else kept for good
    etcd-snapshots       # CronJob — talosctl etcd snapshot
    loki-chunks          # Loki — log chunks (compressed log streams + index)
    mssql-backups        # SQL Server — BACKUP DATABASE TO URL targets
    postgres-backups     # CloudNativePG — Barman Cloud Plugin WAL + base backups
    postgres-backups-w1  # CloudNativePG w1-db (web-tracker) — its OWN bucket, NOT a prefix
                         # under postgres-backups. Two reasons, both mechanical:
                         # MinIO ILM is BUCKET-WIDE (setup-minio-lifecycle.sh adds
                         # `mc ilm rule add --expire-days` with no --prefix), so a shared
                         # bucket cannot hold two retention windows; and a serverName typo
                         # then lands in the FINANCIAL chain's prefix and its retention
                         # silently prunes it. ⚠ This is an ILM boundary, NOT a credential
                         # one — the shared service user below has readwrite on s3:*.
    pocket-id-litestream # Pocket-ID — SQLite Litestream replicas (DR for OIDC IdP)
    sms-gateway-backups  # SMS-gateway appliance — nightly pg_dump of the box's smsgw+gammu DBs (box-<env>/ prefix)
)

# ─── Apply ───────────────────────────────────────────────────────────────────
for alias in "${ALIASES[@]}"; do
    if ! mc ls "$alias" >/dev/null 2>&1; then
        echo "SKIP  $alias (alias unreachable — set it up: docs/runbooks/rotate-minio-credentials.md)"
        continue
    fi

    for bucket in "${BUCKETS[@]}"; do
        if mc ls "$alias/$bucket" >/dev/null 2>&1; then
            echo "OK    $alias/$bucket (already exists)"
        else
            mc mb "$alias/$bucket" >/dev/null
            echo "OK    $alias/$bucket (created)"
        fi
    done
done

echo
echo "Verify: mc ls <alias>"
echo "Next:   ./scripts/setup-minio-users.sh   (provision service user)"
echo "        ./scripts/setup-minio-lifecycle.sh (apply ILM rules)"
