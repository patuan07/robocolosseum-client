"""The real-robot flow of the Rollout tab against a stand-in for real_host.py (no robot, no simulator, no Docker)."""
import json
import sys
from pathlib import Path

import pytest

from colosseum_client.g1_capture import robot

from test_rollout import SCORE, TAKE, go, make, side, wait_for

STAND_IN = '''
import json, os, sys
here = os.path.dirname(os.path.abspath(sys.argv[0]))
print(json.dumps({'ready': True, 'available': [], 'errors': {}, 'load_s': 0.0}), flush=True)
key, state, up = None, 'idle', False
log = open(os.path.join(here, 'commands.log'), 'a')
for line in sys.stdin:
    m = json.loads(line)
    cmd = m['cmd']
    if cmd != 'status':
        log.write((cmd + ' ' + m['key'] if cmd == 'unload' else cmd) + '\\n'); log.flush()
    if os.path.exists(os.path.join(here, 'watchdog')):
        state, up = 'failed', False
    error = None
    if cmd == 'reset':
        key, state, up = m['key'], 'armed', True
    elif cmd == 'engage':
        state = 'ready'
    elif cmd in ('start', 'freeze', 'resume', 'end'):
        state = {'start': 'running', 'freeze': 'frozen', 'resume': 'running', 'end': 'done'}[cmd]
    elif cmd == 'release':
        state, up = 'idle', False
    elif cmd == 'stop':
        state, up = ('stopped' if state not in ('armed', 'loading') else 'idle'), False
    elif cmd == 'unload' and m.get('key') != key:
        pass
    elif cmd == 'unload' and up:
        error = 'the deploy is still running'
    elif cmd == 'unload':
        key, state = None, 'idle'
    print(json.dumps({'id': m['id'], 'ok': not error, 'error': error, 'key': key, 'state': state, 'deployed': up,
                      'run_dir': 'run/' + str(key), 'clip_s': 0.0, **({'stopped': True} if cmd == 'stop' else {})}),
          flush=True)
log.write('input closed\\n')
'''


@pytest.fixture
def rig(tmp_path, monkeypatch):
    (tmp_path / 'host.py').write_text(STAND_IN)
    host = robot.RobotHost(True, python=Path(sys.executable), script=tmp_path / 'host.py')
    host.args = ()
    controllers = robot.robot_controllers(True, host)[:2]
    for c in controllers:
        c.available, c.reset_pad_s = lambda: None, 0.0
    ro = make(tmp_path, monkeypatch, controllers)
    ro.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
    yield ro, host, tmp_path
    ro.shutdown()


def commands(tmp_path):
    return (tmp_path / 'commands.log').read_text().split('\n')


def arm(ro, x):
    ro.reset(x)
    wait_for(lambda: side(ro, x)['state'] == 'check' and not ro.working)


def run_side(ro, x):
    arm(ro, x)
    ro.confirm()
    wait_for(lambda: side(ro, x)['state'] == 'ready' and not ro.working)
    ro.start()
    wait_for(lambda: side(ro, x)['state'] == 'running')
    ro.freeze()
    ro.end()
    wait_for(lambda: side(ro, x)['state'] == 'done' and side(ro, x)['video'] != 'pending')


def release(ro, x):
    ro.release()
    wait_for(lambda: not ro.public()['held'] and side(ro, x)['state'] != 'releasing' and not ro.working)


def test_a_whole_evaluation_releases_between_the_sides(rig):
    ro, host, tmp_path = rig
    run_side(ro, 'A')
    st = ro.public()
    assert st['robot'] == 'sim' and st['held']
    held = ro.s['map']['A'].key
    assert 'release' not in commands(tmp_path) and f'unload {held}' not in commands(tmp_path)    # still standing
    for blocked in (lambda: ro.reset('B'), ro.discard, lambda: ro.score(SCORE)):
        with pytest.raises(RuntimeError, match='Release robot'):
            blocked()
    release(ro, 'A')
    assert side(ro, 'A')['state'] == 'done'
    run_side(ro, 'B')
    assert not ro.public()['session']['scorable']
    release(ro, 'B')
    ro.score(SCORE)
    result = json.loads(next((tmp_path / 'data/rollouts').glob('*/result.json')).read_text())
    assert result['simulator_only'] and result['robot'] == 'sim'
    assert {r['run_dir'] for r in result['sides'].values()} == {'run/sonic', 'run/realmimic'}
    assert commands(tmp_path).count('engage') == 2 and commands(tmp_path).count('release') == 2


def test_public_state_does_not_name_the_controller(rig):
    ro, _, _ = rig
    run_side(ro, 'A')
    text = json.dumps(ro.public()).lower()
    assert 'sonic' not in text and 'mimic' not in text


def test_the_station_never_ends_a_deploy_by_itself(rig):
    ro, host, tmp_path = rig
    arm(ro, 'A')
    held = ro.s['map']['A'].key
    ro.shutdown()
    wait_for(lambda: 'input closed' in commands(tmp_path))
    assert not {'stop', 'release', f'unload {held}'} & set(commands(tmp_path))


def test_stop_while_armed_and_while_done(rig):
    ro, host, tmp_path = rig
    arm(ro, 'A')
    assert ro.stop()['confirmed'] and not ro.public()['held']
    assert side(ro, 'A')['state'] == 'idle'
    run_side(ro, 'A')
    assert ro.stop()['confirmed'] and not ro.public()['held']
    assert side(ro, 'A')['state'] == 'done'


def test_a_deploy_ended_by_a_watchdog_is_noticed(rig):
    ro, host, tmp_path = rig
    arm(ro, 'A')
    (tmp_path / 'watchdog').touch()
    wait_for(lambda: side(ro, 'A')['state'] == 'error')
    assert not ro.public()['held'] and 'not being held' in side(ro, 'A')['note']


def test_the_real_robot_needs_the_checklist_but_no_rehearsal(rig, tmp_path):
    ro, _, _ = rig
    ro.robot = 'real'
    with pytest.raises(RuntimeError, match='checklist'):
        ro.reset('A')

    controllers = robot.robot_controllers(False)
    assert [c.key for c in controllers] == ['sonic', 'realmimic', 'grit', 'heft', 'teleopit', 'holomotion', 'twist2',
                                            'protomotions']
    take = tmp_path / 'take'
    take.mkdir()
    assert not any(c.take_why(take) for c in controllers)
