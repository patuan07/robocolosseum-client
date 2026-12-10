// Rollout tab: blind A/B of whole-body controllers, laid out like the RoboColosseum eval station: set up, run Policy A,
// run Policy B, score both, then see who was who. Loaded before app.js (uses its helpers).
// The server never sends controller names before the result is saved. st.robot is null in the simulator tab, 'real' for
// the G1 and 'sim' for practising the same steps: then a person arms, engages and releases the robot by hand.
'use strict';

const RO = { st: null, ws: null, setup: null, built: null, ui: null, offline: false, choice: null };
const MOVING = ['resetting', 'engaging', 'starting', 'running', 'frozen', 'ending', 'releasing'];
const CHECKLIST = [
  'The lab lead has given an explicit OK for this session.',
  'A second person holds the physical e-stop (it works without this page and this PC).',
  'The robot hangs from the gantry with its feet on the floor and the rope just slack.',
  'Nobody and nothing is within reach of the robot.',
  'Somebody is ready to take its weight: it goes limp while the policy is being loaded.'];
const robotMode = () => !!(RO.st && RO.st.robot);
const killHelp = () => robotMode()
  ? 'USE THE REMOTE E-STOP. In a terminal in sonic-workspace: bash scripts/g1_kill.sh'
  : 'In a terminal in sonic-workspace: bash scripts/teleop.sh down';
// the three things an evaluator needs to know: Default pose -> Rolling policy -> Done
const STEPS = ['Default pose', 'Start pose', 'Rolling policy', 'Done'];
const FACTOR_NAMES = [['speed', 'Speed'], ['smoothness', 'Smoothness'], ['safety', 'Safety'], ['precision', 'Precision']];
const SCALE = [['A2', 'A better', 'sa'], ['A1', 'A slightly better', 'sa'], ['tie', 'Tie', 'mid'], ['B1', 'B slightly better', 'sb'], ['B2', 'B better', 'sb']];
const DIFFICULTIES = Array.from({ length: 10 }, (_, i) => [i + 1, String(i + 1)]);

const roCmd = (name, body) => act(async () => roRender(await api('POST', `/api/rollout/${name}`, body)));

// STOP goes both ways at once: the socket cannot queue behind slow requests, the POST works if the socket is down.
function roStop() {
  roModalClose();
  if (RO.ws && RO.ws.readyState === 1) RO.ws.send(JSON.stringify({ type: 'stop' }));
  fetch('/api/rollout/stop', { method: 'POST', keepalive: true }).then(r => r.json()).then(j => {
    if (j.stopped && !j.confirmed) toast(`STOP NOT CONFIRMED. ${killHelp()}`);
  }).catch(() => toast(`STOP could not reach the station. ${killHelp()}`));
}

function roConnect() {
  const ws = new WebSocket(`ws://${location.host}/ws/rollout`);
  RO.ws = ws;
  ws.onopen = () => { RO.offline = false; };
  ws.onmessage = m => roRender(JSON.parse(m.data));
  ws.onclose = () => { RO.offline = true; roBanners(); if (RO.st) roDock(); setTimeout(roConnect, 1000); };
}

async function roShow() {
  const j = await act(() => api('GET', '/api/rollout/setup'));
  if (!j) return;
  RO.setup = j;
  RO.built = null;
  if (RO.st) roRender(RO.st);
}

function roStopButton() {
  const b = $('#estop');
  const st = RO.st;
  const open = st && st.session && st.session.phase === 'open';
  b.hidden = !(st && (st.active || (S.tab === 'rollout' && open)));
  b.classList.toggle('live', !!(st && st.active));
}

function roBanners() {
  const st = RO.st, list = [];
  if (RO.offline) list.push(['bad', 'Lost the station. A run in progress freezes by itself after a few seconds.']);
  if (st && st.stop_failed) list.push(['bad', `STOP NOT CONFIRMED: the controller is still running. ${killHelp()}`]);
  if (st && st.robot === 'real') list.push(['bad', 'REAL ROBOT: the buttons on this tab move the G1. The red STOP button is not an e-stop.']);
  if (st && st.robot === 'sim') list.push(['warn', 'PRACTICE: the real-robot steps, run in the simulator. Nothing reaches the G1.']);
  if (st && st.mock) list.push(['warn', 'MOCK: no robot and no simulator. For UI development only; results mean nothing.']);
  const dry = st && st.session ? st.session.dry_run : RO.setup && RO.setup.dry_run;
  if (dry) list.push(['warn', 'DRY RUN: only one controller is available, so A and B are the SAME controller. This is not a comparison.']);
  const box = $('#ro-banners');
  const key = JSON.stringify(list);
  if (box.dataset.key !== key) { box.dataset.key = key; box.replaceChildren(...list.map(([c, t]) => el('div', { class: `notice ${c}` }, t))); }
}

function roRender(st) {
  const before = RO.st && RO.st.session;
  RO.st = st;
  roStopButton();
  roBanners();
  roDock();
  if (st.robot === 'real') {                          // the header must never claim "simulator only" now
    $('.modebar').textContent = 'REAL ROBOT – the Rollout tab can move the G1';
    $('.hero-rollout p').textContent = 'Watch the motion, run Policy A then Policy B on the G1, score both, then see who was who.';
  }
  if (S.tab !== 'rollout') return;
  const s = st.session;
  if (before && before.phase === 'open' && s && s.phase !== 'open') RO.built = null;
  const key = s && (s.phase === 'open' || s.phase === 'saved') && RO.dismissed !== s.id ? `${s.id}:${s.phase}` : 'setup';
  if (key !== RO.built) {
    if (key === 'setup' && !RO.setup) return;
    RO.built = key;
    RO.ui = null;
    roModalClose();
    $('#ro-body').replaceChildren(...(key === 'setup' ? roBuildSetup() : s.phase === 'saved' ? roBuildReveal(s) : roBuildSession(s)));
  }
  if (RO.ui) roUpdate(s);
  roCheckReleaseAsk();
}

// ------------------------------------------------------------------ the dock: on screen at every step of an evaluation
// The robot camera and, while a policy holds the robot, the button that releases it.
function roDock() {
  const st = RO.st, dock = $('#ro-dock');
  if (!RO.dock) {
    const d = RO.dock = { camera: null, state: el('div', {}), why: el('div', { class: 'muted' }),
      release: el('button', { class: 'big wide release', onclick: roAskRelease }, 'Release robot…') };
    d.held = el('div', { class: 'panel held', hidden: true }, d.state, d.release, d.why);
    dock.append(d.held);
  }
  const d = RO.dock;
  if (st.camera && !d.camera) dock.prepend(d.camera = roCameraPanel());
  const held = robotMode() && (st.held || st.releasing);
  d.held.hidden = !held;
  const why = held ? roNoRelease() : '';
  d.state.textContent = st.releasing ? 'Releasing the robot…' : 'A policy program is up on the robot.';
  d.release.disabled = !!why;
  d.why.textContent = why || 'Use it when the robot has fallen or cannot get up. Support it first: it sags.';
  $('#ro-wrap').classList.toggle('docked', !!(st.camera || held));
  dock.style.top = `${$('header').offsetHeight + 10}px`;
  roCameraState();
}

// '' if Release is possible now, else why not (the station refuses the same cases)
function roNoRelease() {
  if (RO.offline) return 'The station is not answering. Use the e-stop.';
  if (RO.st.releasing) return 'Keep the robot supported.';
  const s = RO.st.session;
  const state = s && s.phase === 'open' && s.current ? s.sides[s.current].state : 'idle';
  if (['idle', 'check', 'ready', 'done', 'error', 'resetting'].includes(state)) return '';
  return state === 'frozen' ? 'End the run first, or press STOP.' : 'The robot is moving. STOP works at any moment.';
}

function roAskRelease() {
  const s = RO.st.session;
  const loading = !!(s && s.phase === 'open' && s.current && s.sides[s.current].state === 'resetting');
  roModal(null, 'release', 'Is the robot supported?',
    [el('p', {}, 'The policy is switched off and the joints are damped: the robot sags. Take its weight on the gantry first.'),
      loading ? el('p', {}, 'The next policy is still loading: releasing now uses STOP, and that run has to be set up again.') : null].filter(Boolean),
    roGo('It is supported: release', () => roPost('release')));
}

function roCheckReleaseAsk() {
  if (RO.modal && RO.modal.dataset.state === 'release' && (!RO.st.held || roNoRelease())) roModalClose();
}

// ------------------------------------------------------------------ the take: what the policies are asked to do
function roTakeVideos(take) {
  const box = el('div', { class: 'players' });
  const add = (title, video) => box.append(el('div', {}, el('div', { class: 'eyebrow' }, title), video));
  if (take.kind !== 'pico') {
    const v = el('video', { controls: true, muted: true, playsInline: true, preload: 'metadata',
      src: `/media/${take.capture_id}/work.mp4#t=${take.in_s},${take.out_s}` });
    // keep playback inside the approved part of the recording
    v.addEventListener('play', () => { if (v.currentTime < take.in_s - 0.05 || v.currentTime >= take.out_s - 0.05) v.currentTime = take.in_s; });
    v.addEventListener('timeupdate', () => { if (!v.paused && v.currentTime >= take.out_s) v.pause(); });
    add('Video of the motion', v);
  }
  const wait = el('div', { class: 'muted' }, 'Preparing the preview…');
  const ref = el('video', { controls: true, muted: true, playsInline: true, preload: 'auto',
    src: `/api/rollout/reference?capture_id=${encodeURIComponent(take.capture_id)}&take_id=${encodeURIComponent(take.take_id)}` });
  ref.addEventListener('loadeddata', () => wait.remove());
  ref.addEventListener('error', () => { wait.textContent = 'No preview of the robot motion for this take.'; ref.remove(); });
  add('What the robot is asked to do', el('div', {}, ref, wait));
  return box;
}

// ------------------------------------------------------------------ the camera that films the robot
// Live view beside every step. No picture means a warning in its place, never a frozen or empty frame.
function roCameraPanel() {
  if (!RO.st || !RO.st.camera) return null;
  const c = RO.cam = { img: el('img', { class: 'camfeed', alt: 'Live view of the robot camera', hidden: true }),
    warn: el('div', { class: 'notice bad', hidden: true }), badge: el('span', { class: 'recbadge', hidden: true }, '● REC') };
  return el('div', { class: 'panel camera' }, el('div', { class: 'cardhead' }, el('h3', {}, 'Robot camera'), c.badge), c.img, c.warn);
}

function roCameraState() {
  const cam = RO.st && RO.st.camera, c = RO.cam;
  if (!cam) return;
  const ok = cam.ok && !RO.offline;
  if (c) {
    c.img.hidden = !(ok && c.img.src);
    c.badge.hidden = !(ok && cam.recording);
    c.warn.hidden = ok;
    c.warn.textContent = ok ? '' : `NO CAMERA: ${RO.offline ? 'the station is not answering' : cam.error}. Runs are NOT being recorded.`;
  }
  const q = RO.startAsk;                                 // the "about to move" question says so too
  if (q) {
    q.warn.hidden = ok;
    q.warn.textContent = ok ? '' : `NO CAMERA: ${cam.error}. This run will NOT be recorded.`;
    q.go.textContent = ok ? q.label : `${q.label} without video`;
  }
}

async function roCameraLoop() {
  const c = RO.cam;
  let wait = 500;
  if (c && c.img.isConnected && S.tab === 'rollout' && !document.hidden && RO.st.camera && RO.st.camera.ok) {
    try {
      const r = await fetch('/api/camera/frame', { cache: 'no-store' });
      if (r.ok) {
        const old = c.img.src;
        c.img.src = URL.createObjectURL(await r.blob());
        if (old.startsWith('blob:')) URL.revokeObjectURL(old);
        c.img.hidden = false;
        wait = 66;
      }
    } catch (e) { /* the state socket reports a station that is gone */ }
  }
  setTimeout(roCameraLoop, wait);
}

// Save the scores, then start the suggested evaluation and get its Policy A ready, in one press.
// RO.last carries the names just revealed onto the next evaluation's screen.
async function roSubmitAndNext(body) {
  const saved = await api('POST', '/api/rollout/score', body);
  const s = saved.session;
  RO.last = { id: s.id, reveal: s.reveal };
  unSavedNotice(s);
  try {
    const j = await api('GET', '/api/rollout/setup');
    const take = j.takes.find(t => !t.why && j.suggested && t.capture_id === j.suggested[0] && t.take_id === j.suggested[1]);
    if (!take || take.difficulty === null) {              // the difficulty is only ever rated by a person
      RO.last.why = take ? 'Saved. The next motion has no difficulty rating yet: press Next evaluation and rate it.'
        : 'Saved. No motion is ready for another evaluation.';
      return;
    }
    RO.choice = null;
    const st = await api('POST', '/api/rollout/new', { capture_id: take.capture_id, take_id: take.take_id, input: j.input, operator: operator() });
    roRender(st);
    // a limp robot is never set up without the checklist
    if (!robotMode() || st.held) roRender(await api('POST', '/api/rollout/reset', { side: 'A', ack: true }));
  } finally {
    if (RO.st.session && RO.st.session.id === s.id) { RO.built = null; roRender(saved); }
  }
}

// ------------------------------------------------------------------ setup
function roBuildSetup() {
  const j = RO.setup;
  const id = t => `${t.capture_id} ${t.take_id}`;
  const usable = j.takes.filter(t => !t.why);
  const take = usable.find(t => id(t) === RO.choice) || usable.find(t => j.suggested && id(t) === j.suggested.join(' ')) || null;
  const name = t => t.label || `${t.capture_id} ${t.take_id}`;

  const list = j.takes.map(t => el('tr', { class: take && id(t) === id(take) ? 'sel' : '' },
    el('td', {}, name(t)), el('td', {}, `${t.seconds} s`), el('td', {}, `${t.evaluations}× evaluated`),
    el('td', { class: t.warn ? 'dirty' : 'muted' }, t.why || t.warn),
    el('td', {}, el('button', { disabled: !!t.why, onclick: () => { RO.choice = id(t); RO.built = null; roRender(RO.st); } }, 'Choose'))));
  const others = el('details', { class: 'panel' }, el('summary', {}, `Use a different video (${usable.length} ready)`),
    list.length ? el('table', {}, el('tbody', {}, ...list)) : null,
    el('div', { class: 'muted' }, `${j.available} policies available.`), ...j.problems.map(p => el('div', { class: 'dirty' }, p)),
    el('button', { onclick: roShow }, 'Refresh'));

  if (!take) {
    return [el('div', { class: 'panel' }, el('div', { class: 'placeholder' },
      'No take is ready to evaluate. Record one, approve it in Review and let the Library build its G1 clip.')), others];
  }
  // asked before any run is seen, and kept on the take for the next evaluations
  const rate = el('select', { onchange: e => act(async () => {
    await api('PATCH', `/api/captures/${take.capture_id}/takes/${take.take_id}`, { difficulty: e.target.value === '' ? null : +e.target.value });
    RO.choice = id(take);
    await roShow();
  }) }, ...[['', 'Choose…'], ...DIFFICULTIES].map(([v, l]) => el('option', { value: v, selected: String(v) === String(take.difficulty ?? '') }, l)));
  // kept on the take; the page is not rebuilt, so that a click on Start right after typing is not lost
  let saving = null;                                       // Start waits for it
  const ask = el('input', { value: take.instruction || '', style: 'width: 100%', placeholder: 'e.g. Throw two punches with each hand.', onchange: e => {
    RO.choice = id(take);
    take.instruction = e.target.value.trim();
    saving = act(() => api('PATCH', `/api/captures/${take.capture_id}/takes/${take.take_id}`, { instruction: take.instruction }));
  } });
  const go = el('button', { class: 'primary big', disabled: !j.available || take.difficulty === null, onclick: () => act(async () => {
    go.disabled = true;
    RO.last = null;
    try {
      await saving;
      roRender(await api('POST', '/api/rollout/new', { capture_id: take.capture_id, take_id: take.take_id, input: j.input, operator: operator() }));
      if (!robotMode()) roRender(await api('POST', '/api/rollout/reset', { side: 'A' }));   // Policy A gets ready at once
      // a robot is never set up without a person asking for it
    } finally { go.disabled = false; }
  }) }, 'Start evaluation');
  return [el('div', { class: 'grid2' },
    el('div', { class: 'panel' }, el('div', { class: 'eyebrow' }, RO.choice === id(take) ? 'Your choice' : 'Selected for you'),
      el('h3', {}, name(take)), el('div', { class: 'muted' }, `${take.seconds} s · watch it before you start`), roTakeVideos(take)),
    el('div', {}, el('div', { class: 'panel' }, el('h3', {}, 'How it goes'),
      el('ol', {}, el('li', {}, 'Policy A: the robot stands in its default pose, you start it, it ends standing again.'),
        el('li', {}, 'Policy B: the same.'), el('li', {}, 'Score both runs. Only then are the policies named.')),
      robotMode() ? el('p', { class: 'muted' }, 'On the robot you also set up each policy yourself and hand it control. After a run the policy keeps the robot standing and the next one loads by itself; it takes over when you give it control. Release robot is for a fall, or when you are done (support it first).') : null,
      el('p', { class: 'muted' }, robotMode()
        ? 'STOP (Esc) kills the policy and damps the joints: the robot sags. It is not a power cut and not the e-stop.'
        : 'STOP (Esc) cuts the motors and the robot collapses. A fall does not stop a run by itself: you decide.'),
      el('label', {}, 'Task instruction: what is the robot asked to do?'), ask,
      el('label', {}, 'How difficult is this motion for the robot? (1 = very easy, 10 = very hard)'), rate,
      take.difficulty === null ? el('div', { class: 'muted' }, 'Rate it to start the evaluation.') : '',
      go))), others];
}

// ------------------------------------------------------------------ one evaluation: run A, run B, score
function roModalClose() { if (RO.modal) { RO.modal.remove(); RO.modal = null; } RO.startAsk = null; }

// kind: the state the side must stay in for the question to remain valid
function roModal(x, state, title, body, go) {
  roModalClose();
  RO.modal = el('div', { class: 'modal' }, el('div', { class: 'panel' }, x ? el('span', { class: `chip ${x}` }, `Policy ${x}`) : null,
    el('h3', {}, title), ...body,
    el('div', { class: 'actions' }, el('button', { onclick: roModalClose }, 'Back'), go)));
  Object.assign(RO.modal.dataset, { side: x || '', state });
  document.body.append(RO.modal);
}

function roGo(label, fn, disabled) {
  const b = el('button', { class: 'primary big', disabled: !!disabled, onclick: () => act(async () => {
    b.disabled = true;
    roModalClose();
    await fn();
  }) }, label);
  return b;
}

const roPost = async (name, body) => roRender(await api('POST', `/api/rollout/${name}`, body));

function roAskStart(x) {
  const state = RO.st.session.sides[x].state;
  const label = `▶ Start Policy ${x}`;
  const warn = el('div', { class: 'notice bad', hidden: true });
  const go = roGo(label, async () => {
    if (state === 'check') await roPost('confirm');
    await roPost('start');
  });
  roModal(x, state, 'The robot is about to move',
    [el('p', {}, 'Check that it stands in its default pose and that the area around it is clear. Esc stops it.'), warn], go);
  RO.startAsk = { warn, go, label };
  roCameraState();
}

function roAskPrepare(x) {
  if (!robotMode()) return roCmd('reset', { side: x });
  if (RO.st.held) {                                       // the robot stands, held: no checklist, one question
    roModal(x, RO.st.session.sides[x].state, 'Is the robot on its feet?',
      [el('p', {}, `The policy in control keeps holding it while Policy ${x} loads. If it has fallen or cannot get up, go Back and release it instead.`)],
      roGo(`Yes: set up Policy ${x}`, () => roPost('reset', { side: x, ack: true })));
    return;
  }
  const go = roGo(`Set up Policy ${x}`, () => roPost('reset', { side: x, ack: true }), true);
  const boxes = CHECKLIST.map(() => el('input', { type: 'checkbox', onchange: () => { go.disabled = !boxes.every(b => b.checked); } }));
  roModal(x, RO.st.session.sides[x].state, 'Before the robot is touched',
    [...CHECKLIST.map((t, i) => el('label', { class: 'ack' }, boxes[i], el('span', {}, t))),
      el('p', { class: 'muted' }, 'The robot goes limp, then its joints move to the standing pose. The policy is not in control yet.')], go);
}

function roAskEngage(x) {
  if (RO.st.session.sides[x].takeover && RO.st.held) return roCmd('confirm');     // already asked when setting up
  roModal(x, 'check', 'Hand the robot to the policy?',
    [el('p', {}, 'The robot must stand with its feet flat on the floor and the rope just slack. The policy takes the joints and holds the standing pose. If it is hanging in the air it will jerk violently.')],
    roGo(`Give Policy ${x} control`, () => roPost('confirm')));
}

function roBuildSession(s) {
  const u = RO.ui = { scoreOpen: false, shown: null };
  u.timeline = el('div', { class: 'timeline3' });
  u.last = el('div', { class: 'panel center', hidden: true });
  const videos = {};
  for (const x of ['A', 'B']) videos[x] = el('video', { controls: true, muted: true, playsInline: true, hidden: true });
  u.videos = videos;
  u.chip = el('span', { class: 'chip' });
  u.stepper = el('div', { class: 'stepper' }, ...STEPS.map(t => el('div', {}, t)));
  u.headline = el('div', { class: 'title' });
  u.sub = el('div', { class: 'sub' });
  u.progress = el('progress', { max: 1, value: 0 });
  u.note = el('div', { class: 'dirty' });
  const button = (text, cls, onclick) => el('button', { class: cls, onclick }, text);
  u.prepare = button('', 'primary big', () => roAskPrepare(u.shown));
  u.engage = button('', 'primary big', () => roAskEngage(u.shown));
  u.start = button('', 'primary big', () => roAskStart(u.shown));
  u.freeze = button('FREEZE', 'freeze', () => roCmd('freeze'));
  u.resume = button('Resume', 'primary big', () => roCmd('resume'));
  u.end = button('End run (back to default pose)', 'big', () => roCmd('end'));
  u.next = button('Next: get Policy B ready', 'primary big', () => roAskPrepare('B'));
  u.back = button('', '', () => roCmd('unload'));
  u.before = el('div', { class: 'muted', hidden: true });
  u.score = button('Score both runs →', 'primary big', () => { u.scoreOpen = true; roUpdate(RO.st.session); });
  u.again = button('Run this policy again', '', () => {
    if (confirm('Run it again? The recording of this run is replaced.')) { u.scoreOpen = false; roAskPrepare(u.shown); }
  });
  u.status = el('div', { class: 'status' }, u.headline, u.sub, u.progress);
  u.live = el('div', { class: 'panel side' }, el('div', { class: 'cardhead' }, u.chip, u.stepper), u.status, u.note,
    u.before, videos.A, videos.B,
    el('div', { class: 'actions' }, u.again, u.back, u.prepare, u.engage, u.start, u.freeze, u.resume, u.end, u.next, u.score),
    el('div', { class: 'hint' }, robotMode() ? 'STOP (round button or Esc): policy killed, joints damped, the robot sags. For a real emergency use the e-stop.'
      : 'STOP (round button or Esc): motors off, the robot collapses.'));
  u.log = el('div', { class: 'muted' });
  u.runBox = el('div', { class: 'grid2' }, u.live, el('div', {}, el('div', { class: 'panel refs' },
    el('h3', {}, s.take.label || s.take.take_id), roTakeVideos(s.take)),
    el('details', { class: 'panel' }, el('summary', {}, 'What happened (log)'), u.log)));
  u.scoreBox = el('div', { hidden: true });
  u.discard = button('Discard evaluation', 'danger', () => {
    if (confirm('Discard this evaluation? The policies are not revealed.')) roCmd('discard').then(roShow);
  });
  return [u.last, u.timeline, u.runBox, u.scoreBox, el('div', { class: 'foot' }, u.discard)];
}

// Which dot of the stepper is lit. 2.5: the motion is over and Done is not reached yet.
function roStep(r) {
  if (r.state === 'done' || (r.state === 'releasing' && r.outcome)) return 3;
  if (r.state === 'ending' || r.phase === 'return') return 2.5;
  if (r.state === 'running' || r.state === 'frozen') return r.phase === 'motion' ? 2 : 1;
  return r.state === 'starting' ? 1 : 0;
}

// The times shown are of the motion only. Getting into the start pose and returning are not part of it.
function roHeadline(x, r, take) {
  const total = `${take.seconds} s motion`;
  const at = r.phase ? `${r.motion_s.toFixed(1)} s of the ${total}` : '';
  if (robotMode() && r.takeover) {
    if (r.state === 'resetting') return ['Loading the next policy…', 'Nothing moves. Check the robot meanwhile: if it has fallen or cannot get up, support it and press Release robot.', 'count'];
    if (r.state === 'check') return ['Ready to take over', `The previous policy still holds the robot. If it is on its feet, give Policy ${x} control.`, 'saved'];
    if (r.state === 'engaging') return ['Taking over…', `Policy ${x} is taking the standing robot over.`, 'count'];
  }
  if (robotMode()) {
    if (r.state === 'resetting') return ['Setting up…', 'Hold clear: the robot goes limp, then its joints move to standing. This can take up to a minute.', 'count'];
    if (r.state === 'check') return ['Armed', `The policy is NOT in control yet. Put the feet flat on the floor, rope just slack, then give Policy ${x} control.`, 'saved'];
    if (r.state === 'engaging') return ['Handing over…', 'The policy is taking the joints.', 'count'];
    if (r.state === 'ready') return ['Default pose', `Policy ${x} is holding the robot. Press Start when you are.`, 'saved'];
    if (r.state === 'error' && RO.st.held) return ['Could not run', 'A policy still holds the robot. Try again, or support it and press Release robot.', 'rec'];
    if (r.state === 'releasing') return ['Releasing…', 'The joints are damped. Keep the robot supported.', 'count'];
    if (r.state === 'done' && RO.st.held && r.outcome !== 'stopped') {
      const how = r.outcome === 'ended' ? 'You ended the run' : 'Rollout complete';
      return ['Done: the robot is still held', `${how}. On its feet: go straight on. Fallen or stuck: support it and press Release robot.`, 'saved'];
    }
  }
  if (r.state === 'idle') return ['Not ready', 'Get the robot into its default pose first.', ''];
  if (r.state === 'resetting') return ['Loading and getting ready…', 'Loading the policy and moving to the default pose. This can take up to a minute.', 'count'];
  if (r.state === 'check' || r.state === 'ready') return ['Default pose', `Policy ${x} is loaded. Press Start when you are.`, 'saved'];
  if (r.state === 'starting') return ['Starting…', 'The motion has not started yet.', 'count'];
  if (r.state === 'running') {
    if (r.phase === 'approach') return ['Getting into the start pose', `Do not judge yet. The motion starts in ${Math.ceil(r.starts_in_s)} s. The robot may stand still at first.`, 'count'];
    if (r.phase === 'return') return ['Motion over: returning to default pose…', 'Not part of the motion.', 'count'];
    if (r.phase === 'motion') return ['Rolling policy', at, 'rec'];
    return ['Running', '', 'count'];          // no position (yet): claim nothing about the motion
  }
  if (r.state === 'frozen') {
    const where = r.phase === 'motion' ? `At ${at}. ` : r.phase === 'approach' ? 'The motion had not started. ' : '';
    return ['Frozen', `${where}Standing still with the arms held. Resume, or end the run.`, 'frozen'];
  }
  if (r.state === 'ending') return ['Returning to default pose…', 'Not part of the motion.', 'count'];
  if (r.state === 'error') return ['Could not run', 'Press the button to try again.', 'rec'];
  const where = !r.phase ? '' : r.motion_s <= 0 ? ' before the motion started' : ` ${r.motion_s.toFixed(1)} s into the ${total}`;
  if (r.outcome === 'stopped') return ['Stopped', `You stopped the motors${where}.`, 'rec'];
  if (r.outcome === 'failed') return ['Controller exited', `Nothing commands the robot any more. It exited${where}.`, 'rec'];
  const how = r.outcome === 'ended' ? `You ended the run${where}` : 'Rollout complete';
  if (r.video === 'pending') return ['Done', `${how}. Saving the video…`, 'saved'];
  if (r.standing === false) return ['Done: robot is not standing', `${how}, but it did not end on its feet.`, 'rec'];
  return ['Done', r.standing ? `${how}. Back in default pose.` : `${how}.`, 'saved'];
}

function roUpdate(s) {
  const u = RO.ui, rec = s.sides;
  const done = x => rec[x].state === 'done';
  if (!s.scorable) u.scoreOpen = false;
  const x = u.shown = s.current || 'A';
  const r = rec[x];
  const busy = Object.values(rec).some(q => MOVING.includes(q.state) || q.video === 'pending');

  // timeline: Policy A, Policy B, Score
  const items = ['A', 'B'].map(y => [`Policy ${y}`, done(y) ? (rec[y].video === 'failed' ? 'Done, no video' : 'Recorded') : y === x ? roHeadline(y, rec[y], s.take)[0] : 'Waiting',
    done(y) ? 'ok' : y === x && !u.scoreOpen ? 'cur' : '']);
  items.push(['Score', u.scoreOpen ? 'Your turn' : s.scorable ? 'Ready' : 'After both runs', u.scoreOpen ? 'cur' : '']);
  const key = JSON.stringify(items);
  if (u.timeline.dataset.key !== key) {
    u.timeline.dataset.key = key;
    u.timeline.replaceChildren(...items.map(([t, d, c], i) => el('div', { class: `tl ${c}` },
      el('b', { class: 'ico' }, c === 'ok' ? '✓' : String(i + 1)), el('div', {}, el('b', {}, t), el('div', { class: 'muted' }, d)))));
  }

  u.live.className = `panel side ${x}`;
  u.chip.className = `chip ${x}`;
  u.chip.textContent = `Policy ${x}`;
  [...u.stepper.children].forEach((d, i) => { d.className = i === roStep(r) ? 'on' : i < roStep(r) ? 'past' : ''; });
  const [title, sub, cls] = roHeadline(x, r, s.take);
  u.headline.textContent = title;
  u.status.className = `status ${cls}`;
  u.sub.textContent = [sub, r.attempts > 1 ? `attempt ${r.attempts}` : ''].filter(Boolean).join(' · ');
  u.progress.hidden = !(['running', 'frozen'].includes(r.state) && r.phase === 'motion');
  u.progress.value = Math.min(1, (r.motion_s || 0) / Math.max(0.1, s.take.seconds));
  u.note.textContent = r.note;

  u.prepare.hidden = !['idle', 'error'].includes(r.state);
  u.prepare.textContent = r.state === 'error' ? 'Try again' : `Get Policy ${x} ready`;
  const wait = busy || RO.st.releasing;
  u.prepare.disabled = wait;
  u.engage.hidden = !(robotMode() && r.state === 'check');
  u.engage.textContent = `Give Policy ${x} control`;
  u.start.hidden = !(r.state === 'ready' || (r.state === 'check' && !robotMode()));
  u.start.textContent = `▶ Start Policy ${x}`;
  u.discard.disabled = RO.st.releasing || Object.values(rec).some(q => MOVING.includes(q.state));
  // a question that no longer matches what the robot is doing is withdrawn
  if (RO.modal && RO.modal.dataset.state !== 'release') {
    const m = RO.modal.dataset;
    const q = rec[m.side];
    if (q.state !== m.state || (m.side !== x && !(m.side === 'B' && done('A')))) roModalClose();
  }
  u.freeze.hidden = r.state !== 'running';
  u.resume.hidden = u.end.hidden = r.state !== 'frozen';
  u.next.hidden = !(x === 'A' && done('A') && !done('B'));
  u.next.disabled = wait;
  u.next.textContent = r.video === 'pending' ? 'Saving the video…' : 'Next: get Policy B ready';
  u.score.hidden = !(done('A') && done('B'));
  u.score.disabled = !s.scorable;
  u.again.hidden = !done(x);
  u.again.disabled = wait;

  // while the next policy loads: the finished run stays watchable, and can be gone back to
  const prev = x === 'A' ? 'B' : 'A';
  const waiting = robotMode() && r.takeover && RO.st.held && done(prev) && ['resetting', 'check', 'error'].includes(r.state);
  const last = RO.last && RO.last.id !== s.id ? RO.last.reveal : null;
  u.last.hidden = !last;
  u.last.textContent = last ? `Last evaluation saved: Policy A was ${last.A}, Policy B was ${last.B}.` : '';
  u.back.hidden = !waiting;
  u.live.classList.toggle('waiting', waiting);              // a smaller video, so that Give control stays on screen
  u.back.disabled = !!RO.st.releasing;
  u.back.textContent = `← Back to Policy ${prev}`;
  u.before.hidden = !(waiting && rec[prev].video === 'ready');
  u.before.textContent = `Policy ${prev}'s run:`;

  for (const y of ['A', 'B']) {
    const v = u.videos[y], q = rec[y];
    const src = q.video === 'ready' ? `/api/rollout/video/${y}?v=${s.id}-${q.attempts}` : '';
    if (v.dataset.src !== src) { v.dataset.src = src; if (src) v.src = src; else v.removeAttribute('src'); }
    v.hidden = !(src && done(y) && (y === x || (waiting && y === prev)));
  }
  const lines = s.interventions.map(i =>
    `${new Date(i.wall * 1000).toLocaleTimeString()}  ${i.side}  ${i.action}${i.t_run != null ? `, ${i.t_run.toFixed(1)} s after Start` : ''}`);
  if (u.log.textContent !== lines.join('')) u.log.replaceChildren(...lines.map(t => el('div', {}, t)));

  u.runBox.hidden = u.scoreOpen;
  u.scoreBox.hidden = !u.scoreOpen;
  // the form is built once and stays, so nothing typed is ever overwritten; a re-run throws it away
  if (u.scoreOpen && !u.scoreBox.firstChild) u.scoreBox.append(roBuildScore(s));
  if (!s.scorable) u.scoreBox.replaceChildren();
}

// ------------------------------------------------------------------ scoring
// A row of buttons of which at most one is on. options: [value, label, class]
function roChoice(cls, options, onpick) {
  const box = el('div', { class: cls });
  box.value = null;
  box.append(...options.map(([value, label, c]) => el('button', { class: c || '', onclick: e => {
    box.value = value;
    [...box.children].forEach(b => b.classList.toggle('on', b === e.currentTarget));
    if (onpick) onpick(value);
  } }, label)));
  return box;
}

function roBuildScore(s) {
  const side = {};
  const cols = ['A', 'B'].map(x => {
    const q = s.sides[x];
    const video = q.video === 'ready'
      ? el('video', { controls: true, muted: true, playsInline: true, preload: 'auto', src: `/api/rollout/video/${x}?v=${s.id}-${q.attempts}` })
      : el('div', { class: 'placeholder' }, robotMode() ? 'No video was recorded for this run: score what you saw.' : 'No video for this run.');
    const number = el('input', { type: 'number', min: 0, max: 100, step: 1, placeholder: '–', class: 'num' });
    const slider = el('input', { type: 'range', min: 0, max: 100, step: 5, value: 0 });
    slider.addEventListener('input', () => { number.value = slider.value; });
    number.addEventListener('input', () => { slider.value = number.value || 0; });
    const u = side[x] = { video, number, success: roChoice('seg two', [[true, 'Yes'], [false, 'No']]), fell: roChoice('seg two', [[false, 'Stayed up'], [true, 'It fell']]),
      obs: el('textarea', { rows: 3, placeholder: 'What it got right, where it failed, anything unsafe…' }) };
    return el('div', { class: `panel side ${x}` }, el('span', { class: `chip ${x}` }, `Policy ${x}`), video,
      el('label', {}, `What did ${x} do?`), u.obs, el('label', {}, 'Did it complete the motion?'), u.success,
      el('label', {}, 'Did it fall?'), u.fell,
      el('label', {}, `How closely did ${x} follow the motion? (0–100)`), el('div', { class: 'score' }, slider, number));
  });
  const factors = {};
  const rows = FACTOR_NAMES.map(([f, label]) => {
    const none = f === 'safety' ? el('button', { class: 'quiet' }, 'Nothing to compare') : null;
    const scale = factors[f] = roChoice('scale', SCALE, () => { if (none) none.classList.remove('on'); });
    if (none) none.addEventListener('click', () => {
      scale.value = 'none';
      [...scale.children].forEach(b => b.classList.remove('on'));
      none.classList.add('on');
    });
    return el('div', { class: 'factor' }, el('b', {}, label), scale, none);
  });
  const pref = roChoice('seg', [['A', 'Policy A', 'a'], ['tie', 'Tie', ''], ['B', 'Policy B', 'b']]);
  const reason = el('textarea', { rows: 3, placeholder: 'Why this preference?' });
  const videos = () => Object.values(side).map(u => u.video).filter(v => v.tagName === 'VIDEO');
  const read = () => {
    const body = { sides: {}, factors: {}, preference: pref.value, reason: reason.value };
    for (const x of ['A', 'B']) {
      const n = side[x].number.value.trim();
      body.sides[x] = { success: side[x].success.value, fell: side[x].fell.value, follow: n === '' ? null : Number(n), observations: side[x].obs.value };
    }
    for (const [f] of FACTOR_NAMES) body.factors[f] = factors[f].value;
    return body;
  };
  const send = fn => act(async () => {
    buttons.forEach(b => { b.disabled = true; });
    try { await fn(); } finally { buttons.forEach(b => { b.disabled = false; }); }
  });
  const buttons = [
    !robotMode() || RO.st.held
      ? el('button', { class: 'primary big wide', onclick: () => send(() => roSubmitAndNext(read())) }, 'Submit and load next') : null,
    el('button', { class: 'big wide', onclick: () => send(() => { RO.last = null; return roPost('score', read()); }) }, 'Submit and reveal'),
  ].filter(Boolean);
  return el('div', {},
    el('div', { class: 'toolbar' }, el('button', { onclick: () => videos().forEach(v => { v.currentTime = 0; v.play().catch(() => {}); }) }, '▶ Play both'),
      el('button', { onclick: () => videos().forEach(v => v.pause()) }, '❚❚ Pause both'),
      el('button', { onclick: () => { RO.ui.scoreOpen = false; roUpdate(RO.st.session); } }, '← Back to the runs')),
    el('div', { class: 'sides' }, ...cols),
    el('div', { class: 'panel' }, el('h3', {}, 'Compare'), ...rows,
      el('h3', {}, 'Which was better overall?'), pref, el('label', {}, 'Why?'), reason,
      ...buttons));
}

function roBuildReveal(s) {
  const card = x => el('div', { class: `panel side ${x} flip` }, el('span', { class: `chip ${x}` }, `Policy ${x}`),
    el('div', { class: 'muted' }, 'was'), el('h2', {}, s.reveal[x]));
  return [el('div', { class: 'sides' }, card('A'), card('B')),
    el('div', { class: 'panel center' }, el('h3', {}, 'Evaluation saved'),
      RO.last && RO.last.id === s.id && RO.last.why ? el('div', { class: 'notice warn' }, RO.last.why) : null,
      s.unfinished ? el('div', { class: 'notice warn' }, unWhy(s.unfinished)) : null,
      el('div', { class: 'muted' }, `<data>/${s.unfinished ? 'unfinished' : 'rollouts'}/${s.id}/result.json`),
      el('button', { class: 'primary big', onclick: () => { RO.dismissed = s.id; RO.choice = null; RO.last = null; roShow(); } }, 'Next evaluation'))];
}

// ------------------------------------------------------------------ start
function roInit() {
  $('#estop').addEventListener('click', roStop);
  // capture phase: Esc stops from anywhere, also while typing, before any other handler
  window.addEventListener('keydown', e => {
    if (e.key !== 'Escape' || !(S.tab === 'rollout' || (RO.st && RO.st.active))) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    if (!e.repeat) roStop();
  }, true);
  // only a page somebody can see counts as watching: a hidden or closed one lets the run freeze
  setInterval(() => { if (!document.hidden && RO.ws && RO.ws.readyState === 1) RO.ws.send(JSON.stringify({ type: 'hb' })); }, 500);
  roConnect();
  roCameraLoop();
}
