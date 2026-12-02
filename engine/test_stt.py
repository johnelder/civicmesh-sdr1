#!/usr/bin/env python3
"""
Standalone verification for CivicMesh embedded faster-whisper STT worker.
Verifies:
1. Model loading from /opt/civicmesh/models/ (CPU int8 / CUDA float16)
2. Silero VAD silence suppression (pure silence/static -> empty transcript, no hallucinations!)
3. Queue processing & SQLite status update + temporary WAV deletion
"""

import os
import sys
import tempfile
import time
import numpy as np
import soundfile as sf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from db_client import DBClient, utc_now_iso
from stt_worker import WhisperEngine, STTWorker, MODELS_DIR, QUEUE_DIR


def main():
    print("=== Testing Embedded faster-whisper STT Engine ===")
    eng = WhisperEngine(MODELS_DIR)

    with tempfile.TemporaryDirectory() as tmpd:
        # 1. Pure radio static + silence -> Silero VAD should return empty (no hallucination!)
        rng = np.random.default_rng(7)
        noise_wav = os.path.join(tmpd, "static_silence.wav")
        audio = (rng.normal(0, 0.008, 16000 * 3)).astype(np.float32)
        sf.write(noise_wav, audio, 16000, subtype="PCM_16")

        t0 = time.perf_counter()
        txt, model_used = eng.transcribe_file(
            audio_path=noise_wav,
            model_name="small.en",
            compute_device="auto",
            compute_type="int8",
            initial_prompt="Yamhill County, McMinnville, OSP, Grand Ronde, Newberg, Sheridan",
        )
        dt = time.perf_counter() - t0
        print(f"  Static/VAD test ({model_used}) in {dt:.2f}s -> transcript={txt!r}")
        assert txt == "", f"Expected empty transcript on pure noise with Silero VAD, got {txt!r}"
        print("  [PASS] Silero VAD suppressed static/dead air with zero hallucinations")

        # 2. End-to-end queue file -> SQLite update -> queue WAV cleanup
        test_db_path = os.path.join(tmpd, "test_stt.db")
        db = DBClient(test_db_path)
        worker = STTWorker(db=db, ws_url="ws://127.0.0.1:3000/ws?role=stt")
        worker.engine = eng  # reuse loaded model

        tx_id = db.insert_transcription(
            channel_id=None,
            label="TEST_OSP",
            freq_hz=154_920_000,
            started_at=utc_now_iso(),
            duration_sec=2.0,
            peak_snr_db=22.5,
            noise_floor_db=-72.0,
            filename="TEST_OSP_20261202_140000_154920000.mp3",
            status="queued",
        )
        q_wav = os.path.join(QUEUE_DIR, "TEST_OSP_20261202_140000_154920000.wav")
        q_meta = q_wav + ".json"
        sf.write(q_wav, np.zeros(16000 * 2, dtype=np.float32), 16000, subtype="PCM_16")
        with open(q_meta, "w", encoding="utf-8") as mf:
            mf.write(f'{{"id": {tx_id}}}')

        updated = worker._process_one_wav(q_wav, q_meta, tx_id)
        assert updated is not None and updated["status"] == "done", f"Unexpected DB state: {updated}"
        assert not os.path.exists(q_wav), "Queue WAV was not deleted after transcription!"
        assert not os.path.exists(q_meta), "Queue meta JSON was not deleted!"
        print(f"  [PASS] Queue WAV transcribed, deleted, and DB updated (status={updated['status']}, model={updated['model_used']})")

    print("\nALL STT TESTS PASSED!")


if __name__ == "__main__":
    main()
