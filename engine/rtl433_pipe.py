#!/usr/bin/env python3
"""
CivicMesh SDR — Zero-Contention rtl_433 Subprocess Pipe & Telemetry Classifier

Streams channelized baseband IQ directly from SoapySDR's FFTChannelizer into
`rtl_433 -r cs16:- -s <fs> -f <freq_hz> -F json -M level -M protocol` (plus `-A`
pulse analyzer in Discovery mode) over stdin — zero USB contention, <50 MB RAM,
and instant support for 320+ ISM weather, TPMS, utility, security, and industrial
OOK/FSK sensors across 315 / 345 / 433.92 / 868 / 915 MHz.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

log = logging.getLogger("civicmesh.rtl433")

_ENGINE_DIR = os.path.dirname(os.path.abspath(__file__))
RTL433_BIN: Optional[str] = (
    os.path.join(_ENGINE_DIR, "bin", "rtl_433")
    if os.path.exists(os.path.join(_ENGINE_DIR, "bin", "rtl_433"))
    else (shutil.which("rtl_433") or ("/usr/local/bin/rtl_433" if os.path.exists("/usr/local/bin/rtl_433") else None))
)


def classify_ism_category(pkt: Dict[str, Any]) -> str:
    """Categorize an rtl_433 JSON packet into weather / tpms / utility / security / remote / industrial / sensor."""
    model = str(pkt.get("model") or "").lower()
    t_str = str(pkt.get("type") or "").lower()
    keys = set(pkt.keys())

    if "tpms" in model or "tpms" in t_str or "tire" in model or "pressure_kPa" in keys or "pressure_PSI" in keys:
        return "tpms"
    if (
        "meter" in model
        or "ert" in model
        or "scm" in model
        or "idm" in model
        or "neptune" in model
        or "consumption" in keys
        or "consumption_data" in keys
        or "meter_id" in keys
        or "current_consumption" in keys
    ):
        return "utility"
    if (
        "security" in model
        or "honeywell" in model
        or "dsc" in model
        or "2gig" in model
        or "interlogix" in model
        or "contact" in keys
        or "reed_open" in keys
        or "tamper" in keys
        or "alarm" in keys
        or "motion" in keys
        or "door" in model
        or "smoke" in model
    ):
        return "security"
    if (
        "temperature_C" in keys
        or "temperature_F" in keys
        or "humidity" in keys
        or "wind_avg_km_h" in keys
        or "wind_avg_m_s" in keys
        or "rain_mm" in keys
        or "rain_in" in keys
        or "pressure_hPa" in keys
        or "uv" in keys
        or "lux" in keys
        or "acurite" in model
        or "oregon" in model
        or "ambient" in model
        or "fineoffset" in model
        or "lacrosse" in model
        or "ecowitt" in model
    ):
        return "weather"
    if "remote" in model or "keyfob" in model or "garage" in model or "button" in keys or "cmd" in keys:
        return "remote"
    if "flex" in model or "pulse" in model or "generic" in model:
        return "industrial"
    return "sensor"


def summarize_ism_packet(pkt: Dict[str, Any]) -> Tuple[str, str, str, str]:
    """Return (sensor_key, sensor_id, channel, human_summary) for an rtl_433 JSON packet."""
    model = str(pkt.get("model") or "Unknown").strip()
    raw_id = pkt.get("id")
    if raw_id is None:
        raw_id = pkt.get("meter_id") or pkt.get("device") or pkt.get("address") or pkt.get("code") or ""
    sensor_id = str(raw_id).strip()
    ch = str(pkt.get("channel") if pkt.get("channel") is not None else "").strip()
    sensor_key = f"{model}::{sensor_id or ch or '0'}"

    parts: List[str] = []
    if pkt.get("temperature_C") is not None:
        tc = float(pkt["temperature_C"])
        tf = tc * 9.0 / 5.0 + 32.0
        parts.append(f"{tf:.1f}°F ({tc:.1f}°C)")
    elif pkt.get("temperature_F") is not None:
        tf = float(pkt["temperature_F"])
        tc = (tf - 32.0) * 5.0 / 9.0
        parts.append(f"{tf:.1f}°F ({tc:.1f}°C)")

    if pkt.get("humidity") is not None:
        parts.append(f"{pkt['humidity']}% RH")
    if pkt.get("pressure_PSI") is not None:
        parts.append(f"{float(pkt['pressure_PSI']):.1f} PSI")
    elif pkt.get("pressure_kPa") is not None:
        kpa = float(pkt["pressure_kPa"])
        parts.append(f"{kpa * 0.145038:.1f} PSI ({kpa:.1f} kPa)")
    elif pkt.get("pressure_hPa") is not None:
        parts.append(f"{float(pkt['pressure_hPa']):.1f} hPa")

    if pkt.get("wind_avg_km_h") is not None:
        parts.append(f"Wind {float(pkt['wind_avg_km_h']):.1f} km/h")
    if pkt.get("rain_mm") is not None:
        parts.append(f"Rain {float(pkt['rain_mm']):.1f} mm")
    if pkt.get("consumption") is not None:
        parts.append(f"Usage {pkt['consumption']}")
    elif pkt.get("consumption_data") is not None:
        parts.append(f"Usage {pkt['consumption_data']}")

    for flag_k, lbl in (
        ("state", "State"),
        ("contact_open", "Contact"),
        ("reed_open", "Reed"),
        ("motion", "Motion"),
        ("alarm", "Alarm"),
        ("button", "Btn"),
        ("cmd", "Cmd"),
    ):
        if pkt.get(flag_k) is not None and pkt.get(flag_k) != "":
            parts.append(f"{lbl}: {pkt[flag_k]}")

    if pkt.get("battery_ok") is not None:
        parts.append("Bat OK" if int(pkt["battery_ok"]) else "LOW BAT")

    if not parts and pkt.get("data"):
        parts.append(f"Data: {str(pkt['data'])[:32]}")

    id_tag = f" #{sensor_id}" if sensor_id else ""
    ch_tag = f" Ch{ch}" if ch else ""
    detail = " · ".join(parts) if parts else (str(pkt.get("mod") or "ISM packet"))
    return sensor_key, sensor_id, ch, f"{model}{id_tag}{ch_tag}: {detail}"


def _complex64_to_cs16_bytes(iq: np.ndarray, scale: Optional[float] = None) -> bytes:
    """Convert complex64 baseband IQ to interleaved little-endian int16 (cs16) for rtl_433 stdin.
    Uses a caller-supplied steady gain (preserving OOK on/off amplitude ratio!) when provided."""
    if iq.size == 0:
        return b""
    if scale is None:
        peak = float(np.max(np.abs(iq.real)) + np.max(np.abs(iq.imag)) + 1e-9)
        scale = min(28000.0 / max(peak, 0.015), 65536.0)
    out = np.empty(iq.size * 2, dtype="<i2")
    out[0::2] = np.clip(iq.real * scale, -32767.0, 32767.0).astype("<i2")
    out[1::2] = np.clip(iq.imag * scale, -32767.0, 32767.0).astype("<i2")
    return out.tobytes()


class Rtl433Pipe:
    """
    Persistent non-blocking rtl_433 subprocess fed from channelized complex64 IQ over stdin (`-r cs16:-`).
    Safe to run alongside all multichannel voice pipelines on the exact same SoapySDR tuner!
    """

    def __init__(
        self,
        sample_rate: int,
        freq_hz: int,
        on_packet: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_pulse: Optional[Callable[[Dict[str, Any]], None]] = None,
        pulse_analyze: bool = False,
    ):
        self.sample_rate = max(62_500, int(round(sample_rate)))
        self.freq_hz = int(freq_hz)
        self.on_packet = on_packet
        self.on_pulse = on_pulse
        self.pulse_analyze = bool(pulse_analyze)

        self._q: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=48)
        self._stop = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._writer_t: Optional[threading.Thread] = None
        self._stdout_t: Optional[threading.Thread] = None
        self._stderr_t: Optional[threading.Thread] = None
        self._last_pulse_emit = 0.0
        self._peak_env = 0.05  # Slow-decay peak envelope preserves exact OOK on/off amplitude ratio!
        self._start()

    def _start(self) -> None:
        if not RTL433_BIN:
            log.warning("rtl_433 binary not found; ISM decoding disabled")
            return
        cmd = [
            RTL433_BIN,
            "-r", "cs16:-",
            "-s", str(self.sample_rate),
            "-f", str(self.freq_hz),
            "-F", "json",
            "-M", "level",
            "-M", "protocol",
        ]
        if self.pulse_analyze:
            cmd.append("-A")
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            self._writer_t = threading.Thread(target=self._writer_loop, name=f"rtl433-in-{self.freq_hz}", daemon=True)
            self._stdout_t = threading.Thread(target=self._stdout_loop, name=f"rtl433-out-{self.freq_hz}", daemon=True)
            self._stderr_t = threading.Thread(target=self._stderr_loop, name=f"rtl433-err-{self.freq_hz}", daemon=True)
            self._writer_t.start()
            self._stdout_t.start()
            self._stderr_t.start()
            log.info(
                "Started rtl_433 pipe @ %.3f MHz (sr=%d Hz, pulse_analyze=%s)",
                self.freq_hz / 1e6,
                self.sample_rate,
                self.pulse_analyze,
            )
        except Exception as exc:
            log.error("Failed starting rtl_433 pipe: %s", exc)
            self._proc = None

    def feed(self, iq: np.ndarray) -> None:
        """Non-blocking IQ feed from DSP thread (drops frame gracefully if queue is full)."""
        if self._proc is None or self._stop.is_set() or iq.size == 0:
            return
        pk = float(np.max(np.abs(iq.real)) + np.max(np.abs(iq.imag)) + 1e-9)
        if pk > self._peak_env:
            self._peak_env = 0.5 * self._peak_env + 0.5 * pk
        else:
            self._peak_env = max(0.01, self._peak_env * 0.995)
        scale = min(26000.0 / max(self._peak_env, 0.01), 65536.0)
        raw = _complex64_to_cs16_bytes(iq, scale=scale)
        if not raw:
            return
        try:
            self._q.put_nowait(raw)
        except queue.Full:
            pass

    def _writer_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        try:
            while not self._stop.is_set():
                try:
                    chunk = self._q.get(timeout=0.25)
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                proc.stdin.write(chunk)
                proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    def _stdout_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                if self._stop.is_set():
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    pkt = json.loads(line)
                except Exception:
                    continue
                if isinstance(pkt, dict) and self.on_packet:
                    pkt.setdefault("freq_hz", self.freq_hz)
                    try:
                        self.on_packet(pkt)
                    except Exception as exc:
                        log.debug("rtl_433 on_packet callback error: %s", exc)
        except Exception:
            pass

    def _stderr_loop(self) -> None:
        """Parse rtl_433 -A Pulse Analyzer lines when enabled in Discovery mode."""
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        cur_mod: Optional[str] = None
        cur_timing: str = ""
        cur_count: Optional[int] = None
        try:
            for raw_line in proc.stderr:
                if self._stop.is_set():
                    break
                if not self.pulse_analyze or not self.on_pulse:
                    continue
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                m_cnt = re.search(r"Total\s+count:\s*(\d+),\s*width:\s*([0-9.]+\s*ms)", line, re.I)
                if m_cnt:
                    cur_count = int(m_cnt.group(1))
                m_flex = re.search(r"m=([A-Z0-9_]+),s=(\d+),l=(\d+)", line)
                if m_flex:
                    cur_mod = m_flex.group(1)
                    cur_timing = f"s={m_flex.group(2)}µs, l={m_flex.group(3)}µs"
                    now = time.monotonic()
                    if now - self._last_pulse_emit >= 0.6:
                        self._last_pulse_emit = now
                        cnt_s = f" · {cur_count} pulses" if cur_count else ""
                        self.on_pulse(
                            {
                                "freq_hz": self.freq_hz,
                                "modulation": cur_mod,
                                "bits": cur_count or 0,
                                "hex": "",
                                "summary": f"[Pulse Analyzer] {cur_mod} ({cur_timing}){cnt_s}",
                            }
                        )
                    continue
                m_hex = re.search(r"\{\s*(\d+)\s*\}\s*([0-9a-fA-F ]+)", line)
                if m_hex:
                    nbits = int(m_hex.group(1))
                    hx = m_hex.group(2).strip().replace(" ", "").upper()
                    if nbits >= 8 and hx:
                        now = time.monotonic()
                        if now - self._last_pulse_emit >= 0.35:
                            self._last_pulse_emit = now
                            t_s = f" ({cur_timing})" if cur_timing else ""
                            self.on_pulse(
                                {
                                    "freq_hz": self.freq_hz,
                                    "modulation": cur_mod or "OOK/FSK",
                                    "bits": nbits,
                                    "hex": hx[:48],
                                    "summary": f"[Pulse Analyzer] {cur_mod or 'OOK/FSK'}{t_s} · {nbits}b 0x{hx[:24]}",
                                }
                            )
        except Exception:
            pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except Exception:
            pass
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def probe_rtl433_iq(
    iq: np.ndarray,
    sample_rate: float,
    freq_hz: float,
    pulse_analyze: bool = True,
) -> Optional[Dict[str, Any]]:
    """One-shot fast rtl_433 check on a short baseband IQ chunk (for Auto Detect in ISM bands)."""
    if not RTL433_BIN or iq.size < 4096 or sample_rate < 62_500:
        return None
    raw = _complex64_to_cs16_bytes(iq)
    cmd = [
        RTL433_BIN,
        "-r", "cs16:-",
        "-s", str(int(round(sample_rate))),
        "-f", str(int(round(freq_hz))),
        "-F", "json",
        "-M", "level",
        "-M", "protocol",
    ]
    if pulse_analyze:
        cmd.append("-A")
    try:
        proc = subprocess.run(cmd, input=raw, capture_output=True, timeout=4, check=False)
    except Exception:
        return None

    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                pkt = json.loads(line)
                if isinstance(pkt, dict) and pkt.get("model"):
                    _, _, _, summary = summarize_ism_packet(pkt)
                    return {
                        "matched": True,
                        "packet": pkt,
                        "category": classify_ism_category(pkt),
                        "summary": summary,
                    }
            except Exception:
                pass

    if pulse_analyze:
        err = proc.stderr.decode("utf-8", errors="replace")
        m_flex = re.search(r"m=([A-Z0-9_]+),s=(\d+),l=(\d+)", err)
        m_hex = re.search(r"\{\s*(\d+)\s*\}\s*([0-9a-fA-F ]+)", err)
        if m_hex and int(m_hex.group(1)) >= 8:
            mod_s = m_flex.group(1) if m_flex else "OOK/FSK"
            hx = m_hex.group(2).strip().replace(" ", "").upper()
            return {
                "matched": False,
                "pulse": True,
                "category": "industrial",
                "summary": f"ISM {mod_s} ({m_hex.group(1)}b 0x{hx[:16]})",
            }
        if m_flex:
            m_cnt = re.search(r"Total\s+count:\s*(\d+)", err)
            cnt = f", {m_cnt.group(1)}p" if m_cnt else ""
            return {
                "matched": False,
                "pulse": True,
                "category": "industrial",
                "summary": f"ISM {m_flex.group(1)} (s={m_flex.group(2)}µs, l={m_flex.group(3)}µs{cnt})",
            }
    return None
