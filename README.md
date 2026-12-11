# truenas-infra

API-driven TrueNAS Community Edition configuration (the running version: `docs/reference/versions.md`) for the homelab NAS.

All configuration lives in Git and is applied via the TrueNAS JSON-RPC API
(WebSocket). No manual UI changes after bootstrap — the NAS can be rebuilt
end-to-end from these scripts.

## Quick start

```bash
# 1. One-time manual steps (API key, static IP, SSH) — see bootstrap/.
cat bootstrap/01-bootstrap-notes.md

# 2. Sign in to Doppler and select the infrastructure/ops config.
doppler login
doppler setup --project infrastructure --config ops

# 3. Bootstrap venv + run preflight.
#    manage.sh fetches its credentials from Doppler at startup —
#    no .env file is involved or required. It needs uv: at every start
#    it syncs .venv to exactly what uv.lock locks (uv sync --frozen).
./manage.sh preflight

# 4. Run a phase (dry-run by default).
./manage.sh phase network
./manage.sh phase network --apply
```

## Documentation

- `CLAUDE.md` — the rules and a map. The facts are in `docs/reference/`, procedures in `docs/runbooks/`, history in `docs/history/`; `docs/README.md` says where each old `CLAUDE.md` section went.
- `docs/superpowers/specs/` — decision records (storage topology, etc.).
- `docs/runbook.md` — operator guide.
- `docs/verification.md` — post-apply check commands.
- `docs/recovery.md` — what to do if management access is lost.
- `bootstrap/01-bootstrap-notes.md` — the manual UI steps done once before scripts can run.

## Phases

```
./manage.sh list
```

| # | Phase | Purpose |
|---|---|---|
| 1 | `users` | Local users, SSH keys, email alerts |
| 2 | `network` | VLAN sub-interfaces on NIC1 |
| 2a | `tunables` | Kernel boot args (NVMe/PCIe power management) |
| 3 | `tls` | Internal CA + ACME DNS-01 cert |
| 4 | `pool` | RAIDZ1 across 3× NVMe, plus a separate boot drive (one-shot, gated; `docs/reference/hardware.md`) |
| 5 | `datasets` | Nested dataset tree |
| 6 | `storage-tasks` | SMART, scrub, snapshots |
| 7 | `shares` | NFS (prd/dev) + SMB (home) |
| 8 | `nut` | Built-in UPS service |
| 9 | `apps` | the enabled apps in `config/apps.yaml` (minio-prd, minio-dev, traefik, wiki, bambuddy) |
| 10 | `verify` | Run the verification matrix |

## Related repositories

| Repo | Scope |
|---|---|
| [kube-infra](https://github.com/guntars-rakitko/kube-infra) | Talos + Kube clusters, Flux, workloads |
| [mikrotik-infra](https://github.com/guntars-rakitko/mikrotik-infra) | Router/switch/VLAN/firewall config |
| [cluster-agent](https://github.com/guntars-rakitko/cluster-agent) | LLM SRE assistant: runs in each cluster since 2026-10-17 (before that, a NAS app deployed from this repo) |
| [bios-config](https://github.com/guntars-rakitko/bios-config) | **Archived 2026-10-06**: ASUS Q170S1 BIOS for the retired Kube nodes |
