# CivicMesh SDR

**CivicMesh SDR** is a self-contained, distributable multi-tuner Software-Defined Radio (SDR) monitoring, recording, signal discovery, and local AI speech-to-text platform designed for Linux servers (tested on AlmaLinux 10 with SDRplay RSPduo and RTL-SDR hardware).

It combines a real-time **Python DSP & Embedded Whisper STT engine** with a **Node.js + SQLite WAL control plane and Web UI** inside a single portable project directory—no external transcription daemon or cloud APIs required.

---

## Architecture Overview

| Layer | Process (`PM2`) | Responsibility |
| --- | --- | --- |
| **Control Plane & Web UI** | `civicmesh-web` (`node server/index.js`) | Express REST API, SQLite WAL database (`data/civicmesh.db`), WebSocket telemetry/command & binary `CMSP` spectrum hub (`/ws`), static Web UI, and MP3 recording server |
| **Multi-Tuner DSP Engine** | `civicmesh-dsp` (`engine/dsp_worker.py`) | SoapySDR device management, passband window planning, vectorized FFT channelization, analog/WFM/SSB/CW/digital-data (`multimon-ng`)/digital-voice & trunked site data (`dsd-fme`)/LoRa CSS (`lora_decoder.py`)/ISM sensor telemetry (`rtl433_pipe.py`) demodulation, CTCSS tone squelch, adaptive squelch, wideband discovery sweeps, Live Spectrum Browse, scheduled recordings, and async `ffmpeg` MP3 encoding |
| **Embedded Whisper STT** | `civicmesh-stt` (`engine/stt_worker.py`) | Isolated low-priority (`nice +10`) `faster-whisper` transcription worker with Silero VAD, system + per-channel prompt conditioning, and automatic queue cleanup |

### Directory Layout

```text
/opt/civicmesh/
├── package.json              # Node.js dependencies (express, ws, better-sqlite3)
├── ecosystem.config.js       # Portable PM2 process definitions (web + dsp + stt)
├── install.sh                # Automated bootstrap installer (dnf / apt)
├── server/
│   ├── index.js              # Express HTTP API, WebSocket hub, CSV export/import
│   ├── db.js                 # SQLite WAL schema, auto-migrations, queries, defaults
│   ├── supervisor.js         # Worker lifecycle manager (PM2-aware + standalone mode)
│   └── migrate_legacy.js     # Importer for legacy rtl_airband*.conf & recordings
├── engine/
│   ├── venv/                 # Isolated Python venv (--system-site-packages for SoapySDR)
│   ├── requirements.txt      # numpy, scipy, websockets, soundfile, faster-whisper
│   ├── db_client.py          # Shared SQLite WAL client for Python workers
│   ├── planner.py            # Multi-tuner passband clustering & DC-spike avoidance
│   ├── lora_decoder.py       # Pure-SDR LoRa CSS PHY demodulator & Meshtastic/MeshCore/CDP/LoRaWAN classifier
│   ├── rtl433_pipe.py        # Zero-contention stdin cs16 IQ pipe into rtl_433 (320+ ISM protocols & -A pulse analyzer)
│   ├── bin/rtl_433           # Lean headless rtl_433 binary (file/stdin IQ only, zero USB contention)
│   ├── dsp_worker.py         # SoapySDR DSP, channelizer, discovery sweep, live browse, scheduler
│   ├── stt_worker.py         # Embedded faster-whisper + Silero VAD worker
│   ├── test_dsp.py           # Planner, channelizer SINAD, CW rejection & CPU benchmark
│   └── test_stt.py           # Embedded Whisper & Silero VAD verification test
├── public/
│   ├── index.html            # Single-page Web UI
│   ├── styles.css            # Responsive dark/tactical styling & smooth meters
│   ├── app.js                # Live WebSocket client, WebGL2 waterfall/FFT/DPX, CRUD controls
│   └── theme-switcher.js     # Multi-theme switcher (Base Ops, Mil Red, Amber, Phosphor, Daylight)
├── models/                   # Local faster-whisper CTranslate2 models (e.g., small.en)
├── data/
│   ├── civicmesh.db          # SQLite database (WAL mode)
│   ├── queue/                # Ephemeral 16 kHz mono WAVs awaiting transcription
│   └── recordings/           # Saved MP3 clips (<Label>_<YYYYMMDD>_<HHMMSS>_<FreqHz>.mp3)
└── logs/                     # Unified PM2, worker, and rotating dsd-fme decode logs (`dsd-fme.log`)
```

---

## Features

### 1. Multi-Tuner SoapySDR DSP Engine
- **Hardware Agnostic**: Uses `SoapySDR` to discover and run SDRplay (e.g., RSPduo in Single Tuner `mode=ST` at up to 10 MS/s), RTL-SDR (`2.048 MS/s`), HackRF, and other SoapySDR-compatible receivers simultaneously.
- **Safe USB Claim & Immediate Release**: Non-fatal device open catches `busy` handles (if another tool owns a dongle) without crashing. Disabling or putting a tuner in `standby` immediately calls `sdr.close()` to release the USB interface.
- **Hybrid Passband Planner (`engine/planner.py`)**:
  - Automatically groups enabled channels by radio band and parks wideband clusters in zero-retune `multichannel` mode whenever they fit inside a tuner's usable passband (`82%` default, `92%` for SDRplay).
  - Routes out-of-band outliers to spare enabled tuners when available, or seamlessly falls back to time-sliced `window_scan` hopping (pausing hops while any channel's squelch is open).
  - Automatically shifts window centers away from Zero-IF DC spikes (`±15 kHz`).
- **High-Efficiency Vectorized FFT Channelizer**:
  - Decoupled USB IQ reader threads prevent `readStream` stalls during FFT computation.
  - `scipy.fft` `complex64` 25%-overlap (75%-hop) channelizer with adaptive `K_out` (`32` for narrowband analog/data, `64` at `fs_ch ≥ 48 kHz` with 17-tap Kaiser FIR for crisp 4FSK/C4FM digital voice — including tightened `±3.8 kHz` filtering for 6.25 kHz `NXDN48` and `±6.25 kHz` for `NXDN96`, `256` at `≥ 240–250 kHz` for Broadcast WFM and `rtl_433` ISM, and `512` at `500 kHz` for LoRa CSS) with exact conjugate frame phase continuity (`< 0.5 Hz` carrier error, zero frame-rate squeal).
  - **Supported Modes & Decoders**:
    - **Analog Voice**: **NFM** (12.5 kHz, 75 µs de-emphasis + 300–3400 Hz bandpass), **FM** (25 kHz NOAA/Marine), **WFM** (200 kHz Broadcast FM with 75 µs de-emphasis & 7 kHz full-fidelity audio), **AM** (Airband envelope + DC blocker), **USB / LSB** (6th-order Weaver SSB, >36–40 dB opposite-sideband rejection), plus 38-tone EIA **CTCSS / PL** detection & optional tone squelch.
    - **Digital Voice & Trunked Site Data (`dsd-fme` + `mbelib`)**: **DMR** (Tier II/III, Capacity Max, Cap+, Con+, Hytera XPT, TDMA Slot 1/2), **P25 Phase 1/2**, **NXDN48** (`2400 baud / 6.25 kHz / -fi`), **NXDN96** (`4800 baud / 12.5 kHz / -fn`), **YSF (Yaesu System Fusion)**, **D-STAR**, **EDACS / ProVoice**, **dPMR**, and **Digital Auto-Detect**, with optional per-channel **Invert Polarity** (`-xn` for NXDN48/96, `-xr` for DMR). Uses pure unfiltered DC-coupled discriminator capture + bandlimited polyphase 48 kHz resampling + median DC-offset centering + `p95` symbol-rail scaling into headless `dsd-fme` (`-o null -w <wav>`). Automatically filters out DMR idle beacons (`Color Code | IDLE`), trunked control-channel `CSBK` bursts, and NXDN false-sync noise (`voice < 0.25s` without CRC-passed `SACCH`/`FACCH`/`SCCH` frames) from the Activity Feed while logging raw decodes to rotating `logs/dsd-fme.log`. Persists decoded metadata (`proto`, `RAN`, `TG`, `RID`, `CC`, `NAC`, `ENC`) in SQLite (`transcriptions.metadata_json`) and extracts trunked site telemetry (`WACN`, `Sys ID`, `Net ID`, `RFSS`, `Site ID`, `Rest LSN`, `Station ID`, `RAS`, announced frequencies, adjacent sites).
    - **Digital Data & Tone Decoders (`multimon-ng`)**: **POCSAG / FLEX** pagers, **APRS / AX.25** packet, **EAS / SAME** weather alerts, and **CW** (700 Hz BFO Morse decoder).
    - **Pure-SDR LoRa CSS & Mesh Networks (`engine/lora_decoder.py`)**: Zero-GNU-Radio NumPy/SciPy LoRa Chirp Spread Spectrum demodulator (`SF7–SF12`, `62.5 / 125 / 250 / 500 kHz`, `CR 4/5–4/8`, joint CFO/timing recovery, Hamming FEC, whitening, CRC-16) that classifies and decodes **Meshtastic** (`0x2B` sync word + 16-byte routing header + built-in default `AQ==` AES-128-CTR & Protobuf text/NodeInfo/GPS decryption), **MeshCore** (`0x12` + route/payload headers, path hashes, cleartext Node Adverts), **ClusterDuck / CDP** (`0x12` + DUID/MUID/Topic/DuckType/cleartext payloads), and **LoRaWAN** (`0x34` + MHDR/JoinReq/DevAddr/FCnt/FPort) — logged directly into the Activity Feed and Live Decode bar.
    - **ISM Sensor Telemetry (`rtl_433` via Zero-Contention Stdin IQ Pipe, `engine/rtl433_pipe.py`)**: Pipes channelized 250 kHz `cs16` baseband IQ directly from the SoapySDR DSP worker into a lean headless `rtl_433` subprocess (`-r cs16:- -F json -M level -M protocol`) with zero USB hardware contention—decoding 320+ protocols (weather stations, TPMS tire sensors, utility meters, security/alarm sensors, and industrial OOK/FSK telemetry across 315, 345, 433.92, and 915 MHz) alongside voice/digital channels on the same SDR, plus `-A` Pulse Analyzer fingerprinting in Discovery Live Monitor & Browse.
- **Zero-Clip 500 ms Pre-Trigger Buffer**: Continuously buffers decimated baseband IQ per channel in RAM and demodulates the pre-trigger window seamlessly when squelch opens—capturing the very first syllable with minimal idle CPU overhead.
- **CW / Tone Detection & Auto-Decode**: Per-frame spectral tonality, flatness, and frequency-lock detector intercepts pure Morse/tone bursts before Whisper and attempts narrowband `multimon-ng` **MORSE_CW** and **DTMF** decoding instead of discarding them blindly.

### 2. Adaptive 2-Level Squelch & 60-Second Calibration
- **Always-On Rolling Noise-Floor Tracking**: Tracks a rolling 25th-percentile noise floor (`noise_floor_db`) per channel so squelch triggers on live **SNR above local noise** rather than static RSSI.
- **Per-Channel Controls + 60s Autotune**: Every channel has independent `squelch_open_db`, `squelch_close_db`, `hangtime_ms`, and a one-click **Calibrate (60s)** button that samples idle noise jitter for 60 seconds and automatically locks in `open = max(6.0, p98 + 3.0)` and `close = open - 3.0`.
- **Master Squelch Toolbar**: Includes a **Global Squelch Offset** slider (`-3.0 dB` to `+6.0 dB` live trim applied across all channels without overwriting stored per-channel values) and **Calibrate All Idle (60s)**.
- **Zero-Restart Live Hot-Patching**: Changing squelch thresholds, global offset, hangtime, CW filter, label, or hop dwell updates running `ChannelPipeline` instances in place with zero SDR restart or audio drop.

### 3. Live Signal Monitoring & Dispatch Feed
- **Steady Pinned Channel Cards & Protocol Badges**: Displays all enabled channels continuously in frequency order with color-coded states (**Dimmed/Scanning**, **Blue/Actively Monitored**, **Green/Recording**) and distinct protocol pills (**NXDN48**, **NXDN96**, **DMR**, **P25**, **ISM**, **LoRa**, plus **INV** for inverted polarity).
- **Smooth Meter & Multi-Window History Graphs**: Toggle between **Bar**, **30s**, **60s**, and **5m** scrolling SNR line graphs (peak-preserving downsampling retains brief bursts at 5 minutes), each showing dual **Open** (red) and **Close** (amber) squelch lines plus a shaded hysteresis band, plus a pop-out zoom modal.
- **Inline Card Squelch Sliders**: Drag Open and Close sliders directly on each signal card while watching live SNR and threshold markers respond in real time.
- **Uninterrupted Audio & Transcript Feed with Sequential Auto-Play**: Searchable, channel- and status-filterable feed with inline HTML5 `<audio>` players, decoded digital metadata tags (`NXDN48`/`NXDN96`/`DMR`/`P25`, `RAN`, `TG`, `RID`, `CC`, `NAC`, `ENC`), manual **Re-STT**, bulk delete, and **CSV / JSON** export. Toggle **▶ Auto-Play** to automatically queue and play each newly arriving recording one after another without overlapping (with live queue count, **⏭ Skip** button, active-row highlight, and polite yielding to manual playback).

### 4. Embedded Whisper STT Worker
- **Process Isolation**: Runs in a separate OS process at `nice +10` so CPU transcription bursts never cause SDR USB overflows.
- **Local `faster-whisper` + Silero VAD**: Uses `cpu/int8` (or `cuda/float16` automatically when an NVIDIA GPU is present, or an optional remote HTTP Whisper endpoint) with `vad_filter=True` and `condition_on_previous_text=False` to suppress radio static hallucinations.
- **2-Tier Prompt Conditioning**: Combines the global **System Whisper Prompt** with each channel's individual **Channel Whisper Prompt** (e.g., Aviation ATC vocabulary on Airband vs Fire/EMS/Law terminology on Public Safety channels) right before transcription.
- **Minimum Auto-Whisper SNR Gate**: Configurable `Min SNR for Auto-Whisper (dB)` (default `10.0 dB`) skips automatic transcription on weak marginal recordings while still saving playable MP3s (`Low SNR` badge) that can be transcribed manually via **Re-STT**.

### 5. Tuner Deck
- Live hardware cards showing driver, serial, active status (`running`, `stopped`, `busy`, `disconnected`), mode (`parked`, `window_scan`, `discovery`, `scheduled`), assigned frequency window, and overflow counters.
- Configure **Label**, **Role** (`multichannel`, `multichannel-parked`, `window_scan`, `discovery`, `standby`), **Sample Rate**, **Gain**, **Hardware AGC**, **Antenna**, and per-tuner **Window Hop Dwell** (`150 ms – 5000 ms`, live zero-restart updates).

### 6. Channel Manager
- Full live CRUD for channels (`freq_hz`, `label`, `group_name`, `modulation` including distinct `nxdn48` / `nxdn96` / `ism`, `bandwidth_hz`, `ctcss_hz`, `squelch_open_db`, `squelch_close_db`, `hangtime_ms`, `preferred_device_id`, `cw_filter`, `invert_polarity`, `enabled`, `whisper_prompt`).
- **Color-Coded Custom Groups**: Assign custom groups with autocomplete `<datalist>`; distinct groups automatically receive a 10-color pill palette sorted alphabetically.
- **Search, Filter & Sort**: Live text search (label, group, frequency, modulation, prompt), group dropdown filter, and clickable ascending/descending sorting on every column.
- **Bulk Edit Selected**: Check individual rows or Select All visible (filtered) channels to update squelch, bandwidth, hangtime, modulation, CTCSS tone, preferred tuner, CW filter, invert polarity (`-xn`/`-xr`), enabled state, group, or Whisper prompt in one atomic transaction.
- **CSV Export & Import**: Full RFC-4180 CSV export (`civicmesh-channels.csv`) and import (file picker or paste) with selectable **Ignore existing** or **Overwrite (update) existing** conflict handling.

### 7. Wideband Signal Discovery & Live Spectrum Browser
- **Two Modes in One Workspace** (`Wideband Sweep` | `Live Spectrum Browse`): Assign any SDR to `discovery` mode while your other tuners stay on watch.
- **High-Res 3-Layer Stacked Canvas & WebGL2 Waterfall**:
  - Streams 2048-bin quantized binary `CMSP` (`Uint8Array`, `0.5 dB` resolution) WebSocket frames at ~14–18 Hz with zero JSON serialization overhead.
  - **Layer 1**: Static dB/MHz grid (redrawn only on resize/zoom/pan). **Layer 2**: Incremental O(512) **DPX Persistence Histogram** + **WebGL2 R8 Texture Ring-Buffer Waterfall** (automatic 2D GPU shift-blit fallback). **Layer 3**: Live 1D FFT trace, Max-Hold, shaded VFO passband filter box, cursor, and hover readout, synchronized via `requestAnimationFrame` + dirty flags and an EMA/hysteresis-stabilized **Auto dB** Y-axis.
- **Wideband Sweep Mode**:
  - **Device-Bandwidth Hop Planner**: Sizes hops automatically from the SDR's usable passband (`80%` SDRplay, `78%` RTL-SDR) and parks with zero hopping (`PARKED · No Hopping`) whenever the configured span fits inside one window.
  - **1-Click Band Presets** (VHF Public Safety, UHF Biz/Safety, Airband AM, VHF Marine, GMRS/FRS, 2m/70cm Ham, Broadcast FM 88–108, US 915 ISM / LoRa 902–928) plus custom Start/End MHz, Grid Step, Detection SNR Threshold, Dwell Time, Skip-Known, and **Grid Snap** toggle for off-grid tuning.
  - **Two-Tier Modulation Gatekeeper & RFI Rejection**: Verifies candidate peaks during brief dwell checks, tags hits with their detected protocol / PL tone / digital site info, and routes unmodulated clock birdies & RFI spurs into a separate **Show Rejected Birdies / RFI** lockout list.
- **Live Spectrum Browse Mode** (SDR++ / SDR# style):
  - Parks on a single center frequency showing the SDR's full live usable bandwidth continuously with zero sweeping.
  - Starts **muted** (zero demod CPU) with instant **zero-retune click-to-listen VFO** anywhere in the visible span, shaded **VFO Passband Filter Box** (symmetric for FM/AM/Digital/LoRa, upper/lower sideband for USB/LSB), and **Mute / Unmute** toggle.
  - **Center Frequency Tuning & Panning**: Interactive **digit-by-digit frequency spinner** (scroll wheel or click top/bottom of any digit), direct MHz entry, Quick Band Jumps (FM, Airband, Ham, Public Safety, NOAA, GMRS, **Meshtastic LF 906.875**, **MeshCore US 910.525**, **915 ISM / ClusterDuck 915.0**), fixed-step (`−1M / −100k / +100k / +1M`) and span-percentage (`≪ −50% / ‹ −10% / › +10% / ≫ +50%`) pan buttons, **`⌖ Center VFO`**, smooth real-time **drag-to-pan** (including edge-push panning while zoomed), and keyboard shortcuts (`←/→`, `Shift+←/→`, `Alt+←/→`, `Shift+Scroll` VFO step).
- **Live Monitor Auto Detect (Smart ID) & Digital Control Channel Site Card**:
  - Real-time Web Audio monitoring with **Auto Detect (Smart ID)** across analog voice, CTCSS PL tones, digital voice/data, and LoRa/Mesh networks.
  - Displays a live **Control Channel / Digital Site** telemetry panel when locked onto DMR/P25/NXDN/EDACS control channels (`WACN`, `Sys ID`, `Net ID`, `RFSS`, `Site`, `NAC`/`CC`/`RAN`, `Rest LSN`, `Station ID`, `RAS`, active `TGs`, `Neighbors`, and clickable announced channel frequency chips), and lets you **+ Add Channel** directly with detected mode, bandwidth, and PL tone pre-filled.

### 8. ISM / Sensors Dashboard (`rtl_433`)
- Dedicated **ISM / Sensors** tab displaying live sensor cards persisted in SQLite (`ism_sensors`, keyed by `model + id + channel`), pushed instantaneously over WebSocket as packets arrive.
- Category pills (`Weather`, `TPMS`, `Utility`, `Security`, `Remote`, `Sensor`), live search, sorting (`Last Seen`, `Hit Count`, `Model`, `Frequency`), RSSI/SNR/modulation badges, expandable raw JSON inspection, and **1-click ISM channel quick-add** buttons for `433.92 MHz`, `315.00 MHz`, `345.00 MHz`, and `915.00 MHz`.

### 9. Recording Scheduler (Local Time)
- Dedicated **Scheduler** tab using your browser's **local time** (with live local clock/timezone display, native `datetime-local` picker, and `+1m / +5m / +15m / +1h` quick offsets).
- Preempts the chosen SDR at the scheduled time to continuously record a preset channel directly to disk (low memory footprint for multi-hour nets/events).
- Stops automatically at **Max Duration**, after **X seconds of continuous Dead Air** (trimming trailing dead air cleanly), or via **Stop Now**, supports **Once / Daily / Weekly** recurrence, optionally queues for Whisper transcription, and immediately hands the SDR back to its normal operation.

### 10. UI Themes
- Built-in theme switcher (`public/theme-switcher.js`) supporting **Base Ops**, **Mil Red**, **Amber**, **Phosphor**, and **Daylight** modes, saved in `localStorage`.

---

## Requirements

- **OS**: Linux (AlmaLinux 9/10, RHEL, Rocky, Fedora, Debian, or Ubuntu)
- **System Packages**:
  - Python 3.10+ with `SoapySDR` Python bindings (`python3-SoapySDR` / `python3-soapysdr`) and driver modules (RTL-SDR, SDRplay API + SoapySDRPlay3, HackRF, etc.)
  - Node.js 18+ and `npm`
  - `ffmpeg` (for MP3 encoding and audio decoding)
  - `pm2` (for production process supervision; installed automatically by `install.sh`)
  - Optional digital decoders (auto-detected in `engine/bin/`, `/usr/local/bin`, or `PATH`): `multimon-ng` (POCSAG/FLEX, APRS, EAS, CW/DTMF), `mbelib` + `dsd-fme` (DMR, P25, NXDN48/96, YSF, D-STAR), and `rtl_433` (320+ ISM band OOK/FSK sensors)
- **Hardware**: One or more supported SDR dongles (e.g., SDRplay RSPduo, RTL-SDR Blog V3/V4). If using an SDRplay device, ensure `sdrplay.service` is installed and running.

---

## Installation

### Automated Bootstrap (Recommended)

Clone or copy the project directory to `/opt/civicmesh` (or any path—all paths in `ecosystem.config.js` and `install.sh` are relative to the install root) and run:

```bash
cd /opt/civicmesh
chmod +x install.sh
./install.sh
```

`install.sh` will:
1. Install system packages (`SoapySDR`, `python3-SoapySDR`, `rtl-sdr`, `ffmpeg`, `nodejs`, `npm`, build tools) via `dnf` or `apt-get`. *(Pass `SKIP_SYS_PKGS=1 ./install.sh` to skip OS packages.)*
2. Create runtime directories (`data/queue`, `data/recordings`, `models`, `logs`).
3. Create `engine/venv` with `--system-site-packages` (inheriting system `SoapySDR`) and install `engine/requirements.txt`.
4. Install Node.js dependencies (`npm install --omit=dev`) and global `pm2` if missing.
5. Download the default `small.en` `faster-whisper` model into `models/`. *(Override via `CIVICMESH_MODEL=base.en ./install.sh`.)*

### Downloading Additional Whisper Models

Models can be switched live in **Whisper & DSP Settings** (auto-downloaded on first use) or pre-downloaded manually:

```bash
/opt/civicmesh/engine/venv/bin/python /opt/civicmesh/engine/stt_worker.py --download-model medium.en
```

---

## Running CivicMesh

### Production Mode with PM2 (Recommended)

```bash
cd /opt/civicmesh
pm2 start ecosystem.config.js
pm2 save

# Optional: auto-start on server reboot
pm2 startup
```

Manage processes and inspect logs:

```bash
pm2 list
pm2 logs civicmesh-dsp
pm2 logs civicmesh-stt
pm2 logs civicmesh-web
tail -f /opt/civicmesh/logs/dsd-fme.log   # Live raw dsd-fme digital decode & site-data log
pm2 restart ecosystem.config.js
```

### Standalone Mode (Without PM2)

Running `npm start` automatically spawns and supervises both Python workers via `server/supervisor.js`:

```bash
cd /opt/civicmesh
PORT=3000 npm start
```

### Accessing the Web UI

Open `http://<server-ip>:3000` in your browser.

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `3000` | HTTP & WebSocket server port |
| `HOST` | `0.0.0.0` | Bind address for Express server |
| `CIVICMESH_DB_PATH` | `<root>/data/civicmesh.db` | Custom SQLite database path |
| `CIVICMESH_WS_URL` | `ws://127.0.0.1:3000/ws?role=...` | WebSocket hub URL for Python workers |
| `CIVICMESH_MANAGED_BY_PM2` | `0` (`1` in `ecosystem.config.js`) | Disables internal child spawning when PM2 manages workers |
| `CIVICMESH_AUTH_ENABLED` | `0` (`1` in `ecosystem.config.js` when enabled) | Enables optional multi-user login & read-only guest mode (`0` = personal no-login mode) |
| `CIVICMESH_ADMIN_USER` | `admin` | Default seeded admin username (used on first boot when `users` table is empty) |
| `CIVICMESH_ADMIN_PASSWORD` | `civicmesh` | Default seeded admin password (change via UI **Key** button after first login) |

---

## Migrating Legacy `rtl_airband` Configs & Recordings

Import channels from legacy `rtl_airband*.conf` files and historical recordings/transcripts from a `processed/` directory:

```bash
node server/migrate_legacy.js \
  --config-dir /path/to/old/config \
  --processed-dir /path/to/old/data/processed
```

---

## Verification & Benchmarks

Run the standalone Python DSP and STT test suites:

```bash
# Planner, FFT channelizer phase continuity & NFM SINAD, CW rejection, MP3 encode, CPU throughput
npm run test:dsp

# Embedded faster-whisper model load, Silero VAD static suppression, queue WAV cleanup
npm run test:stt
```

---

## Key REST & WebSocket Endpoints

- **Health**: `GET /api/health`
- **Devices**: `GET /api/devices`, `POST /api/devices/discover`, `PATCH /api/devices/:id`, `POST /api/devices/:id/start`, `POST /api/devices/:id/stop`
- **Channels**: `GET /api/channels`, `POST /api/channels`, `PATCH /api/channels/:id`, `PATCH /api/channels/bulk`, `DELETE /api/channels/:id`, `GET /api/channels/export`, `POST /api/channels/import`, `POST /api/channels/:id/calibrate`, `POST /api/channels/calibrate-all`
- **Transcriptions**: `GET /api/transcriptions`, `POST /api/transcriptions/:id/retranscribe`, `POST /api/transcriptions/bulk-delete`, `GET /api/transcriptions/export?format=csv|json`
- **Signal Discovery & Live Browse**: `GET /api/discovery/signals`, `PATCH /api/discovery/signals/:id`, `POST /api/discovery/signals/:id/promote`, `POST /api/discovery/config`, `POST /api/discovery/start/:deviceId`, `POST /api/discovery/stop/:deviceId`, `POST /api/discovery/listen`, `POST /api/discovery/listen/stop`, `POST /api/discovery/browse`, `POST /api/discovery/browse/stop`, `POST /api/discovery/clear`
- **ISM / Sensors (`rtl_433`)**: `GET /api/ism/sensors`, `DELETE /api/ism/sensors/:id`, `POST /api/ism/sensors/clear`
- **Scheduler**: `GET /api/schedules`, `POST /api/schedules`, `PATCH /api/schedules/:id`, `POST /api/schedules/:id/stop`, `DELETE /api/schedules/:id`
- **Settings**: `GET /api/settings`, `PATCH /api/settings`
- **WebSocket Hub**: `ws://<host>:3000/ws?role=ui|dsp|stt`
