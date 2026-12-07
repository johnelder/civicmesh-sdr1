'use strict';

const path = require('path');

const ROOT = path.resolve(__dirname);
const VENV_PY = path.join(ROOT, 'engine', 'venv', 'bin', 'python');
const LOG_DIR = path.join(ROOT, 'logs');
const PORT = process.env.PORT || '3000';

module.exports = {
  apps: [
    {
      name: 'civicmesh-web',
      cwd: ROOT,
      script: path.join(ROOT, 'server', 'index.js'),
      exec_mode: 'fork',
      instances: 1,
      autorestart: true,
      max_restarts: 20,
      restart_delay: 2000,
      env: {
        NODE_ENV: 'production',
        PORT,
        HOST: '0.0.0.0',
        CIVICMESH_MANAGED_BY_PM2: '1',
        CIVICMESH_AUTH_ENABLED: '1',
      },
      out_file: path.join(LOG_DIR, 'web-out.log'),
      error_file: path.join(LOG_DIR, 'web-err.log'),
      merge_logs: true,
      time: true,
    },
    {
      name: 'civicmesh-dsp',
      cwd: ROOT,
      script: VENV_PY,
      args: `${path.join(ROOT, 'engine', 'dsp_worker.py')} --ws-url ws://127.0.0.1:${PORT}/ws?role=dsp`,
      interpreter: 'none',
      exec_mode: 'fork',
      instances: 1,
      autorestart: true,
      max_restarts: 20,
      restart_delay: 3000,
      kill_timeout: 6000,
      env: {
        PYTHONUNBUFFERED: '1',
        CIVICMESH_WS_URL: `ws://127.0.0.1:${PORT}/ws?role=dsp`,
      },
      out_file: path.join(LOG_DIR, 'dsp-out.log'),
      error_file: path.join(LOG_DIR, 'dsp-err.log'),
      merge_logs: true,
      time: true,
    },
    {
      name: 'civicmesh-stt',
      cwd: ROOT,
      script: VENV_PY,
      args: `${path.join(ROOT, 'engine', 'stt_worker.py')} --ws-url ws://127.0.0.1:${PORT}/ws?role=stt`,
      interpreter: 'none',
      exec_mode: 'fork',
      instances: 1,
      autorestart: true,
      max_restarts: 20,
      restart_delay: 3000,
      kill_timeout: 8000,
      env: {
        PYTHONUNBUFFERED: '1',
        CIVICMESH_WS_URL: `ws://127.0.0.1:${PORT}/ws?role=stt`,
      },
      out_file: path.join(LOG_DIR, 'stt-out.log'),
      error_file: path.join(LOG_DIR, 'stt-err.log'),
      merge_logs: true,
      time: true,
    },
  ],
};
