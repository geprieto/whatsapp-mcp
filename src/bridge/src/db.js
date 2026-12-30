'use strict';

const fs = require('node:fs');
const path = require('node:path');
const Database = require('better-sqlite3');
const { normalizeJid } = require('./allowlist');

class BridgeDB {
  constructor(dbPath, schemaPath, logger) {
    this.dbPath = dbPath;
    this.schemaPath = schemaPath;
    this.logger = logger;

    fs.mkdirSync(path.dirname(dbPath), { recursive: true });
    this.db = new Database(dbPath, { timeout: 5000 });
    this.db.pragma('journal_mode = WAL');
    this.db.pragma('synchronous = NORMAL');
    this.db.pragma('foreign_keys = ON');
    this.db.pragma('busy_timeout = 5000');

    this._initSchema();
    this._enforceFilePermissions();
    this._prepareStatements();
  }

  _initSchema() {
    if (this.schemaPath && fs.existsSync(this.schemaPath)) {
      const sql = fs.readFileSync(this.schemaPath, 'utf8');
      this.db.exec(sql);
      this.logger.info({ schemaPath: this.schemaPath }, 'SQLite schema ensured');
    } else {
      throw new Error(`Schema file not found at ${this.schemaPath}`);
    }
  }

  /**
   * Ensure kernel-level read-only boundary for wa-mcp (UID 1002, GID 1002):
   *  - whatsapp.db and whatsapp.db-wal -> 0640 (owner rw, group 1002 ro)
   *  - whatsapp.db-shm                 -> 0660 (owner rw, group 1002 rw for WAL read-lock mmap only)
   */
  _enforceFilePermissions() {
    const tryChmod = (p, mode) => {
      try {
        if (fs.existsSync(p)) {
          fs.chmodSync(p, mode);
        }
      } catch (err) {
        this.logger.debug({ path: p, err: err.message }, 'chmod skipped');
      }
    };
    tryChmod(this.dbPath, 0o640);
    tryChmod(`${this.dbPath}-wal`, 0o640);
    tryChmod(`${this.dbPath}-shm`, 0o660);
  }

  _prepareStatements() {
    this.stmtUpsertLid = this.db.prepare(`
      INSERT INTO lid_map (lid_jid, phone_jid, updated_at)
      VALUES (?, ?, ?)
      ON CONFLICT(lid_jid) DO UPDATE SET
        phone_jid = excluded.phone_jid,
        updated_at = excluded.updated_at
    `);

    this.stmtLookupPhoneByLid = this.db.prepare(`
      SELECT phone_jid FROM lid_map WHERE lid_jid = ?
    `);

    this.stmtLookupLidByPhone = this.db.prepare(`
      SELECT lid_jid FROM lid_map WHERE phone_jid = ?
    `);

    this.stmtUpdateContactName = this.db.prepare(`
      UPDATE chat_directory
      SET alt_jid = COALESCE(NULLIF(@alt_jid, ''), alt_jid),
          display_name = COALESCE(NULLIF(@display_name, ''), display_name),
          updated_at = @updated_at
      WHERE jid = @jid
    `);

    this.stmtUpsertChatDir = this.db.prepare(`
      INSERT INTO chat_directory (jid, alt_jid, display_name, chat_type, last_seen_at, updated_at)
      VALUES (@jid, @alt_jid, @display_name, @chat_type, @last_seen_at, @updated_at)
      ON CONFLICT(jid) DO UPDATE SET
        alt_jid = COALESCE(NULLIF(excluded.alt_jid, ''), chat_directory.alt_jid),
        display_name = COALESCE(NULLIF(excluded.display_name, ''), chat_directory.display_name),
        chat_type = CASE
          WHEN excluded.chat_type != 'unknown' THEN excluded.chat_type
          ELSE chat_directory.chat_type
        END,
        last_seen_at = MAX(chat_directory.last_seen_at, excluded.last_seen_at),
        updated_at = excluded.updated_at
    `);

    this.stmtInsertMessage = this.db.prepare(`
      INSERT OR IGNORE INTO messages (
        wa_msg_id, chat_jid, sender_jid, sender_name, from_me, timestamp_utc,
        msg_type, body, transcript_status, media_meta_json, reply_to_wa_msg_id,
        source, embedding_status, created_at, updated_at
      ) VALUES (
        @wa_msg_id, @chat_jid, @sender_jid, @sender_name, @from_me, @timestamp_utc,
        @msg_type, @body, @transcript_status, @media_meta_json, @reply_to_wa_msg_id,
        'live', @embedding_status, @now, @now
      )
    `);

    this.stmtInsertAudioJob = this.db.prepare(`
      INSERT OR IGNORE INTO audio_jobs (
        message_id, wa_msg_id, chat_jid, tmp_path, mime_type, file_size,
        status, attempts, created_at, updated_at
      ) VALUES (
        @message_id, @wa_msg_id, @chat_jid, @tmp_path, @mime_type, @file_size,
        'pending', 0, @now, @now
      )
    `);

    this.stmtSetMeta = this.db.prepare(`
      INSERT INTO meta (key, value, updated_at)
      VALUES (?, ?, ?)
      ON CONFLICT(key) DO UPDATE SET
        value = excluded.value,
        updated_at = excluded.updated_at
    `);

    this.stmtGetMeta = this.db.prepare(`SELECT value FROM meta WHERE key = ?`);

    this._insertAudioTx = this.db.transaction((msg, job) => {
      const info = this.stmtInsertMessage.run(msg);
      if (info.changes === 0) {
        return { inserted: false, messageId: null };
      }
      const messageId = Number(info.lastInsertRowid);
      this.stmtInsertAudioJob.run({
        ...job,
        message_id: messageId,
        now: msg.now,
      });
      return { inserted: true, messageId };
    });
  }

  upsertLidMap(lidJid, phoneJid) {
    const lid = normalizeJid(lidJid);
    const phone = normalizeJid(phoneJid);
    if (!lid || !phone) return;
    if (!lid.endsWith('@lid') || !phone.endsWith('@s.whatsapp.net')) return;
    const now = Math.floor(Date.now() / 1000);
    this.stmtUpsertLid.run(lid, phone, now);
    // Keep chat_directory alt_jid synced when a mapping is learned after initial discovery
    this.db
      .prepare(`UPDATE chat_directory SET alt_jid = ?, updated_at = ? WHERE jid = ? AND (alt_jid IS NULL OR alt_jid = '')`)
      .run(lid, now, phone);
  }

  /**
   * Resolve a JID + optional alt JID into { canonicalJid, altJid }.
   * Prefers @s.whatsapp.net over @lid when a mapping is known.
   */
  resolveCanonicalJid(rawJid, rawAltJid = null) {
    const jid = normalizeJid(rawJid);
    const alt = normalizeJid(rawAltJid);

    if (jid.endsWith('@lid') && alt.endsWith('@s.whatsapp.net')) {
      this.upsertLidMap(jid, alt);
      return { canonicalJid: alt, altJid: jid };
    }
    if (jid.endsWith('@s.whatsapp.net') && alt.endsWith('@lid')) {
      this.upsertLidMap(alt, jid);
      return { canonicalJid: jid, altJid: alt };
    }
    if (jid.endsWith('@lid')) {
      const row = this.stmtLookupPhoneByLid.get(jid);
      if (row && row.phone_jid) {
        return { canonicalJid: row.phone_jid, altJid: jid };
      }
    }
    if (jid.endsWith('@s.whatsapp.net') && !alt) {
      const row = this.stmtLookupLidByPhone.get(jid);
      if (row && row.lid_jid) {
        return { canonicalJid: jid, altJid: row.lid_jid };
      }
    }
    return { canonicalJid: jid, altJid: alt || null };
  }

  upsertChatDirectory({ jid, altJid = null, displayName = null, chatType = 'unknown', lastSeenAt = 0 }) {
    const { canonicalJid, altJid: resolvedAlt } = this.resolveCanonicalJid(jid, altJid);
    if (!canonicalJid) return null;
    const now = Math.floor(Date.now() / 1000);
    const inferredType =
      chatType !== 'unknown'
        ? chatType
        : canonicalJid.endsWith('@g.us')
          ? 'group'
          : canonicalJid.endsWith('@broadcast') || canonicalJid === 'status@broadcast'
            ? 'broadcast'
            : canonicalJid.endsWith('@s.whatsapp.net') || canonicalJid.endsWith('@lid')
              ? 'dm'
              : 'unknown';

    this.stmtUpsertChatDir.run({
      jid: canonicalJid,
      alt_jid: resolvedAlt,
      display_name: displayName ? String(displayName).trim() : null,
      chat_type: inferredType,
      last_seen_at: Number(lastSeenAt) || 0,
      updated_at: now,
    });
    this._enforceFilePermissions();
    return { canonicalJid, altJid: resolvedAlt };
  }

  /**
   * Update display_name / alt_jid for an EXISTING chat_directory entry only
   * (prevents group-member contacts.update events from creating fake DM rows).
   */
  updateExistingChatName({ jid, altJid = null, displayName = null }) {
    const { canonicalJid, altJid: resolvedAlt } = this.resolveCanonicalJid(jid, altJid);
    if (!canonicalJid) return;
    const now = Math.floor(Date.now() / 1000);
    this.stmtUpdateContactName.run({
      jid: canonicalJid,
      alt_jid: resolvedAlt,
      display_name: displayName ? String(displayName).trim() : null,
      updated_at: now,
    });
  }

  insertMessage(record) {
    const now = Math.floor(Date.now() / 1000);
    const info = this.stmtInsertMessage.run({ ...record, now });
    this._enforceFilePermissions();
    return {
      inserted: info.changes > 0,
      messageId: info.changes > 0 ? Number(info.lastInsertRowid) : null,
    };
  }

  insertAudioMessageAndJob(msgRecord, jobRecord) {
    const now = Math.floor(Date.now() / 1000);
    const res = this._insertAudioTx({ ...msgRecord, now }, jobRecord);
    this._enforceFilePermissions();
    return res;
  }

  setMeta(key, value) {
    this.stmtSetMeta.run(key, String(value), Math.floor(Date.now() / 1000));
  }

  getMeta(key) {
    const row = this.stmtGetMeta.get(key);
    return row ? row.value : null;
  }

  close() {
    this.db.close();
  }
}

module.exports = { BridgeDB };
