#!/usr/bin/env python3
"""
CivicMesh Multi-Tuner SoapySDR DSP Worker.

Features:
- Safe SoapySDR device discovery and non-fatal USB claiming/release
- Hybrid multi-tuner passband planning (parked wideband multichannel + window-scan fallback)
- Vectorized overlap-save FFT channelizer (complex64) with exact phase continuity
- Continuous NFM (atan2 + 75us de-emphasis) & AM demodulation + 300-3400 Hz voice bandpass
- Adaptive 25th-percentile rolling noise-floor squelch with open/close hysteresis & hangtime
- 500 ms circular pre-trigger RAM ring buffer so first syllables are never clipped
- Spectral flatness / tone-concentration / ZCR CW (Morse ID) rejection
- Async MP3 encoding (<Label>_<YYYYMMDD>_<HHMMSS>_<FreqHz>.mp3) + 16 kHz mono WAV queue output
- Live WebSocket telemetry (~5 Hz) and zero-restart hot reload from Node.js control plane
"""

import argparse
import asyncio
import base64
import fcntl
import gc
import glob
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import soundfile as sf
from scipy import fft as sp_fft
from scipy import signal as sp_signal

from lora_decoder import detect_lora_chirp_iq, decode_lora_iq_auto
from rtl433_pipe import RTL433_BIN, Rtl433Pipe, classify_ism_category, summarize_ism_packet, probe_rtl433_iq

try:
    import SoapySDR
    from SoapySDR import SOAPY_SDR_CF32, SOAPY_SDR_RX
except Exception as exc:  # pragma: no cover
    SoapySDR = None
    SOAPY_SDR_CF32 = None
    SOAPY_SDR_RX = None
    _SOAPY_IMPORT_ERR = exc
else:
    _SOAPY_IMPORT_ERR = None

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None

from db_client import DBClient, utc_now_iso
from planner import PassbandWindow, TunerPlan, build_tuner_plans

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE_DIR = os.path.join(APP_ROOT, "data", "queue")
RECORDINGS_DIR = os.path.join(APP_ROOT, "data", "recordings")
LOG_DIR = os.path.join(APP_ROOT, "logs")
AUDIO_RATE = 16_000
MULTIMON_RATE = 22_050
DSD_RATE = 48_000
MULTIMON_BIN = shutil.which("multimon-ng") or (
    "/usr/local/bin/multimon-ng" if os.path.exists("/usr/local/bin/multimon-ng") else None
)
DSD_FME_BIN = shutil.which("dsd-fme") or (
    "/usr/local/bin/dsd-fme" if os.path.exists("/usr/local/bin/dsd-fme") else None
)
DIGITAL_TEXT_MODES = {"pocsag", "aprs", "eas", "cw"}
LORA_MODES = {"lora", "meshtastic", "meshcore", "lorawan", "cdp"}
ISM_MODES = {"ism"}
FSK_DATA_MODES = {"pocsag", "aprs", "eas"} | LORA_MODES | ISM_MODES
NXDN_MODES = {"nxdn", "nxdn48", "nxdn96"}
DIGITAL_VOICE_MODES = {"dmr", "p25", "nxdn", "nxdn48", "nxdn96", "ysf", "dstar", "digital"}
ANALOG_VOICE_MODES = {"nfm", "fm", "am", "usb", "lsb"}
ANALOG_VOICE_FFMPEG_AF = (
    "highpass=f=280,"
    "lowpass=f=3200,"
    "afftdn=nf=-25:tn=1,"
    "compand=attacks=0.01:decays=0.15:points=-80/-80|-38/-52|-28/-28|0/0:gain=0,"
    "afade=t=in:ss=0:d=0.06"
)
DIGITAL_VOICE_FFMPEG_AF = "highpass=f=280,lowpass=f=3200,afade=t=in:ss=0:d=0.05"


def _persist_ism_packet(
    db: DBClient,
    event_callback: Optional[Any],
    pkt: Dict[str, Any],
    freq_hz_fallback: int,
) -> Optional[Dict[str, Any]]:
    """Save an rtl_433 JSON packet into ism_sensors and broadcast over WebSocket."""
    try:
        sensor_key, sensor_id, ch, summary = summarize_ism_packet(pkt)
        cat = classify_ism_category(pkt)
        f_hz = int(round(float(pkt["freq"]) * 1e6)) if pkt.get("freq") else int(freq_hz_fallback)
        rssi = float(pkt["rssi"]) if pkt.get("rssi") is not None else None
        snr = float(pkt["snr"]) if pkt.get("snr") is not None else None
        row = db.upsert_ism_sensor(
            sensor_key=sensor_key,
            model=str(pkt.get("model") or "Unknown"),
            sensor_id=sensor_id,
            channel=ch,
            category=cat,
            freq_hz=f_hz,
            protocol=str(pkt.get("protocol") or ""),
            modulation=str(pkt.get("mod") or ""),
            rssi_db=rssi,
            snr_db=snr,
            summary=summary,
            payload_json=json.dumps(pkt),
        )
        row["payload"] = pkt
        if event_callback:
            event_callback({"type": "ism_sensor_reading", "sensor": row})
        return row
    except Exception as exc:
        log.debug("Failed persisting ISM packet: %s", exc)
        return None


def resolve_gate_policy(modulation: str) -> str:
    """Map channel modulation to one of four RF gate policies:
    'analog_voice', 'cw', 'fsk_data', or 'digital_voice'."""
    m = (modulation or "nfm").lower()
    if m in DIGITAL_VOICE_MODES:
        return "digital_voice"
    if m == "cw":
        return "cw"
    if m in FSK_DATA_MODES:
        return "fsk_data"
    return "analog_voice"

# 38 Standard EIA CTCSS / PL Tones (Hz)
CTCSS_TONES = np.array(
    [
        67.0, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5, 94.8,
        97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3, 131.8,
        136.5, 141.3, 146.2, 151.4, 156.7, 162.2, 167.9, 173.8, 179.9, 186.2,
        192.8, 203.5, 210.7, 218.1, 225.7, 233.6, 241.8, 250.3,
    ],
    dtype=np.float64,
)


def detect_ctcss_tone(raw_fm: np.ndarray, fs: float) -> Optional[float]:
    """Fast vectorized DFT detector for standard 38 EIA CTCSS/PL tones (67.0-250.3 Hz)
    on pre-bandpass FM discriminator output."""
    if raw_fm.size < int(fs * 0.12):
        return None
    decim = max(1, int(round(fs / 2000.0)))
    n_blocks = raw_fm.size // decim
    if n_blocks < 160:
        return None
    # Boxcar decimate to ~2 kHz (Nyquist 1 kHz >> 250.3 Hz)
    y = raw_fm[: n_blocks * decim].reshape(n_blocks, decim).mean(axis=1)
    y = y - float(np.mean(y))
    fs_d = fs / float(decim)
    win = np.hanning(y.size)
    yw = y * win

    # Compute exact DFT projection at all 38 CTCSS frequencies
    t = np.arange(y.size, dtype=np.float64) / fs_d
    # Matrix (38, N) complex projection
    phases = -2.0 * np.pi * CTCSS_TONES[:, None] * t[None, :]
    proj = np.abs(np.cos(phases) @ yw + 1j * (np.sin(phases) @ yw))
    powers = proj * proj
    pk_idx = int(np.argmax(powers))
    pk_pow = float(powers[pk_idx])

    # Compare against total energy in sub-audible 60-260 Hz band
    spec = np.abs(np.fft.rfft(yw)) ** 2
    freqs = np.fft.rfftfreq(y.size, d=1.0 / fs_d)
    sub_mask = (freqs >= 60.0) & (freqs <= 260.0)
    sub_total = float(np.sum(spec[sub_mask])) + 1e-12
    tone_ratio = pk_pow / sub_total

    # Require dominant narrowband PL tone (>38% of 60-260 Hz energy) and non-trivial amplitude
    rms_tone = math.sqrt(pk_pow) / (0.5 * float(np.sum(win)) + 1e-9)
    if tone_ratio >= 0.38 and rms_tone >= 0.03:
        return float(CTCSS_TONES[pk_idx])
    return None


def resample_poly_1d(sig: np.ndarray, src_fs: float, dst_fs: float) -> np.ndarray:
    """Bandlimited polyphase resampler for continuous 4FSK/C4FM discriminator streams (zero chunk-edge glitches)."""
    if sig.size == 0:
        return np.empty(0, dtype=np.float32)
    if abs(src_fs - dst_fs) < 1.0:
        return sig.astype(np.float32, copy=False)
    s_i = max(1, int(round(src_fs)))
    d_i = max(1, int(round(dst_fs)))
    g = math.gcd(s_i, d_i)
    up, down = d_i // g, s_i // g
    if up > 256 or down > 256:
        ratio = dst_fs / src_fs
        up = max(1, int(round(ratio * 128)))
        down = 128
        g2 = math.gcd(up, down)
        up //= g2
        down //= g2
    return sp_signal.resample_poly(sig.astype(np.float64, copy=False), up, down).astype(np.float32)


def resample_linear_1d(sig: np.ndarray, src_fs: float, dst_fs: float) -> np.ndarray:
    if sig.size == 0:
        return np.empty(0, dtype=np.float32)
    if abs(src_fs - dst_fs) < 1.0:
        return sig.astype(np.float32, copy=False)
    n_in = sig.size
    target_n = max(1, int(round(n_in * dst_fs / src_fs)))
    x_new = np.linspace(0.0, n_in - 1.0, target_n, dtype=np.float64)
    idx0 = x_new.astype(np.intp)
    idx1 = np.minimum(idx0 + 1, n_in - 1)
    frac = x_new - idx0
    return (sig[idx0] * (1.0 - frac) + sig[idx1] * frac).astype(np.float32)


def run_multimon_ng(mode: str, audio_22k: np.ndarray) -> Tuple[str, str]:
    """Decode POCSAG/FLEX, APRS (AFSK1200), NOAA EAS/SAME, or CW via multimon-ng raw 22050 Hz stdin.
    Returns (decoded_text, decoder_label)."""
    if not MULTIMON_BIN:
        return f"[multimon-ng not installed on host for {mode}]", f"multimon-ng ({mode})"
    if audio_22k.size < 1000:
        return "", f"multimon-ng ({mode})"

    mode_l = mode.lower()
    args = [MULTIMON_BIN, "-t", "raw", "-q"]
    if mode_l == "pocsag":
        args.extend(["-e", "-u", "-a", "POCSAG512", "-a", "POCSAG1200", "-a", "POCSAG2400", "-a", "FLEX"])
    elif mode_l == "aprs":
        args.extend(["-A", "-a", "AFSK1200"])
    elif mode_l == "eas":
        args.extend(["-a", "EAS"])
    elif mode_l == "cw":
        args.extend(["-a", "MORSE_CW"])
    else:
        return "", f"multimon-ng ({mode_l})"
    args.append("-")

    # Normalize & convert float32 -> signed 16-bit LE PCM
    peak = float(np.max(np.abs(audio_22k)) + 1e-9)
    scaled = np.clip(audio_22k / max(peak, 0.25) * 0.85, -1.0, 1.0)
    pcm16 = (scaled * 32767.0).astype("<i2").tobytes()

    try:
        proc = subprocess.run(
            args,
            input=pcm16,
            capture_output=True,
            timeout=15,
            check=False,
        )
        raw_out = proc.stdout.decode("utf-8", "replace")
        lines = []
        seen = set()
        for line in raw_out.splitlines():
            clean = line.strip()
            if not clean:
                continue
            if clean.startswith("Enabled demodulators:") or clean.startswith("multimon-ng"):
                continue
            if clean not in seen:
                seen.add(clean)
                lines.append(clean)
        return "\n".join(lines), f"multimon-ng ({mode_l})"
    except Exception as exc:
        log.warning("multimon-ng (%s) error: %s", mode_l, exc)
        return f"[multimon-ng error: {exc}]", f"multimon-ng ({mode_l})"


def decode_detected_cw_or_dtmf(audio_16k: np.ndarray, cw_metrics: Dict[str, Any]) -> Tuple[str, str]:
    """Attempt to decode a detected CW/tone burst via multimon-ng (narrowband-filtered MORSE_CW + full-band DTMF)
    instead of discarding it blindly or sending it to Whisper."""
    peak_hz = float(cw_metrics.get("peak_freq_hz") or 800.0)
    if not MULTIMON_BIN or audio_16k.size < 2000:
        return f"[CW/Tone Filtered — {peak_hz:.0f} Hz]", "tone-detector"

    audio_22k = resample_linear_1d(audio_16k, AUDIO_RATE, MULTIMON_RATE)
    results: List[str] = []
    decoders_used: List[str] = []

    # 1. Narrowband-filter around detected tone peak (+/- 120 Hz) to strip FM hiss before MORSE_CW
    try:
        lo = max(250.0, peak_hz - 120.0)
        hi = min(3400.0, peak_hz + 120.0)
        if hi > lo + 40.0 and audio_22k.size > 64:
            sos = sp_signal.butter(4, [lo, hi], btype="bandpass", fs=MULTIMON_RATE, output="sos")
            cw_clean = sp_signal.sosfiltfilt(sos, audio_22k).astype(np.float32)
        else:
            cw_clean = audio_22k
        cw_txt, _ = run_multimon_ng("cw", cw_clean)
        # Filter out pure punctuation/noise artifacts; keep meaningful alphanumeric Morse decodes
        cw_clean_txt = cw_txt.replace("MORSE_CW:", "").strip()
        alnum_count = sum(ch.isalnum() for ch in cw_clean_txt)
        if alnum_count >= 2:
            results.append(f"[CW {peak_hz:.0f} Hz] {cw_clean_txt}")
            decoders_used.append("cw")
    except Exception as exc:
        log.debug("CW decode attempt skipped: %s", exc)

    # 2. Check full-band audio for DTMF digits
    try:
        peak = float(np.max(np.abs(audio_22k)) + 1e-9)
        pcm16 = (np.clip(audio_22k / max(peak, 0.25) * 0.85, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        proc = subprocess.run(
            [MULTIMON_BIN, "-t", "raw", "-q", "-a", "DTMF", "-"],
            input=pcm16,
            capture_output=True,
            timeout=10,
            check=False,
        )
        dtmf_digits = []
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            m = re.search(r"DTMF:\s*([0-9A-D#*])", line)
            if m:
                dtmf_digits.append(m.group(1))
        if dtmf_digits:
            results.append(f"[DTMF] {''.join(dtmf_digits)}")
            decoders_used.append("dtmf")
    except Exception as exc:
        log.debug("DTMF decode attempt skipped: %s", exc)

    if results:
        return " | ".join(results), f"multimon-ng ({'+'.join(decoders_used)})"
    return f"[Tone/CW Filtered — {peak_hz:.0f} Hz (no Morse/DTMF decoded)]", "tone-detector"


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_DSD_SYNC_TOKEN_RE = re.compile(
    r"Sync:\s*[+-]|\bDMR\b|\bSLOT\s*[12]\b|BS\s+(?:DATA|VOICE)|MS\s+(?:DATA|VOICE)|\bCACH\b|\bCSBK\b|\bPI\s+Header\b"
    r"|\bP25p[12]\b|\bP25\b|\bNAC\s*[\[:=]|\bLDU[12]\b|\bHDU\b|\bTDU\b|\bTSDU\b"
    r"|\bNXDN(?:48|96)?\b|\bRAN\s*[:=]?\s*\d+|\bVCALL\b|\bDCALL\b|\bSCCH\b|\bFACCH\b|\bSACCH\b"
    r"|\bYSF\b|\bFusion\b|\bDG-ID\b|\bFICH\b"
    r"|\bD-?STAR\b|\bRPT[12]:|\bMY:\s*[A-Z0-9]"
    r"|\bEDACS\b|\bProVoice\b|\bdPMR\b|\bX2-TDMA\b|\bM17\b",
    re.I,
)


def merge_site_info(prev: Optional[Dict[str, Any]], nxt: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Merge newly decoded dsd-fme site/control-channel fields into accumulated state for a frequency."""
    if not nxt:
        return prev
    if not prev:
        return dict(nxt)
    out = dict(prev)
    # Scalar fields: prefer non-empty new values, keeping previously discovered ones
    for k in (
        "protocol", "system_type", "cc", "nac", "ran", "wacn", "sys_id", "net_id",
        "rfss", "site_id", "area", "category", "rest_lsn", "callsign",
    ):
        if nxt.get(k) not in (None, "", 0) or (k in ("cc", "ran", "rfss", "site_id", "rest_lsn", "area") and nxt.get(k) is not None):
            out[k] = nxt[k]
    out["is_control_channel"] = bool(prev.get("is_control_channel") or nxt.get("is_control_channel"))
    out["ras"] = bool(prev.get("ras") or nxt.get("ras"))
    out["encrypted"] = bool(prev.get("encrypted") or nxt.get("encrypted"))

    # Merge deduplicated list fields cleanly
    for lk, cap in (("slots", 4), ("talkgroups", 10), ("sources", 10), ("frequencies", 12), ("neighbors", 10)):
        merged: List[Any] = list(prev.get(lk) or [])
        for item in (nxt.get(lk) or []):
            if item not in merged:
                merged.append(item)
        out[lk] = merged[:cap]

    out["summary"] = format_site_summary(out)
    return out


def format_site_summary(si: Dict[str, Any]) -> str:
    """Build a compact 1-line control-channel / site summary string."""
    parts: List[str] = []
    sys_t = si.get("system_type") or si.get("protocol") or ""
    if sys_t:
        parts.append(str(sys_t))
    if si.get("wacn"):
        parts.append(f"WACN:{si['wacn']}")
    if si.get("sys_id"):
        parts.append(f"Sys:{si['sys_id']}")
    if si.get("net_id") is not None:
        parts.append(f"Net:{si['net_id']}")
    if si.get("rfss") is not None:
        parts.append(f"RFSS:{si['rfss']}")
    if si.get("site_id") is not None:
        parts.append(f"Site:{si['site_id']}")
    if si.get("area") is not None:
        parts.append(f"Area:{si['area']}")
    if si.get("nac"):
        parts.append(f"NAC:{si['nac']}")
    elif si.get("cc") is not None:
        parts.append(f"CC:{si['cc']}")
    elif si.get("ran") is not None:
        parts.append(f"RAN:{si['ran']}")
    if si.get("rest_lsn") is not None:
        parts.append(f"Rest:{si['rest_lsn']}")
    if si.get("callsign"):
        parts.append(f"ID:{si['callsign']}")
    if si.get("ras"):
        parts.append("RAS")
    if si.get("talkgroups"):
        parts.append(f"TG:{si['talkgroups'][0]}")
    if si.get("encrypted"):
        parts.append("ENC")
    return " · ".join(parts)


def parse_dsd_metadata(log_text: str, mode: str) -> Tuple[str, bool, str, bool, Optional[Dict[str, Any]]]:
    """Parse dsd-fme console logs for protocol, TG/SRC/CC/NAC/RAN/Callsign, encryption, REAL RF sync,
    and structured trunking control-channel site data (DMR TIII/Cap+/Con+/XPT, P25, NXDN, EDACS, YSF, D-STAR)."""
    clean = _ANSI_RE.sub("", log_text or "")
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    # Ignore startup banner, audio setup, and EOF summary footer lines so silence NEVER triggers false sync!
    ignore_prefixes = (
        "Build Version:",
        "MBElib Version:",
        "Decoding ",
        "Writing + Appending",
        "Writing ",
        "Audio In",
        "Audio Out",
        "Output ",
        "End of ",
        "Total ",
        "Exiting",
        "Assuming ",
        "Setting ",
        "Disabling ",
        "Enabling ",
        "Demodulating ",
        "Synthesizing ",
        "WAV ",
        "Using ",
        "Notice:",
        "Use -x",
        "█",
        "╚",
    )
    body_lines = [
        ln for ln in lines
        if not any(ln.startswith(pfx) for pfx in ignore_prefixes)
        and "██" not in ln
        and "══" not in ln
    ]
    body = "\n".join(body_lines)
    had_sync = bool(body and _DSD_SYNC_TOKEN_RE.search(body))

    mode_norm = (mode or "digital").lower()
    if mode_norm == "nxdn":
        proto = "NXDN48"
    elif mode_norm in ("nxdn48", "nxdn96"):
        proto = mode_norm.upper()
    else:
        proto = mode_norm.upper()
    if had_sync:
        if re.search(r"\bdPMR\b", body, re.I):
            proto = "dPMR"
        elif re.search(r"\bDMR\b|\bSLOT\s*[12]\b|BS\s+(?:DATA|VOICE)|MS\s+(?:DATA|VOICE)|\bCACH\b|\bCSBK\b|\bSLCO\b|\bC_ALOHA|\bCap\+|\bCon\+|\bTIII\b", body, re.I):
            proto = "DMR"
        elif re.search(r"\bP25p2\b", body, re.I):
            proto = "P25p2"
        elif re.search(r"\bP25p1\b|\bP25\b|\bNAC\s*[\[:=]|\bLDU[12]\b|\bHDU\b|\bTDU\b|\bTSDU\b|\bNET_STS\b", body, re.I):
            proto = "P25"
        elif re.search(r"\bNXDN96\b", body, re.I):
            proto = "NXDN96"
        elif re.search(r"\bNXDN48\b", body, re.I):
            proto = "NXDN48"
        elif re.search(r"\bNXDN\b|\bRAN\s*[:=]?\s*\d+|\bSCCH\b|\bFACCH\b|\bSACCH\b|\bVCALL\b|\bIDAS\b", body, re.I):
            proto = "NXDN96" if mode_norm == "nxdn96" else "NXDN48"
        elif re.search(r"\bYSF\b|\bFusion\b|\bDG-ID\b|\bFICH\b", body, re.I):
            proto = "YSF"
        elif re.search(r"\bD-?STAR\b|\bRPT[12]:", body, re.I):
            proto = "D-STAR"
        elif re.search(r"\bProVoice\b", body, re.I):
            proto = "ProVoice"
        elif re.search(r"\bEDACS\b", body, re.I):
            proto = "EDACS"
        elif re.search(r"\bX2-TDMA\b", body, re.I):
            proto = "X2-TDMA"
        elif re.search(r"\bM17\b", body, re.I):
            proto = "M17"

    parts: List[str] = [proto]

    # Color Code / NAC / RAN
    m_nac = re.search(r"\bNAC\s*[\[:=]\s*([0-9A-Fa-f]{2,4})", body)
    m_cc = re.search(r"\b(?:CC|Color\s*Code)\s*[:=]\s*(\d+)", body, re.I)
    m_ran = re.search(r"\bRAN\s*[:=]?\s*(\d+)", body)
    nac_val = m_nac.group(1).upper() if m_nac else None
    cc_val = int(m_cc.group(1)) if m_cc else None
    ran_val = int(m_ran.group(1)) if m_ran else None
    if nac_val:
        parts.append(f"NAC:{nac_val}")
    elif cc_val is not None:
        parts.append(f"CC:{cc_val}")
    elif ran_val is not None:
        parts.append(f"RAN:{ran_val}")

    # TDMA Slot (DMR)
    slots = sorted(set(re.findall(r"\bSlot\s*([12])\b", body, re.I)))
    if slots:
        parts.append(f"S{'/'.join(slots)}")

    # Talkgroup (prefer non-zero)
    tgs_all = [t for t in re.findall(r"\b(?:TGT|Dst/TG|TG|Group(?:\s*ID)?)\s*[:=]\s*(\d+)", body, re.I) if t != "0"]
    tgs_uniq: List[str] = []
    for t in tgs_all:
        if t not in tgs_uniq:
            tgs_uniq.append(t)
    if tgs_uniq:
        parts.append(f"TG:{tgs_uniq[0]}")

    # Source radio ID / RID (prefer non-zero)
    srcs_all = [s for s in re.findall(r"\b(?:SRC|Src|Source|RID|Unit(?:\s*ID)?)\s*[:=]\s*(\d+)", body, re.I) if s != "0"]
    srcs_uniq: List[str] = []
    for s in srcs_all:
        if s not in srcs_uniq:
            srcs_uniq.append(s)
    if srcs_uniq:
        parts.append(f"RID:{srcs_uniq[0]}")

    # Validate whether at least one real NXDN SACCH / FACCH / SCCH / CAC frame passed CRC
    # (explicitly rejecting IDLE, [FF] filler bytes, CRC/FEC ERR lines, and bare PF X/4 false-sync noise)
    valid_nxdn_frame = False
    for ln in body_lines:
        if re.search(r"(?:CRC|FEC)\s+ERR|\bIDLE\b|\[FF\]", ln, re.I):
            continue
        if re.search(
            r"\b(?:SACCH|FACCH[123]?|SCCH|CAC)\b.*(?:\bRAN\s*[:=]?\s*\d+|\bVCALL\b|\bDCALL\b|\bTX_REL\b|\b(?:TGT|TG|SRC|RID|Group|Unit)\s*[:=]\s*[1-9]\d*|Sys\s+Code|Site\s+Code|Station\s+ID|Location\s+Information|Voice\s+Call|Data\s+Call)"
            r"|\b(?:VCALL|DCALL|TX_REL)\b.*(?:\b(?:TGT|TG|SRC|RID|Group|Unit)\s*[:=]\s*[1-9]\d*|\bRAN\s*[:=]?\s*\d+)"
            r"|\bLocation\s+Information\s*-\s*Cat:"
            r"|NXDN\s+Digital\s+Station\s+ID:",
            ln,
            re.I,
        ):
            valid_nxdn_frame = True
            break

    # Callsigns / Station IDs (P25, NXDN, D-STAR, YSF)
    callsign: Optional[str] = None
    m_cs = (
        re.search(r"NXDN\s+Digital\s+Station\s+ID:\s*([A-Z0-9/_-]{3,16})", body, re.I)
        or re.search(r"Station\s+ID:\s*([A-Z0-9/_-]{3,16})", body, re.I)
        or re.search(r"\bMY:\s*([A-Z0-9/_-]{3,12})", body)
    )
    if m_cs:
        callsign = m_cs.group(1).strip()
        parts.append(f"ID:{callsign}")

    # Encryption indicators (note: P25 ALG 80 / 00 is clear/unencrypted)
    is_encrypted = bool(
        re.search(
            r"\bEncrypted\b|\bENC\s+(?:PDU|Header|Voice|LO)\b|\bALG(?:\s+ID)?:\s*(?!00\b|80\b)[0-9A-Fa-f]{2}\b|\b(?:Basic|Enhanced)\s+Privacy\b|\bScrambler\b",
            body,
            re.I,
        )
    )

    # ---- Structured Trunked Control-Channel & Site Identity Extraction ----
    site_info: Optional[Dict[str, Any]] = None
    if had_sync:
        system_type = proto
        is_cc = False
        wacn: Optional[str] = None
        sys_id: Optional[str] = None
        net_id: Optional[int] = None
        rfss: Optional[int] = None
        site_id: Optional[str] = None
        area: Optional[str] = None
        category: Optional[str] = None
        rest_lsn: Optional[int] = None
        ras = bool(re.search(r"\{RAS\b|CRC/\(RAS\)|RAS\s+Key", body, re.I))
        freqs: List[str] = []
        neighbors: List[str] = []

        # 1. DMR Tier III / Capacity Max
        m_tiii = re.search(
            r"(?:C_ALOHA_SYS_PARMS|SLC_C_SYS_PARMS|SLC_P_SYS_PARMS)\s*:\s*([^;]+);\s*Net\s*ID:\s*(\d+);\s*Site\s*ID:\s*([0-9.]+)(?:;\s*Cat:\s*([^;]+))?",
            body,
            re.I,
        )
        m_tiii_tag = re.search(r"\bTIII\s+([A-Za-z]+):(\d+)-([0-9.]+);([0-9A-Fa-f]{3,6})", body)
        m_tiii_sys = re.search(r"\bSYS:\s*([0-9A-Fa-f]{2,6})\b", body, re.I)
        if m_tiii:
            is_capmax = bool(re.search(r"\bCapacity\s+Max\b", body, re.I))
            system_type = f"DMR {'CapMax' if is_capmax else 'TIII'} ({m_tiii.group(1).strip()})"
            net_id = int(m_tiii.group(2))
            site_id = m_tiii.group(3).strip()
            if m_tiii.group(4):
                category = m_tiii.group(4).strip()
            if m_tiii_sys:
                sys_id = m_tiii_sys.group(1).upper()
            is_cc = True
        elif m_tiii_tag:
            system_type = f"DMR TIII ({m_tiii_tag.group(1).strip()})"
            net_id = int(m_tiii_tag.group(2))
            site_id = m_tiii_tag.group(3).strip()
            sys_id = m_tiii_tag.group(4).upper()
            is_cc = True

        # 2. DMR Connect Plus (Con+)
        m_conp = re.search(r"Connect\s+Plus\s+(Control|Traffic)\s+Channel\s*-\s*Net\s*ID:\s*(\d+)\s+Site\s*ID:\s*(\d+)", body, re.I)
        if m_conp:
            system_type = f"DMR Con+ ({m_conp.group(1)})"
            net_id = int(m_conp.group(2))
            site_id = m_conp.group(3)
            is_cc = is_cc or (m_conp.group(1).lower() == "control")
        elif re.search(r"\bCon\+\b", body):
            system_type = "DMR Con+"
            is_cc = True

        # 3. DMR Capacity Plus (Cap+)
        m_capp_site = re.search(r"Capacity\s+Plus\s+Site:\s*(\d+)\s*-\s*Rest\s+LSN:\s*(\d+)", body, re.I)
        m_rest = re.search(r"Rest\s+LSN(?:\s+Change)?:\s*(\d+)", body, re.I)
        if m_capp_site:
            system_type = "DMR Cap+"
            site_id = m_capp_site.group(1)
            rest_lsn = int(m_capp_site.group(2))
            is_cc = True
        elif re.search(r"\bCap\+\b|Capacity\s+Plus", body, re.I):
            system_type = "DMR Cap+"
            if m_rest:
                rest_lsn = int(m_rest.group(1))
            is_cc = True

        # 4. Hytera XPT
        if re.search(r"\bXPT\b", body):
            system_type = "Hytera XPT"
            is_cc = True

        # 5. P25 Phase 1 / Phase 2 Trunked Control Channel
        m_p25_hdr = re.search(r"P25p([12])\s*-\s*([0-9A-Fa-f]{5}):([0-9A-Fa-f]{3}):([0-9A-Fa-f]{3});\s*RFSS:\s*(\d+)\s+SITE:\s*(\d+)", body)
        m_net_sts = re.search(r"NET_STS:\s*([0-9A-Fa-f]{4,5}):([0-9A-Fa-f]{2,4}):(\d+)\.(\d+)", body)
        m_wacn = re.search(r"WACN:\s*([0-9A-Fa-f]{4,6})", body, re.I)
        m_sys_h = re.search(r"\b(?:SYS|SYSID)\s*[:=]\s*([0-9A-Fa-f]{2,5})", body, re.I)
        m_rfss = re.search(r"\bRFSS\s*[:=]\s*(\d+)", body, re.I)
        m_p25_site = re.search(r"\bSITE\s*[:=]\s*(\d+)", body, re.I)
        if m_p25_hdr:
            system_type = f"P25p{m_p25_hdr.group(1)} Trunked"
            wacn = m_p25_hdr.group(2).upper()
            sys_id = m_p25_hdr.group(3).upper()
            nac_val = nac_val or m_p25_hdr.group(4).upper()
            rfss = int(m_p25_hdr.group(5))
            site_id = m_p25_hdr.group(6)
            is_cc = True
        elif m_net_sts:
            system_type = "P25 Trunked CC"
            wacn = m_net_sts.group(1).upper()
            sys_id = m_net_sts.group(2).upper()
            rfss = int(m_net_sts.group(3))
            site_id = m_net_sts.group(4)
            is_cc = True
        else:
            if m_wacn:
                wacn = m_wacn.group(1).upper()
                is_cc = True
            if m_sys_h and proto.startswith("P25"):
                sys_id = m_sys_h.group(1).upper()
                is_cc = True
            if m_rfss:
                rfss = int(m_rfss.group(1))
                is_cc = True
            if m_p25_site and site_id is None:
                site_id = m_p25_site.group(1)
            if proto.startswith("P25") and re.search(r"\bTSDU\b|\bTSBK\b|RFSS_STS|NET_STS|ADJ_STS|IDEN_UP", body, re.I):
                system_type = f"{proto} Control Ch"
                is_cc = True

        # 6. NXDN48 / NXDN96 Type-C Trunked & IDAS
        m_nxdn_loc = re.search(r"Location\s+Information\s*-\s*Cat:\s*([^-]+)-\s*Sys\s+Code:\s*(\d+)\s*-\s*Site\s+Code\s*:?\s*(\d+)", body, re.I)
        m_nxdn_sys = re.search(r"Sys\s+Code:\s*(\d+)", body, re.I)
        m_nxdn_site = re.search(r"Site\s+Code\s*:?\s*(\d+)", body, re.I)
        m_idas = re.search(r"IDAS\s*-\s*Area:\s*(\d+)", body, re.I)
        m_loc_id = re.search(r"Location\s+ID\s*\[([0-9A-Fa-f]{4,8})\]", body, re.I)
        if m_nxdn_loc:
            system_type = f"{proto} Type-C Trunked"
            category = m_nxdn_loc.group(1).strip()
            sys_id = m_nxdn_loc.group(2)
            site_id = m_nxdn_loc.group(3)
            is_cc = True
        else:
            if m_nxdn_sys and not sys_id:
                sys_id = m_nxdn_sys.group(1)
                is_cc = True
            if m_nxdn_site and site_id is None:
                site_id = m_nxdn_site.group(1)
                is_cc = True
            if m_idas:
                system_type = f"{proto} IDAS"
                area = m_idas.group(1)
                is_cc = True
            if m_loc_id and not sys_id:
                sys_id = f"Loc:{m_loc_id.group(1).upper()}"
                is_cc = True

        # 7. EDACS
        m_edacs = re.search(r"AFS:\s*([0-9-]+).*?LCN:\s*(\d+);\s*Site:\s*(\d+)", body, re.I)
        if m_edacs:
            system_type = "EDACS Trunked"
            site_id = m_edacs.group(3)
            rest_lsn = int(m_edacs.group(2))
            is_cc = True

        # 8. Announced Channel / Neighbor Frequencies (MHz)
        for fm in re.findall(r"(?:Frequency|Freq|LCN\s*\[\d+\])\s*[:\[]?\s*(\d{2,4}\.\d{3,6})\s*\]?\s*MHz", body, re.I):
            try:
                f_mhz = float(fm)
                if 25.0 <= f_mhz <= 1300.0:
                    f_str = f"{f_mhz:.4f}"
                    if f_str not in freqs:
                        freqs.append(f_str)
            except ValueError:
                pass

        # 9. Adjacent / Neighbor Sites (DMR Cap+, XPT, NXDN, P25)
        for m_adj in re.finditer(r"Site:\s*(\d+)\s+Rest:\s*(\d+)", body):
            nb = f"Site {m_adj.group(1)} (Rest {m_adj.group(2)})"
            if nb not in neighbors:
                neighbors.append(nb)
        for m_adj in re.finditer(r"Site:(\d+)\s+Free:(\d+)", body):
            nb = f"Site {m_adj.group(1)} (Free {m_adj.group(2)})"
            if nb not in neighbors:
                neighbors.append(nb)
        for m_adj in re.finditer(r"Adjacent\s+Information\s*-\s*Cat:\s*([^-]+)-\s*Sys\s+Code:\s*(\d+)\s*-\s*Site\s+Code\s*:?\s*(\d+)", body, re.I):
            nb = f"Sys {m_adj.group(2)} Site {m_adj.group(3)}"
            if nb not in neighbors:
                neighbors.append(nb)
        for m_adj in re.finditer(r"Site\s+ID\s*\[[0-9A-Fa-f]+\]\[(\d+)\].*?(?:CC\s+)?LCN\s*\[(\d+)\]", body, re.I):
            nb = f"Site {int(m_adj.group(1))} (LCN {int(m_adj.group(2))})"
            if nb not in neighbors:
                neighbors.append(nb)

        # Fallback DMR control-channel hint when BS DATA / CACH / CSBK is continuously active
        if not is_cc and proto == "DMR" and re.search(r"\bBS\s+DATA\b|\bCSBK\b|\bC_BCAST\b", body, re.I):
            system_type = "DMR Data / BS"

        site_info = {
            "protocol": proto,
            "system_type": system_type,
            "is_control_channel": is_cc,
            "cc": cc_val,
            "nac": nac_val,
            "ran": ran_val,
            "wacn": wacn,
            "sys_id": sys_id,
            "net_id": net_id,
            "rfss": rfss,
            "site_id": site_id,
            "area": area,
            "category": category,
            "rest_lsn": rest_lsn,
            "ras": ras,
            "callsign": callsign,
            "slots": slots,
            "talkgroups": tgs_uniq[:8],
            "sources": srcs_uniq[:8],
            "frequencies": freqs[:12],
            "neighbors": neighbors[:10],
            "encrypted": is_encrypted,
            "valid_nxdn_frame": valid_nxdn_frame,
        }
        site_info["summary"] = format_site_summary(site_info)

    meta_summary = (site_info["summary"] if (site_info and site_info.get("summary") and site_info["summary"] != proto) else (" ".join(parts) if len(parts) > 1 else ""))
    return meta_summary, is_encrypted, proto, had_sync, site_info


def run_dsd_fme(
    mode: str,
    raw_48k: Optional[np.ndarray],
    bandwidth_hz: int = 12500,
    freq_hz: Optional[float] = None,
    context: str = "",
    invert_polarity: bool = False,
) -> Tuple[Optional[np.ndarray], str, bool, str, bool, Optional[Dict[str, Any]]]:
    """
    Decode digital voice & trunked control-channel site data (DMR, P25, NXDN48/96, YSF, D-STAR, EDACS)
    from 48 kHz DC-coupled FM discriminator audio via dsd-fme (-o null -w <wav>).
    Returns (voice_16k_or_none, meta_summary, is_encrypted, detected_proto, had_sync, site_info).
    """
    mode_l = (mode or "digital").lower()
    if mode_l == "nxdn":
        mode_l = "nxdn48"
    if not DSD_FME_BIN:
        return None, "", False, mode_l.upper(), False, None
    if raw_48k is None or raw_48k.size < int(DSD_RATE * 0.2):
        return None, "", False, mode_l.upper(), False, None

    flag_attempts: List[List[str]]
    if mode_l == "dmr":
        flag_attempts = [["-fs", "-xr"]] if invert_polarity else [["-fs"]]
    elif mode_l == "p25":
        flag_attempts = [["-ft"], ["-f1"]]
    elif mode_l == "nxdn48":
        # NEXEDGE 4800 (2400 baud / 6.25 kHz): -fi normal polarity; only add -xn when explicitly inverted
        flag_attempts = [["-fi", "-xn"]] if invert_polarity else [["-fi"]]
    elif mode_l == "nxdn96":
        # NEXEDGE 9600 (4800 baud / 12.5 kHz): -fn normal polarity; only add -xn when explicitly inverted
        flag_attempts = [["-fn", "-xn"]] if invert_polarity else [["-fn"]]
    elif mode_l == "ysf":
        flag_attempts = [["-fy"]]
    elif mode_l == "dstar":
        flag_attempts = [["-fd"]]
    elif mode_l == "probe_extra":
        # Extended probe for protocols not covered by -fa: NXDN48, NXDN96, P25p2/Trunking, dPMR, EDACS/ProVoice
        flag_attempts = [["-fi"], ["-fn"], ["-ft"], ["-fm"], ["-fe"], ["-fh"]]
    else:
        flag_attempts = [["-fa"]]

    # Center carrier frequency-error DC bias (4FSK symbols are symmetric around 0) and scale the
    # 95th-percentile symbol rail (immune to transient squelch spikes) to ~34% FS (~+/-11,100 int16)
    # so dsd-fme's C4FM slicer sits cleanly inside its optimal dynamic range with minimal FEC/CRC errors.
    dc_off = float(np.median(raw_48k))
    centered = raw_48k - dc_off
    p95 = float(np.percentile(np.abs(centered), 95.0) + 1e-6)
    scaled = np.clip(centered / max(p95, 0.15) * 0.34, -0.95, 0.95).astype(np.float32)

    best_meta = ""
    best_enc = False
    best_proto = mode_l.upper()
    best_sync = False
    best_site: Optional[Dict[str, Any]] = None

    with tempfile.TemporaryDirectory(prefix="civicmesh_dsd_") as tmpdir:
        in_wav = os.path.join(tmpdir, "disc_48k.wav")
        out_wav = os.path.join(tmpdir, "voice_out.wav")
        sf.write(in_wav, scaled, DSD_RATE, subtype="PCM_16")

        def _invoke(flags: List[str]) -> Tuple[str, bool, str, bool, Optional[Dict[str, Any]], Optional[np.ndarray], int]:
            if os.path.exists(out_wav):
                os.remove(out_wav)
            cmd = [DSD_FME_BIN, *flags, "-i", in_wav, "-s", str(DSD_RATE), "-o", "null", "-w", out_wav]
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
                combined_log = (
                    proc.stdout.decode("utf-8", "replace")
                    + "\n"
                    + proc.stderr.decode("utf-8", "replace")
                )
            except Exception as exc:
                log.warning("dsd-fme (%s %s) error: %s", mode_l, flags, exc)
                return "", False, mode_l.upper(), False, None, None, 0

            meta_s, enc_b, pr_s, sync_b, si_d = parse_dsd_metadata(combined_log, mode_l)
            err_cnt = len(re.findall(r"(?:CRC|FEC)\s+ERR", combined_log, re.I))
            voice_out: Optional[np.ndarray] = None
            if os.path.exists(out_wav) and os.path.getsize(out_wav) > 44:
                try:
                    v_data, v_sr = sf.read(out_wav, dtype="float32")
                    if v_data.ndim == 2:
                        ch0, ch1 = v_data[:, 0], v_data[:, 1]
                        r0 = float(np.sqrt(np.mean(ch0 * ch0) + 1e-12))
                        r1 = float(np.sqrt(np.mean(ch1 * ch1) + 1e-12))
                        if r0 > 0.003 and r1 > 0.003:
                            mono = np.clip(0.65 * (ch0 + ch1), -1.0, 1.0)
                        elif r1 > r0:
                            mono = ch1
                        else:
                            mono = ch0
                    else:
                        mono = v_data
                    dur_sec = mono.size / float(v_sr) if v_sr > 0 else 0.0
                    rms = float(np.sqrt(np.mean(mono * mono) + 1e-12)) if mono.size > 0 else 0.0
                    if dur_sec >= 0.25 and rms >= 0.004:
                        if v_sr == AUDIO_RATE:
                            voice_16k = mono.astype(np.float32, copy=False)
                        elif v_sr == 8000:
                            voice_16k = sp_signal.resample_poly(mono, 2, 1).astype(np.float32)
                        else:
                            voice_16k = resample_linear_1d(mono, float(v_sr), float(AUDIO_RATE))
                        pk = float(np.max(np.abs(voice_16k)) + 1e-9)
                        if pk > 0.01:
                            voice_16k = np.clip(voice_16k * min(6.0, 0.84 / pk), -0.98, 0.98).astype(np.float32)
                        voice_out = voice_16k
                except Exception as exc:
                    log.warning("Failed reading dsd-fme synthesized WAV: %s", exc)

            # Log stripped dsd-fme frame output to /opt/civicmesh/logs/dsd-fme.log for live verification
            try:
                in_sec = raw_48k.size / float(DSD_RATE)
                v_sec = (voice_out.size / float(AUDIO_RATE)) if voice_out is not None else 0.0
                f_lbl = f"{float(freq_hz) / 1e6:.4f} MHz" if freq_hz else "unknown MHz"
                ctx_lbl = context or mode_l
                clean_lines = [
                    ln.strip()
                    for ln in _ANSI_RE.sub("", combined_log).splitlines()
                    if ln.strip() and "██" not in ln and "╚" not in ln and "══" not in ln
                    and not ln.strip().startswith(("Build Version:", "MBElib Version:", "Audio In", "Audio Out", "Output ", "Writing ", "Decoding ", "Assuming ", "Setting ", "Demodulating ", "Synthesizing ", "End of ", "Total ", "Exiting", "Notice:", "Use -x"))
                ]
                hdr = (
                    f"[{ctx_lbl}] {f_lbl} | mode={mode_l} flags={' '.join(flags)} | "
                    f"in={in_sec:.2f}s sync={'YES' if sync_b else 'NO'} proto={pr_s} voice={v_sec:.2f}s"
                    + (f" | {meta_s}" if meta_s else "")
                )
                if clean_lines:
                    dsd_log.info("%s\n  %s", hdr, "\n  ".join(clean_lines[:40]))
                else:
                    dsd_log.info("%s", hdr)
            except Exception:
                pass
            return meta_s, enc_b, pr_s, sync_b, si_d, voice_out, err_cnt

        for flags in flag_attempts:
            meta_summary, is_enc, proto, had_sync, site_info, voice_16k, _err_cnt = _invoke(flags)
            if had_sync or meta_summary or is_enc:
                best_meta, best_enc, best_proto, best_sync = meta_summary, is_enc, proto, had_sync
                best_site = merge_site_info(best_site, site_info)

            # If DMR RAS is active without Site/Net ID yet, relax RAS CSBK check (-F) to pull TIII/Cap+/Con+ site parms!
            if had_sync and best_site and best_site.get("ras") and best_site.get("site_id") is None and "-F" not in flags:
                m2, e2, p2, s2, si2, _, _ = _invoke([*flags, "-F"])
                if s2 and si2:
                    best_site = merge_site_info(best_site, si2)
                    if best_site and best_site.get("summary"):
                        best_meta = best_site["summary"]

            # If -fa locked onto P25 without WACN/RFSS/Site yet, run -ft (TDMA/P25 trunking) to pull TSBK site info!
            if had_sync and proto.startswith("P25") and best_site and not best_site.get("wacn") and "-ft" not in flags:
                m2, e2, p2, s2, si2, _, _ = _invoke(["-ft"])
                if s2 and si2:
                    best_site = merge_site_info(best_site, si2)
                    if best_site and best_site.get("summary"):
                        best_meta = best_site["summary"]

            if voice_16k is not None:
                return voice_16k, best_meta or meta_summary, best_enc or is_enc, best_proto or proto, True, best_site

            if had_sync or is_enc:
                break

    return None, best_meta, best_enc, best_proto, best_sync, best_site

os.makedirs(QUEUE_DIR, exist_ok=True)
os.makedirs(RECORDINGS_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [DSP] %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("civicmesh.dsp")

DSD_LOG_PATH = os.path.join(LOG_DIR, "dsd-fme.log")
dsd_log = logging.getLogger("civicmesh.dsd_fme")
dsd_log.setLevel(logging.INFO)
dsd_log.propagate = False
_dsd_fh = RotatingFileHandler(DSD_LOG_PATH, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
_dsd_fh.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
dsd_log.addHandler(_dsd_fh)


def sanitize_label(label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (label or "CH").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "CH"


_VOICE_CLEAN_SOS = sp_signal.butter(4, [300.0, 3000.0], btype="bandpass", fs=AUDIO_RATE, output="sos")


def attenuate_static_bursts(audio_16k: np.ndarray, sample_rate: int = AUDIO_RATE) -> np.ndarray:
    """
    Attenuate and trim leading/trailing FM unsquelched static bursts in memory before
    writing WAV (for Whisper) and MP3:
    1. Analyze 20 ms chunks on pre-lowpass audio: compare high-band hiss (2.5-4.5 kHz)
       to voice-band energy (300-2500 Hz) + spectral flatness.
    2. Trim pure leading pre-carrier static (up to 420 ms) and trailing squelch-crash
       static (up to 400 ms) while preserving 40-60 ms natural voice margins.
    3. Apply a smooth -16 dB (0.15x) spectral gate on remaining flat-noise frames.
    4. Apply 4th-order Butterworth 300-3000 Hz bandpass + 50 ms cosine fade-in/out.
    """
    if audio_16k.size < int(sample_rate * 0.25):
        return audio_16k.astype(np.float32, copy=False)

    x = audio_16k.astype(np.float64, copy=False)
    frame_len = max(160, int(round(sample_rate * 0.02)))  # 20 ms (320 samples @ 16 kHz)
    n_frames = x.size // frame_len
    if n_frames < 4:
        return audio_16k.astype(np.float32, copy=False)

    win = np.hanning(frame_len)
    freqs = np.fft.rfftfreq(frame_len, d=1.0 / sample_rate)
    voice_mask = (freqs >= 300.0) & (freqs <= 2500.0)
    hiss_mask = (freqs >= 2500.0) & (freqs <= 4500.0)
    flat_mask = (freqs >= 300.0) & (freqs <= 3400.0)

    is_static = np.zeros(n_frames, dtype=bool)
    for i in range(n_frames):
        seg = x[i * frame_len : (i + 1) * frame_len]
        rms = float(np.sqrt(np.mean(seg * seg) + 1e-12))
        if rms < 0.008:
            is_static[i] = True
            continue
        spec = np.abs(np.fft.rfft(seg * win)) ** 2
        e_voice = float(np.sum(spec[voice_mask])) + 1e-15
        e_hiss = float(np.sum(spec[hiss_mask]))
        hiss_ratio = e_hiss / e_voice

        band_psd = spec[flat_mask] + 1e-15
        flatness = float(np.exp(np.mean(np.log(band_psd))) / (np.mean(band_psd) + 1e-15))
        if flatness >= 0.34 or hiss_ratio >= 0.48:
            is_static[i] = True

    # Smooth frame gain envelope: 0.15 (-16.5 dB) on static, 1.0 on voice/tonal
    raw_gain = np.where(is_static, 0.15, 1.0).astype(np.float64)
    # Expand voice hold slightly (1 frame lookahead + 2 frames release) so consonants never clip
    smooth_gain = raw_gain.copy()
    for i in range(n_frames):
        if raw_gain[i] > 0.5:
            lo_i = max(0, i - 1)
            hi_i = min(n_frames, i + 3)
            smooth_gain[lo_i:hi_i] = 1.0

    # Sample-level linearly interpolated gain curve
    frame_centers = (np.arange(n_frames, dtype=np.float64) + 0.5) * frame_len
    sample_idx = np.arange(x.size, dtype=np.float64)
    gain_curve = np.interp(sample_idx, frame_centers, smooth_gain)

    # 4th-order Butterworth 300-3000 Hz bandpass + soft spectral gate
    bp_sos = _VOICE_CLEAN_SOS if sample_rate == AUDIO_RATE else sp_signal.butter(
        4, [300.0, min(3000.0, sample_rate * 0.45)], btype="bandpass", fs=sample_rate, output="sos"
    )
    cleaned = sp_signal.sosfilt(bp_sos, x) * gain_curve

    # Trim pure leading/trailing static bursts if genuine voice frames exist
    non_static_idx = np.flatnonzero(~is_static)
    if non_static_idx.size >= 3:
        first_v = int(non_static_idx[0])
        last_v = int(non_static_idx[-1])
        # Keep 2 frames (40 ms) lead-in, cap trim at 21 frames (420 ms)
        lead_trim_frames = min(21, max(0, first_v - 2))
        # Keep 3 frames (60 ms) tail, cap trim at 20 frames (400 ms)
        tail_trim_frames = min(20, max(0, (n_frames - 1 - last_v) - 3))
        start_s = lead_trim_frames * frame_len
        end_s = cleaned.size - tail_trim_frames * frame_len
        if (end_s - start_s) >= int(sample_rate * 0.35):
            cleaned = cleaned[start_s:end_s]

    # Smooth 50 ms cosine fade-in & fade-out to eliminate edge clicks/pops
    fade_n = min(int(sample_rate * 0.05), cleaned.size // 4)
    if fade_n > 8:
        ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_n)))
        cleaned[:fade_n] *= ramp
        cleaned[-fade_n:] *= ramp[::-1]

    return np.clip(cleaned, -0.98, 0.98).astype(np.float32)


def chunk_has_voice_energy(audio_16k: np.ndarray, sample_rate: int = AUDIO_RATE) -> bool:
    """Fast speech-energy gate for STAGING: returns True when the chunk contains
    genuine voice/tonal modulation in the 300-2500 Hz band rather than an unmodulated
    dead carrier (silent quieting) or flat unsquelched white/FM hiss."""
    if audio_16k.size < 128:
        return False
    x = audio_16k.astype(np.float64, copy=False)
    rms = float(np.sqrt(np.mean(x * x) + 1e-12))
    # Reject unmodulated dead carrier / silent quieting
    if rms < 0.018:
        return False

    n_fft = min(512, x.size)
    seg = x[:n_fft] * np.hanning(n_fft)
    spec = np.abs(np.fft.rfft(seg)) ** 2
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)

    voice_mask = (freqs >= 300.0) & (freqs <= 2500.0)
    hiss_mask = (freqs >= 2500.0) & (freqs <= 4500.0)
    band_mask = (freqs >= 300.0) & (freqs <= 3400.0)

    e_voice = float(np.sum(spec[voice_mask])) + 1e-15
    e_hiss = float(np.sum(spec[hiss_mask]))
    hiss_ratio = e_hiss / e_voice

    band_psd = spec[band_mask] + 1e-15
    flatness = float(np.exp(np.mean(np.log(band_psd))) / (np.mean(band_psd) + 1e-15))

    # Reject pure unsquelched FM white/triangular hiss
    if flatness >= 0.42 or hiss_ratio >= 0.58:
        return False

    # Require meaningful voice-band RMS
    voice_rms = math.sqrt(e_voice / max(1, int(np.sum(voice_mask)))) / (0.5 * n_fft + 1e-9)
    return voice_rms >= 0.008


def detect_cw_burst(audio_16k: np.ndarray, sample_rate: int = AUDIO_RATE) -> Tuple[bool, Dict[str, float]]:
    """
    Detect pure Morse / CW identifier tone bursts (e.g., WQHK56 at 700-1000 Hz)
    robustly even when clips include pre-trigger/tail FM discriminator hiss.
    Analyzes per-frame spectral tonality & frequency stability on non-hiss frames.
    Returns (is_cw, metrics_dict).
    """
    if audio_16k.size < int(sample_rate * 0.25):
        return False, {"cw_frame_frac": 0.0, "tone_ratio": 0.0, "flatness": 1.0, "zcr_cv": 1.0}

    frame_len = 640  # 40 ms @ 16 kHz
    hop = 320        # 20 ms hop
    n_frames = max(1, (len(audio_16k) - frame_len) // hop + 1)
    win = np.hanning(frame_len).astype(np.float32)
    freqs = np.fft.rfftfreq(frame_len, d=1.0 / sample_rate)
    band_mask = (freqs >= 300.0) & (freqs <= 3400.0)
    band_freqs = freqs[band_mask]

    tonal_peaks = []
    tonal_ratios = []
    tonal_flatness = []
    tonal_zcr = []
    non_hiss_count = 0

    for i in range(n_frames):
        seg = audio_16k[i * hop : i * hop + frame_len]
        rms = float(np.sqrt(np.mean(seg * seg) + 1e-12))
        if rms < 0.015:
            continue

        spec = np.abs(np.fft.rfft(seg * win)) ** 2
        band_psd = spec[band_mask] + 1e-15
        total_e = float(np.sum(band_psd))
        geo_m = float(np.exp(np.mean(np.log(band_psd))))
        arith_m = float(np.mean(band_psd))
        flat = geo_m / (arith_m + 1e-15)

        # Skip pure wideband FM squelch hiss frames (pre-trigger / tail noise)
        if flat > 0.32:
            continue

        non_hiss_count += 1
        pk_idx = int(np.argmax(band_psd))
        pk_f = float(band_freqs[pk_idx])
        narrow = np.abs(band_freqs - pk_f) <= 65.0
        t_ratio = float(np.sum(band_psd[narrow]) / total_e)
        zc = float(np.mean(seg[:-1] * seg[1:] < 0))

        tonal_peaks.append(pk_f)
        tonal_ratios.append(t_ratio)
        tonal_flatness.append(flat)
        tonal_zcr.append(zc)

    if non_hiss_count < 4:
        return False, {"cw_frame_frac": 0.0, "tone_ratio": 0.0, "flatness": 1.0, "zcr_cv": 1.0}

    peaks_arr = np.asarray(tonal_peaks, dtype=np.float64)
    ratios_arr = np.asarray(tonal_ratios, dtype=np.float64)
    flat_arr = np.asarray(tonal_flatness, dtype=np.float64)
    zcr_arr = np.asarray(tonal_zcr, dtype=np.float64)

    med_freq = float(np.median(peaks_arr))
    near_med = (np.abs(peaks_arr - med_freq) <= 60.0) & (ratios_arr >= 0.65)
    cw_frame_frac = float(np.mean(near_med))
    med_ratio = float(np.median(ratios_arr))
    med_flat = float(np.median(flat_arr))
    zcr_cv = float(np.std(zcr_arr[near_med]) / (np.mean(zcr_arr[near_med]) + 1e-6)) if np.sum(near_med) >= 3 else 1.0

    # Pure CW bursts have >=70% of non-hiss frames locked to a single narrowband
    # tone (450-1800 Hz) with high tone concentration and low spectral flatness.
    is_cw = (
        450.0 <= med_freq <= 1800.0
        and cw_frame_frac >= 0.70
        and med_ratio >= 0.68
        and (med_flat <= 0.12 or zcr_cv <= 0.15)
    )
    return is_cw, {
        "peak_freq_hz": round(med_freq, 1),
        "cw_frame_frac": round(cw_frame_frac, 3),
        "tone_ratio": round(med_ratio, 3),
        "flatness": round(med_flat, 4),
        "zcr_cv": round(zcr_cv, 3),
    }


class ChannelPipeline:
    """Per-channel baseband demodulator, adaptive noise-floor squelch, and pre-trigger buffer."""

    def __init__(
        self,
        channel: Dict[str, Any],
        fs_ch: float,
        pre_trigger_ms: int = 500,
        min_tx_ms: int = 450,
        max_tx_sec: float = 180.0,
        device_id: Optional[int] = None,
        global_offset_db: float = 0.0,
        on_calibration_done=None,
        on_ism_packet=None,
    ):
        self.channel = dict(channel)
        self.channel_id = int(channel["id"])
        self.freq_hz = int(channel["freq_hz"])
        self.label = str(channel["label"])
        raw_mod = (channel.get("modulation") or "nfm").lower()
        self.modulation = "nxdn48" if raw_mod == "nxdn" else raw_mod
        self.gate_policy = resolve_gate_policy(self.modulation)
        default_bw = 6250 if self.modulation == "nxdn48" else 12500
        self.bandwidth_hz = int(channel.get("bandwidth_hz") or default_bw)
        default_sq_open = 16.0 if self.modulation in NXDN_MODES else 10.0
        default_sq_close = 10.0 if self.modulation in NXDN_MODES else 6.0
        self.squelch_open_db = float(channel["squelch_open_db"]) if channel.get("squelch_open_db") is not None else default_sq_open
        self.squelch_close_db = float(channel["squelch_close_db"]) if channel.get("squelch_close_db") is not None else default_sq_close
        self.hangtime_ms = int(channel.get("hangtime_ms") or 1200)
        self.cw_filter = int(channel.get("cw_filter") if channel.get("cw_filter") is not None else 1)
        self.invert_polarity = bool(channel.get("invert_polarity"))
        raw_ctcss = channel.get("ctcss_hz")
        self.ctcss_hz: Optional[float] = float(raw_ctcss) if raw_ctcss not in (None, "") else None
        self.device_id = device_id

        self.fs_ch = float(fs_ch)
        self.pre_trigger_ms = max(0, int(pre_trigger_ms))
        self.min_tx_sec = max(0.15, float(min_tx_ms) / 1000.0)
        self.max_tx_sec = max(5.0, float(max_tx_sec))

        # Fast resampling plan from fs_ch -> 16000 Hz (audio is already bandlimited)
        self.exact_2x = abs(self.fs_ch - (2.0 * AUDIO_RATE)) < 1.0
        self.exact_1x = abs(self.fs_ch - AUDIO_RATE) < 1.0

        # FM/NFM/WFM/Data demodulator state
        self.prev_iq = np.complex64(1.0 + 0.0j)
        if self.modulation == "wfm":
            max_dev = 75_000.0
        elif self.modulation in ("fm", "eas"):
            max_dev = 5000.0
        elif self.modulation == "pocsag":
            max_dev = 4500.0
        elif self.modulation == "nxdn48":
            max_dev = 1500.0
        elif self.modulation in DIGITAL_VOICE_MODES:
            max_dev = 3000.0
        else:
            max_dev = 2500.0 if self.bandwidth_hz <= 15000 else 5000.0
        self.fm_gain = float(self.fs_ch / (2.0 * np.pi * max_dev))

        # 75 us de-emphasis IIR filter
        tau = 75e-6
        alpha = float(1.0 / (1.0 + self.fs_ch * tau))
        self.deemph_b = np.array([alpha], dtype=np.float64)
        self.deemph_a = np.array([1.0, -(1.0 - alpha)], dtype=np.float64)
        self.deemph_zi = np.zeros(1, dtype=np.float64)

        # AM / SSB / CW state
        self.am_dc = 0.0
        self.ssb_phase = 0.0
        self.cw_bfo_phase = 0.0
        self.agc_env = 0.05

        nyq = self.fs_ch * 0.5
        # Weaver SSB lowpass (6th-order 1350 Hz -> sharp 300-3000 Hz sideband around 1650 Hz center)
        self.ssb_lp_sos = sp_signal.butter(6, min(1350.0, nyq * 0.8), btype="lowpass", fs=self.fs_ch, output="sos")
        self.ssb_zi_re = np.zeros((self.ssb_lp_sos.shape[0], 2), dtype=np.float64)
        self.ssb_zi_im = np.zeros((self.ssb_lp_sos.shape[0], 2), dtype=np.float64)

        # CW narrow complex lowpass (+/-350 Hz before 700 Hz BFO)
        self.cw_lp_sos = sp_signal.butter(4, min(350.0, nyq * 0.5), btype="lowpass", fs=self.fs_ch, output="sos")
        self.cw_zi_re = np.zeros((self.cw_lp_sos.shape[0], 2), dtype=np.float64)
        self.cw_zi_im = np.zeros((self.cw_lp_sos.shape[0], 2), dtype=np.float64)

        # POCSAG wide FSK baseband filter (15-5000 Hz, no de-emphasis!)
        self.pocsag_sos = sp_signal.butter(
            3, [15.0, min(5000.0, nyq * 0.9)], btype="bandpass", fs=self.fs_ch, output="sos"
        )
        self.pocsag_zi = np.zeros((self.pocsag_sos.shape[0], 2), dtype=np.float64)

        # Gentle 2nd-order DC-coupled anti-alias lowpass (<=7200 Hz, preserves linear phase across 4FSK symbol edges)
        self.dv_lp_sos = sp_signal.butter(
            2, min(7200.0, nyq * 0.85), btype="lowpass", fs=self.fs_ch, output="sos"
        )
        self.dv_lp_zi = np.zeros((self.dv_lp_sos.shape[0], 2), dtype=np.float64)

        # 300-3400 Hz voice bandpass SOS filter
        hi_cut = min(3400.0, nyq * 0.9)
        lo_cut = min(300.0, hi_cut * 0.5)
        self.bp_sos = sp_signal.butter(
            4, [lo_cut, hi_cut], btype="bandpass", fs=self.fs_ch, output="sos"
        )
        self.bp_zi = np.zeros((self.bp_sos.shape[0], 2), dtype=np.float64)

        # Broadcast WFM full-fidelity audio filters: 7 kHz anti-alias lowpass at fs_ch
        # (strips 19 kHz stereo pilot & 38 kHz subcarrier cleanly) + 40 Hz DC-block highpass at 16 kHz
        self.wfm_lp_sos = sp_signal.butter(
            5, min(7000.0, nyq * 0.85), btype="lowpass", fs=self.fs_ch, output="sos"
        )
        self.wfm_lp_zi = np.zeros((self.wfm_lp_sos.shape[0], 2), dtype=np.float64)
        self.wfm_hp_sos = sp_signal.butter(
            2, 40.0, btype="highpass", fs=float(AUDIO_RATE), output="sos"
        )
        self.wfm_hp_zi = np.zeros((self.wfm_hp_sos.shape[0], 2), dtype=np.float64)

        # CTCSS & digital data/voice clip buffers
        self.detected_ctcss_hz: Optional[float] = None
        self.tx_ctcss_votes: List[float] = []
        self.digital_chunks_22k: List[np.ndarray] = []
        self.digital_voice_chunks_48k: List[np.ndarray] = []
        self.lora_iq_chunks: List[np.ndarray] = []

        # Rolling 25th-percentile noise floor estimator (~25-30s history)
        self.rtl433_pipe: Optional[Rtl433Pipe] = None
        if self.modulation in ISM_MODES and on_ism_packet is not None:
            self.rtl433_pipe = Rtl433Pipe(
                sample_rate=int(round(self.fs_ch)),
                freq_hz=self.freq_hz,
                on_packet=lambda pkt, f=self.freq_hz: on_ism_packet(pkt, f),
                pulse_analyze=False,
            )
        self.noise_history: deque = deque(maxlen=400)
        self.noise_floor_db: float = -100.0
        self.rssi_db: float = -100.0
        self.snr_db: float = 0.0
        self.warmup_blocks: int = 0

        # Pre-trigger circular RAM buffer storing decimated baseband IQ (demodulated on squelch open!)
        # Avoids running atan2/IIR/SOS/resample 24/7 on silent channels while preserving exact 500 ms pre-trigger audio.
        self.pre_trigger_iq_samples = int(round(self.fs_ch * self.pre_trigger_ms / 1000.0))
        self.live_audio_cb = None
        self.is_held = False
        self._live_pcm_buf: List[np.ndarray] = []
        self._live_pcm_len = 0
        self._live_dv_chunks: List[np.ndarray] = []
        self._live_dv_samples = 0
        self._live_dv_lock = threading.Lock()
        self._live_dv_busy = threading.Lock()
        self.pre_iq_ring = np.zeros(max(1, self.pre_trigger_iq_samples), dtype=np.complex64)
        self.pre_iq_pos = 0
        self.pre_iq_filled = 0

        # Squelch / recording state
        self.global_offset_db: float = max(-3.0, min(6.0, float(global_offset_db)))
        self.on_calibration_done = on_calibration_done
        self.calibrating: bool = False
        self.cal_end_mono: float = 0.0
        self.cal_samples: List[float] = []

        # Three-state squelch / staging / recording machine: "idle" -> "staging" -> "recording"
        self.state: str = "idle"
        self.staging_chunks: List[np.ndarray] = []
        self.staging_samples: int = 0
        self.staging_elapsed_ms: float = 0.0
        self.active_speech_ms: float = 0.0
        self.recording_chunks: List[np.ndarray] = []
        self.recorded_samples: int = 0
        self.hang_elapsed_ms: float = 0.0
        self.tx_started_utc: Optional[datetime] = None
        self.tx_peak_snr_db: float = 0.0
        self.tx_noise_floor_db: float = -100.0

    @property
    def squelch_open(self) -> bool:
        """True whenever squelch is broken (STAGING or RECORDING)."""
        return self.state != "idle"

    def effective_thresholds(self) -> Tuple[float, float]:
        eff_open = max(1.0, self.squelch_open_db + self.global_offset_db)
        eff_close = max(0.5, min(eff_open, self.squelch_close_db + self.global_offset_db))
        return eff_open, eff_close

    def start_calibration(self, duration_sec: float = 60.0) -> None:
        self.cal_samples = []
        self.cal_end_mono = time.monotonic() + max(5.0, min(120.0, float(duration_sec)))
        self.calibrating = True

    def _finish_calibration(self) -> None:
        self.calibrating = False
        samples = self.cal_samples
        self.cal_samples = []
        if len(samples) < 5:
            log.warning("Calibration for %s ended with too few idle samples (%d)", self.label, len(samples))
            return
        jitter_peak = float(np.percentile(samples, 98))
        min_open = 16.0 if self.modulation in NXDN_MODES else 6.0
        min_close = 10.0 if self.modulation in NXDN_MODES else 1.0
        new_open = min(30.0, round(max(min_open, jitter_peak + 3.0) * 2.0) / 2.0)
        new_close = max(min_close, round((new_open - 3.0) * 2.0) / 2.0)
        self.squelch_open_db = new_open
        self.squelch_close_db = new_close
        log.info(
            "Calibrated %s (%d samples, p98=%.1f dB) -> open=%.1f dB, close=%.1f dB",
            self.label,
            len(samples),
            jitter_peak,
            new_open,
            new_close,
        )
        if self.on_calibration_done:
            self.on_calibration_done(self.channel_id, self.label, new_open, new_close, jitter_peak, len(samples))

    def update_params(self, channel: Dict[str, Any], global_offset_db: Optional[float] = None) -> None:
        self.label = str(channel["label"])
        default_sq_open = 16.0 if self.modulation in NXDN_MODES else 10.0
        default_sq_close = 10.0 if self.modulation in NXDN_MODES else 6.0
        self.squelch_open_db = float(channel["squelch_open_db"]) if channel.get("squelch_open_db") is not None else default_sq_open
        self.squelch_close_db = float(channel["squelch_close_db"]) if channel.get("squelch_close_db") is not None else default_sq_close
        self.hangtime_ms = int(channel.get("hangtime_ms") or 1200)
        self.cw_filter = int(channel.get("cw_filter") if channel.get("cw_filter") is not None else 1)
        self.invert_polarity = bool(channel.get("invert_polarity"))
        raw_ctcss = channel.get("ctcss_hz")
        self.ctcss_hz = float(raw_ctcss) if raw_ctcss not in (None, "") else None
        if global_offset_db is not None:
            self.global_offset_db = max(-3.0, min(6.0, float(global_offset_db)))

    def set_live_audio_callback(self, cb) -> None:
        self.live_audio_cb = cb
        self.is_held = cb is not None
        self._live_pcm_buf = []
        self._live_pcm_len = 0
        with self._live_dv_lock:
            self._live_dv_chunks = []
            self._live_dv_samples = 0

    def _emit_live_pcm_chunk(self, seg: np.ndarray, source: str = "analog", dv_meta: str = "") -> None:
        cb = self.live_audio_cb
        if cb is None or seg.size == 0:
            return
        pcm16 = np.clip(seg * 32767.0, -32768.0, 32767.0).astype("<i2")
        try:
            cb(
                {
                    "type": "channel_hold_audio",
                    "channel_id": self.channel_id,
                    "label": self.label,
                    "freq_hz": self.freq_hz,
                    "device_id": self.device_id,
                    "sample_rate": AUDIO_RATE,
                    "snr_db": round(self.snr_db, 1),
                    "rssi_db": round(self.rssi_db, 1),
                    "ctcss_hz": round(self.detected_ctcss_hz, 1) if self.detected_ctcss_hz else None,
                    "source": source,
                    "dv_meta": dv_meta,
                    "pcm16_b64": base64.b64encode(pcm16.tobytes()).decode("ascii"),
                }
            )
        except Exception:
            pass

    def _push_live_analog(self, audio_16k: np.ndarray, flush: bool = False) -> None:
        if self.live_audio_cb is None:
            return
        if audio_16k is not None and audio_16k.size > 0:
            self._live_pcm_buf.append(audio_16k.astype(np.float32, copy=False))
            self._live_pcm_len += audio_16k.size
        target = 320 if flush else 1920  # ~120 ms chunks @ 16 kHz
        if self._live_pcm_len >= target and self._live_pcm_buf:
            cat = np.concatenate(self._live_pcm_buf)
            self._live_pcm_buf = []
            self._live_pcm_len = 0
            self._emit_live_pcm_chunk(cat, source="analog")
        elif flush:
            self._live_pcm_buf = []
            self._live_pcm_len = 0

    def _trigger_live_dv_decode(self, flush: bool = False) -> None:
        if self.live_audio_cb is None or not DSD_FME_BIN:
            return
        min_samples = int(self.fs_ch * (0.35 if flush else 1.10))
        with self._live_dv_lock:
            if self._live_dv_samples < min_samples or not self._live_dv_chunks:
                if flush:
                    self._live_dv_chunks = []
                    self._live_dv_samples = 0
                return
            if not self._live_dv_busy.acquire(blocking=False):
                return
            raw_native = np.concatenate(self._live_dv_chunks)
            self._live_dv_chunks = []
            self._live_dv_samples = 0

        fs_snap = float(self.fs_ch)
        mod_snap = self.modulation
        bw_snap = self.bandwidth_hz
        freq_snap = self.freq_hz
        inv_snap = self.invert_polarity
        lbl_snap = self.label

        def _bg():
            try:
                raw_48k = resample_poly_1d(raw_native, fs_snap, DSD_RATE)
                v16, meta, _is_enc, _proto, _sync, _si = run_dsd_fme(
                    mod_snap,
                    raw_48k,
                    bw_snap,
                    freq_hz=freq_snap,
                    context=f"hold:{lbl_snap}",
                    invert_polarity=inv_snap,
                )
                if v16 is not None and v16.size >= 400 and self.live_audio_cb is not None:
                    chunk_sz = 1920
                    for pos in range(0, v16.size, chunk_sz):
                        seg = v16[pos : pos + chunk_sz]
                        if seg.size > 0:
                            self._emit_live_pcm_chunk(seg, source="dsd-fme", dv_meta=meta or "")
            except Exception as exc:
                log.debug("Hold DV live decode error on %s: %s", lbl_snap, exc)
            finally:
                self._live_dv_busy.release()

        threading.Thread(target=_bg, daemon=True, name=f"HoldDV-{self.channel_id}").start()

    def _push_pre_iq(self, iq: np.ndarray) -> None:
        if self.pre_trigger_iq_samples <= 0 or iq.size == 0:
            return
        n = iq.size
        cap = self.pre_trigger_iq_samples
        if n >= cap:
            self.pre_iq_ring[:] = iq[-cap:]
            self.pre_iq_pos = 0
            self.pre_iq_filled = cap
            return
        end = self.pre_iq_pos + n
        if end <= cap:
            self.pre_iq_ring[self.pre_iq_pos : end] = iq
        else:
            first = cap - self.pre_iq_pos
            self.pre_iq_ring[self.pre_iq_pos :] = iq[:first]
            self.pre_iq_ring[: n - first] = iq[first:]
        self.pre_iq_pos = end % cap
        self.pre_iq_filled = min(cap, self.pre_iq_filled + n)

    def _read_pre_iq(self) -> np.ndarray:
        if self.pre_trigger_iq_samples <= 0 or self.pre_iq_filled == 0:
            return np.empty(0, dtype=np.complex64)
        cap = self.pre_trigger_iq_samples
        if self.pre_iq_filled < cap:
            return self.pre_iq_ring[: self.pre_iq_filled].copy()
        return np.concatenate(
            (self.pre_iq_ring[self.pre_iq_pos :], self.pre_iq_ring[: self.pre_iq_pos])
        )

    def _reset_demod_state(self) -> None:
        self.prev_iq = np.complex64(1.0 + 0.0j)
        self.deemph_zi[:] = 0.0
        self.bp_zi[:] = 0.0
        self.wfm_lp_zi[:] = 0.0
        self.wfm_hp_zi[:] = 0.0
        self.ssb_zi_re[:] = 0.0
        self.ssb_zi_im[:] = 0.0
        self.cw_zi_re[:] = 0.0
        self.cw_zi_im[:] = 0.0
        self.pocsag_zi[:] = 0.0
        self.dv_lp_zi[:] = 0.0
        self.am_dc = 0.0
        self.ssb_phase = 0.0
        self.cw_bfo_phase = 0.0
        self.agc_env = 0.05
        self.tx_ctcss_votes = []
        self.digital_chunks_22k = []
        self.digital_voice_chunks_48k = []
        self.lora_iq_chunks = []

    def _apply_agc(self, audio: np.ndarray) -> np.ndarray:
        rms = float(np.sqrt(np.mean(audio * audio) + 1e-12))
        alpha = 0.35 if rms > self.agc_env else 0.08
        self.agc_env = (1.0 - alpha) * self.agc_env + alpha * max(rms, 1e-5)
        gain = min(25.0, 0.25 / (self.agc_env + 1e-5))
        return audio * gain

    def _demodulate(self, iq: np.ndarray) -> np.ndarray:
        if iq.size == 0:
            return np.empty(0, dtype=np.float32)

        mod = self.modulation
        n = iq.size

        if mod in LORA_MODES or mod in ISM_MODES:
            # Capture raw complex baseband IQ for LoRa CSS de-chirping (cap at ~4s to bound RAM)
            if mod in LORA_MODES and self.squelch_open:
                cur_n = sum(c.size for c in self.lora_iq_chunks)
                if cur_n < int(self.fs_ch * 4.5):
                    self.lora_iq_chunks.append(iq.astype(np.complex64, copy=True))
            out_len = max(1, int(round(iq.size * AUDIO_RATE / self.fs_ch)))
            return np.zeros(out_len, dtype=np.float32)

        if mod == "am":
            env = np.abs(iq).astype(np.float64)
            mean_val = float(np.mean(env))
            self.am_dc = 0.9 * self.am_dc + 0.1 * mean_val
            raw = (env - self.am_dc) / (self.am_dc + 1e-4)
            voice, self.bp_zi = sp_signal.sosfilt(self.bp_sos, raw, zi=self.bp_zi)
        elif mod in ("usb", "lsb"):
            # Weaver single-sideband demodulator: >50 dB opposite-sideband rejection
            sign = 1.0 if mod == "usb" else -1.0
            omega = 2.0 * np.pi * 1650.0 / self.fs_ch
            phases = self.ssb_phase + omega * np.arange(n, dtype=np.float64)
            self.ssb_phase = float((self.ssb_phase + omega * n) % (2.0 * np.pi))
            mix_dn = np.exp(-1j * sign * phases)
            shifted = iq.astype(np.complex128) * mix_dn
            re_f, self.ssb_zi_re = sp_signal.sosfilt(self.ssb_lp_sos, shifted.real, zi=self.ssb_zi_re)
            im_f, self.ssb_zi_im = sp_signal.sosfilt(self.ssb_lp_sos, shifted.imag, zi=self.ssb_zi_im)
            mix_up = np.exp(1j * sign * phases)
            voice = self._apply_agc(((re_f + 1j * im_f) * mix_up).real)
        elif mod == "cw":
            # Narrow +/-350 Hz complex filter + 700 Hz BFO beat tone
            iq128 = iq.astype(np.complex128)
            re_f, self.cw_zi_re = sp_signal.sosfilt(self.cw_lp_sos, iq128.real, zi=self.cw_zi_re)
            im_f, self.cw_zi_im = sp_signal.sosfilt(self.cw_lp_sos, iq128.imag, zi=self.cw_zi_im)
            omega = 2.0 * np.pi * 700.0 / self.fs_ch
            phases = self.cw_bfo_phase + omega * np.arange(n, dtype=np.float64)
            self.cw_bfo_phase = float((self.cw_bfo_phase + omega * n) % (2.0 * np.pi))
            voice = self._apply_agc(((re_f + 1j * im_f) * np.exp(1j * phases)).real)
            if self.squelch_open:
                self.digital_chunks_22k.append(resample_linear_1d(voice, self.fs_ch, MULTIMON_RATE))
        else:
            # FM family: nfm, fm, pocsag, aprs, eas
            prev_arr = np.empty_like(iq)
            prev_arr[0] = self.prev_iq
            prev_arr[1:] = iq[:-1]
            self.prev_iq = iq[-1]
            prod = iq * np.conj(prev_arr)
            dphi = np.angle(prod).astype(np.float64)
            raw_fm = dphi * self.fm_gain

            # Live CTCSS/PL tone detection on pre-bandpass FM discriminator output
            if mod in ("nfm", "fm") and self.squelch_open:
                tone = detect_ctcss_tone(raw_fm, self.fs_ch)
                if tone is not None:
                    self.detected_ctcss_hz = tone
                    self.tx_ctcss_votes.append(tone)

            # Capture clean un-deemphasized 22050 Hz stream for multimon-ng data modes
            if mod == "pocsag" and self.squelch_open:
                fsk_raw, self.pocsag_zi = sp_signal.sosfilt(self.pocsag_sos, raw_fm, zi=self.pocsag_zi)
                self.digital_chunks_22k.append(resample_linear_1d(fsk_raw, self.fs_ch, MULTIMON_RATE))
            elif mod in ("aprs", "eas") and self.squelch_open:
                # AFSK/EAS decodes best without 75 us de-emphasis rolloff
                self.digital_chunks_22k.append(resample_linear_1d(raw_fm, self.fs_ch, MULTIMON_RATE))
            elif mod in DIGITAL_VOICE_MODES and self.squelch_open:
                # Pure unfiltered DC-coupled FM discriminator at native fs_ch (zero IIR phase distortion before dsd-fme's RRC filter)
                raw_f32 = raw_fm.astype(np.float32, copy=False)
                self.digital_voice_chunks_48k.append(raw_f32)
                if self.live_audio_cb is not None:
                    with self._live_dv_lock:
                        self._live_dv_chunks.append(raw_f32.copy())
                        self._live_dv_samples += raw_f32.size

            # 75 us de-emphasis + audio filter (full-fidelity 7 kHz for Broadcast WFM, 300-3400 Hz for NFM/FM)
            raw, self.deemph_zi = sp_signal.lfilter(
                self.deemph_b, self.deemph_a, raw_fm, zi=self.deemph_zi
            )
            if mod == "wfm":
                voice, self.wfm_lp_zi = sp_signal.sosfilt(self.wfm_lp_sos, raw, zi=self.wfm_lp_zi)
            else:
                voice, self.bp_zi = sp_signal.sosfilt(self.bp_sos, raw, zi=self.bp_zi)

        # Resample to 16 kHz mono float32
        if self.exact_1x:
            audio_16k = voice.astype(np.float32)
        elif self.exact_2x:
            audio_16k = voice[::2].astype(np.float32)
        else:
            audio_16k = resample_linear_1d(voice, self.fs_ch, AUDIO_RATE)

        if mod == "wfm" and audio_16k.size > 0:
            hp_out, self.wfm_hp_zi = sp_signal.sosfilt(
                self.wfm_hp_sos, audio_16k.astype(np.float64), zi=self.wfm_hp_zi
            )
            audio_16k = (hp_out * 1.4).astype(np.float32)

        # Soft limiter so loud transmissions don't clip harshly
        np.clip(audio_16k, -1.5, 1.5, out=audio_16k)
        return np.tanh(audio_16k * 0.85).astype(np.float32)

    def close(self) -> None:
        if self.rtl433_pipe is not None:
            try:
                self.rtl433_pipe.close()
            except Exception:
                pass
            self.rtl433_pipe = None

    def process_baseband(self, iq: np.ndarray) -> Optional[Dict[str, Any]]:
        """
        Process one baseband complex IQ block for this channel.
        Returns a completed clip payload dict when a transmission closes, else None.
        """
        if iq.size == 0:
            return None

        block_ms = (iq.size / self.fs_ch) * 1000.0
        power = float(np.mean(iq.real * iq.real + iq.imag * iq.imag))
        self.rssi_db = 10.0 * math.log10(power + 1e-12)

        # Update rolling 25th-percentile noise floor
        if not self.squelch_open or self.rssi_db < (self.noise_floor_db + 2.5):
            self.noise_history.append(self.rssi_db)

        if len(self.noise_history) >= 3:
            self.noise_floor_db = float(np.percentile(self.noise_history, 25))
        else:
            self.noise_floor_db = self.rssi_db

        self.snr_db = self.rssi_db - self.noise_floor_db
        self.warmup_blocks += 1

        # ISM / rtl_433 continuous IQ pipe (zero squelch gating — rtl_433 catches ultra-short 5 ms OOK/FSK bursts!)
        if self.modulation in ISM_MODES:
            if self.rtl433_pipe is not None:
                self.rtl433_pipe.feed(iq)
            return None

        # Wait brief warmup so initial noise floor & RSPduo window-hop AGC settle before opening
        warmup_target = 8 if self.modulation in NXDN_MODES else 5
        if self.warmup_blocks < warmup_target:
            self._push_pre_iq(iq)
            return None

        # 60-second idle noise-jitter calibration sampler
        if self.calibrating:
            if not self.squelch_open and self.snr_db < 18.0:
                self.cal_samples.append(self.snr_db)
            if time.monotonic() >= self.cal_end_mono:
                self._finish_calibration()

        completed_clip: Optional[Dict[str, Any]] = None
        eff_open_db, eff_close_db = self.effective_thresholds()
        policy = self.gate_policy

        # Mode-aware gate policy parameters:
        # - analog_voice: full 300-2500 Hz speech-vs-hiss energy gate + full min_tx_sec staging buffer
        # - cw: 300-2500 Hz tone-vs-hiss check, shorter <=0.8s staging for short callsigns, >=1.2s hangtime
        # - fsk_data (APRS/POCSAG/EAS): skip min-duration staging; trigger straight from squelch for short packets
        # - digital_voice (DMR/P25/NXDN/YSF/D-STAR): never run raw discriminator through analog speech gate;
        #   trigger straight from squelch and let dsd-fme gate on frame sync / NAC / Color Code lock
        if policy == "analog_voice":
            use_staging = True
            use_speech_gate = True
            stage_target_ms = self.min_tx_sec * 1000.0
            effective_hang_ms = float(self.hangtime_ms)
        elif policy == "cw":
            use_staging = True
            use_speech_gate = True
            stage_target_ms = min(self.min_tx_sec * 1000.0, 800.0)
            effective_hang_ms = float(max(self.hangtime_ms, 1200))
        else:  # "fsk_data" or "digital_voice"
            use_staging = False
            use_speech_gate = False
            stage_target_ms = 0.0
            effective_hang_ms = float(self.hangtime_ms)

        max_staging_ms = max(4500.0, stage_target_ms * 3.0)

        if self.state == "idle":
            if self.snr_db >= eff_open_db:
                self.state = "staging" if use_staging else "recording"
                self.hang_elapsed_ms = 0.0
                self.staging_elapsed_ms = 0.0
                self.active_speech_ms = 0.0
                self._reset_demod_state()
                pre_iq = self._read_pre_iq()
                pre_sec = pre_iq.size / self.fs_ch
                self.tx_started_utc = datetime.now(timezone.utc) - timedelta(seconds=pre_sec)
                self.tx_peak_snr_db = self.snr_db
                self.tx_noise_floor_db = self.noise_floor_db
                combined_iq = np.concatenate((pre_iq, iq)) if pre_iq.size > 0 else iq
                if combined_iq.size > 0:
                    self.prev_iq = combined_iq[0]
                audio_16k = self._demodulate(combined_iq)
                live_n = max(1, int(round(block_ms * AUDIO_RATE / 1000.0)))
                live_audio = audio_16k[-live_n:] if audio_16k.size >= live_n else audio_16k
                if self.live_audio_cb is not None:
                    if self.modulation in DIGITAL_VOICE_MODES:
                        self._trigger_live_dv_decode(flush=False)
                    elif self.modulation not in LORA_MODES and self.modulation not in ISM_MODES:
                        pl_ok = (self.ctcss_hz is None) or (self.detected_ctcss_hz is not None and abs(self.detected_ctcss_hz - self.ctcss_hz) <= 1.5)
                        if pl_ok:
                            self._push_live_analog(live_audio, flush=False)

                if not use_staging:
                    # fsk_data & digital_voice: commit directly to RECORDING (decoder handles sync/preamble)
                    self.recording_chunks = [audio_16k]
                    self.recorded_samples = audio_16k.size
                else:
                    self.staging_chunks = [audio_16k]
                    self.staging_samples = audio_16k.size
                    self.staging_elapsed_ms = block_ms

                    # Evaluate speech/tone energy on the live trigger chunk (not pre-roll noise)
                    if (not use_speech_gate) or chunk_has_voice_energy(live_audio, AUDIO_RATE):
                        self.active_speech_ms += block_ms

                    if self.active_speech_ms >= stage_target_ms:
                        self._promote_staging_to_recording()
            else:
                self._push_pre_iq(iq)

        elif self.state == "staging":
            audio_16k = self._demodulate(iq)
            self._push_pre_iq(iq)
            self.staging_chunks.append(audio_16k)
            self.staging_samples += audio_16k.size
            self.staging_elapsed_ms += block_ms
            if self.snr_db > self.tx_peak_snr_db:
                self.tx_peak_snr_db = self.snr_db

            if self.snr_db >= eff_close_db:
                self.hang_elapsed_ms = 0.0
                if (not use_speech_gate) or chunk_has_voice_energy(audio_16k, AUDIO_RATE):
                    self.active_speech_ms += block_ms
            else:
                self.hang_elapsed_ms += block_ms

            if self.live_audio_cb is not None and self.modulation not in DIGITAL_VOICE_MODES and self.modulation not in LORA_MODES and self.modulation not in ISM_MODES:
                pl_ok = (self.ctcss_hz is None) or (self.detected_ctcss_hz is not None and abs(self.detected_ctcss_hz - self.ctcss_hz) <= 1.5)
                if pl_ok and self.hang_elapsed_ms <= 280.0:
                    self._push_live_analog(audio_16k, flush=False)

            # CW inter-character spaces need longer bridge during staging than voice kerchunks
            stage_drop_hang_ms = min(effective_hang_ms, 800.0 if policy == "cw" else 350.0)
            if self.active_speech_ms >= stage_target_ms:
                self._promote_staging_to_recording()
            elif self.hang_elapsed_ms >= stage_drop_hang_ms or self.staging_elapsed_ms >= max_staging_ms:
                self._discard_staging()

        else:  # self.state == "recording"
            audio_16k = self._demodulate(iq)
            self._push_pre_iq(iq)
            self.recording_chunks.append(audio_16k)
            self.recorded_samples += audio_16k.size
            if self.snr_db > self.tx_peak_snr_db:
                self.tx_peak_snr_db = self.snr_db

            if self.snr_db >= eff_close_db:
                self.hang_elapsed_ms = 0.0
            else:
                self.hang_elapsed_ms += block_ms

            if self.live_audio_cb is not None:
                if self.modulation in DIGITAL_VOICE_MODES:
                    self._trigger_live_dv_decode(flush=False)
                elif self.modulation not in LORA_MODES and self.modulation not in ISM_MODES:
                    pl_ok = (self.ctcss_hz is None) or (self.detected_ctcss_hz is not None and abs(self.detected_ctcss_hz - self.ctcss_hz) <= 1.5)
                    if pl_ok and self.hang_elapsed_ms <= 280.0:
                        self._push_live_analog(audio_16k, flush=False)

            dur_sec = self.recorded_samples / AUDIO_RATE
            if self.hang_elapsed_ms >= effective_hang_ms or dur_sec >= self.max_tx_sec:
                completed_clip = self._finalize_clip()

        return completed_clip

    def _promote_staging_to_recording(self) -> None:
        self.state = "recording"
        self.recording_chunks = self.staging_chunks
        self.recorded_samples = self.staging_samples
        self.staging_chunks = []
        self.staging_samples = 0

    def _discard_staging(self) -> None:
        if self.live_audio_cb is not None:
            self._push_live_analog(np.empty(0, dtype=np.float32), flush=True)
        self.state = "idle"
        self.staging_chunks = []
        self.staging_samples = 0
        self.staging_elapsed_ms = 0.0
        self.active_speech_ms = 0.0
        self.hang_elapsed_ms = 0.0
        self.tx_ctcss_votes = []
        self.detected_ctcss_hz = None
        self.digital_chunks_22k = []
        self.digital_voice_chunks_48k = []
        self.lora_iq_chunks = []

    def flush_active_clip(self) -> Optional[Dict[str, Any]]:
        if self.state == "recording" and self.recorded_samples > 0:
            return self._finalize_clip()
        if self.state == "staging":
            self._discard_staging()
        return None

    def _finalize_clip(self) -> Optional[Dict[str, Any]]:
        if self.live_audio_cb is not None:
            if self.modulation in DIGITAL_VOICE_MODES:
                self._trigger_live_dv_decode(flush=True)
            else:
                self._push_live_analog(np.empty(0, dtype=np.float32), flush=True)
        self.state = "idle"
        self.staging_chunks = []
        self.staging_samples = 0
        self.staging_elapsed_ms = 0.0
        self.active_speech_ms = 0.0
        if not self.recording_chunks:
            return None

        full_audio = np.concatenate(self.recording_chunks)
        self.recording_chunks = []
        self.recorded_samples = 0

        raw_22k = (
            np.concatenate(self.digital_chunks_22k)
            if self.digital_chunks_22k
            else np.empty(0, dtype=np.float32)
        )
        self.digital_chunks_22k = []

        if self.digital_voice_chunks_48k:
            raw_dv_native = np.concatenate(self.digital_voice_chunks_48k)
            raw_48k = resample_poly_1d(raw_dv_native, self.fs_ch, DSD_RATE)
        else:
            raw_48k = np.empty(0, dtype=np.float32)
        self.digital_voice_chunks_48k = []

        lora_iq = (
            np.concatenate(self.lora_iq_chunks)
            if self.lora_iq_chunks
            else np.empty(0, dtype=np.complex64)
        )
        self.lora_iq_chunks = []

        ctcss_votes = list(self.tx_ctcss_votes)
        self.tx_ctcss_votes = []
        self.detected_ctcss_hz = None
        detected_ctcss: Optional[float] = None
        if ctcss_votes:
            vals, counts = np.unique(ctcss_votes, return_counts=True)
            detected_ctcss = float(vals[int(np.argmax(counts))])

        # Optional CTCSS / PL Tone Squelch gate on NFM/FM channels
        if self.ctcss_hz is not None and self.modulation in ("nfm", "fm"):
            matched = any(abs(v - self.ctcss_hz) <= 1.5 for v in ctcss_votes)
            if not matched:
                log.debug(
                    "Discarded %s clip: required CTCSS %.1f Hz not detected (saw %s)",
                    self.label,
                    self.ctcss_hz,
                    detected_ctcss,
                )
                return None

        # Trim excessive silent hang tail while keeping 250 ms natural release
        excess_hang_ms = max(0.0, self.hang_elapsed_ms - 250.0)
        trim_samples = int(round(AUDIO_RATE * excess_hang_ms / 1000.0))
        if trim_samples > 0 and full_audio.size > trim_samples + int(AUDIO_RATE * 0.25):
            full_audio = full_audio[:-trim_samples]
        if raw_48k.size > 0 and excess_hang_ms > 0.0:
            trim_48k = int(round(DSD_RATE * excess_hang_ms / 1000.0))
            if trim_48k > 0 and raw_48k.size > trim_48k + int(DSD_RATE * 0.25):
                raw_48k = raw_48k[:-trim_48k]

        duration_sec = full_audio.size / AUDIO_RATE
        # Mode-aware minimum clip floor so short APRS/POCSAG packets, CW callsigns, and digital frames are never dropped
        if self.gate_policy == "fsk_data":
            min_clip_sec = 0.20
        elif self.gate_policy == "digital_voice":
            min_clip_sec = 0.25
        elif self.gate_policy == "cw":
            min_clip_sec = min(self.min_tx_sec, 0.70)
        else:
            min_clip_sec = self.min_tx_sec
        if duration_sec < min_clip_sec:
            return None

        # Normalize peak gently to -1 dBFS if signal is weak
        peak = float(np.max(np.abs(full_audio)) + 1e-9)
        if peak > 0.02:
            gain = min(4.0, 0.88 / peak)
            full_audio = np.clip(full_audio * gain, -0.98, 0.98).astype(np.float32)

        is_cw = False
        cw_metrics: Dict[str, float] = {}
        if self.cw_filter and self.modulation not in DIGITAL_TEXT_MODES and self.modulation not in DIGITAL_VOICE_MODES and self.modulation not in LORA_MODES:
            is_cw, cw_metrics = detect_cw_burst(full_audio, AUDIO_RATE)

        started_dt = self.tx_started_utc or datetime.now(timezone.utc)
        return {
            "channel_id": self.channel_id,
            "label": self.label,
            "freq_hz": self.freq_hz,
            "modulation": self.modulation,
            "bandwidth_hz": self.bandwidth_hz,
            "invert_polarity": self.invert_polarity,
            "started_dt": started_dt,
            "duration_sec": duration_sec,
            "peak_snr_db": self.tx_peak_snr_db,
            "noise_floor_db": self.tx_noise_floor_db,
            "audio_16k": full_audio,
            "raw_22k": raw_22k,
            "raw_48k": raw_48k,
            "lora_iq": lora_iq,
            "fs_ch": float(self.fs_ch),
            "detected_ctcss_hz": detected_ctcss,
            "is_cw": is_cw,
            "cw_metrics": cw_metrics,
        }

    def telemetry_dict(self) -> Dict[str, Any]:
        eff_open, eff_close = self.effective_thresholds()
        cal_rem = max(0, int(math.ceil(self.cal_end_mono - time.monotonic()))) if self.calibrating else 0
        return {
            "channel_id": self.channel_id,
            "label": self.label,
            "freq_hz": self.freq_hz,
            "modulation": self.modulation,
            "invert_polarity": self.invert_polarity,
            "device_id": self.device_id,
            "rssi_db": round(self.rssi_db, 1),
            "noise_floor_db": round(self.noise_floor_db, 1),
            "snr_db": round(self.snr_db, 1),
            "squelch_open_db": self.squelch_open_db,
            "squelch_close_db": self.squelch_close_db,
            "effective_open_db": round(eff_open, 1),
            "effective_close_db": round(eff_close, 1),
            "global_offset_db": round(self.global_offset_db, 1),
            "calibrating": self.calibrating,
            "cal_remaining_sec": cal_rem,
            "ctcss_hz": self.ctcss_hz,
            "detected_ctcss_hz": self.detected_ctcss_hz,
            "gate_policy": self.gate_policy,
            "squelch_state": self.state,
            "staging": self.state == "staging",
            "squelch_open": self.state == "recording",
            "recording": self.state == "recording",
            "held": self.is_held,
        }


class FFTChannelizer:
    """
    Vectorized Overlap-Save Complex FFT Channelizer.
    Extracts N narrowband channels simultaneously from one wideband IQ stream
    with exact frame-to-frame phase continuity and sub-Hz center accuracy.
    """

    def __init__(
        self,
        sample_rate: int,
        center_hz: int,
        channels: List[Dict[str, Any]],
        pre_trigger_ms: int = 500,
        min_tx_ms: int = 450,
        max_tx_sec: float = 180.0,
        device_id: Optional[int] = None,
        global_offset_db: float = 0.0,
        on_calibration_done=None,
        on_ism_packet=None,
    ):
        self.sample_rate = int(sample_rate)
        self.center_hz = int(center_hz)
        # Support Wideband Broadcast FM (200 kHz BW -> fs_ch >= 240 kHz) and ISM rtl_433 (250 kHz) automatically,
        # while keeping narrowband channels lean at K_out=32 (fs_ch >= 24 kHz).
        has_lora = any(
            str(ch.get("modulation") or "").lower() in LORA_MODES
            for ch in channels
        )
        has_ism = any(
            str(ch.get("modulation") or "").lower() in ISM_MODES
            for ch in channels
        )
        has_wfm = any(
            str(ch.get("modulation") or "").lower() == "wfm" or float(ch.get("bandwidth_hz") or 0) >= 80_000
            for ch in channels
        )
        has_dv = any(
            str(ch.get("modulation") or "").lower() in DIGITAL_VOICE_MODES
            for ch in channels
        )
        if has_lora:
            self.k_out = 512
            min_fs_ch = min(self.sample_rate, 500_000)
        elif has_ism:
            self.k_out = 256
            min_fs_ch = min(self.sample_rate, 250_000)
        elif has_wfm:
            self.k_out = 256
            min_fs_ch = 240_000
        elif has_dv:
            # 4FSK/C4FM digital voice (DMR/P25/NXDN/YSF): fs_ch >= 48 kHz & 17-tap Kaiser FIR -> clean symbol eye!
            self.k_out = 64
            min_fs_ch = 48_000
        else:
            self.k_out = 32
            min_fs_ch = 24_000
        self.hop_out = (3 * self.k_out) // 4

        # Pick power-of-2 N_fft so channel baseband rate fs_ch >= min_fs_ch
        n_fft = 1024
        while n_fft < 16384 and (self.sample_rate * self.k_out) / (n_fft * 2) >= min_fs_ch:
            n_fft *= 2
        self.n_fft = n_fft
        self.hop_in = (3 * self.n_fft) // 4
        self.fs_ch = (self.sample_rate * self.k_out) / float(self.n_fft)
        self.bin_hz = self.sample_rate / float(self.n_fft)
        self.scale = np.float32(self.k_out / float(self.n_fft))

        # Overlap tail buffer (N_fft - hop_in = N_fft // 4 samples)
        self.overlap_tail = np.zeros(self.n_fft - self.hop_in, dtype=np.complex64)
        self.frame_mod4 = 0
        # Exact conjugate phase correction for 75%-hop overlap-save:
        # exp(-j * 2*pi * b_k * m * (3/4)) = exp(+j * pi/2 * b_k * m) = (+j)^((b_k * m) % 4)
        self._phase4_lut = np.array([1 + 0j, 0 + 1j, -1 + 0j, 0 - 1j], dtype=np.complex64)

        # Build per-channel extraction metadata + pipelines
        self.ch_specs: List[Dict[str, Any]] = []
        self.pipelines: Dict[int, ChannelPipeline] = {}

        # Standard FFT bin offsets around DC for K_out IFFT: [0..15, -16..-1]
        k_offsets = np.fft.fftfreq(self.k_out) * self.k_out
        k_offsets_int = k_offsets.astype(np.int64)
        fir_len = self.k_out - self.hop_out + 1  # 9 taps -> exact zero circular aliasing!

        for ch in channels:
            freq_hz = int(ch["freq_hz"])
            df = freq_hz - self.center_hz
            b_k = int(round(df / self.bin_hz))
            df_res = df - b_k * self.bin_hz
            bin_indices = (b_k + k_offsets_int) % self.n_fft

            # Time-limited zero-phase Kaiser FIR lowpass filter (eliminates frame-rate aliasing)
            ch_mod = str(ch.get("modulation") or "nfm").lower()
            if ch_mod == "nxdn":
                ch_mod = "nxdn48"
            bw = float(ch.get("bandwidth_hz") or (6250 if ch_mod == "nxdn48" else 12500))
            if ch_mod in ("dmr", "p25", "ysf", "digital"):
                # Never choke 12.5 kHz 4FSK/C4FM symbols even if channel was saved with narrower BW (e.g. 6250 Hz)
                bw = max(bw, 12500.0)
                cutoff_hz = min(self.fs_ch * 0.42, max(6500.0, bw * 0.55))
            elif ch_mod == "nxdn48":
                # Tight +/-3.8 kHz (~7.6 kHz passband) channelizer low-pass tuned for 6.25 kHz NEXEDGE 4800
                cutoff_hz = min(self.fs_ch * 0.42, 3800.0)
            elif ch_mod == "nxdn96":
                # +/-6.25 kHz (12.5 kHz passband) channelizer low-pass for NEXEDGE 9600
                cutoff_hz = min(self.fs_ch * 0.42, 6250.0)
            elif ch_mod == "dstar":
                bw = max(bw, 8000.0)
                cutoff_hz = min(self.fs_ch * 0.42, max(4500.0, bw * 0.55))
            else:
                cutoff_hz = min(self.fs_ch * 0.42, max(3500.0, bw * 0.55))
            h_fir = sp_signal.firwin(fir_len, cutoff_hz, fs=self.fs_ch, window=("kaiser", 6.0))
            h_pad = np.zeros(self.k_out, dtype=np.float64)
            half = fir_len // 2
            h_pad[: half + 1] = h_fir[half:]
            h_pad[self.k_out - half :] = h_fir[:half]
            h_mask = np.real(np.fft.fft(h_pad)).astype(np.float32) * self.scale

            pipe = ChannelPipeline(
                channel=ch,
                fs_ch=self.fs_ch,
                pre_trigger_ms=pre_trigger_ms,
                min_tx_ms=min_tx_ms,
                max_tx_sec=max_tx_sec,
                device_id=device_id,
                global_offset_db=global_offset_db,
                on_calibration_done=on_calibration_done,
                on_ism_packet=on_ism_packet,
            )
            self.pipelines[pipe.channel_id] = pipe
            self.ch_specs.append(
                {
                    "channel_id": pipe.channel_id,
                    "pipeline": pipe,
                    "b_k": b_k,
                    "odd_bin": (b_k & 1) != 0,
                    "bin_indices": bin_indices,
                    "h_mask": h_mask,
                    "omega_res": float(-2.0 * np.pi * df_res / self.fs_ch),
                    "rotor_phase": 0.0,
                }
            )

    def process_iq(self, iq_samples: np.ndarray) -> List[Dict[str, Any]]:
        """Process a chunk of complex64 wideband IQ samples and return any completed clips."""
        if iq_samples.size == 0 or not self.ch_specs:
            return []

        buf = np.concatenate((self.overlap_tail, iq_samples.astype(np.complex64, copy=False)))
        n_total = buf.size
        if n_total < self.n_fft:
            self.overlap_tail = buf
            return []

        n_frames = (n_total - self.n_fft) // self.hop_in + 1
        consumed = n_frames * self.hop_in
        self.overlap_tail = buf[consumed:].copy()

        # Zero-copy strided 2D view of overlapping frames (n_frames, n_fft)
        itemsize = buf.strides[0]
        frames = np.lib.stride_tricks.as_strided(
            buf,
            shape=(n_frames, self.n_fft),
            strides=(self.hop_in * itemsize, itemsize),
        )

        # Single wideband complex64 FFT for ALL channels in this window!
        spectrum = sp_fft.fft(frames, axis=1, workers=1)

        # Frame indices mod 4 for exact 75%-hop phase continuity: (-j)^((b_k * m) % 4)
        frame_idx = (self.frame_mod4 + np.arange(n_frames, dtype=np.int64)) & 3
        self.frame_mod4 = int((self.frame_mod4 + n_frames) & 3)

        q_start = (self.k_out - self.hop_out) // 2  # 2
        q_end = q_start + self.hop_out              # 14
        n_out = n_frames * self.hop_out
        sample_idx = np.arange(n_out, dtype=np.float32)

        completed_clips: List[Dict[str, Any]] = []

        for spec in self.ch_specs:
            # Slice K_out bins and apply frequency-domain channel filter
            x_ch = spectrum[:, spec["bin_indices"]] * spec["h_mask"]
            b_mod4 = spec["b_k"] & 3
            if b_mod4 != 0:
                x_ch *= self._phase4_lut[(b_mod4 * frame_idx) & 3][:, None]

            # Tiny K_out-point complex64 IFFT and keep alias-free middle 12 samples
            y_frames = sp_fft.ifft(x_ch, axis=1, workers=1)
            y_valid = y_frames[:, q_start:q_end].reshape(-1)

            # Apply exact residual frequency shift to center channel at 0.00 Hz
            omega = spec["omega_res"]
            if abs(omega) > 1e-12:
                phases = spec["rotor_phase"] + omega * sample_idx
                rotor = np.exp(1j * phases).astype(np.complex64)
                y_valid = y_valid * rotor
                spec["rotor_phase"] = float((spec["rotor_phase"] + omega * n_out) % (2.0 * np.pi))

            clip = spec["pipeline"].process_baseband(y_valid)
            if clip is not None:
                completed_clips.append(clip)

        return completed_clips

    def extract_baseband_single(self, iq_samples: np.ndarray) -> np.ndarray:
        """Extract raw complex64 baseband IQ for channel 0 without running squelch state machine
        (used by live open-squelch Discovery Audio Monitor)."""
        if iq_samples.size == 0 or not self.ch_specs:
            return np.empty(0, dtype=np.complex64)

        buf = np.concatenate((self.overlap_tail, iq_samples.astype(np.complex64, copy=False)))
        n_total = buf.size
        if n_total < self.n_fft:
            self.overlap_tail = buf
            return np.empty(0, dtype=np.complex64)

        n_frames = (n_total - self.n_fft) // self.hop_in + 1
        consumed = n_frames * self.hop_in
        self.overlap_tail = buf[consumed:].copy()

        itemsize = buf.strides[0]
        frames = np.lib.stride_tricks.as_strided(
            buf,
            shape=(n_frames, self.n_fft),
            strides=(self.hop_in * itemsize, itemsize),
        )
        spectrum = sp_fft.fft(frames, axis=1, workers=1)
        frame_idx = (self.frame_mod4 + np.arange(n_frames, dtype=np.int64)) & 3
        self.frame_mod4 = int((self.frame_mod4 + n_frames) & 3)

        q_start = (self.k_out - self.hop_out) // 2
        q_end = q_start + self.hop_out
        n_out = n_frames * self.hop_out
        sample_idx = np.arange(n_out, dtype=np.float32)

        spec = self.ch_specs[0]
        x_ch = spectrum[:, spec["bin_indices"]] * spec["h_mask"]
        b_mod4 = spec["b_k"] & 3
        if b_mod4 != 0:
            x_ch *= self._phase4_lut[(b_mod4 * frame_idx) & 3][:, None]

        y_frames = sp_fft.ifft(x_ch, axis=1, workers=1)
        y_valid = y_frames[:, q_start:q_end].reshape(-1)
        omega = spec["omega_res"]
        if abs(omega) > 1e-12:
            phases = spec["rotor_phase"] + omega * sample_idx
            rotor = np.exp(1j * phases).astype(np.complex64)
            y_valid = y_valid * rotor
            spec["rotor_phase"] = float((spec["rotor_phase"] + omega * n_out) % (2.0 * np.pi))
        return y_valid

    def close(self) -> None:
        for pipe in self.pipelines.values():
            pipe.close()

    def flush_all(self) -> List[Dict[str, Any]]:
        clips = []
        for spec in self.ch_specs:
            c = spec["pipeline"].flush_active_clip()
            if c is not None:
                clips.append(c)
        return clips

    def get_telemetry(self) -> List[Dict[str, Any]]:
        return [spec["pipeline"].telemetry_dict() for spec in self.ch_specs]


class AudioClipWriter(threading.Thread):
    """Background worker encoding finished clips to MP3 + queue WAV + SQLite insert."""

    def __init__(self, db: DBClient, event_callback=None):
        super().__init__(daemon=True, name="AudioClipWriter")
        self.db = db
        self.event_callback = event_callback
        self.q: queue.Queue = queue.Queue(maxsize=128)
        self.stop_event = threading.Event()

    def enqueue(self, clip: Dict[str, Any]) -> None:
        try:
            self.q.put_nowait(clip)
        except queue.Full:
            log.warning("Clip writer queue full; dropping clip for %s", clip.get("label"))

    def stop(self) -> None:
        self.stop_event.set()
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass

    def run(self) -> None:
        while not self.stop_event.is_set() or not self.q.empty():
            try:
                clip = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            if clip is None:
                break
            try:
                self._write_clip(clip)
            except Exception as exc:
                log.exception("Failed writing clip for %s: %s", clip.get("label"), exc)

    def _write_clip(self, clip: Dict[str, Any]) -> None:
        settings = self.db.get_settings()
        bitrate = f"{int(settings.get('audio_bitrate_kbps', 48))}k"
        try:
            min_whisper_snr_db = float(settings.get("whisper_min_snr_db", 10.0))
        except (TypeError, ValueError):
            min_whisper_snr_db = 10.0

        peak_snr_db = float(clip["peak_snr_db"])
        mod = (clip.get("modulation") or "nfm").lower()
        is_lora_mode = mod in LORA_MODES
        is_digital_mode = mod in DIGITAL_TEXT_MODES
        is_digital_voice = mod in DIGITAL_VOICE_MODES

        audio_16k: np.ndarray = clip["audio_16k"]
        clip_duration_sec: float = float(clip["duration_sec"])

        digital_text = ""
        digital_model = ""
        dv_meta = ""
        dv_proto = ("NXDN48" if mod == "nxdn" else mod.upper())
        dv_encrypted = False
        dv_sync = False
        dv_voice_decoded = False
        dv_site: Optional[Dict[str, Any]] = None
        clip_metadata: Optional[Dict[str, Any]] = None

        if is_lora_mode:
            lora_iq = clip.get("lora_iq")
            fs_ch = float(clip.get("fs_ch") or 500_000.0)
            if lora_iq is not None and lora_iq.size >= 1024:
                pkts = decode_lora_iq_auto(lora_iq, fs_ch, mode_hint=mod, freq_hz=float(clip.get("freq_hz") or 0))
                if pkts:
                    digital_text = "\n".join(p.summary for p in pkts)
                    digital_model = f"lora-css ({pkts[0].protocol})"
                else:
                    det = detect_lora_chirp_iq(lora_iq, fs_ch, freq_hz=float(clip.get("freq_hz") or 0))
                    if det:
                        digital_text = f"[{det['summary']} — partial/CRC-failed frame]"
                        digital_model = f"lora-css ({det.get('protocol', mod)})"
                    else:
                        digital_model = f"lora-css ({mod})"
            else:
                digital_model = f"lora-css ({mod})"
        elif is_digital_mode:
            raw_22k = clip.get("raw_22k")
            if raw_22k is None or raw_22k.size < 500:
                raw_22k = resample_linear_1d(audio_16k, AUDIO_RATE, MULTIMON_RATE)
            digital_text, digital_model = run_multimon_ng(mod, raw_22k)
        elif is_digital_voice:
            dv_voice, dv_meta, dv_encrypted, dv_proto, dv_sync, dv_site = run_dsd_fme(
                mod,
                clip.get("raw_48k"),
                int(clip.get("bandwidth_hz") or (6250 if mod in ("nxdn", "nxdn48") else 12500)),
                freq_hz=clip.get("freq_hz"),
                context=f"clip:{clip.get('label', '')}",
                invert_polarity=bool(clip.get("invert_polarity")),
            )
            dv_voice_sec = (dv_voice.size / float(AUDIO_RATE)) if dv_voice is not None else 0.0
            dv_valid_nxdn = bool(dv_site and dv_site.get("valid_nxdn_frame"))
            if dv_voice is not None and dv_voice_sec >= 0.25:
                audio_16k = dv_voice
                clip_duration_sec = float(dv_voice_sec)
                dv_voice_decoded = True
            elif DSD_FME_BIN and not dv_encrypted:
                # NXDN false-sync guardrail: drop clips with voice < 0.25s AND no valid CRC-passed SACCH/FACCH/SCCH frame
                # (i.e. IDLE / [FF] filler / CRC ERR / hop noise bursts).
                # Other digital voice modes (e.g. DMR): drop idle beacons & no-voice control bursts.
                should_drop = (not dv_valid_nxdn) if (mod in NXDN_MODES) else True
                if should_drop:
                    log.info(
                        "Dropped no-voice %s burst on %s (%.4f MHz, %.2fs, sync=%s%s)",
                        dv_proto,
                        clip.get("label", ""),
                        float(clip.get("freq_hz") or 0) / 1e6,
                        clip_duration_sec,
                        dv_sync,
                        f", {dv_meta}" if dv_meta else "",
                    )
                    return

            # Build structured clip metadata (proto, RAN, TG, RID, CC, NAC, slots, encrypted) for DB & Live UI badges
            clip_metadata = {
                "proto": dv_proto,
                "mode": "nxdn48" if mod == "nxdn" else mod,
                "ran": dv_site.get("ran") if dv_site else None,
                "tg": (dv_site.get("talkgroups")[0] if (dv_site and dv_site.get("talkgroups")) else None),
                "rid": (dv_site.get("sources")[0] if (dv_site and dv_site.get("sources")) else None),
                "cc": dv_site.get("cc") if dv_site else None,
                "nac": dv_site.get("nac") if dv_site else None,
                "slots": dv_site.get("slots") if dv_site else [],
                "callsign": dv_site.get("callsign") if dv_site else None,
                "system_type": dv_site.get("system_type") if dv_site else None,
                "encrypted": bool(dv_encrypted),
                "summary": dv_meta or (dv_site.get("summary") if dv_site else "") or dv_proto,
            }

        if is_digital_voice:
            low_snr_skip = dv_voice_decoded and (peak_snr_db < min_whisper_snr_db)
            should_queue_stt = dv_voice_decoded and (not low_snr_skip)
        else:
            low_snr_skip = (not clip["is_cw"]) and (not is_digital_mode) and (not is_lora_mode) and (peak_snr_db < min_whisper_snr_db)
            should_queue_stt = (not clip["is_cw"]) and (not is_digital_mode) and (not is_lora_mode) and (not low_snr_skip)

        # Apply fast in-memory spectral static gate & leading/trailing burst trim on analog voice clips
        is_analog_voice = (mod in ANALOG_VOICE_MODES) and (not clip["is_cw"])
        if is_analog_voice and audio_16k.size >= int(AUDIO_RATE * 0.25):
            audio_16k = attenuate_static_bursts(audio_16k, AUDIO_RATE)
            clip_duration_sec = float(audio_16k.size / AUDIO_RATE)

        started_dt: datetime = clip["started_dt"]
        local_dt = started_dt.astimezone()
        safe_label = sanitize_label(clip["label"])
        freq_hz = int(clip["freq_hz"])
        base_name = f"{safe_label}_{local_dt.strftime('%Y%m%d_%H%M%S')}_{freq_hz}"
        mp3_name = f"{base_name}.mp3"
        mp3_path = os.path.join(RECORDINGS_DIR, mp3_name)
        wav_tmp_path = os.path.join(QUEUE_DIR, f".{base_name}.tmp.wav")
        wav_queue_path = os.path.join(QUEUE_DIR, f"{base_name}.wav")

        sf.write(wav_tmp_path, audio_16k, AUDIO_RATE, subtype="PCM_16")

        # Encode MP3 via ffmpeg (with analog voice denoise/compand filter chain)
        final_filename = mp3_name
        try:
            ff_cmd = [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                wav_tmp_path,
            ]
            if is_analog_voice:
                ff_cmd.extend(["-af", ANALOG_VOICE_FFMPEG_AF])
            elif is_digital_voice and dv_voice_decoded:
                # Apply gentle voice polish ONLY AFTER dsd-fme vocoder outputs clear PCM speech
                ff_cmd.extend(["-af", DIGITAL_VOICE_FFMPEG_AF])
            ff_cmd.extend([
                "-ac",
                "1",
                "-ar",
                str(AUDIO_RATE),
                "-b:a",
                bitrate,
                mp3_path,
            ])
            proc = subprocess.run(
                ff_cmd,
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0 or not os.path.exists(mp3_path):
                log.warning("ffmpeg MP3 encode failed (%s); falling back to WAV", proc.stderr.decode("utf-8", "ignore"))
                fallback_wav = f"{base_name}.wav"
                os.replace(wav_tmp_path, os.path.join(RECORDINGS_DIR, fallback_wav))
                final_filename = fallback_wav
                if should_queue_stt:
                    sf.write(wav_queue_path, audio_16k, AUDIO_RATE, subtype="PCM_16")
            else:
                if should_queue_stt:
                    # Atomically publish WAV to data/queue/ for stt_worker.py
                    os.replace(wav_tmp_path, wav_queue_path)
                else:
                    os.remove(wav_tmp_path)
        except Exception as exc:
            log.warning("MP3 encoding error: %s", exc)
            if os.path.exists(wav_tmp_path):
                fallback_wav = f"{base_name}.wav"
                os.replace(wav_tmp_path, os.path.join(RECORDINGS_DIR, fallback_wav))
                final_filename = fallback_wav

        if is_lora_mode or is_digital_mode:
            status = "done"
            init_transcript = digital_text if digital_text else f"[No valid {mod.upper()} frames decoded]"
            model_used = digital_model
        elif is_digital_voice:
            if not DSD_FME_BIN:
                status = "done"
                init_transcript = f"[dsd-fme not installed on host for {mod.upper()}]"
                model_used = "dsd-fme"
            elif dv_voice_decoded:
                if low_snr_skip:
                    status = "skipped_low_snr"
                    init_transcript = f"[Skipped: SNR {peak_snr_db:.1f} dB]"
                    model_used = f"dsd-fme ({mod})"
                else:
                    status = "queued"
                    init_transcript = ""
                    model_used = f"dsd-fme ({mod})"
            elif dv_encrypted:
                status = "done"
                init_transcript = f"[Encrypted {dv_proto} Voice{(' — ' + dv_meta) if dv_meta else ''}]"
                model_used = f"dsd-fme ({mod})"
            elif dv_sync:
                status = "done"
                init_transcript = f"[{dv_proto} sync/data — no voice frames{(' (' + dv_meta + ')') if dv_meta else ''}]"
                model_used = f"dsd-fme ({mod})"
            else:
                status = "done"
                init_transcript = f"[No {mod.upper()} digital voice frames decoded]"
                model_used = f"dsd-fme ({mod})"
        elif clip["is_cw"]:
            status = "filtered_cw"
            init_transcript, model_used = decode_detected_cw_or_dtmf(
                clip["audio_16k"], clip.get("cw_metrics") or {}
            )
        elif low_snr_skip:
            status = "skipped_low_snr"
            init_transcript = f"[Skipped: SNR {peak_snr_db:.1f} dB]"
            model_used = ""
        else:
            status = "queued"
            init_transcript = ""
            model_used = ""

        pl_hz = clip.get("detected_ctcss_hz")
        if is_digital_voice and (dv_meta or dv_voice_decoded or dv_sync):
            dv_tag = dv_meta if dv_meta else dv_proto
            clip_label = f"{clip['label']} [{dv_tag}]"
        elif pl_hz:
            clip_label = f"{clip['label']} [PL {pl_hz:.1f}]"
        else:
            clip_label = clip["label"]

        meta_json_str = json.dumps(clip_metadata) if clip_metadata else None
        tx_id = self.db.insert_transcription(
            channel_id=clip["channel_id"],
            label=clip_label,
            freq_hz=freq_hz,
            started_at=started_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            duration_sec=clip_duration_sec,
            peak_snr_db=peak_snr_db,
            noise_floor_db=clip["noise_floor_db"],
            filename=final_filename,
            status=status,
            transcript=init_transcript,
            model_used=model_used,
            metadata_json=meta_json_str,
        )

        # Write tiny sidecar JSON alongside queue WAV so stt_worker knows exact tx_id immediately
        if should_queue_stt and os.path.exists(wav_queue_path):
            meta_path = wav_queue_path + ".json"
            with open(meta_path, "w", encoding="utf-8") as mf:
                json.dump(
                    {
                        "id": tx_id,
                        "channel_id": clip["channel_id"],
                        "label": clip["label"],
                        "freq_hz": freq_hz,
                        "filename": final_filename,
                    },
                    mf,
                )

        log.info(
            "Saved %s (%.2fs, SNR %.1f dB, status=%s%s%s)",
            final_filename,
            clip_duration_sec,
            peak_snr_db,
            status,
            f", cw={clip['cw_metrics']}" if clip["is_cw"] else "",
            f", dv={dv_meta or dv_proto}" if is_digital_voice else "",
        )

        if self.event_callback:
            self.event_callback(
                {
                    "type": "recording_created",
                    "transcription": {
                        "id": tx_id,
                        "channel_id": clip["channel_id"],
                        "label": clip_label,
                        "freq_hz": freq_hz,
                        "started_at": started_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                        "duration_sec": round(clip_duration_sec, 2),
                        "peak_snr_db": round(peak_snr_db, 2),
                        "noise_floor_db": round(clip["noise_floor_db"], 2),
                        "filename": final_filename,
                        "status": status,
                        "model_used": model_used,
                        "transcript": init_transcript,
                        "metadata_json": meta_json_str,
                        "metadata": clip_metadata,
                    },
                }
            )


def analyze_discovery_spectrum(
    iq: np.ndarray,
    sample_rate: int,
    center_hz: int,
    step_hz: int = 12500,
    threshold_db: float = 11.0,
    usable_ratio: float = 0.78,
    dc_exclude_hz: float = 20_000.0,
    dc_interpolate: bool = True,
) -> Tuple[List[Dict[str, Any]], float, np.ndarray, np.ndarray]:
    """
    Compute 4096/8192-pt Hann-windowed averaged PSD of a wideband IQ dwell block and
    detect active RF emissions exceeding local 20th-percentile noise floor + threshold_db.
    - Removes per-block DC mean before windowing to prevent DC sidelobe leakage.
    - Crops outer roll-off skirts beyond usable_ratio and smoothly notches/interpolates
      the tiny central Zero-IF DC zone (+/- dc_exclude_hz) so single-hop parked sweeps
      and wide 85%-step sweeps have zero gaps and zero DC spikes.
    Returns (hits, window_noise_floor_db, usable_freqs_hz, usable_psd_db).
    """
    n_fft = 4096 if sample_rate <= 4_500_000 else 8192
    if iq.size < n_fft:
        return [], -100.0, np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float32)

    n_blocks = iq.size // n_fft
    trimmed = iq[: n_blocks * n_fft].reshape(n_blocks, n_fft)
    # Subtract per-block complex DC mean BEFORE Hann windowing to kill Zero-IF DC spike & skirts!
    trimmed = trimmed - np.mean(trimmed, axis=1, keepdims=True)

    win = np.hanning(n_fft).astype(np.float32)
    win_norm = float(np.sum(win * win))
    spec = sp_fft.fft(trimmed * win[None, :], axis=1, workers=1)
    psd = np.mean(spec.real * spec.real + spec.imag * spec.imag, axis=0) / (win_norm * n_fft + 1e-12)
    psd_shift = np.fft.fftshift(psd)
    psd_db = (10.0 * np.log10(psd_shift + 1e-13)).astype(np.float32)

    freqs_off = np.fft.fftshift(np.fft.fftfreq(n_fft, d=1.0 / sample_rate))
    half_usable = 0.5 * sample_rate * max(0.5, min(0.86, usable_ratio))
    if dc_interpolate:
        usable_mask = np.abs(freqs_off) <= half_usable
    else:
        usable_mask = (np.abs(freqs_off) <= half_usable) & (np.abs(freqs_off) >= float(dc_exclude_hz))
    u_off = freqs_off[usable_mask]
    u_db = psd_db[usable_mask].copy()
    u_freqs = center_hz + u_off

    if u_db.size < 32:
        return [], -100.0, u_freqs, u_db

    # Estimate smooth local 20th-percentile passband baseline independently on negative & positive
    # half-bands (~200 kHz segments, linearly interpolated) so:
    # 1) Strong continuous carriers (e.g. NOAA Weather 162.550 MHz) never poison the noise floor.
    # 2) Any analog IF / decimation passband ripple or roll-off is equalized out completely,
    #    eliminating periodic hop-to-hop sawtooth patterns while preserving exact true signal SNR!
    dc_mask = np.abs(u_off) < float(dc_exclude_hz)
    local_nf = np.empty_like(u_db)
    bin_hz = sample_rate / float(n_fft)
    seg_bins = max(48, int(round(200_000.0 / max(1.0, bin_hz))))
    for half_mask in ((u_off < 0) & (~dc_mask), (u_off > 0) & (~dc_mask)):
        idx_h = np.flatnonzero(half_mask)
        if idx_h.size == 0:
            continue
        n_seg = max(2, int(round(idx_h.size / float(seg_bins))))
        if n_seg > idx_h.size // 16:
            n_seg = max(1, idx_h.size // 16)
        if n_seg <= 1:
            local_nf[idx_h] = float(np.percentile(u_db[idx_h], 20))
            continue
        edges = np.linspace(0, idx_h.size, n_seg + 1, dtype=np.int64)
        anc_x = np.empty(n_seg, dtype=np.float64)
        anc_y = np.empty(n_seg, dtype=np.float64)
        for i in range(n_seg):
            sub = idx_h[edges[i] : edges[i + 1]]
            anc_x[i] = float(np.mean(u_off[sub]))
            anc_y[i] = float(np.percentile(u_db[sub], 20))
        local_nf[idx_h] = np.interp(u_off[idx_h], anc_x, anc_y).astype(np.float32)

    valid_nf_bins = u_db[~dc_mask] if np.any(~dc_mask) else u_db
    med_nf = float(np.percentile(valid_nf_bins, 25))
    if np.any(dc_mask):
        local_nf[dc_mask] = med_nf
    snr_arr = u_db - local_nf
    if np.any(dc_mask):
        snr_arr[dc_mask] = 0.0
    # Flatten display PSD to the calibrated window noise floor while preserving exact true SNR per bin
    u_db_flat = (med_nf + snr_arr).astype(np.float32)
    above = snr_arr >= float(threshold_db)

    hits: List[Dict[str, Any]] = []
    if np.any(above):
        # Group contiguous bins above threshold at native ~500-976 Hz resolution before channel snapping
        idx_above = np.where(above)[0]
        groups: List[List[int]] = [[int(idx_above[0])]]
        gap_hz = max(6250.0, float(step_hz))
        for idx in idx_above[1:]:
            if (u_freqs[int(idx)] - u_freqs[groups[-1][-1]]) <= gap_hz:
                groups[-1].append(int(idx))
            else:
                groups.append([int(idx)])

        seen_snapped = {}
        for g in groups:
            g_arr = np.asarray(g, dtype=np.int64)
            pk_local = g_arr[int(np.argmax(snr_arr[g_arr]))]
            raw_freq = float(u_freqs[pk_local])
            snapped = int(round(raw_freq / step_hz) * step_hz)
            pk_snr = float(snr_arr[pk_local])
            pk_nf = float(local_nf[pk_local])
            raw_bw_hz = int(round((g_arr[-1] - g_arr[0] + 1) * bin_hz))
            est_bw = int(max(6250, min(25000, round(raw_bw_hz / 6250) * 6250)))
            if snapped not in seen_snapped or pk_snr > seen_snapped[snapped]["snr_db"]:
                seen_snapped[snapped] = {
                    "freq_hz": snapped,
                    "snr_db": round(pk_snr, 2),
                    "noise_floor_db": round(pk_nf, 2),
                    "est_bandwidth_hz": est_bw,
                    "raw_bandwidth_hz": raw_bw_hz,
                }
        hits = list(seen_snapped.values())

    return hits, med_nf, u_freqs, u_db_flat


def _usb_reset_by_serial(serial: str) -> bool:
    """Issue Linux USBDEVFS_RESET ioctl on the specific USB device matching serial.
    Revives wedged RTL2832U bulk-IN endpoints that otherwise return SOAPY_SDR_TIMEOUT (-1)
    indefinitely until physically replugged."""
    if not serial:
        return False
    USBDEVFS_RESET = 0x5514
    for ser_path in glob.glob("/sys/bus/usb/devices/*/serial"):
        try:
            with open(ser_path, "r", encoding="utf-8", errors="ignore") as f:
                if f.read().strip() != str(serial).strip():
                    continue
            dev_dir = os.path.dirname(ser_path)
            with open(os.path.join(dev_dir, "busnum"), "r", encoding="utf-8") as bf:
                bus = int(bf.read().strip())
            with open(os.path.join(dev_dir, "devnum"), "r", encoding="utf-8") as df:
                dev = int(df.read().strip())
            dev_node = f"/dev/bus/usb/{bus:03d}/{dev:03d}"
            fd = os.open(dev_node, os.O_WRONLY)
            try:
                fcntl.ioctl(fd, USBDEVFS_RESET, 0)
            finally:
                os.close(fd)
            log.warning("Issued USBDEVFS_RESET on %s (serial=%s)", dev_node, serial)
            time.sleep(1.2)
            return True
        except Exception as exc:
            log.warning("USBDEVFS_RESET failed for serial=%s: %s", serial, exc)
    return False


def _open_soapy_device(device_cfg: Dict[str, Any]):
    """Shared safe SoapySDR opener used by both TunerThread and DiscoveryThread."""
    if SoapySDR is None:
        raise RuntimeError(f"SoapySDR Python bindings unavailable: {_SOAPY_IMPORT_ERR}")

    args: Dict[str, str] = {"driver": str(device_cfg["driver"])}
    serial = str(device_cfg.get("serial") or "").strip()
    if serial and serial != "default":
        args["serial"] = serial

    ds = device_cfg.get("device_settings") or {}
    if isinstance(ds, dict):
        for k in ("device_id", "index", "tuner", "mode"):
            if k in ds and ds[k] not in (None, ""):
                args[k] = str(ds[k])

    args_str = ",".join(f"{k}={v}" for k, v in args.items())
    log.info("Opening SoapySDR device %s with args: %s", device_cfg.get("id"), args_str)
    sdr = SoapySDR.Device(args_str)
    if isinstance(ds, dict):
        for k in ("if_mode", "rfnotch_ctrl", "dabnotch_ctrl", "rfgain_sel"):
            if k in ds and ds[k] not in (None, ""):
                try:
                    sdr.writeSetting(k, str(ds[k]))
                except Exception:
                    pass

    driver = str(device_cfg.get("driver") or "").lower()
    sample_rate = float(device_cfg.get("sample_rate") or 2_048_000)
    sdr.setSampleRate(SOAPY_SDR_RX, 0, sample_rate)
    try:
        if driver == "sdrplay":
            # SoapySDRPlay3 snaps IF bandwidth DOWN if requested < discrete step (e.g. 4 MHz -> 1.536 MHz!).
            # Select the smallest discrete hardware IF filter wide enough to cover the active sample rate cleanly.
            if sample_rate <= 2_050_000:
                sdrplay_bw = 1_536_001.0
            elif sample_rate <= 5_100_000:
                sdrplay_bw = 5_000_001.0
            elif sample_rate <= 6_100_000:
                sdrplay_bw = 6_000_001.0
            elif sample_rate <= 7_100_000:
                sdrplay_bw = 7_000_001.0
            else:
                sdrplay_bw = 8_000_001.0
            sdr.setBandwidth(SOAPY_SDR_RX, 0, sdrplay_bw)
        else:
            sdr.setBandwidth(SOAPY_SDR_RX, 0, sample_rate)
    except Exception:
        pass

    antenna = str(device_cfg.get("antenna") or "").strip()
    if antenna:
        try:
            sdr.setAntenna(SOAPY_SDR_RX, 0, antenna)
        except Exception as exc:
            log.warning("Device %s setAntenna(%s) ignored: %s", device_cfg.get("id"), antenna, exc)

    agc = bool(int(device_cfg.get("agc") or 0))
    try:
        sdr.setGainMode(SOAPY_SDR_RX, 0, agc)
    except Exception:
        pass

    if not agc and device_cfg.get("gain") is not None:
        try:
            req_gain = float(device_cfg["gain"])
            if driver == "sdrplay":
                # SoapySDRPlay3 exposes IFGR (20..59 dB) & RFGR (0..9) as GAIN REDUCTIONS (higher = MORE attenuation!).
                # Generic setGain(54) actually sets IFGR=54 / RFGR=9 (nearly deaf!). Invert UI gain properly so
                # higher UI Gain (0..59 dB) = higher sensitivity (lower RFGR + IFGR).
                norm = max(0.0, min(1.0, req_gain / 59.0))
                ifgr = int(round(59.0 - norm * 39.0))  # 59 (min sens) .. 20 (max sens)
                rfgr = int(round((1.0 - norm) * 8.0))  # 8 (min LNA)   .. 0 (max LNA)
                sdr.setGain(SOAPY_SDR_RX, 0, "RFGR", float(rfgr))
                sdr.setGain(SOAPY_SDR_RX, 0, "IFGR", float(ifgr))
                log.info(
                    "SDRplay device %s configured: UI gain %.1f dB -> RFGR=%d, IFGR=%d dB, BW=%.0f Hz, SR=%.0f Hz",
                    device_cfg.get("id"),
                    req_gain,
                    rfgr,
                    ifgr,
                    sdr.getBandwidth(SOAPY_SDR_RX, 0),
                    sdr.getSampleRate(SOAPY_SDR_RX, 0),
                )
            else:
                sdr.setGain(SOAPY_SDR_RX, 0, req_gain)
        except Exception as exc:
            log.warning("Device %s setGain ignored: %s", device_cfg.get("id"), exc)
    elif agc and driver == "sdrplay":
        try:
            rfgr_cfg = int(ds.get("rfgain_sel", 1)) if isinstance(ds, dict) and ds.get("rfgain_sel") not in (None, "") else 1
            sdr.setGain(SOAPY_SDR_RX, 0, "RFGR", float(max(0, min(9, rfgr_cfg))))
            log.info(
                "SDRplay device %s configured: AGC=ON, RFGR=%d, BW=%.0f Hz, SR=%.0f Hz",
                device_cfg.get("id"),
                rfgr_cfg,
                sdr.getBandwidth(SOAPY_SDR_RX, 0),
                sdr.getSampleRate(SOAPY_SDR_RX, 0),
            )
        except Exception:
            pass

    if isinstance(ds, dict) and ds.get("ppm"):
        try:
            sdr.setFrequencyCorrection(SOAPY_SDR_RX, 0, float(ds["ppm"]))
        except Exception:
            pass

    return sdr


class TunerThread(threading.Thread):
    """Owns one physical SoapySDR handle, runs FFTChannelizer, and releases cleanly on stop."""

    def __init__(
        self,
        plan: TunerPlan,
        db: DBClient,
        clip_writer: AudioClipWriter,
        settings: Dict[str, str],
        on_calibration_done=None,
        event_callback=None,
    ):
        super().__init__(daemon=True, name=f"Tuner-{plan.device['id']}")
        self.plan = plan
        self.device_cfg = dict(plan.device)
        self.device_id = int(self.device_cfg["id"])
        self.db = db
        self.clip_writer = clip_writer
        self.settings = dict(settings)
        self.on_calibration_done = on_calibration_done
        self.event_callback = event_callback
        self.stop_event = threading.Event()
        self.telemetry_lock = threading.Lock()
        self.latest_channels_telemetry: List[Dict[str, Any]] = []
        self.status = "starting"
        self.last_error: Optional[str] = None
        self.overflow_count = 0
        self.current_center_hz: Optional[int] = None
        self.current_window_idx = 0
        self.channelizers: List[FFTChannelizer] = []
        self.dwell_sec = self._resolve_dwell_sec(self.device_cfg, self.settings)
        self.hold_lock = threading.Lock()
        self.hold_channel_id: Optional[int] = None
        self.hold_window_idx: Optional[int] = None

    def set_hold(self, channel_id: Optional[int]) -> Optional[Dict[str, Any]]:
        """Lock this tuner onto the window containing channel_id and stream live squelched audio."""
        with self.hold_lock:
            for chz in list(self.channelizers):
                for p in chz.pipelines.values():
                    p.set_live_audio_callback(None)
            self.hold_channel_id = None
            self.hold_window_idx = None
            if channel_id is None:
                return None
            target_id = int(channel_id)
            for w_idx, chz in enumerate(list(self.channelizers)):
                pipe = chz.pipelines.get(target_id)
                if pipe is not None:
                    pipe.set_live_audio_callback(self.event_callback)
                    self.hold_channel_id = target_id
                    self.hold_window_idx = w_idx
                    log.info(
                        "Tuner %d (%s) HOLD locked onto %s (%.4f MHz, win=%d/%d)",
                        self.device_id,
                        self.device_cfg["label"],
                        pipe.label,
                        pipe.freq_hz / 1e6,
                        w_idx + 1,
                        len(self.plan.windows),
                    )
                    return {
                        "active": True,
                        "channel_id": pipe.channel_id,
                        "label": pipe.label,
                        "freq_hz": pipe.freq_hz,
                        "modulation": pipe.modulation,
                        "device_id": self.device_id,
                        "device_label": self.device_cfg["label"],
                    }
            # Fallback if channelizers are still initializing: check plan.windows
            for w_idx, win in enumerate(self.plan.windows):
                for ch in win.channels:
                    if int(ch["id"]) == target_id:
                        self.hold_channel_id = target_id
                        self.hold_window_idx = w_idx
                        return {
                            "active": True,
                            "channel_id": target_id,
                            "label": str(ch["label"]),
                            "freq_hz": int(ch["freq_hz"]),
                            "modulation": str(ch.get("modulation") or "nfm").lower(),
                            "device_id": self.device_id,
                            "device_label": self.device_cfg["label"],
                        }
            return None

    @staticmethod
    def _resolve_dwell_sec(device_cfg: Dict[str, Any], settings: Dict[str, str]) -> float:
        ds = device_cfg.get("device_settings") or {}
        raw = ds.get("window_dwell_ms") if isinstance(ds, dict) else None
        if raw in (None, ""):
            raw = settings.get("window_dwell_ms", 1500)
        try:
            ms = float(raw)
        except (TypeError, ValueError):
            ms = 1500.0
        return max(0.15, min(15.0, ms / 1000.0))

    def update_dwell(self, device_cfg: Dict[str, Any], settings: Dict[str, str]) -> None:
        self.device_cfg["device_settings"] = dict(device_cfg.get("device_settings") or {})
        self.dwell_sec = self._resolve_dwell_sec(device_cfg, settings)

    def stop(self) -> None:
        self.stop_event.set()

    def hot_update_channels(
        self,
        channels_by_id: Dict[int, Dict[str, Any]],
        global_offset_db: Optional[float] = None,
    ) -> int:
        """Apply squelch/hangtime/CW/label/global-offset edits live without reopening the SDR."""
        updated = 0
        for chz in list(self.channelizers):
            for ch_id, pipe in chz.pipelines.items():
                ch = channels_by_id.get(ch_id)
                if ch is not None:
                    pipe.update_params(ch, global_offset_db=global_offset_db)
                    updated += 1
        return updated

    def start_calibration(
        self,
        channel_id: Optional[int] = None,
        idle_only: bool = False,
        duration_sec: float = 60.0,
    ) -> int:
        started = 0
        for chz in list(self.channelizers):
            for ch_id, pipe in chz.pipelines.items():
                if channel_id is not None and ch_id != channel_id:
                    continue
                if idle_only and pipe.squelch_open:
                    continue
                pipe.start_calibration(duration_sec=duration_sec)
                started += 1
        return started

    def get_snapshot(self) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        with self.telemetry_lock:
            dev_info = {
                "device_id": self.device_id,
                "label": self.device_cfg["label"],
                "driver": self.device_cfg["driver"],
                "sample_rate": int(self.device_cfg["sample_rate"]),
                "mode": self.plan.mode,
                "status": self.status,
                "center_hz": self.current_center_hz,
                "window_count": len(self.plan.windows),
                "dwell_ms": int(round(self.dwell_sec * 1000)),
                "hold_channel_id": self.hold_channel_id,
                "overflows": self.overflow_count,
                "last_error": self.last_error,
            }
            chs = list(self.latest_channels_telemetry)
            return dev_info, chs

    def _open_sdr(self):
        return _open_soapy_device(self.device_cfg)

    def run(self) -> None:
        if not self.plan.windows:
            self.status = "stopped"
            self.db.update_device_status(self.device_id, "stopped", None, None, None)
            return

        sdr = None
        rx_stream = None
        channelizers: List[FFTChannelizer] = []

        try:
            sdr = self._open_sdr()
            actual_sr = int(round(sdr.getSampleRate(SOAPY_SDR_RX, 0)))
            pre_ms = int(self.settings.get("pre_trigger_ms", 500))
            min_ms = int(self.settings.get("min_transmission_ms", 450))
            max_sec = float(self.settings.get("max_transmission_sec", 180))
            global_offset_db = float(self.settings.get("squelch_global_offset_db", 0.0))
            self.dwell_sec = self._resolve_dwell_sec(self.device_cfg, self.settings)

            for win in self.plan.windows:
                channelizers.append(
                    FFTChannelizer(
                        sample_rate=actual_sr,
                        center_hz=win.center_hz,
                        channels=win.channels,
                        pre_trigger_ms=pre_ms,
                        min_tx_ms=min_ms,
                        max_tx_sec=max_sec,
                        device_id=self.device_id,
                        global_offset_db=global_offset_db,
                        on_calibration_done=self.on_calibration_done,
                        on_ism_packet=lambda pkt, f_hz: _persist_ism_packet(self.db, self.event_callback, pkt, f_hz),
                    )
                )
            self.channelizers = channelizers
            # Attach live audio callback if Hold was requested while tuner was starting
            with self.hold_lock:
                if self.hold_channel_id is not None and self.hold_window_idx is not None and 0 <= self.hold_window_idx < len(channelizers):
                    hp = channelizers[self.hold_window_idx].pipelines.get(self.hold_channel_id)
                    if hp is not None:
                        hp.set_live_audio_callback(self.event_callback)

            win_idx = self.hold_window_idx if (self.hold_window_idx is not None and 0 <= self.hold_window_idx < len(self.plan.windows)) else 0
            cur_win = self.plan.windows[win_idx]
            sdr.setFrequency(SOAPY_SDR_RX, 0, float(cur_win.center_hz))
            self.current_center_hz = cur_win.center_hz

            rx_stream = sdr.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32)
            sdr.activateStream(rx_stream)

            self.status = "running"
            self.last_error = None
            self.db.update_device_status(
                self.device_id,
                "running",
                cur_win.center_hz,
                self.plan.to_dict(),
                None,
            )
            log.info(
                "Tuner %d (%s) running in %s mode: SR=%d, center=%.4f MHz, %d ch across %d window(s)",
                self.device_id,
                self.device_cfg["label"],
                self.plan.mode,
                actual_sr,
                cur_win.center_hz / 1e6,
                sum(len(w.channels) for w in self.plan.windows),
                len(self.plan.windows),
            )

            # Decoupled USB reader thread so SoapySDR readStream never stalls during FFTs
            chunk_len = min(262_144, max(16_384, int(actual_sr * 0.04)))
            chunk_len = (chunk_len // 1024) * 1024
            iq_queue: queue.Queue = queue.Queue(maxsize=24)
            retune_req = threading.Event()
            retune_done = threading.Event()
            retune_target = [cur_win.center_hz]
            post_retune_flush_samples = int(actual_sr * 0.08)  # 80 ms PLL/AGC settling flush

            def _drain_iq_queue() -> None:
                while True:
                    try:
                        iq_queue.get_nowait()
                    except queue.Empty:
                        break

            def _flush_settling_samples(buf: np.ndarray) -> None:
                flushed = 0
                deadline = time.monotonic() + 0.35
                read_sz = min(32_768, chunk_len)
                while flushed < post_retune_flush_samples and time.monotonic() < deadline and not self.stop_event.is_set():
                    res = sdr.readStream(rx_stream, [buf], read_sz, timeoutUs=100_000)
                    if res.ret > 0:
                        flushed += int(res.ret)

            def _usb_reader():
                local_buf = np.empty(chunk_len, dtype=np.complex64)
                ovf_code = getattr(SoapySDR, "SOAPY_SDR_OVERFLOW", -4)
                to_code = getattr(SoapySDR, "SOAPY_SDR_TIMEOUT", -1)
                # Flush initial 80 ms startup transient before feeding channelizers
                try:
                    _flush_settling_samples(local_buf)
                except Exception:
                    pass
                last_rx_mono = time.monotonic()
                last_ret = 0
                while not self.stop_event.is_set():
                    if retune_req.is_set():
                        try:
                            _drain_iq_queue()
                            sdr.setFrequency(SOAPY_SDR_RX, 0, float(retune_target[0]))
                            _flush_settling_samples(local_buf)
                            _drain_iq_queue()
                            last_rx_mono = time.monotonic()
                        except Exception as exc:
                            log.warning("Device %d retune error: %s", self.device_id, exc)
                        finally:
                            retune_req.clear()
                            retune_done.set()
                    sr_res = sdr.readStream(rx_stream, [local_buf], chunk_len, timeoutUs=500_000)
                    last_ret = int(sr_res.ret)
                    if sr_res.ret > 0:
                        last_rx_mono = time.monotonic()
                        if not retune_req.is_set():
                            try:
                                iq_queue.put_nowait(local_buf[: sr_res.ret].copy())
                            except queue.Full:
                                self.overflow_count += 1
                    else:
                        if sr_res.ret == ovf_code:
                            self.overflow_count += 1
                        elif sr_res.ret != to_code:
                            time.sleep(0.02)
                        stall_sec = time.monotonic() - last_rx_mono
                        if stall_sec >= 6.0:
                            log.warning(
                                "Device %d (%s) IQ stream stalled for %.1fs (last ret=%d); triggering auto-recovery",
                                self.device_id,
                                self.device_cfg["label"],
                                stall_sec,
                                last_ret,
                            )
                            self.last_error = f"IQ stream stalled ({last_ret}); recovering"
                            self.stop_event.set()
                            break

            reader_thread = threading.Thread(
                target=_usb_reader, daemon=True, name=f"USBRead-{self.device_id}"
            )
            reader_thread.start()
            window_started = time.monotonic()

            try:
                while not self.stop_event.is_set():
                    try:
                        samples = iq_queue.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    chz = channelizers[win_idx]
                    clips = chz.process_iq(samples)
                    for clip in clips:
                        self.clip_writer.enqueue(clip)

                    with self.telemetry_lock:
                        self.latest_channels_telemetry = chz.get_telemetry()

                    # Channel Hold lock takes top priority: jump immediately to held channel's window & stay locked!
                    with self.hold_lock:
                        held_ch = self.hold_channel_id
                        held_w = self.hold_window_idx

                    if held_ch is not None and held_w is not None and 0 <= held_w < len(self.plan.windows):
                        if held_w != win_idx:
                            for clip in chz.flush_all():
                                self.clip_writer.enqueue(clip)
                            cur_win = self.plan.windows[held_w]
                            retune_target[0] = cur_win.center_hz
                            retune_done.clear()
                            retune_req.set()
                            retune_done.wait(timeout=1.5)
                            win_idx = held_w
                            self.current_center_hz = cur_win.center_hz
                            self.current_window_idx = win_idx
                            channelizers[win_idx].overlap_tail[:] = 0
                            window_started = time.monotonic()
                    elif len(self.plan.windows) > 1:
                        # Window-scan hopping only when NOT held AND no channel is staging/recording
                        any_open = any(p.squelch_open for p in chz.pipelines.values())
                        if not any_open and (time.monotonic() - window_started) >= self.dwell_sec:
                            next_idx = (win_idx + 1) % len(self.plan.windows)
                            cur_win = self.plan.windows[next_idx]
                            retune_target[0] = cur_win.center_hz
                            retune_done.clear()
                            retune_req.set()
                            # Synchronously wait for retune + 80 ms IQ flush so Window A samples never bleed into Window B!
                            retune_done.wait(timeout=1.5)
                            win_idx = next_idx
                            self.current_center_hz = cur_win.center_hz
                            self.current_window_idx = win_idx
                            channelizers[win_idx].overlap_tail[:] = 0
                            window_started = time.monotonic()
            finally:
                self.stop_event.set()
                reader_thread.join(timeout=2.0)

        except Exception as exc:
            err_msg = str(exc)
            lower = err_msg.lower()
            is_busy = any(
                tok in lower
                for tok in ("busy", "claim", "open", "in use", "access", "locked", "sdrplay_api", "fail")
            )
            self.status = "busy" if is_busy else "stopped"
            self.last_error = err_msg
            log.error("Device %d (%s) unavailable (%s): %s", self.device_id, self.device_cfg["label"], self.status, err_msg)
            self.db.update_device_status(self.device_id, self.status, None, None, err_msg)
        finally:
            for chz in channelizers:
                try:
                    for clip in chz.flush_all():
                        self.clip_writer.enqueue(clip)
                except Exception:
                    pass
                try:
                    chz.close()
                except Exception:
                    pass
            if sdr is not None and rx_stream is not None:
                try:
                    sdr.deactivateStream(rx_stream)
                except Exception:
                    pass
                try:
                    sdr.closeStream(rx_stream)
                except Exception:
                    pass
            # Explicitly close SoapySDR handle & GC so USB interface releases immediately!
            rx_stream = None
            if sdr is not None:
                try:
                    sdr.close()
                except Exception:
                    pass
            sdr = None
            gc.collect()
            if self.status == "running":
                self.status = "stopped"
                self.db.update_device_status(self.device_id, "stopped", None, None, None)
            log.info("Tuner %d (%s) stopped and hardware released", self.device_id, self.device_cfg["label"])


SPECTRUM_BIN_MAGIC = 0x434D5350  # "CMSP"
SPECTRUM_HDR_STRUCT = struct.Struct("<IHHdddHHhhHHHH")

# ---- Two-Stage Live Auto-Detect / Auto-ID Protocol Classifier ----
AUTO_SYNC_FS = 48_000


def _build_4fsk_sync_template(hex_val: int, n_bits: int, sps: int) -> np.ndarray:
    """Build unit-norm zero-mean 4FSK/C4FM dibit matched-filter template at AUTO_SYNC_FS."""
    dibit_map = {0: 1.0, 1: 3.0, 2: -1.0, 3: -3.0}  # Standard C4FM/DMR/P25/NXDN/YSF Gray map
    n_syms = n_bits // 2
    syms = np.empty(n_syms, dtype=np.float32)
    for i in range(n_syms):
        shift = (n_syms - 1 - i) * 2
        syms[i] = dibit_map[(hex_val >> shift) & 0x3]
    wave = np.repeat(syms, sps)
    # Gentle 3-tap pulse shaping matches real transmitter Gaussian/RC filter roll-off
    if wave.size >= 5:
        wave = np.convolve(wave, np.array([0.2, 0.6, 0.2], dtype=np.float32), mode="same")
    wave = wave - np.mean(wave)
    norm = float(np.linalg.norm(wave)) + 1e-9
    return (wave / norm).astype(np.float32)


def _build_2fsk_sync_template(hex_val: int, n_bits: int, sps: int) -> np.ndarray:
    """Build unit-norm zero-mean 2FSK/GMSK bit matched-filter template at AUTO_SYNC_FS."""
    syms = np.empty(n_bits, dtype=np.float32)
    for i in range(n_bits):
        shift = n_bits - 1 - i
        syms[i] = 1.0 if ((hex_val >> shift) & 1) else -1.0
    wave = np.repeat(syms, sps)
    if wave.size >= 5:
        wave = np.convolve(wave, np.array([0.2, 0.6, 0.2], dtype=np.float32), mode="same")
    wave = wave - np.mean(wave)
    norm = float(np.linalg.norm(wave)) + 1e-9
    return (wave / norm).astype(np.float32)


_SYNC_TEMPLATES: List[Tuple[str, str, float, np.ndarray]] = [
    ("dmr", "DMR Voice Sync", 0.80, _build_4fsk_sync_template(0x755FD7DF75F7, 48, 10)),
    ("dmr", "DMR Data Sync", 0.80, _build_4fsk_sync_template(0xDFF57D75DF5D, 48, 10)),
    ("p25", "P25 Phase 1 C4FM", 0.80, _build_4fsk_sync_template(0x5575F5FF77FF, 48, 10)),
    ("ysf", "YSF Fusion C4FM", 0.80, _build_4fsk_sync_template(0xD471C9634D, 40, 10)),
    ("nxdn", "NXDN48 (6.25 kHz)", 0.93, _build_4fsk_sync_template(0xCDE59, 20, 20)),
    ("nxdn", "NXDN96 (12.5 kHz)", 0.93, _build_4fsk_sync_template(0xCDE59, 20, 10)),
    ("dstar", "D-STAR GMSK", 0.90, _build_2fsk_sync_template(0x552D16, 24, 10)),
    ("dstar", "D-STAR GMSK", 0.90, _build_2fsk_sync_template(0xAAB468, 24, 10)),
    ("pocsag", "POCSAG 1200", 0.82, _build_2fsk_sync_template(0x7CD215D8, 32, 40)),
    ("pocsag", "POCSAG 2400", 0.82, _build_2fsk_sync_template(0x7CD215D8, 32, 20)),
    ("pocsag", "POCSAG 512", 0.82, _build_2fsk_sync_template(0x7CD215D8, 32, 94)),
]

_AUTO_LP48_SOS = sp_signal.butter(4, 5500.0, btype="lowpass", fs=float(AUTO_SYNC_FS), output="sos")


def _max_norm_corr(sig: np.ndarray, tmpl: np.ndarray) -> float:
    """Fast O(N) normalized cross-correlation returning peak |r| in [0, 1]."""
    L = tmpl.size
    if sig.size < L + 8:
        return 0.0
    corr = sp_signal.correlate(sig, tmpl, mode="valid")
    sq = sig * sig
    csum = np.empty(sq.size + 1, dtype=np.float64)
    csum[0] = 0.0
    np.cumsum(sq, out=csum[1:])
    win_e = csum[L:] - csum[:-L]
    denom = np.sqrt(np.maximum(win_e, 1e-9))
    return float(np.max(np.abs(corr) / denom))


def _detect_baud_clock_hz(fm_48k: np.ndarray) -> Optional[int]:
    """Cyclostationary symbol-clock detector on squared FM discriminator (catches 1200/1600/2400/3200/3600/4800/9600 baud digital control/data channels)."""
    if fm_48k.size < 4096:
        return None
    n = min(16384, 1 << int(math.floor(math.log2(fm_48k.size))))
    x = fm_48k[:n]
    sq = (x * x) - float(np.mean(x * x))
    win = np.hanning(n).astype(np.float32)
    spec = np.abs(sp_fft.rfft(sq * win)) ** 2
    freqs = np.fft.rfftfreq(n, d=1.0 / float(AUTO_SYNC_FS))
    best_snr = 0.0
    best_baud: Optional[int] = None
    for baud in (4800, 2400, 3600, 1200, 3200, 1600, 9600):
        loc = (freqs >= baud - 180.0) & (freqs <= baud + 180.0)
        pk_m = (freqs >= baud - 22.0) & (freqs <= baud + 22.0)
        if not np.any(pk_m) or np.count_nonzero(loc) < 12:
            continue
        med = float(np.median(spec[loc])) + 1e-18
        pk = float(np.max(spec[pk_m]))
        snr_db = 10.0 * math.log10(pk / med)
        if snr_db >= 11.5 and snr_db > best_snr:
            best_snr = snr_db
            best_baud = baud
    return best_baud


def classify_signal_iq(
    iq_wide: np.ndarray,
    fs_wide: float,
    center_hz: float,
    iq_nb: np.ndarray,
    fs_nb: float,
    freq_hz: float,
    allow_dsd: bool = True,
) -> Dict[str, Any]:
    """
    Two-Stage Live Auto-Detect Classifier (runs in ~10-50 ms on 250-350 ms of IQ):
      Stage 1: Wideband peak-connected bandwidth + narrowband spectral shape
               (WFM > 85 kHz with symmetric shoulders, CW keyed carrier, USB/LSB > 14 dB, AM).
      Stage 2: Quadrature FM discriminator @ 48 kHz ->
               - FM carrier-quieting & unmodulated birdie/RFI gate
               - AFSK tone pairs (APRS 1200/2200 Hz, EAS/SAME 2083/1562 Hz)
               - Matched-filter sync words (DMR, P25, YSF, NXDN, D-STAR, POCSAG)
               - Fast dsd-fme -fa / -fi / -fn protocol lock (DMR BS/Control/Cap+, P25, NXDN, YSF, D-STAR, EDACS, ProVoice)
               - Cyclostationary baud-rate clock & constant-RMS digital control channel detector
               - Analog NFM / FM (25 kHz) with 39-tone CTCSS PL scan & syllabic voice check.
    """
    result: Dict[str, Any] = {
        "mode": None,
        "detail": "Waiting for carrier...",
        "ctcss_hz": None,
        "confidence": 0,
        "occ_bw_hz": 0,
        "peak_snr_db": 0.0,
        "is_rfi": False,
    }
    if iq_wide.size < 4096 or iq_nb.size < 1024:
        return result

    # ---- Stage 1A: Wideband 99% Occupied Bandwidth around freq_hz ----
    n_fft = 4096
    n_blk = min(16, iq_wide.size // n_fft)
    if n_blk < 1:
        return result
    blk = iq_wide[: n_blk * n_fft].reshape(n_blk, n_fft)
    blk = blk - np.mean(blk, axis=1, keepdims=True)
    win = np.hanning(n_fft).astype(np.float32)
    spec = sp_fft.fft(blk * win[None, :], axis=1, workers=1)
    psd = np.fft.fftshift(np.mean(spec.real * spec.real + spec.imag * spec.imag, axis=0))
    freqs = center_hz + np.fft.fftshift(np.fft.fftfreq(n_fft, d=1.0 / fs_wide))

    # Estimate true wideband noise floor across the full usable FFT span (so a 200 kHz WFM carrier
    # occupying most of +/-145 kHz never inflates its own noise floor!)
    wide_off = freqs - center_hz
    wide_valid = (np.abs(wide_off) <= fs_wide * 0.36) & (np.abs(wide_off) >= max(40_000.0, fs_wide * 0.05))
    nf_pow = max(float(np.percentile(psd[wide_valid], 25)) if np.count_nonzero(wide_valid) >= 32 else float(np.percentile(psd, 20)), 1e-18)

    # Extract +/- 145 kHz window around target frequency
    rel_f = freqs - freq_hz
    win_mask = np.abs(rel_f) <= 145_000.0
    if np.count_nonzero(win_mask) < 16:
        return result
    wf = rel_f[win_mask]
    wp = psd[win_mask]
    # Light 5-bin boxcar smoothing bridges narrow FM Bessel nulls without smearing narrowband edges
    wp_sm = np.convolve(wp, np.full(5, 0.2, dtype=np.float32), mode="same") if wp.size >= 7 else wp

    # Peak MUST be right on the tuned frequency (+/-15 kHz), never an adjacent station 100 kHz away!
    center_mask = np.abs(wf) <= 15_000.0
    if not np.any(center_mask):
        return result
    center_indices = np.flatnonzero(center_mask)
    pk_idx = int(center_indices[int(np.argmax(wp_sm[center_indices]))])
    pk_pow = float(wp_sm[pk_idx])
    peak_snr_db = 10.0 * math.log10(pk_pow / nf_pow)
    result["peak_snr_db"] = round(peak_snr_db, 1)
    if peak_snr_db < 6.0:
        return result

    # Measure contiguous peak-connected bandwidth around pk_idx (-15 dB from peak AND +5.5 dB above NF)
    bw_thr = max(nf_pow * 3.5, pk_pow * 0.03)
    li = pk_idx
    gaps = 0
    while li > 0:
        if wp_sm[li - 1] >= bw_thr:
            li -= 1
            gaps = 0
        elif gaps < 3 and li > 1 and wp_sm[li - 2] >= bw_thr:
            li -= 1
            gaps += 1
        else:
            break
    ri = pk_idx
    gaps = 0
    while ri < wp_sm.size - 1:
        if wp_sm[ri + 1] >= bw_thr:
            ri += 1
            gaps = 0
        elif gaps < 3 and ri < wp_sm.size - 2 and wp_sm[ri + 2] >= bw_thr:
            ri += 1
            gaps += 1
        else:
            break
    occ_bw_hz = float(max(0.0, wf[ri] - wf[li]))
    result["occ_bw_hz"] = int(round(occ_bw_hz))

    # ---- Stage 1B: LoRa CSS Chirp Spread Spectrum Detection (Meshtastic / MeshCore / CDP / LoRaWAN) ----
    in_lora_ism = (
        (902_000_000 <= freq_hz <= 928_000_000)
        or (863_000_000 <= freq_hz <= 870_000_000)
        or (430_000_000 <= freq_hz <= 440_000_000)
    )
    in_fm_bcast = 87_500_000 <= freq_hz <= 108_500_000
    if not in_fm_bcast and (in_lora_ism or occ_bw_hz >= 48_000.0):
        try:
            # Prefer channelized baseband IQ if wide enough (>=240 kHz); otherwise frequency-shift wideband IQ
            if fs_nb >= 240_000.0 and iq_nb.size >= 16_384:
                lora_det = detect_lora_chirp_iq(iq_nb, float(fs_nb), freq_hz=float(freq_hz))
            else:
                lora_n = min(iq_wide.size, int(min(fs_wide * 0.60, 1_500_000)))
                w_seg = iq_wide[:lora_n]
                df_shift = float(freq_hz - center_hz)
                if abs(df_shift) > 50.0:
                    t_sh = np.arange(lora_n, dtype=np.float64) / float(fs_wide)
                    w_seg = (w_seg * np.exp(-1j * 2.0 * np.pi * df_shift * t_sh)).astype(np.complex64)
                lora_det = detect_lora_chirp_iq(w_seg, float(fs_wide), freq_hz=float(freq_hz))
            if lora_det is not None:
                proto = str(lora_det.get("protocol") or "lora")
                has_pkt = "packet" in lora_det
                result.update(
                    {
                        "mode": proto,
                        "detail": str(lora_det.get("summary") or f"LoRa CSS SF{lora_det['sf']}"),
                        "confidence": 99 if has_pkt else 92,
                    }
                )
                return result
        except Exception as exc:
            log.debug("LoRa chirp classifier error: %s", exc)

    # Broadcast WFM detection: requires BOTH +/-25..65 kHz shoulders to have sustained median energy
    # well above the wideband noise floor (impossible for narrowband signals, noise speckles, or adjacent channels!)
    l_sh = wp_sm[(wf >= -65_000.0) & (wf <= -25_000.0)]
    r_sh = wp_sm[(wf >= 25_000.0) & (wf <= 65_000.0)]
    l_sh_db = 10.0 * math.log10((float(np.median(l_sh)) if l_sh.size else nf_pow) / nf_pow)
    r_sh_db = 10.0 * math.log10((float(np.median(r_sh)) if r_sh.size else nf_pow) / nf_pow)
    in_fm_bcast = 87_500_000.0 <= freq_hz <= 108_500_000.0
    is_wfm = (
        (occ_bw_hz > 85_000.0 and l_sh_db >= 5.0 and r_sh_db >= 5.0)
        or (in_fm_bcast and occ_bw_hz > 55_000.0 and l_sh_db >= 4.0 and r_sh_db >= 4.0)
    )
    if is_wfm:
        conf = 98 if occ_bw_hz > 120_000.0 else 93
        result.update(mode="wfm", detail=f"Broadcast FM ({occ_bw_hz / 1000.0:.0f} kHz)", confidence=conf)
        return result

    # ---- Stage 1B: Narrowband Spectral Shape (CW, USB/LSB, AM vs Constant-Envelope FM) ----
    nb = iq_nb.astype(np.complex64, copy=False)
    nb_fs = float(fs_nb)
    if nb_fs > 100_000.0 and nb.size >= 4096:
        # Decimate wide baseband down to ~62.5 kHz for narrowband analysis
        dec = max(2, int(round(nb_fs / 62_500.0)))
        nb = sp_signal.decimate(nb, dec, ftype="fir", zero_phase=False).astype(np.complex64)
        nb_fs = nb_fs / float(dec)
    if nb.size < 512:
        return result

    n_nb_fft = min(2048, 1 << int(math.floor(math.log2(nb.size))))
    nb_win = np.hanning(n_nb_fft).astype(np.float32)
    nb_spec = sp_fft.fft(nb[:n_nb_fft] * nb_win, workers=1)
    nb_psd = np.fft.fftshift(nb_spec.real * nb_spec.real + nb_spec.imag * nb_spec.imag)
    nb_f = np.fft.fftshift(np.fft.fftfreq(n_nb_fft, d=1.0 / nb_fs))
    nb_nf = float(np.percentile(nb_psd, 20)) + 1e-18
    nb_ex = np.maximum(0.0, nb_psd - nb_nf * 1.5)

    p_tot = float(np.sum(nb_ex[np.abs(nb_f) <= 12_500.0])) + 1e-18
    p_cw = float(np.sum(nb_ex[np.abs(nb_f) <= 900.0]))
    p_carr = float(np.sum(nb_ex[np.abs(nb_f) <= 220.0]))
    p_usb = float(np.sum(nb_ex[(nb_f >= 300.0) & (nb_f <= 3000.0)]))
    p_lsb = float(np.sum(nb_ex[(nb_f <= -300.0) & (nb_f >= -3000.0)]))

    # CW: ultra-narrow carrier (< 1.8 kHz) holding >82% of energy
    if occ_bw_hz < 1_800.0 and (p_cw / p_tot) > 0.82:
        # Distinguish unmodulated dead FM carrier vs keyed CW using envelope variance
        env = np.abs(nb)
        env_cv = float(np.std(env) / (np.mean(env) + 1e-9))
        if env_cv > 0.20:
            result.update(mode="cw", detail="Keyed CW Carrier", confidence=90)
            return result

    # Single-Sideband (USB / LSB): > 14 dB asymmetry with suppressed carrier
    if (p_usb + p_lsb) > 0.25 * p_tot:
        sb_diff_db = 10.0 * math.log10((p_usb + 1e-18) / (p_lsb + 1e-18))
        carr_vs_sb_db = 10.0 * math.log10((p_carr + 1e-18) / (p_usb + p_lsb + 1e-18))
        if abs(sb_diff_db) > 14.0 and carr_vs_sb_db < 3.0:
            sb_mode = "usb" if sb_diff_db > 0 else "lsb"
            result.update(mode=sb_mode, detail=f"{sb_mode.upper()} Sideband", confidence=88)
            return result

    # AM: strong central carrier + symmetric sidebands + amplitude modulation envelope variance
    env = np.abs(nb)
    env_cv = float(np.std(env) / (np.mean(env) + 1e-9))
    carr_dom = p_carr / p_tot
    sb_sym_db = abs(10.0 * math.log10((p_usb + 1e-18) / (p_lsb + 1e-18)))
    in_airband = (118_000_000.0 <= freq_hz <= 137_000_000.0) or (225_000_000.0 <= freq_hz <= 400_000_000.0)
    if in_airband and carr_dom > 0.42 and occ_bw_hz < 15_000.0:
        result.update(mode="am", detail="Airband AM", confidence=93)
        return result
    if carr_dom > 0.58 and env_cv > 0.16 and sb_sym_db < 4.5 and occ_bw_hz < 12_000.0:
        result.update(mode="am", detail="AM Carrier", confidence=85)
        return result

    # ---- Stage 2: Constant-Envelope FM -> Parallel Digital Sync & Tone Correlation ----
    dphi = np.angle(nb[1:] * np.conj(nb[:-1])).astype(np.float32)
    if dphi.size < 512:
        return result

    # Resample raw discriminator once to exact 48 kHz for all matched-filter sync correlators
    fm_48k = resample_linear_1d(dphi, nb_fs, float(AUTO_SYNC_FS))
    fm_48k = fm_48k - float(np.mean(fm_48k))
    fm_48k_f = sp_signal.sosfilt(_AUTO_LP48_SOS, fm_48k.astype(np.float64)).astype(np.float32)

    # AFSK tone-pair check first (APRS 1200/2200 Hz & EAS/SAME 2083.3/1562.5 Hz)
    n_af = min(8192, 1 << int(math.floor(math.log2(fm_48k_f.size))))
    if n_af >= 1024:
        af_win = np.hanning(n_af).astype(np.float32)
        af_spec = np.abs(sp_fft.rfft(fm_48k_f[:n_af] * af_win)) ** 2
        af_freqs = np.fft.rfftfreq(n_af, d=1.0 / float(AUTO_SYNC_FS))
        v_mask = (af_freqs >= 300.0) & (af_freqs <= 3200.0)
        p_voice_tot = float(np.sum(af_spec[v_mask])) + 1e-18
        p_low_guard = float(np.sum(af_spec[(af_freqs >= 300.0) & (af_freqs <= 850.0)]))

        p_1200 = float(np.sum(af_spec[(af_freqs >= 980.0) & (af_freqs <= 1420.0)]))
        p_2200 = float(np.sum(af_spec[(af_freqs >= 1980.0) & (af_freqs <= 2420.0)]))
        if (p_1200 + p_2200) / p_voice_tot > 0.65 and p_1200 > 0.14 * p_voice_tot and p_2200 > 0.14 * p_voice_tot and p_low_guard < 0.08 * p_voice_tot:
            result.update(mode="aprs", detail="AFSK 1200 (1200/2200 Hz)", confidence=90)
            return result

        p_2083 = float(np.sum(af_spec[(af_freqs >= 1960.0) & (af_freqs <= 2200.0)]))
        p_1562 = float(np.sum(af_spec[(af_freqs >= 1450.0) & (af_freqs <= 1680.0)]))
        if (p_2083 + p_1562) / p_voice_tot > 0.68 and p_2083 > 0.15 * p_voice_tot and p_1562 > 0.15 * p_voice_tot and p_low_guard < 0.08 * p_voice_tot:
            result.update(mode="eas", detail="EAS / SAME AFSK", confidence=90)
            return result

    best_sync: Tuple[float, Optional[str], str] = (0.0, None, "")
    for proto, label, thr, tmpl in _SYNC_TEMPLATES:
        r = _max_norm_corr(fm_48k_f, tmpl)
        if r >= thr and r > best_sync[0]:
            best_sync = (r, proto, label)

    if best_sync[1] is not None:
        conf = min(99, max(80, int(round(best_sync[0] * 100.0))))
        result.update(mode=best_sync[1], detail=best_sync[2], confidence=conf)
        return result

    # Analog FM vs Digital Control Channel vs Unmodulated Birdie/RFI vs Static
    dphi_std = float(np.std(dphi))
    raw_fm_scaled = dphi.astype(np.float64) * (nb_fs / (2.0 * np.pi * 3500.0))
    pl_hz = detect_ctcss_tone(raw_fm_scaled, nb_fs)

    # Voice-band vs high-hiss spectral ratio
    voice_hiss_ratio = 0.0
    if n_af >= 1024:
        p_voice_band = float(np.sum(af_spec[(af_freqs >= 300.0) & (af_freqs <= 2500.0)]))
        p_hiss_band = float(np.sum(af_spec[(af_freqs >= 2800.0) & (af_freqs <= 5200.0)])) + 1e-18
        voice_hiss_ratio = p_voice_band / p_hiss_band

    # Pure static (no FM carrier quieting): uniform phase noise has std(dphi) ~ 1.81 rad
    if pl_hz is None and (dphi_std > 1.05 or (dphi_std > 0.72 and voice_hiss_ratio < 1.3)):
        result.update(mode=None, detail="Static / No carrier", ctcss_hz=None, confidence=0, is_rfi=False)
        return result

    # Compute 20 ms syllabic RMS envelope stability + AC modulation strength on 48 kHz discriminator
    fm_ac_rms = float(np.sqrt(np.mean(fm_48k_f * fm_48k_f) + 1e-12))
    frame_len = 960  # 20 ms @ 48 kHz
    n_fr = fm_48k_f.size // frame_len
    if n_fr >= 5:
        fr_rms = np.sqrt(np.mean(fm_48k_f[: n_fr * frame_len].reshape(n_fr, frame_len) ** 2, axis=1) + 1e-12)
        rms_cv = float(np.std(fr_rms) / (float(np.mean(fr_rms)) + 1e-9))
    else:
        rms_cv = 0.30

    # Unmodulated steady carrier / local clock birdie (RFI): quieted carrier with ZERO modulation & ZERO PL tone!
    if pl_hz is None and fm_ac_rms < 0.028 and dphi_std < 0.14 and env_cv < 0.16:
        result.update(mode=None, detail="Unmodulated Carrier / RFI", ctcss_hz=None, confidence=0, is_rfi=True)
        return result

    # Cyclostationary baud-rate clock detector (catches 1200/2400/3600/4800 baud digital control channels)
    baud_hz = _detect_baud_clock_hz(fm_48k_f)
    looks_digital_control = (pl_hz is None) and (
        (baud_hz is not None) or (rms_cv < 0.16 and fm_ac_rms >= 0.045)
    )

    # Fast dsd-fme protocol identification (-fa for DMR/P25/YSF/D-STAR/X2-TDMA, plus extended probe
    # for NXDN48, NXDN96, P25p2/Trunking, dPMR, EDACS/ProVoice, and multimon-ng POCSAG/FLEX/APRS!)
    if allow_dsd and DSD_FME_BIN and pl_hz is None and fm_48k_f.size >= int(DSD_RATE * 0.22):
        fm_dsd = (fm_48k_f.astype(np.float64) * (float(AUTO_SYNC_FS) / (2.0 * np.pi * 3000.0))).astype(np.float32)
        _, dsd_meta, dsd_enc, dsd_proto, dsd_sync, dsd_site = run_dsd_fme("digital", fm_dsd, int(occ_bw_hz or 12500), freq_hz=freq_hz, context="autodetect")
        if not dsd_sync and (looks_digital_control or rms_cv < 0.24):
            _, dsd_meta, dsd_enc, dsd_proto, dsd_sync, dsd_site = run_dsd_fme("probe_extra", fm_dsd, int(occ_bw_hz or 12500), freq_hz=freq_hz, context="autodetect-probe")
        if dsd_sync:
            p_low = (dsd_proto or "").lower()
            if "dmr" in p_low:
                p_mode = "dmr"
            elif "p25" in p_low:
                p_mode = "p25"
            elif "nxdn96" in p_low:
                p_mode = "nxdn96"
            elif "nxdn" in p_low:
                p_mode = "nxdn48"
            elif "ysf" in p_low or "fusion" in p_low:
                p_mode = "ysf"
            elif "dstar" in p_low or "d-star" in p_low:
                p_mode = "dstar"
            else:
                p_mode = "digital"
            det_txt = (dsd_site.get("summary") if dsd_site and dsd_site.get("summary") else None) or dsd_meta or f"{dsd_proto}{' (Enc)' if dsd_enc else ''}"
            result.update(mode=p_mode, detail=det_txt, ctcss_hz=None, confidence=99, is_rfi=False, site_info=dsd_site)
            return result

        # Also check multimon-ng POCSAG / FLEX pager if signal looks digital
        if looks_digital_control and MULTIMON_BIN:
            fm_22k = resample_linear_1d(fm_dsd, float(AUTO_SYNC_FS), float(MULTIMON_RATE))
            mm_txt, _ = run_multimon_ng("pocsag", fm_22k)
            if mm_txt:
                tag = "FLEX Pager" if "FLEX" in mm_txt.upper() else "POCSAG Pager"
                result.update(mode="pocsag", detail=tag, ctcss_hz=None, confidence=99, is_rfi=False)
                return result

    # Non-DSD digital control channel / trunking CC / FSK data (SmartNet 3600, MPT1327, LTR, SCADA, etc.)
    in_ism_sensor_band = (
        (314_000_000 <= freq_hz <= 316_000_000)
        or (344_000_000 <= freq_hz <= 346_000_000)
        or (432_500_000 <= freq_hz <= 435_000_000)
        or (867_500_000 <= freq_hz <= 869_500_000)
        or (902_000_000 <= freq_hz <= 928_000_000)
    )
    if in_ism_sensor_band and RTL433_BIN and pl_hz is None:
        try:
            ism_src = iq_nb if (fs_nb >= 200_000.0 and iq_nb.size >= 8192) else None
            ism_fs = float(fs_nb)
            if ism_src is None:
                n_ism = min(iq_wide.size, int(min(fs_wide * 0.35, 500_000)))
                w_seg = iq_wide[:n_ism]
                df_s = float(freq_hz - center_hz)
                if abs(df_s) > 50.0:
                    t_s = np.arange(n_ism, dtype=np.float64) / float(fs_wide)
                    w_seg = (w_seg * np.exp(-1j * 2.0 * np.pi * df_s * t_s)).astype(np.complex64)
                ism_src = w_seg
                ism_fs = float(fs_wide)
            ism_res = probe_rtl433_iq(ism_src, ism_fs, float(freq_hz), pulse_analyze=True)
            if ism_res is not None:
                result.update(
                    mode="ism",
                    detail=str(ism_res.get("summary") or "ISM / rtl_433 Sensor"),
                    ctcss_hz=None,
                    confidence=99 if ism_res.get("matched") else 90,
                    is_rfi=False,
                )
                return result
        except Exception as exc:
            log.debug("Auto-Detect rtl_433 probe error: %s", exc)

    if looks_digital_control:
        det_txt = f"Control / Digital ({baud_hz} baud)" if baud_hz else "Digital Control / Data"
        conf = 93 if baud_hz else 88
        result.update(mode="digital", detail=det_txt, ctcss_hz=None, confidence=conf, is_rfi=False)
        return result

    # Real Analog FM (NFM 12.5 kHz vs FM 25 kHz)
    fm_mode = "fm" if occ_bw_hz > 17_500.0 else "nfm"
    if pl_hz:
        detail = f"PL {pl_hz:.1f} Hz"
        conf = 95
    elif voice_hiss_ratio >= 1.5 and rms_cv >= 0.16:
        detail = "FM 25 kHz" if fm_mode == "fm" else "Analog Voice"
        conf = 86
    else:
        detail = "Quieted Carrier"
        conf = 78
    result.update(mode=fm_mode, detail=detail, ctcss_hz=pl_hz, confidence=conf, is_rfi=False)
    return result


def pack_discovery_spectrum_binary(
    *,
    active: bool,
    listening: bool,
    browsing: bool = False,
    device_id: int,
    start_hz: int,
    end_hz: int,
    center_hz: int,
    hop_index: int,
    hop_count: int,
    noise_floor_db: float,
    threshold_db: float,
    sweep_bins: np.ndarray,
    max_hold_bins: np.ndarray,
    slice_b0: int = 0,
    slice_b1: int = 0,
) -> bytes:
    """Pack 2048-bin spectrum + max-hold into a 4.1 KB binary Uint8 frame (0.5 dB/step, -130..-2.5 dB)."""
    n_bins = int(sweep_bins.size)
    flags = (1 if active else 0) | (2 if listening else 0) | (4 if browsing else 0)
    nf_x10 = int(max(-32000, min(32000, round(float(noise_floor_db) * 10.0))))
    thr_x10 = int(max(-32000, min(32000, round(float(threshold_db) * 10.0))))
    hdr = SPECTRUM_HDR_STRUCT.pack(
        SPECTRUM_BIN_MAGIC,
        1,
        flags,
        float(start_hz),
        float(end_hz),
        float(center_hz),
        int(hop_index) & 0xFFFF,
        max(1, int(hop_count)) & 0xFFFF,
        nf_x10,
        thr_x10,
        n_bins & 0xFFFF,
        max(0, min(n_bins, int(slice_b0))) & 0xFFFF,
        max(0, min(n_bins, int(slice_b1))) & 0xFFFF,
        int(device_id) & 0xFFFF,
    )
    b_u8 = np.clip(np.rint((sweep_bins + 130.0) * 2.0), 0.0, 255.0).astype(np.uint8)
    m_u8 = np.clip(np.rint((max_hold_bins + 130.0) * 2.0), 0.0, 255.0).astype(np.uint8)
    return hdr + b_u8.tobytes() + m_u8.tobytes()


class DiscoveryThread(threading.Thread):
    """Sweeps a configured frequency range on a discovery-role SDR, detects unknown signals,
    and streams live stitched spectrum & peak hits over WebSocket."""

    NUM_SPECTRUM_BINS = 2048

    def __init__(self, device_cfg: Dict[str, Any], db: DBClient, event_callback=None):
        super().__init__(daemon=True, name=f"Discovery-{device_cfg['id']}")
        self.device_cfg = dict(device_cfg)
        self.device_id = int(device_cfg["id"])
        self.db = db
        self.event_callback = event_callback
        self.stop_event = threading.Event()
        self.cfg_lock = threading.Lock()
        self.status = "starting"
        self.last_error: Optional[str] = None
        self.current_center_hz: Optional[int] = None
        self.overflow_count = 0
        self.sweep_bins = np.full(self.NUM_SPECTRUM_BINS, -110.0, dtype=np.float32)
        self.max_hold_bins = np.full(self.NUM_SPECTRUM_BINS, -110.0, dtype=np.float32)
        self.cfg: Dict[str, Any] = {}
        self.known_freqs: List[int] = []
        self.ignored_freqs: set = set()
        self.rfi_freqs: set = set()
        self.active_disc_freqs: set = set()
        self.candidate_hits: Dict[int, int] = {}
        self.verify_queue: Dict[int, Dict[str, Any]] = {}
        self.listen_cfg: Optional[Dict[str, Any]] = None
        self.listen_changed = threading.Event()
        self.browse_cfg: Optional[Dict[str, Any]] = None
        self.browse_changed = threading.Event()
        self.reload_config(reset_traces=True)

    def stop(self) -> None:
        self.stop_event.set()
        self.listen_changed.set()
        self.browse_changed.set()

    def start_listen(self, freq_hz: int, modulation: str = "nfm", bandwidth_hz: int = 12500) -> None:
        with self.cfg_lock:
            self.browse_cfg = None
            self.listen_cfg = {
                "freq_hz": int(freq_hz),
                "modulation": str(modulation or "nfm").lower(),
                "bandwidth_hz": int(bandwidth_hz or 12500),
            }
        self.browse_changed.set()
        self.listen_changed.set()

    def stop_listen(self) -> None:
        with self.cfg_lock:
            self.listen_cfg = None
        self.listen_changed.set()

    def start_or_update_browse(
        self,
        center_hz: Optional[int] = None,
        vfo_hz: Optional[int] = None,
        modulation: Optional[str] = None,
        bandwidth_hz: Optional[int] = None,
        audio_enabled: Optional[bool] = None,
    ) -> None:
        with self.cfg_lock:
            self.listen_cfg = None
            cur = dict(self.browse_cfg) if self.browse_cfg else {}
            def_center = int(self.current_center_hz or ((self.cfg.get("start_hz", 150_000_000) + self.cfg.get("end_hz", 174_000_000)) // 2))
            next_center = int(center_hz) if center_hz is not None else int(cur.get("center_hz") or def_center)
            next_vfo = int(vfo_hz) if vfo_hz is not None else (int(cur["vfo_hz"]) if cur.get("vfo_hz") is not None else next_center)
            next_mod = str(modulation or cur.get("modulation") or "auto").lower()
            next_bw = int(bandwidth_hz) if bandwidth_hz is not None else int(cur.get("bandwidth_hz") or 12500)
            next_audio = bool(audio_enabled) if audio_enabled is not None else bool(cur.get("audio_enabled", False))
            self.browse_cfg = {
                "center_hz": next_center,
                "vfo_hz": next_vfo,
                "modulation": next_mod,
                "bandwidth_hz": next_bw,
                "audio_enabled": next_audio,
            }
        self.listen_changed.set()
        self.browse_changed.set()

    def stop_browse(self) -> None:
        with self.cfg_lock:
            self.browse_cfg = None
        self.browse_changed.set()

    def reload_config(self, reset_traces: bool = False) -> None:
        settings = self.db.get_settings()
        start_hz = max(1_000_000, int(float(settings.get("discovery_start_hz", 150_000_000))))
        end_hz = max(start_hz + 50_000, int(float(settings.get("discovery_end_hz", 174_000_000))))
        step_hz = max(2500, int(float(settings.get("discovery_step_hz", 12_500))))
        thresh_db = max(3.0, min(40.0, float(settings.get("discovery_threshold_db", 12.0))))
        dwell_ms = max(25, min(5000, int(float(settings.get("discovery_dwell_ms", 45)))))
        ignore_known = str(settings.get("discovery_ignore_known", "1")) == "1"
        rfi_gatekeeper = str(settings.get("discovery_rfi_gatekeeper", "1")) == "1"

        known = [int(c["freq_hz"]) for c in self.db.get_channels(enabled_only=False)]
        ignored = set(self.db.get_ignored_discovery_freqs())
        rfi_locked = set(self.db.get_rfi_discovery_freqs())
        active_disc = set(self.db.get_active_discovery_freqs())

        with self.cfg_lock:
            range_changed = (
                self.cfg.get("start_hz") != start_hz or self.cfg.get("end_hz") != end_hz
            )
            self.cfg = {
                "start_hz": start_hz,
                "end_hz": end_hz,
                "step_hz": step_hz,
                "threshold_db": thresh_db,
                "dwell_ms": dwell_ms,
                "ignore_known": ignore_known,
                "rfi_gatekeeper": rfi_gatekeeper,
            }
            self.known_freqs = known
            self.ignored_freqs = ignored
            self.rfi_freqs = rfi_locked
            self.active_disc_freqs = active_disc
            if reset_traces or range_changed:
                self.sweep_bins[:] = -110.0
                self.max_hold_bins[:] = -110.0
                self.candidate_hits.clear()
                self.verify_queue.clear()

    def get_snapshot(self) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        with self.cfg_lock:
            c = dict(self.cfg)
        dev_info = {
            "device_id": self.device_id,
            "label": self.device_cfg["label"],
            "driver": self.device_cfg["driver"],
            "sample_rate": int(self.device_cfg["sample_rate"]),
            "mode": "discovery",
            "status": self.status,
            "center_hz": self.current_center_hz,
            "window_count": 1,
            "overflows": self.overflow_count,
            "last_error": self.last_error,
            "discovery_range": [c.get("start_hz"), c.get("end_hz")],
        }
        return dev_info, []

    def _build_hop_centers(self, start_hz: int, end_hz: int, usable_bw: int, dc_exclude_hz: float = 25_000.0) -> List[int]:
        span = end_hz - start_hz
        half_bw = usable_bw // 2
        # If the entire requested span fits inside the device's usable bandwidth -> NO HOPPING (1 single parked center)!
        if span <= usable_bw:
            single_side_bw = half_bw - int(dc_exclude_hz) - 25_000
            if span <= single_side_bw:
                # Park off-side so the entire band sits cleanly on one side of Zero-IF DC!
                return [int(end_hz + int(dc_exclude_hz) + 25_000)]
            return [int((start_hz + end_hz) // 2)]

        # Step by 85% of the device's actual usable bandwidth so wider SDRs (6-8 MS/s) take far fewer hops!
        hop_step = max(200_000, int(usable_bw * 0.85))
        first_c = start_hz + half_bw
        last_c = end_hz - half_bw
        centers: List[int] = []
        pos = first_c
        while pos < last_c:
            centers.append(int(pos))
            pos += hop_step
        if not centers or abs(centers[-1] - last_c) > 25_000:
            centers.append(int(last_c))
        return centers

    def _run_listen_loop(
        self,
        sdr: Any,
        rx_stream: Any,
        actual_sr: int,
        listen_cfg: Dict[str, Any],
    ) -> None:
        """Pause wideband sweep, park on listen_cfg['freq_hz'], and stream live demodulated
        16 kHz PCM16 audio (plus live Auto Detect, multimon-ng, and dsd-fme decodes) over WebSocket."""
        freq_hz = int(listen_cfg["freq_hz"])
        req_mod = str(listen_cfg.get("modulation") or "auto").lower()
        auto_mode = req_mod == "auto"
        bw_defaults = {
            "nfm": 12500, "fm": 25000, "wfm": 200000, "am": 10000, "usb": 3000, "lsb": 3000, "cw": 2000,
            "pocsag": 12500, "aprs": 12500, "eas": 25000,
            "dmr": 12500, "p25": 12500, "nxdn": 12500, "ysf": 12500, "dstar": 12500, "digital": 12500,
            "lora": 250000, "meshtastic": 250000, "meshcore": 125000, "lorawan": 125000, "cdp": 125000,
            "ism": 250000,
        }

        def _pick_initial_mod() -> str:
            if not auto_mode:
                return req_mod
            if 87_500_000 <= freq_hz <= 108_500_000:
                return "wfm"
            if 118_000_000 <= freq_hz <= 137_000_000:
                return "am"
            if (314_500_000 <= freq_hz <= 315_500_000) or (344_500_000 <= freq_hz <= 345_500_000) or (433_000_000 <= freq_hz <= 434_800_000):
                return "ism"
            if 902_000_000 <= freq_hz <= 928_000_000:
                return "lora"
            return "nfm"

        active_mod = _pick_initial_mod()
        bw_hz = int(bw_defaults.get(active_mod, listen_cfg.get("bandwidth_hz") or 12500))

        is_sdrplay_l = (self.device_cfg.get("driver") or "").lower() == "sdrplay"
        usable_ratio_l = 0.80 if is_sdrplay_l else 0.78
        dc_excl_l = 25_000.0 if is_sdrplay_l else 15_000.0
        # Offset LO cleanly outside the narrow DC notch so live listen audio AND the full
        # FFT/waterfall around the green cursor update seamlessly with ZERO dark frozen hole!
        listen_off_hz = int(min(actual_sr * 0.14, max(120_000, dc_excl_l + 95_000)))
        center_hz = freq_hz + listen_off_hz
        self.current_center_hz = center_hz
        sdr.setFrequency(SOAPY_SDR_RX, 0, float(center_hz))

        # Flush 50 ms settling IQ
        flush_buf = np.empty(min(32_768, max(8192, int(actual_sr * 0.02))), dtype=np.complex64)
        flushed = 0
        flush_target = int(actual_sr * 0.05)
        t_fl = time.monotonic()
        while flushed < flush_target and (time.monotonic() - t_fl) < 0.25 and not self.stop_event.is_set():
            r = sdr.readStream(rx_stream, [flush_buf], len(flush_buf), timeoutUs=100_000)
            if r.ret > 0:
                flushed += int(r.ret)

        def _build_listen_channelizer(m: str) -> Tuple[FFTChannelizer, ChannelPipeline, int]:
            m_bw = int(bw_defaults.get(m, 12500))
            v_ch = {
                "id": 0,
                "freq_hz": freq_hz,
                "label": f"Listen_{freq_hz / 1e6:.4f}",
                "modulation": m,
                "bandwidth_hz": m_bw,
                "squelch_open_db": 0.0,
                "squelch_close_db": 0.0,
                "hangtime_ms": 1000,
                "cw_filter": 0,
            }
            c = FFTChannelizer(
                sample_rate=actual_sr,
                center_hz=center_hz,
                channels=[v_ch],
                pre_trigger_ms=0,
                min_tx_ms=200,
                device_id=self.device_id,
            )
            p = c.pipelines[0]
            p.state = "recording"  # Keep open-squelch CTCSS + digital buffers active
            return c, p, m_bw

        chz, pipe, bw_hz = _build_listen_channelizer(active_mod)
        ism_pipe_box: List[Optional[Rtl433Pipe]] = [None]

        def _close_listen_ism_pipe() -> None:
            if ism_pipe_box[0] is not None:
                ism_pipe_box[0].close()
                ism_pipe_box[0] = None

        def _ensure_listen_ism_pipe(m: str, fs_iq: float) -> None:
            if m not in ISM_MODES:
                _close_listen_ism_pipe()
                return
            if ism_pipe_box[0] is not None:
                return
            def _on_pkt(pkt: Dict[str, Any]) -> None:
                row = _persist_ism_packet(self.db, self.event_callback, pkt, freq_hz)
                if row and self.event_callback:
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": freq_hz,
                            "modulation": "ism",
                            "text": row["summary"],
                            "timestamp": utc_now_iso(),
                        }
                    )
                    _emit_autodetect("ism", row["summary"], None, 99)
            def _on_pulse(pinfo: Dict[str, Any]) -> None:
                if self.event_callback:
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": freq_hz,
                            "modulation": "ism",
                            "text": pinfo["summary"],
                            "timestamp": utc_now_iso(),
                        }
                    )
            ism_pipe_box[0] = Rtl433Pipe(
                sample_rate=int(round(fs_iq)),
                freq_hz=freq_hz,
                on_packet=_on_pkt,
                on_pulse=_on_pulse,
                pulse_analyze=True,
            )

        _ensure_listen_ism_pipe(active_mod, float(chz.fs_ch))

        if self.event_callback:
            self.event_callback(
                {
                    "type": "discovery_listen_status",
                    "active": True,
                    "freq_hz": freq_hz,
                    "modulation": req_mod,
                    "bandwidth_hz": bw_hz,
                    "device_id": self.device_id,
                    "device_label": self.device_cfg["label"],
                }
            )
            if auto_mode:
                self.event_callback(
                    {
                        "type": "discovery_autodetect",
                        "freq_hz": freq_hz,
                        "detected_mode": None,
                        "detail": "Scanning signal...",
                        "ctcss_hz": None,
                        "confidence": 0,
                    }
                )
        log.info(
            "Discovery tuner %d listening live on %.4f MHz (%s -> %s, BW %d Hz)",
            self.device_id,
            freq_hz / 1e6,
            req_mod.upper(),
            active_mod.upper(),
            bw_hz,
        )

        read_len = min(131_072, max(16_384, int(actual_sr * 0.04)))
        read_len = (read_len // 1024) * 1024
        iq_buf = np.empty(read_len, dtype=np.complex64)
        out_accum = np.empty(0, dtype=np.float32)
        chunk_samples = 1600  # 100 ms @ 16 kHz

        is_digital_text = active_mod in DIGITAL_TEXT_MODES
        is_digital_voice = active_mod in DIGITAL_VOICE_MODES
        decode_busy = threading.Lock()
        auto_busy = threading.Lock()
        pending_auto_res: List[Optional[Dict[str, Any]]] = [None]
        last_dv_voice_mono = [0.0]
        last_spec_mono = 0.0
        last_auto_mono = 0.0
        last_auto_sig: List[Tuple[Optional[str], Optional[str], Optional[float]]] = [(None, None, None)]
        auto_locked = False
        auto_wide_chunks: List[np.ndarray] = []
        auto_nb_chunks: List[np.ndarray] = []
        auto_wide_samples = 0
        auto_nb_samples = 0
        auto_target_wide = min(int(actual_sr * 0.16), 327_680)
        listen_nf_db = [-100.0]
        listen_snr_db = [0.0]
        last_reported_pl = [None]

        def _emit_autodetect(det_mode: Optional[str], detail: str, ctcss: Optional[float], conf: int) -> None:
            sig_key = (det_mode, detail, round(ctcss, 1) if ctcss else None)
            if sig_key == last_auto_sig[0]:
                return
            last_auto_sig[0] = sig_key
            if self.event_callback:
                self.event_callback(
                    {
                        "type": "discovery_autodetect",
                        "freq_hz": freq_hz,
                        "detected_mode": det_mode,
                        "detail": detail,
                        "ctcss_hz": round(float(ctcss), 1) if ctcss else None,
                        "confidence": int(conf),
                    }
                )

        def _bg_classify(w_iq: np.ndarray, nb_iq: np.ndarray, nb_fs: float) -> None:
            try:
                res = classify_signal_iq(w_iq, float(actual_sr), float(center_hz), nb_iq, nb_fs, float(freq_hz))
                pending_auto_res[0] = res
            except Exception as exc:
                log.debug("Auto-detect classification error: %s", exc)
            finally:
                auto_busy.release()

        def _emit_pcm_chunk(pcm_f32: np.ndarray, source: str = "analog") -> None:
            if not self.event_callback or pcm_f32.size == 0:
                return
            pcm16 = (np.clip(pcm_f32, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            self.event_callback(
                {
                    "type": "discovery_audio",
                    "freq_hz": freq_hz,
                    "modulation": active_mod,
                    "source": source,
                    "sample_rate": AUDIO_RATE,
                    "pcm16_b64": base64.b64encode(pcm16).decode("ascii"),
                    "snr_db": round(float(pipe.snr_db), 1),
                    "rssi_db": round(float(pipe.rssi_db), 1),
                    "noise_floor_db": round(float(pipe.noise_floor_db), 1),
                    "ctcss_hz": pipe.detected_ctcss_hz,
                }
            )

        def _bg_decode_text(cur_mod: str, buf_22k: np.ndarray) -> None:
            try:
                txt, _ = run_multimon_ng(cur_mod, buf_22k)
                if txt and self.event_callback:
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": freq_hz,
                            "modulation": cur_mod,
                            "text": txt,
                            "timestamp": utc_now_iso(),
                        }
                    )
                    _emit_autodetect(cur_mod, f"{cur_mod.upper()} Frame Decoded", None, 99)
            finally:
                decode_busy.release()

        def _bg_decode_lora(cur_mod: str, fs_iq: float, iq_buf_l: np.ndarray) -> None:
            try:
                pkts = decode_lora_iq_auto(iq_buf_l, fs_iq, mode_hint=cur_mod, freq_hz=float(freq_hz))
                if pkts and self.event_callback:
                    txt = " | ".join(p.summary for p in pkts[:3])
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": freq_hz,
                            "modulation": pkts[0].protocol,
                            "text": txt,
                            "timestamp": utc_now_iso(),
                        }
                    )
                    _emit_autodetect(pkts[0].protocol, pkts[0].summary, None, 99)
            finally:
                decode_busy.release()

        acc_site_info: List[Optional[Dict[str, Any]]] = [None]

        def _emit_site_info(new_si: Optional[Dict[str, Any]], det_mode_hint: Optional[str] = None) -> None:
            if not new_si:
                return
            merged = merge_site_info(acc_site_info[0], new_si)
            if not merged:
                return
            acc_site_info[0] = merged
            if self.event_callback:
                self.event_callback(
                    {
                        "type": "discovery_site_info",
                        "freq_hz": freq_hz,
                        "site_info": merged,
                    }
                )
            try:
                self.db.update_discovered_site_info(
                    freq_hz=freq_hz,
                    site_info_json=json.dumps(merged),
                    detected_mode=det_mode_hint,
                    detected_detail=merged.get("summary"),
                )
            except Exception:
                pass

        def _bg_decode_voice(cur_mod: str, cur_bw: int, buf_48k: np.ndarray) -> None:
            try:
                v16, meta, is_enc, proto, had_sync, site_info = run_dsd_fme(cur_mod, buf_48k, cur_bw, freq_hz=freq_hz, context="listen")
                proto_norm = (proto or cur_mod).lower().split()[0]
                if proto_norm == "nxdn":
                    proto_norm = "nxdn96" if cur_mod == "nxdn96" else "nxdn48"
                if proto_norm not in ("dmr", "p25", "nxdn48", "nxdn96", "ysf", "dstar"):
                    proto_norm = cur_mod if cur_mod in ("dmr", "p25", "nxdn48", "nxdn96", "ysf", "dstar") else "digital"
                if site_info:
                    _emit_site_info(site_info, proto_norm)
                sum_txt = (acc_site_info[0].get("summary") if acc_site_info[0] else None) or meta
                if v16 is not None and v16.size >= 800:
                    last_dv_voice_mono[0] = time.monotonic()
                    for pos in range(0, v16.size, chunk_samples):
                        seg = v16[pos : pos + chunk_samples]
                        if seg.size > 0:
                            _emit_pcm_chunk(seg, source="dsd-fme")
                    if self.event_callback:
                        self.event_callback(
                            {
                                "type": "discovery_decode",
                                "freq_hz": freq_hz,
                                "modulation": cur_mod,
                                "text": f"[Voice] {sum_txt or proto}",
                                "timestamp": utc_now_iso(),
                            }
                        )
                    _emit_autodetect(proto_norm, sum_txt or f"{proto_norm.upper()} Voice", None, 99)
                elif (is_enc or had_sync) and self.event_callback:
                    msg = f"[Encrypted {proto}] {sum_txt}" if is_enc else f"[{proto} Sync/Data] {sum_txt or 'No voice frames'}"
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": freq_hz,
                            "modulation": cur_mod,
                            "text": msg.strip(),
                            "timestamp": utc_now_iso(),
                        }
                    )
                    _emit_autodetect(proto_norm, sum_txt or ("Encrypted" if is_enc else "Sync Lock"), None, 98)
            finally:
                decode_busy.release()

        try:
            while not self.stop_event.is_set() and not self.listen_changed.is_set():
                sr_res = sdr.readStream(rx_stream, [iq_buf], read_len, timeoutUs=250_000)
                if sr_res.ret <= 0:
                    if sr_res.ret == getattr(SoapySDR, "SOAPY_SDR_OVERFLOW", -4):
                        self.overflow_count += 1
                    continue

                iq_slice = iq_buf[: sr_res.ret]
                y_bb = chz.extract_baseband_single(iq_slice)
                if y_bb.size == 0:
                    continue

                # Apply any finished Auto-Detect classification and seamlessly switch active demodulator
                det_res = pending_auto_res[0]
                if det_res is not None:
                    pending_auto_res[0] = None
                    det_mode = det_res.get("mode")
                    det_conf = int(det_res.get("confidence") or 0)
                    det_detail = str(det_res.get("detail") or "")
                    det_ctcss = det_res.get("ctcss_hz")
                    if det_mode and det_conf >= 75:
                        auto_locked = True
                        if auto_mode and det_mode != active_mod:
                            active_mod = det_mode
                            chz, pipe, bw_hz = _build_listen_channelizer(active_mod)
                            _ensure_listen_ism_pipe(active_mod, float(chz.fs_ch))
                            is_digital_text = active_mod in DIGITAL_TEXT_MODES
                            is_digital_voice = active_mod in DIGITAL_VOICE_MODES
                            out_accum = np.empty(0, dtype=np.float32)
                            log.info(
                                "Auto-Detect switched %.4f MHz live decoder -> %s (%s, %d%%)",
                                freq_hz / 1e6,
                                active_mod.upper(),
                                det_detail,
                                det_conf,
                            )
                        _emit_autodetect(det_mode, det_detail, det_ctcss, det_conf)
                        if det_res.get("site_info"):
                            _emit_site_info(det_res.get("site_info"), det_mode)
                    elif auto_mode and not auto_locked:
                        _emit_autodetect(None, det_detail or "Waiting for carrier...", None, 0)

                # Accumulate ~250 ms IQ slice for Two-Stage Auto-Detect (fast while unlocked, gentle re-check once locked)
                now_l = time.monotonic()
                if auto_mode:
                    check_interval = 2.0 if auto_locked else 0.30
                    if (now_l - last_auto_mono) >= check_interval:
                        if auto_wide_samples < auto_target_wide:
                            auto_wide_chunks.append(iq_slice.copy())
                            auto_wide_samples += iq_slice.size
                        if auto_nb_samples < int(chz.fs_ch * 0.35):
                            auto_nb_chunks.append(y_bb.copy())
                            auto_nb_samples += y_bb.size
                        if auto_wide_samples >= min(auto_target_wide, 65536) and auto_nb_samples >= int(chz.fs_ch * 0.30):
                            if auto_busy.acquire(blocking=False):
                                w_cat = np.concatenate(auto_wide_chunks) if len(auto_wide_chunks) > 1 else auto_wide_chunks[0]
                                nb_cat = np.concatenate(auto_nb_chunks) if len(auto_nb_chunks) > 1 else auto_nb_chunks[0]
                                auto_wide_chunks.clear()
                                auto_nb_chunks.clear()
                                auto_wide_samples = 0
                                auto_nb_samples = 0
                                last_auto_mono = now_l
                                threading.Thread(
                                    target=_bg_classify, args=(w_cat, nb_cat, float(chz.fs_ch)), daemon=True
                                ).start()

                # Keep live FFT/waterfall updating smoothly (~15 Hz) via 4.1 KB binary frames while listening
                if (now_l - last_spec_mono) >= 0.065 and self.event_callback:
                    last_spec_mono = now_l
                    try:
                        with self.cfg_lock:
                            l_start = self.cfg.get("start_hz", freq_hz - 1_000_000)
                            l_end = self.cfg.get("end_hz", freq_hz + 1_000_000)
                            l_step = self.cfg.get("step_hz", 12500)
                            l_thresh = self.cfg.get("threshold_db", 11.0)
                        fft_iq = iq_slice[:32768] if iq_slice.size > 32768 else iq_slice
                        _, l_nf, u_f, u_d = analyze_discovery_spectrum(
                            iq=fft_iq,
                            sample_rate=actual_sr,
                            center_hz=center_hz,
                            step_hz=l_step,
                            threshold_db=l_thresh,
                            usable_ratio=usable_ratio_l,
                            dc_exclude_hz=dc_excl_l,
                        )
                        listen_nf_db[0] = float(l_nf)
                        if u_f.size > 0:
                            near_sig = np.abs(u_f - float(freq_hz)) <= max(12_500.0, bw_hz * 0.5)
                            if np.any(near_sig):
                                listen_snr_db[0] = float(np.max(u_d[near_sig]) - l_nf)
                        if u_f.size > 0 and l_end > l_start:
                            in_r = (u_f >= l_start) & (u_f <= l_end)
                            if np.any(in_r):
                                f_in = u_f[in_r]
                                d_in = u_d[in_r]
                                b_ids = np.clip(
                                    ((f_in - l_start) / float(l_end - l_start) * (self.NUM_SPECTRUM_BINS - 1)).astype(np.int64),
                                    0,
                                    self.NUM_SPECTRUM_BINS - 1,
                                )
                                hop_bins = np.full(self.NUM_SPECTRUM_BINS, -150.0, dtype=np.float32)
                                np.maximum.at(hop_bins, b_ids, d_in)
                                mask_upd = hop_bins > -149.0
                                b0 = int(np.min(b_ids))
                                b1 = int(np.max(b_ids)) + 1
                                with self.cfg_lock:
                                    self.sweep_bins[mask_upd] = hop_bins[mask_upd]
                                    np.maximum(self.max_hold_bins, self.sweep_bins, out=self.max_hold_bins)
                                    bin_frame = pack_discovery_spectrum_binary(
                                        active=True,
                                        listening=True,
                                        device_id=self.device_id,
                                        start_hz=l_start,
                                        end_hz=l_end,
                                        center_hz=freq_hz,
                                        hop_index=0,
                                        hop_count=1,
                                        noise_floor_db=l_nf,
                                        threshold_db=l_thresh,
                                        sweep_bins=self.sweep_bins,
                                        max_hold_bins=self.max_hold_bins,
                                        slice_b0=b0,
                                        slice_b1=b1,
                                    )
                                self.event_callback(bin_frame)
                    except Exception:
                        pass

                power = float(np.mean(y_bb.real * y_bb.real + y_bb.imag * y_bb.imag))
                pipe.rssi_db = 10.0 * math.log10(power + 1e-12)
                pipe.noise_floor_db = float(listen_nf_db[0])
                pipe.snr_db = float(listen_snr_db[0])

                audio_16k = pipe._demodulate(y_bb)
                if active_mod in ISM_MODES and ism_pipe_box[0] is not None:
                    ism_pipe_box[0].feed(y_bb)
                if audio_16k.size > 0:
                    out_accum = np.concatenate((out_accum, audio_16k)) if out_accum.size else audio_16k

                # Backfill CTCSS PL tone if detected on live NFM/FM stream
                if pipe.detected_ctcss_hz and pipe.detected_ctcss_hz != last_reported_pl[0] and active_mod in ("nfm", "fm"):
                    last_reported_pl[0] = pipe.detected_ctcss_hz
                    _emit_autodetect(active_mod, f"PL {pipe.detected_ctcss_hz:.1f} Hz", pipe.detected_ctcss_hz, 95)

                # Stream 100 ms PCM16 chunks; for digital voice attenuate raw buzz when DSD isn't actively voicing
                while out_accum.size >= chunk_samples:
                    seg = out_accum[:chunk_samples]
                    out_accum = out_accum[chunk_samples:]
                    if is_digital_voice:
                        if (time.monotonic() - last_dv_voice_mono[0]) > 1.8:
                            _emit_pcm_chunk(seg * 0.22, source="raw")
                    else:
                        _emit_pcm_chunk(seg, source="analog")

                # Trigger background digital data decode every ~1.5 s
                if is_digital_text and pipe.digital_chunks_22k:
                    total_22k = sum(c.size for c in pipe.digital_chunks_22k)
                    if total_22k >= int(MULTIMON_RATE * 1.5):
                        buf_22k = np.concatenate(pipe.digital_chunks_22k)
                        pipe.digital_chunks_22k = []
                        if decode_busy.acquire(blocking=False):
                            threading.Thread(target=_bg_decode_text, args=(active_mod, buf_22k), daemon=True).start()

                # Trigger background digital voice decode every ~1.2 s (polyphase resample continuous stream to 48 kHz!)
                if is_digital_voice and pipe.digital_voice_chunks_48k:
                    total_dv = sum(c.size for c in pipe.digital_voice_chunks_48k)
                    if total_dv >= int(chz.fs_ch * 1.2):
                        buf_dv = np.concatenate(pipe.digital_voice_chunks_48k)
                        pipe.digital_voice_chunks_48k = []
                        buf_48k = resample_poly_1d(buf_dv, float(chz.fs_ch), DSD_RATE)
                        if decode_busy.acquire(blocking=False):
                            threading.Thread(target=_bg_decode_voice, args=(active_mod, bw_hz, buf_48k), daemon=True).start()

                # Trigger background LoRa CSS decode every ~1.0 s (preserving 0.35s overlap tail)
                if active_mod in LORA_MODES and pipe.lora_iq_chunks:
                    total_lora = sum(c.size for c in pipe.lora_iq_chunks)
                    if total_lora >= int(chz.fs_ch * 1.0):
                        buf_lora = np.concatenate(pipe.lora_iq_chunks)
                        tail_n = int(chz.fs_ch * 0.35)
                        pipe.lora_iq_chunks = [buf_lora[-tail_n:].copy()] if buf_lora.size > tail_n else []
                        if decode_busy.acquire(blocking=False):
                            threading.Thread(target=_bg_decode_lora, args=(active_mod, float(chz.fs_ch), buf_lora), daemon=True).start()
        finally:
            _close_listen_ism_pipe()
            self.listen_changed.clear()
            with self.cfg_lock:
                still_listening = self.listen_cfg is not None
            if not still_listening and self.event_callback:
                self.event_callback(
                    {
                        "type": "discovery_listen_status",
                        "active": False,
                        "freq_hz": None,
                        "modulation": req_mod,
                        "bandwidth_hz": bw_hz,
                        "device_id": self.device_id,
                        "device_label": self.device_cfg["label"],
                    }
                )
            log.info("Discovery tuner %d exited live listen on %.4f MHz", self.device_id, freq_hz / 1e6)

    def _run_browse_loop(
        self,
        sdr: Any,
        rx_stream: Any,
        actual_sr: int,
        usable_ratio: float,
        dc_exclude_hz: float,
    ) -> None:
        """Live Spectrum Browse Mode (SDR++/SDR# style):
        - Parks SDR on a single center_hz showing the full usable device bandwidth at ~18 FPS.
        - Zero hopping, zero hit-table spam.
        - Clicking any signal inside the live span moves the VFO instantly with ZERO hardware retune!
        - Starts muted until the user clicks a signal or unmutes, with full Auto Detect + 17 decoders."""
        bw_defaults = {
            "nfm": 12500, "fm": 25000, "wfm": 200000, "am": 10000, "usb": 3000, "lsb": 3000, "cw": 2000,
            "pocsag": 12500, "aprs": 12500, "eas": 25000,
            "dmr": 12500, "p25": 12500, "nxdn": 12500, "ysf": 12500, "dstar": 12500, "digital": 12500,
            "lora": 250000, "meshtastic": 250000, "meshcore": 125000, "lorawan": 125000, "cdp": 125000,
            "ism": 250000,
        }
        usable_bw = int(actual_sr * usable_ratio)
        half_bw = usable_bw // 2

        read_len = min(131_072, max(16_384, int(actual_sr * 0.03)))
        read_len = (read_len // 1024) * 1024
        iq_buf = np.empty(read_len, dtype=np.complex64)
        settle_chunk = np.empty(min(32_768, max(8192, int(actual_sr * 0.012))), dtype=np.complex64)
        settle_target = int(actual_sr * 0.025)
        chunk_samples = 1600  # 100 ms @ 16 kHz

        cur_center: Optional[int] = None
        cur_vfo: Optional[int] = None
        cur_req_mod = "auto"
        active_mod = "nfm"
        bw_hz = 12500
        audio_enabled = False
        chz: Optional[FFTChannelizer] = None
        pipe: Optional[ChannelPipeline] = None
        out_accum = np.empty(0, dtype=np.float32)

        browse_bins = np.full(self.NUM_SPECTRUM_BINS, -110.0, dtype=np.float32)
        browse_max = np.full(self.NUM_SPECTRUM_BINS, -110.0, dtype=np.float32)

        decode_busy = threading.Lock()
        auto_busy = threading.Lock()
        pending_auto_res: List[Optional[Dict[str, Any]]] = [None]
        last_dv_voice_mono = [0.0]
        last_spec_mono = 0.0
        last_auto_mono = 0.0
        last_auto_sig: List[Tuple[Optional[str], Optional[str], Optional[float]]] = [(None, None, None)]
        auto_locked = False
        auto_wide_chunks: List[np.ndarray] = []
        auto_nb_chunks: List[np.ndarray] = []
        auto_wide_samples = 0
        auto_nb_samples = 0
        auto_target_wide = min(int(actual_sr * 0.16), 327_680)
        browse_nf_db = [-100.0]
        browse_snr_db = [0.0]
        last_reported_pl = [None]

        def _pick_initial_mod(req: str, v_hz: int) -> str:
            if req != "auto":
                return req
            if 87_500_000 <= v_hz <= 108_500_000:
                return "wfm"
            if 118_000_000 <= v_hz <= 137_000_000:
                return "am"
            if (314_500_000 <= v_hz <= 315_500_000) or (344_500_000 <= v_hz <= 345_500_000) or (433_000_000 <= v_hz <= 434_800_000):
                return "ism"
            if 902_000_000 <= v_hz <= 928_000_000:
                return "lora"
            return "nfm"

        def _build_vfo_channelizer(ctr: int, v_hz: int, m: str) -> Tuple[FFTChannelizer, ChannelPipeline, int]:
            m_bw = int(bw_defaults.get(m, 12500))
            v_ch = {
                "id": 0,
                "freq_hz": v_hz,
                "label": f"Browse_{v_hz / 1e6:.4f}",
                "modulation": m,
                "bandwidth_hz": m_bw,
                "squelch_open_db": 0.0,
                "squelch_close_db": 0.0,
                "hangtime_ms": 1000,
                "cw_filter": 0,
            }
            c = FFTChannelizer(
                sample_rate=actual_sr,
                center_hz=ctr,
                channels=[v_ch],
                pre_trigger_ms=0,
                min_tx_ms=200,
                device_id=self.device_id,
            )
            p = c.pipelines[0]
            p.state = "recording"
            return c, p, m_bw

        def _emit_browse_status() -> None:
            if not self.event_callback or cur_center is None:
                return
            self.event_callback(
                {
                    "type": "discovery_browse_status",
                    "active": True,
                    "center_hz": cur_center,
                    "vfo_hz": cur_vfo,
                    "start_hz": cur_center - half_bw,
                    "end_hz": cur_center + half_bw,
                    "usable_bw_hz": usable_bw,
                    "sample_rate": actual_sr,
                    "modulation": cur_req_mod,
                    "active_modulation": active_mod,
                    "bandwidth_hz": bw_hz,
                    "audio_enabled": audio_enabled,
                    "device_id": self.device_id,
                    "device_label": self.device_cfg["label"],
                }
            )

        def _emit_autodetect(v_hz: int, det_mode: Optional[str], detail: str, ctcss: Optional[float], conf: int) -> None:
            sig_key = (det_mode, detail, round(ctcss, 1) if ctcss else None)
            if sig_key == last_auto_sig[0]:
                return
            last_auto_sig[0] = sig_key
            if self.event_callback:
                self.event_callback(
                    {
                        "type": "discovery_autodetect",
                        "freq_hz": v_hz,
                        "detected_mode": det_mode,
                        "detail": detail,
                        "ctcss_hz": round(float(ctcss), 1) if ctcss else None,
                        "confidence": int(conf),
                    }
                )

        def _emit_pcm_chunk(pcm_f32: np.ndarray, source: str = "analog") -> None:
            if not self.event_callback or pcm_f32.size == 0 or pipe is None or cur_vfo is None:
                return
            pcm16 = (np.clip(pcm_f32, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            self.event_callback(
                {
                    "type": "discovery_audio",
                    "freq_hz": cur_vfo,
                    "modulation": active_mod,
                    "source": source,
                    "sample_rate": AUDIO_RATE,
                    "pcm16_b64": base64.b64encode(pcm16).decode("ascii"),
                    "snr_db": round(float(pipe.snr_db), 1),
                    "rssi_db": round(float(pipe.rssi_db), 1),
                    "noise_floor_db": round(float(pipe.noise_floor_db), 1),
                    "ctcss_hz": pipe.detected_ctcss_hz,
                }
            )

        def _bg_classify(w_iq: np.ndarray, ctr_snap: int, nb_iq: np.ndarray, nb_fs: float, v_snap: int) -> None:
            try:
                res = classify_signal_iq(w_iq, float(actual_sr), float(ctr_snap), nb_iq, nb_fs, float(v_snap))
                res["_vfo_hz"] = v_snap
                pending_auto_res[0] = res
            except Exception as exc:
                log.debug("Browse auto-detect error: %s", exc)
            finally:
                auto_busy.release()

        def _bg_decode_text(v_snap: int, m_snap: str, buf_22k: np.ndarray) -> None:
            try:
                txt, _ = run_multimon_ng(m_snap, buf_22k)
                if txt and self.event_callback:
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": v_snap,
                            "modulation": m_snap,
                            "text": txt,
                            "timestamp": utc_now_iso(),
                        }
                    )
                    _emit_autodetect(v_snap, m_snap, f"{m_snap.upper()} Frame Decoded", None, 99)
            finally:
                decode_busy.release()

        def _bg_decode_lora(v_snap: int, m_snap: str, fs_iq: float, iq_buf_l: np.ndarray) -> None:
            try:
                pkts = decode_lora_iq_auto(iq_buf_l, fs_iq, mode_hint=m_snap, freq_hz=float(v_snap))
                if pkts and self.event_callback:
                    txt = " | ".join(p.summary for p in pkts[:3])
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": v_snap,
                            "modulation": pkts[0].protocol,
                            "text": txt,
                            "timestamp": utc_now_iso(),
                        }
                    )
                    _emit_autodetect(v_snap, pkts[0].protocol, pkts[0].summary, None, 99)
            finally:
                decode_busy.release()

        acc_site_info: List[Optional[Dict[str, Any]]] = [None]
        browse_ism_pipe: List[Optional[Rtl433Pipe]] = [None]
        browse_ism_key: List[Tuple[Optional[int], Optional[int]]] = [(None, None)]

        def _close_browse_ism_pipe() -> None:
            if browse_ism_pipe[0] is not None:
                browse_ism_pipe[0].close()
                browse_ism_pipe[0] = None
                browse_ism_key[0] = (None, None)

        def _sync_browse_ism_pipe() -> None:
            if not audio_enabled or active_mod not in ISM_MODES or chz is None or cur_vfo is None:
                _close_browse_ism_pipe()
                return
            want_key = (int(cur_vfo), int(round(chz.fs_ch)))
            if browse_ism_pipe[0] is not None and browse_ism_key[0] == want_key:
                return
            _close_browse_ism_pipe()
            v_snap = int(cur_vfo)
            def _on_pkt(pkt: Dict[str, Any]) -> None:
                row = _persist_ism_packet(self.db, self.event_callback, pkt, v_snap)
                if row and self.event_callback and cur_vfo == v_snap:
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": v_snap,
                            "modulation": "ism",
                            "text": row["summary"],
                            "timestamp": utc_now_iso(),
                        }
                    )
                    _emit_autodetect(v_snap, "ism", row["summary"], None, 99)
            def _on_pulse(pinfo: Dict[str, Any]) -> None:
                if self.event_callback and cur_vfo == v_snap:
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": v_snap,
                            "modulation": "ism",
                            "text": pinfo["summary"],
                            "timestamp": utc_now_iso(),
                        }
                    )
            browse_ism_pipe[0] = Rtl433Pipe(
                sample_rate=want_key[1],
                freq_hz=v_snap,
                on_packet=_on_pkt,
                on_pulse=_on_pulse,
                pulse_analyze=True,
            )
            browse_ism_key[0] = want_key

        def _emit_site_info(v_snap: int, new_si: Optional[Dict[str, Any]], det_mode_hint: Optional[str] = None) -> None:
            if not new_si or cur_vfo != v_snap:
                return
            merged = merge_site_info(acc_site_info[0], new_si)
            if not merged:
                return
            acc_site_info[0] = merged
            if self.event_callback:
                self.event_callback(
                    {
                        "type": "discovery_site_info",
                        "freq_hz": v_snap,
                        "site_info": merged,
                    }
                )
            try:
                self.db.update_discovered_site_info(
                    freq_hz=v_snap,
                    site_info_json=json.dumps(merged),
                    detected_mode=det_mode_hint,
                    detected_detail=merged.get("summary"),
                )
            except Exception:
                pass

        def _bg_decode_voice(v_snap: int, m_snap: str, bw_snap: int, buf_48k: np.ndarray) -> None:
            try:
                v16, meta, is_enc, proto, had_sync, site_info = run_dsd_fme(m_snap, buf_48k, bw_snap, freq_hz=v_snap, context="browse")
                proto_norm = (proto or m_snap).lower().split()[0]
                if proto_norm == "nxdn":
                    proto_norm = "nxdn96" if m_snap == "nxdn96" else "nxdn48"
                if proto_norm not in ("dmr", "p25", "nxdn48", "nxdn96", "ysf", "dstar"):
                    proto_norm = m_snap if m_snap in ("dmr", "p25", "nxdn48", "nxdn96", "ysf", "dstar") else "digital"
                if site_info:
                    _emit_site_info(v_snap, site_info, proto_norm)
                sum_txt = (acc_site_info[0].get("summary") if acc_site_info[0] and cur_vfo == v_snap else None) or meta
                if v16 is not None and v16.size >= 800:
                    last_dv_voice_mono[0] = time.monotonic()
                    for pos in range(0, v16.size, chunk_samples):
                        seg = v16[pos : pos + chunk_samples]
                        if seg.size > 0:
                            _emit_pcm_chunk(seg, source="dsd-fme")
                    if self.event_callback:
                        self.event_callback(
                            {
                                "type": "discovery_decode",
                                "freq_hz": v_snap,
                                "modulation": m_snap,
                                "text": f"[Voice] {sum_txt or proto}",
                                "timestamp": utc_now_iso(),
                            }
                        )
                    _emit_autodetect(v_snap, proto_norm, sum_txt or f"{proto_norm.upper()} Voice", None, 99)
                elif (is_enc or had_sync) and self.event_callback:
                    msg = f"[Encrypted {proto}] {sum_txt}" if is_enc else f"[{proto} Sync/Data] {sum_txt or 'No voice frames'}"
                    self.event_callback(
                        {
                            "type": "discovery_decode",
                            "freq_hz": v_snap,
                            "modulation": m_snap,
                            "text": msg.strip(),
                            "timestamp": utc_now_iso(),
                        }
                    )
                    _emit_autodetect(v_snap, proto_norm, sum_txt or ("Encrypted" if is_enc else "Sync Lock"), None, 98)
            finally:
                decode_busy.release()

        try:
            while not self.stop_event.is_set():
                with self.cfg_lock:
                    bc = dict(self.browse_cfg) if self.browse_cfg else None
                    lc = self.listen_cfg
                if bc is None or lc is not None:
                    break
                self.browse_changed.clear()

                req_center = max(1_000_000, int(bc["center_hz"]))
                req_vfo = int(bc["vfo_hz"]) if bc.get("vfo_hz") is not None else req_center
                # Clamp VFO within active visible span [req_center - half_bw, req_center + half_bw]
                req_vfo = max(req_center - half_bw + 10_000, min(req_center + half_bw - 10_000, req_vfo))
                req_mod = str(bc.get("modulation") or "auto").lower()
                req_audio = bool(bc.get("audio_enabled", False))

                center_changed = req_center != cur_center
                vfo_changed = req_vfo != cur_vfo
                mod_changed = req_mod != cur_req_mod
                audio_changed = req_audio != audio_enabled

                if center_changed:
                    cur_center = req_center
                    self.current_center_hz = cur_center
                    sdr.setFrequency(SOAPY_SDR_RX, 0, float(cur_center))
                    flushed = 0
                    t_fl = time.monotonic()
                    while flushed < settle_target and (time.monotonic() - t_fl) < 0.2 and not self.stop_event.is_set():
                        fl_res = sdr.readStream(rx_stream, [settle_chunk], len(settle_chunk), timeoutUs=80_000)
                        if fl_res.ret > 0:
                            flushed += int(fl_res.ret)
                    browse_max[:] = -110.0
                    log.info(
                        "Browse tuner %d tuned center %.4f MHz (span %.2f MHz)",
                        self.device_id,
                        cur_center / 1e6,
                        usable_bw / 1e6,
                    )

                if center_changed or vfo_changed or mod_changed or audio_changed or chz is None:
                    cur_vfo = req_vfo
                    cur_req_mod = req_mod
                    audio_enabled = req_audio
                    if vfo_changed or mod_changed or center_changed or chz is None:
                        active_mod = _pick_initial_mod(cur_req_mod, cur_vfo)
                        chz, pipe, bw_hz = _build_vfo_channelizer(cur_center, cur_vfo, active_mod)
                        out_accum = np.empty(0, dtype=np.float32)
                        auto_locked = False
                        last_auto_sig[0] = (None, None, None)
                        last_reported_pl[0] = None
                        pending_auto_res[0] = None
                        acc_site_info[0] = None
                        auto_wide_chunks.clear()
                        auto_nb_chunks.clear()
                        auto_wide_samples = 0
                        auto_nb_samples = 0
                        last_auto_mono = 0.0
                        if cur_req_mod == "auto" and audio_enabled:
                            _emit_autodetect(cur_vfo, None, "Scanning signal...", None, 0)
                    _sync_browse_ism_pipe()
                    _emit_browse_status()

                sr_res = sdr.readStream(rx_stream, [iq_buf], read_len, timeoutUs=200_000)
                if sr_res.ret <= 0:
                    if sr_res.ret == getattr(SoapySDR, "SOAPY_SDR_OVERFLOW", -4):
                        self.overflow_count += 1
                    continue

                iq_slice = iq_buf[: sr_res.ret]
                now_b = time.monotonic()

                # High-FPS (~18 Hz) live binary FFT across exact device usable bandwidth
                if (now_b - last_spec_mono) >= 0.055 and self.event_callback and cur_center is not None:
                    last_spec_mono = now_b
                    try:
                        fft_n = 65536 if actual_sr >= 5_500_000 else 32768
                        fft_iq = iq_slice[:fft_n] if iq_slice.size > fft_n else iq_slice
                        _, b_nf, u_f, u_d = analyze_discovery_spectrum(
                            iq=fft_iq,
                            sample_rate=actual_sr,
                            center_hz=cur_center,
                            step_hz=12500,
                            threshold_db=99.0,  # Pure visual browse — no hit scanning!
                            usable_ratio=usable_ratio,
                            dc_exclude_hz=dc_exclude_hz,
                            dc_interpolate=True,
                        )
                        browse_nf_db[0] = float(b_nf)
                        b_start = cur_center - half_bw
                        b_end = cur_center + half_bw
                        if u_f.size > 0 and b_end > b_start:
                            if cur_vfo is not None:
                                near_sig = np.abs(u_f - float(cur_vfo)) <= max(12_500.0, bw_hz * 0.5)
                                if np.any(near_sig):
                                    browse_snr_db[0] = float(np.max(u_d[near_sig]) - b_nf)
                            b_ids = np.clip(
                                ((u_f - b_start) / float(b_end - b_start) * (self.NUM_SPECTRUM_BINS - 1)).astype(np.int64),
                                0,
                                self.NUM_SPECTRUM_BINS - 1,
                            )
                            hop_bins = np.full(self.NUM_SPECTRUM_BINS, -150.0, dtype=np.float32)
                            np.maximum.at(hop_bins, b_ids, u_d)
                            mask_upd = hop_bins > -149.0
                            browse_bins[mask_upd] = hop_bins[mask_upd]
                            np.maximum(browse_max, browse_bins, out=browse_max)
                            bin_frame = pack_discovery_spectrum_binary(
                                active=True,
                                listening=audio_enabled,
                                browsing=True,
                                device_id=self.device_id,
                                start_hz=b_start,
                                end_hz=b_end,
                                center_hz=cur_vfo if cur_vfo is not None else cur_center,
                                hop_index=0,
                                hop_count=1,
                                noise_floor_db=b_nf,
                                threshold_db=float(self.cfg.get("threshold_db", 11.0)),
                                sweep_bins=browse_bins,
                                max_hold_bins=browse_max,
                                slice_b0=0,
                                slice_b1=self.NUM_SPECTRUM_BINS,
                            )
                            self.event_callback(bin_frame)
                    except Exception:
                        pass

                # Skip demodulation completely while muted (0% demod CPU until user clicks a signal!)
                if not audio_enabled or chz is None or pipe is None or cur_vfo is None:
                    continue

                y_bb = chz.extract_baseband_single(iq_slice)
                if y_bb.size == 0:
                    continue

                # Apply completed Auto-Detect result & hot-switch VFO demodulator in-place
                det_res = pending_auto_res[0]
                if det_res is not None:
                    pending_auto_res[0] = None
                    if det_res.get("_vfo_hz") == cur_vfo:
                        det_mode = det_res.get("mode")
                        det_conf = int(det_res.get("confidence") or 0)
                        det_detail = str(det_res.get("detail") or "")
                        det_ctcss = det_res.get("ctcss_hz")
                        if det_mode and det_conf >= 75:
                            auto_locked = True
                            if cur_req_mod == "auto" and det_mode != active_mod:
                                active_mod = det_mode
                                chz, pipe, bw_hz = _build_vfo_channelizer(cur_center, cur_vfo, active_mod)
                                _sync_browse_ism_pipe()
                                out_accum = np.empty(0, dtype=np.float32)
                                _emit_browse_status()
                            _emit_autodetect(cur_vfo, det_mode, det_detail, det_ctcss, det_conf)
                            if det_res.get("site_info"):
                                _emit_site_info(cur_vfo, det_res.get("site_info"), det_mode)
                        elif cur_req_mod == "auto" and not auto_locked:
                            _emit_autodetect(cur_vfo, None, det_detail or "Waiting for carrier...", None, 0)

                if cur_req_mod == "auto":
                    check_interval = 2.0 if auto_locked else 0.30
                    if (now_b - last_auto_mono) >= check_interval:
                        if auto_wide_samples < auto_target_wide:
                            auto_wide_chunks.append(iq_slice.copy())
                            auto_wide_samples += iq_slice.size
                        if auto_nb_samples < int(chz.fs_ch * 0.35):
                            auto_nb_chunks.append(y_bb.copy())
                            auto_nb_samples += y_bb.size
                        if auto_wide_samples >= min(auto_target_wide, 65536) and auto_nb_samples >= int(chz.fs_ch * 0.30):
                            if auto_busy.acquire(blocking=False):
                                w_cat = np.concatenate(auto_wide_chunks) if len(auto_wide_chunks) > 1 else auto_wide_chunks[0]
                                nb_cat = np.concatenate(auto_nb_chunks) if len(auto_nb_chunks) > 1 else auto_nb_chunks[0]
                                auto_wide_chunks.clear()
                                auto_nb_chunks.clear()
                                auto_wide_samples = 0
                                auto_nb_samples = 0
                                last_auto_mono = now_b
                                threading.Thread(
                                    target=_bg_classify,
                                    args=(w_cat, cur_center, nb_cat, float(chz.fs_ch), cur_vfo),
                                    daemon=True,
                                ).start()

                power = float(np.mean(y_bb.real * y_bb.real + y_bb.imag * y_bb.imag))
                pipe.rssi_db = 10.0 * math.log10(power + 1e-12)
                pipe.noise_floor_db = float(browse_nf_db[0])
                pipe.snr_db = float(browse_snr_db[0])

                audio_16k = pipe._demodulate(y_bb)
                if active_mod in ISM_MODES and browse_ism_pipe[0] is not None:
                    browse_ism_pipe[0].feed(y_bb)
                if audio_16k.size > 0:
                    out_accum = np.concatenate((out_accum, audio_16k)) if out_accum.size else audio_16k

                if pipe.detected_ctcss_hz and pipe.detected_ctcss_hz != last_reported_pl[0] and active_mod in ("nfm", "fm"):
                    last_reported_pl[0] = pipe.detected_ctcss_hz
                    _emit_autodetect(cur_vfo, active_mod, f"PL {pipe.detected_ctcss_hz:.1f} Hz", pipe.detected_ctcss_hz, 95)

                is_dt = active_mod in DIGITAL_TEXT_MODES
                is_dv = active_mod in DIGITAL_VOICE_MODES
                while out_accum.size >= chunk_samples:
                    seg = out_accum[:chunk_samples]
                    out_accum = out_accum[chunk_samples:]
                    if is_dv:
                        if (time.monotonic() - last_dv_voice_mono[0]) > 1.8:
                            _emit_pcm_chunk(seg * 0.22, source="raw")
                    else:
                        _emit_pcm_chunk(seg, source="analog")

                if is_dt and pipe.digital_chunks_22k:
                    total_22k = sum(c.size for c in pipe.digital_chunks_22k)
                    if total_22k >= int(MULTIMON_RATE * 1.5):
                        buf_22k = np.concatenate(pipe.digital_chunks_22k)
                        pipe.digital_chunks_22k = []
                        if decode_busy.acquire(blocking=False):
                            threading.Thread(target=_bg_decode_text, args=(cur_vfo, active_mod, buf_22k), daemon=True).start()

                if is_dv and pipe.digital_voice_chunks_48k:
                    total_dv = sum(c.size for c in pipe.digital_voice_chunks_48k)
                    if total_dv >= int(chz.fs_ch * 1.2):
                        buf_dv = np.concatenate(pipe.digital_voice_chunks_48k)
                        pipe.digital_voice_chunks_48k = []
                        buf_48k = resample_poly_1d(buf_dv, float(chz.fs_ch), DSD_RATE)
                        if decode_busy.acquire(blocking=False):
                            threading.Thread(target=_bg_decode_voice, args=(cur_vfo, active_mod, bw_hz, buf_48k), daemon=True).start()

                if active_mod in LORA_MODES and pipe.lora_iq_chunks:
                    total_lora = sum(c.size for c in pipe.lora_iq_chunks)
                    if total_lora >= int(chz.fs_ch * 1.0):
                        buf_lora = np.concatenate(pipe.lora_iq_chunks)
                        tail_n = int(chz.fs_ch * 0.35)
                        pipe.lora_iq_chunks = [buf_lora[-tail_n:].copy()] if buf_lora.size > tail_n else []
                        if decode_busy.acquire(blocking=False):
                            threading.Thread(target=_bg_decode_lora, args=(cur_vfo, active_mod, float(chz.fs_ch), buf_lora), daemon=True).start()
        finally:
            _close_browse_ism_pipe()
            self.browse_changed.clear()
            if self.event_callback:
                self.event_callback(
                    {
                        "type": "discovery_browse_status",
                        "active": False,
                        "center_hz": cur_center,
                        "vfo_hz": None,
                        "audio_enabled": False,
                        "device_id": self.device_id,
                        "device_label": self.device_cfg["label"],
                    }
                )
            log.info("Discovery tuner %d exited Live Spectrum Browse mode", self.device_id)

    def _verify_candidate_signal(
        self,
        sdr: Any,
        rx_stream: Any,
        actual_sr: int,
        cand: Dict[str, Any],
        settle_chunk: np.ndarray,
        settle_target: int,
        local_buf: np.ndarray,
    ) -> None:
        """Tier-2 Verification Dwell (~220 ms): park briefly on a candidate frequency, run the
        Two-Stage Auto Detect classifier + dsd-fme, and either promote with protocol/PL tags or
        lock out unmodulated clock birdies / RFI spurs into status='rfi'."""
        f_hz = int(cand["freq_hz"])
        off_hz = int(min(actual_sr * 0.14, 150_000))
        v_center = f_hz + off_hz
        sdr.setFrequency(SOAPY_SDR_RX, 0, float(v_center))

        flushed = 0
        t_fl = time.monotonic()
        while flushed < settle_target and (time.monotonic() - t_fl) < 0.15 and not self.stop_event.is_set():
            r = sdr.readStream(rx_stream, [settle_chunk], len(settle_chunk), timeoutUs=80_000)
            if r.ret > 0:
                flushed += int(r.ret)

        target_n = max(32_768, min(int(actual_sr * 0.22), 450_000))
        parts: List[np.ndarray] = []
        got = 0
        t0 = time.monotonic()
        while got < target_n and (time.monotonic() - t0) < 0.45 and not self.stop_event.is_set() and not self.listen_changed.is_set():
            want = min(len(local_buf), target_n - got)
            sr_res = sdr.readStream(rx_stream, [local_buf], want, timeoutUs=120_000)
            if sr_res.ret > 0:
                parts.append(local_buf[: sr_res.ret].copy())
                got += int(sr_res.ret)
        if not parts or self.stop_event.is_set() or self.listen_changed.is_set():
            return

        w_iq = np.concatenate(parts) if len(parts) > 1 else parts[0]
        v_ch = {
            "id": 0,
            "freq_hz": f_hz,
            "label": f"Verify_{f_hz / 1e6:.4f}",
            "modulation": "nfm",
            "bandwidth_hz": 12500,
            "squelch_open_db": 0.0,
            "squelch_close_db": 0.0,
            "hangtime_ms": 1000,
            "cw_filter": 0,
        }
        chz = FFTChannelizer(
            sample_rate=actual_sr,
            center_hz=v_center,
            channels=[v_ch],
            pre_trigger_ms=0,
            min_tx_ms=100,
            device_id=self.device_id,
        )
        nb_iq = chz.extract_baseband_single(w_iq)
        if nb_iq.size < 1024:
            return

        res = classify_signal_iq(w_iq, float(actual_sr), float(v_center), nb_iq, float(chz.fs_ch), float(f_hz), allow_dsd=True)
        det_mode = res.get("mode")
        if det_mode:
            bw_est = int(res.get("occ_bw_hz") or cand["est_bandwidth_hz"] or 12500)
            if det_mode == "wfm":
                bw_est = 200000
            elif bw_est < 6250:
                bw_est = int(cand["est_bandwidth_hz"] or 12500)
            row = self.db.upsert_discovered_signal(
                freq_hz=f_hz,
                snr_db=max(float(cand["snr_db"]), float(res.get("peak_snr_db") or 0.0)),
                noise_floor_db=float(cand["noise_floor_db"]),
                est_bandwidth_hz=bw_est,
                device_id=self.device_id,
                status="new",
                detected_mode=det_mode,
                detected_detail=res.get("detail"),
                detected_ctcss_hz=res.get("ctcss_hz"),
                detected_confidence=res.get("confidence"),
                site_info_json=json.dumps(res["site_info"]) if res.get("site_info") else None,
            )
            with self.cfg_lock:
                self.active_disc_freqs.add(f_hz)
            log.info(
                "Gatekeeper VERIFIED %.4f MHz -> %s (%s, %d%%)",
                f_hz / 1e6,
                det_mode.upper(),
                res.get("detail") or "",
                int(res.get("confidence") or 0),
            )
            if self.event_callback:
                self.event_callback({"type": "discovery_hit", "signal": row})
        elif res.get("is_rfi"):
            self.db.upsert_discovered_signal(
                freq_hz=f_hz,
                snr_db=float(cand["snr_db"]),
                noise_floor_db=float(cand["noise_floor_db"]),
                est_bandwidth_hz=int(cand["est_bandwidth_hz"] or 6250),
                device_id=self.device_id,
                status="rfi",
                detected_mode=None,
                detected_detail=res.get("detail") or "Unmodulated Carrier / RFI",
                detected_ctcss_hz=None,
                detected_confidence=0,
            )
            with self.cfg_lock:
                self.rfi_freqs.add(f_hz)
            log.info("Gatekeeper REJECTED RFI/Birdie %.4f MHz (%s)", f_hz / 1e6, res.get("detail"))
            if self.event_callback:
                self.event_callback({"type": "discovery_updated"})

    def run(self) -> None:
        sdr = None
        rx_stream = None
        try:
            sdr = _open_soapy_device(self.device_cfg)
            actual_sr = int(round(sdr.getSampleRate(SOAPY_SDR_RX, 0)))
            is_sdrplay = (self.device_cfg.get("driver") or "").lower() == "sdrplay"
            usable_ratio = 0.80 if is_sdrplay else 0.78
            # Narrow DC notch after complex mean removal + baseline flattening lets us use 80% of device BW
            # and park in a single non-hopping window whenever span <= usable_bw!
            dc_exclude_hz = 25_000.0 if is_sdrplay else 15_000.0
            usable_bw = int(actual_sr * usable_ratio)

            rx_stream = sdr.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32)
            sdr.activateStream(rx_stream)
            self.status = "running"
            self.last_error = None

            with self.cfg_lock:
                c0 = dict(self.cfg)
            self.db.update_device_status(
                self.device_id,
                "running",
                c0["start_hz"],
                {
                    "mode": "discovery",
                    "windows": [
                        {
                            "center_hz": (c0["start_hz"] + c0["end_hz"]) // 2,
                            "min_freq_hz": c0["start_hz"],
                            "max_freq_hz": c0["end_hz"],
                            "span_hz": c0["end_hz"] - c0["start_hz"],
                            "channel_count": 0,
                        }
                    ],
                },
                None,
            )
            log.info(
                "Discovery tuner %d (%s) sweeping %.3f-%.3f MHz @ %.2f MS/s",
                self.device_id,
                self.device_cfg["label"],
                c0["start_hz"] / 1e6,
                c0["end_hz"] / 1e6,
                actual_sr / 1e6,
            )

            hop_idx = 0
            last_tuned_hz: Optional[int] = None
            settle_chunk = np.empty(min(32_768, max(8192, int(actual_sr * 0.012))), dtype=np.complex64)
            settle_target = int(actual_sr * 0.025)  # Fast 25 ms post-retune PLL/AGC settling flush
            read_chunk = min(131_072, max(16_384, int(actual_sr * 0.03)))
            local_buf = np.empty(read_chunk, dtype=np.complex64)
            if self.event_callback:
                self.event_callback(
                    {
                        "type": "discovery_meta",
                        "active": True,
                        "device_id": self.device_id,
                        "device_label": self.device_cfg["label"],
                        "sample_rate": actual_sr,
                    }
                )

            while not self.stop_event.is_set():
                with self.cfg_lock:
                    lc = dict(self.listen_cfg) if self.listen_cfg else None
                    bc = dict(self.browse_cfg) if self.browse_cfg else None
                if bc is not None:
                    self._run_browse_loop(sdr, rx_stream, actual_sr, usable_ratio, dc_exclude_hz)
                    last_tuned_hz = None
                    continue
                if lc is not None:
                    self._run_listen_loop(sdr, rx_stream, actual_sr, lc)
                    last_tuned_hz = None  # Force clean retune when returning from live listen
                    continue

                with self.cfg_lock:
                    cfg = dict(self.cfg)
                    known_freqs = list(self.known_freqs)
                    ignored_freqs = set(self.ignored_freqs)
                    rfi_freqs = set(self.rfi_freqs)
                    active_disc_freqs = set(self.active_disc_freqs)

                start_hz = cfg["start_hz"]
                end_hz = cfg["end_hz"]
                step_hz = cfg["step_hz"]
                thresh_db = cfg["threshold_db"]
                dwell_sec = cfg["dwell_ms"] / 1000.0
                ignore_known = cfg["ignore_known"]
                rfi_gatekeeper = bool(cfg.get("rfi_gatekeeper", True))

                centers = self._build_hop_centers(start_hz, end_hz, usable_bw, dc_exclude_hz)
                hop_idx = hop_idx % len(centers)
                center_hz = centers[hop_idx]
                self.current_center_hz = center_hz

                # Only retune & flush settling IQ when center_hz actually changes (ZERO hopping when span <= usable_bw!)
                if center_hz != last_tuned_hz:
                    sdr.setFrequency(SOAPY_SDR_RX, 0, float(center_hz))
                    last_tuned_hz = center_hz
                    flushed = 0
                    t_flush = time.monotonic()
                    while flushed < settle_target and (time.monotonic() - t_flush) < 0.25 and not self.stop_event.is_set():
                        fl_res = sdr.readStream(rx_stream, [settle_chunk], len(settle_chunk), timeoutUs=100_000)
                        if fl_res.ret > 0:
                            flushed += int(fl_res.ret)

                # Capture dwell_ms of IQ samples (capped at 55 ms -> 40-55 full 4096/8192-pt FFT averages, super fast!)
                target_samples = max(8192, int(actual_sr * min(dwell_sec, 0.055)))
                collected: List[np.ndarray] = []
                got = 0
                t_start = time.monotonic()
                while got < target_samples and not self.stop_event.is_set():
                    want = min(read_chunk, target_samples - got)
                    sr_res = sdr.readStream(rx_stream, [local_buf], want, timeoutUs=250_000)
                    if sr_res.ret > 0:
                        collected.append(local_buf[: sr_res.ret].copy())
                        got += sr_res.ret
                    elif sr_res.ret == getattr(SoapySDR, "SOAPY_SDR_OVERFLOW", -4):
                        self.overflow_count += 1
                    elif time.monotonic() - t_start > dwell_sec + 0.5:
                        break

                if self.stop_event.is_set() or not collected:
                    break

                iq = np.concatenate(collected) if len(collected) > 1 else collected[0]
                hits, med_nf, u_freqs, u_db = analyze_discovery_spectrum(
                    iq=iq,
                    sample_rate=actual_sr,
                    center_hz=center_hz,
                    step_hz=step_hz,
                    threshold_db=thresh_db,
                    usable_ratio=usable_ratio,
                    dc_exclude_hz=dc_exclude_hz,
                )

                # Vectorized C-speed peak-preserving stitch into 2048-bin spectrum + binary Uint8 frame
                bin_frame: Optional[bytes] = None
                if u_freqs.size > 0 and end_hz > start_hz:
                    in_range = (u_freqs >= start_hz) & (u_freqs <= end_hz)
                    if np.any(in_range):
                        f_in = u_freqs[in_range]
                        d_in = u_db[in_range]
                        bin_ids = np.clip(
                            ((f_in - start_hz) / float(end_hz - start_hz) * (self.NUM_SPECTRUM_BINS - 1)).astype(np.int64),
                            0,
                            self.NUM_SPECTRUM_BINS - 1,
                        )
                        hop_bins = np.full(self.NUM_SPECTRUM_BINS, -150.0, dtype=np.float32)
                        np.maximum.at(hop_bins, bin_ids, d_in)
                        mask_upd = hop_bins > -149.0
                        b0 = int(np.min(b_ids)) if (b_ids := bin_ids).size else 0
                        b1 = int(np.max(bin_ids)) + 1
                        with self.cfg_lock:
                            self.sweep_bins[mask_upd] = hop_bins[mask_upd]
                            np.maximum(self.max_hold_bins, self.sweep_bins, out=self.max_hold_bins)
                            bin_frame = pack_discovery_spectrum_binary(
                                active=True,
                                listening=False,
                                device_id=self.device_id,
                                start_hz=start_hz,
                                end_hz=end_hz,
                                center_hz=center_hz,
                                hop_index=hop_idx,
                                hop_count=len(centers),
                                noise_floor_db=med_nf,
                                threshold_db=thresh_db,
                                sweep_bins=self.sweep_bins,
                                max_hold_bins=self.max_hold_bins,
                                slice_b0=b0,
                                slice_b1=b1,
                            )
                    else:
                        with self.cfg_lock:
                            bin_frame = pack_discovery_spectrum_binary(
                                active=True,
                                listening=False,
                                device_id=self.device_id,
                                start_hz=start_hz,
                                end_hz=end_hz,
                                center_hz=center_hz,
                                hop_index=hop_idx,
                                hop_count=len(centers),
                                noise_floor_db=med_nf,
                                threshold_db=thresh_db,
                                sweep_bins=self.sweep_bins,
                                max_hold_bins=self.max_hold_bins,
                                slice_b0=0,
                                slice_b1=0,
                            )

                # Tier-1 Gatekeeper + Discovered Signal Persistence within [start_hz, end_hz]
                for h in hits:
                    f_hz = int(h["freq_hz"])
                    if f_hz < start_hz or f_hz > end_hz:
                        continue
                    if f_hz in ignored_freqs or f_hz in rfi_freqs:
                        continue
                    if ignore_known and any(abs(kf - f_hz) <= max(6250, step_hz // 2) for kf in known_freqs):
                        continue

                    # Already verified active signal -> just increment hit_count / peak_snr immediately
                    if not rfi_gatekeeper or f_hz in active_disc_freqs:
                        row = self.db.upsert_discovered_signal(
                            freq_hz=f_hz,
                            snr_db=h["snr_db"],
                            noise_floor_db=h["noise_floor_db"],
                            est_bandwidth_hz=h["est_bandwidth_hz"],
                            device_id=self.device_id,
                        )
                        if self.event_callback:
                            self.event_callback({"type": "discovery_hit", "signal": row})
                        continue

                    # Tier 1 Fast Spectral Filter (0 ms extra dwell):
                    raw_bw = int(h.get("raw_bandwidth_hz") or h.get("est_bandwidth_hz") or 6250)
                    if raw_bw > 250_000:
                        # Broadband switching hash -> auto-lock as RFI without retuning
                        self.db.upsert_discovered_signal(
                            freq_hz=f_hz,
                            snr_db=h["snr_db"],
                            noise_floor_db=h["noise_floor_db"],
                            est_bandwidth_hz=raw_bw,
                            device_id=self.device_id,
                            status="rfi",
                            detected_detail=f"Broadband Hash ({raw_bw // 1000} kHz)",
                        )
                        with self.cfg_lock:
                            self.rfi_freqs.add(f_hz)
                        if self.event_callback:
                            self.event_callback({"type": "discovery_updated"})
                        continue

                    # Require >= 2 hits OR >= 12 dB SNR before queueing for Tier-2 modulation dwell
                    cnt = self.candidate_hits.get(f_hz, 0) + 1
                    self.candidate_hits[f_hz] = cnt
                    if cnt >= 2 or float(h["snr_db"]) >= 12.0:
                        prev_c = self.verify_queue.get(f_hz)
                        if prev_c is None or float(h["snr_db"]) > float(prev_c["snr_db"]):
                            if len(self.verify_queue) < 32 or f_hz in self.verify_queue:
                                self.verify_queue[f_hz] = dict(h)

                # Push zero-JSON 4.1 KB binary spectrum frame directly to UI clients
                if self.event_callback and bin_frame is not None:
                    self.event_callback(bin_frame)

                # Honor remaining dwell pacing if FFT finished early (interrupt immediately on listen request!)
                elapsed = time.monotonic() - t_start
                if elapsed < dwell_sec and not self.stop_event.is_set() and not self.listen_changed.is_set():
                    self.listen_changed.wait(min(0.5, dwell_sec - elapsed))

                next_hop = (hop_idx + 1) % len(centers)
                # Tier-2 Async Candidate Verification: at the end of a sweep pass (or periodically when parked),
                # verify up to 2 highest-SNR queued candidates (~220 ms each) without slowing down normal hops!
                if (
                    rfi_gatekeeper
                    and self.verify_queue
                    and (next_hop == 0 or len(centers) == 1)
                    and not self.stop_event.is_set()
                    and not self.listen_changed.is_set()
                ):
                    top_cands = sorted(self.verify_queue.values(), key=lambda x: float(x["snr_db"]), reverse=True)[:2]
                    for cand in top_cands:
                        cf = int(cand["freq_hz"])
                        self.verify_queue.pop(cf, None)
                        self.candidate_hits.pop(cf, None)
                        if self.stop_event.is_set() or self.listen_changed.is_set():
                            break
                        self._verify_candidate_signal(
                            sdr, rx_stream, actual_sr, cand, settle_chunk, settle_target, local_buf
                        )
                        last_tuned_hz = None  # Force clean retune back to sweep center

                hop_idx = next_hop

        except Exception as exc:
            err_msg = str(exc)
            lower = err_msg.lower()
            is_busy = any(
                tok in lower
                for tok in ("busy", "claim", "open", "in use", "access", "locked", "sdrplay_api", "fail")
            )
            self.status = "busy" if is_busy else "stopped"
            self.last_error = err_msg
            log.error("Discovery device %d (%s) unavailable (%s): %s", self.device_id, self.device_cfg["label"], self.status, err_msg)
            self.db.update_device_status(self.device_id, self.status, None, None, err_msg)
        finally:
            if sdr is not None and rx_stream is not None:
                try:
                    sdr.deactivateStream(rx_stream)
                except Exception:
                    pass
                try:
                    sdr.closeStream(rx_stream)
                except Exception:
                    pass
            rx_stream = None
            if sdr is not None:
                try:
                    sdr.close()
                except Exception:
                    pass
            sdr = None
            gc.collect()
            if self.status == "running":
                self.status = "stopped"
                self.db.update_device_status(self.device_id, "stopped", None, None, None)
            if self.event_callback:
                self.event_callback({"type": "discovery_spectrum", "timestamp": utc_now_iso(), "active": False, "device_id": self.device_id})
            log.info("Discovery tuner %d (%s) stopped and hardware released", self.device_id, self.device_cfg["label"])


class ScheduledRecorderThread(threading.Thread):
    """Takes exclusive ownership of one SDR device to record a single preset channel
    for duration_sec or until dead_air_sec of continuous dead air, then releases the SDR."""

    def __init__(
        self,
        schedule: Dict[str, Any],
        device_cfg: Dict[str, Any],
        channel_cfg: Dict[str, Any],
        db: DBClient,
        settings: Dict[str, str],
        event_callback=None,
        on_finished=None,
    ):
        super().__init__(daemon=True, name=f"SchedRec-{schedule['id']}-Dev{device_cfg['id']}")
        self.schedule = dict(schedule)
        self.schedule_id = int(schedule["id"])
        self.device_cfg = dict(device_cfg)
        self.device_id = int(device_cfg["id"])
        self.channel_cfg = dict(channel_cfg)
        self.channel_id = int(channel_cfg["id"])
        self.db = db
        self.settings = dict(settings)
        self.event_callback = event_callback
        self.on_finished = on_finished

        self.duration_sec = max(10.0, float(schedule.get("duration_sec") or 1800))
        self.dead_air_sec = max(0.0, float(schedule.get("dead_air_sec") or 0))
        self.transcribe = bool(int(schedule.get("transcribe") if schedule.get("transcribe") is not None else 1))

        self.stop_event = threading.Event()
        self.telemetry_lock = threading.Lock()
        self.status = "starting"
        self.last_error: Optional[str] = None
        self.overflow_count = 0
        self.current_center_hz = int(channel_cfg["freq_hz"]) + 25_000
        self.started_mono = time.monotonic()
        self.last_active_mono = self.started_mono
        self.latest_channel_telemetry: Optional[Dict[str, Any]] = None

    def stop(self) -> None:
        self.stop_event.set()

    def get_snapshot(self) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        now = time.monotonic()
        elapsed = max(0.0, now - self.started_mono)
        remaining = max(0.0, self.duration_sec - elapsed)
        dead_air_elapsed = max(0.0, now - self.last_active_mono)
        with self.telemetry_lock:
            dev_info = {
                "device_id": self.device_id,
                "label": self.device_cfg["label"],
                "driver": self.device_cfg["driver"],
                "sample_rate": int(self.device_cfg["sample_rate"]),
                "mode": "scheduled",
                "status": self.status,
                "center_hz": self.current_center_hz,
                "window_count": 1,
                "overflows": self.overflow_count,
                "last_error": self.last_error,
                "schedule_id": self.schedule_id,
                "schedule_name": self.schedule.get("name") or self.channel_cfg["label"],
                "elapsed_sec": round(elapsed, 1),
                "remaining_sec": round(remaining, 1),
                "dead_air_sec": self.dead_air_sec,
                "dead_air_elapsed_sec": round(dead_air_elapsed, 1),
            }
            chs = [self.latest_channel_telemetry] if self.latest_channel_telemetry else []
            return dev_info, chs

    def run(self) -> None:
        sdr = None
        rx_stream = None
        wav_file = None
        raw_wav_path = None
        stop_reason = "completed"
        final_filename: Optional[str] = None
        err_msg: Optional[str] = None
        started_utc = datetime.now(timezone.utc)
        total_audio_samples = 0
        peak_snr_db = 0.0
        last_noise_floor_db = -100.0
        trim_tail_sec = 0.0

        try:
            sdr = _open_soapy_device(self.device_cfg)
            actual_sr = int(round(sdr.getSampleRate(SOAPY_SDR_RX, 0)))
            global_off = float(self.settings.get("squelch_global_offset_db", 0.0))

            # Park +25 kHz off channel frequency to avoid Zero-IF DC spike
            freq_hz = int(self.channel_cfg["freq_hz"])
            self.current_center_hz = freq_hz + 25_000
            sdr.setFrequency(SOAPY_SDR_RX, 0, float(self.current_center_hz))

            chz = FFTChannelizer(
                sample_rate=actual_sr,
                center_hz=self.current_center_hz,
                channels=[self.channel_cfg],
                pre_trigger_ms=0,
                min_tx_ms=100,
                max_tx_sec=self.duration_sec + 60,
                device_id=self.device_id,
                global_offset_db=global_off,
            )
            pipe = chz.pipelines[self.channel_id]

            local_dt = started_utc.astimezone()
            safe_sched = sanitize_label(self.schedule.get("name") or "Sched")
            safe_ch = sanitize_label(self.channel_cfg["label"])
            base_name = f"SCHED_{safe_sched}_{safe_ch}_{local_dt.strftime('%Y%m%d_%H%M%S')}_{freq_hz}"
            raw_wav_path = os.path.join(QUEUE_DIR, f".{base_name}.rec.wav")
            wav_file = sf.SoundFile(raw_wav_path, mode="w", samplerate=AUDIO_RATE, channels=1, subtype="PCM_16")

            rx_stream = sdr.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32)
            sdr.activateStream(rx_stream)

            self.started_mono = time.monotonic()
            self.last_active_mono = self.started_mono
            self.status = "running"
            self.last_error = None
            self.db.update_device_status(
                self.device_id,
                "running",
                self.current_center_hz,
                {
                    "mode": "scheduled",
                    "schedule_id": self.schedule_id,
                    "schedule_name": self.schedule.get("name") or self.channel_cfg["label"],
                    "windows": [
                        {
                            "center_hz": self.current_center_hz,
                            "min_freq_hz": freq_hz,
                            "max_freq_hz": freq_hz,
                            "span_hz": 0,
                            "channel_count": 1,
                            "channel_ids": [self.channel_id],
                            "channel_labels": [self.channel_cfg["label"]],
                        }
                    ],
                },
                None,
            )
            log.info(
                "Scheduled recording #%d (%s) took over device %d (%s) on %s (%.4f MHz) for up to %.0fs (dead_air=%.0fs)",
                self.schedule_id,
                self.schedule.get("name"),
                self.device_id,
                self.device_cfg["label"],
                self.channel_cfg["label"],
                freq_hz / 1e6,
                self.duration_sec,
                self.dead_air_sec,
            )

            chunk_len = min(262_144, max(16_384, int(actual_sr * 0.04)))
            chunk_len = (chunk_len // 1024) * 1024
            iq_queue: queue.Queue = queue.Queue(maxsize=24)

            def _usb_reader():
                local_buf = np.empty(chunk_len, dtype=np.complex64)
                ovf_code = getattr(SoapySDR, "SOAPY_SDR_OVERFLOW", -4)
                to_code = getattr(SoapySDR, "SOAPY_SDR_TIMEOUT", -1)
                while not self.stop_event.is_set():
                    sr_res = sdr.readStream(rx_stream, [local_buf], chunk_len, timeoutUs=500_000)
                    if sr_res.ret > 0:
                        try:
                            iq_queue.put_nowait(local_buf[: sr_res.ret].copy())
                        except queue.Full:
                            self.overflow_count += 1
                    elif sr_res.ret == ovf_code:
                        self.overflow_count += 1
                    elif sr_res.ret == to_code:
                        continue
                    else:
                        time.sleep(0.02)

            reader_thread = threading.Thread(
                target=_usb_reader, daemon=True, name=f"SchedUSB-{self.device_id}"
            )
            reader_thread.start()

            spec = chz.ch_specs[0]
            signal_active = False
            first_sample_init = False

            try:
                while not self.stop_event.is_set():
                    now = time.monotonic()
                    if (now - self.started_mono) >= self.duration_sec:
                        stop_reason = "completed"
                        break
                    if self.dead_air_sec > 0 and (now - self.last_active_mono) >= self.dead_air_sec:
                        stop_reason = "dead_air"
                        trim_tail_sec = max(0.0, self.dead_air_sec - 2.0)
                        break

                    try:
                        samples = iq_queue.get(timeout=0.25)
                    except queue.Empty:
                        continue

                    # Run channelizer FFT directly to extract baseband IQ for this channel
                    buf = np.concatenate((chz.overlap_tail, samples.astype(np.complex64, copy=False)))
                    if buf.size < chz.n_fft:
                        chz.overlap_tail = buf
                        continue
                    n_frames = (buf.size - chz.n_fft) // chz.hop_in + 1
                    consumed = n_frames * chz.hop_in
                    chz.overlap_tail = buf[consumed:].copy()
                    itemsize = buf.strides[0]
                    frames = np.lib.stride_tricks.as_strided(
                        buf, shape=(n_frames, chz.n_fft), strides=(chz.hop_in * itemsize, itemsize)
                    )
                    spectrum = sp_fft.fft(frames, axis=1, workers=1)
                    frame_idx = (chz.frame_mod4 + np.arange(n_frames, dtype=np.int64)) & 3
                    chz.frame_mod4 = int((chz.frame_mod4 + n_frames) & 3)
                    q_start = (chz.k_out - chz.hop_out) // 2
                    q_end = q_start + chz.hop_out
                    n_out = n_frames * chz.hop_out

                    x_ch = spectrum[:, spec["bin_indices"]] * spec["h_mask"]
                    b_mod4 = spec["b_k"] & 3
                    if b_mod4 != 0:
                        x_ch *= chz._phase4_lut[(b_mod4 * frame_idx) & 3][:, None]
                    y_frames = sp_fft.ifft(x_ch, axis=1, workers=1)
                    z = y_frames[:, q_start:q_end].reshape(-1)
                    omega = spec["omega_res"]
                    if abs(omega) > 1e-12:
                        phases = spec["rotor_phase"] + omega * np.arange(n_out, dtype=np.float32)
                        z = z * np.exp(1j * phases).astype(np.complex64)
                        spec["rotor_phase"] = float((spec["rotor_phase"] + omega * n_out) % (2.0 * np.pi))

                    if z.size == 0:
                        continue

                    # Track RSSI / rolling 25th-percentile noise floor / SNR for dead-air watchdog & telemetry
                    power = float(np.mean(z.real * z.real + z.imag * z.imag))
                    pipe.rssi_db = 10.0 * math.log10(power + 1e-12)
                    if not signal_active or pipe.rssi_db < (pipe.noise_floor_db + 2.5):
                        pipe.noise_history.append(pipe.rssi_db)
                    pipe.noise_floor_db = (
                        float(np.percentile(pipe.noise_history, 25))
                        if len(pipe.noise_history) >= 3
                        else pipe.rssi_db
                    )
                    pipe.snr_db = pipe.rssi_db - pipe.noise_floor_db
                    last_noise_floor_db = pipe.noise_floor_db
                    if pipe.snr_db > peak_snr_db:
                        peak_snr_db = pipe.snr_db

                    eff_open, eff_close = pipe.effective_thresholds()
                    if not signal_active:
                        if pipe.snr_db >= eff_open:
                            signal_active = True
                            self.last_active_mono = time.monotonic()
                    else:
                        if pipe.snr_db >= eff_close:
                            self.last_active_mono = time.monotonic()
                        else:
                            signal_active = False

                    pipe.squelch_open = True  # Always recording continuously during scheduled takeover!
                    if not first_sample_init:
                        pipe.prev_iq = z[0]
                        first_sample_init = True
                    audio_16k = pipe._demodulate(z)
                    wav_file.write(audio_16k)
                    total_audio_samples += audio_16k.size

                    with self.telemetry_lock:
                        self.latest_channel_telemetry = pipe.telemetry_dict()
            finally:
                self.stop_event.set()
                reader_thread.join(timeout=2.0)

            if self.stop_event.is_set() and stop_reason == "completed" and (time.monotonic() - self.started_mono) < (self.duration_sec - 1.0):
                stop_reason = "cancelled"

        except Exception as exc:
            err_msg = str(exc)
            stop_reason = "error"
            log.error("Scheduled recording #%d failed: %s", self.schedule_id, err_msg)
        finally:
            if wav_file is not None:
                try:
                    wav_file.flush()
                    wav_file.close()
                except Exception:
                    pass
            if sdr is not None and rx_stream is not None:
                try:
                    sdr.deactivateStream(rx_stream)
                except Exception:
                    pass
                try:
                    sdr.closeStream(rx_stream)
                except Exception:
                    pass
            rx_stream = None
            if sdr is not None:
                try:
                    sdr.close()
                except Exception:
                    pass
            sdr = None
            gc.collect()
            self.status = "stopped"

        # Finalize MP3 recording & insert into Dispatch Feed
        duration_recorded = total_audio_samples / float(AUDIO_RATE)
        if raw_wav_path and os.path.exists(raw_wav_path) and duration_recorded >= 0.5:
            effective_dur = max(1.0, duration_recorded - trim_tail_sec) if trim_tail_sec > 0 else duration_recorded
            local_dt = started_utc.astimezone()
            safe_sched = sanitize_label(self.schedule.get("name") or "Sched")
            safe_ch = sanitize_label(self.channel_cfg["label"])
            freq_hz = int(self.channel_cfg["freq_hz"])
            base_name = f"SCHED_{safe_sched}_{safe_ch}_{local_dt.strftime('%Y%m%d_%H%M%S')}_{freq_hz}"
            mp3_name = f"{base_name}.mp3"
            mp3_path = os.path.join(RECORDINGS_DIR, mp3_name)
            wav_queue_path = os.path.join(QUEUE_DIR, f"{base_name}.wav")
            bitrate = f"{int(self.settings.get('audio_bitrate_kbps', 48))}k"

            ff_cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", raw_wav_path]
            if trim_tail_sec > 0 and effective_dur < duration_recorded:
                ff_cmd.extend(["-t", f"{effective_dur:.2f}"])
            if (self.channel_cfg.get("modulation") or "nfm").lower() in ANALOG_VOICE_MODES:
                ff_cmd.extend(["-af", ANALOG_VOICE_FFMPEG_AF])
            ff_cmd.extend(["-ac", "1", "-ar", str(AUDIO_RATE), "-b:a", bitrate, mp3_path])

            proc = subprocess.run(ff_cmd, capture_output=True, timeout=120, check=False)
            if proc.returncode == 0 and os.path.exists(mp3_path):
                final_filename = mp3_name
                if self.transcribe:
                    if trim_tail_sec > 0 and effective_dur < duration_recorded:
                        subprocess.run(
                            ["ffmpeg", "-y", "-loglevel", "error", "-i", raw_wav_path, "-t", f"{effective_dur:.2f}", "-ac", "1", "-ar", str(AUDIO_RATE), wav_queue_path],
                            capture_output=True,
                            timeout=120,
                            check=False,
                        )
                        try:
                            os.remove(raw_wav_path)
                        except OSError:
                            pass
                    else:
                        os.replace(raw_wav_path, wav_queue_path)
                else:
                    try:
                        os.remove(raw_wav_path)
                    except OSError:
                        pass
            else:
                fallback_wav = f"{base_name}.wav"
                os.replace(raw_wav_path, os.path.join(RECORDINGS_DIR, fallback_wav))
                final_filename = fallback_wav

            tx_status = "queued" if (self.transcribe and os.path.exists(wav_queue_path)) else "done"
            init_txt = "" if tx_status == "queued" else f"[Scheduled recording ({stop_reason})]"
            tx_id = self.db.insert_transcription(
                channel_id=self.channel_id,
                label=f"{self.channel_cfg['label']} [Sched]",
                freq_hz=freq_hz,
                started_at=started_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                duration_sec=effective_dur,
                peak_snr_db=peak_snr_db,
                noise_floor_db=last_noise_floor_db,
                filename=final_filename,
                status=tx_status,
                transcript=init_txt,
            )
            if tx_status == "queued":
                with open(wav_queue_path + ".json", "w", encoding="utf-8") as mf:
                    json.dump(
                        {
                            "id": tx_id,
                            "channel_id": self.channel_id,
                            "label": self.channel_cfg["label"],
                            "freq_hz": freq_hz,
                            "filename": final_filename,
                        },
                        mf,
                    )
            if self.event_callback:
                self.event_callback(
                    {
                        "type": "recording_created",
                        "transcription": {
                            "id": tx_id,
                            "channel_id": self.channel_id,
                            "label": f"{self.channel_cfg['label']} [Sched]",
                            "freq_hz": freq_hz,
                            "started_at": started_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                            "duration_sec": round(effective_dur, 2),
                            "peak_snr_db": round(peak_snr_db, 2),
                            "noise_floor_db": round(last_noise_floor_db, 2),
                            "filename": final_filename,
                            "status": tx_status,
                            "transcript": init_txt,
                        },
                    }
                )
            log.info(
                "Scheduled recording #%d saved %s (%.1fs, reason=%s)",
                self.schedule_id,
                final_filename,
                effective_dur,
                stop_reason,
            )
        elif raw_wav_path and os.path.exists(raw_wav_path):
            try:
                os.remove(raw_wav_path)
            except OSError:
                pass

        if self.on_finished:
            self.on_finished(self.schedule_id, self.device_id, stop_reason, final_filename, err_msg)


class DSPManager:
    """Coordinates device discovery, passband planning, live TunerThreads, DiscoveryThreads, ScheduledRecorders, and WS telemetry."""

    def __init__(self, db: DBClient, ws_url: str):
        self.db = db
        self.ws_url = ws_url
        self.lock = threading.Lock()
        self.reconcile_lock = threading.Lock()
        self.tuners: Dict[int, TunerThread] = {}
        self.discovery_threads: Dict[int, DiscoveryThread] = {}
        self.scheduled_recorders: Dict[int, ScheduledRecorderThread] = {}
        self.held_channel_id: Optional[int] = None
        self.ws_outbound: Optional[asyncio.Queue] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.clip_writer = AudioClipWriter(db=self.db, event_callback=self.push_ws_event)
        self.clip_writer.start()
        self.running = True
        self._sched_thread = threading.Thread(
            target=self._scheduler_loop, daemon=True, name="ScheduleWatcher"
        )
        self._sched_thread.start()

    def push_ws_event(self, payload: Dict[str, Any]) -> None:
        if self.loop is not None and self.ws_outbound is not None:
            try:
                self.loop.call_soon_threadsafe(self._enqueue_ws_nowait, payload)
            except Exception:
                pass

    def _enqueue_ws_nowait(self, payload: Dict[str, Any]) -> None:
        if self.ws_outbound is None:
            return
        try:
            self.ws_outbound.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    def discover_devices(self, release_active: bool = False) -> List[Dict[str, Any]]:
        """Enumerate SoapySDR hardware safely in a bounded subprocess and sync with SQLite.
        When release_active=True, temporarily stops active non-scheduled tuners first so
        librtlsdr/sdrplay_api never deadlock or drop USB streams during enumeration."""
        seen_keys: List[str] = []
        if SoapySDR is None:
            log.error("SoapySDR not available: %s", _SOAPY_IMPORT_ERR)
            return self.db.get_devices()

        if release_active:
            with self.lock:
                active_sched = bool(self.scheduled_recorders)
                to_pause = list(self.tuners.values()) + list(self.discovery_threads.values())
                self.tuners.clear()
                self.discovery_threads.clear()
            if active_sched:
                log.warning("Skipping live USB re-enumeration while a scheduled recording is active")
                return self.db.get_devices()
            for t in to_pause:
                t.stop()
            for t in to_pause:
                t.join(timeout=4.0)

        enum_script = (
            "import json, SoapySDR; "
            "print(json.dumps([dict(r) for r in SoapySDR.Device.enumerate()]))"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", enum_script],
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or f"exit code {proc.returncode}")
            json_line = next((ln for ln in reversed(proc.stdout.splitlines()) if ln.strip().startswith("[")), "[]")
            found = json.loads(json_line)
        except Exception as exc:
            log.error("SoapySDR.Device.enumerate() failed/timed out: %s", exc)
            return self.db.get_devices()

        for raw in found:
            info = dict(raw)
            driver = (info.get("driver") or "").lower()
            if not driver or driver in ("audio", "null"):
                continue
            # For RSPduo, SoapySDRPlay3 advertises ST, DT, MA, MA8 for the same physical unit;
            # prefer Single Tuner (ST) for wideband 8 MS/s multichannel operation.
            if driver == "sdrplay" and info.get("mode") and info.get("mode") != "ST":
                continue
            serial = str(info.get("serial") or info.get("device_id") or info.get("index") or "0")
            hw_key = f"{driver}:{serial}"
            seen_keys.append(hw_key)

            if driver == "sdrplay":
                default_label = f"RSPduo-UHF ({serial})"
                default_sr = 8_000_000
                default_gain = 40.0
                default_ant = "Tuner 1 50 ohm"
                default_settings = {"mode": info.get("mode") or "ST", "if_mode": "Zero-IF"}
            elif driver == "rtlsdr":
                default_label = f"RTL-VHF ({serial})"
                default_sr = 2_048_000
                default_gain = 38.0
                default_ant = "RX"
                default_settings = {}
            elif driver == "hackrf":
                default_label = f"HackRF ({serial[-6:]})"
                default_sr = 8_000_000
                default_gain = 32.0
                default_ant = "TX/RX"
                default_settings = {}
            else:
                default_label = info.get("label") or f"{driver}-{serial}"
                default_sr = 2_048_000
                default_gain = 30.0
                default_ant = ""
                default_settings = {}

            self.db.upsert_discovered_device(
                driver=driver,
                serial=serial,
                default_label=default_label,
                default_sample_rate=default_sr,
                default_gain=default_gain,
                default_antenna=default_ant,
                default_settings=default_settings,
            )

        self.db.mark_unseen_devices_disconnected(seen_keys)
        devices = self.db.get_devices()
        log.info("Device discovery complete: %d hardware device(s) seen, %d total in DB", len(seen_keys), len(devices))
        return devices

    def stop_all_tuners(self) -> None:
        with self.lock:
            threads = (
                list(self.tuners.values())
                + list(self.discovery_threads.values())
                + list(self.scheduled_recorders.values())
            )
            self.tuners.clear()
            self.discovery_threads.clear()
            self.scheduled_recorders.clear()
        for t in threads:
            t.stop()
        for t in threads:
            t.join(timeout=4.0)

    def stop_device(self, device_id: int) -> None:
        with self.lock:
            t = self.tuners.pop(device_id, None)
            dt = self.discovery_threads.pop(device_id, None)
            st = self.scheduled_recorders.pop(device_id, None)
        for worker in (t, dt, st):
            if worker is not None:
                worker.stop()
                worker.join(timeout=4.0)
        self.db.update_device_status(device_id, "stopped", None, None, None)

    def _scheduler_loop(self) -> None:
        while self.running:
            try:
                self.check_due_schedules()
            except Exception as exc:
                log.error("Scheduler tick error: %s", exc)
            time.sleep(1.0)

    def check_due_schedules(self) -> None:
        due_list = self.db.get_due_schedules()
        if not due_list:
            return
        for sched in due_list:
            dev_id = int(sched["device_id"])
            sched_id = int(sched["id"])
            with self.lock:
                if dev_id in self.scheduled_recorders and self.scheduled_recorders[dev_id].is_alive():
                    continue
            self._launch_scheduled_recording(sched)

    def _launch_scheduled_recording(self, sched: Dict[str, Any]) -> None:
        sched_id = int(sched["id"])
        dev_id = int(sched["device_id"])
        ch_id = int(sched["channel_id"])

        with self.reconcile_lock:
            with self.lock:
                if dev_id in self.scheduled_recorders and self.scheduled_recorders[dev_id].is_alive():
                    return
                # Preempt any existing TunerThread or DiscoveryThread on this device
                existing_t = self.tuners.pop(dev_id, None)
                existing_d = self.discovery_threads.pop(dev_id, None)

            for w in (existing_t, existing_d):
                if w is not None:
                    w.stop()
                    w.join(timeout=5.0)

            dev_cfg = self.db.get_device_by_id(dev_id)
            ch_cfg = self.db.get_channel_by_id(ch_id)
            if not dev_cfg or not ch_cfg:
                self.db.update_schedule(sched_id, status="error", last_error="Device or preset channel missing")
                self.push_ws_event({"type": "schedule_updated", "schedule_id": sched_id})
                return

            settings = self.db.get_settings()
            self.db.update_schedule(sched_id, status="active", last_run_at=utc_now_iso(), last_error=None)
            rec = ScheduledRecorderThread(
                schedule=sched,
                device_cfg=dev_cfg,
                channel_cfg=ch_cfg,
                db=self.db,
                settings=settings,
                event_callback=self.push_ws_event,
                on_finished=self._on_schedule_finished,
            )
            with self.lock:
                self.scheduled_recorders[dev_id] = rec
            rec.start()
            self.push_ws_event({"type": "schedule_updated", "schedule_id": sched_id, "event": "started"})

    def _on_schedule_finished(
        self,
        schedule_id: int,
        device_id: int,
        stop_reason: str,
        filename: Optional[str],
        error_msg: Optional[str],
    ) -> None:
        with self.lock:
            cur = self.scheduled_recorders.get(device_id)
            if cur is not None and cur.schedule_id == schedule_id:
                self.scheduled_recorders.pop(device_id, None)

        sched = self.db.get_schedule(schedule_id)
        if sched:
            rec_mode = (sched.get("recurrence") or "once").lower()
            if stop_reason == "error":
                self.db.update_schedule(schedule_id, status="error", last_filename=filename, last_error=error_msg)
            elif rec_mode in ("daily", "weekly"):
                try:
                    base_dt = datetime.fromisoformat(sched["start_at"].replace("Z", "+00:00"))
                except Exception:
                    base_dt = datetime.now(timezone.utc)
                delta = timedelta(days=1 if rec_mode == "daily" else 7)
                now_utc = datetime.now(timezone.utc)
                next_dt = base_dt + delta
                while next_dt <= now_utc:
                    next_dt += delta
                next_iso = next_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                self.db.update_schedule(
                    schedule_id,
                    status="scheduled",
                    start_at=next_iso,
                    last_filename=filename,
                    last_error=None,
                )
            else:
                final_st = "cancelled" if stop_reason == "cancelled" else "completed"
                self.db.update_schedule(
                    schedule_id,
                    status=final_st,
                    last_filename=filename,
                    last_error=None,
                )

        # Immediately release device back to its standard operation!
        log.info("Scheduled recording #%d finished (%s); returning device %d to standard operation", schedule_id, stop_reason, device_id)
        try:
            self.reload_plan()
        except Exception as exc:
            log.error("Failed restoring device %d after scheduled recording: %s", device_id, exc)
        self.push_ws_event({"type": "schedule_updated", "schedule_id": schedule_id, "event": stop_reason})

    def stop_schedule(self, schedule_id: int) -> bool:
        target = None
        with self.lock:
            for rec in self.scheduled_recorders.values():
                if rec.schedule_id == schedule_id:
                    target = rec
                    break
        if target is not None:
            target.stop()
            return True
        return False

    def reload_discovery_configs(self) -> None:
        with self.lock:
            dts = list(self.discovery_threads.values())
        for dt in dts:
            dt.reload_config(reset_traces=False)

    def _on_calibration_done(
        self,
        channel_id: int,
        label: str,
        open_db: float,
        close_db: float,
        jitter_peak: float,
        sample_count: int,
    ) -> None:
        self.db.update_channel_squelch(channel_id, open_db, close_db)
        self.push_ws_event(
            {
                "type": "calibration_complete",
                "channel_id": channel_id,
                "label": label,
                "squelch_open_db": open_db,
                "squelch_close_db": close_db,
                "jitter_peak_db": round(jitter_peak, 1),
                "sample_count": sample_count,
            }
        )

    def start_calibration(
        self,
        channel_id: Optional[int] = None,
        idle_only: bool = False,
        duration_sec: float = 60.0,
    ) -> int:
        with self.lock:
            threads = list(self.tuners.values())
        total = 0
        for t in threads:
            total += t.start_calibration(
                channel_id=channel_id, idle_only=idle_only, duration_sec=duration_sec
            )
        log.info(
            "Started %.0fs calibration on %d channel(s) (channel_id=%s, idle_only=%s)",
            duration_sec,
            total,
            channel_id,
            idle_only,
        )
        return total

    def reload_plan(self) -> Dict[str, Any]:
        """Recompute multi-tuner passband plans from SQLite and reconcile running TunerThreads."""
        with self.reconcile_lock:
            return self._reload_plan_locked()

    @staticmethod
    def _plan_topology_sig(plan: TunerPlan, settings: Dict[str, str]) -> str:
        d = plan.device
        ds_hw = dict(d.get("device_settings") or {})
        ds_hw.pop("window_dwell_ms", None)  # Hot-patched in-place without reopening SDR
        sig = {
            "sr": int(d.get("sample_rate") or 0),
            "gain": float(d.get("gain") or 0),
            "agc": int(d.get("agc") or 0),
            "antenna": str(d.get("antenna") or ""),
            "ds": ds_hw,
            "mode": plan.mode,
            "pre": str(settings.get("pre_trigger_ms", "500")),
            "min_tx": str(settings.get("min_transmission_ms", "450")),
            "max_tx": str(settings.get("max_transmission_sec", "180")),
            "windows": [
                {
                    "center": w.center_hz,
                    "chs": [
                        (int(c["id"]), int(c["freq_hz"]), str(c.get("modulation") or "nfm"), int(c.get("bandwidth_hz") or 12500))
                        for c in w.channels
                    ],
                }
                for w in plan.windows
            ],
        }
        return json.dumps(sig, sort_keys=True)

    def _reload_plan_locked(self) -> Dict[str, Any]:
        settings = self.db.get_settings()
        devices = self.db.get_devices()
        channels = self.db.get_channels(enabled_only=True)
        ch_by_id = {int(c["id"]): c for c in channels}

        # Exclude any device currently preempted by an active ScheduledRecorderThread!
        with self.lock:
            preempted_ids = {
                did for did, st in self.scheduled_recorders.items() if st.is_alive()
            }

        available_devices = [d for d in devices if d["id"] not in preempted_ids]
        default_ratio = float(settings.get("usable_passband_ratio", 0.82))
        sdrplay_ratio = float(settings.get("sdrplay_passband_ratio", 0.92))
        plans, unassigned = build_tuner_plans(
            devices=available_devices,
            channels=channels,
            default_ratio=default_ratio,
            sdrplay_ratio=sdrplay_ratio,
        )

        desired_by_id = {p.device["id"]: p for p in plans}
        desired_sigs = {did: self._plan_topology_sig(p, settings) for did, p in desired_by_id.items()}
        desired_disc_by_id = {
            d["id"]: d
            for d in available_devices
            if int(d.get("enabled") or 0) == 1 and (d.get("role") or "").lower() == "discovery"
        }
        desired_disc_sigs = {
            did: json.dumps(
                {
                    "sr": int(d.get("sample_rate") or 0),
                    "gain": float(d.get("gain") or 0),
                    "agc": int(d.get("agc") or 0),
                    "antenna": str(d.get("antenna") or ""),
                    "ds": d.get("device_settings") or {},
                },
                sort_keys=True,
            )
            for did, d in desired_disc_by_id.items()
        }

        to_stop: List[threading.Thread] = []
        keep_ids = set()
        keep_disc_ids = set()

        with self.lock:
            for did in list(self.tuners.keys()):
                t = self.tuners[did]
                if (
                    did in desired_by_id
                    and t.is_alive()
                    and t.status == "running"
                    and getattr(t, "_topology_sig", None) == desired_sigs[did]
                ):
                    global_off = float(settings.get("squelch_global_offset_db", 0.0))
                    t.hot_update_channels(ch_by_id, global_offset_db=global_off)
                    t.update_dwell(desired_by_id[did].device, settings)
                    keep_ids.add(did)
                else:
                    to_stop.append(self.tuners.pop(did))

            for did in list(self.discovery_threads.keys()):
                dt = self.discovery_threads[did]
                if (
                    did in desired_disc_by_id
                    and dt.is_alive()
                    and dt.status == "running"
                    and getattr(dt, "_hw_sig", None) == desired_disc_sigs[did]
                ):
                    dt.reload_config(reset_traces=False)
                    keep_disc_ids.add(did)
                else:
                    to_stop.append(self.discovery_threads.pop(did))

        for t in to_stop:
            t.stop()
        for t in to_stop:
            t.join(timeout=5.0)

        # Mark disabled / standby devices as stopped (skip devices currently owned by a scheduled recording!)
        for d in devices:
            if (
                d["id"] not in desired_by_id
                and d["id"] not in desired_disc_by_id
                and d["id"] not in preempted_ids
                and d.get("status") != "disconnected"
            ):
                self.db.update_device_status(d["id"], "stopped", None, None, None)

        # Launch new TunerThreads only for added or topology-changed plans
        with self.lock:
            for did, plan in desired_by_id.items():
                if did in keep_ids:
                    continue
                if not plan.windows:
                    self.db.update_device_status(did, "stopped", None, plan.to_dict(), None)
                    continue
                t = TunerThread(
                    plan=plan,
                    db=self.db,
                    clip_writer=self.clip_writer,
                    settings=settings,
                    on_calibration_done=self._on_calibration_done,
                    event_callback=self.push_ws_event,
                )
                t._topology_sig = desired_sigs[did]
                self.tuners[did] = t
                t.start()

            for did, dev_cfg in desired_disc_by_id.items():
                if did in keep_disc_ids:
                    continue
                dt = DiscoveryThread(device_cfg=dev_cfg, db=self.db, event_callback=self.push_ws_event)
                dt._hw_sig = desired_disc_sigs[did]
                self.discovery_threads[did] = dt
                dt.start()

            # Preserve active channel hold across hot-patches / reloads (or release if channel disabled/removed)
            if self.held_channel_id is not None:
                reapplied = None
                for t in self.tuners.values():
                    res = t.set_hold(self.held_channel_id)
                    if res:
                        reapplied = res
                        break
                if reapplied is None:
                    self.held_channel_id = None
                    self.push_ws_event({"type": "channel_hold_status", "active": False, "channel_id": None})
                else:
                    self.push_ws_event({"type": "channel_hold_status", **reapplied})

        summary = {
            "plans": [p.to_dict() for p in plans],
            "discovery_devices": list(desired_disc_by_id.keys()),
            "unassigned_count": len(unassigned),
        }
        log.info(
            "Reloaded DSP plan: %d active tuner(s) (%d hot-patched), %d discovery tuner(s), %d unassigned ch",
            len(plans),
            len(keep_ids),
            len(desired_disc_by_id),
            len(unassigned),
        )
        return summary

    def set_channel_hold(self, channel_id: Optional[int]) -> Dict[str, Any]:
        """Lock the tuner assigned to channel_id onto its window & stream squelched live audio (or release if None)."""
        with self.lock:
            tuners = list(self.tuners.values())
        for t in tuners:
            t.set_hold(None)
        if channel_id is None:
            self.held_channel_id = None
            status = {"type": "channel_hold_status", "active": False, "channel_id": None}
            self.push_ws_event(status)
            log.info("Channel HOLD released — resumed normal scanning")
            return status
        target_id = int(channel_id)
        for t in tuners:
            res = t.set_hold(target_id)
            if res is not None:
                self.held_channel_id = target_id
                status = {"type": "channel_hold_status", **res}
                self.push_ws_event(status)
                return status
        self.held_channel_id = None
        status = {
            "type": "channel_hold_status",
            "active": False,
            "channel_id": None,
            "error": f"Channel {target_id} is not assigned to an active tuner",
        }
        self.push_ws_event(status)
        log.warning("Channel HOLD requested for ch %d, but no active tuner owns it", target_id)
        return status

    def build_telemetry_payload(self) -> Dict[str, Any]:
        dev_list = []
        ch_list = []
        with self.lock:
            threads = (
                list(self.tuners.values())
                + list(self.discovery_threads.values())
                + list(self.scheduled_recorders.values())
            )
        for t in threads:
            d_info, chs = t.get_snapshot()
            dev_list.append(d_info)
            ch_list.extend(chs)
        return {
            "type": "telemetry",
            "timestamp": utc_now_iso(),
            "devices": dev_list,
            "channels": ch_list,
        }

    async def handle_ws_command(self, msg: Dict[str, Any]) -> None:
        cmd = msg.get("cmd") or msg.get("type")
        log.info("Received control command: %s", cmd)
        if cmd == "discover_devices":
            devices = await asyncio.to_thread(self.discover_devices, True)
            self.push_ws_event({"type": "devices_discovered", "devices": devices})
            plan = await asyncio.to_thread(self.reload_plan)
            self.push_ws_event({"type": "plan_updated", "plan": plan})
        elif cmd == "update_discovery":
            await asyncio.to_thread(self.reload_discovery_configs)
        elif cmd == "discovery_listen":
            freq_hz = msg.get("freq_hz")
            mod = str(msg.get("modulation") or "nfm").lower()
            bw = int(msg.get("bandwidth_hz") or 12500)
            dev_id = msg.get("device_id")
            if freq_hz:
                def _start_listen():
                    with self.lock:
                        dt = (
                            self.discovery_threads.get(int(dev_id))
                            if dev_id is not None and int(dev_id) in self.discovery_threads
                            else next(iter(self.discovery_threads.values()), None)
                        )
                    if dt is not None:
                        dt.start_listen(int(freq_hz), mod, bw)
                    else:
                        log.warning("discovery_listen requested but no DiscoveryThread active")
                await asyncio.to_thread(_start_listen)
        elif cmd == "discovery_listen_stop":
            def _stop_listen():
                with self.lock:
                    dts = list(self.discovery_threads.values())
                for dt in dts:
                    dt.stop_listen()
            await asyncio.to_thread(_stop_listen)
        elif cmd == "discovery_browse":
            dev_id = msg.get("device_id")
            center_hz = msg.get("center_hz")
            vfo_hz = msg.get("vfo_hz")
            mod = msg.get("modulation")
            bw = msg.get("bandwidth_hz")
            audio_en = msg.get("audio_enabled")
            def _do_browse():
                with self.lock:
                    dt = (
                        self.discovery_threads.get(int(dev_id))
                        if dev_id is not None and int(dev_id) in self.discovery_threads
                        else next(iter(self.discovery_threads.values()), None)
                    )
                if dt is not None:
                    dt.start_or_update_browse(
                        center_hz=int(center_hz) if center_hz is not None else None,
                        vfo_hz=int(vfo_hz) if vfo_hz is not None else None,
                        modulation=str(mod).lower() if mod is not None else None,
                        bandwidth_hz=int(bw) if bw is not None else None,
                        audio_enabled=bool(audio_en) if audio_en is not None else None,
                    )
                else:
                    log.warning("discovery_browse requested but no DiscoveryThread active")
            await asyncio.to_thread(_do_browse)
        elif cmd == "discovery_browse_stop":
            def _stop_browse():
                with self.lock:
                    dts = list(self.discovery_threads.values())
                for dt in dts:
                    dt.stop_browse()
            await asyncio.to_thread(_stop_browse)
        elif cmd in ("reload_plan", "update_channels", "update_settings", "start_device", "toggle_device"):
            plan = await asyncio.to_thread(self.reload_plan)
            self.push_ws_event({"type": "plan_updated", "plan": plan})
            await asyncio.to_thread(self.reload_discovery_configs)
        elif cmd == "channel_hold":
            ch_id = msg.get("channel_id")
            if ch_id is not None:
                await asyncio.to_thread(self.set_channel_hold, int(ch_id))
        elif cmd == "channel_hold_stop":
            await asyncio.to_thread(self.set_channel_hold, None)
        elif cmd == "calibrate_channel":
            ch_id = msg.get("channel_id")
            dur = float(msg.get("duration_sec") or 60.0)
            if ch_id is not None:
                await asyncio.to_thread(self.start_calibration, int(ch_id), False, dur)
        elif cmd == "calibrate_all_idle":
            dur = float(msg.get("duration_sec") or 60.0)
            await asyncio.to_thread(self.start_calibration, None, True, dur)
        elif cmd == "check_schedules":
            await asyncio.to_thread(self.check_due_schedules)
        elif cmd == "stop_schedule":
            sid = msg.get("schedule_id")
            if sid is not None:
                await asyncio.to_thread(self.stop_schedule, int(sid))
        elif cmd == "stop_device":
            did = msg.get("device_id")
            if did is not None:
                await asyncio.to_thread(self.stop_device, int(did))
                self.push_ws_event({"type": "device_stopped", "device_id": int(did)})

    async def ws_loop(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.ws_outbound = asyncio.Queue(maxsize=256)

        while self.running:
            if websockets is None:
                await asyncio.sleep(2.0)
                continue
            try:
                log.info("Connecting to Node.js control plane WebSocket: %s", self.ws_url)
                async with websockets.connect(self.ws_url, ping_interval=20, ping_timeout=20) as ws:
                    log.info("Connected to WebSocket control hub")
                    await ws.send(json.dumps({"type": "worker_hello", "worker": "dsp", "timestamp": utc_now_iso()}))

                    async def sender():
                        last_telem = 0.0
                        while self.running:
                            now = time.monotonic()
                            if now - last_telem >= 0.2:  # ~5 Hz live telemetry
                                payload = self.build_telemetry_payload()
                                await ws.send(json.dumps(payload))
                                last_telem = now
                            try:
                                evt = await asyncio.wait_for(self.ws_outbound.get(), timeout=0.03)
                                if isinstance(evt, (bytes, bytearray)):
                                    await ws.send(evt)
                                else:
                                    await ws.send(json.dumps(evt))
                            except asyncio.TimeoutError:
                                pass

                    async def receiver():
                        async for raw in ws:
                            try:
                                msg = json.loads(raw)
                                await self.handle_ws_command(msg)
                            except Exception as exc:
                                log.error("Error handling WS message: %s", exc)

                    async def watchdog():
                        while self.running:
                            await asyncio.sleep(6.0)
                            stalled_devs = []
                            with self.lock:
                                for did, t in self.tuners.items():
                                    if not t.is_alive() and t.last_error and "stalled" in t.last_error.lower():
                                        stalled_devs.append((did, t.device_cfg.get("driver"), t.device_cfg.get("serial")))
                            if stalled_devs:
                                log.warning("Auto-recovering stalled tuner(s): %s", [x[0] for x in stalled_devs])
                                for did, drv, ser in stalled_devs:
                                    if (drv or "").lower() == "rtlsdr" and ser:
                                        await asyncio.to_thread(_usb_reset_by_serial, str(ser))
                                plan = await asyncio.to_thread(self.reload_plan)
                                self.push_ws_event({"type": "plan_updated", "plan": plan})

                    send_task = asyncio.create_task(sender())
                    recv_task = asyncio.create_task(receiver())
                    wd_task = asyncio.create_task(watchdog())
                    done, pending = await asyncio.wait(
                        {send_task, recv_task, wd_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    for p in pending:
                        p.cancel()
            except Exception as exc:
                log.warning("WebSocket disconnected (%s); reconnecting in 2s...", exc)
                await asyncio.sleep(2.0)

    def shutdown(self) -> None:
        self.running = False
        self.stop_all_tuners()
        self.clip_writer.stop()
        self.clip_writer.join(timeout=5.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="CivicMesh Multi-Tuner SoapySDR DSP Worker")
    parser.add_argument("--ws-url", default=os.environ.get("CIVICMESH_WS_URL", "ws://127.0.0.1:3000/ws?role=dsp"))
    parser.add_argument("--discover-only", action="store_true", help="Enumerate SoapySDR devices and exit")
    args = parser.parse_args()

    db = DBClient()
    db.reset_stale_active_schedules()
    mgr = DSPManager(db=db, ws_url=args.ws_url)

    devices = mgr.discover_devices()
    if args.discover_only:
        print(json.dumps(devices, indent=2))
        mgr.shutdown()
        return

    mgr.reload_plan()

    def _handle_sig(signum, frame):
        log.info("Received signal %d; shutting down DSP worker...", signum)
        mgr.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    try:
        asyncio.run(mgr.ws_loop())
    except KeyboardInterrupt:
        pass
    finally:
        mgr.shutdown()


if __name__ == "__main__":
    main()
