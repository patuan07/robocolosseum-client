"""FastAPI app and entry point of the G1 capture station (127.0.0.1 only).

  .venv/bin/python -m colosseum_client.g1_capture.server --campaign pilot-1 --operator tuan
  open http://127.0.0.1:8780
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .media import (DEFAULT_GEMX_CMD, GPU_MIN_FREE_MB, GemxQueue, VideoPreview, check_upload, gpu_free_mb, gpu_processes,
                    normalize, probe)
from .pico import (DEFAULT_GEMX_PYTHON, DEFAULT_PREVIEW, DEFAULT_PYTHON, DEFAULT_VIDEO_PREVIEW, DEFAULT_WORKER, SONIC,
                   PicoSession, Voice)
from .store import CATEGORIES, TAKE_EDITABLE, Store

log = logging.getLogger('g1_capture')
STATIC = Path(__file__).resolve().parent / 'static'
SOURCE_EXTS = ('mp4', 'webm', 'mov', 'mkv')
MAX_UPLOAD = 4 << 30
MIN_DISK_GB = 5
MAX_TAKE_S = 20
WS_HZ = 30
BUSY = ('queued', 'running', 'waiting_gpu')
GEMX_VENV = SONIC / 'GEM-X/.venv'
MANUAL = {
    'video': [('tripod', 'Camera on a tripod at hip height'),
              ('framing', 'Whole body visible at the far edge of the taped area')],
    'pico': [('battery', 'Headset and controller batteries are OK'),
             ('calibration', 'Body calibration done for this wearer')],
}


# ---------------------------------------------------------------- versions pinned into every capture
def _git(path: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(['git', '-C', str(path), *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def git_version(path: Path) -> dict:
    status = _git(path, 'status', '--porcelain')
    return {'commit': _git(path, 'rev-parse', 'HEAD'), 'dirty': bool(status)}


def collect_versions() -> dict:
    retarget = SONIC / 'scripts/rm_jump/pico_retarget.py'
    return {'client': git_version(Path(__file__).resolve().parents[3]),
            'sonic-workspace': git_version(SONIC),
            'gem-x': git_version(SONIC / 'GEM-X'),
            'pico_retarget_sha256': hashlib.sha256(retarget.read_bytes()).hexdigest() if retarget.exists() else None}


# ---------------------------------------------------------------- PICO preview jobs
class PreviewRunner:
    """Builds preview.json for PICO takes, one at a time (CPU only), recording state on the take like GemxQueue."""

    def __init__(self, store: Store, python: Path, script: Path):
        self.store, self.python, self.script = store, Path(python), Path(script)
        self.pool = ThreadPoolExecutor(max_workers=1)

    def submit(self, cid: str, tid: str) -> dict:
        t = self.store.update_take(cid, tid, processing={'state': 'queued', 'queued': time.time()})
        self.pool.submit(self._run, cid, tid)
        return t

    def _set(self, cid: str, tid: str, **p) -> None:
        take = next(t for t in self.store.takes(cid) if t['take_id'] == tid)
        self.store.update_take(cid, tid, processing={**(take.get('processing') or {}), **p})

    def _run(self, cid: str, tid: str) -> None:
        try:
            take = next(t for t in self.store.takes(cid) if t['take_id'] == tid)
            out = self.store.take_dir(cid, tid) / 'preview.json'
            self._set(cid, tid, state='running', started=time.time(), in_s=take['in_s'], out_s=take['out_s'],
                      stale=False, error=None)
            r = subprocess.run([str(self.python), str(self.script), str(self.store.path(cid) / 'source.bin'),
                                '--from', str(take['in_s']), '--to', str(take['out_s']), '--out', str(out)],
                               capture_output=True, text=True, timeout=900)
            if r.returncode != 0 or not out.exists():
                raise RuntimeError(r.stderr.strip()[-500:] or f'preview exited with {r.returncode}')
            report = json.loads(out.read_text()).get('report')
            self._set(cid, tid, state='done', finished=time.time(), preview=f'takes/{tid}/preview.json', report=report)
        except (OSError, RuntimeError, ValueError, StopIteration, subprocess.SubprocessError) as e:
            log.exception('preview job failed')
            with contextlib.suppress(KeyError):     # the take may have been deleted meanwhile
                self._set(cid, tid, state='failed', error=str(e)[-500:], finished=time.time())


# ---------------------------------------------------------------- helpers
def _duration(meta: dict) -> float | None:
    return (meta.get('work') or {}).get('duration') or meta.get('duration')


def _take_fields(body: dict, meta: dict) -> dict:
    """Validated editable fields of a take (the Store checks verdict and category)."""
    bad = set(body) - TAKE_EDITABLE
    if bad:
        raise ValueError(f'not editable: {sorted(bad)}')
    if body.get('difficulty') not in (None, 1, 2, 3):
        raise ValueError('difficulty must be 1, 2, 3 or null')
    if body.get('flight') not in (None, True, False):
        raise ValueError('flight must be true, false or null')
    for k in ('label', 'note'):
        if k in body and not isinstance(body[k], str):
            raise ValueError(f'{k} must be text')
    dur = _duration(meta)
    for k in ('in_s', 'out_s'):
        if k in body:
            if isinstance(body[k], bool) or not isinstance(body[k], (int, float)):
                raise ValueError(f'{k} must be a number of seconds')
            if dur and body[k] > dur + 0.05:
                raise ValueError(f'{k}={body[k]} is beyond the {dur} s recording')
    return body


def _disk_check(root: Path) -> dict:
    free = shutil.disk_usage(root).free / 1e9
    return {'id': 'disk', 'label': f'Disk free at the data folder ≥ {MIN_DISK_GB} GB', 'ok': free >= MIN_DISK_GB,
            'detail': f'{free:.1f} GB free'}


class GpuInfo:
    """nvidia-smi is slowish; the page polls, so cache for a few seconds."""

    def __init__(self):
        self.at, self.value = 0.0, {'free_mb': None, 'processes': []}

    def get(self) -> dict:
        if time.time() - self.at > 5:
            self.value = {'free_mb': gpu_free_mb(), 'processes': gpu_processes()}
            self.at = time.time()
        return self.value


# ---------------------------------------------------------------- app
def create_app(store: Store, pico: PicoSession, gemx: GemxQueue, preview_python: Path, preview_script: Path,
               operator: str = '') -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield
        if pico.proc is not None:
            await run_in_threadpool(pico.stop)      # finalizes the recording, never leaves a half-written source

    app = FastAPI(title='G1 capture station', lifespan=lifespan)
    previews = PreviewRunner(store, preview_python, preview_script)
    gpu = GpuInfo()

    @app.exception_handler(KeyError)
    async def _not_found(_req, e: KeyError):
        return JSONResponse({'detail': f'not found: {e.args[0] if e.args else ""}'}, status_code=404)

    @app.exception_handler(ValueError)
    async def _bad_request(_req, e: ValueError):
        return JSONResponse({'detail': str(e)}, status_code=400)

    @app.exception_handler(RuntimeError)
    async def _conflict(_req, e: RuntimeError):
        return JSONResponse({'detail': str(e)}, status_code=409)

    def take_of(cid: str, tid: str) -> dict:
        for t in store.takes(cid):
            if t['take_id'] == tid:
                return t
        raise KeyError(tid)

    # ------------------------------------------------------------ pages and state
    @app.get('/')
    def index():
        return FileResponse(STATIC / 'index.html', headers={'Cache-Control': 'no-cache'})

    @app.get('/api/state')
    def state():
        return {'campaign': store.campaign, 'versions': store.versions, 'operator': operator,
                'pico': {'running': pico.running, 'capture_id': pico.cid, 'stats': pico.stats,
                         'available_problems': pico.available()},
                'gemx': {'queue': gemx.position(), 'current': gemx.current},
                'gpu': gpu.get(), 'categories': CATEGORIES, 'gpu_min_free_mb': gemx.min_free_mb}

    @app.get('/api/preflight')
    def preflight(kind: str):
        if kind not in ('pico', 'video'):
            raise ValueError("kind must be 'pico' or 'video'")
        checks = [_disk_check(store.root)]
        if kind == 'video':
            for tool in ('ffmpeg', 'ffprobe'):
                checks.append({'id': tool, 'label': f'{tool} installed', 'ok': shutil.which(tool) is not None,
                               'detail': shutil.which(tool) or 'not on PATH'})
            checks.append({'id': 'gemx', 'label': 'GEM-X environment exists', 'ok': GEMX_VENV.is_dir(),
                           'detail': str(GEMX_VENV)})
            info = gpu.get()
            free = info['free_mb']
            others = ', '.join(f"{p['name']} {p['mb']} MB" for p in info['processes']) or 'none'
            checks.append({'id': 'gpu', 'label': f'GPU memory free ≥ {gemx.min_free_mb} MB (informational: '
                           'GEM-X waits for the GPU)', 'ok': free is not None and free >= gemx.min_free_mb,
                           'info': True, 'detail': f'{free} MB free; other processes: {others}'})
        else:
            checks += pico.preflight()
        checks += [{'id': k, 'label': label, 'ok': False, 'manual': True, 'detail': ''} for k, label in MANUAL[kind]]
        return checks

    # ------------------------------------------------------------ captures
    @app.post('/api/captures')
    def create_capture(body: dict = Body(...)):
        kind = body.get('kind')
        if kind not in ('upload', 'webcam'):
            raise ValueError("kind must be 'upload' or 'webcam' (PICO captures start with /api/pico/start)")
        return store.create(kind, operator=body.get('operator') or operator, note=body.get('note') or '')

    @app.get('/api/captures')
    def list_captures():
        return store.list()

    @app.get('/api/captures/{cid}')
    def get_capture(cid: str):
        return {'meta': store.meta(cid), 'takes': store.takes(cid)}

    @app.put('/api/captures/{cid}/source')
    async def put_source(cid: str, request: Request, ext: str):
        meta = store.meta(cid)
        if ext not in SOURCE_EXTS:
            raise ValueError(f'ext must be one of {SOURCE_EXTS}')
        if meta['kind'] == 'pico':
            raise RuntimeError('PICO captures record their own source')
        if meta['source']:
            raise RuntimeError('this capture already has a source file')
        name = f'source.{ext}'
        path = store.path(cid) / name
        size = 0
        try:
            with open(path, 'wb') as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, f'upload exceeds {MAX_UPLOAD >> 30} GB')
                    f.write(chunk)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        if size == 0:
            path.unlink()
            raise ValueError('empty upload')
        meta = await run_in_threadpool(store.finalize_source, cid, name)
        meta = store.update_meta(cid, state='normalizing')
        threading.Thread(target=ingest, args=(cid, path), daemon=True).start()
        return meta

    def ingest(cid: str, src: Path) -> None:
        """probe -> check -> normalize -> check again on the normalized copy (webm has no duration before that)."""
        try:
            meta = store.meta(cid)
            info = probe(src)
            reasons = check_upload(info) if meta['kind'] == 'upload' or info['duration'] else []
            if not reasons:
                work = normalize(src, store.path(cid) / 'work.mp4')
                fps_info = info if meta['kind'] == 'upload' else work    # browser webm frame rates are unreliable
                reasons = check_upload({**work, 'width': info['width'], 'height': info['height'],
                                        'fps': fps_info['fps']})
            if reasons:
                store.log(cid, 'upload_rejected', reasons=reasons)
                store.update_meta(cid, state='rejected', reasons=reasons, source_probe=info)
                return
            store.update_meta(cid, state='ready', source_probe=info, work={'file': 'work.mp4', **work})
            clamp_markers(cid, work['duration'])
            store.log(cid, 'work_ready', **work)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
            log.exception('ingest failed')
            store.log(cid, 'ingest_failed', error=str(e))
            store.update_meta(cid, state='failed', error=str(e)[-500:])

    def clamp_markers(cid: str, dur: float) -> None:
        """Live markers may have been added before the duration was known."""
        for t in store.takes(cid):
            if t['origin'] == 'live-marker' and t['out_s'] > dur:
                if t['in_s'] < dur - 0.1:
                    store.update_take(cid, t['take_id'], out_s=round(dur, 4))
                else:
                    store.delete_take(cid, t['take_id'])

    @app.post('/api/captures/{cid}/live_markers')
    def live_markers(cid: str, markers: list[dict] = Body(...)):
        meta = store.meta(cid)
        dur = _duration(meta)
        spans = []
        for m in markers:
            try:
                a, b = float(m['in_s']), float(m['out_s'])
            except (KeyError, TypeError, ValueError):
                raise ValueError('each marker needs numeric in_s and out_s') from None
            if dur:
                b = min(b, dur)
            if not 0 <= a < b:
                raise ValueError(f'marker {m} is not a valid range inside the recording')
            spans.append((a, b))
        return [store.add_take(cid, a, b, origin='live-marker') for a, b in spans]

    # ------------------------------------------------------------ takes
    @app.post('/api/captures/{cid}/takes')
    def add_take(cid: str, body: dict = Body(...)):
        meta = store.meta(cid)
        if 'in_s' not in body or 'out_s' not in body:
            raise ValueError('in_s and out_s are required')
        fields = _take_fields(body, meta)
        in_s, out_s = fields.pop('in_s'), fields.pop('out_s')
        t = store.add_take(cid, in_s, out_s, origin='manual')
        return store.update_take(cid, t['take_id'], **fields) if fields else t

    @app.patch('/api/captures/{cid}/takes/{tid}')
    def patch_take(cid: str, tid: str, body: dict = Body(...)):
        return store.update_take(cid, tid, **_take_fields(body, store.meta(cid)))

    @app.delete('/api/captures/{cid}/takes/{tid}')
    def delete_take(cid: str, tid: str):
        store.delete_take(cid, tid)
        shutil.rmtree(store.path(cid) / 'takes' / tid, ignore_errors=True)   # derived data only
        return {'deleted': tid}

    @app.post('/api/captures/{cid}/takes/{tid}/process')
    def process_take(cid: str, tid: str):
        meta, take = store.meta(cid), take_of(cid, tid)
        if meta['state'] != 'ready':
            raise RuntimeError(f"capture is {meta['state']}, not ready")
        if (take.get('processing') or {}).get('state') in BUSY:
            raise RuntimeError('this take is already being processed')
        length = take['out_s'] - take['in_s']
        if length > MAX_TAKE_S + 0.05:      # approval needs processing, so longer takes never reach the robot
            raise RuntimeError(f'take is {length:.1f} s; the limit is {MAX_TAKE_S} s. Trim it or split it.')
        return (previews if meta['kind'] == 'pico' else gemx).submit(cid, tid)

    @app.get('/api/captures/{cid}/takes/{tid}/preview')
    def take_preview(cid: str, tid: str):
        path = store.take_dir(cid, tid) / 'preview.json'
        if not path.exists():
            raise KeyError('preview (process the take first)')
        return FileResponse(path, media_type='application/json', headers={'Cache-Control': 'no-cache'})

    @app.get('/media/{cid}/{path:path}')
    def media(cid: str, path: str):
        base = store.path(cid).resolve()
        target = (base / path).resolve()
        rel = target.relative_to(base) if target.is_relative_to(base) else None
        if rel is None or not target.is_file() or not (str(rel) == 'work.mp4' or rel.parts[0] == 'takes'):
            raise KeyError(path)
        return FileResponse(target)

    @app.post('/api/captures/{cid}/approve')
    def approve(cid: str, body: dict | None = Body(None)):
        meta, takes = store.meta(cid), store.takes(cid)
        kept = [t for t in takes if t['verdict'] == 'keep']
        if not kept:
            raise RuntimeError('no takes are marked keep')
        unready = [t['take_id'] for t in kept
                   if (t.get('processing') or {}).get('state') != 'done' or t['processing'].get('stale')]
        if unready:
            raise RuntimeError(f"kept takes not processed (or edited since): {', '.join(unready)}. "
                               'Process them, or mark them redo/discard.')
        by = (body or {}).get('operator') or operator or meta.get('operator') or 'unknown'
        now = time.time()
        doc = {'capture_id': cid, 'campaign': store.campaign, 'versions': store.versions, 'approved_by': by,
               'approved_at': now, 'take_ids': [t['take_id'] for t in kept],
               'takes': [{k: t[k] for k in ('take_id', 'in_s', 'out_s', 'label', 'category', 'difficulty', 'flight')}
                         for t in kept]}
        (store.path(cid) / 'approved.json').write_text(json.dumps(doc, indent=1))
        store.log(cid, 'approved', approved_by=by, take_ids=doc['take_ids'])
        return store.update_meta(cid, approved_by=by, approved_at=now, approved_takes=doc['take_ids'])

    # ------------------------------------------------------------ PICO
    @app.post('/api/pico/start')
    def pico_start(body: dict = Body(...)):
        source = body.get('source', 'live')
        if source != 'live' and not (Path(source).is_absolute() and source.endswith('.bin') and Path(source).is_file()):
            raise ValueError("source must be 'live' or the absolute path of an existing .bin recording")
        if pico.proc is not None and not pico.running:
            pico.stop()         # the previous worker died: finalize what it wrote before starting afresh
        return pico.start(source, operator=body.get('operator') or operator, note=body.get('note') or '')

    @app.post('/api/pico/cmd')
    def pico_cmd(body: dict = Body(...)):
        pico.command(str(body.get('cmd')))
        return {'ok': True}

    @app.post('/api/pico/stop')
    def pico_stop():
        meta = pico.stop()
        if meta is None:
            raise RuntimeError('no PICO session to stop')
        return meta

    @app.websocket('/ws/pico')
    async def ws_pico(ws: WebSocket):
        await ws.accept()
        last_seq, last_frame, last_stats = 0, -1, 0.0
        try:
            if pico.hello:
                await ws.send_text(json.dumps(pico.hello))
            while True:
                for e in pico.events_since(last_seq):
                    last_seq = e['seq']
                    await ws.send_text(json.dumps(e))
                frame, fseq = pico.frame, pico.frame_seq      # latest only: slow clients just skip frames
                if frame is not None and fseq != last_frame:
                    last_frame = fseq
                    await ws.send_text(json.dumps(frame))
                if time.time() - last_stats >= 1.0:
                    last_stats = time.time()
                    await ws.send_text(json.dumps({**(pico.stats or {}), 'type': 'stats', 'running': pico.running,
                                                   'capture_id': pico.cid}))
                await asyncio.sleep(1 / WS_HZ)
        except (WebSocketDisconnect, RuntimeError, OSError):
            return

    app.mount('/static', StaticFiles(directory=STATIC), name='static')
    return app


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--data', type=Path, default=Path('~/g1_captures'))
    p.add_argument('--port', type=int, default=8780)
    p.add_argument('--campaign', default='dev')
    p.add_argument('--operator', default='')
    p.add_argument('--teleop-python', type=Path, default=DEFAULT_PYTHON,
                   help='python of the teleop venv; runs the PICO worker and the preview script')
    p.add_argument('--pico-worker', type=Path, default=DEFAULT_WORKER)
    p.add_argument('--pico-preview', type=Path, default=DEFAULT_PREVIEW)
    p.add_argument('--gemx-python', type=Path, default=DEFAULT_GEMX_PYTHON,
                   help='python of the GEM-X venv; extracts joints for the video G1 preview (CPU)')
    p.add_argument('--video-preview', type=Path, default=DEFAULT_VIDEO_PREVIEW)
    p.add_argument('--gemx-cmd', default=DEFAULT_GEMX_CMD, help='command template with {clip} and {out}')
    p.add_argument('--gpu-min-free-mb', type=int, default=GPU_MIN_FREE_MB)
    p.add_argument('--no-voice', action='store_true', help='no spoken cues on the laptop speaker')
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO)
    store = Store(a.data, campaign=a.campaign, versions=collect_versions())
    pico = PicoSession(store, python=a.teleop_python, worker=a.pico_worker, voice=Voice(enabled=not a.no_voice))
    vp = VideoPreview(a.gemx_python, a.video_preview.with_name('gemx_joints.py'), a.teleop_python, a.video_preview)
    gemx = GemxQueue(store, a.gemx_cmd, min_free_mb=a.gpu_min_free_mb, video_preview=vp)
    app = create_app(store, pico, gemx, a.teleop_python, a.pico_preview, operator=a.operator)
    print(f'G1 capture station: open http://127.0.0.1:{a.port}  (campaign {a.campaign}, data {store.root})')
    uvicorn.run(app, host='127.0.0.1', port=a.port, log_level='warning')


if __name__ == '__main__':
    main()
