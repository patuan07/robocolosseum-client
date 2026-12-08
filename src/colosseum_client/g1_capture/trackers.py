"""The controllers that follow the G1 joint clip. SIMULATOR ONLY.

The six Python trackers share one process, sonic-workspace/scripts/trackers/host.py, which holds all six policies and runs one of them in
MuJoCo. It is started when an evaluation is created (so every policy is loaded before the first reset, and reset time
does not tell the trackers apart), exits when the evaluation is saved or discarded, and exits by itself if the station
dies (its stdin closes).

SONIC and realmimic are the C++ deploy in Docker. sonic-workspace/scripts/trackers/deploy_host.py speaks the same
protocol, starts a simulator and a deploy on loopback at each reset (about 40 s) and streams the clip to the deploy.
"""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .checkpoints import DEPLOY_FILES, tracker_files
from .clips import CLIP
from .controllers import Controller, SonicController, pause, render
from .media import gpu_free_mb
from .pico import SONIC

TRACKERS = (('grit', 'GRIT'), ('heft', 'HEFT'), ('teleopit', 'Teleopit'), ('holomotion', 'HoloMotion'),
            ('twist2', 'TWIST2'), ('protomotions', 'ProtoMotions'))
DEFAULT_PYTHON = SONIC.resolve().parent / 'vidbench/envs/protomotions/bin/python'   # numpy, mujoco, onnxruntime, yaml
DEFAULT_SCRIPT = SONIC / 'scripts/trackers/host.py'
LOAD_S = 90.0
DEPLOY_SCRIPT = SONIC / 'scripts/trackers/deploy_host.py'
DEPLOY_PYTHON = SONIC / 'GR00T-WholeBodyControl/.venv_sim/bin/python'     # numpy, mujoco, zmq
CONTAINER = 'g1-rollout-deploy'                                           # the name deploy_host.py gives it
_REPO_DEPLOY = 'GR00T-WholeBodyControl/gear_sonic_deploy/'
_RM_DEPLOY = '../rm-sonic/gear_sonic_deploy/'
DEPLOYS = {'sonic': ('SONIC (G1 joint reference)', [_REPO_DEPLOY + p for p in (
               'target/release/g1_deploy_onnx_ref', 'policy/release/model_decoder.onnx',
               'policy/release/model_encoder.onnx')]),
           'realmimic': ('realmimic (SuperMimic)', [_RM_DEPLOY + p for p in (
               'target/release/g1_deploy_onnx_ref', 'policy/rm86k/policy.onnx')])}
STATUS = {'running': 'running', 'finishing': 'running', 'ending': 'running', 'stopping': 'running', 'frozen': 'frozen',
          'done': 'done', 'stopped': 'done'}                   # anything else: nothing commands the robot


def docker(*args: str) -> subprocess.CompletedProcess:
    r = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=20)
    if r.returncode != 0 and 'permission denied' in r.stderr.lower():     # not in the docker group in this session
        r = subprocess.run(['sg', 'docker', '-c', shlex.join(['docker', *args])], capture_output=True, text=True,
                           timeout=20)
    return r


class TrackerHost:
    """The host process: JSON lines in, JSON lines out. Safe to call from several threads."""

    def __init__(self, python: Path = DEFAULT_PYTHON, script: Path = DEFAULT_SCRIPT, args: tuple = ()):
        self.python, self.script, self.args = Path(python), Path(script), tuple(args)
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.loaded = threading.Event()                       # the first line arrived, or the process ended
        self.hello: dict | None = None
        self.errors: dict[str, str] = {}                      # trackers that did not load, kept across restarts
        self.waiting: dict[int, list] = {}                    # id -> [Event, reply]
        self.n = 0

    def alive(self) -> bool:
        proc = self.proc
        return proc is not None and proc.poll() is None

    def start(self, log: Path) -> None:
        """Start loading; returns at once. Nothing happens if it is already running."""
        with self.lock:
            if self.alive():
                return
            env = {k: v for k, v in os.environ.items() if k != 'LD_LIBRARY_PATH'}
            env.update(CUDA_VISIBLE_DEVICES='', PYTHONDONTWRITEBYTECODE='1')       # CPU only
            with open(log, 'a') as err:
                self.proc = subprocess.Popen([str(self.python), str(self.script), *self.args], stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=err, text=True, env=env,
                                             start_new_session=True)
            self.loaded, self.hello, self.waiting = threading.Event(), None, {}
            threading.Thread(target=self._read, args=(self.proc, self.loaded, self.waiting), daemon=True).start()

    def _read(self, proc, loaded, waiting) -> None:
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get('ready'):
                self.hello, self.errors = msg, msg.get('errors') or {}
                loaded.set()
            elif w := waiting.get(msg.get('id')):
                w[1] = msg
                w[0].set()
        loaded.set()
        for w in list(waiting.values()):
            w[0].set()

    def wait_loaded(self, cancel: threading.Event, seconds: float = LOAD_S) -> None:
        end = time.monotonic() + seconds
        while not self.loaded.wait(0.05):
            pause(cancel, 0)
            if time.monotonic() > end:
                raise RuntimeError('the tracker host did not finish loading')
        if self.hello is None or not self.alive():
            raise RuntimeError('the tracker host did not start; its messages are above')

    def call(self, cmd: str, timeout: float = 2.0, **args) -> dict:
        with self.lock:
            if not self.alive():
                raise RuntimeError('the tracker host is not running')
            self.n += 1
            n, waiting = self.n, self.waiting
            w = waiting[n] = [threading.Event(), None]
            self.proc.stdin.write(json.dumps({'id': n, 'cmd': cmd, **args}) + '\n')
            self.proc.stdin.flush()
        try:
            if not w[0].wait(timeout):
                raise TimeoutError(f'the tracker host did not answer {cmd}')
            if w[1] is None:
                raise RuntimeError('the tracker host exited')
            if not w[1].get('ok'):
                raise RuntimeError(w[1].get('error') or f'{cmd} failed')
            return w[1]
        finally:
            waiting.pop(n, None)

    def quit(self, grace: float = 5.0) -> None:
        with self.lock:
            proc, self.proc = self.proc, None
        if proc is None:
            return
        with contextlib.suppress(OSError):
            proc.stdin.close()
        try:
            proc.wait(grace)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class HostController(Controller):
    input = 'clip'
    STOP_S, SAVE_S = 1.0, 20.0                                # how long STOP and saving may take to be answered

    def __init__(self, key: str, name: str, host: TrackerHost, root: Path = SONIC):
        self.key, self.name, self.host, self.root = key, name, host, Path(root)
        self.take_dir = self.log = None
        self.loaded = False                                   # the host holds a run of this tracker
        self.pos = None

    def _note(self, msg: str) -> None:
        if self.log:
            with open(self.log, 'a') as f:
                f.write(f'{time.strftime("%H:%M:%S")} {self.key}: {msg}\n')

    def available(self):
        need = [self.host.python, self.host.script, self.root / 'scripts/capture/render_rollout.py',
                self.root / 'GR00T-WholeBodyControl/.venv_sim/bin/python']
        missing = [str(p) for p in need if not p.exists()]
        if missing:
            return f'{self.name}: missing {", ".join(missing)}'
        if self.key in self.host.errors:
            return f'{self.name}: did not load: {self.host.errors[self.key]}'
        return None

    def files(self):
        return tracker_files(self.key, self.root)

    def session_start(self, log):
        self.log = Path(log)
        self.host.start(self.log)

    def session_end(self):
        self.loaded = self.active = False
        self.host.quit()

    def prepare(self, take_dir, log):
        self.take_dir, self.log = Path(take_dir), Path(log)

    def reset(self, cancel):
        self.active, self.loaded = True, False
        self.host.start(self.log)                             # in case it died since the evaluation began
        self.host.wait_loaded(cancel)
        reply = self.host.call('reset', timeout=30, key=self.key, clip=str(self.take_dir / CLIP))
        self.loaded = True
        self._note(f'reset: {reply["state"]}, host loaded in {self.host.hello.get("load_s")} s')
        pause(cancel, 0)

    def start(self, cancel):
        pause(cancel, 0)
        self.pos = None
        self.host.call('start')

    def freeze(self):
        self.host.call('freeze')

    def resume(self):
        self.host.call('resume')

    def end(self):
        self.host.call('end')

    def stop(self):
        if self.loaded and self.host.alive():
            try:
                self.host.call('stop', timeout=self.STOP_S)
            except (OSError, RuntimeError, TimeoutError) as e:
                self._note(f'STOP not answered ({e}); killing the tracker host')
                self.host.quit(grace=0)                       # no process left: nothing commands the simulated robot
        self.active = False
        return True

    def status(self):
        if not self.host.alive():
            return 'dead'
        try:
            reply = self.host.call('status', timeout=1.0)
        except TimeoutError:
            return 'stalled'
        except (OSError, RuntimeError):
            return 'dead'
        if reply['key'] != self.key:
            return 'dead'
        if reply.get('clip_s') is not None:
            self.pos = reply['clip_s'], reply['state'] in ('finishing', 'ending')
        return STATUS.get(reply['state'], 'dead')

    def position(self):
        return self.pos

    def video(self, out):
        if not self.loaded or not self.host.alive():
            return False
        for _ in range(60):                                   # after STOP the collapse is still being recorded
            reply = self.host.call('status')
            if reply['state'] != 'stopping':
                break
            time.sleep(0.1)
        npy = out.with_suffix('.npy')
        reply = self.host.call('save', timeout=self.SAVE_S, path=str(npy))
        self._note(f'recorded {reply["seconds"]} s, state {reply["state"]}, timing {reply["timing"]}')
        return render(self.root, npy, out, self._note)

    def close(self):
        if self.loaded and self.host.alive():
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                self.host.call('unload', key=self.key)
        self.loaded = self.active = False


class DeployHost(TrackerHost):
    """deploy_host.py. `session` is the controller whose simulator and deploy it holds."""

    session: str | None = None

    def __init__(self, python: Path = DEPLOY_PYTHON, script: Path = DEPLOY_SCRIPT):
        super().__init__(python, script)


class DeployController(HostController):
    STOP_S, SAVE_S = 40.0, 60.0
    READY_S = 200.0                                           # bring-up: simulator, container, deploy initialisation
    reset_pad_s = 45.0

    def __init__(self, key: str, host: DeployHost, root: Path = SONIC):
        super().__init__(key, DEPLOYS[key][0], host, root)

    def available(self):
        need = [self.host.python, self.host.script, self.root / 'scripts/capture/render_rollout.py',
                self.root / 'TensorRT', self.root / '../supermimic/deploy/sonic/sonic_sim.py',
                *(self.root / p for p in DEPLOYS[self.key][1])]
        missing = [str(p) for p in need if not p.exists()]
        if missing or not shutil.which('docker'):
            return f'{self.name}: missing {", ".join(missing) or "docker"}'
        if self.key in self.host.errors:
            return f'{self.name}: cannot run: {self.host.errors[self.key]}'
        if self.host.session and self.host.alive():           # what is running is ours
            return None
        if SonicController.deploys():
            return (f'{self.name}: a simulator or deploy that this station did not start is running. Ask its owner, '
                    'or wait until it is over.')
        free = gpu_free_mb()
        if free is not None and free < SonicController.MIN_GPU_MB:
            return f'{self.name}: only {free} MB free on the GPU (needs {SonicController.MIN_GPU_MB})'
        return None

    def files(self):
        deploy = self.root / (_REPO_DEPLOY if self.key == 'sonic' else _RM_DEPLOY)
        planner = [deploy / 'planner/target_vel/V2/planner_sonic.onnx'] if self.key == 'sonic' else []
        return [deploy / p for p in DEPLOY_FILES[self.key]] + planner

    def session_end(self):
        self.loaded = self.active = False
        self.host.session = None
        self.host.quit(grace=45)                              # it takes its simulator and container down first

    def reset(self, cancel):
        self.active, self.loaded = True, False
        self.host.start(self.log)
        self.host.wait_loaded(cancel)
        pause(cancel, 0)
        self.host.session, self.loaded = self.key, True       # from here STOP has something to stop
        t0 = time.monotonic()
        self.host.call('reset', timeout=60, key=self.key, clip=str(self.take_dir / CLIP))
        while True:
            pause(cancel, 0.25)
            reply = self.host.call('status', timeout=60)
            if reply['state'] == 'ready':
                break
            if reply['state'] != 'loading':
                raise RuntimeError(f'bring-up {reply["state"]}: {reply.get("error")}')
            if time.monotonic() - t0 > self.READY_S:
                raise RuntimeError('bring-up took too long')
        self._note(f'reset: ready after {time.monotonic() - t0:.1f} s')

    def stop(self):
        if not self.loaded or not self.host.alive():
            self.active = False
            return True
        try:
            gone = self.host.call('stop', timeout=self.STOP_S).get('stopped', True)
        except (OSError, RuntimeError, TimeoutError) as e:
            self._note(f'STOP not answered ({e}); killing the container')
            gone = self._kill()
        self._note(f'STOP: deploy {"gone" if gone else "STILL RUNNING"}')
        if gone:
            self.active = False
        return gone

    def _kill(self) -> bool:
        """The bridge does not answer: remove it and its container. True once the container is gone."""
        self.host.session = None
        self.host.quit(grace=0)
        gone = False
        for args in (['kill', CONTAINER], ['ps', '-q', '--filter', f'name=^/{CONTAINER}$']):
            try:
                r = docker(*args)
                gone = args[0] == 'ps' and r.returncode == 0 and not r.stdout.strip()
            except (OSError, subprocess.SubprocessError) as e:
                self._note(f'docker {args[0]}: {e}')
        return gone

    def close(self):
        if self.loaded and self.host.alive():
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                self.host.call('unload', timeout=60, key=self.key)
        if self.host.session == self.key:
            self.host.session = None
        self.loaded = self.active = False


def deploy_controllers(host: DeployHost | None = None) -> list[Controller]:
    host = host or DeployHost()
    return [DeployController(key, host) for key in DEPLOYS]


def tracker_controllers(host: TrackerHost | None = None) -> list[Controller]:
    host = host or TrackerHost()
    return [HostController(key, name, host) for key, name in TRACKERS]
