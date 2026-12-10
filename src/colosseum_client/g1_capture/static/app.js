// G1 capture station page: Preflight, Capture, Review, Library (Rollout is in rollout.js). No frameworks.
'use strict';

const FPS = 30;
const VERDICTS = ['pending', 'keep', 'redo', 'discard'];
const BUSY = ['queued', 'running', 'waiting_gpu'];
const S = { kind: 'pico', server: null, tab: 'preflight' };

// ------------------------------------------------------------------ helpers
const $ = (sel, root = document) => root.querySelector(sel);

function el(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === 'class') e.className = v;
    else if (k === 'style') e.setAttribute('style', v);
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k in e) e[k] = v;
    else e.setAttribute(k, v);
  }
  e.append(...kids.flat().filter(k => k != null && k !== false));
  return e;
}

function toast(msg, info = false) {
  const t = el('div', { class: 'toast' + (info ? ' info' : '') }, msg);
  $('#toasts').append(t);
  setTimeout(() => t.remove(), info ? 4000 : 12000);
  t.addEventListener('click', () => t.remove());
}

// Every failed call shows the server's detail in a toast and rejects; callers only need to stop.
async function api(method, path, body, quiet = false) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  if (!r.ok) {
    let msg = r.statusText;
    try { const j = await r.json(); msg = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail); }
    catch (_) { /* body was not JSON: the status text is all there is */ }
    if (!quiet) toast(`${method} ${path}: ${msg}`);
    throw new Error(msg);
  }
  return r.json();
}

async function act(fn) { try { return await fn(); } catch (e) { return undefined; /* api() already showed the toast */ } }

function putBlob(url, blob, onProgress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open('PUT', url);
    x.upload.onprogress = e => e.lengthComputable && onProgress(e.loaded / e.total);
    x.onload = () => {
      if (x.status >= 200 && x.status < 300) return resolve(JSON.parse(x.responseText));
      let msg = x.statusText;
      try { msg = JSON.parse(x.responseText).detail; } catch (_) { /* keep status text */ }
      toast(`upload failed: ${msg}`);
      reject(new Error(msg));
    };
    x.onerror = () => { toast('upload failed: network error'); reject(new Error('network')); };
    x.send(blob);
  });
}

const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch (_) { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) { /* private mode: setting just isn't remembered */ } },
};

function fmtTime(s) {
  s = Math.max(0, s || 0);
  const m = Math.floor(s / 60), r = s - m * 60;
  return `${String(m).padStart(2, '0')}:${r.toFixed(3).padStart(6, '0')}`;
}
const snap = s => Math.round(s * FPS) / FPS;
const fmtFrame = s => `f${Math.round(s * FPS)}`;
const operator = () => $('#operator').value.trim();

// ------------------------------------------------------------------ header and tabs
function renderHeader() {
  const sv = S.server;
  $('#campaign').textContent = `campaign: ${sv.campaign}`;
  const v = sv.versions || {};
  const parts = Object.entries(v).filter(([, x]) => x && typeof x === 'object').map(([k, x]) =>
    el('span', { class: x.dirty ? 'dirty' : '', title: `${k} ${x.commit || 'not a git repo'}${x.dirty ? ' (uncommitted changes)' : ''}` },
      `${k} ${x.commit ? x.commit.slice(0, 7) : '?'}${x.dirty ? '*' : ''}`));
  parts.push(el('span', { title: v.pico_retarget_sha256 || '' }, `retarget ${(v.pico_retarget_sha256 || '?').slice(0, 7)}`));
  const gpu = sv.gpu.free_mb == null ? 'no GPU info' : `GPU free ${sv.gpu.free_mb} MB`;
  $('#versions').replaceChildren(...parts.flatMap(p => [p, ' · ']), `${gpu} · GEM-X queue ${sv.gemx.queue}${sv.gemx.current ? ' (running)' : ''}`);
}

async function refreshState() {
  try {
    S.server = await api('GET', '/api/state', undefined, true);
    renderHeader();
  } catch (_) {
    $('#versions').textContent = 'server unreachable';
  }
}

function showTab(name) {
  S.tab = name;
  document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('on', b.dataset.tab === name));
  document.querySelectorAll('main > section').forEach(s => s.classList.toggle('on', s.id === `tab-${name}`));
  store.set('g1.tab', name);
  if (name === 'preflight') refreshPreflight();
  if (name === 'capture') showCapture();
  if (name === 'review') loadReview();
  if (name === 'library') loadLibrary();
  if (name === 'rollout') roShow();
  if (name === 'evaluations' || name === 'leaderboard') evLoad(name);
  if (name === 'unfinished') unLoad();
  roStopButton();
}

// ------------------------------------------------------------------ live PICO state (one websocket for the page)
const P = { hello: null, frame: null, state: 'idle', recIn: 0, goAt: 0, saved: 0, flashUntil: 0, flashText: '',
            running: false, data: 'none', cid: null, events: [], seq: 0, views: [], logs: [], banners: [] };

function connectPico() {
  const ws = new WebSocket(`ws://${location.host}/ws/pico`);
  ws.onopen = () => { P.lost = false; P.seq = 0; P.saved = 0; P.events = []; P.logs.forEach(l => l.replaceChildren()); };
  ws.onmessage = m => handlePico(JSON.parse(m.data));
  ws.onclose = () => { P.lost = true; updateBanner(); setTimeout(connectPico, 1500); };
}

function handlePico(m) {
  if (m.type === 'frame') {
    P.frame = m;
    P.state = m.state;
    P.views.forEach(v => v.setFrame({ human: m.human, g1: m.g1 }));
    updateBanner();
    return;
  }
  if (m.type === 'stats') {
    P.running = m.running; P.data = m.data; P.cid = m.capture_id; P.state = m.state || P.state;
    updateBanner();
    return;
  }
  if (m.seq && m.seq <= P.seq && m.type !== 'hello') return;
  if (m.seq) P.seq = m.seq;
  if (m.type === 'hello') {
    P.hello = m;
    P.views.forEach(v => v.setSkeletons({
      human: { parents: m.human_parents, color: '#2563eb', offset: [0, -0.6, 0], label: 'human' },
      g1: { parents: m.g1_parents, color: '#ea7a12', offset: [0, 0.6, 0], label: 'G1' } }));
    return;
  }
  if (m.type === 'session_started') { P.saved = 0; P.logs.forEach(l => l.replaceChildren()); }
  if (m.type === 'countdown') P.goAt = m.go_at;
  if (m.type === 'take_started') P.recIn = m.in_s;
  if (m.type === 'take_saved') { P.saved++; flash(`SAVED ${m.take_id}`); }
  if (m.type === 'take_discarded' && m.was_saved) P.saved--;
  const text = eventText(m);
  if (text) P.logs.forEach(l => { l.append(el('div', { class: m.issues && m.issues.length ? 'issue' : '' }, text)); l.scrollTop = l.scrollHeight; });
  updateBanner();
}

function flash(text) { P.flashText = text; P.flashUntil = performance.now() + 3000; setTimeout(updateBanner, 3100); }

function eventText(e) {
  const t = new Date(e.wall * 1000).toLocaleTimeString();
  const msg = {
    session_started: () => `session started (${e.source})`, countdown: () => 'countdown…', tick: () => String(e.n), go: () => 'go',
    take_started: () => `take started at ${e.in_s}s`, countdown_cancelled: () => 'countdown cancelled',
    take_saved: () => `${e.take_id} saved, ${(e.take.out_s - e.take.in_s).toFixed(1)} s. ${e.issues.length ? e.issues.join('; ') : 'retarget OK'}`,
    take_discarded: () => `${e.take.take_id} discarded`, status: () => `status: ${e.kept} kept`,
    error: () => `error: ${e.msg}`, source_ended: () => 'replay ended', worker_exited: () => `worker exited (code ${e.code})`,
    session_stopped: () => 'session stopped', bye: () => `worker done, ${e.rows} rows`,
  }[e.type];
  return msg ? `${t}  ${msg()}` : null;
}

function updateBanner() {
  let text = 'NO SESSION', cls = '';
  const noData = { none: 'NO HEADSET DATA', no_body: 'NO BODY TRACKING' }[P.data];
  if (P.lost) { text = 'STATION NOT REACHABLE'; cls = 'nodata'; }
  else if (P.running && noData) {
    text = `${{ countdown: 'COUNTDOWN', recording: '● REC' }[P.state] || 'IDLE'} - ${noData}`; cls = 'nodata';
  } else if (P.running) {
    const t = P.frame ? P.frame.t : 0;
    if (P.state === 'countdown') { const n = Math.ceil(P.goAt - t); text = n > 0 ? String(n) : 'GO'; cls = 'count'; }
    else if (P.state === 'recording') { const s = Math.max(0, t - P.recIn); text = `● REC ${String(Math.floor(s / 60)).padStart(2, '0')}:${String(Math.floor(s % 60)).padStart(2, '0')}`; cls = 'rec'; }
    else if (performance.now() < P.flashUntil) { text = P.flashText; cls = 'saved'; }
    else text = 'IDLE - WAITING FOR RECORDING';
  }
  P.banners.forEach(b => { b.textContent = text; b.className = `banner ${cls}`; });
  document.querySelectorAll('.pico-count').forEach(c => { c.textContent = `takes saved this session: ${P.saved}`; });
  document.querySelectorAll('.pico-needs-session').forEach(b => { b.disabled = !P.running; });
}

const picoCmd = cmd => act(() => api('POST', '/api/pico/cmd', { cmd }));

function picoTakeButtons() {
  return el('span', {},
    el('button', { class: 'pico-needs-session', onclick: () => picoCmd('start'), title: 'or hold A for 1 s' }, 'Start take'), ' ',
    el('button', { class: 'pico-needs-session', onclick: () => picoCmd('stop'), title: 'or hold A for 1 s' }, 'Stop take'));
}

function newPicoView() {
  const canvas = el('canvas', { class: 'view' });
  const v = new View3D(canvas);
  P.views.push(v);
  if (P.hello) handlePico(P.hello);
  return { canvas, view: v };
}

function newBanner() { const b = el('div', { class: 'banner' }, 'NO SESSION'); P.banners.push(b); return b; }
function newLog() { const l = el('div', { class: 'log' }); P.logs.push(l); return l; }

// ------------------------------------------------------------------ Preflight
const PF = { rows: new Map(), checks: [] };

function manualKey() { return `g1.manual.${S.kind}.${new Date().toISOString().slice(0, 10)}`; }

function buildPreflight() {
  const root = $('#tab-preflight');
  const kindBox = el('div', { class: 'panel row' }, el('b', {}, 'What are you capturing?'),
    ...['pico', 'video'].map(k => el('label', {}, el('input', { type: 'radio', name: 'kind', value: k, checked: k === S.kind,
      onchange: () => { S.kind = k; store.set('g1.kind', k); PF.rows.clear(); renderPreflightExtra(); refreshPreflight(); } }),
      k === 'pico' ? ' PICO headset' : ' Video (upload or webcam)')));
  PF.extra = el('div', { class: 'panel' });
  PF.list = el('div', { class: 'panel' });
  PF.go = el('button', { class: 'primary', disabled: true, onclick: () => showTab('capture') }, 'Start capture');
  PF.hint = el('span', { class: 'muted' }, ' all checks must be green and all boxes ticked');
  root.replaceChildren(kindBox, PF.extra, PF.list, el('div', {}, PF.go, PF.hint));
  renderPreflightExtra();
}

function renderPreflightExtra() {
  if (S.kind !== 'pico') { PF.extra.replaceChildren(el('span', { class: 'muted' }, 'Video: checks below, then upload a file or record with the webcam.')); return; }
  const replay = el('input', { size: 50, placeholder: 'replay: absolute path of a .bin (empty = live headset)' });
  PF.extra.replaceChildren(
    el('div', { class: 'row' },
      el('button', { onclick: () => act(async () => { await api('POST', '/api/pico/start', { source: replay.value.trim() || 'live', operator: operator() }); refreshPreflight(); }) }, 'Start PICO session'),
      replay, el('span', { class: 'muted' }, 'The checks need the worker running; the session continues into Capture.')),
    newBanner(), newLog());
  updateBanner();
}

async function refreshPreflight() {
  if (S.tab !== 'preflight') return;
  let checks;
  try { checks = await api('GET', `/api/preflight?kind=${S.kind}`, undefined, true); }
  catch (e) { PF.list.replaceChildren(el('span', { class: 'dirty' }, `preflight failed: ${e.message}`)); return; }
  const ticks = store.get(manualKey(), {});
  if (checks.map(c => c.id).join() !== [...PF.rows.keys()].join()) {
    PF.rows.clear();
    PF.list.replaceChildren(...checks.map(c => {
      const dot = el('span', { class: 'dot' }), detail = el('small');
      const box = c.manual ? el('input', { type: 'checkbox', checked: !!ticks[c.id], onchange: () => {
        const t = store.get(manualKey(), {}); t[c.id] = box.checked; store.set(manualKey(), t); gate(); } }) : null;
      const row = el('div', { class: 'check' }, box || dot, ' ', c.label, detail);
      PF.rows.set(c.id, { dot, detail, box });
      return row;
    }));
  }
  checks.forEach(c => {
    const r = PF.rows.get(c.id);
    r.detail.textContent = c.detail || '';
    if (!c.manual) r.dot.className = `dot ${c.ok ? 'ok' : c.info ? 'warn' : 'bad'}`;
  });
  PF.checks = checks;
  gate();
}

function gate() {
  const ticks = store.get(manualKey(), {});
  const ok = PF.checks.length > 0 && PF.checks.every(c => c.info || (c.manual ? ticks[c.id] : c.ok));
  PF.go.disabled = !ok;
}

// ------------------------------------------------------------------ Capture
const C = {};

function buildCapture() {
  const root = $('#tab-capture');
  C.pico = el('div');
  const { canvas, view } = newPicoView();
  C.pico.append(
    el('div', { class: 'grid2' },
      el('div', {}, newBanner(), el('div', { class: 'muted pico-count', style: 'margin:6px 0' }), canvas),
      el('div', {},
        el('div', { class: 'panel' }, el('h3', {}, 'Controls'),
          el('div', { class: 'row' }, picoTakeButtons(),
            el('button', { class: 'pico-needs-session danger', onclick: () => picoCmd('discard') }, 'Discard'),
            el('button', { class: 'pico-needs-session', onclick: () => picoCmd('calibrate') }, 'Recalibrate'),
            el('button', { class: 'pico-needs-session primary', onclick: endSession }, 'End session')),
          el('p', { class: 'muted' }, 'No session? Start one in Preflight.')),
        el('div', { class: 'panel' }, el('h3', {}, 'Headset'),
          el('div', {}, 'hold ', el('kbd', {}, 'A'), ' 1 s: start take (3-2-1 countdown)'),
          el('div', {}, 'hold ', el('kbd', {}, 'A'), ' 1 s while recording: stop and save'),
          el('div', {}, 'hold ', el('kbd', {}, 'B'), ' 1 s while recording: throw away this take'),
          el('div', {}, 'hold ', el('kbd', {}, 'X'), ' 1 s: status read-back')),
        el('div', { class: 'panel' }, el('h3', {}, 'Events'), newLog()))));
  C.view = view;
  C.video = buildVideoCapture();
  root.replaceChildren(C.pico, C.video);
}

function showCapture() {
  C.pico.style.display = S.kind === 'pico' ? '' : 'none';
  C.video.style.display = S.kind === 'video' ? '' : 'none';
  if (S.kind === 'pico') { C.view.resize(); updateBanner(); }
}

async function endSession() {
  const meta = await act(() => api('POST', '/api/pico/stop'));
  if (meta) { toast(`session saved: ${meta.capture_id} (${meta.state})`, true); openReview(meta.capture_id); }
}

// ---- video capture: upload and webcam
const W = { stream: null, rec: null, chunks: [], t0: 0, pendingIn: null, marks: [] };

function buildVideoCapture() {
  const file = el('input', { type: 'file', accept: 'video/*,.mkv' });
  const prog = el('progress', { max: 1, value: 0, style: 'display:none' });
  const up = el('button', { class: 'primary', onclick: () => act(async () => {
    const f = file.files[0];
    if (!f) { toast('choose a video file first'); return; }
    const ext = f.name.split('.').pop().toLowerCase();
    const cap = await api('POST', '/api/captures', { kind: 'upload', operator: operator() });
    prog.style.display = '';
    await putBlob(`/api/captures/${cap.capture_id}/source?ext=${ext}`, f, p => { prog.value = p; });
    prog.style.display = 'none';
    toast('uploaded; normalizing to 30 fps', true);
    openReview(cap.capture_id);
  }) }, 'Upload');

  W.video = el('video', { muted: true, playsInline: true });
  W.devices = el('select', { onchange: () => startCamera(W.devices.value) });
  W.status = el('span', { class: 'time' }, 'camera off');
  W.marksBox = el('div', { class: 'muted' }, 'no markers');
  W.btn = {
    cam: el('button', { onclick: () => startCamera(W.devices.value) }, 'Start camera'),
    rec: el('button', { class: 'primary', disabled: true, onclick: startRecording }, 'Record'),
    stop: el('button', { disabled: true, onclick: () => W.rec.stop() }, 'Stop'),
    in: el('button', { disabled: true, onclick: markIn }, 'Mark start (S)'),
    out: el('button', { disabled: true, onclick: markOut }, 'Mark end (E)'),
  };
  return el('div', { class: 'grid2' },
    el('div', { class: 'panel' }, el('h3', {}, 'Upload a video file'), file, ' ', up, prog,
      el('p', { class: 'muted' }, 'At least 720p and 25 fps, at least 1 s. The file is kept as is; a 30 fps working copy is made.')),
    el('div', { class: 'panel' }, el('h3', {}, 'Record with the webcam'),
      el('div', { class: 'camwrap' }, W.video, el('div', { class: 'guide', title: 'keep the whole body inside' })),
      el('div', { class: 'row', style: 'margin-top:8px' }, W.devices, W.btn.cam, W.btn.rec, W.btn.stop, W.btn.in, W.btn.out, W.status),
      W.marksBox));
}

async function startCamera(deviceId) {
  stopCamera();
  try {
    W.stream = await navigator.mediaDevices.getUserMedia({ audio: false, video: {
      ...(deviceId ? { deviceId: { exact: deviceId } } : {}), width: { ideal: 1920 }, height: { ideal: 1080 }, frameRate: { ideal: 30 } } });
    W.video.srcObject = W.stream;
    await W.video.play();
    const cams = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'videoinput');
    const cur = W.stream.getVideoTracks()[0].getSettings();
    W.devices.replaceChildren(...cams.map((d, i) => el('option', { value: d.deviceId, selected: d.deviceId === cur.deviceId }, d.label || `camera ${i + 1}`)));
    W.status.textContent = `${cur.width}x${cur.height} @ ${Math.round(cur.frameRate || 0)} fps`;
    W.btn.rec.disabled = false;
  } catch (e) { toast(`camera: ${e.message}`); }
}

function stopCamera() {
  if (W.stream) W.stream.getTracks().forEach(t => t.stop());
  W.stream = null;
}

function startRecording() {
  const mime = ['video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm'].find(m => MediaRecorder.isTypeSupported(m));
  W.chunks = []; W.marks = []; W.pendingIn = null;
  W.rec = new MediaRecorder(W.stream, { mimeType: mime, videoBitsPerSecond: 8e6 });
  W.rec.ondataavailable = e => e.data.size && W.chunks.push(e.data);
  W.rec.onstart = () => { W.t0 = performance.now(); };
  W.rec.onstop = finishWebcam;
  W.t0 = performance.now();
  W.rec.start(1000);
  W.timer = setInterval(() => { W.status.textContent = `● REC ${fmtTime((performance.now() - W.t0) / 1000)}`; }, 100);
  Object.entries(W.btn).forEach(([k, b]) => { b.disabled = !['stop', 'in', 'out'].includes(k); });
  renderMarks();
}

const recT = () => (performance.now() - W.t0) / 1000;
function markIn() { if (W.rec && W.rec.state === 'recording') { W.pendingIn = recT(); renderMarks(); } }
function markOut() {
  if (!W.rec || W.rec.state !== 'recording') return;
  if (W.pendingIn === null) { toast('press Mark start first'); return; }
  W.marks.push({ in_s: +W.pendingIn.toFixed(3), out_s: +recT().toFixed(3) });
  W.pendingIn = null;
  renderMarks();
}
function renderMarks() {
  const parts = W.marks.map((m, i) => `#${i + 1} ${fmtTime(m.in_s)} to ${fmtTime(m.out_s)}`);
  if (W.pendingIn !== null) parts.push(`start ${fmtTime(W.pendingIn)}, waiting for end`);
  W.marksBox.textContent = parts.length ? parts.join(' · ') : 'no markers';
}

async function finishWebcam() {
  clearInterval(W.timer);
  const blob = new Blob(W.chunks, { type: 'video/webm' });
  W.status.textContent = 'uploading…';
  if (W.pendingIn !== null) toast('the last start marker had no end and was dropped');
  await act(async () => {
    const cap = await api('POST', '/api/captures', { kind: 'webcam', operator: operator() });
    await putBlob(`/api/captures/${cap.capture_id}/source?ext=webm`, blob, p => { W.status.textContent = `uploading ${Math.round(p * 100)}%`; });
    if (W.marks.length) await api('POST', `/api/captures/${cap.capture_id}/live_markers`, W.marks);
    openReview(cap.capture_id);
  });
  Object.entries(W.btn).forEach(([k, b]) => { b.disabled = !['cam', 'rec'].includes(k); });
  W.status.textContent = 'camera on';
}

// ------------------------------------------------------------------ Review
class ClockPlayer {   // stands in for <video> on PICO captures: a clock over the recording's time axis
  constructor(duration) { Object.assign(this, { duration, currentTime: 0, paused: true, playbackRate: 1, last: 0 }); }
  play() { this.paused = false; this.last = performance.now(); return Promise.resolve(); }
  pause() { this.paused = true; }
  advance() {
    if (this.paused) return;
    const now = performance.now();
    this.currentTime += (now - this.last) / 1000 * this.playbackRate;
    this.last = now;
    if (this.currentTime >= this.duration) { this.currentTime = this.duration; this.paused = true; }
  }
}

const R = { cid: null, meta: null, takes: [], sel: null, markIn: null, markOut: null, loop: false, player: null, built: null,
            mediaTime: null, dragVals: null, drag: null, preview: null, previewKey: '', overKey: '', takesSig: '' };

const selTake = () => R.takes.find(t => t.take_id === R.sel) || null;
const duration = () => (R.meta && ((R.meta.work && R.meta.work.duration) || R.meta.duration)) || 0;
const nowT = () => (R.player ? (R.player.paused || R.mediaTime == null ? R.player.currentTime : R.mediaTime) : 0);

function openReview(cid) { R.cid = cid; R.sel = null; R.built = null; showTab('review'); }

async function loadReview() {
  const caps = await act(() => api('GET', '/api/captures'));
  if (!caps) return;
  R.list = caps;
  if (!R.cid && caps.length) R.cid = caps[0].capture_id;
  if (!R.cid) { $('#tab-review').replaceChildren(el('p', { class: 'muted' }, 'No captures yet.')); return; }
  await refreshReview();
}

async function refreshReview() {
  const d = await act(() => api('GET', `/api/captures/${R.cid}`));
  if (!d) return;
  R.meta = d.meta; R.takes = d.takes;
  if (R.sel && !selTake()) R.sel = null;
  const ready = R.meta.state === 'ready';
  const key = `${R.cid}:${ready}`;
  if (R.built !== key) { R.built = key; buildReview(ready); }
  renderReviewHead();
  const sig = JSON.stringify(R.takes);
  if (sig !== R.takesSig && !(R.tbody && R.tbody.contains(document.activeElement))) { R.takesSig = sig; renderTakes(); }
  syncPanels();
}

function renderReviewHead() {
  const m = R.meta;
  const state = { normalizing: 'normalizing the video (30 fps working copy)…', rejected: `REJECTED: ${(m.reasons || []).join('; ')}`,
    failed: `FAILED: ${m.error}`, recording: 'session still recording: end it in the Capture tab', empty: 'empty session (no data)' }[m.state];
  R.status.textContent = state || '';
  R.status.className = ['rejected', 'failed'].includes(m.state) ? 'dirty' : 'muted';
  R.select.replaceChildren(...R.list.map(c => el('option', { value: c.capture_id, selected: c.capture_id === R.cid },
    `${c.capture_id}  ${c.kind}  ${c.state}`)));
  R.info.textContent = `${m.kind} · ${m.operator || 'no operator'} · ${m.state}${duration() ? ` · ${duration().toFixed(1)} s` : ''}`;
}

function buildReview(ready) {
  const root = $('#tab-review');
  R.select = el('select', { onchange: () => openReview(R.select.value) });
  R.status = el('span');
  R.info = el('span', { class: 'muted' });
  const head = el('div', { class: 'panel row' }, R.select, R.info, R.status,
    el('button', { onclick: () => act(refreshReview) }, 'Refresh'));
  R.player = null;
  R.tbody = el('tbody');
  const takesPanel = el('div', { class: 'panel' }, el('h3', {}, 'Takes'),
    el('div', { style: 'overflow-x:auto' }, el('table', {},
      el('thead', {}, el('tr', {}, ...['', 'take', 'in', 'out', 'len', 'label', 'instruction', 'category', 'diff', 'verdict', '', 'processing', '']
        .map(h => el('th', {}, h)))), R.tbody)));
  R.report = el('div', { class: 'panel', style: 'display:none' });
  R.takesSig = '';
  root.replaceChildren(head);
  if (ready) root.append(R.meta.kind === 'pico' ? buildPicoPlayer() : buildVideoPlayer());
  root.append(takesPanel, R.report);
}

// ---- player controls shared by video and PICO
function buildTimeline() {
  const cv = el('canvas', { class: 'timeline' });
  R.tl = cv;
  cv.addEventListener('pointerdown', tlDown);
  cv.addEventListener('pointermove', tlMove);
  cv.addEventListener('pointerup', tlUp);
  return cv;
}

function buildControls() {
  R.timeLabel = el('span', { class: 'time' });
  R.speed = el('select', { onchange: () => { R.player.playbackRate = +R.speed.value; } },
    ...[0.25, 0.5, 1, 2].map(s => el('option', { value: s, selected: s === 1 }, `${s}x`)));
  R.playBtn = el('button', { onclick: togglePlay }, 'Play');
  R.loopBtn = el('button', { onclick: () => { R.loop = !R.loop; } }, 'Loop take (L)');
  return el('div', { class: 'row', style: 'margin-top:6px' },
    el('button', { onclick: () => seek(nowT() - 1) }, '−1 s'), el('button', { onclick: () => step(-1) }, '◀ frame'), R.playBtn,
    el('button', { onclick: () => step(1) }, 'frame ▶'), el('button', { onclick: () => seek(nowT() + 1) }, '+1 s'), R.speed,
    el('button', { onclick: () => { if (selTake()) { R.loop = true; seek(selTake().in_s); play(); } } }, 'Play take'), R.loopBtn,
    R.timeLabel);
}

const KEYHELP = el('p', { class: 'muted' }, el('kbd', {}, 'Space'), ' play  ', el('kbd', {}, '←/→'), ' frame  ', el('kbd', {}, 'Shift+←/→'), ' 1 s  ',
  el('kbd', {}, 'I'), '/', el('kbd', {}, 'O'), ' set in/out  ', el('kbd', {}, 'Enter'), ' save take  ', el('kbd', {}, 'Del'), ' delete take  ',
  el('kbd', {}, 'L'), ' loop take  ', el('kbd', {}, 'Esc'), ' deselect (then Enter makes a new take)');

function buildVideoPlayer() {
  R.video = el('video', { src: `/media/${R.cid}/work.mp4`, preload: 'auto', muted: true, playsInline: true });
  R.player = R.video;
  R.video.addEventListener('seeked', draw);
  R.overSel = el('select', { onchange: setOverlaySrc });
  R.overVideo = el('video', { preload: 'auto', muted: true, playsInline: true });
  R.overBox = el('div', { style: 'display:none' }, el('div', { class: 'row' }, el('b', {}, 'GEM-X overlay'), R.overSel), R.overVideo);
  const g1 = newPicoView();
  P.views = P.views.filter(v => v !== g1.view);   // driven by preview.json, not the live socket
  R.view = g1.view;
  R.noPreview = el('div', { class: 'muted' });
  R.g1Source = el('div', {});
  R.g1Box = el('div', { style: 'display:none' }, el('b', {}, 'G1 preview (blue human, orange G1)'), R.g1Source, g1.canvas, R.noPreview);
  const frameCb = (_now, md) => { R.mediaTime = md.mediaTime; R.video.requestVideoFrameCallback(frameCb); };
  if (R.video.requestVideoFrameCallback) R.video.requestVideoFrameCallback(frameCb);
  return el('div', { class: 'panel' }, el('div', { class: 'players' }, el('div', {}, R.video), R.overBox, R.g1Box),
    buildTimeline(), buildControls(), KEYHELP);
}

function buildPicoPlayer() {
  const { canvas, view } = newPicoView();
  P.views = P.views.filter(v => v !== view);      // review views are driven by preview.json, not the live socket
  R.view = view;
  R.player = new ClockPlayer(duration());
  R.noPreview = el('div', { class: 'muted', style: 'margin-top:6px' });
  R.g1Source = el('div', {});
  return el('div', { class: 'panel' }, R.g1Source, canvas, R.noPreview, buildTimeline(), buildControls(), KEYHELP);
}

// ---- player actions
function seek(t) {
  if (!R.player) return;
  R.player.currentTime = Math.max(0, Math.min(duration(), t));
  R.mediaTime = null;
  draw();
}
function step(n) { R.player.pause(); seek((Math.round(nowT() * FPS) + n) / FPS + 0.0005); }
function play() { R.player.play().catch(e => toast(`play: ${e.message}`)); }
function togglePlay() { if (R.player.paused) play(); else R.player.pause(); }

function selectTake(tid, jump = true) {
  R.sel = tid; R.markIn = R.markOut = null; R.takesSig = '';
  if (jump && selTake()) seek(selTake().in_s);
  renderTakes(); syncPanels();
}

async function saveMarks() {
  const sel = selTake();
  await act(async () => {
    if (sel) {
      const body = {};
      if (R.markIn != null) body.in_s = R.markIn;
      if (R.markOut != null) body.out_s = R.markOut;
      if (!Object.keys(body).length) { toast('press I and/or O to move the selected take, or Esc to start a new one'); return; }
      await api('PATCH', `/api/captures/${R.cid}/takes/${sel.take_id}`, body);
    } else {
      if (R.markIn == null || R.markOut == null) { toast('set both in (I) and out (O) first'); return; }
      const t = await api('POST', `/api/captures/${R.cid}/takes`, { in_s: R.markIn, out_s: R.markOut });
      R.sel = t.take_id;
    }
    R.markIn = R.markOut = null;
    await refreshReview();
  });
}

async function deleteSel() {
  const t = selTake();
  if (!t || (t.processing && !confirm(`Delete ${t.take_id} and its processed data?`))) return;
  await act(async () => { await api('DELETE', `/api/captures/${R.cid}/takes/${t.take_id}`); R.sel = null; await refreshReview(); });
}

// ---- timeline
const verdictColor = v => getComputedStyle(document.documentElement).getPropertyValue({ pending: '--pending', keep: '--ok', redo: '--warn', discard: '--bad' }[v]).trim();

function draw() {
  if (S.tab !== 'review' || !R.player || !R.tl) return;
  R.player.advance && R.player.advance();
  const t = nowT(), sel = selTake();
  if (R.loop && sel && !R.player.paused && t >= sel.out_s) seek(sel.in_s);
  R.timeLabel.textContent = `${fmtTime(t)}  ${fmtFrame(t)}  / ${fmtTime(duration())}` +
    (R.markIn != null ? `  in ${fmtTime(R.markIn)}` : '') + (R.markOut != null ? `  out ${fmtTime(R.markOut)}` : '');
  R.playBtn.textContent = R.player.paused ? 'Play' : 'Pause';
  R.loopBtn.className = R.loop ? 'primary' : '';
  drawTimeline(t);
  if (R.meta.kind !== 'pico') syncOverlay(t);
  drawPreview(t);
}

function drawTimeline(t) {
  const cv = R.tl, dpr = window.devicePixelRatio || 1;
  const w = Math.round(cv.clientWidth * dpr), h = Math.round(cv.clientHeight * dpr);
  if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; }
  const ctx = cv.getContext('2d'), dur = duration() || 1, X = s => (s / dur) * w;
  const css = getComputedStyle(document.documentElement);
  ctx.clearRect(0, 0, w, h);
  ctx.fillStyle = css.getPropertyValue('--line'); ctx.fillRect(0, h * 0.4, w, h * 0.2);
  for (const tk of R.takes) {
    const d = R.dragVals && R.dragVals.take_id === tk.take_id ? R.dragVals : tk;
    ctx.fillStyle = verdictColor(tk.verdict);
    ctx.globalAlpha = 0.75;
    ctx.fillRect(X(d.in_s), h * 0.15, Math.max(2, X(d.out_s) - X(d.in_s)), h * 0.7);
    ctx.globalAlpha = 1;
    if (tk.take_id === R.sel) { ctx.strokeStyle = css.getPropertyValue('--fg'); ctx.lineWidth = 2 * dpr; ctx.strokeRect(X(d.in_s), h * 0.15, X(d.out_s) - X(d.in_s), h * 0.7); }
    ctx.fillStyle = css.getPropertyValue('--fg'); ctx.font = `${10 * dpr}px sans-serif`;
    ctx.fillText(tk.take_id, X(d.in_s) + 3 * dpr, h * 0.15 + 11 * dpr);
  }
  ctx.setLineDash([4 * dpr, 3 * dpr]); ctx.strokeStyle = css.getPropertyValue('--accent'); ctx.lineWidth = 2 * dpr;
  for (const m of [R.markIn, R.markOut]) if (m != null) { ctx.beginPath(); ctx.moveTo(X(m), 0); ctx.lineTo(X(m), h); ctx.stroke(); }
  ctx.setLineDash([]);
  ctx.strokeStyle = '#e11'; ctx.lineWidth = 2 * dpr;
  ctx.beginPath(); ctx.moveTo(X(t), 0); ctx.lineTo(X(t), h); ctx.stroke();
}

function tlTime(e) { const r = R.tl.getBoundingClientRect(); return Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * duration(); }
function edgeAt(e) {
  const r = R.tl.getBoundingClientRect(), px = 6 / r.width * duration();
  const t = tlTime(e), order = [...R.takes].sort(a => (a.take_id === R.sel ? -1 : 1));
  for (const tk of order) {
    if (Math.abs(t - tk.in_s) <= px) return { take: tk, edge: 'in_s' };
    if (Math.abs(t - tk.out_s) <= px) return { take: tk, edge: 'out_s' };
  }
  return null;
}
function tlDown(e) {
  R.tl.setPointerCapture(e.pointerId);
  const hit = edgeAt(e);
  if (hit) {
    if (R.sel !== hit.take.take_id) selectTake(hit.take.take_id, false);
    R.drag = { ...hit }; R.dragVals = { take_id: hit.take.take_id, in_s: hit.take.in_s, out_s: hit.take.out_s };
    return;
  }
  const t = tlTime(e), inBar = R.takes.find(k => t >= k.in_s && t <= k.out_s);
  if (inBar && e.offsetY > R.tl.clientHeight / 2) selectTake(inBar.take_id, false);
  R.drag = { seek: true };
  seek(t);
}
function tlMove(e) {
  if (!R.drag) { R.tl.style.cursor = edgeAt(e) ? 'ew-resize' : 'pointer'; return; }
  const t = tlTime(e);
  if (R.drag.seek) seek(t);
  else {
    const v = R.dragVals, min = 1 / FPS;
    if (R.drag.edge === 'in_s') v.in_s = Math.max(0, Math.min(t, v.out_s - min));
    else v.out_s = Math.min(duration(), Math.max(t, v.in_s + min));
  }
}
async function tlUp() {
  const d = R.drag, v = R.dragVals;
  R.drag = R.dragVals = null;
  if (d && !d.seek) await act(async () => {
    await api('PATCH', `/api/captures/${R.cid}/takes/${v.take_id}`, { in_s: +v.in_s.toFixed(4), out_s: +v.out_s.toFixed(4) });
    await refreshReview();
  });
}

// ---- GEM-X overlay and PICO preview
function syncPanels() {
  if (!R.player || !R.meta) return;
  const tk = selTake(), p = tk && tk.processing;
  loadPreview(tk); renderReport(tk);
  if (R.meta.kind === 'pico') return;
  const done = p && p.state === 'done' && (p.overlays || []).length;
  R.overBox.style.display = R.g1Box.style.display = done ? '' : 'none';
  if (!done) { R.overKey = ''; return; }
  R.view.resize && R.view.resize();
  const key = `${tk.take_id}:${p.overlays.join()}:${p.finished}`;
  if (R.overKey === key) return;
  R.overKey = key;
  R.overSel.replaceChildren(...p.overlays.map(o => el('option', { value: o }, o.split('/').pop().replace(/\.mp4$/, ''))));
  setOverlaySrc();
}

function setOverlaySrc() {   // ?v= so a reprocessed take never shows the browser's cached old overlay
  const p = selTake() && selTake().processing;
  R.overVideo.src = `/media/${R.cid}/takes/${R.sel}/${R.overSel.value}?v=${Math.round((p && p.finished) || 0)}`;
}

function syncOverlay(t) {
  const tk = selTake(), p = tk && tk.processing;
  if (!p || p.state !== 'done' || R.overBox.style.display === 'none') return;
  const o = R.overVideo, target = Math.max(0, t - (p.clip_start_s || 0));
  if (R.player.paused) { if (!o.paused) o.pause(); if (Math.abs(o.currentTime - target) > 0.5 / FPS) o.currentTime = target; return; }
  o.playbackRate = R.player.playbackRate;
  if (Math.abs(o.currentTime - target) > 0.1) o.currentTime = target;
  if (o.paused) o.play().catch(() => { /* autoplay refusal: the overlay just stays on its frame */ });
}

async function loadPreview(tk) {
  const p = tk && tk.processing;
  const key = p && p.state === 'done' && p.preview ? `${R.cid}:${tk.take_id}:${p.finished}:${(tk.g1clip || {}).state}` : '';
  if (key === R.previewKey) return;
  R.previewKey = key; R.preview = null; R.lastIdx = -1;
  R.view.setFrame({});
  if (!key) return;
  const j = await act(() => api('GET', `/api/captures/${R.cid}/takes/${tk.take_id}/preview`));
  if (!j || R.previewKey !== key) return;
  R.preview = j;
  R.view.setSkeletons({ human: { parents: j.human_parents, color: '#2563eb', offset: [0, -0.6, 0], label: 'human' },
                        g1: { parents: j.g1_parents, color: '#ea7a12', offset: [0, 0.6, 0], label: 'G1' } });
}

function drawPreview(t) {
  const j = R.preview, tk = selTake();
  const p = tk && tk.processing;
  R.noPreview.textContent = !tk ? 'Select a take.' : j ? (p.stale ? 'Take edited since processing: process again.' : '')
    : p && BUSY.includes(p.state) ? 'Building the preview…'
    : p && p.preview_error ? `G1 preview failed: ${p.preview_error}` : 'Process to build the preview.';
  if (R.g1Source) renderG1Source(j, tk);
  if (!j) return;
  const idx = Math.max(0, Math.min(j.human.length - 1, Math.round((t - j.from) * j.fps)));
  if (idx !== R.lastIdx) { R.lastIdx = idx; R.view.setFrame({ human: j.human[idx], g1: j.g1[idx] }); }
}

// Which G1 motion is drawn: the clip the policy gets, or the quick estimate made while processing.
function renderG1Source(j, tk) {
  const c = (tk && tk.g1clip) || {};
  const why = c.error ? c.error.trim().split('\n').pop() : '';
  const [text, cls] = !j ? ['', ''] : j.g1_source === 'clip'
    ? [`Orange is the clip the policy gets.${(c.warnings || []).map(w => ` Warning: ${w}.`).join('')}`, (c.warnings || []).length ? 'dirty' : 'muted']
    : ['queued', 'running'].includes(c.state) ? ['Quick estimate. Building the clip the policy gets…', 'v-redo']
    : c.state === 'failed' ? [`Quick estimate only: building the clip failed: ${why}`, 'dirty']
    : ['Quick estimate, NOT the clip the policy gets. Press Reprocess to build the clip.', 'v-redo'];
  if (R.g1Source.textContent !== text) { R.g1Source.textContent = text; R.g1Source.className = cls; }
}

function renderReport(tk) {
  const rep = tk && ((tk.processing && tk.processing.report) || tk.report);
  R.report.style.display = rep ? '' : 'none';
  if (!rep) return;
  const limits = Object.entries(rep.limit_s || {});
  const gaps = rep.gaps || [], gapS = gaps.reduce((s, [a, b]) => s + b - a, 0);
  R.report.replaceChildren(el('h3', {}, `Report for ${tk.take_id}`),
    el('div', {}, limits.length ? limits.map(([k, s]) => `${k} at its joint limit ${s} s`).join(' · ') : 'no joint-limit time'),
    el('div', {}, gaps.length ? `tracking gaps: ${gaps.length} (${gapS.toFixed(1)} s total)` : 'no tracking gaps'),
    ...(rep.missing_frames ? [el('div', {}, `${rep.missing_frames} frames without body data`)] : []));
}

// ---- takes table
function procText(p) {
  if (!p) return '';
  const s = { queued: 'queued', running: 'running', done: 'done', failed: `failed: ${p.error || ''}`,
    waiting_gpu: `waiting for GPU (free ${p.gpu_free_mb} MB, need ${p.gpu_needed_mb} MB)` }[p.state] || p.state;
  return el('span', { class: p.state === 'failed' ? 'dirty' : p.stale ? 'v-redo' : '' }, p.stale ? `${s}, stale after edit` : s);
}

function renderTakes() {
  const patch = (tid, body) => act(async () => { await api('PATCH', `/api/captures/${R.cid}/takes/${tid}`, body); await refreshReview(); });
  const cats = S.server ? S.server.categories : [];
  R.tbody.replaceChildren(...R.takes.map((t, i) => {
    const busy = t.processing && BUSY.includes(t.processing.state);
    const sel = (opts, cur, field, conv) => el('select', { onchange: e => patch(t.take_id, { [field]: conv(e.target.value) }) },
      ...opts.map(([v, l]) => el('option', { value: v, selected: String(v) === String(cur) }, l)));
    return el('tr', { class: t.take_id === R.sel ? 'sel' : '', onclick: e => { if (!e.target.closest('select,input,button')) selectTake(t.take_id); } },
      el('td', {}, i + 1), el('td', {}, t.take_id, el('small', { class: 'muted' }, ` ${t.origin}`)),
      el('td', { class: 'time' }, fmtTime(t.in_s)), el('td', { class: 'time' }, fmtTime(t.out_s)),
      el('td', { class: 'time' }, `${(t.out_s - t.in_s).toFixed(2)}s`),
      el('td', {}, el('input', { value: t.label, size: 16, placeholder: 'what happens', onchange: e => patch(t.take_id, { label: e.target.value }) })),
      el('td', {}, el('input', { value: t.instruction || '', size: 24, placeholder: 'what the robot is asked to do', onchange: e => patch(t.take_id, { instruction: e.target.value }) })),
      el('td', {}, sel([['', '—'], ...cats.map(c => [c, c])], t.category, 'category', v => v)),
      el('td', {}, sel([['', '—'], ...DIFFICULTIES], t.difficulty_scale === 10 ? t.difficulty ?? '' : '', 'difficulty', v => (v === '' ? null : +v))),
      el('td', { class: 'verdicts' }, ...VERDICTS.map(v => el('button', { class: `${v}${t.verdict === v ? ' on' : ''}`, onclick: () => patch(t.take_id, { verdict: v }) }, v))),
      el('td', {}, el('button', { disabled: busy, onclick: () => act(async () => { await api('POST', `/api/captures/${R.cid}/takes/${t.take_id}/process`); await refreshReview(); }) },
        t.processing && t.processing.state === 'done' ? 'Reprocess' : 'Process')),
      el('td', {}, procText(t.processing)),
      el('td', {}, el('button', { onclick: () => { selectTake(t.take_id); R.loop = true; if (R.player) play(); } }, 'Play take')));
  }));
}

// ------------------------------------------------------------------ keyboard
document.addEventListener('keydown', e => {
  if (e.target.closest('input,select,textarea') || e.ctrlKey || e.metaKey || e.altKey) return;
  const k = e.key;
  if (S.tab === 'capture' && S.kind === 'video') {
    if (k === 's' || k === 'S') markIn();
    if (k === 'e' || k === 'E') markOut();
    return;
  }
  if (S.tab !== 'review' || !R.player) return;
  const keys = {
    ' ': togglePlay, ArrowLeft: () => (e.shiftKey ? seek(nowT() - 1) : step(-1)), ArrowRight: () => (e.shiftKey ? seek(nowT() + 1) : step(1)),
    i: () => { R.markIn = snap(nowT()); }, o: () => { R.markOut = snap(nowT()); }, Enter: saveMarks, Delete: deleteSel,
    l: () => { R.loop = !R.loop; }, Escape: () => selectTake(null, false),
  };
  const fn = keys[k.length === 1 ? k.toLowerCase() : k];
  if (fn) { e.preventDefault(); fn(); }
});

// ------------------------------------------------------------------ Library
let libTimer = null;

// The G1 joint clips of a capture's approved takes (built in the background; every G1-clip controller gets them).
function clipCell(c) {
  const clips = c.clips;
  if (!clips || !clips.length) return el('td', {});
  const count = s => clips.filter(x => x.state === s).length;
  const building = count('queued') + count('running');
  const parts = [`${count('done')}/${clips.length} ready`];
  if (building) parts.push(`${building} building`);
  if (count('failed')) parts.push(`${count('failed')} failed`);
  const notes = clips.flatMap(x => (x.error ? [`${x.take_id}: ${x.error.trim().split('\n').pop()}`] : (x.warnings || []).map(w => `${x.take_id}: ${w}`)));
  const retry = count('none') + count('failed') > 0;
  return el('td', {}, parts.join(', '),
    retry && el('button', { onclick: () => act(async () => { await api('POST', `/api/captures/${c.capture_id}/clips`); loadLibrary(); }) },
      count('failed') ? 'Retry' : 'Build'),
    ...notes.map(n => el('div', { class: 'muted' }, n)));
}

async function deleteCapture(c) {
  const takes = c.n_takes ? `${c.n_takes} take(s), ${c.n_keep} kept` : 'no takes';
  const approved = c.approved_by ? '\nIt has APPROVED takes: they will disappear from Rollout.' : '';
  if (!confirm(`Delete the whole recording ${c.capture_id}?\n${takes}.${approved}\n\nIt is moved to the .trash folder inside the data folder.`)) return;
  await act(async () => {
    await api('DELETE', `/api/captures/${c.capture_id}`);
    if (R.cid === c.capture_id) Object.assign(R, { cid: null, meta: null, sel: null, built: null });
    toast(`deleted ${c.capture_id}`, true);
    loadLibrary();
  });
}

async function loadLibrary() {
  clearTimeout(libTimer);
  const caps = await act(() => api('GET', '/api/captures'));
  if (!caps) return;
  const root = $('#tab-library');
  root.replaceChildren(el('div', { class: 'panel' }, el('button', { onclick: loadLibrary }, 'Refresh'),
    el('table', {}, el('thead', {}, el('tr', {}, ...['capture', 'kind', 'created', 'operator', 'state', 'takes', 'keep', 'approved', 'G1 clip', ''].map(h => el('th', {}, h)))),
      el('tbody', {}, ...caps.map(c => el('tr', {},
        el('td', {}, el('a', { href: '#', onclick: e => { e.preventDefault(); openReview(c.capture_id); } }, c.capture_id)),
        el('td', {}, c.kind), el('td', {}, new Date(c.created * 1000).toLocaleString()), el('td', {}, c.operator), el('td', {}, c.state),
        el('td', {}, c.n_takes), el('td', {}, c.n_keep),
        el('td', {}, c.approved_by ? `${c.approved_takes.length} by ${c.approved_by}` : ''),
        clipCell(c),
        el('td', {}, el('button', { disabled: !c.n_keep, onclick: () => act(async () => {
          const m = await api('POST', `/api/captures/${c.capture_id}/approve`, { operator: operator() });
          toast(`submitted ${m.approved_takes.length} take(s) of ${c.capture_id}`, true);
          loadLibrary();
        }) }, 'Approve kept takes'), ' ',
          el('button', { class: 'danger', onclick: () => deleteCapture(c) }, 'Delete'))))))));
  if (S.tab === 'library' && caps.some(c => (c.clips || []).some(x => x.state === 'queued' || x.state === 'running')))
    libTimer = setTimeout(() => { if (S.tab === 'library') loadLibrary(); }, 3000);
}

// ------------------------------------------------------------------ start
function init() {
  $('#operator').value = store.get('g1.operator', '');
  $('#operator').addEventListener('change', e => store.set('g1.operator', e.target.value.trim()));
  S.kind = store.get('g1.kind', 'pico');
  document.querySelectorAll('#tabs button').forEach(b => b.addEventListener('click', () => showTab(b.dataset.tab)));
  buildPreflight();
  buildCapture();
  document.querySelector(`input[name=kind][value=${S.kind}]`).checked = true;
  refreshState().then(() => {
    if (!$('#operator').value && S.server.operator) $('#operator').value = S.server.operator;
  });
  setInterval(refreshState, 3000);
  setInterval(refreshPreflight, 1500);
  setInterval(() => {
    if (S.tab !== 'review' || !R.cid || !R.meta) return;
    if (['normalizing', 'recording'].includes(R.meta.state) || R.takes.some(t => (t.processing && BUSY.includes(t.processing.state)) || (t.g1clip && ['queued', 'running'].includes(t.g1clip.state)))) refreshReview();
  }, 2000);
  const tick = () => { draw(); requestAnimationFrame(tick); };
  requestAnimationFrame(tick);
  connectPico();
  roInit();
  showTab(store.get('g1.tab', 'preflight'));
}
init();
