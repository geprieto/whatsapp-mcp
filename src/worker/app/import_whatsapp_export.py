"""Idempotent WhatsApp .txt / .zip chat export backfill CLI.

Usage:
  docker compose exec ai-worker python -m app.import_whatsapp_export \\
      --chat-jid 15551234567@s.whatsapp.net \\
      --file /path/to/WhatsApp_Chat.zip \\
      --my-name "Your Name"
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import sys
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import AllowlistGate, WorkerConfig, normalize_jid
from .db import WorkerDB, enforce_db_permissions
from .gemini_client import GeminiWorkerClient

logger = logging.getLogger("export-import")

# Handles both Android ("dd/mm/yy, HH:MM - Sender: msg") and iOS ("[dd/mm/yyyy, HH:MM:SS] Sender: msg")
# plus 12-hour AM/PM and Spanish "a. m." / "p. m." markers.
LINE_RE = re.compile(
    r"^(?:\u200e|\ufeff)?"
    r"(?:\[(?P<ios_date>\d{1,2}[/-]\d{1,2}[/-]\d{2,4}),?\s+(?P<ios_time>\d{1,2}:\d{2}(?::\d{2})?(?:\s*[apAP]\.?\s*[mM]\.?)?)\]\s+"
    r"|(?P<and_date>\d{1,2}[/-]\d{1,2}[/-]\d{2,4}),?\s+(?P<and_time>\d{1,2}:\d{2}(?::\d{2})?(?:\s*[apAP]\.?\s*[mM]\.?)?)\s+-\s+)"
    r"(?P<rest>.*)$"
)

OMITTED_PATTERNS = (
    "<media omitted>",
    "<multimedia omitido>",
    "imagen omitida",
    "image omitted",
    "video omitido",
    "video omitted",
    "audio omitido",
    "audio omitted",
    "sticker omitido",
    "sticker omitted",
    "documento omitido",
    "document omitted",
    "gif omitido",
    "gif omitted",
)


@dataclass
class ParsedMessage:
    timestamp_utc: int
    sender_name: str
    body: str
    msg_type: str
    from_me: bool


def _parse_datetime(date_str: str, time_str: str, tz: ZoneInfo, day_first: bool = True) -> int:
    clean_date = date_str.replace("-", "/")
    clean_time = re.sub(r"\s+", " ", time_str.strip()).lower()
    clean_time = clean_time.replace("a. m.", "am").replace("p. m.", "pm").replace("a.m.", "am").replace("p.m.", "pm")

    date_fmts = ["%d/%m/%Y", "%d/%m/%y", "%m/%d/%Y", "%m/%d/%y"] if day_first else ["%m/%d/%Y", "%m/%d/%y", "%d/%m/%Y", "%d/%m/%y"]
    time_fmts = ["%H:%M:%S", "%H:%M", "%I:%M:%S %p", "%I:%M %p", "%I:%M:%S%p", "%I:%M%p"]

    for df in date_fmts:
        for tf in time_fmts:
            try:
                dt = datetime.strptime(f"{clean_date} {clean_time}", f"{df} {tf}")
                return int(dt.replace(tzinfo=tz).timestamp())
            except ValueError:
                continue
    raise ValueError(f"Unrecognized timestamp: {date_str} {time_str}")


def _classify_body(body: str) -> tuple[str, str]:
    low = body.strip().lower().lstrip("\u200e")
    for pat in OMITTED_PATTERNS:
        if low == pat or low.endswith(pat):
            if "audio" in pat:
                return "audio", ""
            if "imag" in pat:
                return "image", ""
            if "video" in pat or "gif" in pat:
                return "video", ""
            if "sticker" in pat:
                return "sticker", ""
            if "doc" in pat:
                return "document", ""
            return "other", ""
    return "text", body.strip()


def _read_export_text(file_path: Path) -> str:
    if file_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(file_path, "r") as zf:
            txt_names = [n for n in zf.namelist() if n.lower().endswith(".txt") and not n.startswith("__MACOSX/")]
            if not txt_names:
                raise ValueError(f"No .txt chat transcript found inside {file_path}")
            # Prefer _chat.txt or largest .txt
            txt_names.sort(key=lambda n: (0 if n.lower().endswith("_chat.txt") else 1, -zf.getinfo(n).file_size))
            return zf.read(txt_names[0]).decode("utf-8", errors="replace")
    return file_path.read_text(encoding="utf-8", errors="replace")


def parse_whatsapp_export(
    text: str,
    tz_name: str = "America/Santiago",
    my_names: set[str] | None = None,
    day_first: bool = True,
) -> list[ParsedMessage]:
    tz = ZoneInfo(tz_name)
    my_lower = {n.strip().lower() for n in (my_names or set()) if n.strip()}

    raw_entries: list[tuple[int, str, list[str]]] = []
    for line in text.splitlines():
        m = LINE_RE.match(line)
        if m:
            d_str = m.group("ios_date") or m.group("and_date")
            t_str = m.group("ios_time") or m.group("and_time")
            rest = m.group("rest") or ""
            try:
                ts_utc = _parse_datetime(d_str, t_str, tz, day_first=day_first)
            except ValueError:
                if raw_entries:
                    raw_entries[-1][2].append(line)
                continue

            if ": " in rest:
                sender, first_body = rest.split(": ", 1)
                raw_entries.append((ts_utc, sender.strip(), [first_body]))
            else:
                # System notice (e.g. encryption banner / group subject change) — skip
                continue
        else:
            if raw_entries:
                raw_entries[-1][2].append(line)

    parsed: list[ParsedMessage] = []
    for ts_utc, sender, body_lines in raw_entries:
        full_body = "\n".join(body_lines).strip()
        msg_type, clean_body = _classify_body(full_body)
        from_me = sender.lower() in my_lower
        parsed.append(
            ParsedMessage(
                timestamp_utc=ts_utc,
                sender_name="Me" if from_me else sender,
                body=clean_body,
                msg_type=msg_type,
                from_me=from_me,
            )
        )
    return parsed


def deterministic_export_id(chat_jid: str, msg: ParsedMessage, seq_idx: int) -> str:
    payload = f"{chat_jid}|{msg.timestamp_utc}|{msg.sender_name}|{msg.msg_type}|{msg.body}|{seq_idx}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:28]
    return f"exp:{digest}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Idempotent WhatsApp .txt/.zip export importer")
    parser.add_argument("--chat-jid", required=True, help="Target canonical chat JID (or phone digits)")
    parser.add_argument("--file", required=True, help="Path to WhatsApp .txt or .zip export")
    parser.add_argument("--my-name", action="append", default=[], help="Your display name in the export (repeatable)")
    parser.add_argument("--tz", default=None, help="Export timezone (defaults to TZ env, America/Santiago)")
    parser.add_argument("--month-first", action="store_true", help="Use MM/DD/YY date ordering (US exports)")
    parser.add_argument("--force", action="store_true", help="Import even if chat-jid is not yet in allowlist.json")
    parser.add_argument("--dry-run", action="store_true", help="Parse and print summary without writing to SQLite")
    parser.add_argument("--embed-now", action="store_true", help="Immediately embed newly inserted messages")
    args = parser.parse_args()

    cfg = WorkerConfig.from_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")

    chat_jid = normalize_jid(args.chat_jid)
    export_path = Path(args.file)
    if not export_path.exists():
        print(f"Export file not found: {export_path}", file=sys.stderr)
        return 1

    gate = AllowlistGate(cfg.config_dir)
    if not gate.is_allowed(chat_jid) and not args.force:
        print(
            f"Refusing import: {chat_jid} is NOT in {cfg.config_dir / 'allowlist.json'}. "
            "Add it with `npm run allowlist -- add ...` first (or pass --force).",
            file=sys.stderr,
        )
        return 1

    tz_name = args.tz or cfg.tz
    text = _read_export_text(export_path)
    messages = parse_whatsapp_export(
        text,
        tz_name=tz_name,
        my_names=set(args.my_name),
        day_first=not args.month_first,
    )
    print(f"Parsed {len(messages)} message(s) from {export_path.name} (tz={tz_name}) for {chat_jid}")

    if args.dry_run:
        for sample in messages[:5]:
            print(f"  [{sample.timestamp_utc}] {sample.sender_name} ({sample.msg_type}): {sample.body[:80]}")
        return 0

    db = WorkerDB(cfg.db_path, cfg.schema_path, cfg.embedding_dim, cfg.embedding_model)
    inserted = 0
    skipped_dupes = 0
    now = int(time.time())
    dup_counters: dict[tuple[int, str, str], int] = {}

    db.conn.execute("BEGIN IMMEDIATE;")
    try:
        for msg in messages:
            key = (msg.timestamp_utc, msg.sender_name, msg.body)
            seq = dup_counters.get(key, 0)
            dup_counters[key] = seq + 1

            wa_msg_id = deterministic_export_id(chat_jid, msg, seq)
            embed_status = "pending" if len(msg.body.strip()) >= 8 else "skipped"
            cur = db.conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    wa_msg_id, chat_jid, sender_jid, sender_name, from_me, timestamp_utc,
                    msg_type, body, transcript_status, source, embedding_status,
                    created_at, updated_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'none', 'export', ?, ?, ?)
                """,
                (
                    wa_msg_id,
                    chat_jid,
                    msg.sender_name,
                    1 if msg.from_me else 0,
                    msg.timestamp_utc,
                    msg.msg_type,
                    msg.body,
                    embed_status,
                    now,
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped_dupes += 1

        if messages:
            max_ts = max(m.timestamp_utc for m in messages)
            chat_type = "group" if chat_jid.endswith("@g.us") else "dm"
            db.conn.execute(
                """
                INSERT INTO chat_directory (jid, chat_type, last_seen_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(jid) DO UPDATE SET
                    last_seen_at = MAX(chat_directory.last_seen_at, excluded.last_seen_at),
                    updated_at = excluded.updated_at
                """,
                (chat_jid, chat_type, max_ts, now),
            )
        db.conn.execute("COMMIT;")
        enforce_db_permissions(cfg.db_path)
    except Exception:
        db.conn.execute("ROLLBACK;")
        db.close()
        raise

    print(f"Import complete: inserted={inserted}, skipped_duplicates={skipped_dupes}")

    if args.embed_now and inserted > 0:
        gemini = GeminiWorkerClient(
            api_key=cfg.gemini_api_key,
            transcribe_model=cfg.transcribe_model,
            embedding_model=cfg.embedding_model,
            embedding_dim=cfg.embedding_dim,
        )
        embedded_total = 0
        while True:
            rows = db.conn.execute(
                """
                SELECT id, body FROM messages
                WHERE chat_jid = ? AND embedding_status = 'pending'
                ORDER BY id ASC LIMIT ?
                """,
                (chat_jid, cfg.embed_batch_size),
            ).fetchall()
            if not rows:
                break
            vecs = gemini.embed_documents([str(r["body"])[:4000] for r in rows])
            db.save_embeddings([(int(r["id"]), v) for r, v in zip(rows, vecs)])
            embedded_total += len(rows)
        print(f"Embedded {embedded_total} imported message(s) immediately.")

    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
