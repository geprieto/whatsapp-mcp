# WhatsApp → Gemini (`agy`) Hub (`whatsapp-mcp`)

Passive, allowlist-only, zero-binary-retention WhatsApp indexer + read-only MCP server designed to coexist with **Home Assistant**, **Portainer**, and **`agy` (`Gollum-admin`)** on `Gollum` (3.7 GiB RAM, Ubuntu 24.04.5 LTS).

See [implementation_plan.md](./implementation_plan.md) for the full architecture, RAM budget, and security design.

## Components

- **`wa-bridge`** (`src/bridge`, Node 22 Alpine, UID `1000:1002`, `320m`): Passive Baileys listener. Populates metadata-only `chat_directory` with LID normalization, enforces fail-closed **Allowlist Gate #1** (`fs.watch` + `SIGHUP` hot-reload), never downloads images/videos/documents/stickers, and stages allowlisted `.ogg` voice notes to RAM `tmpfs` (`/run/wa-audio`, `64m`).
- **`ai-worker`** (`src/worker`, Python 3.12 Slim, UID `1000:1002`, `256m`): Enforces **Allowlist Gate #2**, transcribes staged `.ogg` voice notes FIFO (`concurrency=1`) via **`gemini-transcribe-1`** (`v1beta`, `store=False`, verbatim + `/config/vocab.txt`) and immediately `unlink()`s every audio file in `finally` (+ startup & 5-min orphan sweeper), embeds allowlisted messages with **`gemini-embedding-001`** (768-dim L2-normalized) into `sqlite-vec`, and includes `app.selftest` + idempotent `.txt`/`.zip` `app.import_whatsapp_export`.
- **`wa-mcp`** (`src/mcp`, Python 3.12 Slim, UID `1002:1002`, `192m`): Strictly read-only FastMCP Streamable HTTP server bound to `127.0.0.1:8765/mcp` with Bearer auth. Kernel enforces read-only on `whatsapp.db` (`0640 1000:1002`), backed by `?mode=ro` + `PRAGMA query_only=ON`. Fuses FTS5 BM25 (`unicode61 remove_diacritics 2`) + `sqlite-vec` cosine KNN via RRF (`k=60`), degrading cleanly to FTS5-only if offline.

## Quickstart on `Gollum`

### Phase 0 — Host Prep & Secrets
```bash
# On Gollum (as geprieto, after cloning to /srv/whatsapp-mcp)
sudo bash /srv/whatsapp-mcp/scripts/gollum-setup.sh --install-zram --install-backup-timer

# Generate Bearer token & edit .env (chmod 0600)
openssl rand -hex 32
nano /srv/whatsapp-mcp/.env
```

### Phase 1 — Passive Bridge & Phone Pairing
```bash
cd /srv/whatsapp-mcp
COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build wa-bridge
docker compose logs -f wa-bridge
# Enter the 8-char code in WhatsApp -> Linked Devices -> Link with phone number instead

# Verify fail-closed (0 messages stored) and chat directory discovery:
sqlite3 /srv/whatsapp-mcp/data/db/whatsapp.db "SELECT COUNT(*) FROM messages;"
docker compose exec wa-bridge npm run list-chats
```

### Phase 2 — AI Worker Smoke Test & Self-Chat Verification
```bash
COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build ai-worker
docker compose exec ai-worker python -m app.selftest

# Allowlist your "Message Yourself" JID (hot-reloads without restarting Baileys):
docker compose exec wa-bridge npm run allowlist -- add 569XXXXXXXX@s.whatsapp.net --label "Me"

# Send 1 text + 1 voice note + 1 photo, then verify zero files remain in tmpfs:
docker compose exec ai-worker ls -la /run/wa-audio
```

### Phase 3 — Real Allowlist & `.txt`/`.zip` Export Backfill
```bash
docker compose exec wa-bridge npm run list-chats -- --search "bomba"
docker compose exec wa-bridge npm run allowlist -- add 56912345678@s.whatsapp.net --label "Juan - Bombas"

# Copy export into /srv/whatsapp-mcp/data/ (or mount temporarily) and run twice to verify idempotency:
docker compose exec ai-worker python -m app.import_whatsapp_export \
  --chat-jid 56912345678@s.whatsapp.net \
  --file /data/db/WhatsApp_Chat.zip \
  --my-name "Gabriel"
```

### Phase 4 — Read-Only MCP & `Gollum-admin` Wiring
```bash
COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build wa-mcp

# Verify kernel read-only boundary inside wa-mcp:
docker compose exec wa-mcp python -c "import sqlite3; c=sqlite3.connect('/data/db/whatsapp.db'); c.execute('DELETE FROM messages')"
# Expected: sqlite3.OperationalError: attempt to write a readonly database

# Verify agyadmin (UID 1001) has zero filesystem access:
sudo -u agyadmin head -c 16 /srv/whatsapp-mcp/data/db/whatsapp.db
# Expected: Permission denied

# Copy skill to agyadmin & merge scripts/agy/mcp_config.snippet.json into /home/agyadmin/.gemini/config/mcp_config.json
sudo -u agyadmin mkdir -p /home/agyadmin/.gemini/config/skills/whatsapp-calendar-assistant
sudo cp /srv/whatsapp-mcp/scripts/agy/skills/whatsapp-calendar-assistant/SKILL.md \
  /home/agyadmin/.gemini/config/skills/whatsapp-calendar-assistant/SKILL.md
sudo chown agyadmin:agyadmin /home/agyadmin/.gemini/config/skills/whatsapp-calendar-assistant/SKILL.md

# Restart existing agy daemon and verify manual backup:
sudo -u agyadmin XDG_RUNTIME_DIR=/run/user/1001 systemctl --user restart antigravity-cli-daemon.service
/srv/whatsapp-mcp/scripts/backup-db.sh
```

## Safe Deploy & Cleanup
```bash
# Deploy updates (serial builds protect Home Assistant RAM):
ssh geprieto@10.0.1.4 "cd /srv/whatsapp-mcp && git pull --ff-only && COMPOSE_PARALLEL_LIMIT=1 docker compose up -d --build --remove-orphans"

# Scoped cleanup ONLY (never run global docker system prune -a):
docker image prune -f --filter "label=com.docker.compose.project=whatsapp-mcp"
```
