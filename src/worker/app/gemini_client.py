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
