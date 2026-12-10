"""Evaluations saved with an empty text box wait in <data>/unfinished/ until all three boxes are filled.

The three boxes are "What did A do?", "What did B do?" and "Why this preference?". The scores themselves (completed,
fell, follow, the four comparisons and the overall pick) are always given at once, blind, as before. An evaluation with
an empty box is saved by Rollout.score() into <data>/unfinished/<id>/ instead of <data>/rollouts/<id>/, so it is not in
Evaluations, Leaderboard, the site export or the results sent to the router. The router still counts it for pairing:
its assignment stays open there until the result arrives. Mock and dry runs are not held back.

The notes can be written in the Unfinished tab, or at home:

    python -m colosseum_client.g1_capture.unfinished export OUT_FOLDER   # a folder with the videos and an index.html
    python -m colosseum_client.g1_capture.unfinished import OUT_FOLDER   # back in the lab, reads notes.json

When the third box is filled the evaluation moves to <data>/rollouts/<id>/ and result.json says `completed_later`.
The review page never shows which policy was A or B.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path

from fastapi import Body, FastAPI
from fastapi.responses import FileResponse

from .results import FACTORS, SIDES, _RID
from .store import _write_json

log = logging.getLogger('g1_capture')

DIR = 'unfinished'
BOXES = ('A', 'B', 'reason')                 # What did A do / What did B do / Why this preference
LIMIT = 4000
TEMPLATE = Path(__file__).with_name('static') / 'home_review.html'
_writing = threading.Lock()                  # the station and an import must not fill the same evaluation at once


def texts(result: dict) -> dict[str, str]:
    return {'A': str(result['sides']['A'].get('observations') or ''), 'B': str(result['sides']['B'].get('observations') or ''),
            'reason': str(result.get('reason') or '')}


def missing(result: dict) -> list[str]:
    """Which of the three boxes are empty ('A', 'B', 'reason')."""
    return [k for k, v in texts(result).items() if not v.strip()]


def holds_back(result: dict) -> bool:
    """Mock and dry runs never count as evaluations, so they are not held back either."""
    return not (result.get('mock') or result.get('dry_run'))


def folder(data: Path) -> Path:
    return Path(data) / DIR


def _read(path: Path) -> dict | None:
    try:
        r = json.loads((path / 'result.json').read_text())
        texts(r)
        r['sides']['A'], r['sides']['B'], r['preference']
        return r
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def listing(data: Path) -> list[dict]:
    """The unfinished evaluations, oldest first, as the review pages show them. Never names a policy."""
    out = []
    for p in sorted(folder(data).glob('*')):
        r = _read(p) if _RID.fullmatch(p.name) else None
        if r is None:
            continue
        take = r.get('take') or {}
        out.append({
            'id': p.name, 'saved_at': r.get('saved_at'), 'place': 'real' if r.get('simulator_only', True) is False else 'sim',
            'take': {k: take.get(k) for k in ('capture_id', 'take_id', 'label', 'seconds', 'difficulty', 'instruction')},
            'sides': {x: {'success': r['sides'][x].get('success'), 'fell': r['sides'][x].get('fell'),
                          'follow': r['sides'][x].get('follow'), 'video': (p / f'{x.lower()}.mp4').is_file()} for x in SIDES},
            'factors': {f: (r.get('factors') or {}).get(f) for f in FACTORS}, 'preference': r['preference'],
            'notes': texts(r), 'missing': missing(r)})
    return sorted(out, key=lambda e: e['saved_at'] or 0)


def count(data: Path) -> int:
    return len(listing(data))


def set_notes(data: Path, rid: str, notes: dict, by: str, via: str = 'station') -> bool:
    """Write the given boxes (empty ones are ignored: they never erase a note). True when that completed the
    evaluation, which then moves to rollouts/."""
    if not _RID.fullmatch(rid):
        raise KeyError('no such evaluation')
    with _writing:
        src = folder(data) / rid
        r = _read(src)
        if r is None:
            raise KeyError('no such unfinished evaluation')
        at_save = (r.get('unfinished') or {}).get('at_save') or missing(r)
        for key in BOXES:
            value = str((notes or {}).get(key) or '').strip()[:LIMIT]
            if value:
                if key == 'reason':
                    r['reason'] = value
                else:
                    r['sides'][key]['observations'] = value
        left = missing(r)
        if left:
            r['unfinished'] = {'missing': left, 'at_save': at_save}
            _write_json(src / 'result.json', r)
            return False
        r.pop('unfinished', None)
        r['completed_later'] = {'at': time.time(), 'by': by or 'unknown', 'via': via,
                                'missing_at_save': at_save}
        _write_json(src / 'result.json', r)
        dest = Path(data) / 'rollouts' / rid          # may already hold server.log, which stays behind (rollout.py)
        if (dest / 'result.json').exists():
            raise RuntimeError(f'{dest} is already an evaluation; not moving over it')
        dest.mkdir(parents=True, exist_ok=True)
        for p in sorted(src.iterdir(), key=lambda q: q.name == 'result.json'):      # result.json last: it makes it count
            os.rename(p, dest / p.name)
        src.rmdir()
        return True


# ---------------------------------------------------------------------------------------------- the review page
def export(data: Path, out: Path) -> int:
    """Copy what the review page needs into `out` (videos, data.js, index.html). notes.json is never touched, so notes
    already written there survive a second export. Returns how many evaluations it holds."""
    items = listing(data)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    for e in items:
        (out / e['id']).mkdir(exist_ok=True)
        for x in SIDES:
            src = folder(data) / e['id'] / f'{x.lower()}.mp4'
            dst = out / e['id'] / src.name
            if src.is_file() and not (dst.is_file() and dst.stat().st_size == src.stat().st_size):
                shutil.copyfile(src, dst)
            e['sides'][x]['video'] = f'{e["id"]}/{src.name}' if src.is_file() else None
    bundle = {'version': 1, 'id': f'{time.strftime("%Y%m%d-%H%M%S")}', 'made': time.time(), 'items': items}
    (out / 'data.js').write_text('window.BUNDLE = ' + json.dumps(bundle) + ';\n')
    shutil.copyfile(TEMPLATE, out / 'index.html')
    return len(items)


def import_notes(data: Path, source: Path, by: str = '') -> dict[str, list[str]]:
    """Read <source>/notes.json (written by the review page) into the evaluations. What was typed at home replaces
    what is there; an empty box never erases one. Returns {'finished', 'partial', 'already', 'unknown'}: ids."""
    doc = json.loads((Path(source) / 'notes.json').read_text())
    done: dict[str, list[str]] = {'finished': [], 'partial': [], 'already': [], 'unknown': []}
    for rid, notes in sorted((doc.get('notes') or {}).items()):
        if not _RID.fullmatch(rid):
            continue
        if (Path(data) / 'rollouts' / rid / 'result.json').exists():
            done['already'].append(rid)
        elif not (folder(data) / rid).is_dir():
            done['unknown'].append(rid)
        else:
            done['finished' if set_notes(data, rid, notes, by or 'home', via='import') else 'partial'].append(rid)
    return done


# ---------------------------------------------------------------------------------------------- the station's routes
def add_unfinished_routes(app: FastAPI, data: Path, operator: str = '') -> None:
    @app.get('/api/unfinished')
    def unfinished():
        items = listing(data)
        return {'items': items, 'count': len(items)}

    @app.post('/api/unfinished/{rid}/notes')
    def unfinished_notes(rid: str, body: dict = Body(...)):
        return {'finished': set_notes(data, rid, body, operator or 'unknown', via='station')}

    @app.get('/api/unfinished/{rid}/video/{side}')
    def unfinished_video(rid: str, side: str):
        path = folder(data) / rid / f'{side.lower()}.mp4'
        if not _RID.fullmatch(rid) or side not in SIDES or not path.is_file():
            raise KeyError('no video')
        return FileResponse(path, media_type='video/mp4')


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('action', choices=('export', 'import'))
    p.add_argument('folder', type=Path, help='export: where to write the review folder; import: the folder with notes.json')
    p.add_argument('--data', type=Path, default=Path('~/g1_captures'))
    p.add_argument('--by', default='', help='import: who wrote the notes')
    a = p.parse_args()
    data = a.data.expanduser()
    if a.action == 'export':
        n = export(data, a.folder.expanduser())
        print(f'{n} unfinished evaluation(s) written to {a.folder}. Open index.html in the browser.')
    else:
        done = import_notes(data, a.folder.expanduser(), a.by)
        print(', '.join(f'{len(v)} {k}' for k, v in done.items()) + '.')
        for k in ('partial', 'unknown'):
            for rid in done[k]:
                print(f'  {k}: {rid}')


if __name__ == '__main__':
    main()
