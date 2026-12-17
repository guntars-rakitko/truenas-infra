"""Tests for modules/minio_drill.py: a scratch MinIO on a clone of a ZFS snapshot.

What matters most: the live dataset is never mounted by the scratch app and never deleted.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from truenas_infra.modules import apps
from truenas_infra.modules import minio_drill as drill

REPO = Path(__file__).resolve().parents[1]
WRITES = {"pool.snapshot.clone", "app.create", "app.delete", "pool.dataset.delete"}


class FakeNas:
    """The NAS state the drill reads, and a log of its calls."""

    def __init__(self, *, env: str = "dev", pool: str = "ONLINE", clone_holds_minio: bool = True) -> None:
        src = drill.SOURCES[env]
        self.pool = pool
        self.clone_holds_minio = clone_holds_minio
        self.snapshots = [f"{src}@auto-2026-12-{d:02d}_01-00" for d in (15, 17, 16)] + [f"{src}@manual"]
        self.datasets: dict[str, str] = {src: ""}  # id → origin
        self.apps: dict[str, str] = {}
        self.calls: list[tuple[Any, ...]] = []

    def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((method, *args))
        if method == "pool.query":
            return [{"name": "tank", "status": self.pool}]
        if method == "pool.snapshot.query":
            return [{"name": n} for n in self.snapshots if n.split("@")[0] == args[0][0][2]]
        if method == "pool.dataset.query":
            # As the NAS answers (25.10.7): `value` in upper case, `rawvalue` as ZFS has it.
            return [{"id": i, "origin": {"parsed": o, "rawvalue": o, "value": o.upper()}}
                    for i, o in self.datasets.items() if i == args[0][0][2]]
        if method == "app.query":
            return [{"name": n, "state": "RUNNING"} for n in self.apps if n == args[0][0][2]]
        if method == "filesystem.stat":
            if not self.clone_holds_minio:
                raise RuntimeError("[ENOENT] path not found")
            return {"type": "DIRECTORY"}
        if method == "pool.snapshot.clone":
            self.datasets[args[0]["dataset_dst"]] = args[0]["snapshot"]
            return True
        if method == "app.create":
            assert kwargs.get("job") is True
            self.apps[args[0]["app_name"]] = args[0]["custom_compose_config_string"]
            return {}
        if method == "app.delete":
            assert kwargs.get("job") is True
            del self.apps[args[0]]
            return True
        if method == "pool.dataset.delete":
            del self.datasets[args[0]]
            return True
        raise AssertionError(f"unexpected call {method}")

    @property
    def writes(self) -> list[str]:
        return [c[0] for c in self.calls if c[0] in WRITES]


@pytest.fixture(autouse=True)
def no_doppler(monkeypatch: pytest.MonkeyPatch) -> None:
    """The compose file rendered with made-up values: no test may read Doppler."""
    monkeypatch.setattr(
        apps, "_load_doppler_for_app",
        lambda app: {"MINIO_ROOT_USER": "fake-root", "MINIO_ROOT_PASSWORD": "fake-password",
                     "MINIO_KMS_SECRET_KEY": "fake-kms", "MINIO_AISTOR_LICENSE": "fake-license"},
    )


@pytest.mark.parametrize("env", ["dev", "prd"])
def test_the_scratch_app_mounts_the_clone_and_never_the_live_data(env: str) -> None:
    doc = yaml.safe_load(drill.drill_compose(env, REPO))
    (svc,) = doc["services"].values()
    assert f"/mnt/{drill.clone_dataset(env)}:/data" in svc["volumes"]
    assert "/mnt/tank/kube/" not in yaml.safe_dump(doc)
    assert svc["container_name"] == drill.app_name(env)
    assert svc["restart"] == "no"


@pytest.mark.parametrize("env", ["dev", "prd"])
def test_the_scratch_app_is_the_live_release_with_the_live_keys_on_another_port(env: str) -> None:
    live = yaml.safe_load((REPO / f"apps/minio-{env}/docker-compose.yaml").read_text())
    (live_svc,) = live["services"].values()
    doc = yaml.safe_load(drill.drill_compose(env, REPO))
    (svc,) = doc["services"].values()
    assert svc["image"] == live_svc["image"]
    assert svc["command"] == live_svc["command"]
    ip = live_svc["ports"][0].split(":")[0]
    assert svc["ports"] == [f"{ip}:{drill.PORT}:9000"]
    assert "MINIO_KMS_SECRET_KEY=fake-kms" in svc["environment"]
    assert "${" not in yaml.safe_dump(doc)


def test_up_is_a_dry_run_by_default(capsys: pytest.CaptureFixture[str]) -> None:
    nas = FakeNas()
    assert drill.up(nas, env="dev", snapshot=None, apply=False, root=REPO) == 0
    assert nas.writes == []
    out = capsys.readouterr().out
    assert "tank/kube/dev/velero@auto-2026-12-17_01-00" in out


def test_up_clones_the_newest_automatic_snapshot_then_starts_the_app(capsys: pytest.CaptureFixture[str]) -> None:
    nas = FakeNas()
    assert drill.up(nas, env="dev", snapshot=None, apply=True, root=REPO) == 0
    assert nas.writes == ["pool.snapshot.clone", "app.create"]
    assert nas.datasets["tank/minio-drill-dev"] == "tank/kube/dev/velero@auto-2026-12-17_01-00"
    assert "minio-drill-dev" in nas.apps
    out = capsys.readouterr().out
    for secret in ("fake-root", "fake-password", "fake-kms", "fake-license"):
        assert secret not in out


def test_up_takes_a_named_snapshot_of_that_instance_only() -> None:
    nas = FakeNas()
    assert drill.up(nas, env="dev", snapshot="auto-2026-12-15_01-00", apply=True, root=REPO) == 0
    assert nas.datasets["tank/minio-drill-dev"].endswith("@auto-2026-12-15_01-00")
    nas = FakeNas()
    assert drill.up(nas, env="dev", snapshot="auto-2020-01-01_01-00", apply=True, root=REPO) == 1
    assert nas.writes == []


@pytest.mark.parametrize("status", ["DEGRADED", "FAULTED"])
def test_up_refuses_a_pool_that_is_not_online(status: str) -> None:
    nas = FakeNas(pool=status)
    assert drill.up(nas, env="dev", snapshot=None, apply=True, root=REPO) == 1
    assert nas.writes == []


def test_up_refuses_when_a_drill_is_already_there() -> None:
    nas = FakeNas()
    nas.datasets["tank/minio-drill-dev"] = "tank/kube/dev/velero@auto-2026-12-16_01-00"
    assert drill.up(nas, env="dev", snapshot=None, apply=True, root=REPO) == 1
    assert nas.writes == []


def test_up_starts_no_app_on_a_clone_without_minio_data() -> None:
    # Docker would bind an empty directory, and MinIO would start as a new, empty store.
    nas = FakeNas(clone_holds_minio=False)
    assert drill.up(nas, env="dev", snapshot=None, apply=True, root=REPO) == 1
    assert nas.writes == ["pool.snapshot.clone"]


def test_down_removes_the_app_then_the_clone_and_leaves_the_live_dataset() -> None:
    nas = FakeNas()
    drill.up(nas, env="dev", snapshot=None, apply=True, root=REPO)
    nas.calls.clear()
    assert drill.down(nas, env="dev", apply=True) == 0
    assert nas.writes == ["app.delete", "pool.dataset.delete"]
    assert nas.datasets == {"tank/kube/dev/velero": ""}
    assert nas.apps == {}
    deleted = next(c for c in nas.calls if c[0] == "app.delete")
    assert deleted[2]["remove_images"] is False  # the live app runs the same image


def test_down_is_a_dry_run_by_default_and_a_noop_when_nothing_is_there() -> None:
    nas = FakeNas()
    drill.up(nas, env="dev", snapshot=None, apply=True, root=REPO)
    nas.calls.clear()
    assert drill.down(nas, env="dev", apply=False) == 0
    assert nas.writes == []
    assert drill.down(FakeNas(), env="dev", apply=True) == 0


@pytest.mark.parametrize("origin", ["", "tank/kube/prd/velero@auto-2026-12-17_01-00"])
def test_down_never_deletes_a_dataset_that_is_not_this_drills_clone(origin: str) -> None:
    nas = FakeNas()
    nas.datasets["tank/minio-drill-dev"] = origin
    assert drill.down(nas, env="dev", apply=True) == 1
    assert "pool.dataset.delete" not in nas.writes


def test_the_clone_is_outside_every_snapshot_task() -> None:
    # A snapshot of the clone would keep `down` from deleting it.
    tasks = yaml.safe_load((REPO / "config/storage.yaml").read_text())["snapshots"]
    assert any(t.get("recursive") for t in tasks), "no recursive task read: the parse is broken"
    for env in drill.SOURCES:
        clone = drill.clone_dataset(env)
        for t in tasks:
            ds = t["dataset"]
            assert clone != ds and not (t.get("recursive") and clone.startswith(f"{ds}/")), ds
