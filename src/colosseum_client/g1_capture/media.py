"""Video helpers (ffmpeg) and the background GEM-X queue that processes takes, not files."""
from __future__ import annotations

import json
import logging
import os
import queue
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .pico import ONE_THREAD
from .store import FPS, Store

log = logging.getLogger('g1_capture')
GPU_MIN_FREE_MB = 7000  # GEM-X with GEMX_BS=1 peaks around 6 GB; the PC is shared, so wait instead of grabbing
GPU_POLL_S = 15
PAD_S = 1.0           # GEM-X context on each side of a take (its denoiser uses neighbouring frames)
MIN_SIDE, MIN_FPS = 720, 25.0
DEFAULT_GEMX_CMD = ('bash -c \'source "$HOME/sonic/scripts/env.sh" && cd "$GEMX_ROOT" && source .venv/bin/activate '
                    '&& GEMX_BS=${{GEMX_BS:-1}} python scripts/demo/demo_soma_onnx.py --video {clip} '
                    '--output_root {out} -s\'')


def probe(path: Path) -> dict:
    r = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_packets', '-show_entries',
                        'stream=width,height,avg_frame_rate,r_frame_rate,nb_read_packets:format=duration',
                        '-of', 'json', str(path)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise ValueError(f'not a readable video: {r.stderr.strip()[:200]}')
    j = json.loads(r.stdout)
    if not j.get('streams'):
        raise ValueError('no video stream')
    s = j['streams'][0]

    def rate(x):
        n, _, d = (x or '0/1').partition('/')
        return float(n) / float(d or 1) if float(d or 1) else 0.0

    fps = rate(s.get('avg_frame_rate')) or rate(s.get('r_frame_rate'))
    dur = float(j.get('format', {}).get('duration') or 0) or (int(s.get('nb_read_packets', 0)) / fps if fps else 0)
    return {'width': int(s['width']), 'height': int(s['height']), 'fps': round(fps, 3), 'duration': round(dur, 3),
            'frames': int(s.get('nb_read_packets') or 0)}


def check_upload(info: dict) -> list[str]:
    """Reasons the video can't be used (empty = OK)."""
    bad = []
    if min(info['width'], info['height']) < MIN_SIDE:
        bad.append(f"resolution {info['width']}x{info['height']} is below {MIN_SIDE}p")
    if info['fps'] and info['fps'] < MIN_FPS:
        bad.append(f"frame rate {info['fps']} fps is below {MIN_FPS:.0f}")
    if info['duration'] < 1.0:
        bad.append('shorter than 1 s')
    return bad


def normalize(src: Path, dst: Path) -> dict:
    """Constant-30 fps H.264 working copy, keyframe every second, no audio. The source is not touched."""
    tmp = dst.with_name(dst.stem + '.part.mp4')
    cmd = ['ffmpeg', '-y', '-v', 'error', '-i', str(src), '-vf', f'fps={FPS}', '-c:v', 'libx264', '-preset',
           'veryfast', '-crf', '20', '-g', str(FPS), '-pix_fmt', 'yuv420p', '-an', '-movflags', '+faststart', str(tmp)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f'ffmpeg failed: {r.stderr.strip()[-300:]}')
    os.replace(tmp, dst)
    return probe(dst)


def cut(work: Path, start_s: float, end_s: float, dst: Path) -> None:
    """Frame-accurate temporary clip (re-encoded) for GEM-X. Only derived data; the source stays whole."""
    cmd = ['ffmpeg', '-y', '-v', 'error', '-ss', f'{start_s:.3f}', '-i', str(work), '-t', f'{end_s - start_s:.3f}',
           '-vf', f'fps={FPS}', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18', '-pix_fmt', 'yuv420p', '-an',
           str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f'ffmpeg cut failed: {r.stderr.strip()[-300:]}')


def browser_playable(path: Path) -> None:
    """GEM-X writes some overlays as MPEG-4 Part 2 (OpenCV mp4v), which browsers refuse; re-encode those to H.264."""
    r = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name',
                        '-of', 'csv=p=0', str(path)], capture_output=True, text=True, timeout=60)
    if r.stdout.strip() == 'h264':
        return
    tmp = path.with_name(path.stem + '.part.mp4')
    r = subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', str(path), '-c:v', 'libx264', '-preset', 'veryfast',
                        '-crf', '20', '-pix_fmt', 'yuv420p', '-an', '-movflags', '+faststart', str(tmp)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        log.warning('could not re-encode overlay %s: %s', path, r.stderr.strip()[-200:])
        return
    os.replace(tmp, path)


def gpu_free_mb() -> int | None:
    """Free memory on GPU 0 (None if nvidia-smi is missing)."""
    try:
        r = subprocess.run(['nvidia-smi', '--query-gpu=memory.free', '--format=csv,noheader,nounits', '-i', '0'],
                           capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip().splitlines()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def gpu_processes() -> list[dict]:
    """Other compute processes on the GPU, so the page can say who is using it."""
    try:
        r = subprocess.run(['nvidia-smi', '--query-compute-apps=pid,process_name,used_memory',
                            '--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.strip().splitlines():
        parts = [x.strip() for x in line.split(',')]
        if len(parts) == 3 and parts[0].isdigit():
            out.append({'pid': int(parts[0]), 'name': parts[1], 'mb': int(parts[2]) if parts[2].isdigit() else None})
    return out


class VideoPreview:
    """G1 preview of a GEM-X take, CPU only: SOMA joints (GEM-X venv), then the PICO retargeter (teleop venv)."""

    def __init__(self, gemx_python: Path, joints_script: Path, teleop_python: Path, preview_script: Path):
        self.gemx_python, self.joints_script = Path(gemx_python), Path(joints_script)
        self.teleop_python, self.preview_script = Path(teleop_python), Path(preview_script)

    def missing(self) -> list[str]:
        return [str(p) for p in (self.gemx_python, self.joints_script, self.teleop_python, self.preview_script)
                if not p.exists()]

    def build(self, take_dir: Path, hpe: Path, clip_start: float, in_s: float, out_s: float) -> dict:
        """Writes take_dir/preview.json and returns its report."""
        if self.missing():
            raise RuntimeError(f'missing: {", ".join(self.missing())}')
        joints, out = take_dir / 'joints.npz', take_dir / 'preview.json'
        env = {k: v for k, v in os.environ.items() if k != 'LD_LIBRARY_PATH'}
        env.update(ONE_THREAD, CUDA_VISIBLE_DEVICES='')    # never touch the shared GPU for this
        for cmd in (['nice', '-n', '10', str(self.gemx_python), str(self.joints_script), str(hpe), '--out', str(joints)],
                    ['nice', '-n', '10', str(self.teleop_python), str(self.preview_script), str(joints),
                     '--clip-start', f'{clip_start:.4f}', '--from', f'{in_s:.4f}', '--to', f'{out_s:.4f}',
                     '--out', str(out)]):
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=900, env=env)
            if r.returncode != 0:
                raise RuntimeError(f'{Path(cmd[3]).name}: {r.stderr.strip()[-400:]}')
        return json.loads(out.read_text()).get('report') or {}


class GemxQueue:
    """One take at a time, in a background thread, so capture never waits on the GPU."""

    def __init__(self, store: Store, cmd_template: str = DEFAULT_GEMX_CMD, on_change=None,
                 min_free_mb: int = GPU_MIN_FREE_MB, video_preview: VideoPreview | None = None, remote=None):
        self.remote = remote            # gemx_remote.RemoteGemx: a worker runs GEM-X; None: this process does
        self.store, self.cmd_template, self.on_change = store, cmd_template, on_change or (lambda *_: None)
        self.min_free_mb = min_free_mb
        self.video_preview = video_preview
        self.q: queue.Queue = queue.Queue()
        self.current = None
        self.on_done = lambda cid, tid: None
        threading.Thread(target=self._run, daemon=True).start()

    def submit(self, cid: str, tid: str) -> dict:
        t = self.store.update_take(cid, tid, processing={'state': 'queued', 'queued': time.time()})
        self.q.put((cid, tid))
        self.on_change(cid, tid)
        return t

    def position(self) -> int:
        return self.q.qsize()

    def _set(self, cid, tid, **p):
        take = next(t for t in self.store.takes(cid) if t['take_id'] == tid)
        self.store.update_take(cid, tid, processing={**(take.get('processing') or {}), **p})
        self.on_change(cid, tid)

    def _run(self):
        while True:
            cid, tid = self.q.get()
            self.current = (cid, tid)
            try:
                self._process(cid, tid)
            except Exception as e:  # noqa: BLE001
                log.exception('GEM-X job failed')
                self._set(cid, tid, state='failed', error=str(e)[-500:], finished=time.time())
            finally:
                self.current = None

    def _infer(self, cid, tid, clip: Path, out: Path, logf: Path, hpe: Path) -> None:
        """GEM-X on this PC."""
        while True:     # shared PC: start only when enough GPU memory is free, never evict anyone
            free = gpu_free_mb()
            if free is None or free >= self.min_free_mb:
                break
            self._set(cid, tid, state='waiting_gpu', gpu_free_mb=free, gpu_needed_mb=self.min_free_mb)
            time.sleep(GPU_POLL_S)
        self._set(cid, tid, state='running', gpu_free_mb=free)
        cmd = 'nice -n 10 ' + self.cmd_template.format(clip=shlex.quote(str(clip)), out=shlex.quote(str(out)))
        for attempt in (1, 2):      # a fresh process gets a clean GPU if the first ran out (as 1_gemx_poses.sh)
            with open(logf, 'a') as lf:
                lf.write(f'\n=== attempt {attempt}: {cmd}\n')
                lf.flush()
                subprocess.run(cmd, shell=True, stdout=lf, stderr=subprocess.STDOUT,
                               env={k: v for k, v in os.environ.items() if k != 'LD_LIBRARY_PATH'})
            if hpe.exists():
                break
        if not hpe.exists():
            tail = logf.read_text()[-600:]
            raise RuntimeError(f'GEM-X produced no hpe_results.pt. Log tail: {tail}')

    def _process(self, cid, tid):
        take = next(t for t in self.store.takes(cid) if t['take_id'] == tid)
        meta = self.store.meta(cid)
        work = self.store.path(cid) / 'work.mp4'
        dur = meta['work']['duration']
        start = max(0.0, take['in_s'] - PAD_S)
        end = min(dur, take['out_s'] + PAD_S)
        d = self.store.take_dir(cid, tid)
        out = d / 'gemx'
        if out.exists():
            shutil.rmtree(out)
        out.mkdir()
        clip = d / 'clip.mp4'
        self._set(cid, tid, state='running', started=time.time(), clip_start_s=round(start, 4),
                  pad_before_frames=int(round((take['in_s'] - start) * FPS)),
                  pad_after_frames=int(round((end - take['out_s']) * FPS)),
                  take_frames=take['out_frame'] - take['in_frame'], in_s=take['in_s'], out_s=take['out_s'],
                  stale=False, error=None)
        cut(work, start, end, clip)
        logf = d / 'gemx.log'
        hpe = out / 'clip' / 'hpe_results.pt'
        if self.remote:
            self.remote.run(clip, out, logf, lambda state: self._set(cid, tid, state=state))
            if not hpe.exists():
                raise RuntimeError('the GEM-X worker returned no hpe_results.pt')
        else:
            self._infer(cid, tid, clip, out, logf, hpe)
        for p in list((out / 'clip').glob('*.mp4')):
            browser_playable(p)
        overlays = sorted(str(p.relative_to(d)) for p in (out / 'clip').glob('*.mp4'))
        extra = {'preview': None, 'preview_error': None, 'report': None}
        if self.video_preview:      # the overlays are useful on their own, so a failed preview doesn't fail the take
            try:
                extra['report'] = self.video_preview.build(d, hpe, start, take['in_s'], take['out_s'])
                extra['preview'] = f'takes/{tid}/preview.json'
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
                log.warning('video preview failed for %s/%s: %s', cid, tid, e)
                extra['preview_error'] = str(e)[-500:]
        self._set(cid, tid, state='done', finished=time.time(), hpe=str(hpe.relative_to(d)), overlays=overlays, **extra)
        self.store.log(cid, 'gemx_done', take_id=tid, overlays=overlays)
        self.on_done(cid, tid)
