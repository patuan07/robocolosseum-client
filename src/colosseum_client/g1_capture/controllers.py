"""Whole-body controllers the Rollout tab can compare. SIMULATOR ONLY.

To add one: subclass Controller, implement the methods, and add it to real_controllers(). The rollout session calls
them in this order: available, session_start, prepare, reset, start, (freeze, resume, end)*, status until it is over,
video, close, session_end.
stop() may be called at any moment, from another thread, also while reset() or start() are still running.
Only the operator calls stop(): a controller that fails its run is left to fail (fall) until the operator ends it.

Everything a controller raises or prints goes to the rollout's server.log only: the page must never learn which
controller is behind side A or B.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from .checkpoints import DEPLOY_FILES
from .media import gpu_free_mb
from .pico import SONIC


class Cancelled(RuntimeError):
    """STOP was pressed while reset() or start() was running."""


def pause(cancel: threading.Event, seconds: float) -> None:
    if cancel.wait(seconds):
        raise Cancelled()


def render(root: Path, npy: Path, out: Path, note) -> bool:
    """The recording `npy` (rows [t, qpos, wall clock]) as the mp4 `out`; the same camera for every controller."""
    env = dict(os.environ, MUJOCO_GL='egl', SONIC_HOME=str(root))
    env.pop('LD_LIBRARY_PATH', None)
    r = subprocess.run([str(root / 'GR00T-WholeBodyControl/.venv_sim/bin/python'),
                        str(root / 'scripts/capture/render_rollout.py'), str(npy), '--out', str(out)],
                       capture_output=True, text=True, timeout=300, env=env)
    if r.returncode != 0:
        note(f'render failed: {r.stderr[-2000:]}')
    return r.returncode == 0


class Controller:
    input = 'smpl'     # what it is given: 'smpl' (video takes) or 'clip' (the G1 joint clip). A/B only pairs equals.
    key = ''           # stored with results, revealed after saving
    name = ''          # shown after the reveal
    mock = False
    active = False     # True while this controller may be commanding the robot: STOP applies
    reset_pad_s = 0.0  # how long a reset takes at most. Both sides of a pair are padded to the longer one.
    robot: str | None = None   # robot.py: 'real' (the G1) or 'sim' (the same steps in the simulator). None otherwise.

    def files(self) -> list[Path]:
        """What makes this policy behave as it does (checkpoints.py); empty if there is nothing to record."""
        return []

    def available(self) -> str | None:
        """None if it can run now, else why not."""
        raise NotImplementedError

    def session_start(self, log: Path) -> None:
        """An evaluation was created that may use this controller: start loading what is slow. Must return quickly."""

    def session_end(self) -> None:
        """That evaluation is saved or discarded, or the station is closing: release it."""

    def station_closing(self) -> None:
        """The station is exiting; session_end() has been called."""

    def prepare(self, take_dir: Path, log: Path) -> None:
        """Remember the take (and convert it if that is cheap to do once). `log` is private to the server."""
        raise NotImplementedError

    def reset(self, cancel: threading.Event) -> None:
        """Blocking: robot standing at the start state, take loaded, nothing moving."""
        raise NotImplementedError

    def start(self, cancel: threading.Event) -> None:
        """Blocking until the reference is advancing."""
        raise NotImplementedError

    # only for controllers with `robot` set (see robot.py)
    def holding(self) -> bool:
        """A deploy is up: the robot is under its command until release() or stop()."""
        return False

    def up(self) -> bool:
        """Something of this controller is running next to or in command of the robot."""
        return self.holding()

    def take_why(self, take_dir: Path) -> str:
        """Why this take may not be run, or ''."""
        return ''

    def engage(self, cancel: threading.Event) -> None:
        """Blocking: the policy takes control and holds the standing pose."""
        raise NotImplementedError

    def release(self, cancel: threading.Event) -> None:
        """Blocking, the robot supported by a person: damping, deploy taken down."""
        raise NotImplementedError

    def freeze(self) -> None:
        """Stop following the take: stand still and balance, arms held where they are."""
        raise NotImplementedError

    def resume(self) -> None:
        raise NotImplementedError

    def end(self) -> None:
        """From frozen: blend back to standing."""
        raise NotImplementedError

    def stop(self) -> bool:
        """E-stop: motors to damping, the robot collapses. True once that is confirmed."""
        raise NotImplementedError

    def status(self) -> str:
        """After start(): 'running' | 'frozen' | 'done' | 'dead' (nothing commands the robot) | 'stalled' (the
        take stopped being sent but the controller still runs). A fall is not a status: the operator judges it."""
        raise NotImplementedError

    def position(self) -> tuple[float, bool] | None:
        """As of the last status(): (seconds of the clip played, including its lead-in; on the way back to standing).
        None if the controller cannot tell; the page then shows no timing at all."""
        return None

    def keepalive(self) -> None:
        """Called about 10 times a second while active."""

    def video(self, out: Path) -> bool:
        """Blocking: write the recording of the last run to `out` (browser-playable mp4)."""
        raise NotImplementedError

    def close(self) -> None:
        """Shut down whatever this controller started."""
        self.active = False


# ---------------------------------------------------------------- MOCK (no robot, no simulator)
class MockController(Controller):
    mock = True

    def __init__(self, n: int, duration_s: float = 8.0, reset_s: float = 1.0):
        self.key, self.name = f'mock-{n}', f'MOCK controller {n} (no robot, no simulator)'
        self.duration_s, self.reset_s = duration_s, reset_s
        self.state, self.done_s, self.since, self.run_s = 'idle', 0.0, 0.0, 0.0

    def available(self):
        return None if shutil.which('ffmpeg') else 'ffmpeg is missing'

    def prepare(self, take_dir, log):
        pass

    def reset(self, cancel):
        self.active, self.state = True, 'idle'
        pause(cancel, self.reset_s)

    def start(self, cancel):
        pause(cancel, 0.1)
        self.state, self.done_s, self.run_s, self.since = 'running', 0.0, 0.0, time.monotonic()

    def _advance(self):
        now = time.monotonic()
        if self.state in ('running', 'ending'):
            self.done_s += now - self.since
        if self.state in ('running', 'frozen', 'ending'):
            self.run_s += now - self.since
        self.since = now

    def freeze(self):
        self._advance()
        self.state = 'frozen'

    def resume(self):
        self._advance()
        self.state = 'running'

    def end(self):
        self._advance()
        self.state, self.done_s = 'ending', max(self.done_s, self.duration_s - 1.0)

    def stop(self):
        self._advance()
        self.state, self.active = 'stopped', False
        return True

    def status(self):
        self._advance()
        if self.state in ('running', 'ending') and self.done_s >= self.duration_s:
            self.state = 'done'
        return {'running': 'running', 'ending': 'running', 'frozen': 'frozen'}.get(self.state, 'done')

    def position(self):
        return self.done_s, self.state == 'ending'

    def video(self, out):
        secs = max(1.0, min(self.run_s, 30.0))
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc=size=480x360:rate=30:duration={secs:.2f}',
                        '-pix_fmt', 'yuv420p', str(out)], check=True, timeout=60)
        return True


# ---------------------------------------------------------------- SONIC in the MuJoCo simulator
class SonicController(Controller):
    """SONIC's C++ deploy on loopback + the MuJoCo sim (scripts/teleop.sh sim --take --headless), fed by
    scripts/capture/play_take.py --planner (FREEZE stands up like PICO's A button). Video takes only. A fallen robot
    stays down. It only ever shuts down a tmux session it started itself."""

    key, name = 'sonic', 'SONIC (GR00T whole-body controller)'
    SESSION = 'teleop'
    MIN_GPU_MB = 2500

    def __init__(self, root: Path = SONIC):
        self.root = Path(root)
        run = self.root / 'run'
        self.ctl, self.alive_file = run / 'rollout_ctl', run / 'rollout_ctl.alive'
        self.band, self.qpos = run / 'drop_band_teleop', run / 'teleop_sim.npy'
        self.logs = self.root / 'logs'
        self.py_player = self.root / 'GEM-X/.venv/bin/python'
        self.py_sim = self.root / 'GR00T-WholeBodyControl/.venv_sim/bin/python'
        self.take_dir = self.log = None
        self.stamp = None                          # creation time of the tmux session we started
        self.t0 = self.t_end = self.rest_since = None
        self._busy = threading.Lock()              # one teleop.sh down at a time
        self.sim_lock = self.root.parent / 'vidbench/.sim.lock'    # shared by every simulator run on this PC
        self._lock_file = None

    # ---- helpers
    def _note(self, msg: str) -> None:
        if self.log:
            with open(self.log, 'a') as f:
                f.write(f'{time.strftime("%H:%M:%S")} {msg}\n')

    def _tmux(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(['tmux', '-L', 'sonic', *args], capture_output=True, text=True, timeout=10)

    def _session(self) -> str | None:
        r = self._tmux('list-sessions', '-F', '#{session_name} #{session_created} #{session_id}')
        return next((line for line in r.stdout.splitlines() if line.split(' ')[0] == self.SESSION), None)

    def _ours(self) -> bool:
        return self.stamp is not None and self._session() == self.stamp

    @staticmethod
    def deploys() -> list[str]:
        """Command lines of every running deploy on this PC (anybody's)."""
        out = []
        for p in Path('/proc').glob('[0-9]*'):
            with contextlib.suppress(OSError):
                argv = (p / 'cmdline').read_bytes().decode(errors='replace').split('\0')
                if os.path.basename(argv[0]) == 'g1_deploy_onnx_ref':
                    out.append(' '.join(argv))
        return out

    def check_loopback(self) -> None:
        """Same rule as replay_sim.sh: exactly one deploy, on loopback, taking our ZMQ input, in our session."""
        found = self.deploys()
        if len(found) != 1:
            raise RuntimeError(f'need exactly one deploy running, found {len(found)}')
        if 'g1_deploy_onnx_ref lo ' not in found[0]:
            raise RuntimeError('the running deploy is NOT on loopback: this looks like the real robot')
        if '--input-type zmq_manager ' not in found[0]:
            raise RuntimeError('the deploy was not started for take streaming')
        if not self._ours():
            raise RuntimeError('the tmux session is not the one this station started')

    def _deploy_log(self) -> bytes:
        try:
            return (self.logs / 'teleop_deploy.log').read_bytes()
        except OSError:
            return b''

    def _streaming(self) -> bool:
        """The deploy follows the pose stream (not its standing planner)."""
        text = self._deploy_log()
        off = max(text.rfind(s) for s in (b'Switched to: PLANNER mode', b'ZMQ STREAMING MODE: DISABLED',
                                          b'ZMQ STREAMING MODE: FORCE DISABLED'))
        return text.rfind(b'ZMQ STREAMING MODE: ENABLED') > off

    def _key(self, window: str, key: str) -> None:
        if self._ours():                           # never type into somebody else's session
            self._tmux('send-keys', '-t', f'{self.SESSION}:{window}', key)

    def _command(self, cmd: str) -> None:
        tmp = self.ctl.with_suffix('.tmp')         # atomic: the player must never read a half-written command
        tmp.write_text(cmd)
        os.replace(tmp, self.ctl)
        self._note(f'player <- {cmd}')

    def _player_state(self) -> str:
        try:
            return Path(f'{self.ctl}.state').read_text().strip()
        except OSError:
            return ''

    def _player_alive(self) -> bool:
        return self._tmux('list-panes', '-t', f'{self.SESSION}:rollout', '-F', '#{pane_dead}').stdout.strip() == '0'

    def _rows(self):
        """The sim's qpos log: rows [t, qpos..., wall clock] at 50 Hz, rewritten once a second."""
        import numpy as np
        try:
            a = np.load(self.qpos)
        except (OSError, ValueError, EOFError):   # not there yet, or caught mid-write
            return None
        return a if a.ndim == 2 and len(a) else None

    @staticmethod
    def fallen(row) -> bool:
        z, (qx, qy) = row[3], row[5:7]
        return bool(z < 0.35 or 1 - 2 * (qx * qx + qy * qy) < 0.5)   # pelvis low, or tilted more than 60 deg

    # ---- interface
    def available(self):
        need = [self.root / 'scripts/teleop.sh', self.root / 'scripts/capture/play_take.py',
                self.root / 'scripts/capture/stand_freeze.py', self.root / 'scripts/capture/render_rollout.py',
                self.py_player, self.py_sim]
        missing = [str(p) for p in need if not p.exists()]
        if missing or not shutil.which('tmux'):
            return 'SONIC: missing ' + (', '.join(missing) or 'tmux')
        if self._ours():
            return None
        if self._session() or self.deploys():
            return ('SONIC: a simulator or deploy that this station did not start is running. Ask its owner, '
                    'or if it is yours: bash scripts/teleop.sh down')
        free = gpu_free_mb()
        if free is not None and free < self.MIN_GPU_MB:
            return f'SONIC: the GPU has {free} MB free, needs {self.MIN_GPU_MB} MB'
        return None

    def _lock_sim(self) -> None:
        """Held while our simulator is up: vidbench's runs wait for it, they would share loopback DDS and ZMQ."""
        if self._lock_file or not self.sim_lock.parent.is_dir():
            return
        f = open(self.sim_lock, 'a')
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise RuntimeError("another simulator run holds vidbench's simulator lock") from None
        self._lock_file = f

    def files(self):
        deploy = self.root / 'GR00T-WholeBodyControl/gear_sonic_deploy'
        return [deploy / p for p in DEPLOY_FILES['sonic']]

    def prepare(self, take_dir, log):
        self.take_dir, self.log = Path(take_dir), Path(log)

    def reset(self, cancel):
        why = self.available()
        if why:
            raise RuntimeError(why)
        self.active = True                         # stays True while the old sim goes down: STOP always applies
        self._down()
        pause(cancel, 0)
        self.t0 = self.t_end = self.rest_since = None
        try:
            self._lock_sim()
            self._bring_up(cancel)
        except BaseException:
            self.close()
            raise

    def _bring_up(self, cancel):
        self.ctl.parent.mkdir(parents=True, exist_ok=True)
        if self._session():
            raise RuntimeError('a tmux session appeared meanwhile; not touching it')
        launched = time.time()
        with open(self.log, 'a') as out:
            proc = subprocess.Popen(['bash', 'scripts/teleop.sh', 'sim', '--take', '--headless'], cwd=self.root,
                                    stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            while proc.poll() is None:
                self.stamp = self.stamp or self._session()
                pause(cancel, 0.2)
                if time.time() - launched > 150:
                    raise RuntimeError('teleop.sh did not finish')
        finally:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                self.stamp = self.stamp or self._session()
        if proc.returncode != 0:                   # teleop.sh refused or failed; its message is in the log
            raise RuntimeError(f'teleop.sh sim failed (exit {proc.returncode})')
        self.stamp = self.stamp or self._session()
        self.check_loopback()
        self._start_player(cancel)
        self._command('engage')                    # the deploy takes control, standing on its own planner
        self._wait(cancel, lambda: self._player_state() == 'rest' and b'motion name is planner_motion' in self._deploy_log(),
                   20, 'the controller did not engage')
        pause(cancel, 1)
        self.band.touch()
        self._note('support band dropped')
        pause(cancel, 7)
        rows = self._rows()
        if rows is None or rows[-1, -1] < launched or self.fallen(rows[-1]) or rows[-1, 3] < 0.65:
            raise RuntimeError('the robot is not standing after the band drop')

    def _start_player(self, cancel):
        log = self.logs / 'teleop_rollout.log'
        Path(f'{self.ctl}.state').unlink(missing_ok=True)
        self.alive_file.touch()
        self._command('rest')
        window = f'{self.SESSION}:rollout'
        self._tmux('new-window', '-d', '-t', self.SESSION, '-n', 'rollout')
        self._tmux('set-option', '-t', window, 'remain-on-exit', 'on')
        log.write_text('')
        self._tmux('pipe-pane', '-t', window, f'cat >> {log}')
        argv = [str(self.py_player), str(self.root / 'scripts/capture/play_take.py'), str(self.take_dir),
                '--planner', '--ctl', str(self.ctl), '--deadman', str(self.alive_file)]
        self._tmux('respawn-pane', '-k', '-t', window, 'env -u LD_LIBRARY_PATH PYTHONUNBUFFERED=1 ' + shlex.join(argv))
        self._wait(cancel, lambda: self._player_state() == 'idle', 120, 'the player did not start', log)

    def _wait(self, cancel, ready, seconds: float, what: str, log: Path | None = None) -> None:
        """Until ready(); gives up when the player exits or after `seconds`."""
        log = log or self.logs / 'teleop_rollout.log'
        end = time.time() + seconds
        while not ready():
            pause(cancel, 0.1)
            self.keepalive()
            if time.time() > end or not self._player_alive():
                text = log.read_text(errors='replace')[-3000:] if log.exists() else ''
                raise RuntimeError(f'{what}: {text}')

    def start(self, cancel):
        self.check_loopback()
        if self._streaming() or self._player_state() != 'rest':
            raise RuntimeError('not at the start state; reset first')
        self.t0, self.t_end, self.rest_since = time.time(), None, None
        self.keepalive()
        self._command('stream')                    # leaves the planner while only the standing pose is sent
        self._wait(cancel, lambda: self._player_state() == 'streaming' and self._streaming(), 5,
                   'the deploy did not confirm streaming')
        pause(cancel, 2)
        self._command('play')
        self._wait(cancel, lambda: self._player_state() not in ('', 'rest', 'streaming'), 5, 'playback did not start')

    def freeze(self):
        self._command('freeze')

    def resume(self):
        self._command('resume')

    def end(self):
        self._command('rest')

    def keepalive(self):
        if self.alive_file.exists():
            os.utime(self.alive_file)

    def status(self):
        if self.t_end is not None:
            return 'done'
        if not self.deploys():
            return 'dead'
        if not self._player_alive():
            return 'stalled'
        state = self._player_state()
        if state != 'rest':                        # 'rest' = back in the standing planner after the take
            self.rest_since = None
            return 'frozen' if state == 'frozen' else 'running'
        self.rest_since = self.rest_since or time.time()
        if time.time() - self.rest_since < 1.5:
            return 'running'
        self._key('rollout', 'C-c')
        self.t_end = time.time()
        return 'done'

    def stop(self):
        """SONIC's own e-stop: 'o' in the deploy, which sends kp=0 kd=8 tau=0 and exits. The sim keeps running."""
        pressed = time.time()
        self._key('deploy', 'o')
        gone = False
        for i in range(60):
            gone = not self.deploys()
            if gone:
                break
            if i == 20:
                self._key('deploy', 'o')
            time.sleep(0.05)
        if gone:
            self.active = False
        self.t_end = pressed + 3.0                 # record the collapse
        self._note(f'STOP: deploy {"exited" if gone else "STILL RUNNING"} after {time.time() - pressed:.2f} s')
        return gone

    def video(self, out):
        import numpy as np
        if self.t0 is None:
            return False
        until = (self.t_end or time.time()) + 0.3
        rows = None
        for _ in range(60):                        # the sim writes its log once a second
            rows = self._rows()
            if rows is not None and rows[-1, -1] >= until:
                break
            time.sleep(0.1)
        if rows is None:
            return False
        seg = rows[(rows[:, -1] >= self.t0) & (rows[:, -1] <= until)]
        if len(seg) < 10:
            return False
        npy = out.with_suffix('.npy')
        np.save(npy, seg)
        return render(self.root, npy, out, self._note)

    def _down(self):
        with self._busy:
            if self._ours():
                self._note('teleop.sh down')
                subprocess.run(['bash', 'scripts/teleop.sh', 'down'], cwd=self.root, capture_output=True, timeout=60)
            self.stamp = None
            if self._lock_file:
                self._lock_file.close()
                self._lock_file = None

    def close(self):
        self._down()
        self.active = False


def real_controllers() -> list[Controller]:
    from .trackers import deploy_controllers, tracker_controllers          # imports from this module
    return [SonicController(), *tracker_controllers(), *deploy_controllers()]


def mock_controllers() -> list[Controller]:
    return [MockController(1), MockController(2)]
