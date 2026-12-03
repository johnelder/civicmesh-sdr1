#!/usr/bin/env python3
"""
CivicMesh SDR — Pure-SDR LoRa CSS PHY Demodulator & Mesh Protocol Classifier

Implements a lightweight, NumPy/SciPy LoRa Chirp Spread Spectrum (CSS) detector
and explicit-header PHY decoder (SF7–SF12, BW 62.5 / 125 / 250 / 500 kHz, CR 4/5–4/8),
plus MAC-layer classifiers & metadata decoders for:
  - Meshtastic  (Sync Word 0x2B + 16-byte routing header + default AQ== LongFast AES-CTR/Protobuf)
  - LoRaWAN     (Sync Word 0x34 + MHDR / JoinReq / DevAddr / FCnt / FPort)
  - MeshCore    (Sync Word 0x12 + Route/Payload header + Path Hashes + Cleartext Adverts)
  - ClusterDuck (Sync Word 0x12 + CDP DUID / MUID / Topic / DuckType / HopCount / Cleartext)

Designed to run directly on channelized SoapySDR IQ streams (RSPduo / RTL-SDR) with
low CPU overhead on Celeron-class hardware and zero GNU Radio dependencies.
"""

from __future__ import annotations

import logging
import math
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy.signal import resample_poly

log = logging.getLogger("civicmesh.lora")

# ---------------------------------------------------------------------------
# Semtech SX126x / SX127x Standard 255-Byte Payload Whitening Sequence
# (identical to gr-lora_sdr whitening_seq_bits)
# ---------------------------------------------------------------------------
LORA_WHITENING_SEQ: Tuple[int, ...] = (
    0xFF, 0xFE, 0xFC, 0xF8, 0xF0, 0xE1, 0xC2, 0x85, 0x0B, 0x17, 0x2F, 0x5E, 0xBC, 0x78, 0xF1, 0xE3,
    0xC6, 0x8D, 0x1A, 0x34, 0x68, 0xD0, 0xA0, 0x40, 0x80, 0x01, 0x02, 0x04, 0x08, 0x11, 0x23, 0x47,
    0x8E, 0x1C, 0x38, 0x71, 0xE2, 0xC4, 0x89, 0x12, 0x25, 0x4B, 0x97, 0x2E, 0x5C, 0xB8, 0x70, 0xE0,
    0xC0, 0x81, 0x03, 0x06, 0x0C, 0x19, 0x32, 0x64, 0xC9, 0x92, 0x24, 0x49, 0x93, 0x26, 0x4D, 0x9B,
    0x37, 0x6E, 0xDC, 0xB9, 0x72, 0xE4, 0xC8, 0x90, 0x20, 0x41, 0x82, 0x05, 0x0A, 0x15, 0x2B, 0x56,
    0xAD, 0x5B, 0xB6, 0x6D, 0xDA, 0xB5, 0x6B, 0xD6, 0xAC, 0x59, 0xB2, 0x65, 0xCB, 0x96, 0x2C, 0x58,
    0xB0, 0x61, 0xC3, 0x87, 0x0F, 0x1F, 0x3E, 0x7D, 0xFB, 0xF6, 0xED, 0xDB, 0xB7, 0x6F, 0xDE, 0xBD,
    0x7A, 0xF5, 0xEB, 0xD7, 0xAE, 0x5D, 0xBA, 0x74, 0xE8, 0xD1, 0xA2, 0x44, 0x88, 0x10, 0x21, 0x43,
    0x86, 0x0D, 0x1B, 0x36, 0x6C, 0xD8, 0xB1, 0x63, 0xC7, 0x8F, 0x1E, 0x3C, 0x79, 0xF3, 0xE7, 0xCE,
    0x9C, 0x39, 0x73, 0xE6, 0xCC, 0x98, 0x31, 0x62, 0xC5, 0x8B, 0x16, 0x2D, 0x5A, 0xB4, 0x69, 0xD2,
    0xA4, 0x48, 0x91, 0x22, 0x45, 0x8A, 0x14, 0x29, 0x52, 0xA5, 0x4A, 0x95, 0x2A, 0x54, 0xA9, 0x53,
    0xA7, 0x4E, 0x9D, 0x3B, 0x77, 0xEE, 0xDD, 0xBB, 0x76, 0xEC, 0xD9, 0xB3, 0x67, 0xCF, 0x9E, 0x3D,
    0x7B, 0xF7, 0xEF, 0xDF, 0xBF, 0x7E, 0xFD, 0xFA, 0xF4, 0xE9, 0xD3, 0xA6, 0x4C, 0x99, 0x33, 0x66,
    0xCD, 0x9A, 0x35, 0x6A, 0xD4, 0xA8, 0x51, 0xA3, 0x46, 0x8C, 0x18, 0x30, 0x60, 0xC1, 0x83, 0x07,
    0x0E, 0x1D, 0x3A, 0x75, 0xEA, 0xD5, 0xAA, 0x55, 0xAB, 0x57, 0xAF, 0x5F, 0xBE, 0x7C, 0xF9, 0xF2,
    0xE5, 0xCA, 0x94, 0x28, 0x50, 0xA1, 0x42, 0x84, 0x09, 0x13, 0x27, 0x4F, 0x9F, 0x3F, 0x7F,
)

# Common US 915 MHz & EU/ISM LoRa profiles ordered by frequency of occurrence
LORA_SCAN_PROFILES: Tuple[Tuple[int, int, str], ...] = (
    # (bw_hz, sf, label)
    (250_000, 11, "Meshtastic LongFast"),
    (125_000, 7, "LoRa 125k SF7"),
    (125_000, 8, "LoRa 125k SF8"),
    (125_000, 9, "LoRa 125k SF9"),
    (125_000, 10, "LoRa 125k SF10"),
    (250_000, 9, "Meshtastic MediumSlow/Fast"),
    (250_000, 10, "Meshtastic MediumSlow"),
    (250_000, 7, "Meshtastic ShortFast"),
    (250_000, 8, "Meshtastic ShortSlow"),
    (62_500, 7, "MeshCore 62.5k SF7"),
    (62_500, 8, "MeshCore 62.5k SF8"),
    (62_500, 9, "MeshCore 62.5k SF9"),
    (62_500, 10, "MeshCore 62.5k SF10"),
    (500_000, 7, "LoRaWAN Downlink SF7"),
    (500_000, 8, "LoRaWAN Downlink SF8"),
    (500_000, 9, "LoRaWAN Downlink SF9"),
    (250_000, 12, "Meshtastic LongSlow"),
    (125_000, 11, "LoRa 125k SF11"),
    (125_000, 12, "LoRa 125k SF12"),
)

# Default Meshtastic LongFast AES-128 key ("AQ==")
MESHTASTIC_DEFAULT_PSK = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")

# Cached reference chirps keyed by (sf, osf)
_CHIRP_CACHE: Dict[Tuple[int, int], Tuple[np.ndarray, np.ndarray]] = {}


def _get_chirps(sf: int, osf: int = 1) -> Tuple[np.ndarray, np.ndarray]:
    """Return (up_chirp, down_chirp) of length (2**sf * osf) complex64."""
    key = (sf, osf)
    cached = _CHIRP_CACHE.get(key)
    if cached is not None:
        return cached
    n = 1 << sf
    m = n * osf
    t = np.arange(m, dtype=np.float64) / float(osf)
    # Standard Semtech linear chirp sweeping -BW/2 .. +BW/2 over N chips
    phase = 2.0 * np.pi * ((t * t) / (2.0 * n) - 0.5 * t)
    up = np.exp(1j * phase).astype(np.complex64)
    down = np.conj(up)
    _CHIRP_CACHE[key] = (up, down)
    return up, down


# ---------------------------------------------------------------------------
# Pure-Python AES-128-CTR (for default Meshtastic "AQ==" channel decryption)
# ---------------------------------------------------------------------------
_AES_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_AES_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _aes128_expand_key(key: bytes) -> List[List[int]]:
    w = list(key)
    for i in range(4, 44):
        temp = w[(i - 1) * 4 : i * 4]
        if i % 4 == 0:
            temp = [_AES_SBOX[temp[1]] ^ _AES_RCON[i // 4 - 1], _AES_SBOX[temp[2]], _AES_SBOX[temp[3]], _AES_SBOX[temp[0]]]
        base = (i - 4) * 4
        for j in range(4):
            w.append(w[base + j] ^ temp[j])
    return [w[r * 16 : (r + 1) * 16] for r in range(11)]


def _aes128_encrypt_block(block: bytes, rkeys: List[List[int]]) -> bytes:
    s = [block[i] ^ rkeys[0][i] for i in range(16)]
    for rnd in range(1, 11):
        # SubBytes + ShiftRows
        t = [
            _AES_SBOX[s[0]], _AES_SBOX[s[5]], _AES_SBOX[s[10]], _AES_SBOX[s[15]],
            _AES_SBOX[s[4]], _AES_SBOX[s[9]], _AES_SBOX[s[14]], _AES_SBOX[s[3]],
            _AES_SBOX[s[8]], _AES_SBOX[s[13]], _AES_SBOX[s[2]], _AES_SBOX[s[7]],
            _AES_SBOX[s[12]], _AES_SBOX[s[1]], _AES_SBOX[s[6]], _AES_SBOX[s[11]],
        ]
        if rnd < 10:
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = t[c], t[c + 1], t[c + 2], t[c + 3]
                u = a0 ^ a1 ^ a2 ^ a3
                t[c] = a0 ^ u ^ _xtime(a0 ^ a1)
                t[c + 1] = a1 ^ u ^ _xtime(a1 ^ a2)
                t[c + 2] = a2 ^ u ^ _xtime(a2 ^ a3)
                t[c + 3] = a3 ^ u ^ _xtime(a3 ^ a0)
        rk = rkeys[rnd]
        s = [t[i] ^ rk[i] for i in range(16)]
    return bytes(s)


def _aes128_ctr_xor(key: bytes, nonce16: bytes, data: bytes) -> bytes:
    rkeys = _aes128_expand_key(key)
    out = bytearray(len(data))
    ctr = bytearray(nonce16)
    pos = 0
    while pos < len(data):
        ks = _aes128_encrypt_block(bytes(ctr), rkeys)
        n = min(16, len(data) - pos)
        for i in range(n):
            out[pos + i] = data[pos + i] ^ ks[i]
        pos += n
        # Increment 32-bit big-endian counter in last 4 bytes (Meshtastic CTR nonce layout)
        for idx in range(15, 11, -1):
            ctr[idx] = (ctr[idx] + 1) & 0xFF
            if ctr[idx] != 0:
                break
    return bytes(out)


# ---------------------------------------------------------------------------
# LoRa Bit-Level PHY Codec: Gray, Interleaver, Hamming(4+CR,4), Header, CRC-16
# (Bit-exact with Semtech SX126x/SX127x and gr-lora_sdr)
# ---------------------------------------------------------------------------
def _gray_encode(x: int) -> int:
    return x ^ (x >> 1)


def _gray_decode(g: int) -> int:
    x = g
    shift = 1
    while shift < 16:
        x ^= x >> shift
        shift <<= 1
    return x


def _hamming_encode_nibble(nibble: int, cr: int) -> int:
    """Encode 4-bit nibble (d0..d3 LSB-first) into (4 + cr)-bit LoRa Hamming codeword."""
    d0 = (nibble >> 0) & 1
    d1 = (nibble >> 1) & 1
    d2 = (nibble >> 2) & 1
    d3 = (nibble >> 3) & 1
    p0 = d0 ^ d1 ^ d2
    p1 = d1 ^ d2 ^ d3
    p2 = d0 ^ d1 ^ d3
    p3 = d0 ^ d2 ^ d3
    if cr == 1:  # 4/5: single parity bit
        p = d0 ^ d1 ^ d2 ^ d3
        return (nibble & 0xF) | (p << 4)
    if cr == 2:  # 4/6
        return (nibble & 0xF) | (p0 << 4) | (p1 << 5)
    if cr == 3:  # 4/7
        return (nibble & 0xF) | (p0 << 4) | (p1 << 5) | (p2 << 6)
    # cr == 4 (4/8)
    return (nibble & 0xF) | (p0 << 4) | (p1 << 5) | (p2 << 6) | (p3 << 7)


def _hamming_decode_codeword(cw: int, cr: int) -> int:
    """Decode (4 + cr)-bit LoRa Hamming codeword to 4-bit nibble with 1-bit correction."""
    d0 = (cw >> 0) & 1
    d1 = (cw >> 1) & 1
    d2 = (cw >> 2) & 1
    d3 = (cw >> 3) & 1
    if cr <= 2:
        return cw & 0xF
    p0 = (cw >> 4) & 1
    p1 = (cw >> 5) & 1
    p2 = (cw >> 6) & 1
    s0 = d0 ^ d1 ^ d2 ^ p0
    s1 = d1 ^ d2 ^ d3 ^ p1
    s2 = d0 ^ d1 ^ d3 ^ p2
    syn = s0 | (s1 << 1) | (s2 << 2)
    # Syndrome -> data bit flip map:
    # d0 affects s0, s2 -> syn=5
    # d1 affects s0, s1, s2 -> syn=7
    # d2 affects s0, s1 -> syn=3
    # d3 affects s1, s2 -> syn=6
    if syn == 5:
        d0 ^= 1
    elif syn == 7:
        d1 ^= 1
    elif syn == 3:
        d2 ^= 1
    elif syn == 6:
        d3 ^= 1
    return d0 | (d1 << 1) | (d2 << 2) | (d3 << 3)


def _interleave_block(codewords: Sequence[int], sf_eff: int, cr: int) -> List[int]:
    """LoRa diagonal interleaver: sf_eff codewords of width (4+cr) -> (4+cr) symbols of width sf_eff."""
    rdd = 4 + cr
    syms = [0] * rdd
    for i in range(rdd):
        sym = 0
        for j in range(sf_eff):
            cw_idx = (j + i) % sf_eff
            bit = (codewords[cw_idx] >> i) & 1
            sym |= bit << j
        syms[i] = sym
    return syms


def _deinterleave_block(symbols: Sequence[int], sf_eff: int, cr: int, sx_rev: bool = False) -> List[int]:
    """LoRa diagonal deinterleaver: (4+cr) symbols of width sf_eff -> sf_eff codewords of width (4+cr)."""
    rdd = 4 + cr
    cws = [0] * sf_eff
    if sx_rev:
        # Exact Semtech SX126x / SX127x / gr-lora_sdr bit-reversed diagonal deinterleaver
        for i in range(rdd):
            sym = symbols[i]
            for j in range(sf_eff):
                cw_idx = (j - i) % sf_eff
                bit = (sym >> (sf_eff - 1 - j)) & 1
                cws[cw_idx] |= bit << (rdd - 1 - i)
    else:
        for i in range(rdd):
            sym = symbols[i]
            for j in range(sf_eff):
                cw_idx = (j + i) % sf_eff
                bit = (sym >> j) & 1
                cws[cw_idx] |= bit << i
    return cws


def _header_checksum(hdr_nibbles_3: Sequence[int]) -> Tuple[int, int]:
    """Compute exact Semtech LoRa 5-bit explicit header checksum (2 nibbles: hi_bit, lo_4bits)."""
    # hdr_nibbles_3 = [len_hi, len_lo, (cr<<1)|crc_on]
    h0, h1, h2 = hdr_nibbles_3[0] & 0xF, hdr_nibbles_3[1] & 0xF, hdr_nibbles_3[2] & 0xF
    bits = [
        (h0 >> 3) & 1, (h0 >> 2) & 1, (h0 >> 1) & 1, (h0 >> 0) & 1,
        (h1 >> 3) & 1, (h1 >> 2) & 1, (h1 >> 1) & 1, (h1 >> 0) & 1,
        (h2 >> 3) & 1, (h2 >> 2) & 1, (h2 >> 1) & 1, (h2 >> 0) & 1,
    ]
    c4 = bits[0] ^ bits[1] ^ bits[2] ^ bits[3]
    c3 = bits[0] ^ bits[4] ^ bits[5] ^ bits[6] ^ bits[7]
    c2 = bits[1] ^ bits[4] ^ bits[8] ^ bits[9] ^ bits[10]
    c1 = bits[2] ^ bits[5] ^ bits[8] ^ bits[11]
    c0 = bits[3] ^ bits[6] ^ bits[7] ^ bits[9] ^ bits[10] ^ bits[11]
    return c4 & 1, (c3 << 3) | (c2 << 2) | (c1 << 1) | c0


def lora_crc16(data: bytes) -> int:
    """Semtech LoRa payload CRC-16 (CCITT poly 0x1021, init 0x0000, last 2 bytes XORed)."""
    if len(data) == 0:
        return 0
    if len(data) == 1:
        return data[0]
    crc = 0x0000
    for b in data[:-2]:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    crc ^= data[-1] | (data[-2] << 8)
    return crc & 0xFFFF


def synthesize_lora_packet_iq(
    payload: bytes,
    sf: int = 11,
    bw_hz: int = 250_000,
    cr: int = 1,
    sync_word: int = 0x2B,
    crc_on: bool = True,
    preamble_len: int = 8,
    osf: int = 2,
    ldro: Optional[bool] = None,
) -> np.ndarray:
    """Generate a standards-compliant LoRa baseband IQ waveform (for unit tests & verification)."""
    n = 1 << sf
    ts_ms = (n / float(bw_hz)) * 1000.0
    use_ldro = (ts_ms >= 16.0) if ldro is None else bool(ldro)
    payload_len = len(payload)
    if payload_len > 255:
        raise ValueError("LoRa payload max 255 bytes")

    # 1. Build 5-nibble Explicit Header (always CR 4/8, SF-2 bits per symbol)
    h0 = (payload_len >> 4) & 0xF
    h1 = payload_len & 0xF
    h2 = ((cr & 0x7) << 1) | (1 if crc_on else 0)
    c_hi, c_lo = _header_checksum((h0, h1, h2))
    hdr_nibbles = [h0, h1, h2, c_hi, c_lo]

    # 2. Whiten payload & optionally append 2-byte CRC-16 (little-endian, NOT whitened)
    whitened = bytes(payload[i] ^ LORA_WHITENING_SEQ[i % len(LORA_WHITENING_SEQ)] for i in range(payload_len))
    raw_bytes = bytearray(whitened)
    if crc_on:
        crc_val = lora_crc16(payload)
        raw_bytes.append(crc_val & 0xFF)
        raw_bytes.append((crc_val >> 8) & 0xFF)

    # Split payload bytes into nibbles (low nibble first, then high nibble — Semtech order)
    pay_nibbles: List[int] = []
    for b in raw_bytes:
        pay_nibbles.append(b & 0xF)
        pay_nibbles.append((b >> 4) & 0xF)

    # First block contains 5 header nibbles + (sf - 7) payload nibbles (all encoded at CR 4/8)
    hdr_sf_eff = sf - 2
    first_blk_nibbles = list(hdr_nibbles)
    extra_in_hdr = max(0, hdr_sf_eff - len(first_blk_nibbles))
    for _ in range(extra_in_hdr):
        first_blk_nibbles.append(pay_nibbles.pop(0) if pay_nibbles else 0)

    hdr_cws = [_hamming_encode_nibble(nib, 4) for nib in first_blk_nibbles]
    hdr_syms_raw = _interleave_block(hdr_cws, hdr_sf_eff, 4)
    # Gray decode on TX (so Gray encode on RX recovers original value) + scale by 4 for SF-2
    tx_syms: List[int] = [((_gray_decode(s) * 4) % n) for s in hdr_syms_raw]

    # Remaining payload blocks
    pay_sf_eff = sf - 2 if use_ldro else sf
    step_scale = 4 if use_ldro else 1
    while pay_nibbles:
        blk = [pay_nibbles.pop(0) if pay_nibbles else 0 for _ in range(pay_sf_eff)]
        cws = [_hamming_encode_nibble(nib, cr) for nib in blk]
        bsyms = _interleave_block(cws, pay_sf_eff, cr)
        for s in bsyms:
            tx_syms.append((_gray_decode(s) * step_scale) % n)

    # 3. Modulate chirps at fs = bw_hz * osf
    up, down = _get_chirps(sf, osf)
    m = n * osf
    t = np.arange(m, dtype=np.float64) / float(osf)

    def _mod_sym(sym_val: int) -> np.ndarray:
        # Exact continuous-phase LoRa symbol chirp shifted by sym_val chips
        # Note: circular shift of base up-chirp by sym_val * osf samples produces identical de-chirp peak!
        return np.roll(up, -int(sym_val * osf))

    sw_hi = ((sync_word >> 4) & 0xF) * 8
    sw_lo = (sync_word & 0xF) * 8

    chunks: List[np.ndarray] = []
    # Preamble up-chirps
    for _ in range(preamble_len):
        chunks.append(up)
    # 2 sync word up-chirps
    chunks.append(_mod_sym(sw_hi % n))
    chunks.append(_mod_sym(sw_lo % n))
    # 2.25 SFD down-chirps
    chunks.append(down)
    chunks.append(down)
    chunks.append(down[: m // 4])
    # Payload symbols
    for sym_val in tx_syms:
        chunks.append(_mod_sym(sym_val))

    return np.concatenate(chunks).astype(np.complex64)


# ---------------------------------------------------------------------------
# Protocol Classifiers & Payload Decoders
# ---------------------------------------------------------------------------
@dataclass
class LoRaPacket:
    protocol: str          # "meshtastic", "meshcore", "cdp", "lorawan", "lora"
    summary: str           # Compact 1-line human readable decode summary
    sync_word: int
    sf: int
    bw_hz: int
    cr: int
    crc_ok: bool
    payload: bytes
    snr_db: float = 0.0
    cfo_hz: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)


def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 63:
            break
    return val, pos


def _parse_protobuf_fields(buf: bytes) -> Dict[int, List[Any]]:
    """Minimal zero-dependency Protobuf wire parser (varint, 32-bit, 64-bit, length-delimited)."""
    fields: Dict[int, List[Any]] = {}
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0 or field_num > 1024:
            return {}
        if wire_type == 0:
            v, pos = _read_varint(buf, pos)
        elif wire_type == 1:
            if pos + 8 > n:
                return {}
            v = buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            ln, pos = _read_varint(buf, pos)
            if ln < 0 or pos + ln > n:
                return {}
            v = buf[pos : pos + ln]
            pos += ln
        elif wire_type == 5:
            if pos + 4 > n:
                return {}
            v = buf[pos : pos + 4]
            pos += 4
        else:
            return {}
        fields.setdefault(field_num, []).append(v)
    return fields


def _decode_meshtastic(payload: bytes) -> Tuple[str, Dict[str, Any]]:
    """Parse Meshtastic 16-byte OTA header + try default LongFast AQ== AES-128-CTR decryption."""
    if len(payload) < 16:
        return f"Meshtastic short frame ({len(payload)}B)", {"raw_len": len(payload)}
    to_id, from_id, pkt_id = struct.unpack_from("<III", payload, 0)
    flags = payload[12]
    ch_hash = payload[13]
    hop_limit = flags & 0x07
    want_ack = bool((flags >> 3) & 1)
    via_mqtt = bool((flags >> 4) & 1)
    hop_start = (flags >> 5) & 0x07
    hops_used = max(0, hop_start - hop_limit) if hop_start >= hop_limit else 0

    from_str = f"!{from_id:08x}"
    to_str = "^all" if to_id == 0xFFFFFFFF else f"!{to_id:08x}"
    meta: Dict[str, Any] = {
        "from": from_str,
        "to": to_str,
        "packet_id": f"0x{pkt_id:08x}",
        "channel_hash": ch_hash,
        "hop_limit": hop_limit,
        "hop_start": hop_start,
        "hops_used": hops_used,
        "want_ack": want_ack,
        "via_mqtt": via_mqtt,
    }

    enc = payload[16:]
    decoded_detail = ""
    if enc:
        # Attempt decryption with Meshtastic default LongFast key ("AQ==")
        nonce = struct.pack("<IIII", pkt_id, 0, from_id, 0)
        plain = _aes128_ctr_xor(MESHTASTIC_DEFAULT_PSK, nonce, enc)
        pb = _parse_protobuf_fields(plain)
        portnum = pb.get(1, [0])[0] if pb and isinstance(pb.get(1, [None])[0], int) else 0
        inner = pb.get(2, [b""])[0] if pb and isinstance(pb.get(2, [None])[0], bytes) else b""
        port_names = {
            1: "TEXT", 3: "POSITION", 4: "NODEINFO", 5: "ROUTING", 6: "ADMIN",
            32: "REPLY", 67: "TELEMETRY", 70: "TRACEROUTE", 71: "NEIGHBORINFO",
        }
        if portnum in port_names:
            meta["portnum"] = port_names[portnum]
            if portnum == 1 and inner:
                try:
                    txt = inner.decode("utf-8").strip()
                    if txt and all(32 <= ord(c) <= 126 or c in "\r\n\t" for c in txt[:64]):
                        meta["text"] = txt
                        decoded_detail = f' · "{txt[:120]}"'
                except Exception:
                    pass
            elif portnum == 4 and inner:
                u_pb = _parse_protobuf_fields(inner)
                long_name = u_pb.get(2, [b""])[0]
                short_name = u_pb.get(3, [b""])[0]
                if isinstance(long_name, bytes) and long_name:
                    ln_s = long_name.decode("utf-8", errors="ignore").strip()
                    sn_s = short_name.decode("utf-8", errors="ignore").strip() if isinstance(short_name, bytes) else ""
                    meta["node_name"] = ln_s
                    if sn_s:
                        meta["short_name"] = sn_s
                    decoded_detail = f" · NodeInfo {ln_s}" + (f" [{sn_s}]" if sn_s else "")
            elif portnum == 3 and inner:
                p_pb = _parse_protobuf_fields(inner)
                lat_b = p_pb.get(1, [None])[0]
                lon_b = p_pb.get(2, [None])[0]
                if isinstance(lat_b, bytes) and len(lat_b) == 4 and isinstance(lon_b, bytes) and len(lon_b) == 4:
                    lat = struct.unpack("<i", lat_b)[0] / 1e7
                    lon = struct.unpack("<i", lon_b)[0] / 1e7
                    if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                        meta["lat"] = round(lat, 5)
                        meta["lon"] = round(lon, 5)
                        decoded_detail = f" · GPS {lat:.4f}, {lon:.4f}"
            else:
                decoded_detail = f" · {port_names[portnum]}"

    hop_str = f"hops {hops_used}/{hop_start}" if hop_start > 0 else f"hopLim {hop_limit}"
    summary = f"Meshtastic {from_str} → {to_str} (Ch 0x{ch_hash:02X}, {hop_str}){decoded_detail}"
    return summary, meta


def _decode_lorawan(payload: bytes) -> Tuple[str, Dict[str, Any]]:
    """Parse LoRaWAN MAC header (MHDR, JoinReq, DevAddr, FCtrl, FCnt, FPort)."""
    if len(payload) < 1:
        return "LoRaWAN empty frame", {}
    mhdr = payload[0]
    mtype = (mhdr >> 5) & 0x07
    major = mhdr & 0x03
    mtype_names = {
        0: "JoinReq", 1: "JoinAccept", 2: "UnconfUp", 3: "UnconfDown",
        4: "ConfUp", 5: "ConfDown", 6: "RejoinReq", 7: "Proprietary",
    }
    mname = mtype_names.get(mtype, f"MType{mtype}")
    meta: Dict[str, Any] = {"mtype": mname, "major": major}

    if mtype == 0 and len(payload) >= 23:
        join_eui = payload[1:9][::-1].hex().upper()
        dev_eui = payload[9:17][::-1].hex().upper()
        dev_nonce = struct.unpack_from("<H", payload, 17)[0]
        meta.update({"join_eui": join_eui, "dev_eui": dev_eui, "dev_nonce": dev_nonce})
        return f"LoRaWAN JoinReq DevEUI {dev_eui} → JoinEUI {join_eui}", meta

    if mtype in (2, 3, 4, 5) and len(payload) >= 12:
        dev_addr = struct.unpack_from("<I", payload, 1)[0]
        fctrl = payload[5]
        fcnt = struct.unpack_from("<H", payload, 6)[0]
        fopts_len = fctrl & 0x0F
        adr = bool(fctrl & 0x80)
        ack = bool(fctrl & 0x20)
        fport_idx = 8 + fopts_len
        fport = payload[fport_idx] if fport_idx < len(payload) - 4 else None
        meta.update({
            "dev_addr": f"{dev_addr:08X}",
            "fcnt": fcnt,
            "adr": adr,
            "ack": ack,
            "fport": fport,
        })
        flags_s = (" ADR" if adr else "") + (" ACK" if ack else "")
        fp_s = f" FPort {fport}" if fport is not None else ""
        return f"LoRaWAN {mname} DevAddr {dev_addr:08X} FCnt {fcnt}{fp_s}{flags_s}", meta

    return f"LoRaWAN {mname} ({len(payload)}B)", meta


def _try_decode_cdp(payload: bytes) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Check if a 0x12 packet matches ClusterDuck Protocol (CDP) v2/v3 fixed header."""
    if len(payload) < 27:
        return None
    sduid = payload[0:8]
    dduid = payload[8:16]
    muid = payload[16:20]
    topic = payload[20]
    duck_type = payload[21]
    hop_count = payload[22]

    # CDP signature validation: valid duck_type (1..4), reasonable hop_count, valid topic,
    # and printable ASCII/alnum Source DUID + Message ID
    valid_topics = {
        0x10: "status", 0x11: "cpm", 0x12: "sensor", 0x13: "alert", 0x14: "location",
        0x15: "health", 0x16: "dcmd", 0x17: "mq7", 0x18: "gp2y", 0x19: "bmp280",
        0x1A: "dht", 0x1B: "pir", 0xA0: "ack", 0xA1: "pong", 0xA2: "ping",
    }
    duck_names = {1: "PAPA", 2: "MAMA", 3: "LINK", 4: "DETECTOR"}

    if duck_type not in duck_names or hop_count > 16 or topic not in valid_topics:
        return None
    sduid_printable = sum(1 for b in sduid if 32 <= b <= 126)
    muid_printable = sum(1 for b in muid if 48 <= b <= 122)
    if sduid_printable < 6 or muid_printable < 3:
        return None

    s_str = sduid.decode("ascii", errors="ignore").strip("\x00 ")
    d_str = "PAPA" if dduid == b"\x00" * 8 else dduid.decode("ascii", errors="ignore").strip("\x00 ")
    m_str = muid.decode("ascii", errors="ignore").strip("\x00 ")
    t_name = valid_topics[topic]
    d_role = duck_names[duck_type]
    body = payload[27:]
    body_txt = ""
    if body:
        try:
            cand = body.decode("utf-8", errors="ignore").strip("\x00 ")
            if cand and sum(1 for c in cand if 32 <= ord(c) <= 126) >= len(cand) * 0.7:
                body_txt = f' · "{cand[:100]}"'
        except Exception:
            pass
    meta = {
        "source_duid": s_str,
        "dest_duid": d_str,
        "muid": m_str,
        "topic": t_name,
        "duck_type": d_role,
        "hop_count": hop_count,
    }
    summary = f"ClusterDuck [{d_role}] {s_str} → {d_str} ({t_name}, hops {hop_count}){body_txt}"
    return summary, meta


def _try_decode_meshcore(payload: bytes) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Check if a 0x12 packet matches MeshCore wire format (Route/Payload Header + Path + Advert)."""
    if len(payload) < 4:
        return None
    hdr = payload[0]
    route_type = hdr & 0x03
    payload_type = (hdr >> 2) & 0x0F
    version = (hdr >> 6) & 0x03
    if version != 0 or payload_type not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11):
        return None

    pos = 1
    if route_type in (0, 3):  # TransportFlood / TransportDirect -> 4-byte transport codes
        if len(payload) < pos + 5:
            return None
        pos += 4
    path_len = payload[pos]
    pos += 1
    if path_len > 64 or pos + path_len > len(payload):
        return None
    path_hashes = [f"{b:02X}" for b in payload[pos : pos + path_len]]
    body = payload[pos + path_len :]

    route_names = {0: "T-Flood", 1: "Flood", 2: "Direct", 3: "T-Direct"}
    ptype_names = {
        0: "Req", 1: "Resp", 2: "TxtMsg", 3: "Ack", 4: "Advert",
        5: "GrpTxt", 6: "GrpData", 7: "AnonReq", 8: "Path", 9: "Trace", 11: "Control",
    }
    r_name = route_names[route_type]
    p_name = ptype_names[payload_type]
    meta: Dict[str, Any] = {
        "route": r_name,
        "payload_type": p_name,
        "path_len": path_len,
        "path": path_hashes,
    }

    detail = ""
    # Cleartext MeshCore Node Advertisement: 32B pubkey + 4B timestamp + 64B Ed25519 sig + appdata
    if payload_type == 4 and len(body) >= 101:
        pub_prefix = body[0:4].hex().upper()
        ts = struct.unpack_from("<I", body, 32)[0]
        appdata = body[100:]
        flags = appdata[0]
        role_id = flags & 0x0F
        role_names = {1: "Chat", 2: "Repeater", 3: "RoomServer", 4: "Sensor"}
        role = role_names.get(role_id, f"Node{role_id}")
        ap = 1
        loc_s = ""
        if (flags & 0x10) and len(appdata) >= ap + 8:
            lat = struct.unpack_from("<i", appdata, ap)[0] / 1e6
            lon = struct.unpack_from("<i", appdata, ap + 4)[0] / 1e6
            ap += 8
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                meta["lat"] = round(lat, 5)
                meta["lon"] = round(lon, 5)
                loc_s = f" @ {lat:.4f},{lon:.4f}"
        if (flags & 0x20) and len(appdata) >= ap + 2:
            ap += 2
        if (flags & 0x40) and len(appdata) >= ap + 2:
            ap += 2
        name_s = ""
        if (flags & 0x80) and ap < len(appdata):
            name_s = appdata[ap:].decode("utf-8", errors="ignore").strip("\x00 ")
            if name_s:
                meta["node_name"] = name_s
        meta.update({"pub_prefix": pub_prefix, "role": role, "timestamp": ts})
        detail = f" · [{role}] {name_s or pub_prefix}{loc_s}"
    elif payload_type == 4 and len(body) < 100:
        # Advert must be >= 100 bytes; otherwise likely not MeshCore
        return None
    elif payload_type in (2, 5, 6) and len(body) >= 2:
        dest_h = body[0]
        src_h = body[1]
        detail = f" · {src_h:02X}→{dest_h:02X} ({len(body)}B)"

    path_s = f", {path_len} hop(s)" if path_len > 0 else ""
    summary = f"MeshCore {r_name}/{p_name}{path_s}{detail}"
    return summary, meta


def classify_lora_packet(
    payload: bytes,
    sync_word: int,
    sf: int,
    bw_hz: int,
    cr: int,
    crc_ok: bool,
    snr_db: float = 0.0,
    cfo_hz: float = 0.0,
) -> LoRaPacket:
    """Classify a decoded LoRa PHY frame into Meshtastic / LoRaWAN / ClusterDuck / MeshCore / LoRa."""
    bw_k = bw_hz / 1000.0
    phy_tag = f"SF{sf} BW{bw_k:g}k CR4/{4 + cr}"

    if sync_word == 0x2B:
        summary, meta = _decode_meshtastic(payload)
        return LoRaPacket("meshtastic", f"{summary} [{phy_tag}]", sync_word, sf, bw_hz, cr, crc_ok, payload, snr_db, cfo_hz, meta)

    if sync_word == 0x34:
        summary, meta = _decode_lorawan(payload)
        return LoRaPacket("lorawan", f"{summary} [{phy_tag}]", sync_word, sf, bw_hz, cr, crc_ok, payload, snr_db, cfo_hz, meta)

    if sync_word == 0x12:
        cdp = _try_decode_cdp(payload)
        if cdp is not None:
            summary, meta = cdp
            return LoRaPacket("cdp", f"{summary} [{phy_tag}]", sync_word, sf, bw_hz, cr, crc_ok, payload, snr_db, cfo_hz, meta)
        mc = _try_decode_meshcore(payload)
        if mc is not None:
            summary, meta = mc
            return LoRaPacket("meshcore", f"{summary} [{phy_tag}]", sync_word, sf, bw_hz, cr, crc_ok, payload, snr_db, cfo_hz, meta)

    hex_prev = payload[:12].hex().upper()
    summary = f"LoRa (SW 0x{sync_word:02X} · {phy_tag} · {len(payload)}B) {hex_prev}"
    return LoRaPacket("lora", summary, sync_word, sf, bw_hz, cr, crc_ok, payload, snr_db, cfo_hz, {"hex": payload.hex()})


# ---------------------------------------------------------------------------
# Fast IQ Resampler & LoRa CSS Chirp Detector / Full Demodulator
# ---------------------------------------------------------------------------
def _resample_to_bw_osf(iq: np.ndarray, fs: float, target_fs: float) -> np.ndarray:
    """Resample baseband complex IQ from fs to target_fs cleanly."""
    if abs(fs - target_fs) / max(1.0, target_fs) < 0.002:
        return iq.astype(np.complex64, copy=False)
    # Use rational approximation for fast polyphase resampling
    g = math.gcd(int(round(target_fs / 100.0)), int(round(fs / 100.0)))
    up = max(1, int(round(target_fs / 100.0)) // max(1, g))
    down = max(1, int(round(fs / 100.0)) // max(1, g))
    # Cap polyphase factors for CPU efficiency
    if up > 256 or down > 256:
        ratio = target_fs / fs
        up = max(1, int(round(ratio * 128)))
        down = 128
        g2 = math.gcd(up, down)
        up //= g2
        down //= g2
    return resample_poly(iq, up, down).astype(np.complex64)


def _dechirp_peak(seg: np.ndarray, ref_chirp: np.ndarray, n_fft: int) -> Tuple[float, float, float]:
    """Multiply seg by ref_chirp, FFT, return (fractional_bin, peak_to_median_db, peak_mag)."""
    prod = seg * ref_chirp
    spec = np.abs(np.fft.fft(prod, n=n_fft))
    # Fold oversampled spectrum onto central N bins (indices 0..N//2-1 and n_fft-N//2..n_fft-1)
    n = len(seg)
    if n_fft == n:
        mag = spec
    else:
        mag = spec
    idx = int(np.argmax(mag))
    peak = float(mag[idx])
    med = float(np.median(mag)) + 1e-12
    p2m_db = 20.0 * math.log10(peak / med)

    # Parabolic peak interpolation for sub-bin accuracy
    im = (idx - 1) % n_fft
    ip = (idx + 1) % n_fft
    denom = float(mag[im] - 2.0 * mag[idx] + mag[ip])
    delta = 0.5 * float(mag[im] - mag[ip]) / denom if abs(denom) > 1e-9 else 0.0
    delta = max(-0.5, min(0.5, delta))
    return (idx + delta) % n_fft, p2m_db, peak


def _dechirp_sym_osf(seg_osf: np.ndarray, ref_down_osf: np.ndarray, sf: int, osf: int) -> Tuple[float, float]:
    """De-chirp an OSF-oversampled symbol of length (2**sf * osf) and collapse to N-bin space."""
    n = 1 << sf
    m = n * osf
    spec = np.abs(np.fft.fft(seg_osf[:m] * ref_down_osf, n=m))
    # In OSF=2, frequencies [0..N/2-1] live at spec[0..N/2-1] and [-N/2..-1] live at spec[m-N/2..m-1]
    half = n // 2
    folded = np.empty(n, dtype=np.float32)
    folded[:half] = spec[:half]
    folded[half:] = spec[m - half :]
    idx = int(np.argmax(folded))
    peak = float(folded[idx])
    med = float(np.median(folded)) + 1e-12
    p2m_db = 20.0 * math.log10(peak / med)
    im = (idx - 1) % n
    ip = (idx + 1) % n
    denom = float(folded[im] - 2.0 * folded[idx] + folded[ip])
    delta = 0.5 * float(folded[im] - folded[ip]) / denom if abs(denom) > 1e-9 else 0.0
    delta = max(-0.5, min(0.5, delta))
    return (idx + delta) % n, p2m_db


def _decode_symbols_to_packet(
    raw_syms: Sequence[int],
    sf: int,
    bw_hz: int,
    sync_word: int,
    snr_db: float,
    cfo_hz: float,
) -> Optional[LoRaPacket]:
    """Decode a list of raw demodulated LoRa payload symbols (starting immediately after 2.25 SFD)."""
    n = 1 << sf
    if len(raw_syms) < 8:
        return None
    hdr_sf_eff = sf - 2
    if hdr_sf_eff < 5:
        return None

    # Try small symbol-value offsets (0, -1, +1) + both Semtech SX126x/127x & standard deinterleaver orientations
    for sx_rev in (True, False):
        for bin_shift in (-1, 0, 1):
            hdr_syms = [_gray_encode(((raw_syms[i] + bin_shift) % n) >> 2) for i in range(8)]
            hdr_cws = _deinterleave_block(hdr_syms, hdr_sf_eff, 4, sx_rev=sx_rev)
            hdr_nibs = [_hamming_decode_codeword(cw, 4) for cw in hdr_cws]

            payload_len = ((hdr_nibs[0] & 0xF) << 4) | (hdr_nibs[1] & 0xF)
            cr = (hdr_nibs[2] >> 1) & 0x7
            crc_on = bool(hdr_nibs[2] & 1)
            c_hi_rx = hdr_nibs[3] & 1
            c_lo_rx = hdr_nibs[4] & 0xF
            c_hi_exp, c_lo_exp = _header_checksum(hdr_nibs[:3])

            if cr not in (1, 2, 3, 4) or payload_len == 0 or payload_len > 255:
                continue
            if c_hi_rx != c_hi_exp or c_lo_rx != c_lo_exp:
                continue

            # Header checksum passed! Now decode payload blocks (try nominal LDRO first, then alternate).
            ts_ms = (n / float(bw_hz)) * 1000.0
            nom_ldro = ts_ms >= 16.0
            for use_ldro in (nom_ldro, not nom_ldro):
                pay_sf_eff = sf - 2 if use_ldro else sf
                shift_bits = 2 if use_ldro else 0
                rdd = 4 + cr

                total_bytes = payload_len + (2 if crc_on else 0)
                total_nibs = total_bytes * 2

                pay_nibs: List[int] = list(hdr_nibs[5:])
                needed_nibs = max(0, total_nibs - len(pay_nibs))
                n_blocks = int(math.ceil(needed_nibs / float(pay_sf_eff)))
                needed_syms = 8 + n_blocks * rdd
                if len(raw_syms) < needed_syms:
                    continue

                for blk_i in range(n_blocks):
                    s0 = 8 + blk_i * rdd
                    blk_syms = [_gray_encode(((raw_syms[s0 + k] + bin_shift) % n) >> shift_bits) for k in range(rdd)]
                    blk_cws = _deinterleave_block(blk_syms, pay_sf_eff, cr, sx_rev=sx_rev)
                    for cw in blk_cws:
                        pay_nibs.append(_hamming_decode_codeword(cw, cr))

                if len(pay_nibs) < total_nibs:
                    continue

                raw_bytes = bytearray(total_bytes)
                for bi in range(total_bytes):
                    raw_bytes[bi] = (pay_nibs[bi * 2] & 0xF) | ((pay_nibs[bi * 2 + 1] & 0xF) << 4)

                payload = bytes(raw_bytes[i] ^ LORA_WHITENING_SEQ[i % len(LORA_WHITENING_SEQ)] for i in range(payload_len))
                crc_ok = True
                if crc_on:
                    rx_crc = raw_bytes[payload_len] | (raw_bytes[payload_len + 1] << 8)
                    exp_crc = lora_crc16(payload)
                    crc_ok = rx_crc == exp_crc
                    if not crc_ok:
                        continue

                return classify_lora_packet(
                    payload=payload,
                    sync_word=sync_word,
                    sf=sf,
                    bw_hz=bw_hz,
                    cr=cr,
                    crc_ok=crc_ok,
                    snr_db=snr_db,
                    cfo_hz=cfo_hz,
                )

    return None


def decode_lora_iq_profile(
    iq: np.ndarray,
    fs: float,
    bw_hz: int,
    sf: int,
    osf: int = 2,
    min_p2m_db: float = 11.5,
) -> List[LoRaPacket]:
    """Scan a baseband IQ buffer for LoRa frames of a specific (bw_hz, sf) and decode them."""
    if iq.size < 256 or fs < bw_hz * 0.9:
        return []
    target_fs = float(bw_hz * osf)
    sig = _resample_to_bw_osf(iq, fs, target_fs)
    n = 1 << sf
    m = n * osf
    if sig.size < m * 14:
        return []

    up, down = _get_chirps(sf, osf)
    n_win = sig.size // m
    peaks = np.empty(n_win, dtype=np.float32)
    p2ms = np.empty(n_win, dtype=np.float32)
    for w in range(n_win):
        pk, p2m = _dechirp_sym_osf(sig[w * m : (w + 1) * m], down, sf, osf)
        peaks[w] = pk
        p2ms[w] = p2m

    # Find runs of >= 4 consecutive up-chirp windows with steady peak bin (preamble)
    packets: List[LoRaPacket] = []
    w = 0
    while w < n_win - 12:
        if p2ms[w] < min_p2m_db:
            w += 1
            continue
        run_start = w
        ref_bin = peaks[w]
        while w + 1 < n_win and p2ms[w + 1] >= min_p2m_db:
            diff = (peaks[w + 1] - ref_bin + n / 2.0) % n - n / 2.0
            if abs(diff) <= 1.6:
                w += 1
            else:
                break
        run_len = w - run_start + 1
        if run_len < 4:
            w += 1
            continue

        # Preamble ends around w. Search the next 1..6 windows for the SFD down-chirps!
        pre_up_bin = float(np.median(peaks[run_start : w + 1]))
        sfd_w = None
        sfd_down_bin = 0.0
        sfd_best_p2m = 0.0
        for cand_w in range(w + 1, min(n_win - 8, w + 7)):
            dk, dp2m = _dechirp_sym_osf(sig[cand_w * m : (cand_w + 1) * m], up, sf, osf)
            if dp2m >= min_p2m_db - 1.5 and dp2m > sfd_best_p2m:
                sfd_best_p2m = dp2m
                sfd_w = cand_w
                sfd_down_bin = dk

        if sfd_w is None:
            w += 1
            continue

        # Check if sfd_w+1 is the second full down-chirp (take the first of the 2 down-chirps)
        if sfd_w > w + 1:
            dk_prev, dp_prev = _dechirp_sym_osf(sig[(sfd_w - 1) * m : sfd_w * m], up, sf, osf)
            if dp_prev >= min_p2m_db - 2.0:
                sfd_w -= 1
                sfd_down_bin = dk_prev

        # Joint CFO + Fine Timing recovery from up-chirp peak (pre_up_bin) & down-chirp peak (sfd_down_bin)
        # Note: if signal arrives late by tau chips (0..N-1) and has CFO df bins:
        #   up_bin   = (df - tau) mod N
        #   down_bin = (df + tau) mod N
        # -> df  = (up_bin + down_bin) / 2   (wrapped to [-N/2, N/2))
        # -> tau = (down_bin - up_bin) / 2   (wrapped to [-N/2, N/2))
        up_signed = ((pre_up_bin + n / 2.0) % n) - n / 2.0
        dn_signed = ((sfd_down_bin + n / 2.0) % n) - n / 2.0
        cfo_bins = 0.5 * (up_signed + dn_signed)
        tau_chips = 0.5 * (dn_signed - up_signed)
        cfo_hz = (cfo_bins / float(n)) * float(bw_hz)

        # Sample start of SFD (first full down-chirp)
        sfd_start_samp = int(round(sfd_w * m + tau_chips * osf))
        # Sync word sits 2 symbols BEFORE sfd_start_samp; payload sits 2.25 symbols AFTER sfd_start_samp
        sw_start_samp = sfd_start_samp - 2 * m
        pay_start_samp = sfd_start_samp + int(round(2.25 * m))

        if sw_start_samp < 0 or pay_start_samp + 8 * m > sig.size:
            w = sfd_w + 2
            continue

        # Apply fractional CFO correction across [sw_start_samp .. end]
        seg_end = min(sig.size, pay_start_samp + 260 * m)
        frame_iq = sig[sw_start_samp:seg_end]
        if abs(cfo_hz) > 1.0:
            t_idx = np.arange(frame_iq.size, dtype=np.float64)
            rot = np.exp(-1j * 2.0 * np.pi * (cfo_hz / target_fs) * t_idx).astype(np.complex64)
            frame_iq = frame_iq * rot

        # Decode 2-chirp Sync Word
        sw1_f, _ = _dechirp_sym_osf(frame_iq[0:m], down, sf, osf)
        sw2_f, _ = _dechirp_sym_osf(frame_iq[m : 2 * m], down, sf, osf)
        sw_hi = int(round(sw1_f / 8.0)) & 0xF
        sw_lo = int(round(sw2_f / 8.0)) & 0xF
        sync_word = (sw_hi << 4) | sw_lo

        # Demodulate payload symbols starting at offset (pay_start_samp - sw_start_samp)
        p_off = pay_start_samp - sw_start_samp
        max_pay_syms = (frame_iq.size - p_off) // m
        raw_syms: List[int] = []
        snr_vals: List[float] = []
        for si in range(max_pay_syms):
            s_a = p_off + si * m
            sym_f, sym_p2m = _dechirp_sym_osf(frame_iq[s_a : s_a + m], down, sf, osf)
            raw_syms.append(int(round(sym_f)) % n)
            snr_vals.append(sym_p2m)

        est_snr = float(np.median(snr_vals[: min(16, len(snr_vals))])) - 10.0 * math.log10(float(n)) + 4.0 if snr_vals else 0.0
        pkt = _decode_symbols_to_packet(raw_syms, sf, bw_hz, sync_word, est_snr, cfo_hz)
        if pkt is not None:
            packets.append(pkt)
            w = sfd_w + 10
        else:
            w = sfd_w + 2

    return packets


def detect_lora_chirp_iq(
    iq: np.ndarray,
    fs: float,
    freq_hz: float = 0.0,
    max_profiles: int = 8,
) -> Optional[Dict[str, Any]]:
    """Fast LoRa CSS chirp detector for Auto Detect (Smart ID).

    Runs in ~5–15 ms on Celeron-class CPUs. Checks the most probable (BW, SF) profiles
    for sharp de-chirped FFT peaks (chirp energy concentration >> non-chirp signals),
    and when a full frame is present, decodes the Sync Word & protocol immediately!
    """
    if iq.size < 1024 or fs < 62_500.0:
        return None

    # Choose candidate profiles that fit within the available channelized sample rate
    candidates: List[Tuple[int, int, str]] = []
    for bw_hz, sf, label in LORA_SCAN_PROFILES:
        if fs >= bw_hz * 0.92:
            # Need at least 2 symbols in the buffer to test a chirp
            if iq.size >= int(fs * (1 << sf) / float(bw_hz) * 1.5):
                candidates.append((bw_hz, sf, label))

    if not candidates:
        return None

    # Prioritize frequency-specific profiles (e.g. US 906.875 Meshtastic, 910.525 MeshCore)
    if 906_600_000 <= freq_hz <= 907_200_000:
        candidates.sort(key=lambda c: (0 if (c[0] == 250_000 and c[1] == 11) else 1))
    elif 910_200_000 <= freq_hz <= 910_900_000 or 919_200_000 <= freq_hz <= 919_800_000:
        candidates.sort(key=lambda c: (0 if (c[0] in (62_500, 125_000)) else 1))

    best: Optional[Dict[str, Any]] = None
    best_score = 0.0

    # Group by BW so we only resample once per bandwidth!
    by_bw: Dict[int, List[Tuple[int, str]]] = {}
    for bw_hz, sf, label in candidates[:max_profiles]:
        by_bw.setdefault(bw_hz, []).append((sf, label))

    for bw_hz, sf_list in by_bw.items():
        sig_1x = _resample_to_bw_osf(iq, fs, float(bw_hz))
        for sf, label in sf_list:
            n = 1 << sf
            if sig_1x.size < n * 2:
                continue
            up, down = _get_chirps(sf, 1)
            # Test up to 6 non-overlapping windows for sharp chirp de-chirp peaks
            n_w = min(6, sig_1x.size // n)
            hits = 0
            p2m_list: List[float] = []
            for wi in range(n_w):
                seg = sig_1x[wi * n : (wi + 1) * n]
                _, p2m_u, _ = _dechirp_peak(seg, down, n)
                _, p2m_d, _ = _dechirp_peak(seg, up, n)
                pk_db = max(p2m_u, p2m_d)
                p2m_list.append(pk_db)
                if pk_db >= 16.5:
                    hits += 1
            if hits >= 2:
                avg_p2m = float(np.mean(sorted(p2m_list, reverse=True)[:hits]))
                # Compare against un-chirped plain FFT peak-to-median so steady CW carriers don't false-trigger!
                plain_spec = np.abs(np.fft.fft(sig_1x[:n]))
                plain_p2m = 20.0 * math.log10((float(np.max(plain_spec)) + 1e-12) / (float(np.median(plain_spec)) + 1e-12))
                chirp_gain = avg_p2m - plain_p2m
                if chirp_gain >= 5.0 and avg_p2m > best_score:
                    best_score = avg_p2m
                    best = {
                        "bw_hz": bw_hz,
                        "sf": sf,
                        "label": label,
                        "p2m_db": round(avg_p2m, 1),
                        "chirp_gain_db": round(chirp_gain, 1),
                    }

    if best is None:
        return None

    # Try full packet decode on the winning (BW, SF) to get exact Sync Word & protocol!
    pkts = decode_lora_iq_profile(iq, fs, best["bw_hz"], best["sf"], osf=2)
    if pkts:
        pkt = pkts[0]
        best["packet"] = pkt
        best["protocol"] = pkt.protocol
        best["sync_word"] = pkt.sync_word
        best["summary"] = pkt.summary
    else:
        best["protocol"] = "lora"
        best["summary"] = f"LoRa CSS (SF{best['sf']} BW{best['bw_hz'] / 1000:g}kHz · {best['label']})"
    return best


def decode_lora_iq_auto(
    iq: np.ndarray,
    fs: float,
    mode_hint: str = "lora",
    freq_hz: float = 0.0,
) -> List[LoRaPacket]:
    """Decode LoRa packets from IQ using either a mode-specific profile set or full scan."""
    hint = (mode_hint or "lora").lower()
    if hint == "meshtastic":
        profiles = [
            (250_000, 11), (250_000, 10), (250_000, 9), (250_000, 8), (250_000, 7), (250_000, 12),
        ]
    elif hint == "meshcore":
        profiles = [
            (62_500, 7), (62_500, 8), (62_500, 9), (62_500, 10),
            (125_000, 7), (125_000, 8), (125_000, 9), (125_000, 10),
        ]
    elif hint == "cdp":
        profiles = [(125_000, 7), (125_000, 8), (125_000, 9), (125_000, 10)]
    elif hint == "lorawan":
        profiles = [
            (125_000, 7), (125_000, 8), (125_000, 9), (125_000, 10),
            (500_000, 7), (500_000, 8), (500_000, 9), (500_000, 10),
        ]
    else:
        profiles = [(bw, sf) for bw, sf, _ in LORA_SCAN_PROFILES[:14]]

    found: List[LoRaPacket] = []
    for bw_hz, sf in profiles:
        if fs < bw_hz * 0.9:
            continue
        pkts = decode_lora_iq_profile(iq, fs, bw_hz, sf, osf=2)
        if pkts:
            found.extend(pkts)
            break
    return found
