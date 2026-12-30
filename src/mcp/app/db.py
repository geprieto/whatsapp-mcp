"""Strictly read-only SQLite WAL + FTS5 + sqlite-vec query engine for wa-mcp."""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import struct
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

import sqlite_vec
from google import genai
from google.genai import types

from .config import MCPConfig, load_allowlist_snapshot, normalize_jid

logger = logging.getLogger(__name__)

_FTS_TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)


def fold_text(value: str | None) -> str:
    """Lowercase and strip Spanish/Unicode diacritics for accent-insensitive alias matching."""
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower().strip()


def l2_normalize(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in values))
    if norm <= 0.0:
        raise ValueError("Cannot L2-normalize zero vector")
    return [float(x) / norm for x in values]


def serialize_f32(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def build_safe_fts_query(raw_query: str) -> str:
    """Convert arbitrary user text into a safe FTS5 query (accent-folded by unicode61 remove_diacritics 2)."""
    tokens = _FTS_TOKEN_RE.findall(raw_query.strip())
    if not tokens:
        return ""
    # Prefix-match terms >= 3 chars so Spanish/English stems match cleanly
    parts = [f'"{tok}"*' if len(tok) >= 3 else f'"{tok}"' for tok in tokens[:16]]
    return " AND ".join(parts)


def build_relaxed_fts_query(raw_query: str) -> str:
    """Fallback OR query when strict AND returns too few hits."""
    tokens = _FTS_TOKEN_RE.findall(raw_query.strip())
    if not tokens:
        return ""
    parts = [f'"{tok}"*' if len(tok) >= 3 else f'"{tok}"' for tok in tokens[:16]]
    return " OR ".join(parts)


def parse_iso_to_epoch(date_str: str | None, tz: ZoneInfo, end_of_day: bool = False) -> int | None:
    if not date_str or not date_str.strip():
        return None
    s = date_str.strip()
    # Date-only YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=tz)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59)
        return int(dt.timestamp())
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return int(dt.timestamp())


class ReadOnlyWhatsAppStore:
    """Enforces ?mode=ro + PRAGMA query_only=ON on every connection."""

    def __init__(self, cfg: MCPConfig) -> None:
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.tz)
        self._genai_client: genai.Client | None = None
        if cfg.gemini_api_key and not cfg.gemini_api_key.startswith("replace-with"):
            self._genai_client = genai.Client(
                api_key=cfg.gemini_api_key,
                http_options={"timeout": 15_000},
            )

    @contextmanager
    def _connect_ro(self) -> Iterator[sqlite3.Connection]:
        if not self.cfg.db_path.exists():
            raise FileNotFoundError(f"WhatsApp database not initialized yet at {self.cfg.db_path}")
        uri = f"file:{self.cfg.db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            try:
                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                conn.enable_load_extension(False)
            except Exception as exc:
                logger.warning("sqlite-vec extension unavailable in RO connection: %s", exc)
            yield conn
        finally:
            conn.close()

    def _fmt_ts(self, epoch_sec: int | None) -> str | None:
        if not epoch_sec:
            return None
        return datetime.fromtimestamp(int(epoch_sec), tz=self.tz).isoformat(timespec="seconds")

    def _format_row(self, row: sqlite3.Row, labels: dict[str, str], chat_names: dict[str, str]) -> dict[str, Any]:
        chat_jid = str(row["chat_jid"])
        media_meta = None
        if row["media_meta_json"]:
            try:
                media_meta = json.loads(row["media_meta_json"])
            except Exception:
                media_meta = None
        summary_tags = None
        if row["summary_tags"]:
            try:
                summary_tags = json.loads(row["summary_tags"])
            except Exception:
                summary_tags = None
        return {
            "id": int(row["id"]),
            "wa_msg_id": row["wa_msg_id"],
            "chat_jid": chat_jid,
            "chat_label": labels.get(chat_jid) or chat_names.get(chat_jid) or chat_jid,
            "sender_jid": row["sender_jid"],
            "sender_name": row["sender_name"] or ("Me" if row["from_me"] else row["sender_jid"] or "Unknown"),
            "from_me": bool(row["from_me"]),
            "timestamp_local": self._fmt_ts(row["timestamp_utc"]),
            "timestamp_utc": int(row["timestamp_utc"]),
            "msg_type": row["msg_type"],
            "body": row["body"],
            "transcript_status": row["transcript_status"],
            "transcript_lang": row["transcript_lang"],
            "summary_tags": summary_tags,
            "media_meta": media_meta,
            "reply_to_wa_msg_id": row["reply_to_wa_msg_id"],
            "source": row["source"],
        }

    def _embed_query(self, query: str) -> list[float] | None:
        if self._genai_client is None:
            return None
        try:
            response = self._genai_client.models.embed_content(
                model=self.cfg.embedding_model,
                contents=query[:2000],
                config=types.EmbedContentConfig(
                    task_type="RETRIEVAL_QUERY",
                    output_dimensionality=self.cfg.embedding_dim,
                ),
            )
            embs = response.embeddings or []
            if not embs:
                return None
            # Mandatory L2 normalization for gemini-embedding-001 at 768 dims
            return l2_normalize(list(embs[0].values))
        except Exception as exc:
            logger.warning("Query embedding failed (falling back to FTS5-only): %s", exc)
            return None

    def _load_chat_names(self, conn: sqlite3.Connection) -> dict[str, str]:
        rows = conn.execute("SELECT jid, display_name FROM chat_directory WHERE display_name IS NOT NULL").fetchall()
        return {str(r["jid"]): str(r["display_name"]) for r in rows}

    def list_chats(self, search: str = "", allowlisted_only: bool = True, limit: int = 50) -> dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        allowed_set, labels, aliases_map = load_allowlist_snapshot(self.cfg.config_dir)
        needle = fold_text(search)

        with self._connect_ro() as conn:
            rows = conn.execute(
                """
                SELECT
                    d.jid,
                    d.alt_jid,
                    d.display_name,
                    d.chat_type,
                    d.last_seen_at,
                    COUNT(m.id) AS message_count,
                    MAX(m.timestamp_utc) AS last_message_utc
                FROM chat_directory d
                LEFT JOIN messages m ON m.chat_jid = d.jid
                WHERE NOT (d.jid LIKE '%@lid' AND EXISTS (SELECT 1 FROM lid_map l WHERE l.lid_jid = d.jid))
                GROUP BY d.jid
                ORDER BY COALESCE(MAX(m.timestamp_utc), d.last_seen_at) DESC
                """
            ).fetchall()

        results: list[dict[str, Any]] = []
        seen_jids: set[str] = set()
        for r in rows:
            jid = str(r["jid"])
            alt = r["alt_jid"]
            is_allowed = jid in allowed_set or (alt is not None and str(alt) in allowed_set)
            if allowlisted_only and not is_allowed:
                continue
            label = labels.get(jid) or (labels.get(str(alt)) if alt else None)
            chat_aliases = aliases_map.get(jid) or (aliases_map.get(str(alt)) if alt else None) or []
            display_name = r["display_name"]
            if needle:
                haystack = fold_text(
                    " ".join(filter(None, [jid, str(alt or ""), str(label or ""), str(display_name or ""), *chat_aliases]))
                )
                if needle not in haystack:
                    continue
            seen_jids.add(jid)
            results.append(
                {
                    "chat_jid": jid,
                    "alt_jid": alt,
                    "label": label,
                    "aliases": chat_aliases,
                    "display_name": display_name,
                    "chat_type": r["chat_type"],
                    "allowlisted": is_allowed,
                    "message_count": int(r["message_count"]),
                    "last_message_local": self._fmt_ts(r["last_message_utc"] or r["last_seen_at"]),
                }
            )
            if len(results) >= limit:
                break

        # Include allowlisted chats not yet seen in chat_directory
        if len(results) < limit:
            for jid in sorted(allowed_set):
                if jid in seen_jids:
                    continue
                label = labels.get(jid)
                chat_aliases = aliases_map.get(jid) or []
                if needle and needle not in fold_text(" ".join([jid, label or "", *chat_aliases])):
                    continue
                results.append(
                    {
                        "chat_jid": jid,
                        "alt_jid": None,
                        "label": label,
                        "aliases": chat_aliases,
                        "display_name": None,
                        "chat_type": "group" if jid.endswith("@g.us") else "dm",
                        "allowlisted": True,
                        "message_count": 0,
                        "last_message_local": None,
                    }
                )
                if len(results) >= limit:
                    break

        return {
            "timezone": self.cfg.tz,
            "allowlisted_total": len(allowed_set),
            "returned": len(results),
            "chats": results,
        }

    def hybrid_search(
        self,
        query: str,
        chat_jid: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        msg_type: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        clean_query = query.strip()
        if not clean_query:
            return {"error": "query must not be empty", "results": []}

        limit = max(1, min(int(limit), 50))
        norm_chat = normalize_jid(chat_jid) if chat_jid else None
        ts_from = parse_iso_to_epoch(date_from, self.tz, end_of_day=False)
        ts_to = parse_iso_to_epoch(date_to, self.tz, end_of_day=True)
        _, labels, _ = load_allowlist_snapshot(self.cfg.config_dir)

        filter_clauses: list[str] = []
        filter_params: list[Any] = []
        if norm_chat:
            filter_clauses.append("m.chat_jid = ?")
            filter_params.append(norm_chat)
        if ts_from is not None:
            filter_clauses.append("m.timestamp_utc >= ?")
            filter_params.append(ts_from)
        if ts_to is not None:
            filter_clauses.append("m.timestamp_utc <= ?")
            filter_params.append(ts_to)
        if msg_type:
            filter_clauses.append("m.msg_type = ?")
            filter_params.append(msg_type.strip().lower())

        where_extra = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""

        fts_ranks: dict[int, int] = {}
        vec_ranks: dict[int, int] = {}
        vec_distances: dict[int, float] = {}
        search_mode = "hybrid_rrf"

        # Compute query embedding BEFORE holding any SQLite lock
        query_vec = self._embed_query(clean_query)
        if query_vec is None:
            search_mode = "fts5_only_fallback"

        with self._connect_ro() as conn:
            chat_names = self._load_chat_names(conn)

            # 1. FTS5 BM25 retrieval
            fts_expr = build_safe_fts_query(clean_query)
            candidate_k = max(limit * 4, 40)
            fts_rows: list[sqlite3.Row] = []
            if fts_expr:
                sql_fts = f"""
                    SELECT m.id, bm25(messages_fts) AS rank_score
                    FROM messages_fts
                    JOIN messages m ON m.id = messages_fts.rowid
                    WHERE messages_fts MATCH ? {where_extra}
                    ORDER BY bm25(messages_fts) ASC
                    LIMIT ?
                """
                fts_rows = conn.execute(sql_fts, [fts_expr, *filter_params, candidate_k]).fetchall()
                if len(fts_rows) < min(limit, 5):
                    relaxed_expr = build_relaxed_fts_query(clean_query)
                    if relaxed_expr and relaxed_expr != fts_expr:
                        extra_rows = conn.execute(
                            sql_fts, [relaxed_expr, *filter_params, candidate_k]
                        ).fetchall()
                        seen = {int(r["id"]) for r in fts_rows}
                        for r in extra_rows:
                            if int(r["id"]) not in seen:
                                fts_rows.append(r)
                                seen.add(int(r["id"]))

            for idx, r in enumerate(fts_rows, start=1):
                fts_ranks[int(r["id"])] = idx

            # 2. sqlite-vec cosine KNN retrieval
            if query_vec is not None:
                try:
                    has_vec = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vec_messages'"
                    ).fetchone()
                    if has_vec:
                        vec_k = max(limit * 6, 80)
                        vec_raw = conn.execute(
                            """
                            SELECT message_id, distance
                            FROM vec_messages
                            WHERE embedding MATCH ? AND k = ?
                            ORDER BY distance ASC
                            """,
                            (serialize_f32(query_vec), vec_k),
                        ).fetchall()

                        if vec_raw:
                            raw_ids = [int(r["message_id"]) for r in vec_raw]
                            dist_map = {int(r["message_id"]): float(r["distance"]) for r in vec_raw}
                            placeholders = ",".join("?" for _ in raw_ids)
                            allowed_ids = {
                                int(r["id"])
                                for r in conn.execute(
                                    f"SELECT m.id FROM messages m WHERE m.id IN ({placeholders}) {where_extra}",
                                    [*raw_ids, *filter_params],
                                ).fetchall()
                            }
                            rank_idx = 0
                            for mid in raw_ids:
                                if mid in allowed_ids:
                                    rank_idx += 1
                                    vec_ranks[mid] = rank_idx
                                    vec_distances[mid] = dist_map[mid]
                    else:
                        search_mode = "fts5_only_no_vec_table"
                except Exception as exc:
                    logger.warning("Vector search failed (falling back to FTS5-only): %s", exc)
                    search_mode = "fts5_only_fallback"

            # 3. Reciprocal Rank Fusion (k = 60)
            rrf_k = 60.0
            all_ids = set(fts_ranks.keys()) | set(vec_ranks.keys())
            scored: list[tuple[float, int]] = []
            for mid in all_ids:
                score = 0.0
                if mid in fts_ranks:
                    score += 1.0 / (rrf_k + fts_ranks[mid])
                if mid in vec_ranks:
                    score += 1.0 / (rrf_k + vec_ranks[mid])
                scored.append((score, mid))

            scored.sort(key=lambda x: (-x[0], -x[1]))
            top_scored = scored[:limit]

            if not top_scored:
                return {
                    "query": clean_query,
                    "search_mode": search_mode,
                    "timezone": self.cfg.tz,
                    "returned": 0,
                    "results": [],
                }

            top_ids = [mid for _, mid in top_scored]
            placeholders = ",".join("?" for _ in top_ids)
            msg_rows = {
                int(r["id"]): r
                for r in conn.execute(f"SELECT * FROM messages WHERE id IN ({placeholders})", top_ids).fetchall()
            }

        results = []
        for score, mid in top_scored:
            row = msg_rows.get(mid)
            if row is None:
                continue
            item = self._format_row(row, labels, chat_names)
            item["rrf_score"] = round(score, 6)
            item["fts_rank"] = fts_ranks.get(mid)
            item["vec_rank"] = vec_ranks.get(mid)
            if mid in vec_distances:
                item["cosine_similarity"] = round(1.0 - vec_distances[mid], 4)
            results.append(item)

        return {
            "query": clean_query,
            "search_mode": search_mode,
            "timezone": self.cfg.tz,
            "returned": len(results),
            "results": results,
        }

    def get_chat_history(
        self,
        chat_jid: str,
        around_message_id: int | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        norm_chat = normalize_jid(chat_jid)
        if not norm_chat:
            return {"error": "chat_jid is required", "messages": []}

        limit = max(1, min(int(limit), 100))
        _, labels, _ = load_allowlist_snapshot(self.cfg.config_dir)

        with self._connect_ro() as conn:
            chat_names = self._load_chat_names(conn)

            if around_message_id is not None:
                anchor = conn.execute(
                    "SELECT id, timestamp_utc, chat_jid FROM messages WHERE id = ?",
                    (int(around_message_id),),
                ).fetchone()
                if anchor is None:
                    return {"error": f"Message {around_message_id} not found", "messages": []}
                norm_chat = str(anchor["chat_jid"])
                anchor_ts = int(anchor["timestamp_utc"])
                anchor_id = int(anchor["id"])
                half = max(1, limit // 2)

                before_rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE chat_jid = ? AND (timestamp_utc < ? OR (timestamp_utc = ? AND id <= ?))
                    ORDER BY timestamp_utc DESC, id DESC
                    LIMIT ?
                    """,
                    (norm_chat, anchor_ts, anchor_ts, anchor_id, half + 1),
                ).fetchall()
                after_rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE chat_jid = ? AND (timestamp_utc > ? OR (timestamp_utc = ? AND id > ?))
                    ORDER BY timestamp_utc ASC, id ASC
                    LIMIT ?
                    """,
                    (norm_chat, anchor_ts, anchor_ts, anchor_id, half),
                ).fetchall()
                rows = list(reversed(before_rows)) + list(after_rows)
            else:
                clauses = ["chat_jid = ?"]
                params: list[Any] = [norm_chat]
                ts_from = parse_iso_to_epoch(date_from, self.tz, end_of_day=False)
                ts_to = parse_iso_to_epoch(date_to, self.tz, end_of_day=True)
                if before_id is not None:
                    clauses.append("id < ?")
                    params.append(int(before_id))
                if after_id is not None:
                    clauses.append("id > ?")
                    params.append(int(after_id))
                if ts_from is not None:
                    clauses.append("timestamp_utc >= ?")
                    params.append(ts_from)
                if ts_to is not None:
                    clauses.append("timestamp_utc <= ?")
                    params.append(ts_to)

                where_sql = " AND ".join(clauses)
                if after_id is not None or (ts_from is not None and before_id is None):
                    rows = conn.execute(
                        f"SELECT * FROM messages WHERE {where_sql} ORDER BY timestamp_utc ASC, id ASC LIMIT ?",
                        [*params, limit],
                    ).fetchall()
                else:
                    desc_rows = conn.execute(
                        f"SELECT * FROM messages WHERE {where_sql} ORDER BY timestamp_utc DESC, id DESC LIMIT ?",
                        [*params, limit],
                    ).fetchall()
                    rows = list(reversed(desc_rows))

        return {
            "chat_jid": norm_chat,
            "chat_label": labels.get(norm_chat) or chat_names.get(norm_chat) or norm_chat,
            "timezone": self.cfg.tz,
            "returned": len(rows),
            "messages": [self._format_row(r, labels, chat_names) for r in rows],
        }

    def get_message(self, message_id: int) -> dict[str, Any]:
        _, labels, _ = load_allowlist_snapshot(self.cfg.config_dir)
        with self._connect_ro() as conn:
            chat_names = self._load_chat_names(conn)
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (int(message_id),)).fetchone()
            if row is None:
                return {"error": f"Message {message_id} not found"}
            return self._format_row(row, labels, chat_names)

    def list_detected_events(self, status: str | None = None, limit: int = 20) -> dict[str, Any]:
        limit = max(1, min(int(limit), 100))
        with self._connect_ro() as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='detected_events'"
            ).fetchone()
            if not has_table:
                return {"timezone": self.cfg.tz, "returned": 0, "events": []}
            if status:
                rows = conn.execute(
                    "SELECT * FROM detected_events WHERE status = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (status.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM detected_events ORDER BY created_at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()

        events = []
        for r in rows:
            try:
                mids = json.loads(r["source_message_ids_json"] or "[]")
            except Exception:
                mids = []
            events.append(
                {
                    "id": int(r["id"]),
                    "chat_jid": r["chat_jid"],
                    "chat_label": r["chat_label"],
                    "title": r["title"],
                    "start_iso": r["start_iso"],
                    "end_iso": r["end_iso"],
                    "is_all_day": bool(r["is_all_day"]),
                    "time_assumed": bool(r["time_assumed"]),
                    "location": r["location"],
                    "description": r["description"],
                    "source_quote": r["source_quote"],
                    "source_message_ids": mids,
                    "confidence": r["confidence"],
                    "status": r["status"],
                    "created_local": self._fmt_ts(r["created_at"]),
                    "emailed_local": self._fmt_ts(r["emailed_at"]),
                }
            )
        return {"timezone": self.cfg.tz, "returned": len(events), "events": events}

    def get_stats(self) -> dict[str, Any]:
        allowed_set, _, _ = load_allowlist_snapshot(self.cfg.config_dir)
        with self._connect_ro() as conn:
            query_only = int(conn.execute("PRAGMA query_only;").fetchone()[0])
            total_messages = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            by_type = {
                str(r["msg_type"]): int(r["c"])
                for r in conn.execute("SELECT msg_type, COUNT(*) AS c FROM messages GROUP BY msg_type").fetchall()
            }
            by_embed = {
                str(r["embedding_status"]): int(r["c"])
                for r in conn.execute(
                    "SELECT embedding_status, COUNT(*) AS c FROM messages GROUP BY embedding_status"
                ).fetchall()
            }
            pending_audio = int(
                conn.execute("SELECT COUNT(*) FROM audio_jobs WHERE status IN ('pending', 'processing')").fetchone()[0]
            )
            directory_count = int(conn.execute("SELECT COUNT(*) FROM chat_directory").fetchone()[0])
            latest_ts = conn.execute("SELECT MAX(timestamp_utc) FROM messages").fetchone()[0]
            meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM meta").fetchall()
            }
            vec_ver = None
            try:
                vec_ver = conn.execute("SELECT vec_version()").fetchone()[0]
            except Exception:
                pass

        return {
            "read_only_enforced": query_only == 1,
            "timezone": self.cfg.tz,
            "allowlisted_chats": len(allowed_set),
            "directory_chats": directory_count,
            "total_messages": total_messages,
            "messages_by_type": by_type,
            "embeddings_by_status": by_embed,
            "pending_audio_jobs": pending_audio,
            "latest_message_local": self._fmt_ts(latest_ts),
            "sqlite_vec_version": vec_ver,
            "semantic_search_enabled": self._genai_client is not None,
            "meta": meta,
        }

    def check_health(self) -> dict[str, Any]:
        if not self.cfg.db_path.exists():
            return {"ok": True, "db_ready": False, "detail": "Waiting for wa-bridge to initialize DB"}
        with self._connect_ro() as conn:
            qo = int(conn.execute("PRAGMA query_only;").fetchone()[0])
            return {"ok": qo == 1, "db_ready": True, "query_only": qo}
