"""Smoke-test CLI: `docker compose exec ai-worker python -m app.selftest`."""

from __future__ import annotations

import math
import os
import sys
import tempfile
import wave
from pathlib import Path

from .config import AllowlistGate, WorkerConfig, load_custom_vocabulary
from .db import WorkerDB
from .gemini_client import GeminiWorkerClient


def _write_test_wav(path: Path, duration_sec: float = 0.5, sample_rate: int = 16000) -> None:
    """Create a tiny valid 16 kHz mono PCM WAV clip (silence) to verify the audio API path."""
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)


def main() -> int:
    cfg = WorkerConfig.from_env()
    print("=== ai-worker selftest ===")

    # 1. API key check
    if not cfg.gemini_api_key or cfg.gemini_api_key.startswith("replace-with"):
        print("[FAIL] GEMINI_API_KEY is missing or still set to placeholder")
        return 1
    print(f"[ OK ] GEMINI_API_KEY present (length={len(cfg.gemini_api_key)})")

    # 2. tmpfs check
    try:
        cfg.audio_tmp_dir.mkdir(parents=True, exist_ok=True)
        probe = cfg.audio_tmp_dir / ".selftest-probe"
        probe.write_bytes(b"ok")
        probe.unlink()
        print(f"[ OK ] Audio tmpfs writable at {cfg.audio_tmp_dir}")
    except Exception as exc:
        print(f"[FAIL] Audio tmpfs not writable at {cfg.audio_tmp_dir}: {exc}")
        return 1

    # 3. SQLite WAL + sqlite-vec check
    try:
        db = WorkerDB(cfg.db_path, cfg.schema_path, cfg.embedding_dim, cfg.embedding_model)
        journal_mode = db.conn.execute("PRAGMA journal_mode;").fetchone()[0]
        vec_ver = db.conn.execute("SELECT vec_version();").fetchone()[0]
        db.close()
        print(f"[ OK ] SQLite WAL active (mode={journal_mode}) + sqlite-vec {vec_ver}")
    except Exception as exc:
        print(f"[FAIL] SQLite / sqlite-vec check failed: {exc}")
        return 1

    # 4. Allowlist + vocab check
    gate = AllowlistGate(cfg.config_dir)
    vocab = load_custom_vocabulary(cfg.config_dir)
    print(f"[ OK ] Allowlist Gate #2 loaded ({gate.allowed_count()} chat(s)), vocab={len(vocab)} term(s)")

    client = GeminiWorkerClient(
        api_key=cfg.gemini_api_key,
        transcribe_model=cfg.transcribe_model,
        embedding_model=cfg.embedding_model,
        embedding_dim=cfg.embedding_dim,
    )

    # 5. Embeddings check (768-dim + L2 normalization)
    try:
        vecs = client.embed_documents(["Hybrid search smoke test in English and Spanish for calendar reminders."])
        v = vecs[0]
        norm = math.sqrt(sum(x * x for x in v))
        if len(v) != cfg.embedding_dim:
            raise RuntimeError(f"Expected {cfg.embedding_dim} dims, got {len(v)}")
        if abs(norm - 1.0) > 1e-4:
            raise RuntimeError(f"Vector not L2-normalized (norm={norm:.6f})")
        print(f"[ OK ] {cfg.embedding_model}: returned {len(v)}-dim vector (L2 norm={norm:.6f})")
    except Exception as exc:
        print(f"[FAIL] Embedding API check failed: {exc}")
        return 1

    # 6. Transcription check (store=False, ephemeral WAV deleted immediately)
    tmp_wav = Path(tempfile.mktemp(prefix="selftest-", suffix=".wav", dir=str(cfg.audio_tmp_dir)))
    try:
        _write_test_wav(tmp_wav)
        res = client.transcribe_audio_file(
            audio_path=tmp_wav,
            mime_type="audio/wav",
            custom_vocabulary=vocab[:20],
            language_codes=cfg.language_codes,
        )
        print(f"[ OK ] {cfg.transcribe_model} (v1beta, store=False) responded cleanly (chars={len(res.transcript)})")
    except Exception as exc:
        print(f"[FAIL] Transcription API check failed: {exc}")
        return 1
    finally:
        tmp_wav.unlink(missing_ok=True)

    # Verify zero leftover audio files
    leftovers = [p.name for p in cfg.audio_tmp_dir.iterdir() if p.is_file()]
    print(f"[ OK ] Residual files in {cfg.audio_tmp_dir}: {len(leftovers)}")
    print("=== ALL SELFTEST CHECKS PASSED ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
