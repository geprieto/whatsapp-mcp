# Implementation Plan: WhatsApp → Gemini (`agy`) Hub on `Gollum`

Tailored directly to **`Gollum`'s live environment** and your confirmed choices:
- **Host (`Gollum` / `Gollum-admin`):** Apple `Macmini7,1` (i5-4260U @ 1.40 GHz, 2C/4T, **3.7 GiB usable RAM + 2.0 GiB swap**, 916 GiB `/dev/sda2`), Ubuntu 24.04.5 LTS (`noble`), wired `enp3s0f0` at **`10.0.1.4/24`** on a **UniFi Dream Machine (UDM)** behind **Starlink Residential (CGNAT)**.
- **Existing Containers:** `homeassistant` (Core `2026.12.3`, Portainer stack) + `portainer` (`8000`/`9000`/`9443`).
- **Existing `agy` Setup:** Dedicated least-privilege user **`agyadmin` (UID/GID `1001`)**, `Linger=yes`, `antigravity-cli-daemon.service` already running `agy remote-control serve` as **`Gollum-admin`**, with **`homeassistant` MCP** already wired in `/home/agyadmin/.gemini/config/mcp_config.json`.
- **Media & Privacy:** **Allowlist-only** chat scoping (`allowlist.json`), **zero binary retention** (never download images/videos/docs/stickers; transcribe `.ogg` voice notes via **Gemini API** in RAM `tmpfs` and delete immediately with `store=False`).
- **Search & Billing:** **SQLite (WAL + FTS5 + `sqlite-vec`)** + **`gemini-transcribe-1`** + **`gemini-embedding-001`** (768-dim), funded by your **Google AI Ultra** included monthly Gemini API credits (**\$40/mo** Ultra 5x or **\$100/mo** Ultra 20x claimed once in Google AI Studio → effectively **\$0/mo** ongoing out-of-pocket).

---

## 1. System Architecture & `Gollum` Integration

Because `agyadmin` already runs `agy remote-control serve` with the **Home Assistant MCP**, adding `whatsapp-readonly` + `google-calendar` to `/home/agyadmin/.gemini/config/mcp_config.json` turns `Gollum-admin` into a unified **WhatsApp + Google Calendar + Home Assistant** hub accessible from your phone with zero router port forwarding.

```mermaid
flowchart LR
    WA["WhatsApp Servers"] -->|"Passive WSS (Baileys)"| Bridge["wa-bridge\n(Node 22 Alpine, UID 1000, 320m)\nAllowlist Gate #1"]
    Bridge -->|"Allowlisted text +\nmedia metadata only"| DB[("SQLite WAL\nFTS5 + sqlite-vec\n/srv/whatsapp-mcp/data/db")]
    Bridge -->|"Allowlisted audioMessage\n(.ogg Opus)"| Tmpfs["tmpfs /run/wa-audio\n(64 MiB RAM-only)"]
    Tmpfs -->|"FIFO, concurrency=1"| Worker["ai-worker\n(Python 3.12, UID 1000, 256m)\nAllowlist Gate #2"]
    Worker -->|"gemini-transcribe-1 (store=False)\n+ gemini-embedding-001 (768d)"| GemAPI["Gemini API\n(Ultra Monthly API Credits)"]
    Worker -->|"Transcript + L2-norm vec\n+ unlink() .ogg"| DB
    DB -->|"Read-only (UID 1002, 0640,\n?mode=ro, query_only=ON)"| MCP["wa-mcp\n(Python FastMCP, UID 1002, 192m)\n127.0.0.1:8765/mcp"]
    MCP --> Agy["agy remote-control serve\n(agyadmin UID 1001, Gollum-admin)"]
    HA["Home Assistant MCP\n(127.0.0.1:8123/api/mcp)"] --> Agy
    GCal["Google Calendar MCP"] --> Agy
    Phone["Phone / Laptop"] -->|"Antigravity Remote Control\n(Already active on Gollum-admin)"| Agy
```

---

## 2. 3.7 GiB RAM Coexistence Budget (`Gollum`)

Accounts for Ubuntu 24.04.5, **Home Assistant**, **Portainer**, `agy`, and all 3 new containers:

| Component | Steady RAM | Peak / `mem_limit` | `cpus` | `oom_score_adj` | Notes |
| :--- | ---: | ---: | ---: | ---: | :--- |
| Ubuntu 24.04.5 + Docker + SSH | ~450 MiB | — | — | — | Existing host baseline |
| **`homeassistant` (existing)** | ~600–900 MiB | *(untouched)* | *(untouched)* | **`-500`** *(optional)* | Never starved by WhatsApp stack |
| **`portainer` (existing)** | ~40–60 MiB | *(untouched)* | *(untouched)* | *(untouched)* | Listening on `8000`/`9000`/`9443` |
| `wa-bridge` (Node 22 + Baileys) | ~140–200 MiB | **`320m`** | **`0.50`** | `+300` | `NODE_OPTIONS=--max-old-space-size=192` |
| `ai-worker` (Py 3.12 + `google-genai`) | ~70–110 MiB | **`256m`** | **`0.50`** | **`+500`** | First to be killed on any host spike |
| `wa-mcp` (Py 3.12 + FastMCP `:ro`) | ~60–90 MiB | **`192m`** | **`0.50`** | `+400` | Loopback-only `127.0.0.1:8765` |
| `/run/wa-audio` (`tmpfs`) | ~0 MiB | **`64m`** | — | — | RAM-only ephemeral `.ogg` staging |
| `agy` (`agyadmin` daemon) | ~100–180 MiB | ~250 MiB burst | — | default | Already running (`Linger=yes`) |
| **Total Active** | **~1.5–2.0 GiB** | **~2.6 GiB worst-case** | — | — | **~1.1–1.7 GiB free** (out of 3.7 GiB) |

### Host Tuning Guardrails on `Gollum`
- **Add `zram` alongside existing 2.0 GiB swap:** Install `systemd-zram-generator` (1.5 GiB `zstd`, priority `100`) so cold pages compress in RAM before hitting the existing 2.0 GiB disk swapfile (priority `10`).
- **Serial Docker builds:** Always build with `COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build` so `npm`/`pip` builds don't compete with Home Assistant.
- **Log rotation:** Cap all 3 containers at `json-file` (`max-size: "10m"`, `max-file: "3"`).

---

## 3. Security Isolation, UIDs & Deployment Workflow

### A. Respecting `Gollum`'s 4-Layer `agyadmin` Boundary
Because `geprieto` is **UID `1000`** and `agyadmin` is **UID `1001`**, we introduce a dedicated non-login system user **`wa-mcp-ro` (UID/GID `1002`)** for the read-only MCP container so `agyadmin` cannot even read `whatsapp.db`, `.env`, or `secrets/baileys_auth/` directly from disk:

```text
/srv/whatsapp-mcp/           # 0750 geprieto:geprieto (agyadmin cannot traverse)
├── compose.yaml             # 0640 geprieto:geprieto (top-level name: whatsapp-mcp)
├── .env                     # 0600 geprieto:geprieto (GEMINI_API_KEY, WHATSAPP_MCP_TOKEN, TZ=America/Santiago)
├── config/                  # 0750 geprieto:wa-mcp-ro (allowlist.json 0640, vocab.txt 0644)
├── secrets/baileys_auth/    # 0700 geprieto:geprieto — mounted ONLY in wa-bridge
├── data/db/                 # 0750 geprieto:wa-mcp-ro (whatsapp.db 0640 geprieto:wa-mcp-ro)
├── backups/                 # 0700 geprieto:geprieto (daily sqlite3 .backup snapshots; DB only)
└── src/
    ├── bridge/              # Node 22 + Baileys passive listener (runs as 1000:1002)
    ├── worker/              # Python 3.12 + google-genai + backfill CLI (runs as 1000:1002)
    └── mcp/                 # Python 3.12 + FastMCP read-only server (runs as 1002:1002)
```

> [!IMPORTANT]
> **Why `UID 1002` + `0640` instead of Docker `:ro` bind mount:** SQLite WAL readers must `mmap` the `-shm` file with read-write descriptors (a Docker `:ro` mount breaks live WAL reads). Running `wa-mcp` as **UID `1002:1002`** with `whatsapp.db` owned by **`1000:1002` (`0640`)** lets the Linux kernel block all writes to `.db` while live WAL reads work cleanly, backed by `file:/data/db/whatsapp.db?mode=ro` + `PRAGMA query_only = ON;` inside Python. Meanwhile, `agyadmin` (`1001`) has **zero** filesystem access to `/srv/whatsapp-mcp` and can only query `http://127.0.0.1:8765/mcp` with its Bearer token.

- **Keep `agyadmin`'s existing `settings.json` / sudoers intact:** `agyadmin` already has read-only `sudo docker ps/logs/inspect/stats` (`allow`) and gated `sudo docker compose/start/stop/restart` (`ask`), so you can still inspect `wa-bridge`/`ai-worker`/`wa-mcp` logs from `Gollum-admin` without granting `agyadmin` any new privileges.

### B. Deployment Workflow (Local Antigravity → `geprieto@10.0.1.4` via UDM Teleport)
Because your home **Starlink Residential** connection uses **CGNAT** (no reachable public IPv4), standard inbound WireGuard and port forwarding will not work. Your **UDM** solves this natively with **UniFi Teleport** (**0 MB RAM on `Gollum`**):

1. **Connect your coding machine to your home LAN (one-time setup from LCO or anywhere remote):**
   - Log into [unifi.ui.com](https://unifi.ui.com) → **Settings → VPN → Teleport** → enable Teleport and generate an invite link.
   - Install **WiFiman** on your coding/deployment machine (macOS/Windows/Linux) and connect with that link.
   - Verify reachability: `ssh geprieto@10.0.1.4 "hostname && free -h"`.
2. **GitHub Private Repo & Least-Privilege Access:**
   - **On your coding machine:** Create a free private repo (e.g., `<github-user>/whatsapp-mcp`) under your personal GitHub account (via `gh repo create whatsapp-mcp --private` or the GitHub UI) and verify push access (`gh auth status` or personal SSH key). Include a strict `.gitignore` excluding `.env`, `secrets/`, `data/`, `backups/`, `config/allowlist.json`, and `*.db*`.
   - **On `Gollum` (as `geprieto`, read-only Deploy Key — never your full personal key):**
     ```bash
     ssh-keygen -t ed25519 -C "gollum-whatsapp-mcp-deploy" -f ~/.ssh/id_ed25519_whatsapp_mcp -N ""
     cat ~/.ssh/id_ed25519_whatsapp_mcp.pub
     ```
     Add the public key in GitHub → **Repo Settings → Deploy keys → Add deploy key** (leave **Allow write access** *unchecked*), then add a dedicated host entry in `/home/geprieto/.ssh/config`:
     ```text
     Host github-whatsapp-mcp
       HostName github.com
       User git
       IdentityFile ~/.ssh/id_ed25519_whatsapp_mcp
       IdentitiesOnly yes
     ```
     Test with `ssh -T git@github-whatsapp-mcp` and clone once: `git clone git@github-whatsapp-mcp:<github-user>/whatsapp-mcp.git /srv/whatsapp-mcp`.
3. **Build & Deploy (Local Antigravity → GitHub → `geprieto@10.0.1.4`):**
   - Push changes from your coding machine, then pull & rebuild on `Gollum` over Teleport + SSH:
     ```bash
     ssh geprieto@10.0.1.4 "cd /srv/whatsapp-mcp && git pull --ff-only && COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build --remove-orphans"
     ```
4. **Isolation from Home Assistant & Portainer:**
   - Separate directory `/srv/whatsapp-mcp/` and explicit `name: whatsapp-mcp` (never managed inside Portainer's stack `1`).
   - Dedicated `whatsapp_net` bridge network; **0 published host ports** on `wa-bridge`/`ai-worker`; `wa-mcp` binds strictly to `127.0.0.1:8765:8765` (no conflict with HA `8123` or Portainer `8000`/`9000`/`9443`).
   - Never run global `docker system prune -a` (always filter by `label=com.docker.compose.project=whatsapp-mcp`).

### C. UDM & Starlink CGNAT Checklist
- **Fixed IP:** Confirm `10.0.1.4` is a static DHCP reservation for `Gollum` (`enp3s0f0`) in the UDM.
- **Zero port forwarding:** Daily queries use existing `agy remote-control serve` (`Gollum-admin`, works natively through Starlink CGNAT without Teleport); remote admin SSH/deploys use **UDM Teleport (WiFiman)**.
- **Ad-Blocking / IPS:** Ensure the UDM does **not** block `*.whatsapp.net`, `mmg.whatsapp.net` (required for `.ogg` voice notes), or `generativelanguage.googleapis.com` for `10.0.1.4`.
- **Host firewall (`ufw` is currently `inactive`):** Optional to enable later, but if you do, allow `22/tcp`, `8123/tcp`, `9000/tcp`, `9443/tcp` from `10.0.1.0/24` **and** the UDM Teleport subnet (typically `192.168.2.0/24`) *before* running `sudo ufw enable` so you don't lock out remote Teleport SSH.

---

## 4. Allowlist Scoping, Headless Pairing & Zero-Retention Audio

### A. Headless Pairing & Hot-Reloadable Allowlist
- **Pairing:** Primary method is Baileys **Phone Pairing Code** (`WA_PAIRING_PHONE=569XXXXXXXX` → 8-char code printed in logs → enter in *WhatsApp → Linked Devices → Link with phone number instead*). Fallbacks: terminal QR or ephemeral `127.0.0.1:8766` SVG QR over SSH tunnel.
- **Fail-closed allowlist (`/srv/whatsapp-mcp/config/allowlist.json`):**
  - `wa-bridge` populates a metadata-only `chat_directory` (`jid`, `alt_jid`, `display_name`, `chat_type`, `last_seen_at`) with **LID normalization** (`@lid` → phone JID) without ever storing bodies/media of non-allowlisted chats.
  - Discover & add chats as `geprieto`:
    ```bash
    docker compose exec wa-bridge npm run list-chats -- --search "bomba"
    docker compose exec wa-bridge npm run allowlist -- add 56912345678@s.whatsapp.net --label "Juan - Bombas"
    ```
  - Mounts `/srv/whatsapp-mcp/config:/app/config` (directory mount so `fs.watch` + `SIGHUP` hot-reloads without restarting Baileys).
  - Enforced at **both** `wa-bridge` (Gate #1) and `ai-worker` (Gate #2, `:ro` mount) before any DB insert or Gemini API call.

### B. Gemini API Audio & Embeddings (`ai-worker`, `google-genai >= 3.8.0`)
- **Non-audio attachments:** `wa-bridge` **never calls `downloadMediaMessage`** on images, videos, documents, or stickers; logs only `msg_type`, caption, and `media_meta_json` (`fileName`, `mimetype`, `fileLength`).
- **Voice notes (`.ogg` Opus):** Downloaded to RAM `tmpfs` (`/run/wa-audio`, 64 MiB cap), transcribed with **`gemini-transcribe-1`** (`v1beta` Interactions API, `store=False`, `mode={"type": "verbatim"}`, optional `/config/vocab.txt` up to 1,000 terms, auto Chilean ES/EN detection; inline base64 for `<= 15 MB`, Files API + `finally: files.delete()` for `15–50 MB`), committed to SQLite, and **immediately deleted via `os.unlink()` in `finally`** (plus startup & 5–10 min orphan sweeper).
  - *Optional switch:* `TRANSCRIBE_MODEL=gemini-3.5-flash-lite` for single-pass structured JSON `{transcript, language, summary_tags}`.
- **Hybrid Search (`gemini-embedding-001`, 768-dim):**
  - `ai-worker` batches allowlisted rows (`length(trim(body)) >= 8`) with `task_type="RETRIEVAL_DOCUMENT"`.
  - **Critical:** Both `ai-worker` and `wa-mcp` (`task_type="RETRIEVAL_QUERY"`) **must L2-normalize** 768-dim vectors before storing/querying `sqlite-vec` (`gemini-embedding-001` only pre-normalizes at 3072 dims).
  - `wa-mcp` fuses FTS5 BM25 (`unicode61 remove_diacritics 2` for Spanish accents) + `sqlite-vec` cosine KNN via RRF (`k=60`), degrading cleanly to FTS5-only if offline.
- **API Billing (Google AI Ultra):** Claim your **\$40/mo (Ultra 5x) or \$100/mo (Ultra 20x)** monthly Gemini API credits once in [Google AI Studio](https://aistudio.google.com) (one-time ~\$5 Prepay activation deposit + optional monthly spend cap). Estimated usage is **~\$1.50 – \$3.60/mo**, fully absorbed by your monthly credits under Paid Tier privacy terms.

---

## 5. Wiring Into `Gollum-admin`'s Existing `agy` Config

Add `whatsapp-readonly` (and `google-calendar`, if not already present) alongside the existing `homeassistant` entry in `/home/agyadmin/.gemini/config/mcp_config.json`:

```json
{
  "mcpServers": {
    "homeassistant": {
      "...": "keep existing http://127.0.0.1:8123/api/mcp entry unchanged"
    },
    "whatsapp-readonly": {
      "url": "http://127.0.0.1:8765/mcp",
      "headers": {
        "Authorization": "Bearer ${WHATSAPP_MCP_TOKEN}"
      }
    },
    "google-calendar": {
      "command": "npx",
      "args": ["-y", "@cocal/google-calendar-mcp"],
      "env": {
        "GOOGLE_OAUTH_CREDENTIALS": "/home/agyadmin/.config/google-calendar-mcp/gcp-oauth.keys.json"
      }
    }
  }
}
```

- Add `/home/agyadmin/.gemini/config/skills/whatsapp-calendar-assistant/SKILL.md` instructing `agy` to resolve names via `list_chats`, use `hybrid_search` for bilingual conceptual queries, expand context via `get_chat_history(around_message_id=...)`, interpret dates in `America/Santiago`, and **always confirm before modifying Google Calendar**.
- Restart the existing daemon as `agyadmin` (or via `geprieto` with `sudo -u agyadmin`): `systemctl --user restart antigravity-cli-daemon.service`.
- **Daily WAL-Safe Backup (as `geprieto` / root `systemd` timer at `03:30 America/Santiago`):**
  ```bash
  sqlite3 /srv/whatsapp-mcp/data/db/whatsapp.db ".backup '/srv/whatsapp-mcp/backups/wa-$(date +%F).db'"
  ```
  Retain 14 days locally; strictly exclude `secrets/baileys_auth/` and `.env`.

---

## 6. Phased Rollout & Verification Checklist

1. **Phase 0 — Teleport, GitHub Access, Ultra Credits & `Gollum` Prep:** Enable **UniFi Teleport** on your UDM (`unifi.ui.com`), connect via **WiFiman**, and verify `ssh geprieto@10.0.1.4`. Create the private GitHub repo, add `Gollum`'s **read-only Deploy Key** (`ssh -T git@github-whatsapp-mcp`), and clone to `/srv/whatsapp-mcp`. Claim Ultra monthly API credits in AI Studio; create `wa-mcp-ro` (`UID/GID 1002`), local dirs/perms, and optional 1.5 GiB `zram`. Verify `free -h && docker stats --no-stream`.
2. **Phase 1 — Passive Bridge & Pairing:** Push from local Antigravity, then `git pull --ff-only && COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build wa-bridge` on `Gollum`; pair with 8-char phone pairing code; confirm `healthy`, `SELECT COUNT(*) FROM messages` = `0` (fail-closed), and `npm run list-chats` populates.
3. **Phase 2 — Allowlist + Gemini API Smoke Test:** Run `docker compose exec ai-worker python -m app.selftest` (verifies `GEMINI_API_KEY`, `gemini-transcribe-1`, and L2-normalized `gemini-embedding-001`). Allowlist your `"Message Yourself"` JID, confirm hot-reload without reconnect, send 1 text + 1 Chilean Spanish voice note + 1 photo → verify transcript & photo metadata in SQLite and **0 files** in `/run/wa-audio`.
4. **Phase 3 — Real Allowlist & `.txt`/`.zip` Backfill:** Add target contacts/groups; run `import_whatsapp_export.py` twice on exported chats (verify idempotency + Spanish/English hybrid search).
5. **Phase 4 — Read-Only MCP, `Gollum-admin` Wiring & Backups:** Start `wa-mcp` (`127.0.0.1:8765/mcp`), verify write attempt fails (`attempt to write a readonly database`), confirm `agyadmin` (`1001`) gets `Permission denied` on `/srv/whatsapp-mcp/data/db/whatsapp.db`, add `whatsapp-readonly` + `google-calendar` to `/home/agyadmin/.gemini/config/mcp_config.json`, restart `antigravity-cli-daemon.service`, test a cross-source WhatsApp + Calendar query from your phone on `Gollum-admin`, and verify `PRAGMA integrity_check;` on a manual backup.
