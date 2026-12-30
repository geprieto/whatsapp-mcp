'use strict';

const fs = require('node:fs');
const path = require('node:path');

/**
 * Normalize a WhatsApp JID by stripping device suffix (:12) and lowercasing domain.
 * Accepts raw digits (e.g. "56912345678") and converts to "@s.whatsapp.net".
 */
function normalizeJid(input) {
  if (!input || typeof input !== 'string') return '';
  let s = input.trim();
  if (!s) return '';
  if (/^\+?\d{6,20}$/.test(s)) {
    return `${s.replace(/^\+/, '')}@s.whatsapp.net`;
  }
  const atIdx = s.indexOf('@');
  if (atIdx === -1) return s;
  let user = s.slice(0, atIdx);
  const domain = s.slice(atIdx + 1).toLowerCase();
  const colonIdx = user.indexOf(':');
  if (colonIdx !== -1) {
    user = user.slice(0, colonIdx);
  }
  if (domain === 'c.us') {
    return `${user}@s.whatsapp.net`;
  }
  return `${user}@${domain}`;
}

class AllowlistGate {
  constructor(configDir, logger) {
    this.configDir = configDir;
    this.filePath = path.join(configDir, 'allowlist.json');
    this.logger = logger;
    this.allowedSet = new Set();
    this.labels = {};
    this.transcribeAudio = true;
    this.loadedOk = false;
    this._watcher = null;
    this._debounceTimer = null;

    this.reload();
  }

  reload() {
    try {
      if (!fs.existsSync(this.filePath)) {
        this.allowedSet = new Set();
        this.labels = {};
        this.transcribeAudio = true;
        this.loadedOk = false;
        this.logger.warn(
          { filePath: this.filePath },
          'allowlist.json not found — operating FAIL-CLOSED (0 chats allowed)'
        );
        return false;
      }

      const raw = fs.readFileSync(this.filePath, 'utf8');
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.allowed_jids)) {
        throw new Error('allowlist.json must contain an "allowed_jids" array');
      }

      const nextSet = new Set();
      for (const jid of parsed.allowed_jids) {
        const norm = normalizeJid(jid);
        if (norm) nextSet.add(norm);
      }

      const nextLabels = {};
      if (parsed.labels && typeof parsed.labels === 'object') {
        for (const [k, v] of Object.entries(parsed.labels)) {
          const norm = normalizeJid(k);
          if (norm && typeof v === 'string') {
            nextLabels[norm] = v;
          }
        }
      }

      this.allowedSet = nextSet;
      this.labels = nextLabels;
      this.transcribeAudio = parsed.transcribe_audio !== false;
      this.loadedOk = true;
      this.logger.info(
        { count: this.allowedSet.size, transcribeAudio: this.transcribeAudio },
        'Allowlist loaded'
      );
      return true;
    } catch (err) {
      // Fail closed on malformed/unreadable config
      this.allowedSet = new Set();
      this.labels = {};
      this.loadedOk = false;
      this.logger.error(
        { err: err.message, filePath: this.filePath },
        'Failed to parse allowlist.json — FAIL-CLOSED (0 chats allowed)'
      );
      return false;
    }
  }

  watch() {
    if (this._watcher) return;
    try {
      if (!fs.existsSync(this.configDir)) return;
      this._watcher = fs.watch(this.configDir, (_eventType, filename) => {
        if (!filename || filename === 'allowlist.json' || filename.startsWith('allowlist.json')) {
          clearTimeout(this._debounceTimer);
          this._debounceTimer = setTimeout(() => {
            this.logger.info('Detected config directory change; hot-reloading allowlist.json');
            this.reload();
          }, 250);
        }
      });
    } catch (err) {
      this.logger.warn({ err: err.message }, 'fs.watch unavailable on configDir; use SIGHUP to reload');
    }

    process.on('SIGHUP', () => {
      this.logger.info('Received SIGHUP; hot-reloading allowlist.json');
      this.reload();
    });
  }

  close() {
    clearTimeout(this._debounceTimer);
    if (this._watcher) {
      this._watcher.close();
      this._watcher = null;
    }
  }

  isAllowed(...candidateJids) {
    if (!this.loadedOk || this.allowedSet.size === 0) return false;
    for (const jid of candidateJids) {
      const norm = normalizeJid(jid);
      if (norm && this.allowedSet.has(norm)) return true;
    }
    return false;
  }

  isAudioTranscriptionEnabled() {
    return this.transcribeAudio;
  }

  getLabel(jid) {
    const norm = normalizeJid(jid);
    return this.labels[norm] || null;
  }

  size() {
    return this.allowedSet.size;
  }
}

module.exports = {
  AllowlistGate,
  normalizeJid,
};
