"""Main ai-worker loop: FIFO audio transcription (concurrency=1), orphan sweeper, and batch embeddings."""

from __future__ import annotations

import json
import logging
import os
import signal
import time
from pathlib import Path

from .config import AllowlistGate, WorkerConfig, load_custom_vocabulary
from .db import WorkerDB
from .event_digest import maybe_run_event_digest
from .gemini_client import GeminiWorkerClient

HEALTH_FILE = Path("/tmp/worker-health.json")
SWEEP_INTERVAL_SEC = 300.0
DIGEST_CHECK_INTERVAL_SEC = 60.0

logger = logging.getLogger("ai-worker")


def safe_unlink(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning("Failed to unlink %s: %s", path, exc)
        return False


def sweep_orphan_audio(audio_dir: Path, db: WorkerDB, max_age_sec: int, startup: bool = False) -> int:
    """Remove any leftover .ogg/.part files in /run/wa-audio not owned by an active job (or stale)."""
    if not audio_dir.exists():
        return 0
    active_paths = db.get_active_tmp_paths()
    now = time.time()
    removed = 0
    for entry in audio_dir.iterdir():
        if not entry.is_file():
            continue
        full = str(entry)
        try:
            age = now - entry.stat().st_mtime
        except OSError:
            continue

        # On startup sweep anything not referenced by a pending job; during runtime allow 60s grace for in-flight writes
        grace = 5.0 if startup else 60.0
        if (full not in active_paths and age > grace) or age > max_age_sec:
            if safe_unlink(entry):
                removed += 1
                logger.info("Orphan sweeper unlinked %s (age=%.0fs)", entry.name, age)
    return removed


def write_health(ok: bool, detail: str = "") -> None:
    try:
        HEALTH_FILE.write_text(
            json.dumps({"ok": ok, "detail": detail, "ts": time.time()}),
            encoding="utf-8",
        )
    except OSError:
        pass


def process_one_audio_job(
    db: WorkerDB,
    gate: AllowlistGate,
    gemini: GeminiWorkerClient,
    cfg: WorkerConfig,
) -> bool:
    job = db.claim_next_audio_job()
    if job is None:
        return False

    job_id = int(job["id"])
    msg_id = int(job["message_id"])
    chat_jid = str(job["chat_jid"])
    alt_jid = job["alt_jid"]
    tmp_path = Path(str(job["tmp_path"]))
    mime_type = str(job["mime_type"] or "audio/ogg")

    try:
        # Allowlist Gate #2 — refuse any Gemini API call for non-allowlisted chats
        if not gate.is_allowed(chat_jid, alt_jid) or not gate.transcribe_audio_enabled:
            logger.warning("Gate #2 blocked audio job %d (chat=%s); unlinking immediately", job_id, chat_jid)
            db.fail_audio_job(job_id, msg_id, "Blocked by Gate #2 allowlist", status="skipped")
            return True

        if not tmp_path.exists():
            logger.warning("Audio file %s vanished before transcription (job=%d)", tmp_path, job_id)
            db.fail_audio_job(job_id, msg_id, "Ephemeral tmpfs file missing")
            return True

        vocab = load_custom_vocabulary(cfg.config_dir)
        t0 = time.monotonic()
        res = gemini.transcribe_audio_file(
            audio_path=tmp_path,
            mime_type=mime_type,
            custom_vocabulary=vocab,
            language_codes=cfg.language_codes,
        )
        elapsed = time.monotonic() - t0
        tags_json = json.dumps(res.summary_tags, ensure_ascii=False) if res.summary_tags else None
        db.complete_audio_job(
            job_id=job_id,
            message_id=msg_id,
            transcript=res.transcript,
            language=res.language,
            summary_tags_json=tags_json,
        )
        logger.info(
            "Transcribed job=%d msg=%d chat=%s chars=%d in %.2fs",
            job_id,
            msg_id,
            chat_jid,
            len(res.transcript),
            elapsed,
        )
    except Exception as exc:
        logger.error("Transcription failed for job=%d msg=%d: %s", job_id, msg_id, exc)
        db.fail_audio_job(job_id, msg_id, str(exc))
    finally:
        # Zero-retention guarantee: ALWAYS delete the ephemeral .ogg immediately
        safe_unlink(tmp_path)

    return True


def process_embedding_batch(
    db: WorkerDB,
    gate: AllowlistGate,
    gemini: GeminiWorkerClient,
    cfg: WorkerConfig,
) -> int:
    rows = db.fetch_pending_embeddings(cfg.embed_batch_size)
    if not rows:
        return 0

    to_embed: list[tuple[int, str]] = []
    to_skip: list[int] = []

    for row in rows:
        mid = int(row["id"])
        body = (row["body"] or "").strip()
        if len(body) < 8:
            to_skip.append(mid)
            continue
        # Allowlist Gate #2 — never send non-allowlisted text to Gemini Embeddings API
        if not gate.is_allowed(row["chat_jid"], row["alt_jid"]):
            logger.warning("Gate #2 skipped embedding for non-allowlisted msg=%d", mid)
            to_skip.append(mid)
            continue
        # Cap individual message text cleanly to avoid oversized embedding requests
        to_embed.append((mid, body[:4000]))

    if to_skip:
        db.mark_embedding_status(to_skip, "skipped")

    if not to_embed:
        return len(to_skip)

    try:
        vectors = gemini.embed_documents([text for _, text in to_embed])
        db.save_embeddings([(mid, vec) for (mid, _), vec in zip(to_embed, vectors)])
        logger.info("Embedded %d message(s) with %s (%dd L2-norm)", len(to_embed), cfg.embedding_model, cfg.embedding_dim)
        return len(to_embed)
    except Exception as exc:
        logger.error("Embedding batch failed (%d rows): %s", len(to_embed), exc)
        # Leave as pending on transient errors; back off slightly in caller
        time.sleep(5.0)
        return 0


def main() -> None:
    cfg = WorkerConfig.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    running = True

    def _stop(signum, _frame):
        nonlocal running
        logger.info("Received signal %s; shutting down ai-worker", signum)
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    db = WorkerDB(cfg.db_path, cfg.schema_path, cfg.embedding_dim, cfg.embedding_model)
    gate = AllowlistGate(cfg.config_dir)
    gemini = GeminiWorkerClient(
        api_key=cfg.gemini_api_key,
        transcribe_model=cfg.transcribe_model,
        embedding_model=cfg.embedding_model,
        embedding_dim=cfg.embedding_dim,
    )

    reset_count = db.reset_stale_processing_jobs()
    if reset_count:
        logger.warning("Reset %d interrupted audio job(s) back to pending", reset_count)

    sweep_orphan_audio(cfg.audio_tmp_dir, db, cfg.orphan_max_age_sec, startup=True)
    last_sweep = time.monotonic()
    last_digest_check = 0.0

    logger.info(
        "ai-worker started (transcribe=%s, embed=%s/%dd, allowlisted=%d, event_digest=%s)",
        cfg.transcribe_model,
        cfg.embedding_model,
        cfg.embedding_dim,
        gate.allowed_count(),
        f"every {cfg.event_digest_interval_hours}h" if cfg.event_digest_enabled else "disabled",
    )

    try:
        while running:
            write_health(True, "running")
            did_audio = process_one_audio_job(db, gate, gemini, cfg)
            if not running:
                break
            embedded_count = process_embedding_batch(db, gate, gemini, cfg)

            now = time.monotonic()
            if now - last_sweep >= SWEEP_INTERVAL_SEC:
                sweep_orphan_audio(cfg.audio_tmp_dir, db, cfg.orphan_max_age_sec, startup=False)
                last_sweep = now

            if cfg.event_digest_enabled and now - last_digest_check >= DIGEST_CHECK_INTERVAL_SEC:
                try:
                    maybe_run_event_digest(db, gate, gemini, cfg)
                except Exception as exc:
                    logger.error("Event digest tick failed (non-fatal): %s", exc)
                last_digest_check = now

            if not did_audio and embedded_count == 0:
                time.sleep(cfg.poll_interval_sec)
    finally:
        write_health(False, "stopped")
        db.close()


if __name__ == "__main__":
    main()
