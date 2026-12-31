# WhatsApp → AI Assistant Hub (`whatsapp-mcp`)

A self-hosted, privacy-first, **allowlist-only** WhatsApp indexer, voice-note transcriber, hybrid semantic search **MCP (Model Context Protocol)** server, and automated **WhatsApp-to-Calendar** email digest.

Built to run comfortably on any low-RAM Linux machine (a 4 GB mini-PC, old laptop, Raspberry Pi, or home server) — even behind residential **CGNAT** with **zero router port forwarding**.

### Why This Project Exists
- **Query your WhatsApp chats & voice notes from any AI assistant** (Antigravity / `agy`, Claude, or any MCP-compatible client) using both exact keywords (accent-insensitive) and cross-lingual semantic search (e.g., ask in English and find Spanish voice notes).
- **Never miss calendar commitments buried in chats:** Every `X` hours, an AI worker scans newly received allowlisted messages for concrete upcoming events and emails you an actionable digest with **`+ Add to Google Calendar`** buttons and attached **`.ics`** calendar files — working on both phone and laptop with zero public webhooks.
- **Strict privacy & least-privilege by design:**
  - **Passive & read-only on WhatsApp:** Never sends messages, never marks chats read, never syncs full message history.
  - **Fail-closed allowlist (2 independent gates):** Only chats you explicitly allowlist are stored in SQLite or sent to the Gemini API. If `allowlist.json` is missing or malformed, **0 chats** are indexed.
  - **Zero binary retention:** Images, videos, documents, and stickers are **never downloaded** (only captions and metadata are logged). Allowlisted `.ogg` Opus voice notes are decrypted into a **64 MiB RAM-only `tmpfs`**, transcribed with `store=False`, and immediately unlinked.
  - **Kernel-enforced read-only MCP boundary:** The MCP server runs as an unprivileged read-only UID (`1002`), reads SQLite via `?mode=ro` + `PRAGMA query_only=ON`, and exposes only a loopback Bearer-authenticated HTTP endpoint (`127.0.0.1:8765/mcp`).

---

## Table of Contents

1. [What's Included in This Repository](#1-whats-included-in-this-repository)
2. [Architecture Overview](#2-architecture-overview)
3. [Resource Footprint (Low-RAM Friendly)](#3-resource-footprint-low-ram-friendly)
4. [Security & Privacy Model](#4-security--privacy-model)
5. [Repository Structure](#5-repository-structure)
6. [Quickstart & Deployment](#6-quickstart--deployment)
7. [MCP Tools Reference](#7-mcp-tools-reference)
8. [Configuration Reference (`.env` & `allowlist.json`)](#8-configuration-reference-env--allowlistjson)
9. [Day-2 CLI & Operations](#9-day-2-cli--operations)
10. [Troubleshooting](#10-troubleshooting)

---

## 1. What's Included in This Repository

| Capability | Included Here? | Implementation |
| :--- | :--- | :--- |
| **WhatsApp Passive Bridge** | **Full code included** (`src/bridge/`) | Node 22 + `@whiskeysockets/baileys` v7 (`7.3.1`), phone pairing code & QR fallback, LID (`@lid`) ↔ phone JID normalization, fail-closed hot-reloadable allowlist + contact aliases, passive `chat_directory`, zero-retention media metadata, RAM `tmpfs` audio staging. |
| **Voice Transcription & Semantic Embeddings** | **Full code included** (`src/worker/`) | Python 3.12 + `google-genai` (`gemini-transcribe-1` `v1beta` `store=False` + custom `vocab.txt`, `gemini-embedding-001` 768-dim L2-normalized vectors in `sqlite-vec`), orphan audio sweeper, smoke-test CLI (`selftest`), and idempotent `.txt`/`.zip` WhatsApp export backfill CLI. |
| **Periodic Event Detector & Email Digest** | **Full code included** (`src/worker/app/event_digest.py`) | Scans new allowlisted threads every `X` hours (quiet-hours aware) using `gemini-helium` structured JSON (`store=False`), deduplicates in SQLite, and sends mobile/desktop HTML emails with pre-filled Google Calendar deep-link buttons + RFC 5545 `.ics` attachments via standard SMTP (Gmail App Password or any SMTP server). |
| **Read-Only WhatsApp MCP Server** | **Full code included** (`src/mcp/`) | Python 3.12 + official `mcp` v2 (`MCPServer`, Streamable HTTP on `127.0.0.1:8765/mcp`), Bearer token auth, hybrid FTS5 BM25 + `sqlite-vec` cosine KNN (RRF `k=60`) with clean offline FTS5 fallback, accent-insensitive contact alias search. |
| **Google Calendar MCP Integration** | **Setup script, config snippet & AI skill included** (`scripts/wire-calendar.sh`, `scripts/agy/`) | Installs and configures the open-source [`@cocal/google-calendar-mcp`](https://www.npmjs.com/package/@cocal/google-calendar-mcp) stdio server with headless SSH-tunneled Google Cloud Desktop OAuth (`ports 3500–3505`). Bring your own free Google Cloud OAuth JSON. |
| **Remote Contact Alias & Whitelist Skill** | **Full code included** (`scripts/whatsapp-allowlist-ctl`, `scripts/agy/skills/`) | Root-owned, argument-validated wrapper + sudoers installer + AI assistant skills so you can manage contact aliases and allowlisted chats remotely without granting the AI user database or Docker access. |
| **Automated WAL-Safe Backups** | **Full scripts & systemd units included** (`scripts/`) | Daily `sqlite3 .backup` + `PRAGMA integrity_check` + 14-day retention (database only; excludes credentials). |

> **Note on Email:** Outbound email notifications for the calendar digest are built in (using Python's stdlib `smtplib` with Gmail SMTP App Password or any SMTP relay). Inbound Gmail reading/searching is not part of this stack.

---

## 2. Architecture Overview

```mermaid
flowchart LR
    WA["WhatsApp Servers"] -->|"Passive WebSocket\n(Baileys v7)"| Bridge["wa-bridge\nNode 22 Alpine | 320m\nAllowlist Gate #1 + LID Map"]
    Bridge -->|"Allowlisted text +\nmedia metadata only"| DB[("SQLite WAL\nFTS5 + sqlite-vec")]
    Bridge -->|"Allowlisted .ogg\nvoice notes only"| Tmpfs["RAM tmpfs\n/run/wa-audio (64m)"]
    Tmpfs -->|"FIFO concurrency=1\n+ immediate unlink()"| Worker["ai-worker\nPython 3.12 | 256m\nAllowlist Gate #2"]
    Worker -->|"gemini-transcribe-1 (store=False)\ngemini-embedding-001 (768d L2)\ngemini-helium (event digest)"| GemAPI["Gemini API"]
    Worker -->|"Transcript + 768d vec\n+ detected_events"| DB
    Worker -->|"HTML Calendar buttons + .ics\n(every X hours, quiet-hours aware)"| SMTP["SMTP Server\n(e.g. Gmail App Password)"]
    SMTP -->|"Works on Phone & Laptop\n(no inbound server needed)"| Inbox["Email Inbox"]
    DB -->|"Kernel 0640 + ?mode=ro\n+ PRAGMA query_only=ON"| MCP["wa-mcp\nPython 3.12 | 192m\n127.0.0.1:8765/mcp (Bearer)"]
    MCP --> Agent["MCP Client / AI Agent\n(e.g. agy remote-control,\nClaude, etc.)"]
    GCal["@cocal/google-calendar-mcp\n(optional stdio MCP)"] --> Agent
    Ctl["/usr/local/sbin/whatsapp-allowlist-ctl\n(optional restricted wrapper)"] -.->|"Hot-reloads allowlist.json\nvia fs.watch (~250ms)"| Bridge
    Agent -.->|"Optional contacts-admin skill"| Ctl
```

---

## 3. Resource Footprint (Low-RAM Friendly)

Designed to coexist safely alongside other home-lab services (such as Home Assistant or Portainer) on a **4 GB RAM** Linux host:

| Container / Component | Typical Steady RAM | Compose `mem_limit` | `cpus` | `oom_score_adj` | Purpose |
| :--- | ---: | ---: | ---: | ---: | :--- |
| **`wa-bridge`** (Node 22 Alpine) | ~55–110 MiB | `320m` | `0.50` | `+300` | Passive WhatsApp listener (`--max-old-space-size=192`) |
| **`ai-worker`** (Python 3.12 Slim) | ~45–85 MiB | `256m` | `0.50` | `+500` | Transcription, 768d embeddings, periodic event digest |
| **`wa-mcp`** (Python 3.12 Slim) | ~70–75 MiB | `192m` | `0.50` | `+400` | Read-only Streamable HTTP MCP (`127.0.0.1:8765`) |
| `/run/wa-audio` (`tmpfs`) | `0 MiB` idle | `64m` | — | — | Ephemeral RAM-only `.ogg` staging |
| `google-calendar-mcp` *(optional)* | `0 MiB` idle | — | — | — | On-demand stdio MCP child process |
| **Total Stack Steady RAM** | **~170–270 MiB** | **~832 MiB cap** | — | — | Coexists cleanly on 4 GB hosts |

> **Tip for low-RAM hosts:** Always build serially with `COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build`, and optionally enable `zram` (`systemd-zram-generator`) so cold pages compress in RAM before hitting disk swap.

---

## 4. Security & Privacy Model

1. **Three-User OS Boundary (Least Privilege):**
   - **Stack owner (`UID 1000`):** Owns the deployment directory (`0750`), `.env` (`0600`), `secrets/baileys_auth/` (`0700`), and `backups/` (`0700`). Runs `wa-bridge` and `ai-worker` as `1000:1002`.
   - **Read-only MCP user (`wa-mcp-ro`, `UID/GID 1002`):** Non-login system user running `wa-mcp` with `read_only: true` root filesystem.
   - **AI agent user (`UID 1001`, optional):** Has **zero** filesystem traversal into the stack directory; can only call `http://127.0.0.1:8765/mcp` with its Bearer token.
2. **Kernel + SQLite Read-Only Enforcement on WAL Mode:**
   - SQLite WAL readers require read-write `mmap` on `-shm` lock files (which breaks standard Docker `:ro` bind mounts).
   - Instead, `whatsapp.db` and `whatsapp.db-wal` are `0640` (`1000:1002`), `whatsapp.db-shm` is `0660` (`1000:1002`), and `data/db/` is `2750` (setgid). The Linux kernel rejects any write from `wa-mcp` (`UID 1002`), backed by `file:/data/db/whatsapp.db?mode=ro` and `PRAGMA query_only = ON;` inside Python.
3. **Fail-Closed Double Allowlist:**
   - **Gate #1 (`wa-bridge`):** Drops non-allowlisted message bodies and media before any SQLite insert or audio download; populates only a metadata-only `chat_directory` (`jid`, `display_name`, `last_seen_at`) and `lid_map`.
   - **Gate #2 (`ai-worker`):** Independently verifies `allowlist.json` (`:ro` mount) before any Gemini transcription, embedding, or event-extraction API call.
4. **Zero-Retention Audio & Server Privacy:**
   - All Gemini Interactions API calls pass `store=False`.
   - Voice notes live strictly in RAM `tmpfs` (`/run/wa-audio`) and are deleted in `finally` immediately after transcription (files > 15 MiB uploaded via Files API are deleted remotely in `finally` as well).
   - Non-audio media binaries (photos, videos, documents, stickers) are never downloaded.
5. **Zero Inbound Ports:**
   - `wa-bridge` and `ai-worker` publish **0 host ports**; `wa-mcp` binds strictly to `127.0.0.1:8765`.
   - Calendar email notifications embed client-side Google Calendar template deep-links (`https://calendar.google.com/calendar/render?action=TEMPLATE&...`) and `.ics` attachments — no public webhook or reverse proxy required.

---

## 5. Repository Structure

```text
.
├── compose.yaml                  # 3-container Docker Compose stack + 64m RAM tmpfs
├── .env.example                  # All environment variables with defaults & docs
├── .gitattributes                # Enforces Unix LF endings across Windows/Linux
├── config/
│   ├── allowlist.example.json    # Fail-closed allowlist, labels, aliases & scan exclusions
│   └── vocab.txt                 # Optional custom vocabulary (up to 1,000 terms) for STT
├── db/
│   └── schema.sql                # SQLite WAL schema (chat_directory, lid_map, messages, FTS5, audio_jobs, detected_events)
├── src/
│   ├── bridge/                   # wa-bridge: Node 22 + Baileys 7.3.1 passive listener & CLIs
│   ├── worker/                   # ai-worker: Python 3.12 + Gemini STT, 768d embeddings, export backfill, 4h event digest
│   └── mcp/                      # wa-mcp: Python 3.12 + mcp v2 read-only Streamable HTTP server
└── scripts/
    ├── host-setup.sh             # Host prep helper (creates UID 1002 user, strict perms, optional zram & backup timer)
    ├── backup-db.sh              # Daily WAL-safe sqlite3 .backup + integrity check + 14-day retention
    ├── whatsapp-mcp-backup.*     # systemd service & timer templates
    ├── wire-agent.sh             # Wires whatsapp-readonly MCP + assistant skill into a dedicated agent user
    ├── wire-calendar.sh          # Installs Node 22 + @cocal/google-calendar-mcp + SSH-tunneled OAuth
    ├── whatsapp-allowlist-ctl    # Restricted root-owned CLI for safe remote alias/allowlist edits
    ├── wire-allowlist-ctl.sh     # Installs wrapper, visudo-checked sudoers rule & agent skills
    └── agy/                      # Reference MCP config snippet + agent SKILL.md definitions
```

---

## 6. Quickstart & Deployment

### Prerequisites
- Linux host with **Docker** + **Docker Compose v2+**, `sqlite3`, and `openssl`.
- A **Gemini API key** from [Google AI Studio](https://aistudio.google.com).
- *(Optional, for calendar email digests)* A Gmail account with a 16-character **Google App Password** ([myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords)), or any SMTP server.
- *(Optional, for live Google Calendar MCP)* A Google Cloud project with **Google Calendar API** enabled and a **Desktop App** OAuth client JSON.

### Step 1 — Clone & Prepare Host Permissions
```bash
sudo mkdir -p /srv/whatsapp-mcp && sudo chown "$USER:$USER" /srv/whatsapp-mcp
git clone <your-repo-url> /srv/whatsapp-mcp
cd /srv/whatsapp-mcp

# Creates wa-mcp-ro (UID/GID 1002), applies strict permissions, copies .env & fail-closed allowlist.json.
# Supports optional env overrides: ADMIN_USER, REPO_DIR, TZ
sudo TZ=UTC bash scripts/host-setup.sh --install-zram --install-backup-timer
```

### Step 2 — Configure `.env`
Generate a random MCP Bearer token and edit `.env` (`chmod 0600`):
```bash
openssl rand -hex 32
nano /srv/whatsapp-mcp/.env
```
Minimum required values:
```env
GEMINI_API_KEY=your-gemini-api-key
WHATSAPP_MCP_TOKEN=your-64-char-hex-token
TZ=America/Santiago          # Set to your local IANA timezone (e.g. America/New_York, Europe/Madrid, UTC)
WA_PAIRING_PHONE=569XXXXXXXX # Digits only with country code (or leave empty for terminal QR)
```

### Step 3 — Start `wa-bridge` & Pair WhatsApp
```bash
COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build wa-bridge
docker compose logs -f wa-bridge
```
Enter the printed 8-character code in **WhatsApp → Linked Devices → Link a Device → Link with phone number instead** (or scan the QR if `WA_PAIRING_PHONE` is empty).

Verify fail-closed storage (`0` messages) and browse discovered chats:
```bash
sqlite3 data/db/whatsapp.db "SELECT COUNT(*) FROM messages;"
docker compose exec wa-bridge npm run list-chats
```

### Step 4 — Start `ai-worker`, Run Self-Test & Allowlist Chats
```bash
COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build ai-worker
docker compose exec ai-worker python -m app.selftest
```
Allowlist your first chat (e.g. `"Message Yourself"` or a test contact — hot-reloads without dropping WhatsApp):
```bash
docker compose exec wa-bridge npm run allowlist -- add 569XXXXXXXX --label "Message Yourself" --aliases "me,notes"
```
Send a text message, a short voice note, and a photo to that chat, then verify SQLite has the transcript + photo metadata and `/run/wa-audio` has **0 files**:
```bash
docker compose exec ai-worker ls -la /run/wa-audio
```

### Step 5 — Start Read-Only `wa-mcp` & Connect Your MCP Client
```bash
COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build wa-mcp
curl -fsS http://127.0.0.1:8765/healthz
# Expected: {"ok": true, "db_ready": true, "query_only": 1}

# Verify kernel read-only protection (must fail with "attempt to write a readonly database"):
docker compose exec wa-mcp python -c "import sqlite3; c=sqlite3.connect('/data/db/whatsapp.db'); c.execute('DELETE FROM messages')"
```

Point any MCP client (Antigravity `agy`, Claude Desktop/Code, etc.) to `http://127.0.0.1:8765/mcp`:
```json
{
  "mcpServers": {
    "whatsapp-readonly": {
      "url": "http://127.0.0.1:8765/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_WHATSAPP_MCP_TOKEN"
      }
    }
  }
}
```
*(If using `agy` with a dedicated agent user, see `scripts/wire-agent.sh`, `scripts/wire-calendar.sh`, and `scripts/wire-allowlist-ctl.sh` — all support `AGENT_USER=...` and `ADMIN_USER=...` overrides.)*

### Step 6 — Optional: Enable Periodic Calendar Event Digest Emails
Add SMTP settings to `.env`:
```env
EVENT_DIGEST_ENABLED=true
EVENT_DIGEST_INTERVAL_HOURS=4
EVENT_DIGEST_QUIET_START=23
EVENT_DIGEST_QUIET_END=8
EVENT_EXTRACT_MODEL=gemini-helium
EVENT_MIN_CONFIDENCE=medium
SMTP_HOST=smtp.gmail.com
SMTP_PORT=465
SMTP_USER=you@gmail.com
SMTP_APP_PASSWORD=xxxx xxxx xxxx xxxx
EVENT_NOTIFY_TO=you@gmail.com
```
Restart `ai-worker` and send a test email to verify the **`+ Add to Google Calendar`** button and `.ics` attachment on both phone and laptop:
```bash
docker compose up -d ai-worker
docker compose exec ai-worker python -m app.event_digest --send-test-email
```

### Step 7 — Optional: Add Live Google Calendar MCP
1. In [Google Cloud Console](https://console.cloud.google.com), enable **Google Calendar API**, configure OAuth Consent (add yourself as a Test User, or publish for personal use so refresh tokens don't expire every 7 days), and create a **Desktop App** OAuth Client JSON.
2. Copy the JSON to `/tmp/gcp-oauth.keys.json` (`chmod 0600`) on your server and run over an SSH tunnel forwarding loopback OAuth ports `3500–3501`:
   ```bash
   ssh -t -L 3500:127.0.0.1:3500 -L 3501:127.0.0.1:3501 user@your-server \
     "sudo bash /srv/whatsapp-mcp/scripts/wire-calendar.sh"
   ```
3. Open the printed Google OAuth URL in your browser and approve access.

---

## 7. MCP Tools Reference

All tools exposed by `wa-mcp` (`http://127.0.0.1:8765/mcp`) are strictly read-only:

| Tool | Description |
| :--- | :--- |
| `list_chats(search="", allowlisted_only=True, limit=50)` | Resolves names, labels, accent-insensitive `aliases`, or phone numbers to canonical `chat_jid` values with message counts and local timestamps. Set `allowlisted_only=False` to browse passive directory metadata before whitelisting. |
| `hybrid_search(query, chat_jid=None, date_from=None, date_to=None, msg_type=None, limit=15)` | Cross-lingual hybrid search fusing accent-insensitive FTS5 BM25 + `sqlite-vec` cosine KNN via RRF (`k=60`). Automatically falls back to FTS5-only if offline. |
| `get_chat_history(chat_jid, around_message_id=None, before_id=None, after_id=None, date_from=None, date_to=None, limit=30)` | Returns chronological conversation context around a search hit or within a date window. |
| `get_message(message_id)` | Returns full details, transcript status, tags, and media metadata for a single message ID. |
| `list_detected_events(status=None, limit=20)` | Lists upcoming events detected by the periodic event digest (`pending_email`, `emailed`, `skipped_low_conf`). |
| `get_stats()` | Returns index health, message counts by type, embedding coverage, pending audio jobs, and `read_only_enforced` confirmation. |

---

## 8. Configuration Reference (`.env` & `allowlist.json`)

### `config/allowlist.json` Format
```json
{
  "version": 1,
  "fail_closed": true,
  "transcribe_audio": true,
  "allowed_jids": [
    "15551234567@s.whatsapp.net",
    "120363012345678901@g.us"
  ],
  "labels": {
    "15551234567@s.whatsapp.net": "Alex",
    "120363012345678901@g.us": "Family"
  },
  "aliases": {
    "15551234567@s.whatsapp.net": ["wife", "esposa", "partner"]
  },
  "event_scan_exclude_jids": []
}
```
- `labels` and `aliases` are searched **accent-insensitively** by `wa-mcp` (`list_chats`).
- `event_scan_exclude_jids` optionally skips noisy commercial/automated chats from event extraction while keeping them searchable.
- `config/vocab.txt` accepts up to 1,000 custom proper nouns, locations, and jargon (one per line) to bias `gemini-transcribe-1`.

### Key `.env` Variables
See [`.env.example`](.env.example) for the complete annotated list covering Gemini models (`TRANSCRIBE_MODEL`, `EMBEDDING_MODEL`, `EVENT_EXTRACT_MODEL`), `TZ`, pairing options, audio size limits, event digest interval/quiet hours, and SMTP settings.

---

## 9. Day-2 CLI & Operations

### Allowlist, Labels & Aliases
```bash
# Discover chats from passive directory
docker compose exec wa-bridge npm run list-chats -- --search "family"

# Manage allowlist, labels & aliases (hot-reloads live in ~250ms)
docker compose exec wa-bridge npm run allowlist -- list
docker compose exec wa-bridge npm run allowlist -- add 15551234567 --label "Alex" --aliases "wife,esposa"
docker compose exec wa-bridge npm run allowlist -- label 15551234567 "Alex Smith"
docker compose exec wa-bridge npm run allowlist -- alias-add 15551234567 "partner"
docker compose exec wa-bridge npm run allowlist -- alias-remove 15551234567 "partner"
docker compose exec wa-bridge npm run allowlist -- remove 15551234567
```

### Export Backfill & Event Digest Testing
```bash
# Idempotent import of exported WhatsApp .txt or .zip chats (Android & iOS, ES & EN)
docker compose exec ai-worker python -m app.import_whatsapp_export \
  --chat-jid 15551234567@s.whatsapp.net \
  --file /data/db/WhatsApp_Chat.zip \
  --my-name "Your Name"

# Dry-run calendar event extraction over the last 12 hours (no DB writes or email)
docker compose exec ai-worker python -m app.event_digest --since-hours 12 --dry-run

# Send a test digest email / flush queued overnight events
docker compose exec ai-worker python -m app.event_digest --send-test-email
docker compose exec ai-worker python -m app.event_digest --flush-pending

# End-to-end API, sqlite-vec, L2-norm, and tmpfs check
docker compose exec ai-worker python -m app.selftest
```

### Updating, Backups & Scoped Cleanup
```bash
# Pull & rebuild serially (safe on low-RAM hosts)
git pull --ff-only && COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build --remove-orphans

# Manual WAL-safe backup + PRAGMA integrity_check
./scripts/backup-db.sh

# Clean only this project's dangling images (safe alongside other Docker stacks)
docker image prune -f --filter "label=com.docker.compose.project=whatsapp-mcp"
```

---

## 10. Troubleshooting

- **Missing historical chat activity / LID issues:** Ensure `wa-bridge` is running `@whiskeysockets/baileys` **v7+** (`^7.3.1`). Earlier 6.x versions can drop WhatsApp's `HISTORY_SYNC_NOTIFICATION` when sent from a `@lid` identity before `me.lid` initializes.
- **SQLite `attempt to write a readonly database` on reads:** Verify `data/db/whatsapp.db-shm` is `0660` and owned by group `1002` (`wa-mcp-ro`), while `.db` and `.db-wal` remain `0640`.
- **Google Calendar OAuth tunnel stays open after finishing:** `@cocal/google-calendar-mcp` uses loopback ports `3500–3505`; after consent succeeds, close the browser tab or press `Ctrl+C` to close the keep-alive SSH tunnel.
- **Google OAuth token expires after 7 days:** In Google Cloud Console → *Google Auth Platform → Audience*, switch the personal app from **Testing** to **Published** (no Google verification review is required for personal use).
- **Windows → Linux script line endings:** `.gitattributes` enforces Unix `LF` line endings automatically so shell/systemd scripts pushed from Windows run cleanly on Linux.
