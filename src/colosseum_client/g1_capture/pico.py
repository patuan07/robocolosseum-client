"""PICO record-only session: runs sonic-workspace's scripts/capture/pico_record.py in the teleop venv
(mujoco + xrobotoolkit_sdk + the retargeter live there), turns its events into takes, speaks the cues."""
from __future__ import annotations

import collections
import json
import os
import logging
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path

from .store import Store

log = logging.getLogger('g1_capture')
SONIC = Path.home() / 'sonic'
DEFAULT_PYTHON = SONIC / 'GR00T-WholeBodyControl/.venv_teleop/bin/python'
DEFAULT_WORKER = SONIC / 'scripts/capture/pico_record.py'
DEFAULT_PREVIEW = SONIC / 'scripts/capture/pico_preview.py'
DEFAULT_VIDEO_PREVIEW = SONIC / 'scripts/capture/video_preview.py'
DEFAULT_GEMX_PYTHON = SONIC / 'GEM-X/.venv/bin/python'
ROW = 214 * 8
WORDS = {3: 'three', 2: 'two', 1: 'one'}


class Voice:
    """Laptop speaker cues (spd-say). The wearer hears them; the headset has no usable haptics API."""

    def __init__(self, enabled: bool = True):
        self.cmd = shutil.which('spd-say') if enabled else None

    def say(self, text: str, urgent: bool = False) -> None:
        log.info('voice: %s', text)
        if not self.cmd:
            return
        if urgent:      # cancel whatever is being said, so the countdown stays on time
            subprocess.run([self.cmd, '-C'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.Popen([self.cmd, '-r', '15', text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def verdict_words(take_no: int, report: dict | None) -> tuple[str, list[str]]:
    issues = []
    rep = report or {}
    for limb, secs in sorted((rep.get('limit_s') or {}).items(), key=lambda kv: -kv[1]):
        issues.append(f'{limb} at its joint limit for {secs:.1f} seconds')
    gap = sum(b - a for a, b in rep.get('gaps') or [])
    if gap >= 0.3:
        issues.append(f'tracking lost for {gap:.1f} seconds')
    text = f'take {take_no} saved. ' + ('; '.join(issues) if issues else 'retarget OK')
    return text, issues


# Retargeting is many tiny matrix operations: with one BLAS thread per core they mostly wait on each other
# (measured: 159 s instead of 3 s for one preview, and a live session using 13 of 16 cores).
ONE_THREAD = {'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1'}


class PicoSession:
    def __init__(self, store: Store, python: Path = DEFAULT_PYTHON, worker: Path = DEFAULT_WORKER,
                 voice: Voice | None = None):
        self.store, self.python, self.worker = store, Path(python), Path(worker)
        self.voice = voice or Voice()
        self.proc: subprocess.Popen | None = None
        self.cid: str | None = None
        self.hello: dict | None = None
        self.frame: dict | None = None
        self.frame_seq = 0
        self.stats: dict | None = None
        self.stats_at = 0.0
        self.hz_hist: collections.deque = collections.deque(maxlen=10)
        self.events: collections.deque = collections.deque(maxlen=500)
        self.seq = 0
        self.lock = threading.Lock()
        self.ended = False

    # ---------------------------------------------------------------- control
    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def available(self) -> list[str]:
        missing = []
        if not self.python.exists():
            missing.append(f'teleop python not found: {self.python}')
        if not self.worker.exists():
            missing.append(f'PICO worker not found: {self.worker}')
        return missing

    def data_state(self) -> str:
        """'ok', 'no_body' (frames without body tracking) or 'none' (nothing is arriving). The worker reports once
        a second; if it stops reporting, its last numbers say nothing about now."""
        s = self.stats
        if not self.running or not s or time.time() - self.stats_at > 3 or not s.get('hz'):
            return 'none'
        return 'ok' if s.get('body') else 'no_body'

    def start(self, source: str = 'live', operator: str = '', note: str = '') -> dict:
        if self.running:
            raise RuntimeError('a PICO session is already running')
        missing = self.available()
        if missing:
            raise RuntimeError('; '.join(missing))
        meta = self.store.create('pico', operator=operator, note=note)
        self.cid = meta['capture_id']
        out = self.store.path(self.cid)
        self.hello = self.frame = self.stats = None
        self.hz_hist.clear()
        self.stats_at = 0.0
        self.ended = False
        self.proc = subprocess.Popen([str(self.python), '-u', str(self.worker), '--out', str(out), '--source', source],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=open(out / 'worker.log', 'w'), text=True, bufsize=1,
                                     env={**os.environ, **ONE_THREAD})
        threading.Thread(target=self._reader, args=(self.proc, self.cid), daemon=True).start()
        self.store.log(self.cid, 'pico_session_started', source=source)
        self._event({'type': 'session_started', 'capture_id': self.cid, 'source': source})
        return meta

    def command(self, cmd: str) -> None:
        if cmd not in ('start', 'stop', 'discard', 'status', 'calibrate'):
            raise ValueError(cmd)
        if not self.running:
            raise RuntimeError('no PICO session running')
        self.proc.stdin.write(cmd + '\n')
        self.proc.stdin.flush()

    def stop(self) -> dict | None:
        if self.proc is None:
            return None
        cid, proc = self.cid, self.proc
        if proc.poll() is None:
            try:
                proc.stdin.write('quit\n')
                proc.stdin.flush()
            except (BrokenPipeError, ValueError):
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self.proc = None
        return self._finalize(cid)

    def _finalize(self, cid):
        src = self.store.path(cid) / 'source.bin'
        if not src.exists() or src.stat().st_size == 0:
            self.store.update_meta(cid, state='empty')
            return self.store.meta(cid)
        meta = self.store.finalize_source(cid, 'source.bin')
        frames = meta['source']['bytes'] // ROW
        with open(src, 'rb') as f:              # t_wall is column 0 of every 214 x float64 row
            t_first = struct.unpack('<d', f.read(8))[0]
            f.seek((frames - 1) * ROW)
            t_last = struct.unpack('<d', f.read(8))[0]
        dur = round(t_last - t_first, 3)
        self.store.update_meta(cid, state='ready', frames=frames, duration=dur)
        self.store.log(cid, 'pico_session_stopped', frames=frames)
        self._event({'type': 'session_stopped', 'capture_id': cid})
        return self.store.meta(cid)

    # ---------------------------------------------------------------- worker output
    def _event(self, e: dict) -> None:
        with self.lock:
            self.seq += 1
            self.events.append({**e, 'seq': self.seq, 'wall': time.time()})

    def events_since(self, seq: int) -> list[dict]:
        with self.lock:
            return [e for e in self.events if e['seq'] > seq]

    def _reader(self, proc, cid):
        for line in proc.stdout:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            try:
                self._handle(cid, e)
            except Exception:  # noqa: BLE001
                log.exception('PICO event failed: %s', line[:200])
        if self.cid == cid and not self.ended:
            self.ended = True
            self._event({'type': 'worker_exited', 'code': proc.poll()})

    def _handle(self, cid, e):
        typ = e.get('type')
        if typ == 'frame':
            with self.lock:
                self.frame = e
                self.frame_seq += 1
            return
        if typ == 'hello':
            self.hello = e
        elif typ == 'stats':
            self.stats, self.stats_at = e, time.time()
            self.hz_hist.append(e['hz'])
            return
        elif typ == 'countdown':
            pass
        elif typ == 'tick':
            self.voice.say(WORDS.get(e['n'], str(e['n'])), urgent=True)
        elif typ == 'go':
            self.voice.say('go', urgent=True)
        elif typ == 'countdown_cancelled':
            self.voice.say('cancelled')
        elif typ == 'take_saved':
            tk = e['take']
            t = self.store.add_take(cid, tk['in_s'], tk['out_s'], origin=tk['origin'], take_id=tk['take_id'],
                                    verdict='pending', report=e.get('report'))
            n = int(t['take_id'][1:])
            text, issues = verdict_words(n, e.get('report'))
            e['issues'], e['take_id'] = issues, t['take_id']
            self.voice.say(text)
        elif typ == 'take_discarded':
            tk = e['take']
            if e.get('was_saved'):
                try:
                    self.store.update_take(cid, tk['take_id'], verdict='discard')
                except KeyError:
                    pass
                self.voice.say(f"take {int(tk['take_id'][1:])} discarded")
            else:
                self.store.add_take(cid, tk['in_s'], max(tk['out_s'], tk['in_s'] + 0.01), origin=tk['origin'],
                                    take_id=tk['take_id'], verdict='discard')
                self.voice.say('discarded')
        elif typ == 'status':
            last = f", last one {e['last_len_s']} seconds" if e.get('last_len_s') else ''
            self.voice.say(f"{e['kept']} takes kept{last}")
        elif typ == 'error':
            log.warning('PICO worker: %s', e.get('msg'))
        if typ != 'hello':
            self.store.log(cid, f'pico_{typ}', **{k: v for k, v in e.items() if k not in ('type',)})
        self._event(e)

    # ---------------------------------------------------------------- preflight
    def preflight(self) -> list[dict]:
        s = self.stats or {}
        hz = min(self.hz_hist) if len(self.hz_hist) >= 5 else None
        data = self.data_state()
        h = s.get('standing_h') if data != 'none' else None    # an old frame says nothing about now
        return [
            {'id': 'worker', 'label': 'PICO worker running', 'ok': self.running,
             'detail': 'start a session' if not self.running else self.cid},
            {'id': 'body', 'label': 'Body tracking data arriving', 'ok': data == 'ok',
             'detail': 'open XRoboToolkit on the headset; wearer in view of the trackers'},
            {'id': 'rate', 'label': 'Link at ≥ 85 Hz for 5 s', 'ok': hz is not None and hz >= 85,
             'detail': f'lowest of last 5 s: {hz} Hz' if hz is not None else 'measuring…'},
            {'id': 'standing', 'label': 'Standing check (pelvis 0.8–0.9 m above ankles)',
             'ok': h is not None and 0.8 <= h <= 0.9, 'detail': f'{h} m' if h is not None else 'no data'},
        ]
