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
import gc
import json
import logging
import math
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import soundfile as sf
from scipy import fft as sp_fft
from scipy import signal as sp_signal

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


def sanitize_label(label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (label or "CH").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "CH"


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
    ):
        self.channel = dict(channel)
        self.channel_id = int(channel["id"])
        self.freq_hz = int(channel["freq_hz"])
        self.label = str(channel["label"])
        self.modulation = (channel.get("modulation") or "nfm").lower()
        self.bandwidth_hz = int(channel.get("bandwidth_hz") or 12500)
        self.squelch_open_db = float(channel.get("squelch_open_db") or 10.0)
        self.squelch_close_db = float(channel.get("squelch_close_db") or 6.0)
        self.hangtime_ms = int(channel.get("hangtime_ms") or 1200)
        self.cw_filter = int(channel.get("cw_filter") if channel.get("cw_filter") is not None else 1)
        self.device_id = device_id

        self.fs_ch = float(fs_ch)
        self.pre_trigger_ms = max(0, int(pre_trigger_ms))
        self.min_tx_sec = max(0.15, float(min_tx_ms) / 1000.0)
        self.max_tx_sec = max(5.0, float(max_tx_sec))

        # Fast resampling plan from fs_ch -> 16000 Hz (audio is already 300-3400 Hz bandlimited)
        self.exact_2x = abs(self.fs_ch - (2.0 * AUDIO_RATE)) < 1.0
        self.exact_1x = abs(self.fs_ch - AUDIO_RATE) < 1.0

        # NFM demodulator state
        self.prev_iq = np.complex64(1.0 + 0.0j)
        max_dev = 2500.0 if self.bandwidth_hz <= 15000 else 5000.0
        self.fm_gain = float(self.fs_ch / (2.0 * np.pi * max_dev))

        # 75 us de-emphasis IIR filter
        tau = 75e-6
        alpha = float(1.0 / (1.0 + self.fs_ch * tau))
        self.deemph_b = np.array([alpha], dtype=np.float64)
        self.deemph_a = np.array([1.0, -(1.0 - alpha)], dtype=np.float64)
        self.deemph_zi = np.zeros(1, dtype=np.float64)

        # AM DC blocker
        self.am_dc = 0.0

        # 300-3400 Hz voice bandpass SOS filter
        nyq = self.fs_ch * 0.5
        hi_cut = min(3400.0, nyq * 0.9)
        lo_cut = min(300.0, hi_cut * 0.5)
        self.bp_sos = sp_signal.butter(
            4, [lo_cut, hi_cut], btype="bandpass", fs=self.fs_ch, output="sos"
        )
        self.bp_zi = np.zeros((self.bp_sos.shape[0], 2), dtype=np.float64)

        # Rolling 25th-percentile noise floor estimator (~25-30s history)
        self.noise_history: deque = deque(maxlen=400)
        self.noise_floor_db: float = -100.0
        self.rssi_db: float = -100.0
        self.snr_db: float = 0.0
        self.warmup_blocks: int = 0

        # Pre-trigger circular RAM buffer storing decimated baseband IQ (demodulated on squelch open!)
        # Avoids running atan2/IIR/SOS/resample 24/7 on silent channels while preserving exact 500 ms pre-trigger audio.
        self.pre_trigger_iq_samples = int(round(self.fs_ch * self.pre_trigger_ms / 1000.0))
        self.pre_iq_ring = np.zeros(max(1, self.pre_trigger_iq_samples), dtype=np.complex64)
        self.pre_iq_pos = 0
        self.pre_iq_filled = 0

        # Squelch / recording state
        self.squelch_open = False
        self.recording_chunks: List[np.ndarray] = []
        self.recorded_samples = 0
        self.hang_elapsed_ms = 0.0
        self.tx_started_utc: Optional[datetime] = None
        self.tx_peak_snr_db: float = 0.0
        self.tx_noise_floor_db: float = -100.0

    def update_params(self, channel: Dict[str, Any]) -> None:
        self.label = str(channel["label"])
        self.squelch_open_db = float(channel.get("squelch_open_db") or 10.0)
        self.squelch_close_db = float(channel.get("squelch_close_db") or 6.0)
        self.hangtime_ms = int(channel.get("hangtime_ms") or 1200)
        self.cw_filter = int(channel.get("cw_filter") if channel.get("cw_filter") is not None else 1)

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
        self.am_dc = 0.0

    def _demodulate(self, iq: np.ndarray) -> np.ndarray:
        if iq.size == 0:
            return np.empty(0, dtype=np.float32)

        if self.modulation == "am":
            env = np.abs(iq).astype(np.float64)
            mean_val = float(np.mean(env))
            self.am_dc = 0.9 * self.am_dc + 0.1 * mean_val
            raw = (env - self.am_dc) / (self.am_dc + 1e-4)
        else:
            # Vectorized NFM quadrature discriminator (atan2 phase difference)
            prev_arr = np.empty_like(iq)
            prev_arr[0] = self.prev_iq
            prev_arr[1:] = iq[:-1]
            self.prev_iq = iq[-1]
            prod = iq * np.conj(prev_arr)
            dphi = np.angle(prod).astype(np.float64)
            raw_fm = dphi * self.fm_gain
            # 75 us de-emphasis
            raw, self.deemph_zi = sp_signal.lfilter(
                self.deemph_b, self.deemph_a, raw_fm, zi=self.deemph_zi
            )

        # 300-3400 Hz voice bandpass
        voice, self.bp_zi = sp_signal.sosfilt(self.bp_sos, raw, zi=self.bp_zi)

        # Resample to 16 kHz mono float32 (already 300-3400 Hz bandlimited, well below 8 kHz Nyquist)
        if self.exact_1x:
            audio_16k = voice.astype(np.float32)
        elif self.exact_2x:
            audio_16k = voice[::2].astype(np.float32)
        else:
            n_in = len(voice)
            target_n = max(1, int(round(n_in * AUDIO_RATE / self.fs_ch)))
            x_new = np.linspace(0.0, n_in - 1.0, target_n, dtype=np.float64)
            idx0 = x_new.astype(np.intp)
            idx1 = np.minimum(idx0 + 1, n_in - 1)
            frac = x_new - idx0
            audio_16k = (voice[idx0] * (1.0 - frac) + voice[idx1] * frac).astype(np.float32)

        # Soft limiter so loud transmissions don't clip harshly
        np.clip(audio_16k, -1.5, 1.5, out=audio_16k)
        return np.tanh(audio_16k * 0.85).astype(np.float32)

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

        # Wait brief warmup (~5 blocks) so initial noise floor settles before opening
        if self.warmup_blocks < 5:
            self._push_pre_iq(iq)
            return None

        completed_clip: Optional[Dict[str, Any]] = None

        if not self.squelch_open:
            if self.snr_db >= self.squelch_open_db:
                # Open squelch and demodulate 500 ms pre-trigger IQ buffer + current IQ seamlessly!
                self.squelch_open = True
                self.hang_elapsed_ms = 0.0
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
                self.recording_chunks = [audio_16k]
                self.recorded_samples = audio_16k.size
            else:
                self._push_pre_iq(iq)
        else:
            audio_16k = self._demodulate(iq)
            self._push_pre_iq(iq)
            self.recording_chunks.append(audio_16k)
            self.recorded_samples += audio_16k.size
            if self.snr_db > self.tx_peak_snr_db:
                self.tx_peak_snr_db = self.snr_db

            if self.snr_db >= self.squelch_close_db:
                self.hang_elapsed_ms = 0.0
            else:
                self.hang_elapsed_ms += block_ms

            dur_sec = self.recorded_samples / AUDIO_RATE
            if self.hang_elapsed_ms >= self.hangtime_ms or dur_sec >= self.max_tx_sec:
                completed_clip = self._finalize_clip()

        return completed_clip

    def flush_active_clip(self) -> Optional[Dict[str, Any]]:
        if self.squelch_open and self.recorded_samples > 0:
            return self._finalize_clip()
        return None

    def _finalize_clip(self) -> Optional[Dict[str, Any]]:
        self.squelch_open = False
        if not self.recording_chunks:
            return None

        full_audio = np.concatenate(self.recording_chunks)
        self.recording_chunks = []
        self.recorded_samples = 0

        # Trim excessive silent hang tail while keeping 250 ms natural release
        excess_hang_ms = max(0.0, self.hang_elapsed_ms - 250.0)
        trim_samples = int(round(AUDIO_RATE * excess_hang_ms / 1000.0))
        if trim_samples > 0 and full_audio.size > trim_samples + int(AUDIO_RATE * 0.25):
            full_audio = full_audio[:-trim_samples]

        duration_sec = full_audio.size / AUDIO_RATE
        if duration_sec < self.min_tx_sec:
            return None

        # Normalize peak gently to -1 dBFS if signal is weak
        peak = float(np.max(np.abs(full_audio)) + 1e-9)
        if peak > 0.02:
            gain = min(4.0, 0.88 / peak)
            full_audio = np.clip(full_audio * gain, -0.98, 0.98).astype(np.float32)

        is_cw = False
        cw_metrics: Dict[str, float] = {}
        if self.cw_filter:
            is_cw, cw_metrics = detect_cw_burst(full_audio, AUDIO_RATE)

        started_dt = self.tx_started_utc or datetime.now(timezone.utc)
        return {
            "channel_id": self.channel_id,
            "label": self.label,
            "freq_hz": self.freq_hz,
            "started_dt": started_dt,
            "duration_sec": duration_sec,
            "peak_snr_db": self.tx_peak_snr_db,
            "noise_floor_db": self.tx_noise_floor_db,
            "audio_16k": full_audio,
            "is_cw": is_cw,
            "cw_metrics": cw_metrics,
        }

    def telemetry_dict(self) -> Dict[str, Any]:
        return {
            "channel_id": self.channel_id,
            "label": self.label,
            "freq_hz": self.freq_hz,
            "device_id": self.device_id,
            "rssi_db": round(self.rssi_db, 1),
            "noise_floor_db": round(self.noise_floor_db, 1),
            "snr_db": round(self.snr_db, 1),
            "squelch_open_db": self.squelch_open_db,
            "squelch_close_db": self.squelch_close_db,
            "squelch_open": self.squelch_open,
            "recording": self.squelch_open,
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
    ):
        self.sample_rate = int(sample_rate)
        self.center_hz = int(center_hz)
        # K_out=32, hop_out=24 (25% overlap, 8 discard samples) allows a 9-tap zero-aliasing
        # time-limited FIR kernel with <0.5 Hz carrier phase error and 33% fewer wideband FFTs.
        self.k_out = 32
        self.hop_out = (3 * self.k_out) // 4  # 24 valid samples per frame

        # Pick power-of-2 N_fft so channel baseband rate fs_ch >= 24 kHz
        n_fft = 1024
        while n_fft < 16384 and (self.sample_rate * self.k_out) / (n_fft * 2) >= 24_000:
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
            bw = float(ch.get("bandwidth_hz") or 12500)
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
        started_dt: datetime = clip["started_dt"]
        local_dt = started_dt.astimezone()
        safe_label = sanitize_label(clip["label"])
        freq_hz = int(clip["freq_hz"])
        base_name = f"{safe_label}_{local_dt.strftime('%Y%m%d_%H%M%S')}_{freq_hz}"
        mp3_name = f"{base_name}.mp3"
        mp3_path = os.path.join(RECORDINGS_DIR, mp3_name)
        wav_tmp_path = os.path.join(QUEUE_DIR, f".{base_name}.tmp.wav")
        wav_queue_path = os.path.join(QUEUE_DIR, f"{base_name}.wav")

        audio_16k: np.ndarray = clip["audio_16k"]
        sf.write(wav_tmp_path, audio_16k, AUDIO_RATE, subtype="PCM_16")

        # Encode MP3 via ffmpeg (fallback to keeping WAV if ffmpeg unavailable)
        final_filename = mp3_name
        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    wav_tmp_path,
                    "-ac",
                    "1",
                    "-ar",
                    str(AUDIO_RATE),
                    "-b:a",
                    bitrate,
                    mp3_path,
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0 or not os.path.exists(mp3_path):
                log.warning("ffmpeg MP3 encode failed (%s); falling back to WAV", proc.stderr.decode("utf-8", "ignore"))
                fallback_wav = f"{base_name}.wav"
                os.replace(wav_tmp_path, os.path.join(RECORDINGS_DIR, fallback_wav))
                final_filename = fallback_wav
                if not clip["is_cw"]:
                    sf.write(wav_queue_path, audio_16k, AUDIO_RATE, subtype="PCM_16")
            else:
                if clip["is_cw"]:
                    os.remove(wav_tmp_path)
                else:
                    # Atomically publish WAV to data/queue/ for stt_worker.py
                    os.replace(wav_tmp_path, wav_queue_path)
        except Exception as exc:
            log.warning("MP3 encoding error: %s", exc)
            if os.path.exists(wav_tmp_path):
                fallback_wav = f"{base_name}.wav"
                os.replace(wav_tmp_path, os.path.join(RECORDINGS_DIR, fallback_wav))
                final_filename = fallback_wav

        status = "filtered_cw" if clip["is_cw"] else "queued"
        tx_id = self.db.insert_transcription(
            channel_id=clip["channel_id"],
            label=clip["label"],
            freq_hz=freq_hz,
            started_at=started_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            duration_sec=clip["duration_sec"],
            peak_snr_db=clip["peak_snr_db"],
            noise_floor_db=clip["noise_floor_db"],
            filename=final_filename,
            status=status,
            transcript="[CW/Morse ID Filtered]" if clip["is_cw"] else "",
        )

        # Write tiny sidecar JSON alongside queue WAV so stt_worker knows exact tx_id immediately
        if not clip["is_cw"] and os.path.exists(wav_queue_path):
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
            "Saved %s (%.2fs, SNR %.1f dB, status=%s%s)",
            final_filename,
            clip["duration_sec"],
            clip["peak_snr_db"],
            status,
            f", cw={clip['cw_metrics']}" if clip["is_cw"] else "",
        )

        if self.event_callback:
            self.event_callback(
                {
                    "type": "recording_created",
                    "transcription": {
                        "id": tx_id,
                        "channel_id": clip["channel_id"],
                        "label": clip["label"],
                        "freq_hz": freq_hz,
                        "started_at": started_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                        "duration_sec": round(clip["duration_sec"], 2),
                        "peak_snr_db": round(clip["peak_snr_db"], 2),
                        "noise_floor_db": round(clip["noise_floor_db"], 2),
                        "filename": final_filename,
                        "status": status,
                        "transcript": "[CW/Morse ID Filtered]" if clip["is_cw"] else "",
                    },
                }
            )


class TunerThread(threading.Thread):
    """Owns one physical SoapySDR handle, runs FFTChannelizer, and releases cleanly on stop."""

    def __init__(
        self,
        plan: TunerPlan,
        db: DBClient,
        clip_writer: AudioClipWriter,
        settings: Dict[str, str],
    ):
        super().__init__(daemon=True, name=f"Tuner-{plan.device['id']}")
        self.plan = plan
        self.device_cfg = dict(plan.device)
        self.device_id = int(self.device_cfg["id"])
        self.db = db
        self.clip_writer = clip_writer
        self.settings = dict(settings)
        self.stop_event = threading.Event()
        self.telemetry_lock = threading.Lock()
        self.latest_channels_telemetry: List[Dict[str, Any]] = []
        self.status = "starting"
        self.last_error: Optional[str] = None
        self.overflow_count = 0
        self.current_center_hz: Optional[int] = None
        self.current_window_idx = 0
        self.channelizers: List[FFTChannelizer] = []

    def stop(self) -> None:
        self.stop_event.set()

    def hot_update_channels(self, channels_by_id: Dict[int, Dict[str, Any]]) -> int:
        """Apply squelch/hangtime/CW/label edits live without reopening the SDR."""
        updated = 0
        for chz in list(self.channelizers):
            for ch_id, pipe in chz.pipelines.items():
                ch = channels_by_id.get(ch_id)
                if ch is not None:
                    pipe.update_params(ch)
                    updated += 1
        return updated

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
                "overflows": self.overflow_count,
                "last_error": self.last_error,
            }
            chs = list(self.latest_channels_telemetry)
            return dev_info, chs

    def _open_sdr(self):
        if SoapySDR is None:
            raise RuntimeError(f"SoapySDR Python bindings unavailable: {_SOAPY_IMPORT_ERR}")

        args: Dict[str, str] = {"driver": str(self.device_cfg["driver"])}
        serial = str(self.device_cfg.get("serial") or "").strip()
        if serial and serial != "default":
            args["serial"] = serial

        ds = self.device_cfg.get("device_settings") or {}
        if isinstance(ds, dict):
            for k in ("device_id", "index", "tuner", "mode"):
                if k in ds and ds[k] not in (None, ""):
                    args[k] = str(ds[k])

        # Pass comma-separated kwargs string (reliable across all SoapySDR SWIG builds)
        args_str = ",".join(f"{k}={v}" for k, v in args.items())
        log.info("Opening SoapySDR device %d with args: %s", self.device_id, args_str)
        sdr = SoapySDR.Device(args_str)
        if isinstance(ds, dict):
            for k in ("if_mode", "rfnotch_ctrl", "dabnotch_ctrl", "rfgain_sel"):
                if k in ds and ds[k] not in (None, ""):
                    try:
                        sdr.writeSetting(k, str(ds[k]))
                    except Exception:
                        pass
        sample_rate = float(self.device_cfg.get("sample_rate") or 2_048_000)
        sdr.setSampleRate(SOAPY_SDR_RX, 0, sample_rate)

        # Driver-appropriate IF bandwidth
        try:
            sdr.setBandwidth(SOAPY_SDR_RX, 0, sample_rate)
        except Exception:
            pass

        antenna = str(self.device_cfg.get("antenna") or "").strip()
        if antenna:
            try:
                sdr.setAntenna(SOAPY_SDR_RX, 0, antenna)
            except Exception as exc:
                log.warning("Device %d setAntenna(%s) ignored: %s", self.device_id, antenna, exc)

        agc = bool(int(self.device_cfg.get("agc") or 0))
        try:
            sdr.setGainMode(SOAPY_SDR_RX, 0, agc)
        except Exception:
            pass

        if not agc and self.device_cfg.get("gain") is not None:
            try:
                sdr.setGain(SOAPY_SDR_RX, 0, float(self.device_cfg["gain"]))
            except Exception as exc:
                log.warning("Device %d setGain ignored: %s", self.device_id, exc)

        # Apply optional PPM frequency correction
        if isinstance(ds, dict) and ds.get("ppm"):
            try:
                sdr.setFrequencyCorrection(SOAPY_SDR_RX, 0, float(ds["ppm"]))
            except Exception:
                pass

        return sdr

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
            dwell_sec = max(0.3, float(self.settings.get("window_dwell_ms", 1500)) / 1000.0)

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
                    )
                )
            self.channelizers = channelizers

            win_idx = 0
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
            retune_target = [cur_win.center_hz]

            def _usb_reader():
                local_buf = np.empty(chunk_len, dtype=np.complex64)
                ovf_code = getattr(SoapySDR, "SOAPY_SDR_OVERFLOW", -4)
                to_code = getattr(SoapySDR, "SOAPY_SDR_TIMEOUT", -1)
                while not self.stop_event.is_set():
                    if retune_req.is_set():
                        try:
                            sdr.setFrequency(SOAPY_SDR_RX, 0, float(retune_target[0]))
                            # Discard 1 brief settling read
                            sdr.readStream(rx_stream, [local_buf], min(16_384, chunk_len), timeoutUs=100_000)
                        except Exception as exc:
                            log.warning("Device %d retune error: %s", self.device_id, exc)
                        retune_req.clear()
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

                    # Window-scan hopping only when multiple windows exist AND no channel is actively open
                    if len(self.plan.windows) > 1:
                        any_open = any(p.squelch_open for p in chz.pipelines.values())
                        if not any_open and (time.monotonic() - window_started) >= dwell_sec:
                            win_idx = (win_idx + 1) % len(self.plan.windows)
                            cur_win = self.plan.windows[win_idx]
                            retune_target[0] = cur_win.center_hz
                            self.current_center_hz = cur_win.center_hz
                            self.current_window_idx = win_idx
                            retune_req.set()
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


class DSPManager:
    """Coordinates device discovery, passband planning, live TunerThreads, and WS telemetry."""

    def __init__(self, db: DBClient, ws_url: str):
        self.db = db
        self.ws_url = ws_url
        self.lock = threading.Lock()
        self.reconcile_lock = threading.Lock()
        self.tuners: Dict[int, TunerThread] = {}
        self.ws_outbound: Optional[asyncio.Queue] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.clip_writer = AudioClipWriter(db=self.db, event_callback=self.push_ws_event)
        self.clip_writer.start()
        self.running = True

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

    def discover_devices(self) -> List[Dict[str, Any]]:
        """Enumerate SoapySDR hardware safely and sync with SQLite devices table."""
        seen_keys: List[str] = []
        if SoapySDR is None:
            log.error("SoapySDR not available: %s", _SOAPY_IMPORT_ERR)
            return self.db.get_devices()

        try:
            found = SoapySDR.Device.enumerate()
        except Exception as exc:
            log.error("SoapySDR.Device.enumerate() failed: %s", exc)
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
            threads = list(self.tuners.values())
            self.tuners.clear()
        for t in threads:
            t.stop()
        for t in threads:
            t.join(timeout=4.0)

    def stop_device(self, device_id: int) -> None:
        with self.lock:
            t = self.tuners.pop(device_id, None)
        if t is not None:
            t.stop()
            t.join(timeout=4.0)
        self.db.update_device_status(device_id, "stopped", None, None, None)

    def reload_plan(self) -> Dict[str, Any]:
        """Recompute multi-tuner passband plans from SQLite and reconcile running TunerThreads."""
        with self.reconcile_lock:
            return self._reload_plan_locked()

    @staticmethod
    def _plan_topology_sig(plan: TunerPlan, settings: Dict[str, str]) -> str:
        d = plan.device
        sig = {
            "sr": int(d.get("sample_rate") or 0),
            "gain": float(d.get("gain") or 0),
            "agc": int(d.get("agc") or 0),
            "antenna": str(d.get("antenna") or ""),
            "ds": d.get("device_settings") or {},
            "mode": plan.mode,
            "pre": str(settings.get("pre_trigger_ms", "500")),
            "min_tx": str(settings.get("min_transmission_ms", "450")),
            "max_tx": str(settings.get("max_transmission_sec", "180")),
            "dwell": str(settings.get("window_dwell_ms", "1500")),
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

        default_ratio = float(settings.get("usable_passband_ratio", 0.82))
        sdrplay_ratio = float(settings.get("sdrplay_passband_ratio", 0.92))
        plans, unassigned = build_tuner_plans(
            devices=devices,
            channels=channels,
            default_ratio=default_ratio,
            sdrplay_ratio=sdrplay_ratio,
        )

        desired_by_id = {p.device["id"]: p for p in plans}
        desired_sigs = {did: self._plan_topology_sig(p, settings) for did, p in desired_by_id.items()}
        to_stop: List[TunerThread] = []
        keep_ids = set()

        with self.lock:
            for did in list(self.tuners.keys()):
                t = self.tuners[did]
                if (
                    did in desired_by_id
                    and t.is_alive()
                    and t.status == "running"
                    and getattr(t, "_topology_sig", None) == desired_sigs[did]
                ):
                    # Topology unchanged: hot-patch squelch/hangtime/CW/label in-place with zero audio drop!
                    t.hot_update_channels(ch_by_id)
                    keep_ids.add(did)
                else:
                    to_stop.append(self.tuners.pop(did))

        for t in to_stop:
            t.stop()
        for t in to_stop:
            t.join(timeout=5.0)

        # Mark disabled / standby devices as stopped
        for d in devices:
            if d["id"] not in desired_by_id and d.get("status") != "disconnected":
                self.db.update_device_status(d["id"], "stopped", None, None, None)

        # Launch new TunerThreads only for added or topology-changed plans
        with self.lock:
            for did, plan in desired_by_id.items():
                if did in keep_ids:
                    continue
                if not plan.windows:
                    self.db.update_device_status(did, "stopped", None, plan.to_dict(), None)
                    continue
                t = TunerThread(plan=plan, db=self.db, clip_writer=self.clip_writer, settings=settings)
                t._topology_sig = desired_sigs[did]
                self.tuners[did] = t
                t.start()

        summary = {
            "plans": [p.to_dict() for p in plans],
            "unassigned_count": len(unassigned),
        }
        log.info(
            "Reloaded DSP plan: %d active tuner plan(s) (%d hot-patched in-place), %d unassigned ch",
            len(plans),
            len(keep_ids),
            len(unassigned),
        )
        return summary

    def build_telemetry_payload(self) -> Dict[str, Any]:
        dev_list = []
        ch_list = []
        with self.lock:
            threads = list(self.tuners.values())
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
            devices = await asyncio.to_thread(self.discover_devices)
            self.push_ws_event({"type": "devices_discovered", "devices": devices})
            plan = await asyncio.to_thread(self.reload_plan)
            self.push_ws_event({"type": "plan_updated", "plan": plan})
        elif cmd in ("reload_plan", "update_channels", "update_settings", "start_device", "toggle_device"):
            plan = await asyncio.to_thread(self.reload_plan)
            self.push_ws_event({"type": "plan_updated", "plan": plan})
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
                                evt = await asyncio.wait_for(self.ws_outbound.get(), timeout=0.05)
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

                    send_task = asyncio.create_task(sender())
                    recv_task = asyncio.create_task(receiver())
                    done, pending = await asyncio.wait(
                        {send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED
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
