# Restore MinIO objects from a ZFS snapshot

For objects that are gone from a MinIO instance, or were overwritten, and for the drill that shows it works. Each
instance's data (`tank/kube/<env>/velero`, every bucket) has a daily ZFS snapshot at 01:00 UTC, kept 14 days for prd and
7 for dev ([storage.md](../reference/storage.md)).

On disk the objects are MinIO's own format, encrypted with the instance's KMS key, so a file copied out of a snapshot
is not the object. The way back is a second, scratch MinIO on a **clone** of the snapshot. A clone copies nothing and
takes its own writes, so the live data does not change.

## 1. Start the scratch MinIO

```bash
./manage.sh minio-drill dev                                        # dry run: the snapshot, the clone, the address
./manage.sh minio-drill dev --apply                                # the newest automatic snapshot
./manage.sh minio-drill dev --snapshot auto-2026-12-17_01-00 --apply   # or a named one
```

It clones the snapshot to `tank/minio-drill-<env>` and starts the instance's own compose file on the clone as the app
`minio-drill-<env>`, on port 19000 of the instance's address. It refuses when the pool is not ONLINE, and when a drill
is already there. The command returns a few seconds before the instance answers.

The scratch instance has the live one's root login, and the users as they were at the snapshot. Its alias, as in
[rotate-minio-credentials.md](rotate-minio-credentials.md#the-laptops-aliases):

```bash
doppler run -p infrastructure -c ops --only-secrets MINIO_ROOT_USER_DEV,MINIO_ROOT_PASSWORD_DEV -- \
  sh -c 'jq -n "{url: \"https://s3-dev.w1.lv:19000\", accessKey: env.MINIO_ROOT_USER_DEV, secretKey: env.MINIO_ROOT_PASSWORD_DEV, api: \"s3v4\", path: \"auto\"}" | mc alias import drill-dev'
mc ls drill-dev
```

## 2. Read from it

**A drill** compares one object per bucket with the live one, by checksum, so nothing is written and no backup is
opened. Take an object older than the snapshot that the live store still has:

```bash
o=etcd-snapshots/msa2-dev/etcd-<stamp>.db
for a in nas-dev drill-dev; do mc cat "$a/$o" | shasum -a 256; done   # the two lines are equal
```

**A restore** copies the missing objects back. Stop what writes to that prefix first. `mc mirror` without
`--overwrite` only adds what the live side lacks. An object that is there but differs stays as it is: one of another
size gives an "Overwrite not allowed" line, one of the same size gives nothing, and the exit code is 0 both times. So
copy a damaged object back by name, with `mc cp`. Look at the `--dry-run` first (it counts the objects that the real
run will not overwrite, too):

```bash
mc mirror --dry-run drill-dev/<bucket>/<prefix>/ nas-dev/<bucket>/<prefix>/
mc mirror drill-dev/<bucket>/<prefix>/ nas-dev/<bucket>/<prefix>/
```

Then check with the consumer's own tool: a database's restore drill, the etcd snapshot's `etcdutl snapshot status`,
`litestream restore` into a scratch file.

## 3. Take it down

```bash
./manage.sh minio-drill dev --down            # dry run
./manage.sh minio-drill dev --down --apply    # the app, then the clone
mc alias remove drill-dev
```

It deletes a dataset only when ZFS says that it is a clone of that instance's data. While the clone exists, the
snapshot it came from cannot expire.

## Drills

| Date | Instance, snapshot | Result |
|---|---|---|
| 2026-12-17 | `nas-dev`, `auto-2026-12-17_01-00` | Passed. One object from each bucket with data (`etcd-snapshots`, `pocket-id-litestream`, `postgres-backups`, `postgres-backups-w1`; the other four are empty) had the live one's SHA-256, and an object that the live store had pruned since the snapshot read back at its full size. Starting took about 10 seconds; the clone and the app were gone 2 seconds after `--down --apply` |
