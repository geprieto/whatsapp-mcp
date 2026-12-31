# WhatsApp → Gemini (`agy`) Hub (`whatsapp-mcp`)

A passive, privacy-first, **allowlist-only** WhatsApp indexer, voice-note transcriber, hybrid semantic search MCP server, and periodic calendar event digest built to run alongside **Home Assistant**, **Portainer**, and **Antigravity (`agy` / `Gollum-admin`)** on a resource-constrained Ubuntu server (**`Gollum`**, Apple `Macmini7,1`, 3.7 GiB usable RAM) behind **Starlink Residential CGNAT**.

> **Design Principles**
> - **Strictly passive & read-only on WhatsApp:** Never sends messages, never marks messages read (`markOnlineOnConnect: false`), never syncs full message history (`syncFullHistory: false`).
> - **Fail-closed allowlist (2 independent gates):** Only chats explicitly listed in `config/allowlist.json` are ever stored in SQLite or sent to Gemini APIs. Missing or malformed `allowlist.json` defaults to 0 allowed chats.
> - **Zero binary retention:** Images, videos, documents, and stickers are **never downloaded** (metadata & captions only). Allowlisted `.ogg` Opus voice notes are decrypted to a **64 MiB RAM-only `tmpfs`** (`/run/wa-audio`), transcribed with `store=False`, and immediately `unlink()`ed in `finally` (+ startup and 5-minute orphan sweeper).
> - **4-layer least-privilege OS isolation:** Dedicated UIDs (`1000`, `1001`, `1002`), kernel-enforced read-only DB permissions (`0640`), SQLite `?mode=ro` + `PRAGMA query_only=ON`, loopback-only MCP binding (`127.0.0.1:8765`), and a root-owned restricted wrapper for remote alias/allowlist edits.
> - **Zero inbound router port forwarding:** Daily AI chat uses `agy remote-control serve` (`Gollum-admin`); remote deploys use **UniFi Teleport (WiFiman)**; calendar email notifications use client-side Google Calendar deep-link buttons + RFC 5545 `.ics` attachments.

---

## Table of Contents

1. [System Architecture](#1-system-architecture)
2. [Hardware & RAM Footprint on `Gollum`](#2-hardware--ram-footprint-on-gollum)
3. [Security & Isolation Model](#3-security--isolation-model)
4. [Repository Layout](#4-repository-layout)
5. [Services Deep Dive](#5-services-deep-dive)
   - [`wa-bridge` (Node 22 + Baileys 7.3.1)](#wa-bridge-node-22--baileys-731)
   - [`ai-worker` (Python 3.12 + Gemini API + Event Digest)](#ai-worker-python-312--gemini-api--event-digest)
   - [`wa-mcp` (Python 3.12 + `mcp` 2.x Read-Only Server)](#wa-mcp-python-312--mcp-2x-read-only-server)
6. [MCP Tools Reference (`whatsapp-readonly`)](#6-mcp-tools-reference-whatsapp-readonly)
7. [Environment Variables Reference (`.env`)](#7-environment-variables-reference-env)
8. [Full Installation & Deployment Guide](#8-full-installation--deployment-guide)
9. [Day-2 Operations & CLI Reference](#9-day-2-operations--cli-reference)
10. [Troubleshooting & Lessons Learned](#10-troubleshooting--lessons-learned)

---

## 1. System Architecture

```mermaid
flowchart LR
    WA["WhatsApp Servers"] -->|"Passive WSS\n(Baileys 7.3.1)"| Bridge["wa-bridge\nNode 22 Alpine | UID 1000:1002 | 320m\nAllowlist Gate #1 + LID Normalizer"]
    Bridge -->|"Allowlisted text +\nmedia metadata only"| DB[("SQLite WAL\nFTS5 + sqlite-vec\n/srv/whatsapp-mcp/data/db")]
    Bridge -->|"Allowlisted .ogg\nvoice notes only"| Tmpfs["RAM tmpfs\n/run/wa-audio (64m)"]
    Tmpfs -->|"FIFO, concurrency=1\n+ immediate unlink()"| Worker["ai-worker\nPython 3.12 | UID 1000:1002 | 256m\nAllowlist Gate #2"]
    Worker -->|"gemini-transcribe-1 (v1beta, store=False)\ngemini-embedding-001 (768d L2-norm)\ngemini-helium (4h event extraction)"| GemAPI["Gemini API\n(Google AI Ultra Credits)"]
    Worker -->|"Transcript + 768d vec\n+ detected_events"| DB
    Worker -->|"HTML CTA buttons + .ics\n(every 4h, quiet 23:00-08:00)"| SMTP["Gmail SMTP\nsmtp.gmail.com:465"]
    SMTP -->|"Phone & Laptop\n2-tap Add to Calendar"| Inbox["Gmail Inbox"]
    DB -->|"Kernel 0640 + ?mode=ro\n+ PRAGMA query_only=ON"| MCP["wa-mcp\nPython 3.12 | UID 1002:1002 | 192m\n127.0.0.1:8765/mcp (Bearer)"]
    MCP --> Agy["agy remote-control serve\n(agyadmin UID 1001, Gollum-admin)"]
    HA["Home Assistant MCP\n127.0.0.1:8123/api/mcp"] --> Agy
    GCal["@cocal/google-calendar-mcp\n(Node 22 stdio, 0 MiB idle)"] --> Agy
    Ctl["/usr/local/sbin/whatsapp-allowlist-ctl\n(sudo -u geprieto, allowlist.json only)"] -.->|"Hot-reload via\nfs.watch (~250ms)"| Bridge
    Agy -.->|"Skills:\nwhatsapp-contacts-admin"| Ctl
    Phone["Phone / Laptop"] -->|"Antigravity Remote Control\n(works behind Starlink CGNAT)"| Agy
```

---

## 2. Hardware & RAM Footprint on `Gollum`

Target host: Apple `Macmini7,1` (i5-4260U @ 1.40 GHz, 2C/4T, **3.7 GiB usable RAM**, `1.5 GiB` `zstd` `zram` @ priority `100` + `2.0 GiB` disk swapfile @ priority `-2`, Ubuntu 24.04.5 LTS, wired `10.0.1.4/24` behind UniFi Dream Machine + Starlink Residential).

| Component | Observed Steady RAM | Compose `mem_limit` | `cpus` | `oom_score_adj` | Notes |
| :--- | ---: | ---: | ---: | ---: | :--- |
| Ubuntu 24.04.5 + Docker + SSH | ~450 MiB | — | — | — | Host OS baseline |
| `homeassistant` *(existing)* | ~650–740 MiB | *(untouched)* | *(untouched)* | *(untouched)* | Isolated from this stack |
| `portainer` *(existing)* | ~21–27 MiB | *(untouched)* | *(untouched)* | *(untouched)* | Ports `8000`/`9000`/`9443` |
| **`wa-bridge`** | **~52–108 MiB** | `320m` | `0.50` | `+300` | `NODE_OPTIONS=--max-old-space-size=192` |
| **`ai-worker`** | **~47–81 MiB** | `256m` | `0.50` | `+500` | First to be killed under OOM pressure |
| **`wa-mcp`** | **~70–74 MiB** | `192m` | `0.50` | `+400` | Loopback `127.0.0.1:8765`, `read_only: true` |
| `/run/wa-audio` (`tmpfs`) | `0 MiB` | `64m` | — | — | Ephemeral `.ogg` staging only |
| `google-calendar-mcp` | `0 MiB` idle | — | — | — | On-demand stdio child process of `agy` |
| **Observed Available Host RAM** | **~1.9 GiB free** | — | — | — | Out of 3.7 GiB total (~260 MiB for entire WA stack) |

> **Build guardrail:** Always build serially with `COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build` so image builds never compete with Home Assistant for RAM.

---

## 3. Security & Isolation Model

### UID / Filesystem Boundary

| User | UID:GID | Access |
| :--- | :--- | :--- |
| `geprieto` | `1000:1000` | Owns `/srv/whatsapp-mcp` (`0750`), `.env` (`0600`), `secrets/baileys_auth/` (`0700`), `backups/` (`0700`). Runs `wa-bridge` & `ai-worker` as `1000:1002`. |
| `agyadmin` | `1001:1001` | Runs `agy remote-control serve` (`Gollum-admin`). **Zero filesystem traversal** into `/srv/whatsapp-mcp` (`Permission denied`). Talks to `wa-mcp` exclusively via `http://127.0.0.1:8765/mcp` with a 64-char Bearer token, and edits `allowlist.json` exclusively via `/usr/local/sbin/whatsapp-allowlist-ctl`. |
| `wa-mcp-ro` | `1002:1002` | Non-login system user running `wa-mcp` (`read_only: true` rootfs). Group member on `config/` (`2750`) and `data/db/` (`2750`, setgid). |

### SQLite WAL Read-Only Enforcement (Why `0640` + `0660 -shm` instead of Docker `:ro`)
SQLite WAL readers must `mmap` the `-shm` lock index read-write (a Docker `:ro` bind mount breaks live WAL reads). Instead:
- `whatsapp.db` and `whatsapp.db-wal` are `0640 geprieto:wa-mcp-ro` → **Linux kernel rejects any write** from UID `1002` (`sqlite3.OperationalError: attempt to write a readonly database`).
- `whatsapp.db-shm` is `0660 geprieto:wa-mcp-ro` → allows WAL read-mark locking only (contains no table data).
- `data/db/` is `2750 geprieto:wa-mcp-ro` → UID `1002` cannot create or unlink files, and the setgid bit ensures all newly created SQLite files inherit group `1002`.
- Inside Python, `wa-mcp` additionally opens `file:/data/db/whatsapp.db?mode=ro` (`uri=True`) and executes `PRAGMA query_only = ON;` on every connection.

### Restricted Remote Allowlist & Alias Management
`Gollum-admin` (`agyadmin`) can manage contact labels, nicknames/aliases, and whitelisted chats from your phone via the `whatsapp-contacts-admin` skill without gaining access to SQLite, `.env`, or Docker:
- `/usr/local/sbin/whatsapp-allowlist-ctl` (`0755 root:root`, Python 3 stdlib only, zero shell/docker calls) validates JIDs/phone numbers, labels, and aliases and atomically updates `/srv/whatsapp-mcp/config/allowlist.json` (`0640 geprieto:wa-mcp-ro`).
- `/etc/sudoers.d/agyadmin-whatsapp-allowlist` grants strictly `agyadmin ALL=(geprieto) NOPASSWD: /usr/local/sbin/whatsapp-allowlist-ctl`.
- `wa-bridge` (`fs.watch` on `/app/config`), `ai-worker` (`mtime` check), and `wa-mcp` (per-request read) pick up changes automatically in ~250 ms with zero restarts.

---

## 4. Repository Layout

```text
.
├── .env.example                                   # Template for /srv/whatsapp-mcp/.env (0600, gitignored)
├── .gitattributes                                 # Enforces Unix LF endings when pushing from Windows
├── .gitignore                                     # Excludes .env, secrets/, data/, backups/, config/allowlist.json, *.db*
├── compose.yaml                                   # 3-container stack (wa-bridge, ai-worker, wa-mcp) + 64m RAM tmpfs
├── implementation_plan.md                         # Original architecture & phased rollout plan
├── README.md                                      # This guide
├── config/
│   ├── allowlist.example.json                     # Fail-closed template (allowed_jids, labels, aliases, event_scan_exclude_jids)
│   └── vocab.txt                                  # Up to 1,000 custom domain/Chilean terms for gemini-transcribe-1
├── db/
│   └── schema.sql                                 # Canonical SQLite WAL + FTS5 + triggers + detected_events schema
├── scripts/
│   ├── gollum-setup.sh                            # Phase 0 host prep (UID 1002, perms, optional zram & backup timer)
│   ├── backup-db.sh                               # Daily WAL-safe sqlite3 .backup + PRAGMA integrity_check + 14d retention
│   ├── whatsapp-mcp-backup.service                # systemd oneshot unit for backup-db.sh
│   ├── whatsapp-mcp-backup.timer                  # systemd timer (03:30 America/Santiago)
│   ├── wire-agyadmin.sh                           # Wires whatsapp-readonly MCP + skill into agyadmin & verifies DB isolation
│   ├── wire-calendar.sh                           # Installs Node 22 + @cocal/google-calendar-mcp + headless OAuth (port 3500)
│   ├── whatsapp-allowlist-ctl                     # Restricted root-owned allowlist/alias CLI for agyadmin
│   ├── wire-allowlist-ctl.sh                      # Installs wrapper, visudo-checked sudoers, skills & settings.json rules
│   └── agy/
│       ├── mcp_config.snippet.json                # Reference MCP config snippet for /home/agyadmin/.gemini/config/mcp_config.json
│       └── skills/
│           ├── whatsapp-calendar-assistant/SKILL.md  # Cross-source WhatsApp + Google Calendar assistant instructions
│           └── whatsapp-contacts-admin/SKILL.md      # Remote alias, label & whitelist management instructions
└── src/
    ├── bridge/                                    # wa-bridge (Node 22 Alpine, UID 1000:1002)
    │   ├── Dockerfile                             # Multi-stage build (alpine builder with python3/make/g++/git -> slim runtime)
    │   ├── package.json                           # @whiskeysockets/baileys ^7.3.1, better-sqlite3, pino, qrcode
    │   └── src/
    │       ├── index.js                           # Passive Baileys 7.3.1 client, LID sync, pairing code/QR, audio tmpfs staging
    │       ├── allowlist.js                       # Fail-closed Gate #1, JID normalizer, fs.watch + SIGHUP hot-reload
    │       ├── db.js                              # better-sqlite3 WAL writer, lid_map, chat_directory, chmod 0640/0660
    │       └── cli/
    │           ├── list-chats.js                  # `npm run list-chats` directory browser
    │           └── allowlist.js                   # `npm run allowlist` manager (add/remove/label/alias-*/set-audio)
    ├── worker/                                    # ai-worker (Python 3.12 Slim, UID 1000:1002)
    │   ├── Dockerfile
    │   ├── requirements.txt                       # google-genai>=3.8.0, sqlite-vec>=0.1.6
    │   └── app/
    │       ├── config.py                          # WorkerConfig + fail-closed Gate #2 + vocab.txt loader
    │       ├── db.py                              # SQLite WAL + sqlite-vec (768d cosine) + L2 normalization + event_digest queries
    │       ├── gemini_client.py                   # gemini-transcribe-1 (v1beta, store=False), gemini-embedding-001, gemini-helium
    │       ├── worker.py                          # Main loop: FIFO audio transcription, orphan sweeper, batch embeddings, 4h digest
    │       ├── event_digest.py                    # Periodic calendar detector, dedup, Google Calendar deep-links, .ics & Gmail SMTP
    │       ├── selftest.py                        # End-to-end API, sqlite-vec, L2-norm, and tmpfs smoke test
    │       └── import_whatsapp_export.py          # Idempotent .txt/.zip WhatsApp export backfill CLI (Android/iOS ES & EN)
    └── mcp/                                       # wa-mcp (Python 3.12 Slim, UID 1002:1002)
        ├── Dockerfile
        ├── requirements.txt                       # mcp>=2.0.0, uvicorn, google-genai>=3.8.0, sqlite-vec>=0.1.6
        └── app/
            ├── config.py                          # MCPConfig + read-only allowlist labels/aliases snapshot
            ├── db.py                              # ?mode=ro + PRAGMA query_only=ON + accent-folded FTS5 + cosine KNN RRF fusion
            └── server.py                          # mcp 2.x MCPServer Streamable HTTP (/mcp) + constant-time Bearer auth + /healthz
```

---

## 5. Services Deep Dive

### `wa-bridge` (Node 22 + Baileys 7.3.1)
- **Headless Pairing:** Primary method is WhatsApp **Phone Pairing Code** (`WA_PAIRING_PHONE=569XXXXXXXX` → prints `XXXX-XXXX` in logs for *WhatsApp → Linked Devices → Link a Device → Link with phone number instead*). Fallbacks: terminal QR or optional ephemeral SVG server on `127.0.0.1:8766` (`WA_QR_HTTP_PORT=8766`).
- **LID Normalization (`@lid` ↔ `@s.whatsapp.net`):** WhatsApp 2026 accounts frequently deliver DMs and `"Message Yourself"` under `@lid` identifiers. `wa-bridge` harvests LID mappings from `creds.update`, `lid-mapping.update`, `groupFetchAllParticipating` participants, `contacts.*`, and `messaging-history.set` into `lid_map`, transparently resolving incoming `@lid` messages to canonical phone JIDs before checking the allowlist.
- **Passive Directory Discovery (`chat_directory`):** Captures real `conversationTimestamp` / `lastMessageRecvTimestamp` and contact names during initial device link (`messaging-history.set`) and live activity without storing any non-allowlisted message bodies. Group-member `contacts.update` events only enrich existing rows so group chatter never creates fake DM rows.
- **Zero-Retention Media Policy:** Never calls `downloadMediaMessage` on images, videos, documents, or stickers (logs caption + `media_meta_json` only). Only allowlisted `audioMessage` attachments (`<= 50 MiB`) are written atomically to `/run/wa-audio` (`64m` RAM `tmpfs`) and queued in `audio_jobs`.

### `ai-worker` (Python 3.12 + Gemini API + Event Digest)
- **Voice Note Transcription (`gemini-transcribe-1`, `v1beta`, `store=False`):**
  - Processes `audio_jobs` FIFO (`concurrency=1`) after re-verifying Allowlist Gate #2.
  - Uses inline base64 for audio `<= 15 MiB` and transient Files API (`files.upload` + `finally: files.delete()`) for `15–50 MiB`.
  - Runs in `mode={"type": "verbatim"}` with up to 1,000 terms from `/config/vocab.txt` and automatic Chilean Spanish / English code-switching detection.
  - Optional `TRANSCRIBE_MODEL=gemini-3.5-flash-lite` enables single-pass structured JSON `{transcript, language, summary_tags}`.
  - Guarantees `Path.unlink(missing_ok=True)` in `finally` plus a startup & 5-minute orphan sweeper on `/run/wa-audio`.
- **Hybrid Vector Indexing (`gemini-embedding-001`, 768-dim):**
  - Batches allowlisted messages (`length(trim(body)) >= 8`) with `task_type="RETRIEVAL_DOCUMENT"` and `output_dimensionality=768`.
  - Explicitly **L2-normalizes** every 768-dim vector (required for `gemini-embedding-001` below 3072 dims) before upserting into `vec_messages` (`sqlite-vec` cosine index).
- **Periodic Calendar Event Digest (`app/event_digest.py`):**
  - Runs every `EVENT_DIGEST_INTERVAL_HOURS` (default `4h`) inside `ai-worker`'s main loop; respects quiet hours (`23:00–08:00 America/Santiago`), deferring overnight detections into an `08:00` morning digest.
  - Holds the scan cursor back if any voice note in `audio_jobs` is still `pending`/`processing` so voice-note commitments are never skipped.
  - Groups new messages per chat with the preceding 6 messages tagged `[CONTEXT]` vs `[NEW]`, extracts concrete upcoming events via **`gemini-helium`** (`store=False`, strict JSON Schema), and deduplicates via `SHA-256(chat_jid | date | folded_title)` in `detected_events`.
  - Sends zero emails when 0 qualifying events are found. When `>= 1` events are found, sends a mobile- & desktop-friendly HTML + plain-text email via Gmail `SMTP_SSL` containing:
    1. A **`+ Agregar a Google Calendar`** button per event (`https://calendar.google.com/calendar/render?action=TEMPLATE&...&ctz=America/Santiago`) — works on phone & laptop behind Starlink CGNAT with zero inbound server.
    2. An RFC 5545 **`.ics` attachment** per event (UTC timed / `VALUE=DATE` all-day with exclusive end date) for native 1-tap iPhone/macOS/Android calendar import.

### `wa-mcp` (Python 3.12 + `mcp` 2.x Read-Only Server)
- Uses the official Python MCP SDK v2 (`mcp.server.mcpserver.MCPServer`, Streamable HTTP transport, `stateless_http=True`, `json_response=True`) wrapped with a constant-time (`hmac.compare_digest`) Bearer auth ASGI middleware + unauthenticated loopback `/healthz`.
- **Hybrid Search (`hybrid_search`):** Combines FTS5 BM25 (`unicode61 remove_diacritics 2` for Spanish accent folding) and `sqlite-vec` cosine KNN (L2-normalized `gemini-embedding-001` `RETRIEVAL_QUERY`) via Reciprocal Rank Fusion (`RRF`, `k = 60`). Degrades cleanly to `fts5_only_fallback` if offline or if Gemini API is unreachable.
- **Accent-Insensitive Contact Aliases (`list_chats`):** Folds diacritics (`unicodedata.normalize("NFKD")`) across `label`, `aliases`, `display_name`, and `jid` so `"mama"` matches `"mamá"` and `"wife"` resolves your custom alias immediately.

---

## 6. MCP Tools Reference (`whatsapp-readonly`)

Exposed at `http://127.0.0.1:8765/mcp` (requires `Authorization: Bearer <WHATSAPP_MCP_TOKEN>`):

| Tool | Purpose |
| :--- | :--- |
| `list_chats(search="", allowlisted_only=True, limit=50)` | Resolves names, nicknames, accent-insensitive `aliases`, labels, or JIDs to canonical `chat_jid`s with message counts and `America/Santiago` timestamps. Set `allowlisted_only=False` to browse metadata-only `chat_directory` before whitelisting. |
| `hybrid_search(query, chat_jid=None, date_from=None, date_to=None, msg_type=None, limit=15)` | Cross-lingual Spanish/English hybrid FTS5 + cosine KNN (RRF) search over allowlisted messages and voice-note transcripts. |
| `get_chat_history(chat_jid, around_message_id=None, before_id=None, after_id=None, date_from=None, date_to=None, limit=30)` | Expands chronological conversation context around a search hit or within an `America/Santiago` date window. |
| `get_message(message_id)` | Returns full details for a single message ID (`body`, `transcript_status`, `media_meta`, `summary_tags`, `reply_to_wa_msg_id`). |
| `list_detected_events(status=None, limit=20)` | Lists calendar-worthy events detected by the periodic event digest (`pending_email`, `emailed`, `skipped_low_conf`). |
| `get_stats()` | Verifies `read_only_enforced: true` (`PRAGMA query_only`), returns counts by message type/embedding status, pending audio jobs, allowlist count, and `sqlite-vec` version. |

---

## 7. Environment Variables Reference (`.env`)

Stored at `/srv/whatsapp-mcp/.env` (`0600 geprieto:geprieto`, never committed to git):

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | *(required)* | Google AI Studio API key (funded by Google AI Ultra monthly API credits). |
| `WHATSAPP_MCP_TOKEN` | *(required)* | 64-char hex Bearer token (`openssl rand -hex 32`) shared only with `agyadmin`'s `mcp_config.json`. |
| `TZ` | `America/Santiago` | Timezone for logs, MCP timestamps, export imports, and calendar event dates. |
| `WA_UID` / `WA_RO_UID` / `WA_RO_GID` | `1000` / `1002` / `1002` | Host UID/GID mapping (`geprieto=1000`, `wa-mcp-ro=1002`). |
| `WA_PAIRING_PHONE` | *(blank)* | WhatsApp phone digits with country code (e.g. `569XXXXXXXX`) for 8-char pairing code; blank falls back to QR. |
| `WA_QR_HTTP_PORT` | `0` | Optional ephemeral SVG QR fallback port inside `wa-bridge` (`8766` to enable over SSH tunnel). |
| `WA_MAX_AUDIO_BYTES` | `52428800` | Maximum voice-note download size (`50 MiB`, bounded by `64m` tmpfs). |
| `TRANSCRIBE_MODEL` | `gemini-transcribe-1` | Speech-to-text model (`v1beta`, `store=False`). Alternative: `gemini-3.5-flash-lite`. |
| `EMBEDDING_MODEL` / `EMBEDDING_DIM` | `gemini-embedding-001` / `768` | Text embedding model and L2-normalized vector dimension. |
| `TRANSCRIBE_LANGUAGE_CODES` | *(blank)* | Optional comma-separated BCP-47 hints; leave blank for auto ES/EN code-switching. |
| `EVENT_DIGEST_ENABLED` | `false` | Set `true` after configuring Gmail SMTP App Password to enable periodic calendar digests. |
| `EVENT_DIGEST_INTERVAL_HOURS` | `4` | Scan cadence in hours. |
| `EVENT_DIGEST_QUIET_START` / `_END` | `23` / `8` | Local quiet hours (`23:00–08:00`); overnight events wait until `08:00`. Set equal to disable. |
| `EVENT_EXTRACT_MODEL` | `gemini-helium` | Gemini model for structured JSON calendar event extraction (`store=False`). |
| `EVENT_MIN_CONFIDENCE` | `medium` | Minimum event confidence to email (`high`, `medium`, or `low`). |
| `SMTP_HOST` / `SMTP_PORT` | `smtp.gmail.com` / `465` | Outbound SMTP server (`465` uses `SMTP_SSL`; `587` uses `STARTTLS`). |
| `SMTP_USER` / `SMTP_APP_PASSWORD` | *(blank)* | Gmail address and 16-char Google App Password (`myaccount.google.com/apppasswords`). |
| `EVENT_NOTIFY_TO` | *(blank)* | Recipient email address for calendar event digests. |

---

## 8. Full Installation & Deployment Guide

### Phase 0 — Remote Access, Private Repo & Host Prep
1. **UniFi Teleport (Starlink CGNAT):** Enable Teleport in [unifi.ui.com](https://unifi.ui.com) → **Settings → VPN → Teleport** and connect via **WiFiman Desktop**.
2. **Read-Only GitHub Deploy Key on `Gollum`:**
   ```bash
   ssh-keygen -t ed25519 -C "gollum-whatsapp-mcp-deploy" -f ~/.ssh/id_ed25519_whatsapp_mcp -N ""
   cat ~/.ssh/id_ed25519_whatsapp_mcp.pub
   # Add to GitHub -> Repo Settings -> Deploy keys (leave "Allow write access" UNCHECKED)
   ```
   Configure `~/.ssh/config` (`Host github-whatsapp-mcp` → `IdentityFile ~/.ssh/id_ed25519_whatsapp_mcp`), clone to `/srv/whatsapp-mcp`, and run Phase 0 host setup:
   ```bash
   sudo mkdir -p /srv/whatsapp-mcp && sudo chown geprieto:geprieto /srv/whatsapp-mcp
   git clone git@github-whatsapp-mcp:<user>/whatsapp-mcp.git /srv/whatsapp-mcp
   sudo bash /srv/whatsapp-mcp/scripts/gollum-setup.sh --install-zram --install-backup-timer
   ```
3. **Populate `/srv/whatsapp-mcp/.env` (`0600`):** Set `GEMINI_API_KEY`, `WHATSAPP_MCP_TOKEN` (`openssl rand -hex 32`), and `WA_PAIRING_PHONE`.

### Phase 1 — Passive Bridge & Headless Pairing
```bash
cd /srv/whatsapp-mcp
COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build wa-bridge
docker compose logs -f wa-bridge
# Enter the 8-char code in WhatsApp -> Linked Devices -> Link with phone number instead

# Verify fail-closed (0 messages) & passive directory discovery:
sqlite3 /srv/whatsapp-mcp/data/db/whatsapp.db "SELECT COUNT(*) FROM messages;"
docker compose exec wa-bridge npm run list-chats
```

### Phase 2 — AI Worker Smoke Test & Self-Chat Verification
```bash
COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build ai-worker
docker compose exec ai-worker python -m app.selftest

# Allowlist "Message Yourself" (hot-reloads without reconnect):
docker compose exec wa-bridge npm run allowlist -- add 569XXXXXXXX@s.whatsapp.net --label "Message Yourself"

# Send 1 text + 1 voice note + 1 photo, then verify 0 residual files in /run/wa-audio:
docker compose exec ai-worker ls -la /run/wa-audio
```

### Phase 3 — Real Allowlist & Optional Export Backfill
```bash
# Search passive chat directory & allowlist target chats/groups:
docker compose exec wa-bridge npm run list-chats -- --search "familia"
docker compose exec wa-bridge npm run allowlist -- add 56912345678@s.whatsapp.net --label "Juan - Bombas" --aliases "bomba,plomero"

# Optional idempotent .txt/.zip history import (safe to run multiple times):
docker compose exec ai-worker python -m app.import_whatsapp_export \
  --chat-jid 56912345678@s.whatsapp.net \
  --file /data/db/WhatsApp_Chat.zip \
  --my-name "Gabriel"
```

### Phase 4 — Read-Only MCP, `Gollum-admin` Wiring, Google Calendar & Event Digest
1. **Start `wa-mcp` & verify read-only boundary:**
   ```bash
   COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build wa-mcp
   curl -fsS http://127.0.0.1:8765/healthz
   # Must fail with "attempt to write a readonly database":
   docker compose exec wa-mcp python -c "import sqlite3; c=sqlite3.connect('/data/db/whatsapp.db'); c.execute('DELETE FROM messages')"
   ```
2. **Wire `whatsapp-readonly` MCP & assistant skill into `Gollum-admin` (`agyadmin`):**
   ```bash
   sudo bash /srv/whatsapp-mcp/scripts/wire-agyadmin.sh
   ```
3. **Wire `@cocal/google-calendar-mcp` (Node 22 + headless OAuth over SSH tunnel on port `3500`):**
   - Enable **Google Calendar API** in Google Cloud Console, create a **Desktop app** OAuth client, `scp` the JSON to `Gollum:/tmp/gcp-oauth.keys.json` (`0600`), then run:
     ```bash
     ssh -t -L 3500:127.0.0.1:3500 -L 3501:127.0.0.1:3501 gollum "sudo bash /srv/whatsapp-mcp/scripts/wire-calendar.sh"
     ```
   - Open the printed Google OAuth URL in your browser and approve access. *(Tip: Publish the personal OAuth app under Google Auth Platform → Audience so refresh tokens don't expire every 7 days.)*
4. **Enable remote alias & whitelist skills for `Gollum-admin`:**
   ```bash
   sudo bash /srv/whatsapp-mcp/scripts/wire-allowlist-ctl.sh
   ```
5. **Enable the 4-hour Calendar Event Digest:**
   - Generate a 16-char Google App Password at [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords), set `EVENT_DIGEST_ENABLED=true` + `SMTP_*` + `EVENT_NOTIFY_TO` in `/srv/whatsapp-mcp/.env`, recreate `ai-worker`, and test:
     ```bash
     docker compose up -d ai-worker
     docker compose exec ai-worker python -m app.event_digest --send-test-email
     ```

---

## 9. Day-2 Operations & CLI Reference

### Managing Allowlist, Labels & Aliases
```bash
# List all allowlisted chats, labels, and aliases
docker compose exec wa-bridge npm run allowlist -- list

# Add a chat (accepts full JID or raw phone digits) with label & aliases
docker compose exec wa-bridge npm run allowlist -- add 56912345678 --label "Juan - Bombas" --aliases "plomero,bomba"

# Update label or add/remove aliases (hot-reloads live in ~250ms)
docker compose exec wa-bridge npm run allowlist -- label 56912345678 "Juan Pérez"
docker compose exec wa-bridge npm run allowlist -- alias-add 56912345678 "gasfiter,tecnico"
docker compose exec wa-bridge npm run allowlist -- alias-remove 56912345678 "tecnico"

# Remove a chat from the allowlist
docker compose exec wa-bridge npm run allowlist -- remove 56912345678

# Same operations from Gollum-admin (via agy skills / restricted sudoers wrapper):
sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl list
sudo -u geprieto /usr/local/sbin/whatsapp-allowlist-ctl alias-add 56974661975@s.whatsapp.net "wife,esposa"
```

### Event Digest & Backfill CLIs
```bash
# Preview event extraction over the last 12 hours without saving or emailing
docker compose exec ai-worker python -m app.event_digest --since-hours 12 --dry-run

# Send a realistic 1-event test email (verifies SMTP, HTML button & .ics attachment)
docker compose exec ai-worker python -m app.event_digest --send-test-email

# Immediately email any events currently queued during quiet hours
docker compose exec ai-worker python -m app.event_digest --flush-pending

# Re-run Gemini API + sqlite-vec + tmpfs health self-test
docker compose exec ai-worker python -m app.selftest
```

### Deploying Code Updates, Backups & Safe Cleanup
```bash
# Push from dev machine -> pull & serial rebuild on Gollum:
ssh gollum "cd /srv/whatsapp-mcp && git pull --ff-only && COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build --remove-orphans"

# Manual WAL-safe backup (automatic timer runs daily at 03:30 America/Santiago, 14-day retention):
/srv/whatsapp-mcp/scripts/backup-db.sh

# Scoped Docker image cleanup ONLY (NEVER run global `docker system prune -a` alongside Home Assistant):
docker image prune -f --filter "label=com.docker.compose.project=whatsapp-mcp"
```

---

## 10. Troubleshooting & Lessons Learned

- **LID History Sync (`dropping spoofed self-only protocolMessage`):** Baileys 6.7.x (`legacy`) dropped WhatsApp's `HISTORY_SYNC_NOTIFICATION` when sent from a user's `@lid` before `me.lid` populated. Upgrading to **`@whiskeysockets/baileys@7.3.1`** (ESM, dynamically imported in Node 22) resolved LID history sync and populated real `conversationTimestamp` values for all chats.
- **Alpine `npm install` missing `git`:** `@whiskeysockets/baileys` pulls a transitive dependency via git, so `src/bridge/Dockerfile`'s `builder` stage installs `python3 make g++ git` while the `runtime` stage remains clean `node:22-alpine`.
- **SQLite WAL `-shm` permissions:** `wa-mcp` (UID `1002`) requires read-only `0640` on `.db`/`.db-wal` and group-writable `0660` on `.db-shm` inside a `2750` setgid directory. Both `wa-bridge` and `ai-worker` automatically enforce these modes after writes.
- **`mcp` Python SDK 2.x:** `mcp>=2.0.0` renamed `mcp.server.fastmcp.FastMCP` to `mcp.server.mcpserver.MCPServer` and moved `streamable_http_path`, `stateless_http`, and `json_response` onto `mcp.streamable_http_app(...)`.
- **Headless `@cocal/google-calendar-mcp` OAuth callback:** Uses loopback ports **`3500–3505`** (`ssh -t -L 3500:127.0.0.1:3500 -L 3501:127.0.0.1:3501 gollum ...`). If `ssh -L` lingers after the script prints `Done!`, press `Ctrl+C` (the browser simply kept an HTTP keep-alive socket open).
- **Windows → Ubuntu line endings:** `.gitattributes` enforces `eol=lf` across `.sh`, `.py`, `.js`, `.sql`, `.yaml`, `.service`, and `.timer` files so scripts authored on Windows always execute cleanly on Ubuntu.
