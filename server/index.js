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
let dspSocket = null;
let sttSocket = null;
let latestTelemetry = { timestamp: null, devices: [], channels: [] };

function broadcastUI(payload) {
  const raw = JSON.stringify(payload);
  for (const client of uiClients) {
    if (client.readyState === WebSocket.OPEN) {
      client.send(raw);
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

    ws.on('message', (data) => {
      try {
        const msg = JSON.parse(data.toString());
        if (msg.type === 'telemetry') {
          latestTelemetry = msg;
          supervisor.markConnected('dsp', true);
          broadcastUI(msg);
        } else if (msg.type === 'recording_created') {
          broadcastUI(msg);
        } else if (msg.type === 'devices_discovered' || msg.type === 'plan_updated' || msg.type === 'device_stopped') {
          broadcastUI({ ...msg, devices: db.listDevices() });
        }
      } catch (err) {
        console.error('[Hub] Bad DSP WS message:', err.message);
      }
    });

    ws.on('close', () => {
      if (dspSocket === ws) dspSocket = null;
      supervisor.markConnected('dsp', false);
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
    ws.send(
      JSON.stringify({
        type: 'init',
        workers: supervisor.getStatus(),
        telemetry: latestTelemetry,
        stats: db.getStats(),
      })
    );
    ws.on('close', () => uiClients.delete(ws));
  }
});

// ==================== REST API ====================

app.get('/api/health', (_req, res) => {
  res.json({
    ok: true,
    timestamp: new Date().toISOString(),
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

// ---- Channels ----
app.get('/api/channels', (_req, res) => {
  res.json({ channels: db.listChannels() });
});

app.post('/api/channels', (req, res) => {
  try {
    const channel = db.createChannel(req.body || {});
    sendToDSP({ cmd: 'update_channels' });
    broadcastUI({ type: 'channels_updated', channels: db.listChannels() });
    res.status(201).json({ channel });
  } catch (err) {
    res.status(400).json({ error: err.message });
  }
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
