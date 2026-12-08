"""The eight clip controllers on the REAL G1 for the Rollout tab (or the same steps against the simulator).

The robot side is sonic-workspace/scripts/trackers/real_host.py, which owns the deploy, kill switch and recorder. A
"deploy" is the C++ one for SONIC and realmimic, tracker_deploy.py for the six others. Nothing stops a robot that is
falling, and a clip needs no rehearsal: a person stops it. It
differs from the simulator controllers in what an operator has to do by hand:

  reset    the deploy is initialised; the policy is NOT in control yet
  engage   the policy takes over and holds the standing pose
  start / freeze / resume / end     as in the simulator; the robot is still standing, held by the policy, afterwards
  release  once a person supports the robot: damping, everything is taken down

While a deploy is up ("holding") nothing here ends it on its own: not close(), not the end of an evaluation, not the
station shutting down. Only release() and stop() do.

Direct takeover: reset() while a controller holds the robot loads the next one beside it ("pending"; it sends nothing),
and engage() hands the robot over. The robot stays standing, so there is no release between two runs.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import time
from pathlib import Path

from .checkpoints import DEPLOY_FILES, tracker_files
from .clips import CLIP
from .controllers import Controller, pause
from .pico import SONIC
from .trackers import DEPLOY_PYTHON, STATUS, TRACKERS, HostController, TrackerHost, docker

REAL_SCRIPT = SONIC / 'scripts/trackers/real_host.py'
CONTAINERS = '^/g1-eval-deploy(-2)?$'                         # the names real_host.py gives them
ROBOTS = (('sonic', 'SONIC (G1 joint reference)'), ('realmimic', 'realmimic'), *TRACKERS)


def robot_link() -> bool:
    try:
        out = subprocess.run(['ip', '-o', '-4', 'addr', 'show'], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return ' 192.168.123.' in out


def tracker_running() -> bool:
    """A tracker_deploy.py is running on this PC (the script itself, not a command line that mentions it)."""
    for p in Path('/proc').glob('[0-9]*'):
        with contextlib.suppress(OSError):
            argv = (p / 'cmdline').read_bytes().decode(errors='replace').split('\0')
            script = next((a for a in argv[1:] if a and not a.startswith('-')), '')
            if os.path.basename(argv[0]).startswith('python') and os.path.basename(script) == 'tracker_deploy.py':
                return True
    return False


class RobotHost(TrackerHost):
    holder: str | None = None                                 # key of the controller whose deploy may be up
    pending: str | None = None                                # key of the one loaded beside it, to take over

    def __init__(self, sim: bool, python: Path = DEPLOY_PYTHON, script: Path = REAL_SCRIPT):
        super().__init__(python, script, args=('--sim',) if sim else ())
        self.sim = sim
        self.controllers: list = []

    def gone(self) -> None:
        """Nothing is up any more."""
        self.holder = self.pending = None
        for c in self.controllers:
            c.active = False

    def quit(self, grace: float = 60.0) -> None:
        """Close its input; never kill it. With a deploy up it keeps the robot standing until a person stops that."""
        with self.lock:
            proc, self.proc = self.proc, None
        if proc is None:
            return
        with contextlib.suppress(OSError):
            proc.stdin.close()
        if self.holder is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(grace)


class RobotController(HostController):
    READY_S, ENGAGE_S, RELEASE_S, STOP_S = 220.0, 60.0, 90.0, 60.0
    # No padding, the operator's choice: a policy is ready as soon as it is, although the wait then hints which kind it is.
    reset_pad_s = takeover_pad_s = 0.0
    run_dir: str | None = None                                # logs and joint recording of the last run

    def __init__(self, key: str, name: str, host: RobotHost, root: Path = SONIC):
        super().__init__(key, name, host, root)
        self.robot = 'sim' if host.sim else 'real'
        self.checked = 0.0
        host.controllers.append(self)

    def available(self):
        missing = [str(p) for p in (self.host.python, self.host.script, self.root / 'scripts/g1_kill.sh')
                   if not p.exists()]
        if missing:
            return f'{self.name}: missing {", ".join(missing)}'
        if self.key in self.host.errors:
            return f'{self.name}: cannot run: {self.host.errors[self.key]}'
        if self.robot == 'real' and self.host.holder is None and not robot_link():
            return f'{self.name}: the robot link is down (no 192.168.123.x address on this PC)'
        return None

    def files(self):
        if self.key not in DEPLOY_FILES:                  # run by tracker_deploy.py
            return tracker_files(self.key, self.root) + [self.root / 'scripts/trackers/tracker_deploy.py']
        # as real_host.py chooses it
        deploy = Path(os.environ.get('RM_SAFE_DEPLOY') or self.root.resolve().parent / 'rm-sonic-safe/gear_sonic_deploy')
        return [deploy / p for p in DEPLOY_FILES[self.key]]

    def holding(self) -> bool:
        return self.host.holder == self.key

    def up(self) -> bool:
        return self.key in (self.host.holder, self.host.pending)

    def _drop_pending(self) -> None:
        """Take down what is loaded beside the controller in control; that one is not touched."""
        key, self.host.pending = self.host.pending, None
        if key is None:
            return
        if self.host.alive():
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                self.host.call('unload', key=key)
        for c in self.host.controllers:
            if c.key == key and not c.holding():
                c.active = False

    def _seen(self, reply: dict) -> dict:
        if reply.get('key') == self.key:
            self.run_dir = reply.get('run_dir') or self.run_dir
            if reply.get('clip_s') is not None:
                self.pos = reply['clip_s'], reply['state'] in ('finishing', 'ending')
        if not reply.get('deployed'):
            if reply['state'] in ('idle', 'failed', 'stopped') and (self.host.holder or self.host.pending):
                self._note(f'the deploy is gone ({reply["state"]}) {reply.get("error") or ""}')
                self.host.gone()
        elif reply['state'] == 'failed' and self.host.pending is not None:
            # the one to take over did not make it; whoever the bridge names still has the robot
            self._note(f'takeover failed: {reply.get("error") or ""}')
            self._drop_pending()
            self.host.holder = reply.get('holder') or self.host.holder
        return reply

    def _wait(self, cancel, busy: str, goal: str, seconds: float) -> None:
        end = time.monotonic() + seconds
        while True:
            pause(cancel, 0.25)
            reply = self._seen(self.host.call('status', timeout=60))
            if reply['state'] == goal:
                return
            if reply['state'] != busy:
                raise RuntimeError(f'{reply["state"]}: {reply.get("error")}')
            if time.monotonic() > end:
                raise RuntimeError(f'still {busy} after {seconds:.0f} s')

    def reset(self, cancel):
        takeover = self.host.holder is not None
        if takeover and not self.host.alive():
            raise RuntimeError('the bridge to the held robot is gone: support the robot and use STOP')
        self.pos = self.run_dir = None
        self.host.start(self.log)
        self.host.wait_loaded(cancel)
        pause(cancel, 0)
        self.active = True                                    # from here STOP has something to stop
        if takeover:
            self.host.pending = self.key
        else:
            self.host.holder = self.key
        try:
            self.host.call('reset', timeout=60, key=self.key, clip=str(self.take_dir / CLIP),
                           **({'takeover': True} if takeover else {}))
        except RuntimeError:
            if takeover:                                      # refused: nothing was started
                self.host.pending = None
                self.active = self.holding()
            else:
                self.host.gone()
            raise
        self._wait(cancel, 'loading', 'armed', self.READY_S)
        self._note(f'armed{" beside the controller in control" if takeover else ""}, run folder {self.run_dir}')

    def engage(self, cancel):
        self.host.call('engage', timeout=30)
        self._wait(cancel, 'engaging', 'ready', self.ENGAGE_S)
        self.host.holder, self.host.pending = self.key, None
        for c in self.host.controllers:
            c.active = c is self

    def release(self, cancel):
        self.host.call('release', timeout=60)
        self._wait(cancel, 'releasing', 'idle', self.RELEASE_S)
        self.host.gone()

    def start(self, cancel):
        pause(cancel, 0)
        self.pos = None
        self.host.call('start')

    def status(self):
        # a bridge that does not answer may still leave the deploy running: never report that as 'dead'
        if not self.host.alive():
            return 'stalled' if self.holding() else 'dead'
        try:
            reply = self._seen(self.host.call('status', timeout=1.0))
        except (OSError, RuntimeError, TimeoutError):
            return 'stalled'
        return STATUS.get(reply['state'], 'dead') if reply['key'] == self.key else 'dead'

    def session_start(self, log):
        self.log = Path(log)
        if self.host.holder is None or self.host.alive():      # a new bridge would know nothing of a held robot
            self.host.start(self.log)

    def keepalive(self):
        """Notice a deploy that a watchdog or the kill switch ended while nothing was running."""
        if time.monotonic() - self.checked < 1.0 or not self.up() or not self.host.alive():
            return
        self.checked = time.monotonic()
        with contextlib.suppress(OSError, RuntimeError, TimeoutError):
            self._seen(self.host.call('status', timeout=0.5))

    def stop(self):
        if not self.up():
            self.active = False
            return True
        try:
            gone = self.host.call('stop', timeout=self.STOP_S).get('stopped', True)
        except (OSError, RuntimeError, TimeoutError) as e:
            self._note(f'STOP not answered by the bridge ({e}); running the kill switch')
            gone = self._kill()
        self._note(f'STOP: deploy {"gone" if gone else "STILL RUNNING"}')
        if gone:
            self.host.gone()
        return gone

    def _kill(self) -> bool:
        """The project's kill switch, run from here. True once any container and tracker controller is gone."""
        try:
            args = ['--iface', 'lo'] if self.robot == 'sim' else []
            r = subprocess.run(['bash', str(self.root / 'scripts/g1_kill.sh'), *args], capture_output=True, text=True,
                               timeout=40)
            self._note(r.stdout[-2000:] + r.stderr[-2000:])
            left = docker('ps', '-q', '--filter', f'name={CONTAINERS}')
        except (OSError, subprocess.SubprocessError) as e:
            self._note(f'kill switch: {e}')
            return False
        return left.returncode == 0 and not left.stdout.strip() and not tracker_running()

    def video(self, out):
        return False                                          # saving must not touch the robot; joints are in run_dir

    def station_closing(self):
        """The bridge notices its input ending and goes on holding a held robot."""
        self.host.quit()

    def session_end(self):
        """A held robot keeps its bridge: release, STOP and the next takeover go through it."""
        self.loaded = False
        if self.host.holder is not None:
            if self.holding():
                self._note('the evaluation is over and the robot is still held')
            else:
                self.active = False
            return
        self.active = False
        self.host.quit()

    def close(self):
        """Never ends the deploy in control (STOP stays possible); only what is loaded beside it, or nothing."""
        if self.host.pending == self.key:
            self._drop_pending()
        if self.holding():
            return
        if self.host.holder is None and self.host.alive():
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                self.host.call('unload', key=self.key)
        self.active = False


def robot_controllers(sim: bool, host: RobotHost | None = None) -> list[Controller]:
    host = host or RobotHost(sim)
    return [RobotController(key, name, host) for key, name in ROBOTS]
