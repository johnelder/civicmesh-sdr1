# CivicMesh SDR

Self-contained, distributable multi-tuner SoapySDR channelizer, adaptive noise-floor squelch recorder, embedded `faster-whisper` STT engine, and Node.js Web Control Plane.

## Architecture

- **DSP Engine (`engine/dsp_worker.py`, `engine/planner.py`)**: Safe SoapySDR device enumeration and non-fatal USB claiming/release, hybrid multi-tuner passband window planner (parked wideband multichannel + time-sliced window-scan fallback), vectorized `complex64` overlap-save FFT channelizer, NFM (`atan2` + 75 µs de-emphasis) & AM demodulation, 300–3400 Hz voice bandpass, rolling 25th-percentile noise-floor squelch, 500 ms pre-trigger ring buffer, CW/Morse ID rejection, and async MP3 + 16 kHz WAV queue encoding.
- **Embedded Whisper STT (`engine/stt_worker.py`)**: Isolated low-priority OS process running `faster-whisper` (`int8` on CPU / `float16` on CUDA) with Silero VAD (`vad_filter=True`), local dispatch vocabulary `initial_prompt`, automatic queue cleanup, and live WebSocket updates.
- **Control Plane & Web UI (`server/`, `public/`)**: Express HTTP API, SQLite WAL database (`data/civicmesh.db`), WebSocket hub (`/ws`), live 5 Hz signal meters, Tuner Deck, Channel Manager, Whisper/DSP Settings, and searchable Transcript & Audio Feed with inline MP3 playback and CSV/JSON export.

## Quick Start

```bash
chmod +x install.sh
./install.sh

# Run under PM2 (recommended)
pm2 start ecosystem.config.js
pm2 save
```

Open `http://<server-ip>:3000`.

## Legacy Migration

Import frequencies/labels from legacy `rtl_airband*.conf` files and historical recordings from `data/processed`:

```bash
node server/migrate_legacy.js \
  --config-dir /path/to/old/config \
  --processed-dir /path/to/old/data/processed
```

## Verification Tests

```bash
npm run test:dsp
npm run test:stt
```
