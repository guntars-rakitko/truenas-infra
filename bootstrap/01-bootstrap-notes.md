# Bootstrap — one-time UI steps

Scripts in this repo assume the NAS has:
- A static IP on NIC2 (`10.10.5.10/24`, VLAN 5 management).
- An API key for a non-root automation user.
- SSH enabled.

None of those can be self-bootstrapped by the scripts themselves (scripts need an API key to run, and the first key has to be minted somewhere). Do these steps **once**, in the TrueNAS web UI, before running `./manage.sh` for the first time.

Everything from phase 1 onward is idempotent and API-driven, so nothing here needs to be repeated if you reinstall — just rerun this checklist on the fresh install.

---

## Step 1 — Open the TrueNAS UI

1. Browser → `https://10.10.5.10/` (self-signed cert warning is expected; accept for now; we install real TLS in phase 3).
2. Log in as `root` with the password you set during install.

---

## Step 2 — Set admin password (if installer left a blank/default)

1. Top right → **System Settings → General** (or the account menu).
2. Set a strong `root` / `admin` password.
3. Store it in a password manager; it's only needed for recovery once automation takes over.

---

## Step 3 — Confirm NIC2 is static `10.10.5.10/24`

1. **Network → Interfaces**.
2. Find NIC2 (the one with 10.10.5.10 — the interface currently reaching you).
3. If it's DHCP: edit → uncheck DHCP → add alias `10.10.5.10/24` → **Test Changes** (the 60-second rollback safety window).
4. Still connected after 60 s → **Save Changes**. Otherwise do nothing; it'll roll back.
5. Set the default gateway to `10.10.0.1` (router) under **Network → Global Configuration**.
6. Set DNS to `10.10.0.1` (router handles internal DNS).

> NIC1 is intentionally left unconfigured at this point. Phase 2 will create the VLAN 10/15/20 sub-interfaces on it.

---

## Step 4 — Create the automation user + API key

1. **Credentials → Local Users → Add**.
2. Username: `svc-automation`
   - Full name: `Automation service account`
   - Password: generate a strong random string (it won't be used day-to-day; API key is what scripts use)
   - Home directory: `/home/svc-automation` (or `/nonexistent`)
   - Shell: `nologin`
   - Allowed sudo commands: none
3. **Credentials → Local Users → svc-automation → API Keys → Add**.
4. Name: `truenas-infra-scripts`
5. Copy the key **immediately** — it's shown only once.
6. Push to Doppler `infrastructure/ops` (the key on stdin from the clipboard,
   never as `NAME=value`, which `ps` and shell history show; the `grep`
   refuses an empty or blank clipboard, which the CLI would store as it is):
   ```sh
   doppler secrets set TRUENAS_HOST=10.10.5.10 \
     --project infrastructure --config ops
   v=$(pbpaste); printf '%s' "$v" | grep -q '[^[:space:]]' && printf '%s' "$v" | doppler secrets set TRUENAS_API_KEY \
     --project infrastructure --config ops --silent >/dev/null || echo 'NOT stored' >&2; unset v
   ```
7. Verify it without printing it: `./manage.sh preflight` logs in with the
   stored key and its last line names the NAS (`truenas_info hostname=…
   version=…`, as in § Sanity check before running scripts below).

---

## Step 5 — Enable SSH service

Needed as a fallback in case the API becomes unreachable mid-phase.

1. **System Settings → Services → SSH → Configure**.
2. Enable **Log in as root with password**: **disabled** (password login off; use keys later).
3. Enable **Allow password authentication**: **enabled** for now (we'll switch to key-only in phase 1).
4. Toggle the service **ON** and set **Start Automatically** = yes.
5. Test: from your laptop,
   ```
   ssh svc-automation@10.10.5.10
   ```
   (Expects the password you set in Step 4. Swap to SSH keys in phase 1.)

---

## Step 6 — Accept EULA

If the installer didn't already prompt. There's a banner at the top of the UI if it's pending.

---

## Step 7 — Cloudflare API token (for phase 3 TLS, DNS-01 wildcard)

TrueNAS's built-in ACME client needs a Cloudflare API token to publish
`_acme-challenge.w1.lv` TXT records during wildcard cert issuance. The NAS
has a token of its own, which nothing else uses. Create it once, push it to
Doppler, done.

1. Log in to [dash.cloudflare.com](https://dash.cloudflare.com).
2. **Manage Account → Account API Tokens → Create Token** (an account token,
   not one under My Profile).
3. Choose **Create Custom Token** (NOT "Edit zone DNS" template — too broad).
4. Fill in:
   - **Token name**: `nas-acme (DNS w1.lv)`
   - **Permissions** (add two rows):
     - `Zone` / `Zone` / `Read`
     - `Zone` / `DNS` / `Edit`
   - **Zone Resources**: `Include` / `Specific zone` / **`w1.lv`**
   - **Client IP Address Filtering** and **TTL**: copy them from the token it replaces, as the dashboard shows it
5. **Continue to Summary → Create Token**. Cloudflare shows the token **once** — copy it immediately.
6. Push it to Doppler `infrastructure/ops`, where `manage.sh` reads it for
   phase `tls`, on stdin from the clipboard (never as `NAME=value`; an empty
   or blank clipboard is refused, as the CLI would store it as it is):
   ```sh
   v=$(pbpaste); printf '%s' "$v" | grep -q '[^[:space:]]' && printf '%s' "$v" | doppler secrets set NAS_CLOUDFLARE_DNS_API_TOKEN \
     --project infrastructure --config ops --silent >/dev/null || echo 'NOT stored' >&2; unset v
   ```
7. Verify it by listing the zones it can read, the lookup the ACME client
   makes (an account token fails `/user/tokens/verify`). Run it from the home
   network: with a client IP filter the token answers only the addresses it
   lists. The token stays off the command line:
   ```sh
   doppler secrets get NAS_CLOUDFLARE_DNS_API_TOKEN --plain --project infrastructure --config ops |
     sed 's/^/Authorization: Bearer /' |
     curl -s -H @- 'https://api.cloudflare.com/client/v4/zones' | jq -c '{success, zones: [.result[]?.name]}'
   ```
   Should return `{"success":true,"zones":["w1.lv"]}`: any other zone means the token is wider than `w1.lv`.

The clusters' cert-manager uses a different token (kube-infra). Rotating
the NAS's: [tls-runbook.md](../docs/tls-runbook.md#rotate-the-nass-cloudflare-api-token).

---

## Sanity check before running scripts

From your laptop:

```bash
# Doppler is reachable
doppler whoami

# API key works: system.info over the JSON-RPC WebSocket API, read-only
./manage.sh preflight
```

Expected, last line: `truenas_info  hostname=nas version=25.10.7` (the
running version); exit 0. It reads the key from Doppler in-process, so the
key is on no command line. *(Until 2026-10-13 this was a `curl` to
`/api/v2.0/system/info`: the deprecated REST API, which TrueNAS 26.0
removes, with the key on curl's command line. truenas-infra#10.)*

If that works, you're ready for phase 1 (`./manage.sh`).

---

## Recovery — if you lose management access

- Console access (keyboard + monitor) is the escape hatch. The Beelink ME Mini 2 has HDMI.
- From console: log in as `root` → network settings are plain text in `/etc/netplan/` or accessible via the TrueNAS config CLI (`midclt call interface.query`).
- `midclt call interface.commit` / `interface.checkin` are the safety net — a 60-second auto-rollback on every applied change.
