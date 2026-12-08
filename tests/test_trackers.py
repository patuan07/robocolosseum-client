"""The tracker controllers against a stand-in host process (same protocol, no models, no MuJoCo)."""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from colosseum_client.g1_capture import trackers
from colosseum_client.g1_capture.rollout import Rollout
from colosseum_client.g1_capture.store import Store

from test_rollout import SCORE, TAKE, Fake, go, side, wait_for

STAND_IN = '''
import json, sys, time
mode = sys.argv[0].rsplit('_', 1)[1].split('.')[0]
print('not part of the protocol', file=sys.stderr)
print(json.dumps({'ready': True, 'available': [], 'errors': {'heft': 'boom'} if mode == 'broken' else {}, 'load_s': 0.1}), flush=True)
key, state = None, 'idle'
for line in sys.stdin:
    m = json.loads(line)
    cmd = m['cmd']
    if mode == 'mute' and cmd == 'stop':
        continue
    if cmd == 'reset':
        key, state = m['key'], 'ready'
    elif cmd == 'unload':
        key, state = (None, 'idle') if m.get('key') in (None, key) else (key, state)
    elif cmd != 'status' and cmd != 'save':
        state = {'start': 'running', 'freeze': 'frozen', 'resume': 'running', 'end': 'done', 'stop': 'stopped'}[cmd]
    if cmd == 'save':
        open(m['path'], 'w').write('rows')
    print(json.dumps({'id': m['id'], 'ok': True, 'key': key, 'state': state, 'seconds': 1.0, 'timing': {}}), flush=True)
'''


def stand_in(tmp_path, mode='plain'):
    script = tmp_path / f'host_{mode}.py'
    script.write_text(STAND_IN)
    return trackers.TrackerHost(python=Path(sys.executable), script=script)


@pytest.fixture
def rendered(monkeypatch):
    done = []
    monkeypatch.setattr(trackers, 'render', lambda root, npy, out, note: bool(done.append(npy) or out.write_bytes(b'mp4')))
    return done


def controller(tmp_path, mode='plain', key='grit'):
    host = stand_in(tmp_path, mode)
    c = trackers.HostController(key, key.upper(), host)
    c.session_start(tmp_path / 'server.log')
    c.prepare(tmp_path, tmp_path / 'server.log')
    return host, c


def test_one_run_through_the_host(tmp_path, rendered):
    host, c = controller(tmp_path)
    c.reset(threading.Event())
    c.start(threading.Event())
    assert c.active and c.status() == 'running'
    c.freeze()
    assert c.status() == 'frozen'
    c.resume()
    c.end()
    assert c.status() == 'done'
    assert c.video(tmp_path / 'a.mp4') and rendered == [tmp_path / 'a.npy']
    c.close()
    assert not c.active and host.alive()                       # close() only drops the run; the host serves the others
    pid = host.proc.pid
    c.session_end()
    assert not host.alive() and not Path(f'/proc/{pid}').exists()
    assert 'not part of the protocol' in (tmp_path / 'server.log').read_text()


def test_stop_and_a_host_that_goes_away(tmp_path):
    host, c = controller(tmp_path)
    assert c.stop() and not c.active                            # nothing loaded yet: nothing to command
    c.reset(threading.Event())
    c.start(threading.Event())
    host.proc.kill()
    host.proc.wait()
    assert c.status() == 'dead' and c.stop() and not c.video(tmp_path / 'a.mp4')
    c.reset(threading.Event())                                  # a new reset starts a new host
    assert host.alive()
    c.session_end()


def test_unanswered_stop_kills_the_host(tmp_path):
    host, c = controller(tmp_path, 'mute')
    c.reset(threading.Event())
    c.start(threading.Event())
    assert c.stop() and not c.active and not host.alive()


def test_a_tracker_that_did_not_load_is_left_out(tmp_path):
    host, c = controller(tmp_path, 'broken', key='heft')
    host.wait_loaded(threading.Event())
    assert 'boom' in c.available()
    c.session_end()


def test_the_host_lives_exactly_as_long_as_the_evaluation(tmp_path, monkeypatch, rendered):
    monkeypatch.setattr(Rollout, 'takes', lambda self, *a: [dict(TAKE)])
    monkeypatch.setattr(trackers.HostController, 'available', lambda self: None)
    store = Store(tmp_path / 'data', campaign='test', versions={})
    store.take_dir = lambda cid, tid: tmp_path
    host = stand_in(tmp_path)
    other = Fake(1)                                             # takes the other input
    ro = Rollout(store, [other, *trackers.tracker_controllers(host)], heartbeat_s=60)
    assert [i['key'] for i in ro.setup()['inputs']] == ['clip', 'smpl'] and ro.setup()['available'] == 6
    assert not host.alive()
    for ending in ('discard', 'score'):
        ro.new(TAKE['capture_id'], TAKE['take_id'], 't', 'clip')
        assert host.alive() and ro.s['input'] == 'clip' and not ro.s['dry_run']
        assert all(c.input == 'clip' for c in ro.s['map'].values())
        if ending == 'score':
            for x in 'AB':
                go(ro, 'frozen', x)
                ro.end()
                wait_for(lambda: side(ro, x)['video'] == 'ready')
            assert 'GRIT' not in json.dumps(ro.public()) and 'HEFT' not in json.dumps(ro.public())
            ro.score(SCORE)
        else:
            ro.discard()
        wait_for(lambda: not host.alive())
    ro.new(TAKE['capture_id'], TAKE['take_id'], 't', 'smpl')
    assert ro.s['dry_run'] and ro.s['map']['A'] is other and not host.alive()
    with pytest.raises(ValueError):
        ro.setup('nope')
    ro.shutdown()


def test_clip_takes_say_why_they_cannot_be_used(tmp_path):
    class Clips:
        state = 'none'

        def status(self, cid, tid):
            return {'state': self.state, 'warnings': ['starts tilted']}

    store = Store(tmp_path / 'data', campaign='test', versions={})
    ro = Rollout(store, [Fake(1)], clips=Clips())
    take = {'take_id': 't001'}
    for state, why in [('none', 'no G1 clip'), ('running', 'being built'), ('failed', 'failed'), ('done', '')]:
        ro.clips.state = state
        assert (why in ro._why('pico', 'c', take, 'clip')) if why else ro._why('pico', 'c', take, 'clip') == ''
    assert ro._why('pico', 'c', take, 'smpl') == 'not a video take'
    ro.shutdown()


DEPLOY_STAND_IN = '''
import json, sys
mode = sys.argv[0].rsplit('_', 1)[1].split('.')[0]
print(json.dumps({'ready': True, 'available': [], 'errors': {}}), flush=True)
key, state, loading = None, 'idle', 0
log = open(sys.argv[0] + '.cmds', 'a')
for line in sys.stdin:
    m = json.loads(line)
    cmd = m['cmd']
    extra = {}
    if cmd != 'status':
        print(cmd, m.get('key', ''), file=log, flush=True)
    if cmd == 'reset':
        key, state, loading = m['key'], 'loading', 3
    elif cmd == 'status' and state == 'loading' and mode != 'slow':
        loading -= 1
        state = ('failed' if mode == 'broken' else 'ready') if loading <= 0 else state
    elif cmd == 'unload':
        key, state = (None, 'idle') if m.get('key') in (None, key) else (key, state)
    elif cmd == 'stop':
        extra['stopped'] = mode != 'stuck'
        state = 'idle' if state == 'loading' else 'stopped'
    elif cmd in ('start', 'freeze', 'resume', 'end'):
        state = {'start': 'running', 'freeze': 'frozen', 'resume': 'running', 'end': 'done'}[cmd]
    elif cmd == 'save':
        open(m['path'], 'w').write('rows')
    print(json.dumps({'id': m['id'], 'ok': True, 'key': key, 'state': state, 'error': 'no Init Done', 'seconds': 1.0,
                      'timing': {}, **extra}), flush=True)
'''


def deploy(tmp_path, mode='plain', key='sonic'):
    script = tmp_path / f'deploy_{mode}.py'
    script.write_text(DEPLOY_STAND_IN)
    host = trackers.DeployHost(python=Path(sys.executable), script=script)
    c = trackers.DeployController(key, host)
    c.session_start(tmp_path / 'server.log')
    c.prepare(tmp_path, tmp_path / 'server.log')
    return host, c, Path(f'{script}.cmds')


def test_deploy_reset_waits_until_the_robot_is_standing(tmp_path, rendered):
    host, c, cmds = deploy(tmp_path)
    c.reset(threading.Event())
    assert host.session == 'sonic' and c.available() is None     # its own deploy does not count against it
    c.start(threading.Event())
    c.freeze()
    assert c.status() == 'frozen'
    c.resume()
    c.end()
    assert c.status() == 'done' and c.video(tmp_path / 'a.mp4')
    c.close()
    assert host.session is None and host.alive()
    c.session_end()
    assert not host.alive()
    assert cmds.read_text().split('\n')[:3] == ['reset sonic', 'start ', 'freeze ']


def test_deploy_bring_up_that_fails_or_is_stopped(tmp_path):
    host, c, _ = deploy(tmp_path, 'broken')
    with pytest.raises(RuntimeError, match='no Init Done'):
        c.reset(threading.Event())
    c.session_end()

    host, c, cmds = deploy(tmp_path, 'slow')
    cancel = threading.Event()
    done = []

    def run():
        try:
            c.reset(cancel)
        except Exception as e:
            done.append(type(e).__name__)
    t = threading.Thread(target=run)
    t.start()
    wait_for(lambda: c.loaded)
    cancel.set()
    assert c.stop() and not c.active
    t.join(5)
    assert done == ['Cancelled'] and 'stop' in cmds.read_text()
    c.session_end()


def test_deploy_that_does_not_stop_is_not_reported_as_stopped(tmp_path):
    host, c, _ = deploy(tmp_path, 'stuck')
    c.reset(threading.Event())
    c.start(threading.Event())
    assert not c.stop() and c.active                             # STOP stays available
    c.session_end()


def test_a_long_reset_does_not_tell_the_sides_apart(tmp_path, monkeypatch, rendered):
    monkeypatch.setattr(Rollout, 'takes', lambda self, *a: [dict(TAKE)])
    monkeypatch.setattr(trackers.HostController, 'available', lambda self: None)
    store = Store(tmp_path / 'data', campaign='test', versions={})
    store.take_dir = lambda cid, tid: tmp_path
    host = stand_in(tmp_path)
    grit, heft = trackers.tracker_controllers(host)[:2]
    heft.reset_pad_s = 1.0                                       # stands for a controller with a slow reset
    ro = Rollout(store, [grit, heft], heartbeat_s=60)
    ro.new(TAKE['capture_id'], TAKE['take_id'], 't', 'clip')
    host.wait_loaded(threading.Event())
    for x in 'AB':
        t0 = time.monotonic()
        ro.reset(x)
        wait_for(lambda: side(ro, x)['state'] == 'check')
        assert time.monotonic() - t0 >= 0.95
    ro.reset('A')
    time.sleep(0.2)
    ro.stop()                                                    # STOP cuts the padding short
    wait_for(lambda: not ro.working)
    assert side(ro, 'A')['state'] == 'idle'
    ro.shutdown()
