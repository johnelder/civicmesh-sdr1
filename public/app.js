'use strict';

const state = {
  authEnabled: false,
  user: null,
  users: [],
  presence: { viewer_count: 0, unique_viewers_all_time: 0, viewers: [], started_at: null, uptime_sec: 0 },
  myViewerId: null,
  devices: [],
  channels: [],
  transcriptions: [],
  feedAutoPlay: {
    enabled: false,
    queue: [],
    playingId: null,
    seenIds: new Set(),
    timer: null,
  },
  settings: {},
  models: [],
  workers: { dsp: {}, stt: {} },
  telemetry: { devices: [], channels: [] },
  sigViewMode: (() => {
    const saved = localStorage.getItem('civicmesh_sig_view');
    if (saved === 'graph') return '30s';
    return ['bar', '30s', '60s', '5m'].includes(saved) ? saved : 'bar';
  })(),
  sigHistory: new Map(), // channel_id -> [{ t, snr, open }]
  lastTunerByCh: new Map(), // channel_id -> tuner label
  zoomedChannelId: null,
  zoomGraphWin: '60s',
  discovery: { active: false, bins_db: [], max_hold_db: [] },
  discoveryListen: { active: false, freq_hz: null, modulation: 'nfm', bandwidth_hz: 12500, device_id: null, device_label: '' },
  channelHold: { active: false, channel_id: null, label: '', freq_hz: null, modulation: '', device_id: null, device_label: '', dvMeta: '' },
  discoveryBrowse: {
    active: false,
    center_hz: null,
    vfo_hz: null,
    start_hz: null,
    end_hz: null,
    usable_bw_hz: 0,
    sample_rate: 0,
    modulation: 'auto',
    active_modulation: 'nfm',
    bandwidth_hz: 12500,
    audio_enabled: false,
    device_id: null,
    device_label: '',
  },
  discUiMode: 'sweep',
  discoveredSignals: [],
  discoveredHiddenCount: 0,
  ismSensors: [],
  schedules: [],
  localMaxHold: null,
  selectedTxIds: new Set(),
  selectedChIds: new Set(),
  chSortKey: 'freq_hz',
  chSortDir: 'asc',
  chSearch: '',
  chFilterGroup: '',
  groupColorMap: new Map(),
};

const CTCSS_TONES = [
  67.0, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5, 94.8,
  97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3, 131.8,
  136.5, 141.3, 146.2, 151.4, 156.7, 162.2, 167.9, 173.8, 179.9, 186.2,
  192.8, 203.5, 210.7, 218.1, 225.7, 233.6, 241.8, 250.3,
];

(function populateCtcssSelects() {
  const toneOpts = CTCSS_TONES.map((t) => `<option value="${t.toFixed(1)}">${t.toFixed(1)} Hz</option>`).join('');
  const chSel = document.getElementById('ch-ctcss');
  if (chSel) chSel.innerHTML = '<option value="">Carrier Squelch (Detect Only)</option>' + toneOpts;
  const bulkSel = document.getElementById('bulk-ctcss');
  if (bulkSel) {
    bulkSel.innerHTML =
      '<option value="__keep__">— Keep existing —</option>' +
      '<option value="">Carrier Squelch (None)</option>' +
      toneOpts;
  }
})();

// ---- Helpers ----
function fmtMHz(hz) {
  const n = Number(hz || 0);
  return n ? `${(n / 1e6).toFixed(4)} MHz` : '—';
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function toast(msg, isError = false) {
  const el = document.createElement('div');
  el.className = `toast${isError ? ' error' : ''}`;
  el.textContent = msg;
  document.getElementById('toast-container').appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && !String(url).startsWith('/api/auth/login')) {
    if (state.user) {
      state.user = null;
      applyAuthUIState();
    }
    openLoginModal(data.error || 'Sign in required to change settings or control tuners.');
  }
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// ---- Auth & Admin User Management ----
function openLoginModal(hintMsg = '') {
  const modal = document.getElementById('login-modal');
  if (!modal) return;
  const errEl = document.getElementById('login-error');
  if (errEl) {
    errEl.textContent = '';
    errEl.classList.add('hidden');
  }
  const hintEl = document.getElementById('login-modal-hint');
  if (hintEl) {
    hintEl.textContent = hintMsg || 'Sign in to adjust squelch, lock tuners, manage channels, and configure SDR settings.';
  }
  modal.classList.remove('hidden');
  setTimeout(() => document.getElementById('login-username')?.focus(), 50);
}

function closeLoginModal() {
  document.getElementById('login-modal')?.classList.add('hidden');
  document.getElementById('login-password').value = '';
}

function openPasswordModal() {
  const modal = document.getElementById('password-modal');
  if (!modal) return;
  document.getElementById('password-form')?.reset();
  const errEl = document.getElementById('password-error');
  if (errEl) {
    errEl.textContent = '';
    errEl.classList.add('hidden');
  }
  modal.classList.remove('hidden');
  setTimeout(() => document.getElementById('pw-current')?.focus(), 50);
}

function closePasswordModal() {
  document.getElementById('password-modal')?.classList.add('hidden');
}

function canEdit() {
  return !state.authEnabled || Boolean(state.user);
}

function applyAuthUIState() {
  const authOn = Boolean(state.authEnabled);
  const u = authOn ? state.user : null;
  const isLoggedIn = Boolean(u);
  const allowEdit = canEdit();
  const isAdmin = Boolean(authOn && u && u.role === 'admin');
  document.body.classList.toggle('auth-readonly', !allowEdit);

  document.getElementById('auth-guest-bar')?.classList.toggle('hidden', !authOn || isLoggedIn);
  document.getElementById('auth-user-bar')?.classList.toggle('hidden', !authOn || !isLoggedIn);
  document.getElementById('auth-readonly-banner')?.classList.toggle('hidden', allowEdit);

  if (u) {
    const unameEl = document.getElementById('auth-username');
    if (unameEl) unameEl.textContent = u.username;
    document.getElementById('auth-role-badge')?.classList.toggle('hidden', !isAdmin);
  }

  // Hide privileged tabs (Tuner Deck, Channel Manager, Whisper & DSP Settings) when auth is enabled & logged out
  const authOnlyTabs = ['tuners', 'channels', 'settings'];
  let needConsoleFallback = false;
  for (const tabName of authOnlyTabs) {
    const tabBtn = document.querySelector(`.tab[data-tab="${tabName}"]`);
    if (tabBtn) {
      tabBtn.classList.toggle('hidden', !allowEdit);
      if (!allowEdit && tabBtn.classList.contains('active')) {
        needConsoleFallback = true;
      }
    }
  }

  const usersTabBtn = document.getElementById('tab-btn-users');
  if (usersTabBtn) {
    usersTabBtn.classList.toggle('hidden', !isAdmin);
    if (!isAdmin && usersTabBtn.classList.contains('active')) {
      needConsoleFallback = true;
    }
  }

  if (needConsoleFallback) {
    document.querySelector('.tab[data-tab="console"]')?.click();
  }

  if (!allowEdit) {
    state.selectedTxIds.clear();
  }

  // Lock/unlock squelch sliders directly so read-only guests cannot drag thresholds
  document
    .querySelectorAll('.sq-open-slider, .sq-close-slider, #global-sq-offset, #sig-zoom-open-slider, #sig-zoom-close-slider')
    .forEach((el) => {
      el.disabled = !allowEdit;
      if (!allowEdit) el.title = 'Sign in to adjust squelch';
    });

  // Disable calibration buttons, message delete/Re-STT controls, and topbar control buttons when logged out
  document
    .querySelectorAll('#btn-calibrate-all, .btn-cal, #btn-sig-zoom-cal, #btn-discover, #btn-reload-plan, #select-all-tx, .tx-sel, .btn-retranscribe')
    .forEach((el) => {
      const isCalRunning = el.classList.contains('calibrating');
      el.disabled = !allowEdit || isCalRunning;
      if (!allowEdit) {
        if (el.id === 'select-all-tx' || el.classList.contains('tx-sel')) el.checked = false;
        el.title = 'Sign in required';
      }
    });

  if (typeof updateBulkDeleteBtn === 'function') {
    updateBulkDeleteBtn();
  }
}

async function loadAuthMe() {
  try {
    const data = await api('/api/auth/me');
    state.authEnabled = Boolean(data.auth_enabled);
    state.user = state.authEnabled ? (data.user || null) : null;
  } catch {
    state.authEnabled = false;
    state.user = null;
  }
  applyAuthUIState();
  if (state.authEnabled && state.user && state.user.role === 'admin') {
    loadUsers();
  }
}

async function loadUsers() {
  if (!state.user || state.user.role !== 'admin') return;
  try {
    const data = await api('/api/users');
    state.users = data.users || [];
    renderUsers();
  } catch (err) {
    toast(err.message, true);
  }
}

function renderUsers() {
  const tbody = document.getElementById('users-tbody');
  const cntBadge = document.getElementById('users-count-badge');
  if (cntBadge) cntBadge.textContent = String((state.users || []).length);
  if (!tbody) return;
  if (!state.users || !state.users.length) {
    tbody.innerHTML = '<tr><td colspan="4" class="empty-state">No users found.</td></tr>';
    return;
  }
  const meId = state.user ? Number(state.user.id) : null;
  tbody.innerHTML = state.users
    .map((u) => {
      const isSelf = meId === Number(u.id);
      const isAdmin = u.role === 'admin';
      return `
      <tr data-user-id="${u.id}">
        <td>
          <strong>${esc(u.username)}</strong>
          ${isSelf ? '<span class="badge badge-blue badge-sm" style="margin-left:6px">YOU</span>' : ''}
        </td>
        <td><span class="badge ${isAdmin ? 'badge-amber' : 'badge-muted'}">${esc(u.role.toUpperCase())}</span></td>
        <td class="small mono">${esc(fmtTime(u.created_at))}</td>
        <td style="white-space:nowrap">
          <button type="button" class="btn btn-secondary btn-sm btn-usr-reset">Reset Password</button>
          <button type="button" class="btn btn-secondary btn-sm btn-usr-role" ${isSelf ? 'disabled title="Cannot change your own role here"' : ''}>${isAdmin ? 'Make User' : 'Make Admin'}</button>
          <button type="button" class="btn btn-danger btn-sm btn-usr-del" ${isSelf ? 'disabled title="Cannot delete your own account"' : ''}>Delete</button>
        </td>
      </tr>`;
    })
    .join('');

  tbody.querySelectorAll('tr[data-user-id]').forEach((row) => {
    const uid = Number(row.dataset.userId);
    const u = state.users.find((x) => Number(x.id) === uid);
    if (!u) return;

    row.querySelector('.btn-usr-reset')?.addEventListener('click', async () => {
      const nextPwd = prompt(`Enter new password for "${u.username}" (min 4 characters):`);
      if (nextPwd === null) return;
      if (nextPwd.length < 4) {
        toast('Password must be at least 4 characters', true);
        return;
      }
      try {
        const res = await api(`/api/users/${uid}`, {
          method: 'PATCH',
          body: JSON.stringify({ password: nextPwd }),
        });
        state.users = res.users || state.users;
        renderUsers();
        toast(`Updated password for ${u.username}`);
      } catch (err) {
        toast(err.message, true);
      }
    });

    row.querySelector('.btn-usr-role')?.addEventListener('click', async () => {
      const nextRole = u.role === 'admin' ? 'user' : 'admin';
      try {
        const res = await api(`/api/users/${uid}`, {
          method: 'PATCH',
          body: JSON.stringify({ role: nextRole }),
        });
        state.users = res.users || state.users;
        renderUsers();
        toast(`${u.username} role changed to ${nextRole.toUpperCase()}`);
      } catch (err) {
        toast(err.message, true);
      }
    });

    row.querySelector('.btn-usr-del')?.addEventListener('click', async () => {
      if (!confirm(`Delete user "${u.username}"? Their active sessions will be revoked immediately.`)) return;
      try {
        const res = await api(`/api/users/${uid}`, { method: 'DELETE' });
        state.users = res.users || [];
        renderUsers();
        toast(`Deleted user ${u.username}`);
      } catch (err) {
        toast(err.message, true);
      }
    });
  });
}

// ---- Tabs ----
document.querySelectorAll('.tab').forEach((btn) => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach((b) => b.classList.remove('active'));
    document.querySelectorAll('.tab-panel').forEach((p) => p.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add('active');
    if (btn.dataset.tab === 'discovery') {
      requestAnimationFrame(drawDiscoverySpectrum);
    } else if (btn.dataset.tab === 'ism') {
      loadIsmSensors();
    } else if (btn.dataset.tab === 'users') {
      loadUsers();
    }
  });
});

// ---- Rendering: Header Status ----
function renderHeader() {
  const dsp = state.workers.dsp || {};
  const stt = state.workers.stt || {};

  const pillDsp = document.getElementById('pill-dsp');
  pillDsp.className = `pill ${dsp.connected ? 'ok' : ''}`;
  pillDsp.innerHTML = `<span class="dot"></span> DSP: <strong>${dsp.connected ? 'Online' : 'Offline'}</strong>`;

  const sttMeta = stt.meta || {};
  const sttLabel = stt.connected
    ? `${sttMeta.loaded_model || state.settings.whisper_model || 'Ready'}${sttMeta.queue_depth ? ` (Q:${sttMeta.queue_depth})` : ''}`
    : 'Offline';
  const pillStt = document.getElementById('pill-stt');
  pillStt.className = `pill ${stt.connected ? (sttMeta.loading ? 'warn' : 'ok') : ''}`;
  pillStt.innerHTML = `<span class="dot"></span> STT: <strong>${esc(sttLabel)}</strong>`;

  const activeTuners = state.devices.filter((d) => d.status === 'running').length;
  const enabledCh = state.channels.filter((c) => c.enabled).length;
  const shownTx = typeof getFilteredSortedTranscriptions === 'function'
    ? getFilteredSortedTranscriptions().length
    : state.transcriptions.length;
  document.getElementById('pill-stats').textContent =
    `${activeTuners}/${state.devices.length} Tuners · ${enabledCh} Ch · ${shownTx} Shown`;

  renderPresenceUI();
  renderWhisperStatusBar();
}

function fmtUptime(totalSec) {
  const s = Math.max(0, Math.floor(Number(totalSec || 0)));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (d > 0) return `${d}d ${h}h ${m}m`;
  if (h > 0) return `${h}h ${String(m).padStart(2, '0')}m ${String(sec).padStart(2, '0')}s`;
  return `${m}m ${String(sec).padStart(2, '0')}s`;
}

function renderUptimeTick() {
  const el = document.getElementById('uptime-val');
  const pill = document.getElementById('pill-uptime');
  const p = state.presence;
  if (!el || !p || !p.started_at) return;
  const startMs = Date.parse(p.started_at);
  if (!Number.isFinite(startMs)) return;
  const sec = Math.max(0, Math.floor((Date.now() - startMs) / 1000));
  el.textContent = fmtUptime(sec);
  if (pill) pill.title = `Server started ${new Date(startMs).toLocaleString()}`;
}

function renderPresenceUI() {
  const p = state.presence || { viewer_count: 0, unique_viewers_all_time: 0, viewers: [] };
  const cnt = Number(p.viewer_count || (Array.isArray(p.viewers) ? p.viewers.length : 0));
  const uniq = Number(p.unique_viewers_all_time || 0);
  const cntEl = document.getElementById('viewers-count-val');
  if (cntEl) cntEl.textContent = String(cnt);
  const uniqEl = document.getElementById('viewers-unique-val');
  if (uniqEl) uniqEl.textContent = String(uniq);
  const popCnt = document.getElementById('viewers-pop-count');
  if (popCnt) popCnt.textContent = `${cnt} live`;
  const popUniq = document.getElementById('viewers-pop-unique');
  if (popUniq) popUniq.textContent = `${uniq} all-time`;
  renderUptimeTick();

  const listEl = document.getElementById('viewers-pop-list');
  if (!listEl) return;
  const viewers = Array.isArray(p.viewers) ? p.viewers : [];
  if (!viewers.length) {
    listEl.innerHTML = '<div class="small muted">No active viewers</div>';
    return;
  }
  const nowMs = Date.now();
  listEl.innerHTML = viewers
    .map((v) => {
      const isMe = state.myViewerId != null && Number(v.id) === Number(state.myViewerId);
      const roleTag = v.role === 'admin'
        ? '<span class="badge badge-amber badge-sm">ADMIN</span>'
        : (v.role === 'user' ? '<span class="badge badge-blue badge-sm">USER</span>' : '');
      const connMs = v.connected_at ? Date.parse(v.connected_at) : NaN;
      const durStr = Number.isFinite(connMs) ? fmtUptime((nowMs - connMs) / 1000) : '—';
      const ipStr = v.ip ? `<span class="mono">${esc(v.ip)}</span>` : '';
      return `
        <div class="viewer-row">
          <div class="viewer-row-left">
            <span class="viewer-dot"></span>
            <strong>${esc(v.label || 'Guest')}</strong>
            ${roleTag}
            ${isMe ? '<span class="badge badge-green badge-sm">YOU</span>' : ''}
          </div>
          <div class="viewer-row-meta">
            ${ipStr}
            <span class="mono">${durStr}</span>
          </div>
        </div>`;
    })
    .join('');
}

function renderWhisperStatusBar() {
  const bar = document.getElementById('whisper-statusbar');
  if (!bar) return;

  const stt = state.workers.stt || {};
  const meta = stt.meta || {};
  const connected = Boolean(stt.connected);
  const rawState = String(meta.state || (meta.loading ? 'loading' : meta.current_job ? 'transcribing' : 'idle')).toLowerCase();

  let cssState = 'state-offline';
  let stateText = 'Whisper: Offline';
  let actionText = 'STT worker disconnected — waiting to reconnect...';

  if (connected) {
    if (meta.loading || rawState === 'loading') {
      cssState = 'state-loading';
      stateText = 'Whisper: Loading Model';
      actionText = meta.action || `Loading model ${meta.loaded_model || state.settings.whisper_model || ''}...`;
    } else if (rawState === 'transcribing' || rawState === 'retranscribing' || meta.current_job) {
      cssState = 'state-active';
      stateText = rawState === 'retranscribing' ? 'Whisper: Re-STT' : 'Whisper: Transcribing';
      actionText = meta.action || `Transcribing ${meta.current_label || meta.current_job}`;
    } else {
      cssState = 'state-idle';
      stateText = 'Whisper: Idle';
      if (meta.last_action) {
        const dur = meta.last_elapsed_sec != null ? ` (${Number(meta.last_elapsed_sec).toFixed(1)}s)` : '';
        actionText = `Idle — watching queue · Last: ${meta.last_action}${dur}`;
      } else {
        actionText = meta.action || 'Idle — watching queue';
      }
    }
  }

  bar.className = `whisper-statusbar ${cssState}`;
  document.getElementById('wsb-state').textContent = stateText;

  const modelName = meta.loaded_model || state.settings.whisper_model || '—';
  const computeTag = meta.compute ? ` · ${meta.compute}` : '';
  document.getElementById('wsb-model').textContent = `${modelName}${computeTag}`;
  document.getElementById('wsb-action').textContent = actionText;

  const elapsedEl = document.getElementById('wsb-elapsed');
  if (connected && cssState === 'state-active' && meta.job_started_at) {
    const sec = Math.max(0, (Date.now() - Date.parse(meta.job_started_at)) / 1000);
    elapsedEl.textContent = `${sec.toFixed(1)}s`;
    elapsedEl.classList.remove('hidden');
  } else {
    elapsedEl.textContent = '';
    elapsedEl.classList.add('hidden');
  }

  const qDepth = Number(meta.queue_depth ?? 0);
  const qBtn = document.getElementById('wsb-queue-btn');
  document.getElementById('wsb-queue-count').textContent = String(qDepth);
  qBtn.classList.toggle('has-items', qDepth > 0);
  qBtn.title = qDepth > 0
    ? `${qDepth} clip(s) waiting in Whisper queue — click to view`
    : 'Whisper queue is empty — click to open Live Feed';

  const processed = Number(meta.processed_count ?? 0);
  document.getElementById('wsb-done').textContent = `Done: ${processed}`;
}

setInterval(() => {
  const meta = (state.workers.stt && state.workers.stt.meta) || {};
  if (state.workers.stt && state.workers.stt.connected && meta.job_started_at) {
    const el = document.getElementById('wsb-elapsed');
    if (el && !el.classList.contains('hidden')) {
      const sec = Math.max(0, (Date.now() - Date.parse(meta.job_started_at)) / 1000);
      el.textContent = `${sec.toFixed(1)}s`;
    }
  }
}, 250);

const wsbQueueBtn = document.getElementById('wsb-queue-btn');
if (wsbQueueBtn) {
  wsbQueueBtn.addEventListener('click', () => {
    const liveTabBtn = document.querySelector('.tab[data-tab="live"]');
    if (liveTabBtn) liveTabBtn.click();
    const statusSel = document.getElementById('feed-status');
    const qDepth = Number((state.workers.stt && state.workers.stt.meta && state.workers.stt.meta.queue_depth) || 0);
    if (statusSel) {
      statusSel.value = qDepth > 0 ? 'queued' : '';
      loadTranscriptions();
    }
  });
}

// ---- Rendering: Live Signal Bar ----
const sigSquelchTimers = new Map();
const SIG_HISTORY_MAX_MS = 300000; // Always retain 5 minutes so switching 30s/60s/5m is instant
const SIG_VIEW_WINDOWS = {
  '30s': { ms: 30000, label: '-30s', divs: 3 },
  '60s': { ms: 60000, label: '-60s', divs: 3 },
  '5m': { ms: 300000, label: '-5m', divs: 5 },
};

function isSigGraphMode() {
  return state.sigViewMode !== 'bar';
}

function recordSignalHistory(enabledChannels, liveById) {
  const now = Date.now();
  const cutoff = now - SIG_HISTORY_MAX_MS - 3000;
  for (const ch of enabledChannels) {
    const chId = Number(ch.id);
    const live = liveById.get(chId);
    let arr = state.sigHistory.get(chId);
    if (!arr) {
      arr = [];
      state.sigHistory.set(chId, arr);
    }
    arr.push({
      t: now,
      snr: live ? Number(live.snr_db || 0) : null,
      open: Boolean(live && live.squelch_open),
    });
    while (arr.length > 0 && arr[0].t < cutoff) {
      arr.shift();
    }
  }
}

function drawSigCardGraph(card, chId, closeDb, openDb) {
  const canvas = card.querySelector('.sig-graph');
  if (!canvas) return;
  const winCfg = SIG_VIEW_WINDOWS[state.sigViewMode] || SIG_VIEW_WINDOWS['30s'];
  const winMs = winCfg.ms;

  const rect = canvas.getBoundingClientRect();
  const cssW = Math.max(160, rect.width || 240);
  const cssH = 68;
  const dpr = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) {
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);
  }

  const ctx = canvas.getContext('2d');
  ctx.save();
  ctx.scale(dpr, dpr);

  ctx.fillStyle = '#111';
  ctx.fillRect(0, 0, cssW, cssH);

  const padT = 5;
  const padB = 5;
  const plotH = cssH - padT - padB;
  const maxSnr = 35;
  const snrToY = (db) => {
    const clamped = Math.max(0, Math.min(maxSnr, db));
    return padT + plotH * (1 - clamped / maxSnr);
  };

  // Faint horizontal dB guide lines (10, 20, 30 dB) + vertical time ticks
  ctx.strokeStyle = 'rgba(51, 65, 85, 0.35)';
  ctx.lineWidth = 1;
  for (const db of [10, 20, 30]) {
    const y = snrToY(db);
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(cssW, y);
    ctx.stroke();
  }
  for (let d = 1; d < winCfg.divs; d++) {
    const x = (d / winCfg.divs) * cssW;
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, cssH);
    ctx.stroke();
  }

  // Shaded hysteresis band between Close and Open
  const yOpen = snrToY(openDb);
  const yClose = snrToY(closeDb);
  const yTop = Math.min(yOpen, yClose);
  const yBot = Math.max(yOpen, yClose);
  ctx.fillStyle = 'rgba(251, 191, 36, 0.14)';
  ctx.fillRect(0, yTop, cssW, Math.max(1, yBot - yTop));

  // Close threshold line (amber dashed)
  ctx.save();
  ctx.setLineDash([4, 3]);
  ctx.strokeStyle = 'rgba(251, 191, 36, 0.85)';
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(0, yClose);
  ctx.lineTo(cssW, yClose);
  ctx.stroke();

  // Open threshold line (red dashed)
  ctx.strokeStyle = 'rgba(248, 113, 113, 0.9)';
  ctx.beginPath();
  ctx.moveTo(0, yOpen);
  ctx.lineTo(cssW, yOpen);
  ctx.stroke();
  ctx.restore();

  // Rolling SNR trace (peak-preserving downsampling when > cssW points, e.g. 5m window)
  const hist = state.sigHistory.get(chId) || [];
  const now = Date.now();
  const tStart = now - winMs;

  if (hist.length > 0) {
    const segments = [];
    let cur = [];
    for (const pt of hist) {
      if (pt.t < tStart - 1000) continue;
      if (pt.snr === null) {
        if (cur.length) {
          segments.push(cur);
          cur = [];
        }
      } else {
        cur.push(pt);
      }
    }
    if (cur.length) segments.push(cur);

    // Peak-preserve downsample long segments into pixel columns so brief bursts stay visible at 5m
    const maxPts = Math.max(120, Math.round(cssW));
    const downsampleSeg = (seg) => {
      if (seg.length <= maxPts) return seg;
      const buckets = new Map();
      for (const pt of seg) {
        const col = Math.max(0, Math.min(maxPts - 1, Math.floor(((pt.t - tStart) / winMs) * maxPts)));
        const ex = buckets.get(col);
        if (!ex || pt.snr > ex.snr) {
          buckets.set(col, { t: pt.t, snr: pt.snr, open: ex ? (ex.open || pt.open) : pt.open });
        } else if (pt.open) {
          ex.open = true;
        }
      }
      return [...buckets.entries()].sort((a, b) => a[0] - b[0]).map((e) => e[1]);
    };

    for (const rawSeg of segments) {
      const seg = downsampleSeg(rawSeg);
      if (!seg.length) continue;

      // Area fill
      ctx.beginPath();
      seg.forEach((pt, idx) => {
        const x = ((pt.t - tStart) / winMs) * cssW;
        const y = snrToY(pt.snr);
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      const lastX = ((seg[seg.length - 1].t - tStart) / winMs) * cssW;
      const firstX = ((seg[0].t - tStart) / winMs) * cssW;
      ctx.lineTo(lastX, cssH - padB);
      ctx.lineTo(firstX, cssH - padB);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, padT, 0, cssH);
      grad.addColorStop(0, 'rgba(56, 189, 248, 0.30)');
      grad.addColorStop(1, 'rgba(56, 189, 248, 0.02)');
      ctx.fillStyle = grad;
      ctx.fill();

      // Stroke line colored green while squelch open, cyan otherwise
      ctx.lineWidth = 1.5;
      for (let i = 1; i < seg.length; i++) {
        const p0 = seg[i - 1];
        const p1 = seg[i];
        ctx.beginPath();
        ctx.moveTo(((p0.t - tStart) / winMs) * cssW, snrToY(p0.snr));
        ctx.lineTo(((p1.t - tStart) / winMs) * cssW, snrToY(p1.snr));
        ctx.strokeStyle = p1.open ? '#22c55e' : '#38bdf8';
        ctx.stroke();
      }

      // Leading live point dot if recent (<1s)
      const tail = seg[seg.length - 1];
      if (now - tail.t < 1000) {
        const tx = ((tail.t - tStart) / winMs) * cssW;
        const ty = snrToY(tail.snr);
        ctx.beginPath();
        ctx.arc(tx, ty, 2.5, 0, Math.PI * 2);
        ctx.fillStyle = tail.open ? '#4ade80' : '#38bdf8';
        ctx.fill();
      }
    }
  }

  // Tiny subtle scale label
  ctx.fillStyle = 'rgba(143, 163, 192, 0.55)';
  ctx.font = '9px ui-monospace, monospace';
  ctx.fillText('35dB', cssW - 26, 11);
  ctx.fillText(winCfg.label, 3, cssH - 3);

  ctx.restore();
}

function getGlobalOffsetDb() {
  const n = Number(state.settings.squelch_global_offset_db ?? 0);
  return Number.isFinite(n) ? Math.max(-3, Math.min(6, n)) : 0;
}

function effectiveThresholds(closeDb, openDb, offsetDb = getGlobalOffsetDb()) {
  const effOpen = Math.max(1.0, openDb + offsetDb);
  const effClose = Math.max(0.5, Math.min(effOpen, closeDb + offsetDb));
  return { effClose, effOpen };
}

function updateSigCardMarkers(card, closeDb, openDb, offsetDb = getGlobalOffsetDb()) {
  const { effClose, effOpen } = effectiveThresholds(closeDb, openDb, offsetDb);
  const closePct = Math.max(1, Math.min(98, (effClose / 35) * 100));
  const openPct = Math.max(1, Math.min(98, (effOpen / 35) * 100));
  const lo = Math.min(closePct, openPct);
  const hi = Math.max(closePct, openPct);

  const bandEl = card.querySelector('.sig-hyst-band');
  bandEl.style.left = `${lo.toFixed(1)}%`;
  bandEl.style.width = `${Math.max(0, hi - lo).toFixed(1)}%`;

  const closeEl = card.querySelector('.sig-thresh-close');
  closeEl.style.left = `${closePct.toFixed(1)}%`;
  closeEl.title = `Effective Squelch Close: ${effClose.toFixed(1)} dB`;

  const openEl = card.querySelector('.sig-thresh-open');
  openEl.style.left = `${openPct.toFixed(1)}%`;
  openEl.title = `Effective Squelch Open: ${effOpen.toFixed(1)} dB`;

  const trimTag = Math.abs(offsetDb) >= 0.05 ? ` (${offsetDb > 0 ? '+' : ''}${offsetDb.toFixed(1)})` : '';
  card.querySelector('.sq-close-val').textContent = `${closeDb.toFixed(1)}${trimTag}`;
  card.querySelector('.sq-open-val').textContent = `${openDb.toFixed(1)}${trimTag}`;

  if (isSigGraphMode()) {
    const chId = Number(card.dataset.sigChId);
    drawSigCardGraph(card, chId, effClose, effOpen);
  }
}

function scheduleSigSquelchSave(chId, closeDb, openDb, immediate = false) {
  const prev = sigSquelchTimers.get(chId);
  if (prev) clearTimeout(prev);

  const doSave = async () => {
    sigSquelchTimers.delete(chId);
    try {
      await api(`/api/channels/${chId}`, {
        method: 'PATCH',
        body: JSON.stringify({
          squelch_close_db: closeDb,
          squelch_open_db: openDb,
        }),
      });
      const localCh = state.channels.find((x) => x.id === chId);
      if (localCh) {
        localCh.squelch_close_db = closeDb;
        localCh.squelch_open_db = openDb;
      }
    } catch (err) {
      toast(err.message, true);
    }
  };

  if (immediate) doSave();
  else sigSquelchTimers.set(chId, setTimeout(doSave, 180));
}

function formatProtoPillHtml(protoRaw, { compact = false, invert = false } = {}) {
  const p = String(protoRaw || '').toLowerCase().trim();
  const sm = compact ? ' badge-sm' : '';
  let cls = 'badge-muted';
  let label = p.toUpperCase();
  if (p === 'nxdn48' || p === 'nxdn') {
    cls = 'badge-nxdn48';
    label = 'NXDN48';
  } else if (p === 'nxdn96') {
    cls = 'badge-nxdn96';
    label = 'NXDN96';
  } else if (p === 'dmr') {
    cls = 'badge-dmr';
    label = 'DMR';
  } else if (p === 'p25' || p === 'p25p1' || p === 'p25p2') {
    cls = 'badge-p25';
    label = p.toUpperCase();
  } else if (p === 'ysf' || p === 'dstar' || p === 'digital') {
    cls = 'badge-blue';
    label = p === 'dstar' ? 'D-STAR' : p.toUpperCase();
  } else if (p === 'ism' || p === 'rtl_433') {
    cls = 'badge-green';
    label = 'ISM';
  } else if (['lora', 'meshtastic', 'meshcore', 'lorawan', 'cdp'].includes(p)) {
    cls = 'badge-amber';
    label = p.toUpperCase();
  }
  const invHtml = invert ? ` <span class="badge badge-amber${sm}" title="Inverted polarity (-xn / -xr)">INV</span>` : '';
  return `<span class="badge ${cls}${sm}">${esc(label)}</span>${invHtml}`;
}

function parseTxMetadata(tx) {
  if (tx && tx.metadata && typeof tx.metadata === 'object') return tx.metadata;
  if (tx && typeof tx.metadata_json === 'string' && tx.metadata_json) {
    try {
      return JSON.parse(tx.metadata_json);
    } catch {
      // ignore malformed JSON
    }
  }
  // Fallback: extract protocol/RAN/TG/RID tags from historical label suffix or channel modulation
  const lbl = String((tx && tx.label) || '');
  const mBr = lbl.match(/\[([^\]]+)\]\s*$/);
  const tagStr = mBr ? mBr[1] : '';
  const ch = state.channels.find((c) => Number(c.id) === Number(tx && tx.channel_id));
  const modLow = String((ch && ch.modulation) || '').toLowerCase();
  let proto = '';
  if (/NXDN96/i.test(tagStr) || modLow === 'nxdn96') proto = 'NXDN96';
  else if (/NXDN48|\bNXDN\b/i.test(tagStr) || modLow === 'nxdn48' || modLow === 'nxdn') proto = 'NXDN48';
  else if (/\bDMR\b/i.test(tagStr) || modLow === 'dmr') proto = 'DMR';
  else if (/\bP25/i.test(tagStr) || modLow === 'p25') proto = 'P25';
  else if (/\bYSF\b/i.test(tagStr) || modLow === 'ysf') proto = 'YSF';
  else if (/\bD-?STAR\b/i.test(tagStr) || modLow === 'dstar') proto = 'D-STAR';

  if (!proto && !tagStr) return null;
  const ranM = tagStr.match(/\bRAN\s*[:=]?\s*(\d+)/i);
  const tgM = tagStr.match(/\bTG\s*[:=]?\s*(\d+)/i);
  const ridM = tagStr.match(/\b(?:RID|SRC)\s*[:=]?\s*(\d+)/i);
  const ccM = tagStr.match(/\bCC\s*[:=]?\s*(\d+)/i);
  const nacM = tagStr.match(/\bNAC\s*[:=]?\s*([0-9A-Fa-f]{2,4})/i);
  return {
    proto: proto || null,
    ran: ranM ? Number(ranM[1]) : null,
    tg: tgM ? tgM[1] : null,
    rid: ridM ? ridM[1] : null,
    cc: ccM ? Number(ccM[1]) : null,
    nac: nacM ? nacM[1].toUpperCase() : null,
    encrypted: /\bENC\b|Encrypted/i.test(tagStr),
  };
}

function txMetaPillsHtml(tx) {
  const md = parseTxMetadata(tx);
  if (!md) return '';
  const pills = [];
  if (md.proto) pills.push(formatProtoPillHtml(md.proto, { compact: true }));
  if (md.ran !== null && md.ran !== undefined && md.ran !== '') {
    pills.push(`<span class="badge badge-dv-tag">RAN ${esc(md.ran)}</span>`);
  }
  if (md.cc !== null && md.cc !== undefined && md.cc !== '') {
    pills.push(`<span class="badge badge-dv-tag">CC ${esc(md.cc)}</span>`);
  }
  if (md.nac) {
    pills.push(`<span class="badge badge-dv-tag">NAC ${esc(md.nac)}</span>`);
  }
  if (md.tg) {
    pills.push(`<span class="badge badge-dv-tag">TG ${esc(md.tg)}</span>`);
  }
  if (md.rid) {
    pills.push(`<span class="badge badge-dv-tag">RID ${esc(md.rid)}</span>`);
  }
  if (md.encrypted) {
    pills.push('<span class="badge badge-red badge-sm">ENC</span>');
  }
  return pills.length ? `<div class="tx-meta-pills">${pills.join('')}</div>` : '';
}

function updateChannelInvertVisibility() {
  const modEl = document.getElementById('ch-mod');
  const wrap = document.getElementById('ch-invert-wrap');
  const lbl = document.getElementById('ch-invert-label');
  if (!modEl || !wrap) return;
  const m = modEl.value;
  const show = m === 'nxdn48' || m === 'nxdn96' || m === 'dmr';
  wrap.classList.toggle('hidden', !show);
  if (lbl) {
    lbl.textContent = m === 'dmr' ? 'Invert Polarity (-xr)' : 'Invert Polarity (-xn)';
  }
}

function renderSignalBar() {
  const grid = document.getElementById('signal-grid');
  const liveList = (state.telemetry && state.telemetry.channels) || [];
  const devList = (state.telemetry && state.telemetry.devices) || [];

  const summary = document.getElementById('active-window-summary');
  if (devList.length > 0) {
    summary.textContent = devList
      .map((d) => {
        if (d.mode === 'scheduled') {
          const rem = fmtDurCompact(d.remaining_sec || 0);
          const da = d.dead_air_sec > 0 ? `, dead air ${Math.round(d.dead_air_elapsed_sec || 0)}/${Math.round(d.dead_air_sec)}s` : '';
          return `${d.label}: SCHEDULED "${d.schedule_name || ''}" (${rem} left${da})`;
        }
        const holdTag = d.hold_channel_id != null ? ' · 🔒 HOLD' : '';
        const hopInfo = d.mode === 'window_scan' && d.dwell_ms && d.hold_channel_id == null ? `, ${d.dwell_ms}ms/hop` : '';
        const ovfInfo = d.overflows ? `, OVF:${d.overflows}` : '';
        return `${d.label}: ${d.mode}${holdTag} @ ${fmtMHz(d.center_hz)} (${(d.sample_rate / 1e6).toFixed(2)} MS/s${hopInfo}${ovfInfo})`;
      })
      .join('  |  ');
  } else {
    summary.textContent = 'No running tuners.';
  }

  // Index live telemetry by channel_id
  const liveById = new Map();
  for (const t of liveList) {
    liveById.set(Number(t.channel_id), t);
  }

  // Build device id -> label map for tuner display
  const devLabelById = new Map();
  for (const d of state.devices) {
    devLabelById.set(Number(d.id), d.label || `${d.driver} #${d.id}`);
  }
  for (const d of devList) {
    if (d.device_id != null && d.label) {
      devLabelById.set(Number(d.device_id), d.label);
    }
  }

  const resolveTunerName = (ch, live) => {
    const chId = Number(ch.id);
    if (live && live.device_id != null) {
      const lbl = devLabelById.get(Number(live.device_id)) || `Tuner #${live.device_id}`;
      state.lastTunerByCh.set(chId, lbl);
      return lbl;
    }
    for (const d of state.devices) {
      const wins = d.assigned_window && d.assigned_window.windows;
      if (Array.isArray(wins) && wins.some((w) => Array.isArray(w.channel_ids) && w.channel_ids.includes(chId))) {
        const lbl = d.label || `${d.driver} #${d.id}`;
        state.lastTunerByCh.set(chId, lbl);
        return lbl;
      }
    }
    if (state.lastTunerByCh.has(chId)) return state.lastTunerByCh.get(chId);
    if (ch.preferred_device_id && devLabelById.has(Number(ch.preferred_device_id))) {
      return devLabelById.get(Number(ch.preferred_device_id));
    }
    return 'Unassigned';
  };

  // Always show ALL enabled channels in steady order (cards never pop in/out during window scans!)
  const enabledChannels = state.channels.filter((c) => Boolean(c.enabled));
  grid.classList.toggle('graph-mode', isSigGraphMode());

  if (enabledChannels.length === 0) {
    grid.innerHTML = '<div class="empty-state">No enabled channels. Enable channels in Channel Manager.</div>';
    return;
  }

  recordSignalHistory(enabledChannels, liveById);

  // Remove empty-state placeholder if present
  const emptyEl = grid.querySelector('.empty-state');
  if (emptyEl) emptyEl.remove();

  // Remove cards only if a channel was disabled or deleted
  const enabledIdSet = new Set(enabledChannels.map((c) => String(c.id)));
  grid.querySelectorAll('.sig-card[data-sig-ch-id]').forEach((el) => {
    if (!enabledIdSet.has(el.dataset.sigChId)) el.remove();
  });

  for (const ch of enabledChannels) {
    const chId = Number(ch.id);
    const chKey = String(chId);
    const live = liveById.get(chId);
    const isMonitoring = Boolean(live);
    const isOpen = Boolean(live && live.squelch_open);
    const isStaging = Boolean(live && live.staging && !isOpen);

    const snr = live ? Number(live.snr_db || 0) : null;
    const nf = live ? Number(live.noise_floor_db) : null;
    const rssi = live ? Number(live.rssi_db) : null;
    const openDb = Number((live ? live.squelch_open_db : ch.squelch_open_db) ?? 10);
    const closeDb = Number((live ? live.squelch_close_db : ch.squelch_close_db) ?? 6);
    const pct = snr !== null ? Math.max(0, Math.min(100, (snr / 35) * 100)) : 0;

    let card = grid.querySelector(`.sig-card[data-sig-ch-id="${chKey}"]`);
    if (!card) {
      card = document.createElement('div');
      card.className = 'sig-card waiting';
      card.dataset.sigChId = chKey;
      card.dataset.dragging = '0';
      card.innerHTML = `
        <div class="sig-top">
          <div class="sig-title-wrap">
            <span class="sig-mon-dot"></span>
            <span class="sig-label"></span>
            <span class="sig-proto-slot"></span>
          </div>
          <div class="sig-status-slot">
            <span class="sig-status-text"></span>
            <button type="button" class="btn-sig-hold" title="Hold tuner on this channel &amp; listen live with squelch" aria-label="Hold and listen to channel">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"></polygon>
                <path d="M15.54 8.46a5 5 0 0 1 0 7.07"></path>
                <path d="M19.07 4.93a10 10 0 0 1 0 14.14"></path>
              </svg>
            </button>
            <button type="button" class="btn-sig-zoom" title="Zoom for closer view" aria-label="Zoom channel monitor">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <circle cx="11" cy="11" r="7"></circle>
                <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
                <line x1="11" y1="8" x2="11" y2="14"></line>
                <line x1="8" y1="11" x2="14" y2="11"></line>
              </svg>
            </button>
          </div>
        </div>
        <div class="sig-meter">
          <div class="sig-fill"></div>
          <div class="sig-hyst-band"></div>
          <div class="sig-thresh sig-thresh-close"></div>
          <div class="sig-thresh sig-thresh-open"></div>
        </div>
        <div class="sig-graph-wrap">
          <canvas class="sig-graph" height="68"></canvas>
        </div>
        <div class="sig-meta">
          <span class="sig-snr"></span>
          <span class="sig-nf"></span>
          <span class="sig-rssi"></span>
        </div>
        <div class="sig-sq-controls">
          <div class="sig-sq-row">
            <span class="sig-sq-lbl"><span class="sig-sq-dot open"></span>Open <strong class="sq-open-val"></strong></span>
            <input type="range" class="sq-open-slider" min="1" max="32" step="0.5" title="Squelch Open SNR (dB)" />
          </div>
          <div class="sig-sq-row">
            <span class="sig-sq-lbl"><span class="sig-sq-dot close"></span>Close <strong class="sq-close-val"></strong></span>
            <input type="range" class="sq-close-slider" min="0.5" max="30" step="0.5" title="Squelch Close SNR (dB)" />
          </div>
          <div class="sig-sq-actions">
            <span class="sig-tuner-name" title="Assigned SDR Tuner">—</span>
            <button type="button" class="btn-cal" title="Measure idle noise jitter for 60s and set Open/Close automatically">Calibrate (60s)</button>
          </div>
        </div>`;

      const holdBtn = card.querySelector('.btn-sig-hold');
      holdBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleChannelHold(chId);
      });

      const zoomBtn = card.querySelector('.btn-sig-zoom');
      zoomBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        openSigZoomModal(chId);
      });

      const calBtn = card.querySelector('.btn-cal');
      calBtn.addEventListener('click', async () => {
        try {
          await api(`/api/channels/${chId}/calibrate`, {
            method: 'POST',
            body: JSON.stringify({ duration_sec: 60 }),
          });
          calBtn.classList.add('calibrating');
          calBtn.textContent = 'Cal 60s...';
          toast(`Started 60s squelch calibration on ${ch.label}`);
        } catch (err) {
          toast(err.message, true);
        }
      });

      const openSlider = card.querySelector('.sq-open-slider');
      const closeSlider = card.querySelector('.sq-close-slider');
      if (!canEdit()) {
        openSlider.disabled = true;
        closeSlider.disabled = true;
      }

      const startDrag = () => { card.dataset.dragging = '1'; };
      const endDrag = () => {
        card.dataset.dragging = '0';
        const oVal = Number(openSlider.value);
        const cVal = Number(closeSlider.value);
        scheduleSigSquelchSave(chId, cVal, oVal, true);
      };

      openSlider.addEventListener('pointerdown', startDrag);
      closeSlider.addEventListener('pointerdown', startDrag);
      openSlider.addEventListener('change', endDrag);
      closeSlider.addEventListener('change', endDrag);

      openSlider.addEventListener('input', () => {
        let oVal = Number(openSlider.value);
        let cVal = Number(closeSlider.value);
        if (cVal > oVal) {
          cVal = oVal;
          closeSlider.value = String(cVal);
        }
        updateSigCardMarkers(card, cVal, oVal);
        scheduleSigSquelchSave(chId, cVal, oVal, false);
      });

      closeSlider.addEventListener('input', () => {
        let oVal = Number(openSlider.value);
        let cVal = Number(closeSlider.value);
        if (cVal > oVal) {
          oVal = cVal;
          openSlider.value = String(oVal);
        }
        updateSigCardMarkers(card, cVal, oVal);
        scheduleSigSquelchSave(chId, cVal, oVal, false);
      });

      grid.appendChild(card);
    }

    const isHeld = Boolean(
      (state.channelHold && state.channelHold.active && Number(state.channelHold.channel_id) === chId) ||
      (live && live.held)
    );
    card.classList.toggle('open', isOpen);
    card.classList.toggle('held', isHeld);
    card.classList.toggle('monitoring', isMonitoring && !isOpen);
    card.classList.toggle('waiting', !isMonitoring);

    const holdBtnEl = card.querySelector('.btn-sig-hold');
    if (holdBtnEl) {
      holdBtnEl.classList.toggle('active', isHeld);
      holdBtnEl.title = isHeld
        ? 'Release Hold & resume normal scanning'
        : 'Hold tuner on this channel & listen live with squelch';
    }

    const labelEl = card.querySelector('.sig-label');
    if (labelEl.textContent !== ch.label) {
      labelEl.textContent = ch.label;
      labelEl.title = ch.label;
    }

    const protoSlot = card.querySelector('.sig-proto-slot');
    if (protoSlot) {
      const modStr = String(ch.modulation || 'nfm').toLowerCase();
      const invFlag = Boolean(ch.invert_polarity);
      const showProtoPill = ['nxdn48', 'nxdn96', 'nxdn', 'dmr', 'p25', 'ysf', 'dstar', 'digital', 'ism', 'lora', 'meshtastic', 'meshcore', 'lorawan', 'cdp'].includes(modStr);
      const protoKey = showProtoPill ? `${modStr}|${invFlag ? 1 : 0}` : '';
      if (protoSlot.dataset.proto !== protoKey) {
        protoSlot.dataset.proto = protoKey;
        protoSlot.innerHTML = showProtoPill ? formatProtoPillHtml(modStr, { compact: true, invert: invFlag }) : '';
      }
    }

    const statusText = card.querySelector('.sig-status-text');
    const freqText = fmtMHz(ch.freq_hz);
    const holdBadge = isHeld ? ' <span class="badge badge-amber badge-sm">HOLD</span>' : '';
    const wantStatus = `${isHeld ? 'HLD|' : ''}${isOpen ? 'REC|' : isStaging ? 'STG|' : ''}${freqText}`;
    if (statusText.dataset.state !== wantStatus) {
      statusText.dataset.state = wantStatus;
      statusText.innerHTML = isOpen
        ? `<span class="sig-freq">${freqText}</span>${holdBadge} <span class="badge badge-green">REC</span>`
        : isStaging
          ? `<span class="sig-freq">${freqText}</span>${holdBadge} <span class="badge badge-amber" title="Staging — waiting for minimum voice duration">STG</span>`
          : `<span class="sig-freq">${freqText}</span>${holdBadge}`;
    }

    const tunerName = resolveTunerName(ch, live);
    const tunerEl = card.querySelector('.sig-tuner-name');
    if (tunerEl && tunerEl.textContent !== tunerName) {
      tunerEl.textContent = tunerName;
      tunerEl.title = `Tuner: ${tunerName}`;
    }

    const fillEl = card.querySelector('.sig-fill');
    fillEl.style.clipPath = `inset(0 ${(100 - pct).toFixed(1)}% 0 0 round 5px)`;

    // Sync sliders & dual threshold lines unless user is actively dragging this card
    const offsetDb = live && live.global_offset_db != null ? Number(live.global_offset_db) : getGlobalOffsetDb();
    const activeOpen = card.dataset.dragging === '1' ? Number(card.querySelector('.sq-open-slider').value) : openDb;
    const activeClose = card.dataset.dragging === '1' ? Number(card.querySelector('.sq-close-slider').value) : closeDb;
    if (card.dataset.dragging !== '1' && !sigSquelchTimers.has(chId)) {
      card.querySelector('.sq-open-slider').value = String(openDb);
      card.querySelector('.sq-close-slider').value = String(closeDb);
      updateSigCardMarkers(card, closeDb, openDb, offsetDb);
    } else if (isSigGraphMode()) {
      const { effClose, effOpen } = effectiveThresholds(activeClose, activeOpen, offsetDb);
      drawSigCardGraph(card, chId, effClose, effOpen);
    }

    const calBtn = card.querySelector('.btn-cal');
    if (calBtn) {
      const isCal = Boolean(live && live.calibrating);
      calBtn.classList.toggle('calibrating', isCal);
      calBtn.disabled = isCal || !canEdit();
      calBtn.textContent = isCal ? `Calibrating ${live.cal_remaining_sec || 0}s` : 'Calibrate (60s)';
      if (!canEdit()) calBtn.title = 'Sign in to calibrate squelch';
    }

    if (isMonitoring) {
      const plTag = live && live.detected_ctcss_hz ? ` · PL ${Number(live.detected_ctcss_hz).toFixed(1)}` : '';
      card.querySelector('.sig-snr').textContent = `SNR: ${snr.toFixed(1)} dB${plTag}`;
      card.querySelector('.sig-nf').textContent = `NF: ${nf.toFixed(1)}`;
      card.querySelector('.sig-rssi').textContent = `RSSI: ${rssi.toFixed(1)}`;
    } else {
      card.querySelector('.sig-snr').textContent = 'SNR: —';
      card.querySelector('.sig-nf').textContent = 'Scanning...';
      card.querySelector('.sig-rssi').textContent = 'RSSI: —';
    }
  }

  renderChannelHoldBar(liveById, resolveTunerName);
  if (state.zoomedChannelId != null) {
    renderSigZoomModal(liveById, resolveTunerName);
  }
}

// ---- Zoomed Signal Monitor Modal ----
function drawSigZoomGraph(canvas, chId, closeDb, openDb) {
  if (!canvas) return;
  const winCfg = SIG_VIEW_WINDOWS[state.zoomGraphWin] || SIG_VIEW_WINDOWS['60s'];
  const winMs = winCfg.ms;

  const rect = canvas.getBoundingClientRect();
  const cssW = Math.max(280, rect.width || 720);
  const cssH = 220;
  const dpr = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) {
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);
  }

  const ctx = canvas.getContext('2d');
  ctx.save();
  ctx.scale(dpr, dpr);

  ctx.fillStyle = '#080e1a';
  ctx.fillRect(0, 0, cssW, cssH);

  const padL = 36;
  const padR = 10;
  const padT = 12;
  const padB = 22;
  const plotW = cssW - padL - padR;
  const plotH = cssH - padT - padB;
  const maxSnr = 35;
  const snrToY = (db) => {
    const clamped = Math.max(0, Math.min(maxSnr, db));
    return padT + plotH * (1 - clamped / maxSnr);
  };

  // Horizontal dB gridlines + axis labels
  ctx.font = '10px ui-monospace, SFMono-Regular, monospace';
  for (const db of [0, 5, 10, 15, 20, 25, 30, 35]) {
    const y = snrToY(db);
    ctx.strokeStyle = db % 10 === 0 ? 'rgba(51, 65, 85, 0.55)' : 'rgba(51, 65, 85, 0.25)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(cssW - padR, y);
    ctx.stroke();
    ctx.fillStyle = 'rgba(143, 163, 192, 0.72)';
    ctx.fillText(`${db}`, 6, y + 3);
  }

  // Vertical time gridlines + labels
  const totalSec = Math.round(winMs / 1000);
  for (let d = 0; d <= winCfg.divs; d++) {
    const x = padL + (d / winCfg.divs) * plotW;
    ctx.strokeStyle = 'rgba(51, 65, 85, 0.35)';
    ctx.beginPath();
    ctx.moveTo(x, padT);
    ctx.lineTo(x, padT + plotH);
    ctx.stroke();
    const secAgo = Math.round(totalSec * (1 - d / winCfg.divs));
    const lbl = secAgo === 0 ? 'now' : (secAgo >= 60 && secAgo % 60 === 0 ? `-${secAgo / 60}m` : `-${secAgo}s`);
    ctx.fillStyle = 'rgba(143, 163, 192, 0.72)';
    ctx.fillText(lbl, d === winCfg.divs ? x - 20 : Math.max(padL, x - 12), cssH - 6);
  }

  // Hysteresis band + threshold lines
  const yOpen = snrToY(openDb);
  const yClose = snrToY(closeDb);
  const yTop = Math.min(yOpen, yClose);
  const yBot = Math.max(yOpen, yClose);
  ctx.fillStyle = 'rgba(251, 191, 36, 0.14)';
  ctx.fillRect(padL, yTop, plotW, Math.max(1, yBot - yTop));

  ctx.save();
  ctx.setLineDash([5, 4]);
  ctx.strokeStyle = 'rgba(251, 191, 36, 0.9)';
  ctx.lineWidth = 1.25;
  ctx.beginPath();
  ctx.moveTo(padL, yClose);
  ctx.lineTo(cssW - padR, yClose);
  ctx.stroke();

  ctx.strokeStyle = 'rgba(248, 113, 113, 0.95)';
  ctx.beginPath();
  ctx.moveTo(padL, yOpen);
  ctx.lineTo(cssW - padR, yOpen);
  ctx.stroke();
  ctx.restore();

  ctx.fillStyle = 'rgba(248, 113, 113, 0.95)';
  ctx.fillText(`Open ${openDb.toFixed(1)} dB`, cssW - padR - 80, Math.max(padT + 10, yOpen - 4));
  ctx.fillStyle = 'rgba(251, 191, 36, 0.92)';
  ctx.fillText(`Close ${closeDb.toFixed(1)} dB`, cssW - padR - 84, Math.min(padT + plotH - 3, yClose + 11));

  // Rolling SNR trace
  const hist = state.sigHistory.get(chId) || [];
  const now = Date.now();
  const tStart = now - winMs;
  if (hist.length > 0) {
    const segments = [];
    let cur = [];
    for (const pt of hist) {
      if (pt.t < tStart - 1000) continue;
      if (pt.snr === null) {
        if (cur.length) { segments.push(cur); cur = []; }
        continue;
      }
      if (cur.length && pt.t - cur[cur.length - 1].t > 2200) {
        segments.push(cur);
        cur = [];
      }
      cur.push(pt);
    }
    if (cur.length) segments.push(cur);

    for (const rawSeg of segments) {
      let seg = rawSeg;
      const maxPts = Math.max(120, Math.floor(plotW));
      if (rawSeg.length > maxPts) {
        const bucketMs = winMs / maxPts;
        const buckets = new Map();
        for (const pt of rawSeg) {
          const b = Math.floor((pt.t - tStart) / bucketMs);
          const prev = buckets.get(b);
          if (!prev || pt.snr > prev.snr) buckets.set(b, pt);
        }
        seg = Array.from(buckets.values()).sort((a, b) => a.t - b.t);
      }

      if (seg.length === 1) {
        const x = padL + ((seg[0].t - tStart) / winMs) * plotW;
        const y = snrToY(seg[0].snr);
        ctx.beginPath();
        ctx.arc(x, y, 3, 0, Math.PI * 2);
        ctx.fillStyle = seg[0].open ? '#22c55e' : '#38bdf8';
        ctx.fill();
        continue;
      }

      ctx.beginPath();
      seg.forEach((pt, idx) => {
        const x = padL + ((pt.t - tStart) / winMs) * plotW;
        const y = snrToY(pt.snr);
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      const lastPt = seg[seg.length - 1];
      const firstPt = seg[0];
      ctx.lineTo(padL + ((lastPt.t - tStart) / winMs) * plotW, padT + plotH);
      ctx.lineTo(padL + ((firstPt.t - tStart) / winMs) * plotW, padT + plotH);
      ctx.closePath();
      ctx.fillStyle = 'rgba(56, 189, 248, 0.14)';
      ctx.fill();

      ctx.lineWidth = 2;
      for (let i = 1; i < seg.length; i++) {
        const p0 = seg[i - 1];
        const p1 = seg[i];
        const x0 = padL + ((p0.t - tStart) / winMs) * plotW;
        const y0 = snrToY(p0.snr);
        const x1 = padL + ((p1.t - tStart) / winMs) * plotW;
        const y1 = snrToY(p1.snr);
        ctx.beginPath();
        ctx.moveTo(x0, y0);
        ctx.lineTo(x1, y1);
        ctx.strokeStyle = p1.open ? '#22c55e' : '#38bdf8';
        ctx.stroke();
      }

      const tail = seg[seg.length - 1];
      if (now - tail.t < 1200) {
        const tx = padL + ((tail.t - tStart) / winMs) * plotW;
        const ty = snrToY(tail.snr);
        ctx.beginPath();
        ctx.arc(tx, ty, 3.5, 0, Math.PI * 2);
        ctx.fillStyle = tail.open ? '#4ade80' : '#38bdf8';
        ctx.fill();
      }
    }
  }

  ctx.restore();
}

function updateSigZoomMarkers(closeDb, openDb, offsetDb = getGlobalOffsetDb()) {
  const { effClose, effOpen } = effectiveThresholds(closeDb, openDb, offsetDb);
  const closePct = Math.max(1, Math.min(98, (effClose / 35) * 100));
  const openPct = Math.max(1, Math.min(98, (effOpen / 35) * 100));
  const lo = Math.min(closePct, openPct);
  const hi = Math.max(closePct, openPct);

  const hyst = document.getElementById('sig-zoom-hyst');
  hyst.style.left = `${lo.toFixed(1)}%`;
  hyst.style.width = `${Math.max(0, hi - lo).toFixed(1)}%`;
  document.getElementById('sig-zoom-thresh-close').style.left = `${closePct.toFixed(1)}%`;
  document.getElementById('sig-zoom-thresh-open').style.left = `${openPct.toFixed(1)}%`;

  const trimTag = Math.abs(offsetDb) >= 0.05 ? ` (${offsetDb > 0 ? '+' : ''}${offsetDb.toFixed(1)})` : '';
  document.getElementById('sig-zoom-close-val').textContent = `${closeDb.toFixed(1)}${trimTag} dB`;
  document.getElementById('sig-zoom-open-val').textContent = `${openDb.toFixed(1)}${trimTag} dB`;

  if (state.zoomedChannelId != null) {
    drawSigZoomGraph(document.getElementById('sig-zoom-canvas'), state.zoomedChannelId, effClose, effOpen);
  }
}

function openSigZoomModal(chId) {
  state.zoomedChannelId = Number(chId);
  if (isSigGraphMode()) {
    state.zoomGraphWin = state.sigViewMode;
  }
  document.querySelectorAll('#sig-zoom-win-toggle .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.win === state.zoomGraphWin);
  });
  const modal = document.getElementById('sig-zoom-modal');
  modal.classList.remove('hidden');
  renderSignalBar();
}

function closeSigZoomModal() {
  state.zoomedChannelId = null;
  const modal = document.getElementById('sig-zoom-modal');
  if (modal) modal.classList.add('hidden');
}

function renderSigZoomModal(liveById, resolveTunerName) {
  const chId = state.zoomedChannelId;
  if (chId == null) return;
  const ch = state.channels.find((c) => Number(c.id) === Number(chId));
  if (!ch) {
    closeSigZoomModal();
    return;
  }

  const card = document.getElementById('sig-zoom-card');
  const live = liveById ? liveById.get(chId) : null;
  const isMonitoring = Boolean(live);
  const isOpen = Boolean(live && live.squelch_open);

  const isHeld = Boolean(
    (state.channelHold && state.channelHold.active && Number(state.channelHold.channel_id) === chId) ||
    (live && live.held)
  );
  card.classList.toggle('open', isOpen);
  card.classList.toggle('held', isHeld);
  card.classList.toggle('monitoring', isMonitoring && !isOpen);
  card.classList.toggle('waiting', !isMonitoring);

  const zoomHoldBtn = document.getElementById('btn-sig-zoom-hold');
  if (zoomHoldBtn) {
    zoomHoldBtn.classList.toggle('btn-danger', isHeld);
    zoomHoldBtn.classList.toggle('btn-secondary', !isHeld);
    zoomHoldBtn.textContent = isHeld ? '🔓 Release Hold' : '🔊 Hold & Listen';
  }

  document.getElementById('sig-zoom-label').textContent = ch.label;
  document.getElementById('sig-zoom-freq').textContent = fmtMHz(ch.freq_hz);

  const badges = [];
  if (isHeld) badges.push('<span class="badge badge-amber">HOLD</span>');
  if (isOpen) badges.push('<span class="badge badge-green">REC</span>');
  else if (live && live.staging) badges.push('<span class="badge badge-amber">STAGING</span>');
  else if (isMonitoring) badges.push('<span class="badge badge-muted">MONITORING</span>');
  else badges.push('<span class="badge badge-muted">SCANNING</span>');
  if (ch.group_name) {
    badges.push(groupPillHtml(ch.group_name));
  }
  document.getElementById('sig-zoom-badges').innerHTML = badges.join(' ');

  const snr = live ? Number(live.snr_db || 0) : null;
  const nf = live ? Number(live.noise_floor_db) : null;
  const rssi = live ? Number(live.rssi_db) : null;
  const pct = snr !== null ? Math.max(0, Math.min(100, (snr / 35) * 100)) : 0;

  document.getElementById('sig-zoom-snr').textContent = isMonitoring ? `${snr.toFixed(1)} dB` : '—';
  document.getElementById('sig-zoom-nf').textContent = isMonitoring ? `${nf.toFixed(1)} dB` : 'Scanning...';
  document.getElementById('sig-zoom-rssi').textContent = isMonitoring ? `${rssi.toFixed(1)} dB` : '—';

  const tunerName = resolveTunerName ? resolveTunerName(ch, live) : (state.lastTunerByCh.get(chId) || 'Unassigned');
  document.getElementById('sig-zoom-tuner').textContent = tunerName;
  document.getElementById('sig-zoom-tuner-foot').textContent = `Tuner: ${tunerName}`;

  const plStr = live && live.detected_ctcss_hz
    ? ` · PL ${Number(live.detected_ctcss_hz).toFixed(1)}`
    : (ch.ctcss_hz ? ` · Req PL ${Number(ch.ctcss_hz).toFixed(1)}` : '');
  document.getElementById('sig-zoom-mode').textContent =
    `${String(ch.modulation || 'nfm').toUpperCase()} ${(Number(ch.bandwidth_hz || 12500) / 1000).toFixed(1)}k${plStr}`;

  document.getElementById('sig-zoom-fill').style.clipPath = `inset(0 ${(100 - pct).toFixed(1)}% 0 0 round 7px)`;

  const openDb = Number((live ? live.squelch_open_db : ch.squelch_open_db) ?? 10);
  const closeDb = Number((live ? live.squelch_close_db : ch.squelch_close_db) ?? 6);
  const offsetDb = live && live.global_offset_db != null ? Number(live.global_offset_db) : getGlobalOffsetDb();
  const openSlider = document.getElementById('sig-zoom-open-slider');
  const closeSlider = document.getElementById('sig-zoom-close-slider');

  if (card.dataset.dragging !== '1' && !sigSquelchTimers.has(chId)) {
    openSlider.value = String(openDb);
    closeSlider.value = String(closeDb);
    updateSigZoomMarkers(closeDb, openDb, offsetDb);
  } else {
    const { effClose, effOpen } = effectiveThresholds(Number(closeSlider.value), Number(openSlider.value), offsetDb);
    drawSigZoomGraph(document.getElementById('sig-zoom-canvas'), chId, effClose, effOpen);
  }

  const calBtn = document.getElementById('btn-sig-zoom-cal');
  const isCal = Boolean(live && live.calibrating);
  calBtn.classList.toggle('calibrating', isCal);
  calBtn.disabled = isCal || !canEdit();
  calBtn.textContent = isCal ? `Calibrating ${live.cal_remaining_sec || 0}s` : 'Calibrate (60s)';
  if (!canEdit()) calBtn.title = 'Sign in to calibrate squelch';
}

(function initSigZoomModalControls() {
  const modal = document.getElementById('sig-zoom-modal');
  const card = document.getElementById('sig-zoom-card');
  if (!modal || !card) return;

  document.getElementById('btn-sig-zoom-close').addEventListener('click', closeSigZoomModal);
  modal.addEventListener('click', (e) => {
    if (e.target === modal) closeSigZoomModal();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && state.zoomedChannelId != null) closeSigZoomModal();
  });

  document.querySelectorAll('#sig-zoom-win-toggle .seg-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.zoomGraphWin = btn.dataset.win || '60s';
      document.querySelectorAll('#sig-zoom-win-toggle .seg-btn').forEach((b) => {
        b.classList.toggle('active', b === btn);
      });
      renderSignalBar();
    });
  });

  const openSlider = document.getElementById('sig-zoom-open-slider');
  const closeSlider = document.getElementById('sig-zoom-close-slider');
  const startDrag = () => { card.dataset.dragging = '1'; };
  const endDrag = () => {
    card.dataset.dragging = '0';
    if (state.zoomedChannelId == null) return;
    scheduleSigSquelchSave(state.zoomedChannelId, Number(closeSlider.value), Number(openSlider.value), true);
  };
  openSlider.addEventListener('pointerdown', startDrag);
  closeSlider.addEventListener('pointerdown', startDrag);
  openSlider.addEventListener('change', endDrag);
  closeSlider.addEventListener('change', endDrag);

  openSlider.addEventListener('input', () => {
    if (state.zoomedChannelId == null) return;
    let oVal = Number(openSlider.value);
    let cVal = Number(closeSlider.value);
    if (cVal > oVal) { cVal = oVal; closeSlider.value = String(cVal); }
    updateSigZoomMarkers(cVal, oVal);
    scheduleSigSquelchSave(state.zoomedChannelId, cVal, oVal, false);
  });
  closeSlider.addEventListener('input', () => {
    if (state.zoomedChannelId == null) return;
    let oVal = Number(openSlider.value);
    let cVal = Number(closeSlider.value);
    if (cVal > oVal) { oVal = cVal; openSlider.value = String(oVal); }
    updateSigZoomMarkers(cVal, oVal);
    scheduleSigSquelchSave(state.zoomedChannelId, cVal, oVal, false);
  });

  document.getElementById('btn-sig-zoom-cal').addEventListener('click', async () => {
    if (state.zoomedChannelId == null) return;
    const ch = state.channels.find((c) => Number(c.id) === Number(state.zoomedChannelId));
    try {
      await api(`/api/channels/${state.zoomedChannelId}/calibrate`, {
        method: 'POST',
        body: JSON.stringify({ duration_sec: 60 }),
      });
      const calBtn = document.getElementById('btn-sig-zoom-cal');
      calBtn.classList.add('calibrating');
      calBtn.textContent = 'Cal 60s...';
      toast(`Started 60s squelch calibration on ${ch ? ch.label : 'channel'}`);
    } catch (err) {
      toast(err.message, true);
    }
  });
})();

// ---- Rendering: Tuner Deck ----
function renderTunerDeck() {
  const grid = document.getElementById('tuner-grid');
  if (!state.devices.length) {
    grid.innerHTML = '<div class="empty-state">No SDR devices discovered yet. Click "Discover Hardware" or connect an SDR.</div>';
    return;
  }

  const statusBadge = (s) => {
    if (s === 'running') return '<span class="badge badge-green">Running</span>';
    if (s === 'busy') return '<span class="badge badge-amber">Busy</span>';
    if (s === 'disconnected') return '<span class="badge badge-red">Disconnected</span>';
    return '<span class="badge badge-muted">Stopped</span>';
  };

  grid.innerHTML = state.devices
    .map((d) => {
      const win = d.assigned_window;
      let winText = 'Unassigned / Idle';
      if (win && win.windows && win.windows.length) {
        const w0 = win.windows[0];
        winText = `${win.mode.toUpperCase()} · ${win.windows.length} window(s) · Center ${fmtMHz(w0.center_hz)} (${w0.channel_count} ch, span ${(w0.span_hz / 1e6).toFixed(2)} MHz)`;
      } else if (d.assigned_center_hz) {
        winText = `Center ${fmtMHz(d.assigned_center_hz)}`;
      }
      const ds = d.device_settings || {};
      const dwellMs = Number(ds.window_dwell_ms ?? state.settings.window_dwell_ms ?? 1500);
      const hopsPerSec = (1000 / Math.max(150, dwellMs)).toFixed(1);
      const errHtml = d.last_error ? `<div class="small" style="color:#f87171">${esc(d.last_error)}</div>` : '';
      return `
        <div class="tuner-card ${esc(d.status)}" data-device-id="${d.id}">
          <div class="tuner-head">
            <div>
              <h3>${esc(d.label)}</h3>
              <div class="tuner-sub">${esc(d.driver.toUpperCase())} · Serial: ${esc(d.serial || 'N/A')}</div>
            </div>
            ${statusBadge(d.status)}
          </div>
          <div class="tuner-window-box">${esc(winText)}</div>
          ${errHtml}
          <div class="tuner-controls">
            <label>
              Label
              <input type="text" class="dev-label" value="${esc(d.label)}" />
            </label>
            <label>
              Role
              <select class="dev-role">
                ${['multichannel', 'multichannel-parked', 'window_scan', 'discovery', 'standby']
          .map((r) => `<option value="${r}" ${d.role === r ? 'selected' : ''}>${r}</option>`)
          .join('')}
              </select>
            </label>
            <label>
              Sample Rate (Hz)
              <select class="dev-sr">
                ${[1024000, 2048000, 2400000, 4000000, 6000000, 8000000, 10000000]
          .map((sr) => `<option value="${sr}" ${Number(d.sample_rate) === sr ? 'selected' : ''}>${(sr / 1e6).toFixed(3)} MS/s</option>`)
          .join('')}
              </select>
            </label>
            <label>
              Gain (dB): <span class="dev-gain-lbl">${Number(d.gain ?? 35).toFixed(0)}</span>
              <input type="range" class="dev-gain" min="0" max="60" step="1" value="${Number(d.gain ?? 35)}" />
            </label>
            <label>
              Antenna
              <input type="text" class="dev-antenna" value="${esc(d.antenna || '')}" placeholder="default" />
            </label>
            <label class="checkbox-field" style="flex-direction:row;align-items:center;gap:6px;padding-top:16px">
              <input type="checkbox" class="dev-agc" ${d.agc ? 'checked' : ''} style="width:auto" />
              <span>Hardware AGC</span>
            </label>
            <label class="full-span">
              Window Hop Dwell: <strong class="dev-dwell-lbl">${dwellMs} ms (${hopsPerSec} hops/s)</strong>
              <input type="range" class="dev-dwell" min="150" max="5000" step="50" value="${Math.min(5000, Math.max(150, dwellMs))}" />
            </label>
          </div>
          <div class="tuner-footer">
            <label class="switch">
              <input type="checkbox" class="dev-enabled" ${d.enabled ? 'checked' : ''} />
              <span>${d.enabled ? 'Enabled (Claimed)' : 'Disabled (USB Free)'}</span>
            </label>
            <div style="display:flex;gap:6px">
              <button class="btn btn-secondary btn-sm btn-dev-save">Apply</button>
              <button class="btn btn-success btn-sm btn-dev-start">Start</button>
              <button class="btn btn-danger btn-sm btn-dev-stop">Stop</button>
            </div>
          </div>
        </div>`;
    })
    .join('');

  // Bind Tuner Card events
  grid.querySelectorAll('.tuner-card').forEach((card) => {
    const id = Number(card.dataset.deviceId);
    const devObj = state.devices.find((x) => x.id === id) || {};
    const gainInput = card.querySelector('.dev-gain');
    gainInput.addEventListener('input', () => {
      card.querySelector('.dev-gain-lbl').textContent = gainInput.value;
    });

    const dwellInput = card.querySelector('.dev-dwell');
    const dwellLbl = card.querySelector('.dev-dwell-lbl');
    dwellInput.addEventListener('input', () => {
      const ms = Number(dwellInput.value);
      dwellLbl.textContent = `${ms} ms (${(1000 / Math.max(150, ms)).toFixed(1)} hops/s)`;
    });
    dwellInput.addEventListener('change', async () => {
      const ms = Number(dwellInput.value);
      const mergedSettings = { ...(devObj.device_settings || {}), window_dwell_ms: ms };
      try {
        await api(`/api/devices/${id}`, {
          method: 'PATCH',
          body: JSON.stringify({ device_settings: mergedSettings }),
        });
        devObj.device_settings = mergedSettings;
        toast(`Window hop dwell updated live: ${ms} ms`);
      } catch (err) {
        toast(err.message, true);
      }
    });

    card.querySelector('.dev-enabled').addEventListener('change', async (e) => {
      try {
        if (e.target.checked) {
          await api(`/api/devices/${id}/start`, { method: 'POST' });
          toast('Tuner enabled & starting');
        } else {
          await api(`/api/devices/${id}/stop`, { method: 'POST' });
          toast('Tuner disabled — USB handle released');
        }
        await loadDevices();
      } catch (err) {
        toast(err.message, true);
      }
    });

    card.querySelector('.btn-dev-save').addEventListener('click', async () => {
      try {
        const ms = Number(dwellInput.value);
        const mergedSettings = { ...(devObj.device_settings || {}), window_dwell_ms: ms };
        await api(`/api/devices/${id}`, {
          method: 'PATCH',
          body: JSON.stringify({
            label: card.querySelector('.dev-label').value.trim(),
            role: card.querySelector('.dev-role').value,
            sample_rate: Number(card.querySelector('.dev-sr').value),
            gain: Number(card.querySelector('.dev-gain').value),
            antenna: card.querySelector('.dev-antenna').value.trim(),
            agc: card.querySelector('.dev-agc').checked ? 1 : 0,
            device_settings: mergedSettings,
          }),
        });
        toast('Tuner settings applied live');
        await loadDevices();
      } catch (err) {
        toast(err.message, true);
      }
    });

    card.querySelector('.btn-dev-start').addEventListener('click', async () => {
      try {
        await api(`/api/devices/${id}/start`, { method: 'POST' });
        toast('Start command sent');
        await loadDevices();
      } catch (err) {
        toast(err.message, true);
      }
    });

    card.querySelector('.btn-dev-stop').addEventListener('click', async () => {
      try {
        await api(`/api/devices/${id}/stop`, { method: 'POST' });
        toast('Stop command sent — USB released');
        await loadDevices();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  // Update Preferred Device dropdowns in Channel Manager & Bulk Edit Modal
  const devOpts = state.devices
    .map((d) => `<option value="${d.id}">${esc(d.label)} (${esc(d.driver)})</option>`)
    .join('');

  const prefSel = document.getElementById('ch-pref-dev');
  const prev = prefSel.value;
  prefSel.innerHTML = '<option value="">Auto-Assign (Planner)</option>' + devOpts;
  prefSel.value = prev;

  const bulkPrefSel = document.getElementById('bulk-pref-dev');
  if (bulkPrefSel) {
    const prevBulk = bulkPrefSel.value || '__keep__';
    bulkPrefSel.innerHTML =
      '<option value="__keep__">— Keep existing —</option>' +
      '<option value="">Auto-Assign (Planner)</option>' +
      devOpts;
    bulkPrefSel.value = prevBulk;
  }

  const discDevSel = document.getElementById('disc-device-select');
  if (discDevSel) {
    const prevDisc = discDevSel.value;
    const activeDisc = state.devices.find((d) => d.role === 'discovery' && d.enabled);
    discDevSel.innerHTML = state.devices.length
      ? state.devices
        .map(
          (d) =>
            `<option value="${d.id}">${esc(d.label)} [${esc(d.role)}${d.status === 'running' ? ' · running' : ''}]</option>`
        )
        .join('')
      : '<option value="">No SDR devices found</option>';
    if (activeDisc) discDevSel.value = String(activeDisc.id);
    else if (prevDisc && state.devices.some((d) => String(d.id) === prevDisc)) discDevSel.value = prevDisc;
  }

  const schedDevSel = document.getElementById('sched-device');
  if (schedDevSel) {
    const prevS = schedDevSel.value;
    schedDevSel.innerHTML = state.devices.length
      ? state.devices
        .map((d) => `<option value="${d.id}">${esc(d.label)} (${esc(d.driver)})</option>`)
        .join('')
      : '<option value="">No SDR devices found</option>';
    if (prevS && state.devices.some((d) => String(d.id) === prevS)) schedDevSel.value = prevS;
  }
}

// ---- Rendering: Channel Manager ----
function getFilteredSortedChannels() {
  const q = (state.chSearch || '').trim().toLowerCase();
  const grp = state.chFilterGroup || '';

  let list = state.channels.filter((c) => {
    if (grp === '__ungrouped__') {
      if ((c.group_name || '').trim() !== '') return false;
    } else if (grp) {
      if ((c.group_name || '').trim() !== grp) return false;
    }
    if (q) {
      const mhz = (Number(c.freq_hz || 0) / 1e6).toFixed(4);
      const hay = `${c.label || ''} ${c.group_name || ''} ${mhz} ${c.freq_hz || ''} ${c.modulation || ''} ${c.whisper_prompt || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const key = state.chSortKey || 'freq_hz';
  const dir = state.chSortDir === 'desc' ? -1 : 1;
  const numKeys = new Set(['freq_hz', 'enabled', 'bandwidth_hz', 'squelch_open_db', 'hangtime_ms', 'cw_filter']);

  list.sort((a, b) => {
    let av = a[key];
    let bv = b[key];
    if (numKeys.has(key)) {
      const diff = (Number(av || 0) - Number(bv || 0)) * dir;
      if (diff !== 0) return diff;
    } else {
      const as = String(av || '').toLowerCase();
      const bs = String(bv || '').toLowerCase();
      const cmp = as.localeCompare(bs) * dir;
      if (cmp !== 0) return cmp;
    }
    return Number(a.freq_hz || 0) - Number(b.freq_hz || 0);
  });

  return list;
}

function updateBulkChBtn(visibleList = null) {
  const validIds = new Set(state.channels.map((c) => c.id));
  for (const id of [...state.selectedChIds]) {
    if (!validIds.has(id)) state.selectedChIds.delete(id);
  }
  const btn = document.getElementById('btn-ch-bulk-edit');
  if (btn) {
    btn.disabled = state.selectedChIds.size === 0;
    btn.textContent = `Edit Selected (${state.selectedChIds.size})`;
  }
  const selAll = document.getElementById('select-all-ch');
  if (selAll) {
    const shown = visibleList || getFilteredSortedChannels();
    selAll.checked = shown.length > 0 && shown.every((c) => state.selectedChIds.has(c.id));
  }
}

function updateChannelSortIndicators() {
  document.querySelectorAll('#ch-thead-row th.sortable').forEach((th) => {
    const isActive = th.dataset.sort === state.chSortKey;
    th.classList.toggle('sort-active', isActive);
    const ind = th.querySelector('.sort-ind');
    if (ind) ind.textContent = isActive ? (state.chSortDir === 'asc' ? '▲' : '▼') : '';
  });
}

function syncChannelGroupControls() {
  const groups = [...new Set(state.channels.map((c) => (c.group_name || '').trim()).filter(Boolean))].sort((a, b) =>
    a.localeCompare(b, undefined, { sensitivity: 'base' })
  );
  state.groupColorMap = new Map();
  groups.forEach((g, idx) => state.groupColorMap.set(g, idx % 10));

  const dl = document.getElementById('ch-group-list');
  if (dl) {
    dl.innerHTML = groups.map((g) => `<option value="${esc(g)}"></option>`).join('');
  }
  const sel = document.getElementById('ch-filter-group');
  if (sel) {
    const prev = state.chFilterGroup;
    sel.innerHTML =
      '<option value="">All Groups</option>' +
      '<option value="__ungrouped__">Ungrouped</option>' +
      groups.map((g) => `<option value="${esc(g)}">${esc(g)}</option>`).join('');
    sel.value = prev;
  }
}

function groupPillHtml(groupName) {
  const g = (groupName || '').trim();
  if (!g) return '<span class="muted small">—</span>';
  const idx = state.groupColorMap.has(g) ? state.groupColorMap.get(g) : 0;
  return `<span class="badge group-pill-${idx}">${esc(g)}</span>`;
}

function renderChannels() {
  syncChannelGroupControls();
  updateChannelSortIndicators();
  const visible = getFilteredSortedChannels();
  const countBadge = document.getElementById('ch-shown-count');
  if (countBadge) {
    countBadge.textContent =
      visible.length === state.channels.length
        ? String(state.channels.length)
        : `${visible.length} / ${state.channels.length}`;
  }

  const tbody = document.getElementById('ch-tbody');
  if (!visible.length) {
    tbody.innerHTML = state.channels.length
      ? '<tr><td colspan="10" class="empty-state">No channels match your search or group filter.</td></tr>'
      : '<tr><td colspan="10" class="empty-state">No channels configured. Add one above.</td></tr>';
  } else {
    tbody.innerHTML = visible
      .map(
        (c) => `
      <tr data-ch-id="${c.id}">
        <td><input type="checkbox" class="ch-sel" ${state.selectedChIds.has(c.id) ? 'checked' : ''} /></td>
        <td><input type="checkbox" class="ch-toggle-en" ${c.enabled ? 'checked' : ''} /></td>
        <td class="mono">${fmtMHz(c.freq_hz)}</td>
        <td>
          <strong>${esc(c.label)}</strong>
          ${c.whisper_prompt ? `<div class="small muted" title="${esc(c.whisper_prompt)}" style="max-width:260px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">Prompt: ${esc(c.whisper_prompt)}</div>` : ''}
        </td>
        <td>${groupPillHtml(c.group_name)}</td>
        <td>${formatProtoPillHtml(c.modulation, { compact: true, invert: Boolean(c.invert_polarity) })} <span class="small mono muted">${(c.bandwidth_hz / 1000).toFixed(2).replace(/\.00$/, '.0')} kHz</span>${c.ctcss_hz ? `<div class="small mono muted">PL ${Number(c.ctcss_hz).toFixed(1)} Hz</div>` : ''}</td>
        <td class="mono">${Number(c.squelch_open_db).toFixed(1)} / ${Number(c.squelch_close_db).toFixed(1)} dB</td>
        <td class="mono">${c.hangtime_ms} ms</td>
        <td><input type="checkbox" class="ch-toggle-cw" ${c.cw_filter ? 'checked' : ''} /></td>
        <td style="white-space:nowrap">
          <button class="btn btn-secondary btn-sm btn-ch-edit">Edit</button>
          <button class="btn btn-danger btn-sm btn-ch-del">Delete</button>
        </td>
      </tr>`
      )
      .join('');
  }

  tbody.querySelectorAll('tr[data-ch-id]').forEach((row) => {
    const id = Number(row.dataset.chId);
    const ch = state.channels.find((x) => x.id === id);

    row.querySelector('.ch-sel').addEventListener('change', (e) => {
      if (e.target.checked) state.selectedChIds.add(id);
      else state.selectedChIds.delete(id);
      updateBulkChBtn(visible);
    });

    row.querySelector('.ch-toggle-en').addEventListener('change', async (e) => {
      try {
        await api(`/api/channels/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled: e.target.checked ? 1 : 0 }) });
        toast(`${ch.label} ${e.target.checked ? 'enabled' : 'disabled'} live`);
        await loadChannels();
      } catch (err) {
        toast(err.message, true);
      }
    });

    row.querySelector('.ch-toggle-cw').addEventListener('change', async (e) => {
      try {
        await api(`/api/channels/${id}`, { method: 'PATCH', body: JSON.stringify({ cw_filter: e.target.checked ? 1 : 0 }) });
        await loadChannels();
      } catch (err) {
        toast(err.message, true);
      }
    });

    row.querySelector('.btn-ch-edit').addEventListener('click', () => {
      document.getElementById('ch-form-title').textContent = `Edit Channel: ${ch.label}`;
      document.getElementById('btn-ch-cancel').classList.remove('hidden');
      document.getElementById('ch-id').value = ch.id;
      document.getElementById('ch-freq').value = (ch.freq_hz / 1e6).toFixed(4);
      document.getElementById('ch-label').value = ch.label;
      document.getElementById('ch-group').value = ch.group_name || '';
      document.getElementById('ch-mod').value = ch.modulation === 'nxdn' ? 'nxdn48' : ch.modulation;
      document.getElementById('ch-bw').value = ch.bandwidth_hz;
      document.getElementById('ch-ctcss').value = ch.ctcss_hz != null ? Number(ch.ctcss_hz).toFixed(1) : '';
      document.getElementById('ch-sq-open').value = ch.squelch_open_db;
      document.getElementById('ch-sq-open-val').textContent = Number(ch.squelch_open_db).toFixed(1);
      document.getElementById('ch-sq-close').value = ch.squelch_close_db;
      document.getElementById('ch-sq-close-val').textContent = Number(ch.squelch_close_db).toFixed(1);
      document.getElementById('ch-hang').value = ch.hangtime_ms;
      document.getElementById('ch-pref-dev').value = ch.preferred_device_id || '';
      document.getElementById('ch-cw').checked = Boolean(ch.cw_filter);
      document.getElementById('ch-invert-polarity').checked = Boolean(ch.invert_polarity);
      updateChannelInvertVisibility();
      document.getElementById('ch-enabled').checked = Boolean(ch.enabled);
      document.getElementById('ch-whisper-prompt').value = ch.whisper_prompt || '';
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });

    row.querySelector('.btn-ch-del').addEventListener('click', async () => {
      if (!confirm(`Delete channel ${ch.label} (${fmtMHz(ch.freq_hz)})?`)) return;
      try {
        await api(`/api/channels/${id}`, { method: 'DELETE' });
        toast(`Deleted ${ch.label}`);
        await loadChannels();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });

  // Update channel filter dropdown in Feed
  const filterSel = document.getElementById('filter-label');
  const prev = filterSel.value;
  const uniqueLabels = [...new Set(state.channels.map((c) => c.label))];
  filterSel.innerHTML =
    '<option value="">All Channels</option>' +
    uniqueLabels.map((l) => `<option value="${esc(l)}">${esc(l)}</option>`).join('');
  filterSel.value = prev;

  // Update Preset Channel dropdown in Scheduler
  const schedChSel = document.getElementById('sched-channel');
  if (schedChSel) {
    const prevCh = schedChSel.value;
    const sorted = [...state.channels].sort((a, b) => Number(a.freq_hz) - Number(b.freq_hz));
    schedChSel.innerHTML = sorted.length
      ? sorted
        .map(
          (c) =>
            `<option value="${c.id}">${esc(c.label)} — ${fmtMHz(c.freq_hz)}${c.group_name ? ` [${esc(c.group_name)}]` : ''}</option>`
        )
        .join('')
      : '<option value="">Add preset channels in Channel Manager first</option>';
    if (prevCh && sorted.some((c) => String(c.id) === prevCh)) schedChSel.value = prevCh;
  }

  updateBulkChBtn(visible);
}

// ---- Rendering: Transcript Feed ----
function txStatusPillHtml(s) {
  if (s === 'done') return '<span class="badge badge-green">Done</span>';
  if (s === 'queued') return '<span class="badge badge-blue">Queued</span>';
  if (s === 'processing') return '<span class="badge badge-amber">STT...</span>';
  if (s === 'skipped_low_snr') return '<span class="badge badge-muted">Low SNR</span>';
  if (s === 'filtered_cw') return '<span class="badge badge-muted">CW Filtered</span>';
  return '<span class="badge badge-red">Error</span>';
}

function updateTxRowInPlace(row, tx) {
  const checked = state.selectedTxIds.has(tx.id);
  const cb = row.querySelector('.tx-sel');
  if (cb && cb.checked !== checked) cb.checked = checked;

  const textVal = tx.transcript || (tx.status === 'queued' ? 'Awaiting Whisper transcription...' : '');
  const textEl = row.querySelector('.tx-text');
  if (textEl && textEl.textContent !== textVal) textEl.textContent = textVal;

  const metaVal = `${tx.filename}${tx.model_used ? ` · ${tx.model_used}` : ''}`;
  const metaEl = row.querySelector('.tx-file-meta');
  if (metaEl && metaEl.textContent !== metaVal) metaEl.textContent = metaVal;

  const metaPillsHtml = txMetaPillsHtml(tx);
  const metaPillsSlot = row.querySelector('.tx-meta-pills-slot');
  if (metaPillsSlot && metaPillsSlot.innerHTML !== metaPillsHtml) {
    metaPillsSlot.innerHTML = metaPillsHtml;
  }

  const statusSlot = row.querySelector('.tx-status-slot');
  if (statusSlot && statusSlot.dataset.status !== tx.status) {
    statusSlot.dataset.status = tx.status;
    statusSlot.innerHTML = txStatusPillHtml(tx.status);
  }
}

function createTxRow(tx) {
  const row = document.createElement('tr');
  row.dataset.txId = String(tx.id);

  const snrBadge =
    tx.peak_snr_db != null
      ? `<span class="badge ${tx.peak_snr_db >= 18 ? 'badge-green' : 'badge-amber'}">SNR ${Number(tx.peak_snr_db).toFixed(1)} dB</span>`
      : '';
  const audioSrc = `/recordings/${encodeURIComponent(tx.filename)}`;
  const textVal = tx.transcript || (tx.status === 'queued' ? 'Awaiting Whisper transcription...' : '');
  const metaVal = `${tx.filename}${tx.model_used ? ` · ${tx.model_used}` : ''}`;
  const metaPillsHtml = txMetaPillsHtml(tx);

  row.innerHTML = `
    <td><input type="checkbox" class="tx-sel" ${state.selectedTxIds.has(tx.id) ? 'checked' : ''} /></td>
    <td class="small mono">${esc(fmtTime(tx.started_at))}</td>
    <td>
      <strong>${esc(tx.label)}</strong>
      <div class="small mono muted">${fmtMHz(tx.freq_hz)}</div>
      <div class="tx-meta-pills-slot">${metaPillsHtml}</div>
    </td>
    <td>
      ${snrBadge}
      <div class="small mono muted" style="margin-top:4px">${Number(tx.duration_sec || 0).toFixed(1)}s</div>
    </td>
    <td>
      <div class="tx-text">${esc(textVal)}</div>
      <audio class="tx-audio" controls preload="none" src="${audioSrc}"></audio>
      <div class="small muted mono tx-file-meta" style="margin-top:3px">${esc(metaVal)}</div>
    </td>
    <td>
      <div class="tx-status-slot" data-status="${esc(tx.status)}">${txStatusPillHtml(tx.status)}</div>
      <button class="btn btn-secondary btn-sm btn-retranscribe" style="margin-top:6px">Re-STT</button>
    </td>`;

  const id = Number(tx.id);
  const audioEl = row.querySelector('audio.tx-audio');
  if (audioEl) {
    audioEl.addEventListener('play', () => {
      // Prevent any two feed clips from overlapping when user manually starts playback
      document.querySelectorAll('#tx-tbody audio.tx-audio').forEach((other) => {
        if (other !== audioEl && !other.paused && !other.ended) {
          try { other.pause(); } catch { /* ignore */ }
        }
      });
      document.querySelectorAll('#tx-tbody tr.tx-row-playing').forEach((r) => r.classList.remove('tx-row-playing'));
      row.classList.add('tx-row-playing');
    });
    audioEl.addEventListener('ended', () => {
      row.classList.remove('tx-row-playing');
      if (state.feedAutoPlay.playingId === id) {
        state.feedAutoPlay.playingId = null;
        updateFeedAutoPlayUI();
        scheduleFeedAutoPlayNext(250);
      } else if (state.feedAutoPlay.enabled && state.feedAutoPlay.playingId === null) {
        scheduleFeedAutoPlayNext(250);
      }
    });
    audioEl.addEventListener('error', () => {
      row.classList.remove('tx-row-playing');
      if (state.feedAutoPlay.playingId === id) {
        state.feedAutoPlay.playingId = null;
        updateFeedAutoPlayUI();
        scheduleFeedAutoPlayNext(150);
      }
    });
  }
  const txSel = row.querySelector('.tx-sel');
  if (txSel) txSel.disabled = !canEdit();
  txSel.addEventListener('change', (e) => {
    if (e.target.checked) state.selectedTxIds.add(id);
    else state.selectedTxIds.delete(id);
    updateBulkDeleteBtn();
  });
  const reSttBtn = row.querySelector('.btn-retranscribe');
  if (reSttBtn) {
    reSttBtn.disabled = !canEdit();
    if (!canEdit()) reSttBtn.title = 'Sign in required';
  }
  reSttBtn.addEventListener('click', async () => {
    try {
      await api(`/api/transcriptions/${id}/retranscribe`, { method: 'POST' });
      toast('Queued for re-transcription');
    } catch (err) {
      toast(err.message, true);
    }
  });

  return row;
}

function matchesTxFilter(tx, { relaxStatusForAutoPlay = false } = {}) {
  if (!tx) return false;
  const filterLabel = (document.getElementById('filter-label')?.value || '').trim();
  if (filterLabel) {
    const txLbl = String(tx.label || '');
    if (txLbl !== filterLabel && !txLbl.startsWith(`${filterLabel} [`)) return false;
  }
  const filterStatus = (document.getElementById('filter-status')?.value || '').trim();
  if (filterStatus) {
    if (relaxStatusForAutoPlay) {
      if (filterStatus !== 'queued' && filterStatus !== 'done' && tx.status !== filterStatus) return false;
    } else if (tx.status !== filterStatus) {
      return false;
    }
  }
  const filterSearch = (document.getElementById('filter-search')?.value || '').trim().toLowerCase();
  if (filterSearch) {
    const freqMhz = tx.freq_hz ? (Number(tx.freq_hz) / 1e6).toFixed(4) : '';
    const hay = `${tx.label || ''} ${tx.transcript || ''} ${tx.filename || ''} ${tx.freq_hz || ''} ${freqMhz} ${tx.model_used || ''} ${tx.metadata_json || ''}`.toLowerCase();
    if (!hay.includes(filterSearch)) return false;
  }
  return true;
}

function getFilteredSortedTranscriptions() {
  return (state.transcriptions || [])
    .filter((tx) => matchesTxFilter(tx))
    .sort((a, b) => {
      const cmp = String(b.started_at || '').localeCompare(String(a.started_at || ''));
      if (cmp !== 0) return cmp;
      return Number(b.id || 0) - Number(a.id || 0);
    });
}

function renderTranscriptions() {
  const tbody = document.getElementById('tx-tbody');
  const visible = getFilteredSortedTranscriptions();
  if (!visible.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty-state">No transmissions match your current filter.</td></tr>';
    const selAll = document.getElementById('select-all-tx');
    if (selAll) selAll.checked = false;
    updateBulkDeleteBtn();
    return;
  }

  // Remove empty-state row if present
  const emptyRow = tbody.querySelector('tr:not([data-tx-id])');
  if (emptyRow) emptyRow.remove();

  // Map existing rows and prune rows no longer in current filtered view
  const desiredIds = new Set(visible.map((tx) => String(tx.id)));
  const existingById = new Map();
  tbody.querySelectorAll('tr[data-tx-id]').forEach((row) => {
    const k = row.dataset.txId;
    if (!desiredIds.has(k)) {
      row.remove();
    } else {
      existingById.set(k, row);
    }
  });

  // Insert new rows and update existing rows in place WITHOUT moving playing <audio> nodes
  for (let i = 0; i < visible.length; i++) {
    const tx = visible[i];
    const k = String(tx.id);
    let row = existingById.get(k);
    if (!row) {
      row = createTxRow(tx);
      tbody.insertBefore(row, tbody.children[i] || null);
      existingById.set(k, row);
    } else {
      updateTxRowInPlace(row, tx);
      if (tbody.children[i] !== row) {
        const audioEl = row.querySelector('audio');
        const isPlaying = audioEl && !audioEl.paused && !audioEl.ended;
        if (!isPlaying) {
          tbody.insertBefore(row, tbody.children[i] || null);
        }
      }
    }
  }

  const selAll = document.getElementById('select-all-tx');
  if (selAll) {
    selAll.checked = visible.length > 0 && visible.every((tx) => state.selectedTxIds.has(tx.id));
  }
  updateBulkDeleteBtn();
}

function updateBulkDeleteBtn() {
  const btn = document.getElementById('btn-bulk-delete');
  if (!btn) return;
  const allow = canEdit();
  btn.disabled = !allow || state.selectedTxIds.size === 0;
  btn.textContent = `Delete Selected (${state.selectedTxIds.size})`;
  btn.title = allow ? 'Delete selected recordings permanently' : 'Sign in to delete recordings';
}

// ---- Feed Auto-Play Sequential Listen Queue ----
function updateFeedAutoPlayUI() {
  const btn = document.getElementById('btn-feed-autoplay');
  const skipBtn = document.getElementById('btn-feed-autoplay-skip');
  if (!btn) return;
  const ap = state.feedAutoPlay;
  btn.classList.toggle('active', ap.enabled);
  const qLen = ap.queue.length;
  if (!ap.enabled) {
    btn.textContent = '▶ Auto-Play: OFF';
  } else if (ap.playingId !== null) {
    btn.textContent = qLen > 0 ? `🔊 Auto-Play: ON (${qLen} queued)` : '🔊 Auto-Play: Playing';
  } else {
    btn.textContent = qLen > 0 ? `🔊 Auto-Play: ON (${qLen} queued)` : '🔊 Auto-Play: ON';
  }
  if (skipBtn) {
    skipBtn.classList.toggle('hidden', !ap.enabled || ap.playingId === null);
  }
}

function matchesFeedAutoPlayFilter(tx) {
  if (!tx || !tx.filename) return false;
  return matchesTxFilter(tx, { relaxStatusForAutoPlay: true });
}

function enqueueFeedAutoPlay(tx) {
  const ap = state.feedAutoPlay;
  if (!ap.enabled || !tx || tx.id == null) return;
  const id = Number(tx.id);
  if (ap.seenIds.has(id)) return;
  if (!matchesFeedAutoPlayFilter(tx)) return;
  ap.seenIds.add(id);
  if (ap.seenIds.size > 500) {
    const first = ap.seenIds.values().next().value;
    ap.seenIds.delete(first);
  }
  ap.queue.push(id);
  updateFeedAutoPlayUI();
  processFeedAutoPlayQueue();
}

function scheduleFeedAutoPlayNext(delayMs = 250) {
  const ap = state.feedAutoPlay;
  if (ap.timer) clearTimeout(ap.timer);
  ap.timer = setTimeout(() => {
    ap.timer = null;
    processFeedAutoPlayQueue();
  }, delayMs);
}

function processFeedAutoPlayQueue() {
  const ap = state.feedAutoPlay;
  if (!ap.enabled) return;

  if (ap.playingId !== null) {
    const curRow = document.querySelector(`#tx-tbody tr[data-tx-id="${ap.playingId}"]`);
    const curAudio = curRow && curRow.querySelector('audio.tx-audio');
    if (curAudio && !curAudio.ended && !curAudio.paused) {
      updateFeedAutoPlayUI();
      return;
    }
    if (curRow) curRow.classList.remove('tx-row-playing');
    ap.playingId = null;
  }

  // Wait politely if user is manually listening to another clip in the table
  const manualPlaying = [...document.querySelectorAll('#tx-tbody audio.tx-audio')].some(
    (a) => !a.paused && !a.ended
  );
  if (manualPlaying) {
    updateFeedAutoPlayUI();
    return;
  }

  while (ap.queue.length > 0) {
    const nextId = ap.queue.shift();
    const row = document.querySelector(`#tx-tbody tr[data-tx-id="${nextId}"]`);
    const audioEl = row && row.querySelector('audio.tx-audio');
    if (!audioEl) continue;

    ap.playingId = nextId;
    document.querySelectorAll('#tx-tbody tr.tx-row-playing').forEach((r) => r.classList.remove('tx-row-playing'));
    row.classList.add('tx-row-playing');
    updateFeedAutoPlayUI();

    try {
      audioEl.currentTime = 0;
      const p = audioEl.play();
      if (p && typeof p.catch === 'function') {
        p.catch((err) => {
          row.classList.remove('tx-row-playing');
          ap.playingId = null;
          updateFeedAutoPlayUI();
          if (err && err.name === 'NotAllowedError') {
            toast('Browser blocked autoplay — click Auto-Play again to unlock audio', true);
          } else {
            scheduleFeedAutoPlayNext(200);
          }
        });
      }
      return;
    } catch {
      row.classList.remove('tx-row-playing');
      ap.playingId = null;
    }
  }
  updateFeedAutoPlayUI();
}

function stopFeedAutoPlay({ keepEnabled = false } = {}) {
  const ap = state.feedAutoPlay;
  if (ap.timer) {
    clearTimeout(ap.timer);
    ap.timer = null;
  }
  if (ap.playingId !== null) {
    const curRow = document.querySelector(`#tx-tbody tr[data-tx-id="${ap.playingId}"]`);
    const curAudio = curRow && curRow.querySelector('audio.tx-audio');
    if (curAudio && !curAudio.paused) {
      try { curAudio.pause(); } catch { /* ignore */ }
    }
    if (curRow) curRow.classList.remove('tx-row-playing');
    ap.playingId = null;
  }
  if (!keepEnabled) {
    ap.enabled = false;
    ap.queue = [];
  }
  updateFeedAutoPlayUI();
}

// ---- Rendering: Settings ----
function renderSettings() {
  const s = state.settings;
  const selModel = document.getElementById('set-whisper-model');
  selModel.innerHTML = state.models
    .map((m) => `<option value="${esc(m.name)}" ${s.whisper_model === m.name ? 'selected' : ''}>${esc(m.name)}${m.downloaded ? ' (Downloaded)' : ' (Auto-download)'}</option>`)
    .join('');
  document.getElementById('set-compute-device').value = s.whisper_compute_device || 'auto';
  document.getElementById('set-compute-type').value = s.whisper_compute_type || 'int8';
  document.getElementById('set-remote-url').value = s.whisper_remote_url || '';
  document.getElementById('set-whisper-min-snr').value = s.whisper_min_snr_db ?? '10.0';
  document.getElementById('set-initial-prompt').value = s.whisper_initial_prompt || '';
  document.getElementById('set-pre-trigger').value = s.pre_trigger_ms || '500';
  document.getElementById('set-min-tx').value = s.min_transmission_ms || '450';
  document.getElementById('set-max-tx').value = s.max_transmission_sec || '180';
  document.getElementById('set-bitrate').value = s.audio_bitrate_kbps || '48';
  document.getElementById('set-passband-ratio').value = s.usable_passband_ratio || '0.82';
  document.getElementById('set-sdrplay-ratio').value = s.sdrplay_passband_ratio || '0.92';
  document.getElementById('set-dwell-ms').value = s.window_dwell_ms || '1500';

  // Populate Discovery config form
  const startMhz = (Number(s.discovery_start_hz || 150000000) / 1e6).toFixed(3);
  const endMhz = (Number(s.discovery_end_hz || 174000000) / 1e6).toFixed(3);
  const thresh = Number(s.discovery_threshold_db || 11.0);
  document.getElementById('disc-start-mhz').value = startMhz;
  document.getElementById('disc-end-mhz').value = endMhz;
  document.getElementById('disc-step-hz').value = String(s.discovery_step_hz || '12500');
  document.getElementById('disc-thresh-db').value = String(thresh);
  document.getElementById('disc-thresh-val').textContent = thresh.toFixed(1);
  document.getElementById('disc-dwell-ms').value = String(s.discovery_dwell_ms || '350');
  document.getElementById('disc-mod').value = s.discovery_modulation || 'nfm';
  document.getElementById('disc-ignore-known').checked = String(s.discovery_ignore_known ?? '1') === '1';
  const rfiCb = document.getElementById('disc-rfi-gatekeeper');
  if (rfiCb) rfiCb.checked = String(s.discovery_rfi_gatekeeper ?? '1') === '1';

  // Sync Master Global Squelch Offset slider
  syncGlobalOffsetControl(getGlobalOffsetDb());
}

function syncGlobalOffsetControl(val) {
  const slider = document.getElementById('global-sq-offset');
  const lbl = document.getElementById('global-sq-offset-val');
  const resetBtn = document.getElementById('btn-global-sq-reset');
  if (!slider || !lbl) return;
  const n = Math.max(-3, Math.min(6, Number(val || 0)));
  slider.value = String(n);
  lbl.textContent = `${n >= 0 ? '+' : ''}${n.toFixed(1)} dB`;
  if (resetBtn) resetBtn.classList.toggle('hidden', Math.abs(n) < 0.05);
}

// ---- Rendering: Signal Discovery (High-Res FFT + DPX Persistence Histogram + Live Waterfall) ----
function buildColorLut(stops) {
  const lut = new Uint8ClampedArray(256 * 4);
  for (let i = 0; i < 256; i++) {
    const t = i / 255;
    let s0 = stops[0];
    let s1 = stops[stops.length - 1];
    for (let k = 0; k < stops.length - 1; k++) {
      if (t >= stops[k][0] && t <= stops[k + 1][0]) {
        s0 = stops[k];
        s1 = stops[k + 1];
        break;
      }
    }
    const span = Math.max(1e-6, s1[0] - s0[0]);
    const u = Math.max(0, Math.min(1, (t - s0[0]) / span));
    const idx = i * 4;
    lut[idx] = Math.round(s0[1] + (s1[1] - s0[1]) * u);
    lut[idx + 1] = Math.round(s0[2] + (s1[2] - s0[2]) * u);
    lut[idx + 2] = Math.round(s0[3] + (s1[3] - s0[3]) * u);
    lut[idx + 3] = Math.round(s0[4] + (s1[4] - s0[4]) * u);
  }
  return lut;
}

const DISC_WF_LUT = buildColorLut([
  [0.00, 4, 8, 20, 255],
  [0.16, 7, 26, 68, 255],
  [0.34, 10, 88, 158, 255],
  [0.52, 0, 196, 212, 255],
  [0.68, 72, 230, 96, 255],
  [0.82, 250, 204, 21, 255],
  [0.92, 249, 115, 22, 255],
  [0.97, 239, 68, 68, 255],
  [1.00, 255, 255, 255, 255],
]);

const DISC_DPX_LUT = buildColorLut([
  [0.00, 0, 0, 0, 0],
  [0.06, 8, 76, 118, 52],
  [0.22, 14, 158, 184, 132],
  [0.45, 34, 197, 94, 178],
  [0.68, 234, 179, 8, 210],
  [0.86, 249, 115, 22, 232],
  [0.95, 239, 68, 68, 244],
  [1.00, 254, 249, 195, 250],
]);

const DISC_PAD_L = 48;
const DISC_PAD_R = 14;
const DISC_PAD_T = 14;
const DISC_PAD_B = 24;

const discView = {
  showHistogram: localStorage.getItem('civicmesh_disc_hist') !== '0',
  showWaterfall: localStorage.getItem('civicmesh_disc_wf') !== '0',
  autoRange: localStorage.getItem('civicmesh_disc_auto') !== '0',
  gridSnap: localStorage.getItem('civicmesh_disc_snap') !== '0',
  zoom: 1.0,
  panCenter: 0.5,
  spanKey: '',
  // Zero-copy Uint8 spectrum buffers (-130.0 + u8 * 0.5 dB)
  binsU8: null,
  maxHoldU8: null,
  localMaxHoldU8: null,
  nBins: 0,
  // Incremental DPX persistence grid (Layer 2: 512 x 110, O(512) per hop!)
  dpxW: 512,
  dpxH: 110,
  dpxGrid: null,
  dpxOff: null,
  dpxOffCtx: null,
  dpxImg: null,
  // WebGL2 1D Texture Ring-Buffer Waterfall (with automatic 2D GPU Shift-Blit fallback)
  wfEngine: null,
  wfMode: '2d',
  wfRowH: 190,
  // Dirty flags & rAF scheduler (0% CPU when idle, never collides mid-paint!)
  rafId: null,
  dirtyGrid: true,
  dirtyDpx: false,
  dirtyWfRow: false,
  dirtyWfDraw: true,
  dirtyOverlay: true,
  lastCssW: 0,
  lastGridKey: '',
  lastWfScaleKey: '',
  // Stabilized Auto-dB scale (EMA + hysteresis deadband -> zero Y-axis bouncing!)
  smoothNf: null,
  smoothPeak: null,
  latchedMinDb: null,
  latchedMaxDb: null,
  // Live FPS / hop-rate meter
  hopTimes: [],
  hopsPerSec: 0,
  hover: { active: false, x: 0, y: 0, stageId: null, freqHz: null },
  drag: { active: false, startX: 0, startPan: 0.5, moved: false },
};

function syncDiscToolbar() {
  const bHist = document.getElementById('btn-disc-toggle-hist');
  const bWf = document.getElementById('btn-disc-toggle-wf');
  const bAuto = document.getElementById('btn-disc-toggle-auto');
  const bSnap = document.getElementById('btn-disc-toggle-snap');
  const zLbl = document.getElementById('disc-zoom-lbl');
  const wfStage = document.getElementById('disc-wf-stage');
  const dpxCanvas = document.getElementById('disc-fft-dpx');
  if (bHist) bHist.classList.toggle('active', discView.showHistogram);
  if (bWf) bWf.classList.toggle('active', discView.showWaterfall);
  if (bAuto) bAuto.classList.toggle('active', discView.autoRange);
  if (bSnap) bSnap.classList.toggle('active', discView.gridSnap);
  if (zLbl) zLbl.textContent = `${discView.zoom.toFixed(1)}×`;
  if (wfStage) wfStage.classList.toggle('hidden', !discView.showWaterfall);
  if (dpxCanvas) dpxCanvas.classList.toggle('hidden', !discView.showHistogram);
}

// ---- WebGL2 R8 Texture Ring-Buffer Waterfall (with 2D Hardware Shift-Blit Fallback) ----
class DiscWaterfallRenderer {
  constructor(canvas) {
    this.canvas = canvas;
    this.isWebGL2 = false;
    this.gl = null;
    this.ctx2d = null;
    this.texW = 2048;
    this.texH = 190;
    this.headRow = 0;
    this.rowImg2d = null;
    this._initGL();
  }

  _initGL() {
    try {
      const gl = this.canvas.getContext('webgl2', {
        alpha: false,
        antialias: false,
        depth: false,
        stencil: false,
        preserveDrawingBuffer: false,
        powerPreference: 'high-performance',
      });
      if (!gl) return this._init2D();

      const vsSrc = `#version 300 es
        in vec2 a_pos;
        out vec2 v_uv;
        void main() {
          v_uv = vec2(a_pos.x * 0.5 + 0.5, 0.5 - a_pos.y * 0.5);
          gl_Position = vec4(a_pos, 0.0, 1.0);
        }`;
      const fsSrc = `#version 300 es
        precision mediump float;
        in vec2 v_uv;
        uniform sampler2D u_data;
        uniform sampler2D u_lut;
        uniform float u_headV;
        uniform float u_fracStart;
        uniform float u_fracEnd;
        uniform float u_stepU;
        uniform float u_minNorm;
        uniform float u_invSpan;
        out vec4 outColor;
        void main() {
          float u = mix(u_fracStart, u_fracEnd, v_uv.x);
          float v = fract(u_headV - v_uv.y);
          float s0 = texture(u_data, vec2(clamp(u - u_stepU * 0.35, 0.0, 1.0), v)).r;
          float s1 = texture(u_data, vec2(u, v)).r;
          float s2 = texture(u_data, vec2(clamp(u + u_stepU * 0.35, 0.0, 1.0), v)).r;
          float val = max(s1, max(s0, s2));
          float norm = clamp((val - u_minNorm) * u_invSpan, 0.0, 1.0);
          outColor = texture(u_lut, vec2(norm, 0.5));
        }`;

      const compile = (type, src) => {
        const sh = gl.createShader(type);
        gl.shaderSource(sh, src);
        gl.compileShader(sh);
        if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
          gl.deleteShader(sh);
          return null;
        }
        return sh;
      };
      const vs = compile(gl.VERTEX_SHADER, vsSrc);
      const fs = compile(gl.FRAGMENT_SHADER, fsSrc);
      if (!vs || !fs) return this._init2D();

      const prog = gl.createProgram();
      gl.attachShader(prog, vs);
      gl.attachShader(prog, fs);
      gl.linkProgram(prog);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) return this._init2D();

      this.gl = gl;
      this.prog = prog;
      this.isWebGL2 = true;
      gl.useProgram(prog);

      const buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
      const locPos = gl.getAttribLocation(prog, 'a_pos');
      gl.enableVertexAttribArray(locPos);
      gl.vertexAttribPointer(locPos, 2, gl.FLOAT, false, 0, 0);

      // R8 ring-buffer data texture (2048 x 190 = 380 KB VRAM)
      this.texData = gl.createTexture();
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, this.texData);
      gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.REPEAT);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.R8, this.texW, this.texH, 0, gl.RED, gl.UNSIGNED_BYTE, new Uint8Array(this.texW * this.texH));

      // 256x1 RGBA colormap LUT texture
      this.texLut = gl.createTexture();
      gl.activeTexture(gl.TEXTURE1);
      gl.bindTexture(gl.TEXTURE_2D, this.texLut);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 256, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, DISC_WF_LUT);

      gl.uniform1i(gl.getUniformLocation(prog, 'u_data'), 0);
      gl.uniform1i(gl.getUniformLocation(prog, 'u_lut'), 1);
      this.uHeadV = gl.getUniformLocation(prog, 'u_headV');
      this.uFracStart = gl.getUniformLocation(prog, 'u_fracStart');
      this.uFracEnd = gl.getUniformLocation(prog, 'u_fracEnd');
      this.uStepU = gl.getUniformLocation(prog, 'u_stepU');
      this.uMinNorm = gl.getUniformLocation(prog, 'u_minNorm');
      this.uInvSpan = gl.getUniformLocation(prog, 'u_invSpan');
      discView.wfMode = 'WebGL2';
    } catch {
      this._init2D();
    }
  }

  _init2D() {
    this.isWebGL2 = false;
    this.gl = null;
    this.ctx2d = this.canvas.getContext('2d', { alpha: false });
    discView.wfMode = '2D-Blit';
  }

  resize(plotW, cssH) {
    const w = Math.max(64, Math.round(plotW));
    const h = Math.max(64, Math.round(cssH));
    if (this.canvas.width !== w || this.canvas.height !== h) {
      this.canvas.width = w;
      this.canvas.height = h;
      if (this.isWebGL2 && this.gl) {
        this.gl.viewport(0, 0, w, h);
      } else if (this.ctx2d) {
        this.ctx2d.fillStyle = '#040814';
        this.ctx2d.fillRect(0, 0, w, h);
        this.rowImg2d = this.ctx2d.createImageData(w, 1);
      }
    }
  }

  clear() {
    this.headRow = 0;
    if (this.isWebGL2 && this.gl) {
      const gl = this.gl;
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, this.texData);
      gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, this.texW, this.texH, gl.RED, gl.UNSIGNED_BYTE, new Uint8Array(this.texW * this.texH));
    } else if (this.ctx2d) {
      this.ctx2d.fillStyle = '#040814';
      this.ctx2d.fillRect(0, 0, this.canvas.width, this.canvas.height);
    }
  }

  pushRow(binsU8, bounds, dbRange) {
    if (!binsU8 || !binsU8.length) return;
    if (this.isWebGL2 && this.gl) {
      const gl = this.gl;
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, this.texData);
      if (binsU8.length !== this.texW) {
        this.texW = binsU8.length;
        this.headRow = 0;
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.R8, this.texW, this.texH, 0, gl.RED, gl.UNSIGNED_BYTE, new Uint8Array(this.texW * this.texH));
      }
      // Single 2 KB GPU texture row upload!
      gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
      gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, this.headRow, this.texW, 1, gl.RED, gl.UNSIGNED_BYTE, binsU8);
      this.headRow = (this.headRow + 1) % this.texH;
    } else if (this.ctx2d) {
      // Fallback: 2D Hardware GPU Shift-Blit (shift existing bitmap down 1px + paint ONLY top 1px row)
      const w = this.canvas.width;
      const h = this.canvas.height;
      if (w < 2 || h < 2) return;
      this.ctx2d.drawImage(this.canvas, 0, 0, w, h - 1, 0, 1, w, h - 1);
      if (!this.rowImg2d || this.rowImg2d.width !== w) {
        this.rowImg2d = this.ctx2d.createImageData(w, 1);
      }
      const out = this.rowImg2d.data;
      const n = binsU8.length;
      const bStart = bounds.fracStart * n;
      const bSpan = (bounds.fracEnd - bounds.fracStart) * n;
      const invSpan = 1 / Math.max(1, dbRange.wfMaxDb - dbRange.wfMinDb);
      for (let x = 0; x < w; x++) {
        const i0 = Math.max(0, Math.min(n - 1, Math.floor(bStart + (x / w) * bSpan)));
        const i1 = Math.max(i0 + 1, Math.min(n, Math.ceil(bStart + ((x + 1) / w) * bSpan)));
        let mU8 = 0;
        for (let k = i0; k < i1; k++) {
          if (binsU8[k] > mU8) mU8 = binsU8[k];
        }
        const db = -130.0 + mU8 * 0.5;
        const t = Math.max(0, Math.min(1, (db - dbRange.wfMinDb) * invSpan));
        const li = Math.round(t * 255) * 4;
        const o = x * 4;
        out[o] = DISC_WF_LUT[li];
        out[o + 1] = DISC_WF_LUT[li + 1];
        out[o + 2] = DISC_WF_LUT[li + 2];
        out[o + 3] = 255;
      }
      this.ctx2d.putImageData(this.rowImg2d, 0, 0);
    }
  }

  draw(bounds, dbRange) {
    if (!this.isWebGL2 || !this.gl) return;
    const gl = this.gl;
    gl.useProgram(this.prog);
    const headV = ((this.headRow - 0.5 + this.texH) % this.texH) / this.texH;
    const minNorm = (dbRange.wfMinDb + 130.0) / 127.5;
    const spanNorm = Math.max(0.01, (dbRange.wfMaxDb - dbRange.wfMinDb) / 127.5);
    const stepU = (bounds.fracEnd - bounds.fracStart) / Math.max(1, this.canvas.width);
    gl.uniform1f(this.uHeadV, headV);
    gl.uniform1f(this.uFracStart, bounds.fracStart);
    gl.uniform1f(this.uFracEnd, bounds.fracEnd);
    gl.uniform1f(this.uStepU, stepU);
    gl.uniform1f(this.uMinNorm, minNorm);
    gl.uniform1f(this.uInvSpan, 1.0 / spanNorm);
    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
  }
}

function ensureDiscWfEngine() {
  if (!discView.wfEngine) {
    const glCanvas = document.getElementById('disc-wf-gl');
    if (glCanvas) discView.wfEngine = new DiscWaterfallRenderer(glCanvas);
  }
  return discView.wfEngine;
}

function clearDiscDpxGrid() {
  if (discView.dpxGrid) discView.dpxGrid.fill(0);
  const dpxEl = document.getElementById('disc-fft-dpx');
  if (dpxEl && dpxEl.width > 0 && dpxEl.height > 0) {
    dpxEl.getContext('2d').clearRect(0, 0, dpxEl.width, dpxEl.height);
  }
}

function ingestBinarySpectrumFrame(arrayBuf) {
  if (!arrayBuf || arrayBuf.byteLength < 48) return false;
  const dv = new DataView(arrayBuf);
  if (dv.getUint32(0, true) !== 0x434d5350) return false; // "CMSP"

  const flags = dv.getUint16(6, true);
  const startHz = dv.getFloat64(8, true);
  const endHz = dv.getFloat64(16, true);
  const centerHz = dv.getFloat64(24, true);
  const hopIndex = dv.getUint16(32, true);
  const hopCount = dv.getUint16(34, true);
  const nfDb = dv.getInt16(36, true) / 10.0;
  const threshDb = dv.getInt16(38, true) / 10.0;
  const nBins = dv.getUint16(40, true);
  const deviceId = dv.getUint16(46, true);
  if (nBins < 16 || arrayBuf.byteLength < 48 + nBins * 2) return false;

  const binsU8 = new Uint8Array(arrayBuf, 48, nBins);
  const maxU8 = new Uint8Array(arrayBuf, 48 + nBins, nBins);

  const key = `${Math.round(startHz)}:${Math.round(endHz)}:${nBins}`;
  if (discView.spanKey && discView.spanKey !== key) {
    const prevParts = discView.spanKey.split(':');
    const prevSpan = prevParts.length >= 2 ? (Number(prevParts[1]) - Number(prevParts[0])) : 0;
    const nextSpan = Math.round(endHz) - Math.round(startHz);
    const isBrowsingFrame = (flags & 4) !== 0;
    discView.localMaxHoldU8 = null;
    if (!isBrowsingFrame || Math.abs(nextSpan - prevSpan) > 50000) {
      discView.zoom = 1.0;
      discView.panCenter = 0.5;
      discView.smoothNf = null;
      discView.smoothPeak = null;
      discView.latchedMinDb = null;
      discView.latchedMaxDb = null;
      ensureDiscWfEngine()?.clear();
    }
    clearDiscDpxGrid();
    discView.dirtyGrid = true;
    syncDiscToolbar();
  }
  discView.spanKey = key;
  discView.nBins = nBins;
  discView.binsU8 = binsU8;
  discView.maxHoldU8 = maxU8;

  if (!discView.localMaxHoldU8 || discView.localMaxHoldU8.length !== nBins) {
    discView.localMaxHoldU8 = new Uint8Array(maxU8);
  } else {
    const lmh = discView.localMaxHoldU8;
    for (let i = 0; i < nBins; i++) {
      if (binsU8[i] > lmh[i]) lmh[i] = binsU8[i];
    }
  }

  state.discovery = {
    ...(state.discovery || {}),
    active: (flags & 1) !== 0,
    listening: (flags & 2) !== 0,
    browsing: (flags & 4) !== 0,
    device_id: deviceId,
    start_hz: startHz,
    end_hz: endHz,
    current_center_hz: centerHz,
    hop_index: hopIndex,
    hop_count: hopCount,
    noise_floor_db: nfDb,
    threshold_db: threshDb,
    n_bins: nBins,
  };

  // Track real-time sweep/frame rate (1s sliding window)
  const now = performance.now();
  discView.hopTimes.push(now);
  while (discView.hopTimes.length && now - discView.hopTimes[0] > 1500) {
    discView.hopTimes.shift();
  }
  if (discView.hopTimes.length >= 2) {
    const dt = (now - discView.hopTimes[0]) / 1000;
    discView.hopsPerSec = dt > 0.05 ? (discView.hopTimes.length - 1) / dt : 0;
  }

  scheduleDiscPaint({ dpx: true, wfRow: true, wfDraw: true, overlay: true });
  return true;
}

function pushDiscoverySpectrumFrame(disc) {
  // Backward-compatible path for legacy JSON discovery_spectrum payloads (if any)
  if (!disc || !Array.isArray(disc.bins_db) || !disc.bins_db.length) return;
  const nBins = disc.bins_db.length;
  const binsU8 = new Uint8Array(nBins);
  const maxU8 = new Uint8Array(nBins);
  const mhArr = Array.isArray(disc.max_hold_db) && disc.max_hold_db.length === nBins ? disc.max_hold_db : disc.bins_db;
  for (let i = 0; i < nBins; i++) {
    binsU8[i] = Math.max(0, Math.min(255, Math.round((disc.bins_db[i] + 130.0) * 2.0)));
    maxU8[i] = Math.max(0, Math.min(255, Math.round((mhArr[i] + 130.0) * 2.0)));
  }
  discView.nBins = nBins;
  discView.binsU8 = binsU8;
  discView.maxHoldU8 = maxU8;
  discView.localMaxHoldU8 = new Uint8Array(maxU8);
  scheduleDiscPaint({ grid: true, dpx: true, wfRow: true, wfDraw: true, overlay: true });
}

function resetDiscoveryDisplay(resetZoom = true) {
  clearDiscDpxGrid();
  ensureDiscWfEngine()?.clear();
  discView.smoothNf = null;
  discView.smoothPeak = null;
  discView.latchedMinDb = null;
  discView.latchedMaxDb = null;
  if (resetZoom) {
    discView.zoom = 1.0;
    discView.panCenter = 0.5;
    syncDiscToolbar();
  }
  if (discView.binsU8 && discView.binsU8.length) {
    discView.localMaxHoldU8 = new Uint8Array(discView.binsU8);
  } else {
    discView.localMaxHoldU8 = null;
  }
  scheduleDiscPaint({ grid: true, dpx: true, wfRow: true, wfDraw: true, overlay: true });
}

function getDiscViewBounds() {
  const disc = state.discovery || {};
  const startHz = Number(disc.start_hz || state.settings.discovery_start_hz || 150000000);
  const endHz = Number(disc.end_hz || state.settings.discovery_end_hz || 174000000);
  const fullSpan = Math.max(1, endHz - startHz);
  const zoom = Math.max(1.0, Math.min(16.0, discView.zoom));
  const halfFrac = 0.5 / zoom;
  discView.panCenter = Math.max(halfFrac, Math.min(1 - halfFrac, discView.panCenter));
  const fracStart = discView.panCenter - halfFrac;
  const fracEnd = discView.panCenter + halfFrac;
  const viewStartHz = startHz + fracStart * fullSpan;
  const viewEndHz = startHz + fracEnd * fullSpan;
  return {
    startHz,
    endHz,
    fullSpan,
    zoom,
    fracStart,
    fracEnd,
    viewStartHz,
    viewEndHz,
    viewSpan: Math.max(1, viewEndHz - viewStartHz),
  };
}

function computeDiscDbRange(binsU8, maxHoldU8, fracStart, fracEnd, disc) {
  let instNf = disc.noise_floor_db != null && Number.isFinite(Number(disc.noise_floor_db))
    ? Number(disc.noise_floor_db)
    : -100;
  let instPeak = instNf + 20;

  if (binsU8 && binsU8.length) {
    // Use full-band 25th-percentile of valid bins (u8 > 25 -> > -117.5 dB) so individual hop fluctuations
    // don't jerk the noise floor up and down across a wide sweep!
    const hist256 = new Uint16Array(256);
    let validCnt = 0;
    for (let i = 0; i < binsU8.length; i += 2) {
      const u = binsU8[i];
      if (u > 25) {
        hist256[u]++;
        validCnt++;
      }
    }
    if (validCnt >= 64) {
      const target = Math.floor(validCnt * 0.25);
      let acc = 0;
      for (let u = 26; u < 256; u++) {
        acc += hist256[u];
        if (acc >= target) {
          instNf = -130.0 + u * 0.5;
          break;
        }
      }
    }

    const i0 = Math.max(0, Math.floor(fracStart * binsU8.length));
    const i1 = Math.min(binsU8.length, Math.ceil(fracEnd * binsU8.length));
    let pU8 = 0;
    for (let i = i0; i < i1; i++) {
      if (binsU8[i] > pU8) pU8 = binsU8[i];
      if (maxHoldU8 && maxHoldU8[i] > pU8) pU8 = maxHoldU8[i];
    }
    if (pU8 > 0) instPeak = Math.min(-2.5, -130.0 + pU8 * 0.5);
  }

  // Smooth EMA with fast-attack / slow-release peak + hysteresis deadband -> rock-steady Y-axis!
  if (discView.smoothNf === null || Math.abs(instNf - discView.smoothNf) > 18) {
    discView.smoothNf = instNf;
  } else {
    discView.smoothNf = discView.smoothNf * 0.94 + instNf * 0.06;
  }
  if (discView.smoothPeak === null || Math.abs(instPeak - discView.smoothPeak) > 25) {
    discView.smoothPeak = instPeak;
  } else if (instPeak > discView.smoothPeak) {
    discView.smoothPeak = discView.smoothPeak * 0.78 + instPeak * 0.22;
  } else {
    discView.smoothPeak = discView.smoothPeak * 0.992 + instPeak * 0.008;
  }

  const nf = discView.smoothNf;
  const peakDb = discView.smoothPeak;

  if (!discView.autoRange) {
    return { nf, peakDb, minDb: -115, maxDb: -15, wfMinDb: -108, wfMaxDb: -45 };
  }

  const targetMin = Math.max(-125, Math.floor((nf - 10) / 10) * 10);
  const targetMax = Math.min(0, Math.ceil(Math.max(nf + 48, peakDb + 10) / 10) * 10);

  if (discView.latchedMinDb === null) {
    discView.latchedMinDb = targetMin;
  } else if (nf < discView.latchedMinDb + 4) {
    discView.latchedMinDb = targetMin;
  } else if (nf > discView.latchedMinDb + 18) {
    discView.latchedMinDb = targetMin;
  }

  if (discView.latchedMaxDb === null) {
    discView.latchedMaxDb = Math.max(discView.latchedMinDb + 40, targetMax);
  } else if (peakDb > discView.latchedMaxDb - 3) {
    discView.latchedMaxDb = Math.min(0, Math.ceil((peakDb + 10) / 10) * 10);
  } else if (peakDb < discView.latchedMaxDb - 22 && nf + 44 < discView.latchedMaxDb - 10) {
    discView.latchedMaxDb = Math.max(discView.latchedMinDb + 40, targetMax);
  }

  const minDb = discView.latchedMinDb;
  const safeMaxDb = Math.max(minDb + 40, discView.latchedMaxDb);
  const wfMinDb = nf - 3.5;
  const wfMaxDb = Math.max(nf + 36, Math.min(safeMaxDb - 2, peakDb + 4));
  return { nf, peakDb, minDb, maxDb: safeMaxDb, wfMinDb, wfMaxDb };
}

function syncCanvasDpr(canvas, cssW, cssH) {
  const dpr = window.devicePixelRatio || 1;
  const tw = Math.round(cssW * dpr);
  const th = Math.round(cssH * dpr);
  if (canvas.width !== tw || canvas.height !== th) {
    canvas.width = tw;
    canvas.height = th;
    return true;
  }
  return false;
}

// Layer 1 (Static Bottom Canvases): Redrawn ONLY on load, resize, zoom/pan, or dB-range change!
function paintDiscStaticLayers(cssW, bounds, dbRange) {
  const gridEl = document.getElementById('disc-fft-grid');
  const scaleEl = document.getElementById('disc-wf-scale');
  const dpr = window.devicePixelRatio || 1;
  const padL = DISC_PAD_L;
  const padR = DISC_PAD_R;
  const padT = DISC_PAD_T;
  const padB = DISC_PAD_B;
  const fftH = 240;
  const wfH = discView.wfRowH;
  const plotW = cssW - padL - padR;
  const plotH = fftH - padT - padB;
  const { minDb, maxDb } = dbRange;

  const gridKey = `${Math.round(cssW)}:${minDb}:${maxDb}:${bounds.viewStartHz.toFixed(0)}:${bounds.viewEndHz.toFixed(0)}`;
  if (gridEl && (discView.dirtyGrid || discView.lastGridKey !== gridKey)) {
    syncCanvasDpr(gridEl, cssW, fftH);
    const ctx = gridEl.getContext('2d');
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.fillStyle = '#070b14';
    ctx.fillRect(0, 0, cssW, fftH);

    const dbToY = (db) => padT + plotH * (1 - (Math.max(minDb, Math.min(maxDb, db)) - minDb) / Math.max(1, maxDb - minDb));
    const dbStep = (maxDb - minDb) <= 45 ? 5 : 10;
    ctx.strokeStyle = 'rgba(51, 65, 85, 0.42)';
    ctx.lineWidth = 1;
    ctx.fillStyle = '#64748b';
    ctx.font = '10px ui-monospace, monospace';
    const firstTick = Math.ceil(minDb / dbStep) * dbStep;
    for (let db = firstTick; db <= maxDb; db += dbStep) {
      const y = dbToY(db);
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(cssW - padR, y);
      ctx.stroke();
      ctx.fillText(`${db} dB`, 4, y + 3.5);
    }

    const freqDecimals = bounds.viewSpan < 1e6 ? 4 : (bounds.viewSpan < 5e6 ? 3 : 2);
    for (let i = 0; i <= 6; i++) {
      const frac = i / 6;
      const x = padL + frac * plotW;
      ctx.beginPath();
      ctx.moveTo(x, padT);
      ctx.lineTo(x, padT + plotH);
      ctx.stroke();
      const mhz = ((bounds.viewStartHz + frac * bounds.viewSpan) / 1e6).toFixed(freqDecimals);
      const tx = i === 0 ? padL : (i === 6 ? cssW - padR - ctx.measureText(mhz).width : x - ctx.measureText(mhz).width / 2);
      ctx.fillText(mhz, Math.max(padL, Math.min(cssW - padR - 36, tx)), fftH - 6);
    }
    ctx.restore();
    discView.lastGridKey = gridKey;
  }

  const wfScaleKey = `${Math.round(cssW)}:${Math.round(dbRange.wfMinDb)}:${Math.round(dbRange.wfMaxDb)}`;
  if (scaleEl && discView.showWaterfall && (discView.dirtyGrid || discView.lastWfScaleKey !== wfScaleKey)) {
    syncCanvasDpr(scaleEl, cssW, wfH);
    const ctx = scaleEl.getContext('2d');
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.fillStyle = '#040814';
    ctx.fillRect(0, 0, cssW, wfH);

    const barX = 6;
    const barW = 8;
    const barY = 12;
    const barH = wfH - 24;
    const grad = ctx.createLinearGradient(0, barY, 0, barY + barH);
    grad.addColorStop(0.00, '#ffffff');
    grad.addColorStop(0.08, '#ef4444');
    grad.addColorStop(0.20, '#facc15');
    grad.addColorStop(0.36, '#48e660');
    grad.addColorStop(0.54, '#00c4d4');
    grad.addColorStop(0.76, '#0a589e');
    grad.addColorStop(1.00, '#040814');
    ctx.fillStyle = grad;
    ctx.fillRect(barX, barY, barW, barH);
    ctx.strokeStyle = 'rgba(100, 116, 139, 0.5)';
    ctx.lineWidth = 1;
    ctx.strokeRect(barX, barY, barW, barH);

    ctx.fillStyle = '#64748b';
    ctx.font = '9px ui-monospace, monospace';
    ctx.fillText(`${Math.round(dbRange.wfMaxDb)}`, barX + barW + 3, barY + 7);
    ctx.fillText(`${Math.round((dbRange.wfMaxDb + dbRange.wfMinDb) / 2)}`, barX + barW + 3, barY + barH / 2 + 3);
    ctx.fillText(`${Math.round(dbRange.wfMinDb)}`, barX + barW + 3, barY + barH);
    ctx.restore();
    discView.lastWfScaleKey = wfScaleKey;
  }
}

// Layer 2 (DPX Persistence Histogram): O(512) incremental decay + 1-frame splat (< 0.15 ms!)
function paintDiscDpxLayer(cssW, binsU8, bounds, dbRange) {
  const dpxEl = document.getElementById('disc-fft-dpx');
  if (!dpxEl || !discView.showHistogram || !binsU8 || !binsU8.length) return;
  const W = discView.dpxW;
  const H = discView.dpxH;
  if (!discView.dpxGrid) {
    discView.dpxGrid = new Float32Array(W * H);
    discView.dpxOff = document.createElement('canvas');
    discView.dpxOff.width = W;
    discView.dpxOff.height = H;
    discView.dpxOffCtx = discView.dpxOff.getContext('2d');
    discView.dpxImg = discView.dpxOffCtx.createImageData(W, H);
  }
  const grid = discView.dpxGrid;
  const out = discView.dpxImg.data;
  const { minDb, maxDb } = dbRange;
  const dbSpan = Math.max(1, maxDb - minDb);

  // Decay existing persistence grid smoothly
  let maxVal = 1.6;
  for (let i = 0; i < grid.length; i++) {
    const v = grid[i] * 0.94;
    grid[i] = v < 0.015 ? 0 : v;
    if (v > maxVal) maxVal = v;
  }

  // Splat current single frame across W columns
  const n = binsU8.length;
  const bStart = bounds.fracStart * n;
  const bSpan = (bounds.fracEnd - bounds.fracStart) * n;
  for (let cx = 0; cx < W; cx++) {
    const i0 = Math.max(0, Math.min(n - 1, Math.floor(bStart + (cx / W) * bSpan)));
    const i1 = Math.max(i0 + 1, Math.min(n, Math.ceil(bStart + ((cx + 1) / W) * bSpan)));
    let maxU8 = 0;
    let minU8 = 255;
    for (let k = i0; k < i1; k++) {
      const u = binsU8[k];
      if (u > maxU8) maxU8 = u;
      if (u < minU8) minU8 = u;
    }
    if (maxU8 <= 2) continue;
    const vMax = -130.0 + maxU8 * 0.5;
    const vMin = -130.0 + minU8 * 0.5;
    const ryTop = Math.max(0, Math.min(H - 1, Math.round((1 - (vMax - minDb) / dbSpan) * (H - 1))));
    const ryBot = Math.max(ryTop, Math.min(H - 1, Math.round((1 - (vMin - minDb) / dbSpan) * (H - 1))));
    for (let r = ryTop; r <= ryBot; r++) {
      const idx = r * W + cx;
      const nv = grid[idx] + 1.0;
      grid[idx] = nv;
      if (nv > maxVal) maxVal = nv;
    }
    if (ryTop > 0) grid[(ryTop - 1) * W + cx] += 0.4;
    if (ryBot < H - 1) grid[(ryBot + 1) * W + cx] += 0.4;
  }

  const invMax = 1 / maxVal;
  for (let p = 0; p < W * H; p++) {
    const val = grid[p];
    const o = p * 4;
    if (val <= 0.04) {
      out[o + 3] = 0;
      continue;
    }
    const norm = Math.min(1, Math.pow(val * invMax, 0.58));
    const li = Math.min(255, Math.max(1, Math.round(norm * 255))) * 4;
    out[o] = DISC_DPX_LUT[li];
    out[o + 1] = DISC_DPX_LUT[li + 1];
    out[o + 2] = DISC_DPX_LUT[li + 2];
    out[o + 3] = DISC_DPX_LUT[li + 3];
  }
  discView.dpxOffCtx.putImageData(discView.dpxImg, 0, 0);

  const dpr = window.devicePixelRatio || 1;
  const fftH = 240;
  syncCanvasDpr(dpxEl, cssW, fftH);
  const ctx = dpxEl.getContext('2d');
  ctx.save();
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, dpxEl.width, dpxEl.height);
  ctx.scale(dpr, dpr);
  ctx.imageSmoothingEnabled = true;
  ctx.drawImage(discView.dpxOff, DISC_PAD_L, DISC_PAD_T, cssW - DISC_PAD_L - DISC_PAD_R, fftH - DISC_PAD_T - DISC_PAD_B);
  ctx.restore();
}

// Layer 3 (Top Overlay Canvases): clearRect + 1D FFT stroke + max-hold + cursor + VFO passband + crosshair (< 0.4 ms!)
function paintDiscOverlayLayers(cssW, binsU8, maxHoldU8, bounds, dbRange, cursorHz, isListening, isBrowsing = false) {
  const liveEl = document.getElementById('disc-fft-live');
  const wfOvEl = document.getElementById('disc-wf-overlay');
  const dpr = window.devicePixelRatio || 1;
  const padL = DISC_PAD_L;
  const padR = DISC_PAD_R;
  const padT = DISC_PAD_T;
  const padB = DISC_PAD_B;
  const fftH = 240;
  const wfH = discView.wfRowH;
  const plotW = cssW - padL - padR;
  const plotH = fftH - padT - padB;
  const disc = state.discovery || {};
  const browse = state.discoveryBrowse || {};
  const listen = state.discoveryListen || {};

  // Compute VFO passband shading bounds when browsing or listening
  let vfoLoHz = null;
  let vfoHiHz = null;
  let vfoMuted = false;
  if (cursorHz !== null && (isBrowsing || isListening)) {
    const src = isBrowsing ? browse : listen;
    vfoMuted = isBrowsing && !browse.audio_enabled;
    const m = String(src.detected_mode || src.active_modulation || src.modulation || 'nfm').toLowerCase();
    const bwDefaults = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
    const bwHz = Number(bwDefaults[m] || src.bandwidth_hz || 12500);
    if (m === 'usb') {
      vfoLoHz = cursorHz;
      vfoHiHz = cursorHz + bwHz;
    } else if (m === 'lsb') {
      vfoLoHz = cursorHz - bwHz;
      vfoHiHz = cursorHz;
    } else {
      vfoLoHz = cursorHz - bwHz / 2;
      vfoHiHz = cursorHz + bwHz / 2;
    }
  }

  if (liveEl) {
    syncCanvasDpr(liveEl, cssW, fftH);
    const ctx = liveEl.getContext('2d');
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, liveEl.width, liveEl.height);
    ctx.scale(dpr, dpr);

    if (!binsU8 || !binsU8.length) {
      ctx.fillStyle = '#64748b';
      ctx.font = '13px sans-serif';
      const emptyMsg = state.discUiMode === 'browse'
        ? 'No live spectrum yet — select a tuner and click "Start Browse" or a Quick Band Jump above'
        : 'No sweep spectrum data yet — click "Start Sweep" above';
      ctx.fillText(emptyMsg, padL + 20, padT + plotH / 2);
      ctx.restore();
    } else {
      const { minDb, maxDb } = dbRange;
      const invDbSpan = 1 / Math.max(1, maxDb - minDb);
      const dbToY = (db) => padT + plotH * (1 - (Math.max(minDb, Math.min(maxDb, db)) - minDb) * invDbSpan);

      const n = binsU8.length;
      const f0 = bounds.fracStart * n;
      const fSpan = (bounds.fracEnd - bounds.fracStart) * n;
      const cols = Math.max(2, Math.floor(plotW));

      const strokeTrace = (u8Arr, color, lw, doFill) => {
        ctx.beginPath();
        let firstX = padL;
        let lastX = padL + plotW;
        if (fSpan <= cols) {
          const i0 = Math.max(0, Math.floor(f0));
          const i1 = Math.min(n - 1, Math.ceil(f0 + fSpan));
          for (let k = i0; k <= i1; k++) {
            const x = padL + ((k - f0) / Math.max(1e-6, fSpan)) * plotW;
            const y = dbToY(-130.0 + u8Arr[k] * 0.5);
            if (k === i0) { firstX = x; ctx.moveTo(x, y); }
            else ctx.lineTo(x, y);
            lastX = x;
          }
        } else {
          for (let px = 0; px < cols; px++) {
            const i0 = Math.max(0, Math.min(n - 1, Math.floor(f0 + (px / cols) * fSpan)));
            const i1 = Math.max(i0 + 1, Math.min(n, Math.ceil(f0 + ((px + 1) / cols) * fSpan)));
            let mU8 = 0;
            for (let k = i0; k < i1; k++) {
              if (u8Arr[k] > mU8) mU8 = u8Arr[k];
            }
            const x = padL + (px / (cols - 1)) * plotW;
            const y = dbToY(-130.0 + mU8 * 0.5);
            if (px === 0) { firstX = x; ctx.moveTo(x, y); }
            else ctx.lineTo(x, y);
            lastX = x;
          }
        }
        ctx.strokeStyle = color;
        ctx.lineWidth = lw;
        ctx.stroke();
        if (doFill) {
          ctx.lineTo(lastX, padT + plotH);
          ctx.lineTo(firstX, padT + plotH);
          ctx.closePath();
          const fillGrad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
          const alphaTop = discView.showHistogram ? 0.12 : 0.26;
          fillGrad.addColorStop(0, `rgba(56, 189, 248, ${alphaTop})`);
          fillGrad.addColorStop(1, 'rgba(56, 189, 248, 0.01)');
          ctx.fillStyle = fillGrad;
          ctx.fill();
        }
      };

      ctx.save();
      ctx.beginPath();
      ctx.rect(padL, padT, plotW, plotH);
      ctx.clip();

      // VFO Passband Filter Box (behind traces for crisp SDR++ look)
      if (vfoLoHz !== null && vfoHiHz !== null && vfoHiHz >= bounds.viewStartHz && vfoLoHz <= bounds.viewEndHz) {
        let bx0 = padL + ((vfoLoHz - bounds.viewStartHz) / bounds.viewSpan) * plotW;
        let bx1 = padL + ((vfoHiHz - bounds.viewStartHz) / bounds.viewSpan) * plotW;
        if (bx1 - bx0 < 5) {
          const mid = (bx0 + bx1) / 2;
          bx0 = mid - 2.5;
          bx1 = mid + 2.5;
        }
        ctx.fillStyle = vfoMuted ? 'rgba(148, 163, 184, 0.14)' : 'rgba(34, 197, 94, 0.17)';
        ctx.fillRect(bx0, padT, bx1 - bx0, plotH);
        ctx.strokeStyle = vfoMuted ? 'rgba(148, 163, 184, 0.42)' : 'rgba(34, 197, 94, 0.48)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(bx0, padT);
        ctx.lineTo(bx0, padT + plotH);
        ctx.moveTo(bx1, padT);
        ctx.lineTo(bx1, padT + plotH);
        ctx.stroke();
      }

      if (maxHoldU8 && maxHoldU8.length === n) {
        strokeTrace(maxHoldU8, 'rgba(245, 158, 11, 0.78)', 1.15, false);
      }
      strokeTrace(binsU8, '#38bdf8', 1.35, true);

      // Detection threshold dashed red line (hidden in Live Browse mode)
      if (!isBrowsing && disc.noise_floor_db != null && disc.threshold_db != null) {
        const thrDb = Number(disc.noise_floor_db) + Number(disc.threshold_db);
        const ty = dbToY(thrDb);
        ctx.save();
        ctx.setLineDash([5, 4]);
        ctx.strokeStyle = 'rgba(248, 113, 113, 0.9)';
        ctx.lineWidth = 1.25;
        ctx.beginPath();
        ctx.moveTo(padL, ty);
        ctx.lineTo(padL + plotW, ty);
        ctx.stroke();
        ctx.setLineDash([]);
        const tLbl = `THR ${thrDb.toFixed(1)} dB (+${Number(disc.threshold_db).toFixed(1)})`;
        ctx.font = '10px ui-monospace, monospace';
        const tw = ctx.measureText(tLbl).width;
        ctx.fillStyle = 'rgba(15, 23, 42, 0.78)';
        ctx.fillRect(padL + plotW - tw - 10, Math.max(padT + 2, ty - 14), tw + 8, 13);
        ctx.fillStyle = '#fca5a5';
        ctx.fillText(tLbl, padL + plotW - tw - 6, Math.max(padT + 12, ty - 4));
        ctx.restore();
      }

      // Active green sweep / listen / VFO cursor
      if (cursorHz !== null && cursorHz >= bounds.viewStartHz && cursorHz <= bounds.viewEndHz) {
        const cx = padL + ((cursorHz - bounds.viewStartHz) / bounds.viewSpan) * plotW;
        ctx.strokeStyle = vfoMuted ? '#94a3b8' : '#22c55e';
        ctx.lineWidth = (isListening || isBrowsing) ? 2 : 1.5;
        ctx.beginPath();
        ctx.moveTo(cx, padT);
        ctx.lineTo(cx, padT + plotH);
        ctx.stroke();
        if (isListening || isBrowsing) {
          const lbl = isBrowsing
            ? `VFO ${(cursorHz / 1e6).toFixed(4)} MHz${vfoMuted ? ' (MUTED)' : ''}`
            : `LISTEN ${(cursorHz / 1e6).toFixed(4)} MHz`;
          ctx.font = '10px ui-monospace, monospace';
          const tw = ctx.measureText(lbl).width;
          const lx = Math.min(padL + plotW - tw - 10, Math.max(padL + 4, cx + 6));
          ctx.fillStyle = vfoMuted ? 'rgba(30, 41, 59, 0.90)' : 'rgba(5, 46, 22, 0.88)';
          ctx.fillRect(lx - 3, padT + 3, tw + 6, 14);
          ctx.fillStyle = vfoMuted ? '#cbd5e1' : '#4ade80';
          ctx.fillText(lbl, lx, padT + 13);
        }
      }

      // Hover crosshair + readout tooltip
      if (discView.hover.active && discView.hover.freqHz !== null) {
        const hHz = discView.hover.freqHz;
        if (hHz >= bounds.viewStartHz && hHz <= bounds.viewEndHz) {
          const hx = padL + ((hHz - bounds.viewStartHz) / bounds.viewSpan) * plotW;
          const binIdx = Math.max(0, Math.min(n - 1, Math.round(((hHz - bounds.startHz) / bounds.fullSpan) * (n - 1))));
          const liveDb = -130.0 + binsU8[binIdx] * 0.5;
          const mhDb = maxHoldU8 && maxHoldU8.length === n ? (-130.0 + maxHoldU8[binIdx] * 0.5) : liveDb;
          const snrDb = liveDb - dbRange.nf;
          const hy = dbToY(liveDb);

          ctx.save();
          ctx.setLineDash([4, 3]);
          ctx.strokeStyle = 'rgba(226, 232, 240, 0.72)';
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.moveTo(hx, padT);
          ctx.lineTo(hx, padT + plotH);
          ctx.moveTo(padL, hy);
          ctx.lineTo(padL + plotW, hy);
          ctx.stroke();
          ctx.setLineDash([]);

          ctx.fillStyle = '#38bdf8';
          ctx.beginPath();
          ctx.arc(hx, hy, 3.2, 0, Math.PI * 2);
          ctx.fill();

          const stepHz = Number(state.settings.discovery_step_hz || 12500);
          const displayHz = (discView.gridSnap && stepHz > 0)
            ? Math.round(hHz / stepHz) * stepHz
            : Math.round(hHz / 100) * 100;
          const line1 = `${(displayHz / 1e6).toFixed(4)} MHz${discView.gridSnap ? '' : ' (free)'}`;
          const line2 = `Live ${liveDb.toFixed(1)} dB (${snrDb >= 0 ? '+' : ''}${snrDb.toFixed(1)} SNR)`;
          const line3 = isBrowsing
            ? `Peak ${mhDb.toFixed(1)} dB · Click to Tune VFO`
            : `Peak ${mhDb.toFixed(1)} dB · Click to Listen`;
          ctx.font = '10px ui-monospace, monospace';
          const boxW = Math.max(ctx.measureText(line1).width, ctx.measureText(line2).width, ctx.measureText(line3).width) + 14;
          const boxH = 44;
          const bx = hx + 12 + boxW > padL + plotW ? hx - boxW - 12 : hx + 12;
          const by = Math.max(padT + 4, Math.min(padT + plotH - boxH - 4, hy - boxH / 2));

          ctx.fillStyle = 'rgba(15, 23, 42, 0.92)';
          ctx.strokeStyle = 'rgba(56, 189, 248, 0.65)';
          ctx.lineWidth = 1;
          ctx.fillRect(bx, by, boxW, boxH);
          ctx.strokeRect(bx, by, boxW, boxH);

          ctx.fillStyle = '#f8fafc';
          ctx.fillText(line1, bx + 7, by + 13);
          ctx.fillStyle = '#38bdf8';
          ctx.fillText(line2, bx + 7, by + 26);
          ctx.fillStyle = '#94a3b8';
          ctx.fillText(line3, bx + 7, by + 39);
          ctx.restore();
        }
      }

      ctx.restore();
      ctx.restore();
    }
  }

  // Waterfall top overlay (Layer 3): ONLY grid hairlines + VFO passband + green cursor + hover hairline (< 0.05 ms!)
  if (wfOvEl && discView.showWaterfall) {
    syncCanvasDpr(wfOvEl, cssW, wfH);
    const ctx = wfOvEl.getContext('2d');
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, wfOvEl.width, wfOvEl.height);
    ctx.scale(dpr, dpr);

    ctx.strokeStyle = 'rgba(148, 163, 184, 0.14)';
    ctx.lineWidth = 1;
    for (let i = 1; i < 6; i++) {
      const x = padL + (i / 6) * plotW;
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, wfH);
      ctx.stroke();
    }

    if (vfoLoHz !== null && vfoHiHz !== null && vfoHiHz >= bounds.viewStartHz && vfoLoHz <= bounds.viewEndHz) {
      let bx0 = padL + ((vfoLoHz - bounds.viewStartHz) / bounds.viewSpan) * plotW;
      let bx1 = padL + ((vfoHiHz - bounds.viewStartHz) / bounds.viewSpan) * plotW;
      if (bx1 - bx0 < 4) {
        const mid = (bx0 + bx1) / 2;
        bx0 = mid - 2;
        bx1 = mid + 2;
      }
      ctx.fillStyle = vfoMuted ? 'rgba(148, 163, 184, 0.10)' : 'rgba(34, 197, 94, 0.14)';
      ctx.fillRect(bx0, 0, bx1 - bx0, wfH);
    }

    if (cursorHz !== null && cursorHz >= bounds.viewStartHz && cursorHz <= bounds.viewEndHz) {
      const cx = padL + ((cursorHz - bounds.viewStartHz) / bounds.viewSpan) * plotW;
      ctx.strokeStyle = vfoMuted
        ? 'rgba(148, 163, 184, 0.72)'
        : ((isListening || isBrowsing) ? 'rgba(34, 197, 94, 0.92)' : 'rgba(34, 197, 94, 0.55)');
      ctx.lineWidth = (isListening || isBrowsing) ? 1.8 : 1.2;
      ctx.beginPath();
      ctx.moveTo(cx, 0);
      ctx.lineTo(cx, wfH);
      ctx.stroke();
    }

    if (discView.hover.active && discView.hover.freqHz !== null) {
      const hHz = discView.hover.freqHz;
      if (hHz >= bounds.viewStartHz && hHz <= bounds.viewEndHz) {
        const hx = padL + ((hHz - bounds.viewStartHz) / bounds.viewSpan) * plotW;
        ctx.save();
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = 'rgba(226, 232, 240, 0.72)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(hx, 0);
        ctx.lineTo(hx, wfH);
        ctx.stroke();
        ctx.restore();
      }
    }
    ctx.restore();
  }
}

function updateDiscHeaderMeta() {
  const disc = state.discovery || {};
  const badge = document.getElementById('disc-sweep-status');
  const tabBadge = document.getElementById('tab-disc-badge');
  const metaEl = document.getElementById('disc-sweep-meta');
  if (!badge || !metaEl) return;

  const browse = state.discoveryBrowse || {};
  const isBrowsing = Boolean(browse.active && browse.center_hz);
  const listen = state.discoveryListen || {};
  const isListening = Boolean(listen.active && listen.freq_hz);
  const fpsStr = discView.hopsPerSec > 0.2 ? ` · ${discView.hopsPerSec.toFixed(1)} Hz` : '';
  const engTag = ` · ${discView.wfMode}`;

  if (isBrowsing) {
    badge.className = 'badge badge-blue';
    badge.textContent = 'LIVE BROWSE';
    if (tabBadge) tabBadge.classList.remove('hidden');
    const spanHz = Number(browse.usable_bw_hz || (disc.end_hz && disc.start_hz ? disc.end_hz - disc.start_hz : 0));
    const spanStr = spanHz > 0 ? ` · Span ${(spanHz / 1e6).toFixed(2)} MHz` : '';
    const vfoTag = browse.audio_enabled
      ? ` · VFO ${fmtMHz(browse.vfo_hz)} (${String(browse.modulation || 'auto').toUpperCase()})`
      : ' · Muted';
    metaEl.textContent =
      `${browse.device_label || disc.device_label || 'SDR'} · Center ${fmtMHz(browse.center_hz)}${spanStr}${vfoTag}${fpsStr}${engTag}`;
  } else if (isListening) {
    badge.className = 'badge badge-blue';
    badge.textContent = 'LISTENING';
    if (tabBadge) tabBadge.classList.remove('hidden');
    metaEl.textContent =
      `${listen.device_label || disc.device_label || 'SDR'} · Listening @ ${fmtMHz(listen.freq_hz)} (${String(listen.modulation || 'nfm').toUpperCase()})${fpsStr}${engTag}`;
  } else if (disc.active) {
    const hopCount = Number(disc.hop_count || 1);
    badge.className = 'badge badge-green';
    badge.textContent = hopCount <= 1 ? 'PARKED' : 'SWEEPING';
    if (tabBadge) tabBadge.classList.remove('hidden');
    const hopTxt = hopCount <= 1 ? 'No Hopping (1/1)' : `Hop ${(disc.hop_index ?? 0) + 1}/${hopCount}`;
    metaEl.textContent =
      `${disc.device_label || 'SDR'} · ${fmtMHz(disc.current_center_hz)} (${hopTxt}) · NF ${disc.noise_floor_db != null ? Number(disc.noise_floor_db).toFixed(1) : '—'} dB${fpsStr}${engTag}`;
  } else {
    badge.className = 'badge badge-muted';
    badge.textContent = 'Idle';
    if (tabBadge) tabBadge.classList.add('hidden');
    metaEl.textContent = state.discUiMode === 'browse'
      ? 'Select a tuner above and click Start Browse or a Quick Band Jump.'
      : 'Assign a tuner above and click Start Sweep to begin scanning.';
  }
}

// Single requestAnimationFrame render tick — runs ONLY when dirty flags are set (0% idle CPU!)
function runDiscPaint() {
  discView.rafId = null;
  const stage = document.getElementById('disc-fft-stage');
  if (!stage) return;
  syncDiscToolbar();
  updateDiscHeaderMeta();

  const rect = stage.getBoundingClientRect();
  if (rect.width < 10) return; // Tab hidden — skip GPU/canvas work completely!
  const cssW = Math.max(320, rect.width);
  if (Math.abs(cssW - discView.lastCssW) > 1) {
    discView.lastCssW = cssW;
    discView.dirtyGrid = true;
    discView.dirtyWfDraw = true;
    discView.dirtyOverlay = true;
  }

  const disc = state.discovery || {};
  const browse = state.discoveryBrowse || {};
  const isBrowsing = Boolean(browse.active || disc.browsing);
  const listen = state.discoveryListen || {};
  const isListening = Boolean(listen.active && listen.freq_hz);
  const cursorHz = isBrowsing
    ? (Number(browse.vfo_hz || browse.center_hz || disc.current_center_hz || 0) || null)
    : (isListening
      ? Number(listen.freq_hz)
      : (disc.active && disc.current_center_hz ? Number(disc.current_center_hz) : null));

  const binsU8 = discView.binsU8;
  const maxHoldU8 = discView.localMaxHoldU8 || discView.maxHoldU8;
  const bounds = getDiscViewBounds();
  const dbRange = computeDiscDbRange(binsU8, maxHoldU8, bounds.fracStart, bounds.fracEnd, disc);

  // Layer 1: Static grid & waterfall dB scale (auto-checks key so zero redundant redraws!)
  paintDiscStaticLayers(cssW, bounds, dbRange);
  discView.dirtyGrid = false;

  // Layer 2a: DPX Persistence Histogram (O(512) per frame)
  if (discView.dirtyDpx) {
    discView.dirtyDpx = false;
    paintDiscDpxLayer(cssW, binsU8, bounds, dbRange);
  }

  // Layer 2b: WebGL2 Ring-Buffer Waterfall (or 2D Hardware Shift-Blit)
  if (discView.showWaterfall && (discView.dirtyWfRow || discView.dirtyWfDraw)) {
    const wf = ensureDiscWfEngine();
    if (wf) {
      wf.resize(cssW - DISC_PAD_L - DISC_PAD_R, discView.wfRowH);
      if (discView.dirtyWfRow && binsU8) {
        wf.pushRow(binsU8, bounds, dbRange);
      }
      if (discView.dirtyWfRow || discView.dirtyWfDraw) {
        wf.draw(bounds, dbRange);
      }
    }
    discView.dirtyWfRow = false;
    discView.dirtyWfDraw = false;
  }

  // Layer 3: Live 1D FFT trace, Max-Hold, Threshold, VFO Passband, Cursor & Hover Crosshair
  if (discView.dirtyOverlay) {
    discView.dirtyOverlay = false;
    paintDiscOverlayLayers(cssW, binsU8, maxHoldU8, bounds, dbRange, cursorHz, isListening, isBrowsing);
  }
}

function scheduleDiscPaint(flags = {}) {
  if (flags.grid) discView.dirtyGrid = true;
  if (flags.dpx) discView.dirtyDpx = true;
  if (flags.wfRow) discView.dirtyWfRow = true;
  if (flags.wfDraw) discView.dirtyWfDraw = true;
  if (flags.overlay !== false) discView.dirtyOverlay = true;
  if (discView.rafId === null) {
    discView.rafId = requestAnimationFrame(runDiscPaint);
  }
}

// Compatibility entry point used by tab switching, listen bar, resize, etc.
function drawDiscoverySpectrum() {
  scheduleDiscPaint({ grid: true, wfDraw: true, overlay: true });
}

function initDiscoverySpectrumInteractions() {
  const stages = [
    document.getElementById('disc-fft-stage'),
    document.getElementById('disc-wf-stage'),
  ].filter(Boolean);

  ensureDiscWfEngine();

  const clientXToFreq = (stage, clientX) => {
    const rect = stage.getBoundingClientRect();
    const x = clientX - rect.left;
    const plotW = Math.max(1, rect.width - DISC_PAD_L - DISC_PAD_R);
    if (x < DISC_PAD_L || x > rect.width - DISC_PAD_R) return null;
    const bounds = getDiscViewBounds();
    const frac = Math.max(0, Math.min(1, (x - DISC_PAD_L) / plotW));
    return bounds.viewStartHz + frac * bounds.viewSpan;
  };

  stages.forEach((stage) => {
    stage.addEventListener('mousemove', (e) => {
      const rect = stage.getBoundingClientRect();
      const plotW = Math.max(1, rect.width - DISC_PAD_L - DISC_PAD_R);
      if (discView.drag.active) {
        const dx = e.clientX - discView.drag.startX;
        if (Math.abs(dx) >= 4) discView.drag.moved = true;
        if (discView.zoom > 1.01 && discView.drag.moved) {
          const halfFrac = 0.5 / discView.zoom;
          const panDelta = -(dx / plotW) / discView.zoom;
          const rawPan = discView.drag.startPan + panDelta;
          discView.panCenter = Math.max(halfFrac, Math.min(1 - halfFrac, rawPan));
          // Edge-push panning in Browse mode: dragging past left/right edge smoothly pans SDR center!
          if (state.discoveryBrowse.active && (rawPan < halfFrac - 0.02 || rawPan > 1 - halfFrac + 0.02)) {
            const overshoot = rawPan < halfFrac ? (rawPan - halfFrac) : (rawPan - (1 - halfFrac));
            const spanHz = Number(state.discoveryBrowse.usable_bw_hz || (state.discovery.end_hz - state.discovery.start_hz) || 1600000);
            const deltaHz = Math.round((overshoot * spanHz) / 5000) * 5000;
            const targetCenter = Math.max(1000000, Number(discView.drag.browseStartCenter || state.discoveryBrowse.center_hz || 155000000) + deltaHz);
            const nowMs = performance.now();
            if (Math.abs(deltaHz) >= 10000 && (!discView.drag.lastPanMs || nowMs - discView.drag.lastPanMs >= 150)) {
              discView.drag.lastPanMs = nowMs;
              discView.drag.browseStartCenter = targetCenter;
              discView.drag.startX = e.clientX;
              discView.drag.startPan = discView.panCenter;
              const nextVfo = Math.max(1000000, Number(state.discoveryBrowse.vfo_hz || targetCenter) + deltaHz);
              updateDiscoveryBrowse({ center_hz: targetCenter, vfo_hz: nextVfo });
            }
          }
          clearDiscDpxGrid();
          scheduleDiscPaint({ grid: true, wfDraw: true, overlay: true });
        } else if (state.discoveryBrowse.active && discView.drag.moved) {
          const spanHz = Number(state.discoveryBrowse.usable_bw_hz || (state.discovery.end_hz - state.discovery.start_hz) || 1600000);
          const baseCenter = Number(discView.drag.browseStartCenter || state.discoveryBrowse.center_hz || 155000000);
          const baseVfo = Number(discView.drag.browseStartVfo || state.discoveryBrowse.vfo_hz || baseCenter);
          const deltaHz = Math.round(-(dx / Math.max(100, plotW)) * spanHz / 5000) * 5000;
          const targetCenter = Math.max(1000000, baseCenter + deltaHz);
          const targetVfo = Math.max(1000000, baseVfo + deltaHz);
          discView.drag.browsePendingCenter = targetCenter;
          discView.drag.browsePendingVfo = targetVfo;
          const infoEl = document.getElementById('browse-span-info');
          if (infoEl) infoEl.textContent = `Panning center → ${(targetCenter / 1e6).toFixed(4)} MHz`;
          renderBrowseDigitTuner(targetCenter);
          const nowMs = performance.now();
          if (Math.abs(targetCenter - Number(state.discoveryBrowse.center_hz || 0)) >= 15000 && (!discView.drag.lastPanMs || nowMs - discView.drag.lastPanMs >= 140)) {
            discView.drag.lastPanMs = nowMs;
            updateDiscoveryBrowse({ center_hz: targetCenter, vfo_hz: targetVfo });
          }
        }
        return;
      }
      const freqHz = clientXToFreq(stage, e.clientX);
      discView.hover.active = freqHz !== null;
      discView.hover.x = e.clientX - rect.left;
      discView.hover.y = e.clientY - rect.top;
      discView.hover.stageId = stage.id;
      discView.hover.freqHz = freqHz;
      scheduleDiscPaint({ overlay: true });
    });

    stage.addEventListener('mouseleave', () => {
      discView.hover.active = false;
      discView.hover.freqHz = null;
      scheduleDiscPaint({ overlay: true });
    });

    stage.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      discView.drag.active = true;
      discView.drag.startX = e.clientX;
      discView.drag.startPan = discView.panCenter;
      discView.drag.moved = false;
      discView.drag.browseStartCenter = Number(state.discoveryBrowse.center_hz || 155000000);
      discView.drag.browseStartVfo = Number(state.discoveryBrowse.vfo_hz || state.discoveryBrowse.center_hz || 155000000);
      discView.drag.browsePendingCenter = null;
      discView.drag.browsePendingVfo = null;
      discView.drag.lastPanMs = 0;
    });

    stage.addEventListener('wheel', (e) => {
      const freqHz = clientXToFreq(stage, e.clientX);
      if (freqHz === null) return;
      e.preventDefault();
      if (e.shiftKey && state.discoveryBrowse.active) {
        const stepHz = Number(state.settings.discovery_step_hz || 12500);
        const dir = e.deltaY < 0 ? 1 : -1;
        const curVfo = Number(state.discoveryBrowse.vfo_hz || state.discoveryBrowse.center_hz || freqHz);
        const nextVfo = Math.max(1000000, curVfo + dir * stepHz);
        updateDiscoveryBrowse({ vfo_hz: nextVfo });
        return;
      }
      const bounds = getDiscViewBounds();
      const cursorFracInFull = (freqHz - bounds.startHz) / bounds.fullSpan;
      const cursorFracInView = (freqHz - bounds.viewStartHz) / bounds.viewSpan;
      const factor = e.deltaY < 0 ? 1.28 : 1 / 1.28;
      const nextZoom = Math.max(1.0, Math.min(16.0, discView.zoom * factor));
      discView.zoom = nextZoom < 1.05 ? 1.0 : nextZoom;
      const nextViewFrac = 1.0 / discView.zoom;
      discView.panCenter = cursorFracInFull + (0.5 - cursorFracInView) * nextViewFrac;
      clearDiscDpxGrid();
      syncDiscToolbar();
      scheduleDiscPaint({ grid: true, wfDraw: true, overlay: true });
    }, { passive: false });
  });

  window.addEventListener('mouseup', (e) => {
    if (!discView.drag.active) return;
    const wasMoved = discView.drag.moved;
    const pendingCenter = discView.drag.browsePendingCenter;
    const pendingVfo = discView.drag.browsePendingVfo;
    discView.drag.active = false;
    discView.drag.moved = false;
    discView.drag.browsePendingCenter = null;
    discView.drag.browsePendingVfo = null;
    if (wasMoved) {
      if (discView.zoom <= 1.01 && state.discoveryBrowse.active) {
        if (pendingCenter && Math.abs(pendingCenter - Number(state.discoveryBrowse.center_hz || 0)) >= 5000) {
          updateDiscoveryBrowse({ center_hz: pendingCenter, vfo_hz: pendingVfo || pendingCenter });
        } else {
          syncDiscModeUI();
        }
      }
      return;
    }
    const targetStage = stages.find((s) => s === e.target || s.contains(e.target));
    if (!targetStage) return;
    const freqHz = clientXToFreq(targetStage, e.clientX);
    if (freqHz === null) return;
    const stepHz = Number(state.settings.discovery_step_hz || 12500);
    const targetHz = (discView.gridSnap && stepHz > 0)
      ? Math.round(freqHz / stepHz) * stepHz
      : Math.round(freqHz / 100) * 100;
    const curSelMod = document.getElementById('disc-listen-mod')?.value || 'auto';
    const mod = (curSelMod !== 'auto' && targetHz >= 87500000 && targetHz <= 108500000 && (curSelMod === 'nfm' || curSelMod === 'fm')) ? 'wfm' : curSelMod;
    const clickBwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
    const bw = clickBwMap[mod] || 12500;
    if (state.discoveryBrowse.active) {
      discAudio.ensure();
      discAudio.reset();
      updateDiscoveryBrowse({ vfo_hz: targetHz, modulation: mod, bandwidth_hz: bw, audio_enabled: true });
    } else {
      startDiscoveryListen(targetHz, mod, bw);
    }
  });

  const bindToggle = (id, key, storageKey) => {
    const btn = document.getElementById(id);
    if (!btn) return;
    btn.addEventListener('click', () => {
      discView[key] = !discView[key];
      localStorage.setItem(storageKey, discView[key] ? '1' : '0');
      if (key === 'autoRange') clearDiscDpxGrid();
      syncDiscToolbar();
      scheduleDiscPaint({ grid: true, dpx: true, wfDraw: true, overlay: true });
    });
  };
  bindToggle('btn-disc-toggle-hist', 'showHistogram', 'civicmesh_disc_hist');
  bindToggle('btn-disc-toggle-wf', 'showWaterfall', 'civicmesh_disc_wf');
  bindToggle('btn-disc-toggle-auto', 'autoRange', 'civicmesh_disc_auto');
  bindToggle('btn-disc-toggle-snap', 'gridSnap', 'civicmesh_disc_snap');

  document.getElementById('btn-disc-zoom-in')?.addEventListener('click', () => {
    discView.zoom = Math.min(16.0, discView.zoom * 1.5);
    clearDiscDpxGrid();
    syncDiscToolbar();
    scheduleDiscPaint({ grid: true, wfDraw: true, overlay: true });
  });
  document.getElementById('btn-disc-zoom-out')?.addEventListener('click', () => {
    const nz = discView.zoom / 1.5;
    discView.zoom = nz < 1.08 ? 1.0 : nz;
    clearDiscDpxGrid();
    syncDiscToolbar();
    scheduleDiscPaint({ grid: true, wfDraw: true, overlay: true });
  });
  syncDiscToolbar();
}

// ---- Live Channel Hold Web Audio Player ----
const holdAudio = {
  ctx: null,
  gainNode: null,
  nextTime: 0,
  ensure() {
    if (!this.ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      this.ctx = new AC({ sampleRate: 16000 });
      this.gainNode = this.ctx.createGain();
      const volSlider = document.getElementById('channel-hold-vol');
      this.gainNode.gain.value = volSlider ? Number(volSlider.value) / 100 : 0.6;
      this.gainNode.connect(this.ctx.destination);
      this.nextTime = 0;
    }
    if (this.ctx.state === 'suspended') {
      this.ctx.resume().catch(() => {});
    }
    return this.ctx;
  },
  setVolume(v) {
    if (this.gainNode) this.gainNode.gain.value = Math.max(0, Math.min(2.0, Number(v)));
  },
  reset() {
    this.nextTime = 0;
  },
  enqueuePcm16Base64(b64, sampleRate = 16000) {
    if (!state.channelHold || !state.channelHold.active || !b64) return;
    const ctx = this.ensure();
    if (!ctx) return;
    try {
      const bin = atob(b64);
      const nSamples = Math.floor(bin.length / 2);
      if (nSamples <= 0) return;
      const buf = ctx.createBuffer(1, nSamples, sampleRate);
      const ch = buf.getChannelData(0);
      for (let i = 0; i < nSamples; i++) {
        let s = bin.charCodeAt(i * 2) | (bin.charCodeAt(i * 2 + 1) << 8);
        if (s >= 0x8000) s -= 0x10000;
        ch[i] = s / 32768.0;
      }
      const src = ctx.createBufferSource();
      src.buffer = buf;
      src.connect(this.gainNode);
      const now = ctx.currentTime;
      if (this.nextTime < now + 0.02 || this.nextTime > now + 0.65) {
        this.nextTime = now + 0.08;
      }
      src.start(this.nextTime);
      this.nextTime += buf.duration;
    } catch {
      // ignore malformed chunk
    }
  },
};

function renderChannelHoldBar(liveById = null, resolveTunerName = null) {
  const bar = document.getElementById('channel-hold-bar');
  if (!bar) return;
  const h = state.channelHold;
  if (!h || !h.active || h.channel_id == null) {
    bar.classList.add('hidden');
    bar.classList.remove('squelch-open');
    return;
  }
  bar.classList.remove('hidden');
  const chId = Number(h.channel_id);
  const ch = state.channels.find((c) => Number(c.id) === chId);
  const live = liveById ? liveById.get(chId) : ((state.telemetry && state.telemetry.channels) || []).find((t) => Number(t.channel_id) === chId);
  const isOpen = Boolean(live && (live.squelch_open || live.staging));
  bar.classList.toggle('squelch-open', isOpen);

  const badge = document.getElementById('channel-hold-badge');
  if (badge) {
    badge.className = `badge ${isOpen ? 'badge-green' : 'badge-amber'}`;
    badge.textContent = isOpen ? 'HOLD · AUDIO' : 'HOLD · SQUELCHED';
  }
  const lblEl = document.getElementById('channel-hold-label');
  if (lblEl) lblEl.textContent = (ch && ch.label) || h.label || `CH #${chId}`;
  const freqEl = document.getElementById('channel-hold-freq');
  const fHz = (ch && ch.freq_hz) || h.freq_hz;
  if (freqEl) freqEl.textContent = fHz ? fmtMHz(fHz) : '—';

  const tunerName = h.device_label || (ch && resolveTunerName ? resolveTunerName(ch, live) : state.lastTunerByCh.get(chId) || '');
  const parts = [];
  if (tunerName) parts.push(`Tuner: ${tunerName}`);
  if (live) {
    parts.push(`SNR ${Number(live.snr_db || 0).toFixed(1)} dB`);
    if (live.detected_ctcss_hz) parts.push(`PL ${Number(live.detected_ctcss_hz).toFixed(1)} Hz`);
  } else {
    parts.push('Locking tuner...');
  }
  if (h.dvMeta) parts.push(h.dvMeta);
  const metaEl = document.getElementById('channel-hold-meta');
  if (metaEl) metaEl.textContent = parts.join(' · ');
}

async function toggleChannelHold(chId) {
  const targetId = Number(chId);
  if (state.channelHold && state.channelHold.active && Number(state.channelHold.channel_id) === targetId) {
    await stopChannelHold();
    return;
  }
  // Unlock Web Audio playback inside user click gesture
  holdAudio.ensure();
  holdAudio.reset();
  try {
    const res = await api(`/api/channels/${targetId}/hold`, { method: 'POST' });
    if (res.hold) {
      state.channelHold = { ...res.hold, dvMeta: '' };
    }
    renderSignalBar();
    toast(`HOLD locked on ${(res.hold && res.hold.label) || `CH #${targetId}`} — listening with squelch`);
  } catch (err) {
    toast(err.message, true);
  }
}

async function stopChannelHold() {
  holdAudio.reset();
  state.channelHold = { active: false, channel_id: null, label: '', freq_hz: null, modulation: '', device_id: null, device_label: '', dvMeta: '' };
  renderSignalBar();
  try {
    await api('/api/channels/hold/stop', { method: 'POST' });
    toast('Released channel HOLD — normal scanning resumed');
  } catch (err) {
    toast(err.message, true);
  }
}

// ---- Live Discovery Web Audio Player ----
const discAudio = {
  ctx: null,
  gainNode: null,
  nextTime: 0,
  ensure() {
    if (!this.ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      this.ctx = new AC({ sampleRate: 16000 });
      this.gainNode = this.ctx.createGain();
      const volSlider = document.getElementById('disc-listen-vol');
      this.gainNode.gain.value = volSlider ? Number(volSlider.value) / 100 : 0.9;
      this.gainNode.connect(this.ctx.destination);
      this.nextTime = 0;
    }
    if (this.ctx.state === 'suspended') {
      this.ctx.resume().catch(() => { });
    }
    return this.ctx;
  },
  setVolume(v) {
    if (this.gainNode) this.gainNode.gain.value = Math.max(0, Math.min(2.0, Number(v)));
  },
  reset() {
    this.nextTime = 0;
  },
  enqueuePcm16Base64(b64, sampleRate = 16000) {
    const canPlay = state.discoveryListen.active || (state.discoveryBrowse.active && state.discoveryBrowse.audio_enabled);
    if (!canPlay || !b64) return;
    const ctx = this.ensure();
    if (!ctx) return;
    try {
      const bin = atob(b64);
      const nSamples = Math.floor(bin.length / 2);
      if (nSamples <= 0) return;
      const buf = ctx.createBuffer(1, nSamples, sampleRate);
      const ch = buf.getChannelData(0);
      for (let i = 0; i < nSamples; i++) {
        let s = bin.charCodeAt(i * 2) | (bin.charCodeAt(i * 2 + 1) << 8);
        if (s >= 0x8000) s -= 0x10000;
        ch[i] = s / 32768.0;
      }
      const src = ctx.createBufferSource();
      src.buffer = buf;
      src.connect(this.gainNode);
      const now = ctx.currentTime;
      if (this.nextTime < now + 0.02 || this.nextTime > now + 0.55) {
        this.nextTime = now + 0.12;
      }
      src.start(this.nextTime);
      this.nextTime += buf.duration;
    } catch {
      // ignore malformed chunk
    }
  },
};

const BROWSE_DIGIT_STEPS = [
  { step: 1000000000, sepAfter: false },
  { step: 100000000, sepAfter: false },
  { step: 10000000, sepAfter: false },
  { step: 1000000, sepAfter: true },
  { step: 100000, sepAfter: false },
  { step: 10000, sepAfter: false },
  { step: 1000, sepAfter: false },
];

function stepBrowseCenterHz(deltaHz) {
  const db = state.discoveryBrowse;
  const curCenter = db.active && db.center_hz ? Number(db.center_hz) : getDefaultBrowseCenterHz();
  const nextCenter = Math.max(1000000, Math.min(6000000000, Math.round(curCenter + deltaHz)));
  const curVfo = db.active && db.vfo_hz ? Number(db.vfo_hz) : curCenter;
  const nextVfo = Math.max(1000000, Math.min(6000000000, Math.round(curVfo + deltaHz)));
  const inp = document.getElementById('browse-center-mhz');
  if (inp) inp.value = (nextCenter / 1e6).toFixed(4);
  renderBrowseDigitTuner(nextCenter);
  if (db.active) {
    updateDiscoveryBrowse({ center_hz: nextCenter, vfo_hz: nextVfo });
  } else {
    enterDiscoveryBrowse({ center_hz: nextCenter, vfo_hz: nextCenter, audio_enabled: false });
  }
}

function renderBrowseDigitTuner(hz) {
  const el = document.getElementById('browse-digit-tuner');
  if (!el) return;
  const valHz = Math.max(1000000, Math.round(Number(hz || getDefaultBrowseCenterHz())));
  const khzStr = String(Math.round(valHz / 1000)).padStart(7, '0'); // G M M M . k k k
  let leading = true;
  if (!el.dataset.bound) {
    el.innerHTML = BROWSE_DIGIT_STEPS.map((d, idx) =>
      `<span class="browse-digit" data-idx="${idx}" data-step="${d.step}">0</span>${d.sepAfter ? '<span class="browse-digit-sep">.</span>' : ''}`
    ).join('') + '<span class="browse-digit-unit">MHz</span>';
    el.querySelectorAll('.browse-digit').forEach((sp) => {
      const step = Number(sp.dataset.step);
      sp.addEventListener('wheel', (e) => {
        e.preventDefault();
        stepBrowseCenterHz(e.deltaY < 0 ? step : -step);
      }, { passive: false });
      sp.addEventListener('click', (e) => {
        const r = sp.getBoundingClientRect();
        const isTop = (e.clientY - r.top) < r.height / 2;
        stepBrowseCenterHz(isTop ? step : -step);
      });
    });
    el.dataset.bound = '1';
  }
  const spans = el.querySelectorAll('.browse-digit');
  for (let i = 0; i < spans.length; i++) {
    const ch = khzStr[i] || '0';
    if (ch !== '0' || i >= 3) leading = false;
    spans[i].textContent = ch;
    spans[i].classList.toggle('dim', leading);
  }
}

function syncDiscModeUI() {
  const isBrowse = state.discUiMode === 'browse';
  document.querySelectorAll('#disc-mode-toggle .seg-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.mode === state.discUiMode);
  });
  document.getElementById('disc-sweep-panel')?.classList.toggle('hidden', isBrowse);
  document.getElementById('disc-browse-panel')?.classList.toggle('hidden', !isBrowse);
  document.getElementById('disc-signals-card')?.classList.toggle('hidden', isBrowse);

  const titleEl = document.getElementById('disc-card-title');
  const specTitleEl = document.getElementById('disc-spec-title');
  const descEl = document.getElementById('disc-card-desc');
  const startBtn = document.getElementById('btn-disc-start');
  const stopBtn = document.getElementById('btn-disc-stop');
  const hintEl = document.querySelector('#tab-discovery .spectrum-hint');

  if (titleEl) titleEl.textContent = isBrowse ? 'Live Spectrum Browser' : 'Wideband Signal Discovery';
  if (specTitleEl) specTitleEl.textContent = isBrowse ? 'Live Spectrum FFT, Histogram & Waterfall' : 'Live Sweep FFT, Histogram & Waterfall';
  if (descEl) {
    descEl.textContent = isBrowse
      ? 'View the SDR’s full live usable bandwidth in real time without sweeping. Drag or use digits/arrows to pan center frequency, scroll to zoom, and click any signal to tune VFO audio.'
      : 'Assign an SDR to sweep a band, detect unknown transmissions above noise floor, and promote hits directly to Channel Manager.';
  }
  if (startBtn) startBtn.textContent = isBrowse ? 'Start Browse' : 'Start Sweep';
  if (stopBtn) stopBtn.textContent = isBrowse ? 'Stop Browse' : 'Stop Sweep';
  if (hintEl) {
    hintEl.textContent = isBrowse
      ? 'Drag to pan center · ←/→ arrows pan · Scroll to zoom · Shift+Scroll steps VFO · Click any signal to listen'
      : 'Scroll to zoom · Drag to pan · Click any peak to Listen live';
  }

  const db = state.discoveryBrowse || {};
  const centerInp = document.getElementById('browse-center-mhz');
  if (centerInp && document.activeElement !== centerInp) {
    if (db.center_hz) {
      centerInp.value = (Number(db.center_hz) / 1e6).toFixed(4);
    } else if (!centerInp.value) {
      const s = Number(state.settings.discovery_start_hz || 450000000);
      const e = Number(state.settings.discovery_end_hz || 470000000);
      centerInp.value = (((s + e) / 2) / 1e6).toFixed(4);
    }
  }
  renderBrowseDigitTuner(db.center_hz || getDefaultBrowseCenterHz());
  const infoEl = document.getElementById('browse-span-info');
  if (infoEl) {
    if (db.active && db.start_hz && db.end_hz) {
      const spanMHz = ((Number(db.end_hz) - Number(db.start_hz)) / 1e6).toFixed(2);
      infoEl.textContent = `Live Span: ${(Number(db.start_hz) / 1e6).toFixed(3)} – ${(Number(db.end_hz) / 1e6).toFixed(3)} MHz (${spanMHz} MHz)`;
    } else {
      infoEl.textContent = 'Live Span: Ready — click Start Browse or a Quick Band Jump';
    }
  }
}

function getDefaultBrowseCenterHz() {
  const inp = document.getElementById('browse-center-mhz');
  const inpVal = inp ? Number(inp.value) : NaN;
  if (Number.isFinite(inpVal) && inpVal >= 1) return Math.round(inpVal * 1e6);
  if (state.discoveryBrowse.center_hz) return Number(state.discoveryBrowse.center_hz);
  if (state.discoveryListen.active && state.discoveryListen.freq_hz) return Number(state.discoveryListen.freq_hz);
  const s = Number(state.settings.discovery_start_hz || 450000000);
  const e = Number(state.settings.discovery_end_hz || 470000000);
  return Math.round((s + e) / 2);
}

async function enterDiscoveryBrowse(opts = {}) {
  const devId = document.getElementById('disc-device-select')?.value || '';
  const centerHz = opts.center_hz != null ? Math.round(Number(opts.center_hz)) : getDefaultBrowseCenterHz();
  const vfoHz = opts.vfo_hz != null ? Math.round(Number(opts.vfo_hz)) : centerHz;
  const mod = opts.modulation || document.getElementById('disc-listen-mod')?.value || 'auto';
  const enterBwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
  const bw = opts.bandwidth_hz || enterBwMap[mod] || 12500;
  const audioEnabled = opts.audio_enabled !== undefined ? Boolean(opts.audio_enabled) : false;

  if (audioEnabled) {
    discAudio.ensure();
    discAudio.reset();
  }
  state.discUiMode = 'browse';
  syncDiscModeUI();
  try {
    const res = await api('/api/discovery/browse', {
      method: 'POST',
      body: JSON.stringify({
        device_id: devId ? Number(devId) : undefined,
        center_hz: centerHz,
        vfo_hz: vfoHz,
        modulation: mod,
        bandwidth_hz: bw,
        audio_enabled: audioEnabled,
      }),
    });
    if (res.browse) {
      state.discoveryBrowse = { ...state.discoveryBrowse, ...res.browse };
    }
    const decWrap = document.getElementById('disc-listen-decode-wrap');
    if (decWrap) {
      decWrap.classList.add('hidden');
      document.getElementById('disc-listen-decode-text').textContent = '';
    }
    syncDiscModeUI();
    renderDiscoveryListenBar();
    await loadDevices();
  } catch (err) {
    toast(err.message, true);
  }
}

async function updateDiscoveryBrowse(patch = {}) {
  if (!state.discoveryBrowse.active) {
    return enterDiscoveryBrowse(patch);
  }
  const db = state.discoveryBrowse;
  const nextCenter = patch.center_hz != null ? Math.round(Number(patch.center_hz)) : Number(db.center_hz);
  const nextVfo = patch.vfo_hz != null ? Math.round(Number(patch.vfo_hz)) : Number(db.vfo_hz || nextCenter);
  const nextMod = patch.modulation != null ? String(patch.modulation) : (db.modulation || 'auto');
  const updBwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
  const defaultBw = updBwMap[nextMod] || 12500;
  const nextBw = patch.bandwidth_hz != null ? Number(patch.bandwidth_hz) : (patch.modulation ? defaultBw : Number(db.bandwidth_hz || defaultBw));
  const nextAudio = patch.audio_enabled !== undefined ? Boolean(patch.audio_enabled) : Boolean(db.audio_enabled);

  if (nextAudio) {
    discAudio.ensure();
    if (nextVfo !== db.vfo_hz || !db.audio_enabled || nextMod !== db.modulation) {
      discAudio.reset();
    }
  } else {
    discAudio.reset();
  }
  try {
    const res = await api('/api/discovery/browse', {
      method: 'POST',
      body: JSON.stringify({
        device_id: db.device_id || undefined,
        center_hz: nextCenter,
        vfo_hz: nextVfo,
        modulation: nextMod,
        bandwidth_hz: nextBw,
        audio_enabled: nextAudio,
      }),
    });
    if (res.browse) {
      state.discoveryBrowse = { ...state.discoveryBrowse, ...res.browse };
    }
    if (nextVfo !== db.vfo_hz) {
      const decWrap = document.getElementById('disc-listen-decode-wrap');
      if (decWrap) {
        decWrap.classList.add('hidden');
        document.getElementById('disc-listen-decode-text').textContent = '';
      }
      const metaEl = document.getElementById('disc-listen-meta');
      if (metaEl && nextAudio) metaEl.textContent = 'Tuning VFO...';
    }
    syncDiscModeUI();
    renderDiscoveryListenBar();
  } catch (err) {
    toast(err.message, true);
  }
}

async function exitDiscoveryBrowse(switchToSweepUi = true) {
  try {
    await api('/api/discovery/browse/stop', { method: 'POST' });
  } catch {
    // ignore
  }
  state.discoveryBrowse = {
    ...state.discoveryBrowse,
    active: false,
    vfo_hz: null,
    audio_enabled: false,
    detected_mode: null,
    detected_detail: null,
    detected_ctcss_hz: null,
    detected_confidence: null,
  };
  discAudio.reset();
  if (switchToSweepUi) {
    state.discUiMode = 'sweep';
  }
  syncDiscModeUI();
  renderDiscoveryListenBar();
}

function panDiscoveryBrowse(fractionOfSpan) {
  const db = state.discoveryBrowse;
  const spanHz = Number(db.usable_bw_hz || (state.discovery.end_hz && state.discovery.start_hz ? state.discovery.end_hz - state.discovery.start_hz : 1600000));
  const curCenter = db.active && db.center_hz ? Number(db.center_hz) : getDefaultBrowseCenterHz();
  const deltaHz = Math.round((spanHz * fractionOfSpan) / 1000) * 1000;
  const nextCenter = Math.max(1000000, curCenter + deltaHz);
  const nextVfo = db.active && db.vfo_hz ? Math.max(1000000, Number(db.vfo_hz) + deltaHz) : nextCenter;
  if (db.active) {
    updateDiscoveryBrowse({ center_hz: nextCenter, vfo_hz: nextVfo });
  } else {
    const inp = document.getElementById('browse-center-mhz');
    if (inp) inp.value = (nextCenter / 1e6).toFixed(4);
    enterDiscoveryBrowse({ center_hz: nextCenter, vfo_hz: nextCenter, audio_enabled: false });
  }
}

function renderDiscoverySitePanel(siteInfo) {
  const wrap = document.getElementById('disc-site-info-wrap');
  if (!wrap) return;
  if (!siteInfo || typeof siteInfo !== 'object') {
    wrap.classList.add('hidden');
    wrap.innerHTML = '';
    return;
  }

  const kvItems = [];
  if (siteInfo.wacn) kvItems.push(['WACN', siteInfo.wacn]);
  if (siteInfo.sys_id) kvItems.push(['Sys ID', siteInfo.sys_id]);
  if (siteInfo.net_id != null) kvItems.push(['Net ID', String(siteInfo.net_id)]);
  if (siteInfo.rfss != null) kvItems.push(['RFSS', String(siteInfo.rfss)]);
  if (siteInfo.site_id != null) kvItems.push(['Site', String(siteInfo.site_id)]);
  if (siteInfo.area != null) kvItems.push(['Area', String(siteInfo.area)]);
  if (siteInfo.nac) kvItems.push(['NAC', siteInfo.nac]);
  if (siteInfo.cc != null) kvItems.push(['Color Code', String(siteInfo.cc)]);
  if (siteInfo.ran != null) kvItems.push(['RAN', String(siteInfo.ran)]);
  if (siteInfo.rest_lsn != null) kvItems.push(['Rest LSN', String(siteInfo.rest_lsn)]);
  if (siteInfo.callsign) kvItems.push(['Station ID', siteInfo.callsign]);
  if (siteInfo.category) kvItems.push(['Category', siteInfo.category]);
  if (Array.isArray(siteInfo.slots) && siteInfo.slots.length) kvItems.push(['Slots', siteInfo.slots.map((x) => `S${x}`).join('/')]);
  if (Array.isArray(siteInfo.talkgroups) && siteInfo.talkgroups.length) kvItems.push(['Active TGs', siteInfo.talkgroups.slice(0, 6).join(', ')]);
  if (Array.isArray(siteInfo.sources) && siteInfo.sources.length) kvItems.push(['Radio IDs', siteInfo.sources.slice(0, 5).join(', ')]);

  const freqs = Array.isArray(siteInfo.frequencies) ? siteInfo.frequencies : [];
  const neighbors = Array.isArray(siteInfo.neighbors) ? siteInfo.neighbors : [];
  if (!kvItems.length && !freqs.length && !neighbors.length && !siteInfo.is_control_channel) {
    wrap.classList.add('hidden');
    wrap.innerHTML = '';
    return;
  }

  const ccBadge = siteInfo.is_control_channel
    ? '<span class="badge badge-blue">CONTROL CHANNEL</span>'
    : '<span class="badge badge-muted">DIGITAL SITE</span>';
  const sysBadge = `<strong class="mono small">${esc(siteInfo.system_type || siteInfo.protocol || 'Digital')}</strong>`;
  const rasBadge = siteInfo.ras ? '<span class="badge badge-amber" title="Restricted Access to System">RAS</span>' : '';
  const encBadge = siteInfo.encrypted ? '<span class="badge badge-red">ENCRYPTED</span>' : '';

  const kvHtml = kvItems.length
    ? `<div class="site-kv-grid">${kvItems.map(([k, v]) => `<span class="site-kv"><span class="site-kv-k">${esc(k)}</span><span class="site-kv-v">${esc(v)}</span></span>`).join('')}</div>`
    : '';
  const freqHtml = freqs.length
    ? `<div class="site-subrow"><span class="muted">Channels / Freqs:</span>${freqs.map((f) => `<button type="button" class="site-freq-chip" data-mhz="${esc(f)}" title="Click to tune to ${esc(f)} MHz">${esc(f)} MHz</button>`).join('')}</div>`
    : '';
  const nbHtml = neighbors.length
    ? `<div class="site-subrow"><span class="muted">Neighbors:</span><span class="mono">${neighbors.map((n) => esc(n)).join(' · ')}</span></div>`
    : '';

  wrap.innerHTML = `<div class="disc-site-hdr">${ccBadge}${sysBadge}${rasBadge}${encBadge}</div>${kvHtml}${freqHtml}${nbHtml}`;
  wrap.classList.remove('hidden');

  wrap.querySelectorAll('.site-freq-chip').forEach((btn) => {
    btn.addEventListener('click', () => {
      const mhz = Number(btn.dataset.mhz);
      if (!Number.isFinite(mhz) || mhz < 1) return;
      const hz = Math.round(mhz * 1e6);
      if (state.discoveryBrowse.active) {
        const bStart = Number(state.discoveryBrowse.start_hz || 0);
        const bEnd = Number(state.discoveryBrowse.end_hz || 0);
        const inSpan = bStart > 0 && hz >= bStart + 25000 && hz <= bEnd - 25000;
        discAudio.ensure();
        discAudio.reset();
        updateDiscoveryBrowse(inSpan ? { vfo_hz: hz, audio_enabled: true } : { center_hz: hz, vfo_hz: hz, audio_enabled: true });
      } else {
        const mod = document.getElementById('disc-listen-mod')?.value || 'auto';
        startDiscoveryListen(hz, mod, 12500);
      }
    });
  });
}

function renderDiscoveryListenBar() {
  const bar = document.getElementById('disc-listen-bar');
  if (!bar) return;
  const db = state.discoveryBrowse || {};
  const dl = state.discoveryListen || {};
  const isBrowse = Boolean(db.active && db.center_hz);
  const isListen = !isBrowse && Boolean(dl.active && dl.freq_hz);
  const active = isBrowse || isListen;

  bar.classList.toggle('hidden', !active);
  const detBadge = document.getElementById('disc-listen-detected');
  const muteBtn = document.getElementById('btn-disc-browse-mute');
  const ignoreBtn = document.getElementById('btn-disc-listen-ignore');
  const stopBtn = document.getElementById('btn-disc-listen-stop');
  const stateBadge = document.getElementById('disc-listen-state');
  const metaEl = document.getElementById('disc-listen-meta');

  if (!active) {
    if (detBadge) detBadge.classList.add('hidden');
    if (muteBtn) muteBtn.classList.add('hidden');
    renderDiscoverySitePanel(null);
    discAudio.reset();
    drawDiscoverySpectrum();
    return;
  }

  const src = isBrowse ? db : dl;
  const freqHz = isBrowse ? (db.vfo_hz || db.center_hz) : dl.freq_hz;
  document.getElementById('disc-listen-freq').textContent = fmtMHz(freqHz);

  if (isBrowse) {
    const audioOn = Boolean(db.audio_enabled);
    if (stateBadge) {
      stateBadge.className = audioOn ? 'badge badge-green' : 'badge badge-muted';
      stateBadge.textContent = audioOn ? 'AUDIO LIVE' : 'MUTED';
    }
    document.getElementById('disc-listen-dev').textContent =
      `Tuner: ${db.device_label || 'SDR'} · Live Spectrum Browse (${audioOn ? 'click any signal to switch VFO' : 'click any signal on the FFT to listen'})`;
    if (muteBtn) {
      muteBtn.classList.remove('hidden');
      muteBtn.textContent = audioOn ? 'Mute' : 'Unmute';
      muteBtn.className = audioOn ? 'btn btn-secondary btn-sm' : 'btn btn-success btn-sm';
    }
    if (ignoreBtn) ignoreBtn.classList.add('hidden');
    if (stopBtn) stopBtn.textContent = 'Exit Browse';
    if (!audioOn) {
      discAudio.reset();
      if (metaEl) metaEl.textContent = 'Muted — click any signal on FFT or Unmute';
    }
  } else {
    if (stateBadge) {
      stateBadge.className = 'badge badge-green';
      stateBadge.textContent = 'LIVE MONITOR';
    }
    document.getElementById('disc-listen-dev').textContent = dl.device_label
      ? `Tuner: ${dl.device_label} (wideband sweep paused while listening)`
      : 'Wideband sweep paused while listening';
    if (muteBtn) muteBtn.classList.add('hidden');
    if (ignoreBtn) ignoreBtn.classList.remove('hidden');
    if (stopBtn) stopBtn.textContent = 'Stop Listening';
  }

  const modSel = document.getElementById('disc-listen-mod');
  if (modSel && src.modulation && modSel.value !== src.modulation) {
    modSel.value = src.modulation;
  }
  if (detBadge) {
    const showDet = !isBrowse || Boolean(db.audio_enabled);
    if (showDet && src.detected_mode) {
      const m = String(src.detected_mode).toUpperCase();
      const detStr = src.detected_detail ? ` (${src.detected_detail})` : (src.detected_ctcss_hz ? ` · PL ${Number(src.detected_ctcss_hz).toFixed(1)} Hz` : '');
      const confStr = src.detected_confidence ? ` · ${src.detected_confidence}%` : '';
      detBadge.className = 'badge badge-blue';
      detBadge.textContent = `DETECTED: ${m}${detStr}${confStr}`;
      detBadge.classList.remove('hidden');
    } else if (showDet && src.modulation === 'auto') {
      detBadge.className = 'badge badge-amber';
      detBadge.textContent = src.detected_detail || 'AUTO-DETECTING...';
      detBadge.classList.remove('hidden');
    } else {
      detBadge.classList.add('hidden');
    }
  }
  renderDiscoverySitePanel((!isBrowse || db.audio_enabled) ? (src.site_info || null) : null);
  drawDiscoverySpectrum();
}

async function startDiscoveryListen(freqHz, modulation, bandwidthHz = 12500) {
  discAudio.ensure();
  discAudio.reset();
  const mod = modulation || document.getElementById('disc-mod')?.value || 'nfm';
  const devId = document.getElementById('disc-device-select')?.value || '';
  try {
    const res = await api('/api/discovery/listen', {
      method: 'POST',
      body: JSON.stringify({
        freq_hz: Number(freqHz),
        modulation: mod,
        bandwidth_hz: Number(bandwidthHz || 12500),
        device_id: devId ? Number(devId) : undefined,
      }),
    });
    state.discoveryListen = res.listen || { active: true, freq_hz: Number(freqHz), modulation: mod, bandwidth_hz: Number(bandwidthHz || 12500) };
    document.getElementById('disc-listen-meta').textContent = 'Tuning SDR...';
    const decWrap = document.getElementById('disc-listen-decode-wrap');
    if (decWrap) {
      decWrap.classList.add('hidden');
      document.getElementById('disc-listen-decode-text').textContent = '';
    }
    renderDiscoveryListenBar();
    renderDiscoveredSignals();
  } catch (err) {
    toast(err.message, true);
  }
}

async function stopDiscoveryListen() {
  try {
    await api('/api/discovery/listen/stop', { method: 'POST' });
  } catch {
    // ignore
  }
  state.discoveryListen = { active: false, freq_hz: null, modulation: state.discoveryListen.modulation || 'nfm', bandwidth_hz: 12500, device_id: null, device_label: '' };
  discAudio.reset();
  renderDiscoveryListenBar();
  renderDiscoveredSignals();
}

function getFilteredSortedDiscoveredSignals() {
  const showIgnored = Boolean(document.getElementById('disc-show-ignored')?.checked);
  const showRfi = Boolean(document.getElementById('disc-show-rfi')?.checked);
  const sortKey = document.getElementById('disc-sort')?.value || 'last_seen';
  const filtered = (state.discoveredSignals || []).filter((s) => {
    if (!showIgnored && s.status === 'ignored') return false;
    if (!showRfi && s.status === 'rfi') return false;
    return true;
  });
  filtered.sort((a, b) => {
    if (sortKey === 'hits') {
      const dh = Number(b.hit_count || 0) - Number(a.hit_count || 0);
      return dh !== 0 ? dh : Number(b.peak_snr_db || 0) - Number(a.peak_snr_db || 0);
    }
    if (sortKey === 'snr') {
      const ds = Number(b.peak_snr_db || 0) - Number(a.peak_snr_db || 0);
      return ds !== 0 ? ds : Number(b.hit_count || 0) - Number(a.hit_count || 0);
    }
    if (sortKey === 'freq') {
      return Number(a.freq_hz || 0) - Number(b.freq_hz || 0);
    }
    return String(b.last_seen_at || '').localeCompare(String(a.last_seen_at || ''));
  });
  return filtered;
}

function renderDiscoveredSignals() {
  const tbody = document.getElementById('disc-tbody');
  const allSigs = state.discoveredSignals || [];
  const visible = getFilteredSortedDiscoveredSignals();
  const hiddenCount = allSigs.filter((s) => s.status === 'ignored').length;
  const rfiCount = allSigs.filter((s) => s.status === 'rfi').length;
  document.getElementById('disc-count').textContent = String(visible.length);
  const hidEl = document.getElementById('disc-hidden-count');
  if (hidEl) hidEl.textContent = String(hiddenCount || state.discoveredHiddenCount || 0);
  const rfiEl = document.getElementById('disc-rfi-count');
  if (rfiEl) rfiEl.textContent = String(rfiCount || state.discoveredRfiCount || 0);

  if (!visible.length) {
    tbody.innerHTML = '<tr><td colspan="7" class="empty-state">No discovered signals match your current filter. Start a Discovery sweep above.</td></tr>';
    return;
  }

  const badgeFor = (s) => {
    const si = s.site_info || null;
    const det = s.detected_mode
      ? ` <span class="badge badge-blue" title="${esc(s.detected_detail || '')}">${esc(String(s.detected_mode).toUpperCase())}${s.detected_ctcss_hz ? ` · PL ${Number(s.detected_ctcss_hz).toFixed(1)}` : (s.detected_detail && !String(s.detected_detail).toLowerCase().includes('analog') ? ` · ${esc(String(s.detected_detail).slice(0, 32))}` : '')}</span>`
      : '';
    let siteSub = '';
    if (si && si.summary) {
      const extras = [];
      if (Array.isArray(si.frequencies) && si.frequencies.length) extras.push(`Freqs: ${si.frequencies.join(', ')} MHz`);
      if (Array.isArray(si.neighbors) && si.neighbors.length) extras.push(`Neighbors: ${si.neighbors.join(', ')}`);
      const ccTag = si.is_control_channel ? 'CC · ' : '';
      siteSub = `<div class="disc-site-subline" title="${esc(extras.join(' | ') || si.summary)}">${ccTag}${esc(si.summary)}</div>`;
    }
    if (s.status === 'rfi') {
      const rfiTip = s.detected_detail ? ` · ${esc(String(s.detected_detail).slice(0, 24))}` : '';
      return `<span class="badge badge-red" title="Rejected by Modulation Gatekeeper">RFI / Birdie${rfiTip}</span>`;
    }
    if (s.status === 'ignored') return `<span class="badge badge-muted">Hidden</span>${det}${siteSub}`;
    if (s.known_channel_label) return `<span class="badge badge-blue">Known: ${esc(s.known_channel_label)}</span>${siteSub}`;
    return `<span class="badge badge-amber">New</span>${det}${siteSub}`;
  };

  const listenFreq = state.discoveryListen && state.discoveryListen.active ? Number(state.discoveryListen.freq_hz) : null;

  tbody.innerHTML = visible
    .map((s) => {
      const isListening = listenFreq !== null && Math.abs(listenFreq - Number(s.freq_hz)) <= 2000;
      const rowCls = [
        (s.status === 'ignored' || s.status === 'rfi') ? 'disc-row-ignored' : '',
        isListening ? 'disc-row-listening' : '',
      ].filter(Boolean).join(' ');
      return `
    <tr data-sig-id="${s.id}" class="${rowCls}">
      <td class="mono"><strong>${fmtMHz(s.freq_hz)}</strong></td>
      <td>${badgeFor(s)}</td>
      <td class="mono">${s.hit_count}</td>
      <td class="mono">
        <span class="badge ${s.peak_snr_db >= 18 ? 'badge-green' : 'badge-amber'}">${Number(s.peak_snr_db).toFixed(1)} dB</span>
        <span class="muted small"> / ${Number(s.last_snr_db).toFixed(1)}</span>
      </td>
      <td class="mono">${(Number(s.est_bandwidth_hz || 12500) / 1000).toFixed(1)} kHz</td>
      <td class="small mono">${esc(fmtTime(s.last_seen_at))}</td>
      <td style="white-space:nowrap">
        <button class="btn ${isListening ? 'btn-success' : 'btn-secondary'} btn-sm btn-disc-listen" title="Listen live without adding as a channel">${isListening ? 'Listening...' : 'Listen'}</button>
        ${!s.known_channel_id ? '<button class="btn btn-primary btn-sm btn-disc-promote">+ Add Channel</button>' : ''}
        <button class="btn btn-secondary btn-sm btn-disc-ignore">${s.status === 'ignored' ? 'Unignore' : (s.status === 'rfi' ? 'Keep' : 'Ignore')}</button>
        <button class="btn btn-danger btn-sm btn-disc-del">Delete</button>
      </td>
    </tr>`;
})
    .join('');

tbody.querySelectorAll('tr[data-sig-id]').forEach((row) => {
  const id = Number(row.dataset.sigId);
  const sig = state.discoveredSignals.find((x) => x.id === id);

  row.querySelector('.btn-disc-listen').addEventListener('click', async () => {
    const isListening =
      state.discoveryListen.active && Math.abs(Number(state.discoveryListen.freq_hz) - Number(sig.freq_hz)) <= 2000;
    if (isListening) {
      await stopDiscoveryListen();
    } else {
      const mod = document.getElementById('disc-listen-mod')?.value || document.getElementById('disc-mod')?.value || 'nfm';
      await startDiscoveryListen(sig.freq_hz, mod, sig.est_bandwidth_hz || 12500);
    }
  });

  const promoteBtn = row.querySelector('.btn-disc-promote');
  if (promoteBtn) {
    promoteBtn.addEventListener('click', async () => {
      const isActivelyListening =
        state.discoveryListen.active && Math.abs(Number(state.discoveryListen.freq_hz) - Number(sig.freq_hz)) <= 2000;
      const detectedMod =
        (isActivelyListening && state.discoveryListen.detected_mode) ||
        sig.detected_mode ||
        (isActivelyListening && state.discoveryListen.modulation !== 'auto' ? state.discoveryListen.modulation : null) ||
        document.getElementById('disc-mod').value ||
        'nfm';
      const detectedPl = (isActivelyListening && state.discoveryListen.detected_ctcss_hz) || sig.detected_ctcss_hz || null;
      const bwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, dmr: 12500, p25: 12500, ysf: 12500, digital: 12500, nxdn48: 6250, nxdn96: 12500, nxdn: 6250, dstar: 12500, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
      const bwHz = bwMap[detectedMod] || sig.est_bandwidth_hz || 12500;
      const plHint = detectedPl ? ` · PL ${Number(detectedPl).toFixed(1)} Hz` : '';
      const defaultLabel = `Disc_${(sig.freq_hz / 1e6).toFixed(4)}`;
      const label = prompt(`Channel label for ${fmtMHz(sig.freq_hz)} [${detectedMod.toUpperCase()}${plHint}]:`, defaultLabel);
      if (label === null) return;
      try {
        await api(`/api/discovery/signals/${id}/promote`, {
          method: 'POST',
          body: JSON.stringify({
            label: label.trim() || defaultLabel,
            modulation: detectedMod,
            bandwidth_hz: bwHz,
            ctcss_hz: detectedPl,
          }),
        });
        toast(`Added ${fmtMHz(sig.freq_hz)} (${detectedMod.toUpperCase()}${plHint}) to Channel Manager`);
        await Promise.all([loadChannels(), loadDiscoveredSignals()]);
      } catch (err) {
        toast(err.message, true);
      }
    });
  }

  row.querySelector('.btn-disc-ignore').addEventListener('click', async () => {
    const nextStatus = (sig.status === 'ignored' || sig.status === 'rfi') ? 'new' : 'ignored';
    try {
      await api(`/api/discovery/signals/${id}`, {
        method: 'PATCH',
        body: JSON.stringify({ status: nextStatus }),
      });
      toast(nextStatus === 'ignored' ? `Hidden / ignored ${fmtMHz(sig.freq_hz)}` : `Restored ${fmtMHz(sig.freq_hz)}`);
      await loadDiscoveredSignals();
    } catch (err) {
      toast(err.message, true);
    }
  });

  row.querySelector('.btn-disc-del').addEventListener('click', async () => {
    try {
      await api(`/api/discovery/signals/${id}`, { method: 'DELETE' });
      await loadDiscoveredSignals();
    } catch (err) {
      toast(err.message, true);
    }
  });
});
}

async function loadDiscoveredSignals() {
  // Always fetch full unfiltered discovery set; filtering & sorting run purely client-side
  const params = new URLSearchParams({ show_ignored: '1', show_rfi: '1', sort: 'last_seen', limit: '1000' });
  const data = await api(`/api/discovery/signals?${params.toString()}`);
  state.discoveredSignals = data.signals || [];
  state.discoveredHiddenCount = Number(data.hidden_count || 0);
  state.discoveredRfiCount = Number(data.rfi_count || 0);
  if (data.discovery && !discView.binsU8) {
    state.discovery = { ...(state.discovery || {}), ...data.discovery };
    pushDiscoverySpectrumFrame(data.discovery);
  }
  if (data.listen) {
    state.discoveryListen = data.listen;
  }
  if (data.browse) {
    state.discoveryBrowse = { ...state.discoveryBrowse, ...data.browse };
    if (data.browse.active) {
      state.discUiMode = 'browse';
    }
  }
  syncDiscModeUI();
  renderDiscoveryListenBar();
  renderDiscoveredSignals();
  drawDiscoverySpectrum();
}

// ---- Rendering & Helpers: Recording Scheduler (Local Time) ----
function fmtDurCompact(sec) {
  const s = Math.max(0, Math.round(Number(sec || 0)));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, '0')}m`;
  if (m > 0) return `${m}m ${String(r).padStart(2, '0')}s`;
  return `${r}s`;
}

function toLocalDateTimeInputValue(dateObj) {
  const d = dateObj instanceof Date ? dateObj : new Date(dateObj);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function setSchedQuickMinutes(mins) {
  const target = new Date(Date.now() + Number(mins) * 60000);
  document.getElementById('sched-start-local').value = toLocalDateTimeInputValue(target);
}

function resetScheduleForm() {
  document.getElementById('sched-form-title').textContent = 'Schedule Dedicated Recording';
  document.getElementById('btn-sched-cancel-edit').classList.add('hidden');
  document.getElementById('sched-id').value = '';
  document.getElementById('sched-name').value = '';
  document.getElementById('sched-duration-min').value = '30';
  document.getElementById('sched-dead-air').value = '60';
  document.getElementById('sched-recurrence').value = 'once';
  document.getElementById('sched-transcribe').checked = true;
  document.getElementById('sched-enabled').checked = true;
  setSchedQuickMinutes(5);
}

function renderSchedules() {
  const tbody = document.getElementById('sched-tbody');
  const countEl = document.getElementById('sched-count');
  const tabBadge = document.getElementById('tab-sched-badge');
  if (countEl) countEl.textContent = String(state.schedules.length);

  const anyActive = state.schedules.some((s) => s.status === 'active');
  if (tabBadge) tabBadge.classList.toggle('hidden', !anyActive);

  if (!state.schedules.length) {
    tbody.innerHTML = '<tr><td colspan="9" class="empty-state">No scheduled recordings yet. Create one above.</td></tr>';
    return;
  }

  const activeTelemBySched = new Map();
  for (const d of (state.telemetry && state.telemetry.devices) || []) {
    if (d.mode === 'scheduled' && d.schedule_id) {
      activeTelemBySched.set(Number(d.schedule_id), d);
    }
  }

  const badgeFor = (s) => {
    if (s.status === 'active') return '<span class="badge badge-green">Active · REC</span>';
    if (s.status === 'scheduled') return '<span class="badge badge-blue">Scheduled</span>';
    if (s.status === 'completed') return '<span class="badge badge-muted">Completed</span>';
    if (s.status === 'cancelled') return '<span class="badge badge-amber">Stopped</span>';
    return '<span class="badge badge-red">Error</span>';
  };

  const nowMs = Date.now();
  tbody.innerHTML = state.schedules
    .map((s) => {
      const liveDev = activeTelemBySched.get(Number(s.id));
      const startDate = new Date(s.start_at);
      const startLocal = Number.isNaN(startDate.getTime())
        ? s.start_at
        : startDate.toLocaleString(undefined, {
          month: 'short',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
        });

      let subTime = '';
      if (s.status === 'active' && liveDev) {
        const daTxt = liveDev.dead_air_sec > 0 ? ` · Dead air ${Math.round(liveDev.dead_air_elapsed_sec || 0)}/${Math.round(liveDev.dead_air_sec)}s` : '';
        subTime = `<div class="small mono" style="color:#4ade80">${fmtDurCompact(liveDev.remaining_sec)} remaining${daTxt}</div>`;
      } else if (s.status === 'scheduled' && s.enabled && startDate.getTime() > nowMs) {
        subTime = `<div class="small mono muted">Starts in ${fmtDurCompact((startDate.getTime() - nowMs) / 1000)}</div>`;
      }

      const lastFileHtml = s.last_filename
        ? `<div class="small mono muted" style="margin-top:3px"><a href="/recordings/${encodeURIComponent(s.last_filename)}" target="_blank" style="color:var(--accent)">${esc(s.last_filename)}</a></div>`
        : '';
      const errHtml = s.last_error ? `<div class="small" style="color:#f87171">${esc(s.last_error)}</div>` : '';

      return `
      <tr data-sched-id="${s.id}">
        <td><input type="checkbox" class="sched-toggle-en" ${s.enabled ? 'checked' : ''} /></td>
        <td>
          <strong>${esc(s.name || 'Scheduled Recording')}</strong>
          ${lastFileHtml}
          ${errHtml}
        </td>
        <td>${esc(s.device_label || `Device #${s.device_id}`)}</td>
        <td>
          <strong>${esc(s.channel_label || `Channel #${s.channel_id}`)}</strong>
          <div class="small mono muted">${fmtMHz(s.channel_freq_hz)}</div>
        </td>
        <td class="mono small">
          ${esc(startLocal)}
          ${subTime}
        </td>
        <td class="mono small">
          Max ${fmtDurCompact(s.duration_sec)}
          <div class="muted">Dead air: ${s.dead_air_sec > 0 ? `${s.dead_air_sec}s` : 'Off'}</div>
        </td>
        <td><span class="badge badge-muted">${esc(s.recurrence)}</span></td>
        <td>${badgeFor(s)}</td>
        <td style="white-space:nowrap">
          ${s.status === 'active' ? '<button class="btn btn-danger btn-sm btn-sched-stop">Stop Now</button>' : ''}
          <button class="btn btn-secondary btn-sm btn-sched-edit">Edit</button>
          <button class="btn btn-danger btn-sm btn-sched-del">Delete</button>
        </td>
      </tr>`;
    })
    .join('');

  tbody.querySelectorAll('tr[data-sched-id]').forEach((row) => {
    const id = Number(row.dataset.schedId);
    const sched = state.schedules.find((x) => x.id === id);

    row.querySelector('.sched-toggle-en').addEventListener('change', async (e) => {
      try {
        await api(`/api/schedules/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled: e.target.checked ? 1 : 0 }) });
        await loadSchedules();
      } catch (err) {
        toast(err.message, true);
      }
    });

    const stopBtn = row.querySelector('.btn-sched-stop');
    if (stopBtn) {
      stopBtn.addEventListener('click', async () => {
        try {
          await api(`/api/schedules/${id}/stop`, { method: 'POST' });
          toast('Stopping scheduled recording & releasing SDR back to normal operation...');
        } catch (err) {
          toast(err.message, true);
        }
      });
    }

    row.querySelector('.btn-sched-edit').addEventListener('click', () => {
      document.getElementById('sched-form-title').textContent = `Edit Schedule: ${sched.name}`;
      document.getElementById('btn-sched-cancel-edit').classList.remove('hidden');
      document.getElementById('sched-id').value = sched.id;
      document.getElementById('sched-name').value = sched.name || '';
      document.getElementById('sched-device').value = String(sched.device_id);
      document.getElementById('sched-channel').value = String(sched.channel_id);
      document.getElementById('sched-start-local').value = toLocalDateTimeInputValue(sched.start_at);
      document.getElementById('sched-duration-min').value = String(Number((sched.duration_sec / 60).toFixed(2)));
      document.getElementById('sched-dead-air').value = String(sched.dead_air_sec || 0);
      document.getElementById('sched-recurrence').value = sched.recurrence || 'once';
      document.getElementById('sched-transcribe').checked = Boolean(sched.transcribe);
      document.getElementById('sched-enabled').checked = Boolean(sched.enabled);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });

    row.querySelector('.btn-sched-del').addEventListener('click', async () => {
      if (!confirm(`Delete schedule "${sched.name}"?`)) return;
      try {
        await api(`/api/schedules/${id}`, { method: 'DELETE' });
        toast('Deleted schedule');
        await loadSchedules();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });
}

async function loadSchedules() {
  const data = await api('/api/schedules');
  state.schedules = data.schedules || [];
  renderSchedules();
}

// ---- Data Loaders ----
async function loadDevices() {
  const data = await api('/api/devices');
  state.devices = data.devices || [];
  renderTunerDeck();
  renderHeader();
}

async function loadChannels() {
  const data = await api('/api/channels');
  state.channels = data.channels || [];
  renderChannels();
  renderSignalBar();
  renderHeader();
}

async function loadTranscriptions() {
  // Always fetch unfiltered recent feed; channel/status/search filtering & sorting run purely client-side
  const data = await api('/api/transcriptions?limit=500');
  state.transcriptions = data.items || [];
  renderTranscriptions();
  renderHeader();
}

async function loadSettings() {
  const data = await api('/api/settings');
  state.settings = data.settings || {};
  state.models = data.models || [];
  renderSettings();
  renderHeader();
}

// ---- Form & Control Events ----
document.getElementById('ch-sq-open').addEventListener('input', (e) => {
  document.getElementById('ch-sq-open-val').textContent = Number(e.target.value).toFixed(1);
});
document.getElementById('ch-sq-close').addEventListener('input', (e) => {
  document.getElementById('ch-sq-close-val').textContent = Number(e.target.value).toFixed(1);
});
document.getElementById('ch-mod').addEventListener('change', (e) => {
  updateChannelInvertVisibility();
  // Auto-suggest appropriate default bandwidth & NXDN squelch floor when adding a new channel
  if (document.getElementById('ch-id').value) return;
  const modVal = e.target.value;
  const defaults = {
    nfm: 12500, fm: 25000, wfm: 200000, am: 10000, usb: 3000, lsb: 3000, cw: 2000,
    pocsag: 12500, aprs: 12500, eas: 25000,
    dmr: 12500, p25: 12500, nxdn48: 6250, nxdn96: 12500, ysf: 12500, dstar: 12500, digital: 12500,
    lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000,
    ism: 250000,
  };
  const bw = defaults[modVal];
  if (bw) document.getElementById('ch-bw').value = String(bw);
  if (modVal === 'nxdn48' || modVal === 'nxdn96') {
    if (Number(document.getElementById('ch-sq-open').value) < 16.0) {
      document.getElementById('ch-sq-open').value = '16.0';
      document.getElementById('ch-sq-open-val').textContent = '16.0';
    }
    if (Number(document.getElementById('ch-sq-close').value) < 10.0) {
      document.getElementById('ch-sq-close').value = '10.0';
      document.getElementById('ch-sq-close-val').textContent = '10.0';
    }
  }
});

function resetChannelForm() {
  document.getElementById('ch-form-title').textContent = 'Add Channel';
  document.getElementById('btn-ch-cancel').classList.add('hidden');
  document.getElementById('ch-id').value = '';
  document.getElementById('channel-form').reset();
  document.getElementById('ch-bw').value = '12500';
  document.getElementById('ch-ctcss').value = '';
  document.getElementById('ch-sq-open').value = '10.0';
  document.getElementById('ch-sq-open-val').textContent = '10.0';
  document.getElementById('ch-sq-close').value = '6.0';
  document.getElementById('ch-sq-close-val').textContent = '6.0';
  document.getElementById('ch-hang').value = '1200';
  document.getElementById('ch-cw').checked = true;
  document.getElementById('ch-invert-polarity').checked = false;
  updateChannelInvertVisibility();
  document.getElementById('ch-enabled').checked = true;
  document.getElementById('ch-group').value = '';
  document.getElementById('ch-whisper-prompt').value = '';
}

document.getElementById('btn-ch-cancel').addEventListener('click', resetChannelForm);

// ---- Channel Manager CSV Export & Import ----
document.getElementById('btn-ch-export-csv').addEventListener('click', () => {
  window.location.href = '/api/channels/export';
});

const importChModal = document.getElementById('import-ch-modal');
function openImportChModal() {
  document.getElementById('import-ch-form').reset();
  document.getElementById('import-ch-mode').value = 'ignore';
  document.getElementById('import-ch-text').value = '';
  importChModal.classList.remove('hidden');
}
function closeImportChModal() {
  importChModal.classList.add('hidden');
}
document.getElementById('btn-ch-import-csv').addEventListener('click', openImportChModal);
document.getElementById('btn-import-ch-close').addEventListener('click', closeImportChModal);
document.getElementById('btn-import-ch-cancel').addEventListener('click', closeImportChModal);
importChModal.addEventListener('click', (e) => {
  if (e.target === importChModal) closeImportChModal();
});

document.getElementById('import-ch-file').addEventListener('change', async (e) => {
  const file = e.target.files && e.target.files[0];
  if (!file) return;
  try {
    const text = await file.text();
    document.getElementById('import-ch-text').value = text;
  } catch (err) {
    toast(`Failed reading file: ${err.message}`, true);
  }
});

document.getElementById('import-ch-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const csv = document.getElementById('import-ch-text').value.trim();
  const mode = document.getElementById('import-ch-mode').value;
  if (!csv) {
    toast('Choose a CSV file or paste CSV data first', true);
    return;
  }
  try {
    const res = await api('/api/channels/import', {
      method: 'POST',
      body: JSON.stringify({ csv, mode }),
    });
    const parts = [];
    if (res.created) parts.push(`${res.created} added`);
    if (res.updated) parts.push(`${res.updated} updated`);
    if (res.skipped) parts.push(`${res.skipped} ignored`);
    if (res.errors && res.errors.length) parts.push(`${res.errors.length} error(s)`);
    toast(`CSV import complete: ${parts.join(', ') || 'no changes'}`);
    closeImportChModal();
    await loadChannels();
  } catch (err) {
    toast(err.message, true);
  }
});

// ---- Channel Search, Group Filter & Column Sorting ----
document.getElementById('ch-search').addEventListener('input', (e) => {
  state.chSearch = e.target.value;
  renderChannels();
});
document.getElementById('ch-filter-group').addEventListener('change', (e) => {
  state.chFilterGroup = e.target.value;
  renderChannels();
});
document.querySelectorAll('#ch-thead-row th.sortable').forEach((th) => {
  th.addEventListener('click', () => {
    const key = th.dataset.sort;
    if (state.chSortKey === key) {
      state.chSortDir = state.chSortDir === 'asc' ? 'desc' : 'asc';
    } else {
      state.chSortKey = key;
      state.chSortDir = 'asc';
    }
    renderChannels();
  });
});

// ---- Bulk Edit Selected Channels Modal ----
document.getElementById('select-all-ch').addEventListener('change', (e) => {
  const visible = getFilteredSortedChannels();
  if (e.target.checked) {
    visible.forEach((c) => state.selectedChIds.add(c.id));
  } else {
    visible.forEach((c) => state.selectedChIds.delete(c.id));
  }
  renderChannels();
});

const bulkModal = document.getElementById('bulk-ch-modal');
function openBulkChModal() {
  if (state.selectedChIds.size === 0) return;
  document.getElementById('bulk-ch-title').textContent = `Edit ${state.selectedChIds.size} Selected Channel(s)`;
  document.getElementById('bulk-ch-form').reset();
  document.getElementById('bulk-apply-sq-open').checked = false;
  document.getElementById('bulk-sq-open').disabled = true;
  document.getElementById('bulk-sq-open').value = '10.0';
  document.getElementById('bulk-sq-open-val').textContent = '10.0';
  document.getElementById('bulk-apply-sq-close').checked = false;
  document.getElementById('bulk-sq-close').disabled = true;
  document.getElementById('bulk-sq-close').value = '6.0';
  document.getElementById('bulk-sq-close-val').textContent = '6.0';
  document.getElementById('bulk-pref-dev').value = '__keep__';
  document.getElementById('bulk-ctcss').value = '__keep__';
  document.getElementById('bulk-apply-group').checked = false;
  document.getElementById('bulk-group').disabled = true;
  document.getElementById('bulk-group').value = '';
  document.getElementById('bulk-apply-prompt').checked = false;
  document.getElementById('bulk-whisper-prompt').disabled = true;
  document.getElementById('bulk-whisper-prompt').value = '';
  bulkModal.classList.remove('hidden');
}

function closeBulkChModal() {
  bulkModal.classList.add('hidden');
}

document.getElementById('btn-ch-bulk-edit').addEventListener('click', openBulkChModal);
document.getElementById('btn-bulk-ch-close').addEventListener('click', closeBulkChModal);
document.getElementById('btn-bulk-ch-cancel').addEventListener('click', closeBulkChModal);
bulkModal.addEventListener('click', (e) => {
  if (e.target === bulkModal) closeBulkChModal();
});

document.getElementById('bulk-apply-sq-open').addEventListener('change', (e) => {
  document.getElementById('bulk-sq-open').disabled = !e.target.checked;
});
document.getElementById('bulk-apply-sq-close').addEventListener('change', (e) => {
  document.getElementById('bulk-sq-close').disabled = !e.target.checked;
});
document.getElementById('bulk-apply-prompt').addEventListener('change', (e) => {
  document.getElementById('bulk-whisper-prompt').disabled = !e.target.checked;
});
document.getElementById('bulk-apply-group').addEventListener('change', (e) => {
  document.getElementById('bulk-group').disabled = !e.target.checked;
});
document.getElementById('bulk-sq-open').addEventListener('input', (e) => {
  document.getElementById('bulk-sq-open-val').textContent = Number(e.target.value).toFixed(1);
});
document.getElementById('bulk-sq-close').addEventListener('input', (e) => {
  document.getElementById('bulk-sq-close-val').textContent = Number(e.target.value).toFixed(1);
});

document.getElementById('bulk-ch-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const ids = [...state.selectedChIds];
  if (!ids.length) return;

  const patch = {};
  if (document.getElementById('bulk-apply-sq-open').checked) {
    patch.squelch_open_db = Number(document.getElementById('bulk-sq-open').value);
  }
  if (document.getElementById('bulk-apply-sq-close').checked) {
    patch.squelch_close_db = Number(document.getElementById('bulk-sq-close').value);
  }
  const bwVal = document.getElementById('bulk-bw').value.trim();
  if (bwVal !== '') patch.bandwidth_hz = Number(bwVal);
  const hangVal = document.getElementById('bulk-hang').value.trim();
  if (hangVal !== '') patch.hangtime_ms = Number(hangVal);
  const modVal = document.getElementById('bulk-mod').value;
  if (modVal !== '') patch.modulation = modVal;
  const ctcssVal = document.getElementById('bulk-ctcss').value;
  if (ctcssVal !== '__keep__') patch.ctcss_hz = ctcssVal === '' ? null : Number(ctcssVal);
  const prefVal = document.getElementById('bulk-pref-dev').value;
  if (prefVal !== '__keep__') patch.preferred_device_id = prefVal === '' ? null : Number(prefVal);
  const cwVal = document.getElementById('bulk-cw').value;
  if (cwVal !== '') patch.cw_filter = Number(cwVal);
  const invEl = document.getElementById('bulk-invert-polarity');
  if (invEl && invEl.value !== '') patch.invert_polarity = Number(invEl.value);
  const enVal = document.getElementById('bulk-enabled').value;
  if (enVal !== '') patch.enabled = Number(enVal);
  if (document.getElementById('bulk-apply-group').checked) {
    patch.group_name = document.getElementById('bulk-group').value.trim();
  }
  if (document.getElementById('bulk-apply-prompt').checked) {
    patch.whisper_prompt = document.getElementById('bulk-whisper-prompt').value.trim();
  }

  if (Object.keys(patch).length === 0) {
    toast('Select or enter at least one field to update', true);
    return;
  }

  try {
    const res = await api('/api/channels/bulk', {
      method: 'PATCH',
      body: JSON.stringify({ ids, patch }),
    });
    toast(`Updated ${res.updated} channel(s) live`);
    closeBulkChModal();
    await loadChannels();
  } catch (err) {
    toast(err.message, true);
  }
});

document.getElementById('channel-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const rawFreq = Number(document.getElementById('ch-freq').value.trim());
  if (!Number.isFinite(rawFreq) || rawFreq <= 0) {
    toast('Enter a valid frequency in MHz (e.g. 460.1500) or Hz', true);
    return;
  }
  const freqHz = rawFreq < 10000 ? Math.round(rawFreq * 1e6) : Math.round(rawFreq);
  const payload = {
    freq_hz: freqHz,
    label: document.getElementById('ch-label').value.trim(),
    group_name: document.getElementById('ch-group').value.trim(),
    modulation: document.getElementById('ch-mod').value,
    bandwidth_hz: Number(document.getElementById('ch-bw').value),
    ctcss_hz: document.getElementById('ch-ctcss').value === '' ? null : Number(document.getElementById('ch-ctcss').value),
    squelch_open_db: Number(document.getElementById('ch-sq-open').value),
    squelch_close_db: Number(document.getElementById('ch-sq-close').value),
    hangtime_ms: Number(document.getElementById('ch-hang').value),
    preferred_device_id: document.getElementById('ch-pref-dev').value || null,
    cw_filter: document.getElementById('ch-cw').checked ? 1 : 0,
    invert_polarity: document.getElementById('ch-invert-polarity').checked ? 1 : 0,
    enabled: document.getElementById('ch-enabled').checked ? 1 : 0,
    whisper_prompt: document.getElementById('ch-whisper-prompt').value.trim(),
  };

  const id = document.getElementById('ch-id').value;
  try {
    if (id) {
      await api(`/api/channels/${id}`, { method: 'PATCH', body: JSON.stringify(payload) });
      toast(`Updated ${payload.label} live`);
    } else {
      await api('/api/channels', { method: 'POST', body: JSON.stringify(payload) });
      toast(`Added ${payload.label} (${fmtMHz(freqHz)}) live`);
    }
    resetChannelForm();
    await loadChannels();
  } catch (err) {
    toast(err.message, true);
  }
});

document.getElementById('settings-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const payload = {
    whisper_model: document.getElementById('set-whisper-model').value,
    whisper_compute_device: document.getElementById('set-compute-device').value,
    whisper_compute_type: document.getElementById('set-compute-type').value,
    whisper_remote_url: document.getElementById('set-remote-url').value.trim(),
    whisper_min_snr_db: document.getElementById('set-whisper-min-snr').value,
    whisper_initial_prompt: document.getElementById('set-initial-prompt').value.trim(),
    pre_trigger_ms: document.getElementById('set-pre-trigger').value,
    min_transmission_ms: document.getElementById('set-min-tx').value,
    max_transmission_sec: document.getElementById('set-max-tx').value,
    audio_bitrate_kbps: document.getElementById('set-bitrate').value,
    usable_passband_ratio: document.getElementById('set-passband-ratio').value,
    sdrplay_passband_ratio: document.getElementById('set-sdrplay-ratio').value,
    window_dwell_ms: document.getElementById('set-dwell-ms').value,
  };
  try {
    const res = await api('/api/settings', { method: 'PATCH', body: JSON.stringify(payload) });
    state.settings = res.settings;
    state.models = res.models;
    renderSettings();
    toast('Settings saved & pushed to DSP + STT workers');
  } catch (err) {
    toast(err.message, true);
  }
});

async function triggerDiscover() {
  try {
    await api('/api/devices/discover', { method: 'POST' });
    toast('Scanning SoapySDR hardware...');
    setTimeout(loadDevices, 1200);
  } catch (err) {
    toast(err.message, true);
  }
}
document.getElementById('btn-discover').addEventListener('click', triggerDiscover);
document.getElementById('btn-discover-deck').addEventListener('click', triggerDiscover);
document.getElementById('btn-reload-plan').addEventListener('click', async () => {
  try {
    await api('/api/system/reload-plan', { method: 'POST' });
    toast('Passband plan reloaded');
    setTimeout(loadDevices, 800);
  } catch (err) {
    toast(err.message, true);
  }
});

document.getElementById('filter-search').addEventListener('input', () => {
  renderTranscriptions();
  renderHeader();
});
document.getElementById('filter-label').addEventListener('change', () => {
  renderTranscriptions();
  renderHeader();
});
document.getElementById('filter-status').addEventListener('change', () => {
  renderTranscriptions();
  renderHeader();
});
document.getElementById('btn-feed-autoplay')?.addEventListener('click', () => {
  const ap = state.feedAutoPlay;
  if (ap.enabled) {
    stopFeedAutoPlay({ keepEnabled: false });
    toast('Feed Auto-Play disabled');
    return;
  }
  // Unlock Web Audio / HTML5 media playback inside the user gesture
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (AudioCtx) {
      const ctx = new AudioCtx();
      if (ctx.state === 'suspended') ctx.resume().catch(() => {});
      setTimeout(() => ctx.close().catch(() => {}), 250);
    }
  } catch { /* ignore */ }
  ap.enabled = true;
  ap.queue = [];
  ap.seenIds = new Set(state.transcriptions.map((t) => Number(t.id)));
  updateFeedAutoPlayUI();
  toast('Feed Auto-Play enabled — new recordings will queue & play sequentially');
});
document.getElementById('btn-feed-autoplay-skip')?.addEventListener('click', () => {
  stopFeedAutoPlay({ keepEnabled: true });
  scheduleFeedAutoPlayNext(100);
});

document.getElementById('select-all-tx').addEventListener('change', (e) => {
  const visible = getFilteredSortedTranscriptions();
  if (e.target.checked) {
    visible.forEach((tx) => state.selectedTxIds.add(tx.id));
  } else {
    visible.forEach((tx) => state.selectedTxIds.delete(tx.id));
  }
  renderTranscriptions();
});

document.getElementById('btn-bulk-delete').addEventListener('click', async () => {
  const ids = [...state.selectedTxIds];
  if (!ids.length || !confirm(`Delete ${ids.length} recording(s) and audio files permanently?`)) return;
  try {
    await api('/api/transcriptions/bulk-delete', { method: 'POST', body: JSON.stringify({ ids }) });
    state.selectedTxIds.clear();
    document.getElementById('select-all-tx').checked = false;
    toast(`Deleted ${ids.length} recording(s)`);
    await loadTranscriptions();
  } catch (err) {
    toast(err.message, true);
  }
});

function buildExportUrl(fmt) {
  const params = new URLSearchParams({ format: fmt });
  const search = document.getElementById('filter-search').value.trim();
  const label = document.getElementById('filter-label').value;
  const status = document.getElementById('filter-status').value;
  if (search) params.set('search', search);
  if (label) params.set('label', label);
  if (status) params.set('status', status);
  return `/api/transcriptions/export?${params.toString()}`;
}
document.getElementById('btn-export-csv').addEventListener('click', () => { window.location.href = buildExportUrl('csv'); });
document.getElementById('btn-export-json').addEventListener('click', () => { window.location.href = buildExportUrl('json'); });

// ---- Signal Discovery Controls ----
document.getElementById('disc-thresh-db').addEventListener('input', (e) => {
  document.getElementById('disc-thresh-val').textContent = Number(e.target.value).toFixed(1);
});

document.querySelectorAll('#disc-presets .preset-chip').forEach((chip) => {
  chip.addEventListener('click', () => {
    document.getElementById('disc-start-mhz').value = chip.dataset.start;
    document.getElementById('disc-end-mhz').value = chip.dataset.end;
    document.getElementById('disc-step-hz').value = chip.dataset.step;
    document.getElementById('disc-mod').value = chip.dataset.mod;
    toast(`Preset loaded: ${chip.textContent} — click Apply Sweep Settings`);
  });
});

document.getElementById('disc-config-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const startHz = Math.round(Number(document.getElementById('disc-start-mhz').value) * 1e6);
  const endHz = Math.round(Number(document.getElementById('disc-end-mhz').value) * 1e6);
  if (!Number.isFinite(startHz) || !Number.isFinite(endHz) || endHz <= startHz) {
    toast('End frequency must be greater than Start frequency', true);
    return;
  }
  try {
    const res = await api('/api/discovery/config', {
      method: 'POST',
      body: JSON.stringify({
        discovery_start_hz: startHz,
        discovery_end_hz: endHz,
        discovery_step_hz: Number(document.getElementById('disc-step-hz').value),
        discovery_threshold_db: Number(document.getElementById('disc-thresh-db').value),
        discovery_dwell_ms: Number(document.getElementById('disc-dwell-ms').value),
        discovery_modulation: document.getElementById('disc-mod').value,
        discovery_ignore_known: document.getElementById('disc-ignore-known').checked ? '1' : '0',
        discovery_rfi_gatekeeper: document.getElementById('disc-rfi-gatekeeper')?.checked ? '1' : '0',
      }),
    });
    state.settings = res.settings;
    if (state.discoveryListen && state.discoveryListen.active) {
      state.discoveryListen = {
        active: false,
        freq_hz: null,
        modulation: state.discoveryListen.modulation || 'auto',
        bandwidth_hz: 12500,
        device_id: null,
        device_label: '',
      };
      discAudio.reset();
      renderDiscoveryListenBar();
      renderDiscoveredSignals();
    }
    resetDiscoveryDisplay(true);
    toast('Discovery sweep settings applied live');
  } catch (err) {
    toast(err.message, true);
  }
});

document.querySelectorAll('#disc-mode-toggle .seg-btn').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const mode = btn.dataset.mode === 'browse' ? 'browse' : 'sweep';
    if (mode === state.discUiMode && (mode === 'sweep' || state.discoveryBrowse.active)) return;
    state.discUiMode = mode;
    syncDiscModeUI();
    if (mode === 'browse') {
      const hasDiscDev = (state.devices || []).some((d) => d.role === 'discovery' && d.enabled);
      if (hasDiscDev) {
        await enterDiscoveryBrowse({ audio_enabled: false });
      } else {
        drawDiscoverySpectrum();
      }
    } else {
      if (state.discoveryBrowse.active) {
        await exitDiscoveryBrowse(true);
      } else {
        drawDiscoverySpectrum();
      }
    }
  });
});

document.getElementById('browse-tune-form')?.addEventListener('submit', async (e) => {
  e.preventDefault();
  const mhz = Number(document.getElementById('browse-center-mhz').value);
  if (!Number.isFinite(mhz) || mhz < 1) {
    toast('Enter a valid center frequency in MHz', true);
    return;
  }
  const hz = Math.round(mhz * 1e6);
  if (state.discoveryBrowse.active) {
    await updateDiscoveryBrowse({ center_hz: hz, vfo_hz: hz });
  } else {
    await enterDiscoveryBrowse({ center_hz: hz, vfo_hz: hz, audio_enabled: false });
  }
});

document.querySelectorAll('.browse-jump-chip').forEach((chip) => {
  chip.addEventListener('click', async () => {
    const mhz = Number(chip.dataset.center);
    if (!Number.isFinite(mhz)) return;
    const hz = Math.round(mhz * 1e6);
    const mod = chip.dataset.mod || 'auto';
    const inp = document.getElementById('browse-center-mhz');
    if (inp) inp.value = mhz.toFixed(4);
    const modSel = document.getElementById('disc-listen-mod');
    if (modSel) modSel.value = mod;
    if (state.discoveryBrowse.active) {
      await updateDiscoveryBrowse({ center_hz: hz, vfo_hz: hz, modulation: mod });
    } else {
      await enterDiscoveryBrowse({ center_hz: hz, vfo_hz: hz, modulation: mod, audio_enabled: false });
    }
  });
});

document.querySelectorAll('.browse-step-btn').forEach((btn) => {
  btn.addEventListener('click', () => {
    const stepHz = Number(btn.dataset.stepHz);
    if (Number.isFinite(stepHz)) stepBrowseCenterHz(stepHz);
  });
});

document.getElementById('btn-browse-center-vfo')?.addEventListener('click', () => {
  if (!state.discoveryBrowse.active) return;
  const vfo = Number(state.discoveryBrowse.vfo_hz || state.discoveryBrowse.center_hz);
  if (Number.isFinite(vfo) && vfo >= 1000000) {
    updateDiscoveryBrowse({ center_hz: vfo, vfo_hz: vfo });
  }
});

window.addEventListener('keydown', (e) => {
  if (!state.discoveryBrowse.active) return;
  if (!document.getElementById('tab-discovery')?.classList.contains('active')) return;
  const tag = (e.target && e.target.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault();
    const dir = e.key === 'ArrowRight' ? 1 : -1;
    if (e.altKey) {
      const stepHz = Number(state.settings.discovery_step_hz || 12500);
      const curVfo = Number(state.discoveryBrowse.vfo_hz || state.discoveryBrowse.center_hz || 155000000);
      updateDiscoveryBrowse({ vfo_hz: Math.max(1000000, curVfo + dir * stepHz) });
    } else {
      panDiscoveryBrowse(dir * (e.shiftKey ? 0.5 : 0.1));
    }
  }
});

document.getElementById('btn-browse-pan-ll')?.addEventListener('click', () => panDiscoveryBrowse(-0.5));
document.getElementById('btn-browse-pan-l')?.addEventListener('click', () => panDiscoveryBrowse(-0.1));
document.getElementById('btn-browse-pan-r')?.addEventListener('click', () => panDiscoveryBrowse(0.1));
document.getElementById('btn-browse-pan-rr')?.addEventListener('click', () => panDiscoveryBrowse(0.5));

document.getElementById('btn-disc-browse-mute')?.addEventListener('click', async () => {
  if (!state.discoveryBrowse.active) return;
  const nextAudio = !state.discoveryBrowse.audio_enabled;
  if (nextAudio) {
    discAudio.ensure();
    discAudio.reset();
  }
  await updateDiscoveryBrowse({ audio_enabled: nextAudio });
});

document.getElementById('btn-disc-start').addEventListener('click', async () => {
  const devId = document.getElementById('disc-device-select').value;
  if (!devId) return toast('No SDR device selected', true);
  if (state.discUiMode === 'browse') {
    await enterDiscoveryBrowse({ audio_enabled: false });
    toast('Started Live Spectrum Browse on selected SDR');
    return;
  }
  try {
    await api(`/api/discovery/start/${devId}`, { method: 'POST' });
    resetDiscoveryDisplay(false);
    toast('Started Discovery sweep on selected SDR');
    await loadDevices();
  } catch (err) {
    toast(err.message, true);
  }
});

document.getElementById('btn-disc-stop').addEventListener('click', async () => {
  const devId = document.getElementById('disc-device-select').value;
  if (!devId) return toast('No SDR device selected', true);
  try {
    await api(`/api/discovery/stop/${devId}`, {
      method: 'POST',
      body: JSON.stringify({ role: 'multichannel', keep_enabled: true }),
    });
    state.discoveryBrowse = { ...state.discoveryBrowse, active: false, vfo_hz: null, audio_enabled: false };
    state.discoveryListen = { ...state.discoveryListen, active: false, freq_hz: null };
    discAudio.reset();
    syncDiscModeUI();
    renderDiscoveryListenBar();
    toast(state.discUiMode === 'browse'
      ? 'Stopped Live Spectrum Browse and returned SDR to multichannel mode'
      : 'Stopped Discovery sweep and returned SDR to multichannel mode');
    await loadDevices();
  } catch (err) {
    toast(err.message, true);
  }
});

document.getElementById('btn-disc-reset-hold').addEventListener('click', () => {
  resetDiscoveryDisplay(true);
});

document.getElementById('disc-show-ignored').addEventListener('change', renderDiscoveredSignals);
document.getElementById('disc-show-rfi')?.addEventListener('change', renderDiscoveredSignals);
document.getElementById('disc-sort').addEventListener('change', renderDiscoveredSignals);

document.getElementById('disc-listen-mod').addEventListener('change', async (e) => {
  const newMod = e.target.value;
  const selBwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
  const bw = selBwMap[newMod] || 12500;
  if (state.discoveryBrowse.active) {
    await updateDiscoveryBrowse({ modulation: newMod, bandwidth_hz: bw });
    return;
  }
  if (!state.discoveryListen.active || !state.discoveryListen.freq_hz) return;
  await startDiscoveryListen(state.discoveryListen.freq_hz, newMod, bw);
});
document.getElementById('disc-listen-vol').addEventListener('input', (e) => {
  discAudio.setVolume(Number(e.target.value) / 100);
});
document.getElementById('btn-disc-listen-stop').addEventListener('click', () => {
  if (state.discoveryBrowse.active) {
    exitDiscoveryBrowse(true);
  } else {
    stopDiscoveryListen();
  }
});
document.getElementById('btn-disc-listen-promote').addEventListener('click', async () => {
  const isBrowse = Boolean(state.discoveryBrowse.active && (state.discoveryBrowse.vfo_hz || state.discoveryBrowse.center_hz));
  const dl = isBrowse ? state.discoveryBrowse : state.discoveryListen;
  const freqHz = isBrowse ? Number(dl.vfo_hz || dl.center_hz) : Number(dl.freq_hz);
  if (!dl.active || !freqHz) return;
  const sig = state.discoveredSignals.find((x) => Math.abs(Number(x.freq_hz) - freqHz) <= 2000);
  const chosenMod = dl.detected_mode || (dl.modulation && dl.modulation !== 'auto' ? dl.modulation : null) || (sig && sig.detected_mode) || 'nfm';
  const chosenPl = dl.detected_ctcss_hz || (sig && sig.detected_ctcss_hz) || null;
  const bwMap = { wfm: 200000, ism: 250000, lora: 250000, meshtastic: 250000, meshcore: 125000, lorawan: 125000, cdp: 125000, fm: 25000, eas: 25000, dmr: 12500, p25: 12500, ysf: 12500, digital: 12500, nxdn48: 6250, nxdn96: 12500, nxdn: 6250, dstar: 12500, am: 10000, usb: 3000, lsb: 3000, cw: 2000 };
  const chosenBw = bwMap[chosenMod] || dl.bandwidth_hz || 12500;
  const plHint = chosenPl ? ` · PL ${Number(chosenPl).toFixed(1)} Hz` : '';
  const defaultLabel = `${isBrowse ? 'Browse' : 'Disc'}_${(freqHz / 1e6).toFixed(4)}`;
  const label = prompt(`Channel label for ${fmtMHz(freqHz)} [${chosenMod.toUpperCase()}${plHint}]:`, defaultLabel);
  if (label === null) return;
  try {
    if (!isBrowse && sig) {
      await api(`/api/discovery/signals/${sig.id}/promote`, {
        method: 'POST',
        body: JSON.stringify({ label: label.trim() || defaultLabel, modulation: chosenMod, bandwidth_hz: chosenBw, ctcss_hz: chosenPl }),
      });
    } else {
      await api('/api/channels', {
        method: 'POST',
        body: JSON.stringify({ freq_hz: freqHz, label: label.trim() || defaultLabel, modulation: chosenMod, bandwidth_hz: chosenBw, ctcss_hz: chosenPl }),
      });
      if (!isBrowse) await stopDiscoveryListen();
    }
    toast(`Added ${fmtMHz(freqHz)} (${chosenMod.toUpperCase()}${plHint}) to Channel Manager`);
    await Promise.all([loadChannels(), loadDiscoveredSignals()]);
  } catch (err) {
    toast(err.message, true);
  }
});
document.getElementById('btn-disc-listen-ignore').addEventListener('click', async () => {
  const dl = state.discoveryListen;
  if (!dl.active || !dl.freq_hz) return;
  const sig = state.discoveredSignals.find((x) => Math.abs(Number(x.freq_hz) - Number(dl.freq_hz)) <= 2000);
  if (!sig) return stopDiscoveryListen();
  try {
    await api(`/api/discovery/signals/${sig.id}`, {
      method: 'PATCH',
      body: JSON.stringify({ status: 'ignored' }),
    });
    toast(`Hidden / ignored ${fmtMHz(dl.freq_hz)}`);
    await loadDiscoveredSignals();
  } catch (err) {
    toast(err.message, true);
  }
});

document.getElementById('btn-disc-clear').addEventListener('click', async () => {
  if (!confirm('Clear discovered signal hits (keeping ignored lockouts)?')) return;
  await api('/api/discovery/clear', { method: 'POST', body: JSON.stringify({ keep_ignored: true }) });
  toast('Cleared discovered hits');
  await loadDiscoveredSignals();
});

document.getElementById('btn-disc-clear-all').addEventListener('click', async () => {
  if (!confirm('Clear ALL discovered signals including ignored lockouts?')) return;
  await api('/api/discovery/clear', { method: 'POST', body: JSON.stringify({ keep_ignored: false }) });
  toast('Cleared all discovered signals');
  await loadDiscoveredSignals();
});

window.addEventListener('resize', () => {
  drawDiscoverySpectrum();
  if (isSigGraphMode() || state.zoomedChannelId != null) renderSignalBar();
});

// ---- Signal Bar / 30s / 60s / 5m Graph View Toggle ----
function syncSigViewToggle() {
  document.querySelectorAll('#sig-view-toggle .seg-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.view === state.sigViewMode);
  });
  const grid = document.getElementById('signal-grid');
  if (grid) grid.classList.toggle('graph-mode', isSigGraphMode());
}

document.querySelectorAll('#sig-view-toggle .seg-btn').forEach((btn) => {
  btn.addEventListener('click', () => {
    const v = btn.dataset.view;
    state.sigViewMode = ['bar', '30s', '60s', '5m'].includes(v) ? v : 'bar';
    localStorage.setItem('civicmesh_sig_view', state.sigViewMode);
    syncSigViewToggle();
    requestAnimationFrame(renderSignalBar);
  });
});
syncSigViewToggle();

// ---- ISM / rtl_433 Sensors Tab ----
function ismCatBadgeClass(cat) {
  switch (String(cat || '').toLowerCase()) {
    case 'weather': return 'badge-blue';
    case 'tpms': return 'badge-amber';
    case 'utility': return 'badge-green';
    case 'security': return 'badge-red';
    case 'remote': return 'badge-muted';
    default: return 'badge-blue';
  }
}

function buildIsmMetrics(p) {
  if (!p || typeof p !== 'object') return [];
  const out = [];
  if (p.temperature_C != null) {
    const tc = Number(p.temperature_C);
    const tf = tc * 9 / 5 + 32;
    out.push(['Temp', `${tf.toFixed(1)}°F`, `${tc.toFixed(1)}°C`]);
  } else if (p.temperature_F != null) {
    const tf = Number(p.temperature_F);
    out.push(['Temp', `${tf.toFixed(1)}°F`]);
  }
  if (p.humidity != null) out.push(['Humidity', `${p.humidity}%`]);
  if (p.pressure_PSI != null) out.push(['Pressure', `${Number(p.pressure_PSI).toFixed(1)} PSI`]);
  else if (p.pressure_kPa != null) out.push(['Pressure', `${(Number(p.pressure_kPa) * 0.145038).toFixed(1)} PSI`]);
  else if (p.pressure_hPa != null) out.push(['Pressure', `${Number(p.pressure_hPa).toFixed(1)} hPa`]);
  if (p.wind_avg_km_h != null) out.push(['Wind', `${Number(p.wind_avg_km_h).toFixed(1)} km/h`]);
  if (p.rain_mm != null) out.push(['Rain', `${Number(p.rain_mm).toFixed(1)} mm`]);
  if (p.consumption != null) out.push(['Usage', String(p.consumption)]);
  else if (p.consumption_data != null) out.push(['Usage', String(p.consumption_data)]);
  if (p.state != null && p.state !== '') out.push(['State', String(p.state)]);
  if (p.contact_open != null) out.push(['Contact', p.contact_open ? 'OPEN' : 'CLOSED']);
  if (p.reed_open != null) out.push(['Reed', p.reed_open ? 'OPEN' : 'CLOSED']);
  if (p.motion != null) out.push(['Motion', p.motion ? 'ACTIVE' : 'Clear']);
  if (p.button != null) out.push(['Button', String(p.button)]);
  if (p.battery_ok != null) out.push(['Battery', Number(p.battery_ok) ? 'OK' : 'LOW']);
  return out;
}

function getFilteredSortedIsmSensors() {
  const search = (document.getElementById('ism-search')?.value || '').trim().toLowerCase();
  const cat = (document.getElementById('ism-filter-cat')?.value || '').trim().toLowerCase();
  const sortKey = document.getElementById('ism-sort')?.value || 'last_seen';
  const filtered = (state.ismSensors || []).filter((s) => {
    if (cat && String(s.category || '').toLowerCase() !== cat) return false;
    if (search) {
      const freqMhz = s.freq_hz ? (Number(s.freq_hz) / 1e6).toFixed(4) : '';
      const hay = `${s.model || ''} ${s.sensor_id || ''} ${s.channel || ''} ${s.summary || ''} ${s.payload_json || ''} ${s.freq_hz || ''} ${freqMhz}`.toLowerCase();
      if (!hay.includes(search)) return false;
    }
    return true;
  });
  filtered.sort((a, b) => {
    if (sortKey === 'hits') {
      const dh = Number(b.hit_count || 0) - Number(a.hit_count || 0);
      return dh !== 0 ? dh : String(b.last_seen_at || '').localeCompare(String(a.last_seen_at || ''));
    }
    if (sortKey === 'model') {
      const dm = String(a.model || '').localeCompare(String(b.model || ''), undefined, { sensitivity: 'base' });
      return dm !== 0 ? dm : String(a.sensor_id || '').localeCompare(String(b.sensor_id || ''));
    }
    if (sortKey === 'freq') {
      const df = Number(a.freq_hz || 0) - Number(b.freq_hz || 0);
      return df !== 0 ? df : String(a.model || '').localeCompare(String(b.model || ''), undefined, { sensitivity: 'base' });
    }
    return String(b.last_seen_at || '').localeCompare(String(a.last_seen_at || ''));
  });
  return filtered;
}

function renderIsmSensors(flashId = null) {
  const grid = document.getElementById('ism-sensor-grid');
  const countBadge = document.getElementById('ism-count-badge');
  const tabBadge = document.getElementById('tab-ism-badge');
  const allList = state.ismSensors || [];
  const list = getFilteredSortedIsmSensors();
  if (countBadge) {
    countBadge.textContent =
      list.length === allList.length
        ? `${allList.length} Sensor${allList.length === 1 ? '' : 's'}`
        : `${list.length} / ${allList.length} Sensors`;
  }
  if (tabBadge) {
    tabBadge.textContent = String(allList.length);
    tabBadge.classList.toggle('hidden', allList.length === 0);
  }
  if (!grid) return;
  if (!list.length) {
    grid.innerHTML = allList.length
      ? '<div class="empty-state">No ISM sensors match your current search or category filter.</div>'
      : '<div class="empty-state">No ISM sensors decoded yet. Click a 1-Click ISM channel button above or tune 433.92 / 315 / 345 / 915 MHz in Live Spectrum Browse with Decoder set to ISM / rtl_433.</div>';
    return;
  }

  grid.innerHTML = list.map((s) => {
    const p = s.payload || {};
    const metrics = buildIsmMetrics(p);
    const metricHtml = metrics.length
      ? `<div class="ism-metrics">${metrics.map(([k, v, tip]) => `<div class="ism-metric-pill" title="${esc(tip || v)}"><span class="ism-metric-k">${esc(k)}</span><span class="ism-metric-v">${esc(v)}</span></div>`).join('')}</div>`
      : `<div class="small mono muted">${esc(s.summary || 'Decoded packet')}</div>`;
    const rssiStr = s.last_rssi_db != null ? `RSSI ${Number(s.last_rssi_db).toFixed(1)} dB` : '';
    const snrStr = s.last_snr_db != null ? `SNR ${Number(s.last_snr_db).toFixed(1)} dB` : '';
    const sigMeta = [rssiStr, snrStr, s.modulation || '', s.protocol ? `P#${s.protocol}` : ''].filter(Boolean).join(' · ');
    const freshCls = flashId && Number(s.id) === Number(flashId) ? ' ism-fresh' : '';
    return `
      <div class="ism-card${freshCls}" data-ism-id="${s.id}">
        <div class="ism-card-hdr">
          <div>
            <div class="ism-card-title">${esc(s.model)}${s.sensor_id ? ` <span class="mono muted small">#${esc(s.sensor_id)}</span>` : ''}${s.channel ? ` <span class="badge badge-muted">Ch ${esc(s.channel)}</span>` : ''}</div>
            <div class="small mono muted">${fmtMHz(s.freq_hz)}${sigMeta ? ` · ${esc(sigMeta)}` : ''}</div>
          </div>
          <span class="badge ${ismCatBadgeClass(s.category)}">${esc(String(s.category || 'sensor').toUpperCase())}</span>
        </div>
        ${metricHtml}
        <details class="ism-raw-details">
          <summary>Raw rtl_433 JSON</summary>
          <pre class="ism-raw-pre mono">${esc(JSON.stringify(p, null, 2))}</pre>
        </details>
        <div class="ism-card-foot">
          <span class="mono">${s.hit_count} pkt${s.hit_count === 1 ? '' : 's'} · ${esc(fmtTime(s.last_seen_at))}</span>
          <button type="button" class="btn btn-danger btn-sm btn-ism-del">Delete</button>
        </div>
      </div>`;
  }).join('');

  grid.querySelectorAll('.ism-card').forEach((card) => {
    const id = Number(card.dataset.ismId);
    card.querySelector('.btn-ism-del')?.addEventListener('click', async () => {
      try {
        await api(`/api/ism/sensors/${id}`, { method: 'DELETE' });
        await loadIsmSensors();
      } catch (err) {
        toast(err.message, true);
      }
    });
  });
}

async function loadIsmSensors() {
  try {
    // Always fetch unfiltered sensor set; search, category & sort run purely client-side
    const data = await api('/api/ism/sensors?limit=500');
    state.ismSensors = data.sensors || [];
    renderIsmSensors();
  } catch {
    // ignore
  }
}

document.getElementById('ism-search')?.addEventListener('input', () => renderIsmSensors());
document.getElementById('ism-filter-cat')?.addEventListener('change', () => renderIsmSensors());
document.getElementById('ism-sort')?.addEventListener('change', () => renderIsmSensors());
document.getElementById('btn-ism-clear')?.addEventListener('click', async () => {
  if (!confirm('Clear all decoded ISM sensors?')) return;
  try {
    await api('/api/ism/clear', { method: 'POST' });
    toast('Cleared ISM sensor table');
    await loadIsmSensors();
  } catch (err) {
    toast(err.message, true);
  }
});
document.getElementById('btn-ism-export')?.addEventListener('click', () => {
  const blob = new Blob([JSON.stringify(state.ismSensors || [], null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `civicmesh-ism-sensors-${new Date().toISOString().slice(0, 10)}.json`;
  a.click();
});
document.querySelectorAll('.ism-quick-add-btn').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const freqHz = Number(btn.dataset.freq);
    const label = btn.dataset.label || `ISM_${(freqHz / 1e6).toFixed(2)}`;
    try {
      await api('/api/channels', {
        method: 'POST',
        body: JSON.stringify({
          freq_hz: freqHz,
          label,
          group_name: 'ISM Sensors',
          modulation: 'ism',
          bandwidth_hz: 250000,
          squelch_open_db: 10.0,
          squelch_close_db: 6.0,
          hangtime_ms: 1000,
          enabled: 1,
          cw_filter: 0,
        }),
      });
      toast(`Added ${label} (${(freqHz / 1e6).toFixed(2)} MHz) — rtl_433 streaming live!`);
      await loadChannels();
    } catch (err) {
      toast(err.message, true);
    }
  });
});

// ---- Recording Scheduler Form & Live Local Clock ----
function updateLocalClock() {
  const el = document.getElementById('sched-local-clock');
  if (!el) return;
  const now = new Date();
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
  el.textContent = `Local: ${now.toLocaleTimeString()} ${tz ? `(${tz})` : ''}`;
  if (document.getElementById('tab-scheduler')?.classList.contains('active') && state.schedules.length) {
    renderSchedules();
  }
}
setInterval(updateLocalClock, 1000);
updateLocalClock();
resetScheduleForm();

document.querySelectorAll('.sched-quick-time').forEach((btn) => {
  btn.addEventListener('click', () => setSchedQuickMinutes(Number(btn.dataset.mins)));
});
document.getElementById('btn-sched-cancel-edit').addEventListener('click', resetScheduleForm);

document.getElementById('sched-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const localVal = document.getElementById('sched-start-local').value;
  const startDate = new Date(localVal);
  if (!localVal || Number.isNaN(startDate.getTime())) {
    toast('Enter a valid local start date & time', true);
    return;
  }
  const durMin = Number(document.getElementById('sched-duration-min').value);
  if (!Number.isFinite(durMin) || durMin <= 0) {
    toast('Enter a valid duration in minutes', true);
    return;
  }
  const payload = {
    name: document.getElementById('sched-name').value.trim(),
    device_id: Number(document.getElementById('sched-device').value),
    channel_id: Number(document.getElementById('sched-channel').value),
    start_at: startDate.toISOString(),
    duration_sec: Math.round(durMin * 60),
    dead_air_sec: Math.max(0, Math.round(Number(document.getElementById('sched-dead-air').value || 0))),
    recurrence: document.getElementById('sched-recurrence').value,
    transcribe: document.getElementById('sched-transcribe').checked ? 1 : 0,
    enabled: document.getElementById('sched-enabled').checked ? 1 : 0,
  };
  const id = document.getElementById('sched-id').value;
  try {
    if (id) {
      await api(`/api/schedules/${id}`, { method: 'PATCH', body: JSON.stringify(payload) });
      toast('Schedule updated');
    } else {
      await api('/api/schedules', { method: 'POST', body: JSON.stringify(payload) });
      toast(`Scheduled recording for ${startDate.toLocaleString()}`);
    }
    resetScheduleForm();
    await loadSchedules();
  } catch (err) {
    toast(err.message, true);
  }
});

// ---- Master Squelch Offset & Calibrate All Idle Controls ----
let globalOffsetTimer = null;
function saveGlobalOffset(val, immediate = false) {
  const n = Math.max(-3, Math.min(6, Number(val || 0)));
  state.settings.squelch_global_offset_db = n.toFixed(1);
  syncGlobalOffsetControl(n);
  renderSignalBar();
  if (globalOffsetTimer) clearTimeout(globalOffsetTimer);
  const commit = async () => {
    globalOffsetTimer = null;
    try {
      await api('/api/settings', {
        method: 'PATCH',
        body: JSON.stringify({ squelch_global_offset_db: n.toFixed(1) }),
      });
    } catch (err) {
      toast(err.message, true);
    }
  };
  if (immediate) commit();
  else globalOffsetTimer = setTimeout(commit, 180);
}

const globalOffsetSlider = document.getElementById('global-sq-offset');
if (globalOffsetSlider) {
  globalOffsetSlider.addEventListener('input', (e) => saveGlobalOffset(e.target.value, false));
  globalOffsetSlider.addEventListener('change', (e) => saveGlobalOffset(e.target.value, true));
}
const globalResetBtn = document.getElementById('btn-global-sq-reset');
if (globalResetBtn) {
  globalResetBtn.addEventListener('click', () => {
    saveGlobalOffset(0, true);
    toast('Global squelch offset reset to 0.0 dB');
  });
}
const calAllBtn = document.getElementById('btn-calibrate-all');
if (calAllBtn) {
  calAllBtn.addEventListener('click', async () => {
    try {
      await api('/api/channels/calibrate-all', {
        method: 'POST',
        body: JSON.stringify({ duration_sec: 60 }),
      });
      toast('Started 60s squelch calibration on all idle channels');
    } catch (err) {
      toast(err.message, true);
    }
  });
}
document.getElementById('channel-hold-vol')?.addEventListener('input', (e) => {
  holdAudio.setVolume(Number(e.target.value) / 100);
});
document.getElementById('btn-channel-hold-stop')?.addEventListener('click', () => {
  stopChannelHold();
});
document.getElementById('btn-sig-zoom-hold')?.addEventListener('click', () => {
  if (state.zoomedChannelId != null) toggleChannelHold(state.zoomedChannelId);
});

// ---- Live WebSocket Connection ----
let activeUiWs = null;
let wsReconnectTimer = null;

function reconnectWS() {
  if (wsReconnectTimer) {
    clearTimeout(wsReconnectTimer);
    wsReconnectTimer = null;
  }
  if (activeUiWs) {
    const old = activeUiWs;
    activeUiWs = null;
    try { old.close(); } catch { /* ignore */ }
  }
  connectWS();
}

function connectWS() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${proto}://${location.host}/ws?role=ui`);
  activeUiWs = ws;
  ws.binaryType = 'arraybuffer';
  const dot = document.getElementById('ws-dot');

  ws.addEventListener('open', () => {
    dot.classList.add('online');
  });

  ws.addEventListener('message', (ev) => {
    // Fast-path zero-JSON binary spectrum frame ("CMSP" Uint8Array)
    if (ev.data instanceof ArrayBuffer) {
      ingestBinarySpectrumFrame(ev.data);
      return;
    }
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'init') {
        state.workers = msg.workers || state.workers;
        state.telemetry = msg.telemetry || state.telemetry;
        if (msg.presence) state.presence = msg.presence;
        if (msg.viewer_id != null) state.myViewerId = Number(msg.viewer_id);
        if (msg.discovery) {
          state.discovery = { ...(state.discovery || {}), ...msg.discovery };
          pushDiscoverySpectrumFrame(msg.discovery);
        }
        if (msg.discovery_listen) {
          state.discoveryListen = msg.discovery_listen;
        }
        if (msg.discovery_browse) {
          state.discoveryBrowse = { ...state.discoveryBrowse, ...msg.discovery_browse };
          if (msg.discovery_browse.active) {
            state.discUiMode = 'browse';
          }
        }
        if (msg.channel_hold) {
          state.channelHold = { ...state.channelHold, ...msg.channel_hold };
        }
        syncDiscModeUI();
        renderDiscoveryListenBar();
        renderHeader();
        renderSignalBar();
        drawDiscoverySpectrum();
      } else if (msg.type === 'telemetry') {
        state.telemetry = msg;
        renderSignalBar();
      } else if (msg.type === 'discovery_meta') {
        state.discovery = { ...(state.discovery || {}), ...msg };
        scheduleDiscPaint({ overlay: true });
      } else if (msg.type === 'discovery_spectrum') {
        state.discovery = { ...(state.discovery || {}), ...msg };
        if (Array.isArray(msg.bins_db) && msg.bins_db.length) {
          pushDiscoverySpectrumFrame(msg);
        } else {
          scheduleDiscPaint({ overlay: true });
        }
      } else if (msg.type === 'discovery_hit' || msg.type === 'discovery_updated') {
        loadDiscoveredSignals();
      } else if (msg.type === 'discovery_browse_status') {
        if (msg.browse) {
          state.discoveryBrowse = { ...state.discoveryBrowse, ...msg.browse };
          if (msg.browse.active) state.discUiMode = 'browse';
          syncDiscModeUI();
          renderDiscoveryListenBar();
        }
      } else if (msg.type === 'discovery_listen_status') {
        if (msg.listen) {
          state.discoveryListen = msg.listen;
          renderDiscoveryListenBar();
          renderDiscoveredSignals();
        }
      } else if (msg.type === 'channel_hold_status') {
        if (msg.hold) {
          const prevId = state.channelHold && state.channelHold.channel_id;
          state.channelHold = { ...state.channelHold, ...msg.hold, dvMeta: msg.hold.channel_id === prevId ? (state.channelHold.dvMeta || '') : '' };
          if (!msg.hold.active) holdAudio.reset();
          if (msg.hold.error) toast(msg.hold.error, true);
          renderSignalBar();
        }
      } else if (msg.type === 'channel_hold_audio') {
        if (state.channelHold && state.channelHold.active && Number(msg.channel_id) === Number(state.channelHold.channel_id)) {
          if (msg.dv_meta) state.channelHold.dvMeta = msg.dv_meta;
          holdAudio.enqueuePcm16Base64(msg.pcm16_b64, msg.sample_rate || 16000);
        }
      } else if (msg.type === 'discovery_audio') {
        const audioActive = state.discoveryListen.active || (state.discoveryBrowse.active && state.discoveryBrowse.audio_enabled);
        if (audioActive) {
          discAudio.enqueuePcm16Base64(msg.pcm16_b64, msg.sample_rate || 16000);
          const metaEl = document.getElementById('disc-listen-meta');
          if (metaEl) {
            const pl = msg.ctcss_hz ? ` · PL ${Number(msg.ctcss_hz).toFixed(1)}` : '';
            const srcTag = msg.source === 'dsd-fme' ? ' · DSD Voice' : '';
            metaEl.textContent = `SNR ${Number(msg.snr_db || 0).toFixed(1)} dB · RSSI ${Number(msg.rssi_db || 0).toFixed(1)} dB${pl}${srcTag}`;
          }
        }
      } else if (msg.type === 'discovery_autodetect') {
        if (state.discoveryBrowse.active && state.discoveryBrowse.audio_enabled && msg.freq_hz && Math.abs(Number(state.discoveryBrowse.vfo_hz || 0) - Number(msg.freq_hz)) <= 12500) {
          state.discoveryBrowse = {
            ...state.discoveryBrowse,
            detected_mode: msg.detected_mode || null,
            detected_detail: msg.detail || null,
            detected_ctcss_hz: msg.ctcss_hz != null ? Number(msg.ctcss_hz) : state.discoveryBrowse.detected_ctcss_hz || null,
            detected_confidence: msg.confidence != null ? Number(msg.confidence) : null,
          };
          renderDiscoveryListenBar();
        } else if (state.discoveryListen.active && msg.freq_hz && Math.abs(Number(state.discoveryListen.freq_hz) - Number(msg.freq_hz)) <= 12500) {
          state.discoveryListen = {
            ...state.discoveryListen,
            detected_mode: msg.detected_mode || null,
            detected_detail: msg.detail || null,
            detected_ctcss_hz: msg.ctcss_hz != null ? Number(msg.ctcss_hz) : state.discoveryListen.detected_ctcss_hz || null,
            detected_confidence: msg.confidence != null ? Number(msg.confidence) : null,
          };
          renderDiscoveryListenBar();
        }
      } else if (msg.type === 'ism_sensor_reading') {
        if (msg.sensor) {
          const s = msg.sensor;
          const idx = state.ismSensors.findIndex((x) => x.id === s.id || x.sensor_key === s.sensor_key);
          if (idx >= 0) state.ismSensors[idx] = s;
          else state.ismSensors.unshift(s);
          renderIsmSensors(s.id);
        }
      } else if (msg.type === 'ism_sensors_updated') {
        loadIsmSensors();
      } else if (msg.type === 'discovery_site_info') {
        if (msg.site_info && msg.freq_hz) {
          if (state.discoveryBrowse.active && Math.abs(Number(state.discoveryBrowse.vfo_hz || 0) - Number(msg.freq_hz)) <= 12500) {
            state.discoveryBrowse = { ...state.discoveryBrowse, site_info: msg.site_info };
            renderDiscoveryListenBar();
          } else if (state.discoveryListen.active && Math.abs(Number(state.discoveryListen.freq_hz || 0) - Number(msg.freq_hz)) <= 12500) {
            state.discoveryListen = { ...state.discoveryListen, site_info: msg.site_info };
            renderDiscoveryListenBar();
          }
        }
      } else if (msg.type === 'discovery_decode') {
        const wrap = document.getElementById('disc-listen-decode-wrap');
        const txtEl = document.getElementById('disc-listen-decode-text');
        if (wrap && txtEl && msg.text) {
          wrap.classList.remove('hidden');
          txtEl.textContent = msg.text;
        }
      } else if (msg.type === 'schedules_updated' || msg.type === 'schedule_updated') {
        if (msg.schedules) {
          state.schedules = msg.schedules;
          renderSchedules();
        } else {
          loadSchedules();
        }
        if (msg.devices) {
          state.devices = msg.devices;
          renderTunerDeck();
          renderHeader();
        }
        if (msg.event === 'started') toast('Scheduled recording started — SDR taken over');
        else if (msg.event === 'dead_air') toast('Scheduled recording stopped on dead air — SDR restored');
        else if (msg.event === 'completed') toast('Scheduled recording completed — SDR restored');
      } else if (msg.type === 'presence_updated') {
        if (msg.presence) {
          state.presence = msg.presence;
          renderPresenceUI();
        }
      } else if (msg.type === 'workers_status') {
        state.workers = msg.workers || state.workers;
        renderHeader();
      } else if (msg.type === 'devices_updated' || msg.type === 'devices_discovered' || msg.type === 'plan_updated' || msg.type === 'device_stopped') {
        if (msg.devices) {
          state.devices = msg.devices;
          renderTunerDeck();
          renderHeader();
        } else {
          loadDevices();
        }
      } else if (msg.type === 'calibration_complete') {
        if (msg.channels) {
          state.channels = msg.channels;
          renderChannels();
          renderSignalBar();
        }
        toast(
          `Calibrated ${msg.label}: Open ${Number(msg.squelch_open_db).toFixed(1)} dB / Close ${Number(msg.squelch_close_db).toFixed(1)} dB (noise p98: ${msg.jitter_peak_db} dB)`
        );
      } else if (msg.type === 'settings_updated') {
        if (msg.settings) {
          state.settings = msg.settings;
          syncGlobalOffsetControl(getGlobalOffsetDb());
          renderSignalBar();
        }
      } else if (msg.type === 'channels_updated') {
        if (msg.channels) {
          state.channels = msg.channels;
          renderChannels();
          renderSignalBar();
          renderHeader();
        }
      } else if (msg.type === 'recording_created' || msg.type === 'transcript_updated') {
        const tx = msg.transcription;
        if (tx) {
          const idx = state.transcriptions.findIndex((x) => x.id === tx.id);
          if (idx >= 0) state.transcriptions[idx] = { ...state.transcriptions[idx], ...tx };
          else {
            state.transcriptions.unshift(tx);
            if (state.transcriptions.length > 500) state.transcriptions.length = 500;
          }
          if (msg.type === 'recording_created' && tx.status === 'queued' && state.workers.stt && state.workers.stt.meta) {
            state.workers.stt.meta.queue_depth = Number(state.workers.stt.meta.queue_depth || 0) + 1;
          }
          renderTranscriptions();
          renderHeader();
          if (msg.type === 'recording_created') {
            enqueueFeedAutoPlay(tx);
          }
        }
      } else if (msg.type === 'transcriptions_deleted') {
        loadTranscriptions();
      }
    } catch {
      // ignore malformed frames
    }
  });

  ws.addEventListener('close', () => {
    if (activeUiWs !== ws) return;
    activeUiWs = null;
    dot.classList.remove('online');
    wsReconnectTimer = setTimeout(connectWS, 2000);
  });
}

document.getElementById('btn-auth-login')?.addEventListener('click', () => openLoginModal());
document.getElementById('btn-banner-login')?.addEventListener('click', () => openLoginModal());
document.getElementById('btn-login-close')?.addEventListener('click', closeLoginModal);
document.getElementById('login-modal')?.addEventListener('click', (e) => {
  if (e.target.id === 'login-modal') closeLoginModal();
});
document.getElementById('login-form')?.addEventListener('submit', async (e) => {
  e.preventDefault();
  const username = document.getElementById('login-username').value.trim();
  const password = document.getElementById('login-password').value;
  const errEl = document.getElementById('login-error');
  if (errEl) errEl.classList.add('hidden');
  try {
    const res = await api('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    });
    state.user = res.user;
    closeLoginModal();
    applyAuthUIState();
    reconnectWS();
    if (state.user && state.user.role === 'admin') {
      loadUsers();
    }
    toast(`Signed in as ${state.user.username} (${state.user.role.toUpperCase()})`);
  } catch (err) {
    if (errEl) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  }
});

document.getElementById('btn-auth-logout')?.addEventListener('click', async () => {
  try {
    await api('/api/auth/logout', { method: 'POST' });
  } catch { /* ignore */ }
  state.user = null;
  state.users = [];
  applyAuthUIState();
  reconnectWS();
  toast('Signed out — view-only mode');
});

document.getElementById('btn-auth-passwd')?.addEventListener('click', openPasswordModal);
document.getElementById('btn-password-close')?.addEventListener('click', closePasswordModal);
document.getElementById('password-modal')?.addEventListener('click', (e) => {
  if (e.target.id === 'password-modal') closePasswordModal();
});
document.getElementById('password-form')?.addEventListener('submit', async (e) => {
  e.preventDefault();
  const current_password = document.getElementById('pw-current').value;
  const new_password = document.getElementById('pw-new').value;
  const confirm_pw = document.getElementById('pw-confirm').value;
  const errEl = document.getElementById('password-error');
  if (errEl) errEl.classList.add('hidden');
  if (new_password !== confirm_pw) {
    if (errEl) {
      errEl.textContent = 'New passwords do not match';
      errEl.classList.remove('hidden');
    }
    return;
  }
  try {
    await api('/api/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ current_password, new_password }),
    });
    closePasswordModal();
    toast('Password updated successfully');
  } catch (err) {
    if (errEl) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  }
});

document.getElementById('user-create-form')?.addEventListener('submit', async (e) => {
  e.preventDefault();
  const username = document.getElementById('new-user-name').value.trim();
  const password = document.getElementById('new-user-pass').value;
  const role = document.getElementById('new-user-role').value;
  try {
    const res = await api('/api/users', {
      method: 'POST',
      body: JSON.stringify({ username, password, role }),
    });
    state.users = res.users || state.users;
    renderUsers();
    document.getElementById('user-create-form').reset();
    toast(`Created ${role.toUpperCase()} account "${res.user.username}"`);
  } catch (err) {
    toast(err.message, true);
  }
});

document.getElementById('pill-viewers')?.addEventListener('click', (e) => {
  e.stopPropagation();
  const pop = document.getElementById('viewers-popover');
  const btn = document.getElementById('pill-viewers');
  if (!pop) return;
  const open = pop.classList.toggle('hidden') === false;
  btn?.classList.toggle('active', open);
  if (open) renderPresenceUI();
});
document.addEventListener('click', (e) => {
  const wrap = document.querySelector('.viewers-pill-wrap');
  const pop = document.getElementById('viewers-popover');
  if (pop && !pop.classList.contains('hidden') && wrap && !wrap.contains(e.target)) {
    pop.classList.add('hidden');
    document.getElementById('pill-viewers')?.classList.remove('active');
  }
});
setInterval(() => {
  renderUptimeTick();
  const pop = document.getElementById('viewers-popover');
  if (pop && !pop.classList.contains('hidden')) {
    renderPresenceUI();
  }
}, 1000);

// ---- Boot ----
initDiscoverySpectrumInteractions();
(async function init() {
  await loadAuthMe();
  await Promise.all([loadDevices(), loadChannels(), loadTranscriptions(), loadSettings(), loadDiscoveredSignals(), loadIsmSensors(), loadSchedules()]);
  applyAuthUIState();
  connectWS();
})();
