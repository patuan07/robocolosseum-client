"""GEM-X as a job: station -> router -> worker, with a fake GEM-X command (no GPU)."""
import shlex
import sys
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from colosseum_client.g1_capture.gemx_remote import RemoteGemx, put_blob
from colosseum_client.g1_capture.gemx_worker import Worker
from colosseum_client.g1_capture.router import create_router, safe_name

from test_rollout import wait_for

FAKE = '''
import pathlib, sys, time
clip, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
mode = sys.argv[3]
print('fake GEM-X', mode, flush=True)
if mode == 'slow':
    time.sleep(60)
if mode == 'ok':
    (out / 'clip' / 'preprocess').mkdir(parents=True)
    (out / 'clip' / 'preprocess' / 'vit.pt').write_bytes(b'big')
    (out / 'clip' / 'hpe_results.pt').write_bytes(b'poses of ' + clip.read_bytes())
    (out / 'clip' / 'clip_1_incam.mp4').write_bytes(b'overlay')
'''


@pytest.fixture
def rig(tmp_path):
    (tmp_path / 'fake.py').write_text(FAKE)
    api = TestClient(create_router(tmp_path / 'router'))
    clip = tmp_path / 'clip.mp4'
    clip.write_bytes(b'the clip')
    (tmp_path / 'out').mkdir()

    def worker(mode='ok', name='w1', **kw):
        cmd = f'{shlex.quote(sys.executable)} {shlex.quote(str(tmp_path / "fake.py"))} {{clip}} {{out}} {mode}'
        return Worker(api, cmd, min_free_mb=0, name=name, **kw)

    return api, clip, tmp_path, worker


def station(api, tmp_path, clip, **kw):
    """RemoteGemx.run in a thread, as the station's queue thread does it."""
    got = {'states': [], 'error': None}

    def run():
        try:
            RemoteGemx('', http=api, poll_s=0.02, **kw).run(clip, tmp_path / 'out', tmp_path / 'gemx.log',
                                                            got['states'].append)
        except RuntimeError as e:
            got['error'] = str(e)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, got


def test_a_job_goes_to_a_worker_and_the_output_comes_back(rig):
    api, clip, tmp_path, worker = rig
    thread, got = station(api, tmp_path, clip)
    wait_for(lambda: got['states'])
    assert worker().step() and not worker().step()
    thread.join(10)
    assert got['error'] is None and got['states'][0] == 'queued'
    assert (tmp_path / 'out/clip/hpe_results.pt').read_bytes() == b'poses of the clip'
    assert (tmp_path / 'out/clip/clip_1_incam.mp4').read_bytes() == b'overlay'
    assert not (tmp_path / 'out/clip/preprocess').exists()
    assert 'fake GEM-X ok' in (tmp_path / 'gemx.log').read_text()


def test_a_failed_run_is_reported_with_its_log(rig):
    api, clip, tmp_path, worker = rig
    thread, got = station(api, tmp_path, clip)
    wait_for(lambda: got['states'])
    worker('broken').step()
    thread.join(10)
    assert 'no hpe_results.pt' in got['error']
    assert (tmp_path / 'gemx.log').read_text().count('fake GEM-X broken') == 2      # two attempts


def job(api, clip):
    return api.post('/g1/jobs', json={'clip': put_blob(api, clip)['sha256']}).json()['job_id']


def test_a_silent_worker_loses_the_job_and_then_it_fails(rig, tmp_path):
    _, clip, _, _ = rig
    api = TestClient(create_router(tmp_path / 'r2', lease_s=0.0))
    jid = job(api, clip)
    for name in ('w1', 'w2'):
        assert api.post('/g1/jobs/claim', json={'worker': name}).json()['job']['job_id'] == jid
    assert api.get(f'/g1/jobs/{jid}').json()['state'] == 'failed'
    assert api.post(f'/g1/jobs/{jid}/finish', json={'worker': 'w2', 'files': []}).status_code == 409


def test_cancelling_stops_the_running_command(rig):
    api, clip, _, worker = rig
    jid = job(api, clip)
    thread = threading.Thread(target=worker('slow', beat_s=0.05).step, daemon=True)
    thread.start()
    wait_for(lambda: api.get(f'/g1/jobs/{jid}').json()['state'] == 'running')
    api.post(f'/g1/jobs/{jid}/cancel')
    thread.join(10)
    assert not thread.is_alive() and api.get(f'/g1/jobs/{jid}').json()['state'] == 'cancelled'


def test_names_cannot_leave_the_folder(rig):
    api, clip, _, _ = rig
    assert not any(safe_name(n) for n in ('', '/etc/x', '../x', 'a/../b', 'a//b', 'a\\b'))
    jid = job(api, clip)
    api.post('/g1/jobs/claim', json={'worker': 'w1'})
    bad = {'name': '../x', 'size': 8, 'sha256': put_blob(api, clip)['sha256']}
    assert api.post(f'/g1/jobs/{jid}/finish', json={'worker': 'w1', 'files': [bad]}).status_code == 400


def test_station_gives_up_when_the_router_is_gone(rig):
    _, clip, tmp_path, _ = rig

    def down(request):
        raise httpx.ConnectError('down')
    dead = httpx.Client(base_url='http://testserver', transport=httpx.MockTransport(down))
    thread, got = station(dead, tmp_path, clip, lost_s=0.1)
    thread.join(10)
    assert 'could not send' in got['error']
