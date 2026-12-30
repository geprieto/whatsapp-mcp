'use strict';

const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const crypto = require('node:crypto');
const pino = require('pino');
const qrcodeTerminal = require('qrcode-terminal');
const QRCode = require('qrcode');
const { Boom } = require('@hapi/boom');

const { AllowlistGate, normalizeJid } = require('./allowlist');
const { BridgeDB } = require('./db');

// Loaded dynamically in main() because @whiskeysockets/baileys v7 is ESM ("type": "module")
let makeWASocket;
let Browsers;
let DisconnectReason;
let downloadMediaMessage;
let fetchLatestBaileysVersion;
let useMultiFileAuthState;

const DB_PATH = process.env.DB_PATH || '/data/db/whatsapp.db';
const SCHEMA_PATH = process.env.SCHEMA_PATH || '/app/schema.sql';
const AUTH_DIR = process.env.AUTH_DIR || '/secrets/baileys_auth';
const CONFIG_DIR = process.env.CONFIG_DIR || '/app/config';
const AUDIO_TMP_DIR = process.env.AUDIO_TMP_DIR || '/run/wa-audio';
const WA_PAIRING_PHONE = (process.env.WA_PAIRING_PHONE || '').replace(/\D/g, '');
const WA_QR_HTTP_PORT = Number.parseInt(process.env.WA_QR_HTTP_PORT || '0', 10) || 0;
const WA_MAX_AUDIO_BYTES = Number.parseInt(process.env.WA_MAX_AUDIO_BYTES || '52428800', 10);
const LOG_LEVEL = (process.env.LOG_LEVEL || 'info').toLowerCase();
const HEALTH_FILE = '/tmp/bridge-health.json';

const logger = pino({ level: LOG_LEVEL });
const baileysLogger = pino({ level: LOG_LEVEL === 'debug' ? 'debug' : 'warn' });

let db;
let allowlist;
let sock = null;
let ownJid = null;
let ownLid = null;
let qrServer = null;
let latestQrSvg = null;
let connectionState = 'starting';
let shuttingDown = false;
let reconnectAttempt = 0;
let reconnectTimer = null;
let pairingCodeRequested = false;

function writeHealth(ok, detail = '') {
  try {
    fs.writeFileSync(
      HEALTH_FILE,
      JSON.stringify({
        ok,
        state: connectionState,
        detail,
        allowlisted_chats: allowlist ? allowlist.size() : 0,
        ts: Date.now(),
      })
    );
  } catch {
    // non-fatal
  }
}

function startQrServerIfEnabled() {
  if (WA_QR_HTTP_PORT <= 0 || qrServer) return;
  qrServer = http.createServer((req, res) => {
    if (req.url === '/qr.svg' && latestQrSvg) {
      res.writeHead(200, { 'Content-Type': 'image/svg+xml; charset=utf-8', 'Cache-Control': 'no-store' });
      res.end(latestQrSvg);
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
    res.end(
      latestQrSvg
        ? `<!doctype html><meta http-equiv="refresh" content="10"><body style="display:grid;place-items:center;height:100vh;background:#111;color:#eee;font-family:sans-serif"><div><h3>Scan WhatsApp QR (ephemeral)</h3><div style="background:#fff;padding:16px;border-radius:8px">${latestQrSvg}</div></div></body>`
        : `<!doctype html><meta http-equiv="refresh" content="3"><body>Waiting for QR code...</body>`
    );
  });
  qrServer.listen(WA_QR_HTTP_PORT, '127.0.0.1', () => {
    logger.info({ port: WA_QR_HTTP_PORT }, 'Ephemeral QR SVG server listening on 127.0.0.1');
  });
}

function stopQrServer() {
  if (qrServer) {
    qrServer.close();
    qrServer = null;
    latestQrSvg = null;
  }
}

function unwrapMessage(message) {
  let m = message;
  for (let i = 0; i < 6 && m; i += 1) {
    if (m.ephemeralMessage?.message) {
      m = m.ephemeralMessage.message;
    } else if (m.viewOnceMessage?.message) {
      m = m.viewOnceMessage.message;
    } else if (m.viewOnceMessageV2?.message) {
      m = m.viewOnceMessageV2.message;
    } else if (m.viewOnceMessageV2Extension?.message) {
      m = m.viewOnceMessageV2Extension.message;
    } else if (m.documentWithCaptionMessage?.message) {
      m = m.documentWithCaptionMessage.message;
    } else if (m.editedMessage?.message?.protocolMessage?.editedMessage) {
      m = m.editedMessage.message.protocolMessage.editedMessage;
    } else {
      break;
    }
  }
  return m;
}

function extractMessageDetails(rawMsg) {
  const m = unwrapMessage(rawMsg.message);
  if (!m) return null;

  // Ignore pure protocol/sync/key-distribution/album-wrapper noise
  if (
    m.protocolMessage ||
    m.senderKeyDistributionMessage ||
    m.associatedChildMessage ||
    (m.messageContextInfo && Object.keys(m).length === 1)
  ) {
    return null;
  }

  let msgType = 'other';
  let body = '';
  let mediaMeta = null;
  let replyTo = null;
  let audioMessage = null;

  const ctx =
    m.extendedTextMessage?.contextInfo ||
    m.imageMessage?.contextInfo ||
    m.videoMessage?.contextInfo ||
    m.audioMessage?.contextInfo ||
    m.documentMessage?.contextInfo ||
    m.stickerMessage?.contextInfo ||
    null;

  if (ctx?.stanzaId) {
    replyTo = String(ctx.stanzaId);
  }

  if (typeof m.conversation === 'string') {
    msgType = 'text';
    body = m.conversation;
  } else if (m.extendedTextMessage) {
    msgType = 'text';
    body = m.extendedTextMessage.text || '';
  } else if (m.audioMessage) {
    msgType = 'audio';
    audioMessage = m.audioMessage;
    mediaMeta = {
      mimetype: m.audioMessage.mimetype || 'audio/ogg; codecs=opus',
      fileLength: Number(m.audioMessage.fileLength || 0),
      seconds: Number(m.audioMessage.seconds || 0),
      ptt: Boolean(m.audioMessage.ptt),
    };
  } else if (m.imageMessage) {
    // NEVER download image binary
    msgType = 'image';
    body = m.imageMessage.caption || '';
    mediaMeta = {
      mimetype: m.imageMessage.mimetype || 'image/jpeg',
      fileLength: Number(m.imageMessage.fileLength || 0),
      width: Number(m.imageMessage.width || 0) || undefined,
      height: Number(m.imageMessage.height || 0) || undefined,
    };
  } else if (m.videoMessage) {
    // NEVER download video binary
    msgType = 'video';
    body = m.videoMessage.caption || '';
    mediaMeta = {
      mimetype: m.videoMessage.mimetype || 'video/mp4',
      fileLength: Number(m.videoMessage.fileLength || 0),
      seconds: Number(m.videoMessage.seconds || 0),
      gifPlayback: Boolean(m.videoMessage.gifPlayback),
    };
  } else if (m.documentMessage) {
    // NEVER download document binary
    msgType = 'document';
    body = m.documentMessage.caption || '';
    mediaMeta = {
      fileName: m.documentMessage.fileName || null,
      title: m.documentMessage.title || null,
      mimetype: m.documentMessage.mimetype || 'application/octet-stream',
      fileLength: Number(m.documentMessage.fileLength || 0),
      pageCount: Number(m.documentMessage.pageCount || 0) || undefined,
    };
  } else if (m.stickerMessage) {
    // NEVER download sticker binary
    msgType = 'sticker';
    mediaMeta = {
      mimetype: m.stickerMessage.mimetype || 'image/webp',
      isAnimated: Boolean(m.stickerMessage.isAnimated),
    };
  } else if (m.locationMessage) {
    msgType = 'location';
    const loc = m.locationMessage;
    body = [loc.name, loc.address].filter(Boolean).join(' — ');
    mediaMeta = {
      latitude: loc.degreesLatitude,
      longitude: loc.degreesLongitude,
      name: loc.name || null,
      address: loc.address || null,
    };
  } else if (m.contactMessage || m.contactsArrayMessage) {
    msgType = 'contact';
    body = m.contactMessage?.displayName || m.contactsArrayMessage?.displayName || '[Contact]';
  } else if (m.reactionMessage) {
    msgType = 'reaction';
    body = m.reactionMessage.text || '';
    replyTo = m.reactionMessage.key?.id || replyTo;
  } else if (m.pollCreationMessage || m.pollCreationMessageV3) {
    const poll = m.pollCreationMessage || m.pollCreationMessageV3;
    msgType = 'text';
    const opts = (poll.options || []).map((o) => o.optionName).filter(Boolean);
    body = `[Poll] ${poll.name || ''}${opts.length ? ': ' + opts.join(' | ') : ''}`;
  } else {
    // Unknown/unsupported message wrapper
    const keys = Object.keys(m).filter((k) => k !== 'messageContextInfo');
    if (keys.length === 0) return null;
    msgType = 'other';
    mediaMeta = { rawKeys: keys };
  }

  return { msgType, body, mediaMeta, replyTo, audioMessage };
}

function getMessageTimestampSec(rawMsg) {
  const ts = rawMsg.messageTimestamp;
  if (typeof ts === 'number') return ts;
  if (typeof ts === 'bigint') return Number(ts);
  if (ts && typeof ts === 'object' && typeof ts.toNumber === 'function') return ts.toNumber();
  if (ts && typeof ts === 'object' && typeof ts.low === 'number') return ts.low;
  return Math.floor(Date.now() / 1000);
}

async function handleIncomingMessage(rawMsg) {
  if (!rawMsg?.key?.remoteJid) return;
  const rawRemote = rawMsg.key.remoteJid;
  if (rawRemote === 'status@broadcast') return;

  const rawRemoteAlt = rawMsg.key.remoteJidAlt || rawMsg.key.senderPn || null;
  const tsSec = getMessageTimestampSec(rawMsg);
  const fromMe = Boolean(rawMsg.key.fromMe);
  const isGroup = normalizeJid(rawRemote).endsWith('@g.us');

  const normRemote = normalizeJid(rawRemote);
  const isSelfChat = Boolean(
    (ownJid && normRemote === ownJid) || (ownLid && normRemote === ownLid)
  );

  // Always update passive metadata-only chat_directory (no body or media stored for non-allowlisted chats)
  const resolvedChat = db.upsertChatDirectory({
    jid: rawRemote,
    altJid: rawRemoteAlt || (isSelfChat && ownJid ? ownJid : null),
    displayName: !isGroup && !fromMe && rawMsg.pushName ? rawMsg.pushName : null,
    chatType: isGroup ? 'group' : isSelfChat ? 'self' : 'dm',
    lastSeenAt: tsSec,
  });

  if (!resolvedChat) return;
  const { canonicalJid: chatJid, altJid: chatAltJid } = resolvedChat;

  // Allowlist Gate #1 — fail closed!
  if (!allowlist.isAllowed(chatJid, chatAltJid, rawRemote, rawRemoteAlt)) {
    return;
  }

  const details = extractMessageDetails(rawMsg);
  if (!details) return;

  const waMsgId = rawMsg.key.id || crypto.randomUUID();
  const rawSender = fromMe
    ? ownJid || rawRemote
    : isGroup
      ? rawMsg.key.participant || rawRemote
      : rawRemote;
  const rawSenderAlt = isGroup ? rawMsg.key.participantAlt || null : rawRemoteAlt;
  const { canonicalJid: senderJid } = db.resolveCanonicalJid(rawSender, rawSenderAlt);
  const senderName = fromMe ? 'Me' : rawMsg.pushName || null;

  const mediaMetaJson = details.mediaMeta ? JSON.stringify(details.mediaMeta) : null;

  // Voice notes / audio messages: download ONLY allowlisted audio into RAM tmpfs (/run/wa-audio)
  if (details.msgType === 'audio') {
    const fileSize = Number(details.audioMessage?.fileLength || 0);
    const mimeType = String(details.audioMessage?.mimetype || 'audio/ogg')
      .split(';')[0]
      .trim() || 'audio/ogg';

    if (!allowlist.isAudioTranscriptionEnabled()) {
      db.insertMessage({
        wa_msg_id: waMsgId,
        chat_jid: chatJid,
        sender_jid: senderJid,
        sender_name: senderName,
        from_me: fromMe ? 1 : 0,
        timestamp_utc: tsSec,
        msg_type: 'audio',
        body: '',
        transcript_status: 'skipped',
        media_meta_json: mediaMetaJson,
        reply_to_wa_msg_id: details.replyTo,
        embedding_status: 'skipped',
      });
      return;
    }

    if (fileSize > WA_MAX_AUDIO_BYTES) {
      logger.warn({ waMsgId, chatJid, fileSize, max: WA_MAX_AUDIO_BYTES }, 'Skipping oversized audio');
      db.insertMessage({
        wa_msg_id: waMsgId,
        chat_jid: chatJid,
        sender_jid: senderJid,
        sender_name: senderName,
        from_me: fromMe ? 1 : 0,
        timestamp_utc: tsSec,
        msg_type: 'audio',
        body: '',
        transcript_status: 'skipped',
        media_meta_json: mediaMetaJson,
        reply_to_wa_msg_id: details.replyTo,
        embedding_status: 'skipped',
      });
      return;
    }

    let tmpFinalPath = null;
    try {
      const buffer = await downloadMediaMessage(
        rawMsg,
        'buffer',
        {},
        {
          logger: baileysLogger,
          reuploadRequest: sock.updateMediaMessage,
        }
      );

      if (!buffer || buffer.length === 0) {
        throw new Error('Empty audio buffer downloaded');
      }
      if (buffer.length > WA_MAX_AUDIO_BYTES) {
        throw new Error(`Audio buffer ${buffer.length} exceeds limit ${WA_MAX_AUDIO_BYTES}`);
      }

      fs.mkdirSync(AUDIO_TMP_DIR, { recursive: true });
      const baseName = `${Date.now()}-${crypto.randomUUID()}.ogg`;
      const tmpPartPath = path.join(AUDIO_TMP_DIR, `${baseName}.part`);
      tmpFinalPath = path.join(AUDIO_TMP_DIR, baseName);
      fs.writeFileSync(tmpPartPath, buffer, { mode: 0o640 });
      fs.renameSync(tmpPartPath, tmpFinalPath);

      const res = db.insertAudioMessageAndJob(
        {
          wa_msg_id: waMsgId,
          chat_jid: chatJid,
          sender_jid: senderJid,
          sender_name: senderName,
          from_me: fromMe ? 1 : 0,
          timestamp_utc: tsSec,
          msg_type: 'audio',
          body: '',
          transcript_status: 'pending',
          media_meta_json: mediaMetaJson,
          reply_to_wa_msg_id: details.replyTo,
          embedding_status: 'skipped',
        },
        {
          wa_msg_id: waMsgId,
          chat_jid: chatJid,
          tmp_path: tmpFinalPath,
          mime_type: mimeType,
          file_size: buffer.length,
        }
      );

      if (!res.inserted) {
        // Duplicate wa_msg_id — clean up immediately
        fs.unlinkSync(tmpFinalPath);
      } else {
        logger.info(
          { messageId: res.messageId, chatJid, bytes: buffer.length },
          'Staged allowlisted audio in tmpfs for transcription'
        );
      }
    } catch (err) {
      if (tmpFinalPath && fs.existsSync(tmpFinalPath)) {
        try {
          fs.unlinkSync(tmpFinalPath);
        } catch {
          // ignore
        }
      }
      logger.error({ err: err.message, waMsgId, chatJid }, 'Audio download/staging failed');
      db.insertMessage({
        wa_msg_id: waMsgId,
        chat_jid: chatJid,
        sender_jid: senderJid,
        sender_name: senderName,
        from_me: fromMe ? 1 : 0,
        timestamp_utc: tsSec,
        msg_type: 'audio',
        body: '',
        transcript_status: 'failed',
        media_meta_json: mediaMetaJson,
        reply_to_wa_msg_id: details.replyTo,
        embedding_status: 'skipped',
      });
    }
    return;
  }

  // Non-audio allowlisted message (text, caption + media metadata only, never downloads media)
  const trimmedBody = (details.body || '').trim();
  const embedStatus = trimmedBody.length >= 8 ? 'pending' : 'skipped';

  const res = db.insertMessage({
    wa_msg_id: waMsgId,
    chat_jid: chatJid,
    sender_jid: senderJid,
    sender_name: senderName,
    from_me: fromMe ? 1 : 0,
    timestamp_utc: tsSec,
    msg_type: details.msgType,
    body: details.body || '',
    transcript_status: 'none',
    media_meta_json: mediaMetaJson,
    reply_to_wa_msg_id: details.replyTo,
    embedding_status: embedStatus,
  });

  if (res.inserted) {
    logger.debug({ messageId: res.messageId, chatJid, msgType: details.msgType }, 'Stored allowlisted message');
  }
}

async function connectSocket() {
  if (shuttingDown) return;
  fs.mkdirSync(AUTH_DIR, { recursive: true, mode: 0o700 });

  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  let version;
  try {
    const latest = await fetchLatestBaileysVersion();
    version = latest.version;
    logger.info({ version }, 'Fetched Baileys WA Web version');
  } catch (err) {
    logger.warn({ err: err.message }, 'Using bundled Baileys WA Web version');
  }

  pairingCodeRequested = false;
  connectionState = 'connecting';
  writeHealth(true, 'connecting');

  sock = makeWASocket({
    version,
    auth: state,
    logger: baileysLogger,
    browser: Browsers.ubuntu('Chrome'),
    syncFullHistory: false,
    markOnlineOnConnect: false,
    generateHighQualityLinkPreview: false,
    printQRInTerminal: false,
  });

  const syncOwnIdentity = (meObj) => {
    const id = normalizeJid(meObj?.id || '');
    const lid = normalizeJid(meObj?.lid || '');
    if (id) {
      ownJid = id;
      db.setMeta('own_jid', ownJid);
    }
    if (lid) {
      ownLid = lid;
      db.setMeta('own_lid', ownLid);
    }
    if (ownJid && ownLid) {
      db.upsertLidMap(ownLid, ownJid);
    }
    if (ownJid) {
      db.upsertChatDirectory({
        jid: ownJid,
        altJid: ownLid || null,
        displayName: 'Message Yourself',
        chatType: 'self',
      });
    }
  };

  syncOwnIdentity(state.creds?.me);

  sock.ev.on('creds.update', async (credsPatch) => {
    await saveCreds();
    syncOwnIdentity(credsPatch?.me || state.creds?.me);
  });

  // Listen for Baileys LID mapping updates when emitted
  sock.ev.on('lid-mapping.update', (mapping) => {
    if (!mapping) return;
    const entries = Array.isArray(mapping) ? mapping : [mapping];
    for (const item of entries) {
      const lid = normalizeJid(item?.lid || '');
      const pn = normalizeJid(item?.pn || item?.phoneNumber || '');
      if (lid && pn) db.upsertLidMap(lid, pn);
    }
  });

  // Request phone pairing code once if unregistered and WA_PAIRING_PHONE is configured
  if (!state.creds.registered && WA_PAIRING_PHONE) {
    setTimeout(async () => {
      if (pairingCodeRequested || shuttingDown || !sock || state.creds.registered) return;
      pairingCodeRequested = true;
      try {
        const code = await sock.requestPairingCode(WA_PAIRING_PHONE);
        const formatted = code.match(/.{1,4}/g)?.join('-') || code;
        logger.info('==========================================================');
        logger.info({ phone: WA_PAIRING_PHONE, pairingCode: formatted }, 'WHATSAPP PHONE PAIRING CODE');
        logger.info('Open WhatsApp -> Linked Devices -> Link a Device -> Link with phone number instead');
        logger.info('==========================================================');
      } catch (err) {
        logger.error({ err: err.message }, 'Failed to request phone pairing code');
        pairingCodeRequested = false;
      }
    }, 3500);
  }

  sock.ev.on('connection.update', async (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr && !WA_PAIRING_PHONE) {
      logger.info('Scan WhatsApp QR code (WhatsApp -> Linked Devices -> Link a Device):');
      qrcodeTerminal.generate(qr, { small: true });
      if (WA_QR_HTTP_PORT > 0) {
        startQrServerIfEnabled();
        try {
          latestQrSvg = await QRCode.toString(qr, { type: 'svg', margin: 2 });
        } catch (err) {
          logger.warn({ err: err.message }, 'Failed to render QR SVG');
        }
      }
    }

    if (connection === 'open') {
      reconnectAttempt = 0;
      connectionState = 'open';
      stopQrServer();
      syncOwnIdentity(sock.user);
      syncOwnIdentity(state.creds?.me);
      logger.info({ ownJid, ownLid, allowlistedChats: allowlist.size() }, 'WhatsApp passive bridge connected');
      writeHealth(true, 'open');

      // Passively fetch group names & participant LID mappings so `list-chats` and allowlist LID lookups stay accurate
      try {
        const groups = await sock.groupFetchAllParticipating();
        let lidPairs = 0;
        for (const [gid, meta] of Object.entries(groups || {})) {
          db.upsertChatDirectory({
            jid: gid,
            displayName: meta.subject || null,
            chatType: 'group',
            // Never overwrite real last-message timestamps with group creation time or current wall clock
            lastSeenAt: 0,
          });
          for (const p of meta.participants || []) {
            const candidates = [p.id, p.jid, p.lid, p.phoneNumber].map(normalizeJid).filter(Boolean);
            const lid = candidates.find((x) => x.endsWith('@lid'));
            const phone = candidates.find((x) => x.endsWith('@s.whatsapp.net'));
            if (lid && phone) {
              db.upsertLidMap(lid, phone);
              lidPairs += 1;
            }
          }
        }
        logger.info(
          { groupCount: Object.keys(groups || {}).length, lidPairs },
          'Synced passive group directory metadata'
        );
      } catch (err) {
        logger.debug({ err: err.message }, 'groupFetchAllParticipating skipped');
      }
    }

    if (connection === 'close') {
      const statusCode = new Boom(lastDisconnect?.error)?.output?.statusCode;
      const loggedOut = statusCode === DisconnectReason.loggedOut;
      connectionState = loggedOut ? 'logged_out' : 'disconnected';
      writeHealth(!loggedOut, `closed:${statusCode || 'unknown'}`);

      if (loggedOut) {
        logger.error(
          'WhatsApp session logged out. Clear /srv/whatsapp-mcp/secrets/baileys_auth and re-pair.'
        );
        return;
      }

      if (!shuttingDown) {
        reconnectAttempt += 1;
        const delayMs = Math.min(60000, 2000 * Math.pow(1.6, Math.min(reconnectAttempt, 8)));
        logger.warn({ statusCode, delayMs: Math.round(delayMs) }, 'Connection closed; scheduling reconnect');
        clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(() => {
          connectSocket().catch((err) => logger.error({ err: err.message }, 'Reconnect failed'));
        }, delayMs);
      }
    }
  });

  // Passive metadata-only directory & LID normalization updates
  // Note: contacts.upsert/update fires for group members too — only update lid_map and
  // enrich names on existing chat_directory entries (never invent fake DM rows).
  const ingestContacts = (contacts) => {
    for (const c of contacts || []) {
      const id = normalizeJid(c.id || '');
      const lid = normalizeJid(c.lid || '');
      const phoneJid = normalizeJid(c.phoneNumber || '');
      if (lid && id.endsWith('@s.whatsapp.net')) db.upsertLidMap(lid, id);
      if (id.endsWith('@lid') && phoneJid) db.upsertLidMap(id, phoneJid);
      const name = c.name || c.notify || c.verifiedName || null;
      if (id && name) {
        db.updateExistingChatName({
          jid: id,
          altJid: lid || phoneJid || null,
          displayName: name,
        });
      }
    }
  };

  const toEpochSec = (val) => {
    if (!val) return 0;
    if (typeof val === 'number') return val;
    if (typeof val === 'bigint') return Number(val);
    if (typeof val === 'object' && typeof val.toNumber === 'function') return val.toNumber();
    if (typeof val === 'object' && typeof val.low === 'number') return val.low;
    const n = Number(val);
    return Number.isFinite(n) ? n : 0;
  };

  const ingestChats = (chats, contactNames = null, latestTsMap = null) => {
    for (const ch of chats || []) {
      const id = normalizeJid(ch.id || '');
      if (!id || id === 'status@broadcast' || id.endsWith('@newsletter')) continue;
      const alt = normalizeJid(ch.lidJid || ch.pnJid || '') || null;
      const { canonicalJid } = db.resolveCanonicalJid(id, alt);
      const ts = Math.max(
        toEpochSec(ch.conversationTimestamp),
        toEpochSec(ch.lastMessageRecvTimestamp),
        latestTsMap?.get(canonicalJid) || 0,
        latestTsMap?.get(id) || 0
      );
      const name =
        ch.name ||
        ch.subject ||
        contactNames?.get(canonicalJid) ||
        contactNames?.get(id) ||
        null;
      db.upsertChatDirectory({
        jid: id,
        altJid: alt,
        displayName: name,
        lastSeenAt: ts,
      });
    }
  };

  sock.ev.on('contacts.upsert', ingestContacts);
  sock.ev.on('contacts.update', ingestContacts);
  sock.ev.on('chats.upsert', (chats) => ingestChats(chats));
  sock.ev.on('chats.update', (chats) => ingestChats(chats));
  sock.ev.on('messaging-history.set', ({ chats, contacts, messages, syncType }) => {
    // Metadata only — NEVER store historical message bodies/media; only harvest LIDs,
    // contact display names, and real last-activity timestamps for chat_directory.
    const contactNames = new Map();
    for (const c of contacts || []) {
      const id = normalizeJid(c.id || '');
      const lid = normalizeJid(c.lid || '');
      const phoneJid = normalizeJid(c.phoneNumber || '');
      if (lid && id.endsWith('@s.whatsapp.net')) db.upsertLidMap(lid, id);
      if (id.endsWith('@lid') && phoneJid) db.upsertLidMap(id, phoneJid);
      const name = c.name || c.notify || c.verifiedName || null;
      if (name) {
        if (id) contactNames.set(id, name);
        if (lid) contactNames.set(lid, name);
        if (phoneJid) contactNames.set(phoneJid, name);
      }
    }

    const latestTsMap = new Map();
    const fallbackPushNames = new Map();
    for (const m of messages || []) {
      const rawRemote = m?.key?.remoteJid;
      if (!rawRemote || rawRemote === 'status@broadcast' || rawRemote.endsWith('@newsletter')) continue;
      const rawAlt = m?.key?.remoteJidAlt || m?.key?.senderPn || null;
      const { canonicalJid } = db.resolveCanonicalJid(rawRemote, rawAlt);
      const ts = getMessageTimestampSec(m);
      if (ts > (latestTsMap.get(canonicalJid) || 0)) {
        latestTsMap.set(canonicalJid, ts);
      }
      if (!canonicalJid.endsWith('@g.us') && !m.key?.fromMe && m.pushName && !fallbackPushNames.has(canonicalJid)) {
        fallbackPushNames.set(canonicalJid, m.pushName);
      }
    }

    ingestChats(chats, contactNames, latestTsMap);

    // Ensure any chat that had messages in bootstrap history (even if omitted from chats[]) has its timestamp
    for (const [jid, ts] of latestTsMap.entries()) {
      db.upsertChatDirectory({
        jid,
        displayName: contactNames.get(jid) || fallbackPushNames.get(jid) || null,
        lastSeenAt: ts,
      });
    }

    ingestContacts(contacts);
    logger.info(
      {
        syncType,
        chatsCount: (chats || []).length,
        contactsCount: (contacts || []).length,
        messagesTimestampScanned: (messages || []).length,
      },
      'Processed passive history metadata sync'
    );
  });

  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    if (type !== 'notify' && type !== 'append') return;
    for (const msg of messages || []) {
      try {
        await handleIncomingMessage(msg);
      } catch (err) {
        logger.error({ err: err.message, msgId: msg?.key?.id }, 'Unhandled error processing message');
      }
    }
  });
}

async function main() {
  const baileys = await import('@whiskeysockets/baileys');
  makeWASocket = baileys.default || baileys.makeWASocket;
  Browsers = baileys.Browsers;
  DisconnectReason = baileys.DisconnectReason;
  downloadMediaMessage = baileys.downloadMediaMessage;
  fetchLatestBaileysVersion = baileys.fetchLatestBaileysVersion;
  useMultiFileAuthState = baileys.useMultiFileAuthState;

  db = new BridgeDB(DB_PATH, SCHEMA_PATH, logger);
  allowlist = new AllowlistGate(CONFIG_DIR, logger);
  allowlist.watch();

  const heartbeat = setInterval(() => {
    writeHealth(connectionState !== 'logged_out', connectionState);
  }, 20000);

  const shutdown = (signal) => {
    if (shuttingDown) return;
    shuttingDown = true;
    logger.info({ signal }, 'Shutting down wa-bridge');
    clearInterval(heartbeat);
    clearTimeout(reconnectTimer);
    stopQrServer();
    allowlist.close();
    try {
      sock?.end?.();
    } catch {
      // ignore
    }
    try {
      db.close();
    } catch {
      // ignore
    }
    process.exit(0);
  };

  process.on('SIGTERM', () => shutdown('SIGTERM'));
  process.on('SIGINT', () => shutdown('SIGINT'));

  await connectSocket();
}

main().catch((err) => {
  logger.fatal({ err: err.message, stack: err.stack }, 'wa-bridge fatal startup error');
  process.exit(1);
});
