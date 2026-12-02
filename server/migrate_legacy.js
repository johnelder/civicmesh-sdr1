#!/usr/bin/env node
'use strict';

/**
 * Legacy Migration Script for CivicMesh.
 *
 * Imports:
 * 1. Frequencies & labels from legacy rtl_airband*.conf files (libconfig format)
 * 2. Historical recordings (.mp3/.wav) and matching .txt transcripts from a legacy
 *    processed directory (e.g., /opt/civicmesh.bak/data/processed or --processed-dir)
 *
 * Usage:
 *   node server/migrate_legacy.js \
 *     --config-dir /path/to/old/config \
 *     --processed-dir /path/to/old/data/processed
 */

const fs = require('fs');
const path = require('path');
const { CivicMeshDB } = require('./db');

const APP_ROOT = path.resolve(__dirname, '..');
const RECORDINGS_DIR = path.join(APP_ROOT, 'data', 'recordings');

function parseArgs(argv) {
  const out = { configDir: null, processedDir: null };
  for (let i = 2; i < argv.length; i++) {
    if (argv[i] === '--config-dir' && argv[i + 1]) out.configDir = argv[++i];
    else if (argv[i] === '--processed-dir' && argv[i + 1]) out.processedDir = argv[++i];
  }
  return out;
}

function parseRtlAirbandConfig(content) {
  const channels = [];
  // Extract channel blocks with freq = ... and optional label / modulation
  const blockRegex = /\{[^{}]*freq\s*=\s*([0-9.]+)[^{}]*\}/gs;
  let m;
  while ((m = blockRegex.exec(content)) !== null) {
    const block = m[0];
    const freqNum = Number(m[1]);
    if (!Number.isFinite(freqNum) || freqNum <= 0) continue;
    const freqHz = freqNum < 10000 ? Math.round(freqNum * 1e6) : Math.round(freqNum);
    const labelMatch = block.match(/(?:label|name_template)\s*=\s*"([^"]+)"/);
    const modMatch = block.match(/modulation\s*=\s*"([^"]+)"/i);
    channels.push({
      freq_hz: freqHz,
      label: labelMatch ? labelMatch[1].replace(/\s+/g, '_') : `CH_${(freqHz / 1e6).toFixed(4)}`,
      modulation: modMatch && modMatch[1].toLowerCase() === 'am' ? 'am' : 'nfm',
    });
  }
  return channels;
}

function parseRecordingFilename(fname) {
  // Supports <Label>_<YYYYMMDD>_<HHMMSS>_<FreqHz>.mp3 or <YYYYMMDD>_<HHMMSS>_<FreqHz>.mp3
  const base = path.basename(fname, path.extname(fname));
  let m = base.match(/^(.+)_(\d{8})_(\d{6})_(\d{6,10})$/);
  if (m) {
    const [, label, ymd, hms, freq] = m;
    const iso = `${ymd.slice(0, 4)}-${ymd.slice(4, 6)}-${ymd.slice(6, 8)}T${hms.slice(0, 2)}:${hms.slice(2, 4)}:${hms.slice(4, 6)}Z`;
    return { label, started_at: iso, freq_hz: Number(freq) };
  }
  m = base.match(/^(\d{8})_(\d{6})_(\d{6,10})$/);
  if (m) {
    const [, ymd, hms, freq] = m;
    const iso = `${ymd.slice(0, 4)}-${ymd.slice(4, 6)}-${ymd.slice(6, 8)}T${hms.slice(0, 2)}:${hms.slice(2, 4)}:${hms.slice(4, 6)}Z`;
    return { label: `CH_${(Number(freq) / 1e6).toFixed(4)}`, started_at: iso, freq_hz: Number(freq) };
  }
  return { label: base, started_at: new Date().toISOString(), freq_hz: 0 };
}

function main() {
  const args = parseArgs(process.argv);
  const db = new CivicMeshDB();
  fs.mkdirSync(RECORDINGS_DIR, { recursive: true });

  let importedChannels = 0;
  let importedRecordings = 0;

  if (args.configDir && fs.existsSync(args.configDir)) {
    const existingFreqs = new Set(db.listChannels().map((c) => c.freq_hz));
    for (const file of fs.readdirSync(args.configDir)) {
      if (!file.endsWith('.conf')) continue;
      const content = fs.readFileSync(path.join(args.configDir, file), 'utf8');
      const parsed = parseRtlAirbandConfig(content);
      for (const ch of parsed) {
        if (!existingFreqs.has(ch.freq_hz)) {
          db.createChannel(ch);
          existingFreqs.add(ch.freq_hz);
          importedChannels++;
        }
      }
    }
    console.log(`[Migrate] Imported ${importedChannels} new channel(s) from ${args.configDir}`);
  } else {
    console.log('[Migrate] No --config-dir provided or directory not found; keeping current channels.');
  }

  if (args.processedDir && fs.existsSync(args.processedDir)) {
    const existingFiles = new Set(
      db.db.prepare('SELECT filename FROM transcriptions').all().map((r) => r.filename)
    );
    const ins = db.db.prepare(`
      INSERT INTO transcriptions (
        channel_id, label, freq_hz, started_at, duration_sec,
        peak_snr_db, noise_floor_db, filename, transcript, model_used, status, created_at
      ) VALUES (NULL, ?, ?, ?, 0, NULL, NULL, ?, ?, 'legacy-import', 'done', ?)
    `);

    for (const file of fs.readdirSync(args.processedDir)) {
      if (!/\.(mp3|wav)$/i.test(file)) continue;
      if (existingFiles.has(file)) continue;

      const src = path.join(args.processedDir, file);
      const dst = path.join(RECORDINGS_DIR, file);
      if (!fs.existsSync(dst)) {
        fs.copyFileSync(src, dst);
      }

      const txtPath = src.replace(/\.(mp3|wav)$/i, '.txt');
      let transcript = '';
      if (fs.existsSync(txtPath)) {
        transcript = fs.readFileSync(txtPath, 'utf8').trim();
      }

      const meta = parseRecordingFilename(file);
      ins.run(meta.label, meta.freq_hz, meta.started_at, file, transcript, new Date().toISOString());
      existingFiles.add(file);
      importedRecordings++;
    }
    console.log(`[Migrate] Imported ${importedRecordings} recording(s) from ${args.processedDir}`);
  } else {
    console.log('[Migrate] No --processed-dir provided or directory not found; skipped recordings import.');
  }
}

main();
