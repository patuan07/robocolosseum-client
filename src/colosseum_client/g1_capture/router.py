"""Local stand-in for a Router: picks the A/B pair of a G1 evaluation, keeps the results, and queues GEM-X jobs.

    python -m colosseum_client.g1_capture.router --data ~/g1_router
    python -m colosseum_client.g1_capture.server ... --router http://127.0.0.1:8790

This is NOT the RoboColosseum Router and does not speak its API. It has no authentication and listens on loopback only.
It never talks to a robot and never sends joint values.

<data>/evaluations/<rollout id>.json holds one evaluation: the assignment, the result, then the list of its files. The
id is the station's rollout id. <data>/blobs/<sha256> holds the file contents: a take used by many evaluations is stored
once, and a take that changes later does not overwrite what an earlier evaluation used. <data>/jobs/<id>.json is one
GEM-X job: the station queues it, a gemx_worker.py claims it and keeps it alive with heartbeats. No route returns which controllers were assigned to an evaluation that is open, so the operator stays blind.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import random
import re
import secrets
import threading
import time
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .store import _write_json

ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')
SHA = re.compile(r'[0-9a-f]{64}')
MAX_FILE = 4 << 30
LEASE_S = 60.0             # a running job without a heartbeat for this long goes back in the queue
MAX_CLAIMS = 2
GROUP = ('campaign', 'mode', 'input')        # evaluations are only balanced against others that agree on these


class Records:
    def __init__(self, root: Path):
        self.dir = Path(root).expanduser() / 'evaluations'
        self.dir.mkdir(parents=True, exist_ok=True)
        self.blobs = self.dir.parent / 'blobs'
        self.blobs.mkdir(exist_ok=True)
        self.lock = threading.Lock()

    def path(self, rid: str) -> Path:
        if not ID.fullmatch(rid):
            raise HTTPException(400, 'bad evaluation id')
        return self.dir / f'{rid}.json'

    def blob(self, sha: str) -> Path:
        if not SHA.fullmatch(sha):
            raise HTTPException(400, 'bad sha256')
        return self.blobs / sha

    def get(self, rid: str) -> dict | None:
        path = self.path(rid)
        return json.loads(path.read_text()) if path.exists() else None

    def put(self, doc: dict) -> None:
        _write_json(self.path(doc['rollout_id']), doc)

    def all(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in sorted(self.dir.glob('*.json'))]

    def pick(self, group: dict, take: list, pool: list[str]) -> tuple[str, str]:
        """The least compared pair, in random order (which one is A says nothing).

        Fewest on this take first, then the two controllers that were evaluated least, then the rarest pair. Open and
        held evaluations count, so that two stations do not get the same pair; discarded ones and dry runs do not."""
        on_take: dict[tuple, int] = {}
        pairs: dict[tuple, int] = {}
        single: dict[str, int] = {}
        for doc in self.all():
            if doc.get('state') == 'aborted' or doc.get('dry_run') or any(doc.get(k) != group[k] for k in GROUP):
                continue
            pair = tuple(sorted(doc['controllers']))
            pairs[pair] = pairs.get(pair, 0) + 1
            if doc['take'] == take:
                on_take[pair] = on_take.get(pair, 0) + 1
            for key in pair:
                single[key] = single.get(key, 0) + 1
        rng = random.SystemRandom()
        best = min(itertools.combinations(sorted(pool), 2),
                   key=lambda p: (on_take.get(p, 0), single.get(p[0], 0) + single.get(p[1], 0), pairs.get(p, 0),
                                  rng.random()))
        a, b = rng.sample(best, 2)
        return a, b


def safe_name(name: str) -> bool:
    """A relative path that stays inside the folder it is written to."""
    return bool(name) and '\\' not in name and all(p not in ('', '.', '..') for p in name.split('/'))


class Jobs:
    def __init__(self, root: Path, lease_s: float = LEASE_S):
        self.dir = Path(root).expanduser() / 'jobs'
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock, self.lease_s = threading.Lock(), lease_s

    def put(self, job: dict) -> None:
        _write_json(self.dir / f'{job["job_id"]}.json', job)

    def get(self, jid: str) -> dict:
        """Call with the lock held. Notices a worker that went quiet."""
        if not ID.fullmatch(jid) or not (path := self.dir / f'{jid}.json').exists():
            raise HTTPException(404, 'no such job')
        job = json.loads(path.read_text())
        if job['state'] == 'running' and time.time() - job['beat'] > self.lease_s:
            if job['claims'] >= MAX_CLAIMS:
                job.update(state='failed', error='the worker stopped responding')
            else:
                job.update(state='queued', worker=None)
            self.put(job)
        return job

    def claim(self, worker: str) -> dict | None:
        jobs = [self.get(p.stem) for p in self.dir.glob('*.json')]
        waiting = sorted((j for j in jobs if j['state'] == 'queued'), key=lambda j: j['created'])
        if not waiting:
            return None
        job = waiting[0]
        job.update(state='running', worker=worker, beat=time.time(), claims=job['claims'] + 1)
        self.put(job)
        return job

    def owned(self, jid: str, worker: str) -> dict:
        job = self.get(jid)
        if job['state'] != 'running' or job['worker'] != worker:
            raise HTTPException(409, 'this job is not yours any more')
        return job


def create_router(root: Path, lease_s: float = LEASE_S) -> FastAPI:
    app = FastAPI(title='G1 stand-in router')
    records = Records(root)
    jobs = Jobs(root, lease_s)

    @app.middleware('http')
    async def no_browsers(request: Request, call_next):
        """Only the station calls this. A web page that is open on this PC must not be able to."""
        if request.headers.get('origin') is not None or request.url.hostname not in ('127.0.0.1', 'localhost', 'testserver'):
            return JSONResponse({'detail': 'not for browsers'}, status_code=403)
        return await call_next(request)

    @app.post('/g1/eval/next')
    def next_pair(body: dict = Body(...)):
        try:
            rid, pool = str(body['rollout_id']), sorted({str(k) for k in body['controllers']})
            group = {k: str(body[k]) for k in GROUP}
            take = [str(body['take']['capture_id']), str(body['take']['take_id'])]
        except (KeyError, TypeError):
            raise HTTPException(400, 'need rollout_id, campaign, mode, input, take and controllers')
        if len(pool) < 2:
            raise HTTPException(400, 'need at least two controllers')
        with records.lock:
            doc = records.get(rid)
            if doc is None:
                a, b = records.pick(group, take, pool)
                doc = {'rollout_id': rid, **group, 'take': take, 'operator': str(body.get('operator') or ''),
                       'controllers': [a, b], 'assigned_by': 'router', 'assigned_at': time.time(), 'state': 'open'}
                records.put(doc)
            elif doc['state'] not in ('open', 'held') or doc['take'] != take or not set(doc['controllers']) <= set(pool):
                raise HTTPException(409, 'this evaluation id was already used')
        return dict(zip('AB', doc['controllers']))      # asked again (a lost reply): the same answer

    @app.post('/g1/eval/{rid}/result')
    def result(rid: str, body: dict = Body(...)):
        """Also accepts a pair the station picked by itself: it was offline, or the router's reply came too late."""
        try:
            res = body['result']
            group = {k: str(body[k]) for k in GROUP}
            take = [str(res['take']['capture_id']), str(res['take']['take_id'])]
            controllers = [str(res['sides'][x]['controller']) for x in 'AB']
            matches = res['rollout_id'] == rid
        except (KeyError, TypeError):
            raise HTTPException(400, 'need campaign, mode, input and a result with take and sides')
        if not matches:
            raise HTTPException(400, 'the result belongs to another evaluation')
        with records.lock:
            doc = records.get(rid)
            if doc and doc.get('result') is not None:
                if doc['result'] != res:
                    raise HTTPException(409, 'a different result is already saved')
                return {'ok': True}
            own = res.get('assigned_by') == 'station'    # the station says it never used an assignment
            if doc and (doc['take'] != take or (doc['controllers'] != controllers and not own)):
                raise HTTPException(409, 'the result does not match the assignment')
            if doc and own:                              # record what actually ran
                doc.update(router_picked=doc['controllers'], controllers=controllers, assigned_by='station')
            doc = doc or {'rollout_id': rid, **group, 'take': take, 'operator': str(res.get('operator') or ''),
                          'controllers': controllers, 'assigned_by': 'station'}
            doc.update(state='done', dry_run=bool(res.get('dry_run')), result=res, received_at=time.time())
            records.put(doc)
        return {'ok': True}

    @app.post('/g1/eval/{rid}/abort')
    def abort(rid: str):
        with records.lock:
            doc = records.get(rid)
            if doc and doc['state'] in ('open', 'held'):
                doc['state'] = 'aborted'
                records.put(doc)
        return {'ok': True}

    @app.post('/g1/eval/{rid}/hold')
    def hold(rid: str):
        """The station saved it with an empty text box: not scored yet and not sent. It keeps counting for pairing, like
        an open one, so its take and pair are not offered again. The result moves it to done; abort discards it."""
        with records.lock:
            doc = records.get(rid)
            if doc and doc['state'] == 'open':
                doc['state'] = 'held'
                doc['held_at'] = time.time()
                records.put(doc)
        return {'ok': True}

    @app.head('/g1/files/{sha}')
    def has_file(sha: str):
        if not records.blob(sha).exists():
            raise HTTPException(404, 'not here')
        return Response()

    @app.put('/g1/files/{sha}')
    async def put_file(sha: str, request: Request):
        """Kept only if the bytes that arrived have this sha256, so a broken upload leaves nothing behind."""
        target = records.blob(sha)
        tmp = target.with_name(f'{sha}.{secrets.token_hex(4)}.part')
        digest, size = hashlib.sha256(), 0
        try:
            with open(tmp, 'wb') as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise HTTPException(413, 'file too large')
                    digest.update(chunk)
                    f.write(chunk)
            if digest.hexdigest() != sha:
                raise HTTPException(400, 'the content does not match its sha256')
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
        return {'ok': True}

    @app.get('/g1/files/{sha}')
    def get_file(sha: str):
        if not records.blob(sha).exists():
            raise HTTPException(404, 'not here')
        return FileResponse(records.blob(sha), media_type='application/octet-stream')

    def listing(body: dict) -> list[dict]:
        try:
            listed = [{'name': str(f['name']), 'size': int(f['size']), 'sha256': str(f['sha256'])} for f in body['files']]
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, 'need files with name, size and sha256')
        for f in listed:
            if not safe_name(f['name']):
                raise HTTPException(400, 'bad file name')
            path = records.blob(f['sha256'])
            if not path.exists() or path.stat().st_size != f['size']:
                raise HTTPException(425, f'not uploaded yet: {f["name"]}')
        return listed

    @app.post('/g1/jobs')
    def new_job(body: dict = Body(...)):
        clip = str(body.get('clip') or '')
        if not records.blob(clip).exists():
            raise HTTPException(425, 'upload the clip first')
        job = {'job_id': f'{time.strftime("%Y%m%d-%H%M%S")}-{secrets.token_hex(4)}', 'kind': 'gemx', 'clip': clip,
               'state': 'queued', 'created': time.time(), 'claims': 0, 'worker': None}
        with jobs.lock:
            jobs.put(job)
        return job

    @app.post('/g1/jobs/claim')
    def claim(body: dict = Body(...)):
        with jobs.lock:
            return {'job': jobs.claim(str(body.get('worker') or '?'))}

    @app.get('/g1/jobs/{jid}')
    def get_job(jid: str):
        with jobs.lock:
            return jobs.get(jid)

    @app.post('/g1/jobs/{jid}/heartbeat')
    def heartbeat(jid: str, body: dict = Body(...)):
        with jobs.lock:
            job = jobs.owned(jid, str(body.get('worker')))
            job['beat'] = time.time()
            jobs.put(job)
        return {'ok': True}

    @app.post('/g1/jobs/{jid}/finish')
    def finish(jid: str, body: dict = Body(...)):
        error = str(body.get('error') or '')[-2000:]
        listed = listing(body)
        with jobs.lock:
            job = jobs.owned(jid, str(body.get('worker')))
            job.update(state='failed' if error else 'done', error=error, files=listed, finished=time.time())
            jobs.put(job)
        return {'ok': True}

    @app.post('/g1/jobs/{jid}/cancel')
    def cancel(jid: str):
        with jobs.lock:
            job = jobs.get(jid)
            if job['state'] in ('queued', 'running'):
                job['state'] = 'cancelled'
                jobs.put(job)
        return {'ok': True}

    @app.post('/g1/eval/{rid}/files')
    def files(rid: str, body: dict = Body(...)):
        """Which uploaded files belong to this evaluation."""
        listed = listing(body)
        with records.lock:
            doc = records.get(rid)
            if doc is None or doc.get('result') is None:
                raise HTTPException(425, 'the result has to come first')
            if doc.get('files', listed) != listed:
                raise HTTPException(409, 'a different file list is already saved')
            doc['files'] = listed
            records.put(doc)
        return {'ok': True}

    @app.get('/g1/status')
    def status():
        """Counts only."""
        count: dict[str, int] = {}
        for doc in records.all():
            count[doc['state']] = count.get(doc['state'], 0) + 1
        return {'evaluations': count}

    return app


def main() -> None:
    import uvicorn

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--data', type=Path, default=Path('~/g1_router'))
    p.add_argument('--port', type=int, default=8790)
    a = p.parse_args()
    app = create_router(a.data)
    print(f'G1 stand-in router: http://127.0.0.1:{a.port}  (data {a.data.expanduser()})')
    uvicorn.run(app, host='127.0.0.1', port=a.port, log_level='warning')


if __name__ == '__main__':
    main()
