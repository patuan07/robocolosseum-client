"""The camera that films the robot rollouts (a RealSense D405 colour stream, read as an ordinary V4L2 camera).

One ffmpeg reads the camera all the time and hands over JPEG frames: the newest one is the live view on the page, and
while a run is being recorded every frame also goes to a second ffmpeg that writes an H.264 mp4. Nothing is kept in
memory. A camera that is missing, busy or silent never stops a run; it is reported, and it is retried.
"""
from __future__ import annotations

import contextlib
import glob
import queue
import subprocess
import threading
import time
from pathlib import Path

DEVICES = '/dev/v4l/by-id/*RealSense*405*-video-index4'    # the D405's colour node; 0 is depth, 2 infrared
SIZE, FPS = (640, 480), 30
STALE_S = 1.0           # no frame for this long: the camera is not delivering
RESTART_S = 5.0         # ... and this long: start the reader again
GAP_S = 0.5             # a hole this long in a recording makes it incomplete


class Recording:
    """One run's video. Frames are queued so that a slow disk never holds up the live view."""

    def __init__(self, out: Path, command: list[str]):
        self.out, self.part = out, out.with_name(f'{out.stem}.part.mp4')
        self.frames: queue.Queue = queue.Queue()
        self.last = time.monotonic()
        self.count, self.gap = 0, 0.0
        self.closing = threading.Lock()
        self.problem: str | None = None                      # set once the file is finished
        self.proc = subprocess.Popen([*command, str(self.part)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def add(self, jpeg: bytes) -> None:
        now = time.monotonic()
        self.gap, self.last, self.count = max(self.gap, now - self.last), now, self.count + 1
        self.frames.put(jpeg)

    def _write(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            while (jpeg := self.frames.get()) is not None:
                self.proc.stdin.write(jpeg)
                self.proc.stdin.flush()
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.close()

    def close(self) -> str:
        """Finish the file. Returns what is wrong with it, '' if nothing; the file exists unless nothing was filmed."""
        with self.closing:
            if self.problem is None:
                self.problem = self._finish()
            return self.problem

    def _finish(self) -> str:
        self.gap = max(self.gap, time.monotonic() - self.last)
        self.frames.put(None)
        self.thread.join(30)
        try:
            ok = self.proc.wait(30) == 0
        except subprocess.TimeoutExpired:
            self.proc.kill()
            ok = False
        if not ok or not self.count or not self.part.exists():
            self.part.unlink(missing_ok=True)
            return 'No video was recorded for this run: the camera or the encoder failed.'
        self.part.replace(self.out)
        return ('The camera dropped out during this run: the video is incomplete.' if self.gap > GAP_S else '')

    def abort(self) -> None:
        self.close()
        self.out.unlink(missing_ok=True)


class Camera:
    def __init__(self, device: str = '', source: list[str] | None = None):
        """device: a /dev/video* path, '' to find the D405. source: ffmpeg input arguments instead (tests)."""
        self.device, self.source = device, source
        self.lock = threading.Lock()
        self.jpeg: bytes | None = None
        self.at = 0.0
        self.error = 'starting the camera…'
        self.rec: Recording | None = None
        self.proc: subprocess.Popen | None = None
        self.started = 0.0
        self.quit = threading.Event()
        self.threads = [threading.Thread(target=f, daemon=True) for f in (self._read, self._watch)]
        for t in self.threads:
            t.start()

    # ---------------------------------------------------------------- reading
    def _input(self) -> list[str] | None:
        if self.source is not None:
            return self.source
        found = self.device if self.device and Path(self.device).exists() else None
        if not self.device:
            found = next(iter(sorted(glob.glob(DEVICES))), None)
        if not found:
            self.error = (f'{self.device} is not there' if self.device else
                          'no RealSense D405 found: check its USB cable')
            return None
        return ['-f', 'v4l2', '-input_format', 'yuyv422', '-video_size', f'{SIZE[0]}x{SIZE[1]}', '-framerate', str(FPS),
                '-i', found]

    def _read(self) -> None:
        while not self.quit.is_set():
            source = self._input()
            if source is not None:
                try:
                    self._stream(source)
                except OSError as e:
                    self.error = f'cannot run ffmpeg: {e}'
            self.quit.wait(1.0)

    def _stream(self, source: list[str]) -> None:
        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', *source, '-an', '-c:v', 'mjpeg', '-q:v', '4',
               '-f', 'mjpeg', '-flush_packets', '1', 'pipe:1']
        self.started = time.monotonic()
        self.proc = proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        said: list[str] = []

        def errors():
            for line in proc.stderr:
                said[:] = [line.decode(errors='replace').strip()]
        listener = threading.Thread(target=errors, daemon=True)
        listener.start()
        data = bytearray()
        try:
            while not self.quit.is_set() and (chunk := proc.stdout.read1(65536)):
                data += chunk
                while (end := data.find(b'\xff\xd9')) >= 0:        # JPEG's end mark; it cannot occur inside a frame
                    self._frame(bytes(data[:end + 2]))
                    del data[:end + 2]
        finally:
            proc.kill()
            proc.wait()
            listener.join(1)
            if not self.quit.is_set():
                why = said[0] if said else 'it stopped sending pictures'
                self.error = ('the camera is in use by another program (realsense-viewer?)' if 'busy' in why.lower()
                              else f'camera: {why[-200:]}')
                self.at = 0.0

    def _frame(self, jpeg: bytes) -> None:
        with self.lock:
            self.jpeg, self.at, self.error = jpeg, time.monotonic(), ''
            if self.rec:
                self.rec.add(jpeg)

    def _watch(self) -> None:
        """A camera that goes quiet without ffmpeg ending: end it, so that it is opened again."""
        while not self.quit.wait(1.0):
            proc = self.proc
            if proc and proc.poll() is None and time.monotonic() - max(self.at, self.started) > RESTART_S:
                proc.kill()

    # ---------------------------------------------------------------- what the station asks
    def status(self) -> dict:
        ok = bool(self.at) and time.monotonic() - self.at < STALE_S
        rec = self.rec
        return {'ok': ok, 'error': '' if ok else self.error or 'the camera stopped sending pictures',
                'recording': rec is not None}

    def frame(self) -> bytes | None:
        """The newest picture, or None: an old one must not pass for the live view."""
        return self.jpeg if self.status()['ok'] else None

    def record(self, out: Path) -> Recording:
        """Start filming into `out`. Raises RuntimeError if the camera is not delivering pictures."""
        state = self.status()
        if not state['ok']:
            raise RuntimeError(state['error'])
        out.unlink(missing_ok=True)
        command = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-use_wallclock_as_timestamps', '1',
                   '-f', 'image2pipe', '-c:v', 'mjpeg', '-i', 'pipe:0', '-an', '-vf', f'fps={FPS}', '-c:v', 'libx264',
                   '-preset', 'veryfast',
                   '-crf', '23', '-pix_fmt', 'yuv420p', '-movflags', '+faststart']
        try:
            rec = Recording(out, command)
        except OSError as e:
            raise RuntimeError(f'cannot run ffmpeg: {e}') from None
        with self.lock:
            old, self.rec = self.rec, rec
        if old:
            old.abort()
        return rec

    def finish(self, rec: Recording, linger_s: float = 0.0) -> str:
        """Film for `linger_s` more, then close the file. Returns what is wrong with it, '' if nothing."""
        self.quit.wait(linger_s)
        with self.lock:
            if self.rec is rec:
                self.rec = None
        return rec.close()

    def close(self) -> None:
        self.quit.set()
        with self.lock:
            rec, self.rec = self.rec, None
        if rec:
            rec.close()                                        # the station is closing: keep what was filmed
        if self.proc:
            self.proc.kill()
        for t in self.threads:
            t.join(3)
