#!/usr/bin/env python3
"""
CivicMesh Embedded Whisper STT Worker.

Runs in its own low-priority OS process separate from dsp_worker.py so CPU
transcription spikes never cause SDR USB buffer overflows.

Features:
- Embedded faster-whisper (CPU int8 / CUDA float16) with Silero VAD (vad_filter=True)
- Optional remote Whisper HTTP endpoint fallback (configured via SQLite settings)
- Local dispatch vocabulary initial_prompt conditioning
- Automatic queue watching (/opt/civicmesh/data/queue/*.wav) + retranscribe support
- Deletes temporary queue WAV after transcription, updates SQLite, and pushes WS events
"""

import argparse
import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.request
from typing import Any, Dict, Optional, Tuple

import numpy as np
import soundfile as sf
from faster_whisper import WhisperModel

try:
    import ctranslate2
except ImportError:
    ctranslate2 = None

try:
    import websockets
except ImportError:
    websockets = None

from db_client import DBClient, utc_now_iso

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE_DIR = os.path.join(APP_ROOT, "data", "queue")
RECORDINGS_DIR = os.path.join(APP_ROOT, "data", "recordings")
MODELS_DIR = os.path.join(APP_ROOT, "models")

os.makedirs(QUEUE_DIR, exist_ok=True)
os.makedirs(RECORDINGS_DIR, exist_ok=True)
os.makedirs(MODELS_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [STT] %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("civicmesh.stt")

# Common Whisper hallucinations on radio static/dead air
HALLUCINATION_EXACT = {
    "thank you.",
    "thanks for watching.",
    "thank you for watching.",
    "you",
    "bye.",
    "bye",
    "...",
    ".",
}


def load_audio_16k(audio_path: str) -> np.ndarray:
    """Load WAV or MP3 as 16 kHz mono float32 array without relying on PyAV."""
    if audio_path.lower().endswith(".wav"):
        data, sr = sf.read(audio_path, dtype="float32", always_2d=False)
        if data.ndim > 1:
            data = np.mean(data, axis=1, dtype=np.float32)
        if sr == 16000:
            return np.ascontiguousarray(data, dtype=np.float32)
    # Use ffmpeg for MP3 or non-16kHz audio
    proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            audio_path,
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "-ac",
            "1",
            "-ar",
            "16000",
            "pipe:1",
        ],
        capture_output=True,
        timeout=30,
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def build_effective_prompt(system_prompt: str, channel_prompt: str) -> str:
    """Combine the global system Whisper prompt with an optional per-channel prompt."""
    sys_p = (system_prompt or "").strip()
    ch_p = (channel_prompt or "").strip()
    if sys_p and ch_p:
        sep = " " if sys_p[-1] in ".,;:!?\n" else ", "
        return f"{sys_p}{sep}{ch_p}"
    return ch_p or sys_p


def detect_compute(requested_device: str, requested_type: str) -> Tuple[str, str]:
    req = (requested_device or "auto").lower()
    ctype = (requested_type or "").lower()

    cuda_available = False
    if ctranslate2 is not None:
        try:
            cuda_available = ctranslate2.get_cuda_device_count() > 0
        except Exception:
            cuda_available = False

    if req == "cuda" or (req == "auto" and cuda_available):
        return "cuda", (ctype if ctype in ("float16", "int8_float16", "int8") else "float16")
    return "cpu", (ctype if ctype in ("int8", "float32") else "int8")


class WhisperEngine:
    """Manages embedded faster-whisper model loading, hot-swapping, and transcription."""

    def __init__(self, models_dir: str = MODELS_DIR):
        self.models_dir = models_dir
        self.model: Optional[WhisperModel] = None
        self.loaded_key: Optional[Tuple[str, str, str]] = None
        self.loading = False

    def ensure_loaded(self, model_name: str, device: str, compute_type: str) -> WhisperModel:
        key = (model_name, device, compute_type)
        if self.model is not None and self.loaded_key == key:
            return self.model

        self.loading = True
        try:
            log.info(
                "Loading faster-whisper model '%s' on %s (%s) from %s ...",
                model_name,
                device,
                compute_type,
                self.models_dir,
            )
            t0 = time.monotonic()
            # Limit CPU threads to avoid starving DSP worker on low-core hosts
            cpu_count = os.cpu_count() or 2
            cpu_threads = max(1, min(4, cpu_count))
            local_only = self._has_local_model(model_name)
            try:
                self.model = WhisperModel(
                    model_name,
                    device=device,
                    compute_type=compute_type,
                    download_root=self.models_dir,
                    cpu_threads=cpu_threads,
                    local_files_only=local_only,
                )
            except Exception:
                # Retry allowing hub download if local cache was incomplete
                self.model = WhisperModel(
                    model_name,
                    device=device,
                    compute_type=compute_type,
                    download_root=self.models_dir,
                    cpu_threads=cpu_threads,
                    local_files_only=False,
                )
            self.loaded_key = key
            log.info("Loaded model '%s' in %.2fs", model_name, time.monotonic() - t0)
            return self.model
        finally:
            self.loading = False

    def _has_local_model(self, model_name: str) -> bool:
        # Check either direct subdirectory or huggingface cache layout in models/
        if os.path.isdir(os.path.join(self.models_dir, model_name)):
            return True
        for entry in os.listdir(self.models_dir):
            if f"faster-whisper-{model_name}" in entry:
                snap_dir = os.path.join(self.models_dir, entry, "snapshots")
                if os.path.isdir(snap_dir) and os.listdir(snap_dir):
                    return True
        return False

    def transcribe_file(
        self,
        audio_path: str,
        model_name: str,
        compute_device: str,
        compute_type: str,
        initial_prompt: str,
        remote_url: str = "",
    ) -> Tuple[str, str]:
        """Transcribe audio file and return (transcript_text, model_used_label)."""
        if (compute_device or "").lower() == "remote" and remote_url:
            return self._transcribe_remote(audio_path, remote_url, initial_prompt)

        dev, ctype = detect_compute(compute_device, compute_type)
        model = self.ensure_loaded(model_name, dev, ctype)
        audio_np = load_audio_16k(audio_path)

        segments, info = model.transcribe(
            audio_np,
            language="en",
            beam_size=2,
            best_of=1,
            temperature=0.0,
            initial_prompt=initial_prompt or None,
            condition_on_previous_text=False,
            vad_filter=True,
            vad_parameters={
                "min_silence_duration_ms": 350,
                "speech_pad_ms": 200,
                "threshold": 0.45,
            },
        )

        parts = []
        for seg in segments:
            # Skip segments Whisper itself deems very likely non-speech
            if getattr(seg, "no_speech_prob", 0.0) > 0.80:
                continue
            txt = (seg.text or "").strip()
            if txt:
                parts.append(txt)

        text = " ".join(parts).strip()
        if text.lower() in HALLUCINATION_EXACT:
            text = ""
        return text, f"{model_name} ({dev}/{ctype})"

    def _transcribe_remote(self, audio_path: str, remote_url: str, initial_prompt: str) -> Tuple[str, str]:
        """Optional fallback for remote whisper.cpp / OpenAI-compatible HTTP endpoint."""
        boundary = "----CivicMeshBoundary948271"
        with open(audio_path, "rb") as f:
            audio_bytes = f.read()

        filename = os.path.basename(audio_path)
        body = bytearray()
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode())
        body.extend(b"Content-Type: audio/wav\r\n\r\n")
        body.extend(audio_bytes)
        body.extend(b"\r\n")
        if initial_prompt:
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(b'Content-Disposition: form-data; name="prompt"\r\n\r\n')
            body.extend(initial_prompt.encode("utf-8"))
            body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode())

        req = urllib.request.Request(
            remote_url,
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8", "ignore")
            try:
                data = json.loads(raw)
                txt = (data.get("text") or "").strip()
            except Exception:
                txt = raw.strip()
        return txt, f"remote ({remote_url})"


class STTWorker:
    def __init__(self, db: DBClient, ws_url: str):
        self.db = db
        self.ws_url = ws_url
        self.engine = WhisperEngine(MODELS_DIR)
        self.running = True
        self.ws_outbound: Optional[asyncio.Queue] = None
        self.event_loop: Optional[asyncio.AbstractEventLoop] = None
        self.retranscribe_queue: asyncio.Queue = asyncio.Queue()
        self.processed_count = 0
        self.current_job: Optional[str] = None
        self.current_label: Optional[str] = None
        self.current_freq_hz: Optional[int] = None
        self.job_started_at: Optional[str] = None
        self.status_state: str = "idle"
        self.current_action: str = "Idle — watching queue"
        self.last_action: Optional[str] = None
        self.last_elapsed_sec: Optional[float] = None

    def _enqueue_ws(self, payload: Dict[str, Any]) -> None:
        if self.ws_outbound is None:
            return
        if self.event_loop is not None and self.event_loop.is_running():
            def _put():
                try:
                    self.ws_outbound.put_nowait(payload)
                except asyncio.QueueFull:
                    pass
            try:
                self.event_loop.call_soon_threadsafe(_put)
                return
            except RuntimeError:
                pass
        try:
            self.ws_outbound.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    def _build_status_payload(self) -> Dict[str, Any]:
        wav_q = len(self._find_queue_items())
        re_q = self.retranscribe_queue.qsize()
        state = "loading" if self.engine.loading else self.status_state
        action = (
            f"Loading Whisper model {self.engine.loaded_key[0] if self.engine.loaded_key else ''}...".strip()
            if self.engine.loading and state == "loading" and self.status_state == "idle"
            else self.current_action
        )
        return {
            "type": "stt_status",
            "state": state,
            "action": action,
            "loaded_model": self.engine.loaded_key[0] if self.engine.loaded_key else None,
            "compute": (
                f"{self.engine.loaded_key[1]}/{self.engine.loaded_key[2]}"
                if self.engine.loaded_key
                else None
            ),
            "loading": self.engine.loading,
            "current_job": self.current_job,
            "current_label": self.current_label,
            "current_freq_hz": self.current_freq_hz,
            "job_started_at": self.job_started_at,
            "queue_depth": wav_q + re_q,
            "wav_queue_depth": wav_q,
            "retranscribe_depth": re_q,
            "processed_count": self.processed_count,
            "last_action": self.last_action,
            "last_elapsed_sec": self.last_elapsed_sec,
            "timestamp": utc_now_iso(),
        }

    def _emit_status(self) -> None:
        self._enqueue_ws(self._build_status_payload())

    def _find_queue_items(self):
        items = []
        try:
            entries = sorted(os.listdir(QUEUE_DIR))
        except FileNotFoundError:
            return items
        for name in entries:
            if name.startswith(".") or not name.endswith(".wav"):
                continue
            wav_path = os.path.join(QUEUE_DIR, name)
            meta_path = wav_path + ".json"
            tx_id = None
            if os.path.exists(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as mf:
                        meta = json.load(mf)
                        tx_id = meta.get("id")
                except Exception:
                    pass
            items.append((wav_path, meta_path, tx_id))
        return items

    def _process_one_wav(self, wav_path: str, meta_path: str, tx_id: Optional[int]) -> Optional[Dict[str, Any]]:
        settings = self.db.get_settings()
        model_name = settings.get("whisper_model", "small.en")
        compute_dev = settings.get("whisper_compute_device", "auto")
        compute_type = settings.get("whisper_compute_type", "int8")
        system_prompt = settings.get("whisper_initial_prompt", "")
        remote_url = settings.get("whisper_remote_url", "")

        base = os.path.basename(wav_path)
        self.current_job = base
        t0 = time.monotonic()

        channel_id: Optional[int] = None
        freq_hz: Optional[int] = None
        clip_label: Optional[str] = None
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as mf:
                    meta = json.load(mf)
                    if meta.get("channel_id") is not None:
                        channel_id = int(meta["channel_id"])
                    if meta.get("freq_hz") is not None:
                        freq_hz = int(meta["freq_hz"])
                    if meta.get("label"):
                        clip_label = str(meta["label"])
            except Exception:
                pass

        # If sidecar was absent, try matching DB row by filename stem
        if tx_id is None:
            stem = os.path.splitext(base)[0]
            with self.db.connection() as conn:
                row = conn.execute(
                    "SELECT id, channel_id, freq_hz, label FROM transcriptions WHERE filename LIKE ? ORDER BY id DESC LIMIT 1",
                    (f"{stem}.%",),
                ).fetchone()
                if row:
                    tx_id = int(row["id"])
                    channel_id = row["channel_id"]
                    freq_hz = row["freq_hz"]
                    clip_label = clip_label or row["label"]
        elif channel_id is None or clip_label is None:
            with self.db.connection() as conn:
                row = conn.execute(
                    "SELECT channel_id, freq_hz, label FROM transcriptions WHERE id = ?", (tx_id,)
                ).fetchone()
                if row:
                    channel_id = channel_id if channel_id is not None else row["channel_id"]
                    freq_hz = freq_hz if freq_hz is not None else row["freq_hz"]
                    clip_label = clip_label or row["label"]

        display_label = clip_label or os.path.splitext(base)[0]
        freq_tag = f" ({freq_hz / 1e6:.4f} MHz)" if freq_hz else ""
        self.current_label = display_label
        self.current_freq_hz = freq_hz
        self.job_started_at = utc_now_iso()
        self.status_state = "transcribing"
        self.current_action = f"Transcribing {display_label}{freq_tag}"
        self._emit_status()

        channel_prompt = self.db.get_channel_prompt(channel_id, freq_hz)
        initial_prompt = build_effective_prompt(system_prompt, channel_prompt)

        if tx_id is not None:
            self.db.update_transcription(tx_id, status="processing")

        try:
            text, model_used = self.engine.transcribe_file(
                audio_path=wav_path,
                model_name=model_name,
                compute_device=compute_dev,
                compute_type=compute_type,
                initial_prompt=initial_prompt,
                remote_url=remote_url,
            )
            elapsed = time.monotonic() - t0
            final_text = text if text else "[No speech detected]"
            updated = None
            if tx_id is not None:
                updated = self.db.update_transcription(
                    tx_id=tx_id,
                    status="done",
                    transcript=final_text,
                    model_used=model_used,
                )
            self.processed_count += 1
            self.last_action = f"Transcribed {display_label}{freq_tag}"
            self.last_elapsed_sec = round(elapsed, 2)
            log.info(
                "Transcribed %s in %.2fs (%s): %s",
                base,
                elapsed,
                model_used,
                final_text[:120],
            )
            return updated
        except Exception as exc:
            log.exception("Transcription failed for %s: %s", base, exc)
            self.last_action = f"Error on {display_label}"
            self.last_elapsed_sec = round(time.monotonic() - t0, 2)
            if tx_id is not None:
                return self.db.update_transcription(
                    tx_id=tx_id,
                    status="error",
                    transcript=f"[Transcription error: {exc}]",
                )
            return None
        finally:
            self.current_job = None
            self.current_label = None
            self.current_freq_hz = None
            self.job_started_at = None
            # Delete temporary queue WAV and sidecar once handled BEFORE emitting idle status
            for p in (wav_path, meta_path):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    pass
            self.status_state = "idle"
            self.current_action = "Idle — watching queue"
            self._emit_status()

    def _process_retranscribe(self, tx_id: int) -> Optional[Dict[str, Any]]:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM transcriptions WHERE id = ?", (tx_id,)).fetchone()
        if not row:
            return None
        audio_path = os.path.join(RECORDINGS_DIR, row["filename"])
        if not os.path.exists(audio_path):
            return self.db.update_transcription(tx_id, status="error", transcript="[Audio file missing]")

        settings = self.db.get_settings()
        channel_prompt = self.db.get_channel_prompt(row["channel_id"], row["freq_hz"])
        effective_prompt = build_effective_prompt(
            settings.get("whisper_initial_prompt", ""),
            channel_prompt,
        )
        self.db.update_transcription(tx_id, status="processing")
        t0 = time.monotonic()
        display_label = row["label"] or row["filename"]
        freq_hz = row["freq_hz"]
        freq_tag = f" ({freq_hz / 1e6:.4f} MHz)" if freq_hz else ""
        self.current_job = row["filename"]
        self.current_label = display_label
        self.current_freq_hz = freq_hz
        self.job_started_at = utc_now_iso()
        self.status_state = "retranscribing"
        self.current_action = f"Re-transcribing {display_label}{freq_tag}"
        self._emit_status()
        try:
            text, model_used = self.engine.transcribe_file(
                audio_path=audio_path,
                model_name=settings.get("whisper_model", "small.en"),
                compute_device=settings.get("whisper_compute_device", "auto"),
                compute_type=settings.get("whisper_compute_type", "int8"),
                initial_prompt=effective_prompt,
                remote_url=settings.get("whisper_remote_url", ""),
            )
            elapsed = time.monotonic() - t0
            final_text = text if text else "[No speech detected]"
            self.processed_count += 1
            self.last_action = f"Re-transcribed {display_label}{freq_tag}"
            self.last_elapsed_sec = round(elapsed, 2)
            return self.db.update_transcription(
                tx_id=tx_id,
                status="done",
                transcript=final_text,
                model_used=model_used,
            )
        except Exception as exc:
            log.exception("Retranscribe failed for tx %d: %s", tx_id, exc)
            self.last_action = f"Re-STT error on {display_label}"
            self.last_elapsed_sec = round(time.monotonic() - t0, 2)
            return self.db.update_transcription(tx_id, status="error", transcript=f"[Error: {exc}]")
        finally:
            self.current_job = None
            self.current_label = None
            self.current_freq_hz = None
            self.job_started_at = None
            self.status_state = "idle"
            self.current_action = "Idle — watching queue"
            self._emit_status()

    async def queue_loop(self) -> None:
        self.event_loop = asyncio.get_running_loop()
        # Warm up configured model on startup so first live clip transcribes instantly
        settings = self.db.get_settings()
        if (settings.get("whisper_compute_device") or "auto").lower() != "remote":
            model_name = settings.get("whisper_model", "small.en")
            dev, ctype = detect_compute(
                settings.get("whisper_compute_device", "auto"),
                settings.get("whisper_compute_type", "int8"),
            )
            self.status_state = "loading"
            self.current_action = f"Loading model {model_name} ({dev}/{ctype})..."
            self._emit_status()
            try:
                await asyncio.to_thread(
                    self.engine.ensure_loaded,
                    model_name,
                    dev,
                    ctype,
                )
            except Exception as exc:
                log.warning("Initial model preload skipped/failed: %s", exc)
            finally:
                self.status_state = "idle"
                self.current_action = "Idle — watching queue"
                self._emit_status()

        while self.running:
            did_work = False

            # 1. Process explicit retranscribe requests
            while not self.retranscribe_queue.empty():
                tx_id = await self.retranscribe_queue.get()
                updated = await asyncio.to_thread(self._process_retranscribe, tx_id)
                if updated:
                    self._enqueue_ws({"type": "transcript_updated", "transcription": updated})
                did_work = True

            # 2. Process queued WAVs in data/queue/
            items = self._find_queue_items()
            for wav_path, meta_path, tx_id in items:
                if not self.running:
                    break
                updated = await asyncio.to_thread(self._process_one_wav, wav_path, meta_path, tx_id)
                if updated:
                    self._enqueue_ws({"type": "transcript_updated", "transcription": updated})
                did_work = True

            if not did_work:
                await asyncio.sleep(0.4)

    async def ws_loop(self) -> None:
        self.ws_outbound = asyncio.Queue(maxsize=256)
        while self.running:
            if websockets is None:
                await asyncio.sleep(2.0)
                continue
            try:
                log.info("Connecting STT worker to WebSocket hub: %s", self.ws_url)
                async with websockets.connect(self.ws_url, ping_interval=20, ping_timeout=20) as ws:
                    log.info("STT worker connected to control hub")
                    await ws.send(json.dumps({"type": "worker_hello", "worker": "stt", "timestamp": utc_now_iso()}))

                    async def sender():
                        last_hb = 0.0
                        while self.running:
                            now = time.monotonic()
                            if now - last_hb >= 2.0:
                                await ws.send(json.dumps(self._build_status_payload()))
                                last_hb = now
                            try:
                                evt = await asyncio.wait_for(self.ws_outbound.get(), timeout=0.2)
                                await ws.send(json.dumps(evt))
                                if evt.get("type") == "stt_status":
                                    last_hb = time.monotonic()
                            except asyncio.TimeoutError:
                                pass

                    async def receiver():
                        async for raw in ws:
                            try:
                                msg = json.loads(raw)
                                cmd = msg.get("cmd") or msg.get("type")
                                if cmd == "reload_settings":
                                    settings = self.db.get_settings()
                                    if (settings.get("whisper_compute_device") or "auto").lower() != "remote":
                                        model_name = settings.get("whisper_model", "small.en")
                                        dev, ctype = detect_compute(
                                            settings.get("whisper_compute_device", "auto"),
                                            settings.get("whisper_compute_type", "int8"),
                                        )
                                        async def _reload_model():
                                            self.status_state = "loading"
                                            self.current_action = f"Loading model {model_name} ({dev}/{ctype})..."
                                            self._emit_status()
                                            try:
                                                await asyncio.to_thread(
                                                    self.engine.ensure_loaded,
                                                    model_name,
                                                    dev,
                                                    ctype,
                                                )
                                            finally:
                                                self.status_state = "idle"
                                                self.current_action = "Idle — watching queue"
                                                self._emit_status()
                                        asyncio.create_task(_reload_model())
                                elif cmd == "retranscribe" and msg.get("id"):
                                    await self.retranscribe_queue.put(int(msg["id"]))
                                    self._emit_status()
                            except Exception as exc:
                                log.error("STT WS command error: %s", exc)

                    t1 = asyncio.create_task(sender())
                    t2 = asyncio.create_task(receiver())
                    done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                    for p in pending:
                        p.cancel()
            except Exception as exc:
                log.warning("STT WS disconnected (%s); retrying in 2s...", exc)
                await asyncio.sleep(2.0)

    async def run(self) -> None:
        await asyncio.gather(self.queue_loop(), self.ws_loop())


def main() -> None:
    parser = argparse.ArgumentParser(description="CivicMesh Embedded Whisper STT Worker")
    parser.add_argument("--ws-url", default=os.environ.get("CIVICMESH_WS_URL", "ws://127.0.0.1:3000/ws?role=stt"))
    parser.add_argument("--download-model", help="Download a faster-whisper model into models/ and exit")
    args = parser.parse_args()

    # Lower process priority so STT CPU bursts never cause SDR USB buffer overflows
    try:
        os.nice(10)
    except OSError:
        pass

    if args.download_model:
        eng = WhisperEngine(MODELS_DIR)
        dev, ctype = detect_compute("auto", "int8")
        eng.ensure_loaded(args.download_model, dev, ctype)
        print(f"Model {args.download_model} ready in {MODELS_DIR} ({dev}/{ctype})")
        return

    db = DBClient()
    worker = STTWorker(db=db, ws_url=args.ws_url)

    def _sig(signum, frame):
        log.info("Received signal %d; stopping STT worker...", signum)
        worker.running = False
        sys.exit(0)

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    try:
        asyncio.run(worker.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
