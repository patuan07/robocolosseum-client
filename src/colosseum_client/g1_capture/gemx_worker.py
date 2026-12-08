"""Runs GEM-X for jobs queued on the router, one at a time.

    python -m colosseum_client.g1_capture.gemx_worker --router http://127.0.0.1:8790

It only makes outgoing calls. Like the station, it starts GEM-X only when enough GPU memory is free and never evicts
anyone. It waits for that BEFORE it claims a job, so that a busy worker does not hold work another one could do.
"""
from __future__ import annotations

import argparse
import contextlib
import logging
import os
import shlex
import signal
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx

from .gemx_remote import LOG, get_blob, put_blob
from .media import DEFAULT_GEMX_CMD, GPU_MIN_FREE_MB, gpu_free_mb

log = logging.getLogger('g1_capture')

BEAT_S = 10.0
IDLE_S = 3.0


class Worker:
    def __init__(self, http: httpx.Client, cmd_template: str = DEFAULT_GEMX_CMD, min_free_mb: int = GPU_MIN_FREE_MB,
                 name: str = '', beat_s: float = BEAT_S):
        self.http, self.cmd_template, self.min_free_mb, self.beat_s = http, cmd_template, min_free_mb, beat_s
        self.name = name or f'{socket.gethostname()}-{os.getpid()}'

    def step(self) -> bool:
        """Do one job if there is one and the GPU has room. True if a job was claimed."""
        free = gpu_free_mb() if self.min_free_mb else None
        if free is not None and free < self.min_free_mb:
            return False
        r = self.http.post('/g1/jobs/claim', json={'worker': self.name})
        r.raise_for_status()
        job = r.json()['job']
        if not job:
            return False
        log.info('job %s', job['job_id'])
        self._do(job)
        return True

    def _do(self, job: dict) -> None:
        lost, finished = threading.Event(), threading.Event()
        url = f'/g1/jobs/{job["job_id"]}'

        def beat():
            while not finished.wait(self.beat_s):
                with contextlib.suppress(httpx.HTTPError):      # a short outage is not the end of the job
                    if self.http.post(f'{url}/heartbeat', json={'worker': self.name}).status_code in (404, 409):
                        lost.set()
                        return

        with tempfile.TemporaryDirectory(prefix='gemx-') as tmp:
            clip, out, logf = Path(tmp) / 'clip.mp4', Path(tmp) / 'gemx', Path(tmp) / LOG
            out.mkdir()
            thread = threading.Thread(target=beat, daemon=True)
            thread.start()
            try:
                error = ''
                try:
                    get_blob(self.http, job['clip'], clip)
                    self._gemx(clip, out, logf, lost)
                    if not (out / 'clip' / 'hpe_results.pt').exists():
                        error = 'GEM-X produced no hpe_results.pt (see gemx.log)'
                except (OSError, RuntimeError, httpx.HTTPError) as e:
                    error = f'{type(e).__name__}: {e}'
                if lost.is_set():
                    log.warning('job %s was cancelled or given to someone else', job['job_id'])
                    return
                made = [(p.relative_to(out).as_posix(), p) for p in sorted(out.rglob('*'))
                        if p.is_file() and not p.is_symlink() and 'preprocess' not in p.parts]
                made += [(LOG, logf)] if logf.exists() else []
                files = [{'name': name, **put_blob(self.http, p)} for name, p in made]
                self.http.post(f'{url}/finish', json={'worker': self.name, 'error': error,
                                                      'files': files}).raise_for_status()
            finally:
                finished.set()
                thread.join(5)

    def _gemx(self, clip: Path, out: Path, logf: Path, lost: threading.Event) -> None:
        cmd = 'nice -n 10 ' + self.cmd_template.format(clip=shlex.quote(str(clip)), out=shlex.quote(str(out)))
        env = {k: v for k, v in os.environ.items() if k != 'LD_LIBRARY_PATH'}
        for attempt in (1, 2):      # a fresh process gets a clean GPU if the first ran out, as in the station
            with open(logf, 'a') as lf:
                lf.write(f'\n=== attempt {attempt} on {self.name}: {cmd}\n')
                lf.flush()
                proc = subprocess.Popen(cmd, shell=True, stdout=lf, stderr=subprocess.STDOUT, env=env,
                                        start_new_session=True)
                try:
                    while proc.poll() is None:
                        if lost.wait(0.2):
                            return
                finally:
                    if proc.poll() is None:                     # cancelled, or the worker is being stopped
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
            if (out / 'clip' / 'hpe_results.pt').exists():
                return


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--router', default='http://127.0.0.1:8790')
    p.add_argument('--gemx-cmd', default=DEFAULT_GEMX_CMD, help='command template with {clip} and {out}')
    p.add_argument('--gpu-min-free-mb', type=int, default=GPU_MIN_FREE_MB)
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    worker = Worker(httpx.Client(base_url=a.router.rstrip('/'), timeout=60.0, trust_env=False), a.gemx_cmd,
                    a.gpu_min_free_mb)
    print(f'GEM-X worker {worker.name}: taking jobs from {a.router}')
    try:
        while True:
            try:
                busy = worker.step()
            except (httpx.HTTPError, OSError, ValueError, KeyError) as e:
                log.warning('router: %s', type(e).__name__)
                busy = False
            if not busy:
                time.sleep(IDLE_S)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
