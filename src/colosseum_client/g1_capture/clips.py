"""The G1 joint clip of an approved take: built once, in the background, and kept next to the take.

takes/<id>/clip.rawgs.npz is what every G1-clip controller is given (see sonic-workspace/scripts/trackers/make_clip.py);
takes/<id>/g1clip.json says whether it is there and what it was built from. CPU only, one at a time.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .pico import ONE_THREAD, SONIC
from .store import Store, _write_json

log = logging.getLogger('g1_capture')

CLIP = 'clip.rawgs.npz'
STATE = 'g1clip.json'
POINTS = 'g1points.json'     # the clip's body positions, for the Review page
DEFAULT_PYTHON = SONIC.resolve().parent / 'vidbench/envs/core/bin/python'     # numpy, scipy, mujoco, pandas
DEFAULT_SCRIPT = SONIC / 'scripts/trackers/make_clip.py'
TILT_WARN_DEG = 25.0


def source_of(kind: str, take: dict) -> list:
    """What the clip is built from; any change makes an existing clip out of date."""
    processed = None if kind == 'pico' else (take.get('processing') or {}).get('finished')
    return [take['in_s'], take['out_s'], processed]


def warnings(report: dict) -> list[str]:
    out = list(report.get('problems') or [])
    if report.get('start_tilt_deg', 0) > TILT_WARN_DEG:
        out.append(f"starts with the pelvis tilted {report['start_tilt_deg']:.0f} degrees (not standing)")
    return out


class ClipRunner:
    def __init__(self, store: Store, python: Path = DEFAULT_PYTHON, script: Path = DEFAULT_SCRIPT):
        self.store, self.python, self.script = store, Path(python), Path(script)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='g1clip')
        self.lock = threading.Lock()
        self.busy: set[tuple[str, str]] = set()          # queued or running in this process

    def missing(self) -> list[str]:
        return [str(p) for p in (self.python, self.script) if not p.exists()]

    def _dir(self, cid: str, tid: str) -> Path:
        return self.store.path(cid) / 'takes' / tid      # not take_dir(): asking must not create folders

    def _take(self, cid: str, tid: str) -> tuple[str, dict]:
        take = next((t for t in self.store.takes(cid) if t['take_id'] == tid), None)
        if take is None:
            raise KeyError(tid)
        return self.store.meta(cid)['kind'], take

    def status(self, cid: str, tid: str) -> dict:
        """{'state': none|queued|running|done|failed, ...}. 'none' also covers an out-of-date or interrupted build."""
        kind, take = self._take(cid, tid)
        try:
            s = json.loads((self._dir(cid, tid) / STATE).read_text())
        except (OSError, ValueError):
            return {'state': 'none'}
        stale = (s.get('source') != source_of(kind, take) or
                 (s.get('state') in ('queued', 'running') and (cid, tid) not in self.busy) or
                 (s.get('state') == 'done' and not (self._dir(cid, tid) / CLIP).is_file()))
        return {'state': 'none'} if stale else s

    def points(self, cid: str, tid: str) -> dict | None:
        """The finished clip as 30 Hz body positions, or None while there is no up-to-date clip."""
        if self.status(cid, tid)['state'] != 'done':
            return None
        try:
            return json.loads((self._dir(cid, tid) / POINTS).read_text())
        except (OSError, ValueError):
            return None

    def submit(self, cid: str, tid: str, rebuild: bool = False) -> dict:
        """Queue a build unless the clip is being built, or is already there (rebuild=True makes it again)."""
        with self.lock:
            kind, take = self._take(cid, tid)
            now = self.status(cid, tid)
            if now['state'] in ('queued', 'running') or (now['state'] == 'done' and not rebuild):
                return now
            if (cid, tid) in self.busy:
                raise RuntimeError('an older build of this take is still running; try again in a minute')
            self.busy.add((cid, tid))
            state = {'state': 'queued', 'source': source_of(kind, take), 'queued': time.time()}
            self._write(cid, tid, state)
        self.pool.submit(self._run, cid, tid, state)
        return state

    def _write(self, cid: str, tid: str, state: dict) -> None:
        _write_json(self.store.take_dir(cid, tid) / STATE, state)

    def _run(self, cid: str, tid: str, state: dict) -> None:
        try:
            self._take(cid, tid)                          # deleted while queued: stop here
            self._write(cid, tid, state := {**state, 'state': 'running', 'started': time.time()})
            if self.missing():
                raise RuntimeError(f'missing: {", ".join(self.missing())}')
            env = {k: v for k, v in os.environ.items() if k != 'LD_LIBRARY_PATH'}
            env.update(ONE_THREAD, CUDA_VISIBLE_DEVICES='', PYTHONDONTWRITEBYTECODE='1')       # never touch the shared GPU
            r = subprocess.run(['nice', '-n', '10', str(self.python), str(self.script), str(self._dir(cid, tid))],
                               capture_output=True, text=True, timeout=1200, env=env)
            if r.returncode != 0:
                raise RuntimeError((r.stderr or r.stdout).strip()[-500:] or f'exit code {r.returncode}')
            report = json.loads(r.stdout.strip().splitlines()[-1])
            self._write(cid, tid, {**state, 'state': 'done', 'finished': time.time(), 'report': report,
                                   'warnings': warnings(report)})
        except (OSError, RuntimeError, ValueError, IndexError, subprocess.SubprocessError) as e:
            log.exception('G1 clip job failed')
            with contextlib.suppress(KeyError, OSError):  # the take may have been deleted meanwhile
                self._write(cid, tid, {**state, 'state': 'failed', 'error': str(e)[-500:], 'finished': time.time()})
        except KeyError:
            pass                                          # the take is gone: nothing to record
        finally:
            with self.lock:
                self.busy.discard((cid, tid))
