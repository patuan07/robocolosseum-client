"""Capture store: every recording is kept as-is; a take is an in/out range on it.

  <root>/<capture_id>/
    source.<ext> | source.bin (+ .bin.json)   never modified (read-only once the capture is finalized)
    capture.json   kind, created, campaign, operator, versions, source sha256, work copy, state
    takes.json     [{take_id, in_s, out_s, in_frame, out_frame, label, verdict, status, origin, ...}]
    events.jsonl   every event of the session with a timestamp (stage timing, audit)
    work.mp4       video only: constant-30 fps working copy used by the trimmer and GEM-X
    takes/<take_id>/   derived only (GEM-X clip and outputs, previews)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path

FPS = 30
KINDS = ('pico', 'upload', 'webcam')
VERDICTS = ('pending', 'keep', 'redo', 'discard')
# by what the feet do: planted / on the spot but legs or hips working / travelling
CATEGORIES = ('upper-body', 'whole-body', 'locomotion')
TAKE_EDITABLE = {'in_s', 'out_s', 'label', 'verdict', 'category', 'difficulty', 'note', 'instruction'}
DIFFICULTY_SCALE = 10
_ID = re.compile(r'^[0-9]{8}-[0-9]{6}-[a-z]+-[0-9a-f]{4}$')
_TID = re.compile(r'^t[0-9]{3,}$')


def difficulty(take: dict) -> int | None:
    """The take's difficulty from 1 to 10, or None if it was not rated on that scale."""
    return take.get('difficulty') if take.get('difficulty_scale') == DIFFICULTY_SCALE else None


def _write_json(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, indent=1))
    os.replace(tmp, path)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


class Store:
    def __init__(self, root: Path, campaign: str = '', versions: dict | None = None):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        self.campaign = campaign
        self.versions = versions or {}
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- captures
    def path(self, cid: str) -> Path:
        if not _ID.match(cid):
            raise KeyError(cid)
        p = self.root / cid
        if not p.is_dir():
            raise KeyError(cid)
        return p

    def create(self, kind: str, operator: str = '', note: str = '') -> dict:
        if kind not in KINDS:
            raise ValueError(f'kind must be one of {KINDS}')
        cid = f"{time.strftime('%Y%m%d-%H%M%S')}-{kind}-{secrets.token_hex(2)}"
        p = self.root / cid
        p.mkdir()
        meta = {'capture_id': cid, 'kind': kind, 'created': time.time(), 'campaign': self.campaign,
                'operator': operator, 'note': note, 'versions': self.versions, 'state': 'recording',
                'source': None, 'work': None}
        _write_json(p / 'capture.json', meta)
        _write_json(p / 'takes.json', [])
        self.log(cid, 'capture_created', kind=kind)
        return meta

    def meta(self, cid: str) -> dict:
        return json.loads((self.path(cid) / 'capture.json').read_text())

    def update_meta(self, cid: str, **fields) -> dict:
        with self._lock:
            m = self.meta(cid)
            m.update(fields)
            _write_json(self.path(cid) / 'capture.json', m)
            return m

    def trash(self, cid: str) -> Path:
        """Remove a capture from the station by moving its whole folder to <root>/.trash. Nothing is erased."""
        with self._lock:
            src = self.path(cid)
            self.log(cid, 'capture_deleted')
            dst = self.root / '.trash' / cid
            dst.parent.mkdir(exist_ok=True)
            src.rename(dst)
            return dst

    def list(self) -> list[dict]:
        out = []
        for p in sorted(self.root.iterdir(), reverse=True):
            if p.is_dir() and _ID.match(p.name) and (p / 'capture.json').exists():
                m = json.loads((p / 'capture.json').read_text())
                takes = self.takes(p.name)
                m['n_takes'] = len(takes)
                m['n_keep'] = sum(t['verdict'] == 'keep' for t in takes)
                out.append(m)
        return out

    def source_file(self, cid: str) -> Path | None:
        m = self.meta(cid)
        return self.path(cid) / m['source']['file'] if m.get('source') else None

    def finalize_source(self, cid: str, filename: str) -> dict:
        """Hash the source, make it read-only, record it. Called once the recording or upload is complete."""
        p = self.path(cid) / filename
        info = {'file': filename, 'bytes': p.stat().st_size, 'sha256': sha256(p)}
        for f in (p, p.with_name(p.name + '.json')):
            if f.exists():
                f.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        self.log(cid, 'source_finalized', **info)
        return self.update_meta(cid, source=info)

    def verify_source(self, cid: str) -> bool:
        m = self.meta(cid)
        return bool(m.get('source')) and sha256(self.path(cid) / m['source']['file']) == m['source']['sha256']

    def log(self, cid: str, event: str, **fields) -> None:
        if 't' in fields:               # PICO events carry seconds into the session; 't' stays the clock time
            fields['t_session'] = fields.pop('t')
        line = json.dumps({'t': time.time(), 'event': event, **fields})
        with self._lock, open(self.path(cid) / 'events.jsonl', 'a') as f:
            f.write(line + '\n')

    def fail_interrupted(self, states: tuple, message: str) -> None:
        """Mark takes whose processing is in one of `states` as failed, so they can be processed again."""
        for p in sorted(self.root.iterdir()):
            if not (p.is_dir() and _ID.match(p.name) and (p / 'takes.json').exists()):
                continue
            for t in self.takes(p.name):
                job = t.get('processing') or {}
                if job.get('state') in states:
                    self.update_take(p.name, t['take_id'], processing={**job, 'state': 'failed', 'error': message})
                    self.log(p.name, 'processing_interrupted', take_id=t['take_id'], was=job['state'])

    # ---------------------------------------------------------------- takes
    def takes(self, cid: str) -> list[dict]:
        return json.loads((self.path(cid) / 'takes.json').read_text())

    def _save_takes(self, cid: str, takes: list[dict]) -> None:
        _write_json(self.path(cid) / 'takes.json', takes)

    @staticmethod
    def _frames(t: dict) -> None:
        t['in_frame'] = int(round(t['in_s'] * FPS))
        t['out_frame'] = int(round(t['out_s'] * FPS))

    def add_take(self, cid: str, in_s: float, out_s: float, origin: str, take_id: str | None = None,
                 verdict: str = 'pending', **extra) -> dict:
        in_s, out_s = float(in_s), float(out_s)
        if not (0 <= in_s < out_s):
            raise ValueError('need 0 <= in < out')
        with self._lock:
            takes = self.takes(cid)
            ids = {t['take_id'] for t in takes}
            if take_id is None or take_id in ids:
                n = max([int(t['take_id'][1:]) for t in takes] + [0]) + 1
                take_id = f't{n:03d}'
            t = {'take_id': take_id, 'in_s': round(in_s, 4), 'out_s': round(out_s, 4), 'origin': origin,
                 'verdict': verdict if verdict in VERDICTS else 'pending', 'label': '', 'category': '',
                 'difficulty': None, 'note': '', 'instruction': '', 'created': time.time(), 'edited': None,
                 'processing': None, **extra}
            self._frames(t)
            takes.append(t)
            takes.sort(key=lambda k: k['in_s'])
            self._save_takes(cid, takes)
        self.log(cid, 'take_added', take_id=take_id, in_s=in_s, out_s=out_s, origin=origin, verdict=t['verdict'])
        return t

    def update_take(self, cid: str, tid: str, **fields) -> dict:
        if not _TID.match(tid):
            raise KeyError(tid)
        bad = set(fields) - TAKE_EDITABLE - {'processing', 'report', 'difficulty_scale'}
        if bad:
            raise ValueError(f'not editable: {sorted(bad)}')
        if 'verdict' in fields and fields['verdict'] not in VERDICTS:
            raise ValueError(f'verdict must be one of {VERDICTS}')
        if 'category' in fields and fields['category'] not in CATEGORIES + ('',):
            raise ValueError(f'category must be one of {CATEGORIES}')
        with self._lock:
            takes = self.takes(cid)
            for t in takes:
                if t['take_id'] == tid:
                    new = {**t, **fields}
                    if not (0 <= float(new['in_s']) < float(new['out_s'])):
                        raise ValueError('need 0 <= in < out')
                    if {'in_s', 'out_s'} & set(fields):
                        new['in_s'], new['out_s'] = round(float(new['in_s']), 4), round(float(new['out_s']), 4)
                        self._frames(new)
                        p = t.get('processing')
                        if p and p.get('state') == 'done':
                            # stale only if the trim differs from the one that was processed: saving the same values,
                            # or going back to them, keeps the result
                            was = [round(float(p.get(k, t[k])), 4) for k in ('in_s', 'out_s')]
                            new['processing'] = {**p, 'stale': was != [new['in_s'], new['out_s']]}
                    if set(fields) - {'processing'}:
                        new['edited'] = time.time()
                    t.clear()
                    t.update(new)
                    takes.sort(key=lambda k: k['in_s'])
                    self._save_takes(cid, takes)
                    if set(fields) - {'processing'}:
                        self.log(cid, 'take_updated', take_id=tid, **{k: v for k, v in fields.items()
                                                                       if k != 'processing'})
                    return t
        raise KeyError(tid)

    def delete_take(self, cid: str, tid: str) -> None:
        with self._lock:
            takes = self.takes(cid)
            keep = [t for t in takes if t['take_id'] != tid]
            if len(keep) == len(takes):
                raise KeyError(tid)
            self._save_takes(cid, keep)
        self.log(cid, 'take_deleted', take_id=tid)

    def take_dir(self, cid: str, tid: str) -> Path:
        if not _TID.match(tid):
            raise KeyError(tid)
        d = self.path(cid) / 'takes' / tid
        d.mkdir(parents=True, exist_ok=True)
        return d
