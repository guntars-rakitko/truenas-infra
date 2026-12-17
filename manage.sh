#!/usr/bin/env bash
# manage.sh — truenas-infra phase dispatcher.
#
# Thin bash wrapper: fetches credentials from Doppler infrastructure/ops,
# ensures the Python venv, and hands control to the Python CLI
# (`truenas-infra` / `python -m truenas_infra.cli`). No .env file on disk.
#
# Usage:
#     ./manage.sh                         # interactive menu
#     ./manage.sh preflight               # API reachable, key works (read-only)
#     ./manage.sh phase users             # run a single phase (dry-run by default)
#     ./manage.sh phase network --apply   # actually change state
#     ./manage.sh list                    # list all phases
#     ./manage.sh minio-drill dev         # a scratch MinIO on a ZFS snapshot (dry-run by default)
#
set -euo pipefail

# ─── Resolve script directory ────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# ─── Colors ──────────────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

# ─── Dependency check ────────────────────────────────────────────────────────
if ! command -v doppler &>/dev/null; then
    echo -e "${RED}ERROR: Required command 'doppler' not found.${NC}"
    exit 1
fi

# uv is required: the venv holds exactly what uv.lock locks (`uv sync --frozen`, below), and
# pip can't read uv.lock. uv also brings the venv's Python. uv's official install location is
# ~/.local/bin (per `curl | sh` installer), which isn't on PATH in every shell — look there
# explicitly.
if ! command -v uv &>/dev/null; then
    for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
        if [[ -x "$candidate" ]]; then
            PATH="$(dirname "$candidate"):$PATH"
            break
        fi
    done
fi

if ! command -v uv &>/dev/null; then
    echo -e "${RED}ERROR: Required command 'uv' not found (looked on PATH, in ~/.local/bin and ~/.cargo/bin).${NC}"
    echo -e "${YELLOW}manage.sh installs exactly what uv.lock locks, which needs uv: https://docs.astral.sh/uv/getting-started/installation/${NC}"
    exit 1
fi

# ─── Secrets — Doppler infrastructure/ops ────────────────────────────────────
# Per-key fetch (avoids bulk env-format pitfalls with multi-line values like
# KUBECONFIG_DEV that we don't need here). 5-6 single-line keys total —
# under 1 second of Doppler API time.
_DOPPLER_KEYS=(
    TRUENAS_HOST
    TRUENAS_API_KEY
    TRUENAS_VERIFY_SSL
    TRUENAS_NUT_MONPWD
    TRUENAS_NUT_ADMINPWD       # upsadmin NUT user (SET + INSTCMD), used by
                               # modules/nut.py:ensure_extra_users to materialize
                               # `[upsadmin]` block in upsd.users via ups.config.extrausers.
                               # Operator-side identity for upsrw/upscmd writes.
                               # Optional today (load_nut_config falls back to empty
                               # string → ensure_extra_users skips with a warning).
    NAS_CLOUDFLARE_DNS_API_TOKEN  # the NAS's own Cloudflare token (DNS only, w1.lv):
                                  # phase tls writes it into the ACME DNS authenticator
                                  # (config.py → cloudflare_api_token). Only phase tls
                                  # needs it; the other phases run without it.
)

for _k in "${_DOPPLER_KEYS[@]}"; do
    if ! _v=$(doppler secrets get "$_k" --project infrastructure --config ops \
                --plain --silent 2>&1); then
        # Optional keys (TRUENAS_ADMIN_USER / TRUENAS_ADMIN_PASSWORD,
        # populated 2026-05-12 for emergency Web UI Shell access) may
        # not be set yet on older installs; only the env-var-required
        # block below complains about the truly required keys.
        if [[ "$_k" == TRUENAS_HOST || "$_k" == TRUENAS_API_KEY ]]; then
            echo -e "${RED}ERROR: Failed to fetch '$_k' from Doppler:${NC}" >&2
            echo "$_v" >&2
            echo -e "${YELLOW}Check 'doppler whoami' and rerun 'doppler login' if needed.${NC}" >&2
            exit 1
        fi
        continue
    fi
    export "$_k=$_v"
done
unset _DOPPLER_KEYS _k _v

# Cluster-shared keys live in Doppler `infrastructure/shr` (the same config
# kube-infra uses for cross-cluster credentials). Currently only the AWS SES
# w1.lv SMTP pair — referenced by config/users.yaml's `email_alerts.smtp.*_env`
# so modules/users.py can write `mail.config.user` + `pass`. Both optional:
# if absent, phase users still runs but skips writing those two auth fields
# (the rest of the SMTP block is still configured from YAML).
_DOPPLER_KEYS_SHR=(
    SHARED_SES_W1_SMTP_USERNAME
    SHARED_SES_W1_SMTP_PASSWORD
)

for _k in "${_DOPPLER_KEYS_SHR[@]}"; do
    if _v=$(doppler secrets get "$_k" --project infrastructure --config shr \
                --plain --silent 2>&1); then
        export "$_k=$_v"
    fi
done
unset _DOPPLER_KEYS_SHR _k _v

# ─── Required env vars ───────────────────────────────────────────────────────
for var in TRUENAS_HOST TRUENAS_API_KEY; do
    if [[ -z "${!var:-}" ]]; then
        echo -e "${RED}ERROR: Required env var '$var' is not set.${NC}"
        echo -e "${YELLOW}Check Doppler infrastructure/ops config; run 'doppler whoami'.${NC}"
        exit 1
    fi
done

# ─── Ensure venv / dependencies ──────────────────────────────────────────────
# The venv holds exactly what uv.lock locks, the dev extra included, and nothing else:
# `uv sync --frozen` installs the lock as it is, never re-resolves it, and removes any package
# the lock doesn't list. Until kube-infra#2140, `uv pip install -e ".[dev]"` resolved
# pyproject.toml afresh, so every transitive package came at its newest release, whatever
# uv.lock said. It runs at every start: a no-op when the venv already matches, and after a pull
# that moved uv.lock it brings the venv along.
VENV_DIR="$SCRIPT_DIR/.venv"

sync_venv() {
    # UV_LINK_MODE=copy — use real copies, not hardlinks. Hardlinks from
    # uv's cache get wiped by cache cleanup and leave the venv with
    # only .pyc files (no .py), which breaks imports. Copy mode is a
    # touch slower but stable.
    # --python names the venv's own interpreter, so uv keeps it (the 3.11 one built below, or
    # the one a `uv run` made from .python-version) rather than replacing the venv.
    UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT="$VENV_DIR" \
        uv sync --frozen --extra dev --python "$VENV_DIR/bin/python" "$@"
}

ensure_venv() {
    # A healthy venv (bin/python and the package present) is synced to uv.lock. If the sync
    # fails (offline, with a package the venv lacks), it still runs, as it is, with a warning.
    if [[ -x "$VENV_DIR/bin/python" ]] && \
       "$VENV_DIR/bin/python" -c "import truenas_infra" &>/dev/null; then
        if ! sync_venv --quiet; then
            echo -e "${YELLOW}WARNING: could not sync $VENV_DIR to uv.lock; running with it as it is.${NC}" >&2
        fi
        return 0
    fi

    # Wipe any partial/broken venv before rebuilding.
    if [[ -d "$VENV_DIR" ]]; then
        echo -e "${YELLOW}Removing partial venv at $VENV_DIR...${NC}"
        rm -rf "$VENV_DIR"
    fi

    echo -e "${CYAN}Creating Python venv and installing what uv.lock locks...${NC}"
    # uv will download Python 3.11 if the system doesn't have it.
    UV_LINK_MODE=copy uv venv --python 3.11 "$VENV_DIR"
    sync_venv
}

ensure_venv

# ─── Hand off to Python CLI ──────────────────────────────────────────────────
# All phase logic, menus, dry-run, and rollback safety live in truenas_infra.cli.
exec "$VENV_DIR/bin/python" -m truenas_infra.cli "$@"
