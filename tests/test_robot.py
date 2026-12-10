"""The real-robot flow of the Rollout tab against a stand-in for real_host.py (no robot, no simulator, no Docker)."""
import json
import sys
import time
from pathlib import Path

import pytest

from colosseum_client.g1_capture import robot

from test_rollout import SCORE, TAKE, go, make, side, wait_for

STAND_IN = '''
import json, os, sys
here = os.path.dirname(os.path.abspath(sys.argv[0]))
print(json.dumps({'ready': True, 'available': [], 'errors': {}, 'load_s': 0.0}), flush=True)
key, state, up, nxt, nxt_state = None, 'idle', False, None, None
log = open(os.path.join(here, 'commands.log'), 'a')
for line in sys.stdin:
    m = json.loads(line)
    cmd = m['cmd']
    if cmd != 'status':
        tag = 'takeover ' + m['key'] if m.get('takeover') else cmd + ' ' + m['key'] if cmd == 'unload' else cmd
        log.write(tag + '\\n'); log.flush()
    if os.path.exists(os.path.join(here, 'watchdog')):
        state, up, nxt = 'failed', False, None
    if nxt and os.path.exists(os.path.join(here, 'standby_fails')):
        nxt_state = 'failed'
    error = None
    if cmd == 'reset' and m.get('takeover'):
        if up and state in ('ready', 'done'):
            nxt, nxt_state = m['key'], 'armed'
        else:
            error = 'not at rest'
    elif cmd == 'reset':
        if up:
            error = 'the deploy is still running'
        else:
            key, state, up = m['key'], 'armed', True
    elif cmd == 'engage':
        if nxt:
            key, nxt = nxt, None
        state = 'ready'
    elif cmd in ('start', 'freeze', 'resume', 'end'):
        if nxt:
            error = 'not ready'
        else:
            state = {'start': 'running', 'freeze': 'frozen', 'resume': 'running', 'end': 'done'}[cmd]
    elif cmd == 'release':
        state, up, nxt = 'idle', False, None
    elif cmd == 'stop':
        state, up, nxt = ('stopped' if state not in ('armed', 'loading') else 'idle'), False, None
    elif cmd == 'unload' and nxt and m.get('key') == nxt:
        nxt = None
    elif cmd == 'unload' and m.get('key') != key:
        pass
    elif cmd == 'unload' and up:
        error = 'the deploy is still running'
    elif cmd == 'unload':
        key, state = None, 'idle'
    print(json.dumps({'id': m['id'], 'ok': not error, 'error': error, 'key': nxt or key,
                      'state': nxt_state if nxt else state, 'deployed': up, 'holder': key if up else None,
                      'standby': nxt, 'run_dir': 'run/' + str(nxt or key), 'clip_s': None if nxt else 0.0,
                      **({'stopped': True} if cmd == 'stop' else {})}), flush=True)
log.write('input closed\\n')
'''


@pytest.fixture
def rig(tmp_path, monkeypatch):
    (tmp_path / 'host.py').write_text(STAND_IN)
    host = robot.RobotHost(True, python=Path(sys.executable), script=tmp_path / 'host.py')
    host.args = ()
    controllers = robot.robot_controllers(True, host)[:2]
    for c in controllers:
        c.available, c.reset_pad_s, c.takeover_pad_s = lambda: None, 0.0, 0.0
    ro = make(tmp_path, monkeypatch, controllers)
    ro.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
    yield ro, host, tmp_path
    ro.shutdown()


def commands(tmp_path):
    return (tmp_path / 'commands.log').read_text().split('\n')


def arm(ro, x):
    if side(ro, x)['state'] not in ('resetting', 'check'):                    # it may have loaded by itself
        ro.reset(x)
    wait_for(lambda: side(ro, x)['state'] == 'check' and not ro.working)


def run_side(ro, x):
    arm(ro, x)
    ro.confirm()
    wait_for(lambda: side(ro, x)['state'] == 'ready' and not ro.working)
    run_side_from_ready(ro, x)


def run_side_from_ready(ro, x):
    ro.start()
    wait_for(lambda: side(ro, x)['state'] == 'running')
    ro.freeze()
    ro.end()
    wait_for(lambda: side(ro, x)['state'] == 'done' and side(ro, x)['video'] != 'pending'
             and not ro.s['sides'][x]['autoload'])                           # what follows by itself has begun


def back(ro):
    ro.unload()
    wait_for(lambda: not ro.working)


def release(ro, x):
    ro.release()
    wait_for(lambda: not ro.public()['held'] and not ro.releasing and not ro.working)


FULL = {**SCORE, 'sides': {x: {**v, 'observations': f'{x} did it'} for x, v in SCORE['sides'].items()}}


def saved(tmp_path):
    return [json.loads(p.read_text()) for p in (tmp_path / 'data/rollouts').glob('*/result.json')]


def test_the_second_side_takes_over_without_a_release(rig):
    ro, host, tmp_path = rig
    run_side(ro, 'A')
    st = ro.public()
    assert st['robot'] == 'sim' and st['held']
    first, second = ro.s['map']['A'], ro.s['map']['B']
    assert 'release' not in commands(tmp_path) and f'unload {first.key}' not in commands(tmp_path)    # still standing
    arm(ro, 'B')
    assert first.holding() and second.up() and not second.holding()           # loaded beside it, not in control
    ro.confirm()
    wait_for(lambda: side(ro, 'B')['state'] == 'ready' and not ro.working)
    assert second.holding() and not first.up() and not first.active
    run_side_from_ready(ro, 'B')
    assert ro.public()['session']['scorable']
    ro.score(FULL)
    wait_for(lambda: not ro.closing.is_alive())
    assert ro.public()['held'] and ro.public()['active'] and host.alive()     # saved; the robot still stands
    assert saved(tmp_path)[0]['simulator_only'] and saved(tmp_path)[0]['robot'] == 'sim'
    assert {r['run_dir'] for r in saved(tmp_path)[0]['sides'].values()} == {'run/sonic', 'run/realmimic'}
    ro.release()                                                             # works with no evaluation open
    wait_for(lambda: not ro.public()['held'] and not ro.releasing)
    assert not ro.public()['active']
    assert commands(tmp_path).count('release') == 1 and 'stop' not in commands(tmp_path)


def test_the_next_evaluation_takes_over_too(rig):
    ro, host, tmp_path = rig
    run_side(ro, 'A')
    back(ro)
    ro.discard()
    wait_for(lambda: not ro.closing.is_alive())
    ro.new(TAKE['capture_id'], TAKE['take_id'], 'tester')
    run_side(ro, 'A')
    back(ro)
    run_side(ro, 'A')                                                        # again, still without a release
    # A in the new evaluation and A again, and B loaded by itself after each of the three runs
    assert sum(c.startswith('takeover ') for c in commands(tmp_path)) == 5 and commands(tmp_path).count('reset') == 1
    assert commands(tmp_path).count('release') == 0 and ro.public()['held']


def test_the_other_side_loads_by_itself_and_can_be_put_away(rig):
    ro, host, tmp_path = rig
    run_side(ro, 'A')
    first, second = ro.s['map']['A'], ro.s['map']['B']
    wait_for(lambda: side(ro, 'B')['state'] == 'check' and not ro.working)
    assert first.holding() and second.up() and not second.holding()           # loaded, nothing handed over
    back(ro)
    assert ro.public()['session']['current'] == 'A' and side(ro, 'A')['state'] == 'done'
    assert side(ro, 'B')['state'] == 'idle' and host.pending is None and first.holding()
    time.sleep(0.5)
    assert side(ro, 'B')['state'] == 'idle'                                   # not loaded again behind your back
    with pytest.raises(RuntimeError):
        ro.unload()
    run_side(ro, 'B')
    assert side(ro, 'A')['state'] == 'done' and ro.public()['session']['current'] == 'B'   # both ran: nothing to load
    assert commands(tmp_path).count('release') == 0


def test_a_policy_still_loading_can_be_put_away(rig):
    ro, host, tmp_path = rig
    for c in ro.controllers:
        c.takeover_pad_s = 30.0
    arm(ro, 'A')
    ro.confirm()
    wait_for(lambda: side(ro, 'A')['state'] == 'ready' and not ro.working)
    run_side_from_ready(ro, 'A')
    wait_for(lambda: host.pending is not None)
    assert side(ro, 'B')['state'] == 'resetting'
    back(ro)
    assert host.pending is None and ro.s['map']['A'].holding() and side(ro, 'B')['state'] == 'idle'
    assert 'stop' not in commands(tmp_path)


def test_a_takeover_that_fails_leaves_the_robot_held(rig):
    ro, host, tmp_path = rig
    (tmp_path / 'standby_fails').touch()
    run_side(ro, 'A')                                                        # B then loads by itself, and fails
    first = ro.s['map']['A']
    wait_for(lambda: side(ro, 'B')['state'] == 'error' and not ro.working)
    assert first.holding() and host.pending is None and 'still held' in side(ro, 'B')['note']
    assert f'unload {ro.s["map"]["B"].key}' in commands(tmp_path)
    (tmp_path / 'standby_fails').unlink()
    run_side(ro, 'B')
    assert ro.s['map']['B'].holding()


def test_release_while_the_next_one_waits_and_stop_ends_both(rig):
    ro, host, tmp_path = rig
    run_side(ro, 'A')
    arm(ro, 'B')
    release(ro, 'B')
    assert side(ro, 'B')['state'] == 'idle' and host.pending is None and not ro.public()['active']
    run_side(ro, 'A')                                                        # held again, B never ran: it loads again
    arm(ro, 'B')
    assert ro.stop()['confirmed'] and not ro.public()['held'] and not ro.public()['active']
    assert host.pending is None and side(ro, 'B')['state'] == 'idle'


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


def test_an_unfinished_evaluation_leaves_the_robot_holder_its_log(rig):
    """The controller that holds the robot keeps writing to server.log and starts the host with it: moving the folder
    out from under it must not break the release that follows."""
    ro, host, tmp_path = rig
    run_side(ro, 'A')
    arm(ro, 'B')
    ro.confirm()
    wait_for(lambda: side(ro, 'B')['state'] == 'ready' and not ro.working)
    run_side_from_ready(ro, 'B')
    root = ro.s['root']
    assert ro.score(SCORE)['session']['unfinished'] == ['B']                  # B has no observations
    wait_for(lambda: not ro.closing.is_alive())
    assert saved(tmp_path) == [] and (tmp_path / 'data/unfinished' / root.name / 'result.json').is_file()
    assert [p.name for p in root.iterdir()] == ['server.log'] and ro.public()['held']
    ro.release()
    wait_for(lambda: not ro.public()['held'] and not ro.releasing)
    assert 'is over and the robot is still held' in (root / 'server.log').read_text()
    assert [p.name for p in root.iterdir()] == ['server.log'] and commands(tmp_path).count('release') == 1
