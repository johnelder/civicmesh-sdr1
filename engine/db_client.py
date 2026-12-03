#!/usr/bin/env python3
"""
Shared SQLite WAL database client for CivicMesh Python workers (DSP & STT).
Ensures schema compatibility with Node.js (server/db.js) and safe concurrent access.
"""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

DEFAULT_DB_PATH = os.environ.get(
    "CIVICMESH_DB_PATH",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "civicmesh.db"),
)

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    driver TEXT NOT NULL,
    serial TEXT NOT NULL DEFAULT '',
    hardware_key TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL DEFAULT 'multichannel',
    sample_rate INTEGER NOT NULL DEFAULT 2048000,
    gain REAL DEFAULT 35.0,
    agc INTEGER NOT NULL DEFAULT 0,
    antenna TEXT DEFAULT '',
    device_settings TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'stopped',
    assigned_center_hz INTEGER DEFAULT NULL,
    assigned_window_json TEXT DEFAULT NULL,
    last_error TEXT DEFAULT NULL,
    last_seen_at TEXT DEFAULT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    freq_hz INTEGER NOT NULL,
    label TEXT NOT NULL,
    modulation TEXT NOT NULL DEFAULT 'nfm',
    bandwidth_hz INTEGER NOT NULL DEFAULT 12500,
    squelch_open_db REAL NOT NULL DEFAULT 10.0,
    squelch_close_db REAL NOT NULL DEFAULT 6.0,
    hangtime_ms INTEGER NOT NULL DEFAULT 1200,
    enabled INTEGER NOT NULL DEFAULT 1,
    preferred_device_id INTEGER DEFAULT NULL REFERENCES devices(id) ON DELETE SET NULL,
    cw_filter INTEGER NOT NULL DEFAULT 1,
    invert_polarity INTEGER NOT NULL DEFAULT 0,
    whisper_prompt TEXT NOT NULL DEFAULT '',
    group_name TEXT NOT NULL DEFAULT '',
    ctcss_hz REAL DEFAULT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_channels_freq ON channels(freq_hz);
CREATE INDEX IF NOT EXISTS idx_channels_enabled ON channels(enabled);

CREATE TABLE IF NOT EXISTS transcriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER DEFAULT NULL REFERENCES channels(id) ON DELETE SET NULL,
    label TEXT NOT NULL,
    freq_hz INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    duration_sec REAL NOT NULL DEFAULT 0.0,
    peak_snr_db REAL DEFAULT NULL,
    noise_floor_db REAL DEFAULT NULL,
    filename TEXT NOT NULL,
    transcript TEXT NOT NULL DEFAULT '',
    model_used TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    metadata_json TEXT DEFAULT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_transcriptions_started ON transcriptions(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_transcriptions_status ON transcriptions(status);
CREATE INDEX IF NOT EXISTS idx_transcriptions_freq ON transcriptions(freq_hz);

CREATE TABLE IF NOT EXISTS discovered_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    freq_hz INTEGER NOT NULL UNIQUE,
    hit_count INTEGER NOT NULL DEFAULT 1,
    peak_snr_db REAL NOT NULL DEFAULT 0.0,
    last_snr_db REAL NOT NULL DEFAULT 0.0,
    noise_floor_db REAL NOT NULL DEFAULT -100.0,
    est_bandwidth_hz INTEGER NOT NULL DEFAULT 12500,
    device_id INTEGER DEFAULT NULL REFERENCES devices(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'new',
    notes TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_discovered_last_seen ON discovered_signals(last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_discovered_status ON discovered_signals(status);

CREATE TABLE IF NOT EXISTS scheduled_recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    start_at TEXT NOT NULL,
    duration_sec INTEGER NOT NULL DEFAULT 1800,
    dead_air_sec INTEGER NOT NULL DEFAULT 0,
    recurrence TEXT NOT NULL DEFAULT 'once',
    transcribe INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'scheduled',
    last_run_at TEXT DEFAULT NULL,
    last_filename TEXT DEFAULT NULL,
    last_error TEXT DEFAULT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sched_start ON scheduled_recordings(start_at ASC);
CREATE INDEX IF NOT EXISTS idx_sched_status ON scheduled_recordings(status);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "whisper_model": "small.en",
    "whisper_compute_device": "auto",
    "whisper_compute_type": "int8",
    "whisper_remote_url": "",
    "whisper_initial_prompt": (
        "Yamhill County, McMinnville, OSP, Oregon State Police, Grand Ronde, "
        "Newberg, Dundee, Sheridan, Willamina, Amity, Lafayette, Dayton, Carlton, "
        "YCOM, dispatch, copy, 10-4, Code 3, medic, engine, sheriff, fire"
    ),
    "whisper_min_snr_db": "10.0",
    "squelch_global_offset_db": "0.0",
    "pre_trigger_ms": "500",
    "min_transmission_ms": "450",
    "max_transmission_sec": "180",
    "audio_bitrate_kbps": "48",
    "usable_passband_ratio": "0.82",
    "sdrplay_passband_ratio": "0.92",
    "window_dwell_ms": "1500",
    "discovery_start_hz": "150000000",
    "discovery_end_hz": "174000000",
    "discovery_step_hz": "12500",
    "discovery_threshold_db": "12.0",
    "discovery_dwell_ms": "350",
    "discovery_modulation": "nfm",
    "discovery_ignore_known": "1",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class DBClient:
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def connection(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connection() as conn:
            conn.executescript(SCHEMA_SQL)
            # Safe auto-migration for existing databases
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(channels)").fetchall()}
            if "whisper_prompt" not in cols:
                conn.execute("ALTER TABLE channels ADD COLUMN whisper_prompt TEXT NOT NULL DEFAULT ''")
            if "group_name" not in cols:
                conn.execute("ALTER TABLE channels ADD COLUMN group_name TEXT NOT NULL DEFAULT ''")
            if "ctcss_hz" not in cols:
                conn.execute("ALTER TABLE channels ADD COLUMN ctcss_hz REAL DEFAULT NULL")
            if "invert_polarity" not in cols:
                conn.execute("ALTER TABLE channels ADD COLUMN invert_polarity INTEGER NOT NULL DEFAULT 0")
            tx_cols = {r["name"] for r in conn.execute("PRAGMA table_info(transcriptions)").fetchall()}
            if "metadata_json" not in tx_cols:
                conn.execute("ALTER TABLE transcriptions ADD COLUMN metadata_json TEXT DEFAULT NULL")
            dcols = {r["name"] for r in conn.execute("PRAGMA table_info(discovered_signals)").fetchall()}
            if "detected_mode" not in dcols:
                conn.execute("ALTER TABLE discovered_signals ADD COLUMN detected_mode TEXT DEFAULT NULL")
            if "detected_detail" not in dcols:
                conn.execute("ALTER TABLE discovered_signals ADD COLUMN detected_detail TEXT DEFAULT NULL")
            if "detected_ctcss_hz" not in dcols:
                conn.execute("ALTER TABLE discovered_signals ADD COLUMN detected_ctcss_hz REAL DEFAULT NULL")
            if "detected_confidence" not in dcols:
                conn.execute("ALTER TABLE discovered_signals ADD COLUMN detected_confidence INTEGER DEFAULT NULL")
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                    (k, str(v)),
                )

    def get_settings(self) -> Dict[str, str]:
        with self.connection() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            out = dict(DEFAULT_SETTINGS)
            for r in rows:
                out[r["key"]] = r["value"]
            return out

    def get_devices(self, enabled_only: bool = False) -> List[Dict[str, Any]]:
        q = "SELECT * FROM devices"
        if enabled_only:
            q += " WHERE enabled = 1 AND role != 'standby'"
        q += " ORDER BY id ASC"
        with self.connection() as conn:
            rows = conn.execute(q).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                try:
                    d["device_settings"] = json.loads(d.get("device_settings") or "{}")
                except Exception:
                    d["device_settings"] = {}
                result.append(d)
            return result

    def upsert_discovered_device(
        self,
        driver: str,
        serial: str,
        default_label: str,
        default_sample_rate: int,
        default_gain: float,
        default_antenna: str = "",
        default_settings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        hw_key = f"{driver}:{serial or 'default'}"
        now = utc_now_iso()
        settings_json = json.dumps(default_settings or {})
        with self.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM devices WHERE hardware_key = ?", (hw_key,)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE devices SET last_seen_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, existing["id"]),
                )
                row = conn.execute(
                    "SELECT * FROM devices WHERE id = ?", (existing["id"],)
                ).fetchone()
            else:
                conn.execute(
                    """
                    INSERT INTO devices (
                        driver, serial, hardware_key, label, enabled, role,
                        sample_rate, gain, agc, antenna, device_settings,
                        status, last_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 'multichannel', ?, ?, 0, ?, ?, 'stopped', ?, ?)
                    """,
                    (
                        driver,
                        serial,
                        hw_key,
                        default_label,
                        default_sample_rate,
                        default_gain,
                        default_antenna,
                        settings_json,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM devices WHERE hardware_key = ?", (hw_key,)
                ).fetchone()
            d = dict(row)
            try:
                d["device_settings"] = json.loads(d.get("device_settings") or "{}")
            except Exception:
                d["device_settings"] = {}
            return d

    def mark_unseen_devices_disconnected(self, seen_hardware_keys: List[str]) -> None:
        now = utc_now_iso()
        with self.connection() as conn:
            if not seen_hardware_keys:
                conn.execute(
                    "UPDATE devices SET status = 'disconnected', assigned_center_hz = NULL, assigned_window_json = NULL, updated_at = ?",
                    (now,),
                )
            else:
                placeholders = ",".join("?" for _ in seen_hardware_keys)
                conn.execute(
                    f"""
                    UPDATE devices
                    SET status = 'disconnected', assigned_center_hz = NULL, assigned_window_json = NULL, updated_at = ?
                    WHERE hardware_key NOT IN ({placeholders})
                    """,
                    [now] + seen_hardware_keys,
                )

    def update_device_status(
        self,
        device_id: int,
        status: str,
        assigned_center_hz: Optional[int] = None,
        assigned_window: Optional[Dict[str, Any]] = None,
        last_error: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        window_json = json.dumps(assigned_window) if assigned_window is not None else None
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE devices
                SET status = ?, assigned_center_hz = ?, assigned_window_json = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, assigned_center_hz, window_json, last_error, now, device_id),
            )

    def get_channels(self, enabled_only: bool = True) -> List[Dict[str, Any]]:
        q = "SELECT * FROM channels"
        if enabled_only:
            q += " WHERE enabled = 1"
        q += " ORDER BY freq_hz ASC"
        with self.connection() as conn:
            return [dict(r) for r in conn.execute(q).fetchall()]

    def get_channel_prompt(self, channel_id: Optional[int], freq_hz: Optional[int] = None) -> str:
        with self.connection() as conn:
            if channel_id is not None:
                row = conn.execute(
                    "SELECT whisper_prompt FROM channels WHERE id = ?", (int(channel_id),)
                ).fetchone()
                if row and row["whisper_prompt"]:
                    return str(row["whisper_prompt"]).strip()
            if freq_hz is not None:
                row = conn.execute(
                    "SELECT whisper_prompt FROM channels WHERE freq_hz = ? AND whisper_prompt != '' LIMIT 1",
                    (int(freq_hz),),
                ).fetchone()
                if row and row["whisper_prompt"]:
                    return str(row["whisper_prompt"]).strip()
        return ""

    def update_channel_squelch(self, channel_id: int, open_db: float, close_db: float) -> Optional[Dict[str, Any]]:
        now = utc_now_iso()
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE channels
                SET squelch_open_db = ?, squelch_close_db = ?, updated_at = ?
                WHERE id = ?
                """,
                (round(float(open_db), 2), round(float(close_db), 2), now, int(channel_id)),
            )
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (int(channel_id),)).fetchone()
            return dict(row) if row else None

    def insert_transcription(
        self,
        channel_id: Optional[int],
        label: str,
        freq_hz: int,
        started_at: str,
        duration_sec: float,
        peak_snr_db: Optional[float],
        noise_floor_db: Optional[float],
        filename: str,
        status: str = "queued",
        transcript: str = "",
        model_used: str = "",
        metadata_json: Optional[str] = None,
    ) -> int:
        now = utc_now_iso()
        with self.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO transcriptions (
                    channel_id, label, freq_hz, started_at, duration_sec,
                    peak_snr_db, noise_floor_db, filename, transcript,
                    model_used, status, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    channel_id,
                    label,
                    int(freq_hz),
                    started_at,
                    round(float(duration_sec), 2),
                    round(float(peak_snr_db), 2) if peak_snr_db is not None else None,
                    round(float(noise_floor_db), 2) if noise_floor_db is not None else None,
                    filename,
                    transcript,
                    model_used,
                    status,
                    metadata_json,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def get_pending_transcriptions(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM transcriptions
                WHERE status = 'queued'
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_transcription(
        self,
        tx_id: int,
        status: str,
        transcript: Optional[str] = None,
        model_used: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self.connection() as conn:
            fields = ["status = ?"]
            params: List[Any] = [status]
            if transcript is not None:
                fields.append("transcript = ?")
                params.append(transcript)
            if model_used is not None:
                fields.append("model_used = ?")
                params.append(model_used)
            params.append(tx_id)
            conn.execute(
                f"UPDATE transcriptions SET {', '.join(fields)} WHERE id = ?",
                params,
            )
            row = conn.execute(
                "SELECT * FROM transcriptions WHERE id = ?", (tx_id,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_discovered_signal(
        self,
        freq_hz: int,
        snr_db: float,
        noise_floor_db: float,
        est_bandwidth_hz: int,
        device_id: Optional[int] = None,
        status: str = "new",
        detected_mode: Optional[str] = None,
        detected_detail: Optional[str] = None,
        detected_ctcss_hz: Optional[float] = None,
        detected_confidence: Optional[int] = None,
        site_info_json: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        freq_i = int(freq_hz)
        snr_f = round(float(snr_db), 2)
        nf_f = round(float(noise_floor_db), 2)
        bw_i = int(est_bandwidth_hz)
        st = status if status in ("new", "ignored", "rfi") else "new"
        det_mode = str(detected_mode).lower() if detected_mode else None
        det_detail = str(detected_detail)[:160] if detected_detail else None
        det_pl = round(float(detected_ctcss_hz), 1) if detected_ctcss_hz is not None else None
        det_conf = int(detected_confidence) if detected_confidence is not None else None
        site_j = str(site_info_json)[:4000] if site_info_json else None
        with self.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM discovered_signals WHERE freq_hz = ?", (freq_i,)
            ).fetchone()
            if existing:
                peak_snr = max(float(existing["peak_snr_db"]), snr_f)
                conn.execute(
                    """
                    UPDATE discovered_signals
                    SET hit_count = hit_count + 1,
                        peak_snr_db = ?,
                        last_snr_db = ?,
                        noise_floor_db = ?,
                        est_bandwidth_hz = ?,
                        device_id = COALESCE(?, device_id),
                        detected_mode = COALESCE(?, detected_mode),
                        detected_detail = COALESCE(?, detected_detail),
                        detected_ctcss_hz = COALESCE(?, detected_ctcss_hz),
                        detected_confidence = COALESCE(?, detected_confidence),
                        site_info_json = COALESCE(?, site_info_json),
                        last_seen_at = ?
                    WHERE id = ?
                    """,
                    (peak_snr, snr_f, nf_f, bw_i, device_id, det_mode, det_detail, det_pl, det_conf, site_j, now, existing["id"]),
                )
                row = conn.execute(
                    "SELECT * FROM discovered_signals WHERE id = ?", (existing["id"],)
                ).fetchone()
            else:
                conn.execute(
                    """
                    INSERT INTO discovered_signals (
                        freq_hz, hit_count, peak_snr_db, last_snr_db, noise_floor_db,
                        est_bandwidth_hz, device_id, status, notes,
                        detected_mode, detected_detail, detected_ctcss_hz, detected_confidence,
                        site_info_json, first_seen_at, last_seen_at
                    ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (freq_i, snr_f, snr_f, nf_f, bw_i, device_id, st, det_mode, det_detail, det_pl, det_conf, site_j, now, now),
                )
                row = conn.execute(
                    "SELECT * FROM discovered_signals WHERE freq_hz = ?", (freq_i,)
                ).fetchone()
            return dict(row)

    def update_discovered_site_info(
        self,
        freq_hz: int,
        site_info_json: str,
        detected_mode: Optional[str] = None,
        detected_detail: Optional[str] = None,
    ) -> None:
        """Enrich an existing discovered_signals entry near freq_hz with decoded control-channel site data."""
        freq_i = int(freq_hz)
        site_j = str(site_info_json)[:4000]
        det_mode = str(detected_mode).lower() if detected_mode else None
        det_detail = str(detected_detail)[:160] if detected_detail else None
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE discovered_signals
                SET site_info_json = ?,
                    detected_mode = COALESCE(?, detected_mode),
                    detected_detail = COALESCE(?, detected_detail)
                WHERE ABS(freq_hz - ?) <= 6250
                """,
                (site_j, det_mode, det_detail, freq_i),
            )

    def upsert_ism_sensor(
        self,
        sensor_key: str,
        model: str,
        sensor_id: str,
        channel: str,
        category: str,
        freq_hz: int,
        protocol: str,
        modulation: str,
        rssi_db: Optional[float],
        snr_db: Optional[float],
        summary: str,
        payload_json: str,
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM ism_sensors WHERE sensor_key = ?", (sensor_key,)
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE ism_sensors
                    SET hit_count = hit_count + 1,
                        channel = COALESCE(NULLIF(?, ''), channel),
                        category = ?,
                        freq_hz = ?,
                        protocol = COALESCE(NULLIF(?, ''), protocol),
                        modulation = COALESCE(NULLIF(?, ''), modulation),
                        last_rssi_db = COALESCE(?, last_rssi_db),
                        last_snr_db = COALESCE(?, last_snr_db),
                        summary = ?,
                        payload_json = ?,
                        last_seen_at = ?
                    WHERE id = ?
                    """,
                    (
                        channel, category, int(freq_hz), protocol, modulation,
                        rssi_db, snr_db, summary[:240], payload_json[:8000], now,
                        existing["id"],
                    ),
                )
                row = conn.execute("SELECT * FROM ism_sensors WHERE id = ?", (existing["id"],)).fetchone()
            else:
                conn.execute(
                    """
                    INSERT INTO ism_sensors (
                        sensor_key, model, sensor_id, channel, category, freq_hz,
                        protocol, modulation, hit_count, last_rssi_db, last_snr_db,
                        summary, payload_json, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sensor_key, model[:120], sensor_id[:64], channel[:32], category[:32],
                        int(freq_hz), protocol[:32], modulation[:32], rssi_db, snr_db,
                        summary[:240], payload_json[:8000], now, now,
                    ),
                )
                row = conn.execute("SELECT * FROM ism_sensors WHERE sensor_key = ?", (sensor_key,)).fetchone()
            return dict(row)

    def get_ignored_discovery_freqs(self) -> List[int]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT freq_hz FROM discovered_signals WHERE status = 'ignored'"
            ).fetchall()
            return [int(r["freq_hz"]) for r in rows]

    def get_rfi_discovery_freqs(self) -> List[int]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT freq_hz FROM discovered_signals WHERE status = 'rfi'"
            ).fetchall()
            return [int(r["freq_hz"]) for r in rows]

    def get_active_discovery_freqs(self) -> List[int]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT freq_hz FROM discovered_signals WHERE status = 'new'"
            ).fetchall()
            return [int(r["freq_hz"]) for r in rows]

    def get_due_schedules(self) -> List[Dict[str, Any]]:
        now = utc_now_iso()
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_recordings
                WHERE enabled = 1 AND status = 'scheduled' AND start_at <= ?
                ORDER BY start_at ASC
                """,
                (now,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_schedule(self, sched_id: int) -> Optional[Dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_recordings WHERE id = ?", (int(sched_id),)
            ).fetchone()
            return dict(row) if row else None

    def get_device_by_id(self, device_id: int) -> Optional[Dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM devices WHERE id = ?", (int(device_id),)).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["device_settings"] = json.loads(d.get("device_settings") or "{}")
            except Exception:
                d["device_settings"] = {}
            return d

    def get_channel_by_id(self, channel_id: int) -> Optional[Dict[str, Any]]:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (int(channel_id),)).fetchone()
            return dict(row) if row else None

    def update_schedule(
        self,
        sched_id: int,
        status: Optional[str] = None,
        start_at: Optional[str] = None,
        last_run_at: Optional[str] = None,
        last_filename: Optional[str] = None,
        last_error: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        now = utc_now_iso()
        sets = ["updated_at = ?"]
        params: List[Any] = [now]
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if start_at is not None:
            sets.append("start_at = ?")
            params.append(start_at)
        if last_run_at is not None:
            sets.append("last_run_at = ?")
            params.append(last_run_at)
        if last_filename is not None:
            sets.append("last_filename = ?")
            params.append(last_filename)
        if last_error is not None:
            sets.append("last_error = ?")
            params.append(last_error)
        params.append(int(sched_id))
        with self.connection() as conn:
            conn.execute(
                f"UPDATE scheduled_recordings SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            row = conn.execute(
                "SELECT * FROM scheduled_recordings WHERE id = ?", (int(sched_id),)
            ).fetchone()
            return dict(row) if row else None

    def reset_stale_active_schedules(self) -> None:
        now = utc_now_iso()
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE scheduled_recordings
                SET status = 'scheduled', updated_at = ?
                WHERE status = 'active'
                """,
                (now,),
            )
