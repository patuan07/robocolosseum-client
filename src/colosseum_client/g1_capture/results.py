"""Saved evaluations, read back for the Evaluations and Leaderboard tabs. Nothing here writes.

Only <data>/rollouts/<id>/result.json makes an evaluation visible. It is written when the operator submits the scores,
so an evaluation that is still open stays blind, and a discarded one never appears. Mock and dry runs (one controller
on both sides) are left out.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from .store import _ID

log = logging.getLogger('g1_capture')

_RID = re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{4}')
SIDES = ('A', 'B')
PLACES = ('real', 'sim')          # real: the G1 itself; sim: the simulator, also when practising the robot steps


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
                'reason': str(r.get('reason') or ''), 'sides': sides}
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


def add_result_routes(app: FastAPI, rollouts: Path) -> None:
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
