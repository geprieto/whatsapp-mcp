"""Configuration, fail-closed Allowlist Gate #2, and vocabulary loader for ai-worker."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_RAW_PHONE_RE = re.compile(r"^\+?\d{6,20}$")


def normalize_jid(value: str | None) -> str:
    if not value or not isinstance(value, str):
        return ""
    s = value.strip()
    if not s:
        return ""
    if _RAW_PHONE_RE.match(s):
        return f"{s.lstrip('+')}@s.whatsapp.net"
    if "@" not in s:
        return s
    user, domain = s.split("@", 1)
    domain = domain.lower()
    if ":" in user:
        user = user.split(":", 1)[0]
    if domain == "c.us":
        return f"{user}@s.whatsapp.net"
    return f"{user}@{domain}"


@dataclass(frozen=True)
class WorkerConfig:
    gemini_api_key: str
    db_path: Path
    schema_path: Path
    config_dir: Path
    audio_tmp_dir: Path
    transcribe_model: str
    embedding_model: str
    embedding_dim: int
    language_codes: tuple[str, ...]
    poll_interval_sec: float
    embed_batch_size: int
    orphan_max_age_sec: int
    tz: str
    log_level: str

    @classmethod
    def from_env(cls) -> "WorkerConfig":
        raw_langs = os.environ.get("TRANSCRIBE_LANGUAGE_CODES", "").strip()
        langs = tuple(x.strip() for x in raw_langs.split(",") if x.strip())
        return cls(
            gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            db_path=Path(os.environ.get("DB_PATH", "/data/db/whatsapp.db")),
            schema_path=Path(os.environ.get("SCHEMA_PATH", "/app/schema.sql")),
            config_dir=Path(os.environ.get("CONFIG_DIR", "/app/config")),
            audio_tmp_dir=Path(os.environ.get("AUDIO_TMP_DIR", "/run/wa-audio")),
            transcribe_model=os.environ.get("TRANSCRIBE_MODEL", "gemini-transcribe-1").strip(),
            embedding_model=os.environ.get("EMBEDDING_MODEL", "gemini-embedding-001").strip(),
            embedding_dim=int(os.environ.get("EMBEDDING_DIM", "768")),
            language_codes=langs,
            poll_interval_sec=float(os.environ.get("WORKER_POLL_INTERVAL_SEC", "2.0")),
            embed_batch_size=max(1, int(os.environ.get("WORKER_EMBED_BATCH_SIZE", "16"))),
            orphan_max_age_sec=max(60, int(os.environ.get("WORKER_ORPHAN_MAX_AGE_SEC", "600"))),
            tz=os.environ.get("TZ", "America/Santiago").strip(),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )


class AllowlistGate:
    """Fail-closed Gate #2: verifies chat JID before any Gemini API call."""

    def __init__(self, config_dir: Path) -> None:
        self.file_path = config_dir / "allowlist.json"
        self._mtime_ns: int = -1
        self._allowed: set[str] = set()
        self._labels: dict[str, str] = {}
        self._transcribe_audio: bool = True
        self._loaded_ok: bool = False
        self.reload_if_changed()

    def reload_if_changed(self) -> None:
        try:
            st = self.file_path.stat()
        except FileNotFoundError:
            if self._loaded_ok or self._mtime_ns != 0:
                logger.warning("Allowlist %s missing — Gate #2 FAIL-CLOSED", self.file_path)
            self._mtime_ns = 0
            self._allowed = set()
            self._labels = {}
            self._loaded_ok = False
            return

        if st.st_mtime_ns == self._mtime_ns:
            return

        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("allowed_jids"), list):
                raise ValueError("allowlist.json must contain an 'allowed_jids' list")
            allowed = {normalize_jid(j) for j in data["allowed_jids"]}
            allowed.discard("")
            labels = {}
            if isinstance(data.get("labels"), dict):
                for k, v in data["labels"].items():
                    nk = normalize_jid(k)
                    if nk and isinstance(v, str):
                        labels[nk] = v
            self._allowed = allowed
            self._labels = labels
            self._transcribe_audio = data.get("transcribe_audio", True) is not False
            self._mtime_ns = st.st_mtime_ns
            self._loaded_ok = True
            logger.info("Gate #2 loaded allowlist (%d chats, audio=%s)", len(allowed), self._transcribe_audio)
        except Exception as exc:
            logger.error("Gate #2 failed to parse %s (%s) — FAIL-CLOSED", self.file_path, exc)
            self._allowed = set()
            self._labels = {}
            self._loaded_ok = False
            self._mtime_ns = st.st_mtime_ns

    def is_allowed(self, chat_jid: str | None, alt_jid: str | None = None) -> bool:
        self.reload_if_changed()
        if not self._loaded_ok or not self._allowed:
            return False
        for candidate in (chat_jid, alt_jid):
            norm = normalize_jid(candidate)
            if norm and norm in self._allowed:
                return True
        return False

    @property
    def transcribe_audio_enabled(self) -> bool:
        self.reload_if_changed()
        return self._loaded_ok and self._transcribe_audio

    def allowed_count(self) -> int:
        self.reload_if_changed()
        return len(self._allowed)


def load_custom_vocabulary(config_dir: Path, max_terms: int = 1000) -> list[str]:
    """Load up to 1,000 deduplicated custom vocabulary terms from vocab.txt."""
    vocab_path = config_dir / "vocab.txt"
    if not vocab_path.exists():
        return []
    terms: list[str] = []
    seen: set[str] = set()
    try:
        for line in vocab_path.read_text(encoding="utf-8").splitlines():
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            key = clean.lower()
            if key not in seen:
                seen.add(key)
                terms.append(clean)
                if len(terms) >= max_terms:
                    break
    except Exception as exc:
        logger.warning("Could not read %s: %s", vocab_path, exc)
    return terms
