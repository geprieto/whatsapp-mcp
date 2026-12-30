"""SQLite WAL + sqlite-vec helpers for ai-worker."""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import struct
import time
from pathlib import Path
from typing import Iterable

import sqlite_vec

logger = logging.getLogger(__name__)


def l2_normalize(values: Iterable[float]) -> list[float]:
    """L2-normalize a vector (mandatory for gemini-embedding-001 at 768 dims)."""
    vec = [float(x) for x in values]
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 0.0:
        raise ValueError("Cannot L2-normalize zero vector")
    return [x / norm for x in vec]


def serialize_f32(vec: list[float]) -> bytes:
    """Pack float32 little-endian bytes for sqlite-vec."""
    return struct.pack(f"<{len(vec)}f", *vec)


def enforce_db_permissions(db_path: Path) -> None:
    """Keep .db and .db-wal group read-only (0640) and .db-shm group rw (0660) for WAL readers."""
    targets = [
        (db_path, 0o640),
        (Path(f"{db_path}-wal"), 0o640),
        (Path(f"{db_path}-shm"), 0o660),
    ]
    for p, mode in targets:
        try:
            if p.exists():
                os.chmod(p, mode)
        except OSError:
            pass


class WorkerDB:
    def __init__(self, db_path: Path, schema_path: Path, embedding_dim: int, embedding_model: str) -> None:
        self.db_path = db_path
        self.schema_path = schema_path
        self.embedding_dim = embedding_dim
        self.embedding_model = embedding_model

        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")

        self.conn.enable_load_extension(True)
        sqlite_vec.load(self.conn)
        self.conn.enable_load_extension(False)

        self._init_schema()
        enforce_db_permissions(self.db_path)

    def _init_schema(self) -> None:
        if self.schema_path.exists():
            self.conn.executescript(self.schema_path.read_text(encoding="utf-8"))
        self.conn.execute(
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS vec_messages USING vec0(
                message_id INTEGER PRIMARY KEY,
                embedding float[{self.embedding_dim}] distance_metric=cosine
            );
            """
        )
        now = int(time.time())
        self.conn.execute(
            """
            INSERT INTO meta (key, value, updated_at) VALUES ('embedding_model', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (self.embedding_model, now),
        )
        self.conn.execute(
            """
            INSERT INTO meta (key, value, updated_at) VALUES ('embedding_dim', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (str(self.embedding_dim), now),
        )

    def close(self) -> None:
        self.conn.close()

    def reset_stale_processing_jobs(self) -> int:
        now = int(time.time())
        cur = self.conn.execute(
            """
            UPDATE audio_jobs
            SET status = 'pending', updated_at = ?
            WHERE status = 'processing'
            """,
            (now,),
        )
        return cur.rowcount

    def get_active_tmp_paths(self) -> set[str]:
        rows = self.conn.execute(
            "SELECT tmp_path FROM audio_jobs WHERE status IN ('pending', 'processing')"
        ).fetchall()
        return {str(r["tmp_path"]) for r in rows}

    def claim_next_audio_job(self) -> sqlite3.Row | None:
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            row = self.conn.execute(
                """
                SELECT j.*, d.alt_jid
                FROM audio_jobs j
                LEFT JOIN chat_directory d ON d.jid = j.chat_jid
                WHERE j.status = 'pending'
                ORDER BY j.created_at ASC, j.id ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                self.conn.execute("COMMIT;")
                return None
            self.conn.execute(
                """
                UPDATE audio_jobs
                SET status = 'processing', attempts = attempts + 1, updated_at = ?
                WHERE id = ?
                """,
                (now, row["id"]),
            )
            self.conn.execute(
                """
                UPDATE messages
                SET transcript_status = 'processing', updated_at = ?
                WHERE id = ?
                """,
                (now, row["message_id"]),
            )
            self.conn.execute("COMMIT;")
            return row
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise

    def complete_audio_job(
        self,
        job_id: int,
        message_id: int,
        transcript: str,
        language: str | None = None,
        summary_tags_json: str | None = None,
    ) -> None:
        now = int(time.time())
        clean = transcript.strip()
        embed_status = "pending" if len(clean) >= 8 else "skipped"
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            self.conn.execute(
                """
                UPDATE messages
                SET body = ?,
                    transcript_status = 'done',
                    transcript_lang = COALESCE(?, transcript_lang),
                    summary_tags = COALESCE(?, summary_tags),
                    embedding_status = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (clean, language, summary_tags_json, embed_status, now, message_id),
            )
            self.conn.execute(
                """
                UPDATE audio_jobs
                SET status = 'done', last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now, job_id),
            )
            self.conn.execute("COMMIT;")
            enforce_db_permissions(self.db_path)
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise

    def fail_audio_job(self, job_id: int, message_id: int, error: str, status: str = "failed") -> None:
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            self.conn.execute(
                """
                UPDATE messages
                SET transcript_status = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, now, message_id),
            )
            self.conn.execute(
                """
                UPDATE audio_jobs
                SET status = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, error[:1000], now, job_id),
            )
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise

    def fetch_pending_embeddings(self, limit: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT m.id, m.chat_jid, d.alt_jid, m.body
            FROM messages m
            LEFT JOIN chat_directory d ON d.jid = m.chat_jid
            WHERE m.embedding_status = 'pending'
            ORDER BY m.id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    def save_embeddings(self, items: list[tuple[int, list[float]]]) -> None:
        if not items:
            return
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            for msg_id, vec in items:
                blob = serialize_f32(vec)
                self.conn.execute("DELETE FROM vec_messages WHERE message_id = ?", (msg_id,))
                self.conn.execute(
                    "INSERT INTO vec_messages (message_id, embedding) VALUES (?, ?)",
                    (msg_id, blob),
                )
                self.conn.execute(
                    """
                    UPDATE messages
                    SET embedding_status = 'done',
                        embedding_model = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (self.embedding_model, now, msg_id),
                )
            self.conn.execute("COMMIT;")
            enforce_db_permissions(self.db_path)
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise

    def mark_embedding_status(self, message_ids: list[int], status: str) -> None:
        if not message_ids:
            return
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            self.conn.executemany(
                "UPDATE messages SET embedding_status = ?, updated_at = ? WHERE id = ?",
                [(status, now, mid) for mid in message_ids],
            )
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise

    # --- Event digest helpers ---

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        now = int(time.time())
        self.conn.execute(
            """
            INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(value), now),
        )

    def get_max_message_id(self) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()
        return int(row["m"]) if row is not None else 0

    def get_oldest_pending_audio_message_id(self) -> int | None:
        row = self.conn.execute(
            "SELECT MIN(message_id) AS m FROM audio_jobs WHERE status IN ('pending', 'processing')"
        ).fetchone()
        if row is None or row["m"] is None:
            return None
        return int(row["m"])

    def fetch_messages_for_event_scan(
        self,
        *,
        after_msg_id: int | None = None,
        up_to_msg_id: int | None = None,
        since_ts: int | None = None,
    ) -> list[sqlite3.Row]:
        clauses = ["length(trim(m.body)) > 0", "m.msg_type NOT IN ('reaction', 'sticker', 'system')"]
        params: list = []
        if after_msg_id is not None:
            clauses.append("m.id > ?")
            params.append(int(after_msg_id))
        if up_to_msg_id is not None:
            clauses.append("m.id <= ?")
            params.append(int(up_to_msg_id))
        if since_ts is not None:
            clauses.append("m.timestamp_utc >= ?")
            params.append(int(since_ts))
        where_sql = " AND ".join(clauses)
        return self.conn.execute(
            f"""
            SELECT m.id, m.chat_jid, d.alt_jid, d.display_name AS chat_display_name,
                   m.sender_name, m.from_me, m.timestamp_utc, m.msg_type, m.body
            FROM messages m
            LEFT JOIN chat_directory d ON d.jid = m.chat_jid
            WHERE {where_sql}
            ORDER BY m.chat_jid ASC, m.timestamp_utc ASC, m.id ASC
            """,
            params,
        ).fetchall()

    def fetch_chat_context_before(self, chat_jid: str, before_msg_id: int, limit: int = 6) -> list[sqlite3.Row]:
        rows = self.conn.execute(
            """
            SELECT id, sender_name, from_me, timestamp_utc, msg_type, body
            FROM messages
            WHERE chat_jid = ? AND id < ? AND length(trim(body)) > 0
              AND msg_type NOT IN ('reaction', 'sticker', 'system')
            ORDER BY timestamp_utc DESC, id DESC
            LIMIT ?
            """,
            (chat_jid, int(before_msg_id), int(limit)),
        ).fetchall()
        return list(reversed(rows))

    def insert_detected_event(
        self,
        *,
        fingerprint: str,
        chat_jid: str,
        chat_label: str | None,
        title: str,
        start_iso: str,
        end_iso: str,
        is_all_day: bool,
        time_assumed: bool,
        location: str | None,
        description: str,
        source_quote: str,
        source_message_ids_json: str,
        confidence: str,
        status: str = "pending_email",
    ) -> int | None:
        now = int(time.time())
        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO detected_events (
                fingerprint, chat_jid, chat_label, title, start_iso, end_iso,
                is_all_day, time_assumed, location, description, source_quote,
                source_message_ids_json, confidence, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fingerprint,
                chat_jid,
                chat_label,
                title,
                start_iso,
                end_iso,
                1 if is_all_day else 0,
                1 if time_assumed else 0,
                location,
                description,
                source_quote,
                source_message_ids_json,
                confidence,
                status,
                now,
            ),
        )
        enforce_db_permissions(self.db_path)
        if cur.rowcount == 0:
            return None
        return int(cur.lastrowid)

    def fetch_pending_email_events(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT * FROM detected_events
            WHERE status = 'pending_email'
            ORDER BY start_iso ASC, id ASC
            """
        ).fetchall()

    def mark_events_emailed(self, event_ids: list[int]) -> None:
        if not event_ids:
            return
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            self.conn.executemany(
                "UPDATE detected_events SET status = 'emailed', emailed_at = ? WHERE id = ?",
                [(now, int(eid)) for eid in event_ids],
            )
            self.conn.execute("COMMIT;")
            enforce_db_permissions(self.db_path)
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
