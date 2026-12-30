"""Gemini API client wrapper for zero-retention transcription & L2-normalized embeddings."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from pathlib import Path

from google import genai
from google.genai import types

from .db import l2_normalize

logger = logging.getLogger(__name__)

# Inline base64 cap (15 MiB binary -> ~20 MiB base64 JSON; above this use Files API + delete)
INLINE_AUDIO_MAX_BYTES = 15 * 1024 * 1024
FILES_API_MAX_BYTES = 50 * 1024 * 1024

STRUCTURED_TRANSCRIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "transcript": {
            "type": "string",
            "description": "Verbatim transcript in the original spoken language(s), preserving Chilean Spanish and English code-switching.",
        },
        "language": {
            "type": "string",
            "description": "Primary BCP-47 language code detected (e.g. es-CL, es, en, mixed).",
        },
        "summary_tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "3 to 6 concise searchable topic/entity tags in lowercase.",
        },
    },
    "required": ["transcript", "language", "summary_tags"],
}

EVENT_EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Concise calendar event title (max 80 chars, in the chat's natural language).",
                    },
                    "start_iso": {
                        "type": "string",
                        "description": "Start datetime in America/Santiago without offset: YYYY-MM-DDTHH:MM:SS for timed events, or YYYY-MM-DD for all-day events.",
                    },
                    "end_iso": {
                        "type": "string",
                        "description": "End datetime in America/Santiago: YYYY-MM-DDTHH:MM:SS (default +1 hour if duration unspecified), or YYYY-MM-DD (exclusive next day) for all-day events.",
                    },
                    "is_all_day": {
                        "type": "boolean",
                        "description": "True if the event has a date but no specific time of day.",
                    },
                    "time_assumed": {
                        "type": "boolean",
                        "description": "True if the chat did not specify an exact hour (or only gave an approximate part of day like 'en la tarde').",
                    },
                    "location": {
                        "type": "string",
                        "description": "Physical address, venue, or meeting link if mentioned; empty string otherwise.",
                    },
                    "description": {
                        "type": "string",
                        "description": "Brief 1-2 sentence summary with who/what/notes useful on a calendar invite.",
                    },
                    "source_quote": {
                        "type": "string",
                        "description": "Short verbatim quote (<=180 chars) from the [NEW] message(s) that triggered this event.",
                    },
                    "source_message_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Message IDs from the [NEW] section that mention this event.",
                    },
                    "confidence": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                        "description": "high = explicit date+commitment; medium = clear upcoming plan/deadline with minor ambiguity; low = tentative/vague.",
                    },
                },
                "required": [
                    "title",
                    "start_iso",
                    "end_iso",
                    "is_all_day",
                    "time_assumed",
                    "location",
                    "description",
                    "source_quote",
                    "source_message_ids",
                    "confidence",
                ],
            },
        }
    },
    "required": ["events"],
}


def normalize_audio_mime(mime_type: str | None) -> str:
    base = (mime_type or "audio/ogg").split(";", 1)[0].strip().lower()
    if base in ("audio/ogg", "application/ogg", "audio/opus"):
        return "audio/ogg"
    return base or "audio/ogg"


@dataclass
class TranscriptionResult:
    transcript: str
    language: str | None = None
    summary_tags: list[str] | None = None


class GeminiWorkerClient:
    def __init__(
        self,
        api_key: str,
        transcribe_model: str = "gemini-transcribe-1",
        embedding_model: str = "gemini-embedding-001",
        embedding_dim: int = 768,
    ) -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY is required")
        self.transcribe_model = transcribe_model
        self.embedding_model = embedding_model
        self.embedding_dim = embedding_dim

        # v1beta client for gemini-transcribe-1 (Interactions API) and Files API
        self.v1beta_client = genai.Client(
            api_key=api_key,
            http_options={"api_version": "v1beta", "timeout": 180_000},
        )
        # Default v1 client for embeddings and standard Interactions models (e.g. gemini-3.5-flash-lite)
        self.client = genai.Client(
            api_key=api_key,
            http_options={"timeout": 60_000},
        )

    def transcribe_audio_file(
        self,
        audio_path: Path,
        mime_type: str = "audio/ogg",
        custom_vocabulary: list[str] | None = None,
        language_codes: tuple[str, ...] = (),
    ) -> TranscriptionResult:
        """Transcribe an audio file with store=False; auto-switches inline (<=15MB) vs Files API (15-50MB)."""
        if not audio_path.exists():
            raise FileNotFoundError(f"Audio file missing: {audio_path}")

        size = audio_path.stat().st_size
        if size <= 0:
            raise ValueError("Audio file is empty")
        if size > FILES_API_MAX_BYTES:
            raise ValueError(f"Audio file size {size} exceeds 50 MB limit")

        norm_mime = normalize_audio_mime(mime_type)
        use_dedicated_transcribe = self.transcribe_model.startswith("gemini-transcribe")
        active_client = self.v1beta_client if use_dedicated_transcribe else self.client

        uploaded_file = None
        try:
            if size <= INLINE_AUDIO_MAX_BYTES:
                raw_bytes = audio_path.read_bytes()
                audio_part = {
                    "type": "audio",
                    "data": base64.b64encode(raw_bytes).decode("ascii"),
                    "mime_type": norm_mime,
                }
            else:
                logger.info("Audio %d bytes > 15 MiB; uploading transiently via Files API", size)
                uploaded_file = active_client.files.upload(
                    file=str(audio_path),
                    config={"mime_type": norm_mime},
                )
                audio_part = {
                    "type": "audio",
                    "uri": uploaded_file.uri,
                    "mime_type": uploaded_file.mime_type or norm_mime,
                }

            if use_dedicated_transcribe:
                transcription_cfg: dict = {
                    "mode": {"type": "verbatim"},
                }
                # Note: custom_vocabulary is incompatible with diarization/timestamps (both disabled here)
                if custom_vocabulary:
                    transcription_cfg["custom_vocabulary"] = custom_vocabulary[:1000]
                if language_codes:
                    transcription_cfg["language_codes"] = list(language_codes)

                interaction = self.v1beta_client.interactions.create(
                    model=self.transcribe_model,
                    store=False,
                    input=[audio_part],
                    generation_config={"transcription_config": transcription_cfg},
                )
                text = (interaction.output_text or "").strip()
                return TranscriptionResult(transcript=text)

            # Optional single-pass structured JSON mode (e.g. TRANSCRIBE_MODEL=gemini-3.5-flash-lite)
            vocab_hint = ""
            if custom_vocabulary:
                vocab_hint = " Domain terms/proper nouns: " + ", ".join(custom_vocabulary[:100]) + "."
            prompt = (
                "Transcribe this WhatsApp voice note accurately verbatim in its original language "
                "(Chilean Spanish, English, or code-switched). Do not translate. Return JSON matching the schema."
                + vocab_hint
            )
            interaction = self.client.interactions.create(
                model=self.transcribe_model,
                store=False,
                input=[{"type": "text", "text": prompt}, audio_part],
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": STRUCTURED_TRANSCRIPT_SCHEMA,
                },
            )
            parsed = json.loads(interaction.output_text or "{}")
            return TranscriptionResult(
                transcript=str(parsed.get("transcript", "")).strip(),
                language=str(parsed.get("language", "")).strip() or None,
                summary_tags=list(parsed.get("summary_tags") or []) or None,
            )
        finally:
            if uploaded_file is not None and getattr(uploaded_file, "name", None):
                try:
                    active_client.files.delete(name=uploaded_file.name)
                except Exception as exc:
                    logger.warning("Failed to delete transient uploaded file %s: %s", uploaded_file.name, exc)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of document texts with gemini-embedding-001 (768d) and L2-normalize."""
        if not texts:
            return []
        response = self.client.models.embed_content(
            model=self.embedding_model,
            contents=texts,
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=self.embedding_dim,
            ),
        )
        embeddings = response.embeddings or []
        if len(embeddings) != len(texts):
            raise RuntimeError(f"Expected {len(texts)} embeddings, received {len(embeddings)}")
        return [l2_normalize(emb.values) for emb in embeddings]

    def extract_calendar_events(
        self,
        *,
        model: str,
        chat_label: str,
        aliases: list[str],
        tz_name: str,
        reference_now_iso: str,
        context_lines: list[str],
        new_lines: list[str],
    ) -> list[dict]:
        """Extract upcoming calendar-worthy events from new WhatsApp messages using structured JSON (store=False)."""
        if not new_lines:
            return []

        alias_line = f"Aliases: {', '.join(aliases)}\n" if aliases else ""
        ctx_block = "\n".join(context_lines) if context_lines else "(none)"
        new_block = "\n".join(new_lines)

        prompt = (
            f"You are a precision calendar event extractor for a personal WhatsApp assistant in timezone {tz_name}.\n"
            f"Current local date/time: {reference_now_iso}\n"
            f"Chat: {chat_label}\n"
            f"{alias_line}\n"
            "Rules:\n"
            "1. Extract ONLY concrete, upcoming calendar-worthy events, appointments, meetings, travel, school/family plans, "
            "deliveries, or deadlines that are introduced, confirmed, or rescheduled in the [NEW] messages below.\n"
            "2. Use [CONTEXT] messages ONLY to resolve pronouns, dates, or topics referenced by [NEW] messages. "
            "NEVER extract an event that appeared only in [CONTEXT] with no new update in [NEW].\n"
            "3. Resolve Chilean Spanish & English relative dates accurately relative to each message's local timestamp and weekday "
            "(e.g., 'mañana', 'pasado mañana', 'el jueves', 'a las 7 de la tarde' = 19:00, 'almuerzo' = 13:00).\n"
            "4. Ignore past events (earlier than today), vague small talk ('juntémonos algún día'), jokes, stories about the past, "
            "and promotional/advertising spam.\n"
            "5. If a day is clear but no exact time is stated, set is_all_day=true, time_assumed=true, start_iso='YYYY-MM-DD', "
            "and end_iso to the next day 'YYYY-MM-DD'.\n"
            "6. If no qualifying upcoming events exist in [NEW], return {\"events\": []}.\n\n"
            f"[CONTEXT]\n{ctx_block}\n\n"
            f"[NEW]\n{new_block}\n"
        )

        interaction = self.client.interactions.create(
            model=model,
            store=False,
            input=prompt,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": EVENT_EXTRACTION_SCHEMA,
            },
        )
        parsed = json.loads(interaction.output_text or '{"events": []}')
        events = parsed.get("events")
        if not isinstance(events, list):
            return []
        return [e for e in events if isinstance(e, dict)]
