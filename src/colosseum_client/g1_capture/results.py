"""Saved evaluations, read back for the Evaluations and Leaderboard tabs.

The only write is edit(): it corrects the scores of a saved evaluation and keeps what they were before.

Only <data>/rollouts/<id>/result.json makes an evaluation visible. It is written when the operator submits the scores,
so an evaluation that is still open stays blind, and a discarded one never appears. Mock and dry runs (one controller
on both sides) are left out.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

from fastapi import Body, FastAPI
from fastapi.responses import FileResponse

from .store import _ID, _write_json

log = logging.getLogger('g1_capture')

_RID = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{4}')
SIDES = ('A', 'B')
FACTORS = ('speed', 'smoothness', 'safety', 'precision')
FACTOR_VALUES = ('A2', 'A1', 'tie', 'B1', 'B2')           # as in the RoboColosseum eval station
SIDE_SCORES = ('success', 'fell', 'follow', 'observations')
PLACES = ('real', 'sim')          # real: the G1 itself; sim: the simulator, also when practising the robot steps


def checked_scores(body: dict, saved: dict | None = None) -> dict:
    """The operator's answers, validated: {'sides', 'factors', 'preference', 'reason'}.

    With saved (an edit), an answer may stay as it was, so that an old evaluation can be corrected without having to
    make up answers to questions it was never asked."""
    saved = saved or {}
    kept = lambda old, key, value: key in old and old[key] == value or key not in old and value is None
    sides = {}
    for x in SIDES:
        v = (body.get('sides') or {}).get(x) or {}
        old = (saved.get('sides') or {}).get(x)
        for key, ok, ask in (('fell', lambda n: isinstance(n, bool), 'say whether it fell'),
                             ('success', lambda n: isinstance(n, bool), 'say whether it completed the motion'),
                             ('follow', lambda n: type(n) is int and 0 <= n <= 100,
                              'how closely it followed must be a whole number from 0 to 100')):
            if not (ok(v.get(key)) or old is not None and kept(old, key, v.get(key))):
                raise ValueError(f'{x}: {ask}')
        sides[x] = {'success': v.get('success'), 'fell': v.get('fell'), 'follow': v.get('follow'),
                    'observations': str(v.get('observations') or '')[:4000]}
    factors = body.get('factors') or {}
    for f in FACTORS:
        value = factors.get(f)
        if not (value in FACTOR_VALUES or f == 'safety' and value == 'none'
                or saved and kept(saved.get('factors') or {}, f, value)):
            raise ValueError(f'choose an option for {f}')
    if body.get('preference') not in ('A', 'tie', 'B'):
        raise ValueError('choose a preference: A, tie or B')
    return {'sides': sides, 'factors': {f: factors[f] for f in FACTORS if factors.get(f) is not None},
            'preference': body['preference'], 'reason': str(body.get('reason') or '')[:4000]}


def edit(folder: Path, body: dict, by: str) -> None:
    """Change the scores of a saved evaluation. What ran (policies, take, videos, checksums) cannot be changed.

    Every edit adds {at, by, why, before} to result.json, where before holds the values it replaced."""
    if _load(folder) is None:
        raise KeyError('no such evaluation')
    why = str(body.get('why') or '').strip()[:1000]
    if not why:
        raise ValueError('say why you are changing it')
    path = folder / 'result.json'
    r = json.loads(path.read_text())
    new = checked_scores(body, r)
    before = {}

    def put(doc: dict, key: str, value, name: str) -> None:
        old = doc.get(key)
        if old == value or key in ('observations', 'reason') and not old and not value:
            return
        before[name] = old
        doc[key] = value

    for x in SIDES:
        for key in SIDE_SCORES:
            put(r['sides'][x], key, new['sides'][x][key], f'{x}.{key}')
    factors = dict(r.get('factors') or {})
    for f, value in new['factors'].items():
        put(factors, f, value, f)
    r['factors'] = factors
    put(r, 'preference', new['preference'], 'preference')
    put(r, 'reason', new['reason'], 'reason')
    if not before:
        raise ValueError('nothing was changed')
    r['edits'] = [*(r.get('edits') or []), {'at': time.time(), 'by': by, 'why': why, 'before': before}]
    _write_json(path, r)


def _load(folder: Path) -> dict | None:
    """What the page needs of one saved evaluation, or None if there is none to show."""
    path = folder / 'result.json'
    if not _RID.fullmatch(folder.name) or not path.is_file():
        return None
    try:
        r = json.loads(path.read_text())
        if r.get('mock') or r.get('dry_run'):
            return None
        sides = {}
        for x in SIDES:
            s = r['sides'][x]
            sides[x] = {'controller': str(s['controller']), 'name': str(s.get('controller_name') or s['controller']),
                        'video': (folder / f'{x.lower()}.mp4').is_file() and bool(s.get('video')),
                        **{k: s.get(k) for k in ('success', 'follow', 'fell', 'outcome', 'attempts', 'observations')}}
        if r['preference'] not in (*SIDES, 'tie'):
            raise ValueError('unknown preference')
        take = r['take']
        return {'id': folder.name, 'saved_at': float(r['saved_at']), 'operator': str(r.get('operator') or ''),
                'place': 'real' if r.get('simulator_only', True) is False else 'sim',
                'input': str(r.get('input') or 'clip'),
                'take': {k: take.get(k) for k in ('capture_id', 'take_id', 'label', 'seconds', 'difficulty', 'difficulty_scale', 'instruction')},
                'institution': str(r.get('institution') or ''), 'scene': str(r.get('scene') or ''),
                'preference': r['preference'], 'factors': dict(r.get('factors') or {}),
                'reason': str(r.get('reason') or ''), 'sides': sides, 'edits': list(r.get('edits') or [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning('results: %s cannot be read (%s)', path, type(e).__name__)
        return None


def _as_named_now(data: Path, found: list[dict]) -> None:
    """Show each take's label and instruction as they are now. result.json keeps what they were when it was saved,
    which is also what shows once the take is gone."""
    read: dict[str, dict] = {}
    for r in found:
        take, cid = r['take'], str(r['take']['capture_id'])
        if cid not in read:
            read[cid] = {}
            if _ID.match(cid):
                try:
                    read[cid] = {t['take_id']: t for t in json.loads((data / cid / 'takes.json').read_text())}
                except (OSError, ValueError, KeyError, TypeError):
                    pass
        now = read[cid].get(str(take['take_id']))
        # a deleted take's number can be given out again: a take made after the evaluation is another motion
        if now and (now.get('created') or 0) <= r['saved_at']:
            take.update({k: str(now[k] or '') for k in ('label', 'instruction') if k in now})


def evaluations(rollouts: Path) -> list[dict]:
    """All saved evaluations, newest first."""
    found = [r for r in (_load(p) for p in Path(rollouts).glob('*')) if r]
    _as_named_now(Path(rollouts).parent, found)
    return sorted(found, key=lambda r: r['saved_at'], reverse=True)


def leaderboard(results: list[dict]) -> list[dict]:
    """Wins, ties and losses of every controller, from the overall preference. No rating.

    win_pct counts a tie as half a win. The same controller given another input is another row."""
    rows: dict[tuple, dict] = {}
    for r in sorted(results, key=lambda r: r['saved_at']):
        for x in SIDES:
            s = r['sides'][x]
            row = rows.setdefault((s['controller'], r['input']), {'controller': s['controller'], 'input': r['input'],
                                                                  'wins': 0, 'ties': 0, 'losses': 0})
            row['name'] = s['name']                      # the newest name it ran under
            row['ties' if r['preference'] == 'tie' else 'wins' if r['preference'] == x else 'losses'] += 1
    for row in rows.values():
        row['comparisons'] = row['wins'] + row['ties'] + row['losses']
        row['win_pct'] = 100 * (row['wins'] + row['ties'] / 2) / row['comparisons']
    return sorted(rows.values(), key=lambda k: (-k['win_pct'], -k['comparisons'], k['name']))


def add_result_routes(app: FastAPI, rollouts: Path, operator: str = '') -> None:
    writing = threading.Lock()          # two edits of one evaluation must not lose each other's history

    @app.post('/api/results/{rid}/edit')
    def edit_result(rid: str, body: dict = Body(...)):
        if not _RID.fullmatch(rid):
            raise KeyError('no such evaluation')
        with writing:
            edit(Path(rollouts) / rid, body, operator or 'unknown')
        return {'edited': rid}

    @app.get('/api/results')
    def results():
        found = evaluations(rollouts)
        return {'evaluations': found,
                'leaderboard': {p: leaderboard([r for r in found if r['place'] == p]) for p in PLACES}}

    @app.get('/api/results/{rid}/video/{side}')
    def result_video(rid: str, side: str):
        r = _load(Path(rollouts) / rid) if _RID.fullmatch(rid) else None
        if not r or side not in SIDES or not r['sides'][side]['video']:
            raise KeyError('no video')
        return FileResponse(Path(rollouts) / rid / f'{side.lower()}.mp4', media_type='video/mp4')
