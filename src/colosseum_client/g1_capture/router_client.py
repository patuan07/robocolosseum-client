"""The station's side of router.py. Every call is outgoing; nothing here can hold up or stop a run.

An evaluation made with a router has `assigned_by` in its result.json ('router', or 'station' if the router could not be
reached). A background thread sends those results until the router has them, and marks each with router_sent.json.
After that it uploads the videos and the take (marked with router_files.json). Uploads stop, in the middle of a file if
need be, as soon as a controller is busy, and start again later.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Callable

import httpx

from .store import _write_json, sha256

log = logging.getLogger('g1_capture')

SENT = 'router_sent.json'
FILES = 'router_files.json'
CAPTURE_FILES = ('capture.json', 'takes.json', 'approved.json', 'events.jsonl', 'source.*')
CHUNK = 1 << 20
RETRY_S = 30.0


class Paused(Exception):
    """A controller became busy, or the station is closing."""


def evaluation_files(folder: Path, result: dict) -> list[tuple[str, Path]]:
    """What belongs to a saved evaluation: its videos, the requested motion, the original recording and the take.

    Left out: logs, GEM-X's intermediate features, and the robot or simulator run folders in sonic-workspace."""
    capture = folder.parent.parent / result['take']['capture_id']        # <data>/rollouts/<id> -> <data>/<capture>
    take = capture / 'takes' / result['take']['take_id']
    found = [('rollout', folder, p) for pattern in ('*.mp4', 'session.json', 'requested.*')
             for p in folder.glob(pattern)]
    found += [('capture', capture, p) for pattern in CAPTURE_FILES for p in capture.glob(pattern)]
    found += [('take', take, p) for p in take.rglob('*')
              if 'preprocess' not in p.parts and p.suffix not in ('.log', '.tmp', '.part')]
    return sorted((f'{kind}/{p.relative_to(base).as_posix()}', p) for kind, base, p in found
                  if p.is_file() and not p.is_symlink())


class RouterLink:
    def __init__(self, url: str, http: httpx.Client | None = None, retry_s: float = RETRY_S):
        self.url, self.retry_s = url.rstrip('/'), retry_s
        # trust_env=False: a proxy from the environment must not see a loopback call
        self.http = http or httpx.Client(base_url=self.url, timeout=3.0, trust_env=False)
        self.bulk = http or httpx.Client(base_url=self.url, timeout=60.0, trust_env=False)   # file uploads
        self.busy: Callable[[], bool] = lambda: False
        self.wake, self.quit = threading.Event(), threading.Event()
        self.thread: threading.Thread | None = None

    def assign(self, request: dict) -> tuple[str, str] | None:
        """The keys for A and B, or None if the router gave no usable answer."""
        try:
            r = self.http.post('/g1/eval/next', json=request)
            r.raise_for_status()
            a, b = r.json()['A'], r.json()['B']
            if a == b or not {a, b} <= set(request['controllers']):
                raise ValueError('the router answered with controllers that were not offered')
            return a, b
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            log.warning('router: no assignment (%s); the station picks the pair itself', type(e).__name__)
            return None

    def abort(self, rid: str) -> None:
        """Best effort, in the background."""
        def send():
            try:
                self.http.post(f'/g1/eval/{rid}/abort').raise_for_status()
            except httpx.HTTPError as e:
                log.warning('router: could not report discarded evaluation %s (%s)', rid, type(e).__name__)
        threading.Thread(target=send, daemon=True).start()

    def send_pending(self, rollouts: Path) -> int:
        """Send every result the router does not have yet. Returns how many are still waiting."""
        waiting = 0
        for path in sorted(Path(rollouts).glob('*/result.json')):
            mark = path.with_name(SENT)
            if mark.exists():
                continue
            try:
                result = json.loads(path.read_text())
                if 'assigned_by' not in result:
                    continue                              # made without a router
                r = self.http.post(f'/g1/eval/{result["rollout_id"]}/result',
                                   json={**result['router_group'], 'result': result})
                if r.status_code in (400, 409):           # will not get better by retrying
                    log.error('router refused result %s: %s', result['rollout_id'], r.text)
                    _write_json(mark, {'ok': False, 'status': r.status_code, 'detail': r.text})
                    continue
                r.raise_for_status()
                _write_json(mark, {'ok': True, 'url': self.url})
            except (httpx.HTTPError, OSError, ValueError, KeyError) as e:
                log.warning('router: result %s not sent yet (%s)', path.parent.name, type(e).__name__)
                waiting += 1
        return waiting

    def _pause_check(self) -> None:
        if self.quit.is_set() or self.busy():
            raise Paused

    def _chunks(self, path: Path):
        with open(path, 'rb') as f:
            while chunk := f.read(CHUNK):
                self._pause_check()
                yield chunk

    def _upload(self, folder: Path, result: dict) -> None:
        listed = []
        for name, path in evaluation_files(folder, result):
            self._pause_check()
            digest, size = sha256(path), path.stat().st_size
            if self.bulk.head(f'/g1/files/{digest}').status_code != 200:
                self.bulk.put(f'/g1/files/{digest}', content=self._chunks(path),
                              headers={'Content-Length': str(size)}).raise_for_status()
            listed.append({'name': name, 'size': size, 'sha256': digest})
        r = self.bulk.post(f'/g1/eval/{result["rollout_id"]}/files', json={'files': listed})
        if r.status_code != 409:
            r.raise_for_status()
        else:
            log.error('router refused the files of %s: %s', result['rollout_id'], r.text)
        _write_json(folder / FILES, {'ok': r.status_code != 409, 'files': len(listed),
                                     'bytes': sum(f['size'] for f in listed)})

    def upload_pending(self, rollouts: Path) -> int:
        """Upload the files of every result the router has. Returns how many evaluations are still waiting."""
        waiting = 0
        for mark in sorted(Path(rollouts).glob(f'*/{SENT}')):
            folder = mark.parent
            if (folder / FILES).exists():
                continue
            try:
                if not json.loads(mark.read_text())['ok']:
                    continue                              # the router refused the result itself
                self._upload(folder, json.loads((folder / 'result.json').read_text()))
            except Paused:
                return waiting + 1
            except (httpx.HTTPError, OSError, ValueError, KeyError) as e:
                log.warning('router: files of %s not uploaded yet (%s)', folder.name, type(e).__name__)
                waiting += 1
        return waiting

    def start(self, rollouts: Path, busy: Callable[[], bool]) -> None:
        """Send now, after every kick(), and every retry_s; never while a controller is busy."""
        self.busy = busy

        def loop():
            while not self.quit.is_set():
                self.wake.clear()
                if not busy():
                    try:
                        self.send_pending(rollouts)            # all results first: they are small
                        self.upload_pending(rollouts)
                    except Exception:
                        log.exception('router upload')
                self.wake.wait(self.retry_s)
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()

    def kick(self) -> None:
        self.wake.set()

    def close(self) -> None:
        self.quit.set()
        self.wake.set()
        if self.thread:
            self.thread.join(5)
