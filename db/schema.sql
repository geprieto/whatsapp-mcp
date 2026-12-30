-- Canonical SQLite schema for whatsapp-mcp (shared by wa-bridge and ai-worker)
-- Note: vec_messages virtual table (sqlite-vec, 768-dim cosine) is initialized by ai-worker
-- once the sqlite-vec extension is loaded.

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

-- Metadata-only chat directory populated passively (never stores bodies/media of non-allowlisted chats)
CREATE TABLE IF NOT EXISTS chat_directory (
    jid TEXT PRIMARY KEY,
    alt_jid TEXT,
    display_name TEXT,
    chat_type TEXT NOT NULL DEFAULT 'unknown',
    last_seen_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_chat_directory_last_seen
    ON chat_directory (last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_chat_directory_alt_jid
    ON chat_directory (alt_jid);

-- LID (@lid) <-> Phone JID (@s.whatsapp.net) normalization map
CREATE TABLE IF NOT EXISTS lid_map (
    lid_jid TEXT PRIMARY KEY,
    phone_jid TEXT NOT NULL,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_lid_map_phone_jid
    ON lid_map (phone_jid);

-- Allowlisted messages ONLY (enforced by Gate #1 in wa-bridge and Gate #2 in ai-worker)
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wa_msg_id TEXT NOT NULL UNIQUE,
    chat_jid TEXT NOT NULL,
    sender_jid TEXT,
    sender_name TEXT,
    from_me INTEGER NOT NULL DEFAULT 0,
    timestamp_utc INTEGER NOT NULL,
    msg_type TEXT NOT NULL DEFAULT 'text',
    body TEXT NOT NULL DEFAULT '',
    transcript_status TEXT NOT NULL DEFAULT 'none',
    transcript_lang TEXT,
    summary_tags TEXT,
    media_meta_json TEXT,
    reply_to_wa_msg_id TEXT,
    source TEXT NOT NULL DEFAULT 'live',
    embedding_status TEXT NOT NULL DEFAULT 'skipped',
    embedding_model TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_chat_ts
    ON messages (chat_jid, timestamp_utc DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_messages_ts
    ON messages (timestamp_utc DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_messages_embed_status
    ON messages (embedding_status, id ASC);

CREATE INDEX IF NOT EXISTS idx_messages_transcript_status
    ON messages (transcript_status, id ASC);

-- Ephemeral voice-note transcription queue (FIFO, concurrency=1 in ai-worker)
CREATE TABLE IF NOT EXISTS audio_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL UNIQUE REFERENCES messages(id) ON DELETE CASCADE,
    wa_msg_id TEXT NOT NULL,
    chat_jid TEXT NOT NULL,
    tmp_path TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'audio/ogg',
    file_size INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audio_jobs_status_created
    ON audio_jobs (status, created_at ASC);

-- Full-text search index with Spanish diacritic folding (unicode61 remove_diacritics 2)
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    body,
    sender_name,
    chat_jid UNINDEXED,
    content='messages',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, body, sender_name, chat_jid)
    VALUES (new.id, new.body, COALESCE(new.sender_name, ''), new.chat_jid);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body, sender_name, chat_jid)
    VALUES ('delete', old.id, old.body, COALESCE(old.sender_name, ''), old.chat_jid);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE OF body, sender_name, chat_jid ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body, sender_name, chat_jid)
    VALUES ('delete', old.id, old.body, COALESCE(old.sender_name, ''), old.chat_jid);
    INSERT INTO messages_fts(rowid, body, sender_name, chat_jid)
    VALUES (new.id, new.body, COALESCE(new.sender_name, ''), new.chat_jid);
END;

-- Key-value metadata (e.g. own JID, embedding model/dim, schema version)
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

INSERT OR IGNORE INTO meta (key, value, updated_at)
VALUES ('schema_version', '1', strftime('%s', 'now'));

-- Calendar-worthy events detected periodically by ai-worker (deduplicated by fingerprint)
CREATE TABLE IF NOT EXISTS detected_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    chat_jid TEXT NOT NULL,
    chat_label TEXT,
    title TEXT NOT NULL,
    start_iso TEXT NOT NULL,
    end_iso TEXT NOT NULL,
    is_all_day INTEGER NOT NULL DEFAULT 0,
    time_assumed INTEGER NOT NULL DEFAULT 0,
    location TEXT,
    description TEXT NOT NULL DEFAULT '',
    source_quote TEXT NOT NULL DEFAULT '',
    source_message_ids_json TEXT NOT NULL DEFAULT '[]',
    confidence TEXT NOT NULL DEFAULT 'medium',
    status TEXT NOT NULL DEFAULT 'pending_email',
    created_at INTEGER NOT NULL,
    emailed_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_detected_events_status_created
    ON detected_events (status, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_detected_events_created
    ON detected_events (created_at DESC);
