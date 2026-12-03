#!/usr/bin/env python3
"""
Standalone verification & benchmark suite for CivicMesh Planner & DSP Engine.
Verifies:
1. Passband planning for RSPduo (UHF 453.2625-460.5250 MHz) & RTL-SDR (VHF 154.6875-156.2250 MHz + outliers)
2. Vectorized overlap-save FFT channelizer accuracy & phase continuity on off-bin frequencies
3. Adaptive 25th-percentile noise-floor squelch + 500 ms pre-trigger capture
4. CW/Morse ID burst rejection vs multi-formant voice preservation
5. Real-time CPU throughput benchmark at 2.048 MS/s and 8.0 MS/s
6. ffmpeg MP3 encoding + queue WAV generation
"""

import os
import subprocess
import sys
import tempfile
import time
import numpy as np
import soundfile as sf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from planner import build_tuner_plans
from dsp_worker import FFTChannelizer, AUDIO_RATE, detect_cw_burst


def test_planner():
    print("=== 1. Testing Multi-Tuner Passband Planner ===")
    devices_2 = [
        {"id": 1, "driver": "sdrplay", "serial": "RSP001", "label": "RSPduo-UHF", "enabled": 1, "role": "multichannel", "sample_rate": 8_000_000, "device_settings": {}},
        {"id": 2, "driver": "rtlsdr", "serial": "00000001", "label": "RTL-VHF", "enabled": 1, "role": "multichannel", "sample_rate": 2_048_000, "device_settings": {}},
    ]
    channels_core = [
        # UHF cluster: 453.2625 - 460.5250 MHz (span 7.2625 MHz)
        {"id": 1, "freq_hz": 453_262_500, "label": "Yamhill_Fire_1", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 2, "freq_hz": 453_675_000, "label": "McMinnville_PD", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 3, "freq_hz": 460_150_000, "label": "YCOM_Law", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 4, "freq_hz": 460_525_000, "label": "Newberg_PD", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        # VHF OSP core: 154.6875 - 156.2250 MHz (span 1.5375 MHz)
        {"id": 5, "freq_hz": 154_687_500, "label": "OSP_Salem", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 6, "freq_hz": 154_920_000, "label": "OSP_McMinnville", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 7, "freq_hz": 156_225_000, "label": "Yamhill_SO_VHF", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
    ]
    plans, unassigned = build_tuner_plans(devices_2, channels_core)
    assert len(unassigned) == 0, f"Unexpected unassigned: {unassigned}"
    plan_by_id = {p.device["id"]: p for p in plans}
    assert plan_by_id[1].mode == "parked" and len(plan_by_id[1].windows) == 1, f"Expected RSPduo parked: {plan_by_id[1].to_dict()}"
    assert len(plan_by_id[1].windows[0].channels) == 4
    assert plan_by_id[2].mode == "parked" and len(plan_by_id[2].windows) == 1, f"Expected RTL parked: {plan_by_id[2].to_dict()}"
    assert len(plan_by_id[2].windows[0].channels) == 3
    print(f"  [PASS] RSPduo parked @ {plan_by_id[1].windows[0].center_hz/1e6:.4f} MHz ({len(plan_by_id[1].windows[0].channels)} UHF ch)")
    print(f"  [PASS] RTL-VHF parked @ {plan_by_id[2].windows[0].center_hz/1e6:.4f} MHz ({len(plan_by_id[2].windows[0].channels)} VHF ch)")

    # Test outliers with 1 RTL vs 2 RTLs
    channels_outliers = channels_core + [
        {"id": 8, "freq_hz": 151_190_000, "label": "ODF_Outlier", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 9, "freq_hz": 158_250_000, "label": "Sheridan_Outlier", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
    ]
    plans_1rtl, _ = build_tuner_plans(devices_2, channels_outliers)
    p2 = {p.device["id"]: p for p in plans_1rtl}[2]
    assert p2.mode == "window_scan" and len(p2.windows) == 3, f"Expected 3-window scan with 1 RTL: {p2.to_dict()}"
    print(f"  [PASS] Single RTL falls back to window_scan ({len(p2.windows)} windows) for VHF outliers")

    devices_3 = devices_2 + [
        {"id": 3, "driver": "rtlsdr", "serial": "00000002", "label": "RTL-VHF-2", "enabled": 1, "role": "multichannel", "sample_rate": 2_048_000, "device_settings": {}},
    ]
    plans_2rtl, _ = build_tuner_plans(devices_3, channels_outliers)
    p_by_id3 = {p.device["id"]: p for p in plans_2rtl}
    assert p_by_id3[3].mode == "parked" and len(p_by_id3[3].windows[0].channels) >= 1
    print(f"  [PASS] Second RTL offloads outlier window ({[c['label'] for c in p_by_id3[3].windows[0].channels]})")

    # Test multichannel-parked: standalone locks densest window, never window_scan
    dev_parked_only = [
        {"id": 1, "driver": "rtlsdr", "serial": "00000001", "label": "RTL-VHF", "enabled": 1, "role": "multichannel-parked", "sample_rate": 2_048_000, "device_settings": {}},
    ]
    vhf_spread = [
        {"id": 10, "freq_hz": 151_190_000, "label": "ODF", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 11, "freq_hz": 154_687_500, "label": "OSP1", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 12, "freq_hz": 154_920_000, "label": "OSP2", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 13, "freq_hz": 155_475_000, "label": "OSP3", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 14, "freq_hz": 156_225_000, "label": "OSP4", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 15, "freq_hz": 158_250_000, "label": "Sheridan", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
    ]
    plans_po, un_po = build_tuner_plans(dev_parked_only, vhf_spread)
    assert plans_po[0].mode == "parked" and len(plans_po[0].windows) == 1, plans_po[0].to_dict()
    assert len(plans_po[0].windows[0].channels) == 4, plans_po[0].to_dict()
    assert len(un_po) == 2, f"Expected 2 overflow unassigned, got {un_po}"
    print("  [PASS] multichannel-parked standalone locks densest 4-ch window (2 overflow unassigned)")

    # Test multichannel-parked + standard multichannel: overflow handed to Pass 2 cleanly
    dev_parked_plus_std = dev_parked_only + [
        {"id": 2, "driver": "rtlsdr", "serial": "00000002", "label": "RTL-VHF-2", "enabled": 1, "role": "multichannel", "sample_rate": 2_048_000, "device_settings": {}},
    ]
    plans_ps, un_ps = build_tuner_plans(dev_parked_plus_std, vhf_spread)
    ps_by_id = {p.device["id"]: p for p in plans_ps}
    assert ps_by_id[1].mode == "parked" and len(ps_by_id[1].windows) == 1 and len(ps_by_id[1].windows[0].channels) == 4
    assert len(un_ps) == 0 and sum(len(w.channels) for w in ps_by_id[2].windows) == 2
    print("  [PASS] multichannel-parked stays parked (4 ch) while multichannel tuner covers 2 overflow ch")

    # Test pinned channel on multichannel-parked ALSO packs nearby unpinned channels for free!
    vhf_pinned = [
        {"id": 20, "freq_hz": 460_262_500, "label": "Fire_Pinned", "enabled": 1, "preferred_device_id": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 21, "freq_hz": 460_525_000, "label": "Law_Nearby", "enabled": 1, "preferred_device_id": None, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 22, "freq_hz": 461_100_000, "label": "EMS_Nearby", "enabled": 1, "preferred_device_id": None, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 23, "freq_hz": 453_500_000, "label": "Far_UHF", "enabled": 1, "preferred_device_id": None, "modulation": "nfm", "bandwidth_hz": 12500},
    ]
    plans_pin, un_pin = build_tuner_plans(dev_parked_only, vhf_pinned)
    got_ids = {c["id"] for c in plans_pin[0].windows[0].channels}
    assert plans_pin[0].mode == "parked" and got_ids == {20, 21, 22}, f"Expected pinned + 2 nearby, got {got_ids}"
    assert [c["id"] for c in un_pin] == [23], f"Expected Far_UHF unassigned, got {un_pin}"
    print("  [PASS] Pinned multichannel-parked keeps pinned ch AND opportunistically packs nearby chs")

    # Test greedy-trap sliding window optimality (2.048 MS/s -> ~1.65 MHz effective)
    trap_chs = [
        {"id": 30, "freq_hz": 154_000_000, "label": "A", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 31, "freq_hz": 155_300_000, "label": "B", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 32, "freq_hz": 155_400_000, "label": "C", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 33, "freq_hz": 155_500_000, "label": "D", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 34, "freq_hz": 155_600_000, "label": "E", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
        {"id": 35, "freq_hz": 156_500_000, "label": "F", "enabled": 1, "modulation": "nfm", "bandwidth_hz": 12500},
    ]
    plans_trap, un_trap = build_tuner_plans(dev_parked_only, trap_chs)
    trap_ids = {c["id"] for c in plans_trap[0].windows[0].channels}
    assert trap_ids == {31, 32, 33, 34, 35} and [c["id"] for c in un_trap] == [30], (trap_ids, un_trap)
    print("  [PASS] Exact sliding window beats greedy left-to-right (5 ch vs 4 ch)")


def synthesize_nfm(audio_baseband: np.ndarray, fs: float, offset_hz: float, max_dev_hz: float = 2500.0, amp: float = 0.08) -> np.ndarray:
    phase_mod = 2.0 * np.pi * max_dev_hz * np.cumsum(audio_baseband) / fs
    t = np.arange(len(audio_baseband), dtype=np.float64) / fs
    carrier_phase = 2.0 * np.pi * offset_hz * t
    return (amp * np.exp(1j * (carrier_phase + phase_mod))).astype(np.complex64)


def test_dsp_channelizer_and_cw():
    print("\n=== 2. Testing FFT Channelizer, Pre-Trigger Squelch & CW Rejection ===")
    fs = 2_048_000
    center_hz = 155_400_000
    dur_sec = 5.0
    n_total = int(fs * dur_sec)

    ch_voice = {
        "id": 10, "freq_hz": center_hz + 317_500, "label": "OSP_McMinnville",
        "modulation": "nfm", "bandwidth_hz": 12500,
        "squelch_open_db": 10.0, "squelch_close_db": 6.0, "hangtime_ms": 800, "cw_filter": 1,
    }
    ch_cw = {
        "id": 11, "freq_hz": center_hz - 487_500, "label": "YCOM_Repeater_CW",
        "modulation": "nfm", "bandwidth_hz": 12500,
        "squelch_open_db": 10.0, "squelch_close_db": 6.0, "hangtime_ms": 800, "cw_filter": 1,
    }

    rng = np.random.default_rng(42)
    # Complex AWGN noise floor (~ -52 dBFS)
    noise_sigma = 0.002
    iq = (rng.normal(0, noise_sigma, n_total) + 1j * rng.normal(0, noise_sigma, n_total)).astype(np.complex64)

    # Voice-like multi-formant signal active from t=1.2s to t=3.2s (2.0s)
    t_all = np.arange(n_total, dtype=np.float64) / fs
    tx_mask = (t_all >= 1.2) & (t_all < 3.2)
    t_tx = t_all[tx_mask] - 1.2
    # Speech-like multi-harmonic + AM syllabic envelope + pitch modulation
    pitch = 160.0 + 35.0 * np.sin(2 * np.pi * 2.3 * t_tx)
    phase_p = 2 * np.pi * np.cumsum(pitch) / fs
    syllables = 0.55 + 0.45 * np.sin(2 * np.pi * 4.5 * t_tx)
    voice_sig = syllables * (
        0.45 * np.sin(3 * phase_p)
        + 0.35 * np.sin(6 * phase_p + 0.5)
        + 0.25 * np.sin(11 * phase_p + 1.1)
        + 0.20 * np.sin(17 * phase_p + 0.2)
    )
    voice_sig /= np.max(np.abs(voice_sig)) + 1e-9
    iq[tx_mask] += synthesize_nfm(voice_sig, fs, offset_hz=317_500, amp=0.06)

    # Pure Morse / CW ID burst (800 Hz keyed tone) active from t=1.5s to t=3.0s
    cw_mask = (t_all >= 1.5) & (t_all < 3.0)
    t_cw = t_all[cw_mask] - 1.5
    # On-off keying pattern simulating dits & dahs (800 Hz)
    key = ((np.floor(t_cw / 0.08).astype(int) % 3) != 2).astype(np.float64)
    cw_audio = 0.8 * key * np.sin(2.0 * np.pi * 800.0 * t_cw)
    iq[cw_mask] += synthesize_nfm(cw_audio, fs, offset_hz=-487_500, amp=0.06)

    chz = FFTChannelizer(
        sample_rate=fs,
        center_hz=center_hz,
        channels=[ch_voice, ch_cw],
        pre_trigger_ms=500,
        min_tx_ms=450,
    )

    chunk = 102_400  # 50 ms blocks
    clips = []
    for pos in range(0, n_total, chunk):
        clips.extend(chz.process_iq(iq[pos : pos + chunk]))
    clips.extend(chz.flush_all())

    assert len(clips) == 2, f"Expected 2 clips (1 voice + 1 CW), got {len(clips)}"
    by_id = {c["channel_id"]: c for c in clips}

    vc = by_id[10]
    cc = by_id[11]
    print(f"  Voice clip: dur={vc['duration_sec']:.2f}s, peak_snr={vc['peak_snr_db']:.1f} dB, is_cw={vc['is_cw']}, metrics={vc['cw_metrics']}")
    print(f"  CW clip:    dur={cc['duration_sec']:.2f}s, peak_snr={cc['peak_snr_db']:.1f} dB, is_cw={cc['is_cw']}, metrics={cc['cw_metrics']}")

    assert not vc["is_cw"], f"Voice clip falsely marked as CW! {vc['cw_metrics']}"
    assert cc["is_cw"], f"CW Morse burst NOT detected as CW! {cc['cw_metrics']}"
    # With 500 ms pre-trigger + 2.0 s tx + ~250 ms release, voice clip should be ~2.5-2.8 s (> 2.2s proves pre-trigger!)
    assert vc["duration_sec"] >= 2.35, f"Pre-trigger buffer missing? dur={vc['duration_sec']:.2f}s"
    assert vc["peak_snr_db"] > 15.0, f"Unexpectedly low SNR: {vc['peak_snr_db']}"

    # Verify ffmpeg MP3 encoding works cleanly
    with tempfile.TemporaryDirectory() as tmpd:
        wav_p = os.path.join(tmpd, "test.wav")
        mp3_p = os.path.join(tmpd, "OSP_McMinnville_20261202_140000_155717500.mp3")
        sf.write(wav_p, vc["audio_16k"], AUDIO_RATE, subtype="PCM_16")
        res = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", wav_p, "-ac", "1", "-ar", "16000", "-b:a", "48k", mp3_p],
            capture_output=True,
        )
        assert res.returncode == 0 and os.path.getsize(mp3_p) > 2000, f"MP3 encode failed: {res.stderr}"
        print(f"  [PASS] MP3 encoded cleanly ({os.path.getsize(mp3_p)} bytes)")


def benchmark_throughput():
    print("\n=== 3. Benchmarking Real-Time CPU Throughput on This Host ===")
    for label, fs, n_ch in [("RTL-SDR 2.048 MS/s (8 ch)", 2_048_000, 8), ("RSPduo 8.0 MS/s (10 ch)", 8_000_000, 10)]:
        center = 456_000_000
        chs = [
            {"id": i + 1, "freq_hz": center + (i - n_ch // 2) * 200_000 + 37_500, "label": f"CH_{i+1}", "modulation": "nfm", "bandwidth_hz": 12500}
            for i in range(n_ch)
        ]
        chz = FFTChannelizer(sample_rate=fs, center_hz=center, channels=chs)
        # Synthesize 1.0 second of IQ
        iq_1s = (np.random.randn(fs).astype(np.float32) + 1j * np.random.randn(fs).astype(np.float32)) * 0.002
        chunk = min(262_144, max(16_384, int(fs * 0.05)))
        t0 = time.perf_counter()
        for pos in range(0, fs, chunk):
            chz.process_iq(iq_1s[pos : pos + chunk])
        elapsed = time.perf_counter() - t0
        rtf = elapsed / 1.0
        print(f"  {label}: processed 1.00s IQ in {elapsed:.3f}s (RTF={rtf:.2f}x, N_fft={chz.n_fft}, fs_ch={chz.fs_ch:.1f} Hz)")


def test_carrier_phase_continuity_and_sinad():
    print("\n=== 2b. Verifying Zero-Squeal Carrier Continuity & 1 kHz NFM SINAD ===")
    fs = 2_048_000
    center = 155_456_250
    for df in [1000, 2000, 3000, 317_500, -487_480]:
        ch = {"id": 1, "freq_hz": center + df, "label": "CARRIER", "modulation": "nfm", "bandwidth_hz": 12500, "squelch_open_db": 5, "squelch_close_db": 3, "hangtime_ms": 500, "cw_filter": 0}
        chz = FFTChannelizer(fs, center, [ch])
        n = fs // 4
        t = np.arange(n, dtype=np.float64) / fs
        iq = (0.1 * np.exp(1j * 2 * np.pi * df * t)).astype(np.complex64)
        chz.process_iq(iq)
        z = chz.pipelines[1]._read_pre_iq()
        dphi = np.angle(z[1:] * np.conj(z[:-1]))[50:]
        rms_hz = float(np.sqrt(np.mean((dphi * chz.fs_ch / (2 * np.pi)) ** 2)))
        assert rms_hz < 2.0, f"Carrier phase squeal detected at df={df} Hz: RMS={rms_hz:.2f} Hz"
    print("  [PASS] Unmodulated carrier RMS error < 2.0 Hz across all bin residues & fractional offsets")

    # 1 kHz NFM tone SINAD test at off-bin frequency (+317,480 Hz)
    df = 317_480
    ch = {"id": 2, "freq_hz": center + df, "label": "TONE", "modulation": "nfm", "bandwidth_hz": 12500, "squelch_open_db": 5, "squelch_close_db": 3, "hangtime_ms": 500, "cw_filter": 0}
    chz = FFTChannelizer(fs, center, [ch])
    n = fs // 2
    t = np.arange(n, dtype=np.float64) / fs
    tone = 0.7 * np.sin(2.0 * np.pi * 1000.0 * t)
    iq = synthesize_nfm(tone, fs, offset_hz=df, max_dev_hz=2500.0, amp=0.1)
    chz.process_iq(iq)
    z = chz.pipelines[2]._read_pre_iq()
    chz.pipelines[2].prev_iq = z[0]
    audio = chz.pipelines[2]._demodulate(z)[800:]  # skip filter transient
    spec = np.abs(np.fft.rfft(audio * np.hanning(len(audio)))) ** 2
    freqs = np.fft.rfftfreq(len(audio), 1.0 / AUDIO_RATE)
    sig_mask = np.abs(freqs - 1000.0) <= 40.0
    sig_p = float(np.sum(spec[sig_mask]))
    noise_p = float(np.sum(spec[(freqs >= 300) & (freqs <= 3400) & (~sig_mask)])) + 1e-12
    sinad_db = 10.0 * np.log10(sig_p / noise_p)
    print(f"  [PASS] 1 kHz NFM demod SINAD = {sinad_db:.1f} dB (target >= 30 dB)")
    assert sinad_db >= 30.0, f"NFM demod SINAD too low: {sinad_db:.1f} dB"


if __name__ == "__main__":
    test_planner()
    test_dsp_channelizer_and_cw()
    test_carrier_phase_continuity_and_sinad()
    benchmark_throughput()
    print("\nALL DSP TESTS PASSED!")
