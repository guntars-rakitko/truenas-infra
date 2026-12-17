"""A scratch MinIO on a clone of a ZFS snapshot: a restore drill, and the first step of a real
restore of objects that are gone from the live store.

`./manage.sh minio-drill <dev|prd>` (a dry run unless --apply; docs/runbooks/restore-minio-from-snapshot.md):

- up: clones a snapshot of the instance's data (`tank/kube/<env>/velero`) to
  `tank/minio-drill-<env>`, and starts the instance's own compose file on that clone, under
  another name and on port 19000 of the same address. A clone copies nothing and has its own
  writes, so the live data is neither read through this app nor changed.
- down: removes the app, then the clone. It deletes a dataset only when ZFS says that it is a
  clone of this instance's data.

The scratch app has the live app's root login and KMS key (objects are encrypted with it), so it
runs only as long as the drill does. This module prints no rendered compose file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from truenas_infra.modules.apps import _render_compose

SOURCES = {"dev": "tank/kube/dev/velero", "prd": "tank/kube/prd/velero"}
POOL = "tank"
PORT = 19000


def app_name(env: str) -> str:
    return f"minio-drill-{env}"


def clone_dataset(env: str) -> str:
    return f"{POOL}/{app_name(env)}"


def drill_compose(env: str, root: Path) -> str:
    """The live app's compose file, on the clone, under the drill's name and port."""
    doc = yaml.safe_load(_render_compose(root / f"apps/minio-{env}/docker-compose.yaml", f"minio-{env}"))
    (svc,) = doc["services"].values()

    live = f"/mnt/{SOURCES[env]}:/data"
    if live not in svc["volumes"]:
        raise RuntimeError(f"apps/minio-{env}: no volume {live!r}; has the data path moved?")
    svc["volumes"] = [f"/mnt/{clone_dataset(env)}:/data" if v == live else v for v in svc["volumes"]]
    s3_port = next(p for p in svc["ports"] if p.endswith(":9000:9000"))
    svc["ports"] = [f"{s3_port.split(':')[0]}:{PORT}:9000"]
    svc["container_name"] = app_name(env)
    svc["restart"] = "no"
    # These two name the live instance's addresses.
    svc["environment"] = [
        e for e in svc["environment"]
        if not e.startswith(("MINIO_SERVER_URL=", "MINIO_BROWSER_REDIRECT_URL="))
    ]
    return yaml.safe_dump(doc, sort_keys=False)


def _exists(cli: Any, env: str) -> tuple[bool, dict[str, Any] | None]:
    """(the app is there, the dataset's record or None)."""
    app = cli.call("app.query", [["name", "=", app_name(env)]])
    ds = cli.call("pool.dataset.query", [["id", "=", clone_dataset(env)]])
    return bool(app), (ds[0] if ds else None)


def up(cli: Any, *, env: str, snapshot: str | None, apply: bool, root: Path) -> int:
    pool = cli.call("pool.query", [["name", "=", POOL]])
    status = pool[0]["status"] if pool else "missing"
    if status != "ONLINE":
        print(f"REFUSED: pool {POOL} is {status}. Look at the pool before any drill.")
        return 1
    has_app, ds = _exists(cli, env)
    if has_app or ds:
        print(f"REFUSED: {app_name(env)} is already there. Remove it first: ./manage.sh minio-drill {env} --down --apply")
        return 1

    names = {s["name"] for s in cli.call("pool.snapshot.query", [["dataset", "=", SOURCES[env]]])}
    if snapshot:
        chosen = f"{SOURCES[env]}@{snapshot}"
    else:
        chosen = max((n for n in names if "@auto-" in n), default="")
    if chosen not in names:
        print(f"REFUSED: no snapshot {chosen or 'auto-*'} of {SOURCES[env]}.")
        return 1

    compose = drill_compose(env, root)
    print(f"snapshot  {chosen}")
    print(f"clone     {clone_dataset(env)}")
    print(f"app       {app_name(env)}, https://s3-{env}.w1.lv:{PORT}")
    if not apply:
        print("Dry run: nothing was written. Add --apply.")
        return 0

    cli.call("pool.snapshot.clone", {"snapshot": chosen, "dataset_dst": clone_dataset(env)})
    try:
        cli.call("filesystem.stat", f"/mnt/{clone_dataset(env)}/.minio.sys")
    except Exception as exc:  # noqa: BLE001
        print(f"STOPPED: the clone holds no MinIO data at /mnt/{clone_dataset(env)} ({exc}). No app was started.")
        print(f"Remove the clone: ./manage.sh minio-drill {env} --down --apply")
        return 1
    cli.call(
        "app.create",
        {"app_name": app_name(env), "custom_app": True, "custom_compose_config_string": compose},
        job=True,
    )
    print(f"UP. When you are done: ./manage.sh minio-drill {env} --down --apply")
    return 0


def down(cli: Any, *, env: str, apply: bool) -> int:
    has_app, ds = _exists(cli, env)
    if not has_app and ds is None:
        print(f"Nothing to remove: no app {app_name(env)}, no dataset {clone_dataset(env)}.")
        return 0
    origin = ((ds or {}).get("origin") or {}).get("rawvalue") or ""  # `value` is upper-cased
    if ds is not None and not origin.startswith(f"{SOURCES[env]}@"):
        print(f"REFUSED: {clone_dataset(env)} is not a clone of {SOURCES[env]} (origin: {origin or 'none'}).")
        return 1

    if has_app:
        print(f"app       {app_name(env)}: delete")
    if ds is not None:
        print(f"clone     {clone_dataset(env)} (of {origin}): delete")
    if not apply:
        print("Dry run: nothing was deleted. Add --apply.")
        return 0
    if has_app:
        # The image is the live app's too.
        cli.call("app.delete", app_name(env), {"remove_images": False, "remove_ix_volumes": False}, job=True)
    if ds is not None:
        cli.call("pool.dataset.delete", clone_dataset(env), {"recursive": False, "force": False})
    print("DOWN: the app and the clone are gone.")
    return 0
