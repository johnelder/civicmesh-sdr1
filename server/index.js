'use strict';

const fs = require('fs');
const http = require('http');
const path = require('path');
const express = require('express');
const { WebSocketServer, WebSocket } = require('ws');
const { CivicMeshDB } = require('./db');
const { WorkerSupervisor } = require('./supervisor');

const APP_ROOT = path.resolve(__dirname, '..');
const PUBLIC_DIR = path.join(APP_ROOT, 'public');
const RECORDINGS_DIR = path.join(APP_ROOT, 'data', 'recordings');
const MODELS_DIR = path.join(APP_ROOT, 'models');
const PORT = Number(process.env.PORT || 3000);
const HOST = process.env.HOST || '0.0.0.0';
const MANAGED_BY_PM2 = process.env.CIVICMESH_MANAGED_BY_PM2 === '1';

fs.mkdirSync(RECORDINGS_DIR, { recursive: true });
fs.mkdirSync(MODELS_DIR, { recursive: true });

const db = new CivicMeshDB();
const supervisor = new WorkerSupervisor({ wsPort: PORT, managedExternally: MANAGED_BY_PM2 });

const app = express();
app.use(express.json({ limit: '5mb' }));
app.use(express.static(PUBLIC_DIR));
app.use('/recordings', express.static(RECORDINGS_DIR, { maxAge: '1h' }));

const server = http.createServer(app);
const wss = new WebSocketServer({ server, path: '/ws' });

const uiClients = new Set();
const uiClientMeta = new Map();
let nextViewerSeq = 1;
const SERVER_STARTED_AT = Date.now();
const SERVER_STARTED_ISO = new Date(SERVER_STARTED_AT).toISOString();
const AUTH_ENABLED = ['1', 'true', 'yes', 'on'].includes(
  String(process.env.CIVICMESH_AUTH_ENABLED || '0').toLowerCase().trim()
);
const SESSION_COOKIE_NAME = 'cm_session';
const SESSION_MAX_AGE_SEC = 30 * 24 * 3600;
console.log(
  AUTH_ENABLED
    ? '[Auth] User authentication ENABLED (CIVICMESH_AUTH_ENABLED=1)'
    : '[Auth] User authentication disabled (personal no-login mode)'
);

function parseCookies(req) {
  const out = {};
  const raw = req && req.headers && req.headers.cookie;
  if (!raw) return out;
  for (const part of String(raw).split(';')) {
    const idx = part.indexOf('=');
    if (idx <= 0) continue;
    const k = part.slice(0, idx).trim();
    const v = part.slice(idx + 1).trim();
    try {
      out[k] = decodeURIComponent(v);
    } catch {
      out[k] = v;
    }
  }
  return out;
}

function getClientIp(req) {
  const xff = req && req.headers && req.headers['x-forwarded-for'];
  const raw = xff ? String(xff).split(',')[0].trim() : (req && req.socket && req.socket.remoteAddress) || '';
  return raw.replace(/^::ffff:/, '') || 'unknown';
}

function getPresencePayload({ includeIp = false } = {}) {
  const viewers = [];
  for (const [ws, meta] of uiClientMeta.entries()) {
    if (ws.readyState !== WebSocket.OPEN) continue;
    viewers.push({
      id: meta.id,
      label: meta.username || 'Guest',
      username: meta.username || null,
      role: meta.role || 'guest',
      ip: includeIp ? meta.ip : null,
      connected_at: meta.connected_at,
    });
  }
  return {
    viewer_count: viewers.length,
    unique_viewers_all_time: db.getUniqueViewerCount(),
    viewers,
    started_at: SERVER_STARTED_ISO,
    uptime_sec: Math.max(0, Math.floor((Date.now() - SERVER_STARTED_AT) / 1000)),
  };
}

function broadcastPresence() {
  const fullPayload = JSON.stringify({ type: 'presence_updated', presence: getPresencePayload({ includeIp: true }) });
  const anonPayload = JSON.stringify({ type: 'presence_updated', presence: getPresencePayload({ includeIp: false }) });
  for (const client of uiClients) {
    if (client.readyState !== WebSocket.OPEN) continue;
    const meta = uiClientMeta.get(client);
    const canSeeIp = !AUTH_ENABLED || Boolean(meta && meta.username);
    client.send(canSeeIp ? fullPayload : anonPayload);
  }
}

let dspSocket = null;
let sttSocket = null;
let latestTelemetry = { timestamp: null, devices: [], channels: [] };
let latestDiscovery = { timestamp: null, active: false, devices: [], spectrum: null };
let latestDiscoveryBinary = null;
let latestDiscoveryListen = { active: false, freq_hz: null, modulation: 'nfm', bandwidth_hz: 12500, device_id: null };
let latestDiscoveryBrowse = { active: false, center_hz: null, vfo_hz: null, start_hz: null, end_hz: null, usable_bw_hz: 0, sample_rate: 0, modulation: 'auto', active_modulation: 'nfm', bandwidth_hz: 12500, audio_enabled: false, device_id: null, device_label: '' };
let latestChannelHold = { active: false, channel_id: null, label: '', freq_hz: null, modulation: '', device_id: null, device_label: '' };

function broadcastUI(payload) {
  const raw = JSON.stringify(payload);
  for (const client of uiClients) {
    if (client.readyState === WebSocket.OPEN) {
      client.send(raw);
    }
  }
}

function broadcastUIBinary(buf) {
  for (const client of uiClients) {
    if (client.readyState === WebSocket.OPEN && client.bufferedAmount < 65536) {
      client.send(buf, { binary: true });
    }
  }
}

function sendToDSP(payload) {
  if (dspSocket && dspSocket.readyState === WebSocket.OPEN) {
    dspSocket.send(JSON.stringify(payload));
    return true;
  }
  return false;
}

function sendToSTT(payload) {
  if (sttSocket && sttSocket.readyState === WebSocket.OPEN) {
    sttSocket.send(JSON.stringify(payload));
    return true;
  }
  return false;
}

function listAvailableModels() {
  const downloaded = new Set();
  try {
    for (const entry of fs.readdirSync(MODELS_DIR)) {
      const m = entry.match(/faster-whisper-(.+)$/);
      if (m) downloaded.add(m[1]);
      else if (fs.statSync(path.join(MODELS_DIR, entry)).isDirectory()) downloaded.add(entry);
    }
  } catch {
    // ignore
  }
  return ['tiny.en', 'base.en', 'small.en', 'medium.en', 'distil-small.en', 'distil-medium.en'].map((name) => ({
    name,
    downloaded: downloaded.has(name),
  }));
}

wss.on('connection', (ws, req) => {
  const url = new URL(req.url || '/ws', `http://${req.headers.host || '127.0.0.1'}`);
  const role = (url.searchParams.get('role') || 'ui').toLowerCase();

  if (role === 'dsp') {
    console.log('[Hub] Python DSP worker connected');
    dspSocket = ws;
    supervisor.markConnected('dsp', true);
    broadcastUI({ type: 'workers_status', workers: supervisor.getStatus() });

    ws.on('message', (data, isBinary) => {
      // Fast-path zero-parse binary relay for 4.1 KB Uint8 discovery spectrum frames ("CMSP")
      if (isBinary) {
        const buf = Buffer.isBuffer(data) ? data : Buffer.from(data);
        if (buf.length >= 48 && buf.readUInt32LE(0) === 0x434d5350) {
          latestDiscoveryBinary = buf;
          broadcastUIBinary(buf);
        }
        return;
      }
      try {
        const msg = JSON.parse(data.toString());
        if (msg.type === 'telemetry') {
          latestTelemetry = msg;
          supervisor.markConnected('dsp', true);
          broadcastUI(msg);
        } else if (msg.type === 'recording_created') {
          broadcastUI(msg);
        } else if (msg.type === 'discovery_meta') {
          latestDiscovery = { ...latestDiscovery, ...msg };
          broadcastUI(msg);
        } else if (msg.type === 'discovery_spectrum') {
          latestDiscovery = msg;
          if (!msg.active) latestDiscoveryBinary = null;
          broadcastUI(msg);
        } else if (msg.type === 'discovery_hit') {
          broadcastUI(msg);
        } else if (msg.type === 'discovery_audio' || msg.type === 'discovery_decode' || msg.type === 'channel_hold_audio') {
          broadcastUI(msg);
        } else if (msg.type === 'channel_hold_status') {
          latestChannelHold = {
            active: Boolean(msg.active),
            channel_id: msg.channel_id != null ? Number(msg.channel_id) : null,
            label: msg.label || '',
            freq_hz: msg.freq_hz ? Number(msg.freq_hz) : null,
            modulation: msg.modulation || '',
            device_id: msg.device_id != null ? Number(msg.device_id) : null,
            device_label: msg.device_label || '',
            error: msg.error || null,
          };
          broadcastUI({ type: 'channel_hold_status', hold: latestChannelHold });
        } else if (msg.type === 'discovery_autodetect') {
          if (latestDiscoveryListen.active && msg.freq_hz && Math.abs(latestDiscoveryListen.freq_hz - Number(msg.freq_hz)) <= 12500) {
            latestDiscoveryListen = {
              ...latestDiscoveryListen,
              detected_mode: msg.detected_mode || null,
              detected_detail: msg.detail || null,
              detected_ctcss_hz: msg.ctcss_hz != null ? Number(msg.ctcss_hz) : null,
              detected_confidence: msg.confidence != null ? Number(msg.confidence) : null,
            };
          }
          if (latestDiscoveryBrowse.active && msg.freq_hz && latestDiscoveryBrowse.vfo_hz && Math.abs(latestDiscoveryBrowse.vfo_hz - Number(msg.freq_hz)) <= 12500) {
            latestDiscoveryBrowse = {
              ...latestDiscoveryBrowse,
              detected_mode: msg.detected_mode || null,
              detected_detail: msg.detail || null,
              detected_ctcss_hz: msg.ctcss_hz != null ? Number(msg.ctcss_hz) : null,
              detected_confidence: msg.confidence != null ? Number(msg.confidence) : null,
            };
          }
          if (msg.detected_mode && msg.freq_hz) {
            const changed = db.updateDiscoveredDetection(msg.freq_hz, {
              detected_mode: msg.detected_mode,
              detected_detail: msg.detail,
              detected_ctcss_hz: msg.ctcss_hz,
              detected_confidence: msg.confidence,
            });
            if (changed > 0) broadcastUI({ type: 'discovery_updated' });
          }
          broadcastUI(msg);
        } else if (msg.type === 'ism_sensor_reading') {
          broadcastUI(msg);
        } else if (msg.type === 'discovery_site_info') {
          if (msg.site_info && msg.freq_hz) {
            if (latestDiscoveryListen.active && Math.abs(latestDiscoveryListen.freq_hz - Number(msg.freq_hz)) <= 12500) {
              latestDiscoveryListen = { ...latestDiscoveryListen, site_info: msg.site_info };
            }
            if (latestDiscoveryBrowse.active && latestDiscoveryBrowse.vfo_hz && Math.abs(latestDiscoveryBrowse.vfo_hz - Number(msg.freq_hz)) <= 12500) {
              latestDiscoveryBrowse = { ...latestDiscoveryBrowse, site_info: msg.site_info };
            }
          }
          broadcastUI(msg);
        } else if (msg.type === 'discovery_browse_status') {
          latestDiscoveryBrowse = {
            ...latestDiscoveryBrowse,
            active: Boolean(msg.active),
            center_hz: msg.center_hz ? Number(msg.center_hz) : latestDiscoveryBrowse.center_hz,
            vfo_hz: msg.vfo_hz ? Number(msg.vfo_hz) : null,
            start_hz: msg.start_hz ? Number(msg.start_hz) : latestDiscoveryBrowse.start_hz,
            end_hz: msg.end_hz ? Number(msg.end_hz) : latestDiscoveryBrowse.end_hz,
            usable_bw_hz: msg.usable_bw_hz ? Number(msg.usable_bw_hz) : latestDiscoveryBrowse.usable_bw_hz,
            sample_rate: msg.sample_rate ? Number(msg.sample_rate) : latestDiscoveryBrowse.sample_rate,
            modulation: msg.modulation || latestDiscoveryBrowse.modulation || 'auto',
            active_modulation: msg.active_modulation || latestDiscoveryBrowse.active_modulation || 'nfm',
            bandwidth_hz: msg.bandwidth_hz ? Number(msg.bandwidth_hz) : 12500,
            audio_enabled: Boolean(msg.audio_enabled),
            device_id: msg.device_id ? Number(msg.device_id) : null,
            device_label: msg.device_label || '',
          };
          broadcastUI({ type: 'discovery_browse_status', browse: latestDiscoveryBrowse });
        } else if (msg.type === 'discovery_listen_status') {
          latestDiscoveryListen = {
            active: Boolean(msg.active),
            freq_hz: msg.freq_hz ? Number(msg.freq_hz) : null,
            modulation: msg.modulation || 'nfm',
            bandwidth_hz: msg.bandwidth_hz ? Number(msg.bandwidth_hz) : 12500,
            device_id: msg.device_id ? Number(msg.device_id) : null,
            device_label: msg.device_label || '',
          };
          broadcastUI({ type: 'discovery_listen_status', listen: latestDiscoveryListen });
        } else if (msg.type === 'calibration_complete') {
          broadcastUI({ ...msg, channels: db.listChannels() });
        } else if (msg.type === 'schedule_updated') {
          broadcastUI({ ...msg, schedules: db.listSchedules(), devices: db.listDevices() });
        } else if (msg.type === 'devices_discovered' || msg.type === 'plan_updated' || msg.type === 'device_stopped') {
          broadcastUI({ ...msg, devices: db.listDevices() });
        }
      } catch (err) {
        console.error('[Hub] Bad DSP WS message:', err.message);
      }
    });

    ws.on('close', () => {
      if (dspSocket === ws) dspSocket = null;
      latestChannelHold = { active: false, channel_id: null, label: '', freq_hz: null, modulation: '', device_id: null, device_label: '' };
      supervisor.markConnected('dsp', false);
      broadcastUI({ type: 'channel_hold_status', hold: latestChannelHold });
      broadcastUI({ type: 'workers_status', workers: supervisor.getStatus() });
      console.warn('[Hub] Python DSP worker disconnected');
    });
  } else if (role === 'stt') {
    console.log('[Hub] Python STT worker connected');
    sttSocket = ws;
    supervisor.markConnected('stt', true);
    broadcastUI({ type: 'workers_status', workers: supervisor.getStatus() });

    ws.on('message', (data) => {
      try {
        const msg = JSON.parse(data.toString());
        if (msg.type === 'stt_status') {
          supervisor.markConnected('stt', true, msg);
          broadcastUI({ type: 'workers_status', workers: supervisor.getStatus() });
        } else if (msg.type === 'transcript_updated') {
          broadcastUI(msg);
        }
      } catch (err) {
        console.error('[Hub] Bad STT WS message:', err.message);
      }
    });

    ws.on('close', () => {
      if (sttSocket === ws) sttSocket = null;
      supervisor.markConnected('stt', false);
      broadcastUI({ type: 'workers_status', workers: supervisor.getStatus() });
      console.warn('[Hub] Python STT worker disconnected');
    });
  } else {
    uiClients.add(ws);
    const cookies = parseCookies(req);
    const sessUser = AUTH_ENABLED && cookies[SESSION_COOKIE_NAME]
      ? db.getSessionUser(cookies[SESSION_COOKIE_NAME])
      : null;
    const viewerMeta = {
      id: nextViewerSeq++,
      ip: getClientIp(req),
      username: sessUser ? sessUser.username : null,
      role: sessUser ? sessUser.role : (AUTH_ENABLED ? 'guest' : 'local'),
      connected_at: new Date().toISOString(),
    };
    uiClientMeta.set(ws, viewerMeta);
    try {
      db.recordUniqueViewer({ ip: viewerMeta.ip, username: viewerMeta.username });
    } catch {
      // ignore unique viewer tracking errors
    }
    const canSeeIp = !AUTH_ENABLED || Boolean(sessUser);
    ws.send(
      JSON.stringify({
        type: 'init',
        workers: supervisor.getStatus(),
        telemetry: latestTelemetry,
        discovery: latestDiscovery,
        discovery_listen: latestDiscoveryListen,
        discovery_browse: latestDiscoveryBrowse,
        channel_hold: latestChannelHold,
        presence: getPresencePayload({ includeIp: canSeeIp }),
        viewer_id: viewerMeta.id,
        stats: db.getStats(),
      })
    );
    if (latestDiscoveryBinary && ws.readyState === WebSocket.OPEN) {
      ws.send(latestDiscoveryBinary, { binary: true });
    }
    broadcastPresence();
    ws.on('close', () => {
      uiClients.delete(ws);
      uiClientMeta.delete(ws);
      broadcastPresence();
    });
  }
});

// ==================== REST API & AUTH ====================

function setSessionCookie(res, token) {
  res.setHeader(
    'Set-Cookie',
    `${SESSION_COOKIE_NAME}=${encodeURIComponent(token)}; Path=/; HttpOnly; SameSite=Lax; Max-Age=${SESSION_MAX_AGE_SEC}`
  );
}

function clearSessionCookie(res) {
  res.setHeader(
    'Set-Cookie',
    `${SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0`
  );
}

// Attach authenticated user (if any) on all /api routes, and require login for all state-changing actions when AUTH_ENABLED
app.use('/api', (req, res, next) => {
  if (!AUTH_ENABLED) {
    req.sessionToken = null;
    req.user = null;
    return next();
  }
  const cookies = parseCookies(req);
  let token = cookies[SESSION_COOKIE_NAME] || null;
  if (!token && req.headers.authorization && req.headers.authorization.startsWith('Bearer ')) {
    token = req.headers.authorization.slice(7).trim();
  }
  req.sessionToken = token;
  req.user = token ? db.getSessionUser(token) : null;

  // Public read-only GETs + login/logout are allowed without authentication
  const method = String(req.method || 'GET').toUpperCase();
  if (method === 'GET' || method === 'HEAD' || method === 'OPTIONS') {
    return next();
  }
  if (req.path === '/auth/login' || req.path === '/auth/logout') {
    return next();
  }
  if (!req.user) {
    return res.status(401).json({ error: 'Login required to modify settings or control tuners', auth_required: true });
  }
  return next();
});

function requireAuth(req, res, next) {
  if (!AUTH_ENABLED) {
    return res.status(400).json({ error: 'User authentication is disabled' });
  }
  if (!req.user) {
    return res.status(401).json({ error: 'Login required', auth_required: true });
  }
  return next();
}

function requireAdmin(req, res, next) {
  if (!AUTH_ENABLED) {
    return res.status(400).json({ error: 'User authentication is disabled' });
  }
  if (!req.user) {
    return res.status(401).json({ error: 'Login required', auth_required: true });
  }
  if (req.user.role !== 'admin') {
    return res.status(403).json({ error: 'Admin privileges required' });
  }
  return next();
}

app.get('/api/auth/me', (req, res) => {
  res.json({ auth_enabled: AUTH_ENABLED, user: AUTH_ENABLED ? (req.user || null) : null });
});

app.post('/api/auth/login', (req, res) => {
  if (!AUTH_ENABLED) {
    return res.status(400).json({ error: 'User authentication is disabled' });
  }
  const { username = '', password = '' } = req.body || {};
  const user = db.authenticateUser(username, password);
  if (!user) {
    return res.status(401).json({ error: 'Invalid username or password' });
  }
  const sess = db.createSession(user.id, 30);
  setSessionCookie(res, sess.token);
  res.json({ ok: true, user });
});

app.post('/api/auth/logout', (req, res) => {
  if (req.sessionToken) {
    db.deleteSession(req.sessionToken);
  }
  clearSessionCookie(res);
  res.json({ ok: true });
});

app.post('/api/auth/change-password', requireAuth, (req, res) => {
  try {
    const { current_password = '', new_password = '' } = req.body || {};
    const user = db.changeOwnPassword(req.user.id, current_password, new_password);
    res.json({ ok: true, user });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

// ---- Admin User Management ----
app.get('/api/users', requireAdmin, (_req, res) => {
  res.json({ users: db.listUsers() });
});

app.post('/api/users', requireAdmin, (req, res) => {
  try {
    const user = db.createUser(req.body || {});
    res.status(201).json({ user, users: db.listUsers() });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.patch('/api/users/:id', requireAdmin, (req, res) => {
  try {
    const user = db.updateUser(Number(req.params.id), req.body || {});
    if (!user) return res.status(404).json({ error: 'User not found' });
    res.json({ user, users: db.listUsers() });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.delete('/api/users/:id', requireAdmin, (req, res) => {
  try {
    const ok = db.deleteUser(Number(req.params.id), req.user.id);
    if (!ok) return res.status(404).json({ error: 'User not found' });
    res.json({ ok: true, users: db.listUsers() });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.get('/api/health', (req, res) => {
  const canSeeIp = !AUTH_ENABLED || Boolean(req.user);
  res.json({
    ok: true,
    timestamp: new Date().toISOString(),
    uptime_sec: Math.max(0, Math.floor((Date.now() - SERVER_STARTED_AT) / 1000)),
    started_at: SERVER_STARTED_ISO,
    presence: getPresencePayload({ includeIp: canSeeIp }),
    workers: supervisor.getStatus(),
    stats: db.getStats(),
    models: listAvailableModels(),
  });
});

// ---- Devices ----
app.get('/api/devices', (_req, res) => {
  res.json({ devices: db.listDevices() });
});

app.post('/api/devices/discover', (_req, res) => {
  const sent = sendToDSP({ cmd: 'discover_devices' });
  res.json({ ok: true, dispatched: sent, devices: db.listDevices() });
});

app.patch('/api/devices/:id', (req, res) => {
  try {
    const id = Number(req.params.id);
    const updated = db.updateDevice(id, req.body || {});
    if (!updated) return res.status(404).json({ error: 'Device not found' });
    sendToDSP({ cmd: 'reload_plan', device_id: id });
    broadcastUI({ type: 'devices_updated', devices: db.listDevices() });
    res.json({ device: updated });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.post('/api/devices/:id/start', (req, res) => {
  const id = Number(req.params.id);
  const existing = db.getDevice(id);
  if (!existing) return res.status(404).json({ error: 'Device not found' });
  const updated = db.updateDevice(id, {
    enabled: 1,
    role: existing.role === 'standby' ? 'multichannel' : existing.role,
  });
  sendToDSP({ cmd: 'start_device', device_id: id });
  broadcastUI({ type: 'devices_updated', devices: db.listDevices() });
  res.json({ device: updated });
});

app.post('/api/devices/:id/stop', (req, res) => {
  const id = Number(req.params.id);
  const existing = db.getDevice(id);
  if (!existing) return res.status(404).json({ error: 'Device not found' });
  const updated = db.updateDevice(id, { enabled: 0 });
  sendToDSP({ cmd: 'stop_device', device_id: id });
  broadcastUI({ type: 'devices_updated', devices: db.listDevices() });
  res.json({ device: updated });
});

app.delete('/api/devices/:id', (req, res) => {
  const id = Number(req.params.id);
  sendToDSP({ cmd: 'stop_device', device_id: id });
  const ok = db.deleteDevice(id);
  if (!ok) return res.status(404).json({ error: 'Device not found' });
  broadcastUI({ type: 'devices_updated', devices: db.listDevices() });
  res.json({ ok: true });
});

function parseCsvRecords(text) {
  const rows = [];
  let row = [];
  let field = '';
  let inQuotes = false;
  const s = String(text || '').replace(/^\uFEFF/, '');

  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (inQuotes) {
      if (ch === '"') {
        if (s[i + 1] === '"') {
          field += '"';
          i++;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ',') {
      row.push(field);
      field = '';
    } else if (ch === '\r') {
      if (s[i + 1] === '\n') i++;
      row.push(field);
      field = '';
      if (row.some((cell) => cell.trim() !== '')) rows.push(row);
      row = [];
    } else if (ch === '\n') {
      row.push(field);
      field = '';
      if (row.some((cell) => cell.trim() !== '')) rows.push(row);
      row = [];
    } else {
      field += ch;
    }
  }
  row.push(field);
  if (row.some((cell) => cell.trim() !== '')) rows.push(row);
  return rows;
}

function csvEscape(v) {
  return `"${String(v ?? '').replace(/"/g, '""')}"`;
}

// ---- Channels ----
app.get('/api/channels', (_req, res) => {
  res.json({ channels: db.listChannels() });
});

app.get('/api/channels/export', (_req, res) => {
  const channels = db.listChannels();
  const header = [
    'freq_mhz',
    'freq_hz',
    'label',
    'group_name',
    'modulation',
    'bandwidth_hz',
    'squelch_open_db',
    'squelch_close_db',
    'hangtime_ms',
    'enabled',
    'cw_filter',
    'invert_polarity',
    'ctcss_hz',
    'preferred_device_id',
    'whisper_prompt',
  ];
  const lines = [header.join(',')];
  for (const c of channels) {
    const row = [
      (Number(c.freq_hz) / 1e6).toFixed(4),
      c.freq_hz,
      c.label,
      c.group_name || '',
      c.modulation,
      c.bandwidth_hz,
      c.squelch_open_db,
      c.squelch_close_db,
      c.hangtime_ms,
      c.enabled,
      c.cw_filter,
      c.invert_polarity ? 1 : 0,
      c.ctcss_hz ?? '',
      c.preferred_device_id ?? '',
      c.whisper_prompt || '',
    ];
    lines.push(row.map(csvEscape).join(','));
  }
  res.setHeader('Content-Type', 'text/csv; charset=utf-8');
  res.setHeader('Content-Disposition', 'attachment; filename="civicmesh-channels.csv"');
  res.send(lines.join('\n'));
});

app.post('/api/channels/import', (req, res) => {
  try {
    const csvText = req.body && typeof req.body.csv === 'string' ? req.body.csv : '';
    const mode = req.body && req.body.mode === 'overwrite' ? 'overwrite' : 'ignore';
    const records = parseCsvRecords(csvText);
    if (records.length < 2) {
      return res.status(400).json({ error: 'CSV must include a header row and at least one channel row' });
    }
    const headers = records[0].map((h) => h.trim().toLowerCase());
    const parsedRows = [];
    for (let i = 1; i < records.length; i++) {
      const cells = records[i];
      const obj = {};
      for (let j = 0; j < headers.length; j++) {
        if (headers[j]) obj[headers[j]] = (cells[j] ?? '').trim();
      }
      // Support freq_hz, freq_mhz, or generic freq/frequency
      let freqHz = NaN;
      if (obj.freq_hz !== undefined && obj.freq_hz !== '') {
        freqHz = Number(obj.freq_hz);
      } else if (obj.freq_mhz !== undefined && obj.freq_mhz !== '') {
        freqHz = Number(obj.freq_mhz) * 1e6;
      } else if (obj.freq !== undefined && obj.freq !== '') {
        const n = Number(obj.freq);
        freqHz = n < 10000 ? n * 1e6 : n;
      } else if (obj.frequency !== undefined && obj.frequency !== '') {
        const n = Number(obj.frequency);
        freqHz = n < 10000 ? n * 1e6 : n;
      }
      obj.freq_hz = freqHz;
      parsedRows.push(obj);
    }

    const result = db.importChannels(parsedRows, mode);
    const channels = db.listChannels();
    if (result.created > 0 || result.updated > 0) {
      sendToDSP({ cmd: 'update_channels' });
      broadcastUI({ type: 'channels_updated', channels });
    }
    res.json({ ok: true, mode, ...result, channels });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.post('/api/channels', (req, res) => {
  try {
    const channel = db.createChannel(req.body || {});
    const removedDisc = db.deleteDiscoveredSignalsNearFreq(channel.freq_hz);
    sendToDSP({ cmd: 'update_channels' });
    broadcastUI({ type: 'channels_updated', channels: db.listChannels() });
    if (removedDisc > 0) {
      sendToDSP({ cmd: 'update_discovery' });
      broadcastUI({ type: 'discovery_updated' });
    }
    res.status(201).json({ channel });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.post('/api/channels/calibrate-all', (req, res) => {
  const durationSec = Math.max(5, Math.min(120, Number((req.body && req.body.duration_sec) || 60)));
  const dispatched = sendToDSP({ cmd: 'calibrate_all_idle', duration_sec: durationSec });
  res.json({ ok: true, dispatched, duration_sec: durationSec });
});

app.post('/api/channels/hold/stop', (_req, res) => {
  latestChannelHold = {
    active: false,
    channel_id: null,
    label: '',
    freq_hz: null,
    modulation: '',
    device_id: null,
    device_label: '',
  };
  sendToDSP({ cmd: 'channel_hold_stop' });
  broadcastUI({ type: 'channel_hold_status', hold: latestChannelHold });
  res.json({ ok: true, hold: latestChannelHold });
});

app.post('/api/channels/:id/hold', (req, res) => {
  const id = Number(req.params.id);
  const ch = db.getChannel(id);
  if (!ch) return res.status(404).json({ error: 'Channel not found' });
  if (!ch.enabled) return res.status(400).json({ error: 'Enable the channel before holding it' });
  latestChannelHold = {
    active: true,
    channel_id: id,
    label: ch.label,
    freq_hz: ch.freq_hz,
    modulation: ch.modulation,
    device_id: null,
    device_label: '',
  };
  const dispatched = sendToDSP({ cmd: 'channel_hold', channel_id: id });
  broadcastUI({ type: 'channel_hold_status', hold: latestChannelHold });
  res.json({ ok: true, dispatched, hold: latestChannelHold });
});

app.post('/api/channels/:id/calibrate', (req, res) => {
  const id = Number(req.params.id);
  const ch = db.getChannel(id);
  if (!ch) return res.status(404).json({ error: 'Channel not found' });
  const durationSec = Math.max(5, Math.min(120, Number((req.body && req.body.duration_sec) || 60)));
  const dispatched = sendToDSP({ cmd: 'calibrate_channel', channel_id: id, duration_sec: durationSec });
  res.json({ ok: true, dispatched, channel_id: id, duration_sec: durationSec });
});

app.patch('/api/channels/bulk', (req, res) => {
  try {
    const { ids = [], patch = {} } = req.body || {};
    if (!Array.isArray(ids) || ids.length === 0) {
      return res.status(400).json({ error: 'No channel IDs selected' });
    }
    const updated = db.bulkUpdateChannels(ids, patch);
    if (updated === 0) {
      return res.status(400).json({ error: 'No fields specified or no matching channels found' });
    }
    const channels = db.listChannels();
    sendToDSP({ cmd: 'update_channels' });
    broadcastUI({ type: 'channels_updated', channels });
    res.json({ ok: true, updated, channels });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.patch('/api/channels/:id', (req, res) => {
  try {
    const id = Number(req.params.id);
    const channel = db.updateChannel(id, req.body || {});
    if (!channel) return res.status(404).json({ error: 'Channel not found' });
    sendToDSP({ cmd: 'update_channels' });
    broadcastUI({ type: 'channels_updated', channels: db.listChannels() });
    res.json({ channel });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.delete('/api/channels/:id', (req, res) => {
  const id = Number(req.params.id);
  const ok = db.deleteChannel(id);
  if (!ok) return res.status(404).json({ error: 'Channel not found' });
  sendToDSP({ cmd: 'update_channels' });
  broadcastUI({ type: 'channels_updated', channels: db.listChannels() });
  res.json({ ok: true });
});

// ---- Transcriptions ----
app.get('/api/transcriptions', (req, res) => {
  const { search = '', label = '', status = '', limit = 100, offset = 0 } = req.query;
  res.json(db.listTranscriptions({ search, label, status, limit, offset }));
});

app.post('/api/transcriptions/:id/retranscribe', (req, res) => {
  const id = Number(req.params.id);
  const tx = db.getTranscription(id);
  if (!tx) return res.status(404).json({ error: 'Transcription not found' });
  const dispatched = sendToSTT({ cmd: 'retranscribe', id });
  res.json({ ok: true, dispatched });
});

app.post('/api/transcriptions/bulk-delete', (req, res) => {
  const ids = req.body && Array.isArray(req.body.ids) ? req.body.ids : [];
  const deleted = db.deleteTranscriptions(ids, RECORDINGS_DIR);
  broadcastUI({ type: 'transcriptions_deleted', ids });
  res.json({ ok: true, deleted });
});

app.get('/api/transcriptions/export', (req, res) => {
  const format = (req.query.format || 'csv').toLowerCase();
  const { items } = db.listTranscriptions({
    search: req.query.search || '',
    label: req.query.label || '',
    status: req.query.status || '',
    limit: 5000,
    offset: 0,
  });

  if (format === 'json') {
    res.setHeader('Content-Disposition', 'attachment; filename="civicmesh-transcripts.json"');
    return res.json(items);
  }

  const esc = (v) => `"${String(v ?? '').replace(/"/g, '""')}"`;
  const header = ['id', 'started_at', 'label', 'freq_hz', 'duration_sec', 'peak_snr_db', 'noise_floor_db', 'status', 'model_used', 'filename', 'transcript'];
  const lines = [header.join(',')];
  for (const row of items) {
    lines.push(header.map((k) => esc(row[k])).join(','));
  }
  res.setHeader('Content-Type', 'text/csv; charset=utf-8');
  res.setHeader('Content-Disposition', 'attachment; filename="civicmesh-transcripts.csv"');
  res.send(lines.join('\n'));
});

// ---- Discovery ----
app.get('/api/discovery/signals', (req, res) => {
  const { status = '', show_ignored = '0', show_rfi = '0', sort = 'last_seen', limit = 250 } = req.query;
  const showIgnored = show_ignored === '1' || show_ignored === 'true';
  const showRfi = show_rfi === '1' || show_rfi === 'true';
  res.json({
    signals: db.listDiscoveredSignals({ status, showIgnored, showRfi, sort, limit }),
    hidden_count: db.countIgnoredDiscoveredSignals(),
    rfi_count: db.countRfiDiscoveredSignals(),
    discovery: latestDiscovery,
    listen: latestDiscoveryListen,
    browse: latestDiscoveryBrowse,
  });
});

app.post('/api/discovery/browse', (req, res) => {
  const body = req.body || {};
  const requestedDevId = body.device_id ? Number(body.device_id) : null;
  const devices = db.listDevices();
  let discDev = devices.find((d) => d.role === 'discovery' && d.enabled);
  if (!discDev && requestedDevId) {
    const cand = devices.find((d) => Number(d.id) === requestedDevId);
    if (cand) {
      discDev = db.updateDevice(cand.id, { enabled: 1, role: 'discovery' });
      sendToDSP({ cmd: 'reload_plan', device_id: cand.id });
      broadcastUI({ type: 'devices_updated', devices: db.listDevices() });
    }
  }
  if (!discDev) {
    return res.status(400).json({ error: 'Select an SDR tuner above before starting Live Spectrum Browse' });
  }
  const settings = db.getSettings();
  const defCenter = Math.round(
    (Number(settings.discovery_start_hz || 150000000) + Number(settings.discovery_end_hz || 174000000)) / 2
  );
  const centerHz = body.center_hz != null ? Math.round(Number(body.center_hz)) : (latestDiscoveryBrowse.center_hz || defCenter);
  if (!Number.isFinite(centerHz) || centerHz < 1000000) {
    return res.status(400).json({ error: 'Invalid center_hz' });
  }
  const vfoHz = body.vfo_hz != null ? Math.round(Number(body.vfo_hz)) : (latestDiscoveryBrowse.vfo_hz || centerHz);
  const modulation = String(body.modulation || latestDiscoveryBrowse.modulation || 'auto').toLowerCase().trim();
  const browseBwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
  const defaultBw = browseBwMap[modulation] || 12500;
  const bandwidthHz = Math.max(2000, Math.min(500000, Math.round(Number(body.bandwidth_hz || defaultBw))));
  const audioEnabled = body.audio_enabled !== undefined ? Boolean(body.audio_enabled) : Boolean(latestDiscoveryBrowse.audio_enabled);

  if (latestDiscoveryListen.active) {
    latestDiscoveryListen = { ...latestDiscoveryListen, active: false, freq_hz: null };
    broadcastUI({ type: 'discovery_listen_status', listen: latestDiscoveryListen });
  }
  const vfoChanged = latestDiscoveryBrowse.vfo_hz !== vfoHz || latestDiscoveryBrowse.center_hz !== centerHz;
  const usableRatio = String(discDev.driver || '').toLowerCase() === 'sdrplay' ? 0.80 : 0.78;
  const estUsableBw = Math.round(Number(discDev.sample_rate || 2048000) * usableRatio);
  latestDiscoveryBrowse = {
    ...latestDiscoveryBrowse,
    active: true,
    center_hz: centerHz,
    vfo_hz: vfoHz,
    start_hz: centerHz - Math.floor(estUsableBw / 2),
    end_hz: centerHz + Math.floor(estUsableBw / 2),
    usable_bw_hz: estUsableBw,
    sample_rate: Number(discDev.sample_rate || 2048000),
    modulation,
    bandwidth_hz: bandwidthHz,
    audio_enabled: audioEnabled,
    device_id: discDev.id,
    device_label: discDev.label,
    ...(vfoChanged ? { detected_mode: null, detected_detail: null, detected_ctcss_hz: null, detected_confidence: null, site_info: null } : {}),
  };
  sendToDSP({
    cmd: 'discovery_browse',
    device_id: discDev.id,
    center_hz: centerHz,
    vfo_hz: vfoHz,
    modulation,
    bandwidth_hz: bandwidthHz,
    audio_enabled: audioEnabled,
  });
  broadcastUI({ type: 'discovery_browse_status', browse: latestDiscoveryBrowse });
  res.json({ ok: true, browse: latestDiscoveryBrowse });
});

app.post('/api/discovery/browse/stop', (_req, res) => {
  latestDiscoveryBrowse = {
    ...latestDiscoveryBrowse,
    active: false,
    vfo_hz: null,
    audio_enabled: false,
    detected_mode: null,
    detected_detail: null,
    detected_ctcss_hz: null,
    detected_confidence: null,
    site_info: null,
  };
  sendToDSP({ cmd: 'discovery_browse_stop' });
  broadcastUI({ type: 'discovery_browse_status', browse: latestDiscoveryBrowse });
  res.json({ ok: true, browse: latestDiscoveryBrowse });
});

app.post('/api/discovery/listen', (req, res) => {
  const body = req.body || {};
  const freqHz = Math.round(Number(body.freq_hz));
  if (!Number.isFinite(freqHz) || freqHz < 100000) {
    return res.status(400).json({ error: 'Invalid freq_hz' });
  }
  const modulation = String(body.modulation || 'nfm').toLowerCase().trim();
  const listenBwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
  const defaultBw = listenBwMap[modulation] || 12500;
  const bandwidthHz = Math.max(2000, Math.min(500000, Math.round(Number(body.bandwidth_hz || defaultBw))));
  const requestedDevId = body.device_id ? Number(body.device_id) : null;

  const devices = db.listDevices();
  let discDev = devices.find((d) => d.role === 'discovery' && d.enabled);
  if (!discDev && requestedDevId) {
    const cand = devices.find((d) => Number(d.id) === requestedDevId);
    if (cand && (!cand.enabled || cand.role === 'standby' || cand.role === 'discovery')) {
      discDev = db.updateDevice(cand.id, { enabled: 1, role: 'discovery' });
      sendToDSP({ cmd: 'reload_plan', device_id: cand.id });
      broadcastUI({ type: 'devices_updated', devices: db.listDevices() });
    }
  }
  if (!discDev) {
    return res.status(400).json({
      error: 'No SDR is currently assigned to Discovery. Select a tuner above and click "Start Sweep" first.',
    });
  }

  latestDiscoveryListen = {
    active: true,
    freq_hz: freqHz,
    modulation,
    bandwidth_hz: bandwidthHz,
    device_id: discDev.id,
    device_label: discDev.label,
    site_info: null,
  };
  sendToDSP({
    cmd: 'discovery_listen',
    device_id: discDev.id,
    freq_hz: freqHz,
    modulation,
    bandwidth_hz: bandwidthHz,
  });
  broadcastUI({ type: 'discovery_listen_status', listen: latestDiscoveryListen });
  res.json({ ok: true, listen: latestDiscoveryListen });
});

app.post('/api/discovery/listen/stop', (_req, res) => {
  latestDiscoveryListen = {
    active: false,
    freq_hz: null,
    modulation: latestDiscoveryListen.modulation || 'nfm',
    bandwidth_hz: 12500,
    device_id: null,
    device_label: '',
  };
  sendToDSP({ cmd: 'discovery_listen_stop' });
  broadcastUI({ type: 'discovery_listen_status', listen: latestDiscoveryListen });
  res.json({ ok: true, listen: latestDiscoveryListen });
});

app.patch('/api/discovery/signals/:id', (req, res) => {
  const id = Number(req.params.id);
  const updated = db.updateDiscoveredSignal(id, req.body || {});
  if (!updated) return res.status(404).json({ error: 'Signal not found' });
  if (updated.status === 'ignored' && latestDiscoveryListen.active && Math.abs(latestDiscoveryListen.freq_hz - updated.freq_hz) <= 6250) {
    latestDiscoveryListen = { ...latestDiscoveryListen, active: false, freq_hz: null };
    sendToDSP({ cmd: 'discovery_listen_stop' });
    broadcastUI({ type: 'discovery_listen_status', listen: latestDiscoveryListen });
  }
  sendToDSP({ cmd: 'update_discovery' });
  broadcastUI({ type: 'discovery_updated' });
  res.json({ signal: updated });
});

app.post('/api/discovery/signals/:id/promote', (req, res) => {
  try {
    const id = Number(req.params.id);
    const sig = db.getDiscoveredSignal(id);
    if (!sig) return res.status(404).json({ error: 'Signal not found' });
    const body = req.body || {};
    const settings = db.getSettings();
    const rawMod = (body.modulation && body.modulation !== 'auto')
      ? body.modulation
      : (sig.detected_mode || settings.discovery_modulation || 'nfm');
    const defaultBwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, dmr: 12500, p25: 12500, ysf: 12500, digital: 12500, nxdn48: 6250, nxdn96: 12500, nxdn: 6250, dstar: 12500, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
    const modKey = String(rawMod).toLowerCase();
    const isNxdn = modKey === 'nxdn48' || modKey === 'nxdn96' || modKey === 'nxdn';
    const defaultBw = defaultBwMap[modKey] || sig.est_bandwidth_hz || 12500;
    const ctcssVal = body.ctcss_hz !== undefined && body.ctcss_hz !== '' && body.ctcss_hz !== null
      ? Number(body.ctcss_hz)
      : (sig.detected_ctcss_hz ?? null);
    const channel = db.createChannel({
      freq_hz: sig.freq_hz,
      label: (body.label || '').trim() || `Disc_${(sig.freq_hz / 1e6).toFixed(4)}`,
      modulation: rawMod,
      bandwidth_hz: Number(body.bandwidth_hz || defaultBw),
      ctcss_hz: ctcssVal,
      squelch_open_db: Number(body.squelch_open_db ?? (isNxdn ? 16.0 : 10.0)),
      squelch_close_db: Number(body.squelch_close_db ?? (isNxdn ? 10.0 : 6.0)),
      hangtime_ms: Number(body.hangtime_ms ?? 1200),
      enabled: body.enabled === undefined ? 1 : body.enabled ? 1 : 0,
      cw_filter: body.cw_filter === undefined ? 1 : body.cw_filter ? 1 : 0,
      invert_polarity: body.invert_polarity ? 1 : 0,
    });
    // Remove promoted frequency from discovery list
    db.deleteDiscoveredSignal(id);
    db.deleteDiscoveredSignalsNearFreq(sig.freq_hz);
    if (latestDiscoveryListen.active && Math.abs(latestDiscoveryListen.freq_hz - sig.freq_hz) <= 6250) {
      latestDiscoveryListen = { ...latestDiscoveryListen, active: false, freq_hz: null };
      sendToDSP({ cmd: 'discovery_listen_stop' });
      broadcastUI({ type: 'discovery_listen_status', listen: latestDiscoveryListen });
    }
    sendToDSP({ cmd: 'update_channels' });
    sendToDSP({ cmd: 'update_discovery' });
    broadcastUI({ type: 'channels_updated', channels: db.listChannels() });
    broadcastUI({ type: 'discovery_updated' });
    res.status(201).json({ channel, removed_signal_id: id });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.delete('/api/discovery/signals/:id', (req, res) => {
  const id = Number(req.params.id);
  const ok = db.deleteDiscoveredSignal(id);
  if (!ok) return res.status(404).json({ error: 'Signal not found' });
  broadcastUI({ type: 'discovery_updated' });
  res.json({ ok: true });
});

app.post('/api/discovery/clear', (req, res) => {
  const keepIgnored = req.body && req.body.keep_ignored === false ? false : true;
  const deleted = db.clearDiscoveredSignals({ keepIgnored });
  broadcastUI({ type: 'discovery_updated' });
  res.json({ ok: true, deleted });
});

app.post('/api/discovery/config', (req, res) => {
  const allowed = [
    'discovery_start_hz',
    'discovery_end_hz',
    'discovery_step_hz',
    'discovery_threshold_db',
    'discovery_dwell_ms',
    'discovery_modulation',
    'discovery_ignore_known',
    'discovery_rfi_gatekeeper',
  ];
  const patch = {};
  for (const k of allowed) {
    if (req.body && req.body[k] !== undefined) patch[k] = String(req.body[k]);
  }
  const settings = db.updateSettings(patch);
  if (latestDiscoveryListen.active) {
    latestDiscoveryListen = {
      active: false,
      freq_hz: null,
      modulation: latestDiscoveryListen.modulation || 'auto',
      bandwidth_hz: 12500,
      device_id: null,
      device_label: '',
    };
    sendToDSP({ cmd: 'discovery_listen_stop' });
    broadcastUI({ type: 'discovery_listen_status', listen: latestDiscoveryListen });
  }
  sendToDSP({ cmd: 'update_discovery' });
  broadcastUI({ type: 'settings_updated', settings });
  res.json({ ok: true, settings });
});

app.post('/api/discovery/start/:deviceId', (req, res) => {
  const id = Number(req.params.deviceId);
  const dev = db.getDevice(id);
  if (!dev) return res.status(404).json({ error: 'Device not found' });
  const updated = db.updateDevice(id, { enabled: 1, role: 'discovery' });
  sendToDSP({ cmd: 'reload_plan', device_id: id });
  broadcastUI({ type: 'devices_updated', devices: db.listDevices() });
  res.json({ ok: true, device: updated });
});

app.post('/api/discovery/stop/:deviceId', (req, res) => {
  const id = Number(req.params.deviceId);
  const dev = db.getDevice(id);
  if (!dev) return res.status(404).json({ error: 'Device not found' });
  const targetRole = (req.body && req.body.role) || 'multichannel';
  const keepEnabled = Boolean(req.body && req.body.keep_enabled);
  const updated = db.updateDevice(id, { enabled: keepEnabled ? 1 : 0, role: targetRole });
  if (latestDiscoveryBrowse.active) {
    latestDiscoveryBrowse = { ...latestDiscoveryBrowse, active: false, vfo_hz: null, audio_enabled: false };
    sendToDSP({ cmd: 'discovery_browse_stop' });
    broadcastUI({ type: 'discovery_browse_status', browse: latestDiscoveryBrowse });
  }
  if (latestDiscoveryListen.active) {
    latestDiscoveryListen = { ...latestDiscoveryListen, active: false, freq_hz: null };
    sendToDSP({ cmd: 'discovery_listen_stop' });
    broadcastUI({ type: 'discovery_listen_status', listen: latestDiscoveryListen });
  }
  sendToDSP({ cmd: 'reload_plan', device_id: id });
  broadcastUI({ type: 'devices_updated', devices: db.listDevices() });
  res.json({ ok: true, device: updated });
});

// ---- ISM / rtl_433 Sensors ----
app.get('/api/ism/sensors', (req, res) => {
  const sensors = db.listIsmSensors({
    search: req.query.search || '',
    category: req.query.category || '',
    sort: req.query.sort || 'last_seen',
    limit: req.query.limit || 300,
  });
  res.json({ sensors });
});

app.delete('/api/ism/sensors/:id', (req, res) => {
  const ok = db.deleteIsmSensor(Number(req.params.id));
  if (!ok) return res.status(404).json({ error: 'Sensor not found' });
  broadcastUI({ type: 'ism_sensors_updated' });
  res.json({ ok: true });
});

app.post('/api/ism/clear', (_req, res) => {
  const deleted = db.clearIsmSensors();
  broadcastUI({ type: 'ism_sensors_updated' });
  res.json({ ok: true, deleted });
});

// ---- Scheduled Recordings ----
app.get('/api/schedules', (_req, res) => {
  res.json({ schedules: db.listSchedules() });
});

app.post('/api/schedules', (req, res) => {
  try {
    const schedule = db.createSchedule(req.body || {});
    sendToDSP({ cmd: 'check_schedules' });
    broadcastUI({ type: 'schedules_updated', schedules: db.listSchedules() });
    res.status(201).json({ schedule });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.patch('/api/schedules/:id', (req, res) => {
  try {
    const id = Number(req.params.id);
    const schedule = db.updateSchedule(id, req.body || {});
    if (!schedule) return res.status(404).json({ error: 'Schedule not found' });
    sendToDSP({ cmd: 'check_schedules' });
    broadcastUI({ type: 'schedules_updated', schedules: db.listSchedules() });
    res.json({ schedule });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
});

app.post('/api/schedules/:id/stop', (req, res) => {
  const id = Number(req.params.id);
  const existing = db.getSchedule(id);
  if (!existing) return res.status(404).json({ error: 'Schedule not found' });
  sendToDSP({ cmd: 'stop_schedule', schedule_id: id });
  res.json({ ok: true, schedule_id: id });
});

app.delete('/api/schedules/:id', (req, res) => {
  const id = Number(req.params.id);
  sendToDSP({ cmd: 'stop_schedule', schedule_id: id });
  const ok = db.deleteSchedule(id);
  if (!ok) return res.status(404).json({ error: 'Schedule not found' });
  broadcastUI({ type: 'schedules_updated', schedules: db.listSchedules() });
  res.json({ ok: true });
});

// ---- Settings ----
app.get('/api/settings', (_req, res) => {
  res.json({ settings: db.getSettings(), models: listAvailableModels() });
});

app.patch('/api/settings', (req, res) => {
  const settings = db.updateSettings(req.body || {});
  sendToDSP({ cmd: 'update_settings' });
  sendToSTT({ cmd: 'reload_settings' });
  broadcastUI({ type: 'settings_updated', settings });
  res.json({ settings, models: listAvailableModels() });
});

// ---- System / Supervisor ----
app.post('/api/system/reload-plan', (_req, res) => {
  const sent = sendToDSP({ cmd: 'reload_plan' });
  res.json({ ok: true, dispatched: sent });
});

app.post('/api/system/restart/:worker', (req, res) => {
  const w = req.params.worker;
  if (!['dsp', 'stt'].includes(w)) return res.status(400).json({ error: 'Unknown worker' });
  res.json(supervisor.restartWorker(w));
});

// Fallback SPA
app.get('*', (_req, res) => {
  res.sendFile(path.join(PUBLIC_DIR, 'index.html'));
});

function shutdown() {
  console.log('[Hub] Shutting down CivicMesh server...');
  supervisor.stopAll();
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 3000);
}

process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);

server.listen(PORT, HOST, () => {
  console.log(`[Hub] CivicMesh Control Plane & Web UI listening at http://${HOST}:${PORT}`);
  supervisor.startAll();
});
