'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { normalizeJid } = require('../allowlist');

const CONFIG_DIR = process.env.CONFIG_DIR || '/app/config';
const FILE_PATH = path.join(CONFIG_DIR, 'allowlist.json');

function readConfig() {
  if (!fs.existsSync(FILE_PATH)) {
    return {
      version: 1,
      fail_closed: true,
      transcribe_audio: true,
      allowed_jids: [],
      labels: {},
    };
  }
  const data = JSON.parse(fs.readFileSync(FILE_PATH, 'utf8'));
  return {
    version: data.version || 1,
    fail_closed: true,
    transcribe_audio: data.transcribe_audio !== false,
    allowed_jids: Array.isArray(data.allowed_jids) ? data.allowed_jids : [],
    labels: data.labels && typeof data.labels === 'object' ? data.labels : {},
  };
}

function writeConfig(cfg) {
  fs.mkdirSync(CONFIG_DIR, { recursive: true });
  const tmpPath = `${FILE_PATH}.tmp`;
  fs.writeFileSync(tmpPath, `${JSON.stringify(cfg, null, 2)}\n`, { mode: 0o640 });
  fs.renameSync(tmpPath, FILE_PATH);
  try {
    fs.chmodSync(FILE_PATH, 0o640);
  } catch {
    // non-fatal
  }
  // Nudge wa-bridge main process (PID 1 inside container) in case fs.watch missed atomic rename
  if (process.pid !== 1) {
    try {
      process.kill(1, 'SIGHUP');
    } catch {
      // ignore if not running in container or PID 1 is init wrapper
    }
  }
}

function usage() {
  console.log(`Usage:
  npm run allowlist -- list
  npm run allowlist -- add <jid-or-phone> [--label "Display Label"]
  npm run allowlist -- remove <jid-or-phone>
  npm run allowlist -- set-audio <on|off>`);
}

function main() {
  const argv = process.argv.slice(2);
  const cmd = argv[0];

  if (!cmd || cmd === '--help' || cmd === '-h') {
    usage();
    return;
  }

  const cfg = readConfig();

  if (cmd === 'list') {
    console.log(`Allowlist file: ${FILE_PATH}`);
    console.log(`Audio transcription: ${cfg.transcribe_audio ? 'enabled' : 'disabled'}`);
    console.log(`Allowed JIDs (${cfg.allowed_jids.length}):`);
    for (const jid of cfg.allowed_jids) {
      const label = cfg.labels[jid] ? `  — ${cfg.labels[jid]}` : '';
      console.log(`  - ${jid}${label}`);
    }
    return;
  }

  if (cmd === 'add') {
    const rawTarget = argv[1];
    if (!rawTarget) {
      console.error('Missing <jid-or-phone>');
      process.exit(1);
    }
    const jid = normalizeJid(rawTarget);
    let label = null;
    for (let i = 2; i < argv.length; i += 1) {
      if (argv[i] === '--label' || argv[i] === '-l') {
        label = argv[++i] || null;
      }
    }
    const set = new Set(cfg.allowed_jids.map(normalizeJid).filter(Boolean));
    set.add(jid);
    cfg.allowed_jids = Array.from(set).sort();
    if (label) {
      cfg.labels[jid] = label;
    }
    writeConfig(cfg);
    console.log(`Added ${jid}${label ? ` (${label})` : ''} to allowlist. Total: ${cfg.allowed_jids.length}`);
    return;
  }

  if (cmd === 'remove' || cmd === 'rm') {
    const rawTarget = argv[1];
    if (!rawTarget) {
      console.error('Missing <jid-or-phone>');
      process.exit(1);
    }
    const jid = normalizeJid(rawTarget);
    cfg.allowed_jids = cfg.allowed_jids.map(normalizeJid).filter((x) => x && x !== jid);
    delete cfg.labels[jid];
    writeConfig(cfg);
    console.log(`Removed ${jid} from allowlist. Total: ${cfg.allowed_jids.length}`);
    return;
  }

  if (cmd === 'set-audio') {
    const val = (argv[1] || '').toLowerCase();
    if (val !== 'on' && val !== 'off') {
      console.error('Expected "on" or "off"');
      process.exit(1);
    }
    cfg.transcribe_audio = val === 'on';
    writeConfig(cfg);
    console.log(`Audio transcription set to ${cfg.transcribe_audio ? 'ON' : 'OFF'}`);
    return;
  }

  console.error(`Unknown subcommand: ${cmd}`);
  usage();
  process.exit(1);
}

main();
