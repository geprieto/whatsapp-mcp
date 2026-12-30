'use strict';

const fs = require('node:fs');
const path = require('node:path');
const Database = require('better-sqlite3');
const { normalizeJid } = require('../allowlist');

const DB_PATH = process.env.DB_PATH || '/data/db/whatsapp.db';
const CONFIG_DIR = process.env.CONFIG_DIR || '/app/config';
const TZ = process.env.TZ || 'America/Santiago';

function parseArgs(argv) {
  const args = { search: '', type: '', limit: 50, allowedOnly: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--search' || a === '-s') {
      args.search = argv[++i] || '';
    } else if (a === '--type' || a === '-t') {
      args.type = argv[++i] || '';
    } else if (a === '--limit' || a === '-n') {
      args.limit = Number.parseInt(argv[++i] || '50', 10) || 50;
    } else if (a === '--allowed-only') {
      args.allowedOnly = true;
    }
  }
  return args;
}

function loadAllowlist() {
  const p = path.join(CONFIG_DIR, 'allowlist.json');
  if (!fs.existsSync(p)) return { set: new Set(), labels: {} };
  try {
    const data = JSON.parse(fs.readFileSync(p, 'utf8'));
    const set = new Set((data.allowed_jids || []).map(normalizeJid).filter(Boolean));
    const labels = {};
    for (const [k, v] of Object.entries(data.labels || {})) {
      labels[normalizeJid(k)] = v;
    }
    return { set, labels };
  } catch {
    return { set: new Set(), labels: {} };
  }
}

function fmtTime(epochSec) {
  if (!epochSec) return '-';
  try {
    return new Intl.DateTimeFormat('sv-SE', {
      timeZone: TZ,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(new Date(epochSec * 1000));
  } catch {
    return new Date(epochSec * 1000).toISOString();
  }
}

function main() {
  const opts = parseArgs(process.argv.slice(2));
  const { set: allowedSet, labels } = loadAllowlist();

  if (!fs.existsSync(DB_PATH)) {
    console.error(`Database not found at ${DB_PATH}`);
    process.exit(1);
  }

  const db = new Database(DB_PATH, { readonly: true, timeout: 5000 });
  const rows = db
    .prepare(
      `SELECT d.jid, d.alt_jid, d.display_name, d.chat_type, d.last_seen_at
       FROM chat_directory d
       WHERE NOT (d.jid LIKE '%@lid' AND EXISTS (SELECT 1 FROM lid_map l WHERE l.lid_jid = d.jid))
       ORDER BY d.last_seen_at DESC, COALESCE(d.display_name, d.jid) ASC`
    )
    .all();
  db.close();

  const needle = opts.search.trim().toLowerCase();
  const filtered = rows
    .map((r) => {
      const allowed = allowedSet.has(r.jid) || (r.alt_jid && allowedSet.has(r.alt_jid));
      const label = labels[r.jid] || (r.alt_jid ? labels[r.alt_jid] : '') || '';
      return { ...r, allowed, label };
    })
    .filter((r) => {
      if (opts.allowedOnly && !r.allowed) return false;
      if (opts.type && r.chat_type !== opts.type) return false;
      if (!needle) return true;
      return (
        (r.jid || '').toLowerCase().includes(needle) ||
        (r.alt_jid || '').toLowerCase().includes(needle) ||
        (r.display_name || '').toLowerCase().includes(needle) ||
        (r.label || '').toLowerCase().includes(needle)
      );
    })
    .slice(0, opts.limit);

  if (filtered.length === 0) {
    console.log('No matching chats found in chat_directory.');
    return;
  }

  console.log(
    `${'ALLOW'.padEnd(6)} ${'TYPE'.padEnd(7)} ${'LAST SEEN (' + TZ + ')'.padEnd(28)} ${'JID'.padEnd(36)} NAME / LABEL`
  );
  console.log('-'.repeat(110));
  for (const r of filtered) {
    const mark = r.allowed ? '[YES]' : '[no] ';
    const nameStr = [r.label ? `(${r.label})` : '', r.display_name || ''].filter(Boolean).join(' ');
    console.log(
      `${mark.padEnd(6)} ${String(r.chat_type || '').padEnd(7)} ${fmtTime(r.last_seen_at).padEnd(28)} ${r.jid.padEnd(36)} ${nameStr}`
    );
  }
  console.log(`\nShowing ${filtered.length} chat(s). Total allowlisted: ${allowedSet.size}.`);
}

main();
