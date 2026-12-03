#!/usr/bin/env python3
"""
CivicMesh Hybrid Multi-Tuner Passband Window Planner.

Groups enabled channels by frequency band and assigns them to enabled SDR tuners:
- Clusters fitting within a tuner's usable passband run in zero-retune 'parked'
  wideband multichannel mode (e.g., 7.26 MHz UHF cluster on RSPduo at 8 MS/s,
  or 1.54 MHz VHF OSP core on RTL-SDR at 2.048 MS/s).
- Outlier channels outside a single passband are routed to a secondary enabled
  tuner if available, or scheduled into time-sliced window hops ('window_scan')
  only when no additional tuner can cover them.
- Automatically shifts center frequency away from any channel within +/-15 kHz
  to avoid Zero-IF DC spike degradation.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


DC_AVOID_HZ = 15_000
DC_SHIFT_HZ = 25_000


@dataclass
class PassbandWindow:
    center_hz: int
    min_freq_hz: int
    max_freq_hz: int
    span_hz: int
    channels: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "center_hz": self.center_hz,
            "min_freq_hz": self.min_freq_hz,
            "max_freq_hz": self.max_freq_hz,
            "span_hz": self.span_hz,
            "channel_count": len(self.channels),
            "channel_ids": [c["id"] for c in self.channels],
            "channel_labels": [c["label"] for c in self.channels],
        }


@dataclass
class TunerPlan:
    device: Dict[str, Any]
    mode: str  # 'parked' | 'window_scan' | 'idle'
    usable_bw_hz: int
    windows: List[PassbandWindow] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "device_id": self.device["id"],
            "device_label": self.device["label"],
            "driver": self.device["driver"],
            "sample_rate": int(self.device["sample_rate"]),
            "usable_bw_hz": self.usable_bw_hz,
            "mode": self.mode,
            "window_count": len(self.windows),
            "windows": [w.to_dict() for w in self.windows],
        }


def get_usable_bandwidth(
    device: Dict[str, Any],
    default_ratio: float = 0.82,
    sdrplay_ratio: float = 0.92,
) -> int:
    """Compute usable passband width for a tuner."""
    sr = int(device.get("sample_rate") or 2_048_000)
    driver = (device.get("driver") or "").lower()
    # SDRplay hardware uses sharp digital decimation filters allowing up to ~92%
    # usable bandwidth (e.g. 7.36 MHz flat at 8 MS/s), whereas RTL-SDR rolls off
    # past ~82% of sample_rate.
    ratio = sdrplay_ratio if (driver == "sdrplay" and sr >= 6_000_000) else default_ratio
    # Allow per-device override via device_settings JSON
    ds = device.get("device_settings") or {}
    if isinstance(ds, dict) and "usable_ratio" in ds:
        try:
            ratio = float(ds["usable_ratio"])
        except (TypeError, ValueError):
            pass
    ratio = max(0.5, min(0.96, ratio))
    return int(sr * ratio)


def _choose_center_avoiding_dc(
    channels: List[Dict[str, Any]],
    usable_bw_hz: int,
) -> int:
    """Choose a window center frequency that keeps all channels inside usable_bw_hz
    and avoids placing any channel right on the DC spike (+/-15 kHz)."""
    freqs = sorted(int(c["freq_hz"]) for c in channels)
    lo, hi = freqs[0], freqs[-1]
    base_center = (lo + hi) // 2
    half_bw = usable_bw_hz // 2

    def fits_and_clean(center: int) -> bool:
        if (center - half_bw) > lo or (center + half_bw) < hi:
            return False
        return all(abs(f - center) >= DC_AVOID_HZ for f in freqs)

    if fits_and_clean(base_center):
        return base_center

    # Try small shifts up and down in 25 kHz steps
    for step in range(1, 20):
        for sign in (1, -1):
            cand = base_center + sign * step * DC_SHIFT_HZ
            if fits_and_clean(cand):
                return cand

    # Fallback: at least nudge +25 kHz if single channel sits directly on DC
    if len(freqs) == 1:
        return base_center + DC_SHIFT_HZ
    return base_center


def cluster_channels_into_windows(
    channels: List[Dict[str, Any]],
    usable_bw_hz: int,
) -> List[PassbandWindow]:
    """Pack sorted channels into minimum number of passband windows <= usable_bw_hz.
    Uses optimal greedy interval covering on sorted frequencies."""
    if not channels:
        return []

    sorted_chs = sorted(channels, key=lambda c: int(c["freq_hz"]))
    windows: List[PassbandWindow] = []
    idx = 0
    n = len(sorted_chs)

    # Leave small guard margin (2 * bandwidth_hz) at edges
    effective_bw = max(50_000, usable_bw_hz - 25_000)

    while idx < n:
        start_freq = int(sorted_chs[idx]["freq_hz"])
        group = [sorted_chs[idx]]
        idx += 1
        while idx < n:
            next_freq = int(sorted_chs[idx]["freq_hz"])
            if (next_freq - start_freq) <= effective_bw:
                group.append(sorted_chs[idx])
                idx += 1
            else:
                break

        lo = int(group[0]["freq_hz"])
        hi = int(group[-1]["freq_hz"])
        center = _choose_center_avoiding_dc(group, usable_bw_hz)
        windows.append(
            PassbandWindow(
                center_hz=center,
                min_freq_hz=lo,
                max_freq_hz=hi,
                span_hz=hi - lo,
                channels=group,
            )
        )

    return windows


def find_densest_parked_window(
    channels: List[Dict[str, Any]],
    usable_bw_hz: int,
    anchor_lo: Optional[int] = None,
    anchor_hi: Optional[int] = None,
) -> Tuple[Optional[PassbandWindow], List[Dict[str, Any]]]:
    """Find the single passband window (<= usable_bw_hz) that maximizes the number
    of monitored channels (tie-breaking on narrowest frequency span).
    When anchor_lo/anchor_hi are provided, restricts candidate windows to those
    covering [anchor_lo, anchor_hi] so pinned channels are always retained while
    opportunistically packing nearby channels for free.
    Returns (best_window, overflow_channels)."""
    if not channels:
        return None, []

    sorted_chs = sorted(channels, key=lambda c: int(c["freq_hz"]))
    n = len(sorted_chs)
    effective_bw = max(50_000, usable_bw_hz - 25_000)

    best_i = -1
    best_j = -1
    best_count = 0
    best_span = 1 << 62

    right = 0
    for left in range(n):
        f_left = int(sorted_chs[left]["freq_hz"])
        if anchor_lo is not None and f_left > anchor_lo:
            break
        while right < n and (int(sorted_chs[right]["freq_hz"]) - f_left) <= effective_bw:
            right += 1
        if right <= left:
            continue
        f_right = int(sorted_chs[right - 1]["freq_hz"])
        if anchor_hi is not None and f_right < anchor_hi:
            continue
        count = right - left
        span = f_right - f_left
        if count > best_count or (count == best_count and span < best_span):
            best_count = count
            best_span = span
            best_i = left
            best_j = right

    if best_i < 0:
        return None, list(sorted_chs)

    chosen = sorted_chs[best_i:best_j]
    overflow = sorted_chs[:best_i] + sorted_chs[best_j:]
    lo = int(chosen[0]["freq_hz"])
    hi = int(chosen[-1]["freq_hz"])
    center = _choose_center_avoiding_dc(chosen, usable_bw_hz)
    win = PassbandWindow(
        center_hz=center,
        min_freq_hz=lo,
        max_freq_hz=hi,
        span_hz=hi - lo,
        channels=chosen,
    )
    return win, overflow


def _band_key(freq_hz: int) -> str:
    mhz = freq_hz / 1e6
    if mhz < 54:
        return "vhf_low"
    if mhz < 108:
        return "fm_band"
    if mhz < 138:
        return "airband"
    if mhz < 225:
        return "vhf_high"
    if mhz < 400:
        return "mil_uhf"
    if mhz < 512:
        return "uhf"
    if mhz < 700:
        return "uhf_high"
    if mhz < 960:
        return "700_800"
    return "lband"


def _device_band_affinity(device: Dict[str, Any], band: str, span_hz: int, usable_bw: int) -> float:
    """Score how well a device suits a channel band/cluster."""
    score = 0.0
    label = (device.get("label") or "").lower()
    driver = (device.get("driver") or "").lower()

    # Strong fit if the entire band cluster fits in one parked window!
    if span_hz <= usable_bw:
        score += 100.0
    else:
        score += 20.0

    # Prefer explicit label hints (e.g. 'RSPduo-UHF', 'RTL-VHF')
    if band == "uhf" and "uhf" in label:
        score += 60.0
    if band in ("vhf_high", "vhf_low", "airband") and "vhf" in label:
        score += 60.0
    if band == "airband" and "air" in label:
        score += 60.0

    # Prefer wider-bandwidth tuners (SDRplay/HackRF) for wide spans, narrower (RTL-SDR) for narrow spans
    if span_hz > 2_000_000 and usable_bw >= span_hz:
        score += 50.0
    elif span_hz <= 2_000_000 and driver == "rtlsdr":
        score += 25.0  # Save wideband SDRplay for wide clusters

    return score


def _build_standard_tuner_plans(
    active_devices: List[Dict[str, Any]],
    enabled_channels: List[Dict[str, Any]],
    usable_map: Dict[int, int],
) -> Tuple[List[TunerPlan], List[Dict[str, Any]]]:
    """Untouched baseline passband planner for standard 'multichannel' & 'window_scan' tuners."""
    if not active_devices:
        return [], list(enabled_channels)

    device_by_id = {d["id"]: d for d in active_devices}

    # Per-device assigned channel lists
    assigned_by_dev: Dict[int, List[Dict[str, Any]]] = {d["id"]: [] for d in active_devices}
    remaining: List[Dict[str, Any]] = []

    # Step 1: Honor explicit preferred_device_id when that device is enabled
    for ch in enabled_channels:
        pref_id = ch.get("preferred_device_id")
        if pref_id is not None and pref_id in device_by_id:
            assigned_by_dev[pref_id].append(ch)
        else:
            remaining.append(ch)

    # Step 2: Group remaining channels by radio band
    bands: Dict[str, List[Dict[str, Any]]] = {}
    for ch in remaining:
        b = _band_key(int(ch["freq_hz"]))
        bands.setdefault(b, []).append(ch)

    # Sort bands widest-span first so wideband tuners claim wide clusters first
    band_items = sorted(
        bands.items(),
        key=lambda kv: (
            max(int(c["freq_hz"]) for c in kv[1]) - min(int(c["freq_hz"]) for c in kv[1]),
            len(kv[1]),
        ),
        reverse=True,
    )

    # Keep track of which devices have already received a primary band cluster
    used_devices = {did for did, chs in assigned_by_dev.items() if len(chs) > 0}

    for band, band_chs in band_items:
        band_chs = sorted(band_chs, key=lambda c: int(c["freq_hz"]))
        lo = int(band_chs[0]["freq_hz"])
        hi = int(band_chs[-1]["freq_hz"])
        span = hi - lo

        # Prefer unused devices first; if all devices already have work, pick best existing
        candidate_devs = [d for d in active_devices if d["id"] not in used_devices]
        if not candidate_devs:
            candidate_devs = list(active_devices)

        best_dev = max(
            candidate_devs,
            key=lambda d: _device_band_affinity(d, band, span, usable_map[d["id"]]),
        )
        best_usable = usable_map[best_dev["id"]]
        windows = cluster_channels_into_windows(band_chs, best_usable)

        if len(windows) == 1:
            assigned_by_dev[best_dev["id"]].extend(band_chs)
            used_devices.add(best_dev["id"])
        else:
            # Largest dense window goes to primary tuner for this band (parked!)
            windows_by_size = sorted(windows, key=lambda w: len(w.channels), reverse=True)
            primary_win = windows_by_size[0]
            assigned_by_dev[best_dev["id"]].extend(primary_win.channels)
            used_devices.add(best_dev["id"])

            # Route outlier windows to spare unused tuners if available!
            for outlier_win in windows_by_size[1:]:
                spare_devs = [
                    d for d in active_devices
                    if d["id"] not in used_devices
                    and outlier_win.span_hz <= usable_map[d["id"]]
                ]
                if spare_devs:
                    spare = max(
                        spare_devs,
                        key=lambda d: _device_band_affinity(
                            d, band, outlier_win.span_hz, usable_map[d["id"]]
                        ),
                    )
                    assigned_by_dev[spare["id"]].extend(outlier_win.channels)
                    used_devices.add(spare["id"])
                else:
                    # No spare tuner: attach to primary band tuner for window-hop fallback
                    assigned_by_dev[best_dev["id"]].extend(outlier_win.channels)

    # Step 3: Build final TunerPlan objects
    plans: List[TunerPlan] = []
    for d in active_devices:
        did = d["id"]
        dev_chs = assigned_by_dev[did]
        usable_bw = usable_map[did]
        windows = cluster_channels_into_windows(dev_chs, usable_bw)
        role = (d.get("role") or "multichannel").lower()

        if not windows:
            mode = "idle"
        elif len(windows) == 1 and role != "window_scan":
            mode = "parked"
        else:
            mode = "window_scan"

        plans.append(
            TunerPlan(
                device=d,
                mode=mode,
                usable_bw_hz=usable_bw,
                windows=windows,
            )
        )

    return plans, []


def build_tuner_plans(
    devices: List[Dict[str, Any]],
    channels: List[Dict[str, Any]],
    default_ratio: float = 0.82,
    sdrplay_ratio: float = 0.92,
) -> Tuple[List[TunerPlan], List[Dict[str, Any]]]:
    """
    Build optimal passband plans for all enabled non-standby devices.
    Uses a strictly isolated two-pass strategy:
      - Pass 1: 'multichannel-parked' tuners each claim a single optimal parked window
        (anchored to pinned preferred_device_id channels if any, plus nearby unpinned
        channels that fit inside the same passband for free; otherwise the densest
        single window on their best-affinity band). Never enters 'window_scan'.
      - Pass 2: Standard 'multichannel' / 'window_scan' tuners run the untouched
        baseline planner on all remaining unclaimed channels.
    Returns (plans, unassigned_channels).
    """
    active_devices = [
        d for d in devices
        if int(d.get("enabled") or 0) == 1
        and (d.get("role") or "multichannel").lower() not in ("standby", "discovery")
    ]
    enabled_channels = [c for c in channels if int(c.get("enabled") or 0) == 1]

    if not active_devices:
        return [], enabled_channels

    usable_map = {
        d["id"]: get_usable_bandwidth(d, default_ratio=default_ratio, sdrplay_ratio=sdrplay_ratio)
        for d in active_devices
    }

    parked_devices = [
        d for d in active_devices
        if (d.get("role") or "multichannel").lower() == "multichannel-parked"
    ]
    standard_devices = [
        d for d in active_devices
        if (d.get("role") or "multichannel").lower() != "multichannel-parked"
    ]

    # Fast path: zero parked-only tuners -> run exact baseline planner untouched
    if not parked_devices:
        return _build_standard_tuner_plans(active_devices, enabled_channels, usable_map)

    # Pass 1: Plan 'multichannel-parked' tuners (pinned ones first, then widest bandwidth first)
    parked_ids = {d["id"] for d in parked_devices}
    standard_ids = {d["id"] for d in standard_devices}

    pinned_for_parked: Dict[int, List[Dict[str, Any]]] = {did: [] for did in parked_ids}
    pinned_for_standard: List[Dict[str, Any]] = []
    unpinned_pool: List[Dict[str, Any]] = []

    for ch in enabled_channels:
        pref_id = ch.get("preferred_device_id")
        if pref_id is not None and pref_id in parked_ids:
            pinned_for_parked[pref_id].append(ch)
        elif pref_id is not None and pref_id in standard_ids:
            pinned_for_standard.append(ch)
        else:
            unpinned_pool.append(ch)

    parked_order = sorted(
        parked_devices,
        key=lambda d: (1 if pinned_for_parked[d["id"]] else 0, usable_map[d["id"]]),
        reverse=True,
    )

    plan_by_id: Dict[int, TunerPlan] = {}
    spilled_pinned: List[Dict[str, Any]] = []

    for d in parked_order:
        did = d["id"]
        usable_bw = usable_map[did]
        effective_bw = max(50_000, usable_bw - 25_000)
        pinned = pinned_for_parked[did]
        chosen_win: Optional[PassbandWindow] = None

        if pinned:
            # First fit as many pinned channels as physically fit inside one window
            anchor_win, pin_overflow = find_densest_parked_window(pinned, usable_bw)
            if pin_overflow:
                spilled_pinned.extend(pin_overflow)
            if anchor_win is not None:
                anchor_lo = anchor_win.min_freq_hz
                anchor_hi = anchor_win.max_freq_hz
                # Opportunistically pack nearby unpinned channels that fit inside the same window
                nearby = [
                    c for c in unpinned_pool
                    if (anchor_hi - effective_bw) <= int(c["freq_hz"]) <= (anchor_lo + effective_bw)
                ]
                combined = list(anchor_win.channels) + nearby
                expanded_win, _ = find_densest_parked_window(
                    combined, usable_bw, anchor_lo=anchor_lo, anchor_hi=anchor_hi
                )
                chosen_win = expanded_win if expanded_win is not None else anchor_win
        else:
            # No pinned channels: pick best-affinity band from remaining unpinned pool and park on densest window
            if unpinned_pool:
                bands: Dict[str, List[Dict[str, Any]]] = {}
                for ch in unpinned_pool:
                    bands.setdefault(_band_key(int(ch["freq_hz"])), []).append(ch)

                best_band_score = (-1e9, -1)
                best_band_win: Optional[PassbandWindow] = None
                for band, b_chs in bands.items():
                    cand_win, _ = find_densest_parked_window(b_chs, usable_bw)
                    if cand_win is None:
                        continue
                    affinity = _device_band_affinity(d, band, cand_win.span_hz, usable_bw)
                    # Favor strong band affinity AND high channel count in the parked window
                    score = (affinity + len(cand_win.channels) * 12.0, len(cand_win.channels))
                    if score > best_band_score:
                        best_band_score = score
                        best_band_win = cand_win
                chosen_win = best_band_win

        if chosen_win is not None:
            claimed_ids = {c["id"] for c in chosen_win.channels}
            unpinned_pool = [c for c in unpinned_pool if c["id"] not in claimed_ids]
            plan_by_id[did] = TunerPlan(
                device=d,
                mode="parked",
                usable_bw_hz=usable_bw,
                windows=[chosen_win],
            )
        else:
            plan_by_id[did] = TunerPlan(
                device=d,
                mode="idle",
                usable_bw_hz=usable_bw,
                windows=[],
            )

    # Pass 2: Standard 'multichannel' & 'window_scan' tuners handle everything remaining
    remaining_for_standard = pinned_for_standard + unpinned_pool + spilled_pinned
    std_plans, unassigned = _build_standard_tuner_plans(
        standard_devices, remaining_for_standard, usable_map
    )
    for p in std_plans:
        plan_by_id[p.device["id"]] = p

    # Preserve original active_devices order
    ordered_plans = [plan_by_id[d["id"]] for d in active_devices if d["id"] in plan_by_id]
    return ordered_plans, unassigned
