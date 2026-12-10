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
from urllib.parse import quote

import httpx

from .store import _write_json, sha256

log = logging.getLogger('g1_capture')

SENT = 'router_sent.json'
FILES = 'router_files.json'
CAPTURE_FILES = ('capture.json', 'takes.json', 'approved.json', 'events.jsonl', 'source.*')
CHUNK = 1 << 20
RETRY_S = 30.0


class Waiting(Exception):
    """The result cannot be sent yet (for example, its take has no instruction), but may be later."""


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
    def __init__(self, url: str, http: httpx.Client | None = None, retry_s: float = RETRY_S,
                 headers: dict | None = None):
        self.url, self.retry_s = url.rstrip('/'), retry_s
        # trust_env=False: a proxy from the environment must not see a loopback call
        self.http = http or httpx.Client(base_url=self.url, timeout=3.0, trust_env=False, headers=headers)
        self.bulk = http or httpx.Client(base_url=self.url, timeout=60.0, trust_env=False, headers=headers)   # file uploads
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

    def _post_result(self, result: dict) -> httpx.Response:
        return self.http.post(f'/g1/eval/{result["rollout_id"]}/result', json={**result['router_group'], 'result': result})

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
                r = self._post_result(result)
                if r is None:                             # not for the router (a dry run)
                    _write_json(mark, {'ok': False, 'skipped': 'not sent'})
                    continue
                if r.status_code in (400, 409, 422):      # will not get better by retrying
                    log.error('router refused result %s: %s', result['rollout_id'], r.text)
                    _write_json(mark, {'ok': False, 'status': r.status_code, 'detail': r.text})
                    continue
                r.raise_for_status()
                _write_json(mark, {'ok': True, 'url': self.url})
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, Waiting) as e:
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


class ColosseumLink(RouterLink):
    """The same, speaking the real client API (/api/eval/...) instead of /g1/...: what docs/g1-vs-robocolosseum.md calls
    "what the real Router would be sent". Files and GEM-X jobs still use the /g1 routes, which are our own.

    Sent: robot g1, the Open track, the take's instruction (as it is when the result is sent), one constant scene, the
    evaluator, the institution and country of the client token, the one camera role `rollout_view`, and `test` (true for
    anything but a real G1). The result is the standard one: success and partial success per side, the preference, and
    one feedback text. Everything else stays in result.json here. The take's difficulty (1 to 10) is read from the take
    when the result is sent, so a rating changed later applies to evaluations sent after that. Our extra `x_g1` key
    carries what the real Router has no place for (see router.py); remove it where the real Router is the target."""

    ROBOT, TRACK, CAMERAS = 'g1', 'open', ['rollout_view']

    def __init__(self, url: str, token: str, institution: str, evaluator: str, country: str = 'SG',
                 scene: str = 'Unitree G1 whole-body tracking of a reference motion', http: httpx.Client | None = None,
                 retry_s: float = RETRY_S, take_now: Callable[[str, str], dict | None] = lambda cid, tid: None):
        super().__init__(url, http, retry_s, headers={'Authorization': f'Bearer {token}',
                                                      'X-Colosseum-Institution': quote(institution.strip(), safe='')})
        self.institution, self.evaluator, self.country, self.scene = institution.strip(), evaluator.strip(), country, scene
        self.take_now = take_now                       # (capture_id, take_id) -> the take as it is now

    def _request(self, mode: str, instruction: str) -> dict:
        return {'robot_id': self.ROBOT, 'track': self.TRACK, 'instruction': instruction.strip(), 'scene': self.scene,
                'evaluator': self.evaluator, 'institution': self.institution, 'country': self.country,
                'inference_mode': 'local', 'test': mode != 'real', 'recording': False, 'cameras': self.CAMERAS}

    def assign(self, request: dict) -> tuple[str, str] | None:
        try:
            body = {**self._request(request['mode'], request.get('instruction') or ''),
                    'x_g1': {k: request[k] for k in ('rollout_id', 'campaign', 'mode', 'input', 'take', 'controllers')}}
            r = self.http.post('/api/eval/next', json=body)
            r.raise_for_status()
            a, b = r.json()['x_g1']['A'], r.json()['x_g1']['B']
            if a == b or not {a, b} <= set(request['controllers']):
                raise ValueError('the router answered with controllers that were not offered')
            return a, b
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            log.warning('router: no assignment (%s); the station picks the pair itself', type(e).__name__)
            return None

    def abort(self, rid: str) -> None:
        def send():
            try:
                self.http.post(f'/api/eval/assignments/{rid}/abort', json={'reason': 'discarded by the operator'}
                               ).raise_for_status()
            except httpx.HTTPError as e:
                log.warning('router: could not report discarded evaluation %s (%s)', rid, type(e).__name__)
        threading.Thread(target=send, daemon=True).start()

    def payload(self, result: dict) -> dict:
        """The standard result, from our scores. Raises KeyError or TypeError for a result that has no such scores."""
        sides = result['sides']
        feedback = (f'Policy A feedback: {sides["A"].get("observations") or ""}; '
                    f'Policy B feedback: {sides["B"].get("observations") or ""}; '
                    f'Comparison: {result.get("reason") or ""}')
        return {'outcomes': {x: {'success': bool(sides[x]['success']), 'partial_success': sides[x]['follow'] / 100}
                             for x in 'AB'},
                'preference': result['preference'], 'feedback': feedback}

    def _post_result(self, result: dict):
        if result.get('dry_run'):
            return None                                 # one controller against itself: nothing to compare
        take = self.take_now(result['take']['capture_id'], result['take']['take_id']) or result['take']
        instruction = (take.get('instruction') or '').strip()
        if not instruction:
            raise Waiting('the take has no instruction')
        try:
            body = self.payload(result)
        except (KeyError, TypeError):
            return httpx.Response(400, text='this result has no success or follow score to send')
        mode = result['router_group']['mode']
        body['x_g1'] = {'difficulty': take.get('difficulty'), 'controllers': [result['sides'][x]['controller'] for x in 'AB'],
                        'assigned_by': result['assigned_by'], 'take': {k: result['take'][k] for k in ('capture_id', 'take_id')},
                        **{k: result['router_group'][k] for k in ('campaign', 'mode', 'input')},
                        'request': self._request(mode, instruction)}
        return self.http.post(f'/api/eval/assignments/{result["rollout_id"]}/result', json=body)
