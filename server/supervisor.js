'use strict';

const { spawn } = require('child_process');
const EventEmitter = require('events');
const fs = require('fs');
const path = require('path');

const APP_ROOT = path.resolve(__dirname, '..');
const PYTHON_BIN = path.join(APP_ROOT, 'engine', 'venv', 'bin', 'python');
const DSP_SCRIPT = path.join(APP_ROOT, 'engine', 'dsp_worker.py');
const STT_SCRIPT = path.join(APP_ROOT, 'engine', 'stt_worker.py');
const LOG_DIR = path.join(APP_ROOT, 'logs');

/**
 * WorkerSupervisor manages Python DSP & STT workers.
 * - When CIVICMESH_MANAGED_BY_PM2=1, PM2 owns the OS processes (civicmesh-dsp, civicmesh-stt)
 *   and this supervisor tracks worker connectivity/status reported via WebSocket.
 * - When run standalone (npm start), this supervisor spawns and auto-restarts both Python workers.
 */
class WorkerSupervisor extends EventEmitter {
  constructor({ wsPort = 3000, managedExternally = false } = {}) {
    super();
    this.wsPort = wsPort;
    this.managedExternally = Boolean(managedExternally);
    this.children = { dsp: null, stt: null };
    this.stopping = false;
    this.status = {
      dsp: { connected: false, pid: null, lastSeen: null, restarts: 0, managedBy: this.managedExternally ? 'pm2' : 'supervisor' },
      stt: { connected: false, pid: null, lastSeen: null, restarts: 0, managedBy: this.managedExternally ? 'pm2' : 'supervisor', meta: {} },
    };
    fs.mkdirSync(LOG_DIR, { recursive: true });
  }

  startAll() {
    if (this.managedExternally) {
      console.log('[Supervisor] External process manager (PM2) mode active; awaiting worker WS connections.');
      return;
    }
    this.spawnWorker('dsp');
    this.spawnWorker('stt');
  }

  spawnWorker(name) {
    if (this.managedExternally || this.stopping) return;
    if (this.children[name]) return;

    const script = name === 'dsp' ? DSP_SCRIPT : STT_SCRIPT;
    const wsUrl = `ws://127.0.0.1:${this.wsPort}/ws?role=${name}`;
    const logPath = path.join(LOG_DIR, `${name}.log`);
    const logStream = fs.createWriteStream(logPath, { flags: 'a' });

    console.log(`[Supervisor] Spawning ${name} worker: ${PYTHON_BIN} ${script}`);
    const child = spawn(PYTHON_BIN, [script, '--ws-url', wsUrl], {
      cwd: APP_ROOT,
      env: { ...process.env, PYTHONUNBUFFERED: '1', CIVICMESH_WS_URL: wsUrl },
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    this.children[name] = child;
    this.status[name].pid = child.pid;

    child.stdout.on('data', (buf) => {
      logStream.write(buf);
      process.stdout.write(`[${name.toUpperCase()}] ${buf}`);
    });
    child.stderr.on('data', (buf) => {
      logStream.write(buf);
      process.stderr.write(`[${name.toUpperCase()}] ${buf}`);
    });

    child.on('exit', (code, sig) => {
      logStream.end();
      this.children[name] = null;
      this.status[name].pid = null;
      this.status[name].connected = false;
      console.warn(`[Supervisor] Worker ${name} exited (code=${code}, sig=${sig})`);
      if (!this.stopping) {
        this.status[name].restarts += 1;
        setTimeout(() => this.spawnWorker(name), 3000);
      }
    });
  }

  restartWorker(name) {
    if (this.managedExternally) {
      return { ok: false, message: `Worker ${name} is managed by PM2; use 'pm2 restart civicmesh-${name}'` };
    }
    const child = this.children[name];
    if (child) {
      child.kill('SIGTERM');
    } else {
      this.spawnWorker(name);
    }
    return { ok: true, message: `Restarting ${name} worker` };
  }

  markConnected(name, connected, meta = null) {
    if (!this.status[name]) return;
    this.status[name].connected = Boolean(connected);
    this.status[name].lastSeen = new Date().toISOString();
    if (meta && typeof meta === 'object') {
      this.status[name].meta = { ...(this.status[name].meta || {}), ...meta };
    }
    this.emit('status', this.getStatus());
  }

  getStatus() {
    return {
      dsp: { ...this.status.dsp },
      stt: { ...this.status.stt },
    };
  }

  stopAll() {
    this.stopping = true;
    for (const name of ['dsp', 'stt']) {
      const child = this.children[name];
      if (child) {
        try {
          child.kill('SIGTERM');
        } catch {
          // ignore
        }
      }
    }
  }
}

module.exports = { WorkerSupervisor };
