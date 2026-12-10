// Evaluations and Leaderboard tabs: saved results only; the scores can be corrected (see results.py). Loaded before
// app.js (uses its helpers, and those of rollout.js, at run time).
'use strict';

const EV = { data: null, error: '', pick: 'all', query: '', sel: null };
const EV_PICKS = [['all', 'All'], ['A', 'Picked A'], ['B', 'Picked B'], ['tie', 'Ties']];
const EV_FACTOR = { A2: 'A better', A1: 'A slightly better', tie: 'Tie', B1: 'B slightly better', B2: 'B better', none: 'Nothing to compare' };
const EV_INPUT = { smpl: ' · SMPL input' };

const evWhen = t => new Date(t * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
const evBadge = p => el('span', { class: `ev-badge ${p}` }, p === 'tie' ? 'Tie' : `Picked ${p}`);
const evHere = () => EV.data.evaluations;

async function evLoad(tab) {
  try {
    EV.data = await api('GET', '/api/results', undefined, true);
    EV.error = '';
  } catch (e) {
    EV.data = null;
    EV.error = `Could not load the results (${e.message}). If the station was started before these tabs were added, restart it.`;
  }
  evRender(tab);
}

function evRender(tab) {
  const root = $(`#tab-${tab}`);
  if (!EV.data) { root.replaceChildren(el('div', { class: 'panel' }, EV.error)); return; }
  const toolbar = el('div', { class: 'ev-toolbar' },
    el('button', { class: 'ev-refresh', onclick: () => evLoad(tab) }, 'Refresh'));
  root.replaceChildren(toolbar, ...(tab === 'leaderboard' ? evBoard() : evList()));
}

// ------------------------------------------------------------------ leaderboard
function evBoard() {
  const rows = Array.isArray(EV.data.leaderboard) ? EV.data.leaderboard : EV.data.leaderboard.real;   // a station not restarted yet still sends {real, sim}
  if (!rows.length) return [el('div', { class: 'panel muted' }, 'No saved evaluations here yet.')];
  const bar = r => el('div', { class: 'ev-wtl', title: `${r.wins} wins, ${r.ties} ties, ${r.losses} losses` },
    ...[['w', r.wins], ['t', r.ties], ['l', r.losses]].map(([k, n]) => el('i', { class: k, style: `flex: ${n}` })));
  return [el('div', { class: 'panel' },
    el('table', { class: 'ev-board' },
      el('thead', {}, el('tr', {}, ...['#', 'Policy', 'Win %', 'Rating (unofficial)', 'Record', 'W', 'T', 'L', 'Comparisons'].map(h => el('th', {}, h)))),
      el('tbody', {}, ...rows.map((r, i) => el('tr', {},
        el('td', { class: 'muted' }, String(i + 1)),
        el('td', {}, el('b', {}, r.name), EV_INPUT[r.input] || ''),
        el('td', { class: 'ev-pct' }, `${Math.round(r.win_pct)}%`),
        el('td', { title: 'Bradley-Terry, not the RoboColosseum rating. The range is rough and wide with few comparisons.' },
          r.rating == null ? '' : [String(r.rating), el('span', { class: 'muted' }, ` ±${r.rating_pm}`)]),
        el('td', {}, bar(r)),
        el('td', {}, String(r.wins)), el('td', {}, String(r.ties)), el('td', {}, String(r.losses)),
        el('td', {}, String(r.comparisons)))))),
    el('p', { class: 'muted' }, 'From the overall preference of each saved evaluation. Win % counts a tie as half a win. ' +
      'Sorted by win %, then by number of comparisons. The rating is an unofficial Bradley-Terry estimate (1500 is average; ' +
      'a tie is half a win; harder takes count more; each input is rated on its own). It is not the RoboColosseum rating, ' +
      'and with a few comparisons the ± range says how little it means.'))];
}

// ------------------------------------------------------------------ evaluations
function evMatches(r) {
  if (EV.pick !== 'all' && r.preference !== EV.pick) return false;
  const text = [r.take.label, r.take.instruction, r.sides.A.name, r.sides.B.name, r.operator, r.reason, r.id].join(' ').toLowerCase();
  return text.includes(EV.query.trim().toLowerCase());
}

function evStats(all) {
  const n = k => all.filter(r => r.preference === k).length;
  const picked = n('A') + n('B');
  const card = (label, value, sub) => el('div', { class: 'panel' }, el('div', { class: 'eyebrow' }, label),
    el('div', { class: 'ev-big' }, value), el('div', { class: 'muted' }, sub));
  return el('div', { class: 'ev-stats' },
    card('Comparisons', String(all.length), 'saved, judged blind'),
    card('Latest', evWhen(all[0].saved_at), all[0].take.label || all[0].take.take_id),
    card('Picked a side', `${Math.round(100 * picked / all.length)}%`, `${n('A')} A · ${n('tie')} ties · ${n('B')} B`),
    card('Takes', String(new Set(all.map(r => `${r.take.capture_id}/${r.take.take_id}`)).size),
      `${new Set(all.flatMap(r => [r.sides.A.controller, r.sides.B.controller])).size} policies`));
}

function evList() {
  const all = evHere();
  if (!all.length) return [el('div', { class: 'panel muted' }, 'No saved evaluations here yet.')];
  const list = el('div', { class: 'ev-list' });
  const detail = el('div', { class: 'ev-detail' });
  // only the list and the detail are redrawn, so the search box keeps the cursor while typing
  const draw = () => {
    const shown = all.filter(evMatches);
    if (!shown.some(r => r.id === EV.sel)) EV.sel = shown.length ? shown[0].id : null;
    list.replaceChildren(...shown.map(r => el('button', { class: r.id === EV.sel ? 'on' : '', onclick: () => { EV.sel = r.id; draw(); } },
      el('span', { class: 'ev-row' }, el('span', { class: 'muted' }, evWhen(r.saved_at) + (r.edits.length ? ' · edited' : '')), evBadge(r.preference)),
      el('b', {}, r.take.label || r.take.take_id),
      el('span', { class: 'muted' }, `${r.sides.A.name} vs ${r.sides.B.name}`))));
    const r = shown.find(q => q.id === EV.sel);
    // redrawing the same detail would restart its videos
    if (!r) detail.replaceChildren(el('div', { class: 'panel muted' }, 'Nothing matches.'));
    else if (detail.dataset.id !== r.id) detail.replaceChildren(...evDetail(r));
    detail.dataset.id = r ? r.id : '';
  };
  const picks = EV_PICKS.map(([key, label]) => el('button', { class: EV.pick === key ? 'on' : '', onclick: e => {
    EV.pick = key;
    picks.forEach(b => b.classList.toggle('on', b === e.currentTarget));
    draw();
  } }, label));
  const search = el('input', { type: 'search', value: EV.query, placeholder: 'Filter by instruction, policy, operator or note',
    oninput: e => { EV.query = e.target.value; draw(); } });
  draw();
  return [evStats(all), el('div', { class: 'ev-toolbar' }, search, ...picks), el('div', { class: 'ev-split' }, list, detail)];
}

function evDetail(r) {
  const videos = [];
  const side = x => {
    const s = r.sides[x];
    let video;
    if (s.video) {
      video = el('video', { controls: true, muted: true, playsInline: true, preload: 'metadata', src: `/api/results/${r.id}/video/${x}` });
      videos.push(video);
    } else video = el('div', { class: 'placeholder' }, 'No video was recorded for this run.');
    const follow = typeof s.follow === 'number' ? s.follow : null;
    return el('div', { class: `panel ev-side ${x}${r.preference === x ? ' picked' : ''}` },
      el('div', { class: 'ev-row' }, el('span', { class: `chip ${x}` }, `Policy ${x}`), r.preference === x ? evBadge(x) : null),
      el('h3', {}, s.name),
      el('div', { class: 'ev-bar' }, el('i', { style: `width: ${follow || 0}%` })),
      el('div', { class: 'muted' }, [typeof s.success !== 'boolean' ? '' : s.success ? 'completed the motion' : 'did not complete the motion',
        follow === null ? 'not scored' : `followed ${follow}/100`, s.fell ? 'it fell' : 'stayed up',
        s.outcome, s.attempts > 1 ? `${s.attempts} attempts` : ''].filter(Boolean).join(' · ')),
      video,
      el('div', { class: 'eyebrow' }, 'Observations'),
      el('div', { class: 'ev-text' }, s.observations || '–'));
  };
  const sides = [side('A'), side('B')];
  const play = videos.length ? el('div', { class: 'ev-toolbar' },
    el('button', { onclick: () => videos.forEach(v => { v.currentTime = 0; v.play().catch(() => {}); }) }, '▶ Play both'),
    el('button', { onclick: () => videos.forEach(v => v.pause()) }, '❚❚ Pause both')) : null;
  const editor = el('div', {});
  const openEditor = () => { if (!editor.firstChild) editor.append(evEditor(r, () => editor.replaceChildren())); editor.scrollIntoView({ behavior: 'smooth' }); };
  return [
    el('div', { class: 'panel' },
      el('div', { class: 'ev-row muted' }, el('span', {}, 'Real G1'), el('span', {}, evWhen(r.saved_at))),
      el('h2', {}, `“${r.take.label || r.take.take_id}”`),
      el('div', { class: 'muted' }, [`Evaluator ${r.operator || 'unknown'}`, r.take.seconds ? `${r.take.seconds} s motion` : '',
        r.take.difficulty_scale === 10 && r.take.difficulty ? `difficulty ${r.take.difficulty}/10` : '',
        r.id].filter(Boolean).join(' · ') + (EV_INPUT[r.input] || '')),
      r.take.instruction ? el('div', {}, r.take.instruction) : '',
      r.institution || r.scene ? el('div', { class: 'muted' }, [r.institution, r.scene].filter(Boolean).join(' · ')) : '',
      el('div', { class: 'eyebrow' }, 'Overall pick'),
      el('div', {}, evBadge(r.preference), ' ', r.preference === 'tie' ? '' : r.sides[r.preference].name),
      el('div', { class: 'eyebrow' }, 'Evaluator’s note'),
      el('div', { class: 'ev-text' }, r.reason || '–'),
      el('div', { class: 'ev-factors' }, ...Object.entries(r.factors).map(([k, v]) =>
        el('div', {}, el('span', { class: 'muted' }, k), el('b', {}, EV_FACTOR[v] || String(v))))),
      ...evHistory(r),
      el('div', { class: 'ev-toolbar' }, el('button', { onclick: openEditor }, 'Edit scores'))),
    play,
    el('div', { class: 'sides' }, ...sides),
    editor].filter(Boolean);
}

// ------------------------------------------------------------------ editing
const EV_FIELD = { success: 'completed the motion', fell: 'fell', follow: 'followed', observations: 'observations',
  preference: 'overall pick', reason: 'note' };

function evWas(key, v) {
  if (v === null || v === undefined || v === '') return 'empty';
  if (typeof v === 'boolean') return v ? 'yes' : 'no';
  return EV_FACTOR[v] && key !== 'preference' ? EV_FACTOR[v] : String(v);
}

function evHistory(r) {
  if (!r.edits.length) return [];
  const was = ([name, v]) => {
    const [side, key] = name.includes('.') ? name.split('.') : ['', name];
    return `${side ? `${side} ` : ''}${EV_FIELD[key] || key} was ${evWas(key, v)}`;
  };
  return [el('div', { class: 'eyebrow' }, 'Edited after saving (policy names were known)'),
    ...r.edits.map(e => el('div', { class: 'ev-text' },
      `${evWhen(e.at)} · ${e.by} · ${e.why}`, el('div', { class: 'muted' }, Object.entries(e.before).map(was).join('; '))))];
}

// A roChoice with the saved answer already on
function evChoice(cls, options, value, onpick) {
  const box = roChoice(cls, options, onpick);
  const i = options.findIndex(o => o[0] === value);
  if (i >= 0) box.children[i].click();
  return box;
}

function evEditor(r, close) {
  const side = {};
  const cols = ['A', 'B'].map(x => {
    const s = r.sides[x];
    const u = side[x] = {
      success: evChoice('seg two', [[true, 'Yes'], [false, 'No']], s.success),
      fell: evChoice('seg two', [[false, 'Stayed up'], [true, 'It fell']], s.fell),
      follow: el('input', { type: 'number', min: 0, max: 100, step: 1, class: 'num', value: s.follow ?? '' }),
      obs: el('textarea', { rows: 3, value: s.observations || '' }),
    };
    return el('div', {}, el('span', { class: `chip ${x}` }, `Policy ${x}: ${s.name}`),
      el('label', {}, 'What did it do?'), u.obs, el('label', {}, 'Did it complete the motion?'), u.success,
      el('label', {}, 'Did it fall?'), u.fell, el('label', {}, 'How closely did it follow? (0–100)'), el('div', { class: 'score' }, u.follow));
  });
  const factors = {};
  const rows = FACTOR_NAMES.map(([f, label]) => {
    const none = f === 'safety' ? el('button', { class: 'quiet' }, 'Nothing to compare') : null;
    const scale = factors[f] = evChoice('scale', SCALE, r.factors[f], () => { if (none) none.classList.remove('on'); });
    if (none) {
      none.addEventListener('click', () => {
        scale.value = 'none';
        [...scale.children].forEach(b => b.classList.remove('on'));
        none.classList.add('on');
      });
      if (r.factors[f] === 'none') none.click();
    }
    return el('div', { class: 'factor' }, el('b', {}, label), scale, none);
  });
  const pref = evChoice('seg', [['A', 'Policy A', 'a'], ['tie', 'Tie', ''], ['B', 'Policy B', 'b']], r.preference);
  const reason = el('textarea', { rows: 3, value: r.reason });
  const why = el('input', { type: 'text', style: 'width: 100%', placeholder: 'For example: wrong button, or applied the completion rule' });
  const save = el('button', { class: 'primary', onclick: async () => {
    const body = { sides: {}, factors: {}, preference: pref.value, reason: reason.value, why: why.value };
    for (const x of ['A', 'B']) {
      const n = side[x].follow.value.trim();
      body.sides[x] = { success: side[x].success.value, fell: side[x].fell.value, follow: n === '' ? null : Number(n), observations: side[x].obs.value };
    }
    for (const [f] of FACTOR_NAMES) body.factors[f] = factors[f].value;
    save.disabled = true;
    try {
      await api('POST', `/api/results/${r.id}/edit`, body);
      await evLoad('evaluations');
    } catch (_) { save.disabled = false; }            // api() has said why; what was typed stays
  } }, 'Save changes');
  return el('div', { class: 'panel' }, el('h3', {}, 'Edit scores'),
    el('p', { class: 'muted' }, 'You now know which policy is which, so this is no longer a blind score. The earlier values are kept.'),
    el('div', { class: 'sides' }, ...cols), el('h3', {}, 'Compare'), ...rows,
    el('h3', {}, 'Which was better overall?'), pref, el('label', {}, 'Why this preference?'), reason,
    el('label', {}, 'Why are you changing it? (required)'), why,
    el('div', { class: 'ev-toolbar' }, save, el('button', { onclick: close }, 'Cancel')));
}
