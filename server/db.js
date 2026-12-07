'use strict';

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const Database = require('better-sqlite3');

const DEFAULT_ADMIN_USER = String(process.env.CIVICMESH_ADMIN_USER || 'admin').trim() || 'admin';
const DEFAULT_ADMIN_PASSWORD = String(process.env.CIVICMESH_ADMIN_PASSWORD || 'civicmesh');

function hashPassword(password) {
  const salt = crypto.randomBytes(16).toString('hex');
  const key = crypto.scryptSync(String(password), salt, 64).toString('hex');
  return `scrypt:${salt}:${key}`;
}

function verifyPassword(password, stored) {
  if (!stored || typeof stored !== 'string') return false;
  const parts = stored.split(':');
  if (parts.length !== 3 || parts[0] !== 'scrypt') return false;
  const [, salt, hexKey] = parts;
  try {
    const derived = crypto.scryptSync(String(password), salt, 64);
    const expected = Buffer.from(hexKey, 'hex');
    if (derived.length !== expected.length) return false;
    return crypto.timingSafeEqual(derived, expected);
  } catch {
    return false;
  }
}

const APP_ROOT = path.resolve(__dirname, '..');
const DEFAULT_DB_PATH = process.env.CIVICMESH_DB_PATH || path.join(APP_ROOT, 'data', 'civicmesh.db');

const SCHEMA_SQL = `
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
    detected_mode TEXT DEFAULT NULL,
    detected_detail TEXT DEFAULT NULL,
    detected_ctcss_hz REAL DEFAULT NULL,
    detected_confidence INTEGER DEFAULT NULL,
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

CREATE TABLE IF NOT EXISTS ism_sensors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sensor_key TEXT NOT NULL UNIQUE,
    model TEXT NOT NULL,
    sensor_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'sensor',
    freq_hz INTEGER NOT NULL DEFAULT 433920000,
    protocol TEXT NOT NULL DEFAULT '',
    modulation TEXT NOT NULL DEFAULT '',
    hit_count INTEGER NOT NULL DEFAULT 1,
    last_rssi_db REAL DEFAULT NULL,
    last_snr_db REAL DEFAULT NULL,
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ism_last_seen ON ism_sensors(last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_ism_category ON ism_sensors(category);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS unique_viewers (
    viewer_key TEXT PRIMARY KEY,
    ip TEXT NOT NULL DEFAULT '',
    last_username TEXT DEFAULT NULL,
    visit_count INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
`;

const DEFAULT_SETTINGS = {
  whisper_model: 'small.en',
  whisper_compute_device: 'auto',
  whisper_compute_type: 'int8',
  whisper_remote_url: '',
  whisper_initial_prompt:
    'Yamhill County, McMinnville, OSP, Oregon State Police, Grand Ronde, Newberg, Dundee, Sheridan, Willamina, Amity, Lafayette, Dayton, Carlton, YCOM, dispatch, copy, 10-4, Code 3, medic, engine, sheriff, fire',
  whisper_min_snr_db: '10.0',
  squelch_global_offset_db: '0.0',
  pre_trigger_ms: '250',
  min_transmission_ms: '1200',
  max_transmission_sec: '180',
  audio_bitrate_kbps: '48',
  usable_passband_ratio: '0.82',
  sdrplay_passband_ratio: '0.92',
  window_dwell_ms: '1500',
  discovery_start_hz: '150000000',
  discovery_end_hz: '174000000',
  discovery_step_hz: '12500',
  discovery_threshold_db: '11.0',
  discovery_dwell_ms: '45',
  discovery_modulation: 'nfm',
  discovery_ignore_known: '1',
  discovery_rfi_gatekeeper: '1',
};

const SEED_CHANNELS = [
  // UHF Cluster (453.2625 - 460.5250 MHz, 7.2625 MHz span -> parked on RSPduo @ 8 MS/s)
  { freq_hz: 453262500, label: 'Yamhill_Fire_Disp', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 453500000, label: 'McMinnville_Fire', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 453675000, label: 'YCOM_Law_1', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 453850000, label: 'Sheridan_Fire', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 460150000, label: 'Yamhill_SO_Disp', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 460325000, label: 'Newberg_PD', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 460525000, label: 'McMinnville_PD', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  // VHF OSP Core (154.6875 - 156.2250 MHz, 1.5375 MHz span -> parked on RTL-SDR @ 2.048 MS/s)
  { freq_hz: 154687500, label: 'OSP_Salem', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 154920000, label: 'OSP_McMinnville', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 155475000, label: 'OSP_Car2Car', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 155865000, label: 'Grand_Ronde_Ops', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  { freq_hz: 156225000, label: 'Yamhill_VHF_Tac', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 1, cw_filter: 1 },
  // VHF Outliers (seeded disabled so single RTL-SDR stays parked; enable for 2nd RTL-SDR or window-scan)
  { freq_hz: 151190000, label: 'ODF_Forestry_VHF', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 0, cw_filter: 1 },
  { freq_hz: 158250000, label: 'Sheridan_VHF_Outlier', modulation: 'nfm', bandwidth_hz: 12500, squelch_open_db: 10.0, squelch_close_db: 6.0, hangtime_ms: 1200, enabled: 0, cw_filter: 1 },
];

function nowIso() {
  return new Date().toISOString();
}

function safeJsonParse(str, fallback = null) {
  if (!str) return fallback;
  try {
    return JSON.parse(str);
  } catch {
    return fallback;
  }
}

const VALID_MODULATIONS = [
  'nfm', 'fm', 'wfm', 'am', 'usb', 'lsb', 'cw', 'pocsag', 'aprs', 'eas',
  'dmr', 'p25', 'nxdn48', 'nxdn96', 'nxdn', 'ysf', 'dstar', 'digital',
  'lora', 'meshtastic', 'meshcore', 'lorawan', 'cdp',
  'ism', 'rtl_433',
];

function normalizeModulation(v) {
  const m = String(v || 'nfm').toLowerCase().trim();
  if (m === 'nxdn') return 'nxdn48';
  if (m === 'rtl_433') return 'ism';
  return VALID_MODULATIONS.includes(m) ? m : 'nfm';
}

function normalizeCtcss(v) {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  if (!Number.isFinite(n) || n < 60 || n > 260) return null;
  return Math.round(n * 10) / 10;
}

class CivicMeshDB {
  constructor(dbPath = DEFAULT_DB_PATH) {
    this.dbPath = dbPath;
    fs.mkdirSync(path.dirname(path.resolve(dbPath)), { recursive: true });
    this.db = new Database(dbPath, { timeout: 5000 });
    this.db.pragma('journal_mode = WAL');
    this.db.pragma('synchronous = NORMAL');
    this.db.pragma('foreign_keys = ON');
    this.db.pragma('busy_timeout = 5000');
    this.init();
  }

  init() {
    this.db.exec(SCHEMA_SQL);
    // Safe auto-migration for existing databases
    const chCols = new Set(this.db.prepare('PRAGMA table_info(channels)').all().map((c) => c.name));
    if (!chCols.has('whisper_prompt')) {
      this.db.exec("ALTER TABLE channels ADD COLUMN whisper_prompt TEXT NOT NULL DEFAULT ''");
    }
    if (!chCols.has('group_name')) {
      this.db.exec("ALTER TABLE channels ADD COLUMN group_name TEXT NOT NULL DEFAULT ''");
    }
    if (!chCols.has('ctcss_hz')) {
      this.db.exec('ALTER TABLE channels ADD COLUMN ctcss_hz REAL DEFAULT NULL');
    }
    if (!chCols.has('invert_polarity')) {
      this.db.exec('ALTER TABLE channels ADD COLUMN invert_polarity INTEGER NOT NULL DEFAULT 0');
    }
    const txCols = new Set(this.db.prepare('PRAGMA table_info(transcriptions)').all().map((c) => c.name));
    if (!txCols.has('metadata_json')) {
      this.db.exec('ALTER TABLE transcriptions ADD COLUMN metadata_json TEXT DEFAULT NULL');
    }
    const discCols = new Set(this.db.prepare('PRAGMA table_info(discovered_signals)').all().map((c) => c.name));
    if (!discCols.has('detected_mode')) {
      this.db.exec('ALTER TABLE discovered_signals ADD COLUMN detected_mode TEXT DEFAULT NULL');
    }
    if (!discCols.has('detected_detail')) {
      this.db.exec('ALTER TABLE discovered_signals ADD COLUMN detected_detail TEXT DEFAULT NULL');
    }
    if (!discCols.has('detected_ctcss_hz')) {
      this.db.exec('ALTER TABLE discovered_signals ADD COLUMN detected_ctcss_hz REAL DEFAULT NULL');
    }
    if (!discCols.has('detected_confidence')) {
      this.db.exec('ALTER TABLE discovered_signals ADD COLUMN detected_confidence INTEGER DEFAULT NULL');
    }
    if (!discCols.has('site_info_json')) {
      this.db.exec('ALTER TABLE discovered_signals ADD COLUMN site_info_json TEXT DEFAULT NULL');
    }
    const insSetting = this.db.prepare('INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)');
    for (const [k, v] of Object.entries(DEFAULT_SETTINGS)) {
      insSetting.run(k, String(v));
    }

    // Seed default Yamhill/OSP channels only on brand-new empty DB
    const chCount = this.db.prepare('SELECT COUNT(*) AS cnt FROM channels').get().cnt;
    if (chCount === 0) {
      const now = nowIso();
      const insCh = this.db.prepare(`
        INSERT INTO channels (
          freq_hz, label, modulation, bandwidth_hz,
          squelch_open_db, squelch_close_db, hangtime_ms,
          enabled, preferred_device_id, cw_filter, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
      `);
      const tx = this.db.transaction((rows) => {
        for (const c of rows) {
          insCh.run(
            c.freq_hz,
            c.label,
            c.modulation,
            c.bandwidth_hz,
            c.squelch_open_db,
            c.squelch_close_db,
            c.hangtime_ms,
            c.enabled,
            c.cw_filter,
            now,
            now
          );
        }
      });
      tx(SEED_CHANNELS);
    }

    // Safe idempotent startup migration:
    // 1) Raise Silke% squelch to 18.0/12.0 when on old 10.0-12.0 default OR transitioning off legacy 'nxdn'
    //    (preserving any user-customized value above 12.0 on already-migrated nxdn48 channels).
    // 2) Migrate legacy 'nxdn' and Silke% channels to 'nxdn48' (6.25 kHz NEXEDGE 4800).
    const nowMig = nowIso();
    this.db
      .prepare(`
        UPDATE channels
        SET squelch_open_db = 18.0,
            squelch_close_db = 12.0,
            updated_at = ?
        WHERE label LIKE 'Silke%'
          AND (squelch_open_db <= 12.0 OR LOWER(modulation) = 'nxdn')
      `)
      .run(nowMig);
    this.db
      .prepare(`
        UPDATE channels
        SET modulation = 'nxdn48',
            bandwidth_hz = CASE WHEN bandwidth_hz = 12500 THEN 6250 ELSE bandwidth_hz END,
            updated_at = ?
        WHERE LOWER(modulation) = 'nxdn'
           OR (label LIKE 'Silke%' AND LOWER(modulation) != 'nxdn48')
      `)
      .run(nowMig);

    // Purge expired auth sessions & seed default admin user on first boot
    this.db.prepare('DELETE FROM sessions WHERE expires_at < ?').run(nowMig);
    const userCount = this.db.prepare('SELECT COUNT(*) AS cnt FROM users').get().cnt;
    if (userCount === 0) {
      this.db
        .prepare(`
          INSERT INTO users (username, password_hash, role, created_at, updated_at)
          VALUES (?, ?, 'admin', ?, ?)
        `)
        .run(DEFAULT_ADMIN_USER, hashPassword(DEFAULT_ADMIN_PASSWORD), nowMig, nowMig);
      console.log(`[Auth] Seeded default admin account "${DEFAULT_ADMIN_USER}"`);
    }
  }

  // ---- Devices ----
  listDevices() {
    return this.db
      .prepare('SELECT * FROM devices ORDER BY id ASC')
      .all()
      .map((d) => ({
        ...d,
        device_settings: safeJsonParse(d.device_settings, {}),
        assigned_window: safeJsonParse(d.assigned_window_json, null),
      }));
  }

  getDevice(id) {
    const d = this.db.prepare('SELECT * FROM devices WHERE id = ?').get(id);
    if (!d) return null;
    return {
      ...d,
      device_settings: safeJsonParse(d.device_settings, {}),
      assigned_window: safeJsonParse(d.assigned_window_json, null),
    };
  }

  updateDevice(id, patch) {
    const existing = this.getDevice(id);
    if (!existing) return null;

    const allowed = ['label', 'enabled', 'role', 'sample_rate', 'gain', 'agc', 'antenna', 'device_settings'];
    const sets = [];
    const params = [];
    for (const key of allowed) {
      if (patch[key] !== undefined) {
        if (key === 'device_settings') {
          sets.push('device_settings = ?');
          params.push(typeof patch[key] === 'string' ? patch[key] : JSON.stringify(patch[key] || {}));
        } else if (key === 'enabled' || key === 'agc') {
          sets.push(`${key} = ?`);
          params.push(patch[key] ? 1 : 0);
        } else if (key === 'sample_rate') {
          sets.push('sample_rate = ?');
          params.push(Math.max(250000, Math.round(Number(patch[key]))));
        } else if (key === 'gain') {
          sets.push('gain = ?');
          params.push(Number(patch[key]));
        } else {
          sets.push(`${key} = ?`);
          params.push(String(patch[key]));
        }
      }
    }
    if (sets.length === 0) return existing;
    sets.push('updated_at = ?');
    params.push(nowIso(), id);
    this.db.prepare(`UPDATE devices SET ${sets.join(', ')} WHERE id = ?`).run(...params);
    return this.getDevice(id);
  }

  deleteDevice(id) {
    return this.db.prepare('DELETE FROM devices WHERE id = ?').run(id).changes > 0;
  }

  // ---- Channels ----
  listChannels() {
    return this.db.prepare('SELECT * FROM channels ORDER BY freq_hz ASC, id ASC').all();
  }

  getChannel(id) {
    return this.db.prepare('SELECT * FROM channels WHERE id = ?').get(id) || null;
  }

  createChannel(data) {
    const now = nowIso();
    const freqHz = Math.round(Number(data.freq_hz));
    if (!Number.isFinite(freqHz) || freqHz < 100000) {
      throw new Error('Invalid freq_hz (must be >= 100000 Hz)');
    }
    const label = String(data.label || '').trim() || `CH_${(freqHz / 1e6).toFixed(4)}`;
    const modulation = normalizeModulation(data.modulation);
    const defaultBwMap = {
      wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000,
      meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000,
      nxdn48: 6250, nxdn96: 12500, dmr: 12500, p25: 12500, ysf: 12500, dstar: 12500, digital: 12500,
    };
    const isNxdn = modulation === 'nxdn48' || modulation === 'nxdn96';
    const bandwidthHz = Math.max(2000, Math.min(500000, Math.round(Number(data.bandwidth_hz || defaultBwMap[modulation] || 12500))));
    const sqOpen = Number(data.squelch_open_db ?? (isNxdn ? 16.0 : 10.0));
    const sqClose = Number(data.squelch_close_db ?? (isNxdn ? 10.0 : 6.0));
    const hangMs = Math.max(100, Math.min(10000, Math.round(Number(data.hangtime_ms ?? 1200))));
    const enabled = data.enabled === undefined ? 1 : data.enabled ? 1 : 0;
    const prefDev = data.preferred_device_id ? Number(data.preferred_device_id) : null;
    const cwFilter = data.cw_filter === undefined ? 1 : data.cw_filter ? 1 : 0;
    const invertPolarity = (data.invert_polarity ?? data.invert) ? 1 : 0;
    const whisperPrompt = String(data.whisper_prompt || '').trim();
    const groupName = String(data.group_name ?? data.group ?? '').trim();
    const ctcssHz = normalizeCtcss(data.ctcss_hz);

    const info = this.db
      .prepare(`
        INSERT INTO channels (
          freq_hz, label, modulation, bandwidth_hz,
          squelch_open_db, squelch_close_db, hangtime_ms,
          enabled, preferred_device_id, cw_filter, invert_polarity, whisper_prompt, group_name, ctcss_hz, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      `)
      .run(freqHz, label, modulation, bandwidthHz, sqOpen, sqClose, hangMs, enabled, prefDev, cwFilter, invertPolarity, whisperPrompt, groupName, ctcssHz, now, now);

    return this.getChannel(info.lastInsertRowid);
  }

  updateChannel(id, patch) {
    const existing = this.getChannel(id);
    if (!existing) return null;

    const fields = {
      freq_hz: (v) => Math.round(Number(v)),
      label: (v) => String(v).trim(),
      modulation: (v) => normalizeModulation(v),
      bandwidth_hz: (v) => Math.max(2000, Math.min(250000, Math.round(Number(v)))),
      squelch_open_db: (v) => Number(v),
      squelch_close_db: (v) => Number(v),
      hangtime_ms: (v) => Math.max(100, Math.min(10000, Math.round(Number(v)))),
      enabled: (v) => (v ? 1 : 0),
      preferred_device_id: (v) => (v === null || v === '' ? null : Number(v)),
      cw_filter: (v) => (v ? 1 : 0),
      invert_polarity: (v) => (v ? 1 : 0),
      whisper_prompt: (v) => String(v ?? '').trim(),
      group_name: (v) => String(v ?? '').trim(),
      ctcss_hz: (v) => normalizeCtcss(v),
    };

    const normalizedPatch = { ...patch };
    if (normalizedPatch.invert_polarity === undefined && normalizedPatch.invert !== undefined) {
      normalizedPatch.invert_polarity = normalizedPatch.invert;
    }

    const sets = [];
    const params = [];
    for (const [k, coerce] of Object.entries(fields)) {
      if (normalizedPatch[k] !== undefined) {
        sets.push(`${k} = ?`);
        params.push(coerce(normalizedPatch[k]));
      }
    }
    if (sets.length === 0) return existing;
    sets.push('updated_at = ?');
    params.push(nowIso(), id);
    this.db.prepare(`UPDATE channels SET ${sets.join(', ')} WHERE id = ?`).run(...params);
    return this.getChannel(id);
  }

  bulkUpdateChannels(ids, patch) {
    if (!Array.isArray(ids) || ids.length === 0) return 0;
    const numIds = ids.map((x) => Number(x)).filter((x) => Number.isInteger(x) && x > 0);
    if (!numIds.length) return 0;

    const fields = {
      modulation: (v) => normalizeModulation(v),
      bandwidth_hz: (v) => Math.max(2000, Math.min(250000, Math.round(Number(v)))),
      squelch_open_db: (v) => Number(v),
      squelch_close_db: (v) => Number(v),
      hangtime_ms: (v) => Math.max(100, Math.min(10000, Math.round(Number(v)))),
      enabled: (v) => (v ? 1 : 0),
      preferred_device_id: (v) => (v === null || v === '' ? null : Number(v)),
      cw_filter: (v) => (v ? 1 : 0),
      invert_polarity: (v) => (v ? 1 : 0),
      whisper_prompt: (v) => String(v ?? '').trim(),
      group_name: (v) => String(v ?? '').trim(),
      ctcss_hz: (v) => normalizeCtcss(v),
    };

    const normalizedPatch = { ...patch };
    if (normalizedPatch.invert_polarity === undefined && normalizedPatch.invert !== undefined) {
      normalizedPatch.invert_polarity = normalizedPatch.invert;
    }

    const sets = [];
    const params = [];
    for (const [k, coerce] of Object.entries(fields)) {
      if (normalizedPatch[k] !== undefined) {
        sets.push(`${k} = ?`);
        params.push(coerce(normalizedPatch[k]));
      }
    }
    if (sets.length === 0) return 0;
    sets.push('updated_at = ?');
    params.push(nowIso());

    const placeholders = numIds.map(() => '?').join(',');
    const info = this.db
      .prepare(`UPDATE channels SET ${sets.join(', ')} WHERE id IN (${placeholders})`)
      .run(...params, ...numIds);
    return info.changes;
  }

  deleteChannel(id) {
    return this.db.prepare('DELETE FROM channels WHERE id = ?').run(id).changes > 0;
  }

  importChannels(rows, mode = 'ignore') {
    const overwrite = String(mode).toLowerCase() === 'overwrite';
    const validDevIds = new Set(this.db.prepare('SELECT id FROM devices').all().map((d) => Number(d.id)));
    const existingList = this.listChannels();
    let created = 0;
    let updated = 0;
    let skipped = 0;
    const errors = [];

    const runTx = this.db.transaction(() => {
      for (let idx = 0; idx < rows.length; idx++) {
        const raw = rows[idx];
        try {
          const freqHz = Math.round(Number(raw.freq_hz));
          if (!Number.isFinite(freqHz) || freqHz < 100000) {
            errors.push(`Row ${idx + 2}: invalid frequency`);
            continue;
          }
          const normMod = normalizeModulation(raw.modulation);
          const isNxdnImp = normMod === 'nxdn48' || normMod === 'nxdn96';
          const clean = {
            freq_hz: freqHz,
            label: String(raw.label || '').trim() || `CH_${(freqHz / 1e6).toFixed(4)}`,
            modulation: normMod,
            bandwidth_hz: raw.bandwidth_hz !== undefined && raw.bandwidth_hz !== '' ? Number(raw.bandwidth_hz) : (normMod === 'nxdn48' ? 6250 : 12500),
            squelch_open_db: raw.squelch_open_db !== undefined && raw.squelch_open_db !== '' ? Number(raw.squelch_open_db) : (isNxdnImp ? 16.0 : 10.0),
            squelch_close_db: raw.squelch_close_db !== undefined && raw.squelch_close_db !== '' ? Number(raw.squelch_close_db) : (isNxdnImp ? 10.0 : 6.0),
            hangtime_ms: raw.hangtime_ms !== undefined && raw.hangtime_ms !== '' ? Number(raw.hangtime_ms) : 1200,
            enabled: raw.enabled !== undefined && raw.enabled !== '' ? (String(raw.enabled).toLowerCase() === '0' || String(raw.enabled).toLowerCase() === 'false' ? 0 : 1) : 1,
            cw_filter: raw.cw_filter !== undefined && raw.cw_filter !== '' ? (String(raw.cw_filter).toLowerCase() === '0' || String(raw.cw_filter).toLowerCase() === 'false' ? 0 : 1) : 1,
            invert_polarity: (raw.invert_polarity ?? raw.invert) !== undefined && (raw.invert_polarity ?? raw.invert) !== '' ? (String(raw.invert_polarity ?? raw.invert).toLowerCase() === '1' || String(raw.invert_polarity ?? raw.invert).toLowerCase() === 'true' ? 1 : 0) : 0,
            preferred_device_id:
              raw.preferred_device_id !== undefined && raw.preferred_device_id !== '' && validDevIds.has(Number(raw.preferred_device_id))
                ? Number(raw.preferred_device_id)
                : null,
            whisper_prompt: raw.whisper_prompt !== undefined ? String(raw.whisper_prompt).trim() : '',
            group_name: raw.group_name !== undefined ? String(raw.group_name).trim() : (raw.group !== undefined ? String(raw.group).trim() : ''),
            ctcss_hz: normalizeCtcss(raw.ctcss_hz),
          };

          const existing = existingList.find((c) => Math.abs(c.freq_hz - freqHz) <= 500);
          if (existing) {
            if (overwrite) {
              const upd = this.updateChannel(existing.id, clean);
              Object.assign(existing, upd);
              updated++;
            } else {
              skipped++;
            }
          } else {
            const ins = this.createChannel(clean);
            existingList.push(ins);
            created++;
          }
        } catch (err) {
          errors.push(`Row ${idx + 2}: ${err.message}`);
        }
      }
    });

    runTx();
    return { created, updated, skipped, errors };
  }

  // ---- Transcriptions ----
  listTranscriptions({ search = '', label = '', status = '', limit = 100, offset = 0 } = {}) {
    const where = [];
    const params = [];

    if (search) {
      where.push('(transcript LIKE ? OR label LIKE ? OR filename LIKE ? OR CAST(freq_hz AS TEXT) LIKE ?)');
      const pat = `%${search}%`;
      params.push(pat, pat, pat, pat);
    }
    if (label) {
      where.push('(label = ? OR label LIKE ?)');
      params.push(label, `${label} [%`);
    }
    if (status) {
      where.push('status = ?');
      params.push(status);
    }

    const whereSql = where.length ? `WHERE ${where.join(' AND ')}` : '';
    const safeLimit = Math.max(1, Math.min(500, Number(limit) || 100));
    const safeOffset = Math.max(0, Number(offset) || 0);

    const total = this.db
      .prepare(`SELECT COUNT(*) AS cnt FROM transcriptions ${whereSql}`)
      .get(...params).cnt;

    const items = this.db
      .prepare(
        `SELECT * FROM transcriptions ${whereSql} ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?`
      )
      .all(...params, safeLimit, safeOffset)
      .map((r) => ({
        ...r,
        metadata: safeJsonParse(r.metadata_json, null),
      }));

    return { total, items };
  }

  getTranscription(id) {
    const row = this.db.prepare('SELECT * FROM transcriptions WHERE id = ?').get(id);
    if (!row) return null;
    return {
      ...row,
      metadata: safeJsonParse(row.metadata_json, null),
    };
  }

  deleteTranscriptions(ids, recordingsDir) {
    if (!Array.isArray(ids) || ids.length === 0) return 0;
    const numIds = ids.map((x) => Number(x)).filter((x) => Number.isInteger(x));
    if (!numIds.length) return 0;

    const placeholders = numIds.map(() => '?').join(',');
    const rows = this.db
      .prepare(`SELECT id, filename FROM transcriptions WHERE id IN (${placeholders})`)
      .all(...numIds);

    for (const r of rows) {
      if (r.filename && recordingsDir) {
        const fp = path.join(recordingsDir, path.basename(r.filename));
        try {
          if (fs.existsSync(fp)) fs.unlinkSync(fp);
        } catch {
          // ignore unlink errors
        }
      }
    }

    const info = this.db
      .prepare(`DELETE FROM transcriptions WHERE id IN (${placeholders})`)
      .run(...numIds);
    return info.changes;
  }

  // ---- Discovery Signals ----
  listDiscoveredSignals({ status = '', showIgnored = false, showRfi = false, sort = 'last_seen', limit = 250 } = {}) {
    // Clean up any legacy 'promoted' rows so promoted frequencies stay removed from discovery
    this.db.prepare("DELETE FROM discovered_signals WHERE status = 'promoted'").run();

    const where = [];
    const params = [];
    if (status && status !== 'all') {
      where.push('status = ?');
      params.push(status);
    } else {
      if (!showIgnored) where.push("status != 'ignored'");
      if (!showRfi) where.push("status != 'rfi'");
    }
    const whereSql = where.length ? `WHERE ${where.join(' AND ')}` : '';
    const orderMap = {
      last_seen: 'last_seen_at DESC',
      hits: 'hit_count DESC, peak_snr_db DESC',
      snr: 'peak_snr_db DESC, hit_count DESC',
      freq: 'freq_hz ASC',
    };
    const orderSql = orderMap[sort] || 'last_seen_at DESC';
    const safeLimit = Math.max(1, Math.min(1000, Number(limit) || 250));

    const signals = this.db
      .prepare(`SELECT * FROM discovered_signals ${whereSql} ORDER BY ${orderSql} LIMIT ?`)
      .all(...params, safeLimit);

    // Annotate whether frequency matches any configured channel (+/- 6.25 kHz)
    const chs = this.listChannels();
    return signals.map((s) => {
      const match = chs.find((c) => Math.abs(c.freq_hz - s.freq_hz) <= 6250);
      return {
        ...s,
        site_info: safeJsonParse(s.site_info_json, null),
        known_channel_id: match ? match.id : null,
        known_channel_label: match ? match.label : null,
      };
    });
  }

  countIgnoredDiscoveredSignals() {
    const row = this.db
      .prepare("SELECT COUNT(*) AS cnt FROM discovered_signals WHERE status = 'ignored'")
      .get();
    return row ? Number(row.cnt || 0) : 0;
  }

  countRfiDiscoveredSignals() {
    const row = this.db
      .prepare("SELECT COUNT(*) AS cnt FROM discovered_signals WHERE status = 'rfi'")
      .get();
    return row ? Number(row.cnt || 0) : 0;
  }

  deleteDiscoveredSignalsNearFreq(freqHz, toleranceHz = 6250) {
    const f = Math.round(Number(freqHz));
    if (!Number.isFinite(f)) return 0;
    return this.db
      .prepare('DELETE FROM discovered_signals WHERE ABS(freq_hz - ?) <= ?')
      .run(f, Math.round(Number(toleranceHz) || 6250)).changes;
  }

  updateDiscoveredDetection(freqHz, { detected_mode, detected_detail, detected_ctcss_hz, detected_confidence } = {}) {
    const f = Math.round(Number(freqHz));
    if (!Number.isFinite(f)) return 0;
    const mode = detected_mode && VALID_MODULATIONS.includes(String(detected_mode).toLowerCase())
      ? String(detected_mode).toLowerCase()
      : null;
    if (!mode) return 0;
    const detail = detected_detail ? String(detected_detail).slice(0, 120) : null;
    const ctcss = normalizeCtcss(detected_ctcss_hz);
    const conf = Number.isFinite(Number(detected_confidence))
      ? Math.max(0, Math.min(100, Math.round(Number(detected_confidence))))
      : null;
    return this.db
      .prepare(
        `UPDATE discovered_signals
         SET detected_mode = ?,
             detected_detail = COALESCE(?, detected_detail),
             detected_ctcss_hz = COALESCE(?, detected_ctcss_hz),
             detected_confidence = COALESCE(?, detected_confidence)
         WHERE ABS(freq_hz - ?) <= 12500`
      )
      .run(mode, detail, ctcss, conf, f).changes;
  }

  getDiscoveredSignal(id) {
    return this.db.prepare('SELECT * FROM discovered_signals WHERE id = ?').get(id) || null;
  }

  updateDiscoveredSignal(id, patch) {
    const existing = this.getDiscoveredSignal(id);
    if (!existing) return null;
    const sets = [];
    const params = [];
    if (patch.status !== undefined && ['new', 'promoted', 'ignored', 'rfi'].includes(patch.status)) {
      sets.push('status = ?');
      params.push(patch.status);
    }
    if (patch.notes !== undefined) {
      sets.push('notes = ?');
      params.push(String(patch.notes));
    }
    if (!sets.length) return existing;
    params.push(id);
    this.db.prepare(`UPDATE discovered_signals SET ${sets.join(', ')} WHERE id = ?`).run(...params);
    return this.getDiscoveredSignal(id);
  }

  deleteDiscoveredSignal(id) {
    return this.db.prepare('DELETE FROM discovered_signals WHERE id = ?').run(id).changes > 0;
  }

  clearDiscoveredSignals({ keepIgnored = true } = {}) {
    if (keepIgnored) {
      return this.db.prepare("DELETE FROM discovered_signals WHERE status != 'ignored'").run().changes;
    }
    return this.db.prepare('DELETE FROM discovered_signals').run().changes;
  }

  // ---- Scheduled Recordings ----
  listSchedules() {
    return this.db
      .prepare(`
        SELECT s.*,
               d.label AS device_label,
               d.driver AS device_driver,
               c.label AS channel_label,
               c.freq_hz AS channel_freq_hz,
               c.modulation AS channel_modulation,
               c.group_name AS channel_group
        FROM scheduled_recordings s
        LEFT JOIN devices d ON d.id = s.device_id
        LEFT JOIN channels c ON c.id = s.channel_id
        ORDER BY
          CASE s.status WHEN 'active' THEN 0 WHEN 'scheduled' THEN 1 ELSE 2 END,
          s.start_at ASC
      `)
      .all();
  }

  getSchedule(id) {
    return (
      this.db
        .prepare(`
          SELECT s.*,
                 d.label AS device_label,
                 d.driver AS device_driver,
                 c.label AS channel_label,
                 c.freq_hz AS channel_freq_hz,
                 c.modulation AS channel_modulation,
                 c.group_name AS channel_group
          FROM scheduled_recordings s
          LEFT JOIN devices d ON d.id = s.device_id
          LEFT JOIN channels c ON c.id = s.channel_id
          WHERE s.id = ?
        `)
        .get(id) || null
    );
  }

  createSchedule(data) {
    const devId = Number(data.device_id);
    const chId = Number(data.channel_id);
    if (!this.getDevice(devId)) throw new Error('Selected SDR device not found');
    const ch = this.getChannel(chId);
    if (!ch) throw new Error('Selected preset channel not found');

    const startDate = new Date(data.start_at);
    if (Number.isNaN(startDate.getTime())) throw new Error('Invalid start_at date/time');

    const name = String(data.name || '').trim() || `Scheduled ${ch.label}`;
    const durationSec = Math.max(10, Math.min(86400, Math.round(Number(data.duration_sec || 1800))));
    const deadAirSec = Math.max(0, Math.min(7200, Math.round(Number(data.dead_air_sec || 0))));
    const recurrence = ['once', 'daily', 'weekly'].includes(String(data.recurrence || 'once').toLowerCase())
      ? String(data.recurrence || 'once').toLowerCase()
      : 'once';
    const transcribe = data.transcribe === undefined ? 1 : data.transcribe ? 1 : 0;
    const enabled = data.enabled === undefined ? 1 : data.enabled ? 1 : 0;
    const now = nowIso();

    const info = this.db
      .prepare(`
        INSERT INTO scheduled_recordings (
          name, device_id, channel_id, start_at, duration_sec, dead_air_sec,
          recurrence, transcribe, enabled, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'scheduled', ?, ?)
      `)
      .run(
        name,
        devId,
        chId,
        startDate.toISOString(),
        durationSec,
        deadAirSec,
        recurrence,
        transcribe,
        enabled,
        now,
        now
      );
    return this.getSchedule(info.lastInsertRowid);
  }

  updateSchedule(id, patch) {
    const existing = this.getSchedule(id);
    if (!existing) return null;

    const sets = [];
    const params = [];
    if (patch.name !== undefined) {
      sets.push('name = ?');
      params.push(String(patch.name).trim());
    }
    if (patch.device_id !== undefined) {
      const devId = Number(patch.device_id);
      if (!this.getDevice(devId)) throw new Error('Selected SDR device not found');
      sets.push('device_id = ?');
      params.push(devId);
    }
    if (patch.channel_id !== undefined) {
      const chId = Number(patch.channel_id);
      if (!this.getChannel(chId)) throw new Error('Selected preset channel not found');
      sets.push('channel_id = ?');
      params.push(chId);
    }
    if (patch.start_at !== undefined) {
      const d = new Date(patch.start_at);
      if (Number.isNaN(d.getTime())) throw new Error('Invalid start_at date/time');
      sets.push('start_at = ?');
      params.push(d.toISOString());
      if (existing.status === 'completed' || existing.status === 'cancelled' || existing.status === 'error') {
        sets.push("status = 'scheduled'");
      }
    }
    if (patch.duration_sec !== undefined) {
      sets.push('duration_sec = ?');
      params.push(Math.max(10, Math.min(86400, Math.round(Number(patch.duration_sec)))));
    }
    if (patch.dead_air_sec !== undefined) {
      sets.push('dead_air_sec = ?');
      params.push(Math.max(0, Math.min(7200, Math.round(Number(patch.dead_air_sec)))));
    }
    if (patch.recurrence !== undefined) {
      const rec = String(patch.recurrence).toLowerCase();
      sets.push('recurrence = ?');
      params.push(['once', 'daily', 'weekly'].includes(rec) ? rec : 'once');
    }
    if (patch.transcribe !== undefined) {
      sets.push('transcribe = ?');
      params.push(patch.transcribe ? 1 : 0);
    }
    if (patch.enabled !== undefined) {
      sets.push('enabled = ?');
      params.push(patch.enabled ? 1 : 0);
    }
    if (patch.status !== undefined && ['scheduled', 'active', 'completed', 'cancelled', 'error'].includes(patch.status)) {
      sets.push('status = ?');
      params.push(patch.status);
    }

    if (!sets.length) return existing;
    sets.push('updated_at = ?');
    params.push(nowIso(), id);
    this.db.prepare(`UPDATE scheduled_recordings SET ${sets.join(', ')} WHERE id = ?`).run(...params);
    return this.getSchedule(id);
  }

  deleteSchedule(id) {
    return this.db.prepare('DELETE FROM scheduled_recordings WHERE id = ?').run(id).changes > 0;
  }

  // ---- ISM / rtl_433 Sensors ----
  listIsmSensors({ search = '', category = '', sort = 'last_seen', limit = 300 } = {}) {
    const where = [];
    const params = [];
    if (category) {
      where.push('category = ?');
      params.push(String(category).toLowerCase());
    }
    if (search) {
      where.push('(model LIKE ? OR sensor_id LIKE ? OR summary LIKE ? OR payload_json LIKE ?)');
      const q = `%${search}%`;
      params.push(q, q, q, q);
    }
    const orderMap = {
      last_seen: 'last_seen_at DESC',
      hits: 'hit_count DESC, last_seen_at DESC',
      model: 'model ASC, sensor_id ASC',
      freq: 'freq_hz ASC, model ASC',
    };
    const orderBy = orderMap[sort] || orderMap.last_seen;
    const sql = `SELECT * FROM ism_sensors ${where.length ? 'WHERE ' + where.join(' AND ') : ''} ORDER BY ${orderBy} LIMIT ?`;
    params.push(Math.max(1, Math.min(1000, Number(limit) || 300)));
    return this.db.prepare(sql).all(...params).map((r) => ({
      ...r,
      payload: safeJsonParse(r.payload_json, {}),
    }));
  }

  deleteIsmSensor(id) {
    return this.db.prepare('DELETE FROM ism_sensors WHERE id = ?').run(id).changes > 0;
  }

  clearIsmSensors() {
    return this.db.prepare('DELETE FROM ism_sensors').run().changes;
  }

  // ---- Users & Auth Sessions ----
  listUsers() {
    return this.db
      .prepare("SELECT id, username, role, created_at, updated_at FROM users ORDER BY CASE role WHEN 'admin' THEN 0 ELSE 1 END, LOWER(username) ASC")
      .all();
  }

  getUser(id) {
    return (
      this.db
        .prepare('SELECT id, username, role, created_at, updated_at FROM users WHERE id = ?')
        .get(Number(id)) || null
    );
  }

  authenticateUser(username, password) {
    const uname = String(username || '').trim();
    if (!uname || !password) return null;
    const row = this.db
      .prepare('SELECT * FROM users WHERE LOWER(username) = LOWER(?)')
      .get(uname);
    if (!row || !verifyPassword(password, row.password_hash)) return null;
    return {
      id: row.id,
      username: row.username,
      role: row.role,
      created_at: row.created_at,
      updated_at: row.updated_at,
    };
  }

  createSession(userId, ttlDays = 30) {
    const token = crypto.randomBytes(32).toString('hex');
    const now = nowIso();
    const expiresAt = new Date(Date.now() + ttlDays * 86400 * 1000).toISOString();
    this.db
      .prepare('INSERT INTO sessions (token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)')
      .run(token, Number(userId), expiresAt, now);
    return { token, expires_at: expiresAt };
  }

  getSessionUser(token) {
    if (!token || typeof token !== 'string') return null;
    const row = this.db
      .prepare(`
        SELECT u.id, u.username, u.role, u.created_at, u.updated_at, s.expires_at
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token = ?
      `)
      .get(token);
    if (!row) return null;
    if (row.expires_at < nowIso()) {
      this.db.prepare('DELETE FROM sessions WHERE token = ?').run(token);
      return null;
    }
    return {
      id: row.id,
      username: row.username,
      role: row.role,
      created_at: row.created_at,
      updated_at: row.updated_at,
    };
  }

  deleteSession(token) {
    if (!token) return false;
    return this.db.prepare('DELETE FROM sessions WHERE token = ?').run(token).changes > 0;
  }

  createUser({ username, password, role = 'user' }) {
    const uname = String(username || '').trim();
    if (!/^[a-zA-Z0-9._-]{2,32}$/.test(uname)) {
      throw new Error('Username must be 2–32 characters (letters, numbers, ., _, -)');
    }
    const pwd = String(password || '');
    if (pwd.length < 4) {
      throw new Error('Password must be at least 4 characters');
    }
    const normRole = String(role || 'user').toLowerCase() === 'admin' ? 'admin' : 'user';
    const existing = this.db.prepare('SELECT id FROM users WHERE LOWER(username) = LOWER(?)').get(uname);
    if (existing) {
      throw new Error(`Username "${uname}" already exists`);
    }
    const now = nowIso();
    const info = this.db
      .prepare('INSERT INTO users (username, password_hash, role, created_at, updated_at) VALUES (?, ?, ?, ?, ?)')
      .run(uname, hashPassword(pwd), normRole, now, now);
    return this.getUser(info.lastInsertRowid);
  }

  updateUser(id, { password, role } = {}) {
    const uid = Number(id);
    const existing = this.getUser(uid);
    if (!existing) return null;

    const sets = [];
    const params = [];
    if (role !== undefined) {
      const nextRole = String(role).toLowerCase() === 'admin' ? 'admin' : 'user';
      if (existing.role === 'admin' && nextRole !== 'admin') {
        const adminCnt = this.db.prepare("SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'").get().cnt;
        if (adminCnt <= 1) {
          throw new Error('Cannot demote the last admin account');
        }
      }
      sets.push('role = ?');
      params.push(nextRole);
    }
    if (password !== undefined && password !== '') {
      const pwd = String(password);
      if (pwd.length < 4) {
        throw new Error('Password must be at least 4 characters');
      }
      sets.push('password_hash = ?');
      params.push(hashPassword(pwd));
    }
    if (!sets.length) return existing;
    sets.push('updated_at = ?');
    params.push(nowIso(), uid);
    this.db.prepare(`UPDATE users SET ${sets.join(', ')} WHERE id = ?`).run(...params);
    return this.getUser(uid);
  }

  changeOwnPassword(userId, currentPassword, newPassword) {
    const uid = Number(userId);
    const row = this.db.prepare('SELECT * FROM users WHERE id = ?').get(uid);
    if (!row) throw new Error('User not found');
    if (!verifyPassword(currentPassword, row.password_hash)) {
      throw new Error('Current password is incorrect');
    }
    const pwd = String(newPassword || '');
    if (pwd.length < 4) {
      throw new Error('New password must be at least 4 characters');
    }
    this.db
      .prepare('UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?')
      .run(hashPassword(pwd), nowIso(), uid);
    return this.getUser(uid);
  }

  deleteUser(id, actorUserId = null) {
    const uid = Number(id);
    const existing = this.getUser(uid);
    if (!existing) return false;
    if (actorUserId != null && Number(actorUserId) === uid) {
      throw new Error('You cannot delete your own logged-in account');
    }
    if (existing.role === 'admin') {
      const adminCnt = this.db.prepare("SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'").get().cnt;
      if (adminCnt <= 1) {
        throw new Error('Cannot delete the last admin account');
      }
    }
    return this.db.prepare('DELETE FROM users WHERE id = ?').run(uid).changes > 0;
  }

  // ---- All-Time Unique Viewers ----
  recordUniqueViewer({ ip = '', username = null } = {}) {
    const cleanIp = String(ip || '').trim();
    const cleanUser = username ? String(username).trim() : null;
    const key = cleanIp && cleanIp !== 'unknown'
      ? `ip:${cleanIp}`
      : (cleanUser ? `user:${cleanUser.toLowerCase()}` : 'ip:unknown');
    const now = nowIso();
    this.db
      .prepare(`
        INSERT INTO unique_viewers (viewer_key, ip, last_username, visit_count, first_seen_at, last_seen_at)
        VALUES (?, ?, ?, 1, ?, ?)
        ON CONFLICT(viewer_key) DO UPDATE SET
          last_username = COALESCE(excluded.last_username, unique_viewers.last_username),
          visit_count = unique_viewers.visit_count + 1,
          last_seen_at = excluded.last_seen_at
      `)
      .run(key, cleanIp, cleanUser, now, now);
    return this.getUniqueViewerCount();
  }

  getUniqueViewerCount() {
    const row = this.db.prepare('SELECT COUNT(*) AS cnt FROM unique_viewers').get();
    return row ? Number(row.cnt || 0) : 0;
  }

  // ---- Settings ----
  getSettings() {
    const rows = this.db.prepare('SELECT key, value FROM settings').all();
    const out = { ...DEFAULT_SETTINGS };
    for (const r of rows) {
      out[r.key] = r.value;
    }
    return out;
  }

  updateSettings(patch) {
    const upsert = this.db.prepare(
      'INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value'
    );
    const tx = this.db.transaction((obj) => {
      for (const [k, v] of Object.entries(obj)) {
        if (v !== undefined && v !== null) {
          upsert.run(String(k), String(v));
        }
      }
    });
    tx(patch);
    return this.getSettings();
  }

  getStats() {
    const devices = this.db.prepare('SELECT COUNT(*) AS total, SUM(CASE WHEN status = \'running\' THEN 1 ELSE 0 END) AS running FROM devices').get();
    const channels = this.db.prepare('SELECT COUNT(*) AS total, SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled FROM channels').get();
    const tx = this.db.prepare(`
      SELECT
        COUNT(*) AS total,
        SUM(CASE WHEN status = 'queued' OR status = 'processing' THEN 1 ELSE 0 END) AS queued,
        SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done,
        SUM(CASE WHEN status = 'filtered_cw' THEN 1 ELSE 0 END) AS filtered_cw
      FROM transcriptions
    `).get();
    return { devices, channels, transcriptions: tx };
  }
}

module.exports = { CivicMeshDB, DEFAULT_SETTINGS, SEED_CHANNELS, DEFAULT_DB_PATH };
