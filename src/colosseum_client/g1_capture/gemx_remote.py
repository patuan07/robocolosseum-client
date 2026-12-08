"""The station's side of a GEM-X job: send the clip to the router, wait for a worker, fetch what it made.

Only used with --gemx-remote. There is no silent fallback to this PC's GPU: if the router stays unreachable, the take
fails with that reason and can be processed again.
"""
from __future__ import annotations

import contextlib
import hashlib
import time
from pathlib import Path

import httpx

from .router import safe_name
from .store import sha256

POLL_S = 2.0
LOST_S = 120.0            # give up after the router has not answered for this long
LOG = 'gemx.log'          # the worker's log comes back under this name


def put_blob(http: httpx.Client, path: Path) -> dict:
    digest, size = sha256(path), path.stat().st_size
    if http.head(f'/g1/files/{digest}').status_code != 200:
        with open(path, 'rb') as f:
            http.put(f'/g1/files/{digest}', content=iter(lambda: f.read(1 << 20), b''),
                     headers={'Content-Length': str(size)}).raise_for_status()
    return {'sha256': digest, 'size': size}


def get_blob(http: httpx.Client, digest: str, target: Path) -> None:
    """Written only if the bytes have this sha256."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + '.part')
    h = hashlib.sha256()
    try:
        with http.stream('GET', f'/g1/files/{digest}') as r, open(tmp, 'wb') as f:
            r.raise_for_status()
            for chunk in r.iter_bytes():
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest() != digest:
            raise RuntimeError(f'{target.name} arrived damaged')
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


class RemoteGemx:
    def __init__(self, url: str, http: httpx.Client | None = None, poll_s: float = POLL_S, lost_s: float = LOST_S):
        self.http = http or httpx.Client(base_url=url.rstrip('/'), timeout=60.0, trust_env=False)
        self.poll_s, self.lost_s = poll_s, lost_s

    def run(self, clip: Path, out: Path, logf: Path, on_state) -> None:
        """Fill `out` as a local GEM-X run would. on_state('queued' | 'running') as the job moves."""
        try:
            r = self.http.post('/g1/jobs', json={'clip': put_blob(self.http, clip)['sha256']})
            r.raise_for_status()
            jid = r.json()['job_id']
        except httpx.HTTPError as e:
            raise RuntimeError(f'could not send the GEM-X job to the router ({type(e).__name__}). Process again.') from e
        job, shown, heard = None, None, time.monotonic()
        while not job or job['state'] in ('queued', 'running'):
            if job and job['state'] != shown:
                shown = job['state']
                on_state(shown)
            time.sleep(self.poll_s)
            try:
                r = self.http.get(f'/g1/jobs/{jid}')
                r.raise_for_status()
                job, heard = r.json(), time.monotonic()
            except httpx.HTTPError as e:
                if time.monotonic() - heard > self.lost_s:
                    with contextlib.suppress(httpx.HTTPError):
                        self.http.post(f'/g1/jobs/{jid}/cancel')
                    raise RuntimeError('lost the router while waiting for GEM-X. Process again.') from e
        try:
            for f in job.get('files') or []:
                if not safe_name(f['name']):
                    raise RuntimeError('the router listed a bad file name')
                if f['name'] == LOG:
                    part = logf.with_name('gemx_worker.log')
                    get_blob(self.http, f['sha256'], part)
                    with open(logf, 'ab') as log:
                        log.write(part.read_bytes())
                    part.unlink()
                else:
                    get_blob(self.http, f['sha256'], out / f['name'])
        except httpx.HTTPError as e:
            raise RuntimeError(f'could not fetch the GEM-X output ({type(e).__name__}). Process again.') from e
        if job['state'] != 'done':
            raise RuntimeError(f'GEM-X worker: {job.get("error") or job["state"]}')
