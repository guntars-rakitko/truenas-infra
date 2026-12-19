"""Guard tests for scripts/{setup-minio-users,roll-minio-user}.sh and scripts/lib/minio-jobs.sh.

Each job (a backup, a restore drill) has its own MinIO user, whose policy names that job's bucket and object
actions only. What these tests hold:

- the policies: one bucket each, no bucket configuration rights, no delete for a job that
  never deletes, no write for a job that only reads, no built-in policy attached;
- the keys: never on a command line, never printed, both halves in one Doppler write;
- the roll: a new user is checked before Doppler names it, and the old one is left alone.

`mc` and `doppler` are stubs. PATH holds only the stub directory and /usr/bin:/bin, every run
first checks that both names resolve to the stubs, and MC_CONFIG_DIR points at an empty
directory. NOTHING here reaches a MinIO or Doppler.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_minio_setup_scripts import BUCKETS_SH, _targets
from tests.test_minio_setup_scripts import _run as run_setup_script

REPO = Path(__file__).resolve().parents[1]
USERS_SH = REPO / "scripts" / "setup-minio-users.sh"
ROLL_SH = REPO / "scripts" / "roll-minio-user.sh"
JOBS_LIB = REPO / "scripts" / "lib" / "minio-jobs.sh"

# job: (bucket, access, Doppler access-key name, Doppler secret-key name)
JOBS = {
    "giks-db": (
        "postgres-backups", "rwd",
        "KUBE_MINIO_GIKS_DB_ACCESS_KEY_ID", "KUBE_MINIO_GIKS_DB_SECRET_ACCESS_KEY",
    ),
    "w1-db": (
        "postgres-backups-w1", "rwd",
        "KUBE_MINIO_W1_DB_ACCESS_KEY_ID", "KUBE_MINIO_W1_DB_SECRET_ACCESS_KEY",
    ),
    "etcd-backup": (
        "etcd-snapshots", "rw",
        "KUBE_MINIO_ETCD_BACKUP_ACCESS_KEY_ID", "KUBE_MINIO_ETCD_BACKUP_SECRET_ACCESS_KEY",
    ),
    "pocket-id": (
        "pocket-id-litestream", "rwd",
        "KUBE_POCKET_ID_LITESTREAM_ACCESS_KEY", "KUBE_POCKET_ID_LITESTREAM_SECRET_KEY",
    ),
    "giks-drill": (
        "postgres-backups", "r",
        "KUBE_MINIO_GIKS_DRILL_ACCESS_KEY_ID", "KUBE_MINIO_GIKS_DRILL_SECRET_ACCESS_KEY",
    ),
    "w1-drill": (
        "postgres-backups-w1", "r",
        "KUBE_MINIO_W1_DRILL_ACCESS_KEY_ID", "KUBE_MINIO_W1_DRILL_SECRET_ACCESS_KEY",
    ),
}
READ_ONLY = [job for job, (_b, access, *_n) in JOBS.items() if access == "r"]
INSTANCES = {"nas-dev": "dev", "nas-prd": "prd"}
READS = ({"s3:GetBucketLocation", "s3:ListBucket"}, {"s3:GetObject"})
WRITES = (
    READS[0] | {"s3:ListBucketMultipartUploads"},
    READS[1] | {"s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"},
)
# access: (the bucket's actions, its objects' actions)
ACTIONS = {"r": READS, "rw": WRITES, "rwd": (WRITES[0], WRITES[1] | {"s3:DeleteObject"})}

# A MinIO with state: users/<alias>/<access key> holds that user's policies, comma-separated.
# Every call is logged with the keys it read on stdin.
#   STUB_LS_OWN_DENIED  non-empty: the new key cannot list its own bucket
#   STUB_LS_OTHER  what `mc ls new/<a bucket the new key must not see>` does:
#                  denied (default) | allowed | unreachable
#   STUB_PIPE      what `mc pipe new/<its own bucket>/<key>` does: denied (default) | allowed | unreachable
#   STUB_UNREACHABLE  aliases whose `mc ls` and `mc admin` calls fail
MC = r"""#!/bin/bash
echo "mc $*" >> "$STUB_LOG"
db="$STUB_STATE/users"
down() { case " ${STUB_UNREACHABLE:-} " in *" $1 "*) echo "connection refused" >&2; exit 1 ;; esac; }
case "$1 $2" in
  "ls new/"*)
    b=${2#new/}; own=$(cat "$STUB_STATE/own-bucket" 2>/dev/null)
    [ "$b" = "$own" ] && [ -z "${STUB_LS_OWN_DENIED:-}" ] && { echo "[2026-01-01] 0B x/"; exit 0; }
    case "${STUB_LS_OTHER:-denied}" in
      allowed) echo "[2026-01-01] 0B y/"; exit 0 ;;
      unreachable) echo "mc: <ERROR> dial tcp: connection refused." >&2; exit 1 ;;
      *) echo "mc: <ERROR> Unable to list folder. Access Denied." >&2; exit 1 ;;
    esac ;;
  "pipe new/"*)
    cat >/dev/null
    case "${STUB_PIPE:-denied}" in
      allowed) echo "0 bytes -> $2"; exit 0 ;;
      unreachable) echo "mc: <ERROR> dial tcp: connection refused." >&2; exit 1 ;;
      *) echo "mc: <ERROR> Unable to write to one or more targets. Insufficient permissions to access this path." >&2; exit 1 ;;
    esac ;;
  "ls "*) down "$2"; exit 0 ;;
  "rm "*) exit 0 ;;
  "alias import") [ "$3" = new ] && { cat > "$STUB_STATE/alias.json"; mkdir -p "$MC_CONFIG_DIR"
    cp "$STUB_STATE/alias.json" "$MC_CONFIG_DIR/config.json"; echo "$MC_CONFIG_DIR" > "$STUB_STATE/mc-dir"; exit 0; } ;;
  "admin user")
    down "$4"
    case "$3" in
      list)
        for f in "$db/$4"/*; do [ -e "$f" ] || continue
          printf '{"status":"success","accessKey":"%s","policyName":"%s","userStatus":"enabled"}\n' \
            "$(basename "$f")" "$(cat "$f")"; done; exit 0 ;;
      add)
        [ -z "${5:-}" ] || { echo "UNEXPECTED keys as arguments" >> "$STUB_LOG"; exit 98; }
        read -r ak; read -r sk; echo "stdin $ak $sk" >> "$STUB_LOG"
        mkdir -p "$db/$4"; touch "$db/$4/$ak"; exit 0 ;;
      remove) rm "$db/$4/$5"; exit 0 ;;
    esac ;;
  "admin policy")
    down "$4"
    case "$3" in
      create) mkdir -p "$STUB_STATE/policies/$4"; cp "$6" "$STUB_STATE/policies/$4/$5"; exit 0 ;;
      attach)
        [ "$6" = --user ] || exit 98
        f="$db/$4/$7"; [ -e "$f" ] || exit 1
        case ",$(cat "$f")," in
          *",$5,"*) echo "the policy change is already in effect" >&2; exit 1 ;; ",,") printf '%s' "$5" > "$f" ;; *) printf ',%s' "$5" >> "$f" ;;
        esac
        jq -r '.Statement[0].Resource[0] | sub("arn:aws:s3:::"; "")' \
          "$STUB_STATE/policies/$4/$5" > "$STUB_STATE/own-bucket"
        exit 0 ;;
    esac ;;
esac
echo "UNEXPECTED mc $*" >> "$STUB_LOG"
exit 98
"""

# A Doppler with state: doppler/<config>/<NAME> holds a value.
#   STUB_DOPPLER_DOWN   space-separated subcommands that fail: names | get | upload
DOPPLER = r"""#!/bin/bash
echo "doppler $*" >> "$STUB_LOG"
args=("$@"); cfg=; proj=
for ((i = 0; i < $#; i++)); do
  [ "${args[i]}" = --config ] && cfg=${args[i+1]}
  [ "${args[i]}" = --project ] && proj=${args[i+1]}
done
down() { case " ${STUB_DOPPLER_DOWN:-} " in *" $1 "*) echo "doppler: no network" >&2; exit 1 ;; esac; }
[ "$1" = whoami ] && exit 0
d="$STUB_STATE/doppler/$cfg"
[ "$proj" = infrastructure ] && [ -n "$cfg" ] || { echo "UNEXPECTED doppler $*" >> "$STUB_LOG"; exit 97; }
case "$1 $2" in
  "secrets --only-names")
    down names; ls "$d" 2>/dev/null | jq -Rn '[inputs | {(.): {}}] | add // {}'; exit 0 ;;
  "secrets get")
    down get; [ -e "$d/$3" ] || { echo "Could not find requested secret" >&2; exit 1; }
    cat "$d/$3"; exit 0 ;;
  "secrets upload")
    down upload; [ "$3" = /dev/stdin ] || exit 97
    [ ! -e "$(cat "$STUB_STATE/mc-dir" 2>/dev/null)/config.json" ] || echo "UNEXPECTED mc config still there" >> "$STUB_LOG"
    mkdir -p "$d"; body=$(cat); echo "upload $(jq -r 'keys | join(" ")' <<<"$body")" >> "$STUB_LOG"
    for k in $(jq -r 'keys[]' <<<"$body"); do jq -rj --arg k "$k" '.[$k]' <<<"$body" > "$d/$k"; done
    echo "a table with every value: $body"; exit 0 ;;
esac
echo "UNEXPECTED doppler $*" >> "$STUB_LOG"
exit 97
"""


class World:
    """The stubs' state and one run's result."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.state = tmp / "state"
        self.state.mkdir()
        self.log = tmp / "calls.log"
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, body in (("mc", MC), ("doppler", DOPPLER)):
            (self.bin / name).write_text(body, encoding="utf-8")
            (self.bin / name).chmod(0o755)

    def secret(self, cfg: str, name: str, value: str) -> None:
        d = self.state / "doppler" / cfg
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(value, encoding="utf-8")

    def doppler(self, cfg: str) -> dict[str, str]:
        d = self.state / "doppler" / cfg
        return {f.name: f.read_text() for f in d.iterdir()} if d.exists() else {}

    def user(self, alias: str, ak: str, policies: str) -> None:
        d = self.state / "users" / alias
        d.mkdir(parents=True, exist_ok=True)
        (d / ak).write_text(policies, encoding="utf-8")

    def users(self, alias: str) -> dict[str, str]:
        d = self.state / "users" / alias
        return {f.name: f.read_text() for f in d.iterdir()} if d.exists() else {}

    def policy(self, alias: str, name: str) -> dict:
        return json.loads((self.state / "policies" / alias / name).read_text())

    def seed_pairs(self, *configs: str) -> None:
        for cfg in configs:
            for job, (_b, _a, ak, sk) in JOBS.items():
                self.secret(cfg, ak, f"AK-{cfg}-{job}")
                self.secret(cfg, sk, f"SECRET-{cfg}-{job}")

    def run(self, script: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        path = f"{self.bin}:/usr/bin:/bin"
        # The operator's real CLIs must be out of reach (a wrong stub directory once was not).
        for tool in ("mc", "doppler"):
            assert shutil.which(tool, path=path) == str(self.bin / tool)
        self.log.write_text("", encoding="utf-8")
        (self.tmp / "mc-config").mkdir(exist_ok=True)
        (self.tmp / "tmp").mkdir(exist_ok=True)
        bash = shutil.which("bash")
        assert bash, "bash not found"
        return subprocess.run(
            [bash, str(script), *args],
            env={
                "PATH": path, "HOME": str(self.tmp), "TMPDIR": str(self.tmp / "tmp"),
                "MC_CONFIG_DIR": str(self.tmp / "mc-config"),
                "STUB_LOG": str(self.log), "STUB_STATE": str(self.state), **env,
            },
            capture_output=True, text=True, timeout=60, check=False,
        )

    @property
    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()

    def writes(self) -> list[str]:
        """Every logged call that changes MinIO or Doppler."""
        return [
            c for c in self.calls
            if re.match(r"mc admin (user (add|remove|disable|enable)|policy (create|attach|detach))", c)
            or re.match(r"doppler secrets (upload|set|delete)", c)
        ]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _unexpected(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("UNEXPECTED")]


# ─── setup-minio-users.sh ────────────────────────────────────────────────────


def test_each_job_gets_its_own_user_with_its_own_policy(world: World) -> None:
    world.seed_pairs("dev", "prd")
    proc = world.run(USERS_SH)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _unexpected(world.calls) == []
    for alias, cfg in INSTANCES.items():
        assert world.users(alias) == {f"AK-{cfg}-{job}": f"backup-{job}" for job in JOBS}


def test_an_unknown_access_kind_gets_no_policy() -> None:
    proc = subprocess.run(
        ["/bin/bash", "-c", 'source "$1"; minio_policy_json some-bucket rx', "-", str(JOBS_LIB)],
        capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, check=False)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "no such access: 'rx'" in proc.stderr


@pytest.mark.parametrize("job", JOBS)
def test_a_policy_names_one_bucket_and_object_actions_only(world: World, job: str) -> None:
    world.seed_pairs("dev")
    proc = world.run(USERS_SH, "nas-dev")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    bucket, access, _ak, _sk = JOBS[job]
    on_bucket, on_objects = world.policy("nas-dev", f"backup-{job}")["Statement"]
    assert on_bucket["Resource"] == [f"arn:aws:s3:::{bucket}"]
    assert set(on_bucket["Action"]) == ACTIONS[access][0]
    assert on_objects["Resource"] == [f"arn:aws:s3:::{bucket}/*"]
    assert set(on_objects["Action"]) == ACTIONS[access][1]
    assert {on_bucket["Effect"], on_objects["Effect"]} == {"Allow"}


def test_every_job_bucket_is_one_the_buckets_script_creates(tmp_path: Path) -> None:
    proc, calls = run_setup_script(BUCKETS_SH, tmp_path, buckets_exist=False)
    assert proc.returncode == 0, proc.stderr
    created = {t.split("/", 1)[1] for t in _targets(calls, "mc mb ")}
    assert {bucket for bucket, *_ in JOBS.values()} <= created


def test_the_keys_go_to_mc_on_stdin_and_are_never_printed(world: World) -> None:
    # As arguments the secret key shows in `ps` to every user of the machine while mc runs.
    world.seed_pairs("dev", "prd")
    proc = world.run(USERS_SH)
    for cfg in INSTANCES.values():
        for job in JOBS:
            sk = f"SECRET-{cfg}-{job}"
            assert f"stdin AK-{cfg}-{job} {sk}" in world.calls
            assert not [c for c in world.calls if sk in c and not c.startswith("stdin ")]
            assert sk not in proc.stdout + proc.stderr


def test_an_instance_argument_leaves_the_other_instance_alone(world: World) -> None:
    world.seed_pairs("dev", "prd")
    assert world.run(USERS_SH, "nas-dev").returncode == 0
    assert world.users("nas-prd") == {}
    assert not [c for c in world.calls if "nas-prd" in c or "--config prd" in c]


def test_a_key_that_belongs_to_a_user_with_another_policy_is_refused(world: World) -> None:
    world.seed_pairs("dev")
    world.user("nas-dev", "AK-dev-pocket-id", "other-policy")
    proc = world.run(USERS_SH, "nas-dev")
    assert proc.returncode == 1
    assert world.users("nas-dev")["AK-dev-pocket-id"] == "other-policy"
    assert "stdin AK-dev-pocket-id SECRET-dev-pocket-id" not in world.calls
    assert "pocket-id" in proc.stderr and "other-policy" in proc.stderr
    # The others are still set up.
    assert world.users("nas-dev")["AK-dev-giks-db"] == "backup-giks-db"


def test_a_job_without_a_key_in_doppler_is_an_error_not_a_skip(world: World) -> None:
    world.seed_pairs("dev")
    (world.state / "doppler" / "dev" / JOBS["w1-db"][3]).unlink()
    proc = world.run(USERS_SH, "nas-dev")
    assert proc.returncode == 1
    assert "w1-db" in proc.stderr
    assert set(world.users("nas-dev")) == {f"AK-dev-{job}" for job in JOBS if job != "w1-db"}


@pytest.mark.parametrize("down", ["names", "get"])
def test_a_failed_doppler_read_is_not_a_missing_pair(world: World, down: str) -> None:
    # Advice to make a new pair, or a list of users "no job" has, would be wrong here.
    world.seed_pairs("dev")
    world.user("nas-dev", "AK-dev-giks-db", "backup-giks-db")
    proc = world.run(USERS_SH, "nas-dev", STUB_DOPPLER_DOWN=down)
    assert proc.returncode == 1
    assert "cannot read" in proc.stderr and "no pair" not in proc.stderr
    assert "OTHER" not in proc.stdout and "roll-minio-user" not in proc.stderr
    assert world.writes() == []


def test_an_unreachable_instance_is_an_error(world: World) -> None:
    world.seed_pairs("dev", "prd")
    proc = world.run(USERS_SH, STUB_UNREACHABLE="nas-prd")
    assert proc.returncode == 1
    assert "nas-prd" in proc.stderr
    assert len(world.users("nas-dev")) == len(JOBS)


def test_users_dry_run_writes_nothing(world: World) -> None:
    world.seed_pairs("dev")
    proc = world.run(USERS_SH, "--dry-run", "nas-dev")
    assert proc.returncode == 0, proc.stderr
    assert world.writes() == []
    for job in JOBS:
        assert job in proc.stdout


def test_users_dry_run_says_what_the_real_run_would_refuse(world: World) -> None:
    world.seed_pairs("dev")
    world.user("nas-dev", "AK-dev-pocket-id", "other-policy")
    proc = world.run(USERS_SH, "--dry-run", "nas-dev")
    assert proc.returncode == 1
    assert "pocket-id" in proc.stderr and "other-policy" in proc.stderr
    assert world.writes() == []


def test_it_names_the_users_that_are_no_jobs_current_key(world: World) -> None:
    world.seed_pairs("dev")
    world.user("nas-dev", "AKOLD", "backup-giks-db")
    proc = world.run(USERS_SH, "nas-dev")
    assert proc.returncode == 0, proc.stderr
    (line,) = [line for line in proc.stdout.splitlines() if line.startswith("OTHER")]
    # The script sees Doppler and MinIO, not the clusters: it cannot say that nothing uses the key.
    assert "AKOLD" in line and "may still be in use" in line
    assert world.users("nas-dev")["AKOLD"] == "backup-giks-db"


# ─── roll-minio-user.sh ──────────────────────────────────────────────────────


def test_roll_is_a_dry_run_by_default(world: World) -> None:
    world.seed_pairs("dev")
    proc = world.run(ROLL_SH, "nas-dev", "giks-db")
    assert proc.returncode == 0, proc.stderr
    assert world.writes() == []
    assert "dry run" in proc.stdout.lower()


@pytest.mark.parametrize("job", JOBS)
def test_roll_makes_a_user_checks_it_and_writes_both_halves_at_once(world: World, job: str) -> None:
    world.seed_pairs("dev", "prd")
    _b, _a, ak_name, sk_name = JOBS[job]
    world.user("nas-dev", f"AK-dev-{job}", f"backup-{job}")
    before = world.doppler("dev")
    proc = world.run(ROLL_SH, "nas-dev", job, "--apply")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _unexpected(world.calls) == []

    after = world.doppler("dev")
    ak, sk = after[ak_name], after[sk_name]
    assert re.fullmatch(r"[A-Z0-9]{20}", ak) and re.fullmatch(r"[A-Za-z0-9]{40}", sk)
    assert {k: v for k, v in after.items() if before[k] != v} == {ak_name: ak, sk_name: sk}
    assert world.users("nas-dev") == {f"AK-dev-{job}": f"backup-{job}", ak: f"backup-{job}"}
    assert [c for c in world.calls if c.startswith("upload ")] == [f"upload {' '.join(sorted((ak_name, sk_name)))}"]

    # The check comes before Doppler names the key.
    order = [next(i for i, c in enumerate(world.calls) if c.startswith(p))
             for p in ("mc admin user add", "mc admin policy attach", "mc ls new/", "doppler secrets upload")]
    assert order == sorted(order)
    # The secret key: on stdin only, and in neither the output nor a file left behind.
    assert not [c for c in world.calls if sk in c and not c.startswith("stdin ")]
    assert sk not in proc.stdout + proc.stderr
    assert list((world.tmp / "tmp").iterdir()) == []
    # prd is another instance.
    assert world.users("nas-prd") == {}


def test_roll_works_for_a_job_that_has_no_key_yet(world: World) -> None:
    world.secret("dev", "UNRELATED", "x")
    proc = world.run(ROLL_SH, "nas-dev", "w1-db", "--apply")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert set(world.doppler("dev")) == {"UNRELATED", *JOBS["w1-db"][2:]}


def test_roll_never_disables_or_removes_the_old_user(world: World) -> None:
    world.seed_pairs("dev")
    world.user("nas-dev", "AK-dev-giks-db", "backup-giks-db")
    proc = world.run(ROLL_SH, "nas-dev", "giks-db", "--apply")
    assert proc.returncode == 0, proc.stderr
    assert not [c for c in world.calls if re.match(r"mc admin user (remove|disable)", c)]
    assert "mc admin user disable nas-dev AK-dev-giks-db" in proc.stdout


@pytest.mark.parametrize(("policy", "shared"), [("backup-pocket-id", False), ("other-policy", True)])
def test_roll_says_to_disable_the_old_user_only_when_it_is_this_jobs_alone(
        world: World, policy: str, shared: bool) -> None:
    world.seed_pairs("dev")
    world.user("nas-dev", "AK-dev-pocket-id", policy)
    proc = world.run(ROLL_SH, "nas-dev", "pocket-id", "--apply")
    assert proc.returncode == 0, proc.stderr
    assert ("mc admin user disable nas-dev AK-dev-pocket-id" in proc.stdout) is not shared
    assert ("other jobs may use it" in proc.stdout) is shared


def test_roll_stops_before_doppler_when_the_new_key_cannot_list_its_own_bucket(world: World) -> None:
    world.seed_pairs("dev")
    before = world.doppler("dev")
    proc = world.run(ROLL_SH, "nas-dev", "giks-db", "--apply", STUB_LS_OWN_DENIED="1")
    assert proc.returncode == 1
    assert world.doppler("dev") == before
    assert world.users("nas-dev") == {}


@pytest.mark.parametrize("other", ["allowed", "unreachable"])
def test_roll_stops_before_doppler_when_the_other_bucket_is_not_refused(world: World, other: str) -> None:
    # Only "Access Denied" is a refusal: a name that does not resolve fails `mc ls` as well.
    world.seed_pairs("dev")
    before = world.doppler("dev")
    proc = world.run(ROLL_SH, "nas-dev", "giks-db", "--apply", STUB_LS_OTHER=other)
    assert proc.returncode == 1
    assert world.doppler("dev") == before
    assert world.users("nas-dev") == {}, "the unused new user stays behind"


@pytest.mark.parametrize("job", JOBS)
def test_roll_tries_a_write_with_a_read_only_key_and_with_no_other(world: World, job: str) -> None:
    world.seed_pairs("dev")
    proc = world.run(ROLL_SH, "nas-dev", job, "--apply")
    assert proc.returncode == 0, proc.stderr
    tried = [c for c in world.calls if c.startswith("mc pipe ")]
    assert bool(tried) is (job in READ_ONLY)
    assert all(c.startswith(f"mc pipe new/{JOBS[job][0]}/") for c in tried)
    assert not [c for c in world.calls if c.startswith("mc rm ")]


@pytest.mark.parametrize("pipe", ["allowed", "unreachable"])
@pytest.mark.parametrize("job", READ_ONLY)
def test_roll_stops_before_doppler_when_a_read_only_key_is_not_refused_a_write(
        world: World, job: str, pipe: str) -> None:
    world.seed_pairs("dev")
    before = world.doppler("dev")
    proc = world.run(ROLL_SH, "nas-dev", job, "--apply", STUB_PIPE=pipe)
    assert proc.returncode == 1
    assert world.doppler("dev") == before
    assert world.users("nas-dev") == {}, "the unused new user stays behind"
    # What the key could write, and nothing else, is taken out of the bucket again.
    (tried,) = [c.split()[2] for c in world.calls if c.startswith("mc pipe ")]
    removed = [c for c in world.calls if c.startswith("mc rm ")]
    assert removed == ([f"mc rm {tried.replace('new/', 'nas-dev/', 1)}"] if pipe == "allowed" else [])


def test_roll_keeps_the_new_user_when_the_doppler_write_fails(world: World) -> None:
    # A write that timed out may have landed: removing the user could then break the job.
    world.seed_pairs("dev")
    proc = world.run(ROLL_SH, "nas-dev", "giks-db", "--apply", STUB_DOPPLER_DOWN="upload")
    assert proc.returncode == 1
    assert list(world.users("nas-dev").values()) == ["backup-giks-db"]
    assert "Doppler" in proc.stderr


def test_roll_writes_nothing_when_doppler_cannot_be_read(world: World) -> None:
    world.seed_pairs("dev")
    proc = world.run(ROLL_SH, "nas-dev", "giks-db", "--apply", STUB_DOPPLER_DOWN="names")
    assert proc.returncode == 1
    assert world.writes() == []


@pytest.mark.parametrize("args", [(), ("nas-dev",), ("nas-dev", "no-such-job"), ("nas-x", "giks-db"),
                                  ("nas-dev", "giks-db", "--aply")])
def test_roll_refuses_bad_arguments_before_any_call(world: World, args: tuple[str, ...]) -> None:
    proc = world.run(ROLL_SH, *args)
    assert proc.returncode == 2
    assert world.calls == []
