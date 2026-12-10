"""Blind A/B rollout of whole-body controllers on one approved take, in the simulator or on the real G1 (robot.py).

One session at a time. Each side: idle -> resetting -> check -> ready -> starting -> running <-> frozen -> ending -> done.
With `robot` controllers a side goes: resetting -> check -(confirm)-> engaging -> ready -> ... -> done, and the deploy
stays up (the robot is "held") until release() or STOP. Meanwhile the next side, or the next evaluation, can be set up:
its controller takes over from the one holding the robot (robot.py). Scoring and discarding leave the robot held.
STOP works in every state. When both sides are done the operator scores them; only saving reveals the controllers.

Blinding: public() is the only thing the page ever gets. It carries no controller names, adapter errors or log lines
until the result is saved. The mapping lives in <data>/rollouts/<id>/session.json, which no route serves.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import secrets
import threading
import time
import traceback
from pathlib import Path

import numpy as np

from .camera import Camera, Recording
from .checkpoints import fingerprint
from .clips import CLIP, ClipRunner
from .controllers import Cancelled, Controller, pause, render
from .pico import SONIC
from .results import FACTORS, checked_scores
from .unfinished import DIR as UNFINISHED, holds_back, missing
from .router_client import RouterLink
from .store import DIFFICULTY_SCALE, Store, _write_json, difficulty

log = logging.getLogger('g1_capture')

SIDES = ('A', 'B')
INPUTS = {'clip': 'G1 joint clip', 'smpl': 'SMPL from video (SONIC)'}   # what the controllers are given
RUNNING = ('running', 'frozen', 'ending')                 # a run is in progress
MOVING = ('resetting', 'engaging', 'starting', 'releasing', *RUNNING)              # nothing else may be started now
HEARTBEAT_S = 3.0
FILM_AFTER_S = 1.0                                        # the camera keeps filming this long after a run ends
STALLED = 'The take is no longer being sent and FREEZE does not work. Use STOP when you want to end it.'


def standing(recording: Path) -> bool | None:
    """Did the run end with the robot on its feet? From the last row [t, x, y, z, qw, qx, qy, qz, joints.., wall] of the
    recording; None if there is none. Shown to the operator so that the page never claims a pose it did not reach."""
    try:
        row = np.load(recording, allow_pickle=False)[-1]
        z, qx, qy = float(row[3]), float(row[5]), float(row[6])
    except (OSError, ValueError, IndexError):
        return None
    return z > 0.6 and 1 - 2 * (qx * qx + qy * qy) > 0.94             # pelvis up, tilted less than 20 degrees


def new_side() -> dict:
    return {'state': 'idle', 'standing': None, 'outcome': None, 'video': None, 'attempts': 0, 'note': '', 't_start': None, 't_stop': None,
            'clip_s': None, 'returning': False,
            'takeover': False,                    # the last reset took the robot over from a controller holding it
            'autoload': False}                    # this run just ended: load the other side's policy by itself


class Rollout:
    def __init__(self, store: Store, controllers: list[Controller], heartbeat_s: float = HEARTBEAT_S,
                 clips: ClipRunner | None = None, router: RouterLink | None = None, camera: Camera | None = None,
                 institution: str = '', scene: str = ''):
        self.institution, self.scene = institution, scene    # where results come from, set when the station starts
        self.store, self.controllers, self.heartbeat_s, self.clips = store, controllers, heartbeat_s, clips
        self.closing: threading.Thread | None = None      # releasing the last evaluation's controllers
        self.mock = any(c.mock for c in controllers)
        self.robot = next((c.robot for c in controllers if c.robot), None)    # 'real', 'sim' or None
        self.camera = camera if self.robot else None      # films the robot; the simulator renders its own videos
        self.film: Recording | None = None                # of the run in progress
        self.lock = threading.RLock()
        self.s: dict | None = None
        self.cancel = threading.Event()                   # of the reset/start that is running
        self.beat = time.monotonic()
        self.stop_failed = False
        self.working = False                              # a reset/start thread has not finished yet
        self.releasing = False                            # release() has not finished yet
        self.quit = threading.Event()
        self.rendering = threading.Lock()                 # one reference preview at a time
        self.thread = threading.Thread(target=self._monitor, daemon=True)
        self.thread.start()
        self.router = router                              # picks the pair and keeps results; None: all local
        if router:
            router.take_now = self._take_now              # a link that reports difficulty and instruction reads them here
            router.start(store.root / 'rollouts', lambda: self.holding() or any(c.active for c in self.controllers))

    def holding(self) -> bool:
        return any(c.holding() for c in self.controllers)

    # ---------------------------------------------------------------- setup
    def inputs(self) -> list[str]:
        return [k for k in INPUTS if any(c.input == k for c in self.controllers)]

    def _input(self, wanted: str | None) -> str:
        if wanted and wanted not in self.inputs():
            raise ValueError('no controller takes that input')
        return wanted or self.inputs()[0]

    def _why(self, kind: str, cid: str, take: dict, input: str) -> str:
        """Why an unchanged approved take cannot be given to controllers of this input, or ''."""
        if input == 'smpl':
            p = take.get('processing') or {}
            if kind == 'pico':
                return 'not a video take'
            return 'not processed' if p.get('state') != 'done' or p.get('stale') or 'pad_before_frames' not in p else ''
        if self.clips is None:
            return 'G1 clips are not enabled'
        state = self.clips.status(cid, take['take_id'])['state']
        if state == 'done' and self.robot:
            folder = self.store.path(cid) / 'takes' / take['take_id']
            return next((why for c in self.controllers if not c.available() and (why := c.take_why(folder))), '')
        return {'done': '', 'queued': 'the G1 clip is being built', 'running': 'the G1 clip is being built',
                'failed': 'the G1 clip failed (see Library)'}.get(state, 'no G1 clip (build it in Library)')

    def takes(self, input: str | None = None) -> list[dict]:
        """Approved takes, each with why it cannot be used (empty if it can)."""
        input = self._input(input)
        out = []
        for cap in self.store.list():
            if not cap.get('approved_takes'):
                continue
            cid = cap['capture_id']
            approved = json.loads((self.store.path(cid) / 'approved.json').read_text())['takes']
            now = {t['take_id']: t for t in self.store.takes(cid)}
            for a in approved:
                t = now.get(a['take_id'])
                why = ('changed since approval' if not t or (t['in_s'], t['out_s']) != (a['in_s'], a['out_s']) else
                       self._why(cap['kind'], cid, t, input))
                warn = ('' if why or input != 'clip' else
                        '; '.join(self.clips.status(cid, a['take_id']).get('warnings') or []))
                out.append({'capture_id': cid, 'take_id': a['take_id'], 'label': (t or a).get('label') or '',
                            'seconds': round(a['out_s'] - a['in_s'], 2), 'why': why, 'warn': warn,
                            'instruction': (t or a).get('instruction') or '',
                            'kind': cap['kind'], 'in_s': a['in_s'], 'out_s': a['out_s'],
                            # read from the take as it is now: it can be rated after approval
                            'difficulty': difficulty(t) if t else None, 'difficulty_scale': DIFFICULTY_SCALE})
        return out

    def _take_now(self, capture_id: str, take_id: str) -> dict | None:
        """The take as it is now (instruction, difficulty), or None."""
        try:
            t = next(t for t in self.store.takes(capture_id) if t['take_id'] == take_id)
        except (StopIteration, OSError, ValueError, KeyError):
            return None
        return {'instruction': t.get('instruction') or '', 'difficulty': difficulty(t)}

    def uses(self, capture_id: str) -> bool:
        """Whether an evaluation that is still open works on a take of this capture."""
        s = self.s
        return bool(s and s['phase'] == 'open' and s['take']['capture_id'] == capture_id)

    def _evaluations(self) -> dict[tuple, int]:
        """How many saved results each take already has."""
        count: dict[tuple, int] = {}
        for path in [*(self.store.root / 'rollouts').glob('*/result.json'),
                     # saved with an empty box and not moved yet: the next suggestion comes right after the save
                     *(self.store.root / 'rollouts').glob('*/result.pending.json'),
                     *(self.store.root / UNFINISHED).glob('*/result.json')]:         # waiting for notes: still evaluated
            try:
                result = json.loads(path.read_text())
                if result.get('mock') == self.mock and result.get('simulator_only', True) == (self.robot != 'real'):
                    key = (result['take']['capture_id'], result['take']['take_id'])
                    count[key] = count.get(key, 0) + 1
            except (OSError, ValueError, KeyError):
                continue
        return count

    def reference(self, capture_id: str, take_id: str) -> Path:
        """A video of the G1 clip itself (the motion the policies are asked to do), rendered once per clip."""
        # any input: the preview is of the clip, whatever the controllers are given
        if not any((t['capture_id'], t['take_id']) == (capture_id, take_id) and t['why'] != 'changed since approval'
                   for t in self.takes()):
            raise KeyError('that take is not approved')
        if self.clips is None or self.clips.status(capture_id, take_id)['state'] != 'done':
            raise KeyError('no G1 clip for this take')
        folder = self.store.path(capture_id) / 'takes' / take_id
        clip, out = folder / CLIP, folder / 'reference.mp4'
        with self.rendering:
            if not clip.exists():
                raise KeyError('no G1 clip for this take')
            if not out.exists() or out.stat().st_mtime < clip.stat().st_mtime:
                with np.load(clip, allow_pickle=False) as c:
                    pos, quat, joints = c['body_pos_w'][:, 0], c['body_quat_w'][:, 0], c['joint_pos']
                t = np.arange(len(joints)) / 50.0
                npy = folder / 'reference.npy'
                np.save(npy, np.column_stack([t, pos, quat, joints, t]))
                notes = []
                if not render(SONIC, npy, out, notes.append):
                    log.warning('reference preview of %s %s: %s', capture_id, take_id, ' '.join(notes))
                    raise KeyError('the preview could not be rendered')
        return out

    def setup(self, input: str | None = None) -> dict:
        input = self._input(input)
        found = [(c, c.available()) for c in self.controllers if c.input == input]
        n = sum(not why for _, why in found)
        takes = self.takes(input)
        done = self._evaluations()
        for t in takes:
            t['evaluations'] = done.get((t['capture_id'], t['take_id']), 0)
        usable = [t for t in takes if not t['why']]
        best = min(usable, key=lambda t: t['evaluations'], default=None)       # the least evaluated one
        return {'mock': self.mock, 'robot': self.robot, 'suggested': best and [best['capture_id'], best['take_id']], 'input': input, 'inputs': [{'key': k, 'label': INPUTS[k]} for k in self.inputs()],
                'available': n, 'dry_run': n == 1, 'problems': [why for _, why in found if why],
                'takes': takes}

    def new(self, capture_id: str, take_id: str, operator: str, input: str | None = None) -> dict:
        input = self._input(input)
        take = next((t for t in self.takes(input) if (t['capture_id'], t['take_id']) == (capture_id, take_id)), None)
        if not take:
            raise ValueError('that take is not approved')
        if take['why']:
            raise ValueError(f'this take cannot be used: {take["why"]}')
        if take['difficulty'] is None:                    # rated before any run, so no policy can influence it
            raise ValueError('rate the difficulty of this motion (1 to 10) first')
        if self.closing:
            self.closing.join(20)                         # or it would release what this evaluation is about to load
            if self.closing.is_alive():
                raise RuntimeError('the last evaluation is still shutting down; try again in a moment')
        rid = f'{time.strftime("%Y%m%d-%H%M%S")}-{secrets.token_hex(2)}'
        picked = self._ask_router(rid, take, operator, input)     # before the lock: a slow router must not hold it
        # Every controller on offer, so the wait says nothing about A and B. Outside the lock: STOP must not wait.
        base = SONIC.resolve().parent
        checkpoints = {c.key: fingerprint(c, base) for c in self.controllers if c.input == input and not c.available()}
        with self.lock:
            if self.s and self.s['phase'] == 'open':
                raise RuntimeError('finish or discard the current evaluation first')
            if self.releasing:
                raise RuntimeError('the robot is being released; wait a moment')
            if any(c.active and not c.holding() for c in self.controllers):
                raise RuntimeError('a controller is still active; wait a moment or press STOP')
            pool = [c for c in self.controllers if c.input == input and not c.available()]
            if not pool:
                raise RuntimeError('no controller is available (see the notes above the take list)')
            by_key = {c.key: c for c in pool}
            if picked and set(picked) <= set(by_key):
                pair, assigned_by = [by_key[k] for k in picked], 'router'
            else:
                rng = random.SystemRandom()
                pair, assigned_by = rng.sample(pool, 2) if len(pool) > 1 else pool * 2, 'station'
            root = self.store.root / 'rollouts' / rid
            root.mkdir(parents=True)
            self.s = {'id': rid, 'root': root, 'take': take, 'input': input, 'operator': operator, 'phase': 'open',
                      'dry_run': len(pool) == 1, 'created': time.time(), 'map': dict(zip(SIDES, pair)),
                      'sides': {x: new_side() for x in SIDES}, 'current': None, 'interventions': [],
                      'lead_s': self._lead_s(take) if input == 'clip' else 0.0,
                      'assigned_by': assigned_by if self.router else None,
                      'checkpoints': {x: checkpoints.get(c.key) for x, c in zip(SIDES, pair)}}
            self._persist()
            for c in pool:                                # all of them, so that loading says nothing about A and B
                try:
                    c.session_start(root / 'server.log')
                except Exception:
                    self._private(f'{c.key}: session start failed\n{traceback.format_exc()}')
        return self.public()

    def _router_group(self, input: str) -> dict:
        mode = 'mock' if self.mock else {'real': 'real', 'sim': 'robot-sim'}.get(self.robot, 'sim')
        return {'campaign': self.store.campaign, 'mode': mode, 'input': input}

    def _ask_router(self, rid: str, take: dict, operator: str, input: str) -> tuple[str, str] | None:
        if not self.router or (self.s and self.s['phase'] == 'open'):
            return None
        pool = [c.key for c in self.controllers if c.input == input and not c.available()]
        if len(pool) < 2:
            return None
        return self.router.assign({'rollout_id': rid, **self._router_group(input), 'operator': operator,
                                   'instruction': take.get('instruction') or '',
                                   'take': {k: take[k] for k in ('capture_id', 'take_id')}, 'controllers': pool})

    def recover(self, rid: str) -> None:
        """Reopen an evaluation that was left open when the station stopped, to score and save it.

        Only one whose runs are both over with their videos kept; nothing is loaded and nothing moves the robot. The
        policy files are fingerprinted as they are now, so the result says so if they changed since the runs."""
        with self.lock:
            if self.s and self.s['phase'] == 'open':
                raise RuntimeError('an evaluation is already open')
            root = self.store.root / 'rollouts' / rid
            doc = json.loads((root / 'session.json').read_text())
            by_key = {c.key: c for c in self.controllers}
            if doc['phase'] != 'open' or doc['dry_run'] or doc['mock'] != self.mock:
                raise RuntimeError('that evaluation is not an unsaved one of this station')
            if not set(doc['controllers'].values()) <= set(by_key):
                raise RuntimeError('this station does not have the controllers of that evaluation')
            sides = {x: {**new_side(), **doc['sides'][x]} for x in SIDES}
            for x, r in sides.items():
                if r['state'] != 'done' or r['video'] != 'ready' or not (root / f'{x.lower()}.mp4').is_file():
                    raise RuntimeError(f'side {x} did not finish with a video; discard it instead')
            pair = [by_key[doc['controllers'][x]] for x in SIDES]
            take = doc['take']
            kept = sorted(root.glob('requested.*'))
            requested = None
            if kept:
                requested = {'file': kept[0].name, 'sha256': hashlib.sha256(kept[0].read_bytes()).hexdigest(),
                             'in_s': take.get('in_s'), 'out_s': take.get('out_s')}
            base = SONIC.resolve().parent
            self.s = {'id': rid, 'root': root, 'take': take, 'input': doc['input'], 'operator': doc['operator'],
                      'phase': 'open', 'dry_run': False, 'created': doc['created'], 'map': dict(zip(SIDES, pair)),
                      'sides': sides, 'current': None, 'interventions': doc['interventions'],
                      'lead_s': self._lead_s(take) if doc['input'] == 'clip' else 0.0, 'assigned_by': None,
                      'checkpoints': {x: fingerprint(c, base) for x, c in zip(SIDES, pair)}, 'requested': requested}
            self._private('recovered after the station stopped: both runs were over; policy files fingerprinted now')
            self._persist()

    def _lead_s(self, take: dict) -> float:
        """How much of the clip comes before the take: standing still, then moving into the first pose."""
        if self.clips is None:
            return 0.0
        report = self.clips.status(take['capture_id'], take['take_id']).get('report') or {}
        return report.get('pre_frames', 0) / 50

    def _progress(self, r: dict) -> dict:
        """Which part of the run this is, from how far the controller says it is in the clip (not from the clock).
        The same for every controller, so it says nothing about which policy is running."""
        s = self.s
        if r['clip_s'] is None:
            return {'phase': None, 'motion_s': None, 'starts_in_s': None}
        t, total = r['clip_s'] - s['lead_s'], s['take']['seconds']
        phase = 'return' if r['returning'] else 'approach' if t < 0 else 'motion'
        return {'phase': phase, 'motion_s': round(max(0.0, min(t, total)), 1), 'starts_in_s': round(max(0.0, -t), 1)}

    # ---------------------------------------------------------------- state
    def public(self) -> dict:
        with self.lock:
            s = self.s
            out = {'mock': self.mock, 'robot': self.robot, 'held': self.holding(), 'releasing': self.releasing,
                   'active': any(c.active for c in self.controllers), 'stop_failed': self.stop_failed, 'session': None,
                   'camera': self.camera.status() if self.camera else None}
            if not s:
                return out
            sides = {x: {**{k: r[k] for k in ('state', 'outcome', 'standing', 'video', 'attempts', 'note', 'takeover')},
                         **self._progress(r),
                         'elapsed': round((r['t_stop'] or time.time()) - r['t_start'], 1) if r['t_start'] else None}
                     for x, r in s['sides'].items()}
            out['session'] = {
                'id': s['id'], 'take': s['take'], 'input': s['input'], 'operator': s['operator'], 'phase': s['phase'],
                'dry_run': s['dry_run'],
                'current': s['current'], 'sides': sides, 'interventions': list(s['interventions']),
                'scorable': s['phase'] == 'open' and all(r['state'] == 'done' and r['video'] != 'pending' for r in s['sides'].values()),
                'reveal': {x: c.name for x, c in s['map'].items()} if s['phase'] == 'saved' else None,
                'unfinished': s.get('unfinished')}      # which text boxes were empty: it waits in unfinished/
            return out

    def _persist(self) -> None:
        s = self.s
        doc = {k: s[k] for k in ('id', 'take', 'input', 'operator', 'phase', 'dry_run', 'created', 'sides',
                                 'interventions')}
        doc.update(mock=self.mock, versions=self.store.versions, controllers={x: c.key for x, c in s['map'].items()})
        _write_json(s['root'] / 'session.json', doc)

    def _private(self, msg: str) -> None:
        if self.s:
            with open(self.s['root'] / 'server.log', 'a') as f:
                f.write(f'{time.strftime("%H:%M:%S")} {msg}\n')

    def _event(self, side: str, action: str) -> None:
        rec = self.s['sides'][side]
        now = time.time()
        self.s['interventions'].append({'side': side, 'attempt': rec['attempts'], 'action': action, 'wall': round(now, 2),
                                        't_run': round(now - rec['t_start'], 2) if rec['t_start'] else None})
        self._persist()

    def _open(self) -> dict:
        if not self.s or self.s['phase'] != 'open':
            raise RuntimeError('no evaluation is open')
        return self.s

    def _current(self, *states: str) -> tuple[str, dict, Controller]:
        s = self._open()
        side = s['current']
        if not side or s['sides'][side]['state'] not in states:
            raise RuntimeError(f'only possible while {" or ".join(states)}')
        return side, s['sides'][side], s['map'][side]

    def heartbeat(self) -> None:
        self.beat = time.monotonic()

    # ---------------------------------------------------------------- one side
    def reset(self, side: str, ack: bool = False) -> dict:
        with self.lock:
            s = self._open()
            if self.robot == 'real' and ack is not True:
                raise RuntimeError('confirm the safety checklist first')
            if side not in SIDES:
                raise ValueError('side must be A or B')
            if any(r['state'] in MOVING for r in s['sides'].values()):
                raise RuntimeError('wait for the current step to finish, or press STOP')
            if self.working or self.releasing:
                raise RuntimeError('wait a moment: the last step is still shutting down')
            if any(r['video'] == 'pending' for r in s['sides'].values()):
                raise RuntimeError('wait: the last video is still being saved')
            self._keep_requested(s)
            ctrl, prev = s['map'][side], s['current']
            if prev and prev != side and s['sides'][prev]['state'] in ('check', 'ready'):
                s['sides'][prev]['state'] = 'idle'
            rec = s['sides'][side]
            rec.update(new_side(), state='resetting', attempts=rec['attempts'])
            s['current'] = side
            self.stop_failed = False
            self.cancel = cancel = threading.Event()
            ctrl.active = True                            # STOP applies from this moment

            # A reset that takes long must not tell the sides apart.
            rec['takeover'] = takeover = self.holding()
            pad = max(getattr(c, 'takeover_pad_s', c.reset_pad_s) if takeover else c.reset_pad_s
                      for c in s['map'].values())

            def work():
                t0 = time.monotonic()
                for other in self.controllers:
                    if other is not ctrl:
                        other.close()
                ctrl.prepare(self.store.take_dir(s['take']['capture_id'], s['take']['take_id']), s['root'] / 'server.log')
                if cancel.is_set():
                    raise Cancelled()
                ctrl.reset(cancel)
                rec['run_dir'] = getattr(ctrl, 'run_dir', None)       # private: the folder name says which controller
                pause(cancel, max(0.0, pad - (time.monotonic() - t0)))
            self._spawn(side, ctrl, work, 'check', cancel, 'reset')
            self._event(side, 'reset')
        return self.public()

    def _load_next(self, side: str) -> None:
        """After a run that left the robot held, load the other side beside the holder, if it has not run yet.
        Nothing moves: control is only handed over by confirm()."""
        other = SIDES[1 - SIDES.index(side)]
        rec = self.s['sides'][other]
        if not self.holding() or self.releasing or rec['state'] != 'idle' or rec['attempts']:
            return
        try:
            self.reset(other, ack=True)
        except (OSError, RuntimeError, ValueError):
            self._private(f'{other}: could not be loaded by itself\n{traceback.format_exc()}')

    def unload(self) -> dict:
        """Put away the policy loaded to take over and go back to the other side's finished run. The one in control
        is not touched."""
        with self.lock:
            side, rec, ctrl = self._current('resetting', 'check', 'error')
            other = SIDES[1 - SIDES.index(side)]
            if not (rec['takeover'] and self.holding() and self.s['sides'][other]['state'] == 'done'):
                raise RuntimeError('there is no policy loaded to take over')
            loading = rec['state'] == 'resetting'
            self.cancel.set()                             # a reset still running closes its controller itself
            self._event(side, 'unload')
            rec.update(new_side(), attempts=rec['attempts'])
            self.s['current'] = other
            if not loading:
                ctrl.close()
        return self.public()

    def _keep_requested(self, s: dict) -> None:
        """Copy the motion the controllers are about to be given into the rollout folder: the take can be trimmed,
        rebuilt or removed later. Both sides must get the same one."""
        cid, tid = s['take']['capture_id'], s['take']['take_id']
        try:
            take = next((t for t in self.store.takes(cid) if t['take_id'] == tid), {})
        except (KeyError, OSError):
            return                                        # no capture behind it (mock takes)
        processing = take.get('processing') or {}
        src, name = ((CLIP, 'requested.rawgs.npz') if s['input'] == 'clip' else
                     (processing.get('hpe'), 'requested.hpe.pt'))
        if not src:
            return
        src = self.store.path(cid) / 'takes' / tid / src
        if not src.is_file():
            return                                        # mock takes have none; a real controller fails by itself
        try:
            data = src.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if s.get('requested'):
                if s['requested']['sha256'] != digest:
                    raise RuntimeError('the motion of this take has changed since the first run: discard this '
                                       'evaluation and start a new one')
                return
            (s['root'] / name).write_bytes(data)
        except OSError as e:
            raise RuntimeError(f'cannot keep a copy of the requested motion: {e.strerror}') from None
        s['requested'] = {'file': name, 'sha256': digest, 'in_s': take.get('in_s'), 'out_s': take.get('out_s'),
                          **{k: v for k, v in processing.items() if s['input'] == 'smpl' and k.startswith('pad_')}}

    def _spawn(self, side, ctrl, fn, then, cancel, what):
        s = self.s

        def run():
            try:
                step()
            finally:
                self.working = False

        def step():
            try:
                fn()
            except Cancelled:
                self._private(f'{side}: {what} cancelled')
                ctrl.close()
            except Exception:
                self._private(f'{side}: {what} failed\n{traceback.format_exc()}')
                log.warning('rollout: side %s %s failed, see %s', side, what, s['root'] / 'server.log')
                if what == 'start':
                    self._film_drop()
                try:
                    if what in ('reset', 'start'):
                        ctrl.close() if what == 'reset' else ctrl.end()
                except Exception:
                    self._private(traceback.format_exc())
                with self.lock:
                    if cancel.is_set():
                        return
                    details = f'Details are in rollouts/{s["id"]}/server.log (it names the controller).'
                    rec = s['sides'][side]
                    if what == 'release':
                        rec.update(state=rec['released_from'], note=f'Release failed. Use STOP or the remote e-stop. {details}')
                    else:
                        rec.update(state='error', note=f'{what} failed. ' + (
                            'The robot is still held: press Try again, or support it and press Release robot (or STOP). '
                            if self.holding() else 'Press Try again. ') + details)
                return
            with self.lock:
                if cancel.is_set():
                    ctrl.close()                          # STOP arrived as the step finished
                else:
                    s['sides'][side]['state'] = then
                    if then == 'running':
                        self._event(side, 'running')
        self.working = True
        threading.Thread(target=run, daemon=True).start()

    def confirm(self) -> dict:
        """The operator saw the robot in its default pose. On a robot this is when the policy takes control."""
        with self.lock:
            side, rec, ctrl = self._current('check')
            if not ctrl.robot:
                rec['state'] = 'ready'
            else:
                rec['state'] = 'engaging'
                self.cancel = cancel = threading.Event()
                self._event(side, 'engage')
                self._spawn(side, ctrl, lambda: ctrl.engage(cancel), 'ready', cancel, 'engage')
        return self.public()

    def release(self) -> dict:
        """The operator has the robot supported: end the deploy that holds it. The robot sags. Works whichever side is
        shown, and after the evaluation is saved or discarded."""
        with self.lock:
            held = next((c for c in self.controllers if c.holding()), None)
            if not held:
                raise RuntimeError('no deploy is up')
            s = self.s if self.s and self.s['phase'] == 'open' else None
            side = s['current'] if s else None
            rec = s['sides'][side] if side else None
            state = rec['state'] if rec else 'idle'
            if state != 'resetting':
                if state not in ('idle', 'check', 'ready', 'done', 'error'):
                    raise RuntimeError('end the run first' if state == 'frozen' else
                                       'wait for the current step, or press STOP')
                if self.working or self.releasing:
                    raise RuntimeError('wait a moment: the last step is still shutting down')
                self.releasing = True
                if rec and state != 'idle':
                    rec['released_from'] = state
                    rec.update(state='releasing', note='')
                    self._event(side, 'release')
                self.cancel = cancel = threading.Event()
                threading.Thread(target=self._let_go, args=(held, s, rec, state, cancel), daemon=True).start()
        if state == 'resetting':                          # the next one is loading: the kill switch damps both
            self.stop()
        return self.public()

    def _let_go(self, held: Controller, s: dict | None, rec: dict | None, state: str, cancel) -> None:
        try:
            held.release(cancel)
            with self.lock:
                if rec and rec['state'] == 'releasing':
                    rec['state'] = 'done' if state == 'done' else 'idle'
        except Cancelled:
            pass                                          # STOP took over
        except Exception:
            log.warning('rollout: release failed', exc_info=not s)
            if s:
                with open(s['root'] / 'server.log', 'a') as f:
                    f.write(f'release failed\n{traceback.format_exc()}\n')
            with self.lock:
                if rec and rec['state'] == 'releasing':
                    rec.update(state=state, note='Release failed. Use STOP or the remote e-stop.')
        finally:
            self.releasing = False

    def start(self) -> dict:
        with self.lock:
            side, rec, ctrl = self._current('ready')
            self.heartbeat()
            rec.update(state='starting', t_start=time.time(), attempts=rec['attempts'] + 1, clip_s=None, returning=False)
            self.cancel = cancel = threading.Event()
            self._event(side, 'start')
            self._film_start(side, rec)                      # before the controller is told, so nothing is missed
            self._spawn(side, ctrl, lambda: ctrl.start(cancel), 'running', cancel, 'start')
        return self.public()

    def _film_start(self, side: str, rec: dict) -> None:
        """Film this run. A camera that cannot never holds up the run: the page is told instead."""
        rec.update(video=None, note='')
        if not self.camera:
            return
        try:
            self.film = self.camera.record(self.s['root'] / f'{side.lower()}.mp4')
        except (OSError, RuntimeError) as e:
            rec['note'] = f'NOT RECORDING this run: {e}'
            self._event(side, 'not recording')

    def _film_drop(self) -> None:
        """The run never began: there is nothing to keep."""
        film, self.film = self.film, None
        if film:
            def drop():
                self.camera.finish(film)
                film.out.unlink(missing_ok=True)
            threading.Thread(target=drop, daemon=True).start()

    def _command(self, states, method, new_state, action) -> dict:
        side, rec, ctrl = self._current(*states)
        try:
            getattr(ctrl, method)()
        except Exception:
            self._private(f'{side}: {method} failed\n{traceback.format_exc()}')
            raise RuntimeError(f'{method} failed; press STOP if the robot is not doing what you expect') from None
        rec['state'] = new_state
        self._event(side, action)
        return self.public()

    def freeze(self, action: str = 'freeze') -> dict:
        with self.lock:
            return self._command(('running',), 'freeze', 'frozen', action)

    def resume(self) -> dict:
        with self.lock:
            self.heartbeat()
            return self._command(('frozen',), 'resume', 'running', 'resume')

    def end(self) -> dict:
        with self.lock:
            return self._command(('frozen',), 'end', 'ending', 'end')

    def stop(self) -> dict:
        """E-stop. Valid in every state, never waits for another operation."""
        self.cancel.set()                                  # before the lock: reset/start must give up first
        with self.lock:
            self.cancel.set()
            targets = [c for c in self.controllers if c.active]
            s = self.s
            side = s['current'] if s else None
            was = None
            if side and s['phase'] == 'open':
                rec = s['sides'][side]
                before = ('resetting', 'check', 'engaging', 'ready', 'starting', *(('error',) if targets else ()))
                if rec['state'] == 'releasing':
                    was = 'releasing'
                    self._event(side, 'stop')
                    rec['state'] = 'done' if rec['released_from'] == 'done' else 'idle'
                elif rec['state'] == 'done' and targets and self.robot:
                    self._event(side, 'stop')
                elif rec['state'] in (*RUNNING, *before):
                    was = rec['state']
                    self._event(side, 'stop')
                    if was in RUNNING:
                        rec.update(state='done', outcome='stopped', video='pending', note='', t_stop=time.time())
                    else:
                        rec.update(state='idle', t_start=None, note='Stopped before the run began. Reset the robot to try again.')
        ok = True
        for c in targets:
            try:
                ok = c.stop() and ok
            except Exception:
                self._private(f'stop failed\n{traceback.format_exc()}')
                ok = False
        if targets:
            self.stop_failed = not ok
        if was in RUNNING:
            self._save_video(side)
        elif was == 'starting':
            self._film_drop()
        return {**self.public(), 'stopped': len(targets), 'confirmed': ok}

    def _save_video(self, side: str) -> None:
        s = self.s
        ctrl, rec = s['map'][side], s['sides'][side]

        film, self.film = self.film, None                 # taken now: a later run must not be mistaken for this one

        def run():
            path = s['root'] / f'{side.lower()}.mp4'
            problem = ''
            try:
                if film:
                    problem = self.camera.finish(film, FILM_AFTER_S)
                    ok = path.exists()
                else:
                    path.unlink(missing_ok=True)
                    ok = ctrl.video(path)
                    if self.camera and not ok:
                        problem = 'No video was recorded for this run.'
            except Exception:
                self._private(f'{side}: video failed\n{traceback.format_exc()}')
                ok = False
            upright = standing(path.with_suffix('.npy'))
            with self.lock:
                rec['standing'] = upright
                rec['video'] = 'ready' if ok and path.exists() else 'failed'
                if problem:
                    rec['note'] = problem
                self._persist()
        threading.Thread(target=run, daemon=True).start()

    # ---------------------------------------------------------------- watching
    def _monitor(self) -> None:
        frozen_since = 0.0
        while not self.quit.wait(0.1):
            try:
                for c in self.controllers:
                    if c.active:
                        c.keepalive()
                frozen_since = self._tick(frozen_since)
            except Exception:
                log.exception('rollout monitor')

    def _tick(self, frozen_since: float) -> float:
        with self.lock:
            s = self.s
            if not s or s['phase'] != 'open' or not s['current']:
                return 0.0
            side = s['current']
            rec, ctrl = s['sides'][side], s['map'][side]
            if self.robot and rec['state'] in ('check', 'ready') and not ctrl.up():
                rec.update(state='error', note='The deploy stopped (kill switch, lost robot state or a crash). ' + (
                    'The robot is still held by the previous one.' if self.holding() else 'The robot is not being held.'))
                self._event(side, 'deploy stopped')
            if rec['state'] == 'done' and rec['autoload'] and rec['video'] != 'pending' and not self.working:
                rec['autoload'] = False
                self._load_next(side)
            if rec['state'] not in RUNNING:
                return 0.0
            # Browser gone: freeze (keep balancing) rather than collapse the robot.
            if rec['state'] == 'running' and time.monotonic() - self.beat > self.heartbeat_s:
                self.freeze('freeze (browser lost)')
                rec['note'] = 'Frozen automatically: the page stopped answering.'
                return 0.0
            state = rec['state']
        status = ctrl.status()                             # outside the lock: STOP must not wait for it
        pos = ctrl.position()
        with self.lock:
            if rec['state'] != state:
                return 0.0
            if pos is not None:
                rec['clip_s'], rec['returning'] = pos
            if status == 'done':
                rec.update(state='done', outcome='ended' if state == 'ending' else 'completed', video='pending', t_stop=time.time(),
                           autoload=bool(self.robot))
                self._event(side, 'finished')
                self._save_video(side)
                return 0.0
            if status == 'frozen' and state == 'running':  # the controller's own dead-man switch
                frozen_since = frozen_since or time.monotonic()
                if time.monotonic() - frozen_since > 2.0:
                    rec['state'] = 'frozen'
                    self._event(side, 'freeze (automatic)')
                return frozen_since
            # The station never sends STOP by itself: a failing run is left to fail until the operator ends it.
            if status == 'dead':                           # nothing is commanding the robot any more
                rec.update(state='done', outcome='failed', video='pending', t_stop=time.time())
                self._event(side, 'controller exited')
                self._save_video(side)
            elif status == 'stalled' and rec['note'] != STALLED:
                rec['note'] = STALLED
                self._event(side, 'take stopped being sent')
        return 0.0

    # ---------------------------------------------------------------- result
    def score(self, body: dict) -> dict:
        with self.lock:
            s = self._open()
            if not self.public()['session']['scorable']:
                raise RuntimeError('run both sides first (and wait for the videos)')
            scores = checked_scores(body)
            sides = scores['sides']
            for x in SIDES:
                sides[x].update({k: s['sides'][x][k] for k in ('outcome', 'attempts')}, video=f'{x.lower()}.mp4'
                                if s['sides'][x]['video'] == 'ready' else None, controller=s['map'][x].key,
                                controller_name=s['map'][x].name, checkpoint=s['checkpoints'][x])
                if self.robot:
                    sides[x]['run_dir'] = s['sides'][x].get('run_dir')
            result = {'rollout_id': s['id'], 'take': s['take'], 'input': s['input'], 'operator': s['operator'],
                      'saved_at': time.time(), 'institution': self.institution, 'scene': self.scene,
                      'mock': self.mock, 'dry_run': s['dry_run'], 'simulator_only': self.robot != 'real', 'robot': self.robot, 'versions': self.store.versions,
                      'sides': sides, 'factors': scores['factors'], 'preference': scores['preference'],
                      'reason': scores['reason'], 'interventions': s['interventions']}
            result['requested'] = s.get('requested')       # the copy of the motion in this folder
            if self.router:
                result.update(assigned_by=s['assigned_by'], router_group=self._router_group(s['input']))
            empty = missing(result) if holds_back(result) else []
            if empty:
                # An empty text box: the evaluation waits in <data>/unfinished/ (unfinished.py) and is not counted.
                # The scores are kept at once in result.pending.json, and move with the folder once it is released.
                result['unfinished'] = {'missing': empty, 'at_save': empty}
                s['unfinished'] = empty
                _write_json(s['root'] / 'result.pending.json', result)
            else:
                _write_json(s['root'] / 'result.json', result)
            s['phase'] = 'saved'
            self._persist()
        self._close_all(lambda: self._shelve(s['id']) if empty else None)
        if self.router and not empty:
            self.router.kick()
        return self.public()

    def _shelve(self, rid: str) -> None:
        """Move a saved evaluation that is missing some text into <data>/unfinished/, after the controllers are released.

        server.log stays where it is: a controller that holds the robot keeps writing to that path, also when the next
        evaluation or the release comes, and must not find it gone. A folder with only a log in it is not an evaluation
        to anything that reads rollouts/ (they look for result.json)."""
        with self.lock:
            s = self.s
            if not s or s['id'] != rid:
                return
            root, dest = s['root'], self.store.root / UNFINISHED / rid
            try:
                dest.mkdir(parents=True)
                for p in [q for q in root.iterdir() if q.name != 'server.log']:
                    os.rename(p, dest / p.name)
                os.replace(dest / 'result.pending.json', dest / 'result.json')
            except OSError:
                log.exception('could not move evaluation %s to %s; its scores are in %s', rid, dest,
                              root / 'result.pending.json')

    def discard(self) -> dict:
        """Drop the open evaluation without revealing anything."""
        with self.lock:
            s = self._open()
            if any(r['state'] in MOVING for r in s['sides'].values()):
                raise RuntimeError('a run is in progress; End run or STOP first')
            s['phase'] = 'discarded'
            self._persist()
        self._close_all()
        if self.router:
            self.router.abort(s['id'])
        return self.public()

    def video_path(self, side: str) -> Path:
        with self.lock:
            if not self.s or side not in SIDES or self.s['sides'][side]['video'] != 'ready':
                raise KeyError('no video')
            return self.s['root'] / f'{side.lower()}.mp4'

    def _release(self) -> None:
        for c in self.controllers:
            for fn in (c.close, c.session_end):
                try:
                    fn()
                except Exception:
                    log.exception('rollout close')

    def _close_all(self, then=None) -> None:
        def run():
            self._release()
            if then:
                then()
        self.closing = threading.Thread(target=run, daemon=True)
        self.closing.start()

    def shutdown(self) -> None:
        """Station is closing: shut down what we started. A deploy that holds a robot is left running."""
        if self.holding():
            log.warning('A DEPLOY IS STILL HOLDING THE ROBOT. Support the robot, then: bash scripts/g1_kill.sh in '
                        'sonic-workspace (or the remote e-stop)')
        self.cancel.set()
        self.quit.set()
        self.thread.join(5)
        if self.router:
            self.router.close()
        self._release()
        for c in self.controllers:
            try:
                c.station_closing()
            except Exception:
                log.exception('rollout close')
        if self.camera:
            self.camera.close()
