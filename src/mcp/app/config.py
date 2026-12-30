"""Configuration and read-only allowlist label reader for wa-mcp."""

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
class MCPConfig:
    mcp_token: str
    gemini_api_key: str
    db_path: Path
    config_dir: Path
    embedding_model: str
    embedding_dim: int
    mcp_host: str
    mcp_port: int
    tz: str
    log_level: str

    @classmethod
    def from_env(cls) -> "MCPConfig":
        token = os.environ.get("WHATSAPP_MCP_TOKEN", "").strip()
        if not token:
            raise RuntimeError("WHATSAPP_MCP_TOKEN environment variable is required")
        return cls(
            mcp_token=token,
            gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            db_path=Path(os.environ.get("DB_PATH", "/data/db/whatsapp.db")),
            config_dir=Path(os.environ.get("CONFIG_DIR", "/app/config")),
            embedding_model=os.environ.get("EMBEDDING_MODEL", "gemini-embedding-001").strip(),
            embedding_dim=int(os.environ.get("EMBEDDING_DIM", "768")),
            mcp_host=os.environ.get("MCP_HOST", "0.0.0.0").strip(),
            mcp_port=int(os.environ.get("MCP_PORT", "8765")),
            tz=os.environ.get("TZ", "America/Santiago").strip(),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )


def load_allowlist_snapshot(config_dir: Path) -> tuple[set[str], dict[str, str], dict[str, list[str]]]:
    """Read allowlist.json (:ro) for label & alias enrichment and chat filtering."""
    path = config_dir / "allowlist.json"
    if not path.exists():
        return set(), {}, {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        allowed = {normalize_jid(j) for j in data.get("allowed_jids", [])}
        allowed.discard("")
        labels: dict[str, str] = {}
        for k, v in (data.get("labels") or {}).items():
            nk = normalize_jid(k)
            if nk and isinstance(v, str):
                labels[nk] = v
        aliases: dict[str, list[str]] = {}
        for k, v in (data.get("aliases") or {}).items():
            nk = normalize_jid(k)
            if nk and isinstance(v, list):
                cleaned = [str(item).strip() for item in v if str(item).strip()]
                if cleaned:
                    aliases[nk] = cleaned
        return allowed, labels, aliases
    except Exception as exc:
        logger.warning("Could not parse %s: %s", path, exc)
        return set(), {}, {}
