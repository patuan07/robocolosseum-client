"""Rollout tab: blind A/B state machine with mock controllers (no robot, no simulator)."""
import json
import threading
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from colosseum_client.g1_capture import media
from colosseum_client.g1_capture.checkpoints import fingerprint
from colosseum_client.g1_capture.controllers import real_controllers
from colosseum_client.g1_capture.robot import robot_controllers
from colosseum_client.g1_capture.controllers import Cancelled, MockController, SonicController, pause
from colosseum_client.g1_capture.media import GemxQueue
from colosseum_client.g1_capture.pico import PicoSession, Voice
from colosseum_client.g1_capture.rollout import Rollout, standing
from colosseum_client.g1_capture.server import create_app
from colosseum_client.g1_capture.store import Store

TAKE = {'capture_id': '20260101-000000-upload-abcd', 'take_id': 't001', 'label': 'wave', 'seconds': 2.0, 'why': '', 'difficulty': 4, 'difficulty_scale': 10}


class Fake(MockController):
    """Mock with a recognisable name, switches to make steps slow or fail, and no ffmpeg."""

    def __init__(self, n, **kw):
        super().__init__(n, **{'duration_s': 30.0, 'reset_s': 0.0, **kw})
        self.key, self.name = f'secret-key-{n}', f'SecretController{n}'
        self.stops, self.fail, self.slow_start, self.forced = 0, '', False, None

    def available(self):
        return None

    def _maybe_fail(self, what):
        if self.fail == what:
            raise RuntimeError(f'{self.name} exploded in {what}')

    def reset(self, cancel):
        self._maybe_fail('reset')
        super().reset(cancel)

    def start(self, cancel):
        if self.slow_start:
            pause(cancel, 30)
        self._maybe_fail('start')
        super().start(cancel)

    def freeze(self):
        self._maybe_fail('freeze')
        super().freeze()

    def end(self):
        super().end()
        self.done_s = self.duration_s - 0.1

    def stop(self):
        self.stops += 1
        return super().stop()

    def status(self):
        return self.forced or super().status()

    def video(self, out):
        self._maybe_fail('video')
        out.write_bytes(b'mp4')
        return True


def wait_for(fn, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError('timed out')


def make(tmp_path, monkeypatch, controllers=None, heartbeat_s=60.0):
    monkeypatch.setattr(Rollout, 'takes', lambda self, *a: [dict(TAKE)])
    store = Store(tmp_path / 'data', campaign='test', versions={})
    store.take_dir = lambda cid, tid: tmp_path                # no real capture behind TAKE
    return Rollout(store, controllers if controllers is not None else [Fake(1), Fake(2)], heartbeat_s=heartbeat_s)


@pytest.fixture
def ro(tmp_path, monkeypatch):
    r = make(tmp_path, monkeypatch)
    r.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
    yield r
    r.shutdown()


def side(r, x='A'):
    return r.public()['session']['sides'][x]


def reaches(r, state, x='A'):
    wait_for(lambda: side(r, x)['state'] == state and not r.working)


def go(r, state, x='A'):
    """Drive side x into `state`."""
    ctrl = r.s['map'][x]
    ctrl.reset_s, ctrl.slow_start = (30.0 if state == 'resetting' else 0.0), state == 'starting'
    r.reset(x)
    if state == 'resetting':
        return
    reaches(r, 'check', x)
    if state == 'check':
        return
    r.confirm()
    if state == 'ready':
        return
    r.start()
    if state == 'starting':
        return
    reaches(r, 'running', x)
    if state == 'running':
        return
    r.freeze()
    if state == 'frozen':
        return
    ctrl.end = lambda: None                               # stay in 'ending'
    r.end()


ACTIVE = ('resetting', 'check', 'ready', 'starting', 'running', 'frozen', 'ending')


@pytest.mark.parametrize('state', ACTIVE)
def test_stop_from_every_active_state(ro, state):
    go(ro, state)
    ctrl = ro.s['map']['A']
    assert ro.public()['active'] and (state == 'resetting' or side(ro)['state'] == state)
    out = ro.stop()
    assert out['stopped'] >= 1 and out['confirmed'] and ctrl.stops >= 1
    assert not out['active'] and not out['stop_failed']
    if state in ('running', 'frozen', 'ending'):
        wait_for(lambda: side(ro)['video'] == 'ready')
        assert (side(ro)['state'], side(ro)['outcome']) == ('done', 'stopped')
    else:
        wait_for(lambda: not ro.working)
        time.sleep(0.15)
        assert side(ro)['state'] == 'idle' and side(ro)['outcome'] is None
    assert [i['action'] for i in ro.public()['session']['interventions']].count('stop') == 1
    ro.stop()                                             # pressing again is harmless
    ctrl.reset_s, ctrl.slow_start = 0.0, False
    ro.reset('A')
    reaches(ro, 'check')


def test_stop_while_nothing_is_active_or_open(tmp_path, monkeypatch):
    r = make(tmp_path, monkeypatch)
    assert r.stop()['stopped'] == 0
    r.new(TAKE['capture_id'], TAKE['take_id'], 't')
    assert r.stop()['stopped'] == 0 and side(r)['state'] == 'idle'
    r.shutdown()


def test_stop_does_not_wait_for_a_slow_reset_and_blocks_an_early_new_one(ro):
    ctrl = ro.s['map']['A']
    release = threading.Event()

    def stubborn(cancel):                                 # takes a while to notice STOP
        ctrl.active = True
        release.wait(10)
        raise Cancelled()
    ctrl.reset = stubborn
    ro.reset('A')
    t = time.time()
    ro.stop()
    assert time.time() - t < 1 and side(ro)['state'] == 'idle'
    with pytest.raises(RuntimeError, match='still shutting down'):
        ro.reset('A')
    release.set()
    wait_for(lambda: not ro.working)


def test_unconfirmed_stop_is_reported(ro):
    go(ro, 'running')
    ro.s['map']['A'].stop = lambda: False
    out = ro.stop()
    assert not out['confirmed'] and out['stop_failed'] and out['active']


@pytest.mark.parametrize('state,bad', [
    (None, ('confirm', 'start', 'freeze', 'resume', 'end')),
    ('resetting', ('confirm', 'start', 'freeze', 'resume', 'end', 'discard')),
    ('check', ('start', 'freeze', 'resume', 'end')),
    ('ready', ('confirm', 'freeze', 'resume', 'end')),
    ('starting', ('confirm', 'start', 'freeze', 'resume', 'end', 'discard')),
    ('running', ('confirm', 'start', 'resume', 'end', 'discard')),
    ('frozen', ('confirm', 'start', 'freeze', 'discard')),
    ('ending', ('confirm', 'start', 'freeze', 'resume', 'end', 'discard'))])
def test_invalid_transitions(ro, state, bad):
    if state:
        go(ro, state)
    before = side(ro)['state']
    for name in bad:
        with pytest.raises(RuntimeError):
            getattr(ro, name)()
    if state in ('resetting', 'starting', 'running', 'frozen', 'ending'):
        for x in 'AB':
            with pytest.raises(RuntimeError):
                ro.reset(x)
    with pytest.raises(RuntimeError):
        ro.score({})
    with pytest.raises(RuntimeError):
        ro.new(TAKE['capture_id'], TAKE['take_id'], 't')
    assert side(ro)['state'] == before


def test_bad_side_and_take(ro):
    with pytest.raises(ValueError):
        ro.reset('C')
    with pytest.raises(ValueError):
        ro.new('nope', 't001', 't')


def test_freeze_resume_end_and_interventions(ro):
    go(ro, 'frozen')
    ro.resume()
    assert side(ro)['state'] == 'running'
    ro.freeze()
    ro.end()
    reaches(ro, 'done')
    wait_for(lambda: side(ro)['video'] == 'ready')
    assert side(ro)['outcome'] == 'ended' and side(ro)['attempts'] == 1
    log = ro.public()['session']['interventions']
    assert [i['action'] for i in log] == ['reset', 'start', 'running', 'freeze', 'resume', 'freeze', 'end', 'finished']
    assert all(i['wall'] > 0 for i in log) and log[3]['t_run'] >= 0


def test_browser_lost_freezes_and_never_stops(tmp_path, monkeypatch):
    r = make(tmp_path, monkeypatch, heartbeat_s=0.4)
    r.new(TAKE['capture_id'], TAKE['take_id'], 't')
    go(r, 'running')
    wait_for(lambda: side(r)['state'] == 'frozen')
    ctrl = r.s['map']['A']
    assert ctrl.stops == 0 and ctrl.active and ctrl.state == 'frozen'
    assert r.public()['session']['interventions'][-1]['action'] == 'freeze (browser lost)'
    r.shutdown()


@pytest.mark.parametrize('status,outcome', [('done', 'completed'), ('dead', 'failed')])
def test_run_ends_by_itself(ro, status, outcome):
    go(ro, 'running')
    ctrl = ro.s['map']['A']
    ctrl.forced = status
    wait_for(lambda: side(ro)['video'] == 'ready')
    assert side(ro)['outcome'] == outcome and ctrl.stops == 0                    # only the operator sends STOP


def test_stalled_run_is_left_to_the_operator(ro):
    go(ro, 'running')
    ctrl = ro.s['map']['A']
    ctrl.forced = 'stalled'
    wait_for(lambda: 'STOP' in side(ro)['note'])
    time.sleep(0.3)
    assert side(ro)['state'] == 'running' and ctrl.stops == 0
    assert [i['action'] for i in ro.public()['session']['interventions']].count('take stopped being sent') == 1
    ro.stop()
    assert ctrl.stops == 1 and side(ro)['outcome'] == 'stopped'


def run_side(r, x):
    go(r, 'running', x)
    r.s['map'][x].forced = 'done'
    wait_for(lambda: side(r, x)['video'] == 'ready')
    r.s['map'][x].forced = None


SCORE = {'sides': {'A': {'success': True, 'fell': False, 'follow': 80, 'observations': 'ok'},
                   'B': {'success': False, 'fell': True, 'follow': 10}},
         'factors': {'speed': 'A2', 'smoothness': 'tie', 'safety': 'none', 'precision': 'B1'}, 'preference': 'A', 'reason': 'why'}


def test_blinding_until_saved(ro, tmp_path):
    names = [c.name for c in ro.controllers] + [c.key for c in ro.controllers]

    def hidden(doc):
        text = json.dumps(doc, default=str)
        return not any(n in text for n in names) and not (doc.get('session') or {}).get('reveal')

    assert hidden(ro.public()) and not ro.public()['session']['dry_run']
    for x in 'AB':                                        # errors of an adapter must not leak either
        ro.s['map'][x].fail = 'reset'
        ro.reset(x)
        reaches(ro, 'error', x)
        assert hidden(ro.public())
        ro.s['map'][x].fail = ''
    go(ro, 'running')
    ro.s['map']['A'].fail = 'freeze'
    with pytest.raises(RuntimeError) as e:
        ro.freeze()
    assert not any(n in str(e.value) for n in names) and hidden(ro.public())
    ro.s['map']['A'].fail = ''
    assert hidden(ro.stop())
    wait_for(lambda: side(ro)['video'] == 'ready')
    run_side(ro, 'B')
    assert ro.public()['session']['scorable'] and hidden(ro.public())
    root = ro.s['root']
    assert 'secret-key' in (root / 'session.json').read_text() and 'exploded' in (root / 'server.log').read_text()
    mapping = {x: c.name for x, c in ro.s['map'].items()}
    out = ro.score(SCORE)
    assert out['session']['reveal'] == mapping and set(mapping.values()) == {'SecretController1', 'SecretController2'}
    doc = json.loads((root / 'result.json').read_text())
    assert doc['preference'] == 'A' and doc['sides']['B']['fell'] and doc['sides']['A']['controller_name'] == mapping['A']
    assert doc['sides']['A']['outcome'] == 'stopped' and any(i['action'] == 'stop' for i in doc['interventions'])
    assert doc['simulator_only'] and not doc['dry_run']
    assert [doc['sides'][x]['success'] for x in 'AB'] == [True, False] and doc['take']['difficulty'] == 4


def test_an_evaluation_left_open_when_the_station_stopped_can_be_scored(ro, tmp_path, monkeypatch):
    run_side(ro, 'A')
    run_side(ro, 'B')
    rid, mapping = ro.s['id'], {x: c.key for x, c in ro.s['map'].items()}
    ro.shutdown()
    again = make(tmp_path, monkeypatch)                   # the station is started again on the same data
    assert not again.public()['session']
    again.recover(rid)
    assert again.public()['session']['scorable'] and not again.public()['session']['reveal']
    assert {x: c.key for x, c in again.s['map'].items()} == mapping
    assert again.score(SCORE)['session']['phase'] == 'saved'
    assert json.loads((again.s['root'] / 'result.json').read_text())['preference'] == 'A'
    with pytest.raises(RuntimeError, match='not an unsaved'):
        again.recover(rid)
    again.shutdown()


def test_an_evaluation_whose_runs_are_not_over_is_not_recovered(ro, tmp_path, monkeypatch):
    run_side(ro, 'A')
    rid = ro.s['id']
    ro.shutdown()
    again = make(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match='side B'):
        again.recover(rid)
    again.shutdown()


def test_an_unrated_motion_cannot_be_evaluated(tmp_path, monkeypatch):
    r = make(tmp_path, monkeypatch)
    monkeypatch.setattr(Rollout, 'takes', lambda self, *a: [{**TAKE, 'difficulty': None}])
    with pytest.raises(ValueError, match='difficulty'):
        r.new(TAKE['capture_id'], TAKE['take_id'], 't')
    assert not r.public()['session']
    r.shutdown()


def test_policy_files_instruction_and_place_are_saved_with_the_result(tmp_path, monkeypatch):
    class Weighed(Fake):
        def files(self):
            return [tmp_path / f'{self.key}.onnx', tmp_path / 'absent']

    r = make(tmp_path, monkeypatch, controllers=[Weighed(1), Weighed(2)])
    r.institution, r.scene = 'Lab', 'open floor'
    monkeypatch.setattr(Rollout, 'takes', lambda self, *a: [{**TAKE, 'instruction': 'Wave.'}])

    def evaluate():
        r.new(TAKE['capture_id'], TAKE['take_id'], 't')
        for x in 'AB':
            run_side(r, x)
        assert 'onnx' not in json.dumps(r.public(), default=str)          # would name the policy
        root = r.s['root']
        r.score(SCORE)
        doc = json.loads((root / 'result.json').read_text())
        return doc, {s['controller']: s['checkpoint'] for s in doc['sides'].values()}

    for c in r.controllers:
        (tmp_path / f'{c.key}.onnx').write_bytes(b'old')
    doc, before = evaluate()
    assert (doc['institution'], doc['scene'], doc['take']['instruction']) == ('Lab', 'open floor', 'Wave.')
    first, second = sorted(before)
    assert sorted(v is None for v in before[first]['files'].values()) == [False, True]
    (tmp_path / f'{first}.onnx').write_bytes(b'swapped')
    _, after = evaluate()
    assert after[first]['sha256'] != before[first]['sha256'] and after[second] == before[second]
    r.shutdown()


def test_each_policy_names_its_files(tmp_path):
    root = tmp_path / 'sonic-workspace'
    tracking = tmp_path / 'vidbench/downloads/trackers_20261207/heft/sim2real/config/g1/tracking.yaml'
    tracking.parent.mkdir(parents=True)
    tracking.write_text('policy_path: "ckpts/m/policy.onnx"\n')
    for c in [*robot_controllers(sim=True), *real_controllers()]:
        names = [p.name for p in c.files()]
        assert any(n.endswith(('.onnx', '.yaml')) for n in names), c.key
        assert c.key != 'heft' or 'policy.onnx' in names
    assert fingerprint(Fake(1), root) is None


def test_assignment_is_random(tmp_path, monkeypatch):
    r = make(tmp_path, monkeypatch)
    seen = set()
    for _ in range(40):
        r.new(TAKE['capture_id'], TAKE['take_id'], 't')
        seen.add(r.s['map']['A'].key)
        r.discard()
        assert r.public()['session']['reveal'] is None
    assert len(seen) == 2
    r.shutdown()


@pytest.mark.parametrize('path,value', [
    (('sides', 'A', 'success'), None), (('sides', 'B', 'success'), 1), (('sides', 'A', 'fell'), None), (('sides', 'A', 'follow'), 101), (('sides', 'B', 'follow'), 5.5), (('sides', 'B', 'follow'), True),
    (('factors', 'speed'), 'none'), (('factors', 'precision'), None), (('preference',), 'C')])
def test_score_validation(ro, path, value):
    for x in 'AB':
        run_side(ro, x)
    body = json.loads(json.dumps(SCORE))
    d = body
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = value
    with pytest.raises(ValueError):
        ro.score(body)
    assert ro.public()['session']['phase'] == 'open' and ro.public()['session']['reveal'] is None


def test_one_controller_is_a_dry_run(tmp_path, monkeypatch):
    r = make(tmp_path, monkeypatch, controllers=[Fake(1)])
    assert r.setup()['dry_run'] and r.new(TAKE['capture_id'], TAKE['take_id'], 't')['session']['dry_run']
    assert r.s['map']['A'] is r.s['map']['B']
    r.shutdown()


def test_no_available_controller(tmp_path, monkeypatch):
    c = Fake(1)
    c.available = lambda: 'busy'
    r = make(tmp_path, monkeypatch, controllers=[c])
    assert r.setup()['available'] == 0 and r.setup()['problems'] == ['busy']
    with pytest.raises(RuntimeError, match='no controller'):
        r.new(TAKE['capture_id'], TAKE['take_id'], 't')
    r.shutdown()


def test_sonic_refuses_a_deploy_that_is_not_loopback(tmp_path, monkeypatch):
    c = SonicController(tmp_path)
    monkeypatch.setattr(c, '_ours', lambda: True)
    for cmd, why in [([], 'exactly one'), (['g1_deploy_onnx_ref enp3s0 x --input-type zmq_manager '], 'NOT on loopback'),
                     (['g1_deploy_onnx_ref lo x --input-type zmq '], 'take streaming')]:
        monkeypatch.setattr(c, 'deploys', lambda cmd=cmd: cmd)
        with pytest.raises(RuntimeError, match=why):
            c.check_loopback()
    monkeypatch.setattr(c, 'deploys', lambda: ['g1_deploy_onnx_ref lo x --input-type zmq_manager '])
    c.check_loopback()
    monkeypatch.setattr(c, '_ours', lambda: False)
    with pytest.raises(RuntimeError, match='not the one'):
        c.check_loopback()


def test_sonic_never_touches_a_session_it_did_not_start(tmp_path, monkeypatch):
    c = SonicController(tmp_path)
    sent = []
    monkeypatch.setattr(c, '_session', lambda: 'teleop 123 $0')
    monkeypatch.setattr(c, '_tmux', lambda *a: sent.append(a))
    c._key('deploy', 'o')
    c.close()
    assert not sent


def test_routes_and_websocket_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(media, 'gpu_free_mb', lambda: None)
    r = make(tmp_path, monkeypatch)
    pico = PicoSession(r.store, voice=Voice(enabled=False))
    app = create_app(r.store, pico, GemxQueue(r.store, 'true', min_free_mb=0), tmp_path, tmp_path, rollout=r)
    with TestClient(app, base_url='http://127.0.0.1:8780') as client:
        assert client.get('/api/rollout').json()['session'] is None
        assert client.post('/api/rollout/start').status_code == 409
        assert client.post('/api/rollout/stop').json()['stopped'] == 0
        j = client.post('/api/rollout/new', json={'capture_id': TAKE['capture_id'], 'take_id': 't001'}).json()
        assert 'SecretController' not in json.dumps(j) and 'secret-key' not in json.dumps(j)
        assert client.get('/api/rollout/video/A').status_code == 404
        assert client.get('/api/rollout/video/session.json').status_code == 404
        assert client.post('/api/rollout/reset', json={'side': 'A'}).status_code == 200
        reaches(r, 'check')
        client.post('/api/rollout/confirm')
        client.post('/api/rollout/start')
        reaches(r, 'running')
        with client.websocket_connect('ws://127.0.0.1:8780/ws/rollout') as ws:
            assert ws.receive_json()['active']
            ws.send_json({'type': 'stop'})
            wait_for(lambda: side(r)['outcome'] == 'stopped')
        wait_for(lambda: side(r)['video'] == 'ready')
        assert client.get('/api/rollout/video/A').content == b'mp4'


def test_other_web_pages_are_refused(tmp_path, monkeypatch):
    r = make(tmp_path, monkeypatch)
    app = create_app(r.store, PicoSession(r.store, voice=Voice(enabled=False)),
                     GemxQueue(r.store, 'true', min_free_mb=0), tmp_path, tmp_path, rollout=r)
    own, other = 'http://127.0.0.1:8780', 'https://example.com'
    with TestClient(app, base_url=own) as client:
        assert client.post('/api/rollout/stop').status_code == 200                       # curl: no Origin
        assert client.post('/api/rollout/stop', headers={'origin': own}).status_code == 200
        tunnel = {'host': 'localhost:9000', 'origin': 'http://localhost:9000'}           # ssh -L 9000:...
        assert client.post('/api/rollout/stop', headers=tunnel).status_code == 200
        for origin in (other, 'null', 'http://localhost:3000'):
            assert client.post('/api/rollout/start', headers={'origin': origin}).status_code == 403, origin
        assert client.get('/api/rollout', headers={'host': 'example.com:8780'}).status_code == 403   # DNS rebinding
        for path in ('ws://127.0.0.1:8780/ws/rollout', 'ws://127.0.0.1:8780/ws/pico'):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(path, headers={'origin': other}) as ws:
                    ws.receive_json()
        with client.websocket_connect('ws://127.0.0.1:8780/ws/rollout', headers={'origin': own}) as ws:
            assert ws.receive_json()
    r.shutdown()


def test_standing_reads_the_last_frame_of_the_recording(tmp_path):
    path = tmp_path / 'run.npy'
    assert standing(path) is None
    for z, quat, want in [(0.78, (1, 0, 0, 0), True), (0.2, (1, 0, 0, 0), False), (0.78, (0.707, 0.707, 0, 0), False)]:
        np.save(path, np.array([[0.0, 0, 0, z, *quat]]))
        assert standing(path) is want


def test_setup_suggests_the_least_evaluated_take(tmp_path, monkeypatch):
    ro = make(tmp_path, monkeypatch)
    other = dict(TAKE, take_id='t002')
    monkeypatch.setattr(Rollout, 'takes', lambda self, *a: [dict(TAKE), dict(other)])
    assert ro.setup()['suggested'] == [TAKE['capture_id'], 't001']
    done = ro.store.root / 'rollouts' / 'one'
    done.mkdir(parents=True)
    (done / 'result.json').write_text(json.dumps({'take': TAKE, 'mock': ro.mock}))
    setup = ro.setup()
    assert setup['suggested'] == [TAKE['capture_id'], 't002']
    assert [t['evaluations'] for t in setup['takes']] == [1, 0]


def test_an_evaluation_not_yet_moved_to_unfinished_already_counts(tmp_path, monkeypatch):
    """Submit and load next asks for the next take at once; the save with an empty box moves the folder a moment later."""
    ro = make(tmp_path, monkeypatch)
    other = dict(TAKE, take_id='t002')
    monkeypatch.setattr(Rollout, 'takes', lambda self, *a: [dict(TAKE), dict(other)])
    waiting = ro.store.root / 'rollouts' / 'one'
    waiting.mkdir(parents=True)
    (waiting / 'result.pending.json').write_text(json.dumps({'take': TAKE, 'mock': ro.mock}))
    setup = ro.setup()
    assert setup['suggested'] == [TAKE['capture_id'], 't002'] and [t['evaluations'] for t in setup['takes']] == [1, 0]


def test_phase_comes_from_the_position_in_the_clip_not_the_clock(tmp_path):
    ro = Rollout(Store(tmp_path, versions={}), [])
    ro.s = {'lead_s': 4.5, 'take': {'seconds': 4.6}}
    at = lambda clip_s, returning=False: ro._progress({'clip_s': clip_s, 'returning': returning})
    assert at(None)['phase'] is None
    assert at(1.5) == {'phase': 'approach', 'motion_s': 0.0, 'starts_in_s': 3.0}
    assert at(6.5) == {'phase': 'motion', 'motion_s': 2.0, 'starts_in_s': 0.0}
    assert at(9.1) == {'phase': 'motion', 'motion_s': 4.6, 'starts_in_s': 0.0}
    assert at(6.5, True) == {'phase': 'return', 'motion_s': 2.0, 'starts_in_s': 0.0}
    ro.quit.set()


def test_the_take_list_shows_the_label_as_it_is_now(tmp_path):
    ro = Rollout(Store(tmp_path, versions={}), [Fake(1), Fake(2)])
    old = {'take_id': 't001', 'in_s': 0.0, 'out_s': 2.0, 'label': 'wave'}
    (tmp_path / 'approved.json').write_text(json.dumps({'takes': [old]}))
    ro.store.list = lambda: [{'capture_id': 'c', 'kind': 'pico', 'approved_takes': ['t001']}]
    ro.store.path = lambda cid: tmp_path
    ro.store.takes = lambda cid: [dict(old, label='two punches')]       # renamed after approval
    assert [t['label'] for t in ro.takes()] == ['two punches']
    ro.quit.set()


def test_old_results_are_imported_into_a_router_once(tmp_path):
    from fastapi.testclient import TestClient as Client
    from colosseum_client.g1_capture.import_results import import_results
    from colosseum_client.g1_capture.router import create_router
    rollouts = tmp_path / 'rollouts'
    for rid, extra in (('r1', {}), ('r2', {'assigned_by': 'router'}), ('r3', {'dry_run': True})):
        (rollouts / rid).mkdir(parents=True)
        (rollouts / rid / 'result.json').write_text(json.dumps({
            'rollout_id': rid, 'input': 'clip', 'robot': 'real', 'mock': False, 'take': {'capture_id': 'c', 'take_id': 't'},
            'sides': {'A': {'controller': 'x'}, 'B': {'controller': 'y'}}, **extra}))
    router = Client(create_router(tmp_path / 'router'))
    assert import_results(rollouts, router, 'pilot-1') == {'sent': 1, 'already': 0, 'skipped': 2, 'refused': 0}
    assert import_results(rollouts, router, 'pilot-1') == {'sent': 0, 'already': 1, 'skipped': 2, 'refused': 0}
    pair = router.post('/g1/eval/next', json={'rollout_id': 'new', 'campaign': 'pilot-1', 'mode': 'real', 'input': 'clip',
                                              'take': {'capture_id': 'c', 'take_id': 't'}, 'controllers': ['x', 'y', 'z']}).json()
    assert 'z' in pair.values()                           # x and y already have an evaluation, z has none
