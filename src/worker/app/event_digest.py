"""Periodic WhatsApp-to-Calendar event detector & actionable HTML/.ics email digest.

CLI usage:
  docker compose exec ai-worker python -m app.event_digest --send-test-email
  docker compose exec ai-worker python -m app.event_digest --since-hours 12 --dry-run
  docker compose exec ai-worker python -m app.event_digest --since-hours 4
  docker compose exec ai-worker python -m app.event_digest --flush-pending
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import re
import smtplib
import sys
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .config import AllowlistGate, WorkerConfig
from .db import WorkerDB
from .gemini_client import GeminiWorkerClient

logger = logging.getLogger("event-digest")

_CONFIDENCE_RANK = {"low": 1, "medium": 2, "high": 3}
_META_LAST_MSG_ID = "event_digest_last_msg_id"
_META_LAST_RUN_TS = "event_digest_last_run_ts"


@dataclass
class CalendarCandidate:
    chat_jid: str
    chat_label: str
    title: str
    start_iso: str
    end_iso: str
    is_all_day: bool
    time_assumed: bool
    location: str
    description: str
    source_quote: str
    source_message_ids: list[int]
    confidence: str
    event_id: int | None = None


def _fold_norm(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    return re.sub(r"[^a-z0-9]+", " ", stripped).strip()


def is_quiet_hours(now_local: datetime, quiet_start: int, quiet_end: int) -> bool:
    """Return True if now_local.hour falls inside [quiet_start, quiet_end) wrapping midnight."""
    if quiet_start == quiet_end:
        return False
    h = now_local.hour
    if quiet_start > quiet_end:
        return h >= quiet_start or h < quiet_end
    return quiet_start <= h < quiet_end


def compute_event_fingerprint(chat_jid: str, start_iso: str, title: str) -> str:
    day_part = (start_iso or "")[:10]
    norm_title = _fold_norm(title)[:80]
    raw = f"{chat_jid.strip().lower()}|{day_part}|{norm_title}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _parse_local_start_end(ev: CalendarCandidate, tz: ZoneInfo) -> tuple[date | datetime, date | datetime, bool]:
    """Normalize start/end ISO strings into date (all-day) or tz-aware datetime objects."""
    s_raw = (ev.start_iso or "").strip()
    e_raw = (ev.end_iso or "").strip()

    if ev.is_all_day or re.fullmatch(r"\d{4}-\d{2}-\d{2}", s_raw):
        d_start = date.fromisoformat(s_raw[:10])
        try:
            d_end = date.fromisoformat(e_raw[:10]) if e_raw else d_start + timedelta(days=1)
        except ValueError:
            d_end = d_start + timedelta(days=1)
        if d_end <= d_start:
            d_end = d_start + timedelta(days=1)
        return d_start, d_end, True

    dt_start = datetime.fromisoformat(s_raw.replace("Z", "+00:00"))
    if dt_start.tzinfo is None:
        dt_start = dt_start.replace(tzinfo=tz)
    else:
        dt_start = dt_start.astimezone(tz)

    try:
        dt_end = datetime.fromisoformat(e_raw.replace("Z", "+00:00")) if e_raw else dt_start + timedelta(hours=1)
        if dt_end.tzinfo is None:
            dt_end = dt_end.replace(tzinfo=tz)
        else:
            dt_end = dt_end.astimezone(tz)
    except ValueError:
        dt_end = dt_start + timedelta(hours=1)

    if dt_end <= dt_start:
        dt_end = dt_start + timedelta(hours=1)
    return dt_start, dt_end, False


def build_google_calendar_url(ev: CalendarCandidate, tz_name: str = "America/Santiago") -> str:
    """Build Google Calendar pre-filled template URL (works on phone & laptop with zero inbound server)."""
    tz = ZoneInfo(tz_name)
    start_obj, end_obj, all_day = _parse_local_start_end(ev, tz)

    if all_day:
        assert isinstance(start_obj, date) and isinstance(end_obj, date)
        dates_param = f"{start_obj.strftime('%Y%m%d')}/{end_obj.strftime('%Y%m%d')}"
    else:
        assert isinstance(start_obj, datetime) and isinstance(end_obj, datetime)
        dates_param = f"{start_obj.strftime('%Y%m%dT%H%M%S')}/{end_obj.strftime('%Y%m%dT%H%M%S')}"

    details_parts = []
    if ev.description:
        details_parts.append(ev.description.strip())
    details_parts.append(f"WhatsApp chat: {ev.chat_label}")
    if ev.source_quote:
        details_parts.append(f'Quote: "{ev.source_quote.strip()}"')
    details_text = "\n\n".join(details_parts)

    params: dict[str, str] = {
        "action": "TEMPLATE",
        "text": ev.title.strip(),
        "dates": dates_param,
        "ctz": tz_name,
        "details": details_text,
    }
    if ev.location and ev.location.strip():
        params["location"] = ev.location.strip()
    return "https://calendar.google.com/calendar/render?" + urlencode(params)


def _ics_escape(text: str) -> str:
    s = (text or "").replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace(";", r"\;").replace(",", r"\,").replace("\n", r"\n")
    return s


def _ics_fold_line(line: str) -> str:
    """Fold RFC 5545 content lines at 75 UTF-8 octets."""
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return line
    chunks: list[str] = []
    cur = ""
    cur_bytes = 0
    limit = 75
    for ch in line:
        ch_b = len(ch.encode("utf-8"))
        if cur_bytes + ch_b > limit:
            chunks.append(cur)
            cur = " " + ch
            cur_bytes = 1 + ch_b
            limit = 75
        else:
            cur += ch
            cur_bytes += ch_b
    if cur:
        chunks.append(cur)
    return "\r\n".join(chunks)


def build_ics_attachment(ev: CalendarCandidate, tz_name: str = "America/Santiago", index: int = 1) -> tuple[str, bytes]:
    """Generate RFC 5545 .ics attachment for native 1-tap calendar import on iPhone, macOS, and Android."""
    tz = ZoneInfo(tz_name)
    start_obj, end_obj, all_day = _parse_local_start_end(ev, tz)
    uid_hash = compute_event_fingerprint(ev.chat_jid, ev.start_iso, ev.title)
    dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Gollum WhatsApp Hub//Calendar Digest//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{uid_hash}@gollum.whatsapp-mcp.local",
        f"DTSTAMP:{dtstamp}",
    ]

    if all_day:
        assert isinstance(start_obj, date) and isinstance(end_obj, date)
        lines.append(f"DTSTART;VALUE=DATE:{start_obj.strftime('%Y%m%d')}")
        lines.append(f"DTEND;VALUE=DATE:{end_obj.strftime('%Y%m%d')}")
    else:
        assert isinstance(start_obj, datetime) and isinstance(end_obj, datetime)
        start_utc = start_obj.astimezone(timezone.utc)
        end_utc = end_obj.astimezone(timezone.utc)
        lines.append(f"DTSTART:{start_utc.strftime('%Y%m%dT%H%M%SZ')}")
        lines.append(f"DTEND:{end_utc.strftime('%Y%m%dT%H%M%SZ')}")

    desc_parts = [p for p in [ev.description.strip(), f"WhatsApp: {ev.chat_label}", f'"{ev.source_quote.strip()}"' if ev.source_quote else ""] if p]
    lines.append(f"SUMMARY:{_ics_escape(ev.title.strip())}")
    lines.append(f"DESCRIPTION:{_ics_escape(chr(10).join(desc_parts))}")
    if ev.location and ev.location.strip():
        lines.append(f"LOCATION:{_ics_escape(ev.location.strip())}")
    lines.extend(["END:VEVENT", "END:VCALENDAR"])

    folded = "\r\n".join(_ics_fold_line(line) for line in lines) + "\r\n"
    slug = re.sub(r"[^a-z0-9]+", "-", _fold_norm(ev.title))[:36].strip("-") or f"event-{index}"
    filename = f"event-{index}-{slug}.ics"
    return filename, folded.encode("utf-8")


def _format_human_when(ev: CalendarCandidate, tz_name: str) -> str:
    tz = ZoneInfo(tz_name)
    start_obj, end_obj, all_day = _parse_local_start_end(ev, tz)
    if all_day:
        assert isinstance(start_obj, date)
        return start_obj.strftime("%a %d %b %Y (Todo el día)")
    assert isinstance(start_obj, datetime) and isinstance(end_obj, datetime)
    if start_obj.date() == end_obj.date():
        return f"{start_obj.strftime('%a %d %b %Y, %H:%M')} – {end_obj.strftime('%H:%M')} ({tz_name})"
    return f"{start_obj.strftime('%a %d %b %Y %H:%M')} – {end_obj.strftime('%a %d %b %Y %H:%M')} ({tz_name})"


def build_digest_email(
    events: list[CalendarCandidate],
    *,
    tz_name: str,
    sender_email: str,
    recipient_email: str,
    subject_prefix: str = "WhatsApp Calendar",
) -> MIMEMultipart:
    """Render a mobile- & desktop-friendly HTML + plain-text email with CTA buttons and .ics attachments."""
    count = len(events)
    first_title = events[0].title[:50] if count == 1 else f"{count} posibles eventos detectados"
    subject = f"[{subject_prefix}] {first_title}"

    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = sender_email
    msg["To"] = recipient_email

    alt = MIMEMultipart("alternative")
    plain_lines = [
        f"Se detectaron {count} evento(s) en tus chats de WhatsApp ({tz_name}):",
        "",
    ]
    html_cards: list[str] = []

    for idx, ev in enumerate(events, start=1):
        when_str = _format_human_when(ev, tz_name)
        gcal_url = build_google_calendar_url(ev, tz_name)
        conf_color = "#137333" if ev.confidence == "high" else "#b06000"
        conf_bg = "#e6f4ea" if ev.confidence == "high" else "#fef7e0"
        time_badge = (
            ' <span style="display:inline-block;background:#fce8e6;color:#c5221f;'
            'font-size:11px;font-weight:600;padding:2px 8px;border-radius:10px;margin-left:6px;">'
            "Hora estimada</span>"
            if ev.time_assumed
            else ""
        )

        plain_lines.extend(
            [
                f"{idx}. {ev.title}",
                f"   Cuándo: {when_str}" + (" [hora estimada]" if ev.time_assumed else ""),
                f"   Chat: {ev.chat_label} (confianza: {ev.confidence})",
            ]
        )
        if ev.location:
            plain_lines.append(f"   Lugar: {ev.location}")
        if ev.description:
            plain_lines.append(f"   Detalle: {ev.description}")
        if ev.source_quote:
            plain_lines.append(f'   Cita: "{ev.source_quote}"')
        plain_lines.append(f"   Agregar a Google Calendar: {gcal_url}")
        plain_lines.append("")

        loc_html = (
            f'<div style="color:#444;font-size:14px;margin:4px 0;"><strong>Lugar:</strong> {html.escape(ev.location)}</div>'
            if ev.location
            else ""
        )
        desc_html = (
            f'<div style="color:#333;font-size:14px;margin:8px 0;">{html.escape(ev.description)}</div>'
            if ev.description
            else ""
        )
        quote_html = (
            f'<blockquote style="margin:10px 0;padding:8px 12px;border-left:3px solid #dadce0;'
            f'background:#f8f9fa;color:#555;font-size:13px;font-style:italic;">'
            f'&ldquo;{html.escape(ev.source_quote)}&rdquo;</blockquote>'
            if ev.source_quote
            else ""
        )

        card = f"""
        <div style="border:1px solid #e0e0e0;border-radius:10px;padding:16px 18px;margin:0 0 16px 0;background:#ffffff;">
          <div style="margin-bottom:6px;">
            <span style="display:inline-block;background:{conf_bg};color:{conf_color};font-size:11px;font-weight:600;padding:2px 8px;border-radius:10px;text-transform:uppercase;">
              {html.escape(ev.confidence)}
            </span>
            <span style="color:#666;font-size:12px;margin-left:8px;">Chat: <strong>{html.escape(ev.chat_label)}</strong></span>
            {time_badge}
          </div>
          <h2 style="margin:4px 0 8px 0;font-size:18px;line-height:1.3;color:#111;">{html.escape(ev.title)}</h2>
          <div style="color:#202124;font-size:14px;margin:4px 0;"><strong>Cuándo:</strong> {html.escape(when_str)}</div>
          {loc_html}
          {desc_html}
          {quote_html}
          <div style="margin-top:14px;">
            <a href="{html.escape(gcal_url, quote=True)}"
               target="_blank"
               rel="noopener noreferrer"
               style="display:inline-block;background:#1a73e8;color:#ffffff;text-decoration:none;font-weight:600;font-size:14px;padding:11px 18px;border-radius:8px;">
              + Agregar a Google Calendar
            </a>
          </div>
        </div>
        """
        html_cards.append(card)

    html_doc = f"""<!doctype html>
<html lang="es">
<body style="margin:0;padding:16px;background:#f4f6f8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#202124;">
  <div style="max-width:600px;margin:0 auto;">
    <div style="margin-bottom:14px;">
      <h1 style="margin:0 0 4px 0;font-size:20px;color:#111;">WhatsApp → Google Calendar</h1>
      <div style="color:#5f6368;font-size:13px;">
        {count} evento(s) detectado(s) en tus chats permitidos en Gollum. Toca el botón para revisar y guardar en Google Calendar, o abre el archivo <code>.ics</code> adjunto en tu teléfono.
      </div>
    </div>
    {''.join(html_cards)}
    <div style="color:#80868b;font-size:12px;text-align:center;margin-top:12px;">
      Generado localmente por Gollum (ai-worker) · Zona horaria: {html.escape(tz_name)}
    </div>
  </div>
</body>
</html>
"""

    alt.attach(MIMEText("\n".join(plain_lines), "plain", "utf-8"))
    alt.attach(MIMEText(html_doc, "html", "utf-8"))
    msg.attach(alt)

    # Attach RFC 5545 .ics per event for native 1-tap iPhone / Apple Mail / Android import
    for idx, ev in enumerate(events, start=1):
        filename, ics_bytes = build_ics_attachment(ev, tz_name=tz_name, index=idx)
        part = MIMEBase("text", "calendar", charset="utf-8", method="PUBLISH", name=filename)
        part.set_payload(ics_bytes)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=filename)
        msg.attach(part)

    return msg


def send_email_smtp(msg: MIMEMultipart, cfg: WorkerConfig) -> None:
    if not cfg.smtp_user or not cfg.smtp_app_password or not cfg.event_notify_to:
        raise RuntimeError("SMTP_USER, SMTP_APP_PASSWORD, and EVENT_NOTIFY_TO must be configured in .env")
    if cfg.smtp_port == 465:
        with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=20) as smtp:
            smtp.login(cfg.smtp_user, cfg.smtp_app_password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20) as smtp:
            smtp.starttls()
            smtp.login(cfg.smtp_user, cfg.smtp_app_password)
            smtp.send_message(msg)


def _format_msg_line(row: Any, tz: ZoneInfo) -> str:
    dt_local = datetime.fromtimestamp(int(row["timestamp_utc"]), tz=tz)
    ts_str = dt_local.strftime("%a %Y-%m-%d %H:%M")
    sender = "Me" if row["from_me"] else (row["sender_name"] or "Contact")
    tag = " [voice note]" if row["msg_type"] == "audio" else ""
    body = re.sub(r"\s+", " ", str(row["body"] or "")).strip()[:600]
    return f"[id={row['id']} | {ts_str} | {sender}{tag}]: {body}"


def _row_to_candidate(row: Any) -> CalendarCandidate:
    try:
        mids = json.loads(row["source_message_ids_json"] or "[]")
    except Exception:
        mids = []
    return CalendarCandidate(
        event_id=int(row["id"]),
        chat_jid=str(row["chat_jid"]),
        chat_label=str(row["chat_label"] or row["chat_jid"]),
        title=str(row["title"]),
        start_iso=str(row["start_iso"]),
        end_iso=str(row["end_iso"]),
        is_all_day=bool(row["is_all_day"]),
        time_assumed=bool(row["time_assumed"]),
        location=str(row["location"] or ""),
        description=str(row["description"] or ""),
        source_quote=str(row["source_quote"] or ""),
        source_message_ids=[int(x) for x in mids],
        confidence=str(row["confidence"] or "medium"),
    )


def run_event_scan(
    db: WorkerDB,
    gate: AllowlistGate,
    gemini: GeminiWorkerClient,
    cfg: WorkerConfig,
    *,
    after_msg_id: int | None = None,
    up_to_msg_id: int | None = None,
    since_ts: int | None = None,
    dry_run: bool = False,
) -> list[CalendarCandidate]:
    """Scan messages in the specified window per-chat, extract events, and persist deduplicated rows."""
    tz = ZoneInfo(cfg.tz)
    now_local = datetime.now(tz)
    ref_now_iso = now_local.strftime("%a %Y-%m-%dT%H:%M:%S %Z")
    min_rank = _CONFIDENCE_RANK.get(cfg.event_min_confidence, 2)

    rows = db.fetch_messages_for_event_scan(
        after_msg_id=after_msg_id,
        up_to_msg_id=up_to_msg_id,
        since_ts=since_ts,
    )
    if not rows:
        return []

    by_chat: dict[str, list[Any]] = defaultdict(list)
    for r in rows:
        chat_jid = str(r["chat_jid"])
        alt_jid = r["alt_jid"]
        if not gate.is_allowed(chat_jid, alt_jid):
            continue
        if gate.is_event_scan_excluded(chat_jid, alt_jid):
            continue
        by_chat[chat_jid].append(r)

    detected: list[CalendarCandidate] = []
    for chat_jid, chat_rows in by_chat.items():
        first_id = int(chat_rows[0]["id"])
        ctx_rows = db.fetch_chat_context_before(chat_jid, before_msg_id=first_id, limit=6)
        chat_label = gate.get_label(chat_jid) or chat_rows[0]["chat_display_name"] or chat_jid
        aliases = gate.get_aliases(chat_jid)

        ctx_lines = [_format_msg_line(r, tz) for r in ctx_rows]
        new_lines = [_format_msg_line(r, tz) for r in chat_rows[-60:]]

        try:
            raw_events = gemini.extract_calendar_events(
                model=cfg.event_extract_model,
                chat_label=str(chat_label),
                aliases=aliases,
                tz_name=cfg.tz,
                reference_now_iso=ref_now_iso,
                context_lines=ctx_lines,
                new_lines=new_lines,
            )
        except Exception as exc:
            logger.error("Event extraction failed for chat=%s: %s", chat_jid, exc)
            continue

        for raw in raw_events:
            title = str(raw.get("title") or "").strip()[:100]
            start_iso = str(raw.get("start_iso") or "").strip()
            end_iso = str(raw.get("end_iso") or "").strip()
            conf = str(raw.get("confidence") or "low").strip().lower()
            if not title or not start_iso:
                continue

            cand = CalendarCandidate(
                chat_jid=chat_jid,
                chat_label=str(chat_label),
                title=title,
                start_iso=start_iso,
                end_iso=end_iso,
                is_all_day=bool(raw.get("is_all_day")),
                time_assumed=bool(raw.get("time_assumed")),
                location=str(raw.get("location") or "").strip()[:200],
                description=str(raw.get("description") or "").strip()[:500],
                source_quote=str(raw.get("source_quote") or "").strip()[:240],
                source_message_ids=[int(x) for x in (raw.get("source_message_ids") or []) if str(x).isdigit()],
                confidence=conf if conf in _CONFIDENCE_RANK else "low",
            )

            # Validate parseable dates before storing/notifying
            try:
                _parse_local_start_end(cand, tz)
            except ValueError as exc:
                logger.warning("Skipping unparseable event %r (%s): %s", cand.title, cand.start_iso, exc)
                continue

            meets_threshold = _CONFIDENCE_RANK.get(cand.confidence, 1) >= min_rank
            status = "pending_email" if meets_threshold else "skipped_low_conf"

            if dry_run:
                if meets_threshold:
                    detected.append(cand)
                continue

            fp = compute_event_fingerprint(cand.chat_jid, cand.start_iso, cand.title)
            eid = db.insert_detected_event(
                fingerprint=fp,
                chat_jid=cand.chat_jid,
                chat_label=cand.chat_label,
                title=cand.title,
                start_iso=cand.start_iso,
                end_iso=cand.end_iso,
                is_all_day=cand.is_all_day,
                time_assumed=cand.time_assumed,
                location=cand.location or None,
                description=cand.description,
                source_quote=cand.source_quote,
                source_message_ids_json=json.dumps(cand.source_message_ids),
                confidence=cand.confidence,
                status=status,
            )
            if eid is not None and meets_threshold:
                cand.event_id = eid
                detected.append(cand)

    return detected


def flush_pending_emails(db: WorkerDB, cfg: WorkerConfig, *, ignore_quiet: bool = False) -> int:
    tz = ZoneInfo(cfg.tz)
    now_local = datetime.now(tz)
    if not ignore_quiet and is_quiet_hours(now_local, cfg.event_digest_quiet_start, cfg.event_digest_quiet_end):
        return 0

    rows = db.fetch_pending_email_events()
    if not rows:
        return 0

    events = [_row_to_candidate(r) for r in rows]
    msg = build_digest_email(
        events,
        tz_name=cfg.tz,
        sender_email=cfg.smtp_user,
        recipient_email=cfg.event_notify_to,
    )
    send_email_smtp(msg, cfg)
    db.mark_events_emailed([e.event_id for e in events if e.event_id is not None])
    logger.info("Sent calendar digest email with %d event(s) to %s", len(events), cfg.event_notify_to)
    return len(events)


def maybe_run_event_digest(
    db: WorkerDB,
    gate: AllowlistGate,
    gemini: GeminiWorkerClient,
    cfg: WorkerConfig,
) -> None:
    """Called periodically from ai-worker main loop; zero-op unless EVENT_DIGEST_ENABLED=true."""
    if not cfg.event_digest_enabled:
        return

    now_epoch = int(time.time())
    interval_sec = int(cfg.event_digest_interval_hours * 3600)

    # First-time bootstrap: anchor cursor to current MAX(id) so we don't spam historical messages
    last_msg_raw = db.get_meta(_META_LAST_MSG_ID)
    if last_msg_raw is None:
        max_id = db.get_max_message_id()
        db.set_meta(_META_LAST_MSG_ID, str(max_id))
        db.set_meta(_META_LAST_RUN_TS, str(now_epoch))
        logger.info(
            "Initialized event digest cursor at message_id=%d (interval=%.1fh, quiet=%02d:00-%02d:00 %s)",
            max_id,
            cfg.event_digest_interval_hours,
            cfg.event_digest_quiet_start,
            cfg.event_digest_quiet_end,
            cfg.tz,
        )
        return

    # Always try flushing deferred overnight pending events as soon as quiet hours end
    try:
        flush_pending_emails(db, cfg, ignore_quiet=False)
    except Exception as exc:
        logger.error("Failed to flush pending calendar digest emails: %s", exc)

    last_run_ts = int(db.get_meta(_META_LAST_RUN_TS) or "0")
    if now_epoch - last_run_ts < interval_sec:
        return

    last_msg_id = int(last_msg_raw)
    max_id = db.get_max_message_id()
    oldest_pending_audio = db.get_oldest_pending_audio_message_id()
    upper_id = min(max_id, oldest_pending_audio - 1) if oldest_pending_audio is not None else max_id

    if upper_id > last_msg_id:
        new_events = run_event_scan(
            db,
            gate,
            gemini,
            cfg,
            after_msg_id=last_msg_id,
            up_to_msg_id=upper_id,
            dry_run=False,
        )
        db.set_meta(_META_LAST_MSG_ID, str(upper_id))
        logger.info(
            "Event scan completed (msgs %d..%d): %d new qualifying event(s)",
            last_msg_id + 1,
            upper_id,
            len(new_events),
        )

    db.set_meta(_META_LAST_RUN_TS, str(now_epoch))

    try:
        flush_pending_emails(db, cfg, ignore_quiet=False)
    except Exception as exc:
        logger.error("Failed to send calendar digest email: %s", exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="WhatsApp Calendar Event Digest CLI")
    parser.add_argument("--since-hours", type=float, default=None, help="Scan messages from the last H hours")
    parser.add_argument("--dry-run", action="store_true", help="Extract & print events without saving or emailing")
    parser.add_argument("--send-test-email", action="store_true", help="Send a 1-event test email to verify SMTP & buttons")
    parser.add_argument("--flush-pending", action="store_true", help="Send any pending_email events immediately")
    args = parser.parse_args()

    cfg = WorkerConfig.from_env()
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO), format="%(asctime)s %(levelname)s [%(name)s] %(message)s")

    if args.send_test_email:
        tz = ZoneInfo(cfg.tz)
        tomorrow = (datetime.now(tz) + timedelta(days=1)).replace(hour=16, minute=30, second=0, microsecond=0)
        sample = CalendarCandidate(
            chat_jid="56992773039@s.whatsapp.net",
            chat_label="Message Yourself (Test)",
            title="Prueba Gollum: Revisión bomba de agua",
            start_iso=tomorrow.strftime("%Y-%m-%dT%H:%M:%S"),
            end_iso=(tomorrow + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
            is_all_day=False,
            time_assumed=False,
            location="Casa",
            description="Correo de prueba para verificar el botón 'Agregar a Google Calendar' y el archivo .ics adjunto en teléfono y laptop.",
            source_quote="Mañana a las 16:30 viene el técnico a revisar la bomba de agua en la casa",
            source_message_ids=[],
            confidence="high",
        )
        msg = build_digest_email(
            [sample],
            tz_name=cfg.tz,
            sender_email=cfg.smtp_user,
            recipient_email=cfg.event_notify_to,
            subject_prefix="WhatsApp Calendar TEST",
        )
        send_email_smtp(msg, cfg)
        print(f"[ OK ] Test digest email sent to {cfg.event_notify_to} via {cfg.smtp_host}:{cfg.smtp_port}")
        print(f"       Google Calendar URL: {build_google_calendar_url(sample, cfg.tz)}")
        return 0

    db = WorkerDB(cfg.db_path, cfg.schema_path, cfg.embedding_dim, cfg.embedding_model)
    gate = AllowlistGate(cfg.config_dir)
    gemini = GeminiWorkerClient(
        api_key=cfg.gemini_api_key,
        transcribe_model=cfg.transcribe_model,
        embedding_model=cfg.embedding_model,
        embedding_dim=cfg.embedding_dim,
    )

    try:
        if args.flush_pending:
            sent = flush_pending_emails(db, cfg, ignore_quiet=True)
            print(f"Flushed {sent} pending event(s).")
            return 0

        hours = args.since_hours if args.since_hours is not None else cfg.event_digest_interval_hours
        since_ts = int(time.time() - hours * 3600)
        events = run_event_scan(db, gate, gemini, cfg, since_ts=since_ts, dry_run=args.dry_run)
        print(f"Detected {len(events)} qualifying event(s) in the last {hours:.1f}h (dry_run={args.dry_run}):")
        for idx, ev in enumerate(events, start=1):
            print(f"  {idx}. [{ev.confidence}] {ev.title} | {ev.start_iso} -> {ev.end_iso} ({ev.chat_label})")
            print(f"     URL: {build_google_calendar_url(ev, cfg.tz)}")
        if not args.dry_run and events:
            sent = flush_pending_emails(db, cfg, ignore_quiet=True)
            print(f"Emailed {sent} event(s) to {cfg.event_notify_to}.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
