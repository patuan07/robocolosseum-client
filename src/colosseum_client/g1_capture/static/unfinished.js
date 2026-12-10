// Unfinished tab: evaluations that were saved with an empty text box (see unfinished.py). They are blind here too: no
// policy is named. Loaded before app.js (uses its helpers at run time).
'use strict';

const UN = { items: [], sel: null, drafts: {} };
const UN_BOX = { A: 'What did A do?', B: 'What did B do?', reason: 'Why this preference?' };
const UN_SHORT = { A: 'what A did', B: 'what B did', reason: 'why this preference' };
const UN_FACTOR = { A2: 'A better', A1: 'A slightly better', tie: 'Tie', B1: 'B slightly better', B2: 'B better', none: 'Nothing to compare' };
const UN_FACTORS = [['speed', 'Speed'], ['smoothness', 'Smoothness'], ['safety', 'Safety'], ['precision', 'Precision']];

const unWhy = m => `Saved as UNFINISHED: ${m.map(k => UN_SHORT[k]).join(', ')} still empty. It waits in the Unfinished tab and ` +
  'is not counted in Evaluations or the Leaderboard until all three boxes are filled.';
function unSavedNotice(s) { if (s.unfinished) { toast(unWhy(s.unfinished), true); unBadge(); } }

async function unBadge() {
  try {
    const n = (await api('GET', '/api/unfinished', undefined, true)).count;
    $('#un-badge').textContent = n ? String(n) : '';
  } catch (_) { /* the station is not answering: the badge keeps what it had */ }
}

async function unLoad() {
  try {
    UN.items = (await api('GET', '/api/unfinished', undefined, true)).items;
  } catch (e) {
    $('#tab-unfinished').replaceChildren(el('div', { class: 'panel' }, `Could not load the unfinished evaluations (${e.message}). Restart the station if it was started before this tab was added.`));
    return;
  }
  $('#un-badge').textContent = UN.items.length ? String(UN.items.length) : '';
  unRender();
}

function unRender() {
  const root = $('#tab-unfinished');
  const warn = el('div', { class: 'notice warn' },
    el('b', {}, 'Notes written at home? Import them BEFORE filling anything in here. '),
    'An import replaces what is typed here with what the home page holds. ',
    el('code', {}, 'python -m colosseum_client.g1_capture.unfinished import <folder> --data <data>'));
  if (!UN.items.length) { root.replaceChildren(warn, el('div', { class: 'panel muted' }, 'Nothing is waiting for notes.')); return; }
  if (!UN.items.some(r => r.id === UN.sel)) UN.sel = UN.items[0].id;
  const list = el('div', { class: 'ev-list' }, ...UN.items.map(r => el('button', { class: r.id === UN.sel ? 'on' : '', onclick: () => { UN.sel = r.id; unRender(); } },
    el('span', { class: 'ev-row' }, el('span', { class: 'muted' }, evWhen(r.saved_at)), el('span', { class: 'ev-badge' }, `${r.missing.length} empty`)),
    el('b', {}, r.take.label || r.take.take_id),
    el('span', { class: 'muted' }, r.take.instruction || ''))));
  root.replaceChildren(warn, el('div', { class: 'ev-split' }, list, unDetail(UN.items.find(r => r.id === UN.sel))));
}

function unDetail(r) {
  const draft = UN.drafts[r.id] || (UN.drafts[r.id] = { ...r.notes });
  const videos = [];
  const box = {};
  const area = key => {
    const ta = el('textarea', { rows: 3, value: draft[key] || '', placeholder: 'Required' });
    ta.addEventListener('input', () => { draft[key] = ta.value; wrap.classList.toggle('empty', !ta.value.trim()); });
    const wrap = box[key] = el('div', { class: `un-box${draft[key] && draft[key].trim() ? '' : ' empty'}` }, el('label', {}, UN_BOX[key]), ta);
    return wrap;
  };
  const side = x => {
    const s = r.sides[x];
    let video;
    if (s.video) {
      video = el('video', { controls: true, muted: true, playsInline: true, preload: 'metadata', src: `/api/unfinished/${r.id}/video/${x}` });
      videos.push(video);
    } else video = el('div', { class: 'placeholder' }, 'No video was recorded for this run.');
    return el('div', { class: `panel ev-side ${x}` }, el('span', { class: `chip ${x}` }, `Policy ${x}`), video,
      el('div', { class: 'muted' }, [typeof s.success !== 'boolean' ? '' : s.success ? 'completed the motion' : 'did not complete the motion',
        typeof s.follow === 'number' ? `followed ${s.follow}/100` : 'not scored', s.fell ? 'it fell' : 'stayed up'].filter(Boolean).join(' · ')),
      area(x));
  };
  const sides = [side('A'), side('B')];
  const save = el('button', { class: 'primary', onclick: async () => {
    save.disabled = true;
    try {
      const j = await api('POST', `/api/unfinished/${r.id}/notes`, { A: draft.A || '', B: draft.B || '', reason: draft.reason || '' });
      delete UN.drafts[r.id];
      toast(j.finished ? 'All three boxes are filled: the evaluation is now counted.' : 'Saved. It stays unfinished until all three boxes are filled.', true);
      await unLoad();
    } catch (_) { save.disabled = false; }            // api() has said why; what was typed stays
  } }, 'Save notes');
  return el('div', { class: 'ev-detail' },
    el('div', { class: 'ev-toolbar' },
      el('button', { onclick: () => videos.forEach(v => { v.currentTime = 0; v.play().catch(() => {}); }) }, '▶ Play both'),
      el('button', { onclick: () => videos.forEach(v => v.pause()) }, '❚❚ Pause both')),
    el('div', { class: 'sides' }, ...sides),
    el('div', { class: 'panel' }, el('h3', {}, 'Your scores (blind)'),
      ...UN_FACTORS.map(([f, label]) => el('div', { class: 'muted' }, `${label}: ${UN_FACTOR[r.factors[f]] || '–'}`)),
      el('div', { class: 'muted' }, `Overall: ${r.preference === 'tie' ? 'Tie' : `Policy ${r.preference}`}`),
      area('reason'), el('div', { class: 'ev-toolbar' }, save)));
}

setInterval(() => { if (!document.hidden) unBadge(); }, 15000);
setTimeout(unBadge, 500);
